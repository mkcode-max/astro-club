#!/usr/bin/env python3
"""Check the forecast and alert the club when a good stargazing night is likely.

Uses the free Open-Meteo API (no key). Sends to ntfy.sh (members subscribe in the
ntfy app/web) and, optionally, a Discord webhook (env var DISCORD_WEBHOOK_URL).
Optional email: set SMTP_USER, SMTP_PASSWORD and EMAIL_RECIPIENTS (see send_email).

  python3 alert.py --dry-run   # print what would be sent
  python3 alert.py --test      # send a test message
  python3 alert.py             # real run (what the scheduler does)

The scoring here mirrors scoring in index.html -- keep the two in step.
"""
import argparse, json, math, os, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CFG = json.loads((Path(__file__).parent / "config.json").read_text())
HOURLY = ["cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",
          "precipitation", "precipitation_probability",
          "visibility", "wind_gusts_10m", "temperature_2m", "dew_point_2m"]


def fetch(loc):
    q = urllib.parse.urlencode({
        "latitude": loc["latitude"], "longitude": loc["longitude"],
        "hourly": ",".join(HOURLY),
        "timezone": CFG["timezone"], "forecast_days": 8, "wind_speed_unit": "mph",
    })
    with urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + q, timeout=30) as r:
        return json.load(r)


def hour_score(cloud, low, mid, high, rain_mm, precip, vis, gust, temp, dew):
    # Total cloud leads; low/mid cloud count extra over thin high cirrus. Weights sum to 1.
    s = 100 - cloud * 0.7 - low * 0.15 - mid * 0.1 - high * 0.05
    s -= min(60, rain_mm * 200)              # forecast amount: 0.1 mm/h costs 20, 0.3+ costs 60
    s -= precip * 0.15                       # chance of rain, weighted lower than amount
    if vis is not None and vis < 20000:
        s -= (20000 - vis) / 20000 * 25
    s -= max(0, gust - 20) * 0.8            # gusts in mph
    if temp is not None and dew is not None and temp - dew < 2:
        s -= 10                              # dew / mist risk
    return max(0, min(100, s))


def nights(data):
    """One entry per evening: the hours from window.startHour to window.endHour (default 7-11pm)."""
    h = data["hourly"]
    w0, w1 = CFG["window"]["startHour"], CFG["window"]["endHour"]
    by_date = {}
    for k, t in enumerate(h["time"]):
        t = datetime.fromisoformat(t)
        if w0 <= t.hour <= w1:
            by_date.setdefault(t.date(), []).append((k, t))
    out, now = [], datetime.now()
    for date, items in sorted(by_date.items()):
        if len(items) < (w1 - w0 + 1) or items[-1][1] + timedelta(hours=1) < now:
            continue                              # incomplete day, or the window is already over
        hours, best, run = [], 0, 0
        for k, t in items:
            g = lambda key: h[key][k]
            hours.append({
                "hour": t.hour, "cloud": round(g("cloud_cover") or 0), "rain": g("precipitation") or 0,
                "gust": round(g("wind_gusts_10m") or 0), "temp": round(g("temperature_2m")),
                "dew": g("temperature_2m") is not None and g("dew_point_2m") is not None
                       and g("temperature_2m") - g("dew_point_2m") < 2,
                "score": round(hour_score(g("cloud_cover") or 0, g("cloud_cover_low") or 0,
                                          g("cloud_cover_mid") or 0, g("cloud_cover_high") or 0,
                                          g("precipitation") or 0, g("precipitation_probability") or 0,
                                          g("visibility"), g("wind_gusts_10m") or 0,
                                          g("temperature_2m"), g("dew_point_2m")))})
            run = run + 1 if hours[-1]["cloud"] < 30 else 0
            best = max(best, run)
        n = len(hours)
        out.append({"date": date, "hours": hours, "clear_hours": best,
                    "score": round(sum(x["score"] for x in hours) / n),
                    "cloud": round(sum(x["cloud"] for x in hours) / n),
                    "rain": round(sum(x["rain"] for x in hours), 1)})
    return out


def moon_illumination(date):
    days = (datetime(date.year, date.month, date.day, 12, tzinfo=timezone.utc)
            - datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)).total_seconds() / 86400
    phase = (days % 29.530588853) / 29.530588853
    return round((1 - math.cos(2 * math.pi * phase)) / 2 * 100)


def send(title, body):
    topic, server = CFG["ntfyTopic"], CFG["ntfyServer"]
    req = urllib.request.Request(f"{server}/{topic}", data=body.encode(), method="POST",
                                 headers={"Title": title, "Tags": "telescope,stars",
                                          **({"Click": CFG["siteUrl"]} if CFG["siteUrl"] else {})})
    urllib.request.urlopen(req, timeout=30).read()
    hook = os.environ.get("DISCORD_WEBHOOK_URL")
    if hook:
        req = urllib.request.Request(hook, data=json.dumps({"content": f"**{title}**\n{body}"}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "astro-alerts"})
        urllib.request.urlopen(req, timeout=30).read()
    send_email(title, body)


def send_email(title, body):
    """Optional. Needs env vars SMTP_USER, SMTP_PASSWORD and EMAIL_RECIPIENTS (comma-separated).
    Recipients go in BCC so members can't see each other's addresses.
    SMTP_HOST/SMTP_PORT default to Gmail; SMTP_SECURITY is ssl (default), starttls or none."""
    import smtplib
    from email.message import EmailMessage
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    rcpts = [r.strip() for r in os.environ.get("EMAIL_RECIPIENTS", "").split(",") if r.strip()]
    if not (user and rcpts):
        return
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    mode = os.environ.get("SMTP_SECURITY", "ssl")
    port = int(os.environ.get("SMTP_PORT", {"ssl": 465, "starttls": 587}.get(mode, 25)))
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = title, os.environ.get("EMAIL_FROM", user), user
    msg["Bcc"] = ", ".join(rcpts)
    link = f"\n\nFull forecast: {CFG['siteUrl']}" if CFG["siteUrl"] else ""
    msg.set_content(body + link + "\n\nReply to this email to be removed from the list.")
    if mode == "ssl":
        s = smtplib.SMTP_SSL(host, port, timeout=30)
    else:
        s = smtplib.SMTP(host, port, timeout=30)
        if mode == "starttls":
            s.starttls()
    with s:
        if pw:
            # One login method only: smtplib.login() retries another method after a rejection, and
            # Gmail hangs up on that, which hides the real "wrong username/password" error.
            s.ehlo()
            s.user, s.password = user, pw
            try:
                s.auth("PLAIN", s.auth_plain, initial_response_ok=True)
            except smtplib.SMTPAuthenticationError as e:
                raise SystemExit(f"Email login rejected by {host} (code {e.smtp_code}). Check SMTP_USER is the "
                                 "exact address the app password was made for, and the app password has no typos.")
        s.send_message(msg, to_addrs=[user] + rcpts)
    print(f"Emailed {len(rcpts)} recipient(s).")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true")
    a = ap.parse_args()

    if a.test:
        msg = ("Test alert", "If you can read this, club alerts are working.")
        print(msg) if a.dry_run else send(*msg)
        return

    today = datetime.now().date()
    lines, names = [], []
    for loc in CFG["locations"]:
        good = [n for n in nights(fetch(loc))
                if (n["date"] - today).days <= CFG["alertDaysAhead"] and n["score"] >= CFG["goodScore"]]
        if not good:
            continue
        names.append(loc["name"])
        lines.append(loc["name"] + ":")
        for n in good:
            day = "Tonight" if n["date"] == today else n["date"].strftime("%A %d %b")
            lines.append(f"  {day}: {n['score']}/100, {n['cloud']}% avg cloud, {n['rain']} mm rain, "
                         f"moon {moon_illumination(n['date'])}% lit")
            lines.append("    " + "  ".join(f"{x['hour']}:00 {x['cloud']}% {x['temp']}°C{' 💧' if x['dew'] else ''}" for x in n["hours"]) + "  (cloud, temp by hour, 💧 = dew risk)")
    if not names:
        print("No good nights in the next %d days." % CFG["alertDaysAhead"])
        return
    title = "Clear skies likely at " + " & ".join(names)
    body = "\n".join(lines)
    print(title + "\n" + body)
    if not a.dry_run:
        send(title, body)

if __name__ == "__main__":
    sys.exit(main())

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
          "visibility", "wind_gusts_10m", "temperature_2m", "apparent_temperature", "dew_point_2m"]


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
                "gust": round(g("wind_gusts_10m") or 0), "feels": round(g("apparent_temperature")),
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


def fmt_hour(h):
    h %= 24
    return f"{h % 12 or 12}{'am' if h < 12 else 'pm'}"


def rating(score):
    if score >= CFG["goodScore"]:
        return "Good", "#1e9e63"
    if score >= CFG["maybeScore"]:
        return "Maybe", "#d98e04"
    return "Poor", "#d64550"


def day_label(n, today):
    d = n["date"]
    return "Tonight" if d == today else f"{d:%A} {d.day} {d:%b}"


def format_text(results, today):
    """Plain-text version (also used for ntfy and Discord)."""
    out = []
    for name, good in results:
        out += [name.upper(), "=" * len(name)]
        for n in good:
            label, _ = rating(n["score"])
            out += ["", f"{day_label(n, today)} - {label}, {n['score']}/100",
                    f"Average cloud {n['cloud']}%, rain {n['rain']} mm, moon {moon_illumination(n['date'])}% lit"]
            for x in n["hours"]:
                dew = "  (dew risk)" if x["dew"] else ""
                out.append(f"  {fmt_hour(x['hour']):>4}  cloud {x['cloud']:>3}%  feels {x['feels']:>3}°C  "
                           f"rain {x['rain']:.1f} mm  gusts {x['gust']} mph{dew}")
        out.append("")
    return "\n".join(out).strip()


def format_html(results, today, title):
    """Formatted email: one card per night with an hour-by-hour table. Inline styles for email clients."""
    from html import escape
    w0, w1 = CFG["window"]["startHour"], CFG["window"]["endHour"]
    any_dew = any(x["dew"] for _, good in results for n in good for x in n["hours"])
    parts = []
    for name, good in results:
        parts.append(f'<h2 style="margin:28px 0 12px;font-size:20px;color:#1a2238">{escape(name)}</h2>')
        for n in good:
            label, colour = rating(n["score"])
            th = "padding:6px 4px;text-align:left;font-size:11px;color:#667085;border-bottom:1px solid #e3e6ee;white-space:nowrap"
            td = "padding:7px 4px;font-size:14px;border-bottom:1px solid #f0f2f7;white-space:nowrap"
            rows = "".join(
                f'<tr><td style="{td}"><span style="color:{rating(x["score"])[1]}">&#9679;</span> '
                f'<b>{fmt_hour(x["hour"])}</b></td><td style="{td}">{x["cloud"]}%</td>'
                f'<td style="{td}">{x["feels"]}&deg;C{" &#128167;" if x["dew"] else ""}</td>'
                f'<td style="{td}">{x["rain"]:.1f}</td><td style="{td}">{x["gust"]}</td></tr>'
                for x in n["hours"])
            parts.append(f"""
<table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e3e6ee;border-left:6px solid {colour};border-radius:8px;margin:0 0 16px">
<tr><td style="padding:12px">
  <table width="100%" cellpadding="0" cellspacing="0"><tr>
    <td style="font-size:16px;font-weight:700;color:#1a2238">{escape(day_label(n, today))}</td>
    <td align="right" style="font-size:15px;font-weight:700;color:{colour};white-space:nowrap">{label} &middot; {n["score"]}/100</td>
  </tr></table>
  <div style="color:#667085;font-size:13px;margin:4px 0 10px">Average cloud {n["cloud"]}% &middot; rain {n["rain"]} mm &middot; moon {moon_illumination(n["date"])}% lit</div>
  <table width="100%" cellpadding="0" cellspacing="0">
    <tr><th style="{th}">Time</th><th style="{th}">Cloud</th><th style="{th}">Feels like</th><th style="{th}">Rain mm</th><th style="{th}">Gust mph</th></tr>
    {rows}
  </table>
</td></tr></table>""")
    dew_note = ('<p style="font-size:13px;color:#667085">&#128167; = temperature within 2&deg;C of the dew point. '
                'Bring dew shields.</p>') if any_dew else ""
    link = (f'<p style="margin:20px 0"><a href="{escape(CFG["siteUrl"])}" style="background:#1e9e63;color:#fff;'
            'padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:600">See the full forecast</a></p>'
            ) if CFG["siteUrl"] else ""
    return f"""<!DOCTYPE html><html><body style="margin:0;background:#f4f6fb">
<div style="max-width:600px;margin:0 auto;padding:16px 10px;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1a2238">
<h1 style="margin:0 0 4px;font-size:24px">{escape(title)}</h1>
<p style="margin:0;color:#667085;font-size:14px">Evening forecast, {fmt_hour(w0)} to {fmt_hour(w1)}. Dots show how each hour scores: green good, amber maybe, red poor.</p>
{''.join(parts)}
{dew_note}{link}
<p style="font-size:12px;color:#98a2b3;margin-top:28px">Forecast data from Open-Meteo. Forecasts beyond 3 days are rough guides. Reply to this email to be removed from the list.</p>
</div></body></html>"""


def send(title, body, html=None):
    topic, server = CFG["ntfyTopic"], CFG["ntfyServer"]
    req = urllib.request.Request(f"{server}/{topic}", data=body.encode(), method="POST",
                                 headers={"Title": title, "Tags": "telescope,stars",
                                          **({"Click": CFG["siteUrl"]} if CFG["siteUrl"] else {})})
    urllib.request.urlopen(req, timeout=30).read()
    hook = os.environ.get("DISCORD_WEBHOOK_URL")
    if hook:
        req = urllib.request.Request(hook, data=json.dumps({"content": f"**{title}**\n```\n{body}\n```"[:1990]}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "astro-alerts"})
        urllib.request.urlopen(req, timeout=30).read()
    send_email(title, body, html)


def send_email(title, body, html=None, only_to_sender=False):
    """Optional. Needs env vars SMTP_USER, SMTP_PASSWORD and EMAIL_RECIPIENTS (comma-separated).
    Recipients go in BCC so members can't see each other's addresses.
    SMTP_HOST/SMTP_PORT default to Gmail; SMTP_SECURITY is ssl (default), starttls or none."""
    import smtplib
    from email.message import EmailMessage
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    rcpts = [r.strip() for r in os.environ.get("EMAIL_RECIPIENTS", "").split(",") if r.strip()]
    if only_to_sender:
        if not (user and pw):
            raise SystemExit("Sample email needs the SMTP_USER and SMTP_PASSWORD secrets to be set.")
        rcpts = [user]
    if not (user and rcpts):
        return
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    mode = os.environ.get("SMTP_SECURITY", "ssl")
    port = int(os.environ.get("SMTP_PORT", {"ssl": 465, "starttls": 587}.get(mode, 25)))
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = title, os.environ.get("EMAIL_FROM", user), user
    others = [r for r in rcpts if r.lower() != user.lower()]
    if others:
        msg["Bcc"] = ", ".join(others)
    link = f"\n\nFull forecast: {CFG['siteUrl']}" if CFG["siteUrl"] else ""
    msg.set_content(body + link + "\n\nReply to this email to be removed from the list.")
    if html:
        msg.add_alternative(html, subtype="html")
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
        s.send_message(msg, to_addrs=list(dict.fromkeys([user] + rcpts)))
    print(f"Emailed {len(rcpts)} recipient(s).")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--sample", action="store_true",
                    help="email a sample of the best upcoming night at each site to the sender only")
    ap.add_argument("--html-preview", metavar="FILE", help="write the email's HTML to FILE (use with --dry-run)")
    a = ap.parse_args()

    if a.test:
        msg = ("Test alert", "If you can read this, club alerts are working.")
        print(msg) if a.dry_run else send(*msg)
        return

    today = datetime.now().date()
    results = []
    for loc in CFG["locations"]:
        upcoming = [n for n in nights(fetch(loc)) if (n["date"] - today).days <= CFG["alertDaysAhead"]]
        if a.sample:                              # best night regardless of score
            good = sorted(upcoming, key=lambda n: -n["score"])[:1]
        else:
            good = [n for n in upcoming if n["score"] >= CFG["goodScore"]]
        if good:
            results.append((loc["name"], good))
    if not results:
        print("No good nights in the next %d days." % CFG["alertDaysAhead"])
        return
    title = "Clear skies likely at " + " & ".join(r[0] for r in results)
    if a.sample:
        title = "[Sample] Best upcoming night: " + " & ".join(r[0] for r in results)
    body = format_text(results, today)
    html = format_html(results, today, title)
    print(title + "\n\n" + body)
    if a.html_preview:
        Path(a.html_preview).write_text(html)
    if a.dry_run:
        return
    if a.sample:
        send_email(title, body, html, only_to_sender=True)   # never ntfy, Discord or the club list
    else:
        send(title, body, html)


if __name__ == "__main__":
    sys.exit(main())

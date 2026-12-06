#!/usr/bin/env python3
"""Tesla new-inventory watcher.

Polls Tesla's inventory endpoint every few minutes and alerts (ntfy push,
desktop notification, optional email) when a new 2026 Model Y shows up within
RANGE miles of ZIP. Each VIN only alerts once.

Usage:
  python3 tesla_watch.py                 # run forever, every 5 min
  python3 tesla_watch.py --once          # single check
  python3 tesla_watch.py --selftest      # offline test of parsing/dedupe/alert
  python3 tesla_watch.py --browser       # fetch through real Chromium (Playwright)

Config via env vars (all optional):
  TESLA_ZIP=77459  TESLA_RANGE=200  TESLA_YEAR=2026  TESLA_MODEL=my
  TESLA_INTERVAL=300            seconds between checks (min 60 enforced)
  NTFY_TOPIC=your-secret-topic  push alerts via https://ntfy.sh (install the ntfy app)
  SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASS MAIL_TO   optional email alerts
"""
import argparse, json, os, random, smtplib, ssl, subprocess, sys, time, urllib.parse, urllib.request
from email.message import EmailMessage
from pathlib import Path

ZIP = os.getenv("TESLA_ZIP", "77459")
RANGE = int(os.getenv("TESLA_RANGE", "200"))
YEAR = os.getenv("TESLA_YEAR", "2026")
MODEL = os.getenv("TESLA_MODEL", "my")
INTERVAL = max(60, int(os.getenv("TESLA_INTERVAL", "300")))
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
STATE = Path(os.getenv("TESLA_STATE", Path(__file__).with_name("seen_vins.json")))
# Approx centre of 77459 (Missouri City, TX); Tesla also resolves the zip itself.
LAT, LNG, REGION = 29.5618, -95.5372, "TX"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def api_url():
    q = {
        "query": {
            "model": MODEL, "condition": "new", "options": {},
            "arrangeby": "Price", "order": "asc", "market": "US",
            "language": "en", "super_region": "north america",
            "lng": LNG, "lat": LAT, "zip": ZIP, "range": RANGE, "region": REGION,
        },
        "offset": 0, "count": 50, "outsideOffset": 0, "outsideSearch": False,
        "isFalconDeliverySelectionEnabled": True, "version": "v2",
    }
    return ("https://www.tesla.com/inventory/api/v4/inventory-results?query="
            + urllib.parse.quote(json.dumps(q, separators=(",", ":"))))


def fetch_http():
    req = urllib.request.Request(api_url(), headers={
        "User-Agent": UA, "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://www.tesla.com/inventory/new/{MODEL}?zip={ZIP}&range={RANGE}",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch_browser():
    """Load the inventory page in real Chromium so Tesla's bot protection lets the call through."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_context(user_agent=UA).new_page()
        page.goto(f"https://www.tesla.com/inventory/new/{MODEL}?zip={ZIP}&range={RANGE}",
                  wait_until="domcontentloaded", timeout=60000)
        data = page.evaluate("async u => (await fetch(u)).json()", api_url())
        b.close()
        return data


def matches(payload):
    out = []
    for r in payload.get("results", []) or []:
        if str(r.get("Year")) != YEAR or not r.get("VIN"):
            continue
        out.append(r)
    return out


def describe(r):
    price = r.get("Price") or r.get("InventoryPrice")
    price = f"${price:,}" if isinstance(price, (int, float)) else "price n/a"
    trim = r.get("TrimName") or (r.get("TRIM") or [""])[0] if isinstance(r.get("TRIM"), list) else r.get("TrimName", "")
    color = (r.get("PAINT") or [""])[0] if isinstance(r.get("PAINT"), list) else ""
    city = r.get("City", "")
    return f"{YEAR} Model Y {trim} {color} - {price} - {city} (VIN {r['VIN']})".replace("  ", " ")


def link(r):
    return f"https://www.tesla.com/{MODEL}/order/{r['VIN']}?titleStatus=new"


def notify(title, body, url):
    if NTFY_TOPIC:
        req = urllib.request.Request(f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode(),
                                     headers={"Title": title, "Click": url, "Priority": "high",
                                              "Tags": "car,rotating_light"})
        try:
            urllib.request.urlopen(req, timeout=15)
        except Exception as e:
            print("ntfy failed:", e)
    # Desktop notifications (best effort)
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", f'display notification "{body}" with title "{title}"'])
        elif sys.platform.startswith("linux"):
            subprocess.run(["notify-send", title, body])
    except Exception:
        pass
    if os.getenv("SMTP_HOST") and os.getenv("MAIL_TO"):
        try:
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = title, os.getenv("SMTP_USER", ""), os.getenv("MAIL_TO")
            m.set_content(f"{body}\n\n{url}")
            with smtplib.SMTP(os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587"))) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASS", ""))
                s.send_message(m)
        except Exception as e:
            print("email failed:", e)
    print(f"ALERT: {title} | {body} | {url}")


def load_seen():
    try:
        return set(json.loads(STATE.read_text()))
    except Exception:
        return set()


def check(fetch):
    payload = fetch()
    found = matches(payload)
    seen = load_seen()
    new = [r for r in found if r["VIN"] not in seen]
    for r in new:
        notify(f"Tesla {YEAR} Model Y available", describe(r), link(r))
    STATE.write_text(json.dumps(sorted(seen | {r["VIN"] for r in found})))
    print(time.strftime("%H:%M:%S"), f"{len(found)} match(es), {len(new)} new")


def selftest():
    global STATE
    STATE = Path("/tmp/seen_test.json")
    STATE.unlink(missing_ok=True)
    sample = {"results": [
        {"VIN": "AAA1", "Year": 2026, "Price": 44990, "TrimName": "Premium AWD", "City": "Houston", "PAINT": ["WHITE"]},
        {"VIN": "BBB2", "Year": 2025, "Price": 41990, "City": "Austin"},
        {"VIN": "CCC3", "Year": "2026", "InventoryPrice": 39990, "City": "Katy"}]}
    check(lambda: sample)   # expect 2 matches, 2 new
    check(lambda: sample)   # expect 2 matches, 0 new (dedupe)
    print("selftest ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--browser", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    fetch = fetch_browser if a.browser else fetch_http
    print(f"Watching new {YEAR} Model Y within {RANGE} mi of {ZIP} every {INTERVAL}s"
          + (f"; push topic: {NTFY_TOPIC}" if NTFY_TOPIC else "; no NTFY_TOPIC set (console/desktop only)"))
    while True:
        try:
            check(fetch)
        except urllib.error.HTTPError as e:
            hint = " (Tesla blocked the request; retry with --browser)" if e.code in (401, 403) else ""
            print(f"HTTP {e.code}{hint}")
            if a.once:
                sys.exit(1)
        except Exception as e:
            print("check failed:", e)
            if a.once:
                sys.exit(1)
        if a.once:
            break
        time.sleep(INTERVAL + random.randint(0, 30))


if __name__ == "__main__":
    main()

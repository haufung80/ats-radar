#!/usr/bin/env python3
"""Render the README's Telegram screenshots from the poller's own message code, with sample jobs.

    python3 docs/make_screenshots.py        # writes docs/screenshots/*.png

Every message is produced by poller.py itself (format_alert, send_seed_digest, send_heartbeat, run_check...)
through a stand-in for Telegram, then drawn as Telegram chat bubbles and photographed with headless Chrome.
The message texts are saved in docs/screenshots/messages.json; ReadmeTests regenerates them (no Chrome needed)
and fails when they differ, so a changed message can't leave a stale screenshot.  Only changed scenes are redrawn.
Sample data only: the repo is public.  Needs Google Chrome (or Chromium); Pillow, if installed, trims the images.
"""
from __future__ import annotations

import contextlib
import html
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import poller  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
NOW = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)  # 12:00 in Toronto: check-in time
CHROME = [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"), Path("/usr/bin/google-chrome"),
          Path("/usr/bin/chromium"), Path("/usr/bin/chromium-browser")]

RAW = json.loads((ROOT / "targets.json").read_text(encoding="utf-8"))
TD = {"name": "TD", "ats": "workday", "slug": "td.wd3/TD_Bank_Careers", "priority": True}
OKTA = {"name": "Okta", "ats": "greenhouse", "slug": "okta", "priority": True}
WEALTHSIMPLE = {"name": "Wealthsimple", "ats": "ashby", "slug": "wealthsimple", "priority": True}
MANULIFE = {"name": "Manulife", "ats": "workday", "slug": "manulife.wd3/MFCJH_Jobs"}
COMPANIES = [TD, OKTA, WEALTHSIMPLE, MANULIFE]


RAW_CFG = {**RAW, "companies": COMPANIES}
CFG = poller.build_config(RAW_CFG)
SEARCHES = """\
🎓 Alumni | https://www.linkedin.com/school/example-university/people/
💼 Ex-colleagues | https://www.linkedin.com/search/results/people/?pastCompany=%5B%22example%22%5D&geoUrn=%5B%22example%22%5D
🧑‍💼 Recruiters | https://www.linkedin.com/search/results/people/?geoUrn=%5B%22example%22%5D&keywords=%22%7Bcompany%7D%22%20AND%20%28recruiter%20OR%20%22talent%20acquisition%22%29
"""  # made up, like the jobs: yours go in the LINKEDIN_SEARCHES Actions secret, never in this repo
CFG.linkedin_searches = poller.referral_settings({"LINKEDIN_SEARCHES": SEARCHES})[0]


def job(company, title, location, ago, description="", day_only=False, **fields):
    slug = company["slug"]
    url = f"https://example.org/{slug.split('/')[0]}/{zlib.crc32(title.encode()) % 10**7}"
    j = poller.Job(company=company["name"], ats=company["ats"], slug=slug, id=f"{slug}-{title}", title=title,
                   location=location, apply_url=url + "/apply", details_url=url, posted_at=NOW - ago,
                   description=description, priority=company.get("priority", False), day_only=day_only, **fields)
    j.where = poller.judge_location(CFG, j.location)
    return j


JAVA = "Java 21, Spring Boot, Kafka event streaming, microservices on Kubernetes and AWS; payments and settlement."
JOBS = {
    "td": job(TD, "Senior Java Developer, TD Securities", "Toronto, Ontario", timedelta(hours=10), JAVA, day_only=True),
    "okta": job(OKTA, "Senior Software Engineer II, Identity Platform", "Toronto, Canada", timedelta(minutes=25),
                "Java, Kafka, distributed systems, AWS; access control and authorization at scale."),
    "ws": job(WEALTHSIMPLE, "Staff Backend Engineer, Money Movement", "Canada (Remote)", timedelta(hours=3),
              "Kotlin and Java services, event-driven, ledger and payments."),
    "manulife": job(MANULIFE, "Senior Quality Engineer", "Waterloo, Ontario, Canada | Toronto, Ontario",
                    timedelta(hours=34), "Test automation in Java; CI/CD.", day_only=True),
    "mgr": job(OKTA, "Engineering Manager, Workforce Identity", "Toronto, Canada", timedelta(days=1, hours=2), "Java."),
    "fe": job(WEALTHSIMPLE, "Senior Frontend Engineer, Trading", "Canada (Remote)", timedelta(days=2), "React, TypeScript."),
}


def capture(action):
    """The Telegram payloads `action` sends, with Telegram replaced by a list."""
    sent = []
    telegram = lambda token, payload: (sent.append(payload), (200, {"ok": True}))[1]  # noqa: E731
    with mock.patch.object(poller, "telegram_post", telegram), mock.patch.object(poller.time, "sleep", lambda s: None), \
            contextlib.redirect_stdout(io.StringIO()):
        action(poller.Notifier("TOKEN", "CHAT"))
    return sent


def scored(*jobs):
    poller.score_jobs(CFG, list(jobs), poller.Lookups(0))
    return jobs


def alerts(notifier):
    td, okta, manulife = scored(JOBS["td"], JOBS["okta"], JOBS["manulife"])
    for j in (td, okta, manulife):
        text, buttons = poller.format_alert(CFG, j, NOW)
        notifier.send(text, buttons, silent=CFG.quiet_below_hot and j.tier != poller.HOT)


def first_look(notifier):
    boards = []
    for company, jobs in ((TD, [JOBS["td"]]), (OKTA, [JOBS["okta"], JOBS["mgr"]]), (WEALTHSIMPLE, [JOBS["ws"], JOBS["fe"]])):
        boards.append((company, poller.new_board(), poller.Board(jobs, len(jobs) + 40)))
    poller.send_seed_digest(CFG, notifier, NOW, poller.local_date(NOW), boards, poller.Lookups(0))


def check_in(notifier):
    mgr, fe = scored(JOBS["mgr"], JOBS["fe"])
    state = poller.new_state()
    state["heartbeat"] = poller.local_date(NOW - timedelta(days=1))
    state["since_heartbeat"] = {"alerts": 14, "hot": 4}
    boards = state["boards"] = {poller.board_key(company): poller.new_board() for company in COMPANIES}
    boards[poller.board_key(OKTA)]["pending"] = {"m": {**poller.snapshot(mgr), "queued": "2026-12-01"}}
    boards[poller.board_key(WEALTHSIMPLE)]["pending"] = {"f": {**poller.snapshot(fe), "queued": "2026-12-01"}}
    boards[poller.board_key(MANULIFE)].update(fails=2, last_error="HTTP 503")
    poller.send_heartbeat(CFG, state, notifier, NOW)


def warnings(notifier):
    key = poller.board_key(MANULIFE)
    notifier.send(poller.failed_text("Manulife", key, poller.FetchError("HTTP 404", 404)))
    notifier.send(poller.recovered_text("Manulife", key))
    notifier.send(poller.empty_text("Okta", poller.board_key(OKTA)))
    state = {"workday_limited": poller.FAIL_ALERT_AT - 1}
    poller.track_workday_limit(state, notifier, True, False)
    poller.track_workday_limit(state, notifier, False, True)


def config_check(notifier, broken=False):
    with tempfile.TemporaryDirectory() as tmp:
        path, previous = Path(tmp) / "targets.json", Path(tmp) / "previous.json"
        path.write_text(json.dumps(RAW_CFG), encoding="utf-8")
        previous.write_text(json.dumps({**RAW_CFG, "companies": COMPANIES[:3]}), encoding="utf-8")  # the edit added Manulife
        boards = ((TD, [JOBS["td"]]), (OKTA, [JOBS["okta"], JOBS["mgr"]]), (WEALTHSIMPLE, [JOBS["ws"], JOBS["fe"]]),
                  (MANULIFE, [JOBS["manulife"]]))
        results = {poller.board_key(company): poller.Board(found, len(found) + 30) for company, found in boards}
        if broken:
            results[poller.board_key(OKTA)] = poller.FetchError("HTTP 404", 404)
        # the sample alert reads the secrets like the real check: set both, so a developer's own never reach the repo
        secrets = {"LINKEDIN_SEARCHES": SEARCHES, "REFERRAL_MESSAGES": ""}
        with mock.patch.object(poller, "fetch_boards", lambda *a, **k: results), mock.patch.dict(os.environ, secrets):
            poller.run_check(str(path), notifier, now=NOW, previous=None if broken else str(previous))


def config_failed(notifier):
    config_check(notifier, broken=True)


SCENES = {  # file name -> (caption, how to make the messages)
    "alerts": ("Job alerts", alerts),
    "first-look": ("First poll of a new board", first_look),
    "check-in": ("Daily check-in (12:00)", check_in),
    "warnings": ("Health warnings", warnings),
    "config-check": ("After editing targets.json", config_check),
    "config-failed": ("A targets.json mistake", config_failed),
}

PAGE = """<!doctype html><meta charset="utf-8"><style>
body {{ margin: 0; background: #b7cfa3; font: 15px/1.38 -apple-system, "Segoe UI", Roboto, sans-serif; width: 420px; }}
.top {{ background: #fff; padding: 10px 14px; font-weight: 600; border-bottom: 1px solid #d5d5d5; }}
.top span {{ display: block; font-weight: 400; color: #8a8a8a; font-size: 13px; }}
.chat {{ padding: 10px 10px 14px; }}
.msg {{ background: #fff; border-radius: 12px 12px 12px 4px; padding: 7px 10px 6px; margin-top: 10px; max-width: 360px;
       box-shadow: 0 1px 1px rgba(0,0,0,.15); white-space: pre-wrap; word-wrap: break-word; color: #000; }}
.msg a {{ color: #2a7ac0; text-decoration: none; }}
.meta {{ text-align: right; color: #9aa59a; font-size: 12px; margin-top: 2px; }}
.keys {{ max-width: 380px; display: grid; gap: 3px; margin-top: 3px; }}
.row {{ display: flex; gap: 3px; }}
.key {{ flex: 1; background: rgba(60,90,50,.38); color: #fff; text-align: center; padding: 7px 4px; border-radius: 8px;
       font-size: 14px; font-weight: 500; }}
</style><div class="top">ATS Radar<span>bot · {caption}</span></div><div class="chat">{messages}</div>"""


def bubble(message, minute):
    keys = "".join('<div class="row">' + "".join(f'<div class="key">{html.escape(k["text"])}</div>' for k in row)
                   + "</div>" for row in (message.get("reply_markup") or {}).get("inline_keyboard", []))
    sound = "🔕 silent" if message.get("disable_notification") else "🔔"
    return (f'<div class="msg">{message["text"]}<div class="meta">{sound} · 12:{minute:02d}</div></div>'
            + (f'<div class="keys">{keys}</div>' if keys else ""))


def trim(png):
    """Cut the empty background below the last message (only if Pillow is installed)."""
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return
    image = Image.open(png).convert("RGB")
    background = Image.new("RGB", image.size, image.getpixel((image.width - 1, image.height - 1)))
    box = ImageChops.difference(image, background).getbbox()
    if box:
        image.crop((0, 0, image.width, min(image.height, box[3] + 28))).save(png)


TEXTS = OUT / "messages.json"


def scene_messages():
    """{scene: [the Telegram payloads it sends]}: what the screenshots show, and what ReadmeTests compares."""
    return {name: capture(action) for name, (_, action) in SCENES.items()}


def main():
    chrome = next((str(p) for p in CHROME if p.exists()), None) or shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        sys.exit("Chrome or Chromium is needed to render the screenshots")
    OUT.mkdir(parents=True, exist_ok=True)
    before = json.loads(TEXTS.read_text(encoding="utf-8")) if TEXTS.exists() else {}
    current = scene_messages()
    with tempfile.TemporaryDirectory() as tmp:
        for name, (caption, _) in SCENES.items():
            png = OUT / f"{name}.png"
            if before.get(name) == current[name] and png.exists():
                continue  # unchanged: keep the image (and the repo) as it is
            messages = "".join(bubble(m, i + 1) for i, m in enumerate(current[name]))
            page = Path(tmp) / f"{name}.html"
            page.write_text(PAGE.format(caption=html.escape(caption), messages=messages), encoding="utf-8")
            subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=2",
                            "--window-size=420,2200", f"--screenshot={png}", page.as_uri()],
                           check=True, capture_output=True, timeout=60)
            trim(png)
            print(f"wrote {png.relative_to(ROOT)}")
    TEXTS.write_text(json.dumps(current, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

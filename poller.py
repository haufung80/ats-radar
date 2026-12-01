#!/usr/bin/env python3
"""ATS Radar: poll public Greenhouse / Lever / Ashby job boards and push new matching roles to Telegram.

Standard library only (Python 3.11+).  Modes:
    python3 poller.py             poll, alert, update state.json   (what poll.yml runs)
    python3 poller.py --check     validate targets.json against the live boards (what validate.yml runs)
    python3 poller.py --dry-run   print current matches with fit scores; no Telegram, no state
"""
from __future__ import annotations

import argparse
import gzip
import html
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

USER_AGENT = "ats-radar/1.0"
HTTP_TIMEOUT = 12          # seconds
HOST_GAP = 0.5             # minimum seconds between requests to one host
FETCH_BUDGET = 150         # seconds one host's boards may take; the rest are skipped so the run finishes
SEND_GAP = 1.0             # seconds between Telegram messages
TZ = ZoneInfo("America/Toronto")
HEARTBEAT_HOUR = 8         # local hour of the daily check-in
FAIL_ALERT_AT = 3          # consecutive failed fetches before a board is reported
PRUNE_DAYS = 60            # forget ids that left a board this long ago
TELEGRAM_LIMIT = 4096
DIGEST_MAX = 60            # roles listed in one digest; longer digests are split across messages
STATE_VERSION = 1
ATS_NAMES = ("greenhouse", "lever", "ashby")
REMOTE_WORDS = ("remote", "anywhere", "distributed", "work from home")
WORKPLACE_WORDS = (*REMOTE_WORDS, "hybrid", "in-office", "in office", "on-site", "onsite", "multiple locations")
SENT, RETRY = "sent", "retry"

GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{slug}"
ENDPOINTS = {
    "greenhouse": GREENHOUSE_API + "/jobs",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
GREENHOUSE_APPLY = "https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={id}"
LINKEDIN_PEOPLE = "https://www.linkedin.com/search/results/people/?keywords={company}&network=%5B%22F%22%2C%22S%22%5D"


class FetchError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class ConfigError(Exception):
    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


class StateError(Exception):
    pass


class TelegramFatal(Exception):
    """Bad token or chat: retrying can never work, so the run must fail loudly."""


def word_regex(words):
    """Case-insensitive whole-word matcher: 'java' matches 'Java' but not 'JavaScript'."""
    alternatives = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)" if alternatives else r"(?!)", re.IGNORECASE)


LETTER = re.compile(r"[^\W\d_]")
TAG = re.compile(r"<[^>]+>")
REMOTE = word_regex(REMOTE_WORDS)
WORKPLACE = word_regex(WORKPLACE_WORDS)


# --------------------------------------------------------------------------- config

@dataclass
class Config:
    role: re.Pattern
    exclude: re.Pattern
    junior: re.Pattern
    senior: re.Pattern
    places: re.Pattern
    regions: re.Pattern
    remote_or_region: re.Pattern
    skills: list            # [(word, pattern, weight)]
    priority_bonus: int
    hot_score: int
    quiet_below_hot: bool
    max_per_run: int
    digest_days: int
    companies: list


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_config(raw):
    """Return a list of human-readable problems (empty when the config is valid)."""
    if not isinstance(raw, dict):
        return ["top level must be a JSON object"]
    problems = []

    def section(name):
        value = raw.get(name)
        if not isinstance(value, dict):
            problems.append(f'"{name}" must be an object')
            return {}
        return value

    filters = section("filters")
    for key in ("role", "exclude", "junior", "senior", "places", "remote_regions"):
        value = filters.get(key)
        if not isinstance(value, list) or not all(isinstance(w, str) and w.strip() for w in value):
            problems.append(f"filters.{key} must be a list of non-empty strings")
    scoring = section("scoring")
    skills = scoring.get("skills")
    if not isinstance(skills, dict) or not all(k.strip() and _is_int(v) for k, v in skills.items()):
        problems.append("scoring.skills must map words to integer weights")
    for key in ("priority_bonus", "hot_score"):
        if not _is_int(scoring.get(key)):
            problems.append(f"scoring.{key} must be an integer")
    alerts = section("alerts")
    if not isinstance(alerts.get("quiet_below_hot"), bool):
        problems.append("alerts.quiet_below_hot must be true or false")
    for key in ("max_per_run", "digest_days"):
        if not _is_int(alerts.get(key)) or alerts[key] < 1:
            problems.append(f"alerts.{key} must be an integer >= 1")

    companies = raw.get("companies")
    if not isinstance(companies, list) or not companies:
        problems.append('"companies" must be a non-empty list')
        return problems
    seen = set()
    for index, company in enumerate(companies, 1):
        if not isinstance(company, dict):
            problems.append(f"companies[{index}] must be an object")
            continue
        name = company.get("name")
        has_name = isinstance(name, str) and bool(name.strip())
        label = f'company "{name}"' if has_name else f"companies[{index}]"
        if not has_name:
            problems.append(f"{label} needs a non-empty name")
        if company.get("ats") not in ATS_NAMES:
            problems.append(f'{label}: ats must be one of {", ".join(ATS_NAMES)}')
        slug = company.get("slug")
        if not isinstance(slug, str) or not re.fullmatch(r"[\w.-]+", slug):
            problems.append(f"{label}: slug must be letters, digits, '.', '_' or '-'")
        if "priority" in company and not isinstance(company["priority"], bool):
            problems.append(f"{label}: priority must be true or false")
        if isinstance(slug, str) and company.get("ats") in ATS_NAMES:
            if (company["ats"], slug) in seen:
                problems.append(f"{label}: duplicate board {company['ats']}/{slug}")
            seen.add((company["ats"], slug))
    return problems


def load_config(path):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError([f"{path} not found"]) from None
    except json.JSONDecodeError as e:
        raise ConfigError([f"invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}"]) from None
    problems = validate_config(raw)
    if problems:
        raise ConfigError(problems)
    filters, scoring, alerts = raw["filters"], raw["scoring"], raw["alerts"]
    return Config(
        role=word_regex(filters["role"]),
        exclude=word_regex(filters["exclude"]),
        junior=word_regex(filters["junior"]),
        senior=word_regex(filters["senior"]),
        places=word_regex(filters["places"]),
        regions=word_regex(filters["remote_regions"]),
        remote_or_region=word_regex([*REMOTE_WORDS, *filters["remote_regions"]]),
        skills=[(name, word_regex([name]), weight) for name, weight in scoring["skills"].items()],
        priority_bonus=scoring["priority_bonus"],
        hot_score=scoring["hot_score"],
        quiet_below_hot=alerts["quiet_below_hot"],
        max_per_run=alerts["max_per_run"],
        digest_days=alerts["digest_days"],
        companies=raw["companies"],
    )


def board_key(company):
    return f"{company['ats']}/{company['slug']}"


# --------------------------------------------------------------------------- postings

@dataclass(eq=False)  # identity hash: jobs are tracked in sets
class Job:
    company: str
    ats: str
    slug: str
    id: str
    title: str
    location: str
    apply_url: str
    details_url: str = ""
    posted_at: datetime | None = None
    description: str = ""
    priority: bool = False
    score: int = 0
    skills: list = field(default_factory=list)


def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


def html_to_text(markup):
    return clean(TAG.sub(" ", html.unescape(markup or "")))


def join_parts(*parts):
    return " | ".join(dict.fromkeys(filter(None, map(clean, parts))))


def parse_dt(value):
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value / 1000, timezone.utc)
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _job(company, ats, **fields):
    return Job(company=company["name"], ats=ats, slug=company["slug"], priority=company.get("priority", False), **fields)


def _parse_greenhouse(company, payload):
    return [
        _job(company, "greenhouse", id=str(j["id"]), title=clean(j.get("title")),
             location=clean((j.get("location") or {}).get("name")),
             apply_url=GREENHOUSE_APPLY.format(slug=company["slug"], id=j["id"]),
             details_url=j.get("absolute_url") or "", posted_at=parse_dt(j.get("first_published")))
        for j in payload["jobs"]
    ]


def _parse_lever(company, payload):
    if not isinstance(payload, list):
        raise TypeError("expected a list of postings")
    jobs = []
    for j in payload:
        categories = j.get("categories") or {}
        location = join_parts(categories.get("location"), *(categories.get("allLocations") or []),
                              "Remote" if j.get("workplaceType") == "remote" else "",
                              "Canada" if (j.get("country") or "").upper() == "CA" else "")
        description = " ".join([j.get("descriptionPlain") or "", j.get("additionalPlain") or "",
                                *(html_to_text(x.get("content")) for x in j.get("lists") or [])])
        hosted = j.get("hostedUrl") or ""
        jobs.append(_job(company, "lever", id=str(j["id"]), title=clean(j.get("text")), location=location,
                         apply_url=j.get("applyUrl") or hosted, details_url=hosted,
                         posted_at=parse_dt(j.get("createdAt")), description=clean(description)))
    return jobs


def _parse_ashby(company, payload):
    jobs = []
    for j in payload["jobs"]:
        if j.get("isListed") is False:
            continue
        country = ((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry")
        location = join_parts(j.get("location"), *(s.get("location") for s in j.get("secondaryLocations") or []),
                              "Remote" if j.get("isRemote") else "", country)
        job_url = j.get("jobUrl") or ""
        jobs.append(_job(company, "ashby", id=str(j["id"]), title=clean(j.get("title")), location=location,
                         apply_url=j.get("applyUrl") or job_url, details_url=job_url,
                         posted_at=parse_dt(j.get("publishedAt")),
                         description=clean(j.get("descriptionPlain")) or html_to_text(j.get("descriptionHtml"))))
    return jobs


PARSERS = {"greenhouse": _parse_greenhouse, "lever": _parse_lever, "ashby": _parse_ashby}


def parse_jobs(ats, company, payload):
    """Normalize one board's API payload into Jobs."""
    return PARSERS[ats](company, payload)


# --------------------------------------------------------------------------- HTTP

def http_get_json(url):
    """GET a JSON document (gzip when the server offers it); one retry after 2 s on timeouts and 5xx."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"}
    failure = None
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=HTTP_TIMEOUT) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
            return json.loads(body)
        except urllib.error.HTTPError as e:
            failure = FetchError(f"HTTP {e.code}", e.code)
            if e.code < 500:
                raise failure from None
        except ValueError as e:
            raise FetchError(f"bad JSON ({e})") from None
        except (OSError, EOFError, zlib.error, http.client.HTTPException) as e:  # timeouts, resets, bad gzip
            failure = FetchError(f"{type(e).__name__}: {e}")
        if attempt == 1:
            time.sleep(2)
    raise failure


_host_lock = threading.Lock()
_host_ready = {}


def get_json(url):
    """http_get_json, spaced at least HOST_GAP seconds apart per host (safe across threads)."""
    host = urllib.parse.urlsplit(url).netloc
    with _host_lock:
        now = time.monotonic()
        wait = max(0.0, _host_ready.get(host, 0.0) - now)
        _host_ready[host] = now + wait + HOST_GAP
    if wait:
        time.sleep(wait)
    return http_get_json(url)


def check_parsed(jobs):
    """Raise FetchError when postings come out without ids, titles, apply links or locations.

    That means the API changed shape. Reporting it as a failure is the point: otherwise every posting would
    quietly stop matching and the board would look like it simply has no news.
    """
    broken = sum(1 for job in jobs if not (job.id and job.title and is_http_url(job.apply_url)))
    if broken * 2 > len(jobs):
        raise FetchError(f"unexpected payload: {broken} of {len(jobs)} postings lack an id, title or apply link")
    unplaced = sum(1 for job in jobs if not job.location)
    if len(jobs) >= 5 and unplaced * 10 > len(jobs) * 9:
        raise FetchError(f"unexpected payload: {unplaced} of {len(jobs)} postings have no location")


def fetch_board(company):
    payload = get_json(ENDPOINTS[company["ats"]].format(slug=company["slug"]))
    try:
        jobs = parse_jobs(company["ats"], company, payload)
    except (KeyError, TypeError, AttributeError, ValueError) as e:
        raise FetchError(f"unexpected payload ({type(e).__name__}: {e})") from None
    check_parsed(jobs)
    return jobs


def fetch_boards(companies):
    """Fetch every board; the three ATS hosts run in parallel, each one sequentially.

    Returns {board_key: [Job] | FetchError} so one broken board never aborts the run.
    """
    by_ats = {}
    for company in companies:
        by_ats.setdefault(company["ats"], []).append(company)

    def worker(group):
        results, started = {}, time.monotonic()
        for company in group:
            key = board_key(company)
            if time.monotonic() - started > FETCH_BUDGET:
                results[key] = FetchError("skipped: host too slow this run")
                continue
            try:
                results[key] = fetch_board(company)
            except FetchError as e:
                results[key] = e
            except Exception as e:  # noqa: BLE001 - a bug in one parser must not stop the other boards
                results[key] = FetchError(f"{type(e).__name__}: {e}")
        return results

    merged = {}
    with ThreadPoolExecutor(max_workers=max(1, len(by_ats))) as pool:
        for part in pool.map(worker, by_ats.values()):
            merged.update(part)
    return merged


def greenhouse_offices(slug):
    """{job id: [office names]}, or None when the lookup failed."""
    try:
        payload = get_json(GREENHOUSE_API.format(slug=slug) + "/offices")
        names = {}
        for office in payload["offices"]:
            for department in office.get("departments", []):
                for job in department.get("jobs", []):
                    names.setdefault(str(job["id"]), []).append(clean(office.get("name")))
        return names
    except (FetchError, AttributeError, KeyError, TypeError):
        return None


def greenhouse_description(slug, job_id):
    try:
        url = f"{GREENHOUSE_API.format(slug=slug)}/jobs/{urllib.parse.quote(str(job_id))}"
        return html_to_text(get_json(url).get("content"))
    except (FetchError, AttributeError):
        return ""


# --------------------------------------------------------------------------- matching and scoring

def title_ok(cfg, title):
    return bool(cfg.role.search(title)) and not cfg.exclude.search(title) \
        and bool(cfg.senior.search(title) or not cfg.junior.search(title))


def location_ok(cfg, location):
    if cfg.places.search(location):
        return True
    if not LETTER.search(location):
        return False
    if not LETTER.search(cfg.remote_or_region.sub("", location)):
        return True  # nothing but remote/region words: "Remote", "Canada", "Remote (Canada)"
    return bool(cfg.regions.search(location) and REMOTE.search(location))


def names_a_place(location):
    """False for 'Hybrid', 'Remote', '' ...: words that say nothing about where the job is."""
    return bool(LETTER.search(WORKPLACE.sub("", location)))


def select_matches(cfg, jobs):
    """(matched, undecided): jobs passing the title and location rules, and jobs that could not be judged.

    A Greenhouse job whose location names no place (Cloudflare lists "Hybrid") gets its office names
    appended first, one /offices request per board.  If that lookup fails the job is undecided: callers
    must not record it as seen, so the next run judges it again.
    """
    offices = {}  # board slug -> {job id: [office names]}, or None when the lookup failed
    matched, undecided = [], []
    for job in jobs:
        if not title_ok(cfg, job.title):
            continue
        if job.ats == "greenhouse" and not names_a_place(job.location):
            if job.slug not in offices:
                offices[job.slug] = greenhouse_offices(job.slug)
            if offices[job.slug] is None:
                undecided.append(job)
                continue
            job.location = join_parts(job.location, *offices[job.slug].get(job.id, []))
        if location_ok(cfg, job.location):
            matched.append(job)
    return matched, undecided


def score_job(cfg, job):
    """Fit score from the title and description (call score_jobs to fetch missing descriptions first)."""
    text = f"{job.title}\n{job.description}"
    found = [(weight, name) for name, pattern, weight in cfg.skills if pattern.search(text)]
    job.skills = [name for _, name in sorted(found, key=lambda item: -item[0])]
    job.score = sum(weight for weight, _ in found) + (cfg.priority_bonus if job.priority else 0)


def is_hot(cfg, job):
    return job.score >= cfg.hot_score


def timestamp(job):
    return job.posted_at.timestamp() if job.posted_at else 0.0


def is_recent(job, now, days):
    return job.posted_at is not None and now - job.posted_at <= timedelta(days=days)


def rank_key(job):
    return (-job.score, -timestamp(job))


def score_jobs(cfg, jobs):
    """Score each job; Greenhouse descriptions are not in the board listing, so fetch them here."""
    for job in jobs:
        if job.ats == "greenhouse" and not job.description:
            job.description = greenhouse_description(job.slug, job.id)
        score_job(cfg, job)


def newest_first(jobs):
    return sorted(jobs, key=lambda job: -timestamp(job))


def rank_recent(cfg, jobs, now, days):
    """Jobs posted within `days`, scored, best fit first."""
    recent = [job for job in jobs if is_recent(job, now, days)]
    score_jobs(cfg, recent)
    return sorted(recent, key=rank_key)


# --------------------------------------------------------------------------- Telegram

def telegram_post(token, payload):
    """POST sendMessage; returns (http status, body).  Status 0 means the network failed."""
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (OSError, ValueError, http.client.HTTPException) as e:
        return 0, {"description": type(e).__name__}


def esc(text, quote=False):
    return html.escape(str(text), quote=quote)


def strip_tags(markup):
    return html.unescape(TAG.sub("", markup))


class Notifier:
    """Sends Telegram messages; with no token it prints them instead (dry-run, local checks)."""

    def __init__(self, token=None, chat_id=None):
        self.token, self.chat_id = token, chat_id
        self.live = bool(token and chat_id)

    def send(self, text, buttons=None, silent=False):
        """Returns SENT or RETRY.  Raises TelegramFatal when the bot token or chat is wrong."""
        if not self.live:
            print(f"[telegram{' (silent)' if silent else ''}] {strip_tags(text)}")
            for row in buttons or []:
                print("    " + "   ".join(f"[{b['text']}] {b['url']}" for b in row))
            return SENT
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True}, "disable_notification": silent}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        status, body = self._post(payload)
        if status == 429:
            time.sleep(min(int((body.get("parameters") or {}).get("retry_after", 1)), 60))
            status, body = self._post(payload)
        if status == 400:  # Telegram rejected the markup: say it in plain text rather than lose the alert
            print(f"telegram 400 ({body.get('description')}); resending as plain text")
            urls = "\n".join(row[0]["url"] for row in buttons or [])
            fallback = {k: v for k, v in payload.items() if k not in ("parse_mode", "reply_markup")}
            fallback["text"] = f"{strip_tags(text)}\n{urls}".strip()
            status, body = self._post(fallback)
            if status == 400:
                return SENT  # nothing more to try; do not loop on this one forever
        return SENT if status == 200 else RETRY

    def _post(self, payload):
        status, body = telegram_post(self.token, payload)
        description = str(body.get("description", ""))
        if status in (401, 403, 404) or (status == 400 and re.search(r"chat not found|chat_id is empty", description, re.I)):
            raise TelegramFatal(f"Telegram rejected the bot token or chat ({status}: {description or 'no details'})")
        return status, body


# --------------------------------------------------------------------------- message formatting

UNIT_WORDS = {"m": "min", "h": "h", "d": "d"}


def _age(posted_at, now):
    """(amount, unit) with unit m/h/d, or None when the posting has no date."""
    if posted_at is None:
        return None
    seconds = max(0, (now - posted_at).total_seconds())
    if seconds < 3600:
        return int(seconds // 60), "m"
    if seconds < 48 * 3600:
        return int(seconds // 3600), "h"
    return int(seconds // 86400), "d"


def format_age(posted_at, now):
    age = _age(posted_at, now)
    if age is None:
        return ""
    amount, unit = age
    return "just now" if unit == "m" and amount < 2 else f"{amount} {UNIT_WORDS[unit]} ago"


def short_age(posted_at, now):
    age = _age(posted_at, now)
    return "?" if age is None else f"{age[0]}{age[1]}"


def place_label(cfg, location):
    """Why the job matched: the place found, or 'Remote · <region>'."""
    place = cfg.places.search(location)
    if place:
        return place.group(0).upper() if len(place.group(0)) <= 3 else place.group(0).title()
    region = cfg.regions.search(location)
    if not region:
        return "Remote (country not stated)"
    label = region.group(0).title()
    return f"Remote · {label}" if REMOTE.search(location) else label


def is_http_url(url):
    return urllib.parse.urlsplit(url or "").scheme in ("http", "https")


def alert_buttons(job):
    rows = []
    if is_http_url(job.apply_url):
        rows.append([{"text": "Apply ↗", "url": job.apply_url}])
    second = [{"text": "Referrals", "url": LINKEDIN_PEOPLE.format(company=urllib.parse.quote(job.company, safe=""))}]
    if is_http_url(job.details_url) and job.details_url != job.apply_url:
        second.append({"text": "Details", "url": job.details_url})
    return [*rows, second]


def format_alert(cfg, job, now, prefix=""):
    """(text, inline keyboard) for one job."""
    meta = [f"📍 {esc(place_label(cfg, job.location))}"]
    age = format_age(job.posted_at, now)
    if age:
        meta.append(f"🕒 posted {age}")
    skills = " · ".join(esc(s) for s in job.skills[:5])
    text = "\n".join([
        f"{prefix}{'🔥' if is_hot(cfg, job) else '✅'} <b>{esc(job.company)}</b> · {esc(job.title[:150])}",
        " · ".join(meta),
        f"🧩 {skills} — fit {job.score}" if skills else f"🧩 fit {job.score}",
    ])
    return text, alert_buttons(job)


def digest_lines(cfg, jobs, now):
    return [f'• <a href="{esc(j.apply_url, quote=True)}">{esc(j.title[:100])}</a> · {esc(j.company)} · '
            f'{esc(place_label(cfg, j.location))} · {short_age(j.posted_at, now)}{" 🔥" if is_hot(cfg, j) else ""}'
            for j in jobs]


def chunk_message(header, lines, limit=TELEGRAM_LIMIT):
    """Header plus lines, split into messages that fit Telegram's length limit."""
    messages, current = [], header
    for line in lines:
        if len(current) + 1 + len(line) > limit:
            messages.append(current)
            current = line
        else:
            current += "\n" + line
    return [*messages, current]


def send_chunks(notifier, messages, silent=False):
    """Send messages one second apart; False as soon as one is not delivered."""
    for index, message in enumerate(messages):
        if index:
            time.sleep(SEND_GAP)
        if notifier.send(message, silent=silent) != SENT:
            return False
    return True


def bullets(items, limit=3500):
    lines, total = [], 0
    for index, item in enumerate(items):
        line = f"• {esc(item)}"
        if total + len(line) > limit:
            lines.append(f"… and {len(items) - index} more")
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


def plural(count, noun, many=None):
    return f"{count} {noun if count == 1 else many or noun + 's'}"


# --------------------------------------------------------------------------- state

def new_state():
    return {"version": STATE_VERSION, "heartbeat": None, "since_heartbeat": {"alerts": 0, "hot": 0}, "boards": {}}


def new_board():
    return {"seeded": None, "fails": 0, "last_error": None, "empty_warned": False, "jobs": {}}


def load_state(path):
    file = Path(path)
    if not file.exists():
        return new_state()
    try:
        state = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as e:
        raise StateError(f"{path} is not valid JSON ({e}); fix it or delete it to re-seed") from None
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION or not isinstance(state.get("boards"), dict):
        raise StateError(f"{path} has an unexpected layout; fix it or delete it to re-seed")
    state.setdefault("heartbeat", None)
    state.setdefault("since_heartbeat", {"alerts": 0, "hot": 0})
    state["boards"] = {key: {**new_board(), **board} for key, board in state["boards"].items()}
    return state


def save_state(path, state):
    """Write state.json only when it changed (keeps commits and diffs small).  Returns True if written."""
    text = json.dumps(state, sort_keys=True, indent=1) + "\n"
    file = Path(path)
    if file.exists() and file.read_text(encoding="utf-8") == text:
        return False
    file.write_text(text, encoding="utf-8")
    return True


def local_date(moment):
    return moment.astimezone(TZ).date().isoformat()


def heartbeat_due(last_date, now):
    return now.astimezone(TZ).hour >= HEARTBEAT_HOUR and local_date(now) > last_date


# --------------------------------------------------------------------------- poll

def poll_once(cfg, state, notifier, now):
    today = local_date(now)
    prune_before = local_date(now - timedelta(days=PRUNE_DAYS))
    boards = state["boards"]
    wanted = {board_key(c) for c in cfg.companies}
    for key in [k for k in boards if k not in wanted]:
        del boards[key]  # removed from targets.json; re-adding it later re-seeds it

    results = fetch_boards(cfg.companies)
    seeded, new_jobs = [], []  # [(company, board, jobs)] boards seen for the first time; [(job, board)] the rest
    for company in cfg.companies:
        key, name = board_key(company), esc(company["name"])
        board = boards.setdefault(key, new_board())
        outcome = results[key]
        if isinstance(outcome, FetchError):
            board["fails"] += 1
            board["last_error"] = str(outcome)
            print(f"{key}: {outcome} (failure {board['fails']})")
            if board["fails"] == FAIL_ALERT_AT:
                hint = " — board moved? check the ATS and slug" if outcome.status == 404 else ""
                notifier.send(f"⚠️ <b>{name}</b> ({esc(key)}) failed {FAIL_ALERT_AT} runs in a row: {esc(outcome)}{hint}")
            continue
        if board["fails"] >= FAIL_ALERT_AT:
            notifier.send(f"✅ <b>{name}</b> ({esc(key)}) is reachable again")
        board["fails"], board["last_error"] = 0, None
        if board["seeded"] is None:  # first sight of this board: alert on nothing; the digest remembers it
            seeded.append((company, board, outcome))
            continue
        if not outcome:
            if board["jobs"] and not board["empty_warned"]:
                board["empty_warned"] = True
                notifier.send(f"⚠️ Health Check: <b>{name}</b> ({esc(key)}) returned 0 jobs")
            continue
        board["empty_warned"] = False
        ids = {job.id for job in outcome}
        new_jobs.extend((job, board) for job in outcome if job.id not in board["jobs"])
        board["jobs"] = {i: d for i, d in board["jobs"].items() if i in ids or d >= prune_before}

    matched, undecided = map(set, select_matches(cfg, [job for job, _ in new_jobs]))
    for job, board in new_jobs:
        if job not in matched and job not in undecided:
            board["jobs"][job.id] = today  # not a match: never alert on it
    if undecided:
        print(f"{len(undecided)} postings left for the next run: Greenhouse office lookup failed")
    queue = [(job, board) for job, board in new_jobs if job in matched]
    score_jobs(cfg, [job for job, _ in queue])

    sent, hot = deliver_alerts(cfg, notifier, now, today, queue)
    counts = state["since_heartbeat"]
    counts["alerts"] += sent
    counts["hot"] += hot
    if seeded:
        send_seed_digest(cfg, notifier, now, today, seeded)
    send_heartbeat(cfg, state, notifier, now)
    failing = sum(1 for b in boards.values() if b["fails"])
    print(f"boards: {len(cfg.companies) - failing} ok, {failing} failing · new postings {len(new_jobs)} "
          f"· matches {len(queue)} · alerts sent {sent}")


def deliver_alerts(cfg, notifier, now, today, queue):
    """Send one alert per distinct posting, best fit first; returns (alerts sent, how many were hot).

    A job is remembered only after Telegram accepts its alert, so a failed send is retried next run.
    """
    groups = {}  # insertion order follows the sort, so each group starts with its best member
    for job, board in sorted(queue, key=lambda member: rank_key(member[0])):
        # one alert per identical posting (same company, title and text, e.g. one requisition per country);
        # different openings that merely share a title each get their own alert
        groups.setdefault((job.company.lower(), job.title.lower(), job.description or job.id), []).append((job, board))
    ranked = list(groups.values())

    def remember(members):
        for job, board in members:
            board["jobs"][job.id] = today

    sent = hot = 0
    for index, members in enumerate(ranked[:cfg.max_per_run]):
        job = members[0][0]
        if index:
            time.sleep(SEND_GAP)
        text, buttons = format_alert(cfg, job, now)
        if notifier.send(text, buttons, silent=cfg.quiet_below_hot and not is_hot(cfg, job)) != SENT:
            print("telegram unavailable; unsent alerts are retried next run")
            return sent, hot
        remember(members)
        sent += 1
        hot += is_hot(cfg, job)

    overflow = ranked[cfg.max_per_run:]
    if overflow:
        header = f"➕ {plural(len(overflow), 'more match', 'more matches')} beyond the limit of {cfg.max_per_run} per run:"
        lines = digest_lines(cfg, newest_first(members[0][0] for members in overflow), now)
        if send_chunks(notifier, chunk_message(header, lines), silent=True):
            for members in overflow:
                remember(members)
    return sent, hot


def send_seed_digest(cfg, notifier, now, today, seeded):
    """Announce boards seen for the first time; remember their postings only once Telegram has the message."""
    matches, undecided = select_matches(cfg, [job for _, _, jobs in seeded for job in jobs])
    undecided = set(undecided)
    recent = newest_first(rank_recent(cfg, matches, now, cfg.digest_days))  # scored for the 🔥, listed newest first
    names = [company["name"] for company, _, _ in seeded]
    shown = ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    header = f"👀 Now watching <b>{esc(shown)}</b> — {plural(len(matches), 'matching role')} open."
    lines = []
    if recent:
        header += f" Posted in the last {cfg.digest_days} days:"
        lines = digest_lines(cfg, recent[:DIGEST_MAX], now)
        if len(recent) > DIGEST_MAX:
            lines.append(f"… and {len(recent) - DIGEST_MAX} more: run python3 poller.py --dry-run --days {cfg.digest_days}")
    else:
        header += f" None posted in the last {cfg.digest_days} days."
    lines += [f"⚠️ <b>{esc(c['name'])}</b> ({esc(board_key(c))}): 0 jobs — wrong slug or ATS?"
              for c, _, jobs in seeded if not jobs]
    if send_chunks(notifier, chunk_message(header, lines)):
        for _, board, jobs in seeded:
            board["jobs"], board["seeded"] = {job.id: today for job in jobs if job not in undecided}, today


def send_heartbeat(cfg, state, notifier, now):
    """Daily silent check-in; if it stops arriving, polling has stopped."""
    if state["heartbeat"] is None:
        state["heartbeat"] = local_date(now)  # first run: the digest already announced we are watching
        return
    if not heartbeat_due(state["heartbeat"], now):
        return
    problems = []
    for company in cfg.companies:
        board = state["boards"][board_key(company)]
        if board["fails"]:
            problems.append(f"{company['name']}: {board['last_error']}")
        elif board["empty_warned"]:
            problems.append(f"{company['name']}: returned 0 jobs")
    total, counts = len(cfg.companies), state["since_heartbeat"]
    summary = f"{total - len(problems)}/{total}" if problems else str(total)
    text = f"📡 {summary} boards OK · {plural(counts['alerts'], 'alert')} since last check-in ({counts['hot']} 🔥)"
    text += "".join(f"\n⚠️ {esc(p)}" for p in problems)
    if notifier.send(text, silent=True) == SENT:
        state["heartbeat"], state["since_heartbeat"] = local_date(now), {"alerts": 0, "hot": 0}


def run_poll(config_path, state_path, notifier, now=None):
    now = now or datetime.now(timezone.utc)
    cfg = load_config(config_path)
    state = load_state(state_path)
    try:
        poll_once(cfg, state, notifier, now)
    finally:  # alerts already sent must never be sent again, even if this run crashes
        if save_state(state_path, state):
            print(f"{state_path} updated")
    return 0


# --------------------------------------------------------------------------- --check and --dry-run

def run_check(config_path, notifier, now=None):
    now = now or datetime.now(timezone.utc)
    try:
        cfg = load_config(config_path)
    except ConfigError as e:
        notifier.send("⚠️ targets.json validation failed:\n" + bullets(e.problems))
        return 1
    results = fetch_boards(cfg.companies)
    outcomes = [(company, results[board_key(company)]) for company in cfg.companies]
    errors = [f"{c['name']} ({board_key(c)}): {r}" for c, r in outcomes if isinstance(r, FetchError)]
    if errors:
        notifier.send("⚠️ targets.json validation failed:\n" + bullets(errors))
        return 1
    jobs = [job for _, r in outcomes for job in r]
    matches, _ = select_matches(cfg, jobs)
    empty = [f"⚠️ 0 jobs: <b>{esc(c['name'])}</b> ({esc(board_key(c))}); wrong slug or ATS?" for c, r in outcomes if not r]
    notifier.send("\n".join([f"✅ targets.json OK — {plural(len(cfg.companies), 'board')} · "
                             f"{plural(len(jobs), 'posting')} · {plural(len(matches), 'current match', 'current matches')}",
                             *empty]))
    if matches:  # a real alert, so the whole Telegram -> Safari -> autofill path can be tested
        best = max(matches, key=timestamp)
        score_jobs(cfg, [best])
        prefix = "🧪 <i>Sample from the config check: test Apply, but don't submit.</i>\n"
        text, buttons = format_alert(cfg, best, now, prefix=prefix)
        notifier.send(text, buttons, silent=True)
    return 0


def run_dry(config_path, days, now=None):
    now = now or datetime.now(timezone.utc)
    cfg = load_config(config_path)
    started = time.monotonic()
    results = fetch_boards(cfg.companies)
    print(f"fetched {len(results)} boards in {time.monotonic() - started:.0f}s")
    failed = 0
    for key, outcome in results.items():
        failed += isinstance(outcome, FetchError)
        print(f"  {key:30} {'ERROR ' + str(outcome) if isinstance(outcome, FetchError) else plural(len(outcome), 'job')}")
    jobs = [job for outcome in results.values() if not isinstance(outcome, FetchError) for job in outcome]
    matches, _ = select_matches(cfg, jobs)
    recent = rank_recent(cfg, matches, now, days)
    print(f"\n{len(jobs)} postings · {len(matches)} matches · {len(recent)} posted in the last {days} days\n")
    for job in recent:
        print(f"[{job.score:2}] {job.company:14} {job.title[:60]:60} {short_age(job.posted_at, now):>4}  "
              f"{place_label(cfg, job.location)}\n       {', '.join(job.skills[:6])}  {job.apply_url}")
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Poll ATS job boards and alert new matching roles on Telegram.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate targets.json against the live boards")
    mode.add_argument("--dry-run", action="store_true", help="print current matches; no Telegram, no state")
    parser.add_argument("--config", default="targets.json")
    parser.add_argument("--state", default="state.json")
    parser.add_argument("--days", type=int, default=30, help="--dry-run: only show jobs posted this recently")
    args = parser.parse_args(argv)
    notifier = Notifier(os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID"))
    try:
        if args.dry_run:
            return run_dry(args.config, args.days)
        if args.check:
            return run_check(args.config, notifier)
        if not notifier.live:
            print("error: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID", file=sys.stderr)
            return 2
        return run_poll(args.config, args.state, notifier)
    except ConfigError as e:
        print("error: invalid " + args.config + ":\n  " + "\n  ".join(e.problems), file=sys.stderr)
        return 1
    except (StateError, TelegramFatal) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

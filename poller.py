#!/usr/bin/env python3
"""ATS Radar: poll public Greenhouse / Lever / Ashby job boards and push new matching roles to Telegram.

Standard library only (Python 3.11+).  Modes:
    python3 poller.py             poll, alert, update state.json   (what poll.yml runs)
    python3 poller.py --check     validate targets.json against the live boards (what validate.yml runs)
    python3 poller.py --dry-run   print current matches with fit scores and tiers; no Telegram, no state
    python3 poller.py --audit     print the whole filtering funnel to spot over-filtering; no Telegram, no state

Matching, loose by design: a title passes when it names a role and has no `never` word (a junior-only title is out).
Everything that passes is scored (skills in the description, priority, penalties for weaker fits) into a tier:
🔥 alert with sound, ✅ silent alert, or 📥 the daily check-in digest.  A location passes when one of its
elements is in the GTA, or in Canada/Ontario, or remote in North America.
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
from collections import Counter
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
DEFAULT_CHECKIN_HOUR = 12  # local hour of the daily check-in (alerts.checkin_hour overrides it)
FAIL_ALERT_AT = 3          # consecutive failed fetches before a board is reported
PRUNE_DAYS = 60            # forget ids that left a board this long ago
TELEGRAM_LIMIT = 4096
DIGEST_MAX = 100           # roles listed in one digest; longer digests are split across messages
PENDING_MAX = 150          # weaker fits waiting for the check-in, across all boards
STATE_VERSION = 1
ATS_NAMES = ("greenhouse", "lever", "ashby")
REMOTE_WORDS = ("remote", "anywhere", "distributed", "work from home")
WORKPLACE_WORDS = (*REMOTE_WORDS, "hybrid", "in office", "on site", "onsite", "multiple locations")
HOME_REGIONS = ("canada", "ontario")         # a role here is open to you
HOME_CODES = {"ON": "ontario", "CAN": "canada"}  # their codes; matched case-sensitively, so "on" and "can" never count
OTHER_PROVINCES = ("british columbia", "alberta", "saskatchewan", "manitoba", "quebec", "québec", "nova scotia",
                   "new brunswick", "newfoundland", "labrador", "prince edward island", "yukon", "northwest territories",
                   "nunavut")
WIDE_REGIONS = ("north america", "americas")  # only counts when remote: may or may not include Canada
US_WORDS = ("us", "usa", "u.s.", "united states")
HOT, ALERT, DIGEST = "hot", "alert", "digest"
DIGEST_BELOW = 0           # a score below this waits for the check-in digest
RING_MAX_PENALTY = -2      # a title penalty this bad (or worse) never rings, whatever the score
TIER_RANK = {HOT: 0, ALERT: 1, DIGEST: 2}
SENT, RETRY = "sent", "retry"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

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


def word_regex(words, edge=r"\w"):
    """Case-insensitive whole-word matcher: 'java' matches 'Java' but not 'JavaScript'.

    A space or hyphen inside an entry matches either, so 'entry level' also finds 'Entry-Level'.
    `edge` is the character class that may not touch either end of a match.
    """
    def phrase(word):
        return r"[\s-]+".join(re.escape(part) for part in re.split(r"[\s-]+", word.strip()))
    alternatives = "|".join(phrase(w) for w in sorted(words, key=len, reverse=True) if w.strip())
    return re.compile(rf"(?<!{edge})(?:{alternatives})(?!{edge})" if alternatives else r"(?!)", re.IGNORECASE)


def norm_word(text):
    return re.sub(r"[\s-]+", " ", text.strip().lower())


LETTER = re.compile(r"[^\W\d_]")
TAG = re.compile(r"<[^>]+>")
REMOTE = word_regex(REMOTE_WORDS)
WORKPLACE = word_regex(WORKPLACE_WORDS)
HOME = word_regex(HOME_REGIONS)
WIDE = word_regex(WIDE_REGIONS)
PROVINCES = word_regex(OTHER_PROVINCES)
HOME_CODE = re.compile(rf"(?<![\w-])(?:{'|'.join(HOME_CODES)})(?![\w-])")
NEUTRAL = word_regex((*WORKPLACE_WORDS, *HOME_REGIONS, *WIDE_REGIONS, *US_WORDS))
ELEMENT_SPLIT = re.compile(r"\s*[|;/&]\s*|\s+(?:and|or)\s+")  # case-sensitive: "Remote - OR" is Oregon


# --------------------------------------------------------------------------- config

FILTER_KEYS = ("role", "never", "junior", "senior", "places", "places_in_ontario")
SCORING_KEYS = ("skills", "penalties", "priority_bonus", "hot_score")
ALERT_KEYS = ("quiet_below_hot", "max_per_run", "digest_days", "checkin_hour")
COMPANY_KEYS = ("name", "ats", "slug", "priority")
TOP_KEYS = ("filters", "scoring", "alerts", "companies")


@dataclass
class Config:
    role: re.Pattern
    never: re.Pattern
    junior: re.Pattern
    senior: re.Pattern
    places: re.Pattern
    places_in_ontario: re.Pattern
    skills: list             # [(word, pattern, weight)]
    penalty_words: re.Pattern  # every penalty phrase, longest first, so overlapping phrases count once
    penalty_weights: dict    # normalized phrase -> weight
    priority_bonus: int
    hot_score: int
    quiet_below_hot: bool
    max_per_run: int
    digest_days: int
    checkin_hour: int
    companies: list
    warnings: list = field(default_factory=list)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _word_list(value):
    return isinstance(value, list) and all(isinstance(w, str) and re.search(r"[^\W_]", w) for w in value)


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
    if "exclude" in filters:
        problems.append('filters.exclude was split in two: words that can never fit go in filters.never, '
                        'words for weaker fits go in scoring.penalties (for example "-3": ["frontend"])')
    for key in FILTER_KEYS:
        if not _word_list(filters.get(key)):
            problems.append(f"filters.{key} must be a list of words (each with a letter or digit)")
    scoring = section("scoring")
    skills = scoring.get("skills")
    if not isinstance(skills, dict) or not all(k.strip() and _is_int(v) for k, v in skills.items()):
        problems.append("scoring.skills must map words to integer weights")
    penalties = scoring.get("penalties")
    if not isinstance(penalties, dict) or not all(re.fullmatch(r"\s*[+-]?\d+\s*", k) and _word_list(v)
                                                  for k, v in penalties.items()):
        problems.append('scoring.penalties must map a weight to a word list, for example "-3": ["frontend", "ios"]')
    for key in ("priority_bonus", "hot_score"):
        if not _is_int(scoring.get(key)):
            problems.append(f"scoring.{key} must be an integer")
    alerts = section("alerts")
    if not isinstance(alerts.get("quiet_below_hot"), bool):
        problems.append("alerts.quiet_below_hot must be true or false")
    for key in ("max_per_run", "digest_days"):
        if not _is_int(alerts.get(key)) or alerts[key] < 1:
            problems.append(f"alerts.{key} must be an integer >= 1")
    hour = alerts.get("checkin_hour", DEFAULT_CHECKIN_HOUR)
    if not _is_int(hour) or not 0 <= hour <= 23:
        problems.append("alerts.checkin_hour must be an hour from 0 to 23")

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


def config_warnings(raw):
    """Things worth a look in a valid config; reported by --check, never blocking a poll."""
    warnings = []
    for name, known in (("", TOP_KEYS), ("filters", FILTER_KEYS), ("scoring", SCORING_KEYS), ("alerts", ALERT_KEYS)):
        for key in raw.get(name, {}) if name else raw:
            if key not in known:
                warnings.append(f"unknown key {name + '.' if name else ''}{key} is ignored")
    for index, company in enumerate(raw["companies"], 1):
        warnings += [f'unknown key "{key}" in company {company.get("name", index)} is ignored'
                     for key in company if key not in COMPANY_KEYS]
    filters, scoring = raw["filters"], raw["scoring"]

    def words(values):
        return {norm_word(w) for w in values}

    weights, clashes = penalty_bands(scoring["penalties"])
    warnings += clashes
    pairs = (("filters.never", words(filters["never"]), "filters.role", words(filters["role"])),
             ("filters.junior", words(filters["junior"]), "filters.senior", words(filters["senior"])),
             ("filters.never", words(filters["never"]), "scoring.penalties", set(weights)),
             ("scoring.skills", words(scoring["skills"]), "scoring.penalties", set(weights)),
             ("filters.places", words(filters["places"]), "filters.places_in_ontario",
              words(filters["places_in_ontario"])))
    for first, a, second, b in pairs:
        warnings += [f'"{word}" is in both {first} and {second}' for word in sorted(a & b)]
    for key in ("places", "places_in_ontario"):
        warnings += [f'filters.{key}: "{word}" is very short and may match unrelated places'
                     for word in filters[key] if len(norm_word(word)) <= 2]
    return warnings


def penalty_bands(penalties):
    """{normalized phrase: weight} (the first band listing a phrase wins), plus warnings for phrases in two bands."""
    weights, clashes = {}, []
    for band, phrases in penalties.items():
        for phrase in phrases:
            key = norm_word(phrase)
            if key in weights and weights[key] != int(band):
                clashes.append(f'penalty "{phrase}" is listed under both {weights[key]} and {int(band)}')
            weights.setdefault(key, int(band))
    return weights, clashes


def _parse_json_noting_duplicates(text):
    duplicates = []

    def build(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                duplicates.append(key)
            obj[key] = value
        return obj

    return json.loads(text, object_pairs_hook=build), duplicates


def build_config(raw, warnings=()):
    """Compile a validated config dict."""
    filters, scoring, alerts = raw["filters"], raw["scoring"], raw["alerts"]
    weights, _ = penalty_bands(scoring["penalties"])
    return Config(
        role=word_regex(filters["role"]),
        never=word_regex(filters["never"]),
        junior=word_regex(filters["junior"], edge=r"[\w/]"),  # "I/O" and "I/II" are not a junior level
        senior=word_regex(filters["senior"]),
        places=word_regex(filters["places"]),
        places_in_ontario=word_regex(filters["places_in_ontario"]),
        skills=[(name, word_regex([name]), weight) for name, weight in scoring["skills"].items()],
        penalty_words=word_regex(list(weights)),
        penalty_weights=weights,
        priority_bonus=scoring["priority_bonus"],
        hot_score=scoring["hot_score"],
        quiet_below_hot=alerts["quiet_below_hot"],
        max_per_run=alerts["max_per_run"],
        digest_days=alerts["digest_days"],
        checkin_hour=alerts.get("checkin_hour", DEFAULT_CHECKIN_HOUR),
        companies=raw["companies"],
        warnings=list(warnings),
    )


def load_config(path):
    try:
        raw, duplicates = _parse_json_noting_duplicates(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError([f"{path} not found"]) from None
    except json.JSONDecodeError as e:
        raise ConfigError([f"invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}"]) from None
    problems = validate_config(raw)
    if problems:
        raise ConfigError(problems)
    notes = [f'duplicate key "{key}": only the last one is used' for key in duplicates]
    return build_config(raw, notes + config_warnings(raw))


def board_key(company):
    return f"{company['ats']}/{company['slug']}"


# --------------------------------------------------------------------------- postings

@dataclass(frozen=True)
class Where:
    """Why a location matched, and the label shown after 📍."""
    kind: str   # "place" (GTA), "home" (Canada / Ontario), "wide" (remote North America), "remote" (bare)
    label: str

    @property
    def confirmed(self):
        """Only a GTA or Canadian location is certain; "wide" and "remote" roles never ring."""
        return self.kind in ("place", "home")


WHERE_RANK = {"place": 0, "home": 1, "wide": 2, "remote": 3}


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
    where: Where | None = None
    score: int = 0
    skills: list = field(default_factory=list)
    penalties: tuple = ()    # ((phrase, weight), ...) found in the title
    tier: str = ""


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


def location_element(name, country="", remote=False):
    """One location with its own country and remote flag: "Calgary, Canada (Remote)".

    Keeping these facts inside one element stops a Canadian onsite job from reading as "remote in Canada"
    and a US remote job from reading as "remote" plus some other place.
    """
    name, country = clean(name), clean(country)
    text = name if not country or country.lower() in name.lower() else ", ".join(filter(None, (name, country)))
    if remote and not REMOTE.search(text):
        return f"{text} (Remote)" if text else "Remote"
    return text


LEVER_COUNTRIES = {"CA": "Canada", "US": "United States"}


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
        remote = j.get("workplaceType") == "remote"
        code = (j.get("country") or "").upper()
        primary = clean(categories.get("location"))
        location = join_parts(location_element(primary, LEVER_COUNTRIES.get(code, code), remote),
                              *(location_element(other, "", remote) for other in categories.get("allLocations") or []
                                if clean(other) != primary))
        description = " ".join([j.get("descriptionPlain") or "", j.get("additionalPlain") or "",
                                *(html_to_text(x.get("content")) for x in j.get("lists") or [])])
        hosted = j.get("hostedUrl") or ""
        jobs.append(_job(company, "lever", id=str(j["id"]), title=clean(j.get("text")), location=location,
                         apply_url=j.get("applyUrl") or hosted, details_url=hosted,
                         posted_at=parse_dt(j.get("createdAt")), description=clean(description)))
    return jobs


def _ashby_country(entry):
    return ((entry.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or ""


def _parse_ashby(company, payload):
    jobs = []
    for j in payload["jobs"]:
        if j.get("isListed") is False:
            continue
        remote = bool(j.get("isRemote")) or str(j.get("workplaceType") or "").lower() == "remote"
        location = join_parts(location_element(j.get("location"), _ashby_country(j), remote),
                              *(location_element(s.get("location"), _ashby_country(s), remote)
                                for s in j.get("secondaryLocations") or []))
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


# --------------------------------------------------------------------------- titles

def worst_penalty(penalties):
    return min((weight for _, weight in penalties), default=0)


@dataclass(frozen=True)
class TitleVerdict:
    rule: str               # "match", "never", "no role word" or "junior" (what the corpus files record)
    word: str = ""          # the word that decided a rejection
    penalties: tuple = ()   # ((phrase, weight), ...) for a match

    @property
    def ok(self):
        return self.rule == "match"

    @property
    def reason(self):
        return f"{self.rule}: {self.word}" if self.word else ("" if self.ok else self.rule)

    @property
    def adjust(self):
        return sum(weight for _, weight in self.penalties)

    @property
    def worst(self):
        return worst_penalty(self.penalties)


def judge_title(cfg, title):
    """The hard title gate, plus the penalties a passing title carries."""
    never = cfg.never.search(title)
    if never:
        return TitleVerdict("never", norm_word(never.group(0)))
    if not cfg.role.search(title):
        return TitleVerdict("no role word")
    junior = cfg.junior.search(title)
    if junior and not cfg.senior.search(title):
        return TitleVerdict("junior", norm_word(junior.group(0)))
    found = {}
    for match in cfg.penalty_words.finditer(title):  # longest phrase first, no overlaps: each counts once
        key = norm_word(match.group(0))
        found.setdefault(key, cfg.penalty_weights[key])
    return TitleVerdict("match", penalties=tuple(found.items()))


def title_ok(cfg, title):
    return judge_title(cfg, title).ok


def title_outcome(cfg, title):
    """"match", "never", "no role word" or "junior": what the corpus files record."""
    return judge_title(cfg, title).rule


# --------------------------------------------------------------------------- locations

def _label(text):
    text = clean(text)
    return text.upper() if len(text) <= 3 else text.title()


def _only_region_words(text, provinces=False):
    """Nothing but workplace, region and country words ("Canada (Hybrid)", "US, Canada", "Remote - ON").

    With `provinces`, other provinces count as region words too ("British Columbia, Ontario, Alberta").
    """
    if provinces:
        text = PROVINCES.sub("", text)
    return not LETTER.search(NEUTRAL.sub("", HOME_CODE.sub("", text)))


def _home_names(text):
    return {name.lower() for name in HOME.findall(text)} | {HOME_CODES[code] for code in HOME_CODE.findall(text)}


def _home_label(names):
    """"Canada" or "Ontario" from the home regions named (Canada wins), else None."""
    return "Canada" if "canada" in names else "Ontario" if names else None


def _home_region(text):
    return _home_label(_home_names(text))


def judge_element(cfg, element):
    place = cfg.places.search(element)
    names = _home_names(element)
    home = _home_label(names)
    if not place and home:  # "Burlington, ON" counts, "Burlington, MA" does not
        place = cfg.places_in_ontario.search(element)
    if place:
        return Where("place", _label(place.group(0)))
    remote = REMOTE.search(element)
    # a list of provinces counts only when Ontario is one of them: "Alberta, Canada" stays out
    if home and (remote or _only_region_words(element, provinces="ontario" in names)):
        return Where("home", f"Remote · {home}" if remote else home)
    wide = WIDE.search(element)
    if wide and remote:
        return Where("wide", f"Remote · {_label(wide.group(0))}")
    return None


def judge_location(cfg, location):
    """Where the job is, from its best location element; None when it is not open in the GTA or Canada."""
    if not LETTER.search(location):
        return None
    whole_is_regions = _only_region_words(location)  # "North America | Remote", "Remote (United States | Canada)"
    parts = [location] if whole_is_regions else ELEMENT_SPLIT.split(location)
    verdicts = [v for v in (judge_element(cfg, part) for part in parts) if v]
    if verdicts:
        return min(verdicts, key=lambda v: WHERE_RANK[v.kind])
    if whole_is_regions and not LETTER.search(REMOTE.sub("", location)):
        return Where("remote", "Remote (country not stated)")  # the whole location is just "Remote"
    return None


def names_a_place(location):
    """False for 'Hybrid', 'Remote', '' ...: words that say nothing about where the job is."""
    return bool(LETTER.search(WORKPLACE.sub("", location)))


# --------------------------------------------------------------------------- matching, scoring and tiers

def select_matches(cfg, jobs, offices=None):
    """(matched, undecided): jobs passing the title and location rules, and jobs that could not be judged.

    A Greenhouse job whose location names no place (Cloudflare lists "Hybrid") gets its office names appended
    first, one /offices request per board (`offices` caches them across calls).  If that lookup fails the job
    is undecided: callers must not record it as seen, so the next run judges it again.
    """
    offices = {} if offices is None else offices  # board slug -> {job id: [office names]} or None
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
        job.where = judge_location(cfg, job.location)
        if job.where:
            matched.append(job)
    return matched, undecided


def score_job(cfg, job):
    """Fit score and tier (call score_jobs to fetch missing Greenhouse descriptions first)."""
    verdict = judge_title(cfg, job.title)
    text = f"{job.title}\n{job.description}"
    found = [(weight, name) for name, pattern, weight in cfg.skills if pattern.search(text)]
    job.skills = [name for _, name in sorted(found, key=lambda item: -item[0])]
    job.penalties = verdict.penalties
    job.score = sum(weight for weight, _ in found) + (cfg.priority_bonus if job.priority else 0) + verdict.adjust
    job.tier = tier_of(cfg, job)


def tier_of(cfg, job):
    """🔥 needs a high score, no big title penalty and a certain location; a low score waits for the check-in."""
    if job.score < DIGEST_BELOW:
        return DIGEST
    if (job.score >= cfg.hot_score and worst_penalty(job.penalties) > RING_MAX_PENALTY
            and job.where is not None and job.where.confirmed):
        return HOT
    return ALERT


def timestamp(job):
    return job.posted_at.timestamp() if job.posted_at else 0.0


def is_recent(job, now, days):
    return job.posted_at is not None and now - job.posted_at <= timedelta(days=days)


def rank_key(job):
    return (TIER_RANK.get(job.tier, 1), -job.score, -timestamp(job))


def score_jobs(cfg, jobs):
    """Score each job; Greenhouse descriptions are not in the board listing, so fetch them here."""
    for job in jobs:
        if job.ats == "greenhouse" and not job.description:
            job.description = greenhouse_description(job.slug, job.id)
        score_job(cfg, job)


def newest_first(jobs):
    return sorted(jobs, key=lambda job: -timestamp(job))


def rank_recent(cfg, jobs, now, days):
    """Jobs posted within `days`, scored, best first."""
    recent = [job for job in jobs if is_recent(job, now, days)]
    score_jobs(cfg, recent)
    return sorted(recent, key=rank_key)


def group_postings(queue):
    """[(job, board)] -> groups of identical postings (same company, title and text), best group first.

    One requisition posted once per country is one alert; different openings that share a title stay apart.
    """
    groups = {}
    for job, board in sorted(queue, key=lambda member: rank_key(member[0])):
        groups.setdefault((job.company.lower(), job.title.lower(), job.description or job.id), []).append((job, board))
    return list(groups.values())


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


LINK = re.compile(r'<a\s+href="([^"]*)"[^>]*>(.*?)</a>', re.S)


def html_to_plain(markup):
    """Telegram HTML as plain text; each link keeps its URL next to its text."""
    return html.unescape(TAG.sub("", LINK.sub(lambda m: f"{m.group(2)} ({m.group(1)})", markup)))


class Notifier:
    """Sends Telegram messages; with no token it prints them instead (dry-run, local checks)."""

    def __init__(self, token=None, chat_id=None):
        self.token, self.chat_id = token, chat_id
        self.live = bool(token and chat_id)

    def send(self, text, buttons=None, silent=False):
        """Returns SENT or RETRY.  Raises TelegramFatal when the bot token or chat is wrong."""
        if not self.live:
            print(f"[telegram{' (silent)' if silent else ''}] {html_to_plain(text)}")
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
            fallback["text"] = f"{html_to_plain(text)}\n{urls}".strip()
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
TIER_MARK = {HOT: "🔥", ALERT: "✅", DIGEST: "📥"}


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


def penalty_note(job):
    return ", ".join(f"{weight:+d} {phrase}" for phrase, weight in job.penalties)


def format_alert(cfg, job, now, prefix=""):
    """(text, inline keyboard) for one job."""
    meta = [f"📍 {esc(job.where.label if job.where else 'location unknown')}"]
    age = format_age(job.posted_at, now)
    if age:
        meta.append(f"🕒 posted {age}")
    fit = f"fit {job.score}" + (f" ({esc(penalty_note(job))})" if job.penalties else "")
    skills = " · ".join(esc(s) for s in job.skills[:5])
    text = "\n".join([
        f"{prefix}{'🔥' if job.tier == HOT else '✅'} <b>{esc(job.company)}</b> · {esc(job.title[:150])}",
        " · ".join(meta),
        f"🧩 {skills} — {fit}" if skills else f"🧩 {fit}",
    ])
    return text, alert_buttons(job)


def snapshot(job):
    """What a digest line needs; also what state.json keeps for roles waiting for the check-in."""
    return {"title": job.title, "company": job.company, "url": job.apply_url,
            "where": job.where.label if job.where else "", "score": job.score, "tier": job.tier,
            "posted": job.posted_at.isoformat() if job.posted_at else None}


def digest_lines(items, now):
    """One linked line per snapshot."""
    lines = []
    for item in items:
        where = f" · {esc(item['where'])}" if item.get("where") else ""
        hot = " 🔥" if item.get("tier") == HOT else ""
        lines.append(f'• <a href="{esc(item["url"], quote=True)}">{esc(item["title"][:100])}</a> · '
                     f'{esc(item["company"])}{where} · {short_age(parse_dt(item.get("posted")), now)}{hot}')
    return lines


def job_lines(jobs, now, limit=None, more=""):
    """Digest lines for jobs (already in order), cut at `limit` with an '… and N more' line."""
    jobs = list(jobs)
    lines = digest_lines(map(snapshot, jobs[:limit]), now)
    if limit is not None and len(jobs) > limit:
        lines.append(f"… and {len(jobs) - limit} more{more}")
    return lines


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
    return {"seeded": None, "fails": 0, "last_error": None, "empty_warned": False, "jobs": {}, "pending": {}}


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


def heartbeat_due(last_date, now, hour=DEFAULT_CHECKIN_HOUR):
    return now.astimezone(TZ).hour >= hour and local_date(now) > last_date


def _posted_ts(entry):
    posted = parse_dt(entry.get("posted"))
    return posted.timestamp() if posted else 0.0


def pending_entries(cfg, state):
    """Every weaker fit waiting for the check-in, newest first."""
    entries = [entry for c in cfg.companies for entry in state["boards"][board_key(c)]["pending"].values()]
    return sorted(entries, key=lambda entry: -_posted_ts(entry))


def remember(members, today):
    """Record every posting of a group as seen."""
    for job, board in members:
        board["jobs"][job.id] = today


def queue_pending(today, groups):
    """Weaker fits: remember them now and list them in the next check-in (state.json keeps the list)."""
    for members in groups:
        job, board = members[0]
        board["pending"][job.id] = {**snapshot(job), "queued": today}
        remember(members, today)
    return len(groups)


def cap_pending(boards):
    """Keep the newest PENDING_MAX waiting entries across all boards."""
    entries = sorted(((-_posted_ts(entry), key, job_id) for key, board in boards.items()
                      for job_id, entry in board["pending"].items()))
    for _, key, job_id in entries[PENDING_MAX:]:
        del boards[key]["pending"][job_id]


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
        board["pending"] = {i: e for i, e in board["pending"].items() if i in ids}  # closed roles leave the digest

    offices = {}
    matched, undecided = map(set, select_matches(cfg, [job for job, _ in new_jobs], offices))
    for job, board in new_jobs:
        if job not in matched and job not in undecided:
            board["jobs"][job.id] = today  # not a match: never alert on it
    if undecided:
        print(f"{len(undecided)} postings left for the next run: Greenhouse office lookup failed")
    queue = [(job, board) for job, board in new_jobs if job in matched]
    score_jobs(cfg, [job for job, _ in queue])
    groups = group_postings(queue)

    queued = queue_pending(today, [g for g in groups if g[0][0].tier == DIGEST])  # first: kept even if Telegram fails
    cap_pending(boards)
    sent, hot = deliver_alerts(cfg, notifier, now, today, [g for g in groups if g[0][0].tier != DIGEST])
    counts = state["since_heartbeat"]
    counts["alerts"] += sent
    counts["hot"] += hot
    if seeded:
        send_seed_digest(cfg, notifier, now, today, seeded, offices)
    send_heartbeat(cfg, state, notifier, now)
    failing = sum(1 for b in boards.values() if b["fails"])
    print(f"boards: {len(cfg.companies) - failing} ok, {failing} failing · new postings {len(new_jobs)} "
          f"· matches {len(queue)} · alerts sent {sent} · waiting for the check-in {queued}")


def deliver_alerts(cfg, notifier, now, today, groups):
    """Alert each group (best first, one alert per identical posting); returns (alerts sent, how many were hot).

    A job is remembered only after Telegram accepts its alert, so a failed send is retried next run.
    """
    sent = hot = 0
    for index, members in enumerate(groups[:cfg.max_per_run]):
        job = members[0][0]
        if index:
            time.sleep(SEND_GAP)
        text, buttons = format_alert(cfg, job, now)
        if notifier.send(text, buttons, silent=cfg.quiet_below_hot and job.tier != HOT) != SENT:
            print("telegram unavailable; unsent alerts are retried next run")
            return sent, hot
        remember(members, today)
        sent += 1
        hot += job.tier == HOT

    overflow = groups[cfg.max_per_run:]
    if overflow:
        header = f"➕ {plural(len(overflow), 'more match', 'more matches')} beyond the limit of {cfg.max_per_run} per run:"
        lines = job_lines(newest_first(members[0][0] for members in overflow), now)
        if send_chunks(notifier, chunk_message(header, lines), silent=True):
            for members in overflow:
                remember(members, today)
    return sent, hot


def send_seed_digest(cfg, notifier, now, today, seeded, offices=None):
    """Announce boards seen for the first time; remember their postings only once Telegram has the message."""
    matches, undecided = select_matches(cfg, [job for _, _, jobs in seeded for job in jobs], offices)
    undecided = set(undecided)
    recent = rank_recent(cfg, matches, now, cfg.digest_days)  # scored, so each has its tier
    tiers = Counter(job.tier for job in recent)
    listed = newest_first(job for job in recent if job.tier != DIGEST)
    names = [company["name"] for company, _, _ in seeded]
    shown = ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    header = f"👀 Now watching <b>{esc(shown)}</b> — {plural(len(matches), 'matching role')} open."
    lines = []
    if recent:
        header += f" Posted in the last {cfg.digest_days} days: 🔥 {tiers[HOT]} · ✅ {tiers[ALERT]}"
        if tiers[DIGEST]:
            header += f" · 📥 {tiers[DIGEST]} weaker (not listed)"
        lines = job_lines(listed, now, DIGEST_MAX, f": run python3 poller.py --dry-run --days {cfg.digest_days}")
    else:
        header += f" None posted in the last {cfg.digest_days} days."
    lines += [f"⚠️ <b>{esc(c['name'])}</b> ({esc(board_key(c))}): 0 jobs — wrong slug or ATS?"
              for c, _, jobs in seeded if not jobs]
    if send_chunks(notifier, chunk_message(header, lines)):
        for _, board, jobs in seeded:
            board["jobs"], board["seeded"] = {job.id: today for job in jobs if job not in undecided}, today


def send_heartbeat(cfg, state, notifier, now):
    """Daily silent check-in, with the weaker fits that waited for it; if it stops arriving, polling has stopped."""
    if state["heartbeat"] is None:
        state["heartbeat"] = local_date(now)  # first run: the digest already announced we are watching
        return
    if not heartbeat_due(state["heartbeat"], now, cfg.checkin_hour):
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
    waiting = pending_entries(cfg, state)
    if waiting:
        text += f"\n📥 {plural(len(waiting), 'weaker match', 'weaker matches')} since the last check-in, newest first:"
    if send_chunks(notifier, chunk_message(text, digest_lines(waiting, now)), silent=True):
        state["heartbeat"], state["since_heartbeat"] = local_date(now), {"alerts": 0, "hot": 0}
        for company in cfg.companies:
            state["boards"][board_key(company)]["pending"] = {}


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


# --------------------------------------------------------------------------- corpus, compare, --check

def corpus_problems(cfg, directory=FIXTURES):
    """Known titles and locations this config decides differently from the corpus files (empty when all agree).

    The corpus is how over-filtering gets caught: it lists real titles and locations with the decision they
    must get, including the bank, big-tech and crypto styles that a narrower word list would drop.
    """
    problems = []
    titles, locations = Path(directory) / "title_corpus.json", Path(directory) / "location_corpus.json"
    if titles.exists():
        for entry in json.loads(titles.read_text(encoding="utf-8")):
            got = title_outcome(cfg, entry["title"])
            if got != entry["expect"]:
                problems.append(f'title "{entry["title"]}": expected {entry["expect"]}, now {got}')
            elif got == "match" and "penalized" in entry and (judge_title(cfg, entry["title"]).adjust < 0) != entry["penalized"]:
                problems.append(f'title "{entry["title"]}": expected {"a" if entry["penalized"] else "no"} penalty')
    if locations.exists():
        for entry in json.loads(locations.read_text(encoding="utf-8")):
            where = judge_location(cfg, entry["location"])
            got, want = (where.kind if where else "reject"), entry["expect"]
            if got != want and not (want == "pass" and where):
                problems.append(f'location "{entry["location"]}": expected {want}, now {got}')
    return problems


def board_changes(previous, current):
    """Lines naming the boards added and removed since the previous targets.json."""
    def missing(these, others):
        keys = {board_key(c) for c in others}
        return [c["name"] for c in these if board_key(c) not in keys]

    added, removed = missing(current, previous), missing(previous, current)
    lines = []
    if added:
        lines.append(f"➕ {plural(len(added), 'board')} added: {esc(', '.join(added))}. Each is announced on its first poll.")
    if removed:
        lines.append(f"➖ {plural(len(removed), 'board')} removed: {esc(', '.join(removed))}.")
    return lines


def compare_report(cfg, previous_path, jobs, offices, now):
    """Lines saying how the matches differ from the previous targets.json (the file before this push)."""
    try:
        raw, _ = _parse_json_noting_duplicates(Path(previous_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["ℹ️ No comparison: the previous targets.json could not be read."]
    if isinstance(raw, dict) and isinstance(raw.get("filters"), dict) and "exclude" in raw["filters"]:
        # the pre-2026-12 one-list layout: list what the new rules match now (a one-time backfill; safe to delete later)
        matches, _ = select_matches(cfg, jobs, offices)
        recent = newest_first(job for job in matches if is_recent(job, now, cfg.digest_days))
        score_jobs(cfg, recent[:DIGEST_MAX])  # only the listed ones: for their 🔥, without fetching every description
        header = (f"🆕 New matching rules. {plural(len(recent), 'role')} posted in the last {cfg.digest_days} days "
                  "match now (some may have alerted before), newest first:")
        return [header, *job_lines(recent, now, DIGEST_MAX)]
    if validate_config(raw):
        return ["ℹ️ No comparison: the previous targets.json was not valid."]
    board_lines = board_changes(raw["companies"], cfg.companies)
    before, _ = select_matches(build_config(raw), jobs, offices)
    before_where = {job: job.where for job in before}
    after, _ = select_matches(cfg, jobs, offices)  # second, so each job keeps the new config's location verdict
    after_set = set(after)
    added = [job for job in after if job not in before_where]
    removed = [job for job in before if job not in after_set]
    for job in removed:
        job.where = before_where[job]  # show where it matched before
    if not added and not removed:
        return ["🔁 Compared with the previous targets.json: the rules match the same roles.", *board_lines]
    lines = [f"🔁 Compared with the previous targets.json: +{len(added)} now match, -{len(removed)} no longer match."]
    lines += board_lines
    for heading, items in (("Now matching", added), ("No longer matching", removed)):
        if items:
            lines += [f"{heading}, newest first:", *job_lines(newest_first(items), now, 10)]
    return lines


def run_check(config_path, notifier, now=None, previous=None, corpus_dir=None):
    """Validate targets.json against the live boards and report on Telegram; 1 on problems or a failed send."""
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
    offices = {}
    comparison = compare_report(cfg, previous, jobs, offices, now) if previous else []
    matches, _ = select_matches(cfg, jobs, offices)
    notes = [f"⚠️ 0 jobs: <b>{esc(c['name'])}</b> ({esc(board_key(c))}); wrong slug or ATS?" for c, r in outcomes if not r]
    notes += [f"⚠️ {esc(w)}" for w in cfg.warnings]
    problems = corpus_problems(cfg, corpus_dir) if corpus_dir else []
    if problems:
        notes.append(f"⚠️ {plural(len(problems), 'known case')} in the corpus now decided differently "
                     "(fix targets.json, or update the corpus if this is intended):")
        notes += bullets(problems).split("\n")
    header = (f"✅ targets.json OK — {plural(len(cfg.companies), 'board')} · {plural(len(jobs), 'posting')} · "
              f"{plural(len(matches), 'current match', 'current matches')}")
    delivered = send_chunks(notifier, chunk_message(header, notes))
    if comparison:
        delivered &= send_chunks(notifier, chunk_message(comparison[0], comparison[1:]), silent=True)
    unpenalized = [job for job in newest_first(matches) if judge_title(cfg, job.title).adjust >= 0]
    for job in unpenalized[:3]:  # a real 🔥/✅ alert, to test the whole Telegram -> Safari -> autofill path
        score_jobs(cfg, [job])
        if job.tier != DIGEST:
            text, buttons = format_alert(cfg, job, now, prefix="🧪 <i>Sample from the config check: test Apply, but don't submit.</i>\n")
            delivered &= notifier.send(text, buttons, silent=True) == SENT
            break
    return 0 if delivered else 1


# --------------------------------------------------------------------------- --dry-run and --audit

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
        print(f"{TIER_MARK[job.tier]} [{job.score:3}] {job.company:14} {job.title[:60]:60} {short_age(job.posted_at, now):>4}  "
              f"{job.where.label}\n       {', '.join(job.skills[:6])}  {penalty_note(job)}  {job.apply_url}")
    return 1 if failed else 0


def run_audit(config_path, days=30, now=None):
    """Print every stage of the filtering, with what each rule rejects, so over-filtering is easy to spot."""
    now = now or datetime.now(timezone.utc)
    cfg = load_config(config_path)
    results = fetch_boards(cfg.companies)
    failed = {key: outcome for key, outcome in results.items() if isinstance(outcome, FetchError)}
    jobs = [job for outcome in results.values() if not isinstance(outcome, FetchError) for job in outcome]
    print(f"AUDIT of {config_path}: {plural(len(jobs), 'posting')} on {plural(len(results), 'board')}"
          + (f", {len(failed)} failed: {', '.join(failed)}" if failed else ""))
    for warning in cfg.warnings:
        print(f"  warning: {warning}")

    verdicts = [(job, judge_title(cfg, job.title)) for job in jobs]
    passing = [job for job, verdict in verdicts if verdict.ok]
    reasons = Counter(verdict.rule for _, verdict in verdicts if not verdict.ok)
    print(f"\n1. TITLE GATE: {len(passing)} pass · rejected: "
          + ", ".join(f"{count} {reason}" for reason, count in reasons.most_common()))
    matches, undecided = select_matches(cfg, passing)
    matched, waiting = set(matches), set(undecided)
    rejected = [job for job in passing if job not in matched and job not in waiting]
    print(f"2. LOCATION: {len(matches)} match · {len(rejected)} rejected · {len(undecided)} undecided (office lookup failed)")
    print("   matched as: " + ", ".join(f"{n} {kind}" for kind, n in Counter(j.where.kind for j in matches).most_common()))
    canadian = Counter(job.location for job in rejected if _home_region(job.location))
    print(f"   rejected locations that still mention Canada/Ontario ({sum(canadian.values())}):")
    for location, count in canadian.most_common(30):
        print(f"     {count:3}  {location[:110]}")

    nearby = [(job, verdict) for job, verdict in verdicts if not verdict.ok and judge_location(cfg, job.location)]
    print(f"\n3. TITLES REJECTED in the GTA / Canada ({len(nearby)}), by reason — check nothing relevant is here:")
    grouped = {}
    for job, verdict in nearby:
        grouped.setdefault(verdict.reason, []).append(job)
    for reason, items in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
        print(f"   -- {reason} ({len(items)})")
        for job in items:
            print(f"        {job.company}: {job.title[:100]}")

    broad = [job for job in matches if {norm_word(m.group(0)) for m in cfg.role.finditer(job.title)} <= {"engineering", "development"}]
    print(f"\n4. MATCHED only through 'engineering' or 'development' ({len(broad)}) — check these are engineering roles:")
    for job in broad:
        print(f"     {job.company}: {job.title[:100]}")

    recent = rank_recent(cfg, matches, now, days)
    tiers = Counter(job.tier for job in recent)
    print(f"\n5. TIERS for the {len(recent)} matches posted in the last {days} days (about {len(recent) / days:.1f} a day): "
          + " · ".join(f"{TIER_MARK[t]} {tiers[t]}" for t in (HOT, ALERT, DIGEST)))
    for tier in (HOT, ALERT, DIGEST):
        for job in [j for j in recent if j.tier == tier][:8]:
            print(f"     {TIER_MARK[tier]} [{job.score:3}] {job.company}: {job.title[:70]}  ({job.where.label}"
                  + (f"; {penalty_note(job)}" if job.penalties else "") + ")")
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Poll ATS job boards and alert new matching roles on Telegram.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate targets.json against the live boards")
    mode.add_argument("--dry-run", action="store_true", help="print current matches; no Telegram, no state")
    mode.add_argument("--audit", action="store_true", help="print the whole filtering funnel; no Telegram, no state")
    parser.add_argument("--compare", metavar="PREVIOUS", help="with --check: report how matches differ from this targets.json")
    parser.add_argument("--config", default="targets.json")
    parser.add_argument("--state", default="state.json")
    parser.add_argument("--days", type=int, default=30, help="--dry-run / --audit: look at jobs posted this recently")
    args = parser.parse_args(argv)
    if args.compare and not args.check:
        parser.error("--compare only works with --check")
    notifier = Notifier(os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID"))
    try:
        if args.dry_run:
            return run_dry(args.config, args.days)
        if args.audit:
            return run_audit(args.config, args.days)
        if args.check:
            return run_check(args.config, notifier, previous=args.compare, corpus_dir=FIXTURES)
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

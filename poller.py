#!/usr/bin/env python3
"""ATS Radar: poll public Greenhouse / Lever / Ashby / Workday job boards and push new matching roles to Telegram.

Standard library only (Python 3.11+).  Modes:
    python3 poller.py             poll, alert, update state.json   (what poll.yml runs)
    python3 poller.py --check     validate targets.json against the live boards (what validate.yml runs)
    python3 poller.py --dry-run   print current matches with fit scores and tiers; no Telegram, no state
    python3 poller.py --audit     print the whole filtering funnel to spot over-filtering; no Telegram, no state

Matching, loose by design: a title passes when it names a role and has no `never` word (a junior-only title is out).
Everything that passes is scored (skills in the description, priority, penalties for weaker fits) into a tier:
🔥 or ✅ alert with sound (✅ silent with quiet_below_hot), or 📥 the daily check-in digest.
A location passes when one of its elements is in the GTA, or in Canada/Ontario, or remote in North America.

Each alert carries referral tools: a LinkedIn search for your connections at the company, your own saved searches
(alumni, ex-colleagues, recruiters) and copy-to-clipboard messages, from two optional, personal Actions secrets.

Workday (banks, insurers, payment networks) has no public API, only the JSON feed behind each careers site.
Its boards are read with the careers page's own request headers (and our own User-Agent), filtered at the source
to Canada and technology job families, paced together, and fetched about every 30 minutes instead of every run.
"""
from __future__ import annotations

import argparse
import gzip
import html
import http.client
import http.cookiejar
import io
import json
import os
import re
import socket
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

USER_AGENT = "ats-radar/1.0"
HTTP_TIMEOUT = 12          # seconds
HTTP_MAX_BYTES = 64_000_000  # the most one response may hold, compressed or not (the biggest feed is 34 MB)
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
LOOKUP_DEADLINE = 120      # seconds per run for follow-up requests (Greenhouse offices/descriptions, Workday/Eightfold job pages)
JSONLD_PAGES = 40          # job pages read for their place per JSON-LD site and run, so a big new one leaves time for the other boards
EIGHTFOLD_GAP = 2.5        # seconds between any two Eightfold requests: its tenants share one backend (HTTP 429 after ~35 quick ones)
EIGHTFOLD_EVERY = timedelta(minutes=25)  # an Eightfold board is listed 10 postings a request: about every third run
EIGHTFOLD_RUN_BUDGET = 90  # seconds of Eightfold listing per poll (alongside Workday's, in parallel); the rest go first next run
EIGHTFOLD_CHECK_BUDGET = 240  # seconds of Eightfold listing for --check, --dry-run and --audit
EIGHTFOLD_PAGE = 10        # postings per Eightfold request (it ignores a bigger num)
EIGHTFOLD_MAX_POSTINGS = 400  # Canadian postings; more means the location filter did not apply
EIGHTFOLD_RETRY_WAITS = (10,)  # seconds before retrying an Eightfold request answered with HTTP 429
SINGLE_BOARDS = {"amazon": "amazon.jobs", "ibm": "ibm.com", "atlassian": "atlassian.com",  # an employer's own site:
                 "google": "google.com", "amd": "amd.com", "shopify": "shopify.com"}  # one fixed slug each
ATS_NAMES = ("greenhouse", "lever", "ashby", "workday", "successfactors", "eightfold", "jsonld", "recruitee", *SINGLE_BOARDS)
SITEMAP_HOSTS = ("successfactors", "jsonld")  # ATSs whose slug is a careers host, read from its /sitemap.xml
WHOLE_LISTS = (*SITEMAP_HOSTS, "shopify", "recruitee")  # one answer is the employer's whole job list, unpaged
AMAZON_SEARCH = "https://www.amazon.jobs/en/search.json?country=CAN&result_limit={limit}&offset={start}&sort=recent"
AMAZON_PAGE = 100          # postings per Amazon request
AMAZON_MAX_POSTINGS = 1000  # Canadian postings (349 on 2026-12-08); more means the country filter did not apply
IBM_SEARCH = "https://www-api.ibm.com/search/api/v2"  # the search behind ibm.com/careers (Confluent and Red Hat post there too)
IBM_PAGE = 100
IBM_MAX_POSTINGS = 300     # Canadian postings (55 on 2026-12-08)
IBM_BRANDS = ("Confluent", "Red Hat", "HashiCorp", "Apptio")  # IBM companies that hire under their own name
IBM_QUERY = {"appId": "careers", "scopes": ["careers2"], "query": {"bool": {"must": []}}, "size": IBM_PAGE,
             "post_filter": {"term": {"field_keyword_05": "Canada"}}, "lang": "zz",  # field_keyword_05: the country
             "sort": [{"dcdate": "desc"}, {"_id": "asc"}],  # a fixed order, so pages neither overlap nor skip
             "_source": ["title", "url", "field_keyword_17", "field_keyword_19", "dcdate"]}  # workplace, city, date
ATLASSIAN_LISTINGS = "https://www.atlassian.com/endpoint/careers/listings"  # every Atlassian job (1.5 MB)
ATLASSIAN_EVERY = timedelta(minutes=55)  # the whole list each time: hourly
GOOGLE_RESULTS = ("https://www.google.com/about/careers/applications/jobs/results"
                  "?location=Toronto%2C%20ON%2C%20Canada&sort_by=date")  # page 1 only: robots.txt disallows ?page=
GOOGLE_JOB = "https://www.google.com/about/careers/applications/jobs/results/{id}"
GOOGLE_EVERY = timedelta(minutes=25)  # a 1.5 MB page; Google posts a few Toronto-area roles a day, far fewer than 20
GOOGLE_DATA = re.compile(r"AF_initDataCallback\(\{key: 'ds:1',.*?data:(.*?), sideChannel: \{\}\}\);", re.S)
AMD_SEARCH = "https://careers.amd.com/api/jobs?location=Canada&page={page}&limit={limit}"  # descriptions included
AMD_PAGE = 100
AMD_MAX_POSTINGS = 400     # Canadian postings (79 on 2026-12-08)
AMD_JOB = "https://careers.amd.com/jobs/{id}?lang=en-us"
FEED_EVERY = timedelta(minutes=25)  # AMD's listing (1.3 MB) and a Recruitee feed (Huawei's: 2.6 MB) carry every description
SHOPIFY_SITEMAP = "https://www.shopify.com/careers/sitemap.xml"  # robots.txt disallows /careers/search and /careers/portal
SHOPIFY_JOB = re.compile(r"/careers/(?P<title>[a-z0-9-]+)_(?P<id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")  # no place
NEWEST_ONLY = ("google",)  # boards that list only their newest roles: a role that drops off has not closed
RADANCY_JOB = re.compile(r"(?:/[a-z]{2})?/job/(?P<city>[^/]+)/(?P<title>[^/]+)/\d+/(?P<id>\d+)/?")  # /job/toronto/<title>/27595/<id>
ICIMS_JOB = re.compile(r"/jobs/(?P<id>\d+)/(?P<title>[^/]+)/job/?")  # /jobs/6071/<title>/job: no place
PHENOM_JOB = re.compile(r"/[a-z]{2,6}/[a-z]{2}/job/(?P<id>[A-Za-z0-9-]+)/(?P<title>[^/]+)/?")  # /us/en/job/R-0077739/<title>: no place
PLACELESS_JOBS = ((ICIMS_JOB, "?mode=apply", "?in_iframe=1"),  # (link shape, Apply suffix, suffix to read the page):
                  (PHENOM_JOB, "", ""))                        # iCIMS read without its frame; Phenom's page has Apply
JSONLD = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)
WORKDAY_DOMAIN = "myworkdayjobs.com"
WORKDAY_GAP = 1.5          # seconds between any two Workday requests: every tenant sits behind the same Cloudflare
WORKDAY_EVERY = timedelta(minutes=25)  # a Workday board is fetched again after this: about every third 10-minute run
SUCCESSFACTORS_EVERY = timedelta(minutes=55)  # a SuccessFactors feed is the employer's whole job list (Scotiabank: 11 MB): hourly
WORKDAY_RUN_BUDGET = 150   # seconds of Workday listing per poll; boards not reached go first next run
WORKDAY_CHECK_BUDGET = 520  # seconds of Workday listing for --check, --dry-run and --audit (validate.yml times out at 600)
WORKDAY_PAGE = 20          # the most postings Workday returns per request (21 or more is an HTTP 400)
WORKDAY_MAX_POSTINGS = 400  # left after the Canada and job-family filters; more means the filters did not apply
WORKDAY_MAX_PAGES = WORKDAY_MAX_POSTINGS // WORKDAY_PAGE
WORKDAY_RETRY_WAITS = (5, 15)  # seconds before retrying a Workday request answered with HTTP 429 (it often works)
REFUSALS_TO_STOP = 2       # Workday (or Eightfold) requests in a row refused even after retrying: stop asking for this run
CANADA_ID = "a30a87ed25634629aa6c3958aa2b91ea"  # Workday's id for the country Canada, the same in every tenant
TECH_FAMILY_WORDS = (      # a Workday job family whose name has one of these is always fetched...
    "technology", "technologies", "tech", "technical", "information technology", "it", "software", "engineering",
    "engineer", "development", "developer", "devops", "data", "analytics", "digital", "architecture", "infrastructure",
    "cloud", "cyber", "cybersecurity", "security", "platform", "systems", "artificial intelligence", "ai",
    "machine learning", "quantitative", "markets", "trading", "innovation", "product")
NON_TECH_FAMILY_WORDS = (  # ...and one named with these (and no technology word) is skipped
    "sales", "retail", "service", "services", "customer", "client relationships", "relationship", "advisor", "advisory",
    "claims", "underwriting", "call centre", "call center", "contact center", "contact centre", "branch",
    "human resources", "hr", "talent", "legal", "law", "compliance", "audit", "finance", "accounting", "actuarial",
    "marketing", "communications", "administration", "administrative", "assistant", "facilities", "procurement",
    "sourcing", "executives", "brand", "franchise")
REMOTE_WORDS = ("remote", "virtual", "anywhere", "distributed", "work from home")
WORKPLACE_WORDS = (*REMOTE_WORDS, "hybrid", "in office", "on site", "onsite", "multiple locations")
HOME_REGIONS = ("canada", "ontario")         # a role here is open to you
HOME_CODES = {"ON": "ontario", "CAN": "canada"}  # their codes; matched case-sensitively, so "on" and "can" never count
OTHER_PROVINCES = ("british columbia", "alberta", "saskatchewan", "manitoba", "quebec", "québec", "nova scotia",
                   "new brunswick", "newfoundland", "labrador", "prince edward island", "yukon", "northwest territories",
                   "nunavut")
WIDE_REGIONS = ("north america", "americas")  # only counts when remote: may or may not include Canada
US_WORDS = ("us", "usa", "u.s.", "united states")
HOME_TIME_ZONE_WORDS = ("east coast",)       # Toronto's own time zone: "Canada (East Coast/ET)" is still all of Canada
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
    "successfactors": "https://{slug}/sitemap.xml",  # slug: the careers host; an RSS feed of every job (/services/ is robots-disallowed)
    "jsonld": "https://{slug}/sitemap.xml",  # slug: the careers host; its job pages' links (Radancy, iCIMS)
    "recruitee": "https://{slug}.recruitee.com/api/offers/",  # every published offer, with its description
}
GREENHOUSE_APPLY = "https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={id}"
LINKEDIN_PEOPLE = "https://www.linkedin.com/search/results/people/?network=%5B%22F%22%2C%22S%22%5D"  # 1st and 2nd degree
COPY_LIMIT = 256           # the most text a Telegram copy button can hold
MESSAGE_ROOM = 40          # characters a referral message should leave for the job title and company
PLACEHOLDER = re.compile(r"\{(title|company)\}")  # filled in from the job, in a referral message
TITLE_CUT = re.compile(r",\s| - | \(| \|")       # where a long job title is cut first: "Engineer, Payments" -> "Engineer"
ASTRAL = re.compile("[\U00010000-\U0010ffff]")    # emoji and the like: 2 UTF-16 units each, which is how Telegram may count
DEFAULT_MESSAGES = (       # the copy buttons when the REFERRAL_MESSAGES secret is not set: (label, text)
    ("📋 Ask referral", "Hi! Thanks for connecting. I'm applying for {title} at {company}. Would you be open to "
                        "referring me, or to a quick chat about the team? Happy to send my resume. Thanks!"),
    ("📋 Recruiter", "Hi! I've just applied for {title} at {company}. Could you take a look at my application, or "
                     "point me to the right recruiter? Thanks!"))


class FetchError(Exception):
    """A board could not be read.  `transient`: a timeout, reset, 5xx, 429 or time-out that may well work next time."""

    def __init__(self, message, status=None, transient=False):
        super().__init__(message)
        self.status = status
        self.transient = transient


class ConfigError(Exception):
    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


class StateError(Exception):
    pass


class TelegramFatal(Exception):
    """Bad token or chat: retrying can never work, so the run must fail loudly."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status  # the HTTP status Telegram answered with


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
NEUTRAL = word_regex((*WORKPLACE_WORDS, *HOME_REGIONS, *WIDE_REGIONS, *US_WORDS, *HOME_TIME_ZONE_WORDS))
ELEMENT_SPLIT = re.compile(r"\s*[|;/&]\s*|\s+(?:and|or)\s+")  # case-sensitive: "Remote - OR" is Oregon
TECH_FAMILY = word_regex(TECH_FAMILY_WORDS)
NON_TECH_FAMILY = word_regex(NON_TECH_FAMILY_WORDS)
WORKDAY_SLUG = re.compile(r"(?P<tenant>[\w-]+)\.(?P<wd>wd\d+)/(?P<site>[\w.-]+)")
WORKDAY_URL = re.compile(  # a careers URL pasted as the slug: https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers/...
    r"(?:https?://)?(?P<tenant>[\w-]+)\.(?P<wd>wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[a-z]{2}/)?(?P<site>[\w.-]+)", re.I)
HOST = r"[a-z0-9-]+(?:\.[a-z0-9-]+)+"
CAREERS_HOST = re.compile(rf"(?:https?://)?(?P<host>{HOST})(?:[/?#].*)?", re.I)
EIGHTFOLD_SLUG = re.compile(rf"(?P<host>{HOST})(?:/(?P<domain>{HOST}))?", re.I)  # jobs.autodesk.com, hsbc.eightfold.ai/hsbc.com
EIGHTFOLD_URL = re.compile(rf"https?://(?P<host>{HOST})(?:[/?#].*)?", re.I)  # a careers URL pasted as the slug
SUCCESSFACTORS_LOCATION = re.compile(r"\s*\((?:[^()]|\([^()]*\))*,\s*[A-Z]{2,3},\s*[A-Z]{2}(?:,\s*[A-Za-z0-9 ]+)?\)\s*$")
WORKDAY_MULTI = re.compile(r"\s*(?:\d+|multiple)\s+locations\s*", re.I)  # "2 Locations": the rest is on the job page
WORKDAY_POSTED = re.compile(r"posted\s+(today|yesterday|(\d+)\+?\s+days?\s+ago)", re.I)


# --------------------------------------------------------------------------- config

FILTER_KEYS = ("role", "never", "junior", "senior", "places", "places_in_ontario")
SCORING_KEYS = ("skills", "penalties", "priority_bonus", "hot_score")
ALERT_KEYS = ("quiet_below_hot", "max_per_run", "digest_days", "checkin_hour")
COMPANY_KEYS = ("name", "ats", "slug", "priority", "careers_page")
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
    linkedin_searches: list = field(default_factory=list)  # [(button label, LinkedIn link)]: the LINKEDIN_SEARCHES secret
    referral_messages: list = field(default_factory=lambda: list(DEFAULT_MESSAGES))  # [(label, text)]: REFERRAL_MESSAGES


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
        ats = company.get("ats")
        if ats not in ATS_NAMES:
            problems.append(f'{label}: ats must be one of {", ".join(ATS_NAMES)}')
        slug = company.get("slug")
        slug_ok = isinstance(slug, str) and (bool(workday_parts(slug)) if ats == "workday"
                                             else bool(careers_host(slug)) if ats in SITEMAP_HOSTS
                                             else bool(eightfold_parts(slug)) if ats == "eightfold"
                                             else slug == SINGLE_BOARDS[ats] if ats in SINGLE_BOARDS
                                             else bool(re.fullmatch(r"[\w.-]+", slug)))
        if not slug_ok:
            if ats == "workday":
                problems.append(f"{label}: slug must look like td.wd3/TD_Bank_Careers (or be the careers page URL)")
            elif ats in SITEMAP_HOSTS:
                problems.append(f"{label}: slug must be the careers site's host, like jobs.scotiabank.com")
            elif ats in SINGLE_BOARDS:
                problems.append(f'{label}: slug must be "{SINGLE_BOARDS[ats]}"')
            elif ats == "eightfold":
                problems.append(f"{label}: slug must be the careers site's host, like jobs.autodesk.com "
                                "(an *.eightfold.ai host needs its domain too: hsbc.eightfold.ai/hsbc.com)")
            else:
                problems.append(f"{label}: slug must be letters, digits, '.', '_' or '-'")
        if "priority" in company and not isinstance(company["priority"], bool):
            problems.append(f"{label}: priority must be true or false")
        if "careers_page" in company and not (ats == "ashby" and is_careers_page(company["careers_page"])):
            problems.append(f"{label}: careers_page is for an Ashby company: its own careers page, like "
                            "https://www.didero.ai/careers")
        if slug_ok and ats in ATS_NAMES:
            key = board_key(company)
            if key in seen:
                problems.append(f"{label}: duplicate board {key}")
            seen.add(key)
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


def labelled_lines(text, default_label):
    """[(line number, label, content)] from lines written `label | content`; a line with no `|` has the default label."""
    found = []
    for number, line in enumerate((text or "").splitlines(), 1):
        label, bar, content = line.partition("|")
        if not bar:
            label, content = "", line
        if content.strip() or bar:  # a label with nothing after it is kept, so it can be reported
            found.append((number, label.strip() or default_label, content.strip()))
    return found


def on_site(url, *hosts):
    """`url` when it is an https link on one of these hosts (or their subdomains); else ""."""
    if not isinstance(url, str):
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return ""
    return url if parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in hosts) else ""


def is_linkedin_url(url):
    return bool(on_site(url, "linkedin.com"))


def fill(template, **values):
    """`template` with each {title} or {company} replaced by its value (empty when not given); other braces stay."""
    return PLACEHOLDER.sub(lambda match: values.get(match[1], ""), template)


def utf16_len(text):
    """Telegram's length of a text, in UTF-16 units (an emoji counts twice): never under-counts the 256 it allows."""
    return len(text.encode("utf-16-le")) // 2


def referral_settings(env):
    """(saved LinkedIn searches, copy-button messages, warnings) from the optional LINKEDIN_SEARCHES and REFERRAL_MESSAGES.

    Both hold personal details (your school, past employers, your own words).  The repo and its Actions logs are public,
    so they live only in Actions secrets, and a warning names a line number, never what is on it.  No messages: empty."""
    searches, messages, warnings = [], [], []
    for number, label, link in labelled_lines(env.get("LINKEDIN_SEARCHES"), "🔎 LinkedIn"):
        if is_linkedin_url(link):
            searches.append((label, link))
        else:
            warnings.append(f"LINKEDIN_SEARCHES line {number} is not an https://…linkedin.com link: skipped")
    for number, label, text in labelled_lines(env.get("REFERRAL_MESSAGES"), "📋 Copy message"):
        if not text:
            warnings.append(f"REFERRAL_MESSAGES line {number} has a label but no message: skipped")
            continue
        bare = fill(text)  # without {title} and {company}
        room = COPY_LIMIT - utf16_len(bare)
        if re.search(r"\{\w+\}", bare):  # a {name} left over is something else
            warnings.append(f"REFERRAL_MESSAGES line {number} has a {{placeholder}} other than {{title}} and {{company}}")
        if room < MESSAGE_ROOM:
            warnings.append(f"REFERRAL_MESSAGES line {number} leaves {max(room, 0)} of {COPY_LIMIT} characters for the "
                            "title and company: shorten it")
        messages.append((label, text))
    return searches, messages, warnings


def load_config(path, private=False):
    """The compiled targets.json.  `private`: also read the personal referral secrets.

    Only a run with a live Telegram notifier passes it, so those secrets can reach Telegram and nothing else: a
    console preview or an Actions log never sees them, whichever way a run goes wrong."""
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
    searches, messages, referral_warnings = referral_settings(os.environ if private else {})
    cfg = build_config(raw, notes + config_warnings(raw) + referral_warnings)
    cfg.linkedin_searches = searches
    cfg.referral_messages = messages or cfg.referral_messages  # none of yours: the default messages
    return cfg


def workday_parts(slug):
    """(host, tenant, site) from "td.wd3/TD_Bank_Careers" or a pasted careers URL; None when it is neither."""
    slug = (slug or "").strip()
    match = WORKDAY_SLUG.fullmatch(slug) or WORKDAY_URL.match(slug)
    if not match:
        return None
    tenant, wd = match["tenant"].lower(), match["wd"].lower()
    return f"{tenant}.{wd}.{WORKDAY_DOMAIN}", tenant, match["site"]


def careers_host(slug):
    """"jobs.scotiabank.com" from that or a pasted careers URL; None when it is neither."""
    match = CAREERS_HOST.fullmatch((slug or "").strip())
    return match["host"].lower() if match else None


def eightfold_parts(slug):
    """(careers host, Eightfold domain) from "jobs.autodesk.com", "hsbc.eightfold.ai/hsbc.com" or a pasted careers URL.

    The domain names the employer to Eightfold's API: autodesk.com for jobs.autodesk.com (the host's last two labels)
    unless given; a shared *.eightfold.ai host says nothing about it, so there it must be given.  None when unusable.
    """
    slug = (slug or "").strip()
    match = EIGHTFOLD_SLUG.fullmatch(slug)
    if match:
        host, domain = match["host"], match["domain"] or ""
    elif match := EIGHTFOLD_URL.fullmatch(slug):
        host = match["host"]
        domain = (urllib.parse.parse_qs(urllib.parse.urlsplit(slug).query).get("domain") or [""])[0]
        if domain and not re.fullmatch(HOST, domain, re.I):
            return None
    else:
        return None
    host, domain = host.lower(), domain.lower()
    if not domain:
        if host.endswith(".eightfold.ai"):
            return None
        domain = ".".join(host.split(".")[-2:])
    return host, domain


def board_key(company):
    """"greenhouse/acme"; a Workday board is "workday/td.wd3/TD_Bank_Careers", a SuccessFactors one
    "successfactors/jobs.scotiabank.com", an Eightfold one "eightfold/jobs.autodesk.com", however the slug was written."""
    host = careers_host(company["slug"]) if company["ats"] in SITEMAP_HOSTS else None
    if host:
        return f"{company['ats']}/{host}"
    parts = eightfold_parts(company["slug"]) if company["ats"] == "eightfold" else None
    if parts:
        return f"eightfold/{parts[0]}"
    parts = workday_parts(company["slug"]) if company["ats"] == "workday" else None
    if parts:
        host, _, site = parts
        return f"workday/{host.removesuffix('.' + WORKDAY_DOMAIN)}/{site}"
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
    lookup_url: str = ""     # Workday: the job page (JSON) with the full locations, description and date
    partial_location: bool = False  # Workday: the listing showed "2 Locations"; only the first one is known yet
    day_only: bool = False   # the posting date is a day ("Posted Yesterday"), not a time
    title_only: bool = False  # scored without a description: its lookup failed, ran out of time, or came back empty


class Board(list):
    """A board's postings, plus how many the board lists before the filters a Workday fetch applies.

    `listed` is None when that is unknown (a Workday board fetched with its cached filters): never "0 jobs" then.
    """

    def __init__(self, jobs=(), listed=None):
        super().__init__(jobs)
        self.listed = listed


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


COUNTRY_CODES = {"CA": "Canada", "CAN": "Canada", "US": "United States"}  # as Lever, Eightfold and Amazon write them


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
        location = join_parts(location_element(primary, COUNTRY_CODES.get(code, code), remote),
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


def is_careers_page(url):
    """Whether `url` can be an embedded Ashby board's careers page: https, a host, no #fragment or spaces."""
    try:
        parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        return False
    return bool(parts and parts.scheme == "https" and parts.hostname and not parts.fragment
                and not re.search(r"\s", url))


def _parse_ashby(company, payload):
    # A company that embeds its board can switch off jobs.ashbyhq.com, whose links then say "job not found";
    # its own page opens a role with ?ashby_jid=<id>, Ashby's link for embedded boards.
    page = company.get("careers_page")
    jobs = []
    for j in payload["jobs"]:
        if j.get("isListed") is False:
            continue
        remote = bool(j.get("isRemote")) or str(j.get("workplaceType") or "").lower() == "remote"
        location = join_parts(location_element(j.get("location"), _ashby_country(j), remote),
                              *(location_element(s.get("location"), _ashby_country(s), remote)
                                for s in j.get("secondaryLocations") or []))
        job_url = j.get("jobUrl") or ""
        apply_url = j.get("applyUrl") or job_url
        if page:
            job_url = apply_url = page + ("&" if "?" in page else "?") + urllib.parse.urlencode({"ashby_jid": j["id"]})
        jobs.append(_job(company, "ashby", id=str(j["id"]), title=clean(j.get("title")), location=location,
                         apply_url=apply_url, details_url=job_url,
                         posted_at=parse_dt(j.get("publishedAt")),
                         description=clean(j.get("descriptionPlain")) or html_to_text(j.get("descriptionHtml"))))
    return jobs


def day_start(day):
    """The start of a calendar day in Toronto, in UTC."""
    return datetime(day.year, day.month, day.day, tzinfo=TZ).astimezone(timezone.utc)


def workday_posted(text, now):
    """"Posted Today / Yesterday / 3 Days Ago / 30+ Days Ago" -> the start of that day in Toronto; else None."""
    match = WORKDAY_POSTED.search(text or "")
    if not match:
        return None
    word = match[1].lower()
    days = 0 if word == "today" else 1 if word == "yesterday" else int(match[2])
    return day_start(now.astimezone(TZ).date() - timedelta(days=days))


def local_day(text, fmt="%Y-%m-%d"):
    """A date in `fmt` (Amazon: "December 7, 2026") -> the start of that day in Toronto; else None."""
    try:
        return day_start(datetime.strptime(clean(text), fmt).date())
    except (ValueError, TypeError):
        return None


def workday_day(value):
    """A job page's startDate ("2026-11-30", perhaps with a time) -> the start of that day in Toronto; else None."""
    return local_day(str(value or "")[:10])


def workday_api(slug):
    """(the base URL of a Workday site's JSON feed, the headers its careers page sends with each request)."""
    host, tenant, site = workday_parts(slug)
    return f"https://{host}/wday/cxs/{tenant}/{site}", workday_headers(host, site)


def _parse_workday(company, postings, now):
    """Workday listing postings -> Jobs.  externalPath is "/job/Toronto-ON/Senior-Java-Developer_R_1505684".

    A listing can hold a placeholder with only a requisition number (a hidden posting): it is skipped, unless most
    postings look like that, which means the API changed.
    """
    host, _, site = workday_parts(company["slug"])
    base, _ = workday_api(company["slug"])
    placeholders = [p for p in postings if not p.get("externalPath")]
    if len(placeholders) >= 3 and len(placeholders) * 2 > len(postings):
        raise FetchError(f"unexpected payload: {len(placeholders)} of {len(postings)} Workday postings have no externalPath")
    jobs = []
    for p in postings:
        path = p.get("externalPath")
        if not path:
            continue
        segments = [s for s in path.split("/") if s]
        last = segments[-1]
        location = clean(p.get("locationsText"))
        partial = not location or bool(WORKDAY_MULTI.fullmatch(location))
        if partial:  # the path still names the first location; the job page has them all
            location = clean(segments[1].replace("-", " ")) if len(segments) >= 3 else ""
        details = f"https://{host}/en-US/{site}{path}"
        jobs.append(_job(company, "workday", id=last.split("_", 1)[1] if "_" in last else last,  # the requisition id
                         title=clean(p.get("title")), location=location, apply_url=details + "/apply",
                         details_url=details, lookup_url=base + path,
                         partial_location=partial, posted_at=workday_posted(p.get("postedOn"), now), day_only=True))
    return jobs


def apply_workday_page(job, info):
    """Fill a Workday job from its job page: every location, the description, the posting day and the real URL."""
    remote = str(info.get("remoteType") or "").lower() == "remote"
    country = (info.get("country") or {}).get("descriptor") or ""
    others = [location_element(name, "", remote) for name in info.get("additionalLocations") or [] if isinstance(name, str)]
    location = join_parts(location_element(info.get("location"), country, remote), *others)
    if location:
        job.location, job.partial_location = location, False
    job.description = html_to_text(info.get("jobDescription")) or job.description
    job.posted_at = workday_day(info.get("startDate")) or job.posted_at
    if is_http_url(info.get("externalUrl")):
        job.details_url = info["externalUrl"]
        job.apply_url = job.details_url + "/apply"


def local_name(tag):
    """An XML tag without its namespace: "{http://www.sitemaps.org/schemas/sitemap/0.9}loc" -> "loc"."""
    return tag.rsplit("}", 1)[-1]


def _parse_successfactors(company, payload):
    """A SAP SuccessFactors careers site's /sitemap.xml (an RSS feed of every job) -> Jobs.

    Streamed item by item: Scotiabank's is 34 MB.  The feed carries no posting date, so `posted_at` stays None.
    A feed without a <channel>, or that is not XML at all, is an API change, never "no jobs".
    """
    jobs, channel, off_site, host = [], False, 0, careers_host(company["slug"])
    try:
        for _, node in ET.iterparse(io.BytesIO(payload)):  # end events: a <channel> that never closes is a ParseError
            if node.tag == "channel":
                channel = True
            if node.tag != "item":
                continue
            field = {local_name(child.tag): child.text or "" for child in node}  # g:id, g:location, ...
            node.clear()
            parts = urllib.parse.urlsplit(clean(field.get("link")))
            if parts.hostname != host:  # the Apply button opens this: it must stay on the careers site
                off_site += 1
                continue
            link = urllib.parse.urlunsplit(parts._replace(query="", fragment=""))  # the feed's own tracking parameters
            tail = re.search(r"/(\d+)/?$", parts.path)
            job_id = clean(field.get("id")) or (tail[1] if tail else "")
            title = clean(field.get("title"))
            jobs.append(_job(company, "successfactors", id=job_id, title=clean(SUCCESSFACTORS_LOCATION.sub("", title)) or title,
                             location=clean(field.get("location")), apply_url=link, details_url=link,
                             description=html_to_text(field.get("description"))))
    except ET.ParseError as e:
        raise ValueError(f"not an XML feed: {e}") from None
    if not channel:
        raise ValueError("the feed has no <channel>")
    if off_site and not jobs:
        raise ValueError(f"every link ({off_site}) points off the careers site {host}")
    return jobs


def require_most(missing, total, what):
    """A parser's guard: postings it had to skip (no location, a link off the site) would read as an empty board, so
    when they are most of them the API changed."""
    if missing * 2 > total:
        raise ValueError(f"{missing} of {total} {what}")


def listing_text(posting, *keys):
    """The description fields of a listing, as one text."""
    return html_to_text(" ".join(str(posting.get(key) or "") for key in keys))


def country_place(place):
    """("Toronto, ON, Canada", True) from "Toronto, ON, CA" or "Toronto, Ontario, Canada"; (text, False) elsewhere.

    The country is the last part: "ON,CA" is Ontario, "CA,US" is California.
    """
    parts = [clean(part) for part in str(place or "").split(",") if clean(part)]
    if not parts:
        return "", False
    parts[-1] = COUNTRY_CODES.get(parts[-1], parts[-1])
    canadian = parts[-1] == "Canada"
    return ", ".join(parts), canadian


@dataclass(frozen=True)
class EightfoldApi:
    """What differs between Eightfold's two job APIs: the newer PCSX one and the older v2 one some tenants still use."""
    search: str     # a page of the Canada search ({host}, {domain}, {start})
    details: str    # one job, with its description ({host}, {id}, {domain})
    wrapper: str    # the key the payload sits under ("" = top level)
    places: tuple   # posting fields holding its locations, first found wins
    workplace: str  # "onsite", "hybrid", "remote_local"...
    posted: str     # Unix seconds
    description: str


EIGHTFOLD_APIS = {
    "pcsx": EightfoldApi(
        "https://{host}/api/pcsx/search?domain={domain}&query=&location=Canada&start={start}&sort_by=timestamp",
        "https://{host}/api/pcsx/position_details?position_id={id}&domain={domain}&hl=en",
        "data", ("standardizedLocations", "locations"), "workLocationOption", "postedTs", "jobDescription"),
    "v2": EightfoldApi(
        "https://{host}/api/apply/v2/jobs?domain={domain}&start={start}&num=" + str(EIGHTFOLD_PAGE)
        + "&location=Canada&sort_by=timestamp",
        "https://{host}/api/apply/v2/jobs/{id}?domain={domain}",
        "", ("locations", "location"), "work_location_option", "t_create", "job_description"),
}


def eightfold_unwrap(api, payload):
    return payload[api.wrapper] if api.wrapper else payload


def eightfold_job_url(host, job_id):
    """The posting on the employer's careers site; also where Apply starts."""
    return f"https://{host}/careers/job/{job_id}"


def _parse_eightfold(company, payload):
    """An Eightfold listing ((api, positions) from fetch_eightfold) -> its Canadian Jobs.

    PCSX postings carry standardizedLocations ("Toronto, ON, CA"); the older v2 API plain "locations".  The API's
    Canada search is fuzzy (it can return Brazilian jobs), so a posting with no Canadian location is dropped.  Its
    description comes from a second request, for matches only (see eightfold_description).
    """
    name, positions = payload
    api, (host, domain) = EIGHTFOLD_APIS[name], eightfold_parts(company["slug"])
    jobs, unplaced = [], 0
    for p in positions:
        places = next((p[key] for key in api.places if p.get(key)), [])
        places = [place for place in ([places] if isinstance(places, str) else places) if isinstance(place, str) and place.strip()]
        unplaced += not places
        remote = str(p.get(api.workplace) or "").startswith("remote")
        canadian = [text for text, home in map(country_place, places) if home]
        if not canadian:
            continue
        job_id = urllib.parse.quote(str(p["id"]))
        posted = p.get(api.posted)
        details = api.details.format(host=host, id=job_id, domain=domain)
        url = eightfold_job_url(host, job_id)
        jobs.append(_job(company, "eightfold", id=job_id, title=clean(p["name"]), apply_url=url, details_url=url,
                         location=join_parts(*(location_element(text, "", remote) for text in canadian)),
                         posted_at=parse_dt(posted * 1000) if _is_int(posted) else None, lookup_url=details))
    require_most(unplaced, len(positions), "Eightfold postings have no locations")
    return jobs


def deslug(text):
    """"senior-staff-software-developer" -> "Senior Staff Software Developer" (a job link's words, until its page is read)."""
    return " ".join(word[:1].upper() + word[1:] for word in urllib.parse.unquote(text).replace("-", " ").split())


def sitemap_root(payload):
    """A sitemap's kind ("urlset", or "sitemapindex": a list of sitemaps) and entries, each {"loc": ..., "lastmod": ...}."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as e:
        raise ValueError(f"not an XML sitemap: {e}") from None
    return local_name(root.tag), [{local_name(child.tag): clean(child.text) for child in node} for node in root]


def sitemap_entries(payload):
    """A sitemap's <url> entries."""
    kind, entries = sitemap_root(payload)
    if kind != "urlset":
        raise ValueError("the sitemap has no <urlset>")
    return entries


def placeless(url, lastmod, **links):
    """A sitemap job whose link names no place: its page has it, and its <lastmod> dates it meanwhile."""
    return dict(location="", partial_location=True, apply_url=url, lookup_url=url, posted_at=workday_day(lastmod),
                day_only=True) | links


def _parse_jsonld(company, entries):
    """A careers site's sitemap entries (read_sitemap) -> a Job per job page link.

    Each Job is completed from its page's JSON-LD when it matters.
    Radancy links name the city (/job/toronto/<title>/27595/<id>), so only a new role passing the title and location
    rules has its page read.  iCIMS (/jobs/<id>/<title>/job) and Phenom (/us/en/job/<id>/<title>) links name no
    place: each new role passing the title rule has its page read for the place; its <lastmod> dates it meanwhile
    (Radancy's is the sitemap's own build time).  Links off the careers site are ignored.
    """
    host = careers_host(company["slug"])
    jobs, off_site = [], 0
    for field in entries:
        url = field.get("loc", "")
        parts = urllib.parse.urlsplit(url)
        if parts.hostname != host or parts.scheme != "https":
            off_site += 1
            continue
        if match := RADANCY_JOB.fullmatch(parts.path):
            where = dict(location=deslug(match["city"]), apply_url=url, lookup_url=url)
        else:  # the place is on the page
            match, apply_to, read_at = next(((found, apply_to, read_at) for shape, apply_to, read_at in PLACELESS_JOBS
                                             if (found := shape.fullmatch(parts.path))), (None, "", ""))
            if not match:
                continue  # a category or search page
            where = placeless(url, field.get("lastmod"), apply_url=url + apply_to, lookup_url=url + read_at)
        jobs.append(_job(company, "jsonld", id=match["id"], title=deslug(match["title"]), details_url=url, **where))
    if off_site and not jobs:  # the site moved: not "no jobs"
        raise ValueError(f"every link ({off_site}) points off the careers site {host}")
    return jobs


def _parse_shopify(company, entries):
    """Shopify's careers sitemap -> a Job per role (/careers/<title>_<uuid>).  The link names no place: a new role
    passing the title rule has its page read (shopify_posting, apply_microdata_posting); its <lastmod> dates it
    meanwhile."""
    jobs = []
    for entry in entries:
        url = on_site(entry.get("loc"), "www.shopify.com")
        if match := SHOPIFY_JOB.fullmatch(urllib.parse.urlsplit(url).path):
            jobs.append(_job(company, "shopify", id=match["id"], title=deslug(match["title"]), details_url=url,
                             **placeless(url, entry.get("lastmod"))))
    require_most(len(entries) - len(jobs), len(entries), "links in Shopify's careers sitemap are not job pages")
    return jobs


def _parse_amd(company, postings):
    """AMD's Canada search -> Jobs; the description is in the listing.  Cities come in capitals ("MARKHAM")."""
    jobs = []
    for p in postings:
        if p.get("country_code") != "CA":
            continue  # the location filter is a search, not a guarantee
        city = clean(p.get("city"))
        place = location_element(", ".join(filter(None, (city.title() if city.isupper() else city, clean(p.get("state"))))), "Canada")
        job_id = urllib.parse.quote(str(p["req_id"]))
        details = AMD_JOB.format(id=job_id)
        jobs.append(_job(company, "amd", id=job_id, title=clean(p["title"]), location=place,
                         apply_url=on_site(p.get("apply_url"), "icims.com") or details, details_url=details,
                         posted_at=parse_dt(p.get("posted_date")),
                         description=listing_text(p, "description", "responsibilities", "qualifications")))
    require_most(len(postings) - len(jobs), len(postings), "AMD postings in its Canada search are not in Canada")
    return jobs


def _parse_recruitee(company, payload):
    """A Recruitee careers site's offers -> Jobs; each lists its places and description."""
    jobs = []
    for o in payload["offers"]:
        remote = o.get("remote") is True
        places = [location_element(", ".join(filter(None, (clean(place.get("city")), clean(place.get("state"))))),
                                   COUNTRY_CODES.get(place.get("country_code"), place.get("country")), remote)
                  for place in o.get("locations") or [] if isinstance(place, dict)]
        details = (on_site(o.get("careers_url"), "recruitee.com")
                   or f"https://{company['slug']}.recruitee.com/o/{urllib.parse.quote(str(o['slug']))}")
        jobs.append(_job(company, "recruitee", id=str(o["id"]), title=clean(o["title"]),
                         location=join_parts(*places) or location_element(o.get("location"), "", remote),
                         apply_url=on_site(o.get("careers_apply_url"), "recruitee.com") or details, details_url=details,
                         posted_at=parse_dt(str(o.get("published_at") or "").replace(" UTC", "+00:00")),
                         description=listing_text(o, "description", "requirements")))
    return jobs


def _parse_amazon(company, postings):
    """amazon.jobs search results (Canada) -> Jobs.  Each location is a JSON string; the description is in the listing."""
    jobs = []
    for j in postings:
        places = [json.loads(raw) if isinstance(raw, str) else raw for raw in j.get("locations") or []]
        location = join_parts(*(location_element(country_place(place.get("normalizedLocation"))[0], "",
                                                 str(place.get("type")).upper() == "REMOTE") for place in places))
        details = f"https://www.amazon.jobs{j['job_path']}" if str(j.get("job_path")).startswith("/") else ""
        jobs.append(_job(company, "amazon", id=str(j["id_icims"]), title=clean(j.get("title")),
                         location=location or country_place(j.get("normalized_location"))[0],
                         apply_url=on_site(j.get("url_next_step"), "amazon.jobs") or details, details_url=details,
                         posted_at=local_day(j.get("posted_date"), "%B %d, %Y"), day_only=True,
                         description=listing_text(j, "description", "basic_qualifications", "preferred_qualifications")))
    return jobs


def _parse_ibm(company, hits):
    """IBM careers search results (Canada) -> Jobs.  A Confluent or Red Hat role is shown under that name.

    The listing has only a generic summary and its job pages are behind a bot challenge, so these jobs are scored on
    their titles.  "Multiple Cities" (within the Canada filter) reads as Canada.
    """
    jobs, offsite = [], 0
    for hit in hits:
        info = hit["_source"]
        url = on_site(info.get("url"), "careers.ibm.com")
        offsite += not url
        if not url:
            continue  # the Apply button opens this: it must stay on IBM's careers site
        title, city = clean(info.get("title")), clean(info.get("field_keyword_19"))
        place = "Canada (multiple cities)" if city.lower() == "multiple cities" else country_place(city)[0]
        brand = next((b for b in IBM_BRANDS if re.search(rf"(?<!\w){re.escape(b)}(?!\w)", title)), None)
        if brand:  # "Confluent - Principal Developer" reads "Confluent · Principal Developer"
            title = re.sub(rf"^{re.escape(brand)}\s*[-–]\s*", "", title) or title
        jobs.append(_job({**company, "name": brand} if brand else company, "ibm",
                         id=(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("jobId") or [hit["_id"]])[0], title=title,
                         location=location_element(place, "", clean(info.get("field_keyword_17")).lower() == "remote"),
                         apply_url=url, details_url=url, posted_at=workday_day(info.get("dcdate")), day_only=True))
    require_most(offsite, len(hits), "IBM jobs have no careers.ibm.com link")
    return jobs


def atlassian_place(text):
    """"Canada -     Canada" -> "Canada"; "Toronto - Canada" -> "Toronto, Canada"."""
    return ", ".join(dict.fromkeys(filter(None, (clean(part) for part in text.split(" - ")))))


def _parse_atlassian(company, listings):
    """Atlassian's list of every job -> its Canadian Jobs.  It carries no posting date (only when a job was updated)."""
    jobs, unplaced = [], 0
    for j in listings:
        places = [atlassian_place(p) for p in j.get("locations") or [] if isinstance(p, str) and p.strip()]
        unplaced += not places
        remote = any(p.lower() == "remote" for p in places)
        canadian = [p for p in places if HOME.search(p)]
        if not canadian:
            continue
        job_id = urllib.parse.quote(str(j["id"]))
        details = f"https://www.atlassian.com/company/careers/details/{job_id}"
        jobs.append(_job(company, "atlassian", id=job_id, title=clean(j.get("title")),
                         location=join_parts(*(location_element(p, "", remote) for p in canadian)),
                         apply_url=on_site(j.get("applyUrl"), "icims.com", "atlassian.com") or details,
                         details_url=details, description=listing_text(j, "overview", "responsibilities", "qualifications")))
    require_most(unplaced, len(listings), "Atlassian jobs have no locations")
    return jobs


def _parse_google(company, postings):
    """Google's newest Toronto-area roles (page 1 of its careers search) -> Jobs.  A YouTube or DeepMind role keeps that name.

    Each is a list: [id, title, apply link, responsibilities, qualifications, _, _, company, _, places, about, _,
    created (seconds, nanos), ...]; places are [name, addresses, city, postcode, region, country].
    """
    jobs = []
    for j in postings:
        job_id, title, apply, owner, places, created = j[0], j[1], j[2], j[7], j[9], j[12]
        if not isinstance(job_id, str) or not isinstance(places, list):
            raise ValueError("unexpected Google job layout")
        text = " ".join(str(part[1]) for part in (j[10], j[3], j[4]) if isinstance(part, list) and len(part) > 1 and part[1])
        name = clean(owner) if isinstance(owner, str) and clean(owner) not in ("", "Google") else None
        details = GOOGLE_JOB.format(id=urllib.parse.quote(job_id))
        jobs.append(_job({**company, "name": name} if name else company, "google", id=job_id, title=clean(title),
                         location=join_parts(*(country_place(place[0])[0] for place in places if place and isinstance(place[0], str))),
                         apply_url=on_site(apply, "google.com") or details, details_url=details,
                         posted_at=parse_dt(created[0] * 1000) if isinstance(created, list) and _is_int(created[0]) else None,
                         description=html_to_text(text)))
    return jobs


PARSERS = {"greenhouse": _parse_greenhouse, "lever": _parse_lever, "ashby": _parse_ashby,
           "successfactors": _parse_successfactors, "eightfold": _parse_eightfold, "jsonld": _parse_jsonld,
           "amazon": _parse_amazon, "ibm": _parse_ibm, "atlassian": _parse_atlassian, "google": _parse_google,
           "amd": _parse_amd, "shopify": _parse_shopify, "recruitee": _parse_recruitee}


def parse_jobs(ats, company, payload):
    """Normalize one board's API payload into Jobs (Workday boards are listed and parsed by fetch_workday)."""
    return PARSERS[ats](company, payload)


# --------------------------------------------------------------------------- HTTP

_cookie_hosts = set()  # hosts whose visitor cookies are kept for the run (never saved): see keep_cookies
_cookie_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def keep_cookies(host):
    """Send `host` back the cookies it sets, as a browser would, for the rest of this run.

    Microsoft's Eightfold site answers HTTP 429 to a request without its visitor cookies, and sets them in that
    answer; Eightfold's usual retry after a 429 (paced_get) then sends them, and is answered.  Other hosts get no cookies.
    """
    _cookie_hosts.add(host.lower())


def http_bytes(url, body=None, headers=None):
    """GET a document, or POST `body` as JSON (gzip when the server offers it); the response bytes.

    One retry after 2 s on timeouts and 5xx; a 4xx (including 429, "too many requests") is raised at once.
    Extra `headers` never replace our own User-Agent.  A host in keep_cookies gets back the cookies it set.
    A link with non-ASCII characters (a sitemap's "…-engineer-—-ai") is percent-encoded first, as a browser does.
    """
    url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")  # only what urllib can't send; escapes stay as they are
    cookies = (urllib.parse.urlsplit(url).hostname or "") in _cookie_hosts
    open_url = _cookie_opener.open if cookies else urllib.request.urlopen
    headers = {**(headers or {}), "User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"}
    data = None if body is None else json.dumps(body).encode("utf-8")
    if data is not None:
        headers["Content-Type"] = "application/json"
    failure = None
    for attempt in (1, 2):
        try:
            request = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
            with open_url(request, timeout=HTTP_TIMEOUT) as response:
                body = response.read(HTTP_MAX_BYTES + 1)
                if response.headers.get("Content-Encoding") == "gzip":
                    unzip = zlib.decompressobj(zlib.MAX_WBITS | 16)
                    body = unzip.decompress(body, HTTP_MAX_BYTES + 1)
                    if len(body) <= HTTP_MAX_BYTES and not unzip.eof:
                        raise EOFError("the gzip stream is cut off")
            if len(body) > HTTP_MAX_BYTES:
                raise FetchError(f"the response is over {HTTP_MAX_BYTES // 1_000_000} MB")
            return body
        except urllib.error.HTTPError as e:
            failure = FetchError(f"HTTP {e.code}", e.code, transient=e.code >= 500 or e.code == 429)
            if e.code < 500:
                raise failure from None
        except (OSError, EOFError, zlib.error, http.client.HTTPException) as e:  # timeouts, resets, bad gzip
            reason = getattr(e, "reason", e)  # a typo'd host will not fix itself; a flaky resolver (EAI_AGAIN) will
            no_such_host = isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_NONAME
            failure = FetchError(f"{type(e).__name__}: {e}", transient=not no_such_host)
        if attempt == 1:
            time.sleep(2)
    raise failure


def http_json(url, body=None, headers=None):
    """GET a JSON document, or POST `body` as JSON (see http_bytes)."""
    try:
        return json.loads(http_bytes(url, body, headers))
    except ValueError as e:
        raise FetchError(f"bad JSON ({e})") from None


_host_lock = threading.Lock()
_host_ready = {}


FAMILIES = ("workday", "eightfold")  # job systems whose tenants share one backend, and so one pace and one patience


@dataclass(frozen=True)
class FamilyRules:
    gap: float          # seconds between any two of the family's requests
    retry_waits: tuple  # seconds before retrying a request answered with HTTP 429
    run_budget: int     # seconds of listing per poll; boards not reached go first next run
    check_budget: int   # seconds of listing for --check, --dry-run and --audit


def family_rules(family):
    """A family's pace and budgets.  (Read at call time: tests patch the constants.)"""
    return {"workday": FamilyRules(WORKDAY_GAP, WORKDAY_RETRY_WAITS, WORKDAY_RUN_BUDGET, WORKDAY_CHECK_BUDGET),
            "eightfold": FamilyRules(EIGHTFOLD_GAP, EIGHTFOLD_RETRY_WAITS, EIGHTFOLD_RUN_BUDGET, EIGHTFOLD_CHECK_BUDGET)}[family]


_refused = Counter()  # family -> its requests in a row refused even after retrying; cleared when a run starts fetching


def refusing(family):
    """True once REFUSALS_TO_STOP of a family's requests in a row were refused: ask it nothing more this run."""
    return _refused[family] >= REFUSALS_TO_STOP


def get_json(url, body=None, headers=None, family=None):
    """http_json, paced (see paced_get)."""
    return paced_get(http_json, url, body, headers, family)


def paced_get(fetch, url, body=None, headers=None, family=None):
    """`fetch` (http_json, or http_bytes for an XML feed), spaced out per host (a family's hosts together); safe across threads.

    From GitHub's runners Workday's Cloudflare refuses about one request in five (HTTP 429), at any pace; the same
    request a few seconds later usually works, so a family's requests are retried after a pause (family_rules).
    Once its requests keep being refused even so, that family is not asked again this run (see `refusing`).
    Every Workday host is recognized by name; Eightfold's (jobs.autodesk.com, hsbc.eightfold.ai) are named by the caller.
    """
    host = urllib.parse.urlsplit(url).netloc.lower()
    family = family or ("workday" if host.endswith("." + WORKDAY_DOMAIN) else None)
    if family and refusing(family):
        raise FetchError(f"skipped: {family.title()} is refusing requests (HTTP 429)", 429, transient=True)
    key, gap, waits = (family, family_rules(family).gap, family_rules(family).retry_waits) if family else (host, HOST_GAP, ())
    for attempt in range(len(waits) + 1):
        with _host_lock:
            now = time.monotonic()
            wait = max(0.0, _host_ready.get(key, 0.0) - now)
            _host_ready[key] = now + wait + gap
        if wait:
            time.sleep(wait)
        try:
            answer = fetch(url, body, headers)
        except FetchError as e:
            if e.status != 429 or attempt == len(waits):
                if family and e.status == 429:
                    _refused[family] += 1
                raise
            time.sleep(waits[attempt])
        else:
            if family:
                _refused[family] = 0
            return answer


def workday_headers(host, site):
    """The headers a Workday careers page sends with its own requests (Cloudflare refuses requests without them)."""
    return {"Accept-Language": "en-US", "Origin": f"https://{host}", "Referer": f"https://{host}/en-US/{site}"}


def check_parsed(jobs):
    """Raise FetchError when postings come out without ids, titles, apply links or locations.

    That means the API changed shape. Reporting it as a failure is the point: otherwise every posting would
    quietly stop matching and the board would look like it simply has no news.
    """
    broken = sum(1 for job in jobs if not (job.id and job.title and is_http_url(job.apply_url)))
    if broken * 2 > len(jobs):
        raise FetchError(f"unexpected payload: {broken} of {len(jobs)} postings lack an id, title or apply link")
    unplaced = sum(1 for job in jobs if not job.location and not job.partial_location)  # partial: its page has it
    if len(jobs) >= 5 and unplaced * 10 > len(jobs) * 9:
        raise FetchError(f"unexpected payload: {unplaced} of {len(jobs)} postings have no location")


@dataclass(frozen=True)
class FacetValue:
    param: str        # the facetParameter to send it under ("locationCountry", "jobFamilyGroup", ...)
    descriptor: str   # what the careers page shows ("Canada", "Technology Solutions", "Toronto, ON")
    id: str
    count: int


def facet_values(facets, parent=""):
    """Every value of a Workday listing's facets, nested groups (locationMainGroup -> locations) flattened."""
    for facet in facets:
        param = facet.get("facetParameter") or parent
        for value in facet.get("values") or []:
            if "values" in value:
                yield from facet_values([value], param)
            elif value.get("id"):
                yield FacetValue(param, clean(value.get("descriptor")), str(value["id"]), int(value.get("count") or 0))


@dataclass
class WorkdayPlan:
    """Which facets a Workday board is fetched with, and what they leave out (for --check and --audit)."""
    applied: dict              # facetParameter -> [value ids]: what every page request sends
    where: str = ""            # "Canada [locationCountry]" or "3 Canadian locations [locations]"; "" = worldwide
    places: list = field(default_factory=list)    # [FacetValue] location values applied (when there is no country)
    families: list = field(default_factory=list)  # [FacetValue] job families fetched
    left_out: list = field(default_factory=list)  # [FacetValue] job families skipped as non-technical
    scoped: dict = field(default_factory=dict)    # value id -> postings within the location filter (page 1's facets)

    @property
    def family_param(self):
        return self.families[0].param if self.families else ""


def near_home(cfg, text):
    """True for a location value worth fetching: in the GTA, or anywhere in Canada (it may be remote)."""
    return bool(_home_region(text) or PROVINCES.search(text) or (cfg and (cfg.places.search(text) or
                                                                         judge_location(cfg, text))))


def workday_plan(facets, cfg=None):
    """Pick a Workday board's filters from its listing's facets: Canada, then the job families worth fetching.

    Loose on purpose.  Location: Canada from a country facet, else every Canadian location value (a remote role
    can sit in any city).  Job families: all but those named only with non-technical words (sales, claims, HR...),
    because banks file some engineers under business lines ("TD Asset Management"); of the family facets, the one
    that leaves the fewest postings is used.  A board without such facets is fetched without that filter.
    """
    values = list(facet_values(facets))
    plan = WorkdayPlan({})
    canada = next((v for v in values if v.id == CANADA_ID or v.descriptor.lower() == "canada"), None)
    if canada:
        plan.applied[canada.param], plan.where = [canada.id], f"Canada [{canada.param}]"
    else:
        by_param = {}
        for v in values:
            if re.search("location|city|country", v.param, re.I) and near_home(cfg, v.descriptor):
                by_param.setdefault(v.param, []).append(v)
        if by_param:
            param, plan.places = max(by_param.items(), key=lambda item: sum(v.count for v in item[1]))
            plan.applied[param] = [v.id for v in plan.places]
            plan.where = f"{plural(len(plan.places), 'Canadian location')} [{param}]"
    best = None
    for param in dict.fromkeys(v.param for v in values if "family" in v.param.lower()):
        families = [v for v in values if v.param == param]
        kept = [v for v in families if TECH_FAMILY.search(v.descriptor) or not NON_TECH_FAMILY.search(v.descriptor)]
        if kept and len(kept) < len(families):
            cost = sum(v.count for v in kept)
            if best is None or cost < best[0]:
                best = (cost, kept, [v for v in families if v not in kept])
    if best:
        _, plan.families, plan.left_out = best
        plan.applied[plan.family_param] = [v.id for v in plan.families]
    return plan


def workday_query(applied, offset=0, limit=WORKDAY_PAGE):
    return {"appliedFacets": applied, "limit": limit, "offset": offset, "searchText": ""}


def workday_listing(url, headers, applied, max_pages=WORKDAY_MAX_PAGES, cap=None):
    """(postings, total, page 1's facets) of a filtered Workday listing, read page by page.

    Stops at a short page, at a page that adds nothing new (a tenant that ignores the offset), or after max_pages.
    With `cap`, a listing bigger than that is a FetchError: the filters did not apply.
    """
    postings, paths, total, facets = [], set(), None, []
    for page in range(max_pages):
        data = get_json(url, workday_query(applied, offset=page * WORKDAY_PAGE), headers)
        batch = data["jobPostings"]
        if total is None:  # Workday reports the total on the first page only
            total, facets = data["total"], data.get("facets") or []
            if not _is_int(total):
                raise FetchError("unexpected payload: the Workday total is not a number")
            if cap is not None and total > cap:
                raise FetchError(f"{total} postings after the Workday filters (over {cap}); run --audit to see them")
        fresh = [p for p in batch if not p.get("externalPath") or p["externalPath"] not in paths]
        paths.update(p.get("externalPath") for p in fresh)
        postings += fresh
        if len(batch) < WORKDAY_PAGE or len(postings) >= total or not any(p.get("externalPath") for p in fresh):
            break
    return postings, total, facets


def complete_listing(postings, total, system="Workday"):
    """A listing that came back short of its total is an error, never a partial board."""
    if len(postings) < total - max(2, total // 20):
        raise FetchError(f"unexpected payload: {system} listed {len(postings)} of {total} postings")


def fetch_workday(company, cfg=None, now=None, plans=None, known=None):
    """A Workday board's postings within its filters: every page, or a FetchError.

    The filters are `known` (cached in state.json for the day) or read from a first request for the board's
    facets.  A partial list is never returned: roles missing from it would look closed, and new ones go unseen.
    """
    base, headers = workday_api(company["slug"])
    url, listed, listing = base + "/jobs", None, None
    if known is not None:
        try:
            listing = workday_listing(url, headers, known, cap=WORKDAY_MAX_POSTINGS)
            complete_listing(*listing[:2])
        except FetchError as e:
            if e.status == 429:
                raise
            listing = None  # the cached facet ids went stale (refused, or ignored): read the facets again
    if listing is None:
        first = get_json(url, workday_query({}, limit=1), headers)
        if not isinstance(first, dict) or not isinstance(first.get("facets"), list) or not _is_int(first.get("total")):
            raise FetchError("unexpected payload: the Workday listing has no facets or total")
        plan, listed = workday_plan(first["facets"], cfg), first["total"]
        listing = workday_listing(url, headers, plan.applied, cap=WORKDAY_MAX_POSTINGS)
        plan.scoped = {v.id: v.count for v in facet_values(listing[2])}
        if plans is not None:
            plans[board_key(company)] = plan
    postings, total, facets = listing
    complete_listing(postings, total)
    if listed is None:  # with cached filters: page 1's facet counts are 0 only when the whole board is empty
        listed = total or sum(v.count for v in facet_values(facets))
    return Board(_parse_workday(company, postings, now or datetime.now(timezone.utc)), listed)


def eightfold_headers(host):
    """What the careers page sends with its own API requests (Eightfold refuses requests without them)."""
    return {"Origin": f"https://{host}", "Referer": f"https://{host}/careers"}


class NoPcsx(FetchError):
    """The tenant refused the first PCSX request (HTTP 403): it serves only the older v2 API."""


def read_pages(page, system, cap, key="id"):
    """Every posting of a paged Canada search: page(start) -> (postings, total), until the total is reached.

    A listing that ends short of its total is an error, never a partial board (as for Workday), and so is one over
    `cap`: the country filter did not apply.
    """
    postings, ids, total = [], set(), None
    while total is None or len(postings) < total:
        batch, total = page(len(postings))
        if not _is_int(total) or not isinstance(batch, list):
            raise FetchError(f"unexpected payload: the {system} listing has no count or postings")
        if total > cap:
            raise FetchError(f"{total} postings in {system}'s Canada search (over {cap}); run --audit")
        fresh = [p for p in batch if p[key] not in ids]
        ids.update(p[key] for p in fresh)
        postings += fresh
        if not fresh:
            break
    complete_listing(postings, total, system)
    return postings


def eightfold_listing(host, domain, name):
    """Every posting of an Eightfold tenant's Canada search, 10 a request, through one of its APIs."""
    api = EIGHTFOLD_APIS[name]

    def page(start):
        try:
            data = get_json(api.search.format(host=host, domain=domain, start=start), headers=eightfold_headers(host),
                            family="eightfold")
        except FetchError as e:
            if e.status == 403 and name == "pcsx" and not start:
                raise NoPcsx(str(e), 403) from None
            raise
        data = eightfold_unwrap(api, data)
        return data["positions"], data["count"]
    return read_pages(page, "Eightfold", EIGHTFOLD_MAX_POSTINGS)


def fetch_amazon():
    """Every Canadian posting on amazon.jobs, 100 a request."""
    def page(start):
        data = get_json(AMAZON_SEARCH.format(limit=AMAZON_PAGE, start=start))
        return data["jobs"], data["hits"]
    return read_pages(page, "Amazon", AMAZON_MAX_POSTINGS, key="id_icims")


def fetch_ibm():
    """Every Canadian posting in IBM's careers search (POST)."""
    def page(start):
        hits = get_json(IBM_SEARCH, {**IBM_QUERY, "from": start})["hits"]
        return hits["hits"], hits["total"]["value"]
    return read_pages(page, "IBM", IBM_MAX_POSTINGS, key="_id")


def fetch_atlassian():
    listings = get_json(ATLASSIAN_LISTINGS)
    if not isinstance(listings, list):
        raise FetchError("unexpected payload: Atlassian's listings are not a list")
    return listings


def fetch_google():
    """The newest 20 Toronto-area roles on Google's careers site: the data its results page carries (page 1 only)."""
    found = GOOGLE_DATA.search(paced_get(http_bytes, GOOGLE_RESULTS).decode("utf-8", "replace"))
    if not found:
        raise FetchError("unexpected payload: no job data on Google's results page")
    data = json.loads(found[1])
    if not (isinstance(data, list) and len(data) > 2 and _is_int(data[2])):
        raise FetchError("unexpected payload: Google's job data has no count")
    jobs = data[0] if data[0] is not None or data[2] else []  # no list at all only when it found nothing
    if not isinstance(jobs, list):
        raise FetchError("unexpected payload: Google's job data has no list")
    return jobs


def fetch_amd():
    """Every Canadian posting on AMD's careers site, 100 a request."""
    def page(start):
        data = get_json(AMD_SEARCH.format(page=start // AMD_PAGE + 1, limit=AMD_PAGE))
        return [j["data"] for j in data["jobs"]], data["totalCount"]
    return read_pages(page, "AMD", AMD_MAX_POSTINGS, key="req_id")


def read_sitemap(url):
    """Every link in a site's sitemap, once each.

    A big site's (Thermo Fisher's) is an index of several sitemaps: all are read, and one that can't be read fails the
    board, so its jobs never look closed.
    """
    kind, entries = sitemap_root(paced_get(http_bytes, url))
    if kind == "urlset":
        return entries
    if kind != "sitemapindex":
        raise ValueError("the sitemap has no <urlset>")
    host = urllib.parse.urlsplit(url).hostname
    parts = [on_site(entry.get("loc"), host) for entry in entries]
    if not parts or not all(parts):
        raise ValueError(f"the sitemap index lists no sitemaps, or some off {host}")
    return list({link.get("loc", ""): link for part in parts
                 for link in sitemap_entries(paced_get(http_bytes, part))}.values())


def fetch_shopify():
    """Every link in Shopify's careers sitemap (its job pages)."""
    return read_sitemap(SHOPIFY_SITEMAP)


SINGLE_FETCHERS = {"amazon": fetch_amazon, "ibm": fetch_ibm, "atlassian": fetch_atlassian, "google": fetch_google,
                   "amd": fetch_amd, "shopify": fetch_shopify}


def fetch_eightfold(company):
    """(api, positions) of an Eightfold board: the PCSX API, or the older v2 one for a tenant without PCSX (HTTP 403)."""
    host, domain = eightfold_parts(company["slug"])
    keep_cookies(host)
    try:
        return "pcsx", eightfold_listing(host, domain, "pcsx")
    except NoPcsx:
        return "v2", eightfold_listing(host, domain, "v2")


def fetch_board(company, cfg=None, now=None, plans=None, known=None):
    try:
        if company["ats"] == "workday":
            jobs = fetch_workday(company, cfg, now, plans, (known or {}).get(board_key(company)))
        elif company["ats"] == "eightfold":
            listing = fetch_eightfold(company)
            jobs = Board(parse_jobs("eightfold", company, listing), len(listing[1]))
        elif company["ats"] in SINGLE_FETCHERS:  # every posting, before the Canada filter: "0 jobs" only if none at all
            postings = SINGLE_FETCHERS[company["ats"]]()
            jobs = Board(parse_jobs(company["ats"], company, postings), len(postings))
        else:
            xml = company["ats"] in SITEMAP_HOSTS  # a sitemap: an RSS feed of every job, or every job page's link
            url = ENDPOINTS[company["ats"]].format(slug=careers_host(company["slug"]) if xml else company["slug"])
            payload = (read_sitemap(url) if company["ats"] == "jsonld" else paced_get(http_bytes, url) if xml
                       else get_json(url))
            jobs = parse_jobs(company["ats"], company, payload)
            jobs = Board(jobs, len(jobs))
    except (LookupError, TypeError, AttributeError, ValueError) as e:  # LookupError: KeyError, IndexError
        raise FetchError(f"unexpected payload ({type(e).__name__}: {e})") from None
    check_parsed(jobs)
    return jobs


def fetch_boards(companies, cfg=None, now=None, plans=None, polling=False, known=None, retry=False):
    """Fetch every board; the ATS hosts run in parallel, each one sequentially.

    Returns {board_key: Board | FetchError} so one broken board never aborts the run.  A Workday or Eightfold board
    that does not fit in its family's time budget (fetch_budget), or comes after the family stopped answering, is
    left out of the result: callers pass the oldest first, and the next run takes it first.  With `retry`, a board
    that timed out or got a 5xx is tried once more while its host still has time (never a family's board: its
    requests are retried already, and its refusals are counted across boards).
    """
    _refused.clear()  # a new run: every family gets a fresh chance
    by_ats = {}
    for company in companies:
        by_ats.setdefault(company["ats"], []).append(company)

    def worker(group):
        family = group[0]["ats"] if group[0]["ats"] in FAMILIES else None
        rules = family and family_rules(family)
        budget = (rules.run_budget if polling else rules.check_budget) if rules else FETCH_BUDGET
        results, started = {}, time.monotonic()
        for company in group:
            key, late = board_key(company), time.monotonic() - started > budget
            if family and (late or refusing(family)):
                continue  # left out: not fetched this run
            if late:
                results[key] = FetchError("skipped: host too slow this run", transient=True)
                continue
            try:
                results[key] = fetch_board(company, cfg, now, plans, known)
            except FetchError as e:
                results[key] = e
                if retry and e.transient and e.status != 429 and not family and time.monotonic() - started <= budget:
                    try:
                        results[key] = fetch_board(company, cfg, now, plans, known)
                    except FetchError as again:
                        results[key] = again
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

class Lookups:
    """One run's follow-up requests, cached and time-boxed: Greenhouse offices and descriptions, Workday and Eightfold job pages.

    Past the deadline (or once Workday stops answering) nothing more is fetched: a job whose location is still
    unknown stays undecided and is judged again next run; a job without its description is scored on its title.
    """

    def __init__(self, seconds=None):
        self.deadline = None if seconds is None else time.monotonic() + seconds
        self.offices = {}  # Greenhouse board slug -> {job id: [office names]}, or None when the lookup failed
        self.pages = {}    # lookup_url -> a Workday jobPostingInfo or an Eightfold description, or None when it failed
        self.reads = Counter()  # JSON-LD careers host -> its job pages read for a place

    def open(self):
        return self.deadline is None or time.monotonic() < self.deadline


def job_page(job, lookups, headers, read, fetch=None):
    """`read`(the JSON at job.lookup_url, or what `fetch` returns), cached for the run; None when it cannot be had now.

    A Workday or Eightfold job page: not asked for once its family stopped answering or the run's lookup time is up.
    """
    if job.lookup_url in lookups.pages:
        return lookups.pages[job.lookup_url]
    if refusing(job.ats) or not lookups.open():
        return None
    capped = job.ats == "jsonld" and job.partial_location and lookups.deadline is not None  # --audit, --dry-run: no cap
    if capped and lookups.reads[job.slug] >= JSONLD_PAGES:
        return None
    try:
        info = read(paced_get(fetch or http_json, job.lookup_url, None, headers, job.ats if job.ats in FAMILIES else None))
    except (FetchError, KeyError, TypeError, AttributeError):
        info = None  # unreachable, or a changed shape: undecided, never "no location"
    if capped and info is not None:  # a page that can't be read never uses up the place of one that can
        lookups.reads[job.slug] += 1
    lookups.pages[job.lookup_url] = info
    return info


def workday_page(job, lookups):
    """The job page behind a Workday posting (its jobPostingInfo); None when it cannot be had this run."""
    def read(data):
        info = data["jobPostingInfo"]
        return info if isinstance(info, dict) and info.get("title") else None
    return job_page(job, lookups, workday_api(job.slug)[1], read)


def eightfold_description(job, lookups):
    """An Eightfold posting's description, as text ("" when it cannot be had this run)."""
    host = eightfold_parts(job.slug)[0]
    api = next((api for api in EIGHTFOLD_APIS.values()  # the one whose job page lookup_url is
                if job.lookup_url.startswith(api.details.split("?")[0].format(host=host, id=job.id))), None)
    if api is None:
        return ""
    return job_page(job, lookups, eightfold_headers(host),
                    lambda data: html_to_text(eightfold_unwrap(api, data)[api.description])) or ""


def jsonld_posting(page):
    """The schema.org JobPosting a job page carries (in a <script type="application/ld+json">); None when it has none."""
    for block in JSONLD.findall(page.decode("utf-8", "replace")):
        try:
            data = json.loads(block, strict=False)  # descriptions may hold raw line breaks
        except ValueError:
            continue
        items = data.get("@graph", [data]) if isinstance(data, dict) else data if isinstance(data, list) else []
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting" and item.get("title"):
                return item
    return None


def address_text(address):
    """A schema.org PostalAddress -> "Toronto, Ontario, Canada" (iCIMS writes "UNAVAILABLE" for what it lacks)."""
    parts = [clean(str(address.get(key) or "")) for key in ("addressLocality", "addressRegion", "addressCountry")]
    return country_place(", ".join(part for part in parts if part not in ("", "UNAVAILABLE")))[0]


def apply_jsonld_posting(job, posting):
    """Fill a job from its page's JobPosting: the real title, every place, the posting day and the description."""
    remote = str(posting.get("jobLocationType") or "").upper() == "TELECOMMUTE"
    places = posting.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    addresses = [place.get("address") for place in places if isinstance(place, dict)]
    location = join_parts(*(location_element(address_text(a), "", remote) for a in addresses if isinstance(a, dict)))
    if location:
        job.location, job.partial_location = location, False
    job.title = html_to_text(str(posting["title"])) or job.title
    job.description = html_to_text(str(posting.get("description") or "")) or job.description
    job.posted_at = workday_day(posting.get("datePosted")) or job.posted_at
    job.day_only = True


def html_page(read):
    """A page reader for a careers site's HTML job page: `read`(its bytes), None when it cannot be had this run."""
    return lambda job, lookups: job_page(job, lookups, None, read, fetch=http_bytes)


class Microdata(HTMLParser):
    """A page's schema.org microdata: {itemprop: [values]}, each its content attribute or else the element's text.

    Open elements are kept as a stack of tag names, and an end tag closes back to its own start tag, as a browser
    does: an unclosed <p> or <li> inside a description must not carry the rest of the page into it.
    """
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.props, self.tags, self.open = {}, [], []  # open: [prop, its place in tags, text parts], one per element

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        prop = attrs.get("itemprop")
        if prop and attrs.get("content") is not None:
            self.props.setdefault(prop, []).append(attrs["content"])
        elif prop and tag not in self.VOID and "itemscope" not in attrs:
            self.open.append([prop, len(self.tags), []])
        if tag not in self.VOID:
            self.tags.append(tag)

    def handle_endtag(self, tag):
        if tag not in self.tags:
            return  # a stray end tag (or a void one)
        del self.tags[len(self.tags) - 1 - self.tags[::-1].index(tag):]
        while self.open and self.open[-1][1] >= len(self.tags):
            self.end_prop()

    def end_prop(self):
        prop, _, parts = self.open.pop()
        self.props.setdefault(prop, []).append(clean(" ".join(parts)))

    def close(self):
        super().close()
        while self.open:  # an element left unclosed ends with the page
            self.end_prop()

    def handle_data(self, data):
        for _, _, parts in self.open:
            parts.append(data)


def shopify_posting(page):
    """A Shopify job page's microdata as a JobPosting (see apply_jsonld_posting); None when it has no title."""
    reader = Microdata()
    reader.feed(page.decode("utf-8", "replace"))
    reader.close()
    props = reader.props
    if not props.get("title"):
        return None
    return {"title": props["title"][0], "datePosted": (props.get("datePosted") or [None])[0],
            "description": " ".join(props.get("description", [])),
            "jobLocation": [{"address": {"addressLocality": address}} for address in props.get("address", [])]}


def apply_microdata_posting(job, posting):
    """apply_jsonld_posting for a microdata posting, whose description is already text (JSON-LD's is markup)."""
    apply_jsonld_posting(job, {**posting, "description": ""})
    job.description = posting["description"] or job.description


PAGE_READERS = {"workday": (workday_page, apply_workday_page), "jsonld": (html_page(jsonld_posting), apply_jsonld_posting),
                "shopify": (html_page(shopify_posting), apply_microdata_posting)}


def fill_from_page(cfg, job, lookups):
    """Complete a job from its own page (places, description, day; see PAGE_READERS); False when there is none yet."""
    read, apply = PAGE_READERS[job.ats]
    info = read(job, lookups)
    if info is None:
        return False
    apply(job, info)
    job.where = judge_location(cfg, job.location) or job.where
    return True


def complete_location(cfg, job, lookups):
    """Judge a title-passing job's location, fetching what the listing left out; False when that has to wait.

    Greenhouse lists some jobs as just "Hybrid": the board's /offices names the place.  Workday lists "2 Locations":
    the job page has them all, and is fetched only when the first location does not already match.
    """
    if job.ats == "greenhouse" and not names_a_place(job.location):
        if job.slug not in lookups.offices:
            if not lookups.open():
                return False
            lookups.offices[job.slug] = greenhouse_offices(job.slug)
        if lookups.offices[job.slug] is None:
            return False
        job.location = join_parts(job.location, *lookups.offices[job.slug].get(job.id, []))
    job.where = judge_location(cfg, job.location)
    if job.where or not job.partial_location:
        return True
    return fill_from_page(cfg, job, lookups)


def select_matches(cfg, jobs, lookups=None):
    """(matched, undecided): jobs passing the title and location rules, and jobs that could not be judged yet.

    Undecided jobs must not be recorded as seen, so the next run judges them again.  Jobs are taken newest first,
    so a run's lookup budget goes to recent roles.
    """
    lookups = lookups or Lookups()
    matched, undecided = [], []
    for job in newest_first(jobs):
        if not title_ok(cfg, job.title):
            continue
        if not complete_location(cfg, job, lookups):
            undecided.append(job)
        elif job.where:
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
    """Posted within `days`.  A posting with no date (a board that publishes none) can't be called old: it counts."""
    return job.posted_at is None or now - job.posted_at <= timedelta(days=days)


def rank_key(job):
    return (TIER_RANK.get(job.tier, 1), -job.score, -timestamp(job))


def score_jobs(cfg, jobs, lookups=None):
    """Score each job.  Greenhouse, Workday, Eightfold and JSON-LD listings have no descriptions: fetch them, within the run's budget."""
    lookups = lookups or Lookups()
    for job in jobs:
        if not job.description and job.ats == "greenhouse" and lookups.open():
            job.description = greenhouse_description(job.slug, job.id)
        elif not job.description and job.ats in PAGE_READERS:
            fill_from_page(cfg, job, lookups)
        elif not job.description and job.ats == "eightfold":
            job.description = eightfold_description(job, lookups)
        job.title_only = not job.description  # its lookup failed, or (IBM) there is none
        score_job(cfg, job)


def newest_first(jobs):
    return sorted(jobs, key=lambda job: -timestamp(job))


def rank_recent(cfg, jobs, now, days, lookups=None):
    """Jobs posted within `days`, scored, best first."""
    recent = newest_first(job for job in jobs if is_recent(job, now, days))  # newest first: the budget goes to them
    score_jobs(cfg, recent, lookups)  # a job page may date an undated job (JSON-LD sites): older ones drop out
    return sorted((job for job in recent if is_recent(job, now, days)), key=rank_key)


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


# a 400 that no resend can fix: the chat is gone, or the bot may not write there
PERMANENT_400 = r"chat not found|chat_id is empty|have no rights|not enough rights|group chat was upgraded"


class Notifier:
    """Sends Telegram messages; with no token it prints them instead (dry-run, local checks).

    Two kinds of message.  `alert` is a job alert: it goes to the job chat and may ring the phone.  `send` is
    everything else (health, check-in, 👀, config check): always silent, and, when a status chat is set, sent there so
    that muting that chat keeps them off the notification screen too.  A status chat that does not work costs
    nothing: its messages fall back to the job chat for the rest of the run.
    """

    def __init__(self, token=None, chat_id=None, status_chat_id=None):
        self.token, self.chat_id, self.status_chat_id = token, chat_id, status_chat_id
        self.live = bool(token and chat_id)

    def send(self, text, buttons=None):
        """A status message: silent.  Returns SENT or RETRY.  Raises TelegramFatal when the bot token or chat is wrong."""
        if not self.live:
            return self._print("", text, buttons)
        if self.status_chat_id:
            try:
                return self._deliver(self.status_chat_id, text, buttons)
            except TelegramFatal as e:
                if e.status not in (400, 403):  # the token is wrong, not just this chat: nothing can be sent
                    raise
                print(f"status chat unusable ({e.status}); status messages go to the job chat from now on")
                self.status_chat_id = None
                self._deliver(self.chat_id, "⚠️ TELEGRAM_STATUS_CHAT_ID doesn't work (is the bot in that chat?): "
                              "status messages come here until it is fixed.")
        return self._deliver(self.chat_id, text, buttons)

    def alert(self, text, buttons=None, silent=False):
        """A job alert, to the job chat; rings unless `silent`.  Same return value and errors as `send`."""
        if not self.live:
            return self._print(" alert" + ("" if silent else " (sound)"), text, buttons)
        return self._deliver(self.chat_id, text, buttons, silent)

    @staticmethod
    def _print(label, text, buttons):
        print(f"[telegram{label}] {html_to_plain(text)}")
        for line in button_lines(buttons):
            print("    " + line)
        return SENT

    def _deliver(self, chat_id, text, buttons=None, silent=True):
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True}, "disable_notification": silent}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        status, body = self._post(payload)
        if status == 429:
            time.sleep(min(int((body.get("parameters") or {}).get("retry_after", 1)), 60))
            status, body = self._post(payload)
        if status == 400:  # Telegram rejected the markup: say it in plain text rather than lose the alert
            print(f"telegram 400 ({body.get('description')}); resending as plain text")
            fallback = {k: v for k, v in payload.items() if k not in ("parse_mode", "reply_markup")}
            fallback["text"] = "\n".join([html_to_plain(text), *button_lines(buttons)]).strip()[:TELEGRAM_LIMIT]
            status, body = self._post(fallback)
            if status == 400:
                return SENT  # nothing more to try; do not loop on this one forever
        return SENT if status == 200 else RETRY

    def _post(self, payload):
        status, body = telegram_post(self.token, payload)
        description = str(body.get("description", ""))
        if status in (401, 403, 404) or (status == 400 and re.search(PERMANENT_400, description, re.I)):
            raise TelegramFatal(f"Telegram rejected the bot token or chat ({status}: {description or 'no details'})", status)
        return status, body


# --------------------------------------------------------------------------- message formatting

UNIT_WORDS = {"m": "min", "h": "h", "d": "d"}
TIER_MARK = {HOT: "🔥", ALERT: "✅", DIGEST: "📥"}


def _age(posted_at, now, day_only=False):
    """(amount, unit) with unit m/h/d, or None when the posting has no date.  `day_only`: whole calendar days."""
    if posted_at is None:
        return None
    if day_only:  # a posting dated to the day ("Posted Yesterday") has no time worth showing
        return max(0, (now.astimezone(TZ).date() - posted_at.astimezone(TZ).date()).days), "d"
    seconds = max(0, (now - posted_at).total_seconds())
    if seconds < 3600:
        return int(seconds // 60), "m"
    if seconds < 48 * 3600:
        return int(seconds // 3600), "h"
    return int(seconds // 86400), "d"


def format_age(posted_at, now, day_only=False):
    age = _age(posted_at, now, day_only)
    if age is None:
        return ""
    amount, unit = age
    if day_only and amount < 2:
        return ("today", "yesterday")[amount]
    return "just now" if unit == "m" and amount < 2 else f"{amount} {UNIT_WORDS[unit]} ago"


def short_age(posted_at, now, day_only=False):
    age = _age(posted_at, now, day_only)
    if age is None:
        return "?"
    return "today" if day_only and age[0] == 0 else f"{age[0]}{age[1]}"


def is_http_url(url):
    return urllib.parse.urlsplit(url or "").scheme in ("http", "https")


def button_lines(buttons):
    """One text line per button, `[label] link` or `[label] text to copy`: for the console and the plain-text resend."""
    return [f"[{b['text']}] {b['url'] if 'url' in b else b['copy_text']['text']}" for row in buttons or [] for b in row]


def linkedin_search(link, company):
    """`link` (a LinkedIn people search or school page) searching for `company`, every other filter kept.

    The company becomes the search words, or replaces a `{company}` in them: "{company}" AND recruiter."""
    parts = urllib.parse.urlsplit(link)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    words = next((value for key, value in query if key == "keywords" and "{company}" in value), "{company}")
    query = [("keywords", words.replace("{company}", company.replace('"', ""))),
             *((key, value) for key, value in query if key != "keywords")]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query, quote_via=urllib.parse.quote)))


def short_title(title, room):
    """`title` in at most `room` characters: whole if it fits, else cut at its first ", ", " - ", " (" or " |", else
    at a word and ended with …"""
    if len(title) > room:
        title = TITLE_CUT.split(title, maxsplit=1)[0]
    return textwrap.shorten(title, max(room, 1), placeholder="…", break_on_hyphens=False)


def fill_message(template, job):
    """A referral message with the job's {title} and {company} filled in: a long title is shortened to make it fit."""
    room = (COPY_LIMIT - utf16_len(fill(template, company=job.company))) // max(template.count("{title}"), 1)
    title = short_title(ASTRAL.sub("", job.title), room)  # no emoji in the title: it is the part that grows to fill the room
    return fill(template, title=title, company=job.company).strip()


def link_button(label, url):
    """A button that opens `url`; None when it is not an http(s) link."""
    return {"text": label, "url": url} if is_http_url(url) else None


def copy_button(label, text):
    """A Telegram copy-to-clipboard button; None when the text is empty or over the 256 characters it can hold."""
    return {"text": label, "copy_text": {"text": text}} if 1 <= utf16_len(text) <= COPY_LIMIT else None


def button_rows(buttons, size=2):
    """The buttons in rows of `size`, the None ones left out."""
    buttons = [button for button in buttons if button]
    return [buttons[i:i + size] for i in range(0, len(buttons), size)]


def alert_buttons(cfg, job):
    """The inline keyboard: the job (Apply, Details, copy its link), the people (Referrals, your saved searches), the messages."""
    link = next((url for url in (job.details_url, job.apply_url) if is_http_url(url)), "")
    jobs = [link_button("Apply ↗", job.apply_url),
            link_button("Details", "" if job.details_url == job.apply_url else job.details_url),
            copy_button("🔗 Job link", link)]
    people = [{"text": label, "url": linkedin_search(url, job.company)}
              for label, url in [("Referrals", LINKEDIN_PEOPLE), *cfg.linkedin_searches]]
    messages = [copy_button(label, fill_message(text, job)) for label, text in cfg.referral_messages]
    return [*button_rows(jobs, 3), *button_rows(people), *button_rows(messages)]


def penalty_note(job):
    return ", ".join(f"{weight:+d} {phrase}" for phrase, weight in job.penalties)


def format_alert(cfg, job, now, prefix=""):
    """(text, inline keyboard) for one job."""
    meta = [f"📍 {esc(job.where.label if job.where else 'location unknown')}"]
    age = format_age(job.posted_at, now, job.day_only)
    if age:
        meta.append(f"🕒 posted {age}")
    notes = [*(["title only"] if job.title_only else []), *([penalty_note(job)] if job.penalties else [])]
    fit = f"fit {job.score}" + (f" ({esc(', '.join(notes))})" if notes else "")
    skills = " · ".join(esc(s) for s in job.skills[:5])
    text = "\n".join([
        f"{prefix}{'🔥' if job.tier == HOT else '✅'} <b>{esc(job.company)}</b> · {esc(job.title[:150])}",
        " · ".join(meta),
        f"🧩 {skills} — {fit}" if skills else f"🧩 {fit}",
    ])
    return text, alert_buttons(cfg, job)


def snapshot(job):
    """What a digest line needs; also what state.json keeps for roles waiting for the check-in."""
    item = {"title": job.title, "company": job.company, "url": job.apply_url,
            "where": job.where.label if job.where else "", "score": job.score, "tier": job.tier,
            "posted": job.posted_at.isoformat() if job.posted_at else None}
    return {**item, "day_only": True} if job.day_only else item


def digest_lines(items, now):
    """One linked line per snapshot."""
    lines = []
    for item in items:
        where = f" · {esc(item['where'])}" if item.get("where") else ""
        hot = " 🔥" if item.get("tier") == HOT else ""
        posted = parse_dt(item.get("posted"))
        age = f" · {short_age(posted, now, item.get('day_only', False))}" if posted else ""  # a board without dates: none
        lines.append(f'• <a href="{esc(item["url"], quote=True)}">{esc(item["title"][:100])}</a> · '
                     f'{esc(item["company"])}{where}{age}{hot}')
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


def alert_silent(cfg, job):
    """A job alert rings for 🔥; with quiet_below_hot, the rest arrive silently.  No other message ever rings."""
    return cfg.quiet_below_hot and job.tier != HOT


def send_chunks(notifier, messages, job_silent=None):
    """Send messages one second apart; False as soon as one is not delivered.

    Status messages by default (silent, to the status chat); with `job_silent` set they are job messages instead.
    """
    for index, message in enumerate(messages):
        if index:
            time.sleep(SEND_GAP)
        sent = notifier.send(message) if job_silent is None else notifier.alert(message, silent=job_silent)
        if sent != SENT:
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
    return {"version": STATE_VERSION, "heartbeat": None, "since_heartbeat": {"alerts": 0, "hot": 0}, "boards": {},
            "workday_limited": 0}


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
    state.setdefault("workday_limited", 0)  # runs in a row in which Workday answered HTTP 429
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
    """When a waiting entry was posted, else when it was queued (an undated posting)."""
    posted = parse_dt(entry.get("posted")) or parse_dt(entry.get("queued"))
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

def refresh_every(ats):
    """How long before a board of this kind is fetched again; None: every run.  (Read at call time: tests patch them.)"""
    return {"workday": WORKDAY_EVERY, "successfactors": SUCCESSFACTORS_EVERY, "eightfold": EIGHTFOLD_EVERY,
            "atlassian": ATLASSIAN_EVERY, "google": GOOGLE_EVERY, "amd": FEED_EVERY, "recruitee": FEED_EVERY}.get(ats)


def board_due(company, board, now):
    """A slow board is fetched again after refresh_every(its ats) from its last attempt; one never fetched is due now."""
    fetched = parse_dt((board or {}).get("fetched"))
    return fetched is None or now - fetched >= refresh_every(company["ats"])


def boards_to_fetch(cfg, state, now):
    """Every board of a kind fetched each run, plus the slow ones (Workday, SuccessFactors, Eightfold) that are due, oldest first."""
    boards = state["boards"]
    due = sorted((c for c in cfg.companies if refresh_every(c["ats"]) is not None and board_due(c, boards.get(board_key(c)), now)),
                 key=lambda c: (boards.get(board_key(c)) or {}).get("fetched") or "")
    if state["workday_limited"]:  # Workday has been refusing requests: try a single board until it answers again
        workday = [c for c in due if c["ats"] == "workday"]
        due = [c for c in due if c["ats"] != "workday"] + workday[:1]
    return [c for c in cfg.companies if refresh_every(c["ats"]) is None] + due


def failed_text(name, key, error):
    hint = " — board moved? check the ATS and slug" if error.status == 404 else ""
    return f"⚠️ <b>{esc(name)}</b> ({esc(key)}) failed {FAIL_ALERT_AT} runs in a row: {esc(error)}{hint}"


def recovered_text(name, key):
    return f"✅ <b>{esc(name)}</b> ({esc(key)}) is reachable again"


def empty_text(name, key):
    return f"⚠️ Health Check: <b>{esc(name)}</b> ({esc(key)}) returned 0 jobs"


def track_workday_limit(state, notifier, refused, answered):
    """Count runs in a row in which Workday refused (429) and answered nothing; say so after a few, and on recovery.

    A run where some boards were refused but others answered is normal from GitHub's runners, not a block.
    """
    if refused and not answered:
        state["workday_limited"] += 1
        if state["workday_limited"] == FAIL_ALERT_AT:
            notifier.send(f"⚠️ Workday has refused requests (HTTP 429) {FAIL_ALERT_AT} runs in a row. "
                          "Its boards are paused, apart from one try per run.")
    elif answered and state["workday_limited"]:
        if state["workday_limited"] >= FAIL_ALERT_AT:
            notifier.send("✅ Workday answers again: its boards are back to every 30 minutes.")
        state["workday_limited"] = 0


def poll_once(cfg, state, notifier, now):
    today = local_date(now)
    prune_before = local_date(now - timedelta(days=PRUNE_DAYS))
    boards = state["boards"]
    wanted = {board_key(c) for c in cfg.companies}
    for key in [k for k in boards if k not in wanted]:
        del boards[key]  # removed from targets.json; re-adding it later re-seeds it

    places = f"{cfg.places.pattern}|{cfg.places_in_ontario.pattern}"  # the Workday filters depend on them too
    plans, known = {}, {key: b["workday_plan"]["applied"] for key, b in boards.items()
                        if (b.get("workday_plan") or {}).get("for") == [today, places]}  # re-read daily, or on an edit
    results = fetch_boards(boards_to_fetch(cfg, state, now), cfg, now, plans, polling=True, known=known)
    seeded, new_jobs = [], []  # [(company, board, jobs)] boards seen for the first time; [(job, board)] the rest
    health = []  # this run's board warnings, sent together: an outage must not mean one message per board
    refused = answered = False  # Workday this run: an HTTP 429 / a board that answered
    for company in cfg.companies:
        key, name = board_key(company), company["name"]
        board = boards.setdefault(key, new_board())
        if key not in results:
            continue  # a slow board that is not due (or did not fit in this run): nothing about it changes
        outcome = results[key]
        if (company["ats"] in WHOLE_LISTS and not isinstance(outcome, FetchError)
                and board.get("count", 0) >= 20 and len(outcome) * 2 < board["count"]
                and board["fails"] < FAIL_ALERT_AT):  # ...unless it stays that small: then it is the new size
            # the whole job list shrank by half in one fetch: an incomplete feed, not 50% of the jobs closing at once
            outcome = FetchError(f"unexpected payload: {len(outcome)} jobs, {board['count']} the time before")
        if key in plans:
            board["workday_plan"] = {"applied": plans[key].applied, "for": [today, places]}
        if refresh_every(company["ats"]) is not None:
            board["fetched"] = now.isoformat(timespec="minutes")
        if company["ats"] == "workday":
            if isinstance(outcome, FetchError) and outcome.status == 429:
                refused = True
                board["refused"] = board.get("refused", 0) + 1  # shown in the check-in if it keeps happening
                print(f"{key}: {outcome} ({board['refused']} in a row)")
                continue  # not counted as this board failing: track_workday_limit reports Workday-wide refusals
            board.pop("refused", None)
            answered = answered or not isinstance(outcome, FetchError)
        if isinstance(outcome, FetchError):
            board["fails"] += 1
            board["last_error"] = str(outcome)
            print(f"{key}: {outcome} (failure {board['fails']})")
            if board["fails"] == FAIL_ALERT_AT:
                health.append(failed_text(name, key, outcome))
            continue
        if board["fails"] >= FAIL_ALERT_AT:
            health.append(recovered_text(name, key))
        board["fails"], board["last_error"] = 0, None
        board["count"] = len(outcome)
        if board["seeded"] is None:  # first sight of this board: alert on nothing; the digest remembers it
            seeded.append((company, board, outcome))
            continue
        if outcome.listed == 0:
            if board["jobs"] and not board["empty_warned"]:
                board["empty_warned"] = True
                health.append(empty_text(name, key))
            continue
        board["empty_warned"] = False
        ids = {job.id for job in outcome}
        new_jobs.extend((job, board) for job in outcome if job.id not in board["jobs"])
        board["jobs"] = {i: d for i, d in board["jobs"].items() if i in ids or d >= prune_before}
        if company["ats"] not in NEWEST_ONLY:  # closed roles leave the digest
            board["pending"] = {i: e for i, e in board["pending"].items() if i in ids}

    if health:
        send_chunks(notifier, chunk_message(health[0], health[1:]))
    track_workday_limit(state, notifier, refused, answered)
    lookups = Lookups(LOOKUP_DEADLINE)
    matched, undecided = map(set, select_matches(cfg, [job for job, _ in new_jobs], lookups))
    for job, board in new_jobs:
        if job not in matched and job not in undecided:
            board["jobs"][job.id] = today  # not a match: never alert on it
    if undecided:
        print(f"{len(undecided)} postings left for the next run: their location could not be looked up this run")
    queue = [(job, board) for job, board in new_jobs if job in matched]
    score_jobs(cfg, [job for job, _ in queue], lookups)
    groups = group_postings(queue)

    queued = queue_pending(today, [g for g in groups if g[0][0].tier == DIGEST])  # first: kept even if Telegram fails
    cap_pending(boards)
    sent, hot = deliver_alerts(cfg, notifier, now, today, [g for g in groups if g[0][0].tier != DIGEST])
    counts = state["since_heartbeat"]
    counts["alerts"] += sent
    counts["hot"] += hot
    if seeded:
        send_seed_digest(cfg, notifier, now, today, seeded, lookups)
    send_heartbeat(cfg, state, notifier, now)
    failing = sum(1 for b in boards.values() if b["fails"])
    workday = sum(1 for c in cfg.companies if c["ats"] == "workday" and board_key(c) in results)
    print(f"boards: {len(cfg.companies) - failing} ok, {failing} failing · {plural(workday, 'Workday board')} fetched "
          f"· new postings {len(new_jobs)} · matches {len(queue)} · alerts sent {sent} · waiting for the check-in {queued}")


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
        if notifier.alert(text, buttons, silent=alert_silent(cfg, job)) != SENT:
            print("telegram unavailable; unsent alerts are retried next run")
            return sent, hot
        remember(members, today)
        sent += 1
        hot += job.tier == HOT

    overflow = groups[cfg.max_per_run:]
    if overflow:
        header = f"➕ {plural(len(overflow), 'more match', 'more matches')} beyond the limit of {cfg.max_per_run} per run:"
        lines = job_lines(newest_first(members[0][0] for members in overflow), now)
        if send_chunks(notifier, chunk_message(header, lines), job_silent=cfg.quiet_below_hot):
            for members in overflow:
                remember(members, today)
    return sent, hot


def send_seed_digest(cfg, notifier, now, today, seeded, lookups=None):
    """Announce boards seen for the first time; remember their postings only once Telegram has the message.

    A recent posting whose location could not be looked up yet is left unrecorded, so a later run judges it (and
    may alert on it); an older one is recorded like the rest: it is not news.
    """
    jobs = [job for _, _, board_jobs in seeded for job in board_jobs]
    recent = [job for job in jobs if is_recent(job, now, cfg.digest_days)]
    matches, undecided = select_matches(cfg, recent, lookups)  # follow-up requests only where they matter
    matches += select_matches(cfg, [job for job in jobs if not is_recent(job, now, cfg.digest_days)], Lookups(0))[0]
    undecided = set(undecided)  # older ones are recorded like the rest: they are not news
    recent = rank_recent(cfg, matches, now, cfg.digest_days, lookups)  # scored, so each has its tier
    tiers = Counter(job.tier for job in recent)
    listed = newest_first(job for job in recent if job.tier != DIGEST)
    names = [company["name"] for company, _, _ in seeded]
    undated = [company["name"] for company, _, board_jobs in seeded  # (a JSON-LD site dates a job on its page)
               if board_jobs and company["ats"] != "jsonld" and not any(j.posted_at for j in board_jobs)]
    shown = ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    header = f"👀 Now watching <b>{esc(shown)}</b> — {plural(len(matches), 'matching role')} open."
    lines = []
    if recent:
        header += f" Posted in the last {cfg.digest_days} days: 🔥 {tiers[HOT]} · ✅ {tiers[ALERT]}"
        if tiers[DIGEST]:
            header += f" · 📥 {tiers[DIGEST]} weaker (not listed)"
        lines = job_lines(listed, now, DIGEST_MAX, f": run python3 poller.py --dry-run --days {cfg.digest_days}")
    elif len(undated) < len(names):  # a board with no dates says nothing about "the last N days"
        header += f" None posted in the last {cfg.digest_days} days."
    if undated:
        lines.append(f"ℹ️ {esc(', '.join(undated))}: no posting dates are published, so all its open matches are listed, "
                     "newest unknown.")
    lines += [f"⚠️ <b>{esc(c['name'])}</b> ({esc(board_key(c))}): 0 jobs — wrong slug or ATS?"
              for c, _, jobs in seeded if jobs.listed == 0]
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
        elif board.get("refused", 0) >= FAIL_ALERT_AT and not state["workday_limited"]:
            problems.append(f"{company['name']}: Workday refused its last {board['refused']} requests (HTTP 429)")
    total, counts = len(cfg.companies), state["since_heartbeat"]
    summary = f"{total - len(problems)}/{total}" if problems else str(total)
    header = f"📡 {summary} boards OK · {plural(counts['alerts'], 'alert')} since last check-in ({counts['hot']} 🔥)"
    lines = [f"⚠️ {esc(p)}" for p in problems]  # a bad day can fail every board: these lines are split like the rest
    if state["workday_limited"]:
        lines.append(f"⚠️ Workday has refused requests (HTTP 429) for {plural(state['workday_limited'], 'run')} in a row")
    waiting = pending_entries(cfg, state)
    if waiting:
        lines.append(f"📥 {plural(len(waiting), 'weaker match', 'weaker matches')} since the last check-in, newest first:")
    if send_chunks(notifier, chunk_message(header, [*lines, *digest_lines(waiting, now)])):
        state["heartbeat"], state["since_heartbeat"] = local_date(now), {"alerts": 0, "hot": 0}
        for company in cfg.companies:
            state["boards"][board_key(company)]["pending"] = {}


def run_poll(config_path, state_path, notifier, now=None):
    now = now or datetime.now(timezone.utc)
    cfg = load_config(config_path, private=notifier.live)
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


def compare_report(cfg, previous_path, jobs, lookups, now):
    """Lines saying how the matches differ from the previous targets.json (the file before this push)."""
    try:
        raw, _ = _parse_json_noting_duplicates(Path(previous_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["ℹ️ No comparison: the previous targets.json could not be read."]
    if isinstance(raw, dict) and isinstance(raw.get("filters"), dict) and "exclude" in raw["filters"]:
        # the pre-2026-12 one-list layout: list what the new rules match now (a one-time backfill; safe to delete later)
        matches, _ = select_matches(cfg, jobs, lookups)
        recent = newest_first(job for job in matches if is_recent(job, now, cfg.digest_days))
        score_jobs(cfg, recent[:DIGEST_MAX], lookups)  # only the listed ones: for their 🔥, not every description
        header = (f"🆕 New matching rules. {plural(len(recent), 'role')} posted in the last {cfg.digest_days} days "
                  "match now (some may have alerted before), newest first:")
        return [header, *job_lines(recent, now, DIGEST_MAX)]
    if validate_config(raw):
        return ["ℹ️ No comparison: the previous targets.json was not valid."]
    board_lines = board_changes(raw["companies"], cfg.companies)
    before, _ = select_matches(build_config(raw), jobs, lookups)
    before_where = {job: job.where for job in before}
    after, _ = select_matches(cfg, jobs, lookups)  # second, so each job keeps the new config's location verdict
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


def workday_notes(cfg, plans):
    """--check lines for Workday boards whose filters could not narrow the fetch (it still works, just slower)."""
    notes = []
    for company in cfg.companies:
        plan = plans.get(board_key(company))
        if plan and not plan.where:
            notes.append(f"ℹ️ {esc(company['name'])}: no Canadian location filter on its Workday board; "
                         "all postings are fetched (it may have no Canadian roles today)")
        elif plan and not plan.family_param:
            notes.append(f"ℹ️ {esc(company['name'])}: no job families to skip on its Workday board; "
                         "every family is fetched")
    return notes


def run_check(config_path, notifier, now=None, previous=None, corpus_dir=None):
    """Validate targets.json against the live boards and report on Telegram; 1 on problems or a failed send."""
    now = now or datetime.now(timezone.utc)
    try:
        cfg = load_config(config_path, private=notifier.live)
    except ConfigError as e:
        notifier.send("⚠️ targets.json validation failed:\n" + bullets(e.problems))
        return 1
    plans = {}
    # newest boards first: if Workday's time budget runs out, the unchecked ones are old boards an earlier check validated
    results = fetch_boards(cfg.companies[::-1], cfg, now, plans, retry=True)
    # a board that did not answer (timeout, 5xx, 429) or was left out for time says nothing about targets.json
    silent = lambda r: r is None or (isinstance(r, FetchError) and r.transient)
    outcomes = [(company, results.get(board_key(company))) for company in cfg.companies]
    unchecked = [c["name"] for c, r in outcomes if silent(r)]
    errors = [f"{c['name']} ({board_key(c)}): {r}" for c, r in outcomes if isinstance(r, FetchError) and not silent(r)]
    if len(unchecked) * 2 > len(cfg.companies):  # most boards did not answer: nothing was really validated
        errors.append(f"{len(unchecked)} of {len(cfg.companies)} boards did not answer (timeout, HTTP 429 or out of time); "
                      "run the check again")
    if errors:
        print("validation failed:\n  " + "\n  ".join(errors))  # also in the Actions log, not only on Telegram
        notifier.send("⚠️ targets.json validation failed:\n" + bullets(errors))
        return 1
    outcomes = [(c, r) for c, r in outcomes if r is not None and not isinstance(r, FetchError)]
    jobs = [job for _, r in outcomes for job in r]
    lookups = Lookups(0)  # no follow-up requests: the counts and the comparison need no more than the listings
    comparison = compare_report(cfg, previous, jobs, lookups, now) if previous else []
    matches, undecided = select_matches(cfg, jobs, lookups)
    notes = [f"⚠️ 0 jobs: <b>{esc(c['name'])}</b> ({esc(board_key(c))}); wrong slug or ATS?"
             for c, r in outcomes if r.listed == 0]
    if unchecked:
        print(f"boards not checked this time: {', '.join(unchecked)}")
        notes.append(f"ℹ️ Not checked this time ({plural(len(unchecked), 'board')}: no answer, refused with HTTP 429, "
                     f"or out of time): {esc(', '.join(unchecked))}. Not a config problem: the poller keeps trying them.")
    notes += workday_notes(cfg, plans)
    notes += [f"⚠️ {esc(w)}" for w in cfg.warnings]
    problems = corpus_problems(cfg, corpus_dir) if corpus_dir else []
    if problems:
        notes.append(f"⚠️ {plural(len(problems), 'known case')} in the corpus now decided differently "
                     "(fix targets.json, or update the corpus if this is intended):")
        notes += bullets(problems).split("\n")
    header = (f"✅ targets.json OK — {plural(len(cfg.companies), 'board')} · {plural(len(jobs), 'posting')} · "
              f"{plural(len(matches), 'current match', 'current matches')}"
              + (f" (+{len(undecided)} whose location needs a lookup)" if undecided else ""))
    delivered = send_chunks(notifier, chunk_message(header, notes))
    if comparison:
        delivered &= send_chunks(notifier, chunk_message(comparison[0], comparison[1:]))
    unpenalized = [job for job in newest_first(matches) if judge_title(cfg, job.title).adjust >= 0]
    for job in unpenalized[:3]:  # a real 🔥/✅ alert, to test the whole Telegram -> Safari -> autofill path
        score_jobs(cfg, [job], Lookups())  # its own lookups: the sample is scored on its description, whatever is left
        if job.tier != DIGEST:
            text, buttons = format_alert(cfg, job, now, prefix="🧪 <i>Sample from the config check: test Apply, but don't submit.</i>\n")
            delivered &= notifier.send(text, buttons) == SENT
            break
    return 0 if delivered else 1


# --------------------------------------------------------------------------- --dry-run and --audit

def run_dry(config_path, days, now=None):
    now = now or datetime.now(timezone.utc)
    cfg = load_config(config_path)
    started = time.monotonic()
    results = fetch_boards(cfg.companies, cfg, now)
    print(f"fetched {len(results)} boards in {time.monotonic() - started:.0f}s")
    failed = 0
    for key, outcome in results.items():
        failed += isinstance(outcome, FetchError)
        if isinstance(outcome, FetchError):
            print(f"  {key:45} ERROR {outcome}")
        else:
            listed = f" (of {outcome.listed} listed)" if outcome.listed not in (None, len(outcome)) else ""
            print(f"  {key:45} {plural(len(outcome), 'job')}{listed}")
    jobs = [job for outcome in results.values() if not isinstance(outcome, FetchError) for job in outcome]
    lookups = Lookups()
    matches = select_matches(cfg, [job for job in jobs if is_recent(job, now, days)], lookups)[0]
    matches += select_matches(cfg, [job for job in jobs if not is_recent(job, now, days)], Lookups(0))[0]
    recent = rank_recent(cfg, matches, now, days, lookups)
    print(f"\n{len(jobs)} postings · {len(matches)} matches · {len(recent)} posted in the last {days} days\n")
    for job in recent:
        age = short_age(job.posted_at, now, job.day_only)
        print(f"{TIER_MARK[job.tier]} [{job.score:3}] {job.company:14} {job.title[:60]:60} {age:>4}  "
              f"{job.where.label}\n       {', '.join(job.skills[:6])}  {penalty_note(job)}  {job.apply_url}")
    return 1 if failed else 0


AUDIT_PAGES = 5  # pages of a Workday board's left-out job families that --audit reads


def workday_audit(cfg, company, plan):
    """--audit lines for one Workday board: its filters, and engineering titles in the job families it skips."""
    families = ", ".join(v.descriptor for v in plan.families) if plan.families else "every job family"
    lines = [f"   {company['name']} [{board_key(company)}]: {plan.where or 'worldwide'}; {families}"]
    if plan.places:
        lines.append("     location values: " + ", ".join(
            f"{'✓' if judge_location(cfg, v.descriptor) else '✗'} {v.descriptor} ({v.count})" for v in plan.places))
    left = [v for v in plan.left_out if plan.scoped.get(v.id)]  # page 1's counts: within the location filter
    if not plan.left_out:
        return lines
    lines.append("     families skipped, with postings: "
                 + (", ".join(f"{v.descriptor} ({plan.scoped[v.id]})" for v in left) or "none"))
    if not left:
        return lines
    base, headers = workday_api(company["slug"])
    query = {param: ids for param, ids in plan.applied.items() if param != plan.family_param}
    try:
        postings, total, _ = workday_listing(base + "/jobs", headers, {**query, plan.family_param: [v.id for v in left]},
                                             max_pages=AUDIT_PAGES)
    except (FetchError, KeyError, TypeError) as e:
        return [*lines, f"     could not check the skipped families: {e}"]
    passing = [clean(p.get("title")) for p in postings if title_ok(cfg, clean(p.get("title")))]
    lines.append(f"     titles there that pass the title gate (checked {len(postings)} of {total}): "
                 + ("; ".join(passing[:15]) or "none"))
    return lines


def run_audit(config_path, days=30, now=None):
    """Print every stage of the filtering, with what each rule rejects, so over-filtering is easy to spot."""
    now = now or datetime.now(timezone.utc)
    cfg = load_config(config_path)
    plans = {}
    results = fetch_boards(cfg.companies, cfg, now, plans)
    failed = {key: outcome for key, outcome in results.items() if isinstance(outcome, FetchError)}
    jobs = [job for outcome in results.values() if not isinstance(outcome, FetchError) for job in outcome]
    print(f"AUDIT of {config_path}: {plural(len(jobs), 'posting')} on {plural(len(results), 'board')}"
          + (f", {len(failed)} failed: {', '.join(failed)}" if failed else ""))
    for warning in cfg.warnings:
        print(f"  warning: {warning}")

    workday = [(c, plans[board_key(c)]) for c in cfg.companies if board_key(c) in plans]
    if workday:
        print(f"\n0. WORKDAY FILTERS ({plural(len(workday), 'board')}): what each fetch asks for, and what it skips")
        for company, plan in workday:
            print("\n".join(workday_audit(cfg, company, plan)))

    verdicts = [(job, judge_title(cfg, job.title)) for job in jobs]
    passing = [job for job, verdict in verdicts if verdict.ok]
    reasons = Counter(verdict.rule for _, verdict in verdicts if not verdict.ok)
    print(f"\n1. TITLE GATE: {len(passing)} pass · rejected: "
          + ", ".join(f"{count} {reason}" for reason, count in reasons.most_common()))
    lookups = Lookups()
    matches, undecided = select_matches(cfg, passing, lookups)
    matched, waiting = set(matches), set(undecided)
    rejected = [job for job in passing if job not in matched and job not in waiting]
    print(f"2. LOCATION: {len(matches)} match · {len(rejected)} rejected · {len(undecided)} undecided (lookup failed)")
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

    recent = rank_recent(cfg, matches, now, days, lookups)
    tiers = Counter(job.tier for job in recent)
    print(f"\n5. TIERS for the {len(recent)} matches posted in the last {days} days (about {len(recent) / days:.1f} a day): "
          + " · ".join(f"{TIER_MARK[t]} {tiers[t]}" for t in (HOT, ALERT, DIGEST)))
    for tier in (HOT, ALERT, DIGEST):
        for job in [j for j in recent if j.tier == tier][:8]:
            print(f"     {TIER_MARK[tier]} [{job.score:3}] {job.company}: {job.title[:70]}  ({job.where.label}"
                  + (f"; {penalty_note(job)}" if job.penalties else "") + ")")
    return 1 if failed else 0


def status_chat_id(environ=None):
    """TELEGRAM_STATUS_CHAT_ID: the muted chat for non-job messages, or None when unset or not a chat id."""
    value = (os.environ if environ is None else environ).get("TELEGRAM_STATUS_CHAT_ID", "").strip()
    if value and not re.fullmatch(r"-?\d+|@\w+", value):
        print("warning: TELEGRAM_STATUS_CHAT_ID is not a chat id (a negative number like -123456789): ignored", file=sys.stderr)
        return None  # (the value itself is never printed)
    return value or None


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
    notifier = Notifier(os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID"),
                        status_chat_id())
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

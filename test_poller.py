"""Tests for poller.py.  No network: HTTP and Telegram are replaced by in-memory fakes."""
import copy
import email.message
import gzip
import http.client
import http.cookiejar
import importlib.util
import io
import json
import math
import os
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import poller

ROOT = Path(__file__).parent
REAL_HTTP_JSON = poller.http_json
REAL_TELEGRAM_POST = poller.telegram_post
REFERRAL_SECRETS = ("LINKEDIN_SEARCHES", "REFERRAL_MESSAGES")
LOCAL_SETTINGS = (*REFERRAL_SECRETS, "TELEGRAM_STATUS_CHAT_ID")


def setUpModule():
    """The referral secrets and the status chat belong to whoever runs the tests: they must never change a result."""
    for name in LOCAL_SETTINGS:
        os.environ.pop(name, None)

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)  # 10:00 in Toronto


def iso(days=0):
    return (NOW - timedelta(days=days)).isoformat()


ACME = {"name": "Acme", "ats": "greenhouse", "slug": "acme", "priority": True}
GLOBEX = {"name": "Globex", "ats": "lever", "slug": "globex"}
INITECH = {"name": "Initech", "ats": "ashby", "slug": "initech"}

BASE_CONFIG = {
    "filters": {"role": ["engineer", "developer"], "never": ["intern", "recruiter"], "junior": ["junior", "i"],
                "senior": ["senior", "staff", "principal", "lead"], "places": ["toronto"], "places_in_ontario": ["oakville"]},
    "scoring": {"skills": {"java": 2, "kafka": 2, "payments": 2},
                "penalties": {"-5": ["sales engineer"], "-3": ["manager", "ios"], "-2": ["in test"], "-1": ["ii"]},
                "priority_bonus": 2, "hot_score": 6},
    "alerts": {"quiet_below_hot": True, "max_per_run": 15, "digest_days": 14, "checkin_hour": 8},
    "companies": [ACME, GLOBEX, INITECH],
}
TORONTO = poller.Where("place", "Toronto")
# saved LinkedIn searches, made up: a school and a place filter; and the company's recruiters (Boolean search words)
SEARCH_SCHOOL = "https://www.linkedin.com/search/results/people/?origin=FACETED_SEARCH&geoUrn=%5B%2299%22%5D&schoolFilter=%5B%221%22%5D"
SEARCH_RECRUITERS = ("https://www.linkedin.com/search/results/people/?geoUrn=%5B%2299%22%5D"
                     "&keywords=%22%7Bcompany%7D%22%20AND%20%28recruiter%20OR%20%22talent%20acquisition%22%29")
# made-up personal secrets: they must reach Telegram and nothing else (no console, no log, no committed file)
CANARY = {"LINKEDIN_SEARCHES": "🎓 Hidden School | " + SEARCH_SCHOOL.replace("schoolFilter", "hiddenFilter"),
          "REFERRAL_MESSAGES": "📋 Private | A Hidden Alum applying for {title}"}
HIDDEN = ("Hidden School", "hiddenFilter", "A Hidden Alum")

GH_LIST = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
GH_OFFICES = "https://boards-api.greenhouse.io/v1/boards/acme/offices"
LEVER_LIST = "https://api.lever.co/v0/postings/globex?mode=json"
ASHBY_LIST = "https://api.ashbyhq.com/posting-api/job-board/initech"
WD = {"name": "Manulife", "ats": "workday", "slug": "manulife.wd3/MFCJH_Jobs"}
WD2 = {"name": "Moneris", "ats": "workday", "slug": "moneris.wd3/Moneris"}
WD_BASE = "https://manulife.wd3.myworkdayjobs.com/wday/cxs/manulife/MFCJH_Jobs"
WD_LIST = WD_BASE + "/jobs"
WD2_LIST = "https://moneris.wd3.myworkdayjobs.com/wday/cxs/moneris/Moneris/jobs"
SF = {"name": "Scotiabank", "ats": "successfactors", "slug": "jobs.scotiabank.com", "priority": True}
SF_FEED = "https://jobs.scotiabank.com/sitemap.xml"
SF_HEAD = ('<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0" xmlns:g="http://base.google.com/ns/1.0"><channel>'
           "<title></title><description></description><language>en_US</language><ttl>720</ttl>")


def gh_detail(job_id):
    return f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{job_id}"


def gh_job(job_id, title, location="Toronto, ON", days=1):
    return {"id": job_id, "title": title, "location": {"name": location},
            "absolute_url": f"https://acme.example/careers/{job_id}", "first_published": iso(days)}


def lever_job(job_id, text, location="Toronto", days=1, **extra):
    return {"id": job_id, "text": text, "categories": {"location": location},
            "hostedUrl": f"https://jobs.lever.co/globex/{job_id}",
            "applyUrl": f"https://jobs.lever.co/globex/{job_id}/apply",
            "createdAt": int((NOW - timedelta(days=days)).timestamp() * 1000), "descriptionPlain": "", **extra}


def ashby_job(job_id, title, location="Toronto", days=1, **extra):
    return {"id": job_id, "title": title, "location": location,
            "jobUrl": f"https://jobs.ashbyhq.com/initech/{job_id}",
            "applyUrl": f"https://jobs.ashbyhq.com/initech/{job_id}/application",
            "publishedAt": iso(days), "descriptionPlain": "", **extra}


def toronto_day(year, month, day):
    """The start of a day in Toronto, in UTC: how Workday postings are dated."""
    return datetime(year, month, day, tzinfo=poller.TZ).astimezone(timezone.utc)


def wd_posting(req, title, location="Toronto, Ontario", posted="Posted Today", place=None):
    """A Workday listing entry; `place` is the location slug in its path (what "2 Locations" postings still show)."""
    place = place or location.replace(", ", "-").replace(" ", "-")
    return {"title": title, "externalPath": f"/job/{place}/{title.replace(' ', '-').replace(',', '')}_{req}",
            "locationsText": location, "postedOn": posted, "bulletFields": [req]}


def wd_listing(postings, facets=None, total=None):
    """A Workday /jobs route: each request gets the page its offset and limit ask for."""
    def answer(body):
        return {"total": len(postings) if total is None else total,
                "facets": fixture("workday_jobs.json")["facets"] if facets is None else facets,
                "jobPostings": postings[body["offset"]: body["offset"] + body["limit"]]}
    return answer


def labels(rows):
    """The button labels of an inline keyboard, row by row."""
    return [[button["text"] for button in row] for row in rows]


def make_job(**fields):
    defaults = dict(company="Acme", ats="ashby", slug="acme", id="1", title="Senior Engineer",
                    location="Toronto", apply_url="https://x.test/1", where=TORONTO)
    return poller.Job(**{**defaults, **fields})


def no_sleep(testcase):
    """Replace time.sleep for the test's duration; returns the mock."""
    patcher = mock.patch.object(poller.time, "sleep")
    sleep = patcher.start()
    testcase.addCleanup(patcher.stop)
    return sleep


class Web:
    """Stands in for poller.http_json: URL -> payload, an exception to raise, or a function of the POST body."""

    def __init__(self):
        self.routes, self.calls, self.requests = {}, [], []

    def __call__(self, url, body=None, headers=None):
        self.calls.append(url)
        self.requests.append((url, body, headers))
        value = self.routes.get(url)
        if callable(value) and not isinstance(value, Exception):
            value = value(body)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise poller.FetchError("HTTP 404", 404)
        return copy.deepcopy(value)


EF = {"name": "Autodesk", "ats": "eightfold", "slug": "jobs.autodesk.com"}
EF_HSBC = {"name": "HSBC", "ats": "eightfold", "slug": "hsbc.eightfold.ai/hsbc.com", "priority": True}


def ef_search(start=0, host="jobs.autodesk.com", domain="autodesk.com"):
    return f"https://{host}/api/pcsx/search?domain={domain}&query=&location=Canada&start={start}&sort_by=timestamp"


def ef_v2(start=0, host="hsbc.eightfold.ai", domain="hsbc.com"):
    return f"https://{host}/api/apply/v2/jobs?domain={domain}&start={start}&num=10&location=Canada&sort_by=timestamp"


def ef_details(job_id, host="jobs.autodesk.com", domain="autodesk.com"):
    return f"https://{host}/api/pcsx/position_details?position_id={job_id}&domain={domain}&hl=en"


def ef_position(job_id, name, places=("Toronto, ON, CA",), days=1, option="onsite"):
    """One PCSX search result, shaped like the real ones."""
    return {"id": job_id, "displayJobId": f"R{job_id}", "name": name, "locations": list(places),
            "standardizedLocations": list(places), "postedTs": int((NOW - timedelta(days=days)).timestamp()),
            "department": "Engineering", "workLocationOption": option, "positionUrl": f"/careers/job/{job_id}"}


def ef_serve(web, positions, count=None, host="jobs.autodesk.com", domain="autodesk.com"):
    """Route an Eightfold PCSX listing, 10 postings a page, as the real API pages it."""
    count = len(positions) if count is None else count
    for start in range(0, max(len(positions), 1), 10):
        web.routes[ef_search(start, host, domain)] = {"status": 200, "error": None,
                                                      "data": {"positions": positions[start:start + 10], "count": count}}


def ef_description(text):
    detail = fixture("eightfold_pcsx_details.json")
    detail["data"]["jobDescription"] = f"<p>{text}</p>"
    return detail


AMAZON = {"name": "Amazon", "ats": "amazon", "slug": "amazon.jobs"}
IBM = {"name": "IBM", "ats": "ibm", "slug": "ibm.com"}
ATLASSIAN = {"name": "Atlassian", "ats": "atlassian", "slug": "atlassian.com"}


def amazon_url(start=0):
    return poller.AMAZON_SEARCH.format(limit=poller.AMAZON_PAGE, start=start)


def amazon_job(job_id, title, city="Toronto", days=1, kind="ONSITE"):
    """One amazon.jobs search result, shaped like the real ones (each location is a JSON string)."""
    day = (NOW - timedelta(days=days)).astimezone(poller.TZ)
    place = {"normalizedLocation": f"{city}, Ontario, CAN", "type": kind, "normalizedCountryCode": "CAN"}
    return {"id_icims": str(job_id), "title": title, "locations": [json.dumps(place)],
            "normalized_location": f"{city}, Ontario, CAN", "posted_date": day.strftime("%B %e, %Y"),
            "job_path": f"/en/jobs/{job_id}/x", "url_next_step": f"https://account.amazon.jobs/jobs/{job_id}/apply",
            "description": "Java and Kafka services for payments.", "basic_qualifications": "", "preferred_qualifications": ""}


def amazon_serve(web, jobs, hits=None):
    """Route an Amazon Canada search, 100 a page, as the real API pages it."""
    for start in range(0, max(len(jobs), 1), poller.AMAZON_PAGE):
        web.routes[amazon_url(start)] = {"error": None, "hits": len(jobs) if hits is None else hits,
                                         "jobs": jobs[start:start + poller.AMAZON_PAGE]}


def ibm_hit(job_id, title, city="Toronto, CA", work="Hybrid", day="2026-12-07"):
    return {"_id": f"h{job_id}", "_source": {"title": title, "url": f"https://careers.ibm.com/careers/JobDetail?jobId={job_id}",
                                             "field_keyword_19": city, "field_keyword_17": work, "dcdate": day}}


def ibm_serve(web, hits, total=None):
    """Route IBM's careers search (a POST): the page asked for by the body's from/size."""
    def answer(body):
        page = hits[body["from"]:body["from"] + body["size"]]
        return {"hits": {"total": {"value": len(hits) if total is None else total, "relation": "eq"}, "hits": page}}
    web.routes[poller.IBM_SEARCH] = answer


def atlassian_job(job_id, title, places=("Canada -     Canada", "Remote - Remote")):
    return {"id": job_id, "title": title, "locations": list(places), "overview": "<p>Java and Kafka at scale.</p>",
            "responsibilities": "", "qualifications": "",
            "applyUrl": f"https://careers-americas.icims.com/jobs/{job_id}/x/job?mode=apply"}


INTUIT = {"name": "Intuit", "ats": "jsonld", "slug": "jobs.intuit.com"}
MACKENZIE = {"name": "Mackenzie Investments", "ats": "jsonld", "slug": "careersen-mackenzieinvestments.icims.com"}
INTUIT_MAP = "https://jobs.intuit.com/sitemap.xml"
MACKENZIE_MAP = "https://careersen-mackenzieinvestments.icims.com/sitemap.xml"
OPENTEXT = {"name": "OpenText", "ats": "jsonld", "slug": "careers.opentext.com"}
OPENTEXT_MAP = "https://careers.opentext.com/sitemap.xml"
GOOGLE = {"name": "Google", "ats": "google", "slug": "google.com"}


def sitemap(*urls):
    return ('<?xml version="1.0" encoding="utf-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<url><loc>{url}</loc></url>" for url in urls) + "</urlset>").encode("utf-8")


def intuit_job(job_id, title, city="toronto"):
    return f"https://jobs.intuit.com/job/{city}/{title}/27595/{job_id}"


def mackenzie_job(job_id, title):
    return f"https://careersen-mackenzieinvestments.icims.com/jobs/{job_id}/{title}/job"


def jsonld_page(title, place=("Toronto", "Ontario", "Canada"), text="Java, Kafka and payments.", posted="2026-12-07"):
    """A careers page carrying a schema.org JobPosting, shaped like the real ones."""
    posting = {"@context": "http://schema.org", "@type": "JobPosting", "title": title, "datePosted": posted,
               "description": f"&lt;p&gt;{text}&lt;/p&gt;", "jobLocation": [{"@type": "Place", "address": {
                   "@type": "PostalAddress", "addressLocality": place[0], "addressRegion": place[1], "addressCountry": place[2]}}]}
    return f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head></html>'.encode("utf-8")


def google_page(jobs, total=None):
    data = [jobs, None, len(jobs) if total is None else total, 20]
    return (f"<html><script>AF_initDataCallback({{key: 'ds:1', hash: '2', data:{json.dumps(data)}, sideChannel: {{}}}});"
            "</script></html>").encode("utf-8")


def google_job(job_id, title, places=("Toronto, ON, Canada",), owner="Google", days=1, text="Java and Kafka."):
    created = int((NOW - timedelta(days=days)).timestamp())
    return [job_id, title, f"https://www.google.com/about/careers/applications/signin?jobId={job_id}", [None, "<ul><li>Build</li></ul>"],
            [None, f"<p>{text}</p>"], "projects/x", None, owner, "en-US", [[p, [], "", "", "", ""] for p in places],
            [None, "About the role"], [2], [created, 0], [created, 0], [created, 0]]


AMD = {"name": "AMD", "ats": "amd", "slug": "amd.com"}
SHOPIFY = {"name": "Shopify", "ats": "shopify", "slug": "shopify.com"}
HUAWEI = {"name": "Huawei Canada", "ats": "recruitee", "slug": "huaweicanada"}
HUAWEI_FEED = "https://huaweicanada.recruitee.com/api/offers/"


def amd_url(page=1):
    return poller.AMD_SEARCH.format(page=page, limit=poller.AMD_PAGE)


def amd_job(req_id, title, city="TORONTO", state="Ontario", country="CA", days=1, text="Java and Kafka for payments."):
    """One AMD search result's data, shaped like the real ones (cities often in capitals)."""
    posted = (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    return {"req_id": str(req_id), "slug": str(req_id), "title": title, "city": city, "state": state,
            "country": "Canada" if country == "CA" else "United States", "country_code": country,
            "full_location": f"{city}, Canada", "posted_date": posted, "description": f"<p>{text}</p>",
            "responsibilities": "", "qualifications": "",
            "apply_url": f"https://canadacareers-amd.icims.com/jobs/{req_id}/login"}


def amd_serve(web, jobs, total=None):
    """Route AMD's Canada search, 100 a page, as the real API pages it (each job wrapped in {"data": ...})."""
    for start in range(0, max(len(jobs), 1), poller.AMD_PAGE):
        web.routes[amd_url(start // poller.AMD_PAGE + 1)] = {
            "jobs": [{"data": j} for j in jobs[start:start + poller.AMD_PAGE]],
            "totalCount": len(jobs) if total is None else total, "count": len(jobs[start:start + poller.AMD_PAGE])}


def shopify_job(title, uuid="0b265132-66b2-4b6c-83cf-0643fda0f73e"):
    return f"https://www.shopify.com/careers/{title}_{uuid}"


def shopify_page(title, place="Remote - Canada", text="Java, Kafka and payments.", posted="2026-11-30"):
    """A Shopify job page's microdata, shaped like the real ones."""
    return (f'<html><body><article itemscope itemtype="https://schema.org/JobPosting"><h1>{title}</h1>'
            f'<div itemprop="description" class="careers-role-copy"><div><p>{text}</p><br><ul><li>Ship it</li></ul></div></div>'
            f'<div hidden><span itemprop="title" content="{title}"></span><span itemprop="datePosted" content="{posted}"></span>'
            f'<span itemprop="jobLocation" itemtype="https://schema.org/Place" itemscope><span itemprop="address" '
            f'content="{place}"></span></span></div></article></body></html>').encode("utf-8")


def recruitee_offer(offer_id, title, places=(("Toronto", "Ontario"),), remote=False, text="Java and Kafka."):
    """One Recruitee offer, shaped like the real ones."""
    slug = re.sub(r"\W+", "-", title.lower()).strip("-")
    return {"id": offer_id, "slug": slug, "title": title, "remote": remote, "hybrid": False,
            "location": ", ".join((*places[0], "Canada")) if places else "",
            "locations": [{"city": city, "state": state, "country": "Canada", "country_code": "CA"} for city, state in places],
            "careers_url": f"https://huaweicanada.recruitee.com/o/{slug}",
            "careers_apply_url": f"https://huaweicanada.recruitee.com/o/{slug}/c/new",
            "published_at": (NOW - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "description": f"<p>{text}</p>", "requirements": ""}


def sf_item(job_id, title, location="Toronto, ON, CA", text="Java, Spring Boot and Kafka for payments.", link=None):
    """One <item> of a SuccessFactors feed, shaped like the real ones."""
    link = link or f"https://jobs.scotiabank.com/job/Toronto-{job_id}/{job_id}/"
    return (f"<item><title>{title} ({location})</title><description><![CDATA[&lt;p&gt;{text}&lt;/p&gt;]]></description>"
            f'<link>{link}</link><guid isPermaLink="false">{job_id}</guid><g:id>{job_id}</g:id>'
            f"<g:location>{location}</g:location></item>")


def sf_feed(*items):
    return (SF_HEAD + "".join(items) + "</channel></rss>").encode("utf-8")


def fixture_bytes(name):
    return (ROOT / "fixtures" / name).read_bytes()


def fixture(name):
    """A trimmed copy of a real API response, captured 2026-12-01 (see fixtures/)."""
    return json.loads(fixture_bytes(name))


# How each ATS lays out a board, so the same tests run against all three.
BOARDS = {
    "greenhouse": dict(company=ACME, url=GH_LIST, fixture="greenhouse_jobs.json", container="jobs", title="title",
                       location=["location"], links=[]),
    "lever": dict(company=GLOBEX, url=LEVER_LIST, fixture="lever_postings.json", container=None, title="text",
                  location=["categories", "workplaceType", "country"], links=["hostedUrl", "applyUrl"]),
    "ashby": dict(company=INITECH, url=ASHBY_LIST, fixture="ashby_jobs.json", container="jobs", title="title",
                  location=["location", "secondaryLocations", "isRemote", "workplaceType", "address"],
                  links=["jobUrl", "applyUrl"]),
    "workday": dict(company=WD, url=WD_LIST, fixture="workday_jobs.json", container="jobPostings", title="title",
                    location=["locationsText", "externalPath"], links=[], id="externalPath"),
}
NEW_POSTING = {  # a fresh Toronto posting that matches the test config, shaped like each ATS's real postings
    "greenhouse": lambda p: {**p, "id": 9001, "title": "Senior Software Engineer, Backend", "location": {"name": "Toronto, ON"}},
    "lever": lambda p: {**p, "id": "new-1", "text": "Senior Software Engineer, Backend", "categories": {"location": "Toronto"}},
    "ashby": lambda p: {**p, "id": "new-1", "title": "Senior Software Engineer, Backend", "location": "Toronto"},
    "workday": lambda p: {**p, "title": "Senior Software Engineer, Backend", "locationsText": "Toronto, Ontario",
                          "externalPath": "/job/Toronto-Ontario/Senior-Software-Engineer--Backend_JR9001"},
}


def postings_of(spec, payload):
    return payload[spec["container"]] if spec["container"] else payload


def board_payload(spec, postings=None):
    """The real sample for this ATS, optionally with its postings replaced."""
    payload = fixture(spec["fixture"])
    if postings is None:
        return payload
    if spec["container"]:
        payload[spec["container"]] = postings
        if "total" in payload:  # Workday: the listing's count must match, or the board is incomplete
            payload["total"] = len(postings)
            if not postings:
                payload["facets"] = []  # an empty Workday board has nothing to count either
        return payload
    return postings


def clone_postings(postings, count, key="id"):
    first = postings[0]
    return [{**first, key: first[key] + 1000 * i if isinstance(first[key], int) else f"{first[key]}-{i}"}
            for i in range(count)]


def without(postings, *keys):
    return [{k: v for k, v in p.items() if k not in keys} for p in postings]


def renamed(postings, old, new):
    return [{(new if k == old else k): v for k, v in p.items()} for p in postings]


def drifted_payloads(spec):
    """Real-looking payloads from an API that changed shape, by what changed."""
    many = clone_postings(postings_of(spec, board_payload(spec)), 6, spec.get("id", "id"))
    cases = {
        "title field renamed": board_payload(spec, renamed(many, spec["title"], "headline")),
        "id field renamed": board_payload(spec, renamed(many, spec.get("id", "id"), "uid")),
        "location fields gone": board_payload(spec, without(many, *spec["location"])),
    }
    if spec["links"]:
        cases["links gone"] = board_payload(spec, without(many, *spec["links"]))
    if spec["container"]:
        cases["list container renamed"] = {("postings" if k == spec["container"] else k): v
                                           for k, v in board_payload(spec, many).items()}
    else:
        cases["no longer a list"] = {"ok": False}
    return cases


class Telegram:
    """Stands in for poller.telegram_post: records payloads, replays scripted (status, body) answers."""

    def __init__(self):
        self.sent, self.script = [], []

    def __call__(self, token, payload):
        self.sent.append(payload)
        return self.script.pop(0) if self.script else (200, {"ok": True})


class PollerTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.config_path, self.state_path = self.dir / "targets.json", self.dir / "state.json"
        self.web, self.tg = Web(), Telegram()
        for name, fake in (("http_json", self.web), ("http_bytes", self.web), ("telegram_post", self.tg)):
            patcher = mock.patch.object(poller, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sleep = no_sleep(self)
        poller._refused.clear()
        every = mock.patch.multiple(poller, WORKDAY_EVERY=timedelta(0), SUCCESSFACTORS_EVERY=timedelta(0),
                                    EIGHTFOLD_EVERY=timedelta(0), ATLASSIAN_EVERY=timedelta(0),
                                    GOOGLE_EVERY=timedelta(0), FEED_EVERY=timedelta(0))  # slow boards: every run
        every.start()
        self.addCleanup(every.stop)
        quiet = mock.patch("sys.stdout", io.StringIO())  # the poller logs progress; keep test output readable
        quiet.start()
        self.addCleanup(quiet.stop)
        self.write_config()
        self.web.routes.update({GH_LIST: {"jobs": []}, LEVER_LIST: [], ASHBY_LIST: {"jobs": []}})

    def write_config(self, path=None, **overrides):
        config = {**copy.deepcopy(BASE_CONFIG), **overrides}
        (path or self.config_path).write_text(json.dumps(config), encoding="utf-8")

    def board(self, key="greenhouse/acme"):
        return self.state()["boards"][key]

    def poll(self, now=NOW, status_chat=None):
        notifier = poller.Notifier("TOKEN", "CHAT", status_chat)
        return poller.run_poll(str(self.config_path), str(self.state_path), notifier, now=now)

    def chats(self):
        """(chat, rings) of each message sent, in order."""
        return [(p["chat_id"], not p["disable_notification"]) for p in self.tg.sent]

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def texts(self):
        return [p["text"] for p in self.tg.sent]

    def seed(self):
        """Run once against the current routes so later runs are 'second runs'; forget what was sent."""
        self.poll()
        self.tg.sent.clear()


def real_config():
    return poller.load_config(str(ROOT / "targets.json"))


def real_raw():
    return json.loads((ROOT / "targets.json").read_text(encoding="utf-8"))



class ParsingTests(PollerTestCase):
    def test_greenhouse(self):
        payload = {"jobs": [gh_job(7, "\tStaff Engineer,  Core ")]}
        [job] = poller.parse_jobs("greenhouse", ACME, payload)
        self.assertEqual((job.id, job.title, job.location), ("7", "Staff Engineer, Core", "Toronto, ON"))
        self.assertEqual(job.apply_url, "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=7")
        self.assertEqual(job.details_url, "https://acme.example/careers/7")
        self.assertEqual(job.posted_at, NOW - timedelta(days=1))
        self.assertTrue(job.priority)

    def test_lever_joins_every_location_field(self):
        posting = lever_job("L1", "Backend Engineer", location="Toronto", workplaceType="remote", country="CA",
                            categories={"location": "Toronto", "allLocations": ["Toronto", "Vancouver"]},
                            descriptionPlain="Build things", additionalPlain="Java",
                            lists=[{"text": "Requirements", "content": "<li>Kafka &amp; more</li>"}])
        [job] = poller.parse_jobs("lever", GLOBEX, [posting])
        self.assertEqual(job.location, "Toronto, Canada (Remote) | Vancouver (Remote)")
        self.assertEqual(job.apply_url, "https://jobs.lever.co/globex/L1/apply")
        self.assertEqual(job.details_url, "https://jobs.lever.co/globex/L1")
        self.assertIn("Kafka & more", job.description)
        self.assertEqual(job.posted_at, NOW - timedelta(days=1))

    def test_lever_keeps_country_and_remote_inside_the_location(self):
        cfg = real_config()
        remote_na = lever_job("L2", "Backend Engineer", workplaceType="remote", country="US", categories={"location": "North America"})
        onsite_calgary = lever_job("L3", "Backend Engineer", workplaceType="onsite", country="CA", categories={"location": "Calgary"})
        na, calgary = poller.parse_jobs("lever", GLOBEX, [remote_na, onsite_calgary])
        self.assertEqual(na.location, "North America, United States (Remote)")
        self.assertEqual(poller.judge_location(cfg, na.location).kind, "wide")  # still matches, as it did before
        self.assertEqual(calgary.location, "Calgary, Canada")
        self.assertIsNone(poller.judge_location(cfg, calgary.location))  # onsite elsewhere in Canada

    def test_ashby_skips_unlisted_and_reads_secondary_locations(self):
        us = {"postalAddress": {"addressCountry": "United States"}}
        payload = {"jobs": [
            ashby_job("a1", "Staff Engineer", location="San Francisco", address=us,
                      secondaryLocations=[{"location": "Toronto", "address": {"postalAddress": {"addressCountry": "Canada"}}}]),
            ashby_job("a2", "Hidden Engineer", isListed=False),
            ashby_job("a3", "Plain Engineer", location="North America", isRemote=True, address=us,
                      descriptionPlain="", descriptionHtml="<p>Java <b>role</b></p>"),
            ashby_job("a4", "Remote Engineer", location="Remote", workplaceType="Remote", address=us),
        ]}
        cfg = real_config()
        jobs = poller.parse_jobs("ashby", INITECH, payload)
        self.assertEqual([j.id for j in jobs], ["a1", "a3", "a4"])
        self.assertEqual(jobs[0].location, "San Francisco, United States | Toronto, Canada")
        self.assertEqual(poller.judge_location(cfg, jobs[0].location).label, "Toronto")
        self.assertEqual(jobs[1].location, "North America, United States (Remote)")
        self.assertEqual(poller.judge_location(cfg, jobs[1].location).kind, "wide")
        self.assertEqual(jobs[2].location, "Remote, United States")  # not "Remote, United States (Remote)"
        self.assertIsNone(poller.judge_location(cfg, jobs[2].location))  # remote, but in the US
        self.assertEqual(jobs[0].apply_url, "https://jobs.ashbyhq.com/initech/a1/application")
        self.assertEqual(jobs[1].description, "Java role")

    def test_an_embedded_ashby_board_links_to_the_companys_own_page(self):
        # Didero switched off jobs.ashbyhq.com/didero (every link there says "job not found"), but its own careers
        # page opens a role from ?ashby_jid=<id>.
        payload = {"jobs": [ashby_job("6161c8f9", "Senior Forward Deployed Engineer", location="Toronto")]}
        for page, link in (("https://www.didero.ai/careers", "https://www.didero.ai/careers?ashby_jid=6161c8f9"),
                           ("https://x.example/jobs?lang=en", "https://x.example/jobs?lang=en&ashby_jid=6161c8f9")):
            job, = poller.parse_jobs("ashby", {**INITECH, "careers_page": page}, payload)
            self.assertEqual((job.apply_url, job.details_url), (link, link))
            self.assertNotIn("ashbyhq", json.dumps(poller.alert_buttons(real_config(), job)))

    def test_careers_page_must_be_an_ashby_companys_https_page(self):
        good = {**INITECH, "careers_page": "https://www.didero.ai/careers"}
        self.assertEqual(poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [good]}), [])
        for company in ({**INITECH, "careers_page": "http://www.didero.ai/careers"},
                        {**INITECH, "careers_page": "www.didero.ai/careers"},
                        {**INITECH, "careers_page": "https://www.didero.ai/careers#jobs"},
                        {**INITECH, "careers_page": "https://[bad"},  # urlsplit raises: a problem, not a crash
                        {**INITECH, "careers_page": 7},
                        {**INITECH, "careers_page": "https://www.didero.ai/careers "},  # a phone edit's stray space
                        {**GLOBEX, "careers_page": "https://globex.example/careers"}):
            problems = poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [company]})
            self.assertIn("careers_page is for an Ashby company", "\n".join(problems))

    def test_unexpected_payload_is_a_fetch_error_not_a_crash(self):
        self.web.routes[LEVER_LIST] = {"ok": False}
        with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
            poller.fetch_board(GLOBEX)
        self.web.routes[GH_LIST] = {"jobs": [{"title": "no id"}]}
        self.assertIsInstance(poller.fetch_boards([ACME])["greenhouse/acme"], poller.FetchError)

    def test_dates(self):
        self.assertEqual(poller.parse_dt("2026-01-02T03:04:05Z"), datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
        self.assertEqual(poller.parse_dt("2026-01-02T03:04:05").tzinfo, timezone.utc)
        self.assertEqual(poller.parse_dt(0), datetime(1970, 1, 1, tzinfo=timezone.utc))
        for bad in (None, "", "nonsense", True):
            self.assertIsNone(poller.parse_dt(bad))


class RuleTests(unittest.TestCase):
    """The shipped targets.json rules against real posting titles and locations."""

    @classmethod
    def setUpClass(cls):
        cls.cfg = real_config()

    def test_names_a_place(self):
        for vague in ("", "Hybrid", "Remote", "Distributed", "In-Office", "Hybrid; In-Office", "Multiple Locations"):
            self.assertFalse(poller.names_a_place(vague), vague)
        for specific in ("Toronto", "Remote US", "Austin, TX"):
            self.assertTrue(poller.names_a_place(specific), specific)

    def test_java_does_not_match_javascript(self):
        job = make_job(title="Senior JavaScript Engineer", description="We love JavaScript and TypeScript.")
        poller.score_job(self.cfg, job)
        self.assertNotIn("java", job.skills)
        job.description = "Java and Kafka services"
        poller.score_job(self.cfg, job)
        self.assertEqual(job.skills[:2], ["java", "kafka"])

    def test_finance_vocabulary_counts_towards_fit(self):
        job = make_job(title="Senior Software Engineer", description="Securities settlement, clearing and SWIFT messaging")
        poller.score_job(self.cfg, job)
        self.assertTrue({"settlement", "clearing", "swift messaging", "securities"} <= set(job.skills))
        self.assertEqual(job.tier, poller.HOT)  # 4 x 2 points
        ios = make_job(title="Senior Software Engineer", description="Build iOS apps in Swift and SwiftUI")
        poller.score_job(self.cfg, ios)
        self.assertEqual(ios.skills, [])  # the Swift language is not the SWIFT network

    def test_priority_bonus_and_hot_threshold(self):
        job = make_job(title="Staff Engineer", priority=True, description="Java Kafka payments")
        poller.score_job(self.cfg, job)
        self.assertEqual(job.score, 6 + self.cfg.priority_bonus)
        self.assertEqual(job.tier, poller.HOT)

    def test_shipped_targets_json_is_valid(self):
        raw = real_raw()
        self.assertEqual(poller.validate_config(raw), [])
        self.assertEqual(real_config().warnings, [])
        self.assertGreaterEqual(len(raw["companies"]), 30)
        self.assertEqual(raw["alerts"]["checkin_hour"], 12)


class FirstRunTests(PollerTestCase):
    def test_first_run_seeds_quietly_and_sends_one_digest(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend", days=2),
                                             gh_job(2, "Account Executive"),
                                             gh_job(3, "Staff Engineer, Platform", days=100)]}
        self.web.routes[gh_detail(1)] = {"content": "&lt;p&gt;Java and Kafka&lt;/p&gt;"}
        self.web.routes[ASHBY_LIST] = {"jobs": [ashby_job("a1", "Lead Developer, Payments", days=3),
                                                ashby_job("a2", "Hidden Engineer", isListed=False)]}
        self.assertEqual(self.poll(), 0)
        self.assertEqual(len(self.tg.sent), 1)
        digest = self.tg.sent[0]
        self.assertNotIn("reply_markup", digest)
        self.assertIn("Now watching", digest["text"])
        self.assertIs(digest["disable_notification"], True)  # only a job alert may ring the phone
        self.assertIn("3 matching roles open", digest["text"])
        self.assertIn("Senior Software Engineer, Backend", digest["text"])
        self.assertIn("Lead Developer, Payments", digest["text"])
        self.assertNotIn("Staff Engineer, Platform", digest["text"])  # older than digest_days
        self.assertIn("Globex", digest["text"])
        self.assertIn("0 jobs", digest["text"])
        boards = self.state()["boards"]
        self.assertEqual(set(boards["greenhouse/acme"]["jobs"]), {"1", "2", "3"})
        self.assertEqual(set(boards["ashby/initech"]["jobs"]), {"a1"})
        self.assertEqual(boards["lever/globex"]["seeded"], "2026-12-01")

    def test_digest_lists_every_recent_match_across_messages_with_locations(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(i, f"Senior Engineer {i}", location="Toronto" if i % 2 else "Remote Canada")
                                             for i in range(1, 41)]}
        self.poll()
        digests = self.texts()
        self.assertGreater(len(digests), 1)  # 40 lines do not fit in one Telegram message
        self.assertTrue(all(len(t) <= poller.TELEGRAM_LIMIT for t in digests))
        joined = "\n".join(digests)
        self.assertTrue(all(f"Senior Engineer {i}</a>" in joined for i in range(1, 41)))
        self.assertNotIn("more:", joined)
        self.sleep.assert_any_call(poller.SEND_GAP)  # messages go out one second apart
        self.assertIn("· Toronto ·", joined)
        self.assertIn("· Remote · Canada ·", joined)

    def test_digest_lists_the_newest_roles_first(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer Old", days=9), gh_job(2, "Senior Engineer New", days=1),
                                             gh_job(3, "Senior Engineer Mid", days=4)]}
        self.web.routes[gh_detail(1)] = {"content": "Java Kafka payments"}  # the best fit is also the oldest
        self.poll()
        text = "\n".join(self.texts())
        self.assertLess(text.index("Senior Engineer New"), text.index("Senior Engineer Mid"))
        self.assertLess(text.index("Senior Engineer Mid"), text.index("Senior Engineer Old"))

    def test_digest_says_how_many_it_left_out_beyond_the_cap(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(i, f"Senior Engineer {i}") for i in range(1, 6)]}
        with mock.patch.object(poller, "DIGEST_MAX", 3):
            self.poll()
        self.assertIn("… and 2 more: run python3 poller.py --dry-run --days 14", "\n".join(self.texts()))

    def test_seed_digest_lists_strong_and_normal_fits_and_counts_the_weaker_ones(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer", days=2), gh_job(2, "Senior iOS Engineer", days=2)]}
        self.poll()
        [digest] = self.texts()
        self.assertIn("✅ 1 · 📥 1 weaker (not listed)", digest)
        self.assertIn("Senior Software Engineer", digest)
        self.assertNotIn("Senior iOS Engineer", digest)
        self.assertEqual(self.board()["pending"], {})  # seeding never fills the check-in

    def test_board_that_was_empty_on_first_run_alerts_on_its_first_real_posting(self):
        self.seed()
        self.web.routes[LEVER_LIST] = [lever_job("L1", "Senior Backend Developer")]
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("Senior Backend Developer", self.tg.sent[0]["text"])

    def test_failed_digest_rolls_seeding_back(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        self.tg.script = [(500, {})]
        self.poll()
        self.assertIsNone(self.board()["seeded"])
        self.poll()  # next run seeds and announces again
        self.assertIn("Now watching", self.texts()[-1])
        self.assertEqual(self.board()["seeded"], "2026-12-01")


class AlertTests(PollerTestCase):
    def test_only_new_matching_jobs_alert_with_buttons(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [
            gh_job(1, "Senior Software Engineer, Backend"),
            gh_job(10, "Staff Software Engineer, Payments"),
            gh_job(11, "Senior Sales Engineer"),
            gh_job(12, "Senior Software Engineer", location="Remote US"),
            gh_job(13, "Software Engineer I")]}
        self.web.routes[gh_detail(10)] = {"content": "Java, Kafka and payments"}
        self.web.routes[LEVER_LIST] = [lever_job("L1", "Senior Backend Developer")]
        self.poll()

        hot, quiet = self.tg.sent
        self.assertTrue(hot["text"].startswith("🔥 <b>Acme</b> · Staff Software Engineer, Payments"))
        self.assertIn("fit 8", hot["text"])
        self.assertIn("🧩 java · kafka · payments", hot["text"])
        self.assertIs(hot["disable_notification"], False)
        self.assertEqual(hot["parse_mode"], "HTML")
        self.assertEqual(hot["link_preview_options"], {"is_disabled": True})
        self.assertNotIn("disable_web_page_preview", hot)
        rows = hot["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[0], [{"text": "Apply ↗", "url": "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=10"},
                                   {"text": "Details", "url": "https://acme.example/careers/10"},
                                   {"text": "🔗 Job link", "copy_text": {"text": "https://acme.example/careers/10"}}])
        self.assertEqual(rows[1][0]["text"], "Referrals")
        self.assertTrue(rows[1][0]["url"].startswith("https://www.linkedin.com/search/results/people/?keywords=Acme&network="))
        self.assertEqual([b["text"] for b in rows[2]], ["📋 Ask referral", "📋 Recruiter"])
        self.assertIn("at Acme", rows[2][0]["copy_text"]["text"])
        self.assertIn("📍 Toronto", hot["text"])

        self.assertTrue(quiet["text"].startswith("✅ <b>Globex</b>"))
        self.assertIs(quiet["disable_notification"], True)
        self.assertEqual(quiet["reply_markup"]["inline_keyboard"][0][0]["url"], "https://jobs.lever.co/globex/L1/apply")

        recorded = self.board()["jobs"]
        self.assertTrue({"10", "11", "12", "13"} <= set(recorded))  # matches and non-matches are all remembered
        self.assertIn("11", self.board()["pending"])  # the sales engineer waits for the check-in
        self.tg.sent.clear()
        self.poll()
        self.assertEqual(self.tg.sent, [])  # nothing is ever announced twice

    def test_html_in_titles_and_company_names_is_escaped(self):
        self.write_config(companies=[{**ACME, "name": "AT&T <Labs>"}])
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(5, "Senior R&D <Backend> Engineer")]}
        self.poll()
        text = self.texts()[0]
        self.assertIn("<b>AT&amp;T &lt;Labs&gt;</b>", text)
        self.assertIn("Senior R&amp;D &lt;Backend&gt; Engineer", text)
        self.assertNotIn("<Backend>", text)

    def test_best_fit_first_and_overflow_goes_to_a_silent_digest(self):
        self.write_config(alerts={**BASE_CONFIG["alerts"], "max_per_run": 2})
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer, A"), gh_job(2, "Staff Engineer, Java Kafka"),
                                             gh_job(3, "Lead Engineer, C")]}
        self.poll()
        self.assertEqual(len(self.tg.sent), 3)
        self.assertIn("Java Kafka", self.tg.sent[0]["text"])  # higher fit goes first
        digest = self.tg.sent[2]
        self.assertIn("1 more match", digest["text"])
        self.assertIs(digest["disable_notification"], True)
        self.assertEqual(set(self.board()["jobs"]), {"1", "2", "3"})

    def test_identical_postings_in_several_countries_are_one_alert(self):
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend", location="Toronto"),
                                             gh_job(2, "Senior Software Engineer, Backend", location="Remote Canada")]}
        self.web.routes[gh_detail(1)] = self.web.routes[gh_detail(2)] = {"content": "Same posting text"}
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(set(self.board()["jobs"]), {"1", "2"})

    def test_different_openings_with_the_same_title_each_alert(self):
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer"), gh_job(2, "Senior Software Engineer"),
                                             gh_job(3, "Senior Software Engineer")]}
        self.web.routes[gh_detail(1)] = {"content": "Payments team"}
        self.web.routes[gh_detail(2)] = {"content": "Identity team"}  # id 3: description unavailable
        self.poll()
        self.assertEqual(len(self.tg.sent), 3)

    def test_greenhouse_office_names_supply_a_missing_location(self):
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(21, "Senior Software Engineer", location="Hybrid"),
                                             gh_job(22, "Senior Software Engineer, Edge", location="Hybrid")]}
        self.web.routes[GH_OFFICES] = {"offices": [
            {"name": "Toronto, ON", "departments": [{"jobs": [{"id": 21}]}]},
            {"name": "London", "departments": [{"jobs": [{"id": 22}]}]}]}
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("Senior Software Engineer", self.tg.sent[0]["text"])
        self.assertEqual(self.web.calls.count(GH_OFFICES), 1)  # one /offices request per board, not per job

    def test_failed_office_lookup_leaves_the_job_for_the_next_run(self):
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(21, "Senior Software Engineer", location="Hybrid"),
                                             gh_job(22, "Account Executive", location="Hybrid")]}
        self.web.routes[GH_OFFICES] = poller.FetchError("HTTP 500", 500)
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.tg.sent, [])
        recorded = self.board()["jobs"]
        self.assertNotIn("21", recorded)  # undecided: judged again next run
        self.assertIn("22", recorded)  # clearly not a match: remembered
        self.web.routes[GH_OFFICES] = {"offices": [{"name": "Toronto, ON", "departments": [{"jobs": [{"id": 21}]}]}]}
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("Senior Software Engineer", self.tg.sent[0]["text"])


class TitleOnlyTests(PollerTestCase):
    def test_an_alert_whose_description_could_not_be_fetched_says_title_only(self):
        self.web.routes[GH_LIST] = {"jobs": []}
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}  # no detail route: HTTP 404
        self.poll()
        self.assertIn("(title only)", self.texts()[0])
        self.tg.sent.clear()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend"), gh_job(2, "Staff Engineer")]}
        self.web.routes[gh_detail(2)] = {"content": "Java and Kafka"}
        self.poll()
        self.assertNotIn("title only", self.texts()[0])  # fetched: scored on the description


class DeliveryTests(PollerTestCase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}

    def recorded(self):
        return "1" in self.board()["jobs"]

    def test_server_error_leaves_the_job_for_the_next_run(self):
        self.tg.script = [(500, {})]
        self.poll()
        self.assertFalse(self.recorded())
        self.poll()
        self.assertTrue(self.recorded())
        self.assertEqual(len(self.tg.sent), 2)

    def test_network_failure_is_retried_next_run(self):
        self.tg.script = [(0, {"description": "URLError"})]
        self.poll()
        self.assertFalse(self.recorded())

    def test_rate_limit_waits_then_retries_once(self):
        self.tg.script = [(429, {"parameters": {"retry_after": 3}}), (200, {})]
        self.poll()
        self.sleep.assert_any_call(3)
        self.assertEqual(len(self.tg.sent), 2)
        self.assertTrue(self.recorded())

    def test_rejected_markup_falls_back_to_plain_text(self):
        self.tg.script = [(400, {"description": "Bad Request: can't parse entities"}), (200, {})]
        self.poll()
        first, fallback = self.tg.sent
        self.assertIn("parse_mode", first)
        self.assertNotIn("parse_mode", fallback)
        self.assertNotIn("reply_markup", fallback)
        self.assertIn("[Apply ↗] https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1", fallback["text"])
        self.assertIn("[Details] https://acme.example/careers/1", fallback["text"])  # every button, not just each row's first
        self.assertIn("[📋 Ask referral] Hi! Thanks for connecting. I'm applying for Senior Software Engineer, Backend at Acme.",
                      fallback["text"])
        self.assertNotIn("<b>", fallback["text"])
        self.assertTrue(self.recorded())

    def test_referral_secrets_reach_telegram_but_never_the_log(self):
        self.tg.script = [(400, {"description": "Bad Request: wrong HTTP URL"}), (200, {})]  # the plain-text resend too
        with mock.patch.dict(os.environ, CANARY), mock.patch("sys.stdout", io.StringIO()) as out:
            self.poll()
        sent = json.dumps(self.tg.sent, ensure_ascii=False)
        for private in HIDDEN:
            self.assertIn(private, sent)
            self.assertNotIn(private, out.getvalue())

    def test_the_plain_text_resend_stays_under_telegrams_limit(self):
        buttons = [[{"text": f"b{i}", "url": "https://x.test/" + "a" * 200}] for i in range(40)]  # 8,000+ characters
        self.tg.script = [(400, {"description": "Bad Request: wrong HTTP URL"}), (200, {})]
        self.assertEqual(poller.Notifier("TOKEN", "CHAT").send("hello", buttons), poller.SENT)
        resent = self.tg.sent[1]["text"]
        self.assertTrue(resent.startswith("hello"))
        self.assertEqual(len(resent), poller.TELEGRAM_LIMIT)

    def test_bad_token_fails_the_run_but_keeps_state(self):
        self.tg.script = [(401, {"description": "Unauthorized"})]
        with self.assertRaises(poller.TelegramFatal):
            self.poll()
        self.assertFalse(self.recorded())
        self.assertIn("greenhouse/acme", self.state()["boards"])

    def test_chat_not_found_is_fatal_too(self):
        self.tg.script = [(400, {"description": "Bad Request: chat not found"})]
        with self.assertRaises(poller.TelegramFatal):
            self.poll()

    def test_main_reports_fatal_errors_with_exit_code_1(self):
        self.tg.script = [(403, {"description": "Forbidden: bot was blocked by the user"})]
        argv = ["--config", str(self.config_path), "--state", str(self.state_path)]
        env = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(poller.main(argv), 1)

    def test_main_needs_telegram_credentials_to_poll(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(poller.main(["--config", str(self.config_path), "--state", str(self.state_path)]), 2)


class StatusChatTests(PollerTestCase):
    def test_job_alerts_go_to_the_job_chat_and_everything_else_to_the_status_chat(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        self.poll(status_chat="STATUS")
        self.assertEqual(self.chats(), [("STATUS", False)])  # the 👀 first look
        self.assertIn("Now watching", self.texts()[0])
        self.tg.sent.clear()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend"),
                                             gh_job(10, "Staff Software Engineer, Payments")]}
        self.web.routes[gh_detail(10)] = {"content": "Java, Kafka and payments"}
        self.web.routes[LEVER_LIST] = [lever_job("L1", "Senior Backend Developer")]
        self.poll(status_chat="STATUS")
        self.assertEqual([t[:1] for t in self.texts()], ["🔥", "✅"])
        self.assertEqual(self.chats(), [("CHAT", True), ("CHAT", False)])  # 🔥 rings; ✅ is quiet_below_hot
        self.tg.sent.clear()
        self.web.routes[GH_LIST] = poller.FetchError("HTTP 404", 404)  # a board health warning
        for _ in range(3):
            self.poll(status_chat="STATUS")
        self.assertEqual(self.chats(), [("STATUS", False)])  # the 3rd failed run
        self.tg.sent.clear()
        self.poll(NOW + timedelta(days=1), status_chat="STATUS")  # the daily check-in
        self.assertEqual((self.chats(), self.texts()[0][:1]), ([("STATUS", False)], "📡"))

    def test_the_overflow_summary_is_a_job_message(self):
        self.write_config(alerts={**BASE_CONFIG["alerts"], "max_per_run": 1})
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend"),
                                             gh_job(2, "Senior Software Engineer, Platform")]}
        self.poll(status_chat="STATUS")
        self.assertEqual([t[:1] for t in self.texts()], ["✅", "➕"])
        self.assertEqual({chat for chat, _ in self.chats()}, {"CHAT"})

    def test_without_a_status_chat_everything_stays_in_the_job_chat_and_only_alerts_ring(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        self.poll()
        self.assertEqual(self.chats(), [("CHAT", False)])
        self.assertEqual(poller.Notifier("TOKEN", "CHAT").alert("x", silent=False), poller.SENT)
        self.assertEqual(self.chats()[-1], ("CHAT", True))

    def test_a_status_chat_that_does_not_work_never_costs_a_message(self):
        notifier = poller.Notifier("TOKEN", "CHAT", "STATUS")
        self.tg.script = [(400, {"description": "Bad Request: chat not found"})]
        self.assertEqual(notifier.send("first"), poller.SENT)
        self.assertEqual(notifier.send("second"), poller.SENT)
        self.assertEqual(notifier.alert("job", silent=False), poller.SENT)
        self.assertEqual(self.chats(), [("STATUS", False), ("CHAT", False), ("CHAT", False), ("CHAT", False),
                                        ("CHAT", True)])
        self.assertIn("TELEGRAM_STATUS_CHAT_ID doesn't work", self.texts()[1])
        self.assertEqual(self.texts()[2:], ["first", "second", "job"])  # nothing lost, nothing sent twice
        self.assertIsNone(notifier.status_chat_id)

    def test_a_status_chat_the_bot_may_not_write_to_falls_back_too(self):
        notifier = poller.Notifier("TOKEN", "CHAT", "STATUS")
        self.tg.script = [(400, {"description": "Bad Request: have no rights to send a message"})]
        self.assertEqual(notifier.send("status"), poller.SENT)
        self.assertEqual([chat for chat, _ in self.chats()], ["STATUS", "CHAT", "CHAT"])  # one try, then the job chat
        self.assertEqual(self.texts()[-1], "status")

    def test_a_bad_token_is_still_fatal_when_it_is_the_status_chat_that_answers(self):
        self.tg.script = [(401, {"description": "Unauthorized"})]
        with self.assertRaises(poller.TelegramFatal):
            poller.Notifier("TOKEN", "CHAT", "STATUS").send("hello")
        # the status chat is refused (403), the fallback note to the job chat is refused too (403): fatal
        self.tg.script = [(403, {"description": "Forbidden: bot was blocked by the user"}), (403, {})]
        with self.assertRaises(poller.TelegramFatal):
            poller.Notifier("TOKEN", "CHAT", "STATUS").send("hello")

    def test_the_status_chat_setting_is_read_and_checked_without_printing_it(self):
        for value, expected in (("", None), (" -1001234567 ", "-1001234567"), ("@mutedchannel", "@mutedchannel"),
                                ("123", "123")):
            self.assertEqual(poller.status_chat_id({"TELEGRAM_STATUS_CHAT_ID": value}), expected, value)
        self.assertIsNone(poller.status_chat_id({}))
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertIsNone(poller.status_chat_id({"TELEGRAM_STATUS_CHAT_ID": "my private group 42"}))
        self.assertIn("ignored", err.getvalue())
        self.assertNotIn("private", err.getvalue())

    def test_the_console_shows_which_kind_of_message_it_is(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            poller.Notifier().send("status")
            poller.Notifier().alert("job", silent=False)
            poller.Notifier().alert("job", silent=True)
        self.assertEqual(out.getvalue().split("\n")[:3], ["[telegram] status", "[telegram alert (sound)] job",
                                                          "[telegram alert] job"])


class HealthTests(PollerTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(companies=[ACME])

    def test_only_a_job_alert_can_ring(self):
        notifier = poller.Notifier("TOKEN", "CHAT")
        notifier.send("⚠️ any other message")
        poller.send_chunks(notifier, ["📡 one", "📡 two"])
        self.assertEqual([p["disable_notification"] for p in self.tg.sent], [True, True, True])
        hot, match = (SimpleNamespace(tier=tier) for tier in (poller.HOT, poller.ALERT))
        for quiet_below_hot, rings in ((True, (True, False)), (False, (True, True))):  # (🔥, ✅)
            cfg = SimpleNamespace(quiet_below_hot=quiet_below_hot)
            self.assertEqual((not poller.alert_silent(cfg, hot), not poller.alert_silent(cfg, match)), rings)

    def test_failing_board_alerts_once_then_reports_recovery(self):
        self.web.routes[GH_LIST] = poller.FetchError("HTTP 404", 404)
        self.poll()
        self.poll()
        self.assertEqual(self.tg.sent, [])
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("failed 3 runs in a row", self.texts()[0])
        self.assertIn("board moved?", self.texts()[0])
        self.assertIs(self.tg.sent[0]["disable_notification"], True)
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)  # still failing: no repeat
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.poll()
        self.assertTrue(any("reachable again" in t for t in self.texts()))
        self.assertEqual(self.board()["fails"], 0)

    def test_a_board_failing_twice_never_alerts(self):
        self.web.routes[GH_LIST] = poller.FetchError("HTTP 500", 500)
        self.poll()
        self.poll()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.poll()
        self.assertFalse(any("failed" in t or "reachable" in t for t in self.texts()))

    def many_boards(self, count=40):
        companies = [{"name": f"Company {i}", "ats": "greenhouse", "slug": f"co{i}"} for i in range(count)]
        self.write_config(companies=companies)
        return companies

    def test_an_outage_sends_one_message_not_one_per_board(self):
        urls = {c["name"]: poller.ENDPOINTS["greenhouse"].format(slug=c["slug"]) for c in self.many_boards()}
        for url in urls.values():
            self.web.routes[url] = poller.FetchError("HTTP 503", 503)
        for _ in range(poller.FAIL_ALERT_AT):
            self.poll()
        sent = self.texts()
        self.assertLess(len(sent), 5)  # 40 boards: a message or two, split by length, never forty
        self.assertTrue(all(len(t) <= poller.TELEGRAM_LIMIT for t in sent))
        for name in urls:
            self.assertEqual(sum(f"<b>{name}</b>" in t for t in sent), 1, name)  # each board named exactly once
        for url in urls.values():
            self.web.routes[url] = {"jobs": []}
        self.tg.sent.clear()
        self.poll()
        recovered = [t for t in self.texts() if "reachable again" in t]  # (the boards' first-look summary follows)
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].count("reachable again"), len(urls))

    def test_a_single_failing_board_still_gets_its_own_plain_message(self):
        error = poller.FetchError("HTTP 404", 404)
        self.web.routes[GH_LIST] = error
        for _ in range(poller.FAIL_ALERT_AT):
            self.poll()
        self.assertEqual(self.texts(), [poller.failed_text("Acme", "greenhouse/acme", error)])

    def test_a_check_in_on_a_day_every_board_failed_is_split_not_cut_off(self):
        self.many_boards(192)
        cfg = poller.load_config(str(self.config_path))
        state = poller.new_state()
        state["heartbeat"] = "2026-11-30"
        for company in cfg.companies:
            state["boards"][poller.board_key(company)] = {**poller.new_board(), "fails": 4, "last_error": "HTTP 503"}
        poller.send_heartbeat(cfg, state, poller.Notifier("TOKEN", "CHAT"), NOW)
        sent = self.tg.sent
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(p["text"]) <= poller.TELEGRAM_LIMIT and "parse_mode" in p for p in sent))  # none rejected
        self.assertTrue(sent[0]["text"].startswith("📡 0/192 boards OK"))
        self.assertTrue(all(p["disable_notification"] for p in sent))
        for company in cfg.companies:
            self.assertEqual(sum(f"⚠️ {company['name']}: HTTP 503" in p["text"] for p in sent), 1, company["name"])
        self.assertEqual(state["heartbeat"], poller.local_date(NOW))

    def test_a_slow_host_cannot_outlast_the_fetch_budget(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        with mock.patch.object(poller, "FETCH_BUDGET", -1):
            results = poller.fetch_boards([ACME, GLOBEX])
        self.assertEqual({k: str(v) for k, v in results.items()},
                         {"greenhouse/acme": "skipped: host too slow this run",
                          "lever/globex": "skipped: host too slow this run"})
        self.assertEqual(self.web.calls, [])

    def test_one_broken_board_does_not_stop_the_others(self):
        self.write_config(companies=[ACME, INITECH])
        self.web.routes[GH_LIST] = poller.FetchError("HTTP 500", 500)
        self.web.routes[ASHBY_LIST] = {"jobs": [ashby_job("a1", "Senior Engineer")]}
        self.assertEqual(self.poll(), 0)
        self.assertIsNotNone(self.state()["boards"]["ashby/initech"]["seeded"])

    def test_previously_populated_board_returning_zero_jobs_warns_once(self):
        full = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.web.routes[GH_LIST] = full
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": []}
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(self.tg.sent[0]["text"], "⚠️ Health Check: <b>Acme</b> (greenhouse/acme) returned 0 jobs")
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)  # not every run
        self.assertEqual(self.board()["jobs"], {"1": "2026-12-01"})  # not pruned
        self.web.routes[GH_LIST] = full
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.web.routes[GH_LIST] = {"jobs": []}
        self.poll()
        self.assertEqual(len(self.tg.sent), 2)  # a second incident warns again

    def test_board_that_has_always_been_empty_does_not_warn(self):
        self.seed()
        self.poll()
        self.assertEqual(self.tg.sent, [])


class HeartbeatTests(PollerTestCase):
    def test_due_time_follows_toronto_clock_across_dst(self):
        utc = timezone.utc
        cases = [  # (UTC instant, last heartbeat date, due?)
            (datetime(2026, 12, 2, 12, 59, tzinfo=utc), "2026-12-01", False),  # 07:59 EST
            (datetime(2026, 12, 2, 13, 0, tzinfo=utc), "2026-12-01", True),    # 08:00 EST
            (datetime(2026, 12, 2, 13, 0, tzinfo=utc), "2026-12-02", False),   # already sent today
            (datetime(2026, 3, 8, 11, 59, tzinfo=utc), "2026-03-07", False),   # DST starts: 07:59 EDT
            (datetime(2026, 3, 8, 12, 0, tzinfo=utc), "2026-03-07", True),     # 08:00 EDT
            (datetime(2026, 11, 1, 12, 59, tzinfo=utc), "2026-10-31", False),  # DST ends: 07:59 EST
            (datetime(2026, 11, 1, 13, 0, tzinfo=utc), "2026-10-31", True),    # 08:00 EST
            (datetime(2026, 12, 2, 3, 30, tzinfo=utc), "2026-12-01", False),   # 22:30 the evening before
        ]
        for moment, last, expected in cases:
            self.assertIs(poller.heartbeat_due(last, moment, 8), expected, (moment, last))

    def test_check_in_defaults_to_noon(self):
        utc = timezone.utc
        self.assertFalse(poller.heartbeat_due("2026-12-01", datetime(2026, 12, 2, 16, 59, tzinfo=utc)))  # 11:59 EST
        self.assertTrue(poller.heartbeat_due("2026-12-01", datetime(2026, 12, 2, 17, 0, tzinfo=utc)))  # 12:00 EST

    def test_first_run_stays_quiet_then_one_check_in_per_day(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        self.poll()
        self.assertEqual(self.state()["heartbeat"], "2026-12-01")
        self.assertFalse(any(t.startswith("📡") for t in self.texts()))
        self.tg.sent.clear()
        self.poll(NOW + timedelta(hours=20))  # 06:00 next morning: too early
        self.assertEqual(self.tg.sent, [])
        self.poll(NOW + timedelta(days=1))  # 10:00 next morning
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(self.texts()[0], "📡 3 boards OK · 0 alerts since last check-in (0 🔥)")
        self.assertIs(self.tg.sent[0]["disable_notification"], True)
        self.poll(NOW + timedelta(days=1, hours=1))
        self.assertEqual(len(self.tg.sent), 1)

    def test_check_in_counts_alerts_and_lists_problems(self):
        self.seed()
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Staff Engineer, Java Kafka payments")]}
        self.poll()  # one hot alert
        self.web.routes[ASHBY_LIST] = poller.FetchError("HTTP 500", 500)
        self.tg.sent.clear()
        self.poll(NOW + timedelta(days=1))
        [message] = self.texts()
        self.assertIn("2/3 boards OK · 1 alert since last check-in (1 🔥)", message)
        self.assertIn("⚠️ Initech: HTTP 500", message)


class StateTests(PollerTestCase):
    def test_unchanged_state_is_not_rewritten(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.seed()
        os.utime(self.state_path, (1, 1))
        self.poll()
        self.assertEqual(self.state_path.stat().st_mtime, 1)
        state = poller.load_state(str(self.state_path))
        self.assertFalse(poller.save_state(str(self.state_path), state))
        state["heartbeat"] = "2020-01-01"
        self.assertTrue(poller.save_state(str(self.state_path), state))

    def test_state_file_is_stable_and_readable(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(2, "Senior Engineer"), gh_job(1, "Staff Engineer")]}
        self.poll()
        text = self.state_path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("}\n"))
        self.assertLess(text.index('"1"'), text.index('"2"'))  # sorted keys: small, predictable diffs

    def test_ids_that_left_a_board_are_forgotten_after_60_days(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.seed()
        state = self.state()
        state["boards"]["greenhouse/acme"]["jobs"].update({"old": "2026-08-01", "recent": "2026-11-20"})
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        self.poll()
        self.assertEqual(set(self.board()["jobs"]), {"1", "recent"})

    def test_boards_removed_from_targets_are_dropped(self):
        self.seed()
        self.write_config(companies=[ACME])
        self.poll()
        self.assertEqual(set(self.state()["boards"]), {"greenhouse/acme"})

    def test_hand_edited_state_with_missing_keys_still_loads(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.seed()
        state = self.state()
        del state["since_heartbeat"], state["heartbeat"], state["boards"]["greenhouse/acme"]["empty_warned"]
        del state["boards"]["greenhouse/acme"]["pending"]  # a state file written before the check-in digest existed
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.state()["since_heartbeat"], {"alerts": 0, "hot": 0})
        self.assertEqual(self.board()["pending"], {})

    def test_corrupt_or_foreign_state_is_an_error_not_a_silent_reseed(self):
        for content in ("{not json", "[]", json.dumps({"version": 99, "boards": {}})):
            self.state_path.write_text(content, encoding="utf-8")
            with self.assertRaises(poller.StateError):
                self.poll()
            self.assertEqual(self.state_path.read_text(encoding="utf-8"), content)


class CheckTests(PollerTestCase):
    def check(self, **options):
        return poller.run_check(str(self.config_path), poller.Notifier("TOKEN", "CHAT"), now=NOW, **options)

    def test_invalid_json_reports_line_and_column(self):
        self.config_path.write_text('{\n  "filters": oops\n}', encoding="utf-8")
        self.assertEqual(self.check(), 1)
        self.assertTrue(self.texts()[0].startswith("⚠️ targets.json validation failed:"))
        self.assertIn("line 2", self.texts()[0])
        self.assertIs(self.tg.sent[0]["disable_notification"], True)

    def test_config_problems_are_all_listed(self):
        bad = copy.deepcopy(BASE_CONFIG)
        bad["companies"] = [{"name": "A", "ats": "taleo", "slug": "a"}, ACME, ACME,
                            {"name": "B", "ats": "lever", "slug": "has space"}, {"ats": "ashby", "slug": "x"}]
        problems = poller.validate_config(bad)
        joined = "\n".join(problems)
        for expected in ("ats must be one of", "duplicate board greenhouse/acme", "slug must be", "needs a non-empty name"):
            self.assertIn(expected, joined)
        self.assertEqual(poller.validate_config([]), ["top level must be a JSON object"])
        broken = copy.deepcopy(BASE_CONFIG)
        broken["filters"]["role"] = "engineer"
        broken["scoring"]["skills"] = {"java": "two"}
        broken["alerts"]["max_per_run"] = 0
        broken["filters"]["never"] = ["intern", "-"]  # a lone hyphen would match every hyphenated title
        self.assertEqual(len(poller.validate_config(broken)), 4)

    def test_success_reports_counts_and_sends_a_sample_alert(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend"), gh_job(2, "Account Executive")]}
        self.web.routes[LEVER_LIST] = [lever_job("L1", "Staff Engineer", days=0)]
        self.assertEqual(self.check(), 0)
        summary, sample = self.tg.sent
        self.assertEqual(summary["text"], "✅ targets.json OK — 3 boards · 3 postings · 2 current matches\n"
                         "⚠️ 0 jobs: <b>Initech</b> (ashby/initech); wrong slug or ATS?")
        self.assertIn("🧪", sample["text"])
        self.assertIn("Staff Engineer", sample["text"])  # the newest match
        self.assertEqual(sample["reply_markup"]["inline_keyboard"][0][0]["text"], "Apply ↗")
        self.assertFalse(self.state_path.exists())

    def test_referral_secrets_show_in_the_sample_and_their_problems_in_the_report(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        secrets = {"LINKEDIN_SEARCHES": f"🎓 School | {SEARCH_SCHOOL}\nbroken | nope", "REFERRAL_MESSAGES": "📋 Ask | Hi {titel}"}
        with mock.patch.dict(os.environ, secrets):
            self.assertEqual(self.check(), 0)
        summary, sample = self.tg.sent
        self.assertIn("⚠️ LINKEDIN_SEARCHES line 2 is not an https://…linkedin.com link: skipped", summary["text"])
        self.assertIn("⚠️ REFERRAL_MESSAGES line 1 has a {placeholder} other than {title} and {company}", summary["text"])
        self.assertEqual([b["text"] for row in sample["reply_markup"]["inline_keyboard"] for b in row],
                         ["Apply ↗", "Details", "🔗 Job link", "Referrals", "🎓 School", "📋 Ask"])

    def test_without_telegram_the_referral_secrets_are_ignored_not_printed(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        with mock.patch.dict(os.environ, CANARY, clear=True), mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(poller.main(["--check", "--config", str(self.config_path)]), 0)
        self.assertIn("[📋 Ask referral] Hi! Thanks for connecting", out.getvalue())  # the default messages
        for private in HIDDEN:
            self.assertNotIn(private, out.getvalue())

    def test_unreachable_board_fails_the_check(self):
        self.web.routes[GH_LIST] = poller.FetchError("HTTP 404", 404)
        self.assertEqual(self.check(), 1)
        self.assertIn("Acme (greenhouse/acme): HTTP 404", self.texts()[0])
        self.assertTrue(self.texts()[0].startswith("⚠️ targets.json validation failed:"))

    def test_main_check_works_without_telegram_credentials(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(poller.main(["--check", "--config", str(self.config_path)]), 0)
        self.assertIn("targets.json OK", out.getvalue())
        self.assertEqual(self.tg.sent, [])

    def write_previous(self, **overrides):
        path = self.dir / "previous.json"
        self.write_config(path=path, **overrides)
        return str(path)

    def test_compare_reports_what_the_change_added_and_removed(self):
        previous = self.write_previous(filters={**BASE_CONFIG["filters"], "role": ["engineer"]})
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend")]}
        self.web.routes[LEVER_LIST] = [lever_job("L1", "Senior Backend Developer")]
        self.assertEqual(self.check(previous=previous), 0)
        comparison = self.texts()[1]
        self.assertIn("+1 now match, -0 no longer match", comparison)
        self.assertIn("Senior Backend Developer", comparison)
        self.assertNotIn("Senior Software Engineer, Backend", comparison)

    def test_compare_names_boards_added_and_removed(self):
        previous = self.write_previous(companies=[ACME, {"name": "Old Co", "ats": "lever", "slug": "oldco"}])
        self.web.routes[GH_LIST] = {"jobs": []}
        self.assertEqual(self.check(previous=previous), 0)
        comparison = self.texts()[1]
        self.assertIn("the rules match the same roles", comparison)
        self.assertIn("➕ 2 boards added: Globex, Initech.", comparison)
        self.assertIn("➖ 1 board removed: Old Co.", comparison)

    def test_compare_shows_where_a_removed_role_matched_before(self):
        previous = self.write_previous(filters={**BASE_CONFIG["filters"], "places": ["toronto", "vaughan"]})
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend", location="Vaughan, ON")]}
        self.assertEqual(self.check(previous=previous), 0)
        comparison = self.texts()[1]
        self.assertIn("+0 now match, -1 no longer match", comparison)
        self.assertIn("Senior Software Engineer, Backend</a> · Acme · Vaughan ·", comparison)

    def test_compare_with_the_old_layout_lists_every_recent_match_once(self):
        previous = self.write_previous(filters={"role": ["engineer"], "exclude": ["sales"]})
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend", days=3),
                                             gh_job(2, "Staff Engineer, Old", days=40)]}
        self.check(previous=previous)
        backfill = self.texts()[1]
        self.assertTrue(backfill.startswith("🆕 New matching rules. 1 role posted in the last 14 days match now"))
        self.assertIn("Senior Software Engineer, Backend", backfill)
        self.assertNotIn("Staff Engineer, Old", backfill)

    def test_compare_without_a_readable_previous_file_says_so(self):
        self.check(previous=str(self.dir / "missing.json"))
        self.assertIn("No comparison", self.texts()[1])

    def test_a_failed_report_send_fails_the_check_so_it_can_be_rerun(self):
        self.tg.script = [(500, {})]
        self.assertEqual(self.check(), 1)

    def test_warnings_are_reported_but_never_block_polling(self):
        text = json.dumps({**copy.deepcopy(BASE_CONFIG), "typo": 1})[:-1] + ', "typo": 2}'  # unknown and duplicated
        self.config_path.write_text(text, encoding="utf-8")
        self.assertEqual(self.check(), 0)
        summary = self.texts()[0]
        self.assertIn("unknown key typo is ignored", summary)
        self.assertIn('duplicate key "typo"', summary)
        self.assertEqual(self.poll(), 0)

    def test_the_old_exclude_list_gets_an_explanation(self):
        self.write_config(filters={**BASE_CONFIG["filters"], "exclude": ["frontend"]})
        self.assertEqual(self.check(), 1)
        self.assertIn("filters.never", self.texts()[0])
        self.assertIn("scoring.penalties", self.texts()[0])

    def test_corpus_regressions_after_an_edit_are_reported(self):
        raw = real_raw()
        raw["companies"] = [ACME]
        raw["filters"]["role"] = [w for w in raw["filters"]["role"] if w not in ("development", "programmer")]
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(self.check(corpus_dir=poller.FIXTURES), 0)
        summary = self.texts()[0]
        self.assertIn("in the corpus now decided differently", summary)
        self.assertIn("Applications Development Senior Programmer Analyst", summary)

    def test_the_sample_alert_is_never_a_weaker_fit(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Sales Engineer")]}
        self.assertEqual(self.check(), 0)
        self.assertEqual(len(self.tg.sent), 1)  # just the summary: no 🧪 sample for a 📥 role

    def test_compare_needs_check(self):
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            poller.main(["--compare", "previous.json"])

    def test_audit_prints_the_funnel_and_sends_nothing(self):
        self.web.routes[GH_LIST] = {"jobs": [
            gh_job(1, "Senior Software Engineer, Backend", days=2), gh_job(2, "Software Engineer, Intern"),
            gh_job(3, "Data Analyst"), gh_job(4, "Senior Engineer", location="Calgary, Alberta, Canada")]}
        with mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(poller.run_audit(str(self.config_path), 30, now=NOW), 0)
        report = out.getvalue()
        for expected in ("1. TITLE GATE: 2 pass", "never", "no role word", "Calgary, Alberta, Canada",
                         "Software Engineer, Intern", "5. TIERS", "Senior Software Engineer, Backend"):
            self.assertIn(expected, report)
        self.assertEqual(self.tg.sent, [])
        self.assertFalse(self.state_path.exists())

    def test_dry_run_prints_matches_and_sends_nothing(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Software Engineer, Backend", days=2)]}
        self.web.routes[gh_detail(1)] = {"content": "Java"}
        with mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(poller.run_dry(str(self.config_path), 30, now=NOW), 0)
        self.assertIn("Senior Software Engineer, Backend", out.getvalue())
        self.assertIn("1 matches", out.getvalue())
        self.assertEqual(self.tg.sent, [])
        self.assertFalse(self.state_path.exists())


class CorpusTests(unittest.TestCase):
    """Real and future-employer titles and locations with the decision they must get: the guard against
    over-filtering when word lists change."""

    @classmethod
    def setUpClass(cls):
        cls.cfg = real_config()

    def test_the_corpus_agrees_with_the_shipped_config(self):
        self.assertEqual(poller.corpus_problems(self.cfg), [])
        titles = fixture("title_corpus.json")
        self.assertGreater(sum(e["expect"] == "match" for e in titles), 250)  # today's matches all stay matches

    def test_a_narrower_role_list_is_caught(self):
        raw = real_raw()
        raw["filters"]["role"] = [w for w in raw["filters"]["role"] if w not in ("development", "programmer", "technical staff")]
        problems = poller.corpus_problems(poller.build_config(raw))
        self.assertTrue(any("Applications Development Senior Programmer Analyst" in p for p in problems))
        self.assertTrue(any("Member of Technical Staff" in p for p in problems))


class TitleRuleTests(unittest.TestCase):
    def setUp(self):
        raw = copy.deepcopy(BASE_CONFIG)
        raw["filters"].update(role=["engineer", "engineering", "developer"], never=["intern", "entry level", "co op"])
        raw["scoring"]["penalties"] = {"-4": ["program manager"], "-3": ["manager", "frontend"], "-1": ["ii"], "2": ["payments"]}
        self.cfg = poller.build_config(raw)

    def judge(self, title):
        return poller.judge_title(self.cfg, title)

    def test_never_beats_senior(self):
        self.assertEqual(self.judge("Senior Software Engineer, Intern").reason, "never: intern")

    def test_junior_only_without_a_senior_word(self):
        self.assertEqual(self.judge("Software Engineer I").reason, "junior: i")
        self.assertTrue(self.judge("Senior Software Engineer I").ok)
        self.assertTrue(self.judge("Software Engineer I/II").ok)
        self.assertTrue(self.judge("Kernel I/O Engineer").ok)

    def test_spaces_and_hyphens_match_each_other(self):
        self.assertEqual(self.judge("Software Engineer, Entry-Level").reason, "never: entry level")
        self.assertEqual(self.judge("Co-op Software Developer").reason, "never: co op")

    def test_overlapping_penalties_count_once(self):
        verdict = self.judge("Engineering Program Manager")
        self.assertEqual((verdict.adjust, verdict.penalties), (-4, (("program manager", -4),)))

    def test_the_worst_penalty_is_not_masked_by_a_positive_one(self):
        verdict = self.judge("Senior Frontend Engineer, Payments")
        self.assertEqual((verdict.adjust, verdict.worst), (-1, -3))


class LocationRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = real_config()

    def test_confidence_decides_whether_a_role_may_ring(self):
        confirmed = ["Toronto, ON", "Remote (Canada)", "US / Canada", "Burlington, ON"]
        unconfirmed = ["Remote", "North America | Remote", "North America, United States (Remote)"]
        for location in confirmed:
            self.assertTrue(poller.judge_location(self.cfg, location).confirmed, location)
        for location in unconfirmed:
            self.assertFalse(poller.judge_location(self.cfg, location).confirmed, location)

    def test_lookalikes_stay_out(self):
        for location in ("Burlington, MA", "Aurora, CO", "Milton Keynes, UK", "New York, NY", "Remote - OR", "ON-SITE, Austin",
                         "Mexico City | North America", "Remote | US-Remote", "Waterloo, ON", "Calgary, Canada"):
            self.assertIsNone(poller.judge_location(self.cfg, location), location)

    def test_country_codes_are_case_sensitive(self):
        self.assertEqual(poller.judge_location(self.cfg, "Ontario, CAN").label, "Canada")  # Anthropic's style
        self.assertEqual(poller.judge_location(self.cfg, "Remote, ON").label, "Remote · Ontario")
        for location in ("Alberta, CAN", "Remote - can relocate", "Cancun, Mexico"):
            self.assertIsNone(poller.judge_location(self.cfg, location), location)

    def test_a_province_list_counts_only_with_ontario(self):
        where = poller.judge_location(self.cfg, "British Columbia, Ontario, Alberta, Nova Scotia, New Brunswick")
        self.assertEqual((where.kind, where.label), ("home", "Ontario"))  # Hootsuite's style
        self.assertIsNone(poller.judge_location(self.cfg, "Ontario, California"))  # more in location_corpus.json

    def test_the_best_element_wins(self):
        where = poller.judge_location(self.cfg, "Remote (United States) | Toronto, Canada")
        self.assertEqual((where.kind, where.label), ("place", "Toronto"))


class TierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = real_config()

    def scored(self, title, description="", where=TORONTO, priority=False):
        job = make_job(title=title, description=description, where=where, priority=priority)
        poller.score_job(self.cfg, job)
        return job

    def test_a_support_engineer_role_alerts_with_priority_or_skills_but_is_never_hot(self):
        title = "AI Support Engineer - Toronto"
        self.assertEqual(self.scored(title).tier, poller.DIGEST)
        self.assertEqual(self.scored(title, priority=True).tier, poller.ALERT)
        self.assertEqual(self.scored(title, "Java Spring Kafka payments ledger", priority=True).tier, poller.ALERT)

    def test_a_strong_test_engineer_role_is_silent_not_hot(self):
        job = self.scored("Senior Software Engineer in Test", "Java, Kafka and payments", priority=True)
        self.assertGreaterEqual(job.score, self.cfg.hot_score)
        self.assertEqual(job.tier, poller.ALERT)  # a -2 penalty never rings

    def test_a_small_penalty_does_not_stop_a_strong_role_from_ringing(self):
        job = self.scored("Senior Software Engineer II, Payments", "Java and Kafka", priority=True)
        self.assertEqual((job.penalties, job.tier), ((("ii", -1),), poller.HOT))

    def test_an_uncertain_location_never_rings(self):
        bare = poller.Where("remote", "Remote (country not stated)")
        self.assertEqual(self.scored("Staff Software Engineer", "Java, Kafka and payments", where=bare).tier, poller.ALERT)

    def test_a_negative_score_waits_for_the_check_in(self):
        job = self.scored("Senior iOS Engineer")
        self.assertLess(job.score, 0)
        self.assertEqual(job.tier, poller.DIGEST)


class PendingDigestTests(PollerTestCase):
    def test_waiting_entries_without_a_posting_date_sort_by_when_they_were_queued(self):
        entries = {"old": {"queued": "2026-11-01"}, "new": {"queued": "2026-12-01"}, "dated": {"posted": "2026-11-20T00:00:00+00:00"}}
        order = sorted(entries, key=lambda k: -poller._posted_ts(entries[k]))
        self.assertEqual(order, ["new", "dated", "old"])

    """Weaker fits are remembered at once and arrive together in the daily check-in."""

    def setUp(self):
        super().setUp()
        self.write_config(companies=[ACME])
        self.seed()

    def pending(self):
        return self.board()["pending"]

    def test_a_weaker_fit_is_queued_quietly(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(50, "Senior Sales Engineer")]}
        self.poll()
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(list(self.pending()), ["50"])
        self.assertIn("50", self.board()["jobs"])

    def test_the_check_in_sends_the_queue_once(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(50, "Senior Sales Engineer")]}
        self.poll()
        self.poll(NOW + timedelta(days=1))  # 10:00 next day, after the 08:00 check-in hour
        [message] = self.texts()
        self.assertIn("📥 1 weaker match since the last check-in, newest first:", message)
        self.assertIn("Senior Sales Engineer</a> · Acme · Toronto", message)
        self.assertIs(self.tg.sent[0]["disable_notification"], True)
        self.assertEqual(self.pending(), {})
        self.poll(NOW + timedelta(days=1, hours=1))
        self.assertEqual(len(self.tg.sent), 1)

    def test_a_failed_check_in_keeps_the_queue(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(50, "Senior Sales Engineer")]}
        self.poll()
        self.tg.script = [(500, {})]
        self.poll(NOW + timedelta(days=1))
        self.assertIn("50", self.pending())
        self.assertEqual(self.state()["heartbeat"], "2026-12-01")
        self.poll(NOW + timedelta(days=1, hours=1))  # still due: sent now
        self.assertIn("Senior Sales Engineer", self.texts()[-1])
        self.assertEqual(self.pending(), {})

    def test_the_queue_survives_a_fatal_telegram_error_in_the_same_run(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(50, "Senior Sales Engineer"), gh_job(51, "Senior Software Engineer")]}
        self.tg.script = [(401, {"description": "Unauthorized"})]
        with self.assertRaises(poller.TelegramFatal):
            self.poll()
        self.assertIn("50", self.pending())
        self.assertNotIn("51", self.board()["jobs"])  # its alert was never accepted

    def test_closed_roles_leave_the_queue_and_the_queue_is_capped(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(50, "Senior Sales Engineer", days=3), gh_job(51, "Lead Sales Engineer", days=1),
                                             gh_job(52, "Staff Sales Engineer", days=2)]}
        with mock.patch.object(poller, "PENDING_MAX", 2):
            self.poll()
        self.assertEqual(set(self.pending()), {"51", "52"})  # the two newest
        self.web.routes[GH_LIST] = {"jobs": [gh_job(52, "Staff Sales Engineer", days=2)]}
        self.poll()
        self.assertEqual(set(self.pending()), {"52"})

    def test_one_posting_in_two_places_alerts_once(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(60, "Senior Software Engineer", location="Toronto"),
                                             gh_job(61, "Senior Software Engineer", location="Remote")]}
        self.web.routes[gh_detail(60)] = self.web.routes[gh_detail(61)] = {"content": "Same text"}
        self.web.routes[GH_OFFICES] = {"offices": []}  # "Remote" names no place, so the offices are looked up
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("📍 Toronto", self.texts()[0])
        self.assertTrue({"60", "61"} <= set(self.board()["jobs"]))

    def test_a_long_queue_is_split_under_the_message_limit(self):
        self.web.routes[GH_LIST] = {"jobs": [gh_job(100 + i, f"Senior Sales Engineer {i} " + "x" * 60) for i in range(80)]}
        self.poll()
        self.poll(NOW + timedelta(days=1))
        self.assertGreater(len(self.tg.sent), 1)
        self.assertTrue(all(len(t) <= poller.TELEGRAM_LIMIT for t in self.texts()))
        self.assertEqual(self.pending(), {})


class BoardContractTests(PollerTestCase):
    """For each job board: real API samples parse completely, and a board that stops answering properly is
    reported instead of being read as 'no jobs, no news'."""

    def fresh(self, ats):
        """A new state file, a config with just this board, and the board seeded with its real sample."""
        spec = BOARDS[ats]
        self.state_path = self.dir / f"state-{ats}.json"
        self.write_config(companies=[spec["company"]])
        self.web.routes[spec["url"]] = board_payload(spec)
        self.seed()
        return spec

    def test_real_samples_parse_into_complete_postings(self):
        for ats, spec in BOARDS.items():
            with self.subTest(ats=ats):
                payload = board_payload(spec)
                self.web.routes[spec["url"]] = payload
                jobs = poller.fetch_board(spec["company"])
                listed = [p for p in postings_of(spec, payload) if p.get("isListed") is not False]
                self.assertGreater(len(jobs), 0)
                self.assertEqual(len(jobs), len(listed))
                for job in jobs:
                    self.assertTrue(job.id and job.title and job.location, job)
                    self.assertTrue(poller.is_http_url(job.apply_url) and poller.is_http_url(job.details_url), job)
                    self.assertIsNotNone(job.posted_at, job)
                    if ats not in ("greenhouse", "workday"):  # their descriptions come from a separate request
                        self.assertTrue(job.description, job)

    def test_a_changed_api_shape_is_an_error_not_an_empty_board(self):
        for ats, spec in BOARDS.items():
            for change, payload in drifted_payloads(spec).items():
                with self.subTest(ats=ats, change=change):
                    self.web.routes[spec["url"]] = payload
                    with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                        poller.fetch_board(spec["company"])

    def test_a_genuinely_empty_board_is_not_an_error(self):
        for ats, spec in BOARDS.items():
            with self.subTest(ats=ats):
                self.web.routes[spec["url"]] = board_payload(spec, [])
                self.assertEqual(poller.fetch_board(spec["company"]), [])

    def test_a_new_posting_is_noticed(self):
        for ats, spec in BOARDS.items():
            with self.subTest(ats=ats):
                self.fresh(ats)
                postings = postings_of(spec, board_payload(spec))
                self.web.routes[spec["url"]] = board_payload(spec, [*postings, NEW_POSTING[ats](postings[0])])
                self.poll()
                self.assertEqual(len(self.tg.sent), 1)
                self.assertIn("Senior Software Engineer, Backend", self.tg.sent[0]["text"])
                self.assertEqual(self.tg.sent[0]["reply_markup"]["inline_keyboard"][0][0]["text"], "Apply ↗")

    def test_a_board_that_goes_empty_warns_once(self):
        for ats, spec in BOARDS.items():
            with self.subTest(ats=ats):
                self.fresh(ats)
                self.web.routes[spec["url"]] = board_payload(spec, [])
                self.poll()
                self.poll()
                self.assertEqual(len(self.tg.sent), 1)
                self.assertIn("returned 0 jobs", self.tg.sent[0]["text"])

    def test_a_changed_api_shape_alerts_after_three_runs(self):
        for ats, spec in BOARDS.items():
            for change, payload in drifted_payloads(spec).items():
                with self.subTest(ats=ats, change=change):
                    self.fresh(ats)
                    seen = self.state()["boards"][f"{ats}/{spec['company']['slug']}"]["jobs"]
                    self.web.routes[spec["url"]] = payload
                    self.poll()
                    self.poll()
                    self.assertEqual(self.tg.sent, [])
                    self.poll()
                    self.assertEqual(len(self.tg.sent), 1)
                    self.assertIn("failed 3 runs in a row: unexpected payload", self.tg.sent[0]["text"])
                    self.assertEqual(self.state()["boards"][f"{ats}/{spec['company']['slug']}"]["jobs"], seen)

    def test_http_errors_alert_after_three_runs(self):
        for ats in BOARDS:
            for status in (404, 500):
                with self.subTest(ats=ats, status=status):
                    spec = self.fresh(ats)
                    self.web.routes[spec["url"]] = poller.FetchError(f"HTTP {status}", status)
                    for _ in range(3):
                        self.poll()
                    self.assertEqual(len(self.tg.sent), 1)
                    self.assertIn(f"HTTP {status}", self.tg.sent[0]["text"])

    def test_greenhouse_office_and_description_samples(self):
        self.web.routes[GH_OFFICES] = fixture("greenhouse_offices.json")
        offices = poller.greenhouse_offices("acme")
        self.assertTrue(offices)
        self.assertTrue(all(names and all(names) for names in offices.values()))
        self.web.routes[GH_OFFICES] = {"locations": []}  # the API changed: undecided, not "no offices"
        self.assertIsNone(poller.greenhouse_offices("acme"))
        self.web.routes[GH_OFFICES] = []
        self.assertIsNone(poller.greenhouse_offices("acme"))

        detail = fixture("greenhouse_job_detail.json")
        self.web.routes[gh_detail(7)] = detail
        text = poller.greenhouse_description("acme", 7)
        self.assertTrue(text)
        self.assertNotIn("<", text)  # the escaped HTML was unescaped and stripped


class HttpTests(unittest.TestCase):
    URL = "https://example.test/jobs"

    class Response:
        def __init__(self, body=b"{}", status=200, headers=None):
            self.body, self.status, self.headers = body, status, headers or {}

        def read(self, size=-1):
            return self.body if size < 0 else self.body[:size]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def setUp(self):
        self.sleep = no_sleep(self)

    def http_error(self, code):
        return urllib.error.HTTPError(self.URL, code, "x", {}, io.BytesIO(b'{"description": "nope"}'))

    def test_retries_once_after_a_server_error(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.http_error(503), self.Response(b'{"ok": 1}')]) as urlopen:
            self.assertEqual(REAL_HTTP_JSON(self.URL), {"ok": 1})
        self.assertEqual(urlopen.call_count, 2)
        self.sleep.assert_called_once_with(2)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), poller.USER_AGENT)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 12)

    def test_a_link_with_non_ascii_characters_is_percent_encoded(self):
        with mock.patch("urllib.request.urlopen", return_value=self.Response(b'{"ok": 1}')) as urlopen:
            REAL_HTTP_JSON("https://careers.adobe.com/us/en/job/R1/Senior-Engineer-—-AI?a=b%20c&d=é")
        self.assertEqual(urlopen.call_args.args[0].full_url,
                         "https://careers.adobe.com/us/en/job/R1/Senior-Engineer-%E2%80%94-AI?a=b%20c&d=%C3%A9")

    def test_asks_for_gzip_and_decompresses_it(self):
        body = gzip.compress('{"jobs": ["é"]}'.encode("utf-8"))
        response = self.Response(body, headers={"Content-Encoding": "gzip"})
        with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
            self.assertEqual(REAL_HTTP_JSON(self.URL), {"jobs": ["é"]})
        self.assertEqual(urlopen.call_args.args[0].get_header("Accept-encoding"), "gzip")
        with mock.patch("urllib.request.urlopen",
                        return_value=self.Response(b"not gzip at all", headers={"Content-Encoding": "gzip"})):
            with self.assertRaises(poller.FetchError):
                REAL_HTTP_JSON(self.URL)

    def test_a_response_over_the_size_cap_is_an_error_even_when_gzip_hides_it(self):
        with mock.patch.object(poller, "HTTP_MAX_BYTES", 1000):
            with mock.patch("urllib.request.urlopen", return_value=self.Response(b"x" * 2000)):
                with self.assertRaisesRegex(poller.FetchError, "over 0 MB"):
                    poller.http_bytes(self.URL)
            bomb = self.Response(gzip.compress(b"0" * 100_000), headers={"Content-Encoding": "gzip"})  # tiny on the wire
            with mock.patch("urllib.request.urlopen", return_value=bomb):
                with self.assertRaisesRegex(poller.FetchError, "over 0 MB"):
                    poller.http_bytes(self.URL)
        cut = self.Response(gzip.compress(b'{"a": 1}' * 50)[:20], headers={"Content-Encoding": "gzip"})
        with mock.patch("urllib.request.urlopen", return_value=cut):
            with self.assertRaises(poller.FetchError):  # a gzip stream cut short is not a smaller document
                poller.http_bytes(self.URL)

    def test_client_errors_are_not_retried(self):
        with mock.patch("urllib.request.urlopen", side_effect=self.http_error(404)) as urlopen:
            with self.assertRaises(poller.FetchError) as caught:
                REAL_HTTP_JSON(self.URL)
        self.assertEqual((caught.exception.status, urlopen.call_count), (404, 1))

    def test_timeouts_and_bad_json_become_fetch_errors(self):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("slow")) as urlopen:
            with self.assertRaisesRegex(poller.FetchError, "TimeoutError"):
                REAL_HTTP_JSON(self.URL)
        self.assertEqual(urlopen.call_count, 2)
        with mock.patch("urllib.request.urlopen", return_value=self.Response(b"<html>")):
            with self.assertRaisesRegex(poller.FetchError, "bad JSON"):
                REAL_HTTP_JSON(self.URL)

    def test_requests_to_one_host_are_spaced_out(self):
        with mock.patch.object(poller, "http_json", return_value={}), \
                mock.patch.object(poller.time, "monotonic", side_effect=[100.0, 100.1, 101.5]):
            poller._host_ready.clear()
            poller.get_json("https://spaced.test/a")
            self.sleep.assert_not_called()
            poller.get_json("https://spaced.test/b")  # 0.1 s after the first: wait out the rest of the gap
            self.assertAlmostEqual(self.sleep.call_args.args[0], poller.HOST_GAP - 0.1)
            self.sleep.reset_mock()
            poller.get_json("https://spaced.test/c")  # well past the gap: no wait
            self.sleep.assert_not_called()

    def test_posts_json_with_extra_headers_but_keeps_our_user_agent(self):
        with mock.patch("urllib.request.urlopen", return_value=self.Response(b'{"ok": 1}')) as urlopen:
            self.assertEqual(REAL_HTTP_JSON(self.URL, {"a": 1}, {"Origin": "https://x.test", "User-Agent": "Mozilla"}), {"ok": 1})
        request = urlopen.call_args.args[0]
        self.assertEqual((request.get_method(), json.loads(request.data)), ("POST", {"a": 1}))
        self.assertEqual(request.get_header("User-agent"), poller.USER_AGENT)
        self.assertEqual(request.get_header("Origin"), "https://x.test")
        self.assertEqual(request.get_header("Content-type"), "application/json")

    def test_a_visitor_check_is_passed_with_the_cookies_it_sets_on_kept_hosts_only(self):
        seen = []

        class Site(urllib.request.BaseHandler):  # stands in for the network: 429 plus a cookie until the cookie comes back
            handler_order = 100  # before urllib's own HTTPS handler: nothing leaves the machine
            def https_open(self, request):
                seen.append((request.host, request.get_header("Cookie")))
                ok = request.get_header("Cookie") == "visitor=1"
                headers = email.message.Message()
                if not ok:
                    headers["Set-Cookie"] = "visitor=1; Path=/"
                response = urllib.response.addinfourl(io.BytesIO(b'{"ok": 1}' if ok else b"limit"), headers,
                                                      request.full_url, 200 if ok else 429)
                response.msg = "OK" if ok else "Too Many Requests"
                return response
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), Site())
        with mock.patch.object(poller, "_cookie_opener", opener), mock.patch.object(poller, "_cookie_hosts", set()), \
                mock.patch("urllib.request.urlopen", side_effect=self.http_error(429)) as plain:
            with self.assertRaises(poller.FetchError):
                REAL_HTTP_JSON("https://careers.example.test/api")  # not kept: no cookies, a 429 is final
            poller.keep_cookies("Careers.Example.test")
            with self.assertRaises(poller.FetchError):  # refused, but its cookie is kept...
                REAL_HTTP_JSON("https://careers.example.test/api")
            self.assertEqual(REAL_HTTP_JSON("https://careers.example.test/api"), {"ok": 1})  # ...so the retry works
            self.assertEqual(REAL_HTTP_JSON("https://careers.example.test/api"), {"ok": 1})  # the jar lasts the run
        self.assertEqual(plain.call_count, 1)
        self.assertEqual(seen, [("careers.example.test", None), ("careers.example.test", "visitor=1"),
                                ("careers.example.test", "visitor=1")])

    def test_which_failures_are_worth_trying_again(self):
        import socket
        gai = lambda code: urllib.error.URLError(socket.gaierror(code, "dns"))
        cases = {"timeout": (OSError("timed out"), True), "reset": (ConnectionResetError("reset"), True),
                 "no such host": (gai(socket.EAI_NONAME), False), "resolver hiccup": (gai(socket.EAI_AGAIN), True),
                 "HTTP 503": (self.http_error(503), True), "HTTP 429": (self.http_error(429), True),
                 "HTTP 404": (self.http_error(404), False)}
        for name, (error, transient) in cases.items():
            with self.subTest(case=name), mock.patch("urllib.request.urlopen", side_effect=error):
                with self.assertRaises(poller.FetchError) as caught:
                    REAL_HTTP_JSON(self.URL)
                self.assertEqual(caught.exception.transient, transient)

    def test_too_many_requests_is_not_retried(self):
        with mock.patch("urllib.request.urlopen", side_effect=self.http_error(429)) as urlopen:
            with self.assertRaises(poller.FetchError) as caught:
                REAL_HTTP_JSON(self.URL)
        self.assertEqual((caught.exception.status, urlopen.call_count), (429, 1))

    def test_all_workday_hosts_share_one_pace(self):
        with mock.patch.object(poller, "http_json", return_value={}), \
                mock.patch.object(poller.time, "monotonic", side_effect=[100.0, 100.2]):
            poller._host_ready.clear()
            poller.get_json("https://td.wd3.myworkdayjobs.com/wday/cxs/td/TD/jobs", {})
            poller.get_json("https://cibc.wd3.myworkdayjobs.com/wday/cxs/cibc/search/jobs", {})
        self.assertAlmostEqual(self.sleep.call_args.args[0], poller.WORKDAY_GAP - 0.2)

    def test_a_refused_workday_request_is_retried_after_a_pause(self):
        refused = poller.FetchError("HTTP 429", 429)
        with mock.patch.object(poller, "http_json", side_effect=[refused, {"ok": 1}]) as http:
            poller._host_ready.clear()
            self.assertEqual(poller.get_json("https://td.wd3.myworkdayjobs.com/wday/cxs/td/TD/jobs", {}), {"ok": 1})
        self.assertEqual(http.call_count, 2)
        self.assertIn(mock.call(poller.WORKDAY_RETRY_WAITS[0]), self.sleep.call_args_list)
        with mock.patch.object(poller, "http_json", side_effect=refused) as http:  # elsewhere a 429 is final
            with self.assertRaises(poller.FetchError):
                poller.get_json("https://boards-api.greenhouse.io/v1/boards/acme/jobs")
        self.assertEqual(http.call_count, 1)

    def test_telegram_post_sends_json_and_parses_error_bodies(self):
        with mock.patch("urllib.request.urlopen", return_value=self.Response(b'{"ok": true}')) as urlopen:
            self.assertEqual(REAL_TELEGRAM_POST("T0KEN", {"chat_id": "1", "text": "hi"}), (200, {"ok": True}))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.telegram.org/botT0KEN/sendMessage")
        self.assertEqual(json.loads(request.data), {"chat_id": "1", "text": "hi"})
        self.assertEqual(request.get_header("Content-type"), "application/json")
        with mock.patch("urllib.request.urlopen", side_effect=self.http_error(429)):
            self.assertEqual(REAL_TELEGRAM_POST("T", {}), (429, {"description": "nope"}))
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            self.assertEqual(REAL_TELEGRAM_POST("T", {})[0], 0)
        with mock.patch("urllib.request.urlopen", side_effect=http.client.IncompleteRead(b"")):
            self.assertEqual(REAL_TELEGRAM_POST("T", {})[0], 0)


class FormattingTests(unittest.TestCase):
    def test_day_dated_postings_say_which_day(self):
        day = lambda days: toronto_day(2026, 12, 1) - timedelta(days=days)  # NOW is 10:00 in Toronto
        self.assertEqual([poller.format_age(day(d), NOW, day_only=True) for d in (0, 1, 3)], ["today", "yesterday", "3 d ago"])
        self.assertEqual([poller.short_age(day(d), NOW, day_only=True) for d in (0, 3)], ["today", "3d"])
        self.assertEqual(poller.format_age(day(0), NOW), "10 h ago")  # without day_only, a day reads as hours
        job = make_job(posted_at=day(1), day_only=True, title_only=True, tier=poller.ALERT, score=2)
        text, _ = poller.format_alert(real_config(), job, NOW)
        self.assertIn("🕒 posted yesterday", text)
        self.assertIn("fit 2 (title only)", text)

    def test_age_wording(self):
        cases = [(timedelta(seconds=30), "just now"), (timedelta(minutes=25), "25 min ago"),
                 (timedelta(hours=5), "5 h ago"), (timedelta(days=3), "3 d ago")]
        for delta, expected in cases:
            self.assertEqual(poller.format_age(NOW - delta, NOW), expected)
        self.assertEqual(poller.format_age(None, NOW), "")
        self.assertEqual(poller.short_age(NOW - timedelta(days=3), NOW), "3d")
        self.assertEqual(poller.short_age(None, NOW), "?")

    def test_location_label_says_why_it_matched(self):
        cfg = real_config()
        cases = {"Toronto, ON | Remote": "Toronto", "Remote (Canada)": "Remote · Canada", "Canada": "Canada",
                 "Remote": "Remote (country not stated)", "Remote, ON": "Remote · Ontario",
                 "North America | Remote": "Remote · North America", "Remote (United States | Canada)": "Remote · Canada",
                 "Greater Toronto Area": "Greater Toronto", "Oakville, Ontario - Canada": "Oakville"}
        for location, label in cases.items():
            self.assertEqual(poller.judge_location(cfg, location).label, label, location)

    def test_buttons_drop_missing_or_non_http_urls(self):
        cfg = real_config()
        job = make_job(company="A&B Co", apply_url="", details_url="javascript:alert(1)")
        rows = poller.alert_buttons(cfg, job)
        self.assertEqual(labels(rows), [["Referrals"], ["📋 Ask referral", "📋 Recruiter"]])
        self.assertIn("keywords=A%26B%20Co", rows[0][0]["url"])
        job.apply_url = job.details_url = "https://x.test/1"
        self.assertEqual(labels(poller.alert_buttons(cfg, job)),
                         [["Apply ↗", "🔗 Job link"], ["Referrals"], ["📋 Ask referral", "📋 Recruiter"]])

    def test_long_messages_are_split_under_telegram_limit(self):
        lines = [f"• line {i} " + "x" * 90 for i in range(200)]
        messages = poller.chunk_message("header", lines)
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(m) <= poller.TELEGRAM_LIMIT for m in messages))
        self.assertEqual("\n".join(messages).split("\n"), ["header", *lines])
        self.assertEqual(poller.chunk_message("only header", []), ["only header"])

    def test_digest_links_escape_quotes(self):
        job = make_job(title='Say "hi" <now>', apply_url='https://x.test/?a="b"&c=d')
        [line] = poller.digest_lines([poller.snapshot(job)], NOW)
        self.assertIn('href="https://x.test/?a=&quot;b&quot;&amp;c=d"', line)
        self.assertIn('Say "hi" &lt;now&gt;', line)


class ReferralTests(unittest.TestCase):
    """Saved LinkedIn searches and copy-to-clipboard messages on each alert, set by two optional Actions secrets."""

    def setUp(self):
        self.cfg = real_config()

    def settings(self, searches="", messages=""):
        return poller.referral_settings({"LINKEDIN_SEARCHES": searches, "REFERRAL_MESSAGES": messages})

    def query(self, link):
        return urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)

    def keywords(self, link):
        return self.query(link)["keywords"]

    def test_unset_secrets_give_nothing_and_the_config_keeps_its_default_messages(self):
        self.assertEqual(poller.referral_settings({}), ([], [], []))
        self.assertEqual(self.settings(" \n\n", "\n \n"), ([], [], []))  # a blank secret is unset
        self.assertEqual((self.cfg.linkedin_searches, self.cfg.referral_messages), ([], list(poller.DEFAULT_MESSAGES)))

    def test_lines_are_label_then_content(self):
        searches, messages, warnings = self.settings(
            searches=f"🎓 School | {SEARCH_SCHOOL}\n\n  {SEARCH_RECRUITERS}  \n💼 Past | {SEARCH_SCHOOL}",
            messages="📋 Ask | Hi {title} at {company} | really\nBare {title}")
        self.assertEqual([label for label, _ in searches], ["🎓 School", "🔎 LinkedIn", "💼 Past"])
        self.assertEqual(searches[1][1], SEARCH_RECRUITERS)  # stripped, and a line without a label is still a button
        self.assertEqual(messages, [("📋 Ask", "Hi {title} at {company} | really"), ("📋 Copy message", "Bare {title}")])
        self.assertEqual(warnings, [])

    def test_links_that_are_not_https_linkedin_are_skipped_and_never_quoted(self):
        searches, _, warnings = self.settings(searches="\n".join([
            "ok | https://www.linkedin.com/in/x", "plain | http://www.linkedin.com/x",
            "sneaky | https://linkedin.com.evil.test/x", "broken | https://[nope", "bare words"]))
        self.assertEqual([label for label, _ in searches], ["ok"])
        self.assertEqual(warnings, [f"LINKEDIN_SEARCHES line {n} is not an https://…linkedin.com link: skipped"
                                    for n in (2, 3, 4, 5)])

    def test_message_warnings_name_the_line_not_the_text(self):
        _, messages, warnings = self.settings(messages="📋 A | Hi {titel} at {company}\n📋 B | " + "x" * 230 + " {title}")
        self.assertEqual(len(messages), 2)  # still used: a warning, not a rejection
        self.assertEqual(warnings, ["REFERRAL_MESSAGES line 1 has a {placeholder} other than {title} and {company}",
                                    "REFERRAL_MESSAGES line 2 leaves 25 of 256 characters for the title and company: shorten it"])

    def test_a_label_with_nothing_after_it_is_reported_not_dropped_silently(self):
        searches, messages, warnings = self.settings(searches="🎓 School |\n|", messages="📋 Ask |\n\n")
        self.assertEqual((searches, messages), ([], []))
        self.assertEqual(warnings, ["LINKEDIN_SEARCHES line 1 is not an https://…linkedin.com link: skipped",
                                    "LINKEDIN_SEARCHES line 2 is not an https://…linkedin.com link: skipped",
                                    "REFERRAL_MESSAGES line 1 has a label but no message: skipped"])

    def test_the_secrets_are_read_only_for_a_run_that_sends_to_telegram(self):
        path = str(ROOT / "targets.json")
        with mock.patch.dict(os.environ, CANARY):
            ignored, read = poller.load_config(path), poller.load_config(path, private=True)
        self.assertEqual((ignored.linkedin_searches, ignored.referral_messages), ([], list(poller.DEFAULT_MESSAGES)))
        self.assertEqual([label for label, _ in read.linkedin_searches], ["🎓 Hidden School"])
        self.assertEqual([label for label, _ in read.referral_messages], ["📋 Private"])

    def test_search_keeps_every_filter_and_sets_the_keywords(self):
        link = poller.linkedin_search(SEARCH_SCHOOL, "A&B Co")
        self.assertTrue(link.startswith("https://www.linkedin.com/search/results/people/?keywords=A%26B%20Co&"))
        self.assertEqual(self.query(link),
                         {"keywords": ["A&B Co"], "origin": ["FACETED_SEARCH"], "geoUrn": ['["99"]'], "schoolFilter": ['["1"]']})

    def test_a_placeholder_in_the_search_words_becomes_the_company(self):
        link = poller.linkedin_search(SEARCH_RECRUITERS, 'Goldman "Sachs"')
        self.assertEqual(self.keywords(link), ['"Goldman Sachs" AND (recruiter OR "talent acquisition")'])
        self.assertIn("geoUrn=%5B%2299%22%5D", link)

    def test_search_words_without_a_placeholder_are_replaced(self):
        link = poller.linkedin_search("https://www.linkedin.com/school/example/people/?keywords=old&x=1", "Acme")
        self.assertEqual(urllib.parse.urlsplit(link).path, "/school/example/people/")
        self.assertEqual(self.keywords(link), ["Acme"])
        self.assertEqual(poller.linkedin_search("https://www.linkedin.com/school/example/people/", "Acme"),
                         "https://www.linkedin.com/school/example/people/?keywords=Acme")

    def test_message_fills_the_title_and_company_and_keeps_other_braces(self):
        job = make_job(company="Acme", title="Senior   Engineer")
        self.assertEqual(poller.fill_message("Hi {title} at {company}; {title}! {there} {", job),
                         "Hi Senior Engineer at Acme; Senior Engineer! {there} {")

    def test_a_long_title_is_shortened_so_the_message_fits(self):
        template = poller.DEFAULT_MESSAGES[0][1]
        job = make_job(company="TD", title="Senior Java Developer, TD Securities")
        self.assertIn("for Senior Java Developer, TD Securities at TD.", poller.fill_message(template, job))
        job.title = "Staff Platform Engineer, " + "Reliability " * 30
        self.assertIn("for Staff Platform Engineer at TD.", poller.fill_message(template, job))  # cut at the first ", "
        job.title = "Principal Engineer " * 40
        message = poller.fill_message(template, job)
        self.assertLessEqual(len(message), poller.COPY_LIMIT)
        self.assertIn("…", message)
        self.assertTrue(message.endswith("Thanks!"))  # the title gives way, not the end of the message

    def test_lengths_are_counted_the_way_telegram_may_count_them(self):
        self.assertEqual(poller.utf16_len("a👋é"), 4)  # an emoji is two UTF-16 units
        self.assertIsNone(poller.copy_button("📋", "👋" * 129))  # 129 characters, 258 units
        self.assertEqual(poller.copy_button("📋", "👋" * 128)["copy_text"]["text"], "👋" * 128)
        job = make_job(company="TD", title="Senior Java Developer 🚀 " + "Platform " * 40)
        message = poller.fill_message("👋 Hi! I'm applying for {title} at {company}. Thanks! 🙏", job)
        self.assertLessEqual(poller.utf16_len(message), poller.COPY_LIMIT)  # the emoji in the template are counted too
        self.assertNotIn("🚀", message)
        self.assertTrue(message.endswith("Thanks! 🙏"))

    def test_titles_are_cut_at_the_first_separator_or_at_a_word(self):
        cases = {"Staff Engineer (Hybrid) - Toronto": "Staff Engineer", "Engineer | Payments": "Engineer",
                 "Engineer - Payments, Core": "Engineer", "Engineer, Payments": "Engineer"}
        for title, expected in cases.items():
            self.assertEqual(poller.short_title(title, 15), expected, title)
        for room, expected in ((20, "Distributed Systems…"), (15, "Distributed…"), (12, "Distributed…"), (5, "…")):
            self.assertEqual(poller.short_title("Distributed Systems Engineer", room), expected, room)  # no room for a word
        self.assertEqual(poller.short_title("Engineer", 100), "Engineer")

    def test_copy_buttons_hold_one_to_256_characters(self):
        self.assertEqual(poller.copy_button("📋", "x" * 256), {"text": "📋", "copy_text": {"text": "x" * 256}})
        self.assertEqual([poller.copy_button("📋", text) for text in ("", "x" * 257)], [None, None])
        job = make_job(company="A Company With A Very Long Name " * 8, apply_url="https://x.test/1")
        copies = [b["text"] for row in poller.alert_buttons(self.cfg, job) for b in row if "copy_text" in b]
        self.assertEqual(copies, ["🔗 Job link"])  # a message that can't fit is left out, never cut short

    def test_alert_keyboard_has_the_job_the_people_and_the_messages(self):
        self.cfg.linkedin_searches = [("🎓 School", SEARCH_SCHOOL), ("💼 Past", SEARCH_SCHOOL.replace("school", "past")),
                                      ("🧑‍💼 Recruiters", SEARCH_RECRUITERS)]
        job = make_job(apply_url="https://x.test/1/apply", details_url="https://x.test/1")
        rows = poller.alert_buttons(self.cfg, job)
        self.assertEqual(labels(rows), [["Apply ↗", "Details", "🔗 Job link"], ["Referrals", "🎓 School"],
                                        ["💼 Past", "🧑‍💼 Recruiters"], ["📋 Ask referral", "📋 Recruiter"]])
        self.assertEqual(self.keywords(rows[2][1]["url"]), ['"Acme" AND (recruiter OR "talent acquisition")'])

    def test_buttons_have_the_shape_telegram_accepts(self):
        job = make_job(apply_url="https://x.test/1/apply", details_url="https://x.test/1")
        buttons = [button for row in poller.alert_buttons(self.cfg, job) for button in row]
        for button in buttons:
            self.assertIn(set(button), ({"text", "url"}, {"text", "copy_text"}))
        copies = [button["copy_text"] for button in buttons if "copy_text" in button]
        self.assertEqual(len(copies), 3)  # the job link and the two messages
        for copy in copies:
            self.assertEqual(set(copy), {"text"})
            self.assertTrue(1 <= len(copy["text"]) <= 256)  # the Bot API's copy button limit

    def test_a_job_link_too_long_to_copy_gets_no_copy_button(self):
        long_link = "https://x.test/" + "a" * 300
        rows = poller.alert_buttons(self.cfg, make_job(apply_url="https://x.test/apply", details_url=long_link))
        self.assertEqual(labels(rows[:1]), [["Apply ↗", "Details"]])  # the link buttons still open it

    def test_without_telegram_every_button_is_printed(self):
        job = make_job(apply_url="https://x.test/1/apply", details_url="https://x.test/1", title="Engineer")
        with mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(poller.Notifier().send("<b>hello</b>", poller.alert_buttons(self.cfg, job)), poller.SENT)
        printed = out.getvalue()
        for expected in ("[telegram] hello", "[Apply ↗] https://x.test/1/apply", "[Details] https://x.test/1",
                         "[🔗 Job link] https://x.test/1", "[Referrals] https://www.linkedin.com/",
                         "[📋 Recruiter] Hi! I've just applied for Engineer at Acme."):
            self.assertIn(expected, printed)


class WorkdayConfigTests(PollerTestCase):
    def test_a_slug_or_a_pasted_careers_url_names_the_same_board(self):
        parts = ("td.wd3.myworkdayjobs.com", "td", "TD_Bank_Careers")
        self.assertEqual(poller.workday_parts("td.wd3/TD_Bank_Careers"), parts)
        self.assertEqual(poller.workday_parts("https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers/job/Toronto/X_R1"), parts)
        self.assertEqual(poller.workday_parts("TD.WD3.myworkdayjobs.com/TD_Bank_Careers"), parts)
        for bad in ("td/TD_Bank_Careers", "td.wd3", "", "https://example.com/careers"):
            self.assertIsNone(poller.workday_parts(bad), bad)
        url_form = {"name": "TD", "ats": "workday", "slug": "https://td.wd3.myworkdayjobs.com/en-US/TD_Bank_Careers"}
        self.assertEqual(poller.board_key(url_form), "workday/td.wd3/TD_Bank_Careers")

    def test_validation_explains_a_bad_workday_slug_and_spots_duplicates(self):
        raw = copy.deepcopy(BASE_CONFIG)
        raw["companies"] = [{"name": "TD", "ats": "workday", "slug": "td/TD_Bank_Careers"},
                            {"name": "CIBC", "ats": "workday", "slug": "cibc.wd3/search"},
                            {"name": "CIBC again", "ats": "workday", "slug": "https://cibc.wd3.myworkdayjobs.com/en-US/search"}]
        problems = "\n".join(poller.validate_config(raw))
        self.assertIn('company "TD": slug must look like td.wd3/TD_Bank_Careers', problems)
        self.assertIn("duplicate board workday/cibc.wd3/search", problems)


class WorkdayPlanTests(unittest.TestCase):
    """Choosing a Workday board's filters from real facets (fixtures/workday_facets.json)."""

    @classmethod
    def setUpClass(cls):
        cls.cfg, cls.facets = real_config(), fixture("workday_facets.json")

    def test_a_country_facet_gives_canada_and_every_family_but_the_non_technical(self):
        plan = poller.workday_plan(self.facets["td"], self.cfg)
        self.assertEqual(plan.applied["locationCountry"], [poller.CANADA_ID])
        self.assertEqual(plan.where, "Canada [locationCountry]")
        # TD's coarse groups would keep "Personal & Commercial Banking" (every branch job); its finer families leave fewer
        self.assertEqual(plan.family_param, "jobFamily")
        kept, left_out = {v.descriptor for v in plan.families}, {v.descriptor for v in plan.left_out}
        self.assertTrue({"Engineering", "Information Technology", "TD Asset Management"} <= kept, kept)  # business lines stay
        self.assertTrue({"Retail Sales & Service", "Wealth RM & Sales", "Legal Counsel"} <= left_out, left_out)
        self.assertEqual(plan.applied["jobFamily"], [v.id for v in plan.families])

    def test_a_family_with_a_technology_word_is_kept_whatever_else_it_says(self):
        facets = [{"facetParameter": "jobFamilyGroup", "values": [
            {"descriptor": "Technology Services", "id": "t", "count": 5}, {"descriptor": "Sales and Trading", "id": "st", "count": 2},
            {"descriptor": "Customer Care", "id": "c", "count": 9}, {"descriptor": "TD Wealth", "id": "w", "count": 4}]}]
        plan = poller.workday_plan(facets, self.cfg)
        self.assertEqual(([v.id for v in plan.families], [v.id for v in plan.left_out]), (["t", "st", "w"], ["c"]))

    def test_without_a_country_facet_the_canadian_location_values_are_used(self):
        for name in ("mastercard", "capitalone"):
            with self.subTest(board=name):
                plan = poller.workday_plan(self.facets[name], self.cfg)
                self.assertIn("Canadian location", plan.where)
                self.assertTrue(plan.places and all(poller.near_home(self.cfg, v.descriptor) for v in plan.places))
                self.assertTrue(any("Toronto" in v.descriptor for v in plan.places))
                self.assertEqual(plan.applied["locations"], [v.id for v in plan.places])

    def test_a_family_facet_without_group_in_its_name_still_counts(self):
        plan = poller.workday_plan(self.facets["sunlife"], self.cfg)
        self.assertEqual(plan.family_param, "jobFamily")
        self.assertEqual(plan.applied["Location_Country"], [poller.CANADA_ID])

    def test_canada_is_recognized_by_its_id_under_any_name(self):
        facets = [{"facetParameter": "Country_and_Jurisdiction",
                   "values": [{"descriptor": "Kanada", "id": poller.CANADA_ID, "count": 5}]}]
        self.assertEqual(poller.workday_plan(facets, self.cfg).applied, {"Country_and_Jurisdiction": [poller.CANADA_ID]})

    def test_no_usable_facet_means_no_filter_never_an_empty_one(self):
        sales_only = [{"facetParameter": "jobFamilyGroup", "values": [{"descriptor": "Sales", "id": "s", "count": 3}]}]  # all non-tech: no filter
        plan = poller.workday_plan(sales_only, self.cfg)
        self.assertEqual((plan.applied, plan.where, plan.family_param), ({}, "", ""))
        self.assertEqual(poller.workday_plan([], self.cfg).applied, {})


class WorkdayParsingTests(unittest.TestCase):
    def setUp(self):
        self.jobs = poller._parse_workday(WD, fixture("workday_jobs.json")["jobPostings"], NOW)

    def test_listing_entries_become_jobs(self):
        job = self.jobs[0]  # "Workday Platform Engineer", Toronto, "Posted Yesterday", path ..._JR26100211-1
        self.assertEqual((job.id, job.location, job.partial_location, job.day_only), ("JR26100211-1", "Toronto, Ontario", False, True))
        self.assertTrue(job.details_url.startswith("https://manulife.wd3.myworkdayjobs.com/en-US/MFCJH_Jobs/job/Toronto-Ontario/"))
        self.assertEqual(job.apply_url, job.details_url + "/apply")
        self.assertTrue(job.lookup_url.startswith(WD_BASE + "/job/Toronto-Ontario/"))
        self.assertEqual(job.posted_at, toronto_day(2026, 11, 30))

    def test_a_placeholder_entry_is_skipped_unless_most_entries_are_placeholders(self):
        postings = fixture("workday_jobs.json")["jobPostings"]
        jobs = poller._parse_workday(WD, [*postings, {"bulletFields": ["R_1491204"]}], NOW)  # seen on TD's board
        self.assertEqual(len(jobs), len(postings))
        self.assertEqual(len(poller._parse_workday(WD, [{"bulletFields": ["R1"]}], NOW)), 0)  # a tiny board: skipped
        with self.assertRaisesRegex(poller.FetchError, "have no externalPath"):
            poller._parse_workday(WD, [postings[0], *({"bulletFields": [f"R{i}"]} for i in range(3))], NOW)

    def test_a_multi_location_posting_keeps_the_first_location_from_its_path(self):
        job = self.jobs[1]  # "Senior Quality Engineer", "2 Locations", path /job/Waterloo-Ontario/...
        self.assertEqual((job.location, job.partial_location), ("Waterloo Ontario", True))

    def test_posted_on_wording(self):
        cases = {"Posted Today": (2026, 12, 1), "Posted Yesterday": (2026, 11, 30), "Posted 3 Days Ago": (2026, 11, 28),
                 "Posted 30+ Days Ago": (2026, 11, 1)}
        for text, day in cases.items():
            self.assertEqual(poller.workday_posted(text, NOW), toronto_day(*day), text)
        for junk in (None, "", "Recently"):
            self.assertIsNone(poller.workday_posted(junk, NOW))

    def test_the_job_page_completes_a_posting(self):
        job = self.jobs[1]
        poller.apply_workday_page(job, fixture("workday_job_detail.json")["jobPostingInfo"])
        self.assertEqual(job.location, "Waterloo, Ontario, Canada | Toronto, Ontario")
        self.assertFalse(job.partial_location)
        self.assertEqual(job.posted_at, toronto_day(2026, 12, 1))
        self.assertTrue(job.details_url.endswith("Senior-Quality-Engineer_JR26110306"))
        self.assertTrue(job.description and "<" not in job.description)


class WorkdayFetchTests(PollerTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(companies=[WD])
        self.postings = [wd_posting(f"JR{i}", f"Senior Engineer {i}") for i in range(45)]

    def test_pages_carry_the_filters_and_cover_every_posting(self):
        self.web.routes[WD_LIST] = wd_listing(self.postings)
        jobs = poller.fetch_board(WD, real_config())
        self.assertEqual((len(jobs), jobs.listed), (45, 45))
        requests = [(body, headers) for url, body, headers in self.web.requests if url == WD_LIST]
        self.assertEqual([b["offset"] for b, _ in requests], [0, 0, 20, 40])
        self.assertEqual((requests[0][0]["limit"], requests[0][0]["appliedFacets"]), (1, {}))  # discovery
        applied = requests[1][0]["appliedFacets"]
        self.assertIn([poller.CANADA_ID], applied.values())
        self.assertTrue(all(b["appliedFacets"] == applied for b, _ in requests[1:]))
        self.assertTrue(all(h["Origin"] == "https://manulife.wd3.myworkdayjobs.com" and "MFCJH_Jobs" in h["Referer"]
                            for _, h in requests))

    def test_a_listing_that_cannot_be_read_completely_is_an_error(self):
        facets = fixture("workday_jobs.json")["facets"]
        cases = {"over the cap": (wd_listing(self.postings, total=401), "over 400"),
                 "offset ignored": (lambda body: {"total": 45, "facets": facets, "jobPostings": self.postings[:20]},
                                    "listed 20 of 45"),
                 "no facets": ({"total": 3, "jobPostings": []}, "unexpected payload")}
        for case, (route, message) in cases.items():
            with self.subTest(case=case):
                self.web.routes[WD_LIST] = route
                with self.assertRaisesRegex(poller.FetchError, message):
                    poller.fetch_board(WD, real_config())

    def test_the_filters_are_read_once_a_day(self):
        self.web.routes[WD_LIST] = wd_listing(self.postings[:3])
        discoveries = lambda: sum(1 for url, body, _ in self.web.requests if url == WD_LIST and body["limit"] == 1)
        self.poll()
        plan = self.board("workday/manulife.wd3/MFCJH_Jobs")["workday_plan"]
        self.assertEqual(plan["for"][0], "2026-12-01")
        self.assertIn([poller.CANADA_ID], plan["applied"].values())
        self.poll(NOW + timedelta(hours=1))
        self.assertEqual(discoveries(), 1)  # the cached filters saved the request for the facets
        self.poll(NOW + timedelta(days=1))
        self.assertEqual(discoveries(), 2)  # a new day: read them again

    def test_cached_filters_that_no_longer_filter_are_read_again(self):
        self.web.routes[WD_LIST] = wd_listing(self.postings[:3])
        self.poll()
        state = self.state()
        state["boards"]["workday/manulife.wd3/MFCJH_Jobs"]["workday_plan"]["applied"] = {"gone": ["x"]}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        fresh = wd_listing(self.postings[:3])
        self.web.routes[WD_LIST] = lambda body: (wd_listing(self.postings, total=900)(body)  # ignored ids: unfiltered
                                                 if body["appliedFacets"] == {"gone": ["x"]} else fresh(body))
        self.poll(NOW + timedelta(hours=1))
        self.assertEqual(self.board("workday/manulife.wd3/MFCJH_Jobs")["fails"], 0)

    def test_editing_places_reads_the_filters_again(self):
        self.web.routes[WD_LIST] = wd_listing(self.postings[:3])
        discoveries = lambda: sum(1 for url, body, _ in self.web.requests if url == WD_LIST and body["limit"] == 1)
        self.poll()
        self.write_config(companies=[WD], filters={**BASE_CONFIG["filters"], "places": ["toronto", "burlington"]})
        self.poll(NOW + timedelta(hours=1))
        self.assertEqual(discoveries(), 2)

    def test_stale_cached_filters_are_read_again(self):
        self.web.routes[WD_LIST] = wd_listing(self.postings[:3])
        self.poll()
        state = self.state()
        state["boards"]["workday/manulife.wd3/MFCJH_Jobs"]["workday_plan"]["applied"] = {"gone": ["x"]}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        fresh = wd_listing(self.postings[:3])
        self.web.routes[WD_LIST] = lambda body: (poller.FetchError("HTTP 400", 400)
                                                 if body["appliedFacets"] == {"gone": ["x"]} else fresh(body))
        self.poll(NOW + timedelta(hours=1))
        board = self.board("workday/manulife.wd3/MFCJH_Jobs")
        self.assertEqual(board["fails"], 0)
        self.assertNotEqual(board["workday_plan"]["applied"], {"gone": ["x"]})

    def test_a_listing_that_ignores_the_offset_is_read_once(self):
        facets = fixture("workday_jobs.json")["facets"]
        self.web.routes[WD_LIST] = lambda body: {"total": 45, "facets": facets, "jobPostings": self.postings[:20]}
        postings, total, _ = poller.workday_listing(WD_LIST, {}, {}, max_pages=5)
        self.assertEqual((len(postings), total, len(self.web.calls)), (20, 45, 2))

    def test_a_board_empty_after_the_filters_is_not_a_wrong_slug(self):
        facets = fixture("workday_jobs.json")["facets"]
        self.web.routes[WD_LIST] = lambda body: {"total": 50 if body["limit"] == 1 else 0, "facets": facets, "jobPostings": []}
        jobs = poller.fetch_board(WD, real_config())
        self.assertEqual((jobs, jobs.listed), ([], 50))
        for _ in range(3):
            self.poll()
        self.assertFalse(any("0 jobs" in t for t in self.texts()), self.texts())


class WorkdayLookupTests(PollerTestCase):
    WATERLOO = wd_posting("JR26110306", "Senior Quality Engineer", "2 Locations", place="Waterloo-Ontario")

    def setUp(self):
        super().setUp()
        self.write_config(companies=[WD])
        self.web.routes[WD_LIST] = wd_listing([])
        self.seed()
        self.page = WD_BASE + self.WATERLOO["externalPath"]

    def test_a_second_location_on_the_job_page_makes_a_match(self):
        self.web.routes[WD_LIST] = wd_listing([self.WATERLOO])
        self.web.routes[self.page] = fixture("workday_job_detail.json")  # Waterloo, plus Toronto
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("📍 Toronto", self.texts()[0])
        self.assertIn("posted today", self.texts()[0])  # the job page's startDate (2026-12-01)
        self.assertEqual(self.web.calls.count(self.page), 1)  # one request served the location and the description

    def test_an_unreadable_job_page_leaves_the_posting_for_the_next_run(self):
        self.web.routes[WD_LIST] = wd_listing([self.WATERLOO])
        self.poll()
        self.assertEqual(self.tg.sent, [])
        self.assertNotIn("JR26110306", self.board("workday/manulife.wd3/MFCJH_Jobs")["jobs"])
        self.web.routes[self.page] = fixture("workday_job_detail.json")
        self.poll()
        self.assertIn("📍 Toronto", self.texts()[0])

    def test_an_unreadable_job_page_scores_the_title_and_says_so(self):
        self.web.routes[WD_LIST] = wd_listing([wd_posting("JR1", "Senior Java Engineer")])  # Toronto: no lookup for its place
        self.poll()  # the job page route is missing: HTTP 404
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("(title only)", self.texts()[0])

    def test_past_the_lookup_deadline_jobs_wait_or_score_on_the_title(self):
        toronto = wd_posting("JR1", "Senior Java Engineer")
        self.web.routes[WD_LIST] = wd_listing([toronto, self.WATERLOO])
        with mock.patch.object(poller, "LOOKUP_DEADLINE", -1):
            self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("Senior Java Engineer", self.texts()[0])
        self.assertIn("(title only)", self.texts()[0])
        self.assertNotIn("JR26110306", self.board("workday/manulife.wd3/MFCJH_Jobs")["jobs"])  # judged next run

    def test_the_first_look_records_old_undecided_postings_but_not_recent_ones(self):
        self.state_path.unlink()
        old = wd_posting("JR-OLD", "Senior Engineer Old", "2 Locations", posted="Posted 30+ Days Ago", place="Waterloo-Ontario")
        new = wd_posting("JR-NEW", "Senior Engineer New", "2 Locations", posted="Posted Today", place="Waterloo-Ontario")
        self.web.routes[WD_LIST] = wd_listing([old, new])
        self.poll()
        seen = self.board("workday/manulife.wd3/MFCJH_Jobs")["jobs"]
        self.assertIn("JR-OLD", seen)
        self.assertNotIn("JR-NEW", seen)


class WorkdayCadenceTests(PollerTestCase):
    def setUp(self):
        super().setUp()
        every = mock.patch.object(poller, "WORKDAY_EVERY", timedelta(minutes=25))
        every.start()
        self.addCleanup(every.stop)
        self.write_config(companies=[ACME, WD])
        self.web.routes[WD_LIST] = wd_listing([wd_posting("JR1", "Senior Engineer")])

    def test_a_board_that_is_not_due_is_left_alone(self):
        self.poll()
        before = self.board("workday/manulife.wd3/MFCJH_Jobs")
        self.web.calls.clear()
        self.poll(NOW + timedelta(minutes=10))
        self.assertNotIn(WD_LIST, self.web.calls)
        self.assertIn(GH_LIST, self.web.calls)  # the other boards still run every time
        self.assertEqual(self.board("workday/manulife.wd3/MFCJH_Jobs"), before)
        self.poll(NOW + timedelta(minutes=30))
        self.assertIn(WD_LIST, self.web.calls)

    def test_due_boards_go_oldest_first_and_only_one_while_workday_refuses(self):
        cfg = poller.build_config({**BASE_CONFIG, "companies": [ACME, WD, WD2]})
        state = poller.new_state()
        state["boards"] = {"workday/manulife.wd3/MFCJH_Jobs": {"fetched": (NOW - timedelta(minutes=30)).isoformat()},
                           "workday/moneris.wd3/Moneris": {"fetched": (NOW - timedelta(minutes=50)).isoformat()}}
        names = lambda: [c["name"] for c in poller.boards_to_fetch(cfg, state, NOW)]
        self.assertEqual(names(), ["Acme", "Moneris", "Manulife"])
        state["workday_limited"] = 1
        self.assertEqual(names(), ["Acme", "Moneris"])

    def test_boards_beyond_the_run_budget_wait_without_failing(self):
        with mock.patch.object(poller, "WORKDAY_RUN_BUDGET", -1):
            self.poll()
        self.assertNotIn(WD_LIST, self.web.calls)
        board = self.board("workday/manulife.wd3/MFCJH_Jobs")
        self.assertEqual((board["fails"], board["seeded"], board.get("fetched")), (0, None, None))

    def test_workday_refusing_everything_pauses_it_and_is_reported_once(self):
        self.write_config(companies=[WD, WD2])
        refused = poller.FetchError("HTTP 429", 429)
        self.web.routes.update({WD_LIST: refused, WD2_LIST: refused})
        with mock.patch.object(poller, "WORKDAY_EVERY", timedelta(0)):
            self.poll()
            self.assertEqual((self.web.calls.count(WD_LIST), self.web.calls.count(WD2_LIST)), (3, 3))  # each retried twice
            self.poll()
            self.poll()  # while refused, one board per run
            self.assertEqual(len(self.tg.sent), 1)
            self.assertIn("refused requests (HTTP 429) 3 runs in a row", self.texts()[0])
            self.assertIs(self.tg.sent[0]["disable_notification"], True)
            self.assertEqual(self.state()["workday_limited"], 3)
            manulife = self.board("workday/manulife.wd3/MFCJH_Jobs")
            self.assertEqual((manulife["fails"], manulife["refused"]), (0, 3))  # not counted as this board failing
            self.web.routes.update({WD_LIST: wd_listing([]), WD2_LIST: wd_listing([])})
            self.poll()
        self.assertIn("Workday answers again", self.texts()[1])
        self.assertEqual(self.state()["workday_limited"], 0)
        self.assertNotIn("refused", self.board("workday/manulife.wd3/MFCJH_Jobs"))  # this run's probe answered
        self.assertEqual(self.board("workday/moneris.wd3/Moneris")["refused"], 1)  # not tried again yet

    def test_a_single_refused_board_is_normal_not_a_block(self):
        self.write_config(companies=[WD, WD2])
        self.web.routes.update({WD_LIST: poller.FetchError("HTTP 429", 429), WD2_LIST: wd_listing([])})
        with mock.patch.object(poller, "WORKDAY_EVERY", timedelta(0)):
            for _ in range(4):
                self.poll()
        self.assertEqual(self.state()["workday_limited"], 0)  # another board answered each run
        self.assertFalse(any("HTTP 429" in t for t in self.texts()), self.texts())
        self.assertEqual(self.board("workday/manulife.wd3/MFCJH_Jobs")["fails"], 0)


class WorkdayCheckTests(PollerTestCase):
    def test_check_notes_a_workday_board_it_cannot_narrow(self):
        self.write_config(companies=[WD])
        self.web.routes[WD_LIST] = wd_listing([wd_posting("JR1", "Senior Engineer")], facets=[])
        self.assertEqual(poller.run_check(str(self.config_path), poller.Notifier("T", "C"), now=NOW), 0)
        self.assertIn("no Canadian location filter", self.texts()[0])

    def check_with(self, route):
        self.write_config(companies=[ACME, GLOBEX])
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.web.routes[LEVER_LIST] = route
        return poller.run_check(str(self.config_path), poller.Notifier("T", "C"), now=NOW)

    def test_a_board_that_times_out_once_is_tried_again(self):
        calls = []
        def flaky(body):
            calls.append(1)
            if len(calls) == 1:
                raise poller.FetchError("TimeoutError: read timed out", transient=True)
            return [lever_job("L1", "Senior Engineer")]
        self.assertEqual(self.check_with(flaky), 0)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("Not checked", self.texts()[0])

    def test_a_workday_board_that_times_out_is_not_retried_by_the_check(self):
        self.write_config(companies=[ACME, WD])
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.web.routes[WD_LIST] = poller.FetchError("TimeoutError: read timed out", transient=True)
        self.assertEqual(poller.run_check(str(self.config_path), poller.Notifier("T", "C"), now=NOW), 0)
        self.assertEqual(self.web.calls.count(WD_LIST), 1)  # get_json and the refusal counter already manage Workday
        self.assertIn("Not checked this time", self.texts()[0])

    def test_a_board_that_keeps_timing_out_is_a_warning_not_a_failure(self):
        down = poller.FetchError("TimeoutError: read timed out", transient=True)
        self.assertEqual(self.check_with(down), 0)
        self.assertTrue(self.texts()[0].startswith("✅ targets.json OK"))
        self.assertIn("Not checked this time (1 board: no answer", self.texts()[0])
        self.assertIn("Globex", self.texts()[0])

    def test_a_check_where_most_boards_did_not_answer_fails(self):
        self.write_config(companies=[ACME, GLOBEX, INITECH])
        down = poller.FetchError("TimeoutError: read timed out", transient=True)
        self.web.routes.update({GH_LIST: down, LEVER_LIST: down, ASHBY_LIST: {"jobs": []}})
        self.assertEqual(poller.run_check(str(self.config_path), poller.Notifier("T", "C"), now=NOW), 1)
        self.assertIn("2 of 3 boards did not answer", self.texts()[0])

    def test_a_wrong_slug_still_fails_the_check(self):
        self.assertEqual(self.check_with(poller.FetchError("HTTP 404", 404)), 1)
        self.assertTrue(self.texts()[0].startswith("⚠️ targets.json validation failed"))

    def test_a_workday_refusal_is_a_warning_not_a_config_error(self):
        self.write_config(companies=[ACME, WD])
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.web.routes[WD_LIST] = poller.FetchError("HTTP 429", 429, transient=True)
        self.assertEqual(poller.run_check(str(self.config_path), poller.Notifier("T", "C"), now=NOW), 0)
        self.assertTrue(self.texts()[0].startswith("✅ targets.json OK"))
        self.assertIn("Not checked this time (1 board", self.texts()[0])
        self.assertIn("Manulife", self.texts()[0])

    def test_workday_boards_past_the_budget_are_reported_not_failed(self):
        self.write_config(companies=[ACME, WD])
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.web.routes[WD_LIST] = wd_listing([wd_posting("JR1", "Senior Engineer")])
        with mock.patch.object(poller, "WORKDAY_CHECK_BUDGET", -1):
            self.assertEqual(poller.run_check(str(self.config_path), poller.Notifier("T", "C"), now=NOW), 0)
        self.assertNotIn(WD_LIST, self.web.calls)
        self.assertIn("Not checked this time (1 board: no answer, refused with HTTP 429, or out of time): Manulife", self.texts()[0])

    def test_the_check_reads_the_newest_boards_first(self):
        self.write_config(companies=[ACME, WD, WD2])
        self.web.routes[GH_LIST] = {"jobs": [gh_job(1, "Senior Engineer")]}
        self.web.routes[WD_LIST] = wd_listing([wd_posting("JR1", "Senior Engineer")])
        with mock.patch.object(poller, "fetch_boards", wraps=poller.fetch_boards) as fetch:
            poller.run_check(str(self.config_path), poller.Notifier("T", "C"), now=NOW)
        self.assertEqual([c["name"] for c in fetch.call_args.args[0]], [WD2["name"], WD["name"], ACME["name"]])

    def test_audit_shows_the_workday_filters_and_what_they_leave_out(self):
        self.write_config(companies=[WD])
        self.web.routes[WD_LIST] = wd_listing([wd_posting("JR1", "Senior Engineer"), wd_posting("JR2", "Sales Lead")])
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            poller.run_audit(str(self.config_path), now=NOW)
        text = out.getvalue()
        self.assertIn("0. WORKDAY FILTERS (1 board)", text)
        self.assertIn("Manulife [workday/manulife.wd3/MFCJH_Jobs]: Canada [Location_Country]", text)
        self.assertIn("families skipped, with postings: Sales Group (23)", text)  # page 1's counts, within Canada
        self.assertIn("titles there that pass the title gate", text)


class SuccessFactorsTests(PollerTestCase):
    """Scotiabank and Rogers: SAP SuccessFactors careers sites, read from their /sitemap.xml feed of every job."""

    def setUp(self):
        super().setUp()
        self.write_config(companies=[SF])

    def test_the_real_sample_parses_into_complete_postings(self):
        jobs = poller.parse_jobs("successfactors", SF, fixture_bytes("successfactors_sitemap.xml"))
        self.assertEqual(len(jobs), 6)
        java = next(j for j in jobs if "Backend Java" in j.title)
        self.assertEqual(java.title, "Software Engineer, Global Payments Technology (Backend Java Developer)")  # not "(Toronto, ON, CA)"
        self.assertEqual(java.location, "Toronto, ON, CA")
        self.assertTrue(java.id.isdigit())
        self.assertEqual(java.apply_url, java.details_url)  # one page: no separate Details button
        self.assertTrue(java.apply_url.endswith(f"/{java.id}/"))
        self.assertNotEqual(java.description, "")
        self.assertNotIn("<", java.description)
        for job in jobs:
            self.assertTrue(job.id and job.title and job.location and poller.is_http_url(job.apply_url), job)
            self.assertIsNone(job.posted_at)  # the feed carries no posting date
            self.assertNotIn("base64", job.description)  # inline images are dropped with their tags
        titles = {j.title for j in jobs}
        self.assertIn("Site Reliability Engineer (SRE)", titles)  # only the location group is cut
        self.assertIn("Director, Options Trader, Equity Derivatives", titles)  # ... even with "(UK)" nested in it
        self.assertIn("Manager, Associate Private Bankers", titles)  # ... and a postal code

    def test_the_feeds_tracking_parameters_are_dropped_and_a_missing_id_comes_from_the_link(self):
        link = "https://jobs.scotiabank.com/job/Toronto-Dev/777/?feedId=null&amp;utm_source=rss"  # as XML escapes it
        item = sf_item(777, "Developer", link=link).replace("<g:id>777</g:id>", "")
        [job] = poller.parse_jobs("successfactors", SF, sf_feed(item))
        self.assertEqual((job.id, job.apply_url), ("777", "https://jobs.scotiabank.com/job/Toronto-Dev/777/"))

    def test_slugs_are_the_careers_host_or_a_pasted_url(self):
        def problems(slug):
            return poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [{**SF, "slug": slug}]})
        for good in ("jobs.scotiabank.com", "https://jobs.scotiabank.com/search/?q=java", "JOBS.Scotiabank.com"):
            self.assertEqual(problems(good), [], good)
            self.assertEqual(poller.board_key({**SF, "slug": good}), "successfactors/jobs.scotiabank.com")
        for bad in ("", "scotiabank", "jobs scotiabank.com", "https://", 5):
            self.assertTrue(any("careers site's host" in p for p in problems(bad)), bad)

    def test_a_changed_feed_is_an_error_not_an_empty_board(self):
        good = fixture_bytes("successfactors_sitemap.xml").decode("utf-8")
        renamed = lambda old, new: good.replace(f"<{old}>", f"<{new}>").replace(f"</{old}>", f"</{new}>").encode("utf-8")  # noqa: E731
        changes = {"not XML at all": b"Service unavailable",
                   "an HTML error page": b"<html><body>Service unavailable</body></html>",
                   "cut off": good[:3000].encode("utf-8"),
                   "no channel": renamed("channel", "chan"),
                   "titles renamed": renamed("title", "headline"),
                   "links renamed": renamed("link", "url")}
        for change, payload in changes.items():
            with self.subTest(change=change):
                self.web.routes[SF_FEED] = payload
                with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                    poller.fetch_board(SF)

    def test_a_genuinely_empty_feed_is_not_an_error(self):
        self.web.routes[SF_FEED] = sf_feed()
        self.assertEqual(poller.fetch_board(SF), [])

    def test_a_first_look_says_when_a_board_publishes_no_dates(self):
        self.web.routes[SF_FEED] = sf_feed(sf_item(1, "Senior Java Developer"), sf_item(2, "Mortgage Specialist"))
        self.poll()
        [digest] = self.texts()
        self.assertIn("Now watching <b>Scotiabank</b> — 1 matching role open.", digest)
        self.assertIn("ℹ️ Scotiabank: no posting dates are published", digest)
        self.assertIn("Senior Java Developer", digest)  # undated roles are listed, not skipped
        self.assertNotIn("None posted", digest)  # it cannot say that
        self.assertNotIn("Mortgage Specialist", digest)  # only what matches

    def test_a_new_posting_alerts_without_a_posted_line(self):
        self.web.routes[SF_FEED] = sf_feed(sf_item(1, "Mortgage Specialist"))
        self.seed()
        self.web.routes[SF_FEED] = sf_feed(sf_item(1, "Mortgage Specialist"), sf_item(2, "Senior Java Developer"))
        self.poll()
        [alert] = self.tg.sent
        self.assertTrue(alert["text"].startswith("🔥 <b>Scotiabank</b> · Senior Java Developer"))
        self.assertNotIn("🕒", alert["text"])
        self.assertIn("📍 Toronto", alert["text"])
        self.assertEqual(labels(alert["reply_markup"]["inline_keyboard"])[0], ["Apply ↗", "🔗 Job link"])  # one page: no Details
        self.assertEqual(self.board("successfactors/jobs.scotiabank.com")["jobs"].keys(), {"1", "2"})

    def test_the_feed_is_fetched_about_hourly_and_a_board_not_due_is_left_alone(self):
        self.web.routes[SF_FEED] = sf_feed(sf_item(1, "Senior Java Developer"))
        with mock.patch.object(poller, "SUCCESSFACTORS_EVERY", timedelta(minutes=55)):
            self.poll()
            before = self.board("successfactors/jobs.scotiabank.com")
            self.web.calls.clear()
            self.poll(NOW + timedelta(minutes=30))
            self.assertNotIn(SF_FEED, self.web.calls)
            self.assertEqual(self.board("successfactors/jobs.scotiabank.com"), before)
            self.poll(NOW + timedelta(minutes=60))
            self.assertIn(SF_FEED, self.web.calls)

    def test_a_feed_that_suddenly_lists_less_than_half_is_a_failure_not_closed_jobs(self):
        jobs = [sf_item(i, f"Senior Java Developer {i}") for i in range(1, 26)]
        self.web.routes[SF_FEED] = sf_feed(*jobs)
        self.seed()
        seen = set(self.board("successfactors/jobs.scotiabank.com")["jobs"])
        self.web.routes[SF_FEED] = sf_feed(*jobs[:5], sf_item(99, "Staff Java Developer"))  # a cut-short feed
        self.poll()
        board = self.board("successfactors/jobs.scotiabank.com")
        self.assertEqual((board["fails"], set(board["jobs"]), self.tg.sent), (1, seen, []))  # nothing new, nothing forgotten
        self.assertIn("unexpected payload", board["last_error"])
        self.web.routes[SF_FEED] = sf_feed(*jobs, sf_item(99, "Staff Java Developer"))  # the full feed is back
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("Staff Java Developer", self.texts()[0])

    def test_a_feed_that_stays_small_becomes_the_new_size_after_three_runs(self):
        jobs = [sf_item(i, f"Senior Java Developer {i}") for i in range(1, 26)]
        self.web.routes[SF_FEED] = sf_feed(*jobs)
        self.seed()
        self.web.routes[SF_FEED] = sf_feed(*jobs[:5])
        for _ in range(poller.FAIL_ALERT_AT):
            self.poll()
        self.assertIn("failed 3 runs in a row", self.texts()[0])
        self.poll()  # still small: accepted, so the board does not fail forever
        self.assertEqual(self.board("successfactors/jobs.scotiabank.com")["fails"], 0)
        self.assertTrue(any("reachable again" in t for t in self.texts()))

    def test_a_link_that_leaves_the_careers_site_is_never_an_apply_button(self):
        away = sf_item(2, "Senior Java Developer", link="https://evil.example/job/2/")
        jobs = poller.parse_jobs("successfactors", SF, sf_feed(sf_item(1, "Senior Java Developer"), away))
        self.assertEqual([j.id for j in jobs], ["1"])
        with self.assertRaisesRegex(ValueError, "points off the careers site"):
            poller.parse_jobs("successfactors", SF, sf_feed(away))

    def test_workday_refusing_requests_does_not_hold_back_a_successfactors_board(self):
        cfg = poller.build_config({**BASE_CONFIG, "companies": [ACME, WD, WD2, SF]})
        state = poller.new_state()
        state["workday_limited"] = 1
        names = [c["name"] for c in poller.boards_to_fetch(cfg, state, NOW)]
        self.assertEqual(names, ["Acme", "Scotiabank", "Manulife"])  # one Workday probe, the rest as usual


class EightfoldTests(PollerTestCase):
    """Autodesk, Microsoft, HSBC...: Eightfold careers sites, read through the API their own pages use."""

    def setUp(self):
        super().setUp()
        self.write_config(companies=[EF])

    def test_the_real_samples_parse_into_complete_postings(self):
        self.web.routes[ef_search()] = fixture("eightfold_pcsx_search.json")
        jobs = poller.fetch_board(EF)
        self.assertEqual(len(jobs), 6)
        for job in jobs:
            self.assertTrue(job.id.isdigit() and job.title and "Canada" in job.location, job)
            self.assertEqual(job.apply_url, f"https://jobs.autodesk.com/careers/job/{job.id}")
            self.assertEqual(job.details_url, job.apply_url)  # one page: no separate Details button
            self.assertIsNotNone(job.posted_at)
            self.assertEqual(job.lookup_url, ef_details(job.id))  # the description comes from there, for matches only
        manager = next(j for j in jobs if j.title == "Software Development Manager, Horizontal Services")
        self.assertEqual(manager.location, "Montreal, QC, Canada | Toronto, ON, Canada")  # the US places are left out
        scientist = next(j for j in jobs if j.title == "Principal Data Scientist")
        self.assertIn("ON, Canada", scientist.location)  # "ON,CA": Ontario
        remote = next(j for j in jobs if "Learning Development" in j.title)
        self.assertIn("Toronto, ON, Canada (Remote)", remote.location)  # remote_local: remote within the country

        self.web.routes[ef_search(host="hsbc.eightfold.ai", domain="hsbc.com")] = poller.FetchError("HTTP 403", 403)
        self.web.routes[ef_v2()] = fixture("eightfold_v2_jobs.json")
        hsbc = poller.fetch_board(EF_HSBC)  # no PCSX for this tenant: the older API
        self.assertEqual(len(hsbc), 4)
        java = next(j for j in hsbc if "Senior Java Technical Lead" in j.title)
        self.assertEqual((java.location, java.apply_url), ("Toronto, Ontario, Canada",
                                                           f"https://hsbc.eightfold.ai/careers/job/{java.id}"))
        self.assertEqual(java.posted_at, datetime(2026, 9, 25, 21, 55, 30, tzinfo=timezone.utc))
        self.assertTrue(java.priority)

    def test_descriptions_come_from_each_apis_careers_page(self):
        lookups = poller.Lookups()
        job = poller.parse_jobs("eightfold", EF, ("pcsx", [ef_position(1, "Senior Java Developer")]))[0]
        self.web.routes[ef_details(1)] = fixture("eightfold_pcsx_details.json")
        text = poller.eightfold_description(job, lookups)
        self.assertGreater(len(text), 1000)
        self.assertNotIn("<", text)
        hsbc = poller.parse_jobs("eightfold", EF_HSBC, ("v2", fixture("eightfold_v2_jobs.json")["positions"]))[0]
        self.web.routes[hsbc.lookup_url] = fixture("eightfold_v2_job.json")
        self.assertEqual(hsbc.lookup_url, f"https://hsbc.eightfold.ai/api/apply/v2/jobs/{hsbc.id}?domain=hsbc.com")
        self.assertIn("HSBC", poller.eightfold_description(hsbc, lookups))
        changed = poller.parse_jobs("eightfold", EF, ("pcsx", [ef_position(2, "Senior Java Developer")]))[0]
        self.web.routes[ef_details(2)] = {"data": {"description": "moved"}}  # a changed shape: scored on the title
        self.assertEqual(poller.eightfold_description(changed, lookups), "")
        self.assertEqual(len([u for u in self.web.calls if u == ef_details(2)]), 1)  # cached for the run

    def test_postings_outside_canada_are_dropped(self):
        positions = [ef_position(1, "Senior Java Developer", ["São Paulo, SP, BR"]),  # the Canada search is fuzzy
                     ef_position(2, "Senior Java Developer", ["CA,US"]),  # California
                     ef_position(3, "Senior Java Developer", ["ON,CA", "NY,US"]),
                     ef_position(4, "Senior Java Developer", ["CA"])]
        jobs = poller.parse_jobs("eightfold", EF, ("pcsx", positions))
        self.assertEqual([(j.id, j.location) for j in jobs], [("3", "ON, Canada"), ("4", "Canada")])

    def test_slugs_are_the_careers_host_with_the_domain_when_eightfold_hosts_it(self):
        def problems(slug):
            return poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [{**EF, "slug": slug}]})
        good = {"jobs.autodesk.com": ("jobs.autodesk.com", "autodesk.com"),
                "JOBS.Autodesk.com": ("jobs.autodesk.com", "autodesk.com"),
                "https://jobs.autodesk.com/careers?start=0&location=Canada&pid=14&sort_by=match": ("jobs.autodesk.com", "autodesk.com"),
                "apply.careers.microsoft.com": ("apply.careers.microsoft.com", "microsoft.com"),
                "hsbc.eightfold.ai/hsbc.com": ("hsbc.eightfold.ai", "hsbc.com"),
                "https://hsbc.eightfold.ai/careers?query=java&domain=hsbc.com": ("hsbc.eightfold.ai", "hsbc.com")}
        for slug, parts in good.items():
            self.assertEqual(problems(slug), [], slug)
            self.assertEqual(poller.eightfold_parts(slug), parts, slug)
            self.assertEqual(poller.board_key({**EF, "slug": slug}), f"eightfold/{parts[0]}")
        for bad in ("", "autodesk", "jobs autodesk.com", "hsbc.eightfold.ai", "https://hsbc.eightfold.ai/careers",
                    "https://jobs.autodesk.com/careers?domain=a%20b", "jobs.autodesk.com/careers", 5):
            self.assertTrue(any("careers site's host" in p for p in problems(bad)), bad)

    def test_a_listing_is_read_page_by_page_with_the_careers_pages_headers(self):
        positions = [ef_position(i, f"Senior Java Developer {i}") for i in range(1, 24)]
        ef_serve(self.web, positions)
        jobs = poller.fetch_board(EF)
        self.assertEqual(len(jobs), 23)
        self.assertEqual(self.web.calls, [ef_search(0), ef_search(10), ef_search(20)])
        for _, _, headers in self.web.requests:
            self.assertEqual(headers, {"Origin": "https://jobs.autodesk.com", "Referer": "https://jobs.autodesk.com/careers"})

    def test_a_listing_short_of_its_count_is_an_error_not_closed_jobs(self):
        ef_serve(self.web, [ef_position(i, f"Developer {i}") for i in range(1, 11)], count=30)
        self.web.routes[ef_search(10)] = {"data": {"positions": [], "count": 30}}
        with self.assertRaisesRegex(poller.FetchError, "listed 10 of 30"):
            poller.fetch_board(EF)

    def test_only_a_refused_first_page_means_the_older_api(self):
        ef_serve(self.web, [ef_position(i, f"Developer {i}") for i in range(1, 11)], count=15)
        self.web.routes[ef_search(10)] = poller.FetchError("HTTP 403", 403)  # refused part-way: a block, not an old tenant
        with self.assertRaisesRegex(poller.FetchError, "HTTP 403"):
            poller.fetch_board(EF)
        self.assertFalse(any("/api/apply/v2/" in url for url in self.web.calls))
        job = poller.parse_jobs("eightfold", EF, ("pcsx", [ef_position(1, "Developer")]))[0]
        job.lookup_url = "https://elsewhere.example/1"
        self.assertEqual(poller.eightfold_description(job, poller.Lookups()), "")  # no API's page: scored on the title

    def test_a_listing_over_the_cap_is_an_error(self):
        ef_serve(self.web, [ef_position(1, "Developer")], count=poller.EIGHTFOLD_MAX_POSTINGS + 1)
        with self.assertRaisesRegex(poller.FetchError, "over 400"):
            poller.fetch_board(EF)

    def test_a_changed_api_shape_is_an_error_not_an_empty_board(self):
        good = fixture("eightfold_pcsx_search.json")

        def changed(edit):
            payload = copy.deepcopy(good)
            edit(payload)
            return payload
        changes = {
            "no data": changed(lambda p: p.pop("data")),
            "positions renamed": changed(lambda p: p["data"].update(jobs=p["data"].pop("positions"))),
            "count gone": changed(lambda p: p["data"].pop("count")),
            "count not a number": changed(lambda p: p["data"].update(count="6")),
            "ids renamed": changed(lambda p: p["data"].update(positions=renamed(p["data"]["positions"], "id", "uid"))),
            "names renamed": changed(lambda p: p["data"].update(positions=renamed(p["data"]["positions"], "name", "title"))),
            "locations gone": changed(lambda p: p["data"].update(
                positions=without(p["data"]["positions"], "locations", "standardizedLocations"))),
        }
        for change, payload in changes.items():
            with self.subTest(change=change):
                self.web.routes[ef_search()] = payload
                with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                    poller.fetch_board(EF)

    def test_a_genuinely_empty_board_is_not_an_error(self):
        ef_serve(self.web, [])
        self.assertEqual(poller.fetch_board(EF), [])

    def test_a_new_posting_alerts_with_its_description_fetched_for_matches_only(self):
        ef_serve(self.web, [ef_position(1, "Finance Business Partner", days=3)])
        self.seed()
        ef_serve(self.web, [ef_position(2, "Senior Backend Developer"), ef_position(3, "Payroll Specialist"),
                            ef_position(1, "Finance Business Partner", days=3)])
        self.web.routes[ef_details(2)] = ef_description("Java and Kafka services for payments.")
        self.web.calls.clear()
        self.poll()
        [alert] = self.tg.sent
        self.assertTrue(alert["text"].startswith("🔥 <b>Autodesk</b> · Senior Backend Developer"), alert["text"])
        self.assertIn("📍 Toronto", alert["text"])
        self.assertIn("🧩 java · kafka · payments", alert["text"])
        rows = alert["reply_markup"]["inline_keyboard"]
        self.assertEqual(labels(rows)[0], ["Apply ↗", "🔗 Job link"])
        self.assertEqual(rows[0][0]["url"], "https://jobs.autodesk.com/careers/job/2")
        self.assertEqual([u for u in self.web.calls if "position_details" in u], [ef_details(2)])  # not the payroll role
        self.assertEqual(self.board("eightfold/jobs.autodesk.com")["jobs"].keys(), {"1", "2", "3"})

    def test_a_description_that_cannot_be_had_scores_on_the_title(self):
        ef_serve(self.web, [])
        self.seed()
        ef_serve(self.web, [ef_position(2, "Senior Backend Developer")])
        self.web.routes[ef_details(2)] = poller.FetchError("HTTP 500", 500, transient=True)
        self.poll()
        [alert] = self.tg.sent
        self.assertIn("Senior Backend Developer", alert["text"])
        self.assertIn("title only", alert["text"])

    def test_a_board_that_goes_empty_or_fails_is_reported(self):
        ef_serve(self.web, [ef_position(1, "Finance Business Partner")])
        self.seed()
        ef_serve(self.web, [])
        self.poll()
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("returned 0 jobs", self.texts()[0])
        self.tg.sent.clear()
        self.web.routes[ef_search()] = poller.FetchError("HTTP 404", 404)
        for _ in range(3):
            self.poll()
        [failed] = self.texts()
        self.assertIn("<b>Autodesk</b> (eightfold/jobs.autodesk.com) failed 3 runs in a row: HTTP 404", failed)

    def test_eightfold_tenants_share_one_pace(self):
        hsbc = "https://hsbc.eightfold.ai/api/apply/v2/jobs"
        self.web.routes.update({"https://jobs.autodesk.com/x": {}, hsbc: {}})
        with mock.patch.object(poller.time, "monotonic", side_effect=[100.0, 100.2]):
            poller._host_ready.clear()
            poller.get_json("https://jobs.autodesk.com/x", family="eightfold")
            poller.get_json(hsbc, family="eightfold")
        self.assertAlmostEqual(self.sleep.call_args.args[0], poller.EIGHTFOLD_GAP - 0.2)

    def test_eightfold_refusing_stops_eightfold_for_the_run_but_not_workday(self):
        boards = [EF, {"name": "Microsoft", "ats": "eightfold", "slug": "apply.careers.microsoft.com"},
                  {"name": "Qualcomm", "ats": "eightfold", "slug": "careers.qualcomm.com"}, WD]
        for company in boards[:3]:
            host, domain = poller.eightfold_parts(company["slug"])
            self.web.routes[ef_search(0, host, domain)] = poller.FetchError("HTTP 429", 429, transient=True)
        self.web.routes[WD_LIST] = wd_listing([wd_posting("R1", "Senior Java Developer")])
        results = poller.fetch_boards(boards, polling=True)
        self.assertEqual(set(results), {"eightfold/jobs.autodesk.com", "eightfold/apply.careers.microsoft.com",
                                        "workday/manulife.wd3/MFCJH_Jobs"})  # Qualcomm is left for the next run
        self.assertEqual(results["eightfold/jobs.autodesk.com"].status, 429)
        self.assertEqual(len(results["workday/manulife.wd3/MFCJH_Jobs"]), 1)
        self.assertIn(mock.call(poller.EIGHTFOLD_RETRY_WAITS[0]), self.sleep.call_args_list)  # each was retried once
        self.assertTrue(poller.refusing("eightfold"))
        self.assertFalse(poller.refusing("workday"))

    def test_a_board_that_does_not_fit_in_the_time_budget_waits_for_the_next_run(self):
        ef_serve(self.web, [ef_position(2, "Senior Backend Developer")])
        with mock.patch.object(poller, "EIGHTFOLD_RUN_BUDGET", -1):
            self.poll()
        self.assertIsNone(self.board("eightfold/jobs.autodesk.com")["seeded"])  # not fetched: nothing about it changed
        self.poll()
        self.assertIsNotNone(self.board("eightfold/jobs.autodesk.com")["seeded"])

    def test_a_board_is_listed_about_every_25_minutes(self):
        ef_serve(self.web, [ef_position(2, "Senior Backend Developer")])
        with mock.patch.object(poller, "EIGHTFOLD_EVERY", timedelta(minutes=25)):
            self.poll()
            before = self.board("eightfold/jobs.autodesk.com")
            self.web.calls.clear()
            self.poll(NOW + timedelta(minutes=10))
            self.assertNotIn(ef_search(), self.web.calls)
            self.assertEqual(self.board("eightfold/jobs.autodesk.com"), before)
            self.poll(NOW + timedelta(minutes=30))
            self.assertIn(ef_search(), self.web.calls)


class SingleEmployerTests(PollerTestCase):
    """Amazon, IBM (with Confluent and Red Hat) and Atlassian: one employer's own careers site, read through the API
    its pages use."""

    def test_the_real_amazon_sample_parses_into_complete_postings(self):
        amazon_serve(self.web, fixture("amazon_search.json")["jobs"])
        jobs = poller.fetch_board(AMAZON)
        self.assertEqual((len(jobs), jobs.listed), (6, 6))
        for job in jobs:
            self.assertTrue(job.id.isdigit() and job.title and job.location.endswith("Canada") and job.description, job)
            self.assertEqual(job.apply_url, f"https://account.amazon.jobs/jobs/{job.id}/apply")
            self.assertTrue(job.details_url.startswith(f"https://www.amazon.jobs/en/jobs/{job.id}/"), job)
        sde = next(j for j in jobs if j.title == "Software Development Engineer II, AMC Audiences")
        self.assertEqual((sde.location, sde.posted_at), ("Toronto, Ontario, Canada", toronto_day(2026, 11, 24)))
        many = next(j for j in jobs if j.id == "10621567")  # three locations, Ottawa twice
        self.assertEqual(many.location, "Ottawa, Ontario, Canada | Pitt Meadows, British Columbia, Canada")
        self.assertEqual(self.web.calls, [amazon_url(0)])

    def test_the_real_ibm_sample_parses_with_confluent_and_red_hat_named(self):
        ibm_serve(self.web, fixture("ibm_search.json")["hits"]["hits"])
        jobs = poller.fetch_board(IBM)
        self.assertEqual(len(jobs), 7)
        by_id = {j.id: j for j in jobs}
        stream = by_id["147383"]
        self.assertEqual((stream.company, stream.location), ("Confluent", "Canada (multiple cities) (Remote)"))
        self.assertEqual(stream.apply_url, "https://careers.ibm.com/careers/JobDetail?jobId=147383")
        self.assertEqual(stream.posted_at, toronto_day(2026, 12, 2))
        self.assertEqual(stream.title, "Principal Developer - Stream Processing & Analytics")  # "Confluent - " dropped
        self.assertEqual((by_id["147695"].company, by_id["147695"].title),
                         ("Confluent", "Confluent Software Engineering Intern 2027 - Toronto"))
        self.assertEqual((by_id["147391"].company, by_id["147391"].location), ("Red Hat", "Toronto, Canada (Remote)"))
        self.assertEqual(by_id["140606"].company, "IBM")
        self.assertTrue(all(j.description == "" for j in jobs))  # the listing has only boilerplate: scored on titles
        [(url, body, _)] = self.web.requests
        self.assertEqual((url, body["post_filter"], body["from"]), (poller.IBM_SEARCH, {"term": {"field_keyword_05": "Canada"}}, 0))

    def test_the_real_atlassian_sample_keeps_its_canadian_jobs(self):
        self.web.routes[poller.ATLASSIAN_LISTINGS] = fixture("atlassian_listings.json")
        jobs = poller.fetch_board(ATLASSIAN)
        self.assertEqual((len(jobs), jobs.listed), (3, 5))  # Manila and Bengaluru are left out
        for job in jobs:
            self.assertEqual(job.location, "Canada (Remote)")
            self.assertEqual(job.details_url, f"https://www.atlassian.com/company/careers/details/{job.id}")
            self.assertIn(".icims.com/jobs/" + job.id, job.apply_url)
            self.assertIsNone(job.posted_at)  # Atlassian publishes no posting dates
            self.assertTrue(job.description, job)

    def test_each_has_one_fixed_slug(self):
        def problems(company, slug):
            return poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [{**company, "slug": slug}]})
        for company in (AMAZON, IBM, ATLASSIAN):
            self.assertEqual(problems(company, company["slug"]), [])
            self.assertEqual(poller.board_key(company), f"{company['ats']}/{company['slug']}")
            for bad in ("", "www." + company["slug"], "acme", 5):
                self.assertTrue(any(f'slug must be "{company["slug"]}"' in p for p in problems(company, bad)), bad)

    def test_links_must_stay_on_the_employers_site(self):
        job = amazon_job(1, "Senior Java Developer")
        job["url_next_step"] = "https://evil.example/amazon.jobs/apply"
        [parsed] = poller.parse_jobs("amazon", AMAZON, [job])
        self.assertEqual(parsed.apply_url, "https://www.amazon.jobs/en/jobs/1/x")  # the job page instead
        hits = [ibm_hit(1, "Developer"), ibm_hit(2, "Developer")]
        hits[0]["_source"]["url"] = "http://careers.ibm.com/careers/JobDetail?jobId=1"
        self.assertEqual([j.id for j in poller.parse_jobs("ibm", IBM, hits)], ["2"])
        odd = [ibm_hit(1, "Developer"), ibm_hit(2, "Developer")]
        odd[0]["_source"]["url"] = "https://careers.ibm.com/job/1"  # no jobId: the search's own id instead
        self.assertEqual([j.id for j in poller.parse_jobs("ibm", IBM, odd)], ["h1", "2"])
        job = amazon_job(4, "Senior Java Developer")
        job.update(url_next_step={"href": "x"}, locations=[])  # odd types: the job page, the summary location
        [parsed] = poller.parse_jobs("amazon", AMAZON, [job])
        self.assertEqual((parsed.apply_url, parsed.location), ("https://www.amazon.jobs/en/jobs/4/x", "Toronto, Ontario, Canada"))
        listing = atlassian_job(3, "Developer")
        listing["applyUrl"] = "https://icims.com.evil.example/apply"
        [parsed] = poller.parse_jobs("atlassian", ATLASSIAN, [listing])
        self.assertEqual(parsed.apply_url, parsed.details_url)

    def test_amazon_and_ibm_are_read_page_by_page_to_their_totals(self):
        amazon_serve(self.web, [amazon_job(i, f"Developer {i}") for i in range(1, 231)])
        self.assertEqual(len(poller.fetch_board(AMAZON)), 230)
        self.assertEqual(self.web.calls, [amazon_url(0), amazon_url(100), amazon_url(200)])
        ibm_serve(self.web, [ibm_hit(i, f"Developer {i}") for i in range(1, 151)])
        self.assertEqual(len(poller.fetch_board(IBM)), 150)
        self.assertEqual([body["from"] for url, body, _ in self.web.requests if url == poller.IBM_SEARCH], [0, 100])

    def test_a_short_listing_or_one_over_the_cap_is_an_error(self):
        amazon_serve(self.web, [amazon_job(i, f"Developer {i}") for i in range(1, 101)], hits=150)
        self.web.routes[amazon_url(100)] = {"hits": 150, "jobs": []}
        with self.assertRaisesRegex(poller.FetchError, "listed 100 of 150"):
            poller.fetch_board(AMAZON)
        ibm_serve(self.web, [ibm_hit(1, "Developer")], total=poller.IBM_MAX_POSTINGS + 1)
        with self.assertRaisesRegex(poller.FetchError, "over 300"):
            poller.fetch_board(IBM)

    def test_a_changed_api_shape_is_an_error_not_an_empty_board(self):
        amazon = [amazon_job(i, "Developer") for i in range(1, 7)]
        ibm = [ibm_hit(i, "Developer") for i in range(1, 7)]
        atlassian = [atlassian_job(i, "Developer") for i in range(1, 7)]
        changes = {
            "amazon jobs renamed": (AMAZON, {amazon_url(): {"hits": 6, "results": amazon}}),
            "amazon hits gone": (AMAZON, {amazon_url(): {"jobs": amazon}}),
            "amazon ids renamed": (AMAZON, {amazon_url(): {"hits": 6, "jobs": renamed(amazon, "id_icims", "id")}}),
            "amazon titles renamed": (AMAZON, {amazon_url(): {"hits": 6, "jobs": renamed(amazon, "title", "name")}}),
            "amazon locations gone": (AMAZON, {amazon_url(): {"hits": 6, "jobs": without(amazon, "locations", "normalized_location")}}),
            "ibm sources gone": (IBM, {poller.IBM_SEARCH: {"hits": {"total": {"value": 6}, "hits": without(ibm, "_source")}}}),
            "ibm total gone": (IBM, {poller.IBM_SEARCH: {"hits": {"hits": ibm}}}),
            "ibm links renamed": (IBM, {poller.IBM_SEARCH: {"hits": {"total": {"value": 6}, "hits": [
                {**h, "_source": renamed([h["_source"]], "url", "link")[0]} for h in ibm]}}}),
            "atlassian not a list": (ATLASSIAN, {poller.ATLASSIAN_LISTINGS: {"jobs": atlassian}}),
            "atlassian ids renamed": (ATLASSIAN, {poller.ATLASSIAN_LISTINGS: renamed(atlassian, "id", "uid")}),
            "atlassian titles renamed": (ATLASSIAN, {poller.ATLASSIAN_LISTINGS: renamed(atlassian, "title", "name")}),
            "atlassian locations gone": (ATLASSIAN, {poller.ATLASSIAN_LISTINGS: without(atlassian, "locations")}),
        }
        for change, (company, routes) in changes.items():
            with self.subTest(change=change):
                self.web.routes.update(routes)
                with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                    poller.fetch_board(company)

    def test_genuinely_empty_boards_are_not_errors(self):
        amazon_serve(self.web, [])
        ibm_serve(self.web, [])
        self.web.routes[poller.ATLASSIAN_LISTINGS] = []
        for company in (AMAZON, IBM, ATLASSIAN):
            self.assertEqual(poller.fetch_board(company), [], company["name"])

    def test_new_postings_alert(self):
        self.write_config(companies=[AMAZON, IBM, ATLASSIAN])
        amazon_serve(self.web, [amazon_job(1, "Area Manager")])
        ibm_serve(self.web, [ibm_hit(1, "Sales Account Executive")])
        self.web.routes[poller.ATLASSIAN_LISTINGS] = [atlassian_job(1, "Product Designer")]
        self.seed()
        amazon_serve(self.web, [amazon_job(2, "Senior Software Engineer, Backend"), amazon_job(1, "Area Manager")])
        ibm_serve(self.web, [ibm_hit(2, "Confluent - Senior Software Developer", city="Multiple Cities", work="Remote"),
                             ibm_hit(1, "Sales Account Executive")])
        self.web.routes[poller.ATLASSIAN_LISTINGS] = [atlassian_job(2, "Senior Backend Software Engineer"),
                                                      atlassian_job(1, "Product Designer")]
        self.poll()
        texts = {t.split("\n")[0]: t for t in self.texts()}
        self.assertEqual(len(self.tg.sent), 3, list(texts))
        amazon = next(t for head, t in texts.items() if "Amazon" in head)
        self.assertIn("🧩 java · kafka · payments", amazon)
        confluent = next(t for head, t in texts.items() if "Confluent" in head)
        self.assertTrue(confluent.startswith("✅ <b>Confluent</b> · Senior Software Developer\n📍 Remote · Canada"), confluent)
        self.assertIn("title only", confluent)
        atlassian = next(t for head, t in texts.items() if "Atlassian" in head)
        self.assertIn("Senior Backend Software Engineer", atlassian)
        apply = {p["reply_markup"]["inline_keyboard"][0][0]["url"] for p in self.tg.sent}
        self.assertEqual(apply, {"https://account.amazon.jobs/jobs/2/apply",
                                 "https://careers.ibm.com/careers/JobDetail?jobId=2",
                                 "https://careers-americas.icims.com/jobs/2/x/job?mode=apply"})

    def test_atlassians_whole_list_is_read_about_hourly(self):
        self.write_config(companies=[ATLASSIAN])
        self.web.routes[poller.ATLASSIAN_LISTINGS] = [atlassian_job(1, "Senior Backend Software Engineer")]
        with mock.patch.object(poller, "ATLASSIAN_EVERY", timedelta(minutes=55)):
            self.poll()
            self.web.calls.clear()
            self.poll(NOW + timedelta(minutes=30))
            self.assertNotIn(poller.ATLASSIAN_LISTINGS, self.web.calls)
            self.poll(NOW + timedelta(minutes=60))
            self.assertIn(poller.ATLASSIAN_LISTINGS, self.web.calls)


class JsonLdTests(PollerTestCase):
    """Intuit, Moody's (Radancy), Mackenzie, Kinaxis (iCIMS) and OpenText (Phenom): a careers site's sitemap lists its
    job pages, and each page's JSON-LD describes the job."""

    def setUp(self):
        super().setUp()
        self.write_config(companies=[INTUIT, MACKENZIE])

    def test_a_radancy_sitemap_lists_jobs_with_their_city(self):
        self.web.routes[INTUIT_MAP] = fixture_bytes("jsonld_radancy_sitemap.xml")
        jobs = poller.fetch_board(INTUIT)
        self.assertEqual(len(jobs), 5)  # the home and category pages are not jobs
        ios = next(j for j in jobs if j.id == "104048618704")
        self.assertEqual((ios.title, ios.location, ios.partial_location), ("Swe 1 Mobile Developer Native Ios", "Toronto", False))
        self.assertEqual(ios.apply_url, "https://jobs.intuit.com/job/toronto/swe-1-mobile-developer-native-ios/27595/104048618704")
        self.assertEqual((ios.details_url, ios.lookup_url), (ios.apply_url, ios.apply_url))
        self.assertEqual({j.location for j in jobs}, {"Toronto", "Bengaluru", "Mountain View"})

    def test_an_icims_sitemap_lists_jobs_whose_place_is_on_their_page(self):
        self.web.routes[MACKENZIE_MAP] = fixture_bytes("jsonld_icims_sitemap.xml")
        jobs = poller.fetch_board(MACKENZIE)  # no places yet, which is not a broken board
        self.assertEqual([j.id for j in jobs], ["6011", "6071", "5769", "5776"])
        pam = jobs[1]
        self.assertEqual(pam.title, "Platform Engineering Lead Privileged Access Management (pam) Vault Engineer")
        self.assertEqual((pam.location, pam.partial_location), ("", True))
        self.assertTrue(pam.apply_url.endswith("-vault-engineer/job?mode=apply"))
        self.assertTrue(pam.lookup_url.endswith("-vault-engineer/job?in_iframe=1"))
        self.assertEqual(pam.posted_at, toronto_day(2026, 12, 4))  # its <lastmod>, until its page gives datePosted

    def test_job_pages_give_the_real_title_place_day_and_description(self):
        radancy = poller.jsonld_posting(fixture_bytes("jsonld_radancy_job.html"))
        job = make_job(ats="jsonld", title="Senior Staff Software Developer", location="Toronto")
        poller.apply_jsonld_posting(job, radancy)
        self.assertEqual((job.title, job.location), ("Senior Staff Software Developer", "Toronto, Ontario, Canada"))
        self.assertEqual(job.posted_at, toronto_day(2026, 8, 11))
        self.assertGreater(len(job.description), 1000)
        self.assertNotIn("<", job.description)
        icims = poller.jsonld_posting(fixture_bytes("jsonld_icims_job.html"))
        job = make_job(ats="jsonld", title="Platform Engineering Lead", location="", partial_location=True)
        poller.apply_jsonld_posting(job, icims)
        self.assertEqual(job.title, "Platform Engineering Lead - Privileged Access Management (PAM) Vault Engineer")
        self.assertEqual((job.location, job.partial_location), ("Greater Toronto Area, ON, Canada", False))
        self.assertEqual(job.posted_at, toronto_day(2026, 12, 4))
        self.assertIsNone(poller.jsonld_posting(b"<html><script type='application/ld+json'>{oops</script></html>"))

    def test_slugs_are_the_careers_host(self):
        def problems(slug):
            return poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [{**INTUIT, "slug": slug}]})
        for good in ("jobs.intuit.com", "https://jobs.intuit.com/search-jobs?k=java"):
            self.assertEqual(problems(good), [])
            self.assertEqual(poller.board_key({**INTUIT, "slug": good}), "jsonld/jobs.intuit.com")
        for bad in ("", "jobs intuit", 5):
            self.assertTrue(any("careers site's host" in p for p in problems(bad)), bad)

    def test_a_changed_sitemap_is_an_error_and_an_empty_one_is_not(self):
        for change, payload in {"not XML": b"<html><body>Maintenance", "an RSS feed": b"<rss><channel/></rss>"}.items():
            with self.subTest(change=change):
                self.web.routes[INTUIT_MAP] = payload
                with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                    poller.fetch_board(INTUIT)
        self.web.routes[INTUIT_MAP] = sitemap("https://evil.example/job/toronto/x/1/2")
        with self.assertRaisesRegex(poller.FetchError, "points off the careers site"):  # the site moved: not "no jobs"
            poller.fetch_board(INTUIT)
        self.web.routes[INTUIT_MAP] = sitemap("https://jobs.intuit.com", intuit_job(1, "developer"),
                                              "https://evil.example/job/toronto/x/1/2")
        self.assertEqual([j.id for j in poller.fetch_board(INTUIT)], ["1"])  # links off the site are never jobs
        self.web.routes[INTUIT_MAP] = sitemap("https://jobs.intuit.com")
        self.assertEqual(poller.fetch_board(INTUIT), [])

    def test_only_new_roles_that_pass_the_rules_have_their_page_read(self):
        self.web.routes[INTUIT_MAP] = sitemap(intuit_job(1, "payroll-specialist"))
        self.web.routes[MACKENZIE_MAP] = sitemap(mackenzie_job(1, "district-sales-associate"))
        self.seed()
        toronto, bengaluru = intuit_job(2, "senior-backend-developer"), intuit_job(3, "senior-backend-developer", "bengaluru")
        mack, mack_sales = mackenzie_job(2, "senior-software-engineer-%28investments%29"), mackenzie_job(3, "sales-associate")
        self.web.routes[INTUIT_MAP] = sitemap(intuit_job(1, "payroll-specialist"), toronto, bengaluru, intuit_job(4, "marketing-lead"))
        self.web.routes[MACKENZIE_MAP] = sitemap(mackenzie_job(1, "district-sales-associate"), mack, mack_sales)
        self.web.routes[toronto] = jsonld_page("Senior Backend Developer (Payments)")
        self.web.routes[mack + "?in_iframe=1"] = jsonld_page("Senior Software Engineer (Investments)", ("Greater Toronto Area", "ON", "CA"))
        self.web.calls.clear()
        self.poll()
        self.assertEqual(sorted(u for u in self.web.calls if "sitemap" not in u), sorted([toronto, mack + "?in_iframe=1"]))
        texts = self.texts()
        self.assertEqual(len(texts), 2, texts)
        intuit = next(t for t in texts if "Intuit" in t)
        self.assertTrue(intuit.startswith("🔥 <b>Intuit</b> · Senior Backend Developer (Payments)"), intuit)
        self.assertIn("🧩 java · kafka · payments", intuit)
        mackenzie = next(t for t in texts if "Mackenzie" in t)
        self.assertIn("📍 Toronto", mackenzie)  # "Greater Toronto Area": its page named the place
        self.assertEqual(self.board("jsonld/jobs.intuit.com")["jobs"].keys(), {"1", "2", "3", "4"})

    def test_the_first_look_lists_only_roles_whose_page_dates_them_recent(self):
        old, new = intuit_job(1, "senior-backend-developer"), intuit_job(2, "senior-java-developer")
        self.web.routes[INTUIT_MAP] = sitemap(old, new)
        self.web.routes[MACKENZIE_MAP] = sitemap()
        self.web.routes[old] = jsonld_page("Senior Backend Developer", posted="2026-08-11")
        self.web.routes[new] = jsonld_page("Senior Java Developer", posted=(NOW - timedelta(days=2)).date().isoformat())
        self.poll()
        [first_look] = self.texts()
        self.assertIn("Senior Java Developer", first_look)
        self.assertNotIn("Senior Backend Developer", first_look)  # months old, though undated until its page was read
        self.assertIn("2 matching roles open", first_look)
        self.assertNotIn("no posting dates", first_look)

    def test_a_page_that_cannot_be_read_leaves_an_icims_role_for_the_next_run(self):
        self.web.routes[MACKENZIE_MAP] = sitemap()
        self.web.routes[INTUIT_MAP] = sitemap()
        self.seed()
        mack = mackenzie_job(2, "senior-software-engineer")
        self.web.routes[MACKENZIE_MAP] = sitemap(mack)
        self.web.routes[mack + "?in_iframe=1"] = poller.FetchError("HTTP 503", 503, transient=True)
        self.poll()
        self.assertEqual(self.tg.sent, [])
        self.assertNotIn("2", self.board("jsonld/careersen-mackenzieinvestments.icims.com")["jobs"])  # undecided
        self.web.routes[mack + "?in_iframe=1"] = jsonld_page("Senior Software Engineer", ("Toronto", "ON", "CA"))
        self.poll()
        [alert] = self.texts()
        self.assertIn("Senior Software Engineer", alert)

    def test_a_phenom_sitemap_lists_jobs_whose_place_is_on_their_page(self):
        self.web.routes[OPENTEXT_MAP] = fixture_bytes("jsonld_phenom_sitemap.xml")
        jobs = poller.fetch_board(OPENTEXT)  # the home and country pages are not jobs
        self.assertEqual([j.id for j in jobs], ["52474", "53410", "28667", "54027"])
        java = jobs[0]
        self.assertEqual((java.title, java.location, java.partial_location), ("Senior Software Developer Java", "", True))
        url = "https://careers.opentext.com/us/en/job/52474/Senior-Software-Developer-Java"
        self.assertEqual((java.apply_url, java.details_url, java.lookup_url), (url, url, url))  # its page has the Apply button
        self.assertEqual(java.posted_at, toronto_day(2026, 12, 4))  # its <lastmod>, until its page gives datePosted
        posting = poller.jsonld_posting(fixture_bytes("jsonld_phenom_job.html"))
        poller.apply_jsonld_posting(java, posting)  # one jobLocation, not a list
        self.assertEqual((java.title, java.location, java.partial_location),
                         ("Senior Software Developer (Java)", "Richmond Hill, Ontario, Canada", False))
        self.assertEqual(java.posted_at, toronto_day(2026, 11, 22))
        self.assertIn("Java", java.description)
        self.web.routes[OPENTEXT_MAP] = sitemap("https://careers.opentext.com/global/en/job/R0077739/Software-Engineer-3")
        self.assertEqual([j.id for j in poller.fetch_board(OPENTEXT)], ["R0077739"])  # other locales, lettered ids

    def test_a_sitemap_split_into_parts_is_read_whole_or_fails(self):
        thermo = {"name": "Thermo Fisher", "ats": "jsonld", "slug": "jobs.thermofisher.com"}
        site = "https://jobs.thermofisher.com"
        parts = [f"{site}/global/en/sitemap{n}.xml" for n in (1, 2)]

        def index(*urls):
            return sitemap(*urls).replace(b"urlset", b"sitemapindex").replace(b"url>", b"sitemap>")

        java, devops = (f"{site}/global/en/job/R-0136{n}/{title}" for n, title in ((7743, "Java-Developer"), (1611, "DevOps-Engineer")))
        self.web.routes.update({f"{site}/sitemap.xml": index(*parts), parts[0]: sitemap(f"{site}/global/en", java),
                                parts[1]: sitemap(java, devops)})
        jobs = poller.fetch_board(thermo)
        self.assertEqual([(j.id, j.title) for j in jobs],  # hyphenated ids; a link in two parts is one job
                         [("R-01367743", "Java Developer"), ("R-01361611", "DevOps Engineer")])
        self.web.routes[parts[1]] = poller.FetchError("HTTP 503", 503, transient=True)
        with self.assertRaisesRegex(poller.FetchError, "HTTP 503"):  # never half a list
            poller.fetch_board(thermo)
        for bad in (index(), index(parts[0], "https://evil.example/sitemap.xml")):
            self.web.routes[f"{site}/sitemap.xml"] = bad
            with self.assertRaisesRegex(poller.FetchError, "sitemap index"):
                poller.fetch_board(thermo)

    def test_a_big_new_site_leaves_lookup_time_for_the_other_boards(self):
        self.write_config(companies=[OPENTEXT])
        roles = [f"https://careers.opentext.com/us/en/job/{n}/Senior-Java-Developer" for n in range(5)]
        self.web.routes[OPENTEXT_MAP] = sitemap(*roles)
        self.web.routes.update({role: jsonld_page("Senior Java Developer", ("Pune", "", "IN")) for role in roles})
        closed = [f"https://careers.opentext.com/us/en/job/9{n}/Senior-Java-Developer" for n in range(3)]
        self.web.routes[OPENTEXT_MAP] = sitemap(*closed, *roles)
        self.web.routes.update({page: b"<html></html>" for page in closed})  # unreadable: they never use up the cap
        recorded = []
        with mock.patch.object(poller, "JSONLD_PAGES", 2):
            for _ in range(3):  # the rest wait for the next runs, and none is read twice
                self.poll()
                recorded.append(len(self.board("jsonld/careers.opentext.com")["jobs"]))
        self.assertEqual(recorded, [2, 4, 5])
        self.assertEqual(sorted(u for u in self.web.calls if u in roles), roles)

    def test_a_closed_phenom_role_without_a_job_posting_waits_for_the_next_run(self):
        self.write_config(companies=[OPENTEXT])
        self.web.routes[OPENTEXT_MAP] = sitemap()
        self.seed()
        role = "https://careers.opentext.com/us/en/job/52474/Senior-Software-Developer-Java"
        self.web.routes[OPENTEXT_MAP] = sitemap(role)
        self.web.routes[role] = b'<html><head><script type="application/ld+json"></script></head></html>'  # its "expired" page
        self.poll()
        self.assertEqual(self.tg.sent, [])
        self.assertNotIn("52474", self.board("jsonld/careers.opentext.com")["jobs"])  # undecided, never "not in Canada"
        self.web.routes[role] = jsonld_page("Senior Software Developer (Java)", ("Toronto", "Ontario", "CAN"),
                                            posted=NOW.date().isoformat())
        self.poll()
        [alert] = self.texts()
        self.assertTrue(alert.startswith("🔥 <b>OpenText</b> · Senior Software Developer (Java)"), alert)
        self.assertIn("📍 Toronto", alert)


class AmdShopifyTests(PollerTestCase):
    """AMD (its careers site's Canada search, descriptions included) and Shopify (its careers sitemap, then a new
    role's page for its place)."""

    def test_the_real_amd_sample_parses_into_complete_postings(self):
        self.web.routes[amd_url()] = fixture("amd_jobs.json")
        jobs = poller.fetch_board(AMD)
        self.assertEqual((len(jobs), jobs.listed), (4, 4))
        by_id = {j.id: j for j in jobs}
        gpu = by_id["93064"]
        self.assertEqual((gpu.title, gpu.location), ("Senior Software Engineer - GPU Profiling Tools", "Markham, Ontario, Canada"))
        self.assertEqual(gpu.apply_url, "https://canadacareers-amd.icims.com/jobs/93064/login")
        self.assertEqual(gpu.details_url, "https://careers.amd.com/jobs/93064?lang=en-us")
        self.assertEqual(gpu.posted_at, datetime(2026, 10, 5, 16, 36, tzinfo=timezone.utc))
        self.assertEqual(by_id["97103"].location, "Vancouver, British Columbia, Canada")
        for job in jobs:
            self.assertTrue(job.description and "<" not in job.description, job)
        self.assertEqual(self.web.calls, [amd_url()])

    def test_amd_is_read_page_by_page_and_keeps_only_canada(self):
        amd_serve(self.web, [amd_job(i, f"Developer {i}") for i in range(1, 151)])
        self.assertEqual(len(poller.fetch_board(AMD)), 150)
        self.assertEqual(self.web.calls, [amd_url(1), amd_url(2)])
        amd_serve(self.web, [amd_job(1, "Developer"), amd_job(2, "Developer"), amd_job(3, "Developer", "AUSTIN", "Texas", "US")])
        jobs = poller.fetch_board(AMD)
        self.assertEqual(([j.id for j in jobs], jobs.listed), (["1", "2"], 3))
        amd_serve(self.web, [amd_job(1, "Developer")], total=poller.AMD_MAX_POSTINGS + 1)
        with self.assertRaisesRegex(poller.FetchError, "over 400"):
            poller.fetch_board(AMD)

    def test_the_real_shopify_samples_give_each_role_its_page(self):
        self.web.routes[poller.SHOPIFY_SITEMAP] = fixture_bytes("shopify_sitemap.xml")
        jobs = poller.fetch_board(SHOPIFY)
        self.assertEqual(len(jobs), 4)
        ml = next(j for j in jobs if j.id == "62d779d3-51c8-4b0a-ab2e-1a440276bb37")
        url = "https://www.shopify.com/careers/applied-machine-learning-engineering-managers_62d779d3-51c8-4b0a-ab2e-1a440276bb37"
        self.assertEqual((ml.title, ml.location, ml.partial_location), ("Applied Machine Learning Engineering Managers", "", True))
        self.assertEqual((ml.apply_url, ml.details_url, ml.lookup_url), (url, url, url))
        self.assertEqual(ml.posted_at, toronto_day(2026, 3, 26))  # its <lastmod>, until its page gives datePosted
        poller.apply_microdata_posting(ml, poller.shopify_posting(fixture_bytes("shopify_job.html")))
        self.assertEqual((ml.location, ml.partial_location), ("Remote - Americas", False))
        self.assertEqual(ml.posted_at, toronto_day(2026, 3, 26))
        self.assertTrue(ml.description.startswith("Welcome to Shopify's engine room"), ml.description[:80])
        self.assertIn("pair programming", ml.description)
        self.assertIsNone(poller.shopify_posting(b"<html><body>Page not found</body></html>"))

    def test_microdata_reads_content_attributes_and_element_text(self):
        reader = poller.Microdata()
        reader.feed('<div itemscope><span itemprop="title" content="Dev"></span><img src=x><div itemprop="description">'
                    '<p>Java<br/>and <b>Kafka</b></p><hr></div><p itemprop="note">left open')
        reader.close()
        self.assertEqual(reader.props, {"title": ["Dev"], "description": ["Java and Kafka"], "note": ["left open"]})
        reader = poller.Microdata()  # unclosed <p> and <li>, and a stray end tag, end with their element
        reader.feed('<div itemprop="description"><p>Java<li>Kafka</span></div><footer>Shopify Payments, Spring</footer>')
        reader.close()
        self.assertEqual(reader.props, {"description": ["Java Kafka"]})
        posting = poller.shopify_posting(b'<span itemprop="title" content="Dev"></span><div itemprop="description">'
                                         b'Use List&lt;String&gt; daily</div>')
        job = make_job(ats="shopify", location="", partial_location=True)
        poller.apply_microdata_posting(job, posting)
        self.assertEqual(job.description, "Use List<String> daily")  # unescaped once, not stripped as a tag

    def test_each_has_one_fixed_slug(self):
        for company in (AMD, SHOPIFY):
            self.assertEqual(poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [company]}), [])
            self.assertEqual(poller.board_key(company), f"{company['ats']}/{company['slug']}")
            bad = poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [{**company, "slug": "acme"}]})
            self.assertTrue(any(f'slug must be "{company["slug"]}"' in p for p in bad), bad)

    def test_a_changed_api_shape_is_an_error_not_an_empty_board(self):
        amd = [amd_job(i, "Developer") for i in range(1, 7)]
        changes = {
            "amd jobs renamed": (AMD, {amd_url(): {"results": [{"data": j} for j in amd], "totalCount": 6}}),
            "amd count gone": (AMD, {amd_url(): {"jobs": [{"data": j} for j in amd]}}),
            "amd data unwrapped": (AMD, {amd_url(): {"jobs": amd, "totalCount": 6}}),
            "amd ids renamed": (AMD, {amd_url(): {"jobs": [{"data": j} for j in renamed(amd, "req_id", "id")], "totalCount": 6}}),
            "amd countries gone": (AMD, {amd_url(): {"jobs": [{"data": j} for j in without(amd, "country_code")], "totalCount": 6}}),
            "shopify not XML": (SHOPIFY, {poller.SHOPIFY_SITEMAP: b"<html><body>Maintenance"}),
            "shopify job links changed": (SHOPIFY, {poller.SHOPIFY_SITEMAP: sitemap(
                "https://www.shopify.com/careers/jobs/senior-developer", "https://www.shopify.com/careers/jobs/data-engineer")}),
            "shopify moved": (SHOPIFY, {poller.SHOPIFY_SITEMAP: sitemap(
                shopify_job("senior-developer").replace("www.shopify.com", "careers.example"))}),
        }
        for change, (company, routes) in changes.items():
            with self.subTest(change=change):
                self.web.routes.update(routes)
                with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                    poller.fetch_board(company)

    def test_genuinely_empty_boards_are_not_errors(self):
        amd_serve(self.web, [])
        self.web.routes[poller.SHOPIFY_SITEMAP] = sitemap()
        for company in (AMD, SHOPIFY):
            self.assertEqual(poller.fetch_board(company), [], company["name"])

    def test_new_postings_alert_and_only_a_passing_shopify_role_has_its_page_read(self):
        self.write_config(companies=[AMD, SHOPIFY])
        amd_serve(self.web, [amd_job(1, "Physical Design Engineer")])
        self.web.routes[poller.SHOPIFY_SITEMAP] = sitemap(shopify_job("account-executive", "1" * 8 + "-1111-1111-1111-" + "1" * 12))
        self.seed()
        backend = shopify_job("senior-backend-developer-payments")
        sales = shopify_job("account-manager", "2" * 8 + "-2222-2222-2222-" + "2" * 12)
        amd_serve(self.web, [amd_job(2, "Senior Software Engineer, Backend"), amd_job(1, "Physical Design Engineer")])
        self.web.routes[poller.SHOPIFY_SITEMAP] = sitemap(backend, sales)
        self.web.routes[backend] = shopify_page("Senior Backend Developer, Payments", posted=NOW.date().isoformat())
        self.web.calls.clear()
        self.poll()
        self.assertEqual([u for u in self.web.calls if u not in (poller.SHOPIFY_SITEMAP, amd_url())], [backend])
        texts = self.texts()
        self.assertEqual(len(texts), 2, texts)
        amd = next(t for t in texts if "AMD" in t)
        self.assertTrue(amd.startswith("🔥 <b>AMD</b> · Senior Software Engineer, Backend\n📍 Toronto"), amd)
        shopify = next(t for t in texts if "Shopify" in t)
        self.assertTrue(shopify.startswith("🔥 <b>Shopify</b> · Senior Backend Developer, Payments\n📍 Remote · Canada"), shopify)
        self.assertIn("🧩 java · kafka · payments", shopify)
        apply = {p["reply_markup"]["inline_keyboard"][0][0]["url"] for p in self.tg.sent}
        self.assertEqual(apply, {"https://canadacareers-amd.icims.com/jobs/2/login", backend})

    def test_amds_listing_is_read_about_every_third_run(self):
        self.write_config(companies=[AMD])
        amd_serve(self.web, [amd_job(1, "Senior Software Engineer, Backend")])
        with mock.patch.object(poller, "FEED_EVERY", timedelta(minutes=25)):
            self.poll()
            self.web.calls.clear()
            self.poll(NOW + timedelta(minutes=10))
            self.assertNotIn(amd_url(), self.web.calls)
            self.poll(NOW + timedelta(minutes=30))
            self.assertIn(amd_url(), self.web.calls)


class RecruiteeTests(PollerTestCase):
    """Recruitee careers sites (Huawei Canada): every published offer, with its places and description, in one feed."""

    def test_the_real_sample_parses_into_complete_postings(self):
        self.web.routes[HUAWEI_FEED] = fixture("recruitee_offers.json")
        jobs = poller.fetch_board(HUAWEI)
        self.assertEqual(len(jobs), 4)
        by_id = {j.id: j for j in jobs}
        security = by_id["2683639"]
        self.assertEqual((security.title, security.location), ("Research Engineer - AI Data Security",
                                                               "Waterloo, Ontario, Canada | Markham, Ontario, Canada"))
        self.assertEqual(security.details_url, "https://huaweicanada.recruitee.com/o/research-engineer-ai-data-security")
        self.assertEqual(security.apply_url, security.details_url + "/c/new")
        self.assertEqual(security.posted_at, datetime(2026, 7, 21, 20, 26, 48, tzinfo=timezone.utc))
        self.assertEqual(by_id["2852954"].location, "Montréal, Quebec, Canada")
        for job in jobs:
            self.assertTrue(job.description and "<" not in job.description, job)

    def test_slugs_name_the_careers_subdomain(self):
        def problems(slug):
            return poller.validate_config({**copy.deepcopy(BASE_CONFIG), "companies": [{**HUAWEI, "slug": slug}]})
        self.assertEqual(problems("huaweicanada"), [])
        self.assertEqual(poller.board_key(HUAWEI), "recruitee/huaweicanada")
        for bad in ("", "evil.example/x?", "a b", 5):
            self.assertTrue(problems(bad), bad)
        self.assertEqual(poller.ENDPOINTS["recruitee"].format(slug="huaweicanada"), HUAWEI_FEED)

    def test_links_must_stay_on_recruitee(self):
        offer = recruitee_offer(1, "Senior Java Developer")
        offer.update(careers_url="https://evil.example/o/x", careers_apply_url="http://huaweicanada.recruitee.com/o/x/c/new")
        [job] = poller.parse_jobs("recruitee", HUAWEI, {"offers": [offer]})
        self.assertEqual((job.details_url, job.apply_url), ("https://huaweicanada.recruitee.com/o/senior-java-developer",) * 2)

    def test_a_changed_api_shape_is_an_error_and_an_empty_feed_is_not(self):
        offers = [recruitee_offer(i, "Developer") for i in range(1, 7)]
        for change, payload in {"offers renamed": {"jobs": offers}, "ids renamed": {"offers": renamed(offers, "id", "uid")},
                                "titles renamed": {"offers": renamed(offers, "title", "name")},
                                "places gone": {"offers": without(offers, "locations", "location")},
                                "an error page": "<html>Maintenance</html>"}.items():
            with self.subTest(change=change):
                self.web.routes[HUAWEI_FEED] = payload
                with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                    poller.fetch_board(HUAWEI)
        self.web.routes[HUAWEI_FEED] = {"offers": []}
        self.assertEqual(poller.fetch_board(HUAWEI), [])

    def test_a_feed_that_suddenly_lists_less_than_half_is_a_failure_not_closed_jobs(self):
        self.write_config(companies=[HUAWEI])
        offers = [recruitee_offer(i, f"Senior Java Developer {i}") for i in range(1, 26)]
        self.web.routes[HUAWEI_FEED] = {"offers": offers}
        self.seed()
        seen = set(self.board("recruitee/huaweicanada")["jobs"])
        self.web.routes[HUAWEI_FEED] = {"offers": offers[:5]}  # a cut-short feed (Shopify's sitemap is guarded alike)
        self.poll()
        board = self.board("recruitee/huaweicanada")
        self.assertEqual((board["fails"], set(board["jobs"])), (1, seen))
        self.assertIn("unexpected payload", board["last_error"])

    def test_a_new_offer_alerts(self):
        self.write_config(companies=[HUAWEI])
        self.web.routes[HUAWEI_FEED] = {"offers": [recruitee_offer(1, "Procurement Assistant")]}
        self.seed()
        self.web.routes[HUAWEI_FEED] = {"offers": [recruitee_offer(2, "Senior Software Engineer, Backend",
                                                                   (("Montréal ", "Quebec"), ("Toronto", "Ontario"))),
                                                   recruitee_offer(1, "Procurement Assistant")]}
        self.poll()
        [alert] = self.texts()
        self.assertTrue(alert.startswith("✅ <b>Huawei Canada</b> · Senior Software Engineer, Backend\n📍 Toronto"), alert)
        self.assertEqual(self.tg.sent[0]["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://huaweicanada.recruitee.com/o/senior-software-engineer-backend/c/new")


class GoogleTests(PollerTestCase):
    """Google: the newest Toronto-area roles, from the first page of its careers search (robots.txt allows only that)."""

    def setUp(self):
        super().setUp()
        self.write_config(companies=[GOOGLE])

    def test_the_real_sample_parses_into_complete_postings(self):
        self.web.routes[poller.GOOGLE_RESULTS] = fixture_bytes("google_results.html")
        jobs = poller.fetch_board(GOOGLE)
        self.assertEqual(len(jobs), 4)
        for job in jobs:
            self.assertTrue(job.id.isdigit() and job.title and job.description and job.posted_at, job)
            self.assertTrue(job.apply_url.startswith("https://www.google.com/about/careers/applications/signin?jobId="))
            self.assertEqual(job.details_url, f"https://www.google.com/about/careers/applications/jobs/results/{job.id}")
        forward = next(j for j in jobs if j.title.startswith("Forward Deployed Developer II"))
        self.assertEqual(forward.location, "Toronto, ON, Canada | Waterloo, ON, Canada")
        self.assertEqual(forward.posted_at.date(), datetime(2026, 12, 4).date())

    def test_a_youtube_or_deepmind_role_keeps_that_name(self):
        [job] = poller.parse_jobs("google", GOOGLE, [google_job("1", "Software Engineer", owner="YouTube")])
        self.assertEqual(job.company, "YouTube")

    def test_a_changed_page_is_an_error_and_an_empty_search_is_not(self):
        changes = {"no job data": b"<html>Sorry...</html>",
                   "no count": google_page([]).replace(b"[[], null, 0, 20]", b"{}"),
                   "jobs not a list": google_page([]).replace(b"[[], null, 0, 20]", b'["x", null, 3, 20]'),
                   "ids not text": google_page([[1, "Developer"] + [None] * 13]),
                   "jobs shorter": google_page([["1", "Developer", "https://www.google.com/x"]])}
        for change, payload in changes.items():
            with self.subTest(change=change):
                self.web.routes[poller.GOOGLE_RESULTS] = payload
                with self.assertRaisesRegex(poller.FetchError, "unexpected payload"):
                    poller.fetch_board(GOOGLE)
        self.web.routes[poller.GOOGLE_RESULTS] = google_page([]).replace(b"[[], null, 0, 20]", b"[null, null, 0, 20]")
        self.assertEqual(poller.fetch_board(GOOGLE), [])

    def test_a_role_that_drops_off_the_first_page_stays_in_the_check_in(self):
        self.web.routes[poller.GOOGLE_RESULTS] = google_page([google_job("1", "Account Executive")])
        self.seed()
        self.web.routes[poller.GOOGLE_RESULTS] = google_page([google_job("2", "Sales Engineer, Google Cloud", text="")])
        self.poll()
        self.assertIn("2", self.board("google/google.com")["pending"])  # a weak fit: it waits for the check-in
        self.web.routes[poller.GOOGLE_RESULTS] = google_page([google_job("3", "Account Executive")])  # 2 is on page 2 now
        self.poll()
        self.assertIn("2", self.board("google/google.com")["pending"])

    def test_a_new_role_alerts(self):
        self.web.routes[poller.GOOGLE_RESULTS] = google_page([google_job("1", "Account Executive")])
        self.seed()
        self.web.routes[poller.GOOGLE_RESULTS] = google_page([google_job("2", "Senior Software Engineer, Payments"),
                                                              google_job("1", "Account Executive")])
        self.poll()
        [alert] = self.tg.sent
        self.assertTrue(alert["text"].startswith("🔥 <b>Google</b> · Senior Software Engineer, Payments"), alert["text"])
        self.assertEqual(alert["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://www.google.com/about/careers/applications/signin?jobId=2")


class ReadmeTests(unittest.TestCase):
    """README.md is the user's manual: every board in its company table, and screenshots of today's messages."""

    @classmethod
    def setUpClass(cls):
        cls.readme = (ROOT / "README.md").read_text(encoding="utf-8")
        spec = importlib.util.spec_from_file_location("make_screenshots", ROOT / "docs" / "make_screenshots.py")
        cls.screenshots = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.screenshots)

    def test_every_board_is_in_the_company_table(self):
        companies = real_raw()["companies"]
        self.assertIn(f"**{len(companies)} boards:**", self.readme)
        self.assertIn(f"**{len(companies)} companies**", self.readme)  # the opening paragraph
        table = "\n".join(line for line in self.readme.splitlines() if line.startswith("| **"))
        missing = [c["name"] for c in companies if not re.search(rf"(?<!\w){re.escape(c['name'])}(?!\w)", table)]
        self.assertEqual(missing, [], "add them to the README's company table")

    def test_the_company_table_stars_the_priority_companies(self):
        table = "\n".join(line for line in self.readme.splitlines() if line.startswith("| **"))
        starred = {re.sub(r" \([A-Z]\)$", "", name.strip()) for name in re.findall(r"★ ([^,|]+)", table)}
        self.assertEqual(starred, {c["name"] for c in real_raw()["companies"] if c.get("priority")})

    def test_screenshots_show_the_messages_the_poller_sends_today(self):
        saved = json.loads(self.screenshots.TEXTS.read_text(encoding="utf-8"))
        self.assertEqual(self.screenshots.scene_messages(), saved, "messages changed: run python3 docs/make_screenshots.py")
        for name in saved:
            self.assertTrue((self.screenshots.OUT / f"{name}.png").exists(), name)
        for path in re.findall(r"docs/screenshots/[\w-]+\.png", self.readme):
            self.assertTrue((ROOT / path).exists(), path)

    def test_screenshots_never_show_your_own_referral_secrets(self):
        with mock.patch.dict(os.environ, CANARY):  # what a developer who has them exported would run the script with
            shown = json.dumps(self.screenshots.scene_messages(), ensure_ascii=False)
        for private in HIDDEN:
            self.assertNotIn(private, shown)


class CapacityTests(unittest.TestCase):
    """Adding Workday or Eightfold boards must not push their refresh past what the polls can read in their budget."""

    # requests to read one board, measured 2026-12-08: Workday about 3.8 (facets, then pages of 20); Eightfold 34 for
    # 6 boards (Autodesk and Qualcomm 11 each, HSBC 2: pages of 10)
    REQUESTS_PER_BOARD = {"workday": 4, "eightfold": 6}

    def each_family(self):
        companies = real_raw()["companies"]
        for family, requests in self.REQUESTS_PER_BOARD.items():
            boards = sum(c["ats"] == family for c in companies)
            rules = poller.family_rules(family)
            with self.subTest(family=family):
                yield family, boards, rules, boards * requests * rules.gap

    def test_every_board_is_read_within_45_minutes_of_10_minute_polls(self):
        for family, boards, rules, seconds in self.each_family():
            polls = math.ceil(seconds / rules.run_budget)
            refresh = max(polls * 10, poller.refresh_every(family).total_seconds() / 60 + 10)
            self.assertLessEqual(refresh, 45, f"{boards} {family} boards need {polls} polls: raise its run budget "
                                 "(and check the poll still ends well inside its 10-minute timeout)")

    def test_the_check_has_time_for_every_board(self):
        for family, boards, rules, seconds in self.each_family():
            self.assertLessEqual(seconds, rules.check_budget, f"the check can no longer read every {family} board: raise "
                                 "its check budget (validate.yml times out at 600 s) or split the check")

    def test_a_check_and_a_poll_end_inside_the_workflow_timeouts(self):
        # each family is listed in its own thread, in parallel, so the slowest one sets the time
        rules = [poller.family_rules(family) for family in poller.FAMILIES]
        self.assertLessEqual(max(r.check_budget for r in rules) + 60, 600)  # validate.yml: timeout-minutes: 10
        self.assertLessEqual(max(r.run_budget for r in rules) + poller.LOOKUP_DEADLINE + 60, 600)  # poll.yml: 10 min


class RepoGuardTests(unittest.TestCase):
    """Loop prevention from CLAUDE.md, checked mechanically."""

    def workflow(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def triggers(self, name):
        return self.workflow(name).split("\njobs:")[0]

    def test_poll_runs_only_on_workflow_dispatch(self):
        triggers = self.triggers("poll.yml")
        self.assertIn("workflow_dispatch:", triggers)
        for forbidden in ("push", "pull_request", "schedule"):
            self.assertNotIn(forbidden, triggers)

    def test_validate_runs_only_on_targets_json_pushes_or_manually(self):
        triggers = self.triggers("validate.yml")
        self.assertIn("paths: ['targets.json']", triggers)
        self.assertNotIn("pull_request", triggers)
        workflow = self.workflow("validate.yml")
        self.assertIn("github.event.before", workflow)
        self.assertIn("--check $COMPARE", workflow)

    def test_workflows_pass_the_optional_referral_secrets(self):
        for name in ("poll.yml", "validate.yml"):
            for secret in REFERRAL_SECRETS:
                self.assertIn(f"{secret}: ${{{{ secrets.{secret} }}}}", self.workflow(name), f"{name} must pass {secret}")

    def test_no_dependency_files(self):
        for name in ("requirements.txt", "pyproject.toml", "setup.py", "Pipfile"):
            self.assertFalse((ROOT / name).exists(), name)


if __name__ == "__main__":
    unittest.main()

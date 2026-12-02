"""Tests for poller.py.  No network: HTTP and Telegram are replaced by in-memory fakes."""
import copy
import gzip
import http.client
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import poller

ROOT = Path(__file__).parent
REAL_HTTP_JSON = poller.http_json
REAL_TELEGRAM_POST = poller.telegram_post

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

GH_LIST = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
GH_OFFICES = "https://boards-api.greenhouse.io/v1/boards/acme/offices"
LEVER_LIST = "https://api.lever.co/v0/postings/globex?mode=json"
ASHBY_LIST = "https://api.ashbyhq.com/posting-api/job-board/initech"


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


def fixture(name):
    """A trimmed copy of a real API response, captured 2026-12-01 (see fixtures/)."""
    return json.loads((ROOT / "fixtures" / name).read_text(encoding="utf-8"))


# How each ATS lays out a board, so the same tests run against all three.
BOARDS = {
    "greenhouse": dict(company=ACME, url=GH_LIST, fixture="greenhouse_jobs.json", container="jobs", title="title",
                       location=["location"], links=[]),
    "lever": dict(company=GLOBEX, url=LEVER_LIST, fixture="lever_postings.json", container=None, title="text",
                  location=["categories", "workplaceType", "country"], links=["hostedUrl", "applyUrl"]),
    "ashby": dict(company=INITECH, url=ASHBY_LIST, fixture="ashby_jobs.json", container="jobs", title="title",
                  location=["location", "secondaryLocations", "isRemote", "workplaceType", "address"],
                  links=["jobUrl", "applyUrl"]),
}
NEW_POSTING = {  # a fresh Toronto posting that matches the test config, shaped like each ATS's real postings
    "greenhouse": lambda p: {**p, "id": 9001, "title": "Senior Software Engineer, Backend", "location": {"name": "Toronto, ON"}},
    "lever": lambda p: {**p, "id": "new-1", "text": "Senior Software Engineer, Backend", "categories": {"location": "Toronto"}},
    "ashby": lambda p: {**p, "id": "new-1", "title": "Senior Software Engineer, Backend", "location": "Toronto"},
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
        return payload
    return postings


def clone_postings(postings, count):
    first = postings[0]
    return [{**first, "id": first["id"] + 1000 * i if isinstance(first["id"], int) else f"{first['id']}-{i}"}
            for i in range(count)]


def without(postings, *keys):
    return [{k: v for k, v in p.items() if k not in keys} for p in postings]


def renamed(postings, old, new):
    return [{(new if k == old else k): v for k, v in p.items()} for p in postings]


def drifted_payloads(spec):
    """Real-looking payloads from an API that changed shape, by what changed."""
    many = clone_postings(postings_of(spec, board_payload(spec)), 6)
    cases = {
        "title field renamed": board_payload(spec, renamed(many, spec["title"], "headline")),
        "id field renamed": board_payload(spec, renamed(many, "id", "uid")),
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
        for name, fake in (("http_json", self.web), ("telegram_post", self.tg)):
            patcher = mock.patch.object(poller, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sleep = no_sleep(self)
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

    def poll(self, now=NOW):
        return poller.run_poll(str(self.config_path), str(self.state_path), poller.Notifier("TOKEN", "CHAT"), now=now)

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
        self.assertEqual(rows[0], [{"text": "Apply ↗", "url": "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=10"}])
        self.assertEqual(rows[1][0]["text"], "Referrals")
        self.assertTrue(rows[1][0]["url"].startswith("https://www.linkedin.com/search/results/people/?keywords=Acme&network="))
        self.assertEqual(rows[1][1], {"text": "Details", "url": "https://acme.example/careers/10"})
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
        self.assertIn("https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1", fallback["text"])
        self.assertNotIn("<b>", fallback["text"])
        self.assertTrue(self.recorded())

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


class HealthTests(PollerTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(companies=[ACME])

    def test_failing_board_alerts_once_then_reports_recovery(self):
        self.web.routes[GH_LIST] = poller.FetchError("HTTP 404", 404)
        self.poll()
        self.poll()
        self.assertEqual(self.tg.sent, [])
        self.poll()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("failed 3 runs in a row", self.texts()[0])
        self.assertIn("board moved?", self.texts()[0])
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
                    if ats != "greenhouse":  # Greenhouse descriptions come from a separate request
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

        def read(self):
            return self.body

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
        job = make_job(company="A&B Co", apply_url="", details_url="javascript:alert(1)")
        rows = poller.alert_buttons(job)
        self.assertEqual(len(rows), 1)
        self.assertEqual([b["text"] for b in rows[0]], ["Referrals"])
        self.assertIn("keywords=A%26B%20Co", rows[0][0]["url"])
        job.apply_url = job.details_url = "https://x.test/1"
        self.assertEqual([b["text"] for row in poller.alert_buttons(job) for b in row], ["Apply ↗", "Referrals"])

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


class RepoGuardTests(unittest.TestCase):
    """Loop prevention from CLAUDE.md, checked mechanically."""

    def triggers(self, name):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        return text.split("\njobs:")[0]

    def test_poll_runs_only_on_workflow_dispatch(self):
        triggers = self.triggers("poll.yml")
        self.assertIn("workflow_dispatch:", triggers)
        for forbidden in ("push", "pull_request", "schedule"):
            self.assertNotIn(forbidden, triggers)

    def test_validate_runs_only_on_targets_json_pushes_or_manually(self):
        triggers = self.triggers("validate.yml")
        self.assertIn("paths: ['targets.json']", triggers)
        self.assertNotIn("pull_request", triggers)
        workflow = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("github.event.before", workflow)
        self.assertIn("--check $COMPARE", workflow)

    def test_no_dependency_files(self):
        for name in ("requirements.txt", "pyproject.toml", "setup.py", "Pipfile"):
            self.assertFalse((ROOT / name).exists(), name)


if __name__ == "__main__":
    unittest.main()

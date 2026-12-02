# ATS Radar

Get a Telegram alert within minutes of a matching job going live, then apply from your phone.

```
cron-job.org ──every 10 min──▶ GitHub Actions (poll.yml) ──▶ poller.py ──▶ Telegram
                                      │                          │
                                      └── commits state.json     └── Apply ↗ opens the application form in Safari,
                                          (jobs already seen)        where a Safari autofill extension fills it in
```

- Reads the public job-board APIs of **Greenhouse, Lever and Ashby**, and the JSON feed behind **Workday** careers
  sites (most banks, insurers and payment networks): no page scraping, no login, standard library only.
- Alerts only on **new** postings that match your filters. The first poll of a board stays silent and sends one
  "now watching" digest, so you are not flooded.
- Matching is deliberately loose: anything that looks like an engineering role in the GTA or open to Canada gets
  through, and a fit score decides how it reaches you:
  - 🔥 **with sound:** a strong fit (score ≥ `hot_score`, no big penalty, location certain).
  - ✅ **silent alert:** every other match, right away.
  - 📥 **check-in digest (12:00 by default):** weaker fits (score below 0, e.g. frontend, managers, pre-sales), listed together in the
    daily check-in.
- Each alert shows where the job is, how long ago it was posted, which of your skills the description mentions, the
  fit score and any penalties.
- Buttons: **Apply ↗** (the bare application form), **Referrals** (LinkedIn people search at that company, 1st and
  2nd-degree connections) and **Details** (the job page).
- A silent 📡 check-in arrives each day after 12:00 Toronto time (`alerts.checkin_hour`), carrying the 📥 weaker
  fits. If it stops arriving, polling has stopped.

## Setup (once)

1. **Telegram bot.** In @BotFather run `/newbot` and copy the token. Send `/start` to the new bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `message.chat.id`.
2. **iPhone.** In Telegram → Settings, set links to open in **Safari** (Safari extensions don't run in Telegram's
   in-app browser). In iOS Settings → Apps → Safari → Extensions, allow your autofill extension on the careers sites.
3. **Secrets.** Repo → Settings → Secrets and variables → Actions, or:
   ```bash
   gh secret set TELEGRAM_BOT_TOKEN
   gh secret set TELEGRAM_CHAT_ID
   ```
4. **Test.** Actions → *Validate targets* → Run workflow. Expect a ✅ message and a 🧪 sample alert; tap **Apply**,
   confirm Safari opens the form and your extension autofills it. Don't submit the sample.
5. **Seed.** Actions → *Poll ATS Feeds* → Run workflow. Expect a 👀 digest of roles posted in the last 14 days.
6. **Token for the scheduler.** GitHub → Settings → Developer settings → Fine-grained tokens: this repository only,
   permission *Actions: Read and write*, longest expiry (add a calendar reminder to renew it).
7. **cron-job.org.** Create a job:
   - URL: `https://api.github.com/repos/<you>/ats-radar/actions/workflows/poll.yml/dispatches`, method `POST`
   - Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`,
     `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
   - Body: `{"ref":"main"}`
   - Schedule: every 10 minutes (`*/10 * * * *`). Expect HTTP 204. Turn on failure notifications.

## Tuning `targets.json` (editable from GitHub Mobile)

All word lists are whole-word and case-insensitive, and a space also matches a hyphen ("entry level" = "Entry-Level").
Prefer loose: when unsure, use a penalty rather than `never`, so a role lands in the digest instead of vanishing.

| You want to… | Put the word in | Effect |
|---|---|---|
| count a title as an engineering role | `filters.role` | a title needs at least one of these |
| drop a kind of role completely | `filters.never` | only for levels and job functions (intern, recruiter…), never team names |
| drop junior roles | `filters.junior` | rejects unless a `filters.senior` word is also there |
| make a kind of role a weaker fit | `scoring.penalties` under `"-1"` … `"-5"` | lowers the score; -2 or worse never rings; below 0 waits for the digest |
| make a skill count | `scoring.skills` | adds its weight when found in the title or description |
| add a GTA place | `filters.places` (or `places_in_ontario` if the name exists elsewhere, e.g. Burlington) | the second kind counts only next to ON / Ontario / Canada |

- `companies`: `{"name", "ats", "slug"}` where `ats` is `greenhouse`, `lever`, `ashby` or `workday`. The slug is the
  last part of the company's job-board URL (`boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`,
  `jobs.ashbyhq.com/<slug>`). For Workday it is `tenant.wdN/site` from `https://<tenant>.<wdN>.myworkdayjobs.com/en-US/<site>`
  (TD: `td.wd3/TD_Bank_Careers`); pasting that whole URL works too. `"priority": true` adds `priority_bonus` to the fit score.
- Locations: a role matches when one of its locations is in the GTA, or is Canada/Ontario (remote or not), or is remote
  in North America. "Remote US", "Vancouver, BC" and "Hybrid" don't match; a bare "Remote" matches but never rings.
- `alerts`: `quiet_below_hot` mutes ✅ alerts, `max_per_run` caps alerts per run (the rest go in one digest),
  `digest_days` sets how far back a new board's first digest looks, `checkin_hour` is the daily check-in hour.

Every push that touches `targets.json` runs a validation and reports on Telegram: board health, config warnings,
**how the change altered the matches** ("+N now match / -M no longer match", with links), which boards were added or
removed, and any known title or location in the corpus that is now decided differently.

To see the whole funnel (what each rule rejects, and the 30-day tier mix):

```bash
python3 poller.py --audit
python3 poller.py --dry-run --days 14    # just the matches, with scores and tiers
```

## Workday boards

Workday has no public API, so ATS Radar reads the JSON feed the careers site itself uses, with the same request headers
the page sends and its own `User-Agent`.

- **Every 30 minutes, not 10:** Workday sits behind Cloudflare, so its boards are spread over the runs (oldest first)
  and paced together. Bank postings stay open for weeks, so the wait costs little.
- **Filtered at the source, loosely:** each board is fetched for Canada (or its Canadian locations) and for every job
  family except clearly non-technical ones (sales, branch, claims, HR, legal, finance…), because banks file some
  engineers under business lines ("TD Asset Management"). A bank with 2,000 postings costs a few pages. The filters
  are worked out once a day per board. `python3 poller.py --audit` (section 0) lists the skipped families and any
  engineering titles found in them; offices named by building ("16 YORK ST:TORONTO") still count as the city.
- **"2 Locations":** the listing shows only the first; when that one doesn't match, the job page is read for the rest.
- **If Workday refuses (HTTP 429):** from GitHub's servers about one request in five is refused at random; each is
  retried after a pause. If Workday keeps refusing, the run stops asking it; after three runs with no answer at all
  you get one message (and another when it answers again).
- **Apply:** Workday applications need an account with each employer; your autofill extension can fill the forms.

## Develop

```bash
python3 -m unittest discover -v    # no network, no secrets
python3 poller.py --check          # validate targets.json against the live boards
```

`fixtures/` holds trimmed real API responses; the per-board tests use them to prove that a changed API shape is
reported as a failure, never mistaken for "no new jobs". `fixtures/title_corpus.json` and `location_corpus.json` list
real and future-employer titles and locations with the decision each must get; add an entry whenever you change a
word list, so the tests catch over-filtering.

`state.json` records the ids already seen per board and is committed by the workflow. Delete a board's entry to
re-seed it, or the whole file to start over.

# ATS Radar

Get a Telegram alert within minutes of a matching job going live, then apply from your phone.

```
cron-job.org ──every 10 min──▶ GitHub Actions (poll.yml) ──▶ poller.py ──▶ Telegram
                                      │                          │
                                      └── commits state.json     └── Apply ↗ opens the application form in Safari,
                                          (jobs already seen)        where a Safari autofill extension fills it in
```

- Reads the public job-board APIs of **Greenhouse, Lever and Ashby**: no scraping, no login, standard library only.
- Alerts only on **new** postings that match your filters. The first poll of a board stays silent and sends one
  "now watching" digest, so you are not flooded.
- Each alert shows where the job is, how long ago it was posted, which of your skills the description mentions and
  a fit score. Roles at or above `hot_score` get 🔥 and a notification sound; the rest arrive silently.
- Buttons: **Apply ↗** (the bare application form), **Referrals** (LinkedIn people search at that company, 1st and
  2nd-degree connections) and **Details** (the job page).
- A silent 📡 check-in arrives each morning after 08:00 Toronto time. If it stops, polling has stopped.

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

- `companies`: `{"name", "ats", "slug"}` where `ats` is `greenhouse`, `lever` or `ashby`. The slug is the last part
  of the company's job-board URL (`boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`, `jobs.ashbyhq.com/<slug>`).
  `"priority": true` adds `priority_bonus` to the fit score. Every push that touches this file runs a validation
  and reports the result on Telegram.
- `filters`: whole-word, case-insensitive lists. A title passes with a `role` word, no `exclude` word, and a `senior`
  word (or no `junior` word). A location passes if it names one of `places`, is only remote/region words
  ("Remote", "Canada"), or has a `remote_regions` word together with "remote". "Remote US" and "Hybrid" don't pass.
- `scoring.skills`: words searched in the title and description, with weights. `hot_score` is the 🔥 threshold.
- `alerts`: `quiet_below_hot` mutes non-🔥 alerts, `max_per_run` caps alerts per run (the rest go in one digest) and
  `digest_days` sets how far back the first digest looks.

Preview a change locally without sending anything:

```bash
python3 poller.py --dry-run --days 14
```

## Develop

```bash
python3 -m unittest discover -v    # no network, no secrets
python3 poller.py --check          # validate targets.json against the live boards
```

`fixtures/` holds trimmed real API responses; the per-board tests use them to prove that a changed API shape is
reported as a failure, never mistaken for "no new jobs".

`state.json` records the ids already seen per board and is committed by the workflow. Delete a board's entry to
re-seed it, or the whole file to start over. Workday employers (most big banks) can't be polled this way.

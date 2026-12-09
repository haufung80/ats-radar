# ATS Radar

Polls public Greenhouse / Lever / Ashby job boards about every 10 minutes, and Workday careers sites (banks, insurers,
payment networks) about every 30, Eightfold careers sites (Autodesk, Microsoft, HSBC...) about every 30, and SAP
SuccessFactors job feeds (Scotiabank, Rogers, NTT DATA) about every 60, plus the JSON listings of Amazon and IBM
(every run), Google page 1, AMD and Recruitee feeds (Huawei Canada) (every 25 min) and Atlassian (hourly), Shopify's
careers sitemap (every run), and the sitemaps of JSON-LD careers sites (Intuit, Moody's, Munich Re, OpenText, Mackenzie, Kinaxis...)
every run (cron-job.org triggers a GitHub Actions
`workflow_dispatch`), and sends new matching
roles to Telegram. **Apply** opens the ATS form in Safari for autofill.
The repo is public: no personal data in any file or commit (commit as the GitHub noreply identity).

## Commands
- `python3 -m unittest discover -v`: run the tests (no network)
- `python3 poller.py --dry-run`: live fetch, print matches with fit scores and tiers; no Telegram, no state
- `python3 poller.py --audit`: the whole filtering funnel, to spot over-filtering; no Telegram, no state
- `python3 poller.py --check`: validate `targets.json` against the live boards (what `validate.yml` runs)
- `python3 docs/make_screenshots.py`: re-render the README's Telegram screenshots from the real formatter

## Rules
- **Standard library only** (Python 3.11+). Never add `requirements.txt`, `pyproject.toml` or other dependency files.
- **Loop prevention:** `poll.yml` triggers ONLY on `workflow_dispatch`. `validate.yml` triggers ONLY on a push to
  `main` touching `targets.json` (plus manual dispatch). `test.yml` runs the tests on pull requests only. State
  commits use `GITHUB_TOKEN` and carry `[skip ci]`. `RepoGuardTests` checks the first two.
- **HTML safety:** pass every dynamic string through `esc()` / `html.escape()` before it goes into a
  `parse_mode=HTML` Telegram message.
- **Polite polling:** at least 0.5 s between requests to one host, 12 s timeout, custom `User-Agent`. Workday: every
  `*.myworkdayjobs.com` request shares one pace (`WORKDAY_GAP`), sends the careers page's own `Origin`/`Referer`/
  `Accept-Language` with our own `User-Agent` (never a browser's), and an HTTP 429 stops Workday for the rest of the run.
  SuccessFactors: read only the careers site's `/sitemap.xml` (its `/services/` feeds are robots-disallowed; check
  `robots.txt` before adding an employer), about hourly, because the feed is the employer's whole job list.
  Eightfold: only `/api/pcsx/` or `/api/apply/` (robots-allowed), with the careers page's `Origin`/`Referer`; every
  Eightfold tenant shares one pace (`EIGHTFOLD_GAP`, passed as `family="eightfold"` since its hosts can't be told by
  name), and an HTTP 429 stops Eightfold, not Workday, for the rest of the run. Eightfold hosts get their own cookies
  back for the run (`keep_cookies`: Microsoft's 429s a cookie-less request); no other host gets cookies.
  Amazon (`www.amazon.jobs/en/search.json`), IBM (`www-api.ibm.com/search/api/v2`, POST) and Atlassian
  (`www.atlassian.com/endpoint/careers/listings`, hourly: the whole world's list) are each read from that one listing;
  IBM's job pages are bot-challenged, so never fetch them (its roles are title-only). Google: only page 1 of
  `/about/careers/applications/jobs/results` (robots.txt disallows `?page=`), so its board is `NEWEST_ONLY`.
  AMD: only `careers.amd.com/api/jobs?location=Canada` (descriptions included, so no job pages). Recruitee: only
  `<slug>.recruitee.com/api/offers/` (robots disallows `/v/`). Shopify: only `www.shopify.com/careers/sitemap.xml`
  and a job page (`/careers/<title>_<uuid>`, its microdata) for a new role passing the title rule; never
  `/careers/search` or `/careers/portal` (robots).
  JSON-LD sites (Radancy, iCIMS, Phenom): the careers host's `/sitemap.xml`, then a job page (its JobPosting JSON-LD)
  only for a new role passing the title rule (and, for Radancy, the city in its link); never Radancy's `/search-jobs/`
  or Phenom's `/apply` (robots).
  Mind the free tier: the repo stays public (free Actions minutes); keep a poll well inside its job timeout.
- **`state.json` is bot-owned.** A 🔥/✅ job is recorded as seen only after Telegram accepts its alert. A 📥 job is
  recorded at once and held in `pending` (newest 150, closed roles dropped) until a check-in delivers it. Never
  re-seed silently: a corrupt state file is an error.
- **`targets.json` is edited from a phone:** whole-word lists, not regexes. Keep it valid JSON and confirm a new
  board with `--check` (Lever and Ashby return 200 plus an empty list for unknown slugs; Workday returns 404). A Workday
  slug is `tenant.wdN/site` (`td.wd3/TD_Bank_Careers`); a pasted careers URL works too. A SuccessFactors slug is the
  careers host (`jobs.scotiabank.com`); an unknown host fails by DNS or 404. An Eightfold slug is the careers host
  (`jobs.autodesk.com`), plus `/domain` on a shared `*.eightfold.ai` host (`hsbc.eightfold.ai/hsbc.com`). The
  `amazon`, `ibm`, `atlassian`, `google`, `shopify` and `amd` readers each take one fixed slug (`SINGLE_BOARDS`). A
  `recruitee` slug is the careers subdomain (`huaweicanada`); an unknown one is a 404. A `jsonld` slug is
  the careers host (`jobs.intuit.com`).
- **Loose by design:** prefer `scoring.penalties` over `filters.never`; `never` holds only level and job-function
  words, never team names. Add a `fixtures/title_corpus.json` / `location_corpus.json` entry with every list change.
  If a phone edit makes `--check` report corpus differences, ask the user before changing either side.
- Tests patch `poller.http_json` and `poller.telegram_post`; they never touch the network or a real token.
- **No silent failures:** each ATS has contract tests (`BoardContractTests`, `SuccessFactorsTests`, `EightfoldTests`,
  `SingleEmployerTests`, `AmdShopifyTests`, `RecruiteeTests`, `JsonLdTests`, `GoogleTests`)
  on trimmed real API responses in `fixtures/`. A changed API shape must raise `FetchError` (reported after 3 runs), never parse as "no jobs".
  When an API really changes, re-capture the fixture and update the parser together. Workday boards are filtered
  while fetching (Canada, all but clearly non-technical job families): `--audit` section 0 shows what they skip.
- Secrets live only in Actions secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, the optional `TELEGRAM_STATUS_CHAT_ID`
  (a muted second chat: only `Notifier.alert` job alerts go to the job chat and may ring; every `Notifier.send`
  status message is silent and goes to the status chat, falling back to the job chat if it fails), and the optional, personal
  `LINKEDIN_SEARCHES` / `REFERRAL_MESSAGES` (the user's school, past employers and wording behind the 🎓/💼/🧑‍💼 and 📋
  buttons). Those two go only to Telegram: `load_config(path, private=notifier.live)` reads them only for a run with a
  live notifier, so no console preview or log can show them. Never print, log or commit them or their text (Actions
  logs are public); warnings name a line number, not its content. Tests and screenshots use made-up searches
  (`setUpModule` clears them; `ReadmeTests` checks the screenshot script ignores yours).
- **README.md is the user's manual and must stay current.** Update it in the same PR as any change to behaviour,
  Telegram messages, boards (the company table and counts; `ReadmeTests` checks every board is listed), settings or
  limits. When a message's wording or layout changes, re-render the screenshots with `python3 docs/make_screenshots.py`
  (real formatter, sample data, needs Chrome; never personal data).

## Workflow
Batch work into one meaningful PR with tests, run `/simplify` then `/code-review`, then push. The PR may be merged
without a human review once those pass.

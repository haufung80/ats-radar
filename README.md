# ATS Radar

Get a Telegram alert within minutes of a matching job going live, then apply from your phone.

ATS Radar watches the public job boards of **308 companies**: banks, capital-markets firms, insurers, payment
networks, fintech, crypto and big tech. It sends you every new engineering role in the **Greater Toronto Area** or
**open to Canada**, scored against your skills: every match rings, the best fits marked 🔥, and weaker fits wait for a daily check-in.

<p align="center"><img src="docs/screenshots/alerts.png" width="380" alt="Three job alerts in Telegram: a 🔥 TD role, a 🔥 Okta role and a ✅ Manulife role, each with buttons to apply, copy the job link, find people for a referral and copy a ready message"></p>

> Every screenshot in this README is rendered from the poller's own message code with sample jobs
> (`python3 docs/make_screenshots.py`), so what you see is exactly what the bot sends.

**Contents:** [How it works](#how-it-works) ·
[Telegram messages](#what-you-get-on-telegram) · [Applying from your phone](#applying-from-your-phone) ·
[Getting referrals](#getting-referrals) · [How a job is matched](#how-a-job-is-matched) ·
[Companies](#companies-watched) · [Workday](#workday-boards) · [Eightfold](#eightfold-boards) ·
[Own careers sites](#own-careers-sites-amazon-ibm-atlassian-google-shopify-amd) · [JSON-LD sites](#json-ld-careers-sites) ·
[Recruitee](#recruitee-boards) · [Setup](#setup-once) · [Tuning](#tuning-targetsjson-editable-from-github-mobile) ·
[Commands](#commands) · [Reliability and limits](#reliability-limits-and-cost) ·
[Troubleshooting](#troubleshooting) · [Develop](#develop)

---

## How it works

```
cron-job.org ──every 10 min──▶ GitHub Actions (poll.yml) ──▶ poller.py ──▶ Telegram
                                      │                          │
                                      └── commits state.json     └── Apply ↗ opens the application form in Safari,
                                          (jobs already seen)        where a Safari autofill extension fills it in
```

1. **[cron-job.org](https://cron-job.org)** triggers the `Poll ATS Feeds` GitHub Actions workflow every 10 minutes.
   It's a `workflow_dispatch`, not a GitHub `schedule`, so polls don't drift and never get switched off for
   inactivity.
2. **`poller.py`** reads each company's public job board:
   - **Greenhouse, Lever and Ashby:** official public APIs, every run.
   - **Workday:** the JSON feed behind each careers site. Each company is checked about every 30–40 minutes (see
     [Workday boards](#workday-boards)).
   - **SAP SuccessFactors** (Scotiabank, Rogers, NTT DATA): the careers site's `/sitemap.xml`, an RSS feed of every job, about
     every hour (see [SuccessFactors boards](#successfactors-boards)).
   - **Eightfold** (Autodesk, Microsoft, HSBC…): the JSON API behind each careers site, about every 30 minutes (see
     [Eightfold boards](#eightfold-boards)).
   - **Amazon, IBM** (with Confluent and Red Hat), **Atlassian, Google, Shopify and AMD:** the listing behind each
     one's own careers site; Amazon, IBM and Shopify every run, Google and AMD about every 30 minutes, Atlassian's whole
     list about every hour (see
     [Own careers sites](#own-careers-sites-amazon-ibm-atlassian-google-shopify-amd)).
   - **Intuit, Moody's, Munich Re, OpenText, eBay, Bell, Mackenzie Investments, Kinaxis, Applied Systems:** the careers site's
     `/sitemap.xml` lists every job page, and
     a new role's page is read for its details (schema.org JSON-LD), every run (see
     [JSON-LD careers sites](#json-ld-careers-sites)).
   - **Recruitee** (Huawei Canada): the careers site's public offers feed, every offer with its description, about
     every 30 minutes (see [Recruitee boards](#recruitee-boards)).

   No page scraping, no login, standard library only.
3. **Each new posting** goes through the title rules and the location rules, then gets a fit score from your
   skills. Only postings not seen before can alert.
4. **Telegram** gets a 🔥 alert (best fit) or a ✅ alert, both with sound. Weaker fits (📥) wait for the daily check-in.
   **Only a job alert can make a sound:** every other message (👀 first looks, the 📡 check-in, ⚠️/✅ health warnings,
   config checks) arrives silently. Telegram still lists a silent message on the notification screen, so you can send
   those to a second chat that you mute (see [Setup](#setup-once), step 4): job alerts then are the only messages
   that ever reach your notifications.
5. **`state.json`** records what has already been seen and is committed back to the repo after each run.

---

## What you get on Telegram

### Job alerts: 🔥 and ✅

![Job alerts](docs/screenshots/alerts.png)

| | When | Sound | What to do |
|---|---|---|---|
| **🔥 strong fit** | Score ≥ `hot_score` (6), no title penalty of −2 or worse, and a certain location (GTA or Canada) | 🔔 yes | Open and apply now |
| **✅ match** | Any other match with a score ≥ 0 | 🔔 yes (🔕 with `quiet_below_hot`) | Skim, apply if it fits |
| **📥 weaker fit** | Score below 0 (frontend, manager, QA, pre-sales…) | not sent alone | Listed in the 12:00 check-in |

Each alert has three lines:
- **First line:** the company and the job title.
- **📍** Where it matched: a GTA city, "Remote · Canada", "Ontario", and so on.
- **🕒** When it was posted. Workday dates are to the day: "today", "yesterday", "3 d ago".
- **🧩** Your skills found in the title and description, then the fit score and any penalty, e.g. `fit 11 (-1 ii)`.
  `(title only)` means there was no description to read (it couldn't be fetched in that run, or was empty), so only the
  title was scored.

Each alert also has rows of buttons:
- **The job:** **Apply ↗** (the bare application form), **Details** (the full job page) and **🔗 Job link** (copies
  the job page's link, to send with a referral request).
- **The people:** **Referrals** is a LinkedIn people search at that company (your 1st and 2nd-degree connections).
  After it come your own saved searches, such as alumni, ex-colleagues and recruiters, once you've set them up
  (see [Getting referrals](#getting-referrals)).
- **The messages:** **📋 Ask referral** and **📋 Recruiter** copy a ready message, with the job's title and company
  filled in.

### A company's first poll: 👀

![First poll of a new board](docs/screenshots/first-look.png)

The first time a company is polled, nothing alerts. You get one silent 👀 summary instead:
- how many matching roles are open;
- the 🔥 and ✅ roles posted in the last `digest_days` (14), newest first;
- a count of the weaker 📥 ones.

Those roles are then marked as seen, so a newly added company never floods you.

### The daily check-in: 📡 and 📥

![Daily check-in](docs/screenshots/check-in.png)

A silent 📡 message arrives each day after `checkin_hour` (12:00 Toronto time). It contains:
- **board health:** how many boards are OK and which are failing, with the error;
- **activity:** how many alerts were sent since the last check-in (and how many 🔥);
- **📥 the day's weaker matches**, newest first, linked to their application forms.

**If the check-in stops arriving, polling has stopped** (see [Troubleshooting](#troubleshooting)).

### Health warnings: ⚠️ and ✅

![Health warnings](docs/screenshots/warnings.png)

Health warnings are silent and go to the muted status chat when you have set one up (Setup, step 4): they wait
there, and the 📡 check-in lists failing boards again each day.

| Message | Meaning | Usually |
|---|---|---|
| ⚠️ *X failed 3 runs in a row: …* | A board couldn't be read in three polls in a row (about 30 minutes). One timeout never alerts. | A temporary outage. A **404** means the board moved: check the slug. |
| ✅ *X is reachable again* | That board recovered. | Nothing to do. |
| ⚠️ *Health Check: X returned 0 jobs* | A board that had jobs now lists none. | The company moved to a new careers site. |
| ⚠️ *Workday has refused requests (HTTP 429) 3 runs in a row* | Workday's Cloudflare blocked every Workday request for three runs. Its boards pause apart from one try per run. | It clears by itself; you get ✅ *Workday answers again*. |

When several boards fail (or recover, or go empty) in the same poll, as in a GitHub or network outage, their warnings
arrive as **one message** (split only when it gets long), not one per board. The daily check-in's ⚠️ list is split the
same way, so a day when every board failed still names each of them.

### After you edit `targets.json`

![After editing targets.json](docs/screenshots/config-check.png)

Every push that changes `targets.json` (from GitHub Mobile too) runs the `Validate targets` workflow, which sends:
1. **✅ targets.json OK.** The number of boards, postings and current matches, plus notes:
   - ⚠️ config warnings, such as an unknown key or a word in two lists;
   - ⚠️ corpus cases now decided differently;
   - ℹ️ boards *not checked this time* (no answer, HTTP 429 or out of time: not a config problem).
2. **🔁 the comparison with the file before your edit:** "+N now match / −M no longer match", with links, and which
   boards were added or removed.
3. **🧪 a sample alert.** Tap **Apply** to test the whole Telegram → Safari → autofill path, but don't submit.

If the edit is wrong, you get this instead, and nothing else changes:

![A targets.json mistake](docs/screenshots/config-failed.png)

The check also fails when more than half the boards didn't answer, because then nothing was really validated.

### How many messages to expect

Measured on 2026-12-07 over the previous 60 days of postings, with every description read: about **22 matching roles
a day**, roughly **6 🔥** and **14 ✅** (about 20 rings a day) and **3 📥** (in the check-in). The companies come from sweeps of who
actually posts Toronto backend roles (Built In Toronto plus searches of each job system), not from a sector list; ★
goes to the employers whose recent postings fit best. The first day after adding companies is noisier because of
their 👀 summaries. To change the
volume, see [Tuning](#tuning-targetsjson-editable-from-github-mobile).

---

## Applying from your phone

- **Open links in Safari.** In Telegram → Settings, set links to open in Safari. Safari extensions don't run in
  Telegram's in-app browser.
- **Allow autofill.** In iOS Settings → Apps → Safari → Extensions, allow your autofill extension on the careers
  sites.
- **Greenhouse, Lever and Ashby** forms are one page, so autofill usually completes them in a tap.
- **Workday** (banks, insurers, payment networks) needs an account with each employer, and its forms run over
  several pages. **Ask for a referral first**: many Workday employers credit a referral only if it is submitted before
  you apply. OMERS says so on every posting. See [Getting referrals](#getting-referrals).
- **Applied from your laptop?** The alert still has the Details link. ATS Radar never applies for you.

---

## Getting referrals

A referral often gets an application read that a cold one doesn't, so every alert carries the tools to ask for one
in a few taps. They're free, and they're buttons under the alert (see [Job alerts](#job-alerts--and-)):

| Button | What it does |
|---|---|
| **Referrals** | Opens a LinkedIn search for your 1st and 2nd-degree connections at that company |
| Your **saved searches** | Open a LinkedIn search you saved once, with that company filled in, for example **🎓 Alumni**, **💼 Ex-colleagues** and **🧑‍💼 Recruiters** |
| **🔗 Job link** | Copies the link to the job page |
| **📋 Ask referral** and **📋 Recruiter** | Copy a ready message, with the job's title and company filled in |

### The flow

1. **Choose people.** Tap **Referrals**, then your saved searches. Pick two or three people per role who work in the
   right team or know your work.
2. **Connect with no note.** LinkedIn gives free accounts only three to five personalized notes a month (its own
   help pages differ), each up to 200 characters, and a shared school or employer on your profile is usually reason
   enough to accept. Keep the notes for cold, high-value people, such as the hiring manager of a 🔥 role.
3. **When they accept, message them.** Paste **📋 Ask referral** (add their first name), then **🔗 Job link**, and
   attach your résumé as a PDF. Messaging a 1st-degree connection is free.
4. **After you apply,** open **🧑‍💼 Recruiters**, connect with the company's technical recruiter in your area, and
   paste **📋 Recruiter**.

### Who to ask, and when

- **Ask people who know your work first:** your 1st-degree connections, then ex-colleagues, then alumni. A referral
  from someone who worked with you counts for more. For a 2nd-degree connection, ask your mutual connection for an
  introduction instead of sending a cold invitation.
- **Be selective.** Ask for referrals on 🔥 roles and priority companies. Apply to ✅ roles quickly, without one.
- **Banks and insurers on Workday** often credit a referral only if it is submitted before you apply. Ask first, wait
  about 3 days at most, then apply anyway.
- **Tech companies:** apply within a day, then ask your contact to flag your application to the recruiter.
- **Keep it small:** 2–3 people per role. LinkedIn doesn't publish a weekly invitation limit (reports say about
  100). It restricts your account, usually for about a week, if you send many invitations quickly or many are
  ignored, left pending or marked as spam.
- **Check each profile.** A keyword match can be a past job, and a company name can match similar names.

### Saved searches: `LINKEDIN_SEARCHES`

Your school and past employers are personal, so they never go in this public repo. They live in two optional Actions
secrets. Only a run that sends to your Telegram chat reads them, so they never appear in the public Actions logs.

1. **Save a search on LinkedIn,** on a computer: search for *People*, choose **All filters**, and set what you want
   (for example **School**, or **Past company**, plus **Locations**). Copy the link from the address bar.
2. **Write one line per search,** as `label | link` (a line with just a link is labelled 🔎 LinkedIn):
   ```
   🎓 Alumni | https://www.linkedin.com/search/results/people/?schoolFilter=…&geoUrn=…
   💼 Ex-colleagues | https://www.linkedin.com/search/results/people/?pastCompany=…&geoUrn=…
   🧑‍💼 Recruiters | https://www.linkedin.com/search/results/people/?keywords=%22{company}%22%20AND%20recruiter&geoUrn=…
   ```
3. **Set the secret.** GitHub never shows a secret again, so keep your own copy of the file outside this repo:
   ```bash
   gh secret set LINKEDIN_SEARCHES < searches.txt
   ```

How each link is used:
- **The company replaces the search words,** and every filter stays. Where the words contain `{company}` (as in the
  recruiters line above, which searches `"{company}" AND recruiter`), the company goes in its place.
- **LinkedIn combines different filters with AND.** A link with both a School and a Past company filter finds only
  people who match both. For "alumni *or* ex-colleagues", save two lines.
- A line that isn't an `https://…linkedin.com` link is skipped, with a ⚠️ in the config check.

### Messages: `REFERRAL_MESSAGES`

One line per button, as `label | message` (a line with just a message is labelled 📋 Copy message). `{title}` and
`{company}` are filled in from the job:

```
📋 Ask referral | Hi! Thanks for connecting. I'm a backend engineer applying for {title} at {company}. Would you be open to referring me, or to a quick chat about the team? Thanks!
📋 Recruiter | Hi! I've just applied for {title} at {company}. Could you take a look at my application, or point me to the right recruiter? Thanks!
```

```bash
gh secret set REFERRAL_MESSAGES < messages.txt
```

- **256 characters:** that's all a Telegram copy button holds. A long job title is cut at its first comma, dash or
  bracket, then shortened with "…", so the message always fits. The config check warns when a message leaves fewer
  than 40 characters for the title and company.
- **Not set?** Two neutral messages like these are used, with no school or employer in them.

### Try it

Actions → *Validate targets* → Run workflow. The 🧪 sample alert shows every button, and the report lists problems by
line number (never the text itself).

---

## How a job is matched

Matching is **loose by design**: anything that looks like an engineering role in the GTA, or open to Canada, gets
through. The score decides how it reaches you. When unsure, the rules let a job through rather than drop it.

### 1. Title

A title passes when:
- it has a **role word** (`filters.role`): engineer, developer, development, programmer, architect, SRE, DevOps, SWE,
  SDE, SDET, FDE (forward deployed engineer), technical staff, technologist, tech lead, technology analyst…;
- it has **no `never` word** (`filters.never`): only levels and job functions such as intern, new grad, campus,
  apprentice, recruiter, coordinator, business / sales / partner development. Never team names: "Software
  Engineer, Talent Platform" passes;
- a **junior word** (`filters.junior`: junior, jr, I) appears only together with a **senior word**
  (`filters.senior`). "Software Engineer I" is out; "Senior Software Engineer I", "Software Engineer I / II" and
  "Manager I, Engineering" are in.

All word lists are whole-word and case-insensitive, and a space also matches a hyphen ("entry level" =
"Entry-Level").

### 2. Location

A job matches when **one** of its locations is:
- a **GTA place** (`filters.places`): Toronto, GTA, Mississauga, Markham, Vaughan, Brampton, Etobicoke,
  Scarborough, North York. Offices named by building also count ("16 YORK ST:TORONTO", "Toronto - 100 Adelaide
  St W");
- a **place that exists elsewhere too** (`filters.places_in_ontario`: Oakville, Burlington, Milton, Richmond Hill…).
  These count only next to ON, Ontario or Canada, so "Burlington, MA" stays out;
- **Canada or Ontario**, remote or not ("Canada", "Remote - Canada", "CAN TRNT Virtual", "Ontario, CAN"), or a list of
  provinces that includes Ontario;
- **remote in North America or the Americas**. This is never 🔥, because it may not include Canada.

Some locations don't match: "Remote - US", "Vancouver, BC", "Calgary, Canada", "Waterloo, ON" and "Hybrid" on its
own. A bare "Remote" matches but is never 🔥.

### 3. Score and tier

`score = skills found in the title and description + priority_bonus (★ companies) + title penalties`

- **Skills** (`scoring.skills`) are weighted to your profile: Java, Spring, Kafka, payments, money movement, ledger,
  settlement, clearing, SWIFT, ISO 20022, entitlements, access control, microservices, Kubernetes, AWS…
- **★ priority companies** add `priority_bonus` (2).
- **Penalties** (`scoring.penalties`) mark weaker fits without dropping them:
  - −1: II, associate, security engineer;
  - −2: QA, mobile, support engineer, ML engineer, research, IT, chip hardware (silicon, firmware, FPGA, ASIC, RTL, SoC);
  - −3: frontend, iOS, design, manager;
  - −4: director, head of, product or program manager;
  - −5: sales or solutions engineer, customer success, content or talent development.

  Overlapping phrases count once: "Engineering Program Manager" scores −4, not −7.
- **Tiers:** 🔥 needs a score ≥ `hot_score` (6), no penalty of −2 or worse, and a certain location. A score below 0
  is 📥. Everything else is ✅.

Identical postings (same company, title and description, e.g. one requisition posted once per city) alert once.

---

## Companies watched

**308 boards:** 98 Greenhouse, 80 Workday, 79 Ashby, 23 Lever, 10 JSON-LD careers sites, 8 Eightfold, 6 employers'
own careers sites, 3 SuccessFactors and 1 Recruitee. ★ marks a priority company (+2 fit); (W) marks a Workday board,
(E) an Eightfold one, (S) a SuccessFactors one, (O) an employer's own careers site, (J) a JSON-LD careers site and (R)
a Recruitee one. `targets.json` is the source of truth; this table is updated with it.

| Sector | Companies |
|---|---|
| **Banks** (11) | ★ TD (W), ★ RBC (W), ★ BMO (W), ★ CIBC (W), ★ Capital One (W), ★ Citi (W), ★ Scotiabank (S), ★ HSBC (E), EQ Bank, Bank of America (W), Wells Fargo (W) |
| **Capital markets, exchanges and pensions** (25) | ★ Questrade, ★ TMX Group (W), ★ CPP Investments (W), ★ Fidelity Canada (W), ★ Nasdaq, Ontario Teachers' (W), HOOPP (W), OMERS (W), State Street (W), Northern Trust (W), Broadridge (W), Synechron (W), Morningstar (W), CI Financial (W), Brookfield (W), SS&C (W), IMCO (W), SimCorp (W), S&P Global (W), Vanguard (W), LSEG (W), Invesco (W), Morgan Stanley (E), Moody's (J), Mackenzie Investments (J) |
| **Trading firms** (9) | Jane Street, Hudson River Trading, Jump Trading, Optiver, IMC Trading, DRW, Tower Research Capital, Five Rings, Virtu Financial |
| **Consulting and IT services** (14) | ★ Capco, ★ Accenture (W), Quantiphi (W), Konrad Group, BDO Canada (W), Bounteous, Levio, MobSquad, PwC (W), Nexaminds, Datatonic, NTT DATA (S), ShyftLabs, Appnovation |
| **Insurers** (10) | ★ Manulife (W), Sun Life (W), Intact (W), Aviva (W), Foresters (W), PolicyMe, Gore Mutual Insurance, Chubb (W), Allstate (W), Munich Re (J) |
| **Payment networks and processors** (18) | ★ Interac (W), ★ Moneris (W), Mastercard (W), Visa (W), Global Payments (W), FIS (W), Fiserv (W), PayPal (E), Stripe, Adyen, Block, Airwallex, Toast, Plooto, Very Good Security, Lithic, NMI, Corpay (W) |
| **Fintech** (33) | ★ Affirm, ★ Wealthsimple, ★ Nubank, Brex, Mercury, Ramp, Float, Neo Financial, KOHO, Wave, Carta, Upgrade, Chime, SoFi, Monzo, Plaid, Lightspeed, Trulioo, Super.com, Hopper, Zafin, Sardine, Venn, Alpaca, Element Fleet (W), Moreta, Baselane, Emburse, TransUnion (W), Equifax (W), Finastra (W), Intuit (J), Relay |
| **Crypto** (10) | ★ BitGo, Coinbase, Robinhood, Kraken, Ripple, Consensys, Gemini, Fireblocks, Phantom, Shakepay |
| **Security and identity** (9) | ★ Okta, 1Password, CrowdStrike (W), Censys, Snyk, Tines, Socure, Sophos, HUMAN Security |
| **Infrastructure, developer tools and data** (56) | ★ Elastic, ★ MongoDB, ★ Thomson Reuters (W), Cloudflare, Tailscale, GitLab, Databricks, Snowflake, Sentry, Temporal, Linear, Grafana Labs, Fivetran, PagerDuty, Twilio, Datadog, Figma, Notion, Mozilla, Ashby, Klaviyo, Workday (W), NVIDIA (W), Equinix (W), Cockroach Labs, Redpanda, Domino Data Lab, Sanity, Kaseya, SOTI (W), Ciena (W), Marvell (W), Camunda, CircleCI, Kong, turbopuffer, LanceDB, Azul, Litmus IO, HPE (W), Cisco (W), Microsoft (E), Qualcomm (E), Ericsson (E), IBM (O), Intel (W), AMD (O), Huawei Canada (R), ClickHouse, WorkOS, Datafold, Nylas, Motorola Solutions (W), LiveKit, Baseten, Mattermost |
| **AI** (14) | ★ OpenAI, Anthropic, Cohere, Scale AI, Harvey, Ideogram, Waabi, AltaML, AeroVect, Netomi, Cresta, Didero, Firecrawl, Cerebras |
| **Business software** (57) | ★ Movable Ink, ★ Benevity, ★ Autodesk (E), ★ OpenText (J), Braze, Justworks, Guidepoint, Pigment, Basis, Luxury Presence, Owner.com, Procurify, Canals, Thinkific, Top Hat, Smile Digital Health, Circle.so, Terminal, Stream, The Trade Desk, Apollo.io, Behavox, CoLab Software, Clio (W), Epiq (W), Jonas Software (W), BiblioCommons (W), Omnicom (W), MaintainX, KEV Group, Conga, ClickUp, Agiloft, H2 Analytics, Solink, Staffbase, Gigi, Guidewire (W), Wolters Kluwer (W), Perseus (W), Loopio, Viral Nation, Salesforce (W), LexisNexis (W), Atlassian (O), Kinaxis (J), Applied Systems (J), Fortive (E), Shopify (O), Webflow, Gorgias, Feathery, BuildOps, Intellistack, Axion Ray, SalesJack, Redwood Software |
| **Consumer and other tech** (42) | ★ General Motors (W), ★ Amazon (O), Instacart, Dropbox, DoorDash, Pinterest, Reddit, Lyft, Spotify, Airbnb, Faire, Samsara, Geotab, Jobber, StackAdapt, PointClickCare, Hootsuite, Gusto, Achievers, Penn Interactive, Life360, Ritual, Clutch, Wattpad, Warner Music Group, Unity (W), Snap (W), Priceline (W), Canadian Tire (W), TELUS Health (W), OpenTable, Magna (W), TripArc, IXL Learning, Rogers (S), Thermo Fisher (J), Google (O), eBay (J), Bell (J), Thumbtack, WorkWhile, Zynga |

Some companies are watched even though they rarely hire in Canada today (trading firms, US-only fintechs), so a
Canadian role is caught the day one appears. Between polls they cost nothing but a request.

### Not covered yet

These use hiring sites that ATS Radar can't read. Cover them with LinkedIn job alerts in the meantime: a search
URL with `f_TPR=r7200&sortBy=DD` shows roles from the last 2 hours, newest first.

| Company | Careers platform | Status |
|---|---|---|
| Canada Life | SAP SuccessFactors (`career5.successfactors.eu`) | Its `robots.txt` disallows all crawling, so it isn't polled (checked 2026-12-07) |
| Definity | Oracle Cloud HCM (`hdks.fa.ca2.oraclecloud.com`) | Its public JSON feed answers, but it lists no tech roles today |
| National Bank | Avature (`emplois.bnc.ca`) | No standard feed |
| Rippling | Its own recruiting product | No standard feed |
| ecobee, FreshBooks, League, DraftKings, Miratech, Index Exchange | Other hiring sites | Not on Greenhouse, Lever, Ashby or Workday (checked 2026-12-02) |
| OPG, Hydro One | SAP SuccessFactors (`jobs.opg.com`, `jobs.hydroone.com`) | Readable job feeds, but few tech matches (5 and 3 open in the GTA, none a strong fit; checked 2026-12-08); not polled |
| EY, Celestica | SAP SuccessFactors (`careers.ey.com`, `careers.celestica.com`) | Their `/sitemap.xml` lists only page links, with no job data (about 20 and 31 GTA tech roles by title); a page-by-page reader would be needed (checked 2026-12-08) |
| City of Toronto, TELUS, Canada Post | SAP SuccessFactors | No GTA tech roles in their feeds (checked 2026-12-08) |
| Deutsche Bank | Workday (`db.wd3/DBWebsite`) | Lists no Canadian postings: Canada isn't among its 33 countries (checked 2026-12-08) |
| Pet Valu | Workday (`petvalu.wd3/External_Career_Site_Pet_Valu_Canada`) | Readable, but 427 of its 434 postings are store jobs, over the 400 limit; its Markham office lists 14 |
| Intelerad, Valtech | SmartRecruiters | Its `robots.txt` allows only LinkedIn's crawler (checked 2026-12-08) |
| American Express | Oracle Cloud HCM (`careers.americanexpress.com`) | Its public JSON feed answers, but lists 5 Canadian roles and none in tech (checked 2026-12-08) |
| Ticketmaster (Live Nation) | Workday (`livenation.wd503/LNExternalSite`, `TMExternalSite`) | Readable, but no Canadian tech roles are open today; add it when there are (checked 2026-12-08) |
| Experian | SmartRecruiters (`jobs.experian.com`) | Its `robots.txt` allows only LinkedIn's crawler (checked 2026-12-08) |
| Tyler Technologies, ZS, Fundserv, goeasy, Nuvei | Their own sites, TalentNest, Workable | No feed ATS Radar reads (Fundserv takes applications by email; checked 2026-12-08) |
| Eaton, CoStar | Eightfold | Readable, but their Canadian roles are mechanical, electrical or IT support (checked 2026-12-08) |
| JPMorgan Chase | Oracle Cloud HCM (`jpmc.fa.oraclecloud.com`) | Its public JSON feed answers, but lists 15 Canadian roles and none in tech (checked 2026-12-08) |
| Infosys, Wipro, Prudential, Aon, Genpact, Activision | Eightfold | The default Eightfold address refuses ("PCSX is not enabled") and no careers host of their own answers yet (checked 2026-12-08) |
| Dayforce, Ross Video | Dayforce (`jobs.dayforcehcm.com`) | No public listing API found (HTTP 403, checked 2026-12-08) |
| Loblaw Digital | Workday (`myview.wd3/Loblaw-Digital_Careers_Carrieres`) | Lists no jobs today; add it when it does |
| Apple | Its own careers site | Its Toronto roles are retail and marketing (checked 2026-12-08) |
| Meta | Its own careers site (`www.metacareers.com`) | Its sitemap lists 1,450 job pages with JSON-LD, but the links name no title or place, so every new page (600 KB) would have to be read for a handful of Canadian roles (none in a sample of 40; checked 2026-12-08) |
| Uber | Its own careers site (`www.uber.com/careers`) | Its pages answer HTTP 406 to anything but a browser, its job API is disallowed by `robots.txt`, and `jobs.uber.com` is behind a Cloudflare challenge (checked 2026-12-08) |
| Netflix, ServiceNow | Eightfold, SmartRecruiters | Netflix's `robots.txt` disallows everything; ServiceNow's site answers HTTP 403 (checked 2026-12-08) |
| Coursera | Its own careers site (`careers.coursera.com`) | Left Greenhouse; its sitemap lists no jobs, and its search page showed none and sometimes answers with a bot challenge (checked 2027-01-02) |
| Credit Genie | None found | Its Ashby board is gone, its website has no careers page, and nothing answers on Greenhouse or Lever (checked 2027-01-02) |
| Danaher | Workday (`danaher.wd1/DanaherJobs`) | Readable, but 9 of its 10 recent Concord matches are mechanical, electrical, test or cloud roles; one forward deployed engineer (checked 2027-01-02) |
| Oracle, Adobe, Expedia, TikTok, Samsung AI Centre | Oracle Cloud HCM, Phenom, Workday, own site, Greenhouse | Readable, but no Toronto tech roles open today (checked 2026-12-08) |

### Adding a company

1. Find its careers page and note the job-board system from the URL:

   | ATS | URL looks like | `slug` |
   |---|---|---|
   | Greenhouse | `boards.greenhouse.io/<slug>` or `job-boards.greenhouse.io/<slug>` | `<slug>` |
   | Lever | `jobs.lever.co/<slug>` | `<slug>` |
   | Ashby | `jobs.ashbyhq.com/<slug>` | `<slug>` |
   | Workday | `https://<tenant>.<wdN>.myworkdayjobs.com/en-US/<site>` | `<tenant>.<wdN>/<site>` (TD: `td.wd3/TD_Bank_Careers`); pasting the whole URL works too |
   | SAP SuccessFactors | a careers site like `jobs.scotiabank.com` whose `/sitemap.xml` is a job feed and whose `robots.txt` allows it | the host (`jobs.scotiabank.com`); a pasted careers URL works too |
   | Eightfold | `https://<host>/careers?…` (the page says "Powered by Eightfold"), e.g. `jobs.autodesk.com` or `hsbc.eightfold.ai/careers?domain=hsbc.com` | the host (`jobs.autodesk.com`); on an `*.eightfold.ai` host add the `domain=` value: `hsbc.eightfold.ai/hsbc.com`. A pasted careers URL works too |
   | JSON-LD (Radancy, iCIMS, Phenom) | `jobs.<company>.com/job/<city>/<title>/<n>/<id>` (Radancy, "TalentBrew"), `careers-<company>.icims.com/jobs/<id>/<title>/job` or `careers.<company>.com/us/en/job/<id>/<title>` (Phenom) | the host (`jobs.intuit.com`); check first that its `/sitemap.xml` lists job pages and its `robots.txt` allows them |
   | Recruitee | `<slug>.recruitee.com` | `<slug>` (Huawei Canada: `huaweicanada`) |

   Amazon, IBM, Atlassian, Google, Shopify and AMD have readers of their own (`"ats": "amazon"`, `"ibm"`,
   `"atlassian"`, `"google"`, `"shopify"`, `"amd"`, with the slugs `amazon.jobs`, `ibm.com`, `atlassian.com`,
   `google.com`, `shopify.com` and `amd.com`); they are already watched.

2. Add `{"name": "…", "ats": "…", "slug": "…"}` to `companies` in `targets.json`. Add `"priority": true` for a
   favourite.
   - **Ashby companies that embed their board.** Some companies show their Ashby board inside their own careers
     page and switch off `jobs.ashbyhq.com/<slug>`, so a job link there says "job not found". For those, add
     `"careers_page": "<their careers page>"` (Didero: `https://www.didero.ai/careers`), and alerts link to
     `<careers page>?ashby_jid=<job id>`, which opens the role on their page (its form is behind the page's
     Application tab, one tap away).
3. Commit. Telegram confirms within a few minutes: a wrong slug fails the check (Greenhouse, Workday and Eightfold
   answer 404 or 403, Lever and Ashby answer with an empty list, which shows as "0 jobs").

---

## SuccessFactors boards

Scotiabank, Rogers and NTT DATA use SAP SuccessFactors careers sites. Their `/services/` job feed is closed to robots (`robots.txt`),
but `/sitemap.xml` is allowed, and it is an RSS feed of every open job with its full description.
- **About every hour.** The feed is the employer's whole job list (Scotiabank: 1,300+ jobs, 11 MB compressed, with no way
  to ask only for what changed), so it is downloaded once an hour: about 310 MB a day for the three (NTT DATA's lists 1,200 jobs worldwide in 1.8 MB).
- **No posting dates.** The feed doesn't carry them, so alerts from these boards have no 🕒 line, and the first-look 👀
  summary says so and lists all the board's matching roles, since none can be called old.
- **Guards.** A feed that suddenly lists less than half of what it did is treated as a failed fetch (so no job looks
  closed, and none re-alerts when the full feed returns). Downloads are capped at 64 MB, and a job link that leaves
  the careers site is ignored.
- **Add another** SuccessFactors employer by using its careers host as the slug, after checking that its
  `robots.txt` doesn't disallow `/sitemap.xml`.

---

## Eightfold boards

Autodesk, Microsoft, HSBC, Qualcomm, Ericsson, Morgan Stanley, PayPal and Fortive (Intelex) run their careers sites on Eightfold. ATS Radar reads
the JSON API those pages use themselves (`/api/pcsx/search`, or `/api/apply/v2/jobs` on sites without it), which
their `robots.txt` allows. Requests carry the careers page's own `Origin` and `Referer`, and our own `User-Agent`.

- **Canada only.** Each board is searched for Canada, 10 postings a request. That search is fuzzy (it can return
  jobs in Brazil), so a posting is kept only when one of its locations is in Canada; its other places are left out.
  More than 400 Canadian postings is an error: the search didn't filter.
- **Every page, or an error,** as on Workday: a listing that ends short of its count is a failed fetch, so no job
  looks closed.
- **Descriptions** (for the fit score) come from each job's own API page, read only for roles that pass the title
  and location rules.
- **Visitor cookies.** Microsoft's site refuses (HTTP 429) any request that doesn't send back the visitor cookies it
  sets, so each Eightfold site gets its own cookies back for the rest of that poll, as a browser would. They are
  never saved, and no other site gets cookies.
- **Every 30–40 minutes.** All Eightfold sites share one backend, which refuses quick bursts (HTTP 429), so every
  Eightfold request is 2.5 s apart. Each poll spends at most 90 s listing Eightfold boards, alongside Workday rather
  than after it. A refused request is retried once after 10 s; two refusals in a row stop Eightfold for that run, and
  a board refused three runs in a row is reported like any failing board. A test fails if more boards would stretch a
  refresh past 45 minutes.
- **Read elsewhere:** Citi and NVIDIA also have Eightfold sites, but their Workday boards are live, so they are read
  there.
- **Add another** Eightfold employer with its careers host as the slug (`jobs.autodesk.com`). When the site is on
  `<company>.eightfold.ai`, add the `domain=` value from its careers URL: `hsbc.eightfold.ai/hsbc.com`.

---

## Own careers sites: Amazon, IBM, Atlassian, Google, Shopify, AMD

These six post on their own careers sites, each backed by one public listing that the site's own pages use and that
`robots.txt` allows.

- **Amazon** (`www.amazon.jobs/en/search.json`): every Canadian posting, newest first, 100 a request (about 350
  today, so 4 requests a run). The listing carries each job's description and qualifications, so nothing else is
  read. Apply opens Amazon's application page; Details, the job page.
- **IBM** (`www-api.ibm.com/search/api/v2`, the search behind ibm.com/careers): every Canadian posting, 100 a
  request (about 55 today). **Confluent** (the Kafka company) and **Red Hat** hire through it, so a role whose title
  names them alerts as 🏢 Confluent or Red Hat. IBM's listing has no real description and its job pages are behind a
  bot check, so these roles are scored on the title alone ("title only"). "Multiple Cities" reads as Canada-wide.
- **Atlassian** (`www.atlassian.com/endpoint/careers/listings`): one 1.5 MB file with every Atlassian job in the
  world, read about every hour; only roles placed in Canada are kept (most are remote within Canada). It has no
  posting dates, so its alerts have no 🕒 line, like SuccessFactors boards. Apply opens the job's iCIMS form.
- **Google** (`www.google.com/about/careers/applications/jobs/results`, searched for Toronto, newest first): the job
  data its results page carries (1.5 MB), one request about every 30 minutes. `robots.txt` allows only the first page, so ATS Radar sees the
  **newest 20** Toronto-area roles (about 45 are open; Google counts Waterloo as nearby). That is enough to catch each
  new role, since far fewer than 20 appear in half an hour. A role that drops off the first page hasn't closed, so it
  stays in the check-in. A YouTube or DeepMind role alerts under that name.
- **Shopify** (`www.shopify.com/careers/sitemap.xml`): every open role's page link (about 110 roles, 25 KB), every
  run. The links name no place, so a new role whose title passes is read once for its place, posting day and
  description (the page's schema.org microdata); until then the sitemap's last-changed day dates it, and a page that
  can't be read is tried again next run. Most engineering roles are "Remote – Americas", which counts as remote. Apply
  opens the job page, whose form is at the bottom. `robots.txt` disallows Shopify's search, which is never used.
- **AMD** (`careers.amd.com/api/jobs`, its careers site's search, for Canada): every Canadian posting with its
  description, 100 a request (about 80 today, mostly silicon design in Markham), about every 30 minutes since the
  answer is 1.3 MB. Chip-hardware titles (silicon, firmware, FPGA, RTL…) carry a −2 penalty, so they wait for the
  check-in. Apply opens AMD's iCIMS application.
- **Guards,** as for the other systems: a listing that ends short of its count, or one over its limit (Amazon 1,000,
  IBM 300, AMD 400: the country filter didn't apply), is a failed fetch, and an Apply link that leaves the employer's site is
  replaced by its job page (IBM's is dropped). A changed API shape is an error, never "no jobs".

---

## JSON-LD careers sites

Intuit, Moody's and Munich Re run Radancy ("TalentBrew") careers sites; Mackenzie Investments, Kinaxis and Applied
Systems run iCIMS; OpenText, eBay, Bell and Thermo Fisher (which bought Clario) run Phenom. None has a public job API, but each site's `/sitemap.xml` (allowed by `robots.txt`) links every open job's page, and each job
page describes the job in schema.org JSON-LD (`JobPosting`: title, places, posting date and description), the data
search engines read.

- **Every run, one request:** the sitemap (Intuit lists 600+ jobs worldwide in 25 KB). Thermo Fisher's 2,400 jobs are
  split over seven sitemaps, so it takes eight.
- **Pages only for new, likely roles.** A Radancy link names the city (`/job/toronto/…`), so a job page is read only
  for a new role whose title and city pass the rules. iCIMS and Phenom links name no place, so a new role whose title
  passes is read for its place (iCIMS with `?in_iframe=1`, the page without its frame); meanwhile the sitemap's
  last-changed day dates it. A page that can't be read, or has no `JobPosting` (Phenom keeps some closed jobs in its
  sitemap), is tried again next run, and the role isn't recorded as seen until then.
  At most 40 pages are read per site and run, so a big new site (Thermo Fisher) catches up over several runs.
- **Until its page is read** a role's title comes from its link ("Senior Staff Software Developer"), and the alert
  uses the page's real title.
- **Guards:** a sitemap that isn't one (an error page, an RSS feed) is a failed fetch, and links that leave the
  careers site are ignored.
- **Add another** Radancy, iCIMS or Phenom employer with its careers host as the slug (`jobs.intuit.com`), after
  checking that its `/sitemap.xml` lists job pages (Phenom's: `/<country>/<language>/job/<id>/<title>`).

---

## Recruitee boards

Huawei Canada posts on Recruitee. Each Recruitee careers site (`<slug>.recruitee.com`) publishes
`/api/offers/`, a public feed of every published offer with its places and description (`robots.txt` disallows only
`/v/`). ATS Radar reads it about every 30 minutes, since it is large (Huawei's: about 190 offers, 2.6 MB), and keeps
the roles whose places pass the location rules (Huawei's are in Markham, Waterloo, Ottawa, Montréal, Vancouver and
Edmonton). Apply opens the offer's Recruitee application form. A feed without `offers`, or offers without ids or
titles, is a failed fetch; an empty list is a board with no openings. Add another Recruitee employer with its
subdomain as the slug.

---

## Workday boards

Most banks, insurers and payment networks post on Workday. Workday has no public API, so ATS Radar reads the JSON
feed the careers site itself uses: `POST /wday/cxs/<tenant>/<site>/jobs` for the list, and the job page for the
details. Requests carry the careers page's own `Origin`, `Referer` and `Accept-Language` headers, and our own
`User-Agent` (never a browser's).

- **Filtered at the source, loosely.**
  - **Location:** Canada from the board's country filter, or every Canadian location value when there is none.
  - **Job families:** every family except clearly non-technical ones (sales, branch, claims, HR, legal, finance…).
    Banks file some engineers under business lines ("TD Asset Management"), so only obvious non-engineering
    families are skipped. On each board, whichever family filter (broad or detailed) leaves fewer postings is used.
  - **Effect:** a bank with 2,000 postings costs a few pages. The filters are worked out once a day per board, or
    again after you edit `places`.
- **Every page, or an error.** A partial listing is never used: roles missing from it would look closed. More than
  400 postings after the filters is an error too, because it means the filters didn't apply.
- **"2 Locations".** The list shows only the first location. When that one doesn't match, the job page is read for
  the rest. The job page also gives the description (for the fit score) and the exact posting day.
- **Every 30–40 minutes.** Each poll spends at most 150 s on Workday (about 25 boards), oldest boards first, with all
  Workday requests paced 1.5 s apart. A board takes about 4 requests to read, so 80 boards need about 4 polls. A test
  fails if adding boards would stretch that past 45 minutes; raise `WORKDAY_RUN_BUDGET` when it does.
- **`--check` reads the newest boards first,** within a 520 s budget (the Validate workflow times out at 600 s), so
  a board you just added is always checked even if older ones run out of time.
- **Cloudflare.** From GitHub's servers, about one Workday request in five is refused (HTTP 429) at random. Each
  refusal is retried after 5 s and then 15 s, which almost always works. If two requests in a row are still refused,
  the run stops asking Workday. You hear about it only after three runs with no Workday answers at all.
- **Check what the filters skip** with `python3 poller.py --audit`. Section 0 lists, per board, the filters, the
  skipped families with their Canadian posting counts, and any engineering titles found in them.

---

## Setup (once)

1. **Telegram bot.** In @BotFather run `/newbot` and copy the token. Send `/start` to the new bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `message.chat.id`.
2. **iPhone.** Set Telegram links to open in Safari, and allow your autofill extension (see
   [Applying from your phone](#applying-from-your-phone)).
3. **Secrets.** Repo → Settings → Secrets and variables → Actions, or:
   ```bash
   gh secret set TELEGRAM_BOT_TOKEN
   gh secret set TELEGRAM_CHAT_ID
   ```
   Two more are optional and personal: `LINKEDIN_SEARCHES` and `REFERRAL_MESSAGES` set up the referral buttons (see
   [Getting referrals](#getting-referrals)).
4. **A muted chat for everything that isn't a job (optional).** A "silent" message still shows on the notification
   screen, so to keep it to job alerts only, send the rest to a second chat that you mute:
   - **Where each message goes.**

     | Chat | Gets | Sound |
     |---|---|---|
     | Job chat (`TELEGRAM_CHAT_ID`) | 🔥 and ✅ job alerts, and the ➕ summary of matches beyond `max_per_run` | 🔔 (✅ and ➕ are silent with `quiet_below_hot`) |
     | Status chat (`TELEGRAM_STATUS_CHAT_ID`) | 👀 first looks, ⚠️/✅ board warnings, Workday notices, the 📡 check-in with its 📥 weaker matches, config checks, the 🧪 sample | silent |

   - **Set it up.** In Telegram create a group (for example "ATS Radar status") and add your bot. Send any message in
     it, open `https://api.telegram.org/bot<TOKEN>/getUpdates` in Safari and copy that group's `chat.id` (a negative
     number, like `-123456789` for a plain group or `-100123456789` for a supergroup). Then run `gh secret set TELEGRAM_STATUS_CHAT_ID`.
   - **Mute the group:** Telegram → the group → Mute → Forever. Glance at it once a day: the 📡 check-in is your
     sign that polling is alive, and cron-job.org's failure emails (step 8) are the backstop.
   - **Without the secret,** everything goes to the job chat, with non-job messages silent.
   - **If the secret is wrong,** or the bot isn't in that group, the status messages come to the job chat, silently,
     after one ⚠️ note, so nothing is lost.
5. **Test.** Actions → *Validate targets* → Run workflow. Expect the ✅ report and a 🧪 sample alert (in the status
   chat, if you set one up). Tap **Apply**,
   confirm Safari opens the form and your extension fills it in. Don't submit the sample.
6. **Seed.** Actions → *Poll ATS Feeds* → Run workflow. Expect 👀 summaries. Workday boards seed over the next few
   polls.
7. **Token for the scheduler.** GitHub → Settings → Developer settings → Fine-grained tokens: this repository only,
   permission *Actions: Read and write*, longest expiry. **Add a calendar reminder to renew it**: when it expires,
   polling stops.
8. **cron-job.org.** Create a job:
   - URL: `https://api.github.com/repos/<you>/ats-radar/actions/workflows/poll.yml/dispatches`, method `POST`
   - Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`,
     `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
   - Body: `{"ref":"main"}`
   - Schedule: every 10 minutes (`*/10 * * * *`). Expect HTTP 204. Turn on failure notifications.

If a bot token is ever exposed, send `/revoke` to @BotFather and set the new one with `gh secret set`.

---

## Tuning `targets.json` (editable from GitHub Mobile)

Prefer loose: when unsure, use a penalty rather than `never`, so a role lands in the digest instead of vanishing.

| You want to… | Put the word in | Effect |
|---|---|---|
| count a title as an engineering role | `filters.role` | a title needs at least one of these |
| drop a kind of role completely | `filters.never` | only for levels and job functions (intern, recruiter…), never team names |
| drop junior roles | `filters.junior` | rejects unless a `filters.senior` word is also there |
| let a level outrank "junior" | `filters.senior` | "senior", "staff", "lead", "II", "manager"… |
| make a kind of role a weaker fit | `scoring.penalties` under `"-1"` … `"-5"` | lowers the score; −2 or worse is never 🔥; below 0 waits for the digest |
| make a skill count | `scoring.skills` | adds its weight when found in the title or description |
| add a GTA place | `filters.places` (or `places_in_ontario` if the name exists elsewhere, e.g. Burlington) | the second kind counts only next to ON / Ontario / Canada |

| Setting | Now | Effect |
|---|---|---|
| `scoring.hot_score` | 6 | the score a 🔥 needs (higher = fewer 🔥) |
| `scoring.priority_bonus` | 2 | added for ★ companies |
| `alerts.quiet_below_hot` | false | true makes ✅ alerts silent, so only 🔥 rings |
| `alerts.max_per_run` | 15 | alerts per run; any beyond go in one ➕ summary |
| `alerts.digest_days` | 14 | how far back a new board's 👀 summary looks |
| `alerts.checkin_hour` | 12 | the daily 📡 check-in hour, Toronto time |

Every change is validated and compared on Telegram (see [above](#after-you-edit-targetsjson)). When you change a word
list, add an example to `fixtures/title_corpus.json` or `location_corpus.json`, so the tests catch over-filtering
later.

---

## Commands

```bash
python3 poller.py --dry-run --days 14    # current matches with scores and tiers; no Telegram, no state
python3 poller.py --audit                 # the whole filtering funnel, to spot over-filtering
python3 poller.py --check                 # validate targets.json against the live boards (what validate.yml runs)
python3 poller.py --check --compare old-targets.json   # ...and report how the matches differ from old-targets.json
python3 poller.py                         # one real poll (needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID;
                                          # TELEGRAM_STATUS_CHAT_ID is the optional muted chat)
```

Without Telegram secrets, `--check` prints its messages instead of sending them, and ignores your two referral
secrets, so they can never end up in a log. `--audit` prints these sections:
- **0. Workday filters:** per board, the filters and what they skip.
- **1. Title gate:** what each title rule rejects.
- **2. Location:** the location verdicts, including rejected locations that mention Canada.
- **3. Rejected titles:** titles rejected in the GTA or Canada, by reason.
- **4. Broad matches:** matches only through "engineering" or "development".
- **5. Tier mix:** the 30-day 🔥 / ✅ / 📥 counts.

---

## Reliability, limits and cost

- **Nothing fails silently.**
  - A changed API shape is an error, never "no jobs".
  - A board that fails three polls in a row alerts you.
  - A board that suddenly lists nothing warns you.
  - If the 📡 check-in stops, polling has stopped.
- **Alerts are never repeated.**
  - A job is recorded as seen only after Telegram accepts its alert, so a failed send is retried next run.
  - 📥 jobs are recorded at once and held in `state.json` until a check-in delivers them: the newest 150 are kept,
    and closed roles are dropped.
- **Polite polling.**
  - At least 0.5 s between requests to one host (1.5 s across all of Workday, 2.5 s across all of Eightfold), a 12 s
    timeout, and our own `User-Agent`.
  - Each poll is capped: 150 s per job-board system, 150 s for Workday and 90 s for Eightfold (each in parallel with
    the others), 120 s for follow-up lookups. Amazon and IBM cost about 5 requests a run, Google, AMD and each Recruitee feed one every 25 minutes, Atlassian one an hour, Shopify and each JSON-LD site one a run plus a page per new likely role. A poll takes
    about 2–4 minutes against a 10-minute limit.
- **Cost: free, because the repo is public.**
  - GitHub Actions minutes are free and unlimited for public repositories on standard runners.
  - **Don't make the repo private.** Private repos get 2,000 minutes a month; ATS Radar would use about 12,000.
  - cron-job.org and Telegram are free.
- **GitHub outages.** Polls are started by cron-job.org calling GitHub directly, so they usually keep running even
  when GitHub's pull-request webhooks are delayed. Check [githubstatus.com](https://www.githubstatus.com) if
  something looks stuck.
- **Public repo, no personal data.** `targets.json` holds companies and words, never a name or a résumé. Commits use
  the GitHub noreply address, and secrets live only in Actions secrets, including the optional, personal
  `LINKEDIN_SEARCHES` and `REFERRAL_MESSAGES` (your school, past employers and wording). They are sent only to
  Telegram and never printed in the public logs.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| ⚠️ *TELEGRAM_STATUS_CHAT_ID doesn't work* (in the job chat) | The status chat id is wrong, or the bot is not in that group | Add the bot to the group, or set the secret again; until then status messages come to the job chat |
| No 📡 check-in today (open the status chat daily if you muted it: that is where it arrives) | Polling stopped: the scheduler token expired, cron-job.org failed, or GitHub had an outage | Check cron-job.org's history (expect 204), renew the token, check githubstatus.com |
| ⚠️ *targets.json validation failed* | A real config problem: invalid JSON, a wrong slug (404), an unknown host | Fix the line it names and push again |
| ℹ️ *Not checked this time* | A board timed out or Workday refused it during the check | Nothing; the poller keeps trying |
| ⚠️ *X failed 3 runs in a row* | The board is down or moved | A 404 means it moved: find the new careers URL and update the slug |
| ⚠️ *returned 0 jobs* | The company changed its careers site | Find the new board and update the slug |
| Apply opens inside Telegram | Telegram's in-app browser | Telegram → Settings: open links in Safari |
| ⚠️ *LINKEDIN_SEARCHES line N …* or *REFERRAL_MESSAGES line N …* in the config check | That line of the secret is wrong: not an `https://…linkedin.com` link, an unknown `{placeholder}`, or no room left for the title | Fix the line and set the secret again |
| No saved-search buttons on alerts | `LINKEDIN_SEARCHES` isn't set, or every line was skipped | Set it (see [Getting referrals](#getting-referrals)), then run *Validate targets* to check |
| A role you expected never arrived | It was filtered | `python3 poller.py --audit` shows which rule rejected it; loosen that list and add a corpus example |
| Too many alerts | Volume | Raise `hot_score`, add penalties, or lower `max_per_run` |

---

## Develop

```bash
python3 -m unittest discover -v    # no network, no secrets
python3 poller.py --check          # validate targets.json against the live boards
python3 docs/make_screenshots.py   # re-render the README screenshots (needs Chrome)
```

- **`poller.py`:** everything, standard library only (Python 3.11+). `test_poller.py`: the tests.
- **`fixtures/`:** trimmed real API responses for each job board. The contract tests use them to prove that a changed
  API shape is reported as a failure, never mistaken for "no new jobs".
- **`fixtures/title_corpus.json` and `location_corpus.json`:** real and future-employer titles and locations, each
  with the decision it must get. They are the guard against over-filtering.
- **`state.json`:** the ids already seen per board, committed by the workflow. Delete a board's entry to re-seed it,
  or the whole file to start over.
- **Workflows:**
  - `poll.yml` runs only on `workflow_dispatch`;
  - `validate.yml` runs on pushes to `main` that touch `targets.json`, or by hand;
  - `test.yml` runs the tests on pull requests.
- **`CLAUDE.md`:** the project's rules for coding agents. Changes go in one PR with tests, then `/simplify` and
  `/code-review`. **This README is updated in the same PR** whenever behaviour, messages, boards or settings change,
  and the screenshots are re-rendered when a message changes.

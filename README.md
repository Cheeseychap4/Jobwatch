# jobwatch

Polls job boards and pushes newly posted adverts to Telegram. Standard library
Python, runs free on GitHub Actions.

**Target:** a trainee forensic psychologist post, through the HMPPS national
campaign or an NHS or private secure hospital. Everything else is a fall-back
that counts towards Stage 2: assistant psychologist, psychological assistant,
programme facilitator, treatment manager, OPD services, and psychology or
forensic research posts.

## Files

| File | What it does |
|---|---|
| `watch.py` | The monitor. No dependencies. |
| `monitors.json` | The searches. Edit this, not the code. |
| `profile.json` | Screening rules and career-stage settings. Edit this, not the code. |
| `state.json` | What has been seen and alerted on. Written by the workflow; don't edit. |
| `merge_state.py` | Merges two runs' `state.json` so overlapping runs never conflict. |
| `.github/workflows/jobwatch.yml` | Schedule, Telegram secrets, state saving. |

## Sources

Each monitor in `monitors.json` has a `source`:

- `"nhs"`: an NHS Jobs search URL, filtered by `max_miles`.
- `"moj"`: the HMPPS / MoJ board (`jobs.justice.gov.uk`), one search per
  keyword. Prison posts are never on NHS Jobs. The board gives a salary band,
  not an AfC band, so `max_salary` stands in for band filtering. Its location
  is often a service name, so the job title is read for the prison name too.
- `"feed"`: a provider's own sitemap. A sitemap gives only URLs, so a new
  advert is opened once to read its location and check it hasn't already
  closed. Where the URL has no title either (Priory), the title is read from
  the advert too (`title_pattern`). URL path words count towards geography:
  G4S, for example, puts the town in the URL.

`moj` and `feed` give a place, not a distance, so geography works off
`towns` (in radius) and `exclude_towns` (out of radius). Anything
unrecognised is decided by `unknown_location`: `"keep"` alerts it,
`"drop"` discards it. Matching is whole-word.

Filters on every monitor: `title_filter`, `exclude_title`,
`exclude_discipline` (other professions, overridden by `protect_title`),
`bands`, `allow_unknown_band`, `max_salary`, and `every_pass: false` for a
monitor that only needs to run once per workflow run.

## Career stage (`profile.json` → `stage`)

- **Trainee posts** (titles matching `priority_title`, minus
  `priority_exclude`, which keeps out clinical, counselling and educational
  trainees). These alert first, under a 🚨 header. They skip the title, band,
  salary and seniority filters but still have to pass geography. They are
  re-sent daily until the closing date, or until the advert leaves the listing
  where no closing date is given, for up to 28 days.
- **`fallbacks_live`**: `false` means only trainee posts alert. Fall-backs are
  still marked as seen, so switching them on later doesn't flood the chat.
- **`pay_floor`**: a fall-back role whose pay tops out below this still
  alerts, but it is tagged near-miss and sent last.
- **Setting**: every alert says `hospital` or `prison`, and hospital roles are
  sent before prison roles.
- **`never_title`**: nothing gets past this, trainee posts included. It
  covers internal-only and EOI posts, bank, sessional, voluntary and honorary.
- **Forensic only**: the general NHS searches (`psychology`, `psychologist`,
  `assistant psychologist`) and Priory keep a fall-back only if its title or
  employer says forensic, secure, prison, OPD or similar (`fallback_context`).
  The `forensic` search catches the rest by its full-text match. Talking
  Therapies, PWP, stroke, perinatal, older adults, CAMHS and similar posts are
  excluded by title, because they don't count towards forensic Stage 2.
- **`stage2_signal`**: if a fall-back advert mentions Stage 2, the QFP or
  supervised practice, the alert says `Stage 2 mentioned`. That's the best
  sign the post would count towards Stage 2.

## Alerts

Two or three lines, built for a phone:

```
🚨 TRAINEE FORENSIC PSYCHOLOGIST        (trainee posts only)
Trainee Forensic Psychologist           (linked to the advert)
HMPPS, Psychology Services · prison · £36.2k-£37.9k · closes 6 Nov
⚠️ needs a 2:1                          (only when something fired)
```

The warning line covers NHS Jobs adverts, whose essential criteria are
checked against the rules in `profile.json`. It also appears on a fall-back
role paying under the floor. Rules are `block` (can't meet it) or `nearmiss`
(could nearly get it). Each has `any` (fire on these phrases) and an
optional `unless` (stay quiet if one of these is also present). This is a
keyword match, not a judgement.

Reminders say `🚨 Still open - closes 15 Dec` with the link. A search that
finds nothing twice in a row gets a one-line ⚠️, at most daily. The weekly heartbeat is one
✅ line, plus the names of any searches that came back empty.

## Running

```
python watch.py                       # one pass, or a timed loop via JOBWATCH_LOOP_SECONDS
python watch.py --check               # validate monitors.json and the stage regexes, no network
python watch.py --demo                # send a TEST trainee alert to Telegram
python -m unittest discover -s tests  # offline tests, no network
```

GitHub throttles the 15-minute cron to roughly one firing every five hours,
and sometimes 18 (measured Oct–Dec 2026). So each run stays alive for 5.5
hours, sweeps every 10 minutes, and queues its own successor as its last
step. That gives 24-hour cover. The schedule is only a backup that restarts
the chain if it breaks. A run whose monitor step failed doesn't queue a
successor, so a crash can't loop. Before Dec 2026, runs lasted 45 minutes,
which covered about 14% of the day.

Every run starts with `--check` and the tests. A failure fails the run, and
GitHub emails you, but the monitor still runs.

From your phone: GitHub app → Jobwatch → Actions → jobwatch → Run workflow.
Tick **demo_alert** to get a test trainee alert, or **heartbeat** for a
status summary. Set loop_seconds to 0 for a single pass. A manual run waits
for any run already going, which can take up to 5.5 hours. To skip the wait,
cancel the running one first; its state is still saved.

A monitor that scans nothing on two checks in a row sends a "found nothing"
alert, at most once a day. A single blank page is ignored. A heartbeat listing every monitor's count is sent weekly, timed from
`state.json`. NHS Jobs' daily 07:00–09:30 maintenance page counts as an
outage, not as an empty search. A new monitor seeds silently on its first
run, and a job listed on two sources alerts only once.

## Yearly upkeep

- **April**: update `AFC_BANDS` in `watch.py` to the new Agenda for Change
  pay scales. Band inference from salary uses them.
- **After a pay rise**: update `pay_floor` in `profile.json`.
- **Before the job hunt (about Sept 2027)**: set `fallbacks_live` to `true`,
  run the workflow with demo_alert ticked, and check the last weekly
  heartbeat shows a count for every monitor.
- **HMPPS trainee campaign**: it usually opens once a year. The last one,
  "Trainee Forensic Psychologist - National Campaign" (job 11155), closed on
  6 Nov 2025, with location "National" and Psychology Services as the
  business unit. It needs the MSc completed before applying.

## Coverage (Dec 2026)

| Where the jobs are | How it's watched |
|---|---|
| HMPPS prisons, probation, the trainee campaign | MoJ board: house terms + in-radius prisons by name |
| NHS trusts within 40 miles of Leamington (e.g. BSMHFT: Reaside, Ardenleigh; CWPT; Northamptonshire; Leicestershire Partnership) | NHS Jobs, 40 miles: `assistant psychologist`, `psychologist`, `psychology`, `forensic` |
| Priory, Elysium | NHS Jobs; Priory also its own site |
| Cygnet | own site |
| Prison healthcare (Practice Plus Group) | own site |
| G4S prisons (Oakwood, Rye Hill, Five Wells) | own site |

In-radius prisons: Onley, Rye Hill, Five Wells, Hewell, Birmingham,
Featherstone, Brinsford, Oakwood, Swinfen Hall, Long Lartin, Gartree,
Leicester, Fosse Way, Bullingdon, Grendon/Springhill, Woodhill, Stafford.
They are named in each `towns` list. Region words ("East Midlands", "Thames
Valley") stay excluded, but a named in-radius place in the title wins.

Universities (jobs.ac.uk) are left out deliberately: lecturing and PhDs,
not Stage 2.

## Not covered

- **TRAC (healthjobsuk.com)** has blocked GitHub's servers behind a
  Cloudflare challenge since early November 2026. Trust posts are picked up
  from the NHS Jobs mirror instead, which can lag. The TRAC poller is in git
  history before December 2026.
- **St Andrew's Healthcare** (Northampton) recruits through iTrent, a form
  built in JavaScript that can't be read with plain requests, and doesn't
  post to NHS Jobs. Check it by hand.
- **Elysium's own site** and **Civil Service Jobs** sit behind bot checks.
  Elysium posts to NHS Jobs. The HMPPS campaign is on the MoJ board.
- **Find a Job (DWP)** refuses automated requests.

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
- `"feed"`: a private provider's own sitemap (Cygnet, Practice Plus Group
  Health in Justice). A sitemap gives only URLs, so a new advert is opened once
  to read its location and check it has not already closed.

`moj` and `feed` give a place, not a distance, so geography works off
`towns` (in radius) and `exclude_towns` (out of radius). Anything
unrecognised is decided by `unknown_location`: `"keep"` alerts it with a
"check the distance" line, `"drop"` discards it. Matching is whole-word.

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

## Alerts

Two lines: the role, linked to the advert, then where it is and the setting.
Extra lines are added for a near-miss, and when the location couldn't be
matched.

NHS Jobs alerts also carry the essential criteria as a tap-to-copy block, with
a screen line from the rules in `profile.json`:

- `[X]` **block**: can't meet it (for example, a 2:1 is essential).
- `[~]` **nearmiss**: could nearly get it (for example, forensic or secure
  experience is essential, or a set length of experience is asked for).
- `[?]` **check**: read the wording.
- `Screen: spec not on NHS Jobs`: the trust put the spec in an attachment, so
  nothing was screened.

The screen is a keyword match, not a judgement. Each rule in `profile.json`
has `any` (fire on these phrases) and an optional `unless` (stay quiet if one
of these is also present).

## Running

```
python watch.py           # one pass, or a timed loop via JOBWATCH_LOOP_SECONDS
python watch.py --check   # validate monitors.json and the stage regexes, no network
```

GitHub throttles a 15-minute cron to firings hours apart, so each run stays
alive for 45 minutes and sweeps every 5 (`JOBWATCH_LOOP_SECONDS`,
`JOBWATCH_INTERVAL_SECONDS`). State is saved after every pass.

A monitor that scans nothing sends a "jobwatch problem" alert, at most once a
day. The weekly heartbeat (Mondays 10:00 UTC) lists every monitor's count.
NHS Jobs' daily 07:00–09:30 maintenance page counts as an outage, not as an
empty search. A new monitor seeds silently on its first run, and a job listed
on two sources alerts only once.

## Not covered

- **TRAC (healthjobsuk.com)** has blocked GitHub's servers behind a
  Cloudflare challenge since early November 2026. Trust posts are picked up
  from the NHS Jobs mirror instead, which can lag. The TRAC poller is in git
  history before December 2026.
- **St Andrew's Healthcare** recruits through iTrent, which renders in
  JavaScript and can't be read without a browser.

#!/usr/bin/env python3
"""
jobwatch - polls NHS Jobs, the HMPPS / MoJ jobs board and private secure
providers' own feeds, and pushes newly posted adverts to Telegram.
Standard library only.

Each monitor in monitors.json declares "source": "nhs" (default), "moj" or
"feed". Screening rules and the career-stage settings live in profile.json.
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONFIG_FILE = "monitors.json"
STATE_FILE = "state.json"

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

MAX_ALERTS_PER_MONITOR = 12
# How long a monitor is allowed to keep scanning nothing before it says so
# again. Long enough that an empty search is not a daily nag, short enough
# that a dead monitor cannot hide until the weekly heartbeat.
ZERO_ALERT_SECONDS = 24 * 3600
HEARTBEAT_SECONDS = 7 * 24 * 3600 - 3600   # weekly, an hour's slack
ADVERT_BASE = "https://www.jobs.nhs.uk/candidate/jobadvert/"


# Agenda for Change annual pay ranges, England, effective 1 April 2026.
# Source: NHS Employers "Pay scales for 2026/27".
AFC_BANDS = {
    "2": (25272, 25272),
    "3": (25760, 27476),
    "4": (28392, 31157),
    "5": (32073, 39043),
    "6": (39959, 48117),
    "7": (49387, 56515),
    "8a": (57528, 64750),
    "8b": (66582, 77368),
    "8c": (79504, 91609),
}


def detect_bands(title, salary):
    """Best-effort band detection. Returns a set of band labels, or an
    empty set when the advert gives no usable signal.

    A band named in the title wins. NHS Jobs search cards carry no band
    field, so otherwise the band is inferred from the salary."""
    found = set()
    for m in re.finditer(r"band\s*([2-9])([a-d])?\b", title, re.I):
        found.add(m.group(1) + (m.group(2).lower() if m.group(2) else ""))
    for m in re.finditer(r"band\s*[2-9][a-d]?\s*/\s*([2-9])([a-d])?\b",
                         title, re.I):
        found.add(m.group(1) + (m.group(2).lower() if m.group(2) else ""))
    if found:
        return found

    # Otherwise infer from an annual salary range.
    pay = annual_salary_range(salary)
    if not pay:
        return found
    lo, hi = pay
    for label in AFC_BANDS:
        bmin, bmax = AFC_BANDS[label]
        if bmin <= lo <= bmax or lo <= bmin <= hi:
            found.add(label)
    return found


def band_number(label):
    m = re.match(r"([2-9])", label)
    return m.group(1) if m else label


def salary_window(labels):
    """Annual pay window spanned by a set of band labels."""
    rng = [AFC_BANDS[l] for l in AFC_BANDS if band_number(l) in labels]
    if not rng:
        return None
    return min(r[0] for r in rng), max(r[1] for r in rng)


def annual_salary_range(salary):
    """(lo, hi) annual figures from a salary string, or None if not annual.

    Prefers figures marked with a pound sign, falls back to bare numbers,
    and ignores hourly rates and anything under £5,000 (a pro-rata actual,
    not a full-time salary)."""
    if not salary:
        return None
    text = salary.replace(",", "")
    amounts = [int(a.split(".")[0])
               for a in re.findall(r"£\s*(\d{4,}(?:\.\d+)?)", text)]
    if not amounts:
        # No currency symbol. Bare four-to-six digit numbers only, so a grade
        # ("SCP 5-8") or a year ("2026") is not mistaken for pay.
        amounts = [int(a) for a in re.findall(r"(?<![\d.£])(\d{5,6})(?![\d.])", text)]
    amounts = [a for a in amounts if 5000 <= a <= 300000]
    if not amounts:
        return None
    if "hour" in salary.lower() and max(amounts) < 10000:
        return None
    return min(amounts), max(amounts)


# Pages are cached for the length of a pass (cleared between passes), so two
# monitors reading the same page cost one request.
_CACHE = {}

# Fetch errors, keyed by monitor name. A source that refuses the runner and a
# search that genuinely has no hits both end a pass with nothing; only this
# register tells them apart, so the weekly heartbeat can say which happened
# instead of blaming the page layout for both.
_FETCH_ERRORS = {}


def note_fetch_error(monitor, detail):
    _FETCH_ERRORS.setdefault(monitor, []).append(detail)


_STATS = {"fetched": 0, "cached": 0, "retried": 0}


def fetch(url):
    if url in _CACHE:
        _STATS["cached"] += 1
        return _CACHE[url]
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    # A dropped connection must never quietly cost a whole employer or keyword,
    # so a transient failure is retried before it is allowed to become an error.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
            break
        except urllib.error.HTTPError as e:
            # 404 and 403 are answers, not accidents - retrying them only
            # wastes the pass. Rate limits and gateway errors are the ones
            # that clear on their own, so those are the ones worth waiting on.
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                _STATS["retried"] += 1
                print("   retry %s for %s (%s)" % (attempt + 1,
                                                   url.split("?")[0], e))
                time.sleep(5 + 10 * attempt)
                continue
            raise
        except Exception as e:
            if attempt == 2:
                raise
            _STATS["retried"] += 1
            print("   retry %s for %s (%s)" % (attempt + 1, url.split("?")[0], e))
            time.sleep(2 + 3 * attempt)
    try:
        page = raw.decode("utf-8")
    except UnicodeDecodeError:
        page = raw.decode("latin-1", "replace")
    _STATS["fetched"] += 1
    _CACHE[url] = page
    return page


def strip_tags(fragment):
    text = re.sub(r"<[^>]+>", " ", fragment)
    return html.unescape(" ".join(text.split()))


def norm(text):
    """Lower-case, punctuation-free text for loose matching."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def job_key(card):
    """Cross-source identity: employer + title, band and punctuation ignored.
    Stops one job alerting twice when it is listed on two sources (a private
    provider's own feed and NHS Jobs). Employer strings differ between
    sources, so only the first two words of the employer name are used."""
    title = re.sub(r"\bband\s*[2-9][a-d]?\b", " ", card["title"], flags=re.I)
    emp = card.get("employer") or card.get("employer_location", "")
    return norm(title) + "|" + " ".join(norm(emp).split()[:2])


# --------------------------------------------------------------------------
# NHS Jobs
# --------------------------------------------------------------------------

def _field(card, test_name):
    """Text of the element carrying data-test=<test_name>."""
    m = re.search(
        r'data-test="%s"[^>]*>(.*?)</(?:li|div|h3)>' % re.escape(test_name),
        card, re.S | re.I,
    )
    return strip_tags(m.group(1)) if m else ""


def parse_cards(page):
    """Return a list of dicts, one per NHS Jobs search-result card."""
    marks = [m.start() for m in
             re.finditer(r'class="nhsuk-list-panel search-result', page)]
    cards = []
    for i, start in enumerate(marks):
        end = marks[i + 1] if i + 1 < len(marks) else len(page)
        card = page[start:end]

        m = re.search(
            r'data-test="search-result-job-title"[^>]*>(.*?)</a>', card, re.S | re.I)
        if not m:
            m = re.search(
                r'href="(/candidate/jobadvert/[^"]+)"[^>]*>(.*?)</a>', card, re.S | re.I)
            if not m:
                continue
            title = strip_tags(m.group(2))
            href = html.unescape(m.group(1))
        else:
            title = strip_tags(m.group(1))
            h = re.search(r'href="(/candidate/jobadvert/[^"]+)"', card, re.I)
            href = html.unescape(h.group(1)) if h else ""

        ref = ""
        r = re.search(r"/candidate/jobadvert/([^?/#\s]+)", href)
        if r:
            ref = r.group(1)
        if not ref or not title:
            continue

        dist_text = _field(card, "search-result-distance")
        d = re.search(r"([\d.]+)\s*mile", dist_text, re.I)
        miles = float(d.group(1)) if d else None

        loc = _field(card, "search-result-location")

        cards.append({
            "source": "nhs",
            "ref": ref,
            "title": title,
            "url": ADVERT_BASE + ref,
            "employer_location": loc,
            "employer": loc,
            "town": "",
            "salary": _field(card, "search-result-salary").replace("Salary:", "").strip(),
            "miles": miles,
            "closing": _field(card, "search-result-closingDate").replace("Closing date:", "").replace("Closing", "").strip(),
        })
        cards[-1]["bands"] = detect_bands(cards[-1]["title"], cards[-1]["salary"])
    return cards


def fetch_cards(url, pages):
    """Cards across the first `pages` NHS Jobs result pages, de-duplicated."""
    seen_refs, out = set(), []
    for p in range(1, max(1, pages) + 1):
        u = url if p == 1 else url + "&page=%d" % p
        page = fetch(u)
        if p == 1 and re.search(
                r"NHS Jobs service is currently unavailable"
                r"|planned downtime|assets/maintenance", page, re.I):
            # jobs.nhs.uk runs a daily 07:00-09:30 maintenance window and
            # serves a static "planned downtime" page for every URL. That is
            # the site being down, not an empty search - raise so the caller
            # treats it as a transient outage instead of firing a false
            # "scanned nothing" alarm on every NHS monitor.
            raise RuntimeError("NHS Jobs in scheduled maintenance")
        cards = parse_cards(page)
        fresh = [c for c in cards if c["ref"] not in seen_refs]
        if not fresh:
            break
        seen_refs.update(c["ref"] for c in fresh)
        out.extend(fresh)
    return out


def slug_title(url):
    """Human-ish title from the last path segment of a job URL."""
    seg = [s for s in url.split("?")[0].split("/") if s]
    if not seg:
        return ""
    s = seg[-1]
    s = re.sub(r"\.(html?|aspx)$", "", s, flags=re.I)
    s = re.sub(r"[-_]+", " ", s)
    s = re.sub(r"\s+\d+$", "", s)          # trailing id, e.g. "support worker 399"
    return s.strip().title()


def feed_probe(url, location_pattern, closed_pattern=""):
    """Open one provider advert; return (location, closed).

    Provider sitemaps carry no location, and they also lag behind closures -
    Practice Plus Group's sitemap still listed an Assistant Psychologist whose
    advert already read "Vacancy Not Found". So the same fetch does both jobs.
    Only ever called for an advert that is BOTH new and past the title filter,
    so it costs a handful of requests a run rather than hundreds."""
    try:
        page = fetch(url)
    except Exception as e:
        print("   advert lookup failed for %s: %s" % (url, e))
        return "", False
    if closed_pattern and re.search(closed_pattern, page, re.I):
        return "", True
    if not location_pattern:
        return "", False
    m = re.search(location_pattern, page, re.S | re.I)
    return (strip_tags(m.group(1)).strip() if m else ""), False


def fetch_feed_cards(mon):
    """Vacancies from a private provider's own sitemap.

    Private hospitals and prison-healthcare providers do not post everything
    to NHS Jobs, so each is read from the system it actually recruits on. A
    sitemap carries only URLs: the title comes from the slug, and the
    location is read off the advert later (feed_probe), new adverts only."""
    page = fetch(mon["url"])
    employer = mon.get("employer", "")
    out, seen = [], set()
    for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", page):
        u = html.unescape(u)
        if mon.get("url_filter") and not re.search(mon["url_filter"], u, re.I):
            continue
        title = slug_title(u)
        if not title or u in seen:
            continue
        seen.add(u)
        out.append({"source": "feed", "ref": "feed:" + u, "url": u,
                    "title": title, "town": "", "salary": "",
                    "employer": employer, "employer_location": employer,
                    "miles": None, "closing": "", "bands": detect_bands(title, "")})
    return out


MOJ_BASE = "https://jobs.justice.gov.uk"


def parse_moj_cards(page):
    """Cards from an MoJ / HMPPS jobs board search page.

    The board publishes a salary BAND rather than a grade and a Business Unit
    rather than a town, so grade is judged on the salary ceiling (max_salary)
    and geography on the establishment name."""
    cards = []
    for a in re.split(r'<article class="article article--result', page)[1:]:
        h = re.search(r'href="(%s/careers/JobDetail/[^"]+)"' % re.escape(MOJ_BASE), a)
        if not h:
            continue
        url = html.unescape(h.group(1))
        text = strip_tags(a)
        # The title is the anchor's own text; the article tag is split open by
        # the delimiter above, so the flattened text starts with tag leftovers.
        t = re.search(r'href="%s/careers/JobDetail/[^"]+"[^>]*>(.*?)</a>'
                      % re.escape(MOJ_BASE), a, re.S)
        title = strip_tags(t.group(1)) if t else ""
        title = re.sub(r"^\d+\s*[-:]\s*", "", title).strip()
        if not title:
            continue

        def field(name, nxt):
            m = re.search(r"%s:\s*(.*?)\s*(?:%s:|$)" % (name, nxt), text)
            return m.group(1).strip() if m else ""

        salary = field("Salary", "Business Unit")
        unit = field("Business Unit", "Closing Date")
        closing = field("Closing Date", "Working Pattern")
        ref = re.search(r"/JobDetail/[^/]*/(\d+)", url)
        cards.append({
            "source": "moj",
            "ref": "moj:" + (ref.group(1) if ref else url),
            "title": title,
            "url": url,
            "employer": "HMPPS / Ministry of Justice",
            "town": unit,
            "employer_location": "HMPPS / MoJ, " + unit if unit else "HMPPS / MoJ",
            "geo_extra": title,
            "salary": salary,
            "miles": None,
            "closing": closing,
            "bands": set(),
        })
    return cards


def fetch_moj_cards(mon):
    """One search per keyword on the MoJ board. Keywords are the house terms -
    the same job is a Group Worker at one prison and a Facilitator at the next,
    so one term is never a sweep."""
    out, seen, failed = [], set(), []
    for kw in mon.get("keywords", []):
        url = "%s/careers/SearchJobs/%s/" % (MOJ_BASE, urllib.parse.quote(kw))
        try:
            cards = parse_moj_cards(fetch(url))
        except Exception as e:
            print("   moj '%s' failed: %s" % (kw, e))
            failed.append(e)
            continue
        for c in cards:
            if c["ref"] not in seen:
                seen.add(c["ref"])
                out.append(c)
    if failed and len(failed) == len(mon.get("keywords", [])):
        raise failed[-1]    # the board refused every search - an outage
    return out


def geo(card, towns, exclude_towns):
    """Geography by place name, for boards that give a place, not a distance.

    Fails OPEN: a known in-radius town is "in", a known out-of-area one is
    "out", and anything unrecognised is "unknown" - the monitor's
    unknown_location setting decides whether that is kept (and flagged) or
    dropped. The MoJ board often names a service ("Psychology Services")
    and puts the prison in the title, so both are read. Matching is
    whole-word, so "warwick" does not match "warwickshire"."""
    town = norm((card.get("town") or "") + " " + (card.get("geo_extra") or ""))

    def hit(names):
        return any(t and re.search(r"\b%s\b" % re.escape(t), town)
                   for t in names)

    if towns and hit(towns):
        return "in"
    if exclude_towns and hit(exclude_towns):
        return "out"
    return "unknown"


# --------------------------------------------------------------------------
# Person specification: read the essential criteria, screen them against
# profile.json, and hand back something that fits on a phone. NHS Jobs only:
# the other boards each lay out the person spec differently.
# --------------------------------------------------------------------------

PROFILE_FILE = "profile.json"

CRITERIA_MAX = 9        # bullets kept in the copy block
CRITERIA_CHARS = 950    # hard cap on the block body, well inside Telegram's limit
CRITERION_CHARS = 180   # a single criterion longer than this is trimmed

_PROFILE = None


def profile():
    global _PROFILE
    if _PROFILE is None:
        _PROFILE = load(PROFILE_FILE, {"rules": []})
    return _PROFILE


# --------------------------------------------------------------------------
# Career stage: the trainee forensic psychologist route first, everything
# else is a fall-back. Settings live in profile.json under "stage".
# --------------------------------------------------------------------------

def stage():
    return profile().get("stage", {})


def is_priority(c):
    """A trainee forensic psychologist post - the main target.

    Read off the title only. These posts skip the band, salary and seniority
    filters (an NHS trainee post can be Band 6, and an HMPPS one can sit above
    a fall-back salary cap), but never the geography."""
    pattern = stage().get("priority_title", "")
    if not pattern or not re.search(pattern, c.get("title", ""), re.I):
        return False
    block = stage().get("priority_exclude", "")
    return not (block and re.search(block, c.get("title", ""), re.I))


PRISON_HINTS = (r"\bHMP\b|\bHMYOI\b|\bYOI\b|\bprison|\bHMPPS\b|probation|"
                r"ministry of justice|health in justice|practice plus group|"
                r"\bonley\b|rye hill|hewell|featherstone|brinsford|oakwood|"
                r"swinfen hall|five wells")
HOSPITAL_HINTS = (r"hospital|\bsecure\b|\bward\b|\bNHS\b|foundation trust|"
                  r"health ?care|mental health|cygnet|st andrew|priory|elysium|"
                  r"reaside|ardenleigh|psychiatric|inpatient|in-patient")


def setting_of(c, source):
    """'hospital', 'prison' or '' - used to tag and order the alerts.

    The justice board and the prison-healthcare feed are prisons by source.
    Otherwise it is read from the title, employer and place, prison first,
    because 'NHS' turns up in prison healthcare adverts too."""
    text = " ".join(c.get(k) or "" for k in
                    ("title", "employer", "employer_location", "town"))
    if source == "moj" or re.search(PRISON_HINTS, text, re.I):
        return "prison"
    if source == "nhs" or re.search(HOSPITAL_HINTS, text, re.I):
        return "hospital"
    return ""


def below_floor(c):
    """(lo, hi) when a fall-back role tops out under the pay floor, else None.

    Tests the top of the range, so a band that starts under the floor and
    finishes above it is not tagged. Where an advert gives a band but no
    salary, the band's own range stands in."""
    floor = stage().get("pay_floor")
    if not floor:
        return None
    pay = annual_salary_range(c.get("salary", ""))
    if not pay and c.get("bands"):
        pay = salary_window(set(band_number(b) for b in c["bands"]))
    if pay and pay[1] < floor:
        return pay
    return None


def parse_criteria(page):
    """Essential criteria from an NHS Jobs advert page, in advert order.

    NHS Jobs numbers every criterion (essential_skill_N_criteria_M) under an
    h3 category heading, so the split between essential and desirable is read
    from the markup rather than inferred from where a heading sits."""
    cats = {}
    for num, label in re.findall(
            r'<h3 id="skill_category_(\d+)"[^>]*>(.*?)</h3>', page, re.S):
        cats[num] = strip_tags(label)

    out, seen = [], set()
    for skill, _n, body in re.findall(
            r'<li id="essential_skill_(\d+)_criteria_(\d+)"[^>]*>(.*?)</li>',
            page, re.S):
        text = strip_tags(body)
        # Trusts paste person specs out of Word, which leaves the bullet
        # character behind as a stray "o" welded to the first word.
        text = re.sub(r"^[o•·*\-]\s*(?=[A-Z])", "", text)
        text = text.strip(" .;-")
        if not text:
            continue
        key = norm(text)
        if key in seen:
            continue
        seen.add(key)
        cat = cats.get(skill, "")
        # Some trusts name their categories "Essential" / "Desirable" rather
        # than "Qualifications" / "Experience", which turns the prefix into
        # noise - or, worse, prints "Desirable:" above a criterion the
        # markup has flagged as essential.
        if norm(cat) in ("essential", "desirable", "criteria",
                         "essential criteria", "desirable criteria", ""):
            cat = ""
        out.append((cat, text))
    return out


# block = cannot meet it. nearmiss = could nearly get it - still worth a look,
# flagged with the one thing in the way. check = read the wording.
SEVERITY = {"block": 3, "nearmiss": 2, "check": 1}


def screen(criteria):
    """Rule-check the criteria against profile.json.

    Returns (verdict, reasons, hits): verdict is 'blocked', 'check' or
    'clear', and hits maps a criterion's position to the worst level fired on
    it. This is a keyword screen, not a judgement - it exists to kill the
    obvious non-starters before they cost a tap, not to replace reading the
    advert."""
    if not criteria:
        return "", [], {}
    def hit(pattern, low):
        p = norm(pattern)
        if not p:
            return False
        # A short pattern like "bps" or "gbc" has to be a word of its own,
        # or it starts matching the middle of unrelated ones.
        if " " not in p and len(p) <= 4:
            return (" " + p + " ") in low
        return p in low

    rules = profile().get("rules", [])
    fired, hits = [], {}
    for i, (_cat, text) in enumerate(criteria):
        low = " " + norm(text) + " "
        for rule in rules:
            if not any(hit(p, low) for p in rule.get("any", [])):
                continue
            if any(hit(p, low) for p in rule.get("unless", [])):
                continue
            level = rule.get("level", "check")
            reason = rule.get("reason", "")
            if (level, reason) not in fired:
                fired.append((level, reason))
            if SEVERITY.get(level, 1) > SEVERITY.get(hits.get(i), 0):
                hits[i] = level
    # A blocker is the thing worth reading first, so it leads the line, then
    # a near-miss, then the things merely worth checking.
    reasons = [r for lvl, r in sorted(fired, key=lambda f: -SEVERITY.get(f[0], 1))]
    levels = set(hits.values())
    verdict = ("blocked" if "block" in levels else
               "nearmiss" if "nearmiss" in levels else
               "check" if hits else "clear")
    return verdict, reasons, hits


def condense(criteria, hits):
    """Cut the person spec down to what decides the application.

    Anything a rule fired on is kept first, then qualifications and
    experience, then the rest in advert order. What is dropped is counted, so
    the block never pretends to be the whole spec."""
    def weight(item):
        i, (cat, _text) = item
        if hits.get(i) == "block":
            return 0
        if hits.get(i) in ("nearmiss", "check"):
            return 1
        c = cat.lower()
        if "qualif" in c or "experience" in c or "training" in c:
            return 2
        return 3

    ranked = sorted(enumerate(criteria), key=lambda it: (weight(it), it[0]))
    keep = sorted(i for i, _ in ranked[:CRITERIA_MAX])

    lines, used = [], 0
    for i in keep:
        cat, text = criteria[i]
        if len(text) > CRITERION_CHARS:
            text = text[:CRITERION_CHARS].rsplit(" ", 1)[0] + "..."
        mark = {"block": "[X] ", "nearmiss": "[~] ",
                "check": "[?] "}.get(hits.get(i), "- ")
        line = mark + (cat + ": " if cat else "") + text
        if used + len(line) > CRITERIA_CHARS:
            break
        lines.append(line)
        used += len(line)
    return lines, len(criteria) - len(lines)


def criteria_block(c):
    """The tap-to-copy block: everything needed to assess the role in one paste."""
    if c.get("source") != "nhs":
        return None
    try:
        page = fetch(c["url"])
    except Exception as e:
        print("   criteria fetch failed for %s (%s)" % (c["url"], e))
        return None
    criteria = parse_criteria(page)
    if not criteria:
        return None

    # Some trusts fill the person spec with "click apply and read the
    # attached document". Screening that would report a clean advert when
    # nothing has actually been checked, which is the one failure mode worth
    # ruling out by hand.
    joined = norm(" ".join(t for _c, t in criteria))
    stub = (len(criteria) <= 2 and
            any(p in joined for p in ("apply for this job", "re directed",
                                      "redirected", "person specification",
                                      "attached document", "see attached",
                                      "job description and person")))

    verdict, reasons, hits = screen(criteria)
    lines, dropped = condense(criteria, hits)

    body = [c["title"]]
    where = c.get("employer_location") or c.get("employer") or c.get("town") or ""
    if where:
        body.append(where)
    if c.get("salary"):
        body.append(c["salary"])
    close = re.search(r'id="closing_date"[^>]*>(.*?)</p>', page, re.S)
    if close:
        body.append(strip_tags(close.group(1)))
    body.append(c["url"])
    body.append("")
    body.append("Essential criteria:")
    body.extend(lines)
    if dropped > 0:
        body.append("(+%s more on the advert)" % dropped)

    if stub:
        return ("Screen: spec not on NHS Jobs - it is in the attached document",
                "\n".join(body))

    head = {"blocked": "Screen: blocked", "nearmiss": "Screen: near-miss",
            "check": "Screen: check",
            "clear": "Screen: no flags"}.get(verdict, "")
    if reasons:
        head += " - " + "; ".join(reasons[:3])
    if hits:
        legend = [k for lvl, k in (("block", "[X] blocker"),
                                   ("nearmiss", "[~] near-miss"),
                                   ("check", "[?] worth checking"))
                  if lvl in hits.values()]
        body.append("")
        body.append("   ".join(legend))
    return head, "\n".join(body)


def format_alert(monitor_name, c):
    """The role, where it is, and - for NHS Jobs - what it actually asks for.

    The first two lines are the ping: enough to decide whether to open the
    advert. Under them, where the source allows it, sits the essential
    criteria as a code block, which Telegram copies on a tap, so the whole
    role can be pasted into a fit assessment without opening anything. The
    screen line above it is a keyword check against profile.json, not a
    verdict on the job."""
    link = '<a href="%s">%s</a>' % (html.escape(c["url"], quote=True),
                                    html.escape(c["title"], quote=False))
    where = c.get("employer_location") or c.get("town") or ""
    if c.get("setting"):
        where = (where + " - " if where else "") + c["setting"]
    bits = []
    if c.get("priority"):
        bits.append("\U0001F6A8 <b>TRAINEE FORENSIC PSYCHOLOGIST</b>")
    bits.append(link)
    if where:
        bits.append(html.escape(where, quote=False))
    if c.get("nearmiss"):
        bits.append(html.escape(c["nearmiss"], quote=False))
    if c.get("note"):
        # Keep it to the short form - the long explanation was written for a
        # log, not for a phone.
        bits.append("Location not recognised - check the distance"
                    if "not in the known list" in c["note"]
                    else html.escape(c["note"].split("\n")[0], quote=False))

    spec = criteria_block(c)
    if spec:
        head, body = spec
        if head:
            bits.append(html.escape(head, quote=False))
        bits.append("<pre>%s</pre>" % html.escape(body, quote=False))
    return "\n".join(bits)


def telegram(message):
    if not TOKEN or not CHAT_ID:
        print("!! Telegram secrets missing - printing instead:\n" + message)
        return
    payload = urllib.parse.urlencode({
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    url = "https://api.telegram.org/bot%s/sendMessage" % TOKEN
    for attempt in range(3):
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, data=payload), timeout=30
            ) as r:
                r.read()
            return
        except urllib.error.HTTPError as e:
            print("   telegram HTTP %s: %s" % (e.code, e.read()[:300]))
            return
        except Exception as e:
            print("   telegram retry %s: %s" % (attempt + 1, e))
            time.sleep(3)


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def alert_rank(c):
    """Send order: trainee posts, then hospital, other, prison - and any
    near-miss after all of those, in the same order."""
    if c.get("priority"):
        return 0
    rank = {"hospital": 1, "prison": 3}.get(c.get("setting"), 2)
    return rank + (3 if c.get("nearmiss") else 0)


def parse_closing(text):
    """Closing date as a timestamp (end of that day, UTC), or None.
    NHS Jobs writes '15 December 2026', the MoJ board '14-Dec-2026'."""
    text = re.sub(r"\s+\d{1,2}:\d{2}.*$", "", (text or "").strip())
    for fmt in ("%d %B %Y", "%d %b %Y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return time.mktime(time.strptime(text, fmt)) + 86399
        except ValueError:
            continue
    return None


def priority_reminders(priority, monitor_name, current):
    """Re-send a trainee post once a day until it closes.

    Closed means past its closing date where the advert gave one. Where it
    did not, it means gone from the listing of the monitor that found it -
    judged only on a pass where that monitor actually returned adverts, so a
    failed fetch never reads as a closed post. repeat_days is a hard stop."""
    every = stage().get("priority_repeat_hours", 24) * 3600
    limit = stage().get("priority_repeat_days", 28) * 86400
    now, out = time.time(), []
    for ref, p in list(priority.items()):
        if p.get("monitor") != monitor_name:
            continue
        closes = p.get("closes")
        closed = (now > closes) if closes else (ref not in current)
        if closed or now - p.get("first", now) > limit:
            priority.pop(ref)
            continue
        if now - p.get("last", 0) < every:
            continue
        p["last"] = now
        day = int((now - p.get("first", now)) // 86400) + 1
        link = '<a href="%s">%s</a>' % (html.escape(p["url"], quote=True),
                                        html.escape(p["title"], quote=False))
        bits = ["\U0001F6A8 <b>Still open - day %s</b>" % day, link]
        if p.get("where"):
            bits.append(html.escape(p["where"], quote=False))
        if p.get("closing"):
            bits.append("Closes " + html.escape(p["closing"], quote=False))
        out.append("\n".join(bits))
    return out


def filter_card(c, mon, seeded, fallbacks_live):
    """Why a new advert is dropped, or None to keep it.

    A trainee forensic psychologist post is the main target, so the title,
    seniority, discipline, band and salary filters - all written for the
    fall-back roles - do not apply to it. Geography always does."""
    source = mon.get("source", "nhs")
    title = c["title"]
    prio = c["priority"] = is_priority(c)

    if not prio:
        if mon.get("title_filter") and not re.search(mon["title_filter"], title, re.I):
            return "not a target title"
        if mon.get("exclude_title") and re.search(mon["exclude_title"], title, re.I):
            return "too senior or the wrong job"
        # Other professions, by name. "Assistant" also spells Assistant
        # Psychologist, so the grade cannot be filtered on - and a title that
        # says psychology is never dropped here (protect_title).
        protect = mon.get("protect_title", "psycholog")
        if mon.get("exclude_discipline") \
                and re.search(mon["exclude_discipline"], title, re.I) \
                and not (protect and re.search(protect, title, re.I)):
            return "another clinical discipline"
        # Fall-backs switched off: still marked seen, so switching them back
        # on does not flood the chat with old adverts.
        if not fallbacks_live:
            return "fall-backs switched off"

    # A sitemap gives no location, and can lag behind a closure, so a new
    # advert is opened once for both. Not on the seeding pass.
    if source == "feed" and seeded and not c["town"] \
            and (mon.get("location_pattern") or mon.get("closed_pattern")):
        c["town"], closed = feed_probe(c["url"], mon.get("location_pattern", ""),
                                       mon.get("closed_pattern", ""))
        if closed:
            return "already closed"

    if source in ("feed", "moj"):
        where = geo(c, [norm(t) for t in mon.get("towns", [])],
                    [norm(t) for t in mon.get("exclude_towns", [])])
        if where == "out":
            return "out of area"
        if where == "unknown":
            if mon.get("unknown_location", "keep") == "drop":
                return "out of area"
            c["note"] = ("Location not recognised (%s) - check the distance"
                         % (c.get("town") or "not stated"))
    elif mon.get("max_miles") is not None and c["miles"] is not None \
            and c["miles"] > mon["max_miles"]:
        return "out of area"

    if prio:
        return None

    pay = annual_salary_range(c["salary"])
    if mon.get("max_salary") and pay and pay[0] > mon["max_salary"]:
        return "pay above the grade"
    want = set(str(b) for b in mon.get("bands", []))
    if want:
        got = set(band_number(b) for b in c["bands"])
        if got and not (got & want):
            return "outside the bands"
        if not got:
            # No band given: judge an annual salary against the wanted bands'
            # pay window, with 10% slack for off-scale pay.
            win = salary_window(want)
            if pay and win and (pay[1] < win[0] * 0.9 or pay[0] > win[1] * 1.1):
                return "outside the bands"
            if not pay and not mon.get("allow_unknown_band", True):
                return "outside the bands"
    return None


def sweep(monitors, state, first_pass=True):
    """One pass over every monitor. Returns the alerts to send."""
    _CACHE.clear()
    _FETCH_ERRORS.clear()
    _STATS.update(fetched=0, cached=0, retried=0)
    # Already alerted, from any monitor: by advert reference, and by
    # employer + title so one job listed on two sources alerts once.
    alerted = set(state.get("_alerted", []))
    alerted_keys = set(state.get("_alerted_keys", []))
    # Alerts are (rank, message) and sent in rank order: trainee posts first,
    # then hospital, other and prison roles, then near-misses, then problems.
    alerts = []
    scanned = {}
    fallbacks_live = stage().get("fallbacks_live", True)
    priority = state.setdefault("_priority", {})
    zero = state.setdefault("_zero", {})

    # Forget monitors that no longer exist, so state does not carry them.
    names = {m["name"] for m in monitors}
    for key in [k for k in state if not k.startswith("_") and k not in names]:
        del state[key]
    for key in [k for k in zero if k not in names]:
        del zero[key]

    for mon in monitors:
        name = mon["name"]
        source = mon.get("source", "nhs")
        if not first_pass and not mon.get("every_pass", True):
            continue
        print("== %s [%s]" % (name, source))

        try:
            if source == "moj":
                cards = fetch_moj_cards(mon)
            elif source == "feed":
                cards = fetch_feed_cards(mon)
            else:
                cards = fetch_cards(mon["url"], mon.get("pages", 3))
        except Exception as e:
            print("   FETCH FAILED: %s" % e)
            note_fetch_error(name, str(e))
            scanned[name] = 0
            continue

        scanned[name] = len(cards)
        if not cards:
            print("   WARNING: no result cards parsed. Page layout may have "
                  "changed, or the search returned nothing.")
            # Said at once rather than left to the weekly heartbeat, then
            # quiet for a day so a genuinely empty search is not a nag.
            if time.time() - zero.get(name, 0) > ZERO_ALERT_SECONDS:
                zero[name] = time.time()
                alerts.append((9, "<b>jobwatch problem</b>\n%s scanned nothing - "
                               "either the search has no hits or the page layout "
                               "changed." % html.escape(name)))
            continue
        zero.pop(name, None)

        prev = state.get(name, {})
        seen = set(prev.get("seen", []))
        seeded = prev.get("seeded", False)

        kept, dropped = [], {}
        for c in cards:
            if c["ref"] in seen:
                continue
            why = filter_card(c, mon, seeded, fallbacks_live)
            if not why and (c["ref"] in alerted or job_key(c) in alerted_keys):
                why = "already alerted from another source"
            if why:
                dropped[why] = dropped.get(why, 0) + 1
                continue
            c["setting"] = setting_of(c, source)
            low = None if c["priority"] else below_floor(c)
            if low:
                c["nearmiss"] = ("Near-miss: pay tops out at £{:,}, under "
                                 "your £{:,} floor".format(
                                     low[1], stage().get("pay_floor")))
            kept.append(c)
        for why, n in sorted(dropped.items()):
            print("   %s new but %s" % (n, why))

        if not seeded:
            print("   seeding baseline with %s item(s) - no alerts sent" % len(cards))
            alerted.update(c["ref"] for c in cards)
            alerted_keys.update(job_key(c) for c in cards)
        elif kept:
            print("   %s NEW" % len(kept))
            # Trainee posts first, so the per-monitor cap can never cut one.
            kept.sort(key=lambda c: not c["priority"])
            for c in kept[:MAX_ALERTS_PER_MONITOR]:
                print("      %s (%s)" % (c["title"], c.get("town") or c["miles"]))
                alerts.append((alert_rank(c), format_alert(name, c)))
                alerted.add(c["ref"])
                alerted_keys.add(job_key(c))
                if c["priority"]:
                    now = time.time()
                    priority[c["ref"]] = {
                        "title": c["title"], "url": c["url"],
                        "where": c.get("employer_location") or c.get("town") or "",
                        "closing": c.get("closing", ""),
                        "closes": parse_closing(c.get("closing")),
                        "monitor": name, "first": now, "last": now}
            if len(kept) > MAX_ALERTS_PER_MONITOR:
                alerts.append((8, "<b>%s</b>\n...and %s more. Open the search page."
                               % (html.escape(name), len(kept) - MAX_ALERTS_PER_MONITOR)))
        else:
            print("   no change")

        current = {c["ref"] for c in cards}
        alerts.extend((0, m) for m in priority_reminders(priority, name, current))
        merged = [c["ref"] for c in cards] + \
                 [r for r in prev.get("seen", []) if r not in current]
        state[name] = {"seen": merged[:600], "seeded": True}

    if os.environ.get("JOBWATCH_HEARTBEAT"):
        lines = ["<b>Stayin' alive</b>", "jobwatch is running."]
        if not fallbacks_live:
            lines.append("Trainee forensic psychologist posts only - "
                         "fall-back roles are switched off.")
        if priority:
            lines.append("Trainee posts still open: %s" % len(priority))
        for mon in monitors:
            lines.append("%s: %s adverts scanned"
                         % (mon["name"], scanned.get(mon["name"], 0)))
        broken = [n for n in scanned if scanned[n] == 0]
        if broken:
            lines.append("")
            for n in broken:
                errs = _FETCH_ERRORS.get(n)
                if errs:
                    lines.append("PROBLEM: %s - the source refused the request "
                                 "(%s)." % (n, errs[0]))
                else:
                    lines.append("PROBLEM: %s returned nothing. Either the "
                                 "search has no hits or the page layout "
                                 "changed." % n)
        alerts.append((9, "\n".join(lines)))

    print("\n%s page(s) fetched, %s served from this pass's cache, %s retried"
          % (_STATS["fetched"], _STATS["cached"], _STATS["retried"]))

    state["_alerted"] = sorted(alerted)[:4000]
    state["_alerted_keys"] = sorted(alerted_keys)[:4000]
    alerts.sort(key=lambda a: a[0])    # stable, so source order holds within a rank
    return [m for _r, m in alerts]


REQUIRED_KEYS = {"nhs": ["url"], "feed": ["url"], "moj": ["keywords"]}
REGEX_KEYS = ("title_filter", "exclude_title", "exclude_discipline",
              "protect_title", "url_filter", "location_pattern",
              "closed_pattern")


def check_monitors(monitors):
    """Validate monitors.json without touching the network.

    Every filter in this file is a regex compiled at match time, so a stray
    bracket does not fail loudly - it raises inside one monitor's loop and
    that monitor quietly stops matching. This catches that before a run does,
    and is cheap enough to put in front of every deploy."""
    problems, names = [], set()
    for i, mon in enumerate(monitors):
        where = mon.get("name") or "monitor %d" % i
        if not mon.get("name"):
            problems.append("%s: no name (name is the state key)" % where)
        elif mon["name"] in names:
            problems.append("%s: duplicate name - the two share state" % where)
        names.add(mon.get("name"))

        source = mon.get("source", "nhs")
        if source not in REQUIRED_KEYS:
            problems.append("%s: unknown source %r" % (where, source))
        else:
            for key in REQUIRED_KEYS[source]:
                if not mon.get(key):
                    problems.append("%s: source %s needs %r"
                                    % (where, source, key))

        for key in REGEX_KEYS:
            pattern = mon.get(key)
            if not pattern:
                continue
            try:
                re.compile(pattern)
            except re.error as e:
                problems.append("%s: %s is not a valid regex (%s)"
                                % (where, key, e))


    for key in ("priority_title", "priority_exclude"):
        pattern = stage().get(key)
        if pattern:
            try:
                re.compile(pattern)
            except re.error as e:
                problems.append("profile.json stage: %s is not a valid regex (%s)"
                                % (key, e))

    for p in problems:
        print("PROBLEM  " + p)
    print("%d monitor(s) checked, %d problem(s)." % (len(monitors), len(problems)))
    return 1 if problems else 0


def demo_alert():
    """Send a made-up trainee alert through the real formatter and Telegram,
    so the loud path can be seen working end to end without waiting a year
    for the campaign. Clearly marked as a test."""
    card = {"source": "moj", "priority": True, "setting": "prison",
            "title": "Trainee Forensic Psychologist - National Campaign",
            "url": MOJ_BASE + "/careers/JobSearch",
            "employer_location": "HMPPS / MoJ, Psychology Services",
            "note": "Location not recognised (Psychology Services) - check the distance"}
    telegram("<b>TEST - not a real advert.</b> This is what a trainee post "
             "looks like when it lands:\n\n" + format_alert("demo", card))
    print("Demo alert sent.")


def main():
    """One pass by default.

    Set JOBWATCH_LOOP_SECONDS to keep sweeping inside a single run, checking
    every JOBWATCH_INTERVAL_SECONDS. GitHub throttles the 15-minute cron to a
    firing every five hours or so, so the way to check often is to stay alive
    between firings rather than ask for more of them. State is written after
    every pass, so a run that is cut short still keeps what it has seen."""
    monitors = load(CONFIG_FILE, [])
    if not monitors:
        sys.exit("No monitors defined in %s" % CONFIG_FILE)

    if "--check" in sys.argv:
        sys.exit(check_monitors(monitors))
    if "--demo" in sys.argv:
        demo_alert()
        return

    try:
        budget = int(os.environ.get("JOBWATCH_LOOP_SECONDS", "0"))
    except ValueError:
        budget = 0
    try:
        interval = max(60, int(os.environ.get("JOBWATCH_INTERVAL_SECONDS", "300")))
    except ValueError:
        interval = 300

    started = time.time()
    total = 0
    passes = 0
    while True:
        passes += 1
        if budget:
            print("\n----- pass %s (%.0fs into a %ss run)"
                  % (passes, time.time() - started, budget))
        state = load(STATE_FILE, {})
        # Weekly heartbeat, timed from state rather than a cron line, because
        # GitHub drops a queued scheduled run when the next one fires.
        if passes == 1 and time.time() - state.get("_heartbeat", 0) > HEARTBEAT_SECONDS:
            os.environ["JOBWATCH_HEARTBEAT"] = "1"
        if os.environ.get("JOBWATCH_HEARTBEAT"):
            state["_heartbeat"] = time.time()
        alerts = sweep(monitors, state, first_pass=(passes == 1))
        for msg in alerts:
            telegram(msg)
        total += len(alerts)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1, sort_keys=True)
        os.environ.pop("JOBWATCH_HEARTBEAT", None)   # heartbeat is once per run
        elapsed = time.time() - started
        if not budget or elapsed + interval >= budget:
            break
        time.sleep(interval)

    print("\nDone. %s pass(es), %s alert(s) sent." % (passes, total))


if __name__ == "__main__":
    main()

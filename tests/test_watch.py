"""Offline tests: no network, no Telegram. Run from the repo root with
    python -m unittest discover -s tests
They pin the behaviour that matters a year from now: trainee posts get
through and come first, fall-backs obey the stage switch, geography holds."""

import copy
import io
import os
import re
import sys
import time
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

import merge_state  # noqa: E402
import watch        # noqa: E402

MONITORS = watch.load(watch.CONFIG_FILE, [])
NHS = next(m for m in MONITORS if m["name"] == "Forensic 40mi")
MOJ = next(m for m in MONITORS if m["source"] == "moj")


def nhs(ref, title, salary="", miles=10, closing=""):
    emp = "Birmingham and Solihull Mental Health NHS Foundation Trust"
    return dict(ref=ref, title=title, salary=salary, miles=miles, town="",
                closing=closing, employer=emp, employer_location=emp,
                url="https://x/" + ref, source="nhs",
                bands=watch.detect_bands(title, salary))


def moj(ref, title, unit="Psychology Services", salary="£30,001 to £40,000",
        closing="14-Dec-2026"):
    return dict(ref=ref, title=title, salary=salary, miles=None, town=unit,
                geo_extra=title, closing=closing, bands=set(),
                employer="HMPPS / Ministry of Justice",
                employer_location="HMPPS, " + unit,
                url="https://x/" + ref, source="moj")


class Base(unittest.TestCase):
    def setUp(self):
        watch._PROFILE = None
        self._saved = (watch.fetch_cards, watch.fetch_moj_cards, watch.read_advert)
        self.batch = {"nhs": [], "moj": []}
        watch.fetch_cards = lambda url, pages: self.batch["nhs"]
        watch.fetch_moj_cards = lambda mon: self.batch["moj"]
        watch.read_advert = lambda c: c.update(flags=[], stage2=False)

    def tearDown(self):
        watch.fetch_cards, watch.fetch_moj_cards, watch.read_advert = self._saved
        watch._PROFILE = None

    def live(self, on):
        watch.profile()["stage"]["fallbacks_live"] = on

    def sweep(self, state):
        with redirect_stdout(io.StringIO()):
            return watch.sweep([NHS, MOJ], state)


class Priority(Base):
    def test_titles(self):
        yes = ["Trainee Forensic Psychologist", "Forensic Psychologist in Training",
               "Trainee Forensic Psychologist - National Campaign",
               "Psychologist in Training - Secure Services"]
        no = ["Trainee Clinical Psychologist", "Clinical Psychologist in Training",
              "Trainee Psychological Wellbeing Practitioner", "Assistant Psychologist"]
        for t in yes:
            self.assertTrue(watch.is_priority({"title": t}), t)
        for t in no:
            self.assertFalse(watch.is_priority({"title": t}), t)

    def test_trainee_skips_band_filter_but_not_distance(self):
        self.live(False)
        band6 = nhs("a", "Trainee Forensic Psychologist", "£39,959 - £48,117")
        far = nhs("b", "Trainee Forensic Psychologist", miles=80)
        self.assertIsNone(watch.filter_card(band6, NHS, True, False))
        self.assertEqual(watch.filter_card(far, NHS, True, False), "out of area")

    def test_national_campaign_is_kept_and_flagged(self):
        c = moj("m", "Trainee Forensic Psychologist - National Campaign",
                salary="£36,151 - £37,887", closing="06-Nov-2025")
        self.assertIsNone(watch.filter_card(c, MOJ, True, False))


class Fallbacks(Base):
    def test_switch_off_drops_fallbacks(self):
        c = nhs("a", "Assistant Psychologist - Forensic", "£28,392 - £31,157")
        self.assertEqual(watch.filter_card(c, NHS, True, False), "fall-backs switched off")
        self.assertIsNone(watch.filter_card(dict(c), NHS, True, True))

    def test_filters(self):
        cases = {
            "Band 4 Service Administrator - Psychology Services": "too senior or the wrong job",
            "Ward Manager - Forensic": "too senior or the wrong job",
            "Trainee Clinical Psychologist": "too senior or the wrong job",
        }
        for title, why in cases.items():
            self.assertEqual(watch.filter_card(nhs("x", title, "£32,000"), NHS, True, True), why, title)
        self.assertIsNone(watch.filter_card(moj("t", "Treatment Manager - HMP Onley", "Onley"), MOJ, True, True))
        self.assertEqual(watch.filter_card(moj("h", "Programme Facilitator - Hertfordshire",
                                               "PDU Hertfordshire"), MOJ, True, True), "out of area")

    def test_pay_floor(self):
        self.assertEqual(watch.below_floor({"salary": "£24,000 - £26,500", "bands": set()}), (24000, 26500))
        self.assertIsNone(watch.below_floor({"salary": "£26,000 - £29,000", "bands": set()}))


class Sweep(Base):
    def test_order_reminders_and_pruning(self):
        self.live(True)
        state = {NHS["name"]: {"seen": [], "seeded": True},
                 MOJ["name"]: {"seen": [], "seeded": True},
                 "Removed monitor": {"seen": ["z"], "seeded": True},
                 "_zero": {"Removed monitor": 1}}
        self.batch["nhs"] = [nhs("b", "Assistant Psychologist - Forensic", "£28,392 - £31,157"),
                             nhs("a", "Trainee Forensic Psychologist", "£39,959 - £48,117",
                                 closing="15 December 2099")]
        self.batch["moj"] = [moj("m1", "Psychological Assistant - HMP Hewell", "Hewell")]
        out = self.sweep(state)
        self.assertEqual(len(out), 3)
        self.assertIn("TRAINEE FORENSIC PSYCHOLOGIST", out[0])
        self.assertIn("hospital", out[1])
        self.assertIn("prison", out[2])
        self.assertNotIn("Removed monitor", state)
        self.assertNotIn("Removed monitor", state["_zero"])

        # Nothing new, under a day: silence. Over a day: one reminder.
        self.assertEqual(self.sweep(state), [])
        state["_priority"]["a"]["last"] -= 25 * 3600
        out = self.sweep(state)
        self.assertEqual(len(out), 1)
        self.assertIn("Still open", out[0])

        # Past its closing date: reminders stop.
        state["_priority"]["a"]["closes"] = time.time() - 1
        self.sweep(state)
        self.assertNotIn("a", state["_priority"])

    def test_alert_is_compact(self):
        c = moj("m", "Trainee Forensic Psychologist - National Campaign",
                salary="£36,151 - £37,887", closing="06-Nov-2025")
        c.update(priority=True, setting="prison")
        lines = watch.format_alert("x", c).split("\n")
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[2], "HMPPS, Psychology Services · prison · £36.2k-£37.9k · closes 6 Nov")
        c = nhs("n", "Assistant Psychologist", "£28,392 - £31,157")
        c["employer_location"] = "Coventry and Warwickshire Partnership NHS Trust CV6 6NY"
        self.assertNotIn("CV6", watch.format_alert("x", c))

    def test_seeding_pass_is_silent(self):
        self.batch["nhs"] = [nhs("a", "Trainee Forensic Psychologist")]
        self.batch["moj"] = [moj("m", "Trainee Forensic Psychologist - National Campaign")]
        self.assertEqual(self.sweep({}), [])

    def test_one_blank_check_is_ignored_two_alert(self):
        good = [nhs("a", "Ward Clerk")]
        state = {}

        def check(cards):
            self.batch["nhs"] = cards
            with redirect_stdout(io.StringIO()):
                return watch.sweep([NHS], state)

        check(good)
        self.assertEqual(check([]), [])                 # a blip
        check(good)                                     # clears the count
        self.assertEqual(check([]), [])
        self.assertIn("found nothing", check([])[0])    # two in a row
        self.assertEqual(check([]), [])                 # then quiet for a day


class Coverage(Base):
    def mon(self, name):
        return next(m for m in MONITORS if m["name"].startswith(name))

    def test_prisons_in_radius_are_kept(self):
        for title, unit in (("Psychological Assistant - HMP Grendon", "Grendon"),
                            ("Programme Facilitator - HMP Five Wells", "Five Wells"),
                            ("Assistant Psychologist - HMP Long Lartin", "Long Lartin"),
                            ("Psychological Assistant - HMP Bullingdon", "Thames Valley")):
            c = moj("x", title, unit, salary="£26,000 - £29,000")
            self.assertIsNone(watch.filter_card(c, MOJ, True, True), title)

    def test_g4s_reads_the_town_from_the_url(self):
        g4s = self.mon("G4S")
        self.assertTrue(re.search(g4s["url_filter"], "https://careers.g4s.com/en/job/rugby/x/3219/1"))
        url = "https://careers.g4s.com/en/job/rugby/assistant-psychologist/3219/46566429760"
        page = '<?xml version="1.0"?><urlset><url><loc>%s</loc></url></urlset>' % url
        saved = watch.fetch
        watch.fetch = lambda u: page
        try:
            c = watch.fetch_feed_cards(g4s)[0]
        finally:
            watch.fetch = saved
        self.assertEqual(c["title"], "Assistant Psychologist")
        self.assertIsNone(watch.filter_card(c, g4s, True, True))

    def test_priory_title_comes_from_the_advert(self):
        priory = self.mon("Priory")
        page = ('<title>Assistant Psychologist - Secure Services - Priory Hospital Barnt Green | Priory Careers</title>'
                '"addressLocality":"Birmingham"')
        saved = watch.fetch
        watch.fetch = lambda u: page
        try:
            c = {"source": "feed", "ref": "p", "url": "https://jobs.priorygroup.com/postings/abc",
                 "title": "Abc", "town": "", "salary": "", "bands": set(), "geo_extra": ""}
            self.assertIsNone(watch.filter_card(c, priory, True, True))
        finally:
            watch.fetch = saved
        self.assertTrue(c["title"].startswith("Assistant Psychologist"))
        self.assertEqual(c["town"], "Birmingham")


class Relevance(Base):
    """Only posts that count towards forensic Stage 2, or lead to one."""

    def test_non_forensic_posts_dropped(self):
        general = next(m for m in MONITORS if m["name"] == "Psychologist 40mi")
        for title, why in (
                ("Band 5 Psychological Wellbeing Practitioner", "too senior or the wrong job"),
                ("NHS Talking Therapies High Intensity Therapist", "not a target title"),
                ("Assistant Psychologist - Stroke Service", "too senior or the wrong job"),
                ("Assistant Psychologist - Community Mental Health", "not a forensic service")):
            self.assertEqual(watch.filter_card(nhs("x", title, "£28,392 - £31,157"), general, True, True), why, title)
        self.assertIsNone(watch.filter_card(
            nhs("y", "Assistant Psychologist - Forensic Services", "£28,392 - £31,157"), general, True, True))
        self.assertIsNone(watch.filter_card(
            nhs("z", "Assistant Psychologist - Reaside Clinic", "£28,392 - £31,157"), general, True, True))

    def test_internal_and_bank_posts_never_get_through(self):
        for title in ("*E.O.I MPFT ONLY* Assistant Psychologist", "Bank Assistant Psychologist",
                      "Trainee Forensic Psychologist (Internal Applicants Only)"):
            self.assertEqual(watch.filter_card(nhs("x", title, "£28,392 - £31,157"), NHS, True, True),
                             "internal, bank or unpaid", title)

    def test_stage2_signal(self):
        saved = watch.fetch
        watch.fetch = lambda u: "<p>You will be supported to enrol on the BPS Stage 2 qualification.</p>"
        try:
            c = moj("m", "Psychological Assistant - HMP Hewell", "Hewell")
            self._saved[2](c)    # the real read_advert, not the test stub
        finally:
            watch.fetch = saved
        self.assertTrue(c["stage2"])


class Helpers(unittest.TestCase):
    def test_closing_dates(self):
        for text in ("15 December 2026", "14-Dec-2026", "14/12/2026", "14-Dec-2026 23:55"):
            self.assertIsNotNone(watch.parse_closing(text), text)
        self.assertIsNone(watch.parse_closing("Ongoing"))

    def test_screen(self):
        watch._PROFILE = None
        verdict, _, _ = watch.screen([("Experience", "Experience of working in a forensic setting")])
        self.assertEqual(verdict, "nearmiss")
        verdict, _, _ = watch.screen([("Qualifications", "Eligible for HCPC registration on completion")])
        self.assertNotEqual(verdict, "blocked")
        verdict, _, _ = watch.screen([("Qualifications", "Psychology degree, 2:1 or above")])
        self.assertEqual(verdict, "blocked")

    def test_merge_prunes_removed_monitors(self):
        ours = {"A": {"seen": ["1"], "seeded": True}, "_priority": {"x": {"last": 5}}}
        theirs = {"A": {"seen": ["2"], "seeded": False}, "Gone": {"seen": [], "seeded": True},
                  "_priority": {"x": {"last": 9}}}
        out = merge_state.merge(copy.deepcopy(ours), theirs, {"A"})
        self.assertEqual(sorted(out), ["A", "_priority"])
        self.assertEqual(out["A"]["seen"], ["1", "2"])
        self.assertEqual(out["_priority"]["x"]["last"], 9)

    def test_merge_keeps_our_blank_count(self):
        out = merge_state.merge({"_blank": {}}, {"_blank": {"A": 1}}, {"A"})
        self.assertEqual(out["_blank"], {})

    def test_config_is_valid(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(watch.check_monitors(MONITORS), 0)


if __name__ == "__main__":
    unittest.main()

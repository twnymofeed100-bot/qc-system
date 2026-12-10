#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tests for report_parser.py.

IMPORTANT: every message text below is either (a) copied from Tony's own spec
section 6.1, or (b) a clearly marked SYNTHETIC fixture written to exercise one
rule. None of these is a message collected from a real WhatsApp group, and
passing these tests does NOT prove the parser works on real reports.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import report_parser as rp

CFG = json.loads((Path(__file__).parent / "config.synthetic.json").read_text(encoding="utf-8"))

SPEC_EXAMPLE = """التقرير اليومي

صفحة أحمد تجريبي:

2 فيديو قصير

1 فيديو طويل

صفحة باء تجريبي:

3 قصير

2 طويل

يوتيوب أحمد تجريبي:

2 شورت

1 طويل"""


def msg(text, sender, mid="m1", ts="2026-12-10T20:00:00+02:00"):
    return {"message_id": mid, "group_id": "g-test", "text": text, "ts": ts, "sender": sender}


class TestSpecExample(unittest.TestCase):
    def test_spec_example_structure(self):
        sender = {"display_name": "~ مستخدم تجريبي 🦈", "username": "@user1", "phone": None, "registered_name": None}
        out = rp.parse_message(msg(SPEC_EXAMPLE, sender), CFG)
        self.assertTrue(out["is_report"])
        self.assertEqual(out["matched_phrase"], "التقرير اليومي")
        self.assertEqual(out["employee"]["employee_id"], "emp-1")
        self.assertEqual(out["employee"]["matched_by"], "username")
        self.assertEqual(len(out["entries"]), 3)

        fb1, fb2, yt = out["entries"]
        self.assertEqual(fb1["platform"], "facebook")
        self.assertEqual(fb1["counts"], {"short": 2, "long": 1})
        self.assertEqual(fb1["resolution"]["target_id"], "fb-page-a")
        self.assertEqual(fb1["resolution"]["method"], "alias")

        self.assertEqual(fb2["counts"], {"short": 3, "long": 2})
        self.assertEqual(fb2["resolution"]["target_id"], "fb-page-b")

        self.assertEqual(yt["platform"], "youtube")
        self.assertEqual(yt["counts"], {"shorts": 2, "long": 1})
        # The YouTube channel is only reachable by alias/fuzzy: the written
        # short name is not a registered alias yet, so the parser asks for
        # review instead of guessing (spec 6.3).
        self.assertTrue(yt["resolution"]["needs_review"])
        self.assertTrue(out["needs_review"])


class TestPhraseMatching(unittest.TestCase):
    def test_hash_with_space_and_arabic_indic_digits(self):
        text = "  # تقرير  \nصفحة أحمد تجريبي\n٢ فيديو قصير"
        sender = {"display_name": "x", "username": "@user1", "phone": None, "registered_name": None}
        out = rp.parse_message(msg(text, sender), CFG)
        self.assertTrue(out["is_report"])
        self.assertEqual(out["entries"][0]["counts"], {"short": 2})

    def test_phrase_mid_message_is_flagged_not_clean(self):
        text = "صباح الخير #تقرير\nصفحة أحمد تجريبي\n1 قصير"
        sender = {"display_name": "x", "username": "@user1"}
        out = rp.parse_message(msg(text, sender), CFG)
        self.assertTrue(out["is_report"])
        self.assertFalse(out["phrase_at_start"])

    def test_daily_report_lowercase(self):
        text = "daily report\nfacebook ahmed eid\n1 short"
        sender = {"display_name": "x", "username": "@user1"}
        out = rp.parse_message(msg(text, sender), CFG)
        self.assertTrue(out["is_report"])

    def test_no_phrase_is_not_a_report(self):
        out = rp.parse_message(msg("الجروب هيتقفل بكرة", {"display_name": "x"}), CFG)
        self.assertFalse(out["is_report"])
        self.assertIn("reason", out)


class TestIdentity(unittest.TestCase):
    def test_phone_alone_is_enough(self):
        sender = {"display_name": "Unknown Person", "username": None,
                  "phone": "+20 100 000 0003", "registered_name": None}
        out = rp.parse_message(msg("#تقرير\nصفحة أحمد تجريبي\n1 قصير", sender), CFG)
        self.assertEqual(out["employee"]["employee_id"], "emp-3")
        self.assertEqual(out["employee"]["matched_by"], "phone")

    def test_conflicting_signals_need_manual_confirm(self):
        sender = {"display_name": "Tester Two", "username": None,
                  "phone": "+201000000003", "registered_name": None}
        out = rp.parse_message(msg("#تقرير\nصفحة أحمد تجريبي\n1 قصير", sender), CFG)
        self.assertTrue(out["employee"]["needs_manual_confirm"])
        self.assertIsNone(out["employee"]["employee_id"])
        self.assertEqual(len(out["employee"]["candidates"]), 2)
        self.assertTrue(out["needs_review"])

    def test_unknown_sender_is_not_guessed_from_message_text(self):
        text = "#تقرير\nأنا تونا\nصفحة أحمد تجريبي\n1 قصير"
        sender = {"display_name": "someone else", "username": None, "phone": None, "registered_name": None}
        out = rp.parse_message(msg(text, sender), CFG)
        self.assertIsNone(out["employee"]["employee_id"])
        self.assertTrue(out["employee"]["needs_manual_confirm"])


class TestTargets(unittest.TestCase):
    def test_unknown_page_needs_review(self):
        text = "#تقرير\nصفحة محمد رمضان:\n2 قصير"
        sender = {"username": "@user1"}
        out = rp.parse_message(msg(text, sender), CFG)
        e = out["entries"][0]
        self.assertTrue(e["resolution"]["needs_review"])
        self.assertEqual(e["resolution"]["method"], "unmatched")

    def test_platform_scoping_prevents_wrong_page(self):
        text = "#تقرير\nيوتيوب أحمد تجريبي:\n1 طويل"
        sender = {"username": "@user1"}
        out = rp.parse_message(msg(text, sender), CFG)
        e = out["entries"][0]
        # youtube pool only: must never resolve to the facebook page
        self.assertNotEqual(e["resolution"].get("target_id"), "fb-page-a")


class TestRevisions(unittest.TestCase):
    def test_resend_is_a_correction_not_a_second_report(self):
        sender = {"username": "@user1"}
        a = rp.parse_message(msg("#تقرير\nصفحة أحمد تجريبي\n1 قصير", sender, "m1", "2026-12-10T19:00:00+02:00"), CFG)
        b = rp.parse_message(msg("#تقرير\nصفحة أحمد تجريبي\n2 قصير", sender, "m2", "2026-12-10T20:30:00+02:00"), CFG)
        for p in (a, b):
            p["work_date"] = "2026-12-10"
        rp.dedupe_reports([a, b])
        self.assertFalse(a["is_correction"])
        self.assertFalse(a["is_current"])
        self.assertTrue(b["is_correction"])
        self.assertTrue(b["is_current"])
        self.assertEqual(b["revision"], 2)


class TestRealMessage(unittest.TestCase):
    """Regression on the first real message Tony posted in group تاج, 21:09
    2026-12-10, message id 3ADEE8D28E3A0040648F. Text copied from the DOM
    including the trailing spaces and the blank lines."""

    REAL = "# تقرير \n\nاحمد تجريبي \n\n1 فيديو قصير و ١ فيديو طويل"

    def _sender(self):
        return {"display_name": "مستخدم تجريبي", "username": "@user1", "phone": None, "registered_name": None}

    def test_real_message_parses(self):
        out = rp.parse_message(msg(self.REAL, self._sender(), "3ADEE8D28E3A0040648F"), CFG)
        self.assertTrue(out["is_report"])
        self.assertTrue(out["phrase_at_start"])
        self.assertEqual(out["employee"]["employee_id"], "emp-1")
        self.assertEqual(out["employee"]["matched_by"], "username")
        self.assertEqual(len(out["entries"]), 1)
        e = out["entries"][0]
        self.assertEqual(e["page_as_written"], "احمد تجريبي")
        # the line mixes Latin 1 with Arabic-Indic ١ and joins two counts with و
        self.assertEqual(e["counts"], {"short": 1, "long": 1})
        self.assertEqual(out["unparsed_lines"], [])

    def test_trigger_with_space_and_without_both_land(self):
        a = rp.parse_message(msg(self.REAL, self._sender()), CFG)
        b = rp.parse_message(msg(self.REAL.replace("# تقرير", "#تقرير"), self._sender()), CFG)
        self.assertTrue(a["is_report"] and b["is_report"])

    def test_missing_platform_is_recorded_not_invented(self):
        out = rp.parse_message(msg(self.REAL, self._sender()), CFG)
        self.assertIsNone(out["entries"][0]["platform"])


class TestLaterRealMessages(unittest.TestCase):
    """The next two real messages from group تاج, 21:18 2026-12-10."""

    SENDER = {"display_name": "مستخدم تجريبي", "username": "@user1", "phone": None, "registered_name": None}
    GREETING = "صباح الخير عاملين ايه  "
    WITH_PLATFORM = "# تقرير \nفيسبوك \n\nاحمد تجريبي \n\n1 فيديو قصير و ١ فيديو طويل"

    def test_greeting_is_not_a_report(self):
        out = rp.parse_message(msg(self.GREETING, self.SENDER, "3ACDEBA5C7743231C170",
                                   "2026-12-10T21:18:00+02:00"), CFG)
        self.assertFalse(out["is_report"])
        self.assertEqual(out["entries"], [])
        self.assertIn("reason", out)

    def test_platform_on_its_own_line(self):
        out = rp.parse_message(msg(self.WITH_PLATFORM, self.SENDER, "3A2496A11E8ABCBDAD80",
                                   "2026-12-10T21:18:00+02:00"), CFG)
        self.assertTrue(out["is_report"])
        self.assertEqual(len(out["entries"]), 1)          # the platform line is not a page
        e = out["entries"][0]
        self.assertEqual(e["page_as_written"], "احمد تجريبي")
        self.assertEqual(e["platform"], "facebook")       # taken from the text, not the alias
        self.assertEqual(e["counts"], {"short": 1, "long": 1})
        self.assertEqual(e["resolution"]["target_id"], "fb-page-a")
        self.assertFalse(e["resolution"]["needs_review"])
        self.assertEqual(out["unparsed_lines"], [])

    def test_same_page_and_counts_as_first_message(self):
        first = rp.parse_message(msg(TestRealMessage.REAL, self.SENDER, "3ADEE8D28E3A0040648F",
                                     "2026-12-10T21:09:00+02:00"), CFG)
        second = rp.parse_message(msg(self.WITH_PLATFORM, self.SENDER, "3A2496A11E8ABCBDAD80",
                                      "2026-12-10T21:18:00+02:00"), CFG)
        self.assertEqual(first["entries"][0]["resolution"]["target_id"],
                         second["entries"][0]["resolution"]["target_id"])
        self.assertEqual(first["entries"][0]["counts"], second["entries"][0]["counts"])


class TestWindow(unittest.TestCase):
    """10 Dec revision: collection at 11:00 Cairo, window D = 11:00 on D to
    11:00 on D+1, no shift-start placement and no carry-over."""

    def test_midnight_and_morning_belong_to_previous_day(self):
        self.assertEqual(rp.window_for("2026-12-11T00:30:00+02:00", CFG)["work_date"], "2026-12-10")
        self.assertEqual(rp.window_for("2026-12-11T10:59:00+02:00", CFG)["work_date"], "2026-12-10")

    def test_deadline_is_next_collection_hour(self):
        w = rp.window_for("2026-12-10T21:09:00+02:00", CFG)
        self.assertEqual(w["work_date"], "2026-12-10")
        self.assertEqual(w["deadline_at"][:16], "2026-12-11T11:00")

    def test_no_shift_start_placement_key(self):
        w = rp.window_for("2026-12-11T11:05:00+02:00", CFG)
        self.assertEqual(w["work_date"], "2026-12-11")
        self.assertNotIn("arrived_before_shift_start", w)

    def test_collection_hour_is_configurable(self):
        cfg = dict(CFG, collection_hour=18)
        self.assertEqual(rp.window_for("2026-12-11T10:00:00+02:00", cfg)["work_date"], "2026-12-10")
        self.assertEqual(rp.window_for("2026-12-11T17:59:00+02:00", cfg)["work_date"], "2026-12-10")
        self.assertEqual(rp.window_for("2026-12-11T19:00:00+02:00", cfg)["work_date"], "2026-12-11")

    def test_utc_timestamp_is_converted_to_cairo(self):
        self.assertEqual(rp.window_for("2026-12-10T23:30:00+00:00", CFG)["work_date"], "2026-12-10")

    def test_real_message_carries_its_window(self):
        out = rp.parse_message(msg(TestRealMessage.REAL, TestRealMessage()._sender(),
                                   "3ADEE8D28E3A0040648F", "2026-12-10T21:09:00+02:00"), CFG)
        self.assertEqual(out["work_date"], "2026-12-10")
        self.assertEqual(out["work_date_source"], "message_time")
        self.assertEqual(out["window"]["deadline_at"][:16], "2026-12-11T11:00")


class TestWrittenDate(unittest.TestCase):
    def setUp(self):
        self.ref = rp._cairo("2026-12-10T21:00:00+02:00")

    def test_numeric_date_is_read(self):
        self.assertEqual(rp.date_in_text("تقرير يوم 9/12", self.ref)["work_date"], "2026-12-09")

    def test_arabic_month_name_is_read(self):
        self.assertEqual(rp.date_in_text("تقرير 10 ديسمبر", self.ref)["work_date"], "2026-12-10")

    def test_far_date_needs_review(self):
        d = rp.date_in_text("تقرير 1/6", self.ref)
        self.assertTrue(d["needs_review"])

    def test_no_date_returns_none(self):
        self.assertIsNone(rp.date_in_text("#تقرير\nفيسبوك\nاحمد تجريبي\n1 فيديو قصير", self.ref))

    def test_written_date_wins_over_message_time(self):
        out = rp.parse_message(msg("#تقرير 9/12\nفيسبوك\nاحمد تجريبي\n1 فيديو قصير",
                                   {"username": "@user1"}, "m9", "2026-12-10T21:00:00+02:00"), CFG)
        self.assertEqual(out["work_date"], "2026-12-09")
        self.assertEqual(out["work_date_source"], "written_in_message")


class TestAdoption(unittest.TestCase):
    def _report(self, emp_id, ts, mid, edited=False, edited_at=None):
        out = rp.parse_message(msg("#تقرير\nفيسبوك\nاحمد تجريبي\n1 فيديو قصير",
                                   {"username": "@user1" if emp_id == "emp-1" else "@user2"},
                                   mid, ts), CFG)
        out["employee"]["employee_id"] = emp_id
        out["edited"] = edited
        out["edited_at"] = edited_at
        out["edit_time_unknown"] = bool(edited and not edited_at)
        return out

    def test_last_valid_before_deadline_is_adopted(self):
        r1 = self._report("emp-1", "2026-12-10T21:09:00+02:00", "m1")
        r2 = self._report("emp-1", "2026-12-10T23:00:00+02:00", "m2")
        day = rp.adopt_reports([r1, r2], CFG["employees"], "2026-12-10", CFG)
        row = [e for e in day["employees"] if e["employee_id"] == "emp-1"][0]
        self.assertEqual(row["status"], "sent_on_time")
        self.assertEqual(row["adopted_report_id"], "m2")
        self.assertEqual(row["correction_count"], 1)
        self.assertIn("emp-2", day["missing"])

    def _late_report(self, emp_id, ts, mid):
        out = rp.parse_message(msg("#تقرير 10/12\nفيسبوك\nاحمد تجريبي\n1 فيديو قصير",
                                   {"username": "@user2"}, mid, ts), CFG)
        out["employee"]["employee_id"] = emp_id
        return out

    def test_late_report_is_not_adopted_and_does_not_reopen_the_day(self):
        late = self._late_report("emp-2", "2026-12-11T13:00:00+02:00", "m2")
        self.assertEqual(late["work_date"], "2026-12-10")  # the day it names
        day = rp.adopt_reports([late], CFG["employees"], "2026-12-10", CFG)
        row = [e for e in day["employees"] if e["employee_id"] == "emp-2"][0]
        self.assertEqual(row["status"], "not_on_time")
        self.assertIsNone(row["adopted_report_id"])
        self.assertEqual(row["late_report_ids"], ["m2"])
        self.assertIn("emp-2", day["missing"])

    def test_late_report_never_lands_on_the_next_day(self):
        late = self._late_report("emp-2", "2026-12-11T13:00:00+02:00", "m2")
        day11 = rp.adopt_reports([late], CFG["employees"], "2026-12-11", CFG)
        row = [e for e in day11["employees"] if e["employee_id"] == "emp-2"][0]
        self.assertEqual(row["status"], "not_on_time")
        self.assertIsNone(row["adopted_report_id"])

    def test_untimed_message_after_deadline_opens_the_next_window(self):
        # no date written: the message belongs to the window its time falls in,
        # and the closed day is untouched.
        out = self._report("emp-2", "2026-12-11T13:00:00+02:00", "m3")
        self.assertEqual(out["work_date"], "2026-12-11")
        day10 = rp.adopt_reports([out], CFG["employees"], "2026-12-10", CFG)
        self.assertIn("emp-2", day10["missing"])

    def test_unverifiable_edit_time_needs_human_review(self):
        r1 = self._report("emp-1", "2026-12-10T21:09:00+02:00", "m1", edited=True, edited_at=None)
        day = rp.adopt_reports([r1], CFG["employees"], "2026-12-10", CFG)
        row = [e for e in day["employees"] if e["employee_id"] == "emp-1"][0]
        self.assertEqual(row["status"], "needs_review")
        self.assertTrue(day["needs_review"])

    def test_incomplete_sync_flags_the_day(self):
        day = rp.adopt_reports([], CFG["employees"], "2026-12-10", CFG, sync_complete=False)
        self.assertTrue(day["needs_review"])
        self.assertFalse(day["sync_complete"])

    def test_exempt_employee_is_not_missing(self):
        emp = [dict(CFG["employees"][1], exempt_dates=["2026-12-10"]),
               CFG["employees"][0], CFG["employees"][2]]
        day = rp.adopt_reports([], emp, "2026-12-10", CFG)
        self.assertIn("emp-2", day["exempt"])
        self.assertNotIn("emp-2", day["missing"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

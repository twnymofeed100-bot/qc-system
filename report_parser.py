#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QC system - employee daily report parser.

Scope: turn ONE raw WhatsApp group message (text + sender metadata) into the
structured record described in section 6.2 of Tony's spec, and resolve WHO sent
it from four independent signals.

Design rules taken from the spec:
  * The report phrase is configurable and multiple phrases are allowed (5.3).
  * Phrase match must tolerate extra spaces, letter case, and small spelling
    variation (5.3).
  * The name written INSIDE the message is never used alone to identify the
    employee (5.3). Identity comes from the sender, mapped to a configured
    employee.
  * Page/channel match order: unique id -> exact name -> alias -> fuzzy -> AI
    assist, with human review when ambiguous (6.3).
  * All copies of a repeated report are kept; the newest is the current one and
    a re-send is a correction, never a second report (5.5).
  * Numbers are extracted by code, not by a model (6.2).

Deterministic by design. There is no model call in this file: anything the
rules cannot parse is returned in `unparsed_lines` with a confidence score and
`needs_review`, so an AI assist or a human can handle it explicitly.
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Iterable

# --------------------------------------------------------------------------
# text normalisation
# --------------------------------------------------------------------------

_TASHKEEL = re.compile(r"[\u064B-\u0652\u0670\u0640]")
_ZW = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_AR_MAP = {"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"}


def norm(s: str) -> str:
    """Normalise Arabic/Latin text for comparison only (never for storage)."""
    if s is None:
        return ""
    s = unicodedata.normalize("NFKC", s)
    s = _ZW.sub("", s)
    s = _TASHKEEL.sub("", s)
    s = s.translate(_DIGITS)
    s = "".join(_AR_MAP.get(ch, ch) for ch in s)
    s = s.replace("ـ", "")
    s = re.sub(r"[ \t\u00a0]+", " ", s)
    return s.strip().casefold()


_DIGITS = {ord(c): str(i) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩")}
_DIGITS.update({ord(c): str(i) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹")})

_NUMBER_WORDS = {
    "واحد": 1, "واحده": 1, "واحدة": 1,
    "اتنين": 2, "اثنين": 2, "اثنان": 2, "فيديوين": 2,
    "تلاته": 3, "ثلاثه": 3, "ثلاثة": 3, "تلات": 3,
    "اربعه": 4, "أربعة": 4, "اربع": 4,
    "خمسه": 5, "خمسة": 5, "خمس": 5,
    "سته": 6, "ستة": 6, "سبعه": 7, "سبعة": 7,
    "تمانيه": 8, "ثمانية": 8, "تسعه": 9, "تسعة": 9, "عشره": 10, "عشرة": 10,
}

SHORTS_WORDS = ("شورت", "شورتس", "shorts", "ريلز", "ريل", "reels", "reel")
SHORT_WORDS = ("قصير", "قصيره", "short")
LONG_WORDS = ("طويل", "طويله", "long", "فيديو طويل")
VIDEO_WORDS = ("فيديو", "فيديوهات", "video", "videos")
YOUTUBE_WORDS = ("يوتيوب", "youtube", "قناه", "قناة", "channel")
FACEBOOK_WORDS = ("صفحه", "صفحة", "facebook", "فيس", "fb", "بيدج", "page")


def _has_any(text_norm: str, words: Iterable[str]) -> bool:
    return any(norm(w) in text_norm for w in words)


def extract_count(line_norm: str) -> int | None:
    m = re.search(r"\d+", line_norm)
    if m:
        return int(m.group())
    for word, val in _NUMBER_WORDS.items():
        if norm(word) in line_norm:
            return val
    return None


# --------------------------------------------------------------------------
# phrase matching (5.3)
# --------------------------------------------------------------------------

def phrase_matches(text: str, phrases: list[str]) -> tuple[bool, str | None, bool]:
    """
    Returns (matched, matched_phrase, starts_with).

    Tolerant of: leading emoji/whitespace, the # prefix, extra spaces, case,
    and the phrase appearing later in the first line (reported via
    starts_with=False rather than silently accepted as a clean report).
    """
    if not text:
        return False, None, False
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    fl = norm(first_line).lstrip("# ").strip()
    for p in phrases:
        pn = norm(p).lstrip("# ").strip()
        if not pn:
            continue
        # tolerate small spelling variation on the phrase itself
        if fl.startswith(pn) or SequenceMatcher(None, fl[: len(pn) + 2], pn).ratio() >= 0.9:
            return True, p, True
    # phrase present but not at the start of the message
    whole = norm(text)
    for p in phrases:
        pn = norm(p).lstrip("# ").strip()
        if pn and pn in whole:
            return True, p, False
    return False, None, False


# --------------------------------------------------------------------------
# sender identity (5.3 + the four-signal rule)
# --------------------------------------------------------------------------

def norm_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 11:  # local Egyptian form
        digits = "20" + digits[1:]
    return "+" + digits if not digits.startswith("+") else digits


def resolve_employee(sender: dict, employees: list[dict]) -> dict:
    """
    Match the sender to a configured employee using four independent signals,
    in a fixed order. Ambiguity never resolves silently.

    Order: phone (exact, E.164) -> username (exact, case-insensitive) ->
    display name (exact, normalised) -> registered name (exact, then fuzzy
    >= 0.92). Signals are combined: if two different employees are reached by
    different signals, the result needs manual confirmation.
    """
    s_phone = norm_phone(sender.get("phone"))
    s_user = (sender.get("username") or "").lstrip("@").strip().casefold()
    s_disp = norm(sender.get("display_name"))
    s_reg = norm(sender.get("registered_name"))

    hits: list[dict] = []
    for emp in employees:
        if s_phone and norm_phone(emp.get("phone")) == s_phone:
            hits.append({"employee_id": emp["id"], "by": "phone", "confidence": 1.0})
            continue
        if s_user and (emp.get("username") or "").lstrip("@").strip().casefold() == s_user:
            hits.append({"employee_id": emp["id"], "by": "username", "confidence": 0.95})
            continue
        if s_disp and norm(emp.get("display_name")) == s_disp:
            hits.append({"employee_id": emp["id"], "by": "display_name", "confidence": 0.9})
            continue
        if s_reg and norm(emp.get("registered_name")) == s_reg:
            hits.append({"employee_id": emp["id"], "by": "registered_name", "confidence": 0.85})
            continue
        if s_reg and emp.get("registered_name"):
            r = SequenceMatcher(None, s_reg, norm(emp["registered_name"])).ratio()
            if r >= 0.92:
                hits.append({"employee_id": emp["id"], "by": "registered_name_fuzzy",
                             "confidence": round(r * 0.8, 2)})

    unique_ids = {h["employee_id"] for h in hits}
    if len(unique_ids) == 1:
        h = max(hits, key=lambda x: x["confidence"])
        return {"employee_id": h["employee_id"], "matched_by": h["by"],
                "confidence": h["confidence"], "needs_manual_confirm": False,
                "candidates": [h]}
    if len(unique_ids) > 1:
        return {"employee_id": None, "matched_by": None, "confidence": 0.0,
                "needs_manual_confirm": True,
                "reason": "two employees match different signals",
                "candidates": hits}
    return {"employee_id": None, "matched_by": None, "confidence": 0.0,
            "needs_manual_confirm": True,
            "reason": "no configured employee matches the sender",
            "candidates": []}


# --------------------------------------------------------------------------
# page / channel matching (6.3)
# --------------------------------------------------------------------------

def resolve_target(written: str, platform: str | None, targets: list[dict],
                   employee_id: str | None = None) -> dict:
    """
    Order: unique id (only if written verbatim) -> exact name -> alias ->
    fuzzy (>= 0.86) -> needs review. Never picks randomly when ambiguous.
    Scoped to the employee's own pages/channels when that is configured
    (spec 6.3), and a confident match is still flagged for review when the
    written name closely resembles a second target.
    """
    w = norm(written)
    pool = [t for t in targets if platform in (None, t.get("platform"))]
    if employee_id:
        owned = [t for t in pool if not t.get("employees") or employee_id in t["employees"]]
        if owned:
            pool = owned

    def names_of(t: dict) -> list[str]:
        return [t.get("name", "")] + list(t.get("aliases", []) or [])

    def best_ratio(t: dict) -> float:
        return max((SequenceMatcher(None, w, norm(n)).ratio() for n in names_of(t) if n), default=0.0)

    def rivals(chosen_id: str) -> list[dict]:
        out = []
        for t in pool:
            if t["id"] == chosen_id:
                continue
            r = best_ratio(t)
            if r >= 0.86:
                out.append({"target_id": t["id"], "platform": t.get("platform"),
                            "similarity": round(r, 2)})
        return out

    def confident(t: dict, method: str, conf: float) -> dict:
        other = rivals(t["id"])
        return {"target_id": t["id"], "method": method, "confidence": conf,
                "needs_review": bool(other),
                "candidates": ([{"target_id": t["id"], "similarity": 1.0}] + other) if other else [],
                "reason": "written name also resembles another target" if other else None}

    for t in pool:
        if w and w == norm(t.get("id", "")):
            return confident(t, "id", 1.0)
    for t in pool:
        if w and w == norm(t.get("name", "")):
            return confident(t, "exact_name", 0.98)
    for t in pool:
        for alias in t.get("aliases", []) or []:
            if w and w == norm(alias):
                return confident(t, "alias", 0.93)

    fuzzy = []
    for t in pool:
        r = best_ratio(t)
        if r >= 0.86:
            fuzzy.append({"target_id": t["id"], "method": "fuzzy",
                          "confidence": round(r * 0.9, 2), "needs_review": False})
    if len(fuzzy) == 1:
        return fuzzy[0]
    if len(fuzzy) > 1:
        return {"target_id": None, "method": "ambiguous_fuzzy", "confidence": 0.0,
                "needs_review": True, "candidates": fuzzy}
    return {"target_id": None, "method": "unmatched", "confidence": 0.0,
            "needs_review": True, "candidates": []}


# --------------------------------------------------------------------------
# report body parsing (6.1 / 6.2)
# --------------------------------------------------------------------------

@dataclass
class Entry:
    page_as_written: str
    platform: str | None
    counts: dict = field(default_factory=dict)
    raw_lines: list = field(default_factory=list)
    resolution: dict = field(default_factory=dict)

    def total(self) -> int:
        return sum(v for k, v in self.counts.items() if isinstance(v, int))


def parse_body(text: str, phrases: list[str], targets: list[dict]) -> tuple[list[Entry], list[str], list[str]]:
    lines = [ln.strip() for ln in text.splitlines()]
    # drop the phrase line itself
    if lines and phrase_matches(lines[0], phrases)[0]:
        lines = lines[1:]
    lines = [ln for ln in lines if ln]

    entries: list[Entry] = []
    unparsed: list[str] = []
    notes: list[str] = []
    current: Entry | None = None
    pending_platform: str | None = None

    def platform_of(line_norm: str) -> str | None:
        yt = _has_any(line_norm, YOUTUBE_WORDS)
        fb = _has_any(line_norm, FACEBOOK_WORDS)
        if yt and not fb:
            return "youtube"
        if fb and not yt:
            return "facebook"
        return None

    platform_only = {"فيسبوك", "facebook", "فيس", "fb", "يوتيوب", "youtube",
                     "قناه", "قناة", "channel", "انستجرام", "instagram", "انستقرام"}

    for ln in lines:
        ln_norm = norm(ln)
        # a line that is nothing but a platform name labels the section that
        # follows it; it is not a page name
        if ln_norm in platform_only:
            pending_platform = platform_of(ln_norm)
            continue
        count = extract_count(ln_norm)
        is_header = ln.rstrip().endswith(":") or (count is None and not _has_any(
            ln_norm, SHORTS_WORDS + SHORT_WORDS + LONG_WORDS + VIDEO_WORDS))

        if is_header and count is None:
            name = ln.rstrip().rstrip(":").strip()
            plat = platform_of(ln_norm) or pending_platform
            pending_platform = None
            # strip leading platform words from the written name
            for w in ("صفحة", "صفحه", "قناة", "قناه", "يوتيوب", "youtube", "facebook", "فيس"):
                name = re.sub(rf"^{w}\s+", "", name, flags=re.IGNORECASE).strip()
            current = Entry(page_as_written=name, platform=plat)
            current.resolution = resolve_target(name, plat, targets)
            entries.append(current)
            continue

        if count is None:
            # a sentence, not a count -> note or unparsed
            if _has_any(ln_norm, ("ملاحظ", "note", "ملحوظ")):
                notes.append(ln)
            else:
                unparsed.append(ln)
            continue

        if current is None:
            unparsed.append(ln)
            continue

        # one line can carry several counts: "1 فيديو قصير و ١ فيديو طويل"
        segments = [seg for seg in re.split(r"\s+(?:و|and)\s+|\s*[+،,&]\s*", ln_norm) if seg.strip()]
        found = False
        for seg in segments:
            seg_count = extract_count(seg)
            if seg_count is None:
                continue
            kind = None
            if _has_any(seg, SHORTS_WORDS):
                kind = "shorts"
            elif _has_any(seg, SHORT_WORDS):
                kind = "short"
            elif _has_any(seg, LONG_WORDS):
                kind = "long"
            elif _has_any(seg, VIDEO_WORDS):
                kind = "video_unspecified"
            if kind is None:
                continue
            current.counts[kind] = current.counts.get(kind, 0) + seg_count
            found = True
        if found:
            current.raw_lines.append(ln)
        else:
            unparsed.append(ln)

    return entries, unparsed, notes


# --------------------------------------------------------------------------
# top level
# --------------------------------------------------------------------------

DEFAULT_PHRASES = ["#تقرير", "تقرير", "التقرير اليومي", "تقرير الشغل", "Daily Report"]


def _cairo(ts: str | None, tz: str = "Africa/Cairo") -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(tz))
    except Exception:
        return dt


MONTHS_AR = {
    "يناير": 1, "فبراير": 2, "مارس": 3, "ابريل": 4, "أبريل": 4, "مايو": 5, "يونيو": 6,
    "يوليو": 7, "اغسطس": 8, "أغسطس": 8, "سبتمبر": 9, "اكتوبر": 10, "أكتوبر": 10,
    "نوفمبر": 11, "ديسمبر": 12,
}
MONTHS_EN = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def date_in_text(text: str, ref_dt: datetime | None = None) -> dict | None:
    """
    The date an employee writes INSIDE the message, when there is one.

    Tony's rule: a report may name its own day, and when it does that day wins
    over the message time. Recognises d/m, d-m, d/m/yyyy, and d + month name in
    Arabic or English. Returns None when no date is written, and flags the
    result when the written date is far from the message time, because a wrong
    day must never be adopted silently.
    """
    if not text:
        return None
    flat = norm(text)
    ref = ref_dt
    year = ref.year if ref else datetime.now().year

    def ok(d: int, m: int, y: int, written: str) -> dict | None:
        try:
            dt = datetime(y, m, d).date()
        except ValueError:
            return None
        out = {"work_date": dt.isoformat(), "as_written": written,
               "confidence": 0.95 if ("/" in written or "-" in written) else 0.9,
               "needs_review": False}
        if ref is not None:
            delta = abs((dt - ref.date()).days)
            if delta > 7:
                out["needs_review"] = True
                out["reason"] = "written date is %d days away from the message time" % delta
        return out

    m = re.search(r"(?<!\d)(\d{1,2})\s*[/\-]\s*(\d{1,2})(?:\s*[/\-]\s*(\d{2,4}))?(?!\d)", flat)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else year
        if y < 100:
            y += 2000
        r = ok(d, mo, y, m.group(0))
        if r:
            return r
    m = re.search(r"(?<!\d)(\d{1,2})\s+([^\s]{3,12})", flat)
    if m:
        day = int(m.group(1))
        word = m.group(2).strip(".,")
        mo = MONTHS_AR.get(word) or MONTHS_EN.get(word[:3])
        if mo:
            r = ok(day, mo, year, m.group(0))
            if r:
                return r
    return None


def window_for(ts: str | None, cfg: dict) -> dict:
    """
    The collection window a message time falls in.

    Tony's rule (10 Dec, as revised): the system collects at 11:00 Cairo. The
    window for work date D opens at 11:00 on D and its deadline is 11:00 on
    D+1; at that moment the day freezes. There is no shift-start placement and
    no carry-over: a message after the deadline is NOT moved into the next day
    and does NOT reopen the closed day. It is recorded as late against its own
    day and the employee stays "did not send on time".

    work_date comes from the message time only: anything from 11:00 on D to
    10:59 on D+1 belongs to D. Every boundary is a setting (collection_hour,
    timezone).
    """
    collect_h = int(cfg.get("collection_hour", 11))
    tz = cfg.get("timezone", "Africa/Cairo")
    dt = _cairo(ts, tz)
    if dt is None:
        return {"work_date": None, "reason": "no message timestamp"}

    work_date = (dt - timedelta(hours=collect_h)).date()
    opens = datetime(work_date.year, work_date.month, work_date.day,
                     hour=collect_h, minute=0, second=0, microsecond=0)
    deadline = opens + timedelta(days=1)
    return {
        "work_date": work_date.isoformat(),
        "window_opens_at": opens.isoformat(),
        "deadline_at": deadline.isoformat(),
        "closes_at": deadline.isoformat(),
        "collection_hour": collect_h,
        "timezone": tz,
        "local_time": dt.isoformat(),
    }


def work_date_for(ts: str | None, cfg: dict | None = None) -> str | None:
    """Back-compat helper: just the work date for a message timestamp."""
    return window_for(ts, cfg or {}).get("work_date")


def adopt_reports(parsed: list[dict], employees: list[dict], work_date: str,
                  cfg: dict, sync_complete: bool = True) -> dict:
    """
    Adopt exactly one report per employee for one work day, or none.

    Rules (10 Dec revision):
      * The adopted report is the LAST VALID one that arrived before the
        deadline. Copies are never summed and an older copy is never used.
      * A report after the deadline is recorded as late and NOT adopted. The
        day does not reopen and the employee stays "did not send on time".
      * A message whose edit time cannot be verified, or a day whose sync is
        incomplete, is flagged for human review instead of being decided.
      * Exempt employees are not marked missing.
    """
    collect_h = int(cfg.get("collection_hour", 11))
    deadline = None
    for p in parsed:
        w = (p.get("window") or {}).get("work_date")
        if w == work_date:
            deadline = (p.get("window") or {}).get("deadline_at")
            break
    if deadline is None:
        y, m, d = (int(x) for x in work_date.split("-"))
        deadline = (datetime(y, m, d, hour=collect_h) + timedelta(days=1)).isoformat()

    rows: dict[str, dict] = {}
    for e in employees:
        rows[e["id"]] = {
            "employee_id": e["id"],
            "name": e.get("display_name") or e.get("registered_name") or e["id"],
            "status": "not_on_time",
            "adopted_report_id": None,
            "adopted_at": None,
            "late_report_ids": [],
            "correction_count": 0,
            "needs_review": False,
            "review_reason": None,
        }

    for p in parsed:
        if not p.get("is_report") or p.get("work_date") != work_date:
            continue
        emp_id = (p.get("employee") or {}).get("employee_id")
        if not emp_id or emp_id not in rows:
            continue
        ts = p.get("submitted_at") or ""
        if deadline and ts >= deadline:
            rows[emp_id]["late_report_ids"].append(p.get("message_id"))
            continue
        cur = rows[emp_id]["adopted_report_id"]
        if cur is None or ts >= (rows[emp_id]["adopted_at"] or ""):
            if cur is not None:
                rows[emp_id]["correction_count"] += 1
            rows[emp_id]["adopted_report_id"] = p.get("message_id")
            rows[emp_id]["adopted_at"] = ts
            rows[emp_id]["status"] = "sent_on_time"
        if p.get("edit_time_unknown"):
            rows[emp_id]["needs_review"] = True
            rows[emp_id]["review_reason"] = "edit time could not be verified"

    for e in employees:
        row = rows[e["id"]]
        if work_date in (e.get("exempt_dates") or []):
            row["status"] = "exempt"
            continue
        if row["late_report_ids"] and row["status"] != "sent_on_time":
            row["review_reason"] = row["review_reason"] or \
                "a report arrived after the deadline and was not adopted"
        if row["needs_review"]:
            row["status"] = "needs_review"

    return {
        "work_date": work_date,
        "deadline_at": deadline,
        "sync_complete": sync_complete,
        "needs_review": (not sync_complete) or any(r["needs_review"] for r in rows.values()),
        "employees": list(rows.values()),
        "present": [r["employee_id"] for r in rows.values() if r["status"] == "sent_on_time"],
        "missing": [r["employee_id"] for r in rows.values() if r["status"] == "not_on_time"],
        "exempt": [r["employee_id"] for r in rows.values() if r["status"] == "exempt"],
        "closed": True,
    }


def close_day(parsed: list[dict], employees: list[dict], work_date: str, cfg: dict) -> dict:
    """Back-compat name for adopt_reports (kept so older callers keep working)."""
    return adopt_reports(parsed, employees, work_date, cfg)


def parse_message(message: dict, config: dict) -> dict:
    """
    message: {message_id, group_id, text, ts, sender:{display_name, username,
              phone, registered_name}}
    config:  {phrases, employees, targets, work_date (optional)}
    """
    phrases = config.get("phrases") or DEFAULT_PHRASES
    text = message.get("text") or ""
    matched, phrase, starts_with = phrase_matches(text, phrases)

    window = window_for(message.get("ts"), config)
    ref_dt = _cairo(message.get("ts"), config.get("timezone", "Africa/Cairo"))
    written = date_in_text(text, ref_dt) if text else None
    work_date = (written or {}).get("work_date") or window.get("work_date")

    out: dict[str, Any] = {
        "message_id": message.get("message_id"),
        "group_id": message.get("group_id"),
        "submitted_at": message.get("ts"),
        "window": window,
        "shift": window,
        "work_date": work_date,
        "work_date_source": "written_in_message" if written else "message_time",
        "date_written": written,
        "edit_time_unknown": bool(message.get("edited") and not message.get("edited_at")),
        "phrase_matched": matched,
        "matched_phrase": phrase,
        "phrase_at_start": starts_with,
        "is_report": matched,
        "employee": None,
        "entries": [],
        "notes": [],
        "unparsed_lines": [],
        "confidence": 0.0,
        "needs_review": False,
    }
    if not matched:
        out["reason"] = "message does not carry a configured report phrase"
        return out

    out["employee"] = resolve_employee(message.get("sender") or {}, config.get("employees") or [])
    entries, unparsed, notes = parse_body(text, phrases, config.get("targets") or [])
    out["entries"] = [asdict(e) for e in entries]
    out["unparsed_lines"] = unparsed
    out["notes"] = notes

    # deterministic confidence: start from identity, subtract for gaps
    conf = out["employee"]["confidence"] if out["employee"]["employee_id"] else 0.3
    if not entries:
        conf -= 0.3
    for e in entries:
        if e.resolution.get("needs_review"):
            conf -= 0.1
        if e.platform is None:
            conf -= 0.05
        if "video_unspecified" in e.counts:
            conf -= 0.1
    if unparsed:
        conf -= min(0.2, 0.05 * len(unparsed))
    if not starts_with:
        conf -= 0.05
    out["confidence"] = round(max(0.0, min(1.0, conf)), 2)
    out["needs_review"] = (
        out["employee"]["needs_manual_confirm"]
        or any(e.resolution.get("needs_review") for e in entries)
        or bool(unparsed)
        or out["confidence"] < 0.6
    )
    return out


def dedupe_reports(parsed: list[dict]) -> list[dict]:
    """
    Keep every copy, mark the newest as current, flag later copies as
    corrections (5.5). Never counts one employee twice for one work day.
    """
    by_key: dict[tuple, list[dict]] = {}
    for p in parsed:
        if not p.get("is_report"):
            continue
        key = (p.get("employee", {}).get("employee_id"), p.get("work_date"))
        by_key.setdefault(key, []).append(p)
    for key, group in by_key.items():
        group.sort(key=lambda x: x.get("submitted_at") or "")
        for i, p in enumerate(group):
            p["revision"] = i + 1
            p["is_current"] = i == len(group) - 1
            p["is_correction"] = i > 0
    return parsed


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: report_parser.py <message.json> <config.json>", file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as f:
        message = json.load(f)
    with open(argv[2], encoding="utf-8") as f:
        config = json.load(f)
    print(json.dumps(parse_message(message, config), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Validator for Instinct's structured report output.

Instinct reads the raw WhatsApp message and returns structured JSON: the date
written in the text, page and channel names, counts and content types. This
module does NOT extract anything from the text. It checks the shape and the
facts of what came back, refuses to accept a report without a date written in
the text, and returns every problem instead of quietly fixing it.

Arithmetic (totals, differences against real publishing) lives in engine.py and
is always done here, in code, never by the analysing agent.
"""

from __future__ import annotations

import re
from datetime import datetime

import report_parser as rp

ALLOWED_PLATFORMS = {"facebook", "youtube", "instagram"}
ALLOWED_COUNTS = {"short", "long", "shorts", "reel", "video_unspecified", "post", "story"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _err(errors: list, code: str, detail: str, where: str | None = None) -> None:
    item = {"code": code, "detail": detail}
    if where:
        item["where"] = where
    errors.append(item)


def validate_report(payload: dict, message: dict | None, employees: list[dict],
                    targets: list[dict]) -> dict:
    """
    payload: what Instinct returned.
    message: the stored raw message row (dict) it analysed, or None.
    Returns {valid, errors, warnings, normalized}.
    """
    errors: list[dict] = []
    warnings: list[dict] = []
    normalized: dict = {}

    if not isinstance(payload, dict):
        _err(errors, "not_an_object", "the result must be a JSON object")
        return {"valid": False, "errors": errors, "warnings": warnings, "normalized": {}}

    if message is None:
        _err(errors, "unknown_message", "message_id does not match a stored message")
        return {"valid": False, "errors": errors, "warnings": warnings, "normalized": {}}

    normalized["message_id"] = message["id"]

    # 1. the date must come from the text. No inference from the send time.
    work_date = payload.get("work_date")
    date_source = payload.get("date_source")
    if work_date in (None, "", "null"):
        _err(errors, "date_missing",
             "no date is written inside the report text, so the report goes to human review "
             "and is not adopted", "work_date")
    elif not isinstance(work_date, str) or not DATE_RE.match(work_date):
        _err(errors, "date_bad_format", "work_date must be YYYY-MM-DD", "work_date")
    else:
        try:
            datetime.strptime(work_date, "%Y-%m-%d")
            normalized["work_date"] = work_date
        except ValueError:
            _err(errors, "date_invalid", "work_date is not a real calendar date", "work_date")
        if date_source not in ("text", "written_in_text", "message_text"):
            warnings.append({"code": "date_source_unstated",
                             "detail": "date_source is not stated; the date must come from the text",
                             "where": "date_source"})
        # cross-check: the date must actually appear in the message body
        written = rp.date_in_text(message.get("body") or "",
                                  rp._cairo(message.get("sent_at")) or None)
        if written and written["work_date"] != work_date:
            _err(errors, "date_conflict",
                 "the date in the text (%s) does not match work_date (%s)"
                 % (written["work_date"], work_date), "work_date")
        elif not written:
            warnings.append({"code": "date_not_found_in_text",
                             "detail": "the validator could not find a date pattern in the text; "
                                       "a human must confirm", "where": "work_date"})

    # 2. identity comes from the sender, never from the name written in the text
    sender = message.get("sender") or {}
    ident = rp.resolve_employee(sender, employees)
    normalized["employee"] = ident
    if ident.get("needs_manual_confirm"):
        warnings.append({"code": "identity_needs_review",
                         "detail": ident.get("reason") or "sender could not be matched to one employee",
                         "where": "sender"})

    # 3. pages and counts
    pages = payload.get("pages")
    if not isinstance(pages, list) or not pages:
        _err(errors, "pages_missing", "pages must be a non-empty list", "pages")
        pages = []

    clean_pages = []
    seen_targets: dict[str, dict] = {}
    for i, page in enumerate(pages):
        where = "pages[%d]" % i
        if not isinstance(page, dict):
            _err(errors, "page_not_object", "each page entry must be an object", where)
            continue
        name = (page.get("page_name") or "").strip()
        platform = (page.get("platform") or "").strip().lower() or None
        if not name:
            _err(errors, "page_name_missing", "page_name is required", where)
            continue
        if platform and platform not in ALLOWED_PLATFORMS:
            _err(errors, "platform_unknown", "platform %r is not one of %s"
                 % (platform, sorted(ALLOWED_PLATFORMS)), where)
            continue
        counts = page.get("counts")
        if not isinstance(counts, dict) or not counts:
            _err(errors, "counts_missing", "counts must be a non-empty object", where)
            continue
        bad = False
        for k, v in counts.items():
            if k not in ALLOWED_COUNTS:
                _err(errors, "count_type_unknown", "count type %r is not recognised" % k, where)
                bad = True
            elif not isinstance(v, int) or isinstance(v, bool) or v < 0:
                _err(errors, "count_not_integer", "count %r must be a non-negative integer" % k, where)
                bad = True
        if bad:
            continue
        if "video_unspecified" in counts:
            warnings.append({"code": "video_type_unspecified",
                             "detail": "a video count without short/long must be classified "
                                       "by the duration rule or reviewed", "where": where})

        resolution = rp.resolve_target(name, platform, targets,
                                       ident.get("employee_id") if ident else None)
        if resolution.get("needs_review") or resolution.get("target_id") is None:
            warnings.append({"code": "page_needs_review",
                             "detail": "page %r did not resolve to one configured page" % name,
                             "where": where})
        tid = resolution.get("target_id")
        if tid:
            if tid in seen_targets:
                _err(errors, "page_duplicated",
                     "the same page appears twice in one report; counts would be double counted",
                     where)
            seen_targets[tid] = counts

        clean_pages.append({
            "page_name": name,
            "platform": platform,
            "counts": counts,
            "content_types": page.get("content_types") or [],
            "resolution": resolution,
            "total": sum(v for v in counts.values() if isinstance(v, int)),
        })

    normalized["pages"] = clean_pages
    normalized["notes"] = payload.get("notes") or ""
    normalized["total"] = sum(p["total"] for p in clean_pages)

    conf = payload.get("confidence")
    normalized["confidence"] = conf if isinstance(conf, (int, float)) else None

    valid = not errors
    return {"valid": valid, "errors": errors, "warnings": warnings, "normalized": normalized}

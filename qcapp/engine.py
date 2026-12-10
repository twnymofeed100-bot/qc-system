#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Engine: task queue, report intake and adoption, day freeze, comparison, jobs.

Rules encoded here (Tony, 10 Dec revision):
  * Instinct analyses every report. The backend stores raw messages, hands them
    out as tasks, and validates what comes back. It never extracts text itself.
  * A report without a date written in its own text goes to human review and is
    never adopted. The send time is not used as a substitute.
  * The adopted report for an employee and a day is the LAST VALID one that
    arrived before the deadline (11:00 Cairo the next day). Copies are never
    summed. A report after the deadline is recorded as late and not adopted; a
    closed day never reopens.
  * Non-senders are marked only after the collection sync is confirmed
    complete.
  * Collected publishing data is reused while it is fresh and complete, and
    every item carries collected_at and completeness.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import db
import report_parser as rp
import validate as vd

CAIRO = "Africa/Cairo"


def _cairo_dt(iso: str | None) -> datetime | None:
    return rp._cairo(iso, CAIRO)


def new_id(prefix: str) -> str:
    return "%s-%s" % (prefix, uuid.uuid4().hex[:12])


# ---------------------------------------------------------------- tasks

def create_task(conn, kind: str, ref_id: str, payload: dict,
                idempotency_key: str | None = None) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE kind=? AND ref_id=? AND status IN ('pending','processing')",
                       (kind, ref_id)).fetchone()
    if row:
        return dict(row)
    tid = new_id("task")
    ts = db.now()
    conn.execute(
        "INSERT INTO tasks(id, kind, ref_id, payload_json, status, attempts, idempotency_key, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (tid, kind, ref_id, db.as_json(payload), "pending", 0, idempotency_key, ts, ts))
    db.audit(conn, "system", "task.create", tid, kind)
    return dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


def claim_tasks(conn, kind: str, limit: int, lease_minutes: int) -> list[dict]:
    ts = db.now()
    # an expired lease is claimable again: that is how a task resumes after the
    # agent lost its connection mid-work.
    expired = conn.execute(
        "SELECT id FROM tasks WHERE status='processing' AND lease_until IS NOT NULL AND lease_until < ?",
        (ts,)).fetchall()
    for r in expired:
        conn.execute("UPDATE tasks SET status='pending', updated_at=? WHERE id=?", (ts, r["id"]))
    rows = conn.execute(
        "SELECT * FROM tasks WHERE kind=? AND status='pending' ORDER BY created_at LIMIT ?",
        (kind, limit)).fetchall()
    out = []
    lease_until = (datetime.now(timezone.utc) + timedelta(minutes=lease_minutes)).isoformat(timespec="seconds")
    for r in rows:
        conn.execute("UPDATE tasks SET status='processing', claimed_at=?, lease_until=?, "
                     "attempts=attempts+1, updated_at=? WHERE id=?",
                     (ts, lease_until, ts, r["id"]))
        item = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (r["id"],)).fetchone())
        item["payload"] = json.loads(item.pop("payload_json"))
        out.append(item)
    return out


def task_by_id(conn, task_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["payload"] = json.loads(item.pop("payload_json"))
    if item.get("result_json"):
        item["result"] = json.loads(item["result_json"])
    return item


def finish_task(conn, task_id: str, status: str, result: dict | None = None,
                error: str | None = None) -> None:
    conn.execute("UPDATE tasks SET status=?, result_json=?, error=?, updated_at=? WHERE id=?",
                 (status, db.as_json(result) if result is not None else None, error, db.now(), task_id))


def find_by_idempotency(conn, key: str) -> dict | None:
    if not key:
        return None
    row = conn.execute("SELECT * FROM tasks WHERE idempotency_key=?", (key,)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------- report intake

def store_report_result(conn, body: dict) -> dict:
    """Validate one structured report returned by Instinct and store it."""
    task_id = body.get("task_id")
    task = task_by_id(conn, task_id) if task_id else None
    message_id = body.get("message_id") or (task["ref_id"] if task else None)
    if not message_id:
        return {"ok": False, "errors": [{"code": "message_id_missing",
                                         "detail": "message_id is required"}]}
    if body.get("is_report") is False:
        db.audit(conn, "instinct", "report.not_a_report", message_id,
                 str(body.get("reason") or "")[:200])
        return {"ok": True, "is_report": False, "skipped": True,
                "detail": body.get("reason") or "the message is not a report"}

    mrow = conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
    message = None
    if mrow:
        message = dict(mrow)
        message["sender"] = json.loads(message.pop("sender_json"))

    employees = [dict(r) for r in conn.execute("SELECT * FROM employees WHERE active=1")]
    targets = []
    for r in conn.execute("SELECT * FROM targets"):
        t = dict(r)
        t["aliases"] = json.loads(t["aliases"] or "[]")
        t["employees"] = json.loads(t["employees"] or "[]")
        targets.append(t)

    result = vd.validate_report(body, message, employees, targets)
    rid = new_id("rep")
    conn.execute(
        "INSERT INTO reports(id, task_id, employee_id, work_date, message_id, submitted_at, payload_json, "
        "valid, errors_json, received_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (rid, task_id, (result["normalized"].get("employee") or {}).get("employee_id"),
         result["normalized"].get("work_date"), message_id,
         message["sent_at"] if message else None,
         db.as_json(result["normalized"] if result["valid"] else body), 1 if result["valid"] else 0,
         db.as_json(result["errors"] + result["warnings"]), db.now()))
    db.audit(conn, "instinct", "report.receive", rid, "valid" if result["valid"] else "invalid")
    return {"ok": True, "report_id": rid, "valid": result["valid"],
            "errors": result["errors"], "warnings": result["warnings"],
            "normalized": result["normalized"]}


# ---------------------------------------------------------------- adoption / freeze

def day_deadline(conn, work_date: str) -> str:
    """Deadline for a work date: 11:00 Cairo on the next day (editable)."""
    cfg = db.settings_map(conn)
    hour = int(cfg.get("collection_hour", 11))
    minute = int(cfg.get("collection_minute", 0))
    y, m, d = (int(x) for x in work_date.split("-"))
    nxt = datetime(y, m, d, hour=hour, minute=minute) + timedelta(days=1)
    return nxt.isoformat()


def freeze_day(conn, work_date: str, sync_complete: bool = True) -> dict:
    cfg = db.settings_map(conn)
    deadline = day_deadline(conn, work_date)
    employees = [dict(r) for r in conn.execute("SELECT * FROM employees WHERE active=1")]

    rows = conn.execute("SELECT * FROM reports WHERE work_date=?", (work_date,)).fetchall()
    rows = [dict(r) for r in rows]

    adopted: dict[str, dict] = {}
    late: list[dict] = []
    invalid: list[dict] = []

    for r in sorted(rows, key=lambda x: x["submitted_at"] or ""):
        if not r["valid"]:
            invalid.append(r)
            continue
        if r["submitted_at"] and r["submitted_at"] >= deadline:
            conn.execute("UPDATE reports SET late=1, adopted=0 WHERE id=?", (r["id"],))
            late.append(r)
            continue
        emp = r["employee_id"]
        if not emp:
            invalid.append(r)
            continue
        adopted[emp] = r
    for emp, r in adopted.items():
        conn.execute("UPDATE reports SET adopted=1 WHERE id=?", (r["id"],))

    out_rows = []
    for e in employees:
        r = adopted.get(e["id"])
        payload = json.loads(r["payload_json"]) if r else None
        status = "sent_on_time" if r else "not_on_time"
        if not r and not sync_complete:
            status = "unknown_sync_incomplete"
        out_rows.append({
            "employee_id": e["id"],
            "name": e["display_name"] or e["name"],
            "status": status,
            "report_id": r["id"] if r else None,
            "message_id": r["message_id"] if r else None,
            "pages": (payload or {}).get("pages") or [],
            "late_message_ids": [x["message_id"] for x in late if x["employee_id"] == e["id"]],
            "invalid_report_ids": [x["id"] for x in invalid if x["employee_id"] == e["id"]],
        })

    summary = {
        "work_date": work_date,
        "deadline_at": deadline,
        "sync_complete": sync_complete,
        "employees": out_rows,
        "late": [{"report_id": x["id"], "employee_id": x["employee_id"],
                  "message_id": x["message_id"], "submitted_at": x["submitted_at"]} for x in late],
        "invalid": [{"report_id": x["id"], "employee_id": x["employee_id"],
                     "message_id": x["message_id"], "errors": json.loads(x["errors_json"])}
                    for x in invalid],
    }
    state = "frozen" if sync_complete else "frozen_incomplete"
    conn.execute(
        "INSERT INTO days(work_date, state, frozen_at, sync_complete, needs_review, summary_json) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(work_date) DO UPDATE SET state=excluded.state, "
        "frozen_at=excluded.frozen_at, sync_complete=excluded.sync_complete, "
        "needs_review=excluded.needs_review, summary_json=excluded.summary_json",
        (work_date, state, db.now(), 1 if sync_complete else 0,
         0 if sync_complete and not summary["invalid"] else 1, db.as_json(summary)))
    db.audit(conn, "system", "day.freeze", work_date, state)
    return summary


# ---------------------------------------------------------------- comparison

def _day_bounds_cairo(work_date: str) -> tuple[str, str]:
    y, m, d = (int(x) for x in work_date.split("-"))
    start = datetime(y, m, d, tzinfo=timezone(timedelta(hours=2)))
    return start.isoformat(), (start + timedelta(days=1)).isoformat()


def compare_day(conn, work_date: str) -> dict:
    """
    Report vs real publishing.

    A figure that has not been collected is UNKNOWN, never zero: no coverage row
    for that page and day means "غير متاح" with the reason, and the difference is
    not computed against an unknown.
    """
    day = conn.execute("SELECT * FROM days WHERE work_date=?", (work_date,)).fetchone()
    if not day:
        return {"work_date": work_date, "state": "not_frozen", "rows": []}
    summary = json.loads(day["summary_json"])
    start, end = _day_bounds_cairo(work_date)
    out = []
    for emp in summary["employees"]:
        findings = []
        for page in emp["pages"]:
            tid = (page.get("resolution") or {}).get("target_id")
            reported = page.get("counts") or {}
            coverage = None
            posts = []
            if tid:
                coverage = conn.execute(
                    "SELECT * FROM post_coverage WHERE target_id=? AND work_date=?",
                    (tid, work_date)).fetchone()
                posts = [dict(r) for r in conn.execute(
                    "SELECT * FROM posts WHERE target_id=? AND published_at >= ? AND published_at < ?",
                    (tid, start, end))]
            if coverage is None:
                findings.append({
                    "page": page.get("page_name"), "target_id": tid, "type": "*",
                    "reported": sum(v for v in reported.values() if isinstance(v, int)),
                    "actual": None, "difference": None,
                    "data_state": "unknown",
                    "reason": "مفيش بيانات نشر متجمعة للصفحة دي في اليوم ده",
                    "evidence_posts": [],
                })
                out.append({"employee_id": emp["employee_id"], "name": emp["name"],
                            "target_id": tid, "page": page.get("page_name"),
                            "reported_total": page.get("total"), "actual_total": None,
                            "data_state": "unknown", "findings": findings, "posts": 0})
                continue
            actual: dict[str, int] = {}
            for p in posts:
                actual[p["post_type"]] = actual.get(p["post_type"], 0) + 1
            for kind, rep_n in reported.items():
                act_n = actual.get(kind, 0)
                if rep_n != act_n:
                    findings.append({
                        "page": page.get("page_name"), "target_id": tid, "type": kind,
                        "reported": rep_n, "actual": act_n, "difference": rep_n - act_n,
                        "data_state": "collected" if coverage["complete"] else "partial",
                        "reason": None if coverage["complete"] else "التجميع ناقص للصفحة دي",
                        "evidence_posts": [{"post_id": p["id"], "url": p["url"],
                                            "published_at": p["published_at"],
                                            "post_type": p["post_type"]} for p in posts],
                    })
            out.append({"employee_id": emp["employee_id"], "name": emp["name"],
                        "target_id": tid, "page": page.get("page_name"),
                        "reported_total": page.get("total"), "actual_total": sum(actual.values()),
                        "data_state": "collected" if coverage["complete"] else "partial",
                        "findings": findings, "posts": len(posts)})
    return {"work_date": work_date, "state": day["state"], "rows": out}


def record_coverage(conn, target_id: str, work_date: str, complete: bool,
                    source: str, note: str | None = None) -> None:
    conn.execute(
        "INSERT INTO post_coverage(target_id, work_date, collected_at, complete, source, note) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(target_id, work_date) DO UPDATE SET "
        "collected_at=excluded.collected_at, complete=excluded.complete, "
        "source=excluded.source, note=excluded.note",
        (target_id, work_date, db.now(), 1 if complete else 0, source, note))


# ---------------------------------------------------------------- jobs

def run_job(conn, kind: str, trigger: str = "schedule") -> dict:
    rid = new_id("run")
    conn.execute("INSERT INTO runs(id, kind, trigger, started_at, status, steps_json) "
                 "VALUES (?,?,?,?,?,?)", (rid, kind, trigger, db.now(), "running", "[]"))
    steps = []

    def step(name: str, detail: str, ok: bool = True) -> None:
        steps.append({"step": name, "detail": detail, "ok": ok, "at": db.now()})
        conn.execute("UPDATE runs SET steps_json=? WHERE id=?", (db.as_json(steps), rid))

    try:
        if kind == "reports_collection":
            pending = conn.execute(
                "SELECT count(*) c FROM messages WHERE id NOT IN "
                "(SELECT ref_id FROM tasks WHERE kind='report_analysis')").fetchone()["c"]
            for m in conn.execute("SELECT * FROM messages WHERE id NOT IN "
                                  "(SELECT ref_id FROM tasks WHERE kind='report_analysis')"):
                create_task(conn, "report_analysis", m["id"],
                            {"message_id": m["id"], "body": m["body"],
                             "sent_at": m["sent_at"],
                             "sender": json.loads(m["sender_json"]),
                             "group_id": m["group_id"]})
            step("queue", "%d رسالة جديدة اتحولت لمهام تحليل" % pending)
            open_tasks = conn.execute(
                "SELECT count(*) c FROM tasks WHERE kind='report_analysis' AND status IN ('pending','processing')"
            ).fetchone()["c"]
            step("await_analysis", "%d مهمة تحليل لسه مفتوحة" % open_tasks,
                 ok=(open_tasks == 0))
        elif kind == "captions":
            posts = conn.execute("SELECT * FROM posts").fetchall()
            made = 0
            for p in posts:
                if conn.execute("SELECT 1 FROM tasks WHERE kind='caption_review' AND ref_id=? "
                                "AND status IN ('pending','processing')", (p["id"],)).fetchone():
                    continue
                create_task(conn, "caption_review", p["id"],
                            {"post_id": p["id"], "target_id": p["target_id"],
                             "caption": p["caption"], "url": p["url"],
                             "published_at": p["published_at"]})
                made += 1
            step("queue", "%d كابشن في المهام" % made)
        elif kind == "tags":
            step("queue", "فحص التاجات محتاج جلسة Google — مش متاح دلوقتي", ok=False)
        else:
            raise ValueError("unknown job %r" % kind)
        ok = all(x["ok"] for x in steps)
        conn.execute("UPDATE runs SET status=?, finished_at=? WHERE id=?",
                     ("done" if ok else "failed", db.now(), rid))
    except Exception as exc:  # a failing job must never look like an empty result
        steps.append({"step": "error", "detail": str(exc), "ok": False, "at": db.now()})
        conn.execute("UPDATE runs SET status='failed', finished_at=?, steps_json=? WHERE id=?",
                     (db.now(), db.as_json(steps), rid))
    return {"run_id": rid, "kind": kind, "trigger": trigger, "steps": steps,
            "status": "done" if not any(not s["ok"] for s in steps) else "done_with_errors"}

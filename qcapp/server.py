#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP server: the six Instinct endpoints, the dashboard pages, the scheduler.

Run:  python3 server.py [--port 8080]

Auth: every API call needs the X-QC-Token header (or ?token=). Pages need the
same token as a query parameter or a cookie. The token lives in settings.
"""

from __future__ import annotations

import argparse
import csv
import io
import secrets
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import admin
import db
import engine

CAIRO_OFFSET = timedelta(hours=2)
ONCE_TOKEN = {}   # one-time token reveals, never persisted


def cairo_now() -> datetime:
    return datetime.now(timezone.utc).astimezone(timezone(CAIRO_OFFSET))


def esc(s) -> str:
    if s is None:
        return ""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


STATUS_AR = {
    "sent_on_time": "أرسل في الموعد",
    "not_on_time": "لم يرسل في الموعد",
    "exempt": "معفي",
    "needs_review": "محتاج مراجعة",
    "unknown_sync_incomplete": "غير معروف (مزامنة ناقصة)",
    "pending": "في الانتظار",
    "processing": "قيد المعالجة",
    "done": "خلصت",
    "failed": "فشلت",
    "frozen": "مقفول",
    "frozen_incomplete": "مقفول بمزامنة ناقصة",
    "not_frozen": "لسه مفتوح",
}

PAGE_CSS = """
body{font-family:'DejaVu Sans',Arial,sans-serif;background:#f6f6f4;color:#1a1a1a;margin:0;padding:18px;direction:rtl}
h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:22px 0 8px}
.sub{color:#666;font-size:12px;margin-bottom:14px}
table{border-collapse:collapse;width:100%;background:#fff;font-size:13px}
th,td{border:1px solid #d8d8d2;padding:6px 8px;text-align:right;vertical-align:top}
th{background:#ecebe6;font-weight:600}
tr.bad td{background:#fdf1f1}tr.warn td{background:#fdf8e8}tr.ok td{background:#f2f9f2}
.tag{display:inline-block;padding:1px 6px;border-radius:3px;font-size:11px;border:1px solid #bbb}
nav a{margin-left:14px;color:#204a87;text-decoration:none;font-size:13px}
.mono{font-family:'DejaVu Sans Mono',monospace;font-size:11px;direction:ltr;display:inline-block}
.box{background:#fff;border:1px solid #d8d8d2;padding:10px 12px;margin:10px 0;font-size:13px}
.note{color:#666;font-size:12px}
input,select,textarea{font-family:inherit;font-size:13px;padding:3px 6px}
button{font-family:inherit;font-size:13px;padding:4px 12px;margin:2px}
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "QC/1.0"

    # ---------- helpers ----------
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))

    def _html(self, code: int, html: str, headers: dict | None = None):
        self._send(code, html.encode("utf-8"), "text/html; charset=utf-8", headers)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))

    def _conn(self):
        return db.connect()

    def _token_ok(self, query: dict, headers) -> bool:
        conn = self._conn()
        want = db.get_setting(conn, "api_token") or ""
        conn.close()
        if not want:
            return True
        got = (headers.get("X-QC-Token") or "").strip()
        if not got:
            got = (query.get("token") or [""])[0].strip()
        if not got:
            cookie = headers.get("Cookie") or ""
            for part in cookie.split(";"):
                if part.strip().startswith("qc_token="):
                    got = part.split("=", 1)[1].strip()
        return got == want

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {"__parse_error__": raw.decode("utf-8", "replace")}

    # ---------- routing ----------
    def do_GET(self):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        try:
            if path == "/api/qc/health":
                return self._json(200, {"ok": True, "at": db.now()})
            if path.startswith("/api/"):
                if not self._token_ok(q, self.headers):
                    return self._json(401, {"error": "unauthorized", "detail": "X-QC-Token missing or wrong"})
                return self.api_get(path, q)
            if path == "/export" or path.startswith("/export/"):
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                return self.export_csv(path, q)
            if not self._token_ok(q, self.headers):
                return self._html(401, "<h1>unauthorized</h1><p class='note'>افتح الصفحة بـ ?token=...</p>")
            return self.page(path, q)
        except Exception as exc:
            return self._json(500, {"error": "server_error", "detail": str(exc)})

    def do_POST(self):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        conn = self._conn()
        try:
            if path == "/employees/save":
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                try:
                    admin.save_employee(conn, form)
                except ValueError as exc:
                    return self._html(422, "<h1>%s</h1>" % esc(str(exc)))
                return self._html(303, "", {"Location": "/employees"})
            if path == "/targets/assign":
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                admin.assign_target(conn, (form.get("target_id") or [""])[0], form.get("emp") or [])
                return self._html(303, "", {"Location": "/employees"})
            if path == "/credentials/regenerate":
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                new_token = secrets.token_urlsafe(24)
                db.set_setting(conn, "api_token", new_token, actor="user")
                env_path = os.environ.get("QC_ENV_FILE")
                if env_path and os.path.exists(env_path):
                    try:
                        text = open(env_path, encoding="utf-8").read()
                        text = re.sub(r"^QC_TOKEN=.*$", "QC_TOKEN=" + new_token, text, flags=re.M)
                        open(env_path, "w", encoding="utf-8").write(text)
                    except Exception:
                        pass
                nonce = secrets.token_hex(8)
                ONCE_TOKEN[nonce] = new_token
                db.audit(conn, "user", "token.regenerate", None, "old token invalidated")
                return self._html(303, "", {"Location": "/credentials?once=" + nonce})
            if path == "/credentials/reveal":
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                return self._html(303, "", {"Location": "/credentials?g=1"})
            if path == "/youtube/reconnect":
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                db.set_setting(conn, "youtube_session_state", "not_connected")
                db.audit(conn, "user", "youtube.reconnect.requested", None,
                         "waiting for the Google account")
                return self._html(303, "", {"Location": "/youtube"})
            if path == "/settings":
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                return self.save_settings()
            if path.startswith("/run/"):
                if not self._token_ok(q, self.headers):
                    return self._html(401, "<h1>unauthorized</h1>")
                kind = path.split("/run/", 1)[1]
                conn = self._conn()
                out = engine.run_job(conn, kind, "manual")
                conn.close()
                return self._html(303, "", {"Location": "/queue?token=" + (q.get("token") or [""])[0]})
            if not self._token_ok(q, self.headers):
                return self._json(401, {"error": "unauthorized"})
            return self.api_post(path, q)
        except Exception as exc:
            return self._json(500, {"error": "server_error", "detail": str(exc)})
        finally:
            conn.close()

    # ---------- API ----------
    def api_get(self, path: str, q: dict):
        conn = self._conn()
        try:
            if path == "/api/qc/pending":
                kind = (q.get("type") or ["caption_review"])[0]
                limit = int((q.get("limit") or ["5"])[0])
                lease = int(db.get_setting(conn, "lease_minutes", "10"))
                tasks = engine.claim_tasks(conn, kind, limit, lease)
                return self._json(200, {"type": kind, "count": len(tasks),
                                        "tasks": [{"task_id": t["id"], "kind": t["kind"],
                                                   "ref_id": t["ref_id"], "attempts": t["attempts"],
                                                   "lease_until": t["lease_until"],
                                                   "payload": t["payload"]} for t in tasks]})
            if path.startswith("/api/qc/day/"):
                date = path.rsplit("/", 1)[-1]
                day = conn.execute("SELECT * FROM days WHERE work_date=?", (date,)).fetchone()
                if not day:
                    return self._json(200, {"work_date": date, "state": "not_frozen", "rows": []})
                summary = json.loads(day["summary_json"])
                comp = engine.compare_day(conn, date)
                return self._json(200, {"work_date": date, "state": day["state"],
                                        "frozen_at": day["frozen_at"],
                                        "summary": summary, "comparison": comp["rows"]})
            if path == "/api/qc/tasks":
                rows = [dict(r) for r in conn.execute(
                    "SELECT id, kind, ref_id, status, attempts, created_at, updated_at "
                    "FROM tasks ORDER BY created_at DESC LIMIT 50")]
                return self._json(200, {"count": len(rows), "tasks": rows})
            if path == "/api/qc/runs":
                rows = [dict(r) for r in conn.execute(
                    "SELECT id, kind, trigger, status, started_at, finished_at FROM runs "
                    "ORDER BY started_at DESC LIMIT 20")]
                return self._json(200, {"count": len(rows), "runs": rows})
            return self._json(404, {"error": "no_such_endpoint", "path": path})
        finally:
            conn.close()

    def api_post(self, path: str, q: dict):
        body = self._body()
        if "__parse_error__" in body:
            return self._json(400, {"ok": False, "errors": [{"code": "bad_json",
                                                             "detail": "body is not valid JSON"}]})
        idem = (self.headers.get("Idempotency-Key") or body.get("idempotency_key") or "").strip()
        conn = self._conn()
        try:
            if idem:
                prior = engine.find_by_idempotency(conn, idem)
                if prior and prior["status"] in ("done", "failed"):
                    return self._json(200, {"ok": True, "duplicate": True,
                                            "task_id": prior["id"],
                                            "detail": "نفس المفتاح اتعالج قبل كده، مفيش تنفيذ تاني"})

            if path == "/api/qc/results/reports":
                out = engine.store_report_result(conn, body)
                tid = body.get("task_id")
                if tid:
                    if out.get("ok") and out.get("valid"):
                        engine.finish_task(conn, tid, "done", out)
                    elif out.get("ok"):
                        engine.finish_task(conn, tid, "done", out)
                    else:
                        engine.finish_task(conn, tid, "failed", out, error="validation rejected")
                if idem:
                    conn.execute("UPDATE tasks SET idempotency_key=? WHERE id=?", (idem, tid))
                return self._json(200 if out.get("ok") else 422, out)

            if path == "/api/qc/results/captions":
                return self.caption_result(conn, body, idem)

            if path == "/api/qc/ack":
                tid = body.get("task_id")
                if not tid:
                    return self._json(400, {"ok": False, "error": "task_id required"})
                status = body.get("status") or "done"
                engine.finish_task(conn, tid, status, body.get("result"),
                                   error=body.get("note"))
                if idem:
                    conn.execute("UPDATE tasks SET idempotency_key=? WHERE id=?", (idem, tid))
                return self._json(200, {"ok": True, "task_id": tid, "status": status})

            if path == "/api/qc/ingest/messages":
                n = 0
                for m in body.get("messages") or []:
                    conn.execute(
                        "INSERT OR IGNORE INTO messages(id, group_id, sender_json, body, sent_at, edited, "
                        "edited_at, ingested_at, source, collected_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (m["message_id"], m.get("group_id"), db.as_json(m.get("sender") or {}),
                         m.get("body") or "", m.get("sent_at"), 1 if m.get("edited") else 0,
                         m.get("edited_at"), db.now(), m.get("source") or "import", db.now()))
                    n += 1
                db.audit(conn, "instinct", "ingest.messages", None, str(n))
                return self._json(200, {"ok": True, "ingested": n})

            if path == "/api/qc/ingest/posts":
                n = 0
                for p in body.get("posts") or []:
                    conn.execute(
                        "INSERT OR IGNORE INTO posts(id, target_id, platform, post_type, caption, published_at, "
                        "duration_s, url, collected_at, complete, source, raw_json) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (p["post_id"], p["target_id"], p.get("platform") or "facebook",
                         p.get("post_type") or "post", p.get("caption"), p.get("published_at"),
                         p.get("duration_s"), p.get("url"), db.now(),
                         1 if p.get("complete") else 0, p.get("source") or "import",
                         db.as_json(p)))
                    n += 1
                for target_id, day in {(x["target_id"], (x.get("published_at") or "")[:10])
                                       for x in body.get("posts") or []}:
                    engine.record_coverage(conn, target_id, day, True,
                                           "ingest (" + (body.get("source") or "import") + ")")
                db.audit(conn, "instinct", "ingest.posts", None, str(n))
                return self._json(200, {"ok": True, "ingested": n})

            if path.startswith("/api/qc/run/"):
                kind = path.rsplit("/", 1)[-1]
                out = engine.run_job(conn, kind, "manual")
                return self._json(200, out)

            if path.startswith("/api/qc/freeze/"):
                date = path.rsplit("/", 1)[-1]
                sync = bool(body.get("sync_complete", True))
                out = engine.freeze_day(conn, date, sync)
                return self._json(200, out)

            return self._json(404, {"error": "no_such_endpoint", "path": path})
        finally:
            conn.close()

    def caption_result(self, conn, body: dict, idem: str):
        """Caption review: verdict, the exact risky part, the reason and the policy.

        No alternatives. Tony dropped that requirement on 10 Dec: say whether
        the caption is risky, which part carries the risk, why, and which policy
        it touches.
        """
        tid = body.get("task_id")
        post_id = body.get("post_id")
        if not tid or not post_id:
            return self._json(400, {"ok": False, "errors": [{"code": "missing_fields",
                                                             "detail": "task_id and post_id are required"}]})
        verdict = (body.get("verdict") or "").strip()
        if verdict not in ("ok", "risk", "unavailable"):
            return self._json(422, {"ok": False, "errors": [{"code": "verdict_invalid",
                                                             "detail": "verdict must be ok, risk or unavailable"}]})
        problem_part = (body.get("problem_part") or "").strip()
        reason = (body.get("reason") or "").strip()
        policy = (body.get("policy") or "").strip()
        if verdict == "risk":
            missing = [k for k, v in (("problem_part", problem_part), ("reason", reason),
                                      ("policy", policy)) if not v]
            if missing:
                return self._json(422, {"ok": False, "errors": [{
                    "code": "risk_fields_missing",
                    "detail": "a risk verdict needs: " + ", ".join(missing)}]})
            row = conn.execute("SELECT caption FROM posts WHERE id=?", (post_id,)).fetchone()
            caption = (row["caption"] if row else "") or ""
            if caption and problem_part not in caption:
                return self._json(422, {"ok": False, "errors": [{
                    "code": "problem_part_not_in_caption",
                    "detail": "problem_part must be the exact text taken from the caption"}]})
        rid = engine.new_id("cap")
        conn.execute("INSERT INTO caption_reviews(id, post_id, verdict, risk_type, reason, "
                     "alternatives_json, by_agent, created_at, idea_preserved, check_json, "
                     "policy, problem_part) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (rid, post_id, verdict, body.get("risk_type"), reason,
                      db.as_json([]), "instinct", db.now(), 1, None, policy, problem_part))
        engine.finish_task(conn, tid, "done", {"review_id": rid, "verdict": verdict})
        if idem:
            conn.execute("UPDATE tasks SET idempotency_key=? WHERE id=?", (idem, tid))
        return self._json(200, {"ok": True, "review_id": rid, "verdict": verdict})

    # ---------- pages ----------
    def page(self, path: str, q: dict):
        conn = self._conn()
        try:
            if path == "/settings":
                return self._html(200, self.shell("الإعدادات", admin.render_settings(conn)))
            if path == "/employees":
                return self._html(200, self.shell("الموظفين", admin.render_employees(conn)))
            if path == "/employees/edit":
                return self._html(200, self.shell("موظف", admin.render_employee_form(
                    conn, (q.get("id") or [None])[0])))
            if path == "/credentials":
                nonce = (q.get("once") or [None])[0]
                revealed = ONCE_TOKEN.pop(nonce, None) if nonce else None
                revealed_group = (q.get("g") or [""])[0] == "1"
                return self._html(200, self.shell("بيانات الدخول", admin.render_credentials(
                    conn, revealed, revealed_group)))
            if path == "/youtube":
                return self._html(200, self.shell("يوتيوب", admin.render_youtube(conn)))
            if path == "/queue":
                return self._html(200, self.render_queue(conn))
            if path == "/lists":
                return self._html(200, self.render_lists(conn))
            date = None
            if path.startswith("/day/"):
                date = path.rsplit("/", 1)[-1]
            return self._html(200, self.render_day(conn, date))
        finally:
            conn.close()

    def shell(self, title: str, body: str) -> str:
        return ("<!doctype html><html lang='ar' dir='rtl'><head><meta charset='utf-8'>"
                "<title>%s</title><style>%s</style></head><body>"
                "<nav><a href='/'>اليوم</a><a href='/lists'>القوائم</a>"
                "<a href='/queue'>المهام والتشغيل</a><a href='/employees'>الموظفين</a>"
                "<a href='/youtube'>يوتيوب</a><a href='/settings'>الإعدادات</a></nav>"
                "%s</body></html>") % (esc(title), PAGE_CSS, body)

    def render_day(self, conn, date: str | None) -> str:
        date = date or cairo_now().date().isoformat()
        day = conn.execute("SELECT * FROM days WHERE work_date=?", (date,)).fetchone()
        comp = engine.compare_day(conn, date)
        parts = ["<h1>تقرير يوم %s</h1>" % esc(date)]
        parts.append("<div class='sub'>الحالة: %s</div>" % esc(
            STATUS_AR.get(day["state"], day["state"]) if day else STATUS_AR["not_frozen"]))
        if not day:
            parts.append("<div class='box'>اليوم ده لسه ما اتجمعش. التشغيل اليومي بيمشي 11:00 القاهرة، "
                         "أو تقدر تشغّله يدوي من <a href='/queue'>المهام والتشغيل</a>.</div>")
            return self.shell("تقرير اليوم", "".join(parts))
        summary = json.loads(day["summary_json"])
        parts.append("<div class='box'>الموعد النهائي: <span class='mono'>%s</span> — "
                     "المزامنة كاملة: %s</div>" % (esc(summary["deadline_at"]),
                                                   "نعم" if summary["sync_complete"] else "لأ"))
        rows = []
        for emp in summary["employees"]:
            findings = []
            for row in comp["rows"]:
                if row["employee_id"] == emp["employee_id"]:
                    findings.extend(row["findings"])
            cls = "ok" if emp["status"] == "sent_on_time" and not findings else (
                "warn" if emp["status"] in ("sent_on_time", "exempt") else "bad")
            pages = "، ".join("%s: %s" % (p.get("page_name"),
                                          "، ".join("%s=%s" % (k, v) for k, v in (p.get("counts") or {}).items()))
                              for p in emp["pages"]) or "—"
            def ftext(f):
                if f.get("data_state") == "unknown":
                    return "%s: غير متاح (%s)" % (f["page"], f.get("reason") or "مفيش بيانات")
                return "%s %s: تقرير %s / فعلي %s" % (f["page"], f["type"], f["reported"], f["actual"])
            diff = "؛ ".join(ftext(f) for f in findings) or "مفيش فرق"
            rows.append("<tr class='%s'><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                cls, esc(emp["name"]), esc(STATUS_AR.get(emp["status"], emp["status"])),
                esc(pages), esc(diff), esc(", ".join(emp["late_message_ids"]) or "—")))
        parts.append("<table><tr><th>الموظف</th><th>حالة التقرير</th><th>الأرقام المعتمدة</th>"
                     "<th>المقارنة مع النشر الفعلي</th><th>رسائل متأخرة</th></tr>%s</table>" % "".join(rows))
        if summary["invalid"]:
            parts.append("<h2>تقارير مرفوضة أو محتاجة مراجعة</h2><table>"
                         "<tr><th>رسالة</th><th>السبب</th></tr>%s</table>" %
                         "".join("<tr class='bad'><td class='mono'>%s</td><td>%s</td></tr>" % (
                             esc(x["message_id"]),
                             esc("؛ ".join(e.get("detail", e.get("code")) for e in x["errors"])))
                             for x in summary["invalid"]))
        parts.append("<h2>الكابشن</h2>")
        caps = [dict(r) for r in conn.execute(
            "SELECT c.*, p.caption, p.url FROM caption_reviews c LEFT JOIN posts p ON p.id=c.post_id "
            "ORDER BY c.created_at DESC LIMIT 20")]
        if caps:
            seen = set()
            rows_html = []
            for c in caps:
                latest = c["post_id"] not in seen
                seen.add(c["post_id"])
                label = esc(c["verdict"])
                if not latest:
                    label += " <span class='note'>(مراجعة قديمة — اتستبدلت)</span>"
                rows_html.append(
                    "<tr class='%s'><td class='mono'>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                        "warn" if c["verdict"] == "risk" and latest else ("ok" if latest else ""),
                        esc(c["post_id"]), label, esc(c.get("problem_part") or "—"),
                        esc(c["reason"] or ""), esc(c.get("policy") or "—")))
            parts.append("<table><tr><th>المنشور</th><th>الحكم</th><th>الجزء الخطر</th>"
                         "<th>السبب</th><th>السياسة</th></tr>%s</table>" % "".join(rows_html))
        else:
            parts.append("<div class='box'>مفيش مراجعات كابشن لسه.</div>")
        return self.shell("تقرير اليوم", "".join(parts))

    def render_lists(self, conn) -> str:
        rows = [dict(r) for r in conn.execute("SELECT * FROM days ORDER BY work_date DESC LIMIT 30")]
        parts = ["<h1>القوائم الثلاثة</h1>"]
        for d in rows:
            s = json.loads(d["summary_json"])
            missing = [e for e in s["employees"] if e["status"] != "sent_on_time"]
            review = [x for x in s["invalid"]]
            late = s["late"]
            parts.append("<h2>%s</h2>" % esc(d["work_date"]))
            parts.append("<table><tr><th>القائمة</th><th>العدد</th><th>التفاصيل</th></tr>"
                         "<tr class='%s'><td>ناقص (لم يرسل في الموعد)</td><td>%d</td><td>%s</td></tr>"
                         "<tr class='warn'><td>متأخر (بعد الموعد، لم يُعتمد)</td><td>%d</td><td>%s</td></tr>"
                         "<tr class='warn'><td>محتاج مراجعة بشرية</td><td>%d</td><td>%s</td></tr></table>" % (
                             "bad" if missing else "ok", esc(", ".join(e["name"] for e in missing)) or "—",
                             len(missing), esc(", ".join(e["name"] for e in missing)) or "—",
                             len(late), esc(", ".join(x["message_id"] for x in late)) or "—",
                             len(review), esc("؛ ".join(x["message_id"] for x in review)) or "—"))
        if not rows:
            parts.append("<div class='box'>مفيش أيام مقفولة لسه.</div>")
        return self.shell("القوائم", "".join(parts))

    def render_queue(self, conn) -> str:
        runs = [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 10")]
        tasks = [dict(r) for r in conn.execute(
            "SELECT kind, status, count(*) c FROM tasks GROUP BY kind, status ORDER BY kind")]
        parts = ["<h1>المهام والتشغيل</h1>"]
        parts.append("<div class='box'>تشغيل يدوي: "
                     "<form method='post' action='/run/reports_collection' style='display:inline'>"
                     "<button>جمع التقارير</button></form>"
                     "<form method='post' action='/run/captions' style='display:inline'>"
                     "<button>مراجعة الكابشن</button></form>"
                     "<form method='post' action='/run/tags' style='display:inline'>"
                     "<button>التاجات</button></form></div>")
        parts.append("<h2>آخر التشغيلات</h2><table><tr><th>النوع</th><th>البداية</th><th>الحالة</th>"
                     "<th>الخطوات</th></tr>%s</table>" % "".join(
                         "<tr><td>%s</td><td class='mono'>%s</td><td>%s</td><td>%s</td></tr>" % (
                             esc(r["kind"]), esc(r["started_at"]), esc(r["status"]),
                             esc(" | ".join("%s: %s" % (s["step"], s["detail"])
                                            for s in json.loads(r["steps_json"] or "[]"))))
                         for r in runs))
        nxt = admin.next_run_text(conn)
        last = {}
        for r in conn.execute("SELECT kind, status, started_at FROM runs ORDER BY started_at DESC"):
            last.setdefault(r["kind"], (r["status"], r["started_at"]))
        sched_rows = []
        for kind in ("reports_collection", "captions", "tags"):
            st, at = last.get(kind, ("ما اتشغلتش لسه", "—"))
            sched_rows.append("<tr><td>%s</td><td class='mono'>%s</td><td>%s</td><td class='mono'>%s</td></tr>" % (
                esc(kind), esc(str(nxt[kind])[:19]),
                esc(STATUS_AR.get(st, st) if st in STATUS_AR else st), esc(str(at)[:19])))
        parts.append("<h2>الجدولة</h2><table><tr><th>المهمة</th><th>الموعد الجاي (القاهرة)</th>"
                     "<th>آخر حالة</th><th>آخر تشغيل</th></tr>%s</table>" % "".join(sched_rows))
        parts.append("<h2>المهام</h2><table><tr><th>النوع</th><th>الحالة</th><th>العدد</th></tr>%s</table>" %
                     "".join("<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                         esc(t["kind"]), esc(STATUS_AR.get(t["status"], t["status"])), t["c"])
                         for t in tasks))
        return self.shell("المهام", "".join(parts))

    def render_settings(self, conn) -> str:
        cfg = db.settings_map(conn)
        fields = [("collection_hour", "ساعة الجمع (القاهرة)"), ("collection_minute", "دقيقة الجمع"),
                  ("caption_interval_minutes", "كل كام دقيقة كابشن"),
                  ("tags_time", "وقت فحص التاجات"), ("long_video_seconds", "حد الفيديو الطويل (ثانية)"),
                  ("tolerance", "الفرق المسموح"), ("post_fresh_hours", "صلاحية بيانات النشر (ساعة)"),
                  ("lease_minutes", "مدة استعارة المهمة (دقيقة)"), ("group_id", "معرّف جروب التقارير"),
                  ("api_token", "توكن الواجهة")]
        rows = "".join("<tr><td>%s</td><td><input name='%s' value='%s' size='40'></td></tr>" % (
            esc(label), esc(k), esc(cfg.get(k, ""))) for k, label in fields)
        emp = [dict(r) for r in conn.execute("SELECT * FROM employees")]
        tgt = [dict(r) for r in conn.execute("SELECT * FROM targets")]
        return self.shell("الإعدادات", "<h1>الإعدادات</h1>"
                           "<form method='post' action='/settings'><table>%s</table>"
                           "<button>حفظ</button></form>"
                           "<h2>الموظفين</h2><table><tr><th>الاسم</th><th>المعرّف</th>"
                           "<th>يوزر واتساب</th><th>التليفون</th></tr>%s</table>"
                           "<h2>الصفحات والقنوات</h2><table><tr><th>الاسم</th><th>المنصة</th>"
                           "<th>المعرّف</th><th>الموظفين</th></tr>%s</table>" % (
                               rows,
                               "".join("<tr><td>%s</td><td class='mono'>%s</td><td>%s</td><td class='mono'>%s</td></tr>" % (
                                   esc(e["name"]), esc(e["id"]), esc(e["username"] or ""), esc(e["phone"] or "")) for e in emp),
                               "".join("<tr><td>%s</td><td>%s</td><td class='mono'>%s</td><td>%s</td></tr>" % (
                                   esc(t["name"]), esc(t["platform"]), esc(t["id"]), esc(t["employees"])) for t in tgt)))

    def save_settings(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        form = parse_qs(raw)
        conn = self._conn()
        for k, v in form.items():
            if v:
                db.set_setting(conn, k, v[0], actor="user")
        conn.close()
        return self._html(303, "", {"Location": "/settings"})

    def export_csv(self, path: str, q: dict):
        date = (q.get("date") or [cairo_now().date().isoformat()])[0]
        conn = self._conn()
        try:
            day = conn.execute("SELECT * FROM days WHERE work_date=?", (date,)).fetchone()
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["work_date", "employee", "status", "page", "type", "reported", "actual", "difference"])
            if day:
                summary = json.loads(day["summary_json"])
                comp = engine.compare_day(conn, date)
                for emp in summary["employees"]:
                    findings = [f for row in comp["rows"] if row["employee_id"] == emp["employee_id"]
                                for f in row["findings"]]
                    if not findings:
                        w.writerow([date, emp["name"], emp["status"], "", "", "", "", ""])
                    for f in findings:
                        w.writerow([date, emp["name"], emp["status"], f["page"], f["type"],
                                    f["reported"],
                                    "" if f.get("actual") is None else f["actual"],
                                    "" if f.get("difference") is None else f["difference"]])
            data = buf.getvalue().encode("utf-8-sig")
            return self._send(200, data, "text/csv; charset=utf-8",
                              {"Content-Disposition": "attachment; filename=qc-%s.csv" % date})
        finally:
            conn.close()


# ---------------------------------------------------------------- scheduler

class Scheduler(threading.Thread):
    """Three independent schedules, all editable from settings."""

    def __init__(self, interval_s: int = 15):
        super().__init__(daemon=True)
        self.interval_s = interval_s

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as exc:
                sys.stderr.write("scheduler error: %s\n" % exc)
            time.sleep(self.interval_s)

    def tick(self):
        conn = db.connect()
        try:
            cfg = db.settings_map(conn)
            now = cairo_now()
            hour = int(cfg.get("collection_hour", 11))
            minute = int(cfg.get("collection_minute", 0))
            today = now.date().isoformat()
            key = "last_run_reports_collection"
            if now.hour == hour and now.minute == minute and db.get_setting(conn, key) != today:
                db.set_setting(conn, key, today, actor="scheduler")
                engine.run_job(conn, "reports_collection", "schedule")

            cap_interval = int(cfg.get("caption_interval_minutes", 120))
            last_cap = db.get_setting(conn, "last_run_captions")
            due = True
            if last_cap:
                try:
                    due = (datetime.fromisoformat(last_cap) + timedelta(minutes=cap_interval)) <= now
                except Exception:
                    due = True
            if due and db.get_setting(conn, "captions_enabled", "1") == "1":
                db.set_setting(conn, "last_run_captions", now.isoformat(timespec="seconds"), actor="scheduler")
                engine.run_job(conn, "captions", "schedule")

            tags_time = cfg.get("tags_time", "12:30")
            th, tm = (int(x) for x in tags_time.split(":"))
            if now.hour == th and now.minute == tm and db.get_setting(conn, "last_run_tags") != today:
                db.set_setting(conn, "last_run_tags", today, actor="scheduler")
                engine.run_job(conn, "tags", "schedule")
        finally:
            conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    ap.add_argument("--db", default=db.DB_PATH)
    args = ap.parse_args(argv)
    conn = db.init(args.db)
    conn.close()
    Scheduler().start()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print("QC server on http://%s:%d  db=%s" % (args.host, args.port, args.db), flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()

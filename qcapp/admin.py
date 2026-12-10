#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Admin screens: employees, page/channel assignment, settings, YouTube table.

Kept in its own module so server.py stays a router. Every page is plain RTL
HTML, no styling ambition, as agreed for phase one.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

import db
import engine

CAIRO = timezone(timedelta(hours=2))


def esc(s) -> str:
    if s is None:
        return ""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


YOUTUBE_FIELDS = [
    ("videos_on_day", "كل فيديوهات اليوم المطلوب"),
    ("long_videos", "الفيديوهات الطويلة"),
    ("shorts", "الشورتس"),
    ("title", "العنوان الكامل"),
    ("description", "الوصف الكامل"),
    ("published_at", "تاريخ ووقت النشر"),
    ("duration", "المدة"),
    ("url", "رابط الفيديو"),
    ("tags", "التاجات الفعلية"),
    ("tag_count", "عدد التاجات"),
    ("shared_tags", "تاجات مشتركة بين الفيديوهات"),
    ("playlists", "البلاي ليستس اللي الفيديو فيها"),
    ("channel_name", "اسم القناة"),
    ("channel_id", "معرّف القناة"),
]


def ensure_youtube_table(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS youtube_fields (
        field TEXT PRIMARY KEY, label TEXT, state TEXT NOT NULL DEFAULT 'unknown',
        reason TEXT, checked_at TEXT, note TEXT)""")
    for key, label in YOUTUBE_FIELDS:
        conn.execute("INSERT OR IGNORE INTO youtube_fields(field, label, state) VALUES (?,?,?)",
                     (key, label, "unknown"))


def render_employees(conn) -> str:
    ensure_youtube_table(conn)
    emps = [dict(r) for r in conn.execute("SELECT * FROM employees ORDER BY name")]
    tgts = [dict(r) for r in conn.execute("SELECT * FROM targets ORDER BY platform, name")]
    for t in tgts:
        t["employees"] = json.loads(t["employees"] or "[]")

    rows = []
    for e in emps:
        owned = [t["name"] for t in tgts if e["id"] in t["employees"]]
        rows.append(
            "<tr><td>%s</td><td class='mono'>%s</td><td>%s</td><td class='mono'>%s</td>"
            "<td>%s</td><td>%s</td><td><a href='/employees/edit?id=%s&token=%s'>تعديل</a></td></tr>" % (
                esc(e["name"]), esc(e["id"]), esc(e["username"] or ""), esc(e["phone"] or ""),
                esc(e["role"] or ""), esc("، ".join(owned) or "مفيش صفحات مسندة"),
                esc(e["id"]), esc(conn.execute("SELECT 1").fetchone() and "")))

    assign_rows = []
    for t in tgts:
        boxes = []
        for e in emps:
            checked = "checked" if e["id"] in t["employees"] else ""
            boxes.append("<label style='display:inline-block;margin-left:10px'>"
                         "<input type='checkbox' name='emp' value='%s' %s> %s</label>" % (
                             esc(e["id"]), checked, esc(e["name"])))
        assign_rows.append(
            "<tr><td>%s</td><td>%s</td><td class='mono'>%s</td><td>%s</td></tr>" % (
                esc(t["name"]), esc(t["platform"]), esc(t["external_ref"] or t["id"]),
                "<form method='post' action='/targets/assign?token=%s'>"
                "<input type='hidden' name='target_id' value='%s'>%s "
                "<button>حفظ الإسناد</button></form>" % ("", esc(t["id"]), "".join(boxes))))

    return ("<h1>الموظفين وإسناد الصفحات</h1>"
            "<div class='box'>إضافة موظف: الاسم، إشارات التعرف (يوزرنيم واتساب، اسم العرض، التليفون)، "
            "والدور. الإشارة اللي بتتطابق هي اللي بتحدد هوية المرسل، مش الاسم المكتوب في الرسالة.</div>"
            "<form method='post' action='/employees/save'><table>"
            "<tr><th>الاسم</th><th>المعرّف (اختياري)</th><th>يوزر واتساب</th><th>اسم العرض</th>"
            "<th>التليفون</th><th>الدور</th><th></th></tr>"
            "<tr><td><input name='name' required></td><td><input name='id' placeholder='emp-...'></td>"
            "<td><input name='username' placeholder='@handle'></td><td><input name='display_name'></td>"
            "<td><input name='phone' placeholder='+20...'></td><td><input name='role'></td>"
            "<td><button>إضافة</button></td></tr></table></form>"
            "<h2>الموظفين الحاليين</h2><table><tr><th>الاسم</th><th>المعرّف</th><th>يوزر واتساب</th>"
            "<th>التليفون</th><th>الدور</th><th>الصفحات المسندة</th><th></th></tr>%s</table>"
            "<h2>إسناد الصفحات والقنوات</h2><table><tr><th>الصفحة</th><th>المنصة</th><th>المرجع</th>"
            "<th>الموظفين</th></tr>%s</table>" % ("".join(rows), "".join(assign_rows)))


def render_employee_form(conn, emp_id: str | None) -> str:
    e = None
    if emp_id:
        row = conn.execute("SELECT * FROM employees WHERE id=?", (emp_id,)).fetchone()
        e = dict(row) if row else None
    val = lambda k: esc((e or {}).get(k) or "")
    return ("<h1>%s موظف</h1><form method='post' action='/employees/save'><table>"
            "<input type='hidden' name='id' value='%s'>"
            "<tr><td>الاسم</td><td><input name='name' value='%s' required></td></tr>"
            "<tr><td>يوزر واتساب</td><td><input name='username' value='%s'></td></tr>"
            "<tr><td>اسم العرض</td><td><input name='display_name' value='%s'></td></tr>"
            "<tr><td>التليفون</td><td><input name='phone' value='%s'></td></tr>"
            "<tr><td>الدور</td><td><input name='role' value='%s'></td></tr>"
            "<tr><td>نشط</td><td><input type='checkbox' name='active' value='1' %s></td></tr>"
            "</table><button>حفظ</button></form>") % (
        "تعديل" if e else "إضافة", val("id"), val("name"), val("username"),
        val("display_name"), val("phone"), val("role"),
        "checked" if (e is None or e.get("active")) else "")


SCHEDULE_FIELDS = [
    ("collection_hour", "ساعة جمع التقارير (القاهرة)", "number"),
    ("collection_minute", "دقيقة جمع التقارير", "number"),
    ("caption_interval_minutes", "مراجعة الكابشن كل كام دقيقة", "number"),
    ("captions_enabled", "مراجعة الكابشن شغالة (1/0)", "text"),
    ("tags_time", "وقت فحص التاجات HH:MM", "text"),
    ("report_phrases", "عبارات التقرير (JSON)", "text"),
    ("long_video_seconds", "حد الفيديو الطويل (ثانية)", "number"),
    ("tolerance", "الفرق المسموح قبل «فرق كبير»", "number"),
    ("post_fresh_hours", "صلاحية بيانات النشر قبل إعادة الجمع (ساعة)", "number"),
    ("lease_minutes", "مدة استعارة المهمة (دقيقة)", "number"),

]


def next_run_text(conn) -> dict:
    cfg = db.settings_map(conn)
    now = datetime.now(CAIRO)
    hour = int(cfg.get("collection_hour", 11))
    minute = int(cfg.get("collection_minute", 0))
    nxt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    cap_last = db.get_setting(conn, "last_run_captions")
    interval = int(cfg.get("caption_interval_minutes", 120))
    if cap_last:
        try:
            cap_next = datetime.fromisoformat(cap_last).astimezone(CAIRO) + timedelta(minutes=interval)
        except Exception:
            cap_next = now
    else:
        cap_next = now
    tags_time = cfg.get("tags_time", "12:30")
    th, tm = (int(x) for x in tags_time.split(":"))
    tags_next = now.replace(hour=th, minute=tm, second=0, microsecond=0)
    if tags_next <= now:
        tags_next += timedelta(days=1)
    return {"reports_collection": nxt, "captions": cap_next, "tags": tags_next}


def render_settings(conn) -> str:
    cfg = db.settings_map(conn)
    rows = []
    for key, label, kind in SCHEDULE_FIELDS:
        rows.append("<tr><td>%s</td><td><input name='%s' value='%s' size='46'></td></tr>" % (
            esc(label), esc(key), esc(cfg.get(key, ""))))
    nxt = next_run_text(conn)
    sched = "".join(
        "<tr><td>%s</td><td class='mono'>%s</td></tr>" % (esc(k), esc(str(v)[:19]))
        for k, v in nxt.items())
    return ("<h1>الإعدادات</h1>"
            "<div class='box'>كل قاعدة مراجعة وكل جدولة قابلة للتعديل من هنا. التغيير بيسري على "
            "التشغيل الجاي من غير إعادة تشغيل.</div>"
            "<form method='post' action='/settings'><table>%s</table><button>حفظ</button></form>"
            "<h2>مواعيد التشغيل الجاية</h2><table><tr><th>المهمة</th><th>الموعد الجاي (القاهرة)</th></tr>"
            "%s</table>"
            "<h2>بيانات الدخول</h2><div class='box'>التوكن ومعرّف جروب التقارير في صفحة منفصلة، "
            "مش على الشاشة دي، عشان صورة من الإعدادات ما تسرّبش حاجة. "
            "<a href='/credentials'>افتح بيانات الدخول</a></div>" % ("".join(rows), sched))


def mask(value, keep=4):
    if not value:
        return "—"
    if len(value) <= keep:
        return "•" * len(value)
    return "•" * 8 + value[-keep:]


def render_credentials(conn, revealed_token=None, revealed_group=False):
    """Credentials live on their own page, behind an explicit action."""
    token = db.get_setting(conn, "api_token") or ""
    group = db.get_setting(conn, "group_id") or ""
    env_path = os.environ.get("QC_ENV_FILE", "/opt/qc/qc.env")
    token_block = (
        "<div class='box box-warn'><b>التوكن الجديد (بيظهر مرة واحدة بس):</b> "
        "<span class='mono'>%s</span><br>انسخه دلوقتي — مش هيتعرض تاني. لو ضاع، ولّد واحد جديد "
        "والقديم يبقى لاغي.</div>" % esc(revealed_token)
        if revealed_token else "")
    group_block = (
        "<div class='box'><b>معرّف الجروب:</b> <span class='mono'>%s</span></div>" % esc(group)
        if revealed_group else
        "<div class='box'>معرّف الجروب: <span class='mono'>%s</span> "
        "<form method='post' action='/credentials/reveal' style='display:inline'>"
        "<button>إظهار</button></form></div>" % esc(mask(group, 3)))
    return ("<h1>بيانات الدخول</h1>"
            "<div class='box'>القيم الكاملة مش بتتعرض على شاشة الإعدادات. التوكن الحقيقي محفوظ في "
            "ملف البيئة على السيرفر: <span class='mono'>%s</span></div>"
            "%s"
            "<h2>توكن الواجهة</h2><div class='box'>التوكن الحالي: <span class='mono'>%s</span>"
            "<form method='post' action='/credentials/regenerate' style='margin-top:10px'>"
            "<button>توليد توكن جديد وإلغاء القديم</button></form>"
            "<div class='note'>التوليد بيلغي القديم فورًا: أي طرف شغال بالتوكن القديم بيبدأ يترفض من "
            "اللحظة دي.</div></div>"
            "<h2>جروب التقارير</h2>%s" % (esc(env_path), token_block, esc(mask(token)), group_block))


def render_youtube(conn) -> str:
    ensure_youtube_table(conn)
    fields = [dict(r) for r in conn.execute("SELECT * FROM youtube_fields ORDER BY rowid")]
    state_ar = {"unknown": "لسه ما اتاختبرش", "available": "متاح", "unavailable": "غير متاح"}
    rows = "".join(
        "<tr class='%s'><td>%s</td><td>%s</td><td>%s</td><td class='mono'>%s</td></tr>" % (
            "ok" if f["state"] == "available" else ("bad" if f["state"] == "unavailable" else "warn"),
            esc(f["label"]), esc(state_ar.get(f["state"], f["state"])), esc(f["reason"] or "—"),
            esc(f["checked_at"] or "—"))
        for f in fields)
    session = db.get_setting(conn, "youtube_session_state", "not_connected")
    return ("<h1>يوتيوب — مبني ومطفي</h1>"
            "<div class='box box-warn'>الجزء ده مبني ومستني حساب Google. مفيش API ومفيش مفتاح: "
            "القراءة من المتصفح بجلسة محفوظة. الحقول اللي مش متاحة بتتسجل «غير متاح» مع السبب، "
            "مش صفر ومش خطأ على الموظف.</div>"
            "<table><tr><th>الحقل</th><th>الحالة</th><th>السبب</th><th>آخر فحص</th></tr>%s</table>"
            "<h2>الجلسة</h2><div class='box'>الحالة: <b>%s</b> — إعادة الربط بتشتغل لما الحساب يتوفر."
            "<form method='post' action='/youtube/reconnect' style='display:inline;margin-right:12px'>"
            "<button disabled>إعادة ربط الحساب</button></form></div>" % (rows, esc(session)))


def save_employee(conn, form: dict, actor: str = "user") -> str:
    emp_id = (form.get("id") or [""])[0].strip()
    name = (form.get("name") or [""])[0].strip()
    if not name:
        raise ValueError("name is required")
    if not emp_id:
        emp_id = "emp-" + re.sub(r"[^a-z0-9]+", "-", name.lower())[:24].strip("-")
    values = {
        "id": emp_id, "name": name,
        "username": (form.get("username") or [""])[0].strip() or None,
        "display_name": (form.get("display_name") or [""])[0].strip() or None,
        "phone": (form.get("phone") or [""])[0].strip() or None,
        "role": (form.get("role") or [""])[0].strip() or None,
        "active": 1 if form.get("active") else 1,
    }
    conn.execute("INSERT INTO employees(id, name, username, display_name, phone, role, active, created_at) "
                 "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
                 "username=excluded.username, display_name=excluded.display_name, phone=excluded.phone, "
                 "role=excluded.role, active=excluded.active",
                 (values["id"], values["name"], values["username"], values["display_name"],
                  values["phone"], values["role"], values["active"], db.now()))
    db.audit(conn, actor, "employee.save", emp_id, name)
    return emp_id


def assign_target(conn, target_id: str, employee_ids: list[str], actor: str = "user") -> None:
    conn.execute("UPDATE targets SET employees=? WHERE id=?", (db.as_json(employee_ids), target_id))
    db.audit(conn, actor, "target.assign", target_id, ",".join(employee_ids))

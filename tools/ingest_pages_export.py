#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ingest the REAL posts from the pages dashboard data.js into the QC backend.

Reads a JSON export of the pages dashboard (pages, posts, captions, permalinks,
publish time, duration) and loads it into the QC database. The export itself is
NOT part of this repository: pass its path as the first argument. Coverage is
recorded per page and day so an uncollected figure reads "غير متاح" instead of
zero.
"""

import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "qcapp"))

import db
import engine

DB = os.environ.get("QC_DB", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "qcapp", "qc.db"))
DATA = sys.argv[1] if len(sys.argv) > 1 else "data.js"
DAY = sys.argv[2] if len(sys.argv) > 2 else "2026-12-10"
LONG_S = 90


def load(path: str) -> dict:
    raw = open(path, encoding="utf-8").read()
    return json.loads(raw[raw.index("{"):raw.rindex("}") + 1])


def post_id(perm: str) -> str:
    return "fb-" + hashlib.sha1(perm.encode()).hexdigest()[:12]


def main():
    data = load(DATA)
    conn = db.init(DB)
    ts = db.now()
    made_posts = 0
    per_page = {}
    for page in data["pages"]:
        pid = "fb-" + page["id"]
        existing = conn.execute("SELECT employees FROM targets WHERE id=?", (pid,)).fetchone()
        keep = existing["employees"] if existing else json.dumps(
            [])
        conn.execute(
            "INSERT INTO targets(id, platform, name, aliases, external_ref, employees, created_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
            "external_ref=excluded.external_ref",
            (pid, "facebook", page["name"], json.dumps([page["name"]], ensure_ascii=False),
             page.get("url"), keep, ts))
        day_posts = []
        for p in page.get("posts") or []:
            iso = p.get("iso")
            if not iso or not iso.startswith(DAY):
                continue
            dur = p.get("duration_s")
            if p.get("type") in ("video", "reel"):
                ptype = "short" if (dur is not None and dur < LONG_S) else "long"
            else:
                ptype = "post"
            iid = post_id(p.get("perm") or iso)
            conn.execute(
                "INSERT OR REPLACE INTO posts(id, target_id, platform, post_type, caption, published_at, "
                "duration_s, url, collected_at, complete, source, raw_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (iid, pid, "facebook", ptype, p.get("caption"), iso, dur, p.get("perm"),
                 ts, 0 if p.get("truncated") else 1, "data.js (real scrape)", db.as_json(p)))
            made_posts += 1
            day_posts.append(iid)
        complete = bool(day_posts) and not any(
            p.get("truncated") for p in (page.get("posts") or []) if (p.get("iso") or "").startswith(DAY))
        if day_posts:
            engine.record_coverage(conn, pid, DAY, complete, "data.js (real scrape)")
        per_page[page["name"]] = {"posts_on_day": len(day_posts), "coverage": bool(day_posts),
                                  "complete": complete}
    conn.commit()
    print(json.dumps({"day": DAY, "posts_ingested": made_posts, "pages": per_page},
                     ensure_ascii=False, indent=2))
    conn.close()


if __name__ == "__main__":
    main()

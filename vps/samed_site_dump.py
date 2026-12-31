#!/usr/bin/env python3
"""Create a complete, read-only offline dump of all accessible student sections, courses, routes, and BBB metadata on samed.isfahan.iau.ir."""
from __future__ import annotations

import datetime
import hashlib
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

import jdatetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from archive_samed import SamedClient, load_env, safe_name, format_course_folder, jalali_stamp

BASE = "https://samed.isfahan.iau.ir"
DUMP_ROOT = Path("/var/lib/samed-recorder/site_dump")
ARCHIVE_ROOT = Path("/var/lib/samed-recorder/archive")
TZ_IR = datetime.timezone(datetime.timedelta(hours=3, minutes=30))

# Routes strictly within the authenticated student's own authorized scope (read-only GET only)
PORTAL_ROUTES = [
    ("site_home", f"{BASE}/"),
    ("my_dashboard", f"{BASE}/my/"),
    ("my_courses", f"{BASE}/my/courses.php"),
    ("course_catalog", f"{BASE}/course/index.php"),
    ("calendar_month", f"{BASE}/calendar/view.php?view=month"),
    ("calendar_upcoming", f"{BASE}/calendar/view.php?view=upcoming"),
    ("calendar_day", f"{BASE}/calendar/view.php?view=day"),
    ("calendar_export", f"{BASE}/calendar/export.php"),
    ("calendar_subscriptions", f"{BASE}/calendar/managesubscriptions.php"),
    ("user_profile", f"{BASE}/user/profile.php"),
    ("user_preferences", f"{BASE}/user/preferences.php"),
    ("user_files", f"{BASE}/user/files.php"),
    ("grades_overview", f"{BASE}/grade/report/overview/index.php"),
    ("badges_mybadges", f"{BASE}/badges/mybadges.php"),
    ("notifications", f"{BASE}/message/output/popup/notifications.php"),
    ("messages", f"{BASE}/message/index.php"),
    ("competencies", f"{BASE}/admin/tool/lp/plans.php"),
]

# Never touch mutating endpoints, logout, quiz attempt starts, or delete/enrol actions
DENY_PATH_PATTERNS = re.compile(
    r"(logout\.php|startattempt|processattempt|delete|enrol|unenrol|edit\.php|post\.php|action=join|action=delete|action=publish|action=unpublish|action=protect|action=unprotect)",
    re.I,
)


def strip_html_text(raw: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    s = re.sub(r"<(br|p|div|li|tr|h[1-6])[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    lines = [re.sub(r"[ \t]+", " ", html.unescape(l)).strip() for l in s.splitlines()]
    return "\n".join(l for l in lines if l)


def save_page(client: SamedClient, url: str, dest_dir: Path, slug: str) -> dict[str, Any]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    rec: dict[str, Any] = {"slug": slug, "url": url, "status": "ok"}
    try:
        final_url, body_b, hdrs = client.request(url, timeout=30)
        if "/login/index.php" in final_url:
            client.login()
            final_url, body_b, hdrs = client.request(url, timeout=30)
        ctype = hdrs.get("Content-Type") or hdrs.get("content-type") or ""
        rec["final_url"] = final_url
        rec["content_type"] = ctype
        rec["size"] = len(body_b)
        if "text/html" in ctype or not ctype:
            text = body_b.decode("utf-8", errors="replace")
            (dest_dir / f"{slug}.html").write_text(text, encoding="utf-8")
            (dest_dir / f"{slug}.txt").write_text(strip_html_text(text), encoding="utf-8")
            tm = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
            rec["title"] = strip_html_text(tm.group(1)) if tm else ""
            # Collect internal links for sitemap discovery
            links = []
            for href in dict.fromkeys(re.findall(r'href="(https?://samed\.isfahan\.iau\.ir/[^"#]*)"', text, re.I)):
                u = html.unescape(href)
                if not DENY_PATH_PATTERNS.search(u):
                    links.append(u)
            rec["discovered_links"] = links[:100]
        else:
            ext = Path(urllib.parse.urlparse(final_url).path).suffix or ".bin"
            (dest_dir / f"{slug}{ext}").write_bytes(body_b)
    except Exception as e:
        rec["status"] = "error"
        rec["error"] = str(e)
    return rec


def extract_mod_links(course_html: str) -> list[dict[str, str]]:
    items = []
    seen = set()
    for m in re.finditer(r'<a[^>]+href="(https?://[^"]*?/mod/([^/]+)/view\.php\?id=(\d+)[^"]*)"[^>]*>(.*?)</a>', course_html, re.S | re.I):
        href, modtype, cmid, inner = m.group(1), m.group(2), m.group(3), m.group(4)
        key = (modtype, cmid)
        if key in seen:
            continue
        seen.add(key)
        label = strip_html_text(inner).replace("\n", " ")
        items.append({"mod": modtype, "cmid": cmid, "name": label, "url": html.unescape(href)})
    return items


def dump_site() -> None:
    env = load_env()
    if DUMP_ROOT.exists():
        shutil.rmtree(DUMP_ROOT)
    DUMP_ROOT.mkdir(parents=True, exist_ok=True)
    now_ir = datetime.datetime.now(tz=TZ_IR)
    dump_meta: dict[str, Any] = {
        "site": BASE,
        "generated_at_irst": now_ir.isoformat(),
        "generated_at_jalali": jdatetime.datetime.fromgregorian(datetime=now_ir).strftime("%Y-%m-%d %H:%M:%S"),
        "portal_pages": [],
        "ajax_snapshots": {},
        "courses": [],
        "recordings": [],
        "all_discovered_paths": [],
    }
    discovered_paths: set[str] = set()

    client = SamedClient(env["SAMED_USER"], env["SAMED_PASS"])
    client.login()

    # 1. Dump core portal routes
    pages_dir = DUMP_ROOT / "portal"
    for slug, url in PORTAL_ROUTES:
        print(f"[DUMP PORTAL] {slug} -> {url}", flush=True)
        info = save_page(client, url, pages_dir, slug)
        dump_meta["portal_pages"].append({k: v for k, v in info.items() if k != "discovered_links"})
        for u in info.get("discovered_links", []):
            discovered_paths.add(urllib.parse.urlparse(u).path)
        time.sleep(0.25)

    # 2. Dump read-only Moodle AJAX JSON endpoints + comprehensive academic calendar sweep
    ajax_dir = DUMP_ROOT / "ajax_json"
    ajax_dir.mkdir(exist_ok=True)
    cal_dir = DUMP_ROOT / "calendar"
    cal_dir.mkdir(exist_ok=True)

    ajax_queries = [
        ("enrolled_courses_all", "core_course_get_enrolled_courses_by_timeline_classification", {"offset": 0, "limit": 100, "classification": "all", "sort": "fullname"}),
        ("enrolled_courses_inprogress", "core_course_get_enrolled_courses_by_timeline_classification", {"offset": 0, "limit": 100, "classification": "inprogress", "sort": "fullname"}),
        ("enrolled_courses_past", "core_course_get_enrolled_courses_by_timeline_classification", {"offset": 0, "limit": 100, "classification": "past", "sort": "fullname"}),
        ("calendar_action_events", "core_calendar_get_action_events_by_timesort", {"limitnum": 100}),
        ("calendar_upcoming_view", "core_calendar_get_calendar_upcoming_view", {}),
    ]
    courses: list[dict[str, Any]] = []
    collected_events: dict[str, dict[str, Any]] = {}

    def harvest_events(obj: Any, source_tag: str) -> None:
        if isinstance(obj, dict):
            if "events" in obj and isinstance(obj["events"], list):
                for ev in obj["events"]:
                    if isinstance(ev, dict):
                        eid = str(ev.get("id") or f"{source_tag}_{ev.get('name','')}_{ev.get('timestart','')}")
                        if eid not in collected_events:
                            collected_events[eid] = {
                                "id": ev.get("id"),
                                "name": ev.get("name", ""),
                                "description": strip_html_text(str(ev.get("description", ""))),
                                "eventtype": ev.get("eventtype", ""),
                                "timestart": ev.get("timestart"),
                                "timeduration": ev.get("timeduration"),
                                "formattedtime": strip_html_text(str(ev.get("formattedtime", ""))),
                                "course": (ev.get("course") or {}).get("fullname", ""),
                                "course_id": (ev.get("course") or {}).get("id"),
                                "url": ev.get("url", ""),
                                "source": source_tag,
                            }
            for v in obj.values():
                harvest_events(v, source_tag)
        elif isinstance(obj, list):
            for it in obj:
                harvest_events(it, source_tag)

    for name, method, args in ajax_queries:
        try:
            data = client.ajax(method, args)
            (ajax_dir / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            dump_meta["ajax_snapshots"][name] = "ok"
            if name == "enrolled_courses_all":
                courses = data.get("courses", [])
            if "calendar" in name:
                harvest_events(data, name)
        except Exception as e:
            dump_meta["ajax_snapshots"][name] = f"error: {e}"
        time.sleep(0.2)

    # Sweep global monthly calendar across the full academic year (2026-09 .. 2027-06)
    cal_months = [
        (2026, 9), (2026, 10), (2026, 11), (2026, 12),
        (2027, 1), (2027, 2), (2027, 3), (2027, 4), (2027, 5), (2027, 6),
    ]
    cal_summary_months: list[dict[str, Any]] = []
    for yr, mo in cal_months:
        slug = f"month_{yr:04d}_{mo:02d}"
        try:
            mdata = client.ajax("core_calendar_get_calendar_monthly_view", {"year": yr, "month": mo})
            (cal_dir / f"{slug}.json").write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
            harvest_events(mdata, slug)
            ev_cnt = sum(len(day.get("events", [])) for w in mdata.get("weeks", []) for day in w.get("days", []))
            cal_summary_months.append({"year": yr, "month": mo, "period": mdata.get("periodname", slug), "events_count": ev_cnt})
        except Exception as e:
            cal_summary_months.append({"year": yr, "month": mo, "error": str(e)})
        time.sleep(0.15)

    # 3. Crawl every course & all subdirectories/activities
    courses_dir = DUMP_ROOT / "courses"
    courses_dir.mkdir(exist_ok=True)
    for c in courses:
        cid = c["id"]
        cfolder_name = f"{cid}_{format_course_folder(c['fullname'])}"
        cdir = courses_dir / cfolder_name
        cdir.mkdir(parents=True, exist_ok=True)
        print(f"[DUMP COURSE] [{cid}] {c['fullname']}", flush=True)

        c_record: dict[str, Any] = {
            "id": cid,
            "fullname": c["fullname"],
            "shortname": c.get("shortname", ""),
            "url": c["viewurl"],
            "folder": cfolder_name,
            "activities": [],
            "bbb_rooms": [],
            "forums": [],
            "inline_files": [],
        }
        (cdir / "course_meta.json").write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding="utf-8")

        # Main course page
        cpage = save_page(client, c["viewurl"], cdir, "course_page")
        for u in cpage.get("discovered_links", []):
            discovered_paths.add(urllib.parse.urlparse(u).path)

        # Course grade / participants / calendar pages (read-only)
        save_page(client, f"{BASE}/grade/report/user/index.php?id={cid}", cdir / "sections", "grades_user")
        save_page(client, f"{BASE}/course/resources.php?id={cid}", cdir / "sections", "resources_index")
        save_page(client, f"{BASE}/calendar/view.php?view=month&course={cid}", cdir / "sections", "calendar_month")
        save_page(client, f"{BASE}/calendar/view.php?view=upcoming&course={cid}", cdir / "sections", "calendar_upcoming")
        try:
            cm_data = client.ajax("core_calendar_get_calendar_monthly_view", {"year": now_ir.year, "month": now_ir.month, "courseid": cid})
            (cdir / "sections" / "calendar_month.json").write_text(json.dumps(cm_data, ensure_ascii=False, indent=2), encoding="utf-8")
            harvest_events(cm_data, f"course_{cid}")
        except Exception:
            pass
        try:
            cu_data = client.ajax("core_calendar_get_calendar_upcoming_view", {"courseid": cid})
            (cdir / "sections" / "calendar_upcoming.json").write_text(json.dumps(cu_data, ensure_ascii=False, indent=2), encoding="utf-8")
            harvest_events(cu_data, f"course_{cid}_upcoming")
        except Exception:
            pass

        c_html_path = cdir / "course_page.html"
        c_html = c_html_path.read_text(encoding="utf-8", errors="replace") if c_html_path.exists() else ""
        # Record inline pluginfiles (skip theme/admin logos)
        for u in dict.fromkeys(re.findall(r'https?://[^"\'\s<>]*pluginfile\.php[^"\'\s<>]*', c_html, re.I)):
            if "core_admin" not in u and "user/icon" not in u and "theme/image" not in u:
                c_record["inline_files"].append(html.unescape(u))

        acts = extract_mod_links(c_html)
        acts_dir = cdir / "activities"
        for a in acts:
            mod, cmid, url = a["mod"], a["cmid"], a["url"]
            slug = f"{mod}_{cmid}"
            time.sleep(0.15)
            # Save activity landing page (safe read-only; never click quiz attempt or join!)
            ainfo = save_page(client, url, acts_dir, slug)
            a_entry = dict(a)
            a_entry["dump_file"] = f"activities/{slug}.html"
            a_entry["title"] = ainfo.get("title", "")
            for u in ainfo.get("discovered_links", []):
                discovered_paths.add(urllib.parse.urlparse(u).path)

            ah_path = acts_dir / f"{slug}.html"
            ah = ah_path.read_text(encoding="utf-8", errors="replace") if ah_path.exists() else ""

            # Forum: dump all discussions & posts
            if mod == "forum":
                discs = []
                for du, dn in dict.fromkeys(re.findall(r'href="(https://samed\.isfahan\.iau\.ir/mod/forum/discuss\.php\?d=\d+[^"]*)"[^>]*>(.*?)</a>', ah, re.S | re.I)):
                    d_url = html.unescape(du)
                    d_id = re.search(r"d=(\d+)", d_url)
                    d_slug = f"forum_{cmid}_disc_{d_id.group(1) if d_id else 'x'}"
                    d_info = save_page(client, d_url, acts_dir / "discussions", d_slug)
                    discs.append({"url": d_url, "title": strip_html_text(dn), "dump_file": f"activities/discussions/{d_slug}.html"})
                c_record["forums"].append({"cmid": cmid, "name": a["name"], "discussions": discs})

            # BBB room: dump meeting_info + get_recordings + every recording's metadata/notes/slides text/chat/tldraw!
            elif mod == "bigbluebuttonbn":
                bm = re.search(r'data-bbb-id="(\d+)"|data-bbbid="(\d+)"', ah)
                if bm:
                    bbbid = int(bm.group(1) or bm.group(2))
                    bdir = cdir / "bbb" / f"bbbid_{bbbid}"
                    bdir.mkdir(parents=True, exist_ok=True)
                    mi = client.ajax("mod_bigbluebuttonbn_meeting_info", {"bigbluebuttonbnid": bbbid, "groupid": 0, "updatecache": True})
                    gr = client.ajax("mod_bigbluebuttonbn_get_recordings", {"bigbluebuttonbnid": bbbid, "tools": "protect,unprotect,publish,unpublish,delete", "groupid": 0})
                    (bdir / "meeting_info.json").write_text(json.dumps(mi, ensure_ascii=False, indent=2), encoding="utf-8")
                    (bdir / "get_recordings.json").write_text(json.dumps(gr, ensure_ascii=False, indent=2), encoding="utf-8")

                    rows_raw = gr.get("tabledata", {}).get("data", "[]")
                    rows = json.loads(rows_raw) if isinstance(rows_raw, str) else rows_raw
                    rec_summaries = []
                    for r in rows:
                        m_href = re.search(r'href="([^"]+)"', r.get("playback", ""))
                        m_rid = re.search(r'data-recordingid="(\d+)"', r.get("playback", ""))
                        if not m_href:
                            continue
                        purl = html.unescape(m_href.group(1))
                        rid = m_rid.group(1) if m_rid else str(r.get("date", ""))
                        date_ms = r.get("date", 0)
                        jstamp = jalali_stamp(date_ms)
                        rdir = bdir / f"rec_{jstamp}_rid{rid}"
                        rdir.mkdir(parents=True, exist_ok=True)
                        print(f"  [DUMP REC] rid={rid} ({jstamp}, {r.get('duration')}m)", flush=True)
                        r_meta: dict[str, Any] = {
                            "course_id": cid,
                            "course_name": c["fullname"],
                            "bbbid": bbbid,
                            "rid": rid,
                            "date_ms": date_ms,
                            "jalali_stamp": jstamp,
                            "duration_min": r.get("duration", 0),
                            "play_url": purl,
                            "raw_files": [],
                        }
                        try:
                            furl, _, _ = client.request(purl, timeout=30)
                            if "/login/index.php" in furl:
                                client.login()
                                furl, _, _ = client.request(purl, timeout=30)
                            mm = re.search(r"^(https?://[^/]+)/playback/presentation/[\d\.]+/([a-zA-Z0-9\-]+)", furl)
                            if mm:
                                origin, mid = mm.group(1), mm.group(2)
                                base_rec = f"{origin}/presentation/{mid}"
                                r_meta["final_url"] = furl
                                r_meta["meeting_id"] = mid
                                for fn in ["metadata.xml", "shapes.svg", "slides_new.xml", "tldraw.json", "panzooms.xml", "deskshare.xml", "presentation_text.json", "captions.json", "cursor.xml"]:
                                    if client.download_file(f"{base_rec}/{fn}", rdir / fn, timeout=30):
                                        r_meta["raw_files"].append(fn)
                                # Also extract readable slide text + chat text into notes_text.txt
                                notes_parts = []
                                ptxt_path = rdir / "presentation_text.json"
                                if ptxt_path.exists():
                                    try:
                                        ptxt = json.loads(ptxt_path.read_text(encoding="utf-8", errors="replace"))
                                        if isinstance(ptxt, dict):
                                            notes_parts.append("=== SLIDE TEXT ===")
                                            for pid, pages in ptxt.items():
                                                if isinstance(pages, dict):
                                                    for pg, content in pages.items():
                                                        txt_clean = str(content).strip()
                                                        if txt_clean:
                                                            notes_parts.append(f"\n--- {pid} / {pg} ---\n{txt_clean}")
                                    except Exception:
                                        pass
                                sn_path = rdir / "slides_new.xml"
                                if sn_path.exists():
                                    try:
                                        from bbb_renderer import parse_chat_transcript
                                        chats = parse_chat_transcript(sn_path)
                                        if chats:
                                            notes_parts.append("\n\n=== CHAT TRANSCRIPT ===")
                                            for ch in chats:
                                                notes_parts.append(f"[{ch['time']}] {ch['name']} ({ch['role']}): {ch['text']}")
                                    except Exception:
                                        pass
                                # Extract text shapes written by professor on whiteboard in tldraw.json
                                td_path = rdir / "tldraw.json"
                                if td_path.exists():
                                    try:
                                        td = json.loads(td_path.read_text(encoding="utf-8", errors="replace"))
                                        wb_texts: dict[str, str] = {}
                                        for k, v in td.items():
                                            if k == "bbb_version" or not isinstance(v, dict):
                                                continue
                                            for sh in v.get("shapes", []):
                                                if float(sh.get("undo", -1)) != -1:
                                                    continue
                                                sd = sh.get("shape_data") or {}
                                                if sd.get("type") in ("text", "geo", "note"):
                                                    tval = str((sd.get("props") or {}).get("text", "")).strip()
                                                    if tval:
                                                        wb_texts[sd.get("id", "")] = f"[{sd.get('parentId','')}] {tval}"
                                        if wb_texts:
                                            notes_parts.append("\n\n=== WHITEBOARD TYPED NOTES (tldraw) ===")
                                            notes_parts.extend(wb_texts.values())
                                    except Exception:
                                        pass
                                if notes_parts:
                                    (rdir / "notes_text.txt").write_text("\n".join(notes_parts) + "\n", encoding="utf-8")
                                    r_meta["raw_files"].append("notes_text.txt")
                        except Exception as e:
                            r_meta["error"] = str(e)
                        (rdir / "recording_meta.json").write_text(json.dumps(r_meta, ensure_ascii=False, indent=2), encoding="utf-8")
                        rec_summaries.append(r_meta)
                        dump_meta["recordings"].append(r_meta)
                    c_record["bbb_rooms"].append({"cmid": cmid, "bbbid": bbbid, "recordings_count": len(rec_summaries), "recordings": rec_summaries})

            c_record["activities"].append(a_entry)
        dump_meta["courses"].append(c_record)

    # 4. Save dedicated calendar summary + events + inventory of VPS archive & live recordings
    events_list = sorted(collected_events.values(), key=lambda x: (x.get("timestart") or 0, x.get("name", "")))
    (cal_dir / "calendar_events.json").write_text(json.dumps(events_list, ensure_ascii=False, indent=2), encoding="utf-8")
    cal_md = [
        "# تقویم درسی و رویدادهای سامانه سامد",
        "",
        f"- **زمان تهیه (ایران):** `{dump_meta['generated_at_jalali']}`",
        f"- **مجموع رویدادهای کشف‌شده در کل سال تحصیلی (2026-09 تا 2027-06):** **{len(events_list)}**",
        "",
        "## وضعیت ماه‌های بررسی‌شده",
        "",
    ]
    for m_info in cal_summary_months:
        if "error" in m_info:
            cal_md.append(f"- `{m_info['year']}-{m_info['month']:02d}`: خطا ({m_info['error']})")
        else:
            cal_md.append(f"- **{m_info['period']}** (`{m_info['year']}-{m_info['month']:02d}`): `{m_info['events_count']}` رویداد")
    cal_md.extend(["", "## فهرست رویدادها", ""])
    if events_list:
        for ev in events_list:
            cal_md.append(f"- **{ev['name']}** | درس: {ev.get('course') or 'عمومی'} | زمان: {ev.get('formattedtime') or ev.get('timestart')} | نوع: `{ev.get('eventtype')}`")
    else:
        cal_md.append("_در این لحظه هیچ رویدادی در تقویم مودل سامد برای ماه‌های ۱۴۰۵–۱۴۰۶ ثبت نشده است._")
    # Include weekly class schedule snapshot (from /opt/samed-recorder/schedule.json)
    sched_path = Path("/opt/samed-recorder/schedule.json")
    if sched_path.exists():
        shutil.copy2(sched_path, cal_dir / "weekly_schedule.json")
        sched = json.loads(sched_path.read_text(encoding="utf-8"))
        cal_md.extend(["", "## برنامه هفتگی کلاس‌ها (تنظیم‌شده روی پایشگر خودکار)", "", "| روز | ساعت | درس | استاد | کد اتاق BBB |", "|---|---|---|---|---|"])
        for cl in sched.get("classes", []):
            cal_md.append(f"| {cl.get('weekday_fa','')} | {cl.get('start','')}-{cl.get('end','')} | {cl.get('name','')} | {cl.get('teacher','')} | `{cl.get('bbbid','')}` |")
    (cal_dir / "calendar_summary.md").write_text("\n".join(cal_md) + "\n", encoding="utf-8")

    dump_meta["calendar"] = {"months_checked": cal_summary_months, "events_count": len(events_list)}
    # Snapshot local live recordings & archived folders
    live_root = Path("/var/lib/samed-recorder/live")
    live_inv = []
    if live_root.exists():
        for mp4 in sorted(live_root.rglob("*.mp4")):
            live_inv.append({"rel": str(mp4.relative_to(live_root)), "size": mp4.stat().st_size})
    dump_meta["live_recordings"] = live_inv

    dump_meta["all_discovered_paths"] = sorted(discovered_paths)
    (DUMP_ROOT / "sitemap.json").write_text(json.dumps(dump_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # 5. Build readable directory_tree.md
    tree_lines = [
        "# دامپ کامل سامانه سامد (samed.isfahan.iau.ir)",
        "",
        f"- **زمان تهیه دامپ (ایران):** `{dump_meta['generated_at_jalali']}` (`{dump_meta['generated_at_irst']}`)",
        f"- **تعداد دروس ثبت‌نام‌شده:** {len(dump_meta['courses'])}",
        f"- **تعداد جلسات ضبط‌شده:** {len(dump_meta['recordings'])}",
        f"- **تعداد مسیرهای کشف‌شده سایت:** {len(dump_meta['all_discovered_paths'])}",
        "",
        "## دروس و جلسات ضبط‌شده",
        "",
    ]
    for c in dump_meta["courses"]:
        tree_lines.append(f"### [{c['id']}] {c['fullname']}")
        tree_lines.append(f"- مسیر دامپ: `courses/{c['folder']}/`")
        tree_lines.append(f"- لینک: {c['url']}")
        tree_lines.append(f"- فعالیت‌ها: {len(c['activities'])}")
        for br in c["bbb_rooms"]:
            tree_lines.append(f"- اتاق بیگ‌بلوباتن (`bbbid={br['bbbid']}`): **{br['recordings_count']}** جلسه ضبط‌شده")
            for rm in br["recordings"]:
                tree_lines.append(f"  - `{rm['jalali_stamp']}` | {rm['duration_min']} min | `rid={rm['rid']}` | فایل‌های متادیتا/نوت: `{', '.join(rm['raw_files'])}`")
        if c["inline_files"]:
            tree_lines.append(f"- فایل‌های داخل صفحه درس: {len(c['inline_files'])}")
        tree_lines.append("")
    tree_lines.append("## مسیرها و دایرکتوری‌های کشف‌شده سایت")
    tree_lines.append("")
    for p in dump_meta["all_discovered_paths"]:
        tree_lines.append(f"- `{p}`")
    (DUMP_ROOT / "directory_tree.md").write_text("\n".join(tree_lines) + "\n", encoding="utf-8")

    # 6. Build offline RTL browsable INDEX.html
    html_parts = [
        '<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">',
        "<title>دامپ کامل سامانه سامد — دانشگاه آزاد اصفهان</title>",
        "<style>body{font-family:Tahoma,'Noto Sans Arabic',sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;background:#f7f9fc;color:#1b2430;line-height:1.7}h1,h2,h3{color:#0f3d6e}.card{background:#fff;border:1px solid #d9e2ec;border-radius:10px;padding:16px 20px;margin:14px 0;box-shadow:0 1px 3px rgba(0,0,0,.04)}a{color:#1565c0;text-decoration:none}a:hover{text-decoration:underline}table{width:100%;border-collapse:collapse;margin-top:8px}th,td{border:1px solid #d9e2ec;padding:8px;text-align:right;font-size:13px}th{background:#eef3f8}code{background:#eef3f8;padding:1px 5px;border-radius:4px;direction:ltr;display:inline-block}</style></head><body>",
        f"<h1>دامپ کامل سامانه سامد (دانشگاه آزاد اصفهان)</h1>",
        f"<div class='card'><b>زمان تهیه:</b> {dump_meta['generated_at_jalali']} | <b>دروس:</b> {len(dump_meta['courses'])} | <b>جلسات ضبط‌شده:</b> {len(dump_meta['recordings'])} | <b>رویدادهای تقویم:</b> {len(events_list)} | <b>مسیرهای سایت:</b> {len(dump_meta['all_discovered_paths'])}<br><a href='sitemap.json'>sitemap.json</a> · <a href='directory_tree.md'>directory_tree.md</a> · <a href='calendar/calendar_summary.md'>تقویم درسی (calendar_summary.md)</a> · <a href='calendar/calendar_events.json'>calendar_events.json</a></div>",
        "<h2>تقویم و برنامه درسی</h2><div class='card'><ul>",
        "<li><a href='portal/calendar_month.html'>تقویم ماهانه (calendar_month)</a></li>",
        "<li><a href='portal/calendar_upcoming.html'>رویدادهای پیش‌رو (calendar_upcoming)</a></li>",
        "<li><a href='portal/calendar_day.html'>نمای روزانه (calendar_day)</a></li>",
        "<li><a href='portal/calendar_subscriptions.html'>مدیریت اشتراک‌های تقویم</a></li>",
        "<li><a href='calendar/calendar_summary.md'>خلاصه تقویم سال تحصیلی و برنامه هفتگی</a></li>",
        "</ul></div>",
        "<h2>صفحات اصلی سامانه</h2><div class='card'><ul>",
    ]
    for pp in dump_meta["portal_pages"]:
        html_parts.append(f"<li><a href='portal/{pp['slug']}.html'>{html.escape(pp['slug'])}</a> — {html.escape(pp.get('title',''))} (<code>{html.escape(pp['url'])}</code>)</li>")
    html_parts.append("</ul></div><h2>دروس و جلسات</h2>")
    for c in dump_meta["courses"]:
        html_parts.append(f"<div class='card'><h3>[{c['id']}] {html.escape(c['fullname'])}</h3>")
        html_parts.append(f"<p><a href='courses/{c['folder']}/course_page.html'>صفحه درس</a> · <a href='courses/{c['folder']}/sections/grades_user.html'>نمرات</a> · <a href='courses/{c['folder']}/sections/resources_index.html'>منابع</a></p>")
        for br in c["bbb_rooms"]:
            if br["recordings"]:
                html_parts.append("<table><tr><th>تاریخ (شمسی)</th><th>مدت</th><th>RID</th><th>متادیتا / نوت‌ها</th></tr>")
                for rm in br["recordings"]:
                    rbase = f"courses/{c['folder']}/bbb/bbbid_{br['bbbid']}/rec_{rm['jalali_stamp']}_rid{rm['rid']}"
                    links = " · ".join(f"<a href='{rbase}/{fn}'>{fn}</a>" for fn in rm["raw_files"])
                    html_parts.append(f"<tr><td>{rm['jalali_stamp']}</td><td>{rm['duration_min']} دقیقه</td><td><code>{rm['rid']}</code></td><td>{links}</td></tr>")
                html_parts.append("</table>")
        html_parts.append("</div>")
    html_parts.append("<h2>تمام مسیرهای کشف‌شده در سایت</h2><div class='card'><ul>")
    for p in dump_meta["all_discovered_paths"]:
        html_parts.append(f"<li><code>{html.escape(p)}</code></li>")
    html_parts.append("</ul></div></body></html>")
    (DUMP_ROOT / "INDEX.html").write_text("\n".join(html_parts), encoding="utf-8")

    # 7. Pack into a single archive tar.gz for easy download & Google Drive upload
    tar_path = Path("/var/lib/samed-recorder/samed_site_dump.tar.gz")
    if tar_path.exists():
        tar_path.unlink()
    shutil.make_archive(str(tar_path).removesuffix(".tar.gz"), "gztar", root_dir=str(DUMP_ROOT.parent), base_dir=DUMP_ROOT.name)
    print(f"[DUMP COMPLETE] {DUMP_ROOT} -> {tar_path} ({tar_path.stat().st_size/1e6:.2f} MB)", flush=True)


if __name__ == "__main__":
    dump_site()

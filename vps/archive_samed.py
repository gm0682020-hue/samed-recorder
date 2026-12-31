#!/usr/bin/env python3
"""Download and package all Samed (Moodle/BigBlueButton 3.0) course handouts and recorded sessions."""
from __future__ import annotations

import argparse
import datetime
import html
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import img2pdf
import jdatetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bbb_renderer import (
    active_shapes_at,
    get_media_duration,
    has_real_webcam_video,
    load_tldraw_events,
    parse_chat_transcript,
    parse_deskshare_events,
    parse_slide_timeline,
    render_annotated_slide_png,
)

BASE = "https://samed.isfahan.iau.ir"
ENV_PATH = Path("/opt/samed-recorder/.env")
DEFAULT_ARCHIVE_ROOT = Path("/var/lib/samed-recorder/archive")
DEFAULT_WORK_ROOT = Path("/var/lib/samed-recorder/work")
STATE_PATH = Path("/var/lib/samed-recorder/state.json")
TZ_IR = datetime.timezone(datetime.timedelta(hours=3, minutes=30))


def load_env(path: Path = ENV_PATH) -> dict[str, str]:
    env = dict(os.environ)
    if path.exists():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def safe_name(name: str, max_len: int = 80) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f\u200f\u200e]+', " ", name)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len].strip(" .") or "untitled"


def jalali_stamp(date_ms: int | float) -> str:
    dt = datetime.datetime.fromtimestamp(date_ms / 1000.0, tz=TZ_IR)
    jdt = jdatetime.datetime.fromgregorian(datetime=dt)
    return jdt.strftime("%Y-%m-%d_%H-%M")


def format_course_folder(fullname: str) -> str:
    # Clean trailing numeric course code like (9962781672) while keeping section if duplicate-prone
    s = re.sub(r"\s*\(\d{10}\)\s*$", "", fullname.strip())
    return safe_name(s)


class SamedClient:
    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.opener.addheaders = [
            ("User-Agent", "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0")
        ]
        self.sesskey: str = ""

    def request(self, url: str, data: bytes | None = None, headers: dict[str, str] | None = None, timeout: int = 60) -> tuple[str, bytes, dict[str, str]]:
        req = urllib.request.Request(url, data=data, headers=headers or {})
        with self.opener.open(req, timeout=timeout) as resp:
            return resp.geturl(), resp.read(), dict(resp.headers)

    def download_file(self, url: str, dest: Path, timeout: int = 300) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url)
        try:
            with self.opener.open(req, timeout=timeout) as resp, open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            tmp.replace(dest)
            return True
        except urllib.error.HTTPError as e:
            tmp.unlink(missing_ok=True)
            if e.code == 404:
                return False
            raise
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def login(self) -> None:
        self.cj.clear()
        _, hb, _ = self.request(f"{BASE}/login/index.php", timeout=30)
        m = re.search(r'name="logintoken"\s+value="([^"]+)"', hb.decode("utf-8", "replace"))
        if not m:
            raise RuntimeError("Could not find logintoken on Samed login page")
        payload = urllib.parse.urlencode({
            "anchor": "",
            "logintoken": m.group(1),
            "username": self.username,
            "password": self.password,
        }).encode("utf-8")
        final_url, body, _ = self.request(
            f"{BASE}/login/index.php",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30,
        )
        body_text = body.decode("utf-8", "replace")
        sk = re.search(r'"sesskey":"([^"]+)"', body_text)
        if not sk or "/login/index.php" in final_url:
            raise RuntimeError("Samed login failed — check SAMED_USER / SAMED_PASS")
        self.sesskey = sk.group(1)

    def logout(self) -> bool:
        """Explicitly log out of Moodle so the student can log in manually without session conflict."""
        try:
            if self.sesskey:
                self.request(f"{BASE}/login/logout.php?sesskey={urllib.parse.quote(self.sesskey)}", timeout=15)
        except Exception:
            pass
        finally:
            self.cj.clear()
            self.sesskey = ""
        return True

    def ajax(self, methodname: str, args: dict[str, Any]) -> dict[str, Any]:
        api_url = f"{BASE}/lib/ajax/service.php?sesskey={self.sesskey}&info={methodname}"
        payload = json.dumps([{"index": 0, "methodname": methodname, "args": args}]).encode("utf-8")
        _, resp_b, _ = self.request(api_url, data=payload, headers={"Content-Type": "application/json"}, timeout=30)
        res = json.loads(resp_b.decode("utf-8", "replace"))[0]
        if res.get("error"):
            raise RuntimeError(f"Moodle AJAX {methodname} error: {res.get('exception', res)}")
        return res.get("data", {})

    def get_courses(self) -> list[dict[str, Any]]:
        data = self.ajax("core_course_get_enrolled_courses_by_timeline_classification", {
            "offset": 0, "limit": 100, "classification": "all", "sort": "fullname"
        })
        return data.get("courses", [])

    def get_course_bbb_and_resources(self, course: dict[str, Any]) -> dict[str, Any]:
        _, cb, _ = self.request(course["viewurl"], timeout=30)
        ch = cb.decode("utf-8", "replace")
        bbb_list = []
        resources = []
        seen_mod = set()
        for m in re.finditer(r'<a[^>]+href="(https?://[^"]*?/mod/([^/]+)/view\.php\?id=(\d+)[^"]*)"[^>]*>(.*?)</a>', ch, re.S | re.I):
            href, modtype, cmid, inner = m.group(1), m.group(2), m.group(3), m.group(4)
            if (modtype, cmid) in seen_mod:
                continue
            seen_mod.add((modtype, cmid))
            label = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", inner))).strip()
            if modtype == "bigbluebuttonbn":
                _, bh, _ = self.request(html.unescape(href), timeout=30)
                bh_t = bh.decode("utf-8", "replace")
                bm = re.search(r'data-bbb-id="(\d+)"|data-bbbid="(\d+)"', bh_t)
                if bm:
                    bbbid = int(bm.group(1) or bm.group(2))
                    bbb_list.append({"cmid": int(cmid), "bbbid": bbbid, "name": label, "url": html.unescape(href)})
            elif modtype in ("resource", "folder"):
                resources.append({"mod": modtype, "cmid": int(cmid), "name": label, "url": html.unescape(href)})
        inline_files = []
        for u in dict.fromkeys(re.findall(r'https?://[^"\'\s<>]*pluginfile\.php[^"\'\s<>]*', ch, re.I)):
            if "core_admin" not in u and "user/icon" not in u and "theme/image" not in u:
                inline_files.append(html.unescape(u))
        return {"bbb": bbb_list, "resources": resources, "inline_files": inline_files}

    def get_recordings(self, bbbid: int) -> list[dict[str, Any]]:
        data = self.ajax("mod_bigbluebuttonbn_get_recordings", {
            "bigbluebuttonbnid": bbbid,
            "tools": "protect,unprotect,publish,unpublish,delete",
            "groupid": 0,
        })
        rows_raw = data.get("tabledata", {}).get("data", "[]")
        rows = json.loads(rows_raw) if isinstance(rows_raw, str) else rows_raw
        out = []
        for r in rows:
            m_href = re.search(r'href="([^"]+)"', r.get("playback", ""))
            m_rid = re.search(r'data-recordingid="(\d+)"', r.get("playback", ""))
            if not m_href:
                continue
            out.append({
                "rid": m_rid.group(1) if m_rid else "",
                "play_url": html.unescape(m_href.group(1)),
                "date_ms": r.get("date", 0),
                "duration_min": r.get("duration", 0),
                "recording_name": r.get("recording", ""),
            })
        out.sort(key=lambda x: x["date_ms"])
        return out


def build_keyframes(
    slides: list[dict[str, Any]],
    tldraw_by_slide: dict[tuple[str, str], list[dict[str, Any]]],
    deskshare_events: list[tuple[float, float]],
    total_duration: float,
    debounce_sec: float = 2.5,
) -> list[dict[str, Any]]:
    """Produce ordered timeline segments: slide (+ tldraw state) or deskshare."""
    segments: list[dict[str, Any]] = []

    def is_in_deskshare(t_start: float, t_end: float) -> list[tuple[str, float, float]]:
        if not deskshare_events:
            return [("slide", t_start, t_end)]
        cuts = []
        cur = t_start
        for ds_s, ds_e in deskshare_events:
            if ds_e <= cur or ds_s >= t_end:
                continue
            if ds_s > cur:
                cuts.append(("slide", cur, min(ds_s, t_end)))
            cuts.append(("deskshare", max(cur, ds_s), min(ds_e, t_end)))
            cur = min(ds_e, t_end)
        if cur < t_end:
            cuts.append(("slide", cur, t_end))
        return cuts

    for sl in slides:
        s_in = max(0.0, float(sl["in"]))
        s_out = float(sl["out"]) if float(sl["out"]) > s_in else total_duration
        if total_duration > 0:
            s_out = min(s_out, total_duration)
        if s_out <= s_in + 0.05:
            continue

        if sl["is_deskshare"]:
            segments.append({"kind": "deskshare", "in": s_in, "out": s_out, "slide": sl, "shapes": []})
            continue

        # Also split if deskshare.xml overlaps a slide entry
        sub_ranges = is_in_deskshare(s_in, s_out)
        key = (sl["pres_id"], sl["page_num"])
        evs = tldraw_by_slide.get(key, [])

        for kind, r_in, r_out in sub_ranges:
            if r_out <= r_in + 0.05:
                continue
            if kind == "deskshare":
                segments.append({"kind": "deskshare", "in": r_in, "out": r_out, "slide": sl, "shapes": []})
                continue

            # Collect distinct annotation change points inside [r_in, r_out)
            change_times = []
            for ev in evs:
                ts = float(ev.get("timestamp", 0))
                if r_in < ts < r_out:
                    change_times.append(ts)
                undo = float(ev.get("undo", -1))
                if r_in < undo < r_out:
                    change_times.append(undo)
            change_times.sort()

            # Debounce rapid updates (e.g. typing/dragging) into snapshots
            snaps = [r_in]
            for ts in change_times:
                if ts - snaps[-1] >= debounce_sec:
                    snaps.append(ts)
            # Ensure final state of slide is captured near r_out if there were recent changes
            if change_times and change_times[-1] > snaps[-1] + 0.2:
                snaps.append(min(change_times[-1] + 0.05, r_out - 0.1) if r_out - r_in > 0.3 else change_times[-1])

            for idx, t0 in enumerate(snaps):
                t1 = snaps[idx + 1] if idx + 1 < len(snaps) else r_out
                if t1 <= t0 + 0.05:
                    continue
                # Snapshot shape state at t0 (use t0 + 0.15s? No, use t0 so exact transition; last snap captures end)
                shapes = active_shapes_at(evs, t0)
                segments.append({"kind": "slide", "in": t0, "out": t1, "slide": sl, "shapes": shapes})

    if not segments and total_duration > 0:
        segments.append({"kind": "blank", "in": 0.0, "out": total_duration, "slide": None, "shapes": []})
    elif segments and total_duration > segments[-1]["out"] + 0.5:
        last = dict(segments[-1])
        last["in"] = segments[-1]["out"]
        last["out"] = total_duration
        segments.append(last)
    return segments


def render_session_package(
    client: SamedClient,
    course_name: str,
    rec: dict[str, Any],
    archive_root: Path,
    work_root: Path,
    upload_mode: str = "none",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = env or {}
    rid = rec["rid"] or str(rec["date_ms"])
    jstamp = jalali_stamp(rec["date_ms"])
    folder_course = format_course_folder(course_name)
    folder_session = f"{jstamp}_rid{rid}"
    out_dir = archive_root / folder_course / folder_session
    work_dir = work_root / f"rid_{rid}"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n[START] {folder_course} / {folder_session} ({rec['duration_min']} min)", flush=True)

    # 1. Authenticate recording cookie on playback server (auto re-login once if Moodle single-session expired!)
    final_url, _, _ = client.request(rec["play_url"], timeout=30)
    if "/login/index.php" in final_url:
        print("  [SESSION] Re-logging into Samed...", flush=True)
        client.login()
        final_url, _, _ = client.request(rec["play_url"], timeout=30)
    m = re.search(r"^(https?://[^/]+)/playback/presentation/[\d\.]+/([a-zA-Z0-9\-]+)", final_url)
    if not m:
        raise RuntimeError(f"Unexpected playback redirect URL: {final_url}")
    origin, mid = m.group(1), m.group(2)
    base_rec = f"{origin}/presentation/{mid}"

    # 2. Download metadata + media
    for fn in ["metadata.xml", "shapes.svg", "slides_new.xml", "tldraw.json", "panzooms.xml", "deskshare.xml", "presentation_text.json"]:
        client.download_file(f"{base_rec}/{fn}", work_dir / fn, timeout=60)

    webcams_path = work_dir / "video_webcams.webm"
    if not client.download_file(f"{base_rec}/video/webcams.webm", webcams_path, timeout=600):
        raise RuntimeError(f"webcams.webm not found for rid={rid}")

    deskshare_path = work_dir / "deskshare.webm"
    has_deskshare_file = client.download_file(f"{base_rec}/deskshare/deskshare.webm", deskshare_path, timeout=600)

    duration = get_media_duration(webcams_path)
    print(f"  downloaded webcams ({webcams_path.stat().st_size/1e6:.1f} MB, {duration:.1f}s), deskshare={has_deskshare_file}", flush=True)

    # 3. Parse timeline & download all unique slide SVGs
    slides = parse_slide_timeline(work_dir / "shapes.svg")
    tldraw_by_slide = load_tldraw_events(work_dir / "tldraw.json")
    deskshare_events = parse_deskshare_events(work_dir / "deskshare.xml") if has_deskshare_file else []

    slide_cache: dict[str, Path] = {}
    unique_slides_ordered: list[dict[str, Any]] = []
    seen_href = set()
    for sl in slides:
        href = sl["href"]
        if sl["is_deskshare"] or href in seen_href:
            continue
        seen_href.add(href)
        local_svg = work_dir / "slides_svg" / href.replace("/", "__")
        ok = client.download_file(f"{base_rec}/{href}", local_svg, timeout=60)
        if ok:
            slide_cache[href] = local_svg
            unique_slides_ordered.append(sl)
        else:
            print(f"  WARN missing slide svg: {href}", flush=True)
    print(f"  downloaded {len(slide_cache)} unique slides", flush=True)

    # 4. Save chat transcript + extracted slide/whiteboard notes text
    chat_msgs = parse_chat_transcript(work_dir / "slides_new.xml")
    if chat_msgs:
        chat_lines = [f"[{m['time']}] {m['name']} ({m['role']}): {m['text']}" for m in chat_msgs]
        (out_dir / "chat.txt").write_text("\n".join(chat_lines) + "\n", encoding="utf-8")
    notes_parts = []
    ptxt_path = work_dir / "presentation_text.json"
    if ptxt_path.exists():
        try:
            ptxt = json.loads(ptxt_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(ptxt, dict):
                for pid, pages in ptxt.items():
                    if isinstance(pages, dict):
                        for pg, content in pages.items():
                            tc = str(content).strip()
                            if tc:
                                notes_parts.append(f"--- {pid} / {pg} ---\n{tc}")
        except Exception:
            pass
    if notes_parts:
        (out_dir / "notes_text.txt").write_text("\n\n".join(notes_parts) + "\n", encoding="utf-8")
    if (work_dir / "tldraw.json").exists():
        shutil.copy2(work_dir / "tldraw.json", out_dir / "tldraw_annotations.json")

    # 5. Build slides_annotated.pdf (and slides_clean.pdf when annotations exist)
    clean_pngs: list[Path] = []
    annot_pngs: list[Path] = []
    any_annotations = False
    pdf_dir = work_dir / "pdf_pages"
    pdf_dir.mkdir(exist_ok=True)

    for idx, sl in enumerate(unique_slides_ordered, start=1):
        href = sl["href"]
        svg_path = slide_cache[href]
        key = (sl["pres_id"], sl["page_num"])
        evs = tldraw_by_slide.get(key, [])
        # Final active state across the whole lecture for this slide
        final_shapes = active_shapes_at(evs, max(duration + 10.0, 999999.0)) if evs else []
        if final_shapes:
            any_annotations = True
        p_annot = pdf_dir / f"annot_{idx:03d}.png"
        render_annotated_slide_png(svg_path, sl["width"], sl["height"], final_shapes, p_annot, target_w=1440, target_h=1080, fit_canvas=False)
        annot_pngs.append(p_annot)
        if final_shapes:
            p_clean = pdf_dir / f"clean_{idx:03d}.png"
            render_annotated_slide_png(svg_path, sl["width"], sl["height"], [], p_clean, target_w=1440, target_h=1080, fit_canvas=False)
            clean_pngs.append(p_clean)
        else:
            clean_pngs.append(p_annot)

    if annot_pngs:
        (out_dir / "slides_annotated.pdf").write_bytes(img2pdf.convert([str(p) for p in annot_pngs]))
    if any_annotations and clean_pngs:
        (out_dir / "slides_clean.pdf").write_bytes(img2pdf.convert([str(p) for p in clean_pngs]))
    print(f"  built PDF handouts: annotated={len(annot_pngs)} pages, has_annotations={any_annotations}", flush=True)

    # 6. Check if webcam actually has video (non-blank)
    real_cam = has_real_webcam_video(webcams_path, duration)
    print(f"  has_real_webcam={real_cam}", flush=True)

    # 7. Extract clean voice audio.m4a
    audio_out = out_dir / "audio.m4a"
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(webcams_path), "-vn", "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", "44100", "-movflags", "+faststart", str(audio_out)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    # 8. Build timeline keyframes and encode crisp 1280x720 video.mp4 (FAST single-pass concat!)
    segments = build_keyframes(slides, tldraw_by_slide, deskshare_events, duration, debounce_sec=5.0)
    frames_dir = work_dir / "frames"
    seg_dir = work_dir / "segs"
    frames_dir.mkdir(exist_ok=True)
    seg_dir.mkdir(exist_ok=True)

    # Deduplicate and render unique keyframe PNGs in parallel across 2 cores
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from PIL import Image

    blank_png = frames_dir / "blank.png"
    Image.new("RGB", (1280, 720), (255, 255, 255)).save(blank_png, "PNG")

    frame_cache: dict[str, Path] = {}
    render_jobs: list[tuple[Path, float, float, list[dict[str, Any]], Path]] = []
    seg_specs: list[dict[str, Any]] = []
    has_ds_seg = False

    for seg in segments:
        seg_dur = max(0.2, seg["out"] - seg["in"])
        if seg["kind"] == "deskshare" and has_deskshare_file and deskshare_path.exists():
            has_ds_seg = True
            seg_specs.append({"kind": "deskshare", "in": seg["in"], "dur": seg_dur})
        else:
            sl = seg["slide"]
            if seg["kind"] == "blank" or not sl or sl["href"] not in slide_cache:
                img_path = blank_png
            else:
                sh_key = (
                    hashlib.sha1(json.dumps(seg["shapes"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
                    if seg["shapes"] else "clean"
                )
                ckey = f"{sl['href']}::{sh_key}"
                if ckey not in frame_cache:
                    fp = frames_dir / f"f_{len(frame_cache):04d}.png"
                    frame_cache[ckey] = fp
                    render_jobs.append((slide_cache[sl["href"]], sl["width"], sl["height"], seg["shapes"], fp))
                img_path = frame_cache[ckey]
            seg_specs.append({"kind": "slide", "img": img_path, "dur": seg_dur})

    if render_jobs:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(render_annotated_slide_png, sp, sw, sh, shapes, fp, 1280, 720, True)
                for sp, sw, sh, shapes, fp in render_jobs
            ]
            for fut in futs:
                fut.result()

    # Group consecutive slide specs into one concat chunk; keep deskshare as its own chunk
    fps = "5" if has_ds_seg else "1"
    chunks: list[tuple[str, list[dict[str, Any]]]] = []
    for sp in seg_specs:
        if chunks and chunks[-1][0] == sp["kind"] == "slide":
            chunks[-1][1].append(sp)
        else:
            chunks.append((sp["kind"], [sp]))

    chunk_files: list[Path] = []
    for ci, (kind, items) in enumerate(chunks):
        c_mp4 = seg_dir / f"chunk_{ci:04d}.mp4"
        if kind == "deskshare":
            it = items[0]
            subprocess.run([
                "ffmpeg", "-y", "-threads", "2",
                "-ss", f"{it['in']:.2f}", "-t", f"{it['dur']:.2f}",
                "-i", str(deskshare_path),
                "-vf", f"scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:white,fps={fps}",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26", "-pix_fmt", "yuv420p",
                "-video_track_timescale", "15360",
                str(c_mp4),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            c_txt = seg_dir / f"chunk_{ci:04d}.txt"
            lines = []
            for it in items:
                lines.append(f"file '{it['img'].as_posix()}'")
                lines.append(f"duration {it['dur']:.3f}")
            lines.append(f"file '{items[-1]['img'].as_posix()}'")
            c_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")
            subprocess.run([
                "ffmpeg", "-y", "-threads", "2",
                "-f", "concat", "-safe", "0", "-i", str(c_txt),
                "-vsync", "cfr", "-r", fps,
                "-vf", "format=yuv420p",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27", "-tune", "stillimage",
                "-video_track_timescale", "15360",
                str(c_mp4),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        chunk_files.append(c_mp4)

    print(f"  rendered {len(frame_cache)} unique keyframes across {len(seg_specs)} segments ({len(chunk_files)} encode chunk(s), fps={fps})", flush=True)

    video_no_audio = work_dir / "video_only.mp4"
    if len(chunk_files) == 1:
        video_no_audio = chunk_files[0]
    else:
        concat_txt = work_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in chunk_files) + "\n", encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(video_no_audio)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    final_video = out_dir / "video.mp4"
    if real_cam:
        # Overlay professor webcam as 240x180 PiP bottom-right corner
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(video_no_audio),
            "-i", str(webcams_path),
            "-filter_complex", "[1:v]scale=240:180:force_original_aspect_ratio=decrease[pip];[0:v][pip]overlay=W-w-12:H-h-12:shortest=1[v]",
            "-map", "[v]", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", "-shortest",
            str(final_video),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run([
            "ffmpeg", "-y",
            "-i", str(video_no_audio),
            "-i", str(audio_out),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "copy",
            "-movflags", "+faststart", "-shortest",
            str(final_video),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if has_deskshare_file and deskshare_path.exists():
        shutil.copy2(deskshare_path, out_dir / "deskshare_original.webm")

    # Verify final MP4 duration & save info.json
    final_dur = get_media_duration(final_video)
    files_info = {p.name: p.stat().st_size for p in sorted(out_dir.iterdir()) if p.is_file()}
    info = {
        "course_name": course_name,
        "folder_course": folder_course,
        "folder_session": folder_session,
        "rid": rid,
        "meeting_id": mid,
        "play_url": rec["play_url"],
        "date_ms": rec["date_ms"],
        "jalali_stamp": jstamp,
        "gregorian_irst": datetime.datetime.fromtimestamp(rec["date_ms"] / 1000.0, tz=TZ_IR).isoformat(),
        "duration_min_meta": rec["duration_min"],
        "duration_sec_source": round(duration, 1),
        "duration_sec_video": round(final_dur, 1),
        "unique_slides": len(unique_slides_ordered),
        "has_annotations": any_annotations,
        "has_deskshare": has_deskshare_file,
        "has_real_webcam": real_cam,
        "chat_messages": len(chat_msgs),
        "files": files_info,
    }
    (out_dir / "info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

    # Cleanup temp work dir immediately to keep VPS disk free
    shutil.rmtree(work_dir, ignore_errors=True)
    print(
        f"[DONE] {folder_course}/{folder_session} -> video={final_video.stat().st_size/1e6:.1f} MB ({final_dur:.0f}s), "
        f"audio={audio_out.stat().st_size/1e6:.1f} MB, slides={len(unique_slides_ordered)}, chat={len(chat_msgs)}",
        flush=True,
    )

    if upload_mode != "none":
        upload_session_folder(out_dir, f"{folder_course}/{folder_session}", upload_mode, env)

    return info


def upload_session_folder(local_dir: Path, remote_rel: str, mode: str, env: dict[str, str]) -> None:
    if mode == "rclone":
        root_id = env.get("DRIVE_ROOT_FOLDER_ID", "YOUR_GOOGLE_DRIVE_FOLDER_ID")
        remote = env.get("RCLONE_REMOTE", "gdrive")
        dest = f"{remote}:{remote_rel}"
        subprocess.run(
            ["rclone", "copy", str(local_dir), dest, "--drive-root-folder-id", root_id, "--transfers", "2", "--stats-one-line"],
            check=True,
        )
        print(f"  [UPLOAD rclone] {remote_rel}", flush=True)
    elif mode == "cf_worker":
        base_url = env.get("CF_SYNC_URL", "https://samed-sync.your-domain.example").rstrip("/")
        secret = env.get("CF_SYNC_SECRET", "")
        if not secret:
            raise RuntimeError("CF_SYNC_SECRET missing in .env")
        for f in sorted(local_dir.iterdir()):
            if not f.is_file():
                continue
            size = f.stat().st_size
            if size <= 90 * 1024 * 1024:
                subprocess.run([
                    "curl", "-4", "-sfS", "-X", "POST",
                    "-H", f"Authorization: Bearer {secret}",
                    "-H", f"X-File-Name: {urllib.parse.quote(f.name)}",
                    "-H", f"X-Folder-Path: {urllib.parse.quote(remote_rel)}",
                    "-H", "X-Skip-If-Exists: 1",
                    "-H", "Content-Type: application/octet-stream",
                    "--data-binary", f"@{f}",
                    f"{base_url}/upload",
                ], check=True)
                print(f"  [UPLOAD cf_worker] {remote_rel}/{f.name} ({size/1e6:.1f} MB)", flush=True)
            else:
                # Resumable chunked upload through Worker proxy (32 MB chunks)
                init_json = json.dumps({
                    "fileName": f.name,
                    "folderPath": remote_rel,
                    "contentType": "application/octet-stream",
                    "totalSize": size,
                })
                r = subprocess.run([
                    "curl", "-4", "-sfS", "-X", "POST",
                    "-H", f"Authorization: Bearer {secret}",
                    "-H", "Content-Type: application/json",
                    "-d", init_json,
                    f"{base_url}/resumable-init",
                ], check=True, capture_output=True, text=True)
                upload_url = json.loads(r.stdout)["uploadUrl"]
                chunk_size = 32 * 1024 * 1024
                with open(f, "rb") as fh:
                    offset = 0
                    while offset < size:
                        chunk = fh.read(chunk_size)
                        end = offset + len(chunk) - 1
                        subprocess.run([
                            "curl", "-4", "-sfS", "-X", "PUT",
                            "-H", f"Authorization: Bearer {secret}",
                            "-H", f"X-Upload-Url: {urllib.parse.quote(upload_url, safe='')}",
                            "-H", f"Content-Range: bytes {offset}-{end}/{size}",
                            "-H", "Content-Type: application/octet-stream",
                            "--data-binary", "@-",
                            f"{base_url}/resumable-chunk",
                        ], input=chunk, check=True)
                        offset += len(chunk)
                print(f"  [UPLOAD cf_worker chunked] {remote_rel}/{f.name} ({size/1e6:.1f} MB)", flush=True)


def archive_student_guide(client: SamedClient, course: dict[str, Any], info: dict[str, Any], archive_root: Path) -> None:
    out_dir = archive_root / "راهنمای دانشجویان"
    out_dir.mkdir(parents=True, exist_ok=True)
    for u in info["inline_files"]:
        fn = safe_name(urllib.parse.unquote(u.split("/")[-1]))
        dest = out_dir / fn
        if not dest.exists():
            client.download_file(u, dest, timeout=180)
            print(f"[GUIDE] saved {fn} ({dest.stat().st_size/1e3:.0f} KB)", flush=True)
    for res in info["resources"]:
        if res["mod"] == "resource":
            _, rb, _ = client.request(res["url"], timeout=30)
            pfs = [
                html.unescape(u) for u in re.findall(r'https?://[^"\'\s<>]*pluginfile\.php[^"\'\s<>]*', rb.decode("utf-8", "replace"), re.I)
                if "core_admin" not in u and "user/icon" not in u
            ]
            for u in dict.fromkeys(pfs):
                fn = safe_name(urllib.parse.unquote(u.split("/")[-1]))
                dest = out_dir / fn
                if not dest.exists():
                    client.download_file(u, dest, timeout=300)
                    print(f"[GUIDE] saved {fn} ({dest.stat().st_size/1e6:.1f} MB)", flush=True)


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"completed_rids": {}}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list-only", action="store_true")
    ap.add_argument("--rid", help="Archive only this specific recording ID")
    ap.add_argument("--course-id", type=int, help="Archive only this course ID")
    ap.add_argument("--skip-guides", action="store_true")
    ap.add_argument("--force", action="store_true", help="Re-archive even if rid is in state.json")
    ap.add_argument("--upload-mode", choices=["none", "rclone", "cf_worker"], default="none")
    ap.add_argument("--archive-root", default=str(DEFAULT_ARCHIVE_ROOT))
    args = ap.parse_args()

    control_path = Path("/var/lib/samed-recorder/control.json")
    if control_path.exists():
        try:
            ctrl = json.loads(control_path.read_text(encoding="utf-8"))
            if ctrl.get("paused"):
                resume_at = ctrl.get("resume_at")
                if not resume_at or datetime.datetime.now(tz=TZ_IR).timestamp() < float(resume_at):
                    print("[PAUSED] Automation paused by Admin Panel; skipping archive run.", flush=True)
                    return 0
        except Exception:
            pass
    if Path("/var/lib/samed-recorder/live_active.flag").exists():
        print("[DEFER] Live class recording is active; skipping archive run.", flush=True)
        return 0
    env = load_env()
    s_user = env.get("SAMED_USER", "")
    s_pass = env.get("SAMED_PASS", "")
    if not s_user or not s_pass:
        raise RuntimeError("SAMED_USER and SAMED_PASS must be set in /opt/samed-recorder/.env")

    archive_root = Path(args.archive_root)
    archive_root.mkdir(parents=True, exist_ok=True)
    DEFAULT_WORK_ROOT.mkdir(parents=True, exist_ok=True)

    client = SamedClient(s_user, s_pass)
    client.login()
    courses = client.get_courses()
    state = load_state()

    found = []
    for c in courses:
        cid = c["id"]
        if args.course_id and cid != args.course_id:
            continue
        info = client.get_course_bbb_and_resources(c)
        if not args.skip_guides and not args.list_only and not args.rid and (info["inline_files"] or info["resources"]):
            archive_student_guide(client, c, info, archive_root)
        for b in info["bbb"]:
            recs = client.get_recordings(b["bbbid"])
            for r in recs:
                r["course_id"] = cid
                r["course_name"] = c["fullname"]
                r["bbbid"] = b["bbbid"]
                found.append(r)

    print(f"DISCOVERED {len(found)} recordings across enrolled courses.", flush=True)
    if args.list_only:
        for r in found:
            done = r["rid"] in state.get("completed_rids", {})
            print(f"  [{'DONE' if done else 'NEW '}] rid={r['rid']} | {jalali_stamp(r['date_ms'])} | {r['duration_min']}m | {format_course_folder(r['course_name'])}")
        return 0

    for r in found:
        if args.rid and r["rid"] != args.rid:
            continue
        if not args.force and r["rid"] in state.get("completed_rids", {}):
            print(f"[SKIP] rid={r['rid']} already completed", flush=True)
            continue
        try:
            res = render_session_package(
                client, r["course_name"], r, archive_root, DEFAULT_WORK_ROOT, upload_mode=args.upload_mode, env=env
            )
            state.setdefault("completed_rids", {})[r["rid"]] = {
                "folder": f"{res['folder_course']}/{res['folder_session']}",
                "files": res["files"],
                "uploaded": args.upload_mode != "none",
            }
            save_state(state)
        except Exception as e:
            print(f"[ERROR] rid={r['rid']} ({r['course_name']}): {e}", flush=True)
            import traceback
            traceback.print_exc()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

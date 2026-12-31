#!/usr/bin/env python3
"""Resilient Samed BigBlueButton live-class watcher & recorder.

Features:
- Watches from 30 min before to 30 min after every scheduled class (Asia/Tehran).
- Also monitors extra courses periodically (makeup/relocated sessions).
- Enters live BBB rooms immediately in Listen-Only mode and records video+audio via Xvfb+PulseAudio+ffmpeg
  even if the professor did NOT enable server-side recording!
- Single-session safe: never opens a second Moodle login while a live recording tab is running.
- Auto-reconnect / separate-part recovery: if a live capture drops mid-class, it re-joins and records a new
  separate part folder (LIVE_<stamp>_p2, ...).
- Respects /var/lib/samed-recorder/control.json (written by the secure Admin Control Panel) for instant
  Pause+Logout (so the user can log in manually) and Resume+Auto-Login (with optional auto-resume timer).
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import jdatetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from archive_samed import SamedClient, load_env, safe_name, upload_session_folder

SCHEDULE_PATH = Path("/opt/samed-recorder/schedule.json")
STATE_DIR = Path("/var/lib/samed-recorder")
LIVE_ROOT = STATE_DIR / "live"
ARCHIVE_LOCK_PATH = STATE_DIR / "archive.lock"
LIVE_FLAG_PATH = STATE_DIR / "live_active.flag"
CONTROL_PATH = STATE_DIR / "control.json"
STATUS_PATH = STATE_DIR / "watcher_status.json"
FORCE_QUEUE_PATH = STATE_DIR / "force_queue.json"
TZ_IR = datetime.timezone(datetime.timedelta(hours=3, minutes=30))
BASE = "https://samed.isfahan.iau.ir"

STOP_REQUESTED = False


def _handle_stop(signum: int, frame: Any) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True


def read_control() -> dict[str, Any]:
    if CONTROL_PATH.exists():
        try:
            return json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"paused": False, "stop_active_on_pause": False, "resume_at": None, "updated_at": None, "note": ""}


def write_control(data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONTROL_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONTROL_PATH)


def write_status(payload: dict[str, Any]) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATUS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATUS_PATH)
    except Exception:
        pass


def is_archive_busy() -> bool:
    ARCHIVE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(ARCHIVE_LOCK_PATH), os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def parse_hhmm(s: str) -> int:
    h, m = s.strip().split(":")
    return int(h) * 60 + int(m)


def in_window(cls: dict[str, Any], now: datetime.datetime, pre_min: int, post_min: int) -> bool:
    if now.weekday() != int(cls["weekday"]):
        return False
    cur = now.hour * 60 + now.minute
    st = parse_hhmm(cls["start"]) - pre_min
    en = parse_hhmm(cls["end"]) + post_min
    return st <= cur <= en


def check_meeting_live(client: SamedClient, bbbid: int) -> dict[str, Any]:
    if not client.sesskey:
        client.login()
    try:
        return client.ajax("mod_bigbluebuttonbn_meeting_info", {
            "bigbluebuttonbnid": bbbid,
            "groupid": 0,
            "updatecache": True,
        })
    except Exception as e:
        msg = str(e).lower()
        if "servicerequireslogin" in msg or "logged out" in msg or "logintoken" in msg:
            try:
                client.login()
                return client.ajax("mod_bigbluebuttonbn_meeting_info", {
                    "bigbluebuttonbnid": bbbid,
                    "groupid": 0,
                    "updatecache": True,
                })
            except Exception as e2:
                print(f"  [WARN] meeting_info retry bbbid={bbbid}: {e2}", flush=True)
                return {}
        print(f"  [WARN] meeting_info bbbid={bbbid}: {e}", flush=True)
        return {}


def ensure_pulse_sink(sink_name: str) -> None:
    subprocess.run(["pulseaudio", "--start", "--exit-idle-time=-1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    r = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True)
    if sink_name not in r.stdout:
        subprocess.run(
            ["pactl", "load-module", "module-null-sink", f"sink_name={sink_name}", f"sink_properties=device.description={sink_name}"],
            check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


def unique_live_dir(cname: str, stamp: str) -> tuple[Path, str]:
    base_name = f"LIVE_{stamp}"
    cand = LIVE_ROOT / cname / base_name
    if not cand.exists():
        return cand, base_name
    part = 2
    while True:
        pname = f"{base_name}_p{part}"
        cand = LIVE_ROOT / cname / pname
        if not cand.exists():
            return cand, pname
        part += 1


def record_live_bbb_class(cls: dict[str, Any], env: dict[str, str], max_minutes: int = 180) -> None:
    """Spawn Xvfb + PulseAudio + Playwright Firefox (Listen Only) + ffmpeg to record a live BBB room.

    Important: uses ONLY ONE browser session and does NOT spawn a second SamedClient login,
    so Moodle's single-session limit never kicks out the active recording tab!
    """
    global STOP_REQUESTED
    STOP_REQUESTED = False
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    from playwright.sync_api import sync_playwright

    bbbid = int(cls["bbbid"])
    cmid = int(cls["cmid"])
    cname = safe_name(cls["name"])
    now = datetime.datetime.now(tz=TZ_IR)
    stamp = jdatetime.datetime.fromgregorian(datetime=now).strftime("%Y-%m-%d_%H-%M")
    out_dir, folder_tag = unique_live_dir(cname, stamp)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = out_dir / "live_video.mp4"
    meta_path = out_dir / "live_meta.json"

    display_num = 50 + (bbbid % 40)
    display = f":{display_num}"
    sink_name = f"samed_{bbbid}"
    print(f"[LIVE JOIN] {cls['name']} (bbbid={bbbid}) display={display} -> {out_mp4}", flush=True)

    xvfb = subprocess.Popen(
        ["Xvfb", display, "-screen", "0", "1280x720x24", "-ac", "+extension", "RANDR"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(1.5)
    os.environ["DISPLAY"] = display
    ensure_pulse_sink(sink_name)
    os.environ["PULSE_SINK"] = sink_name

    ffmpeg_proc: subprocess.Popen[bytes] | None = None
    reason = "completed"
    start_ts = time.time()
    try:
        with sync_playwright() as p:
            browser = p.firefox.launch(
                headless=False,
                firefox_user_prefs={
                    "media.autoplay.default": 0,
                    "media.autoplay.blocking_policy": 0,
                    "permissions.default.microphone": 2,
                    "permissions.default.camera": 2,
                    "dom.webnotifications.enabled": False,
                },
            )
            context = browser.new_context(viewport={"width": 1280, "height": 720})
            page = context.new_page()

            # 1. Login to Samed
            page.goto(f"{BASE}/login/index.php", wait_until="domcontentloaded", timeout=45000)
            page.fill("#username", env["SAMED_USER"])
            page.fill("#password", env["SAMED_PASS"])
            page.click("#loginbtn")
            page.wait_for_load_state("domcontentloaded", timeout=45000)

            # 2. Open BBB activity and click Join
            page.goto(f"{BASE}/mod/bigbluebuttonbn/view.php?id={cmid}", wait_until="domcontentloaded", timeout=45000)
            time.sleep(2.5)
            join_sel = 'a[href*="action=join"], button:has-text("پیوستن به جلسه"), a:has-text("پیوستن به جلسه"), a:has-text("Join session")'
            join_btn = page.locator(join_sel).first
            if join_btn.count() == 0:
                print(f"  [LIVE] No join button visible yet for {cls['name']}; aborting.", flush=True)
                reason = "no_join_button"
                browser.close()
                return

            bbb_page = page
            try:
                with context.expect_page(timeout=10000) as new_pg_info:
                    join_btn.click()
                bbb_page = new_pg_info.value
                bbb_page.wait_for_load_state("domcontentloaded", timeout=45000)
            except Exception:
                time.sleep(3.0)
                if len(context.pages) > 1:
                    bbb_page = context.pages[-1]
                bbb_page.wait_for_load_state("domcontentloaded", timeout=45000)

            # 3. Auto-select "Listen only" (never enable microphone!)
            for _ in range(30):
                if STOP_REQUESTED:
                    reason = "stopped_by_user"
                    browser.close()
                    return
                try:
                    listen_btn = bbb_page.locator(
                        'button[aria-label*="Listen only"], button[aria-label*="فقط شنود"], '
                        'button:has-text("Listen only"), button:has-text("فقط شنود")'
                    ).first
                    if listen_btn.count() > 0 and listen_btn.is_visible():
                        listen_btn.click()
                        print("  [LIVE] Clicked Listen Only!", flush=True)
                        break
                except Exception:
                    pass
                time.sleep(1.5)

            time.sleep(2.5)
            # 4. Record screen + virtual PulseAudio monitor
            ffmpeg_proc = subprocess.Popen(
                [
                    "ffmpeg", "-y",
                    "-f", "x11grab", "-draw_mouse", "0", "-framerate", "15", "-video_size", "1280x720", "-i", f"{display}.0",
                    "-f", "pulse", "-i", f"{sink_name}.monitor",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "96k", "-ac", "1", "-ar", "44100",
                    "-movflags", "+faststart",
                    str(out_mp4),
                ],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

            # 5. Monitor ONLY the BBB tab (no second Moodle API login!)
            end_phrases = (
                "This meeting has ended",
                "این جلسه به پایان رسید",
                "جلسه به پایان رسیده",
                "You have been kicked",
                "You have left the meeting",
                "شما از جلسه خارج شدید",
                "جلسه توسط مدیر پایان یافت",
                "Meeting ended",
            )
            stuck_count = 0
            while time.time() - start_ts < max_minutes * 60:
                if STOP_REQUESTED:
                    reason = "stopped_by_user"
                    print("  [LIVE] Stop signal received; finalizing MP4...", flush=True)
                    break
                time.sleep(10)
                if bbb_page.is_closed():
                    reason = "page_closed"
                    print("  [LIVE] BBB page closed; stopping recording.", flush=True)
                    break
                try:
                    cur_url = bbb_page.url or ""
                    if "/login/index.php" in cur_url:
                        reason = "redirected_to_login"
                        print("  [LIVE] Redirected to Moodle login; stopping this part.", flush=True)
                        break
                    txt = bbb_page.inner_text("body", timeout=5000)
                    if any(k in txt for k in end_phrases):
                        reason = "meeting_ended"
                        print("  [LIVE] Detected meeting end message.", flush=True)
                        break
                    if not txt.strip():
                        stuck_count += 1
                    else:
                        stuck_count = 0
                    if stuck_count >= 12:
                        reason = "blank_page_timeout"
                        break
                except Exception:
                    stuck_count += 1
                    if stuck_count >= 12:
                        reason = "dom_error_timeout"
                        break

            # If stopped early by panel/user logout, close gracefully
            browser.close()
    except Exception as e:
        reason = f"error: {e}"
        print(f"  [LIVE ERR] {cls['name']}: {e}", flush=True)
    finally:
        if ffmpeg_proc and ffmpeg_proc.poll() is None:
            try:
                if ffmpeg_proc.stdin:
                    ffmpeg_proc.stdin.write(b"q\n")
                    ffmpeg_proc.stdin.flush()
                ffmpeg_proc.wait(timeout=25)
            except Exception:
                ffmpeg_proc.terminate()
                try:
                    ffmpeg_proc.wait(timeout=10)
                except Exception:
                    ffmpeg_proc.kill()
        xvfb.terminate()
        try:
            xvfb.wait(timeout=10)
        except Exception:
            xvfb.kill()

    dur_sec = round(time.time() - start_ts, 1)
    size_bytes = out_mp4.stat().st_size if out_mp4.exists() else 0
    meta = {
        "course_name": cls["name"],
        "bbbid": bbbid,
        "cmid": cmid,
        "folder": f"{cname}/{folder_tag}",
        "started_jalali": stamp,
        "duration_sec": dur_sec,
        "size_bytes": size_bytes,
        "stop_reason": reason,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    if out_mp4.exists() and size_bytes > 100_000:
        print(f"[LIVE DONE] Saved {out_mp4} ({size_bytes/1e6:.1f} MB, {dur_sec:.0f}s, reason={reason})", flush=True)
        upload_mode = env.get("UPLOAD_MODE", "none")
        if upload_mode != "none":
            try:
                upload_session_folder(out_dir, f"{cname}/{folder_tag}", upload_mode, env)
            except Exception as e:
                print(f"  [LIVE UPLOAD ERR] {e}", flush=True)
    else:
        print(f"[LIVE WARN] Output video missing or too small: {out_mp4} (reason={reason})", flush=True)


def pop_force_queue() -> list[int]:
    if not FORCE_QUEUE_PATH.exists():
        return []
    try:
        items = json.loads(FORCE_QUEUE_PATH.read_text(encoding="utf-8"))
        FORCE_QUEUE_PATH.unlink(missing_ok=True)
        return [int(x) for x in items]
    except Exception:
        FORCE_QUEUE_PATH.unlink(missing_ok=True)
        return []


def main() -> int:
    env = load_env()
    sched = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))
    pre_min = int(sched.get("pre_minutes", 30))
    post_min = int(sched.get("post_minutes", 30))
    poll_win = int(sched.get("poll_seconds_in_window", 25))
    poll_global = int(sched.get("poll_seconds_global", 300))
    max_rec = int(sched.get("max_record_minutes", 180))

    classes = list(sched.get("classes", []))
    extras = list(sched.get("extra_monitored_courses", []))
    all_courses = classes + extras
    by_bbbid = {int(c["bbbid"]): c for c in all_courses}

    # Child mode: record a single class
    if len(sys.argv) == 3 and sys.argv[1] == "--record-bbbid":
        target = int(sys.argv[2])
        match = by_bbbid.get(target)
        if not match:
            print(f"Unknown bbbid={target}", flush=True)
            return 1
        record_live_bbb_class(match, env, max_minutes=max_rec)
        return 0

    client = SamedClient(env["SAMED_USER"], env["SAMED_PASS"])
    active_procs: dict[int, dict[str, Any]] = {}
    last_attempt: dict[int, float] = {}
    last_login = 0.0
    last_global_check = 0.0
    last_check_str = ""
    samed_logged_in = False
    was_paused = False

    print(f"[WATCHER STARTED] Monitoring {len(classes)} scheduled + {len(extras)} extra courses (TZ=Asia/Tehran, pre={pre_min}m, post={post_min}m).", flush=True)

    while True:
        try:
            now = datetime.datetime.now(tz=TZ_IR)
            ctrl = read_control()
            paused = bool(ctrl.get("paused", False))
            resume_at = ctrl.get("resume_at")

            # Auto-resume if user set a timer and it expired
            if paused and resume_at and now.timestamp() >= float(resume_at):
                print(f"[CONTROL] Auto-resume timer expired at {now.strftime('%H:%M:%S')} — resuming!", flush=True)
                ctrl["paused"] = False
                ctrl["resume_at"] = None
                ctrl["updated_at"] = now.isoformat()
                ctrl["note"] = "auto_resumed_by_timer"
                write_control(ctrl)
                paused = False

            # Clean finished recorder subprocesses
            for bbbid in list(active_procs):
                rec = active_procs[bbbid]
                if rec["proc"].poll() is not None:
                    rc = rec["proc"].returncode
                    print(f"[WATCHER] Recorder exited for {rec['name']} (bbbid={bbbid}) rc={rc}", flush=True)
                    del active_procs[bbbid]
                    # Short retry cooldown so if class dropped mid-lecture, we immediately re-join as _p2!
                    last_attempt[bbbid] = time.time() - 65.0

            # Track active flag for cron archiver
            if active_procs:
                LIVE_FLAG_PATH.write_text(str(os.getpid()), encoding="utf-8")
            else:
                LIVE_FLAG_PATH.unlink(missing_ok=True)

            # Handle PAUSED state (user wants to log into Samed manually)
            if paused:
                if not was_paused:
                    print(f"[CONTROL] Paused by user — logging out from Samed.", flush=True)
                    if samed_logged_in or client.sesskey:
                        client.logout()
                        samed_logged_in = False
                    if ctrl.get("stop_active_on_pause") and active_procs:
                        for bbbid, rec in list(active_procs.items()):
                            print(f"[CONTROL] Stopping active recording {rec['name']} (bbbid={bbbid})...", flush=True)
                            try:
                                rec["proc"].terminate()
                            except Exception:
                                pass
                    was_paused = True

                write_status({
                    "state": "paused",
                    "samed_logged_in": False,
                    "resume_at": resume_at,
                    "updated_at": now.isoformat(),
                    "in_window_courses": [c["name"] for c in classes if in_window(c, now, pre_min, post_min)],
                    "active_recordings": [
                        {"bbbid": k, "name": v["name"], "pid": v["proc"].pid, "started_at": v["started_at"]}
                        for k, v in active_procs.items()
                    ],
                    "last_check": last_check_str,
                })
                time.sleep(3)
                continue

            if was_paused:
                print(f"[CONTROL] Resumed — logging back into Samed immediately!", flush=True)
                was_paused = False
                last_login = 0.0
                last_global_check = 0.0
                # Clear cooldown so we immediately catch any live class right now
                last_attempt.clear()

            # Wait quietly while archive_samed.py or site_dump holds archive.lock
            if is_archive_busy():
                write_status({
                    "state": "waiting_for_archive_lock",
                    "samed_logged_in": samed_logged_in,
                    "updated_at": now.isoformat(),
                    "in_window_courses": [c["name"] for c in classes if in_window(c, now, pre_min, post_min)],
                    "active_recordings": [],
                    "last_check": last_check_str,
                })
                time.sleep(10)
                continue

            # IMPORTANT: While a live recording Firefox tab is running, DO NOT re-login/poll Moodle
            # so we never kick out the recording tab!
            if active_procs:
                # Only honor manual force-stop or exit cleanly on next tick
                write_status({
                    "state": "recording",
                    "samed_logged_in": True,
                    "updated_at": now.isoformat(),
                    "in_window_courses": [c["name"] for c in classes if in_window(c, now, pre_min, post_min)],
                    "active_recordings": [
                        {"bbbid": k, "name": v["name"], "pid": v["proc"].pid, "started_at": v["started_at"]}
                        for k, v in active_procs.items()
                    ],
                    "last_check": now.strftime("%H:%M:%S"),
                })
                time.sleep(5)
                continue

            # Ensure logged in (re-login every 3 hours when idle)
            if not samed_logged_in or time.time() - last_login > 3 * 3600:
                client.login()
                samed_logged_in = True
                last_login = time.time()

            # Manual force-join queue from Admin Panel
            forced = pop_force_queue()
            in_win = [c for c in classes if in_window(c, now, pre_min, post_min)]
            check_now = list(in_win)
            for fbid in forced:
                fc = by_bbbid.get(fbid)
                if fc and fc not in check_now:
                    check_now.insert(0, fc)
                    last_attempt.pop(fbid, None)
            if time.time() - last_global_check >= poll_global:
                for c in all_courses:
                    if c not in check_now:
                        check_now.append(c)
                last_global_check = time.time()

            last_check_str = now.strftime("%Y-%m-%d %H:%M:%S")
            for c in check_now:
                bbbid = int(c["bbbid"])
                if bbbid in active_procs:
                    continue
                if time.time() - last_attempt.get(bbbid, 0) < 90 and bbbid not in forced:
                    continue
                info = check_meeting_live(client, bbbid)
                if info.get("statusrunning") or info.get("canjoin"):
                    print(f"[LIVE DETECTED] {c['name']} (bbbid={bbbid}) at {now.strftime('%H:%M:%S')} — launching recorder!", flush=True)
                    # Log out our watcher API session right before Firefox logs in so single-session Moodle stays clean!
                    client.logout()
                    samed_logged_in = False
                    last_attempt[bbbid] = time.time()
                    proc = subprocess.Popen(
                        [sys.executable, __file__, "--record-bbbid", str(bbbid)],
                        stdout=sys.stdout, stderr=sys.stderr,
                    )
                    active_procs[bbbid] = {
                        "proc": proc,
                        "name": c["name"],
                        "started_at": now.isoformat(),
                    }
                    break  # Only launch one at a time cleanly; single-session safe

            write_status({
                "state": "watching_window" if in_win else "idle_watching",
                "samed_logged_in": samed_logged_in,
                "updated_at": now.isoformat(),
                "in_window_courses": [c["name"] for c in in_win],
                "active_recordings": [
                    {"bbbid": k, "name": v["name"], "pid": v["proc"].pid, "started_at": v["started_at"]}
                    for k, v in active_procs.items()
                ],
                "last_check": last_check_str,
            })

            sleep_s = poll_win if in_win else 25
            for _ in range(sleep_s):
                if read_control().get("paused") or FORCE_QUEUE_PATH.exists():
                    break
                time.sleep(1)

        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"[WATCHER ERR] {e}", flush=True)
            samed_logged_in = False
            time.sleep(15)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

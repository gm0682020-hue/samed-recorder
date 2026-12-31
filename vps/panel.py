#!/usr/bin/env python3
"""Secure, lightweight HTTPS Admin Control Panel for Samed Recorder & Live Watcher (Persian RTL).

Security features:
- TLS (HTTPS) using server certificate & key.
- Password stored as salted scrypt hash in /opt/samed-recorder/.env (chmod 600).
- Constant-time password and CSRF comparisons (hmac.compare_digest).
- HttpOnly + Secure + SameSite=Strict session cookies (12h TTL).
- Per-IP brute-force lockout (5 failed logins -> 10 min block).
- Security headers: X-Frame-Options: DENY, X-Content-Type-Options: nosniff, Cache-Control: no-store.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import html
import http.cookies
import http.server
import json
import os
import secrets
import signal
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import jdatetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from archive_samed import SamedClient, load_env

STATE_DIR = Path("/var/lib/samed-recorder")
CONTROL_PATH = STATE_DIR / "control.json"
STATUS_PATH = STATE_DIR / "watcher_status.json"
FORCE_QUEUE_PATH = STATE_DIR / "force_queue.json"
SCHEDULE_PATH = Path("/opt/samed-recorder/schedule.json")
LIVE_ROOT = STATE_DIR / "live"
LOG_DIR = Path("/var/log/samed-recorder")
TZ_IR = datetime.timezone(datetime.timedelta(hours=3, minutes=30))

# In-memory sessions and rate-limit tracker (cleared on service restart)
SESSIONS: dict[str, dict[str, Any]] = {}
FAILED_LOGINS: dict[str, list[float]] = {}
LOCKOUT_UNTIL: dict[str, float] = {}
SESSION_TTL = 12 * 3600
MAX_FAILS = 5
FAIL_WINDOW = 600
LOCKOUT_SEC = 600
LOCK = threading.Lock()


def read_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def verify_password(provided: str, env: dict[str, str]) -> bool:
    salt_hex = env.get("PANEL_PASS_SALT", "")
    hash_hex = env.get("PANEL_PASS_HASH", "")
    if not salt_hex or not hash_hex:
        return False
    try:
        salt = bytes.fromhex(salt_hex)
        dk = hashlib.scrypt(provided.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def tail_file(path: Path, lines: int = 18) -> str:
    if not path.exists():
        return "(لاگی وجود ندارد)"
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(data[-lines:])
    except Exception as e:
        return f"error: {e}"


def do_immediate_logout(env: dict[str, str]) -> str:
    """Explicitly trigger Moodle logout if not currently running a live recording."""
    status = read_json(STATUS_PATH, {})
    if status.get("active_recordings"):
        return "ضبط زنده در حال اجراست؛ سیگنال توقف به آن ارسال شد."
    try:
        c = SamedClient(env["SAMED_USER"], env["SAMED_PASS"])
        # Just hitting logout.php clears nothing unless logged in; watcher itself logs out immediately within 3s.
        return "درخواست قطع اتصال ثبت شد — سرویس پایشگر ظرف ۳ ثانیه از سامد لاگ‌اوت می‌کند."
    except Exception as e:
        return f"وضعیت توقف ثبت شد ({e})."


def recent_live_files(limit: int = 12) -> list[dict[str, Any]]:
    items = []
    if LIVE_ROOT.exists():
        for mp4 in LIVE_ROOT.rglob("live_video.mp4"):
            st = mp4.stat()
            meta = read_json(mp4.parent / "live_meta.json", {})
            items.append({
                "rel": str(mp4.relative_to(LIVE_ROOT)),
                "size_mb": round(st.st_size / 1e6, 1),
                "mtime": st.st_mtime,
                "reason": meta.get("stop_reason", ""),
                "dur": meta.get("duration_sec", 0),
            })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:limit]


STYLE = """
:root{--bg:#0f172a;--card:#1e293b;--border:#334155;--text:#f1f5f9;--muted:#94a3b8;--green:#10b981;--red:#ef4444;--amber:#f59e0b;--blue:#3b82f6}
*{box-sizing:border-box}
body{margin:0;padding:18px;font-family:Tahoma,'Noto Sans Arabic',system-ui,sans-serif;background:var(--bg);color:var(--text);line-height:1.65;direction:rtl}
.wrap{max-width:980px;margin:0 auto}
.card{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:18px 20px;margin:14px 0}
h1{font-size:22px;margin:0 0 6px}h2{font-size:17px;margin:0 0 12px;color:#e2e8f0}
.muted{color:var(--muted);font-size:13px}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.stat{background:#0b1220;border:1px solid var(--border);border-radius:10px;padding:12px 14px}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:bold}
.b-ok{background:rgba(16,185,129,.18);color:#6ee7b7;border:1px solid rgba(16,185,129,.4)}
.b-warn{background:rgba(245,158,11,.18);color:#fcd34d;border:1px solid rgba(245,158,11,.4)}
.b-err{background:rgba(239,68,68,.18);color:#fca5a5;border:1px solid rgba(239,68,68,.4)}
.b-info{background:rgba(59,130,246,.18);color:#93c5fd;border:1px solid rgba(59,130,246,.4)}
button,.btn{cursor:pointer;border:none;border-radius:10px;padding:11px 18px;font-family:inherit;font-size:14px;font-weight:bold;color:#fff;transition:.15s}
.btn-red{background:var(--red)}.btn-green{background:var(--green)}.btn-blue{background:var(--blue)}.btn-slate{background:#475569}
button:hover{opacity:.9}
input,select{background:#0b1220;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-family:inherit;font-size:14px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:8px;border-bottom:1px solid var(--border);text-align:right}th{color:var(--muted)}
pre{background:#0b1220;border:1px solid var(--border);border-radius:10px;padding:12px;overflow:auto;direction:ltr;text-align:left;font-size:12px;max-height:240px;color:#cbd5e1}
.msg{padding:10px 14px;border-radius:10px;margin:10px 0;background:rgba(59,130,246,.15);border:1px solid rgba(59,130,246,.4);font-size:14px}
.err{background:rgba(239,68,68,.15);border-color:rgba(239,68,68,.45);color:#fecaca}
label.chk{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--muted)}
"""


def render_login(error_msg: str = "") -> bytes:
    err_html = f'<div class="msg err">{html.escape(error_msg)}</div>' if error_msg else ""
    doc = f"""<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ورود — کنترل پنل سامد</title><style>{STYLE}</style></head>
<body><div class="wrap" style="max-width:420px;margin-top:10vh">
<div class="card">
<h1>🔐 کنترل پنل سامد</h1>
<p class="muted">مدیریت امن اتصال، لاگ‌اوت موقت و ضبط زنده کلاس‌ها</p>
{err_html}
<form method="POST" action="/login">
  <div style="margin:14px 0">
    <input type="password" name="password" placeholder="رمز عبور ادمین پنل" required autofocus style="width:100%">
  </div>
  <button type="submit" class="btn-blue" style="width:100%">ورود به پنل</button>
</form>
</div></div></body></html>"""
    return doc.encode("utf-8")


def render_dashboard(csrf: str, flash: str = "") -> bytes:
    now = datetime.datetime.now(tz=TZ_IR)
    now_j = jdatetime.datetime.fromgregorian(datetime=now).strftime("%Y-%m-%d %H:%M:%S")
    ctrl = read_json(CONTROL_PATH, {"paused": False})
    status = read_json(STATUS_PATH, {})
    sched = read_json(SCHEDULE_PATH, {"classes": []})
    state = read_json(STATE_DIR / "state.json", {"completed_rids": {}})
    paused = bool(ctrl.get("paused", False))
    resume_at = ctrl.get("resume_at")
    active_recs = status.get("active_recordings", [])
    in_win = set(status.get("in_window_courses", []))

    svc_active = subprocess.run(["systemctl", "is-active", "samed-watcher.service"], capture_output=True, text=True).stdout.strip()

    if paused:
        conn_badge = '<span class="badge b-warn">متوقف / لاگ‌اوت شده (آزاد برای ورود شما)</span>'
    elif active_recs:
        conn_badge = '<span class="badge b-err">● در حال ضبط زنده کلاس</span>'
    elif status.get("state") == "watching_window":
        conn_badge = '<span class="badge b-ok">در بازه انتظار کلاس (پایش هر ۲۵ ثانیه)</span>'
    else:
        conn_badge = '<span class="badge b-info">آنلاین و آماده</span>'

    resume_txt = ""
    if paused and resume_at:
        rem = max(0, int(float(resume_at) - now.timestamp()))
        resume_txt = f"بازگشت خودکار تا <b>{rem//60} دقیقه و {rem%60} ثانیه</b> دیگر"
    elif paused:
        resume_txt = "تا زمانی که خودتان دکمه «اتصال مجدد» را بزنید متوقف می‌ماند."

    active_html = ""
    if active_recs:
        rows = []
        for r in active_recs:
            rows.append(
                f"<tr><td>{html.escape(r.get('name',''))}</td><td><code>{r.get('pid')}</code></td>"
                f"<td>{html.escape(r.get('started_at','')[:19])}</td>"
                f"<td><form method='POST' action='/action' style='margin:0'>"
                f"<input type='hidden' name='csrf' value='{csrf}'>"
                f"<input type='hidden' name='op' value='stop_rec'>"
                f"<input type='hidden' name='pid' value='{int(r.get('pid',0))}'>"
                f"<button class='btn-red' style='padding:6px 12px;font-size:12px'>توقف فقط این ضبط</button></form></td></tr>"
            )
        active_html = f'<div class="card"><h2>🔴 ضبط‌های زنده فعال</h2><table><tr><th>درس</th><th>PID</th><th>شروع</th><th>عملیات</th></tr>{"".join(rows)}</table></div>'

    sched_rows = []
    for cl in sched.get("classes", []):
        cname = cl.get("name", "")
        bbbid = int(cl.get("bbbid", 0))
        st_badge = '<span class="badge b-ok">در بازه</span>' if cname in in_win else '<span class="muted">خارج از بازه</span>'
        sched_rows.append(
            f"<tr><td>{html.escape(cl.get('weekday_fa',''))}</td><td>{html.escape(cl.get('start',''))}-{html.escape(cl.get('end',''))}</td>"
            f"<td>{html.escape(cname)}</td><td>{html.escape(cl.get('teacher',''))}</td><td>{st_badge}</td>"
            f"<td><form method='POST' action='/action' style='margin:0'>"
            f"<input type='hidden' name='csrf' value='{csrf}'>"
            f"<input type='hidden' name='op' value='force_join'>"
            f"<input type='hidden' name='bbbid' value='{bbbid}'>"
            f"<button class='btn-slate' style='padding:5px 10px;font-size:12px'>چک / ضبط فوری</button></form></td></tr>"
        )

    live_rows = []
    for lf in recent_live_files():
        live_rows.append(
            f"<tr><td style='direction:ltr;text-align:left'>{html.escape(lf['rel'])}</td>"
            f"<td>{lf['size_mb']} MB</td><td>{int(lf['dur']//60)}m</td><td><code>{html.escape(lf['reason'])}</code></td></tr>"
        )

    flash_html = f'<div class="msg">{html.escape(flash)}</div>' if flash else ""
    w_log = html.escape(tail_file(LOG_DIR / "watcher.log", 20))
    c_log = html.escape(tail_file(LOG_DIR / "cron_archive.log", 18))

    doc = f"""<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="20">
<title>کنترل پنل ضبط کلاس‌های سامد</title><style>{STYLE}</style></head>
<body><div class="wrap">
<div class="card">
  <div class="row" style="justify-content:space-between">
    <div>
      <h1>🎛️ کنترل پنل سامانه ضبط کلاس‌های سامد</h1>
      <div class="muted">زمان ایران: {now_j} · سرویس پایشگر: <b>{html.escape(svc_active)}</b> · آرشیوشده: <b>{len(state.get('completed_rids', {}))}</b> جلسه</div>
    </div>
    <form method="POST" action="/logout" style="margin:0">
      <input type="hidden" name="csrf" value="{csrf}">
      <button type="submit" class="btn-slate" style="padding:8px 14px;font-size:13px">خروج از پنل</button>
    </form>
  </div>
  {flash_html}
</div>

<div class="card">
  <div class="grid">
    <div class="stat"><div class="muted">وضعیت اتصال به سامد</div><div style="margin-top:6px">{conn_badge}</div><div class="muted" style="margin-top:4px">{resume_txt}</div></div>
    <div class="stat"><div class="muted">آخرین بررسی اتاق‌ها</div><div style="margin-top:6px;direction:ltr;text-align:right"><b>{html.escape(status.get('last_check') or '-')}</b></div></div>
    <div class="stat"><div class="muted">ضبط‌های فعال</div><div style="margin-top:6px"><b>{len(active_recs)}</b> کلاس</div></div>
  </div>
  <hr style="border:0;border-top:1px solid var(--border);margin:16px 0">
  <div class="grid">
    <form method="POST" action="/action" style="margin:0">
      <input type="hidden" name="csrf" value="{csrf}">
      <input type="hidden" name="op" value="pause">
      <div class="row" style="margin-bottom:8px">
        <select name="auto_resume_min" style="flex:1">
          <option value="0">بازگشت خودکار: دستی</option>
          <option value="15">بازگشت خودکار: ۱۵ دقیقه دیگر</option>
          <option value="30" selected>بازگشت خودکار: ۳۰ دقیقه دیگر</option>
          <option value="60">بازگشت خودکار: ۱ ساعت دیگر</option>
          <option value="120">بازگشت خودکار: ۲ ساعت دیگر</option>
        </select>
      </div>
      <label class="chk" style="margin-bottom:10px"><input type="checkbox" name="stop_active" value="1"> اگر ضبط زنده فعال است، آن را هم متوقف کن</label>
      <button type="submit" class="btn-red" style="width:100%">⏸️ توقف موقت و لاگ‌اوت از سامد (می‌خواهم وارد شوم)</button>
    </form>

    <div style="display:flex;flex-direction:column;gap:10px;justify-content:flex-end">
      <form method="POST" action="/action" style="margin:0">
        <input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="op" value="resume">
        <button type="submit" class="btn-green" style="width:100%">▶️ اتصال مجدد و لاگین خودکار به سامد</button>
      </form>
      <form method="POST" action="/action" style="margin:0">
        <input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="op" value="run_archive">
        <button type="submit" class="btn-blue" style="width:100%">🔄 بررسی و آرشیو دستی جلسات ضبط‌شده جدید</button>
      </form>
    </div>
  </div>
</div>

{active_html}

<div class="card">
  <h2>📅 برنامه هفتگی پایش خودکار (نیم‌ساعت قبل تا نیم‌ساعت بعد)</h2>
  <table><tr><th>روز</th><th>ساعت</th><th>درس</th><th>استاد</th><th>وضعیت</th><th>دستی</th></tr>{"".join(sched_rows)}</table>
</div>

<div class="card">
  <h2>🎥 آخرین ضبط‌های زنده</h2>
  <table><tr><th>مسیر فایل</th><th>حجم</th><th>مدت</th><th>علت توقف</th></tr>{"".join(live_rows) or "<tr><td colspan='4' class='muted'>موردی نیست</td></tr>"}</table>
</div>

<div class="card">
  <h2>📜 لاگ پایشگر زنده (watcher.log)</h2>
  <pre>{w_log}</pre>
  <h2>📜 لاگ آرشیو خودکار (cron_archive.log)</h2>
  <pre>{c_log}</pre>
</div>
</div></body></html>"""
    return doc.encode("utf-8")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "SamedPanel"

    def log_message(self, fmt: str, *args: Any) -> None:
        return  # Keep logs clean

    def client_ip(self) -> str:
        return self.client_address[0]

    def send_sec_headers(self) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")

    def get_session(self) -> tuple[str | None, dict[str, Any] | None]:
        cookie_hdr = self.headers.get("Cookie", "")
        c = http.cookies.SimpleCookie()
        try:
            c.load(cookie_hdr)
        except Exception:
            return None, None
        m = c.get("samed_panel_sid")
        if not m:
            return None, None
        sid = m.value
        with LOCK:
            sess = SESSIONS.get(sid)
            if not sess:
                return None, None
            if time.time() - sess["created_at"] > SESSION_TTL:
                SESSIONS.pop(sid, None)
                return None, None
            return sid, sess

    def redirect(self, loc: str, cookie: str | None = None) -> None:
        self.send_response(303)
        self.send_sec_headers()
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Location", loc)
        self.end_headers()

    def reply_html(self, body: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_sec_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_form(self) -> dict[str, str]:
        ln = int(self.headers.get("Content-Length", "0") or 0)
        if ln > 65536:
            return {}
        raw = self.rfile.read(ln).decode("utf-8", errors="replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            body = b'{"ok":true,"service":"samed-panel"}'
            self.send_response(200)
            self.send_sec_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        _, sess = self.get_session()
        if not sess:
            self.reply_html(render_login(), 200)
            return
        qs = urllib.parse.parse_qs(parsed.query)
        flash = qs.get("msg", [""])[0]
        self.reply_html(render_dashboard(sess["csrf"], flash), 200)

    def do_POST(self) -> None:
        env = load_env()
        parsed = urllib.parse.urlparse(self.path)
        form = self.read_form()

        if parsed.path == "/login":
            ip = self.client_ip()
            now_t = time.time()
            with LOCK:
                if LOCKOUT_UNTIL.get(ip, 0) > now_t:
                    rem = int(LOCKOUT_UNTIL[ip] - now_t)
                    self.reply_html(render_login(f"تعداد تلاش ناموفق زیاد بود. {rem} ثانیه دیگر تلاش کنید."), 429)
                    return
            pw = form.get("password", "")
            if verify_password(pw, env):
                sid = secrets.token_urlsafe(32)
                csrf = secrets.token_urlsafe(24)
                with LOCK:
                    FAILED_LOGINS.pop(ip, None)
                    LOCKOUT_UNTIL.pop(ip, None)
                    SESSIONS[sid] = {"csrf": csrf, "created_at": now_t, "ip": ip}
                cookie = f"samed_panel_sid={sid}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={SESSION_TTL}"
                self.redirect("/", cookie)
            else:
                with LOCK:
                    hits = [t for t in FAILED_LOGINS.get(ip, []) if now_t - t < FAIL_WINDOW]
                    hits.append(now_t)
                    FAILED_LOGINS[ip] = hits
                    if len(hits) >= MAX_FAILS:
                        LOCKOUT_UNTIL[ip] = now_t + LOCKOUT_SEC
                self.reply_html(render_login("رمز عبور اشتباه است."), 401)
            return

        sid, sess = self.get_session()
        if not sid or not sess:
            self.redirect("/")
            return
        if not hmac.compare_digest(form.get("csrf", ""), sess["csrf"]):
            self.reply_html(render_dashboard(sess["csrf"], "خطای امنیتی CSRF — لطفاً صفحه را رفرش کنید."), 403)
            return

        if parsed.path == "/logout":
            with LOCK:
                SESSIONS.pop(sid, None)
            self.redirect("/", "samed_panel_sid=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0")
            return

        if parsed.path == "/action":
            op = form.get("op", "")
            msg = ""
            now = datetime.datetime.now(tz=TZ_IR)
            if op == "pause":
                mins = int(form.get("auto_resume_min", "0") or 0)
                stop_active = form.get("stop_active") == "1"
                resume_at = (now.timestamp() + mins * 60) if mins > 0 else None
                write_json_atomic(CONTROL_PATH, {
                    "paused": True,
                    "stop_active_on_pause": stop_active,
                    "resume_at": resume_at,
                    "updated_at": now.isoformat(),
                    "note": "paused_by_admin_panel",
                })
                msg = do_immediate_logout(env)
                if mins > 0:
                    msg += f" (بازگشت خودکار پس از {mins} دقیقه)"
            elif op == "resume":
                write_json_atomic(CONTROL_PATH, {
                    "paused": False,
                    "stop_active_on_pause": False,
                    "resume_at": None,
                    "updated_at": now.isoformat(),
                    "note": "resumed_by_admin_panel",
                })
                msg = "اتصال مجدد فعال شد — پایشگر ظرف چند ثانیه لاگین می‌کند و کلاس‌های لایو را ضبط می‌کند."
            elif op == "force_join":
                bbbid = int(form.get("bbbid", "0") or 0)
                if bbbid > 0:
                    # Also ensure unpaused if user explicitly asked to join? Keep safety: warn if paused
                    if read_json(CONTROL_PATH, {}).get("paused"):
                        msg = "ابتدا «اتصال مجدد و لاگین خودکار» را بزنید تا سیستم اجازه ورود به سامد را داشته باشد."
                    else:
                        q = read_json(FORCE_QUEUE_PATH, [])
                        if bbbid not in q:
                            q.append(bbbid)
                        write_json_atomic(FORCE_QUEUE_PATH, q)
                        msg = f"درخواست بررسی و ضبط فوری برای اتاق {bbbid} ثبت شد."
            elif op == "stop_rec":
                pid = int(form.get("pid", "0") or 0)
                st = read_json(STATUS_PATH, {})
                allowed_pids = {int(r.get("pid", 0)) for r in st.get("active_recordings", [])}
                if pid > 0 and pid in allowed_pids:
                    try:
                        os.kill(pid, signal.SIGTERM)
                        msg = f"سیگنال توقف امن به ضبط PID={pid} ارسال شد."
                    except Exception as e:
                        msg = f"خطا در توقف ضبط: {e}"
                else:
                    msg = "PID نامعتبر یا ضبط قبلاً پایان یافته است."
            elif op == "run_archive":
                if read_json(CONTROL_PATH, {}).get("paused"):
                    msg = "سیستم در حالت توقف است؛ ابتدا اتصال مجدد را بزنید."
                else:
                    subprocess.Popen(
                        ["/opt/samed-recorder/run_cron.sh"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                    )
                    msg = "بررسی و آرشیو دستی جلسات ضبط‌شده در پس‌زمینه شروع شد."
            self.redirect("/?msg=" + urllib.parse.quote(msg))
            return

        self.send_response(404)
        self.end_headers()


def main() -> int:
    host = os.environ.get("PANEL_BIND", "0.0.0.0")
    port = int(os.environ.get("PANEL_PORT", "8443"))
    cert = os.environ.get("PANEL_CERT", "/opt/samed-recorder/tls/panel.crt")
    key = os.environ.get("PANEL_KEY", "/opt/samed-recorder/tls/panel.key")

    httpd = http.server.ThreadingHTTPServer((host, port), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print(f"[PANEL] HTTPS listening on https://{host}:{port}", flush=True)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

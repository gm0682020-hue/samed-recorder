#!/usr/bin/env python3
"""Pull completed session packages from the Iran VPS via parallel resumable SFTP and upload them to Google Drive."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import paramiko

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT_FOLDER_ID = os.environ.get("DRIVE_ROOT_FOLDER_ID", "YOUR_GOOGLE_DRIVE_FOLDER_ID")
REMOTE_ARCHIVE = "/var/lib/samed-recorder/archive"
REMOTE_DUMP_FILES = [
    ("samed_site_dump", "/var/lib/samed-recorder/samed_site_dump.tar.gz"),
    ("samed_site_dump", "/var/lib/samed-recorder/site_dump/INDEX.html"),
    ("samed_site_dump", "/var/lib/samed-recorder/site_dump/directory_tree.md"),
    ("samed_site_dump", "/var/lib/samed-recorder/site_dump/sitemap.json"),
]
STAGING_DIR = Path(r"E:\کلاس\.ag-work\staging")
STATE_FILE = Path(r"E:\کلاس\.ag-work\scratch\gdrive_state.json")
GDRIVE_BIN = shutil.which("gdrive") or "gdrive"
CHUNK_SIZE = 2 * 1024 * 1024  # 2 MB
WORKERS = 4


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {
        "folders": {
            "": ROOT_FOLDER_ID,
            "راهنمای دانشجویان": "1Q5C6KjIRFXfmCFmnTvNUF7q7KPIvWd-m",
        },
        "uploaded": {},
    }


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def gdrive_ensure_folder(rel_path: str, state: dict) -> str:
    rel_path = rel_path.strip("/")
    if rel_path in state["folders"]:
        return state["folders"][rel_path]
    parts = rel_path.split("/")
    cur_path = ""
    parent_id = ROOT_FOLDER_ID
    for part in parts:
        cur_path = f"{cur_path}/{part}" if cur_path else part
        if cur_path in state["folders"]:
            parent_id = state["folders"][cur_path]
            continue
        # Retry mkdir/ls on transient Drive quota/network errors
        found_id = None
        for attempt in range(1, 8):
            ls_r = subprocess.run(
                [GDRIVE_BIN, "readonly", "ls", parent_id, "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if ls_r.returncode == 0:
                if ls_r.stdout.strip().startswith("["):
                    try:
                        for it in json.loads(ls_r.stdout):
                            if it.get("name") == part and it.get("mimeType") == "application/vnd.google-apps.folder":
                                found_id = it.get("id")
                                break
                    except Exception:
                        pass
                break
            err_ls = (ls_r.stdout + " " + ls_r.stderr).strip()
            if any(k in err_ls for k in ("rateLimitExceeded", "403", "500", "502", "503", "timeout", "no such host")):
                wait_s = min(60, 8 * attempt)
                print(f"  [MKDIR-LS RETRY {attempt}] '{part}'; sleep {wait_s}s", flush=True)
                time.sleep(wait_s)
                continue
            break
        if not found_id:
            for attempt in range(1, 8):
                r = subprocess.run(
                    [GDRIVE_BIN, "mutate", "mkdir", part, "--parent", parent_id],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                if r.returncode == 0:
                    m = re.search(r"ID:\s*([A-Za-z0-9_\-]+)", r.stdout)
                    if not m:
                        raise RuntimeError(f"Could not parse folder ID from: {r.stdout}")
                    found_id = m.group(1)
                    print(f"[MKDIR] {cur_path} -> {found_id}", flush=True)
                    break
                err_mk = (r.stdout + " " + r.stderr).strip()
                if any(k in err_mk for k in ("rateLimitExceeded", "403", "500", "502", "503", "timeout", "no such host")):
                    wait_s = min(60, 8 * attempt)
                    print(f"  [MKDIR RETRY {attempt}] '{part}'; sleep {wait_s}s", flush=True)
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"mkdir '{part}' failed: {err_mk}")
            if not found_id:
                raise RuntimeError(f"mkdir '{part}' failed after retries")
        state["folders"][cur_path] = found_id
        save_state(state)
        parent_id = found_id
    return parent_id


def connect_vps() -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        os.environ["VPS_HOST"],
        port=22,
        username=os.environ["VPS_USER"],
        password=os.environ["VPS_PASS"],
        timeout=25,
        allow_agent=False,
        look_for_keys=False,
    )
    t = client.get_transport()
    if t:
        t.set_keepalive(15)
    return client


def fetch_chunk(remote_path: str, offset: int, length: int) -> bytes:
    for attempt in range(1, 7):
        client = None
        try:
            client = connect_vps()
            sftp = client.open_sftp()
            with sftp.open(remote_path, "rb") as rf:
                rf.seek(offset)
                buf = bytearray()
                while len(buf) < length:
                    part = rf.read(min(65536, length - len(buf)))
                    if not part:
                        break
                    buf.extend(part)
            sftp.close()
            client.close()
            if len(buf) != length:
                raise IOError(f"short read {len(buf)} != {length}")
            return bytes(buf)
        except Exception as e:
            if client:
                try:
                    client.close()
                except Exception:
                    pass
            wait_s = min(20, 2 * attempt)
            print(f"    [CHUNK RETRY {attempt}] off={offset}: {e}; sleep {wait_s}s", flush=True)
            time.sleep(wait_s)
    raise RuntimeError(f"Failed chunk off={offset} len={length} of {remote_path}")


def parallel_download(remote_path: str, local_path: Path, fsize: int) -> None:
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    # Reuse already complete staging copy (e.g. from interrupted upload)
    if local_path.exists() and local_path.stat().st_size == fsize:
        print(f"  [REUSE STAGED] {local_path.name} ({fsize/1e6:.2f} MB)", flush=True)
        return
    if fsize <= CHUNK_SIZE:
        data = fetch_chunk(remote_path, 0, fsize)
        local_path.write_bytes(data)
        return

    chunks_dir = STAGING_DIR / "_chunks"
    chunks_dir.mkdir(exist_ok=True)
    # Clean unrelated old chunks
    safe_tag = re.sub(r"[^A-Za-z0-9]", "_", local_path.name)[:24] + f"_{fsize}"
    offsets = list(range(0, fsize, CHUNK_SIZE))
    t0 = time.time()
    lock = threading.Lock()
    done_bytes = 0

    def get_one(idx: int, off: int) -> Path:
        nonlocal done_bytes
        ln = min(CHUNK_SIZE, fsize - off)
        cf = chunks_dir / f"{safe_tag}_{idx:04d}.bin"
        if cf.exists() and cf.stat().st_size == ln:
            with lock:
                done_bytes += ln
            return cf
        data = fetch_chunk(remote_path, off, ln)
        tmp = cf.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(cf)
        with lock:
            done_bytes += ln
            elapsed = max(0.1, time.time() - t0)
            rate = done_bytes / elapsed / 1024
            print(f"    [DL {done_bytes/fsize*100:5.1f}%] {done_bytes/1e6:.1f}/{fsize/1e6:.1f} MB ({rate:.0f} KB/s)", flush=True)
        return cf

    chunk_paths: dict[int, Path] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(get_one, i, off): i for i, off in enumerate(offsets)}
        for fut in as_completed(futs):
            i = futs[fut]
            chunk_paths[i] = fut.result()

    # Assemble
    tmp_out = local_path.with_suffix(local_path.suffix + ".assembling")
    with open(tmp_out, "wb") as out_f:
        for i in range(len(offsets)):
            out_f.write(chunk_paths[i].read_bytes())
    tmp_out.replace(local_path)
    for cp in chunk_paths.values():
        cp.unlink(missing_ok=True)


def list_ready_files(client: paramiko.SSHClient) -> tuple[list[tuple[str, str, str, int]], bool]:
    sftp = client.open_sftp()
    ready: list[tuple[str, str, str, int]] = []
    try:
        top_entries = sftp.listdir_attr(REMOTE_ARCHIVE)
    except FileNotFoundError:
        top_entries = []
    for entry in sorted(top_entries, key=lambda e: e.filename):
        if not stat.S_ISDIR(entry.st_mode):
            continue
        course_name = entry.filename
        course_remote = f"{REMOTE_ARCHIVE}/{course_name}"
        if course_name == "راهنمای دانشجویان":
            for fe in sorted(sftp.listdir_attr(course_remote), key=lambda e: e.filename):
                if stat.S_ISREG(fe.st_mode):
                    ready.append((course_name, fe.filename, f"{course_remote}/{fe.filename}", fe.st_size))
            continue
        for sess in sorted(sftp.listdir_attr(course_remote), key=lambda e: e.filename):
            if not stat.S_ISDIR(sess.st_mode):
                continue
            sess_remote = f"{course_remote}/{sess.filename}"
            children = {c.filename: c for c in sftp.listdir_attr(sess_remote)}
            if "info.json" not in children:
                continue
            rel_folder = f"{course_name}/{sess.filename}"
            for fname, attr in sorted(children.items()):
                if stat.S_ISREG(attr.st_mode):
                    ready.append((rel_folder, fname, f"{sess_remote}/{fname}", attr.st_size))
    # Also include site dump files once generated
    for rel_folder, rpath in REMOTE_DUMP_FILES:
        try:
            st = sftp.stat(rpath)
            if stat.S_ISREG(st.st_mode):
                ready.append((rel_folder, Path(rpath).name, rpath, st.st_size))
        except FileNotFoundError:
            pass
    sftp.close()
    _, out, _ = client.exec_command("pgrep -f 'archive_samed.py|samed_site_dump.py' | head -n 1", timeout=15)
    running = bool(out.read().decode().strip())
    return ready, running


def upload_one(rel_folder: str, fname: str, remote_path: str, fsize: int, state: dict) -> None:
    key = f"{rel_folder}/{fname}"
    if key in state["uploaded"] and state["uploaded"][key].get("size") == fsize:
        return
    folder_id = gdrive_ensure_folder(rel_folder, state)
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    # Keep per-item filename unique only inside staging
    local_path = STAGING_DIR / fname
    print(f"[PULL] {key} ({fsize/1e6:.2f} MB)...", flush=True)
    parallel_download(remote_path, local_path, fsize)

    for attempt in range(1, 6):
        r = subprocess.run(
            [GDRIVE_BIN, "mutate", "upload", str(local_path), "--parent", folder_id],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if r.returncode == 0:
            m = re.search(r"ID:\s*([A-Za-z0-9_\-]+)", r.stdout)
            fid = m.group(1) if m else "ok"
            state["uploaded"][key] = {"id": fid, "size": fsize, "folder_id": folder_id}
            save_state(state)
            print(f"[UPLOADED] {key} -> {fid}", flush=True)
            break
        err_txt = (r.stdout + " " + r.stderr).strip()
        if any(k in err_txt for k in ("rateLimitExceeded", "403", "500", "502", "503", "timeout", "no such host")):
            wait_s = min(60, 10 * attempt)
            print(f"  [RETRY {attempt}] Drive error for {key}; sleep {wait_s}s", flush=True)
            time.sleep(wait_s)
            continue
        raise RuntimeError(f"Upload failed for {key}: {err_txt}")
    else:
        raise RuntimeError(f"Upload failed after 5 retries for {key}")
    local_path.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--poll-sec", type=int, default=45)
    args = ap.parse_args()

    state = load_state()
    while True:
        client = None
        try:
            client = connect_vps()
            files, running = list_ready_files(client)
            client.close()
            client = None
            pending = [
                f for f in files
                if not (f"{f[0]}/{f[1]}" in state["uploaded"] and state["uploaded"][f"{f[0]}/{f[1]}"].get("size") == f[3])
            ]
            # Process session-by-session (and reuse already staged video.mp4 first!)
            pending.sort(key=lambda x: (0 if "rid644357" in x[0] else (2 if x[0] == "samed_site_dump" else 1), x[0], x[3]))
            print(f"[SYNC] ready={len(files)}, pending={len(pending)}, vps_busy={running}", flush=True)
            for rel_folder, fname, rpath, fsize in pending:
                # Re-check exact staging match safely (don't collide same basename from different session!)
                upload_one(rel_folder, fname, rpath, fsize, state)
            if not args.watch:
                break
            if not running and not pending:
                print("[SYNC COMPLETE] All ready files uploaded!", flush=True)
                break
            time.sleep(args.poll_sec)
        except Exception as e:
            print(f"[SYNC WARN] {e}; retrying in 20s...", flush=True)
            if client:
                try:
                    client.close()
                except Exception:
                    pass
            if not args.watch:
                raise
            time.sleep(20)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

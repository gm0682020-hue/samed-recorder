#!/usr/bin/env python3
"""Render BigBlueButton 3.0 recordings (slides + tldraw annotations + deskshare + audio) into MP4 and PDF handouts."""
from __future__ import annotations

import html
import json
import math
import os
import re
import shutil
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

TLDRAW_COLORS = {
    "black": "#1d1d1d",
    "grey": "#9ea4b0",
    "light-violet": "#e085f4",
    "violet": "#ae3ec9",
    "blue": "#4465e9",
    "light-blue": "#4ba1f1",
    "yellow": "#f1ac4b",
    "orange": "#e16919",
    "green": "#099268",
    "light-green": "#4cb05e",
    "light-red": "#f87777",
    "red": "#e03131",
    "white": "#ffffff",
}
STROKE_WIDTHS = {"s": 2.0, "m": 3.5, "l": 5.0, "xl": 9.0}
HIGHLIGHT_WIDTHS = {"s": 12.0, "m": 22.0, "l": 34.0, "xl": 48.0}
FONT_SIZES = {"s": 18.0, "m": 24.0, "l": 36.0, "xl": 44.0}
BBB_MAX_W = 1440.0
BBB_MAX_H = 1080.0


def parse_slide_timeline(shapes_svg_path: Path) -> list[dict[str, Any]]:
    text = shapes_svg_path.read_text(encoding="utf-8", errors="replace")
    slides = []
    for m in re.finditer(r"<image\b[^>]*>", text):
        tag = m.group(0)
        def attr(name: str, default: str = "") -> str:
            am = re.search(rf'(?:xlink:)?{name}="([^"]*)"', tag)
            return am.group(1) if am else default
        href = attr("href")
        if not href:
            continue
        t_in = float(attr("in", "0") or 0)
        t_out = float(attr("out", "0") or 0)
        w = float(attr("width", "1440") or 1440)
        h = float(attr("height", "1080") or 1080)
        pres_m = re.match(r"presentation/([^/]+)/svgs/slide(\d+)\.svg", href)
        pres_id = pres_m.group(1) if pres_m else ""
        page_num = pres_m.group(2) if pres_m else ""
        is_deskshare = "deskshare.png" in href
        slides.append({
            "in": t_in,
            "out": t_out,
            "width": w,
            "height": h,
            "href": href,
            "pres_id": pres_id,
            "page_num": page_num,
            "is_deskshare": is_deskshare,
        })
    slides.sort(key=lambda x: x["in"])
    return slides


def parse_deskshare_events(deskshare_xml_path: Path) -> list[tuple[float, float]]:
    if not deskshare_xml_path.exists():
        return []
    try:
        tree = ET.parse(deskshare_xml_path)
        events = []
        for ev in tree.findall(".//event"):
            st = float(ev.attrib.get("start_timestamp", "0"))
            en = float(ev.attrib.get("stop_timestamp", "0"))
            if en > st:
                events.append((st, en))
        return sorted(events)
    except Exception:
        return []


def parse_chat_transcript(slides_new_xml_path: Path) -> list[dict[str, str]]:
    if not slides_new_xml_path.exists():
        return []
    try:
        tree = ET.parse(slides_new_xml_path)
        msgs = []
        for el in tree.findall(".//chattimeline"):
            t = float(el.attrib.get("in", "0") or 0)
            name = el.attrib.get("name", "").strip()
            role = el.attrib.get("senderRole", "").strip()
            raw_msg = el.attrib.get("message", "")
            msg = re.sub(r"<br\s*/?>", "\n", raw_msg, flags=re.I)
            msg = re.sub(r"<[^>]+>", "", msg)
            msg = html.unescape(msg).strip()
            if msg:
                mm = int(t // 60)
                ss = int(t % 60)
                msgs.append({"time": f"{mm:02d}:{ss:02d}", "sec": t, "name": name, "role": role, "text": msg})
        msgs.sort(key=lambda x: x["sec"])
        return msgs
    except Exception:
        return []


def load_tldraw_events(tldraw_path: Path) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Return mapping (pres_id, page_num) -> sorted list of shape update events."""
    if not tldraw_path.exists():
        return {}
    try:
        data = json.loads(tldraw_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}
    by_slide: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for k, v in data.items():
        if k == "bbb_version" or not isinstance(v, dict):
            continue
        for sh in v.get("shapes", []):
            sd = sh.get("shape_data") or {}
            meta = sd.get("meta") or {}
            pres_id = str(meta.get("presentationId", ""))
            parent_id = str(sd.get("parentId", ""))
            page_num = parent_id.split(":", 1)[1] if ":" in parent_id else k
            key = (pres_id, page_num)
            by_slide.setdefault(key, []).append(sh)
    for key in by_slide:
        by_slide[key].sort(key=lambda e: (float(e.get("timestamp", 0)), int(e.get("id", 0))))
    return by_slide


def tldraw_canvas_size(slide_w: float, slide_h: float) -> tuple[float, float]:
    if slide_w <= 0 or slide_h <= 0:
        return BBB_MAX_W, BBB_MAX_H
    ratio = slide_w / slide_h
    if ratio >= BBB_MAX_W / BBB_MAX_H:
        return BBB_MAX_W, BBB_MAX_W / ratio
    return BBB_MAX_H * ratio, BBB_MAX_H


def active_shapes_at(events: list[dict[str, Any]], t: float) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for ev in events:
        ts = float(ev.get("timestamp", 0))
        if ts > t:
            break
        sd = ev.get("shape_data") or {}
        sid = sd.get("id")
        if not sid:
            continue
        undo = float(ev.get("undo", -1))
        if undo != -1 and undo <= t:
            latest.pop(sid, None)
            continue
        latest[sid] = sd
    return sorted(latest.values(), key=lambda s: str(s.get("index", "")))


def _esc(val: str) -> str:
    return html.escape(str(val), quote=True)


def _color(name: str, default: str = "#1d1d1d") -> str:
    return TLDRAW_COLORS.get(name, default)


def _fill_attr(fill: str, color: str) -> str:
    if fill == "solid":
        return color
    if fill == "semi":
        return "#ffffff"
    if fill == "pattern":
        return color
    return "none"


def _dash_attr(dash: str, sw: float) -> str:
    if dash == "dashed":
        return f' stroke-dasharray="{sw*3:.1f},{sw*2:.1f}"'
    if dash == "dotted":
        return f' stroke-dasharray="{sw*0.5:.1f},{sw*2.2:.1f}"'
    return ""


def _render_text_block(x: float, y: float, w: float, text: str, color: str, size_key: str, scale: float, align: str, canvas_w: float = BBB_MAX_W) -> str:
    if not text:
        return ""
    fs = FONT_SIZES.get(size_key, 24.0) * float(scale or 1.0)
    line_h = fs * 1.32
    if align == "middle":
        anchor = "middle"
        tx = x + w / 2.0
    elif align == "end":
        anchor = "end"
        tx = min(x + w, canvas_w - 14.0)
    else:
        anchor = "start"
        tx = max(14.0, x)
    lines = text.splitlines()
    out = [
        f'<text x="{tx:.1f}" y="{y + fs * 0.95:.1f}" fill="{color}" '
        f'font-family="Noto Sans Arabic, DejaVu Sans, sans-serif" '
        f'font-size="{fs:.1f}" text-anchor="{anchor}">'
    ]
    for i, line in enumerate(lines):
        dy = "0" if i == 0 else f"{line_h:.1f}"
        has_rtl = bool(re.search(r"[\u0600-\u06FF]", line))
        dir_attr = ' direction="rtl" unicode-bidi="plaintext"' if has_rtl else ""
        out.append(f'<tspan x="{tx:.1f}" dy="{dy}"{dir_attr}>{_esc(line)}</tspan>')
    out.append("</text>")
    return "".join(out)


def _arrowhead_path(x1: float, y1: float, x2: float, y2: float, color: str, sw: float, style: str) -> str:
    if style in ("", "none"):
        return ""
    ang = math.atan2(y2 - y1, x2 - x1)
    size = max(10.0, sw * 4.2)
    if style == "dot":
        return f'<circle cx="{x2:.1f}" cy="{y2:.1f}" r="{size*0.35:.1f}" fill="{color}"/>'
    if style == "diamond":
        p1 = (x2, y2)
        p2 = (x2 - size * math.cos(ang - 0.55), y2 - size * math.sin(ang - 0.55))
        p3 = (x2 - size * 1.6 * math.cos(ang), y2 - size * 1.6 * math.sin(ang))
        p4 = (x2 - size * math.cos(ang + 0.55), y2 - size * math.sin(ang + 0.55))
        pts = " ".join(f"{px:.1f},{py:.1f}" for px, py in (p1, p2, p3, p4))
        return f'<polygon points="{pts}" fill="{color}" stroke="{color}" stroke-width="1"/>'
    # default arrow/triangle
    a1 = (x2 - size * math.cos(ang - 0.5), y2 - size * math.sin(ang - 0.5))
    a2 = (x2 - size * math.cos(ang + 0.5), y2 - size * math.sin(ang + 0.5))
    return (
        f'<path d="M {a1[0]:.1f} {a1[1]:.1f} L {x2:.1f} {y2:.1f} L {a2[0]:.1f} {a2[1]:.1f}" '
        f'fill="none" stroke="{color}" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-linejoin="round"/>'
    )


def shape_to_svg(sd: dict[str, Any], canvas_w: float = BBB_MAX_W) -> str:
    t = sd.get("type", "")
    props = sd.get("props") or {}
    x = float(sd.get("x", 0) or 0)
    y = float(sd.get("y", 0) or 0)
    rot = float(sd.get("rotation", 0) or 0)
    opacity = float(sd.get("opacity", 1) or 1)
    color = _color(props.get("color", "black"))
    size_key = props.get("size", "m")
    sw = STROKE_WIDTHS.get(size_key, 3.5)
    dash = props.get("dash", "draw")
    fill_kind = props.get("fill", "none")

    elem = ""
    cx, cy = x, y

    if t in ("draw", "highlight"):
        is_hl = t == "highlight"
        w = HIGHLIGHT_WIDTHS.get(size_key, 22.0) if is_hl else sw
        op = 0.36 if is_hl else opacity
        fill = color if (not is_hl and props.get("isClosed") and fill_kind == "solid") else "none"
        segs = props.get("segments") or []
        parts = []
        for seg in segs:
            pts = seg.get("points") or []
            if not pts:
                continue
            d_cmds = []
            for i, p in enumerate(pts):
                px = x + float(p.get("x", 0))
                py = y + float(p.get("y", 0))
                d_cmds.append(f"{'M' if i == 0 else 'L'} {px:.1f} {py:.1f}")
            if len(pts) == 1:
                parts.append(f'<circle cx="{x + float(pts[0].get("x", 0)):.1f}" cy="{y + float(pts[0].get("y", 0)):.1f}" r="{w/2:.1f}" fill="{color}" opacity="{op:.2f}"/>')
            else:
                z = " Z" if (not is_hl and props.get("isClosed")) else ""
                parts.append(
                    f'<path d="{" ".join(d_cmds)}{z}" fill="{fill}" stroke="{color}" '
                    f'stroke-width="{w:.1f}" stroke-linecap="round" stroke-linejoin="round" '
                    f'opacity="{op:.2f}"{_dash_attr(dash, w) if not is_hl else ""}/>'
                )
        return "".join(parts)

    elif t == "text":
        txt = props.get("text", "")
        w = float(props.get("w", 200) or 200)
        scale = float(props.get("scale", 1.0) or 1.0)
        align = props.get("align", "start")
        cx, cy = x + w / 2.0, y + 16.0
        elem = _render_text_block(x, y, w, txt, color, size_key, scale, align, canvas_w)

    elif t == "geo":
        w = float(props.get("w", 0) or 0)
        h = float(props.get("h", 0) or 0) + float(props.get("growY", 0) or 0)
        geo = props.get("geo", "rectangle")
        fill = _fill_attr(fill_kind, color)
        fop = ' fill-opacity="0.22"' if fill_kind in ("solid", "pattern") else ""
        stroke_style = f'fill="{fill}"{fop} stroke="{color}" stroke-width="{sw:.1f}" stroke-linejoin="round"{_dash_attr(dash, sw)}'
        cx, cy = x + w / 2.0, y + h / 2.0
        if geo in ("ellipse", "oval"):
            elem = f'<ellipse cx="{cx:.1f}" cy="{cy:.1f}" rx="{max(1, w/2):.1f}" ry="{max(1, h/2):.1f}" {stroke_style}/>'
        elif geo == "triangle":
            pts = f"{x+w/2:.1f},{y:.1f} {x+w:.1f},{y+h:.1f} {x:.1f},{y+h:.1f}"
            elem = f'<polygon points="{pts}" {stroke_style}/>'
        elif geo in ("diamond", "rhombus"):
            pts = f"{x+w/2:.1f},{y:.1f} {x+w:.1f},{y+h/2:.1f} {x+w/2:.1f},{y+h:.1f} {x:.1f},{y+h/2:.1f}"
            elem = f'<polygon points="{pts}" {stroke_style}/>'
        elif geo == "x-box":
            elem = (
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" {stroke_style}/>'
                f'<line x1="{x:.1f}" y1="{y:.1f}" x2="{x+w:.1f}" y2="{y+h:.1f}" stroke="{color}" stroke-width="{sw:.1f}"/>'
                f'<line x1="{x+w:.1f}" y1="{y:.1f}" x2="{x:.1f}" y2="{y+h:.1f}" stroke="{color}" stroke-width="{sw:.1f}"/>'
            )
        else:
            rx = 12 if geo == "cloud" else 3
            elem = f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" {stroke_style}/>'
        lbl = props.get("text", "")
        if lbl:
            lc = _color(props.get("labelColor", props.get("color", "black")))
            elem += _render_text_block(x + 6, y + h / 2.0 - 12, max(10, w - 12), lbl, lc, size_key, 1.0, props.get("align", "middle"), canvas_w)

    elif t == "arrow":
        st = props.get("start") or {}
        en = props.get("end") or {}
        if st.get("type") == "point" or "x" in st:
            sx, sy = x + float(st.get("x", 0)), y + float(st.get("y", 0))
        else:
            sx, sy = x, y
        if en.get("type") == "point" or "x" in en:
            ex, ey = x + float(en.get("x", 0)), y + float(en.get("y", 0))
        else:
            ex, ey = x, y
        bend = float(props.get("bend", 0) or 0)
        mx, my = (sx + ex) / 2.0, (sy + ey) / 2.0
        if abs(bend) > 0.5:
            dx, dy = ex - sx, ey - sy
            ln = math.hypot(dx, dy) or 1.0
            nx, ny = -dy / ln, dx / ln
            qx, qy = mx + nx * bend * 2.0, my + ny * bend * 2.0
            path = f'<path d="M {sx:.1f} {sy:.1f} Q {qx:.1f} {qy:.1f} {ex:.1f} {ey:.1f}" fill="none" stroke="{color}" stroke-width="{sw:.1f}" stroke-linecap="round"{_dash_attr(dash, sw)}/>'
            start_head = _arrowhead_path(qx, qy, sx, sy, color, sw, props.get("arrowheadStart", "none"))
            end_head = _arrowhead_path(qx, qy, ex, ey, color, sw, props.get("arrowheadEnd", "arrow"))
        else:
            path = f'<line x1="{sx:.1f}" y1="{sy:.1f}" x2="{ex:.1f}" y2="{ey:.1f}" stroke="{color}" stroke-width="{sw:.1f}" stroke-linecap="round"{_dash_attr(dash, sw)}/>'
            start_head = _arrowhead_path(ex, ey, sx, sy, color, sw, props.get("arrowheadStart", "none"))
            end_head = _arrowhead_path(sx, sy, ex, ey, color, sw, props.get("arrowheadEnd", "arrow"))
        elem = path + start_head + end_head
        lbl = props.get("text", "")
        if lbl:
            lc = _color(props.get("labelColor", props.get("color", "black")))
            elem += _render_text_block(mx - 80, my - 16, 160, lbl, lc, size_key, 0.9, "middle", canvas_w)

    elif t == "line":
        pts_dict = props.get("points") or {}
        pts = sorted(pts_dict.values(), key=lambda p: str(p.get("index", "")))
        if len(pts) >= 2:
            d_cmds = [f"{'M' if i == 0 else 'L'} {x + float(p.get('x', 0)):.1f} {y + float(p.get('y', 0)):.1f}" for i, p in enumerate(pts)]
            elem = f'<path d="{" ".join(d_cmds)}" fill="none" stroke="{color}" stroke-width="{sw:.1f}" stroke-linecap="round" stroke-linejoin="round"{_dash_attr(dash, sw)}/>'

    elif t == "note":
        w, h = 200.0, 200.0
        bg = _color(props.get("color", "yellow"), "#fff3bf")
        elem = f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="6" fill="{bg}" fill-opacity="0.88" stroke="#555" stroke-width="1.5"/>'
        elem += _render_text_block(x + 10, y + 12, w - 20, props.get("text", ""), "#1d1d1d", size_key, 0.9, props.get("align", "middle"), canvas_w)

    if not elem:
        return ""
    attrs = []
    if opacity < 0.99:
        attrs.append(f'opacity="{opacity:.2f}"')
    if abs(rot) > 0.001:
        deg = math.degrees(rot)
        attrs.append(f'transform="rotate({deg:.2f} {cx:.1f} {cy:.1f})"')
    if attrs:
        return f'<g {" ".join(attrs)}>{elem}</g>'
    return elem


def render_annotated_slide_png(
    slide_svg_path: Path,
    slide_w: float,
    slide_h: float,
    shapes: list[dict[str, Any]],
    out_png: Path,
    target_w: int = 1280,
    target_h: int = 720,
    fit_canvas: bool = True,
) -> None:
    """Render slide SVG + tldraw overlay SVG onto white PNG (optionally letterboxed to 1280x720)."""
    tmp_base = out_png.with_suffix(".base.png")
    cw, ch = tldraw_canvas_size(slide_w, slide_h)
    if fit_canvas:
        scale = min(target_w / max(slide_w, 1), target_h / max(slide_h, 1))
        rw = max(2, int(round(slide_w * scale)))
        rh = max(2, int(round(slide_h * scale)))
    else:
        rw = target_w
        rh = max(2, int(round(target_w * slide_h / max(slide_w, 1))))

    r = subprocess.run(
        ["rsvg-convert", "--unlimited", "-w", str(rw), "-h", str(rh), "-b", "#ffffff", "-o", str(tmp_base), str(slide_svg_path)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        # Fallback: sanitize external/bad XML or render a clean placeholder slide noting source SVG issue
        try:
            raw_svg = slide_svg_path.read_text(encoding="utf-8", errors="replace")
            raw_svg = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw_svg)
            fixed_svg = slide_svg_path.with_suffix(".fixed.svg")
            fixed_svg.write_text(raw_svg, encoding="utf-8")
            r2 = subprocess.run(
                ["rsvg-convert", "--unlimited", "-w", str(rw), "-h", str(rh), "-b", "#ffffff", "-o", str(tmp_base), str(fixed_svg)],
                capture_output=True, text=True,
            )
            fixed_svg.unlink(missing_ok=True)
            if r2.returncode != 0:
                raise RuntimeError(r2.stderr)
        except Exception:
            Image.new("RGB", (rw, rh), (255, 255, 255)).save(tmp_base, "PNG")
    base_img = Image.open(tmp_base).convert("RGBA")
    tmp_base.unlink(missing_ok=True)

    if shapes:
        overlay_body = "".join(shape_to_svg(s, cw) for s in shapes)
        if overlay_body:
            overlay_svg = (
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<svg xmlns="http://www.w3.org/2000/svg" width="{rw}" height="{rh}" viewBox="0 0 {cw:.2f} {ch:.2f}">'
                f'{overlay_body}</svg>'
            )
            tmp_ov_svg = out_png.with_suffix(".ov.svg")
            tmp_ov_png = out_png.with_suffix(".ov.png")
            tmp_ov_svg.write_text(overlay_svg, encoding="utf-8")
            subprocess.run(
                ["rsvg-convert", "-w", str(rw), "-h", str(rh), "-o", str(tmp_ov_png), str(tmp_ov_svg)],
                check=True,
            )
            ov_img = Image.open(tmp_ov_png).convert("RGBA")
            base_img = Image.alpha_composite(base_img, ov_img)
            tmp_ov_svg.unlink(missing_ok=True)
            tmp_ov_png.unlink(missing_ok=True)

    if fit_canvas:
        canvas = Image.new("RGB", (target_w, target_h), (255, 255, 255))
        ox = (target_w - base_img.width) // 2
        oy = (target_h - base_img.height) // 2
        canvas.paste(base_img.convert("RGB"), (ox, oy))
        canvas.save(out_png, "PNG", optimize=True)
    else:
        base_img.convert("RGB").save(out_png, "PNG", optimize=True)


def has_real_webcam_video(webcams_path: Path, duration: float) -> bool:
    """Return True if webcams.webm contains non-blank camera frames."""
    if not webcams_path.exists() or duration <= 5:
        return False
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(webcams_path)],
        capture_output=True, text=True,
    )
    if not probe.stdout.strip():
        return False
    for frac in (0.15, 0.35, 0.55, 0.75, 0.9):
        t = duration * frac
        tmp = webcams_path.parent / f"_wcheck_{int(t)}.png"
        subprocess.run(
            ["ffmpeg", "-y", "-ss", f"{t:.1f}", "-i", str(webcams_path), "-frames:v", "1", str(tmp)],
            capture_output=True,
        )
        if tmp.exists():
            im = Image.open(tmp).convert("RGB")
            st = ImageStat.Stat(im)
            tmp.unlink(missing_ok=True)
            if max(st.stddev) > 6.0:
                return True
    return False


def get_media_duration(path: Path) -> float:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0

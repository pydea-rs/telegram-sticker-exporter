#!/usr/bin/env python3
"""Unified CLI app to export Telegram sticker sets and convert .tgs animations to categorized media."""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, TypeVar

import cairo
from PIL import Image, ImageDraw

try:
    from decouple import Config as DecoupleConfig
    from decouple import RepositoryEnv
    from decouple import config as decouple_config
except ImportError:  # pragma: no cover - optional if env var / --token is used
    DecoupleConfig = None
    RepositoryEnv = None
    decouple_config = None


API_BASE = "https://api.telegram.org"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
T = TypeVar("T")


def load_default_token() -> str:
    """Load TELEGRAM_BOT_TOKEN from local .env (script dir or CWD) or environment."""
    local_env = Path(__file__).resolve().with_name(".env")
    if DecoupleConfig is not None and RepositoryEnv is not None and local_env.is_file():
        return str(DecoupleConfig(RepositoryEnv(str(local_env)))("TELEGRAM_BOT_TOKEN", default=""))
    if decouple_config is not None:
        return str(decouple_config("TELEGRAM_BOT_TOKEN", default=""))
    return os.environ.get("TELEGRAM_BOT_TOKEN", "")


# ---------------------------------------------------------------------------
# Step 1: Telegram Bot API sticker export with retries & categorization
# ---------------------------------------------------------------------------


def extract_set_name(set_or_url: str) -> str:
    """Return the sticker set short name from either a name or a t.me/addstickers URL."""
    value = set_or_url.strip()
    if not value:
        raise ValueError("Sticker set name or URL cannot be empty.")

    if "://" in value or value.startswith("t.me/") or value.startswith("telegram.me/"):
        normalized = value if "://" in value else f"https://{value}"
        parsed = urllib.parse.urlparse(normalized)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "addstickers":
            return parts[1]
        if len(parts) == 1:
            return parts[0]
        raise ValueError(f"Could not extract sticker set name from URL: {set_or_url}")

    return value.strip("/")


def retry_network_call(
    action: Callable[[], T],
    label: str,
    max_attempts: int = 5,
    base_delay: float = 1.0,
) -> T:
    """Run a network operation with exponential backoff on transient TLS/network errors."""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return action()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_attempts:
                delay = base_delay * (2 ** (attempt - 1))
                print(
                    f"  [retry {attempt}/{max_attempts - 1}] {label} HTTP {exc.code}; waiting {delay:.1f}s...",
                    file=sys.stderr,
                )
                time.sleep(delay)
                last_exc = RuntimeError(f"{label} failed (HTTP {exc.code}): {body}")
                continue
            raise RuntimeError(f"{label} failed (HTTP {exc.code}): {body}") from exc
        except (urllib.error.URLError, ssl.SSLError, TimeoutError, ConnectionError, OSError) as exc:
            if attempt < max_attempts:
                delay = base_delay * (2 ** (attempt - 1))
                print(
                    f"  [retry {attempt}/{max_attempts - 1}] {label} network error ({exc}); waiting {delay:.1f}s...",
                    file=sys.stderr,
                )
                time.sleep(delay)
                last_exc = RuntimeError(f"Network error during {label}: {exc}")
                continue
            raise RuntimeError(f"Network error during {label}: {exc}") from exc

    raise last_exc or RuntimeError(f"{label} failed after {max_attempts} attempts.")


def api_get_json(token: str, method: str, params: dict[str, str]) -> dict[str, Any]:
    """Call a Telegram Bot API GET method and return its parsed 'result' payload."""
    query = urllib.parse.urlencode(params)
    url = f"{API_BASE}/bot{token}/{method}?{query}"

    def _call() -> dict[str, Any]:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not payload.get("ok"):
            description = payload.get("description", "Unknown API error")
            raise RuntimeError(f"Telegram API {method} returned ok=false: {description}")
        return payload["result"]

    return retry_network_call(_call, f"Telegram API {method}")


def download_file(token: str, file_path: str, dest: Path) -> None:
    """Download a file prepared by getFile atomically to the destination path."""
    encoded_path = urllib.parse.quote(file_path.lstrip("/"), safe="/")
    url = f"{API_BASE}/file/bot{token}/{encoded_path}"
    tmp_dest = dest.with_name(f".{dest.name}.part")

    def _download() -> None:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
        tmp_dest.write_bytes(data)
        tmp_dest.replace(dest)

    try:
        retry_network_call(_download, f"download {file_path}")
    finally:
        if tmp_dest.exists():
            tmp_dest.unlink()


def infer_extension(sticker: dict[str, Any], file_path: str = "") -> str:
    """Determine the sticker file extension from Telegram's file_path or sticker flags."""
    suffix = Path(file_path).suffix.lower() if file_path else ""
    if suffix:
        return suffix
    if sticker.get("is_video"):
        return ".webm"
    if sticker.get("is_animated"):
        return ".tgs"
    return ".webp"


def raw_category_subdir(ext: str, media_subdir: str = "media") -> tuple[str, str]:
    """Return (category_name, relative_subdir) for a downloaded sticker file extension."""
    ext = ext.lower()
    if ext == ".tgs":
        return "tgs", "tgs"
    if ext in (".webm", ".mp4"):
        return "video", f"{media_subdir}/videos"
    if ext == ".gif":
        return "gif", f"{media_subdir}/gifs"
    return "image", f"{media_subdir}/images"


def converted_category_subdir(fmt: str, media_subdir: str = "media") -> str:
    """Return relative output subdirectory under pack_dir for a converted .tgs format."""
    mapping = {
        "gif": f"{media_subdir}/gifs",
        "png": f"{media_subdir}/images",
        "webp": f"{media_subdir}/webp",
        "frames": f"{media_subdir}/frames",
    }
    return mapping.get(fmt, media_subdir)


def export_sticker_set(
    token: str,
    set_name: str,
    output_root: Path,
    media_subdir: str = "media",
    unpack_tgs: bool = False,
    overwrite: bool = False,
) -> tuple[Path, dict[str, Any]]:
    """Fetch a sticker set and download all stickers into categorized folders + metadata.json."""
    sticker_set = api_get_json(token, "getStickerSet", {"name": set_name})
    stickers = sticker_set.get("stickers", [])
    if not stickers:
        raise RuntimeError(f"Sticker set '{set_name}' returned no stickers.")

    pack_dir = output_root / set_name
    pack_dir.mkdir(parents=True, exist_ok=True)

    exported_items: list[dict[str, Any]] = []
    total = len(stickers)
    print(f"Found {total} stickers in '{sticker_set.get('title', set_name)}' ({set_name}).")

    for idx, sticker in enumerate(stickers, start=1):
        file_id = sticker["file_id"]
        unique_id = sticker.get("file_unique_id", f"item_{idx:03d}")
        predicted_ext = infer_extension(sticker)
        category, rel_dir = raw_category_subdir(predicted_ext, media_subdir=media_subdir)
        filename = f"{idx:03d}_{unique_id}{predicted_ext}"
        dest_dir = pack_dir / rel_dir
        dest_file = dest_dir / filename
        legacy_flat_file = pack_dir / filename

        reused = False
        if not overwrite:
            if dest_file.is_file() and dest_file.stat().st_size > 0:
                reused = True
            elif legacy_flat_file.is_file() and legacy_flat_file.stat().st_size > 0:
                dest_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(legacy_flat_file), str(dest_file))
                reused = True

        if reused:
            ext = predicted_ext
            status_verb = "Reused"
        else:
            file_info = api_get_json(token, "getFile", {"file_id": file_id})
            remote_path = file_info.get("file_path")
            if not remote_path:
                raise RuntimeError(
                    f"getFile did not return a file_path for sticker #{idx} ({file_id})."
                )
            ext = infer_extension(sticker, remote_path)
            category, rel_dir = raw_category_subdir(ext, media_subdir=media_subdir)
            filename = f"{idx:03d}_{unique_id}{ext}"
            dest_dir = pack_dir / rel_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / filename
            download_file(token, remote_path, dest_file)
            status_verb = "Downloaded"

        rel_file_path = str(dest_file.relative_to(pack_dir))
        lottie_json_rel: str | None = None
        if unpack_tgs and ext == ".tgs":
            lottie_json_path = dest_dir / f"{idx:03d}_{unique_id}.lottie.json"
            lottie_json_path.write_bytes(gzip.decompress(dest_file.read_bytes()))
            lottie_json_rel = str(lottie_json_path.relative_to(pack_dir))

        media_files = [] if ext == ".tgs" else [rel_file_path]
        exported_items.append(
            {
                "index": idx,
                "category": category,
                "file": rel_file_path,
                "lottie_json": lottie_json_rel,
                "media_files": media_files,
                "emoji": sticker.get("emoji"),
                "type": sticker.get("type"),
                "width": sticker.get("width"),
                "height": sticker.get("height"),
                "is_animated": bool(sticker.get("is_animated")),
                "is_video": bool(sticker.get("is_video")),
                "file_id": file_id,
                "file_unique_id": sticker.get("file_unique_id"),
                "file_size": sticker.get("file_size"),
            }
        )
        print(f"  [{idx}/{total}] {status_verb} {rel_file_path} ({sticker.get('emoji', '')})")

    metadata = {
        "name": sticker_set.get("name", set_name),
        "title": sticker_set.get("title"),
        "sticker_type": sticker_set.get("sticker_type"),
        "count": total,
        "stickers": exported_items,
    }
    write_metadata(pack_dir, metadata)
    return pack_dir, metadata


def write_metadata(pack_dir: Path, metadata: dict[str, Any]) -> None:
    """Persist metadata.json cleanly to the pack directory."""
    (pack_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Step 2: .tgs (Lottie vector JSON) -> GIF / WebP / PNG rendering
# ---------------------------------------------------------------------------


def load_tgs(path: Path) -> dict[str, Any]:
    """Load a .tgs (gzip-compressed) or raw .json Lottie file."""
    raw = path.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def cubic_bezier_1d(t: float, p0: float, p1: float, p2: float, p3: float) -> float:
    """Evaluate a 1D cubic Bezier curve at parameter t in [0, 1]."""
    u = 1.0 - t
    return (u * u * u) * p0 + 3 * (u * u) * t * p1 + 3 * u * (t * t) * p2 + (t * t * t) * p3


def solve_bezier_easing(x: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """Solve Lottie keyframe easing curve x(t) = x for y(t)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(18):
        mid = 0.5 * (lo + hi)
        if cubic_bezier_1d(mid, 0.0, x1, x2, 1.0) < x:
            lo = mid
        else:
            hi = mid
    t = 0.5 * (lo + hi)
    return cubic_bezier_1d(t, 0.0, y1, y2, 1.0)


def _as_list(val: Any) -> list[float]:
    if isinstance(val, (int, float)):
        return [float(val)]
    return [float(v) for v in val]


def _scalar(val: Any, default: float = 0.0) -> float:
    if isinstance(val, list):
        return float(val[0]) if val else default
    return float(val) if val is not None else default


def _ease_component(ease: dict[str, Any], axis: str, dim: int) -> float:
    val = ease[axis]
    if isinstance(val, list):
        return float(val[min(dim, len(val) - 1)])
    return float(val)


def eval_prop(prop: Any, frame: float, default: Any = 0.0) -> Any:
    """Evaluate a static or keyframed Lottie property at a given frame."""
    if prop is None:
        return default
    if not isinstance(prop, dict):
        return prop
    if prop.get("a", 0) == 0 or not isinstance(prop.get("k"), list):
        return prop.get("k", default)

    keyframes = prop["k"]
    if not keyframes:
        return default
    if not isinstance(keyframes[0], dict):
        return keyframes

    if frame <= keyframes[0].get("t", 0.0):
        return keyframes[0].get("s", default)

    for idx in range(len(keyframes) - 1):
        kf = keyframes[idx]
        nxt = keyframes[idx + 1]
        t0 = float(kf.get("t", 0.0))
        t1 = float(nxt.get("t", t0))
        if frame < t1:
            if kf.get("h") == 1 or t1 <= t0:
                return kf.get("s", default)

            s_val = _as_list(kf.get("s", default))
            e_val = _as_list(kf.get("e", nxt.get("s", s_val)))
            raw_u = (frame - t0) / (t1 - t0)

            out_ease = kf.get("o")
            in_ease = kf.get("i")
            to_tan = kf.get("to")
            ti_tan = kf.get("ti")

            if to_tan is not None and ti_tan is not None and len(s_val) >= 2:
                if out_ease and in_ease:
                    u = solve_bezier_easing(
                        raw_u,
                        _ease_component(out_ease, "x", 0),
                        _ease_component(out_ease, "y", 0),
                        _ease_component(in_ease, "x", 0),
                        _ease_component(in_ease, "y", 0),
                    )
                else:
                    u = raw_u
                result = []
                for dim in range(len(s_val)):
                    p0 = s_val[dim]
                    p3 = e_val[dim]
                    p1 = p0 + float(to_tan[dim])
                    p2 = p3 + float(ti_tan[dim])
                    result.append(cubic_bezier_1d(u, p0, p1, p2, p3))
                return result if isinstance(kf.get("s"), list) else result[0]

            result = []
            for dim in range(len(s_val)):
                if out_ease and in_ease:
                    u = solve_bezier_easing(
                        raw_u,
                        _ease_component(out_ease, "x", dim),
                        _ease_component(out_ease, "y", dim),
                        _ease_component(in_ease, "x", dim),
                        _ease_component(in_ease, "y", dim),
                    )
                else:
                    u = raw_u
                result.append(s_val[dim] + (e_val[dim] - s_val[dim]) * u)
            return result if isinstance(kf.get("s"), list) else result[0]

    last = keyframes[-1]
    return last.get("s", last.get("e", default))


def apply_transform(ctx: cairo.Context, ks: dict[str, Any], frame: float) -> float:
    """Apply a Lottie transform dictionary to a Cairo context and return opacity [0, 1]."""
    pos = eval_prop(ks.get("p"), frame, [0.0, 0.0])
    anc = eval_prop(ks.get("a"), frame, [0.0, 0.0])
    scl = eval_prop(ks.get("s"), frame, [100.0, 100.0])
    rot = _scalar(eval_prop(ks.get("r"), frame, 0.0), 0.0)
    opc = _scalar(eval_prop(ks.get("o"), frame, 100.0), 100.0) / 100.0
    skw = _scalar(eval_prop(ks.get("sk"), frame, 0.0), 0.0)
    ska = _scalar(eval_prop(ks.get("sa"), frame, 0.0), 0.0)

    sx = float(scl[0]) / 100.0
    sy = float(scl[1]) / 100.0
    if abs(sx) < 1e-6 or abs(sy) < 1e-6:
        return 0.0

    ctx.translate(float(pos[0]), float(pos[1]))
    if rot != 0.0:
        ctx.rotate(math.radians(rot))
    if skw != 0.0:
        rad_skw = math.radians(skw)
        rad_ska = math.radians(ska)
        if rad_ska != 0.0:
            ctx.rotate(-rad_ska)
        ctx.transform(cairo.Matrix(1.0, 0.0, -math.tan(rad_skw), 1.0, 0.0, 0.0))
        if rad_ska != 0.0:
            ctx.rotate(rad_ska)
    if sx != 1.0 or sy != 1.0:
        ctx.scale(sx, sy)
    ctx.translate(-float(anc[0]), -float(anc[1]))
    return max(0.0, min(1.0, opc))


def append_lottie_path(ctx: cairo.Context, shape_data: dict[str, Any], frame: float) -> None:
    """Append a Lottie bezier path ('sh') to the current Cairo path."""
    path_obj = eval_prop(shape_data.get("ks"), frame, {})
    vertices = path_obj.get("v", [])
    in_pts = path_obj.get("i", [])
    out_pts = path_obj.get("o", [])
    closed = bool(path_obj.get("c", False))
    n = len(vertices)
    if n == 0 or len(in_pts) < n or len(out_pts) < n:
        return

    ctx.move_to(float(vertices[0][0]), float(vertices[0][1]))
    seg_count = n if closed else n - 1
    for i in range(seg_count):
        j = (i + 1) % n
        vx, vy = float(vertices[i][0]), float(vertices[i][1])
        nx, ny = float(vertices[j][0]), float(vertices[j][1])
        ox, oy = float(out_pts[i][0]), float(out_pts[i][1])
        ix, iy = float(in_pts[j][0]), float(in_pts[j][1])
        if ox == 0.0 and oy == 0.0 and ix == 0.0 and iy == 0.0:
            ctx.line_to(nx, ny)
        else:
            ctx.curve_to(vx + ox, vy + oy, nx + ix, ny + iy, nx, ny)
    if closed:
        ctx.close_path()


def render_shape_items(ctx: cairo.Context, items: list[dict[str, Any]], frame: float) -> None:
    """Render a list of Lottie shape items bottom-to-top, matching Lottie stack order."""
    pending_paths: list[dict[str, Any]] = []
    paints: list[dict[str, Any]] = []
    sub_groups: list[dict[str, Any]] = []
    group_tr: dict[str, Any] | None = None

    for item in items:
        if item.get("hd"):
            continue
        ty = item.get("ty")
        if ty == "tr":
            group_tr = item
        elif ty == "sh":
            pending_paths.append(item)
        elif ty in ("fl", "st"):
            paints.append(item)
        elif ty == "gr":
            sub_groups.append(item)

    ctx.save()
    group_alpha = apply_transform(ctx, group_tr, frame) if group_tr else 1.0
    if group_alpha <= 0.0:
        ctx.restore()
        return

    use_alpha_group = group_alpha < 0.999 and (len(sub_groups) + len(paints) > 1)
    if use_alpha_group:
        ctx.push_group()

    alpha_mult = 1.0 if use_alpha_group else group_alpha

    for item in reversed(items):
        if item.get("hd"):
            continue
        ty = item.get("ty")
        if ty == "gr":
            render_shape_items(ctx, item.get("it", []), frame)
        elif ty == "fl" and pending_paths:
            color = eval_prop(item.get("c"), frame, [0.0, 0.0, 0.0, 1.0])
            fill_op = _scalar(eval_prop(item.get("o"), frame, 100.0), 100.0) / 100.0
            a = (float(color[3]) if len(color) > 3 else 1.0) * fill_op * alpha_mult
            if a <= 0.0:
                continue
            ctx.new_path()
            for sh in pending_paths:
                append_lottie_path(ctx, sh, frame)
            ctx.set_fill_rule(
                cairo.FillRule.EVEN_ODD if item.get("r") == 2 else cairo.FillRule.WINDING
            )
            ctx.set_source_rgba(float(color[0]), float(color[1]), float(color[2]), a)
            ctx.fill()
        elif ty == "st" and pending_paths:
            color = eval_prop(item.get("c"), frame, [0.0, 0.0, 0.0, 1.0])
            stroke_op = _scalar(eval_prop(item.get("o"), frame, 100.0), 100.0) / 100.0
            width = _scalar(eval_prop(item.get("w"), frame, 1.0), 1.0)
            a = (float(color[3]) if len(color) > 3 else 1.0) * stroke_op * alpha_mult
            if a <= 0.0 or width <= 0.0:
                continue
            ctx.new_path()
            for sh in pending_paths:
                append_lottie_path(ctx, sh, frame)
            ctx.set_line_width(width)
            ctx.set_source_rgba(float(color[0]), float(color[1]), float(color[2]), a)
            ctx.stroke()

    if use_alpha_group:
        ctx.pop_group_to_source()
        ctx.paint_with_alpha(group_alpha)

    ctx.restore()


def apply_layer_chain(
    ctx: cairo.Context,
    layer: dict[str, Any],
    layers_by_ind: dict[int, dict[str, Any]],
    frame: float,
    visited: set[int] | None = None,
) -> float:
    """Apply parent layer transforms (avoiding self-parent loops) and this layer's transform."""
    if visited is None:
        visited = set()
    ind = layer.get("ind")
    if ind is not None:
        visited.add(ind)

    parent_id = layer.get("parent")
    if parent_id is not None and parent_id not in visited and parent_id in layers_by_ind:
        apply_layer_chain(ctx, layers_by_ind[parent_id], layers_by_ind, frame, visited)

    return apply_transform(ctx, layer.get("ks", {}), frame)


def render_frame(doc: dict[str, Any], frame: float, scale: float = 1.0) -> Image.Image:
    """Render a single Lottie frame to an RGBA PIL Image."""
    w = max(1, int(round(float(doc.get("w", 512)) * scale)))
    h = max(1, int(round(float(doc.get("h", 512)) * scale)))

    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    ctx = cairo.Context(surface)
    if scale != 1.0:
        ctx.scale(scale, scale)

    layers = doc.get("layers", [])
    layers_by_ind = {layer["ind"]: layer for layer in layers if "ind" in layer}

    for layer in reversed(layers):
        if layer.get("hd") or layer.get("ty") != 4:
            continue
        ip = float(layer.get("ip", 0.0))
        op = float(layer.get("op", 0.0))
        if not (ip <= frame < op):
            continue

        ctx.save()
        layer_alpha = apply_layer_chain(ctx, layer, layers_by_ind, frame)
        if layer_alpha > 0.0:
            if layer_alpha < 0.999:
                ctx.push_group()
            render_shape_items(ctx, layer.get("shapes", []), frame)
            if layer_alpha < 0.999:
                ctx.pop_group_to_source()
                ctx.paint_with_alpha(layer_alpha)
        ctx.restore()

    surface.flush()
    return Image.frombuffer("RGBA", (w, h), surface.get_data(), "raw", "BGRA", 0, 1).copy()


def rgba_to_gif_frame(img: Image.Image) -> Image.Image:
    """Convert an RGBA image to a palette GIF frame preserving clean transparency."""
    alpha = img.getchannel("A")
    rgb = img.convert("RGB").quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    palette = rgb.getpalette() or [0] * 768
    new_palette = [0, 0, 0] + palette[: 255 * 3]
    shifted = Image.eval(rgb, lambda p: p + 1)
    transparent_mask = alpha.point(lambda a: 255 if a < 128 else 0)
    shifted.paste(0, mask=transparent_mask)
    shifted.putpalette(new_palette)
    shifted.info["transparency"] = 0
    return shifted


def render_tgs_file(
    tgs_path: Path,
    pack_dir: Path,
    fmt: str = "gif",
    media_subdir: str = "media",
    scale: float = 1.0,
    fps_override: float | None = None,
    custom_out_dir: Path | None = None,
) -> list[Path]:
    """Render one .tgs file into categorized media folder(s)."""
    doc = load_tgs(tgs_path)
    fr = float(doc.get("fr", 30.0))
    ip = float(doc.get("ip", 0.0))
    op = float(doc.get("op", ip + 1.0))
    target_fps = fps_override or fr
    step = fr / target_fps
    duration_ms = max(20, int(round(1000.0 / target_fps)))

    frames: list[Image.Image] = []
    f = ip
    while f < op - 1e-6:
        frames.append(render_frame(doc, f, scale=scale))
        f += step
    if not frames:
        frames.append(render_frame(doc, ip, scale=scale))

    stem = tgs_path.stem
    outputs: list[Path] = []

    def _dest_dir(sub_fmt: str) -> Path:
        base = custom_out_dir if custom_out_dir is not None else pack_dir / converted_category_subdir(sub_fmt, media_subdir)
        base.mkdir(parents=True, exist_ok=True)
        return base

    if fmt in ("gif", "all"):
        gif_path = _dest_dir("gif") / f"{stem}.gif"
        gif_frames = [rgba_to_gif_frame(im) for im in frames]
        gif_frames[0].save(
            gif_path,
            save_all=True,
            append_images=gif_frames[1:],
            duration=duration_ms,
            loop=0,
            disposal=2,
            transparency=0,
        )
        outputs.append(gif_path)

    if fmt in ("webp", "all"):
        webp_path = _dest_dir("webp") / f"{stem}.webp"
        frames[0].save(
            webp_path,
            save_all=True,
            append_images=frames[1:],
            duration=duration_ms,
            loop=0,
        )
        outputs.append(webp_path)

    if fmt in ("png", "all"):
        png_path = _dest_dir("png") / f"{stem}.png"
        frames[0].save(png_path)
        outputs.append(png_path)

    if fmt == "frames":
        frames_dir = _dest_dir("frames") / stem
        frames_dir.mkdir(parents=True, exist_ok=True)
        for idx, im in enumerate(frames):
            fp = frames_dir / f"frame_{idx:03d}.png"
            im.save(fp)
            outputs.append(fp)

    return outputs


def generate_contact_sheets(
    tgs_files: list[Path],
    out_dir: Path,
    per_sheet: int = 25,
    cols: int = 5,
    cell_size: int = 180,
) -> list[Path]:
    """Generate numbered PNG contact sheet(s) showing a representative frame of each .tgs."""
    if not tgs_files:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    sheets: list[Path] = []

    for start in range(0, len(tgs_files), per_sheet):
        batch = tgs_files[start : start + per_sheet]
        rows = (len(batch) + cols - 1) // cols
        sheet = Image.new("RGBA", (cols * cell_size, rows * cell_size), (245, 245, 248, 255))
        draw = ImageDraw.Draw(sheet)

        for offset, tgs_path in enumerate(batch):
            doc = load_tgs(tgs_path)
            mid_frame = (float(doc.get("ip", 0)) + float(doc.get("op", 1))) * 0.4
            im = render_frame(doc, mid_frame, scale=150.0 / float(doc.get("w", 512)))
            row, col = divmod(offset, cols)
            x0, y0 = col * cell_size, row * cell_size
            sheet.alpha_composite(im, (x0 + 15, y0 + 22))
            draw.rectangle([x0, y0, x0 + cell_size - 1, y0 + cell_size - 1], outline=(215, 215, 222, 255))
            draw.text((x0 + 8, y0 + 5), f"#{start + offset + 1:02d}", fill=(40, 40, 40, 255))

        sheet_idx = (start // per_sheet) + 1
        sheet_path = out_dir / f"contact_sheet_{sheet_idx:02d}.png"
        sheet.save(sheet_path)
        sheets.append(sheet_path)

    return sheets


# ---------------------------------------------------------------------------
# Unified pipeline orchestration
# ---------------------------------------------------------------------------


def find_tgs_files(pack_dir: Path) -> list[Path]:
    """Find .tgs files in pack_dir/tgs/ or directly in pack_dir."""
    tgs_dir = pack_dir / "tgs"
    if tgs_dir.is_dir():
        found = sorted(tgs_dir.glob("*.tgs"))
        if found:
            return found
    return sorted(pack_dir.glob("*.tgs"))


def convert_pack_tgs(
    pack_dir: Path,
    media_subdir: str,
    fmt: str,
    scale: float,
    fps_override: float | None,
    make_sheet: bool = False,
    metadata: dict[str, Any] | None = None,
    custom_out_dir: Path | None = None,
) -> dict[str, list[Path]]:
    """Convert all .tgs files in pack_dir into categorized media subfolders."""
    tgs_files = find_tgs_files(pack_dir)
    if not tgs_files:
        print("  No .tgs files to convert (pack contains static/video stickers only).")
        return {}

    rendered_map: dict[str, list[Path]] = {}
    total = len(tgs_files)
    for idx, tgs_file in enumerate(tgs_files, start=1):
        outs = render_tgs_file(
            tgs_path=tgs_file,
            pack_dir=pack_dir,
            fmt=fmt,
            media_subdir=media_subdir,
            scale=scale,
            fps_override=fps_override,
            custom_out_dir=custom_out_dir,
        )
        rendered_map[tgs_file.name] = outs
        rel_outs = [
            str(p.relative_to(pack_dir)) if p.is_relative_to(pack_dir) else p.name
            for p in outs
        ]
        label = rel_outs[0] if fmt != "frames" else f"{tgs_file.stem}/ ({len(outs)} frames)"
        if fmt == "all":
            label = ", ".join(rel_outs)
        print(f"  [{idx}/{total}] {tgs_file.name} -> {label}")

    if make_sheet:
        sheet_dir = custom_out_dir if custom_out_dir is not None else pack_dir / media_subdir / "sheets"
        sheets = generate_contact_sheets(tgs_files, sheet_dir)
        for sheet_path in sheets:
            print(f"  Saved preview sheet: {sheet_path.relative_to(pack_dir) if sheet_path.is_relative_to(pack_dir) else sheet_path}")

    if metadata is not None:
        for item in metadata.get("stickers", []):
            file_name = Path(str(item.get("file", ""))).name
            outs = rendered_map.get(file_name, [])
            if outs:
                item["media_files"] = [
                    str(p.relative_to(pack_dir)) if p.is_relative_to(pack_dir) else str(p)
                    for p in outs
                ]
                if fmt == "gif":
                    item["category"] = "gif"
                elif fmt == "png":
                    item["category"] = "image"
        write_metadata(pack_dir, metadata)

    return rendered_map


def remove_tgs_files(
    pack_dir: Path,
    metadata: dict[str, Any] | None = None,
    remove_unpacked_json: bool = True,
) -> int:
    """Remove .tgs (and optional .lottie.json) files after conversion, updating metadata."""
    removed = 0
    for tgs_file in find_tgs_files(pack_dir):
        tgs_file.unlink()
        removed += 1

    if remove_unpacked_json:
        for search_dir in (pack_dir / "tgs", pack_dir):
            if search_dir.is_dir():
                for json_file in sorted(search_dir.glob("*.lottie.json")):
                    json_file.unlink()

    tgs_dir = pack_dir / "tgs"
    if tgs_dir.is_dir() and not any(tgs_dir.iterdir()):
        tgs_dir.rmdir()

    if metadata is not None:
        for item in metadata.get("stickers", []):
            if str(item.get("file", "")).endswith(".tgs"):
                item["tgs_removed"] = True
                if remove_unpacked_json:
                    item["lottie_json"] = None
        write_metadata(pack_dir, metadata)

    return removed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Export Telegram sticker packs into categorized folders "
            "(tgs/, media/gifs/, media/images/, media/videos/) and convert .tgs to media."
        )
    )
    parser.add_argument(
        "target",
        help=(
            "Sticker set short name or t.me/addstickers URL "
            "(or a local .tgs file/directory when using --convert-only)."
        ),
    )
    parser.add_argument(
        "-t",
        "--token",
        default=load_default_token(),
        help="Telegram Bot token (defaults to TELEGRAM_BOT_TOKEN in .env or environment).",
    )
    parser.add_argument(
        "-o",
        "--out",
        type=Path,
        default=Path("stickers"),
        help="Output base directory for downloads (default: ./stickers).",
    )
    parser.add_argument(
        "--media-subdir",
        default="media",
        help="Subdirectory inside each pack folder for converted/image media (default: media).",
    )
    parser.add_argument(
        "-f",
        "--format",
        choices=["gif", "webp", "png", "frames", "all"],
        default="gif",
        help="Target media format for .tgs conversion (default: gif).",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="Scale multiplier for rendered media (default: 1.0 = 512px).",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=None,
        help="Override animation FPS when converting .tgs (e.g. 20 or 30).",
    )
    parser.add_argument(
        "--unpack-tgs",
        action="store_true",
        help="Also save decompressed .lottie.json files during export.",
    )
    parser.add_argument(
        "--sheet",
        action="store_true",
        help="Also generate PNG contact sheet preview(s) of all .tgs stickers.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-download stickers even if they already exist locally.",
    )

    cleanup_group = parser.add_mutually_exclusive_group()
    cleanup_group.add_argument(
        "--tgs-only",
        action="store_true",
        help="Only export raw stickers from Telegram (skip .tgs-to-media conversion).",
    )
    cleanup_group.add_argument(
        "--remove-tgs",
        action="store_true",
        help="Convert .tgs stickers to media, then delete the .tgs source files.",
    )
    parser.add_argument(
        "--convert-only",
        action="store_true",
        help="Skip Telegram download and convert existing local .tgs file(s) at <target>.",
    )

    args = parser.parse_args(argv)
    if args.convert_only and args.tgs_only:
        parser.error("--convert-only cannot be used with --tgs-only.")
    if args.scale <= 0:
        parser.error("--scale must be greater than 0.")
    if args.fps is not None and args.fps <= 0:
        parser.error("--fps must be greater than 0.")
    return args


def run_convert_only(args: argparse.Namespace) -> int:
    """Handle --convert-only on a local .tgs file or pack directory."""
    target_path = Path(args.target)
    if not target_path.exists():
        print(f"Error: Local path not found: {target_path}", file=sys.stderr)
        return 1

    total_steps = 2 if args.remove_tgs else 1

    if target_path.is_file():
        custom_out = args.out if args.out != Path("stickers") else target_path.parent / args.media_subdir
        print(f"[Step 1/{total_steps}] Converting {target_path.name} to {args.format}...")
        outs = render_tgs_file(
            tgs_path=target_path,
            pack_dir=target_path.parent,
            fmt=args.format,
            media_subdir=args.media_subdir,
            scale=args.scale,
            fps_override=args.fps,
            custom_out_dir=custom_out,
        )
        if args.remove_tgs and target_path.suffix.lower() == ".tgs":
            print(f"[Step 2/{total_steps}] Removing source .tgs file...")
            target_path.unlink()
        print(f"Done! Saved {', '.join(p.name for p in outs)} in {custom_out.resolve()}")
        return 0

    pack_dir = target_path
    custom_out = args.out if args.out != Path("stickers") else None
    meta_path = pack_dir / "metadata.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else None

    print(f"[Step 1/{total_steps}] Converting .tgs stickers in {pack_dir} to {args.format}...")
    convert_pack_tgs(
        pack_dir=pack_dir,
        media_subdir=args.media_subdir,
        fmt=args.format,
        scale=args.scale,
        fps_override=args.fps,
        make_sheet=args.sheet,
        metadata=metadata,
        custom_out_dir=custom_out,
    )
    if args.remove_tgs:
        print(f"[Step 2/{total_steps}] Removing source .tgs files...")
        removed = remove_tgs_files(pack_dir, metadata=metadata)
        print(f"  Removed {removed} .tgs file(s).")
    out_label = custom_out if custom_out is not None else pack_dir / args.media_subdir
    print(f"Done! Media saved to: {out_label.resolve()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)

    if args.convert_only:
        return run_convert_only(args)

    if not args.token:
        print(
            "Error: Missing bot token. Pass --token <TOKEN> or set TELEGRAM_BOT_TOKEN in .env / environment.",
            file=sys.stderr,
        )
        return 2

    total_steps = 1 if args.tgs_only else (3 if args.remove_tgs else 2)

    try:
        set_name = extract_set_name(args.target)
        print(f"[Step 1/{total_steps}] Exporting sticker set '{set_name}' from Telegram...")
        pack_dir, metadata = export_sticker_set(
            token=args.token,
            set_name=set_name,
            output_root=args.out,
            media_subdir=args.media_subdir,
            unpack_tgs=args.unpack_tgs,
            overwrite=args.overwrite,
        )

        if args.tgs_only:
            print(f"Done! Exported raw stickers to: {pack_dir.resolve()}")
            return 0

        print(f"[Step 2/{total_steps}] Converting .tgs stickers to {args.format}...")
        convert_pack_tgs(
            pack_dir=pack_dir,
            media_subdir=args.media_subdir,
            fmt=args.format,
            scale=args.scale,
            fps_override=args.fps,
            make_sheet=args.sheet,
            metadata=metadata,
        )

        if args.remove_tgs:
            print(f"[Step 3/{total_steps}] Removing intermediate .tgs files...")
            removed = remove_tgs_files(pack_dir, metadata=metadata)
            print(f"  Removed {removed} .tgs file(s).")

        print(f"Done! Output directory: {pack_dir.resolve()}")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

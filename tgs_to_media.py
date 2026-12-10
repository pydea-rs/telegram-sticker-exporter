#!/usr/bin/env python3
"""Render Telegram animated stickers (.tgs / Lottie vector JSON) to PNG, GIF, or WebP."""

from __future__ import annotations

import argparse
import gzip
import json
import math
from pathlib import Path
from typing import Any

import cairo
from PIL import Image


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

            # Spatial Bezier path interpolation (used by animated 2D/3D positions)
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

            # Per-channel or scalar Bezier easing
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


def _scalar(val: Any, default: float = 0.0) -> float:
    if isinstance(val, list):
        return float(val[0]) if val else default
    return float(val) if val is not None else default


def apply_transform(ctx: cairo.Context, ks: dict[str, Any], frame: float) -> float:
    """Apply a Lottie transform dictionary to a Cairo context and return opacity [0, 1]."""
    pos = eval_prop(ks.get("p"), frame, [0.0, 0.0])
    anc = eval_prop(ks.get("a"), frame, [0.0, 0.0])
    scl = eval_prop(ks.get("s"), frame, [100.0, 100.0])
    rot = _scalar(eval_prop(ks.get("r"), frame, 0.0), 0.0)
    opc = _scalar(eval_prop(ks.get("o"), frame, 100.0), 100.0) / 100.0
    skw = _scalar(eval_prop(ks.get("sk"), frame, 0.0), 0.0)
    ska = _scalar(eval_prop(ks.get("sa"), frame, 0.0), 0.0)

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
    sx = float(scl[0]) / 100.0
    sy = float(scl[1]) / 100.0
    if abs(sx) < 1e-6 or abs(sy) < 1e-6:
        return 0.0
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
    if n == 0:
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
    """Render a list of Lottie shape items (bottom-to-top, matching Lottie stack order)."""
    # Collect paths and paints within the current group scope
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

    # Draw sub-groups and paints from bottom to top (reversed list order)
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
    layers_by_ind = {l["ind"]: l for l in layers if "ind" in l}

    for layer in reversed(layers):
        if layer.get("hd"):
            continue
        if layer.get("ty") != 4:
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
    img = Image.frombuffer("RGBA", (w, h), surface.get_data(), "raw", "BGRA", 0, 1).copy()
    return img


def rgba_to_gif_frame(img: Image.Image) -> Image.Image:
    """Convert an RGBA image to a palette GIF frame preserving clean transparency."""
    alpha = img.getchannel("A")
    rgb = img.convert("RGB").quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    # Shift palette indices by +1 so index 0 is reserved for transparency
    palette = rgb.getpalette() or [0] * 768
    new_palette = [0, 0, 0] + palette[: 255 * 3]
    shifted = Image.eval(rgb, lambda p: p + 1)
    transparent_mask = alpha.point(lambda a: 255 if a < 128 else 0)
    shifted.paste(0, mask=transparent_mask)
    shifted.putpalette(new_palette)
    shifted.info["transparency"] = 0
    return shifted


def render_sticker(
    tgs_path: Path,
    out_dir: Path,
    fmt: str = "gif",
    scale: float = 1.0,
    fps_override: float | None = None,
) -> list[Path]:
    """Render one .tgs file to gif, webp, or png_frames (or all)."""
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

    out_dir.mkdir(parents=True, exist_ok=True)
    stem = tgs_path.stem
    outputs: list[Path] = []

    if fmt in ("gif", "all"):
        gif_path = out_dir / f"{stem}.gif"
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
        webp_path = out_dir / f"{stem}.webp"
        frames[0].save(
            webp_path,
            save_all=True,
            append_images=frames[1:],
            duration=duration_ms,
            loop=0,
        )
        outputs.append(webp_path)

    if fmt in ("png", "all"):
        png_path = out_dir / f"{stem}.png"
        frames[0].save(png_path)
        outputs.append(png_path)

    if fmt == "frames":
        frames_dir = out_dir / stem
        frames_dir.mkdir(parents=True, exist_ok=True)
        for idx, im in enumerate(frames):
            fp = frames_dir / f"frame_{idx:03d}.png"
            im.save(fp)
            outputs.append(fp)

    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert .tgs Telegram stickers to GIF/WebP/PNG.")
    parser.add_argument("input", type=Path, help="Path to a .tgs file or directory of .tgs files.")
    parser.add_argument("-o", "--out", type=Path, default=Path("rendered"), help="Output directory.")
    parser.add_argument(
        "-f",
        "--format",
        choices=["gif", "webp", "png", "frames", "all"],
        default="gif",
        help="Output format (default: gif).",
    )
    parser.add_argument("--scale", type=float, default=1.0, help="Scale multiplier (default: 1.0 = 512px).")
    parser.add_argument("--fps", type=float, default=None, help="Override frame rate (e.g. 20 or 30).")
    args = parser.parse_args()

    if args.input.is_dir():
        targets = sorted(args.input.glob("*.tgs"))
    else:
        targets = [args.input]

    if not targets:
        print(f"No .tgs files found in {args.input}")
        return 1

    for idx, tgs_file in enumerate(targets, start=1):
        outs = render_sticker(tgs_file, args.out, fmt=args.format, scale=args.scale, fps_override=args.fps)
        print(f"[{idx}/{len(targets)}] {tgs_file.name} -> {', '.join(p.name for p in outs)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

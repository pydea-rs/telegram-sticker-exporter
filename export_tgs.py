#!/usr/bin/env python3
"""Export all stickers and metadata from a Telegram sticker set to local storage."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from decouple import config


API_BASE = "https://api.telegram.org"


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


def api_get_json(token: str, method: str, params: dict[str, str]) -> dict[str, Any]:
    """Call a Telegram Bot API GET method and return its parsed 'result' payload."""
    query = urllib.parse.urlencode(params)
    url = f"{API_BASE}/bot{token}/{method}?{query}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram API {method} failed (HTTP {exc.code}): {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error calling Telegram API {method}: {exc.reason}") from exc

    if not payload.get("ok"):
        description = payload.get("description", "Unknown API error")
        raise RuntimeError(f"Telegram API {method} returned ok=false: {description}")

    return payload["result"]


def download_file(token: str, file_path: str, dest: Path) -> None:
    """Download a file prepared by getFile to the destination path."""
    encoded_path = urllib.parse.quote(file_path.lstrip("/"), safe="/")
    url = f"{API_BASE}/file/bot{token}/{encoded_path}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            dest.write_bytes(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"File download failed (HTTP {exc.code}): {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error downloading file {file_path}: {exc.reason}") from exc


def infer_extension(sticker: dict[str, Any], file_path: str) -> str:
    """Determine the sticker file extension from Telegram's file_path or sticker flags."""
    suffix = Path(file_path).suffix.lower()
    if suffix:
        return suffix
    if sticker.get("is_video"):
        return ".webm"
    if sticker.get("is_animated"):
        return ".tgs"
    return ".webp"


def export_sticker_set(
    token: str,
    set_name: str,
    output_root: Path,
    unpack_tgs: bool = False,
) -> Path:
    """Fetch a sticker set and download all stickers plus metadata.json locally."""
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
        file_info = api_get_json(token, "getFile", {"file_id": file_id})
        remote_path = file_info.get("file_path")
        if not remote_path:
            raise RuntimeError(f"getFile did not return a file_path for sticker #{idx} ({file_id}).")

        ext = infer_extension(sticker, remote_path)
        unique_id = sticker.get("file_unique_id", f"item_{idx:03d}")
        filename = f"{idx:03d}_{unique_id}{ext}"
        dest_file = pack_dir / filename

        download_file(token, remote_path, dest_file)

        lottie_json_name: str | None = None
        if unpack_tgs and ext == ".tgs":
            lottie_json_name = f"{idx:03d}_{unique_id}.lottie.json"
            (pack_dir / lottie_json_name).write_bytes(gzip.decompress(dest_file.read_bytes()))

        exported_items.append(
            {
                "index": idx,
                "file": filename,
                "lottie_json": lottie_json_name,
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
        print(f"  [{idx}/{total}] Saved {filename} ({sticker.get('emoji', '')})")

    metadata = {
        "name": sticker_set.get("name", set_name),
        "title": sticker_set.get("title"),
        "sticker_type": sticker_set.get("sticker_type"),
        "count": total,
        "stickers": exported_items,
    }
    (pack_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return pack_dir


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Export a Telegram sticker pack to local storage using the Bot API."
    )
    parser.add_argument(
        "sticker_set",
        help="Sticker set short name or URL (e.g. https://t.me/addstickers/Spoiled_Rabbit_by_cocopry)",
    )
    parser.add_argument(
        "-t",
        "--token",
        default=config("TELEGRAM_BOT_TOKEN", ""),
        help="Telegram Bot token (or set TELEGRAM_BOT_TOKEN env var).",
    )
    parser.add_argument(
        "-o",
        "--out",
        type=Path,
        default=Path("stickers"),
        help="Output base directory (default: ./stickers).",
    )
    parser.add_argument(
        "--unpack-tgs",
        action="store_true",
        help="Also decompress .tgs animated stickers into .lottie.json files.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    if not args.token:
        print(
            "Error: Missing bot token. Pass --token <TOKEN> or set TELEGRAM_BOT_TOKEN.",
            file=sys.stderr,
        )
        return 2

    try:
        set_name = extract_set_name(args.sticker_set)
        pack_dir = export_sticker_set(
            token=args.token,
            set_name=set_name,
            output_root=args.out,
            unpack_tgs=args.unpack_tgs,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Done! Exported to: {pack_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

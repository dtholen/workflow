#!/usr/bin/env python3
"""Generate per-year KML and KMZ files with thumbnails and metadata from all_media.db.

Each generated .kml and .kmz file is guaranteed to stay under the 5 MB size limit
(default cap: 4,800,000 bytes), splitting into numbered segments when needed.
Faulty or unreadable media files are logged and skipped without interrupting processing.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import io
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Iterable
from xml.sax.saxutils import escape as xml_escape

from PIL import Image, ImageFile, ImageOps

# Ensure Pillow rejects truncated images cleanly so they get logged as faulty
ImageFile.LOAD_TRUNCATED_IMAGES = False

DEFAULT_DB_PATH = Path("/home/dtholen/db/all_media.db")
DEFAULT_WORK_DIR = Path("/mnt/VideoCut/projects/media/work")
DEFAULT_THUMB_BASE_URL = "http://fly4fun-online.de/pictures/thumbnails"
DEFAULT_MEDIA_BASE_URL = "http://192.168.2.129:8080"
DEFAULT_MEDIA_ROOT = Path("/home/dtholen/photo")
MAX_FILE_BYTES = 4_800_000  # Safely below 5,000,000 bytes (and 5 MiB)
DEFAULT_MAX_FEATURES = 1950  # Safely below Google My Maps' 2,000-feature layer limit
DEFAULT_THUMB_SIZE = 640  # Large enough to fill Google My Maps' photo viewer cleanly
THUMB_JPEG_QUALITY = 80


@dataclass
class MediaRecord:
    """Normalized media record extracted from the SQLite database."""

    media_id: int
    file_path: str
    filename: str
    media_type: str
    lat: float
    lon: float
    created_dt: datetime
    created_str: str
    year: str
    file_size: int = 0
    content_hash: str = ""
    country_code: str = ""
    location_name: str = ""
    thumb_rel_path: str = ""
    thumb_abs_path: Path | None = None
    thumb_size_bytes: int = 0


@dataclass
class RunStats:
    """Aggregated processing statistics for reporting."""

    start_time: float = field(default_factory=time.perf_counter)
    total_db_rows: int = 0
    invalid_json_rows: int = 0
    missing_gps_rows: int = 0
    invalid_gps_rows: int = 0
    geotagged_candidates: int = 0
    filtered_out_scope: int = 0
    deduplicated_skipped: int = 0
    scoped_candidates: int = 0
    processed_ok: int = 0
    thumbnails_created: int = 0
    thumbnails_reused: int = 0
    faulty_skipped: int = 0
    faulty_reasons: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    by_year_type: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    output_files: list[dict[str, object]] = field(default_factory=list)


class OfflineReverseGeocoder:
    """Fast spatial-grid reverse geocoder backed by GeoNames cities500.zip."""

    def __init__(self, cities_zip_path: Path, grid_deg: float = 0.5) -> None:
        self.grid_deg = grid_deg
        self.grid: dict[tuple[int, int], list[tuple[float, float, str, str, int]]] = defaultdict(list)
        self.total_places = 0
        self._load(cities_zip_path)

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return (math.floor(lat / self.grid_deg), math.floor(lon / self.grid_deg))

    def _load(self, cities_zip_path: Path) -> None:
        if not cities_zip_path.exists():
            raise FileNotFoundError(f"GeoNames archive not found: {cities_zip_path}")

        with zipfile.ZipFile(cities_zip_path, "r") as zf:
            txt_names = [n for n in zf.namelist() if n.endswith(".txt")]
            if not txt_names:
                raise ValueError(f"No .txt data file inside {cities_zip_path}")
            with zf.open(txt_names[0], "r") as raw:
                for raw_line in io.TextIOWrapper(raw, encoding="utf-8"):
                    parts = raw_line.rstrip("\n").split("\t")
                    if len(parts) < 15:
                        continue
                    name = parts[1].strip()
                    lat = float(parts[4])
                    lon = float(parts[5])
                    country = parts[8].strip()
                    pop = int(parts[14]) if parts[14].isdigit() else 0
                    self.grid[self._cell(lat, lon)].append((lat, lon, name, country, pop))
                    self.total_places += 1

    @staticmethod
    def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        r = 6371.0
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp = math.radians(lat2 - lat1)
        dl = math.radians(lon2 - lon1)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return 2 * r * math.asin(min(1.0, math.sqrt(a)))

    def lookup(self, lat: float, lon: float) -> tuple[str, str]:
        """Return (location_label, iso_country_code) for (lat, lon)."""
        cx, cy = self._cell(lat, lon)
        best: tuple[float, str, str] | None = None

        for radius in (1, 3, 8):
            candidates: list[tuple[float, float, str, str, int]] = []
            for dx in range(-radius, radius + 1):
                for dy in range(-radius, radius + 1):
                    candidates.extend(self.grid.get((cx + dx, cy + dy), ()))
            if not candidates:
                continue
            for plat, plon, name, country, _pop in candidates:
                dist = self._haversine_km(lat, lon, plat, plon)
                if best is None or dist < best[0]:
                    best = (dist, name, country)
            if best is not None:
                break

        if best is None:
            return f"{lat:.4f}, {lon:.4f}", ""

        dist_km, name, country = best
        label = f"{name}, {country}" if country else name
        if dist_km <= 2.0:
            return label, country
        formatted = f"{name} (~{dist_km:.1f} km), {country}" if country else f"{name} (~{dist_km:.1f} km)"
        return formatted, country


def load_country_aliases(country_info_path: Path) -> dict[str, str]:
    """Map uppercase ISO2/ISO3 codes and lowercase country names to ISO2 codes."""
    aliases: dict[str, str] = {
        "deutschland": "DE",
        "belgien": "BE",
        "frankreich": "FR",
        "niederlande": "NL",
        "österreich": "AT",
        "oesterreich": "AT",
        "schweiz": "CH",
        "spanien": "ES",
        "italien": "IT",
    }
    if country_info_path.exists():
        for line in country_info_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 5:
                iso2 = parts[0].strip().upper()
                iso3 = parts[1].strip().upper()
                name = parts[4].strip().lower()
                if iso2:
                    aliases[iso2.lower()] = iso2
                if iso3:
                    aliases[iso3.lower()] = iso2
                if name:
                    aliases[name] = iso2
    return aliases


def parse_coordinates(meta: dict) -> tuple[float | None, float | None, bool]:
    """Extract (lat, lon, had_any_gps_field) from metadata dictionary."""
    lat = meta.get("GPSLatitude")
    lon = meta.get("GPSLongitude")
    had_field = any(k in meta for k in ("GPSLatitude", "GPSLongitude", "GPSPosition", "GPSCoordinates"))

    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        return float(lat), float(lon), True

    for key in ("GPSPosition", "GPSCoordinates"):
        val = meta.get(key)
        if isinstance(val, str):
            nums = re.findall(r"[-+]?\d+(?:\.\d+)?", val)
            if len(nums) >= 2:
                return float(nums[0]), float(nums[1]), True

    return None, None, had_field


def parse_creation_datetime(meta: dict, mtime: float) -> datetime:
    """Parse media creation timestamp from EXIF/QuickTime metadata with mtime fallback."""
    for key in (
        "DateTimeOriginal",
        "SubSecDateTimeOriginal",
        "CreateDate",
        "MediaCreateDate",
        "TrackCreateDate",
        "ModifyDate",
        "FileModifyDate",
    ):
        raw = meta.get(key)
        if not raw or not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        # Strip timezone suffix (+02:00 / Z) and subseconds for uniform local display
        cleaned = re.sub(r"([+-]\d{2}:?\d{2}|Z)$", "", cleaned)
        cleaned = cleaned.split(".")[0].strip()
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(cleaned, fmt)
                if dt.year >= 1990:
                    return dt
            except ValueError:
                continue

    return datetime.fromtimestamp(mtime)


def safe_thumb_filename(media_id: int, filename: str) -> str:
    stem = Path(filename).stem
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "media"
    return f"{media_id}_{safe_stem[:60]}.jpg"


def generate_image_thumbnail(src: Path, dst: Path, thumb_size: int) -> None:
    """Create a rotated, RGB JPEG thumbnail from an image file."""
    with Image.open(src) as img:
        # Use libjpeg DCT pre-scaling when larger than target for 4-10x faster decoding
        if img.format == "JPEG":
            img.draft("RGB", (thumb_size * 2, thumb_size * 2))
        img.load()  # Force full decode to catch truncated/corrupt files
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((thumb_size, thumb_size), Image.Resampling.LANCZOS)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_dst = dst.with_suffix(".tmp.jpg")
        img.save(tmp_dst, format="JPEG", quality=THUMB_JPEG_QUALITY, optimize=True)
        os.replace(tmp_dst, dst)


def generate_video_thumbnail(src: Path, dst: Path, thumb_size: int) -> None:
    """Extract a single scaled JPEG frame from a video file using ffmpeg."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_suffix(".tmp.jpg")
    scale_filter = f"scale='min({thumb_size},iw)':'min({thumb_size},ih)':force_original_aspect_ratio=decrease"

    for seek_sec in ("1", "0"):
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-ss",
            seek_sec,
            "-i",
            str(src),
            "-vframes",
            "1",
            "-vf",
            scale_filter,
            "-q:v",
            "4",
            str(tmp_dst),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0 and tmp_dst.exists() and tmp_dst.stat().st_size > 0:
            os.replace(tmp_dst, dst)
            return

    if tmp_dst.exists():
        tmp_dst.unlink(missing_ok=True)
    raise RuntimeError(f"ffmpeg failed to extract frame: {res.stderr.strip() or 'unknown error'}")


def existing_thumb_needs_upgrade(dst: Path, thumb_size: int) -> bool:
    """Return True if an existing thumbnail is missing, empty, or smaller than upgraded target."""
    if not dst.exists() or dst.stat().st_size == 0:
        return True
    if thumb_size <= 165:
        return False
    try:
        with Image.open(dst) as thumb:
            return max(thumb.size) <= 165
    except Exception:
        return True


def process_thumbnail_task(
    rec: MediaRecord, thumb_root: Path, thumb_size: int, force_regen: bool
) -> tuple[MediaRecord, str, str | None]:
    """Worker function to create or reuse a thumbnail for one media record.

    Returns (record, status, error_message) where status in {'created', 'reused', 'error'}.
    """
    src = Path(rec.file_path)
    if not src.exists():
        return rec, "error", "Source file does not exist on disk"

    thumb_name = safe_thumb_filename(rec.media_id, rec.filename)
    rel_path = f"{rec.year}/{thumb_name}"
    dst = thumb_root / rel_path
    rec.thumb_rel_path = rel_path
    rec.thumb_abs_path = dst

    if not force_regen and not existing_thumb_needs_upgrade(dst, thumb_size):
        rec.thumb_size_bytes = dst.stat().st_size
        return rec, "reused", None

    try:
        if rec.media_type == "image":
            generate_image_thumbnail(src, dst, thumb_size)
        elif rec.media_type == "video":
            generate_video_thumbnail(src, dst, thumb_size)
        else:
            return rec, "error", f"Unsupported media_type: {rec.media_type}"

        rec.thumb_size_bytes = dst.stat().st_size
        return rec, "created", None
    except Exception as exc:
        return rec, "error", f"{type(exc).__name__}: {exc}"


def build_media_url(file_path: str, media_base_url: str, media_root: Path) -> str:
    """Build an HTTP media URL relative to media_root, falling back to file:// URI."""
    base = media_base_url.strip().rstrip("/")
    if base:
        try:
            rel = Path(file_path).relative_to(media_root).as_posix()
            return f"{base}/{urllib.parse.quote(rel, safe='/')}"
        except ValueError:
            pass
    return "file://" + urllib.parse.quote(file_path)


def build_kml_document(
    records: Iterable[MediaRecord],
    doc_name: str,
    mode: str,
    output_dir: Path,
    thumb_base_url: str = "",
    embed_kmz_thumbs: bool = False,
    media_base_url: str = "",
    media_root: Path = DEFAULT_MEDIA_ROOT,
) -> str:
    """Serialize a list of MediaRecord objects into a valid OGC KML 2.2 XML string.

    When thumb_base_url is set (and embed_kmz_thumbs is False for kmz), thumbnails
    use <thumb_base_url>/<year>/<filename>. Otherwise mode == 'kmz' references
    embedded archive thumbnails (files/<year>_<thumb>) and mode == 'kml' uses
    paths relative to output_dir.
    """
    base_url = thumb_base_url.strip().rstrip("/")
    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<kml xmlns="http://www.opengis.net/kml/2.2">',
        "  <Document>",
        f"    <name>{xml_escape(doc_name)}</name>",
        "    <open>1</open>",
    ]

    for rec in records:
        if mode == "kmz" and embed_kmz_thumbs:
            thumb_href = f"files/{rec.thumb_rel_path.replace('/', '_')}"
        elif base_url:
            thumb_href = f"{base_url}/{rec.thumb_rel_path}"
        elif mode == "kmz":
            thumb_href = f"files/{rec.thumb_rel_path.replace('/', '_')}"
        else:
            assert rec.thumb_abs_path is not None
            thumb_href = os.path.relpath(rec.thumb_abs_path, start=output_dir).replace("\\", "/")

        media_url = build_media_url(rec.file_path, media_base_url, media_root)
        escaped_name = xml_escape(rec.filename)
        escaped_thumb = xml_escape(thumb_href)
        iso_when = rec.created_dt.strftime("%Y-%m-%dT%H:%M:%S")

        popup_html = (
            '<div style="font-family:sans-serif;font-size:12px;">'
            f'<img src="{html.escape(thumb_href, quote=True)}" style="max-width:100%;height:auto;" alt="{html.escape(rec.filename, quote=True)}"/><br/>'
            f"<b>Date:</b> {html.escape(rec.created_str)}<br/>"
            f"<b>Location:</b> {html.escape(rec.location_name)}<br/>"
            f'<b>File:</b> <a href="{html.escape(media_url, quote=True)}" target="_blank">{html.escape(rec.filename)}</a><br/>'
            f'<span style="color:#555;font-size:11px;">{html.escape(rec.file_path)}</span>'
            "</div>"
        )

        lines.extend(
            [
                "    <Placemark>",
                f"      <name>{escaped_name}</name>",
                f"      <TimeStamp><when>{iso_when}</when></TimeStamp>",
                "      <Style>",
                "        <IconStyle>",
                "          <scale>1.0</scale>",
                f"          <Icon><href>{escaped_thumb}</href></Icon>",
                "        </IconStyle>",
                "      </Style>",
                f"      <description><![CDATA[{popup_html}]]></description>",
                "      <Point>",
                f"        <coordinates>{rec.lon:.7f},{rec.lat:.7f},0</coordinates>",
                "      </Point>",
                "    </Placemark>",
            ]
        )

    lines.extend(["  </Document>", "</kml>", ""])
    return "\n".join(lines)


def write_kmz_archive(
    kmz_path: Path,
    records: list[MediaRecord],
    doc_name: str,
    output_dir: Path,
    thumb_base_url: str = "",
    embed_kmz_thumbs: bool = False,
    media_base_url: str = "",
    media_root: Path = DEFAULT_MEDIA_ROOT,
) -> int:
    """Write a KMZ archive containing doc.kml (and optional embedded thumbnails); return byte size."""
    kml_text = build_kml_document(
        records,
        doc_name=doc_name,
        mode="kmz",
        output_dir=output_dir,
        thumb_base_url=thumb_base_url,
        embed_kmz_thumbs=embed_kmz_thumbs,
        media_base_url=media_base_url,
        media_root=media_root,
    )
    tmp_path = kmz_path.with_suffix(".tmp.kmz")
    with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("doc.kml", kml_text.encode("utf-8"))
        if embed_kmz_thumbs:
            for rec in records:
                assert rec.thumb_abs_path is not None
                arcname = f"files/{rec.thumb_rel_path.replace('/', '_')}"
                # JPEG is already compressed; ZIP_STORED avoids wasted CPU while keeping exact size predictable
                zf.write(rec.thumb_abs_path, arcname=arcname, compress_type=zipfile.ZIP_STORED)
    os.replace(tmp_path, kmz_path)
    return kmz_path.stat().st_size


def estimate_kml_record_bytes(rec: MediaRecord) -> int:
    return 720 + len(rec.file_path) * 2 + len(rec.location_name) + len(rec.filename) * 2


def split_balanced_by_max_features(records: list[MediaRecord], max_features: int) -> list[list[MediaRecord]]:
    """Split records into balanced chunks each having at most max_features items."""
    if max_features <= 0 or len(records) <= max_features:
        return [records]
    num_parts = math.ceil(len(records) / max_features)
    chunk_size = math.ceil(len(records) / num_parts)
    return [records[i : i + chunk_size] for i in range(0, len(records), chunk_size)]


def partition_and_write_outputs(
    group_label: str,
    file_stem: str,
    records: list[MediaRecord],
    output_dir: Path,
    max_bytes: int,
    max_features: int,
    thumb_base_url: str,
    embed_kmz_thumbs: bool,
    media_base_url: str,
    media_root: Path,
    stats: RunStats,
) -> None:
    """Write KML and KMZ file(s) for one group, splitting on feature or byte limits."""
    # 1) KML chunks
    kml_chunks: list[list[MediaRecord]] = []
    for base_chunk in split_balanced_by_max_features(records, max_features):
        cur: list[MediaRecord] = []
        est_bytes = 512
        for rec in base_chunk:
            rec_est = estimate_kml_record_bytes(rec)
            if cur and est_bytes + rec_est > int(max_bytes * 0.92):
                kml_chunks.append(cur)
                cur = []
                est_bytes = 512
            cur.append(rec)
            est_bytes += rec_est
        if cur:
            kml_chunks.append(cur)

    part_idx = 1
    i = 0
    while i < len(kml_chunks):
        chunk = kml_chunks[i]
        is_single = len(kml_chunks) == 1 and part_idx == 1
        doc_name = f"Media {group_label}" if is_single else f"Media {group_label} (Part {part_idx})"
        kml_bytes = build_kml_document(
            chunk,
            doc_name=doc_name,
            mode="kml",
            output_dir=output_dir,
            thumb_base_url=thumb_base_url,
            media_base_url=media_base_url,
            media_root=media_root,
        ).encode("utf-8")
        if len(kml_bytes) > max_bytes and len(chunk) > 1:
            mid = len(chunk) // 2
            kml_chunks[i : i + 1] = [chunk[:mid], chunk[mid:]]
            continue
        out_path = output_dir / (f"{file_stem}.kml" if is_single else f"{file_stem}_part{part_idx:02d}.kml")
        out_path.write_bytes(kml_bytes)
        stats.output_files.append(
            {
                "path": str(out_path),
                "format": "kml",
                "group": group_label,
                "part": part_idx,
                "items": len(chunk),
                "bytes": len(kml_bytes),
            }
        )
        part_idx += 1
        i += 1

    # 2) KMZ chunks
    kmz_chunks: list[list[MediaRecord]] = []
    budget = int(max_bytes * 0.92)
    for base_chunk in split_balanced_by_max_features(records, max_features):
        cur = []
        est_bytes = 2048
        for rec in base_chunk:
            thumb_bytes = (rec.thumb_size_bytes + 140) if embed_kmz_thumbs else 0
            item_est = int(estimate_kml_record_bytes(rec) * 0.30) + thumb_bytes
            if cur and est_bytes + item_est > budget:
                kmz_chunks.append(cur)
                cur = []
                est_bytes = 2048
            cur.append(rec)
            est_bytes += item_est
        if cur:
            kmz_chunks.append(cur)

    part_idx = 1
    i = 0
    while i < len(kmz_chunks):
        chunk = kmz_chunks[i]
        is_single = len(kmz_chunks) == 1 and part_idx == 1
        out_path = output_dir / (f"{file_stem}.kmz" if is_single else f"{file_stem}_part{part_idx:02d}.kmz")
        doc_name = f"Media {group_label}" if is_single else f"Media {group_label} (Part {part_idx})"
        size = write_kmz_archive(
            out_path,
            chunk,
            doc_name=doc_name,
            output_dir=output_dir,
            thumb_base_url=thumb_base_url,
            embed_kmz_thumbs=embed_kmz_thumbs,
            media_base_url=media_base_url,
            media_root=media_root,
        )
        if size > max_bytes and len(chunk) > 1:
            out_path.unlink(missing_ok=True)
            ratio = (max_bytes * 0.90) / size
            cut = max(1, min(len(chunk) - 1, int(len(chunk) * ratio)))
            kmz_chunks[i : i + 1] = [chunk[:cut], chunk[cut:]]
            continue
        stats.output_files.append(
            {
                "path": str(out_path),
                "format": "kmz",
                "group": group_label,
                "part": part_idx,
                "items": len(chunk),
                "bytes": size,
            }
        )
        part_idx += 1
        i += 1


def clean_matching_outputs(output_dir: Path, prefix: str) -> None:
    """Remove previously generated outputs matching prefix (.kml / .kmz) before writing."""
    for ext in ("kml", "kmz"):
        for f in output_dir.glob(f"{prefix}.{ext}"):
            f.unlink()
        for f in output_dir.glob(f"{prefix}_part*.{ext}"):
            f.unlink()


def parse_date_arg(val: str) -> date:
    cleaned = val.strip().replace(":", "-")
    return datetime.strptime(cleaned, "%Y-%m-%d").date()


def parse_day_bounds(
    day_args: list[str] | None,
    day_from_arg: str | None,
    day_to_arg: str | None,
) -> tuple[date | None, date | None]:
    """Parse --day (single date, 'from..to', or two dates) and --day-from/--day-to."""
    d_from = parse_date_arg(day_from_arg) if day_from_arg else None
    d_to = parse_date_arg(day_to_arg) if day_to_arg else None

    if day_args:
        tokens: list[str] = []
        for item in day_args:
            for part in re.split(r"\.\.|:", item):
                if part.strip():
                    tokens.append(part.strip())
        if len(tokens) == 1:
            d = parse_date_arg(tokens[0])
            d_from = d_from or d
            d_to = d_to or d
        elif len(tokens) == 2:
            d1, d2 = parse_date_arg(tokens[0]), parse_date_arg(tokens[1])
            d_from = d_from or min(d1, d2)
            d_to = d_to or max(d1, d2)
        else:
            raise ValueError(f"--day accepts 1 date or a from..to range, got: {day_args}")

    if d_from and d_to and d_from > d_to:
        d_from, d_to = d_to, d_from
    return d_from, d_to


def parse_year_filter(year_args: list[str] | None) -> set[str]:
    if not year_args:
        return set()
    years: set[str] = set()
    for item in year_args:
        for tok in item.split(","):
            tok = tok.strip()
            if tok:
                years.add(tok)
    return years


def parse_country_filter(country_args: list[str] | None, aliases: dict[str, str]) -> set[str]:
    if not country_args:
        return set()
    codes: set[str] = set()
    for item in country_args:
        for tok in item.split(","):
            key = tok.strip().lower()
            if not key:
                continue
            code = aliases.get(key)
            if code:
                codes.add(code)
            elif len(key) == 2 and key.isalpha():
                codes.add(key.upper())
            else:
                raise ValueError(f"Unknown country name or ISO code: {tok!r}")
    return codes


def build_area_predicate(area_args: list[str] | None):
    """Build a predicate(rec) matching --area as bbox, center+radius(km), or place substring."""
    if not area_args:
        return None
    raw = " ".join(area_args).strip()
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) in (3, 4):
        try:
            nums = [float(p) for p in parts]
            if len(nums) == 4:
                lat_min, lon_min, lat_max, lon_max = nums
                if lat_min > lat_max:
                    lat_min, lat_max = lat_max, lat_min
                if lon_min > lon_max:
                    lon_min, lon_max = lon_max, lon_min
                return lambda r: (lat_min <= r.lat <= lat_max and lon_min <= r.lon <= lon_max)
            clat, clon, radius_km = nums
            return lambda r: OfflineReverseGeocoder._haversine_km(clat, clon, r.lat, r.lon) <= radius_km
        except ValueError:
            pass

    terms = [t.strip().lower() for item in area_args for t in item.split(",") if t.strip()]
    return lambda r: any(term in r.location_name.lower() for term in terms)


def slugify_scope(
    day_from: date | None,
    day_to: date | None,
    countries: set[str],
    area_args: list[str] | None,
) -> str:
    """Build a filesystem-safe suffix describing active day/country/area filters."""
    parts: list[str] = []
    if day_from or day_to:
        f_str = day_from.strftime("%Y%m%d") if day_from else "start"
        t_str = day_to.strftime("%Y%m%d") if day_to else "end"
        parts.append(f_str if f_str == t_str else f"{f_str}-{t_str}")
    if countries:
        parts.append("-".join(sorted(c.lower() for c in countries)))
    if area_args:
        raw = "_".join(area_args)
        slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:32]
        if slug:
            parts.append(slug)
    return "_".join(parts)


def load_geotagged_records(
    db_path: Path, logger: logging.Logger, stats: RunStats
) -> list[MediaRecord]:
    """Query the SQLite media table and extract valid geotagged MediaRecords."""
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        cols = {row[1] for row in cur.execute("PRAGMA table_info(media)").fetchall()}
        hash_expr = "content_hash" if "content_hash" in cols else "''"
        cur.execute(
            f"SELECT id, file_path, filename, media_type, file_size, mtime, metadata_json, {hash_expr} "
            "FROM media ORDER BY id"
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    stats.total_db_rows = len(rows)
    records: list[MediaRecord] = []

    for media_id, file_path, filename, media_type, file_size, mtime, metadata_json, content_hash in rows:
        if not metadata_json:
            stats.missing_gps_rows += 1
            continue
        try:
            meta = json.loads(metadata_json)
        except json.JSONDecodeError as exc:
            stats.invalid_json_rows += 1
            logger.error("ID=%s file=%s: invalid metadata_json (%s)", media_id, file_path, exc)
            continue

        lat, lon, had_field = parse_coordinates(meta)
        if lat is None or lon is None:
            stats.missing_gps_rows += 1
            continue

        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0):
            stats.invalid_gps_rows += 1
            logger.warning("ID=%s file=%s: invalid coordinates (%s, %s)", media_id, file_path, lat, lon)
            continue

        dt = parse_creation_datetime(meta, float(mtime))
        records.append(
            MediaRecord(
                media_id=media_id,
                file_path=file_path,
                filename=filename,
                media_type=media_type,
                lat=lat,
                lon=lon,
                created_dt=dt,
                created_str=dt.strftime("%Y-%m-%d %H:%M:%S"),
                year=str(dt.year),
                file_size=int(file_size),
                content_hash=str(content_hash or ""),
            )
        )

    stats.geotagged_candidates = len(records)
    return records


def deduplicate_records(records: list[MediaRecord], logger: logging.Logger) -> tuple[list[MediaRecord], int]:
    """Keep one canonical record per exact duplicate group (preferring shortest path)."""
    grouped: dict[tuple[str, ...], list[MediaRecord]] = defaultdict(list)
    for rec in records:
        if rec.content_hash:
            key = ("hash", str(rec.file_size), rec.content_hash)
        else:
            key = ("meta", str(rec.file_size), rec.filename, rec.created_str)
        grouped[key].append(rec)

    kept: list[MediaRecord] = []
    skipped = 0
    for key, members in grouped.items():
        if len(members) == 1:
            kept.append(members[0])
            continue
        members_sorted = sorted(members, key=lambda r: (len(r.file_path), r.file_path, r.media_id))
        kept.append(members_sorted[0])
        for dup in members_sorted[1:]:
            skipped += 1
            logger.info("DUPLICATE SKIPPED (%s) | ID=%s | path=%s (kept=%s)", key[0], dup.media_id, dup.file_path, members_sorted[0].file_path)

    kept.sort(key=lambda r: r.media_id)
    return kept, skipped


def setup_logging(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("kml_generator")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.WARNING)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate per-year KML and KMZ files from media SQLite DB.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Path to SQLite database")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR, help="Working directory")
    parser.add_argument("--max-bytes", type=int, default=MAX_FILE_BYTES, help="Max size per output file in bytes")
    parser.add_argument(
        "--max-features",
        type=int,
        default=DEFAULT_MAX_FEATURES,
        help="Max placemarks per output file (0 for unlimited; default 1950 for Google My Maps)",
    )
    parser.add_argument(
        "--thumb-base-url",
        default=DEFAULT_THUMB_BASE_URL,
        help="Base HTTP URL for hosted thumbnails (<url>/<year>/<thumb.jpg>); pass '' for local paths",
    )
    parser.add_argument(
        "--media-base-url",
        default=DEFAULT_MEDIA_BASE_URL,
        help="Base HTTP URL for full-size media links (e.g. http://192.168.2.129:8080); pass '' for file:// URIs",
    )
    parser.add_argument(
        "--media-root",
        type=Path,
        default=DEFAULT_MEDIA_ROOT,
        help=f"Local media root directory mapped to --media-base-url (default {DEFAULT_MEDIA_ROOT})",
    )
    parser.add_argument(
        "--thumb-size",
        type=int,
        default=DEFAULT_THUMB_SIZE,
        help=f"Max thumbnail dimension in pixels (default {DEFAULT_THUMB_SIZE})",
    )
    parser.add_argument(
        "--kmz-embed-thumbnails",
        action="store_true",
        help="Embed thumbnail JPEGs inside KMZ archives instead of referencing --thumb-base-url",
    )
    parser.add_argument("--year", nargs="+", help="Filter by year(s), e.g. --year 2026 or --year 2025 2026")
    parser.add_argument(
        "--day",
        nargs="+",
        help="Filter by single day (YYYY-MM-DD) or range (YYYY-MM-DD YYYY-MM-DD or YYYY-MM-DD..YYYY-MM-DD)",
    )
    parser.add_argument("--day-from", help="Inclusive start date (YYYY-MM-DD)")
    parser.add_argument("--day-to", help="Inclusive end date (YYYY-MM-DD)")
    parser.add_argument(
        "--country",
        nargs="+",
        help="Filter by ISO2 country code or name, e.g. --country BE DE or --country France",
    )
    parser.add_argument(
        "--area",
        nargs="+",
        help="Filter by location name substring (e.g. Eupen), circle 'lat,lon,radius_km', or bbox 'min_lat,min_lon,max_lat,max_lon'",
    )
    parser.add_argument(
        "--combine-years",
        action="store_true",
        help="Write a single combined output across all matching years (useful for cross-year date/area ranges)",
    )
    parser.add_argument("--output-prefix", help="Custom output filename stem (overrides auto-generated name)")
    parser.add_argument(
        "--deduplicate",
        action="store_true",
        help="Skip exact duplicate files (matching content_hash or size+name+timestamp), keeping shortest path",
    )
    parser.add_argument("--workers", type=int, default=8, help="Parallel worker threads for thumbnail generation")
    parser.add_argument("--force-thumbnails", action="store_true", help="Regenerate existing thumbnails")
    args = parser.parse_args()

    output_dir = args.work_dir / "output"
    thumb_dir = args.work_dir / "thumbnails"
    cities_zip = args.work_dir / "data" / "cities500.zip"
    country_info_path = args.work_dir / "data" / "countryInfo.txt"
    log_path = args.work_dir / "logs" / "kml_generation.log"
    stats_path = args.work_dir / "logs" / "run_stats.json"

    output_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)

    logger = setup_logging(log_path)
    stats = RunStats()

    years_filter = parse_year_filter(args.year)
    day_from, day_to = parse_day_bounds(args.day, args.day_from, args.day_to)
    country_aliases = load_country_aliases(country_info_path)
    countries_filter = parse_country_filter(args.country, country_aliases)
    area_pred = build_area_predicate(args.area)

    logger.info("Loading GeoNames index from %s", cities_zip)
    geocoder = OfflineReverseGeocoder(cities_zip)
    logger.info("Loaded %d places into spatial index", geocoder.total_places)

    logger.info("Reading media records from %s", args.db)
    candidates = load_geotagged_records(args.db, logger, stats)
    logger.info("Found %d geotagged candidates out of %d DB rows", len(candidates), stats.total_db_rows)

    # Pre-filter by year / day before reverse geocoding and thumbnail work
    if years_filter or day_from or day_to:
        pre_filtered: list[MediaRecord] = []
        for rec in candidates:
            if years_filter and rec.year not in years_filter:
                continue
            rec_date = rec.created_dt.date()
            if day_from and rec_date < day_from:
                continue
            if day_to and rec_date > day_to:
                continue
            pre_filtered.append(rec)
        stats.filtered_out_scope += len(candidates) - len(pre_filtered)
        candidates = pre_filtered

    # Reverse-geocode remaining candidates (cached per ~100m cell for extra speed)
    geo_cache: dict[tuple[float, float], tuple[str, str]] = {}
    for rec in candidates:
        key = (round(rec.lat, 3), round(rec.lon, 3))
        resolved = geo_cache.get(key)
        if resolved is None:
            resolved = geocoder.lookup(rec.lat, rec.lon)
            geo_cache[key] = resolved
        rec.location_name, rec.country_code = resolved

    # Filter by country / area after reverse geocoding
    if countries_filter or area_pred is not None:
        geo_filtered: list[MediaRecord] = []
        for rec in candidates:
            if countries_filter and rec.country_code not in countries_filter:
                continue
            if area_pred is not None and not area_pred(rec):
                continue
            geo_filtered.append(rec)
        stats.filtered_out_scope += len(candidates) - len(geo_filtered)
        candidates = geo_filtered

    stats.scoped_candidates = len(candidates)
    logger.info("Scope filter kept %d candidates (%d excluded)", stats.scoped_candidates, stats.filtered_out_scope)

    if args.deduplicate:
        candidates, dup_skipped = deduplicate_records(candidates, logger)
        stats.deduplicated_skipped = dup_skipped
        logger.info("Deduplication kept %d candidates (%d duplicates skipped)", len(candidates), dup_skipped)

    # Generate/reuse thumbnails in parallel, skipping and logging faulty media files
    valid_by_year: dict[str, list[MediaRecord]] = defaultdict(list)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(process_thumbnail_task, rec, thumb_dir, args.thumb_size, args.force_thumbnails)
            for rec in candidates
        ]
        for fut in concurrent.futures.as_completed(futures):
            rec, status, err = fut.result()
            if status == "error":
                stats.faulty_skipped += 1
                reason_key = (err or "Unknown error").split(":")[0]
                stats.faulty_reasons[reason_key] += 1
                logger.error("FAULTY MEDIA SKIPPED | ID=%s | path=%s | reason=%s", rec.media_id, rec.file_path, err)
            else:
                stats.processed_ok += 1
                if status == "created":
                    stats.thumbnails_created += 1
                else:
                    stats.thumbnails_reused += 1
                stats.by_year_type[(rec.year, rec.media_type)] += 1
                valid_by_year[rec.year].append(rec)

    embed_kmz_thumbs = args.kmz_embed_thumbnails or not args.thumb_base_url.strip()
    scope_slug = slugify_scope(day_from, day_to, countries_filter, args.area)
    is_full_unscoped = not (years_filter or day_from or day_to or countries_filter or area_pred or args.combine_years or args.output_prefix)

    if is_full_unscoped:
        clean_matching_outputs(output_dir, "media_*")

    if args.combine_years:
        all_recs = sorted(
            [r for recs in valid_by_year.values() for r in recs],
            key=lambda r: (r.created_dt, r.media_id),
        )
        if all_recs:
            stem = args.output_prefix or (f"media_{scope_slug}" if scope_slug else "media_all")
            clean_matching_outputs(output_dir, stem)
            label = f"All ({scope_slug})" if scope_slug else "All"
            partition_and_write_outputs(
                label,
                stem,
                all_recs,
                output_dir,
                args.max_bytes,
                args.max_features,
                args.thumb_base_url,
                embed_kmz_thumbs,
                args.media_base_url,
                args.media_root,
                stats,
            )
    else:
        for year in sorted(valid_by_year):
            recs = sorted(valid_by_year[year], key=lambda r: (r.created_dt, r.media_id))
            if args.output_prefix:
                stem = args.output_prefix if len(valid_by_year) == 1 else f"{args.output_prefix}_{year}"
            elif scope_slug:
                stem = f"media_{year}_{scope_slug}"
            else:
                stem = f"media_{year}"
            if not is_full_unscoped:
                clean_matching_outputs(output_dir, stem)
            label = f"{year} ({scope_slug})" if scope_slug else year
            partition_and_write_outputs(
                label,
                stem,
                recs,
                output_dir,
                args.max_bytes,
                args.max_features,
                args.thumb_base_url,
                embed_kmz_thumbs,
                args.media_base_url,
                args.media_root,
                stats,
            )

    elapsed = time.perf_counter() - stats.start_time
    summary = {
        "runtime_seconds": round(elapsed, 2),
        "total_db_rows": stats.total_db_rows,
        "missing_gps_rows": stats.missing_gps_rows,
        "invalid_gps_rows": stats.invalid_gps_rows,
        "invalid_json_rows": stats.invalid_json_rows,
        "geotagged_candidates": stats.geotagged_candidates,
        "filtered_out_scope": stats.filtered_out_scope,
        "deduplicated_skipped": stats.deduplicated_skipped,
        "scoped_candidates": stats.scoped_candidates,
        "processed_ok": stats.processed_ok,
        "thumbnails_created": stats.thumbnails_created,
        "thumbnails_reused": stats.thumbnails_reused,
        "faulty_skipped": stats.faulty_skipped,
        "faulty_reasons": dict(stats.faulty_reasons),
        "by_year_type": {f"{y}_{t}": c for (y, t), c in sorted(stats.by_year_type.items())},
        "output_files": stats.output_files,
        "log_file": str(log_path),
    }
    stats_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

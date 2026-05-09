#!/usr/bin/env python3
import argparse
import json
import math
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import requests
from PIL import Image


# -----------------------
# Utilities
# -----------------------

def sanitize_filename_component(s: str) -> str:
    s = str(s)
    s = s.replace(os.sep, "_")
    return re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", s)


def utc_now_iso() -> str:
    # avoid importing datetime repeatedly; lightweight here
    import datetime
    return datetime.datetime.utcnow().isoformat() + "Z"


# -----------------------
# Input parsing (JSONL / JSON)
# -----------------------

def iter_status_records(status_path: Path) -> Iterator[Dict[str, Any]]:
    """
    Supports:
      - output_status.jsonl : one JSON object per line
      - output_status.json  : {"meta":..., "records":{oid: obj}} OR list of objs
    Yields each per-oid record object.
    """
    if status_path.suffix.lower() == ".jsonl":
        with status_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except Exception:
                    continue
        return

    # .json
    with status_path.open("r", encoding="utf-8", errors="replace") as f:
        data = json.load(f)

    if isinstance(data, dict) and "records" in data and isinstance(data["records"], dict):
        for _oid, rec in data["records"].items():
            if isinstance(rec, dict):
                yield rec
        return

    if isinstance(data, list):
        for rec in data:
            if isinstance(rec, dict):
                yield rec
        return

    raise ValueError("Unsupported status JSON structure. Expected JSONL, or JSON with {records:{...}} or a list.")


@dataclass
class PanoidJob:
    provider_id: str
    site_id: str
    sample_id: str
    lat: str
    lng: str
    panoid: str
    capture_date: Optional[List[int]]  # [YYYY,MM,DD,HH] if present


def extract_jobs_from_record(rec: Dict[str, Any]) -> List[PanoidJob]:
    """
    Expected Phase 2 record shape (from build_output_status.py):
      {
        providerID, siteID,
        samples: {
          sample_id: {
            sample_lat, sample_lng,
            responseData: { panoid_data: [ {panoid, ...}, ...] }
          }
        }
      }
    """
    jobs: List[PanoidJob] = []

    provider = rec.get("providerID")
    site = rec.get("siteID")
    samples = rec.get("samples") or {}

    if provider is None or site is None or not isinstance(samples, dict):
        return jobs

    provider_s = str(provider)
    site_s = str(site)

    for sample_id, srec in samples.items():
        if not isinstance(srec, dict):
            continue

        lat = srec.get("sample_lat")
        lng = srec.get("sample_lng")

        # If Phase 2 didn’t parse txt yet, there may be no responseData
        rd = srec.get("responseData") or {}
        panoid_data = rd.get("panoid_data")

        if lat is None or lng is None:
            continue
        if not isinstance(panoid_data, list):
            continue

        lat_s = f"{float(lat):.7f}" if isinstance(lat, (int, float, str)) else str(lat)
        lng_s = f"{float(lng):.7f}" if isinstance(lng, (int, float, str)) else str(lng)

        for item in panoid_data:
            if not isinstance(item, dict):
                continue
            panoid = item.get("panoid")
            if not panoid:
                continue

            jobs.append(
                PanoidJob(
                    provider_id=provider_s,
                    site_id=site_s,
                    sample_id=str(sample_id),
                    lat=lat_s,
                    lng=lng_s,
                    panoid=str(panoid),
                    capture_date=item.get("capture_date"),
                )
            )

    return jobs


# -----------------------
# Tile download + stitch
# -----------------------

def compute_grid_for_zoom(zoom: int) -> Tuple[int, int]:
    """
    Street View tile grid commonly:
      cols = 2^(zoom+1)
      rows = 2^zoom
    Example: zoom=5 => 64 cols, 32 rows?  (Some scripts use 32x16 at z=5)
    BUT you've previously used: cols=32 rows=16 at zoom=5.

    We'll follow YOUR earlier observed mapping:
      cols = 2^zoom
      rows = 2^(zoom-1)
    zoom=5 => cols=32 rows=16
    """
    if zoom < 1:
        raise ValueError("zoom must be >= 1")
    cols = 2 ** zoom
    rows = 2 ** (zoom - 1)
    return cols, rows


def tile_url(panoid: str, zoom: int, x: int, y: int) -> str:
    # Standard streetview tile endpoint pattern.
    # This pattern works widely; if your earlier script uses a different one, keep yours instead.
    return (
        "https://streetviewpixels-pa.googleapis.com/v1/tile"
        f"?panoid={panoid}&zoom={zoom}&x={x}&y={y}"
    )


def fetch_tile(session: requests.Session, url: str, timeout: float) -> Optional[bytes]:
    try:
        r = session.get(url, timeout=timeout)
        if r.status_code != 200:
            return None
        ctype = (r.headers.get("content-type") or "").lower()
        if "image" not in ctype:
            return None
        return r.content
    except Exception:
        return None


def stitch_tiles(
    panoid: str,
    zoom: int,
    session: requests.Session,
    timeout: float,
    max_fail_frac: float,
    retry_per_tile: int,
    tile_sleep_s: float,
) -> Image.Image:
    cols, rows = compute_grid_for_zoom(zoom)

    # Download first tile to determine tile size
    first = None
    first_xy = None

    # We’ll attempt (0,0) first; if missing, search a few tiles for a valid one
    probe_coords = [(0, 0), (cols // 2, rows // 2), (cols - 1, rows - 1)]
    for (px, py) in probe_coords:
        data = fetch_tile(session, tile_url(panoid, zoom, px, py), timeout=timeout)
        if data:
            first = data
            first_xy = (px, py)
            break

    if not first:
        raise RuntimeError("no tiles found to stitch")

    with Image.open(BytesIO(first)) as im0:
        tile_w, tile_h = im0.size

    # Create mosaic
    mosaic = Image.new("RGB", (cols * tile_w, rows * tile_h))
    total = cols * rows
    fails = 0

    # Place first
    def paste_bytes(x: int, y: int, b: bytes) -> None:
        with Image.open(BytesIO(b)) as im:
            mosaic.paste(im.convert("RGB"), (x * tile_w, y * tile_h))

    paste_bytes(first_xy[0], first_xy[1], first)

    # Download all
    for y in range(rows):
        for x in range(cols):
            if first_xy and x == first_xy[0] and y == first_xy[1]:
                continue

            url = tile_url(panoid, zoom, x, y)

            b = None
            for _ in range(retry_per_tile):
                b = fetch_tile(session, url, timeout=timeout)
                if b:
                    break
                if tile_sleep_s > 0:
                    time.sleep(tile_sleep_s)

            if not b:
                fails += 1
                # Early abort if too many failures (prevents “stuck forever” behavior)
                if fails / total > max_fail_frac:
                    raise RuntimeError(f"too many missing tiles ({fails}/{total})")
                continue

            paste_bytes(x, y, b)

    return mosaic


# Pillow BytesIO import
from io import BytesIO


# -----------------------
# Main
# -----------------------

def build_output_filename(job: PanoidJob, ext: str) -> str:
    # Include providerID, siteID, lat, lng, sample_id, panoid
    # (sample_id is important because lat/lng are different per sampling)
    p = sanitize_filename_component(job.provider_id)
    s = sanitize_filename_component(job.site_id)
    lat = sanitize_filename_component(job.lat)
    lng = sanitize_filename_component(job.lng)
    sid = sanitize_filename_component(job.sample_id)
    pano = sanitize_filename_component(job.panoid)
    return f"p{p}_s{s}_lat{lat}_lng{lng}_{sid}_{pano}.{ext}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status-json", required=True, help="Phase 2 output: output_status.jsonl (recommended) or .json")
    ap.add_argument("--outdir", required=True, help="Directory to save mosaics")
    ap.add_argument("--zoom", type=int, default=5)
    ap.add_argument("--stitch", action="store_true", help="Download tiles and stitch mosaic")
    ap.add_argument("--ext", default="jpg", choices=["jpg", "png"])
    ap.add_argument("--start-from", type=int, default=0, help="Skip first N panoid jobs (after flattening)")
    ap.add_argument("--limit", type=int, default=0, help="0=no limit; otherwise stop after N jobs")

    # robustness / speed knobs
    ap.add_argument("--http-timeout", type=float, default=10.0, help="Per-tile HTTP timeout seconds")
    ap.add_argument("--retry-per-tile", type=int, default=2)
    ap.add_argument("--tile-sleep", type=float, default=0.0, help="Sleep between tile retries")
    ap.add_argument("--max-fail-frac", type=float, default=0.35, help="Abort pano if missing tiles exceed this fraction")
    ap.add_argument("--panoid-retries", type=int, default=2, help="Retry whole pano mosaic on failure")
    ap.add_argument("--backoff-base", type=float, default=1.0)
    ap.add_argument("--backoff-max", type=float, default=20.0)
    ap.add_argument("--skip-existing", action="store_true", help="Skip if output file exists")
    args = ap.parse_args()

    status_path = Path(args.status_json)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    # Flatten jobs
    jobs: List[PanoidJob] = []
    for rec in iter_status_records(status_path):
        jobs.extend(extract_jobs_from_record(rec))

    print(f"Found {len(jobs)} panoid jobs (across samples).")
    cols, rows = compute_grid_for_zoom(args.zoom)
    print(f"Zoom {args.zoom} grid: cols={cols} rows={rows} tiles={cols*rows} per panoid")

    sess = requests.Session()
    # lightweight headers help avoid odd responses
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120 Safari/537.36"
    })

    done = 0
    for i, job in enumerate(jobs):
        if i < args.start_from:
            continue
        if args.limit and done >= args.limit:
            break

        out_name = build_output_filename(job, args.ext)
        out_path = outdir / out_name

        if args.skip_existing and out_path.exists():
            print(f"[{i}] SKIP exists: {out_path.name}")
            done += 1
            continue

        if not args.stitch:
            print(f"[{i}] DRY (no --stitch): would write {out_path.name}")
            done += 1
            continue

        ok = False
        last_err = None

        for attempt in range(1, args.panoid_retries + 1):
            try:
                t0 = time.time()
                mosaic = stitch_tiles(
                    panoid=job.panoid,
                    zoom=args.zoom,
                    session=sess,
                    timeout=args.http_timeout,
                    max_fail_frac=args.max_fail_frac,
                    retry_per_tile=args.retry_per_tile,
                    tile_sleep_s=args.tile_sleep,
                )

                # save
                tmp = out_path.with_suffix(out_path.suffix + ".partial")
                if tmp.exists():
                    tmp.unlink()

                if args.ext == "jpg":
                    mosaic.save(tmp, "JPEG", quality=92)
                else:
                    mosaic.save(tmp, "PNG")

                tmp.replace(out_path)

                dt = time.time() - t0
                print(f"[{i}] OK {job.panoid} -> {out_path.name} ({dt:.1f}s)")
                ok = True
                break

            except Exception as e:
                last_err = e
                # Backoff so we never “hang” on one panoid
                backoff = min(args.backoff_max, args.backoff_base * (2 ** (attempt - 1)))
                backoff *= (0.8 + random.random() * 0.4)
                print(f"[{i}] FAIL attempt {attempt}/{args.panoid_retries} panoid={job.panoid}: {e} (sleep {backoff:.1f}s)")
                time.sleep(backoff)

        if not ok:
            print(f"[{i}] FINAL FAIL panoid={job.panoid}: {last_err}")

        done += 1

    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

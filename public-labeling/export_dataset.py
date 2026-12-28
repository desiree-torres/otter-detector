"""
Pulls labeled frames and their boxes from the labeling Supabase project and
writes a YOLO dataset whose train/valid split cannot leak.

Why the split is by time block, not by frame:
  Frames from one clip are near-duplicates, and clips a few minutes apart show
  the same otters in the same light. A per-frame shuffle puts near-copies of
  every validation frame into training and inflates mAP. Here every frame is
  grouped by (day, 10-minute block) of its clip, and whole blocks go to one side.

How a block is assigned:
  Blocks listed in val_blocks.txt are validation. Other blocks on days that file
  already covers are training. Blocks on later days are assigned by a hash of
  their name. Either way a block's side never changes when new labels arrive. The validation set grows but never reshuffles, which keeps
  scores comparable between models and across learning-curve runs.

Output:
  <out>/train/{images,labels}  <out>/valid/{images,labels}
  <out>/data.yaml  <out>/split.csv   (one row per frame: path, clip, block, split, boxes)

Run from public-labeling/:
  ../.venv/bin/python export_dataset.py                 # -> dataset_v3/
  ../.venv/bin/python export_dataset.py --out dataset_v4
"""

import argparse
import csv
import hashlib
import io
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from dotenv import dotenv_values
from PIL import Image
from supabase import create_client

HERE = Path(__file__).resolve().parent
LABEL_ENV = HERE / "labeling-ui" / ".env"   # the volunteer labeling project
FRAMES_BUCKET = "frames"
BLOCK_MINUTES = 10
VAL_BLOCKS_FILE = HERE / "val_blocks.txt"   # pinned val blocks; wins over the hash
VAL_SALT = "otter-val-v1"   # changing this reshuffles the whole val set — don't
CLIP_RE = re.compile(r"otters-(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})")


def block_of(clip: str) -> str:
    """otters-2026-11-11-1547-2 -> '2026-11-11 15:40'."""
    m = CLIP_RE.match(clip)
    if not m:
        return f"unknown {clip}"
    day, hh, mm = m.group(1), int(m.group(2)), int(m.group(3))
    return f"{day} {hh:02d}:{mm // BLOCK_MINUTES * BLOCK_MINUTES:02d}"


def pinned_val_blocks() -> set[str]:
    if not VAL_BLOCKS_FILE.exists():
        return set()
    return {ln.strip() for ln in VAL_BLOCKS_FILE.read_text().splitlines()
            if ln.strip() and not ln.startswith("#")}


PINNED_VAL = pinned_val_blocks()

EXCLUDED_FILE = HERE / "excluded_frames.txt"   # night-mode (gray) frames kept for volunteer credit only


def excluded_frames() -> set[str]:
    if not EXCLUDED_FILE.exists():
        return set()
    return {ln.strip() for ln in EXCLUDED_FILE.read_text().splitlines()
            if ln.strip() and not ln.startswith("#")}


def split_of(block: str, val_frac: float) -> str:
    if PINNED_VAL:
        if block in PINNED_VAL:
            return "valid"
        if block.split()[0] <= max(b.split()[0] for b in PINNED_VAL):
            return "train"   # a day the pinned list already covers
    h = int(hashlib.sha1(f"{VAL_SALT}:{block}".encode()).hexdigest(), 16)
    return "valid" if (h % 10_000) / 10_000 < val_frac else "train"


def to_yolo(box, img_w, img_h):
    """Pixel {x,y,width,height} -> normalized YOLO line, clipped to the image."""
    x, y, w, h = box["x"], box["y"], box["width"], box["height"]
    if w < 0:   # drawn right-to-left
        x, w = x + w, -w
    if h < 0:   # drawn bottom-to-top
        y, h = y + h, -h
    x0, y0 = max(0.0, x), max(0.0, y)
    x1, y1 = min(float(img_w), x + w), min(float(img_h), y + h)
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    cx, cy = (x0 + x1) / 2 / img_w, (y0 + y1) / 2 / img_h
    return f"0 {cx:.6f} {cy:.6f} {(x1 - x0) / img_w:.6f} {(y1 - y0) / img_h:.6f}"


def fetch_all(sb, table, cols, **eq):
    out, start = [], 0
    while True:
        q = sb.table(table).select(cols)
        for k, v in eq.items():
            q = q.eq(k, v)
        page = q.range(start, start + 999).execute().data
        out += page
        if len(page) < 1000:
            return out
        start += 1000


def check_empty(out: Path):
    stale = [p for p in (out / "train" / "images", out / "valid" / "images") if p.exists() and any(p.iterdir())]
    if stale:
        sys.exit(f"{out} already has images — pick a new --out or delete it first, "
                 "so frames from an old export can't mix in.")


def fetch_labeled(sb):
    """-> (images {id: row}, latest {image_id: boxes}) for every labeled frame."""
    print("Fetching labeled frames...")
    images = {r["id"]: r for r in fetch_all(sb, "images", "id, storage_path, filename", is_labeled=True)}
    labels = fetch_all(sb, "labels", "image_id, boxes, created_at")
    latest = {}
    for lab in sorted(labels, key=lambda r: r["created_at"]):   # admin corrections win
        if lab["image_id"] in images:
            latest[lab["image_id"]] = lab["boxes"] or []
    print(f"  {len(latest)} labeled frames")
    return images, latest


def build_rows(images, latest, val_frac, allowed_ids=None):
    """One row per frame to export, with its time block and split.
    allowed_ids (a set of image ids) restricts the export; None means every labeled frame.
    Frames listed in excluded_frames.txt (night-mode frames) are always skipped."""
    excluded = excluded_frames()
    rows, skipped = [], 0
    for img_id, boxes in latest.items():
        if allowed_ids is not None and img_id not in allowed_ids:
            continue
        path = images[img_id]["storage_path"]
        if path in excluded:
            skipped += 1
            continue
        clip = path.split("/")[0]
        block = block_of(clip)
        rows.append({"image_id": img_id, "path": path, "clip": clip, "block": block,
                     "split": split_of(block, val_frac), "boxes": boxes})
    if skipped:
        print(f"  skipped {skipped} frames listed in {EXCLUDED_FILE.name}")
    return rows


def export_rows(rows, out: Path, url: str, workers: int, cache: Path | None = None):
    """Download the frames and write the YOLO dataset under `out`.
    cache: optional dir that keeps raw downloads so several datasets can reuse them.
    Returns the rows that were written (each gains n_boxes)."""
    for split in ("train", "valid"):
        (out / split / "images").mkdir(parents=True, exist_ok=True)
        (out / split / "labels").mkdir(parents=True, exist_ok=True)
    if cache:
        cache.mkdir(parents=True, exist_ok=True)

    session = requests.Session()

    def download(row):
        name = Path(row["path"]).name
        if cache and (cache / name).exists():
            return (cache / name).read_bytes(), None
        for attempt in range(8):   # Supabase answers 429 when downloads come too fast: back off and retry
            r = session.get(f"{url}/storage/v1/object/public/{FRAMES_BUCKET}/{row['path']}", timeout=60)
            if r.status_code not in (429, 502, 503, 504):
                break
            time.sleep(min(2 ** attempt, 30))
        if r.status_code != 200:
            return None, f"SKIP {row['path']} ({r.status_code})"
        if cache:
            (cache / name).write_bytes(r.content)
        return r.content, None

    def write(row):
        content, err = download(row)
        if err:
            return err
        img_w, img_h = Image.open(io.BytesIO(content)).size
        name = Path(row["path"]).name   # otters-...-HHMM_00012.jpg keeps the clip in the name
        d = out / row["split"]
        (d / "images" / name).write_bytes(content)
        lines = [ln for ln in (to_yolo(b, img_w, img_h) for b in row["boxes"]) if ln]
        (d / "labels" / f"{Path(name).stem}.txt").write_text("\n".join(lines))
        row["n_boxes"] = len(lines)
        return None

    print(f"Downloading {len(rows)} frames to {out.name}...")
    with ThreadPoolExecutor(workers) as pool:
        for i, err in enumerate(pool.map(write, rows), 1):
            if err:
                print(" ", err)
            if i % 200 == 0 or i == len(rows):
                print(f"  {i}/{len(rows)}")
    rows = [r for r in rows if "n_boxes" in r]

    with open(out / "split.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["path", "clip", "block", "split", "n_boxes"])
        w.writeheader()
        for r in sorted(rows, key=lambda r: r["path"]):
            w.writerow({k: r[k] for k in w.fieldnames})

    (out / "data.yaml").write_text(
        f"path: {out.resolve()}\ntrain: train/images\nval: valid/images\n\n"
        "nc: 1\nnames: ['Southern Sea Otter']\n"
    )
    return rows


def summarize(rows):
    """Per-split totals: the numbers that say whether a split is usable."""
    s = defaultdict(lambda: defaultdict(int))
    for r in rows:
        t = s[r["split"]]
        t["frames"] += 1
        t["empty"] += r["n_boxes"] == 0
        t["boxes"] += r["n_boxes"]
        t.setdefault("clips", set()).add(r["clip"])
        t.setdefault("blocks", set()).add(r["block"])
    return s


def print_summary(s):
    print()
    for split in ("train", "valid"):
        t = s[split]
        print(f"{split:5}  {t['frames']:5} frames  {t['boxes']:5} boxes  "
              f"{t['empty'] / max(t['frames'], 1):4.0%} empty  "
              f"{len(t.get('clips', ()))} clips  {len(t.get('blocks', ()))} blocks")
    print("valid blocks:", ", ".join(sorted(s["valid"].get("blocks", ()))))


def main():
    ap = argparse.ArgumentParser(description="Labeled Supabase frames -> leak-free YOLO dataset")
    ap.add_argument("--out", default="dataset_v3", help="output dir (relative to public-labeling/)")
    ap.add_argument("--val-frac", type=float, default=0.2, help="share of time blocks sent to valid")
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()

    env = dotenv_values(LABEL_ENV)
    url, key = env.get("SUPABASE_URL"), env.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        sys.exit(f"SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in {LABEL_ENV}")
    sb = create_client(url, key)

    out = HERE / args.out
    check_empty(out)

    images, latest = fetch_labeled(sb)
    if not latest:
        sys.exit("Nothing to export.")
    rows = export_rows(build_rows(images, latest, args.val_frac), out, url, args.workers)

    print_summary(summarize(rows))
    print(f"\nDataset: {out.resolve()}")
    print("Train v3 (fine-tune from v2), from public-labeling/:")
    print(f"  ../.venv/bin/yolo detect train model=../models/otter_v2.pt data={out.resolve() / 'data.yaml'} "
          "epochs=50 imgsz=640 lr0=0.0001 device=mps name=v3")


if __name__ == "__main__":
    main()

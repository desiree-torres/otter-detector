"""
Pick the 10-minute-spaced frames that volunteers tag for water visibility.

Frame time comes from the filename, e.g. otters-2026-11-11-1547-2_00012.jpg is
clip start 2026-11-11 15:47 plus (12 - 1) / fps seconds. Frames whose names
don't match (older frame_00001.jpg names) are skipped.

Picks are written to `water_sample` (db/water_schema.sql). Existing picks are
never moved: new picks must be at least --gap-minutes from every existing one,
so re-running only adds frames. Labeled frames are considered first because they
can go straight into a detector dataset; unlabeled frames fill the remaining gaps.

Re-run this after new clips are cut by clips_to_frames.py (not automatic).

Run from public-labeling/:
  ../.venv/bin/python select_water_sample.py --dry-run
  ../.venv/bin/python select_water_sample.py
  ../.venv/bin/python -m unittest select_water_sample     # spacing test
"""

import argparse
import re
import sys
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABEL_ENV = HERE / "labeling-ui" / ".env"
NAME_RE = re.compile(r"otters-(\d{4})-(\d{2})-(\d{2})-(\d{2})(\d{2})(?:-\d+)?_(\d+)\.jpg$")


def frame_time(filename: str, fps: float = 1.0) -> datetime | None:
    m = NAME_RE.search(filename)
    if not m:
        return None
    y, mo, d, hh, mm, n = map(int, m.groups())
    return datetime(y, mo, d, hh, mm) + timedelta(seconds=(n - 1) / fps)


def pick_spaced(candidates, kept, gap: timedelta):
    """Greedy in time order: keep each (time, key) at least `gap` from everything kept.

    `kept` is a list of already-kept times (not modified). Returns the new picks.
    """
    taken = sorted(kept)
    picks = []
    for t, key in sorted(candidates, key=lambda c: c[0]):
        if all(abs(t - k) >= gap for k in taken):
            taken.append(t)
            picks.append((t, key))
    return picks


class SpacingTest(unittest.TestCase):
    def test_keeps_first_and_third(self):
        d = datetime(2026, 11, 11)
        cands = [(d.replace(hour=15, minute=47), "a"),
                 (d.replace(hour=15, minute=52), "b"),
                 (d.replace(hour=15, minute=57, second=30), "c")]
        self.assertEqual([k for _, k in pick_spaced(cands, [], timedelta(minutes=10))], ["a", "c"])

    def test_respects_existing_picks(self):
        d = datetime(2026, 11, 11, 15, 47)
        picks = pick_spaced([(d + timedelta(minutes=5), "x")], [d], timedelta(minutes=10))
        self.assertEqual(picks, [])

    def test_filename_time(self):
        self.assertEqual(frame_time("otters-2026-11-11-1547-2_00012.jpg"), datetime(2026, 11, 11, 15, 47, 11))
        self.assertIsNone(frame_time("frame_00001.jpg"))


def fetch_all(sb, table, cols, order="id", **eq):
    out, start = [], 0
    while True:
        q = sb.table(table).select(cols)
        for k, v in eq.items():
            q = q.eq(k, v)
        page = q.order(order).range(start, start + 999).execute().data
        out += page
        if len(page) < 1000:
            return out
        start += 1000


def main():
    from dotenv import dotenv_values
    from supabase import create_client

    ap = argparse.ArgumentParser(description="Choose 10-minute-spaced frames for water tagging")
    ap.add_argument("--gap-minutes", type=float, default=10)
    ap.add_argument("--fps", type=float, default=1.0, help="must match clips_to_frames.py")
    ap.add_argument("--dry-run", action="store_true", help="print counts, write nothing")
    args = ap.parse_args()

    env = dotenv_values(LABEL_ENV)
    url, key = env.get("SUPABASE_URL"), env.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        sys.exit(f"SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in {LABEL_ENV}")
    sb = create_client(url, key)
    gap = timedelta(minutes=args.gap_minutes)

    images = fetch_all(sb, "images", "id, filename, is_labeled")
    existing = {r["image_id"]: datetime.fromisoformat(r["frame_time"])
                for r in fetch_all(sb, "water_sample", "image_id, frame_time", order="image_id")}
    kept = list(existing.values())

    timed, skipped = {True: [], False: []}, 0
    for r in images:
        if r["id"] in existing:
            continue
        t = frame_time(r["filename"], args.fps)
        if t is None:
            skipped += 1
            continue
        timed[bool(r["is_labeled"])].append((t, r["id"]))
    print(f"{len(images)} frames, {len(existing)} already sampled, {skipped} skipped (filename not parseable)")

    labeled_ids = {r["id"] for r in images if r["is_labeled"]}
    picks = pick_spaced(timed[True], kept, gap)                       # pass 1: labeled frames win their windows
    picks += pick_spaced(timed[False], kept + [t for t, _ in picks], gap)   # pass 2: unlabeled fill the gaps
    picks.sort()

    n_lab = sum(1 for _, i in picks if i in labeled_ids)
    print(f"new picks: {len(picks)} ({n_lab} labeled, {len(picks) - n_lab} unlabeled)")
    for day, n in sorted(Counter(t.date() for t, _ in picks).items()):
        print(f"  {day}  {n}")

    if args.dry_run:
        print("--dry-run: nothing written")
        return
    rows = [{"image_id": i, "frame_time": t.isoformat()} for t, i in picks]
    for s in range(0, len(rows), 500):
        sb.table("water_sample").insert(rows[s:s + 500]).execute()
    total = len(existing) + len(picks)
    print(f"water_sample now has {total} frames")


if __name__ == "__main__":
    main()

"""
The frozen test set: which frames are in it, and how far labeling has got.

test_frames.txt lists the frames. export_dataset.py sends them to <out>/test and
keeps every other frame filmed on the same days out of training and validation,
so no near-copy of a test frame is ever trained on.

Rules: never train on it, never pick a model, epoch or threshold with it. Tune on
validation; run the test set once per finished model. Add days, never remove lines.

Run from public-labeling/:
  ../.venv/bin/python test_set.py                    # labeling progress (read-only)
  ../.venv/bin/python test_set.py --add 2026-12-22   # freeze a new, never-trained-on day
  ../.venv/bin/python test_set.py --queue            # serve unlabeled test frames to volunteers first
"""

import argparse
import re
import sys
from collections import defaultdict

from dotenv import dotenv_values
from supabase import create_client

from export_dataset import LABEL_ENV, TEST_FILE, day_of, fetch_all, listed_frames

EVERY = 3                    # frames are cut at 1 fps; neighbours are near-duplicates
QUEUE_PRIORITY = 1_000_000   # above anything rank_unlabeled.py writes


def add_day(sb, day, skip):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        sys.exit("--add takes a day like 2026-12-22")
    have = listed_frames(TEST_FILE)
    if day in {day_of(p) for p in have}:
        sys.exit(f"{day} is already in {TEST_FILE.name}; a frozen day is not re-picked")
    clips = defaultdict(list)
    for r in fetch_all(sb.table("images").select("storage_path, is_labeled")
                       .like("storage_path", f"otters-{day}-%").order("id")):
        clips[r["storage_path"].split("/")[0]].append(r)
    if any(r["is_labeled"] for rows in clips.values() for r in rows):
        sys.exit(f"{day} already has labeled frames, so a model may have trained on it. Pick another day.")
    picked = [r["storage_path"] for clip, rows in sorted(clips.items()) if clip not in skip
              for r in sorted(rows, key=lambda r: r["storage_path"])[::EVERY]]
    if not picked:
        sys.exit(f"no frames for {day}")
    with open(TEST_FILE, "a") as f:
        if not have:
            f.write("# Frozen test set (see test_set.py). Never remove a line, never train on these days.\n")
        f.write(f"# {day}: every {EVERY}rd frame of each clip"
                + (f"; skipped {', '.join(sorted(skip))}" if skip else "") + "\n")
        f.writelines(p + "\n" for p in picked)
    print(f"added {len(picked)} frames from {len(clips) - len(skip & set(clips))} clips on {day}")


def main():
    ap = argparse.ArgumentParser(description="Frozen test set: add a day, queue it, check progress")
    ap.add_argument("--add", metavar="DAY")
    ap.add_argument("--skip-clip", action="append", default=[], help="clip to leave out, e.g. dusk (repeatable)")
    ap.add_argument("--queue", action="store_true", help="WRITES images.priority for unlabeled test frames")
    args = ap.parse_args()

    env = dotenv_values(LABEL_ENV)
    sb = create_client(env["SUPABASE_URL"], env["SUPABASE_SERVICE_KEY"])
    if args.add:
        add_day(sb, args.add, set(args.skip_clip))

    test = listed_frames(TEST_FILE)
    if not test:
        sys.exit(f"{TEST_FILE.name} is empty; start with --add DAY")
    rows = []
    for day in sorted({day_of(p) for p in test}):
        rows += [r for r in fetch_all(sb.table("images").select("id, storage_path, is_labeled")
                                      .like("storage_path", f"otters-{day}-%").order("id"))
                 if r["storage_path"] in test]
    todo = [r["id"] for r in rows if not r["is_labeled"]]
    print(f"test set: {len(test)} frames, {len(rows) - len(todo)} labeled, {len(todo)} to go")
    if len(rows) != len(test):
        print(f"  WARNING: {len(test) - len(rows)} listed frames are missing from the database")

    if args.queue:
        for i in range(0, len(todo), 100):
            sb.table("images").update({"priority": QUEUE_PRIORITY}).in_("id", todo[i:i + 100]).execute()
        print(f"queued {len(todo)} frames ahead of everything else")


if __name__ == "__main__":
    main()

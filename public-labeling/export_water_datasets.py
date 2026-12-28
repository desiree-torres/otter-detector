"""
Per-pool YOLO datasets for the water-visibility experiment.

Pools (from volunteer tags, see select_water_sample.py / the /water page):
  visible, partial, none  -- frames with that tag
  all                     -- every frame that is in any pool (the baseline)

Only frames with BOTH a water tag and otter labels are eligible. Frames are
written by export_dataset.py's exporter, with its time-block split
(block_of / split_of / val_blocks.txt), so every pool shares one split: a frame's
side depends only on its own 10-minute block, so a block can never be train in
one pool and valid in another.

Spreading: tagged frames are ~10 minutes apart, which would leave tiny pools.
--spread-minutes M (default 5) applies each tag to the other labeled frames
of the SAME CLIP within +-M minutes of recording time. A frame's own tag always
wins. A frame covered by tags that disagree is dropped. --spread-minutes 0
exports only frames people actually tagged. Tags on unlabeled frames can spread
onto labeled neighbours.

--equalize (default on) subsamples each pool's TRAIN set (fixed --seed) to the
size of the smallest kept pool's, so a better score can't just mean more data.
The 'all' baseline is cut to the same size. Valid is never subsampled.
--min-frames N skips pools whose train set is smaller (with a warning).

Output: dataset_water/{visible,partial,none,all}/{train,valid,data.yaml,split.csv}
and dataset_water/summary.json.

Run from public-labeling/:
  ../.venv/bin/python export_water_datasets.py
  ../.venv/bin/python export_water_datasets.py --spread-minutes 0 --min-frames 1
"""

import argparse
import json
import random
import shutil
import sys
from collections import defaultdict
from pathlib import Path

from dotenv import dotenv_values
from supabase import create_client

import export_dataset as ed
from select_water_sample import frame_time

POOLS = ("visible", "partial", "none")
HERE = ed.HERE


def spread_tags(tags, images, spread_minutes, fps=1.0):
    """tags {image_id: visibility}, images {image_id: {storage_path, filename}}.
    -> {image_id: (visibility, 'tagged'|'spread')} for every frame that gets a tag.
    Only frames present in `images` are considered; callers pass the labeled ones
    plus any tagged ones (needed as spread sources)."""
    out = {i: (v, "tagged") for i, v in tags.items() if i in images}
    if spread_minutes <= 0:
        return out
    by_clip = defaultdict(list)   # clip -> [(time_s, image_id)]
    for i, im in images.items():
        t = frame_time(im.get("filename") or "", fps)
        if t is not None:
            by_clip[im["storage_path"].split("/")[0]].append((t.timestamp(), i))
    window = spread_minutes * 60
    for frames in by_clip.values():
        sources = [(t, tags[i]) for t, i in frames if i in tags]
        if not sources:
            continue
        for t, i in frames:
            if i in out:
                continue
            near = {v for ts, v in sources if abs(ts - t) <= window}
            if len(near) == 1:   # none -> out of range; 2+ -> tags disagree, drop
                out[i] = (near.pop(), "spread")
    return out


def equalize(rows, n, seed):
    """Keep every valid row and a seeded random n of the train rows."""
    train = sorted((r for r in rows if r["split"] == "train"), key=lambda r: r["path"])
    if len(train) <= n:
        return rows
    keep = {r["path"] for r in random.Random(seed).sample(train, n)}
    return [r for r in rows if r["split"] == "valid" or r["path"] in keep]


def main():
    ap = argparse.ArgumentParser(description="Water-visibility pools -> per-pool YOLO datasets")
    ap.add_argument("--out", default="dataset_water", help="output dir (relative to public-labeling/)")
    ap.add_argument("--spread-minutes", type=float, default=5)
    ap.add_argument("--equalize", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--min-frames", type=int, default=100)
    ap.add_argument("--val-frac", type=float, default=0.2)
    ap.add_argument("--fps", type=float, default=1.0, help="must match clips_to_frames.py")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()

    env = dotenv_values(ed.LABEL_ENV)
    url, key = env.get("SUPABASE_URL"), env.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        sys.exit(f"SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in {ed.LABEL_ENV}")
    sb = create_client(url, key)

    out = HERE / args.out
    for name in (*POOLS, "all"):
        ed.check_empty(out / name)

    labeled, latest = ed.fetch_labeled(sb)
    tags = {r["image_id"]: r["visibility"] for r in ed.fetch_all(sb, "water_tags", "image_id, visibility")}
    print(f"  {len(tags)} water tags")
    if not tags:
        sys.exit("No water tags yet.")

    # Tagged frames that aren't labeled are still spread sources, so look up their names.
    frames = dict(labeled)
    missing = [i for i in tags if i not in frames]
    if missing:
        for r in ed.fetch_all(sb, "images", "id, storage_path, filename"):
            if r["id"] in tags:
                frames.setdefault(r["id"], r)
    assigned = spread_tags(tags, frames, args.spread_minutes, args.fps)
    # Only frames with otter labels can be exported.
    assigned = {i: a for i, a in assigned.items() if i in latest}

    pool_ids = {p: {i for i, (v, _) in assigned.items() if v == p} for p in POOLS}
    pool_ids["all"] = set(assigned)
    rows = {p: ed.build_rows(labeled, latest, args.val_frac, ids) for p, ids in pool_ids.items()}

    train_n = {p: sum(r["split"] == "train" for r in rows[p]) for p in rows}
    kept = [p for p in POOLS if train_n[p] >= args.min_frames]
    for p in POOLS:
        if p not in kept:
            print(f"WARNING: skipping '{p}': {train_n[p]} train frames < --min-frames {args.min_frames}")
    if not kept:
        sys.exit("No pool has enough frames. Lower --min-frames or tag more frames.")
    if train_n["all"] < args.min_frames:
        sys.exit(f"'all' has only {train_n['all']} train frames (< --min-frames {args.min_frames}).")
    kept.append("all")

    target = min(train_n[p] for p in kept if p != "all")
    summary = {"spread_minutes": args.spread_minutes, "equalize": args.equalize,
               "equalized_train_size": target if args.equalize else None,
               "min_frames": args.min_frames, "seed": args.seed, "pools": {}}
    for p in kept:
        if args.equalize:
            rows[p] = equalize(rows[p], target, args.seed)

    cache = out / ".cache"
    results = {}
    for p in kept:
        print(f"\n=== {p} ===")
        results[p] = ed.export_rows(rows[p], out / p, url, args.workers, cache=cache)
    shutil.rmtree(cache, ignore_errors=True)

    side = {}   # block -> split, across pools: must never disagree
    for p, rs in results.items():
        for r in rs:
            if side.setdefault(r["block"], r["split"]) != r["split"]:
                sys.exit(f"BUG: block {r['block']} is train in one pool and valid in another")

    for p in kept:
        s = ed.summarize(results[p])
        kinds = [assigned[r["image_id"]][1] for r in results[p]]
        summary["pools"][p] = {
            "eligible_tagged": sum(1 for i in pool_ids[p] if assigned[i][1] == "tagged"),
            "eligible_spread": sum(1 for i in pool_ids[p] if assigned[i][1] == "spread"),
            "exported_tagged": kinds.count("tagged"),
            "exported_spread": kinds.count("spread"),
            "train_raw": train_n[p],
            "train_equalized": s["train"]["frames"],
            "valid": s["valid"]["frames"],
            "frames_with_otters": {sp: s[sp]["frames"] - s[sp]["empty"] for sp in ("train", "valid")},
            "boxes": {sp: s[sp]["boxes"] for sp in ("train", "valid")},
        }
        print(f"\n{p}:")
        ed.print_summary(s)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))

    print(f"\nDatasets: {out.resolve()}  (summary.json has the counts)")
    print("\nTrain (from the project root, same settings for every run in a round):")
    for label, start, prefix in (("Round A: fresh nano", "yolo26n.pt", "water-"),
                                 ("Round B: fine-tune v4n", "models/otter_v4n.pt", "water-v4n-")):
        print(f"\n# {label}")
        print(f"for p in {' '.join(kept)}; do")
        print(f"  .venv/bin/python preliminary-model/train-mac.py --data public-labeling/{args.out}/$p/data.yaml \\")
        print(f"      --model {start} --name {prefix}$p --seed 0")
        print("done")
    print("\n# Score everything (round 0 = the two existing models)")
    print(f"  .venv/bin/python preliminary-model/compare_water.py --data-dir public-labeling/{args.out} \\")
    print("      --round 0 models/otter_v4n.pt models/otter_v4.pt")


if __name__ == "__main__":
    main()

"""
Score models on every water-visibility pool (visible / partial / none / all).

Same imgsz and conf for every cell, so cells are comparable:
  YOLO(weights).val(data=<pool>/data.yaml, split="val", imgsz=864, conf=0.25, device="mps")

Each model argument is a .pt path, or a run name that resolves to
runs/detect/<name>/weights/best.pt. Use `label=path` to choose the row label.
Results go to runs/water_compare.csv with a `round` column; re-running a round
replaces that round's rows and keeps the others.

Run from the project root (otter-detector/):
  python preliminary-model/compare_water.py --round 0 models/otter_v4n.pt models/otter_v4.pt
  python preliminary-model/compare_water.py --round A water-visible water-partial water-none water-all
  python preliminary-model/compare_water.py --round B water-v4n-visible water-v4n-partial water-v4n-none water-v4n-all
  (smoke test: add --pools visible to score one pool)
"""

import argparse
import csv
from pathlib import Path

from ultralytics import YOLO

ROOT = Path(__file__).resolve().parent.parent
POOLS = ("visible", "partial", "none", "all")
FIELDS = ["round", "model", "pool", "val_frames", "val_boxes", "precision", "recall", "map50", "map50_95"]
NOISY_BELOW = 30   # validation frames; fewer than this and the numbers jump around


def resolve(arg: str):
    label, _, path = arg.partition("=") if "=" in arg else ("", "", arg)
    p = Path(path)
    for cand in (p, ROOT / p, ROOT / "runs" / "detect" / path / "weights" / "best.pt"):
        if cand.suffix == ".pt" and cand.exists():
            return label or (cand.stem if cand.stem != "best" else cand.parent.parent.name), cand
    raise SystemExit(f"Can't find weights for '{arg}'")


def val_counts(pool_dir: Path):
    """(frames, boxes) in the pool's validation split."""
    imgs = list((pool_dir / "valid" / "images").glob("*"))
    boxes = sum(
        1 for f in (pool_dir / "valid" / "labels").glob("*.txt")
        for ln in f.read_text().splitlines() if ln.strip()
    )
    return len(imgs), boxes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="+", help=".pt paths or run names under runs/detect/")
    ap.add_argument("--round", default="0", help="label for this group of models (0, A, B)")
    ap.add_argument("--data-dir", default="public-labeling/dataset_water")
    ap.add_argument("--pools", nargs="+", default=list(POOLS))
    ap.add_argument("--out", default="runs/water_compare.csv")
    args = ap.parse_args()

    data_dir = ROOT / args.data_dir
    pools = [p for p in args.pools if (data_dir / p / "data.yaml").exists()]
    for p in set(args.pools) - set(pools):
        print(f"note: no dataset for pool '{p}' (skipped by --min-frames?)")
    counts = {p: val_counts(data_dir / p) for p in pools}

    rows = []
    for arg in args.models:
        label, weights = resolve(arg)
        model = YOLO(str(weights))
        for p in pools:
            m = model.val(data=str(data_dir / p / "data.yaml"), split="val", imgsz=864, conf=0.25,
                          device="mps", plots=False, verbose=False,
                          project=str(ROOT / "runs" / "water_val"), name="tmp", exist_ok=True).box
            rows.append({"round": args.round, "model": label, "pool": p,
                         "val_frames": counts[p][0], "val_boxes": counts[p][1],
                         "precision": round(float(m.mp), 4), "recall": round(float(m.mr), 4),
                         "map50": round(float(m.map50), 4), "map50_95": round(float(m.map), 4)})

    # Table: mAP50, with the validation size beside each pool name (* = too few frames to trust).
    print(f"\nRound {args.round}: mAP50 (precision / recall in the CSV)")
    heads = [f"{p} ({counts[p][0]}f,{counts[p][1]}b){'*' if counts[p][0] < NOISY_BELOW else ''}" for p in pools]
    w = max(len(r["model"]) for r in rows)
    print(f"{'model':{w}}  " + "  ".join(f"{h:>26}" for h in heads))
    for label in dict.fromkeys(r["model"] for r in rows):
        cells = {r["pool"]: r for r in rows if r["model"] == label}
        print(f"{label:{w}}  " + "  ".join(
            f"{cells[p]['map50']:>6.3f} (mAP50-95 {cells[p]['map50_95']:.3f})".rjust(26) for p in pools))
    if any(counts[p][0] < NOISY_BELOW for p in pools):
        print(f"* fewer than {NOISY_BELOW} validation frames: treat these numbers as noisy")

    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    keep = []
    if out.exists():
        keep = [r for r in csv.DictReader(out.open()) if r["round"] != args.round]
    with out.open("w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=FIELDS)
        wr.writeheader()
        wr.writerows(keep + rows)
    print(f"\nWrote {out}")


if __name__ == "__main__":
    main()

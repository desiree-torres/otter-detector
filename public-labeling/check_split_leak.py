"""
Leak check for rounds 0 and B of the water experiment.

otter_v4 / otter_v4n were trained on dataset_v4. Every validation block in
dataset_water must NOT have been a training block there. Compares the split.csv
files (rebuild v4's with `export_dataset.py --out dataset_v4` if it isn't on disk).

  ../.venv/bin/python check_split_leak.py dataset_water dataset_v4

Exit code 1 (and a list of blocks) if any water validation block was v4 training data.
Blocks v4 never saw are fine.
"""
import csv
import sys
from pathlib import Path


def blocks(split_csv: Path):
    out = {}
    for r in csv.DictReader(split_csv.open()):
        out.setdefault(r["block"], set()).add(r["split"])
    return out


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    water_dir, v4_dir = (Path(a) for a in sys.argv[1:])
    v4 = blocks(v4_dir / "split.csv")
    bad, new = set(), set()
    for pool in sorted(p for p in water_dir.iterdir() if (p / "split.csv").exists()):
        for block, sides in blocks(pool / "split.csv").items():
            if "valid" not in sides:
                continue
            if block not in v4:
                new.add(block)
            elif "train" in v4[block]:
                bad.add(block)
    if bad:
        print("LEAK: these water validation blocks were v4 training data:", ", ".join(sorted(bad)))
        sys.exit(1)
    print(f"OK: no water validation block was v4 training data ({len(new)} valid blocks are newer than v4).")


if __name__ == "__main__":
    main()

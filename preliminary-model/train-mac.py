"""
Train otter_v4 on the Mac GPU (Apple Silicon, device="mps").

Data: public-labeling/dataset_v4 (export_dataset.py --out dataset_v4) —
split by 10-minute time block, so validation scores are honest and comparable to v3.

Run from the project root (otter-detector/):
  python preliminary-model/train-mac.py                                  # yolo26s from scratch -> runs/detect/v4
  python preliminary-model/train-mac.py --data public-labeling/dataset_water/visible/data.yaml --model yolo26n.pt --name water-visible --seed 0
  python preliminary-model/train-mac.py --model models/otter_v3.pt --name v4n --batch 16
                                                                         # fine-tune v3 (nano) -> runs/detect/v4n
Best weights: runs/detect/<name>/weights/best.pt
"""

import argparse
from pathlib import Path

import albumentations as A
from ultralytics import YOLO

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "public-labeling" / "dataset_v4" / "data.yaml"

# Extra augmentations aimed at the otter-cam stream (applied on the fly, files aren't changed).
otter_cam_augs = [
    A.ToGray(p=0.15),                                    # don't lean on color alone (fog, dusk, glare)
    A.ImageCompression(quality_range=(40, 90), p=0.3),   # YouTube / 480p CRF-24 compression artifacts
    A.Blur(blur_limit=(3, 5), p=0.1),                    # slight focus / motion softness
    A.GaussNoise(p=0.1),                                 # sensor noise in low light
    A.CLAHE(p=0.05),                                     # contrast changes
]

ap = argparse.ArgumentParser()
ap.add_argument("--model", default="yolo26s.pt", help="starting weights (yolo26s.pt downloads on first run)")
ap.add_argument("--name", default="v4", help="run folder under runs/detect/")
ap.add_argument("--batch", type=int, default=8, help="16 used ~15 GB with yolo26s and swapped on an 18 GB Mac")
ap.add_argument("--epochs", type=int, default=80)
ap.add_argument("--data", default=str(DATA), help="dataset data.yaml (default: public-labeling/dataset_v4)")
ap.add_argument("--seed", type=int, default=0, help="random seed; also turns on deterministic training")
args = ap.parse_args()

start = Path(args.model)
model = YOLO(str(ROOT / start) if (ROOT / start).exists() else args.model)

model.train(
    data=str(Path(args.data).resolve()),
    seed=args.seed,
    deterministic=True,
    device="mps",       # Apple Silicon GPU
    imgsz=864,          # frames are 854x480: train at native resolution instead of shrinking to 640
    batch=args.batch,
    epochs=args.epochs,
    patience=20,        # stop early if val mAP hasn't improved for 20 epochs
    workers=4,
    # built-in augmentation (on the fly)
    fliplr=0.5,         # horizontal flip: yes
    flipud=0.0,         # vertical flip: no, otters are never upside-down
    hsv_v=0.5,          # brightness range (default 0.4) for glare / overcast / dusk
    hsv_s=0.7,
    scale=0.6,          # zoom in/out (default 0.5) so near and far otters are both covered
    mosaic=1.0,
    close_mosaic=10,    # last 10 epochs on plain images
    augmentations=otter_cam_augs,
    project=str(ROOT / "runs" / "detect"),
    name=args.name,
    exist_ok=True,      # rerunning overwrites runs/detect/<name> instead of making <name>2
)

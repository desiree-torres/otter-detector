# Southern Sea Otter Detector

A YOLO object-detection model fine-tuned to find Southern Sea Otters on the
Monterey Bay Aquarium's live otter cam — plus the infrastructure around it that
records footage, gets it labeled by volunteers, scores each model, and feeds the
next version. Detection is the first stage of a larger goal: classify and log
otter behavior, then combine it with visitor, weather and water data for a
research paper on animal care.

```
YouTube otter cam
      │
      ▼
ec2-recorder/        motion_recorder.py ──▶ Supabase `clips` (or S3)
                     record_full.sh     ──▶ continuous 30-min chunks, local
      │
      ▼
public-labeling/     clips_to_frames.py ──▶ 1 fps frames on the volunteer site
      │                                       │
      │                       volunteers draw boxes, earn service hours
      ▼                                       │
  export_dataset.py ◀─────────────────────────┘   (split by 10-min block)
      │
      ▼
preliminary-model/train-mac.py ──▶ runs/detect/<name> ──▶ models/otter_vN.pt
      │
      ▼
compare_clip.py · label_review.py   score the model, fix bad labels, repeat
```

**Read [`docs/PIPELINE.md`](docs/PIPELINE.md) for how the whole thing works
end to end** — what each stage does, why it's built that way, and how to run a
full cycle. The project showcase at
[`/showcase`](https://otter-detector-neon.vercel.app/showcase/) on the labeling
site walks through the models, scores and decisions with interactive figures.
This page is just the map.

## Directories

| Directory | What lives there | Docs |
|---|---|---|
| `preliminary-model/` | Training (`train-mac.py`), live-stream and clip viewers, and `compare_clip.py`, which runs every model side by side on one clip | [README](preliminary-model/README.md) |
| `ec2-recorder/` | The recorder: watches the cam, detects motion, uploads one clip per event to Supabase or S3. `record_full.sh` records the full stream instead | [README](ec2-recorder/README.md) |
| `auto-labeling/` | The S3 path: pulls clips, cuts frames, runs the model, and routes each frame to auto-accept / human review / eval | [README](auto-labeling/README.md) |
| `public-labeling/` | Everything human-facing: the volunteer labeling site and showcase, the model review pages, `label_review.py`, the exporters, and the FastAPI backend | [README](public-labeling/README.md) |
| `models/` | Promoted model weights, `otter_v1.pt` … `otter_v4n.pt`. Gitignored, so **a fresh clone won't have them**; train them or copy them in. | — |
| `runs/` | Ultralytics training output — charts, sample batches, weights. Local only, gitignored. | — |

## Models

Each model was trained on what the previous one got wrong.

| Model | Started from | Trained on | Character |
|---|---|---|---|
| `otter_v1.pt` | yolo26n | 347 Roboflow images, 640 px | Aggressive: high recall, many false alarms |
| `otter_v2.pt` | v1 | 937 frames from the first volunteer export | Conservative: misses about half the otters, mostly ones in the water |
| `otter_v3.pt` | v2 | `dataset_v3` (1,689 frames), 640 px | First model on the November volunteer labels; fails on the December camera view |
| `otter_v4.pt` | yolo26s (larger) | `dataset_v4` (3,449 frames), 864 px | Highest precision; the first model that works on the new camera view |
| `otter_v4n.pt` | v3 (nano) | `dataset_v4`, 864 px | **Current best:** F1 0.52 on held-out frames, about 4× smaller than v4 |

v4 and v4n find about half the volunteer-labeled otters in held-out frames.
Otters swimming in dark water are still the most common miss. Scores and their
caveats are in [`docs/PIPELINE.md`](docs/PIPELINE.md#where-the-models-stand)
and on the showcase page.

## Quickstart

```bash
git clone <your-repo-url>
cd otter-detector

python3 -m venv .venv
source .venv/bin/activate            # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# watch otter_v4n on the live cam
cd preliminary-model && python yt-test4n.py    # 'q' to quit

# or run every model on one clip and write a side-by-side grid video
python preliminary-model/compare_clip.py ~/Desktop/otterclips/<clip>.mp4
```

What's in the clone and what isn't: the seed Roboflow dataset **is** committed at
`preliminary-model/dataset/`. Model weights (`*.pt`), `runs/`, exported datasets,
`*.mp4`, `.env` files and `cookies.txt` are gitignored — you'll need to train or
copy in a model before the detection scripts will run.

## One training cycle

Run from `public-labeling/` unless noted.

1. **Record** daylight footage: `motion_recorder.py` in Supabase mode (see the
   [recorder README](ec2-recorder/README.md#supabase-mode-upload-clips-to-supabase-storage-instead-of-s3)).
2. **Cut frames** for volunteers: `python clips_to_frames.py --watch`.
3. **Fix labels** where the model and volunteers disagree: `python label_review.py`.
4. **Export** a dataset: `python export_dataset.py --out dataset_vN`.
5. **Train** from the project root: `python preliminary-model/train-mac.py --name vN`.
6. **Compare** against the older models with `compare_clip.py`, then copy the
   keeper from `runs/detect/vN/weights/best.pt` to `models/otter_vN.pt`.

To tag each otter as water, land and/or underwater, use the **Locations** tab on the
labeling site's `/admin` page. Tags are stored on the box in `labels.boxes`
(`"locations": ["water", "land"]`). `python export_locations.py` writes them to a CSV,
and `--sort-into sorted` also copies the frames into one folder per combination.

## Data rules

- **Split by time, never by frame.** `export_dataset.py` assigns whole 10-minute
  blocks to train or validation. Blocks in `public-labeling/val_blocks.txt` stay
  in validation forever, so scores stay comparable across versions; never remove
  a line from it.
- **Never train on the test set.** `public-labeling/test_frames.txt` is a frozen
  list of frames from days no model has trained on; the exporter keeps those whole
  days out of training. Tune on validation, and run the test set once per finished
  model. `test_set.py` shows labeling progress.
- **Daylight only.** The cam switches to a gray night mode about 20 minutes after
  sunset, and those frames make poor training data. Gray frames that volunteers
  already labeled are kept for their service-hour credit but listed in
  `public-labeling/excluded_frames.txt`, which the exporter skips.
- **Two Supabase projects.** Recorder clips live in one (`public-labeling/.env`),
  the labeling site in another (`public-labeling/labeling-ui/.env`).
  `clips_to_frames.py` bridges them.

## What you need for which part

| To do this | You need |
|---|---|
| Run a model on the live stream or a local clip | Python venv + `ffmpeg` |
| Record clips from a laptop | `ffmpeg`, `deno` (for yt-dlp), and `public-labeling/.env` |
| Record clips on EC2 | An EC2 instance, an S3 bucket, an IAM instance role, YouTube `cookies.txt` |
| Train | An Apple Silicon Mac (`train-mac.py` uses `mps`) or a CUDA GPU |
| Anything human-facing | Both Supabase projects + their `.env` files |

## Dataset

The seed training set is on Roboflow Universe:
[sea-otters-dslyz-kperf](https://universe.roboflow.com/desiree-torres/sea-otters-dslyz-kperf)
— 347 annotated images, one class (`Southern Sea Otter`), YOLOv8 format,
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Everything since has
come from the recorder → volunteer labeling loop.

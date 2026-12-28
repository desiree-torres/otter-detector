# Plan: water-visibility tagging page + per-group otter detectors

Implementation plan for an AI coding agent. Read `docs/PIPELINE.md` and
`public-labeling/README.md` first; this plan assumes their vocabulary.

## Goal

Volunteers sort existing frames into three pools by **how much water is
visible**: `visible`, `partial`, `none`. Then we train one YOLO otter detector
per pool, plus a baseline trained on all of them, and score every model on every
pool's validation set. The point is to see whether water-visible and
no-water scenes behave differently enough to be worth handling separately.

## Decisions already made (do not re-open)

| Topic | Decision |
|---|---|
| What gets trained | The existing **otter detector** (YOLO detect), once per pool. Not a scene classifier. |
| Which frames | The existing `images` table (frames cut by `clips_to_frames.py`). No new upload step. |
| Who tags | Signed-in volunteers on the existing site, at a new route `/water`, credited to their account. |
| Options | Three: **Water visible**, **Partly visible**, **No water**. "Partly" is its own pool and its own dataset, not merged into either of the others. |
| Input | Each option is a clickable button **and** a key. |
| Spacing | Volunteers are only shown frames that are **at least 10 minutes apart** in recording time, so they don't tag near-identical photos over and over. |
| Hours | **700 water tags = 1 volunteer hour** (box labels stay at 350 per hour). |
| Separation | Water tags live in their **own table**. Tagging must not change `images.is_labeled`, the `labels` table, or the otter-labeling queue. |

## Hard rules

- Do not modify `val_blocks.txt` or `VAL_SALT` in `export_dataset.py`.
- Do not change the default behavior or output of `export_dataset.py` (with no new flags it must produce exactly what it does today).
- Do not run SQL against the Supabase project yourself. Write the migration file and tell the user to run it in the SQL Editor.
- Do not deploy, push or commit unless the user asks. Never commit `.env` files.
- Keep the backend-only data access model: the browser talks to FastAPI with its access token, and FastAPI uses the service key. No new RLS policies, no direct table access from the browser.

---

## Step 1: Database (`public-labeling/db/water_schema.sql`, new)

Idempotent (`IF NOT EXISTS` / `CREATE OR REPLACE` everywhere), so it can be re-run.

```sql
CREATE TABLE IF NOT EXISTS water_tags (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  image_id    UUID NOT NULL UNIQUE REFERENCES images(id) ON DELETE CASCADE,
  user_id     UUID REFERENCES profiles(id) ON DELETE SET NULL,
  tagged_by   TEXT NOT NULL,               -- email, or 'admin'
  visibility  TEXT NOT NULL CHECK (visibility IN ('visible', 'partial', 'none')),
  duration_ms INTEGER,                     -- time on screen before the tag, client-reported
  created_at  TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS water_tags_user_idx ON water_tags (user_id, created_at);
ALTER TABLE water_tags ENABLE ROW LEVEL SECURITY;
GRANT ALL ON water_tags TO service_role;
```

`UNIQUE (image_id)` means one tag per frame, and it makes the claim atomic: a
second insert for the same frame fails, the same guarantee
`/api/submit-label` gets from its `is_labeled` flip.

The set of frames eligible for tagging (the 10-minute-spaced sample, see Step 1b)
lives in its own table, so the `images` table isn't altered:

```sql
CREATE TABLE IF NOT EXISTS water_sample (
  image_id   UUID PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
  frame_time TIMESTAMP NOT NULL,            -- recording time of the frame, Pacific, from the filename
  created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE water_sample ENABLE ROW LEVEL SECURITY;
GRANT ALL ON water_sample TO service_role;
```

PostgREST can't do the "sampled frames with no tag" anti-join cleanly, so add an RPC:

```sql
CREATE OR REPLACE FUNCTION next_untagged_water_images(n INT DEFAULT 50)
RETURNS SETOF images LANGUAGE sql STABLE AS $$
  SELECT i.* FROM water_sample s
  JOIN images i ON i.id = s.image_id
  LEFT JOIN water_tags w ON w.image_id = i.id
  WHERE w.id IS NULL
  ORDER BY i.is_labeled DESC, i.priority DESC NULLS LAST, s.frame_time
  LIMIT n;
$$;
GRANT EXECUTE ON FUNCTION next_untagged_water_images(INT) TO service_role;
```

**Frames that already have otter labels come first** (`is_labeled DESC`). A
frame only counts toward a detector dataset if it has both a water tag and otter
boxes, so tagging the labeled ones first makes the datasets usable soonest.

If `images.priority` doesn't exist (`db/add_priority.sql` not run), the function
fails to create. Note that in the file's header comment rather than working around it.

## Step 1b: Pick the 10-minute-spaced sample (`public-labeling/select_water_sample.py`, new)

A script, not SQL, so the selection rule is easy to read and test. It reads the
labeling project's credentials the same way `clips_to_frames.py` does
(`labeling-ui/.env`, service key).

1. **Frame time.** Parse each `images.filename`, e.g.
   `otters-2026-11-11-1547-2_00012.jpg`, as clip start `2026-11-11 15:47`
   + `(frame_number - 1) / fps` seconds. `fps` comes from `--fps`, default 1,
   matching `clips_to_frames.py`'s default. Skip any filename that doesn't match
   (older `frame_00001.jpg` names), and print how many were skipped.
2. **Already-selected frames count.** Load the current `water_sample` rows first.
   New picks must be at least `--gap-minutes` (default **10**) from every existing
   pick, so re-running as new clips arrive only adds frames and never moves one.
3. **Pass 1, labeled frames:** walk the frames that have otter labels
   (`is_labeled = true`) in time order, and greedily keep each one that is at least
   10 minutes from every kept frame.
4. **Pass 2, fill the gaps:** do the same over unlabeled frames, still at least
   10 minutes from everything kept in both passes. Labeled frames win their
   windows because they can go straight into a dataset.
5. Insert the new picks into `water_sample` in batches. `--dry-run` prints the
   counts (total, labeled, unlabeled, per day) and writes nothing.
6. Make the time comparison a pure function with a small unit test (frames at
   15:47:00, 15:52:00 and 15:57:30 → keep the first and third).

Add it to `clips_to_frames.py --watch`'s docs as the step to re-run after new
clips are cut. Don't wire it in automatically.

## Step 2: Backend routes (`public-labeling/main.py`)

Add these to the existing `router` (prefix `/api`), following the style of
`/next-image` and `/submit-label`. All use `Depends(require_user)` unless noted.

| Route | Behavior |
|---|---|
| `GET /api/water/next` | `supabase.rpc("next_untagged_water_images", {"n": 50})`, return `random.choice` of the result (same anti-collision trick as `/next-image`). Return `{"message": "All frames tagged!"}` when empty. Accept an optional `exclude` query param (comma-separated image ids) so the client can prefetch without being handed the frame it is already showing. |
| `POST /api/water/tag` | Body `{image_id, visibility, duration_ms}`. Validate `visibility` against the three values (400 otherwise). Insert into `water_tags` with `user_id`, `tagged_by=user.email`. On a unique-violation error return **409** "Someone already tagged this frame". The client then just moves on. |
| `DELETE /api/water/tag/{image_id}` | Undo. Deletes the row only if `user_id == user.id` **and** it was created in the last 10 minutes. Otherwise 403/404. Used by the undo key. |
| `GET /api/water/stats` | Counts per visibility, total tagged, total untagged, and per pool how many of the frames also have otter labels (`images.is_labeled`). Shown on the page so volunteers see progress. |
| `GET /api/admin/water/stats` | `require_admin`. Same as above plus per-volunteer counts. |
| `PUT /api/admin/water/{image_id}` | `require_admin`. Upsert a corrected visibility with `tagged_by='admin'`, keeping the original `user_id` (mirrors how admin label corrections keep credit). |

### Hours

Hours come from `_hours()` (`PICTURES_PER_HOUR = 350`, `main.py` ~line 56). A
water tag takes about a second, far faster than drawing boxes, so it **must not**
count one-for-one with a box label. Add:

```python
WATER_TAGS_PER_HOUR = 700    # decided by the project owner
```

In `/api/me`, also count the user's `water_tags` rows and return
`water_tags`, `water_tags_today`, and
`hours = round(labels/PICTURES_PER_HOUR + water_tags/WATER_TAGS_PER_HOUR, 2)`.
Apply the same formula in `/api/admin/volunteers` and its CSV export
(`Admin.jsx`), with a separate "water tags" column. Leave the leaderboard ranked by
`labels` as it is. Don't touch the `volunteer_totals` view. Count tags with a
separate query, so the view and `export_dataset.py` stay untouched.

## Step 3: Frontend page (`public-labeling/labeling-ui/src/Water.jsx` + `Water.css`, new)

### Routing

`src/main.jsx` currently picks `Admin` vs `App` from `window.location.pathname`.
Extend it: `/water` renders `<Water />` behind the same session gate `App.jsx`
uses (signed out shows `Auth`). Pull the gate out of `App.jsx` into a small shared
component, or export it, rather than duplicating the auth logic.
`vercel.json`'s catch-all rewrite already serves `index.html` for `/water`, so
it needs no change. Add a link to `/water` in the labeler's header, and a link
back from the water page.

### Layout

- The frame, fitted to the viewport. Reuse the fit logic from `App.jsx` (`scale` /
  `RESERVED_H`). A plain `<img>` is enough here; Konva isn't needed since nothing is drawn.
- Three large buttons under it, in this order, each showing its key:

  | Button | Keys | Stored value |
  |---|---|---|
  | 💧 Water visible | `1` or `W` | `visible` |
  | 🌗 Partly visible | `2` or `P` | `partial` |
  | 🪨 No water | `3` or `N` | `none` |

- A small **Undo** button (`Z` or `Backspace`): restores the previous frame and calls the DELETE route.
- A one-line help text listing the keys, and the per-pool counts from `/api/water/stats`.
- Must work on a phone: buttons at least 48px tall, full width on narrow screens, no hover-only affordances.

### Behavior

- **Clicking a button and pressing its key run the same handler.**
- Keyboard handler on `window` (like the Delete-box handler in `App.jsx` ~line 102).
  Ignore `e.repeat` (holding a key must not tag a run of frames), ignore keys
  with Ctrl/Meta/Alt held, and ignore keys while focus is in an input.
- While a tag request is in flight, ignore further input for that frame, so a
  double click can't post twice. Briefly highlight the chosen button (about 150 ms) as feedback.
- **Prefetch**: keep the next frame loaded (`new Image()` with `src` set) while the current
  one is shown, so tagging at keyboard speed doesn't wait on the network. Pass the
  current id in `exclude`.
- Track `duration_ms` from when the image finished loading, as `App.jsx` does with `shownAt`.
- On 409, silently advance. On other errors, show the error message the labeler uses and don't advance.
- Undo keeps a stack of at most 1 (the last tagged frame). Undo after 10 minutes shows "too late to undo".

## Step 4: Export per-pool datasets

Refactor `public-labeling/export_dataset.py` minimally so its body is a
function that takes an optional set of allowed image ids. Then add a new script
`public-labeling/export_water_datasets.py` that:

1. Fetches `water_tags` joined to labeled images (`images.is_labeled = true`).
   Only frames with **both** a water tag and otter labels are eligible.
   **Spreading a tag to nearby frames:** with one tagged frame per 10 minutes, the
   pools would be tiny (on the frames we could check, spacing kept about 1 in 6). So
   `--spread-minutes M` (default **5**) lets each tag also apply to the other
   **labeled frames from the same clip** within ±M minutes of the tagged frame. Water
   visibility rarely changes within a few minutes of one clip. A frame inside two
   tags' windows takes the nearer tag; if the two tags disagree, drop the frame.
   `--spread-minutes 0` exports only the frames people actually tagged. Record
   tagged and spread counts separately in `summary.json`.
   Frames keep their own time block for the train/valid split, so spreading can't move a frame across the split.
2. Calls the refactored exporter once per pool and once for everything:
   ```
   dataset_water/
   ├── visible/   train/ valid/ data.yaml split.csv
   ├── partial/   …
   ├── none/      …
   ├── all/       …            # baseline: union of the three pools, same frames
   └── summary.json            # per pool: train/valid frame counts, frames with otters, boxes
   ```
3. Uses the **same time-block split** (`block_of`, `split_of`, `val_blocks.txt`)
   for every pool, so a block is on the same side in every dataset. That's what
   keeps the cross-pool comparison leak-free.
4. `--equalize` flag (default **on**): randomly subsample each pool's **train**
   set, with a fixed seed, down to the size of the smallest pool's train set.
   Otherwise "the visible model is better" may just mean "it had 5× more data". Never
   subsample **valid**. Record both the raw and equalized counts in `summary.json`.
5. `--min-frames N` (default 100): skip a pool whose train set is smaller than
   this and print a warning, rather than training a meaningless model.
   `partial` will likely be the small one.
6. Prints the training commands to run (Step 5) with the paths filled in.

The existing `dataset_v*/` gitignore pattern does **not** match `dataset_water/`,
so add `dataset_water/` to `public-labeling/.gitignore`.

## Step 5: Training

`preliminary-model/train-mac.py` hardcodes `DATA = .../dataset_v4/data.yaml`.
Add a `--data` argument, defaulting to the current path so existing usage is
unchanged. Also set `seed=0` and `deterministic=True` in `model.train(...)` when a
new `--seed` flag is given.

All four runs must use **identical settings and the same starting weights**,
otherwise the comparison measures the settings:

```bash
for p in visible partial none all; do
  python preliminary-model/train-mac.py --data public-labeling/dataset_water/$p/data.yaml \
      --model "$START" --name water-$p --seed 0
done
```

`$START` is the starting weights. Run these rounds, **in this order**:

| Round | `$START` | Run names | What it answers |
|---|---|---|---|
| 0: no training | — (score `models/otter_v4n.pt` and `models/otter_v4.pt` as they are) | — | Where do today's best models fail? Free, and the most important result. If v4n does far worse on one pool, that's the finding. |
| A: fresh nano | `yolo26n.pt` (COCO-pretrained, has never seen an otter) | `water-<pool>` | Do the scenes really differ? Any gap between the four models comes from the pool data alone. |
| B: fine-tune v4n | `models/otter_v4n.pt` | `water-v4n-<pool>` | Is specializing our best model worth it? Compare each `water-v4n-<pool>` to plain v4n on its own pool. |

Why v4n rather than v4 for round B: they score about the same (val mAP50 0.462
vs 0.455), but v4n is nano, about 4× smaller, and trains much faster. Round B is
four runs, so that adds up. Don't fine-tune v4 unless the user asks.

Both v4 and v4n were trained on `dataset_v4`, which uses the same pinned time-block
split, so no water-pool validation frame was in their training set. Check this
before trusting round 0 or round B: confirm every validation block in
`dataset_water` is also a validation block in `dataset_v4`'s split (rebuild its
`split.csv` with `export_dataset.py --out dataset_v4` if it isn't on disk), and say
so in the report. If any water-pool validation block was training data for v4,
stop and tell the user. Don't work around it.

`train-mac.py` imports `albumentations`, which isn't installed in `.venv`. Run
`.venv/bin/pip install albumentations` first, and add it to the root `requirements.txt`.

## Step 6: Compare results (`preliminary-model/compare_water.py`, new)

For every trained model × every pool's validation set, run
`YOLO(weights).val(data=<pool>/data.yaml, split="val", imgsz=864, conf=0.25, device="mps")`
and collect precision, recall, mAP50 and mAP50-95. Use the same `conf`/`imgsz` for every cell.

Take model paths as arguments, so the same script scores every round. Output one
table per round, printed and written to `runs/water_compare.csv` with a `round`
column. Rows are models and columns are the validation sets:

| model ↓ / scored on → | visible | partial | none | all |
|---|---|---|---|---|
| round 0: otter_v4n, otter_v4 | | | | |
| round A: water-visible / -partial / -none / -all | | | | |
| round B: water-v4n-visible / … / -all | | | | |

Next to each cell, print the number of validation frames and boxes behind it; a
pool with ~20 validation frames gives noisy numbers, and the reader must be able to see that.
How to read it:
- **Round 0:** compare each model's score across columns. A pool where v4n scores
  much lower is where the current detector struggles.
- **Rounds A and B:** does a pool-specific model (`water-visible` on the `visible`
  column, and so on) beat the same round's `-all` model on that pool? Round B also
  compares against plain v4n from round 0.

`imgsz=864` matches how v4 and v4n were trained (v1 to v3 used 640). Keep it the same for every round.

## Step 7: Docs

- `public-labeling/README.md`: a short "Water-visibility tagging" section with the
  route, keys, new API routes, `db/water_schema.sql`, and the export command.
- `docs/PIPELINE.md`: add `water_tags` to the Supabase data model and one row
  for each new script in the feature reference.

---

## Verification (do all of these before saying done)

1. The user has run `db/water_schema.sql` (ask them to; give them the file path).
2. `select_water_sample.py --dry-run`, then a real run. Its unit test passes, no two
   `water_sample` frames are under 10 minutes apart, and a second run adds nothing.
   Tell the user the sample size (labeled frames vs. total).
3. `uvicorn main:app --reload` + `npm run dev`. Sign in, open `/water`. It only serves sampled frames.
4. Tag ~10 frames using **each** key and **each** button. Holding a key down tags
   only one frame. Undo restores the previous frame and removes its row.
5. Confirm `images.is_labeled` and `labels` are unchanged by tagging, and the
   normal labeler at `/` still serves the same queue.
6. `/api/me` returns `water_tags` and the new `hours`.
7. `npm run build` and `npm run lint` pass.
8. `python export_dataset.py --out dataset_check` produces the same counts as before the refactor.
9. `export_water_datasets.py` runs (it may skip pools under `--min-frames`;
   test with `--min-frames 1`), and the same block never appears in train in one pool and valid in another.
10. Smoke-test training with `--epochs 1` on one pool, and run `compare_water.py` on it.

Report anything you couldn't verify, with the reason.


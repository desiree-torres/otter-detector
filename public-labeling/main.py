from fastapi import FastAPI, APIRouter, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from supabase import create_client
from dotenv import load_dotenv
import os
import random
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# Load the .env file so we can use SUPABASE_URL and SUPABASE_KEY
load_dotenv()

# Create the app — this is the thing that listens for requests from the frontend
app = FastAPI()

# This allows the frontend (running on a different port) to talk to the backend
# Without this the browser would block the requests for security reasons
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allow requests from anywhere (fine for development)
    allow_methods=["*"],  # Allow GET, POST, etc.
    allow_headers=["*"],  # Allow any headers
)

# Connect to Supabase. The backend is the only thing that touches the tables
# (RLS is on with no policies), so it uses the service-role key. Never ship that
# key to the browser — the frontend only gets the publishable key, for Auth.
supabase = create_client(
    os.getenv("SUPABASE_URL"),
    os.getenv("SUPABASE_SERVICE_KEY") or os.getenv("SUPABASE_KEY"),
)

_bearer = HTTPBearer()
PACIFIC = ZoneInfo("America/Los_Angeles")

def require_admin(credentials: HTTPAuthorizationCredentials = Depends(_bearer)):
    password = os.getenv("ADMIN_PASSWORD", "")
    if not password or not secrets.compare_digest(credentials.credentials, password):
        raise HTTPException(status_code=401, detail="Unauthorized")


def require_user(credentials: HTTPAuthorizationCredentials = Depends(_bearer)):
    """Verify a Supabase Auth access token (sent by the frontend) and return the user."""
    try:
        res = supabase.auth.get_user(credentials.credentials)
    except Exception:
        raise HTTPException(status_code=401, detail="Please sign in again")
    if not res or not res.user:
        raise HTTPException(status_code=401, detail="Please sign in again")
    return res.user


# Service hours are earned by pictures labeled, not time on the site:
# every 350 pictures counts as 1 hour (partial hours count, e.g. 175 = 0.5).
PICTURES_PER_HOUR = 350
# A water tag takes about a second, so it earns hours at its own rate.
WATER_TAGS_PER_HOUR = 700    # decided by the project owner


def _hours(labels, water_tags=0) -> float:
    return round((labels or 0) / PICTURES_PER_HOUR + (water_tags or 0) / WATER_TAGS_PER_HOUR, 2)


def _public_name(full_name: str) -> str:
    """'Jane Q. Doe' -> 'Jane D.' so the public leaderboard doesn't show full names."""
    parts = (full_name or "").split()
    if not parts:
        return "Volunteer"
    return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0]}."

# All routes live under /api so they don't conflict with the frontend on Vercel
router = APIRouter(prefix="/api")

# A random pick from the 50 highest-priority unlabeled images. Priority comes
# from rank_unlabeled.py (frames the model is unsure about come first); frames
# with no priority yet go last. Picking randomly within the 50 means concurrent
# volunteers rarely get the same one.
@router.get("/next-image")
def get_next_image(user=Depends(require_user)):
    query = supabase.table("images").select("*").eq("is_labeled", False)
    try:
        response = query.order("priority", desc=True, nullsfirst=False).limit(50).execute()
    except Exception:  # noqa: BLE001 — priority column not added yet (db/add_priority.sql)
        response = supabase.table("images").select("*").eq("is_labeled", False).limit(50).execute()
    if not response.data:
        return {"message": "All images labeled!"}
    return random.choice(response.data)


# Save the boxes a volunteer drew and credit them for it.
@router.post("/submit-label")
def submit_label(payload: dict, user=Depends(require_user)):
    image_id = payload["image_id"]
    boxes = payload.get("boxes") or []
    duration_ms = payload.get("duration_ms")
    duration_ms = max(0, int(duration_ms)) if isinstance(duration_ms, (int, float)) else None

    # Claim the image atomically: only flips if nobody labeled it first. This is
    # what stops two volunteers (or one volunteer re-submitting) from both
    # getting credit for the same frame.
    claimed = (
        supabase.table("images").update({"is_labeled": True})
        .eq("id", image_id).eq("is_labeled", False).execute()
    )
    if not claimed.data:
        raise HTTPException(status_code=409, detail="Someone else already labeled this image")

    supabase.table("labels").insert({
        "image_id": image_id,
        "user_id": user.id,
        "labeled_by": user.email,
        "boxes": boxes,
        "has_otter": len(boxes) > 0,
        "duration_ms": duration_ms,
    }).execute()
    return {"message": "Label saved!"}


@router.get("/me")
def get_me(user=Depends(require_user)):
    """The signed-in volunteer's profile and running totals."""
    profile = supabase.table("profiles").select("*").eq("id", user.id).limit(1).execute().data
    totals = supabase.table("volunteer_totals").select("*").eq("user_id", user.id).limit(1).execute().data
    t = totals[0] if totals else {}

    start_of_day = datetime.now(PACIFIC).replace(hour=0, minute=0, second=0, microsecond=0)
    today = (
        supabase.table("labels").select("id", count="exact")
        .eq("user_id", user.id).gte("created_at", start_of_day.isoformat()).execute().count
    ) or 0

    water_tags = (
        supabase.table("water_tags").select("id", count="exact").eq("user_id", user.id).limit(1).execute().count
    ) or 0
    water_today = (
        supabase.table("water_tags").select("id", count="exact")
        .eq("user_id", user.id).gte("created_at", start_of_day.isoformat()).limit(1).execute().count
    ) or 0

    labels = t.get("labels") or 0
    rank = None
    if labels:
        ahead = (
            supabase.table("volunteer_totals").select("user_id", count="exact")
            .gt("labels", labels).execute().count
        ) or 0
        rank = ahead + 1

    p = profile[0] if profile else {}
    return {
        "full_name": p.get("full_name") or user.email,
        "email": user.email,
        "organization": p.get("organization"),
        "labels": labels,
        "labels_today": today,
        "labels_with_otters": t.get("labels_with_otters") or 0,
        "water_tags": water_tags,
        "water_tags_today": water_today,
        "hours": _hours(labels, water_tags),
        "rank": rank,
        "first_label_at": t.get("first_label_at"),
        "last_label_at": t.get("last_label_at"),
    }


@router.get("/leaderboard")
def leaderboard(user=Depends(require_user)):
    rows = (
        supabase.table("volunteer_totals").select("user_id, full_name, labels")
        .gt("labels", 0).order("labels", desc=True).limit(10).execute().data
    )
    return [
        {"rank": i + 1, "name": _public_name(r["full_name"]), "labels": r["labels"], "is_me": r["user_id"] == user.id}
        for i, r in enumerate(rows)
    ]


@router.post("/admin/login")
def admin_login(payload: dict):
    password = os.getenv("ADMIN_PASSWORD", "")
    if not password or not secrets.compare_digest(payload.get("password", ""), password):
        raise HTTPException(status_code=401, detail="Invalid password")
    return {"token": password}


@router.get("/admin/stats")
def get_stats(_=Depends(require_admin)):
    total = supabase.table("images").select("id", count="exact").execute().count
    labeled = supabase.table("images").select("id", count="exact").eq("is_labeled", True).execute().count
    return {
        "total": total,
        "labeled": labeled,
        "unlabeled": total - labeled,
        "percent_complete": round((labeled / total) * 100, 1) if total else 0,
    }


@router.put("/admin/images/{image_id}")
def update_label(image_id: str, payload: dict, _=Depends(require_admin)):
    boxes = payload["boxes"]
    # Correct the boxes in place so the volunteer who labeled it keeps the credit.
    updated = (
        supabase.table("labels").update({"boxes": boxes, "has_otter": len(boxes) > 0})
        .eq("image_id", image_id).execute()
    )
    if not updated.data:
        supabase.table("labels").insert({
            "image_id": image_id,
            "boxes": boxes,
            "labeled_by": "admin",
            "has_otter": len(boxes) > 0,
        }).execute()
    supabase.table("images").update({"is_labeled": True}).eq("id", image_id).execute()
    return {"message": "Label updated!"}


LABEL_FIELDS = "boxes, has_otter, duration_ms, created_at, labeled_by, user_id, profiles(full_name, email)"


def _label_out(label: dict | None) -> dict | None:
    if not label:
        return None
    prof = label.pop("profiles", None) or {}
    label["labeler"] = prof.get("full_name") or ("Admin" if label.get("labeled_by") == "admin" else label.get("labeled_by"))
    label["labeler_email"] = prof.get("email")
    return label


@router.get("/admin/images")
def get_images(
    filter: str = "labeled",  # labeled | otters | empty | unlabeled | all
    user_id: str | None = None,
    page: int = 0,
    page_size: int = 48,
    _=Depends(require_admin),
):
    """One page of images, newest activity first. Labeled views come from the
    labels table (so they sort by when they were labeled and know who did it)."""
    page_size = max(1, min(page_size, 120))
    lo, hi = page * page_size, page * page_size + page_size - 1

    if filter in ("labeled", "otters", "empty") or user_id:
        q = supabase.table("labels").select(
            f"{LABEL_FIELDS}, images!inner(id, filename, storage_path, is_labeled, created_at)", count="exact"
        )
        if filter == "otters":
            q = q.eq("has_otter", True)
        elif filter == "empty":
            q = q.eq("has_otter", False)
        if user_id:
            q = q.eq("user_id", user_id)
        res = q.order("created_at", desc=True).range(lo, hi).execute()
        items = []
        for row in res.data:
            img = row.pop("images")
            img["label"] = _label_out(row)
            items.append(img)
        return {"items": items, "total": res.count or 0}

    q = supabase.table("images").select(
        f"id, filename, storage_path, is_labeled, created_at, labels({LABEL_FIELDS})", count="exact"
    )
    if filter == "unlabeled":
        q = q.eq("is_labeled", False)
    res = q.order("created_at", desc=True).order("filename").range(lo, hi).execute()
    for img in res.data:
        labels = img.pop("labels", None) or []
        img["label"] = _label_out(labels[0]) if labels else None
    return {"items": res.data, "total": res.count or 0}


@router.get("/admin/overview")
def get_overview(days: int = 14, _=Depends(require_admin)):
    """Headline numbers plus labels-per-day (Pacific) for the activity chart."""
    days = max(1, min(days, 90))
    total = supabase.table("images").select("id", count="exact").limit(1).execute().count or 0
    labeled = supabase.table("images").select("id", count="exact").eq("is_labeled", True).limit(1).execute().count or 0
    with_otters = supabase.table("labels").select("id", count="exact").eq("has_otter", True).limit(1).execute().count or 0
    vols = supabase.table("volunteer_totals").select("labels, last_label_at").execute().data

    today = datetime.now(PACIFIC).date()
    start = today - timedelta(days=days - 1)
    since = datetime.combine(start, datetime.min.time(), PACIFIC).isoformat()
    per_day = {start + timedelta(days=i): 0 for i in range(days)}
    rows, offset = [], 0
    while True:  # page past PostgREST's 1000-row cap
        chunk = (supabase.table("labels").select("created_at").gte("created_at", since)
                 .range(offset, offset + 999).execute().data)
        rows += chunk
        if len(chunk) < 1000:
            break
        offset += 1000
    for r in rows:
        d = datetime.fromisoformat(r["created_at"]).astimezone(PACIFIC).date()
        if d in per_day:
            per_day[d] += 1

    week_ago = datetime.now(PACIFIC) - timedelta(days=7)
    return {
        "total": total,
        "labeled": labeled,
        "unlabeled": total - labeled,
        "with_otters": with_otters,
        "percent_complete": round(labeled / total * 100, 1) if total else 0,
        "volunteers": len(vols),
        "active_7d": sum(1 for v in vols if v["last_label_at"] and datetime.fromisoformat(v["last_label_at"]) >= week_ago),
        "hours": round(sum(_hours(v["labels"]) for v in vols)
                       + sum(_water_counts_by_user().values()) / WATER_TAGS_PER_HOUR, 2),
        "per_day": [{"date": d.isoformat(), "labels": n} for d, n in per_day.items()],
    }


@router.get("/admin/volunteers")
def get_volunteers(_=Depends(require_admin)):
    """Every volunteer with their totals — the source for community-service sign-off."""
    rows = supabase.table("volunteer_totals").select("*").order("labels", desc=True).execute().data
    water = _water_counts_by_user()
    for r in rows:
        r.pop("active_ms", None)
        r["water_tags"] = water.get(r["user_id"], 0)
        r["hours"] = _hours(r.get("labels"), r["water_tags"])
    return rows


# ── Otter locations (admin "Locations" tab) ──────────────────────────────────────
# Each box in labels.boxes can carry "locations": any of water / land / underwater.
# The tags live on the box itself, so they stay with it when other boxes change.

LOCATIONS = ("water", "land", "underwater")
BOX_COORDS = ("x", "y", "width", "height")
NIGHT_FRAMES_FILE = Path(__file__).resolve().parent / "excluded_frames.txt"


def _night_frames() -> set[str]:
    if not NIGHT_FRAMES_FILE.exists():
        return set()
    return {ln.strip() for ln in NIGHT_FRAMES_FILE.read_text().splitlines() if ln.strip() and not ln.startswith("#")}


@router.get("/admin/locations")
def get_locations(_=Depends(require_admin)):
    """Every daylight frame with otter boxes, in filming order."""
    rows, offset = [], 0
    while True:  # page past PostgREST's 1000-row cap
        chunk = (supabase.table("labels").select("id, boxes, images!inner(storage_path)")
                 .eq("has_otter", True).order("id").range(offset, offset + 999).execute().data)
        rows += chunk
        if len(chunk) < 1000:
            break
        offset += 1000
    night = _night_frames()
    items = [{"label_id": r["id"], "path": r["images"]["storage_path"], "boxes": r["boxes"]}
             for r in rows if r["boxes"] and r["images"]["storage_path"] not in night]
    return sorted(items, key=lambda it: it["path"])


@router.put("/admin/locations/{label_id}")
def save_locations(label_id: str, payload: dict, _=Depends(require_admin)):
    """Save the location tags of every box on one frame. Never moves a box."""
    sent = payload.get("boxes")
    if not isinstance(sent, list) or not all(isinstance(b, dict) for b in sent):
        raise HTTPException(status_code=400, detail="boxes must be a list of boxes")
    for b in sent:
        tags = b.get("locations", [])
        if not isinstance(tags, list) or any(t not in LOCATIONS for t in tags):
            raise HTTPException(status_code=400, detail=f"locations must be from {LOCATIONS}")

    rows = supabase.table("labels").select("boxes").eq("id", label_id).limit(1).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="Label not found")
    boxes = rows[0]["boxes"] or []
    coords = lambda bs: [[b.get(k) for k in BOX_COORDS] for b in bs]  # noqa: E731
    if coords(boxes) != coords(sent):
        raise HTTPException(status_code=409, detail="The boxes on this frame changed; reload")

    for box, b in zip(boxes, sent):
        tags = [t for t in LOCATIONS if t in b.get("locations", [])]
        if tags:
            box["locations"] = tags
        else:
            box.pop("locations", None)
    supabase.table("labels").update({"boxes": boxes}).eq("id", label_id).execute()
    return {"message": "Locations saved!"}


# ── Water-visibility tagging (see db/water_schema.sql) ──────────────────────────
# Kept in its own table so tagging never touches images.is_labeled, the labels
# table, or the otter-labeling queue.

WATER_VALUES = ("visible", "partial", "none")
UNDO_WINDOW = timedelta(minutes=10)


def _fetch_all(table: str, cols: str):
    """Page past PostgREST's 1000-row cap."""
    rows, offset = [], 0
    while True:
        chunk = supabase.table(table).select(cols).order("id").range(offset, offset + 999).execute().data
        rows += chunk
        if len(chunk) < 1000:
            return rows
        offset += 1000


def _water_counts_by_user() -> dict:
    counts: dict = {}
    for r in _fetch_all("water_tags", "id, user_id"):
        if r["user_id"]:
            counts[r["user_id"]] = counts.get(r["user_id"], 0) + 1
    return counts


def _water_stats(per_volunteer: bool = False) -> dict:
    tags = _fetch_all("water_tags", "id, visibility, user_id, tagged_by, images(is_labeled)")
    sample = supabase.table("water_sample").select("image_id", count="exact").limit(1).execute().count or 0
    pools = {v: {"tagged": 0, "with_otter_labels": 0} for v in WATER_VALUES}
    by_user: dict = {}
    for t in tags:
        pool = pools[t["visibility"]]
        pool["tagged"] += 1
        if (t.get("images") or {}).get("is_labeled"):
            pool["with_otter_labels"] += 1
        by_user[t["user_id"]] = by_user.get(t["user_id"], 0) + 1
    out = {
        "sample": sample,
        "tagged": len(tags),
        "untagged": max(sample - len(tags), 0),
        "pools": pools,
    }
    if per_volunteer:
        profs = {p["id"]: p for p in supabase.table("profiles").select("id, full_name, email").execute().data}
        out["volunteers"] = sorted(
            ({"user_id": u, "name": (profs.get(u) or {}).get("full_name") or (profs.get(u) or {}).get("email") or "Admin / unknown",
              "water_tags": n} for u, n in by_user.items()),
            key=lambda v: -v["water_tags"],
        )
    return out


def _is_unique_violation(err: Exception) -> bool:
    return getattr(err, "code", None) == "23505" or "duplicate key" in str(err).lower()


@router.get("/water/next")
def water_next(exclude: str = "", user=Depends(require_user)):
    """A random pick from the next 50 untagged sampled frames (same anti-collision
    trick as /next-image). `exclude` is comma-separated ids so prefetching never
    returns the frame already on screen."""
    skip = {x for x in exclude.split(",") if x}
    rows = supabase.rpc("next_untagged_water_images", {"n": 50 + len(skip)}).execute().data or []
    rows = [r for r in rows if r["id"] not in skip][:50]
    if not rows:
        return {"message": "All frames tagged!"}
    return random.choice(rows)


@router.post("/water/tag")
def water_tag(payload: dict, user=Depends(require_user)):
    visibility = payload.get("visibility")
    if visibility not in WATER_VALUES:
        raise HTTPException(status_code=400, detail=f"visibility must be one of {', '.join(WATER_VALUES)}")
    image_id = payload.get("image_id")
    if not image_id:
        raise HTTPException(status_code=400, detail="image_id is required")
    duration_ms = payload.get("duration_ms")
    duration_ms = max(0, int(duration_ms)) if isinstance(duration_ms, (int, float)) else None
    try:
        supabase.table("water_tags").insert({
            "image_id": image_id,
            "user_id": user.id,
            "tagged_by": user.email,
            "visibility": visibility,
            "duration_ms": duration_ms,
        }).execute()
    except Exception as e:  # noqa: BLE001
        if _is_unique_violation(e):
            raise HTTPException(status_code=409, detail="Someone already tagged this frame")
        raise
    return {"message": "Tag saved!"}


@router.delete("/water/tag/{image_id}")
def water_untag(image_id: str, user=Depends(require_user)):
    """Undo: only your own tag, only within 10 minutes."""
    rows = supabase.table("water_tags").select("id, user_id, created_at").eq("image_id", image_id).limit(1).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="No tag to undo")
    tag = rows[0]
    age = datetime.now(PACIFIC) - datetime.fromisoformat(tag["created_at"])
    if tag["user_id"] != user.id or age > UNDO_WINDOW:
        raise HTTPException(status_code=403, detail="Too late to undo")
    supabase.table("water_tags").delete().eq("id", tag["id"]).execute()
    return {"message": "Tag removed"}


@router.get("/water/stats")
def water_stats(user=Depends(require_user)):
    return _water_stats()


@router.get("/admin/water/stats")
def admin_water_stats(_=Depends(require_admin)):
    return _water_stats(per_volunteer=True)


@router.put("/admin/water/{image_id}")
def admin_water_set(image_id: str, payload: dict, _=Depends(require_admin)):
    """Correct a tag. Keeps the original volunteer's credit (user_id), like label corrections."""
    visibility = payload.get("visibility")
    if visibility not in WATER_VALUES:
        raise HTTPException(status_code=400, detail=f"visibility must be one of {', '.join(WATER_VALUES)}")
    updated = (
        supabase.table("water_tags").update({"visibility": visibility, "tagged_by": "admin"})
        .eq("image_id", image_id).execute()
    )
    if not updated.data:
        supabase.table("water_tags").insert({
            "image_id": image_id, "tagged_by": "admin", "visibility": visibility,
        }).execute()
    return {"message": "Tag updated!"}


# ── Model evaluation (see db/eval_schema.sql + review.html) ──────────────────────
# These power the standalone review page where a human scores otter_v2's
# predictions. Kept separate from the labeling routes above so evaluation never
# touches the crowd training labels.

VALID_VERDICTS = {"correct", "missed", "false_alarm", "box_off", "correctly_empty"}


def _public_url(storage_path: str) -> str:
    """storage_path is 'frames/eval/<name>' -> public URL to the image."""
    return f"{os.getenv('SUPABASE_URL')}/storage/v1/object/public/{storage_path}"


@router.get("/eval/next")
def eval_next():
    """Return the next prediction that has no feedback row yet (i.e. unreviewed)."""
    reviewed = supabase.table("eval_feedback").select("prediction_id").execute()
    reviewed_ids = {r["prediction_id"] for r in reviewed.data}

    # Pull a batch ordered oldest-first and return the first unreviewed one.
    preds = supabase.table("eval_predictions").select("*").order("created_at").limit(500).execute()
    for p in preds.data:
        if p["id"] not in reviewed_ids:
            p["image_url"] = _public_url(p["storage_path"])
            return p
    return {"message": "All predictions reviewed!"}


def _derive_verdict(n_boxes: int, n_correct: int, n_false: int, n_missed: int) -> str:
    """Collapse the per-frame counts into one readable label ('mixed' when a
    frame has more than one kind of outcome)."""
    if n_boxes == 0 and n_missed == 0:
        return "correctly_empty"
    if n_correct > 0 and n_false == 0 and n_missed == 0:
        return "correct"
    if n_correct == 0 and n_false > 0 and n_missed == 0:
        return "false_alarm"
    if n_correct == 0 and n_false == 0 and n_missed > 0:
        return "missed"
    return "mixed"


@router.post("/eval/feedback")
def eval_feedback(payload: dict):
    """Record one human verdict on a prediction, as per-frame detection counts.

    The client sends how many of the model's boxes were correct plus the boxes
    the human drew for missed otters; everything else is derived here so the math
    stays in one place.
    """
    corrected = payload.get("corrected_boxes") or []
    n_boxes = int(payload.get("n_boxes", 0))
    n_correct = max(0, min(int(payload.get("n_correct", 0)), n_boxes))
    n_false = n_boxes - n_correct
    n_missed = len(corrected)
    box_off = bool(payload.get("box_off", False))
    verdict = _derive_verdict(n_boxes, n_correct, n_false, n_missed)

    supabase.table("eval_feedback").insert({
        "prediction_id": payload["prediction_id"],
        "verdict": verdict,
        "reviewed_by": payload.get("reviewed_by") or "anon",
        "notes": payload.get("notes") or None,
        "corrected_boxes": corrected,   # boxes the human drew, original px coords
        "n_boxes": n_boxes,
        "n_correct": n_correct,
        "n_false": n_false,
        "n_missed": n_missed,
        "box_off": box_off,
    }).execute()
    return {"message": "Verdict saved!", "verdict": verdict}


@router.get("/eval/stats")
def eval_stats():
    """Live scoreboard: verdict counts + precision/recall for the write-up.

    Frame-level definitions:
      correct/box_off  -> otter present AND detected  (True Positive)
      missed           -> otter present, not detected (False Negative)
      false_alarm      -> detected but no otter       (False Positive)
      correctly_empty  -> no otter, nothing detected  (True Negative)
    """
    total_preds = supabase.table("eval_predictions").select("id", count="exact").execute().count or 0
    fb = supabase.table("eval_feedback").select("verdict, n_correct, n_false, n_missed, box_off").execute().data

    # Box-level totals -> exact precision/recall, even on multi-otter frames.
    tp = sum(r.get("n_correct") or 0 for r in fb)   # boxes correctly on an otter
    fp = sum(r.get("n_false") or 0 for r in fb)     # boxes on a non-otter
    fn = sum(r.get("n_missed") or 0 for r in fb)    # otters with no box
    box_off_frames = sum(1 for r in fb if r.get("box_off"))

    precision = tp / (tp + fp) if (tp + fp) else None
    recall = tp / (tp + fn) if (tp + fn) else None

    # Frame-level verdict tally (readable breakdown for the writeup).
    verdicts = {}
    for r in fb:
        verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1

    reviewed = len(fb)
    return {
        "model_reviewed": reviewed,
        "predictions_total": total_preds,
        "remaining": max(total_preds - reviewed, 0),
        "boxes": {"tp": tp, "fp": fp, "fn": fn},
        "verdicts": verdicts,
        "box_off_frames": box_off_frames,
        "precision": round(precision, 3) if precision is not None else None,
        "recall": round(recall, 3) if recall is not None else None,
    }


app.include_router(router)

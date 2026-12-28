-- Water-visibility tagging (see docs/WATER_VISIBILITY_PLAN.md).
-- Run in the Supabase SQL Editor of the LABELING project. Safe to re-run.
--
-- Requires db/add_priority.sql to have been run first: next_untagged_water_images()
-- orders by images.priority.
--
-- Tags live in their own table; tagging never touches images.is_labeled,
-- the labels table, or the otter-labeling queue.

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

-- Frames eligible for tagging: the 10-minute-spaced sample (select_water_sample.py)
CREATE TABLE IF NOT EXISTS water_sample (
  image_id   UUID PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
  frame_time TIMESTAMP NOT NULL,            -- recording time, Pacific, from the filename
  created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE water_sample ENABLE ROW LEVEL SECURITY;
GRANT ALL ON water_sample TO service_role;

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

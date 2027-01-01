-- When a film was watched, as far as the member remembers. Until now the only
-- date was created_at (when it was logged), so catching up on old films made
-- them all look watched today.
--
-- Apply manually via the Supabase SQL editor — this repo has no migration
-- tooling, schema lives in hosted Supabase. Apply BEFORE deploying: until it
-- is applied everything else keeps working, but a watch date can't be saved.
--
-- Nothing is backfilled. A film with no watch date counts from the day it was
-- logged, exactly as before.

ALTER TABLE reviews
    ADD COLUMN IF NOT EXISTS watched_on date,
    ADD COLUMN IF NOT EXISTS watched_precision text
        CHECK (watched_precision IN ('day', 'week', 'month', 'year', 'unknown')),
    ADD COLUMN IF NOT EXISTS wrapped_on date;

COMMENT ON COLUMN reviews.watched_on IS 'The day it was watched, or the best guess at one: see watched_precision. NULL when the member hasn''t said, or can''t remember.';
COMMENT ON COLUMN reviews.watched_precision IS 'How exact watched_on is. ''month'' means only the month and year are meant, ''year'' only the year, ''unknown'' that it was ages ago (watched_on is NULL). NULL when the member hasn''t said.';
COMMENT ON COLUMN reviews.wrapped_on IS 'The day this film sits on in a Wrapped: NULL for the day it was logged, 1900-01-01 for none. Set by app/services/watched.py whenever a watch date is saved and left alone once that year is over, so a finished Wrapped doesn''t change.';

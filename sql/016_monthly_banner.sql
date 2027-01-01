-- The landing page's monthly banner: one popular film's still with a two-line
-- joke as its subtitle. One row per month, written by
-- `flask --app run.py monthly-banner` (app/services/monthly_banner.py) and read
-- by every visitor.
--
-- Apply manually via the Supabase SQL editor. Safe before or after deploying:
-- without the table the site shows the banner that's built into it.

CREATE TABLE IF NOT EXISTS monthly_banners (
    month         date PRIMARY KEY CHECK (extract(day FROM month) = 1),
    movie_id      integer NOT NULL,
    title         text NOT NULL,
    backdrop_path text NOT NULL,
    line_one      text NOT NULL,
    line_two      text NOT NULL,
    -- The jokes it was chosen from, so another can be swapped in without
    -- paying for new ones: [{"first": ..., "second": ...}]
    candidates    jsonb NOT NULL DEFAULT '[]',
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- Only the backend (service role) touches this table.
ALTER TABLE monthly_banners ENABLE ROW LEVEL SECURITY;

-- The first one, chosen by hand.
INSERT INTO monthly_banners (month, movie_id, title, backdrop_path, line_one, line_two)
VALUES ('2027-01-01', 1170608, 'Dune: Part Three', '/i5E9H7Ik0u61ylDDTbmUpTL3Yw.jpg',
        'You stayed for the credits.', 'I always stay for the credits.')
ON CONFLICT (month) DO NOTHING;

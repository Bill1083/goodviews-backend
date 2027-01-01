-- Gives every new account its profile, and the accounts that missed out theirs.
--
-- Logins live in auth.users; everything in the app hangs off public.profiles.
-- A trigger made the profile at sign-up until May 2026, then went missing (it
-- was never in this repo, and a copy of the public schema leaves it behind).
-- Accounts made since could log in but not save a rating or a watchlist film.
--
-- Apply manually via the Supabase SQL editor. Needs no deploy. Safe to re-run.

BEGIN;

CREATE OR REPLACE FUNCTION public.handle_new_user()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    wanted text := left(coalesce(nullif(btrim(NEW.raw_user_meta_data ->> 'username'), ''), 'member'), 45);
    chosen text := wanted;
    n int := 1;
BEGIN
    -- Somebody has that name already: sam, sam2, sam3...
    WHILE EXISTS (SELECT 1 FROM public.profiles WHERE lower(username) = lower(chosen)) LOOP
        n := n + 1;
        chosen := wanted || n;
    END LOOP;
    INSERT INTO public.profiles (id, username) VALUES (NEW.id, chosen) ON CONFLICT (id) DO NOTHING;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS on_auth_user_created ON auth.users;
CREATE TRIGGER on_auth_user_created
    AFTER INSERT ON auth.users
    FOR EACH ROW EXECUTE FUNCTION public.handle_new_user();

-- The accounts that missed out. People who confirmed their email go first, so
-- they keep the name they asked for if two accounts wanted the same one.
DO $$
DECLARE
    account record;
    wanted text;
    chosen text;
    n int;
BEGIN
    FOR account IN
        SELECT u.id, u.raw_user_meta_data ->> 'username' AS username
        FROM auth.users u
        WHERE NOT EXISTS (SELECT 1 FROM public.profiles p WHERE p.id = u.id)
        ORDER BY u.email_confirmed_at NULLS LAST, u.created_at
    LOOP
        wanted := left(coalesce(nullif(btrim(account.username), ''), 'member'), 45);
        chosen := wanted;
        n := 1;
        WHILE EXISTS (SELECT 1 FROM public.profiles WHERE lower(username) = lower(chosen)) LOOP
            n := n + 1;
            chosen := wanted || n;
        END LOOP;
        INSERT INTO public.profiles (id, username) VALUES (account.id, chosen);
    END LOOP;
END;
$$;

COMMIT;

-- Should say 0.
SELECT count(*) AS accounts_without_a_profile
FROM auth.users u
WHERE NOT EXISTS (SELECT 1 FROM public.profiles p WHERE p.id = u.id);

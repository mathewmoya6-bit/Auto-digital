-- Applied to production as Supabase migration 20261218190359.
-- The view only returns aggregate counts, but its security-definer access to
-- auth.users should not be exposed through the public PostgREST roles.

REVOKE ALL ON TABLE public.user_stats FROM anon, authenticated;
GRANT SELECT ON TABLE public.user_stats TO service_role;

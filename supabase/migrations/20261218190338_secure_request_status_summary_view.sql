-- Applied to production as Supabase migration 20261218190338.
-- The summary contains user IDs and request totals. Respect requests-table
-- row-level security for every caller instead of running as the view owner.

CREATE OR REPLACE VIEW public.request_status_summary
WITH (security_invoker = true)
AS
SELECT
  user_id,
  status,
  count(*) AS count,
  sum(amount) AS total_amount
FROM public.requests
GROUP BY user_id, status;

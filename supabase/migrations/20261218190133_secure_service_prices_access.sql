-- Applied to production as Supabase migration 20261218190133.
-- Prevent anonymous clients from changing calculator/service pricing while
-- preserving public reads of active prices and admin-managed writes.

ALTER TABLE public.service_prices ENABLE ROW LEVEL SECURITY;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
ON TABLE public.service_prices FROM anon;

GRANT SELECT ON TABLE public.service_prices TO anon, authenticated;
GRANT INSERT, UPDATE, DELETE ON TABLE public.service_prices TO authenticated;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_policies
    WHERE schemaname='public' AND tablename='service_prices'
      AND policyname='Public can read active service prices'
  ) THEN
    CREATE POLICY "Public can read active service prices"
      ON public.service_prices
      FOR SELECT TO anon, authenticated
      USING (active IS TRUE);
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_policies
    WHERE schemaname='public' AND tablename='service_prices'
      AND policyname='Dashboard admins manage service prices'
  ) THEN
    CREATE POLICY "Dashboard admins manage service prices"
      ON public.service_prices
      FOR ALL TO authenticated
      USING (public.is_dashboard_admin())
      WITH CHECK (public.is_dashboard_admin());
  END IF;
END
$$;

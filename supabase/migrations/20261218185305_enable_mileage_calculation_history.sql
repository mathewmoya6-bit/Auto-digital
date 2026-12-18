-- Applied to production as Supabase migration 20261218185305.
-- Preserve per-user ownership of calculation history while allowing a
-- calculation to be saved when no separately administered mileage tariff exists.

ALTER TABLE public.running_cost_calculations
  ALTER COLUMN running_cost_rate_id DROP NOT NULL;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_policies
    WHERE schemaname = 'public'
      AND tablename = 'running_cost_calculations'
      AND policyname = 'Users can insert their own running cost calculations'
  ) THEN
    CREATE POLICY "Users can insert their own running cost calculations"
      ON public.running_cost_calculations
      FOR INSERT TO authenticated
      WITH CHECK (user_id = (SELECT auth.uid()));
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_policies
    WHERE schemaname = 'public'
      AND tablename = 'running_cost_calculations'
      AND policyname = 'Users can read their own running cost calculations'
  ) THEN
    CREATE POLICY "Users can read their own running cost calculations"
      ON public.running_cost_calculations
      FOR SELECT TO authenticated
      USING (user_id = (SELECT auth.uid()));
  END IF;
END
$$;

GRANT SELECT, INSERT ON public.running_cost_calculations TO authenticated;
GRANT USAGE, SELECT ON SEQUENCE public.running_cost_calculations_id_seq TO authenticated;

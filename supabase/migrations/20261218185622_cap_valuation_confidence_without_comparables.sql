-- Applied to production as Supabase migration 20261218185622.
-- Keep the instant valuation confidence score conservative until the
-- scraper pipeline supplies at least three recent same-model comparables.

DO $migration$
DECLARE
  v_definition text;
  v_old text := 'v_confidence_score := 85.00;';
  v_new text;
BEGIN
  v_definition := pg_get_functiondef(
    'public.calculate_vehicle_valuation(bigint,integer,integer,character varying,character varying,character varying,character varying,numeric)'::regprocedure
  );

  IF position(v_old IN v_definition) = 0 THEN
    RAISE EXCEPTION 'Could not locate the valuation confidence calculation; no change applied';
  END IF;

  v_new := v_old || E'

    -- Do not present a high-confidence market valuation without at least
    -- three recent, priced, same-model market comparables.
    IF (
      SELECT count(*)
      FROM public.market_listings ml
      WHERE ml.active = true
        AND ml.model_id = v_model_id
        AND ml.year BETWEEN p_manufacture_year - 1 AND p_manufacture_year + 1
        AND ml.price > 0
        AND upper(coalesce(ml.currency, ''KES'')) = ''KES''
        AND ml.last_seen >= now() - interval ''90 days''
    ) < 3 THEN
      v_confidence_score := LEAST(v_confidence_score, 55.00);
    END IF;';

  v_definition := replace(v_definition, v_old, v_new);
  EXECUTE v_definition;
END;
$migration$;

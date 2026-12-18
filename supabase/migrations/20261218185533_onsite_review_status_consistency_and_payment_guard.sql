-- Applied to production as Supabase migration 20261218185533.
-- Keep the onsite valuation status and review_status fields aligned.
-- Enforce the cash-payment gate inside the privileged review RPC as well as
-- in the browser so a direct RPC call cannot bypass the payment requirement.

CREATE OR REPLACE FUNCTION public.review_valuation(
  p_id uuid,
  p_decision text,
  p_notes text,
  p_approved_value numeric DEFAULT NULL::numeric
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'public'
AS $function$
DECLARE
  v public.onsite_valuations%rowtype;
  v_critical_count integer;
  v_amount numeric;
  v_certificate text;
  v_notes text;
BEGIN
  perform set_config('app.rpc', '1', true);

  IF NOT (public.is_signer() OR public.is_dashboard_admin()) THEN
    RAISE EXCEPTION 'You are not authorised to sign valuations';
  END IF;
  IF p_decision IS NULL OR p_decision NOT IN ('approve','correction','reject') THEN
    RAISE EXCEPTION 'Invalid review decision';
  END IF;

  v_notes := trim(coalesce(p_notes,''));
  IF length(v_notes) = 0 THEN
    RAISE EXCEPTION 'Review notes are required';
  END IF;

  SELECT * INTO v FROM public.onsite_valuations WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Valuation not found'; END IF;
  IF v.status <> 'submitted' THEN RAISE EXCEPTION 'Only submitted valuations can be reviewed'; END IF;

  IF p_decision = 'approve' THEN
    IF public._onsite_cash_unpaid(v.client_id::text, v.payment_status) THEN
      RAISE EXCEPTION 'Cash valuation must be paid before approval';
    END IF;

    v_amount := coalesce(p_approved_value, v.final_value);
    IF v.final_value IS NULL AND p_approved_value IS NOT NULL THEN
      RAISE EXCEPTION 'This valuation has no monetary recommended value';
    END IF;
    IF v.final_value IS NOT NULL AND (v_amount IS NULL OR v_amount <= 0) THEN
      RAISE EXCEPTION 'Approved value must be positive';
    END IF;

    SELECT count(*) INTO v_critical_count
    FROM jsonb_each_text(coalesce(v.answers,'{}'::jsonb)) a
    WHERE a.value = 'major'
      AND a.key IN ('struct','fire','engine','leaks','batt','hybrid',
                    'gearbox','susp','brakes','warn','airbag','elec','lights','odo_ok');
    IF v_critical_count > 0 AND length(v_notes) < 20 THEN
      RAISE EXCEPTION 'Critical defects recorded: explain their disposition in at least 20 characters';
    END IF;
    IF v_amount IS DISTINCT FROM v.final_value AND length(v_notes) < 20 THEN
      RAISE EXCEPTION 'Explain the change from the recommended value in at least 20 characters';
    END IF;

    v_certificate := 'AD-' || to_char(now() at time zone 'Africa/Nairobi','YYYY') || '-' ||
                     lpad(nextval('public.cert_seq')::text, 6, '0');
    UPDATE public.onsite_valuations
    SET status='final', review_status='approved', approved_value=v_amount,
        reviewer_id=auth.uid(), reviewed_at=now(), approved_at=now(),
        certificate_number=v_certificate, review_note=v_notes
    WHERE id = p_id;

  ELSIF p_decision = 'correction' THEN
    UPDATE public.onsite_valuations
    SET status='correction_required', review_status='correction_required',
        reviewer_id=auth.uid(), reviewed_at=now(), review_note=v_notes
    WHERE id = p_id;
  ELSE
    UPDATE public.onsite_valuations
    SET status='rejected', review_status='rejected',
        reviewer_id=auth.uid(), reviewed_at=now(), review_note=v_notes
    WHERE id = p_id;
  END IF;

  INSERT INTO public.valuation_reviews (
    valuation_id, reviewer_id, decision, notes,
    recommended_value, approved_value, created_at
  )
  VALUES (
    p_id, auth.uid(), p_decision, v_notes, v.final_value,
    CASE WHEN p_decision='approve' THEN v_amount END, now()
  );

  RETURN CASE WHEN p_decision='approve' THEN v_certificate ELSE p_decision END;
END;
$function$;

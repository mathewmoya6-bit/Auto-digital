-- Auto-D shared payment and report security hardening.
-- Browser clients may read their own saved calculator history, but only the
-- trusted backend service_role may create payments or calculator reports.

DROP POLICY IF EXISTS "Users can insert their own payments" ON public.payments;
REVOKE INSERT ON TABLE public.payments FROM PUBLIC, anon, authenticated;

DROP POLICY IF EXISTS "Users can insert own reports" ON public.reports;
DROP POLICY IF EXISTS "Users can update own reports" ON public.reports;
REVOKE INSERT, UPDATE, DELETE ON TABLE public.reports FROM PUBLIC, anon, authenticated;

DROP POLICY IF EXISTS "Users can insert their own running cost calculations" ON public.running_cost_calculations;
REVOKE INSERT ON TABLE public.running_cost_calculations FROM PUBLIC, anon, authenticated;

REVOKE ALL ON FUNCTION public.complete_paid_mileage_calculation(uuid, text, jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.complete_paid_mileage_calculation(uuid, text, jsonb)
    TO service_role;

REVOKE ALL ON FUNCTION public.save_ownership_report_and_consume_session(uuid, bigint, text, jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.save_ownership_report_and_consume_session(uuid, bigint, text, jsonb)
    TO service_role;

CREATE OR REPLACE FUNCTION public.save_ownership_report_and_consume_session(
    p_user_id uuid,
    p_service_id bigint,
    p_title text,
    p_content jsonb
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_report_id uuid;
    v_payment_id uuid;
    v_rows integer;
BEGIN
    IF p_user_id IS NULL OR p_service_id IS NULL THEN
        RAISE EXCEPTION 'User and service are required';
    END IF;
    IF p_content IS NULL OR jsonb_typeof(p_content) <> 'object' THEN
        RAISE EXCEPTION 'A complete ownership report is required';
    END IF;

    UPDATE public.user_services
       SET status = 'expired',
           expires_at = now(),
           updated_at = now()
     WHERE user_id = p_user_id
       AND service_id = p_service_id
       AND status = 'active'
       AND (expires_at IS NULL OR expires_at > now());
    GET DIAGNOSTICS v_rows = ROW_COUNT;

    IF v_rows <> 1 THEN
        RAISE EXCEPTION 'No active paid ownership session is available';
    END IF;

    SELECT p.id
      INTO v_payment_id
      FROM public.payments p
     WHERE p.user_id = p_user_id
       AND p.service_id = p_service_id
       AND p.status = 'completed'
       AND p.result_code = '0'
       AND COALESCE(NULLIF(BTRIM(p.mpesa_receipt), ''), NULLIF(BTRIM(p.mpesa_receipt_number), '')) IS NOT NULL
       AND NOT EXISTS (
           SELECT 1
             FROM public.reports r
            WHERE r.payment_id = p.id
       )
     ORDER BY p.completed_at DESC NULLS LAST, p.created_at DESC
     LIMIT 1
     FOR UPDATE OF p;

    IF v_payment_id IS NULL THEN
        RAISE EXCEPTION 'No unused confirmed Safaricom ownership payment is available';
    END IF;

    INSERT INTO public.reports (
        user_id, service_id, report_type, title, content,
        status, payment_id, created_at, updated_at
    )
    VALUES (
        p_user_id, 'ownership', 'ownership_cost', p_title, p_content,
        'completed', v_payment_id, now(), now()
    )
    RETURNING id INTO v_report_id;

    RETURN jsonb_build_object(
        'saved', true,
        'report_id', v_report_id,
        'payment_id', v_payment_id,
        'session_consumed', true
    );
END;
$$;

REVOKE ALL ON FUNCTION public.save_ownership_report_and_consume_session(uuid, bigint, text, jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.save_ownership_report_and_consume_session(uuid, bigint, text, jsonb)
    TO service_role;

NOTIFY pgrst, 'reload schema';

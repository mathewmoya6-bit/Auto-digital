-- Secure Instant Vehicle Valuation and save the paid report atomically.
-- A single database transaction verifies an unused Safaricom payment,
-- locks and consumes one active entitlement, calculates the valuation,
-- and stores a customer-owned report. Any failure rolls back all changes.

DROP FUNCTION IF EXISTS public.calculate_paid_vehicle_valuation(
    uuid, bigint, integer, integer, character varying, character varying,
    character varying, character varying, numeric, character varying,
    character varying, character varying, character varying, character varying
);

CREATE OR REPLACE FUNCTION public.calculate_paid_vehicle_valuation(
    p_user_id uuid,
    p_vehicle_crsp_id bigint,
    p_manufacture_year integer,
    p_mileage_km integer,
    p_vehicle_type character varying,
    p_condition_name character varying,
    p_accident_status character varying,
    p_location_name character varying,
    p_profit_margin_percent numeric,
    p_trim_level character varying,
    p_fuel_type character varying,
    p_transmission character varying,
    p_engine_capacity character varying,
    p_previous_owners integer,
    p_registration character varying
)
RETURNS TABLE(
    valuation_id bigint,
    vehicle_crsp_id bigint,
    make character varying,
    model character varying,
    manufacture_year integer,
    vehicle_age integer,
    vehicle_type character varying,
    crsp_value numeric,
    depreciation_rate numeric,
    depreciation_value numeric,
    value_after_depreciation numeric,
    mileage_adjustment numeric,
    condition_adjustment numeric,
    accident_adjustment numeric,
    location_adjustment numeric,
    market_adjustment numeric,
    final_market_value numeric,
    profit_margin_percent numeric,
    profit_margin_value numeric,
    recommended_selling_price numeric,
    confidence_score numeric,
    valuation_reference character varying,
    report_id uuid
)
LANGUAGE plpgsql
SET search_path = public
AS $function$
DECLARE
    v_service_id bigint;
    v_access_id bigint;
    v_payment_id uuid;
    v_result record;
    v_report_id uuid;
    v_base numeric;
    v_report_content jsonb;
BEGIN
    IF p_user_id IS NULL THEN
        RAISE EXCEPTION 'AUTHENTICATED_USER_REQUIRED';
    END IF;

    SELECT s.id
      INTO v_service_id
      FROM public.services s
     WHERE s.code = 'valuation'
       AND s.active = true
     LIMIT 1;

    IF v_service_id IS NULL THEN
        RAISE EXCEPTION 'VALUATION_SERVICE_NOT_CONFIGURED';
    END IF;

    -- Lock the one entitlement row for this customer/service. The unique
    -- (user_id, service_id) constraint ensures a single session record.
    SELECT us.id
      INTO v_access_id
      FROM public.user_services us
     WHERE us.user_id = p_user_id
       AND us.service_id = v_service_id
       AND (
            (us.status = 'active' AND (us.expires_at IS NULL OR us.expires_at > now()))
            OR (us.status = 'expired' AND us.expires_at >= now() - interval '15 minutes')
       )
     FOR UPDATE;

    IF v_access_id IS NULL THEN
        RAISE EXCEPTION 'NO_ACTIVE_PAID_SESSION';
    END IF;

    -- A session is only spendable when it maps to a verified, completed,
    -- receipted payment that has not already backed another report.
    SELECT p.id
      INTO v_payment_id
      FROM public.payments p
     WHERE p.user_id = p_user_id
       AND p.service_id = v_service_id
       AND p.status = 'completed'
       AND p.result_code::text = '0'
       AND p.unlock_status = 'completed'
       AND COALESCE(NULLIF(p.mpesa_receipt, ''), NULLIF(p.mpesa_receipt_number, '')) IS NOT NULL
       AND NOT EXISTS (
            SELECT 1
              FROM public.reports r
             WHERE r.payment_id = p.id
       )
     ORDER BY p.created_at DESC, p.id DESC
     LIMIT 1
     FOR UPDATE;

    IF v_payment_id IS NULL THEN
        RAISE EXCEPTION 'NO_VERIFIED_UNSPENT_PAYMENT';
    END IF;

    -- The original valuation function remains the authoritative calculator.
    -- Its INSERT and this report/entitlement update share one transaction.
    SELECT *
      INTO v_result
      FROM public.calculate_vehicle_valuation(
          p_vehicle_crsp_id,
          p_manufacture_year,
          p_mileage_km,
          p_vehicle_type,
          p_condition_name,
          p_accident_status,
          p_location_name,
          p_profit_margin_percent
      );

    v_base := COALESCE(v_result.crsp_value, 0)
              - COALESCE(v_result.depreciation_value, 0);
    IF v_base <= 0 THEN
        v_base := COALESCE(v_result.crsp_value, 0);
    END IF;

    v_report_id := gen_random_uuid();

    v_report_content := jsonb_build_object(
        'success', true,
        'data', jsonb_build_object(
            'vehicle', jsonb_build_object(
                'make', v_result.make,
                'model', v_result.model,
                'trim', p_trim_level,
                'year', p_manufacture_year,
                'mileage', p_mileage_km,
                'location', p_location_name,
                'condition', p_condition_name,
                'fuel_type', p_fuel_type,
                'transmission', p_transmission,
                'engine_capacity', p_engine_capacity,
                'vehicle_type', p_vehicle_type,
                'previous_owners', p_previous_owners,
                'registration', p_registration
            ),
            'valuation', jsonb_build_object(
                'estimated_vehicle_value', v_result.final_market_value,
                'recommended_selling_price', v_result.recommended_selling_price,
                'confidence_score', v_result.confidence_score
            ),
            'analysis', jsonb_build_object(
                'adjustments', jsonb_build_object(
                    'mileage', CASE WHEN v_base > 0 THEN COALESCE(v_result.mileage_adjustment, 0) / v_base ELSE 0 END,
                    'condition', CASE WHEN v_base > 0 THEN COALESCE(v_result.condition_adjustment, 0) / v_base ELSE 0 END,
                    'accident', CASE WHEN v_base > 0 THEN COALESCE(v_result.accident_adjustment, 0) / v_base ELSE 0 END,
                    'location', CASE WHEN v_base > 0 THEN COALESCE(v_result.location_adjustment, 0) / v_base ELSE 0 END,
                    'market', CASE WHEN v_base > 0 THEN COALESCE(v_result.market_adjustment, 0) / v_base ELSE 0 END
                ),
                'depreciation_rate', COALESCE(v_result.depreciation_rate, 0) / 100.0,
                'depreciation_amount', v_result.depreciation_value,
                'mileage_adjustment', CASE WHEN v_base > 0 THEN COALESCE(v_result.mileage_adjustment, 0) / v_base ELSE 0 END,
                'vehicle_age', v_result.vehicle_age
            ),
            'report', jsonb_build_object(
                'report_number', v_result.valuation_reference,
                'report_id', v_report_id
            ),
            'crsp', jsonb_build_object(
                'crsp_id', v_result.vehicle_crsp_id,
                'crsp_value', v_result.crsp_value,
                'trim_level', p_trim_level
            )
        )
    );

    INSERT INTO public.reports (
        id, user_id, payment_id, service_id, report_type, title,
        content, status, is_downloaded, download_count, created_at, updated_at
    )
    VALUES (
        v_report_id,
        p_user_id,
        v_payment_id,
        v_service_id::text,
        'valuation',
        'Instant Vehicle Valuation - ' || COALESCE(v_result.make, '') || ' ' ||
            COALESCE(v_result.model, '') || ' (' || p_manufacture_year::text || ')',
        v_report_content,
        'completed',
        false,
        0,
        now(),
        now()
    );

    -- Consume only after calculation and report insertion have succeeded.
    UPDATE public.user_services
       SET status = 'expired',
           expires_at = now(),
           updated_at = now()
     WHERE id = v_access_id
       AND status = 'active';

    IF NOT FOUND THEN
        RAISE EXCEPTION 'PAID_SESSION_ALREADY_CONSUMED';
    END IF;

    RETURN QUERY
    SELECT
        v_result.valuation_id,
        v_result.vehicle_crsp_id,
        v_result.make,
        v_result.model,
        v_result.manufacture_year,
        v_result.vehicle_age,
        v_result.vehicle_type,
        v_result.crsp_value,
        v_result.depreciation_rate,
        v_result.depreciation_value,
        v_result.value_after_depreciation,
        v_result.mileage_adjustment,
        v_result.condition_adjustment,
        v_result.accident_adjustment,
        v_result.location_adjustment,
        v_result.market_adjustment,
        v_result.final_market_value,
        v_result.profit_margin_percent,
        v_result.profit_margin_value,
        v_result.recommended_selling_price,
        v_result.confidence_score,
        v_result.valuation_reference,
        v_report_id;
END;
$function$;

REVOKE ALL ON FUNCTION public.calculate_paid_vehicle_valuation(
    uuid, bigint, integer, integer, character varying, character varying,
    character varying, character varying, numeric, character varying,
    character varying, character varying, character varying,
    integer, character varying
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.calculate_paid_vehicle_valuation(
    uuid, bigint, integer, integer, character varying, character varying,
    character varying, character varying, numeric, character varying,
    character varying, character varying, character varying,
    integer, character varying
) TO service_role;


-- The original calculator RPC is an internal implementation detail.
-- Only the backend service role may call it directly; browser clients must
-- use the paid wrapper above.
REVOKE ALL ON FUNCTION public.calculate_vehicle_valuation(
    bigint, integer, integer, character varying, character varying,
    character varying, character varying, numeric
) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.calculate_vehicle_valuation(
    bigint, integer, integer, character varying, character varying,
    character varying, character varying, numeric
) TO service_role;

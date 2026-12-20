alter table public.running_cost_calculations
    add column if not exists report_data jsonb;

create or replace function public.complete_paid_mileage_calculation(
    p_user_id uuid,
    p_service_code text,
    p_calculation jsonb
) returns jsonb
language plpgsql
security invoker
set search_path = public, pg_temp
as $$
declare
    v_service_id bigint;
    v_session_id bigint;
    v_calculation_id bigint;
begin
    if p_service_code <> 'mileage' then
        raise exception 'Unsupported paid service';
    end if;

    select id into v_service_id
    from public.services
    where code = p_service_code and active = true
    limit 1;

    if v_service_id is null then
        raise exception 'Paid service not found';
    end if;

    update public.user_services
       set status = 'expired',
           expires_at = now(),
           updated_at = now()
     where user_id = p_user_id
       and service_id = v_service_id
       and status = 'active'
       and (expires_at is null or expires_at > now())
    returning id into v_session_id;

    if v_session_id is null then
        raise exception 'No active paid session remains; this payment has already been used';
    end if;

    insert into public.running_cost_calculations (
        user_id, engine_capacity_id, running_cost_rate_id, annual_mileage,
        fuel_price_per_liter, crsp_kes, fuel_cost_per_km, service_cost_per_km,
        tyre_cost_per_km, repair_cost_per_km, depreciation_per_km,
        total_cost_per_km, annual_cost, monthly_cost, recommended_rate_per_km,
        calculated_at, report_data
    ) values (
        p_user_id,
        (p_calculation->>'engine_capacity_id')::bigint,
        nullif(p_calculation->>'running_cost_rate_id','')::bigint,
        coalesce(nullif(p_calculation->>'annual_mileage','')::numeric,0),
        nullif(p_calculation->>'fuel_price_per_liter','')::numeric,
        nullif(p_calculation->>'crsp_kes','')::numeric,
        nullif(p_calculation->>'fuel_cost_per_km','')::numeric,
        nullif(p_calculation->>'service_cost_per_km','')::numeric,
        nullif(p_calculation->>'tyre_cost_per_km','')::numeric,
        nullif(p_calculation->>'repair_cost_per_km','')::numeric,
        nullif(p_calculation->>'depreciation_per_km','')::numeric,
        nullif(p_calculation->>'total_cost_per_km','')::numeric,
        nullif(p_calculation->>'annual_cost','')::numeric,
        nullif(p_calculation->>'monthly_cost','')::numeric,
        nullif(p_calculation->>'recommended_rate_per_km','')::numeric,
        coalesce(nullif(p_calculation->>'calculated_at','')::timestamp, now()),
        p_calculation->'report_data'
    )
    returning id into v_calculation_id;

    return jsonb_build_object('consumed', true, 'calculation_id', v_calculation_id, 'session_id', v_session_id);
end;
$$;

revoke all on function public.complete_paid_mileage_calculation(uuid,text,jsonb) from public, anon, authenticated;
grant execute on function public.complete_paid_mileage_calculation(uuid,text,jsonb) to service_role;

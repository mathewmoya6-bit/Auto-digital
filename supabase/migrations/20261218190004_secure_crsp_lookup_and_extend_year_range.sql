-- Applied to production as Supabase migration 20261218190004.
-- This view exposes public vehicle-reference data only. Use invoker rights so
-- the base-table grants and RLS policies apply to the requesting user.
-- Extend the generated manufacture-year selector through next calendar year.

CREATE OR REPLACE VIEW public.vehicle_crsp_lookup
WITH (security_invoker = true)
AS
SELECT
  vc.crsp_id,
  vm.id AS make_id,
  vm.make,
  vmo.id AS model_id,
  vmo.name AS model,
  vc.trim_level,
  yr.manufacture_year,
  vc.crsp_reference_year AS crsp_year,
  vc.body_type,
  vc.seating_capacity,
  vc.engine_capacity,
  vc.engine_capacity_cc,
  vc.fuel,
  vc.transmission,
  vc.drive_config,
  vc.crsp_kes,
  vc.currency,
  vc.horsepower,
  vc.vehicle_power_type,
  vc.battery_capacity_kwh,
  vc.powertrain_classification,
  vc.crsp_status
FROM public.vehicle_crsp vc
JOIN public.vehicle_makes vm
  ON vm.id = vc.make_id AND vm.active = true
JOIN public.vehicle_models vmo
  ON vmo.id = vc.model_id AND vmo.active = true
CROSS JOIN LATERAL generate_series(
  1990,
  EXTRACT(YEAR FROM CURRENT_DATE)::integer + 1
) AS yr(manufacture_year)
WHERE vc.crsp_status::text = 'AVAILABLE';

-- Applied to production as Supabase migration 20261218190239.
-- Fuel-price views expose the public fuel_prices table only. Use invoker rights
-- so the table's RLS policy and grants are evaluated for the caller.

CREATE OR REPLACE VIEW public.latest_fuel_prices
WITH (security_invoker = true)
AS
SELECT DISTINCT ON (
  upper(trim(both from fuel_type)),
  upper(trim(both from region))
)
  id,
  upper(trim(both from fuel_type)) AS fuel_type,
  price,
  currency,
  region,
  station_name,
  station_id,
  price_date,
  source,
  metadata,
  is_active,
  updated_at
FROM public.fuel_prices
WHERE is_active = true
  AND price >= 0::numeric
ORDER BY
  upper(trim(both from fuel_type)),
  upper(trim(both from region)),
  price_date DESC,
  updated_at DESC,
  id DESC;

CREATE OR REPLACE VIEW public.current_fuel_price_averages
WITH (security_invoker = true)
AS
SELECT
  upper(trim(both from fuel_type)) AS fuel_type,
  currency,
  round(avg(price), 2) AS average_price,
  min(price) AS minimum_price,
  max(price) AS maximum_price,
  count(*) AS price_records,
  max(price_date) AS latest_price_date
FROM public.latest_fuel_prices
WHERE fuel_type = ANY (ARRAY['PETROL'::text, 'DIESEL'::text])
GROUP BY upper(trim(both from fuel_type)), currency;

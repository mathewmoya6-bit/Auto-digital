"""Running Cost service for Auto-D Kenya"""
import logging
from typing import Dict, Any, Optional, List
from datetime import datetime

from app.core.database import get_supabase
from app.modules.running_cost.schemas import RunningCostRequest

logger = logging.getLogger(__name__)


# Generic preventive-maintenance baseline for planning only. Always defer to
# the vehicle manufacturer's service booklet where its interval differs.
STANDARD_MAINTENANCE_SCHEDULE = [
    {"item": "Engine oil and oil filter", "interval_km": 10000, "interval_months": 12, "notes": "Use the OEM oil grade/specification; shorten interval for severe use."},
    {"item": "Tyre rotation, pressure and condition", "interval_km": 10000, "interval_months": 6, "notes": "Inspect alignment, balance and uneven wear as needed."},
    {"item": "Brake pads, discs, hoses and fluid condition", "interval_km": 10000, "interval_months": 12, "notes": "Replace parts only when inspection or wear limits require."},
    {"item": "Engine air filter", "interval_km": 20000, "interval_months": 24, "notes": "Inspect more often in dusty operating conditions."},
    {"item": "Cabin air filter", "interval_km": 15000, "interval_months": 12, "notes": "Inspect more often in dusty conditions."},
    {"item": "Fuel filter (where serviceable)", "interval_km": 30000, "interval_months": 24, "notes": "Diesel and market-specific intervals vary; follow OEM specification."},
    {"item": "Spark plugs (petrol, type-dependent)", "interval_km": 60000, "interval_months": 48, "notes": "Iridium/platinum and conventional plugs have different intervals."},
    {"item": "Brake fluid", "interval_km": 40000, "interval_months": 24, "notes": "Replace at the earlier time or distance interval where specified."},
    {"item": "Coolant", "interval_km": 100000, "interval_months": 60, "notes": "Coolant chemistry and first-change interval are OEM-specific."},
    {"item": "Transmission, differential and transfer-case fluids", "interval_km": 60000, "interval_months": 48, "notes": "Applicable components and intervals depend on drivetrain and transmission."},
    {"item": "Timing belt (if fitted)", "interval_km": 100000, "interval_months": 60, "notes": "Critical engine-specific interval; verify exact OEM limit. Not applicable to timing chains unless specified."},
    {"item": "Battery, belts, hoses, suspension and steering inspection", "interval_km": 20000, "interval_months": 12, "notes": "Inspect condition and replace only as required."},
]


class RunningCostService:
    """Service for running cost calculations"""

    def __init__(self):
        self.supabase = get_supabase()
        self._variant_cache = {}

        # ─── DEFAULT FALLBACK VALUES (only used if DB is unreachable) ───
        self._default_fuel_prices = {
            # Last-known Nairobi reference values. Live calculations load the
            # current regional prices from fuel_prices; these are offline fallbacks only.
            "petrol": 223.96,
            "diesel": 224.76,
            "kerosene": 195.24,
            "electric": 27.65,
            "hybrid": 223.96,
            "gas": 90.00,
            "lpg": 90.00,
            "cng": 140.00
        }

        self._default_maintenance_rates = {
            "petrol": 2.50,
            "diesel": 3.00,
            "electric": 1.50,
            "hybrid": 2.00,
            "gas": 2.20,
            "lpg": 2.20,
            "cng": 2.00
        }

        # Owner-approved annual insurance assumptions; these are not insurer quotations.
        self._default_insurance_rates = {
            "comprehensive": 0.06,
            "third_party": 0.0
        }
        self._default_insurance_fixed_amounts = {"third_party": 7500.0}

        self._default_depreciation_rates = {
            0: 0.20, 1: 0.18, 2: 0.15, 3: 0.12,
            4: 0.10, 5: 0.08, 6: 0.07, 7: 0.06,
            8: 0.05, 9: 0.04, 10: 0.03, 11: 0.03,
            12: 0.03, 13: 0.02, 14: 0.02, 15: 0.02
        }

        self._default_tyre_lifespan_km = 50000
        self._default_tyre_cost_per_set = 48000

        # ─── CACHED CONFIGURATIONS ──────────────────────────────────
        self._config_cache = {}
        self._config_cache_time = None
        self._config_cache_ttl = 300  # 5 minutes

    # ─── CONFIGURATION LOADER ──────────────────────────────────────

    async def _load_config_from_db(self) -> Dict[str, Any]:
        """Load configuration from database with caching"""
        current_time = datetime.utcnow().timestamp()

        if self._config_cache and self._config_cache_time:
            if current_time - self._config_cache_time < self._config_cache_ttl:
                return self._config_cache

        try:
            config = {
                "fuel_prices": {},
                "maintenance_rates": {},
                "service_maintenance": [],
                "mileage_cost_benchmarks": {},
                "fuel_consumption_defaults": [],
                "insurance_rates": {},
                "insurance_fixed_amounts": self._default_insurance_fixed_amounts.copy(),
                "depreciation_rates": {},
                "tyre_lifespan_km": self._default_tyre_lifespan_km,
                "tyre_cost_per_set": self._default_tyre_cost_per_set,
                "vehicle_category_rates": [],
                "engine_settings": {},
                "data_sources": {
                    "fuel": "fallback estimate",
                    "fuel_efficiency": "fallback estimate",
                    "maintenance_and_repairs": "fallback estimate",
                    "tyres": "fallback estimate",
                    "insurance": "fallback estimate",
                    "depreciation": "fallback estimate"
                }
            }

            # ─── Load fuel prices ──────────────────────────────────
            try:
                fuel_result = (
                    self.supabase.table("fuel_prices")
                    .select("fuel_type, price, region, effective_from, price_date, source, updated_at")
                    .eq("is_active", True)
                    .eq("region", "Nairobi")
                    .order("effective_from", desc=True)
                    .order("updated_at", desc=True)
                    .execute()
                )

                if fuel_result.data:
                    config["data_sources"]["fuel"] = "EPRA regional fuel-price database"
                    for item in fuel_result.data:
                        fuel_type = str(item.get("fuel_type") or "").strip().lower()
                        price = float(item.get("price") or 0)
                        if fuel_type and price > 0 and fuel_type not in config["fuel_prices"]:
                            config["fuel_prices"][fuel_type] = price
            except Exception as e:
                logger.warning(f"Could not load fuel prices from DB: {e}")

            # ─── Load vehicle/fuel-specific consumption defaults ───
            # These are maintained in the real production table. Values are
            # litres per 100 km (not km/litre); the calculation converts them.
            try:
                consumption_result = (
                    self.supabase.table("fuel_consumption_defaults")
                    .select("vehicle_type, fuel_type, min_engine_cc, max_engine_cc, consumption_l_per_100km, source")
                    .eq("is_active", True)
                    .execute()
                )
                config["fuel_consumption_defaults"] = consumption_result.data or []
            except Exception as e:
                logger.warning(f"Could not load fuel-consumption defaults: {e}")

            # The mileage_rates table is a reimbursement tariff, not a
            # maintenance-cost table. Do not use it as a running-cost input.
            # Use the separate local service_maintenance estimates where a
            # matching vehicle class exists; keep their provenance explicit.
            try:
                maintenance_result = (
                    self.supabase.table("service_maintenance")
                    .select("vehicle_type, service_type, interval_km, cost_average")
                    .execute()
                )
                config["service_maintenance"] = maintenance_result.data or []
            except Exception as e:
                logger.warning("Could not load local service-maintenance estimates: %s", e)

            # ─── Load insurance rates (production schema) ────────────
            # insurance_rates stores base_rate, not rate/active. Rows are
            # effective-dated and may be scoped to a vehicle type.
            try:
                today = datetime.utcnow().date().isoformat()
                ins_result = self.supabase.table("insurance_rates")\
                    .select("vehicle_type, insurance_type, base_rate, minimum_premium, maximum_premium, fixed_amount, effective_from, effective_to")\
                    .execute()

                if ins_result.data:
                    config["data_sources"]["insurance"] = "Admin-configured insurance rates"
                    for item in ins_result.data:
                        ins_type = str(item.get("insurance_type") or "").strip().lower()
                        rate = float(item.get("base_rate") or 0)
                        starts = item.get("effective_from")
                        ends = item.get("effective_to")
                        if starts and starts > today:
                            continue
                        if ends and ends < today:
                            continue
                        fixed_amount = float(item.get("fixed_amount") or 0)
                        if ins_type and rate > 0:
                            config["insurance_rates"][ins_type] = rate
                        if ins_type and fixed_amount > 0:
                            config.setdefault("insurance_fixed_amounts", {})[ins_type] = fixed_amount
            except Exception as e:
                logger.warning(f"Could not load insurance rates from DB; using labelled estimate defaults: {e}")

            # ─── Load depreciation schedule (production schema) ─────
            # Stored values are residual-value factors by ownership year,
            # not age_years/rate rows. Convert residual factors into annual
            # declining-balance depreciation rates for the calculator.
            try:
                dep_result = self.supabase.table("depreciation_rates")\
                    .select("year_1, year_2, year_3, year_4, year_5, year_6_plus")\
                    .limit(1)\
                    .execute()

                if dep_result.data:
                    item = dep_result.data[0]
                    retained = [
                        float(item.get("year_1") or 0),
                        float(item.get("year_2") or 0),
                        float(item.get("year_3") or 0),
                        float(item.get("year_4") or 0),
                        float(item.get("year_5") or 0),
                        float(item.get("year_6_plus") or 0),
                    ]
                    if all(0 < value <= 1 for value in retained):
                        config["data_sources"]["depreciation"] = "Database residual-value schedule"
                        config["depreciation_rates"] = {
                            age: max(0.0, min(0.95, 1.0 - (retained[age] / (retained[age - 1] if age else 1.0))))
                            for age in range(6)
                        }
                        config["depreciation_rates"][6] = config["depreciation_rates"][5]
                        for age in range(7, 16):
                            config["depreciation_rates"][age] = config["depreciation_rates"][6]
            except Exception as e:
                logger.warning(f"Could not load depreciation schedule from DB; using fallback estimates: {e}")

            # ─── Load tyre configuration ────────────────────────────
            try:
                tyre_result = self.supabase.table("tyre_config")\
                    .select("config_key, config_value")\
                    .eq("active", True)\
                    .execute()

                if tyre_result.data:
                    config["data_sources"]["tyres"] = "Admin-configured tyre cost and lifespan"
                    for item in tyre_result.data:
                        key = item.get("config_key", "")
                        value = item.get("config_value", 0)
                        if key == "tyre_lifespan_km" and value > 0:
                            config["tyre_lifespan_km"] = value
                        elif key == "tyre_cost_per_set" and value > 0:
                            config["tyre_cost_per_set"] = value
            except Exception as e:
                logger.warning(f"Could not load tyre config from DB: {e}")

            # ─── Load the settings already maintained in Admin ──────
            # The admin dashboard stores global ownership defaults and
            # optional per-category assumptions in public.settings.
            try:
                settings_result = self.supabase.table("settings")\
                    .select("key, value")\
                    .in_("key", ["engine_settings", "running_cost_rates", "mileage_cost_benchmarks"])\
                    .execute()
                for setting in settings_result.data or []:
                    key = setting.get("key")
                    value = setting.get("value") or {}
                    if key == "engine_settings" and isinstance(value, dict):
                        config["engine_settings"] = value
                        if value.get("tyre_lifespan") and float(value["tyre_lifespan"]) > 0:
                            config["tyre_lifespan_km"] = float(value["tyre_lifespan"])
                        if value.get("tyre_cost_per_set") and float(value["tyre_cost_per_set"]) > 0:
                            config["tyre_cost_per_set"] = float(value["tyre_cost_per_set"])
                        if value.get("tyre_lifespan") or value.get("tyre_cost_per_set"):
                            config["data_sources"]["tyres"] = "Admin global tyre assumptions"
                    elif key == "running_cost_rates" and isinstance(value, list):
                        config["vehicle_category_rates"] = value
                    elif key == "mileage_cost_benchmarks" and isinstance(value, dict):
                        config["mileage_cost_benchmarks"] = value
                        config["data_sources"]["tyres"] = "Admin-configured Kenyan tyre benchmarks"
                        config["data_sources"]["insurance"] = "Admin-configured Kenyan insurance benchmarks"
                        config["data_sources"]["maintenance_and_repairs"] = "Admin-configured Kenyan service benchmarks"
            except Exception as e:
                logger.warning(f"Could not load Admin running-cost settings: {e}")

            # Hybrid vehicles use petrol; LPG vehicles share the LPG market rate.
            if config["fuel_prices"].get("petrol"):
                config["fuel_prices"]["hybrid"] = config["fuel_prices"]["petrol"]
            if config["fuel_prices"].get("lpg"):
                config["fuel_prices"]["gas"] = config["fuel_prices"]["lpg"]

            # ─── Fill missing values with defaults ──────────────────
            for fuel_type, price in self._default_fuel_prices.items():
                if fuel_type not in config["fuel_prices"]:
                    config["fuel_prices"][fuel_type] = price

            for fuel_type, rate in self._default_maintenance_rates.items():
                if fuel_type not in config["maintenance_rates"]:
                    config["maintenance_rates"][fuel_type] = rate

            for ins_type, rate in self._default_insurance_rates.items():
                if ins_type not in config["insurance_rates"]:
                    config["insurance_rates"][ins_type] = rate
            for ins_type, amount in self._default_insurance_fixed_amounts.items():
                config.setdefault("insurance_fixed_amounts", {}).setdefault(ins_type, amount)

            if not config["depreciation_rates"]:
                config["depreciation_rates"] = self._default_depreciation_rates

            # Use the global Admin defaults only when a more specific rate
            # table has not supplied a value.
            engine_settings = config.get("engine_settings") or {}
            global_maintenance = engine_settings.get("maintenance_rate")
            if global_maintenance and config["data_sources"]["maintenance_and_repairs"] == "fallback estimate":
                for fuel_type in config["maintenance_rates"]:
                    config["maintenance_rates"][fuel_type] = float(global_maintenance)
                    config["data_sources"]["maintenance_and_repairs"] = "Admin global maintenance & repairs assumption"
            global_insurance = engine_settings.get("insurance_rate")
            if global_insurance and config["data_sources"]["insurance"] == "fallback estimate":
                config["insurance_rates"]["comprehensive"] = float(global_insurance)
                config["data_sources"]["insurance"] = "Admin global insurance assumption"
            global_depreciation = engine_settings.get("depreciation_rate")
            if global_depreciation and config["data_sources"]["depreciation"] == "fallback estimate":
                config["depreciation_rates"] = {age: float(global_depreciation) for age in range(16)}
                config["data_sources"]["depreciation"] = "Admin global depreciation assumption"

            self._config_cache = config
            self._config_cache_time = current_time

            logger.info(f"Loaded configuration from DB: {len(config['fuel_prices'])} fuel types, "
                       f"{len(config['depreciation_rates'])} depreciation rates")

            return config

        except Exception as e:
            logger.exception(f"Error loading config from DB: {e}")
            return self._get_default_config()

    def _get_default_config(self) -> Dict[str, Any]:
        """Get default configuration when DB is unavailable"""
        return {
            "fuel_prices": self._default_fuel_prices.copy(),
            "maintenance_rates": self._default_maintenance_rates.copy(),
            "service_maintenance": [],
            "mileage_cost_benchmarks": {},
            "insurance_rates": self._default_insurance_rates.copy(),
            "insurance_fixed_amounts": self._default_insurance_fixed_amounts.copy(),
            "depreciation_rates": self._default_depreciation_rates.copy(),
            "tyre_lifespan_km": self._default_tyre_lifespan_km,
            "tyre_cost_per_set": self._default_tyre_cost_per_set,
            "vehicle_category_rates": [],
            "engine_settings": {},
            "data_sources": {
                "fuel": "fallback estimate",
                "fuel_efficiency": "fallback estimate",
                "maintenance_and_repairs": "fallback estimate",
                "tyres": "fallback estimate",
                "insurance": "fallback estimate",
                "depreciation": "fallback estimate"
            }
        }

    # ─── VARIANT DATA + CRSP PRICE (single source of truth) ────────
    # CRITICAL: vehicle_crsp_lookup is BOTH the spec table and the price
    # table — there is no separate "master specs" table. Confirmed schema
    # (information_schema.columns for vehicle_crsp_lookup):
    #   crsp_id, make, model, model_id, make_id, trim_level, transmission,
    #   drive_config, engine_capacity, engine_capacity_cc, body_type,
    #   seating_capacity, fuel, horsepower, battery_capacity_kwh,
    #   powertrain_classification, vehicle_power_type, crsp_kes, crsp_year,
    #   crsp_status, currency, manufacture_year
    # It does NOT have: id, model_number, drive_configuration, gvw, seating,
    # source, effective_date, generation_id, engine_capacity_id. Do not
    # reintroduce those column names.
    #
    # The frontend's variant_id maps to crsp_id (the primary key) on this table.
    # Both _get_variant_data_cached and _get_crsp_price read the same row,
    # so we fetch it once and cache it for both callers.

    _CRSP_COLUMNS = (
        "crsp_id, make, model, make_id, model_id, trim_level, "
        "transmission, drive_config, engine_capacity, engine_capacity_cc, "
        "body_type, seating_capacity, fuel, horsepower, "
        "battery_capacity_kwh, powertrain_classification, "
        "vehicle_power_type, crsp_kes, crsp_year, crsp_status, "
        "currency, manufacture_year"
    )

    # The frontend's variant_id IS vehicle_crsp_lookup.crsp_id — confirmed
    # from mileage.html: `opt.value = rep.crsp_id` when populating the engine
    # capacity dropdown, and loadVariantDetails() queries `crsp_id = crspId`
    # and returns `variant_id: v.crsp_id`. Earlier assumptions that variant_id
    # mapped to engine_capacity_cc were wrong — do not revert this.

    async def _get_crsp_record(self, variant_id: int) -> Dict[str, Any]:
        """
        Fetch the vehicle_crsp_lookup row for this variant_id (cached).

        variant_id from the frontend IS crsp_id (the table's primary key).
        Returns the raw row, or {} if not found.
        """
        if variant_id in self._variant_cache:
            return self._variant_cache[variant_id]

        try:
            logger.info(f"🔍 Looking up vehicle_crsp_lookup for crsp_id: {variant_id}")

            response = (
                self.supabase
                .table("vehicle_crsp_lookup")
                .select(self._CRSP_COLUMNS)
                .eq("crsp_id", variant_id)
                .limit(1)
                .execute()
            )

            if not response.data:
                logger.warning(
                    "❌ No vehicle_crsp_lookup record found for crsp_id=%s",
                    variant_id
                )
                return {}

            record = response.data[0]
            self._variant_cache[variant_id] = record
            return record

        except Exception as exc:
            logger.exception(
                "❌ vehicle_crsp_lookup lookup failed for variant_id=%s: %s",
                variant_id,
                exc
            )
            return {}

    async def _get_variant_data_cached(self, variant_id: int) -> Dict[str, Any]:
        """
        Get variant spec data, mapped to the field names the rest of this
        service expects (fuel_type_name, engine_size_cc, etc). Sourced from
        vehicle_crsp_lookup since that's the only table with this data.

        Fields that don't exist anywhere in the schema (insurance_value,
        market_value, fuel_consumption_combined, generation_start_year,
        category_name) are intentionally omitted — calculate_running_cost
        already falls back sensibly (to CRSP price, a computed fuel
        efficiency, 2020, and "" respectively) when these keys are absent.
        """
        record = await self._get_crsp_record(variant_id)
        if not record:
            return {}

        return {
            "make_name": record.get("make", ""),
            "model_name": record.get("model", ""),
            "fuel_type_name": record.get("fuel", ""),
            "engine_size_cc": record.get("engine_capacity_cc"),
            "body_type_name": record.get("body_type", ""),
            "trim_level": record.get("trim_level", ""),
            "power_hp": record.get("horsepower", 0),
            "transmission_type_name": record.get("transmission", ""),
            "drive_type_name": record.get("drive_config", ""),
            "manufacture_year": record.get("manufacture_year"),
        }

    async def get_variant_data(self, variant_id: int) -> Dict[str, Any]:
        """Get variant data from cache or database"""
        return await self._get_variant_data_cached(variant_id)

    async def _get_crsp_price(self, variant_id: int) -> Dict[str, Any]:
        """
        Get the authoritative original vehicle price from vehicle_crsp_lookup.

        Returns:
            Dict containing the CRSP record or empty dict if not found/invalid
        """
        crsp = await self._get_crsp_record(variant_id)
        if not crsp:
            return {}

        price = crsp.get("crsp_kes")
        if price is None or float(price) <= 0:
            logger.warning(
                "⚠️ CRSP record found but crsp_kes is invalid: %s",
                crsp
            )
            return {}

        logger.info(
            "✅ CRSP record found: %s %s - KES %s",
            crsp.get("make", ""),
            crsp.get("model", ""),
            price
        )
        return crsp

    # ─── MAIN CALCULATION ───────────────────────────────────────────

    async def calculate_running_cost(self, request: RunningCostRequest, user_id: int) -> Dict[str, Any]:
        """
        Calculate running costs.

        FLOW:
        1. Resolve CRSP price from vehicle_crsp_lookup (authoritative)
        2. Get variant details from the same vehicle_crsp_lookup row
        3. Calculate all costs using CRSP as the starting price
        4. Return comprehensive response
        """
        current_year = datetime.now().year
        logger.info(f"📊 Starting running cost calculation for variant_id: {request.variant_id}")

        # ─── Validations ─────────────────────────────────────────────
        if request.year < 1900 or request.year > current_year + 1:
            raise ValueError(f"Invalid year: {request.year}")

        if request.distance <= 0:
            raise ValueError("Distance must be greater than 0")

        if request.annual_mileage <= 0:
            raise ValueError("Annual mileage must be greater than 0")

        # ─── STEP 1: Resolve CRSP price (authoritative) ─────────────
        crsp_record = await self._get_crsp_price(request.variant_id)
        
        crsp_price = None
        crsp_data = {}
        
        if crsp_record:
            crsp_price = float(crsp_record["crsp_kes"])
            crsp_data = {
                "make": crsp_record.get("make", ""),
                "model": crsp_record.get("model", ""),
                "engine_capacity": crsp_record.get("engine_capacity", ""),
                "fuel": crsp_record.get("fuel", ""),
                "transmission": crsp_record.get("transmission", ""),
                "body_type": crsp_record.get("body_type", ""),
                "crsp_year": crsp_record.get("crsp_year"),
                "manufacture_year": crsp_record.get("manufacture_year"),
                "currency": crsp_record.get("currency", "KES")
            }
            logger.info(f"💰 CRSP price resolved: KES {crsp_price}")
        else:
            logger.warning(f"⚠️ No CRSP record found for variant_id: {request.variant_id}")

        # ─── STEP 2: Get variant data ──────────────────────────────
        variant = await self.get_variant_data(request.variant_id)
        if not variant:
            raise ValueError(f"Variant with ID {request.variant_id} not found")

        logger.info(f"📊 Variant: {variant.get('make_name')} {variant.get('model_name')}")

        # ─── STEP 3: Determine the authoritative original price ────
        # CRITICAL: CRSP is the authoritative source. Only use fallback if CRSP fails.
        if crsp_price is not None and crsp_price > 0:
            purchase_price = crsp_price
            original_price_source = "CRSP"
            logger.info(f"💰 Using CRSP price as original: KES {purchase_price}")
        else:
            # Fallback only when CRSP is unavailable
            # Try variant market_value, then insurance_value, then forced_sale_value
            purchase_price = (
                variant.get("market_value") or
                variant.get("insurance_value") or
                variant.get("forced_sale_value") or
                variant.get("trade_in_value") or
                None
            )
            if purchase_price:
                purchase_price = float(purchase_price)
                original_price_source = "Variant DB"
                logger.info(f"💰 Using variant market value: KES {purchase_price}")
            else:
                # Final fallback - but this should rarely happen
                purchase_price = 2500000.0
                original_price_source = "Fallback (2.5M)"
                logger.warning(f"⚠️ No CRSP or variant price found. Using fallback: KES {purchase_price}")

        logger.info(f"📊 Original price source: {original_price_source}, value: {purchase_price}")

        # ─── Load configuration from DB ──────────────────────────────
        config = await self._load_config_from_db()

        # ─── Fuel type normalization ────────────────────────────────
        fuel_type = (getattr(request, "fuel_type", None) or variant.get("fuel_type_name") or "petrol").strip().lower()
        fuel_type_map = {
            "petrol": "petrol", "gasoline": "petrol", "diesel": "diesel",
            "electric": "electric", "ev": "electric", "hybrid": "hybrid",
            "lpg": "lpg", "cng": "cng", "gas": "gas"
        }
        fuel_type = fuel_type_map.get(fuel_type, fuel_type)

        # Match the category assumptions maintained by the Admin dashboard.
        body_type = str(variant.get("body_type_name") or "").strip().lower()
        if fuel_type == "electric":
            category_key = "electric vehicle"
        elif any(token in body_type for token in ("pickup", "pick-up", "truck", "lorry")):
            category_key = "pickup / truck"
        elif any(token in body_type for token in ("suv", "crossover", "4x4")):
            category_key = "suv / crossover"
        else:
            category_key = "sedan / small car"
        category_rate = next(
            (item for item in config.get("vehicle_category_rates", [])
             if str(item.get("category") or "").strip().lower() == category_key),
            None
        )
        if category_rate:
            if float(category_rate.get("fuel_l_per_100km") or 0) > 0:
                config["data_sources"]["fuel_efficiency"] = "Admin vehicle-category fuel-consumption assumption"
            if float(category_rate.get("maintenance_per_km") or 0) > 0:
                config["data_sources"]["maintenance_and_repairs"] = "Admin vehicle-category maintenance & repairs assumption"
            if float(category_rate.get("insurance_pct") or 0) > 0:
                config["data_sources"]["insurance"] = "Admin vehicle-category insurance assumption"

        if fuel_type not in config["fuel_prices"]:
            fuel_type = "petrol"
            logger.warning(f"Unknown fuel type, using default: {fuel_type}")

        # ─── Vehicle details from variant ────────────────────────────
        raw_engine_cc = variant.get("engine_size_cc")
        try:
            engine_size_cc = float(raw_engine_cc) if raw_engine_cc is not None else 0.0
        except (TypeError, ValueError):
            engine_size_cc = 0.0
        engine_size = engine_size_cc / 1000 if engine_size_cc > 0 else 1.8

        vehicle_year = request.year or variant.get("generation_start_year", 2020)
        vehicle_age = max(0, current_year - vehicle_year)

        # ─── INSURANCE VALUE from variant ────────────────────────────
        # Use insurance_value from variant, or fallback to purchase_price
        insurance_value = variant.get("insurance_value") or purchase_price
        insured_value = float(insurance_value)
        logger.info(f"📊 Insurance value: {insured_value}")

        # ─── FUEL CONSUMPTION from variant ──────────────────────────
        category_consumption = float((category_rate or {}).get("fuel_l_per_100km") or 0)

        # Prefer a matching active vehicle-type/fuel/engine-band default from
        # fuel_consumption_defaults before using the generic engine-size model.
        body_upper = body_type.upper()
        if any(token in body_upper for token in ("PICKUP", "PICK-UP")):
            consumption_vehicle_type = "PICKUP"
        elif any(token in body_upper for token in ("TRUCK", "LORRY", "VAN", "BUS")):
            consumption_vehicle_type = "COMMERCIAL"
        elif any(token in body_upper for token in ("SUV", "CROSSOVER", "4X4")):
            consumption_vehicle_type = "SUV"
        elif "HATCH" in body_upper:
            consumption_vehicle_type = "HATCHBACK"
        else:
            consumption_vehicle_type = "SEDAN"

        consumption_match = None
        if engine_size_cc > 0:
            candidates = [
                row for row in config.get("fuel_consumption_defaults", [])
                if str(row.get("fuel_type") or "").strip().lower() == fuel_type
                and float(row.get("min_engine_cc") or 0) <= engine_size_cc
                and float(row.get("max_engine_cc") or 999999) >= engine_size_cc
                and float(row.get("consumption_l_per_100km") or 0) > 0
            ]
            consumption_match = next(
                (row for row in candidates if str(row.get("vehicle_type") or "").upper() == consumption_vehicle_type),
                next((row for row in candidates if str(row.get("vehicle_type") or "").upper() in ("COMMERCIAL", "SEDAN")), None)
            )

        default_consumption = float((consumption_match or {}).get("consumption_l_per_100km") or 0)
        if category_consumption > 0:
            fuel_efficiency = 100.0 / category_consumption
        elif default_consumption > 0:
            fuel_efficiency = 100.0 / default_consumption
            config["data_sources"]["fuel_efficiency"] = str((consumption_match or {}).get("source") or "Auto-D vehicle/fuel/engine-size defaults")
        else:
            fuel_efficiency = variant.get("fuel_consumption_combined")
        if fuel_efficiency and fuel_efficiency > 0:
            fuel_efficiency = float(fuel_efficiency)
            if config["data_sources"]["fuel_efficiency"] == "fallback estimate":
                config["data_sources"]["fuel_efficiency"] = "Vehicle specification database"
            logger.info(f"📊 Fuel consumption from DB: {fuel_efficiency} km/L")
        else:
            # Fallback calculation if NULL
            fuel_efficiency = self._calculate_fuel_efficiency(
                engine_size, vehicle_year, request.trip_type, fuel_type
            )
            if fuel_efficiency <= 0:
                fuel_efficiency = 10.0
            config["data_sources"]["fuel_efficiency"] = "Estimated from engine size, age and driving cycle"
            logger.info(f"📊 Fuel consumption calculated: {fuel_efficiency} km/L")

        # ─── Fuel price from DB ──────────────────────────────────────
        fuel_price = request.fuel_price or config["fuel_prices"].get(fuel_type, 223.96)
        if fuel_price <= 0:
            fuel_price = config["fuel_prices"].get(fuel_type, 223.96)
        logger.info(f"📊 Fuel / energy price: {fuel_price} KES per unit")

        # ─── Driving factors ────────────────────────────────────────
        driving_style = getattr(request, 'driving_style', 'normal')
        trip_type = getattr(request, 'trip_type', 'mixed')
        usage_type = getattr(request, 'usage_type', 'private')
        condition = getattr(request, 'condition', 'good')
        location = getattr(request, 'location', 'urban')

        driving_factor = self._calculate_driving_factor(
            driving_style, trip_type, usage_type, condition, location
        )
        logger.info(f"📊 Driving factor: {driving_factor}")

        # ─── Inclusion flags ──────────────────────────────────────────
        include_insurance = getattr(request, 'include_insurance', True)
        include_tyres = getattr(request, 'include_tyres', True)
        include_maintenance = getattr(request, 'include_maintenance', True)
        include_depreciation = getattr(request, 'include_depreciation', True)

        # ─── Calculate costs ─────────────────────────────────────────

        # Fuel cost
        fuel_cost_per_km = (fuel_price / fuel_efficiency) * driving_factor
        fuel_cost_trip = fuel_cost_per_km * request.distance
        logger.info(f"📊 Fuel cost per km: {fuel_cost_per_km}, trip: {fuel_cost_trip}")

        # Maintenance cost. Prefer an Admin category rate, then derive a
        # class-specific KES/km estimate from the existing minor/major service
        # schedule, and finally use the broad fuel-type estimate.
        category_maintenance = float((category_rate or {}).get("maintenance_per_km") or 0)
        maintenance_vehicle_key = None
        if fuel_type == "electric":
            maintenance_vehicle_key = "electric_vehicle"
        elif fuel_type == "diesel" and category_key == "suv / crossover":
            maintenance_vehicle_key = "diesel_suv"
        elif fuel_type == "petrol" and category_key == "sedan / small car":
            maintenance_vehicle_key = "small_petrol_car"

        service_maintenance_rate = 0.0
        if maintenance_vehicle_key:
            service_rows = [
                row for row in config.get("service_maintenance", [])
                if str(row.get("vehicle_type") or "").strip().lower() == maintenance_vehicle_key
                and int(row.get("interval_km") or 0) > 0
                and float(row.get("cost_average") or 0) > 0
            ]
            service_maintenance_rate = sum(
                float(row["cost_average"]) / int(row["interval_km"])
                for row in service_rows
            )

        benchmarks = config.get("mileage_cost_benchmarks") or {}
        servicing = benchmarks.get("servicing") or {}
        service_class_key = "suv_4x4_european" if (
            category_key == "suv / crossover" or consumption_vehicle_type in ("PICKUP", "COMMERCIAL")
        ) else "standard_japanese"
        service_class = next((row for row in servicing.get("classes", []) if row.get("vehicle_class") == service_class_key), None)
        benchmark_maintenance_rate = 0.0
        if service_class:
            midpoint = lambda band: (float((band or {}).get("min") or 0) + float((band or {}).get("max") or 0)) / 2
            minor_interval = float(servicing.get("minor_interval_km") or 5000)
            major_interval = (float(servicing.get("major_interval_min_km") or 10000) + float(servicing.get("major_interval_max_km") or 15000)) / 2
            brake_interval = (float(servicing.get("brake_replacement_interval_min_km") or 25000) + float(servicing.get("brake_replacement_interval_max_km") or 40000)) / 2
            if minor_interval > 0 and major_interval > 0 and brake_interval > 0:
                benchmark_maintenance_rate = midpoint(service_class.get("minor")) / minor_interval + midpoint(service_class.get("major")) / major_interval + midpoint(service_class.get("brakes")) / brake_interval
        if benchmark_maintenance_rate > 0:
            maintenance_rate = benchmark_maintenance_rate
            config["data_sources"]["maintenance_and_repairs"] = "Kenyan minor/major service and brake replacement planning benchmarks"
        elif category_maintenance > 0:
            maintenance_rate = category_maintenance
        elif service_maintenance_rate > 0:
            maintenance_rate = service_maintenance_rate
            config["data_sources"]["maintenance_and_repairs"] = "Local minor/major service cost estimates (service_maintenance)"
        else:
            maintenance_rate = config["maintenance_rates"].get(fuel_type, 2.50)
        age_factor = 1 + (vehicle_age * 0.05)
        maintenance_cost_per_km = maintenance_rate * age_factor * driving_factor
        maintenance_cost_trip = maintenance_cost_per_km * request.distance
        logger.info(f"📊 Maintenance per km: {maintenance_cost_per_km}")

        # Tyres: class-specific mid-range four-tyre set, fitment and terrain lifespan.
        tyre_rules = benchmarks.get("tyres") or {}
        if category_key == "suv / crossover" or consumption_vehicle_type in ("PICKUP", "COMMERCIAL"):
            tyre_class_key = "suv_4x4_pickup"
        elif category_key == "sedan / small car" and engine_size_cc <= 1600:
            tyre_class_key = "small_hatchback_saloon"
        else:
            tyre_class_key = "mid_size_saloon_crossover"
        tyre_class = next((row for row in tyre_rules.get("classes", []) if row.get("vehicle_class") == tyre_class_key), None)
        road_key = "rough" if trip_type == "offroad" else "tarmac"
        tier_key = "premium_all_terrain" if road_key == "rough" else str(tyre_rules.get("default_tier") or "mid_range")
        tier = ((tyre_class or {}).get("tiers") or {}).get(tier_key) or {}
        tyre_per_unit = (float(tier.get("min") or 0) + float(tier.get("max") or 0)) / 2
        fitment = tyre_rules.get("balancing_alignment_per_set") or {}
        fitment_cost = (float(fitment.get("min") or 0) + float(fitment.get("max") or 0)) / 2
        life = tyre_rules.get("lifespan_km") or {}
        tyre_lifespan = (float(life.get(f"{road_key}_min") or 0) + float(life.get(f"{road_key}_max") or 0)) / 2
        tyre_set_cost = tyre_per_unit * 4 + fitment_cost if tyre_per_unit > 0 else float(config["tyre_cost_per_set"])
        tyre_lifespan = tyre_lifespan or float(config["tyre_lifespan_km"])
        tyre_cost_per_km = tyre_set_cost / max(tyre_lifespan, 1)
        tyre_cost_trip = tyre_cost_per_km * request.distance
        if tyre_per_unit > 0:
            config["data_sources"]["tyres"] = f"Kenyan {tier_key.replace('_', ' ')} tyre benchmark; {road_key} road lifespan midpoint"

        # Insurance: annual base premium plus statutory levies and stamp duty.
        insurance_rules = benchmarks.get("insurance") or {}
        levies = insurance_rules.get("levies") or {}
        training_levy_rate = float(levies.get("training_levy_rate") or 0)
        pcf_rate = float(levies.get("pcf_rate") or 0)
        stamp_duty = float(levies.get("stamp_duty") or 0)
        commercial_use = usage_type in ("commercial", "fleet", "taxi") or consumption_vehicle_type in ("PICKUP", "COMMERCIAL")
        insurance_type = str(getattr(request, "insurance_type", "comprehensive") or "comprehensive").strip().lower()
        minimum_premium = 0.0
        if insurance_type in ("third_party", "third-party", "third party"):
            insurance_type = "third_party"
            tpo = insurance_rules.get("third_party_only") or {}
            tpo_key = "fleet_3_plus_annual_min" if usage_type == "fleet" else "private_annual_min"
            annual_base = float(tpo.get(tpo_key) or tpo.get("private_annual_min") or config.get("insurance_fixed_amounts", {}).get("third_party", 7500.0))
            annual_insurance = annual_base + annual_base * (training_levy_rate + pcf_rate) + stamp_duty
            insurance_rate = 0.0
        else:
            insurance_type = "comprehensive"
            rate_key = "comprehensive_commercial" if commercial_use else "comprehensive_private"
            rate_rule = insurance_rules.get(rate_key) or {}
            insurance_rate = float(insurance_rules.get("default_commercial_rate" if commercial_use else "default_private_rate") or (0.055 if commercial_use else 0.045))
            minimum_premium = float(rate_rule.get("minimum_basic_premium") or 37500)
            basic_premium = max(insured_value * insurance_rate, minimum_premium)
            annual_insurance = basic_premium + basic_premium * (training_levy_rate + pcf_rate) + stamp_duty
        insurance_per_km = annual_insurance / max(request.annual_mileage, 1)
        insurance_cost_trip = insurance_per_km * request.distance
        logger.info(f"📊 Insurance rate: {insurance_rate}, annual: {annual_insurance}, per km: {insurance_per_km}")

        # ─── Yearly depreciation ──────────────────────────────────────
        total_depreciation = 0
        remaining_value = purchase_price  # Start with CRSP or variant price
        yearly_depreciation_data = []
        
        # Use current vehicle age as starting point
        age = vehicle_age
        for year in range(1, request.years + 1):
            dep_rate = self._get_depreciation_rate(age, config["depreciation_rates"])
            depreciation_amount = remaining_value * dep_rate
            total_depreciation += depreciation_amount
            remaining_value -= depreciation_amount
            yearly_depreciation_data.append({
                "year": year,
                "age": age,
                "rate": dep_rate,
                "amount": depreciation_amount,
                "remaining_value": max(remaining_value, purchase_price * 0.15)
            })
            age += 1
            
            if remaining_value <= purchase_price * 0.15:
                break

        remaining_value = max(remaining_value, purchase_price * 0.15)
        resale_value = remaining_value
        annual_depreciation = total_depreciation / max(request.years, 1)
        depreciation_per_km = annual_depreciation / max(request.annual_mileage, 1)
        depreciation_cost_trip = depreciation_per_km * request.distance
        logger.info(f"📊 Depreciation: total={total_depreciation}, remaining={remaining_value}")

        # ─── Apply inclusion flags ──────────────────────────────────
        if not include_insurance:
            insurance_cost_trip = 0
            insurance_per_km = 0
            annual_insurance = 0
        
        if not include_tyres:
            tyre_cost_trip = 0
            tyre_cost_per_km = 0
        
        if not include_maintenance:
            maintenance_cost_trip = 0
            maintenance_cost_per_km = 0
        
        if not include_depreciation:
            depreciation_cost_trip = 0
            depreciation_per_km = 0
            annual_depreciation = 0

        # ─── Finance calculation ──────────────────────────────────────
        financed = getattr(request, 'financed', False)
        interest_rate = getattr(request, 'interest_rate', 14.0) / 100
        loan_term = getattr(request, 'loan_term', 48)
        down_payment = getattr(request, 'down_payment', 0.2)

        finance_data = {}
        if financed:
            loan_amount = purchase_price * (1 - down_payment)
            monthly_interest_rate = interest_rate / 12
            if monthly_interest_rate > 0:
                monthly_payment = loan_amount * (monthly_interest_rate * (1 + monthly_interest_rate) ** loan_term) / \
                                 ((1 + monthly_interest_rate) ** loan_term - 1)
            else:
                monthly_payment = loan_amount / loan_term
            
            total_interest = (monthly_payment * loan_term) - loan_amount
            
            finance_data = {
                "financed": True,
                "loan_amount": round(loan_amount, 2),
                "down_payment": round(purchase_price * down_payment, 2),
                "interest_rate": round(interest_rate * 100, 2),
                "loan_term": loan_term,
                "monthly_payment": round(monthly_payment, 2),
                "total_interest": round(total_interest, 2),
                "total_cost": round(monthly_payment * loan_term, 2)
            }

        # ─── Total costs ──────────────────────────────────────────────
        total_cost_per_km = (
            fuel_cost_per_km + maintenance_cost_per_km +
            tyre_cost_per_km + insurance_per_km + depreciation_per_km
        )
        total_cost_trip = total_cost_per_km * request.distance
        logger.info(f"📊 Total cost per km: {total_cost_per_km}, trip: {total_cost_trip}")

        # Monthly and annual costs
        monthly_mileage = request.annual_mileage / 12
        monthly_fuel = fuel_cost_per_km * monthly_mileage
        monthly_service = maintenance_cost_per_km * monthly_mileage
        monthly_tyre = tyre_cost_per_km * monthly_mileage
        monthly_insurance = annual_insurance / 12
        monthly_depreciation = annual_depreciation / 12

        # 5-year projection
        five_year_data = self._calculate_five_year_data(
            purchase_price,
            request,
            fuel_type,
            fuel_price,
            maintenance_rate,
            tyre_cost_per_km,
            insurance_rate,
            vehicle_year,
            engine_size,
            config["depreciation_rates"],
            driving_factor,
            include_insurance,
            include_tyres,
            include_maintenance,
            include_depreciation,
            insured_value,
            insurance_type,
            {
                "minimum_premium": minimum_premium,
                "training_levy_rate": training_levy_rate,
                "pcf_rate": pcf_rate,
                "stamp_duty": stamp_duty,
                "annual_insurance": annual_insurance
            }
        )

        # ─── Build response ──────────────────────────────────────────
        try:
            response = {
                # ─── Trip Summary ─────────────────────────────────────
                "tripTotal": round(total_cost_trip, 2),
                "tripCostPerKm": round(total_cost_per_km, 2),
                "fuelCostTrip": round(fuel_cost_trip, 2),
                "serviceTrip": round(maintenance_cost_trip, 2),
                "tyreTrip": round(tyre_cost_trip, 2),
                "insuranceTrip": round(insurance_cost_trip, 2),
                "depreciationTrip": round(depreciation_cost_trip, 2),

                # ─── Per KM ──────────────────────────────────────────
                "fuelCostPerKm": round(fuel_cost_per_km, 2),
                "servicePerKm": round(maintenance_cost_per_km, 2),
                "tyrePerKm": round(tyre_cost_per_km, 2),
                "insurancePerKm": round(insurance_per_km, 2),
                "depreciationPerKm": round(depreciation_per_km, 2),

                # ─── Monthly ─────────────────────────────────────────
                "monthlyFuel": round(monthly_fuel, 2),
                "monthlyService": round(monthly_service, 2),
                "monthlyTyre": round(monthly_tyre, 2),
                "monthlyInsurance": round(monthly_insurance, 2),
                "monthlyDepreciation": round(monthly_depreciation, 2),

                # ─── Annual ──────────────────────────────────────────
                "annualFuel": round(monthly_fuel * 12, 2),
                "annualService": round(monthly_service * 12, 2),
                "annualTyre": round(monthly_tyre * 12, 2),
                "annualInsurance": round(annual_insurance, 2),
                "annualDepreciation": round(monthly_depreciation * 12, 2),

                # ─── Legacy fields ────────────────────────────────────
                "distance": request.distance,
                "cost_per_km": round(total_cost_per_km, 2),
                "fuel_cost": round(fuel_cost_trip, 2),
                "service_cost": round(maintenance_cost_trip, 2),
                "tyre_cost": round(tyre_cost_trip, 2),
                "insurance_cost": round(insurance_cost_trip, 2),
                "depreciation_cost": round(depreciation_cost_trip, 2),
                "purchase_price": round(purchase_price, 2),
                "market_value": round(purchase_price, 2),
                "insurance_value": round(insured_value, 2),
                "current_value": round(remaining_value, 2),
                "resale_value": round(resale_value, 2),
                "fuel_type": fuel_type.capitalize(),
                "fuel_consumption": round(fuel_efficiency, 1),
                "fiveYearData": five_year_data,
                "five_year_total": round(sum(y["total"] for y in five_year_data), 2),

                # ─── New structured response ────────────────────────
                "trip": {
                    "distance": request.distance,
                    "running_cost": round(total_cost_trip, 2),
                    "cost_per_km": round(total_cost_per_km, 2)
                },
                "costs": {
                    "fuel": round(fuel_cost_trip, 2),
                    "service": round(maintenance_cost_trip, 2),
                    "maintenance_and_repairs": round(maintenance_cost_trip, 2),
                    "tyres": round(tyre_cost_trip, 2),
                    "insurance": round(insurance_cost_trip, 2),
                    "depreciation": round(depreciation_cost_trip, 2)
                },
                "per_km": {
                    "fuel": round(fuel_cost_per_km, 2),
                    "service": round(maintenance_cost_per_km, 2),
                    "tyres": round(tyre_cost_per_km, 2),
                    "insurance": round(insurance_per_km, 2),
                    "depreciation": round(depreciation_per_km, 2)
                },
                "monthly": {
                    "fuel": round(monthly_fuel, 2),
                    "service": round(monthly_service, 2),
                    "tyres": round(monthly_tyre, 2),
                    "insurance": round(monthly_insurance, 2),
                    "depreciation": round(monthly_depreciation, 2),
                    "total": round(monthly_fuel + monthly_service + monthly_tyre + monthly_insurance + monthly_depreciation, 2)
                },
                "annual": {
                    "fuel": round(monthly_fuel * 12, 2),
                    "service": round(monthly_service * 12, 2),
                    "tyres": round(monthly_tyre * 12, 2),
                    "insurance": round(annual_insurance, 2),
                    "depreciation": round(monthly_depreciation * 12, 2),
                    "total": round((monthly_fuel + monthly_service + monthly_tyre + monthly_insurance + monthly_depreciation) * 12, 2)
                },
                "projection": {
                    "years": five_year_data,
                    "total_5_year_cost": round(sum(y["total"] for y in five_year_data), 2),
                    "total_5_year_running_cost": round(sum(y["running_cost"] for y in five_year_data), 2)
                },
                "vehicle": {
                    "initial_vehicle_cost": round(purchase_price, 2),
                    "purchase_price": round(purchase_price, 2),
                    "market_value": round(purchase_price, 2),
                    "insurance_value": round(insured_value, 2),
                    "current_value": round(remaining_value, 2),
                    "resale_value": round(resale_value, 2),
                    "depreciation_rate": round(self._get_depreciation_rate(vehicle_age, config["depreciation_rates"]), 3),
                    "fuel_type": fuel_type.capitalize(),
                    "fuel_efficiency": round(fuel_efficiency, 1),
                    "engine_size": round(engine_size, 1),
                    "year": vehicle_year,
                    "age": vehicle_age,
                    "category": variant.get("category_name", ""),
                    "body_type": variant.get("body_type_name", ""),
                    "trim_level": variant.get("trim_level", ""),
                    "power_hp": variant.get("power_hp", 0),
                    "transmission": variant.get("transmission_type_name", ""),
                    "drive_type": variant.get("drive_type_name", "")
                },
                "calculated_at": datetime.utcnow().isoformat(),
                "finance": finance_data,
                "data_sources": config.get("data_sources", {}),
                "cost_benchmarks": {
                    "tyre_class": tyre_class_key,
                    "tyre_tier": tier_key,
                    "tyre_set_cost_kes": round(tyre_set_cost, 2),
                    "tyre_lifespan_km": round(tyre_lifespan, 0),
                    "road_assumption": road_key,
                    "annual_insurance_kes": round(annual_insurance, 2),
                    "insurance_rate": round(insurance_rate, 4),
                    "service_class": service_class_key,
                    "maintenance_estimate_per_km": round(maintenance_rate, 2),
                    "aa_reference": next((row for row in ((benchmarks.get("aa_reference") or {}).get("bands") or []) if float(row.get("engine_cc_min") or 0) <= engine_size_cc <= float(row.get("engine_cc_max") or 0)), None),
                    "aa_comparison_only": True,
                    "source_note": benchmarks.get("source_note", "Planning estimates; confirm current supplier and insurer quotes.")
                },
                "maintenance_schedule": STANDARD_MAINTENANCE_SCHEDULE,
                "maintenance_schedule_note": "Generic preventive-maintenance planning baseline; the manufacturer service booklet takes precedence. Maintenance cost remains an estimate based on configured KES/km assumptions until local make/model parts and labour prices are verified.",
                "assumptions": {
                    "vehicle_cost_category": (category_rate or {}).get("category", category_key),
                    "maintenance_and_repairs_per_km": round(maintenance_rate, 2),
                    "tyre_cost_per_set": round(float(config["tyre_cost_per_set"]), 2),
                    "tyre_lifespan_km": round(float(config["tyre_lifespan_km"]), 0),
                    "insurance_rate": round(float(insurance_rate), 4)
                },
                "options": {
                    "include_insurance": include_insurance,
                    "include_tyres": include_tyres,
                    "include_maintenance": include_maintenance,
                    "include_depreciation": include_depreciation,
                    "financed": financed
                },
                "driving_factors": {
                    "driving_style": driving_style,
                    "trip_type": trip_type,
                    "usage_type": usage_type,
                    "condition": condition,
                    "location": location,
                    "factor": round(driving_factor, 2)
                },
                "depreciation_breakdown": yearly_depreciation_data,
                "total5YearCost": round(sum(y["total"] for y in five_year_data), 2),
                "originalCost": round(purchase_price, 2),
                "ageAdjustedCost": round(remaining_value, 2),
                "remainingValue": round(resale_value, 2),
                "fuelTypeDisplay": fuel_type.capitalize(),
                "fuelConsumption": round(fuel_efficiency, 1),

                # ─── CRSP Data ──────────────────────────────────────
                "crsp": {
                    "found": bool(crsp_record),
                    "price": round(crsp_price, 2) if crsp_price else None,
                    "make": crsp_data.get("make", ""),
                    "model": crsp_data.get("model", ""),
                    "engine_capacity": crsp_data.get("engine_capacity", ""),
                    "fuel": crsp_data.get("fuel", ""),
                    "transmission": crsp_data.get("transmission", ""),
                    "body_type": crsp_data.get("body_type", ""),
                    "crsp_year": crsp_data.get("crsp_year"),
                    "manufacture_year": crsp_data.get("manufacture_year"),
                    "currency": crsp_data.get("currency", "KES"),
                    "price_source": original_price_source
                }
            }

            logger.info(
                f"✅ Running cost calculated: tripTotal={total_cost_trip}, "
                f"costPerKm={total_cost_per_km}, originalPrice={purchase_price} (source: {original_price_source})"
            )
            return response

        except Exception as e:
            logger.exception(f"Running cost calculation failed: {str(e)}")
            raise

    def _calculate_driving_factor(self, driving_style: str, trip_type: str, 
                                  usage_type: str, condition: str, location: str) -> float:
        """Calculate driving factor multiplier based on driving conditions"""
        factor = 1.0
        
        style_factors = {"economical": 0.85, "normal": 1.0, "aggressive": 1.25}
        factor *= style_factors.get(driving_style, 1.0)
        
        trip_factors = {"urban": 1.1, "highway": 0.85, "mixed": 1.0, "offroad": 1.2}
        factor *= trip_factors.get(trip_type, 1.0)
        
        usage_factors = {"private": 1.0, "commercial": 1.1, "fleet": 1.05, "taxi": 1.15}
        factor *= usage_factors.get(usage_type, 1.0)
        
        condition_factors = {"excellent": 0.95, "good": 1.0, "fair": 1.05, "poor": 1.15}
        factor *= condition_factors.get(condition, 1.0)
        
        location_factors = {"urban": 1.05, "suburban": 1.0, "rural": 0.95, "remote": 1.1}
        factor *= location_factors.get(location, 1.0)
        
        return factor

    def _calculate_fuel_efficiency(self, engine_size: float, year: int,
                                   trip_type: str, fuel_type: str) -> float:
        """Calculate fuel efficiency in km/litre (fallback method)"""
        base_efficiency = {
            "petrol": 12.0,
            "diesel": 14.0,
            "electric": 6.0,
            "hybrid": 18.0,
            "gas": 11.0,
            "lpg": 11.0,
            "cng": 10.0
        }

        efficiency = base_efficiency.get(fuel_type, 12.0)
        efficiency -= max(0, (engine_size - 1.5) * 1.5)

        age = datetime.now().year - year
        year_factor = max(0.75, 1 - age * 0.01)
        efficiency *= year_factor

        pattern_factors = {"urban": 0.8, "highway": 1.2, "mixed": 1.0, "offroad": 0.7}
        efficiency *= pattern_factors.get(trip_type, 1.0)

        return max(efficiency, 5.0)

    def _get_depreciation_rate(self, age: int, depreciation_rates: Dict[int, float]) -> float:
        """Get depreciation rate based on age"""
        clamped_age = min(age, 15)
        return depreciation_rates.get(clamped_age, depreciation_rates.get(15, 0.02))

    def _calculate_five_year_data(self, purchase_price: float, request: RunningCostRequest,
                                  fuel_type: str, fuel_price: float,
                                  maintenance_rate: float, tyre_cost_per_km: float,
                                  insurance_rate: float, vehicle_year: int,
                                  engine_size: float,
                                  depreciation_rates: Dict[int, float],
                                  driving_factor: float,
                                  include_insurance: bool,
                                  include_tyres: bool,
                                  include_maintenance: bool,
                                  include_depreciation: bool,
                                  insured_value: float,
                                  insurance_type: str = "comprehensive",
                                  insurance_rules: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
        """Calculate 5-year cost projection"""
        data = []
        current_value = purchase_price
        current_year = datetime.now().year

        for year in range(1, request.years + 1):
            age = (current_year - vehicle_year) + (year - 1)
            annual_mileage = request.annual_mileage

            fuel_efficiency = self._calculate_fuel_efficiency(
                engine_size, vehicle_year + year - 1, request.trip_type, fuel_type
            )

            fuel_cost = (annual_mileage / max(fuel_efficiency, 0.1)) * fuel_price * driving_factor
            service_cost = maintenance_rate * annual_mileage * (1 + (age * 0.03)) * driving_factor
            tyre_cost = tyre_cost_per_km * annual_mileage
            
            # Recalculate insurance on projected value, preserving minimums and levies.
            insurance_rules = insurance_rules or {}
            if insurance_type == "third_party":
                insurance_cost = float(insurance_rules.get("annual_insurance") or 7500.0)
            else:
                basic = max(current_value * max(0.0, float(insurance_rate or 0.045)), float(insurance_rules.get("minimum_premium") or 37500.0))
                insurance_cost = basic * (1 + float(insurance_rules.get("training_levy_rate") or 0) + float(insurance_rules.get("pcf_rate") or 0)) + float(insurance_rules.get("stamp_duty") or 0)
            
            if not include_insurance:
                insurance_cost = 0
            if not include_tyres:
                tyre_cost = 0
            if not include_maintenance:
                service_cost = 0

            dep_rate = self._get_depreciation_rate(age, depreciation_rates)
            depreciation = current_value * dep_rate
            current_value -= depreciation
            
            if not include_depreciation:
                depreciation = 0

            running_cost = fuel_cost + service_cost + tyre_cost + insurance_cost + depreciation
            total = running_cost

            data.append({
                "year": year,
                "fuel": round(fuel_cost, 2),
                "service": round(service_cost, 2),
                "tyres": round(tyre_cost, 2),
                "insurance": round(insurance_cost, 2),
                "depreciation": round(depreciation, 2),
                "running_cost": round(running_cost, 2),
                "total": round(total, 2),
                "value": round(max(current_value, purchase_price * 0.15), 2)
            })

        return data

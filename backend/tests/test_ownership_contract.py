# Ownership package imports its router at package import time. Supply a harmless
# client for that module-level router instance; these tests exercise only the
# pure request/payload and response-normalization contracts.
import app.core.database
app.core.database.get_supabase = lambda: object()

from app.modules.ownership.engine import OwnershipEngine
from app.modules.ownership.schemas import OwnershipCostRequest


def test_ownership_payload_matches_shared_sql_function_contract():
    request = OwnershipCostRequest(
        vehicle_crsp_id=12345,
        distance=180,
        annual_mileage=24000,
        purchase_price=3200000,
        down_payment=640000,
        loan_term_years=4,
        interest_rate=14,
        fuel_price=223.96,
        fuel_type="petrol",
        region="Nairobi",
        insurance_rate=3,
        maintenance_cost_per_km=1.5,
        tyre_cost_per_km=0.8,
        include_depreciation=True,
        include_insurance=True,
        include_maintenance=True,
        include_tyres=True,
        include_inflation=True,
        inflation_rate=2,
        years=5,
        vehicle_type="ice",
        purchase_type="finance",
    )

    payload = OwnershipEngine._build_payload(request)

    assert payload["vehicle_crsp_id"] == 12345
    assert payload["purchase_price"] == 3200000.0
    assert payload["down_payment"] == 640000.0
    assert payload["loan_term_years"] == 4
    assert payload["interest_rate"] == 14.0
    assert payload["fuel_price"] == 223.96
    assert payload["include_inflation"] is True
    assert payload["years"] == 5
    assert payload["purchase_type"] == "finance"
    assert "crsp_id" not in payload


def test_ownership_payload_uses_safe_defaults_for_optional_values():
    request = OwnershipCostRequest(vehicle_crsp_id=99)

    payload = OwnershipEngine._build_payload(request)

    assert payload["vehicle_crsp_id"] == 99
    assert payload["purchase_price"] == 0.0
    assert payload["annual_mileage"] == 20000.0
    assert payload["fuel_price"] == 0.0
    assert payload["years"] == 5
    assert payload["purchase_type"] == "cash"


def test_ownership_result_normalizes_financial_values():
    result = OwnershipEngine._normalize_result({
        "total_cost": "1200000.50",
        "monthly_payment": "45000.25",
        "total_interest": "180000.75",
        "total_depreciation": "250000",
        "yearly_breakdown": [{"year": "1", "total_cost": "300000"}],
    })

    assert result["total_cost"] == 1200000.5
    assert result["monthly_payment"] == 45000.25
    assert result["total_interest"] == 180000.75
    assert result["total_depreciation"] == 250000.0
    assert result["yearly_breakdown"][0]["year"] == 1.0

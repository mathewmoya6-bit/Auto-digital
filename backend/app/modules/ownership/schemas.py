"""
Auto-D Kenya
Ownership / TCO API Schemas

Production request and response models.

Important:
- vehicle_crsp_id is the authoritative vehicle identifier.
- No user_vehicles dependency.
- Numeric inputs are normalized by Pydantic before reaching the engine.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, ConfigDict, field_validator


class OwnershipCostRequest(BaseModel):
    """
    Production request for vehicle ownership / running-cost calculation.
    """

    model_config = ConfigDict(
        extra="ignore",
        str_strip_whitespace=True,
    )

    vehicle_crsp_id: int = Field(
        ...,
        gt=0,
        description="Authoritative vehicle_crsp.crsp_id",
    )

    manufacture_year: Optional[int] = Field(
        default=None,
        ge=1990,
        description="Vehicle manufacture year used by ownership calculations",
    )

    distance: float = Field(
        default=150,
        gt=0,
        description="Trip distance in kilometres",
    )

    annual_mileage: float = Field(
        default=20000,
        gt=0,
        description="Expected annual mileage in kilometres",
    )

    fuel_price: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional fuel price in KES/litre",
    )

    # Inputs shared with the existing calculate_vehicle_ownership(jsonb)
    # SQL function so the API and browser calculator use one calculation engine.
    purchase_price: Optional[float] = Field(default=None, ge=0)
    down_payment: float = Field(default=0, ge=0)
    loan_term_years: int = Field(default=3, ge=0, le=15)
    interest_rate: float = Field(default=0, ge=0, le=100)
    fuel_type: Optional[str] = None
    region: str = "Nairobi"
    insurance_rate: float = Field(default=3, ge=0, le=100)
    maintenance_cost_per_km: float = Field(default=1.5, ge=0)
    tyre_cost_per_km: float = Field(default=0.8, ge=0)
    include_inflation: bool = True
    inflation_rate: float = Field(default=2.0, ge=0, le=100)
    years: int = Field(default=5, ge=1, le=20)
    vehicle_type: str = "ice"
    purchase_type: str = "cash"

    trip_type: str = Field(
        default="mixed",
        description="urban, highway, mixed or offroad",
    )

    driving_style: str = Field(
        default="normal",
        description="eco, normal or aggressive",
    )

    include_insurance: bool = True
    include_maintenance: bool = True
    include_tyres: bool = True
    include_depreciation: bool = True

    @field_validator("manufacture_year", mode="before")
    @classmethod
    def validate_manufacture_year(cls, value: Any) -> Optional[int]:
        if value is None or value == "":
            return None
        try:
            year = int(value)
        except (TypeError, ValueError):
            raise ValueError("manufacture_year must be a four-digit year")
        from datetime import datetime
        current_year = datetime.now().year
        if year < 1990 or year > current_year:
            raise ValueError(f"manufacture_year must be between 1990 and {current_year}")
        return year

    @field_validator("vehicle_crsp_id", mode="before")
    @classmethod
    def validate_vehicle_crsp_id(cls, value: Any) -> int:
        if value is None or value == "":
            raise ValueError("vehicle_crsp_id is required")

        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ValueError("vehicle_crsp_id must be an integer")

        if value <= 0:
            raise ValueError("vehicle_crsp_id must be greater than zero")

        return value

    @field_validator(
        "distance",
        "annual_mileage",
        "fuel_price",
        mode="before",
    )
    @classmethod
    def normalize_numeric(cls, value: Any) -> Optional[float]:
        """
        Prevent the production error:

        unsupported operand type(s) for /: 'str' and 'int'
        """

        if value is None or value == "":
            return None

        if isinstance(value, str):
            value = value.replace(",", "").strip()

        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid numeric value: {value}")

    @field_validator("distance")
    @classmethod
    def validate_distance(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("distance must be greater than zero")
        return value

    @field_validator("annual_mileage")
    @classmethod
    def validate_annual_mileage(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("annual_mileage must be greater than zero")
        return value

    @field_validator("fuel_price")
    @classmethod
    def validate_fuel_price(cls, value: Optional[float]) -> Optional[float]:
        if value is not None and value < 0:
            raise ValueError("fuel_price cannot be negative")
        return value

    @field_validator("trip_type", "driving_style")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        return value.lower().strip()


class OwnershipCostResponse(BaseModel):
    """
    Flexible production response.

    The database calculation function returns JSONB and may evolve
    without requiring a breaking response-schema deployment.
    """

    success: bool
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class HealthResponse(BaseModel):
    status: str

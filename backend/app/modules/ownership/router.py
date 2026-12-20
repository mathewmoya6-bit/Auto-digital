"""
Auto-D Kenya
Ownership API Router

Paid ownership calculations are authenticated and enforced server-side.
Each active ownership entitlement produces one saved report and is consumed
atomically by the database after a successful calculation.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.database import get_supabase
from app.core.dependencies import get_current_user
from app.modules.mpesa.service import MpesaService
from app.modules.ownership.engine import OwnershipEngine
from app.modules.ownership.schemas import OwnershipCostRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ownership", tags=["Ownership"])
engine = OwnershipEngine()


async def _require_ownership_access(user_id: str) -> Dict[str, Any]:
    """Return the registered ownership service and verify a paid session."""
    payments = MpesaService()
    service = await payments.get_service_by_code("ownership")
    if not service:
        raise HTTPException(status_code=503, detail="Ownership service is not available")

    # Reconcile confirmed Safaricom payments before denying access. This
    # prevents a paid customer from being asked to pay again if the callback
    # was delayed but the payment is already confirmed in the payments table.
    access = await payments.reconcile_service_access(
        user_id=user_id,
        service_code="ownership",
    )
    if not access.get("has_access"):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="A paid Ownership Cost Report session is required.",
        )
    return service


@router.post("/calculate", status_code=status.HTTP_200_OK)
async def calculate_ownership(
    request: OwnershipCostRequest,
    current_user: dict = Depends(get_current_user),
):
    """Calculate, save and consume exactly one paid ownership session."""
    service = await _require_ownership_access(current_user["id"])

    try:
        result = await engine.calculate(request)
        if result.get("success") is False:
            error = result.get("error", "Vehicle ownership calculation failed")
            if "not found" in error.lower():
                raise HTTPException(status_code=404, detail=error)
            raise HTTPException(status_code=422, detail=error)

        vehicle_name = " ".join(
            str(result.get(key) or "").strip()
            for key in ("make", "model", "trim_level")
            if str(result.get(key) or "").strip()
        ) or f"Vehicle CRSP {request.vehicle_crsp_id}"
        title = f"Ownership Cost Report — {vehicle_name}"
        report_content = {
            "report_version": "ownership-1.0",
            "request": request.model_dump(mode="json"),
            "result": result,
        }

        saved = (
            get_supabase()
            .rpc(
                "save_ownership_report_and_consume_session",
                {
                    "p_user_id": current_user["id"],
                    "p_service_id": service["id"],
                    "p_title": title,
                    "p_content": report_content,
                },
            )
            .execute()
        )
        saved_data = saved.data
        if isinstance(saved_data, list):
            saved_data = saved_data[0] if saved_data else None
        if not isinstance(saved_data, dict) or not saved_data.get("saved"):
            raise HTTPException(
                status_code=409,
                detail="The report could not be finalized. Your paid session has not been confirmed as consumed.",
            )

        return {
            "success": True,
            "report_id": saved_data["report_id"],
            "report_title": title,
            "session_consumed": True,
            "result": result,
            "created_at": result.get("calculated_at"),
        }

    except HTTPException:
        raise
    except Exception:
        logger.exception("Ownership calculation/report finalization failed")
        raise HTTPException(
            status_code=500,
            detail="Ownership calculation could not be completed. Please contact support before making another payment.",
        )


@router.get("/reports")
async def list_ownership_reports(
    current_user: dict = Depends(get_current_user),
):
    """List only the signed-in customer's saved ownership reports."""
    try:
        result = (
            get_supabase()
            .table("reports")
            .select("id,title,report_type,status,created_at,payment_id")
            .eq("user_id", current_user["id"])
            .eq("service_id", "ownership")
            .eq("report_type", "ownership_cost")
            .order("created_at", desc=True)
            .limit(50)
            .execute()
        )
        reports = result.data or []
        return {"reports": reports, "count": len(reports)}
    except Exception:
        logger.exception("Unable to retrieve ownership report history")
        raise HTTPException(status_code=500, detail="Unable to retrieve saved reports")


@router.get("/reports/{report_id}")
async def get_ownership_report(
    report_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Retrieve a complete saved report owned by the signed-in customer."""
    try:
        result = (
            get_supabase()
            .table("reports")
            .select("id,user_id,title,report_type,status,content,created_at,payment_id")
            .eq("id", report_id)
            .eq("user_id", current_user["id"])
            .eq("service_id", "ownership")
            .eq("report_type", "ownership_cost")
            .maybe_single()
            .execute()
        )
        if not result or not result.data:
            raise HTTPException(status_code=404, detail="Saved ownership report not found")
        return {"report": result.data}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unable to retrieve ownership report %s", report_id)
        raise HTTPException(status_code=500, detail="Unable to retrieve saved report")


@router.get("/health")
async def ownership_health():
    return {
        "status": "ok",
        "module": "ownership",
        "calculation_source": "calculate_vehicle_ownership(jsonb)",
        "payment_enforcement": "server-side",
        "report_storage": "reports",
        "vehicle_source": "vehicle_crsp",
    }

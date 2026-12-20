# app/modules/mpesa/router.py
# ================================================================
# Auto-D Kenya - M-Pesa API Router
# ================================================================

import logging
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    status,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.config import settings
from app.core.dependencies import (
    get_current_user,
    get_current_user_optional,
)
from app.core.exceptions import (
    AppException,
    NotFoundException,
    ValidationException,
)
from app.core.security import mask_sensitive

from app.modules.mpesa.schemas import (
    AvailableServicesResponse,
    MpesaPaymentRequest,
    MpesaPaymentResponse,
    PaymentHistoryResponse,
    PaymentStatusResponse,
    ServiceAccessResponse,
    UserServicesResponse,
    create_payment_response,
    create_service_access_response,
)

from app.modules.mpesa.service import MpesaService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["M-Pesa"])


# ================================================================
# Singleton Service
# ================================================================

_mpesa_service = MpesaService()


def get_mpesa_service() -> MpesaService:
    return _mpesa_service


# ================================================================
# Simple Rate Limiter
# ================================================================

_rate_buckets: dict[str, deque] = defaultdict(deque)


def rate_limit(
    key: str,
    max_requests: int = 5,
    window: int = 60,
):
    now = time.monotonic()
    bucket = _rate_buckets[key]

    while bucket and now - bucket[0] > window:
        bucket.popleft()

    if len(bucket) >= max_requests:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests.",
        )

    bucket.append(now)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# ================================================================
# Response Models
# ================================================================

class ServiceDetailResponse(BaseModel):
    id: int
    code: Optional[str] = None
    name: Optional[str] = None
    price: Optional[float] = None
    currency: Optional[str] = "KES"
    description: Optional[str] = None
    icon: Optional[str] = None
    has_access: Optional[bool] = False


# ================================================================
# Exception Converter
# ================================================================

def api_error(exc: Exception):
    """Convert domain exceptions to HTTP exceptions."""

    if isinstance(exc, ValidationException):
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )

    if isinstance(exc, NotFoundException):
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        )

    if isinstance(exc, AppException):
        raise HTTPException(
            status_code=exc.status_code,
            detail=str(exc),
        )

    logger.exception(exc)

    raise HTTPException(
        status_code=500,
        detail="Internal server error",
    )


# ================================================================
# STK PUSH
# ================================================================

@router.post(
    "/mpesa/stkpush",
    response_model=MpesaPaymentResponse,
)
async def stk_push(
    request: MpesaPaymentRequest,
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Initiate an STK Push payment.

    Requires authentication.
    """
    rate_limit(f"stk:{current_user['id']}")

    try:
        logger.info(
            f"STK Push | "
            f"user={current_user['id']} "
            f"service={request.service_id} "
            f"phone=***{request.phone[-4:]}"
        )

        result = await mpesa_service.initiate_payment(
            phone=request.phone,
            service_id=request.service_id,
            description=request.description,
            user_id=current_user["id"],
            amount=request.amount,
        )

        return create_payment_response(
            checkout_request_id=result["checkout_request_id"],
            message=result.get(
                "customer_message",
                "STK Push sent successfully.",
            ),
            status=result.get(
                "status",
                "pending",
            ),
        )

    except Exception as exc:
        api_error(exc)


# ================================================================
# Public STK Push
# ================================================================

@router.post(
    "/mpesa/stkpush-public",
    response_model=MpesaPaymentResponse,
)
async def stk_push_public(
    request: MpesaPaymentRequest,
    http_request: Request,
    x_api_key: Optional[str] = Header(default=None),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Initiate an STK Push payment without authentication.

    Requires valid API key.
    """
    if (
        settings.PUBLIC_API_KEY
        and x_api_key != settings.PUBLIC_API_KEY
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid API key",
        )

    rate_limit(f"public:{client_ip(http_request)}")

    try:
        result = await mpesa_service.initiate_payment(
            phone=request.phone,
            service_id=request.service_id,
            description=request.description,
            user_id=request.user_id,
            amount=request.amount,
        )

        return create_payment_response(
            checkout_request_id=result["checkout_request_id"],
            message=result.get(
                "customer_message",
                "STK Push sent successfully.",
            ),
            status=result.get(
                "status",
                "pending",
            ),
        )

    except Exception as exc:
        api_error(exc)


# ================================================================
# Payment Status
# ================================================================

@router.get(
    "/mpesa/status/{checkout_request_id}",
    response_model=PaymentStatusResponse,
)
async def payment_status(
    checkout_request_id: str,
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Check the status of a payment.
    """
    try:
        return await mpesa_service.get_payment_status(
            checkout_request_id,
            current_user["id"],
        )

    except Exception as exc:
        api_error(exc)


# ================================================================
# CALLBACK (authenticated callback token)
# ================================================================

@router.post("/mpesa/callback")
async def mpesa_callback(
    request: Request,
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Safaricom callback endpoint.

    Receives payment confirmation from M-Pesa.
    """
    configured_secret = settings.MPESA_CALLBACK_SECRET
    supplied_secret = request.query_params.get("callback_token", "")
    if not configured_secret or not supplied_secret or not secrets.compare_digest(supplied_secret, configured_secret):
        logger.warning("Rejected M-Pesa callback with invalid callback token")
        return JSONResponse(status_code=403, content={"ResultCode": 1, "ResultDesc": "Forbidden"})

    try:
        body = await request.json()
    except Exception:
        logger.warning("Invalid callback JSON payload")
        return JSONResponse(status_code=400, content={"ResultCode": 1, "ResultDesc": "Invalid callback payload"})

    body_section = body.get("Body") if isinstance(body, dict) else None
    callback = body_section.get("stkCallback") if isinstance(body_section, dict) else None

    if callback is None or not isinstance(callback, dict):
        logger.warning("Missing or malformed stkCallback")
        return JSONResponse(status_code=400, content={"ResultCode": 1, "ResultDesc": "Invalid callback payload"})

    try:
        metadata = {}
        for item in callback.get("CallbackMetadata", {}).get("Item", []):
            if not isinstance(item, dict):
                continue
            name = item.get("Name")
            if name:
                metadata[name] = item.get("Value")

        checkout_id = callback.get("CheckoutRequestID")
        result_code = callback.get("ResultCode")
        if not checkout_id or result_code is None:
            logger.error("Callback missing CheckoutRequestID or ResultCode")
            return JSONResponse(status_code=400, content={"ResultCode": 1, "ResultDesc": "Invalid callback payload"})

        # A successful STK callback must carry the transaction details needed
        # to verify the payment against the pending server-created record.
        if str(result_code) == "0" and not all([
            metadata.get("MpesaReceiptNumber"),
            metadata.get("Amount") is not None,
            metadata.get("PhoneNumber"),
        ]):
            logger.error("Successful callback missing receipt, amount or phone metadata")
            return JSONResponse(status_code=400, content={"ResultCode": 1, "ResultDesc": "Incomplete payment metadata"})

        logger.info(
            "Processing callback %s",
            mask_sensitive(checkout_id),
        )

        outcome = await mpesa_service.handle_callback(
            checkout_request_id=checkout_id,
            result_code=str(result_code),
            result_desc=callback.get("ResultDesc", ""),
            receipt=metadata.get("MpesaReceiptNumber"),
            amount=metadata.get("Amount"),
            phone=str(metadata.get("PhoneNumber")) if metadata.get("PhoneNumber") else None,
            transaction_date=str(metadata.get("TransactionDate")) if metadata.get("TransactionDate") else None,
            callback_payload=body,
        )
        if outcome.get("status") in ("rejected", "not_found"):
            logger.error("Callback not applied: %s", outcome)
            return JSONResponse(status_code=400, content={"ResultCode": 1, "ResultDesc": "Callback could not be applied"})

    except Exception:
        logger.exception("Callback processing failed")
        # Non-2xx makes the failed callback visible and permits provider-side
        # retry where supported. Status polling also reconciles by CheckoutRequestID.
        return JSONResponse(status_code=500, content={"ResultCode": 1, "ResultDesc": "Callback processing failed"})

    return JSONResponse(status_code=200, content={"ResultCode": 0, "ResultDesc": "Accepted"})


# ================================================================
# SERVICE ACCESS
# ================================================================

@router.get(
    "/mpesa/check-access/{service_id}",
    response_model=ServiceAccessResponse,
)
async def check_service_access(
    service_id: int,
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Check if the current user has access to a service.
    """
    try:
        result = await mpesa_service.check_service_access_by_id(
            user_id=current_user["id"],
            service_id=service_id,
        )

        return create_service_access_response(
            has_access=result["has_access"],
            status=result["status"],
            expires_at=result.get("expires_at"),
            message=result.get("message"),
        )

    except Exception as exc:
        api_error(exc)


# ================================================================
# USER SERVICES
# ================================================================

@router.get(
    "/mpesa/user/services",
    response_model=UserServicesResponse,
)
async def get_user_services(
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Get all services the user has access to.
    """
    try:
        services = await mpesa_service.get_user_services(
            current_user["id"]
        )

        return {
            "services": services,
        }

    except Exception as exc:
        api_error(exc)


@router.get("/mpesa/user/services-list")
async def get_user_services_list(
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Get all available services with access status for the current user.
    """
    try:
        # Reconcile delayed callbacks before the dashboard displays paid
        # services. These checks are idempotent and do not initiate payments.
        for service_code in ("ownership", "mileage", "valuation"):
            try:
                await mpesa_service.reconcile_service_access(
                    user_id=current_user["id"],
                    service_code=service_code,
                )
            except NotFoundException:
                # A module may not be enabled in a given deployment.
                continue

        user_services = await mpesa_service.get_user_services(
            current_user["id"]
        )

        services = await mpesa_service.get_available_services()

        results = []

        for service in services:
            code = service.get("code")

            results.append(
                {
                    "id": service.get("id"),
                    "code": code,
                    "name": service.get("name"),
                    "price": service.get("price"),
                    "currency": service.get(
                        "currency",
                        "KES",
                    ),
                    "description": service.get("description"),
                    "icon": service.get("icon"),
                    "has_access": user_services.get(
                        code,
                        False,
                    ),
                }
            )

        return {
            "services": results,
        }

    except Exception as exc:
        api_error(exc)


# ================================================================
# PAYMENT HISTORY
# ================================================================

@router.get(
    "/mpesa/payments",
    response_model=PaymentHistoryResponse,
)
async def get_payments(
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Get the current user's payment history.
    """
    try:
        payments = await mpesa_service.get_user_payments(
            current_user["id"]
        )

        return {
            "payments": payments,
        }

    except Exception as exc:
        api_error(exc)


# ================================================================
# AVAILABLE SERVICES
# ================================================================

@router.get(
    "/mpesa/services",
    response_model=AvailableServicesResponse,
)
async def get_services(
    current_user: Optional[dict] = Depends(get_current_user_optional),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Get all available services.

    If authenticated, includes access status for the current user.
    """
    try:
        services = await mpesa_service.get_available_services()

        if current_user:
            user_services = await mpesa_service.get_user_services(
                current_user["id"]
            )

            for service in services:
                code = service.get("code")
                service["has_access"] = user_services.get(
                    code,
                    False,
                )

        return {
            "services": services,
        }

    except Exception as exc:
        api_error(exc)


# ================================================================
# SERVICE DETAILS
# ================================================================

@router.get(
    "/mpesa/services/{service_id}",
    response_model=ServiceDetailResponse,
)
async def get_service(
    service_id: int,
    current_user: Optional[dict] = Depends(get_current_user_optional),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Get details for a specific service.

    If authenticated, includes access status for the current user.
    """
    try:
        services = await mpesa_service.get_available_services()

        service = next(
            (
                s
                for s in services
                if s.get("id") == service_id
            ),
            None,
        )

        if service is None:
            raise NotFoundException(
                f"Service {service_id} not found."
            )

        if current_user:
            user_services = await mpesa_service.get_user_services(
                current_user["id"]
            )

            service["has_access"] = user_services.get(
                service.get("code"),
                False,
            )

        return service

    except Exception as exc:
        api_error(exc)


# ================================================================
# HEALTH CHECK
# ================================================================

@router.get("/mpesa/health")
async def health(
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """
    Health check for the M-Pesa module.

    Checks database connectivity and STK Push service availability.
    """
    status_data = {
        "status": "healthy",
        "service": "mpesa",
        "version": "2.0",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": {
            "database": False,
            "stk_push": False,
        },
    }

    # Database check
    try:
        mpesa_service.supabase.table("services") \
            .select("id") \
            .limit(1) \
            .execute()

        status_data["checks"]["database"] = True

    except Exception as exc:
        logger.exception(exc)
        status_data["status"] = "degraded"

    # STK Push check
    try:
        if mpesa_service.stk_push:
            status_data["checks"]["stk_push"] = True

    except Exception:
        status_data["status"] = "degraded"

    if (
        not status_data["checks"]["database"]
        and
        not status_data["checks"]["stk_push"]
    ):
        status_data["status"] = "unhealthy"

    return status_data


# ================================================================
# WEBHOOK TEST
# ================================================================

@router.post("/mpesa/webhook-test")
async def webhook_test(request: Request):
    """
    Debug endpoint for testing webhooks.

    Enabled only in DEBUG mode.
    """
    if not settings.DEBUG:
        raise HTTPException(
            status_code=404,
            detail="Not Found",
        )

    try:
        payload = await request.json()

        logger.info("Webhook test payload received.")

        return {
            "success": True,
            "timestamp": datetime.now(
                timezone.utc
            ).isoformat(),
            "payload": payload,
        }

    except Exception as exc:
        logger.exception(exc)

        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "message": str(exc),
            },
        )


# ================================================================
# ROOT
# ================================================================

@router.get("/mpesa")
async def mpesa_root():
    """
    Root endpoint for the M-Pesa module.
    """
    return {
        "service": "Auto-D Kenya M-Pesa API",
        "status": "running",
        "version": "2.0",
    }

# ================================================================
# Single-calculation service session endpoints
# ================================================================

class ServiceSessionRequest(BaseModel):
    service: str


class CompleteCalculationRequest(BaseModel):
    service: str
    calculation: dict


@router.get("/payments/unlock-status")
async def payment_unlock_status(
    service: str,
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """Check whether the signed-in user has an active paid service session."""
    access = await mpesa_service.reconcile_service_access(
        user_id=current_user["id"],
        service_code=service,
    )
    unlocked = bool(access.get("has_access"))
    return {
        "unlocked": unlocked,
        "is_unlocked": unlocked,
        "credits": 1 if unlocked else 0,
        "sessions_remaining": 1 if unlocked else 0,
        "status": access.get("status"),
        "expires_at": access.get("expires_at"),
    }


@router.post("/payments/consume-session")
async def consume_payment_session(
    request: ServiceSessionRequest,
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """Consume one active service entitlement after a successful calculation."""
    service = await mpesa_service.get_service_by_code(request.service)
    if not service:
        raise HTTPException(status_code=404, detail="Paid service not found")

    access = await mpesa_service.check_service_access_by_id(
        user_id=current_user["id"],
        service_id=service["id"],
    )
    if not access.get("has_access"):
        raise HTTPException(status_code=409, detail="No active paid session to consume")

    # Instant Vehicle Valuation now consumes its entitlement inside the same
    # database transaction that calculates and saves the report. Older browser
    # builds still call this endpoint first, so acknowledge that call without
    # spending the session prematurely.
    if str(service.get("code", "")).strip().lower() == "valuation":
        return {
            "consumed": False,
            "deferred": True,
            "status": "active",
            "service": "valuation",
            "message": "The valuation session is consumed when its report is saved.",
        }

    now = datetime.now(timezone.utc).isoformat()
    result = (
        mpesa_service.supabase.table("user_services")
        .update({"status": mpesa_service.ACCESS_EXPIRED, "expires_at": now, "updated_at": now})
        .eq("user_id", current_user["id"])
        .eq("service_id", service["id"])
        .eq("status", mpesa_service.ACCESS_ACTIVE)
        .execute()
    )
    if not result.data:
        raise HTTPException(status_code=409, detail="Paid session was already consumed")

    return {"consumed": True, "status": "expired", "service": request.service}

 
@router.get("/payments/mileage-report/latest")
async def get_latest_mileage_report(
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """Return the latest saved mileage report for this account, including after logout/login."""
    result = (
        mpesa_service.supabase.table("running_cost_calculations")
        .select("id,user_id,engine_capacity_id,annual_mileage,fuel_price_per_liter,crsp_kes,total_cost_per_km,annual_cost,monthly_cost,recommended_rate_per_km,calculated_at,report_data")
        .eq("user_id", current_user["id"])
        .order("calculated_at", desc=True)
        .limit(1)
        .execute()
    )
    rows = result.data or []
    if not rows:
        return {"report": None, "vehicle": None}

    report = rows[0]
    vehicle_result = (
        mpesa_service.supabase.table("vehicle_crsp")
        .select("crsp_id,make,model,trim_level,engine_capacity,engine_capacity_cc,fuel,transmission,body_type,crsp_kes")
        .eq("crsp_id", report["engine_capacity_id"])
        .maybe_single()
        .execute()
    )
    return {"report": report, "vehicle": vehicle_result.data if vehicle_result else None}


@router.get("/payments/mileage-reports")
async def get_mileage_report_history(
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """Return the signed-in customer's own saved mileage reports, newest first."""
    result = (
        mpesa_service.supabase.table("running_cost_calculations")
        .select("id,user_id,engine_capacity_id,annual_mileage,fuel_price_per_liter,crsp_kes,total_cost_per_km,annual_cost,monthly_cost,recommended_rate_per_km,calculated_at,report_data")
        .eq("user_id", current_user["id"])
        .order("calculated_at", desc=True)
        .limit(50)
        .execute()
    )
    reports = result.data or []
    history = []
    for report in reports:
        vehicle_result = (
            mpesa_service.supabase.table("vehicle_crsp")
            .select("crsp_id,make,model,trim_level,engine_capacity,engine_capacity_cc,fuel,transmission,body_type,crsp_kes")
            .eq("crsp_id", report["engine_capacity_id"])
            .maybe_single()
            .execute()
        )
        history.append({
            "report": report,
            "vehicle": vehicle_result.data if vehicle_result else None,
        })
    return {"reports": history, "count": len(history)}


@router.post("/payments/complete-calculation")
async def complete_paid_calculation(
    request: CompleteCalculationRequest,
    current_user: dict = Depends(get_current_user),
    mpesa_service: MpesaService = Depends(get_mpesa_service),
):
    """Atomically save exactly one mileage report and consume its paid session."""
    if request.service != "mileage":
        raise HTTPException(status_code=400, detail="Unsupported paid calculation service")

    calculation = dict(request.calculation or {})
    if not calculation.get("engine_capacity_id"):
        raise HTTPException(status_code=422, detail="A selected vehicle engine is required")
    calculation.pop("user_id", None)
    report_data = calculation.get("report_data")
    if not isinstance(report_data, dict) or not isinstance(report_data.get("result"), dict) or not isinstance(report_data.get("variant"), dict):
        raise HTTPException(status_code=422, detail="The complete report details are required before consuming this payment.")

    try:
        result = mpesa_service.supabase.rpc(
            "complete_paid_mileage_calculation",
            {
                "p_user_id": current_user["id"],
                "p_service_code": request.service,
                "p_calculation": calculation,
            },
        ).execute()
        data = result.data
        if isinstance(data, list) and data:
            data = data[0]
        if not isinstance(data, dict) or data.get("consumed") is not True or not data.get("calculation_id"):
            raise HTTPException(status_code=409, detail="The paid session could not be finalized. Do not pay again; contact support.")
        return {
            "consumed": True,
            "saved": True,
            "calculation_id": data["calculation_id"],
            "service": request.service,
            "message": "One report saved and the paid calculation session used.",
        }
    except HTTPException:
        raise
    except Exception as exc:
        message = str(exc).lower()
        if "no active paid session" in message or "already been used" in message:
            raise HTTPException(status_code=409, detail="This payment has already been used for one calculation.")
        logger.exception("Unable to atomically save and consume paid mileage session")
        raise HTTPException(status_code=500, detail="Could not finalize the report. Contact support before paying again.")


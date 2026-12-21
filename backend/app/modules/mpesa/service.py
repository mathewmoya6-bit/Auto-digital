# app/modules/mpesa/service.py
# ================================================================
# Auto-D Kenya - M-Pesa Service
# ================================================================

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Union

from supabase import Client

from app.core.config import settings
from app.core.database import get_supabase
from app.core.exceptions import (
    AppException,
    NotFoundException,
    ValidationException,
)
from app.core.security import mask_sensitive
from app.modules.mpesa.stk_push import StkPushService
from app.modules.mpesa.repository import MpesaRepository

logger = logging.getLogger(__name__)


class MpesaService:
    """M-Pesa payment service orchestrator."""

    # Status constants
    STATUS_PENDING = "pending"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    
    # Access constants
    ACCESS_ACTIVE = "active"
    ACCESS_EXPIRED = "expired"
    ACCESS_INACTIVE = "inactive"
    
    DEFAULT_ACCESS_DAYS = 365

    def __init__(self):
        """Initialize the M-Pesa service."""
        # Use singleton Supabase client from database module
        self.supabase: Client = get_supabase()
        self.stk_push = StkPushService() if settings.mpesa_configured else None
        self.repository = MpesaRepository()
        self._services_cache = None
        self._cache_time = None
        self._cache_ttl = 300  # 5 minutes

    # ================================================================
    # HELPERS
    # ================================================================

    async def _get_service_active_column(self) -> str:
        """
        Get the active column name for services.
        """
        return "active"

    # ================================================================
    # SERVICE LOOKUP
    # ================================================================

    async def _get_service(
        self,
        service_id: Union[int, str],
    ) -> Dict[str, Any]:
        """
        Retrieve an active service by numeric ID or service code.

        Raises:
            NotFoundException
            ValidationException
        """

        active_column = await self._get_service_active_column()

        query = (
            self.supabase
            .table("services")
            .select("*")
            .eq(active_column, True)
        )

        if isinstance(service_id, int):
            query = query.eq("id", service_id)

        elif isinstance(service_id, str):

            if service_id.isdigit():
                query = query.eq("id", int(service_id))
            else:
                query = query.eq("code", service_id.lower())

        response = query.maybe_single().execute()

        if not response or not response.data:
            raise NotFoundException(
                f"Service '{service_id}' not found."
            )

        service = response.data

        price = float(service.get("price") or 0)

        if price <= 0:
            raise ValidationException(
                f"Invalid service price for '{service.get('name')}'."
            )

        return service

    async def get_service_by_id(
        self,
        service_id: int,
    ) -> Optional[Dict[str, Any]]:
        """
        Return service by numeric ID.
        """

        try:
            return await self._get_service(service_id)
        except Exception:
            return None

    async def get_service_by_code(
        self,
        service_code: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Return service by code.
        """

        try:
            normalized_code = (service_code or "").strip().lower()
            # Backward compatibility for the legacy Instant Value page key.
            if normalized_code in {"instant_value", "instant-value", "instant value"}:
                normalized_code = "valuation"
            return await self._get_service(normalized_code)
        except Exception:
            return None

    # ================================================================
    # PAYMENT INITIATION
    # ================================================================

    async def initiate_payment(
        self,
        phone: str,
        service_id: Union[int, str],
        description: Optional[str] = None,
        user_id: Optional[str] = None,
        amount: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Initiate an M-Pesa STK Push.

        The amount supplied by the client is ignored.
        Billing always uses the price stored in the services table.
        """

        service = await self._get_service(service_id)

        db_amount = float(service["price"])

        if amount is not None and amount != db_amount:
            logger.warning(
                "Ignoring client amount %.2f. Using database price %.2f.",
                amount,
                db_amount,
            )

        description = description or service["name"]

        logger.info(
            "Initiating payment | user=%s service=%s amount=%s phone=%s",
            user_id,
            service["code"],
            db_amount,
            mask_sensitive(phone),
        )

        # Create payment record
        payment_data = {
            "user_id": user_id,
            "service_id": service["id"],
            "amount": db_amount,
            "currency": service.get("currency", "KES"),
            "status": self.STATUS_PENDING,
            "description": description,
            "phone": phone,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        try:
            # Insert payment record (synchronous)
            payment_result = (
                self.supabase
                .table("payments")
                .insert(payment_data)
                .execute()
            )

            if not payment_result.data:
                raise AppException("Failed to create payment record")

            payment = payment_result.data[0]
            payment_id = payment.get("id")

            # Initiate STK Push (asynchronous)
            if not self.stk_push:
                raise AppException("M-Pesa service is not configured")

            response = await self.stk_push.initiate_push(
                phone=phone,
                amount=db_amount,
                description=description,
                user_id=user_id,
                service_id=service["id"],
            )

            if not response:
                raise AppException("STK Push returned no response.")

            checkout_request_id = response.get("checkout_request_id")

            if not checkout_request_id:
                raise AppException(
                    response.get(
                        "error",
                        "CheckoutRequestID missing.",
                    )
                )

            # Update payment with checkout request ID (synchronous)
            (
                self.supabase
                .table("payments")
                .update({
                    "checkout_request_id": checkout_request_id,
                    "mpesa_response": response,
                })
                .eq("id", payment_id)
                .execute()
            )

            logger.info(
                "STK Push sent successfully | checkout=%s",
                mask_sensitive(checkout_request_id),
            )

            return {
                "success": True,
                "checkout_request_id": checkout_request_id,
                "payment_id": payment_id,
                "merchant_request_id": response.get(
                    "merchant_request_id"
                ),
                "customer_message": response.get(
                    "customer_message",
                    "STK Push sent successfully.",
                ),
                "status": response.get(
                    "status",
                    self.STATUS_PENDING,
                ),
                "response_code": response.get(
                    "response_code"
                ),
                "response_description": response.get(
                    "response_description"
                ),
            }

        except Exception as e:
            logger.error(f"Payment initiation failed: {e}")
            raise AppException(f"Payment initiation failed: {str(e)}")

    # ================================================================
    # PAYMENT STATUS
    # ================================================================

    async def get_payment_status(
        self,
        checkout_request_id: str,
        user_id: str,
    ) -> Dict[str, Any]:
        """
        Get payment status for a user.
        """

        payment = await self.repository.get_payment_by_checkout_id(
            checkout_request_id
        )

        if not payment:
            raise NotFoundException("Payment not found.")

        if payment.get("user_id") != user_id:
            raise NotFoundException("Payment not found.")

        # Query pending payments and previously "completed" payments that
        # still lack a receipt/unlock. A successful STK query must go through
        # the same callback handler as Safaricom callbacks so the entitlement
        # is created as well as the payment row being updated.
        needs_reconciliation = (
            payment.get("status") == self.STATUS_PENDING
            or (
                payment.get("status") == self.STATUS_COMPLETED
                and (
                    not payment.get("mpesa_receipt")
                    and not payment.get("mpesa_receipt_number")
                    or payment.get("unlock_status") != "completed"
                )
            )
        )
        if needs_reconciliation and self.stk_push:
            try:
                stk_status = await self.stk_push.query_payment(
                    checkout_request_id
                )
                result_code = str(stk_status.get("result_code", "2001"))
                queried_status = stk_status.get("status")

                if queried_status == self.STATUS_COMPLETED and result_code == "0":
                    # Daraja STK Query is an authenticated provider response
                    # bound to this server-created CheckoutRequestID. A
                    # ResultCode of 0 confirms that request succeeded even
                    # though Query omits callback receipt/amount/phone fields.
                    # Use only the immutable server-side requested amount and
                    # phone; never invent a receipt. A later callback fills it.
                    await self.handle_callback(
                        checkout_request_id=checkout_request_id,
                        result_code=result_code,
                        result_desc=stk_status.get("result_desc", "Safaricom confirmed payment"),
                        receipt=stk_status.get("receipt"),
                        amount=stk_status.get("amount") if stk_status.get("amount") is not None else payment.get("amount"),
                        phone=stk_status.get("phone") or payment.get("phone"),
                        transaction_date=stk_status.get("transaction_date"),
                        callback_payload={"source": "safaricom_stk_query", "response": stk_status},
                    )
                elif queried_status in ("failed", "cancelled"):
                    await self.repository.update_payment_from_callback(
                        checkout_request_id=checkout_request_id,
                        result_code=result_code,
                        result_desc=stk_status.get("result_desc", "Safaricom payment query result"),
                        callback_payload={"source": "safaricom_stk_query", "response": stk_status},
                    )

                payment = await self.repository.get_payment_by_checkout_id(
                    checkout_request_id
                ) or payment

            except Exception as e:
                logger.exception("Failed to reconcile STK payment status: %s", e)

        return {
            "checkout_request_id": checkout_request_id,
            "status": payment.get("status"),
            "amount": payment.get("amount"),
            "phone": payment.get("phone"),
            "receipt": payment.get("mpesa_receipt") or payment.get("mpesa_receipt_number"),
            "created_at": payment.get("created_at"),
            "updated_at": payment.get("updated_at"),
        }

    # ================================================================
    # USER SERVICE LOOKUP
    # ================================================================

    async def _get_user_service(
        self,
        user_id: str,
        service_id: int,
    ) -> Optional[Dict[str, Any]]:

        try:
            result = (
                self.supabase
                .table("user_services")
                .select("*")
                .eq("user_id", user_id)
                .eq("service_id", service_id)
                .maybe_single()
                .execute()
            )

            return result.data if result else None

        except Exception:
            logger.exception(
                "Unable to load user service."
            )
            return None

    # ================================================================
    # MANUAL CONFIRMATION
    # ================================================================

    async def confirm_payment(
        self,
        checkout_request_id: str,
        user_id: str,
    ) -> Dict[str, Any]:

        payment = await self.repository.get_payment_by_checkout_id(
            checkout_request_id
        )

        if not payment:
            raise NotFoundException("Payment not found.")

        if payment.get("user_id") != user_id:
            raise NotFoundException("Payment not found.")

        if payment.get("status") != self.STATUS_COMPLETED:
            raise AppException(
                f"Payment status is '{payment.get('status')}'.",
                status_code=409,
            )

        existing = await self._get_user_service(
            payment["user_id"],
            payment["service_id"],
        )

        if existing and existing.get("status") == self.ACCESS_ACTIVE:
            return {
                "status": self.STATUS_COMPLETED,
                "message": "Service already active.",
            }

        await self._unlock_service_atomic(
            user_id=payment["user_id"],
            service_id=payment["service_id"],
            payment_id=payment.get("id"),
            expected_amount=payment.get("amount"),
        )

        return {
            "status": self.STATUS_COMPLETED,
            "message": "Service unlocked.",
        }

    # ================================================================
    # ATOMIC SERVICE UNLOCK
    # ================================================================

    def _unlock_service_atomic_sync(
        self,
        supabase,
        user_id: str,
        service_id: int,
        payment_id: Optional[str] = None,
        expires_at: Optional[str] = None,
    ) -> Dict[str, Any]:

        now = datetime.now(timezone.utc)

        expiry = expires_at or (
            now + timedelta(days=self.DEFAULT_ACCESS_DAYS)
        ).isoformat()

        row = {
            "user_id": user_id,
            "service_id": service_id,
            "status": self.ACCESS_ACTIVE,
            "expires_at": expiry,
            "updated_at": now.isoformat(),
            "purchased_at": now.isoformat(),
        }

        # user_services has no payment_id column in the production schema.
        # The payment remains auditable in public.payments; do not send an
        # unsupported field in this entitlement upsert.

        result = (
            supabase
            .table("user_services")
            .upsert(
                row,
                on_conflict="user_id,service_id",
            )
            .execute()
        )

        if result and result.data:
            return result.data[0]

        return row

    async def _unlock_service_atomic(
        self,
        user_id: str,
        service_id: int,
        payment_id: Optional[str] = None,
        callback_amount: Optional[float] = None,
        expected_amount: Optional[float] = None,
        expires_at: Optional[str] = None,
    ) -> None:

        if (
            callback_amount is not None
            and expected_amount is not None
        ):

            callback_value = Decimal(
                str(callback_amount)
            ).quantize(
                Decimal("0.01")
            )

            expected_value = Decimal(
                str(expected_amount)
            ).quantize(
                Decimal("0.01")
            )

            if callback_value != expected_value:
                raise ValidationException(
                    "Callback amount does not match payment amount."
                )

        loop = asyncio.get_running_loop()

        await loop.run_in_executor(
            None,
            self._unlock_service_atomic_sync,
            self.supabase,
            user_id,
            service_id,
            payment_id,
            expires_at,
        )

        logger.info(
            "Service unlocked | user=%s service=%s",
            user_id,
            service_id,
        )

    async def unlock_service(
        self,
        user_id: str,
        service_id: int,
        payment_id: Optional[str] = None,
        callback_amount: Optional[float] = None,
        expected_amount: Optional[float] = None,
        expires_at: Optional[str] = None,
    ) -> None:

        await self._unlock_service_atomic(
            user_id=user_id,
            service_id=service_id,
            payment_id=payment_id,
            callback_amount=callback_amount,
            expected_amount=expected_amount,
            expires_at=expires_at,
        )

    # ================================================================
    # CALLBACK PROCESSING
    # ================================================================

    async def handle_callback(
        self,
        checkout_request_id: str,
        result_code: str,
        result_desc: str,
        receipt: Optional[str] = None,
        amount: Optional[float] = None,
        phone: Optional[str] = None,
        transaction_date: Optional[str] = None,
        callback_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Process Safaricom callback.

        This is the ONLY place where purchased services
        are unlocked.
        """

        payment = await self.repository.get_payment_by_checkout_id(
            checkout_request_id
        )

        if not payment:
            logger.warning(
                "Unknown checkout request %s",
                checkout_request_id,
            )
            return {
                "status": "not_found",
                "message": "Payment not found.",
            }

        # --------------------------------------------------------
        # On-site valuation payments settle the valuation, not user_services
        # --------------------------------------------------------

        if payment.get("onsite_valuation_id"):
            return await self._handle_onsite_callback(
                payment,
                checkout_request_id,
                result_code,
                result_desc,
                receipt,
                amount,
                phone,
                transaction_date,
                callback_payload,
            )

        # A successful result is not sufficient to grant access. Both the
        # callback and status-poll reconciliation paths must have the
        # Safaricom receipt, amount and phone before any entitlement is issued.
        # Safaricom's STK Query response does not include PhoneNumber.
        # For a query result, the checkout ID is already bound to the
        # server-created payment and its stored phone; require provider
        # receipt + amount and validate the amount below. Webhook callbacks
        # still require the callback phone metadata.
        reconciliation_source = (callback_payload or {}).get("source")
        query_reconciliation = reconciliation_source in {
            "safaricom_stk_query",
            "stored_safaricom_query_reconciliation",
        }
        if query_reconciliation:
            # Provider-authenticated query is tied to the stored checkout ID.
            # Query omits transaction metadata; fall back only to the amount
            # and phone persisted before the STK request was sent.
            if amount is None:
                amount = payment.get("amount")
            if not phone:
                phone = payment.get("phone")

        if str(result_code) == "0" and (
            amount is None or not phone or (not receipt and not query_reconciliation)
        ):
            logger.error(
                "Rejecting successful payment without verifiable provider details | checkout=%s",
                mask_sensitive(checkout_request_id),
            )
            return {
                "status": "rejected",
                "message": "Successful payment confirmation is missing required verification data.",
            }

        # --------------------------------------------------------
        # Validate phone
        # --------------------------------------------------------

        if phone and payment.get("phone"):
            callback_phone = self._normalize_phone(phone)
            stored_phone = self._normalize_phone(
                payment["phone"]
            )

            if callback_phone != stored_phone:
                logger.error(
                    "Phone mismatch callback=%s stored=%s",
                    mask_sensitive(callback_phone),
                    mask_sensitive(stored_phone),
                )

                return {
                    "status": "rejected",
                    "message": "Phone mismatch.",
                }

        # --------------------------------------------------------
        # Validate amount
        # --------------------------------------------------------

        if amount is not None:
            callback_amount = Decimal(
                str(amount)
            ).quantize(
                Decimal("0.01")
            )

            expected_amount = Decimal(
                str(payment["amount"])
            ).quantize(
                Decimal("0.01")
            )

            if callback_amount != expected_amount:
                logger.error(
                    "Amount mismatch callback=%s expected=%s",
                    callback_amount,
                    expected_amount,
                )

                return {
                    "status": "rejected",
                    "message": "Amount mismatch.",
                }

        # --------------------------------------------------------
        # Update payment
        # --------------------------------------------------------

        updated = await self.repository.update_payment_from_callback(
            checkout_request_id=checkout_request_id,
            result_code=result_code,
            result_desc=result_desc,
            receipt=receipt,
            amount=amount,
            phone=phone,
            transaction_date=transaction_date,
            callback_payload=callback_payload,
        )

        if updated is None or isinstance(updated, bool):
            updated = await self.repository.get_payment_by_checkout_id(
                checkout_request_id
            )

        if updated is None:
            raise AppException(
                "Unable to reload payment."
            )

        # --------------------------------------------------------
        # Unlock purchased service
        # --------------------------------------------------------

        if (
            str(result_code) == "0"
            and updated.get("status") == self.STATUS_COMPLETED
        ):

            # Check effective access (including expiry), not only the stored
            # status. A row can still say "active" after its expires_at has
            # passed; in that case a confirmed payment must renew the session.
            access = await self.check_service_access_by_id(
                updated["user_id"],
                updated["service_id"],
            )

            if not access.get("has_access"):
                await self.unlock_service(
                    user_id=updated["user_id"],
                    service_id=updated["service_id"],
                    payment_id=updated.get("id"),
                    callback_amount=amount,
                    expected_amount=updated["amount"],
                )

            # Always acknowledge this specific confirmed payment. Previously
            # this update was inside the "no active row" branch, leaving valid
            # completed payments stuck at unlock_status=pending whenever an
            # earlier entitlement row was already active.
            self.supabase.table("payments").update({
                "unlock_status": "completed",
                "unlocked_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", updated["id"]).execute()

            logger.info(
                "Confirmed payment reconciled and service access verified | checkout=%s access_was_active=%s",
                mask_sensitive(checkout_request_id),
                access.get("has_access"),
            )

        return {
            "status": "updated",
            "payment": updated,
        }

    async def _handle_onsite_callback(
        self,
        payment: Dict[str, Any],
        checkout_request_id: str,
        result_code: str,
        result_desc: str,
        receipt: Optional[str],
        amount: Optional[float],
        phone: Optional[str],
        transaction_date: Optional[str],
        callback_payload: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Mark an on-site valuation paid (cash client paid by STK Push)."""

        outcome = "failed"

        if str(result_code) == "0" and receipt:
            res = self.supabase.rpc(
                "onsite_settle_payment",
                {
                    "p_valuation": payment["onsite_valuation_id"],
                    "p_receipt": receipt,
                    "p_amount": float(amount or 0),
                    "p_phone": str(phone) if phone else None,
                },
            ).execute()
            outcome = res.data if res else "unknown"

            if outcome not in ("paid", "already_paid"):
                logger.error(
                    "Onsite settle %s for payment %s (receipt %s)",
                    outcome,
                    checkout_request_id,
                    receipt,
                )

        try:
            await self.repository.update_payment_from_callback(
                checkout_request_id=checkout_request_id,
                result_code=result_code,
                result_desc=result_desc,
                receipt=receipt,
                amount=amount,
                phone=phone,
                transaction_date=transaction_date,
                callback_payload=callback_payload,
            )
        except Exception:
            logger.exception("Could not update onsite payment row")

        return {"status": "updated", "onsite": outcome}

    def _normalize_phone(self, phone: str) -> str:
        """Normalize phone number for comparison."""
        if not phone:
            return ""
        cleaned = ''.join(filter(str.isdigit, phone))
        if cleaned.startswith('0'):
            cleaned = '254' + cleaned[1:]
        elif cleaned.startswith('7'):
            cleaned = '254' + cleaned
        elif not cleaned.startswith('254'):
            cleaned = '254' + cleaned
        return cleaned

    # ================================================================
    # SERVICE ACCESS
    # ================================================================

    async def reconcile_service_access(
        self,
        user_id: str,
        service_code: str,
    ) -> Dict[str, Any]:
        """Reconcile recent pending/confirmed STK payments before reporting locked access."""
        service = await self.get_service_by_code(service_code)
        if not service:
            return {"has_access": False, "status": "service_not_found"}

        access = await self.check_service_access_by_id(user_id, service["id"])
        if access.get("has_access"):
            return access

        # Restore an unused verified payment if its single active entitlement
        # was consumed/expired while another completed payment remains unused.
        # This preserves one payment = one report across multiple purchases.
        completed_unspent = (
            self.supabase.table("payments")
            .select("id,amount,service_id,mpesa_receipt,mpesa_receipt_number,created_at")
            .eq("user_id", user_id)
            .eq("service_id", service["id"])
            .eq("status", self.STATUS_COMPLETED)
            .eq("result_code", "0")
            .eq("unlock_status", "completed")
            .order("created_at", desc=True)
            .limit(10)
            .execute()
        )
        for payment in completed_unspent.data or []:
            receipt = payment.get("mpesa_receipt") or payment.get("mpesa_receipt_number")
            if not receipt:
                continue
            used = (
                self.supabase.table("reports")
                .select("id")
                .eq("payment_id", payment["id"])
                .limit(1)
                .execute()
            )
            if used.data:
                continue
            try:
                await self.unlock_service(
                    user_id=user_id,
                    service_id=service["id"],
                    payment_id=payment["id"],
                    callback_amount=float(payment.get("amount") or 0),
                    expected_amount=float(payment.get("amount") or 0),
                )
                access = await self.check_service_access_by_id(user_id, service["id"])
                if access.get("has_access"):
                    return access
            except Exception:
                logger.exception("Unused completed valuation payment could not restore access for payment %s", payment.get("id"))

        # First reconcile already-confirmed successful payments that have
        # not yet produced an entitlement. Keep this separate from pending
        # STK requests: a burst of abandoned prompts must never push a real,
        # paid transaction outside the five-row recovery window.
        confirmed = (
            self.supabase.table("payments")
            .select("id,checkout_request_id,status,result_code,result_desc,amount,paid_amount,paid_phone,phone,transaction_date,callback_payload,unlock_status,mpesa_receipt,mpesa_receipt_number,created_at")
            .eq("user_id", user_id)
            .eq("service_id", service["id"])
            .eq("status", self.STATUS_COMPLETED)
            .eq("result_code", "0")
            .eq("unlock_status", "pending")
            .order("created_at", desc=True)
            .limit(10)
            .execute()
        )
        for payment in confirmed.data or []:
            checkout_id = payment.get("checkout_request_id")
            if not checkout_id:
                continue

            # Recover only from a stored Safaricom callback containing a
            # real receipt and amount. STK Query ResultCode alone, or a
            # legacy MANUAL placeholder, is not transaction proof.
            payload = payment.get("callback_payload") or {}
            callback = ((payload.get("Body") or {}).get("stkCallback") or {}) if isinstance(payload, dict) else {}
            items = ((callback.get("CallbackMetadata") or {}).get("Item") or []) if isinstance(callback, dict) else []
            metadata = {
                item.get("Name"): item.get("Value")
                for item in items
                if isinstance(item, dict) and item.get("Name")
            }
            receipt = payment.get("mpesa_receipt") or payment.get("mpesa_receipt_number") or metadata.get("MpesaReceiptNumber")
            paid_amount = payment.get("paid_amount")
            if paid_amount is None:
                paid_amount = metadata.get("Amount")
            query_confirmed = (
                isinstance(payload, dict)
                and payload.get("source") == "safaricom_stk_query"
                and str(payment.get("result_code")) == "0"
            )
            if paid_amount is None and query_confirmed:
                paid_amount = payment.get("amount")
            if receipt and str(receipt).startswith("MANUAL-"):
                continue
            if not receipt and not query_confirmed:
                # Older releases marked some query-success rows completed
                # without retaining the provider query source. Re-query
                # Safaricom before restoring access; never trust the old
                # local status by itself.
                try:
                    await self.get_payment_status(checkout_id, user_id)
                    access = await self.check_service_access_by_id(user_id, service["id"])
                    if access.get("has_access"):
                        return access
                except Exception:
                    logger.exception("Legacy completed payment provider re-query failed for payment %s", payment.get("id"))
                continue
            if paid_amount is None:
                continue

            callback_phone = payment.get("paid_phone") or metadata.get("PhoneNumber") or payment.get("phone")
            callback_date = payment.get("transaction_date") or metadata.get("TransactionDate")
            try:
                await self.handle_callback(
                    checkout_request_id=checkout_id,
                    result_code="0",
                    result_desc=payment.get(
                        "result_desc",
                        "Previously confirmed M-Pesa callback reconciled",
                    ),
                    receipt=receipt,
                    amount=paid_amount,
                    phone=str(callback_phone) if callback_phone else None,
                    transaction_date=str(callback_date) if callback_date else None,
                    callback_payload={
                        "source": (
                            "stored_safaricom_callback_reconciliation"
                            if receipt
                            else "stored_safaricom_query_reconciliation"
                        ),
                        "payment_id": payment.get("id"),
                    },
                )
                access = await self.check_service_access_by_id(user_id, service["id"])
                if access.get("has_access"):
                    return access
            except Exception:
                logger.exception("Confirmed payment reconciliation failed for payment %s", payment.get("id"))

        # Only after confirmed payments are handled should recent pending STK
        # prompts be queried with Safaricom. Limit pending prompts independently.
        # Query Safaricom only when the STK client is configured. Already
        # confirmed payments above must always be reconciled, even if STK
        # initiation/query configuration is temporarily unavailable.
        if self.stk_push:
            pending = (
                self.supabase.table("payments")
                .select("id,checkout_request_id,status,result_code,result_desc,amount,unlock_status,mpesa_receipt,mpesa_receipt_number,created_at")
                .eq("user_id", user_id)
                .eq("service_id", service["id"])
                .eq("status", self.STATUS_PENDING)
                .order("created_at", desc=True)
                .limit(5)
                .execute()
            )
            for payment in pending.data or []:
                checkout_id = payment.get("checkout_request_id")
                if not checkout_id:
                    continue
                try:
                    await self.get_payment_status(checkout_id, user_id)
                    access = await self.check_service_access_by_id(user_id, service["id"])
                    if access.get("has_access"):
                        return access
                except Exception:
                    logger.exception("Pending payment reconciliation failed for payment %s", payment.get("id"))

        return await self.check_service_access_by_id(user_id, service["id"])

    async def check_service_access(
        self,
        user_id: str,
        service_code: str,
    ) -> Dict[str, Any]:

        return await self.reconcile_service_access(user_id, service_code)

    async def check_service_access_by_id(
        self,
        user_id: str,
        service_id: int,
    ) -> Dict[str, Any]:

        result = (
            self.supabase
            .table("user_services")
            .select("*")
            .eq("user_id", user_id)
            .eq("service_id", service_id)
            .maybe_single()
            .execute()
        )

        return self._evaluate_service_access(
            result.data if result else None
        )

    def _evaluate_service_access(
        self,
        access_record: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:

        if not access_record:
            return {
                "has_access": False,
                "status": "no_access",
                "message": "No access to this service",
            }

        status = access_record.get("status")
        expires_at = access_record.get("expires_at")

        # Check if expired
        if expires_at:
            try:
                expires = datetime.fromisoformat(
                    expires_at.replace("Z", "+00:00")
                )
                if expires < datetime.now(timezone.utc):
                    return {
                        "has_access": False,
                        "status": "expired",
                        "expires_at": expires_at,
                        "message": "Access has expired",
                    }
            except Exception:
                pass

        is_active = status == self.ACCESS_ACTIVE

        return {
            "has_access": is_active,
            "status": status or "unknown",
            "expires_at": expires_at,
            "message": "Access granted" if is_active else "Access inactive",
        }

    # ================================================================
    # USER SERVICES
    # ================================================================

    async def get_user_services(
        self,
        user_id: str,
    ) -> Dict[str, bool]:

        services = {}

        response = (
            self.supabase
            .table("user_services")
            .select(
                "status,expires_at,services(code)"
            )
            .eq("user_id", user_id)
            .execute()
        )

        now = datetime.now(timezone.utc)

        if response.data:
            for row in response.data:
                service = row.get("services") or {}
                code = service.get("code")

                if not code:
                    continue

                active = row.get("status") == self.ACCESS_ACTIVE
                expires = row.get("expires_at")

                if expires:
                    try:
                        expiry = datetime.fromisoformat(
                            expires.replace("Z", "+00:00")
                        )
                        active = active and expiry > now
                    except Exception:
                        pass

                services[code] = active

        return services

    async def get_user_payments(
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:

        return await self.repository.get_user_payments(
            user_id
        )

    # ================================================================
    # AVAILABLE SERVICES
    # ================================================================

    async def get_available_services(
        self,
    ) -> List[Dict[str, Any]]:

        active = await self._get_service_active_column()

        # Check cache
        if self._services_cache and self._cache_time:
            if (datetime.now(timezone.utc) - self._cache_time).seconds < self._cache_ttl:
                return self._services_cache

        try:
            response = (
                self.supabase
                .table("services")
                .select("*")
                .eq(active, True)
                .order("display_order")
                .execute()
            )
        except Exception:
            response = (
                self.supabase
                .table("services")
                .select("*")
                .eq(active, True)
                .order("id")
                .execute()
            )

        services = response.data or []

        # Update cache
        self._services_cache = services
        self._cache_time = datetime.now(timezone.utc)

        return services

    # ================================================================
    # CLEANUP
    # ================================================================

    async def cleanup_stale_payments(
        self,
    ) -> int:

        if self.stk_push:
            return await self.stk_push.cleanup_stale_payments()
        return 0

    # ================================================================
    # HEALTH CHECK
    # ================================================================

    async def health_check(self) -> Dict[str, Any]:
        """
        Perform a health check.
        """

        status = {
            "database": False,
            "stk_push": False,
        }

        # Check database
        try:
            self.supabase.table("services") \
                .select("id") \
                .limit(1) \
                .execute()
            status["database"] = True
        except Exception:
            pass

        # Check STK Push
        if self.stk_push:
            try:
                status["stk_push"] = True
            except Exception:
                pass

        overall = "healthy" if status["database"] and status["stk_push"] else "unhealthy"

        return {
            "status": overall,
            "checks": status,
        }

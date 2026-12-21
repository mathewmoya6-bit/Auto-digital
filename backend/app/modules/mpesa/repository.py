# app/modules/mpesa/repository.py
# ================================================================
# Auto-D Kenya - M-Pesa Repository
# ================================================================

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.core.database import get_supabase

logger = logging.getLogger(__name__)


class MpesaRepository:
    """Database operations for M-Pesa payments."""

    @property
    def supabase(self):
        client = get_supabase()
        if client is None:
            raise RuntimeError("Supabase client is not initialized")
        return client

    # ============================================================
    # Payments
    # ============================================================

    async def get_payment_by_checkout_id(
        self,
        checkout_request_id: str,
    ) -> Optional[Dict[str, Any]]:

        result = (
            self.supabase
            .table("payments")
            .select("*")
            .eq("checkout_request_id", checkout_request_id)
            .maybe_single()
            .execute()
        )

        return result.data if result else None

    async def get_payment_by_id(
        self,
        payment_id: str,
    ) -> Optional[Dict[str, Any]]:

        result = (
            self.supabase
            .table("payments")
            .select("*")
            .eq("id", payment_id)
            .maybe_single()
            .execute()
        )

        return result.data if result else None

    async def update_payment_from_callback(
        self,
        checkout_request_id: str,
        result_code: str,
        result_desc: str,
        receipt: Optional[str] = None,
        amount: Optional[float] = None,
        phone: Optional[str] = None,
        transaction_date: Optional[str] = None,
        callback_payload: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:

        now = datetime.now(timezone.utc).isoformat()

        update = {
            "result_code": str(result_code),
            "result_desc": result_desc,
            "updated_at": now,
            "callback_payload": callback_payload,
        }

        # --------------------------------------------------------
        # SUCCESS / FAILURE
        # --------------------------------------------------------

        if str(result_code) == "0":
            update["status"] = "completed"
            update["completed_at"] = now
        elif str(result_code) == "1032":
            update["status"] = "cancelled"
            update["unlock_status"] = "cancelled"
        else:
            update["status"] = "failed"
            update["unlock_status"] = "failed"

        # --------------------------------------------------------
        # OPTIONAL FIELDS
        # --------------------------------------------------------

        if receipt:
            # Production payments schema uses mpesa_receipt and
            # mpesa_receipt_number; receipt_number is not a valid column.
            update["mpesa_receipt"] = receipt
            update["mpesa_receipt_number"] = receipt
        elif (
            (callback_payload or {}).get("source") == "safaricom_stk_query"
        ):
            # A verified STK Query does not return a receipt. Remove only a
            # legacy MANUAL placeholder; never erase a genuine receipt already
            # recorded from a Safaricom callback.
            existing = await self.get_payment_by_checkout_id(checkout_request_id)
            old_receipt = (
                (existing or {}).get("mpesa_receipt")
                or (existing or {}).get("mpesa_receipt_number")
            )
            if old_receipt and str(old_receipt).startswith("MANUAL-"):
                update["mpesa_receipt"] = None
                update["mpesa_receipt_number"] = None

        if amount is not None:
            update["paid_amount"] = amount

        if phone:
            update["paid_phone"] = phone

        if transaction_date:
            # Safaricom STK callbacks send TransactionDate as YYYYMMDDHHMMSS
            # (Kenya local time), while payments.transaction_date is a
            # PostgreSQL timestamptz column. Normalize before writing.
            raw_transaction_date = str(transaction_date).strip()
            try:
                if raw_transaction_date.isdigit() and len(raw_transaction_date) == 14:
                    kenya_tz = timezone(timedelta(hours=3))
                    parsed_transaction_date = datetime.strptime(
                        raw_transaction_date, "%Y%m%d%H%M%S"
                    ).replace(tzinfo=kenya_tz)
                    update["transaction_date"] = parsed_transaction_date.astimezone(
                        timezone.utc
                    ).isoformat()
                else:
                    parsed_transaction_date = datetime.fromisoformat(
                        raw_transaction_date.replace("Z", "+00:00")
                    )
                    if parsed_transaction_date.tzinfo is None:
                        parsed_transaction_date = parsed_transaction_date.replace(
                            tzinfo=timezone.utc
                        )
                    update["transaction_date"] = parsed_transaction_date.astimezone(
                        timezone.utc
                    ).isoformat()
            except (TypeError, ValueError):
                logger.exception("Invalid Safaricom transaction date; rejecting callback update")
                raise ValueError("Invalid M-Pesa transaction date")

        # Callback payloads contain customer phone and transaction data.
        # Keep operational logs to non-sensitive payment state only.
        logger.info(
            "Updating payment checkout=%s status=%s result_code=%s receipt_present=%s amount_present=%s",
            checkout_request_id,
            update.get("status"),
            update.get("result_code"),
            bool(update.get("mpesa_receipt")),
            update.get("paid_amount") is not None,
        )

        # supabase-py update builders return a SyncFilterRequestBuilder;
        # unlike select builders, they do not support chaining .select()
        # after .eq(). Execute the update, then read the row separately.
        result = (
            self.supabase
            .table("payments")
            .update(update)
            .eq("checkout_request_id", checkout_request_id)
            .execute()
        )

        logger.info("Payment update executed for %s", checkout_request_id)

        return await self.get_payment_by_checkout_id(checkout_request_id)

    async def update_payment_status(
        self,
        checkout_request_id: str,
        status: str,
    ) -> Optional[Dict[str, Any]]:

        self.supabase.table("payments").update({
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("checkout_request_id", checkout_request_id).execute()

        return await self.get_payment_by_checkout_id(checkout_request_id)

    async def get_user_payments(
        self,
        user_id: str,
    ) -> List[Dict[str, Any]]:

        result = (
            self.supabase
            .table("payments")
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .execute()
        )

        return result.data or []

    # ============================================================
    # Reports
    # ============================================================

    async def link_report(
        self,
        payment_id: str,
        report_id: str,
    ) -> None:

        (
            self.supabase
            .table("reports")
            .update({"payment_id": payment_id})
            .eq("id", report_id)
            .execute()
        )

    # ============================================================
    # Cleanup
    # ============================================================

    async def get_pending_payments(self) -> List[Dict[str, Any]]:

        result = (
            self.supabase
            .table("payments")
            .select("*")
            .eq("status", "pending")
            .execute()
        )

        return result.data or []

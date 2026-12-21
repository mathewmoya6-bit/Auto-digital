"""Admin-only KRA CRSP source monitoring and controlled workbook staging."""
from __future__ import annotations

import hashlib
import io
import logging
import re
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from openpyxl import load_workbook

from app.core.database import get_supabase
from app.core.dependencies import get_admin_user

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/crsp", tags=["Admin - CRSP"])

KRA_SOURCE_URL = "https://kra.go.ke/images/publications/New-CRSP---July-2025.xlsx"
KRA_NOTICE_URL = "https://www.kra.go.ke/news-center/public-notices/2223-current-retail-selling-price-crsp-for-used-motor-vehicles"
CURRENT_EFFECTIVE_DATE = date(2025, 7, 1)

ALIASES = {
    "make": {"make", "manufacturer", "brand"},
    "model": {"model", "vehicle model"},
    "trim": {"trim", "variant", "grade", "model variant", "version"},
    "year": {"year", "manufacture year", "model year"},
    "engine": {"engine cc", "engine capacity", "engine capacity cc", "cc", "capacity"},
    "fuel": {"fuel", "fuel type"},
    "transmission": {"transmission", "gearbox"},
    "body": {"body", "body type", "vehicle body"},
    "seats": {"seats", "seating capacity", "passenger capacity"},
    "drive": {"drive", "drive configuration", "drivetrain"},
    "price": {"crsp", "crsp kes", "current retail selling price", "retail selling price", "price kes", "price"},
}

def norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").strip().lower()).strip()

def as_number(value: Any):
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^0-9.]", "", str(value))
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None

def parse_workbook(content: bytes) -> list[dict[str, Any]]:
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    records: list[dict[str, Any]] = []
    try:
        for ws in wb.worksheets:
            rows = ws.iter_rows(values_only=True)
            header_map = None
            header_row = 0
            for row_num, row in enumerate(rows, start=1):
                normalized = [norm(v) for v in row]
                mapping = {}
                for field, names in ALIASES.items():
                    matches = [i for i, val in enumerate(normalized) if val in names]
                    if matches:
                        mapping[field] = matches[0]
                if {"make", "model", "price"}.issubset(mapping):
                    header_map, header_row = mapping, row_num
                    break
            if not header_map:
                continue
            for row_num, row in enumerate(ws.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
                def get(field):
                    idx = header_map.get(field)
                    return row[idx] if idx is not None and idx < len(row) else None
                make, model, price = get("make"), get("model"), as_number(get("price"))
                if not make and not model and not price:
                    continue
                records.append({
                    "source_row_number": len(records) + 1,
                    "raw_payload": {str(i): (str(v) if v is not None else None) for i, v in enumerate(row) if v is not None},
                    "make": str(make).strip() if make is not None else None,
                    "model": str(model).strip() if model is not None else None,
                    "trim_level": str(get("trim")).strip() if get("trim") is not None else None,
                    "manufacture_year": int(as_number(get("year"))) if as_number(get("year")) else None,
                    "engine_capacity_cc": as_number(get("engine")),
                    "fuel": str(get("fuel")).strip() if get("fuel") is not None else None,
                    "transmission": str(get("transmission")).strip() if get("transmission") is not None else None,
                    "crsp_kes": price,
                    "body_type": str(get("body")).strip() if get("body") is not None else None,
                    "seating_capacity": int(as_number(get("seats"))) if as_number(get("seats")) else None,
                    "drive_config": str(get("drive")).strip() if get("drive") is not None else None,
                })
        if not records:
            raise ValueError("No worksheet contained the required Make, Model and CRSP/Price columns.")
        return records
    finally:
        wb.close()

def match_catalogue(sb, make: str | None, model: str | None):
    if not make or not model:
        return None, None
    mk = sb.table("vehicle_makes").select("id,make,normalized_name").eq("active", True).execute().data or []
    make_key = norm(make)
    make_rows = [x for x in mk if norm(x.get("make")) == make_key or norm(x.get("normalized_name")) == make_key]
    if len(make_rows) != 1:
        return None, None
    make_id = make_rows[0]["id"]
    models = sb.table("vehicle_models").select("id,name,normalized_name").eq("active", True).eq("make_id", make_id).execute().data or []
    model_key = norm(model)
    model_rows = [x for x in models if norm(x.get("name")) == model_key or norm(x.get("normalized_name")) == model_key]
    if len(model_rows) != 1:
        return make_id, None
    return make_id, model_rows[0]["id"]

async def stage_content(content: bytes, filename: str, source_url: str, published_on: date | None, effective_from: date | None, admin: dict):
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(413, "CRSP workbook exceeds the 25 MB limit.")
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(415, "Only .xlsx CRSP workbooks are accepted.")
    checksum = hashlib.sha256(content).hexdigest()
    sb = get_supabase()
    existing = sb.table("crsp_imports").select("id,status").eq("source_checksum", checksum).eq("source_name", "Kenya Revenue Authority").limit(1).execute().data or []
    if existing:
        return {"duplicate": True, "import": existing[0]}
    try:
        rows = parse_workbook(content)
    except Exception as exc:
        raise HTTPException(422, f"Could not parse KRA workbook: {exc}")
    batch = sb.table("crsp_imports").insert({
        "source_name": "Kenya Revenue Authority",
        "source_url": source_url,
        "source_version": filename,
        "source_published_on": published_on.isoformat() if published_on else None,
        "effective_from": (effective_from or CURRENT_EFFECTIVE_DATE).isoformat(),
        "source_checksum": checksum,
        "source_content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "status": "VALIDATING",
        "total_rows": len(rows),
        "imported_by": str(admin.get("id") or admin.get("email") or "admin"),
    }).execute().data[0]
    import_id = batch["id"]
    valid = rejected = 0
    payloads = []
    for item in rows:
        errors = []
        if not item["make"]: errors.append("Missing make")
        if not item["model"]: errors.append("Missing model")
        if not item["crsp_kes"] or item["crsp_kes"] <= 0: errors.append("Missing or invalid CRSP price")
        if item["manufacture_year"] and not (1950 <= item["manufacture_year"] <= date.today().year + 1):
            errors.append("Manufacture year outside accepted range")
        make_id, model_id = match_catalogue(sb, item["make"], item["model"])
        if not make_id: errors.append("Make not matched exactly to active catalogue")
        elif not model_id: errors.append("Model not matched exactly to active catalogue")
        status = "VALID" if not errors else "NEEDS_REVIEW" if make_id and item["crsp_kes"] else "REJECTED"
        valid += status == "VALID"
        rejected += status == "REJECTED"
        payloads.append({
            "import_id": import_id,
            "source_row_number": item["source_row_number"],
            "raw_payload": item["raw_payload"],
            "make": item["make"], "model": item["model"], "trim_level": item["trim_level"],
            "manufacture_year": item["manufacture_year"], "engine_capacity_cc": item["engine_capacity_cc"],
            "fuel": item["fuel"], "transmission": item["transmission"], "crsp_kes": item["crsp_kes"],
            "catalogue_make_id": make_id, "catalogue_model_id": model_id,
            "validation_status": status, "validation_errors": errors,
        })
    for start in range(0, len(payloads), 400):
        sb.table("crsp_import_rows").insert(payloads[start:start+400]).execute()
    summary = {
        "parser": "header-alias-detection-v1",
        "worksheets_processed": True,
        "exact_catalogue_matching_only": True,
        "valid_rows": valid,
        "needs_review_rows": sum(1 for x in payloads if x["validation_status"] == "NEEDS_REVIEW"),
        "rejected_rows": rejected,
        "activation_policy": "manual approval required; live CRSP not changed by import",
    }
    sb.table("crsp_imports").update({
        "status": "VALIDATED" if valid else "STAGED",
        "valid_rows": valid,
        "rejected_rows": rejected,
        "validation_summary": summary,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", import_id).execute()
    return {"duplicate": False, "import": {"id": import_id, "status": "VALIDATED" if valid else "STAGED",
        "total_rows": len(rows), "valid_rows": valid, "rejected_rows": rejected,
        "needs_review_rows": summary["needs_review_rows"], "checksum": checksum, "summary": summary}}

@router.post("/check-source")
async def check_kra_source(admin: dict = Depends(get_admin_user)):
    """Fetch the currently published KRA workbook and stage it for review."""
    try:
        async with httpx.AsyncClient(timeout=90, follow_redirects=True, headers={"User-Agent": "Auto-D-Kenya-CRSP-Monitor/1.0"}) as client:
            response = await client.get(KRA_SOURCE_URL)
            response.raise_for_status()
    except Exception as exc:
        raise HTTPException(502, f"KRA workbook download failed; no live data changed: {exc}")
    content = response.content
    if not content.startswith(b"PK"):
        raise HTTPException(422, "KRA response was not a valid XLSX file; no import was created.")
    return await stage_content(content, "New-CRSP-July-2025.xlsx", KRA_SOURCE_URL, date(2025, 5, 30), CURRENT_EFFECTIVE_DATE, admin)

@router.post("/upload")
async def upload_kra_workbook(file: UploadFile = File(...), admin: dict = Depends(get_admin_user)):
    """Admin fallback when KRA blocks automated download; source remains KRA official URL."""
    content = await file.read()
    return await stage_content(content, file.filename or "kra-crsp.xlsx", KRA_SOURCE_URL, date(2025, 5, 30), CURRENT_EFFECTIVE_DATE, admin)

@router.get("/imports")
async def list_imports(admin: dict = Depends(get_admin_user)):
    rows = get_supabase().table("crsp_imports").select("*").order("imported_at", desc=True).limit(50).execute().data or []
    return {"items": rows, "count": len(rows)}

@router.get("/imports/{import_id}/rows")
async def get_import_rows(import_id: UUID, status: str | None = None, limit: int = 100, offset: int = 0, admin: dict = Depends(get_admin_user)):
    query = get_supabase().table("crsp_import_rows").select("*").eq("import_id", str(import_id)).order("source_row_number").range(offset, offset + min(limit, 500) - 1)
    if status:
        query = query.eq("validation_status", status.upper())
    rows = query.execute().data or []
    return {"items": rows, "count": len(rows)}

@router.post("/imports/{import_id}/approve")
async def approve_import(import_id: UUID, admin: dict = Depends(get_admin_user)):
    sb = get_supabase()
    batch = sb.table("crsp_imports").select("*").eq("id", str(import_id)).limit(1).execute().data or []
    if not batch:
        raise HTTPException(404, "CRSP import not found.")
    item = batch[0]
    if item["status"] not in ("VALIDATED", "STAGED"):
        raise HTTPException(409, f"Import cannot be approved from status {item['status']}.")
    if int(item.get("valid_rows") or 0) == 0:
        raise HTTPException(409, "No fully validated rows are available for approval.")
    result = sb.table("crsp_imports").update({
        "status": "APPROVED", "reviewer": str(admin.get("id") or admin.get("email") or "admin"),
        "reviewed_at": datetime.now(timezone.utc).isoformat(), "updated_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", str(import_id)).execute().data
    return {"success": True, "message": "CRSP import approved for controlled activation. Live CRSP has not yet been changed.", "import": result[0] if result else None}

@router.post("/imports/{import_id}/reject")
async def reject_import(import_id: UUID, reason: str, admin: dict = Depends(get_admin_user)):
    sb = get_supabase()
    batch = sb.table("crsp_imports").select("id,status").eq("id", str(import_id)).limit(1).execute().data or []
    if not batch:
        raise HTTPException(404, "CRSP import not found.")
    if batch[0]["status"] in ("ACTIVE", "REJECTED"):
        raise HTTPException(409, "This import is already finalised.")
    updated = sb.table("crsp_imports").update({
        "status": "REJECTED", "validation_summary": {"rejection_reason": reason[:1000]},
        "reviewer": str(admin.get("id") or admin.get("email") or "admin"),
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", str(import_id)).execute().data
    return {"success": True, "import": updated[0] if updated else None}

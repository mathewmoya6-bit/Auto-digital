# app/modules/scraper/worker.py

import logging
import asyncio
import re
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from app.core.database import get_supabase
from app.modules.scraper.vehicle_lookup import VehicleLookup

from app.modules.scraper.jiji import JijiScraper
from app.modules.scraper.cheki import ChekiScraper
from app.modules.scraper.autochek import AutochekScraper
from app.modules.scraper.usedcars import UsedCarsScraper

logger = logging.getLogger(__name__)


class ScraperWorker:
    """Production-ready scraper worker with batch processing and error recovery"""

    # Valid statuses for runs
    VALID_STATUSES = ("pending", "running", "completed", "failed")

    # Single source of truth for the jobs table name.
    JOBS_TABLE = "scraper_jobs"

    def __init__(self, batch_size: int = 250, max_concurrent_lookups: int = 20):
        self.supabase = get_supabase()
        self.lookup = VehicleLookup()
        self.batch_size = batch_size
        self.max_concurrent_lookups = max_concurrent_lookups
        self.lookup_semaphore = asyncio.Semaphore(max_concurrent_lookups)

        # Minimum percentage of existing listings to consider a successful scrape
        self.MIN_DEACTIVATION_PERCENTAGE = 0.70  # 70% of existing listings must be found
        self.MIN_DEACTIVATION_ABSOLUTE = 50  # At least 50 listings must be found

        # Store scraper CLASSES, not instances
        self.scrapers = {
            "jiji": JijiScraper,
            "cheki": ChekiScraper,
            "autochek": AutochekScraper,
            "usedcars": UsedCarsScraper,
        }

        # Cache source IDs and enabled state from market_sources.
        self.source_enabled: Dict[str, bool] = {}
        self.source_ids = self._load_source_ids()

        # In-memory lock for preventing concurrent runs (single-process only)
        # For multi-process/multi-container, use Redis or PostgreSQL advisory locks
        self._running_sources = set()

    def _load_source_ids(self) -> Dict[str, int]:
        """Cache market source IDs for performance"""
        try:
            result = (
                self.supabase
                .table("market_sources")
                .select("id,name,enabled")
                .execute()
            )

            rows = result.data or []
            self.source_enabled = {
                str(row.get("name") or "").lower(): row.get("enabled") is not False
                for row in rows
                if row.get("name")
            }
            source_map = {
                str(row["name"]).lower(): row["id"]
                for row in rows
                if row.get("name") and row.get("id")
            }

            logger.info(f"Loaded {len(source_map)} market sources")
            return source_map

        except Exception as e:
            self.source_enabled = {}
            logger.error(f"Failed to load source IDs: {e}")
            return {}

    def _get_source_id(self, source: str) -> Optional[int]:
        """Get cached source ID with fallback refresh"""
        source_id = self.source_ids.get(source)

        if not source_id:
            # Attempt to refresh cache
            self.source_ids = self._load_source_ids()
            source_id = self.source_ids.get(source)

        return source_id

    def _get_existing_listing_count(self, source_id: int) -> int:
        """Get count of active listings for a source"""
        try:
            result = (
                self.supabase
                .table("market_listings")
                .select("id", count="exact")
                .eq("source_id", source_id)
                .eq("active", True)
                .execute()
            )
            return result.count or 0
        except Exception as e:
            logger.error(f"Failed to get listing count: {e}")
            return 0

    def _create_run_record(self, source: str, run_started: datetime) -> Optional[int]:
        """Create a run record in scraper_jobs."""
        source_id = self._get_source_id(source)

        try:
            result = (
                self.supabase
                .table(self.JOBS_TABLE)
                .insert({
                    "source_id": source_id,
                    "status": "pending",
                    "started_at": run_started.isoformat(),
                })
                .execute()
            )

            if result.data:
                run_id = result.data[0]["id"]
                logger.info(f"Created run record {run_id} in {self.JOBS_TABLE} for {source}")
                return run_id

        except Exception as e:
            logger.error(f"Failed to create run record in {self.JOBS_TABLE} for {source}: {e}")

        logger.error(f"Failed to create run record for {source}")
        return None

    def _write_job_log(self, run_id: Optional[int], level: str, message: str) -> None:
        """Persist concise diagnostics for each scraper run."""
        if not run_id:
            return
        try:
            self.supabase.table("scraper_job_logs").insert({
                "job_id": run_id,
                "level": level[:20],
                "message": str(message)[:4000],
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute()
        except Exception as exc:
            logger.warning("Unable to persist scraper job log for %s: %s", run_id, exc)

    def _update_run_status(
        self,
        run_id: int,
        status: str,
        listings_found: Optional[int] = None,
        listings_saved: Optional[int] = None,
        listings_failed: Optional[int] = None,
        deactivated: Optional[int] = None,
        error: Optional[str] = None,
        pages_scraped: Optional[int] = None,
    ):
        """Update run status in scraper_jobs."""
        if not run_id:
            logger.error("Cannot update run with None ID")
            return

        now = datetime.now(timezone.utc)
        payload = {
            "status": status,
            "updated_at": now.isoformat(),
        }

        if listings_found is not None:
            payload["listings_found"] = listings_found

        if listings_saved is not None:
            payload["listings_saved"] = listings_saved

        if listings_failed is not None:
            payload["listings_failed"] = listings_failed

        if pages_scraped is not None:
            payload["pages_scraped"] = pages_scraped

        if deactivated is not None:
            payload["deactivated"] = deactivated

        if error:
            payload["error"] = str(error)[:500]

        if status in ("completed", "failed"):
            payload["completed_at"] = now.isoformat()

        try:
            (
                self.supabase
                .table(self.JOBS_TABLE)
                .update(payload)
                .eq("id", run_id)
                .execute()
            )
        except Exception as e:
            # This now surfaces the REAL error (e.g. missing column) instead of
            # being silently swallowed after a doomed first attempt against a
            # table that doesn't exist.
            logger.error(f"Failed to update run {run_id} in {self.JOBS_TABLE}: {e}")

    def _deactivate_stale_listings(
        self,
        source_id: int,
        run_started: datetime,
        active_listing_ids: Set[str],
        total_existing: int
    ) -> Tuple[int, bool]:
        """
        Deactivate listings that weren't seen in this scrape.

        Only deactivates if we found a reasonable percentage and absolute count.
        Returns (deactivated_count, was_safe)
        """
        if not active_listing_ids:
            logger.warning(f"No active listings for source {source_id}, skipping deactivation")
            return 0, False

        # Calculate percentage found
        found_count = len(active_listing_ids)
        found_percentage = found_count / total_existing if total_existing > 0 else 1.0

        # Only deactivate if we found enough listings (both percentage AND absolute)
        if found_count < self.MIN_DEACTIVATION_ABSOLUTE:
            logger.warning(
                f"Skipping deactivation for source {source_id}: found {found_count} "
                f"< {self.MIN_DEACTIVATION_ABSOLUTE} minimum absolute threshold"
            )
            return 0, False

        if found_percentage < self.MIN_DEACTIVATION_PERCENTAGE:
            logger.warning(
                f"Skipping deactivation for source {source_id}: found {found_count}/{total_existing} "
                f"({found_percentage:.1%}) < {self.MIN_DEACTIVATION_PERCENTAGE:.0%} threshold"
            )
            return 0, False

        try:
            # Use last_seen < run_started instead of NOT IN
            result = (
                self.supabase
                .table("market_listings")
                .update({
                    "active": False,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
                .eq("source_id", source_id)
                .eq("active", True)
                .lt("last_seen", run_started.isoformat())
                .execute()
            )

            deactivated = len(result.data) if result.data else 0
            if deactivated:
                logger.info(
                    f"Deactivated {deactivated} stale listings for source {source_id} "
                    f"({found_count} active found, {found_percentage:.1%} coverage)"
                )

            return deactivated, True

        except Exception as e:
            logger.error(f"Failed to deactivate stale listings: {e}")
            return 0, False

    def _clean_string_field(self, value: Any, max_length: int = 500) -> Optional[str]:
        """Clean string fields, handling None properly"""
        if value is None:
            return None
        if isinstance(value, str):
            return value[:max_length] if max_length else value
        return str(value)[:max_length] if max_length else str(value)

    def _clean_price(self, price) -> Optional[int]:
        """Clean and validate price - handles KES 1,250,000 format"""
        if not price:
            return None
        try:
            # Remove non-numeric characters except decimal point
            cleaned = re.sub(r"[^\d.]", "", str(price))
            if not cleaned:
                return None
            return int(float(cleaned))
        except (ValueError, TypeError):
            return None

    def _clean_year(self, year) -> Optional[int]:
        """Clean and validate year"""
        if not year:
            return None
        try:
            year = int(year)
            if 1900 <= year <= datetime.now().year + 1:
                return year
            return None
        except (ValueError, TypeError):
            return None

    def _clean_mileage(self, mileage) -> Optional[int]:
        """Clean and validate mileage"""
        if not mileage:
            return None
        try:
            # Remove non-numeric characters
            cleaned = re.sub(r"[^\d]", "", str(mileage))
            if not cleaned:
                return None
            return int(cleaned)
        except (ValueError, TypeError):
            return None

    def _clean_engine_size(self, engine_size) -> Optional[int]:
        """
        Clean and validate engine size
        Handles: 1.5 -> 1500, 2.0 -> 2000, 1800cc -> 1800, 1,800 -> 1800
        """
        if not engine_size:
            return None
        try:
            # Remove non-numeric except decimal point
            cleaned = re.sub(r"[^\d.]", "", str(engine_size))
            if not cleaned:
                return None

            # Convert to int (cc)
            if "." in cleaned:
                # Handle decimal (1.5L -> 1500cc)
                return int(float(cleaned) * 1000)
            else:
                # Handle integer (1800 -> 1800cc)
                return int(cleaned)
        except (ValueError, TypeError):
            return None

    async def save_listing(
        self,
        source_id: int,
        listing: Dict[str, Any],
        run_started: datetime,
        batch_timestamp: str
    ) -> Optional[Dict[str, Any]]:
        """Prepare listing for upsert with first_seen preservation via DB trigger"""

        # Support multiple ID field names
        listing_id = (
            listing.get("listing_id")
            or listing.get("id")
            or listing.get("uuid")
            or listing.get("slug")
        )

        if not listing_id:
            logger.warning(f"Missing listing_id in listing: {listing}")
            return None

        # Use semaphore to limit concurrent vehicle lookups
        async with self.lookup_semaphore:
            try:
                vehicle = await asyncio.wait_for(
                    self.lookup.resolve(listing, create_missing=False),
                    timeout=15.0
                )
            except asyncio.TimeoutError:
                logger.debug(f"Vehicle lookup timeout for {listing_id}")
                vehicle = {}
            except Exception as e:
                logger.debug(f"Vehicle lookup failed for {listing_id}: {e}")
                vehicle = {}

        # Fallback to listing values if vehicle lookup returns nothing
        make = vehicle.get("make") or listing.get("make")
        model = vehicle.get("model") or listing.get("model")

        # Clean string fields properly (None stays None)
        title = self._clean_string_field(listing.get("title"), 500)
        url = self._clean_string_field(listing.get("url"))
        seller_name = self._clean_string_field(listing.get("seller_name"), 200)

        # Build payload
        payload = {
            "source_id": source_id,
            "listing_id": listing_id,
            "title": title,
            "url": url,
            "price": self._clean_price(listing.get("price")),
            "currency": self._clean_string_field(listing.get("currency", "KES"), 10) or "KES",
            "make": make,
            "model": model,
            "make_id": vehicle.get("make_id"),
            "model_id": vehicle.get("model_id"),
            "year": self._clean_year(listing.get("year")),
            "mileage": self._clean_mileage(listing.get("mileage")),
            "engine_size": self._clean_engine_size(listing.get("engine_size")),
            "fuel_type": self._clean_string_field(listing.get("fuel_type"), 50),
            "transmission": self._clean_string_field(listing.get("transmission"), 50),
            "body_type": self._clean_string_field(listing.get("body_type"), 50),
            "location": self._clean_string_field(listing.get("location"), 255),
            "seller_name": seller_name,
            "seller_type": self._clean_string_field(listing.get("seller_type"), 50),
            "condition": self._clean_string_field(listing.get("condition"), 50),
            "active": True,
            "first_seen": run_started.isoformat(),
            "last_seen": batch_timestamp,
        }

        # Remove None values to avoid constraint violations
        payload = {k: v for k, v in payload.items() if v is not None}

        return payload

    async def _process_batch(
        self,
        source_id: int,
        listings: List[Dict[str, Any]],
        run_started: datetime,
        batch_timestamp: str,
        active_listing_ids: Set[str],
        stats: Dict[str, Any]
    ) -> int:
        """Process a batch of listings with parallel vehicle lookups"""

        # Skip listings without IDs
        valid_listings = [
            x for x in listings
            if x.get("listing_id") or x.get("id") or x.get("uuid") or x.get("slug")
        ]

        if not valid_listings:
            logger.warning(f"Batch had {len(listings)} listings, but none had valid IDs")
            return 0

        # Parallel vehicle lookups with semaphore
        save_tasks = [
            self.save_listing(source_id, listing, run_started, batch_timestamp)
            for listing in valid_listings
        ]
        results = await asyncio.gather(*save_tasks, return_exceptions=True)

        payloads = []
        failed_count = 0

        for result in results:
            if isinstance(result, Exception):
                failed_count += 1
                logger.debug(f"Failed to process listing: {result}")
                continue
            if result:
                payloads.append(result)
                active_listing_ids.add(result["listing_id"])
            else:
                failed_count += 1

        if payloads:
            try:
                # Batch upsert - Postgres trigger preserves first_seen
                (
                    self.supabase
                    .table("market_listings")
                    .upsert(
                        payloads,
                        on_conflict="source_id,listing_id"
                    )
                    .execute()
                )

                stats["listings_saved"] += len(payloads)

            except Exception as e:
                logger.error(f"Batch upsert failed: {e}")

                # Try binary search to isolate bad records
                await self._retry_with_binary_split(
                    payloads,
                    stats
                )

        # Count failed from the save step
        if failed_count:
            stats["listings_failed"] = stats.get("listings_failed", 0) + failed_count

        return len(payloads)

    async def _retry_with_binary_split(
        self,
        payloads: List[Dict[str, Any]],
        stats: Dict[str, Any]
    ):
        """Binary search to isolate bad records when batch upsert fails"""
        if len(payloads) == 1:
            try:
                (
                    self.supabase
                    .table("market_listings")
                    .upsert([payloads[0]], on_conflict="source_id,listing_id")
                    .execute()
                )
                stats["listings_saved"] += 1
            except Exception as e:
                stats["listings_failed"] = stats.get("listings_failed", 0) + 1
                logger.debug(f"Failed to insert listing {payloads[0].get('listing_id')}: {e}")
            return

        # Split in half
        mid = len(payloads) // 2
        left = payloads[:mid]
        right = payloads[mid:]

        # Try left half
        try:
            (
                self.supabase
                .table("market_listings")
                .upsert(left, on_conflict="source_id,listing_id")
                .execute()
            )
            stats["listings_saved"] += len(left)
        except Exception:
            # Left half failed - recurse
            await self._retry_with_binary_split(left, stats)

        # Try right half
        try:
            (
                self.supabase
                .table("market_listings")
                .upsert(right, on_conflict="source_id,listing_id")
                .execute()
            )
            stats["listings_saved"] += len(right)
        except Exception:
            # Right half failed - recurse
            await self._retry_with_binary_split(right, stats)

    # ─── PUBLIC METHODS ──────────────────────────────────────

    async def get_available_sources(self) -> List[str]:
        """Return registered sources that are explicitly enabled in market_sources."""
        if not self.source_ids:
            self.source_ids = self._load_source_ids()
        return [
            source
            for source in self.scrapers
            if self.source_ids.get(source)
            and self.source_enabled.get(source, False)
        ]

    async def get_valid_statuses(self) -> tuple:
        """Get valid run statuses."""
        return self.VALID_STATUSES

    async def get_source_id(self, source: str) -> Optional[int]:
        """Public async method to get source ID by name with lazy loading."""
        if not self.source_ids:
            self.source_ids = self._load_source_ids()
        return self.source_ids.get(source)

    async def get_dashboard_status(self) -> Dict[str, Any]:
        """Get dashboard status from scraper_jobs."""
        status = {
            "pending_count": 0,
            "running_count": 0,
            "completed_count": 0,
            "failed_count": 0,
            "last_status": "idle",
            "last_run": {},
            "sources": await self.get_available_sources(),
            "total_listings": 0,
        }

        runs = []
        try:
            result = (
                self.supabase
                .table(self.JOBS_TABLE)
                .select("*")
                .order("started_at", desc=True)
                .execute()
            )
            runs = result.data or []
        except Exception as e:
            logger.error(f"Failed to query {self.JOBS_TABLE}: {e}")

        # Count statuses
        for run in runs:
            s = run.get("status")
            if s == "pending":
                status["pending_count"] += 1
            elif s == "running":
                status["running_count"] += 1
            elif s == "completed":
                status["completed_count"] += 1
            elif s == "failed":
                status["failed_count"] += 1

        if runs:
            status["last_run"] = runs[0]
            status["last_status"] = runs[0].get("status", "idle")

        # Get total listings count
        try:
            listing_count = (
                self.supabase
                .table("market_listings")
                .select("id", count="exact")
                .execute()
            )
            status["total_listings"] = listing_count.count or 0
        except Exception as e:
            logger.warning(f"Failed to count listings: {e}")

        return status

    async def get_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        """Get a specific run from scraper_jobs."""
        try:
            result = (
                self.supabase
                .table(self.JOBS_TABLE)
                .select(
                    """
                    id,
                    source_id,
                    status,
                    started_at,
                    completed_at,
                    updated_at,
                    listings_found,
                    listings_saved,
                    listings_failed,
                    deactivated,
                    error,
                    market_sources (
                        id,
                        name
                    )
                    """
                )
                .eq("id", run_id)
                .single()
                .execute()
            )
            return result.data if result.data else None
        except Exception as e:
            logger.error(f"get_run failed for {run_id}: {e}")
            return None

    async def get_run_history(
        self,
        limit: int = 20,
        offset: int = 0,
        source: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get run history from scraper_jobs with pagination and filters."""
        try:
            q = (
                self.supabase
                .table(self.JOBS_TABLE)
                .select("*", count="exact")
            )

            if status:
                if status not in self.VALID_STATUSES:
                    return {
                        "runs": [],
                        "total": 0,
                        "limit": limit,
                        "offset": offset,
                        "has_more": False,
                        "error": f"Invalid status '{status}'. Valid: {', '.join(self.VALID_STATUSES)}"
                    }
                q = q.eq("status", status)

            if source:
                source_id = self._get_source_id(source)
                if source_id:
                    q = q.eq("source_id", source_id)

            result = (
                q.order("started_at", desc=True)
                .range(offset, offset + limit - 1)
                .execute()
            )

            return {
                "runs": result.data or [],
                "total": result.count or 0,
                "limit": limit,
                "offset": offset,
                "has_more": (offset + limit) < (result.count or 0),
            }

        except Exception as e:
            logger.error(f"Failed to get run history from {self.JOBS_TABLE}: {e}")
            return {
                "runs": [],
                "total": 0,
                "limit": limit,
                "offset": offset,
                "has_more": False,
                "error": str(e),
            }

    async def health_check(self) -> Dict[str, Any]:
        """Comprehensive health check for the worker."""
        try:
            # Check database connection
            self.supabase.table("market_sources").select("id").limit(1).execute()
            db_connected = True

            # Get listing count
            listings = (
                self.supabase
                .table("market_listings")
                .select("id", count="exact")
                .execute()
            )
            listing_count = listings.count or 0

            # Get run count
            run_history = await self.get_run_history(limit=1)
            run_count = run_history.get("total", 0)
            latest_run = run_history.get("runs", [])[0] if run_history.get("runs") else None

            return {
                "healthy": True,
                "database_status": "connected" if db_connected else "disconnected",
                "source_count": len(await self.get_available_sources()),
                "run_count": run_count,
                "listing_count": listing_count,
                "latest_run": latest_run,
            }

        except Exception as e:
            logger.exception("Worker health check failed")
            return {
                "healthy": False,
                "database_status": str(e),
                "source_count": 0,
                "run_count": 0,
                "listing_count": 0,
                "latest_run": None,
                "error": str(e),
            }

    # ─── RUN METHODS ────────────────────────────────────────

    async def run_source(
        self,
        source: str,
        pages: int = 3,
        limit_per_page: int = 20,
        max_retries: int = 2,
    ) -> Dict[str, Any]:
        """
        Run a single scraper source - creates its own run record
        """
        # Prevent concurrent runs of the same source (single-process only)
        if source in self._running_sources:
            logger.warning(f"Source {source} already running, skipping")
            return {
                "status": "skipped",
                "source": source,
                "error": "Source already running",
                "run_id": None,
            }

        if not self.source_ids:
            raise RuntimeError("market_sources table is empty - cannot run scraper")

        if source not in await self.get_available_sources():
            raise ValueError(f"Scraper source '{source}' is disabled or unavailable")

        scraper_class = self.scrapers.get(source)
        if not scraper_class:
            raise ValueError(f"Unknown scraper: {source}")

        source_id = self._get_source_id(source)
        if not source_id:
            raise ValueError(f"Unknown source ID for: {source}")

        scraper = None  # A fresh client is created for every retry attempt.

        # Acquire lock
        self._running_sources.add(source)
        run_started = datetime.now(timezone.utc)

        run_id = None
        stats = {
            "listings_found": 0,
            "listings_saved": 0,
            "listings_failed": 0,
            "pages_scraped": 0,
            "deactivated": 0,
            "status": "pending",
            "error": None,
        }

        try:
            # Get existing listing count for deactivation safety
            existing_count = self._get_existing_listing_count(source_id)

            # Create run record
            run_id = self._create_run_record(source, run_started)

            if not run_id:
                raise RuntimeError(f"Failed to create run record for {source}")

            active_listing_ids = set()

            # Mark as running
            self._update_run_status(
                run_id,
                "running",
                listings_found=0,
                listings_saved=0,
                listings_failed=0
            )

            for attempt in range(max_retries + 1):
                try:
                    # Scrapers close their HTTP client when scrape() exits. Never reuse it on retry.
                    if scraper is not None:
                        try:
                            await scraper.close()
                        except Exception:
                            pass
                    scraper = scraper_class()
                    self._write_job_log(run_id, "info", f"Attempt {attempt + 1}/{max_retries + 1} started for {source}")
                    logger.info(f"[{source}] Starting scrape (run {run_id}, attempt {attempt + 1})")

                    # Dynamic timeout based on pages
                    timeout = max(180, pages * 60)

                    # Run scraper with timeout
                    scrape_start = datetime.now(timezone.utc)
                    result = await asyncio.wait_for(
                        scraper.scrape(
                            pages=pages,
                            limit_per_page=limit_per_page,
                        ),
                        timeout=timeout
                    )
                    scrape_duration = (datetime.now(timezone.utc) - scrape_start).total_seconds()
                    if isinstance(result, dict):
                        stats["pages_scraped"] = max(stats.get("pages_scraped", 0), int(result.get("pages_scraped") or 0))

                    # Validate scraper output
                    if not isinstance(result, dict):
                        raise RuntimeError(
                            f"{source} scraper returned {type(result)} instead of dict"
                        )

                    if "listings" not in result:
                        raise RuntimeError(
                            f"{source} scraper returned no listings key"
                        )

                    listings = result["listings"]

                    if not isinstance(listings, list):
                        raise RuntimeError(
                            f"{source} listings is not a list (got {type(listings)})"
                        )

                    logger.info(f"[{source}] Scraper returned {len(listings)} listings")

                    if listings:
                        logger.info(f"[{source}] First listing: {listings[0]}")
                    else:
                        raise RuntimeError(
                            f"{source} returned zero listings; refusing to mark an empty scrape successful"
                        )

                    stats["listings_found"] = len(listings)

                    logger.info(
                        f"[{source}] Found {len(listings)} listings "
                        f"(scrape took {scrape_duration:.2f}s)"
                    )

                    # Process listings in batches with parallel lookups
                    batch_start = datetime.now(timezone.utc)
                    batch_timestamp = batch_start.isoformat()

                    for i in range(0, len(listings), self.batch_size):
                        batch = listings[i:i + self.batch_size]
                        await self._process_batch(
                            source_id,
                            batch,
                            run_started,
                            batch_timestamp,
                            active_listing_ids,
                            stats
                        )
                        logger.debug(
                            f"[{source}] Processed batch {i//self.batch_size + 1}, "
                            f"saved {stats['listings_saved']} so far"
                        )
                    batch_duration = (datetime.now(timezone.utc) - batch_start).total_seconds()

                    # Only deactivate if we found enough listings
                    if existing_count > 0:
                        deactivated, was_safe = self._deactivate_stale_listings(
                            source_id,
                            run_started,
                            active_listing_ids,
                            existing_count
                        )
                        stats["deactivated"] = deactivated
                        if not was_safe and deactivated == 0:
                            logger.warning(
                                f"[{source}] Skipped deactivation due to low coverage "
                                f"({len(active_listing_ids)}/{existing_count})"
                            )
                    else:
                        logger.info(f"[{source}] No existing listings to deactivate (first run?)")

                    # Success - break retry loop
                    stats["status"] = "completed"
                    break

                except asyncio.TimeoutError:
                    logger.warning(f"[{source}] Timeout on attempt {attempt + 1}")
                    if attempt >= max_retries:
                        stats["status"] = "failed"
                        stats["error"] = f"Scraper timed out after {max_retries} retries"
                        raise TimeoutError(stats["error"])

                except Exception as e:
                    request_diag = getattr(scraper, "request_diagnostics", []) if scraper is not None else []
                    diagnostic_tail = request_diag[-8:]
                    detail = f"{type(e).__name__}: {e}"
                    if diagnostic_tail:
                        detail += " | HTTP diagnostics: " + " ; ".join(
                            f"{item.get('status', 'ERR')} {item.get('url', '')} "
                            f"type={item.get('content_type', '')} bytes={item.get('bytes', 0)} "
                            f"error={item.get('error', '')}"
                            for item in diagnostic_tail
                        )
                    self._write_job_log(run_id, "error", f"Attempt {attempt + 1} failed: {detail}")
                    logger.warning(f"[{source}] Attempt {attempt + 1} failed: {detail}")
                    response = getattr(e, "response", None)
                    http_status = getattr(response, "status_code", None)
                    permanent_http_failure = http_status in (401, 403, 404, 410)
                    if attempt >= max_retries or permanent_http_failure:
                        stats["status"] = "failed"
                        stats["error"] = detail
                        if permanent_http_failure:
                            detail += f" | non-retryable HTTP {http_status}"
                            stats["error"] = detail
                        raise
                    # Exponential backoff only for transient errors.
                    await asyncio.sleep(2 ** attempt)

        except Exception as e:
            stats["status"] = "failed"
            if not stats["error"]:
                stats["error"] = str(e)
            logger.exception(f"[{source}] Failed: {e}")
        finally:
            # Always update the run record if it was created
            duration = (datetime.now(timezone.utc) - run_started).total_seconds()
            stats["duration_seconds"] = duration

            if run_id:
                self._update_run_status(
                    run_id,
                    stats["status"],
                    listings_found=stats["listings_found"],
                    listings_saved=stats["listings_saved"],
                    listings_failed=stats.get("listings_failed", 0),
                    deactivated=stats.get("deactivated", 0),
                    error=stats.get("error"),
                    pages_scraped=stats.get("pages_scraped", 0),
                )
                self._write_job_log(
                    run_id,
                    "info" if stats["status"] == "completed" else "error",
                    f"Finished {source}: status={stats['status']}, pages={stats.get('pages_scraped', 0)}, "
                    f"found={stats['listings_found']}, saved={stats['listings_saved']}, "
                    f"failed={stats.get('listings_failed', 0)}, error={stats.get('error') or 'none'}",
                )

                logger.info(
                    f"[{source}] Run {run_id} completed: {stats['status']} "
                    f"(found: {stats['listings_found']}, saved: {stats['listings_saved']}, "
                    f"failed: {stats.get('listings_failed', 0)}, deactivated: {stats.get('deactivated', 0)})"
                )

            # Always release the HTTP client, including failed and timed-out runs.
            try:
                if scraper is not None:
                    await scraper.close()
            except Exception as close_error:
                logger.debug("[%s] HTTP client close failed: %s", source, close_error)

            # Release lock
            self._running_sources.discard(source)

        return {
            "run_id": run_id,
            "source": source,
            "status": stats["status"],
            "listings_found": stats["listings_found"],
            "listings_saved": stats["listings_saved"],
            "listings_failed": stats.get("listings_failed", 0),
            "pages_scraped": stats.get("pages_scraped", 0),
            "deactivated": stats.get("deactivated", 0),
            "duration_seconds": stats.get("duration_seconds", 0),
            "error": stats.get("error"),
        }

    async def run_all(
        self,
        pages: int = 3,
        limit_per_page: int = 20,
        parallel: bool = True,
        max_concurrent: int = 4,
    ) -> Dict[str, Any]:
        """
        Run all scrapers - each gets its own run record
        """
        start_time = datetime.now(timezone.utc)
        results = {}
        total_found = 0
        total_saved = 0
        total_failed = 0
        total_deactivated = 0
        enabled_sources = await self.get_available_sources()

        if not enabled_sources:
            return {
                "status": "failed",
                "error": "No enabled scraper sources are available in market_sources",
                "results": {},
                "total_found": 0,
                "total_saved": 0,
                "total_failed": 0,
                "total_deactivated": 0,
                "duration_seconds": 0,
                "sources_run": 0,
                "sources_failed": 0,
            }

        if parallel:
            # Run scrapers in parallel with semaphore
            semaphore = asyncio.Semaphore(max_concurrent)

            async def run_with_semaphore(source):
                async with semaphore:
                    result = await self.run_source(
                        source,
                        pages=pages,
                        limit_per_page=limit_per_page,
                    )
                return source, result

            tasks = [run_with_semaphore(source) for source in enabled_sources]
            completed = await asyncio.gather(*tasks, return_exceptions=True)

            for item in completed:
                if isinstance(item, Exception):
                    logger.error(f"Scraper failed: {item}")
                    continue
                source, result = item
                results[source] = result
                total_found += result.get("listings_found", 0)
                total_saved += result.get("listings_saved", 0)
                total_failed += result.get("listings_failed", 0)
                total_deactivated += result.get("deactivated", 0)

        else:
            # Run sequentially
            for source in enabled_sources:
                result = await self.run_source(
                    source,
                    pages=pages,
                    limit_per_page=limit_per_page,
                )
                results[source] = result
                total_found += result.get("listings_found", 0)
                total_saved += result.get("listings_saved", 0)
                total_failed += result.get("listings_failed", 0)
                total_deactivated += result.get("deactivated", 0)

        duration = (datetime.now(timezone.utc) - start_time).total_seconds()

        sources_run = len(results)
        sources_failed = sum(1 for r in results.values() if r.get("status") == "failed")

        # Determine overall status
        if sources_failed == sources_run:
            overall_status = "failed"
        elif sources_failed > 0:
            overall_status = "partial"
        else:
            overall_status = "success"

        return {
            "status": overall_status,
            "results": results,
            "total_found": total_found,
            "total_saved": total_saved,
            "total_failed": total_failed,
            "total_deactivated": total_deactivated,
            "duration_seconds": duration,
            "sources_run": sources_run,
            "sources_failed": sources_failed,
        }

    async def run(
        self,
        source: str = "all",
        pages: int = 3,
        limit_per_page: int = 20,
        parallel: bool = True,
        max_concurrent: int = 4,
    ) -> Dict[str, Any]:
        """
        Public API - run scraper for specific source or all sources
        """
        if source == "all":
            return await self.run_all(
                pages=pages,
                limit_per_page=limit_per_page,
                parallel=parallel,
                max_concurrent=max_concurrent,
            )

        return await self.run_source(
            source=source,
            pages=pages,
            limit_per_page=limit_per_page,
        )

    async def recover_stuck_jobs(self, max_age_minutes: int = 60) -> Dict[str, Any]:
        """
        Recover stuck scraper_jobs (status='running' or 'pending' for too long)
        """
        try:
            now = datetime.now(timezone.utc)
            cutoff = (now - timedelta(minutes=max_age_minutes)).isoformat()

            result = (
                self.supabase
                .table(self.JOBS_TABLE)
                .select("id, source_id, status, started_at")
                .in_("status", ["running", "pending"])
                .lt("started_at", cutoff)
                .execute()
            )
            stuck_jobs = result.data or []

            if not stuck_jobs:
                return {"status": "success", "recovered": 0, "message": "No stuck jobs found"}

            logger.info(f"Found {len(stuck_jobs)} stuck jobs to recover from {self.JOBS_TABLE}")

            recovered = []
            for job in stuck_jobs:
                try:
                    update_payload = {
                        "status": "failed",
                        "error": f"Job recovered after {max_age_minutes} minutes timeout",
                        "completed_at": now.isoformat(),
                        "updated_at": now.isoformat(),
                    }
                    (
                        self.supabase
                        .table(self.JOBS_TABLE)
                        .update(update_payload)
                        .eq("id", job["id"])
                        .execute()
                    )
                    recovered.append(job["id"])
                    logger.info(f"Recovered job {job['id']} (source_id: {job['source_id']})")

                except Exception as e:
                    logger.error(f"Failed to recover job {job['id']}: {e}")

            return {
                "status": "success",
                "recovered": len(recovered),
                "total_stuck": len(stuck_jobs),
                "recovered_ids": recovered,
                "table_used": self.JOBS_TABLE,
            }

        except Exception as e:
            logger.error(f"Recovery failed: {e}")
            return {"status": "failed", "error": str(e)}

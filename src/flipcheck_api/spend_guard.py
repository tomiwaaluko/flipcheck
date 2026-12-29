"""Atomic spend reservation, settlement, timeout reconciliation, and 80% global alert."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

from contracts.schemas import (
    DAILY_SPEND_CAP_USD,
    GLOBAL_SPEND_CAP_USD,
    RUN_SPEND_CAP_USD,
)
from flipcheck_api.db import Database

logger = logging.getLogger("flipcheck.spend_guard")

GLOBAL_ALERT_RATIO = Decimal("0.80")


@dataclass(frozen=True)
class SpendReservation:
    reservation_id: int | None
    rejection_reason: str | None
    run_spent: Decimal
    daily_spent: Decimal
    global_spent: Decimal

    @property
    def accepted(self) -> bool:
        return self.reservation_id is not None and self.rejection_reason is None


class SpendGuard:
    """Manages atomic Postgres spend reservations and lifecycle transitions.

    Every reserve_spend call runs in its own READ COMMITTED transaction and commits
    before the caller makes an external provider HTTP request (CONTRACT-REVIEW H2).
    """

    def __init__(
        self,
        db: Database,
        *,
        run_cap_usd: Decimal = RUN_SPEND_CAP_USD,
        daily_cap_usd: Decimal = DAILY_SPEND_CAP_USD,
        global_cap_usd: Decimal = GLOBAL_SPEND_CAP_USD,
        ttl_seconds: int = 120,
        on_global_alert: Callable[[Decimal, Decimal], Any] | None = None,
        on_reserved: Callable[[], None] | None = None,
    ) -> None:
        self.db = db
        self.run_cap_usd = run_cap_usd
        self.daily_cap_usd = daily_cap_usd
        self.global_cap_usd = global_cap_usd
        self.ttl_seconds = ttl_seconds
        self.on_global_alert = on_global_alert
        self.on_reserved = on_reserved

    def _maybe_alert_global(self, global_spent: Decimal) -> None:
        threshold = (self.global_cap_usd * GLOBAL_ALERT_RATIO).quantize(Decimal("0.000001"))
        if global_spent >= threshold:
            logger.warning(
                "global_spend_alert: global_spent_usd=%s threshold_usd=%s global_cap_usd=%s",
                global_spent,
                threshold,
                self.global_cap_usd,
            )
            if self.on_global_alert is not None:
                try:
                    self.on_global_alert(global_spent, threshold)
                except Exception:
                    logger.exception("on_global_alert callback failed")

    async def reserve_spend(
        self,
        *,
        run_id: UUID,
        provider: str,
        model_id: str,
        estimated_usd: Decimal,
        ttl_seconds: int | None = None,
    ) -> SpendReservation:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        row: dict[str, Any] | None = None
        reservation: SpendReservation | None = None
        try:
            async with self.db.transaction(isolation="READ COMMITTED") as conn:
                cur = await conn.execute(
                    "SELECT * FROM reserve_spend(%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        run_id,
                        provider,
                        model_id,
                        estimated_usd,
                        self.run_cap_usd,
                        self.daily_cap_usd,
                        self.global_cap_usd,
                        ttl,
                    ),
                )
                row = await cur.fetchone()
                assert row is not None

            reservation = SpendReservation(
                reservation_id=row["reservation_id"],
                rejection_reason=row["rejection_reason"],
                run_spent=Decimal(row["run_spent"]),
                daily_spent=Decimal(row["daily_spent"]),
                global_spent=Decimal(row["global_spent"]),
            )
            if reservation.accepted:
                self._maybe_alert_global(reservation.global_spent)
            return reservation
        finally:
            if (
                row is not None
                and row["reservation_id"] is not None
                and row["rejection_reason"] is None
                and self.on_reserved is not None
            ):
                try:
                    self.on_reserved()
                except Exception:
                    logger.exception("on_reserved callback failed")

    async def settle_spend(self, *, reservation_id: int, actual_usd: Decimal) -> None:
        global_spent: Decimal | None = None
        async with self.db.transaction(isolation="READ COMMITTED") as conn:
            cur = await conn.execute(
                """
                UPDATE spend_ledger
                SET status = 'SETTLED', actual_usd = %s
                WHERE id = %s AND status IN ('RESERVED', 'UNKNOWN_TIMEOUT')
                RETURNING run_id, estimated_usd, actual_usd
                """,
                (actual_usd, reservation_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise ValueError(f"spend_ledger reservation {reservation_id} cannot be settled")
            if Decimal(row["actual_usd"]) > Decimal(row["estimated_usd"]):
                logger.warning(
                    "spend_estimate_overrun: reservation_id=%s estimated=%s actual=%s",
                    reservation_id,
                    row["estimated_usd"],
                    row["actual_usd"],
                )
            total_cur = await conn.execute(
                """
                SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) AS global_spent
                FROM spend_ledger
                WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')
                """
            )
            total_row = await total_cur.fetchone()
            if total_row is not None:
                global_spent = Decimal(total_row["global_spent"])
        if global_spent is not None:
            self._maybe_alert_global(global_spent)

    async def _is_unknown_timeout(self, conn: Any, reservation_id: int) -> bool:
        cur = await conn.execute(
            "SELECT 1 FROM spend_ledger WHERE id = %s AND status = 'UNKNOWN_TIMEOUT'", (reservation_id,)
        )
        return await cur.fetchone() is not None

    async def release_spend(self, *, reservation_id: int) -> None:
        """Release an unbilled reservation. One the reaper already expired stays held for reconciliation."""
        async with self.db.transaction(isolation="READ COMMITTED") as conn:
            cur = await conn.execute(
                """
                UPDATE spend_ledger
                SET status = 'RELEASED', actual_usd = NULL
                WHERE id = %s AND status = 'RESERVED'
                RETURNING id
                """,
                (reservation_id,),
            )
            if await cur.fetchone() is None and not await self._is_unknown_timeout(conn, reservation_id):
                raise ValueError(f"spend_ledger reservation {reservation_id} cannot be released")

    async def mark_unknown_timeout(self, *, reservation_id: int) -> None:
        """Keep the reservation counted at its estimate while the billed amount is unknown.

        Covers a lost response and a response without usable usage. The reaper may have
        expired the reservation into the same state already.
        """
        async with self.db.transaction(isolation="READ COMMITTED") as conn:
            cur = await conn.execute(
                """
                UPDATE spend_ledger
                SET status = 'UNKNOWN_TIMEOUT', actual_usd = NULL
                WHERE id = %s AND status = 'RESERVED'
                RETURNING id
                """,
                (reservation_id,),
            )
            if await cur.fetchone() is None and not await self._is_unknown_timeout(conn, reservation_id):
                raise ValueError(f"spend_ledger reservation {reservation_id} cannot be marked UNKNOWN_TIMEOUT")

    async def list_unknown_timeouts(self) -> list[dict[str, Any]]:
        async with self.db.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, run_id, provider, model_id, estimated_usd, expires_at, created_at
                FROM spend_ledger
                WHERE status = 'UNKNOWN_TIMEOUT'
                ORDER BY created_at ASC, id ASC
                """
            )
            return list(await cur.fetchall())

    async def reconcile_timeout_spend(self, *, reservation_id: int, actual_usd: Decimal) -> dict[str, Any]:
        """Operator reconciliation: transition UNKNOWN_TIMEOUT -> SETTLED with billed amount (M13)."""
        global_spent: Decimal | None = None
        async with self.db.transaction(isolation="READ COMMITTED") as conn:
            cur = await conn.execute(
                """
                UPDATE spend_ledger
                SET status = 'SETTLED', actual_usd = %s
                WHERE id = %s AND status = 'UNKNOWN_TIMEOUT'
                RETURNING id, run_id, provider, model_id, estimated_usd, actual_usd, status, settled_at
                """,
                (actual_usd, reservation_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise ValueError(f"spend_ledger row {reservation_id} is not in UNKNOWN_TIMEOUT status")
            if Decimal(row["actual_usd"]) > Decimal(row["estimated_usd"]):
                logger.warning(
                    "spend_estimate_overrun: reservation_id=%s estimated=%s actual=%s",
                    reservation_id,
                    row["estimated_usd"],
                    row["actual_usd"],
                )
            total_cur = await conn.execute(
                """
                SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) AS global_spent
                FROM spend_ledger
                WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')
                """
            )
            total_row = await total_cur.fetchone()
            if total_row is not None:
                global_spent = Decimal(total_row["global_spent"])
        if global_spent is not None:
            self._maybe_alert_global(global_spent)
        return row

    async def get_spend_summary(self) -> dict[str, Decimal]:
        async with self.db.connection() as conn:
            cur = await conn.execute(
                """
                SELECT
                    COALESCE(SUM(COALESCE(actual_usd, estimated_usd))
                        FILTER (WHERE created_at >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
                                   OR status = 'RESERVED'), 0) AS daily_spent,
                    COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0) AS global_spent
                FROM spend_ledger
                WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT')
                """
            )
            row = await cur.fetchone()
            assert row is not None
            return {
                "daily_spent": Decimal(row["daily_spent"]),
                "global_spent": Decimal(row["global_spent"]),
            }

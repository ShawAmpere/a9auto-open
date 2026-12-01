"""SpendGuard: hard circuit-breaker preventing accidental blue-coin / premium currency purchases."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)

_SPEND_ACTION_KEYWORDS: tuple[str, ...] = (
    "confirm_buy",
    "buy_ticket",
    "buy_gas",
    "buy_pack",
    "spend_token",
    "blue_coin",
    "premium_spend",
    "purchase",
)

_SPEND_TEXT_KEYWORDS: tuple[str, ...] = (
    "蓝币",
    "代币",
    "确认购买",
    "购买",
    "TOKEN",
    "TOKENS",
    "CONFIRM PURCHASE",
    "BUY",
)


class SpendBlockedError(RuntimeError):
    """Raised when a premium-currency / blue-coin purchase action is blocked by SpendGuard."""


@dataclass(frozen=True)
class SpendEvent:
    timestamp: float
    reason: str
    allowed: bool
    cost: int = 0
    block_cause: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class SpendGuard:
    """Hard circuit-breaker blocking any blue-coin / purchase-confirmation action.

    By default `allow_premium_spend=False`, which unconditionally blocks every
    premium-spend / blue-coin purchase request. Even when `allow_premium_spend=True`
    is explicitly opted into by config, a strict per-session spend cap is enforced.
    """

    def __init__(
        self,
        *,
        allow_premium_spend: bool = False,
        max_session_spends: int = 5,
        on_block: Callable[[SpendEvent], None] | None = None,
    ) -> None:
        self.allow_premium_spend = bool(allow_premium_spend)
        self.max_session_spends = max(0, int(max_session_spends))
        self._on_block = on_block
        self._lock = threading.Lock()
        self.session_spend_count: int = 0
        self.total_cost: int = 0
        self.blocked_events: list[SpendEvent] = []
        self.approved_events: list[SpendEvent] = []

    @staticmethod
    def is_spend_action(
        action_name: str = "",
        *,
        page_name: str | None = None,
        ocr_text: str | None = None,
    ) -> bool:
        """Return True if an action, page, or OCR text looks like a premium purchase."""
        haystack = f"{action_name} {page_name or ''}".lower()
        if any(kw in haystack for kw in _SPEND_ACTION_KEYWORDS):
            return True
        if ocr_text:
            upper = ocr_text.upper()
            if any(kw in ocr_text or kw in upper for kw in _SPEND_TEXT_KEYWORDS):
                return True
        return False

    def authorize_spend(
        self,
        reason: str,
        *,
        cost: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Check whether a premium spend is allowed; records every decision.

        Returns:
            True if authorized (and increments session spend count), False if blocked.
        """
        meta = dict(metadata or {})
        now = time.monotonic()

        with self._lock:
            if not self.allow_premium_spend:
                event = SpendEvent(
                    timestamp=now,
                    reason=reason,
                    allowed=False,
                    cost=int(cost),
                    block_cause="allow_premium_spend_disabled",
                    metadata=meta,
                )
                self.blocked_events.append(event)
                blocked = True
            elif self.session_spend_count >= self.max_session_spends:
                event = SpendEvent(
                    timestamp=now,
                    reason=reason,
                    allowed=False,
                    cost=int(cost),
                    block_cause=f"session_cap_reached({self.session_spend_count}/{self.max_session_spends})",
                    metadata=meta,
                )
                self.blocked_events.append(event)
                blocked = True
            else:
                self.session_spend_count += 1
                self.total_cost += max(0, int(cost))
                event = SpendEvent(
                    timestamp=now,
                    reason=reason,
                    allowed=True,
                    cost=int(cost),
                    metadata=meta,
                )
                self.approved_events.append(event)
                blocked = False

        if blocked:
            logger.warning(
                "SpendGuard BLOCKED premium spend: reason=%r cause=%s cost=%s",
                reason,
                event.block_cause,
                cost,
            )
            if self._on_block is not None:
                try:
                    self._on_block(event)
                except Exception as exc:
                    logger.warning("SpendGuard on_block callback error: %s", exc)
            return False

        logger.info(
            "SpendGuard approved spend (%d/%d): reason=%r cost=%s",
            self.session_spend_count,
            self.max_session_spends,
            reason,
            cost,
        )
        return True

    def require_spend_allowed(
        self,
        reason: str,
        *,
        cost: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Raise `SpendBlockedError` if the requested spend is not permitted."""
        if not self.authorize_spend(reason, cost=cost, metadata=metadata):
            last = self.blocked_events[-1]
            raise SpendBlockedError(
                f"Premium spend blocked ({last.block_cause}): {reason}"
            )

    def reset_session(self) -> None:
        with self._lock:
            self.session_spend_count = 0
            self.total_cost = 0
            self.blocked_events.clear()
            self.approved_events.clear()

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "allow_premium_spend": self.allow_premium_spend,
                "max_session_spends": self.max_session_spends,
                "session_spend_count": self.session_spend_count,
                "remaining_session_spends": (
                    max(0, self.max_session_spends - self.session_spend_count)
                    if self.allow_premium_spend
                    else 0
                ),
                "total_cost": self.total_cost,
                "blocked_count": len(self.blocked_events),
            }

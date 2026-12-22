"""Host-wide provider budget: real HTTP exchanges and tokens (OWASP API4).

Anonymous session quotas bound agent RUN STARTS; this module bounds what
those runs can actually extract from the paid third-party service: every
real HTTP exchange (retries included) and every reported token is counted
against process-wide hourly budgets. Exhaustion raises BudgetExceeded,
which callers surface as HTTP 429 before starting new work.
"""

import threading
import time
from collections import deque
from typing import Any

DEFAULT_GLOBAL_LLM_EXCHANGES_PER_HOUR = 120
DEFAULT_GLOBAL_TOKEN_BUDGET_PER_HOUR = 200_000


class BudgetExceeded(RuntimeError):
    """Raised before an exchange when a host-wide budget is exhausted.

    ``kind`` names *which* ceiling ("wall", "calls", …) when the raiser knows it,
    so a caller can keep the distinction in its terminal state instead of
    collapsing "the clock ran out" and "the calls ran out" into one code.
    """

    def __init__(self, detail: str, *, kind: str = "") -> None:
        super().__init__(detail)
        self.detail = detail
        self.kind = kind


class GlobalLlmBudget:
    """Thread-safe sliding-window counters for exchanges and tokens."""

    def __init__(
        self,
        *,
        max_exchanges_per_hour: int = DEFAULT_GLOBAL_LLM_EXCHANGES_PER_HOUR,
        max_tokens_per_hour: int = DEFAULT_GLOBAL_TOKEN_BUDGET_PER_HOUR,
    ) -> None:
        self._max_exchanges = max_exchanges_per_hour
        self._max_tokens = max_tokens_per_hour
        self._exchange_times: deque[float] = deque()
        self._token_events: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()

    def check_exchange(self) -> None:
        """Admission control BEFORE a real HTTP call (retries re-check)."""
        now = time.monotonic()
        with self._lock:
            while self._exchange_times and now - self._exchange_times[0] >= 3600.0:
                self._exchange_times.popleft()
            if self._max_exchanges and len(self._exchange_times) >= self._max_exchanges:
                raise BudgetExceeded("模型调用次数已达全局预算上限；请稍后再试。")

    def record_exchange(self, tokens: int | None) -> None:
        """Count one real exchange (success or failure) and its token usage."""
        now = time.monotonic()
        with self._lock:
            self._exchange_times.append(now)
            if tokens is not None and self._max_tokens:
                self._token_events.append((now, int(tokens)))
                while self._token_events and now - self._token_events[0][0] >= 3600.0:
                    self._token_events.popleft()

    def check_token_budget(self) -> None:
        """Refuse NEW work when the trailing-hour token spend is exhausted."""
        now = time.monotonic()
        with self._lock:
            while self._token_events and now - self._token_events[0][0] >= 3600.0:
                self._token_events.popleft()
            spent = sum(t for _, t in self._token_events)
            if self._max_tokens and spent >= self._max_tokens:
                raise BudgetExceeded("Token 消耗已达全局预算上限；请稍后再试。")

    def spent_tokens(self) -> int:
        now = time.monotonic()
        with self._lock:
            while self._token_events and now - self._token_events[0][0] >= 3600.0:
                self._token_events.popleft()
            return sum(t for _, t in self._token_events)

    def exchange_count(self) -> int:
        now = time.monotonic()
        with self._lock:
            while self._exchange_times and now - self._exchange_times[0] >= 3600.0:
                self._exchange_times.popleft()
            return len(self._exchange_times)

    def snapshot(self) -> dict[str, Any]:
        return {
            "exchanges_last_hour": self.exchange_count(),
            "tokens_last_hour": self.spent_tokens(),
            "limits": {
                "max_exchanges_per_hour": self._max_exchanges,
                "max_tokens_per_hour": self._max_tokens,
            },
        }

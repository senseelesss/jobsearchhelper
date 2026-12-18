"""Daily AI spend ledger and hard budget guard.

``BudgetedProvider`` wraps any provider. Before each paid call it compares the
day's recorded spend (Europe/Vienna calendar day) with ``daily_budget_usd`` and
raises ``AIBudgetExceeded`` once the limit is reached; after each successful call
it records the estimated cost in ``ai_spend_ledger``. Agents treat
``AIBudgetExceeded`` as "stop calling the provider", not as a per-item failure.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from job_radar.ai.provider import TokenUsage

GUARDED_METHODS = frozenset(
    {"score", "draft", "rewrite_draft", "advise", "triage", "propose_companies"}
)


class AIBudgetExceeded(RuntimeError):
    """The configured daily AI budget is spent; no further provider calls today."""


def estimated_cost(
    usage: TokenUsage, input_cost_per_million: float, output_cost_per_million: float
) -> float:
    # Same formula as matching._estimated_cost.
    return round(
        usage.input_tokens * input_cost_per_million / 1_000_000
        + usage.output_tokens * output_cost_per_million / 1_000_000,
        8,
    )


def budget_day(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(ZoneInfo("Europe/Vienna")).date().isoformat()


def _usage_of(result: Any) -> TokenUsage:
    usage = getattr(result, "usage", None)
    if usage is None and isinstance(result, tuple):
        usage = next((item for item in result if isinstance(item, TokenUsage)), None)
    return usage if isinstance(usage, TokenUsage) else TokenUsage()


class BudgetedProvider:
    def __init__(
        self,
        inner: Any,
        repository: Any,
        *,
        daily_budget_usd: float | None = None,
        input_cost_per_million: float = 0,
        output_cost_per_million: float = 0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._inner = inner
        self._repository = repository
        self._budget = daily_budget_usd
        self._prices = (input_cost_per_million, output_cost_per_million)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def inner(self) -> Any:
        return self._inner

    def remaining_usd(self) -> float | None:
        if self._budget is None:
            return None
        spent = self._repository.ai_spend_for_day(budget_day(self._clock()))
        return max(0.0, self._budget - spent)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self._inner, name)
        if name in GUARDED_METHODS and callable(value):
            return self._guard(name, value)
        return value

    def _guard(self, name: str, method: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            day = budget_day(self._clock())
            if self._budget is not None:
                spent = self._repository.ai_spend_for_day(day)
                if spent >= self._budget:
                    raise AIBudgetExceeded(
                        f"AI daily budget reached (${spent:.4f} of ${self._budget:.4f})"
                    )
            result = method(*args, **kwargs)
            usage = _usage_of(result)
            self._repository.record_ai_spend(
                {
                    "entry_id": uuid.uuid4().hex,
                    "day": day,
                    "operation": name,
                    "model": str(getattr(self._inner, "model", "")),
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "estimated_cost_usd": estimated_cost(usage, *self._prices),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            return result

        return call


def budgeted(
    provider: Any,
    repository: Any,
    daily_budget_usd: float | None,
    input_cost_per_million: float = 0,
    output_cost_per_million: float = 0,
) -> Any:
    """Wrap once; ``None`` providers and already wrapped providers pass through."""
    if provider is None or isinstance(provider, BudgetedProvider):
        return provider
    return BudgetedProvider(
        provider,
        repository,
        daily_budget_usd=daily_budget_usd,
        input_cost_per_million=input_cost_per_million,
        output_cost_per_million=output_cost_per_million,
    )


class StageTimeBudgetExceeded(AIBudgetExceeded):
    """The serverless stage's time budget is spent; resume in a later invocation."""


class DeadlineProvider:
    """Refuse new paid calls once a monotonic deadline has passed.

    Subclassing ``AIBudgetExceeded`` makes every agent stop calling the provider
    without marking items failed, exactly as for the money budget.
    """

    def __init__(self, inner: Any, deadline: float, clock: Callable[[], float]) -> None:
        self._inner = inner
        self._deadline = deadline
        self._clock = clock

    @property
    def inner(self) -> Any:
        return self._inner

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self._inner, name)
        if name in GUARDED_METHODS and callable(value):
            def call(*args: Any, **kwargs: Any) -> Any:
                if self._clock() >= self._deadline:
                    raise StageTimeBudgetExceeded("Stage time budget reached; continue later")
                return value(*args, **kwargs)

            return call
        return value


def with_deadline(provider: Any, deadline: float | None, clock: Callable[[], float]) -> Any:
    if provider is None or deadline is None:
        return provider
    return DeadlineProvider(provider, deadline, clock)

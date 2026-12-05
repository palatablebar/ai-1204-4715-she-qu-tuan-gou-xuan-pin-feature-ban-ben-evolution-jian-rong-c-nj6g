"""Public contracts for timeout circuit breaking and static hot-selling fallback."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from grocery_feat_mesh.repurchase_rank.contracts import ScoredSkuItem


class CushionConflictError(RuntimeError):
    """Raised when updating cushion switch state with a stale lock_version."""


# Serving paths of the budget degradation ladder (TRAP-61).
SERVING_PATH_FULL_WINDOW = "full_window"
SERVING_PATH_FAST_7D = "fast_path_7d"
SERVING_PATH_STATIC_FALLBACK = "static_fallback"
VALID_SERVING_PATHS = frozenset(
    {SERVING_PATH_FULL_WINDOW, SERVING_PATH_FAST_7D, SERVING_PATH_STATIC_FALLBACK}
)

# serving_mode values emitted on FallbackDecision.
SERVING_MODE_ONLINE_RANKED = "online_ranked"
SERVING_MODE_ONLINE_FAST_PATH = "online_ranked_fast_path"
SERVING_MODE_STATIC_FALLBACK = "static_fallback"

_SERVING_MODE_TO_PATH = {
    SERVING_MODE_ONLINE_RANKED: SERVING_PATH_FULL_WINDOW,
    SERVING_MODE_ONLINE_FAST_PATH: SERVING_PATH_FAST_7D,
    SERVING_MODE_STATIC_FALLBACK: SERVING_PATH_STATIC_FALLBACK,
}


@dataclass(frozen=True)
class CushionPolicy:
    switch_key: str = "global_selection_cushion"
    timeout_budget_ms: float = 180.0
    max_missing_ratio: float = 0.35
    consecutive_failures_to_open: int = 2
    default_top_k: int = 5

    def validate(self) -> None:
        if self.timeout_budget_ms <= 0.0:
            raise ValueError("timeout_budget_ms must be positive")
        if not (0.0 <= self.max_missing_ratio <= 1.0):
            raise ValueError("max_missing_ratio must be within [0.0, 1.0]")
        if self.consecutive_failures_to_open <= 0:
            raise ValueError("consecutive_failures_to_open must be positive")


@dataclass(frozen=True)
class CushionState:
    switch_key: str
    mode: str
    timeout_budget_ms: float
    max_missing_ratio: float
    consecutive_failures: int
    reason: str
    lock_version: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> CushionState:
        return cls(
            switch_key=str(rec["switch_key"]),
            mode=str(rec["mode"]),
            timeout_budget_ms=float(rec["timeout_budget_ms"]),
            max_missing_ratio=float(rec["max_missing_ratio"]),
            consecutive_failures=int(rec["consecutive_failures"]),
            reason=str(rec["reason"]),
            lock_version=int(rec["lock_version"]),
            updated_at=str(rec["updated_at"]),
        )


@dataclass(frozen=True)
class StaticFallbackSku:
    sku_id: str
    title: str
    region: str
    tier: str = "all"
    hot_score: float = 0.80
    unit_price_fen: int = 1990

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StaticFallbackSku:
        return cls(
            sku_id=str(raw["sku_id"]),
            title=str(raw["title"]),
            region=str(raw.get("region", "all")),
            tier=str(raw.get("tier", "all")),
            hot_score=float(raw.get("hot_score", 0.80)),
            unit_price_fen=int(raw.get("unit_price_fen", 1990)),
        )


@dataclass(frozen=True)
class FeatureFetchTelemetry:
    fetch_latency_ms: float
    missing_feature_ratio: float
    timed_out: bool = False
    region: str = "east_china"
    tier: str = "all"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FastPathPolicy:
    """Tunables for the 7-day lightweight fast path and the phase-cost model (TRAP-61)."""

    light_window_days: int = 7
    full_window_days: int = 30
    repurchase_decay_14d: float = 0.92
    repurchase_decay_30d: float = 0.84
    redemption_carryover: float = 0.98
    gmv_scale_30d: float = 3.6
    migrate_base_ms: float = 6.0
    migrate_ms_per_sku: float = 0.8
    score_base_ms: float = 4.0
    score_ms_per_sku: float = 0.6

    def validate(self) -> None:
        if self.light_window_days <= 0 or self.full_window_days <= 0:
            raise ValueError("fast-path window days must be positive")
        if self.light_window_days >= self.full_window_days:
            raise ValueError("light_window_days must be smaller than full_window_days")
        for name in ("repurchase_decay_14d", "repurchase_decay_30d", "redemption_carryover"):
            factor = getattr(self, name)
            if not (0.0 < factor <= 1.0):
                raise ValueError(f"{name} must be within (0.0, 1.0], got {factor}")
        if self.gmv_scale_30d <= 0.0:
            raise ValueError("gmv_scale_30d must be positive")
        for name in ("migrate_base_ms", "migrate_ms_per_sku", "score_base_ms", "score_ms_per_sku"):
            if getattr(self, name) < 0.0:
                raise ValueError(f"{name} must be non-negative")

    @property
    def window_cost_ratio(self) -> float:
        return self.light_window_days / self.full_window_days

    def estimate_migrate_ms(self, sku_count: int) -> float:
        return self.migrate_base_ms + self.migrate_ms_per_sku * max(0, sku_count)

    def estimate_score_ms(self, sku_count: int) -> float:
        return self.score_base_ms + self.score_ms_per_sku * max(0, sku_count)


@dataclass(frozen=True)
class LadderPlan:
    """Entry-level serving-path decision of the budget degradation ladder (TRAP-61)."""

    serving_path: str
    reason: str
    budget_ms: float
    estimated_full_ms: float
    estimated_fast_ms: float
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FallbackDecision:
    captain_id: str
    serving_mode: str
    status_code: str
    degraded: bool
    reason: str
    items: tuple[ScoredSkuItem, ...]
    switch_mode: str
    switch_lock_version: int
    fetch_latency_ms: float
    missing_feature_ratio: float
    serving_path: str = ""
    precision_loss: float = -1.0

    def resolved_serving_path(self) -> str:
        if self.serving_path:
            return self.serving_path
        return _SERVING_MODE_TO_PATH.get(self.serving_mode, SERVING_PATH_FULL_WINDOW)

    def resolved_precision_loss(self) -> float:
        """0.0 = full fidelity, 1.0 = personalization fully dropped (static fallback)."""
        if self.precision_loss >= 0.0:
            return self.precision_loss
        return 1.0 if self.resolved_serving_path() == SERVING_PATH_STATIC_FALLBACK else 0.0

    def top_sku_ids(self) -> list[str]:
        return [item.sku_id for item in self.items]

    def to_dict(self) -> dict[str, Any]:
        return {
            "captain_id": self.captain_id,
            "serving_mode": self.serving_mode,
            "status_code": self.status_code,
            "degraded": self.degraded,
            "reason": self.reason,
            "items": [item.to_dict() for item in self.items],
            "switch_mode": self.switch_mode,
            "switch_lock_version": self.switch_lock_version,
            "fetch_latency_ms": self.fetch_latency_ms,
            "missing_feature_ratio": self.missing_feature_ratio,
            "serving_path": self.resolved_serving_path(),
            "precision_loss": self.resolved_precision_loss(),
        }

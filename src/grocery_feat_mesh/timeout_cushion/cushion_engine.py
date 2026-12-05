"""Circuit breaker decision engine and static hot-selling fallback selector."""

from __future__ import annotations

from typing import Iterable, Mapping

from grocery_feat_mesh.repurchase_rank.contracts import RankingOutcome, ScoredSkuItem
from grocery_feat_mesh.timeout_cushion.contracts import (
    SERVING_PATH_FAST_7D,
    SERVING_PATH_FULL_WINDOW,
    SERVING_PATH_STATIC_FALLBACK,
    CushionPolicy,
    CushionState,
    FeatureFetchTelemetry,
    LadderPlan,
    StaticFallbackSku,
)

VALID_SWITCH_MODES = frozenset({"normal", "forced_fallback", "circuit_open"})


def validate_switch_mode(mode: str) -> str:
    clean = mode.strip().lower()
    if clean not in VALID_SWITCH_MODES:
        raise ValueError(f"Unsupported cushion switch mode '{mode}'; expected one of {sorted(VALID_SWITCH_MODES)}")
    return clean


def plan_serving_ladder(
    budget_ms: float,
    estimated_full_ms: float,
    estimated_fast_ms: float,
    cache_hit: bool = False,
) -> LadderPlan:
    """Pick the serving path *before* running the 30-day scan and full ranking (TRAP-61).

    Ladder: full 30-day window -> 7-day lightweight fast path (personalized, current
    contract version) -> static hot-selling fallback. Static fallback is chosen only
    when even the fast path estimate cannot fit the remaining response budget.
    """
    if budget_ms <= 0.0:
        return LadderPlan(
            serving_path=SERVING_PATH_STATIC_FALLBACK,
            reason=f"budget_exhausted:non_positive_budget:{budget_ms:.1f}ms",
            budget_ms=budget_ms,
            estimated_full_ms=estimated_full_ms,
            estimated_fast_ms=estimated_fast_ms,
            cache_hit=cache_hit,
        )
    if estimated_full_ms <= budget_ms:
        origin = "cache_hit" if cache_hit else "full_scan"
        return LadderPlan(
            serving_path=SERVING_PATH_FULL_WINDOW,
            reason=f"full_window_within_budget:{origin}:{estimated_full_ms:.1f}ms<={budget_ms:.1f}ms",
            budget_ms=budget_ms,
            estimated_full_ms=estimated_full_ms,
            estimated_fast_ms=estimated_fast_ms,
            cache_hit=cache_hit,
        )
    if estimated_fast_ms <= budget_ms:
        return LadderPlan(
            serving_path=SERVING_PATH_FAST_7D,
            reason=(
                f"budget_truncated_window:full_est_{estimated_full_ms:.1f}ms>"
                f"budget_{budget_ms:.1f}ms"
            ),
            budget_ms=budget_ms,
            estimated_full_ms=estimated_full_ms,
            estimated_fast_ms=estimated_fast_ms,
            cache_hit=cache_hit,
        )
    return LadderPlan(
        serving_path=SERVING_PATH_STATIC_FALLBACK,
        reason=(
            f"budget_exhausted:fast_est_{estimated_fast_ms:.1f}ms>budget_{budget_ms:.1f}ms"
        ),
        budget_ms=budget_ms,
        estimated_full_ms=estimated_full_ms,
        estimated_fast_ms=estimated_fast_ms,
        cache_hit=cache_hit,
    )


def compute_fast_path_precision_loss(
    compensated_fields: Iterable[str],
    version_weights: Mapping[str, float],
) -> float:
    """Share of ranking weight mass carried by compensated (estimated, not measured) fields."""
    total = math_fsum_abs(version_weights.values())
    if total <= 0.0:
        return 0.0
    lost = math_fsum_abs(
        version_weights[field] for field in compensated_fields if field in version_weights
    )
    return round(min(1.0, lost / total), 6)


def math_fsum_abs(values: Iterable[float]) -> float:
    return sum(abs(float(v)) for v in values)


def decide_ladder_outcome(
    state: CushionState,
    telemetry: FeatureFetchTelemetry,
    online_outcome: RankingOutcome | None,
    ladder: LadderPlan | None,
) -> tuple[bool, str, bool, str]:
    """Return (degrade_to_static, reason, counts_as_failure, executed_path).

    The ladder plan governs the budget-driven path; persisted switch overrides and
    data-quality guards still take precedence over a planned fast path, and an actual
    fast-path overrun falls through to static fallback (only when the fast path also
    cannot meet the budget).
    """
    if ladder is not None and ladder.serving_path == SERVING_PATH_STATIC_FALLBACK:
        return True, ladder.reason, True, SERVING_PATH_STATIC_FALLBACK

    if ladder is not None and ladder.serving_path == SERVING_PATH_FAST_7D:
        if state.mode == "forced_fallback":
            return True, f"switch_forced_fallback:{state.reason}", False, SERVING_PATH_STATIC_FALLBACK
        if state.mode == "circuit_open":
            return True, f"circuit_breaker_open:{state.reason}", False, SERVING_PATH_STATIC_FALLBACK
        if telemetry.timed_out or telemetry.fetch_latency_ms > state.timeout_budget_ms:
            return (
                True,
                f"fast_path_overrun:{telemetry.fetch_latency_ms:.1f}ms>{state.timeout_budget_ms:.1f}ms",
                True,
                SERVING_PATH_STATIC_FALLBACK,
            )
        if telemetry.missing_feature_ratio > state.max_missing_ratio:
            return (
                True,
                f"missing_feature_ratio_exceeded:{telemetry.missing_feature_ratio:.3f}>{state.max_missing_ratio:.3f}",
                True,
                SERVING_PATH_STATIC_FALLBACK,
            )
        if online_outcome is None or online_outcome.status_code != "OK" or not online_outcome.items:
            code = "NO_ONLINE_OUTCOME" if online_outcome is None else online_outcome.status_code
            return True, f"online_ranking_unavailable:{code}", True, SERVING_PATH_STATIC_FALLBACK
        return False, ladder.reason, False, SERVING_PATH_FAST_7D

    degrade, reason, counts_as_failure = should_trigger_fallback(state, telemetry, online_outcome)
    return degrade, reason, counts_as_failure, SERVING_PATH_FULL_WINDOW


def should_trigger_fallback(
    state: CushionState,
    telemetry: FeatureFetchTelemetry,
    online_outcome: RankingOutcome | None,
) -> tuple[bool, str, bool]:
    """Return (degrade_now, reason, counts_as_failure) for incoming online serving attempt."""
    if state.mode == "forced_fallback":
        return True, f"switch_forced_fallback:{state.reason}", False
    if state.mode == "circuit_open":
        return True, f"circuit_breaker_open:{state.reason}", False
    if telemetry.timed_out or telemetry.fetch_latency_ms > state.timeout_budget_ms:
        return (
            True,
            f"feature_fetch_timeout:{telemetry.fetch_latency_ms:.1f}ms>{state.timeout_budget_ms:.1f}ms",
            True,
        )
    if telemetry.missing_feature_ratio > state.max_missing_ratio:
        return (
            True,
            f"missing_feature_ratio_exceeded:{telemetry.missing_feature_ratio:.3f}>{state.max_missing_ratio:.3f}",
            True,
        )
    if online_outcome is None or online_outcome.status_code != "OK" or not online_outcome.items:
        code = "NO_ONLINE_OUTCOME" if online_outcome is None else online_outcome.status_code
        return True, f"online_ranking_unavailable:{code}", True
    return False, "online_healthy", False


def select_static_fallback_items(
    catalog: Iterable[StaticFallbackSku],
    region: str,
    tier: str,
    top_k: int,
    schema_version: str = "static_fallback",
) -> tuple[ScoredSkuItem, ...]:
    """Filter and deterministically rank static hot-selling fallback SKUs for degraded mode."""
    if top_k <= 0:
        raise ValueError(f"top_k must be positive, got {top_k}")
    pool = list(catalog)
    regional = [
        item
        for item in pool
        if (item.region == region or item.region == "all")
        and (item.tier == tier or item.tier == "all")
    ]
    chosen = regional if regional else [item for item in pool if item.region == "all"]
    chosen.sort(key=lambda item: (-item.hot_score, item.sku_id))

    return tuple(
        ScoredSkuItem(
            rank=idx,
            sku_id=item.sku_id,
            title=item.title,
            propensity_score=round(item.hot_score, 6),
            raw_logit=round(item.hot_score, 6),
            schema_version=schema_version,
            source="static_hot_fallback",
            feature_contributions={"static_hot_score": round(item.hot_score, 6)},
        )
        for idx, item in enumerate(chosen[:top_k], start=1)
    )


def compute_next_switch_state(
    state: CushionState,
    counts_as_failure: bool,
    reason: str,
    policy: CushionPolicy,
) -> tuple[str, int, str]:
    """Compute next persisted (mode, consecutive_failures, reason) after a serving request."""
    if state.mode == "forced_fallback":
        return state.mode, state.consecutive_failures, state.reason
    if counts_as_failure:
        next_failures = state.consecutive_failures + 1
        if next_failures >= policy.consecutive_failures_to_open:
            return "circuit_open", next_failures, f"tripped_after_{next_failures}_failures:{reason}"
        return "normal", next_failures, reason
    if state.mode == "normal" and state.consecutive_failures > 0:
        return "normal", 0, "recovered_online"
    return state.mode, state.consecutive_failures, state.reason

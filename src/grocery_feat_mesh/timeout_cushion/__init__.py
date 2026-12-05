"""Timeout and missing-feature circuit breaker with static hot-selling fallback catalog."""

from grocery_feat_mesh.timeout_cushion.contracts import (
    SERVING_PATH_FAST_7D,
    SERVING_PATH_FULL_WINDOW,
    SERVING_PATH_STATIC_FALLBACK,
    VALID_SERVING_PATHS,
    CushionConflictError,
    CushionPolicy,
    CushionState,
    FallbackDecision,
    FastPathPolicy,
    FeatureFetchTelemetry,
    LadderPlan,
    StaticFallbackSku,
)
from grocery_feat_mesh.timeout_cushion.cushion_engine import (
    compute_fast_path_precision_loss,
    plan_serving_ladder,
)
from grocery_feat_mesh.timeout_cushion.service import TimeoutCushionService

__all__ = [
    "CushionConflictError",
    "CushionPolicy",
    "CushionState",
    "FallbackDecision",
    "FastPathPolicy",
    "FeatureFetchTelemetry",
    "LadderPlan",
    "SERVING_PATH_FAST_7D",
    "SERVING_PATH_FULL_WINDOW",
    "SERVING_PATH_STATIC_FALLBACK",
    "StaticFallbackSku",
    "TimeoutCushionService",
    "VALID_SERVING_PATHS",
    "compute_fast_path_precision_loss",
    "plan_serving_ladder",
]

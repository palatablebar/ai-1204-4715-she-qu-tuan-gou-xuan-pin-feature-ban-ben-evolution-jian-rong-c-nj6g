"""Deterministic long-cycle feature compensation for the 7-day lightweight fast path (TRAP-61).

Truncating the observation window without compensation would silently zero the long-cycle
repurchase signals and distort the ranking. This engine rebuilds honest estimates of the
long-window contract fields from the *measured* 7-day features using explicit, config-driven
calibration factors, and reports exactly which fields were estimated so the lineage voucher
can record the precision loss.
"""

from __future__ import annotations

from typing import Mapping

from grocery_feat_mesh.transform_migrator.contracts import CompensationReport

# Contract fields that the 7-day light extraction cannot measure and must estimate.
LONG_CYCLE_COMPENSATED_FIELDS: tuple[str, ...] = (
    "repurchase_rate_14d",
    "repurchase_rate_30d",
    "redemption_rate_14d",
    "gmv_sum_30d",
)

# Fields carried through untouched because the fast path measures them directly
# (7d window) or they are exact static catalog attributes.
FAST_PATH_MEASURED_FIELDS: tuple[str, ...] = (
    "repurchase_rate_7d",
    "commission_rate",
    "freshness_margin",
    "unit_price_fen",
)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def compensate_long_cycle_features(
    measured_map: Mapping[str, float],
    *,
    light_window_days: int = 7,
    repurchase_decay_14d: float = 0.92,
    repurchase_decay_30d: float = 0.84,
    redemption_carryover: float = 0.98,
    gmv_scale_30d: float = 3.6,
) -> tuple[dict[str, float], CompensationReport]:
    """Estimate long-cycle contract fields from measured 7-day features.

    Returns the completed raw feature map plus a :class:`CompensationReport` listing
    measured vs compensated fields and the calibration factors actually applied.
    """
    if light_window_days <= 0:
        raise ValueError(f"light_window_days must be positive, got {light_window_days}")
    for name, factor in (
        ("repurchase_decay_14d", repurchase_decay_14d),
        ("repurchase_decay_30d", repurchase_decay_30d),
        ("redemption_carryover", redemption_carryover),
    ):
        if not (0.0 < factor <= 1.0):
            raise ValueError(f"{name} must be within (0.0, 1.0], got {factor}")
    if gmv_scale_30d <= 0.0:
        raise ValueError(f"gmv_scale_30d must be positive, got {gmv_scale_30d}")

    r7 = _clamp01(float(measured_map.get("repurchase_rate_7d", 0.0)))
    red7 = _clamp01(float(measured_map.get("redemption_rate_7d", 0.0)))
    gmv7 = max(0.0, float(measured_map.get("gmv_sum_7d", 0.0)))

    completed = {str(k): float(v) for k, v in measured_map.items()}
    completed["repurchase_rate_14d"] = round(_clamp01(r7 * repurchase_decay_14d), 6)
    completed["repurchase_rate_30d"] = round(_clamp01(r7 * repurchase_decay_30d), 6)
    completed["redemption_rate_14d"] = round(_clamp01(red7 * redemption_carryover), 6)
    completed["gmv_sum_30d"] = round(gmv7 * gmv_scale_30d, 4)

    measured_fields = tuple(f for f in FAST_PATH_MEASURED_FIELDS if f in measured_map)
    report = CompensationReport(
        light_window_days=int(light_window_days),
        measured_fields=measured_fields,
        compensated_fields=LONG_CYCLE_COMPENSATED_FIELDS,
        factors={
            "repurchase_decay_14d": float(repurchase_decay_14d),
            "repurchase_decay_30d": float(repurchase_decay_30d),
            "redemption_carryover": float(redemption_carryover),
            "gmv_scale_30d": float(gmv_scale_30d),
        },
    )
    return completed, report

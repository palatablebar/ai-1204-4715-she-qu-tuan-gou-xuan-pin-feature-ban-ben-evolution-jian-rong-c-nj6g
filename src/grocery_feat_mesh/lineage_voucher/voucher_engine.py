"""Deterministic lineage voucher hashing and cross-module version consistency verification."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any, Iterable

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.lineage_voucher.contracts import (
    LineageVoucher,
    ReconciliationAnomaly,
    ReconciliationReport,
)
from grocery_feat_mesh.timeout_cushion.contracts import (
    SERVING_PATH_FAST_7D,
    SERVING_PATH_FULL_WINDOW,
    SERVING_PATH_STATIC_FALLBACK,
    VALID_SERVING_PATHS,
    CushionState,
)


def compute_voucher_digest(
    captain_id: str,
    contract_id: str,
    schema_version: str,
    schema_fingerprint: str,
    transform_digest: str,
    cache_status: str,
    serving_mode: str,
    fallback_reason: str,
    top_skus: Iterable[str],
    serving_path: str = SERVING_PATH_FULL_WINDOW,
    precision_loss: float = 0.0,
) -> str:
    payload = {
        "captain_id": captain_id,
        "contract_id": contract_id,
        "schema_version": schema_version,
        "schema_fingerprint": schema_fingerprint,
        "transform_digest": transform_digest,
        "cache_status": cache_status,
        "serving_mode": serving_mode,
        "fallback_reason": fallback_reason,
        "top_skus": list(top_skus),
        "serving_path": serving_path,
        "precision_loss": round(float(precision_loss), 6),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def verify_voucher_integrity(voucher: LineageVoucher) -> bool:
    expected = compute_voucher_digest(
        captain_id=voucher.captain_id,
        contract_id=voucher.contract_id,
        schema_version=voucher.schema_version,
        schema_fingerprint=voucher.schema_fingerprint,
        transform_digest=voucher.transform_digest,
        cache_status=voucher.cache_status,
        serving_mode=voucher.serving_mode,
        fallback_reason=voucher.fallback_reason,
        top_skus=voucher.top_skus,
        serving_path=voucher.serving_path,
        precision_loss=voucher.precision_loss,
    )
    return expected == voucher.voucher_digest


def reconcile_mesh_state(
    active_contract: FeatureContractVersion,
    cushion_state: CushionState,
    vouchers: Iterable[LineageVoucher],
    cache_entries: Iterable[dict[str, Any]],
    known_contracts: Iterable[FeatureContractVersion] | None = None,
) -> ReconciliationReport:
    """Audit vouchers, active cache entries, and contract versions for cross-module drift."""
    voucher_list = [v for v in vouchers if v.contract_id == active_contract.contract_id]
    cache_list = [c for c in cache_entries if c.get("contract_id") == active_contract.contract_id]

    known_fp_by_ver: dict[str, str] = {
        active_contract.schema_version: active_contract.schema_fingerprint
    }
    for item in known_contracts or ():
        if item.contract_id == active_contract.contract_id:
            known_fp_by_ver[item.schema_version] = item.schema_fingerprint

    anomalies: list[ReconciliationAnomaly] = []
    version_counts: Counter[str] = Counter()
    degraded_count = 0
    fast_path_count = 0

    for v in voucher_list:
        version_counts[v.schema_version] += 1
        if v.serving_mode == "static_fallback":
            degraded_count += 1
            if not v.fallback_reason:
                anomalies.append(
                    ReconciliationAnomaly(
                        code="UNEXPLAINED_FALLBACK",
                        severity="high",
                        subject_id=v.voucher_id,
                        detail="Degraded voucher missing fallback_reason",
                    )
                )
        if v.serving_path == SERVING_PATH_FAST_7D:
            fast_path_count += 1
        if v.serving_path not in VALID_SERVING_PATHS:
            anomalies.append(
                ReconciliationAnomaly(
                    code="UNKNOWN_SERVING_PATH",
                    severity="high",
                    subject_id=v.voucher_id,
                    detail=f"Voucher references unknown serving_path '{v.serving_path}'",
                )
            )
        elif (
            (v.serving_path == SERVING_PATH_FULL_WINDOW and v.precision_loss != 0.0)
            or (v.serving_path == SERVING_PATH_FAST_7D and not 0.0 < v.precision_loss < 1.0)
            or (v.serving_path == SERVING_PATH_STATIC_FALLBACK and v.precision_loss != 1.0)
        ):
            anomalies.append(
                ReconciliationAnomaly(
                    code="PRECISION_LOSS_MISMATCH",
                    severity="medium",
                    subject_id=v.voucher_id,
                    detail=(
                        f"precision_loss {v.precision_loss} inconsistent with "
                        f"serving_path '{v.serving_path}'"
                    ),
                )
            )
        if not verify_voucher_integrity(v):
            anomalies.append(
                ReconciliationAnomaly(
                    code="DIGEST_TAMPERED",
                    severity="critical",
                    subject_id=v.voucher_id,
                    detail="Lineage voucher SHA-256 digest mismatch",
                )
            )
        expected_fp = known_fp_by_ver.get(v.schema_version)
        if expected_fp is None:
            anomalies.append(
                ReconciliationAnomaly(
                    code="UNKNOWN_SCHEMA_VERSION",
                    severity="high",
                    subject_id=v.voucher_id,
                    detail=f"Voucher references unregistered schema_version '{v.schema_version}'",
                )
            )
        elif expected_fp != v.schema_fingerprint:
            anomalies.append(
                ReconciliationAnomaly(
                    code="SCHEMA_FINGERPRINT_DRIFT",
                    severity="critical",
                    subject_id=v.voucher_id,
                    detail=f"Voucher fingerprint {v.schema_fingerprint} != registered {expected_fp}",
                )
            )

    for entry in cache_list:
        if entry.get("invalidated"):
            continue
        if (
            entry.get("schema_version") != active_contract.schema_version
            or entry.get("schema_fingerprint") != active_contract.schema_fingerprint
        ):
            anomalies.append(
                ReconciliationAnomaly(
                    code="STALE_ACTIVE_CACHE_ENTRY",
                    severity="medium",
                    subject_id=str(entry.get("cache_key", "")),
                    detail=(
                        f"Non-invalidated cache entry holds {entry.get('schema_version')} "
                        f"while active contract is {active_contract.schema_version}"
                    ),
                )
            )

    return ReconciliationReport(
        contract_id=active_contract.contract_id,
        active_schema_version=active_contract.schema_version,
        active_schema_fingerprint=active_contract.schema_fingerprint,
        cushion_mode=cushion_state.mode,
        total_vouchers_checked=len(voucher_list),
        total_cache_entries_checked=len(cache_list),
        consistent=not anomalies,
        degraded_voucher_count=degraded_count,
        version_distribution=dict(sorted(version_counts.items())),
        fast_path_voucher_count=fast_path_count,
        anomalies=tuple(anomalies),
    )

"""Command-line interface and runtime orchestrator for grocery_feat_mesh."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from grocery_feat_mesh.contract_catalog.contracts import (
    ContractUpgradeRequest,
    FeatureFieldSpec,
    OptimisticLockError,
    WindowOverlapError,
)
from grocery_feat_mesh.contract_catalog.service import ContractCatalogService
from grocery_feat_mesh.core.mesh_vault import MeshVault
from grocery_feat_mesh.lineage_voucher.service import LineageVoucherService
from grocery_feat_mesh.repurchase_rank.contracts import CandidateSkuMeta, EvalQueryRecord
from grocery_feat_mesh.repurchase_rank.service import RepurchaseRankService
from grocery_feat_mesh.staleness_guard.contracts import CachePolicy
from grocery_feat_mesh.staleness_guard.service import StalenessGuardService
from grocery_feat_mesh.timeout_cushion.contracts import (
    SERVING_PATH_FAST_7D,
    SERVING_PATH_FULL_WINDOW,
    SERVING_PATH_STATIC_FALLBACK,
    CushionConflictError,
    CushionPolicy,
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
from grocery_feat_mesh.transform_migrator.compensation_engine import (
    compensate_long_cycle_features,
)
from grocery_feat_mesh.transform_migrator.contracts import TransformConfig
from grocery_feat_mesh.transform_migrator.service import TransformMigratorService
from grocery_feat_mesh.window_extractor.contracts import OrderEvent
from grocery_feat_mesh.window_extractor.service import WindowExtractorService

DEFAULT_CONTRACT_ID = "captain_selection_core"


def locate_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_json_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class FeatureMeshRuntime:
    """Wires all 7 independent business subsystems over a shared SQLite WAL MeshVault."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        policy_path: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        root = locate_project_root()
        self.policy_path = Path(policy_path) if policy_path else (root / "configs" / "mesh_policy.json")
        self.sample_dir = Path(sample_dir) if sample_dir else (root / "sample_data")
        self.policy = load_json_file(self.policy_path) if self.policy_path.is_file() else {}

        self.vault = MeshVault(db_path)
        self.catalog = ContractCatalogService(self.vault)
        self.extractor = WindowExtractorService(self.vault)
        self.migrator = TransformMigratorService()

        cache_cfg = self.policy.get("cache_policy", {})
        self.staleness = StalenessGuardService(
            self.vault,
            policy=CachePolicy(
                ttl_seconds=int(cache_cfg.get("ttl_seconds", 900)),
                reject_on_contract_change=bool(cache_cfg.get("reject_on_contract_change", True)),
                reject_on_transform_change=bool(cache_cfg.get("reject_on_transform_change", True)),
            ),
        )
        self.ranker = RepurchaseRankService(
            version_weights=self.policy.get("ranking_weights")
        )
        cushion_cfg = self.policy.get("cushion_policy", {})
        self.cushion = TimeoutCushionService(
            self.vault,
            policy=CushionPolicy(
                timeout_budget_ms=float(cushion_cfg.get("timeout_budget_ms", 180.0)),
                max_missing_ratio=float(cushion_cfg.get("max_missing_ratio", 0.35)),
                consecutive_failures_to_open=int(cushion_cfg.get("consecutive_failures_to_open", 2)),
                default_top_k=int(cushion_cfg.get("default_top_k", 5)),
            ),
        )
        fp_cfg = self.policy.get("fast_path_policy", {})
        self.fast_path_policy = FastPathPolicy(
            light_window_days=int(fp_cfg.get("light_window_days", 7)),
            full_window_days=int(fp_cfg.get("full_window_days", 30)),
            repurchase_decay_14d=float(fp_cfg.get("repurchase_decay_14d", 0.92)),
            repurchase_decay_30d=float(fp_cfg.get("repurchase_decay_30d", 0.84)),
            redemption_carryover=float(fp_cfg.get("redemption_carryover", 0.98)),
            gmv_scale_30d=float(fp_cfg.get("gmv_scale_30d", 3.6)),
            migrate_base_ms=float(fp_cfg.get("migrate_base_ms", 6.0)),
            migrate_ms_per_sku=float(fp_cfg.get("migrate_ms_per_sku", 0.8)),
            score_base_ms=float(fp_cfg.get("score_base_ms", 4.0)),
            score_ms_per_sku=float(fp_cfg.get("score_ms_per_sku", 0.6)),
        )
        self.fast_path_policy.validate()
        self.vouchers = LineageVoucherService(self.vault)
        self.candidate_catalog: dict[str, CandidateSkuMeta] = {}
        self.default_as_of: str = "2026-03-20T00:00:00Z"
        self.active_transform_config: TransformConfig = TransformConfig(
            source_version="v1",
            target_version="v1",
            clip_zscore=float(self.policy.get("transform_policy", {}).get("clip_zscore", 6.0)),
            zero_variance_eps=float(
                self.policy.get("transform_policy", {}).get("zero_variance_eps", 1e-12)
            ),
        )

    def close(self) -> None:
        self.vault.close()

    def bootstrap_baseline(self) -> dict[str, Any]:
        baseline_file = self.sample_dir / "community_baseline_catalog.json"
        data = load_json_file(baseline_file)
        self.default_as_of = str(data.get("default_as_of", self.default_as_of))

        c_raw = data["contract_v1"]
        if self.catalog.get_contract(c_raw["contract_id"], c_raw["schema_version"]) is None:
            fields = [FeatureFieldSpec.from_dict(f) for f in c_raw["fields"]]
            self.catalog.register_contract(
                contract_id=c_raw["contract_id"],
                schema_version=c_raw["schema_version"],
                effective_from=c_raw["effective_from"],
                effective_to=c_raw["effective_to"],
                fields=fields,
                description=c_raw.get("description", ""),
            )

        orders = [OrderEvent.from_dict(item) for item in data["order_logs"]]
        ingested = self.extractor.ingest_order_logs(orders)

        fallback_items = [
            StaticFallbackSku.from_dict(item) for item in data["static_fallback_catalog"]
        ]
        fb_count = self.cushion.register_static_fallback(fallback_items)

        self.candidate_catalog = {
            str(item["sku_id"]): CandidateSkuMeta.from_dict(item)
            for item in data["candidates"]
        }
        return {
            "contract_id": c_raw["contract_id"],
            "orders_ingested": ingested,
            "fallback_skus_registered": fb_count,
            "candidates_loaded": len(self.candidate_catalog),
            "default_as_of": self.default_as_of,
        }

    def _sku_attributes(self, sku_ids: list[str]) -> dict[str, dict[str, float]]:
        attrs: dict[str, dict[str, float]] = {}
        for sku_id in sku_ids:
            meta = self.candidate_catalog.get(sku_id)
            if meta is not None:
                attrs[sku_id] = {
                    "commission_rate": meta.commission_rate,
                    "freshness_margin": meta.freshness_margin,
                    "unit_price_fen": float(meta.unit_price_fen),
                }
        return attrs

    def recommend_captain(
        self,
        captain_id: str,
        as_of: str | None = None,
        contract_id: str = DEFAULT_CONTRACT_ID,
        candidate_skus: list[str] | None = None,
        region: str = "east_china",
        tier: str = "gold",
        fetch_latency_ms: float = 42.0,
        missing_feature_ratio_override: float | None = None,
        timed_out: bool = False,
        top_k: int = 4,
        transform_config: TransformConfig | None = None,
        now_epoch: float | None = None,
        budget_ms_override: float | None = None,
        estimated_fetch_latency_ms: float | None = None,
    ) -> dict[str, Any]:
        ts = as_of or self.default_as_of
        contract = self.catalog.resolve_active_contract(contract_id, ts)
        cfg = transform_config or TransformConfig(
            source_version=self.active_transform_config.source_version,
            target_version=contract.schema_version,
            column_mapping=dict(self.active_transform_config.column_mapping),
            scale_mode=self.active_transform_config.scale_mode,
            clip_zscore=self.active_transform_config.clip_zscore,
            zero_variance_eps=self.active_transform_config.zero_variance_eps,
            backfill_overrides=dict(self.active_transform_config.backfill_overrides),
        )
        t_digest = self.migrator.compute_config_digest(cfg)
        sku_list = (
            list(candidate_skus)
            if candidate_skus is not None
            else [
                sku_id
                for sku_id, meta in self.candidate_catalog.items()
                if meta.region in {region, "all"}
            ]
        )

        # Effective response-time budget for this request (persisted cushion budget by default).
        budget_ms = (
            float(budget_ms_override)
            if budget_ms_override is not None
            else float(self.cushion.get_cushion_state().timeout_budget_ms)
        )
        est_fetch_ms = (
            float(estimated_fetch_latency_ms)
            if estimated_fetch_latency_ms is not None
            else float(fetch_latency_ms)
        )
        fp = self.fast_path_policy
        migrate_est_ms = fp.estimate_migrate_ms(len(sku_list))
        score_est_ms = fp.estimate_score_ms(len(sku_list))

        # Cheap cache probe: a fresh snapshot serves full fidelity without the 30-day scan.
        freshness = self.staleness.inspect_snapshot_freshness(
            captain_id=captain_id,
            contract=contract,
            transform_digest=t_digest,
            as_of=ts,
            now_epoch=now_epoch,
        )
        cache_hit = bool(freshness.is_fresh)

        extract_full_est_ms = 0.0 if cache_hit else est_fetch_ms
        extract_fast_est_ms = est_fetch_ms * fp.window_cost_ratio
        estimated_full_ms = extract_full_est_ms + migrate_est_ms + score_est_ms
        estimated_fast_ms = extract_fast_est_ms + migrate_est_ms + score_est_ms

        # Entry-level ladder decision: full window -> 7d fast path -> static fallback.
        plan = plan_serving_ladder(
            budget_ms=budget_ms,
            estimated_full_ms=estimated_full_ms,
            estimated_fast_ms=estimated_fast_ms,
            cache_hit=cache_hit,
        )

        phase_checkpoints: list[dict[str, Any]] = []
        elapsed_ms = 0.0

        def _checkpoint(phase: str, phase_cost_ms: float, remaining_work_est_ms: float) -> bool:
            """Record a phase boundary; True iff the remaining work still fits the budget."""
            nonlocal elapsed_ms
            elapsed_ms += phase_cost_ms
            remaining = budget_ms - elapsed_ms
            fits = remaining >= remaining_work_est_ms
            phase_checkpoints.append(
                {
                    "phase": phase,
                    "phase_cost_ms": round(phase_cost_ms, 3),
                    "elapsed_ms": round(elapsed_ms, 3),
                    "remaining_budget_ms": round(remaining, 3),
                    "remaining_work_est_ms": round(remaining_work_est_ms, 3),
                    "fits": fits,
                }
            )
            return fits

        def _escalate_to_static(phase: str) -> LadderPlan:
            return LadderPlan(
                serving_path=SERVING_PATH_STATIC_FALLBACK,
                reason=(
                    f"overrun_at_{phase}:elapsed_{elapsed_ms:.1f}ms+remaining_work>"
                    f"budget_{budget_ms:.1f}ms"
                ),
                budget_ms=budget_ms,
                estimated_full_ms=estimated_full_ms,
                estimated_fast_ms=estimated_fast_ms,
                cache_hit=cache_hit,
            )

        envelope = None
        fast_bundle = None
        online_outcome = None
        compensation_report = None
        precision_loss = 0.0
        executed_fetch_cost_ms = 0.0

        def _recompute():
            extracted = self.extractor.extract_captain_features(
                captain_id=captain_id,
                as_of=ts,
                sku_ids=sku_list,
                sku_attributes=self._sku_attributes(sku_list),
            )
            return self.migrator.migrate_window_rows(
                captain_id=captain_id,
                window_rows=extracted.rows,
                contract=contract,
                config=cfg,
            )

        if plan.serving_path == SERVING_PATH_FULL_WINDOW:
            if cache_hit:
                _checkpoint("cache_lookup", 0.0, score_est_ms)
                envelope = self.staleness.get_or_recompute_matrix(
                    captain_id=captain_id,
                    contract=contract,
                    transform_digest=t_digest,
                    as_of=ts,
                    recompute_fn=_recompute,
                    now_epoch=now_epoch,
                )
            else:
                executed_fetch_cost_ms = float(fetch_latency_ms)
                if _checkpoint("extract_full_30d", executed_fetch_cost_ms, migrate_est_ms + score_est_ms):
                    envelope = self.staleness.get_or_recompute_matrix(
                        captain_id=captain_id,
                        contract=contract,
                        transform_digest=t_digest,
                        as_of=ts,
                        recompute_fn=_recompute,
                        now_epoch=now_epoch,
                    )
                    if not _checkpoint("migrate", migrate_est_ms, score_est_ms):
                        envelope = None
                        plan = _escalate_to_static("migrate")
                else:
                    plan = _escalate_to_static("extract_full_30d")

            if envelope is not None and plan.serving_path == SERVING_PATH_FULL_WINDOW:
                online_outcome = self.ranker.score_envelope(
                    envelope=envelope,
                    candidate_metas=self.candidate_catalog,
                    top_k=top_k,
                )
                _checkpoint("score", score_est_ms, 0.0)

        elif plan.serving_path == SERVING_PATH_FAST_7D:
            executed_fetch_cost_ms = float(fetch_latency_ms) * fp.window_cost_ratio
            if _checkpoint("extract_fast_7d", executed_fetch_cost_ms, migrate_est_ms + score_est_ms):
                light = self.extractor.extract_captain_features_light(
                    captain_id=captain_id,
                    as_of=ts,
                    sku_ids=sku_list,
                    light_window_days=fp.light_window_days,
                    sku_attributes=self._sku_attributes(sku_list),
                )
                compensated_rows: list[tuple[str, dict[str, float]]] = []
                last_report = None
                for row in light.rows:
                    completed, report = compensate_long_cycle_features(
                        row.to_raw_feature_map(),
                        light_window_days=fp.light_window_days,
                        repurchase_decay_14d=fp.repurchase_decay_14d,
                        repurchase_decay_30d=fp.repurchase_decay_30d,
                        redemption_carryover=fp.redemption_carryover,
                        gmv_scale_30d=fp.gmv_scale_30d,
                    )
                    compensated_rows.append((row.sku_id, completed))
                    last_report = report
                compensation_report = last_report
                fast_bundle = self.migrator.migrate_raw_mappings(
                    captain_id=captain_id,
                    sku_raw_rows=compensated_rows,
                    contract=contract,
                    config=cfg,
                )
                if _checkpoint("migrate", migrate_est_ms, score_est_ms):
                    online_outcome = self.ranker.score_single(
                        bundle=fast_bundle,
                        candidate_metas=self.candidate_catalog,
                        top_k=top_k,
                    )
                    _checkpoint("score", score_est_ms, 0.0)
                    if compensation_report is not None:
                        precision_loss = compute_fast_path_precision_loss(
                            compensation_report.compensated_fields,
                            self.ranker.version_weights.get(contract.schema_version, {}),
                        )
                else:
                    plan = _escalate_to_static("migrate")
            else:
                plan = _escalate_to_static("extract_fast_7d")

        # Static fallback (planned at entry or escalated mid-flight) runs no feature work.
        active_bundle = envelope.bundle if envelope is not None else fast_bundle
        observed_missing = (
            float(missing_feature_ratio_override)
            if missing_feature_ratio_override is not None
            else (active_bundle.missing_field_ratio if active_bundle is not None else 0.0)
        )
        effective_timed_out = bool(timed_out) or (
            plan.serving_path != SERVING_PATH_STATIC_FALLBACK and elapsed_ms > budget_ms
        )
        telemetry = FeatureFetchTelemetry(
            fetch_latency_ms=executed_fetch_cost_ms,
            missing_feature_ratio=observed_missing,
            timed_out=effective_timed_out,
            region=region,
            tier=tier,
        )
        decision = self.cushion.evaluate_and_serve(
            captain_id=captain_id,
            telemetry=telemetry,
            online_outcome=online_outcome,
            top_k=top_k,
            ladder=plan,
            fast_path_precision_loss=precision_loss,
        )
        voucher = self.vouchers.issue_voucher(
            contract=contract,
            decision=decision,
            envelope=envelope,
            transform_digest=t_digest,
            cache_status=(
                "BYPASSED_FAST_PATH"
                if decision.resolved_serving_path() == SERVING_PATH_FAST_7D
                else "BYPASSED_ON_DEGRADE"
            ),
        )
        acceptance = self._accept_voucher(voucher, decision, contract)

        return {
            "contract": {
                "contract_id": contract.contract_id,
                "schema_version": contract.schema_version,
                "schema_fingerprint": contract.schema_fingerprint,
                "lock_version": contract.lock_version,
            },
            "cache": {
                "cache_key": envelope.cache_key if envelope is not None else "",
                "cache_status": envelope.cache_status if envelope is not None else voucher.cache_status,
                "recomputed": envelope.recomputed if envelope is not None else False,
                "stale_reason": envelope.stale_reason if envelope is not None else "",
                "transform_digest": (
                    envelope.bundle.transform_digest if envelope is not None else t_digest
                ),
            },
            "budget": {
                "budget_ms": round(budget_ms, 3),
                "estimated_full_ms": round(estimated_full_ms, 3),
                "estimated_fast_ms": round(estimated_fast_ms, 3),
                "elapsed_ms": round(elapsed_ms, 3),
                "ladder": plan.to_dict(),
                "phase_checkpoints": phase_checkpoints,
            },
            "compensation": (
                compensation_report.to_dict() if compensation_report is not None else None
            ),
            "online_ranking": (
                online_outcome.to_dict()
                if online_outcome is not None
                else {
                    "captain_id": captain_id,
                    "schema_version": contract.schema_version,
                    "status_code": "SKIPPED_BUDGET_EXHAUSTED",
                    "items": [],
                    "candidate_count": 0,
                    "top_k": top_k,
                }
            ),
            "decision": decision.to_dict(),
            "voucher": voucher.to_dict(),
            "voucher_acceptance": acceptance,
        }

    def _accept_voucher(self, voucher, decision, contract) -> dict[str, Any]:
        """Recommendation-entry acceptance of the lineage voucher (path/version/precision loss)."""
        path = voucher.serving_path
        loss = voucher.precision_loss
        checks = {
            "digest_integrity": self.vouchers.verify_voucher(voucher),
            "serving_path_matches_decision": path == decision.resolved_serving_path(),
            "schema_version_matches_contract": voucher.schema_version == contract.schema_version,
            "precision_loss_in_range": 0.0 <= loss <= 1.0,
            "precision_loss_matches_path": (
                (path == SERVING_PATH_FULL_WINDOW and loss == 0.0)
                or (path == SERVING_PATH_FAST_7D and 0.0 < loss < 1.0)
                or (path == SERVING_PATH_STATIC_FALLBACK and loss == 1.0)
            ),
        }
        return {"accepted": all(checks.values()), "checks": checks}

    def migrate_to_v2_sample(self, expected_lock_version: int | None = None) -> dict[str, Any]:
        pack = load_json_file(self.sample_dir / "contract_v2_migration_pack.json")
        c2 = pack["contract_v2"]
        t2 = TransformConfig.from_dict(pack["transform_v2_params"])
        current_v1 = self.catalog.get_contract(c2["contract_id"], "v1")
        if current_v1 is None:
            raise KeyError("Baseline contract v1 must be registered before migrating to v2")
        lock_ver = current_v1.lock_version if expected_lock_version is None else int(expected_lock_version)
        req = ContractUpgradeRequest(
            contract_id=c2["contract_id"],
            from_version="v1",
            target_version=c2["schema_version"],
            expected_lock_version=lock_ver,
            effective_from=c2["effective_from"],
            effective_to=c2["effective_to"],
            fields=tuple(FeatureFieldSpec.from_dict(f) for f in c2["fields"]),
            description=c2.get("description", ""),
            retire_previous=True,
        )
        upgrade_res = self.catalog.upgrade_contract(req)
        self.active_transform_config = t2
        t2_digest = self.migrator.compute_config_digest(t2)
        invalidated = self.staleness.invalidate_stale_entries(upgrade_res.contract, t2_digest)
        return {
            "upgrade": upgrade_res.to_dict(),
            "transform_digest": t2_digest,
            "invalidated_cache_entries": invalidated,
        }

    def run_audit(self, contract_id: str = DEFAULT_CONTRACT_ID, as_of: str | None = None) -> dict[str, Any]:
        ts = as_of or self.default_as_of
        active = self.catalog.resolve_active_contract(contract_id, ts)
        known = self.catalog.list_contracts(contract_id)
        overlaps = self.catalog.check_window_overlaps(contract_id, ignore_superseded=True)
        cushion_state = self.cushion.get_cushion_state()
        reconcile = self.vouchers.reconcile_consistency(
            active_contract=active,
            cushion_state=cushion_state,
            known_contracts=known,
        )
        return {
            "window_conflicts": overlaps.to_dict(),
            "cushion_state": cushion_state.to_dict(),
            "reconciliation": reconcile.to_dict(),
        }

    def run_demo(self) -> dict[str, Any]:
        boot = self.bootstrap_baseline()
        first_v1 = self.recommend_captain("CAP-HZ-001", region="east_china", top_k=4)
        second_v1_cached = self.recommend_captain("CAP-HZ-001", region="east_china", top_k=4)
        migration = self.migrate_to_v2_sample()
        post_v2 = self.recommend_captain("CAP-HZ-001", region="east_china", top_k=4)
        audit = self.run_audit()
        return {
            "mode": "demo",
            "bootstrap": boot,
            "v1_initial": first_v1,
            "v1_cached_hit": second_v1_cached,
            "migration_v2": migration,
            "v2_recomputed": post_v2,
            "audit": audit,
        }

    def run_degraded(self) -> dict[str, Any]:
        boot = self.bootstrap_baseline()
        dirty = load_json_file(self.sample_dir / "dirty_degraded_scenarios.json")
        future_orders = [OrderEvent.from_dict(o) for o in dirty["future_leakage_orders"]]
        self.extractor.ingest_order_logs(future_orders)

        pit_check = self.extractor.extract_captain_features(
            captain_id="CAP-HZ-001",
            as_of=dirty["as_of"],
            sku_ids=["SKU-APPLE-5J", "SKU-EGG-30"],
        )

        timeout_req = dirty["timeout_request"]
        timeout_res = self.recommend_captain(
            captain_id=timeout_req["captain_id"],
            as_of=dirty["as_of"],
            region=timeout_req["region"],
            tier=timeout_req["tier"],
            fetch_latency_ms=timeout_req["fetch_latency_ms"],
            missing_feature_ratio_override=timeout_req["missing_feature_ratio"],
            top_k=timeout_req["top_k"],
        )

        missing_req = dirty["high_missing_request"]
        missing_res = self.recommend_captain(
            captain_id=missing_req["captain_id"],
            as_of=dirty["as_of"],
            region=missing_req["region"],
            tier=missing_req["tier"],
            fetch_latency_ms=missing_req["fetch_latency_ms"],
            missing_feature_ratio_override=missing_req["missing_feature_ratio"],
            top_k=missing_req["top_k"],
        )

        exhausted_req = dirty.get("budget_exhausted_request")
        exhausted_res = None
        if exhausted_req is not None:
            exhausted_res = self.recommend_captain(
                captain_id=exhausted_req["captain_id"],
                as_of=dirty["as_of"],
                region=exhausted_req["region"],
                tier=exhausted_req["tier"],
                fetch_latency_ms=exhausted_req["fetch_latency_ms"],
                top_k=exhausted_req["top_k"],
            )

        empty_req = dirty["empty_candidate_request"]
        empty_res = self.recommend_captain(
            captain_id=empty_req["captain_id"],
            as_of=dirty["as_of"],
            candidate_skus=[],
            region=empty_req["region"],
            tier=empty_req["tier"],
            top_k=3,
        )

        eval_pack = load_json_file(self.sample_dir / "offline_eval_benchmark.json")
        eval_records = [
            EvalQueryRecord(
                query_id=q["query_id"],
                ranked_skus=tuple(q["ranked_skus"]),
                relevant_skus=tuple(q["relevant_skus"]),
            )
            for q in eval_pack["queries"]
        ]
        eval_report = self.ranker.evaluate_rankings(eval_records, k=int(eval_pack["k"]))
        audit = self.run_audit(as_of=dirty["as_of"])
        return {
            "mode": "degraded",
            "bootstrap": boot,
            "pit_future_blocked": {
                "excluded_future_count": pit_check.excluded_future_count,
                "as_of": pit_check.as_of,
            },
            "timeout_fallback": timeout_res,
            "high_missing_fallback": missing_res,
            "budget_exhausted_fallback": exhausted_res,
            "empty_candidate_degraded": empty_res,
            "offline_eval_with_zero_positives": eval_report.to_dict(),
            "audit": audit,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grocery-feat-mesh",
        description="Community group-buy selection feature version compatibility and timeout fallback CLI",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("MESH_DB_PATH", ":memory:"),
        help="SQLite WAL vault path (defaults to in-memory for stateless runs)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run baseline v1 -> cache hit -> v2 upgrade -> recompute -> audit workflow")
    sub.add_parser("degraded", help="Run dirty-data PIT guard, timeout/missing fallback, and empty-positive eval")

    mig = sub.add_parser("migrate-contract", help="Upgrade feature contract v1 -> v2 with optimistic locking")
    mig.add_argument("--expected-lock", type=int, default=None, help="Expected lock_version for CAS guard")

    rec = sub.add_parser("recommend", help="Generate captain SKU recommendations and lineage voucher")
    rec.add_argument("--captain", default="CAP-HZ-001")
    rec.add_argument("--region", default="east_china")
    rec.add_argument("--tier", default="gold")
    rec.add_argument("--latency-ms", type=float, default=42.0)
    rec.add_argument("--estimated-latency-ms", type=float, default=None)
    rec.add_argument("--budget-ms", type=float, default=None)
    rec.add_argument("--missing-ratio", type=float, default=None)
    rec.add_argument("--top-k", type=int, default=4)

    cush = sub.add_parser("set-cushion", help="Update persisted timeout cushion switch with optimistic lock")
    cush.add_argument("--mode", required=True, choices=["normal", "forced_fallback", "circuit_open"])
    cush.add_argument("--expected-lock", type=int, required=True)
    cush.add_argument("--reason", default="operator_override")

    sub.add_parser("audit", help="Run cross-module contract, cache, cushion, and voucher reconciliation")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    runtime = FeatureMeshRuntime(db_path=args.db)
    try:
        if args.command == "demo":
            output = runtime.run_demo()
        elif args.command == "degraded":
            output = runtime.run_degraded()
        elif args.command == "migrate-contract":
            runtime.bootstrap_baseline()
            output = runtime.migrate_to_v2_sample(expected_lock_version=args.expected_lock)
        elif args.command == "recommend":
            runtime.bootstrap_baseline()
            output = runtime.recommend_captain(
                captain_id=args.captain,
                region=args.region,
                tier=args.tier,
                fetch_latency_ms=args.latency_ms,
                missing_feature_ratio_override=args.missing_ratio,
                top_k=args.top_k,
                budget_ms_override=args.budget_ms,
                estimated_fetch_latency_ms=args.estimated_latency_ms,
            )
        elif args.command == "set-cushion":
            runtime.bootstrap_baseline()
            state = runtime.cushion.update_switch_state(
                expected_lock_version=args.expected_lock,
                mode=args.mode,
                reason=args.reason,
            )
            output = {"cushion_state": state.to_dict()}
        elif args.command == "audit":
            runtime.bootstrap_baseline()
            output = runtime.run_audit()
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except (OptimisticLockError, CushionConflictError, WindowOverlapError, KeyError, ValueError) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        runtime.close()


if __name__ == "__main__":
    raise SystemExit(main())

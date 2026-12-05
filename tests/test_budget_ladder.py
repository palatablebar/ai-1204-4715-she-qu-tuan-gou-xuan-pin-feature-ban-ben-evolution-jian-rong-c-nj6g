"""Budget degradation ladder tests (TRAP-61): phase-level budget checks, 7-day fast path
with long-cycle compensation, static fallback only as last resort, and lineage vouchers
recording serving path / contract version / precision loss with entry acceptance."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.cli import FeatureMeshRuntime
from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.repurchase_rank import RankingOutcome, ScoredSkuItem
from grocery_feat_mesh.timeout_cushion import (
    SERVING_PATH_FAST_7D,
    SERVING_PATH_FULL_WINDOW,
    SERVING_PATH_STATIC_FALLBACK,
    CushionPolicy,
    FastPathPolicy,
    FeatureFetchTelemetry,
    StaticFallbackSku,
    TimeoutCushionService,
    compute_fast_path_precision_loss,
    plan_serving_ladder,
)
from grocery_feat_mesh.transform_migrator import (
    LONG_CYCLE_COMPENSATED_FIELDS,
    compensate_long_cycle_features,
)
from grocery_feat_mesh.window_extractor import OrderEvent, WindowExtractorService

AS_OF = "2026-03-20T00:00:00Z"


def _orders() -> list[OrderEvent]:
    return [
        # Inside the 7d light window: buyer B-01 repeats SKU-A.
        OrderEvent("O1", "CAP-1", "B-01", "SKU-A", "2026-03-15T08:00:00Z", 1000, True),
        OrderEvent("O2", "CAP-1", "B-01", "SKU-A", "2026-03-18T08:00:00Z", 1000, False),
        OrderEvent("O3", "CAP-1", "B-02", "SKU-A", "2026-03-19T08:00:00Z", 2000, True),
        # Outside the 7d window but inside 30d: only visible to the full path.
        OrderEvent("O4", "CAP-1", "B-03", "SKU-A", "2026-03-01T08:00:00Z", 5000, True),
        OrderEvent("O5", "CAP-1", "B-03", "SKU-A", "2026-02-25T08:00:00Z", 5000, True),
        # Future event must be excluded by both paths (PIT guard).
        OrderEvent("O6", "CAP-1", "B-09", "SKU-A", "2026-03-21T08:00:00Z", 9999, True),
    ]


class TestLightWindowExtraction(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.service = WindowExtractorService(self.vault)
        self.service.ingest_order_logs(_orders())

    def tearDown(self) -> None:
        self.vault.close()

    def test_light_extraction_truncates_long_window_and_marks_unmeasured(self) -> None:
        light = self.service.extract_captain_features_light(
            "CAP-1", AS_OF, ["SKU-A"], light_window_days=7
        )
        self.assertEqual(light.excluded_future_count, 1)
        self.assertEqual(light.excluded_out_of_range_count, 2)  # O4, O5 truncated
        row = light.rows[0]
        # 7d window measured: B-01 repeats (2 orders), B-02 once -> repurchase 1/2.
        self.assertAlmostEqual(row.repurchase_rate_7d, 0.5)
        self.assertEqual(row.order_count_7d, 3)
        # Long-cycle fields are unmeasured sentinels, not relabelled short-window values.
        self.assertEqual(row.repurchase_rate_14d, 0.0)
        self.assertEqual(row.repurchase_rate_30d, 0.0)
        self.assertEqual(row.redemption_rate_14d, 0.0)
        self.assertEqual(row.gmv_sum_30d, 0.0)
        # 7d-measured redemption/GMV are exposed for the compensation step.
        self.assertAlmostEqual(row.extra_attributes["redemption_rate_7d"], 2.0 / 3.0, places=6)
        self.assertEqual(row.extra_attributes["gmv_sum_7d"], 4000.0)

    def test_light_extraction_rejects_non_positive_window(self) -> None:
        with self.assertRaises(ValueError):
            self.service.extract_captain_features_light("CAP-1", AS_OF, ["SKU-A"], light_window_days=0)


class TestLongCycleCompensation(unittest.TestCase):
    def test_compensation_estimates_long_cycle_from_measured_7d(self) -> None:
        measured = {
            "repurchase_rate_7d": 0.5,
            "redemption_rate_7d": 0.8,
            "gmv_sum_7d": 4000.0,
            "commission_rate": 0.11,
        }
        completed, report = compensate_long_cycle_features(
            measured,
            repurchase_decay_14d=0.92,
            repurchase_decay_30d=0.84,
            redemption_carryover=0.98,
            gmv_scale_30d=3.6,
        )
        self.assertAlmostEqual(completed["repurchase_rate_14d"], 0.46)
        self.assertAlmostEqual(completed["repurchase_rate_30d"], 0.42)
        self.assertAlmostEqual(completed["redemption_rate_14d"], 0.784)
        self.assertAlmostEqual(completed["gmv_sum_30d"], 14400.0)
        # Measured fields pass through untouched.
        self.assertEqual(completed["repurchase_rate_7d"], 0.5)
        self.assertEqual(completed["commission_rate"], 0.11)
        self.assertEqual(report.compensated_fields, LONG_CYCLE_COMPENSATED_FIELDS)
        self.assertIn("repurchase_rate_7d", report.measured_fields)
        self.assertEqual(report.factors["gmv_scale_30d"], 3.6)

    def test_compensation_clamps_rates_to_unit_interval(self) -> None:
        completed, _ = compensate_long_cycle_features(
            {"repurchase_rate_7d": 1.0, "redemption_rate_7d": 1.0, "gmv_sum_7d": 0.0},
            repurchase_decay_14d=1.0,
            repurchase_decay_30d=1.0,
            redemption_carryover=1.0,
        )
        self.assertLessEqual(completed["repurchase_rate_30d"], 1.0)
        self.assertLessEqual(completed["redemption_rate_14d"], 1.0)

    def test_compensation_rejects_invalid_factors(self) -> None:
        with self.assertRaises(ValueError):
            compensate_long_cycle_features({}, repurchase_decay_30d=0.0)
        with self.assertRaises(ValueError):
            compensate_long_cycle_features({}, gmv_scale_30d=-1.0)


class TestServingLadderPlanner(unittest.TestCase):
    def test_full_path_chosen_when_estimate_fits_budget(self) -> None:
        plan = plan_serving_ladder(budget_ms=180.0, estimated_full_ms=120.0, estimated_fast_ms=60.0)
        self.assertEqual(plan.serving_path, SERVING_PATH_FULL_WINDOW)

    def test_fast_path_chosen_when_only_fast_estimate_fits(self) -> None:
        plan = plan_serving_ladder(budget_ms=180.0, estimated_full_ms=437.0, estimated_fast_ms=115.0)
        self.assertEqual(plan.serving_path, SERVING_PATH_FAST_7D)
        self.assertIn("budget_truncated_window", plan.reason)

    def test_static_fallback_only_when_fast_path_also_misses_budget(self) -> None:
        plan = plan_serving_ladder(budget_ms=180.0, estimated_full_ms=1217.0, estimated_fast_ms=297.0)
        self.assertEqual(plan.serving_path, SERVING_PATH_STATIC_FALLBACK)
        self.assertIn("budget_exhausted", plan.reason)

    def test_non_positive_budget_goes_straight_to_static(self) -> None:
        plan = plan_serving_ladder(budget_ms=0.0, estimated_full_ms=10.0, estimated_fast_ms=5.0)
        self.assertEqual(plan.serving_path, SERVING_PATH_STATIC_FALLBACK)

    def test_precision_loss_is_weight_mass_of_compensated_fields(self) -> None:
        v1_weights = {
            "repurchase_rate_7d": 0.34,
            "repurchase_rate_30d": 0.22,
            "redemption_rate_14d": 0.18,
            "gmv_sum_30d": 0.14,
            "commission_rate": 0.12,
        }
        loss = compute_fast_path_precision_loss(LONG_CYCLE_COMPENSATED_FIELDS, v1_weights)
        self.assertAlmostEqual(loss, 0.54)
        self.assertEqual(compute_fast_path_precision_loss((), v1_weights), 0.0)
        self.assertEqual(compute_fast_path_precision_loss(LONG_CYCLE_COMPENSATED_FIELDS, {}), 0.0)


class TestCushionLadderServing(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.service = TimeoutCushionService(
            self.vault,
            policy=CushionPolicy(
                timeout_budget_ms=180.0,
                max_missing_ratio=0.35,
                consecutive_failures_to_open=2,
                default_top_k=3,
            ),
        )
        self.service.register_static_fallback(
            [StaticFallbackSku("SKU-HOT-1", "热销鸡蛋", "east_china", "all", 0.96, 2590)]
        )
        self.outcome = RankingOutcome(
            captain_id="CAP-1",
            schema_version="v1",
            status_code="OK",
            items=(ScoredSkuItem(1, "SKU-A", "商品A", 0.8, 1.2, "v1"),),
            candidate_count=1,
            top_k=3,
        )

    def tearDown(self) -> None:
        self.vault.close()

    def test_fast_path_serves_personalized_items_with_partial_loss(self) -> None:
        plan = plan_serving_ladder(budget_ms=180.0, estimated_full_ms=437.0, estimated_fast_ms=115.0)
        tel = FeatureFetchTelemetry(fetch_latency_ms=98.0, missing_feature_ratio=0.0)
        decision = self.service.evaluate_and_serve(
            "CAP-1", tel, self.outcome, top_k=3, ladder=plan, fast_path_precision_loss=0.54
        )
        self.assertEqual(decision.serving_mode, "online_ranked_fast_path")
        self.assertEqual(decision.status_code, "DEGRADED_FAST_PATH")
        self.assertTrue(decision.degraded)
        self.assertEqual(decision.top_sku_ids(), ["SKU-A"])  # personalization kept
        self.assertEqual(decision.resolved_serving_path(), SERVING_PATH_FAST_7D)
        self.assertAlmostEqual(decision.resolved_precision_loss(), 0.54)

    def test_fast_path_actual_overrun_falls_to_static(self) -> None:
        plan = plan_serving_ladder(budget_ms=180.0, estimated_full_ms=437.0, estimated_fast_ms=115.0)
        tel = FeatureFetchTelemetry(fetch_latency_ms=250.0, missing_feature_ratio=0.0)
        decision = self.service.evaluate_and_serve(
            "CAP-1", tel, self.outcome, top_k=3, ladder=plan, fast_path_precision_loss=0.54
        )
        self.assertEqual(decision.serving_mode, "static_fallback")
        self.assertIn("fast_path_overrun", decision.reason)
        self.assertEqual(decision.resolved_precision_loss(), 1.0)

    def test_planned_static_counts_as_circuit_failure(self) -> None:
        plan = plan_serving_ladder(budget_ms=180.0, estimated_full_ms=1217.0, estimated_fast_ms=297.0)
        tel = FeatureFetchTelemetry(fetch_latency_ms=0.0, missing_feature_ratio=0.0)
        first = self.service.evaluate_and_serve("CAP-1", tel, None, top_k=3, ladder=plan)
        self.assertEqual(first.serving_mode, "static_fallback")
        self.assertIn("budget_exhausted", first.reason)
        self.service.evaluate_and_serve("CAP-1", tel, None, top_k=3, ladder=plan)
        self.assertEqual(self.service.get_cushion_state().mode, "circuit_open")

    def test_forced_fallback_switch_overrides_fast_path_plan(self) -> None:
        state = self.service.get_cushion_state()
        self.service.update_switch_state(
            expected_lock_version=state.lock_version,
            mode="forced_fallback",
            reason="drill",
        )
        plan = plan_serving_ladder(budget_ms=180.0, estimated_full_ms=437.0, estimated_fast_ms=115.0)
        tel = FeatureFetchTelemetry(fetch_latency_ms=98.0, missing_feature_ratio=0.0)
        decision = self.service.evaluate_and_serve(
            "CAP-1", tel, self.outcome, top_k=3, ladder=plan, fast_path_precision_loss=0.54
        )
        self.assertEqual(decision.serving_mode, "static_fallback")
        self.assertIn("switch_forced_fallback", decision.reason)


class TestRuntimeBudgetLadder(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = FeatureMeshRuntime(db_path=":memory:")
        self.runtime.bootstrap_baseline()

    def tearDown(self) -> None:
        self.runtime.close()

    def test_healthy_budget_takes_full_window_path(self) -> None:
        res = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=40.0, top_k=4)
        self.assertEqual(res["decision"]["serving_path"], SERVING_PATH_FULL_WINDOW)
        self.assertFalse(res["decision"]["degraded"])
        self.assertEqual(res["decision"]["precision_loss"], 0.0)
        self.assertEqual(res["voucher"]["serving_path"], SERVING_PATH_FULL_WINDOW)
        self.assertTrue(res["voucher_acceptance"]["accepted"])

    def test_tight_budget_truncates_to_fast_path_with_lineage(self) -> None:
        res = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=420.0, top_k=4)
        decision = res["decision"]
        # Ladder picks the personalized fast path instead of dropping to static.
        self.assertEqual(decision["serving_path"], SERVING_PATH_FAST_7D)
        self.assertEqual(decision["serving_mode"], "online_ranked_fast_path")
        self.assertGreater(decision["precision_loss"], 0.0)
        self.assertLess(decision["precision_loss"], 1.0)
        # Personalized output: captain-specific ranking, not the static hot list.
        self.assertEqual(decision["items"][0]["sku_id"], "SKU-EGG-30")
        self.assertEqual(decision["items"][0]["source"], "online_ranker")
        # Current effective contract version still governs the output.
        self.assertEqual(decision["items"][0]["schema_version"], res["contract"]["schema_version"])
        # Compensation ran instead of a bare window change.
        self.assertIsNotNone(res["compensation"])
        self.assertIn("repurchase_rate_30d", res["compensation"]["compensated_fields"])
        # Phase checkpoints watched extraction, migration, and scoring.
        phases = [c["phase"] for c in res["budget"]["phase_checkpoints"]]
        self.assertEqual(phases, ["extract_fast_7d", "migrate", "score"])
        # Lineage voucher records path, version, and precision loss; entry accepts it.
        self.assertEqual(res["voucher"]["serving_path"], SERVING_PATH_FAST_7D)
        self.assertEqual(res["voucher"]["schema_version"], res["contract"]["schema_version"])
        self.assertAlmostEqual(res["voucher"]["precision_loss"], decision["precision_loss"])
        self.assertTrue(res["voucher_acceptance"]["accepted"])

    def test_fast_path_preserves_captain_personalization(self) -> None:
        res1 = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=420.0, top_k=4)
        res2 = self.runtime.recommend_captain("CAP-HZ-002", fetch_latency_ms=420.0, top_k=4)
        self.assertEqual(res1["decision"]["serving_path"], SERVING_PATH_FAST_7D)
        self.assertEqual(res2["decision"]["serving_path"], SERVING_PATH_FAST_7D)
        # Different captains have different 7d order histories -> different scores.
        scores1 = {i["sku_id"]: i["propensity_score"] for i in res1["decision"]["items"]}
        scores2 = {i["sku_id"]: i["propensity_score"] for i in res2["decision"]["items"]}
        self.assertNotEqual(scores1, scores2)

    def test_exhausted_budget_skips_straight_to_static_fallback(self) -> None:
        res = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=1200.0, top_k=4)
        self.assertEqual(res["decision"]["serving_path"], SERVING_PATH_STATIC_FALLBACK)
        self.assertEqual(res["decision"]["status_code"], "DEGRADED_STATIC_FALLBACK")
        self.assertEqual(res["decision"]["precision_loss"], 1.0)
        self.assertEqual(res["online_ranking"]["status_code"], "SKIPPED_BUDGET_EXHAUSTED")
        # No feature phases ran at all.
        self.assertEqual(res["budget"]["phase_checkpoints"], [])
        self.assertEqual(res["voucher"]["precision_loss"], 1.0)
        self.assertTrue(res["voucher_acceptance"]["accepted"])

    def test_mid_flight_overrun_escalates_to_static_at_phase_boundary(self) -> None:
        # Plan says full path (estimate 100ms fits), but the actual 30-day scan takes 170ms,
        # leaving too little budget for migration + scoring.
        res = self.runtime.recommend_captain(
            "CAP-HZ-001",
            fetch_latency_ms=170.0,
            estimated_fetch_latency_ms=100.0,
            top_k=4,
        )
        self.assertEqual(res["decision"]["serving_path"], SERVING_PATH_STATIC_FALLBACK)
        self.assertIn("overrun_at_extract_full_30d", res["decision"]["reason"])
        checkpoints = res["budget"]["phase_checkpoints"]
        self.assertEqual(checkpoints[0]["phase"], "extract_full_30d")
        self.assertFalse(checkpoints[0]["fits"])

    def test_fast_path_does_not_poison_full_window_cache(self) -> None:
        fast = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=420.0, top_k=4)
        self.assertEqual(fast["voucher"]["cache_status"], "BYPASSED_FAST_PATH")
        full = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=40.0, top_k=4)
        self.assertEqual(full["cache"]["cache_status"], "CACHE_MISS_RECOMPUTED")
        self.assertEqual(full["decision"]["precision_loss"], 0.0)

    def test_fast_path_uses_current_contract_version_after_upgrade(self) -> None:
        self.runtime.migrate_to_v2_sample()
        res = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=420.0, top_k=4)
        self.assertEqual(res["contract"]["schema_version"], "v2")
        self.assertEqual(res["voucher"]["schema_version"], "v2")
        self.assertEqual(res["decision"]["serving_path"], SERVING_PATH_FAST_7D)
        # v2 weight mass of compensated fields: 0.16 + 0.14 + 0.16 + 0.10 = 0.56
        self.assertAlmostEqual(res["decision"]["precision_loss"], 0.56)
        self.assertTrue(res["voucher_acceptance"]["accepted"])

    def test_audit_reconciles_fast_path_vouchers(self) -> None:
        self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=420.0, top_k=4)
        self.runtime.recommend_captain("CAP-HZ-002", fetch_latency_ms=40.0, top_k=4)
        audit = self.runtime.run_audit()
        reconcile = audit["reconciliation"]
        self.assertTrue(reconcile["consistent"])
        self.assertEqual(reconcile["fast_path_voucher_count"], 1)

    def test_fast_path_batch_invariance(self) -> None:
        single = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=420.0, top_k=3)
        from grocery_feat_mesh.server import dispatch_request
        import json as _json

        body = _json.dumps(
            {"requests": [{"captain_id": "CAP-HZ-001", "fetch_latency_ms": 420.0, "top_k": 3}]}
        ).encode()
        status, payload = dispatch_request(self.runtime, "POST", "/api/recommend/batch", body)
        self.assertEqual(status, 200)
        self.assertEqual(single["online_ranking"], payload["results"][0]["online_ranking"])


class TestVoucherLineageIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = FeatureMeshRuntime(db_path=":memory:")
        self.runtime.bootstrap_baseline()

    def tearDown(self) -> None:
        self.runtime.close()

    def test_digest_covers_serving_path_and_precision_loss(self) -> None:
        res = self.runtime.recommend_captain("CAP-HZ-001", fetch_latency_ms=420.0, top_k=4)
        voucher = self.runtime.vouchers.list_vouchers(limit=1)[0]
        self.assertTrue(self.runtime.vouchers.verify_voucher(voucher))
        forged = type(voucher)(
            **{**voucher.to_dict(), "top_skus": tuple(voucher.top_skus), "precision_loss": 0.0}
        )
        self.assertFalse(self.runtime.vouchers.verify_voucher(forged))
        self.assertEqual(res["voucher"]["serving_path"], SERVING_PATH_FAST_7D)

    def test_reconcile_flags_precision_loss_mismatch(self) -> None:
        from grocery_feat_mesh.lineage_voucher.contracts import LineageVoucher
        from grocery_feat_mesh.lineage_voucher.voucher_engine import compute_voucher_digest

        contract = self.runtime.catalog.resolve_active_contract(
            "captain_selection_core", self.runtime.default_as_of
        )
        bad_digest = compute_voucher_digest(
            captain_id="CAP-X",
            contract_id=contract.contract_id,
            schema_version=contract.schema_version,
            schema_fingerprint=contract.schema_fingerprint,
            transform_digest="td",
            cache_status="BYPASSED_FAST_PATH",
            serving_mode="online_ranked_fast_path",
            fallback_reason="budget_truncated_window",
            top_skus=["SKU-A"],
            serving_path=SERVING_PATH_FAST_7D,
            precision_loss=0.0,  # inconsistent: fast path must carry partial loss
        )
        self.runtime.vault.insert_lineage_voucher(
            LineageVoucher(
                voucher_id="VCH-BAD-1",
                captain_id="CAP-X",
                contract_id=contract.contract_id,
                schema_version=contract.schema_version,
                schema_fingerprint=contract.schema_fingerprint,
                transform_digest="td",
                cache_status="BYPASSED_FAST_PATH",
                serving_mode="online_ranked_fast_path",
                fallback_reason="budget_truncated_window",
                top_skus=("SKU-A",),
                voucher_digest=bad_digest,
                created_at="2026-03-20T00:00:00Z",
                serving_path=SERVING_PATH_FAST_7D,
                precision_loss=0.0,
            ).to_dict()
        )
        audit = self.runtime.run_audit()
        self.assertFalse(audit["reconciliation"]["consistent"])
        codes = {a["code"] for a in audit["reconciliation"]["anomalies"]}
        self.assertIn("PRECISION_LOSS_MISMATCH", codes)


if __name__ == "__main__":
    unittest.main()

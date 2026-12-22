"""Numerical and integrity checks for the GPU KPI2 evidence functions."""
import copy
import math
import unittest

try:
    from gpu_util import metrics
except ImportError:
    metrics = None


INVENTORY = {
    "gpu_uuid": "GPU-parent", "total_sm": 188,
    "migs": [{"uuid": "MIG-" + x, "sm": 46} for x in "ABCD"],
}


def samples(count=600, value=1.0):
    return [{"monotonic_ns": i * 1_000_000_000,
             "values": {"MIG-" + x: {"gr": value, "sm": value} for x in "ABCD"}}
            for i in range(count)]


def valid_run(gr=70.0):
    return {"status": "VALID", "concurrency": "PASS", "performance": "PASS",
            "formal_eligible": True, "gr_mean_pct": gr, "sm_mean_pct": 50.0}


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(metrics, "GPU metrics implementation does not exist yet")

    def aggregate(self, rows, **kw):
        return metrics.aggregate_run(rows, INVENTORY, 0, 600, **kw)

    def test_all_four_busy_keep_residual_sm_in_denominator(self):
        result = self.aggregate(samples())
        self.assertEqual(result["status"], "VALID")
        self.assertAlmostEqual(result["gr_mean_pct"], 97.87234042553192)
        self.assertEqual(result["missing_samples"], 0)
        self.assertEqual(result["gr_stddev_pct"], 0.0)

    def test_idle_zero_is_a_real_sample_not_a_missing_entity(self):
        rows = samples()
        for row in rows:
            row["values"]["MIG-D"] = {"gr": 0.0, "sm": 0.0}
        result = self.aggregate(rows)
        self.assertEqual(result["status"], "VALID")
        self.assertAlmostEqual(result["gr_mean_pct"], 73.40425531914893)
        self.assertAlmostEqual(result["sm_mean_pct"], 73.40425531914893)

    def test_full_gpu_inventory_supports_solo_measurement(self):
        inventory = {"gpu_uuid": "GPU-parent", "total_sm": 188,
                     "migs": [{"uuid": "GPU-parent", "sm": 188}]}
        rows = [{"monotonic_ns": 0, "values": {"GPU-parent": {"gr": .6, "sm": .4}}}]
        result = metrics.aggregate_run(rows, inventory, 0, 1)
        self.assertEqual(result["gr_mean_pct"], 60.0)
        self.assertFalse(result["target_pass"])
        rows[0]["values"]["GPU-parent"]["gr"] = .600001
        self.assertTrue(metrics.aggregate_run(rows, inventory, 0, 1)["target_pass"])

    def test_thirty_missing_of_six_hundred_are_allowed_without_zero_fill(self):
        result = self.aggregate(samples()[30:])
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["expected_samples"], 600)
        self.assertEqual(result["valid_samples"], 570)
        self.assertEqual(result["missing_samples"], 30)
        self.assertAlmostEqual(result["gr_mean_pct"], 97.87234042553192)
        self.assertEqual(result["per_slot"][0]["status"], "MISSING")
        self.assertIsNone(result["per_slot"][0]["gr_pct"])

    def test_thirty_one_missing_invalidate_result(self):
        result = self.aggregate(samples()[31:])
        self.assertEqual(result["status"], "INVALID")
        self.assertIn("SAMPLE_MISSING", result["reasons"])
        self.assertIsNone(result["gr_mean_pct"])
        self.assertFalse(result["target_pass"])

    def test_missing_entity_does_not_become_idle_zero(self):
        rows = samples()
        for row in rows[:31]:
            del row["values"]["MIG-D"]
        result = self.aggregate(rows)
        self.assertEqual(result["status"], "INVALID")
        self.assertEqual(result["missing_samples"], 31)

    def test_duplicate_scrape_in_one_slot_cannot_choose_favorable_value(self):
        rows = samples()
        duplicate = copy.deepcopy(rows[0])
        duplicate["monotonic_ns"] = 100_000_000
        rows.append(duplicate)
        result = self.aggregate(rows)
        self.assertEqual(result["status"], "INVALID")
        self.assertIn("DUPLICATE_SLOT", result["reasons"])

    def test_stale_scrapes_do_not_fill_current_grid(self):
        rows = samples()
        for row in rows:
            row["monotonic_ns"] -= 600_000_000_000
        result = self.aggregate(rows)
        self.assertEqual(result["status"], "INVALID")
        self.assertEqual(result["valid_samples"], 0)
        self.assertEqual(result["missing_samples"], 600)

    def test_grid_accepts_jitter_without_forward_filling_a_gap(self):
        rows = samples()
        for row in rows:
            row["monotonic_ns"] += 100_000_000
        del rows[50]
        result = self.aggregate(rows)
        self.assertEqual(result["valid_samples"], 599)
        self.assertEqual(result["per_slot"][50]["status"], "MISSING")

    def test_nonfinite_out_of_range_and_foreign_entities_are_invalid(self):
        for value in (math.nan, math.inf, -.1, 1.1, True):
            with self.subTest(value=value):
                rows = samples()
                rows[0]["values"]["MIG-A"]["gr"] = value
                self.assertEqual(self.aggregate(rows)["status"], "INVALID")
        rows = samples()
        rows[0]["values"]["MIG-foreign"] = {"gr": 1.0, "sm": 1.0}
        self.assertIn("UNEXPECTED_ENTITY", self.aggregate(rows)["reasons"])

    def test_invalid_inventory_cannot_double_count_sm(self):
        for replacement in ([{"uuid": "MIG-A", "sm": 46}] * 4,
                            [{"uuid": "MIG-A", "sm": 189}]):
            with self.subTest(replacement=replacement):
                inventory = {**INVENTORY, "migs": replacement}
                with self.assertRaises(ValueError):
                    metrics.aggregate_run(samples(), inventory, 0, 600)

    def test_parser_keeps_real_labels_and_explicit_timestamp(self):
        rows = metrics.parse_prometheus(
            '# HELP ignored\nDCGM_FI_PROF_GR_ENGINE_ACTIVE{UUID="GPU-parent",'
            'MIG_UUID="MIG-A",GPU_I_ID="3",note="a\\\"b\\\\c"} 0.75 1700000000000\n'
            'DCGM_FI_PROF_SM_ACTIVE{UUID="MIG-A",GPU_I_ID="3"} 5e-1\n'
            'unrelated_metric 123\n')
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["uuid"], "MIG-A")
        self.assertEqual(rows[0]["gpu_uuid"], "GPU-parent")
        self.assertEqual(rows[0]["gpu_instance_id"], "3")
        self.assertEqual(rows[0]["timestamp_ms"], 1700000000000)
        self.assertEqual(rows[0]["field_id"], 1001)
        self.assertEqual(rows[0]["labels"]["note"], 'a"b\\c')
        self.assertEqual(rows[1]["field_id"], 1002)
        self.assertEqual(rows[1]["value"], .5)

    def test_parent_uuid_and_gi_id_are_not_guessed_to_be_a_mig_uuid(self):
        row = metrics.parse_prometheus(
            'DCGM_FI_PROF_GR_ENGINE_ACTIVE{UUID="GPU-parent",GPU_I_ID="2"} 0.8')[0]
        self.assertIsNone(row["uuid"])
        self.assertEqual(row["gpu_uuid"], "GPU-parent")
        self.assertEqual(row["gpu_instance_id"], "2")

    def test_parser_rejects_ambiguous_duplicate_entity_even_if_labels_differ(self):
        text = ('DCGM_FI_PROF_GR_ENGINE_ACTIVE{UUID="MIG-A",pod="first"} 0.1\n'
                'DCGM_FI_PROF_GR_ENGINE_ACTIVE{UUID="MIG-A",pod="second"} 0.9')
        with self.assertRaises(ValueError):
            metrics.parse_prometheus(text)

    def test_parser_rejects_conflicting_uuid_and_duplicate_labels(self):
        for labels in ('UUID="MIG-A",MIG_UUID="MIG-B"', 'UUID="MIG-A",UUID="MIG-A"'):
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                metrics.parse_prometheus('DCGM_FI_PROF_GR_ENGINE_ACTIVE{' + labels + '} .2')

    def test_parser_rejects_unsupported_and_malformed_values(self):
        for tail in ('NaN', '+Inf', '9.223372036854776e18', '-0.1', '1.1', '.2 bad'):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                metrics.parse_prometheus('DCGM_FI_PROF_GR_ENGINE_ACTIVE{UUID="MIG-A"} ' + tail)

    def test_three_repeats_have_explicit_mean_and_sample_standard_deviation(self):
        result = metrics.summarize_repeats([valid_run(x) for x in (68.0, 70.0, 72.0)])
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["gr_mean_pct"], 70.0)
        self.assertEqual(result["gr_stddev_pct"], 2.0)
        self.assertTrue(result["formal_pass"])

    def test_failed_or_missing_repeat_cannot_disappear_from_average(self):
        for runs in ([valid_run(), valid_run()],
                     [valid_run(), {**valid_run(), "status": "INVALID"}, valid_run()],
                     [valid_run(), {**valid_run(), "concurrency": "FAIL"}, valid_run()]):
            with self.subTest(runs=runs):
                result = metrics.summarize_repeats(runs)
                self.assertEqual(result["status"], "INVALID")
                self.assertFalse(result["formal_pass"])
                self.assertIsNone(result["gr_mean_pct"])

    def test_diagnostic_performance_failure_and_threshold_cannot_formally_pass(self):
        for change in ({"formal_eligible": False}, {"performance": "FAIL"},
                       {"gr_mean_pct": 60.0}, {"formal_eligible": None}):
            with self.subTest(change=change):
                runs = [{**valid_run(), **change}] * 3
                self.assertFalse(metrics.summarize_repeats(runs)["formal_pass"])

    def test_compare_uses_seven_equal_weight_solo_rows(self):
        edge, solo = self.comparison()
        result = metrics.compare_baseline(edge, solo)
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["solo_mean_pct"], 50.0)
        self.assertEqual(result["edge_mean_pct"], 70.0)
        self.assertEqual(result["relative_pct"], 140.0)

    def comparison(self):
        meta = {"protocol_id": "p1", "gpu_uuid": "GPU-parent",
                "workload_signature": "fixed-7-v1", "field_id": 1001, "status": "VALID"}
        edge = {**meta, "gr_mean_pct": 70.0}
        solo = {**meta, "rows": [{"workload_id": str(i), "status": "VALID", "gr_mean_pct": x}
                                  for i, x in enumerate((20., 30., 40., 50., 60., 70., 80.))]}
        return edge, solo

    def test_comparison_rejects_incompatible_or_missing_protocol_fields(self):
        for key in ("protocol_id", "gpu_uuid", "workload_signature", "field_id"):
            for missing in (False, True):
                edge, solo = self.comparison()
                if missing:
                    del solo[key]
                else:
                    solo[key] = "different"
                with self.subTest(key=key, missing=missing):
                    self.assertEqual(metrics.compare_baseline(edge, solo)["status"], "INVALID")

    def test_comparison_rejects_missing_duplicate_failed_or_zero_solo(self):
        for scenario in ("missing", "duplicate", "failed", "zero", "invalid"):
            edge, solo = self.comparison()
            if scenario == "missing":
                solo["rows"].pop()
            elif scenario == "duplicate":
                solo["rows"][1]["workload_id"] = "0"
            elif scenario == "failed":
                solo["rows"][0]["status"] = "INVALID"
            elif scenario == "zero":
                for row in solo["rows"]:
                    row["gr_mean_pct"] = 0.0
            else:
                solo["status"] = "INVALID"
            result = metrics.compare_baseline(edge, solo)
            with self.subTest(scenario=scenario):
                self.assertEqual(result["status"], "INVALID")
                self.assertIsNone(result["relative_pct"])


if __name__ == "__main__":
    unittest.main()

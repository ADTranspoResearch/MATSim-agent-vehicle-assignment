"""Two-point production scenarios, optional raw targets and legacy behavior."""

import unittest
from copy import deepcopy
from unittest.mock import patch

import numpy as np
import pandas as pd

from matsim_vehicle_type.fleet import composition, gompertz_projection


class TwoAnchorScenarioTests(unittest.TestCase):
    initial = {"electric": .03, "ice_sedan": .4, "ice_suv": .5, "hev_sedan": .07}
    growth = {"electric": .25, "ice_sedan": .01, "ice_suv": .02, "hev_sedan": .03}

    def predict(self, scenario="bau", end=2041, **kwargs):
        return composition.predict_composition_trend(
            self.initial, self.growth, end_year=end, scenario=scenario, **kwargs)

    def test_default_scenarios_use_only_two_anchors_after_the_bau_fit(self):
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        baseline = self.predict()
        for scenario, factor in (("acc_adopt", 1.20), ("del_adopt", .80)):
            with self.subTest(scenario=scenario), patch.object(
                gompertz_projection, "fit_projected_ev_gompertz", wraps=gompertz_projection.fit_projected_ev_gompertz
            ) as least_squares_fit:
                adjusted = self.predict(scenario)
            self.assertEqual(least_squares_fit.call_count, 1)  # Only BAU uses all-point least squares.
            pd.testing.assert_frame_equal(adjusted.loc[:, :2024], baseline.loc[:, :2024])
            target = min(factor * baseline.loc["electric", 2035], 1 - 1e-9)
            self.assertAlmostEqual(adjusted.loc["electric", 2035], target, places=14)
            audit = adjusted.attrs["gompertz"]
            self.assertEqual(audit["scenario_target_source"], "baseline")
            self.assertEqual(audit["scenario_fit"]["fit_years"], (2024, 2035))
            self.assertEqual(len(audit["scenario_targets"]), 1)
            self.assertEqual(audit["scenario_targets"][0]["source_share"], baseline.loc["electric", 2035])
            self.assertGreater(abs(target - factor * raw.loc["electric", 2035]), 1e-4)

    def test_intermediate_raw_targets_cannot_move_a_two_point_curve(self):
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        baseline = self.predict()
        first = composition.apply_ev_gompertz_scenario_from_scaled_target(baseline, first_stage_df=raw)
        changed = raw.copy(deep=True)
        changed.loc["electric", 2025:2034] = .95
        second = composition.apply_ev_gompertz_scenario_from_scaled_target(baseline, first_stage_df=changed)
        pd.testing.assert_frame_equal(first, second)
        self.assertEqual(first.attrs, second.attrs)

    def test_target_year_is_available_with_a_short_output_and_short_bau_fit(self):
        for scenario in ("bau", "acc_adopt", "del_adopt", "pol_align"):
            with self.subTest(scenario=scenario):
                short = self.predict(scenario, end=2029, gompertz_fit_end_year=2030)
                long = self.predict(scenario, end=2041, gompertz_fit_end_year=2030)
                pd.testing.assert_frame_equal(short, long.loc[:, :2028])
                self.assertEqual(short.attrs, long.attrs)
                if scenario in ("acc_adopt", "del_adopt"):
                    self.assertEqual(short.attrs["gompertz"]["scenario_targets"][0]["year"], 2035)

    def test_legacy_calls_keep_the_baseline_target_source_and_alias(self):
        baseline = self.predict()
        adjusted = composition.apply_ev_gompertz_scenario_from_scaled_target(baseline, target_factor=.75)
        alias = composition.apply_ev_logit_scenario_from_scaled_target(baseline, target_factor=.75)
        self.assertAlmostEqual(adjusted.loc["electric", 2035], .75 * baseline.loc["electric", 2035], places=14)
        pd.testing.assert_frame_equal(alias, adjusted)
        self.assertEqual(adjusted.attrs["gompertz"]["scenario_target_source"], "baseline")

    def test_ceiling_clip_is_recorded_and_does_not_change_input_audits(self):
        baseline = self.predict()
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        original = baseline.copy(deep=True)
        original_audit = deepcopy(baseline.attrs)
        adjusted = composition.apply_ev_gompertz_scenario_from_scaled_target(
            baseline, first_stage_df=raw, target_factor=100)
        audit = adjusted.attrs["gompertz"]
        self.assertEqual(audit["clipped_target_count"], 1)
        self.assertEqual(audit["monotonic_adjusted_target_count"], 0)
        self.assertAlmostEqual(adjusted.loc["electric", 2035], 1 - 1e-9, places=14)
        self.assertTrue(adjusted.loc["electric"].le(1).all())
        np.testing.assert_allclose(adjusted.sum(axis=0), 1, rtol=0, atol=1e-12)
        pd.testing.assert_frame_equal(baseline, original)
        self.assertEqual(baseline.attrs, original_audit)

    def test_target_below_anchor_warns_and_records_minimum_increment(self):
        baseline = self.predict()
        source = pd.DataFrame({2035: {"electric": .00001}})
        with self.assertWarnsRegex(RuntimeWarning, "minimum monotonic"):
            adjusted = composition.apply_ev_gompertz_scenario_from_scaled_target(
                baseline, first_stage_df=source, target_factor=.75)
        audit = adjusted.attrs["gompertz"]
        self.assertEqual(audit["monotonic_adjusted_target_count"], 1)
        self.assertEqual(audit["clipped_target_count"], 0)
        self.assertAlmostEqual(adjusted.loc["electric", 2035], baseline.loc["electric", 2024] + 1e-9, places=14)

    def test_low_target_limits_initial_rate_to_avoid_a_decline(self):
        baseline = self.predict()
        target = baseline.loc["electric", 2024] + .01
        adjusted = composition.apply_ev_gompertz_scenario_from_scaled_target(
            baseline, target_factor=target / baseline.loc["electric", 2035],
            match_baseline_initial_slope=True,
        )
        fit = adjusted.attrs["gompertz"]["scenario_fit"]
        self.assertEqual(fit["initial_k"], 2 * fit["k"])
        self.assertAlmostEqual(adjusted.loc["electric", 2035], target, places=14)
        self.assertTrue(adjusted.loc["electric"].diff().dropna().ge(0).all())
        np.testing.assert_allclose(adjusted.loc["electric", 2035:], target, atol=1e-14, rtol=0)

    def test_invalid_source_or_scaling_is_rejected(self):
        baseline = self.predict()
        for factor in (0, -1, np.nan):
            with self.assertRaises(ValueError):
                composition.apply_ev_gompertz_scenario_from_scaled_target(baseline, target_factor=factor)
        for value in (np.nan, -1, 1.1):
            with self.assertRaises(ValueError):
                composition.apply_ev_gompertz_scenario_from_scaled_target(
                    baseline, first_stage_df=pd.DataFrame({2035: {"electric": value}}))
        with self.assertRaises(ValueError):
            composition.apply_ev_gompertz_scenario_from_scaled_target(baseline, target_year=2024)

    def test_raw_source_factor_one_still_meets_the_raw_2035_target(self):
        # A multiplier of one is neutral to the raw target, not to the BAU fit.
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        adjusted = composition.apply_ev_gompertz_scenario_from_scaled_target(
            self.predict(), first_stage_df=raw, target_factor=1)
        self.assertAlmostEqual(adjusted.loc["electric", 2035], raw.loc["electric", 2035], places=14)


if __name__ == "__main__":
    unittest.main()

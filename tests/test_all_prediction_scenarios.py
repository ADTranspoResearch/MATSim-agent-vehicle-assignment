"""Production calibration, phase timing, clipping, and legacy compatibility."""

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from matsim_vehicle_type.fleet import composition
from matsim_vehicle_type.fleet import gompertz_projection


class ProductionAllPredictionTests(unittest.TestCase):
    initial = {"electric": .03, "ice_sedan": .4, "ice_suv": .5, "hev_sedan": .07}
    growth = {"electric": .25, "ice_sedan": .01, "ice_suv": .02, "hev_sedan": .03}

    def predict(self, scenario="bau", end=2041, **kwargs):
        return composition.predict_composition_trend(self.initial, self.growth, end_year=end, scenario=scenario, **kwargs)

    def test_default_fits_every_raw_year_and_never_calls_legacy_refit(self):
        with patch.object(composition, "refit_ev_with_gompertz", side_effect=AssertionError("legacy refit used")), patch.object(
            gompertz_projection, "fit_projected_ev_gompertz", wraps=gompertz_projection.fit_projected_ev_gompertz
        ) as fit:
            prediction = self.predict(end=2030)
        self.assertEqual(list(fit.call_args.args[0]), list(range(2021, 2041)))
        self.assertEqual(prediction.columns.tolist(), list(range(2021, 2030)))
        audit = prediction.attrs["gompertz"]
        self.assertEqual(audit["baseline_fit"]["fit_years"], tuple(range(2021, 2041)))
        self.assertEqual(audit["baseline_fit"]["anchor_share"], .03)
        self.assertEqual(audit["model"], "all_prediction_gompertz")

    def test_output_horizon_is_independent_for_every_scenario(self):
        for scenario in ("bau", "acc_adopt", "del_adopt", "pol_align"):
            with self.subTest(scenario=scenario):
                short = self.predict(scenario, 2036)
                long = self.predict(scenario, 2051)
                pd.testing.assert_frame_equal(short, long.loc[:, :2035])
                self.assertEqual(short.attrs["gompertz"], long.attrs["gompertz"])

    def test_retained_all_prediction_scenario_uses_every_raw_target(self):
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        baseline = self.predict()
        for scenario, factor in (("acc_adopt", 1.25), ("del_adopt", .75)):
            adjusted = composition.apply_ev_gompertz_scenario_from_scaled_predictions(
                baseline, raw, factor=factor)
            pd.testing.assert_frame_equal(adjusted.loc[:, :2024], baseline.loc[:, :2024])
            audit = adjusted.attrs["gompertz"]
            self.assertEqual(audit["scenario_fit"]["fit_years"], tuple(range(2025, 2041)))
            self.assertAlmostEqual(audit["scenario_fit"]["anchor_share"], baseline.loc["electric", 2024], places=14)
            self.assertEqual(len(audit["scenario_targets"]), 16)
            for row in audit["scenario_targets"]:
                self.assertEqual(row["first_stage_share"], raw.loc["electric", row["year"]])
                self.assertAlmostEqual(row["target_share"], min(1, factor * row["first_stage_share"]), places=14)
            self.assertGreater(abs(adjusted.loc["electric", 2035] - factor * baseline.loc["electric", 2035]), 1e-3)

    def test_bounds_totals_monotonicity_and_non_ev_ratios(self):
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2051)
        non_ev = raw.index.difference(["electric"])
        for scenario in ("bau", "acc_adopt", "del_adopt"):
            adjusted = self.predict(scenario, 2051)
            np.testing.assert_allclose(adjusted.sum(axis=0), 1, atol=1e-12, rtol=0)
            self.assertTrue(np.isfinite(adjusted.to_numpy()).all())
            self.assertTrue(adjusted.ge(0).all().all())
            self.assertTrue(adjusted.le(1).all().all())
            self.assertTrue(adjusted.loc["electric"].diff().dropna().gt(0).all())
            np.testing.assert_allclose(
                adjusted.loc[non_ev].div(adjusted.loc[non_ev].sum(axis=0)),
                raw.loc[non_ev].div(raw.loc[non_ev].sum(axis=0)), atol=1e-12, rtol=0,
            )

    def test_clipping_is_explicit_and_does_not_modify_inputs(self):
        baseline = self.predict()
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        original_raw = raw.copy(deep=True)
        original_bau = baseline.copy(deep=True)
        adjusted = composition.apply_ev_gompertz_scenario_from_scaled_predictions(baseline, raw, factor=100)
        audit = adjusted.attrs["gompertz"]
        self.assertGreater(audit["clipped_target_count"], 0)
        self.assertEqual(audit["clipped_target_count"], sum(row["clipped"] for row in audit["scenario_targets"]))
        self.assertTrue(all(0 <= row["target_share"] <= 1 for row in audit["scenario_targets"]))
        pd.testing.assert_frame_equal(raw, original_raw)
        pd.testing.assert_frame_equal(baseline, original_bau)

    def test_factor_one_is_exactly_bau_without_refitting(self):
        baseline = self.predict()
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        with patch.object(gompertz_projection, "fit_projected_ev_gompertz", side_effect=AssertionError("unexpected refit")):
            result = composition.apply_ev_gompertz_scenario_from_scaled_predictions(baseline, raw, factor=1)
        pd.testing.assert_frame_equal(result, baseline)
        self.assertNotIn("scenario_factor", baseline.attrs["gompertz"])

    def test_invalid_inputs_are_not_silently_replaced(self):
        for end in (2020, 2021, 2040.5):
            with self.assertRaises(ValueError):
                self.predict(gompertz_fit_end_year=end)
        baseline = self.predict()
        raw = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        for factor in (0, -1, np.nan):
            with self.assertRaises(ValueError):
                composition.apply_ev_gompertz_scenario_from_scaled_predictions(baseline, raw, factor=factor)
        raw.loc["electric", 2030] = np.nan
        with self.assertRaises(ValueError):
            composition.apply_ev_gompertz_scenario_from_scaled_predictions(baseline, raw)

    def test_explicit_legacy_refit_does_not_follow_the_new_default(self):
        first_stage = composition.project_composition_first_stage(self.initial, self.growth, end_year=2041)
        with patch.object(composition, "predict_composition_trend", side_effect=AssertionError("production default used")), patch.object(
            composition, "refit_ev_with_gompertz", wraps=composition.refit_ev_with_gompertz
        ) as legacy:
            result = composition.refit_ev_with_gompertz(self.initial, first_stage)
        self.assertEqual(legacy.call_count, 1)
        self.assertEqual(result.columns.tolist(), first_stage.columns.tolist())
        np.testing.assert_allclose(result.sum(axis=0), 1, atol=1e-12, rtol=0)


if __name__ == "__main__":
    unittest.main()

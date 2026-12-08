"""V3 regressions on synthetic data only; never invoke Java or full inputs."""

import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from matsim_vehicle_type import batch
from matsim_vehicle_type.fleet import composition, growth
from matsim_vehicle_type.spatial_emissions import daily_spatial_results, locate_link_midpoints, aggregate_spatial_replicates


class SpatialBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lookup = pd.DataFrame({"link_id": ["L1", "L2", "empty"], "emission_fsa": ["G1C", "UNKNOWN", "G1B"]})
        self.base = pd.DataFrame({"vehicle_id": ["a", "b", "zero"], "agent_id": ["pa", "pb", "pz"],
            "fsa": ["G1B", "UNKNOWN", "G1C"], "fsa_source": ["home"]*3,
            "vehicle_type": ["ice_sedan", "electric", "electric"], "distribution_source": ["local"]*3,
            "bev_body_type": ["", "car", "car"], "kwh_per_km": [0., .18, .18],
            "distance_km_per_day": [1., 2., 0.], "electricity_kwh_per_day": [0., .36, 0.]})

    def events(self, text=None):
        path = self.root / "events.xml"
        path.write_text(text or '''<events>
          <event type="warmEmissionEvent" vehicleId="a" linkId="L1" CO2="1200"/>
          <event type="coldEmissionEvent" vehicle="a" link="L2" CO2="300"/>
          <event type="warmEmissionEvent" vehicle="b" link="L1" CO2="100"/>
          <event type="warmEmissionEvent" vehicleId="bus" CO2="999"/>
        </events>''')
        return path

    def summary(self, path=None):
        return batch.summarize_emissions(path or self.events(), set(self.base.vehicle_id), {"bus"}, set(self.lookup.link_id),
            vehicle_home_fsa=dict(zip(self.base.vehicle_id, self.base.fsa)),
            link_location_fsa=dict(zip(self.lookup.link_id, self.lookup.emission_fsa)))

    def tables(self, summary):
        home, vehicles = batch.daily_fsa_results(self.base, summary, ["G1B", "G1C", "UNKNOWN"], 2035, "bau", 1)
        roads = batch.daily_link_results(summary, set(self.lookup.link_id), 2035, "bau", 1)
        location, joint = daily_spatial_results(summary.joint_grams, vehicles, roads, self.lookup,
            ["G1B", "G1C", "UNKNOWN"], 2035, "bau", 1)
        return home, vehicles, roads, location, joint

    def test_joint_home_rows_location_columns_unknowns_and_zeros(self):
        summary = self.summary()
        self.assertEqual(summary.counts["excluded_bus_events"], 1)
        self.assertEqual(summary.joint_grams[("G1B", "G1C")], [1200., 0.])
        home, vehicles, roads, location, joint = self.tables(summary)
        self.assertEqual(len(joint), 9)
        pairs = joint.set_index(["origin_fsa", "emission_fsa"])
        self.assertEqual(pairs.loc[("G1B", "UNKNOWN"), "cold_co2_kg_per_day"], .3)
        self.assertEqual(pairs.loc[("G1C", "G1C"), "co2_kg_per_day"], 0)
        self.assertAlmostEqual(location.set_index("fsa").loc["G1C", "co2_kg_per_day"], 1.3)
        self.assertAlmostEqual(joint.co2_kg_per_day.sum(), 1.6)
        self.assertEqual(int(home.ev_count.sum()), 2)  # Includes the zero-mileage EV.
        self.assertAlmostEqual(home.total_electricity_kwh_per_day.sum(), .36)

    def test_no_emission_events_still_produce_complete_zero_grid(self):
        summary = self.summary(self.events("<events/>"))
        _, _, roads, local, joint = self.tables(summary)
        self.assertEqual(len(roads), 3)
        self.assertEqual(len(local), 3)
        self.assertEqual(len(joint), 9)
        self.assertTrue(joint.co2_kg_per_day.eq(0).all())

    def test_incomplete_maps_invalid_locations_or_nonconserved_joint_refused(self):
        with self.assertRaisesRegex(ValueError, "complete"):
            batch.summarize_emissions(self.events(), set(self.base.vehicle_id), {"bus"}, set(self.lookup.link_id),
                vehicle_home_fsa={"a": "G1B"}, link_location_fsa={})
        with self.assertRaisesRegex(ValueError, "missing/unknown link"):
            self.summary(self.events('<events><event type="warmEmissionEvent" vehicle="a" CO2="0"/></events>'))
        summary = self.summary()
        summary.joint_grams[("G1B", "G1C")][0] += 1
        with self.assertRaisesRegex(AssertionError, "Joint rows"):
            self.tables(summary)

    def test_spatial_write_failure_retains_raw_then_completion_records_all_tables(self):
        run = self.root / "run"
        (run / "emission").mkdir(parents=True)
        raw = run / "emission/emission.events.offline.xml.gz"
        raw.write_bytes(b"diagnostic event bytes")
        for name in ("assignments.parquet", "vehicles.xml.gz", "assignment_diagnostics.json", "emission_config.xml"):
            (run / name).write_text("fixture")
        original_write = batch.write_frame
        def failing_write(path, frame):
            if path.name == "home_location_co2.parquet":
                raise OSError("joint disk full")
            original_write(path, frame)
        summary = self.summary()
        with patch.object(batch, "write_frame", side_effect=failing_write), self.assertRaisesRegex(OSError, "disk full"):
            batch.save_run_summary(batch.BatchOptions(), run, "key", self.base, summary, set(self.lookup.link_id),
                ["G1B", "G1C", "UNKNOWN"], 2035, "bau", 1, link_lookup=self.lookup)
        self.assertTrue(raw.exists())
        self.assertFalse((run / "summary.done.json").exists())
        batch.save_run_summary(batch.BatchOptions(), run, "key", self.base, summary, set(self.lookup.link_id),
            ["G1B", "G1C", "UNKNOWN"], 2035, "bau", 1, link_lookup=self.lookup)
        self.assertFalse(raw.exists())
        marker = batch.completed_stage(run / "summary.done.json", "key")
        self.assertIsNotNone(marker)
        self.assertTrue({"location_fsa_results.csv", "home_location_co2.parquet"} <= {Path(r["path"]).name for r in marker["outputs"]})
        self.assertTrue(json.loads((run / "summary_diagnostics.json").read_text())["spatial_conservation_checks_passed"])

    def test_link_midpoints_shared_boundary_outside_and_missing_endpoint(self):
        import geopandas as gpd
        from shapely.geometry import box
        network = self.root / "network.xml"
        network.write_text('''<network><nodes><node id="a" x="0" y="0"/><node id="b" x="2" y="0"/>
          <node id="c" x="3" y="0"/><node id="d" x="9" y="9"/></nodes><links>
          <link id="boundary" from="a" to="b"/><link id="inside" from="b" to="c"/>
          <link id="outside" from="d" to="d"/></links></network>''')
        polygons = gpd.GeoDataFrame({"CFSAUID": ["G1C", "G1B"]}, geometry=[box(1,-1,3,1), box(0,-1,1,1)], crs="EPSG:32187")
        with patch.object(gpd, "read_file", return_value=polygons):
            lookup, report = locate_link_midpoints(network, self.root / "not-read.shp", "EPSG:32187", {"G1B", "G1C"})
        mapped = lookup.set_index("link_id").emission_fsa
        self.assertEqual(mapped["boundary"], "G1B")
        self.assertEqual(mapped["inside"], "G1C")
        self.assertEqual(mapped["outside"], "UNKNOWN")
        self.assertEqual(report["shared_boundary_link_count"], 1)
        network.write_text('<network><links><link id="L" from="missing" to="missing"/></links></network>')
        with self.assertRaisesRegex(ValueError, "endpoint"):
            locate_link_midpoints(network, self.root / "not-read.shp", "EPSG:32187", set())

    def test_spatial_sample_statistics_use_zero_rows_and_ddof_one(self):
        *_, location, joint = self.tables(self.summary())
        second = location.copy()
        second["seed"] = 2
        second[list(batch.CO2_COLUMNS)] *= 2
        stats = aggregate_spatial_replicates(pd.concat([location, second]), ["fsa"]).set_index("fsa")
        self.assertAlmostEqual(stats.loc["G1C", "co2_kg_per_day_mean"], 1.95)
        self.assertAlmostEqual(stats.loc["G1C", "co2_kg_per_day_std"], 1.3 / math.sqrt(2))
        self.assertEqual(stats.loc["G1B", "co2_kg_per_day_n_valid"], 2)
        self.assertEqual(stats.loc["G1B", "co2_kg_per_day_std"], 0)


class EligibleForecastTests(unittest.TestCase):
    def history(self):
        return pd.DataFrame([(y, t, n, new) for y in range(2013, 2021)
            for t, n, new in (("electric", 3, 1), ("ice_sedan", 7, 2))],
            columns=["year", "vehicle_type", "fleet_count", "entrant_count"])

    def test_eligible_controls_and_stock_conserve_without_changing_retirement(self):
        history = self.history()
        population = pd.DataFrame({"persons": 10}, index=pd.Index(range(2013, 2041), name="year"))
        controls, audit = batch.eligible_fleet_controls(history, population)
        self.assertEqual(audit["fleet_control_basis"], "eligible_model_types")
        self.assertEqual(audit["vehicles_per_person"], 1)
        self.assertAlmostEqual(audit["entrants_per_person"], .3)
        self.assertTrue(controls.loc[2021:2040, "fleet_size"].eq(10).all())
        self.assertTrue(controls.loc[2021:2040, "new"].eq(3).all())
        # Raw-record totals of 100/50 would have given completely different controls.
        raw = pd.DataFrame({"year": range(2013, 2021), "size": 100, "new": 50})
        self.assertEqual(batch.project_fleet_controls(raw, population).loc[2035, "fleet_size"], 100)
        frames = [g.rename(columns={"year": "AnneeSAAQ", "fleet_count": "count"})[["AnneeSAAQ", "vehicle_type", "count"]]
                  for _, g in history.groupby("year")]
        mix = pd.DataFrame({y: {"electric": 1/3, "ice_sedan": 2/3} for y in range(2021, 2041)})
        stock = growth.predict_fleet_over_time(frames, controls, mix, "test", write_outputs=False)
        self.assertTrue(batch.validate_stock_controls(stock, controls, mix, history)["stock_conservation_passed"])
        stock.loc["electric", 2035] += 1
        with self.assertRaises(AssertionError):
            batch.validate_stock_controls(stock, controls, mix, history)

    def test_ref_is_explicit_and_future_prediction_is_not_called(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            history = self.history().assign(fsa="G1B")
            raw = pd.DataFrame({"fsa": "G1B", "year": range(2013, 2021), "size": 100, "new": 50})
            options = batch.BatchOptions(scenarios=("2020_REF",))
            with patch.object(batch, "PC_QC", {"G1B"}), patch.object(batch, "aggregate_history", return_value=(history, raw)), \
                patch.object(batch.core, "read_vehicle_distribution", return_value={"G1B": {"electric": .3, "ice_sedan": .7}}), \
                patch.object(batch, "eligible_fleet_controls", side_effect=AssertionError("unexpected future prediction")):
                result = batch.build_distributions(options, pd.DataFrame({"fsa": ["G1B"]}), cache, "key")
            self.assertEqual(set(result), {"2020_REF"})

    def test_smooth_path_audit_refuses_a_changed_intermediate_year(self):
        initial = {"electric": .03, "ice_sedan": .97}
        prediction = composition.predict_composition_trend(initial, {"electric": .3, "ice_sedan": .01}, end_year=2041, scenario="acc_adopt")
        prediction.loc["electric", 2030] -= .01
        with self.assertRaisesRegex(ValueError, "smooth two-anchor"):
            batch.validate_prediction_audit(prediction, "acc_adopt")

    def test_dependency_free_cli_dry_run_creates_no_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "not-created"
            command = [sys.executable, "-S", str(batch.ROOT / "scripts/run_scenario_batch.py"), "--dry-run", "--output-dir", str(out)]
            result = subprocess.run(command, check=True, text=True, capture_output=True)
            self.assertIn("40 runs; no files created", result.stdout)
            self.assertNotIn("2020_REF/seed", result.stdout)
            self.assertFalse(out.exists())
            result = subprocess.run([*command, "--scenarios", *batch.SCENARIOS], check=True, text=True, capture_output=True)
            self.assertIn("50 runs; no files created", result.stdout)


if __name__ == "__main__":
    unittest.main()

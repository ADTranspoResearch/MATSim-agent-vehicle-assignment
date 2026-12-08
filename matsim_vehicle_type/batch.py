"""Resumable, daily FSA experiments using the real offline emissions module.

Nothing executes on import. The command-line entry point is
``scripts/run_scenario_batch.py``. All generated inputs and outputs stay inside
the chosen batch directory; GUI settings and production share files are untouched.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import importlib.metadata
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import xml.parsers.expat
from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from matsim_vehicle_type.config import PC_QC, SCN_CONFIGS
from matsim_vehicle_type.fleet import composition, growth
from matsim_vehicle_type.fleet.main import project_fleet_controls
from matsim_vehicle_type.batch_defaults import DEFAULT_OUTPUT, DEFAULT_SCENARIOS, DEFAULT_SEEDS, SCENARIOS
from matsim_vehicle_type.spatial_emissions import (
    CO2_COLUMNS, aggregate_spatial_replicates, daily_spatial_results, locate_link_midpoints,
)
from platform_gui import core


ROOT = Path(__file__).resolve().parents[1]
CATEGORIES = ("electric", "hev_sedan", "hev_suv", "ice_sedan", "ice_suv", "ice_van/pickup")
FSA_PATTERN = re.compile(r"^[A-Z][0-9][A-Z]$")
METRICS = (
    "vehicle_count", "ev_count", "active_ev_count", "total_co2_kg_per_day",
    "co2_kg_per_ev_per_day", "total_electricity_kwh_per_day", "electricity_kwh_per_ev_per_day",
    "total_distance_km_per_day",
)
PREDICTION_MODEL = "all_prediction_gompertz"
GOMPERTZ_FIT_END_YEAR = 2040
SCHEMA_VERSION = 3
FLEET_CONTROL_BASIS = "eligible_model_types"


@dataclass
class BatchOptions:
    events: Path = ROOT / "data/MATSim/events/output_events_100.xml.gz"
    vehicles: Path = ROOT / "data/MATSim/vehicles/output_allVehicles_with_events_100_ids.xml.gz"
    network: Path = ROOT / "data/MATSim/network/QC_network_fixed_1022.xml"
    fsa_lookup: Path = ROOT / "data/FSA/agent_id_fsa_table.csv"
    fsa_shapes: Path = ROOT / "data/FSA/quebec_fsa/quebec_fsa.shp"
    ownership_dir: Path = ROOT / "data/vehicles/ownership/personal_ownership"
    population_dir: Path = ROOT / "data/population/fsa_projected_pop"
    reference_shares: Path = ROOT / "data/vehicles/fsa_vehicle_share_2020.parquet"
    bev_shares: Path = ROOT / "data_post-processing/results/battery_electric_vehicle_type_share_quebec.csv"
    emission_module: Path = ROOT / "matsim-emissions"
    output_dir: Path = ROOT / DEFAULT_OUTPUT
    scenarios: tuple[str, ...] = DEFAULT_SCENARIOS
    seeds: tuple[int, ...] = DEFAULT_SEEDS
    coordinates_crs: str = "EPSG:32187"
    resume: bool = True
    keep_emission_events: bool = False
    java_heap: str = "4g"
    chunksize: int = 300_000
    stage: str = "all"

    @property
    def template(self):
        return self.emission_module / "QC_input_data/config/config_average.xml"

    @property
    def factor_dir(self):
        return self.emission_module / "QC_input_data/emission_factor_table"


@dataclass
class EmissionSummary:
    """Non-bus CO2 grams, indexed by vehicle/link; values are [warm, cold]."""

    vehicle_grams: dict[str, list[float]]
    link_grams: dict[str, list[float]]
    counts: dict[str, int]
    joint_grams: dict[tuple[str, str], list[float]] | None = None


def log(message: str) -> None:
    print(f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}", flush=True)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def write_frame(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.stem + ".tmp" + path.suffix)
    if path.suffix == ".parquet":
        frame.to_parquet(temporary, index=False, engine="pyarrow", compression="snappy")
    else:
        frame.to_csv(temporary, index=False, float_format="%.12g")
    temporary.replace(path)


def identity(path: Path) -> dict[str, Any]:
    """Hash small inputs/artifacts; identify large dumps by size and mtime."""
    stat = path.stat()
    value = {"path": str(path.resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    if stat.st_size <= 64 * 1024 * 1024:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        value["sha256"] = digest.hexdigest()
    return value


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def save_stage(path: Path, key: str, outputs: list[Path], **details) -> None:
    write_json(path, {"fingerprint": key, "outputs": [identity(p) for p in outputs], **details})


def completed_stage(path: Path, key: str, resume: bool = True) -> dict[str, Any] | None:
    if not resume or not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state["fingerprint"] != key:
            return None
        for artifact in state["outputs"]:
            if identity(Path(artifact["path"])) != artifact:
                return None
        return state
    except (OSError, ValueError, KeyError):
        return None


def valid_fsa(value: Any) -> bool:
    return bool(FSA_PATTERN.fullmatch(str(value).strip().upper()))


def read_vehicle_inventory(path: Path) -> tuple[list[str], set[str]]:
    """Use type, rather than network-mode events, to identify buses."""
    personal, buses, seen = [], set(), set()
    with core.open_text(path) as stream:
        context = ET.iterparse(stream, events=("start", "end"))
        _, root = next(context)
        for event, element in context:
            if event == "end" and element.tag.rsplit("}", 1)[-1] == "vehicle":
                vehicle = element.get("id")
                if not vehicle or vehicle in seen:
                    raise ValueError(f"Missing or duplicate vehicle ID: {vehicle!r}")
                seen.add(vehicle)
                if (element.get("type") or "").lower() == "bus":
                    buses.add(vehicle)
                else:
                    personal.append(vehicle)
                root.clear()
    if not personal:
        raise ValueError("The vehicle input contains no non-bus vehicles.")
    return sorted(personal), buses


def scan_xml(path: Path, handler: Callable[[dict[str, str]], None]) -> int:
    """SAX-style parsing keeps memory independent of the event-file length."""
    parser = xml.parsers.expat.ParserCreate()
    count = 0
    last = time.monotonic()

    def start(tag, attributes):
        nonlocal count
        if tag == "event":
            count += 1
            handler(attributes)

    parser.StartElementHandler = start
    with path.open("rb") as raw:
        stream = gzip.GzipFile(fileobj=raw) if path.suffix == ".gz" else raw
        try:
            while True:
                chunk = stream.read(4 * 1024 * 1024)
                if not chunk:
                    break
                parser.Parse(chunk, False)
                if time.monotonic() - last >= 30:
                    log(f"{path.name}: {count:,} events; {100 * raw.tell() / max(path.stat().st_size, 1):.1f}% input")
                    last = time.monotonic()
            parser.Parse(b"", True)
        finally:
            if stream is not raw:
                stream.close()
    return count


def scan_mobility(events: Path, personal: set[str], buses: set[str], lengths: dict[str, float]):
    homes, drivers, metres = {}, {}, defaultdict(float)
    diagnostics = Counter()
    missing_links, unknown_vehicles = Counter(), Counter()

    def handle(event):
        kind = event.get("type")
        if kind in ("actstart", "actend") and event.get("actType") == "home":
            person = event.get("person")
            if person and event.get("x") is not None and event.get("y") is not None:
                xy = (float(event["x"]), float(event["y"]))
                if not all(math.isfinite(v) for v in xy):
                    raise ValueError(f"Non-finite home coordinates: {person}")
                if person in homes and homes[person] != xy:
                    diagnostics["conflicting_home_events"] += 1
                homes.setdefault(person, xy)
        elif kind == "vehicle enters traffic":
            vehicle, person = event.get("vehicle"), event.get("person")
            if vehicle in personal and person:
                if vehicle in drivers and drivers[vehicle] != person:
                    raise ValueError(f"Vehicle {vehicle} has multiple drivers; home attribution is ambiguous.")
                drivers[vehicle] = person
            elif vehicle and vehicle not in buses and vehicle not in personal:
                unknown_vehicles[vehicle] += 1
        elif kind == "left link":
            vehicle, link = event.get("vehicle"), event.get("link")
            if link not in lengths:
                missing_links[link or "(missing)"] += 1
            elif vehicle in personal:
                metres[vehicle] += lengths[link]
            if vehicle and vehicle not in personal and vehicle not in buses:
                unknown_vehicles[vehicle] += 1

    count = scan_xml(events, handle)
    diagnostics.update({"events": count, "home_persons": len(homes), "active_non_bus_vehicles": len(metres)})
    diagnostics["missing_link_events"] = sum(missing_links.values())
    diagnostics["unknown_vehicle_events"] = sum(unknown_vehicles.values())
    if missing_links or unknown_vehicles:
        raise ValueError(f"Events incompatible with network/vehicles: missing links {missing_links.most_common(10)}; "
                         f"unknown vehicles {unknown_vehicles.most_common(10)}")
    return homes, drivers, dict(metres), dict(diagnostics)


def locate_homes(homes: dict[str, tuple[float, float]], shapes_path: Path, crs: str):
    import geopandas as gpd

    points = pd.DataFrame([(person, *xy) for person, xy in homes.items()], columns=["agent_id", "x", "y"])
    if points.empty:
        return {}, {"spatial_unmatched_persons": 0, "boundary_ambiguous_persons": 0}
    points = gpd.GeoDataFrame(points, geometry=gpd.points_from_xy(points.x, points.y), crs=crs)
    shapes = gpd.read_file(shapes_path)
    if shapes.crs is None or "CFSAUID" not in shapes:
        raise ValueError("FSA shapefile must have a CRS and CFSAUID column.")
    shapes = shapes.to_crs(crs)
    joined = gpd.sjoin(points, shapes[["CFSAUID", "geometry"]], how="left", predicate="intersects")
    matched = joined.loc[joined.CFSAUID.notna()].sort_values(["agent_id", "CFSAUID"])
    ambiguous = int((matched.groupby("agent_id").CFSAUID.nunique() > 1).sum())
    # Shared polygon boundaries get a stable choice, independent of file order.
    matched = matched.drop_duplicates("agent_id")
    result = {str(r.agent_id): str(r.CFSAUID).strip().upper() for r in matched.itertuples()}
    return result, {"spatial_unmatched_persons": len(homes) - len(result), "boundary_ambiguous_persons": ambiguous}


def prepare_mobility(options: BatchOptions, cache: Path, key: str, lengths: dict[str, float]):
    marker, output = cache / "mobility.done.json", cache / "vehicles.parquet"
    personal, buses = read_vehicle_inventory(options.vehicles)
    if completed_stage(marker, key, options.resume):
        log("Reusing validated mobility cache")
        return pd.read_parquet(output), buses
    log("Scanning 100% events once for homes, drivers and vehicle distances")
    homes, drivers, metres, diagnostics = scan_mobility(options.events, set(personal), buses, lengths)
    home_fsa, spatial_diagnostics = locate_homes(homes, options.fsa_shapes, options.coordinates_crs)
    lookup = core.read_fsa_lookup(options.fsa_lookup)
    diagnostics.update(spatial_diagnostics)
    records = []
    for vehicle in personal:
        agent = drivers.get(vehicle, vehicle)
        fsa, source = home_fsa.get(agent), "event_home"
        if not valid_fsa(fsa):
            fsa, source = lookup.get(agent), "existing_lookup"
        if not valid_fsa(fsa):
            fsa, source = "UNKNOWN", "unmatched"
        records.append((vehicle, agent, fsa, source, metres.get(vehicle, 0.0)))
    frame = pd.DataFrame(records, columns=["vehicle_id", "agent_id", "fsa", "fsa_source", "distance_metres_per_day"])
    diagnostics["non_bus_vehicles"] = len(frame)
    diagnostics["bus_vehicles"] = len(buses)
    diagnostics["vehicle_fsa_sources"] = {str(k): int(v) for k, v in frame.fsa_source.value_counts().items()}
    diagnostics["lookup_disagreements"] = sum(
        valid_fsa(lookup.get(agent)) and lookup[agent] != fsa for agent, fsa in home_fsa.items()
    )
    write_frame(output, frame)
    homes_output = cache / "home_fsa_lookup.parquet"
    write_frame(homes_output, pd.DataFrame(sorted(home_fsa.items()), columns=["agent_id", "fsa"]))
    unmatched_output = cache / "unmatched_vehicles.csv"
    write_frame(unmatched_output, frame.loc[frame.fsa == "UNKNOWN"])
    diagnostic_output = cache / "mobility_diagnostics.json"
    write_json(diagnostic_output, diagnostics)
    save_stage(marker, key, [output, homes_output, unmatched_output, diagnostic_output])
    return frame, buses


def prepare_link_lookup(options: BatchOptions, cache: Path, key: str, links: set[str]):
    path, diagnostic = cache / "link_fsa_lookup.parquet", cache / "link_lookup_diagnostics.json"
    marker = cache / "link_lookup.done.json"
    if completed_stage(marker, key, options.resume):
        lookup, report = pd.read_parquet(path), json.loads(diagnostic.read_text())
    else:
        log("Assigning network link midpoints to geographic FSAs")
        lookup, report = locate_link_midpoints(options.network, options.fsa_shapes, options.coordinates_crs, PC_QC)
        write_frame(path, lookup)
        write_json(diagnostic, report)
        save_stage(marker, key, [path, diagnostic])
    if not lookup.link_id.is_unique or set(lookup.link_id) != links or lookup.emission_fsa.isna().any():
        raise ValueError("Invalid or incompatible link/FSA lookup")
    return lookup, report


def aggregate_history(options: BatchOptions, fsas: set[str], cache: Path, key: str):
    counts_path, totals_path = cache / "historical_counts.parquet", cache / "historical_raw_totals.parquet"
    marker = cache / "history.done.json"
    if completed_stage(marker, key, options.resume):
        return pd.read_parquet(counts_path), pd.read_parquet(totals_path)
    records, totals = [], []
    for year in range(2013, 2021):
        path = options.ownership_dir / f"Personal_McGill_SAAQ_{year}_2024-01-10.csv"
        log(f"Aggregating {year} SAAQ history by FSA")
        fleet, entrants, raw_size, raw_new, raw_exit = (Counter() for _ in range(5))
        for chunk in pd.read_csv(path, usecols=["AnneeSAAQ", "RTA", "Entrant", "Sortant", "vehicle_type"],
                                 dtype={"RTA": "string", "vehicle_type": "string"}, chunksize=options.chunksize):
            chunk["RTA"] = chunk.RTA.str.strip().str.upper()
            chunk = chunk.loc[chunk.RTA.isin(fsas)]
            if chunk.empty:
                continue
            if not chunk.AnneeSAAQ.eq(year).all():
                raise ValueError(f"Registration year mismatch in {path}")
            for subset, counter in ((chunk, raw_size), (chunk.loc[chunk.Entrant.eq(1)], raw_new),
                                    (chunk.loc[chunk.Sortant.eq(1)], raw_exit)):
                counter.update(subset.groupby("RTA").size().to_dict())
            # Same eligible types as composition.historic_fleet_composition.
            # Raw personal totals are retained for scope diagnostics only;
            # forecast calibration uses eligible fleet and entrant counts.
            eligible = chunk.loc[~chunk.vehicle_type.isin(["unknown", "other", "hev_van/pickup"])]
            for subset, counter in ((eligible, fleet), (eligible.loc[eligible.Entrant.eq(1)], entrants)):
                counter.update(subset.groupby(["RTA", "vehicle_type"]).size().to_dict())
        for (fsa, kind), count in sorted(fleet.items()):
            records.append((fsa, year, kind, count, entrants[fsa, kind]))
        for fsa, size in sorted(raw_size.items()):
            totals.append((fsa, year, size, raw_new[fsa], raw_exit[fsa]))
    counts = pd.DataFrame(records, columns=["fsa", "year", "vehicle_type", "fleet_count", "entrant_count"])
    raw = pd.DataFrame(totals, columns=["fsa", "year", "size", "new", "exit"])
    write_frame(counts_path, counts)
    write_frame(totals_path, raw)
    save_stage(marker, key, [counts_path, totals_path])
    return counts, raw


def checked_shares(values: dict[str, float]) -> dict[str, float]:
    unknown = set(values) - set(CATEGORIES)
    if unknown:
        raise ValueError(f"Unsupported predicted vehicle types: {sorted(unknown)}")
    array = np.array([float(values.get(kind, 0.0)) for kind in CATEGORIES])
    if not np.isfinite(array).all() or (array < 0).any() or array.sum() <= 0:
        raise ValueError("Vehicle shares must be finite, nonnegative, and have positive total mass.")
    array /= array.sum()
    return dict(zip(CATEGORIES, map(float, array)))


def validate_prediction_audit(prediction: pd.DataFrame, scenario: str) -> dict:
    """Require evidence from the actual fit, not just a manifest model label."""
    audit = prediction.attrs.get("gompertz", {})
    baseline = audit.get("baseline_fit") or {}
    expected_years = list(range(2021, GOMPERTZ_FIT_END_YEAR + 1))
    if (audit.get("model") != PREDICTION_MODEL or audit.get("scenario") != scenario
            or audit.get("fit_end_year") != GOMPERTZ_FIT_END_YEAR
            or baseline.get("anchor_year") != 2020
            or list(baseline.get("fit_years", [])) != expected_years
            or [row["year"] for row in audit.get("baseline_targets", [])] != expected_years):
        raise ValueError("Prediction is not the required 2021-2040 All-prediction Gompertz fit")
    fits = [baseline]
    if scenario in ("acc_adopt", "del_adopt"):
        fitted = audit.get("scenario_fit") or {}
        cfg = SCN_CONFIGS[scenario]
        anchor_year, factor = cfg.get("anchor_year", 2024), cfg["factor"]
        if cfg["type"] == "ev_gompertz_scaled_projection":
            years = list(range(anchor_year + 1, GOMPERTZ_FIT_END_YEAR + 1))
            if (audit.get("scenario_factor") != factor or fitted.get("anchor_year") != anchor_year
                    or list(fitted.get("fit_years", [])) != years
                    or [row["year"] for row in audit.get("scenario_targets", [])] != years):
                raise ValueError(f"{scenario} must fit all scaled 2025-2040 targets from the BAU 2024 anchor")
        else:
            target_year = cfg.get("target_year", 2035)
            source = cfg.get("target_source", "baseline")
            targets = audit.get("scenario_targets", [])
            if (audit.get("scenario_model") != "two_anchor_gompertz"
                    or audit.get("scenario_factor") != factor
                    or audit.get("scenario_target_source") != source
                    or fitted.get("anchor_year") != anchor_year
                    or fitted.get("target_year") != target_year
                    or list(fitted.get("fit_years", [])) != [anchor_year, target_year]
                    or fitted.get("lower") != 0 or fitted.get("upper") != cfg.get("ceiling", 1)
                    or len(targets) != 1 or targets[0].get("year") != target_year
                    or targets[0].get("target_source") != source):
                raise ValueError(f"{scenario} must use the configured two-anchor Gompertz model")
            def bau_at(year):
                return math.exp(-baseline["a"] * math.exp(-baseline["k"] * (year - baseline["anchor_year"])))

            anchor = bau_at(anchor_year)
            reference = (next(row["target_share"] for row in audit["baseline_targets"] if row["year"] == target_year)
                         if source == "first_stage" else bau_at(target_year))
            scaled = factor * reference
            bounded = min(scaled, cfg.get("ceiling", 1) - 1e-9)
            target = min(anchor + cfg.get("min_target_delta", 1e-9), cfg.get("ceiling", 1) - 1e-9) if bounded <= anchor else bounded
            record = targets[0]
            expected = {"anchor_share": anchor, "target_share": target}
            if cfg.get("match_baseline_initial_slope", False):
                expected["initial_k"] = min(2 * float(fitted.get("k", math.nan)), baseline["k"])
            for name, value in expected.items():
                if not math.isclose(float(fitted.get(name, math.nan)), value, abs_tol=1e-12, rel_tol=1e-12):
                    raise ValueError(f"Invalid two-anchor {name} for {scenario}")
            for name, value in (("source_share", reference), ("scaled_target_share", scaled), ("target_share", target)):
                if not math.isclose(float(record.get(name, math.nan)), value, abs_tol=1e-12, rel_tol=1e-12):
                    raise ValueError(f"Invalid two-anchor target record: {name}")
            if source == "first_stage" and not math.isclose(record.get("first_stage_share", math.nan), reference, abs_tol=1e-12):
                raise ValueError("The two-anchor target must come from the first-stage projection")
            if (record.get("clipped") != (bounded != scaled)
                    or record.get("monotonic_adjusted") != (target != bounded)
                    or audit.get("clipped_target_count") != int(bounded != scaled)
                    or audit.get("monotonic_adjusted_target_count") != int(target != bounded)):
                raise ValueError("Invalid two-anchor boundary-adjustment audit")
            for year, value in ((anchor_year, anchor), (target_year, target)):
                if ("electric" not in prediction.index or year not in prediction.columns
                        or not math.isclose(float(prediction.loc["electric", year]), value, abs_tol=1e-12, rel_tol=1e-12)):
                    raise ValueError(f"Predicted EV share misses the two-anchor constraint in {year}")
            # Check actual intermediate values as well as the two endpoints:
            # an old constant-rate path can otherwise pass endpoint checks.
            for year in prediction.columns:
                if year <= anchor_year:
                    expected_value = bau_at(year)
                else:
                    t, duration = year-anchor_year, target_year-anchor_year
                    progress = fitted["k"] * t
                    if cfg.get("match_baseline_initial_slope", False):
                        ramp = min(t, duration)
                        initial_k = expected["initial_k"]
                        difference = fitted["k"]-initial_k
                        progress = ramp*(initial_k+difference*ramp/duration)+(t-ramp)*(fitted["k"]+difference)
                    expected_value = min(max(math.exp(-fitted["a"]*math.exp(-progress)), 1e-9), 1-1e-9)
                if not math.isclose(float(prediction.loc["electric", year]), expected_value, rel_tol=1e-12, abs_tol=1e-12):
                    raise ValueError(f"Invalid smooth two-anchor EV path in {year} for {scenario}")
        fits.append(fitted)
    for fit in fits:
        if any(not math.isfinite(float(fit.get(name, math.nan))) or float(fit[name]) <= 0 for name in ("a", "k")):
            raise ValueError("Gompertz fit must have finite positive a and k parameters")
        if not 0 < float(fit.get("anchor_share", math.nan)) < 1:
            raise ValueError("Gompertz fit has an invalid observed/BAU anchor share")
    return deepcopy(audit)


def eligible_fleet_controls(history: pd.DataFrame, population: pd.DataFrame):
    """Use the exact eligible-count calibration of the latest city stock model."""
    annual = history.groupby("year", as_index=False)[["fleet_count", "entrant_count"]].sum()
    sizes = annual.rename(columns={"fleet_count": "size", "entrant_count": "new"})
    controls = project_fleet_controls(sizes, population)
    years = list(range(2021, 2041))
    if not set(years).issubset(controls.index):
        raise ValueError("Population controls do not cover 2021-2040")
    if not np.isfinite(controls.loc[years, ["fleet_size", "new", "implied_exit"]]).all().all():
        raise ValueError("Non-finite fleet controls")
    if controls.loc[years, ["fleet_size", "new", "implied_exit"]].lt(0).any().any():
        raise ValueError("Negative eligible fleet, entrants or implied exits")
    observed = controls.loc[controls.index.isin(range(2013, 2021))]
    return controls, {"fleet_control_basis": FLEET_CONTROL_BASIS,
        "calibration_years": observed.index.astype(int).tolist(),
        "vehicles_per_person": float(observed.veh_per_pers.mean()),
        "entrants_per_person": float(observed.new_per_pers.mean())}


def validate_stock_controls(stock, controls, mix, history):
    years = list(range(2021, 2041))
    if not set([2020, *years]).issubset(stock.columns):
        raise ValueError("Stock does not cover 2020-2040")
    if not np.isfinite(stock.to_numpy()).all() or stock.lt(0).any().any():
        raise ValueError("Invalid or negative vehicle stock")
    start = history.loc[history.year.eq(2020)].set_index("vehicle_type").fleet_count.reindex(stock.index, fill_value=0)
    np.testing.assert_allclose(stock[2020], start, rtol=0, atol=1e-6)
    np.testing.assert_allclose(stock[years].sum(), controls.loc[years, "fleet_size"], rtol=0, atol=1e-6)
    opening = stock[[y-1 for y in years]].set_axis(years, axis=1)
    additions = mix[years].reindex(stock.index).mul(controls.loc[years, "new"], axis=1)
    exits = opening + additions - stock[years]
    if not np.isfinite(exits.to_numpy()).all() or exits.lt(-1e-7).any().any() or (exits-opening).gt(1e-7).any().any():
        raise ValueError("Invalid retirements or retirement exceeds available stock")
    np.testing.assert_allclose(exits.sum(), controls.loc[years, "implied_exit"], rtol=0, atol=1e-6)
    return {"stock_conservation_passed": True,
        "max_total_stock_control_residual": float((stock[years].sum()-controls.loc[years, "fleet_size"]).abs().max())}


def build_distributions(options: BatchOptions, base: pd.DataFrame, cache: Path, key: str):
    output, marker = cache / "distributions.json", cache / "distributions.done.json"
    distribution_key = fingerprint({"inputs": key, "scenarios": list(options.scenarios)})
    if completed_stage(marker, distribution_key, options.resume):
        return json.loads(output.read_text(encoding="utf-8"))
    fsas = set(PC_QC) | {f for f in base.fsa.unique() if valid_fsa(f)}
    counts, raw_totals = aggregate_history(options, fsas, cache, key)
    include_ref = "2020_REF" in options.scenarios
    reference = core.read_vehicle_distribution(options.reference_shares) if include_ref else {}
    result = {label: {"shares": {}, "fleet_sizes": {}, "fallback_reasons": {}} for label in options.scenarios}
    future_labels = [label for label in options.scenarios if label != "2020_REF"]
    annual = counts.groupby(["fsa", "year"], as_index=False)[["fleet_count", "entrant_count"]].sum()
    scope = raw_totals.merge(annual, on=["fsa", "year"], how="outer", validate="one_to_one")
    scope["excluded_fleet_count"] = scope["size"]-scope.fleet_count.fillna(0)
    scope["excluded_entrant_count"] = scope["new"]-scope.entrant_count.fillna(0)
    scope_path = cache / "history_scope_diagnostics.csv"
    write_frame(scope_path, scope)
    diagnostics, fits = [], []
    for fsa in sorted(fsas):
        history = counts.loc[counts.fsa.eq(fsa)]
        ref_size = float(history.loc[history.year.eq(2020), "fleet_count"].sum())
        if include_ref and fsa in reference:
            try:
                result["2020_REF"]["shares"][fsa] = checked_shares(dict(reference[fsa]))
                result["2020_REF"]["fleet_sizes"][fsa] = ref_size
            except ValueError as error:
                result["2020_REF"]["fallback_reasons"][fsa] = str(error)
        elif include_ref:
            result["2020_REF"]["fallback_reasons"][fsa] = "No 2020 historical share row"
        if not future_labels:
            continue
        try:
            if set(history.year.unique()) != set(range(2013, 2021)):
                raise ValueError("Incomplete 2013-2020 fleet history")
            historic_frames = [group[["year", "vehicle_type", "fleet_count"]].rename(
                columns={"year": "AnneeSAAQ", "fleet_count": "count"})
                for _, group in history.groupby("year", sort=True)]
            entrant_2020 = history.loc[history.year.eq(2020) & history.entrant_count.gt(0)].set_index("vehicle_type").entrant_count
            initial = (entrant_2020 / entrant_2020.sum()).to_dict()
            trends = composition.get_growth_trends(historic_frames)
            if "electric" not in initial or not all(math.isfinite(trends[t]) for t in initial):
                raise ValueError("EV initial share or finite growth rates unavailable")
            population_path = options.population_dir / f"{fsa}_projected_pop.csv"
            population = pd.read_csv(population_path, thousands=",").set_index("year")
            if population.index.has_duplicates or not np.isfinite(population.persons).all() or population.persons.le(0).any():
                raise ValueError("Invalid or duplicate population observations")
            controls, calibration = eligible_fleet_controls(history, population)
        except (ValueError, KeyError, OSError, ZeroDivisionError) as error:
            for label in future_labels:
                result[label]["fallback_reasons"][fsa] = str(error)
            diagnostics.append({"fsa": fsa, "scenario": "all_future", "reason": str(error)})
            continue
        for label in future_labels:
            scenario = label.removeprefix("2035_")
            try:
                new_mix = composition.predict_composition_trend(
                    initial, trends, start_year=2021, end_year=2041, scenario=scenario,
                    gompertz_fit_end_year=GOMPERTZ_FIT_END_YEAR,
                )
                audit = validate_prediction_audit(new_mix, scenario)
                if not np.isfinite(new_mix.to_numpy()).all() or new_mix.lt(0).any().any():
                    raise ValueError("Invalid new-vehicle composition")
                np.testing.assert_allclose(new_mix.sum(axis=0), 1.0, atol=1e-9)
                stock = growth.predict_fleet_over_time(historic_frames, controls, new_mix, fsa, write_outputs=False, scenario=scenario)
                stock_audit = validate_stock_controls(stock, controls, new_mix, history)
                target = stock[2035]
                shares = checked_shares(target.to_dict())
                result[label]["shares"][fsa] = shares
                result[label]["fleet_sizes"][fsa] = float(target.sum())
                fits.append({"fsa": fsa, "scenario": scenario, **audit, **calibration, **stock_audit})
            except (ValueError, KeyError, ZeroDivisionError, OverflowError, AssertionError, RuntimeError) as error:
                result[label]["fallback_reasons"][fsa] = str(error)
                diagnostics.append({"fsa": fsa, "scenario": scenario, "reason": str(error)})
    for label, distribution in result.items():
        city_fsas = [f for f in sorted(PC_QC) if f in distribution["shares"] and distribution["fleet_sizes"].get(f, 0) > 0]
        total = sum(distribution["fleet_sizes"][f] for f in city_fsas)
        if total <= 0:
            raise ValueError(f"No valid city fleets available to construct the {label} fallback")
        distribution["city_average"] = checked_shares({kind: sum(distribution["shares"][f][kind] * distribution["fleet_sizes"][f]
                                                                  for f in city_fsas) / total for kind in CATEGORIES})
        distribution["city_average_fsas"] = city_fsas
        distribution["city_average_fleet_size"] = total
    write_json(output, result)
    diagnostics_path = cache / "prediction_diagnostics.json"
    write_json(diagnostics_path, {"forecast_years": [2021, 2040], "scenario_settings": SCN_CONFIGS,
                                 "scenarios": list(options.scenarios), "fleet_control_basis": FLEET_CONTROL_BASIS,
                                 "prediction_model": PREDICTION_MODEL,
                                 "gompertz_fit_end_year": GOMPERTZ_FIT_END_YEAR,
                                 "fits": fits, "fallbacks": diagnostics})
    save_stage(marker, distribution_key, [output, diagnostics_path, scope_path])
    return result


def assign_frame(base: pd.DataFrame, distribution: dict, year: int, scenario: str, seed: int, body_shares: dict, ev_module):
    """One draw per sorted non-bus vehicle provides paired scenario replicates."""
    rng = random.Random(seed)
    records = []
    for row in base.sort_values("vehicle_id").itertuples(index=False):
        local = distribution["shares"].get(row.fsa)
        reason = "local" if local is not None else ("unknown_fsa" if row.fsa == "UNKNOWN" else "missing_fsa_distribution")
        shares = local if local is not None else distribution["city_average"]
        kind = rng.choices(CATEGORIES, weights=[shares[k] for k in CATEGORIES], k=1)[0]
        xml_kind = core.VEHICLE_TYPE_ALIAS.get(kind, kind)
        body, rate = "", 0.0
        if kind == "electric":
            body = ev_module.assign_vehicle_type(row.agent_id, scenario, body_shares)
            rate = ev_module.KWH_PER_KM_BY_TYPE[body]
        records.append((row.vehicle_id, row.agent_id, row.fsa, row.fsa_source, xml_kind, reason,
                        body, rate, row.distance_metres_per_day / 1000,
                        row.distance_metres_per_day / 1000 * rate))
    return pd.DataFrame(records, columns=["vehicle_id", "agent_id", "fsa", "fsa_source", "vehicle_type",
        "distribution_source", "bev_body_type", "kwh_per_km", "distance_km_per_day", "electricity_kwh_per_day"])


def write_assigned_vehicles(source: Path, target: Path, assigned: pd.DataFrame) -> None:
    with core.open_text(source) as stream:
        tree = ET.parse(stream)
    root = tree.getroot()
    namespace = root.tag.rsplit("}", 1)[0] + "}" if "}" in root.tag else ""
    definitions = ET.fromstring(core.VEHICLE_TYPE_XML)
    templates = {node.get("id"): node for node in definitions}
    # Convert helper templates to the actual root namespace, including fixtures.
    for template in templates.values():
        for node in template.iter():
            node.tag = namespace + node.tag.rsplit("}", 1)[-1]
    for node in list(root):
        if node.tag.rsplit("}", 1)[-1] != "vehicleType":
            continue
        kind = node.get("id")
        if kind == "Bus":
            # Keep capacities and transit metadata; supply only HBEFA metadata.
            for engine in list(node):
                if engine.tag.rsplit("}", 1)[-1] == "engineInformation":
                    node.remove(engine)
            # vehicleDefinitions_v2.0.xsd uses a sequence: engineInformation
            # follows maximumVelocity and precedes all of these optional fields.
            following = {"costInformation", "passengerCarEquivalents", "networkMode", "flowEfficiencyFactor"}
            engine_at = next((i for i, child in enumerate(node)
                              if child.tag.rsplit("}", 1)[-1] in following), len(node))
            node.insert(engine_at, deepcopy(templates["Bus"].find(namespace + "engineInformation")))
        elif kind in templates:
            root.remove(node)
    insert_at = next((i for i, node in enumerate(root) if node.tag.rsplit("}", 1)[-1] == "vehicle"), len(root))
    for kind, template in templates.items():
        if kind != "Bus":
            root.insert(insert_at, deepcopy(template))
            insert_at += 1
    kinds = dict(zip(assigned.vehicle_id, assigned.vehicle_type))
    seen = set()
    for node in root:
        if node.tag.rsplit("}", 1)[-1] == "vehicle" and node.get("id") in kinds:
            vehicle = node.get("id")
            node.set("type", kinds[vehicle])
            seen.add(vehicle)
    if seen != set(kinds):
        raise ValueError("Assigned vehicle IDs do not match the input vehicle inventory")
    ET.register_namespace("", "http://www.matsim.org/files/dtd")
    temporary = target.with_name(target.name + ".tmp")
    with temporary.open("wb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as stream:
            tree.write(stream, encoding="utf-8", xml_declaration=True)
    temporary.replace(target)


def summarize_emissions(path: Path, personal: set[str], buses: set[str], links: set[str], *,
                        vehicle_home_fsa: dict[str, str] | None = None,
                        link_location_fsa: dict[str, str] | None = None) -> EmissionSummary:
    """Aggregate vehicles, links and optional home/location pairs in one pass."""
    vehicles, roads = defaultdict(lambda: [0.0, 0.0]), defaultdict(lambda: [0.0, 0.0])
    spatial = vehicle_home_fsa is not None or link_location_fsa is not None
    if spatial:
        if vehicle_home_fsa is None or link_location_fsa is None or set(vehicle_home_fsa) != personal or set(link_location_fsa) != links:
            raise ValueError("Joint aggregation requires complete vehicle-home and link-location maps")
        if any(not isinstance(f, str) or not f for f in [*vehicle_home_fsa.values(), *link_location_fsa.values()]):
            raise ValueError("Missing home/location FSA; use UNKNOWN for spatially unmatched records")
    joint = defaultdict(lambda: [0.0, 0.0])
    counts = Counter()

    def handle(event):
        kind = event.get("type")
        if kind not in ("warmEmissionEvent", "coldEmissionEvent"):
            return
        vehicle = event.get("vehicleId") or event.get("vehicle")
        if vehicle in buses:
            counts["excluded_bus_events"] += 1
            return
        if vehicle not in personal:
            raise ValueError(f"Emission event contains unknown vehicle {vehicle!r}")
        link = event.get("linkId") or event.get("link")
        if link not in links:
            raise ValueError(f"Emission event contains missing/unknown link {link!r} for vehicle {vehicle}")
        if "CO2" not in event:
            raise ValueError(f"CO2 missing from {kind} for {vehicle}")
        try:
            value = float(event["CO2"])
        except ValueError as error:
            raise ValueError(f"Invalid CO2 value for vehicle {vehicle}: {event['CO2']!r}") from error
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid CO2 value for vehicle {vehicle}: {value}")
        component = 0 if kind == "warmEmissionEvent" else 1
        vehicles[vehicle][component] += value
        roads[link][component] += value
        if not math.isfinite(vehicles[vehicle][component]) or not math.isfinite(roads[link][component]):
            raise ValueError(f"CO2 accumulation overflow for vehicle {vehicle}, link {link}")
        if spatial:
            pair = vehicle_home_fsa[vehicle], link_location_fsa[link]
            joint[pair][component] += value
            if not math.isfinite(joint[pair][component]):
                raise ValueError(f"CO2 accumulation overflow for FSA pair {pair}")
        counts[kind] += 1

    scan_xml(path, handle)
    return EmissionSummary(dict(vehicles), dict(roads), dict(counts), dict(joint) if spatial else None)


def daily_fsa_results(assigned: pd.DataFrame, emissions: EmissionSummary, fsas: list[str], year: int, scenario: str, seed: int):
    audit = assigned.copy()
    for index, column in enumerate(CO2_COLUMNS[:2]):
        audit[column] = audit.vehicle_id.map({v: amounts[index] for v, amounts in emissions.vehicle_grams.items()}).fillna(0) / 1000.0
    audit["co2_kg_per_day"] = audit.warm_co2_kg_per_day + audit.cold_co2_kg_per_day
    audit["ev_count"] = audit.vehicle_type.eq("electric").astype(int)
    audit["active_ev_count"] = (audit.vehicle_type.eq("electric") & audit.distance_km_per_day.gt(0)).astype(int)
    result = audit.groupby("fsa").agg(vehicle_count=("vehicle_id", "size"), ev_count=("ev_count", "sum"),
        active_ev_count=("active_ev_count", "sum"), total_co2_kg_per_day=("co2_kg_per_day", "sum"),
        total_electricity_kwh_per_day=("electricity_kwh_per_day", "sum"),
        total_distance_km_per_day=("distance_km_per_day", "sum")).reindex(fsas, fill_value=0)
    denominator = result.ev_count.replace(0, np.nan)
    result["co2_kg_per_ev_per_day"] = result.total_co2_kg_per_day / denominator
    result["electricity_kwh_per_ev_per_day"] = result.total_electricity_kwh_per_day / denominator
    result = result.reset_index(names="fsa")
    result.insert(0, "seed", seed)
    result.insert(0, "scenario", scenario)
    result.insert(0, "year", year)
    result = result[["year", "scenario", "seed", "fsa", *METRICS]]
    if int(result.vehicle_count.sum()) != len(audit) or int(result.ev_count.sum()) != int(audit.ev_count.sum()):
        raise ValueError("FSA vehicle-count conservation failed")
    for actual, expected in ((result.total_co2_kg_per_day.sum(), math.fsum(x for amounts in emissions.vehicle_grams.values() for x in amounts) / 1000),
                             (result.total_electricity_kwh_per_day.sum(), math.fsum(audit.electricity_kwh_per_day)),
                             (result.total_distance_km_per_day.sum(), math.fsum(audit.distance_km_per_day))):
        if not math.isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-6):
            raise ValueError(f"FSA total conservation failed: {actual} != {expected}")
    audit = audit.drop(columns=["ev_count", "active_ev_count"])
    audit.insert(0, "seed", seed)
    audit.insert(0, "scenario", scenario)
    audit.insert(0, "year", year)
    return result, audit


def daily_link_results(emissions: EmissionSummary, links: set[str], year: int, scenario: str, seed: int) -> pd.DataFrame:
    """Keep the same full-network row set in every replicate, including zeros."""
    if set(emissions.link_grams) - links:
        raise ValueError("Emission summary contains links outside the network")
    frame = pd.DataFrame([(link, *emissions.link_grams.get(link, [0.0, 0.0])) for link in sorted(links)],
                         columns=["link_id", *CO2_COLUMNS[:2]])
    frame[list(CO2_COLUMNS[:2])] = frame[list(CO2_COLUMNS[:2])] / 1000.0
    frame["co2_kg_per_day"] = frame.warm_co2_kg_per_day + frame.cold_co2_kg_per_day
    frame.insert(0, "seed", seed)
    frame.insert(0, "scenario", scenario)
    frame.insert(0, "year", year)
    return frame


def validate_daily_results(fsa: pd.DataFrame, vehicles: pd.DataFrame, links: pd.DataFrame) -> dict[str, float]:
    """Check both emission components and daily distance before publishing."""
    for label, frame, id_column in (("vehicle", vehicles, "vehicle_id"), ("link", links, "link_id")):
        if frame[id_column].duplicated().any():
            raise ValueError(f"Duplicate {label} rows")
        values = frame[list(CO2_COLUMNS)].to_numpy(dtype=float)
        if not np.isfinite(values).all() or (values < 0).any():
            raise ValueError(f"Invalid {label} CO2 totals")
        if not np.allclose(values[:, 0] + values[:, 1], values[:, 2], rtol=1e-10, atol=1e-6):
            raise ValueError(f"{label} warm/cold CO2 conservation failed")
    for column in CO2_COLUMNS:
        if not math.isclose(math.fsum(vehicles[column]), math.fsum(links[column]), rel_tol=1e-10, abs_tol=1e-6):
            raise ValueError(f"Vehicle/link {column} conservation failed")
    totals = {}
    for output, column in (("total_co2_kg_per_day", "co2_kg_per_day"),
                           ("total_distance_km_per_day", "distance_km_per_day"),
                           ("total_electricity_kwh_per_day", "electricity_kwh_per_day")):
        values = vehicles[column].to_numpy(dtype=float)
        fsa_values = fsa[output].to_numpy(dtype=float)
        if not np.isfinite(values).all() or (values < 0).any() or not np.isfinite(fsa_values).all() or (fsa_values < 0).any():
            raise ValueError(f"Invalid daily {column} totals")
        total = math.fsum(values)
        if not math.isclose(total, math.fsum(fsa_values), rel_tol=1e-10, abs_tol=1e-6):
            raise ValueError(f"Vehicle/FSA {column} conservation failed")
        totals[output] = total
    return totals


def saved_table_stats(path: Path, expected_rows: int) -> dict[str, int]:
    if path.suffix == ".parquet":
        import pyarrow.parquet as pq

        rows = pq.read_metadata(path).num_rows
    else:
        rows = len(pd.read_csv(path))
    if rows != expected_rows:
        raise ValueError(f"Written row count mismatch for {path}: {rows} != {expected_rows}")
    return {"row_count": rows, "size_bytes": path.stat().st_size}


def save_run_summary(options: BatchOptions, run_dir: Path, run_key: str, assigned: pd.DataFrame,
                     emissions: EmissionSummary, links: set[str], fsas: list[str], year: int, scenario: str, seed: int,
                     *, link_lookup: pd.DataFrame | None = None):
    result, audit = daily_fsa_results(assigned, emissions, fsas, year, scenario, seed)
    roads = daily_link_results(emissions, links, year, scenario, seed)
    totals = validate_daily_results(result, audit, roads)
    files = {"fsa_results.csv": result, "vehicle_results.parquet": audit, "link_results.parquet": roads}
    if link_lookup is not None:
        location, joint = daily_spatial_results(emissions.joint_grams, audit, roads, link_lookup, fsas, year, scenario, seed)
        files.update({"location_fsa_results.csv": location, "home_location_co2.parquet": joint})
    statistics = {}
    for name, frame in files.items():
        path = run_dir / name
        write_frame(path, frame)
        statistics[name] = saved_table_stats(path, len(frame))
    diagnostics_path = run_dir / "summary_diagnostics.json"
    write_json(diagnostics_path, {"schema_version": SCHEMA_VERSION, "emission_event_counts": emissions.counts,
        "vehicle_count": len(audit), "link_count": len(roads), **totals,
        "warm_co2_kg_per_day": math.fsum(audit.warm_co2_kg_per_day),
        "cold_co2_kg_per_day": math.fsum(audit.cold_co2_kg_per_day), "files": statistics,
        "events_input": str(options.events), "vehicles_input": str(options.vehicles), "network_input": str(options.network),
        "sample_expansion_factor": 1, "annualization": False, "conservation_checks_passed": True,
        "spatial_emissions": link_lookup is not None,
        "spatial_conservation_checks_passed": True if link_lookup is not None else None,
        "emission_units": "kg/day", "home_attribution": "agent_home_fsa", "location_method": "link_midpoint"})
    save_stage(run_dir / "summary.done.json", run_key,
        [*(run_dir / name for name in files), diagnostics_path, run_dir / "assignments.parquet",
         run_dir / "vehicles.xml.gz", run_dir / "assignment_diagnostics.json", run_dir / "emission_config.xml"],
        raw_events_cleaned=not options.keep_emission_events)
    # Neither the marker nor its validity depends on this temporary event dump.
    if not options.keep_emission_events:
        (run_dir / "emission/emission.events.offline.xml.gz").unlink()
    return result


def aggregate_replicates(combined: pd.DataFrame) -> pd.DataFrame:
    if combined.duplicated(["year", "scenario", "seed", "fsa"]).any():
        raise ValueError("Duplicate scenario/seed/FSA rows")
    groups = combined.groupby(["year", "scenario", "fsa"], sort=True)
    result = groups.seed.nunique().to_frame("seed_count")
    for metric in METRICS:
        result[f"{metric}_mean"] = groups[metric].mean()
        result[f"{metric}_std"] = groups[metric].std(ddof=1)
        result[f"{metric}_n_valid"] = groups[metric].count()
    return result.reset_index()


def write_spatial_batch_results(options: BatchOptions, city: pd.DataFrame):
    locations, joints = [], []
    for label in options.scenarios:
        for seed in options.seeds:
            run = options.output_dir / label / f"seed{seed}"
            locations.append(pd.read_csv(run / "location_fsa_results.csv"))
            joints.append(pd.read_parquet(run / "home_location_co2.parquet"))
    location, joint = pd.concat(locations, ignore_index=True), pd.concat(joints, ignore_index=True)
    tables = ((location, ["fsa"], "location_fsa_results_all_seeds.csv", "location_fsa_results_seed_statistics.csv"),
              (joint, ["origin_fsa", "emission_fsa"], "home_location_co2_all_seeds.parquet", "home_location_co2_seed_statistics.parquet"))
    expected = city.set_index(["year", "scenario", "seed"]).total_co2_kg_per_day.sort_index()
    for frame, dimensions, all_name, stats_name in tables:
        stats = aggregate_spatial_replicates(frame, dimensions)
        if not stats.seed_count.eq(len(options.seeds)).all():
            raise ValueError("Spatial tables have incomplete seed coverage")
        grouped = frame.groupby(["year", "scenario", "seed"]).co2_kg_per_day.sum().sort_index()
        if not grouped.index.equals(expected.index):
            raise ValueError("Spatial run coverage differs from home-FSA results")
        np.testing.assert_allclose(grouped, expected, rtol=1e-10, atol=1e-6)
        write_frame(options.output_dir / all_name, frame)
        write_frame(options.output_dir / stats_name, stats)


def write_emission_config(options: BatchOptions, run_dir: Path, assigned_path: Path, seed: int):
    tree = ET.parse(options.template)
    root = tree.getroot()
    params = {
        ("controller", "outputDirectory"): str(run_dir / "emission") + "/",
        ("network", "inputNetworkFile"): str(options.network),
        ("plans", "inputPlansFile"): "null",
        ("vehicles", "vehiclesFile"): str(assigned_path),
        ("global", "randomSeed"): str(seed),
        ("global", "numberOfThreads"): "1",
        ("eventsManager", "numberOfThreads"): "1",
        ("emissions", "averageFleetColdEmissionFactorsFile"): str(options.factor_dir / "hbefa_cold_emission_factor_table.csv"),
        ("emissions", "averageFleetWarmEmissionFactorsFile"): str(options.factor_dir / "warm_emission_factor_table0416.csv"),
    }
    for (module, name), value in params.items():
        core.set_config_param(root, module, name, value)
    path = run_dir / "emission_config.xml"
    core.write_matsim_config(tree, path)
    return path


def maven_command() -> str:
    command = next((shutil.which(p) for p in core.MAVEN_CANDIDATES if shutil.which(p)), None)
    if command is None:
        raise RuntimeError("Maven is required for the emission stage; install mvn or add it to PATH.")
    return command


def maven_environment(options: BatchOptions):
    env = os.environ.copy()
    env["MAVEN_OPTS"] = f"-Xmx{options.java_heap} -Dmatsim.preferLocalDtds=true " + env.get("MAVEN_OPTS", "")
    return env


def run_emission(options: BatchOptions, config: Path, path: Path) -> None:
    # exec.args is parsed as a command line a second time, splitting unquoted
    # paths on spaces. Pass one exec.arguments item as a file URI instead.
    # URI encoding protects commas (Maven array separators) and backslashes;
    # environment interpolation keeps percent escapes out of Windows cmd parsing.
    command = [maven_command(), "-q", "exec:java", f"-Dexec.mainClass={core.AVERAGE_EMISSION_MAIN_CLASS}",
               f"-Demission.events.input={options.events}", "-Dexec.arguments=${env.MATSIM_BATCH_CONFIG_URI}"]
    run_logged(command, options, path, extra_env={"MATSIM_BATCH_CONFIG_URI": config.resolve().as_uri()})


def run_logged(command: list[str], options: BatchOptions, path: Path, *, extra_env: dict[str, str] | None = None):
    log(f"Starting Maven; log: {path}")
    env = maven_environment(options)
    if extra_env:
        env.update(extra_env)
    with path.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(command) + "\n")
        if extra_env:
            stream.write(json.dumps(extra_env) + "\n")
        stream.flush()
        process = subprocess.Popen(command, cwd=options.emission_module, env=env,
                                   stdout=stream, stderr=subprocess.STDOUT)
        try:
            while True:
                try:
                    code = process.wait(timeout=30)
                    break
                except subprocess.TimeoutExpired:
                    log(f"Maven running; log size {path.stat().st_size / 1024 / 1024:.1f} MiB")
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
    if code:
        raise RuntimeError(f"Maven failed with exit code {code}; inspect {path}")


def input_manifest(options: BatchOptions):
    files = [options.events, options.vehicles, options.network, options.fsa_lookup,
             options.bev_shares, options.template, options.emission_module / "pom.xml",
             options.factor_dir / "warm_emission_factor_table0416.csv",
             options.factor_dir / "hbefa_cold_emission_factor_table.csv"]
    if "2020_REF" in options.scenarios:
        files.append(options.reference_shares)
    files.extend(options.fsa_shapes.with_suffix(suffix) for suffix in (".shp", ".shx", ".dbf", ".prj"))
    files.extend(options.ownership_dir / f"Personal_McGill_SAAQ_{year}_2024-01-10.csv" for year in range(2013, 2021))
    population_files = sorted(options.population_dir.glob("*_projected_pop.csv"))
    if not population_files:
        raise FileNotFoundError(f"No FSA population projections in {options.population_dir}")
    files.extend(population_files)
    files.extend(sorted((options.emission_module / "src/main/java").rglob("*.java")))
    files.extend([Path(__file__), ROOT / "scripts/run_scenario_batch.py", ROOT / "matsim_vehicle_type/config.py",
                  ROOT / "matsim_vehicle_type/batch_defaults.py", ROOT / "matsim_vehicle_type/spatial_emissions.py",
                  ROOT / "matsim_vehicle_type/fleet/composition.py", ROOT / "matsim_vehicle_type/fleet/growth.py",
                  ROOT / "matsim_vehicle_type/fleet/gompertz_projection.py",
                  ROOT / "matsim_vehicle_type/fleet/main.py", ROOT / "platform_gui/core.py",
                  ROOT / "data_post-processing/summarize_ev_electricity_by_scenario.py",
                  ROOT / "requirements-batch.txt"])
    missing = [str(p) for p in files if not p.is_file()]
    if missing:
        raise FileNotFoundError("Missing batch inputs:\n" + "\n".join(missing))
    return {"schema_version": SCHEMA_VERSION, "inputs": [identity(p) for p in files],
            "coordinate_crs": options.coordinates_crs, "sample_expansion_factor": 1,
            "time_basis": "simulated_day", "scenario_settings": SCN_CONFIGS,
            "forecast_start": 2021, "forecast_end_inclusive": 2040, "city_fsas": sorted(PC_QC),
            "prediction_model": PREDICTION_MODEL, "gompertz_fit_end_year": GOMPERTZ_FIT_END_YEAR,
            "fleet_control_basis": FLEET_CONTROL_BASIS,
            "spatial_aggregation": {"location": "link_midpoint", "network_crs": options.coordinates_crs,
                "shared_boundary_rule": "alphabetically_first_fsa", "unknown_fsa": "UNKNOWN",
                "joint_units": "kg/day", "joint_zero_combinations": True},
            "emission_aggregation": {"pollutants": ["CO2"], "components": ["warm", "cold"],
                                     "scope": "non_bus", "units": "kg/day", "link_rows": "full_network",
                                     "distance_units": "km/day", "parquet_compression": "snappy"},
            "python_version": sys.version,
            "libraries": {name: importlib.metadata.version(name) for name in
                          ("numpy", "pandas", "scipy", "geopandas", "shapely", "pyarrow", "pyproj", "pyogrio")}}


def _file_lock(stream, *, unlock: bool = False) -> None:
    """Select a native, nonblocking lock without importing foreign OS modules."""
    if os.name == "nt":
        import msvcrt

        # Windows locks a byte range at the current position. Both operations
        # must use the same byte; locking beyond EOF also works for an empty file.
        stream.seek(0)
        mode = msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK
        msvcrt.locking(stream.fileno(), mode, 1)
    else:
        import fcntl

        mode = fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(stream.fileno(), mode)


@contextmanager
def batch_lock(directory: Path):
    """Prevent concurrent batches on Windows, macOS and Linux."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".batch.lock").open("a+b") as stream:
        try:
            _file_lock(stream)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(error, "winerror", None) != 33:
                raise
            raise RuntimeError(f"Another process is using batch directory {directory}") from error
        try:
            yield
        finally:
            _file_lock(stream, unlock=True)


def run_batch(options: BatchOptions) -> None:
    if not options.scenarios or len(set(options.scenarios)) != len(options.scenarios) or not set(options.scenarios) <= set(SCENARIOS):
        raise ValueError("Select distinct supported batch scenarios")
    if not options.seeds or len(set(options.seeds)) != len(options.seeds) or any(not isinstance(s, int) or s < 0 for s in options.seeds):
        raise ValueError("Select distinct nonnegative integer seeds")
    with batch_lock(options.output_dir):
        _run_batch(options)


def _run_batch(options: BatchOptions) -> None:
    options.output_dir.mkdir(parents=True, exist_ok=True)
    cache = options.output_dir / "cache"
    cache.mkdir(exist_ok=True)
    manifest = input_manifest(options)
    key = fingerprint(manifest)
    manifest_path = options.output_dir / "inputs.json"
    if manifest_path.exists() and fingerprint(json.loads(manifest_path.read_text(encoding="utf-8"))) != key:
        raise ValueError("Batch inputs/code changed. Use a fresh --output-dir to keep earlier experiments traceable.")
    write_json(manifest_path, manifest)
    ev_module = core.load_script_module("batch_ev_electricity", ROOT / "data_post-processing/summarize_ev_electricity_by_scenario.py")
    log(f"Traffic events: {options.events}; vehicles: {options.vehicles}; expansion factor: 1")
    lengths = ev_module.read_link_lengths(options.network)
    if not lengths or any(not math.isfinite(v) or v < 0 for v in lengths.values()):
        raise ValueError("Network link lengths must be finite, nonnegative, and nonempty.")
    links = set(lengths)
    base, buses = prepare_mobility(options, cache, key, lengths)
    lookup, _ = prepare_link_lookup(options, cache, key, links)
    link_fsas = dict(zip(lookup.link_id, lookup.emission_fsa))
    distributions = build_distributions(options, base, cache, key)
    fsas = sorted(set(PC_QC) | set(base.fsa) | {"UNKNOWN"})
    if options.stage == "prepare":
        log("Preparation complete; no emission runs requested")
        return
    body_shares = {year: ev_module.read_historical_shares(options.bev_shares, 2020 if year == 2020 else 2024)
                   for year in sorted({int(label.split("_", 1)[0]) for label in options.scenarios})}
    frames = []
    build_ready = False
    batch_status = {"fingerprint": key, "scenarios": list(options.scenarios), "seeds": list(options.seeds), "completed": []}
    status_path = options.output_dir / "batch_status.json"
    write_json(status_path, batch_status)
    try:
        for label in options.scenarios:
            year_text, scenario = label.split("_", 1)
            year = int(year_text)
            for seed in options.seeds:
                run_id = f"{label}/seed{seed}"
                run_dir = options.output_dir / label / f"seed{seed}"
                run_dir.mkdir(parents=True, exist_ok=True)
                run_key = fingerprint({"inputs": key, "scenario": label, "seed": seed})
                summary_marker = run_dir / "summary.done.json"
                table_path = run_dir / "fsa_results.csv"
                raw_events = run_dir / "emission/emission.events.offline.xml.gz"
                summary_state = completed_stage(summary_marker, run_key, options.resume)
                if summary_state and options.stage != "assign":
                    log(f"Reusing completed {run_id}")
                    frames.append(pd.read_csv(table_path, keep_default_na=True))
                    batch_status["completed"].append(run_id)
                    if not options.keep_emission_events and raw_events.exists():
                        raw_events.unlink()
                    continue
                log(f"Processing {run_id}")
                batch_status["current_run"] = run_id
                write_json(status_path, batch_status)
                assignment_path, assigned_path = run_dir / "assignments.parquet", run_dir / "vehicles.xml.gz"
                assignment_marker = run_dir / "assignment.done.json"
                reuse_dependencies = options.resume or options.stage == "summarize"
                if not completed_stage(assignment_marker, run_key, reuse_dependencies):
                    if options.stage == "summarize":
                        raise RuntimeError(f"{run_id}: assignment missing; run --stage all first")
                    assigned = assign_frame(base, distributions[label], year, scenario, seed, body_shares[year], ev_module)
                    write_assigned_vehicles(options.vehicles, assigned_path, assigned)
                    write_frame(assignment_path, assigned)
                    fallback_rows = assigned.loc[assigned.distribution_source.ne("local")]
                    fallback_counts = fallback_rows.groupby(["fsa", "distribution_source"]).size().reset_index(name="vehicle_count")
                    diagnostic_path = run_dir / "assignment_diagnostics.json"
                    write_json(diagnostic_path, {"seed": seed, "scenario": label, "assigned_count": len(assigned),
                        "bus_count": len(buses), "type_counts": {str(k): int(v) for k, v in assigned.vehicle_type.value_counts().items()},
                        "fallback_counts": fallback_counts.to_dict("records"),
                        "fallback_reasons": distributions[label]["fallback_reasons"]})
                    save_stage(assignment_marker, run_key, [assignment_path, assigned_path, diagnostic_path])
                if options.stage == "assign":
                    continue
                assigned = pd.read_parquet(assignment_path)
                emission_marker = run_dir / "emission.done.json"
                if not completed_stage(emission_marker, run_key, reuse_dependencies):
                    if options.stage == "summarize":
                        raise RuntimeError(f"{run_id}: emission events missing; run --stage all first")
                    build_marker = cache / "build.done.json"
                    if not build_ready:
                        if not completed_stage(build_marker, key, options.resume):
                            run_logged([maven_command(), "-q", "-DskipTests", "compile"], options, options.output_dir / "maven_build.log")
                            main_class = options.emission_module / "target/classes/org/matsim/contrib/emissions/example/RunAverageEmissionToolOfflineExample.class"
                            save_stage(build_marker, key, [main_class])
                        build_ready = True
                    config = write_emission_config(options, run_dir, assigned_path, seed)
                    raw_events.parent.mkdir(exist_ok=True)
                    if raw_events.exists():
                        # Only a failed/incomplete artifact inside this run directory.
                        raw_events.unlink()
                    run_emission(options, config, run_dir / "emission.log")
                    if not raw_events.is_file() or raw_events.stat().st_size == 0:
                        raise RuntimeError(f"{run_id}: emission module did not write {raw_events}")
                    save_stage(emission_marker, run_key, [raw_events, config])
                emissions = summarize_emissions(raw_events, set(assigned.vehicle_id), buses, links,
                    vehicle_home_fsa=dict(zip(assigned.vehicle_id, assigned.fsa)), link_location_fsa=link_fsas)
                result = save_run_summary(options, run_dir, run_key, assigned, emissions, links, fsas, year, scenario, seed,
                                          link_lookup=lookup)
                frames.append(result)
                batch_status["completed"].append(run_id)
                write_json(status_path, batch_status)
        if options.stage == "assign":
            batch_status["state"] = "assignments_complete"
        else:
            combined = pd.concat(frames, ignore_index=True)
            expected_runs = len(options.scenarios) * len(options.seeds)
            if len(batch_status["completed"]) != expected_runs:
                raise RuntimeError("Incomplete experiment matrix; refusing to publish a complete summary")
            stats = aggregate_replicates(combined)
            if not stats.seed_count.eq(len(options.seeds)).all():
                raise RuntimeError("FSA seed coverage is inconsistent")
            write_frame(options.output_dir / "fsa_results_all_seeds.csv", combined)
            write_frame(options.output_dir / "fsa_results_seed_statistics.csv", stats)
            city = combined.groupby(["year", "scenario", "seed"], as_index=False)[
                ["vehicle_count", "ev_count", "active_ev_count", "total_co2_kg_per_day", "total_electricity_kwh_per_day",
                 "total_distance_km_per_day"]].sum()
            denominator = city.ev_count.replace(0, np.nan)
            city["co2_kg_per_ev_per_day"] = city.total_co2_kg_per_day / denominator
            city["electricity_kwh_per_ev_per_day"] = city.total_electricity_kwh_per_day / denominator
            write_spatial_batch_results(options, city)
            write_frame(options.output_dir / "all_fsa_totals_by_seed.csv", city)
            batch_status["state"] = "complete"
        batch_status.pop("current_run", None)
        write_json(status_path, batch_status)
        log(f"Batch {batch_status['state']}; output: {options.output_dir}")
    except BaseException as error:
        batch_status.update(state="failed", error=f"{type(error).__name__}: {error}")
        write_json(status_path, batch_status)
        raise

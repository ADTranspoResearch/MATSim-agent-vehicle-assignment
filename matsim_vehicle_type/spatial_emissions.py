"""Link-midpoint geography and conserved home/location CO2 tables.

Independent of old experiments and their saved 2020 results. All emissions
are daily non-bus kg CO2; input event accumulations are grams.
"""

from __future__ import annotations

import math
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd

CO2_COLUMNS = ("warm_co2_kg_per_day", "cold_co2_kg_per_day", "co2_kg_per_day")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def locate_link_midpoints(network: Path, shapes: Path, crs: str, study_codes):
    import geopandas as gpd
    from shapely import make_valid

    nodes, links = {}, {}
    for _, element in ET.iterparse(network, events=("end",)):
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "node":
            name = element.get("id")
            require(name and name not in nodes, f"Missing/duplicate network node: {name}")
            nodes[name] = float(element.get("x")), float(element.get("y"))
        elif tag == "link":
            name = element.get("id")
            require(name and name not in links, f"Missing/duplicate network link: {name}")
            links[name] = element.get("from"), element.get("to")
        element.clear()
    records = []
    for link, (start, end) in sorted(links.items()):
        require(start in nodes and end in nodes, f"Missing endpoint coordinates for link {link}")
        a, b = nodes[start], nodes[end]
        x, y = (a[0]+b[0])/2, (a[1]+b[1])/2
        require(math.isfinite(x) and math.isfinite(y), f"Nonfinite midpoint for link {link}")
        records.append((link, x, y))
    require(records, "Network contains no links")
    frame = pd.DataFrame(records, columns=["link_id", "midpoint_x", "midpoint_y"])
    polygons = gpd.read_file(shapes)
    require(polygons.crs is not None and "CFSAUID" in polygons, "FSA boundaries need CRS and CFSAUID")
    polygons["fsa"] = polygons.CFSAUID.astype("string").str.strip().str.upper()
    require(polygons.fsa.notna().all() and polygons.fsa.ne("").all() and polygons.fsa.is_unique,
            "Missing/duplicate FSA polygons")
    polygons.geometry = polygons.geometry.map(lambda g: make_valid(g) if not g.is_valid else g)
    points = gpd.GeoDataFrame(frame, geometry=gpd.points_from_xy(frame.midpoint_x, frame.midpoint_y), crs=crs).to_crs(polygons.crs)
    matches = polygons[["fsa", "geometry"]].sjoin(points, how="inner", predicate="covers")
    ties = matches.groupby("link_id").fsa.nunique()
    ambiguous = sorted(ties.loc[ties.gt(1)].index.tolist())
    matches = matches.sort_values(["link_id", "fsa"]).drop_duplicates("link_id")
    frame["emission_fsa"] = frame.link_id.map(matches.set_index("link_id").fsa).fillna("UNKNOWN")
    codes = set(study_codes)
    return frame, {"network_crs": crs, "polygon_crs": str(polygons.crs), "method": "link_midpoint",
        "network_link_count": len(frame), "study_link_count": int(frame.emission_fsa.isin(codes).sum()),
        "unlocated_link_count": int(frame.emission_fsa.eq("UNKNOWN").sum()),
        "known_outside_study_link_count": int((~frame.emission_fsa.isin(codes | {"UNKNOWN"})).sum()),
        "shared_boundary_link_count": len(ambiguous), "shared_boundary_links": ambiguous,
        "shared_boundary_resolution": "alphabetically_first_fsa"}


def daily_spatial_results(joint_grams, vehicles, roads, lookup, origin_fsas, year, scenario, seed):
    """Produce full zero-filled location rows and origin/destination combinations."""
    require(joint_grams is not None, "Joint event accumulations are required for spatial summaries")
    require(lookup.link_id.is_unique and set(roads.link_id) == set(lookup.link_id), "Link/FSA lookup IDs differ")
    require(lookup.emission_fsa.notna().all() and lookup.emission_fsa.ne("").all(), "Missing link location FSA")
    origins = sorted(set(origin_fsas) | {"UNKNOWN"})
    destinations = sorted(set(origins) | set(lookup.emission_fsa) | {"UNKNOWN"})
    require(set(vehicles.fsa) <= set(origins), "Vehicle home FSA absent from spatial row set")
    joined = roads.merge(lookup[["link_id", "emission_fsa"]], on="link_id", validate="one_to_one")
    location = joined.groupby("emission_fsa")[list(CO2_COLUMNS)].sum().reindex(destinations, fill_value=0)
    location.index.name = "fsa"
    grid = pd.MultiIndex.from_product([origins, destinations], names=["origin_fsa", "emission_fsa"])
    require(set(joint_grams) <= set(grid), "Unknown home/location FSA in joint emissions")
    joint = pd.DataFrame([(*pair, *values) for pair, values in sorted(joint_grams.items())],
        columns=["origin_fsa", "emission_fsa", *CO2_COLUMNS[:2]]).set_index(["origin_fsa", "emission_fsa"])
    joint = joint.reindex(grid, fill_value=0).astype(float) / 1000
    joint[CO2_COLUMNS[2]] = joint[CO2_COLUMNS[0]] + joint[CO2_COLUMNS[1]]
    for label, table in (("location", location), ("joint", joint)):
        require(np.isfinite(table.to_numpy()).all() and table.ge(0).all().all(), f"Invalid {label} CO2")
        np.testing.assert_allclose(table[CO2_COLUMNS[0]]+table[CO2_COLUMNS[1]], table[CO2_COLUMNS[2]], rtol=1e-10, atol=1e-6)
    home_check = vehicles.groupby("fsa")[list(CO2_COLUMNS)].sum().reindex(origins, fill_value=0)
    np.testing.assert_allclose(joint.groupby(level="origin_fsa").sum().loc[origins], home_check, rtol=1e-10, atol=1e-6,
                               err_msg="Joint rows do not match residents' vehicle emissions")
    np.testing.assert_allclose(joint.groupby(level="emission_fsa").sum().loc[destinations], location, rtol=1e-10, atol=1e-6,
                               err_msg="Joint columns do not match link-location emissions")
    for column in CO2_COLUMNS:
        require(math.isclose(math.fsum(joint[column]), math.fsum(roads[column]), rel_tol=1e-10, abs_tol=1e-6),
                f"Joint/link global {column} conservation failed")
    location, joint = location.reset_index(), joint.reset_index()
    for frame in (location, joint):
        frame.insert(0, "seed", seed)
        frame.insert(0, "scenario", scenario)
        frame.insert(0, "year", year)
    return location, joint


def aggregate_spatial_replicates(frame, dimensions):
    keys = ["year", "scenario", *dimensions]
    require(not frame.duplicated([*keys, "seed"]).any(), "Duplicate spatial scenario/seed/FSA rows")
    groups = frame.groupby(keys, sort=True)
    result = groups.seed.nunique().to_frame("seed_count")
    for column in CO2_COLUMNS:
        result[column+"_mean"] = groups[column].mean()
        result[column+"_std"] = groups[column].std(ddof=1)
        result[column+"_n_valid"] = groups[column].count()
    return result.reset_index()

"""Unit tests for corrected ACI factors/normalization and upgraded proximity sensor."""

from __future__ import annotations

import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
ACI_DIR = ROOT_DIR / "ACI"
BACKEND_DIR = ROOT_DIR / "backend"
for p in (str(ACI_DIR), str(BACKEND_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from engine import normalize_data_age, normalize_prediction_error, calculate_aci_with_breakdown
from factors import calculate_trajectory_consistency
from propagate import make_satrec
from screening import screen_object, sense_proximity


def test_circular_leo_orbit_consistency_is_not_penalized_by_curvature():
    # Ideal circular LEO orbit at R=6800 km, period ~93 min, 10-min steps (6 steps)
    r = 6800.0
    omega = 2.0 * math.pi / 93.0
    positions = [
        [r * math.cos(omega * 10 * k), r * math.sin(omega * 10 * k), 0.0]
        for k in range(6)
    ]
    score = calculate_trajectory_consistency(positions)
    assert score > 0.95, f"Smooth circular LEO orbit was unfairly penalized: {score}"


def test_erratic_trajectory_scores_lower_than_smooth_orbit():
    r = 6800.0
    omega = 2.0 * math.pi / 93.0
    smooth = [
        [r * math.cos(omega * 10 * k), r * math.sin(omega * 10 * k), 0.0]
        for k in range(6)
    ]
    erratic = [
        [r * math.cos(omega * 10 * k) + (400.0 if k % 2 else -400.0), r * math.sin(omega * 10 * k), (250.0 if k == 3 else 0.0)]
        for k in range(6)
    ]
    assert calculate_trajectory_consistency(erratic) < calculate_trajectory_consistency(smooth) - 0.15


def test_exponential_data_age_and_drag_scaling():
    fresh = normalize_data_age(0.0)
    mid = normalize_data_age(4.55)
    old = normalize_data_age(10.0)
    high_drag = normalize_data_age(4.55, bstar=0.01)

    assert abs(fresh - 1.0) < 1e-6
    assert 0.45 < mid < 0.55
    assert 0.05 < old < mid  # Smooth decay instead of hard 0 cutoff at 7d
    assert high_drag < mid


def test_prediction_error_normalization_smooth():
    assert abs(normalize_prediction_error(0.0) - 1.0) < 1e-6
    assert normalize_prediction_error(10.0) > normalize_prediction_error(25.0) > 0.0


def test_aci_breakdown_renormalizes_when_sp3_missing():
    aci, weights = calculate_aci_with_breakdown(0.8, np.nan, 0.9, 0.7)
    assert abs(aci - 0.8) < 1e-6
    assert "prediction" not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-6
    assert abs(weights["data_age"] - 1.0 / 3.0) < 1e-6


def test_proximity_sensor_and_kinematics_on_crossing_pair():
    # Two real-format crossing LEO TLEs at the same epoch
    tle1_a = "1 25544U 98067A   26249.14365580  .00003658  00000+0  74533-4 0  9992"
    tle2_a = "2 25544  51.6309 259.4125 0005023 112.3189 247.8332 15.49001728584305"
    tle1_b = "1 53473U 22099J   26248.33597557  .00000375  00000+0  12688-4 0  9993"
    tle2_b = "2 53473  97.5228  14.0086 0001491  91.6196 268.5219 15.36965412223465"

    dt = datetime(2026, 9, 6, 3, 30, 0, tzinfo=timezone.utc)
    satrecs = [make_satrec(tle1_a, tle2_a), make_satrec(tle1_b, tle2_b)]
    res = sense_proximity(
        target_id="25544",
        target_name="ISS (ZARYA)",
        target_tle1=tle1_a,
        target_tle2=tle2_a,
        satrecs=satrecs,
        ids=["25544", "53473"],
        types=["Satellite", "Satellite"],
        names_by_id={"25544": "ISS (ZARYA)", "53473": "STARLINK-4383"},
        aci_by_id={"25544": 0.747, "53473": 0.758},
        decision_by_id={"25544": "FAST", "53473": "FAST"},
        dt=dt,
        radius_km=20000.0,
        limit=5,
    )
    assert res["status"] == "OK"
    assert res["objects_scanned"] == 1
    assert len(res["nearest_objects"]) == 1
    neighbor = res["nearest_objects"][0]
    assert neighbor["object_id"] == "53473"
    assert neighbor["relative_velocity_km_s"] > 0
    assert neighbor["approach_state"] in ("APPROACHING", "RECEDING", "PARALLEL")
    assert "probability" not in str(res).lower()

    scr = screen_object(
        target_id="25544",
        target_tle1=tle1_a,
        target_tle2=tle2_a,
        catalog_rows=[{"id": "53473", "name": "STARLINK-4383", "type": "Satellite", "tle_line1": tle1_b, "tle_line2": tle2_b}],
        time_step_min=10,
        window_min=60,
        threshold_km=20000.0,
        top_n=5,
        start_utc=dt,
    )
    assert scr["method"] == "geometric_prototype"
    assert scr["results"][0]["relative_velocity_km_s"] > 0
    assert "radial_miss_km" in scr["results"][0]
    assert "probability" not in str(scr).lower()

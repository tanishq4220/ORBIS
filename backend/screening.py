"""Conjunction screening using SGP4 geometric separations with TCA refinement."""

from __future__ import annotations

import heapq
import math
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import numpy as np
from sgp4.api import Satrec, jday

from propagate import ecef_to_globe_xyz, make_satrec, _jd_fr, teme_to_ecef

DEFAULT_STEP_MIN = 10
DEFAULT_WINDOW_MIN = 60
DEFAULT_THRESHOLD_KM = 50.0
DEFAULT_TOP_N = 10

# Golden ratio constant for 1D TCA interval search
_INV_PHI = (math.sqrt(5.0) - 1.0) / 2.0  # ~0.6180339887


def _separation_at_dt(sat1: Satrec, sat2: Satrec, dt: datetime) -> Optional[float]:
    """Calculate Euclidean distance in km between two satellites at a specific datetime."""
    jd, fr = _jd_fr(dt)
    err1, pos1, _ = sat1.sgp4(jd, fr)
    if err1 != 0 or pos1 is None:
        return None
    err2, pos2, _ = sat2.sgp4(jd, fr)
    if err2 != 0 or pos2 is None:
        return None
    dx = pos1[0] - pos2[0]
    dy = pos1[1] - pos2[1]
    dz = pos1[2] - pos2[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _proximity_alert_tier(distance_km: Optional[float], threshold_km: float) -> str:
    if distance_km is None or not math.isfinite(distance_km):
        return "UNKNOWN"
    if distance_km <= 5.0:
        return "CRITICAL"
    if distance_km <= 25.0:
        return "WARNING"
    if distance_km <= threshold_km:
        return "ADVISORY"
    return "NOMINAL"


def _ric_and_kinematics(
    sat1: Satrec, sat2: Satrec, dt: datetime
) -> Optional[dict[str, float]]:
    """Compute separation, relative velocity, closing rate, and Target RIC components at dt."""
    jd, fr = _jd_fr(dt)
    err1, pos1, vel1 = sat1.sgp4(jd, fr)
    if err1 != 0 or pos1 is None or vel1 is None:
        return None
    err2, pos2, vel2 = sat2.sgp4(jd, fr)
    if err2 != 0 or pos2 is None or vel2 is None:
        return None

    dx = pos2[0] - pos1[0]
    dy = pos2[1] - pos1[1]
    dz = pos2[2] - pos1[2]
    dist = math.sqrt(dx * dx + dy * dy + dz * dz)

    dvx = vel2[0] - vel1[0]
    dvy = vel2[1] - vel1[1]
    dvz = vel2[2] - vel1[2]
    rel_speed = math.sqrt(dvx * dvx + dvy * dvy + dvz * dvz)

    closing_rate = (dx * dvx + dy * dvy + dz * dvz) / dist if dist > 1e-9 else 0.0

    # Target orbital RIC frame: R = radial, C = cross-track (r x v), I = in-track (C x R)
    r1_norm = math.sqrt(pos1[0] ** 2 + pos1[1] ** 2 + pos1[2] ** 2)
    if r1_norm > 1e-9:
        rx, ry, rz = pos1[0] / r1_norm, pos1[1] / r1_norm, pos1[2] / r1_norm
    else:
        rx, ry, rz = 1.0, 0.0, 0.0

    cx = pos1[1] * vel1[2] - pos1[2] * vel1[1]
    cy = pos1[2] * vel1[0] - pos1[0] * vel1[2]
    cz = pos1[0] * vel1[1] - pos1[1] * vel1[0]
    c_norm = math.sqrt(cx * cx + cy * cy + cz * cz)
    if c_norm > 1e-9:
        cx, cy, cz = cx / c_norm, cy / c_norm, cz / c_norm
    else:
        cx, cy, cz = 0.0, 0.0, 1.0

    ix = cy * rz - cz * ry
    iy = cz * rx - cx * rz
    iz = cx * ry - cy * rx

    return {
        "distance_km": dist,
        "relative_velocity_km_s": rel_speed,
        "closing_rate_km_s": closing_rate,
        "radial_miss_km": dx * rx + dy * ry + dz * rz,
        "in_track_miss_km": dx * ix + dy * iy + dz * iz,
        "cross_track_miss_km": dx * cx + dy * cy + dz * cz,
    }


def _segment_closest_u_and_dist(
    r0x: float, r0y: float, r0z: float,
    r1x: float, r1y: float, r1z: float,
) -> tuple[float, float]:
    """Closest linear chord approach fraction u in [0, 1] and distance in km."""
    ddx = r1x - r0x
    ddy = r1y - r0y
    ddz = r1z - r0z
    denom = ddx * ddx + ddy * ddy + ddz * ddz
    if denom <= 1e-12:
        return 0.0, math.sqrt(r0x * r0x + r0y * r0y + r0z * r0z)
    u = -(r0x * ddx + r0y * ddy + r0z * ddz) / denom
    if u < 0.0:
        u = 0.0
    elif u > 1.0:
        u = 1.0
    mx = r0x + u * ddx
    my = r0y + u * ddy
    mz = r0z + u * ddz
    return u, math.sqrt(mx * mx + my * my + mz * mz)


def _refine_tca_golden_section(
    sat1: Satrec,
    sat2: Satrec,
    coarse_tca: datetime,
    half_interval_min: float,
    tolerance_sec: float = 1.0,
    max_iter: int = 15,
) -> tuple[datetime, float]:
    """
    Refine Time of Closest Approach (TCA) and minimum separation distance.

    Uses golden-section search on the time interval [coarse_tca - delta, coarse_tca + delta].
    This provides sub-second TCA precision and exact local minimum separation
    without making assumptions about orbital derivatives.
    """
    a_sec = -half_interval_min * 60.0
    b_sec = half_interval_min * 60.0

    c_sec = b_sec - _INV_PHI * (b_sec - a_sec)
    d_sec = a_sec + _INV_PHI * (b_sec - a_sec)

    fc = _separation_at_dt(sat1, sat2, coarse_tca + timedelta(seconds=c_sec))
    fd = _separation_at_dt(sat1, sat2, coarse_tca + timedelta(seconds=d_sec))

    if fc is None or fd is None:
        coarse_sep = _separation_at_dt(sat1, sat2, coarse_tca)
        return coarse_tca, coarse_sep or float("inf")

    for _ in range(max_iter):
        if (b_sec - a_sec) < tolerance_sec:
            break
        if fc < fd:
            b_sec = d_sec
            d_sec = c_sec
            fd = fc
            c_sec = b_sec - _INV_PHI * (b_sec - a_sec)
            fc = _separation_at_dt(sat1, sat2, coarse_tca + timedelta(seconds=c_sec))
            if fc is None:
                break
        else:
            a_sec = c_sec
            c_sec = d_sec
            fc = fd
            d_sec = a_sec + _INV_PHI * (b_sec - a_sec)
            fd = _separation_at_dt(sat1, sat2, coarse_tca + timedelta(seconds=d_sec))
            if fd is None:
                break

    best_offset_sec = (a_sec + b_sec) / 2.0
    best_tca = coarse_tca + timedelta(seconds=best_offset_sec)
    best_dist = _separation_at_dt(sat1, sat2, best_tca)
    if best_dist is None:
        coarse_sep = _separation_at_dt(sat1, sat2, coarse_tca)
        return coarse_tca, coarse_sep or float("inf")
    return best_tca, best_dist


def screen_object(
    target_id: str,
    target_tle1: str,
    target_tle2: str,
    catalog_rows: list[dict[str, Any]],
    time_step_min: int = DEFAULT_STEP_MIN,
    window_min: int = DEFAULT_WINDOW_MIN,
    threshold_km: float = DEFAULT_THRESHOLD_KM,
    top_n: int = DEFAULT_TOP_N,
    start_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Screen target against catalog using geometric separation with local TCA refinement.

    Scientific disclosure:
    - Method: geometric_prototype
    - Computes 3D Euclidean distance between SGP4 positions
    - Refines TCA using 1D golden-section search around the coarse minimum
    - This is NOT a validated Pc (collision likelihood) calculation
    - No covariance data is used
    """
    started = datetime.now(timezone.utc)
    if start_utc is None:
        start_utc = started

    try:
        target_sat = make_satrec(target_tle1, target_tle2)
    except Exception as exc:  # noqa: BLE001
        return {
            "screening_id": str(uuid.uuid4()),
            "status": "ERROR",
            "error": f"Target TLE invalid: {exc}",
            "target_id": target_id,
            "timestamp_utc": started.isoformat().replace("+00:00", "Z"),
            "time_step_min": time_step_min,
            "window_min": window_min,
            "threshold_km": threshold_km,
            "results": [],
            "method": "geometric_prototype",
            "method_description": (
                "Geometric SGP4 separation screening. "
                "Computes minimum 3D Euclidean distance between propagated object positions. "
                "This is NOT a validated Pc calculation. "
                "No covariance data is used. Results indicate geometric proximity only."
            ),
            "disclaimer": (
                "PROTOTYPE GEOMETRIC CONJUNCTION SCREENING. "
                "Computes minimum 3D Euclidean separation between SGP4-propagated positions. "
                "This is NOT a validated Pc calculation. "
                "Minimum separation in km IS NOT Pc. "
                "No covariance data is used. Results indicate geometric proximity only."
            ),
        }

    n_steps = (window_min // time_step_min) + 1
    times = [
        start_utc + timedelta(minutes=time_step_min * i) for i in range(n_steps)
    ]

    # Precompute (jd, fr) tuples for all coarse time steps
    times_jd_fr = [_jd_fr(dt) for dt in times]

    # Pre-propagate target positions (as raw float tuples) for all time steps
    target_pos_tuples: list[Optional[tuple[float, float, float]]] = []
    for jd, fr in times_jd_fr:
        err, pos, _ = target_sat.sgp4(jd, fr)
        if err != 0 or pos is None:
            return {
                "screening_id": str(uuid.uuid4()),
                "status": "ERROR",
                "error": "Target SGP4 propagation failed.",
                "target_id": target_id,
                "timestamp_utc": started.isoformat().replace("+00:00", "Z"),
                "time_step_min": time_step_min,
                "window_min": window_min,
                "threshold_km": threshold_km,
                "results": [],
                "method": "geometric_prototype",
                "method_description": (
                    "Geometric SGP4 separation screening. "
                    "Computes minimum 3D Euclidean distance between propagated object positions. "
                    "This is NOT a validated Pc calculation. "
                    "No covariance data is used. Results indicate geometric proximity only."
                ),
                "disclaimer": (
                    "PROTOTYPE GEOMETRIC CONJUNCTION SCREENING. "
                    "Computes minimum 3D Euclidean separation between SGP4-propagated positions. "
                    "This is NOT a validated Pc calculation. "
                    "Minimum separation in km IS NOT Pc. "
                    "No covariance data is used. Results indicate geometric proximity only."
                ),
            }
        target_pos_tuples.append((pos[0], pos[1], pos[2]))

    results: list[dict[str, Any]] = []
    target_id_str = str(target_id)
    half_step_min = time_step_min / 2.0

    for row in catalog_rows:
        oid = str(row.get("id", ""))
        if oid == target_id_str:
            continue
        tle1 = row.get("tle_line1")
        tle2 = row.get("tle_line2")
        if not tle1 or not tle2:
            continue
        try:
            sat = make_satrec(str(tle1), str(tle2))
        except Exception:  # noqa: BLE001
            continue

        # Fast coarse evaluation + linear segment closest-approach pre-filter
        # (catches high-speed crossings that pass between coarse sample points)
        min_dist = float("inf")
        min_idx = -1
        min_seg_dist = float("inf")
        min_seg_idx = -1
        min_seg_u = 0.5
        prev_rx = prev_ry = prev_rz = 0.0
        ok = True

        for i, (jd, fr) in enumerate(times_jd_fr):
            err, pos, _ = sat.sgp4(jd, fr)
            if err != 0 or pos is None:
                ok = False
                break
            tx, ty, tz = target_pos_tuples[i]
            rx = tx - pos[0]
            ry = ty - pos[1]
            rz = tz - pos[2]
            dist = math.sqrt(rx * rx + ry * ry + rz * rz)
            if dist < min_dist:
                min_dist = dist
                min_idx = i
            if i > 0:
                u, seg_d = _segment_closest_u_and_dist(prev_rx, prev_ry, prev_rz, rx, ry, rz)
                if seg_d < min_seg_dist:
                    min_seg_dist = seg_d
                    min_seg_idx = i - 1
                    min_seg_u = u
            prev_rx, prev_ry, prev_rz = rx, ry, rz

        if not ok or min_idx < 0:
            continue

        coarse_tca = times[min_idx]
        tca = coarse_tca
        refine_gate_km = max(threshold_km * 8.0, 1500.0)

        # Refine around coarse sample minimum AND/OR interpolated segment minimum
        if min_dist <= max(threshold_km * 5.0, 500.0) or min_seg_dist <= refine_gate_km:
            candidates: list[tuple[datetime, float]] = []
            if min_dist <= max(threshold_km * 5.0, 500.0):
                candidates.append(_refine_tca_golden_section(target_sat, sat, coarse_tca, half_step_min))
            if min_seg_idx >= 0 and min_seg_dist <= refine_gate_km:
                seg_center = times[min_seg_idx] + timedelta(minutes=time_step_min * min_seg_u)
                candidates.append(_refine_tca_golden_section(target_sat, sat, seg_center, half_step_min))
            for cand_tca, cand_dist in candidates:
                if cand_dist < min_dist:
                    min_dist = cand_dist
                    tca = cand_tca

        status = (
            "POTENTIAL_CONJUNCTION"
            if min_dist <= threshold_km
            else "CLEAR"
        )
        results.append(
            {
                "object_id": oid,
                "object_name": row.get("name"),
                "object_type": row.get("type"),
                "minimum_separation_km": min_dist,
                "tca_utc": tca.isoformat().replace("+00:00", "Z"),
                "time_to_tca_min": round((tca - start_utc).total_seconds() / 60.0, 2),
                "proximity_alert": _proximity_alert_tier(min_dist, threshold_km),
                "status": status,
                "_tle1": str(tle1),
                "_tle2": str(tle2),
                "_tca_dt": tca,
            }
        )

    results.sort(key=lambda r: r["minimum_separation_km"])

    # Enrich top candidates and all potential conjunctions with 3D RIC & relative velocity kinematics
    enrich_limit = max(top_n, 25)
    for idx, item in enumerate(results):
        if idx < enrich_limit or item["status"] == "POTENTIAL_CONJUNCTION":
            try:
                sec_sat = make_satrec(item["_tle1"], item["_tle2"])
                kin = _ric_and_kinematics(target_sat, sec_sat, item["_tca_dt"])
                if kin is not None:
                    item["relative_velocity_km_s"] = round(kin["relative_velocity_km_s"], 3)
                    item["closing_rate_km_s"] = round(kin["closing_rate_km_s"], 4)
                    item["radial_miss_km"] = round(kin["radial_miss_km"], 3)
                    item["in_track_miss_km"] = round(kin["in_track_miss_km"], 3)
                    item["cross_track_miss_km"] = round(kin["cross_track_miss_km"], 3)
            except Exception:  # noqa: BLE001
                pass
        item.pop("_tle1", None)
        item.pop("_tle2", None)
        item.pop("_tca_dt", None)

    top = results[:top_n]
    potentials = [r for r in results if r["status"] == "POTENTIAL_CONJUNCTION"]

    overall = "ERROR" if not results else "POTENTIAL_CONJUNCTION" if potentials else "CLEAR"
    min_sep = top[0]["minimum_separation_km"] if top else None
    tca_overall = top[0]["tca_utc"] if top else None

    finished = datetime.now(timezone.utc)
    return {
        "screening_id": str(uuid.uuid4()),
        "status": overall,
        **({"error": "No secondary objects could be propagated; screening is inconclusive."} if not results else {}),
        "prototype": True,
        "method": "geometric_prototype",
        "method_description": (
            "Geometric SGP4 separation screening with golden-section TCA refinement. "
            "Computes minimum 3D Euclidean distance between propagated object positions. "
            "This is NOT a validated Pc calculation. "
            "No covariance data is used. Results indicate geometric proximity only."
        ),
        "tca_refinement": "golden_section_search",
        "disclaimer": (
            "PROTOTYPE GEOMETRIC CONJUNCTION SCREENING. "
            "Computes minimum 3D Euclidean separation between SGP4-propagated positions. "
            "This is NOT a validated Pc calculation. "
            "Minimum separation in km IS NOT Pc. "
            "No covariance data is used. Results indicate geometric proximity only."
        ),
        "target_id": target_id,
        "target_name": next(
            (r.get("name") for r in catalog_rows if str(r["id"]) == str(target_id)),
            None,
        ),
        "timestamp_utc": started.isoformat().replace("+00:00", "Z"),
        "completed_utc": finished.isoformat().replace("+00:00", "Z"),
        "start_utc": start_utc.isoformat().replace("+00:00", "Z"),
        "time_step_min": time_step_min,
        "window_min": window_min,
        "threshold_km": threshold_km,
        "top_n": top_n,
        "objects_screened": len(results),
        "potential_count": len(potentials),
        "minimum_separation_km": min_sep,
        "tca_utc": tca_overall,
        "results": top,
        "full_results": results,
    }


def sense_proximity(
    target_id: str,
    target_name: Optional[str],
    target_tle1: str,
    target_tle2: str,
    satrecs: list[Optional[Satrec]],
    ids: list[str],
    types: list[str],
    names_by_id: dict[str, Optional[str]],
    aci_by_id: dict[str, Optional[float]],
    decision_by_id: dict[str, Optional[str]],
    dt: Optional[datetime] = None,
    radius_km: float = 250.0,
    limit: int = 10,
) -> dict[str, Any]:
    """
    Live geometric SGP4 proximity sensor around target_id at epoch dt.

    Evaluates instantaneous 3D separation across the cached SGP4 catalog,
    computes relative velocity, closing rate (approaching vs receding),
    Target RIC offsets, and a 30-minute short-horizon closest-approach forecast
    for the nearest candidates.
    """
    if dt is None:
        dt = datetime.now(timezone.utc)

    try:
        target_sat = make_satrec(target_tle1, target_tle2)
    except Exception as exc:  # noqa: BLE001
        return {
            "object_id": target_id,
            "object_name": target_name,
            "utc": dt.isoformat().replace("+00:00", "Z"),
            "sensor_radius_km": radius_km,
            "status": "ERROR",
            "error": f"Target TLE invalid: {exc}",
            "alert_level": "UNKNOWN",
            "objects_scanned": 0,
            "within_radius_count": 0,
            "nearest_distance_km": None,
            "nearest_objects": [],
            "method": "geometric_proximity_sensor",
            "disclaimer": (
                "Geometric SGP4 proximity sensor only. Measures Euclidean range, "
                "closing rate, and short-horizon separation. Not a validated Pc calculation."
            ),
        }

    jd, fr = _jd_fr(dt)
    err_t, t_pos, t_vel = target_sat.sgp4(jd, fr)
    if err_t != 0 or t_pos is None or t_vel is None:
        return {
            "object_id": target_id,
            "object_name": target_name,
            "utc": dt.isoformat().replace("+00:00", "Z"),
            "sensor_radius_km": radius_km,
            "status": "ERROR",
            "error": "Target SGP4 propagation failed at requested UTC.",
            "alert_level": "UNKNOWN",
            "objects_scanned": 0,
            "within_radius_count": 0,
            "nearest_distance_km": None,
            "nearest_objects": [],
            "method": "geometric_proximity_sensor",
            "disclaimer": (
                "Geometric SGP4 proximity sensor only. Measures Euclidean range, "
                "closing rate, and short-horizon separation. Not a validated Pc calculation."
            ),
        }

    tx, ty, tz = t_pos
    target_id_str = str(target_id)
    scanned = 0
    within_radius: list[tuple[float, int]] = []
    nearest_heap: list[tuple[float, int]] = []

    for i, sat in enumerate(satrecs):
        if sat is None or ids[i] == target_id_str:
            continue
        err, pos, _ = sat.sgp4(jd, fr)
        if err != 0 or pos is None:
            continue
        scanned += 1
        dx = pos[0] - tx
        dy = pos[1] - ty
        dz = pos[2] - tz
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        if dist <= radius_km:
            within_radius.append((dist, i))
        if len(nearest_heap) < limit:
            heapq.heappush(nearest_heap, (-dist, i))
        elif dist < -nearest_heap[0][0]:
            heapq.heapreplace(nearest_heap, (-dist, i))

    within_radius.sort(key=lambda pair: pair[0])
    top_indices: list[tuple[float, int]] = list(within_radius[: max(limit, 20)])
    seen = {idx for _, idx in top_indices}
    for neg_d, idx in sorted(nearest_heap, key=lambda pair: -pair[0]):
        if idx not in seen and len(top_indices) < limit:
            top_indices.append((-neg_d, idx))
            seen.add(idx)

    # 30-minute short-horizon forward forecast grid (step 5 min) for selected neighbors
    horizon_steps = [dt + timedelta(minutes=5 * k) for k in range(7)]
    horizon_jd_fr = [_jd_fr(t) for t in horizon_steps]
    target_horizon: list[Optional[tuple[float, float, float]]] = []
    for h_jd, h_fr in horizon_jd_fr:
        he, hp, _ = target_sat.sgp4(h_jd, h_fr)
        target_horizon.append((hp[0], hp[1], hp[2]) if he == 0 and hp is not None else None)

    neighbors: list[dict[str, Any]] = []
    best_predicted_km: Optional[float] = None

    for inst_dist, idx in top_indices:
        sat = satrecs[idx]
        if sat is None:
            continue
        oid = ids[idx]
        kin = _ric_and_kinematics(target_sat, sat, dt)
        if kin is None:
            continue

        # Short-horizon 30-min refined minimum separation
        min_h_dist = inst_dist
        best_h_dt = dt
        prev_r: Optional[tuple[float, float, float]] = None
        best_seg_u = 0.0
        best_seg_idx = -1
        best_seg_dist = float("inf")

        for k, (h_jd, h_fr) in enumerate(horizon_jd_fr):
            tp = target_horizon[k]
            if tp is None:
                continue
            he, hp, _ = sat.sgp4(h_jd, h_fr)
            if he != 0 or hp is None:
                prev_r = None
                continue
            rx = hp[0] - tp[0]
            ry = hp[1] - tp[1]
            rz = hp[2] - tp[2]
            hd = math.sqrt(rx * rx + ry * ry + rz * rz)
            if hd < min_h_dist:
                min_h_dist = hd
                best_h_dt = horizon_steps[k]
            if prev_r is not None:
                u, seg_d = _segment_closest_u_and_dist(prev_r[0], prev_r[1], prev_r[2], rx, ry, rz)
                if seg_d < best_seg_dist:
                    best_seg_dist = seg_d
                    best_seg_u = u
                    best_seg_idx = k - 1
            prev_r = (rx, ry, rz)

        if best_seg_idx >= 0 and best_seg_dist <= max(radius_km * 3.0, 500.0):
            seg_center = horizon_steps[best_seg_idx] + timedelta(minutes=5.0 * best_seg_u)
            ref_tca, ref_dist = _refine_tca_golden_section(target_sat, sat, seg_center, 2.5)
            horizon_end = horizon_steps[-1]
            if dt <= ref_tca <= horizon_end and ref_dist < min_h_dist:
                min_h_dist = ref_dist
                best_h_dt = ref_tca

        if best_predicted_km is None or min_h_dist < best_predicted_km:
            best_predicted_km = min_h_dist

        # Globe ECEF unit-sphere coordinates for visualization
        err_p, pos_p, _ = sat.sgp4(jd, fr)
        globe_xyz = None
        if err_p == 0 and pos_p is not None:
            ecef = teme_to_ecef(np.array(pos_p, dtype=float), dt)
            gx, gy, gz = ecef_to_globe_xyz(ecef)
            globe_xyz = {"x": gx, "y": gy, "z": gz}

        closing = kin["closing_rate_km_s"]
        approach_state = (
            "APPROACHING"
            if closing < -0.005
            else "RECEDING"
            if closing > 0.005
            else "PARALLEL"
        )
        effective_min = min(inst_dist, min_h_dist)
        neighbors.append(
            {
                "object_id": oid,
                "object_name": names_by_id.get(oid),
                "object_type": types[idx],
                "instant_distance_km": round(inst_dist, 3),
                "predicted_min_km": round(min_h_dist, 3),
                "predicted_tca_utc": best_h_dt.isoformat().replace("+00:00", "Z"),
                "relative_velocity_km_s": round(kin["relative_velocity_km_s"], 3),
                "closing_rate_km_s": round(closing, 4),
                "approach_state": approach_state,
                "radial_km": round(kin["radial_miss_km"], 3),
                "in_track_km": round(kin["in_track_miss_km"], 3),
                "cross_track_km": round(kin["cross_track_miss_km"], 3),
                "within_radius": inst_dist <= radius_km,
                "alert_level": _proximity_alert_tier(effective_min, radius_km),
                "aci": aci_by_id.get(oid),
                "decision": decision_by_id.get(oid),
                "globe_xyz": globe_xyz,
            }
        )

    nearest_km = round(neighbors[0]["instant_distance_km"], 3) if neighbors else None
    effective_overall = min(
        [d for d in (nearest_km, best_predicted_km) if d is not None],
        default=None,
    )
    alert_level = _proximity_alert_tier(effective_overall, radius_km)

    return {
        "object_id": target_id,
        "object_name": target_name,
        "utc": dt.isoformat().replace("+00:00", "Z"),
        "sensor_radius_km": radius_km,
        "status": "OK",
        "alert_level": alert_level,
        "objects_scanned": scanned,
        "within_radius_count": len(within_radius),
        "nearest_distance_km": nearest_km,
        "predicted_min_30m_km": round(best_predicted_km, 3) if best_predicted_km is not None else None,
        "nearest_objects": neighbors,
        "method": "geometric_proximity_sensor",
        "disclaimer": (
            "Geometric SGP4 proximity sensor only. Measures 3D Euclidean range, "
            "closing rate, RIC offsets, and 30-min refined separation. Not a validated Pc calculation."
        ),
    }

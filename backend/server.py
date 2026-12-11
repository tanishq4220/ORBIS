"""ORBIS API bootstrap: scientific modules remain the authoritative source."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

from catalog import row_to_object, store, subsystem_status  # noqa: E402
from history import get_screening, list_history, save_screening  # noqa: E402
from lib.auth import ensure_demo_user  # noqa: E402
from lib.db import ensure_indexes  # noqa: E402
from routers.auth import router as auth_router  # noqa: E402
from routers.connection import router as connection_router  # noqa: E402
from routers.visualization import router as visualization_router  # noqa: E402
from models.orbis import ScreenRequest  # noqa: E402
from propagate import (  # noqa: E402
    build_satrec_cache,
    parse_utc as scientific_parse_utc,
    propagate_all_globe,
    state_payload,
    trajectory_samples,
    propagate_tle,
)
from screening import screen_object, sense_proximity  # noqa: E402


def parse_utc(value: str | None = None):
    try:
        return scientific_parse_utc(value)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "Invalid UTC timestamp") from exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _satrec_cache, _ids, _types, _names_by_id, _aci_by_id, _decision_by_id, _startup_error
    await ensure_indexes()
    await ensure_demo_user()
    try:
        store.load()
        frame = store.require()
        _ids = frame["ID"].astype(str).tolist()
        _types = frame["Type"].astype(str).tolist()
        _names_by_id = {
            str(oid): (None if str(name) == "nan" else str(name))
            for oid, name in zip(frame["ID"], frame["Name"])
        }
        _aci_by_id = {
            str(oid): (None if aci != aci else float(aci))
            for oid, aci in zip(frame["ID"], frame["ACI"])
        }
        _decision_by_id = {
            str(oid): (None if str(dec) == "nan" else str(dec))
            for oid, dec in zip(frame["ID"], frame["Decision"])
        }
        _satrec_cache = build_satrec_cache(frame)
        _startup_error = None
        print(f"ORBIS catalog loaded: {len(frame)} objects, {len(_satrec_cache)} TLE slots")
    except Exception as exc:  # noqa: BLE001
        _startup_error = str(exc)
        print(f"ORBIS startup warning: {_startup_error}")
    yield


def _build_cors_origins() -> list[str]:
    """
    Parse CORS_ORIGINS from the environment.

    Rules:
    - Must be a comma-separated list of explicit origins (e.g. https://orbis.example.com)
    - Wildcard (*) is rejected in production when allow_credentials is True because
      browsers block credentialed requests to wildcard origins (CORS spec, §3.2.2).
    - An empty value is allowed in development (produces an empty list — no cross-origin
      requests succeed); it produces a startup warning in production.
    """
    raw = os.environ.get("CORS_ORIGINS", "").strip()
    origins = [o.strip() for o in raw.split(",") if o.strip()]

    # Reject wildcard — incompatible with allow_credentials=True
    if "*" in origins:
        import warnings
        warnings.warn(
            "ORBIS SECURITY: CORS_ORIGINS contains '*' which is incompatible with "
            "cookie-based authentication (allow_credentials=True). "
            "Set CORS_ORIGINS to the explicit frontend origin, e.g. "
            "https://orbis-tracker.preview.emergentagent.com",
            stacklevel=2,
        )
        # Remove the wildcard so the server stays up but cross-origin cookies still fail safely
        origins = [o for o in origins if o != "*"]

    if not origins:
        import warnings
        warnings.warn(
            "ORBIS: CORS_ORIGINS is empty — cross-origin requests from the frontend "
            "will be blocked. Set CORS_ORIGINS to the production frontend origin.",
            stacklevel=2,
        )

    return origins


_CORS_ORIGINS = _build_cors_origins()

app = FastAPI(title="ORBIS API", version="2.1.0", lifespan=lifespan)
api_router = APIRouter(prefix="/api")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    # Must be True for cookie-based session authentication.
    # NOTE: wildcard origins ("*") must NOT be used with credentials — see _build_cors_origins().
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Accept", "X-Requested-With"],
)

_satrec_cache: list = []
_ids: list[str] = []
_types: list[str] = []
_names_by_id: dict[str, Optional[str]] = {}
_aci_by_id: dict[str, Optional[float]] = {}
_decision_by_id: dict[str, Optional[str]] = {}
_startup_error: Optional[str] = None


@api_router.get("/health")
async def health() -> dict[str, Any]:
    statuses = subsystem_status()
    if _startup_error:
        statuses["backend"] = "DEGRADED"
        statuses["dataset"] = "OFFLINE"
    return {
        "status": "ok" if store.loaded else "degraded",
        "service": "ORBIS API",
        "utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "aci_output_available": store.loaded,
        "object_count": int(len(store.df)) if store.df is not None else 0,
        "sgp4_cache_size": len(_satrec_cache),
        "startup_error": _startup_error,
        "subsystems": statuses,
    }


@api_router.get("/summary")
async def get_summary() -> dict[str, Any]:
    try:
        frame = await store.require_async()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    type_l = frame["Type"].astype(str).str.lower()
    decision_u = frame["Decision"].astype(str).str.upper()
    ml_u = frame["ML_Prediction"].astype(str).str.upper()
    aci, mc, age = frame["ACI"].dropna(), frame["Model_Confidence"].dropna(), frame["Data_Age_days"].dropna()
    return {
        "total_objects": int(len(frame)),
        "satellites": int((type_l == "satellite").sum()),
        "debris": int((type_l == "debris").sum()),
        "fast": int((decision_u == "FAST").sum()),
        "deep": int((decision_u == "DEEP").sum()),
        "insufficient_data": int((decision_u == "INSUFFICIENT_DATA").sum()),
        "reliable": int((ml_u == "RELIABLE").sum()),
        "low_confidence": int((ml_u == "LOW_CONFIDENCE").sum()),
        "aci": {"mean": float(aci.mean()) if len(aci) else None, "minimum": float(aci.min()) if len(aci) else None, "maximum": float(aci.max()) if len(aci) else None},
        "model_confidence": {"mean": float(mc.mean()) if len(mc) else None, "minimum": float(mc.min()) if len(mc) else None, "maximum": float(mc.max()) if len(mc) else None},
        "data_age_days": {"mean": float(age.mean()) if len(age) else None, "minimum": float(age.min()) if len(age) else None, "maximum": float(age.max()) if len(age) else None},
        "subsystems": subsystem_status(),
    }


@api_router.get("/analytics")
async def get_analytics() -> dict[str, Any]:
    import pandas as pd
    try:
        frame = await store.require_async()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    def hist(series: pd.Series, bins: int = 10) -> list[dict[str, Any]]:
        values = pd.to_numeric(series, errors="coerce").dropna()
        if values.empty:
            return []
        counts, edges = pd.cut(values, bins=bins, retbins=True)
        result = []
        for interval, count in counts.value_counts().sort_index().items():
            result.append({"bin_start": float(interval.left), "bin_end": float(interval.right), "count": int(count)})
        return result

    def counts(column: str, upper: bool = False) -> list[dict[str, Any]]:
        values = frame[column].astype(str)
        if upper:
            values = values.str.upper()
        return values.value_counts().rename_axis("label").reset_index(name="count").to_dict(orient="records")

    return {"type_distribution": counts("Type"), "decision_distribution": counts("Decision", True), "ml_distribution": counts("ML_Prediction", True), "aci_histogram": hist(frame["ACI"]), "model_confidence_histogram": hist(frame["Model_Confidence"]), "data_age_histogram": hist(frame["Data_Age_days"]), "trajectory_consistency_histogram": hist(frame["Trajectory_Consistency"]), "summary": await get_summary()}


@api_router.get("/objects")
async def get_objects(page: int = Query(1, ge=1), limit: int = Query(50, ge=1, le=100), page_size: Optional[int] = Query(None, ge=1, le=100), search: Optional[str] = None, object_type: Optional[str] = None, type: Optional[str] = None, decision: Optional[str] = None, ml_prediction: Optional[str] = None, sort: Optional[str] = None, order: str = "desc") -> dict[str, Any]:
    import pandas as pd
    try:
        frame = (await store.require_async()).copy()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if search:
        q = search.strip().lower()
        frame = frame[(frame["ID"].astype(str).str.lower().str.contains(q, na=False, regex=False)) | (frame["Name"].astype(str).str.lower().str.contains(q, na=False, regex=False)) | (frame["Type"].astype(str).str.lower().str.contains(q, na=False, regex=False))]
    effective_type = type if type is not None else object_type
    if effective_type:
        frame = frame[frame["Type"].astype(str).str.lower() == effective_type.strip().lower()]
    if decision:
        frame = frame[frame["Decision"].astype(str).str.upper() == decision.strip().upper()]
    if ml_prediction:
        frame = frame[frame["ML_Prediction"].astype(str).str.upper() == ml_prediction.strip().upper()]

    sort_map = {"name": "Name", "id": "ID", "type": "Type", "aci": "ACI", "decision": "Decision", "data_age": "Data_Age_days", "model_confidence": "Model_Confidence", "ml_prediction": "ML_Prediction"}
    if sort and sort.lower() in sort_map:
        frame = frame.sort_values(by=sort_map[sort.lower()], ascending=order.lower() != "desc", na_position="last")
    effective_limit = page_size if page_size is not None else limit
    total = int(len(frame)); start = (page - 1) * effective_limit
    page_frame = frame.iloc[start:start + effective_limit]
    return {"page": page, "limit": effective_limit, "page_size": effective_limit, "total": total, "total_pages": (total + effective_limit - 1) // effective_limit if total else 0, "objects": [row_to_object(row) for _, row in page_frame.iterrows()]}


@api_router.get("/objects/{object_id}")
async def get_object(object_id: str) -> dict[str, Any]:
    row = await store.get_row_async(object_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Object {object_id} not found.")
    return row_to_object(row)


@api_router.get("/objects/{object_id}/state")
async def get_object_state(object_id: str, utc: Optional[str] = None) -> dict[str, Any]:
    row = await store.get_row_async(object_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Object {object_id} not found.")
    obj = row_to_object(row); dt = parse_utc(utc)
    if not obj.get("tle_line1") or not obj.get("tle_line2"):
        return {**obj, "state": state_payload(None, None, dt, -1)}
    pos, vel, err = propagate_tle(obj["tle_line1"], obj["tle_line2"], dt)
    return {**obj, "state": state_payload(pos, vel, dt, err)}


@api_router.get("/objects/{object_id}/trajectory")
async def get_object_trajectory(object_id: str, hours: float = Query(1.5, gt=0, le=24), step_minutes: float = Query(2.0, ge=0.25, le=60), start_utc: Optional[str] = None) -> dict[str, Any]:
    row = await store.get_row_async(object_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Object {object_id} not found.")
    obj = row_to_object(row)
    if not obj.get("tle_line1") or not obj.get("tle_line2"):
        return {"object_id": object_id, "status": "NOT_CALCULATED", "samples": []}
    return {"object_id": object_id, "name": obj.get("name"), **trajectory_samples(obj["tle_line1"], obj["tle_line2"], parse_utc(start_utc), hours=hours, step_minutes=step_minutes)}


@api_router.get("/objects/{object_id}/telemetry")
async def get_object_telemetry(object_id: str, hours: float = Query(1.0, gt=0, le=24), step_minutes: float = Query(1.0, ge=0.25, le=60), start_utc: Optional[str] = None) -> dict[str, Any]:
    traj = await get_object_trajectory(object_id, hours, step_minutes, start_utc)
    return {"object_id": object_id, "status": traj.get("status", "NOT_CALCULATED"), "points": traj.get("samples", [])}


@api_router.get("/objects/{object_id}/proximity")
async def get_object_proximity(
    object_id: str,
    radius_km: float = Query(250.0, gt=0, le=5000.0),
    limit: int = Query(10, ge=1, le=50),
    utc: Optional[str] = None,
) -> dict[str, Any]:
    row = await store.get_row_async(object_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Object {object_id} not found.")
    obj = row_to_object(row)
    if not obj.get("tle_line1") or not obj.get("tle_line2"):
        raise HTTPException(status_code=400, detail="Target has no TLE.")
    if not _satrec_cache:
        raise HTTPException(status_code=503, detail="DATASET UNAVAILABLE")
    dt = parse_utc(utc)
    return await run_in_threadpool(
        sense_proximity,
        target_id=str(obj["id"]),
        target_name=obj.get("name"),
        target_tle1=str(obj["tle_line1"]),
        target_tle2=str(obj["tle_line2"]),
        satrecs=_satrec_cache,
        ids=_ids,
        types=_types,
        names_by_id=_names_by_id,
        aci_by_id=_aci_by_id,
        decision_by_id=_decision_by_id,
        dt=dt,
        radius_km=radius_km,
        limit=limit,
    )


@api_router.get("/positions")
async def get_positions(utc: Optional[str] = None) -> dict[str, Any]:
    if not store.loaded or not _satrec_cache:
        raise HTTPException(status_code=503, detail="DATASET UNAVAILABLE")
    return await run_in_threadpool(propagate_all_globe, _satrec_cache, _types, _ids, parse_utc(utc))


@api_router.post("/conjunctions/screen")
async def run_screening(body: ScreenRequest) -> dict[str, Any]:
    row = await store.get_row_async(body.object_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Object {body.object_id} not found.")
    target = row_to_object(row)
    if not target.get("tle_line1") or not target.get("tle_line2"):
        raise HTTPException(status_code=400, detail="Target has no TLE.")
    frame = await store.require_async()
    result = await run_in_threadpool(screen_object, target_id=str(target["id"]), target_tle1=str(target["tle_line1"]), target_tle2=str(target["tle_line2"]), catalog_rows=[row_to_object(r) for _, r in frame.iterrows()], time_step_min=body.time_step_min, window_min=body.window_min, threshold_km=body.threshold_km, top_n=body.top_n, start_utc=parse_utc(body.start_utc) if body.start_utc else datetime.now(timezone.utc))
    if result.get("status") != "ERROR":
        await save_screening(result)
    return result


@api_router.get("/conjunctions/history")
async def conjunction_history(limit: int = 50) -> dict[str, Any]:
    items = await list_history(limit=limit)
    return {"total": len(items), "items": items}


@api_router.get("/conjunctions/history/{screening_id}")
async def conjunction_replay(screening_id: str) -> dict[str, Any]:
    data = await get_screening(screening_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Screening not found.")
    return data


@api_router.get("/search")
async def global_search(q: str, limit: int = 20) -> dict[str, Any]:
    import pandas as pd
    try:
        frame = await store.require_async()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    text = q.strip().lower()
    mask = (frame["ID"].astype(str).str.lower().str.contains(text, na=False, regex=False)) | (frame["Name"].astype(str).str.lower().str.contains(text, na=False, regex=False)) | (frame["Type"].astype(str).str.lower().str.contains(text, na=False, regex=False))
    hits = frame[mask].head(limit)
    return {"query": q, "total": int(mask.sum()), "results": [row_to_object(row, include_tle=False) for _, row in hits.iterrows()]}


api_router.include_router(auth_router)
api_router.include_router(connection_router)
api_router.include_router(visualization_router)
app.include_router(api_router)

# Serve the built frontend for public tunnel / single-origin demos.
# Dev still uses Vite on :3000; this path is for production assets under dist/.
_FRONTEND_DIST = ROOT_DIR.parent / "frontend" / "dist"
if _FRONTEND_DIST.is_dir():
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    _assets = _FRONTEND_DIST / "assets"
    if _assets.is_dir():
        app.mount("/assets", StaticFiles(directory=_assets), name="frontend-assets")

    @app.get("/{full_path:path}")
    async def frontend_spa(full_path: str):
        candidate = (_FRONTEND_DIST / full_path).resolve()
        try:
            candidate.relative_to(_FRONTEND_DIST.resolve())
        except ValueError as exc:
            raise HTTPException(404, "Not found") from exc
        if candidate.is_file():
            return FileResponse(candidate)
        index = _FRONTEND_DIST / "index.html"
        if index.is_file():
            return FileResponse(index)
        raise HTTPException(404, "Frontend build missing")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8001))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
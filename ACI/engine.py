import numpy as np


# ============================================================
# DATA AGE NORMALIZATION
# ============================================================

def normalize_data_age(
    age_days,
    max_age_days=7.0,
    bstar=None
):
    """
    Convert Data Age into confidence from 0 to 1 using smooth exponential decay.

    Matches atmospheric drag / solar radiation pressure uncertainty growth:
    half-life defaults to 4.5 days (~0.643 * max_age_days), accelerated modestly
    for high-drag (large |B*|) LEO objects.
    """

    if age_days is None or np.isnan(age_days):
        return np.nan

    age = max(0.0, float(age_days))
    half_life_days = max(0.5, float(max_age_days) * 0.65)

    if bstar is not None and not np.isnan(bstar):
        drag_multiplier = 1.0 + min(0.5, abs(float(bstar)) * 50.0)
        half_life_days = half_life_days / drag_multiplier

    confidence = 0.5 ** (age / half_life_days)

    return float(
        np.clip(confidence, 0.0, 1.0)
    )


# ============================================================
# PREDICTION ERROR NORMALIZATION
# ============================================================

def normalize_prediction_error(
    error_km,
    max_error_km=25.0
):
    """
    Convert 3D prediction error (km) into confidence from 0 to 1.

    Uses smooth exponential decay: exp(-error_km / scale) where
    scale = max_error_km / 2.5 (10 km scale for default 25 km), so 0 km -> 1.0,
    5 km -> 0.61, 10 km -> 0.37, 25 km -> 0.08.
    """

    if error_km is None or np.isnan(error_km):
        return np.nan

    scale_km = max(1.0, float(max_error_km) / 2.5)
    confidence = float(np.exp(-max(0.0, float(error_km)) / scale_km))

    return float(
        np.clip(confidence, 0.0, 1.0)
    )


# ============================================================
# PROPAGATION / TRAJECTORY CONSISTENCY
# ============================================================

def normalize_trajectory_consistency(
    consistency
):
    """
    Trajectory consistency is already a score
    between 0 and 1.

    Higher value = more consistent trajectory.
    """

    if consistency is None or np.isnan(consistency):
        return np.nan

    return float(
        np.clip(consistency, 0.0, 1.0)
    )


# ============================================================
# MODEL CONFIDENCE NORMALIZATION
# ============================================================

def normalize_model_confidence(
    model_confidence
):
    """
    Model confidence is already expected
    to be between 0 and 1.
    """

    if (
        model_confidence is None
        or np.isnan(model_confidence)
    ):
        return np.nan

    return float(
        np.clip(model_confidence, 0.0, 1.0)
    )


# ============================================================
# ACI CALCULATION
# ============================================================

def calculate_aci(
    data_age_confidence,
    prediction_confidence,
    track_confidence,
    model_confidence,
    weights=None
):
    """
    Calculate Adaptive Confidence Index.

    Available factors are automatically used.
    Missing factors are ignored and remaining
    weights are re-normalized.
    """

    if weights is None:
        weights = {
            "data_age": 0.25,
            "prediction": 0.25,
            "track": 0.25,
            "model": 0.25
        }

    factors = {
        "data_age": data_age_confidence,
        "prediction": prediction_confidence,
        "track": track_confidence,
        "model": model_confidence
    }

    available = {
        name: value
        for name, value in factors.items()
        if value is not None
        and not np.isnan(value)
    }

    if not available:
        return np.nan

    total_weight = sum(
        weights[name]
        for name in available
    )

    aci = sum(
        weights[name] * value
        for name, value in available.items()
    ) / total_weight

    return float(
        np.clip(aci, 0.0, 1.0)
    )


# ============================================================
# FAST / DEEP DECISION
# ============================================================

def calculate_aci_with_breakdown(
    data_age_confidence,
    prediction_confidence,
    track_confidence,
    model_confidence,
    weights=None
):
    """
    Calculate Adaptive Confidence Index plus effective re-normalized weights.
    """

    if weights is None:
        weights = {
            "data_age": 0.25,
            "prediction": 0.25,
            "track": 0.25,
            "model": 0.25
        }

    factors = {
        "data_age": data_age_confidence,
        "prediction": prediction_confidence,
        "track": track_confidence,
        "model": model_confidence
    }

    available = {
        name: float(value)
        for name, value in factors.items()
        if value is not None
        and not np.isnan(value)
    }

    if not available:
        return np.nan, {}

    total_weight = sum(weights[name] for name in available)
    if total_weight <= 0:
        return np.nan, {}

    effective_weights = {
        name: weights[name] / total_weight
        for name in available
    }

    aci = sum(
        effective_weights[name] * value
        for name, value in available.items()
    )

    return float(np.clip(aci, 0.0, 1.0)), effective_weights


def make_decision(
    aci,
    threshold=0.70
):
    """
    Select Fast Path or Deep Path.
    """

    if aci is None or np.isnan(aci):
        return "INSUFFICIENT_DATA"

    if aci >= threshold:
        return "FAST"

    return "DEEP"
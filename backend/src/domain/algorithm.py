"""Estimate ceramic-panel flexural strength while retaining uncertain coupons."""

import numpy as np
from sklearn.linear_model import BayesianRidge
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler

from src.domain.numeric import matrix, number


MEASUREMENTS = ("soak_min", "green_density", "moisture_pct")
NORMAL_INTERVAL_90 = 1.6448536269514722


def predict(features, observed, fit, query):
    scaler = StandardScaler().fit(features[fit])
    model = BayesianRidge().fit(scaler.transform(features[fit]), observed[fit])
    expected, stddev = model.predict(scaler.transform(features[query]), return_std=True)
    return model, expected, NORMAL_INTERVAL_90 * stddev


def evaluate(rows, params):
    rows = sorted(rows, key=lambda row: row["id"])
    features = matrix(rows, MEASUREMENTS)
    observed = matrix(rows, ["bending_mpa"]).ravel()
    history = np.array([index for index, row in enumerate(rows) if row["observed"]], dtype=int)
    future = np.array([index for index, row in enumerate(rows) if not row["observed"]], dtype=int)
    if len(history) < 26 or np.ptp(observed[history]) < 1:
        raise ValueError("Include at least 26 measured coupons with varying flexural strength.")

    train, validation = train_test_split(history, test_size=0.25, random_state=41)
    model, holdout_mean, holdout_width = predict(features, observed, train, validation)
    errors = np.abs(holdout_mean - observed[validation])
    output_rows = validation
    mean, width = holdout_mean, holdout_width
    if future.size:
        model, mean, width = predict(features, observed, history, future)
        output_rows = future

    records = []
    for index, estimate, halfwidth in zip(output_rows, mean, width):
        lower = estimate - halfwidth
        upper = estimate + halfwidth
        records.append({
            "id": rows[index]["id"], "predicted_bending_mpa": number(estimate),
            "predictive_lower_mpa": number(lower), "predictive_upper_mpa": number(upper),
            "coupon_disposition": "retain_for_bend_test" if lower < params.minimum_mpa else "release_trial_schedule",
            "review": bool(lower < params.minimum_mpa),
        })

    return {
        "metrics": {"holdout_strength_mae": number(errors.mean()),
                    "holdout_interval_coverage": number(np.mean(errors <= holdout_width))},
        "diagnostics": {"holdout_count": len(validation), "release_source": "pending" if future.size else "holdout",
                        "minimum_mpa": params.minimum_mpa, "nominal_interval": 0.90,
                        "residual_sigma_mpa": number(1 / np.sqrt(model.alpha_)),
                        "standardized_coefficients": dict(zip(MEASUREMENTS, map(number, model.coef_)))},
        "records": records,
    }

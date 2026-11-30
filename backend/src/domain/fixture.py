"""Sample observations for the documented workflow."""
import numpy as np


def observation(i, rng):
    soak = rng.uniform(28, 112)
    density = rng.uniform(1.7, 2.45)
    moisture = rng.uniform(1, 9)
    strength = 39 + (soak - 64) * 0.14 + (density - 2.05) * 24 - (moisture - 5) * 1.02
    strength += rng.normal(0, 1.15)
    observed = int(i % 6 != 0)
    return {"soak_min": soak, "green_density": density, "moisture_pct": moisture,
            "bending_mpa": strength if observed else 0.0, "observed": observed}


def sample_rows():
    rng = np.random.default_rng(761)
    rows = []
    for i in range(180):
        fields = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value for key, value in fields.items()}
        rows.append({"id": f"ceramic-ki-{i + 1:03d}", **values})
    return rows

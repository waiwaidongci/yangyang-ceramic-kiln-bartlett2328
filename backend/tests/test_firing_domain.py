"""Tests for the firing-slot scheduling core (Python stdlib + numpy only)."""
import itertools
import math
import unittest

import numpy as np

from src.domain import firing


def _rows(n=80, seed=3):
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        soak = float(rng.uniform(30, 110))
        density = float(rng.uniform(1.7, 2.45))
        moisture = float(rng.uniform(1, 9))
        strength = 39 + (soak - 64) * 0.14 + (density - 2.05) * 24 - (moisture - 5) * 1.02
        strength += float(rng.normal(0, 1.15))
        rows.append({"id": f"plate-{i:03d}", "soak_min": soak, "green_density": density,
                     "moisture_pct": moisture, "bending_mpa": max(strength, 0.0),
                     "observed": 1})
    return rows


def _refit_widths(history, candidate, targets):
    """Brute-force check: refit with the candidate as an extra observation, freeze
    alpha/lambda, and measure the summed half-width drop of the targets."""
    from sklearn.linear_model import BayesianRidge
    from sklearn.preprocessing import StandardScaler

    features = np.asarray([firing.feature_tuple(r) for r in history], dtype=float)
    values = np.asarray([r["bending_mpa"] for r in history], dtype=float)
    scaler = StandardScaler().fit(features)
    z = scaler.transform(features)
    model = BayesianRidge().fit(z, values)
    alpha, lam = float(model.alpha_), float(model.lambda_)
    base = alpha * z.T @ z + lam * np.eye(features.shape[1])
    sigma = np.linalg.inv(base)
    zc = scaler.transform(np.asarray([firing.feature_tuple(candidate)], dtype=float))[0]
    sigma2 = np.linalg.inv(base + alpha * np.outer(zc, zc))
    qt = scaler.transform(np.asarray([firing.feature_tuple(t) for t in targets], dtype=float))
    old = np.sqrt((qt @ sigma * qt).sum(axis=1) + 1 / alpha)
    new = np.sqrt((qt @ sigma2 * qt).sum(axis=1) + 1 / alpha)
    return float((2 * firing.NORMAL_INTERVAL_90 * (old - new)).sum())


class FeatureTests(unittest.TestCase):
    def test_envelope_and_membership(self):
        rows = _rows()
        fit = firing.Fit.build(rows)
        self.assertTrue(fit.fits_envelope(firing.feature_tuple(rows[0])))
        outside = (rows[0]["soak_min"] - 100, rows[0]["green_density"],
                   rows[0]["moisture_pct"])
        self.assertFalse(fit.fits_envelope(outside))

    def test_width_reduction_matches_refit(self):
        rows = _rows()
        history = rows[:60]
        fit = firing.Fit.build(history)
        targets = rows[60:65]
        candidate = rows[70]
        got = fit.width_reduction(firing.feature_tuple(candidate),
                                  [firing.feature_tuple(t) for t in targets])
        ref = _refit_widths(history, candidate, targets)
        self.assertAlmostEqual(got, ref, places=6)

    def test_more_relevant_candidate_reduces_more(self):
        rows = _rows(seed=11)
        fit = firing.Fit.build(rows)
        target = rows[0]
        # A candidate close to the target in feature space narrows it more than a far one.
        close = dict(target, id="close", bending_mpa=0.0, observed=0)
        far = dict(target, id="far", soak_min=109.0, green_density=2.44,
                   moisture_pct=8.9, bending_mpa=0.0, observed=0)
        targets = [firing.feature_tuple(target)]
        self.assertGreater(fit.width_reduction(firing.feature_tuple(close), targets),
                           fit.width_reduction(firing.feature_tuple(far), targets))

    def test_combine_history_books_measurements(self):
        rows = _rows(10)
        measured = {rows[0]["id"]: 44.0}
        combined = firing.combine_history(rows, measured)
        booked = next(r for r in combined if r["id"] == rows[0]["id"])
        self.assertEqual(booked["bending_mpa"], 44.0)
        self.assertEqual(booked["observed"], 1)


class MatchingTests(unittest.TestCase):
    def test_matching_covers_maximum(self):
        requirements = ["s1", "s2", "s3"]
        candidates = {"a": {"s1", "s2"}, "b": {"s1"}, "c": {"s3"}}
        assignment, unmatched = firing.maximum_matching(requirements, candidates)
        self.assertEqual(len(assignment), 3)
        self.assertEqual(unmatched, [])

    def test_shortage_leaves_most_slots_covered(self):
        requirements = ["s1", "s2", "s3"]
        candidates = {"a": {"s1", "s2", "s3"}}  # one substitute board, never shared
        assignment, unmatched = firing.maximum_matching(requirements, candidates)
        self.assertEqual(len(assignment), 1)
        self.assertEqual(len(unmatched), 2)
        self.assertEqual(len(set(assignment.values())), 1)

    def test_matching_is_deterministic(self):
        requirements = ["s1", "s2"]
        candidates = {"b": {"s1", "s2"}, "a": {"s1", "s2"}}
        first = firing.maximum_matching(requirements, candidates)
        second = firing.maximum_matching(requirements, candidates)
        self.assertEqual(first, second)
        self.assertEqual(sorted(first[0].values()), ["a", "b"])


class CandidateScoreTests(unittest.TestCase):
    def test_scores_length_matches_candidates(self):
        rows = _rows()
        fit = firing.Fit.build(rows)
        scores = firing.candidate_scores(fit, rows[:5], rows[5:10])
        self.assertEqual(len(scores), 5)
        self.assertTrue(all(s >= 0 for s in scores))

    def test_no_targets_zero_reduction(self):
        rows = _rows()
        fit = firing.Fit.build(rows)
        self.assertEqual(firing.candidate_scores(fit, rows[:3], []), [0.0, 0.0, 0.0])


if __name__ == "__main__":
    unittest.main()

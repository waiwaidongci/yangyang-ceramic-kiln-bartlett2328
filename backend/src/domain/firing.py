"""Firing-slot planning for destructive bending tests.

送检会压碎陶板：一块陶板入账后就不能再开烧。排程位（slot）在开烧前要靠一块
**替补板**兜底，且替补可调配但不可共用——一个排程位只认一块替补。本模块只做纯
计算，不碰数据库：

* :class:`Fit` 复用运行阶段的贝叶斯岭回归，给出当前预测区间、标定工况包络，
  以及 ``expected_width_reduction``：把某块未排板送检并入账之后，待开烧板总区间
  宽度的期望缩减量。
* :func:`maximum_matching` 在替补与排程位之间求二部图最大匹配；替补不够时尽量多
  保住排程位。

期望缩减采用固定超参数下的后验协方差秩一更新：新增一条观测后的预测方差与实测值
无关，所以"预计缩得最多"是精确的期望值，无需假定读数重拟合。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from sklearn.linear_model import BayesianRidge
from sklearn.preprocessing import StandardScaler

from src.domain.algorithm import MEASUREMENTS, NORMAL_INTERVAL_90


MIN_HISTORY = 26
FEATURE_COUNT = len(MEASUREMENTS)
_WIDTH_SCALE = 2 * NORMAL_INTERVAL_90  # full interval width = 2 * z * std


def feature_tuple(row):
    """Feature vector in the shared measurement order."""
    return tuple(float(row[field]) for field in MEASUREMENTS)


def envelope(history_features):
    """Per-measurement observed range, the calibrated working envelope."""
    features = np.asarray(history_features, dtype=float).reshape(-1, FEATURE_COUNT)
    if not features.size:
        raise ValueError("The calibrated working envelope needs measured coupons.")
    return {
        field: (float(features[:, index].min()), float(features[:, index].max()))
        for index, field in enumerate(MEASUREMENTS)
    }


def in_envelope(features, bounds):
    """True when every measurement sits inside the calibrated observed range."""
    return all(
        bounds[field][0] <= float(value) <= bounds[field][1]
        for field, value in zip(MEASUREMENTS, features)
    )


@dataclass(frozen=True)
class Fit:
    """Standardised Bayesian ridge fit over the measured history."""

    scaler: StandardScaler
    model: BayesianRidge
    bounds: dict

    @classmethod
    def build(cls, measured_rows):
        """Fit from coupon rows already carrying a positive flexural measurement."""
        if len(measured_rows) < MIN_HISTORY:
            raise ValueError(f"Include at least {MIN_HISTORY} measured coupons.")
        features = np.asarray([feature_tuple(row) for row in measured_rows], dtype=float)
        values = np.asarray([float(row["bending_mpa"]) for row in measured_rows], dtype=float)
        if float(np.ptp(values)) < 1:
            raise ValueError("Measured coupons must vary in flexural strength.")
        scaler = StandardScaler().fit(features)
        model = BayesianRidge().fit(scaler.transform(features), values)
        return cls(scaler=scaler, model=model, bounds=envelope(features))

    def fits_envelope(self, features):
        return in_envelope(features, self.bounds)

    def _standardised(self, features):
        return self.scaler.transform(np.asarray(features, dtype=float).reshape(-1, FEATURE_COUNT))

    def interval(self, features):
        """(means, lower, upper) half-open predictive interval for each row."""
        standardised = self._standardised(features)
        means, stddev = self.model.predict(standardised, return_std=True)
        half = NORMAL_INTERVAL_90 * stddev
        return means, means - half, means + half

    def width_reduction(self, candidate, target_features):
        """Expected drop in summed predictive half-width after observing ``candidate``.

        With the current hyper-parameters frozen, adding one measured coupon at
        ``candidate`` shrinks each target's predictive variance by
        ``alpha * (zᵀ Σ z_c)² / (1 + alpha * z_cᵀ Σ z_c)``. The predicted value is
        the exact expectation over the unknown measurement.
        """
        if not len(target_features):
            return 0.0
        alpha = float(self.model.alpha_)
        sigma = self.model.sigma_
        targets = self._standardised(target_features)
        z_c = self._standardised([candidate])[0]
        zc_sigma = sigma @ z_c
        denominator = 1.0 + alpha * float(z_c @ zc_sigma)
        if denominator <= 0:
            return 0.0
        old_variance = (targets @ sigma * targets).sum(axis=1) + 1.0 / alpha
        gain = alpha * np.square(targets @ zc_sigma) / denominator
        new_variance = np.maximum(old_variance - gain, 1e-12)
        # A full interval width shrinks by 2 * z * (std_old - std_new).
        return float((_WIDTH_SCALE * (np.sqrt(old_variance) - np.sqrt(new_variance))).sum())


def candidate_scores(fit, candidates, targets):
    """Expected total width reduction for each candidate, in input order."""
    target_features = [feature_tuple(row) for row in targets]
    if not target_features:
        return [0.0 for _ in candidates]
    return [fit.width_reduction(feature_tuple(row), target_features) for row in candidates]


def width_of(fit, rows):
    """Summed predictive interval width for the given pending rows."""
    if not rows:
        return 0.0
    _means, lowers, uppers = fit.interval([feature_tuple(row) for row in rows])
    return float((uppers - lowers).sum())


def combine_history(rows, measured):
    """Fold booked measurements into the batch: tested plates become observations.

    ``rows`` is the full input batch. ``measured`` maps a plate id (always a batch
    plate from the same kiln) to its recorded flexural strength. The returned rows
    are sorted by id, matching the estimator's ordering.
    """
    by_id = {row["id"]: dict(row) for row in rows}
    for plate_id, value in measured.items():
        if plate_id in by_id:
            by_id[plate_id].update(bending_mpa=float(value), observed=1)
    return [by_id[plate_id] for plate_id in sorted(by_id)]


def maximum_matching(requirements, candidates):
    """Maximum bipartite matching between slot requirements and substitutes.

    ``requirements`` is a list of requirement ids; ``candidates`` maps a
    candidate id to the set of requirement ids it can fill. A substitute fills at
    most one slot, so the matching is a set of disjoint assignments. Returns
    ``(assignment, unmatched)`` where ``assignment`` maps requirement id ->
    candidate id and ``unmatched`` lists requirements left without a substitute.
    Ties resolve deterministically: requirements by (degree, id), candidates by
    sorted id order.
    """
    adjacency = {req: [] for req in requirements}
    for candidate_id in sorted(candidates, key=str):
        for req in sorted(set(candidates[candidate_id]), key=str):
            if req in adjacency:
                adjacency[req].append(candidate_id)

    match_candidate = {}

    def augment(requirement, seen):
        for candidate_id in adjacency[requirement]:
            if candidate_id in seen:
                continue
            seen.add(candidate_id)
            holder = match_candidate.get(candidate_id)
            if holder is None or augment(holder, seen):
                match_candidate[candidate_id] = requirement
                return True
        return False

    # Most-constrained requirements first keeps the result stable and maximal.
    for requirement in sorted(requirements, key=lambda req: (len(adjacency[req]), str(req))):
        augment(requirement, set())

    assignment = {req: candidate for candidate, req in match_candidate.items()}
    unmatched = [req for req in requirements if req not in assignment]
    return assignment, unmatched

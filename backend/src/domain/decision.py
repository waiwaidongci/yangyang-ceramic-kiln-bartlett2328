"""Handoff criterion for 陶板试烧抗折强度估计."""


RULE = {"metric": 'holdout_strength_mae', "operator": '<=', "threshold": 3.5,
        "success_action": 'plan_ceramic_strength_samples', "fallback_action": 'retain_bend_test_coupon'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }

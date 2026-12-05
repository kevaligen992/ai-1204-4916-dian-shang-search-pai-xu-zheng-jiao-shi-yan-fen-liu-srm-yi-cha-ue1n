"""Chi-square SRM goodness-of-fit test, Welford variance, and LogSumExp stability."""

from __future__ import annotations

import math
from typing import Iterable

from .contracts import (
    LogOddsPosteriorResult,
    MetricEffectResult,
    SrmCheckReport,
    SrmVariantDrift,
    WelfordStats,
)


def _regularized_gamma_p_series(a: float, x: float) -> float:
    """Lower regularized incomplete gamma P(a, x) via power series for x < a + 1."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(300):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) < abs(total) * 1e-14:
            break
    log_val = -x + a * math.log(x) - gln
    if log_val < -745.0:
        return 0.0
    return min(1.0, max(0.0, total * math.exp(log_val)))


def _regularized_gamma_q_cf(a: float, x: float) -> float:
    """Upper regularized incomplete gamma Q(a, x) via modified Lentz continued fraction for x >= a + 1."""
    gln = math.lgamma(a)
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / (b if abs(b) > tiny else tiny)
    h = d
    for idx in range(1, 300):
        an = -idx * (idx - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    log_val = -x + a * math.log(x) - gln
    if log_val < -745.0:
        return 0.0
    return min(1.0, max(0.0, math.exp(log_val) * h))


def chi2_survival_p_value(chi2_stat: float, df: int) -> float:
    """Compute upper-tail p-value P(Chi2_df >= chi2_stat) using pure stdlib math."""
    if df <= 0:
        raise ValueError("degrees of freedom must be positive")
    if chi2_stat <= 0.0:
        return 1.0
    if df == 1:
        return math.erfc(math.sqrt(chi2_stat / 2.0))
    if df == 2:
        half = -chi2_stat / 2.0
        return 0.0 if half < -745.0 else math.exp(half)
    a = df / 2.0
    x = chi2_stat / 2.0
    if x < a + 1.0:
        return max(0.0, 1.0 - _regularized_gamma_p_series(a, x))
    return _regularized_gamma_q_cf(a, x)


def evaluate_srm_chi2(
    check_id: str,
    layer_id: str,
    expected_weights_bps: dict[str, int],
    observed_counts: dict[str, int],
    check_ts: int,
    alpha_threshold: float = 0.001,
    min_total_exposures: int = 100,
) -> SrmCheckReport:
    """Run Pearson chi-square SRM test comparing observed exposures to planned variant weights."""
    positive_weights = {vid: w for vid, w in expected_weights_bps.items() if w > 0}
    if len(positive_weights) < 2:
        raise ValueError("SRM check requires at least 2 variants with positive expected weight")

    weight_sum = sum(positive_weights.values())
    total_observed = sum(max(0, int(observed_counts.get(vid, 0))) for vid in positive_weights)
    df = len(positive_weights) - 1

    if total_observed == 0:
        drifts = tuple(
            SrmVariantDrift(
                variant_id=vid,
                observed_count=0,
                expected_count=0.0,
                expected_ratio=w / weight_sum,
                observed_ratio=0.0,
                relative_drift=0.0,
                chi2_component=0.0,
            )
            for vid, w in sorted(positive_weights.items())
        )
        return SrmCheckReport(
            check_id=check_id,
            layer_id=layer_id,
            check_ts=check_ts,
            total_exposures=0,
            degrees_of_freedom=df,
            chi2_stat=0.0,
            p_value=1.0,
            alpha_threshold=alpha_threshold,
            max_relative_drift=0.0,
            is_srm_breach=False,
            status="insufficient_sample",
            variant_drifts=drifts,
        )

    chi2_total = 0.0
    max_drift = 0.0
    drifts_list: list[SrmVariantDrift] = []

    for vid, weight in sorted(positive_weights.items()):
        obs = max(0, int(observed_counts.get(vid, 0)))
        exp_ratio = weight / weight_sum
        obs_ratio = obs / total_observed
        expected_cnt = total_observed * exp_ratio
        comp = ((obs - expected_cnt) ** 2) / expected_cnt
        rel_drift = abs(obs_ratio - exp_ratio) / exp_ratio
        chi2_total += comp
        if rel_drift > max_drift:
            max_drift = rel_drift
        drifts_list.append(
            SrmVariantDrift(
                variant_id=vid,
                observed_count=obs,
                expected_count=expected_cnt,
                expected_ratio=exp_ratio,
                observed_ratio=obs_ratio,
                relative_drift=rel_drift,
                chi2_component=comp,
            )
        )

    p_val = chi2_survival_p_value(chi2_total, df)
    if total_observed < min_total_exposures:
        is_breach = False
        status = "insufficient_sample"
    elif p_val < alpha_threshold:
        is_breach = True
        status = "srm_breach"
    else:
        is_breach = False
        status = "healthy"

    return SrmCheckReport(
        check_id=check_id,
        layer_id=layer_id,
        check_ts=check_ts,
        total_exposures=total_observed,
        degrees_of_freedom=df,
        chi2_stat=chi2_total,
        p_value=p_val,
        alpha_threshold=alpha_threshold,
        max_relative_drift=max_drift,
        is_srm_breach=is_breach,
        status=status,
        variant_drifts=tuple(drifts_list),
    )


def compute_welford_stats(values: Iterable[float], ddof: int = 1) -> WelfordStats:
    """Compute sample mean and variance via Welford's one-pass recurrence.

    Avoids catastrophic cancellation on large-offset metrics such as 1e5 + eps where
    naive sum(x^2)/n - mean^2 loses precision or yields negative variance.
    """
    n = 0
    mean = 0.0
    m2 = 0.0
    for raw_val in values:
        x = float(raw_val)
        if not math.isfinite(x):
            raise ValueError(f"non-finite observation encountered: {x}")
        n += 1
        delta = x - mean
        mean += delta / n
        delta2 = x - mean
        m2 += delta * delta2

    if n == 0:
        return WelfordStats(count=0, mean=0.0, variance=0.0, std_dev=0.0, m2=0.0)
    denom = n - ddof
    variance = max(0.0, m2 / denom) if denom > 0 else 0.0
    return WelfordStats(
        count=n,
        mean=mean,
        variance=variance,
        std_dev=math.sqrt(variance),
        m2=m2,
    )


def compute_welch_effect(
    control_values: Iterable[float],
    treatment_values: Iterable[float],
) -> MetricEffectResult:
    """Compute two-sample Welch/Z test and Cohen's d backed by Welford variance."""
    ctrl = compute_welford_stats(control_values, ddof=1)
    treat = compute_welford_stats(treatment_values, ddof=1)
    mean_delta = treat.mean - ctrl.mean

    se_sq = 0.0
    if ctrl.count > 0:
        se_sq += ctrl.variance / ctrl.count
    if treat.count > 0:
        se_sq += treat.variance / treat.count
    se = math.sqrt(max(0.0, se_sq))

    if se > 0.0:
        z_stat = mean_delta / se
        p_val = math.erfc(abs(z_stat) / math.sqrt(2.0))
    else:
        z_stat = 0.0
        p_val = 1.0

    pooled_denom = (ctrl.count + treat.count - 2)
    if pooled_denom > 0:
        pooled_var = max(0.0, (ctrl.m2 + treat.m2) / pooled_denom)
        pooled_sd = math.sqrt(pooled_var)
        cohens_d = (mean_delta / pooled_sd) if pooled_sd > 0.0 else 0.0
    else:
        cohens_d = 0.0

    return MetricEffectResult(
        control_stats=ctrl,
        treatment_stats=treat,
        mean_delta=mean_delta,
        standard_error=se,
        welch_z_stat=z_stat,
        two_sided_p_value=p_val,
        cohens_d=cohens_d,
    )


def stable_logsumexp(values: Iterable[float]) -> float:
    """Compute log(sum(exp(x_i))) via max-shift to prevent overflow/underflow at +/-400."""
    nums = [float(v) for v in values]
    if not nums:
        raise ValueError("stable_logsumexp requires at least one value")
    for v in nums:
        if not math.isfinite(v):
            raise ValueError(f"non-finite log value encountered: {v}")
    max_val = max(nums)
    shifted_sum = sum(math.exp(v - max_val) for v in nums)
    return max_val + math.log(shifted_sum)


def stable_sigmoid(x: float) -> float:
    """Compute 1 / (1 + exp(-x)) safely for arbitrarily large positive or negative x."""
    if x >= 0.0:
        z = math.exp(-x) if x < 709.0 else 0.0
        return 1.0 / (1.0 + z)
    z = math.exp(x) if x > -709.0 else 0.0
    return z / (1.0 + z)


def stable_log_sigmoid(x: float) -> float:
    """Compute log(sigmoid(x)) without overflow at +/-400 using softplus identity."""
    if x >= 0.0:
        return -math.log1p(math.exp(-x)) if x < 709.0 else 0.0
    return x - (math.log1p(math.exp(x)) if x > -709.0 else 0.0)


def normalize_extreme_log_odds(log_odds_by_variant: dict[str, float]) -> LogOddsPosteriorResult:
    """Normalize extreme variant log-odds into finite posterior probabilities via LogSumExp."""
    if not log_odds_by_variant:
        raise ValueError("log_odds_by_variant must not be empty")
    ordered_items = sorted((str(k), float(v)) for k, v in log_odds_by_variant.items())
    vals = [v for _, v in ordered_items]
    lse = stable_logsumexp(vals)

    posterior: dict[str, float] = {}
    sigmoids: dict[str, float] = {}
    log_sigmoids: dict[str, float] = {}
    for vid, logit in ordered_items:
        diff = logit - lse
        posterior[vid] = math.exp(diff) if diff > -745.0 else 0.0
        sigmoids[vid] = stable_sigmoid(logit)
        log_sigmoids[vid] = stable_log_sigmoid(logit)

    return LogOddsPosteriorResult(
        log_normalizer=lse,
        posterior_probs=posterior,
        sigmoid_probs=sigmoids,
        log_sigmoid_values=log_sigmoids,
        max_input_log_odds=max(vals),
        min_input_log_odds=min(vals),
    )

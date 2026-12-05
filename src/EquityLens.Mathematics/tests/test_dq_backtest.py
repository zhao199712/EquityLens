import csv
import gzip

import numpy as np
import pytest

from equitylens_mathematics.research import dq_backtest as dq


def _var(n, seed=1):
    rng = np.random.default_rng(seed)
    return -0.02 * np.exp(0.3 * rng.standard_normal(n))


def test_dq_statistic_matches_explicit_projection():
    rng = np.random.default_rng(3)
    n, p = 800, 0.05
    hits = (rng.random(n) < p).astype(float)
    var = _var(n)
    y, x = dq.dq_design(hits, var, p, lags=4)
    assert x.shape == (n - 4, 6)
    assert np.allclose(x[:, 1], hits[3:-1] - p)
    assert np.allclose(x[:, 4], hits[:-4] - p)
    assert np.allclose(x[:, 5], var[4:])
    projection = x @ np.linalg.inv(x.T @ x) @ x.T
    expected = y @ projection @ y / (p * (1 - p))
    assert dq.dq_statistic(hits, var, p) == pytest.approx(expected, rel=1e-10)


def test_batch_statistics_agree_with_single_statistic():
    rng = np.random.default_rng(4)
    var = _var(300)
    sims = (rng.random((7, 300)) < 0.05).astype(float)
    batch = dq._batch_statistics(sims, var, 0.05, 4)
    single = [dq.dq_statistic(row, var, 0.05) for row in sims]
    assert np.allclose(batch, single, rtol=1e-9)


def test_dq_monte_carlo_size_under_iid_hits():
    rng = np.random.default_rng(5)
    n, p = 1000, 0.05
    var = _var(n)
    pvalues = np.array([
        dq.dq_test((rng.random(n) < p).astype(float), var, p, repetitions=199, seed=k)["pMonteCarlo"]
        for k in range(60)
    ])
    assert 0.35 < pvalues.mean() < 0.65
    assert np.mean(pvalues <= 0.05) <= 0.15


def test_dq_rejects_clustered_hits():
    rng = np.random.default_rng(5)
    n, p = 3000, 0.05
    var = _var(n)
    clustered = np.zeros(n)
    starts = rng.choice(np.arange(0, n - 3, 20), size=int(n * p) // 3, replace=False)
    for s in starts:
        clustered[s:s + 3] = 1.0
    result = dq.dq_test(clustered, var, p, repetitions=999, seed=1)
    assert result["pMonteCarlo"] <= 0.002
    assert result["pAsymptotic"] < 1e-6


def test_dq_monte_carlo_is_deterministic():
    rng = np.random.default_rng(6)
    hits = (rng.random(500) < 0.05).astype(float)
    var = _var(500)
    a = dq.dq_test(hits, var, 0.05, repetitions=200, seed=9)
    b = dq.dq_test(hits, var, 0.05, repetitions=200, seed=9)
    assert a == b


def test_logit_fit_recovers_known_coefficients():
    rng = np.random.default_rng(7)
    n = 40_000
    x = np.column_stack([np.ones(n), rng.standard_normal(n), rng.random(n) < 0.3])
    beta = np.array([-2.5, 0.8, 1.1])
    y = (rng.random(n) < 1 / (1 + np.exp(-(x @ beta)))).astype(float)
    fit = dq.logit_fit(y, x)
    assert fit["converged"]
    assert np.all(np.abs(fit["beta"] - beta) < 4 * fit["se"])


def test_logit_dq_detects_clustering():
    rng = np.random.default_rng(8)
    n = 4000
    hits = np.zeros(n)
    for t in range(1, n):
        hits[t] = rng.random() < (0.30 if hits[t - 1] else 0.035)
    result = dq.logit_dq_test(hits, _var(n), float(hits.mean()))
    assert result["p"] < 1e-4
    assert result["lagHitOddsRatios"][0] > 5


def test_diagnostic_design_columns():
    actual = np.array([-0.01, -0.03, 0.01, -0.025, 0.0, -0.04, 0.02])
    var = np.array([-0.02, -0.02, -0.03, -0.02, -0.02, -0.03, -0.035])
    y, x = dq.diagnostic_design(actual, var)
    hits = (actual < var).astype(float)
    assert np.array_equal(y, hits[5:])
    assert np.allclose(x[:, 1], hits[4:-1])
    assert np.allclose(x[:, 2], hits[3:-2] + hits[2:-3] + hits[1:-4] + hits[:-5])
    assert np.allclose(x[:, 3], np.abs(actual[4:-1]) / np.abs(var[4:-1]))
    assert np.allclose(x[:, 4], np.log(np.abs(var[5:]) / np.abs(var[4:-1])))


def test_breach_clustering_counts():
    hits = np.zeros(30, bool)
    hits[[2, 3, 9, 20, 24]] = True
    out = dq.breach_clustering(hits, window=5)
    assert out == {"breaches": 5, "followedWithinWindow": 2, "share": 0.5, "consecutivePairs": 1}


def test_read_daily_and_model_parsing(tmp_path):
    path = tmp_path / "daily_equal.csv.gz"
    with gzip.open(path, "wt", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["date", "actual", "a_var0.95", "a_es0.95", "gjrx@yahoo_var0.95", "gjrx@yahoo_es0.95"])
        writer.writerow(["2020-01-02", "-0.01", "-0.02", "-0.03", "-0.021", "-0.031"])
    dates, data = dq.read_daily(path)
    assert dates == ["2020-01-02"]
    assert dq.models_in(data) == ["a", "gjrx@yahoo"]
    assert data["gjrx@yahoo_var0.95"][0] == pytest.approx(-0.021)

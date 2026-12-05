import gzip
import json
import math

import numpy as np
import pytest

from equitylens_mathematics.engine import historical_var
from equitylens_mathematics.garch import MAX_HEALTHY_PERSISTENCE, GarchFitError, deterministic_seed
from equitylens_mathematics.research.es_backtest import collect_forecasts_multi
from equitylens_mathematics.research.gjr_garch_x import (
    GjrXParameters,
    fit_asset as fit_gjrx_asset,
    variance_path as gjrx_variance_path,
)
from equitylens_mathematics.research.realized_garch import (
    RealizedGarchParameters,
    fit_asset as fit_realized_asset,
    fit_realized_garch,
    log_variance_path,
    yang_zhang_daily,
    yang_zhang_k,
)
from equitylens_mathematics.research.variance_model_comparison import holm, load_ohlc_panel, replay
from equitylens_mathematics.research.vt_gjr import (
    VtGjrParameters,
    fit_asset as fit_gjr_asset,
    fit_vt_gjr,
    variance_path,
)


# --------------------------------------------------------------------------- Yang-Zhang


def test_yang_zhang_k_matches_published_constant():
    assert yang_zhang_k(252) == pytest.approx(0.34 / (1.34 + 253 / 251))
    assert yang_zhang_k(252) == pytest.approx(0.14481, abs=1e-5)
    with pytest.raises(ValueError):
        yang_zhang_k(1)


def test_yang_zhang_daily_components():
    k = 0.2
    o, h, l, c, pc = 102.0, 105.0, 99.0, 104.0, 100.0
    overnight, up, down, intraday = math.log(o / pc), math.log(h / o), math.log(l / o), math.log(c / o)
    expected = overnight**2 + k * intraday**2 + (1 - k) * (up * (up - intraday) + down * (down - intraday))
    value = yang_zhang_daily(*(np.array([v]) for v in (o, h, l, c, pc)), k)
    assert value[0] == pytest.approx(expected)


def test_limit_locked_session_keeps_only_overnight_gap():
    # O = H = L = C: Rogers-Satchell and open-to-close vanish, only the gap remains
    value = yang_zhang_daily(*(np.array([v]) for v in (110.0, 110.0, 110.0, 110.0, 100.0)), 0.15)
    assert value[0] == pytest.approx(math.log(1.1) ** 2)


def test_rogers_satchell_is_non_negative_for_valid_bars():
    rng = np.random.default_rng(3)
    o = 100 * np.exp(rng.normal(0, 0.01, 500))
    c = o * np.exp(rng.normal(0, 0.015, 500))
    h = np.maximum(o, c) * np.exp(np.abs(rng.normal(0, 0.005, 500)))
    l = np.minimum(o, c) * np.exp(-np.abs(rng.normal(0, 0.005, 500)))
    # with k = 0 and no gap the measure is pure Rogers-Satchell
    assert np.all(yang_zhang_daily(o, h, l, c, o, 0.0) >= -1e-15)


# --------------------------------------------------------------------------- VT-GJR


def _simulate_gjr(n, omega, alpha, gamma, beta, seed):
    rng = np.random.default_rng(seed)
    z = rng.standard_t(8, n) / math.sqrt(8 / 6)
    r = np.empty(n)
    h = omega / (1 - alpha - gamma / 2 - beta)
    for t in range(n):
        r[t] = math.sqrt(h) * z[t]
        h = omega + (alpha + gamma * (r[t] < 0)) * r[t] ** 2 + beta * h
    return r


def test_gjr_variance_path_matches_explicit_recursion():
    values = np.random.default_rng(1).normal(0, 1.2, 60)
    target = float(np.var(values, ddof=1))
    path = variance_path(values, 0.03, 0.10, 0.85, target)
    omega = target * (1 - 0.03 - 0.05 - 0.85)
    expected = [target]
    for x in values[:-1]:
        expected.append(omega + (0.03 + 0.10 * (x < 0)) * x * x + 0.85 * expected[-1])
    np.testing.assert_allclose(path, expected)


def test_gjr_fit_is_variance_targeted_healthy_and_finds_leverage():
    values = _simulate_gjr(2000, 0.05, 0.02, 0.15, 0.85, seed=7)
    params, residuals, next_variance = fit_gjr_asset(values)
    target = float(np.var(values, ddof=1))
    assert params.omega == pytest.approx(target * (1 - params.persistence))
    assert params.persistence < MAX_HEALTHY_PERSISTENCE
    assert params.gamma > params.alpha
    path = variance_path(values, params.alpha, params.gamma, params.beta, target)
    np.testing.assert_allclose(residuals, values / np.sqrt(path))
    assert next_variance == pytest.approx(params.next_variance(values[-1], path[-1]))


def test_gjr_advance_applies_leverage_only_to_negative_returns():
    params = VtGjrParameters(0.1, 0.02, 0.2, 0.8, 8.0)
    assert params.next_variance(-1.0, 1.0) - params.next_variance(1.0, 1.0) == pytest.approx(0.2)


def test_gjr_matrix_fit_rejects_short_history():
    with pytest.raises(GarchFitError):
        fit_vt_gjr(np.zeros((1, 5)))


# --------------------------------------------------------------------------- GJR-GARCH-X


def test_gjrx_with_zero_delta_reduces_to_vt_gjr_path():
    rng = np.random.default_rng(8)
    values = rng.normal(0, 1.3, 80)
    realized = values**2 * 0.9 + 0.1
    target = float(np.var(values, ddof=1))
    path, omega = gjrx_variance_path(values, realized, 0.03, 0.1, 0.8, 0.0, target)
    np.testing.assert_allclose(path, variance_path(values, 0.03, 0.1, 0.8, target))
    assert omega == pytest.approx(target * (1 - 0.03 - 0.05 - 0.8))


def test_gjrx_variance_targeting_subtracts_mean_realized():
    values = np.random.default_rng(9).normal(0, 1, 50)
    realized = np.full(50, 0.8)
    target = float(np.var(values, ddof=1))
    _, omega = gjrx_variance_path(values, realized, 0.02, 0.06, 0.7, 0.1, target)
    assert omega == pytest.approx(target * (1 - 0.02 - 0.03 - 0.7) - 0.1 * 0.8)


def test_gjrx_learns_realized_loading_and_stays_healthy():
    # variance driven by the realized measure, not by squared returns
    rng = np.random.default_rng(12)
    n = 1500
    h = 1.0
    r, x = np.empty(n), np.empty(n)
    for t in range(n):
        r[t] = math.sqrt(h) * rng.standard_t(8) / math.sqrt(8 / 6)
        x[t] = h * rng.chisquare(4) / 4
        h = 0.1 + 0.6 * h + 0.3 * x[t]
    params, residuals, next_variance = fit_gjrx_asset(r, x)
    assert params.delta > 0.15
    assert params.persistence < MAX_HEALTHY_PERSISTENCE
    assert params.kappa == pytest.approx(x.mean() / np.var(r, ddof=1))
    assert next_variance == pytest.approx(
        GjrXParameters(params.omega, params.alpha, params.gamma, params.beta, params.delta, params.nu,
                       params.kappa).next_variance(r[-1], (r[-1] / residuals[-1]) ** 2, x[-1])
    )


def test_gjrx_rejects_negative_realized_measures():
    values = np.random.default_rng(1).normal(0, 1, 30)
    with pytest.raises(GarchFitError):
        fit_gjrx_asset(values, -np.ones(30))


# --------------------------------------------------------------------------- Realized GARCH


def _simulate_realized(n, seed):
    true = dict(omega=0.06, beta=0.55, gamma=0.41, xi=-0.18, phi=1.04, tau1=-0.07, tau2=0.07, su=0.38)
    rng = np.random.default_rng(seed)
    log_h = (true["omega"] + true["gamma"] * true["xi"]) / (1 - true["beta"] - true["phi"] * true["gamma"])
    r, x = np.empty(n), np.empty(n)
    for t in range(n):
        z = rng.standard_normal()
        r[t] = math.exp(0.5 * log_h) * z
        log_x = true["xi"] + true["phi"] * log_h + true["tau1"] * z + true["tau2"] * (z * z - 1) + true["su"] * rng.standard_normal()
        x[t] = math.exp(log_x)
        log_h = true["omega"] + true["beta"] * log_h + true["gamma"] * log_x
    return r, x, true


def test_realized_log_variance_path_matches_explicit_recursion():
    lx = np.random.default_rng(2).normal(0, 0.5, 40)
    theta = np.array([0.1, 0.6, 0.3, 0, 1, 0, 0, 0, 8])
    path = log_variance_path(theta, lx, 0.2)
    expected = [0.2]
    for value in lx[:-1]:
        expected.append(0.1 + 0.6 * expected[-1] + 0.3 * value)
    np.testing.assert_allclose(path, expected)


def test_realized_garch_recovers_simulated_dynamics():
    r, x, true = _simulate_realized(3000, seed=11)
    params, residuals, next_variance, _ = fit_realized_asset(r, x)
    assert params.persistence == pytest.approx(true["beta"] + true["phi"] * true["gamma"], abs=0.05)
    assert params.phi == pytest.approx(true["phi"], abs=0.2)
    assert params.sigma_u == pytest.approx(true["su"], abs=0.05)
    assert residuals.std() == pytest.approx(1.0, abs=0.1)
    assert next_variance > 0


def test_realized_floor_is_window_fraction_of_positive_median():
    r, x, _ = _simulate_realized(300, seed=4)
    x[::50] = 0.0  # limit-locked style zeros
    params, *_ = fit_realized_asset(r, x)
    assert params.floor == pytest.approx(0.1 * np.median(x[x > 0]))
    assert params.next_variance(1.0, 0.0) == pytest.approx(params.next_variance(1.0, params.floor))


def test_realized_matrix_fit_uses_previous_thetas_as_warm_start():
    r, x, _ = _simulate_realized(600, seed=9)
    first = fit_realized_garch(r[None, :300] / 100, x[None, :300] / 1e4)
    second = fit_realized_garch(r[None, 21:321] / 100, x[None, 21:321] / 1e4, first)
    assert second.parameters[0].persistence < MAX_HEALTHY_PERSISTENCE
    assert isinstance(second.parameters[0], RealizedGarchParameters)


# --------------------------------------------------------------------------- panel + replay


def _bundle(tmp_path):
    security = [{"id": "a", "ticker": "AAA"}, {"id": "b", "ticker": "BBB"}]
    prices = []

    def add(sid, day, o, h, l, c, adj, volume=1000):
        prices.append({"security_id": sid, "price_time": f"{day}T00:00:00Z", "interval": "1d",
                       "open": o, "high": h, "low": l, "close": c, "adjusted_close": adj, "volume": volume})

    add("a", "2024-01-02", 10, 10.5, 9.5, 10, 5)
    add("a", "2024-01-03", 10.2, 10.6, 10.0, 10.4, 5.2)
    add("a", "2024-01-04", 10.4, 10.4, 10.4, 10.4, 5.2, volume=0)  # provider fill
    add("a", "2024-01-05", 10.5, 11, 10.3, 10.8, 5.4)
    for day, close in (("2024-01-02", 20), ("2024-01-03", 21), ("2024-01-04", 22), ("2024-01-05", 23)):
        add("b", day, close, close + 1, close - 1, close, close)
    path = tmp_path / "seed.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump({"tables": {"security": security, "market_price": prices}, "excludedPrices": []}, handle)
    return path


def test_panel_drops_fills_skips_gaps_and_scales_ohlc_by_adjustment(tmp_path):
    dates, returns, realized, info, _ = load_ohlc_panel(_bundle(tmp_path), ("AAA", "BBB"), window=252)
    # 01-04 is dropped for AAA, so 01-04 and 01-05 cannot form adjacent-session returns
    assert dates == ["2024-01-03"]
    assert info["droppedRows"]["zero_volume_flat"] == 1
    assert info["skippedNonAdjacentSessions"] == 2
    assert returns[0, 0] == pytest.approx(math.log(5.2 / 5.0))
    # adjustment factor cancels inside the day; the overnight gap uses adjusted prices
    k = yang_zhang_k(252)
    o, h, l, c, pc = 10.2 * 0.5, 10.6 * 0.5, 10.0 * 0.5, 5.2, 5.0
    expected = yang_zhang_daily(*(np.array([v]) for v in (o, h, l, c, pc)), k)[0]
    assert realized[0, 0] == pytest.approx(expected)


def test_vtgarch_replay_matches_production_backtest_replay():
    rng = np.random.default_rng(21)
    returns = rng.standard_t(5, size=(2, 110)) * 0.012
    dates = [f"d{i:03d}" for i in range(110)]
    weights = np.array([0.6, 0.4])
    ours = replay("vtgarch", returns, np.abs(returns) ** 2, dates, {"p": (weights, "h")},
                  lookback=60, refit_interval=21, simulations=500, levels=(0.95,))
    production = collect_forecasts_multi(returns, {"p": (weights, "h")}, dates, 60, 500, refit_interval=21)["p"]
    np.testing.assert_allclose(ours["p_actual"], production.actual)
    expected = [historical_var(row.astype(np.float64), 0.95) for row in production.samples]
    np.testing.assert_allclose(ours["p_var0.95"], expected, rtol=1e-6)


def test_replay_draws_are_deterministic_per_offset():
    assert deterministic_seed("yzrg:cap", "backtest", 3) == deterministic_seed("yzrg:cap", "backtest", 3)
    rng = np.random.default_rng(5)
    returns = rng.standard_t(5, size=(2, 90)) * 0.012
    realized = returns**2 * 1.1 + 1e-6
    dates = [str(i) for i in range(90)]
    portfolios = {"p": (np.array([0.5, 0.5]), "h")}
    first = replay("vtgjr", returns, realized, dates, portfolios, lookback=60, simulations=300, levels=(0.95,))
    second = replay("vtgjr", returns, realized, dates, portfolios, lookback=60, simulations=300, levels=(0.95,))
    np.testing.assert_array_equal(first["p_var0.95"], second["p_var0.95"])


def test_holm_adjustment_is_monotone_and_capped():
    adjusted = holm({"a": 0.002, "b": 0.017, "c": 0.5})
    assert adjusted == pytest.approx({"a": 0.006, "b": 0.034, "c": 0.5})


def test_intraday_source_replaces_shape_but_keeps_adjusted_returns(tmp_path):
    bundle = _bundle(tmp_path)
    source = {"AAA": {"2024-01-02": (20.0, 21.0, 19.0, 20.0), "2024-01-03": (20.0, 21.2, 19.8, 20.8)},
              "BBB": {}}
    base = load_ohlc_panel(bundle, ("AAA", "BBB"), window=252)
    dates, returns, realized, info, _ = load_ohlc_panel(bundle, ("AAA", "BBB"), window=252, intraday=source)
    assert dates == base[0]
    np.testing.assert_array_equal(returns, base[1])
    # AAA 01-03: raw source bar scaled by adjusted close 5.2 / raw close 20.8 = 0.25
    o, h, l, c, pc = 20.0 * 0.25, 21.2 * 0.25, 19.8 * 0.25, 5.2, 5.0
    expected = yang_zhang_daily(*(np.array([v]) for v in (o, h, l, c, pc)), yang_zhang_k(252))[0]
    assert realized[0, 0] == pytest.approx(expected)
    assert realized[1, 0] == pytest.approx(base[2][1, 0])  # BBB falls back to the bundle bar
    assert info["droppedRows"]["intraday_source_missing"] == 5  # AAA 01-05 + four BBB sessions


def test_persistence_cap_override_applies_to_every_model_and_restores():
    from equitylens_mathematics import garch
    from equitylens_mathematics.research import gjr_garch_x, realized_garch, vt_gjr
    from equitylens_mathematics.research.variance_model_comparison import override_persistence_cap

    modules = (garch, vt_gjr, gjr_garch_x, realized_garch)
    original = garch.MAX_HEALTHY_PERSISTENCE
    try:
        override_persistence_cap(0.999)
        assert all(m.MAX_HEALTHY_PERSISTENCE == 0.999 for m in modules)
        values = _simulate_gjr(1500, 0.002, 0.02, 0.08, 0.93, seed=3)  # persistence 0.99
        params, *_ = fit_gjr_asset(values)
        assert params.persistence < 0.999
        with pytest.raises(ValueError):
            override_persistence_cap(1.01)
    finally:
        for m in modules:
            m.MAX_HEALTHY_PERSISTENCE = original
    assert garch.MAX_HEALTHY_PERSISTENCE == 0.995

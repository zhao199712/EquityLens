"""Dynamic Quantile (DQ) backtests for VaR breach clustering.

Engle & Manganelli (2004) DQ test: regress the demeaned hit sequence
Hit_t = I_t - p on a constant, k lagged hits and the VaR forecast. Under
correct conditional coverage every coefficient is zero and

    DQ = Hit' X (X'X)^-1 X' Hit / (p (1 - p))  ~  chi2(k + 2).

Rare events make the asymptotic chi2 oversized, so a Monte Carlo p-value is
also reported: hits are redrawn i.i.d. Bernoulli(p), the lagged-hit columns
rebuilt from the simulated sequence and the VaR column held fixed.

A logit variant (dynamic binary choice, Dumitrescu, Hurlin & Pham 2012) tests
the same null with a likelihood ratio against P(I_t = 1) = p, and a diagnostic
logit reports which lagged signals predict the next breach.
"""

from __future__ import annotations

import argparse
import gzip
import csv
import json
import math
from pathlib import Path

import numpy as np
from scipy.stats import chi2

LAGS = 4
REPETITIONS = 10_000
BATCH = 500
# Finite-sample expected breach rates of a 252-scenario FHS (see long9 report §3).
FINITE_SAMPLE_RATES = {0.95: 0.0519, 0.975: 0.0270, 0.99: 0.0120}
DIAGNOSTIC_TERMS = ("const", "hit_lag1", "hits_lag2_5", "abs_return_over_var_lag1", "dlog_var")


def hits_of(actual: np.ndarray, var: np.ndarray) -> np.ndarray:
    return (np.asarray(actual) < np.asarray(var)).astype(float)


def dq_design(hits: np.ndarray, var: np.ndarray, p: float, lags: int = LAGS) -> tuple[np.ndarray, np.ndarray]:
    """Return (Hit_t, X_t) for t = lags .. n-1."""
    hit = np.asarray(hits, float) - p
    n = hit.size
    if n <= lags + 2:
        raise ValueError("series too short for the requested lags")
    columns = [np.ones(n - lags)]
    columns += [hit[lags - j:n - j] for j in range(1, lags + 1)]
    columns.append(np.asarray(var, float)[lags:])
    return hit[lags:], np.column_stack(columns)


def dq_statistic(hits: np.ndarray, var: np.ndarray, p: float, lags: int = LAGS) -> float:
    y, x = dq_design(hits, var, p, lags)
    beta, *_ = np.linalg.lstsq(x, y, rcond=None)
    fitted = x @ beta
    return float(fitted @ fitted / (p * (1 - p)))


def _batch_statistics(sim_hits: np.ndarray, var: np.ndarray, p: float, lags: int) -> np.ndarray:
    """DQ statistics for a (reps, n) batch of simulated hit sequences."""
    hit = sim_hits - p
    reps, n = hit.shape
    m = n - lags
    x = np.empty((reps, m, lags + 2))
    x[:, :, 0] = 1.0
    for j in range(1, lags + 1):
        x[:, :, j] = hit[:, lags - j:n - j]
    x[:, :, lags + 1] = var[lags:]
    y = hit[:, lags:]
    xtx = np.einsum("rti,rtj->rij", x, x)
    xty = np.einsum("rti,rt->ri", x, y)
    beta = np.linalg.solve(xtx, xty[..., None])[..., 0]
    return np.einsum("ri,ri->r", beta, xty) / (p * (1 - p))


def dq_test(hits: np.ndarray, var: np.ndarray, p: float, lags: int = LAGS,
            repetitions: int = REPETITIONS, seed: int = 0) -> dict:
    var = np.asarray(var, float)
    observed = dq_statistic(hits, var, p, lags)
    rng = np.random.default_rng(seed)
    exceed = 0
    done = 0
    while done < repetitions:
        size = min(BATCH, repetitions - done)
        sims = (rng.random((size, var.size)) < p).astype(float)
        exceed += int(np.sum(_batch_statistics(sims, var, p, lags) >= observed - 1e-12))
        done += size
    return {
        "statistic": observed,
        "df": lags + 2,
        "pAsymptotic": float(chi2.sf(observed, lags + 2)),
        "pMonteCarlo": float((1 + exceed) / (repetitions + 1)),
    }


def logit_fit(y: np.ndarray, x: np.ndarray, max_iter: int = 100, tol: float = 1e-10) -> dict:
    """Maximum-likelihood logit via Newton-Raphson with step halving."""
    y = np.asarray(y, float)
    x = np.asarray(x, float)
    rate = min(max(y.mean(), 1e-6), 1 - 1e-6)
    beta = np.zeros(x.shape[1])
    beta[0] = math.log(rate / (1 - rate))

    def loglik(b):
        eta = x @ b
        return float(np.sum(y * eta - np.logaddexp(0.0, eta)))

    current = loglik(beta)
    converged = False
    for _ in range(max_iter):
        prob = 1.0 / (1.0 + np.exp(-(x @ beta)))
        gradient = x.T @ (y - prob)
        hessian = (x * (prob * (1 - prob))[:, None]).T @ x
        step = np.linalg.solve(hessian, gradient)
        scale = 1.0
        while scale > 1e-8:
            candidate = beta + scale * step
            value = loglik(candidate)
            if value >= current - 1e-12:
                break
            scale /= 2
        beta, previous, current = candidate, current, value
        if abs(current - previous) < tol and np.max(np.abs(scale * step)) < 1e-8:
            converged = True
            break
    prob = 1.0 / (1.0 + np.exp(-(x @ beta)))
    hessian = (x * (prob * (1 - prob))[:, None]).T @ x
    covariance = np.linalg.inv(hessian)
    return {"beta": beta, "se": np.sqrt(np.diag(covariance)), "loglik": current, "converged": converged}


def logit_dq_test(hits: np.ndarray, var: np.ndarray, p: float, lags: int = LAGS) -> dict:
    """LR test of P(I_t=1 | lagged hits, VaR_t) against the constant rate p."""
    hits = np.asarray(hits, float)
    n = hits.size
    y = hits[lags:]
    columns = [np.ones(n - lags)] + [hits[lags - j:n - j] for j in range(1, lags + 1)]
    var = np.asarray(var, float)[lags:]
    columns.append((var - var.mean()) / var.std())
    fit = logit_fit(y, np.column_stack(columns))
    null = float(np.sum(y * math.log(p) + (1 - y) * math.log(1 - p)))
    lr = max(0.0, 2.0 * (fit["loglik"] - null))
    return {"lr": lr, "df": lags + 2, "p": float(chi2.sf(lr, lags + 2)),
            "lagHitOddsRatios": [float(math.exp(b)) for b in fit["beta"][1:lags + 1]],
            "converged": fit["converged"]}


def diagnostic_design(actual: np.ndarray, var: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    actual = np.asarray(actual, float)
    var = np.asarray(var, float)
    hits = hits_of(actual, var)
    t = np.arange(5, actual.size)
    lag1 = hits[t - 1]
    lag2_5 = hits[t - 2] + hits[t - 3] + hits[t - 4] + hits[t - 5]
    shock = np.abs(actual[t - 1]) / np.abs(var[t - 1])
    dlog = np.log(np.abs(var[t]) / np.abs(var[t - 1]))
    x = np.column_stack([np.ones(t.size), lag1, lag2_5, shock, dlog])
    return hits[t], x


def diagnostic_logit(actual: np.ndarray, var: np.ndarray) -> dict:
    """Which lagged signals predict the next breach (descriptive)."""
    y, x = diagnostic_design(actual, var)
    fit = logit_fit(y, x)
    out = {}
    for name, b, se in zip(DIAGNOSTIC_TERMS, fit["beta"], fit["se"]):
        z = b / se
        out[name] = {"coef": float(b), "se": float(se), "oddsRatio": float(math.exp(b)),
                     "p": float(chi2.sf(z * z, 1))}
    return {"terms": out, "converged": fit["converged"], "n": int(y.size), "breaches": int(y.sum())}


def breach_clustering(hits: np.ndarray, window: int = 5) -> dict:
    """Descriptive clustering: breaches followed by another breach within `window` days."""
    hits = np.asarray(hits, bool)
    idx = np.flatnonzero(hits)
    if idx.size < 2:
        return {"breaches": int(idx.size), "followedWithinWindow": 0, "share": 0.0, "consecutivePairs": 0}
    gaps = np.diff(idx)
    followed = int(np.sum(gaps <= window))
    return {
        "breaches": int(idx.size),
        "followedWithinWindow": followed,
        "share": float(followed / (idx.size - 1)),
        "consecutivePairs": int(np.sum(gaps == 1)),
    }


def read_daily(path: Path) -> tuple[list[str], dict[str, np.ndarray]]:
    with gzip.open(path, "rt", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader)
        rows = list(reader)
    dates = [row[0] for row in rows]
    data = {name: np.array([float(row[i]) for row in rows]) for i, name in enumerate(header) if i}
    return dates, data


def models_in(columns) -> list[str]:
    seen = []
    for name in columns:
        if "_var" in name:
            model = name.rsplit("_var", 1)[0]
            if model not in seen:
                seen.append(model)
    return seen


def analyse(daily: dict[str, np.ndarray], levels=(0.95, 0.975, 0.99), lags: int = LAGS,
            repetitions: int = REPETITIONS, seed: int = 20261205) -> dict:
    actual = daily["actual"]
    out = {}
    for lv in levels:
        level = {}
        for k, model in enumerate(models_in(daily)):
            var = daily[f"{model}_var{lv}"]
            hits = hits_of(actual, var)
            entry = {"breaches": int(hits.sum()), "clustering": breach_clustering(hits)}
            for label, p in (("finiteSample", FINITE_SAMPLE_RATES[lv]), ("nominal", 1 - lv)):
                entry[f"dq_{label}"] = dq_test(hits, var, p, lags, repetitions, seed + k)
                entry[f"logitDq_{label}"] = logit_dq_test(hits, var, p, lags)
            entry["diagnosticLogit"] = diagnostic_logit(actual, var)
            level[model] = entry
        out[str(lv)] = level
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily", type=Path, nargs="+", required=True, help="daily_<portfolio>.csv.gz files")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=REPETITIONS)
    parser.add_argument("--lags", type=int, default=LAGS)
    args = parser.parse_args()
    summary = {"lags": args.lags, "repetitions": args.repetitions,
               "finiteSampleRates": {str(k): v for k, v in FINITE_SAMPLE_RATES.items()}, "portfolios": {}}
    for path in args.daily:
        label = path.name.removeprefix("daily_").split(".")[0]
        dates, daily = read_daily(path)
        summary["portfolios"][label] = {"start": dates[0], "end": dates[-1], "days": len(dates),
                                        "levels": analyse(daily, lags=args.lags, repetitions=args.repetitions)}
    args.output.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()

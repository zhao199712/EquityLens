"""Variance-model comparison: production VT-GARCH-t vs VT-GJR-t, Yang-Zhang Realized GARCH-t and GJR-GARCH-X-t.

Every model shares the production backtest shell: lookback 252, refit every 21
sessions, daily filtering with fixed parameters between refits, joint-vector
FHS of the standardized residual bank (production `one_day_distribution`),
10,000 draws and identical per-day seeds. Only the marginal variance model
differs, so paired loss differences isolate it.

Data: the seed v3 bundle (Yahoo split-adjusted OHLC plus dividend-adjusted
close). Open/high/low/close are multiplied by adjusted_close / close so the
overnight term excludes dividend gaps; returns are adjusted-close log returns.
Zero-volume rows with O = H = L = C are provider fills for non-trading days and
are dropped. A return row is kept only when every asset has prices on that
session and on the immediately previous market session, so no return spans
a suspension and no price is carried forward.

Run each model once (they are independent and can run in parallel), then compare:

    python -m equitylens_mathematics.research.variance_model_comparison \
        --seed-bundle seed.json.gz --output out --run vtgarch
    ... --run vtgjr ; ... --run yz_rgarch ; ... --run gjrx
    python -m equitylens_mathematics.research.variance_model_comparison \
        --seed-bundle seed.json.gz --output out
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
from pathlib import Path

import numpy as np

from ..engine import expected_shortfall, historical_var
from ..garch import GarchFitError, VtGarchFit, deterministic_seed, fit_vt_garch, one_day_distribution
from .additional_validation import christoffersen, circular_indices, fz0_loss, kupiec, qloss
from .gjr_garch_x import GjrXFit, fit_gjr_garch_x
from .realized_garch import RealizedGarchFit, fit_realized_garch, yang_zhang_daily, yang_zhang_k
from .vt_gjr import VtGjrFit, fit_vt_gjr

LOOKBACK = 252
REFIT_INTERVAL = 21
SIMULATIONS = 10_000
LEVELS = (0.95, 0.975, 0.99)
REPETITIONS = 10_000
BLOCK_LENGTH = 21
MODELS = ("vtgarch", "vtgjr", "yz_rgarch", "gjrx")
MODEL_NAMES = {
    "vtgarch": "VT-GARCH-t + Joint-Vector FHS (production)",
    "vtgjr": "VT-GJR-GARCH-t + Joint-Vector FHS",
    "yz_rgarch": "Realized GARCH-t (Yang-Zhang) + Joint-Vector FHS",
    "gjrx": "VT-GJR-GARCH-X-t (Yang-Zhang) + Joint-Vector FHS",
}
STOCKS = ("2330", "2454", "2317", "2308", "3711", "1303", "2383", "2881", "2891", "2303")
# long9 mirrors evals/equitylens_eval/history_seed.py: top10 without 3711 (listed 2018-04-30),
# prices from 2004-01-01, snapshot weights renormalized over the nine names.
UNIVERSES = {
    "top10": {"tickers": STOCKS, "dataStart": None},
    "long9": {"tickers": tuple(t for t in STOCKS if t != "3711"), "dataStart": "2004-01-01"},
}
# Seed namespace used for the published run; changing it changes every draw.
SEED_NAMESPACE = "yzrg"


# --------------------------------------------------------------------------- persistence cap


def override_persistence_cap(cap: float) -> None:
    """Research-only sensitivity: replace the 0.995 health-gate cap for this process.

    Production `garch.py` is not edited; its module constant (and the copies the
    research modules imported) is overwritten at runtime, so every model is
    constrained identically. The cap must stay <= 1: variance targeting needs
    omega = target * (1 - persistence) > 0, which already excludes 1 itself.
    """
    if not 0.9 <= cap <= 1.0:
        raise ValueError("persistence cap must lie in [0.9, 1.0]")
    from .. import garch
    from . import gjr_garch_x, realized_garch, vt_gjr
    for module in (garch, vt_gjr, gjr_garch_x, realized_garch):
        module.MAX_HEALTHY_PERSISTENCE = cap


# --------------------------------------------------------------------------- data


def load_finmind_intraday(directory: Path, tickers) -> dict[str, dict[str, tuple[float, float, float, float]]]:
    """Raw (unadjusted) FinMind TaiwanStockPrice OHLC from `{ticker}.json` API responses.

    Download one file per ticker, e.g.
    https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockPrice&data_id=2330&start_date=2003-06-01
    Sessions with zero volume or non-positive prices are skipped.
    """
    result: dict[str, dict[str, tuple[float, float, float, float]]] = {}
    for ticker in tickers:
        payload = json.loads((directory / f"{ticker}.json").read_text())
        if payload.get("status") != 200:
            raise ValueError(f"FinMind file for {ticker} is not a successful response")
        result[ticker] = {
            row["date"]: (float(row["open"]), float(row["max"]), float(row["min"]), float(row["close"]))
            for row in payload["data"]
            if row.get("Trading_Volume", 0) > 0 and min(row["open"], row["max"], row["min"], row["close"]) > 0
        }
    return result


def load_ohlc_panel(bundle: Path, tickers=STOCKS, window: int = LOOKBACK, data_start: str | None = None,
                    intraday: dict[str, dict[str, tuple[float, float, float, float]]] | None = None):
    """Return dates, log returns and one-day Yang-Zhang variances (assets x days).

    Prices before `data_start` and dates flagged in `historyAudit.largeReturns`
    (unreviewed provider jumps, as in the history eval export) are excluded.

    `intraday` optionally replaces the bundle's open/high/low with another raw
    source (FinMind): each bar is scaled by bundle adjusted_close / source close,
    so closes and returns stay on the bundle's adjusted basis and only the
    intraday shape and overnight gap come from the source. Sessions missing in
    the source keep the bundle's OHLC and are counted.
    """
    with gzip.open(bundle, "rt", encoding="utf-8") as handle:
        data = json.load(handle)
    tables = data["tables"]
    ids = {row["id"]: row["ticker"] for row in tables["security"]}
    excluded = {(item["ticker"], item["date"]) for item in data.get("excludedPrices", [])}
    audited = {(ticker, item["date"]) for ticker, audit in data.get("historyAudit", {}).items()
               for item in audit.get("largeReturns", [])}
    wanted = set(tickers)
    rows: dict[str, dict[str, tuple[float, float, float, float]]] = {}
    dropped = {"excluded": 0, "audit_large_return": 0, "before_data_start": 0, "zero_volume_flat": 0, "bad_ohlc": 0}
    for row in tables["market_price"]:
        ticker = ids.get(row["security_id"])
        if row.get("interval") != "1d" or ticker not in wanted:
            continue
        day = row["price_time"][:10]
        if data_start is not None and day < data_start:
            dropped["before_data_start"] += 1
            continue
        if (ticker, day) in excluded:
            dropped["excluded"] += 1
            continue
        if (ticker, day) in audited:
            dropped["audit_large_return"] += 1
            continue
        o, h, l, c, a = (row.get(key) for key in ("open", "high", "low", "close", "adjusted_close"))
        if None in (o, h, l, c, a) or min(o, h, l, c, a) <= 0:
            dropped["bad_ohlc"] += 1
            continue
        if (row.get("volume") or 0) == 0 and o == h == l == c:
            dropped["zero_volume_flat"] += 1
            continue
        if not (l <= min(o, c) * (1 + 1e-9) and h >= max(o, c) * (1 - 1e-9)):
            dropped["bad_ohlc"] += 1
            continue
        source = None if intraday is None else intraday.get(ticker, {}).get(day)
        if intraday is not None:
            if source is None:
                dropped["intraday_source_missing"] = dropped.get("intraday_source_missing", 0) + 1
            else:
                so, sh, sl, sc = source
                if not (sl <= min(so, sc) * (1 + 1e-9) and sh >= max(so, sc) * (1 - 1e-9)):
                    dropped["intraday_source_bad_ohlc"] = dropped.get("intraday_source_bad_ohlc", 0) + 1
                    source = None
        factor = a / c
        if source is not None:
            so, sh, sl, sc = source
            adjusted_close = c * factor  # bit-identical to the bundle path, so returns do not move
            scale = adjusted_close / sc
            rows.setdefault(ticker, {})[day] = (so * scale, sh * scale, sl * scale, adjusted_close)
            continue
        rows.setdefault(ticker, {})[day] = (o * factor, h * factor, l * factor, c * factor)
    missing = wanted - set(rows)
    if missing:
        raise ValueError(f"bundle has no usable prices for {sorted(missing)}")
    start = max(min(rows[t]) for t in tickers)
    calendar = sorted(day for day in set().union(*(set(v) for v in rows.values())) if day >= start)
    k = yang_zhang_k(window)
    dates: list[str] = []
    returns: list[list[float]] = []
    realized: list[list[float]] = []
    skipped = 0
    for previous, day in zip(calendar[:-1], calendar[1:]):
        if not all(day in rows[t] and previous in rows[t] for t in tickers):
            skipped += 1
            continue
        today = np.array([rows[t][day] for t in tickers])
        prior_close = np.array([rows[t][previous][3] for t in tickers])
        dates.append(day)
        returns.append(np.log(today[:, 3] / prior_close).tolist())
        realized.append(yang_zhang_daily(
            today[:, 0], today[:, 1], today[:, 2], today[:, 3], prior_close, k,
        ).tolist())
    info = {"droppedRows": dropped, "skippedNonAdjacentSessions": skipped, "yangZhangK": k}
    return dates, np.asarray(returns).T, np.asarray(realized).T, info, data.get("selection", {})


def cap_weights(selection: dict, tickers=STOCKS) -> np.ndarray:
    published = {item["code"]: item["weightPercent"] for item in selection["constituents"]}
    weights = np.array([published[t] for t in tickers], dtype=np.float64)
    return weights / weights.sum()


# --------------------------------------------------------------------------- replay


def _fit(model: str, returns: np.ndarray, realized: np.ndarray, previous):
    if model == "vtgarch":
        return fit_vt_garch(returns)
    if model == "vtgjr":
        return fit_vt_gjr(returns)
    if model == "yz_rgarch":
        return fit_realized_garch(returns, realized, previous)
    if model == "gjrx":
        return fit_gjr_garch_x(returns, realized)
    raise ValueError(f"unknown model {model}")


def _advance(fit, current_pct: np.ndarray, realized_pct2: np.ndarray):
    if isinstance(fit, VtGarchFit):  # identical to es_backtest.collect_forecasts_multi
        standardized = current_pct / np.sqrt(fit.next_variances)
        variances = np.asarray([
            item.omega + item.alpha * current_pct[asset] ** 2 + item.beta * fit.next_variances[asset]
            for asset, item in enumerate(fit.parameters)
        ])
        return VtGarchFit(fit.parameters, np.vstack((fit.residuals[1:], standardized)), variances, fit.warning_count)
    if isinstance(fit, VtGjrFit):
        return fit.advance(current_pct)
    if isinstance(fit, (RealizedGarchFit, GjrXFit)):
        return fit.advance(current_pct, realized_pct2)
    raise TypeError(type(fit))


def replay(
    model: str, returns: np.ndarray, realized: np.ndarray, dates: list[str],
    portfolios: dict[str, tuple[np.ndarray, str]], lookback: int = LOOKBACK,
    refit_interval: int = REFIT_INTERVAL, simulations: int = SIMULATIONS, levels=LEVELS,
) -> dict:
    """Rolling one-day VaR/ES forecasts. A failed refit keeps the previous fit and is recorded."""
    assets, total = returns.shape
    portfolio_returns = {label: np.exp(returns).T @ w - w.sum() for label, (w, _) in portfolios.items()}
    out = {label: {"actual": [], **{f"var{lv}": [] for lv in levels}, **{f"es{lv}": [] for lv in levels}}
           for label in portfolios}
    variance_forecasts, persistence, failures = [], [], []
    floored = 0
    fit = None
    for offset, index in enumerate(range(lookback, total)):
        if fit is None or offset % refit_interval == 0:
            try:
                fit = _fit(model, returns[:, index - lookback:index], realized[:, index - lookback:index], fit)
                persistence.extend(item.persistence for item in fit.parameters)
            except GarchFitError:
                if fit is None:
                    raise
                failures.append(dates[index])
        variance_forecasts.append(fit.next_variances.copy())
        shim = VtGarchFit((), fit.residuals, fit.next_variances, 0)
        for label, (weights, input_hash) in portfolios.items():
            draws = np.sort(one_day_distribution(
                shim, weights, simulations, deterministic_seed(input_hash, "backtest", offset),
            ))
            out[label]["actual"].append(float(portfolio_returns[label][index]))
            for lv in levels:
                out[label][f"var{lv}"].append(historical_var(draws, lv))
                out[label][f"es{lv}"].append(expected_shortfall(draws, lv))
        realized_today = realized[:, index] * 1e4
        if isinstance(fit, RealizedGarchFit):
            floored += int(sum(realized_today[a] < p.floor for a, p in enumerate(fit.parameters)))
        fit = _advance(fit, returns[:, index] * 100.0, realized_today)
    result = {"var_forecasts": np.asarray(variance_forecasts).T,
              "persistence": np.asarray(persistence),
              "refit_failures": np.asarray(failures),
              "floored_out_of_sample": np.asarray(floored)}
    for label, series in out.items():
        for key, values in series.items():
            result[f"{label}_{key}"] = np.asarray(values)
    return result


# --------------------------------------------------------------------------- evaluation


def paired(difference: np.ndarray, label: str, repetitions: int = REPETITIONS) -> dict:
    """Circular block bootstrap of a mean loss difference (two-sided, centered)."""
    indices = circular_indices(len(difference), repetitions, BLOCK_LENGTH, label)
    observed = float(difference.mean())
    sampled = difference[indices].mean(axis=1)
    p = float((1 + np.count_nonzero(np.abs(sampled - observed) >= abs(observed))) / (repetitions + 1))
    return {"meanDifference": observed, "twoSidedPValue": p,
            "ci90": np.quantile(sampled, [0.05, 0.95]).tolist()}


def holm(p_values: dict[str, float]) -> dict[str, float]:
    ordered = sorted(p_values.items(), key=lambda item: item[1])
    adjusted, running = {}, 0.0
    for rank, (key, p) in enumerate(ordered):
        running = max(running, min(1.0, (len(ordered) - rank) * p))
        adjusted[key] = running
    return adjusted


def compare(results: dict[str, dict], dates: list[str], returns: np.ndarray, portfolios, lookback: int = LOOKBACK,
            levels=LEVELS, repetitions: int = REPETITIONS) -> dict:
    models = list(results)
    base = models[0]
    pairs = [(m, base) for m in models[1:]] + [
        (a, b) for i, a in enumerate(models[1:]) for b in models[i + 2:]
    ]
    test_dates = dates[lookback:]
    years = np.array([day[:4] for day in test_dates])
    summary = {"baseline": base, "models": {m: MODEL_NAMES[m.split("@")[0]] + ("" if "@" not in m else f" [{m.split('@', 1)[1]}]") for m in models}, "fit": {}, "portfolios": {},
               "holmQL": {}, "assetVarianceQLIKE": {}}
    for m, r in results.items():
        summary["fit"][m] = {
            "refitFailuresKeptPrevious": [str(d) for d in r["refit_failures"]],
            "persistenceMedian": float(np.median(r["persistence"])),
            "persistenceP95": float(np.quantile(r["persistence"], 0.95)),
        }
        if m.startswith("yz_rgarch"):
            summary["fit"][m]["flooredRealizedOutOfSample"] = int(r["floored_out_of_sample"])
    for label in portfolios:
        per_level = {}
        for lv in levels:
            q = 1 - lv
            entry: dict = {}
            for m, r in results.items():
                actual, var, es = r[f"{label}_actual"], r[f"{label}_var{lv}"], r[f"{label}_es{lv}"]
                if not np.allclose(actual, results[base][f"{label}_actual"]):
                    raise ValueError("models were replayed on different panels")
                breaches = actual < var
                entry[m] = {
                    "breaches": int(breaches.sum()), "expected": q * breaches.size,
                    "kupiecP": kupiec(breaches, q), "christoffersenP": christoffersen(breaches),
                    "meanQL": float(qloss(actual, var, lv).mean()),
                    "meanFZ0": float(fz0_loss(actual, var, es, lv).mean()),
                    "averageVaR": float(var.mean()), "averageES": float(es.mean()),
                }
            for a, b in pairs:
                A, B = results[a], results[b]
                actual = A[f"{label}_actual"]
                dql = qloss(actual, A[f"{label}_var{lv}"], lv) - qloss(actual, B[f"{label}_var{lv}"], lv)
                dfz = (fz0_loss(actual, A[f"{label}_var{lv}"], A[f"{label}_es{lv}"], lv)
                       - fz0_loss(actual, B[f"{label}_var{lv}"], B[f"{label}_es{lv}"], lv))
                entry[f"{a}-{b}"] = {
                    "deltaQL": paired(dql, f"{label}:{lv}:ql", repetitions),
                    "deltaFZ0": paired(dfz, f"{label}:{lv}:fz", repetitions),
                    "deltaQLByYear": {y: float(dql[years == y].mean()) for y in sorted(set(years))},
                }
            per_level[str(lv)] = entry
        summary["portfolios"][label] = per_level
    for a, b in pairs[: len(models) - 1]:
        key = f"{a}-{b}"
        raw = {f"{label}:{lv}": summary["portfolios"][label][lv][key]["deltaQL"]["twoSidedPValue"]
               for label in summary["portfolios"] for lv in summary["portfolios"][label]}
        summary["holmQL"][key] = holm(raw)
    squared = (returns[:, lookback:] * 100.0) ** 2
    for asset in range(returns.shape[0]):
        row = {}
        for a, b in pairs:
            ha, hb = results[a]["var_forecasts"][asset], results[b]["var_forecasts"][asset]
            diff = (np.log(ha) + squared[asset] / ha) - (np.log(hb) + squared[asset] / hb)
            row[f"{a}-{b}"] = paired(diff, f"{asset}:r2:qlike", repetitions)
        summary["assetVarianceQLIKE"][str(asset)] = row
    return summary


def write_daily(path: Path, results: dict, dates: list[str], label: str, levels=LEVELS) -> None:
    models = list(results)
    header = ["date", "actual"] + [f"{m}_{kind}{lv}" for m in models for lv in levels for kind in ("var", "es")]
    lines = [",".join(header)]
    actual = results[models[0]][f"{label}_actual"]
    for t, day in enumerate(dates):
        cells = [day, f"{actual[t]:.8f}"]
        for m in models:
            for lv in levels:
                cells += [f"{results[m][f'{label}_var{lv}'][t]:.8f}", f"{results[m][f'{label}_es{lv}'][t]:.8f}"]
        lines.append(",".join(cells))
    path.write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed-bundle", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--universe", choices=tuple(UNIVERSES), default="top10")
    parser.add_argument("--finmind-ohlc", type=Path,
                        help="directory of FinMind {ticker}.json responses; replaces bundle open/high/low")
    parser.add_argument("--persistence-cap", type=float,
                        help="research sensitivity only: replace the 0.995 health-gate cap for every model")
    parser.add_argument("--tag", default="", help="cache suffix starting with @, e.g. @yahoo; compare it via --models gjrx@yahoo")
    parser.add_argument("--run", choices=MODELS, help="replay one model and cache it; omit to compare")
    parser.add_argument("--models", default=",".join(MODELS), help="comparison order, baseline first")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.persistence_cap is not None:
        override_persistence_cap(args.persistence_cap)

    universe = UNIVERSES[args.universe]
    tickers = universe["tickers"]
    intraday = None if args.finmind_ohlc is None else load_finmind_intraday(args.finmind_ohlc, tickers)
    dates, returns, realized, info, selection = load_ohlc_panel(
        args.seed_bundle, tickers, data_start=universe["dataStart"], intraday=intraday)
    # top10 keeps the namespace of the published run so its draws are unchanged
    namespace = SEED_NAMESPACE if args.universe == "top10" else f"{SEED_NAMESPACE}:{args.universe}"
    portfolios = {
        "cap": (cap_weights(selection, tickers), f"{namespace}:cap"),
        "equal": (np.full(len(tickers), 1 / len(tickers)), f"{namespace}:equal"),
    }
    if args.run:
        result = replay(args.run, returns, realized, dates, portfolios)
        np.savez(args.output / f"model_{args.run}{args.tag}.npz", **result)
        print(args.run, "done", flush=True)
        return

    models = args.models.split(",")
    results = {}
    for m in models:
        with np.load(args.output / f"model_{m}.npz") as cached:
            results[m] = {key: cached[key] for key in cached.files}
    summary = compare(results, dates, returns, portfolios)
    summary["assetVarianceQLIKE"] = {tickers[int(k)]: v for k, v in summary["assetVarianceQLIKE"].items()}
    test_dates = dates[LOOKBACK:]
    summary["panel"] = {
        "universe": args.universe, "dataStart": universe["dataStart"], "assets": list(tickers), "from": dates[0], "to": dates[-1], "returnSessions": len(dates),
        "testFrom": test_dates[0], "testTo": test_dates[-1], "testSessions": len(test_dates),
        "lookback": LOOKBACK, "refitInterval": REFIT_INTERVAL, "simulations": SIMULATIONS,
        "bootstrap": {"repetitions": REPETITIONS, "blockLength": BLOCK_LENGTH},
        "weights": {label: w.tolist() for label, (w, _) in portfolios.items()}, **info,
    }
    for label in portfolios:
        write_daily(args.output / f"daily_{label}.csv", results, test_dates, label)
    (args.output / "variance_model_comparison_summary.json").write_text(
        json.dumps(summary, indent=1, ensure_ascii=False) + "\n"
    )
    print("compare done", flush=True)


if __name__ == "__main__":
    main()

"""Research challenger: log-linear Realized GARCH(1,1)-t on a daily Yang-Zhang measure.

Hansen, Huang & Shek (2012), percentage units:

    r_t     = sqrt(h_t) z_t,  z_t ~ standardized Student-t(nu)
    log h_t = omega + beta log h_{t-1} + gamma log x_{t-1}
    log x_t = xi + phi log h_t + tau1 z_t + tau2 (z_t^2 - 1) + u_t,  u_t ~ N(0, sigma_u^2)

Persistence is beta + phi * gamma, held below production's 0.995 gate.
Parameters maximize the joint (return + measurement) likelihood.

The realized measure x_t is the one-day Yang-Zhang variance

    x_t = o_t^2 + k c_t^2 + (1 - k) RS_t,   k = 0.34 / (1.34 + (n + 1) / (n - 1))

with o = ln(O_t / C_{t-1}), c = ln(C_t / O_t) and the Rogers-Satchell term
RS = u (u - c) + d (d - c), u = ln(H/O), d = ln(L/O). n is the fitting window.
Daily OHLC is far noisier than intraday realized variance, and limit-locked
sessions (O = H = L = C) carry only the overnight term, so x_t can be near
zero. Values below FLOOR_FRACTION x the window's positive median are floored
before taking logs; the floor is fixed per refit and reused while filtering.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize
from scipy.signal import lfilter
from scipy.special import gammaln

from ..garch import MAX_HEALTHY_PERSISTENCE, MIN_STUDENT_NU, GarchFitError

MODEL_NAME = "Realized GARCH-t (Yang-Zhang) + Joint-Vector FHS"
FLOOR_FRACTION = 0.1
DEFAULT_START = np.array([0.05, 0.55, 0.40, -0.2, 1.0, -0.05, 0.08, math.log(0.4), 8.0])
BOUNDS = (
    (-5, 5), (0, 0.999), (0, 1.5), (-10, 10), (0.05, 3), (-2, 2), (-2, 2),
    (math.log(0.01), math.log(5)), (MIN_STUDENT_NU + 1e-6, 500),
)


def yang_zhang_k(window: int) -> float:
    if window < 2:
        raise ValueError("Yang-Zhang window must be at least two observations")
    return 0.34 / (1.34 + (window + 1) / (window - 1))


def yang_zhang_daily(
    open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray,
    previous_close: np.ndarray, k: float,
) -> np.ndarray:
    """One-day Yang-Zhang variance in squared log-return units."""
    overnight = np.log(open_ / previous_close)
    up = np.log(high / open_)
    down = np.log(low / open_)
    intraday = np.log(close / open_)
    rogers_satchell = up * (up - intraday) + down * (down - intraday)
    return overnight**2 + k * intraday**2 + (1 - k) * rogers_satchell


@dataclass(frozen=True)
class RealizedGarchParameters:
    omega: float
    beta: float
    gamma: float
    xi: float
    phi: float
    tau1: float
    tau2: float
    sigma_u: float
    nu: float
    floor: float

    @property
    def persistence(self) -> float:
        return self.beta + self.phi * self.gamma

    def next_variance(self, variance: float, realized: float) -> float:
        return math.exp(
            self.omega + self.beta * math.log(variance)
            + self.gamma * math.log(max(realized, self.floor))
        )


@dataclass(frozen=True)
class RealizedGarchFit:
    parameters: tuple[RealizedGarchParameters, ...]
    residuals: np.ndarray  # (T, assets)
    next_variances: np.ndarray  # (assets,)
    thetas: tuple[np.ndarray, ...]  # raw optimizer vectors, used as warm starts

    def advance(self, percent_returns: np.ndarray, realized_pct2: np.ndarray) -> "RealizedGarchFit":
        standardized = percent_returns / np.sqrt(self.next_variances)
        variances = np.array([
            item.next_variance(float(self.next_variances[asset]), float(realized_pct2[asset]))
            for asset, item in enumerate(self.parameters)
        ])
        return RealizedGarchFit(
            self.parameters, np.vstack((self.residuals[1:], standardized)), variances, self.thetas,
        )


def log_variance_path(theta: np.ndarray, log_realized: np.ndarray, initial: float) -> np.ndarray:
    omega, beta, gamma = theta[0], theta[1], theta[2]
    path = np.empty_like(log_realized)
    path[0] = initial
    path[1:] = lfilter(
        [1.0], [1.0, -beta], omega + gamma * log_realized[:-1], zi=[beta * initial],
    )[0]
    return path


def negative_log_likelihood(
    theta: np.ndarray, returns: np.ndarray, log_realized: np.ndarray, initial: float,
) -> float:
    omega, beta, gamma, xi, phi, tau1, tau2, log_sigma_u, nu = theta
    if nu <= MIN_STUDENT_NU or beta + phi * gamma >= MAX_HEALTHY_PERSISTENCE:
        return 1e100
    log_h = log_variance_path(theta, log_realized, initial)
    if not np.all(np.isfinite(log_h)) or np.max(np.abs(log_h)) > 50:
        return 1e100
    z = returns * np.exp(-0.5 * log_h)
    constant = gammaln((nu + 1) / 2) - gammaln(nu / 2) - 0.5 * np.log(np.pi * (nu - 2))
    return_part = constant - 0.5 * log_h - 0.5 * (nu + 1) * np.log1p(z * z / (nu - 2))
    measurement_error = log_realized - xi - phi * log_h - tau1 * z - tau2 * (z * z - 1)
    measurement_part = -0.5 * (
        math.log(2 * math.pi) + 2 * log_sigma_u
        + measurement_error**2 / math.exp(2 * log_sigma_u)
    )
    total = float(np.sum(return_part) + np.sum(measurement_part))
    return -total if math.isfinite(total) else 1e100


def fit_asset(
    returns_pct: np.ndarray, realized_pct2: np.ndarray, warm_start: np.ndarray | None = None,
) -> tuple[RealizedGarchParameters, np.ndarray, float, np.ndarray]:
    """Fit one asset. Tries the warm start (previous refit) first, then a default,
    and keeps the higher likelihood of the successful candidates."""
    if returns_pct.shape != realized_pct2.shape or returns_pct.size < 10:
        raise GarchFitError("returns and realized measures must align with at least ten points")
    positive = realized_pct2[realized_pct2 > 0]
    if positive.size < 10:
        raise GarchFitError("too few positive realized measures")
    floor = FLOOR_FRACTION * float(np.median(positive))
    log_realized = np.log(np.maximum(realized_pct2, floor))
    initial = math.log(float(np.var(returns_pct, ddof=1)))
    default = DEFAULT_START.copy()
    default[3] = float(np.mean(log_realized) - initial)
    starts = [default] if warm_start is None else [np.asarray(warm_start, dtype=float).copy(), default]
    lower = np.array([bound[0] + 1e-6 for bound in BOUNDS])
    upper = np.array([bound[1] - 1e-6 for bound in BOUNDS])
    best = None
    for start in starts:
        result = minimize(
            negative_log_likelihood, np.clip(start, lower, upper),
            args=(returns_pct, log_realized, initial), method="SLSQP", bounds=BOUNDS,
            constraints=({"type": "ineq",
                          "fun": lambda t: MAX_HEALTHY_PERSISTENCE - 1e-6 - t[1] - t[4] * t[2]},),
            options={"maxiter": 500, "ftol": 1e-9},
        )
        if (result.success and np.isfinite(result.fun) and result.fun < 1e99
                and (best is None or result.fun < best.fun)):
            best = result
    if best is None:
        raise GarchFitError("realized GARCH optimization failed")
    theta = best.x
    parameters = RealizedGarchParameters(
        *map(float, theta[:7]), math.exp(float(theta[7])), float(theta[8]), floor,
    )
    if parameters.persistence >= MAX_HEALTHY_PERSISTENCE or parameters.nu <= MIN_STUDENT_NU:
        raise GarchFitError("fitted realized GARCH parameters failed the health gate")
    log_h = log_variance_path(theta, log_realized, initial)
    residuals = returns_pct * np.exp(-0.5 * log_h)
    next_variance = math.exp(parameters.omega + parameters.beta * log_h[-1] + parameters.gamma * log_realized[-1])
    if np.any(~np.isfinite(residuals)) or not math.isfinite(next_variance) or next_variance <= 0:
        raise GarchFitError("realized GARCH filter produced invalid values")
    return parameters, residuals, float(next_variance), theta


def fit_realized_garch(
    return_matrix: np.ndarray, realized_matrix: np.ndarray, previous: RealizedGarchFit | None = None,
) -> RealizedGarchFit:
    """Fit assets x observations log returns with matching realized variances (log units squared)."""
    returns = np.asarray(return_matrix, dtype=np.float64)
    realized = np.asarray(realized_matrix, dtype=np.float64)
    if returns.ndim != 2 or returns.shape != realized.shape:
        raise GarchFitError("return and realized matrices must be assets by observations")
    fitted = [
        fit_asset(returns[asset] * 100.0, realized[asset] * 1e4,
                  None if previous is None else previous.thetas[asset])
        for asset in range(returns.shape[0])
    ]
    return RealizedGarchFit(
        tuple(item[0] for item in fitted),
        np.column_stack([item[1] for item in fitted]),
        np.asarray([item[2] for item in fitted], dtype=np.float64),
        tuple(item[3] for item in fitted),
    )

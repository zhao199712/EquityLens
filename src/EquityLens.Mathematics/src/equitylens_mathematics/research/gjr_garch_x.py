"""Research challenger: variance-targeted GJR-GARCH-X(1,1)-t with a Yang-Zhang regressor.

Adds the previous day's realized measure to VT-GJR (`vt_gjr.py`):

    sigma2_t = omega + (alpha + gamma 1[r_{t-1} < 0]) r_{t-1}^2 + beta sigma2_{t-1} + delta x_{t-1}

x_t is the one-day Yang-Zhang variance (`realized_garch.yang_zhang_daily`) in
percent^2 units, so a limit-locked session simply contributes a small x and no
floor is needed. Variance targeting matches the window's sample variance:

    omega = target (1 - alpha - gamma / 2 - beta) - delta mean(x)

and persistence is alpha + gamma / 2 + beta + delta kappa, kappa = mean(x) / target,
held below production's 0.995 gate. With delta = 0 the model is VT-GJR exactly.
Starting values follow production: an `arch` GJR preliminary fit (with a small
delta and a matching beta reduction), then a fixed fallback; first success wins.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass

import numpy as np
from arch import arch_model
from scipy.optimize import minimize
from scipy.signal import lfilter
from scipy.special import gammaln

from ..garch import MAX_HEALTHY_PERSISTENCE, MIN_STUDENT_NU, GarchFitError

MODEL_NAME = "VT-GJR-GARCH-X-t (Yang-Zhang) + Joint-Vector FHS"
INITIAL_DELTA = 0.05


@dataclass(frozen=True)
class GjrXParameters:
    omega: float
    alpha: float
    gamma: float
    beta: float
    delta: float
    nu: float
    kappa: float

    @property
    def persistence(self) -> float:
        return self.alpha + self.gamma / 2 + self.beta + self.delta * self.kappa

    def next_variance(self, percent_return: float, variance: float, realized_pct2: float) -> float:
        leverage = self.gamma if percent_return < 0 else 0.0
        return (self.omega + (self.alpha + leverage) * percent_return**2
                + self.beta * variance + self.delta * realized_pct2)


@dataclass(frozen=True)
class GjrXFit:
    parameters: tuple[GjrXParameters, ...]
    residuals: np.ndarray
    next_variances: np.ndarray

    def advance(self, percent_returns: np.ndarray, realized_pct2: np.ndarray) -> "GjrXFit":
        standardized = percent_returns / np.sqrt(self.next_variances)
        variances = np.array([
            item.next_variance(float(percent_returns[a]), float(self.next_variances[a]), float(realized_pct2[a]))
            for a, item in enumerate(self.parameters)
        ])
        return GjrXFit(self.parameters, np.vstack((self.residuals[1:], standardized)), variances)


def variance_path(values, realized, alpha, gamma, beta, delta, target) -> tuple[np.ndarray, float]:
    omega = target * (1.0 - alpha - gamma / 2 - beta) - delta * float(np.mean(realized))
    previous = values[:-1]
    shocks = omega + (alpha + gamma * (previous < 0)) * previous**2 + delta * realized[:-1]
    path = np.empty_like(values)
    path[0] = target
    path[1:] = lfilter([1.0], [1.0, -beta], shocks, zi=[beta * target])[0]
    return path, omega


def fit_asset(values: np.ndarray, realized: np.ndarray) -> tuple[GjrXParameters, np.ndarray, float]:
    if values.ndim != 1 or values.size < 10 or values.shape != realized.shape:
        raise GarchFitError("returns and realized measures must align with at least ten points")
    if np.any(~np.isfinite(values)) or np.any(~np.isfinite(realized)) or np.any(realized < 0):
        raise GarchFitError("returns and realized measures must be finite and non-negative")
    target = float(np.var(values, ddof=1))
    if not math.isfinite(target) or target <= 0:
        raise GarchFitError("asset return variance must be positive")
    kappa = float(np.mean(realized)) / target
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        preliminary = arch_model(
            values, mean="Zero", vol="GARCH", p=1, o=1, q=1, dist="StudentsT", rescale=False,
        ).fit(disp="off", show_warning=False, options={"maxiter": 500})
    alpha0, gamma0, beta0, nu0 = (
        float(preliminary.params[key]) for key in ("alpha[1]", "gamma[1]", "beta[1]", "nu")
    )
    delta0 = INITIAL_DELTA
    beta0 = max(0.0, beta0 - delta0 * kappa)
    total = alpha0 + gamma0 / 2 + beta0 + delta0 * kappa
    if total >= 0.98:
        scale = 0.98 / total
        alpha0, gamma0, beta0, delta0 = alpha0 * scale, gamma0 * scale, beta0 * scale, delta0 * scale

    def objective(candidate: np.ndarray) -> float:
        alpha, gamma, beta, delta, nu = map(float, candidate)
        if nu <= MIN_STUDENT_NU:
            return 1e100
        variance, omega = variance_path(values, realized, alpha, gamma, beta, delta, target)
        if omega <= 0 or np.any(~np.isfinite(variance)) or np.any(variance <= 0):
            return 1e100
        constant = gammaln((nu + 1) / 2) - gammaln(nu / 2) - 0.5 * np.log(np.pi * (nu - 2))
        return float(-np.sum(
            constant - 0.5 * np.log(variance)
            - 0.5 * (nu + 1) * np.log1p(values**2 / variance / (nu - 2))
        ))

    selected = None
    starts = (
        np.asarray([alpha0, gamma0, beta0, delta0, max(nu0, MIN_STUDENT_NU + 0.01)]),
        np.asarray([0.02, 0.05, 0.80, 0.10 / max(kappa, 1e-6) * 0.5, 8.0]),
    )
    for start in starts:
        candidate = minimize(
            objective, start, method="SLSQP",
            bounds=((0, .994), (0, .994), (0, .994), (0, 2.0), (MIN_STUDENT_NU + 1e-6, 500)),
            constraints=(
                {"type": "ineq",
                 "fun": lambda c: MAX_HEALTHY_PERSISTENCE - 1e-6 - c[0] - c[1] / 2 - c[2] - c[3] * kappa},
                {"type": "ineq", "fun": lambda c: c[0] + c[1]},
            ),
            options={"maxiter": 500, "ftol": 1e-9, "disp": False},
        )
        if candidate.success and np.isfinite(candidate.fun) and candidate.fun < 1e99:
            selected = candidate
            break
    if selected is None:
        raise GarchFitError("variance-targeted GJR-X optimization failed")

    alpha, gamma, beta, delta, nu = map(float, selected.x)
    variance, omega = variance_path(values, realized, alpha, gamma, beta, delta, target)
    parameters = GjrXParameters(float(omega), alpha, gamma, beta, delta, nu, kappa)
    next_variance = parameters.next_variance(float(values[-1]), float(variance[-1]), float(realized[-1]))
    if (
        omega <= 0 or parameters.persistence >= MAX_HEALTHY_PERSISTENCE
        or nu <= MIN_STUDENT_NU or not math.isfinite(next_variance) or next_variance <= 0
    ):
        raise GarchFitError("fitted GJR-X parameters failed the health gate")
    residuals = values / np.sqrt(variance)
    if np.any(~np.isfinite(residuals)):
        raise GarchFitError("filtered residuals are non-finite")
    return parameters, residuals, float(next_variance)


def fit_gjr_garch_x(return_matrix: np.ndarray, realized_matrix: np.ndarray) -> GjrXFit:
    """Assets x observations log returns and matching Yang-Zhang variances (log units squared)."""
    returns = np.asarray(return_matrix, dtype=np.float64)
    realized = np.asarray(realized_matrix, dtype=np.float64)
    if returns.ndim != 2 or returns.shape != realized.shape:
        raise GarchFitError("return and realized matrices must be assets by observations")
    fitted = [fit_asset(returns[a] * 100.0, realized[a] * 1e4) for a in range(returns.shape[0])]
    return GjrXFit(
        tuple(item[0] for item in fitted),
        np.column_stack([item[1] for item in fitted]),
        np.asarray([item[2] for item in fitted], dtype=np.float64),
    )

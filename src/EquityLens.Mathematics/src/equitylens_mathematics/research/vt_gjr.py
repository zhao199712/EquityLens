"""Research challenger: variance-targeted GJR-GARCH(1,1)-t marginals.

Mirrors production `garch._fit_asset` (variance targeting, standardized
Student-t, persistence health gate 0.995, an `arch` preliminary start plus a
fixed fallback start, first successful start wins) and only adds the
leverage term:

    sigma2_t = omega + (alpha + gamma 1[r_{t-1} < 0]) r_{t-1}^2 + beta sigma2_{t-1}
    omega    = target (1 - alpha - gamma / 2 - beta)

`gamma / 2` is exact for a symmetric innovation density, so persistence is
alpha + gamma / 2 + beta. Units are percentage returns, like production.
The result exposes `residuals` and `next_variances` so production's
joint-vector FHS sampler can be reused unchanged.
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

MODEL_NAME = "VT-GJR-GARCH-t + Joint-Vector FHS"


@dataclass(frozen=True)
class VtGjrParameters:
    omega: float
    alpha: float
    gamma: float
    beta: float
    nu: float

    @property
    def persistence(self) -> float:
        return self.alpha + self.gamma / 2 + self.beta

    def next_variance(self, percent_return: float, variance: float) -> float:
        leverage = self.gamma if percent_return < 0 else 0.0
        return self.omega + (self.alpha + leverage) * percent_return**2 + self.beta * variance


@dataclass(frozen=True)
class VtGjrFit:
    parameters: tuple[VtGjrParameters, ...]
    residuals: np.ndarray  # (T, assets)
    next_variances: np.ndarray  # (assets,)

    def advance(self, percent_returns: np.ndarray) -> "VtGjrFit":
        """Filter one new day with fixed parameters (production refit cadence)."""
        standardized = percent_returns / np.sqrt(self.next_variances)
        variances = np.array([
            item.next_variance(float(percent_returns[asset]), float(self.next_variances[asset]))
            for asset, item in enumerate(self.parameters)
        ])
        return VtGjrFit(self.parameters, np.vstack((self.residuals[1:], standardized)), variances)


def variance_path(values: np.ndarray, alpha: float, gamma: float, beta: float, target: float) -> np.ndarray:
    omega = target * (1.0 - alpha - gamma / 2 - beta)
    previous = values[:-1]
    shocks = omega + (alpha + gamma * (previous < 0)) * previous**2
    path = np.empty_like(values)
    path[0] = target
    path[1:] = lfilter([1.0], [1.0, -beta], shocks, zi=[beta * target])[0]
    return path


def fit_asset(values: np.ndarray) -> tuple[VtGjrParameters, np.ndarray, float]:
    if values.ndim != 1 or values.size < 10 or np.any(~np.isfinite(values)):
        raise GarchFitError("asset history must contain at least ten finite returns")
    target = float(np.var(values, ddof=1))
    if not math.isfinite(target) or target <= 0:
        raise GarchFitError("asset return variance must be positive")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        preliminary = arch_model(
            values, mean="Zero", vol="GARCH", p=1, o=1, q=1, dist="StudentsT", rescale=False,
        ).fit(disp="off", show_warning=False, options={"maxiter": 500})
    alpha0, gamma0, beta0, nu0 = (
        float(preliminary.params[key]) for key in ("alpha[1]", "gamma[1]", "beta[1]", "nu")
    )
    if alpha0 + gamma0 / 2 + beta0 >= 0.98:
        scale = 0.98 / (alpha0 + gamma0 / 2 + beta0)
        alpha0, gamma0, beta0 = alpha0 * scale, gamma0 * scale, beta0 * scale

    def objective(candidate: np.ndarray) -> float:
        alpha, gamma, beta, nu = map(float, candidate)
        omega = target * (1.0 - alpha - gamma / 2 - beta)
        if omega <= 0 or nu <= MIN_STUDENT_NU:
            return 1e100
        variance = variance_path(values, alpha, gamma, beta, target)
        if np.any(~np.isfinite(variance)) or np.any(variance <= 0):
            return 1e100
        constant = gammaln((nu + 1) / 2) - gammaln(nu / 2) - 0.5 * np.log(np.pi * (nu - 2))
        return float(-np.sum(
            constant - 0.5 * np.log(variance)
            - 0.5 * (nu + 1) * np.log1p(values**2 / variance / (nu - 2))
        ))

    selected = None
    starts = (
        np.asarray([alpha0, gamma0, beta0, max(nu0, MIN_STUDENT_NU + 0.01)]),
        np.asarray([0.03, 0.06, 0.90, 8.0]),
    )
    for start in starts:
        candidate = minimize(
            objective, start, method="SLSQP",
            bounds=((0, .994), (0, .994), (0, .994), (MIN_STUDENT_NU + 1e-6, 500)),
            constraints=(
                {"type": "ineq",
                 "fun": lambda c: MAX_HEALTHY_PERSISTENCE - 1e-6 - c[0] - c[1] / 2 - c[2]},
                {"type": "ineq", "fun": lambda c: c[0] + c[1]},
            ),
            options={"maxiter": 500, "ftol": 1e-9, "disp": False},
        )
        if candidate.success and np.isfinite(candidate.fun) and candidate.fun < 1e99:
            selected = candidate
            break
    if selected is None:
        raise GarchFitError("variance-targeted GJR optimization failed")

    alpha, gamma, beta, nu = map(float, selected.x)
    omega = float(target * (1.0 - alpha - gamma / 2 - beta))
    parameters = VtGjrParameters(omega, alpha, gamma, beta, nu)
    variance = variance_path(values, alpha, gamma, beta, target)
    next_variance = parameters.next_variance(float(values[-1]), float(variance[-1]))
    if (
        omega <= 0 or parameters.persistence >= MAX_HEALTHY_PERSISTENCE
        or nu <= MIN_STUDENT_NU or not math.isfinite(next_variance) or next_variance <= 0
    ):
        raise GarchFitError("fitted GJR parameters failed the health gate")
    residuals = values / np.sqrt(variance)
    if np.any(~np.isfinite(residuals)):
        raise GarchFitError("filtered residuals are non-finite")
    return parameters, residuals, float(next_variance)


def fit_vt_gjr(return_matrix: np.ndarray) -> VtGjrFit:
    """Fit one VT-GJR-t marginal per row of an assets x observations log-return matrix."""
    matrix = np.asarray(return_matrix, dtype=np.float64)
    if matrix.ndim != 2 or matrix.shape[1] < 10:
        raise GarchFitError("return matrix must be assets by observations")
    fitted = [fit_asset(asset * 100.0) for asset in matrix]
    return VtGjrFit(
        tuple(item[0] for item in fitted),
        np.column_stack([item[1] for item in fitted]),
        np.asarray([item[2] for item in fitted], dtype=np.float64),
    )

"""Model-agnostic region fitting for mass spectra.

Layers
------
1. Generic engine  : Peak / Region / Fitter  (works with ANY lmfit model)
2. Model "recipes" : small factories (e.g. c60_peak) that bundle a lineshape,
                     its bounds and any model-specific initial guesses.

Only ONE place touches your MassSpec API: `default_fit` (and `amp_at`).
Adapt those two if your attribute / method names differ.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from functools import cache

import numpy as np
from lmfit import Model, Parameters

_trapz = getattr(np, "trapezoid", None) or np.trapz  # NumPy 2 / 1 compatible


# --------------------------------------------------------------------------
# Adapters to your MassSpec (the only spectrum-specific code)
# --------------------------------------------------------------------------
def default_fit(spectrum, model, window, params):
    """Return an lmfit ModelResult. Adapt if MassSpec.fit has another signature."""
    return spectrum.fit(model, window, params)


def amp_at(spectrum, mass):
    """Signal at the data point closest to `mass`."""
    return spectrum.voltage[np.argmin(np.abs(spectrum.mass - mass))]


# --------------------------------------------------------------------------
# Generic description of what to fit
# --------------------------------------------------------------------------
@dataclass
class Peak:
    prefix: str                                   # unique, e.g. "C60_"
    model: Callable                               # lineshape func, or lmfit Model subclass
    center: float                                 # expected position
    center_tol: float = 0.5                       # allowed drift (+/-)
    center_param: str = "center"                  # name of the position parameter
    init: Mapping[str, float] = field(default_factory=dict)
    bounds: Mapping[str, tuple] = field(default_factory=dict)   # None = unbounded
    fixed: Sequence[str] = ()                     # parameters held constant
    expr: Mapping[str, str] = field(default_factory=dict)   # name -> lmfit expression
    setup: Callable | None = None                 # hook(spectrum, peak, params)

    def make_model(self) -> Model:
        if isinstance(self.model, type) and issubclass(self.model, Model):
            return self.model(prefix=self.prefix)
        return Model(self.model, prefix=self.prefix)


@dataclass
class Region:
    name: str
    peaks: list[Peak]
    pad: float = 6.0
    window: tuple[float, float] | None = None     # overrides pad if given
    share: Sequence[str] = ()                     # params tied to first peak
    tolerance: float | None = None                # None = exact tie, else +/- fraction
    extra: Mapping[str, dict] = field(default_factory=dict)  # free params, e.g. {"f": {"value": 0}}
    int_pad: float = 0.0                          # integrate this far beyond the fit window

    def limits(self):
        if self.window:
            return self.window
        return (min(p.center for p in self.peaks) - self.pad,
                max(p.center for p in self.peaks) + self.pad)


# --------------------------------------------------------------------------
# Build the lmfit model for one region
# --------------------------------------------------------------------------
def _inf(v, sign):
    return sign * np.inf if v is None else v


def build(spectrum, region: Region):
    model, params = None, Parameters()
    for pk in region.peaks:
        m = pk.make_model()
        p = m.make_params()
        pre = pk.prefix

        for name, (lo, hi) in pk.bounds.items():
            p[pre + name].set(min=_inf(lo, -1), max=_inf(hi, +1))
        for name, val in pk.init.items():
            p[pre + name].set(value=val)
        p[pre + pk.center_param].set(value=pk.center,
                                     min=pk.center - pk.center_tol,
                                     max=pk.center + pk.center_tol)
        for name in pk.fixed:
            p[pre + name].set(vary=False)
        if pk.setup:
            pk.setup(spectrum, pk, p)

        model = m if model is None else model + m
        params.update(p)

    # extra (non-peak) parameters, then per-peak expressions that may use them
    for name, kw in region.extra.items():
        params.add(name, **kw)
    for pk in region.peaks:
        for name, e in pk.expr.items():
            params[pk.prefix + name].set(expr=e)

    ref = region.peaks[0].prefix
    for pk in region.peaks[1:]:
        for name in region.share:
            tgt = f"{pk.prefix}{name}"
            if region.tolerance is None:
                params[tgt].set(expr=f"{ref}{name}")
            else:
                scale = f"{tgt}_scale"
                params.add(scale, value=1.0,
                           min=1 - region.tolerance, max=1 + region.tolerance)
                params[tgt].set(expr=f"{ref}{name} * {scale}")
    return model, params


# --------------------------------------------------------------------------
# Integration with covariance-based error propagation (works for any model)
# --------------------------------------------------------------------------
def integrate_components(result, window, n=2000):
    """{component_key: (area, sigma)}; sigma = sqrt(J C J^T)."""
    xname = result.model.independent_vars[0]
    x = np.linspace(*window, n)
    p = result.params.copy()
    names = result.var_names
    best = np.array([result.params[v].value for v in names])

    def areas(vals):
        for v, val in zip(names, vals):
            p[v].value = val
        comps = result.model.eval_components(params=p, **{xname: x})
        return {k: _trapz(np.broadcast_to(y, x.shape), x) for k, y in comps.items()}

    a0 = areas(best)
    keys = list(a0)
    if result.covar is None:
        return {k: (a0[k], np.nan) for k in keys}

    J = np.empty((len(keys), len(best)))
    for j, val in enumerate(best):
        h = max(abs(val) * 1e-4, 1e-8)
        up, dn = best.copy(), best.copy()
        up[j] += h
        dn[j] -= h
        a_up, a_dn = areas(up), areas(dn)
        J[:, j] = [(a_up[k] - a_dn[k]) / (2 * h) for k in keys]

    var = np.einsum("ij,jk,ik->i", J, result.covar, J)
    return {k: (a0[k], float(np.sqrt(max(v, 0.0)))) for k, v in zip(keys, var)}


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------
@dataclass
class RegionResult:
    region: Region
    window: tuple
    fit: object                                   # lmfit ModelResult
    areas: dict                                   # prefix -> (area, sigma)


@dataclass
class FitResults:
    regions: dict[str, RegionResult]

    @property
    def areas(self):
        return {k: v for r in self.regions.values() for k, v in r.areas.items()}

    def as_array(self, keys=None):
        """2 x N array [areas; errors], same layout as the old RegionFitter."""
        a = self.areas
        keys = keys or list(a)
        return np.array([[a[k][0] for k in keys], [a[k][1] for k in keys]])


def _stable(o):
    """Deterministic, address-free description (for cache tags)."""
    if is_dataclass(o) and not isinstance(o, type):
        return (type(o).__name__, {f.name: _stable(getattr(o, f.name)) for f in fields(o)})
    if isinstance(o, Mapping):
        return {k: _stable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_stable(v) for v in o]
    if callable(o) and hasattr(o, "__qualname__"):
        return f"{o.__module__}.{o.__qualname__}"
    return o


class Fitter:
    """Fit all regions. Calling it on a spectrum returns a 2 x N array
    [areas; errors] (columns ordered like `self.keys`), so it is a drop-in
    for the old RegionFitter. Use `.fit(spectrum)` for the full results.

    `regions` is either {name: [Peak, ...]} (uses `pad` and `share` for every
    region, like the old RegionFitter) or a list of Region objects.
    """

    def __init__(self, regions, pad=6.0, share=("width", "a", "b"),
                 fit_fn=default_fit, n_int=2000):
        if isinstance(regions, Mapping):
            regions = [Region(name, list(peaks), pad=pad, share=share)
                       for name, peaks in regions.items()]
        self.regions = list(regions)
        self.pad = pad
        self.fit_fn = fit_fn
        self.n_int = n_int
        self.keys = [pk.prefix for r in self.regions for pk in r.peaks]

    @property
    def tag(self) -> str:
        """Changes with the settings; identical between runs (no memory addresses)."""
        return repr(_stable((self.regions, self.fit_fn, self.n_int)))

    def fit(self, spectrum) -> FitResults:
        out = {}
        for r in self.regions:
            win = r.limits()
            model, params = build(spectrum, r)
            res = self.fit_fn(spectrum, model, win, params)
            iwin = (win[0] - r.int_pad, win[1] + r.int_pad)
            out[r.name] = RegionResult(r, win, res,
                                       integrate_components(res, iwin, self.n_int))
        return FitResults(out)

    def __call__(self, spectrum) -> np.ndarray:
        return self.fit(spectrum).as_array(self.keys)


RegionFitter = Fitter   # backwards-compatible name


# --------------------------------------------------------------------------
# Recipe: C60 with 13C satellites (all the C60-specific knowledge lives here)
# --------------------------------------------------------------------------
PC13 = 0.011


@cache
def a_max(b=1.0, eps=1e-3):
    """Largest `a` whose low-side plateau stays below eps of the peak height."""
    from scipy.optimize import brentq
    w = lambda a: b * (0.7 + 0.3 / (a + 0.01))
    return brentq(lambda a: w(a) * np.exp(-1 / a**2) - eps, 0.05, 3.0)


@dataclass(frozen=True)
class IsotopeInit:
    """Initial isotope heights from the binomial 13C distribution.
    A dataclass (not a closure) so it pickles and has a stable repr."""
    isotopes: bool = True
    n_iso: int = 4
    n_atoms: int = 60
    p13: float = PC13

    def __call__(self, spectrum, pk, params):
        from scipy.stats import binom
        amp = amp_at(spectrum, pk.center)
        for n in range(self.n_iso):
            frac = binom.pmf(n, self.n_atoms, self.p13) if self.isotopes else float(n == 0)
            params[f"{pk.prefix}h{n}"].set(value=amp * frac, min=0)


def c60_peak(prefix, mass, *, isotopes=True, width=2.0, shape=(0.5, 0.5), tol=0.5):
    from fcs_data.lineshapes import c60
    return Peak(
        prefix=prefix, model=c60, center=mass, center_tol=tol,
        init={"width": width, "a": shape[0], "b": shape[1]},
        bounds={"width": (0.1, None), "a": (0.0, a_max()), "b": (0.0, 1.0)},
        setup=IsotopeInit(isotopes),
    )
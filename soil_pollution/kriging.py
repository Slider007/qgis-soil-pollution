"""Кригинг на numpy: вариограмма, обычный кригинг, внешний дрейф, регрессионный кригинг, кросс-валидация.

Только numpy (в QGIS 3.40 — 1.20, в QGIS 4 — 2.x): без np.float/np.NaN, без workers=, scipy не нужен.
Координаты сдвигаются к среднему, факторы приводятся к z-оценкам.
"""
import numpy as np

# форма вариограммы на единичном радиусе: r = h / a (a — практический радиус)
SHAPES = {
    "sph": lambda r: 1.5 * np.minimum(r, 1.0) - 0.5 * np.minimum(r, 1.0) ** 3,
    "exp": lambda r: 1.0 - np.exp(-3.0 * r),
    "gau": lambda r: 1.0 - np.exp(-3.0 * r * r),
}
GAU_NUGGET = 1e-2   # нижний предел наггета гауссовой модели, доля порога


def gamma(model, h, nugget, sill, rng):
    """γ(h) = наггет + (порог − наггет)·форма(h / радиус); γ(0) = 0."""
    h = np.asarray(h, dtype=float)
    g = nugget + (sill - nugget) * SHAPES[model](h / rng)
    return np.where(h > 0, g, 0.0)


def empirical_variogram(xy, z, n_lags=15):
    """Расстояния классов, γ и число пар; пары через triu_indices, при n > 3000 — подвыборка (seed 0)."""
    xy = np.asarray(xy, dtype=float)
    z = np.asarray(z, dtype=float)
    if len(z) > 3000:
        pick = np.sort(np.random.RandomState(0).choice(len(z), 3000, replace=False))
        xy, z = xy[pick], z[pick]
    i, j = np.triu_indices(len(z), 1)
    d = np.hypot(xy[i, 0] - xy[j, 0], xy[i, 1] - xy[j, 1])
    sq = 0.5 * (z[i] - z[j]) ** 2
    limit = d.max() / 2.0
    keep = d <= limit
    d, sq = d[keep], sq[keep]
    cls = np.minimum((d / limit * n_lags).astype(int), n_lags - 1)
    cnt = np.bincount(cls, minlength=n_lags)
    h = np.bincount(cls, weights=d, minlength=n_lags)
    g = np.bincount(cls, weights=sq, minlength=n_lags)
    ok = cnt >= 10
    return h[ok] / cnt[ok], g[ok] / cnt[ok], cnt[ok]


def _fit_one(model, h, g, n, rng):
    """Наггет и порог линейным МНК с весами √N при заданном радиусе.

    Наггет не меньше пола: 0 — у сферической и экспоненциальной, GAU_NUGGET·порог — у гауссовой
    (без пола гауссова модель даёт вырожденную систему кригинга и выбросы в разы). Нарушен пол — подбор
    повторяется на границе: γ ≈ порог·(пол + (1 − пол)·форма).
    """
    w = np.sqrt(n)
    s = SHAPES[model](h / rng)
    f = GAU_NUGGET if model == "gau" else 0.0
    a = np.column_stack([np.ones_like(s), s]) * w[:, None]
    (c0, c), *_ = np.linalg.lstsq(a, g * w, rcond=None)
    c = max(float(c), 0.0)
    if c0 < f * (c0 + c):
        t = f + (1.0 - f) * s
        den = float(np.sum((w * t) ** 2))
        sill = max(float(np.sum(w * t * w * g)) / den, 0.0) if den > 0 else 0.0
        c0, c = f * sill, (1.0 - f) * sill
    sse = float(np.sum(n * (g - c0 - c * s) ** 2))
    return float(c0), c, sse


def fit_variogram(h, g, n, model="auto", fixed=None):
    """Подбор вариограммы: радиус перебором (50 значений от первого шага до 2·max), наггет и порог — МНК.

    fixed = (наггет, порог, радиус) — ручные параметры (порог — полный, наггет + частичный).
    Возвращает {model, nugget, sill, range}; sill = 0 — у поля нет пространственной структуры.
    """
    if fixed is not None:
        nugget, sill, rng = fixed
        model = model if model != "auto" else "sph"
        raised = model == "gau" and nugget < GAU_NUGGET * sill
        if raised:
            nugget = GAU_NUGGET * sill
        return {"model": model, "nugget": float(nugget), "sill": float(sill), "range": float(rng),
                "raised": raised}
    best = None
    grid = np.linspace(h[0], 2 * h.max(), 50)
    for m in (list(SHAPES) if model == "auto" else [model]):
        for rng in grid:
            c0, c, sse = _fit_one(m, h, g, n, rng)
            if best is None or sse < best[0]:
                best = (sse, m, c0, c, rng)
    # уточнение радиуса между соседними значениями сетки
    step = grid[1] - grid[0]
    for rng in np.linspace(max(best[4] - step, 1e-9), best[4] + step, 41):
        c0, c, sse = _fit_one(best[1], h, g, n, rng)
        if sse < best[0]:
            best = (sse, best[1], c0, c, rng)
    _, m, c0, c, rng = best
    return {"model": m, "nugget": c0, "sill": c0 + c, "range": float(rng)}


def variogram_for(xy, z, model="auto", fixed=None):
    if fixed is not None:
        return fit_variogram(None, None, None, model, fixed)
    h, g, n = empirical_variogram(xy, z)
    if len(h) < 3:   # слишком мало точек для вариограммы: структуры нет
        return {"model": "sph", "nugget": float(np.var(z)), "sill": float(np.var(z)),
                "range": float(max(np.ptp(xy[:, 0]), np.ptp(xy[:, 1]), 1.0))}
    return fit_variogram(h, g, n, model)


def krige(xy, z, gxy, vario, k=16, Fp=None, Fg=None, progress=None, cancel=None, loo=False):
    """Кригинг по k ближайшим точкам; обычный (Fp = None) или с внешним дрейфом (Fp — факторы в точках,
    Fg — в ячейках). loo=True: gxy = xy, а сама точка из соседей исключается. None — расчёт отменён."""
    xy = np.asarray(xy, dtype=float)
    z = np.asarray(z, dtype=float)
    centre = xy.mean(axis=0)
    xy = xy - centre
    gxy = np.asarray(gxy, dtype=float) - centre
    n = len(z)
    k = int(max(2, min(k, n - 1 if loo else n)))
    m = 0 if Fp is None else Fp.shape[1]
    sill = max(vario["sill"], 1e-12)
    par = (vario["model"], vario["nugget"], vario["sill"], vario["range"])
    out = np.empty(len(gxy))
    block = 2000 if k <= 32 else 500
    size = k + 1 + m
    eye = np.arange(k)
    for start in range(0, len(gxy), block):
        if cancel is not None and cancel():
            return None
        sl = slice(start, min(start + block, len(gxy)))
        g = gxy[sl]
        d2 = (g[:, 0, None] - xy[None, :, 0]) ** 2 + (g[:, 1, None] - xy[None, :, 1]) ** 2
        if loo:
            d2[np.arange(len(g)), np.arange(sl.start, sl.start + len(g))] = np.inf
        idx = np.argpartition(d2, k - 1, axis=1)[:, :k]
        nb = xy[idx]                                           # (B, k, 2)
        dd = np.hypot(nb[:, :, None, 0] - nb[:, None, :, 0], nb[:, :, None, 1] - nb[:, None, :, 1])
        a = np.zeros((len(g), size, size))
        a[:, :k, :k] = gamma(par[0], dd, *par[1:])
        a[:, eye, eye] -= 1e-10 * sill   # γ = порог − C: прибавка к C на диагонали
        a[:, :k, k] = 1.0
        a[:, k, :k] = 1.0
        b = np.zeros((len(g), size))
        b[:, :k] = gamma(par[0], np.sqrt(np.take_along_axis(d2, idx, axis=1)), *par[1:])
        b[:, k] = 1.0
        if m:
            f = Fp[idx]                                        # (B, k, m)
            a[:, :k, k + 1:] = f
            a[:, k + 1:, :k] = np.transpose(f, (0, 2, 1))
            b[:, k + 1:] = Fg[sl]
        try:
            lam = np.linalg.solve(a, b[..., None])[..., 0]
            if not np.all(np.isfinite(lam)):
                raise np.linalg.LinAlgError("не число")
        except np.linalg.LinAlgError:   # вырожденный блок: совпавшие точки, постоянный фактор
            lam = np.einsum("bij,bj->bi", np.linalg.pinv(a), b)
        out[sl] = np.sum(lam[:, :k] * z[idx], axis=1)
        if progress is not None:
            progress(sl.stop / len(gxy))
    return out


def _ols(Fp, z):
    """Коэффициенты линейного тренда z ≈ b0 + b·F."""
    x = np.column_stack([np.ones(len(z)), Fp])
    return np.linalg.lstsq(x, z, rcond=None)[0]


def interpolate(xy, z, gxy, method="ok", model="auto", fixed=None, k=16, Fp=None, Fg=None,
                progress=None, cancel=None):
    """Карта по точкам: (значения в ячейках, вариограмма) или (None, None) при отмене.

    ok — обычный кригинг; rk — регрессионный (тренд по факторам + кригинг остатков);
    ked — внешний дрейф (факторы в системе кригинга, вариограмма по остаткам МНК).
    """
    xy = np.asarray(xy, dtype=float)
    z = np.asarray(z, dtype=float)
    if np.ptp(z) == 0:
        return np.full(len(gxy), z[0]), {"model": "sph", "nugget": 0.0, "sill": 0.0, "range": 1.0}
    if method == "ok":
        vario = variogram_for(xy, z, model, fixed)
        return krige(xy, z, gxy, vario, k, progress=progress, cancel=cancel), vario
    mu, sd = Fp.mean(axis=0), Fp.std(axis=0)
    fp, fg = (Fp - mu) / sd, (Fg - mu) / sd
    beta = _ols(fp, z)
    resid = z - np.column_stack([np.ones(len(z)), fp]) @ beta
    vario = variogram_for(xy, resid, model, fixed)
    if method == "rk":
        part = krige(xy, resid, gxy, vario, k, progress=progress, cancel=cancel)
        if part is None:
            return None, None
        return np.column_stack([np.ones(len(fg)), fg]) @ beta + part, vario
    return krige(xy, z, gxy, vario, k, fp, fg, progress, cancel), vario


def loo(xy, z, vario, method="ok", k=16, Fp=None, cancel=None):
    """Кросс-валидация «исключение по одной точке»: значения, предсказанные без самой точки (None — отмена).

    При rk тренд подобран по всем точкам, поэтому оценка оптимистична.
    """
    xy = np.asarray(xy, dtype=float)
    z = np.asarray(z, dtype=float)
    if np.ptp(z) == 0:
        return z.copy()
    if method == "ok":
        return krige(xy, z, xy, vario, k, loo=True, cancel=cancel)
    fp = (Fp - Fp.mean(axis=0)) / Fp.std(axis=0)
    trend = np.column_stack([np.ones(len(z)), fp]) @ _ols(fp, z)
    if method == "rk":
        part = krige(xy, z - trend, xy, vario, k, loo=True, cancel=cancel)
        return None if part is None else trend + part
    return krige(xy, z, xy, vario, k, fp, fp, loo=True, cancel=cancel)


def cv_stats(z, pred):
    """ME, RMSE, r (None, если у поля или расчёта нет разброса) и число точек."""
    z = np.asarray(z, dtype=float)
    err = np.asarray(pred, dtype=float) - z
    r = float(np.corrcoef(pred, z)[0, 1]) if np.ptp(z) > 0 and np.ptp(pred) > 0 else None
    return {"me": float(err.mean()), "rmse": float(np.sqrt(np.mean(err ** 2))), "r": r, "n": int(len(z))}

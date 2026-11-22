"""Synthetic retail demand generator with known ground truth.

Real point-of-sale data is rarely shareable, so the platform ships with a
simulator. The simulator is deliberately *structural*: demand is produced by an
explicit causal model (trend x weekly x yearly seasonality x price elasticity x
promotion lift x festival effects x autocorrelated noise, observed through a
negative-binomial count process). Because the true elasticities, promo lifts and
injected anomalies are known, every analytics module can be validated against
ground truth instead of merely being eyeballed.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import config as C


def holiday_frame(dates: pd.DatetimeIndex) -> pd.DataFrame:
    """Calendar features that are known in advance for any date."""
    out = pd.DataFrame(index=dates)
    all_h = sorted(pd.Timestamp(d) for ds in C.HOLIDAYS.values() for d in ds)
    major = sorted(pd.Timestamp(d) for d in C.HOLIDAYS[C.MAJOR_HOLIDAY])
    names = {pd.Timestamp(d): n for n, ds in C.HOLIDAYS.items() for d in ds}

    def signed_gap(targets, cap):
        t = np.array([x.value for x in targets], dtype="int64") // 86_400_000_000_000
        d = (dates.values.astype("datetime64[D]").astype("int64"))[:, None] - t[None, :]
        nearest = d[np.arange(len(dates)), np.abs(d).argmin(axis=1)]
        return np.clip(nearest, -cap, cap)

    out["is_holiday"] = dates.isin(all_h).astype(int)
    out["holiday_name"] = [names.get(d, "") for d in dates]
    out["days_from_holiday"] = signed_gap(all_h, 15)      # negative = before
    out["days_from_major"] = signed_gap(major, 30)
    return out


def _diwali_shape(days_from_major: np.ndarray) -> np.ndarray:
    """Festival demand curve: a 10-day build-up, a peak, then a short hangover."""
    d = days_from_major.astype(float)
    build = np.where((d >= -12) & (d <= 0), np.exp(-((d + 1.5) / 4.5) ** 2), 0.0)
    hang = np.where((d > 0) & (d <= 6), -0.25 * np.exp(-(d - 1) / 2.5), 0.0)
    return build + hang


REF_HORIZON = 28          # block 1 is generated exactly as in version 1 of the project


def _series_frame(dates, store, prod, units, price, list_price, promo, discount, flag):
    return pd.DataFrame(dict(
        date=dates, store_id=store.store_id, sku_id=prod.sku_id, category=prod.category,
        units=units, price=price, list_price=np.round(list_price, 2),
        promo=promo, discount=discount, anomaly_truth=flag,
    ))


def _log_mu(prod, store, cp, years, dates, cal, price, promo, week_noise):
    """The structural demand model (log scale) shared by both blocks."""
    T = len(dates)
    doy, dow = dates.dayofyear.values, dates.dayofweek.values
    return (
        np.log(prod.base_demand * store["size"])
        + (store.growth + prod.life_trend) * years
        + cp["weekend"] * np.isin(dow, [5, 6])
        + 0.06 * (dow == 4)
        + cp["yearly"] * np.cos(2 * np.pi * (doy - cp["peak_doy"]) / 365.25)
        + 0.3 * cp["yearly"] * np.cos(4 * np.pi * (doy - cp["peak_doy"]) / 365.25)
        + cp["elasticity"] * np.log(price / prod.base_price)
        + cp["promo_lift"] * promo
        + cp["diwali"] * _diwali_shape(cal.days_from_major.values)
        + 0.12 * ((cal.days_from_holiday.values >= -1) & (cal.days_from_holiday.values <= 0))
        + 0.05 * (dates.day.values <= 3)                 # payday effect
        + np.repeat(week_noise, 7)[:T]
    )


def _promotions(rng, T, cal):
    """~8 promotion windows a year, more likely in the two weeks before Diwali."""
    promo, discount = np.zeros(T, dtype=int), np.zeros(T)
    weight = 1 + 3 * ((cal.days_from_major.values > -14) & (cal.days_from_major.values <= 0))
    n_promos = int(rng.poisson(8 * T / 365.25))
    starts = rng.choice(T, size=n_promos, replace=False, p=weight / weight.sum())
    for st in starts:
        ln = int(rng.integers(4, 11))
        promo[st:st + ln] = 1
        discount[st:st + ln] = rng.choice([0.10, 0.15, 0.20, 0.25, 0.30])
    return promo, discount


def _inject(rng, units, flag, n_events, lo, hi, dates, store, prod, out):
    """Plant stock-outs and demand spikes; record where (the ground truth)."""
    for _ in range(n_events):
        t0 = int(rng.integers(lo, hi))
        if rng.random() < 0.5:                           # stock-out
            ln = int(rng.integers(2, 6))
            units[t0:t0 + ln] = 0
            kind = "stockout"
        else:                                            # demand spike
            ln = int(rng.integers(1, 3))
            units[t0:t0 + ln] = np.round(units[t0:t0 + ln] * rng.uniform(2.5, 4.0) + 3)
            kind = "spike"
        flag[t0:t0 + ln] = 1
        out.append(dict(store_id=store.store_id, sku_id=prod.sku_id, date=dates[t0], length=ln, kind=kind))


def generate(seed: int = C.SEED, end: str | None = None) -> dict:
    """Return dict(sales, future, products, stores, on_hand, truth, calendar).

    The simulated world runs from START to SIM_END and never changes once
    generated, exactly like real sales that have already happened. A run only
    *observes* it up to `end` (default: yesterday), so tomorrow's run sees one
    more day of history and the past stays identical.

    Block 1 (START to 28 Nov 2026) is generated exactly as in the first version
    of the project, so the reference results stay reproducible. Block 2 (after
    that, up to SIM_END) continues every series with its own random stream.

    sales  : observed daily history up to `end`, one row per store x sku x day
    future : known-in-advance covariates (price, promo, calendar) for the next HORIZON days
    truth  : generator parameters used later to validate the analytics
    """
    end = pd.Timestamp(end or C.END)
    rng = np.random.default_rng(seed)
    hist_dates = pd.date_range(C.START, C.REF_END, freq="D")
    dates = pd.date_range(C.START, periods=len(hist_dates) + REF_HORIZON, freq="D")
    T = len(dates)
    cal = holiday_frame(dates)
    years = np.arange(T) / 365.25

    # ---- product master -------------------------------------------------
    prods = []
    for cat, p in C.CATEGORIES.items():
        for i in range(p["n"]):
            lo, hi = p["demand"]
            plo, phi = p["price"]
            base_demand = float(np.exp(rng.uniform(np.log(lo), np.log(hi))))
            base_price = float(np.exp(rng.uniform(np.log(plo), np.log(phi))))
            prods.append(dict(
                sku_id=f"{cat[:3].upper()}-{i + 1:02d}",
                category=cat,
                base_demand=base_demand,
                base_price=round(base_price, -1) if base_price > 200 else round(base_price),
                margin=p["margin"] + rng.uniform(-0.04, 0.04),
                lead_time=int(rng.integers(p["lead"][0], p["lead"][1] + 1)),
                life_trend=float(rng.choice([-0.10, 0.0, 0.0, 0.05, 0.15])),
            ))
    products = pd.DataFrame(prods)
    stores = pd.DataFrame(C.STORES, columns=["store_id", "city", "region", "size", "growth"])

    # ---- block 1: identical to version 1 ------------------------------------
    frames, anomalies, ar_last = [], [], {}
    for _, s in stores.iterrows():
        store_week_noise = rng.normal(0, 0.03, T // 7 + 2)
        for _, p in products.iterrows():
            cp = C.CATEGORIES[p.category]

            # price path: yearly list-price increases + small weekly experiments
            list_price = p.base_price * (1 + 0.05 * np.floor(years))
            jitter = rng.choice([-0.04, -0.02, 0, 0, 0, 0.02, 0.04], T // 7 + 2)
            list_price = list_price * (1 + np.repeat(jitter, 7)[:T])
            promo, discount = _promotions(rng, T, cal)
            price = np.round(list_price * (1 - discount), 2)

            log_mu = _log_mu(p, s, cp, years, dates, cal, price, promo, store_week_noise)
            ar = np.zeros(T)
            eps = rng.normal(0, 0.10, T)
            for t in range(1, T):
                ar[t] = 0.6 * ar[t - 1] + eps[t]
            ar_last[(s.store_id, p.sku_id)] = ar[-1]
            mu = np.exp(log_mu + ar)
            r = 20.0                                             # NB dispersion
            units = rng.negative_binomial(r, r / (r + mu)).astype(float)

            flag = np.zeros(T, dtype=int)
            _inject(rng, units, flag, int(rng.poisson(3)), 60, len(hist_dates) - 5, dates, s, p, anomalies)
            frames.append(_series_frame(dates, s, p, units, price, list_price, promo, discount, flag))

    # inventory cover multipliers (drawn here so block 1 stays identical to version 1)
    n_series = len(stores) * len(products)
    cover = np.exp(rng.normal(np.log(26), 0.65, n_series))

    # ---- block 2: the world keeps going, one independent stream per series ----
    dates2 = pd.date_range(dates[-1] + pd.Timedelta(days=1), C.SIM_END, freq="D")
    T2 = len(dates2)
    cal2 = holiday_frame(dates2)
    years2 = (T + np.arange(T2)) / 365.25
    for si, (_, s) in enumerate(stores.iterrows()):
        week_noise2 = np.random.default_rng([seed, 2, si]).normal(0, 0.03, T2 // 7 + 2)
        for pi, (_, p) in enumerate(products.iterrows()):
            r2 = np.random.default_rng([seed, 3, si, pi])
            cp = C.CATEGORIES[p.category]
            list_price = p.base_price * (1 + 0.05 * np.floor(years2))
            jitter = r2.choice([-0.04, -0.02, 0, 0, 0, 0.02, 0.04], T2 // 7 + 2)
            list_price = list_price * (1 + np.repeat(jitter, 7)[:T2])
            promo, discount = _promotions(r2, T2, cal2)
            price = np.round(list_price * (1 - discount), 2)

            log_mu = _log_mu(p, s, cp, years2, dates2, cal2, price, promo, week_noise2)
            ar = np.zeros(T2)
            eps = r2.normal(0, 0.10, T2)
            prev = ar_last[(s.store_id, p.sku_id)]
            for t in range(T2):
                prev = 0.6 * prev + eps[t]
                ar[t] = prev
            mu = np.exp(log_mu + ar)
            units = r2.negative_binomial(20.0, 20.0 / (20.0 + mu)).astype(float)

            flag = np.zeros(T2, dtype=int)
            _inject(r2, units, flag, int(r2.poisson(T2 / 365.25)), 0, T2 - 5, dates2, s, p, anomalies)
            frames.append(_series_frame(dates2, s, p, units, price, list_price, promo, discount, flag))

    all_dates = dates.append(dates2)
    full = pd.concat(frames, ignore_index=True)
    full = full[full["date"] <= end + pd.Timedelta(days=C.HORIZON)]
    cost = (products.set_index("sku_id").base_price * (1 - products.set_index("sku_id").margin)).round(2)
    full["unit_cost"] = full["sku_id"].map(cost)
    full["series_id"] = full["store_id"] + "|" + full["sku_id"]
    calendar = holiday_frame(all_dates)
    full = full.merge(calendar.drop(columns="holiday_name").rename_axis("date").reset_index(), on="date")
    full = full.sort_values(["series_id", "date"]).reset_index(drop=True)

    is_future = full["date"] > end
    sales = full[~is_future].reset_index(drop=True)
    future = full[is_future].drop(columns=["units", "anomaly_truth"]).reset_index(drop=True)
    sales["revenue"] = sales["units"] * sales["price"]

    # inventory snapshot at the end of history
    recent = sales[sales.date > end - pd.Timedelta(days=28)].groupby("series_id").units.mean()
    on_hand = pd.Series(np.round(recent.values * cover[:len(recent)]), index=recent.index, name="on_hand")

    events = pd.DataFrame(anomalies)
    truth = dict(
        elasticity={k: v["elasticity"] for k, v in C.CATEGORIES.items()},
        promo_lift={k: v["promo_lift"] for k, v in C.CATEGORIES.items()},
        anomalies=events[events["date"] <= end].reset_index(drop=True),
    )
    return dict(sales=sales, future=future, products=products, stores=stores,
                on_hand=on_hand, truth=truth, calendar=calendar)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Niveaux d'options du S&P 500 (ES) a partir des options sur futures du CME
telechargees par databento_fetch.py.

Pour chaque seance J, uniquement avec de l'information connue AVANT 09:30 NY :
  - OI de la cloture J-1 (publie ~02:30 UTC le jour J)
  - reglements des options et des futures de J-1
  -> volatilite implicite par Black-76 inverse sur le reglement
  -> GEX par option, converti dans l'espace de prix du contrat ES TRADE
  -> call wall, put wall, zero gamma, GEX net, murs 0DTE, amplitude attendue

Sortie : data/sp500/es_levels.csv (1 ligne par seance), en points du contrat
ES le plus traite ce jour-la (colonne front).

Choix de marche :
  * contrat trade = l'echeance la plus proche qui expire dans PLUS de 8 jours.
    Les traders roulent ~8 jours avant l'echeance ; avant ca le contrat sortant
    garde le volume, apres il se vide.
  * Chaque option est evaluee sur SON sous-jacent (les hebdomadaires de fin de
    trimestre portent deja sur le contrat suivant) puis decalee de l'ecart
    entre les deux contrats (reglements de J-1) : un strike 6000 sur ESH n'est
    pas au meme endroit qu'un strike 6000 sur ESZ.
  * IV calculee sur les options HORS de la monnaie seulement (les options dans
    la monnaie ont une valeur temps trop faible pour une IV fiable), puis
    appliquee au call et au put du meme strike.
"""
import argparse
import glob
import os

import numpy as np
import pandas as pd
import databento as db
from scipy.special import ndtr

NY = "America/New_York"
MULT = 50.0            # multiplicateur des options ES
RATE = 0.04            # taux sans risque approx. (impact marginal sur Black-76)
MAX_DTE = 45
BAND = 0.12            # strikes a +/-12 % du sous-jacent
ROLL_DAYS = 8
MIN_T = 1.0 / (365 * 24)


def _store(path):
    return db.DBNStore.from_file(path).to_df().reset_index()


def load_futures(raw):
    d = _store(glob.glob(f"{raw}/es_fut_definition_*.dbn.zst")[0])
    d = d[d["instrument_class"] == "F"]
    d = d[d["raw_symbol"].str.fullmatch(r"ES[HMUZ]\d")]
    fut = d.sort_values("ts_recv").drop_duplicates("instrument_id", keep="last")
    fut = fut[["instrument_id", "raw_symbol", "expiration"]].copy()
    s = _store(glob.glob(f"{raw}/es_fut_statistics_*.dbn.zst")[0])
    s = s[(s["stat_type"] == 3) & s["instrument_id"].isin(fut["instrument_id"])]
    s["ref"] = s["ts_ref"].dt.date
    s = s.sort_values("ts_recv").drop_duplicates(["instrument_id", "ref"], keep="last")
    settle = s.merge(fut, on="instrument_id")[["ref", "raw_symbol", "price", "expiration"]]
    # meme contrat peut avoir plusieurs instrument_id sur 5 ans (ESZ1/ESZ6) :
    # la paire (raw_symbol, echeance) est unique.
    return fut, settle


def load_option_defs(raw):
    files = sorted(glob.glob(f"{raw}/es_opt_definition/*.dbn.zst"))
    cols = ["instrument_id", "raw_symbol", "instrument_class", "strike_price", "expiration", "underlying", "ts_recv"]
    parts = []
    for f in files:
        x = _store(f)
        x = x[x["instrument_class"].isin(["C", "P"])][cols]
        parts.append(x)
    d = pd.concat(parts).sort_values("ts_recv")
    return d.drop_duplicates("instrument_id", keep="last").set_index("instrument_id")


def black76(F, K, T, iv, call, r=RATE):
    sq = iv * np.sqrt(T)
    d1 = (np.log(F / K) + 0.5 * iv * iv * T) / sq
    d2 = d1 - sq
    df = np.exp(-r * T)
    c = df * (F * ndtr(d1) - K * ndtr(d2))
    p = df * (K * ndtr(-d2) - F * ndtr(-d1))
    return np.where(call, c, p)


def implied_vol(price, F, K, T, call):
    lo = np.full_like(price, 0.01); hi = np.full_like(price, 3.0)
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        v = black76(F, K, T, mid, call)
        hi = np.where(v > price, mid, hi)
        lo = np.where(v > price, lo, mid)
    iv = 0.5 * (lo + hi)
    bad = (iv < 0.015) | (iv > 2.9)
    return np.where(bad, np.nan, iv)


def gamma76(F, K, T, iv, r=RATE):
    sq = iv * np.sqrt(T)
    d1 = (np.log(F / K) + 0.5 * iv * iv * T) / sq
    return np.exp(-r * T) * np.exp(-0.5 * d1 * d1) / np.sqrt(2 * np.pi) / (F * sq)


def front_contract(day, fut):
    """Contrat le plus traite : echeance la plus proche a plus de ROLL_DAYS jours."""
    exp = fut.assign(exp_d=fut["expiration"].dt.tz_convert(NY).dt.date)
    ok = exp[exp["exp_d"] > day + pd.Timedelta(days=ROLL_DAYS)].sort_values("exp_d")
    return ok.iloc[0] if len(ok) else None


def day_levels(day, stats_path, defs, fut, settle):
    st = _store(stats_path)
    st["ref"] = st["ts_ref"].dt.date
    refs = sorted(r for r in st["ref"].dropna().unique() if r < day)
    if not refs:
        return None
    ref = refs[-1]                                   # derniere seance avant J
    st = st[st["ref"] == ref].sort_values("ts_recv")
    oi = st[st["stat_type"] == 9].drop_duplicates("instrument_id", keep="last").set_index("instrument_id")["quantity"]
    px = st[st["stat_type"] == 3].drop_duplicates("instrument_id", keep="last").set_index("instrument_id")["price"]
    o = defs.join(oi.rename("oi"), how="inner").join(px.rename("px"), how="inner")
    o = o[(o["oi"] > 0) & (o["oi"] < 1e8)]
    fr = front_contract(day, fut)
    if fr is None or o.empty:
        return None
    sref = settle[settle["ref"] == ref].set_index("raw_symbol")["price"]
    if fr["raw_symbol"] not in sref:
        return None
    F_front = float(sref[fr["raw_symbol"]])
    o["F"] = o["underlying"].map(sref)
    o = o.dropna(subset=["F"])
    asof = pd.Timestamp(f"{day} 09:30", tz=NY)
    o["T"] = ((o["expiration"].dt.tz_convert(NY) - asof).dt.total_seconds() / (365 * 24 * 3600))
    o = o[(o["T"] > 0) & (o["T"] <= MAX_DTE / 365)]
    o = o[(o["strike_price"] > o["F"] * (1 - BAND)) & (o["strike_price"] < o["F"] * (1 + BAND))]
    if o.empty:
        return None
    o["T"] = o["T"].clip(lower=MIN_T)
    # le reglement de J-1 est evalue avec le temps restant a la cloture de J-1
    T_settle = o["T"] + 1.0 / 365
    call = (o["instrument_class"] == "C").values
    otm = np.where(call, o["strike_price"] >= o["F"], o["strike_price"] < o["F"])
    iv = implied_vol(o["px"].values.astype(float), o["F"].values, o["strike_price"].values,
                     T_settle.values, call)
    o["iv_raw"] = np.where(otm, iv, np.nan)
    key = o["expiration"].astype(str) + "|" + o["strike_price"].astype(str) + "|" + o["underlying"]
    o["iv"] = o.groupby(key)["iv_raw"].transform("max")
    o = o.dropna(subset=["iv"])
    if o.empty:
        return None
    o["off"] = F_front - o["F"]                      # decalage vers le contrat trade
    sign = np.where(o["instrument_class"] == "C", 1.0, -1.0)
    K, T, IV, OI, off = (o["strike_price"].values, o["T"].values, o["iv"].values,
                         o["oi"].values.astype(float), o["off"].values)

    def gex(s, mask=None):
        Fi = s - off
        g = sign * gamma76(Fi, K, T, IV) * OI * MULT * Fi * Fi * 0.01
        return g if mask is None else np.where(mask, g, 0.0)

    g0 = gex(F_front)
    o["gex"] = g0
    o["K_front"] = K + off                           # strike exprime en points du contrat trade

    def walls(sub):
        if sub.empty:
            return np.nan, np.nan
        by = sub.groupby([sub["K_front"].round(2), "instrument_class"])["gex"].sum().unstack(fill_value=0.0)
        c = by.get("C", pd.Series(dtype=float)); p = by.get("P", pd.Series(dtype=float))
        cu = c[c.index >= F_front]; pd_ = p[p.index <= F_front]
        cw = float(cu.idxmax()) if len(cu) and cu.max() > 0 else np.nan
        pw = float(pd_.idxmin()) if len(pd_) and pd_.min() < 0 else np.nan
        return cw, pw

    cw, pw = walls(o)
    exp_day = o["expiration"].dt.tz_convert(NY).dt.date == day
    cw0, pw0 = walls(o[exp_day.values])
    grid = np.linspace(F_front * 0.9, F_front * 1.1, 401)
    tot = np.array([gex(s).sum() for s in grid])
    fl = np.where(np.diff(np.sign(tot)) != 0)[0]
    if len(fl):
        i = fl[np.argmin(np.abs(grid[fl] - F_front))]
        zg = float(grid[i] - tot[i] * (grid[i + 1] - grid[i]) / (tot[i + 1] - tot[i]))
    else:
        zg = np.nan
    # amplitude attendue : IV ATM de l'echeance la plus proche a >= 1 jour
    near = o[o["T"] >= 1 / 365]
    em = np.nan
    if len(near):
        e = near[near["expiration"] == near["expiration"].min()]
        atm = e.iloc[(e["K_front"] - F_front).abs().argsort()[:4]]
        em = float(F_front * atm["iv"].mean() * np.sqrt(1 / 252))
    top = o.groupby(o["K_front"].round(2))["gex"].sum().abs().sort_values(ascending=False).head(5)
    return {
        "date": str(day), "ref_date": str(ref), "front": fr["raw_symbol"], "F_prev": F_front,
        "call_wall": cw, "put_wall": pw, "zero_gamma": round(zg, 2) if np.isfinite(zg) else np.nan,
        "net_gex_musd": round(g0.sum() / 1e6, 1),
        "call_wall_0dte": cw0, "put_wall_0dte": pw0,
        "em_1d": round(em, 2) if np.isfinite(em) else np.nan,
        "gex_top5": " ".join(f"{k:g}" for k in top.index),
        "oi_0dte_share": round(float(o.loc[exp_day.values, "oi"].sum() / o["oi"].sum()), 3),
        "n_opts": int(len(o)),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--out", default=os.path.join("data", "sp500", "es_levels.csv"))
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    a = ap.parse_args()
    fut, settle = load_futures(a.raw)
    defs = load_option_defs(a.raw)
    files = sorted(glob.glob(f"{a.raw}/es_opt_statistics/*.dbn.zst"))
    rows = []
    for f in files:
        day = pd.Timestamp(os.path.basename(f)[:10]).date()
        if (a.start and str(day) < a.start) or (a.end and str(day) > a.end):
            continue
        try:
            r = day_levels(day, f, defs, fut, settle)
        except Exception as e:
            print(day, "ERREUR", e); r = None
        if r:
            rows.append(r)
            if len(rows) % 100 == 0:
                print(r, flush=True)
    out = pd.DataFrame(rows)
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    out.to_csv(a.out, index=False)
    print(f"{len(out)} seances -> {a.out}")


if __name__ == "__main__":
    main()

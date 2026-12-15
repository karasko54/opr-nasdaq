#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Robot OPR live -> Telegram (NASDAQ / US Tech 100).

A lancer une fois par jour de bourse, juste apres la cloture de la bougie
d'ouverture US M15 (09:30-09:45 New York = 15h30-15h45 Paris).

Il reproduit EXACTEMENT la logique de backtest_opr.py :
  - range = bougie M15 09:30-09:45 NY (haut/bas), SL = milieu du range
  - filtres figes a 09:45 : EMA20 vs EMA50 (M5) + Supertrend H1 (ATR10, x3)
  - entree STOP au bord du range si les 2 filtres sont dans le meme sens
  - NASDAQ : TP 3.5R, BE 2R, mois exclu = avril
Puis il envoie UNE notification Telegram :
  - soit "Setup valide" avec entree / SL / TP / BE,
  - soit "Pas de trade aujourd'hui" (filtres opposes ou mois exclu).

Config via variables d'environnement (secrets GitHub Actions) :
  TELEGRAM_TOKEN   = token du bot @BotFather
  TELEGRAM_CHAT_ID = ton chat id
  OPR_SYMBOL       = symbole yfinance (defaut ^NDX)
  OPR_TEST         = "1" pour forcer un message de test et sortir
"""
import os
import sys
import time
import datetime as dt

import numpy as np
import pandas as pd

# console Windows: force l'UTF-8 pour afficher les emojis sans planter
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# reutilise la logique validee du backtest
from backtest_opr import (
    ema, supertrend, resample,
    NY_TZ, OPEN_START, OPEN_END, ST_ATR, ST_FACT,
    EMA_FAST, EMA_SLOW, RISK_PCT, ASSETS,
)

# ── Filtre de range ────────────────────────────────────────────────────────
# Mesure sur 11 ans de NASDAQ et 5,5 ans de BTC : la strategie a un avantage
# BRUT reel (+0,22 a +0,34 R par trade), mais les frais en mangent 91 % sur le
# NASDAQ et 230 % sur le BTC. Les journees a petit range sont perdues d'avance :
# le spread y represente une part enorme du risque.
#
#   NASDAQ : sans filtre  +43,7 R / 11 ans   avec filtre  +108,6 R
#   BTC    : sans filtre  -97,5 R / 5,5 ans  avec filtre   +41,7 R   (t = -2,08 !)
#
# Le seuil est en POURCENTAGE DU PRIX, jamais en points : un seuil en points
# fixe finit par ne selectionner que les annees ou l'actif cote cher (piege
# verifie sur l'or, le BTC et le NASDAQ).
#
# CHOIX DES VALEURS — calibre le 27/09/2026, verifie sur DEUX jeux independants.
#
# NASDAQ 0,23 %
#   Backtest 11 ans (Dukascopy) : plateau large de 0,20 a 0,45 %, tous positifs
#   (+73 a +109 R). On ne prend pas le sommet (0,30 %) : ce serait du
#   surajustement sur un plateau. Correction de source mesuree sur 46 journees
#   communes : les ranges Dukascopy sont +8,2 % plus larges que ^NDX que ce
#   robot lit -> 0,25 % Dukascopy equivaut a 0,231 % sur ^NDX.
#
# BTC 0,35 %
#   ATTENTION : ce seuil DOIT etre calibre avec le tampon actif. Le balayage
#   sans tampon designait 0,45-0,55 %, mais avec le tampon 0,50 du robot :
#       0,25 % -> +28,2 R   0,30 % -> +27,2 R   0,35 % -> +39,8 R
#       0,40 % -> +18,2 R   0,45 % -> +10,1 R   0,55 % -> +14,4 R
#   Tous positifs (contre -97,5 R sans filtre), mais la courbe est instable :
#   0,35 % est un pic, pas un plateau. On le retient parce que c'est aussi le
#   meilleur seuil sur les 26 trades reels du journal (+4,42 -> +7,89 R), donc
#   deux jeux independants concordent. Ne pas le traiter comme une valeur exacte.
#
# TP et break-even : NON modifies. Le balayage TP 2-5R x BE aucun/1R/2R avec le
# filtre actif montre un plateau large ; les reglages actuels (NASDAQ TP 3,5R
# BE 2R = +68,4 R contre +73,1 R au mieux ; BTC TP 3,5R = +39,8 contre +44,2)
# sont dedans. Les changer rapporterait moins de 0,5 R par an : pas la peine.
# A noter tout de meme : sur le BTC, un BE a 1R rend TOUTES les configurations
# perdantes (-5,9 a -29,1 R). Ne jamais activer de break-even sur le BTC.
#
# Mettre OPR_RANGE_PCT=0 pour desactiver et retrouver le comportement precedent.
RANGE_PCT_DEFAUT = {"nas": 0.23, "btc": 0.35}

SYMBOL   = os.environ.get("OPR_SYMBOL", "^NDX")
ASSET    = os.environ.get("OPR_ASSET", "nas")
TP_R, BE_R, SKIP_MONTHS = ASSETS[ASSET]
LABEL    = os.environ.get("OPR_LABEL", "NAS100")
RANGE_PCT = float(os.environ.get("OPR_RANGE_PCT", RANGE_PCT_DEFAUT.get(ASSET, 0.0)))
# tampon anti-fausse-cassure : l'entree STOP est placee a X% du range AU-DELA du bord
# (0.40 = +40% du range). Filtre les fausses cassures -> passe la strategie de perdante a gagnante.
BUFFER   = float(os.environ.get("OPR_BUFFER", "0.40"))

# ── Bande de bruit (NASDAQ, depuis le 12/12/2026) ─────────────────────────
# Remplace le tampon de 40 % quand OPR_BAND_K > 0. Le niveau d'entree devient :
#   achat = max(haut du range, ouverture 09:30 x (1 + K x bruit))
#   vente = min(bas du range,  ouverture 09:30 x (1 - K x bruit))
# bruit = moyenne, sur les 14 seances precedentes, de |cours / ouverture - 1|
# a la meme heure. Niveau mis a jour toutes les 30 min (09:45, 10:15, 10:45,
# 11:15 NY) : les 4 niveaux ne dependent que du passe -> calcules d'un coup a
# 09:45 et envoyes dans un seul message (un seul declenchement cron-job.org).
# Break-even : a +2R le stop monte a entree + 0,25R (couvre les frais).
# Backtest 11 ans, filtres calcules comme ce robot (heures Wall Street) :
#   tampon 40 %  +74 R  PF 1,18  DD 19,9 R
#   bande 1,5   +128 R  PF 1,35  DD 13,4 R  (walk-forward 2017-26 : +91 vs +51)
# Mettre OPR_BAND_K=0 pour revenir au tampon.
BAND_K    = float(os.environ.get("OPR_BAND_K", "0"))
BAND_DAYS = int(os.environ.get("OPR_BAND_DAYS", "14"))
BE_OFF    = float(os.environ.get("OPR_BE_OFF", "0.25" if BAND_K > 0 else "0"))
BAND_STEPS = [("09:45", "10:15"), ("10:15", "10:45"), ("10:45", "11:15"), ("11:15", "11:30")]
FILTER_DAYS = 7   # les filtres restent calcules sur 7 seances, comme avant


# ───────────────────────── Telegram ─────────────────────────
# Implementation unique dans notify.py (avec reessais). Re-exporte ici pour
# que `from opr_live import send_telegram` continue de fonctionner.
from notify import send_telegram  # noqa: E402,F401


def fmt_setup(sens, entry, sl, tp):
    r = lambda x: f"{x:,.1f}".replace(",", " ")
    be_txt = f"{BE_R:g}R" if BE_R else "Non"
    return (
        f"🚨 OPR {sens} — {LABEL}\n"
        f"🎯 Entree STOP: {r(entry)}\n"
        f"🛡️ SL: {r(sl)}\n"
        f"🏁 TP: {r(tp)} ({TP_R:g}R)\n"
        f"⚖️ BE: {be_txt}\n"
        f"💰 Risque 0.25%"
    )


def _paris(hhmm, day):
    t = pd.Timestamp(f"{day} {hhmm}", tz=NY_TZ).tz_convert("Europe/Paris")
    return f"{t:%H}h{t:%M}"


def fmt_setup_bande(res, day):
    r = lambda x: f"{x:,.1f}".replace(",", " ")
    lines = [f"🚨 OPR {res['sens']} — {LABEL} (bande {BAND_K:g})",
             "🎯 Entrée STOP selon l'heure :"]
    for lv in res["levels"]:
        lines.append(f"  {_paris(lv['t0'], day)}-{_paris(lv['t1'], day)} : "
                     f"{r(lv['entry'])}  (TP {r(lv['tp'])})")
    lines += [f"🛡️ SL: {r(res['sl'])} (milieu du range)",
              f"🏁 TP: {TP_R:g}R depuis ton entrée",
              f"⚖️ BE: à +{BE_R:g}R, SL à entrée +{BE_OFF:g}R",
              "🔁 Déplace ton ordre à chaque changement d'heure",
              "💰 Risque 0.25%"]
    return "\n".join(lines)


# ───────────────────────── Donnees ─────────────────────────
class DataUnavailable(RuntimeError):
    """Donnees de marche temporairement indisponibles.

    Cas typique : Yahoo rate-limite les IP du cloud GitHub
    (YFRateLimitError: Too Many Requests) ou renvoie une reponse vide.
    Exception dediee pour que l'appelant distingue une panne EXTERNE
    passagere d'un vrai bug (qui, lui, doit remonter).
    """


# Erreurs qui trahissent un BUG du code, jamais une panne reseau : on les
# laisse remonter telles quelles pour ne pas masquer une regression derriere
# un "donnees indisponibles" silencieux.
_CODE_BUGS = (AttributeError, TypeError, NameError, ImportError, SyntaxError)


# ── Source Dukascopy (NASDAQ, depuis le 15/12/2026) ───────────────────────
# Yahoo ^NDX a ~7,5 % de bougies 5 min qui ouvrent a plus de 10 pts de la
# cloture precedente (indice recalcule toutes les ~15 s, max 183 pts) : le
# 15/12 un trou de 20 pts a 10h00 NY a fait recalculer un faux TP. Dukascopy
# (CFD, ticks continus) : 0,1 % de trous, et c'est la donnee du backtest +128 R.
# OPR_DK_INSTR vide = Yahoo seul. Yahoo reste le secours si Dukascopy echoue.
DK_INSTR = os.environ.get("OPR_DK_INSTR", "")
SOURCE = "yahoo"          # mis a jour par load_live : "dukascopy" ou "yahoo"


def _paques(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mo = (h + l - 7 * m + 114) // 31
    return dt.date(y, mo, (h + l - 7 * m + 114) % 31 + 1)


def nyse_ferie(d):
    """Jours de fermeture complete de Wall Street (le CFD, lui, cote parfois)."""
    y = d.year

    def nieme(mois, wd, n):          # n-ieme jour de semaine wd (0=lundi) du mois ; n=-1 : dernier
        if n > 0:
            x = dt.date(y, mois, 1)
            x += dt.timedelta((wd - x.weekday()) % 7)
            return x + dt.timedelta(weeks=n - 1)
        x = dt.date(y, mois + 1, 1) - dt.timedelta(1) if mois < 12 else dt.date(y, 12, 31)
        return x - dt.timedelta((x.weekday() - wd) % 7)

    def observe(x):                  # samedi -> vendredi, dimanche -> lundi
        return x - dt.timedelta(1) if x.weekday() == 5 else x + dt.timedelta(1) if x.weekday() == 6 else x

    f = {nieme(1, 0, 3), nieme(2, 0, 3), _paques(y) - dt.timedelta(2), nieme(5, 0, -1),
         nieme(9, 0, 1), nieme(11, 3, 4)}
    for m, j in ((7, 4), (12, 25), (6, 19)):
        f.add(observe(dt.date(y, m, j)))
    if dt.date(y, 1, 1).weekday() != 5:          # 1er janvier un samedi : pas de report
        f.add(observe(dt.date(y, 1, 1)))
    return d in f


def _dk_page(depuis_ms, timeout=30):
    import json, random, string, requests
    jsonp = "_callbacks____" + "".join(random.choices(string.ascii_letters + string.digits, k=9))
    p = {"path": "chart/json3", "splits": "true", "stocks": "true", "time_direction": "N",
         "jsonp": jsonp, "last_update": str(int(depuis_ms)), "offer_side": "B",
         "instrument": DK_INSTR, "interval": "5MIN"}
    h = {"User-Agent": "Mozilla/5.0", "Referer": "https://freeserv.dukascopy.com/2.0/"}
    r = requests.get("https://freeserv.dukascopy.com/2.0/index.php", params=p, headers=h, timeout=timeout)
    r.raise_for_status()
    return json.loads(r.text.removeprefix(jsonp + "(").removesuffix(");"))


def load_dukascopy(jours):
    """5 min Dukascopy, bougies CLOTUREES seulement, heures Wall Street (09:30-16:00 NY),
    jours ouvres hors feries NYSE -> meme forme que les donnees Yahoo ^NDX."""
    cur = int((time.time() - (jours + 2) * 86400) * 1000)
    rows = []
    for _ in range(60):
        r = _dk_page(cur)
        if not isinstance(r, list) or not all(isinstance(x, list) and len(x) >= 5 for x in r):
            raise DataUnavailable(f"Dukascopy : reponse inattendue ({str(r)[:80]})")
        new = [x for x in r if not rows or x[0] > rows[-1][0]]
        if not new:
            break
        rows += new
        cur = rows[-1][0]
        if len(r) < 1000:
            break
    if not rows:
        raise DataUnavailable("Dukascopy : reponse vide")
    d = pd.DataFrame([x[:5] for x in rows], columns=["t", "open", "high", "low", "close"])
    d.index = pd.DatetimeIndex(pd.to_datetime(d.pop("t").values, unit="ms", utc=True)).tz_convert(NY_TZ)
    d = d.astype(float).dropna()
    d = d[(d.index.time >= dt.time(9, 30)) & (d.index.time < dt.time(16, 0)) & (d.index.dayofweek < 5)]
    d = d[[not nyse_ferie(x) for x in d.index.date]]
    # la bougie en cours n'est pas livree ; par securite on retire toute bougie pas encore close
    d = d[d.index + pd.Timedelta(minutes=5) <= pd.Timestamp.now(tz=NY_TZ)]
    if len(d) == 0:
        raise DataUnavailable("Dukascopy : aucune bougie en heures Wall Street")
    return d


def load_live(retries=3, base_delay=15, period="7d"):
    """Donnees 5 min en heure NY : Dukascopy si OPR_DK_INSTR est defini (Yahoo en
    secours), sinon Yahoo. Avec Dukascopy, seules les bougies cloturees sont livrees."""
    global SOURCE
    if DK_INSTR:
        jours = int(str(period).rstrip("d"))
        for attempt in range(1, retries + 1):
            try:
                d = load_dukascopy(jours)
                SOURCE = "dukascopy"
                return d
            except _CODE_BUGS:
                raise
            except Exception as e:
                print(f"Dukascopy {DK_INSTR} indisponible ({e!r}) — essai {attempt}/{retries}")
                if attempt < retries:
                    time.sleep(base_delay * attempt)
        print("!! Dukascopy en panne -> secours Yahoo " + SYMBOL)
    SOURCE = "yahoo"
    return _load_yahoo(retries, base_delay, period)


def _load_yahoo(retries=3, base_delay=15, period="7d"):
    """Recupere le 5m des derniers jours via yfinance et le passe en heure NY.

    Reessaie avec des pauses croissantes avant d'abandonner : absorbe les
    rate-limits passagers de Yahoo au lieu de planter au premier refus.
    """
    import yfinance as yf
    d, last_err = None, None
    for attempt in range(1, retries + 1):
        try:
            d = yf.download(SYMBOL, period=period, interval="5m",
                            progress=False, auto_adjust=False)
            if d is not None and len(d) > 0:
                break
            last_err = "reponse vide"
        except _CODE_BUGS:
            raise            # vrai bug : doit crasher et declencher l'alerte
        except Exception as e:
            last_err = e     # panne externe (rate-limit, reseau) : on reessaie
        d = None
        if attempt < retries:
            delay = base_delay * attempt
            print(f"Donnees {SYMBOL} indisponibles ({last_err}) — "
                  f"nouvelle tentative dans {delay}s ({attempt}/{retries - 1})...")
            time.sleep(delay)
    if d is None or len(d) == 0:
        raise DataUnavailable(
            f"Aucune donnee pour {SYMBOL} apres {retries} tentatives ({last_err})")
    # aplati les colonnes multi-index eventuelles
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    d = d.rename(columns=str.lower)[["open", "high", "low", "close"]].dropna()
    if d.index.tz is None:
        d.index = d.index.tz_localize("UTC")
    d.index = d.index.tz_convert(NY_TZ)
    return d


def analyse(m5all, today):
    """Applique la strategie pour la date NY 'today'. Renvoie un dict."""
    if today.month in SKIP_MONTHS:
        return {"trade": False, "reason": f"mois exclu ({today:%B})"}

    ts_decision = pd.Timestamp(f"{today} {OPEN_END}", tz=NY_TZ)

    # bougie d'ouverture 09:30-09:45 (exclut 09:45)
    day5 = m5all[m5all.index.normalize().date == today]
    op = day5.between_time(OPEN_START, OPEN_END, inclusive="left")
    if len(op) == 0:
        return {"trade": None, "reason": "range d'ouverture pas encore dispo"}
    # completude : il faut au moins une bougie a/apres 09:45 pour confirmer
    # que la bougie d'ouverture est cloturee (protege des donnees en retard)
    post = day5[day5.index.time >= dt.time(9, 45)]
    # Dukascopy ne livre que des bougies closes : la presence de la bougie de
    # 09:40 (close a 09:45) suffit a prouver que le range est complet.
    complet = len(post) > 0 or (SOURCE == "dukascopy" and op.index[-1].time() == dt.time(9, 40))
    if not complet:
        return {"trade": None,
                "reason": "bougie d'ouverture pas encore cloturee (donnees en retard)"}
    orH, orL = float(op["high"].max()), float(op["low"].min())
    orMid = (orH + orL) / 2
    if not np.isfinite(orH) or orH <= orL:
        return {"trade": None, "reason": "range invalide"}

    # Les donnees peuvent couvrir 30 jours (bande de bruit) : les filtres, eux,
    # restent calcules sur les 7 dernieres seances comme avant (le Supertrend
    # depend de son point de depart).
    dates = sorted(set(m5all.index.date))
    hist = m5all
    if len(dates) > FILTER_DAYS:
        hist = m5all[m5all.index.date >= dates[-FILTER_DAYS]]

    # filtres figes a 09:45
    m5 = hist.copy()
    m5["ema_f"] = ema(m5["close"], EMA_FAST)
    m5["ema_s"] = ema(m5["close"], EMA_SLOW)
    h1 = resample(hist, "60min")
    h1["st"] = supertrend(h1, ST_ATR, ST_FACT)

    m5d = m5[(m5.index.normalize().date == today) & (m5.index <= ts_decision)]
    h1d = h1[h1.index <= ts_decision]
    if len(m5d) == 0 or len(h1d) == 0:
        return {"trade": None, "reason": "indicateurs pas encore calculables"}

    ef, es = float(m5d["ema_f"].iloc[-1]), float(m5d["ema_s"].iloc[-1])
    st = float(h1d["st"].iloc[-1])

    long_ok  = (ef > es) and (st > 0)
    short_ok = (ef < es) and (st < 0)

    ctx = (f"EMA20 {'>' if ef > es else '<'} EMA50 (M5) | "
           f"Supertrend H1 {'haussier' if st > 0 else 'baissier'}")

    if not (long_ok or short_ok):
        return {"trade": False, "reason": "filtres opposes", "ctx": ctx,
                "orH": orH, "orL": orL}

    rng = orH - orL

    # Filtre de range : sous ce seuil, les frais representent une part trop
    # grande du risque pour que le trade puisse gagner. Le seuil est relatif au
    # prix, il reste donc valable quand l'actif monte ou descend.
    if RANGE_PCT > 0:
        rng_pct = rng / orMid * 100
        if rng_pct < RANGE_PCT:
            return {"trade": False, "ctx": ctx, "orH": orH, "orL": orL,
                    "range": rng,
                    "reason": (f"range trop etroit : {rng_pct:.3f} % du prix "
                               f"(minimum {RANGE_PCT:g} %, soit "
                               f"{RANGE_PCT/100*orMid:.0f} points)")}

    if BAND_K > 0:
        lv = band_levels(m5all, today, float(op["open"].iloc[0]), orH, orL, long_ok)
        if lv is not None:
            side = 1 if long_ok else -1
            for x in lv:
                x["tp"] = x["entry"] + side * abs(x["entry"] - orMid) * TP_R
            return {"trade": True, "sens": "ACHAT" if long_ok else "VENTE",
                    "entry": lv[0]["entry"], "sl": orMid, "tp": lv[0]["tp"],
                    "levels": lv, "orH": orH, "orL": orL, "range": rng, "ctx": ctx}
        print("!! bande de bruit incalculable (historique trop court) -> tampon")

    if long_ok:
        entry, sl = orH + BUFFER * rng, orMid   # STOP tamponne : +40% du range au-dessus du haut
        tp = entry + (entry - sl) * TP_R
        sens = "ACHAT"
    else:
        entry, sl = orL - BUFFER * rng, orMid    # STOP tamponne : +40% du range en dessous du bas
        tp = entry - (sl - entry) * TP_R
        sens = "VENTE"

    return {"trade": True, "sens": sens, "entry": entry, "sl": sl, "tp": tp,
            "orH": orH, "orL": orL, "range": rng, "ctx": ctx}


def band_levels(m5all, today, op_today, orH, orL, long_ok):
    """Les 4 niveaux d'entree de la bande de bruit (un par tranche de 30 min).

    Bruit a l'heure t = moyenne sur les BAND_DAYS seances precedentes de
    |cloture a t / ouverture 09:30 - 1|. Cloture a t = cloture de la bougie
    5 min qui finit a t (seule valeur connue a t).
    """
    days = [d for d in sorted(set(m5all.index.date)) if d < today]
    rows = []
    for d in reversed(days):
        g = m5all[m5all.index.date == d]
        g = g[~g.index.duplicated()]
        o = g[g.index.time == dt.time(9, 30)]
        if len(o) == 0:
            continue
        o = float(o["open"].iloc[0])
        v = []
        for t0, _ in BAND_STEPS:
            ts = pd.Timestamp(f"{d} {t0}", tz=NY_TZ) - pd.Timedelta(minutes=5)
            b = g[g.index == ts]
            v.append(abs(float(b["close"].iloc[0]) / o - 1) if len(b) else np.nan)
        if np.isnan(v).any():
            continue
        rows.append(v)
        if len(rows) == BAND_DAYS:
            break
    if len(rows) < BAND_DAYS:
        return None
    sig = np.mean(rows, axis=0)
    out = []
    for (t0, t1), s_ in zip(BAND_STEPS, sig):
        lvl = max(orH, op_today * (1 + BAND_K * s_)) if long_ok \
            else min(orL, op_today * (1 - BAND_K * s_))
        out.append({"t0": t0, "t1": t1, "entry": float(lvl), "noise_pct": float(s_ * 100)})
    return out


# ───────────────────────── Main ─────────────────────────
STATE_FILE = os.environ.get("OPR_STATE", ".opr_state")
TRADE_FILE = os.environ.get("OPR_TRADE", "trade_today.json")


def write_trade(session, res):
    """Enregistre le trade du jour pour le surveillant (BE/TP/SL)."""
    import json
    if res.get("trade") is True:
        entry, sl, tp = res["entry"], res["sl"], res["tp"]
        side = 1 if res["sens"] == "ACHAT" else -1
        risk = abs(entry - sl)
        be_trig = (entry + risk * BE_R * side) if BE_R else None
        data = {
            "date": str(session), "status": "valid", "label": LABEL,
            "sens": res["sens"], "side": side,
            "entry": entry, "sl": sl, "tp": tp, "risk": risk,
            "orH": res.get("orH"), "orL": res.get("orL"), "ctx": res.get("ctx"),
            "be_trig": be_trig, "be_r": BE_R, "tp_r": TP_R, "be_off": BE_OFF,
            "levels": res.get("levels"),
            "flags": {"entered": False, "be": False, "closed": False,
                      "reason": None, "journaled": False},
            "notified": {"entered": False, "be": False, "closed": False},
        }
    else:
        data = {"date": str(session), "status": "none"}
    with open(TRADE_FILE, "w") as f:
        json.dump(data, f)


def already_sent(session_date):
    try:
        with open(STATE_FILE) as f:
            return f.read().strip() == str(session_date)
    except FileNotFoundError:
        return False


def mark_sent(session_date):
    try:
        with open(STATE_FILE, "w") as f:
            f.write(str(session_date))
    except Exception as e:
        print("!! ecriture etat impossible:", e)


def main():
    if os.environ.get("OPR_TEST") == "1":
        msg = ("✅ TEST robot OPR — le canal Telegram fonctionne.\n\n"
               + fmt_setup("ACHAT", 30510.0, 30381.0, 30960.0)
               + "\n\n(exemple — donnees fictives)")
        send_telegram(msg)
        return

    # garde-fou horaire : la fenetre valide est 09:45-11:30 heure de New York
    # (gere automatiquement l'heure d'ete/hiver, quel que soit le cron UTC).
    now_ny = pd.Timestamp.now(tz=NY_TZ)
    if now_ny.weekday() >= 5:
        print("Week-end — rien a faire.")
        return

    WIN_START, WIN_END = dt.time(9, 45), dt.time(11, 30)
    EARLY_OK = dt.time(8, 30)
    # Declenche AVANT l'ouverture de la fenetre ? (cas hiver : un trigger
    # externe fixe en UTC tombe a 08:48 NY au lieu de 09:48 NY en ete.)
    # -> on ATTEND l'ouverture au lieu d'abandonner : un seul horaire de
    # declenchement fonctionne ainsi toute l'annee, sans reglage saisonnier.
    # (repo public = minutes GitHub Actions gratuites, l'attente ne coute rien)
    if now_ny.time() < WIN_START:
        if now_ny.time() >= EARLY_OK:
            target = now_ny.normalize() + pd.Timedelta(hours=9, minutes=46)
            wait_s = max((target - now_ny).total_seconds(), 0)
            print(f"Declenche a {now_ny:%H:%M} NY (avant la fenetre) — "
                  f"attente de {wait_s/60:.0f} min jusqu'a 09:46 NY...")
            time.sleep(wait_s)
            now_ny = pd.Timestamp.now(tz=NY_TZ)
        else:
            print(f"Declenche trop tot ({now_ny:%H:%M} NY, avant 08:30) — rien a faire.")
            return

    if not (WIN_START <= now_ny.time() <= WIN_END):
        print(f"Hors fenetre NY ({now_ny:%H:%M} NY) — rien a faire.")
        return

    session = now_ny.date()
    if already_sent(session):
        print(f"Deja envoye pour la session {session} — rien a faire.")
        return

    m5all = load_live(period="30d" if BAND_K > 0 else "7d")

    # --- Diagnostic temporaire : mesure le retard des donnees Yahoo ---
    if os.environ.get("OPR_DIAG") == "1":
        last = m5all.index[-1].tz_convert("UTC")
        nowu = pd.Timestamp.now(tz="UTC")
        lag = (nowu - last).total_seconds() / 60
        send_telegram(
            "🔧 Diagnostic données ^NDX (cloud, PC éteint)\n"
            f"Dernière bougie : {last:%H:%M} UTC\n"
            f"Maintenant : {nowu:%H:%M} UTC\n"
            f"➡️ Retard ≈ {lag:.0f} min"
        )

    today = session
    res = analyse(m5all, today)

    if res["trade"] is None:
        # donnees pas pretes : on n'envoie rien (un run de secours reessaiera)
        print("Donnees insuffisantes:", res["reason"])
        return

    if res["trade"] is True:
        if res.get("levels"):
            msg = fmt_setup_bande(res, today)
        else:
            msg = fmt_setup(res["sens"], res["entry"], res["sl"], res["tp"])
        msg += f"\n\n📊 {res['ctx']}\n⏰ Valable jusqu'a 17h30 — clôture avant 21h"
        if DK_INSTR and SOURCE != "dukascopy":
            msg += "\n(données de secours Yahoo : Dukascopy indisponible)"
        print(msg)
        sent = send_telegram(msg)
    else:
        # Option A : aucun message les jours sans setup (silence total)
        print(f"Pas de setup ({res['reason']}) — silence, aucun message envoye.")
        sent = True

    if sent:
        mark_sent(session)
        write_trade(session, res)


if __name__ == "__main__":
    main()

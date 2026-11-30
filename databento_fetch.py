#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telechargement Databento avec GARDE-FOU BUDGETAIRE.

Chaque requete est d'abord chiffree (metadata.get_cost, gratuit), puis :
  - refusee si le cumul du journal + son cout depasse le plafond (--cap) ;
  - sautee si le fichier existe deja (on ne repaie jamais une donnee).
Le journal des depenses est data/databento_ledger.csv (versionne).

La cle API : variable DATABENTO_API_KEY. Dans une session Claude Code cloud,
la cle est injectee par le proxy reseau : une valeur factice suffit.

Sous-commandes (S&P 500 / ES) :
  bars     bougies 1 min ES.c.0 (+ table des contrats du continu)
  futref   statistiques + definitions des futures ES (reglements, echeances)
  optstats OI + reglements de TOUTES les options ES (trimestrielles, EOM,
           hebdo, quotidiennes), fenetre 00:00-03:30 UTC de chaque jour :
           l'OI de la veille est publie vers 02:30 UTC et le reglement
           definitif vers 00:15 UTC. La 2e publication d'OI (15:00 UTC) tombe
           APRES l'ouverture US : la prendre serait regarder le futur.
  optdefs  definitions des options (strike, echeance, sous-jacent), 1 jour/semaine
  trades   transactions ES.c.0 sur des fenetres donnees (fichier CSV start,end)
"""
import argparse
import csv
import datetime as dt
import os
import sys
import time

import databento as db
import pandas as pd

DATASET = "GLBX.MDP3"
LEDGER = os.path.join("data", "databento_ledger.csv")

# Familles d'options sur E-mini S&P 500 (codes CME). ES = trimestrielles,
# EW = fin de mois, EW1-4 = vendredis, E?A/B/C/D = lundi/mardi/mercredi/jeudi
# (le chiffre = numero de semaine). Une famille absente un jour donne est
# simplement ignoree.
ES_OPT_PARENTS = (["ES", "EW", "EW1", "EW2", "EW3", "EW4"] +
                  [f"E{w}{d}" for d in "ABCD" for w in range(1, 6)])


def client():
    key = os.getenv("DATABENTO_API_KEY") or ("db-" + "x" * 29)   # proxy-injected
    return db.Historical(key)


def ledger_total():
    if not os.path.exists(LEDGER):
        return 0.0
    return float(pd.read_csv(LEDGER)["cost_usd"].sum())


def ledger_descs():
    if not os.path.exists(LEDGER):
        return set()
    return set(pd.read_csv(LEDGER)["desc"].astype(str))


def ledger_add(desc, cost, path):
    new = not os.path.exists(LEDGER)
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    with open(LEDGER, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["utc", "desc", "cost_usd", "file"])
        w.writerow([dt.datetime.utcnow().isoformat(timespec="seconds"), desc, f"{cost:.6f}", path])


class Budget:
    def __init__(self, cap, dry):
        self.cap, self.dry = cap, dry
        self.c = client()
        self.planned = 0.0

    def get(self, desc, path, **kw):
        if os.path.exists(path) or desc in ledger_descs():
            return "skip"          # deja paye (fichier present OU deja au journal)
        for attempt in range(4):
            try:
                cost = float(self.c.metadata.get_cost(dataset=DATASET, **kw))
                break
            except db.BentoClientError as e:
                if "symbology" in str(e) or "422" in str(e):
                    return "nosym"
                raise
            except Exception:
                time.sleep(2 ** attempt)
        else:
            raise RuntimeError("get_cost en echec : " + desc)
        spent = ledger_total()
        if self.dry:
            self.planned += cost
            return cost
        if spent + cost > self.cap:
            sys.exit(f"STOP budget : depense {spent:.2f} + {cost:.2f} > plafond {self.cap:.2f} ({desc})")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        for attempt in range(4):
            try:
                self.c.timeseries.get_range(dataset=DATASET, path=tmp, **kw)
                break
            except Exception as e:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        os.replace(tmp, path)
        ledger_add(desc, cost, path)
        return cost


def days(start, end):
    return [d.date() for d in pd.bdate_range(start, end)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["bars", "futref", "optstats", "optdefs", "trades", "ledger"])
    ap.add_argument("--start", default="2021-11-24")
    ap.add_argument("--end", default="2026-11-27")
    ap.add_argument("--raw", default="raw", help="dossier des fichiers bruts (hors depot)")
    ap.add_argument("--cap", type=float, default=115.0,
                    help="plafond total en $ (journal compris) ; credit 125 $, marge pour les achats hors journal")
    ap.add_argument("--windows", help="CSV start,end (UTC) pour 'trades'")
    ap.add_argument("--dry", action="store_true", help="chiffre sans rien acheter")
    a = ap.parse_args()
    B = Budget(a.cap, a.dry)
    tot = 0.0

    if a.cmd == "ledger":
        print(f"Depense cumulee : {ledger_total():.2f} $ / plafond {a.cap:.2f} $"); return

    if a.cmd == "bars":
        r = B.get("ES.c.0 ohlcv-1m", f"{a.raw}/es_ohlcv1m_{a.start}_{a.end}.dbn.zst",
                  symbols=["ES.c.0"], stype_in="continuous", schema="ohlcv-1m", start=a.start, end=a.end)
        print("bars", r)
    elif a.cmd == "futref":
        for sc in ("statistics", "definition"):
            r = B.get(f"ES.FUT {sc}", f"{a.raw}/es_fut_{sc}_{a.start}_{a.end}.dbn.zst",
                      symbols=["ES.FUT"], stype_in="parent", schema=sc, start=a.start, end=a.end)
            print(sc, r)
    elif a.cmd in ("optstats", "optdefs"):
        ds = days(a.start, a.end)
        if a.cmd == "optdefs":
            ds = [d for d in ds if d.weekday() == 0] or ds[:1]   # 1 jour par semaine
        sc = "statistics" if a.cmd == "optstats" else "definition"
        for i, d in enumerate(ds):
            s, e = f"{d}T00:00", f"{d}T03:30"
            path = f"{a.raw}/es_opt_{sc}/{d}.dbn.zst"
            if os.path.exists(path) or f"ES options {sc} {d}" in ledger_descs():
                continue
            syms = [p + ".OPT" for p in ES_OPT_PARENTS]
            r = B.get(f"ES options {sc} {d}", path, symbols=syms, stype_in="parent",
                      schema=sc, start=s, end=e)
            if r == "nosym":
                # une famille n'existe pas ce jour-la : on retire les absentes une par une
                ok = []
                for p in syms:
                    try:
                        B.c.metadata.get_cost(dataset=DATASET, symbols=[p], stype_in="parent",
                                              schema=sc, start=s, end=e)
                        ok.append(p)
                    except Exception:
                        pass
                r = B.get(f"ES options {sc} {d}", path, symbols=ok, stype_in="parent",
                          schema=sc, start=s, end=e) if ok else 0.0
            if isinstance(r, float):
                tot += r
            if i % 50 == 0:
                print(f"  {d}  cumul session {tot:.2f} $", flush=True)
        print(f"{sc} : {tot:.2f} $ {'(estimation)' if a.dry else ''}")
    elif a.cmd == "trades":
        w = pd.read_csv(a.windows)
        for _, r in w.iterrows():
            s, e = str(r["start"]), str(r["end"])
            path = f"{a.raw}/es_trades/{s.replace(':', '')}.dbn.zst"
            x = B.get(f"ES trades {s}", path, symbols=["ES.c.0"], stype_in="continuous",
                      schema="trades", start=s, end=e)
            if isinstance(x, float):
                tot += x
        print(f"trades : {tot:.2f} $ {'(estimation)' if a.dry else ''}")
    if not a.dry:
        print(f"Depense cumulee : {ledger_total():.2f} $ / plafond {a.cap:.2f} $")


if __name__ == "__main__":
    main()

# Passation — backtest S&P 500 order flow + niveaux d'options

À lire en premier par toute nouvelle session sur ce projet. État au 28/11/2026.

## Décisions prises avec l'utilisateur

- **Stratégie retenue : order flow + niveaux d'options**, sur le **S&P 500 (ES)** uniquement.
  Le Nasdaq viendra plus tard, avec un autre budget.
- **Budget : 97 % du crédit Databento de 125 $, soit un plafond de 121,25 $.**
  Une carte bancaire est enregistrée sur le compte : au-delà du crédit, c'est elle qui paie.
- **RÈGLE ABSOLUE : aucun achat Databento sans un « oui » explicite de l'utilisateur pour un
  montant précis.** Toujours chiffrer d'abord (`--dry`, gratuit), montrer le coût, attendre l'accord.
- Période visée : **5 ans** (nov. 2021 → nov. 2026), pour inclure le marché baissier 2022
  (gamma négatif). Pas encore confirmé explicitement par l'utilisateur.
- Pas de L2, MBO, cotations ni bid/ask des options : trop cher, inutile à l'échelle 1 minute.
- Calendrier macro (FOMC, CPI, NFP…), VIX et VIX1D journaliers : à ajouter, gratuits.

## Dépenses (détail dans `data/databento_ledger.csv`)

| Achat | Coût |
|---|---|
| Bougies 1 min ES.c.0, 5 ans | 6,43 $ |
| Statistiques futures ES, 5 ans | 0,20 $ |
| Définitions futures ES | 0,08 $ |
| Catalogue options ES, 58 semaines sur ~260 | 1,01 $ |
| 2 échantillons de test (hors journal) | < 0,25 $ |
| **Total** | **~7,95 $** |

## Données sauvegardées (`data/sp500/`)

- `es_ohlcv1m_2021-11-24_2026-11-27.dbn.zst` : bougies 1 min (lecture : `databento.DBNStore.from_file`)
- `es_futures_contracts.csv` : contrats ES et échéances
- `es_futures_stats.csv.gz` : règlements (stat 3), volume (6), OI (9) quotidiens des futures
- `es_options_instruments.csv.gz` : catalogue partiel des options ES

## Découvertes techniques (déjà intégrées au code)

1. **`ES.OPT` ne contient que les options trimestrielles.** Il faut aussi les familles
   `EW, EW1-EW4` (vendredis, fin de mois) et `E1A…E5D` (lundi à jeudi, dont le 0DTE).
   Liste dans `databento_fetch.py` (`ES_OPT_PARENTS`).
2. **Ne télécharger que la fenêtre 00:00–03:30 UTC** des statistiques d'options : le CME y publie
   le règlement définitif de J-1 (~00:15 UTC) et l'OI de J-1 (~02:30 UTC). Coût ~0,01 $/jour,
   ~15 $ sur 5 ans, au lieu de ~300 $ pour les journées entières.
   La 2e publication d'OI à 15:00 UTC tombe APRÈS l'ouverture US : interdit (biais du futur).
3. **Le continu `ES.c.0` ne roule qu'à l'échéance** ; les traders roulent ~8 jours avant.
   Les niveaux sont recalés sur le contrat le plus traité (`front_contract` dans `sp500_levels.py`).
   Reste à acheter les bougies du bon contrat pour les semaines de roll (~1 $).
4. Volatilité implicite : non fournie par le CME → Black-76 inverse sur le règlement
   (`sp500_levels.py`).

## Prochaines étapes (chacune soumise à l'accord de l'utilisateur)

1. Finir le catalogue des options : `python databento_fetch.py optdefs --raw raw` (~17 $).
2. Chiffrer puis acheter l'OI quotidien : `python databento_fetch.py optstats --dry --raw raw`
   puis sans `--dry` (~15 $). Le `--dry` jour par jour est lent (>2 h) : le regrouper par mois.
3. Adapter `sp500_levels.py` pour lire les fichiers compactés de `data/sp500/`, puis calculer
   les niveaux de chaque séance.
4. **Test des niveaux leurres** : le prix réagit-il plus à nos niveaux qu'à des niveaux
   aléatoires ? Si non, on arrête (économie du reste du budget).
5. Acheter les transactions ES seulement autour des niveaux (~40-75 $ sur 5 ans), puis
   backtest complet avec `backtest_flow_options.py` (à adapter à l'ES).

## Clé API Databento sur le PC

Sur le PC, la clé n'est pas injectée automatiquement comme dans le cloud.
Définir la variable d'environnement (terminal Windows), puis rouvrir le terminal :
```
setx DATABENTO_API_KEY "db-..."
```
Ne jamais coller la clé dans le chat ni la commiter. La clé collée dans le chat le 28/11
doit être révoquée sur le portail Databento si ce n'est pas déjà fait.

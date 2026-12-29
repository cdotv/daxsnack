# Strategy research

## Run without network access

From the repository root with dependencies installed, try all registered strategies on a synthetic daily series. No credentials, account state or market feed are needed for this example.

```bash
python - <<'PY'
import math
import pandas as pd
from core.strategies import get_registry

prices = [100 + i / 20 + 3 * math.sin(i / 6) for i in range(600)]
frame = pd.DataFrame(
    dict(open=prices, high=[p+1 for p in prices], low=[p-1 for p in prices],
         close=prices, volume=[1000+i%20 for i in range(600)]),
    index=pd.date_range("2020-01-01", periods=600),
)
for name, entry in get_registry().items():
    run = entry() if name == "Volume Second Entry" else entry
    result = run(frame, 10000)
    print(name, result.get("trades"))
PY
python tools/live_account_monte_carlo_svg.py --history examples/equity.json \
  --log '' --snapshot '' --json-out data/demo.json --svg-out data/demo.svg
```

The example equity history and its JSON and SVG reports are synthetic. The simulation samples blocks of historical returns. Change the seed, block length and number of paths to check sensitivity. For actual inputs keep equity history, snapshots and logs private. The plotting command gives an existing log priority over the history file, so leave the log argument empty to reproduce this example.

## Strategies and execution assumptions

The registry in `core/strategies/__init__.py` imports factories, runner dictionaries and module registration functions. `wireups.py` provides wrappers and parameter variants. Inspect the returned registry after changing imports because discovery can skip a broken module.

| Registry entry | Implementation and trade cycle |
| --- | --- |
| One-Day Hold | Buy at each close and measure the return to the next close. |
| Multi-Day Hold (2d), (3d), (5d) | Use every complete rolling window of that length. Windows overlap, so the baseline has different capital assumptions from a position-limited portfolio. |
| ATR No Timer | Enter long at the close with ATR-based profit and stop levels. The first hit ends the trade. See `atr_no_timer.py` for precedence when both levels are crossed. |
| Multi-Day ATR and Multi-Day ATR (x1.5) | Enter when the close exceeds the prior close plus 0.2 times prior ATR(14). Size by the risk fraction and distance to the stop. Use the configured ATR multiple and a holding deadline. |
| Volume Second Entry | Identify a directional move, pullback and renewed move. Apply trend, regime and execution filters, then simulate fills and exits using the selected parameters. |

For Volume Second Entry, read `volume_second_entry.py` in execution order. `_detect_entries` carries a flat close forward in the current direction. Up, down, up can go long above a weighted moving average. The inverse can go short below it. The breakout variant tests the pullback extreme since the moving average cross, with a prior-swing fallback. Optional filters include swing length and color, wick and body geometry, retracement, trend slope, ADX, efficiency ratio and stochastic side. `vse_deterministic_filters.py` supplies shared computations. The separate `entry_signals*.py` modules expose additional ATR, RSI and combined signal helpers.

`_apply_prev_bar_opposite_block` handles competing signals. `_run_trades` handles trade sizing, bid/ask fills, touch confirmation, signal stops, trailing timing, volume exits, color conditions and holding limits. Hourly confirmation uses a completed daily signal frozen for the following trading day. Check intraday coverage before interpreting results. Compare `core/vse_live_evaluator.py` and the stream commands with the simulation using `tools/vse_check_filter_parity.py` and the timing, parity and holdout tests.

## Data and backtests

* `data/manual_instruments.json` maps symbols, names and broker epics. `gslo_min_stop.json` records minimum stop distances. Revalidate those constraints with your own broker before use.
* `overrides_custom.json` contains per-instrument strategy settings. `best_strategies.json` is a historical output. Review or regenerate it before using it as input. The instrument gate, gate history, model acceptance, strategy histories and override events document decisions. Private Git references are cleared. Parameter hashes identify related records.
* `vse_best_runs*.json` and `vse_refine_*.json` contain search outputs for instruments and windows. Inspect the stored objective, sample period, selected parameters, metrics and available trade samples together. Older schemas differ. Preserve these files before running tools that update them.
* Supply candles you are authorized to use under `data/candles/EPIC_DAY.csv` and `EPIC_HOUR.csv`. Use ascending dates, numeric open/high/low/close/volume columns and corresponding bid and ask columns when available. The fetcher writes date, open, high, low, close, volume, open_bid, open_ask, high_bid, high_ask, low_bid, low_ask, close_bid and close_ask. Ensure timestamps and sessions agree across time frames. Set `DAXSNACK_EXTRA_CANDLE_REPO_ROOTS` only for explicitly trusted local datasets.
* With isolated demo credentials, `python manage.py fetch_candles --epic GOLD --max 500 --hourly` fetches data. The following examples can contact the provider or write local files. Run research away from an active execution worker.

```bash
python backtest_all.py --universe GOLD --strategies "Volume Second Entry" \
  --back 300 --forward 100 --fetch_max 450 --dry-run
python tools/vse_find_best_by_sharpe.py --epic GOLD --days 480 --fast \
  --objective robust --holdout-days 60 --embargo-days 5 --out data/demo-search.json
python tools/vse_refine_params.py --help
python tools/vse_stability_check.py --help
python tools/portfolio_compare.py --help
python tools/vse_build_instrument_gate.py --help
python tools/vse_optimize_and_update.py --help
```

The backtest driver can authenticate and refresh caches even during a dry run. The back window precedes the forward window. A search's holdout and embargo are calendar days. Include enough earlier candles for indicator warmup and keep evaluation returns separate. The search loads cached daily candles. Start with a small universe, a narrow grid and one numerical worker. Missing data can produce no candidates.

## Optimization and validation

The search performs an initial sweep followed by local refinement or a wider grid. The refinement, stability, touch-confirmation and statistics modules share the policy and selection helpers. In `vse_objective.rank_candidate` the ranking tuple starts with qualification and policy score. Robust ranking then considers window availability, penalized median Sharpe, recent performance, consistency, worst windows, drawdown, trade counts and Monte Carlo tails. Raw ranking has a separate order and retains the policy checks. `build_selection_reason` records the inputs to the decision.

Inspect skipped candidates, sample sizes, transaction costs, holdout performance and the newest test period before accepting a change. Compare portfolio overlap, available cash, simultaneous trade limits and crypto caps. The gate can exclude instruments independently of their individual ranking. The orchestration tool's `--apply` option changes model files. Review backups and the target directory first. Record the data window, parameters, command, objective, software version and seed so another contributor can reproduce the run.

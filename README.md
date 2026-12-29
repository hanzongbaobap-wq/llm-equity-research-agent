# llm-equity-research-agent

LLM-driven equity research agent platform for the A-share market: Chan-theory
technical analysis, multi-strategy screening, market-sentiment cycles, sector
money-flow tracking, and an LLM orchestration layer — exposed over a FastAPI
surface and driven by scheduled automation.

All code in this repository is original work. These modules power a research
agent stack that has run in daily production use for 6+ months.

## What it does

Every trading day the platform runs an autonomous research pipeline:

```
quote fetch (Tencent public API)
      │
      ▼
Chan-theory analysis ──► strategy screens ──► candidate pools (tiered)
      │                                              │
      ▼                                              ▼
market sentiment / sector flow ──────────► LLM board judgment & ranking
                                                     │
                                                     ▼
                              decision signals ──► backtest / eval loop
                                                     │
                                                     ▼
                                    FastAPI surface · reports · alerts
```

## Module map (24 service modules · 9 API endpoints)

### Chan-theory analysis engine
| Module | Role |
|---|---|
| `src/services/chan_pine_engine.py` | Fractal / pivot (zhongshu) / buy-sell-point detection with divergence judgment |
| `src/services/chan_pine_screen.py` | Full-market screening on Chan signals, incremental recompute |
| `src/services/chan_pine_plot.py` | Signal visualization overlays |
| `src/services/sector_chan_service.py` | Sector-level Chan structure scoring (shared engine across strategies) |

### Strategy & screening
| Module | Role |
|---|---|
| `src/services/gaobai_screen.py` | Multi-timeframe third-buy strategy screener (daily + 30m + 5m confirmation) |
| `src/services/lpp_screen.py` | Secondary screening pass |
| `src/services/user_pool_scan.py` / `user_pool_open.py` | Watchlist pool ingestion & tiered scanning (T1/T2) |
| `src/services/theme_pool.py` | Theme/sector candidate pooling |
| `src/services/screening/monthly_gate.py` | Global pre-filter gate |

### Market sentiment & cycles
| Module | Role |
|---|---|
| `src/services/market_mood.py` / `market_mood_intraday.py` | Daily & intraday sentiment gauges |
| `src/services/market_sentiment_service.py` | Sentiment aggregation service |
| `src/services/mood_cycle_service.py` | Sentiment-cycle phase modeling (ZigZag-based cycle stages) |

### Sector money flow & momentum
| Module | Role |
|---|---|
| `src/services/sector_flow_service.py` | Sector money-flow tracking |
| `src/services/sector_momentum_service.py` | Relative-strength momentum ranking |

### Backtesting & evaluation
| Module | Role |
|---|---|
| `src/services/gaobai_backtest.py` | Strategy backtests |
| `src/services/gaobai_event_backtest.py` (+ v3, v4) | Event-driven backtests with explicit no-lookahead enforcement; iterative versions each closed a specific bias hole |
| `src/services/gaobai_hist_scan.py` / `gaobai_pool_init.py` | Historical scanning & pool initialization |

### LLM orchestration
| Module | Role |
|---|---|
| `src/services/llm_board.py` | LLM judgment & ranking board (multi-model, structured output, token-budget aware) |

### Auction monitoring
| Module | Role |
|---|---|
| `src/services/auction_history.py` | Opening-auction data history & gates |

### API surface (FastAPI)
`api/v1/endpoints/` — auction, chanpine, llm_board, market_mood, mood_cycle,
news_radar, sector_flow, sector_momentum, theme_pool.

### Data layer
| Module | Role |
|---|---|
| `data_provider/tencent_fetcher.py` | Daily / weekly / minute K-lines from Tencent public quote endpoints (no API key, symbol auto-normalization, retry-safe) |

## Engineering notes

- **Token cost is a first-class constraint.** LLM calls are budgeted and
  structured-output enforced; ranking pipelines are designed so downstream code
  never parses free-form text.
- **Evals before vibes.** Signals are tracked to realized outcomes and fed back
  into performance weights; backtests explicitly forbid lookahead (signal-time
  snapshots, no same-bar fills).
- **Production discipline.** Minimal-diff patching, config-change verification
  before restart, task recovery after crashes, summary-to-console /
  detail-to-files logging policy.

## Getting started

```bash
pip install -r requirements.txt
```

The Chan engine depends on the external `chan.py` library
(<https://github.com/Vespa314/chan.py>) — install it and make it importable
on `PYTHONPATH`.

```python
from data_provider.tencent_fetcher import TencentFetcher
from src.services.chan_pine_engine import analyze

tf = TencentFetcher()
df = tf.get_daily_data("600519", days=300)   # -> DataFrame: date/open/close/high/low/volume
result = analyze(df, code="600519")          # Chan structure + buy/sell points
```

## Tech stack

`Python` · `pandas` · `FastAPI` · `requests` · `chan.py` · `akshare` · SQLite persistence

## License

MIT © 2026 Zongbao Han ([hanzongbaobap-wq](https://github.com/hanzongbaobap-wq))

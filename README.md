# Portfolio Auditor

An automated, agentic portfolio risk auditor that delivers a daily Chinese-language advisor report to WhatsApp / Telegram. It enforces a strict **hybrid agentic architecture** — a Python deterministic engine owns every number on the page, an LLM is allowed to write *only* the qualitative narrative slots — making the system fast, auditable, and immune to numerical hallucination.

> **Why this exists.** Generic "ask GPT about my portfolio" pipelines hallucinate prices, misquote P/E ratios, and fabricate news citations. Real money requires deterministic math, real-time multi-source data, and citation-grounded commentary. This project is a production-grade pattern for that.

---

## Highlights

- **Skeleton + narrative slots** — Python deterministically renders the entire report (market state, positions table, exact share-level rebalancing trades). The LLM only fills 10+ short narrative placeholders (`{{S1_MACRO}}`, `{{S2_QQQM}}`, `{{S4_WATCHLIST}}`, ...) under a strict JSON contract with retry-on-missing-slot logic.
- **Anti-hallucination prompt contract** — only three numbers (VIX, CNN F&G, QQQM P/E) are whitelisted for the LLM to quote. Every news sentence requires a verbatim `[domain.com]` citation. The skeleton enforces the rest.
- **Real-time data with provenance & multi-source fallback** — every metric (VIX, CNN Fear & Greed, QQQM P/E, ETF prices) is fetched live and tagged with the originating source domain. Each metric has a primary source plus 2-3 fallbacks (Yahoo Finance → Stooq → CBOE → FMP → Brave Search).
- **Top-10 holdings drill-down** — for each ETF, fetches the current top holdings via `yfinance.funds_data` and pulls dedicated news for the top three constituents from Brave Search.
- **Categorized macro briefing** — eight-category news scan (geopolitics, monetary policy, earnings, AI, semiconductors, energy, crypto, FX) with global deduplication.
- **Deterministic state machine** — the classic three-light model (`RED`/`YELLOW`/`GREEN`) drives take-profit and buy-the-dip thresholds. Trade suggestions are pre-computed in Python and embedded into the prompt as fixed strings — the LLM is forbidden from inventing them.
- **Direct Ollama HTTP** — bypasses Windows' 32 KB CLI argument limit by POSTing to Ollama's OpenAI-compatible `/v1/chat/completions` endpoint, allowing arbitrarily large structured prompts.
- **Multi-channel delivery** — WhatsApp via the OpenClaw gateway, or Telegram bot for cloud deploys.

---

## Architecture

```
                     ┌──────────────────────────────────────────┐
                     │            DETERMINISTIC LAYER           │
                     │      (single source of numerical truth)  │
                     └──────────────────────────────────────────┘
                                       │
   yfinance ──┐                        │
   Stooq      ├─→ web_scraper.py ──────┤
   CBOE       │   (multi-source        │     market_logic.py
   FMP        │    fetch + provenance) │   ┌────────────────────┐
   Brave ─────┘                        │   │ evaluate_market_   │
                                       └─→ │   state(VIX,F&G,PE)│
                                           │ → RED/YELLOW/GREEN │
                                           │ calculate_         │
                                           │   portfolio_deltas │
                                           │ → BUY/SELL/HOLD    │
                                           └─────────┬──────────┘
                                                     │
                                                     ▼
                                       _build_report_skeleton()
                                                     │
                          (deterministic table, trade list,
                           CIO reminder, citation footer)
                                                     │
                                                     ▼
                                       skeleton with {{SLOT}}s
                                                     │
                                                     ▼
                     ┌──────────────────────────────────────────┐
                     │              LLM NARRATIVE LAYER         │
                     │         (qualitative commentary only)    │
                     └──────────────────────────────────────────┘
                                                     │
                                       _request_narrative_slots()
                                                     │
                              POST /v1/chat/completions  ←  Ollama
                              (qwen3-coder:30b, strict JSON,
                              whitelist-only numerics, retry)
                                                     │
                                                     ▼
                                  _merge_skeleton_with_slots()
                                                     │
                                                     ▼
                              ┌────────────────────────────────┐
                              │  WhatsApp (OpenClaw)           │
                              │  Telegram (bot API)            │
                              └────────────────────────────────┘
```

---

## Project layout

```
portfolio-auditor/
├── main.py                       # Orchestration, prompt construction, slot merging, delivery
├── skills/
│   ├── market_logic.py           # Deterministic state machine + delta calculator
│   └── web_scraper.py            # Multi-source fetchers (prices, VIX, F&G, P/E, news, holdings)
├── config/
│   ├── agent.yaml                # Agent + tool declarations (OpenClaw)
│   └── system_prompt.txt         # Chinese financial-advisor persona + report structure rules
├── tests/
│   ├── test_market_logic.py
│   └── test_web_scraper.py
├── requirements.txt
├── run_audit.bat                 # Windows launcher (auto-starts Ollama + OpenClaw gateway)
├── .env.example                  # Environment template — copy to .env
└── README.md
```

---

## Deterministic state machine

Priority order: `RED` → `GREEN` → `YELLOW`.

| State | Trigger | Take-profit | Buy-the-dip |
|-------|---------|------------|-------------|
| `RED`    | `VIX < 14` **OR** `CNN F&G > 80` **OR** `QQQM P/E ≥ 38` | `+1.0%` | `-3.0%` |
| `GREEN`  | `VIX > 30` **AND** `CNN F&G < 20` | `+3.0%` | `-1.5%` |
| `YELLOW` | otherwise | `+2.0%` | `-2.0%` |

Trade decision: `delta = current_weight_pct - target_weight_pct`
- `delta ≥ take_profit` → SELL excess, park in safe haven (USFR/SGOV)
- `delta ≤ buy_dip` → BUY using safe-haven reserves
- otherwise → HOLD

These are computed in `skills/market_logic.py` and the resulting trade suggestions are written into the prompt as fixed strings — the LLM cannot deviate.

---

## Quickstart

### Prerequisites
- Python 3.10+
- An LLM endpoint (Ollama locally, or any OpenAI-compatible API)
- A free [Brave Search API](https://api.search.brave.com/) key for news + fallbacks
- A messaging channel: a Telegram bot, or [OpenClaw](https://github.com/openclaw/openclaw) for WhatsApp

### Setup

```bash
git clone https://github.com/<your-username>/portfolio-auditor.git
cd portfolio-auditor

python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# fill in BRAVE_API_KEY, TELEGRAM_BOT_TOKEN/CHAT_ID, PORTFOLIO_*
```

### Run once

```bash
python main.py
```

This produces a complete report on stdout, archives it to `.cache/`, and dispatches to your configured channel.

---

## Scheduling

### Linux cron (DST-safe Eastern Time)

```cron
CRON_TZ=America/New_York
0 8,12,17 * * * cd /opt/portfolio-auditor && /opt/portfolio-auditor/.venv/bin/python main.py >> /var/log/portfolio-auditor.log 2>&1
```

### Windows Task Scheduler

`run_audit.bat` is the bundled launcher — it auto-starts Ollama and the OpenClaw gateway if they aren't running, captures the full run log to `.cache/run_audit_latest.log`, then runs `python main.py`. Schedule it three times daily; the included tasks survive battery transitions and wake the machine to fire.

### GitHub Actions (cloud, DST-safe gate)

GitHub cron runs in UTC. To remain strict to ET, trigger hourly and gate inside the job:

```yaml
name: Portfolio Auditor
on:
  schedule:
    - cron: "0 * * * *"
  workflow_dispatch:

jobs:
  run-audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.11" }
      - run: pip install -r requirements.txt
      - name: Run only at 08/12/17 ET
        env:
          BRAVE_API_KEY:           ${{ secrets.BRAVE_API_KEY }}
          TELEGRAM_BOT_TOKEN:      ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID:        ${{ secrets.TELEGRAM_CHAT_ID }}
          PORTFOLIO_TARGET_WEIGHTS:${{ secrets.PORTFOLIO_TARGET_WEIGHTS }}
          PORTFOLIO_CURRENT_SHARES:${{ secrets.PORTFOLIO_CURRENT_SHARES }}
        run: |
          ET_HOUR=$(TZ=America/New_York date +%H)
          ET_MIN=$(TZ=America/New_York date +%M)
          if [[ "$ET_MIN" == "00" && ( "$ET_HOUR" =~ ^(08|12|17)$ ) ]]; then
            python main.py
          else
            echo "Outside scheduled window — skipping."
          fi
```

> Cloud caveat: GitHub free runners cap at 7 GB RAM, so 30B-class local models won't fit. Switch `OLLAMA_MODEL` to a hosted endpoint (Groq, OpenAI, Gemini) for cloud execution. WhatsApp Web pairing also won't survive ephemeral runners — Telegram is recommended for cloud.

---

## Development

```bash
# Run unit tests
python -m unittest discover tests -v

# Smoke test the deterministic engine standalone
python -m skills.market_logic
```

---

## Design notes

**Why the skeleton + slots split?** Early iterations passed the entire briefing (~70 KB JSON: macro news, holdings news, prices, weights) to the LLM and asked it to write the full report. Failure modes:
1. Windows command-line argument limit (32 KB) blocked subprocess invocation — fixed by direct HTTP to Ollama.
2. Even with a 70K-context model, the LLM hallucinated specific numbers ("CPI回落至 2.1%", "NVIDIA 季度营收同比增长 45%") that weren't in the briefing.
3. Layout drift across runs.

The skeleton-and-slots split solves all three: the LLM never sees a number it isn't allowed to repeat, and Python guarantees the layout. Slot output is validated and any missing slot triggers a single retry with a tighter prompt.

**Why qwen3-coder:30b?** Tested gemma-4-e4b, qwen3-8b, qwen3.5-9b, qwen3-coder-30b. Coder variants follow strict JSON schema and short-output instructions far better than chat-tuned models of the same size. The 30B variant was the smallest model that consistently respected the numeric whitelist and the `[domain]` citation contract.

**Why multi-source data?** Yahoo Finance occasionally rate-limits or returns stale ETF prices on volatile days. The fetch cascade (`yfinance` → `stooq.com` → `cboe.com` → FMP → Brave Search) ensures the report fails loudly if and only if every source is down — never with stale silent data when `REQUIRE_REALTIME_DATA=true`.

---

## License

MIT — see [`LICENSE`](./LICENSE).

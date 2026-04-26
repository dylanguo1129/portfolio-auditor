"""Main entrypoint for the automated portfolio risk auditor."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

import requests
from dotenv import load_dotenv

from skills.market_logic import run_market_audit
from skills.web_scraper import (
    brave_search_news,
    get_etf_top_holdings,
    get_portfolio_news_past_24h,
    get_yahoo_finance_data,
)


REQUIRED_RISK_KEYS = ["QQQM", "AVUV", "SOXQ", "NLR", "JQUA", "COWZ", "IBIT"]
SAFE_HAVEN_KEYS = ["SGOV", "USFR"]

# ETF metadata used for prompt context + report grouping.
ETF_PROFILES: Dict[str, Dict[str, str]] = {
    "QQQM": {"name_zh": "纳斯达克 100 (QQQM)", "category": "core_growth"},
    "SOXQ": {"name_zh": "半导体 (SOXQ)", "category": "core_growth"},
    "AVUV": {"name_zh": "美国小盘价值 (AVUV)", "category": "value"},
    "COWZ": {"name_zh": "高自由现金流 (COWZ)", "category": "value"},
    "NLR":  {"name_zh": "全球核能/铀 (NLR)", "category": "thematic"},
    "IBIT": {"name_zh": "比特币现货 (IBIT)", "category": "thematic"},
    "JQUA": {"name_zh": "美股质量因子 (JQUA)", "category": "quality"},
    "USFR": {"name_zh": "浮动利率短债 (USFR)", "category": "cash"},
    "SGOV": {"name_zh": "0-3 月美债 (SGOV)", "category": "cash"},
}

# Special-case briefings for ETFs that don't expose a public top-holdings table
# (treasury-bill and crypto wrappers). These are merged into the briefing JSON.
SYNTHETIC_HOLDINGS_BRIEFING: Dict[str, Dict[str, Any]] = {
    "IBIT": {
        "note": "比特币现货 ETF：底层资产为 BTC，无公开个股权重。",
        "news_query": "Bitcoin BTC spot ETF inflows price news past 24 hours",
    },
    "USFR": {
        "note": "浮动利率短期国债 ETF：底层为 1-3 月美国国债，对应美联储政策利率。",
        "news_query": "US Treasury bill yield Fed rate decision past 24 hours",
    },
    "SGOV": {
        "note": "0-3 月美债 ETF：底层为短期美债，对应隔夜逆回购与 SOFR。",
        "news_query": "US 1 month Treasury bill yield SOFR Fed past 24 hours",
    },
}

MACRO_BRIEFING_QUERIES: List[Dict[str, str]] = [
    {"category": "fed_rates", "label": "美联储与利率",
     "query": "Federal Reserve interest rate decision FOMC inflation past 24 hours"},
    {"category": "geopolitics_china", "label": "中美关系与中国",
     "query": "US China trade tariffs Taiwan tensions semiconductor export controls past 24 hours"},
    {"category": "geopolitics_mideast", "label": "中东局势",
     "query": "Iran Israel oil supply Red Sea Middle East conflict past 24 hours"},
    {"category": "geopolitics_russia", "label": "俄乌与欧洲",
     "query": "Russia Ukraine war Europe energy NATO sanctions past 24 hours"},
    {"category": "tech_earnings", "label": "美股科技龙头财报",
     "query": "tech earnings Nvidia Apple Microsoft Amazon Google Meta past 24 hours"},
    {"category": "ai_semis", "label": "AI 与半导体",
     "query": "AI chip demand semiconductor capex TSMC Nvidia Broadcom past 24 hours"},
    {"category": "energy_oil", "label": "能源与油价",
     "query": "crude oil price OPEC supply natural gas LNG past 24 hours"},
    {"category": "us_economy", "label": "美国宏观经济",
     "query": "US CPI PCE jobs report retail sales housing past 24 hours"},
]


FEAR_GREED_LABEL_ZH = (
    (0, 25, "极度恐慌 (Extreme Fear)"),
    (25, 45, "恐慌 (Fear)"),
    (45, 55, "中性 (Neutral)"),
    (55, 75, "贪婪 (Greed)"),
    (75, 100, "极度贪婪 (Extreme Greed)"),
)


def _classify_fear_greed(value: float) -> str:
    for low, high, label in FEAR_GREED_LABEL_ZH:
        if low <= value <= high:
            return label
    return "未知"


def _resolve_openclaw_argv() -> List[str]:
    """Prefer invoking ``node openclaw.mjs`` directly so multiline ``--message`` args
    survive Windows ``cmd.exe`` parsing (which truncates batch ``%*`` arguments at
    the first newline). Falls back to the ``openclaw`` CLI shim only for callers
    that pass single-line arguments.
    """
    node_bin = os.getenv("OPENCLAW_NODE_BIN", "").strip() or r"C:\Program Files\nodejs\node.exe"
    mjs_path = (
        os.getenv("OPENCLAW_MJS_PATH", "").strip()
        or r"C:\Users\dylan\AppData\Roaming\npm\node_modules\openclaw\openclaw.mjs"
    )
    if os.path.exists(node_bin) and os.path.exists(mjs_path):
        return [node_bin, mjs_path]
    candidate = os.getenv("OPENCLAW_BIN", "").strip()
    if candidate:
        return [candidate]
    default_cmd = r"C:\Users\dylan\AppData\Roaming\npm\openclaw.cmd"
    if os.path.exists(default_cmd):
        return [default_cmd]
    return ["openclaw"]


def _openclaw_env() -> Dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = (
        "C:\\Program Files\\nodejs;C:\\Users\\dylan\\AppData\\Roaming\\npm;"
        + env.get("PATH", "")
    )
    return env


def _load_json_env(name: str, default: Dict[str, float] | None = None) -> Dict[str, float]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default or {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Environment variable {name} must be valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Environment variable {name} must contain a JSON object.")
    return {str(k).upper(): float(v) for k, v in parsed.items()}


def _validate_target_weights(target_weights: Dict[str, float]) -> None:
    missing = [t for t in REQUIRED_RISK_KEYS if t not in target_weights]
    if missing:
        raise ValueError(f"PORTFOLIO_TARGET_WEIGHTS missing required tickers: {missing}")
    if not any(ticker in target_weights for ticker in SAFE_HAVEN_KEYS):
        raise ValueError(
            f"PORTFOLIO_TARGET_WEIGHTS must include one safe-haven ticker from: {SAFE_HAVEN_KEYS}"
        )


def _build_holdings_from_shares(
    shares: Dict[str, float],
    prices: Dict[str, float],
    target_weights: Dict[str, float],
) -> Tuple[Dict[str, float], Dict[str, Dict[str, float]], float]:
    """Compute live position table from share counts and realtime prices.

    Returns:
        (current_weights_pct, positions, total_value_usd)
        - current_weights_pct: ticker -> weight in percent (sums to ~100).
        - positions: ticker -> {shares, price, value_usd, weight_pct, target_pct, delta_pct}.
        - total_value_usd: sum of all position values in USD.
    """
    if not shares:
        raise ValueError("PORTFOLIO_CURRENT_SHARES is empty; cannot compute live holdings.")

    missing_prices: List[str] = []
    values: Dict[str, float] = {}
    for ticker, qty in shares.items():
        price = float(prices.get(ticker, 0.0) or 0.0)
        if price <= 0:
            missing_prices.append(ticker)
            continue
        values[ticker] = float(qty) * price
    if missing_prices:
        raise ValueError(
            f"Realtime price unavailable for shares-held tickers: {missing_prices}. "
            "Refusing to compute weights from incomplete data."
        )

    total = float(sum(values.values()))
    if total <= 0:
        raise ValueError("Total portfolio value computed as zero; cannot derive weights.")

    weights_pct: Dict[str, float] = {}
    positions: Dict[str, Dict[str, float]] = {}
    for ticker, qty in shares.items():
        price = float(prices[ticker])
        value = values[ticker]
        weight = (value / total) * 100.0
        target = float(target_weights.get(ticker, 0.0))
        positions[ticker] = {
            "shares": float(qty),
            "price_usd": round(price, 4),
            "value_usd": round(value, 2),
            "weight_pct": round(weight, 2),
            "target_pct": round(target, 2),
            "delta_pct": round(weight - target, 2),
        }
        weights_pct[ticker] = round(weight, 4)

    safe_haven = next((t for t in SAFE_HAVEN_KEYS if t in target_weights), None)
    if safe_haven and safe_haven not in shares:
        target = float(target_weights[safe_haven])
        positions[safe_haven] = {
            "shares": 0.0,
            "price_usd": round(float(prices.get(safe_haven, 0.0)), 4),
            "value_usd": 0.0,
            "weight_pct": 0.0,
            "target_pct": round(target, 2),
            "delta_pct": round(0.0 - target, 2),
        }
        weights_pct[safe_haven] = 0.0
    return weights_pct, positions, round(total, 2)


def _search_news_past_24h() -> List[Dict[str, Any]]:
    """Legacy thin wrapper kept for back-compat / fallback path."""
    queries = [
        "macroeconomic events past 24 hours",
        "geopolitical shifts past 24 hours",
        "QQQM top holdings news past 24 hours",
        "AVUV top holdings news past 24 hours",
        "SOXQ top holdings news past 24 hours",
        "NLR top holdings news past 24 hours",
        "JQUA top holdings news past 24 hours",
        "COWZ top holdings news past 24 hours",
        "IBIT top holdings news past 24 hours",
        "USFR treasury bill yield policy news past 24 hours",
    ]
    return get_portfolio_news_past_24h(queries=queries, limit_per_query=3)


def _normalise_ticker_for_search(symbol: str) -> str:
    """Convert ``yfinance`` symbols (e.g. ``CCO.TO``, ``BRK-B``) into search-friendly text."""
    base = symbol.split(".")[0].split("-")[0]
    return base.strip().upper()


def _collect_etf_holding_briefings(
    target_weights: Dict[str, float],
    holdings_per_etf: int = 10,
    news_per_holding: int = 2,
    holdings_for_news: int = 3,
) -> Dict[str, Dict[str, Any]]:
    """Per-ETF briefing: top-N holdings + recent news on the heaviest constituents.

    Returns a dict keyed by ETF ticker, each entry shaped as::

        {
          "name_zh": str,
          "category": str,
          "note": str | "",
          "top_holdings": [{"symbol", "name", "weight_pct"} ...],
          "holdings_news": [
              {"holding": str, "title": str, "url": str, "source": str, "age": str}
          ],
        }

    News is fetched only for the top ``holdings_for_news`` constituents per ETF,
    and deduplicated globally so the same stock isn't re-queried for ETFs with
    overlapping holdings (QQQM ↔ JQUA, etc.).
    """
    briefings: Dict[str, Dict[str, Any]] = {}
    seen_holding_news: Dict[str, List[Dict[str, str]]] = {}

    for etf in target_weights.keys():
        profile = ETF_PROFILES.get(etf, {"name_zh": etf, "category": "other"})
        synthetic = SYNTHETIC_HOLDINGS_BRIEFING.get(etf)
        entry: Dict[str, Any] = {
            "name_zh": profile.get("name_zh", etf),
            "category": profile.get("category", "other"),
            "note": "",
            "top_holdings": [],
            "holdings_news": [],
        }

        try:
            holdings = get_etf_top_holdings(etf, count=holdings_per_etf)
        except Exception as exc:
            holdings = []
            entry["note"] = f"持仓表抓取失败：{exc}"

        if holdings:
            entry["top_holdings"] = holdings
            for holding in holdings[:holdings_for_news]:
                hsym = str(holding.get("symbol", "")).strip()
                if not hsym:
                    continue
                lookup = _normalise_ticker_for_search(hsym)
                if lookup in seen_holding_news:
                    for row in seen_holding_news[lookup]:
                        entry["holdings_news"].append({**row, "etf": etf})
                    continue
                hname = str(holding.get("name", "")).strip()
                query = f"{hname} {hsym} stock news"
                articles = brave_search_news(
                    query=query,
                    count=news_per_holding,
                    freshness="pd",
                )
                normalised: List[Dict[str, str]] = []
                for article in articles:
                    normalised.append(
                        {
                            "holding": hsym,
                            "holding_name": hname,
                            "title": article.get("title", ""),
                            "url": article.get("url", ""),
                            "source": article.get("source", ""),
                            "age": article.get("age", ""),
                        }
                    )
                seen_holding_news[lookup] = normalised
                for row in normalised:
                    entry["holdings_news"].append({**row, "etf": etf})
        elif synthetic:
            entry["note"] = synthetic.get("note", "")
            articles = brave_search_news(
                query=synthetic.get("news_query", f"{etf} ETF news"),
                count=news_per_holding * 2,
                freshness="pd",
            )
            for article in articles:
                entry["holdings_news"].append(
                    {
                        "holding": etf,
                        "holding_name": profile.get("name_zh", etf),
                        "title": article.get("title", ""),
                        "url": article.get("url", ""),
                        "source": article.get("source", ""),
                        "age": article.get("age", ""),
                    }
                )

        briefings[etf] = entry
    return briefings


def _collect_macro_briefing(items_per_category: int = 4) -> Dict[str, List[Dict[str, str]]]:
    """Fetch deeper macro / geopolitical / economic news, grouped by category.

    Returns ``{category_label: [article rows]}``. Empty categories are kept so the
    LLM/fallback can clearly indicate which topics had no live coverage.
    """
    out: Dict[str, List[Dict[str, str]]] = {}
    for entry in MACRO_BRIEFING_QUERIES:
        label = entry["label"]
        rows = brave_search_news(
            query=entry["query"],
            count=items_per_category,
            freshness="pd",
        )
        out[label] = [
            {
                "category_key": entry["category"],
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "source": r.get("source", ""),
                "age": r.get("age", ""),
                "description": r.get("description", ""),
            }
            for r in rows
        ]
    return out


def _flatten_news_for_provenance(
    macro_briefing: Dict[str, List[Dict[str, str]]],
    etf_briefings: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Build a flat news list (used by sources footer + fallback) from rich briefings."""
    flat: List[Dict[str, Any]] = []
    seen_urls: set = set()
    for label, rows in macro_briefing.items():
        for r in rows:
            url = str(r.get("url", "")).strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            flat.append(
                {
                    "query": label,
                    "title": r.get("title", ""),
                    "url": url,
                    "source": r.get("source", ""),
                    "published_utc": r.get("age", ""),
                    "discovered_via": "brave-search",
                }
            )
    for etf, entry in etf_briefings.items():
        for r in entry.get("holdings_news", []) or []:
            url = str(r.get("url", "")).strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            flat.append(
                {
                    "query": f"{etf} top-holdings",
                    "title": r.get("title", ""),
                    "url": url,
                    "source": r.get("source", ""),
                    "published_utc": r.get("age", ""),
                    "discovered_via": "brave-search",
                }
            )
    return flat


def _compute_suggested_trades(
    audit_output: Dict[str, Any],
    positions: Dict[str, Dict[str, float]],
    total_value_usd: float,
) -> List[Dict[str, Any]]:
    """Deterministic share-level rebalance instructions the LLM must narrate verbatim.

    For every non-HOLD recommendation we compute the integer share count required to
    bring the position back to its target weight (rounded down so we never overshoot).
    """
    recs = audit_output.get("recommendations", {}) or {}
    trades: List[Dict[str, Any]] = []
    for ticker in sorted(recs.keys()):
        row = recs[ticker]
        if not isinstance(row, dict):
            continue
        action = str(row.get("action", "HOLD"))
        if action == "HOLD" or ticker not in positions:
            continue
        position = positions[ticker]
        price = float(position["price_usd"]) or 0.0
        if price <= 0:
            continue
        target_weight = float(position["target_pct"]) / 100.0
        target_value = total_value_usd * target_weight
        delta_value = position["value_usd"] - target_value
        if delta_value > 0 and "SELL" in action.upper():
            shares_to_trade = int(delta_value // price)
            direction = "SELL"
        elif delta_value < 0 and "BUY" in action.upper():
            shares_to_trade = int(abs(delta_value) // price)
            direction = "BUY"
        else:
            continue
        if shares_to_trade <= 0:
            continue
        trades.append(
            {
                "ticker": ticker,
                "direction": direction,
                "shares": shares_to_trade,
                "price_usd": round(price, 2),
                "approx_value_usd": round(shares_to_trade * price, 2),
                "current_weight_pct": position["weight_pct"],
                "target_weight_pct": position["target_pct"],
                "delta_pct": position["delta_pct"],
                "raw_action": action,
            }
        )
    return trades


def _slim_macro_briefing(
    macro: Dict[str, List[Dict[str, str]]],
    per_category: int = 2,
) -> Dict[str, List[Dict[str, str]]]:
    """Trim macro briefing to the leanest fields the LLM needs (title + source)."""
    out: Dict[str, List[Dict[str, str]]] = {}
    for label, rows in macro.items():
        slim_rows: List[Dict[str, str]] = []
        for r in rows[:per_category]:
            title = str(r.get("title", "")).strip()
            source = str(r.get("source", "")).strip()
            if title:
                slim_rows.append({"title": title, "source": source or "Brave"})
        out[label] = slim_rows
    return out


def _slim_etf_briefings(
    etfs: Dict[str, Dict[str, Any]],
    holdings_per_etf: int = 5,
    news_per_etf: int = 3,
) -> Dict[str, Dict[str, Any]]:
    """Compact per-ETF briefing: top-5 holdings + ≤3 unique news rows."""
    out: Dict[str, Dict[str, Any]] = {}
    for ticker, entry in etfs.items():
        slim_holdings: List[Dict[str, Any]] = []
        for h in (entry.get("top_holdings") or [])[:holdings_per_etf]:
            slim_holdings.append(
                {
                    "symbol": str(h.get("symbol", "")).strip(),
                    "name": str(h.get("name", "")).strip(),
                    "weight_pct": h.get("weight_pct"),
                }
            )
        seen_titles: set = set()
        slim_news: List[Dict[str, str]] = []
        for r in entry.get("holdings_news") or []:
            title = str(r.get("title", "")).strip()
            if not title or title in seen_titles:
                continue
            seen_titles.add(title)
            slim_news.append(
                {
                    "holding": str(r.get("holding", "")).strip(),
                    "title": title,
                    "source": str(r.get("source", "")).strip() or "Brave",
                }
            )
            if len(slim_news) >= news_per_etf:
                break
        out[ticker] = {
            "name_zh": entry.get("name_zh", ticker),
            "category": entry.get("category", "other"),
            "note": entry.get("note", ""),
            "top_holdings": slim_holdings,
            "holdings_news": slim_news,
        }
    return out


def _build_user_prompt(
    audit_output: Dict[str, Any],
    macro_briefing: Dict[str, List[Dict[str, str]]],
    etf_briefings: Dict[str, Dict[str, Any]],
    news_context: List[Dict[str, Any]],
    positions: Dict[str, Dict[str, float]],
    total_value_usd: float,
    language: str,
) -> str:
    indicators = audit_output.get("indicators", {}) or {}
    fg_value = indicators.get("cnn_fear_greed")
    fg_label = _classify_fear_greed(float(fg_value)) if isinstance(fg_value, (int, float)) else ""
    suggested_trades = _compute_suggested_trades(audit_output, positions, total_value_usd)
    macro_slim = _slim_macro_briefing(macro_briefing, per_category=2)
    etf_slim = _slim_etf_briefings(etf_briefings, holdings_per_etf=5, news_per_etf=3)

    briefing: Dict[str, Any] = {
        "report_date_utc": datetime.now(timezone.utc).date().isoformat(),
        "market_state": audit_output.get("market_state"),
        "thresholds": audit_output.get("thresholds", {}),
        "indicators": indicators,
        "fear_greed_label": fg_label,
        "holdings": positions,
        "total_value_usd": total_value_usd,
        "deterministic_recommendations": audit_output.get("recommendations", {}),
        "suggested_trades": suggested_trades,
        "macro_news_by_category": macro_slim,
        "etf_briefings": etf_slim,
    }

    if language == "zh":
        header = (
            "你的任务：把下面 PORTFOLIO_BRIEFING 中的数值和新闻，按 system 提示规定的五段中文结构整理成一份"
            "面向单一客户的私人 CIO 早间调仓建议报告。直接输出报告正文，第一行必须以 \"一、 宏观环境与市场情绪\" 开头。\n\n"
            "硬性约束：\n"
            "1. 不要复述 JSON、不要输出 JSON 字段名、不要使用 emoji 或 markdown 表格、不要用英文。\n"
            "2. 数值必须按 holdings / indicators / suggested_trades 中给出的数字逐字使用，禁止重新计算。\n"
            "3. 调仓部分严格按 suggested_trades：空数组 → 写 “当前所有持仓偏差均在阈值之内，建议维持目标权重，不进行交易。”；"
            "非空 → 仅按其中条目（direction/shares/ticker/approx_value_usd）解释，不得新增或反向操作。\n"
            "4. 第一段必须在“宏观与地缘政治深度解读”小节里至少引用 4 条 macro_news_by_category 新闻，覆盖不同主题。\n"
            "5. 第二段每个 ETF 必须先列 top_holdings 的前 3 名（格式：SYMBOL 名称 权重%；…），再用 1-2 句结合 holdings_news 解读。"
            "USFR/SGOV/IBIT 没有 top_holdings，请使用 note 字段。\n"
            "6. 引用新闻必须在末尾加 [来源域名]，只能用 macro_news_by_category 或 etf_briefings.holdings_news 中已有的来源，不得编造。\n"
        )
        footer = (
            "\n请现在直接输出五段中文报告。第一段从 “一、 宏观环境与市场情绪” 开始，最后一段以 “五、 CIO 提醒” 结尾。"
            "不要前言、不要复述要求、不要列出 JSON 字段、不要任何英文段落。"
        )
    else:
        header = (
            "Your task: turn the PORTFOLIO_BRIEFING below into the 5-section CIO advisory report defined in the system prompt. "
            "Use English. Start the first line with \"I. Macro environment & market sentiment\".\n\n"
            "Hard constraints:\n"
            "1. Never echo JSON, never use emoji or markdown tables.\n"
            "2. Use numeric values verbatim from holdings / indicators / suggested_trades.\n"
            "3. Trade section: empty suggested_trades → say all positions inside thresholds, hold; otherwise narrate only the listed trades.\n"
            "4. Section I must cite at least 4 distinct macro_news_by_category entries across topics.\n"
            "5. Section II must list each ETF's top-3 holdings (SYMBOL Name weight%) plus 1-2 sentences referencing holdings_news.\n"
            "6. Cite a news source as [domain]; never fabricate a source.\n"
        )
        footer = "\nProduce the 5-section English report now. Start with \"I.\" and end with \"V.\"."

    return (
        header
        + "\nPORTFOLIO_BRIEFING:\n"
        + json.dumps(briefing, indent=2, ensure_ascii=False)
        + footer
    )


def _build_report_skeleton(
    audit_output: Dict[str, Any],
    etf_briefings: Dict[str, Dict[str, Any]],
    positions: Dict[str, Dict[str, float]],
    total_value_usd: float,
    suggested_trades: List[Dict[str, Any]],
    language: str,
) -> str:
    """Render every data-heavy part of the report deterministically with
    ``{{SLOT_NAME}}`` placeholders for the LLM-written narrative chunks.

    Slots produced:
      - {{S1_MACRO}}      : Section I sub-2 — 4-6 sentences of macro/geo narrative
      - {{S2_<TICKER>}}   : Section II — 1-2 sentence narrative per ETF (post-holdings line)
      - {{S4_WATCHLIST}}  : Section IV — 24h watchlist + cash buffer guidance
    """
    indicators = audit_output.get("indicators", {}) or {}
    sources = audit_output.get("sources", {}) or {}
    thresholds = audit_output.get("thresholds", {}) or {}
    state = str(audit_output.get("market_state", "UNKNOWN"))
    fg_value = indicators.get("cnn_fear_greed")
    fg_label = _classify_fear_greed(float(fg_value)) if isinstance(fg_value, (int, float)) else ""
    recs = audit_output.get("recommendations", {}) or {}

    is_zh = language == "zh"
    L = {
        "sec1_title": "一、 宏观环境与市场情绪" if is_zh else "I. Macro environment & market sentiment",
        "sec1_sub1":  "1. 核心情绪指标" if is_zh else "1. Sentiment indicators",
        "sec1_sub2":  "2. 宏观与地缘政治深度解读" if is_zh else "2. Macro & geopolitics narrative",
        "fg":         "CNN Fear & Greed Index",
        "vix":        "VIX",
        "pe":         "QQQM 滚动 P/E" if is_zh else "QQQM trailing P/E",
        "src":        "来源" if is_zh else "source",
        "sec2_title": "二、 核心 ETF 持仓深度审计" if is_zh else "II. Core ETF deep audit",
        "top3":       "Top-3 成分" if is_zh else "Top-3 holdings",
        "note":       "说明" if is_zh else "Note",
        "sec3_title": "三、 账户审计与调仓建议" if is_zh else "III. Account audit & rebalancing actions",
        "sec3_sub1":  "1. 持仓快照" if is_zh else "1. Position snapshot",
        "sec3_sub2":  "2. 具体操作建议" if is_zh else "2. Concrete trade actions",
        "total":      "总市值" if is_zh else "Total portfolio value",
        "hold_tail":  "(当前 {a:.1f}% / 目标 {b:.1f}% / 偏差 {c:+.1f}%)" if is_zh
                       else "(current {a:.1f}% / target {b:.1f}% / Δ {c:+.1f}%)",
        "no_trade":   ("当前所有持仓偏差均在阈值之内（YELLOW take_profit ±{tp}% / buy_dip {bd}%），"
                       "建议维持目标权重，不进行交易。" if is_zh
                       else "All position deviations are inside thresholds (YELLOW take_profit ±{tp}% / buy_dip {bd}%); "
                       "hold target weights, no trades."),
        "hold_line":  "维持仓位" if is_zh else "Hold positions",
        "sell":       "卖出" if is_zh else "SELL",
        "buy":        "买入" if is_zh else "BUY",
        "sell_to":    "→ 资金转入 SGOV/USFR 现金缓冲" if is_zh else "→ proceeds parked in SGOV/USFR",
        "buy_from":   "→ 资金来源：SGOV/USFR 储备" if is_zh else "→ funded from SGOV/USFR reserve",
        "sec4_title": "四、 市场审计总结" if is_zh else "IV. Audit summary",
        "sec5_title": "五、 CIO 提醒" if is_zh else "V. CIO reminder",
        "cio":        ("本组合首要目标是为 $70,000 MMAI 学费 与 Aurora 房屋装修预算 锁定流动性。"
                       "RED 状态下利润转入 SGOV，GREEN 状态下从 SGOV 部署。风险控制永远优先于追涨。"
                       if is_zh else
                       "Primary objective: lock in liquidity for the upcoming $70,000 MMAI tuition and the Aurora "
                       "renovation budget. In RED, sweep gains into SGOV; in GREEN, redeploy from SGOV. "
                       "Risk control always precedes chasing momentum."),
        "state_intro_zh": {
            "RED":    "当前为 RED 状态：估值/情绪偏热，须以防御为先。",
            "GREEN":  "当前为 GREEN 状态：恐慌情绪占优，存在分批建仓窗口。",
            "YELLOW": "当前为 YELLOW 状态：处于正常波动区间，按阈值机械再平衡。",
        }.get(state, "当前状态未确认，请人工复核数据。"),
        "state_intro_en": {
            "RED":    "Regime: RED. Valuation / sentiment overheating — defense first.",
            "GREEN":  "Regime: GREEN. Fear dominates — a constructive accumulation window.",
            "YELLOW": "Regime: YELLOW. Normal volatility — mechanical rebalance only at thresholds.",
        }.get(state, "Regime: UNKNOWN. Please review data sources manually."),
    }

    lines: List[str] = []

    lines.append(L["sec1_title"])
    lines.append(L["sec1_sub1"])
    lines.append(
        f"  - {L['fg']}: {fg_value if fg_value is not None else 'n/a'}"
        + (f" ({fg_label})" if fg_label else "")
        + f"  {L['src']}: {sources.get('cnn_fear_greed', 'n/a')}"
    )
    lines.append(
        f"  - {L['vix']}: {indicators.get('vix', 'n/a')}  {L['src']}: {sources.get('vix', 'n/a')}"
    )
    lines.append(
        f"  - {L['pe']}: {indicators.get('qqqm_pe_ttm', 'n/a')}  "
        f"{L['src']}: {sources.get('qqqm_pe_ttm', 'n/a')}"
    )
    lines.append(L["sec1_sub2"])
    lines.append("{{S1_MACRO}}")
    lines.append("")

    lines.append(L["sec2_title"])
    grouped_order = ["QQQM", "SOXQ", "AVUV", "COWZ", "NLR", "IBIT", "JQUA", "USFR", "SGOV"]
    seen: set = set()
    for ticker in grouped_order + sorted(etf_briefings.keys()):
        if ticker in seen or ticker not in etf_briefings:
            continue
        seen.add(ticker)
        entry = etf_briefings[ticker]
        label = entry.get("name_zh") or ticker
        top = entry.get("top_holdings") or []
        lines.append(f"- {label}")
        if top:
            preview = "; ".join(
                f"{h.get('symbol', '')} {h.get('name', '')} {h.get('weight_pct', 0)}%"
                for h in top[:3]
            )
            lines.append(f"  {L['top3']}: {preview}")
        elif entry.get("note"):
            lines.append(f"  {L['note']}: {entry.get('note')}")
        lines.append(f"  {{{{S2_{ticker}}}}}")
    lines.append("")

    lines.append(L["sec3_title"])
    lines.append(L["sec3_sub1"])
    lines.append(f"  {L['total']}: ${total_value_usd:,.2f}")
    for ticker in sorted(positions.keys()):
        p = positions[ticker]
        tail = L["hold_tail"].format(a=p["weight_pct"], b=p["target_pct"], c=p["delta_pct"])
        lines.append(
            f"  - {ticker}: {p['shares']:.0f} sh × ${p['price_usd']:.2f} = ${p['value_usd']:,.2f}  "
            + tail
        )
    lines.append(L["sec3_sub2"])
    if not suggested_trades:
        lines.append(
            "  - " + L["no_trade"].format(
                tp=thresholds.get("take_profit_pct", "n/a"),
                bd=thresholds.get("buy_dip_pct", "n/a"),
            )
        )
        held_tickers = sorted(t for t, row in recs.items() if isinstance(row, dict))
        if held_tickers:
            lines.append(f"  - {L['hold_line']}: {', '.join(held_tickers)}")
    else:
        traded = {t["ticker"] for t in suggested_trades}
        for trade in suggested_trades:
            verb = L["sell"] if trade["direction"] == "SELL" else L["buy"]
            tail = L["sell_to"] if trade["direction"] == "SELL" else L["buy_from"]
            lines.append(
                f"  - {trade['ticker']}: {verb} {trade['shares']} sh × ${trade['price_usd']:.2f} ≈ "
                f"${trade['approx_value_usd']:,.2f} "
                + L["hold_tail"].format(
                    a=trade["current_weight_pct"],
                    b=trade["target_weight_pct"],
                    c=trade["delta_pct"],
                )
                + f"  {tail}"
            )
        held_tickers = sorted(t for t in recs.keys() if t not in traded)
        if held_tickers:
            lines.append(f"  - {L['hold_line']}: {', '.join(held_tickers)}")
    lines.append("")

    lines.append(L["sec4_title"])
    lines.append(L["state_intro_zh"] if is_zh else L["state_intro_en"])
    lines.append("{{S4_WATCHLIST}}")
    lines.append("")

    lines.append(L["sec5_title"])
    lines.append(L["cio"])
    return "\n".join(lines)


def _request_narrative_slots(
    skeleton: str,
    macro_briefing: Dict[str, List[Dict[str, str]]],
    etf_briefings: Dict[str, Dict[str, Any]],
    positions: Dict[str, Dict[str, float]],
    audit_output: Dict[str, Any],
    language: str,
    max_retries: int = 2,
) -> Dict[str, str]:
    """Ask the LLM to fill ONLY the narrative slots, returning a JSON dict.

    Slots requested:
      - "S1_MACRO"      : 4-6 sentence macro/geo narrative for Section I sub-2
      - "S2_<TICKER>"   : 1-2 sentence per-ETF narrative for Section II
      - "S4_WATCHLIST"  : 1-2 sentence 24h watchlist for Section IV

    Numbers, holdings, trades are all already rendered in the skeleton, so the
    model only writes prose. We ask for a JSON object response so a model that
    rambles cannot break the merge.
    """
    macro_slim = _slim_macro_briefing(macro_briefing, per_category=2)
    etf_slim = _slim_etf_briefings(etf_briefings, holdings_per_etf=3, news_per_etf=3)
    indicators = audit_output.get("indicators", {}) or {}
    state = audit_output.get("market_state")

    etf_keys_required = sorted(etf_briefings.keys())

    indicators_allowed = json.dumps(
        {
            "vix": indicators.get("vix"),
            "cnn_fear_greed": indicators.get("cnn_fear_greed"),
            "qqqm_pe_ttm": indicators.get("qqqm_pe_ttm"),
        },
        ensure_ascii=False,
    )

    if language == "zh":
        instructions = (
            "请只为下面 SLOTS 列出的每个 key 写一段简体中文叙述，并返回一个 JSON 对象（仅 JSON，无任何前后文字）。\n"
            "硬性约束（违反任意一条则视为输出无效）：\n"
            "  - 严禁编造任何具体数字。允许使用的数值仅有以下三个，其余数字（CPI、PCE、GDP、营收增速、价格变动、资金流入、收益率、bps、跌幅%、涨幅% 等）一律不得出现：\n"
            f"      允许引用的数值：{indicators_allowed}\n"
            "    如果想表达趋势，请用“走高/走低/承压/获支撑/出现回调/震荡/边际改善”等定性词汇，不要给出未提供的数字。\n"
            "  - 每段必须在涉及新闻的句子末尾用 [来源域名] 标注；来源域名必须从 macro_news 或 etf_briefings.holdings_news 中实际出现的 source 字段中逐字复制（例如 [www.cmegroup.com]、[finance.yahoo.com]），绝不可编造或省略。\n"
            "  - 不要使用 emoji，不要使用 Markdown 表格，不要复述 JSON 字段名。\n"
            "  - 每段不超过 4 句，语气是冷静的私人 CIO，谨慎乐观。\n"
            "  - S1_MACRO：4-6 句话，必须分别引用至少 1 条来自下列不同主题：美联储/利率、地缘政治（中美/中东/俄乌任选）、AI/半导体或科技龙头财报、能源或美国宏观经济；总共必须出现 ≥4 个 [来源域名] 标注。\n"
            "  - 每个 S2_<TICKER>：1-2 句话，结合该 ETF 的 top_holdings 与 holdings_news 解读最新动向；必须包含至少 1 个 [来源域名]（取自该 ETF 的 holdings_news.source）；若 holdings_news 为空（USFR/SGOV），结合 note 与 macro_news 的 source。\n"
            f"  - S4_WATCHLIST：1-2 句话，结合当前市场状态（{state}）与上面新闻，给出未来 24 小时观察重点和现金缓冲（USFR/SGOV）建议；至少包含 1 个 [来源域名]。\n"
        )
    else:
        instructions = (
            "Write English narrative for each key in the SLOTS list and return a JSON object only.\n"
            "Hard constraints (any violation invalidates the output):\n"
            f"  - Do NOT invent any numeric figures. The ONLY numeric values you may quote are: {indicators_allowed}. "
            "All other numbers (CPI, PCE, revenue growth, price moves, flows, yields, bps, etc.) are forbidden — "
            "use qualitative language (rising / pressured / supportive / consolidating).\n"
            "  - Cite a news source as [domain] copied verbatim from macro_news / etf_briefings.holdings_news. Never fabricate a domain.\n"
            "  - No emoji, no markdown tables.\n"
            "S1_MACRO: 4-6 sentences citing at least 4 distinct macro topics.\n"
            "Each S2_<TICKER>: 1-2 sentences interpreting that ETF's top_holdings + holdings_news.\n"
            f"S4_WATCHLIST: 1-2 sentences for the next-24h watch given regime {state}.\n"
        )

    payload = {
        "indicators": indicators,
        "market_state": state,
        "macro_news": macro_slim,
        "etf_briefings": etf_slim,
    }

    all_slots = ["S1_MACRO"] + [f"S2_{t}" for t in etf_keys_required] + ["S4_WATCHLIST"]

    system_prompt = (
        "你是一位顶级家族办公室 CIO 的写作助手。你只输出严格的 JSON，键名与请求一致，值是一段简体中文叙述。"
        if language == "zh" else
        "You are a writing assistant for a family-office CIO. Output only strict JSON whose keys match the request and whose values are short English paragraphs."
    )

    def _ask_for(slots_to_fill: List[str]) -> Dict[str, str]:
        user_prompt = (
            instructions
            + "\nSLOTS to fill (return JSON object whose keys are EXACTLY this list):\n"
            + json.dumps(slots_to_fill, ensure_ascii=False)
            + "\n\nDATA:\n"
            + json.dumps(payload, indent=2, ensure_ascii=False)
            + "\n\nReturn JSON now. No prose before or after."
        )
        try:
            text = _generate_report_via_ollama(system_prompt=system_prompt, user_prompt=user_prompt)
        except Exception:
            return {}
        try:
            parsed_obj = json.loads(text)
        except Exception:
            match = re.search(r"\{[\s\S]+\}", text)
            parsed_obj = {}
            if match:
                try:
                    parsed_obj = json.loads(match.group(0))
                except Exception:
                    parsed_obj = {}
        if not isinstance(parsed_obj, dict):
            return {}
        return {
            str(k): str(v).strip()
            for k, v in parsed_obj.items()
            if isinstance(v, (str, int, float)) and str(v).strip()
        }

    collected: Dict[str, str] = _ask_for(all_slots)
    attempts = 0
    while attempts < max_retries:
        missing = [slot for slot in all_slots if slot not in collected or not collected.get(slot)]
        if not missing:
            break
        attempts += 1
        retry = _ask_for(missing)
        for k, v in retry.items():
            if v and k not in collected:
                collected[k] = v
    return collected


def _merge_skeleton_with_slots(skeleton: str, slot_values: Dict[str, str]) -> str:
    """Replace ``{{SLOT}}`` markers with their narrative content (or a graceful placeholder)."""
    placeholder_zh = "（此处暂无叙述，建议人工复核或重试 LLM。）"
    out = skeleton
    for token in re.findall(r"\{\{([A-Z0-9_]+)\}\}", skeleton):
        value = slot_values.get(token, "").strip() or placeholder_zh
        # indent multiline values to match where the marker sits (so the report stays tidy).
        out = out.replace("{{" + token + "}}", value)
    return out


def _generate_report_via_ollama(system_prompt: str, user_prompt: str) -> str:
    """Call Ollama's OpenAI-compatible chat endpoint directly.

    This bypasses the OpenClaw subprocess so that prompts > Windows' 32K
    command-line argument limit (which we routinely exceed once the briefing
    JSON contains macro + per-ETF holdings news) are still delivered to the
    same local model that OpenClaw would otherwise route to.
    """
    base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    model = os.getenv("OLLAMA_MODEL", "gemma4:e4b").strip() or "gemma4:e4b"
    timeout_seconds = int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "240").strip() or "240")
    options: Dict[str, Any] = {
        "temperature": float(os.getenv("OLLAMA_TEMPERATURE", "1.0")),
        "top_p": float(os.getenv("OLLAMA_TOP_P", "0.95")),
        "top_k": int(os.getenv("OLLAMA_TOP_K", "64")),
    }
    payload = {
        "model": model,
        "stream": False,
        "options": options,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    response = requests.post(
        f"{base_url}/v1/chat/completions",
        json=payload,
        timeout=timeout_seconds,
    )
    response.raise_for_status()
    body = response.json()
    choices = body.get("choices") or []
    if not choices:
        raise RuntimeError(f"Ollama returned no choices: {body}")
    message = (choices[0] or {}).get("message", {})
    text = str(message.get("content", "")).strip()
    if not text:
        raise RuntimeError("Ollama returned empty content.")
    return text


def _generate_report_with_openclaw(system_prompt: str, user_prompt: str) -> str:
    """Orchestration entry point. Tries Ollama directly first (handles large prompts),
    then falls back to the OpenClaw CLI for backward compatibility."""
    try:
        return _generate_report_via_ollama(system_prompt, user_prompt)
    except Exception as primary_exc:
        primary_error: Exception = primary_exc

    full_prompt = (
        f"{system_prompt}\n\n"
        "OPERATOR_TASK:\n"
        "Generate today's portfolio risk audit report using the provided payload.\n\n"
        f"{user_prompt}"
    )

    cli_agent = os.getenv("OPENCLAW_AGENT", "").strip() or "main"
    cli_session = os.getenv("OPENCLAW_SESSION", "").strip() or "main"
    openclaw_argv = _resolve_openclaw_argv()
    env = _openclaw_env()

    try:
        completed = subprocess.run(
            [
                *openclaw_argv,
                "agent",
                "--agent",
                cli_agent,
                "--session-id",
                cli_session,
                "--message",
                full_prompt,
                "--verbose",
                "off",
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
            env=env,
        )
        stdout = (completed.stdout or "").strip()
        if stdout:
            try:
                parsed = json.loads(stdout)
                payloads = ((parsed.get("result") or {}).get("payloads") or [])
                for row in reversed(payloads):
                    if isinstance(row, dict):
                        text = str(row.get("text", "")).strip()
                        if text:
                            return text
                if "text" in parsed:
                    text = str(parsed.get("text", "")).strip()
                    if text:
                        return text
            except json.JSONDecodeError:
                return stdout
    except Exception:
        pass

    raise RuntimeError(f"Ollama generation failed: {primary_error}")


def _send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    response = requests.post(url, json=payload, timeout=20)
    response.raise_for_status()


def _send_whatsapp_message_via_openclaw(target: str, text: str) -> None:
    openclaw_argv = _resolve_openclaw_argv()
    env = _openclaw_env()
    completed = subprocess.run(
        [
            *openclaw_argv,
            "message",
            "send",
            "--channel",
            "whatsapp",
            "--target",
            target,
            "--message",
            text,
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        env=env,
    )
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        if not stderr:
            stderr = "Unknown OpenClaw send failure."
        raise RuntimeError(stderr)
    stdout = (completed.stdout or "").strip()
    try:
        parsed = json.loads(stdout)
        result = ((parsed.get("payload") or {}).get("result") or {})
        message_id = str(result.get("messageId", "")).strip()
        if message_id:
            _safe_print(f"[ok] WhatsApp delivered (messageId={message_id}, bytes={len(text)})")
            return
    except (json.JSONDecodeError, AttributeError):
        pass
    _safe_print(f"[ok] WhatsApp delivery dispatched (bytes={len(text)})")


def _build_fallback_report(
    audit_output: Dict[str, Any],
    macro_briefing: Dict[str, List[Dict[str, str]]],
    etf_briefings: Dict[str, Dict[str, Any]],
    news_context: List[Dict[str, Any]],
    positions: Dict[str, Dict[str, float]],
    total_value_usd: float,
    cause: str,
) -> str:
    """Chinese deterministic fallback used when the LLM agent is unavailable."""
    lines: List[str] = []
    indicators = audit_output.get("indicators", {}) or {}
    sources = audit_output.get("sources", {}) or {}
    thresholds = audit_output.get("thresholds", {}) or {}
    state = str(audit_output.get("market_state", "UNKNOWN"))
    fg_value = indicators.get("cnn_fear_greed")
    fg_label = _classify_fear_greed(float(fg_value)) if isinstance(fg_value, (int, float)) else ""

    lines.append("一、 宏观环境与市场情绪")
    lines.append(f"市场状态：{state}（take_profit ≥ {thresholds.get('take_profit_pct', 'n/a')}% / "
                 f"buy_dip ≤ {thresholds.get('buy_dip_pct', 'n/a')}%）")
    lines.append(
        f"  - CNN Fear & Greed：{indicators.get('cnn_fear_greed', 'n/a')}"
        + (f"（{fg_label}）" if fg_label else "")
        + f"  来源：{sources.get('cnn_fear_greed', 'n/a')}"
    )
    lines.append(
        f"  - VIX：{indicators.get('vix', 'n/a')}  来源：{sources.get('vix', 'n/a')}"
    )
    lines.append(
        f"  - QQQM 滚动 P/E：{indicators.get('qqqm_pe_ttm', 'n/a')}  "
        f"来源：{sources.get('qqqm_pe_ttm', 'n/a')}"
    )
    lines.append("")
    lines.append("  宏观与地缘政治新闻（按主题分组）：")
    if macro_briefing:
        for label, rows in macro_briefing.items():
            if not rows:
                lines.append(f"    · {label}：（未取到新闻）")
                continue
            for r in rows[:2]:
                title = str(r.get("title", "")).strip()
                source = str(r.get("source", "")).strip() or "Brave"
                if title:
                    lines.append(f"    · [{label}] {title} [{source}]")
    else:
        lines.append("    · （未获取宏观新闻）")

    lines.append("")
    lines.append("二、 核心 ETF 持仓深度审计")
    if not etf_briefings:
        lines.append("  - （未获取 ETF 持仓数据）")
    else:
        for etf in sorted(etf_briefings.keys()):
            entry = etf_briefings[etf]
            label = entry.get("name_zh") or etf
            lines.append(f"  - {label}")
            top = entry.get("top_holdings") or []
            if top:
                preview = ", ".join(
                    f"{h.get('symbol', '')} {h.get('name', '')} {h.get('weight_pct', 0)}%"
                    for h in top[:5]
                )
                lines.append(f"    Top-5 成分：{preview}")
            elif entry.get("note"):
                lines.append(f"    说明：{entry.get('note')}")
            news_rows = entry.get("holdings_news") or []
            for r in news_rows[:3]:
                title = str(r.get("title", "")).strip()
                source = str(r.get("source", "")).strip() or "Brave"
                holding = str(r.get("holding", "")).strip()
                if title:
                    tag = f"{holding} · " if holding else ""
                    lines.append(f"    · {tag}{title} [{source}]")

    lines.append("")
    lines.append("三、 账户审计与调仓建议")
    lines.append(f"  组合总市值：${total_value_usd:,.2f}")
    for ticker in sorted(positions.keys()):
        p = positions[ticker]
        lines.append(
            f"  - {ticker}：{p['shares']:.0f} 股 × ${p['price_usd']:.2f} = ${p['value_usd']:,.2f}  "
            f"(当前 {p['weight_pct']:.1f}% / 目标 {p['target_pct']:.1f}% / 偏差 {p['delta_pct']:+.1f}%)"
        )
    trades = _compute_suggested_trades(audit_output, positions, total_value_usd)
    recs = audit_output.get("recommendations", {}) or {}
    if not trades:
        thresh_text = (
            f"YELLOW: ±{thresholds.get('take_profit_pct', 'n/a')}% take_profit / "
            f"{thresholds.get('buy_dip_pct', 'n/a')}% buy_dip"
        )
        lines.append(
            f"  - 当前所有持仓偏差均在阈值之内（{thresh_text}），建议维持目标权重，不进行交易。"
        )
        held = [t for t, row in recs.items() if isinstance(row, dict)]
        if held:
            lines.append(f"  - 维持仓位：{', '.join(sorted(held))}")
    else:
        traded_tickers = {t["ticker"] for t in trades}
        for trade in trades:
            verb = "卖出" if trade["direction"] == "SELL" else "买入"
            target = "SGOV/USFR" if trade["direction"] == "SELL" else "（资金来源：SGOV/USFR 储备）"
            lines.append(
                f"  - {trade['ticker']}：{verb} {trade['shares']} 股 × ${trade['price_usd']:.2f} ≈ "
                f"${trade['approx_value_usd']:,.2f}（当前 {trade['current_weight_pct']}% / "
                f"目标 {trade['target_weight_pct']}% / 偏差 {trade['delta_pct']:+.1f}%）→ {target}"
            )
        held = [t for t in recs.keys() if t not in traded_tickers]
        if held:
            lines.append(f"  - 维持仓位：{', '.join(sorted(held))}")

    lines.append("")
    lines.append("四、 市场审计总结")
    summary_state = {
        "RED": "防御优先：估值/情绪过热，建议把超标利润转入 SGOV/USFR。",
        "GREEN": "机会窗口：恐慌氛围浓厚，建议从现金储备分批买入低估的核心仓位。",
        "YELLOW": "正常区间：维持目标权重，按偏差阈值机械再平衡，不主动加大风险。",
    }.get(state, "状态未知，建议人工复核数据源。")
    lines.append(summary_state)

    lines.append("")
    lines.append("五、 CIO 提醒")
    lines.append(
        "本组合首要目标是为 $70,000 MMAI 学费 与 Aurora 房屋装修锁定流动性。"
        "RED 状态下利润转入 SGOV，GREEN 状态下从 SGOV 部署。风险控制永远优先于追涨。"
    )

    lines.append("")
    lines.append(f"（注：LLM 报告生成失败，已回退至确定性模板。原因：{cause}）")
    return "\n".join(lines)


def _safe_print(text: str) -> None:
    stdout_encoding = sys.stdout.encoding or "utf-8"
    safe_text = text.encode(stdout_encoding, errors="replace").decode(stdout_encoding, errors="replace")
    print(safe_text)


def _build_holdings_footer(
    positions: Dict[str, Dict[str, float]],
    total_value_usd: float,
    language: str,
) -> str:
    """Compact, human-friendly holdings table appended to every report."""
    if not positions:
        return ""
    if language == "zh":
        title = "--- 实时持仓快照 ---"
        total_label = "组合总市值"
    else:
        title = "--- Live Holdings Snapshot ---"
        total_label = "Total portfolio value"

    lines: List[str] = [title]
    lines.append(f"{total_label}: ${total_value_usd:,.2f}")
    for ticker in sorted(positions.keys()):
        p = positions[ticker]
        lines.append(
            f"{ticker}: {int(p['shares'])} sh × ${p['price_usd']:.2f} = "
            f"${p['value_usd']:,.2f} | {p['weight_pct']:.1f}% / target {p['target_pct']:.1f}% "
            f"(Δ {p['delta_pct']:+.1f}%)"
        )
    return "\n".join(lines)


def _build_sources_footer(audit_output: Dict[str, Any], news_context: List[Dict[str, Any]]) -> str:
    sources = audit_output.get("sources", {}) or {}
    indicators = audit_output.get("indicators", {}) or {}
    prices = indicators.get("portfolio_prices") or {}
    price_sources = sources.get("portfolio_prices") or {}

    news_via: Dict[str, int] = {}
    for row in news_context or []:
        via = str(row.get("discovered_via", "") or "unknown").strip() or "unknown"
        news_via[via] = news_via.get(via, 0) + 1

    lines: List[str] = []
    lines.append("--- Data Provenance (realtime) ---")
    lines.append(f"VIX={indicators.get('vix', 'n/a')} (source: {sources.get('vix', 'n/a')})")
    lines.append(
        f"CNN Fear&Greed={indicators.get('cnn_fear_greed', 'n/a')} (source: {sources.get('cnn_fear_greed', 'n/a')})"
    )
    lines.append(
        f"QQQM trailing PE={indicators.get('qqqm_pe_ttm', 'n/a')} (source: {sources.get('qqqm_pe_ttm', 'n/a')})"
    )
    if isinstance(prices, dict) and prices:
        price_lines = []
        for ticker in sorted(prices.keys()):
            src = price_sources.get(ticker, "n/a") if isinstance(price_sources, dict) else "n/a"
            price_lines.append(f"{ticker}=${prices[ticker]} ({src})")
        lines.append("Prices: " + " | ".join(price_lines))
    if news_via:
        via_summary = ", ".join(f"{k}: {v}" for k, v in sorted(news_via.items()))
        lines.append(f"News headlines: {len(news_context)} via {via_summary}")
    lines.append(f"Fetched at: {indicators.get('market_data_fetched_at_utc', 'n/a')}")
    return "\n".join(lines)


def _archive_run(final_message: str, audit_output: Dict[str, Any], news_context: List[Dict[str, Any]]) -> None:
    try:
        from pathlib import Path

        cache_dir = Path(".cache")
        cache_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        (cache_dir / f"report_{ts}.txt").write_text(final_message, encoding="utf-8")
        (cache_dir / "last_report.txt").write_text(final_message, encoding="utf-8")
        (cache_dir / "last_audit.json").write_text(
            json.dumps({"audit": audit_output, "news": news_context}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as exc:
        _safe_print(f"[warn] archive failed: {exc}")


def main() -> None:
    load_dotenv()

    target_weights = _load_json_env("PORTFOLIO_TARGET_WEIGHTS")
    _validate_target_weights(target_weights)

    shares = _load_json_env("PORTFOLIO_CURRENT_SHARES")
    if not shares:
        legacy_weights = _load_json_env("PORTFOLIO_CURRENT_WEIGHTS", default=target_weights)
        shares = {ticker: 0.0 for ticker in legacy_weights}

    language = (os.getenv("REPORT_LANGUAGE", "zh").strip().lower() or "zh")
    if language not in {"zh", "en"}:
        language = "zh"

    with open("./config/system_prompt.txt", "r", encoding="utf-8") as fh:
        system_prompt = fh.read()

    # Step 1: fetch realtime market data once and reuse.
    from skills.web_scraper import get_cnn_fear_greed_with_source

    yf_snapshot = get_yahoo_finance_data()
    cnn_fg, cnn_source = get_cnn_fear_greed_with_source()

    # Step 2: derive live holdings from share counts and live prices.
    if any(qty > 0 for qty in shares.values()):
        current_weights, positions, total_value_usd = _build_holdings_from_shares(
            shares=shares,
            prices=yf_snapshot.etf_prices,
            target_weights=target_weights,
        )
    else:
        legacy_weights = _load_json_env("PORTFOLIO_CURRENT_WEIGHTS", default=target_weights)
        current_weights = legacy_weights
        positions = {}
        total_value_usd = 0.0

    # Step 3: deterministic audit using pre-fetched data (no double fetch).
    audit_output = run_market_audit(
        current_portfolio=current_weights,
        target_weights=target_weights,
        yf_snapshot=yf_snapshot,
        cnn_fg_with_source=(cnn_fg, cnn_source),
    )

    # Step 4a: deep macro / geopolitical / economic news, grouped by topic.
    macro_briefing = _collect_macro_briefing(items_per_category=4)

    # Step 4b: per-ETF top-10 holdings + news on the heaviest constituents.
    etf_briefings = _collect_etf_holding_briefings(
        target_weights=target_weights,
        holdings_per_etf=10,
        news_per_holding=2,
        holdings_for_news=3,
    )

    # Step 4c: keep a flat news list for provenance footer + downstream fallbacks.
    news_context = _flatten_news_for_provenance(macro_briefing, etf_briefings)
    if not news_context:
        try:
            news_context = _search_news_past_24h()
        except Exception:
            news_context = []

    # Build a deterministic skeleton (all numbers + structural lines) and ask
    # the LLM to fill only the narrative slots. This keeps the report grounded
    # in real data while letting the model contribute interpretive prose.
    suggested_trades = _compute_suggested_trades(audit_output, positions, total_value_usd)
    skeleton = _build_report_skeleton(
        audit_output=audit_output,
        etf_briefings=etf_briefings,
        positions=positions,
        total_value_usd=total_value_usd,
        suggested_trades=suggested_trades,
        language=language,
    )
    slot_values: Dict[str, str] = {}
    try:
        slot_values = _request_narrative_slots(
            skeleton=skeleton,
            macro_briefing=macro_briefing,
            etf_briefings=etf_briefings,
            positions=positions,
            audit_output=audit_output,
            language=language,
        )
    except Exception as exc:
        _safe_print(f"[warn] narrative slot request failed: {exc}")
        slot_values = {}

    if slot_values:
        report = _merge_skeleton_with_slots(skeleton, slot_values)
    else:
        # Total LLM failure → fall back to fully deterministic Chinese template.
        report = _build_fallback_report(
            audit_output=audit_output,
            macro_briefing=macro_briefing,
            etf_briefings=etf_briefings,
            news_context=news_context,
            positions=positions,
            total_value_usd=total_value_usd,
            cause="narrative slot request returned no usable JSON",
        )

    header_label = "组合风险审计" if language == "zh" else "Portfolio Risk Audit"
    timestamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    header = f"{header_label} ({timestamp})"
    sources_footer = _build_sources_footer(audit_output=audit_output, news_context=news_context)
    holdings_footer = _build_holdings_footer(positions=positions, total_value_usd=total_value_usd, language=language)
    final_message = f"{header}\n\n{report}\n\n{holdings_footer}\n\n{sources_footer}"
    _archive_run(final_message, audit_output, news_context)
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if bot_token and chat_id:
        try:
            _send_telegram_message(bot_token=bot_token, chat_id=chat_id, text=final_message)
        except Exception as exc:
            _safe_print(f"[warn] Telegram delivery failed: {exc}")
    whatsapp_target = (
        os.getenv("OPENCLAW_WHATSAPP_TARGET", "").strip()
        or os.getenv("WHATSAPP_TARGET", "").strip()
    )
    if whatsapp_target:
        try:
            _send_whatsapp_message_via_openclaw(whatsapp_target, final_message)
        except Exception as exc:
            _safe_print(f"[warn] WhatsApp delivery via OpenClaw failed: {exc}")

    _safe_print(final_message)


if __name__ == "__main__":
    main()

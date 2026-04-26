"""Market data retrieval helpers for the portfolio auditor."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
import yfinance as yf
from bs4 import BeautifulSoup


CNN_FG_URL = "https://www.cnn.com/markets/fear-and-greed"
STOOQ_QUOTE_URL = "https://stooq.com/q/l/?s={symbol}&f=sd2t2ohlcv&h&e=csv"
CBOE_VIX_CSV_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
BRAVE_WEB_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
MARKET_CACHE_PATH = Path(".cache") / "market_data_cache.json"
HOLDINGS_CACHE_PATH = Path(".cache") / "etf_holdings_cache.json"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


@dataclass(frozen=True)
class YahooFinanceSnapshot:
    vix: float
    qqqm_pe_ttm: float
    etf_prices: Dict[str, float]
    fetched_at_utc: str
    vix_source: str = "yahoo-finance"
    qqqm_pe_source: str = "yahoo-finance"
    price_sources: Dict[str, str] = None  # type: ignore[assignment]


@dataclass(frozen=True)
class NewsArticle:
    query: str
    title: str
    url: str
    source: str
    published_utc: str


@dataclass(frozen=True)
class EtfHolding:
    symbol: str
    name: str
    weight_pct: float


def _read_optional_float_env(name: str) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    return float(raw)


def _load_openclaw_config() -> Dict[str, Any]:
    config_path = Path.home() / ".openclaw" / "openclaw.json"
    if not config_path.exists():
        return {}
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _read_brave_api_key() -> str:
    candidates = [
        os.getenv("BRAVE_API_KEY", "").strip(),
        os.getenv("BRAVE_SEARCH_API_KEY", "").strip(),
        os.getenv("OPENCLAW_BRAVE_API_KEY", "").strip(),
    ]
    for key in candidates:
        if key:
            return key
    cfg = _load_openclaw_config()
    plugins = cfg.get("plugins", {}).get("entries", {})
    plugin_key = plugins.get("brave", {}).get("config", {}).get("webSearch", {}).get("apiKey", "")
    if isinstance(plugin_key, str) and plugin_key.strip():
        return plugin_key.strip()
    tool_key = cfg.get("tools", {}).get("web", {}).get("search", {}).get("apiKey", "")
    if isinstance(tool_key, str) and tool_key.strip():
        return tool_key.strip()
    return ""


def _run_brave_web_search(query: str, count: int = 5, freshness: str = "pd") -> Dict[str, Any]:
    api_key = _read_brave_api_key()
    if not api_key:
        return {}
    params: Dict[str, Any] = {"q": query, "count": max(1, min(count, 20))}
    if freshness in {"pd", "pw", "pm", "py"}:
        params["freshness"] = freshness
    response = requests.get(
        BRAVE_WEB_SEARCH_URL,
        params=params,
        headers={
            "Accept": "application/json",
            "X-Subscription-Token": api_key,
            "User-Agent": DEFAULT_HEADERS["User-Agent"],
        },
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def _require_realtime_data() -> bool:
    raw = os.getenv("REQUIRE_REALTIME_DATA", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def brave_search_news(
    query: str,
    count: int = 5,
    freshness: str = "pd",
) -> List[Dict[str, str]]:
    """Generic Brave web-search helper that normalises results into news rows.

    Returns a list of dicts with keys: title, url, source, age, description, query.
    Empty list on any failure (caller decides how to react).
    """
    try:
        payload = _run_brave_web_search(query=query, count=count, freshness=freshness)
    except Exception:
        return []
    rows = payload.get("web", {}).get("results", []) if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title", "")).strip()
        url = str(row.get("url", "")).strip()
        if not title or not url:
            continue
        meta = row.get("meta_url") if isinstance(row.get("meta_url"), dict) else {}
        source = str(meta.get("hostname", "") or row.get("profile", {}).get("long_name", "") or "Brave").strip()
        age = str(row.get("age", "") or row.get("page_age", "")).strip()
        description = str(row.get("description", "")).strip()
        out.append(
            {
                "query": query,
                "title": title,
                "url": url,
                "source": source,
                "age": age,
                "description": description,
            }
        )
    return out


def _load_holdings_cache() -> Dict[str, Any]:
    if not HOLDINGS_CACHE_PATH.exists():
        return {}
    try:
        return json.loads(HOLDINGS_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_holdings_cache(cache: Dict[str, Any]) -> None:
    HOLDINGS_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    HOLDINGS_CACHE_PATH.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def get_etf_top_holdings(
    symbol: str,
    count: int = 10,
    cache_max_age_hours: int = 24,
) -> List[Dict[str, Any]]:
    """Fetch top-N stock holdings for an ETF via yfinance ``funds_data``.

    Returns a list ordered by descending weight, where each item is
    ``{"symbol": str, "name": str, "weight_pct": float}`` (weight in percent).

    Holdings change slowly so we cache per-ticker for ``cache_max_age_hours``.
    Treasury / commodity / crypto ETFs (e.g. SGOV, USFR, IBIT) typically expose
    no public top-holdings table; the function returns ``[]`` for those.
    """
    cache = _load_holdings_cache()
    entry = cache.get(symbol)
    if isinstance(entry, dict):
        cached_ts = str(entry.get("ts", ""))
        cached_rows = entry.get("rows")
        if (
            isinstance(cached_rows, list)
            and _is_fresh(cached_ts, max_age_hours=cache_max_age_hours)
        ):
            return cached_rows[:count]

    rows: List[Dict[str, Any]] = []
    try:
        import yfinance as yf  # local import keeps test-time mocks lighter

        ticker = yf.Ticker(symbol)
        funds_data = getattr(ticker, "funds_data", None)
        top = getattr(funds_data, "top_holdings", None) if funds_data is not None else None
        if top is not None and not top.empty:
            for sym, record in top.head(count).iterrows():
                weight_raw = record.get("Holding Percent")
                if weight_raw is None:
                    continue
                weight_num = _first_number(weight_raw)
                if weight_num is None:
                    continue
                weight_pct = float(weight_num) * 100.0 if weight_num <= 1.0 else float(weight_num)
                name = str(record.get("Name", sym)).strip()
                rows.append(
                    {
                        "symbol": str(sym).strip(),
                        "name": name,
                        "weight_pct": round(weight_pct, 2),
                    }
                )
    except Exception:
        rows = []

    cache[symbol] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "rows": rows,
    }
    _save_holdings_cache(cache)
    return rows[:count]


def _load_cache() -> Dict[str, object]:
    if not MARKET_CACHE_PATH.exists():
        return {}
    try:
        return json.loads(MARKET_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(cache: Dict[str, object]) -> None:
    MARKET_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    MARKET_CACHE_PATH.write_text(json.dumps(cache, indent=2), encoding="utf-8")


def _is_fresh(ts: str, max_age_hours: int = 48) -> bool:
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - parsed <= timedelta(hours=max_age_hours)


def _first_number(text: str) -> Optional[float]:
    match = re.search(r"(-?\d+(?:\.\d+)?)", str(text))
    if not match:
        return None
    return float(match.group(1))


def _read_pe_from_yf(symbol: str) -> Optional[float]:
    ticker = yf.Ticker(symbol)
    try:
        fast_pe = _first_number(getattr(ticker.fast_info, "pe_ratio", None))
        if fast_pe is not None and fast_pe > 0:
            return float(fast_pe)
    except Exception:
        pass
    try:
        info = ticker.info or {}
        info_pe = info.get("trailingPE")
        if info_pe is not None:
            info_pe = float(info_pe)
            if info_pe > 0:
                return info_pe
    except Exception:
        pass
    return None


def _read_pe_from_fmp(symbol: str) -> Optional[float]:
    api_key = os.getenv("FMP_API_KEY", "").strip()
    if not api_key:
        return None
    url = f"https://financialmodelingprep.com/api/v3/ratios-ttm/{quote(symbol)}?apikey={quote(api_key)}"
    response = requests.get(url, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list) or not payload:
        return None
    row = payload[0] if isinstance(payload[0], dict) else {}
    ratio = row.get("priceEarningsRatioTTM")
    ratio_num = _first_number(ratio)
    if ratio_num is not None and ratio_num > 0:
        return float(ratio_num)
    return None


def _extract_openclaw_text(stdout: str) -> str:
    raw = (stdout or "").strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        payloads = ((parsed.get("result") or {}).get("payloads") or [])
        if isinstance(payloads, list):
            # Use the last non-empty payload text (final answer usually appears last).
            for row in reversed(payloads):
                if not isinstance(row, dict):
                    continue
                text = str(row.get("text", "")).strip()
                if text:
                    return text
        if "text" in parsed:
            return str(parsed.get("text", "")).strip()
    except json.JSONDecodeError:
        pass
    return raw


def _resolve_openclaw_argv() -> List[str]:
    """Prefer ``node openclaw.mjs`` over the .cmd shim so multiline ``--message``
    arguments are not truncated by Windows batch parsing.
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


def _run_openclaw_agent(prompt: str, timeout_seconds: int = 60) -> str:
    openclaw_argv = _resolve_openclaw_argv()
    env = os.environ.copy()
    env["PATH"] = (
        "C:\\Program Files\\nodejs;C:\\Users\\dylan\\AppData\\Roaming\\npm;"
        + env.get("PATH", "")
    )
    completed = subprocess.run(
        [
            *openclaw_argv,
            "agent",
            "--agent",
            "main",
            "--session-id",
            "main",
            "--message",
            prompt,
            "--verbose",
            "off",
            "--json",
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
        env=env,
    )
    return _extract_openclaw_text(completed.stdout or "")


def _read_pe_from_openclaw_websearch() -> Optional[float]:
    """
    Keyless fallback using your running OpenClaw agent + web tools.
    Returns a positive numeric PE value when available.
    """
    prompt = (
        "Use web search to find the latest trailing P/E ratio for Invesco NASDAQ 100 ETF (QQQM). "
        "Reply with JSON only: {\"pe\": <number|null>, \"source\": \"<domain>\", \"as_of\": \"<ISO or date>\"}."
    )
    try:
        text = _run_openclaw_agent(prompt=prompt, timeout_seconds=60)
    except Exception:
        return None
    if not text:
        return None
    # Try strict JSON first.
    try:
        body = json.loads(text)
        pe = _first_number(body.get("pe"))
        if pe is not None and pe > 0:
            return float(pe)
    except Exception:
        pass
    # If web_search provider is unavailable, fallback to web_fetch-based extraction.
    lower = text.lower()
    if "invalid api key" in lower or "no web search tool available" in lower:
        fetch_prompt = (
            "Use web_fetch (not web_search) to get the latest valuation metric for QQQM from these pages: "
            "https://www.etf.com/QQQM and https://www.morningstar.com/etfs/xnas/qqqm/quote . "
            "Return JSON only: {\"pe\": <number|null>, \"source\": \"<domain>\", \"as_of\": \"<date text>\"}."
        )
        try:
            fetched_text = _run_openclaw_agent(prompt=fetch_prompt, timeout_seconds=60)
            body = json.loads(fetched_text)
            pe = _first_number(body.get("pe"))
            if pe is not None and pe > 0:
                return float(pe)
        except Exception:
            pass
    # Fallback parse if the model returned non-JSON text.
    pe = _first_number(text)
    if pe is not None and pe > 0:
        return float(pe)
    return None


def _read_pe_from_brave_websearch() -> Optional[float]:
    try:
        payload = _run_brave_web_search(
            query="QQQM ETF trailing P/E ratio",
            count=8,
            freshness="pm",
        )
    except Exception:
        return None
    results = payload.get("web", {}).get("results", [])
    if not isinstance(results, list):
        return None
    pe_pattern = re.compile(
        r"(?:trailing\s*)?(?:p\s*/\s*e|pe\s*ratio|price[- ]to[- ]earnings)[^0-9]{0,60}(\d{1,3}(?:\.\d+)?)",
        re.I,
    )
    for row in results:
        if not isinstance(row, dict):
            continue
        text_blob = " ".join(
            [
                str(row.get("title", "")),
                str(row.get("description", "")),
                str(row.get("extra_snippets", "")),
            ]
        )
        match = pe_pattern.search(text_blob)
        if not match:
            continue
        value = float(match.group(1))
        if 3.0 <= value <= 150.0:
            return value
    return None


def _extract_fear_greed_from_json_ld(soup: BeautifulSoup) -> Optional[float]:
    scripts = soup.find_all("script", type="application/ld+json")
    for script in scripts:
        try:
            payload = json.loads(script.string or "{}")
        except json.JSONDecodeError:
            continue
        payload_text = json.dumps(payload)
        matches = re.finditer(r"fear[^0-9]{0,20}greed[^0-9]{0,20}(\d{1,3})", payload_text, re.I)
        for match in matches:
            value = float(match.group(1))
            if 0 <= value <= 100:
                return value
    return None


def _extract_fear_greed_from_html(soup: BeautifulSoup) -> Optional[float]:
    text_blob = soup.get_text(" ", strip=True)
    patterns = [
        r"Fear\s*&\s*Greed\s*Index[^0-9]{0,25}(\d{1,3})",
        r"fear-and-greed[^0-9]{0,25}(\d{1,3})",
        r"\bFGI\b[^0-9]{0,25}(\d{1,3})",
    ]
    for pattern in patterns:
        matches = re.finditer(pattern, text_blob, re.I)
        for match in matches:
            value = float(match.group(1))
            if 0 <= value <= 100:
                return value
    html_blob = str(soup)
    json_like_patterns = [
        r'"fear[^"]{0,30}greed[^"]{0,30}"\s*:\s*\{[^{}]{0,120}"score"\s*:\s*(\d{1,3})',
        r'"score"\s*:\s*(\d{1,3})\s*,\s*"rating"\s*:\s*"[^"]*fear[^"]*greed[^"]*"',
    ]
    for pattern in json_like_patterns:
        match = re.search(pattern, html_blob, re.I)
        if match:
            value = float(match.group(1))
            if 0 <= value <= 100:
                return value
    return None


def _read_fear_greed_from_brave_websearch() -> Optional[float]:
    try:
        payload = _run_brave_web_search(
            query="CNN Fear and Greed Index today",
            count=5,
            freshness="pd",
        )
    except Exception:
        return None
    rows = payload.get("web", {}).get("results", [])
    if not isinstance(rows, list):
        return None
    patterns = [
        re.compile(r"fear[^0-9]{0,16}greed[^0-9]{0,16}(\d{1,3})", re.I),
        re.compile(r"\bindex[^0-9]{0,10}(\d{1,3})\b", re.I),
    ]
    for row in rows:
        if not isinstance(row, dict):
            continue
        blob = " ".join([str(row.get("title", "")), str(row.get("description", ""))])
        for pat in patterns:
            m = pat.search(blob)
            if not m:
                continue
            value = float(m.group(1))
            if 0 <= value <= 100:
                return value
    return None


def get_cnn_fear_greed_with_source(timeout_seconds: int = 15) -> tuple[float, str]:
    """Returns (value, source) where source identifies the realtime origin."""
    override = _read_optional_float_env("CNN_FEAR_GREED_OVERRIDE")
    if override is not None:
        if not 0 <= override <= 100:
            raise ValueError("CNN_FEAR_GREED_OVERRIDE must be between 0 and 100.")
        return override, "env-override"

    last_exc: Exception | None = None
    value: Optional[float] = None
    source = ""
    for _ in range(3):
        try:
            response = requests.get(CNN_FG_URL, headers=DEFAULT_HEADERS, timeout=timeout_seconds)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            value = _extract_fear_greed_from_json_ld(soup) or _extract_fear_greed_from_html(soup)
            if value is not None:
                source = "cnn.com"
                break
        except Exception as exc:
            last_exc = exc
    if value is None:
        brave_value = _read_fear_greed_from_brave_websearch()
        if brave_value is not None:
            value = brave_value
            source = "brave-search"
    if value is None:
        if _require_realtime_data():
            if last_exc is not None:
                raise ValueError(f"Realtime CNN Fear & Greed unavailable: {last_exc}") from last_exc
            raise ValueError("Realtime CNN Fear & Greed unavailable from source.")
        cache = _load_cache()
        cached = cache.get("cnn_fear_greed")
        cached_ts = str(cache.get("cnn_fear_greed_ts", ""))
        if isinstance(cached, (int, float)) and _is_fresh(cached_ts):
            return float(cached), "cache"
        if last_exc is not None:
            raise ValueError(f"Unable to parse CNN Fear & Greed index: {last_exc}") from last_exc
        raise ValueError("Unable to parse CNN Fear & Greed index from page content.")
    if not 0 <= value <= 100:
        raise ValueError(f"CNN Fear & Greed index out of expected range: {value}")
    cache = _load_cache()
    cache["cnn_fear_greed"] = float(value)
    cache["cnn_fear_greed_ts"] = datetime.now(timezone.utc).isoformat()
    _save_cache(cache)
    return float(value), source


def get_cnn_fear_greed(timeout_seconds: int = 15) -> float:
    """Scrape CNN Fear & Greed index value (back-compat wrapper)."""
    value, _source = get_cnn_fear_greed_with_source(timeout_seconds=timeout_seconds)
    return value


def _stooq_last_close(symbol: str) -> Optional[float]:
    url = STOOQ_QUOTE_URL.format(symbol=quote(symbol.lower()))
    response = requests.get(url, timeout=20)
    response.raise_for_status()
    rows = [r.strip() for r in response.text.splitlines() if r.strip()]
    if len(rows) < 2:
        return None
    headers = [h.strip().lower() for h in rows[0].split(",")]
    values = [v.strip() for v in rows[1].split(",")]
    if "close" not in headers:
        return None
    idx = headers.index("close")
    if idx >= len(values):
        return None
    return _first_number(values[idx])


def _cboe_vix_last_close() -> Optional[float]:
    response = requests.get(CBOE_VIX_CSV_URL, timeout=20)
    response.raise_for_status()
    rows = [r.strip() for r in response.text.splitlines() if r.strip()]
    if len(rows) < 2:
        return None
    last = rows[-1].split(",")
    if len(last) < 5:
        return None
    return _first_number(last[4])


def get_yahoo_finance_data() -> YahooFinanceSnapshot:
    """Fetch VIX, QQQM PE, and live ETF prices from Yahoo Finance."""
    vix_override = _read_optional_float_env("VIX_OVERRIDE")
    qqq_pe_override = _read_optional_float_env("QQQ_PE_TTM_OVERRIDE")
    if vix_override is not None and qqq_pe_override is not None:
        return YahooFinanceSnapshot(
            vix=vix_override,
            qqqm_pe_ttm=qqq_pe_override,
            etf_prices={},
            fetched_at_utc=datetime.now(timezone.utc).isoformat(),
        )

    strict_realtime = _require_realtime_data()
    vix_ticker = yf.Ticker("^VIX")
    portfolio_tickers = ["QQQM", "AVUV", "SOXQ", "NLR", "JQUA", "COWZ", "IBIT", "USFR", "SGOV"]

    vix_hist = vix_ticker.history(period="1d", interval="1m")
    if vix_hist.empty:
        vix_hist = vix_ticker.history(period="5d")
    vix_value: Optional[float] = None
    vix_source: str = ""
    if not vix_hist.empty:
        vix_value = float(vix_hist["Close"].dropna().iloc[-1])
        vix_source = "yahoo-finance"
    if vix_value is None:
        stooq_v = _stooq_last_close("^vix")
        if stooq_v is not None:
            vix_value = stooq_v
            vix_source = "stooq.com"
    if vix_value is None:
        cboe_v = _cboe_vix_last_close()
        if cboe_v is not None:
            vix_value = cboe_v
            vix_source = "cboe.com"
    if vix_value is None and strict_realtime:
        raise ValueError("Realtime VIX unavailable from all live sources.")
    if vix_value is None:
        cache = _load_cache()
        cached_vix = cache.get("vix")
        if isinstance(cached_vix, (int, float)) and _is_fresh(str(cache.get("vix_ts", ""))):
            vix_value = float(cached_vix)
            vix_source = "cache"
    if vix_value is None:
        raise ValueError("Unable to retrieve VIX historical data.")

    pe_ratio: Optional[float] = None
    pe_source: str = ""
    yf_pe = _read_pe_from_yf("QQQM")
    if yf_pe is not None:
        pe_ratio, pe_source = yf_pe, "yahoo-finance(QQQM)"
    if pe_ratio is None:
        yf_pe2 = _read_pe_from_yf("QQQ")
        if yf_pe2 is not None:
            pe_ratio, pe_source = yf_pe2, "yahoo-finance(QQQ)"
    if pe_ratio is None:
        fmp_pe = _read_pe_from_fmp("QQQM")
        if fmp_pe is not None:
            pe_ratio, pe_source = fmp_pe, "financialmodelingprep(QQQM)"
    if pe_ratio is None:
        fmp_pe2 = _read_pe_from_fmp("QQQ")
        if fmp_pe2 is not None:
            pe_ratio, pe_source = fmp_pe2, "financialmodelingprep(QQQ)"
    if pe_ratio is None:
        brave_pe = _read_pe_from_brave_websearch()
        if brave_pe is not None:
            pe_ratio, pe_source = brave_pe, "brave-search"
    if pe_ratio is None:
        oc_pe = _read_pe_from_openclaw_websearch()
        if oc_pe is not None:
            pe_ratio, pe_source = oc_pe, "openclaw-web"
    if pe_ratio is None and strict_realtime:
        raise ValueError("Realtime QQQM PE unavailable from all live sources.")
    if pe_ratio is None:
        fallback_pe = _read_optional_float_env("QQQM_PE_FALLBACK")
        if fallback_pe is not None and fallback_pe > 0:
            pe_ratio, pe_source = fallback_pe, "env-fallback"
    if pe_ratio is None:
        cache = _load_cache()
        cached_pe = cache.get("qqqm_pe_ttm")
        if isinstance(cached_pe, (int, float)) and _is_fresh(str(cache.get("qqqm_pe_ttm_ts", ""))):
            pe_ratio, pe_source = float(cached_pe), "cache"
        else:
            if strict_realtime:
                raise ValueError("Realtime QQQM PE unavailable and no fresh cache.")
            pe_ratio, pe_source = 30.0, "hardcoded-default"
    pe_ratio = float(pe_ratio)
    if pe_ratio <= 0:
        raise ValueError("QQQM trailing PE ratio is non-positive, source data invalid.")

    etf_prices: Dict[str, float] = {}
    price_sources: Dict[str, str] = {}
    for ticker in portfolio_tickers:
        asset = yf.Ticker(ticker)
        last_price: Optional[float] = None
        ticker_source: str = ""
        try:
            last_price = _first_number(getattr(asset.fast_info, "last_price", None))
            if last_price is not None:
                ticker_source = "yahoo-finance(fast)"
        except Exception:
            last_price = None
        if last_price is None:
            hist = asset.history(period="1d", interval="1m")
            if hist.empty:
                hist = asset.history(period="5d")
            if not hist.empty:
                last_price = float(hist["Close"].dropna().iloc[-1])
                ticker_source = "yahoo-finance(hist)"
        if last_price is None:
            stooq_symbol = f"{ticker}.US"
            stooq_price = _stooq_last_close(stooq_symbol)
            if stooq_price is not None:
                last_price = stooq_price
                ticker_source = "stooq.com"
        if last_price is None and strict_realtime:
            raise ValueError(f"Realtime price unavailable for {ticker} from all live sources.")
        if last_price is None:
            cache = _load_cache()
            cached_prices = cache.get("etf_prices")
            cached_ts = str(cache.get("etf_prices_ts", ""))
            if isinstance(cached_prices, dict) and ticker in cached_prices and _is_fresh(cached_ts):
                last_price = float(cached_prices[ticker])
                ticker_source = "cache"
        if last_price is None:
            raise ValueError(f"Unable to retrieve live price for {ticker}.")
        etf_prices[ticker] = round(float(last_price), 6)
        price_sources[ticker] = ticker_source or "unknown"
    snapshot = YahooFinanceSnapshot(
        vix=vix_value,
        qqqm_pe_ttm=pe_ratio,
        etf_prices=etf_prices,
        fetched_at_utc=datetime.now(timezone.utc).isoformat(),
        vix_source=vix_source or "unknown",
        qqqm_pe_source=pe_source or "unknown",
        price_sources=price_sources,
    )
    cache = _load_cache()
    cache["vix"] = snapshot.vix
    cache["vix_ts"] = snapshot.fetched_at_utc
    cache["qqqm_pe_ttm"] = snapshot.qqqm_pe_ttm
    cache["qqqm_pe_ttm_ts"] = snapshot.fetched_at_utc
    cache["etf_prices"] = snapshot.etf_prices
    cache["etf_prices_ts"] = snapshot.fetched_at_utc
    _save_cache(cache)
    return snapshot


def get_portfolio_news_past_24h(queries: List[str], limit_per_query: int = 3) -> List[Dict[str, str]]:
    """
    Fetch portfolio-related headlines by delegating search to OpenClaw web_search.
    """
    items: List[NewsArticle] = []
    for query in queries:
        try:
            brave_payload = _run_brave_web_search(
                query=f"{query} latest",
                count=limit_per_query,
                freshness="pd",
            )
        except Exception:
            brave_payload = {}
        brave_rows = brave_payload.get("web", {}).get("results", [])
        if isinstance(brave_rows, list):
            count = 0
            for row in brave_rows:
                if not isinstance(row, dict):
                    continue
                title = str(row.get("title", "")).strip()
                link = str(row.get("url", "")).strip()
                source = str(row.get("meta_url", {}).get("hostname", "Brave")).strip() or "Brave"
                pub_date = str(row.get("age", "") or row.get("page_age", "")).strip()
                if not title or not link:
                    continue
                items.append(
                    NewsArticle(
                        query=query,
                        title=title,
                        url=link,
                        source=source,
                        published_utc=pub_date,
                    )
                )
                count += 1
                if count >= limit_per_query:
                    break
        if any(n.query == query for n in items):
            continue
        rss_url = (
            "https://news.google.com/rss/search?"
            f"q={quote(query)}+when:1d&hl=en-US&gl=US&ceid=US:en"
        )
        prompt = (
            "Use web_fetch (or web_search if available) to collect the latest headlines for this query. "
            f"Primary source URL: {rss_url}. "
            "Return JSON only as an array with keys: "
            "[\"title\",\"url\",\"source\",\"published_utc\"]. "
            f"Return up to {limit_per_query} items."
        )
        try:
            text = _run_openclaw_agent(prompt=prompt, timeout_seconds=60)
            payload = json.loads(text)
        except Exception:
            payload = []
        if not isinstance(payload, list):
            payload = []
        count = 0
        for row in payload:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title", "")).strip()
            link = str(row.get("url", "")).strip()
            source = str(row.get("source", "Unknown")).strip() or "Unknown"
            pub_date = str(row.get("published_utc", "")).strip()
            if not title or not link:
                continue
            items.append(
                NewsArticle(
                    query=query,
                    title=title,
                    url=link,
                    source=source,
                    published_utc=pub_date,
                )
            )
            count += 1
            if count >= limit_per_query:
                break
    if not items:
        raise ValueError("OpenClaw web search returned no portfolio-relevant headlines.")

    seen_urls: set = set()
    deduped: List[NewsArticle] = []
    for n in items:
        if n.url in seen_urls:
            continue
        seen_urls.add(n.url)
        deduped.append(n)

    return [
        {
            "query": n.query,
            "title": n.title,
            "url": n.url,
            "source": n.source,
            "published_utc": n.published_utc,
            "discovered_via": "brave-search" if not n.source.startswith("openclaw") else "openclaw-web",
        }
        for n in deduped
    ]

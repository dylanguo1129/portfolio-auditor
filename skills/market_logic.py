"""Deterministic market state and portfolio recommendation engine."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Dict, Mapping

try:
    from .web_scraper import get_cnn_fear_greed_with_source, get_yahoo_finance_data
except ImportError:  # pragma: no cover - supports direct module execution
    from web_scraper import get_cnn_fear_greed_with_source, get_yahoo_finance_data


TARGET_ETFS = ["QQQM", "AVUV", "SOXQ", "NLR", "JQUA", "COWZ", "IBIT"]
SAFE_HAVEN_OPTIONS = ("USFR", "SGOV")


def _pick_safe_haven(target_weights: Mapping[str, float]) -> str:
    normalized = {k.upper() for k in target_weights.keys()}
    for ticker in SAFE_HAVEN_OPTIONS:
        if ticker in normalized:
            return ticker
    return "SGOV"


@dataclass(frozen=True)
class StateThresholds:
    state: str
    take_profit_pct: float
    buy_dip_pct: float


def evaluate_market_state(vix: float, cnn_fg: float, qqq_pe: float) -> StateThresholds:
    """
    Evaluate deterministic traffic-light state with strict priority:
    RED first, then GREEN, then YELLOW fallback.
    """
    if (vix < 14) or (cnn_fg > 80) or (qqq_pe >= 38):
        return StateThresholds(state="RED", take_profit_pct=1.0, buy_dip_pct=-3.0)
    if (vix > 30) and (cnn_fg < 20):
        return StateThresholds(state="GREEN", take_profit_pct=3.0, buy_dip_pct=-1.5)
    return StateThresholds(state="YELLOW", take_profit_pct=2.0, buy_dip_pct=-2.0)


def _to_percent_weights(weights: Mapping[str, float]) -> Dict[str, float]:
    """
    Convert either decimal (0-1) or percentage (0-100) portfolio weights to percentages.
    """
    if not weights:
        return {}
    max_value = max(abs(float(v)) for v in weights.values())
    multiplier = 100.0 if max_value <= 1.0 else 1.0
    return {k.upper(): float(v) * multiplier for k, v in weights.items()}


def calculate_portfolio_deltas(
    current_portfolio: Mapping[str, float],
    target_weights: Mapping[str, float],
    state_thresholds: StateThresholds,
) -> Dict[str, Dict[str, float | str]]:
    """
    Delta = Current Weight(%) - Target Weight(%).
    Actions are deterministic:
    - Delta >= take_profit_pct: SELL excess and convert to SGOV
    - Delta <= buy_dip_pct: BUY using SGOV reserves
    """
    current_pct = _to_percent_weights(current_portfolio)
    target_pct = _to_percent_weights(target_weights)
    safe_haven = _pick_safe_haven(target_weights)

    results: Dict[str, Dict[str, float | str]] = {}
    for ticker in TARGET_ETFS:
        current = current_pct.get(ticker, 0.0)
        target = target_pct.get(ticker, 0.0)
        delta = current - target

        if delta >= state_thresholds.take_profit_pct:
            action = f"SELL excess and convert to {safe_haven}"
        elif delta <= state_thresholds.buy_dip_pct:
            action = f"BUY using {safe_haven} reserves"
        else:
            action = "HOLD"

        results[ticker] = {
            "current_weight_pct": round(current, 4),
            "target_weight_pct": round(target, 4),
            "delta_pct": round(delta, 4),
            "action": action,
        }
    return results


def run_market_audit(
    current_portfolio: Mapping[str, float],
    target_weights: Mapping[str, float],
    *,
    yf_snapshot=None,
    cnn_fg_with_source=None,
) -> Dict[str, object]:
    """
    Deterministic authority function for market state and rebalance actions.

    ``yf_snapshot`` and ``cnn_fg_with_source`` may be supplied by the caller to
    avoid double-fetching realtime data within a single run.
    """
    if cnn_fg_with_source is not None:
        cnn_fg, cnn_source = cnn_fg_with_source
    else:
        cnn_fg, cnn_source = get_cnn_fear_greed_with_source()
    if yf_snapshot is None:
        yf_snapshot = get_yahoo_finance_data()
    state = evaluate_market_state(
        vix=yf_snapshot.vix,
        cnn_fg=cnn_fg,
        qqq_pe=yf_snapshot.qqqm_pe_ttm,
    )
    actions = calculate_portfolio_deltas(
        current_portfolio=current_portfolio,
        target_weights=target_weights,
        state_thresholds=state,
    )

    return {
        "market_state": state.state,
        "thresholds": {
            "take_profit_pct": state.take_profit_pct,
            "buy_dip_pct": state.buy_dip_pct,
        },
        "indicators": {
            "vix": round(yf_snapshot.vix, 4),
            "cnn_fear_greed": round(cnn_fg, 4),
            "qqqm_pe_ttm": round(yf_snapshot.qqqm_pe_ttm, 4),
            "portfolio_prices": yf_snapshot.etf_prices,
            "market_data_fetched_at_utc": yf_snapshot.fetched_at_utc,
        },
        "sources": {
            "vix": yf_snapshot.vix_source,
            "cnn_fear_greed": cnn_source,
            "qqqm_pe_ttm": yf_snapshot.qqqm_pe_source,
            "portfolio_prices": yf_snapshot.price_sources or {},
        },
        "recommendations": actions,
    }


def openclaw_market_auditor(input_payload: str) -> str:
    """
    OpenClaw-compatible entrypoint:
    expects JSON string with `current_portfolio` and `target_weights`.
    """
    parsed = json.loads(input_payload)
    current = parsed.get("current_portfolio", {})
    target = parsed.get("target_weights", {})
    result = run_market_audit(current_portfolio=current, target_weights=target)
    return json.dumps(result, indent=2, sort_keys=True)


if __name__ == "__main__":
    # Optional local smoke test payload shape
    sample = {
        "current_portfolio": {
            "QQQM": 0.16,
            "AVUV": 0.14,
            "SOXQ": 0.08,
            "NLR": 0.11,
            "JQUA": 0.10,
            "COWZ": 0.10,
            "IBIT": 0.09,
            "SGOV": 0.22,
        },
        "target_weights": {
            "QQQM": 0.15,
            "AVUV": 0.15,
            "SOXQ": 0.10,
            "NLR": 0.10,
            "JQUA": 0.10,
            "COWZ": 0.10,
            "IBIT": 0.10,
            "SGOV": 0.20,
        },
    }
    print(openclaw_market_auditor(json.dumps(sample)))

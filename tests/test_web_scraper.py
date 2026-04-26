import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from skills import web_scraper


class DummyCompletedProcess:
    def __init__(self, stdout: str):
        self.stdout = stdout


class DummyResponse:
    def __init__(self, text: str = "", content: bytes | None = None):
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")

    def raise_for_status(self) -> None:
        return None


class DummyTicker:
    def __init__(self, symbol: str):
        self.symbol = symbol
        self.fast_info = SimpleNamespace(last_price=100.12, pe_ratio=28.7)
        self.info = {"trailingPE": 28.7}

    def history(self, period: str, interval: str | None = None):
        if self.symbol == "^VIX":
            return pd.DataFrame({"Close": [17.5, 18.1]})
        return pd.DataFrame({"Close": [99.0, 101.0]})


class WebScraperTests(unittest.TestCase):
    def test_cnn_fear_greed_parse_from_html(self):
        html = "<html><body>Fear &amp; Greed Index 42</body></html>"
        with patch("skills.web_scraper.requests.get", return_value=DummyResponse(text=html)):
            value = web_scraper.get_cnn_fear_greed()
            self.assertEqual(value, 42.0)

    def test_yahoo_snapshot_includes_prices_and_qqqm_pe(self):
        with patch("skills.web_scraper.yf.Ticker", side_effect=lambda s: DummyTicker(s)), patch(
            "skills.web_scraper._save_cache"
        ):
            snapshot = web_scraper.get_yahoo_finance_data()
        self.assertGreater(snapshot.vix, 0)
        self.assertGreater(snapshot.qqqm_pe_ttm, 0)
        self.assertIn("QQQM", snapshot.etf_prices)
        self.assertIn("USFR", snapshot.etf_prices)
        self.assertTrue(snapshot.fetched_at_utc.endswith("+00:00"))

    def test_news_reader_parses_openclaw_json(self):
        payload = (
            '[{"title":"QQQM rises","url":"https://example.com/a","source":"Reuters","published_utc":"2026-04-25T12:00:00Z"},'
            '{"title":"AVUV update","url":"https://example.com/b","source":"Bloomberg","published_utc":"2026-04-25T13:00:00Z"}]'
        )
        with patch("skills.web_scraper._run_brave_web_search", return_value={}), patch(
            "skills.web_scraper._run_openclaw_agent", return_value=payload
        ):
            rows = web_scraper.get_portfolio_news_past_24h(["QQQM news"], limit_per_query=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["source"], "Reuters")
        self.assertIn("url", rows[0])

    def test_news_reader_prefers_brave_when_available(self):
        brave_payload = {
            "web": {
                "results": [
                    {
                        "title": "QQQM headlines",
                        "url": "https://example.com/q",
                        "meta_url": {"hostname": "example.com"},
                        "age": "2h ago",
                    }
                ]
            }
        }
        with patch("skills.web_scraper._run_brave_web_search", return_value=brave_payload):
            rows = web_scraper.get_portfolio_news_past_24h(["QQQM news"], limit_per_query=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "example.com")
        self.assertEqual(rows[0]["title"], "QQQM headlines")

    def test_cnn_fallback_to_cache_when_source_unavailable(self):
        with patch("skills.web_scraper.requests.get", side_effect=RuntimeError("cnn unavailable")), patch(
            "skills.web_scraper._load_cache",
            return_value={"cnn_fear_greed": 48.0, "cnn_fear_greed_ts": "2026-04-25T19:00:00+00:00"},
        ), patch("skills.web_scraper._is_fresh", return_value=True), patch(
            "skills.web_scraper._require_realtime_data", return_value=False
        ):
            value = web_scraper.get_cnn_fear_greed()
            self.assertEqual(value, 48.0)

    def test_cnn_strict_mode_raises_when_live_unavailable(self):
        with patch("skills.web_scraper.requests.get", side_effect=RuntimeError("cnn unavailable")), patch(
            "skills.web_scraper._require_realtime_data", return_value=True
        ):
            with self.assertRaises(ValueError):
                web_scraper.get_cnn_fear_greed()

    def test_openclaw_websearch_pe_parser(self):
        fake = {
            "result": {
                "payloads": [{"text": "{\"pe\": 27.4, \"source\": \"example.com\", \"as_of\": \"2026-04-25\"}"}]
            }
        }
        with patch("skills.web_scraper.subprocess.run", return_value=DummyCompletedProcess(stdout=str(fake).replace("'", '"'))):
            value = web_scraper._read_pe_from_openclaw_websearch()
        self.assertEqual(value, 27.4)

    def test_brave_websearch_pe_parser(self):
        payload = {
            "web": {
                "results": [
                    {
                        "title": "QQQM quote",
                        "description": "PE Ratio (TTM) 34.85 with strong volume.",
                    }
                ]
            }
        }
        with patch("skills.web_scraper._run_brave_web_search", return_value=payload):
            value = web_scraper._read_pe_from_brave_websearch()
        self.assertEqual(value, 34.85)


if __name__ == "__main__":
    unittest.main()

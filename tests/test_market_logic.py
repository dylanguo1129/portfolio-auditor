import unittest
from unittest.mock import patch

from skills.market_logic import run_market_audit


class DummySnapshot:
    def __init__(self):
        self.vix = 19.2
        self.qqqm_pe_ttm = 29.4
        self.etf_prices = {
            "QQQM": 200.1,
            "AVUV": 101.2,
            "SOXQ": 45.3,
            "NLR": 87.4,
            "JQUA": 56.5,
            "COWZ": 49.6,
            "IBIT": 38.7,
            "USFR": 50.01,
        }
        self.fetched_at_utc = "2026-04-25T20:00:00+00:00"
        self.vix_source = "test-yahoo"
        self.qqqm_pe_source = "test-yahoo"
        self.price_sources = {ticker: "test-yahoo" for ticker in self.etf_prices}


class MarketLogicTests(unittest.TestCase):
    @patch("skills.market_logic.get_cnn_fear_greed_with_source", return_value=(55.0, "test-cnn"))
    @patch("skills.market_logic.get_yahoo_finance_data", return_value=DummySnapshot())
    def test_audit_output_contains_required_live_fields(self, _mock_yf, _mock_cnn):
        weights = {
            "QQQM": 30,
            "AVUV": 18,
            "SOXQ": 7,
            "NLR": 10,
            "JQUA": 10,
            "COWZ": 10,
            "IBIT": 5,
            "USFR": 10,
        }
        out = run_market_audit(current_portfolio=weights, target_weights=weights)
        self.assertIn("indicators", out)
        indicators = out["indicators"]
        self.assertIn("vix", indicators)
        self.assertIn("qqqm_pe_ttm", indicators)
        self.assertIn("portfolio_prices", indicators)
        self.assertIn("USFR", indicators["portfolio_prices"])


if __name__ == "__main__":
    unittest.main()

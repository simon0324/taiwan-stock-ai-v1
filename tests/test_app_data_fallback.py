import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class DataFallbackTests(unittest.TestCase):
    def setUp(self):
        app.DATA_WARNINGS.clear()

    def test_revenue_uses_previous_value_when_source_is_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            docs = Path(folder)
            (docs / "results.json").write_text(
                json.dumps({"market_date": "2026-09-04", "stocks": [{"code": "2330", "revenue": 12.5}]}),
                encoding="utf-8",
            )
            with patch.object(app, "DOCS", docs), patch.object(app, "get_json", side_effect=RuntimeError("empty")):
                self.assertEqual(app.fetch_revenue(), {"2330": 12.5})
        self.assertIn("2026-09-04", app.DATA_WARNINGS[0])

    def test_revenue_stops_when_source_and_previous_data_are_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(app, "DOCS", Path(folder)), patch.object(app, "get_json", side_effect=RuntimeError("empty")):
                with self.assertRaisesRegex(RuntimeError, "沒有上次資料可備援"):
                    app.fetch_revenue()

    def test_revenue_rejects_empty_payload(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(app, "DOCS", Path(folder)), patch.object(app, "get_json", return_value=[]):
                with self.assertRaisesRegex(RuntimeError, "沒有上次資料可備援"):
                    app.fetch_revenue()


if __name__ == "__main__":
    unittest.main()


class EvolutionPackageOneTests(unittest.TestCase):
    def setUp(self):
        app.DATA_WARNINGS.clear()

    def test_revenue_clip_and_score_penalty(self):
        self.assertEqual(app.clip_revenue(695.4), 100.0)
        self.assertEqual(app.clip_revenue(-80), -50.0)
        self.assertLess(app.revenue_score(695.4, 99, {"revenue_streak": 1}),
                        app.revenue_score(80, 99, {"revenue_streak": 3, "revenue_10m_high": True}))

    def test_institutional_parses_t86_and_trust_streak(self):
        import datetime as dt
        payload = {"stat": "OK", "fields": ["證券代號", "外陸資買賣超股數(不含外資自營商)",
                                            "投信買賣超股數", "自營商買賣超股數"],
                   "data": [["2330", "1,000", "500", "-100"]]}
        with patch.object(app, "get_json", return_value=payload):
            result = app.fetch_institutional([dt.date(2026, 12, 10), dt.date(2026, 12, 11)])
        self.assertEqual(result["2330"]["foreign_5d"], 2000)
        self.assertEqual(result["2330"]["trust_5d"], 1000)
        self.assertEqual(result["2330"]["trust_streak"], 2)

    def test_adjust_splits_scales_prior_prices(self):
        rows = [{"open": 100, "close": 100, "high": 100, "low": 100},
                {"open": 25, "close": 25, "high": 25, "low": 25}]
        adjusted, split = app.adjust_splits(rows)
        self.assertTrue(split)
        self.assertEqual(adjusted[0]["close"], 25)


class EvolutionPackageTwoThreeTests(unittest.TestCase):
    def test_position_score_penalizes_chasing_and_falling(self):
        self.assertEqual(app.position_score(3, 5, 5, 1, 1)[1], "位置適中")
        self.assertLess(app.position_score(18, 20, 22, 4, 5)[0], 25)
        score, label = app.position_score(1.7, -10.2, -5, 1, -8.9)
        self.assertEqual(label, "待止穩")
        self.assertLessEqual(score, 45)

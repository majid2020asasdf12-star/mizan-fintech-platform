from __future__ import annotations

import importlib.util
import unittest
from datetime import date, timedelta

from mizan import analytics, economics, forecast, risk
from mizan.core import ValidationError
from mizan.demo import generate_demo
from tests.helpers import daily_series, tx


class AnalyticsTests(unittest.TestCase):
    def test_empty_summary(self):
        summary = analytics.summarize([])
        self.assertEqual(summary["net_minor"], 0)
        self.assertIsNone(summary["settlement_rate"])
        self.assertIsNone(summary["average_sale_minor"])
        self.assertEqual(analytics.daily_cashflow([]), [])

    def test_posted_only(self):
        rows = [tx("A", amount="50"), tx("B", direction="OUT", amount="20"), tx("C", amount="100", status="PENDING"), tx("D", amount="10", status="FAILED"), tx("E", amount="20", status="REFUNDED")]
        s = analytics.summarize(rows)
        self.assertEqual(s["inflow_minor"], 5000)
        self.assertEqual(s["outflow_minor"], 2000)
        self.assertEqual(s["net_minor"], 3000)
        self.assertEqual(s["settlement_rate"], .5)
        self.assertEqual(s["failure_rate"], .25)
        self.assertEqual(s["gross_sales_minor"], 5000)

    def test_daily_fills_missing_dates(self):
        rows = [tx("A", day="2026-01-01"), tx("B", day="2026-01-03", direction="OUT", amount="2")]
        result = analytics.daily_cashflow(rows)
        self.assertEqual(len(result), 3)
        self.assertEqual(result[1]["net_minor"], 0)
        self.assertEqual(result[2]["cumulative_minor"], 800)

    def test_filter_inclusive(self):
        rows = [tx("A", day="2026-01-01"), tx("B", day="2026-01-02"), tx("C", day="2026-01-03")]
        selected = analytics.select_period(rows, "2026-01-02", "2026-01-03")
        self.assertEqual([r.transaction_id for r in selected], ["B", "C"])
        with self.assertRaises(ValidationError):
            analytics.select_period(rows, "2026-02-01", "2026-01-01")

    def test_daily_period_limit(self):
        with self.assertRaises(ValidationError):
            analytics.daily_cashflow([tx("A", day="2000-01-01"), tx("B", day="2026-01-01")])

    def test_group_totals(self):
        rows = [tx("A"), tx("B", direction="OUT", category="rent"), tx("C", amount="4")]
        groups = analytics.grouped_metrics(rows, "category")
        self.assertEqual(groups[0]["name"], "sales")
        self.assertEqual(sum(r["net_minor"] for r in groups), 400)
        with self.assertRaises(ValidationError):
            analytics.grouped_metrics(rows, "status")

    def test_monthly_change(self):
        rows = [tx("A", day="2026-01-01"), tx("B", day="2026-02-01", amount="15")]
        monthly = analytics.monthly_cashflow(rows)
        self.assertIsNone(monthly[0]["inflow_change_vs_previous_observed_month"])
        self.assertEqual(monthly[1]["inflow_change_vs_previous_observed_month"], .5)

    def test_concentration(self):
        rows = [tx("A", merchant="X", amount="75"), tx("B", merchant="Y", amount="25")]
        result = analytics.concentration(rows)
        self.assertAlmostEqual(result["hhi"], .625)
        self.assertAlmostEqual(result["top_three_share"], 1.0)
        self.assertIsNone(analytics.concentration([])["hhi"])

    def test_budget_states(self):
        rows = [tx("A", direction="OUT", category="rent", amount="100"), tx("B", direction="OUT", category="food", amount="80"), tx("C", direction="OUT", category="fees", amount="2")]
        budgets = {"rent": 9000, "food": 10000, "fees": 1000}
        result = {r["category"]: r for r in analytics.budget_report(rows, budgets, "2026-01")}
        self.assertEqual(result["rent"]["state"], "OVER")
        self.assertEqual(result["food"]["state"], "WATCH")
        self.assertEqual(result["fees"]["state"], "OK")

    def test_recurring_weekly(self):
        rows = [tx(f"T{i}", day=(date(2026,1,1)+timedelta(days=7*i)).isoformat(), direction="OUT", category="subscription") for i in range(4)]
        recurring = analytics.recurring_payments(rows)
        self.assertEqual(len(recurring), 1)
        self.assertEqual(recurring[0]["interval_days"], 7)
        self.assertEqual(recurring[0]["next_estimated_day"], "2026-01-29")

    def test_recurring_rejects_unstable(self):
        rows = [tx(f"T{i}", day=(date(2026,1,1)+timedelta(days=7*i)).isoformat(), direction="OUT", amount=str((i+1)*100)) for i in range(4)]
        self.assertEqual(analytics.recurring_payments(rows), [])

    def test_reconciliation_all_states(self):
        rows = [tx("A"), tx("B"), tx("C"), tx("D", day="2026-01-05"), tx("E"), tx("F", status="PENDING")]
        records = [
            {"transaction_id":"A", "settled_minor":900, "fee_minor":100, "settlement_day":"2026-01-02"},
            {"transaction_id":"B", "settled_minor":800, "fee_minor":100, "settlement_day":"2026-01-02"},
            {"transaction_id":"E", "settled_minor":900, "fee_minor":100, "settlement_day":"2025-12-31"},
        ]
        report = analytics.reconciliation(rows, records, date(2026,1,5))
        self.assertEqual(report["counts"], {"MATCHED":1,"MISMATCH":1,"OVERDUE":1,"AWAITING":1,"INVALID_DATE":1})
        self.assertEqual(report["absolute_mismatch_minor"], 100)
        self.assertEqual(report["unsettled_gross_minor"], 2000)
        self.assertEqual(report["match_rate"], .2)

    def test_future_settlement_excluded(self):
        row = tx()
        record = {"transaction_id":"T1","settled_minor":900,"fee_minor":100,"settlement_day":"2026-01-08"}
        result = analytics.reconciliation([row], [record], date(2026,1,3))
        self.assertEqual(result["items"][0]["state"], "AWAITING")


class RiskTests(unittest.TestCase):
    def test_prior_not_future(self):
        rows = [tx("A", amount="10"), tx("B", day="2026-01-02", amount="100000")]
        baseline = risk.features(rows[:1])[0]
        result = risk.features(rows)[0]
        self.assertEqual(baseline, result)
        self.assertEqual(result["prior_count"], 0)

    def test_same_timestamp_peers(self):
        rows = [tx("A"), tx("B"), tx("C", timestamp="2026-01-01T12:01:00Z")]
        result = risk.features(rows)
        self.assertEqual(result[0]["prior_15m"], 0)
        self.assertEqual(result[1]["prior_15m"], 0)
        self.assertEqual(result[2]["prior_15m"], 2)

    def test_window_expiration(self):
        rows = [tx("A", status="FAILED"), tx("B", timestamp="2026-01-01T12:15:00Z"), tx("C", timestamp="2026-01-01T12:15:01Z")]
        result = risk.features(rows)
        self.assertEqual(result[1]["failed_15m"], 1)
        self.assertEqual(result[2]["failed_15m"], 0)
        self.assertEqual(result[2]["same_15m"], 1)

    def test_account_separation(self):
        rows = [tx("A"), tx("B", account_id="A2", timestamp="2026-01-01T12:01:00Z")]
        result = risk.features(rows)
        self.assertEqual(result[1]["prior_count"], 0)
        self.assertEqual(result[1]["prior_15m"], 0)

    def test_direction_specific_baseline(self):
        rows = [tx(f"T{i}", day=(date(2026,1,1)+timedelta(days=i)).isoformat(), amount="10") for i in range(10)]
        rows.append(tx("OUT", day="2026-01-12", direction="OUT", amount="100"))
        self.assertIsNone(risk.features(rows)[-1]["amount_ratio"])

    def test_rule_reasons_and_cap(self):
        feature = {"amount_ratio":10,"prior_15m":10,"new_merchant":True,"failed_15m":5,"same_15m":3,"amount_minor":2_000_000}
        result = risk.rule_score(feature)
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["risk_band"], "HIGH")
        self.assertEqual(len(result["reasons"]), 6)

    def test_low_risk_default(self):
        result = risk.rule_alerts([tx()])[0]
        self.assertEqual(result["score"], 0)
        self.assertEqual(result["risk_band"], "LOW")

    def test_metrics_confusion_matrix(self):
        rows = [{"transaction_id":k,"score":v} for k,v in [("A",90),("B",90),("C",10),("D",10),("UNLABELED",90)]]
        result = risk.evaluate_labels(rows, {"A":True,"B":False,"C":True,"D":False}, "score", 60)
        self.assertEqual(result["evaluated"], 4)
        self.assertEqual(result["precision"], .5)
        self.assertEqual(result["recall"], .5)
        self.assertEqual(result["f1"], .5)

    def test_insufficient_anomaly_data(self):
        self.assertFalse(risk.anomaly_model(risk.rule_alerts([tx()]))["available"])

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "optional ML dependency")
    def test_anomaly_chronological_split(self):
        rows, _, _ = generate_demo(days=20)
        scored = risk.rule_alerts(rows)
        model = risk.anomaly_model(scored)
        self.assertTrue(model["available"])
        self.assertEqual(model["training_count"]+model["holdout_count"], len(rows))
        self.assertTrue(all(r["timestamp"] >= model["split_timestamp"] for r in model["ranked"]))
        self.assertTrue(all(0 <= r["anomaly_percentile"] <= 100 for r in model["ranked"]))


class ForecastTests(unittest.TestCase):
    def test_insufficient_history(self):
        result = forecast.forecast_cashflow(daily_series(20))
        self.assertFalse(result["available"])

    def test_seasonal_baseline(self):
        values = [100, 200, 300, 400, 500, 600, 700] * 6
        self.assertEqual(forecast.seasonal_prediction(values), 100)
        self.assertEqual(forecast.backtest(values)["weekly_median"]["mae_minor"], 0)

    def test_prediction_horizon_and_order(self):
        rows = daily_series()
        result = forecast.forecast_cashflow(rows, days=14, paths=100)
        self.assertTrue(result["available"])
        self.assertEqual(len(result["forecast"]), 14)
        self.assertEqual(result["starting_balance_minor"], rows[-1]["cumulative_minor"])
        for point in result["forecast"]:
            self.assertLessEqual(point["p10_minor"], point["p50_minor"])
            self.assertLessEqual(point["p50_minor"], point["p90_minor"])

    def test_seed_reproducible(self):
        rows = daily_series()
        first = forecast.forecast_cashflow(rows, paths=100, seed=12)
        second = forecast.forecast_cashflow(rows, paths=100, seed=12)
        self.assertEqual(first, second)

    def test_expense_shock_reduces_cash(self):
        rows = daily_series()
        base = forecast.forecast_cashflow(rows, paths=100)
        stress = forecast.forecast_cashflow(rows, paths=100, expense_shock=.5)
        self.assertLess(stress["ending_p50_minor"], base["ending_p50_minor"])

    def test_zero_income_shock(self):
        result = forecast.forecast_cashflow(daily_series(), paths=100, income_shock=-1)
        self.assertTrue(all(r["inflow_minor"] == 0 for r in result["forecast"]))

    def test_negative_opening(self):
        result = forecast.forecast_cashflow(daily_series(), opening_minor=-100_000_000, paths=100)
        self.assertEqual(result["negative_balance_path_share"], 1)

    def test_invalid_horizon(self):
        with self.assertRaises(ValidationError):
            forecast.forecast_cashflow(daily_series(), days=91)
        with self.assertRaises(ValidationError):
            forecast.forecast_cashflow(daily_series(), expense_shock=3)

    def test_quantile(self):
        self.assertEqual(forecast.quantile([0,100], .5), 50)
        self.assertEqual(forecast.quantile([100,0], .1), 10)


class EconomicsTests(unittest.TestCase):
    def test_fee_rounding(self):
        tariff = economics.Tariff(100, 2)
        self.assertEqual(tariff.payment_fee(150), 4)
        self.assertEqual(tariff.payment_fee(10000), 102)

    def test_invalid_tariff(self):
        for args in ((-1,0),(10001,0),(1,-1)):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                economics.Tariff(*args)

    def test_compare_tariffs(self):
        rows = [tx("A", amount="100"), tx("B", amount="100", day="2026-02-01"), tx("C", status="FAILED")]
        result = economics.compare_tariffs(rows, economics.Tariff(100, 0, 50), economics.Tariff(50, 0))
        self.assertEqual(result["base"]["total_cost_minor"], 300)
        self.assertEqual(result["alternative"]["total_cost_minor"], 100)
        self.assertEqual(result["savings_minor"], 200)

    def test_empty_tariff(self):
        result = economics.compare_tariffs([], economics.Tariff(100,0), economics.Tariff(50,0))
        self.assertEqual(result["savings_minor"], 0)
        self.assertIsNone(result["relative_savings"])

    def test_observed_fees_only_matched(self):
        rows = [tx("A"), tx("B")]
        settlements = [{"transaction_id":"A","settled_minor":990,"fee_minor":10,"settlement_day":"2026-01-01"},{"transaction_id":"B","settled_minor":900,"fee_minor":10,"settlement_day":"2026-01-01"}]
        report = economics.observed_fees(rows, settlements)
        self.assertEqual(report["matched"], 1)
        self.assertEqual(report["coverage"], .5)
        self.assertEqual(report["total_fee_minor"], 10)
        self.assertEqual(report["excluded_mismatch"], 1)

    def test_sensitivity_monotonic(self):
        rows = [tx(amount="1000")]
        results = economics.fee_sensitivity(rows, economics.Tariff(100,0), [200,50,100,100])
        self.assertEqual([r["basis_points"] for r in results], [50,100,200])
        self.assertEqual([r["savings_minor"] for r in results], [500,0,-1000])

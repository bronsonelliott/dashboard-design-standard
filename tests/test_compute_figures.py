"""Tests for compute_figures.py. Each test runs the script the way a person
would: through its command line, on a small invented CSV from tests/fixtures/
and a small spec from tests/fixtures/specs/. Expected numbers are worked out
by hand in the comments, never read back from the script."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "dashboard-standard" / "scripts" / "compute_figures.py"
FIXTURES = ROOT / "tests" / "fixtures"
SPECS = FIXTURES / "specs"


def run_script(fixture, spec, *extra_args):
    """Run the script and return the finished process."""
    command = [sys.executable, str(SCRIPT), str(FIXTURES / fixture),
               str(SPECS / spec), *extra_args]
    return subprocess.run(command, capture_output=True, text=True)


def figures(fixture, spec, *extra_args):
    """Run the script, expect success, return the parsed output."""
    result = run_script(fixture, spec, *extra_args)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


class Rates(unittest.TestCase):
    def test_discount_is_an_average_of_row_rates(self):
        # Feb discounts: .20 0 .30 .10 .05 .35 -> sum 1.00, 6 rows -> 0.16667
        # Jan discounts: .10 0 .25 .40 .05 .15 -> sum 0.95, 6 rows -> 0.15833
        out = figures("orders_discount.csv", "discount_rate.json")
        fig = out["figures"]["discount"]
        self.assertEqual(fig["kind"], "rate")
        self.assertEqual(fig["aggregation"], "average of row rates")
        self.assertAlmostEqual(fig["value"], 1.0 / 6, places=5)
        self.assertEqual(fig["display"], "16.7%")
        self.assertAlmostEqual(fig["comparison"]["value"], 0.95 / 6, places=5)
        self.assertEqual(fig["comparison"]["display"], "15.8%")
        self.assertEqual(fig["comparison"]["label"], "vs Jan 2025")
        self.assertEqual(fig["comparison"]["change_display"], "+0.8 pts")

    def test_a_plain_column_sum_never_appears(self):
        # Adding the Discount column up gives 1.95 (all rows) or 1.0 (Feb).
        result = run_script("orders_discount.csv", "discount_rate.json")
        self.assertNotIn("1.95", result.stdout)
        self.assertNotIn('"value": 1.0,', result.stdout)

    def test_discount_weighted_by_sales(self):
        # Feb: (720*.2 + 1540*0 + 310.4*.3 + 860*.1 + 95*.05 + 2075.8*.35)
        #      = 144 + 0 + 93.12 + 86 + 4.75 + 726.53 = 1054.40
        # Feb sales = 720 + 1540 + 310.4 + 860 + 95 + 2075.8 = 5601.2
        out = figures("orders_discount.csv", "discount_weighted.json")
        fig = out["figures"]["discount"]
        self.assertEqual(fig["aggregation"], "rate weighted by Sales")
        self.assertAlmostEqual(fig["value"], 1054.4 / 5601.2, places=5)
        self.assertEqual(fig["display"], "18.8%")


class PointInTime(unittest.TestCase):
    def test_headcount_is_the_latest_month_not_all_months(self):
        # Apr: 15 + 9 + 6 = 30. Mar: 13 + 9 + 5 = 27. All months added = 108.
        fig = figures("headcount_monthly.csv", "headcount_headline.json")["figures"]["headcount"]
        self.assertEqual(fig["value"], 30)
        self.assertEqual(fig["period"], "2025-04")
        self.assertEqual(fig["comparison"]["value"], 27)
        self.assertEqual(fig["comparison"]["label"], "vs Mar 2025")
        self.assertEqual(fig["comparison"]["change"], 3)
        self.assertEqual(fig["comparison"]["change_pct_display"], "+11.1%")

    def test_amount_follows_the_profile_without_an_override(self):
        # Profile reads Amount as point-in-time. Apr: 1290 + 820 + 475.5 = 2585.5
        fig = figures("amount_monthly_accounts.csv", "amount_headline.json")["figures"]["amount"]
        self.assertEqual(fig["kind"], "point-in-time")
        self.assertAlmostEqual(fig["value"], 2585.5)

    def test_amount_override_to_point_in_time(self):
        out = figures("amount_monthly_accounts.csv", "amount_headline.json",
                      "--treat", "Amount=point-in-time")
        fig = out["figures"]["amount"]
        self.assertEqual(fig["kind"], "point-in-time")
        self.assertAlmostEqual(fig["value"], 2585.5)
        # Mar: 1310 + 795.5 + 460 = 2565.5
        self.assertAlmostEqual(fig["comparison"]["value"], 2565.5)

    def test_amount_override_to_flow_sums_across_periods(self):
        # All rows: Jan 2445.75 + Feb 2500.75 + Mar 2565.5 + Apr 2585.5 = 10097.5
        out = figures("amount_monthly_accounts.csv", "amount_all_periods.json",
                      "--treat", "Amount=flow")
        fig = out["figures"]["amount"]
        self.assertEqual(fig["kind"], "flow")
        self.assertAlmostEqual(fig["value"], 10097.5)
        self.assertEqual(fig["comparison"]["status"], "none")

    def test_mrr_is_one_current_figure_of_active_subscriptions(self):
        # Active: 1200 + 480 + 960 + 1800 + 4800 + 720 = 9960 (cancelled left out)
        fig = figures("subscriptions_small.csv", "mrr_headline.json")["figures"]["mrr"]
        self.assertEqual(fig["value"], 9960)
        self.assertEqual(fig["display"], "$9,960")
        self.assertIsNone(fig["period"])
        self.assertEqual(fig["comparison"]["status"], "none")

    def test_adding_a_point_in_time_measure_across_periods_is_refused(self):
        result = run_script("headcount_monthly.csv", "headcount_all_periods.json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Headcount", result.stderr)
        self.assertEqual(result.stdout, "")


class FlowsAndComparisons(unittest.TestCase):
    def test_latest_month_against_prior_month(self):
        # Mar: 1250 + 900 = 2150. Feb: 1100 + 780 = 1880. Change 270 = +14.4%.
        fig = figures("plan_target.csv", "sales_headline.json")["figures"]["sales"]
        self.assertEqual(fig["value"], 2150)
        self.assertEqual(fig["period_display"], "Mar 2025")
        self.assertEqual(fig["comparison"]["value"], 1880)
        self.assertEqual(fig["comparison"]["change"], 270)
        self.assertEqual(fig["comparison"]["change_pct_display"], "+14.4%")

    def test_comparison_against_a_plan_column(self):
        # Mar target: 1050 + 850 = 1900. 2150 - 1900 = 250 = +13.2%.
        fig = figures("plan_target.csv", "sales_vs_target.json")["figures"]["sales"]
        self.assertEqual(fig["comparison"]["label"], "vs Target")
        self.assertEqual(fig["comparison"]["value"], 1900)
        self.assertEqual(fig["comparison"]["change"], 250)
        self.assertEqual(fig["comparison"]["change_pct_display"], "+13.2%")

    def test_one_period_and_no_plan_says_no_valid_comparison(self):
        # 100 + 250 + 175 + 90 + 310 = 925
        fig = figures("one_period_no_plan.csv", "sales_headline.json")["figures"]["sales"]
        self.assertEqual(fig["value"], 925)
        self.assertEqual(fig["comparison"]["status"], "none")
        self.assertEqual(fig["comparison"]["label"], "no valid comparison")
        self.assertIn("prior period", fig["comparison"]["reason"])

    def test_partial_current_month_is_not_the_headline(self):
        # Feb stops on the 10th, so Jan is the headline: 100 + 150 + 120 = 370
        out = figures("partial_month.csv", "sales_headline.json")
        self.assertEqual(out["figures"]["sales"]["value"], 370)
        self.assertEqual(out["period"]["headline_period"], "2025-01")
        self.assertEqual(out["period"]["excluded_partial_period"], "2025-02")


class OtherOperations(unittest.TestCase):
    def test_margin_and_distinct_orders(self):
        # Mar: profit 105 / sales 640 = 0.1640625. Feb: 68 / 400 = 0.17.
        # Mar orders O-7..O-11 = 5. Feb orders O-3..O-6 = 4.
        out = figures("sales_profit.csv", "margin_orders.json")["figures"]
        self.assertAlmostEqual(out["margin"]["value"], 105 / 640, places=6)
        self.assertEqual(out["margin"]["display"], "16.4%")
        self.assertEqual(out["margin"]["comparison"]["change_display"], "-0.6 pts")
        self.assertEqual(out["orders"]["value"], 5)
        self.assertEqual(out["orders"]["comparison"]["value"], 4)

    def test_breakdown_returns_top_n_plus_other_that_adds_up(self):
        # Mar by segment: Alpha 300, Beta 100, Gamma 90, Epsilon 60, Delta 50,
        # Zeta 40. Limit 3 -> Alpha, Beta, Gamma, Other = 60 + 50 + 40 = 150.
        fig = figures("sales_profit.csv", "breakdown_limit3.json")["figures"]["by_segment"]
        names = [row["name"] for row in fig["rows"]]
        self.assertEqual(names, ["Alpha", "Beta", "Gamma", "Other"])
        values = [row["value"] for row in fig["rows"]]
        self.assertEqual(values, [300, 100, 90, 150])
        self.assertEqual(fig["rows"][3]["category_count"], 3)
        self.assertEqual(sum(values), fig["total"]["value"])
        self.assertEqual(fig["total"]["value"], 640)

    def test_series_by_period(self):
        # Jan 100 + 50 + 200 = 350. Feb 400. Mar 640.
        fig = figures("sales_profit.csv", "sales_series.json")["figures"]["trend"]
        self.assertEqual([p["period"] for p in fig["points"]],
                         ["2025-01", "2025-02", "2025-03"])
        self.assertEqual([p["value"] for p in fig["points"]], [350, 400, 640])


class Grain(unittest.TestCase):
    """two_years_partial.csv: monthly Jan 2023 - Mar 2025, so 2025 is partial.
    Sales are 10 a month in 2023, 15 in 2024, 20 in 2025 (Jan-Mar).
    Headcount is 10 (12 in Dec) in 2023, 20 (25 in Dec) in 2024, 40 in 2025."""

    def test_year_grain_uses_last_complete_year_against_the_one_before(self):
        # 2024: 12 * 15 = 180. 2023: 12 * 10 = 120. Change 60 = +50.0%.
        fig = figures("two_years_partial.csv", "year_grain.json")["figures"]["sales"]
        self.assertEqual(fig["period"], "2024")
        self.assertEqual(fig["value"], 180)
        self.assertEqual(fig["comparison"]["label"], "vs 2023")
        self.assertEqual(fig["comparison"]["value"], 120)
        self.assertEqual(fig["comparison"]["change_pct_display"], "+50.0%")

    def test_point_in_time_at_year_grain_is_the_last_month_not_a_sum(self):
        # 2024 headcount is its December value, 25 (not 11 * 20 + 25 = 245).
        # 2023 is 12.
        fig = figures("two_years_partial.csv", "year_grain.json")["figures"]["headcount"]
        self.assertEqual(fig["value"], 25)
        self.assertEqual(fig["comparison"]["value"], 12)

    def test_quarter_grain_series(self):
        # 2023 quarters: 3 * 10 = 30. 2024 quarters: 3 * 15 = 45.
        # 2025-Q1 (Jan-Mar, complete): 3 * 20 = 60.
        fig = figures("two_years_partial.csv", "quarter_series.json")["figures"]["trend"]
        self.assertEqual(fig["points"][0]["period"], "2023-Q1")
        self.assertEqual(fig["points"][-1]["period_display"], "Q1 2025")
        self.assertEqual([p["value"] for p in fig["points"]],
                         [30, 30, 30, 30, 45, 45, 45, 45, 60])


class Refusals(unittest.TestCase):
    def test_summing_a_rate_is_refused_naming_the_column(self):
        result = run_script("orders_discount.csv", "discount_sum.json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Discount", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_unknown_operation_is_refused(self):
        result = run_script("sales_profit.csv", "unknown_op.json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("median", result.stderr)


class Repeatability(unittest.TestCase):
    def test_two_runs_give_identical_bytes(self):
        first = run_script("sales_profit.csv", "breakdown_limit3.json")
        second = run_script("sales_profit.csv", "breakdown_limit3.json")
        self.assertEqual(first.stdout, second.stdout)
        self.assertNotEqual(first.stdout, "")


if __name__ == "__main__":
    unittest.main()


class SafeForHtml(unittest.TestCase):
    """The figures are pasted into the page's <script> block, so the output
    must never hold a raw "<", ">" or "&", even when the data does."""

    def test_markup_in_data_is_escaped_but_reads_back_unchanged(self):
        result = run_script("markup_names.csv", "breakdown_markup.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        for character in "<>&":
            self.assertNotIn(character, result.stdout)
        names = [row["name"] for row in json.loads(result.stdout)["figures"]["by_segment"]["rows"]]
        self.assertIn("</script><b>Bold</b>", names)
        self.assertIn("Retail & Online", names)

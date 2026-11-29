"""Tests for profile_data.py. Each test runs the script the way a person would:
through its command line, on a small invented CSV from tests/fixtures/."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "dashboard-standard" / "scripts" / "profile_data.py"
FIXTURES = ROOT / "tests" / "fixtures"


def run_script(fixture, *extra_args):
    """Run the script on one fixture and return the finished process."""
    command = [sys.executable, str(SCRIPT), str(FIXTURES / fixture), *extra_args]
    return subprocess.run(command, capture_output=True, text=True)


def profile(fixture, *extra_args):
    """Run the script, expect success, and return the parsed JSON."""
    result = run_script(fixture, *extra_args)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def column(prof, name):
    """Find one column's entry by name."""
    for entry in prof["columns"]:
        if entry["name"] == name:
            return entry
    raise AssertionError("no column named " + name)


class ReadingTheKinds(unittest.TestCase):
    def test_discount_reads_as_rate_by_name(self):
        discount = column(profile("orders_discount.csv"), "Discount")
        self.assertEqual(discount["kind"], "rate")
        self.assertEqual(discount["decided_by"], "name")
        self.assertFalse(discount["unclear"])

    def test_headcount_reads_as_point_in_time_by_name(self):
        headcount = column(profile("headcount_monthly.csv"), "Headcount")
        self.assertEqual(headcount["kind"], "point-in-time")
        self.assertEqual(headcount["decided_by"], "name")

    def test_utilization_by_name_and_fill_by_value_range(self):
        prof = profile("utilization.csv")
        self.assertEqual(column(prof, "Utilization")["decided_by"], "name")
        fill = column(prof, "Fill")
        self.assertEqual(fill["kind"], "rate")
        self.assertEqual(fill["decided_by"], "value range")

    def test_amount_in_monthly_accounts_is_point_in_time_and_unclear(self):
        prof = profile("amount_monthly_accounts.csv")
        amount = column(prof, "Amount")
        self.assertEqual(amount["kind"], "point-in-time")
        self.assertEqual(amount["decided_by"], "row pattern (unclear)")
        self.assertTrue(amount["unclear"])
        self.assertIn("Account", amount["note"])
        self.assertEqual(prof["entity"]["column"], "Account")

    def test_amount_in_order_lines_is_flow_and_unclear(self):
        prof = profile("amount_order_lines.csv")
        amount = column(prof, "Amount")
        self.assertEqual(amount["kind"], "flow")
        self.assertEqual(amount["decided_by"], "row pattern (unclear)")
        self.assertTrue(amount["unclear"])
        self.assertIsNone(prof["entity"])

    def test_subscription_columns(self):
        prof = profile("subscriptions_small.csv")
        self.assertEqual(column(prof, "MRR")["kind"], "point-in-time")
        self.assertEqual(column(prof, "Seats")["kind"], "point-in-time")
        self.assertEqual(column(prof, "Status")["kind"], "category")
        self.assertEqual(column(prof, "Start Date")["kind"], "date")

    def test_ids_and_zip_codes_are_identifiers_never_measures(self):
        prof = profile("orders_discount.csv")
        for name in ("Order ID", "Customer ID", "ZIP"):
            entry = column(prof, name)
            self.assertEqual(entry["kind"], "identifier", name)
            self.assertEqual(entry["decided_by"], "name", name)
        # No name hint, but 5-digit codes with a leading zero ("06510").
        territory = column(prof, "Territory")
        self.assertEqual(territory["kind"], "identifier")
        self.assertEqual(territory["decided_by"], "value pattern")

    def test_money_with_symbols_and_commas_reads_as_a_number(self):
        sales = column(profile("orders_discount.csv"), "Sales")
        self.assertEqual(sales["kind"], "flow")


class Overrides(unittest.TestCase):
    def test_override_is_applied_and_marked(self):
        prof = profile("amount_order_lines.csv", "--treat", "Amount=point-in-time")
        amount = column(prof, "Amount")
        self.assertEqual(amount["kind"], "point-in-time")
        self.assertEqual(amount["decided_by"], "override")
        self.assertFalse(amount["unclear"])

    def test_override_naming_a_missing_column_is_an_error(self):
        result = run_script("amount_order_lines.csv", "--treat", "Nope=flow")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Nope", result.stderr)


class RepeatabilityAndFiles(unittest.TestCase):
    def test_two_runs_are_byte_identical(self):
        first = run_script("orders_discount.csv").stdout
        second = run_script("orders_discount.csv").stdout
        self.assertEqual(first, second)
        self.assertTrue(first)

    def test_bom_and_trailing_blank_rows(self):
        prof = profile("bom_trailing_blanks.csv")
        names = [entry["name"] for entry in prof["columns"]]
        self.assertEqual(names, ["Month", "Region", "Sales"])
        self.assertEqual(prof["rows"], 4)

    def test_empty_file_gives_plain_error(self):
        result = run_script("empty.csv")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertNotIn("Traceback", result.stderr)

    def test_header_only_file_gives_plain_error(self):
        result = run_script("header_only.csv")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertNotIn("Traceback", result.stderr)


class DatesAndComparisons(unittest.TestCase):
    def test_monthly_file_grain_and_periods(self):
        date = profile("headcount_monthly.csv")["date"]
        self.assertEqual(date["column"], "Month")
        self.assertEqual(date["grain"], "month")
        self.assertEqual(date["latest_complete_period"], "2025-04")
        self.assertEqual(date["prior_period"], "2025-03")

    def test_plan_or_target_column_is_an_available_comparison(self):
        comparisons = profile("plan_target.csv")["comparisons"]
        types = [item["type"] for item in comparisons["available"]]
        self.assertIn("prior period", types)
        self.assertIn("plan or target", types)
        plan = [i for i in comparisons["available"] if i["type"] == "plan or target"]
        self.assertEqual(plan[0]["column"], "Target")

    def test_one_period_and_no_plan_has_no_comparison(self):
        comparisons = profile("one_period_no_plan.csv")["comparisons"]
        self.assertEqual(comparisons["available"], [])
        self.assertEqual(comparisons["summary"], "no comparison available")
        self.assertTrue(comparisons["reason"])

    def test_month_whose_final_day_has_no_rows_is_complete(self):
        # Last row is March 27; March has 31 days, so it reaches the final 7.
        date = profile("month_end_gap.csv")["date"]
        self.assertEqual(date["grain"], "day")
        self.assertEqual(date["latest_complete_period"], "2025-03")
        self.assertEqual(date["prior_period"], "2025-02")

    def test_partial_month_is_not_complete(self):
        # Last row is February 10, so February is still in progress.
        prof = profile("partial_month.csv")
        self.assertEqual(prof["date"]["latest_complete_period"], "2025-01")
        self.assertIsNone(prof["date"]["prior_period"])
        self.assertEqual(prof["comparisons"]["summary"], "no comparison available")


if __name__ == "__main__":
    unittest.main()

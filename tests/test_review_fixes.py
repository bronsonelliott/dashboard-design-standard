"""Tests for fixes found in code review. Each test writes a tiny invented CSV
(and spec) to a temporary folder and runs the scripts the way a person would."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "dashboard-standard" / "scripts"


def run(script, csv_text, spec=None):
    """Write the CSV (and spec) to a temp folder, run one script, return the process."""
    with tempfile.TemporaryDirectory() as folder:
        csv_path = Path(folder) / "data.csv"
        csv_path.write_text(csv_text, encoding="utf-8")
        command = [sys.executable, str(SCRIPTS / script), str(csv_path)]
        if spec is not None:
            spec_path = Path(folder) / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            command.append(str(spec_path))
        return subprocess.run(command, capture_output=True, text=True)


def profile(csv_text):
    result = run("profile_data.py", csv_text)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def figures(csv_text, spec):
    result = run("compute_figures.py", csv_text, spec)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


class SnapshotMeasures(unittest.TestCase):
    def test_daily_inventory_uses_only_the_latest_snapshot(self):
        # Jan 31: A=5 + B=1 = 6. Adding all six rows would wrongly give 18.
        text = ("Date,SKU,Inventory\n"
                "2025-01-29,A,5\n2025-01-29,B,1\n"
                "2025-01-30,A,5\n2025-01-30,B,1\n"
                "2025-01-31,A,5\n2025-01-31,B,1\n")
        spec = {"figures": [{"id": "inv", "op": "headline", "measure": "Inventory"}]}
        fig = figures(text, spec)["figures"]["inv"]
        self.assertEqual(fig["value"], 6)
        self.assertEqual(fig["scope"], "snapshot on 31 Jan 2025")


class MonthGrain(unittest.TestCase):
    def test_month_start_dates_with_a_gap_are_monthly(self):
        date = profile("Month,Region,Revenue\n2025-01-01,East,10\n2025-03-01,East,20\n")["date"]
        self.assertEqual(date["grain"], "month")
        self.assertEqual(date["latest_complete_period"], "2025-03")
        self.assertEqual(date["prior_period"], "2025-01")

    def test_single_month_start_date_is_complete(self):
        text = "Month,Region,Revenue\n2025-03-01,East,10\n2025-03-01,West,20\n"
        date = profile(text)["date"]
        self.assertEqual(date["grain"], "month")
        self.assertEqual(date["latest_complete_period"], "2025-03")
        spec = {"figures": [{"id": "r", "op": "headline", "measure": "Revenue"}]}
        self.assertEqual(figures(text, spec)["figures"]["r"]["value"], 30)

    def test_month_end_dates_are_monthly(self):
        text = "Month,Revenue\n2025-01-31,10\n2025-03-31,20\n"
        self.assertEqual(profile(text)["date"]["grain"], "month")


class PartialFirstPeriod(unittest.TestCase):
    TEXT = ("Date,Sales\n2025-01-15,10\n2025-01-31,20\n"
            "2025-02-10,30\n2025-02-28,40\n")

    def test_profile_drops_a_partial_first_period(self):
        date = profile(self.TEXT)["date"]
        self.assertEqual(date["latest_complete_period"], "2025-02")
        self.assertIsNone(date["prior_period"])

    def test_figures_show_no_valid_comparison(self):
        spec = {"figures": [{"id": "s", "op": "headline", "measure": "Sales"}]}
        fig = figures(self.TEXT, spec)["figures"]["s"]
        self.assertEqual(fig["value"], 70)
        self.assertIsNone(fig["comparison"].get("value"))


class MixedPercentCells(unittest.TestCase):
    def test_only_cells_with_a_percent_sign_are_divided(self):
        text = "Month,Region,Win Rate\n2025-01-01,A,12%\n2025-01-01,B,0.12\n2025-01-01,C,15%\n"
        spec = {"figures": [{"id": "w", "op": "headline", "measure": "Win Rate"}]}
        fig = figures(text, spec)["figures"]["w"]
        self.assertAlmostEqual(fig["value"], 0.13, places=6)


class TwoDigitYears(unittest.TestCase):
    def test_short_year_dates_read_as_dates(self):
        text = "Day,Sales\n1/5/25,10\n2/5/25,20\n3/5/25,30\n"
        prof = profile(text)
        self.assertEqual(prof["date"]["column"], "Day")
        self.assertEqual(prof["date"]["grain"], "month")


class BreakdownGuards(unittest.TestCase):
    TEXT = "Month,Product,Profit\n2025-01-01,A,100\n2025-01-01,B,-30\n"

    def test_no_shares_when_a_value_is_negative(self):
        spec = {"figures": [{"id": "b", "op": "breakdown", "measure": "Profit",
                             "by": "Product"}]}
        rows = figures(self.TEXT, spec)["figures"]["b"]["rows"]
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("share", row)

    def test_boolean_limit_is_refused(self):
        spec = {"figures": [{"id": "b", "op": "breakdown", "measure": "Profit",
                             "by": "Product", "limit": True}]}
        result = run("compute_figures.py", self.TEXT, spec)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("limit", result.stderr)


if __name__ == "__main__":
    unittest.main()

"""Tests for suggest_layout.py, run the way a person would: through its command line."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "dashboard-standard" / "scripts"
SUGGEST = SCRIPTS / "suggest_layout.py"
COMPUTE = SCRIPTS / "compute_figures.py"
FIXTURES = ROOT / "tests" / "fixtures"


def run_suggest(csv_path, *extra, folder):
    """Run the script, writing spec.json and layout.json into folder. Returns the process."""
    return subprocess.run(
        [sys.executable, str(SUGGEST), str(csv_path), *extra,
         "--spec-out", str(Path(folder) / "spec.json"),
         "--layout-out", str(Path(folder) / "layout.json")],
        capture_output=True, text=True)


def suggest(csv_path, *extra):
    """Return (spec, layout) for a CSV, failing the test if the script fails."""
    with tempfile.TemporaryDirectory() as folder:
        done = run_suggest(csv_path, *extra, folder=folder)
        assert done.returncode == 0, done.stdout + done.stderr
        return (json.loads((Path(folder) / "spec.json").read_text()),
                json.loads((Path(folder) / "layout.json").read_text()))


def panel_pairs(layout):
    return [(p["figure"], p["chart"], p["role"]) for p in layout["panels"]]


class SalesLayoutTests(unittest.TestCase):
    def setUp(self):
        self.spec, self.layout = suggest(FIXTURES / "sales_rich.csv", "--grain", "year")

    def test_kpis_are_sales_profit_margin_orders(self):
        self.assertEqual(self.layout["kpis"], ["sales", "profit", "margin", "orders"])

    def test_trend_is_bars_for_three_years(self):
        self.assertEqual(panel_pairs(self.layout)[0], ("trend", "bars", "trend"))

    def test_breakdowns_follow_name_priority(self):
        self.assertEqual(panel_pairs(self.layout)[1:],
                         [("by_product", "bars", "breakdown"),
                          ("by_segment", "bars", "breakdown")])

    def test_every_figure_has_the_same_grain(self):
        self.assertEqual({f["grain"] for f in self.spec["figures"]}, {"year"})

    def test_every_layout_figure_is_in_the_spec(self):
        ids = {f["id"] for f in self.spec["figures"]}
        for figure in self.layout["kpis"] + [p["figure"] for p in self.layout["panels"]]:
            self.assertIn(figure, ids)

    def test_spec_runs_through_compute_figures(self):
        with tempfile.TemporaryDirectory() as folder:
            spec_path = Path(folder) / "spec.json"
            spec_path.write_text(json.dumps(self.spec))
            done = subprocess.run([sys.executable, str(COMPUTE),
                                   str(FIXTURES / "sales_rich.csv"), str(spec_path)],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("by_product", json.loads(done.stdout)["figures"])

    def test_two_runs_give_identical_bytes(self):
        outputs = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as folder:
                run_suggest(FIXTURES / "sales_rich.csv", "--grain", "year", folder=folder)
                outputs.append(((Path(folder) / "spec.json").read_bytes(),
                                (Path(folder) / "layout.json").read_bytes()))
        self.assertEqual(outputs[0], outputs[1])


class OtherShapesTests(unittest.TestCase):
    def test_monthly_with_many_periods_draws_a_line(self):
        _, layout = suggest(FIXTURES / "sales_rich.csv", "--grain", "month")
        self.assertEqual(panel_pairs(layout)[0], ("trend", "line", "trend"))

    def test_grain_defaults_to_the_profile_grain(self):
        spec, _ = suggest(FIXTURES / "sales_rich.csv")
        self.assertEqual({f["grain"] for f in spec["figures"]}, {"month"})

    def test_point_in_time_without_entity_has_no_trend(self):
        _, layout = suggest(FIXTURES / "subscriptions_small.csv")
        self.assertEqual(layout["kpis"], ["mrr", "seats"])  # money-like first
        self.assertNotIn("trend", [p["role"] for p in layout["panels"]])

    def test_no_trend_means_three_breakdowns_by_priority(self):
        _, layout = suggest(FIXTURES / "subscriptions_plans.csv")
        self.assertEqual(layout["kpis"], ["mrr", "seats"])  # money-like first
        # Plan is on the priority list, Billing Type matches "type"; Status is never used.
        self.assertEqual([p["figure"] for p in layout["panels"]],
                         ["by_plan", "by_billing_type"])

    def test_file_without_a_date_column_has_no_trend(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "nodate.csv"
            path.write_text("Region,Product,Sales\nEast,A,10\nWest,B,20\nEast,B,30\n")
            spec, layout = suggest(path)
        self.assertEqual(layout["kpis"], ["sales"])
        self.assertEqual([p["figure"] for p in layout["panels"]],
                         ["by_product", "by_region"])
        self.assertTrue(all("grain" not in f for f in spec["figures"]))

    def test_treat_correction_changes_the_kpis(self):
        _, layout = suggest(FIXTURES / "sales_rich.csv", "--grain", "year",
                            "--treat", "Profit=rate")
        self.assertNotIn("margin", layout["kpis"])  # profit is no longer a flow


if __name__ == "__main__":
    unittest.main()


class ColumnNameTests(unittest.TestCase):
    def test_product_name_and_customer_segment_are_breakdowns(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "names.csv"
            path.write_text("Product Name,Customer Segment,Order Type,Sales\n"
                            "Alpha,SMB,Online,10\nBeta,Enterprise,Phone,20\n"
                            "Alpha,Enterprise,Online,30\nBeta,SMB,Phone,40\n")
            _, layout = suggest(path)
        figures = [p["figure"] for p in layout["panels"]]
        self.assertIn("by_product_name", figures)
        self.assertIn("by_customer_segment", figures)

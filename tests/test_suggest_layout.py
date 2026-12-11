"""Tests for suggest_layout.py, run the way a person would: through its command line.

The picker uses the name rules that won the layout test. These tests
check its choices on small invented files, the files it writes, and the one
promise that matters most: the picker and compute_figures.py read every column
the same way, so a level the layout shows as its latest value is never added up.
"""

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
PROFILE = SCRIPTS / "profile_data.py"
FIXTURES = ROOT / "tests" / "fixtures"


def run_suggest(csv_path, *extra, folder):
    """Run the script, writing spec.json, layout.json and picks.json into folder."""
    return subprocess.run(
        [sys.executable, str(SUGGEST), str(csv_path), *extra,
         "--spec-out", str(Path(folder) / "spec.json"),
         "--layout-out", str(Path(folder) / "layout.json"),
         "--picks-out", str(Path(folder) / "picks.json")],
        capture_output=True, text=True)


def suggest(csv_path, *extra):
    """Return (spec, layout) for a CSV, failing the test if the script fails."""
    spec, layout, _ = suggest_all(csv_path, *extra)
    return spec, layout


def suggest_all(csv_path, *extra):
    """Return (spec, layout, picks) for a CSV."""
    with tempfile.TemporaryDirectory() as folder:
        done = run_suggest(csv_path, *extra, folder=folder)
        assert done.returncode == 0, done.stdout + done.stderr
        return tuple(json.loads((Path(folder) / name).read_text())
                     for name in ("spec.json", "layout.json", "picks.json"))


def write_csv(folder, text, name="data.csv"):
    path = Path(folder) / name
    path.write_text(text, encoding="utf-8")
    return path


def figures_for(csv_path, spec):
    with tempfile.TemporaryDirectory() as folder:
        spec_path = Path(folder) / "spec.json"
        spec_path.write_text(json.dumps(spec))
        done = subprocess.run([sys.executable, str(COMPUTE), str(csv_path), str(spec_path)],
                              capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)["figures"]


def panel_pairs(layout):
    return [(p["figure"], p["chart"], p["role"]) for p in layout["panels"]]


class SalesLayoutTests(unittest.TestCase):
    def setUp(self):
        self.spec, self.layout = suggest(FIXTURES / "sales_rich.csv", "--grain", "year")

    def test_kpis_are_sales_profit_margin_orders(self):
        self.assertEqual(self.layout["kpis"], ["sales", "profit", "margin", "orders"])

    def test_two_year_trend_is_drawn_as_bars_and_says_so(self):
        trend = self.layout["panels"][0]
        self.assertEqual((trend["figure"], trend["chart"], trend["picked"]),
                         ("trend", "bars", "line"))
        self.assertIn("few periods", trend["fallback"])

    def test_breakdown_by_region_then_a_histogram_of_order_lines(self):
        # Region leads the picker's dimension order; one row per order line
        # makes the data a transaction file, so it shows the spread of sizes.
        self.assertEqual(panel_pairs(self.layout)[1:],
                         [("by_region", "bars", "breakdown"),
                          ("spread_of_sales", "histogram", "distribution")])

    def test_every_figure_has_the_same_grain(self):
        self.assertEqual({f["grain"] for f in self.spec["figures"]}, {"year"})

    def test_every_layout_figure_is_in_the_spec(self):
        ids = {f["id"] for f in self.spec["figures"]}
        for figure in self.layout["kpis"] + [p["figure"] for p in self.layout["panels"]]:
            self.assertIn(figure, ids)

    def test_spec_runs_through_compute_figures(self):
        figures = figures_for(FIXTURES / "sales_rich.csv", self.spec)
        self.assertIn("by_region", figures)
        self.assertEqual(figures["margin"]["label"], "Margin")

    def test_two_runs_give_identical_bytes(self):
        outputs = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as folder:
                run_suggest(FIXTURES / "sales_rich.csv", "--grain", "year", folder=folder)
                outputs.append(tuple((Path(folder) / name).read_bytes()
                                     for name in ("spec.json", "layout.json", "picks.json")))
        self.assertEqual(outputs[0], outputs[1])


class PicksFileTests(unittest.TestCase):
    def test_out_writes_only_the_picks_in_the_test_format(self):
        # The layout test's scorer runs: suggest_layout.py file.csv --out picks.json
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "picks.json"
            done = subprocess.run([sys.executable, str(SUGGEST),
                                   str(FIXTURES / "sales_rich.csv"), "--out", str(out)],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            picks = json.loads(out.read_text())
        self.assertEqual(sorted(picks), ["kpis", "notes", "panels"])
        self.assertEqual(picks["kpis"][0], {"op": "sum", "column": "Sales",
                                            "compare": "prior_period"})

    def test_spec_out_needs_layout_out(self):
        done = subprocess.run([sys.executable, str(SUGGEST), str(FIXTURES / "sales_rich.csv"),
                               "--spec-out", "x.json"], capture_output=True, text=True)
        self.assertNotEqual(done.returncode, 0)


class OtherShapesTests(unittest.TestCase):
    def test_monthly_with_many_periods_draws_a_line(self):
        _, layout = suggest(FIXTURES / "sales_rich.csv", "--grain", "month")
        self.assertEqual(panel_pairs(layout)[0], ("trend", "line", "trend"))

    def test_grain_defaults_to_the_profile_grain(self):
        spec, _ = suggest(FIXTURES / "sales_rich.csv")
        self.assertEqual({f["grain"] for f in spec["figures"]}, {"month"})

    def test_point_in_time_without_entity_has_no_trend(self):
        _, layout = suggest(FIXTURES / "subscriptions_small.csv")
        self.assertEqual(layout["kpis"][0], "mrr")
        self.assertNotIn("trend", [p["role"] for p in layout["panels"]])

    def test_file_without_a_date_column_has_no_trend(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write_csv(folder, "Region,Product,Sales\nEast,A,10\nWest,B,20\nEast,B,30\n")
            spec, layout = suggest(path)
        self.assertEqual(layout["kpis"], ["sales", "records", "region_count", "product_count"])
        self.assertEqual([p["figure"] for p in layout["panels"]],
                         ["by_region", "region_by_product"])
        self.assertTrue(all("grain" not in f for f in spec["figures"]))

    def test_treat_correction_changes_the_kpis(self):
        _, layout = suggest(FIXTURES / "sales_rich.csv", "--grain", "year",
                            "--treat", "Profit=rate")
        self.assertNotIn("margin", layout["kpis"])  # profit is no longer a flow

    def test_a_repeating_name_column_is_a_breakdown(self):
        # "Product Name" repeats across rows, so it is a category and a good split.
        with tempfile.TemporaryDirectory() as folder:
            path = write_csv(folder, "Product Name,Customer Segment,Order Type,Sales\n"
                                     "Alpha,SMB,Online,10\nBeta,Enterprise,Phone,20\n"
                                     "Alpha,Enterprise,Online,30\nBeta,SMB,Phone,40\n")
            _, layout = suggest(path)
        figures = [p["figure"] for p in layout["panels"]]
        self.assertIn("by_product_name", figures)

    def test_a_name_unique_to_each_row_or_a_contact_is_never_a_breakdown(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write_csv(folder, "Customer Name,Contact Name,Region,Sales\n"
                                     "Ann Lee,Bo,East,10\nCal Ray,Bo,West,20\n"
                                     "Dee Fox,Al,East,30\nEd Moss,Al,West,40\n")
            _, layout = suggest(path)
        figures = [p["figure"] for p in layout["panels"]]
        self.assertIn("by_region", figures)
        self.assertFalse([f for f in figures if "customer_name" in f or "contact_name" in f],
                         figures)


class StatementTests(unittest.TestCase):
    TEXT = ("Line,Account,Row Type,Actual,Budget\n"
            "1,Product Sales,Detail,100,90\n2,Service Sales,Detail,50,60\n"
            "3,Net Sales,Total,150,150\n4,Cost of Sales,Detail,-60,-55\n"
            "5,Gross Profit,Total,90,95\n6,Operating Expenses,Detail,-40,-45\n"
            "7,Net Income,Total,50,50\n")

    def test_statement_reads_single_rows_and_never_adds_them_up(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write_csv(folder, self.TEXT)
            spec, layout = suggest(path)
            figures = figures_for(path, spec)
        self.assertEqual(layout["kpis"], ["net_sales", "gross_profit", "net_income",
                                          "operating_expenses"])
        self.assertEqual(figures["net_sales"]["value"], 150)  # the Net Sales row, not a sum
        self.assertEqual(figures["net_sales"]["comparison"]["value"], 150)  # its Budget
        self.assertEqual([p["chart"] for p in layout["panels"]],
                         ["statement_table", "deviation_bars", "bars"])
        table = figures[layout["panels"][0]["figure"]]
        self.assertEqual(table["op"], "rows")
        self.assertTrue(table["rows"][2]["total_line"])
        for figure in spec["figures"]:
            self.assertIn(figure["op"], ("row", "rows"))


class SameReadingTests(unittest.TestCase):
    """The picker and the math never disagree about a column."""

    def assert_same_reading(self, csv_path):
        _, _, picks = suggest_all(csv_path)
        done = subprocess.run([sys.executable, str(PROFILE), str(csv_path)],
                              capture_output=True, text=True)
        kinds = {c["name"]: c["kind"] for c in json.loads(done.stdout)["columns"]}
        measures = list(picks["kpis"]) + [p["measure"] for p in picks["panels"]
                                          if isinstance(p.get("measure"), dict)]
        for m in measures:
            if m["op"] == "latest":
                self.assertEqual(kinds[m["column"]], "point-in-time", (csv_path.name, m))
            if m["op"] == "sum":
                self.assertNotIn(kinds[m["column"]], ("point-in-time", "rate"),
                                 (csv_path.name, m))

    def test_every_fixture(self):
        for path in sorted(FIXTURES.glob("*.csv")):
            if path.name in ("empty.csv", "header_only.csv"):
                continue
            with self.subTest(path.name):
                self.assert_same_reading(path)

    def test_weekly_stock_is_the_last_week_not_the_month(self):
        # On Hand is a level. Item A holds 1, 2, ... 9 units over nine Saturdays
        # from 1 Nov 2025; item B always holds 2. December is the 27 Dec
        # reading (9 + 2 = 11), not every December week added up (38). The
        # skill's first profiler read "Units On Hand" as a flow.
        from datetime import date, timedelta
        rows = ["Week Ending,Item,Units In,Units On Hand"]
        for k in range(9):
            day = (date(2025, 11, 1) + timedelta(days=7 * k)).isoformat()
            rows += ["%s,A,1,%d" % (day, k + 1), "%s,B,1,2" % day]
        with tempfile.TemporaryDirectory() as folder:
            path = write_csv(folder, "\n".join(rows) + "\n")
            self.assert_same_reading(path)
            spec, layout = suggest(path)
            figures = figures_for(path, spec)
        on_hand = figures[layout["kpis"][0]]
        self.assertEqual(on_hand["measure"], "Units On Hand")
        self.assertEqual(on_hand["value"], 11)
        self.assertEqual(on_hand["scope"], "snapshot on 27 Dec 2025")
        self.assertEqual(on_hand["comparison"]["value"], 7)  # the 29 Nov reading


if __name__ == "__main__":
    unittest.main()

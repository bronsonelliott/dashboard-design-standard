"""Tests for the figure kinds compute_figures.py gained with the name-rules
picker: single rows, statement rows, plans on breakdowns and trends,
ratios by category, small multiples, stacked bars, distributions, scatter
pairs, prior-year comparisons, day and week trends, and the guard that a
point-in-time level is never added up. Each test writes a tiny invented CSV."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPUTE = ROOT / "skills" / "dashboard-standard" / "scripts" / "compute_figures.py"


def run(csv_text, *figures):
    with tempfile.TemporaryDirectory() as folder:
        csv_path = Path(folder) / "data.csv"
        csv_path.write_text(csv_text, encoding="utf-8")
        spec_path = Path(folder) / "spec.json"
        spec_path.write_text(json.dumps({"figures": list(figures)}))
        return subprocess.run([sys.executable, str(COMPUTE), str(csv_path), str(spec_path)],
                              capture_output=True, text=True)


def compute(csv_text, *figures):
    done = run(csv_text, *figures)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["figures"]


def refused(test, csv_text, figure, words):
    done = run(csv_text, figure)
    test.assertNotEqual(done.returncode, 0)
    test.assertIn(words, done.stderr)


SALES = ("Month,Region,Product,Sales,Quota,Calls,Orders\n"
         "2025-01-01,East,A,100,90,50,10\n2025-01-01,West,B,80,100,40,12\n"
         "2025-02-01,East,A,120,100,60,15\n2025-02-01,West,B,90,100,30,6\n"
         "2025-02-01,West,A,10,20,10,1\n")
HEADCOUNT = "".join(["Month,Team,Headcount\n"] + [
    "%d-%02d-01,%s,%d\n" % (year, month, team, base + month)
    for year in (2024, 2025) for month in range(1, 13)
    for team, base in (("Ops", 10 if year == 2024 else 20), ("Sales", 5))])
STATEMENT = ("Account,Row Type,Actual,Budget\nSales,Detail,100,90\nCosts,Detail,-60,-50\n"
             "Net Income,Total,40,40\n")


class KeyFigures(unittest.TestCase):
    def test_row_reads_one_line_and_compares_with_its_plan(self):
        fig = compute(STATEMENT, {"id": "ni", "op": "row", "measure": "Actual",
                                  "where": {"Account": "Net Income"}, "plan": "Budget"})["ni"]
        self.assertEqual(fig["value"], 40)
        self.assertEqual(fig["comparison"]["value"], 40)
        self.assertIn("never added up", fig["aggregation"])

    def test_row_matching_nothing_is_refused(self):
        refused(self, STATEMENT, {"id": "x", "op": "row", "measure": "Actual",
                                  "where": {"Account": "Gross Profit"}}, "no row where")

    def test_ratio_against_plan_is_attainment(self):
        fig = compute(SALES, {"id": "att", "op": "ratio", "numerator": "Sales",
                              "denominator": "Quota", "label": "Attainment"})["att"]
        self.assertAlmostEqual(fig["value"], 220 / 220)  # Feb: 120+90+10 over 100+100+20
        self.assertEqual(fig["label"], "Attainment")

    def test_prior_year_comparison(self):
        fig = compute(HEADCOUNT, {"id": "hc", "op": "headline", "measure": "Headcount",
                                  "compare": "prior_year"})["hc"]
        self.assertEqual(fig["value"], 32 + 17)          # Dec 2025: Ops 32, Sales 17
        self.assertEqual(fig["comparison"]["label"], "vs Dec 2024")
        self.assertEqual(fig["comparison"]["value"], 22 + 17)

    def test_average_per_row_of_a_flow(self):
        fig = compute(SALES, {"id": "avg", "op": "headline", "measure": "Sales",
                              "aggregate": "average"})["avg"]
        self.assertAlmostEqual(fig["value"], 220 / 3, places=5)


class NeverAddUpALevel(unittest.TestCase):
    def test_sum_of_a_point_in_time_measure_is_refused(self):
        refused(self, HEADCOUNT, {"id": "hc", "op": "headline", "measure": "Headcount",
                                  "aggregate": "sum"}, "never added up")

    def test_latest_of_a_flow_is_refused(self):
        refused(self, SALES, {"id": "s", "op": "headline", "measure": "Sales",
                              "aggregate": "latest"}, "is for a point-in-time measure")


class Panels(unittest.TestCase):
    def test_breakdown_with_plan_carries_variance(self):
        fig = compute(SALES, {"id": "dev", "op": "breakdown", "measure": "Sales",
                              "by": "Region", "plan": "Quota"})["dev"]
        east = fig["rows"][0]
        self.assertEqual((east["name"], east["value"], east["plan"], east["variance"]),
                         ("East", 120, 100, 20))

    def test_breakdown_of_a_ratio(self):
        fig = compute(SALES, {"id": "conv", "op": "breakdown", "by": "Region",
                              "numerator": "Orders", "denominator": "Calls"})["conv"]
        self.assertEqual(fig["kind"], "rate")
        values = {r["name"]: r["value"] for r in fig["rows"]}
        self.assertAlmostEqual(values["West"], 7 / 40)
        self.assertNotIn("share", fig["rows"][0])

    def test_series_with_plan(self):
        fig = compute(SALES, {"id": "t", "op": "series", "measure": "Sales",
                              "plan": "Quota"})["t"]
        self.assertEqual([(p["value"], p["plan"]) for p in fig["points"]],
                         [(180, 190), (220, 220)])

    def test_series_by_category_shares_periods(self):
        fig = compute(HEADCOUNT, {"id": "m", "op": "series_by", "measure": "Headcount",
                                  "by": "Team"})["m"]
        self.assertEqual([s["name"] for s in fig["series"]], ["Ops", "Sales"])
        self.assertEqual(len(fig["series"][0]["points"]), 24)
        self.assertEqual(fig["series"][0]["points"][-1]["value"], 32)

    def test_crosstab_parts_add_up_to_each_bar(self):
        fig = compute(SALES, {"id": "x", "op": "crosstab", "measure": "Sales",
                              "by": "Region", "stack_by": "Product"})["x"]
        for row in fig["rows"]:
            self.assertEqual(sum(p["value"] for p in row["parts"]), row["value"])
        self.assertEqual(fig["stacks"], ["A", "B"])

    def test_crosstab_checks_how_the_measure_combines(self):
        refused(self, SALES, {"id": "x", "op": "crosstab", "by": "Region",
                              "stack_by": "Product", "measure": "Sales",
                              "aggregate": "latest"}, "point-in-time")

    def test_rows_mark_total_lines_and_keep_file_order(self):
        fig = compute(STATEMENT, {"id": "s", "op": "rows", "measure": "Actual",
                                  "by": "Account", "plan": "Budget",
                                  "type_column": "Row Type"})["s"]
        self.assertEqual([r["name"] for r in fig["rows"]], ["Sales", "Costs", "Net Income"])
        self.assertTrue(fig["rows"][2]["total_line"])
        self.assertEqual(fig["rows"][1]["variance_display"], "-10")

    def test_distribution_bins_count_every_row(self):
        text = "Order,Total\n" + "".join("O%d,%d\n" % (i, i) for i in range(1, 101))
        fig = compute(text, {"id": "h", "op": "distribution", "measure": "Total"})["h"]
        self.assertEqual(sum(b["count"] for b in fig["bins"]), 100)
        self.assertEqual(fig["summary"]["median"]["value"], 50.5)

    def test_distribution_by_category_gives_one_box_each(self):
        fig = compute(SALES, {"id": "b", "op": "distribution", "measure": "Sales",
                              "by": "Region"})["b"]
        self.assertEqual([g["name"] for g in fig["groups"]], ["East", "West"])
        self.assertEqual(fig["groups"][0]["max"]["value"], 120)

    def test_pairs_thin_evenly_and_keep_the_full_correlation(self):
        text = "Customer,Income,Spend\n" + "".join(
            "C%d,%d,%d\n" % (i, i * 10, i * 2) for i in range(1000))
        fig = compute(text, {"id": "p", "op": "pairs", "x": "Income", "y": "Spend"})["p"]
        self.assertEqual((fig["count"], fig["shown"]), (1000, 400))
        self.assertEqual(fig["correlation"]["display"], "1.00")


class FinerGrains(unittest.TestCase):
    def test_day_and_week_trends_for_daily_data(self):
        text = "Date,Calls\n" + "".join(
            "2025-06-%02d,%d\n" % (d, d) for d in range(1, 31))
        days = compute(text, {"id": "d", "op": "series", "measure": "Calls",
                              "grain": "day"})["d"]
        self.assertEqual(len(days["points"]), 30)
        self.assertEqual(days["points"][0]["period_display"], "1 Jun 2025")
        weeks = compute(text, {"id": "w", "op": "series", "measure": "Calls",
                               "grain": "week"})["w"]
        # 1 Jun 2025 is a Sunday, so its week is partial and left out; 30 Jun is a Monday.
        self.assertEqual(weeks["points"][0]["period_display"], "W23 2025")
        self.assertEqual(weeks["points"][0]["value"], sum(range(2, 9)))

    def test_week_grain_on_monthly_data_is_refused(self):
        refused(self, SALES, {"id": "w", "op": "series", "measure": "Sales", "grain": "week"},
                "cannot be shown by week")


if __name__ == "__main__":
    unittest.main()

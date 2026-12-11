"""Tests for check_page.py --layout: the page must use exactly the layout's slots."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "skills" / "dashboard-standard" / "scripts" / "check_page.py"
PAGES = ROOT / "tests" / "fixtures" / "pages"

PASSING_PAGE = (PAGES / "passing.html").read_text()
FIGURES_TEXT = (PAGES / "figures.json").read_text()


def check_layout(page_text, layout):
    """Run the checker with --layout and return the process."""
    with tempfile.TemporaryDirectory() as folder:
        page, figures, layout_path = (Path(folder) / n for n in ("page.html", "figures.json", "layout.json"))
        page.write_text(page_text)
        figures.write_text(FIGURES_TEXT)
        layout_path.write_text(json.dumps(layout))
        return subprocess.run([sys.executable, str(CHECKER), str(page), str(figures),
                               "--layout", str(layout_path)], capture_output=True, text=True)


def layout_line(done):
    return [line for line in done.stdout.splitlines() if " layout" in line]


# The passing page already holds these slots; each test changes one of them.
LAYOUT = {"kpis": ["sales", "margin"],
          "panels": [{"figure": "trend", "chart": "line", "role": "trend"},
                     {"figure": "by_segment", "chart": "bars", "role": "breakdown"}]}
MARGIN_SLOT = '<div class="kpi" data-kpi="margin"></div>'
TREND_SLOT = '<div data-chart="line" data-figure="trend"></div>'
SEGMENT_SLOT = '<div data-chart="bars" data-figure="by_segment"></div>'


def page_with(old, new):
    """The passing page with one slot replaced (the slot must really be there)."""
    assert old in PASSING_PAGE, old
    return PASSING_PAGE.replace(old, new, 1)


class LayoutCheckTests(unittest.TestCase):
    def test_matching_page_passes_the_layout_check(self):
        line = layout_line(check_layout(PASSING_PAGE, LAYOUT))
        self.assertEqual(len(line), 1)
        self.assertTrue(line[0].startswith("PASS"), line)

    def test_missing_kpi_slot_fails_and_names_it(self):
        done = check_layout(page_with(MARGIN_SLOT, ""), LAYOUT)
        self.assertNotEqual(done.returncode, 0)
        self.assertRegex(layout_line(done)[0], r"^FAIL.*margin")

    def test_missing_panel_fails_and_names_it(self):
        self.assertRegex(layout_line(check_layout(page_with(SEGMENT_SLOT, ""), LAYOUT))[0], r"^FAIL.*by_segment")

    def test_wrong_chart_type_fails(self):
        slots = TREND_SLOT.replace('"line"', '"bars"')
        line = layout_line(check_layout(page_with(TREND_SLOT, slots), LAYOUT))[0]
        self.assertRegex(line, r"^FAIL.*trend.*line")

    def test_extra_panel_fails(self):
        slots = SEGMENT_SLOT + '<div data-chart="bars" data-figure="by_region"></div>'
        self.assertRegex(layout_line(check_layout(page_with(SEGMENT_SLOT, slots), LAYOUT))[0], r"^FAIL.*by_region")

    def test_slots_inside_html_comments_do_not_count(self):
        slots = "<!-- %s -->" % MARGIN_SLOT
        self.assertRegex(layout_line(check_layout(page_with(MARGIN_SLOT, slots), LAYOUT))[0], r"^FAIL.*margin")

    def test_without_layout_option_nothing_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            page, figures = Path(folder) / "page.html", Path(folder) / "figures.json"
            page.write_text(PASSING_PAGE)
            figures.write_text(FIGURES_TEXT)
            done = subprocess.run([sys.executable, str(CHECKER), str(page), str(figures)],
                                  capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(layout_line(done), [])


if __name__ == "__main__":
    unittest.main()


class LayoutAgainstFiguresTests(unittest.TestCase):
    def test_layout_figure_missing_from_the_figures_fails_and_is_named(self):
        ghost = '<div class="kpi" data-kpi="ghost"></div>'
        layout = {"kpis": LAYOUT["kpis"] + ["ghost"], "panels": LAYOUT["panels"]}
        line = layout_line(check_layout(page_with(MARGIN_SLOT, MARGIN_SLOT + ghost), layout))[0]
        self.assertRegex(line, r"^FAIL.*ghost.*not in the figures")

    def test_extra_kpi_slot_fails_and_is_named(self):
        extra = '<div class="kpi" data-kpi="trend"></div>'
        line = layout_line(check_layout(page_with(MARGIN_SLOT, MARGIN_SLOT + extra), LAYOUT))[0]
        self.assertRegex(line, r"^FAIL.*trend.*not in the layout")


class ChartTypeAndFallbackTests(unittest.TestCase):
    def test_a_chart_type_the_page_cannot_draw_fails(self):
        layout = {"kpis": LAYOUT["kpis"],
                  "panels": [{"figure": "trend", "chart": "radar", "role": "trend"},
                             LAYOUT["panels"][1]]}
        page = page_with(TREND_SLOT, '<div data-chart="radar" data-figure="trend"></div>')
        line = layout_line(check_layout(page, layout))[0]
        self.assertRegex(line, r"^FAIL.*radar chart, which the page cannot draw")

    def test_a_fallback_must_be_said_on_the_page(self):
        note = "The picker chose a sparkline; it is drawn as a line."
        layout = {"kpis": LAYOUT["kpis"],
                  "panels": [dict(LAYOUT["panels"][0], fallback=note), LAYOUT["panels"][1]]}
        line = layout_line(check_layout(PASSING_PAGE, layout))[0]
        self.assertRegex(line, r"^FAIL.*does not say so")
        said = page_with(TREND_SLOT, "<p>%s</p>%s" % (note, TREND_SLOT))
        self.assertRegex(layout_line(check_layout(said, layout))[0], r"^PASS")

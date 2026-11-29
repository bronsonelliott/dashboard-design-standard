"""Tests for check_page.py and the page starter. The checker is run the way a
person would run it, through its command line, on pages in tests/fixtures/pages/.
Failing pages are made from the passing page by changing one thing in the text."""

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "skills" / "dashboard-standard" / "scripts" / "check_page.py"
STARTER = ROOT / "skills" / "dashboard-standard" / "assets" / "dashboard-starter.html"
PAGES = ROOT / "tests" / "fixtures" / "pages"

PASSING_PAGE = (PAGES / "passing.html").read_text()
FIGURES_TEXT = (PAGES / "figures.json").read_text()
FIGURES = json.loads(FIGURES_TEXT)


def check(page_text, figures=FIGURES, *extra_args):
    """Write the page and figures to a temp folder, run the checker, return the process."""
    with tempfile.TemporaryDirectory() as folder:
        page_path = Path(folder) / "page.html"
        figures_path = Path(folder) / "figures.json"
        page_path.write_text(page_text)
        figures_path.write_text(json.dumps(figures))
        return subprocess.run([sys.executable, str(CHECKER), str(page_path), str(figures_path), *extra_args],
                              capture_output=True, text=True)


def with_figures_block(page_text, figures):
    """Return the page with its embedded figures block replaced. The page's top comment
    also mentions the block, so replace the last one, which is the real one."""
    opening = '<script type="application/json" id="figures">'
    start = page_text.rindex(opening)
    end = page_text.index("</script>", start) + len("</script>")
    return page_text[:start] + opening + json.dumps(figures) + "</script>" + page_text[end:]


class PassingPage(unittest.TestCase):
    def test_page_built_from_the_starter_passes_every_check(self):
        result = check(PASSING_PAGE)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("FAIL", result.stdout)
        self.assertGreaterEqual(result.stdout.count("PASS"), 6)  # one line per check


class FiguresBlock(unittest.TestCase):
    def test_a_changed_number_fails_and_names_the_figure(self):
        changed = json.loads(FIGURES_TEXT)
        changed["figures"]["margin"]["display"] = "99.9%"
        result = check(with_figures_block(PASSING_PAGE, changed))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("margin", result.stdout)

    def test_a_missing_block_fails(self):
        page = re.sub(r'<script type="application/json" id="figures">.*?</script>', "", PASSING_PAGE, flags=re.S)
        self.assertNotEqual(check(page).returncode, 0)


class NumberScan(unittest.TestCase):
    TITLE = "Alpha leads sales by segment"

    def test_a_number_not_in_the_figures_fails_and_is_named(self):
        page = PASSING_PAGE.replace(self.TITLE, "Discounts lost $48K in profit")
        result = check(page)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("48K", result.stdout)

    def test_the_same_title_passes_when_the_figures_hold_that_number(self):
        figures = json.loads(FIGURES_TEXT)
        figures["figures"]["sales"]["comparison"]["change_display"] = "-$48K"
        page = with_figures_block(PASSING_PAGE.replace(self.TITLE, "Discounts lost $48K in profit"), figures)
        self.assertEqual(check(page, figures).returncode, 0)

    def test_rule_ids_and_period_labels_are_not_counted_as_numbers(self):
        # The passing page already shows MEA-01, LAY-01 and "Mar 2025" in visible text.
        self.assertIn("MEA-01", PASSING_PAGE)
        self.assertIn("Mar 2025", PASSING_PAGE)
        self.assertEqual(check(PASSING_PAGE).returncode, 0)

    def test_numbers_inside_script_and_style_are_ignored(self):
        page = PASSING_PAGE.replace("</style>", "body{margin:123px}</style>")
        self.assertEqual(check(page).returncode, 0)


class SingleFile(unittest.TestCase):
    def test_external_script_fails(self):
        page = PASSING_PAGE.replace("</head>", '<script src="https://cdn.example.com/x.js"></script></head>')
        result = check(page)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cdn.example.com", result.stdout)

    def test_protocol_relative_stylesheet_fails(self):
        page = PASSING_PAGE.replace("</head>", '<link rel="stylesheet" href="//x.example.com/a.css"></head>')
        self.assertNotEqual(check(page).returncode, 0)

    def test_fetch_call_fails(self):
        page = PASSING_PAGE.replace("</body>", '<script>fetch("data.json")</script></body>')
        self.assertNotEqual(check(page).returncode, 0)


class RuleIds(unittest.TestCase):
    def test_an_unknown_rule_id_fails_and_is_named(self):
        page = PASSING_PAGE.replace("(MEA-01)", "(MEA-99)")
        result = check(page)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MEA-99", result.stdout)


class Cards(unittest.TestCase):
    def test_a_missing_card_fails_and_is_named(self):
        page = PASSING_PAGE.replace("<h2>About the data</h2>", "<h2>Notes</h2>")
        result = check(page)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("About the data", result.stdout)


class SampleLabel(unittest.TestCase):
    def test_sample_figures_without_a_label_fail(self):
        figures = json.loads(FIGURES_TEXT)
        figures["sample"] = True
        page = with_figures_block(PASSING_PAGE.replace("Sample data, invented", "Invented numbers"), figures)
        self.assertNotEqual(check(page, figures).returncode, 0)

    def test_sample_figures_with_a_label_pass(self):
        figures = json.loads(FIGURES_TEXT)
        figures["sample"] = True
        self.assertEqual(check(with_figures_block(PASSING_PAGE, figures), figures).returncode, 0)

    def test_the_sample_flag_requires_the_label(self):
        page = PASSING_PAGE.replace("Sample data, invented", "Invented numbers")
        self.assertNotEqual(check(page, FIGURES, "--sample").returncode, 0)
        self.assertEqual(check(PASSING_PAGE, FIGURES, "--sample").returncode, 0)


class Starter(unittest.TestCase):
    def setUp(self):
        self.source = STARTER.read_text()
        self.css = re.search(r"<style>(.*?)</style>", self.source, re.S).group(1)

    def test_every_data_string_is_escaped_where_html_is_built(self):
        # Names, labels and displays come from the data. Each must pass through esc() on its way into markup.
        for expression in ("r.name", "r.display", "p.display", "p.period_display", "f.display", "c.label", "f.measure"):
            self.assertRegex(self.source, r"esc\(\s*" + re.escape(expression),
                             "%s is placed in the page without esc()" % expression)
        self.assertIn("function esc(", self.source)

    def test_screen_reflows_to_one_column_at_narrow_widths(self):
        narrow = re.search(r"@media\s*\(max-width:\s*\d+px\)\s*\{(.*)\}\s*$", self.css.strip(), re.S)
        self.assertIsNotNone(narrow, "no narrow-width media query")
        self.assertRegex(narrow.group(1), r"\.screen\s*\{[^}]*width:\s*auto")
        self.assertRegex(narrow.group(1), r"grid-template-columns:\s*1fr\s*;")

    def test_screen_has_no_fixed_page_width_outside_the_media_query(self):
        base_rule = re.search(r"\.screen\s*\{([^}]*)\}", self.css).group(1)
        self.assertNotRegex(base_rule, r"(?<![-\w])width:\s*\d+px")

    def test_starter_makes_no_network_requests(self):
        self.assertNotRegex(self.source, r"fetch\(|XMLHttpRequest|import\(|https?://|(src|href)=[\"']?//")

    def test_starter_has_the_three_cards_in_order(self):
        positions = [self.source.index("<h2>" + name + "</h2>")
                     for name in ("The brief", "How this applies the standard", "About the data")]
        self.assertEqual(positions, sorted(positions))


if __name__ == "__main__":
    unittest.main()


class RawMarkupInFiguresBlock(unittest.TestCase):
    def test_a_raw_less_than_sign_in_the_block_fails(self):
        # The page's top comment also shows the block, so change the last one, the real one.
        opening = '<script type="application/json" id="figures">'
        start = PASSING_PAGE.rindex(opening) + len(opening)
        end = PASSING_PAGE.index("</script>", start)
        block = PASSING_PAGE[start:end]
        page = PASSING_PAGE[:start] + block.replace('"figures"', '"<b>figures"', 1) + PASSING_PAGE[end:]
        result = check(page)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('raw "<"', result.stdout)

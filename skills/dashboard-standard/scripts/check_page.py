#!/usr/bin/env python3
"""Check the code half of the standard's pre-release checklist on a finished page.

Usage:
    python3 check_page.py page.html figures.json [--sample] [--layout layout.json]

Prints one line per check (PASS or FAIL, then a plain reason) and exits 0 only
if every check passes. The checks:

  1. Single file: no external src/href/url(), no fetch(, XMLHttpRequest or import().
  2. The figures block embedded in the page equals figures.json.
  3. Every number in the page's visible text appears in the figures block.
     Rule IDs (MEA-01) are ignored. Dates get no exemption: a period label
     like "Dec 2024" passes only because "2024" is in the figures block.
  4. The three cards are there, in order: The brief, How this applies the
     standard, About the data.
  5. Every rule ID shown on the page exists in references/rules.md.
  6. When the data is invented (--sample, or "sample": true in the figures),
     a sample-data label is visible.
  7. Only with --layout layout.json (written by suggest_layout.py): the page
     uses exactly the layout's slots. Every KPI is a data-kpi="id" slot, every
     panel is a data-chart="TYPE" data-figure="id" slot with the same chart
     type, every chart type is one the starter page draws, no chart slot shows
     a figure the layout does not list, and every panel's "fallback" sentence
     (a chart drawn differently from the pick) is visible on the page.

Standard library only.
"""

import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

RULES_FILE = Path(__file__).resolve().parent.parent / "references" / "rules.md"
CARD_HEADINGS = ["The brief", "How this applies the standard", "About the data"]

# The chart types assets/dashboard-starter.html can draw.
PAGE_CHARTS = {"bars", "line", "combo_bar_line", "deviation_bars", "statement_table",
               "histogram", "box", "scatter", "dots", "treemap", "stacked_bars",
               "small_multiples", "single_value"}

RULE_ID_TEXT = r"\b[A-Z]{2,5}-\d{2}\b"  # MEA-01, TYPF-04
RULE_ID = re.compile(RULE_ID_TEXT)
# A number as a person reads it: optional sign and $, digits with commas and
# decimals, optional % K M B. Not when glued to a letter first ("Q4").
NUMBER_TEXT = r"(?<![A-Za-z0-9.])[+\-−–]?\$?\d[\d,]*(?:\.\d+)?[%KMB]?"
# Searching for "a rule ID, or else a number" lets a rule ID use up its own
# digits, so the "01" in "MEA-01" is never read as a number.
NUMBER = re.compile("(?:%s)|(?P<number>%s)" % (RULE_ID_TEXT, NUMBER_TEXT))
FIGURES_BLOCK = re.compile(r'<script[^>]*\bid=["\']figures["\'][^>]*>(.*?)</script>', re.S | re.I)


class VisibleText(HTMLParser):
    """Collects the text a reader sees: everything except script and style."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip_depth:
            self.skip_depth -= 1

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(data)


def visible_text(html):
    parser = VisibleText()
    parser.feed(html)
    return " ".join(parser.parts)


def normalize(token):
    """Drop sign, $ and trailing commas so '+$48K' and '48K' compare equal."""
    return token.lstrip("+-−–$").rstrip(",")


def numbers_in(text):
    found = [match.group("number") for match in NUMBER.finditer(text)]
    return [normalize(token) for token in found if token]


def figure_tokens(node):
    """Every number the figures hold, as a display string or a raw value."""
    found = set()
    if isinstance(node, dict):
        for value in node.values():
            found |= figure_tokens(value)
    elif isinstance(node, list):
        for value in node:
            found |= figure_tokens(value)
    elif isinstance(node, str):
        found |= set(numbers_in(node))
    elif isinstance(node, (int, float)) and not isinstance(node, bool):
        found.add(normalize(str(node)))
    return found


def first_difference(page_figures, file_figures):
    """Name the first figure (by id) that differs, or the top-level part."""
    page_all = page_figures.get("figures", {}) if isinstance(page_figures, dict) else {}
    file_all = file_figures.get("figures", {})
    for figure_id in list(file_all) + [i for i in page_all if i not in file_all]:
        if page_all.get(figure_id) != file_all.get(figure_id):
            return 'figure "%s" differs' % figure_id
    for key in file_figures:
        if key != "figures" and page_figures.get(key) != file_figures[key]:
            return 'top-level "%s" differs' % key
    return "the blocks differ"


# Each check returns (passed, reason).

def check_single_file(html):
    page = FIGURES_BLOCK.sub("", html)  # data text is not code
    external = re.findall(r'(?:src|href)\s*=\s*["\']?\s*((?:https?:)?//[^"\'\s>]*)', page, re.I)
    external += re.findall(r'url\(\s*["\']?((?:https?:)?//[^"\')\s]*)', page, re.I)
    external += re.findall(r'@import\s+["\']?((?:https?:)?//[^"\';\s]*)', page, re.I)
    if external:
        return False, "the page loads %s from outside the file" % external[0]
    calls = re.search(r"\bfetch\s*\(|XMLHttpRequest|\bimport\s*\(", page)
    if calls:
        return False, "the page makes a network request (%s)" % calls.group(0)
    return True, "one file, no external loads or network calls"


def read_figures_block(html):
    """Return (page_figures, problem). problem is None when the block read fine,
    otherwise a plain reason and page_figures is None."""
    match = FIGURES_BLOCK.search(html)
    if not match:
        return None, 'no <script type="application/json" id="figures"> block found'
    # Raw "<" inside the block could end it early (a value such as "</script>").
    # compute_figures.py writes "<" as <, so a pasted-in, unchanged copy never has one.
    if "<" in match.group(1):
        return None, 'the figures block holds a raw "<"; paste figures.json exactly as compute_figures.py wrote it'
    try:
        return json.loads(match.group(1)), None
    except ValueError:
        return None, "the figures block is not valid JSON"


def check_figures_block(page_figures, problem, file_figures):
    if problem:
        return False, problem
    if page_figures != file_figures:
        return False, "the embedded figures differ from figures.json: " + first_difference(page_figures, file_figures)
    return True, "the embedded figures equal figures.json"


def check_numbers(text, page_figures, file_figures):
    # With no usable block, compare against the figures file so the scan still runs.
    allowed = figure_tokens(page_figures if page_figures is not None else file_figures)
    unknown = []
    for number in numbers_in(text):
        if number not in allowed and number not in unknown:
            unknown.append(number)
    if unknown:
        return False, "number(s) on the page not in the figures: " + ", ".join(unknown)
    return True, "every number on the page is in the figures"


def check_cards(text):
    # A card heading must appear as its own heading, in order.
    last = -1
    for name in CARD_HEADINGS:
        found = text.find(name)
        if found < 0:
            return False, 'the "%s" card is missing' % name
        if found < last:
            return False, 'the "%s" card is out of order' % name
        last = found
    return True, "the three cards are there, in order"


def check_rule_ids(text):
    known = set(re.findall(r"\|\s*([A-Z]{2,5}-\d{2})\s*\|", RULES_FILE.read_text()))
    unknown = sorted(set(RULE_ID.findall(text)) - known)
    if unknown:
        return False, "rule ID(s) not in rules.md: " + ", ".join(unknown)
    return True, "every rule ID on the page exists in rules.md"


def check_sample_label(text, needed):
    if not needed:
        return True, "data is not marked as sample, no label needed"
    if re.search(r"sample[\s-]data", text, re.I):
        return True, "sample-data label is visible"
    return False, "the data is sample data but no sample-data label is visible"


class SlotReader(HTMLParser):
    """Collects the page's display slots: data-kpi ids and (chart, figure) pairs."""

    def __init__(self):
        super().__init__()
        self.kpis = []
        self.charts = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if attributes.get("data-kpi"):
            self.kpis.append(attributes["data-kpi"])
        if "data-chart" in attributes:
            self.charts.append((attributes["data-chart"], attributes.get("data-figure", "")))


def check_layout(html, layout, page_figures, text=""):
    """The page must hold exactly the slots the layout lists, and every figure
    the layout names must be in the page's figures."""
    reader = SlotReader()
    reader.feed(html)
    problems = []
    known = (page_figures or {}).get("figures", {})
    layout_ids = layout.get("kpis", []) + [p["figure"] for p in layout.get("panels", [])]
    for figure_id in layout_ids:
        if figure_id not in known:
            problems.append('"%s" is in the layout but not in the figures' % figure_id)
    for figure_id in layout.get("kpis", []):
        if figure_id not in reader.kpis:
            problems.append('KPI slot data-kpi="%s" is missing' % figure_id)
    for figure_id in reader.kpis:
        if figure_id not in layout.get("kpis", []):
            problems.append('KPI slot data-kpi="%s" is not in the layout' % figure_id)
    wanted = {panel["figure"]: panel["chart"] for panel in layout.get("panels", [])}
    for figure_id, chart in wanted.items():
        shown = [c for c, f in reader.charts if f == figure_id]
        if not shown:
            problems.append('panel "%s" (%s) is missing' % (figure_id, chart))
        elif chart not in shown:
            problems.append('panel "%s" is drawn as %s, but the layout says %s'
                            % (figure_id, shown[0], chart))
    for chart, figure_id in reader.charts:
        if figure_id not in wanted:
            problems.append('panel "%s" (%s) is not in the layout' % (figure_id, chart))
        if chart not in PAGE_CHARTS:
            problems.append('panel "%s" asks for a %s chart, which the page cannot draw'
                            % (figure_id, chart))
    flat_text = " ".join(text.split())
    for panel in layout.get("panels", []):
        note = panel.get("fallback")
        if note and " ".join(note.split()) not in flat_text:
            problems.append('panel "%s" is drawn differently from the pick, and the page '
                            'does not say so: "%s"' % (panel["figure"], note))
    if problems:
        return False, "; ".join(problems)
    return True, "the page uses exactly the layout's slots"


def is_sample(figures, flag):
    return flag or figures.get("sample") is True


def main(argv):
    args = [a for a in argv if a != "--sample"]
    layout_path = None
    if "--layout" in args:
        position = args.index("--layout")
        layout_path = args[position + 1] if position + 1 < len(args) else None
        args = args[:position] + args[position + 2:]
        if layout_path is None:
            args = []  # fall through to the usage message
    if len(args) != 2:
        print("Usage: check_page.py page.html figures.json [--sample] [--layout layout.json]")
        return 2
    # Comments are notes to the builder, not part of the page; drop them first.
    html = re.sub(r"<!--.*?-->", "", Path(args[0]).read_text(), flags=re.S)
    file_figures = json.loads(Path(args[1]).read_text())
    text = visible_text(html)

    page_figures, problem = read_figures_block(html)
    results = [
        ("single file", check_single_file(html)),
        ("figures block", check_figures_block(page_figures, problem, file_figures)),
        ("numbers", check_numbers(text, page_figures, file_figures)),
        ("cards", check_cards(text)),
        ("rule IDs", check_rule_ids(text)),
        ("sample label", check_sample_label(text, is_sample(file_figures, "--sample" in argv))),
    ]
    if layout_path:
        layout = json.loads(Path(layout_path).read_text())
        results.append(("layout", check_layout(html, layout, page_figures, text)))
    for name, (passed, reason) in results:
        print("%s %s: %s" % ("PASS" if passed else "FAIL", name, reason))
    return 0 if all(passed for _, (passed, _) in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Choose the default dashboard layout from the data, the same way every time.

Usage:
    python3 suggest_layout.py data.csv [--grain month|quarter|year]
        [--treat "Column=kind" ...] --spec-out spec.json --layout-out layout.json

Why this exists: the same sheet should give the same dashboard on every run,
in any model. So code decides which key figures and which charts to show, and
the AI uses them unchanged unless the person explicitly asks for something else.

It writes two files:
  spec.json    a spec for compute_figures.py (every figure has the same "grain").
  layout.json  {"kpis": [figure ids, in order],
                "panels": [{"figure": id, "chart": "bars"|"line",
                            "role": "trend"|"breakdown"}, ...]}
check_page.py --layout layout.json then checks the finished page against it.

The grain is optional. Without it the profile's headline grain is used. A file
with no date column gets no grain at all.

The rules (ties are always broken by the column's position in the file):

 a. Key figures (KPIs), at most 4, in this order:
      1. flows: revenue/sales first, then profit, then other flows;
      2. if a revenue/sales flow and a profit flow both exist, a "margin" ratio
         (profit / revenue) comes right after profit, then the other flows;
      3. "orders": count of distinct values of an identifier column whose name
         has order, invoice, transaction or ticket in it, when the main
         measure is a flow (placed after the flows, or after margin);
      4. point-in-time measures: mrr, arr, balance first (in that order),
         then the rest in file order;
      5. rates.
    Whatever does not fit in 4 is dropped.
 b. Trend panel (one): the first KPI measure by period, when it can be drawn by
    period (the data has a date column, and a point-in-time measure also needs
    an entity that repeats each period). Drawn as "bars" when there are 6 or
    fewer complete periods, otherwise as a "line". With no trend, there is one
    more breakdown instead.
 c. Breakdown panels (two, or three when there is no trend): the first KPI
    measure split by a category column, as "bars", top 8 plus "Other".
    Columns that qualify have 2 to 50 different values and are not the date,
    a status, a name/email/contact/city/customer column, or an order-like
    identifier. An identifier column also needs 20 or fewer values and must
    repeat (a unique key is no breakdown). Order of choice: names with product,
    plan, segment, region, channel, category, department, industry, type,
    country (in that order), then the rest in file order.
 d. Figure ids are short and stable: sales, profit, margin, orders, trend,
    by_product, ...
 e. The same input always gives byte-identical files.

Standard library only.
"""

import argparse
import csv
import json
import re
import sys

import compute_figures  # lives next to this script
import profile_data     # lives next to this script

MAX_KPIS = 4
TREND_BARS_UP_TO = 6          # this many complete periods or fewer: bars, else line
BREAKDOWN_LIMIT = 8
BREAKDOWN_COLUMN_VALUES = (2, 50)    # fewest and most different values
IDENTIFIER_MAX_VALUES = 20

REVENUE_WORDS = {"sale", "revenue"}
PROFIT_WORDS = {"profit"}
MONEY_PIT_PRIORITY = ["mrr", "arr", "balance"]   # point-in-time names that lead
ORDER_WORDS = ["order", "invoice", "transaction", "ticket"]   # for the "orders" KPI
# Columns whose name holds one of these are never a breakdown. Names of people,
# customers and products are not listed: the 2-50 distinct-value cap below
# already drops long lists, and "Product Name" or "Customer Segment" are good splits.
NEVER_BREAKDOWN_WORDS = {"status", "email", "contact"}
# Earlier in this list wins.
BREAKDOWN_PRIORITY = ["product", "plan", "segment", "region", "channel", "category",
                      "department", "industry", "type", "country"]


# ------------------------------------------------------------------ helpers
def slug(name):
    """'Billing Type' -> 'billing_type'."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "column"


class Ids:
    """Hands out short readable figure ids, never the same one twice."""

    def __init__(self):
        self.used = set()

    def take(self, wanted):
        candidate, count = wanted, 1
        while candidate in self.used:
            count += 1
            candidate = "%s_%d" % (wanted, count)
        self.used.add(candidate)
        return candidate


def columns_of_kind(profile, kind):
    """Column names of one kind, in file order."""
    return [c["name"] for c in profile["columns"] if c["kind"] == kind]


def first_with_word(names, words):
    for name in names:
        if profile_data.name_has_any(name, words):
            return name
    return None


# ---------------------------------------------------------------- KPI rules
def order_column(profile):
    """The identifier column to count as orders, or None."""
    for name in columns_of_kind(profile, "identifier"):
        if any(word in profile_data.words_in(name) for word in ORDER_WORDS):
            return name
    return None


def order_figure(name, ids):
    """count_distinct of an order-like identifier; 'Order ID' -> id 'orders'."""
    word = next(w for w in ORDER_WORDS if w in profile_data.words_in(name))
    return {"id": ids.take(word + "s"), "op": "count_distinct", "column": name}


def measure_figure(name, ids):
    return {"id": ids.take(slug(name)), "op": "headline", "measure": name}


def order_flows(flows):
    """Revenue/sales flows first, then profit, then the rest, each in file order."""
    revenue = [n for n in flows if profile_data.name_has_any(n, REVENUE_WORDS)]
    profit = [n for n in flows if n not in revenue and profile_data.name_has_any(n, PROFIT_WORDS)]
    others = [n for n in flows if n not in revenue and n not in profit]
    return revenue, profit, others


def order_point_in_time(names):
    """Money-like measures first (mrr, arr, balance), then the rest in file order."""
    def rank(name):
        words = profile_data.words_in(name)
        for position, word in enumerate(MONEY_PIT_PRIORITY):
            if word in words:
                return position
        return len(MONEY_PIT_PRIORITY)
    return sorted(names, key=rank)  # sorted() keeps file order among equals


def choose_kpis(profile, ids):
    """Return (kpi figure specs, name of the main measure)."""
    flows = columns_of_kind(profile, "flow")
    pit = order_point_in_time(columns_of_kind(profile, "point-in-time"))
    rates = columns_of_kind(profile, "rate")
    revenue, profit, others = order_flows(flows)

    figures = []
    if revenue and profit:
        # Margin takes the place of a 4th flow. Orders come right after it.
        figures += [measure_figure(revenue[0], ids), measure_figure(profit[0], ids)]
        figures.append({"id": ids.take("margin"), "op": "ratio",
                        "numerator": profit[0], "denominator": revenue[0]})
        extra_flows = revenue[1:] + profit[1:] + others
        orders_first = True
    else:
        extra_flows = revenue + profit + others
        orders_first = False

    orders = order_column(profile)
    orders_wanted = bool(orders) and bool(flows) and (revenue + profit + others)[0] in flows
    if orders_first and orders_wanted:
        figures.append(order_figure(orders, ids))
    figures += [measure_figure(n, ids) for n in extra_flows]
    if not orders_first and orders_wanted:
        figures.append(order_figure(orders, ids))
    figures += [measure_figure(n, ids) for n in pit + rates]

    figures = figures[:MAX_KPIS]
    main = next((f["measure"] for f in figures if f["op"] == "headline"), None)
    return figures, main


# --------------------------------------------------------------- trend rules
def can_draw_trend(profile, main):
    """Mirror compute_figures' uses_periods: a date column, and for a
    point-in-time measure also an entity that repeats every period."""
    if profile["date"]["column"] is None:
        return False
    kind = next(c["kind"] for c in profile["columns"] if c["name"] == main)
    if kind == "point-in-time" and profile["entity"] is None:
        return False
    return True


# ---------------------------------------------------------- breakdown rules
def distinct_values(header, rows, name):
    index = header.index(name)
    return len({row[index] for row in rows if row[index]})


def column_qualifies(profile, header, rows, column, skip):
    """Can this column be used to split the main measure?"""
    name, kind = column["name"], column["kind"]
    if name in skip or kind not in ("category", "identifier"):
        return False
    words = set(profile_data.words_in(name))
    if words & NEVER_BREAKDOWN_WORDS:
        return False
    if kind == "identifier" and words & set(ORDER_WORDS):
        return False  # order numbers are counted, not split by ("Order Type" is fine)
    count = distinct_values(header, rows, name)
    low, high = BREAKDOWN_COLUMN_VALUES
    if not low <= count <= high:
        return False
    if kind == "identifier":
        return count <= IDENTIFIER_MAX_VALUES and count < len(rows)
    return True


def priority_of(name):
    """Position in the priority list; names that match nothing come last."""
    words = profile_data.words_in(name)
    for position, word in enumerate(BREAKDOWN_PRIORITY):
        if word in words:
            return position
    return len(BREAKDOWN_PRIORITY)


def choose_breakdown_columns(profile, header, rows, how_many):
    skip = {profile["date"]["column"]}
    usable = [c["name"] for c in profile["columns"]
              if column_qualifies(profile, header, rows, c, skip)]
    # sorted() keeps file order among equal priorities.
    return sorted(usable, key=priority_of)[:how_many]


# ------------------------------------------------------------------ the plan
def suggest(csv_path, grain, treat_args):
    """Return (spec, layout) for a CSV."""
    header, rows = profile_data.read_table(csv_path)
    profile = profile_data.profile_rows(header, rows, treat_args)
    ids = Ids()
    kpis, main = choose_kpis(profile, ids)
    if main is None:
        raise ValueError("The data has no number column to build a dashboard from.")

    figures = list(kpis)
    trend = can_draw_trend(profile, main)
    if trend:
        figures.append({"id": ids.take("trend"), "op": "series", "measure": main})
    panels = [{"figure": "trend", "chart": "bars", "role": "trend"}] if trend else []
    for column in choose_breakdown_columns(profile, header, rows, 2 if trend else 3):
        figure = {"id": ids.take("by_" + slug(column)), "op": "breakdown",
                  "measure": main, "by": column, "limit": BREAKDOWN_LIMIT}
        figures.append(figure)
        panels.append({"figure": figure["id"], "chart": "bars", "role": "breakdown"})

    if profile["date"]["column"] is not None:
        for figure in figures:
            figure["grain"] = grain or profile["date"]["headline_grain"]
    spec = {"figures": figures}

    # Run the math once: it proves the spec is valid, and it tells us how many
    # periods the trend has, which decides bars or line.
    result = compute_figures.build_figures(csv_path, spec, treat_args)
    if trend:
        periods = len(result["figures"][figures[len(kpis)]["id"]]["points"])
        panels[0]["figure"] = figures[len(kpis)]["id"]
        panels[0]["chart"] = "bars" if periods <= TREND_BARS_UP_TO else "line"
    layout = {"kpis": [f["id"] for f in kpis], "panels": panels}
    return spec, layout


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Suggest the default dashboard layout.")
    parser.add_argument("csv_file")
    parser.add_argument("--grain", choices=["month", "quarter", "year"], default=None)
    parser.add_argument("--treat", action="append", default=[], metavar="COL=KIND",
                        help='correct a reading, e.g. --treat "Amount=point-in-time"')
    parser.add_argument("--spec-out", required=True)
    parser.add_argument("--layout-out", required=True)
    args = parser.parse_args()
    try:
        spec, layout = suggest(args.csv_file, args.grain, args.treat)
    except (OSError, UnicodeDecodeError, csv.Error) as problem:
        sys.exit("Could not read %s: %s" % (args.csv_file, problem))
    except ValueError as problem:
        sys.exit(str(problem))
    write_json(args.spec_out, spec)
    write_json(args.layout_out, layout)


if __name__ == "__main__":
    main()

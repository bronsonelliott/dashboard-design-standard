#!/usr/bin/env python3
"""Compute every number a dashboard shows, from the real CSV file.

Usage:
    python3 compute_figures.py data.csv spec.json [--treat "Column=kind" ...] > figures.json

The spec is a small JSON file listing what to show. The page must use only the
numbers this script prints; nothing is estimated by hand. --treat is the same
correction profile_data.py takes ("Amount=point-in-time"), so a person's
correction flows through to the math.

Spec format: {"figures": [ {"id": "...", "op": "...", ...}, ... ]}
Each figure needs a unique "id" and one "op" from this fixed list:

  headline        measure, [aggregate: "sum"], [period: "latest"|"all"],
                  [weight: column], [plan: column], [unit: "$"]
                  One number for the headline period. The measure's kind
                  (from the profile) decides how it is combined:
                    flow           added up
                    rate           never added: average of row rates, or
                                   weighted by the "weight" column if given
                    point-in-time  added across entities in ONE period,
                                   never across periods. With no
                                   one-row-per-entity-per-period pattern it is
                                   the current snapshot, active rows only when
                                   a Status column holds "Active".
                  "aggregate": "sum" is only a safety check: it is refused for
                  a rate. "period": "all" adds a flow across all complete
                  periods and is refused for a point-in-time measure.
  count_rows      Number of rows.
  count_distinct  column. Number of different values (orders = Order ID).
  ratio           numerator, denominator. Two flow measures, each added up,
                  then divided and shown as a rate (margin = Profit / Sales).
  breakdown       measure, by (category column), [limit: 8], [weight], [unit]
                  Top "limit" categories by value, plus one "Other" row that
                  holds the rest and says how many categories it holds.
  series          measure, [weight], [unit]
                  One value per complete period, at the headline grain.

Every operation also takes an optional "grain": "month", "quarter" or "year".
It re-buckets the date column at that grain; the default is the profile's grain
(month for daily data). Figures then use the latest COMPLETE period at that
grain and compare with the one before it ("2025" vs "2024", "Q4 2025" vs
"Q3 2025"). Daily data completes a period once it reaches its final 7 days;
monthly data completes a year when it reaches December. A grain finer than the
data (month for quarterly data) is refused. At a coarser grain a
point-in-time measure takes the value in the last month of the period, never
a sum across months.

Everything is measured in the headline period: the latest complete period.
A partial last period is never the headline and is left out. A headline,
count or ratio also carries a comparison: the plan column if "plan" is given,
otherwise the prior period, otherwise "no valid comparison" with the reason.

Example spec:
    {"figures": [
      {"id": "sales", "op": "headline", "measure": "Sales", "unit": "$"},
      {"id": "margin", "op": "ratio", "numerator": "Profit", "denominator": "Sales"},
      {"id": "orders", "op": "count_distinct", "column": "Order ID"},
      {"id": "by_segment", "op": "breakdown", "measure": "Sales",
       "by": "Segment", "limit": 8},
      {"id": "trend", "op": "series", "measure": "Sales"}]}

Output: one JSON object with "source", "period" and "figures" (keyed by id, in
spec order). Every number comes with a raw value and a display string
("$1.23M", "12.7%", "1,692"). The same input always gives the same bytes.

Standard library only.
"""

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter

import profile_data  # lives next to this script

MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
COMMON_KEYS = {"id", "op", "grain"}  # every figure may carry these
GRAIN_SIZE = {"month": 1, "quarter": 2, "year": 3}  # bigger = coarser
NO_COMPARISON = "no valid comparison"


# ------------------------------------------------------------ display text
def clean_number(value):
    """Round for the output; whole numbers print without '.0'."""
    if value is None:
        return None
    value = round(value, 6)
    return int(value) if value == int(value) else value


def compact(amount):
    """1692 -> '1,692', 12345 -> '12.3K', 1234567 -> '1.23M'. amount >= 0."""
    if amount >= 1e9 or round(amount / 1e6, 2) >= 1000:
        return "%.2fB" % (amount / 1e9)
    if amount >= 1e6 or round(amount / 1e3, 1) >= 1000:
        return "%.2fM" % (amount / 1e6)
    if amount >= 1e4:
        return "%.1fK" % (amount / 1e3)
    if amount >= 100 or amount == int(amount):
        return "{:,.0f}".format(amount)
    return "{:,.2f}".format(amount)


def show(value, fmt):
    """Display string for a value. fmt is {"type": "number"|"percent", "unit": ""}."""
    if value is None:
        return "n/a"
    if fmt["type"] == "percent":
        return "%.1f%%" % (value * 100)
    sign = "-" if round(value, 2) < 0 else ""
    return sign + fmt["unit"] + compact(abs(value))


def show_change(change, fmt):
    """Signed display string for a difference: '+$12.3K', or '+1.2 pts' for rates."""
    if change == 0:
        return "0"
    sign = "+" if change > 0 else "-"
    if fmt["type"] == "percent":
        return "%s%.1f pts" % (sign, abs(change) * 100)
    return sign + fmt["unit"] + compact(abs(change))


def show_change_pct(change, base):
    """'+3.2%' for a change against a base; None when the base is zero."""
    if base == 0:
        return None, None
    pct = change / abs(base)
    return clean_number(pct), "%s%.1f%%" % ("+" if pct > 0 else "-" if pct < 0 else "",
                                           abs(pct) * 100)


def period_display(label):
    """'2025-11' -> 'Nov 2025', '2025-Q4' -> 'Q4 2025', '2025' -> '2025'."""
    if label is None:
        return None
    month = re.fullmatch(r"(\d{4})-(\d{2})", label)
    if month:
        return "%s %s" % (MONTH_NAMES[int(month.group(2)) - 1], month.group(1))
    quarter = re.fullmatch(r"(\d{4})-Q(\d)", label)
    if quarter:
        return "Q%s %s" % (quarter.group(2), quarter.group(1))
    return label


# ------------------------------------------------------------- loading data
class View:
    """Every row's period at one grain, and which periods are complete."""

    def __init__(self, grain, period_of_row, complete, latest, prior):
        self.grain = grain
        self.period_of_row = period_of_row
        self.complete_periods = complete
        self.latest = latest  # latest complete period
        self.prior = prior


class Table:
    """The CSV plus what the profile says about it."""

    def __init__(self, path, treat_args):
        self.header, self.rows = profile_data.read_table(path)  # the file is read once
        self.profile = profile_data.profile_rows(self.header, self.rows, treat_args)
        self.kinds = {c["name"]: c["kind"] for c in self.profile["columns"]}
        self.date = self.profile["date"]
        self.entity = self.profile["entity"]
        self.days = self.find_days()
        self.active_rows = self.find_active_rows()
        self.number_cache = {}
        self.currency_cache = {}
        self.period_rows_cache = {}
        self.views = {}
        self.base_view = self.make_view(None)

    def find_days(self):
        """One date (or None) per row; None for all rows without a date column."""
        if self.date["column"] is None:
            return None
        index = self.header.index(self.date["column"])
        return [profile_data.parse_date(row[index]) if row[index] else None
                for row in self.rows]

    def view(self, grain):
        """The periods at a grain from the spec (None means the profile's grain)."""
        if grain is not None and grain not in GRAIN_SIZE:
            raise ValueError('"grain" must be "month", "quarter" or "year", not "%s".'
                             % grain)
        if grain is not None and self.days is None:
            raise ValueError('"grain" needs a date column, and the data has none.')
        if grain is None or grain == self.date["headline_grain"]:
            return self.base_view
        if grain not in self.views:
            self.views[grain] = self.make_view(grain)
        return self.views[grain]

    def make_view(self, grain):
        if self.days is None:
            return View(None, None, [], None, None)
        base_grain = self.date["headline_grain"]
        if grain is None or grain == base_grain:
            labels = [profile_data.period_label(d, base_grain) if d else None
                      for d in self.days]
            latest, prior = self.date["latest_complete_period"], self.date["prior_period"]
            periods = self.date["periods"]
            complete = profile_data.complete_periods(
                periods, min(d for d in self.days if d), max(d for d in self.days if d),
                self.date["grain"], base_grain)
            grain = base_grain
        else:
            if GRAIN_SIZE[grain] < GRAIN_SIZE[base_grain]:
                raise ValueError('The data is one row per %s at most, so it cannot be '
                                 'shown by %s.' % (base_grain, grain))
            labels = [profile_data.period_label(d, grain) if d else None
                      for d in self.days]
            periods = sorted({p for p in labels if p})
            real_days = [d for d in self.days if d]
            complete = profile_data.complete_periods(
                periods, min(real_days), max(real_days), self.date["grain"], grain)
            latest = complete[-1] if complete else None
            prior = complete[-2] if len(complete) >= 2 else None
        if latest is None:
            raise ValueError("Every %s in the data is partial, so there is no "
                             "complete period to use as the headline." % grain)
        return View(grain, labels, complete, latest, prior)

    def find_active_rows(self):
        """Row numbers whose Status says active, or None if there is no such column."""
        for index, name in enumerate(self.header):
            if self.kinds[name] != "category":
                continue
            if not profile_data.name_has_any(name, {"status"}):
                continue
            active = [i for i, row in enumerate(self.rows)
                      if row[index].lower() == "active"]
            if active:
                return active
        return None

    # -- columns
    def column(self, name):
        """The file's exact column name for a spec name, or a plain error."""
        found = profile_data.find_column_name(self.header, name)
        if found is None:
            raise ValueError('The spec names a column that is not in the file: "%s".' % name)
        return found

    def numeric_column(self, name):
        """The measure's kind, after checking it is a number."""
        name = self.column(name)
        kind = self.kinds[name]
        if kind not in ("flow", "rate", "point-in-time"):
            raise ValueError('"%s" is not a measure: the profile reads it as %s.'
                             % (name, kind))
        return name, kind

    def numbers(self, name):
        """One number (or None) per row. Rates come back as fractions: 0.12."""
        if name not in self.number_cache:
            index = self.header.index(name)
            raw = [row[index] for row in self.rows]
            values = [profile_data.parse_number(cell) if cell else None for cell in raw]
            if self.kinds[name] == "rate":
                # Divide by 100 only the cells that carry a % sign: "12%" is
                # 0.12, but a cell already written as 0.12 stays 0.12.
                values = [v / 100 if v is not None and cell.endswith("%") else v
                          for v, cell in zip(values, raw)]
            self.number_cache[name] = values
        return self.number_cache[name]

    def text_values(self, name):
        index = self.header.index(name)
        return [row[index] for row in self.rows]

    def currency_symbol(self, name):
        if name not in self.currency_cache:
            self.currency_cache[name] = self.find_currency_symbol(name)
        return self.currency_cache[name]

    def find_currency_symbol(self, name):
        for cell in self.text_values(name):
            for symbol in profile_data.CURRENCY_SYMBOLS:
                if symbol in cell:
                    return symbol
        return ""

    # -- which rows count
    def uses_periods(self, kind):
        """False when the figure is a single current snapshot instead."""
        if self.days is None:
            return False
        if kind == "point-in-time" and self.entity is None:
            return False
        return True

    def is_repeated_snapshot(self):
        """True when the same thing is listed on more than one date (a SKU's
        stock every day), so the rows are readings of it, not separate objects
        (subscriptions, each starting once). Looks for a category or identifier
        column, not a Status, with no value twice on one date, some value on
        2+ dates, and some date holding 2+ rows."""
        if self.days is None:
            return False
        rows_per_date = Counter(d for d in self.days if d)
        if max(rows_per_date.values(), default=0) < 2:
            return False
        for index, name in enumerate(self.header):
            if self.kinds[name] not in ("category", "identifier"):
                continue
            if profile_data.name_has_any(name, {"status"}):
                continue
            dates_of = {}
            twice_on_one_date = False
            for row, day in zip(self.rows, self.days):
                if day is None or row[index] == "":
                    continue
                if day in dates_of.setdefault(row[index], set()):
                    twice_on_one_date = True
                dates_of[row[index]].add(day)
            if not twice_on_one_date and any(len(d) >= 2 for d in dates_of.values()):
                return True
        return False

    def snapshot_rows(self, kind):
        """(rows, date) for the most recent snapshot: the rows on the latest
        date inside the latest complete period. (None, None) when the file
        is not a repeated snapshot."""
        if self.days is None or not self.is_repeated_snapshot():
            return None, None
        view = self.base_view
        eligible = self.eligible_rows(kind)
        in_period = [i for i in eligible if view.period_of_row[i] == view.latest]
        if not in_period:
            return [], None
        latest_day = max(self.days[i] for i in in_period)
        return [i for i in in_period if self.days[i] == latest_day], latest_day

    def eligible_rows(self, kind):
        """All rows, or active rows only for a point-in-time measure."""
        if kind == "point-in-time" and self.active_rows is not None:
            return self.active_rows
        return list(range(len(self.rows)))

    def rows_by_period(self, kind, view):
        """{period: [row numbers]} for the rows that count. Built once for each
        view and eligible-row set, so a series does not rescan every row."""
        active_only = kind == "point-in-time" and self.active_rows is not None
        key = (view.grain, active_only)
        if key not in self.period_rows_cache:
            groups = {}
            for i in self.eligible_rows(kind):
                groups.setdefault(view.period_of_row[i], []).append(i)
            self.period_rows_cache[key] = groups
        return self.period_rows_cache[key]

    def rows_in_period(self, kind, period, view):
        rows = self.rows_by_period(kind, view).get(period, [])
        if kind == "point-in-time" and view is not self.base_view and rows:
            # A year (or quarter) of point-in-time values is its last sub-period.
            last = max(self.base_view.period_of_row[i] for i in rows)
            rows = [i for i in rows if self.base_view.period_of_row[i] == last]
        return rows


# ------------------------------------------------------------------- scope
def make_scope(table, kind, view, whole_file=False):
    """Which rows a figure covers, and which rows it is compared with."""
    scope = {"rows": [], "period": None, "prior_rows": None, "grain": None,
             "prior_period": None, "text": "", "no_prior_reason": ""}

    if not table.uses_periods(kind):
        rows = table.eligible_rows(kind)
        if table.days is None:
            why = "The data has no date column, so there is no prior period"
            text = "all rows"
        else:
            why = ("This is a current snapshot and the data holds no earlier "
                   "reading of it")
            text = "current snapshot"
            snapshot, day = table.snapshot_rows(kind)
            if snapshot is not None:
                rows = snapshot
                if day is not None:
                    text = "snapshot on %d %s %d" % (day.day, MONTH_NAMES[day.month - 1],
                                                     day.year)
        if kind == "point-in-time" and table.active_rows is not None:
            text += ", active rows only (%d of %d)" % (len(rows), len(table.rows))
        scope.update(rows=rows, text=text, no_prior_reason=why)
        return scope

    scope["grain"] = view.grain
    if whole_file:
        wanted = set(view.complete_periods)
        rows = [i for i in table.eligible_rows(kind) if view.period_of_row[i] in wanted]
        scope.update(rows=rows, text="all complete periods",
                     no_prior_reason="The figure covers all periods together, "
                                     "so there is no prior period")
        return scope

    latest, prior = view.latest, view.prior
    scope.update(rows=table.rows_in_period(kind, latest, view), period=latest,
                 prior_period=prior, text=period_display(latest),
                 no_prior_reason=("The data holds only one complete period, so there "
                                  "is no prior period"))
    if prior:
        scope["prior_rows"] = table.rows_in_period(kind, prior, view)
    return scope


# ------------------------------------------------------------ aggregation
def sum_of(values):
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def make_measure_function(table, name, kind, weight_name):
    """Return (compute, how). compute(row_numbers) -> number or None."""
    numbers = table.numbers(name)
    if kind != "rate":
        return (lambda rows: sum_of([numbers[i] for i in rows])), "sum"
    if weight_name is None:
        def average(rows):
            present = [numbers[i] for i in rows if numbers[i] is not None]
            return sum(present) / len(present) if present else None
        return average, "average of row rates"

    weights = table.numbers(weight_name)

    def weighted(rows):
        pairs = [(numbers[i], weights[i]) for i in rows
                 if numbers[i] is not None and weights[i] is not None]
        total_weight = sum(w for _, w in pairs)
        if total_weight == 0:
            return None
        return sum(r * w for r, w in pairs) / total_weight
    return weighted, "rate weighted by %s" % weight_name


def explain_aggregation(table, kind, how, scope):
    """The short plain phrase saying how a figure was combined."""
    if kind == "rate":
        return how
    if kind == "point-in-time":
        if table.uses_periods(kind):
            return "value at the period, added across %s" % table.entity["column"]
        return "current snapshot, added across rows"
    return "sum"


def check_weight(table, spec, kind):
    """Return the weight column name (or None); refuse a weight on a non-rate."""
    if spec.get("weight") is None:
        return None
    if kind != "rate":
        raise ValueError('"weight" only applies to a rate, and "%s" is not one.'
                         % spec.get("measure"))
    name, _ = table.numeric_column(spec["weight"])
    return name


def check_sum_request(spec, name, kind):
    """Refuse a request to add up a rate."""
    aggregate = spec.get("aggregate")
    if aggregate is None:
        return
    if aggregate != "sum":
        raise ValueError('Figure "%s": "aggregate" can only be "sum".' % spec["id"])
    if kind == "rate":
        raise ValueError('"%s" is a rate, so it cannot be added up. Ask for it as a '
                         'rate instead (leave out "aggregate").' % name)


def measure_format(table, name, kind, spec):
    if kind == "rate":
        return {"type": "percent", "unit": ""}
    unit = spec.get("unit")
    if unit is None:
        unit = table.currency_symbol(name)
    return {"type": "number", "unit": unit}


# ------------------------------------------------------------- comparisons
def no_comparison(reason):
    return {"status": "none", "label": NO_COMPARISON, "reason": reason}


def make_comparison(table, scope, value, compute, fmt, plan_name=None):
    """Compare value with the plan column, else the prior period, else say none."""
    if plan_name:
        plan = sum_of([table.numbers(plan_name)[i] for i in scope["rows"]])
        basis, label, other = "plan or target", "vs " + plan_name, plan
    elif scope["prior_rows"] is not None:
        basis = "prior period"
        label = "vs " + period_display(scope["prior_period"])
        other = compute(scope["prior_rows"])
    else:
        return no_comparison(scope["no_prior_reason"] + ", and the spec names no "
                             "plan or target column.")
    if value is None or other is None:
        return no_comparison("There is no data in the period to compare with.")

    change = value - other
    result = {"status": "available", "basis": basis, "label": label,
              "value": clean_number(other), "display": show(other, fmt),
              "change": clean_number(change), "change_display": show_change(change, fmt)}
    if fmt["type"] == "percent":  # a percent change of a rate would mislead
        result["change_pct"], result["change_pct_display"] = None, None
    else:
        result["change_pct"], result["change_pct_display"] = show_change_pct(change, other)
    return result


def value_fields(value, fmt):
    return {"value": clean_number(value), "display": show(value, fmt)}


def scope_fields(scope):
    return {"scope": scope["text"], "grain": scope["grain"], "period": scope["period"],
            "period_display": period_display(scope["period"])}


# -------------------------------------------------------------- operations
def measure_setup(table, spec):
    """The opening every measure figure shares: find the measure, and refuse a
    request to add up a rate. Returns (column name, kind)."""
    name, kind = table.numeric_column(spec["measure"])
    check_sum_request(spec, name, kind)
    return name, kind


def measure_tools(table, spec, name, kind):
    """(compute, how, fmt): how to combine rows, a phrase for it, how to show it."""
    compute, how = make_measure_function(table, name, kind, check_weight(table, spec, kind))
    return compute, how, measure_format(table, name, kind, spec)


def finish_figure(table, spec, result, scope_kind, compute, fmt,
                  whole_file=False, plan_name=None):
    """The ending headline, count and ratio figures share: pick the rows, work
    out the value, then add scope, value and comparison to result."""
    scope = make_scope(table, scope_kind, table.view(spec.get("grain")), whole_file)
    value = compute(scope["rows"])
    result.update(scope_fields(scope))
    result.update(value_fields(value, fmt))
    result["comparison"] = make_comparison(table, scope, value, compute, fmt, plan_name)
    return result


def op_headline(table, spec):
    name, kind = measure_setup(table, spec)
    period = spec.get("period", "latest")
    if period not in ("latest", "all"):
        raise ValueError('Figure "%s": "period" must be "latest" or "all".' % spec["id"])
    whole_file = period == "all"
    if whole_file and table.uses_periods(kind) and kind == "point-in-time":
        raise ValueError('"%s" is a point-in-time measure, so it cannot be added '
                         'up across periods. Show the latest period instead.' % name)
    plan_name = None
    if spec.get("plan"):
        if kind == "rate":
            raise ValueError('"%s" is a rate, so it cannot be compared with a plan '
                             'column.' % name)
        plan_name, _ = table.numeric_column(spec["plan"])

    compute, how, fmt = measure_tools(table, spec, name, kind)
    result = {"id": spec["id"], "op": "headline", "measure": name, "kind": kind,
              "aggregation": explain_aggregation(table, kind, how, None)}
    return finish_figure(table, spec, result, kind, compute, fmt, whole_file, plan_name)


def counting_figure(table, spec, op, compute):
    """Shared shape for the two count operations."""
    fmt = {"type": "number", "unit": ""}
    result = {"id": spec["id"], "op": op, "kind": "count"}
    return finish_figure(table, spec, result, None, compute, fmt)


def op_count_rows(table, spec):
    return counting_figure(table, spec, "count_rows", len)


def op_count_distinct(table, spec):
    name = table.column(spec["column"])
    values = table.text_values(name)

    def distinct(rows):
        return len({values[i] for i in rows if values[i] != ""})
    result = counting_figure(table, spec, "count_distinct", distinct)
    result["column"] = name
    return result


def op_ratio(table, spec):
    top, top_kind = table.numeric_column(spec["numerator"])
    bottom, bottom_kind = table.numeric_column(spec["denominator"])
    for name, kind in ((top, top_kind), (bottom, bottom_kind)):
        if kind != "flow":
            raise ValueError('A ratio needs two flow measures, and "%s" is read as %s.'
                             % (name, kind))
    top_sum, _ = make_measure_function(table, top, "flow", None)
    bottom_sum, _ = make_measure_function(table, bottom, "flow", None)

    def ratio(rows):
        numerator, denominator = top_sum(rows), bottom_sum(rows)
        if numerator is None or not denominator:
            return None
        return numerator / denominator

    fmt = {"type": "percent", "unit": ""}
    result = {"id": spec["id"], "op": "ratio", "numerator": top, "denominator": bottom,
              "kind": "rate", "aggregation": "sum of %s divided by sum of %s" % (top, bottom)}
    return finish_figure(table, spec, result, "flow", ratio, fmt)


def group_rows(table, by_name, rows):
    """{category: [row numbers]}, in order of first appearance."""
    values = table.text_values(by_name)
    groups = {}
    for i in rows:
        groups.setdefault(values[i] or "(blank)", []).append(i)
    return groups


def breakdown_row(name, value, total, fmt, share_ok):
    row = {"name": name}
    row.update(value_fields(value, fmt))
    if share_ok and total:
        share = value / total
        row["share"] = clean_number(share)
        row["share_display"] = "%.1f%%" % (share * 100)
    return row


def op_breakdown(table, spec):
    name, kind = measure_setup(table, spec)
    by_name = table.column(spec["by"])
    if table.kinds[by_name] not in ("category", "text", "identifier"):
        raise ValueError('Cannot break down by "%s": the profile reads it as %s.'
                         % (by_name, table.kinds[by_name]))
    limit = spec.get("limit", 8)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError('Figure "%s": "limit" must be a whole number of 1 or more.'
                         % spec["id"])

    compute, how, fmt = measure_tools(table, spec, name, kind)
    scope = make_scope(table, kind, table.view(spec.get("grain")))
    total = compute(scope["rows"])
    scored = []
    for category, rows in group_rows(table, by_name, scope["rows"]).items():
        value = compute(rows)
        if value is not None:
            scored.append((category, value, rows))
    scored.sort(key=lambda item: (-item[1], item[0]))
    # A share of a total only makes sense when every part is positive: with a
    # loss in the mix the shares pass 100% or go negative, so they are left out.
    share_ok = kind != "rate" and not (
        (total is not None and total < 0) or any(v < 0 for _, v, _ in scored))

    output_rows = [breakdown_row(c, v, total, fmt, share_ok) for c, v, _ in scored[:limit]]
    rest = scored[limit:]
    if rest:
        rest_rows = [i for _, _, rows in rest for i in rows]
        other = breakdown_row("Other", compute(rest_rows), total, fmt, share_ok)
        other["category_count"] = len(rest)
        output_rows.append(other)

    result = {"id": spec["id"], "op": "breakdown", "measure": name, "by": by_name,
              "kind": kind, "aggregation": explain_aggregation(table, kind, how, scope)}
    result.update(scope_fields(scope))
    result["limit"] = limit
    result["total"] = value_fields(total, fmt)
    result["rows"] = output_rows
    return result


def op_series(table, spec):
    name, kind = measure_setup(table, spec)
    if not table.uses_periods(kind):
        raise ValueError('Cannot draw "%s" by period: the data has no date column, or '
                         'it has no one-row-per-entity-per-period pattern for a '
                         'point-in-time measure.' % name)
    compute, how, fmt = measure_tools(table, spec, name, kind)
    points = []
    view = table.view(spec.get("grain"))
    for period in view.complete_periods:
        point = {"period": period, "period_display": period_display(period)}
        point.update(value_fields(compute(table.rows_in_period(kind, period, view)), fmt))
        points.append(point)
    return {"id": spec["id"], "op": "series", "measure": name, "kind": kind,
            "aggregation": explain_aggregation(table, kind, how, None),
            "grain": view.grain, "points": points}


# One row per operation: (function, required settings, optional settings).
# Besides these, every figure may carry the COMMON_KEYS. Order is the order the
# error message lists them in.
OPS = {
    "headline": (op_headline, ["measure"],
                 ["aggregate", "period", "weight", "plan", "unit"]),
    "count_rows": (op_count_rows, [], []),
    "count_distinct": (op_count_distinct, ["column"], []),
    "ratio": (op_ratio, ["numerator", "denominator"], []),
    "breakdown": (op_breakdown, ["measure", "by"],
                  ["limit", "aggregate", "weight", "unit"]),
    "series": (op_series, ["measure"], ["aggregate", "weight", "unit"]),
}


# -------------------------------------------------------------- spec + main
def check_figure_spec(spec, seen_ids):
    """Plain-language checks on one figure's spec. Raises ValueError."""
    if not isinstance(spec, dict) or not spec.get("id") or not spec.get("op"):
        raise ValueError('Every figure needs an "id" and an "op".')
    if spec["id"] in seen_ids:
        raise ValueError('The id "%s" is used twice. Give each figure its own id.'
                         % spec["id"])
    op = spec["op"]
    if op not in OPS:
        raise ValueError('I cannot do "%s". The operations I support are: %s.'
                         % (op, ", ".join(OPS)))
    _, required, optional = OPS[op]
    extra = sorted(set(spec) - COMMON_KEYS - set(required) - set(optional))
    if extra:
        raise ValueError('Figure "%s" (%s) has setting(s) I do not use: %s.'
                         % (spec["id"], op, ", ".join(extra)))
    for key in required:
        if key not in spec:
            raise ValueError('Figure "%s" (%s) needs "%s".' % (spec["id"], op, key))


def period_summary(table):
    info = table.date
    headline = info["latest_complete_period"]
    partial = [p for p in info["periods"] if headline and p > headline]
    return {"column": info["column"], "grain": info["headline_grain"],
            "headline_period": headline,
            "headline_period_display": period_display(headline),
            "prior_period": info["prior_period"],
            "excluded_partial_period": partial[0] if partial else None}


def build_figures(csv_path, spec, treat_args):
    if not isinstance(spec, dict) or not isinstance(spec.get("figures"), list) \
            or not spec["figures"]:
        raise ValueError('The spec must be {"figures": [ ... ]} with at least one figure.')
    table = Table(csv_path, treat_args)
    figures = {}
    for figure_spec in spec["figures"]:
        check_figure_spec(figure_spec, figures)
        figures[figure_spec["id"]] = OPS[figure_spec["op"]][0](table, figure_spec)
    return {"source": {"file": os.path.basename(csv_path), "rows": len(table.rows)},
            "period": period_summary(table), "figures": figures}


def safe_for_html(json_text):
    """Escape the characters an HTML page acts on, so the output can be pasted
    straight into the page's <script> block. A data value such as "</script>"
    could otherwise end the block early. JSON readers turn these escapes back
    into the same characters, so the data itself is unchanged."""
    replacements = {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026",
                    " ": "\\u2028", " ": "\\u2029"}
    for character, escaped in replacements.items():
        json_text = json_text.replace(character, escaped)
    return json_text


def main():
    parser = argparse.ArgumentParser(description="Compute every dashboard figure from a CSV.")
    parser.add_argument("csv_file")
    parser.add_argument("spec_file")
    parser.add_argument("--treat", action="append", default=[], metavar="COL=KIND",
                        help='correct a reading, e.g. --treat "Amount=point-in-time"')
    args = parser.parse_args()
    try:
        with open(args.spec_file, encoding="utf-8") as handle:
            spec = json.load(handle)
        output = build_figures(args.csv_file, spec, args.treat)
    except json.JSONDecodeError as problem:
        sys.exit("The spec is not valid JSON: %s" % problem)
    except (OSError, UnicodeDecodeError, csv.Error) as problem:
        sys.exit("Could not read a file: %s" % problem)
    except ValueError as problem:
        sys.exit(str(problem))
    print(safe_for_html(json.dumps(output, indent=2)))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Compute every number a dashboard shows, from the real CSV file.

Usage:
    python3 compute_figures.py data.csv spec.json [--treat "Column=kind" ...] > figures.json

The spec is a small JSON file listing what to show. The page must use only the
numbers this script prints; nothing is estimated by hand. --treat is the same
correction profile_data.py takes ("Amount=point-in-time"), so a person's
correction flows through to the math. Columns are read by profile_data.py, the
same reading suggest_layout.py uses, so the layout and the math never disagree
about what a column is.

Spec format: {"figures": [ {"id": "...", "op": "...", ...}, ... ]}
Each figure needs a unique "id" and one "op" from this fixed list. Every
figure may also carry "grain" (see below) and "label" (a display name).

Key figures (one number, with a comparison):

  headline        measure, [aggregate], [period: "latest"|"all"],
                  [weight: column], [plan: column], [compare], [unit: "$"]
                  One number for the headline period. The measure's kind
                  (from the profile) decides how it is combined:
                    flow           added up
                    rate           never added: average of row rates, or
                                   weighted by the "weight" column if given
                    point-in-time  its latest reading: added across entities
                                   in ONE period, never across periods. Data
                                   that lists the same things on many dates
                                   (stock by week) uses the period's last date.
                                   With neither pattern it is the current
                                   snapshot, active rows only when a Status
                                   column holds "Active".
                  "aggregate" is a safety check that states what the layout
                  expects: "sum" (refused for a rate or a point-in-time
                  measure), "latest" (refused unless point-in-time), or
                  "average" (a flow's average per row). "period": "all" adds
                  a flow across all complete periods and is refused for a
                  point-in-time measure.
  count_rows      [compare]. Number of rows.
  count_distinct  column, [compare]. Number of different values (orders = Order ID).
  ratio           numerator, denominator, [compare]. Each side added up over
                  the same rows, then divided and shown as a rate (margin =
                  Profit / Sales, attainment = Sales / Sales Quota). Sides may
                  be flows or point-in-time measures, never rates.
  row             measure, where: {column: value}, [plan], [compare], [unit]
                  The value on the single row that matches (a statement line
                  such as Net Income). Never added up.

Panels (many numbers):

  breakdown       by, measure | numerator + denominator | count: "rows", [limit: 8],
                  [weight], [aggregate], [plan], [unit]
                  Top "limit" categories by value, plus one "Other" row that
                  holds the rest and says how many categories it holds. With
                  "plan", each row also carries its plan and the variance.
  series          measure | numerator + denominator, [weight], [aggregate],
                  [plan], [unit]
                  One value per complete period. With "plan", each point
                  also carries the plan for that period.
  series_by       by, measure | numerator + denominator, [limit: 6], ...
                  One series per category (small multiples), the top "limit"
                  categories by their latest value.
  crosstab        by, stack_by, measure, [limit: 8], [stack_limit: 3], ...
                  Stacked bars: each "by" category split by "stack_by", the
                  top "stack_limit" parts plus "Other" (the palette has three
                  series colors). Refused for a rate.
  rows            by, measure, [plan], [limit], [type_column], [unit]
                  One value per row, in file order, never added up (a
                  statement table). With "plan", each row carries its plan
                  and variance. Total and subtotal lines are marked.
  distribution    measure, [by], [bins: 10], [limit: 8], [period], [unit]
                  The spread of row values: histogram bins and a five-number
                  summary, or one five-number summary per "by" category
                  (box plot). Covers all complete periods unless "period":
                  "latest" (always the latest for a point-in-time measure).
  pairs           x, y, [limit: 400], [period]
                  Row-level (x, y) points for a scatter, with the correlation
                  over every row. Over "limit" rows, evenly spaced rows are
                  shown and the figure says how many.

Every operation also takes an optional "grain": "day", "week", "month",
"quarter" or "year". It re-buckets the date column at that grain; the default
is the profile's grain (month for daily data). Figures then use the latest
COMPLETE period at that grain and compare with the one before it ("2025" vs
"2024", "Q4 2025" vs "Q3 2025"), or with the same period a year before when
"compare" is "prior_year". Daily data completes a month, quarter or year once
it reaches its final 7 days, and a week once it reaches its last 2 days;
monthly data completes a year when it reaches December. A grain finer than
the data (month for quarterly data) is refused. At a coarser grain a
point-in-time measure takes its last reading in the period, never a sum
across months.

Everything is measured in the headline period: the latest complete period.
A partial last period is never the headline and is left out. A key figure
also carries a comparison: the plan column if "plan" is given, otherwise the
prior period (or prior year), otherwise "no valid comparison" with the reason.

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
from datetime import date

import profile_data  # lives next to this script

MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
COMMON_KEYS = {"id", "op", "grain", "label"}  # every figure may carry these
GRAIN_SIZE = {"day": 0, "week": 1, "month": 2, "quarter": 3, "year": 4}  # bigger = coarser
COMPARE_CHOICES = ("prior_period", "prior_year")
NO_COMPARISON = "no valid comparison"
TOTAL_LINE = re.compile(r"\b(sub\s?total|total)\b", re.I)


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
    """'2025-11' -> 'Nov 2025', '2025-Q4' -> 'Q4 2025', '2025-W45' -> 'W45 2025',
    '2025-11-03' -> '3 Nov 2025', '2025' -> '2025'."""
    if label is None:
        return None
    day = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", label)
    if day:
        return "%d %s %s" % (int(day.group(3)), MONTH_NAMES[int(day.group(2)) - 1],
                             day.group(1))
    week = re.fullmatch(r"(\d{4})-W(\d{2})", label)
    if week:
        return "W%s %s" % (week.group(2), week.group(1))
    month = re.fullmatch(r"(\d{4})-(\d{2})", label)
    if month:
        return "%s %s" % (MONTH_NAMES[int(month.group(2)) - 1], month.group(1))
    quarter = re.fullmatch(r"(\d{4})-Q(\d)", label)
    if quarter:
        return "Q%s %s" % (quarter.group(2), quarter.group(1))
    return label


def day_display(day):
    return "%d %s %d" % (day.day, MONTH_NAMES[day.month - 1], day.year)


def year_before(label):
    """The same period one year earlier: '2025-11' -> '2024-11'. None when
    there is no such period (29 Feb, or ISO week 53)."""
    found = re.fullmatch(r"(\d{4})(.*)", label or "")
    if not found:
        return None
    year, rest = int(found.group(1)) - 1, found.group(2)
    if re.fullmatch(r"-\d{2}-\d{2}", rest):
        try:
            date(year, int(rest[1:3]), int(rest[4:6]))
        except ValueError:
            return None
    if rest == "-W53":
        return None
    return "%d%s" % (year, rest)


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
        self.repeated = self.is_repeated_snapshot()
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
            raise ValueError('"grain" must be "day", "week", "month", "quarter" or '
                             '"year", not "%s".' % grain)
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
            if GRAIN_SIZE[grain] < GRAIN_SIZE[self.date["grain"]]:
                raise ValueError('The data is one row per %s at most, so it cannot be '
                                 'shown by %s.' % (self.date["grain"], grain))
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

    def category_column(self, name):
        """A column to split by: a category, text or identifier."""
        name = self.column(name)
        if self.kinds[name] not in ("category", "text", "identifier"):
            raise ValueError('Cannot break down by "%s": the profile reads it as %s.'
                             % (name, self.kinds[name]))
        return name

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
        if kind == "point-in-time" and self.entity is None and not self.repeated:
            return False
        return True

    def is_repeated_snapshot(self):
        """True when the same thing is listed on more than one date (a SKU's
        stock every week), so the rows are readings of it, not separate objects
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
        """The rows a figure adds up for one period. A point-in-time measure
        only ever uses one reading per thing: each entity's row in the period,
        or the rows on the period's last date."""
        rows = self.rows_by_period(kind, view).get(period, [])
        if kind != "point-in-time" or not rows:
            return rows
        if self.entity is not None and view is self.base_view:
            return rows  # each entity once in the period already
        if self.entity is not None and GRAIN_SIZE[view.grain] > GRAIN_SIZE[self.base_view.grain]:
            # A year (or quarter) of point-in-time values is its last sub-period.
            last = max(self.base_view.period_of_row[i] for i in rows)
            return [i for i in rows if self.base_view.period_of_row[i] == last]
        last_day = max(self.days[i] for i in rows)
        return [i for i in rows if self.days[i] == last_day]


# ------------------------------------------------------------------- scope
def make_scope(table, kind, view, whole_file=False, compare=None):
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
        if kind == "point-in-time" and table.active_rows is not None:
            text += ", active rows only (%d of %d)" % (len(rows), len(table.rows))
        scope.update(rows=rows, text=text, no_prior_reason=why)
        return scope

    scope["grain"] = view.grain
    if whole_file:
        wanted = set(view.complete_periods)
        rows = [i for i in table.eligible_rows(kind) if view.period_of_row[i] in wanted]
        first, last = view.complete_periods[0], view.complete_periods[-1]
        text = "all complete periods" if first == last else \
            "%s to %s" % (period_display(first), period_display(last))
        scope.update(rows=rows, text=text,
                     no_prior_reason="The figure covers all periods together, "
                                     "so there is no prior period")
        return scope

    latest = view.latest
    if compare == "prior_year":
        prior = year_before(latest)
        if prior not in view.complete_periods:
            prior = None
        why = ("The data holds no complete %s, a year before %s, to compare with"
               % (period_display(year_before(latest)) or "period", period_display(latest)))
    else:
        prior = view.prior
        why = "The data holds only one complete period, so there is no prior period"
    rows = table.rows_in_period(kind, latest, view)
    text = period_display(latest)
    if kind == "point-in-time" and table.entity is None and rows:
        text = "snapshot on " + day_display(table.days[rows[0]])
    scope.update(rows=rows, period=latest, prior_period=prior, text=text,
                 no_prior_reason=why)
    if prior:
        scope["prior_rows"] = table.rows_in_period(kind, prior, view)
    return scope


# ------------------------------------------------------------ aggregation
def sum_of(values):
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def make_measure_function(table, name, kind, weight_name, average=False):
    """Return (compute, how). compute(row_numbers) -> number or None."""
    numbers = table.numbers(name)
    if kind != "rate" and average:
        def mean(rows):
            present = [numbers[i] for i in rows if numbers[i] is not None]
            return sum(present) / len(present) if present else None
        return mean, "average per row"
    if kind != "rate":
        return (lambda rows: sum_of([numbers[i] for i in rows])), "sum"
    if weight_name is None:
        def average_rate(rows):
            present = [numbers[i] for i in rows if numbers[i] is not None]
            return sum(present) / len(present) if present else None
        return average_rate, "average of row rates"

    weights = table.numbers(weight_name)

    def weighted(rows):
        pairs = [(numbers[i], weights[i]) for i in rows
                 if numbers[i] is not None and weights[i] is not None]
        total_weight = sum(w for _, w in pairs)
        if total_weight == 0:
            return None
        return sum(r * w for r, w in pairs) / total_weight
    return weighted, "rate weighted by %s" % weight_name


def explain_aggregation(table, kind, how):
    """The short plain phrase saying how a figure was combined."""
    if kind == "rate" or how == "average per row":
        return how
    if kind == "point-in-time":
        if not table.uses_periods(kind):
            return "current snapshot, added across rows"
        if table.entity is not None:
            return "value at the period, added across %s" % table.entity["column"]
        return "latest reading in the period, added across rows"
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


def check_aggregate(spec, name, kind):
    """The layout's statement of how a measure combines, checked against the
    profile. Refuses to add up a rate or a point-in-time level."""
    aggregate = spec.get("aggregate")
    if aggregate is None:
        return
    if aggregate not in ("sum", "latest", "average"):
        raise ValueError('Figure "%s": "aggregate" can only be "sum", "latest" or '
                         '"average".' % spec["id"])
    if aggregate == "sum" and kind == "rate":
        raise ValueError('"%s" is a rate, so it cannot be added up. Ask for it as a '
                         'rate instead (leave out "aggregate").' % name)
    if aggregate == "sum" and kind == "point-in-time":
        raise ValueError('"%s" is a point-in-time measure (a level), so it is never '
                         'added up. Ask for "aggregate": "latest" instead.' % name)
    if aggregate == "latest" and kind != "point-in-time":
        raise ValueError('"aggregate": "latest" is for a point-in-time measure, and '
                         '"%s" is read as %s.' % (name, kind))
    if aggregate == "average" and kind != "flow":
        raise ValueError('"aggregate": "average" (average per row) is for a flow, and '
                         '"%s" is read as %s.' % (name, kind))


def measure_format(table, name, kind, spec):
    if kind == "rate":
        return {"type": "percent", "unit": ""}
    unit = spec.get("unit")
    if unit is None:
        unit = table.currency_symbol(name)
    return {"type": "number", "unit": unit}


PERCENT = {"type": "percent", "unit": ""}
COUNT = {"type": "number", "unit": ""}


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


def plan_fields(value, plan, fmt):
    """A plan value and the variance against it, for one row or point."""
    fields = {"plan": clean_number(plan), "plan_display": show(plan, fmt)}
    if value is None or plan is None:
        fields.update(variance=None, variance_display="n/a",
                      variance_pct=None, variance_pct_display=None)
        return fields
    change = value - plan
    fields["variance"] = clean_number(change)
    fields["variance_display"] = show_change(change, fmt)
    if fmt["type"] == "percent":
        fields["variance_pct"], fields["variance_pct_display"] = None, None
    else:
        fields["variance_pct"], fields["variance_pct_display"] = show_change_pct(change, plan)
    return fields


def scope_fields(scope):
    return {"scope": scope["text"], "grain": scope["grain"], "period": scope["period"],
            "period_display": period_display(scope["period"])}


def check_compare(spec):
    compare = spec.get("compare")
    if compare is not None and compare not in COMPARE_CHOICES:
        raise ValueError('Figure "%s": "compare" must be "prior_period" or "prior_year".'
                         % spec["id"])
    return compare


# -------------------------------------------------------------- measures
class Measure:
    """How one figure combines rows: compute(rows) -> number, the kind that
    decides which rows count, a phrase for it, and how to show it."""

    def __init__(self, compute, kind, shown_kind, how, fmt, fields):
        self.compute = compute
        self.kind = kind              # decides the rows (flow, rate, point-in-time)
        self.shown_kind = shown_kind  # what the number is (a ratio is a rate)
        self.how = how
        self.fmt = fmt
        self.fields = fields          # the measure's column names, for the output


def plain_measure(table, spec):
    """A "measure" column, with its kind's rule, weight and aggregate check."""
    name, kind = table.numeric_column(spec["measure"])
    check_aggregate(spec, name, kind)
    weight = check_weight(table, spec, kind)
    compute, how = make_measure_function(table, name, kind, weight,
                                         average=spec.get("aggregate") == "average")
    return Measure(compute, kind, kind, explain_aggregation(table, kind, how),
                   measure_format(table, name, kind, spec), {"measure": name})


def ratio_measure(table, spec):
    """numerator / denominator, each added up over the same rows."""
    top, top_kind = table.numeric_column(spec["numerator"])
    bottom, bottom_kind = table.numeric_column(spec["denominator"])
    for name, kind in ((top, top_kind), (bottom, bottom_kind)):
        if kind == "rate":
            raise ValueError('A ratio needs two measures that add up, and "%s" is a '
                             'rate.' % name)
    top_sum, _ = make_measure_function(table, top, "flow", None)
    bottom_sum, _ = make_measure_function(table, bottom, "flow", None)

    def ratio(rows):
        numerator, denominator = top_sum(rows), bottom_sum(rows)
        if numerator is None or not denominator:
            return None
        return numerator / denominator
    return Measure(ratio, top_kind, "rate",
                   "sum of %s divided by sum of %s" % (top, bottom), PERCENT,
                   {"numerator": top, "denominator": bottom})


def any_measure(table, spec):
    """A figure's measure: "measure", or "numerator" with "denominator"."""
    if "count" in spec:
        if spec["count"] != "rows" or "measure" in spec or "numerator" in spec:
            raise ValueError('Figure "%s": "count" can only be "rows", on its own.' % spec["id"])
        return Measure(len, "flow", "count", "number of rows", COUNT, {"count": "rows"})
    has_ratio = "numerator" in spec or "denominator" in spec
    if has_ratio and "measure" in spec:
        raise ValueError('Figure "%s": give "measure", or "numerator" and "denominator", '
                         'not both.' % spec["id"])
    if has_ratio:
        for key in ("numerator", "denominator"):
            if key not in spec:
                raise ValueError('Figure "%s" (%s) needs "%s".' % (spec["id"], spec["op"], key))
        for key in ("weight", "aggregate", "plan"):
            if key in spec:
                raise ValueError('Figure "%s": "%s" does not apply to a ratio.'
                                 % (spec["id"], key))
        return ratio_measure(table, spec)
    if "measure" not in spec:
        raise ValueError('Figure "%s" (%s) needs "measure".' % (spec["id"], spec["op"]))
    return plain_measure(table, spec)


def plan_column(table, spec, measure):
    """The plan column a figure compares with, or None. Refused for a rate."""
    if not spec.get("plan"):
        return None
    if measure.shown_kind == "rate":
        raise ValueError('"%s" is a rate, so it cannot be compared with a plan column.'
                         % (measure.fields.get("measure") or spec["id"]))
    name, _ = table.numeric_column(spec["plan"])
    return name


def start_result(spec, how, **extra):
    """The fields every figure starts with. how is the Measure (or None)."""
    result = {"id": spec["id"], "op": spec["op"]}
    if spec.get("label"):
        result["label"] = spec["label"]
    if how is not None:
        result.update(how.fields)
        result["kind"] = how.shown_kind
        result["aggregation"] = how.how
    result.update(extra)
    return result


def finish_figure(table, spec, result, scope_kind, compute, fmt,
                  whole_file=False, plan_name=None):
    """The ending key figures share: pick the rows, work out the value, then
    add scope, value and comparison to result."""
    scope = make_scope(table, scope_kind, table.view(spec.get("grain")), whole_file,
                       check_compare(spec))
    value = compute(scope["rows"])
    result.update(scope_fields(scope))
    result.update(value_fields(value, fmt))
    result["comparison"] = make_comparison(table, scope, value, compute, fmt, plan_name)
    return result


# -------------------------------------------------------- key figure ops
def op_headline(table, spec):
    measure = plain_measure(table, spec)
    name, kind = measure.fields["measure"], measure.kind
    period = spec.get("period", "latest")
    if period not in ("latest", "all"):
        raise ValueError('Figure "%s": "period" must be "latest" or "all".' % spec["id"])
    whole_file = period == "all"
    if whole_file and table.uses_periods(kind) and kind == "point-in-time":
        raise ValueError('"%s" is a point-in-time measure, so it cannot be added '
                         'up across periods. Show the latest period instead.' % name)
    plan_name = plan_column(table, spec, measure)
    result = start_result(spec, measure)
    return finish_figure(table, spec, result, kind, measure.compute, measure.fmt,
                         whole_file, plan_name)


def counting_figure(table, spec, compute):
    """Shared shape for the two count operations."""
    result = start_result(spec, None, kind="count")
    return finish_figure(table, spec, result, None, compute, COUNT)


def op_count_rows(table, spec):
    return counting_figure(table, spec, len)


def op_count_distinct(table, spec):
    name = table.column(spec["column"])
    values = table.text_values(name)

    def distinct(rows):
        return len({values[i] for i in rows if values[i] != ""})
    result = counting_figure(table, spec, distinct)
    result["column"] = name
    return result


def op_ratio(table, spec):
    measure = ratio_measure(table, spec)
    result = start_result(spec, measure)
    return finish_figure(table, spec, result, measure.kind, measure.compute, PERCENT)


def where_matcher(table, spec):
    """(where with the file's column names, row -> True when every column matches)."""
    where = spec["where"]
    if not isinstance(where, dict) or not where:
        raise ValueError('Figure "%s": "where" must name at least one column and its '
                         'value.' % spec["id"])
    tests = []
    exact = {}
    for wanted, value in where.items():
        name = table.column(wanted)
        exact[name] = value
        tests.append((table.text_values(name), str(value)))

    def matches(i):
        return all(values[i] == value for values, value in tests)
    return exact, matches


def op_row(table, spec):
    name, kind = table.numeric_column(spec["measure"])
    where, matches = where_matcher(table, spec)
    plan_name = None
    if spec.get("plan"):
        if kind == "rate":
            raise ValueError('"%s" is a rate, so it cannot be compared with a plan '
                             'column.' % name)
        plan_name, _ = table.numeric_column(spec["plan"])
    numbers = table.numbers(name)
    fmt = measure_format(table, name, kind, spec)
    scope = make_scope(table, "flow", table.view(spec.get("grain")), False,
                       check_compare(spec))
    hits = [i for i in scope["rows"] if matches(i)]
    described = ", ".join('%s is "%s"' % pair for pair in where.items())
    if not hits:
        raise ValueError('Figure "%s": no row where %s.' % (spec["id"], described))
    if len(hits) > 1:
        raise ValueError('Figure "%s": %d rows where %s. A "row" figure reads exactly '
                         'one row; add a column to "where".' % (spec["id"], len(hits), described))
    scope["rows"] = hits
    if scope["prior_rows"] is not None:
        scope["prior_rows"] = [i for i in scope["prior_rows"] if matches(i)]

    def value_of(rows):
        return sum_of([numbers[i] for i in rows])
    value = value_of(hits)
    result = start_result(spec, None, measure=name, where=where, kind=kind,
                          aggregation="the one row where %s, never added up" % described)
    result.update(scope_fields(scope))
    result.update(value_fields(value, fmt))
    result["comparison"] = make_comparison(table, scope, value, value_of, fmt, plan_name)
    return result


# -------------------------------------------------------------- panel ops
def group_rows(table, by_name, rows):
    """{category: [row numbers]}, in order of first appearance."""
    values = table.text_values(by_name)
    groups = {}
    for i in rows:
        groups.setdefault(values[i] or "(blank)", []).append(i)
    return groups


def check_limit(spec, key, default):
    limit = spec.get(key, default)
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError('Figure "%s": "%s" must be a whole number of 1 or more.'
                         % (spec["id"], key))
    return limit


def breakdown_row(name, value, total, fmt, share_ok):
    row = {"name": name}
    row.update(value_fields(value, fmt))
    if share_ok and total:
        share = value / total
        row["share"] = clean_number(share)
        row["share_display"] = "%.1f%%" % (share * 100)
    return row


def op_breakdown(table, spec):
    measure = any_measure(table, spec)
    by_name = table.category_column(spec["by"])
    limit = check_limit(spec, "limit", 8)
    plan_name = plan_column(table, spec, measure)
    plan_numbers = table.numbers(plan_name) if plan_name else None
    compute, fmt = measure.compute, measure.fmt

    scope = make_scope(table, measure.kind, table.view(spec.get("grain")))
    total = compute(scope["rows"])
    scored = []
    for category, rows in group_rows(table, by_name, scope["rows"]).items():
        value = compute(rows)
        if value is not None:
            scored.append((category, value, rows))
    scored.sort(key=lambda item: (-item[1], item[0]))
    # A share of a total only makes sense when every part is positive: with a
    # loss in the mix the shares pass 100% or go negative, so they are left out.
    share_ok = measure.shown_kind != "rate" and not (
        (total is not None and total < 0) or any(v < 0 for _, v, _ in scored))

    def finish(row, rows):
        if plan_numbers is not None:
            row.update(plan_fields(row["value"], sum_of([plan_numbers[i] for i in rows]), fmt))
        return row

    output_rows = [finish(breakdown_row(c, v, total, fmt, share_ok), rows)
                   for c, v, rows in scored[:limit]]
    rest = scored[limit:]
    if rest:
        rest_rows = [i for _, _, rows in rest for i in rows]
        other = finish(breakdown_row("Other", compute(rest_rows), total, fmt, share_ok),
                       rest_rows)
        other["category_count"] = len(rest)
        output_rows.append(other)

    result = start_result(spec, measure, by=by_name)
    if plan_name:
        result["plan"] = plan_name
    result.update(scope_fields(scope))
    result["limit"] = limit
    result["total"] = value_fields(total, fmt)
    if plan_numbers is not None:
        result["total"].update(plan_fields(total, sum_of([plan_numbers[i] for i in scope["rows"]]), fmt))
    result["rows"] = output_rows
    return result


def periods_view(table, spec, measure):
    """The view a by-period figure uses, after checking it can be drawn by period."""
    if not table.uses_periods(measure.kind):
        raise ValueError('Cannot draw "%s" by period: the data has no date column, or '
                         'it has no repeating pattern for a point-in-time measure.'
                         % (measure.fields.get("measure") or spec["id"]))
    return table.view(spec.get("grain"))


def op_series(table, spec):
    measure = any_measure(table, spec)
    plan_name = plan_column(table, spec, measure)
    plan_numbers = table.numbers(plan_name) if plan_name else None
    view = periods_view(table, spec, measure)
    points = []
    for period in view.complete_periods:
        rows = table.rows_in_period(measure.kind, period, view)
        point = {"period": period, "period_display": period_display(period)}
        value = measure.compute(rows)
        point.update(value_fields(value, measure.fmt))
        if plan_numbers is not None:
            point.update(plan_fields(value, sum_of([plan_numbers[i] for i in rows]),
                                     measure.fmt))
        points.append(point)
    result = start_result(spec, measure, grain=view.grain, points=points)
    if plan_name:
        result["plan"] = plan_name
    return result


def op_series_by(table, spec):
    measure = any_measure(table, spec)
    by_name = table.category_column(spec["by"])
    limit = check_limit(spec, "limit", 6)
    view = periods_view(table, spec, measure)
    category_of = table.text_values(by_name)
    groups = group_rows(table, by_name, table.eligible_rows(measure.kind))
    latest_rows = table.rows_in_period(measure.kind, view.latest, view)

    def latest_value(category):
        value = measure.compute([i for i in latest_rows if (category_of[i] or "(blank)") == category])
        return value if value is not None else float("-inf")
    ranked = sorted(groups, key=lambda c: (-latest_value(c), c))
    series = []
    for category in ranked[:limit]:
        points = []
        for period in view.complete_periods:
            rows = [i for i in table.rows_in_period(measure.kind, period, view)
                    if (category_of[i] or "(blank)") == category]
            point = {"period": period, "period_display": period_display(period)}
            point.update(value_fields(measure.compute(rows), measure.fmt))
            points.append(point)
        series.append({"name": category, "points": points})
    return start_result(spec, measure, by=by_name, grain=view.grain, limit=limit,
                        category_count=len(groups),
                        categories_left_out=max(0, len(groups) - limit), series=series)


def op_crosstab(table, spec):
    measure = any_measure(table, spec)
    if measure.shown_kind == "rate":
        raise ValueError('Stacked bars need a measure that adds up, and figure "%s" is a '
                         'rate.' % spec["id"])
    by_name = table.category_column(spec["by"])
    stack_name = table.category_column(spec["stack_by"])
    limit = check_limit(spec, "limit", 8)
    stack_limit = check_limit(spec, "stack_limit", 3)
    compute, fmt = measure.compute, measure.fmt
    scope = make_scope(table, measure.kind, table.view(spec.get("grain")))
    stack_of = table.text_values(stack_name)

    stack_totals = []
    for name, rows in group_rows(table, stack_name, scope["rows"]).items():
        stack_totals.append((name, compute(rows) or 0))
    stack_totals.sort(key=lambda item: (-item[1], item[0]))
    stacks = [name for name, _ in stack_totals[:stack_limit]]
    if len(stack_totals) > stack_limit:
        stacks.append("Other")

    def stack_key(i):
        name = stack_of[i] or "(blank)"
        return name if name in stacks else "Other"

    bars = []
    for name, rows in group_rows(table, by_name, scope["rows"]).items():
        bars.append((name, compute(rows) or 0, rows))
    bars.sort(key=lambda item: (-item[1], item[0]))
    if len(bars) > limit:
        rest = bars[limit:]
        rest_rows = [i for _, _, rows in rest for i in rows]
        bars = bars[:limit] + [("Other", compute(rest_rows) or 0, rest_rows)]

    output = []
    for name, value, rows in bars:
        parts = []
        for stack in stacks:
            part_rows = [i for i in rows if stack_key(i) == stack]
            part = {"name": stack}
            part.update(value_fields(compute(part_rows) if part_rows else 0, fmt))
            parts.append(part)
        row = {"name": name}
        row.update(value_fields(value, fmt))
        row["parts"] = parts
        output.append(row)
    result = start_result(spec, measure, by=by_name, stack_by=stack_name)
    result.update(scope_fields(scope))
    result.update(limit=limit, stack_limit=stack_limit, stacks=stacks, rows=output)
    return result


def op_rows(table, spec):
    name, kind = table.numeric_column(spec["measure"])
    by_name = table.column(spec["by"])
    limit = check_limit(spec, "limit", None)
    plan_name = None
    if spec.get("plan"):
        if kind == "rate":
            raise ValueError('"%s" is a rate, so it cannot be compared with a plan '
                             'column.' % name)
        plan_name, _ = table.numeric_column(spec["plan"])
    type_values = table.text_values(table.column(spec["type_column"])) \
        if spec.get("type_column") else None
    numbers = table.numbers(name)
    plans = table.numbers(plan_name) if plan_name else None
    labels = table.text_values(by_name)
    fmt = measure_format(table, name, kind, spec)
    scope = make_scope(table, "flow", table.view(spec.get("grain")))

    output = []
    for i in scope["rows"]:
        row = {"name": labels[i] or "(blank)"}
        row.update(value_fields(numbers[i], fmt))
        if plans is not None:
            row.update(plan_fields(numbers[i], plans[i], fmt))
        row_type = type_values[i].lower() if type_values else ""
        if TOTAL_LINE.search(row["name"]) or row_type in ("total", "subtotal", "sub total"):
            row["total_line"] = True
        output.append(row)
    left_out = 0
    if limit is not None and len(output) > limit:
        left_out = len(output) - limit
        output = output[:limit]
    result = start_result(spec, None, measure=name, by=by_name, kind=kind,
                          aggregation="one value per row, never added up")
    if plan_name:
        result["plan"] = plan_name
    result.update(scope_fields(scope))
    result.update(rows=output, rows_left_out=left_out)
    return result


def quantile(ordered, q):
    """Linear-interpolation quantile of a sorted list, the same as Excel's
    PERCENTILE.INC. None for an empty list."""
    if not ordered:
        return None
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def five_numbers(values, fmt):
    ordered = sorted(values)
    summary = {"count": len(ordered), "count_display": show(len(ordered), COUNT)}
    for key, q in (("min", 0), ("q1", 0.25), ("median", 0.5), ("q3", 0.75), ("max", 1)):
        summary[key] = value_fields(quantile(ordered, q), fmt)
    return summary


def histogram_bins(values, bins, fmt):
    low, high = min(values), max(values)
    if low == high:
        return [{"from": value_fields(low, fmt), "to": value_fields(high, fmt),
                 "count": len(values), "count_display": show(len(values), COUNT)}]
    width = (high - low) / bins
    counts = [0] * bins
    for v in values:
        counts[min(int((v - low) / width), bins - 1)] += 1
    return [{"from": value_fields(low + k * width, fmt),
             "to": value_fields(low + (k + 1) * width, fmt),
             "count": counts[k], "count_display": show(counts[k], COUNT)}
            for k in range(bins)]


def shape_scope(table, spec, kind):
    """Rows for a distribution or scatter: all complete periods, or the latest
    period when asked or for a point-in-time measure."""
    period = spec.get("period", "latest" if kind == "point-in-time" else "all")
    if period not in ("latest", "all"):
        raise ValueError('Figure "%s": "period" must be "latest" or "all".' % spec["id"])
    if period == "all" and kind == "point-in-time" and table.uses_periods(kind):
        raise ValueError('A point-in-time measure is only read one period at a time; '
                         'leave out "period" for figure "%s".' % spec["id"])
    return make_scope(table, kind, table.view(spec.get("grain")), period == "all")


def op_distribution(table, spec):
    name, kind = table.numeric_column(spec["measure"])
    bins = check_limit(spec, "bins", 10)
    limit = check_limit(spec, "limit", 8)
    fmt = measure_format(table, name, kind, spec)
    numbers = table.numbers(name)
    scope = shape_scope(table, spec, kind)
    values = [numbers[i] for i in scope["rows"] if numbers[i] is not None]
    if not values:
        raise ValueError('Figure "%s": "%s" has no values to show.' % (spec["id"], name))
    result = start_result(spec, None, measure=name, kind=kind,
                          aggregation="row values, not added up")
    result.update(scope_fields(scope))
    result["summary"] = five_numbers(values, fmt)
    if spec.get("by") is None:
        result["bins"] = histogram_bins(values, bins, fmt)
        return result
    by_name = table.category_column(spec["by"])
    groups = []
    for category, rows in group_rows(table, by_name, scope["rows"]).items():
        group_values = [numbers[i] for i in rows if numbers[i] is not None]
        if group_values:
            groups.append((category, five_numbers(group_values, fmt)))
    groups.sort(key=lambda item: (-item[1]["median"]["value"], item[0]))
    result["by"] = by_name
    result["groups"] = [dict(name=c, **summary) for c, summary in groups[:limit]]
    result["categories_left_out"] = max(0, len(groups) - limit)
    return result


def correlation(pairs):
    """Pearson's r over every pair; None when either side never varies."""
    n = len(pairs)
    if n < 2:
        return None
    mean_x = sum(x for x, _ in pairs) / n
    mean_y = sum(y for _, y in pairs) / n
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    sxx = sum((x - mean_x) ** 2 for x, _ in pairs)
    syy = sum((y - mean_y) ** 2 for _, y in pairs)
    if sxx == 0 or syy == 0:
        return None
    return sxy / (sxx * syy) ** 0.5


def op_pairs(table, spec):
    x_name, x_kind = table.numeric_column(spec["x"])
    y_name, y_kind = table.numeric_column(spec["y"])
    limit = check_limit(spec, "limit", 400)
    kind = "point-in-time" if "point-in-time" in (x_kind, y_kind) else "flow"
    scope = shape_scope(table, spec, kind)
    xs, ys = table.numbers(x_name), table.numbers(y_name)
    pairs = [(xs[i], ys[i]) for i in scope["rows"] if xs[i] is not None and ys[i] is not None]
    if not pairs:
        raise ValueError('Figure "%s": no row has both "%s" and "%s".'
                         % (spec["id"], x_name, y_name))
    shown = pairs
    if len(pairs) > limit:
        shown = [pairs[k * len(pairs) // limit] for k in range(limit)]  # evenly spaced, same every run
    r = correlation(pairs)
    axes = {}
    for key, name, kind_of, column in (("x", x_name, x_kind, xs), ("y", y_name, y_kind, ys)):
        fmt = measure_format(table, name, kind_of, {})
        side = [p[0] if key == "x" else p[1] for p in pairs]
        axes[key] = {"measure": name, "kind": kind_of,
                     "min": value_fields(min(side), fmt), "max": value_fields(max(side), fmt)}
    result = start_result(spec, None, x=axes["x"], y=axes["y"],
                          aggregation="one point per row, not added up")
    result.update(scope_fields(scope))
    result.update(count=len(pairs), count_display=show(len(pairs), COUNT),
                  shown=len(shown), shown_display=show(len(shown), COUNT),
                  correlation={"value": clean_number(r),
                               "display": "n/a" if r is None else "%.2f" % r},
                  points=[[clean_number(x), clean_number(y)] for x, y in shown])
    return result


# One row per operation: (function, required settings, optional settings).
# Besides these, every figure may carry the COMMON_KEYS. Order is the order the
# error message lists them in. Panels that take "measure" or "numerator" and
# "denominator" check that choice themselves.
RATIO_OR_MEASURE = ["measure", "numerator", "denominator", "count"]
OPS = {
    "headline": (op_headline, ["measure"],
                 ["aggregate", "period", "weight", "plan", "compare", "unit"]),
    "count_rows": (op_count_rows, [], ["compare"]),
    "count_distinct": (op_count_distinct, ["column"], ["compare"]),
    "ratio": (op_ratio, ["numerator", "denominator"], ["compare"]),
    "row": (op_row, ["measure", "where"], ["plan", "compare", "unit"]),
    "breakdown": (op_breakdown, ["by"],
                  RATIO_OR_MEASURE + ["limit", "aggregate", "weight", "plan", "unit"]),
    "series": (op_series, [], RATIO_OR_MEASURE + ["aggregate", "weight", "plan", "unit"]),
    "series_by": (op_series_by, ["by"],
                  RATIO_OR_MEASURE + ["limit", "aggregate", "weight", "unit"]),
    "crosstab": (op_crosstab, ["by", "stack_by", "measure"],
                 ["limit", "stack_limit", "aggregate", "unit"]),
    "rows": (op_rows, ["measure", "by"], ["plan", "limit", "type_column", "unit"]),
    "distribution": (op_distribution, ["measure"], ["by", "bins", "limit", "period", "unit"]),
    "pairs": (op_pairs, ["x", "y"], ["limit", "period"]),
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


def compute_figure(table, spec, seen_ids=()):
    """Check one figure's spec and compute it. Raises ValueError in plain words."""
    check_figure_spec(spec, seen_ids)
    return OPS[spec["op"]][0](table, spec)


def period_summary(table):
    info = table.date
    headline = info["latest_complete_period"]
    partial = [p for p in info["periods"] if headline and p > headline]
    return {"column": info["column"], "grain": info["headline_grain"],
            "headline_period": headline,
            "headline_period_display": period_display(headline),
            "prior_period": info["prior_period"],
            "excluded_partial_period": partial[0] if partial else None}


def figures_output(table, csv_path, figures):
    return {"source": {"file": os.path.basename(csv_path), "rows": len(table.rows)},
            "period": period_summary(table), "figures": figures}


def build_figures(csv_path, spec, treat_args, table=None):
    if not isinstance(spec, dict) or not isinstance(spec.get("figures"), list) \
            or not spec["figures"]:
        raise ValueError('The spec must be {"figures": [ ... ]} with at least one figure.')
    table = table or Table(csv_path, treat_args)
    figures = {}
    for figure_spec in spec["figures"]:
        figures[figure_spec["id"] if isinstance(figure_spec, dict) else None] = \
            compute_figure(table, figure_spec, figures)
    return figures_output(table, csv_path, figures)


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

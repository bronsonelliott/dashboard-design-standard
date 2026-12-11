#!/usr/bin/env python3
"""Read a CSV and report what kind of column each one is.

Usage:
    python3 profile_data.py data.csv [--treat "Column=kind" ...]

Prints one JSON profile to stdout. Later steps use it to aggregate correctly:
never add up a rate, never add up a point-in-time measure across periods.

This file is the ONE place that reads what each column is. suggest_layout.py
(which picks the dashboard) and compute_figures.py (which does the math) both
read columns through it, so they can never disagree about a column: a level
the layout shows as its latest value is never added up by the math.

Words in the column NAME decide each column's role (the word lists below,
which won a three-run test of ways to pick a dashboard). Values are used only for basic facts
(does it parse as a date or a number, how many different values) and as a
safety net. Each column gets one role:

    identifier, sequence      never a measure (Order ID, Line)
    date, calendar_part       the time axis, or a bare year/month number
    category, label, text     things to split or name rows by
    flow                      added up over time (sales, calls)
    pit                       point-in-time: a level, never added across
                              periods (headcount, balance, units on hand)
    rate                      never added up (margin %, discount, price)
    plan, actual              a plan/target/budget column and its actual

and one coarser "kind" for the math: identifier, date, category, text, flow,
point-in-time or rate (plan and actual are added up like a flow).

A numeric column no name check settles is "unclear". It then takes the
row-pattern reading: point-in-time if one category column appears once per
period (each account once per month), otherwise flow. The profile records
which check decided each column.

A person can correct a reading in a plain reply; that comes back here as
--treat "Amount=point-in-time" and is marked as an override. The role
follows the correction, so the layout and the math both use it.

Standard library only.
"""

import argparse
import calendar
import csv
import functools
import json
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta

# ---------------------------------------------------------------- word lists
# The name rules that won the layout test (see suggest_layout.py). Every word is
# compared in singular, lower case ("Sales" -> "sale"). Earlier lists win:
# a rate word beats a plan word, which beats a point-in-time word, and so on
# (see numeric_role). "amount", "value" and "total" on their own are in no
# list on purpose: they are settled by the row pattern instead.
DATE_WORDS = {"date", "day", "month", "week", "quarter", "year", "period", "time",
              "timestamp", "datetime", "start", "end", "created", "updated", "dt"}
ID_ENDING = {"id", "key", "code", "number", "no", "num", "uuid", "guid", "sku", "ref", "respondent"}
ID_ANYWHERE = {"zip", "postal", "postcode"}
SEQUENCE_NAMES = {"line", "seq", "sequence", "rank", "sort", "position", "row", "index"}

PLAN_WORDS = {"plan", "target", "budget", "forecast", "goal", "quota", "objective",
              "benchmark", "expected", "prior", "previous", "py", "ly"}
ACTUAL_WORDS = {"actual", "act", "current", "result"}

RATE_WORDS = {"rate", "pct", "percent", "percentage", "ratio", "margin", "discount",
              "share", "utilization", "utilisation", "grade", "score", "index",
              "average", "avg", "mean", "price", "nps", "csat", "satisfaction",
              "yield", "occupancy", "attrition", "turnover", "uptime", "availability",
              "accuracy", "latency", "duration", "wait", "tenure", "age", "per",
              "proportion", "fraction", "probability", "roi", "growth", "time",
              "length", "density", "median"}
PER_UNIT_MONEY = {"price", "cost", "value", "rate", "margin", "profit", "revenue", "sale"}
FLOW_MODIFIERS = {"new", "added", "add", "hired", "hire", "terminated", "churned",
                  "lost", "gained", "change", "flow", "net", "incoming", "outgoing"}
POINT_IN_TIME_WORDS = {"balance", "headcount", "employee", "fte", "staff", "inventory",
                       "stock", "onhand", "hand", "mrr", "arr", "seat", "subscriber",
                       "backlog", "outstanding", "receivable", "payable", "asset",
                       "liability", "equity", "cash", "debt", "loan", "recurring", "level",
                       "closing", "ending", "opening", "deposit", "aum",
                       "nav", "population", "capacity", "active", "open", "holding",
                       "customer", "member", "head"}
FLOW_WORDS = {"sale", "revenue", "profit", "cost", "quantity", "qty", "unit", "expense",
              "spend", "income", "order", "call", "session", "signup", "visit",
              "visitor", "click", "impression", "lead", "conversion", "ticket",
              "issue", "item", "count", "hour", "volume", "shipment", "transaction",
              "payment", "view", "download", "install", "trial", "booking",
              "purchase", "total", "claim", "incident", "return", "refund", "wage",
              "salary", "pay", "fee", "tax", "commission", "bonus"}
UNCLEAR_NAMES = {"amount", "value", "number", "metric", "measure", "total"}
# Rate words that measure time or size per thing: a rate unless the name also
# carries a unit that adds up ("Talk Time Minutes" is a flow).
SOFT_RATE = {"time", "age", "length", "wait", "duration", "median", "per", "tenure", "density"}
SUMMABLE_UNITS = {"total", "minute", "hour", "second", "count", "sum", "min", "hr"}
# Point-in-time words that lose to a flow word in the same name ("Customer Orders").
WEAK_PIT = {"customer", "employee", "member", "open", "active", "capacity", "head", "staff"}
NEVER_DIMENSION = {"email", "contact", "description", "comment", "note", "address",
                   "url", "phone", "name"}
# The words that make a plan or target column a comparison for profile users.
STRONG_PLAN = {"plan", "target", "budget", "forecast", "goal", "quota"}

# The math kind for each role. Plan and actual columns are added up like a flow.
KIND_OF_ROLE = {"identifier": "identifier", "sequence": "identifier",
                "date": "date", "calendar_part": "category",
                "category": "category", "label": "text", "text": "text",
                "flow": "flow", "plan": "flow", "actual": "flow", "unclear": "unclear",
                "pit": "point-in-time", "rate": "rate"}
# The role a --treat correction gives, by kind.
ROLE_OF_KIND = {"identifier": "identifier", "date": "date", "category": "category",
                "text": "text", "rate": "rate", "point-in-time": "pit", "flow": "flow"}

# Kinds a person may set with --treat.
ALLOWED_KINDS = ["identifier", "date", "category", "text",
                 "rate", "point-in-time", "flow"]

DATE_FORMATS = ["%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%Y-%m"]
CURRENCY_SYMBOLS = "$€£"

# Daily data counts a month (or quarter, or year) as complete once its last
# date is within this many days of the period's final day.
DAILY_PERIOD_TOLERANCE_DAYS = 6
# A week is complete only when the data reaches its last day, or the day before
# (weekly readings dated Saturday still close the week).
WEEKLY_PERIOD_TOLERANCE_DAYS = 1


def tolerance_days(period_grain):
    """How many days short of a period's edge daily data may stop and still count it."""
    return WEEKLY_PERIOD_TOLERANCE_DAYS if period_grain == "week" else DAILY_PERIOD_TOLERANCE_DAYS


# ------------------------------------------------------------- reading values
def read_table(path):
    """Return (header, rows). Rows are padded to the header's width and
    completely blank rows (including ',,,') are dropped."""
    with open(path, encoding="utf-8-sig", newline="") as handle:  # -sig drops a BOM
        raw_rows = list(csv.reader(handle))
    raw_rows = [row for row in raw_rows if any(cell.strip() for cell in row)]
    if not raw_rows:
        raise ValueError("The file is empty.")
    header = [cell.strip() for cell in raw_rows[0]]
    rows = []
    for raw in raw_rows[1:]:
        cells = [cell.strip() for cell in raw]
        cells += [""] * (len(header) - len(cells))
        rows.append(cells[:len(header)])
    if not rows:
        raise ValueError("The file has a header row but no data rows.")
    return header, rows


@functools.lru_cache(maxsize=None)  # a pure function of the text, and values repeat a lot
def parse_number(text):
    """Turn '$1,234.50', '(12)', '45%' or '0.3' into a float. None if not a number."""
    cleaned = text.replace(",", "").replace(" ", "").rstrip("%")
    for symbol in CURRENCY_SYMBOLS:
        cleaned = cleaned.replace(symbol, "")
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    if not re.fullmatch(r"-?(\d+(\.\d+)?|\.\d+)", cleaned):
        return None
    value = float(cleaned)
    return -value if negative else value


@functools.lru_cache(maxsize=None)  # a pure function of the text, and values repeat a lot
def parse_date(text):
    """Turn a date string into a date. None if it isn't one we recognise."""
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]", text):  # ISO date-time: keep the date part
        text = text[:10]
    for pattern in DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


# --------------------------------------------------------------- name checks
def words_in(name):
    """Split a column name into lower-case singular words: 'Order_ID' -> ['order', 'id']."""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    words = [w for w in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if w]
    return [singular(w) for w in words]


def singular(word):
    """'seats' -> 'seat'. Words like 'status', 'bonus' and 'class' are left alone."""
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def name_has_any(name, word_set):
    return any(word in word_set for word in words_in(name))



# -------------------------------------------------------------- value checks
def looks_like_codes(values):
    """True for same-length digit strings where at least one has a leading
    zero, like ZIP codes ('02134'). Those must stay text, not numbers."""
    if not all(v.isdigit() for v in values) or len(values) == 0:
        return False
    same_length = len({len(v) for v in values}) == 1
    return same_length and len(values[0]) >= 5 and any(v.startswith("0") for v in values)


# ------------------------------------------------------------ column reading
def read_roles(header, rows):
    """Decide each column's role from its NAME (the name rules). Values
    give only basic facts. Returns one dict per column with its role, the
    check that decided it, and the facts the layout picker uses."""
    cols = []
    for i, name in enumerate(header):
        values = [r[i] for r in rows if r[i] != ""]
        words = words_in(name)
        numbers = [parse_number(v) for v in values]
        is_numeric = bool(values) and all(n is not None for n in numbers)
        dates = bool(values) and all(parse_date(v) is not None for v in values)
        col = {"name": name, "index": i, "words": words, "numeric": is_numeric,
               "sum": sum(numbers) if is_numeric else 0.0,
               "numbers": numbers if is_numeric else [],
               "distinct": len(set(values)), "filled": len(values), "role": "text",
               "decided_by": "value pattern", "unclear": False}

        if len(words) == 1 and words[0] in SEQUENCE_NAMES and is_numeric:
            col.update(role="sequence", decided_by="name")
        elif words and (words[-1] in ID_ENDING or any(w in ID_ANYWHERE for w in words)):
            col.update(role="identifier", decided_by="name")
        elif is_numeric and looks_like_codes(values):
            # Safety net kept from the skill's first profiler: same-length
            # digit codes with a leading zero (ZIP codes) are never a measure.
            col.update(role="identifier", decided_by="value pattern",
                       numeric=False, sum=0.0, numbers=[])
        elif not is_numeric and dates:
            col["role"] = "date"
        elif is_numeric and name_has_any(name, DATE_WORDS) and not name_has_any(name, RATE_WORDS):
            col.update(role="calendar_part", decided_by="name")   # a bare year or month number
        elif not is_numeric:
            repeats = len(values) > 0 and col["distinct"] < len(values)
            col["role"] = "category" if repeats else "text"
            if col["role"] == "text" and values and col["distinct"] == len(values) \
                    and not name_has_any(name, NEVER_DIMENSION):
                col["role"] = "label"          # unique per row: a row label
        else:
            col["role"], col["decided_by"] = numeric_role(name, words, values, numbers)
        cols.append(col)
    return cols


def numeric_role(name, words, values, numbers):
    """(role, decided_by): rate / plan / actual / pit / flow / unclear, by
    name; a value check only as a guard."""
    hard = [w for w in words if w in RATE_WORDS and w not in SOFT_RATE]
    soft = [w for w in words if w in SOFT_RATE]
    if "%" in name or hard:
        return "rate", "name"
    if soft and not any(w in SUMMABLE_UNITS for w in words):
        return "rate", "name"
    if "unit" in words and any(w in PER_UNIT_MONEY for w in words):
        return "rate", "name"
    if name_has_any(name, PLAN_WORDS):
        return "plan", "name"
    if name_has_any(name, ACTUAL_WORDS):
        return "actual", "name"
    if name_has_any(name, FLOW_MODIFIERS):
        return "flow", "name"
    pit_hits = [w for w in words if w in POINT_IN_TIME_WORDS]
    if pit_hits and not (all(w in WEAK_PIT for w in pit_hits) and name_has_any(name, FLOW_WORDS)):
        return "pit", "name"
    if name_has_any(name, FLOW_WORDS) and not set(words) <= UNCLEAR_NAMES:
        return "flow", "name"
    # Guard only (not a name rule): a percent sign, or all values 0..1 with
    # decimals, is a rate even when the name says nothing.
    if any(v.endswith("%") for v in values):
        return "rate", "value range"
    if all(0 <= n <= 1 for n in numbers) and any(n != int(n) for n in numbers):
        return "rate", "value range"
    # Guard: an unrecognised name with a 0-100 scale and decimals is a rate.
    if not set(words) <= UNCLEAR_NAMES and numbers \
            and all(0 <= n <= 100 for n in numbers) \
            and any(n != int(n) for n in numbers) and max(numbers) > 1:
        return "rate", "value range"
    return "unclear", None


def month_label(text):
    day = parse_date(text) if text else None
    return None if day is None else (day.year, day.month)


def settle_unclear_roles(cols, rows):
    """Unclear numerics: point-in-time when one category column appears once
    per month (an entity), else flow. Safe direction: never sum a level.
    Returns the entity column's name, or None."""
    if not any(c["role"] == "unclear" for c in cols):
        return None
    date_col = next((c for c in cols if c["role"] == "date"), None)
    entity = None
    if date_col is not None:
        periods = [month_label(r[date_col["index"]]) for r in rows]
        for c in cols:
            if c["role"] not in ("category", "identifier", "label"):
                continue
            seen = {}
            ok = True
            multi = False
            for r, p in zip(rows, periods):
                v = r[c["index"]]
                if v == "" or p is None:
                    continue
                key = (p, v)
                if key in seen:
                    ok = False
                    break
                seen[key] = 1
            if ok and seen:
                per_val = {}
                for (p, v) in seen:
                    per_val.setdefault(v, set()).add(p)
                multi = any(len(s) >= 2 for s in per_val.values())
            if ok and multi:
                entity = c
                break
    for c in cols:
        if c["role"] == "unclear":
            c["role"] = "pit" if entity is not None else "flow"
            c["unclear"] = True
            c["decided_by"] = "row pattern (unclear)"
            c["entity"] = entity["name"] if entity is not None else None
    return entity["name"] if entity is not None else None


def column_roles(header, rows, treat_args=()):
    """Every column's role and kind, with the person's corrections applied.
    Both the layout picker and the figure calculator read columns here."""
    cols = read_roles(header, rows)
    settle_unclear_roles(cols, rows)
    for c in cols:
        c["kind"] = KIND_OF_ROLE[c["role"]]
        c["note"] = None
        if c["unclear"]:
            if c["role"] == "pit":
                c["note"] = ("Read as point-in-time because each %s appears once "
                             "per period. Reply with a correction if that is wrong."
                             % c["entity"])
            else:
                c["note"] = ("Read as flow because no entity appears once per "
                             "period. Reply with a correction if that is wrong.")
    apply_overrides(cols, treat_args)
    return cols


# ----------------------------------------------------------- dates and grain
def find_grain(dates):
    """Name the spacing of the data: day, month, quarter or year."""
    distinct = sorted(set(dates))
    gaps = [(b - a).days for a, b in zip(distinct, distinct[1:])]
    if gaps and all(28 <= g <= 31 for g in gaps):
        return "month"
    if gaps and all(89 <= g <= 92 for g in gaps):
        return "quarter"
    if gaps and all(365 <= g <= 366 for g in gaps):
        return "year"
    # With gaps (a missing month) or a single date, the spacing says nothing.
    # Dates that all sit on the 1st, or all on a month's last day, are months.
    if distinct and all(d.day == 1 for d in distinct):
        return "month"
    if distinct and all(d == period_end(d, "month") for d in distinct):
        return "month"
    return "day"


def period_label(day, grain):
    """The period a date falls in, as text that sorts in time order:
    '2025-11-03' (day), '2025-W45' (ISO week), '2025-11', '2025-Q4', '2025'."""
    if grain == "day":
        return day.isoformat()
    if grain == "week":
        year, week, _ = day.isocalendar()
        return "%d-W%02d" % (year, week)
    if grain == "year":
        return str(day.year)
    if grain == "quarter":
        return "%d-Q%d" % (day.year, (day.month - 1) // 3 + 1)
    return "%d-%02d" % (day.year, day.month)


def period_end(day, grain):
    """The last calendar day of the day, week, month, quarter or year that holds day."""
    if grain == "day":
        return day
    if grain == "week":
        return day + timedelta(days=7 - day.isoweekday())
    month = {"month": day.month, "quarter": (day.month - 1) // 3 * 3 + 3,
             "year": 12}[grain]
    return date(day.year, month, calendar.monthrange(day.year, month)[1])


def last_period_is_complete(last_day, data_grain, period_grain):
    """Is the period (at period_grain) holding the data's last date complete?
    Data already at the period's grain: always. Daily data: yes once it is
    within the final days of the period, so a quiet last day doesn't make it
    partial. Monthly or quarterly data viewed at a coarser grain: yes once
    the last row is in the period's final month (December for a year)."""
    if data_grain == period_grain:
        return True
    end = period_end(last_day, period_grain)
    if data_grain == "day":
        return (end - last_day).days <= tolerance_days(period_grain)
    last_month = last_day.month
    if data_grain == "quarter":
        last_month = (last_month - 1) // 3 * 3 + 3
    return last_month == end.month


def period_start(day, grain):
    """The first calendar day of the day, week, month, quarter or year that holds day."""
    if grain == "day":
        return day
    if grain == "week":
        return day - timedelta(days=day.isoweekday() - 1)
    month = {"month": day.month, "quarter": (day.month - 1) // 3 * 3 + 1,
             "year": 1}[grain]
    return date(day.year, month, 1)


def first_period_is_complete(first_day, data_grain, period_grain):
    """Is the period (at period_grain) holding the data's first date complete
    at its start? The mirror of last_period_is_complete: daily data must begin
    within the first days of the period, so a file starting on 15 Jan does not
    count January. Coarser rows must begin in the period's first month."""
    if data_grain == period_grain:
        return True
    start = period_start(first_day, period_grain)
    if data_grain == "day":
        return (first_day - start).days <= tolerance_days(period_grain)
    first_month = first_day.month
    if data_grain == "quarter":
        first_month = (first_month - 1) // 3 * 3 + 1
    return first_month == start.month


def complete_periods(periods, first_day, last_day, data_grain, period_grain):
    """The sorted period labels (at period_grain) that are complete: the first
    one is dropped when the data starts partway in, the last when it ends early.
    One place for the rule, used by the profile and by compute_figures."""
    complete = list(periods)
    if complete and not last_period_is_complete(last_day, data_grain, period_grain):
        complete = complete[:-1]
    # A lone period is kept even if it started late: dropping it would leave
    # nothing to show. The rule exists so a half period never becomes the
    # prior period in a comparison.
    if len(complete) > 1 and complete[0] == periods[0] and \
            not first_period_is_complete(first_day, data_grain, period_grain):
        complete = complete[1:]
    return complete


def describe_dates(columns, rows):
    """Find the first date column and describe its grain and periods.
    Returns (date_info, period_per_row). period_per_row is None without dates."""
    empty = {"column": None, "grain": None, "headline_grain": None,
             "periods": [], "latest_complete_period": None, "prior_period": None}
    for index, entry in enumerate(columns):
        if entry["kind"] == "date":
            break
    else:
        return empty, None

    parsed = [parse_date(row[index]) if row[index] else None for row in rows]
    dates = [d for d in parsed if d is not None]
    grain = find_grain(dates)
    headline_grain = grain if grain in ("month", "quarter", "year") else "month"
    period_per_row = [period_label(d, headline_grain) if d else None for d in parsed]

    periods = sorted({p for p in period_per_row if p})
    complete = complete_periods(periods, min(dates), max(dates), grain, headline_grain)
    info = {"column": entry["name"], "grain": grain, "headline_grain": headline_grain,
            "periods": periods,
            "latest_complete_period": complete[-1] if complete else None,
            "prior_period": complete[-2] if len(complete) >= 2 else None}
    return info, period_per_row


# --------------------------------------------------------------- the entity
def repeats_once_per_period(values, period_per_row):
    """True when no value appears twice in the same period, and at least one
    value shows up in 2+ periods (each account once per month)."""
    seen = Counter()
    periods_of = {}
    for value, period in zip(values, period_per_row):
        if value == "" or period is None:
            continue
        seen[(period, value)] += 1
        periods_of.setdefault(value, set()).add(period)
    if not seen or max(seen.values()) > 1:
        return False
    return any(len(periods) >= 2 for periods in periods_of.values())


def find_entity(columns, rows, period_per_row):
    """The first category or identifier column that repeats once per period."""
    if period_per_row is None:
        return None
    for index, entry in enumerate(columns):
        if entry["kind"] not in ("category", "identifier"):
            continue
        values = [row[index] for row in rows]
        if repeats_once_per_period(values, period_per_row):
            return {"column": entry["name"], "repeats_once_per_period": True}
    return None


# ------------------------------------------------------------------ overrides
def find_column_name(names, wanted):
    """The file's own spelling of a column name: an exact match first, then
    one that differs only by case. None when there is no such column."""
    wanted = str(wanted)
    if wanted in names:
        return wanted
    for name in names:
        if name.lower() == wanted.lower():
            return name
    return None


def apply_overrides(columns, treat_args):
    """Apply each 'Column=kind' correction. Raises ValueError on a bad one."""
    for text in treat_args:
        if "=" not in text:
            raise ValueError('--treat needs the form "Column=kind", got "%s".' % text)
        wanted, kind = text.rsplit("=", 1)
        kind = kind.strip().lower()
        if kind not in ALLOWED_KINDS:
            raise ValueError('"%s" is not a kind I know. Use one of: %s.'
                             % (kind, ", ".join(ALLOWED_KINDS)))
        names = [c["name"] for c in columns]
        found = find_column_name(names, wanted.strip())
        if found is None:
            raise ValueError('--treat names a column that is not in the file: "%s".'
                             % wanted)
        entry = columns[names.index(found)]
        if entry["kind"] != kind:
            # A plan column corrected to "flow" stays a plan: its kind is already flow.
            entry["role"] = ROLE_OF_KIND[kind]
        entry.update(kind=kind, decided_by="override", unclear=False,
                     note="Set by your correction.")


# ---------------------------------------------------------------- comparisons
def find_comparisons(columns, date_info):
    """List the comparisons the data can support, or say why there are none."""
    available = []
    if date_info["prior_period"]:
        available.append({"type": "prior period",
                          "periods": "%s vs %s" % (date_info["latest_complete_period"],
                                                   date_info["prior_period"])})
    for entry in columns:
        if entry["role"] == "plan":
            available.append({"type": "plan or target", "column": entry["name"]})
    if available:
        return {"available": available, "summary": "available", "reason": None}
    if date_info["column"] is None:
        reason = ("The data has no date column and no plan, target, budget, "
                  "forecast or goal column.")
    else:
        reason = ("The data has fewer than two complete periods and no plan, "
                  "target, budget, forecast or goal column.")
    return {"available": [], "summary": "no comparison available", "reason": reason}


# ---------------------------------------------------------------- the profile
def build_profile(path, treat_args):
    header, rows = read_table(path)
    return profile_rows(header, rows, treat_args)


def profile_rows(header, rows, treat_args):
    """The profile of a table that has already been read."""
    columns = column_roles(header, rows, treat_args)
    date_info, period_per_row = describe_dates(columns, rows)
    entity = find_entity(columns, rows, period_per_row)

    return {
        "rows": len(rows),
        "columns": [{"name": c["name"], "kind": c["kind"], "role": c["role"],
                     "decided_by": c["decided_by"], "unclear": c["unclear"],
                     "note": c["note"]} for c in columns],
        "date": date_info,
        "entity": entity,
        "comparisons": find_comparisons(columns, date_info),
    }


def main():
    parser = argparse.ArgumentParser(description="Report each CSV column's kind.")
    parser.add_argument("csv_file")
    parser.add_argument("--treat", action="append", default=[], metavar="COL=KIND",
                        help='correct a reading, e.g. --treat "Amount=point-in-time"')
    args = parser.parse_args()
    try:
        profile = build_profile(args.csv_file, args.treat)
    except (OSError, UnicodeDecodeError, csv.Error) as problem:
        sys.exit("Could not read %s: %s" % (args.csv_file, problem))
    except ValueError as problem:
        sys.exit(str(problem))
    print(json.dumps(profile, indent=2))


if __name__ == "__main__":
    main()

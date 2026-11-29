#!/usr/bin/env python3
"""Read a CSV and report what kind of column each one is.

Usage:
    python3 profile_data.py data.csv [--treat "Column=kind" ...]

Prints one JSON profile to stdout. Later steps use it to aggregate correctly:
never add up a rate, never add up a point-in-time measure across periods.

Every column goes through the same ordered checks, first match wins:
    identifier, date, rate, point-in-time, flow, then unclear.
A column is "unclear" only when no name or value-range check decides it.
It then takes the row-pattern reading: point-in-time if the same entity
repeats once per period (each account once per month), otherwise flow.
The profile records which check decided each column.

A person can correct a reading in a plain reply; that comes back here as
--treat "Amount=point-in-time" and is marked as an override.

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
from datetime import date, datetime

# ---------------------------------------------------------------- word lists
# Words are compared in singular form ("sales" -> "sale", "seats" -> "seat").
# "amount" is deliberately in none of these lists: it is the classic unclear
# column, so it is settled by the row pattern instead of by its name.
RATE_WORDS = {"rate", "pct", "percent", "ratio", "margin", "discount",
              "share", "utilization", "utilisation"}
POINT_IN_TIME_WORDS = {"balance", "headcount", "inventory", "mrr", "arr",
                       "seat", "outstanding", "stock"}
FLOW_WORDS = {"sale", "revenue", "profit", "cost", "quantity", "unit"}
PLAN_WORDS = {"plan", "target", "budget", "forecast", "goal"}
ID_ENDING_WORDS = {"id", "key", "code", "number", "no", "num"}
ID_ANYWHERE_WORDS = {"zip", "postal", "postcode"}

# Kinds a person may set with --treat.
ALLOWED_KINDS = ["identifier", "date", "category", "text",
                 "rate", "point-in-time", "flow"]

DATE_FORMATS = ["%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%Y-%m"]
CURRENCY_SYMBOLS = "$€£"

# Daily data counts a month (or quarter, or year) as complete once its last
# date is within this many days of the period's final day.
DAILY_PERIOD_TOLERANCE_DAYS = 6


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


def name_says_identifier(name):
    words = words_in(name)
    if not words:
        return False
    return words[-1] in ID_ENDING_WORDS or any(w in ID_ANYWHERE_WORDS for w in words)


# -------------------------------------------------------------- value checks
def looks_like_codes(values):
    """True for same-length digit strings where at least one has a leading
    zero, like ZIP codes ('02134'). Those must stay text, not numbers."""
    if not all(v.isdigit() for v in values) or len(values) == 0:
        return False
    same_length = len({len(v) for v in values}) == 1
    return same_length and len(values[0]) >= 5 and any(v.startswith("0") for v in values)


def values_look_like_identifier(values):
    """Text that is unique on every row, or digit codes with leading zeros."""
    if looks_like_codes(values):
        return True
    # Cheap checks first: it must be unique on every row.
    if len(values) < 2 or len(set(values)) != len(values):
        return False
    if not all(parse_number(v) is None for v in values):
        return False
    all_dates = all(parse_date(v) is not None for v in values)  # unique dates are dates
    return not all_dates


def any_percent_sign(cells):
    """True when any cell ends with a percent sign ('45%')."""
    return any(cell.endswith("%") for cell in cells)


def value_range_says_rate(raw_values, numbers):
    """A percent sign, or every value between 0 and 1 with some decimals."""
    if any_percent_sign(raw_values):
        return True
    in_range = all(0 <= n <= 1 for n in numbers)
    has_decimals = any(n != int(n) for n in numbers)
    return in_range and has_decimals


# ------------------------------------------------------------ column reading
def read_column(name, values):
    """Run the ordered checks on one column. Returns a dict with the kind and
    the deciding check. Numeric columns no check can settle come back as kind
    'unclear' with decided_by None; the row pattern settles them later."""
    filled = [v for v in values if v != ""]
    entry = {"name": name, "kind": "text", "decided_by": "value pattern",
             "unclear": False, "note": None, "is_numeric": False}
    if not filled:
        return entry

    # 1. identifier
    if name_says_identifier(name):
        entry.update(kind="identifier", decided_by="name")
        return entry
    long_text = sum(len(v) for v in filled) / len(filled) > 40
    if not long_text and values_look_like_identifier(filled):
        entry.update(kind="identifier", decided_by="value pattern")
        return entry

    # 2. date
    if all(parse_date(v) is not None for v in filled):
        entry.update(kind="date")
        return entry

    # Not numeric: a category if the text repeats, otherwise plain text.
    numbers = [parse_number(v) for v in filled]
    if any(n is None for n in numbers):
        repeats = len(set(filled)) < len(filled)
        entry["kind"] = "category" if repeats and not long_text else "text"
        return entry

    entry["is_numeric"] = True
    # 3. rate   4. point-in-time   5. flow   (name first, then value range for rates)
    if "%" in name or name_has_any(name, RATE_WORDS):
        entry.update(kind="rate", decided_by="name")
    elif value_range_says_rate(filled, numbers):
        entry.update(kind="rate", decided_by="value range")
    elif name_has_any(name, POINT_IN_TIME_WORDS):
        entry.update(kind="point-in-time", decided_by="name")
    elif name_has_any(name, FLOW_WORDS):
        entry.update(kind="flow", decided_by="name")
    else:
        # 6. unclear: settled later by the row pattern.
        entry.update(kind="unclear", decided_by=None)
    return entry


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
    if grain == "year":
        return str(day.year)
    if grain == "quarter":
        return "%d-Q%d" % (day.year, (day.month - 1) // 3 + 1)
    return "%d-%02d" % (day.year, day.month)


def period_end(day, grain):
    """The last calendar day of the month, quarter or year that holds day."""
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
        return (end - last_day).days <= DAILY_PERIOD_TOLERANCE_DAYS
    last_month = last_day.month
    if data_grain == "quarter":
        last_month = (last_month - 1) // 3 * 3 + 3
    return last_month == end.month


def period_start(day, grain):
    """The first calendar day of the month, quarter or year that holds day."""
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
        return (first_day - start).days <= DAILY_PERIOD_TOLERANCE_DAYS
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


def settle_unclear(columns, entity):
    """Give each 'unclear' column the row-pattern reading, and say so."""
    for entry in columns:
        if entry["kind"] != "unclear":
            continue
        entry["decided_by"] = "row pattern (unclear)"
        entry["unclear"] = True
        if entity:
            entry["kind"] = "point-in-time"
            entry["note"] = ("Read as point-in-time because each %s appears once "
                             "per period. Reply with a correction if that is wrong."
                             % entity["column"])
        else:
            entry["kind"] = "flow"
            entry["note"] = ("Read as flow because no entity appears once per "
                             "period. Reply with a correction if that is wrong.")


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
        if entry["is_numeric"] and name_has_any(entry["name"], PLAN_WORDS):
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
    columns = [read_column(name, [row[i] for row in rows])
               for i, name in enumerate(header)]

    date_info, period_per_row = describe_dates(columns, rows)
    entity = find_entity(columns, rows, period_per_row)
    settle_unclear(columns, entity)
    apply_overrides(columns, treat_args)

    return {
        "rows": len(rows),
        "columns": [{"name": c["name"], "kind": c["kind"],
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

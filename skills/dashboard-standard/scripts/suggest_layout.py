#!/usr/bin/env python3
"""Choose the default dashboard layout from the data, the same way every time.

Usage:
    python3 suggest_layout.py data.csv [--grain month|quarter|year]
        [--treat "Column=kind" ...] --spec-out spec.json --layout-out layout.json
        [--picks-out picks.json]

Why this exists: the same sheet should give the same dashboard on every run,
in any model. So code decides which key figures and which charts to show, and
the AI uses them unchanged unless the person explicitly asks for something else.

The picker won a test of three ways to choose a dashboard, run three times
on 13 real and invented files with a fixed answer key ("name rules": 111 of
120 on average, against 66 for this script's first rules). Words in the
column names decide what each column is, through
profile_data.py, the same reading compute_figures.py uses. Then fixed rules
map those roles to displays from references/chart-guide.md:

  - A financial statement (a row-type column, or Total lines in a label
    column) is never added up: its key figures are single rows (Net Sales,
    Net Income), its panels a statement table, variance bars and bars.
  - Otherwise the main measure is the first flow by name (revenue, sales,
    total, amount, ...), or a strong point-in-time measure (MRR, balance,
    headcount, inventory) when there is no revenue or sales flow.
  - Key figures, at most 4: the main measure against its plan or the prior
    period; attainment and the plan when a plan column exists; profit and
    margin; a funnel conversion (signups / sessions); distinct orders; a
    weighted rate; other flows and levels; a year-over-year filler.
  - Panels, at most 3: the trend (a line, or bars with a plan line), a
    breakdown by the best category, variance bars against plan, a ranked list
    of named items, a conversion or rate by category (dots), a histogram of
    order sizes, a treemap or stacked bars for the mix, small multiples for a
    level by category, and a scatter when two measures may move together.

It can write three files:
  picks.json   the picker's own choices, in the test's format (--picks-out,
               or --out, which is what the test's scorer passes).
  spec.json    the same choices as a spec for compute_figures.py.
  layout.json  {"kpis": [figure ids, in order],
                "panels": [{"figure": id, "chart": chart type, "role": ...,
                            "picked": the picker's chart,
                            "fallback": why it is drawn differently}, ...],
                "notes": [what was read, and anything left out]}
check_page.py --layout layout.json then checks the finished page against it.

One drawing rule is added after the pick: a trend line with 6 or fewer points
is drawn as bars (kept from this script's first rules).

Every pick is computed once here, so the layout never names a figure the math
cannot produce. A pick the math refuses is left out and named in "notes". A
chart the starter page cannot draw falls back to bars (or one number), and
the panel's "fallback" says so, for the page to show.

The grain is optional. Without it, key figures use the profile's headline
grain and a trend uses the picker's grain (day or week for a short daily
file). With it, every figure uses that grain. A file with no date column gets
no grain at all.

The same input always gives byte-identical files. Standard library only.
"""

import argparse
import csv
import json
import re
import sys

import compute_figures  # lives next to this script
import profile_data     # lives next to this script
from profile_data import NEVER_DIMENSION, PLAN_WORDS, STRONG_PLAN, name_has_any as has

# ------------------------------------------------------------- picker rules
# Column roles come from profile_data.py. These lists only rank and group.

# Funnel stage of a count flow (higher = further down the funnel).
FUNNEL_STAGE = {"opportunity": 3.5, "impression": 0, "view": 0, "pageview": 0,
                "visit": 1, "session": 1, "visitor": 1,
                "click": 2,
                "call": 3, "lead": 3, "ticket": 3, "trial": 3, "inquiry": 3,
                "signup": 4, "order": 4, "purchase": 4, "conversion": 4,
                "booking": 4, "download": 4, "install": 4}

# Flow ranking: which flow is the main measure. Earlier wins.
MAIN_FLOW_ORDER = ["revenue", "sale", "total", "amount", "income", "spend", "expense",
                   "cost", "profit"]
# Dimension ranking for breakdowns. Earlier wins.
DIMENSION_ORDER = ["region", "territory", "channel", "product", "segment", "category",
                   "department", "country", "plan", "industry", "shift", "store",
                   "site", "branch", "team", "source", "type", "state", "city",
                   "customer", "status"]
ROW_TYPE_WORDS = {"type", "kind", "level", "class", "category"}
ROW_TYPE_PREFIX = {"row", "line", "account", "record", "entry"}
LABEL_WORDS = ["account", "item", "description", "label", "caption", "name", "line"]

# Statement row labels worth a KPI, one group per KPI, best phrase first.
STATEMENT_KPI_GROUPS = [
    ["net sales", "net revenue", "total revenue", "revenue", "total sales", "sales",
     "gross sales"],
    ["gross profit", "gross margin"],
    ["operating profit", "operating income", "ebit", "ebitda"],
    ["net income", "net profit", "net earnings", "net loss"],
    ["total operating expenses", "operating expenses", "total expenses"],
]

STRONG_PIT = {"mrr", "arr", "balance", "headcount", "inventory", "hand", "stock"}
MAX_KPIS, MAX_PANELS = 4, 3
DISTINCT_LOW, DISTINCT_HIGH = 2, 40


# ------------------------------------------------------------ date facts
def date_facts(date_col, rows):
    idx = date_col["index"]
    parse_date = profile_data.parse_date
    days = sorted({parse_date(r[idx]) for r in rows if r[idx] and parse_date(r[idx])})
    if not days:
        return {"grain": "month", "periods": 0}
    gaps = [(b - a).days for a, b in zip(days, days[1:])]
    if gaps and all(28 <= g <= 31 for g in gaps):
        data_grain = "month"
    elif gaps and all(89 <= g <= 92 for g in gaps):
        data_grain = "quarter"
    elif gaps and all(365 <= g <= 366 for g in gaps):
        data_grain = "year"
    elif all(d.day == 1 for d in days):
        data_grain = "month"
    else:
        data_grain = "day"
    span = (days[-1] - days[0]).days
    if data_grain != "day":
        grain = data_grain
    elif span <= 45:
        grain = "day"
    elif span <= 120:
        grain = "week"
    else:
        grain = "month"
    if grain == "day":
        periods = len(days)
    elif grain == "week":
        periods = len({d.isocalendar()[:2] for d in days})
    elif grain == "month":
        periods = len({(d.year, d.month) for d in days})
    elif grain == "quarter":
        periods = len({(d.year, (d.month - 1) // 3) for d in days})
    else:
        periods = len({d.year for d in days})
    return {"grain": grain, "periods": periods}


def has_running_totals(cols):
    """Safety net for a statement: some rows equal the sum of the rows just
    above them (a subtotal with no type column). Two such rows in one column."""
    for c in cols:
        if not c["numeric"] or c["role"] in ("sequence", "rate", "calendar_part"):
            continue
        v = c["numbers"]
        hits = 0
        for i in range(2, len(v)):
            if v[i] == 0:
                continue
            total = 0.0
            for j in range(i - 1, max(-1, i - 31), -1):
                total += v[j]
                if i - j >= 2 and abs(total - v[i]) <= 0.01 * abs(v[i]):
                    hits += 1
                    break
        if hits >= 2:
            return True
    return False


# ---------------------------------------------------------------- ranking
def rank_by(names_cols, order):
    """Stable sort of columns by the first vocabulary word they contain."""
    def key(c):
        for pos, w in enumerate(order):
            if w in c["words"]:
                return pos
        return len(order)
    return sorted(names_cols, key=key)


def dimension_rank(c):
    for pos, w in enumerate(DIMENSION_ORDER):
        if w in c["words"]:
            return pos
    return len(DIMENSION_ORDER)


def part_within_whole(part, whole):
    """Basic value fact: the part is never above the whole on 95% of rows."""
    pairs = [(p, w) for p, w in zip(part["numbers"], whole["numbers"])]
    if not pairs:
        return False
    ok = sum(1 for p, w in pairs if p <= w)
    return ok >= 0.95 * len(pairs) and part["sum"] <= whole["sum"]


def funnel_stage(c):
    for w in c["words"]:
        if w in FUNNEL_STAGE:
            return FUNNEL_STAGE[w]
    return None


def similar_size(a, b):
    """Basic value fact: a plan and its base are the same order of magnitude."""
    x, y = abs(a["sum"]), abs(b["sum"])
    return x > 0 and y > 0 and 0.1 <= x / y <= 10


def base_for_plan(plan_col, candidates):
    """The measure a plan column is the plan OF: a column whose non-plan
    words sit inside the plan column's words (Sales / Sales Quota), else an
    'actual'-named column, else the first candidate."""
    plan_words = [w for w in plan_col["words"] if w not in PLAN_WORDS]
    for c in candidates:
        cw = [w for w in c["words"]]
        if cw and plan_words and set(cw) <= set(plan_words) and c["role"] in ("flow", "actual", "pit") \
                and similar_size(c, plan_col):
            return c
    for c in candidates:
        if c["role"] == "actual" and similar_size(c, plan_col):
            return c
    if set(plan_col["words"]) & STRONG_PLAN:
        for c in candidates:
            if c["role"] in ("flow", "pit") and similar_size(c, plan_col):
                return c
    return None


# ----------------------------------------------------------------- picking
def pick(header, rows, treat_args=()):
    """The picker's choices for one table, in the test's picks format."""
    cols = profile_data.column_roles(header, rows, treat_args)
    by_role = lambda role: [c for c in cols if c["role"] == role]
    dates = by_role("date")
    date_col = dates[0] if dates else None
    nrows = len(rows)

    flows = rank_by(by_role("flow"), MAIN_FLOW_ORDER)
    # profit-like flows after revenue-like: MAIN_FLOW_ORDER already does that.
    pits = by_role("pit")
    rates = by_role("rate")
    plans = by_role("plan")
    actuals = by_role("actual")
    # Guard added on top of the name rules: "name" alone does not rule a column
    # out. A category repeats across rows by definition, so "Product Name" with
    # a few values is a real breakdown; a name unique to each row is a label,
    # never a category. Contact, email and the other words still rule it out.
    cats = [c for c in cols if c["role"] == "category"
            and DISTINCT_LOW <= c["distinct"] <= DISTINCT_HIGH
            and not has(c["name"], NEVER_DIMENSION - {"name"})]
    cats = sorted(cats, key=dimension_rank)
    idents = by_role("identifier")
    labels = by_role("label")

    facts = date_facts(date_col, rows) if date_col else None
    has_periods = date_col is not None and facts["periods"] >= 2

    # ---- statement mode: a row-type column, or subtotal labels in a label column
    def holds_totals(c):
        seen = {r[c["index"]].lower() for r in rows}
        return bool(seen & {"total", "subtotal", "detail", "sub total", "grand total"})
    row_type = next((c for c in cols if c["role"] == "category"
                     and any(w in ROW_TYPE_WORDS for w in c["words"])
                     and (any(w in ROW_TYPE_PREFIX for w in c["words"])
                          or holds_totals(c))), None)
    label_col = None
    for want in LABEL_WORDS:
        label_col = next((c for c in cols if want in c["words"]
                          and c["role"] in ("label", "text", "category")), None)
        if label_col:
            break
    if label_col is None and labels:
        label_col = labels[0]
    statement = False
    if row_type is not None and label_col is not None:
        statement = True
    elif label_col is not None:
        total_vals = [r[label_col["index"]].lower() for r in rows]
        if any(re.search(r"\btotal\b|\bsubtotal\b", v) for v in total_vals):
            statement = True
        elif label_col["role"] == "label" and date_col is None and has_running_totals(cols):
            statement = True
    if statement:
        return pick_statement(cols, rows, row_type, label_col, plans, actuals,
                              flows, rates, pits, date_col)

    # ---- the main measure
    strong = [c for c in pits if set(c["words"]) & STRONG_PIT]
    main = flows[0] if flows else (pits[0] if pits else None)
    if strong and not any(has(c["name"], {"revenue", "sale"}) for c in flows):
        main = strong[0]
    plan_of = {}
    for p in plans:
        base = base_for_plan(p, flows + pits + actuals)
        if base is not None and base["name"] not in plan_of:
            plan_of[base["name"]] = p
    main_plan = plan_of.get(main["name"]) if main else None
    if main is None and actuals and plans:
        main = actuals[0]
        main_plan = plans[0]

    grain = facts["grain"] if facts else None
    weight = main if (main is not None and main["role"] == "flow") else None
    count_flows = [c for c in flows if funnel_stage(c) is not None]
    if count_flows:
        weight = sorted(count_flows, key=funnel_stage)[0]

    # funnel ratio: outcome / base, by stage
    funnel = None
    staged = sorted(count_flows, key=funnel_stage)
    for base in staged:
        for outcome in reversed(staged):
            if funnel_stage(outcome) > funnel_stage(base) and part_within_whole(
                    outcome, base):
                funnel = (outcome, base)
                break
        if funnel:
            break

    def rate_measure(rate_col):
        if weight is not None:
            return {"op": "weighted_average", "column": rate_col["name"],
                    "weight": weight["name"]}
        return None

    prior = "prior_period" if has_periods else None

    # ------------------------------------------------------------- KPIs
    kpis = []

    def add(m):
        if m not in kpis:
            kpis.append(m)

    def measure_for(c, compare="auto"):
        if c["role"] == "pit":
            m = {"op": "latest", "column": c["name"]}
        else:
            m = {"op": "sum", "column": c["name"]}
        if compare == "auto":
            plan = plan_of.get(c["name"])
            compare = {"plan": plan["name"]} if plan else prior
        if compare is not None:
            m["compare"] = compare
        return m

    txn = any(c["distinct"] == nrows for c in idents) and nrows > 1
    revenue_flow = next((c for c in flows if has(c["name"], {"revenue", "sale"})), None)
    profit_flow = next((c for c in flows if "profit" in c["words"]), None)
    if main is not None:
        add(measure_for(main))
    if main is not None and main_plan is not None:
        add({"op": "ratio", "numerator": main["name"], "denominator": main_plan["name"],
             "label": "Attainment vs plan"})
        add({"op": "sum", "column": main_plan["name"], "label": "Plan"})
    if revenue_flow and profit_flow:
        add(measure_for(profit_flow))
        add({"op": "ratio", "numerator": profit_flow["name"],
             "denominator": revenue_flow["name"], "label": "Margin"})
    if funnel is not None:
        add({"op": "ratio", "numerator": funnel[0]["name"],
             "denominator": funnel[1]["name"], "compare": prior})
    order_id = next((c for c in idents if has(c["name"], {"order", "invoice",
                     "transaction", "ticket"})), None)
    if order_id is not None and flows:
        add({"op": "count_distinct", "column": order_id["name"], "label": "Orders",
             "compare": prior})
    if rates and weight is not None:
        for r in rates:
            add(dict(rate_measure(r), compare=prior) if prior else rate_measure(r))
    if order_id is None and (txn or date_col is None):
        add({"op": "count_rows", "label": "Records"})
    for c in flows:
        if c is not main:
            add(measure_for(c))
    for c in pits:
        if c is not main:
            add(measure_for(c))
    # average of a flow at row grain (average order value) for transaction data
    if txn and main is not None and main["role"] == "flow":
        add({"op": "average", "column": main["name"], "label": "Average per row"})
    # fillers (cost nothing, only used if the list is short)
    if main is not None and has_periods and facts["grain"] == "month" and facts["periods"] >= 13:
        m = measure_for(main, "prior_year")
        add(m)
    if main is None:
        add({"op": "count_rows"})
    for c in cats[:2]:
        add({"op": "count_distinct", "column": c["name"]})
    kpis = kpis[:MAX_KPIS]

    # ------------------------------------------------------------ panels
    panels = []

    def addp(p):
        if p not in panels:
            panels.append(p)

    def in_period(m, **extra):
        p = {"by": "period", "grain": grain, "measure": m}
        p.update(extra)
        return p

    def plain(c, compare=None):
        m = {"op": "latest" if c["role"] == "pit" else "sum", "column": c["name"]}
        if compare:
            m["compare"] = compare
        return m

    # a long list of named items (one row per product/store/...): ranked bars
    long_dim = next((c for c in cols if c["role"] in ("label", "category")
                     and c["distinct"] > DISTINCT_HIGH and c["distinct"] >= 0.1 * nrows
                     and not has(c["name"], NEVER_DIMENSION - {"name"})
                     and not has(c["name"], {"email", "phone", "address", "url"})), None)
    c1 = cats[0] if cats else None
    # hierarchy: child named "sub" + parent
    child = None
    if c1 is not None:
        joined = "".join(c1["words"])
        child = next((c for c in cats if "".join(c["words"]) == "sub" + joined), None)
    others = [c for c in cats if c is not c1 and c is not child]
    c2 = others[0] if others else None

    if main is not None:
        if has_periods:
            if main_plan is not None:
                addp(dict(chart="combo_bar_line", **in_period(
                    plain(main, {"plan": main_plan["name"]}))))
            else:
                addp(dict(chart="line", **in_period(plain(main))))
        if c1 is not None:
            if main_plan is not None:
                addp({"chart": "deviation_bars", "by": c1["name"],
                      "measure": plain(main, {"plan": main_plan["name"]})})
            addp({"chart": "bars", "by": c1["name"], "measure": plain(main)})
        if long_dim is not None and main["role"] in ("flow", "pit"):
            addp({"chart": "bars", "by": long_dim["name"], "measure": plain(main)})
        # rate or funnel conversion by the main dimension
        if c1 is not None and funnel is not None:
            addp({"chart": "dots", "by": c1["name"],
                  "measure": {"op": "ratio", "numerator": funnel[0]["name"],
                              "denominator": funnel[1]["name"]}})
        elif c1 is not None and rates and weight is not None:
            addp({"chart": "dots", "by": c1["name"], "measure": rate_measure(rates[0])})
        if txn and main["role"] == "flow":
            addp({"chart": "histogram", "by": None,
                  "measure": {"op": "value", "column": main["name"]}})
        # composition
        if child is not None and main["role"] == "flow":
            addp({"chart": "treemap", "by": child["name"], "measure": plain(main)})
        elif c2 is not None and main["role"] == "flow" and c1 is not None:
            if c2["distinct"] <= 12:
                addp({"chart": "stacked_bars", "by": c1["name"], "stack_by": c2["name"],
                      "measure": plain(main)})
            else:
                addp({"chart": "treemap", "by": c2["name"], "measure": plain(main)})
        elif c1 is not None and has_periods and main["role"] == "pit":
            addp(dict(chart="small_multiples", series_by=c1["name"],
                      **in_period(plain(main))))
        elif c1 is not None and has_periods:
            addp(dict(chart="small_multiples", series_by=c1["name"],
                      **in_period(plain(main))))
        if not has_periods and c1 is None and main is not None:
            addp({"chart": "histogram", "by": None,
                  "measure": {"op": "value", "column": main["name"]}})
        # a second numeric: scatter
        if len(panels) < MAX_PANELS:
            pair = None
            if funnel is not None:
                pair = (funnel[1], funnel[0])
            elif rates and main["role"] == "flow":
                pair = (main, rates[0])
            elif len(flows) >= 2:
                a, b = flows[0], flows[1]
                if not (set(a["words"]) & set(b["words"])) or a["words"] != b["words"]:
                    pair = (a, b)
            if pair is not None and not (main_plan is not None and main_plan in pair):
                addp({"chart": "scatter", "by": None, "x": pair[0]["name"],
                      "y": pair[1]["name"]})
    elif rates:
        r = rates[0]
        if c1 is not None:
            addp({"chart": "box", "by": c1["name"],
                  "measure": {"op": "value", "column": r["name"]}})
        addp({"chart": "histogram", "by": None,
              "measure": {"op": "value", "column": r["name"]}})
    elif c1 is not None:
        addp({"chart": "bars", "by": c1["name"], "measure": {"op": "count_rows"}})
        if c2 is not None:
            addp({"chart": "bars", "by": c2["name"], "measure": {"op": "count_rows"}})
    else:
        addp({"chart": "table", "by": None, "measure": {"op": "count_rows"}})

    panels = panels[:MAX_PANELS]
    notes = ("Name rules: main measure %s; time axis %s; dimension %s."
             % (main["name"] if main else "none",
                date_col["name"] if date_col else "none",
                c1["name"] if c1 else "none"))
    return {"kpis": kpis, "panels": panels, "notes": notes}


def pick_statement(cols, rows, row_type, label_col, plans, actuals, flows, rates,
                   pits, date_col):
    """A financial statement: never add up rows; read single rows."""
    measure_cols = actuals + flows + pits
    value_col = actuals[0] if actuals else (measure_cols[0] if measure_cols else None)
    if value_col is None:
        value_col = next((c for c in cols if c["numeric"] and c["role"] != "sequence"), None)
    plan_col = plans[0] if plans else None
    lab = label_col["name"]
    labels_lower = {}
    for r in rows:
        labels_lower.setdefault(r[label_col["index"]].lower(), r[label_col["index"]])
    kpis = []
    for group in STATEMENT_KPI_GROUPS:
        for phrase in group:
            if phrase in labels_lower and value_col is not None:
                m = {"op": "row", "column": value_col["name"],
                     "where": {lab: labels_lower[phrase]}, "label": labels_lower[phrase]}
                if plan_col is not None:
                    m["compare"] = {"plan": plan_col["name"]}
                kpis.append(m)
                break
    if len(kpis) < MAX_KPIS and value_col is not None and row_type is not None:
        for r in reversed(rows):
            if r[row_type["index"]].lower() == "total":
                m = {"op": "row", "column": value_col["name"],
                     "where": {lab: r[label_col["index"]]}}
                if plan_col is not None:
                    m["compare"] = {"plan": plan_col["name"]}
                if m not in kpis and not any(k["where"] == m["where"] for k in kpis):
                    kpis.append(m)
                break
    if len(kpis) < MAX_KPIS and value_col is not None:
        for r in rows:
            name = r[label_col["index"]]
            if re.search(r"\btotal\b", name.lower()) and not any(
                    k.get("where") == {lab: name} for k in kpis):
                m = {"op": "row", "column": value_col["name"], "where": {lab: name},
                     "label": name}
                if plan_col is not None:
                    m["compare"] = {"plan": plan_col["name"]}
                kpis.append(m)
    if not kpis:
        kpis = [{"op": "count_rows"}]
    kpis = kpis[:MAX_KPIS]

    panels = []
    if value_col is not None:
        stm = {"op": "value", "column": value_col["name"]}
        dev = dict(stm)
        if plan_col is not None:
            stm["compare"] = {"plan": plan_col["name"]}
            dev["compare"] = {"plan": plan_col["name"]}
        panels.append({"chart": "statement_table", "by": lab, "measure": stm})
        if plan_col is not None:
            panels.append({"chart": "deviation_bars", "by": lab, "measure": dev})
            panels.append({"chart": "bars", "by": lab, "measure": {"op": "value", "column": value_col["name"]}})
        else:
            panels.append({"chart": "bars", "by": lab, "measure": dict(stm)})
    else:
        panels.append({"chart": "table", "by": None, "measure": {"op": "count_rows"}})
    return {"kpis": kpis, "panels": panels[:MAX_PANELS],
            "notes": "Statement layout (row-type labels): single rows, never summed."}


# ------------------------------------------- picks -> spec and page layout
# Charts the starter page draws. Anything else falls back to bars or one number.
PAGE_CHARTS = {"bars", "line", "combo_bar_line", "deviation_bars", "statement_table",
               "histogram", "box", "scatter", "dots", "treemap", "stacked_bars",
               "small_multiples", "single_value"}
TREEMAP_LIMIT = 12
# A trend line with this many points or fewer is drawn as bars (kept from the
# skill's first layout rules; it only changes how the page draws the pick).
TREND_BARS_UP_TO = 6


def slug(name):
    """'Billing Type' -> 'billing_type'."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_") or "column"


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


def measure_fields(m):
    """The compute_figures settings for one picks measure, or None when the
    math has no such measure."""
    op = m.get("op") if isinstance(m, dict) else None
    if op in ("sum", "latest", "average"):
        return {"measure": m["column"], "aggregate": op}
    if op == "weighted_average":
        return {"measure": m["column"], "weight": m["weight"]}
    if op == "ratio":
        return {"numerator": m["numerator"], "denominator": m["denominator"]}
    if op == "count_rows":
        return {"count": "rows"}
    return None


def plan_of_measure(m):
    compare = m.get("compare") if isinstance(m, dict) else None
    return compare["plan"] if isinstance(compare, dict) else None


def kpi_figure(m, ids):
    """(figure spec, None) for one picks KPI, or (None, why it was left out)."""
    op, label = m.get("op"), m.get("label")
    plan = plan_of_measure(m)
    if op in ("sum", "latest", "average", "weighted_average"):
        figure = dict(op="headline", **measure_fields(m))
        name = label or m["column"]
    elif op == "ratio":
        figure = dict(op="ratio", **measure_fields(m))
        name = label or "%s per %s" % (m["numerator"], m["denominator"])
        label = label or name
    elif op == "count_rows":
        figure, name = {"op": "count_rows"}, label or "rows"
    elif op == "count_distinct":
        figure = {"op": "count_distinct", "column": m["column"]}
        name = label or m["column"] + " count"
        label = label or "Distinct count of " + m["column"]
    elif op == "row":
        figure = {"op": "row", "measure": m["column"], "where": m["where"]}
        name = label or next(iter(m["where"].values()))
        label = label or name
    else:
        return None, 'the key figure "%s" (the page has no way to show it)' % op
    if plan and figure["op"] in ("headline", "row"):
        figure["plan"] = plan
    if m.get("compare") == "prior_year":
        figure["compare"] = "prior_year"
        name += " prior year"
        label = (label or m.get("column") or name) + ", vs a year before"
    if label:
        figure["label"] = label
    figure = dict(id=ids.take(slug(name)), **figure)
    return figure, None


def panel_figure(p, ids, table):
    """(figure spec, page chart, role, fallback note) for one picks panel, or
    (None, None, None, why) when the math has nothing to draw it from."""
    chart = p.get("chart")
    by = p.get("by")
    m = p.get("measure") if isinstance(p.get("measure"), dict) else {}
    fields = measure_fields(m)
    plan = plan_of_measure(m)
    fallback = None

    if chart == "scatter":
        return ({"id": ids.take(slug("%s vs %s" % (p["y"], p["x"]))), "op": "pairs",
                 "x": p["x"], "y": p["y"]}, "scatter", "relationship", None)

    if m.get("op") == "value":
        column = m["column"]
        if by is None or chart in ("histogram", "box"):
            figure = {"id": ids.take("spread_of_" + slug(column)), "op": "distribution",
                      "measure": column}
            page_chart = "histogram"
            if chart == "box" and by is not None:
                figure["id"] = ids.take("spread_by_" + slug(by))
                figure["by"] = by
                page_chart = "box"
            elif chart not in ("histogram", "box"):
                fallback = "The picker chose a %s; it is drawn as a histogram." % chart
            return figure, page_chart, "distribution", fallback
        figure = {"id": ids.take(("vs_plan_by_" if chart == "deviation_bars" else
                                  "statement_" if chart == "statement_table" else
                                  "lines_by_") + slug(by)),
                  "op": "rows", "measure": column, "by": by}
        if plan:
            figure["plan"] = plan
        type_column = statement_type_column(table)
        if type_column:
            figure["type_column"] = type_column
        page_chart = chart if chart in ("statement_table", "deviation_bars", "bars") else "bars"
        if chart == "deviation_bars" and not plan:
            page_chart = "bars"
        if page_chart != chart:
            fallback = "The picker chose a %s; it is drawn as bars." % chart
        return figure, page_chart, "statement", fallback

    if fields is None:
        return None, None, None, 'the %s panel (its measure "%s" has no figure in the math)' \
            % (chart, m.get("op"))

    if by == "period":
        if chart == "small_multiples" and p.get("series_by"):
            figure = dict(id=ids.take("trend_by_" + slug(p["series_by"])), op="series_by",
                          by=p["series_by"], **fields)
            return figure, "small_multiples", "trend", None
        figure = dict(id=ids.take("trend"), op="series", **fields)
        if chart == "combo_bar_line" and plan:
            figure["plan"] = plan
            return figure, "combo_bar_line", "trend", None
        if chart in ("line", "bars"):
            return figure, chart, "trend", None
        return figure, "line", "trend", "The picker chose a %s; it is drawn as a line." % chart

    if chart == "stacked_bars" and p.get("stack_by") and "measure" in fields:
        figure = dict(id=ids.take("%s_by_%s" % (slug(by), slug(p["stack_by"]))),
                      op="crosstab", by=by, stack_by=p["stack_by"], **fields)
        return figure, "stacked_bars", "breakdown", None

    if by is None:
        # One number with no split: shown as a single value.
        figure = dict(id=ids.take("total"), op="count_rows") if "count" in fields else \
            dict(id=ids.take("total_" + slug(fields.get("measure", "ratio"))), op="headline"
                 if "measure" in fields else "ratio", **fields)
        if chart != "single_value":
            fallback = "The picker chose a %s; it is shown as one number." % chart
        return figure, "single_value", "summary", fallback

    prefix = {"deviation_bars": "vs_plan_by_", "dots": "rate_by_",
              "treemap": "share_by_"}.get(chart, "by_")
    figure = dict(id=ids.take(prefix + slug(by)), op="breakdown", by=by, **fields)
    if chart == "treemap":
        figure["limit"] = TREEMAP_LIMIT
    if plan and "measure" in fields:
        figure["plan"] = plan
    page_chart = chart if chart in ("bars", "dots", "treemap", "deviation_bars") else "bars"
    if page_chart == "deviation_bars" and "plan" not in figure:
        page_chart = "bars"
    if page_chart != chart:
        fallback = "The picker chose a %s; it is drawn as bars." % chart
    return figure, page_chart, "breakdown", fallback


def statement_type_column(table):
    """A row-type column (Row Type: Detail / Total), for marking total lines."""
    for column in table.profile["columns"]:
        if column["kind"] == "category" and has(column["name"], ROW_TYPE_WORDS):
            values = {v.lower() for v in table.text_values(column["name"])}
            if values & {"total", "subtotal", "sub total"}:
                return column["name"]
    return None


def build_layout(csv_path, picks, treat_args, grain):
    """Turn the picks into (spec, layout). Every figure is computed once here:
    one the math refuses is left out and named in the layout's notes."""
    table = compute_figures.Table(csv_path, treat_args)
    has_dates = table.date["column"] is not None
    key_grain = (grain or table.date["headline_grain"]) if has_dates else None
    ids = Ids()
    computed, figures, notes = {}, [], [picks["notes"]]

    def try_figure(figure, chart_grain=None):
        """Compute one figure; keep it if the math accepts it."""
        if has_dates:
            figure["grain"] = chart_grain or key_grain
        try:
            computed[figure["id"]] = compute_figures.compute_figure(table, figure, computed)
        except ValueError as problem:
            return str(problem)
        figures.append(figure)
        return None

    kpi_ids = []
    for m in picks["kpis"]:
        figure, why = kpi_figure(m, ids)
        if figure is not None:
            why = try_figure(figure)
        if why:
            notes.append("Left out a key figure: %s" % why)
        else:
            kpi_ids.append(figure["id"])

    panels = []
    for p in picks["panels"]:
        figure, page_chart, role, why = panel_figure(p, ids, table)
        if figure is None:
            notes.append("Left out %s." % why)
            continue
        wanted_grain = None
        if role == "trend" and grain is None and p.get("grain") in compute_figures.GRAIN_SIZE:
            wanted_grain = p["grain"]
        problem = try_figure(figure, wanted_grain)
        if problem and wanted_grain and wanted_grain != key_grain:
            # The math cannot show this trend at the picker's grain: use the key figures' grain.
            problem = try_figure(figure)
            if not problem:
                notes.append("The %s trend is drawn by %s: %s"
                             % (p.get("chart"), key_grain, "the picker asked for "
                                + wanted_grain + ", which this data cannot show."))
        if problem:
            notes.append("Left out the %s panel: %s" % (p.get("chart"), problem))
            continue
        points = computed[figure["id"]].get("points")
        if page_chart == "line" and points is not None and len(points) <= TREND_BARS_UP_TO:
            page_chart = "bars"
            # No digits here: the page shows this sentence, and every number on
            # the page must come from the figures.
            why = "The picker chose a line; with this few periods it is drawn as bars."
        panel = {"figure": figure["id"], "chart": page_chart, "role": role,
                 "picked": p.get("chart")}
        if why:
            panel["fallback"] = why
            notes.append(why)
        panels.append(panel)

    if not kpi_ids and not panels:
        raise ValueError("The data has no column to build a dashboard from.")
    layout = {"kpis": kpi_ids, "panels": panels, "notes": notes}
    return {"figures": figures}, layout


def suggest(csv_path, grain, treat_args):
    """Return (picks, spec, layout) for a CSV."""
    header, rows = profile_data.read_table(csv_path)
    picks = pick(header, rows, treat_args)
    spec, layout = build_layout(csv_path, picks, treat_args, grain)
    return picks, spec, layout


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Suggest the default dashboard layout.")
    parser.add_argument("csv_file")
    parser.add_argument("--grain", choices=["month", "quarter", "year"], default=None)
    parser.add_argument("--treat", action="append", default=[], metavar="COL=KIND",
                        help='correct a reading, e.g. --treat "Amount=point-in-time"')
    parser.add_argument("--spec-out")
    parser.add_argument("--layout-out")
    parser.add_argument("--picks-out", "--out", dest="picks_out",
                        help="also write the picker's own choices (the test's format)")
    args = parser.parse_args()
    if bool(args.spec_out) != bool(args.layout_out):
        parser.error("--spec-out and --layout-out go together.")
    if not args.spec_out and not args.picks_out:
        parser.error("give --spec-out and --layout-out (or --picks-out).")
    try:
        header, rows = profile_data.read_table(args.csv_file)
        picks = pick(header, rows, args.treat)
        if args.spec_out:
            spec, layout = build_layout(args.csv_file, picks, args.treat, args.grain)
    except (OSError, UnicodeDecodeError, csv.Error) as problem:
        sys.exit("Could not read %s: %s" % (args.csv_file, problem))
    except ValueError as problem:
        sys.exit(str(problem))
    if args.picks_out:
        write_json(args.picks_out, picks)
    if args.spec_out:
        write_json(args.spec_out, spec)
        write_json(args.layout_out, layout)


if __name__ == "__main__":
    main()

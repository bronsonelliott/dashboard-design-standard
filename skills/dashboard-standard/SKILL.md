---
name: dashboard-standard
description: Builds one single-screen monitoring dashboard as a one-file HTML page from a person's CSV file, following the Dashboard Design Standard. Every number is computed in code, and the page shows which of the standard's rules it follows. Use when someone asks for a dashboard, a monitoring page, or a one-screen review of their data and the tool can read files and run Python. Works from an invented sample when there is no file. CSV only. Not for cleaning data or reviewing an existing dashboard.
---

# Dashboard Standard

Build one dashboard page from a CSV, following the standard's rules. The person is not in BI. Keep every message short and plain.

Paths below are relative to this skill's folder. Run the scripts from that folder, or with their full path.

## Scope

- One single-screen dashboard per run.
- CSV only. If the person has an Excel file, ask them to export a CSV.
- This skill does not clean data or review existing dashboards.

## 1. Check what you can do

Before anything else, confirm you can read the person's file and run Python.

If you can't read the file or can't run Python, say so in one plain sentence and stop. Never estimate figures by hand.

## 2. Get the data

- With a file: use it.
- With no file: write invented sample data to a CSV first. Make it small and realistic. Use the same scripts on it. Keep the visible sample-data label on the page, and pass `--sample` to the checker. Don't edit `figures.json` to mark it.

## 3. Ask at most two questions

Ask only what the person wants to watch and what decision it feeds. Two questions at most. If you can infer the answer, don't ask.

- Never ask about the data's structure.
- Never ask the person to classify a measure.
- Never explain data concepts.

## 4. Read the data

Run:

```
python3 scripts/profile_data.py data.csv
```

Rely on its readings. It says which column is an identifier, a date, a rate, a point-in-time measure (a stock, like headcount) or a flow (like sales). Don't second-guess it, and don't ask the person about it. Where it says a column is unclear, read the profile's reading, state it on the page and invite a fix (see step 9).

## 5. Pick the type and write the brief

1. Pick one of the four dashboard types. Use the decision guide in `references/dashboard-types.md`.
2. Write the brief from `references/brief-template.md`.
3. The brief names the type and why the guide chose it.

## 6. Get the default layout

Code chooses the key figures and charts, so the same sheet gives the same dashboard on every run. Run:

```
python3 scripts/suggest_layout.py data.csv --grain year --spec-out spec.json --layout-out layout.json
```

Pick the grain to match the kind of review: a yearly review uses `year`, a monthly close uses `month`, a quarterly review uses `quarter`. Add `--treat "COL=KIND"` if the person has corrected a column.

- `spec.json` is the spec for step 7. `layout.json` lists the key figures (`kpis`) and the chart panels (`panels`, each with its figure and chart type).
- Use both files unchanged. Change them only when the person explicitly asked for a different measure or breakdown. Then edit both files together, and tell the person what changed and why.
- The layout gives at most four key figures and three panels, so the page fits one screen. `references/chart-guide.md` explains why each display fits its question; you don't pick displays yourself.

## 7. Compute every number

All math runs in code. Every number on the page comes from the output of `scripts/compute_figures.py`. Never type a number the figures don't hold.

Run:

```
python3 scripts/compute_figures.py data.csv spec.json > figures.json
```

Rules for the spec (`suggest_layout.py` already follows them; keep them if you edit it):

- Never ask it to sum a rate, or a point-in-time measure across periods.
- Choose the comparison the data holds: a plan column, or the prior period. If the data holds neither, the page says there is no valid comparison and why (rule MEA-01).
- The headline period is the latest complete period. Don't use a partial period.
- Every figure carries the same `grain`.

## 8. Build the page

1. Copy `assets/dashboard-starter.html` and fill it as its top comment says. Use exactly the slots in `layout.json`: one `data-kpi` slot per key figure, and one `data-chart` slot per panel with the chart type the layout gives. Never draw a chart any other way.
2. Put `figures.json` into the figures block exactly as `compute_figures.py` wrote it. The script already writes `<`, `>` and `&` in escaped form, so a data value that contains `</script>` can't break the page. Don't reformat or re-save the JSON by hand.
3. Keep exactly three cards under the screen, in this order: The brief, How this applies the standard, About the data.
4. In "About the data", state each measure's treatment as a statement. For example, "Amount: treated as a total". Then invite a plain correction.
5. Brand colors are optional. Use them only if the person offers hex values. Replace only the three series colors. Check each pair against the palette table in `references/rules.md` (rule COL-03). If a color fails, keep the default colors and say so.
6. Delete the sample-data label if the data is real. Keep it if the data is invented.

## 9. Check, then fix

Run:

```
python3 scripts/check_page.py page.html figures.json --layout layout.json
```

Add `--sample` if the data is invented. Fix every FAIL and run it again until all checks pass.

Then answer the rest of `references/checklist.md` yourself. The code covers only part of it. For each rule, judge both halves: what the page shows, and what the standard asks. List on the page only the rule IDs that pass both halves. Name any rule that is not met, and why.

## 10. Deliver

Save the page where the person asked, or in the current folder. Tell the person:

- The page path.
- The dashboard type, and why.
- The rules that pass and any that are not met.
- Each measure's treatment, as a statement ("Amount: treated as a total").
- That they can reply with a correction.

## When the person replies with a correction

A reply like "Discount is a rate" or "Amount is a balance" is about one column. Do this:

1. Rerun `scripts/profile_data.py`, `scripts/suggest_layout.py` and `scripts/compute_figures.py` with `--treat "COL=KIND"`. For example `--treat "Amount=point-in-time"`. The kinds for a measure are `flow`, `rate` and `point-in-time`. Other columns can be `identifier`, `date`, `category` or `text`.
2. Rebuild the page from the new figures.
3. Run `scripts/check_page.py` again, with `--layout`.
4. Hand off again, with the changed treatment named.

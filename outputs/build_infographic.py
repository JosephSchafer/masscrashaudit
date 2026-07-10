"""Build reports/infographic.html: a self-contained, open-source crash infographic.

Public-facing and privacy-clean by construction: every map point is the state's
own published crash record (MassDOT IMPACT, public data); police-log-derived
rows appear only as aggregate counts. Plain language throughout.

Everything is derived from the gold tables so the numbers always agree with the
Select Board summary. Output is one HTML file with Plotly inlined (no CDN, no
tokens, works offline).
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crashlib import schema  # noqa: E402

import plotly.graph_objects as go  # noqa: E402
import plotly.io as pio  # noqa: E402

OUT_HTML = schema.REPORTS_DIR / "infographic.html"

# Validated palette (dataviz reference instance; validator run 2026-07-10:
# CVD worst adjacent dE 24.2 PASS; aqua/yellow contrast WARN -> relief via
# direct labels + table view, both present below).
ZONE_ORDER = ["First Parish", "Mann Lot", "Booth Hill", "Henry Turner Bailey"]
ZONE_COLORS = {
    "First Parish": "#2a78d6",
    "Mann Lot": "#1baf7a",
    "Booth Hill": "#eda100",
    "Henry Turner Bailey": "#008300",
}
STATUS = {"critical": "#d03b3b", "serious": "#ec835a"}
INK = {"primary": "#0b0b0b", "secondary": "#52514e", "muted": "#898781",
       "grid": "#e1e0d9", "surface": "#fcfcfb", "page": "#f9f9f7"}
SEQ_BLUE = "#2a78d6"

CHART_FONT = dict(family='system-ui, -apple-system, "Segoe UI", sans-serif',
                  color=INK["primary"])


def _severity_class(text: str) -> str:
    t = str(text or "").lower()
    if "fatal" in t and "non-fatal" not in t and "nonfatal" not in t:
        return "Deadly crash"
    negatives = ("no injury", "no apparent injury", "not injured",
                 "property damage", "none injured")
    if any(n in t for n in negatives):
        return "No one hurt"
    if "injur" in t:
        return "Someone hurt"
    return "Severity not recorded"


SEV_ORDER = ["Deadly crash", "Someone hurt", "No one hurt", "Severity not recorded"]
SEV_STYLE = {
    "Deadly crash": dict(color=STATUS["critical"], size=18, symbol="circle"),
    "Someone hurt": dict(color=STATUS["serious"], size=11, symbol="circle"),
    "No one hurt": dict(color="#9ec5f4", size=7, symbol="circle"),
    "Severity not recorded": dict(color=INK["muted"], size=7, symbol="circle"),
}


def load_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Zone-assigned IMPACT rows via the SAME silver builder the reports use,
    so every number here agrees with the Select Board summary by construction."""
    from crashlib import normalize, pipeline
    from crashlib import zones as zones_module

    gold = pd.read_csv(schema.DATA_DIR / "gold_matches.csv", dtype=str).fillna("")
    impact = pd.read_csv(schema.DATA_DIR / "impact_crash.csv", dtype=str).fillna("")
    zones = pd.read_csv(schema.ZONES_CSV, dtype=str)

    aliases = normalize.load_aliases(schema.ALIASES_CSV)
    silver = pipeline.build_silver_impact_crash(impact, aliases, zones_module.load_zones())
    g = silver[silver["zone"].notna() & (silver["zone"] != "")].copy()
    g["LAT"] = g["impact_lat"].fillna("").astype(str).replace("nan", "")
    g["LON"] = g["impact_lon"].fillna("").astype(str).replace("nan", "")
    g["year"] = g["_year"].astype(str)
    g["impact_rdwy"] = g["canonical_location"].fillna("")
    g["severity_class"] = g["CRASH_SEVERITY_DESCR"].map(_severity_class)
    return g, gold, zones


def fig_map(g: pd.DataFrame, zones: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    for sev in SEV_ORDER:
        sub = g[(g["severity_class"] == sev) & (g["LAT"] != "") & (g["LON"] != "")]
        if sub.empty:
            continue
        style = SEV_STYLE[sev]
        fig.add_trace(go.Scattermap(
            lat=sub["LAT"].astype(float), lon=sub["LON"].astype(float),
            mode="markers", name=f"{sev} ({len(sub)})",
            marker=dict(size=style["size"], color=style["color"], opacity=0.8),
            customdata=sub[["year", "impact_rdwy", "zone"]].values,
            hovertemplate=(f"<b>{sev}</b><br>Year %{{customdata[0]}}<br>"
                           "%{customdata[1]}<br>Near %{customdata[2]} & Route 3A"
                           "<extra></extra>"),
        ))
    # Intersection markers + labels.
    counts = g.groupby("zone").size().to_dict()
    fig.add_trace(go.Scattermap(
        lat=zones["lat"].astype(float), lon=zones["lon"].astype(float),
        mode="markers+text", showlegend=False,
        marker=dict(size=30, color="rgba(11,11,11,0.12)"),
        text=[f"<b>{z} & 3A</b>" for z in zones["zone"]],
        textfont=dict(size=13, color=INK["primary"]),
        textposition="top center",
        hovertemplate=("<b>%{text}</b><br>%{customdata} state crash records "
                       "2015-present<extra></extra>"),
        customdata=[counts.get(z, 0) for z in zones["zone"]],
    ))
    fig.update_layout(
        map=dict(style="carto-positron",
                 center=dict(lat=42.2068, lon=-70.7815), zoom=13.1),
        height=560, margin=dict(l=0, r=0, t=0, b=0),
        legend=dict(orientation="h", yanchor="bottom", y=0.01, xanchor="left",
                    x=0.01, bgcolor="rgba(252,252,251,0.9)", font=CHART_FONT),
        paper_bgcolor=INK["surface"], font=CHART_FONT,
    )
    return fig


def fig_trend(g: pd.DataFrame) -> tuple[go.Figure, pd.DataFrame]:
    tab = (g.groupby(["zone", "year"]).size().rename("crashes").reset_index())
    years = sorted(y for y in tab["year"].unique() if y.isdigit())
    fig = go.Figure()
    for zone in ZONE_ORDER:
        sub = tab[tab["zone"] == zone].set_index("year").reindex(years).fillna(0)
        fig.add_trace(go.Scatter(
            x=years, y=sub["crashes"], mode="lines+markers", name=zone,
            line=dict(color=ZONE_COLORS[zone], width=2),
            marker=dict(size=8, color=ZONE_COLORS[zone]),
            hovertemplate=f"<b>{zone} & 3A</b><br>%{{x}}: %{{y}} crashes<extra></extra>",
        ))
        # Direct label at the line end (relief rule for low-contrast hues).
        fig.add_annotation(x=years[-1], y=float(sub["crashes"].iloc[-1]),
                           text=zone, showarrow=False, xanchor="left", xshift=8,
                           font=dict(size=12, color=ZONE_COLORS[zone]))
    fig.update_layout(
        height=380, margin=dict(l=40, r=150, t=16, b=40),
        paper_bgcolor=INK["surface"], plot_bgcolor=INK["surface"], font=CHART_FONT,
        legend=dict(orientation="h", y=-0.18, font=CHART_FONT),
        xaxis=dict(showgrid=False, linecolor=INK["grid"], tickfont=dict(size=12)),
        yaxis=dict(gridcolor=INK["grid"], zeroline=False, rangemode="tozero",
                   title=dict(text="State crash records per year", font=dict(size=12))),
    )
    fig.add_annotation(x=years[-1], y=0, text="2026 is a partial year",
                       showarrow=False, yshift=-28, xanchor="right",
                       font=dict(size=11, color=INK["muted"]))
    return fig, tab


def fig_dip(impact_years: pd.Series) -> go.Figure:
    counts = impact_years.value_counts().sort_index()
    counts = counts[[y for y in counts.index if y.isdigit() and y != "2026"]]
    colors = [SEQ_BLUE] * len(counts)
    fig = go.Figure(go.Bar(
        x=list(counts.index), y=list(counts.values), marker_color=colors,
        marker_line_width=0,
        hovertemplate="%{x}: %{y} state crash records<extra></extra>",
    ))
    for y in ("2019", "2020"):
        if y in counts.index:
            fig.add_annotation(x=y, y=float(counts[y]), yshift=14,
                               text=f"<b>{counts[y]}</b>", showarrow=False,
                               font=dict(size=13, color=INK["primary"]))
    fig.add_annotation(
        x="2019", y=float(counts.max()), yshift=6, xanchor="left",
        text="Two quiet-looking years.<br>The police logs stayed busy.",
        showarrow=False, align="left",
        font=dict(size=13, color=INK["secondary"]),
    )
    fig.update_layout(
        height=340, bargap=0.35, margin=dict(l=40, r=20, t=16, b=40),
        paper_bgcolor=INK["surface"], plot_bgcolor=INK["surface"], font=CHART_FONT,
        xaxis=dict(showgrid=False, linecolor=INK["grid"]),
        yaxis=dict(gridcolor=INK["grid"], zeroline=False,
                   title=dict(text="All Scituate crashes in the state records",
                              font=dict(size=12))),
        showlegend=False,
    )
    return fig


TIER_LABELS = {
    "matched": "Found in both records",
    "probable": "Probably the same crash (a person is confirming)",
    "pd_only_pdo": "Police log only - damage-only crash",
    "pd_only_nonreportable": "Police log only - no state report required by law",
    "pd_only_injury": "⚠ Injury crash in the police log - no state record found",
    "pd_only_recent": "Too recent to judge",
    "impact_only": "State record only - no police log entry found",
}


def fig_tiers(gold: pd.DataFrame) -> go.Figure:
    counts = gold[gold["tier"] != "no_pd_coverage"]["tier"].value_counts()
    rows = [(TIER_LABELS[t], int(n), t) for t, n in counts.items() if t in TIER_LABELS]
    rows.sort(key=lambda r: r[1])
    colors = [STATUS["serious"] if t == "pd_only_injury" else "#5598e7"
              for _, _, t in rows]
    fig = go.Figure(go.Bar(
        y=[r[0] for r in rows], x=[r[1] for r in rows], orientation="h",
        marker_color=colors, marker_line_width=0,
        text=[str(r[1]) for r in rows], textposition="outside",
        textfont=dict(size=13, color=INK["primary"]),
        hovertemplate="%{y}: %{x} entries<extra></extra>",
    ))
    fig.update_layout(
        height=340, margin=dict(l=10, r=40, t=10, b=30),
        paper_bgcolor=INK["surface"], plot_bgcolor=INK["surface"], font=CHART_FONT,
        xaxis=dict(gridcolor=INK["grid"], zeroline=False,
                   title=dict(text="Police-log crash entries and state records, "
                                   "2019-2025 (weeks with logs available)",
                              font=dict(size=12))),
        yaxis=dict(showgrid=False, tickfont=dict(size=12.5), automargin=True),
        showlegend=False,
    )
    return fig


def build(out_path: Path = OUT_HTML) -> Path:
    g, gold, zones = load_frames()
    impact = pd.read_csv(schema.DATA_DIR / "impact_crash.csv", dtype=str).fillna("")

    total = len(g)
    deadly = int((g["severity_class"] == "Deadly crash").sum())
    hurt = int((g["severity_class"] == "Someone hurt").sum()) + deadly
    gap_zone = int(
        ((gold["tier"] == "pd_only_injury") & (gold["zone"].str.strip() != "")).sum()
    )
    snapshot = impact["_snapshot_date"].iloc[0] if len(impact) else ""

    map_html = pio.to_html(fig_map(g, zones), full_html=False,
                           include_plotlyjs=False, config={"displayModeBar": False})
    trend_fig, trend_tab = fig_trend(g)
    trend_html = pio.to_html(trend_fig, full_html=False, include_plotlyjs=False,
                             config={"displayModeBar": False})
    dip_html = pio.to_html(fig_dip(impact["_year"]), full_html=False,
                           include_plotlyjs=False, config={"displayModeBar": False})
    tiers_html = pio.to_html(fig_tiers(gold), full_html=False,
                             include_plotlyjs=False, config={"displayModeBar": False})

    # Accessible table view (also the relief for the low-contrast hues).
    pivot = (trend_tab.pivot(index="year", columns="zone", values="crashes")
             .fillna(0).astype(int).reindex(columns=ZONE_ORDER))
    table_rows = "\n".join(
        f"<tr><td>{y}</td>" + "".join(f"<td>{pivot.loc[y, z]}</td>" for z in ZONE_ORDER) + "</tr>"
        for y in pivot.index)

    from plotly.offline import get_plotlyjs

    plotlyjs = get_plotlyjs()

    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>Crashes on Route 3A in North Scituate - what the records show</title>
<style>
  :root {{ --surface:{INK['surface']}; --page:{INK['page']}; --ink:{INK['primary']};
          --ink-2:{INK['secondary']}; --muted:{INK['muted']}; --grid:{INK['grid']}; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--page); color:var(--ink);
         font-family:system-ui,-apple-system,"Segoe UI",sans-serif;
         font-size:17px; line-height:1.6; }}
  .wrap {{ max-width:860px; margin:0 auto; padding:32px 20px 60px; }}
  h1 {{ font-size:clamp(26px,5vw,38px); line-height:1.15; margin:0 0 12px; }}
  h2 {{ font-size:22px; margin:44px 0 6px; }}
  p  {{ color:var(--ink-2); margin:10px 0; }}
  .lede {{ font-size:19px; color:var(--ink); }}
  .tiles {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr));
           gap:1px; background:var(--grid); border:1px solid var(--grid); margin:26px 0; }}
  .tile {{ background:var(--surface); padding:18px 16px; }}
  .tile b {{ display:block; font-size:32px; line-height:1; margin-bottom:6px; }}
  .tile span {{ font-size:13px; color:var(--ink-2); }}
  .tile.warn b {{ color:{STATUS['serious']}; }}
  .fig {{ background:var(--surface); border:1px solid var(--grid);
         border-radius:8px; padding:8px; margin:14px 0; }}
  .cap {{ font-size:13px; color:var(--muted); margin:6px 4px 0; }}
  details {{ margin:10px 0; }} summary {{ cursor:pointer; color:var(--ink-2); font-size:14px; }}
  table {{ border-collapse:collapse; font-size:14px; margin-top:8px; }}
  td,th {{ border:1px solid var(--grid); padding:4px 10px; text-align:right;
          font-variant-numeric:tabular-nums; }}
  th:first-child, td:first-child {{ text-align:left; }}
  footer {{ margin-top:48px; padding-top:16px; border-top:1px solid var(--grid);
           font-size:13px; color:var(--muted); }}
  a {{ color:#2c6fb5; }}
</style>
<script>{plotlyjs}</script>
</head><body><div class="wrap">

<h1>Crashes on Route 3A in North Scituate: what the records show</h1>
<p class="lede">Four intersections on Route 3A carry most of North Scituate's traffic:
First Parish Road, Mann Lot Road, Booth Hill Road, and Henry Turner Bailey Road.
This page shows every crash the state has on record at those corners since 2015,
and what happened when we checked the state's records against the town's own
police logs. All of it comes from public data, and the code that builds this
page is <a href="https://github.com/JosephSchafer/masscrashaudit"
target="_blank" rel="noopener">open source</a>.</p>

<div class="tiles">
  <div class="tile"><b>{total}</b><span>crashes on record at these four
    intersections since 2015</span></div>
  <div class="tile"><b>{hurt}</b><span>crashes where someone was hurt or killed</span></div>
  <div class="tile"><b>{deadly}</b><span>deadly crash (First Parish &amp; 3A, 2024)</span></div>
  <div class="tile warn"><b>{gap_zone}</b><span>injury crashes at these four
    intersections with no state record we could find (each being confirmed with
    the Registry of Motor Vehicles, the RMV)</span></div>
</div>

<h2>Where the crashes happen</h2>
<p>Every dot is one crash from the state's own database. Bigger, darker dots are
worse outcomes. Zoom and hover for details.</p>
<div class="fig">{map_html}</div>
<p class="cap">Source: MassDOT IMPACT crash records (public data), snapshot
{snapshot}. Dots are shown where the state recorded coordinates; a small number
of crashes have no coordinates and can't appear on any map, which is part of the
problem this project found.</p>

<h2>Crashes by year at each intersection</h2>
<p>No intersection is getting quieter. Counts for 2021 and later can still change,
because the state treats recent years as preliminary.</p>
<div class="fig">{trend_html}</div>
<details><summary>View this chart as a table</summary>
<table><tr><th>Year</th>{''.join(f'<th>{z}</th>' for z in ZONE_ORDER)}</tr>
{table_rows}</table></details>

<h2>The two years that look quiet on paper</h2>
<p>In 2019 and 2020, the number of Scituate crashes in the state's records drops
by almost half, town-wide. The police logs from those same years show officers
responding to crashes at the usual pace. The gap matters, because state crash
records decide which roads get safety money - so we've asked the Registry of
Motor Vehicles (the RMV) to help us understand it. The police department has
already offered part of the answer: their records system and the state's crash
system don't talk to each other automatically, and other towns, reportedly
including Boston, wrestle with the same thing.</p>
<div class="fig">{dip_html}</div>
<p class="cap">Town-wide state crash records per year. 2026 omitted (partial year).</p>

<h2>Checking the two records against each other</h2>
<p>We read every weekly police log from 2019 to mid-2025, pulled out every crash
an officer responded to, and looked for the matching state record. Most crashes
match. Some shouldn't match: Massachusetts only requires a state report when
someone is hurt or the damage is serious. The rows that matter are the injury
crashes with no state record at all.</p>
<div class="fig">{tiers_html}</div>
<p class="cap">One bar per police-log entry or state record inside the weeks
where logs exist. Weeks with no surviving police log are excluded rather than
guessed at.</p>

<h2>What would fix this</h2>
<p>The road questions (a roundabout, a signal, a safety audit) belong to MassDOT,
because Route 3A is a state highway. But the data problem is fixable close to
home, and none of it requires blame - systems changed, and no one was assigned
to watch the seam:</p>
<p>1. <b>Count both sides, monthly.</b> Once a month, compare the number of crash
responses in the police log with the number of Scituate records the state
received. The two numbers won't match exactly, and they don't need to - but when
they drift apart, someone finds out in weeks, not years. The open-source tool
behind this page does exactly that and is free to run.<br>
2. <b>Confirm receipt, not just submission.</b> A crash report that gets sent
but rejected looks "done" on the town side and is invisible on the state side.
The fix is checking the state's acceptance list, the same way you'd confirm a
bank deposit actually cleared.<br>
3. <b>Test the pipe after every system change.</b> When the records system is
replaced or upgraded, send a test month through and count what arrives. The
mid-2025 system change is visible in this data as a format change - that's the
moment a check like this earns its keep.</p>

<footer>
Built from public records: MassDOT IMPACT crash database (snapshot {snapshot}),
Scituate PD weekly dispatch logs (2019 to mid-2025, including logs recovered from
the Internet Archive), MassGIS. Individual police-log entries about injuries are
deliberately not shown here; they are shared only with the agencies that can act
on them. Generated {date.today().isoformat()} ·
<a href="https://github.com/JosephSchafer/masscrashaudit" target="_blank"
rel="noopener">masscrashaudit on GitHub</a> · MIT license · a civic project by
Joseph Schafer, Scituate MA.
</footer>
</div></body></html>"""

    out_path.write_text(html, encoding="utf-8")
    size_mb = out_path.stat().st_size / 1e6
    print(f"[infographic] wrote {out_path} ({size_mb:.1f} MB)")
    print(f"[infographic] totals: {total} zone crashes, {hurt} injury, {deadly} fatal")
    return out_path


if __name__ == "__main__":
    build()

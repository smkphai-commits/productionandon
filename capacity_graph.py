"""Two-hour plan/output Plotly graph builder for the Line Board.

The email keeps its established standard-library PNG renderer so recipients
continue seeing the proven embedded graph without a browser/export dependency.
Both views consume the same metrics.plan_capacity_rows() data, including the
period targets, actual output, and cumulative target/actual values.
"""
from __future__ import annotations

from typing import Iterable, Mapping


def build_display_rows(capacity_rows: Iterable[Mapping]) -> list[dict]:
    """Convert metric bucket rows into the exact table/graph records."""
    display_rows = []
    for row in capacity_rows or []:
        actual = row.get("actual")
        cumulative_actual = row.get("cumulative_actual")
        start = row.get("start")
        end = row.get("end")
        if start and end:
            period_label = f"{row.get('period_name') or 'Period'} · {start:%H:%M}–{end:%H:%M}"
        else:
            period_label = str(row.get("period_name") or "Period")
        target = int(row.get("target") or 0)
        display_rows.append({
            "Period": period_label,
            "Plan Target (PCS)": target,
            "Hourly Avg. Target": round(float(row.get("hourly_average_target") or 0), 1),
            "Planned downtime (min)": round(float(row.get("planned_downtime_effective_minutes") or 0), 2),
            "Available production (min)": round(float(row.get("available_production_minutes") or 0), 2),
            "Actual Output (PCS)": int(actual) if actual is not None else None,
            "Variance (PCS)": (int(actual) - target) if actual is not None else None,
            "Cumulative Plan (PCS)": int(row.get("cumulative_target") or 0),
            "Cumulative Actual (PCS)": int(cumulative_actual) if cumulative_actual is not None else None,
        })
    return display_rows


def build_capacity_figure(display_rows: Iterable[Mapping], plan_total=None):
    """Build the canonical Plotly graph used in both Line Board and email."""
    import pandas as pd
    import plotly.graph_objects as go

    graph_df = pd.DataFrame(list(display_rows or []))
    if graph_df.empty:
        return None

    x_positions = list(range(len(graph_df)))
    fig = go.Figure()
    fig.add_bar(
        name="Plan target", x=x_positions, y=graph_df["Plan Target (PCS)"],
        text=[str(v) for v in graph_df["Plan Target (PCS)"].tolist()],
        textposition="outside", cliponaxis=False,
        marker_color="#f39c12", width=0.34,
    )
    fig.add_bar(
        name="Actual output", x=x_positions, y=graph_df["Actual Output (PCS)"],
        text=["" if pd.isna(v) else str(int(v)) for v in graph_df["Actual Output (PCS)"].tolist()],
        textposition="outside", cliponaxis=False,
        marker_color="#78bdf0", width=0.34,
    )
    fig.add_scatter(
        name="Cumulative plan", x=x_positions,
        y=graph_df["Cumulative Plan (PCS)"],
        mode="lines+markers+text", text=graph_df["Cumulative Plan (PCS)"].astype(str),
        textposition="top center", line=dict(color="#2C63A6", width=2),
        marker=dict(size=7), yaxis="y2",
    )
    fig.add_scatter(
        name="Cumulative actual", x=x_positions,
        y=graph_df["Cumulative Actual (PCS)"],
        mode="lines+markers+text",
        text=["" if pd.isna(v) else str(int(v)) for v in graph_df["Cumulative Actual (PCS)"].tolist()],
        textposition="bottom center", line=dict(color="#168A72", width=2, dash="dot"),
        marker=dict(size=7), yaxis="y2",
    )
    cumulative_axis_max = max(
        [int(v or 0) for v in graph_df["Cumulative Plan (PCS)"].tolist()]
        + [int(v) for v in graph_df["Cumulative Actual (PCS)"].dropna().tolist()]
        + [int(plan_total or 0), 1]
    )
    fig.update_layout(
        barmode="group", height=430, margin=dict(t=55, b=65, l=55, r=65),
        yaxis=dict(title="Period PCS", automargin=True),
        yaxis2=dict(
            title="Cumulative PCS", overlaying="y", side="right",
            range=[0, cumulative_axis_max * 1.12], showgrid=False,
            zeroline=False, automargin=True,
        ),
        xaxis=dict(
            type="linear", range=[-0.55, max(0.45, len(graph_df)-0.45)],
            tickmode="array", tickvals=x_positions,
            ticktext=graph_df["Period"].tolist(),
            tickangle=-15, zeroline=False,
        ),
        legend=dict(orientation="h", y=1.12, x=0),
    )
    return fig

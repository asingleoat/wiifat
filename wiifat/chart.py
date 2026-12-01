"""Render weight history as a headless matplotlib chart."""

from __future__ import annotations

import argparse
import math
import os
import time
from dataclasses import dataclass
from io import BytesIO
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

import matplotlib

matplotlib.use("Agg")
from matplotlib import font_manager  # noqa: E402
from matplotlib import pyplot as plt  # noqa: E402

from .colors import UNASSIGNED_COLOR
from .db import Database
from .units import POUNDS_PER_KG


# Amber Console plasma/neon palette (wiifat/static/css/amber-console.css);
# the chart chrome stays monochrome with the page, while per-user series
# keep their identity colors.
_CHART_SCREEN = "#100600"       # --ac-screen: unlit panel
_CHART_RAISED = "#1b0c02"       # --ac-screen-raised: legend surface
_CHART_INK_BRIGHT = "#ffa86d"   # --ac-emit-100: title
_CHART_INK = "#ff6b08"          # --ac-emit-90: axis labels
_CHART_INK_SECONDARY = "#dd5800"  # --ac-emit-70: tick and legend text
_CHART_DIM = "#ab4500"          # --ac-emit-50: spines, tick marks
_CHART_TRACE = "#5b2500"        # --ac-emit-30: grid

# Wii theme chrome: the Shop Channel's sky blue and greys on white.
_WII_BLUE = "#00a0d8"
_WII_INK = "#39454c"
_WII_TICK = "#6b7880"
_WII_GRID = "#d9e2e8"
_WII_SPINE = "#c6d2d9"
_WII_EDGE = "#d8e1e6"


def _register_font(filename: str, family: str, fallback: str) -> str:
    """Register a vendored TTF with matplotlib; TTF siblings of the woff2
    files the stylesheets use, since matplotlib cannot read woff2."""
    path = Path(__file__).resolve().parent / "static" / "fonts" / filename
    if path.exists():
        font_manager.fontManager.addfont(str(path))
        return family
    return fallback


_TERMINAL_FONT_FAMILY = _register_font("VT323-Regular.ttf", "VT323", "monospace")
# The TTFs' internal family name is upstream's "Rounded Mplus 1c", not
# Google Fonts' "M PLUS Rounded 1c" display name.
_ROUNDED_FONT_FAMILY = _register_font(
    "MPLUSRounded1c-Regular.ttf", "Rounded Mplus 1c", "sans-serif"
)
_register_font("MPLUSRounded1c-Bold.ttf", "Rounded Mplus 1c", "sans-serif")

TREND_TAU_DAYS = 10.0
_SECONDS_PER_DAY = 86_400.0
_SECONDS_PER_WEEK = 7.0 * _SECONDS_PER_DAY
_SLOPE_WINDOW_DAYS = 14.0
_MIN_SLOPE_SPAN_DAYS = 2.0


@dataclass(frozen=True)
class ChartWindow:
    key: str
    label: str
    days: int | None


CHART_WINDOWS: tuple[ChartWindow, ...] = (
    ChartWindow("month", "Last month", 30),
    ChartWindow("year", "Last year", 365),
    ChartWindow("all", "All time", None),
)
DEFAULT_CHART_WINDOW = "month"


def chart_window(key: str | None) -> ChartWindow:
    """Return the configured chart window named by ``key``."""
    selected = DEFAULT_CHART_WINDOW if key is None or key == "" else key
    for window in CHART_WINDOWS:
        if window.key == selected:
            return window
    raise ValueError(f"unknown chart window {selected!r}")


def ewma_trend(
    samples: Iterable[tuple[float, float]],
    tau_days: float = TREND_TAU_DAYS,
) -> list[tuple[float, float]]:
    """Return a continuous-time EWMA for chronological, irregular samples."""

    if tau_days <= 0.0:
        raise ValueError("tau_days must be positive")
    tau_seconds = tau_days * _SECONDS_PER_DAY
    trend: list[tuple[float, float]] = []
    previous_t: float | None = None
    previous_value: float | None = None
    for timestamp, weight in samples:
        timestamp = float(timestamp)
        weight = float(weight)
        if previous_t is None:
            value = weight
        else:
            elapsed = timestamp - previous_t
            if elapsed < 0.0:
                raise ValueError("samples must be in chronological order")
            alpha = 1.0 - math.exp(-elapsed / tau_seconds)
            assert previous_value is not None
            value = previous_value + alpha * (weight - previous_value)
        trend.append((timestamp, value))
        previous_t = timestamp
        previous_value = value
    return trend


def trend_slope_kg_per_week(
    trend: Sequence[tuple[float, float]],
    window_days: float = _SLOPE_WINDOW_DAYS,
) -> float | None:
    """Return the least-squares trend slope over the trailing time window."""

    if window_days <= 0.0:
        raise ValueError("window_days must be positive")
    if len(trend) < 2:
        return None
    if any(
        current[0] < previous[0]
        for previous, current in zip(trend, trend[1:])
    ):
        raise ValueError("trend points must be in chronological order")

    newest_t = trend[-1][0]
    full_span = newest_t - trend[0][0]
    if full_span > window_days * _SECONDS_PER_DAY:
        cutoff = newest_t - window_days * _SECONDS_PER_DAY
        points = [point for point in trend if point[0] >= cutoff]
    else:
        points = list(trend)
    if len(points) < 2:
        return None
    span = points[-1][0] - points[0][0]
    if span < _MIN_SLOPE_SPAN_DAYS * _SECONDS_PER_DAY:
        return None

    origin = points[0][0]
    times_in_weeks = [
        (timestamp - origin) / _SECONDS_PER_WEEK for timestamp, _ in points
    ]
    values = [value for _, value in points]
    mean_time = sum(times_in_weeks) / len(times_in_weeks)
    mean_value = sum(values) / len(values)
    denominator = sum((value - mean_time) ** 2 for value in times_in_weeks)
    if denominator == 0.0:
        return None
    return sum(
        (time_value - mean_time) * (weight - mean_value)
        for time_value, weight in zip(times_in_weeks, values)
    ) / denominator


def render_chart(
    db_path: str | os.PathLike[str] | None = None,
    out: str | os.PathLike[str] = "weight.png",
    days: int | None = None,
    *,
    user_id: int | None = None,
    now: float | None = None,
) -> Path:
    """Save weight scatter and per-user trends, returning the output path."""
    png = render_chart_png(db_path, days, user_id=user_id, now=now)
    output_path = Path(out).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(png)
    return output_path


def render_chart_png(
    db_path: str | os.PathLike[str] | None = None,
    days: int | None = None,
    *,
    user_id: int | None = None,
    now: float | None = None,
    theme: str = "amber",
) -> bytes:
    """Render a general or per-user history chart as PNG bytes."""
    figure = render_chart_figure(db_path, days, user_id=user_id, now=now, theme=theme)
    output = BytesIO()
    figure.savefig(output, format="png", dpi=140, facecolor=figure.get_facecolor())
    plt.close(figure)
    return output.getvalue()


def render_chart_figure(
    db_path: str | os.PathLike[str] | None = None,
    days: int | None = None,
    *,
    user_id: int | None = None,
    now: float | None = None,
    theme: str = "amber",
):
    """Build a history chart figure; the caller owns closing it."""
    if days is not None and days < 0:
        raise ValueError("days must be nonnegative")
    reference_time = time.time() if now is None else float(now)
    cutoff = (
        None
        if days is None
        else reference_time - days * _SECONDS_PER_DAY
    )

    database = Database(db_path)
    selected_user = None
    if user_id is not None:
        selected_user = database.get_user(user_id)
        measurements = database.fetch_for_user(user_id)
    else:
        measurements = database.fetch_dashboard_measurements()

    figure, axis = plt.subplots(figsize=(9, 5))
    if user_id is not None:
        name = selected_user.name if selected_user is not None else f"User {user_id}"
        _plot_user(
            axis,
            name,
            selected_user.color if selected_user is not None else UNASSIGNED_COLOR,
            [(item.timestamp, item.weight_kg) for item in measurements],
            cutoff=cutoff,
        )
    else:
        users = {user.id: user for user in database.list_visible_users()}
        grouped: dict[int | None, list[tuple[float, float]]] = {}
        for item in measurements:
            group_id = item.user_id if item.user_id in users else None
            grouped.setdefault(group_id, []).append((item.timestamp, item.weight_kg))
        for known_user in users.values():
            if known_user.id not in grouped:
                continue
            _plot_user(
                axis,
                known_user.name,
                known_user.color,
                grouped[known_user.id],
                cutoff=cutoff,
            )
        if None in grouped:
            unassigned = [
                sample
                for sample in grouped[None]
                if cutoff is None or sample[0] >= cutoff
            ]
            axis.scatter(
                [_as_datetime(timestamp) for timestamp, _ in unassigned],
                [weight for _, weight in unassigned],
                s=18,
                alpha=0.35,
                color=UNASSIGNED_COLOR,
                label="Unassigned",
            )
    title = "Weight history" if user_id is None else "User weight history"
    if days is not None:
        title += f" (last {days} days)"
    axis.set_title(title)
    axis.set_xlabel("Date (UTC)")
    axis.set_ylabel("Weight (kg)")
    if theme == "amber":
        axis.grid(color=_CHART_TRACE, linewidth=0.7)
    elif theme == "wii":
        axis.grid(color=_WII_GRID, linewidth=0.8)
    else:
        axis.grid(alpha=0.25)
    handles, labels = axis.get_legend_handles_labels()
    legend = axis.legend(handles, labels) if handles else None
    figure.autofmt_xdate()
    if cutoff is not None:
        axis.set_xlim(_as_datetime(cutoff), _as_datetime(reference_time))
    pounds_axis = axis.twinx()
    low, high = axis.get_ylim()
    pounds_axis.set_ylim(low * POUNDS_PER_KG, high * POUNDS_PER_KG)
    pounds_axis.set_ylabel("Weight (lb)")

    if theme == "amber":
        figure.patch.set_facecolor(_CHART_SCREEN)
        axis.set_facecolor(_CHART_SCREEN)
        axis.title.set_color(_CHART_INK_BRIGHT)
        axis.title.set_fontfamily(_TERMINAL_FONT_FAMILY)
        axis.title.set_fontsize(22)
        for label in (axis.xaxis.label, axis.yaxis.label, pounds_axis.yaxis.label):
            label.set_color(_CHART_INK)
            label.set_fontfamily(_TERMINAL_FONT_FAMILY)
            label.set_fontsize(17)
        axis.tick_params(
            colors=_CHART_DIM,
            labelcolor=_CHART_INK_SECONDARY,
            labelfontfamily=_TERMINAL_FONT_FAMILY,
            labelsize=14,
        )
        pounds_axis.tick_params(
            colors=_CHART_DIM,
            labelcolor=_CHART_INK_SECONDARY,
            labelfontfamily=_TERMINAL_FONT_FAMILY,
            labelsize=14,
        )
        for spine in (*axis.spines.values(), *pounds_axis.spines.values()):
            spine.set_color(_CHART_DIM)
        if legend is not None:
            legend.get_frame().set_facecolor(_CHART_RAISED)
            legend.get_frame().set_edgecolor(_CHART_DIM)
            for text in legend.get_texts():
                text.set_color(_CHART_INK_SECONDARY)
                text.set_fontfamily(_TERMINAL_FONT_FAMILY)
                text.set_fontsize(15)
    elif theme == "wii":
        axis.title.set_color(_WII_BLUE)
        axis.title.set_fontfamily(_ROUNDED_FONT_FAMILY)
        axis.title.set_fontsize(17)
        axis.title.set_fontweight("bold")
        for label in (axis.xaxis.label, axis.yaxis.label, pounds_axis.yaxis.label):
            label.set_color(_WII_INK)
            label.set_fontfamily(_ROUNDED_FONT_FAMILY)
            label.set_fontsize(13)
        axis.tick_params(
            colors=_WII_SPINE,
            labelcolor=_WII_TICK,
            labelfontfamily=_ROUNDED_FONT_FAMILY,
            labelsize=11,
        )
        pounds_axis.tick_params(
            colors=_WII_SPINE,
            labelcolor=_WII_TICK,
            labelfontfamily=_ROUNDED_FONT_FAMILY,
            labelsize=11,
        )
        for spine in (*axis.spines.values(), *pounds_axis.spines.values()):
            spine.set_color(_WII_SPINE)
        if legend is not None:
            legend.get_frame().set_edgecolor(_WII_EDGE)
            for text in legend.get_texts():
                text.set_color(_WII_INK)
                text.set_fontfamily(_ROUNDED_FONT_FAMILY)
                text.set_fontsize(11)
    figure.tight_layout()
    return figure


def _plot_user(
    axis,
    name: str,
    color: str,
    samples: Sequence[tuple[float, float]],
    *,
    cutoff: float | None = None,
) -> None:
    full_trend = ewma_trend(samples)
    plotted_samples = [
        sample for sample in samples if cutoff is None or sample[0] >= cutoff
    ]
    if not plotted_samples:
        return
    if cutoff is None:
        trend = full_trend
    else:
        trend = [point for point in full_trend if point[0] >= cutoff]
        before = next(
            (point for point in reversed(full_trend) if point[0] < cutoff),
            None,
        )
        if before is not None and trend and trend[0][0] > cutoff:
            after = trend[0]
            fraction = (cutoff - before[0]) / (after[0] - before[0])
            boundary_weight = before[1] + fraction * (after[1] - before[1])
            trend.insert(0, (cutoff, boundary_weight))
    has_curve = len(trend) >= 2
    axis.scatter(
        [_as_datetime(timestamp) for timestamp, _ in plotted_samples],
        [weight for _, weight in plotted_samples],
        s=18,
        alpha=0.35,
        color=color,
        label="_nolegend_" if has_curve else name,
    )
    if not has_curve:
        return
    slope = trend_slope_kg_per_week(full_trend)
    label = (
        name
        if slope is None
        else f"{name} ({slope * POUNDS_PER_KG:+.2f} lb/wk)"
    )
    axis.plot(
        [_as_datetime(timestamp) for timestamp, _ in trend],
        [weight for _, weight in trend],
        linewidth=2.2,
        color=color,
        label=label,
    )


def _as_datetime(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, timezone.utc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="measurement database path")
    parser.add_argument("--out", default="weight.png", help="output PNG path")
    parser.add_argument(
        "--days",
        type=int,
        help="plot only the last N days (trend uses full history)",
    )
    parser.add_argument("--user", type=int, help="only include one user id")
    args = parser.parse_args(argv)
    render_chart(args.db, args.out, args.days, user_id=args.user)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

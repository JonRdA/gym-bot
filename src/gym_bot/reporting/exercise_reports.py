import io
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.cm import ScalarMappable
from matplotlib.colors import Colormap, LinearSegmentedColormap, Normalize
from matplotlib.figure import Figure
from matplotlib.patches import Patch
from matplotlib.ticker import FuncFormatter

from gym_bot.config.service import UserConfigService
from gym_bot.db.repositories import TrainingRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReportRule:
    requires: frozenset[str]
    reports: tuple[tuple[str, str], ...]
    excludes: frozenset[str] = frozenset()

    def applies_to(self, metrics: set[str]) -> bool:
        return self.requires <= metrics and not self.excludes & metrics


REPORT_REGISTRY: tuple[ReportRule, ...] = (
    ReportRule(
        requires=frozenset({"reps"}),
        excludes=frozenset({"weight"}),
        reports=(("total_reps", "Total Reps"),),
    ),
    ReportRule(
        requires=frozenset({"reps", "weight"}),
        reports=(("total_volume", "Total Volume"), ("max_weight", "Max Weight")),
    ),
    ReportRule(
        requires=frozenset({"time"}),
        reports=(("total_time", "Total Time"), ("max_time", "Max Time")),
    ),
    ReportRule(
        requires=frozenset({"time_min", "distance"}),
        reports=(("run_distance", "Distance"), ("run_pace", "Pace")),
    ),
)


@dataclass(frozen=True)
class _SessionSeries:
    dates: list[datetime]
    values: list[float]
    rests: list[Optional[int]]


@dataclass(frozen=True)
class _Run:
    date: datetime
    minutes: float
    km: float
    climb_m: float

    @property
    def pace(self) -> float:
        return self.minutes / self.km

    @property
    def climb_per_km(self) -> float:
        return self.climb_m / self.km


class ExerciseReportingService:
    def __init__(self, training_repo: TrainingRepository, config_service: UserConfigService):
        self._repo = training_repo
        self._config = config_service

    async def get_reportable_exercises(
        self, user_id: int, t0: datetime, t1: datetime
    ) -> list[str]:
        """Exercises logged in the period within a workout that still contains them."""
        config = await self._config.get_config(user_id)
        trainings = await self._repo.find_between_dates(user_id, t0, t1)
        return sorted(
            {
                exercise.name
                for training in trainings
                for workout in training.workouts
                for exercise in workout.exercises
                if exercise.sets and exercise.name in config.workouts.get(workout.name, [])
            }
        )

    async def get_available_reports(
        self, user_id: int, exercise_name: str
    ) -> list[tuple[str, str]]:
        config = await self._config.get_config(user_id)
        exercise_config = config.get_exercise(exercise_name)
        if not exercise_config:
            return []

        metrics = set(exercise_config.metrics)
        reports = []
        for rule in REPORT_REGISTRY:
            if rule.applies_to(metrics):
                reports.extend(rule.reports)
        return sorted(set(reports))

    async def generate_report(
        self,
        report_type: str,
        user_id: int,
        exercise_name: str,
        t0: datetime,
        t1: datetime,
    ) -> Optional[dict[str, Any]]:
        sessions = await self._get_exercise_sessions(user_id, exercise_name, t0, t1)
        if not sessions:
            return None

        generators = {
            "total_reps": self._report_total_reps,
            "total_volume": self._report_total_volume,
            "max_weight": self._report_max_weight,
            "total_time": self._report_total_time,
            "max_time": self._report_max_time,
            "run_distance": self._report_run_distance,
            "run_pace": self._report_run_pace,
        }

        generator = generators.get(report_type)
        if not generator:
            return {"text": f"Report type '{report_type}' is not implemented."}

        return generator(sessions, exercise_name)

    async def _get_exercise_sessions(
        self, user_id: int, exercise_name: str, t0: datetime, t1: datetime
    ) -> list[dict[str, Any]]:
        config = await self._config.get_config(user_id)
        relevant_workouts = config.get_workouts_for_exercise(exercise_name)
        if not relevant_workouts:
            return []

        trainings = await self._repo.find_with_workout_filter(
            user_id, t0, t1, include=relevant_workouts
        )

        sessions = []
        for training in trainings:
            sets = []
            rest = None
            for workout in training.workouts:
                if workout.name in relevant_workouts:
                    for exercise in workout.exercises:
                        if exercise.name == exercise_name:
                            sets.extend(s.metrics for s in exercise.sets)
                            if exercise.rest is not None:
                                rest = exercise.rest
            if sets:
                sessions.append({"date": training.date, "sets": sets, "rest": rest})

        return sorted(sessions, key=lambda x: x["date"])

    # --- Report generators ---

    def _report_total_reps(self, sessions: list[dict], exercise_name: str) -> dict:
        series = _per_session(sessions, lambda sets: sum(m.get("reps", 0) for m in sets))
        if not series.values:
            return {"text": f"No reps data found for {exercise_name}."}

        title = f"{_title(exercise_name)}: Reps per Session"
        text = (
            f"*{title}*\n\n"
            f"Max reps in a day: *{max(series.values):,.0f}*\n"
            f"Last session: *{series.values[-1]:,.0f}*"
        )
        return {"text": text, "chart": _session_bar_chart(series, title, "Total Reps")}

    def _report_total_volume(self, sessions: list[dict], exercise_name: str) -> dict:
        series = _per_session(
            sessions, lambda sets: sum(m.get("reps", 0) * m.get("weight", 0) for m in sets)
        )
        if not series.values:
            return {"text": f"No volume data found for {exercise_name}."}

        title = f"{_title(exercise_name)}: Volume (reps x kg)"
        text = (
            f"*{title}*\n\n"
            f"*{len(series.values)} sessions*\n"
            f"Max volume in a day: *{max(series.values):,.0f} reps x kg*"
        )
        return {"text": text, "chart": _session_bar_chart(series, title, "Volume (reps x kg)")}

    def _report_max_weight(self, sessions: list[dict], exercise_name: str) -> dict:
        series = _per_session(
            sessions, lambda sets: max((m.get("weight", 0) for m in sets), default=0)
        )
        if not series.values:
            return {"text": f"No weight data found for {exercise_name}."}

        title = f"{_title(exercise_name)}: Max Weight (kg)"
        text = (
            f"*{title}*\n\n"
            f"All-time max: *{max(series.values):,.1f} kg*\n"
            f"Last session: *{series.values[-1]:,.1f} kg*"
        )
        return {"text": text, "chart": _session_bar_chart(series, title, "Max Weight (kg)")}

    def _report_total_time(self, sessions: list[dict], exercise_name: str) -> dict:
        series = _per_session(sessions, lambda sets: sum(m.get("time", 0) for m in sets))
        if not series.values:
            return {"text": f"No time data found for {exercise_name}."}

        title = f"{_title(exercise_name)}: Total Time (s)"
        text = (
            f"*{title}*\n\n"
            f"Max total in a day: *{max(series.values)}s*\n"
            f"Last session: *{series.values[-1]}s*"
        )
        return {"text": text, "chart": _session_bar_chart(series, title, "Total Time (s)")}

    def _report_max_time(self, sessions: list[dict], exercise_name: str) -> dict:
        series = _per_session(
            sessions, lambda sets: max((m.get("time", 0) for m in sets), default=0)
        )
        if not series.values:
            return {"text": f"No time data found for {exercise_name}."}

        title = f"{_title(exercise_name)}: Max Hold (s)"
        text = (
            f"*{title}*\n\n"
            f"All-time max: *{max(series.values)}s*\n"
            f"Last session: *{series.values[-1]}s*"
        )
        return {"text": text, "chart": _session_bar_chart(series, title, "Max Hold (s)")}

    def _report_run_distance(self, sessions: list[dict], exercise_name: str) -> dict:
        runs = _collect_runs(sessions)
        if not runs:
            return {"text": f"No run data found for {exercise_name}."}

        title = f"{_title(exercise_name)}: Distance"
        text = f"*{title}*\n\nLongest run: *{max(r.km for r in runs):.1f} km*"
        chart = _bar_chart(
            [r.date for r in runs], [r.km for r in runs], title, "Distance (km)", _climb_key(runs)
        )
        return {"text": text, "chart": chart}

    def _report_run_pace(self, sessions: list[dict], exercise_name: str) -> dict:
        runs = _collect_runs(sessions)
        if not runs:
            return {"text": f"No run data found for {exercise_name}."}

        title = f"{_title(exercise_name)}: Pace"
        text = f"*{title}*\n\nBest pace: *{_format_pace(min(r.pace for r in runs))} /km*"
        chart = _bar_chart(
            [r.date for r in runs], [r.pace for r in runs], title, "Pace (min/km)",
            _climb_key(runs), y_format=_format_pace,
        )
        return {"text": text, "chart": chart}


# --- Helpers ---

def _title(exercise_name: str) -> str:
    return exercise_name.replace("_", " ").title()


def _per_session(
    sessions: list[dict], value: Callable[[list[dict]], float]
) -> _SessionSeries:
    dates, values, rests = [], [], []
    for s in sessions:
        v = value(s["sets"])
        if v > 0:
            dates.append(s["date"])
            values.append(v)
            rests.append(s.get("rest"))
    return _SessionSeries(dates=dates, values=values, rests=rests)


def _collect_runs(sessions: list[dict]) -> list[_Run]:
    runs = []
    for s in sessions:
        minutes = sum(m.get("time_min", 0) for m in s["sets"])
        km = sum(m.get("distance", 0) for m in s["sets"]) / 1000
        climb = sum(m.get("elevation", 0) for m in s["sets"])
        if minutes > 0 and km > 0:
            runs.append(_Run(date=s["date"], minutes=minutes, km=km, climb_m=climb))
    return runs


def _format_pace(minutes_per_km: float) -> str:
    seconds = round(minutes_per_km * 60)
    return f"{seconds // 60}:{seconds % 60:02d}"


_BAR_COLOR = "#2f5d8a"
_GRID_COLOR = "#e8e8e8"
_AXIS_COLOR = "#888888"
_TEXT_COLOR = "#2b2b2b"
_MISSING_COLOR = "#c8c8c8"
_EFFORT_CMAP = LinearSegmentedColormap.from_list(
    "effort", ["#2e9e5b", "#c8b42a", "#e8743b", "#a3202a"]
)  # easy (green) -> hard (red)
_MIN_CLIMB_SCALE = 15  # m/km; keeps near-flat periods from looking hilly
_REST_NORM = Normalize(vmin=60, vmax=300)  # seconds; outside values clamp to the ends
_REST_TICKS = [60, 120, 180, 240, 300]

_MIN_DATE_PAD = timedelta(days=3)
_MIN_BAR_WIDTH = 0.7


@dataclass(frozen=True)
class _ColorKey:
    """Colors marks by a secondary value and draws the matching key under the chart."""

    values: list[Optional[float]]
    norm: Normalize
    cmap: Colormap
    label: str
    missing_label: str = ""
    ticks: Optional[list[float]] = None
    tick_format: Optional[Callable[[float], str]] = None
    extend: str = "neither"

    def colors(self) -> list:
        return [_MISSING_COLOR if v is None else self.cmap(self.norm(v)) for v in self.values]

    def draw(self, fig: Figure, ax: Axes) -> None:
        cbar = fig.colorbar(
            ScalarMappable(norm=self.norm, cmap=self.cmap), ax=ax, location="bottom",
            shrink=0.7, aspect=30, extend=self.extend, ticks=self.ticks,
        )
        cbar.set_label(self.label, fontsize=10, color=_TEXT_COLOR)
        cbar.outline.set_visible(False)
        cbar.ax.tick_params(colors=_AXIS_COLOR, labelsize=9, length=0)
        if self.tick_format:
            cbar.ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: self.tick_format(v)))

        if None in self.values:
            fig.legend(
                handles=[Patch(color=_MISSING_COLOR, label=self.missing_label)],
                loc="outside lower center",
                frameon=False,
                fontsize=10,
                labelcolor=_TEXT_COLOR,
            )


def _rest_key(rests: list[Optional[int]]) -> Optional[_ColorKey]:
    if all(r is None for r in rests):
        return None
    return _ColorKey(
        values=rests,
        norm=_REST_NORM,
        cmap=_EFFORT_CMAP.reversed(),
        label="Rest (min)",
        missing_label="No rest logged",
        ticks=_REST_TICKS,
        tick_format=lambda v: f"{v / 60:g}",
        extend="both",
    )


def _climb_key(runs: list[_Run]) -> Optional[_ColorKey]:
    climbs = [r.climb_per_km for r in runs]
    if not any(climbs):
        return None
    return _ColorKey(
        values=climbs,
        norm=Normalize(vmin=0, vmax=max(_MIN_CLIMB_SCALE, max(climbs))),
        cmap=_EFFORT_CMAP,
        label="Climb (m/km)",
    )


def _session_bar_chart(series: _SessionSeries, title: str, ylabel: str) -> Optional[io.BytesIO]:
    return _bar_chart(series.dates, series.values, title, ylabel, _rest_key(series.rests))


def _bar_chart(
    dates: list[datetime],
    values: list[float],
    title: str,
    ylabel: str,
    color_key: Optional[_ColorKey] = None,
    y_format: Optional[Callable[[float], str]] = None,
) -> Optional[io.BytesIO]:
    if not dates:
        return None

    def draw(fig: Figure, ax: Axes) -> None:
        ax.bar(
            dates, values, width=_bar_width(dates),
            color=color_key.colors() if color_key else _BAR_COLOR,
            edgecolor="none", zorder=2,
        )
        if y_format:
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: y_format(v)))
        if color_key:
            color_key.draw(fig, ax)

    return _render_chart(dates, title, ylabel, draw)


def _bar_width(dates: list[datetime]) -> float:
    days = sorted({d.date() for d in dates})
    gaps = [(b - a).days for a, b in zip(days, days[1:])]
    return max(_MIN_BAR_WIDTH, 0.8 * min(gaps, default=0))


def _render_chart(
    dates: list[datetime],
    title: str,
    ylabel: str,
    draw: Callable[[Figure, Axes], None],
) -> Optional[io.BytesIO]:
    fig, ax = plt.subplots(figsize=(5.5, 7.5), dpi=160, layout="constrained")
    try:
        draw(fig, ax)
        _style_axes(ax, dates, title, ylabel)

        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight", facecolor="white")
        buf.seek(0)
        return buf
    except Exception:
        logger.error("Failed to generate chart", exc_info=True)
        return None
    finally:
        plt.close(fig)


def _date_limits(dates: list[datetime]) -> tuple[datetime, datetime]:
    first, last = min(dates), max(dates)
    pad = max((last - first) * 0.05, _MIN_DATE_PAD)
    return first - pad, last + pad


def _style_axes(ax: Axes, dates: list[datetime], title: str, ylabel: str) -> None:
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=6))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))

    ax.set_title(title, fontsize=15, pad=16, color=_TEXT_COLOR, fontweight="semibold")
    ax.set_ylabel(ylabel, fontsize=12, labelpad=10, color=_TEXT_COLOR)

    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(_AXIS_COLOR)
    ax.spines["bottom"].set_color(_AXIS_COLOR)

    ax.tick_params(axis="both", colors=_AXIS_COLOR, labelsize=11, length=0)
    ax.yaxis.grid(True, linestyle="-", linewidth=0.7, color=_GRID_COLOR, zorder=1)
    ax.set_axisbelow(True)
    ax.set_xlim(*_date_limits(dates))

    for label in ax.get_xticklabels():
        label.set_rotation(35)
        label.set_horizontalalignment("right")

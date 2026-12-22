"""Plot timing and heap-over-time results from a benchmark run."""

import argparse
import csv
import math
import os
import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple
from textwrap import fill


TIMING_FIELDS = ("group", "case", "name", "algorithm", "run", "seconds")
ALGORITHMS = {
    "masked": ("masked", "#0072B2"),
    "tensor": ("tensor", "#D55E00"),
}
MIB = 1024**2
GIB = 1024**3
HEAPTRACK_PRINT_OPTIONS = ("-p", "0", "-a", "0", "-T", "0")


class HeapSeries(NamedTuple):
    time_unit: str
    samples: list[tuple[float, int]]


def memory_unit(max_bytes):
    return ("GiB", GIB) if max_bytes >= GIB else ("MiB", MIB)


def time_unit_label(unit):
    if unit == "s":
        return "с"
    return unit


def read_rows(path, fields):
    with path.open(encoding="utf-8", newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        try:
            if rows.fieldnames != list(fields):
                raise ValueError(f"{path}: expected columns {','.join(fields)}")
            for row in rows:
                location = f"{path}:{rows.line_num}"
                if None in row or None in row.values():
                    raise ValueError(f"{location}: expected {len(fields)} columns")
                if not row["group"].strip() or not row["case"].strip():
                    raise ValueError(f"{location}: group and case must not be empty")
                if row["algorithm"] not in ALGORITHMS:
                    raise ValueError(f"{location}: unknown algorithm {row['algorithm']!r}")
                yield location, row
        except csv.Error as error:
            raise ValueError(f"{path}:{rows.line_num}: {error}") from error


def number(row, field, convert, location):
    try:
        value = convert(row[field])
        if value < 0 or not math.isfinite(value):
            raise ValueError
    except (ValueError, OverflowError) as error:
        raise ValueError(f"{location}: invalid {field}: {row[field]!r}") from error
    return value


def read_timings(path):
    names = {}
    runs = {}
    for location, row in read_rows(path, TIMING_FIELDS):
        case = (row["group"], row["case"])
        names.setdefault(case, row["name"])
        key = (case, row["algorithm"])
        samples = runs.setdefault(key, {})
        run = number(row, "run", int, location)
        if run in samples:
            raise ValueError(f"{location}: duplicate timing run for {case} ({row['algorithm']})")
        samples[run] = number(row, "seconds", float, location)
    if not runs:
        raise ValueError(f"{path}: no timing measurements")
    means, stds, counts = {}, {}, {}
    for key, samples in runs.items():
        values = list(samples.values())
        mean = sum(values) / len(values)
        means[key] = mean
        counts[key] = len(values)
        if len(values) > 1:
            variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
            stds[key] = math.sqrt(variance)
        else:
            stds[key] = 0.0
    return names, means, stds, counts


def average_times(case_means):
    """Average the per-case mean times of each algorithm over all cases."""
    by_algorithm = {}
    for (_, algorithm), value in case_means.items():
        by_algorithm.setdefault(algorithm, []).append(value)
    return {algorithm: sum(values) / len(values)
            for algorithm, values in by_algorithm.items()}


def parse_massif(text):
    """Parse heaptrack_print's massif-compatible output."""
    time_unit = "s"
    samples = []
    current_time = None
    for line in text.splitlines():
        if line.startswith("time_unit:"):
            time_unit = line.partition(":")[2].strip() or "s"
        elif line.startswith("time="):
            try:
                current_time = float(line.partition("=")[2])
            except ValueError as error:
                raise ValueError(f"invalid heaptrack snapshot time: {line!r}") from error
        elif line.startswith("mem_heap_B="):
            if current_time is None:
                raise ValueError("heaptrack massif output has mem_heap_B without time")
            try:
                heap = int(line.partition("=")[2])
            except ValueError as error:
                raise ValueError(f"invalid heaptrack heap size: {line!r}") from error
            samples.append((current_time, heap))
            current_time = None
    if not samples:
        raise ValueError("heaptrack massif output contains no snapshots")
    return HeapSeries(time_unit, samples)


def extract_heap_series(trace, printer="heaptrack_print"):
    """Extract (time, heap bytes) snapshots from a Heaptrack trace."""
    with tempfile.TemporaryDirectory(prefix="heaptrack-massif-") as directory:
        massif = Path(directory) / "massif.txt"
        env = dict(os.environ, LC_ALL="C")
        subprocess.run(
            [printer, "-f", str(trace), *HEAPTRACK_PRINT_OPTIONS, "-M", str(massif)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            check=True,
        )
        return parse_massif(massif.read_text(encoding="utf-8"))


def case_title(prefix, case, name):
    group, case_id = case
    title = f"{prefix}: {group} / {case_id}"
    if name:
        title += "\n" + fill(name, width=70)
    return title


def draw_time_chart(path, title, values, stds=None, counts=None):
    from matplotlib import rc_context
    from matplotlib.backends.backend_svg import FigureCanvasSVG
    from matplotlib.figure import Figure
    from matplotlib.patches import Patch

    stds = stds or {}
    counts = counts or {}
    with rc_context({"svg.fonttype": "none", "text.parse_math": False}):
        figure = Figure(figsize=(8, 5), layout="constrained")
        FigureCanvasSVG(figure)
        ax = figure.subplots()
        figure.suptitle(title, fontweight="bold")
        legend = []
        positions = []
        tick_labels = []
        for index, (algorithm, (label, color)) in enumerate(ALGORITHMS.items()):
            value = values.get(algorithm)
            if value is None:
                continue
            n = counts.get(algorithm)
            std = stds.get(algorithm)
            legend_label = label
            if n is not None:
                legend_label = f"{label} (n={n}"
                legend_label += f", σ={std:.3g})" if std else ")"
            legend.append(Patch(facecolor=color, label=legend_label))
            positions.append(index)
            tick_labels.append(label)
            bar_kwargs = {"width": 0.55, "color": color, "zorder": 2}
            if std:
                bar_kwargs.update({"yerr": std, "capsize": 5, "error_kw": {"ecolor": "black"}})
            ax.bar(index, value, **bar_kwargs)
        ax.set_xticks(positions, tick_labels)
        ax.set_xlabel("Алгоритм")
        ax.set_ylabel("Среднее время (секунды)")
        ax.set_ylim(bottom=0)
        ax.grid(axis="y", alpha=0.3)
        ax.set_axisbelow(True)
        ax.legend(handles=legend, loc="upper right", frameon=False)
        figure.savefig(path)


def draw_memory_chart(path, title, series):
    from matplotlib import rc_context
    from matplotlib.backends.backend_svg import FigureCanvasSVG
    from matplotlib.figure import Figure
    from matplotlib.patches import Patch

    max_bytes = max(
        (heap for extracted in series.values() for _, heap in extracted.samples),
        default=0,
    )
    unit, divisor = memory_unit(max_bytes)
    time_unit = next(iter(series.values())).time_unit
    with rc_context({"svg.fonttype": "none", "text.parse_math": False}):
        figure = Figure(figsize=(10, 5.5), layout="constrained")
        FigureCanvasSVG(figure)
        ax = figure.subplots()
        figure.suptitle(title, fontweight="bold")
        legend = []
        for algorithm, (label, color) in ALGORITHMS.items():
            legend.append(Patch(facecolor=color, label=label))
            extracted = series.get(algorithm)
            if extracted is None:
                continue
            times = [time for time, _ in extracted.samples]
            heap = [size / divisor for _, size in extracted.samples]
            ax.plot(times, heap, color=color, label=label, linewidth=1.8, zorder=2)
        ax.set_xlabel(f"Время ({time_unit_label(time_unit)})")
        ax.set_ylabel(f"Потребление памяти ({unit})")
        ax.set_xlim(left=0)
        ax.set_ylim(bottom=0)
        ax.grid(alpha=0.3)
        ax.set_axisbelow(True)
        ax.legend(handles=legend, loc="upper right", frameon=False)
        figure.savefig(path)


def plot_results(run_dir):
    names, means, stds, counts = read_timings(run_dir / "timings.csv")
    output = run_dir / "plots"
    output.mkdir(exist_ok=True)
    for stale in output.rglob("*.svg"):
        stale.unlink()

    for case, name in names.items():
        group, case_id = case
        case_dir = output / group / case_id
        case_dir.mkdir(parents=True, exist_ok=True)
        draw_time_chart(
            case_dir / "time.svg",
            case_title("Среднее время", case, name),
            {algorithm: value for (case_key, algorithm), value in means.items()
             if case_key == case},
            {algorithm: value for (case_key, algorithm), value in stds.items()
             if case_key == case},
            {algorithm: value for (case_key, algorithm), value in counts.items()
             if case_key == case},
        )
        series = {}
        for algorithm in ALGORITHMS:
            trace = run_dir / "raw" / group / case_id / algorithm / "heaptrack.zst"
            if trace.is_file():
                series[algorithm] = extract_heap_series(trace)
        if series:
            draw_memory_chart(
                case_dir / "memory.svg",
                case_title("Потребление памяти", case, name),
                series,
            )

    draw_time_chart(
        output / "summary.svg",
        "Среднее время по всем запросам",
        average_times(means),
    )
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "run_dir",
        type=Path,
        nargs="?",
        default=Path("results"),
        help="directory containing timings.csv and raw/ (default: results)",
    )
    args = parser.parse_args(argv)
    try:
        output = plot_results(args.run_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(f"Plots written to {output}")


if __name__ == "__main__":
    main()

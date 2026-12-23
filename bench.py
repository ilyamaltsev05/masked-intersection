import argparse
import csv
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib


DEFAULT_GROUP = ["yago-2s"]
DEFAULT_WARMUPS = 3
DEFAULT_RUNS = 10
ALGORITHMS = ("masked", "tensor")
RAW_TIMING_FIELDS = ("Run", "Time", "Return code", "stderr")
COMMON_FIELDS = ("group", "case", "name", "algorithm")
TIMING_FIELDS = (*COMMON_FIELDS, "run", "seconds")
MEMORY_FIELDS = (*COMMON_FIELDS, "peak_heap_bytes", "peak_rss_bytes")
PRINT_OPTIONS = ("-p", "0", "-a", "0", "-T", "0")
PATH_KEYS = ("graph_dir", "query_dir", "graph_source", "query_source")


def fill_paths(layout, case):
    reverse = "-rev" if case["reverse"] else ""
    return {
        key: layout[key].replace("{query}", str(case["query"])).replace("{rev}", reverse)
        for key in PATH_KEYS
    }


class RunFailure(Exception):
    def __init__(self, message, return_code=None, stderr=""):
        super().__init__(message)
        self.return_code = return_code
        self.stderr = stderr


def input_paths(run):
    graph = Path(run["graph_dir"])
    query = Path(run["query_dir"])
    labels = list(run["alphabeth_range"])
    if not 1 <= len(labels) <= 64 or len(set(labels)) != len(labels):
        raise ValueError(f"{query}: expected 1–64 distinct label IDs")
    suffix = ".mtx" if (query / f"{labels[0]}.mtx").is_file() else ".txt"
    graph_matrices = [graph / f"{label}{suffix}" for label in labels]
    query_matrices = [query / f"{label}{suffix}" for label in labels]
    sources = [
        Path(run.get("graph_source", graph)) / f"states{suffix}",
        Path(run.get("query_source", query)) / f"states{suffix}",
    ]
    for path in [*graph_matrices, *query_matrices, *sources]:
        if not path.is_file():
            raise FileNotFoundError(f"missing benchmark input: {path}")
    return {
        "labels": labels,
        "graph_matrices": [str(path.absolute()) for path in graph_matrices],
        "query_matrices": [str(path.absolute()) for path in query_matrices],
        "masked_sources": [str(path.absolute()) for path in sources],
    }


def prepare_cases(experiment, groups, cases):
    selected = []
    seen = set()
    for group, spec in experiment.items():
        if groups and group not in groups:
            continue
        layout = {key: spec[key] for key in PATH_KEYS}
        for config in spec["cases"]:
            case = str(config["query"])
            if cases and case not in cases:
                continue
            if any(not part or part in {".", ".."} or Path(part).name != part for part in (group, case)):
                raise ValueError(f"invalid benchmark group/case: {group!r}/{case!r}")
            if (group, case) in seen:
                raise ValueError(f"duplicate benchmark group/case: {group}/{case}")
            seen.add((group, case))
            filled = {**config, **fill_paths(layout, config)}
            inputs = input_paths(filled)
            matrices = [str(len(inputs["labels"])), *inputs["graph_matrices"], *inputs["query_matrices"]]
            selected.append({
                "group": group,
                "case": case,
                "name": config["name"],
                "inputs": inputs,
                "commands": {
                    "masked": [str(Path("build/masked").absolute()), *matrices, *inputs["masked_sources"]],
                    "tensor": [str(Path("build/tensor").absolute()), *matrices],
                },
            })
    if not selected:
        raise ValueError("no benchmark cases match the selection")
    return selected


def numeric_seconds(stdout):
    seconds = stdout.strip()
    try:
        value = float(seconds)
    except ValueError:
        value = float("nan")
    if not seconds.isascii() or "_" in seconds or not math.isfinite(value) or value < 0:
        raise ValueError(f"expected a single nonnegative numeric time on stdout, got {stdout!r}")
    return seconds


def log_failure(failures, common, reason, *, run=None, return_code=None, stderr=""):
    entry = dict(zip(COMMON_FIELDS, common))
    if run is not None:
        entry["run"] = run
    entry["return_code"] = return_code
    entry["stderr"] = stderr
    entry["reason"] = reason
    failures.append(entry)


def write_failed(path, failures):
    def toml_string(value):
        return json.dumps(value, ensure_ascii=False)

    lines = []
    for failure in failures:
        lines.append("[[failed]]")
        for field in COMMON_FIELDS:
            lines.append(f"{field} = {toml_string(failure[field])}")
        if "run" in failure:
            lines.append(f"run = {int(failure['run'])}")
        if failure.get("return_code") is not None:
            lines.append(f"return_code = {int(failure['return_code'])}")
        lines.append(f"stderr = {toml_string(failure.get('stderr', ''))}")
        lines.append(f"reason = {toml_string(failure.get('reason', ''))}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def run_process(command, *, timeout, phase, **kwargs):
    if timeout is None:
        return subprocess.run(command, **kwargs)
    if timeout <= 0:
        raise RunFailure(f"{phase} timeout: no time left")
    if kwargs.pop("capture_output", False):
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with subprocess.Popen(command, start_new_session=True, **kwargs) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Heaptrack starts the measured program and other helpers.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, stderr = process.communicate()
            raise RunFailure(f"{phase} timeout", process.returncode, stderr or "") from None
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def record_timings(command, raw_path, timings, common, args, env, failures):
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    with raw_path.open("x", newline="", encoding="utf-8") as file:
        raw = csv.writer(file, delimiter=";")
        raw.writerow(RAW_TIMING_FIELDS)
        warmups = 0 if common[3] == "tensor" else args.warmup_runs
        runs = 1 if common[3] == "tensor" else args.runs
        for _ in range(warmups):
            try:
                result = run_process(command, timeout=args.timeout, phase="warmup",
                                     capture_output=True, text=True, env=env)
            except RunFailure as exc:
                log_failure(failures, common, str(exc), run=0, return_code=exc.return_code, stderr=exc.stderr)
                continue
            if result.returncode != 0:
                log_failure(failures, common, "warmup non-zero exit", run=0,
                            return_code=result.returncode, stderr=result.stderr)
        for run in range(1, runs + 1):
            try:
                result = run_process(command, timeout=args.timeout, phase="timing",
                                     capture_output=True, text=True, env=env)
            except RunFailure as exc:
                raw.writerow([run, "", exc.return_code, str(exc) + (f"\n{exc.stderr}" if exc.stderr else "")])
                log_failure(failures, common, str(exc), run=run, return_code=exc.return_code, stderr=exc.stderr)
                continue
            raw.writerow([run, result.stdout.strip(), result.returncode, result.stderr])
            if result.returncode != 0:
                log_failure(failures, common, "non-zero exit", run=run,
                            return_code=result.returncode, stderr=result.stderr)
                continue
            try:
                seconds = numeric_seconds(result.stdout)
            except ValueError as exc:
                log_failure(failures, common, str(exc), run=run,
                            return_code=result.returncode, stderr=result.stderr)
                continue
            timings.writerow([*common, run, seconds])


def memory_bytes(text):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)", text.strip())
    if match:
        number, unit = match.groups()
        unit = unit.upper()
        if unit in {"", "B", "BYTE", "BYTES"}:
            return round(Decimal(number))
        for power, prefix in enumerate("KMGTPE", 1):
            if unit in {prefix, prefix + "B"}:
                return round(Decimal(number) * 1000**power)
            if unit in {prefix + "I", prefix + "IB"}:
                return round(Decimal(number) * 1024**power)
    raise ValueError(f"unrecognized Heaptrack memory size: {text!r}")


def memory_peaks(report):
    lines = dict(line.strip().partition(":")[::2] for line in report.splitlines() if ":" in line)
    heap = lines.get("peak heap memory consumption")
    rss = lines.get("peak RSS (including heaptrack overhead)", lines.get("peak RSS"))
    if heap is None or rss is None:
        raise ValueError("heaptrack_print report is missing peak heap or peak RSS")
    return memory_bytes(heap), memory_bytes(rss)


def record_memory(command, output, profiler, printer, env, timeout):
    output.parent.mkdir(parents=True, exist_ok=True)
    # Older Heaptrack launchers misparse spaces and expand %p/%h in -o.
    # Use a private working directory and a literal filename, then publish the trace.
    deadline = None if timeout is None else time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix=".heaptrack-", dir=output.parent) as directory:
        stage = Path(directory)
        result = run_process([profiler, "--record-only", "-o", "recording", *command],
                             timeout=timeout, phase="heaptrack", cwd=stage, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        traces = list(stage.iterdir())
        if result.returncode != 0:
            raise RunFailure("heaptrack non-zero exit", result.returncode, result.stderr or "")
        if len(traces) != 1 or traces[0].name.split(".", 1)[0] != "recording" or not traces[0].is_file():
            raise RunFailure(f"expected one Heaptrack trace in {stage}", result.returncode, result.stderr or "")
        trace = output.with_name(output.name + traces[0].name[len("recording"):])
        trace.hardlink_to(traces[0])  # Publish without replacing any pre-existing file.
    report_path = output.with_name(output.name + ".heaptrack_print.txt")
    with report_path.open("x", encoding="utf-8") as report:
        printed = run_process([printer, "-f", str(trace), *PRINT_OPTIONS],
                              timeout=None if deadline is None else deadline - time.monotonic(),
                              phase="heaptrack_print", stdout=report,
                              stderr=subprocess.PIPE, text=True, env=env)
    if printed.returncode != 0:
        raise RunFailure("heaptrack_print non-zero exit", printed.returncode, printed.stderr or "")
    try:
        return memory_peaks(report_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RunFailure(str(exc), printed.returncode, printed.stderr or "") from exc


def create_run_dir(path):
    directory = Path(path) if path else Path("results")
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    return directory.resolve()


def main():
    parser = argparse.ArgumentParser(description="Benchmark masked and tensor intersection")
    parser.add_argument("--warmup_runs", type=int, default=DEFAULT_WARMUPS, help="number of warmup runs")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="number of timed runs per case and algorithm")
    parser.add_argument("--timeout", type=float, default=0, help="seconds per attempt (0 disables the timeout)")
    parser.add_argument("--group", nargs="*", default=DEFAULT_GROUP, help="experiment groups to run")
    parser.add_argument("--case", nargs="+", help="only run these query directory names")
    parser.add_argument("--algorithm", nargs="+", choices=ALGORITHMS, default=list(ALGORITHMS),
                        help="algorithms to benchmark (default: masked and tensor)")
    parser.add_argument("--run-dir", type=Path, help="directory for all results (default: results)")
    args = parser.parse_args()
    if min(args.runs, args.warmup_runs) < 0:
        parser.error("--runs and --warmup_runs must be nonnegative")
    if not math.isfinite(args.timeout) or args.timeout < 0:
        parser.error("--timeout must be a finite nonnegative number")
    args.timeout = args.timeout or None
    algorithms = list(dict.fromkeys(args.algorithm))

    try:
        config_path = Path("experiment.toml")
        with config_path.open("rb") as file:
            experiment = tomllib.load(file)
        cases = prepare_cases(experiment, args.group, args.case)
        profiler, printer = shutil.which("heaptrack"), shutil.which("heaptrack_print")
        if not profiler or not printer:
            raise FileNotFoundError("heaptrack and heaptrack_print must be on PATH")
        profiler, printer = map(os.path.abspath, (profiler, printer))
        env = dict(os.environ, LC_ALL="C")
        run_dir = create_run_dir(args.run_dir)
        failed_path = run_dir / "failed.toml"
        failed_path.write_text("", encoding="utf-8")
        failures = []

        with (run_dir / "timings.csv").open("x", newline="", encoding="utf-8") as time_file, \
             (run_dir / "memory.csv").open("x", newline="", encoding="utf-8") as memory_file:
            timings, memory = csv.writer(time_file), csv.writer(memory_file)
            timings.writerow(TIMING_FIELDS)
            memory.writerow(MEMORY_FIELDS)
            for case in cases:
                print(case["name"], flush=True)
                for algorithm in algorithms:
                    command = case["commands"][algorithm]
                    common = (case["group"], case["case"], case["name"], algorithm)
                    raw = run_dir / "raw" / case["group"] / case["case"] / algorithm
                    record_timings(command, raw / "time.csv", timings, common, args, env, failures)
                for algorithm in algorithms:
                    command = case["commands"][algorithm]
                    common = (case["group"], case["case"], case["name"], algorithm)
                    raw = run_dir / "raw" / case["group"] / case["case"] / algorithm
                    try:
                        peaks = record_memory(command, raw / "heaptrack", profiler, printer, env, args.timeout)
                    except RunFailure as exc:
                        log_failure(failures, common, str(exc), return_code=exc.return_code, stderr=exc.stderr)
                        continue
                    memory.writerow([*common, *peaks])
        write_failed(failed_path, failures)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"benchmark: {exc}\n")


if __name__ == "__main__":
    main()

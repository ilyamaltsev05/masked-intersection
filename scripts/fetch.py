"""Fetch benchmark datasets and prepare the cases in experiment.toml."""

import argparse
import bz2
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .invert_queries import compile_queries, deprefix_queries, write_empty, write_states
from .transpose_graph import case_label_ids, deduplicate_matrix, read_header, transpose_matrix
from .yago2s_to_nt import convert as yago2s_to_nt


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATASETS = {
    "yago-2s": ("Yago-2S", "https://yago-knowledge.org/data/yago2s/yago-2.5.3-turtle-simple.7z"),
    "wikidata": ("Wikidata", "https://api.figshare.com/v2/file/download/34816081"),
}
WIKIDATA_ENTITY = b"<http://www.wikidata.org/entity/"
WIKIDATA_PROPERTY = b"<http://www.wikidata.org/prop/direct/"
SEED = "<__fixed_endpoint__>"
OUTPUT_PATHS = ("graph_dir", "query_dir", "graph_source", "query_source")


def cached_archive(dataset, cache):
    url = DATASETS[dataset][1]
    name = "truthy_direct_properties.nt.bz2" if dataset == "wikidata" else url.rsplit("/", 1)[1]
    return cache / name


def download(dataset, archive, offline=False):
    _, url = DATASETS[dataset]
    if not archive.exists():
        if offline:
            raise FileNotFoundError(f"{archive}: not cached; provide a local archive or run without --offline")
        partial = archive.with_suffix(archive.suffix + ".part")
        print(f"Downloading {dataset} to {archive}", flush=True)
        subprocess.run(
            ["curl", "--fail", "--location", "--retry", "3", "--continue-at", "-",
             "--output", partial, url],
            check=True,
        )
        partial.rename(archive)
    return archive


def workspace_output(path):
    path = Path(os.path.abspath(path))
    root = Path.cwd()
    if path == root or not path.is_relative_to(root):
        raise ValueError(f"{path}: preparation output must be under {root}")
    relative = path.relative_to(root)
    if any(part.is_symlink() for part in (relative, *relative.parents)):
        raise ValueError(f"{path}: preparation outputs cannot use symlink paths")
    return relative


def case_id(case):
    return str(case["query"])


def fill_paths(layout, case):
    reverse = "-rev" if case["reverse"] else ""
    return {
        key: layout[key].replace("{query}", str(case["query"])).replace("{rev}", reverse)
        for key in OUTPUT_PATHS
    }


def select_queries(dataset, pipeline, cases, work):
    upstream = work / "upstream.txt"
    deprefix_queries(pipeline, upstream)
    rows = upstream.read_text().splitlines()
    by_id = {row.split(",", 1)[0]: row for row in rows if row}
    ids = {case_id(case) for case in cases}
    if ids - by_id.keys():
        raise ValueError(f"{dataset}: unknown LA-RPQ query IDs: {sorted(ids - by_id.keys())}")
    selected = work / "selected.txt"
    selected.write_text("".join(row + "\n" for key, row in by_id.items() if key in ids))
    return selected


def wikidata_token(token, namespace):
    if token.startswith(namespace) and token.endswith(b">"):
        return b"<" + token[len(namespace):]
    return None


def project_wikidata(archive, queries, output, full=False):
    """Apply LA-RPQ's entity-to-entity filter before its graph converter."""
    predicates = set()
    fixed = set()
    for row in queries.read_text().splitlines():
        head, expression, target = row.split()
        source = head.split(",", 1)[1]
        fixed.update(term.encode() for term in (source, target) if term.startswith("<"))
        predicates.update(re.findall(rb"<P[0-9]+>", expression.encode()))
    unseen = fixed.copy()
    isolated = fixed.copy()
    open_input = bz2.open if archive.suffix == ".bz2" else open
    with open_input(archive, "rb") as src, output.open("wb") as dst:
        for line in src:
            terms = line.split(None, 3)
            if len(terms) != 4:
                continue
            p = wikidata_token(terms[1], WIKIDATA_PROPERTY)
            if p is None or not p.startswith(b"<P"):
                continue
            if not (full or p in predicates or unseen):
                continue
            s = wikidata_token(terms[0], WIKIDATA_ENTITY)
            o = wikidata_token(terms[2], WIKIDATA_ENTITY)
            if not s or not o or not s.startswith(b"<Q") or not o.startswith(b"<Q"):
                continue
            unseen.discard(s)
            unseen.discard(o)
            if full or p in predicates:
                dst.write(b" ".join((s, p, o, b".\n")))
                isolated.discard(s)
                isolated.discard(o)
        if unseen:
            raise ValueError(f"Wikidata endpoints not found after the LA-RPQ URI filter: {sorted(unseen)}")
        for node in sorted(isolated):
            dst.write(b" ".join((node, SEED.encode(), node, b".\n")))


def convert_graph(dataset, archive, pipeline, selected, graph, work, wikidata_full):
    if dataset == "wikidata":
        triples = work / "wikidata-trunc.nt"
        project_wikidata(archive, selected, triples, wikidata_full)
    else:
        # Match LA-RPQ's entity-only input. The adapter expands relative
        # Turtle terms and filters to YAGO resource IRIs before deprefixing.
        triples = work / "yago2s-trunc.nt"
        cmd = [sys.executable, pipeline / "deprefix-nt"]
        with triples.open("wb") as dst, subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=dst) as deprefix:
            with deprefix.stdin as normalized:
                if archive.suffix == ".7z":
                    unpack = ["7z", "x", "-so", archive, "yago-2.5.3-turtle-simple.ttl"]
                    with subprocess.Popen(unpack, stdout=subprocess.PIPE) as extraction:
                        with extraction.stdout as turtle:
                            yago2s_to_nt(turtle, normalized)
                        if extraction.wait():
                            raise subprocess.CalledProcessError(extraction.returncode, unpack)
                else:
                    with archive.open("rb") as src:
                        yago2s_to_nt(src, normalized, ntriples=archive.suffix == ".nt")
            if deprefix.wait():
                raise subprocess.CalledProcessError(deprefix.returncode, cmd)
        if triples.stat().st_size == 0:
            raise ValueError(f"{archive}: no YAGO resource triples found")
    subprocess.run([sys.executable, pipeline / "nt-to-mm", triples, graph], check=True)


def output_dir(stage, path):
    return stage / workspace_output(path)


def transpose_replace(source, destination):
    """Transpose to a sibling temporary file, then atomically replace owned output."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=f".{destination.name}.", dir=destination.parent,
                                     delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        staged.unlink()
        transpose_matrix(source, staged)
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)


def prepare_matrices(dataset, cases, graph, compiled, labels, stage):
    paths = {}
    for predicate, number in labels.items():
        if predicate != SEED:
            paths[number] = int(predicate[2:-1]) if dataset == "wikidata" else number
            deduplicate_matrix(graph / f"{number}.txt")

    prepared_labels = {predicate: paths[number] for predicate, number in labels.items() if number in paths}
    graph_outputs = {}
    queries = []
    for case in cases:
        query = compiled / case_id(case)
        meta = (query / "meta.txt").read_text().splitlines()
        source, target = map(int, meta[0].split())
        reverse = source == 0
        if reverse != case["reverse"]:
            raise ValueError(f"{case['name']}: reverse flag does not match the query direction")
        if reverse:
            source, target = target, source
            meta[1], meta[2] = meta[2], meta[1]
        starts = list(map(int, meta[1].split()))[1:]
        if source <= 0 or target != 0 or not starts:
            raise ValueError(f"{query}: masked requires one graph source and at least one automaton start state")
        matrices = {
            paths[abs(int(path.stem))] * (-1 if path.stem.startswith("-") else 1): path
            for path in query.glob("*.txt") if path.stem.lstrip("-").isdigit()
        }
        ids = case_label_ids(case, prepared_labels)
        if set(ids) != matrices.keys():
            raise ValueError(f"{case['name']}: configure alphabeth_range with these IDs: {sorted(matrices)}")
        meta[0] = f"{source} 0"
        meta[3] = " ".join(map(str, [len(ids), *ids]))
        destination = output_dir(stage, case["graph_dir"])
        orientation, inverse = graph_outputs.setdefault(destination, (reverse, set()))
        if orientation != reverse:
            raise ValueError(f"{case['graph_dir']}: forward and reversed queries need separate graph directories")
        inverse.update(label for label in ids if label < 0)
        queries.append((case, query, meta, source, starts, reverse, matrices))

    all_slots = set(paths.values())
    predicate_map = "".join(f"{predicate} {number}\n" for predicate, number in prepared_labels.items())
    for destination, (reverse, inverse) in graph_outputs.items():
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "edges.txt").write_text(predicate_map)
        shutil.copyfile(graph / "vertices.txt", destination / "vertices.txt")
        for number, slot in paths.items():
            for label in (slot, -slot) if -slot in inverse else (slot,):
                src, dst = graph / f"{number}.txt", destination / f"{label}.txt"
                if reverse != (label < 0):
                    transpose_replace(src, dst)
                else:
                    shutil.copyfile(src, dst)

    for case, query, meta, source, starts, reverse, matrices in queries:
        destination = output_dir(stage, case["query_dir"])
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "meta.txt").write_text("\n".join(meta) + "\n")
        shutil.copyfile(query / "raw.txt", destination / "raw.txt")
        with next(iter(matrices.values())).open("rb") as src:
            _, (size, _, _) = read_header(src)
        for label in all_slots | matrices.keys():
            path = destination / f"{label}.txt"
            if label not in matrices:
                write_empty(path, size)
            elif reverse:
                transpose_replace(matrices[label], path)
            else:
                shutil.copyfile(matrices[label], path)
        for key, values in (("graph_source", [source]), ("query_source", starts)):
            states = output_dir(stage, case[key])
            states.mkdir(parents=True, exist_ok=True)
            write_states(states / "states.txt", values)


def check_pipeline(dataset, pipeline):
    scripts = ["deprefix-sparql", "sparql-queries.txt", "sparql-to-fa", "nt-to-mm"]
    if dataset == "yago-2s":
        scripts.append("deprefix-nt")
    if any(not (pipeline / name).is_file() for name in scripts):
        raise FileNotFoundError(f"{pipeline}: incomplete LA-RPQ pipeline; initialize la-rpq "
                                "with git submodule update --init la-rpq, or use --la-rpq")
    try:
        version("pyformlang")
    except PackageNotFoundError as error:
        raise ValueError("install Python dependencies with python -m pip install -r requirements.txt") from error


def prepare(dataset, cases, pipeline, archive, work, wikidata_full, output_root=None):
    selected = select_queries(dataset, pipeline, cases, work)
    graph = work / "graph"
    convert_graph(dataset, archive, pipeline, selected, graph, work, wikidata_full)
    reserved = ("<hasPredecessor>", "<hasSuccessor>") if dataset == "yago-2s" else ()
    compiled, labels = compile_queries(pipeline, graph, work, selected, reserved)
    prepare_matrices(dataset, cases, graph, compiled, labels, output_root or Path.cwd())


def is_prepared(cases):
    for case in cases:
        if not (Path(case["query_dir"]) / "meta.txt").is_file():
            return False
        try:
            ids = case_label_ids(case)
        except FileNotFoundError:
            return False
        for label in ids:
            if not (Path(case["graph_dir"]) / f"{label}.txt").is_file():
                return False
            if not (Path(case["query_dir"]) / f"{label}.txt").is_file():
                return False
        for key in ("graph_source", "query_source"):
            if not (Path(case[key]) / "states.txt").is_file():
                return False
    return True


DEFAULT_WIKIDATA_LAYOUT = {
    "graph_dir": "./data/wikidata/current/graph{rev}",
    "query_dir": "./data/wikidata/current/automata{rev}/{query}",
    "graph_source": "./data/wikidata/current/automata{rev}/{query}/sources",
    "query_source": "./data/wikidata/current/automata{rev}/{query}",
}


def scope_paths(cases, scope):
    scoped = []
    for case in cases:
        converted = dict(case)
        for key in OUTPUT_PATHS:
            converted[key] = converted[key].replace("/current/", f"/snapshots/{scope}/")
        scoped.append(converted)
    return scoped


def wikidata_scope(args, cases, archive, pipeline):
    source_digest = hashlib.sha256()
    for name in ("deprefix-sparql", "nt-to-mm", "sparql-queries.txt", "sparql-to-fa"):
        source_digest.update(hashlib.sha256((pipeline / name).read_bytes()).digest())
    archive_identity = (
        [str(archive.resolve()), archive.suffix]
        if args.wikidata_archive else ["default-url", DATASETS["wikidata"][1]]
    )
    identity = {
        "cache_format": 2,
        "full": bool(args.wikidata_full),
        "archive": archive_identity,
        "pipeline": source_digest.hexdigest(),
        "pyformlang": version("pyformlang"),
        "config": args.wikidata_config,
    }
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]
    ids = hashlib.sha256(",".join(sorted(case_id(case) for case in cases)).encode()).hexdigest()[:20]
    return digest, ids


def archive_fingerprint(archive):
    stat = archive.stat()
    identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return hashlib.sha256(repr(identity).encode()).hexdigest()[:20]


def activate_wikidata(args, spec, cases, archive, cache):
    layout = {key: spec[key] for key in OUTPUT_PATHS}
    if layout != DEFAULT_WIKIDATA_LAYOUT:
        if args.wikidata_archive or args.wikidata_full:
            raise ValueError("--wikidata-archive and --wikidata-full require the default "
                             "data/wikidata/current output layout")
        if is_prepared(cases):
            print("wikidata: custom output paths already prepared; reusing without modification")
            return
        raise ValueError("Wikidata preparation requires the default data/wikidata/current layout; "
                         "custom layouts may be benchmarked when already prepared")
    pipeline = args.la_rpq / "Datasets" / DATASETS["wikidata"][0]
    check_pipeline("wikidata", pipeline)
    base, ids = wikidata_scope(args, cases, archive, pipeline)
    # When the default archive was removed, an existing completed snapshot
    # can still be reused without downloading the archive again.
    fingerprint = archive_fingerprint(archive) if args.wikidata_archive or archive.exists() else None
    prefix = f"{base}-{fingerprint}-" if fingerprint is not None else f"{base}-"
    root = Path("data/wikidata").absolute()
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError(f"{root}: Wikidata snapshot root must not be a symlink")
    snapshots = root / "snapshots"
    if snapshots.is_symlink():
        raise ValueError(f"{snapshots}: snapshot directory must not be a symlink")
    snapshots.mkdir(parents=True, exist_ok=True)
    candidates = []
    for candidate in snapshots.iterdir():
        if candidate.is_symlink() or not candidate.is_dir() or not candidate.name.startswith(prefix):
            continue
        if is_prepared(scope_paths(cases, candidate.name)):
            candidates.append(candidate)
    active = root / "current"
    active_target = active.resolve(strict=False) if active.is_symlink() else None
    preferred = next((candidate for candidate in candidates if candidate == active_target), None)
    exact = snapshots / f"{prefix}{ids}"
    target = preferred or (exact if exact in candidates else min(candidates, default=None))
    if target is not None:
        print(f"wikidata: reusing compatible snapshot {target.name}", flush=True)
    else:
        if fingerprint is None:
            download("wikidata", archive, args.offline)
            fingerprint = archive_fingerprint(archive)
        scope = f"{base}-{fingerprint}-{ids}"
        target = snapshots / scope
        if target.exists() or target.is_symlink():
            raise ValueError(f"{target}: refusing to overwrite an existing Wikidata snapshot")
        with tempfile.TemporaryDirectory(prefix=".wikidata-stage-", dir=snapshots) as stage, \
             tempfile.TemporaryDirectory(prefix="wikidata-work-", dir=cache) as work:
            prepare("wikidata", scope_paths(cases, scope), pipeline, archive, Path(work),
                    args.wikidata_full, output_root=Path(stage))
            if archive_fingerprint(archive) != fingerprint:
                raise ValueError(f"{archive}: archive changed during Wikidata preparation")
            built = Path(stage) / "data/wikidata/snapshots" / scope
            if not built.is_dir():
                raise ValueError("Wikidata preparation did not produce its scoped snapshot")
            built.rename(target)
    if target != active_target:
        with tempfile.TemporaryDirectory(prefix=".wikidata-link-", dir=root) as directory:
            temporary_link = Path(directory) / "current"
            temporary_link.symlink_to(Path("snapshots") / target.name)
            temporary_link.replace(active)
    print(f"wikidata: active snapshot {target.name}", flush=True)


def prepare_dataset(args, dataset, spec, cache):
    cases = spec.get("cases", [])
    if not cases:
        raise ValueError(f"{args.config}: no cases configured for {dataset}")
    layout = {key: spec[key] for key in OUTPUT_PATHS}
    filled = [{**case, **fill_paths(layout, case)} for case in cases]
    if args.cases:
        filled = [case for case in filled if case_id(case) in args.cases]
        if not filled:
            print(f"{dataset}: no selected cases", flush=True)
            return
    if dataset == "wikidata":
        archive = args.wikidata_archive or cached_archive(dataset, cache)
        activate_wikidata(args, spec, filled, archive, cache)
        return
    if is_prepared(filled):
        print(f"{dataset}: already prepared", flush=True)
        return
    pipeline = args.la_rpq / "Datasets" / DATASETS[dataset][0]
    check_pipeline(dataset, pipeline)
    local_archive = args.yago_archive
    archive = local_archive or cached_archive(dataset, cache)
    if not local_archive:
        download(dataset, archive, args.offline)
    print(f"Preparing {dataset} from {archive}", flush=True)
    with tempfile.TemporaryDirectory(prefix=f"{dataset}-", dir=cache) as directory:
        prepare(dataset, filled, pipeline, archive, Path(directory), args.wikidata_full)
    print(f"{dataset}: prepared {len(filled)} cases", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("datasets", nargs="*", metavar="DATASET", help="yago-2s or wikidata (default: both)")
    parser.add_argument("--config", type=Path, default=Path("experiment.toml"))
    parser.add_argument("--la-rpq", type=Path, default=os.environ.get("LA_RPQ") or PROJECT_ROOT / "la-rpq",
                        help="local LA-RPQ checkout (default: LA_RPQ or la-rpq)")
    parser.add_argument("--yago-archive", type=Path, help="local simple Turtle .7z or .ttl, or N-Triples .nt")
    parser.add_argument("--wikidata-archive", type=Path, help="local WDBench .nt.bz2 or .nt")
    parser.add_argument("--wikidata-full", action="store_true", default=False,
                        help="keep every Wikidata prop/direct predicate")
    parser.add_argument("--offline", action="store_true", help="do not download; use cached or local archives")
    parser.add_argument("--case", dest="cases", nargs="+", help="only prepare these query IDs")
    args = parser.parse_args(argv)
    datasets = list(dict.fromkeys(args.datasets or DATASETS))
    if set(datasets) - DATASETS.keys():
        parser.error("datasets must be yago-2s or wikidata")

    cache = Path("data/raw").resolve()
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with args.config.open("rb") as file:
            config = tomllib.load(file)
        args.wikidata_config = config.get("wikidata", {})
        if args.cases:
            configured = {
                case_id(case)
                for dataset in datasets
                for case in (config.get(dataset) or {}).get("cases", [])
            }
            unknown = set(args.cases) - configured
            if unknown:
                raise ValueError(f"unknown case IDs for selected datasets: {sorted(unknown)}")
        for dataset in datasets:
            prepare_dataset(args, dataset, config.get(dataset) or {}, cache)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    main()

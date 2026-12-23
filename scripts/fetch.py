"""Fetch benchmark datasets and prepare the cases in experiment.toml."""

import argparse
import bz2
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


def project_wikidata(archive, queries, output):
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
            if not (p in predicates or unseen):
                continue
            s = wikidata_token(terms[0], WIKIDATA_ENTITY)
            o = wikidata_token(terms[2], WIKIDATA_ENTITY)
            if not s or not o or not s.startswith(b"<Q") or not o.startswith(b"<Q"):
                continue
            unseen.discard(s)
            unseen.discard(o)
            if p in predicates:
                dst.write(b" ".join((s, p, o, b".\n")))
                isolated.discard(s)
                isolated.discard(o)
        if unseen:
            raise ValueError(f"Wikidata endpoints not found after the LA-RPQ URI filter: {sorted(unseen)}")
        for node in sorted(isolated):
            dst.write(b" ".join((node, SEED.encode(), node, b".\n")))


def convert_graph(dataset, archive, pipeline, selected, graph, work):
    if dataset == "wikidata":
        triples = work / "wikidata-trunc.nt"
        project_wikidata(archive, selected, triples)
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


def prepare_matrices(dataset, cases, graph, compiled, labels):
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
        destination = workspace_output(case["graph_dir"])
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
        destination = workspace_output(case["query_dir"])
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "meta.txt").write_text("\n".join(meta) + "\n")
        shutil.copyfile(query / "raw.txt", destination / "raw.txt")
        with next(iter(matrices.values())).open("rb") as src:
            _, (size, _, _) = read_header(src)
        # A Wikidata prepare builds the entire suite. Only write the label
        # matrices each case actually uses instead of padding every automaton.
        slots = matrices.keys() if dataset == "wikidata" else all_slots | matrices.keys()
        for label in slots:
            path = destination / f"{label}.txt"
            if label not in matrices:
                write_empty(path, size)
            elif reverse:
                transpose_replace(matrices[label], path)
            else:
                shutil.copyfile(matrices[label], path)
        for key, values in (("graph_source", [source]), ("query_source", starts)):
            states = workspace_output(case[key])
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


def prepare(dataset, cases, pipeline, archive, work):
    selected = select_queries(dataset, pipeline, cases, work)
    graph = work / "graph"
    convert_graph(dataset, archive, pipeline, selected, graph, work)
    reserved = ("<hasPredecessor>", "<hasSuccessor>") if dataset == "yago-2s" else ()
    compiled, labels = compile_queries(pipeline, graph, work, selected, reserved)
    prepare_matrices(dataset, cases, graph, compiled, labels)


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


def prepare_dataset(args, dataset, spec, cache):
    cases = spec.get("cases", [])
    if not cases:
        raise ValueError(f"{args.config}: no cases configured for {dataset}")
    layout = {key: spec[key] for key in OUTPUT_PATHS}
    filled = [{**case, **fill_paths(layout, case)} for case in cases]
    if args.cases:
        selected = [case for case in filled if case_id(case) in args.cases]
        if not selected:
            print(f"{dataset}: no selected cases", flush=True)
            return
        # Wikidata has one projection for the entire configuration. CASE
        # selects benchmark runs, never the predicates in the shared graph.
        if dataset != "wikidata":
            filled = selected
    if is_prepared(filled):
        print(f"{dataset}: already prepared", flush=True)
        return
    pipeline = args.la_rpq / "Datasets" / DATASETS[dataset][0]
    check_pipeline(dataset, pipeline)
    local_archive = args.wikidata_archive if dataset == "wikidata" else args.yago_archive
    archive = local_archive or cached_archive(dataset, cache)
    if not local_archive:
        download(dataset, archive, args.offline)
    print(f"Preparing {dataset} from {archive}", flush=True)
    with tempfile.TemporaryDirectory(prefix=f"{dataset}-", dir=cache) as directory:
        prepare(dataset, filled, pipeline, archive, Path(directory))
    print(f"{dataset}: prepared {len(filled)} cases", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("datasets", nargs="*", metavar="DATASET", help="yago-2s or wikidata (default: both)")
    parser.add_argument("--config", type=Path, default=Path("experiment.toml"))
    parser.add_argument("--la-rpq", type=Path, default=os.environ.get("LA_RPQ") or PROJECT_ROOT / "la-rpq",
                        help="local LA-RPQ checkout (default: LA_RPQ or la-rpq)")
    parser.add_argument("--yago-archive", type=Path, help="local simple Turtle .7z or .ttl, or N-Triples .nt")
    parser.add_argument("--wikidata-archive", type=Path, help="local WDBench .nt.bz2 or .nt")
    parser.add_argument("--offline", action="store_true", help="do not download; use cached or local archives")
    parser.add_argument("--case", dest="cases", nargs="+",
                        help="select datasets by query ID and limit YAGO2s preparation; Wikidata prepares all its cases")
    args = parser.parse_args(argv)
    datasets = list(dict.fromkeys(args.datasets or DATASETS))
    if set(datasets) - DATASETS.keys():
        parser.error("datasets must be yago-2s or wikidata")

    cache = Path("data/raw").resolve()
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with args.config.open("rb") as file:
            config = tomllib.load(file)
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

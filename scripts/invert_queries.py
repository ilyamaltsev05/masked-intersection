#!/usr/bin/env python3
"""Compile LA-RPQ's YAGO2s queries and reverse them for single-source runs."""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .transpose_graph import BOOL_HEADER, graph_labels, read_header, transpose_matrix


def write_empty(path, size):
    path.write_bytes(BOOL_HEADER + f"{size} {size} 0\n".encode())


def write_states(path, states):
    path.write_text(
        "%%MatrixMarket matrix coordinate integer general\n"
        f"{len(states)} 1 {len(states)}\n"
        + "".join(f"{row} 1 {state}\n" for row, state in enumerate(states, 1))
    )


def deprefix_queries(pipeline, queries):
    with queries.open("w") as dst:
        subprocess.run(
            [sys.executable, pipeline / "deprefix-sparql", pipeline / "sparql-queries.txt"],
            stdout=dst,
            check=True,
        )


def compile_queries(pipeline, graph, work, queries=None, reserved_labels=()):
    """Run the upstream compiler with the same IDs but only load its needed vertices."""
    if queries is None:
        queries = work / "queries.txt"
        deprefix_queries(pipeline, queries)
    targets = set()
    predicates = set(reserved_labels)
    numbers = set()
    for line in queries.read_text().splitlines():
        head, expression, target = line.split()
        number, source = head.split(",", 1)
        if source.startswith("?") == target.startswith("?"):
            raise ValueError(f"expected one fixed query endpoint: {line}")
        targets.add(target if source.startswith("?") else source)
        predicates.update(re.findall(r"<[^<>]+>", expression))
        numbers.add(number)

    lookup = work / "lookup"
    lookup.mkdir()
    found = set()
    with (graph / "vertices.txt").open() as src, (lookup / "vertices.txt").open("w") as dst:
        for line in src:
            term, _ = line.rsplit(maxsplit=1)
            if term in targets:
                dst.write(line)
                found.add(term)
                if found == targets:
                    break
    if found != targets:
        raise ValueError(f"query endpoints not found in graph: {sorted(targets - found)}")

    labels = graph_labels(graph)
    absent = sorted(predicates - labels.keys())
    with (graph / "1.txt").open("rb") as first:
        _, (size, _, _) = read_header(first)
    with (lookup / "edges.txt").open("w") as dst:
        for label in absent:
            labels[label] = len(labels) + 1
            print(f"Adding empty graph predicate {label}", flush=True)
        dst.writelines(f"{label} {number}\n" for label, number in labels.items())

    compiled = work / "compiled"
    subprocess.run(
        [sys.executable, pipeline / "sparql-to-fa", queries, lookup, compiled],
        env=os.environ | {"PYTHONHASHSEED": "0"},
        check=True,
    )
    if {path.name for path in compiled.iterdir()} != numbers:
        raise ValueError("LA-RPQ did not produce all query automata")

    # Keep absent query predicates as correctly sized empty matrices, not zero-byte files.
    for label in absent:
        write_empty(graph / f"{labels[label]}.txt", size)
    if absent:
        shutil.copyfile(lookup / "edges.txt", graph / "edges.txt")
    return compiled, labels


def invert_query(query, forward, reverse, alphabet):
    meta = (query / "meta.txt").read_text().splitlines()
    source, target = map(int, meta[0].split())
    starts = list(map(int, meta[1].split()))[1:]
    finals = list(map(int, meta[2].split()))[1:]
    if source != 0 or target <= 0 or len(finals) != 1:
        raise ValueError(f"{query}: expected one reversed graph source and one reversed start state")
    matrices = {int(path.stem): path for path in query.glob("*.txt") if path.stem.lstrip("-").isdigit()}
    if not matrices or not matrices.keys() <= alphabet:
        raise ValueError(f"{query}: missing transitions or label outside the graph alphabet")
    with next(iter(matrices.values())).open("rb") as src:
        _, (size, _, _) = read_header(src)

    forward.mkdir()
    reverse.mkdir()
    for out in (forward, reverse):
        shutil.copyfile(query / "raw.txt", out / "raw.txt")
    shutil.copyfile(query / "meta.txt", forward / "meta.txt")
    (reverse / "meta.txt").write_text(f"{target} {source}\n{meta[2]}\n{meta[1]}\n{meta[3]}\n")
    write_states(forward / "q_states.txt", starts)
    write_states(reverse / "states.txt", finals)
    (reverse / "sources").mkdir()
    write_states(reverse / "sources" / "states.txt", [target])

    for number in sorted(alphabet):
        name = f"{number}.txt"
        if number in matrices:
            shutil.copyfile(matrices[number], forward / name)
            transpose_matrix(matrices[number], reverse / name)
        else:
            write_empty(forward / name, size)
            write_empty(reverse / name, size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--la-rpq", type=Path, required=True, help="path to the LA-RPQ checkout")
    parser.add_argument("graph", type=Path, help="forward graph produced by nt-to-mm")
    parser.add_argument("forward", type=Path, help="new directory for forward automata")
    parser.add_argument("reverse", type=Path, help="new directory for reversed automata")
    args = parser.parse_args()
    if args.forward.exists() or args.reverse.exists() or args.forward.resolve() == args.reverse.resolve():
        parser.error("forward and reverse outputs must be distinct new directories")

    with TemporaryDirectory() as directory:
        pipeline = args.la_rpq / "Datasets" / "Yago-2S"
        compiled, labels = compile_queries(pipeline, args.graph, Path(directory))
        args.forward.mkdir(parents=True)
        args.reverse.mkdir(parents=True)
        queries = sorted(compiled.iterdir(), key=lambda path: int(path.name))
        for query in queries:
            invert_query(query, args.forward / query.name, args.reverse / query.name, set(labels.values()))
    print(f"Wrote {len(queries)} forward and single-source reversed queries")


if __name__ == "__main__":
    main()

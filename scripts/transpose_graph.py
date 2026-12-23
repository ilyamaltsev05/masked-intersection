#!/usr/bin/env python3
"""Transpose LA-RPQ Matrix Market adjacency files without renumbering vertices."""

import argparse
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


PATTERN_HEADER = b"%%MatrixMarket matrix coordinate pattern general\n"
BOOL_HEADER = PATTERN_HEADER + b"%%GraphBLAS type bool\n"


def graph_labels(graph):
    pairs = [line.rsplit(maxsplit=1) for line in (graph / "edges.txt").read_text().splitlines()]
    labels = {label: int(number) for label, number in pairs}
    if not labels or len(labels) != len(pairs) or sorted(labels.values()) != list(range(1, len(labels) + 1)):
        raise ValueError(f"{graph}/edges.txt must have unique labels numbered from 1")
    return labels


def case_label_ids(case, labels=None):
    """Resolve named labels against a prepared graph, preserving their bit order."""
    ids = []
    for label in case["alphabeth_range"]:
        if isinstance(label, str):
            if labels is None:
                labels = graph_labels(Path(case["graph_dir"]))
            reverse = label.startswith("^")
            predicate = f"<{label.removeprefix('^')}>"
            if predicate not in labels:
                raise ValueError(f"{case['name']}: unknown graph predicate {label}")
            label = -labels[predicate] if reverse else labels[predicate]
        ids.append(label)
    if not 1 <= len(ids) <= 64 or len(set(ids)) != len(ids):
        raise ValueError(f"{case['name']}: expected 1–64 distinct label IDs")
    return ids


def read_header(src):
    header = src.readline()
    if header.rstrip().lower() != PATTERN_HEADER.rstrip().lower():
        raise ValueError(f"{src.name}: expected a general coordinate pattern matrix")
    comments = [header]
    for line in src:
        if line.startswith(b"%"):
            comments.append(line)
        elif line.strip():
            return b"".join(comments), tuple(map(int, line.split()))
    raise ValueError(f"{src.name}: missing matrix dimensions")


def transpose_matrix(source, destination):
    with source.open("rb") as src, destination.open("xb") as dst:
        header, (rows, cols, nnz) = read_header(src)
        dst.write(header + f"{cols} {rows} {nnz}\n".encode())
        count = 0
        for line in src:
            row, col = line.split()
            dst.write(col + b" " + row + b"\n")
            count += 1
        if count != nnz:
            raise ValueError(f"{source}: expected {nnz} edges, got {count}")
    return rows, cols, nnz


def deduplicate_matrix(source):
    """LA-RPQ can emit repeated pairs; LAGraph rejects them on read."""
    # Pass sort a file descriptor positioned just past the unbuffered header.
    with source.open("rb", buffering=0) as src:
        header, (rows, cols, nnz) = read_header(src)
        if nnz == 0:
            return 0
        with TemporaryDirectory(dir=source.parent) as directory:
            scratch = Path(directory)
            sorted_coords = scratch / "coords"
            subprocess.run(
                ["sort", "-u", "-S", "128M", "--parallel=2", "-T", scratch, "-o", sorted_coords],
                stdin=src,
                env={**os.environ, "LC_ALL": "C"},
                check=True,
            )
            with sorted_coords.open("rb") as coords:
                unique = int(subprocess.check_output(["wc", "-l"], stdin=coords))
                if unique > nnz:
                    raise ValueError(f"{source}: expected at most {nnz} unique edges, got {unique}")
                if unique != nnz:
                    coords.seek(0)
                    edited = scratch / "matrix"
                    with edited.open("wb") as dst:
                        dst.write(header + f"{rows} {cols} {unique}\n".encode())
                        shutil.copyfileobj(coords, dst)
                    edited.chmod(source.stat().st_mode & 0o777)
                    edited.replace(source)
    return nnz - unique


def transpose_graph(graph, output, deduplicate=False):
    labels = graph_labels(graph)
    output.mkdir(parents=True)
    shutil.copyfile(graph / "edges.txt", output / "edges.txt")
    vertices = None
    edges = 0
    duplicates = 0
    for number in sorted(labels.values()):
        filename = f"{number}.txt"
        source = graph / filename
        if deduplicate:
            duplicates += deduplicate_matrix(source)
        rows, cols, nnz = transpose_matrix(source, output / filename)
        if rows != cols or (vertices is not None and rows != vertices):
            raise ValueError(f"{graph / filename}: inconsistent graph dimensions")
        vertices = rows
        edges += nnz
    print(f"{output}: {vertices} vertices, {edges} edges, {len(labels)} label slots")
    if deduplicate:
        print(f"Removed {duplicates} repeated coordinates from the forward graph")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deduplicate", action="store_true", help="remove repeated pairs from the forward graph first")
    parser.add_argument("graph", type=Path)
    parser.add_argument("output", type=Path, help="new directory for the transposed graph")
    args = parser.parse_args()
    transpose_graph(args.graph, args.output, args.deduplicate)


if __name__ == "__main__":
    main()

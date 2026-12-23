#!/usr/bin/env python3
"""Adapt the YAGO2s simple Turtle dump to LA-RPQ's URI-only N-Triples input."""

import re
import sys
from urllib.parse import urljoin


BASE = b"http://yago-knowledge.org/resource/"
SCHEME = re.compile(rb"[A-Za-z][A-Za-z0-9+.-]*:")


def resource(token):
    if not (token.startswith(b"<") and token.endswith(b">")):
        return None
    iri = token[1:-1]
    if iri.startswith(BASE):
        return token
    if not iri or SCHEME.match(iri):
        return None
    if b"/" in iri or iri.startswith((b"#", b"?")):
        iri = urljoin(BASE.decode(), iri.decode()).encode()
        return b"<" + iri + b">" if iri.startswith(BASE) else None
    return b"<" + BASE + iri + b">"


def convert(src, dst, ntriples=False):
    for line in src:
        if line.startswith(b"@base"):
            if line.split()[1] != b"<" + BASE + b">":
                raise ValueError(f"unexpected YAGO2s base: {line!r}")
            continue
        fields = line.split(None, 3) if ntriples else line.split(b"\t", 3)
        if len(fields) != 4 or fields[3].strip() != b".":
            continue
        p, o = resource(fields[1]), resource(fields[2])
        if not (p and o):
            continue
        s = resource(fields[0])
        if s:
            dst.write(b" ".join((s, p, o, b".\n")))


if __name__ == "__main__":
    convert(sys.stdin.buffer, sys.stdout.buffer)

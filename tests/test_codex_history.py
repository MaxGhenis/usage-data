"""Synthetic counters only. Neither scanner needs a real home or ledger."""
import json

import extract
from test_codex_inheritance import MODEL, context, metadata, token


def test_decoder_lines_and_split_uncertainty():
    # An unknown parent could account for the first 110 tokens. Only the
    # last request is counted, and it too has an uncertain baseline.
    lines = [metadata("fork", "gone"), context(), token([130, 20, 14], [30, 5, 4])]
    result = extract.scan_codex_file("fork.jsonl", map(json.dumps, lines))
    audit = []
    extract.reconcile_codex_results({"fork.jsonl": result}, audit=lambda *a: audit.append(a[1:]))
    assert audit == [
        ("counted", "2026-07-02T01:01:00Z", MODEL, [25, 0, 0, 5, 4], 30),
        ("left_out", "2026-07-02T01:01:00Z", MODEL, [85, 0, 0, 15, 10], 30),
    ]

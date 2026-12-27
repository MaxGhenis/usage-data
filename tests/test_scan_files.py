"""The processes that scan the session files."""

import os
from concurrent.futures.process import BrokenProcessPool

import pytest

import extract

PATHS = [f"/sessions/{n}.jsonl" for n in range(100)]
NAMES = [(path, os.path.basename(path)) for path in PATHS]


@pytest.mark.parametrize("workers", [1, 3])
def test_every_file_once_and_in_order(workers):
    assert list(extract._scan_files(os.path.basename, PATHS, workers, size=7)) == NAMES


def test_a_dead_process_raises_instead_of_waiting():
    with pytest.raises(BrokenProcessPool):
        list(extract._scan_files(os._exit, [1], workers=2))


@pytest.mark.parametrize("files, pools", [(0, 0), (1, 1), (100, 4)])
def test_no_pool_has_a_second_process(monkeypatch, files, pools):
    """On Python 3.9 a pool that starts another process while it runs can wait forever."""
    sizes = []

    class Pool(extract.ProcessPoolExecutor):
        def __init__(self, max_workers):
            sizes.append(max_workers)
            super().__init__(max_workers=max_workers)

    monkeypatch.setattr(extract, "ProcessPoolExecutor", Pool)
    assert list(extract._scan_files(os.path.basename, PATHS[:files], workers=4)) == NAMES[:files]
    assert sizes == [1] * pools

"""tools/ci_shard.py, the split of the suite's test files into CI's core-job shards (core, no
widgets): each file is in exactly one shard, the shards of a count together are every test
file the gate runs, the split depends only on the file names, and a command line it cannot
read exits 2 with its usage."""
import os

import pytest
from conftest import load_tool

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def shard():
    return load_tool("ci_shard")


@pytest.mark.parametrize("count", [1, 2, 3, 7])
def test_the_shards_hold_every_test_file_of_the_suite_once(shard, count):
    gate = load_tool("gate")
    files = shard.test_files()
    assert files == sorted(f for f, _ in gate._suite_files(False))
    parts = [shard.shard(files, i, count) for i in range(1, count + 1)]
    assert sorted(f for p in parts for f in p) == files
    assert sum(len(p) for p in parts) == len(files)
    assert max(len(p) for p in parts) - min(len(p) for p in parts) <= 1


def test_the_split_depends_only_on_the_file_names(shard, tmp_path):
    (tmp_path / "tests").mkdir()
    for name in ("test_b.py", "test_a.py", "test_c.py", "helper.py", "conftest.py"):
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    files = shard.test_files(str(tmp_path))
    assert files == ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    assert shard.shard(files, 1, 2) == ["tests/test_a.py", "tests/test_c.py"]
    assert shard.shard(files, 2, 2) == ["tests/test_b.py"]


def test_the_tool_prints_its_shard_one_file_a_line(shard, capsys):
    assert shard.main(["2", "3"]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed == shard.shard(shard.test_files(), 2, 3)
    assert all(os.path.isfile(os.path.join(_ROOT, f)) for f in printed)


@pytest.mark.parametrize("argv", [[], ["1"], ["0", "3"], ["4", "3"], ["1", "0"], ["a", "3"],
                                  ["-1", "3"], ["1", "3", "x"], ["1.0", "3"]])
def test_a_command_line_it_cannot_read_exits_2_with_its_usage(shard, capsys, argv):
    assert shard.main(argv) == 2
    captured = capsys.readouterr()
    assert "usage" in captured.err and captured.out == ""

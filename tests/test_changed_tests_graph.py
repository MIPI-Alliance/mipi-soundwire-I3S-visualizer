"""tools/changed_tests.py's selection: a changed file runs every test file that reaches it
along the references tools/pysource.py reads (docs/TESTING.md §1.1)."""
from __future__ import annotations

import ast
import os
import subprocess
import sys

import dep_graphs
import import_spellings
import path_spellings
import pytest
from conftest import load_tool, needs_checkout, skip_outside_checkout

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _in_checkout(tmp_path, monkeypatch, files: dict[str, str]):
    """changed_tests reading a synthetic checkout at `tmp_path` holding `files`."""
    ct = load_tool("changed_tests")
    import_spellings.write_checkout(str(tmp_path), files)
    monkeypatch.setattr(ct, "_ROOT", str(tmp_path))
    monkeypatch.setattr(ct, "_files", lambda: sorted(files), raising=False)
    return ct


@pytest.fixture(scope="module")
def files_run(tmp_path_factory):
    return import_spellings.files_run(str(tmp_path_factory.mktemp("spellings")))


@pytest.mark.parametrize("target, form, context", import_spellings.POINTS,
                         ids=["-".join(p) for p in import_spellings.POINTS])
def test_a_module_selects_the_test_importing_it_in_each_generated_spelling(
        tmp_path, monkeypatch, files_run, target, form, context):
    """Every file the spelling makes Python run selects the test file holding it, whatever
    the context the test file holds it in."""
    files = {**import_spellings.CHECKOUT,
             "tests/test_s.py": import_spellings.text(target, form, context),
             "tests/test_other.py": "x = 1\n"}
    ct = _in_checkout(tmp_path, monkeypatch, files)
    picked = ct.tests_by_path(files_run[(target, form)])
    assert {f for f, tests in picked.items() if "tests/test_s.py" not in tests} == set()


@pytest.fixture(scope="module")
def listed(tmp_path_factory):
    return path_spellings.listed(str(tmp_path_factory.mktemp("listings")))


@pytest.mark.parametrize("listing", sorted(path_spellings.LISTINGS))
def test_a_listing_selects_exactly_the_files_the_call_lists(tmp_path, monkeypatch, listed,
                                                            listing):
    """A test file listing a directory, by any form, pattern and depth (the root included),
    is selected by a change to each file the call lists when run, and by no other."""
    test = "tests/test_l.py"
    files = {**path_spellings.CHECKOUT,
             test: path_spellings.HEAD + f"L = {path_spellings.LISTINGS[listing]}\n"}
    ct = _in_checkout(tmp_path, monkeypatch, files)
    picked = ct.tests_by_path(sorted(path_spellings.CHECKOUT))
    got = {f for f, tests in picked.items() if test in tests} - {"tests/conftest.py"}
    assert got == listed[listing] - {"tests/conftest.py"}


@pytest.fixture(scope="module")
def evaluated(tmp_path_factory):
    return path_spellings.evaluated(str(tmp_path_factory.mktemp("paths")))


@pytest.mark.parametrize("target, form", path_spellings.PATHS,
                         ids=["-".join(p) for p in path_spellings.PATHS])
def test_a_path_selects_the_test_building_it_in_each_generated_spelling(tmp_path, monkeypatch, evaluated,
                                                               target, form):
    """The file a path spelling builds selects the test file holding it, the path being the
    one Python builds where the spelling is an expression."""
    want = path_spellings.target(target)
    assert evaluated.get((target, form), want) == want
    files = {**path_spellings.CHECKOUT, "tests/test_s.py": path_spellings.text(target, form)}
    ct = _in_checkout(tmp_path, monkeypatch, files)
    assert "tests/test_s.py" in ct.tests_by_path([want])[want]


# Spellings tools/pysource.py's docstring names as not read, each with the file it names
# when run, written so that only the spelling names it (a constant in one is a path too).
_NOT_READ = {
    "dotted_module_constant": ("import tests.help0\nL = os.listdir(tests.help0.DATA)\n",
                               "data/d0.json"),
    "class_attribute": ("class T:\n    D = os.path.join(ROOT, 'data')\n\n"
                        "    def test_a(self):\n        os.listdir(self.D)\n", "data/d0.json"),
    "directory_to_a_call": ("shutil.copytree(os.path.join(ROOT, 'data'), 'x')\n", "data/d0.json"),
    "listing_directory_by_keyword": ("glob.glob('*.json', root_dir=os.path.join(ROOT, 'data'))\n",
                                     "data/d0.json"),
    "dunder_import": ("__import__('swi3s_studio.sub.leaf')\n", "swi3s_studio/sub/leaf.py"),
    "mock_patch": ("from unittest import mock\nmock.patch('swi3s_studio.sub.leaf.X')\n", "swi3s_studio/sub/leaf.py"),
    "import_module_by_keyword": ("import importlib\nimportlib.import_module(name='swi3s_studio.sub.leaf')\n",
                                 "swi3s_studio/sub/leaf.py"),
    "dash_m_one_word": ("subprocess.run([sys.executable, '-mswi3s_studio.sub.leaf'])\n", "swi3s_studio/sub/leaf.py"),
    "with_suffix": ("P = pathlib.Path(__file__).with_suffix('.txt')\n", "tests/test_s.txt"),
    "glob_class": ("glob.glob(os.path.join(ROOT, 'data', 'd[0-9].json'))\n", "data/d0.json"),
}


@pytest.mark.parametrize("form", sorted(_NOT_READ))
def test_a_spelling_pysource_does_not_read_selects_nothing(tmp_path, monkeypatch, form):
    """Each spelling is one pysource's docstring names as not read, and leaves the file it
    reaches unselected: the limits as they stand. A spelling whose limit is lifted moves to
    the generated spellings, and out of the docstring."""
    text, target = _NOT_READ[form]
    files = {**path_spellings.CHECKOUT, **import_spellings.CHECKOUT, "tests/test_s.txt": "x\n", "tests/test_s.py": path_spellings.HEAD +
             "import shutil\nfrom conftest import build\n" + text}
    ct = _in_checkout(tmp_path, monkeypatch, files)
    assert "tests/test_s.py" not in ct.tests_by_path([target])[target]


@pytest.mark.parametrize("seed", range(200))
def test_the_selection_equals_reachability_over_generated_source(tmp_path, monkeypatch, seed):
    files, expected = dep_graphs.checkout(seed)
    ct = _in_checkout(tmp_path, monkeypatch, files)
    got = {p: sorted(t) for p, t in ct.tests_by_path(sorted(files)).items()}
    assert {p: (got[p], expected[p]) for p in files if got[p] != expected[p]} == {}


# --------------------------------------------------------------------------- the real tree
class _Tree:
    """changed_tests' selection for every file of this checkout, through its public calls."""

    def __init__(self):
        self.tool = load_tool("changed_tests")
        self.files = subprocess.run(["git", "ls-files"], cwd=_ROOT, capture_output=True,
                                    text=True, check=True).stdout.split()
        self.by_path = self.tool.tests_by_path(self.files)
        self.tests = set(self.tool.tests_for(["pyproject.toml"]))

    def selected(self, path: str) -> set[str]:
        return self.by_path[path] if path in self.by_path else \
            self.tool.tests_by_path([path])[path]


@pytest.fixture(scope="module")
def tree():
    skip_outside_checkout()
    return _Tree()


def _test_imports(path: str) -> set[str]:
    """The test files `path` imports by name, read by its own walk."""
    out = set()
    with open(os.path.join(_ROOT, path), encoding="utf-8") as f:
        for node in ast.walk(ast.parse(f.read())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names] \
                if isinstance(node, ast.ImportFrom) and not node.level else []
            for n in names:
                stem = n.removeprefix("tests.")
                if stem.startswith("test_") and "." not in stem and \
                        os.path.isfile(os.path.join(_ROOT, "tests", stem + ".py")):
                    out.add(f"tests/{stem}.py")
    return out


def _package_imports(path: str) -> set[str]:
    """The swi3s_studio module files `path` imports at its top level."""
    out = set()
    with open(os.path.join(_ROOT, path), encoding="utf-8") as f:
        for node in ast.parse(f.read()).body:
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("swi3s_studio"):
                for a in node.names:
                    for mod in (f"{node.module}.{a.name}", node.module):
                        rel = mod.replace(".", "/") + ".py"
                        if os.path.isfile(os.path.join(_ROOT, rel)):
                            out.add(rel)
                            break
    return out


def test_a_test_files_reach_counts_for_the_test_files_importing_it(tree):
    graph = tree
    missed = []
    for test in graph.tests:
        for imported in _test_imports(test):
            for target in {imported} | _package_imports(imported):
                if test not in graph.selected(target):
                    missed.append((target, test))
    assert missed == []


def test_the_package_main_selects_the_tests_running_it(tree):
    assert "tests/test_cli.py" in tree.selected("swi3s_studio/__main__.py")


@pytest.mark.parametrize("path, test", [
    ("swi3s_studio/swviz/models/dataport.py", "tests/test_reference_model_clean.py"),
    ("swi3s_studio/swviz/models/flow_control_port.py", "tests/test_reference_model_clean.py"),
    ("swi3s_studio/dsp/filters.py", "tests/test_modal_guard.py"),
    ("swi3s_studio/export/commands_csv.py", "tests/test_modal_guard.py"),
    ("swi3s_studio/ingest/vcd.py", "tests/test_modal_guard.py"),
])
def test_a_file_a_test_names_or_lists_selects_it(tree, path, test):
    assert test in tree.selected(path)


@pytest.mark.parametrize("data, reader", [
    ("data/registers.json", "swi3s_studio/model/registers.py"),
    ("data/demos/phy1.swi3s", "swi3s_studio/workspace.py"),
])
def test_a_data_file_selects_every_test_reaching_a_module_naming_it(tree, data, reader):
    graph = tree
    assert graph.selected(reader) - graph.selected(data) == set()
    assert "tests/test_phy1_demo.py" in graph.selected("data/demos/phy1.swi3s")


def test_a_helper_conftest_imports_selects_every_test(tree):
    graph = tree
    assert graph.selected("tests/perf_retry.py") == set(graph.tests)


def test_a_path_a_conftest_helper_names_selects_its_callers_and_no_more(tree):
    """test_build_id reads the notes through conftest's zero-argument current_notes(); a
    path conftest names at its module level or in a helper nobody calls runs nothing."""
    graph = tree
    picked = graph.selected("docs/releases/next.md")
    assert "tests/test_build_id.py" in picked and len(picked) < len(graph.tests)


def test_only_conftest_reach_selects_every_test_file(tree):
    """The paths selecting every test file are the ones that run everything by rule:
    pyproject, the requirements, conftest, the files conftest imports and the package
    __init__ files their imports run, and the data files conftest's autouse fixtures name."""
    graph = tree
    with open(os.path.join(_ROOT, "tests", "conftest.py"), encoding="utf-8") as f:
        conftest = ast.parse(f.read())
    imported = set()
    for node in ast.walk(conftest):
        for name in ([a.name for a in node.names] if isinstance(node, ast.Import) else
                     [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
                     if isinstance(node, ast.ImportFrom) else []):
            parts = name.split(".")
            for i in range(1, len(parts) + 1):
                for rel in ("/".join(parts[:i]) + ".py", "/".join(parts[:i]) + "/__init__.py",
                            f"tests/{name}.py"):
                    if os.path.isfile(os.path.join(_ROOT, rel)):
                        imported.add(rel)
    every = {p for p in graph.files if graph.selected(p) == graph.tests}
    autouse = {p for p in every if not p.endswith(".py")}
    assert every - autouse - imported - {"tests/conftest.py", "pyproject.toml",
                                         "requirements.txt", "requirements-dev.txt"} == set()


def _loaded_tools(test: str) -> set[str]:
    """tools/<x>.py for each `load_tool("x")`/`_tool("x")` call and each "x.py" constant
    joined under "tools" in `test`, by its own walk."""
    out = set()
    with open(os.path.join(_ROOT, test), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name in ("load_tool", "_tool") and isinstance(node.args[0].value, str):
                out.add(f"tools/{node.args[0].value}.py")
            consts = [a.value for a in node.args if isinstance(a, ast.Constant)]
            if name == "join" and "tools" in consts:
                out |= {f"tools/{c}" for c in consts if isinstance(c, str) and c.endswith(".py")}
    return out


_TOOLS = sorted(f"tools/{f}" for f in os.listdir(os.path.join(_ROOT, "tools"))
                if f.endswith(".py"))


@pytest.mark.parametrize("tool", _TOOLS)
def test_a_tool_change_selects_the_tests_loading_it(tree, tool):
    graph = tree
    loaders = {t for t in graph.tests if tool in _loaded_tools(t)}
    assert loaders - graph.selected(tool) == set()


def test_a_tool_a_loaded_tool_loads_selects_the_tests_loading_that_tool(tree):
    graph = tree
    loaders = {t for t in graph.tests
               if _loaded_tools(t) & {"tools/gate.py", "tools/publish_tree.py"}}
    assert loaders and loaders - graph.selected("tools/build_overrides.py") == set()


def _builds_from_the_root(pysource, builder) -> bool:
    """Whether a path value of `builder`'s body, no argument read, is anchored at the root."""
    unread = dict.fromkeys(builder.params + ([builder.star] if builder.star else []), "")
    return any(pysource.anchored(s) for x in builder.exprs
               for s in pysource._strings(pysource._value(x, {**builder.home, **unread})))


@needs_checkout
def test_no_builder_call_in_tests_or_tools_reads_as_unknown():
    """Every call in tests/ and tools/ of a path builder whose body builds a path from the
    root names a path from the root, whatever its arguments: one pysource cannot read stands
    as an unknown part."""
    ct = load_tool("changed_tests")
    pysource = ct.pysource
    graph = ct._Graph(sorted(ct._files()))
    calls, unknown = 0, []
    for f in graph.files:
        if not f.endswith(".py") or not f.startswith(("tests/", "tools/")) or f in graph.unread:
            continue
        facts = pysource._facts(pysource.read(os.path.join(_ROOT, f)), f)
        envs = facts.envs(f, graph.namespaces, pysource._seed(f))
        for n, scope in facts.nodes:
            builder = pysource._callee(n, envs[scope]) if isinstance(n, ast.Call) else None
            if builder is not None and _builds_from_the_root(pysource, builder):
                calls += 1
                if not any(pysource.anchored(s)
                           for s in pysource._strings(pysource._value(n, envs[scope]))):
                    unknown.append(f"{f}:{n.lineno}")
    assert calls and unknown == []


def test_a_native_change_selects_every_test_reaching_the_core(tree):
    graph = tree
    picked = graph.selected("native/swi3score/Decoder.cpp")
    importing = set()
    for t in graph.tests:
        with open(os.path.join(_ROOT, t), encoding="utf-8") as f:
            for node in ast.walk(ast.parse(f.read())):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else \
                    [a.value for a in node.args if isinstance(a, ast.Constant)] \
                    if isinstance(node, ast.Call) else []
                if any(isinstance(n, str) and n.split(".")[0] == "swi3score" for n in names):
                    importing.add(t)
    assert importing and importing - picked == set()
    assert graph.selected("swi3s_studio/session.py") - picked == set()
    assert graph.selected("swi3s_studio/api.py") - picked == set()


# Every way a file can fail to be read: its bytes (a syntax error, an undecodable byte, a null
# byte), its permission, and nesting too deep to parse or to walk. Each breakage is unreadable on
# every supported interpreter at the default limit; a valid source that is read or not by the
# limit a case sets is test_a_deep_source_is_read_where_it_parses_and_named_where_it_does_not.
_BREAKAGES = {"syntax": b"def (:\n", "undecodable": b"x = '\xe9'\n", "null byte": b"x = 1\0\n",
              "permission": None,
              "deep sum": b"X = 'a'" + b" + y" * 1000 + b"\n",
              "deep unary": b"X = " + b"-" * 10000 + b"1\n",
              "deep calls": b"X = " + b"f(" * 300 + b")" * 300 + b"\n"}
_ROLES = [dep_graphs.TESTS[0], dep_graphs.HELPERS[0], dep_graphs.TOOLS[0], dep_graphs.PACKAGE[0],
          dep_graphs.CONFTEST, dep_graphs.SCRIPT]
_CASES = [(role, b) for role in _ROLES for b in sorted(_BREAKAGES)
          if role != dep_graphs.SCRIPT or b == "permission"]


def _break(path, breakage: str) -> None:
    if _BREAKAGES[breakage] is None:
        path.chmod(0)
        try:
            path.read_bytes()
        except OSError:
            return
        path.chmod(0o644)
        pytest.skip("this user reads a file of mode 000")
    path.write_bytes(_BREAKAGES[breakage])


@pytest.mark.parametrize("broken, breakage", _CASES, ids=[f"{r}-{b}" for r, b in _CASES])
@pytest.mark.parametrize("seed", range(8))
def test_an_unreadable_source_is_named_and_reaches_every_file(tmp_path, monkeypatch, seed,
                                                              broken, breakage):
    """A source or script that cannot be read, in any role and for any reason, is named; the
    selection still holds every test the intact checkout selects, and a broken test file is
    selected by every change."""
    files, expected = dep_graphs.checkout(seed)
    ct = _in_checkout(tmp_path, monkeypatch, files)
    _break(tmp_path / broken, breakage)
    try:
        by_path, unread = ct._selection(sorted(files))
    finally:
        (tmp_path / broken).chmod(0o644)
    assert list(unread) == [broken] and broken.rsplit("/", 1)[1] in unread[broken]
    assert {p: sorted(set(expected[p]) - by_path[p]) for p in files
            if set(expected[p]) - by_path[p]} == {}
    if broken in dep_graphs.TESTS:
        assert all(broken in by_path[p] for p in files)


def _frames() -> int:
    """How many frames the calling thread's stack holds."""
    n, frame = 0, sys._getframe()
    while frame is not None:
        n, frame = n + 1, frame.f_back
    return n


@pytest.mark.parametrize("fits", [True, False], ids=["the-limit-fits-it", "it-does-not"])
def test_a_deep_source_is_read_where_it_parses_and_named_where_it_does_not(tmp_path, monkeypatch,
                                                                           fits):
    """A valid source nested 1000 deep is read, reaching only its real dependents, under a
    recursion limit its reading fits in; under one 200 frames above the caller's it does not,
    and it is named and selected by every change. The nesting is a string built by `+`, which
    pysource reads by Python recursion, so it costs the same against the limit on every
    interpreter; a nesting only the parser walks does not (from 3.12 the parser has a limit of
    its own). Each case sets its limit, so both run on every interpreter; each case's text is
    its own, so no reading cached by another case answers for it."""
    deep = (f"# under a limit that {'fits' if fits else 'does not fit'}: no text read before\n"
            "from swi3s_studio import pb\nX = pb.P + 'a'" + " + pb.y" * 1000 + "\n")
    files = {"tests/test_deep.py": deep, "tests/test_other.py": "import swi3s_studio.pc\n",
             "swi3s_studio/__init__.py": "", "swi3s_studio/pb.py": "x = 1\n",
             "swi3s_studio/pc.py": "y = 1\n"}
    ct = _in_checkout(tmp_path, monkeypatch, files)
    was = sys.getrecursionlimit()
    sys.setrecursionlimit(20_000 if fits else _frames() + 200)
    try:
        by_path, unread = ct._selection(sorted(files))
    finally:
        sys.setrecursionlimit(was)
    if fits:
        both = {"tests/test_deep.py", "tests/test_other.py"}
        assert (by_path, unread) == ({"swi3s_studio/__init__.py": both,
                                      "swi3s_studio/pb.py": {"tests/test_deep.py"},
                                      "swi3s_studio/pc.py": {"tests/test_other.py"},
                                      "tests/test_deep.py": {"tests/test_deep.py"},
                                      "tests/test_other.py": {"tests/test_other.py"}}, {})
    else:
        assert list(unread) == ["tests/test_deep.py"] and "test_deep.py" in unread["tests/test_deep.py"]
        assert all("tests/test_deep.py" in by_path[p] for p in files)
        assert "tests/test_other.py" not in by_path["swi3s_studio/pb.py"]


def test_a_source_with_an_encoding_declaration_is_read(tmp_path, monkeypatch):
    ct = _in_checkout(tmp_path, monkeypatch, {"tests/test_b.py": "x = 1\n"})
    (tmp_path / "tests" / "test_b.py").write_bytes(b"# -*- coding: latin-1 -*-\nx = '\xe9'\n")
    assert ct._selection(["tests/test_b.py"]) == ({"tests/test_b.py": {"tests/test_b.py"}}, {})


@needs_checkout
def test_the_git_listing_is_the_files_selection_reads():
    ct = load_tool("changed_tests")
    tracked = subprocess.run(["git", "ls-files"], cwd=_ROOT, capture_output=True, text=True,
                             check=True).stdout.split()
    assert set(tracked) - set(ct._files()) <= {
        f for f in tracked if not os.path.isfile(os.path.join(_ROOT, f))}

"""The gui-mark guard of tests/conftest.py (docs/TESTING.md §1.1): a test without the gui or
perf mark fails when it, or any fixture it uses, builds a widget, whatever the way it builds
it, the container it sits in, the way it is marked, the fixture's scope, the shape of the
value that fixture returns, and the order the tests run in. Each test generates scratch test
files and runs ONE child pytest over them under the repository's conftest."""
import itertools
import ntpath
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD = "builds widgets but is not marked gui"

_MAKE = "def make():\n    from PySide6.QtWidgets import QLabel\n    return QLabel()\n"
# acquisition form -> (module-level code, test body, whether the test requests `page`)
FORMS = {
    "body_import": ("", "from PySide6.QtWidgets import QLabel\nw = QLabel()", False),
    "module_class": ("from PySide6.QtWidgets import QLabel", "w = QLabel()", False),
    "module_qtwidgets": ("from PySide6 import QtWidgets", "w = QtWidgets.QLabel()", False),
    "ui_class": ("from swi3s_studio.ui.timing_view import TimingView", "w = TimingView()", False),
    "main_window": ("from swi3s_studio.ui.main_window import MainWindow", "w = MainWindow()",
                    False),
    "helper_module": ("import support", "w = support.make()", False),
    "helper_tests_package": ("from tests.support import make", "w = make()", False),
    "helper_from": ("from support import make", "w = make()", False),
    "partial": ("import functools\nfrom PySide6.QtWidgets import QLabel\n"
                "make = functools.partial(QLabel, 'x')", "w = make()", False),
    "subclass": ("from PySide6.QtWidgets import QWidget\n\n\nclass Pane(QWidget):\n    pass",
                 "w = Pane()", False),
    "plugin_fixture": ("", "w = page", True),
}
CONTAINERS = ("function", "method", "async", "unittest")
# mark form -> (module-level code, decorator); "none" is the unmarked test
MARKS = {
    "none": ("", ""),
    "decorator": ("", "@pytest.mark.gui"),
    "pytestmark": ("pytestmark = pytest.mark.gui", ""),
    "pytestmark_list": ("pytestmark = [pytest.mark.gui, pytest.mark.scratch]", ""),
    "pytestmark_annotated": ("pytestmark: list = [pytest.mark.gui]", ""),
    "alias": ("gui = pytest.mark.gui", "@gui"),
    "from_pytest": ("from pytest import mark", "@mark.gui"),
}

# Loaded with -p: the markers, a QApplication made by an autouse fixture (making it is not
# observed), the `page` fixture, and a runner for async tests.
_PLUGIN = '''
import asyncio
import inspect

import pytest


def pytest_configure(config):
    for name in ("gui", "perf", "scratch"):
        config.addinivalue_line("markers", name + ": scratch")


@pytest.fixture(scope="session", autouse=True)
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def page():
    from PySide6.QtWidgets import QLabel
    return QLabel()


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    if inspect.iscoroutinefunction(pyfuncitem.obj):
        args = {n: pyfuncitem.funcargs[n] for n in pyfuncitem._fixtureinfo.argnames}
        asyncio.run(pyfuncitem.obj(**args))
        return True
    return None
'''
_MARKERS_ONLY = _PLUGIN.split("\n\n\n@pytest.fixture")[0]


def grid_files() -> dict:
    """{file name: source} for every acquisition form x container x mark form, and the
    helper module the helper forms import."""
    files = {"support.py": _MAKE}
    for f, (mod, body, page) in FORMS.items():
        for c in CONTAINERS:
            if c == "unittest" and page:
                continue                    # a TestCase method takes no fixture argument
            for m, (top, deco) in MARKS.items():
                deco = deco + "\n" if deco else ""
                arg = "page" if page else ""
                if c == "unittest":
                    test = (f"import unittest\n\n\nclass TestX(unittest.TestCase):\n"
                            f"{textwrap.indent(deco, '    ')}    def test_w(self):\n"
                            + textwrap.indent(body, " " * 8))
                elif c == "method":
                    test = (f"class TestX:\n{textwrap.indent(deco, '    ')}"
                            f"    def test_w(self{', ' + arg if arg else ''}):\n"
                            + textwrap.indent(body, " " * 8))
                else:
                    kw = "async def" if c == "async" else "def"
                    test = f"{deco}{kw} test_w({arg}):\n" + textwrap.indent(body, "    ")
                files[f"test_{f}__{c}__{m}.py"] = f"import pytest\n{mod}\n{top}\n\n\n{test}\n"
    return files


SCOPES = ("function", "class", "module", "session")
ACQUIRED = {"argument": ("made", "made"),
            "getfixturevalue": ("request", "request.getfixturevalue('made')")}
VALUES = {"widget": "QLabel('x')", "tuple": "(QLabel('x'), 1)", "holder": "Holder()"}


def shape_files() -> dict:
    """{file name: source} for every fixture scope x value shape x first user x way of
    acquiring it: a fixture `made` builds a widget the first time a test uses it, test_1
    (marked or not) uses it first, then the unmarked test_2 and the marked test_3, each
    naming it as an argument or calling request.getfixturevalue."""
    files = {}
    for scope, shape, first, how in itertools.product(SCOPES, VALUES, ("marked", "unmarked"),
                                                      ACQUIRED):
        value = VALUES[shape]
        deco = "@pytest.mark.gui\n" if first == "marked" else ""
        param, use = ACQUIRED[how]
        arg = f"self, {param}" if scope == "class" else param
        tests = (f"{deco}def test_1_first(ARG):\n    assert USE\n\n\n"
                 "def test_2_unmarked(ARG):\n    assert USE\n\n\n"
                 "@pytest.mark.gui\ndef test_3_marked(ARG):\n    assert USE\n"
                 ).replace("ARG", arg).replace("USE", use)
        if scope == "class":
            tests = "class TestShape:\n" + textwrap.indent(tests, "    ")
        files[f"test_{scope}__{shape}__{first}__{how}.py"] = (
            "import pytest\nfrom PySide6.QtWidgets import QLabel\n\n\n"
            "class Holder:\n    def __init__(self):\n        self.w = QLabel('x')\n\n\n"
            f"@pytest.fixture(scope='{scope}')\ndef made():\n    return {value}\n\n\n"
            + tests)
    return files


def _stem(case: ET.Element) -> str:
    """The module name of a junit test case: its `file` (or `classname`), whose separator is
    the platform's, `/` or `\\`."""
    return ntpath.basename(case.get("file", case.get("classname", ""))).removesuffix(".py")


def test_a_junit_file_names_its_module_with_either_separator():
    for file in ("tests/test_x.py", "tests\\test_x.py", "test_x.py"):
        assert _stem(ET.Element("testcase", file=file)) == "test_x", file


def _run(tmp_path, files: dict, plugin: str = _PLUGIN) -> dict:
    """Run one child pytest over `files` under tests/conftest.py and the scratch plugin:
    {(file stem, test name): failure message, or None for a pass}."""
    tests = tmp_path / "tests"
    tests.mkdir()
    for name, src in files.items():
        (tests / name).write_text(src, encoding="utf-8")
    (tmp_path / "scratch_guard_plugin.py").write_text(plugin, encoding="utf-8")
    path = [str(tmp_path), str(tests), os.path.join(_ROOT, "tests"), _ROOT]
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1", PYTHONPATH=os.pathsep.join(path))
    report = tmp_path / "report.xml"
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          "-p", "no:xdist", "-p", "conftest", "-p", "scratch_guard_plugin",
                          f"--junitxml={report}", "-o", "junit_family=xunit1", "tests"],
                         cwd=tmp_path, env=env, capture_output=True, encoding="utf-8",
                         errors="replace", timeout=600)
    assert report.exists(), run.stdout[-3000:] + run.stderr[-3000:]
    out = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        bad = case.find("failure")
        if bad is None:
            bad = case.find("error")
        if case.find("skipped") is not None:
            bad = ET.Element("skipped", message="skipped")
        out[(_stem(case), case.get("name"))] = None if bad is None else bad.get("message", "failed")
    assert len(out) >= len([f for f in files if f.startswith("test_")]), run.stdout[-3000:]
    return out


def _wrong(results: dict, unmarked) -> list:
    """The cases where an unmarked test did not fail with the guard's message, or a marked
    one did not pass."""
    bad = []
    for (stem, name), message in sorted(results.items()):
        if unmarked(stem, name):
            if not message or GUARD not in message:
                bad.append(f"MISSED {stem}::{name}: {message}")
        elif message is not None:
            bad.append(f"FALSE ALARM {stem}::{name}: {message}")
    return bad


def test_an_unmarked_widget_test_fails_and_a_marked_one_passes(tmp_path):
    """Over every acquisition form x container x mark form, the unmarked widget test fails
    with the guard's message and every marked one passes."""
    results = _run(tmp_path, grid_files())
    assert len(results) == len(FORMS) * len(CONTAINERS) * len(MARKS) - len(MARKS) * sum(
        page for _m, _b, page in FORMS.values())
    wrong = _wrong(results, lambda stem, _n: stem.endswith("__none"))
    assert not wrong, "\n".join(wrong)


def test_a_widget_a_broader_fixture_built_flags_every_unmarked_user(tmp_path):
    """A fixture that built a widget flags every unmarked test that uses it, the ones that
    reuse its cached value included, whatever its scope, the shape of its value and whether
    a marked test used it first; marked users pass."""
    results = _run(tmp_path, shape_files())
    assert len(results) == len(SCOPES) * len(VALUES) * 2 * len(ACQUIRED) * 3
    wrong = _wrong(results, lambda stem, name: name == "test_2_unmarked" or (
        name == "test_1_first" and "__unmarked__" in stem))
    assert not wrong, "\n".join(wrong)


def test_a_temporary_widget_is_seen(tmp_path):
    """A widget built and dropped in one expression is seen, in the test that makes the
    QApplication and in a later one."""
    files = {"test_temporary.py": (
        "def test_a_makes_the_application_and_a_temporary_label():\n"
        "    from PySide6.QtWidgets import QApplication, QLabel\n"
        "    assert QApplication.instance() is None\n"
        "    app = QApplication([])\n"
        "    assert QLabel('x').text() == 'x' and app\n\n\n"
        "def test_b_temporary_label():\n"
        "    from PySide6.QtWidgets import QLabel\n"
        "    assert QLabel('x').text() == 'x'\n")}
    results = _run(tmp_path, files, _MARKERS_ONLY)
    assert len(results) == 2
    assert not _wrong(results, lambda _s, _n: True), results


def test_a_test_that_builds_nothing_and_a_qcoreapplication_test_pass(tmp_path):
    """Controls: a test that builds nothing and one that makes a QCoreApplication pass."""
    files = {"test_controls.py": (
        "def test_builds_nothing():\n    assert 1 + 1 == 2\n\n\n"
        "def test_makes_a_qcoreapplication():\n"
        "    from PySide6.QtCore import QCoreApplication, QObject\n"
        "    assert QCoreApplication.instance() is None\n"
        "    app = QCoreApplication([])\n"
        "    assert QObject(app).parent() is app\n")}
    results = _run(tmp_path, files, _MARKERS_ONLY)
    assert results == {("test_controls", "test_builds_nothing"): None,
                       ("test_controls", "test_makes_a_qcoreapplication"): None}


def test_a_test_that_only_makes_the_qapplication_is_not_flagged(tmp_path):
    """The guard's limit: making the QApplication is not observed, so an unmarked test that
    makes it and builds no widget passes."""
    files = {"test_application.py": (
        "def test_makes_only_the_application():\n"
        "    from PySide6.QtWidgets import QApplication\n"
        "    assert QApplication.instance() is None\n"
        "    assert QApplication([])\n")}
    results = _run(tmp_path, files, _MARKERS_ONLY)
    assert results == {("test_application", "test_makes_only_the_application"): None}


_TEARDOWN_BUILDER = (
    "import pytest\n\n\n"
    "@pytest.fixture(scope={scope!r})\n"
    "def builds_in_teardown():\n"
    "    yield None\n"
    "    from PySide6.QtWidgets import QApplication, QLabel\n"
    "    app = QApplication.instance() or QApplication([])\n"
    "    assert QLabel('x') and app\n\n\n")


@pytest.mark.parametrize("scope", ["function", "module", "session"])
def test_a_widget_built_in_a_fixtures_teardown_fails_its_unmarked_user(tmp_path, scope):
    """A fixture an unmarked test used that builds a widget in its teardown fails the test in
    whose teardown it ran, whatever its scope; the same fixture used only by a marked test
    flags nothing, an unmarked test after it included."""
    files = {
        "test_a_marked.py": _TEARDOWN_BUILDER.format(scope=scope) + (
            "@pytest.mark.gui\ndef test_1_marked(builds_in_teardown):\n    pass\n\n\n"
            "def test_2_bystander():\n    pass\n"),
        "test_b_unmarked.py": _TEARDOWN_BUILDER.format(scope=scope) + (
            "def test_unmarked(builds_in_teardown):\n    pass\n")}
    results = _run(tmp_path, files, _MARKERS_ONLY)
    assert results[("test_a_marked", "test_1_marked")] is None, results
    assert results[("test_a_marked", "test_2_bystander")] is None, results
    assert GUARD in (results[("test_b_unmarked", "test_unmarked")] or ""), results

"""Import spellings written as source text, with the files each one makes Python run.

`POINTS` holds each listed spelling × context × target: the
spellings of an import statement (first or later in a list, aliased, parenthesised, spread
over lines, spaced dots, from-imports) and of a load by call (`import_module` given the module,
a name bound to it or a conditional expression holding it, `monkeypatch.setattr` of a dotted target, `-m` with the module or a
name bound to it after it), the loads the tree uses; the
contexts a test file holds one in (top level, a function, a `-c` script, a triple-quoted, an
f-string and an indented script); and two targets, a module in a package's sub-package and a
top-level tests/ helper. `files_run` gives what each statement runs, recorded by running it in a
child interpreter against `CHECKOUT`, whose modules are empty; a load by call names its target
module's file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

CHECKOUT = {
    "swi3s_studio/__init__.py": "",
    "swi3s_studio/sub/__init__.py": "",
    "swi3s_studio/sub/leaf.py": "X = 1\n",
    "swi3s_studio/sub/other.py": "X = 1\n",
    "tests/helperx.py": "X = 1\n",
    "tests/otherx.py": "X = 1\n",
}
TARGETS = {"subpackage": ("swi3s_studio.sub.leaf", "swi3s_studio/sub/leaf.py"),
           "helper": ("helperx", "tests/helperx.py")}


def _statements(target: str) -> dict[str, str]:
    parent, _, last = target.rpartition(".")
    sibling = f"{parent}.other" if parent else "otherx"
    out = {
        "import": f"import {target}",
        "import_as": f"import {target} as t",
        "import_later": f"import {sibling}, {target}",
        "import_later_as": f"import {sibling} as s, {target} as t",
        "import_spaced_dots": f"import {target.replace('.', ' . ')}",
        "from_attribute": f"from {target} import X",
        "from_attribute_later": f"from {target} import X as a, X",
    }
    pkg, sib = (parent, "other") if parent else ("tests", "otherx")
    out.update({
        "from": f"from {pkg} import {last}",
        "from_parenthesised": f"from {pkg} import ({last})",
        "from_later": f"from {pkg} import {sib}, {last}",
        "from_over_lines": f"from {pkg} import (\n    {sib},\n    {last},\n)",
        "from_as": f"from {pkg} import {last} as t",
    })
    return out


def _loads(target: str) -> dict[str, str]:
    return {
        "import_module": f"import importlib\nimportlib.import_module({target!r})",
        "monkeypatch": f"def test_x(monkeypatch):\n    monkeypatch.setattr({target + '.X'!r}, 2)",
        "dash_m": f"import subprocess, sys\nsubprocess.run([sys.executable, '-m', {target!r}])",
        "dash_m_name": f"import subprocess, sys\nMOD = {target!r}\n"
                       "subprocess.run([sys.executable, '-m', MOD])",
        "import_module_name": f"import importlib\nNAME = {target!r}\nimportlib.import_module(NAME)",
        "import_module_choice": f"import importlib, sys\n"
                                f"importlib.import_module({target!r} if sys.argv else 'none')",
    }


CONTEXTS = {
    "top": lambda st: st + "\n",
    "function": lambda st: "def f():\n" + textwrap.indent(st, "    ") + "\n",
    "dash_c": lambda st: f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {st!r}])\n",
    "triple_quoted": lambda st: f'SCRIPT = """\n{st}\n"""\n',
    "fstring": lambda st: f'ROOT = "r"\nSCRIPT = f"""\nimport sys\nsys.path.insert(0, {{ROOT!r}})\n'
                          f'{st}\n"""\n',
    "indented": lambda st: 'SCRIPT = """\n' + textwrap.indent(st, "    ") + '\n    """\n',
}

_RECORD = r"""
import json, os, sys
root = sys.argv[1]
sys.path[:0] = [root, os.path.join(root, "tests")]
out = {}
for key, statement in json.loads(sys.stdin.read()).items():
    before = set(sys.modules)
    exec(compile(statement, key, "exec"), {})
    out[key] = sorted(os.path.relpath(m.__file__, root).replace(os.sep, "/")
                      for name, m in list(sys.modules.items())
                      if name not in before and getattr(m, "__file__", None)
                      and os.path.realpath(m.__file__).startswith(os.path.realpath(root)))
    for name in set(sys.modules) - before:
        del sys.modules[name]
print(json.dumps(out))
"""


def write_checkout(root: str, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def _forms(target: str) -> dict[str, str]:
    return {**_statements(target), **_loads(target)}


# A fixture is requested by a test function, so the monkeypatch form stands only in code.
POINTS = [(t, form, context) for t, (target, _f) in TARGETS.items()
          for form in _forms(target) for context in CONTEXTS
          if form != "monkeypatch" or context in ("top", "function")]


def text(t: str, form: str, context: str) -> str:
    """The test file holding spelling `form` of target `t` in `context`."""
    return CONTEXTS[context](_forms(TARGETS[t][0])[form])


def files_run(scratch: str) -> dict[tuple[str, str], list[str]]:
    """{(target, form): the checkout files it runs}; `scratch` is an empty directory the
    recording checkout is written into."""
    write_checkout(scratch, CHECKOUT)
    statements = {f"{t}:{form}": st for t, (target, _f) in TARGETS.items()
                  for form, st in _statements(target).items()}
    ran = json.loads(subprocess.run(
        [sys.executable, "-I", "-c", _RECORD, scratch], input=json.dumps(statements),
        capture_output=True, text=True, check=True).stdout)
    out = {}
    for t, (target, file) in TARGETS.items():
        for form in _forms(target):
            out[(t, form)] = ran.get(f"{t}:{form}", [file])
            assert file in out[(t, form)], (t, form, out[(t, form)])
    return out

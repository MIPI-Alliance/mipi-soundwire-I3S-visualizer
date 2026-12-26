"""What a bundle review must read, for the running interpreter, the installed runtime closure and
PyInstaller: each owner's identity, its declared licence files, the notice-name sweep's hits it
does not account for, and the inventory of each native file with how the review record covers it.

    python3 tools/bundle_review.py [--platform-tag TAG] [--manifest PYTHON.json] [--record PATH]

A person reads the output, writes the record entries (tools/bundle_review.toml) and commits them
with any held texts. An inventory item the record does not cover is printed under "?"; the
build never runs this tool.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable
from email.parser import BytesHeaderParser

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import bundle_inventory as bi  # noqa: E402 — tools/ is not a package; loaded from beside this file
import bundle_notices as bn  # noqa: E402
import outcome  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def runtime_closure(env: bn.Environment, requirements: str) -> list[str]:
    """The canonical names of the installed distributions `requirements` names, the ones they
    require (markers evaluated with no extra) and PyInstaller's, sorted."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    with open(requirements, encoding="utf-8") as f:
        todo = [Requirement(line.split("#", 1)[0].strip()) for line in f
                if line.split("#", 1)[0].strip()]
    todo += [Requirement("pyinstaller"), Requirement("pyinstaller-hooks-contrib")]
    seen: set[str] = set()
    while todo:
        req = todo.pop()
        name = canonicalize_name(req.name)
        if name in seen or name not in env.dists or (
                req.marker is not None and not req.marker.evaluate({"extra": ""})):
            continue
        seen.add(name)
        with open(os.path.join(env.dists[name].dist_info, "METADATA"), "rb") as f:
            todo += [Requirement(r) for r in BytesHeaderParser().parse(f).get_all("Requires-Dist") or []]
    return sorted(seen)


def coverage(items: Iterable[str], entry: dict) -> dict[str, list[str]]:
    """{covering notice, "-" or "?": items} for `items` under `entry`'s inventory."""
    covered = {i: n for n, listed in entry.get("inventory", {}).items() for i in listed}
    out: dict[str, list[str]] = {}
    for item in sorted(items):
        out.setdefault(covered.get(item, "?"), []).append(item)
    return out


def sweep_hits(dist: bn.Dist, entry: dict) -> list[str]:
    """The files of `dist` whose names the notice sweep matches and that its review does not
    account for: not declared, not in `also`, not in `not_notices`."""
    declared = {os.path.normcase(os.path.realpath(s)) for s in bn.declared_notices(dist)[0].values()}
    known = set(entry.get("also", [])) | set(entry.get("not_notices", []))
    return sorted(p for p, _h in dist.rows
                  if bi.NOTICE_NAME.search(p.replace("\\", "/").rsplit("/", 1)[-1])
                  and p not in known and ".dist-info/" not in p.replace("\\", "/")
                  and os.path.normcase(os.path.realpath(os.path.join(dist.site, p))) not in declared)


def _inventories(root: str, files: list[str]) -> dict[str, object]:
    return {rel: bi.inventory(os.path.join(root, rel)) for rel in bi.native_files(root, files)}


def report(env: bn.Environment, review: bn.Review, names: list[str], tag: str,
           manifest: str | None) -> list[str]:
    lines = []
    interp = review.interpreter.get(env.interpreter_name, {})
    lines += [f'[interpreter."{env.interpreter_name}"]   # {tag}',
              f'fingerprints = ["{bn.interpreter_fingerprint(env)}"]']
    files = []
    for base, _dirs, names_ in os.walk(env.interpreter_root):
        if not bn._under(bn._real(base), env.base_site_dirs):
            files += [os.path.relpath(os.path.join(base, n), env.interpreter_root) for n in names_]
    lines += _binary_lines(env.interpreter_root, files, interp)
    if manifest:
        with open(manifest, encoding="utf-8") as f:
            data = json.load(f)
        lines.append("# manifest licences: " + ", ".join(
            sorted({str(lic) for ext in data.get("build_info", {}).get("extensions", {}).values()
                    for e in ext for lic in e.get("licenses", [])})))
    for name in names:
        dist = env.dists[name]
        entry = review.distribution.get(name, {})
        lines += ["", f"[distribution.{name}]   # {dist.version} {tag}",
                  f'fingerprints = ["{bn.payload_fingerprint(dist)}"]']
        lines += [f"# declared: {d}" for d in sorted(bn.declared_notices(dist)[0])]
        lines += [f"# sweep, not accounted for: {h}" for h in sweep_hits(dist, entry)]
        lines += _binary_lines(dist.site, [p for p, _h in dist.rows], entry)
    return lines


def _binary_lines(root: str, files: list[str], entry: dict) -> list[str]:
    out = []
    for rel, inv in sorted(_inventories(root, files).items()):
        if inv is None:
            out.append(f"# {rel}: inventory not computable"
                       + ("" if entry.get("inventory_source") else " (needs inventory_source)"))
            continue
        for notice, items in coverage(inv, entry).items():
            out.append(f"# {rel}: {notice} = {items}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--platform-tag", default=bn.interpreter_name())
    ap.add_argument("--manifest", help="python-build-standalone's PYTHON.json, when held")
    ap.add_argument("--record", default=os.path.join(ROOT, "tools", "bundle_review.toml"))
    args = ap.parse_args(argv)
    env = bn.read_environment(ROOT)
    review = bn.load_review(args.record, ROOT)
    names = runtime_closure(env, os.path.join(ROOT, "requirements.txt"))
    print("\n".join(report(env, review, names, args.platform_tag, args.manifest)))
    return 0


if __name__ == "__main__":
    outcome.tool_main(main)

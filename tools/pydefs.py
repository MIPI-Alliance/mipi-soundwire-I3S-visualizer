"""The classes and functions a Python module defines, and the definition that owns each node,
read from its syntax tree.

    for d in defs(tree):            # outer before inner
        d.node, d.qual, d.parent    # the def or class, its dotted name, the one around it
    owner = owners(tree)            # {id(node): the dotted name of its innermost def or class}
    owner = owner_defs(tree)        # {id(node): its innermost Def, None outside every one}
    for n in inline(handler.body):  # what runs as those statements run, nested defs left out

A dotted name joins the names of the classes and functions around a definition (`C.m.inner`).
A definition owns every node below it, its decorators, defaults and annotations included; a
node outside every definition is owned by `MODULE`. A lambda is no definition. Every walk is
iterative, so a tree of any depth `ast.parse` gives is read.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Iterable, Iterator, Optional, Union

MODULE = "<module>"
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True, eq=False)
class Def:
    """A def or class statement, its dotted name, and the definition around it (None at the
    top level)."""
    node: Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef]
    qual: str
    parent: Optional["Def"]

    @property
    def is_function(self) -> bool:
        return not isinstance(self.node, ast.ClassDef)


def _scan(tree: ast.AST) -> tuple[list[Def], dict[int, Optional[Def]]]:
    """(`defs`, `owner_defs`) of `tree`, from one walk in source order."""
    out: list[Def] = []
    owner: dict[int, Optional[Def]] = {id(tree): None}
    stack: list[tuple[ast.AST, Optional[Def]]] = [(tree, None)]
    while stack:
        node, around = stack.pop()
        inside = around
        if node is not tree and isinstance(node, _DEFS):
            inside = Def(node, f"{around.qual}.{node.name}" if around else node.name, around)
            out.append(inside)
        children = list(ast.iter_child_nodes(node))
        for child in children:
            owner[id(child)] = inside
        stack.extend((child, inside) for child in reversed(children))
    return out, owner


def defs(tree: ast.AST) -> list[Def]:
    """Every def and class in `tree`, in source order, outer before inner."""
    return _scan(tree)[0]


def owner_defs(tree: ast.AST) -> dict[int, Optional[Def]]:
    """{id(node): the innermost definition below which it is, None for none} for every node
    of `tree` (a definition itself is owned by the one around it). Two definitions sharing a
    dotted name (a property's getter and setter) are two owners."""
    return _scan(tree)[1]


def owners(tree: ast.AST) -> dict[int, str]:
    """{id(node): the dotted name of the innermost definition below which it is, or MODULE}
    for every node of `tree` (a definition itself is owned by the one around it)."""
    return {k: MODULE if d is None else d.qual for k, d in owner_defs(tree).items()}


def inline(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """The nodes of `body` and below them, each def, class or lambda left out with everything
    below it: its body does not run as `body` does."""
    stack = list(body)
    while stack:
        n = stack.pop()
        if isinstance(n, (*_DEFS, ast.Lambda)):
            continue
        yield n
        stack.extend(ast.iter_child_nodes(n))

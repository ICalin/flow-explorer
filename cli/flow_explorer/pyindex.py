"""Static symbol and call index for Python source. Stdlib only.

Resolution is best effort: a call that cannot be pinned to a symbol in the repo
produces no edge, so the graph can miss calls but should not invent them.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath

FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
DEF_NODES = (*FUNCTION_NODES, ast.ClassDef)
ROOT_MARKERS = {"manage.py", "pyproject.toml", "setup.py", "setup.cfg"}
# How Celery starts a task, as in send_email.delay(...) or SendEmail.apply_async(...).
TASK_START_METHODS = {"delay", "apply_async", "s", "si"}


@dataclass
class Symbol:
    path: str
    qual: str
    kind: str  # function | method | class | const
    line: int
    end_line: int
    source: str  # own text, with nested defs reduced to one line
    node: ast.AST | None = None
    # For ``send = app.register_task(SendTask())``: the class this name stands for.
    wraps: str | None = None

    @property
    def id(self) -> str:
        return f"{self.path}::{self.qual}"


@dataclass(frozen=True)
class Edge:
    target: Symbol
    kind: str  # call | ref | const | task
    line: int


@dataclass
class Module:
    path: str
    symbols: dict[str, Symbol] = field(default_factory=dict)
    imports: dict[str, list[str]] = field(default_factory=dict)
    star_imports: list[list[str]] = field(default_factory=list)


def _start_line(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", [])
    return min([d.lineno for d in decorators] + [node.lineno])


def _child_defs(body: Iterable[ast.stmt]) -> Iterator[ast.AST]:
    """Defs directly in this body, looking through if/try/with/for blocks."""
    for stmt in body:
        if isinstance(stmt, DEF_NODES):
            yield stmt
        else:
            for name in ("body", "orelse", "finalbody"):
                yield from _child_defs(getattr(stmt, name, []))
            for handler in getattr(stmt, "handlers", []):
                yield from _child_defs(handler.body)


def _own_source(node: ast.AST, lines: list[str]) -> str:
    start = _start_line(node)
    own = lines[start - 1 : node.end_lineno]
    children = sorted(_child_defs(node.body), key=_start_line, reverse=True)
    for child in children:
        first = _start_line(child) - start
        last = child.end_lineno - start
        indent = own[first][: len(own[first]) - len(own[first].lstrip())]
        keyword = "class" if isinstance(child, ast.ClassDef) else "def"
        own[first : last + 1] = [f"{indent}{keyword} {child.name}: ..."]
    return "\n".join(own)


def _import_target(path: str, node: ast.ImportFrom) -> list[str]:
    parts = (node.module or "").split(".") if node.module else []
    if not node.level:
        return parts
    package = list(PurePosixPath(path).parent.parts)
    keep = len(package) - (node.level - 1)
    return package[: max(keep, 0)] + parts


def _collect_imports(
    node: ast.AST,
    path: str,
    imports: dict[str, list[str]],
    star: list[list[str]] | None = None,
) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.asname:
                imports[alias.asname] = alias.name.split(".")
            else:
                first = alias.name.split(".")[0]
                imports[first] = [first]
    elif isinstance(node, ast.ImportFrom):
        target = _import_target(path, node)
        for alias in node.names:
            if alias.name == "*":
                if star is not None:
                    star.append(target)
            else:
                imports[alias.asname or alias.name] = [*target, alias.name]


def _registered_task_class(value: ast.AST | None) -> str | None:
    """``SendTask`` in ``app.register_task(SendTask())``, Celery's way to register a class."""
    if not isinstance(value, ast.Call) or not value.args:
        return None
    chain = _attr_chain(value.func)
    instance = value.args[0]
    if (
        chain
        and chain[-1] == "register_task"
        and isinstance(instance, ast.Call)
        and isinstance(instance.func, ast.Name)
    ):
        return instance.func.id
    return None


def parse_module(path: str, text: str) -> Module | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    lines = text.splitlines()
    module = Module(path=path)

    def add_defs(body: Iterable[ast.stmt], prefix: str, in_class: bool) -> None:
        for node in _child_defs(body):
            qual = f"{prefix}{node.name}"
            if isinstance(node, ast.ClassDef):
                kind = "class"
            else:
                kind = "method" if in_class else "function"
            module.symbols[qual] = Symbol(
                path=path,
                qual=qual,
                kind=kind,
                line=_start_line(node),
                end_line=node.end_lineno,
                source=_own_source(node, lines),
                node=node,
            )
            add_defs(node.body, f"{qual}.", isinstance(node, ast.ClassDef))

    add_defs(tree.body, "", False)

    def add_top_level(body: Iterable[ast.stmt]) -> None:
        for stmt in body:
            _collect_imports(stmt, path, module.imports, module.star_imports)
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                wrapped = _registered_task_class(stmt.value)
                for target in targets:
                    if isinstance(target, ast.Name) and not target.id.startswith("__"):
                        # ``Send = app.register_task(Send())`` keeps the class findable.
                        if target.id == wrapped:
                            continue
                        module.symbols[target.id] = Symbol(
                            path=path,
                            qual=target.id,
                            kind="const",
                            line=stmt.lineno,
                            end_line=stmt.end_lineno,
                            source="\n".join(lines[stmt.lineno - 1 : stmt.end_lineno]),
                            wraps=wrapped,
                        )
            elif not isinstance(stmt, DEF_NODES):
                for name in ("body", "orelse", "finalbody"):
                    add_top_level(getattr(stmt, name, []))
                for handler in getattr(stmt, "handlers", []):
                    add_top_level(handler.body)

    add_top_level(tree.body)
    return module


def _source_roots(paths: Iterable[str]) -> set[str]:
    roots = {""}
    for path in paths:
        pure = PurePosixPath(path)
        if pure.name in ROOT_MARKERS:
            parent = "" if str(pure.parent) == "." else str(pure.parent)
            roots.add(parent)
            roots.add(f"{parent}/src" if parent else "src")
    return roots


class Repo:
    """One version of a repo. ``marker_paths`` adds non-Python root markers."""

    def __init__(
        self,
        paths: Iterable[str],
        read: Callable[[str], str | None],
        marker_paths: Iterable[str] = (),
    ) -> None:
        self.paths = set(paths)
        self.read = read
        self.roots = _source_roots([*self.paths, *marker_paths])
        self._modules: dict[str, Module | None] = {}
        self._edges: dict[str, list[Edge]] = {}

    def module(self, path: str) -> Module | None:
        if path not in self._modules:
            text = self.read(path) if path in self.paths else None
            self._modules[path] = None if text is None else parse_module(path, text)
        return self._modules[path]

    def symbol(self, path: str, qual: str) -> Symbol | None:
        module = self.module(path)
        return module.symbols.get(qual) if module else None

    def _module_path(self, parts: list[str], importer: str) -> str | None:
        if parts[0] in sys.stdlib_module_names:
            return None
        ancestors = PurePosixPath(importer).parents
        roots = {*self.roots, *("" if str(p) == "." else str(p) for p in ancestors)}
        relative = "/".join(parts)
        # Longest root first, so the most specific package wins.
        for root in sorted(roots, key=len, reverse=True):
            base = f"{root}/{relative}" if root else relative
            for candidate in (f"{base}.py", f"{base}/__init__.py"):
                if candidate in self.paths:
                    return candidate
        return None

    def resolve_dotted(
        self, parts: list[str], importer: str, seen: set | None = None
    ) -> Symbol | None:
        seen = set() if seen is None else seen
        key = (importer, tuple(parts))
        if not parts or key in seen:
            return None
        seen.add(key)
        for size in range(len(parts), 0, -1):
            path = self._module_path(parts[:size], importer)
            if path:
                rest = parts[size:]
                return self.lookup(path, rest, seen) if rest else None
        return None

    def lookup(
        self, path: str, parts: list[str], seen: set | None = None
    ) -> Symbol | None:
        """Find ``parts`` inside a module, following re-exports."""
        seen = set() if seen is None else seen
        module = self.module(path)
        if module is None or not parts:
            return None
        first, *rest = parts
        symbol = module.symbols.get(first)
        if symbol:
            return self.member_chain(symbol, rest, seen) if rest else symbol
        target = module.imports.get(first)
        if target:
            return self.resolve_dotted([*target, *rest], path, seen)
        for star in module.star_imports:
            found = self.resolve_dotted([*star, *parts], path, seen)
            if found:
                return found
        return None

    def member_chain(
        self, symbol: Symbol | None, attrs: list[str], seen: set | None = None
    ) -> Symbol | None:
        for attr in attrs:
            if symbol is None or symbol.kind != "class":
                return None
            symbol = self.class_member(symbol, attr, seen)
        return symbol

    def class_bases(self, cls: Symbol, seen: set | None = None) -> list[Symbol]:
        bases = []
        for base in cls.node.bases:
            parts = _attr_chain(base)
            found = self.lookup(cls.path, parts, seen) if parts else None
            if found and found.kind == "class" and found.id != cls.id:
                bases.append(found)
        return bases

    def class_member(
        self, cls: Symbol, attr: str, seen: set | None = None
    ) -> Symbol | None:
        own = self.symbol(cls.path, f"{cls.qual}.{attr}")
        if own:
            return own
        seen = set() if seen is None else seen
        key = ("member", cls.id, attr)
        if key in seen:
            return None
        seen.add(key)
        for base in self.class_bases(cls, seen):
            found = self.class_member(base, attr, seen)
            if found:
                return found
        return None

    def edges(self, symbol: Symbol) -> list[Edge]:
        if symbol.id not in self._edges:
            self._edges[symbol.id] = (
                _FunctionEdges(self, symbol).run()
                if symbol.kind in ("function", "method")
                else self._class_edges(symbol)
                if symbol.kind == "class"
                else []
            )
        return self._edges[symbol.id]

    def _class_edges(self, cls: Symbol) -> list[Edge]:
        edges = []
        for name in ("__init__", "__post_init__"):
            member = self.symbol(cls.path, f"{cls.qual}.{name}")
            if member:
                edges.append(Edge(member, "call", member.line))
        return edges


def _attr_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return parts[::-1]


class _FunctionEdges:
    """Finds what one function or method calls or references."""

    def __init__(self, repo: Repo, symbol: Symbol) -> None:
        self.repo = repo
        self.symbol = symbol
        self.imports: dict[str, list[str]] = {}
        self.local_names: set[str] = set()
        self.types: dict[str, Symbol] = {}
        self.found: dict[str, Edge] = {}
        self.owner = self._owning_class()

    def _owning_class(self) -> Symbol | None:
        parts = self.symbol.qual.split(".")
        for size in range(len(parts) - 1, 0, -1):
            parent = self.repo.symbol(self.symbol.path, ".".join(parts[:size]))
            if parent is not None and parent.kind == "class":
                return parent
        return None

    def _inherit_enclosing_scope(self) -> None:
        """A nested function sees the variables of the function around it."""
        parent_qual = self.symbol.qual.rpartition(".")[0]
        parent = self.repo.symbol(self.symbol.path, parent_qual) if parent_qual else None
        if parent is None or parent.kind not in ("function", "method"):
            return
        enclosing = _FunctionEdges(self.repo, parent)
        enclosing.run()
        self.imports.update(enclosing.imports)
        self.local_names.update(enclosing.local_names)
        self.types.update(enclosing.types)

    def run(self) -> list[Edge]:
        node = self.symbol.node
        self._inherit_enclosing_scope()
        for arg in _all_args(node.args):
            self.local_names.add(arg.arg)
            annotated = self._annotation_class(arg.annotation, self.symbol.path)
            if annotated:
                self.types[arg.arg] = annotated
        for stmt in _own_nodes(node):
            _collect_imports(stmt, self.symbol.path, self.imports)
        for child in node.body:
            self._visit(child)
        return sorted(self.found.values(), key=lambda edge: edge.line)

    def _add(self, target: Symbol | None, kind: str, line: int) -> None:
        if target is None or target.id == self.symbol.id:
            return
        current = self.found.get(target.id)
        # A call outranks a mere reference to the same target.
        if current is None or (current.kind != "call" and kind == "call"):
            self.found[target.id] = Edge(target, kind, line)

    def _visit(self, node: ast.AST) -> None:
        if isinstance(node, DEF_NODES):
            return
        if isinstance(node, ast.Assign):
            self._visit(node.value)
            self._learn_assign(node.targets, node.value)
            for target in node.targets:
                self._visit(target)
            return
        if isinstance(node, ast.AnnAssign):
            if node.value:
                self._visit(node.value)
            if isinstance(node.target, ast.Name):
                self.local_names.add(node.target.id)
                annotated = self._annotation_class(node.annotation, self.symbol.path)
                if annotated:
                    self.types[node.target.id] = annotated
            return
        if isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            self._visit(node.context_expr)
            self._learn_assign([node.optional_vars], node.context_expr)
            return
        if isinstance(node, ast.Call):
            self._visit_call(node)
            return
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(
            node.ctx, ast.Load
        ):
            self._visit_read(node)
            if isinstance(node, ast.Attribute):
                self._visit(node.value)
            return
        for child in ast.iter_child_nodes(node):
            self._visit(child)

    def _learn_assign(self, targets: list[ast.expr], value: ast.expr) -> None:
        for target in targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name):
                    self.local_names.add(name.id)
                    self.types.pop(name.id, None)
            if isinstance(target, ast.Name):
                inferred = self._type_of(value)
                if inferred:
                    self.types[target.id] = inferred

    def _started_task(self, func: ast.AST) -> Symbol | None:
        """The code a Celery call runs later: a function, or a task class's ``run``."""
        if not isinstance(func, ast.Attribute) or func.attr not in TASK_START_METHODS:
            return None
        target = self._resolve(func.value)
        if target is not None and target.wraps is not None:
            target = self.repo.lookup(target.path, [target.wraps])
        if target is None:
            return None
        if target.kind == "class":
            return self.repo.class_member(target, "run") or target
        return target if target.kind in ("function", "method") else None

    def _visit_call(self, call: ast.Call) -> None:
        task = self._started_task(call.func)
        if task is not None:
            self._add(task, "task", call.lineno)
        else:
            self._add(self._resolve(call.func), "call", call.lineno)
            named_class = self._directly_named_class(call.func)
            if named_class is not None:
                self._add(named_class, "call", call.lineno)
        if isinstance(call.func, ast.Attribute):
            self._visit(call.func.value)
        elif not isinstance(call.func, ast.Name):
            self._visit(call.func)
        for arg in [*call.args, *[kw.value for kw in call.keywords]]:
            if isinstance(arg, (ast.Name, ast.Attribute)):
                target = self._resolve(arg)
                if target is not None and target.kind in ("function", "method"):
                    self._add(target, "ref", arg.lineno)
                    continue
            self._visit(arg)

    def _directly_named_class(self, func: ast.AST) -> Symbol | None:
        """``Foo`` in ``Foo.method()``, unless the method is defined on Foo itself."""
        if not isinstance(func, ast.Attribute):
            return None
        if not isinstance(func.value, (ast.Name, ast.Attribute)):
            return None
        chain = _attr_chain(func.value)
        if chain is None or chain[0] in ("self", "cls") or chain[0] in self.types:
            return None
        owner = self._resolve(func.value)
        if owner is None or owner.kind != "class":
            return None
        own_member = self.repo.symbol(owner.path, f"{owner.qual}.{func.attr}")
        return None if own_member else owner

    def _visit_read(self, node: ast.Name | ast.Attribute) -> None:
        target = self._resolve(node)
        if target is None:
            return
        if target.kind == "const":
            self._add(target, "const", node.lineno)
        elif _is_property(target):
            self._add(target, "call", node.lineno)

    def _lookup_name(self, name: str) -> Symbol | None:
        repo, path = self.repo, self.symbol.path
        # Inner defs of the enclosing functions are visible by bare name.
        parts = self.symbol.qual.split(".")
        for size in range(len(parts), 0, -1):
            scope = ".".join(parts[:size])
            scope_symbol = repo.symbol(path, scope)
            if scope_symbol is None or scope_symbol.kind == "class":
                continue
            inner = repo.symbol(path, f"{scope}.{name}")
            if inner:
                return inner
        if name in self.local_names:
            return None
        if name in self.imports:
            return repo.resolve_dotted(self.imports[name], path)
        return repo.lookup(path, [name])

    def _resolve(self, expr: ast.AST) -> Symbol | None:
        if isinstance(expr, ast.Name):
            return self._lookup_name(expr.id)
        if not isinstance(expr, ast.Attribute):
            return None
        owner = self._type_of(expr.value)
        if owner is not None:
            return self.repo.class_member(owner, expr.attr)
        chain = _attr_chain(expr)
        if chain is None or chain[0] in self.local_names:
            return None
        if chain[0] in self.imports:
            return self.repo.resolve_dotted(
                [*self.imports[chain[0]], *chain[1:]], self.symbol.path
            )
        return self.repo.lookup(self.symbol.path, chain)

    def _type_of(self, expr: ast.AST) -> Symbol | None:
        if isinstance(expr, ast.Name):
            if expr.id in ("self", "cls") and self.owner is not None:
                return self.owner
            if expr.id in self.types:
                return self.types[expr.id]
            if expr.id in self.local_names:
                return None
            target = self._lookup_name(expr.id)
            return target if target is not None and target.kind == "class" else None
        if isinstance(expr, ast.Attribute):
            target = self._resolve(expr)
            return target if target is not None and target.kind == "class" else None
        if isinstance(expr, ast.Call):
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id == "super"
                and self.owner is not None
            ):
                bases = self.repo.class_bases(self.owner)
                return bases[0] if bases else None
            callee = self._resolve(expr.func)
            if callee is None:
                return None
            if callee.kind == "class":
                return callee
            if callee.kind in ("function", "method"):
                return self._annotation_class(callee.node.returns, callee.path)
        return None

    def _annotation_class(self, annotation: ast.AST | None, path: str) -> Symbol | None:
        """The class named by ``Foo``, ``Foo | None``, ``Optional[Foo]`` or "Foo"."""
        if annotation is None:
            return None
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                annotation = ast.parse(annotation.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
            for side in (annotation.left, annotation.right):
                found = self._annotation_class(side, path)
                if found:
                    return found
            return None
        if isinstance(annotation, ast.Subscript):
            chain = _attr_chain(annotation.value)
            if chain and chain[-1] == "Optional":
                return self._annotation_class(annotation.slice, path)
            return None
        chain = _attr_chain(annotation)
        if not chain or chain == ["None"]:
            return None
        if path == self.symbol.path and chain[0] in self.imports:
            found = self.repo.resolve_dotted(
                [*self.imports[chain[0]], *chain[1:]], path
            )
        else:
            found = self.repo.lookup(path, chain)
        return found if found is not None and found.kind == "class" else None


def _is_property(symbol: Symbol) -> bool:
    if symbol.kind != "method":
        return False
    for decorator in symbol.node.decorator_list:
        chain = _attr_chain(decorator)
        if chain and chain[-1] in ("property", "cached_property"):
            return True
    return False


def _all_args(args: ast.arguments) -> list[ast.arg]:
    extras = [a for a in (args.vararg, args.kwarg) if a is not None]
    return [*args.posonlyargs, *args.args, *args.kwonlyargs, *extras]


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    stack = list(function.body)
    while stack:
        node = stack.pop()
        if isinstance(node, DEF_NODES):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))

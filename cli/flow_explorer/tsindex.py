"""Symbols, imports and calls for TypeScript and JavaScript.

The real TypeScript compiler reads each file, in ts_parser.mjs. This side resolves what
it found: imports, tsconfig paths, workspace packages, barrels and class members. There
is no type checking, so a method called on a variable holding an instance is not found.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from flow_explorer.pyindex import Edge, Symbol
from flow_explorer.sources import FlowError

TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_RESOLVE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs")
_PARSER_SCRIPT = Path(__file__).with_name("ts_parser.mjs")
_JSONC_NOISE = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def is_ts_path(path: str) -> bool:
    return path.endswith(TS_SUFFIXES) and not path.endswith((".d.ts", ".d.mts", ".d.cts"))


@dataclass
class TsSymbol(Symbol):
    uses: list[dict] = field(default_factory=list)
    bases: list[list[str]] = field(default_factory=list)


@dataclass
class TsModule:
    path: str
    symbols: dict[str, TsSymbol]
    imports: dict[str, dict]
    exports: dict[str, dict]
    stars: list[str]


class TsParser:
    """One Node process for the whole run, started only when a TypeScript file is read."""

    def __init__(self) -> None:
        self._process: subprocess.Popen | None = None

    def _start(self) -> subprocess.Popen:
        node = os.environ.get("FLOW_NODE") or shutil.which("node")
        if not node:
            raise FlowError("Reading TypeScript needs node, and it was not found.")
        self._process = subprocess.Popen(
            [node, str(_PARSER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        atexit.register(self._process.kill)
        return self._process

    def parse(self, path: str, text: str) -> dict:
        process = self._process or self._start()
        try:
            process.stdin.write(json.dumps({"path": path, "text": text}) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
        except OSError as error:
            raise FlowError(f"The TypeScript parser stopped: {error}") from error
        if not line:
            detail = process.stderr.read().strip().splitlines()
            raise FlowError(
                "The TypeScript parser stopped: " + (detail[0] if detail else "no output")
            )
        return json.loads(line)


def _read_jsonc(text: str | None) -> dict:
    if not text:
        return {}
    stripped = _JSONC_NOISE.sub(lambda match: match[1] or "", text)
    try:
        value = json.loads(_TRAILING_COMMA.sub(r"\1", stripped))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _match_pattern(pattern: str, value: str) -> str | None:
    """What ``*`` stands for when value matches pattern, or "" for an exact match."""
    if "*" not in pattern:
        return "" if pattern == value else None
    prefix, suffix = pattern.split("*", 1)
    if value.startswith(prefix) and value.endswith(suffix) and len(value) >= len(prefix) + len(suffix):
        return value[len(prefix) : len(value) - len(suffix)]
    return None


def _normal(path: PurePosixPath | str) -> str:
    parts: list[str] = []
    for part in PurePosixPath(path).parts:
        if part == "..":
            if parts:
                parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts)


class ModuleResolver:
    """Finds the file an import points at, as tsconfig and package.json describe it."""

    def __init__(
        self, paths: set[str], markers: Iterable[str], read_config: Callable[[str], str | None]
    ) -> None:
        self.paths = paths
        self.read_config = read_config
        marker_set = set(markers)
        self.tsconfigs = {p for p in marker_set if PurePosixPath(p).name == "tsconfig.json"}
        self.packages: dict[str, tuple[str, dict]] = {}
        for marker in marker_set:
            if PurePosixPath(marker).name != "package.json" or "node_modules" in marker:
                continue
            package = _read_jsonc(read_config(marker))
            if isinstance(package.get("name"), str):
                self.packages[package["name"]] = (str(PurePosixPath(marker).parent), package)
        self._tsconfig_paths: dict[str, list[tuple[str, list[str]]]] = {}
        self._cache: dict[tuple[str, str], str | None] = {}

    def _file_at(self, base: str) -> str | None:
        base = _normal(base)
        if base in self.paths:
            return base
        stem = re.sub(r"\.(js|jsx|mjs|cjs)$", "", base)
        for root in dict.fromkeys((base, stem)):
            for suffix in _RESOLVE_SUFFIXES:
                if f"{root}{suffix}" in self.paths:
                    return f"{root}{suffix}"
            for suffix in _RESOLVE_SUFFIXES:
                if f"{root}/index{suffix}" in self.paths:
                    return f"{root}/index{suffix}"
        return None

    def _paths_of(self, tsconfig: str, seen: frozenset = frozenset()) -> list[tuple[str, list[str]]]:
        """Path aliases of a tsconfig, following ``extends`` that stay in the repo."""
        if tsconfig in self._tsconfig_paths:
            return self._tsconfig_paths[tsconfig]
        config = _read_jsonc(self.read_config(tsconfig))
        folder = PurePosixPath(tsconfig).parent
        options = config.get("compilerOptions") or {}
        base_url = options.get("baseUrl", ".")
        found: list[tuple[str, list[str]]] = []
        for pattern, targets in (options.get("paths") or {}).items():
            resolved = [_normal(folder / base_url / target) for target in targets]
            found.append((pattern, resolved))
        if "baseUrl" in options:
            found.append(("*", [_normal(folder / base_url / "*")]))
        extends = config.get("extends")
        if isinstance(extends, str) and extends.startswith(".") and tsconfig not in seen:
            parent = _normal(folder / extends)
            parent = parent if parent.endswith(".json") else f"{parent}.json"
            found.extend(self._paths_of(parent, seen | {tsconfig}))
        self._tsconfig_paths[tsconfig] = found
        return found

    def _nearest_tsconfig(self, importer: str) -> str | None:
        for folder in PurePosixPath(importer).parents:
            candidate = "tsconfig.json" if str(folder) == "." else f"{folder}/tsconfig.json"
            if candidate in self.tsconfigs:
                return candidate
        return None

    def _through_exports(self, folder: str, package: dict, subpath: str) -> str | None:
        exports = package.get("exports")
        if isinstance(exports, str):
            exports = {".": exports}
        if isinstance(exports, dict):
            if not any(key.startswith(".") for key in exports):
                exports = {".": exports}
            matches = []
            for pattern, target in exports.items():
                star = _match_pattern(pattern, subpath)
                if star is not None:
                    matches.append((len(pattern), star, target))
            for _, star, target in sorted(matches, key=lambda match: -match[0]):
                while isinstance(target, dict):
                    target = next(
                        (target[key] for key in ("types", "import", "default", "require") if key in target),
                        None,
                    )
                if isinstance(target, str):
                    found = self._file_at(f"{folder}/{target.replace('*', star)}")
                    if found:
                        return found
            return None
        if subpath == ".":
            for entry in (package.get("main"), "src/index", "index"):
                if entry and (found := self._file_at(f"{folder}/{entry}")):
                    return found
            return None
        relative = subpath.removeprefix("./")
        return self._file_at(f"{folder}/{relative}") or self._file_at(f"{folder}/src/{relative}")

    def _workspace_package(self, spec: str) -> str | None:
        candidates = [name for name in self.packages if spec == name or spec.startswith(f"{name}/")]
        if not candidates:
            return None
        name = max(candidates, key=len)
        folder, package = self.packages[name]
        return self._through_exports(folder, package, "." + spec[len(name) :])

    def resolve(self, spec: str, importer: str) -> str | None:
        key = (spec, importer if spec.startswith(".") else str(PurePosixPath(importer).parent))
        if key in self._cache:
            return self._cache[key]
        found: str | None = None
        if spec.startswith("."):
            found = self._file_at(str(PurePosixPath(importer).parent / spec))
        else:
            tsconfig = self._nearest_tsconfig(importer)
            for pattern, targets in self._paths_of(tsconfig) if tsconfig else []:
                star = _match_pattern(pattern, spec)
                if star is None:
                    continue
                for target in targets:
                    found = self._file_at(target.replace("*", star))
                    if found:
                        break
                if found:
                    break
            found = found or self._workspace_package(spec)
        self._cache[key] = found
        return found


class TsRepo:
    """One version of a repo's TypeScript, with the same shape as pyindex.Repo."""

    def __init__(
        self,
        paths: Iterable[str],
        read: Callable[[str], str | None],
        markers: Iterable[str],
        read_config: Callable[[str], str | None],
        parser: TsParser,
    ) -> None:
        self.paths = set(paths)
        self.read = read
        self.parser = parser
        self.resolver = ModuleResolver(self.paths, markers, read_config)
        self._modules: dict[str, TsModule | None] = {}
        self._edges: dict[str, list[Edge]] = {}

    def module(self, path: str) -> TsModule | None:
        if path in self._modules:
            return self._modules[path]
        text = self.read(path) if path in self.paths else None
        module = None
        if text is not None:
            parsed = self.parser.parse(path, text)
            if "error" not in parsed:
                symbols = {
                    entry["qual"]: TsSymbol(
                        path=path,
                        qual=entry["qual"],
                        kind=entry["kind"],
                        line=entry["line"],
                        end_line=entry["end_line"],
                        source=entry["source"],
                        uses=entry["uses"],
                        bases=entry.get("bases", []),
                    )
                    for entry in parsed["symbols"]
                }
                module = TsModule(
                    path, symbols, parsed["imports"], parsed["exports"], parsed["stars"]
                )
        self._modules[path] = module
        return module

    def symbol(self, path: str, qual: str) -> TsSymbol | None:
        module = self.module(path)
        return module.symbols.get(qual) if module else None

    def lookup_export(
        self, path: str | None, name: str, seen: set | None = None
    ) -> TsSymbol | None:
        """What a module offers under ``name``, following re-exports and barrels."""
        seen = set() if seen is None else seen
        module = self.module(path) if path else None
        if module is None or (path, name) in seen:
            return None
        seen.add((path, name))
        entry = module.exports.get(name)
        if entry is not None:
            if "local" in entry:
                return self._local_or_imported(module, entry["local"], seen)
            if entry["name"] != "*":
                target = self.resolver.resolve(entry["module"], path)
                return self.lookup_export(target, entry["name"], seen)
            return None
        if name in module.symbols:
            return module.symbols[name]
        if name == "default":
            return None
        for star in module.stars:
            found = self.lookup_export(self.resolver.resolve(star, path), name, seen)
            if found:
                return found
        return None

    def _local_or_imported(self, module: TsModule, name: str, seen: set) -> TsSymbol | None:
        if name in module.symbols:
            return module.symbols[name]
        imported = module.imports.get(name)
        if imported is None or imported["name"] == "*":
            return None
        target = self.resolver.resolve(imported["module"], module.path)
        return self.lookup_export(target, imported["name"], seen)

    def class_bases(self, cls: TsSymbol) -> list[TsSymbol]:
        module = self.module(cls.path)
        bases = []
        for chain in cls.bases:
            found = self._resolve_chain(module, chain, cls) if module else None
            if found is not None and found.kind == "class" and found.id != cls.id:
                bases.append(found)
        return bases

    def class_member(self, cls: TsSymbol, name: str, seen: set | None = None) -> TsSymbol | None:
        seen = set() if seen is None else seen
        if cls.id in seen:
            return None
        seen.add(cls.id)
        own = self.symbol(cls.path, f"{cls.qual}.{name}")
        if own:
            return own
        for base in self.class_bases(cls):
            found = self.class_member(base, name, seen)
            if found:
                return found
        return None

    def _member(self, symbol: TsSymbol | None, attrs: list[str]) -> TsSymbol | None:
        for attr in attrs:
            if symbol is None:
                return None
            if symbol.kind == "class":
                symbol = self.class_member(symbol, attr)
            else:
                symbol = self.symbol(symbol.path, f"{symbol.qual}.{attr}")
        return symbol

    def _resolve_chain(
        self, module: TsModule, chain: list[str], scope: TsSymbol
    ) -> TsSymbol | None:
        first, rest = chain[0], chain[1:]
        if first == "this":
            parts = scope.qual.split(".")
            for size in range(len(parts) - 1, 0, -1):
                owner = module.symbols.get(".".join(parts[:size]))
                if owner is not None and owner.kind in ("class", "const"):
                    return self._member(owner, rest)
            return None
        parts = scope.qual.split(".")
        for size in range(len(parts), 0, -1):
            inner = module.symbols.get(f"{'.'.join(parts[:size])}.{first}")
            if inner is not None:
                return self._member(inner, rest)
        if first in module.symbols:
            return self._member(module.symbols[first], rest)
        imported = module.imports.get(first)
        if imported is None:
            return None
        target = self.resolver.resolve(imported["module"], module.path)
        if imported["name"] == "*":
            if not rest:
                return None
            return self._member(self.lookup_export(target, rest[0]), rest[1:])
        return self._member(self.lookup_export(target, imported["name"]), rest)

    def edges(self, symbol: TsSymbol) -> list[Edge]:
        if symbol.id in self._edges:
            return self._edges[symbol.id]
        module = self.module(symbol.path)
        found: dict[str, Edge] = {}
        if symbol.kind == "class":
            constructor = self.symbol(symbol.path, f"{symbol.qual}.constructor")
            if constructor:
                found[constructor.id] = Edge(constructor, "call", constructor.line)
        for use in symbol.uses if module else []:
            if "import" in use:
                resolved = self.resolver.resolve(use["import"], symbol.path)
                target = self.lookup_export(resolved, "default")
            else:
                target = self._resolve_chain(module, use["chain"], symbol)
            if target is None or target.id == symbol.id:
                continue
            kind = use["kind"]
            if target.kind == "const" and kind != "call":
                kind = "const"
            elif kind == "read":
                continue
            current = found.get(target.id)
            if current is None or (current.kind != "call" and kind == "call"):
                found[target.id] = Edge(target, kind, use["line"])
        edges = sorted(found.values(), key=lambda edge: edge.line)
        self._edges[symbol.id] = edges
        return edges


class Repos:
    """Python and TypeScript behind one interface, chosen by file extension."""

    def __init__(
        self,
        python,
        typescript: TsRepo,
    ) -> None:
        self.python = python
        self.typescript = typescript
        self.paths = python.paths | typescript.paths

    def _for(self, path: str):
        return self.typescript if is_ts_path(path) else self.python

    def read(self, path: str) -> str | None:
        return self._for(path).read(path)

    def module(self, path: str):
        return self._for(path).module(path)

    def symbol(self, path: str, qual: str):
        return self._for(path).symbol(path, qual)

    def edges(self, symbol) -> list[Edge]:
        return self._for(symbol.path).edges(symbol)

    def class_bases(self, cls) -> list:
        return self._for(cls.path).class_bases(cls)

from __future__ import annotations


__copyright__ = "Copyright (C) 2025 University of Illinois Board of Trustees"

__license__ = """
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import PurePosixPath
from textwrap import indent
from typing import TYPE_CHECKING, cast, final

from django.core.exceptions import ObjectDoesNotExist
from pydantic_monty import NOT_HANDLED, FunctionSnapshot, MontyComplete

from course.repo import get_repo_blob


if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic_monty import ExternalReturnValue, MontySession

    from course.repo import Repo, RevisionID_ish


_MAX_MODULES = 32
_MAX_SOURCE_BYTES = 512 * 1024
_RESERVED = sys.stdlib_module_names | {
    "__main__", "_typeshed", "annotationlib", "relate_rules", "ty_extensions",
}


@dataclass(frozen=True)
class _Module:
    path: str
    source: str
    tree: ast.Module

    @property
    def is_package(self) -> bool:
        return self.path.endswith("/__init__.py")

    def check_only_source(self) -> str:
        # Ty checks the body under TYPE_CHECKING, but Monty does not execute it
        # in this pass. Omit the annotations future import from this copy:
        # Monty's checker has no __future__ stub and already checks postponed
        # annotations. The runtime and the exported stub still get the original.
        lines = self.source.encode().splitlines(keepends=True)
        for stmt in reversed(self.tree.body):
            if (isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__"
                    and [name.name for name in stmt.names] == ["annotations"]):
                assert stmt.end_lineno is not None and stmt.end_col_offset is not None
                first, last = stmt.lineno - 1, stmt.end_lineno - 1
                prefix = lines[first][:stmt.col_offset]
                suffix = lines[last][stmt.end_col_offset:]
                lines[first:last + 1] = [
                    prefix + b"pass" + suffix, *([b"\n"] * (last - first)),
                ]
        body = b"".join(lines).decode()
        return ("from typing import TYPE_CHECKING as _relate_type_checking\n"
                f"if _relate_type_checking:\n{indent(body, '    ')}\n    pass\n")


@final
class RuleImports:
    """The Python source graph used by one rule, scoped to its content revision."""

    def __init__(self, repo: Repo, commit_sha: RevisionID_ish,
                 tree: ast.Module, location: str) -> None:
        self._repo = repo
        self._commit_sha = commit_sha
        self._modules: dict[str, _Module] = {}
        self._files: dict[str, str] = {}
        self._missing: set[str] = set()
        self._size = 0
        self._scan(tree, location)

    def _scan(self, tree: ast.Module, location: str) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self._load(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    raise ValueError(
                        f"{location}:{node.lineno}: "
                        "use absolute imports in Monty modules")
                if node.module is not None:
                    module = self._load(node.module)
                    if module is not None and module.is_package:
                        # `from package import name` can also refer to a submodule.
                        for alias in node.names:
                            if alias.name != "*":
                                self._load(f"{node.module}.{alias.name}")

    def _load(self, name: str) -> _Module | None:
        root, _, _ = name.partition(".")
        if root in _RESERVED or name in self._missing:
            return None
        if name in self._modules:
            return self._modules[name]
        parent, _, _ = name.rpartition(".")
        if parent:
            package = self._load(parent)
            if package is None or not package.is_package:
                return None
            # Package initialization may have found this submodule already.
            if name in self._modules:
                return self._modules[name]

        stem = name.replace(".", "/")
        for path in (f"{stem}/__init__.py", f"{stem}.py"):
            try:
                blob = get_repo_blob(self._repo, path, self._commit_sha)
            except ObjectDoesNotExist:
                continue
            data = blob.data
            self._size += len(data)
            if len(self._modules) >= _MAX_MODULES or self._size > _MAX_SOURCE_BYTES:
                raise ValueError(
                    "Monty rule imports exceed the module or source size limit")
            source = data.decode("utf-8")
            tree = ast.parse(source, filename=path)
            module = self._modules[name] = _Module(path, source, tree)
            self._files[f"/{path}"] = source
            self._scan(tree, path)
            return module
        self._missing.add(name)
        return None

    def type_check_sources(self) -> list[tuple[str, str]]:
        return [(module.path, module.check_only_source())
                for module in self._modules.values()]

    def _request_all_stubs(self, source: str) -> str:
        # Monty asks for stubs only for roots imported at module scope in this
        # feed. Request transitive and function-local imports without loading them.
        roots = {name.partition(".")[0] for name in self._modules} | {"relate_rules"}
        imports = "\n".join(f"    import {name}" for name in sorted(roots))
        return f"{source}\n\nif False:\n{imports}\n"

    def feed(
                self,
                session: MontySession,
                source: str,
                *,
                api_stub: str,
                print_callback: Callable[[str, str], None],
                inputs: dict[str, object] | None = None,
                skip_type_check: bool = False,
            ) -> object:
        if not self._modules:
            return session.feed_run(
                source, inputs=inputs, skip_type_check=skip_type_check,
                print_callback=print_callback,
            )

        importing = False

        def read_module(
                    *, name: str, args: tuple[object, ...], **_kwargs: object,
                ) -> object:
            if importing and name == "Path.read_text" and len(args) == 1:
                (path,) = args
                if isinstance(path, PurePosixPath) and str(path) in self._files:
                    return self._files[str(path)]
            return NOT_HANDLED

        if not skip_type_check:
            source = self._request_all_stubs(source)
        snapshot = session.feed_start(
            source, inputs=inputs, os=read_module, cwd="/",
            skip_type_check=skip_type_check, print_callback=print_callback,
        )
        while not isinstance(snapshot, MontyComplete):
            if isinstance(snapshot, FunctionSnapshot) and snapshot.is_os_function:
                if snapshot.function_name == "import_stubs":
                    asked = set(cast("list[str]", snapshot.args[0]))
                    stubs = {
                        name: module.source for name, module in self._modules.items()
                        if name.split(".")[0] in asked
                    }
                    if "relate_rules" in asked:
                        stubs["relate_rules"] = api_stub
                    answer: ExternalReturnValue = {"return_value": stubs}
                    snapshot = snapshot.resume(answer)
                    continue
                importing = snapshot.function_name == "import"
            try:
                snapshot = snapshot.resume_auto()
            finally:
                importing = False
        return snapshot.output

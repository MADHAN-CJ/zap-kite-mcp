"""What a script may use on an address that runs market analysis only.

The sandbox is what keeps scripts away from the server, the network and other users. These rules
are about purpose: a script has to use the market library, may load only modules that calculate or
format, and is refused before it runs when it reaches for anything else.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterator

ALLOWED_MODULES = (
    "bisect", "calendar", "cmath", "collections", "contextlib", "copy", "csv", "dataclasses",
    "datetime", "decimal", "enum", "fractions", "functools", "heapq", "io", "itertools", "json",
    "math", "numbers", "operator", "pprint", "random", "re", "sqlite3", "statistics", "string",
    "textwrap", "time", "traceback", "typing", "warnings", "zoneinfo",
)  # fmt: skip
_REFUSED_NAMES = frozenset((
    "__import__", "__builtins__", "__loader__", "__spec__", "breakpoint", "compile", "eval",
    "exec", "globals", "input", "locals", "open", "vars",
))  # fmt: skip
# Modules that an allowed one has loaded are also within reach as its attributes.
_REFUSED_ATTRIBUTES = frozenset((
    "builtins", "ctypes", "importlib", "os", "pathlib", "posix", "shutil", "socket",
    "subprocess", "sys",
))  # fmt: skip
_USUAL_DUNDERS = frozenset(("__class__", "__doc__", "__init__", "__name__", "__post_init__"))


def refusal(code: str, library: str, libraries: Collection[str]) -> str | None:
    """Why `code` may not run, or None. `library` is the one of the chosen data source and
    `libraries` all of them; using another source's library fails with its own explanation."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None  # It cannot run either way, and Python's own message is the useful one.
    except (ValueError, RecursionError, MemoryError):
        return "The script was not run: it could not be read."
    loaded: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        for module, bound in _imports(node):
            if module in libraries:
                loaded.add(module)
                names.update(bound)
            elif module not in ALLOWED_MODULES and module != "__future__":
                return _not_allowed(f"the module `{module or '.'}`", library)
        if isinstance(node, ast.Name) and node.id in _REFUSED_NAMES:
            return _not_allowed(f"`{node.id}`", library)
        if isinstance(node, ast.Attribute) and (
            node.attr in _REFUSED_ATTRIBUTES
            or (node.attr.startswith("__") and node.attr not in _USUAL_DUNDERS)
        ):
            return _not_allowed(f"`.{node.attr}`", library)
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    if not loaded or not ("*" in names or names & used):
        return (
            "The script was not run: this tool is for market analysis, so a script has to get its "
            f"data from the `{library}` library. get_data_source_guide shows how."
        )
    return None


def _imports(node: ast.AST) -> Iterator[tuple[str, set[str]]]:
    """The top-level modules a statement loads, each with the names it gives the script."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            top = alias.name.split(".")[0]
            yield top, {alias.asname or top}
    elif isinstance(node, ast.ImportFrom):
        top = "" if node.level else (node.module or "").split(".")[0]
        yield top, {alias.asname or alias.name for alias in node.names}


def _not_allowed(what: str, library: str) -> str:
    return (
        f"The script was not run: it uses {what}, which is not available here. Get data from "
        f"`{library}`; for calculating and formatting these modules are available: "
        f"{', '.join(ALLOWED_MODULES)}. To stop a script early use `raise SystemExit`."
    )

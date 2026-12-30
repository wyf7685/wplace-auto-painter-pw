"""Discover translation enums in parsed application modules and exercise their key methods."""

import ast
import inspect
from collections.abc import Iterator
from importlib import import_module
from pathlib import PurePosixPath

from app.i18n import TranslatableEnum


def is_key_method(name: str) -> bool:
    return name == "tr_key" or name.endswith("_tr_key")


def _method_names(domain: type[TranslatableEnum]) -> Iterator[str]:
    # Enum's class-level dir() omits methods. Inspect descriptors before binding them.
    seen: set[str] = set()
    for base in domain.__mro__:
        for name, method in vars(base).items():
            if not is_key_method(name) or name in seen:
                continue
            seen.add(name)
            origin = f"{domain.__module__}.{domain.__qualname__}.{name}"
            if not inspect.isfunction(method) or inspect.iscoroutinefunction(method):
                raise TypeError(f"{origin} must be a synchronous instance method")
            params = tuple(inspect.signature(method).parameters.values())
            if len(params) != 1 or params[0].kind not in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            ):
                raise TypeError(f"{origin} must take only self")
            yield name


def enum_keys(domain: type[TranslatableEnum]) -> Iterator[tuple[str, str, str]]:
    """Enumerate declared keys, not just methods reachable from current call sites."""
    for name in _method_names(domain):
        for member in domain:
            origin = f"{domain.__module__}.{domain.__qualname__}.{member.name}.{name}()"
            try:
                key = getattr(member, name)()
            except Exception as exc:
                exc.add_note(f"While collecting {origin}")
                raise
            if key is None and name != "tr_key":
                continue
            if not isinstance(key, str) or not key.strip():
                raise TypeError(f"{origin} must return a nonempty translation key")
            yield key, name, origin


def discover_enums(path: str, tree: ast.Module, bases: set[str]) -> Iterator[type[TranslatableEnum]]:
    """Import only modules declaring a direct, top-level TranslatableEnum subclass."""
    if not bases:
        return
    module = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or not any(ast.unparse(base) in bases for base in node.bases):
            continue
        if node not in tree.body:
            raise TypeError(f"{path}:{node.lineno}: {node.name} must be a top-level enum")
        try:
            if module is None:
                parts = PurePosixPath(path).with_suffix("").parts
                module = import_module(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
            domain = getattr(module, node.name)
        except (ImportError, AttributeError) as exc:
            exc.add_note(f"While loading {node.name} at {path}:{node.lineno}")
            raise
        if not isinstance(domain, type) or not issubclass(domain, TranslatableEnum):
            raise TypeError(f"{path}:{node.lineno}: {node.name} is not a TranslatableEnum")
        if not domain.__members__:
            raise TypeError(f"{path}:{node.lineno}: {node.name} must declare enum members")
        yield domain

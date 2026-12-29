"""Check static translation references and discover enum keys in the same source pass."""

import ast
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from string import Formatter

from tests.utils.i18n_enums import discover_enums, enum_keys


def placeholders(template: str) -> set[str]:
    fields: set[str] = set()
    for _, name, spec, conversion in Formatter().parse(template):
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion is not None:
            raise ValueError(f"Expected a simple named placeholder in {template!r}")
        fields.add(name)
    return fields


def application_sources() -> Iterator[tuple[str, str]]:
    root = Path(__file__).resolve().parents[2]
    for path in sorted((root / "app").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "i18n" in source or path.name == "i18n.py":
            yield path.relative_to(root).as_posix(), source


def _import_source(path: str, node: ast.ImportFrom) -> str | None:
    if not node.level:
        return node.module
    # For both modules and __init__.py, one dot denotes the containing directory.
    package = ".".join(Path(path).parts[: -node.level])
    if not package:
        return None
    return f"{package}.{node.module}" if node.module else package


def _imports(path: str, tree: ast.Module) -> tuple[dict[str, str], set[str]]:
    names: dict[str, str] = {}
    bases: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "app.i18n")
        elif isinstance(node, ast.ImportFrom):
            source = _import_source(path, node)
            if source == "app":
                modules.update(alias.asname or alias.name for alias in node.names if alias.name == "i18n")
            elif source == "app.i18n":
                for alias in node.names:
                    if alias.name == "TranslatableEnum":
                        bases.add(alias.asname or alias.name)
                    elif alias.name in {"tr", "tr_lazy", "lang"}:
                        names[alias.asname or alias.name] = alias.name
    for module in modules:
        bases.add(f"{module}.TranslatableEnum")
        for name in ("tr", "tr_lazy", "lang"):
            names[f"{module}.{name}"] = name
    for name in [name for name, kind in names.items() if kind == "lang"]:
        del names[name]
        for method in ("translate", "lazy_translate", "has_translation"):
            names[f"{name}.{method}"] = method
    return names, bases


type _Bindings = dict[str, tuple[ast.expr, ...]]


def _branches(expr: ast.expr, bindings: _Bindings) -> Iterator[ast.expr]:
    if isinstance(expr, ast.Name) and expr.id in bindings:
        yield from bindings[expr.id]
    elif isinstance(expr, ast.IfExp):
        yield from _branches(expr.body, bindings)
        yield from _branches(expr.orelse, bindings)
    elif isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        for value in expr.values:
            for item in _branches(value, bindings):
                if value is expr.values[-1] or not (isinstance(item, ast.Constant) and item.value is None):
                    yield item
    else:
        yield expr


def _key_argument(call: ast.Call) -> ast.expr | None:
    if call.args:
        return call.args[0]
    return next((kw.value for kw in call.keywords if kw.arg == "key"), None)


def _guarded_calls(node: ast.If | ast.IfExp, names: Mapping[str, str]) -> Iterator[ast.Call]:
    if not isinstance(node.test, ast.Call) or names.get(ast.unparse(node.test.func)) != "has_translation":
        return
    probe = _key_argument(node.test)
    if not isinstance(probe, ast.Constant):
        return
    for body in node.body if isinstance(node, ast.If) else [node.body]:
        for child in ast.walk(body):
            if (
                isinstance(child, ast.Call)
                and isinstance(arg := _key_argument(child), ast.Constant)
                and arg.value == probe.value
            ):
                yield child


def _target_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
        return node.id
    if isinstance(node, ast.MatchAs | ast.MatchStar | ast.ExceptHandler):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def _invalidate(bindings: _Bindings, nodes: Iterable[ast.AST]) -> None:
    if not bindings:
        return
    for root in nodes:
        for node in ast.walk(root):
            if name := _target_name(node):
                bindings.pop(name, None)


def _merge_bindings(bindings: _Bindings, paths: list[_Bindings]) -> None:
    # Only names known on every incoming path have a finite set of alternatives.
    bindings.clear()
    if paths:
        for name in paths[0]:
            if all(name in path for path in paths):
                bindings[name] = tuple(dict.fromkeys(item for path in paths for item in path[name]))


def _scoped_nodes(tree: ast.AST, bindings: _Bindings, indirect: bool) -> Iterator[tuple[ast.AST, _Bindings]]:
    # Bind expressions at assignment time, so reassigning the source cannot change an alias.
    if isinstance(tree, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
        bindings = bindings.copy()
    if isinstance(tree, ast.arg):
        bindings.pop(tree.arg, None)
        if indirect and isinstance(tree.annotation, ast.Name) and tree.annotation.id == "LiteralString":
            bindings[tree.arg] = ()  # Covered by the module's indirect label inventory.
    if name := _target_name(tree):
        bindings.pop(name, None)
    yield tree, bindings
    if isinstance(tree, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp):
        # The element appears first in the AST but sees the loop targets, not the outer aliases.
        local = bindings.copy()
        for generator in tree.generators:
            yield from _scoped_nodes(generator.iter, local, indirect)
            yield from _scoped_nodes(generator.target, local, indirect)
            for condition in generator.ifs:
                yield from _scoped_nodes(condition, local, indirect)
        for element in ast.iter_child_nodes(tree):
            if isinstance(element, ast.expr):
                yield from _scoped_nodes(element, local, indirect)
        return
    if isinstance(tree, ast.If):
        yield from _scoped_nodes(tree.test, bindings, indirect)
        left, right = bindings.copy(), bindings.copy()
        for statement in tree.body:
            yield from _scoped_nodes(statement, left, indirect)
        for statement in tree.orelse:
            yield from _scoped_nodes(statement, right, indirect)
        if isinstance(tree.body[-1], ast.Return | ast.Raise):
            bindings.clear()
            bindings.update(right)
            # An optional secondary key is commonly checked before rendering.
            match tree.test:
                case ast.Compare(left=ast.Name(id=name), ops=[ast.Is()], comparators=[ast.Constant(value=None)]):
                    if name in bindings:
                        bindings[name] = tuple(
                            item
                            for item in bindings[name]
                            if not (isinstance(item, ast.Constant) and item.value is None)
                        ) or (tree.test.left,)
        else:
            _merge_bindings(bindings, [left, right])
        return
    if isinstance(tree, ast.Match):
        yield from _scoped_nodes(tree.subject, bindings, indirect)
        paths: list[_Bindings] = []
        for case in tree.cases:
            local = bindings.copy()
            yield from _scoped_nodes(case, local, indirect)
            if not isinstance(case.body[-1], ast.Return | ast.Raise):
                paths.append(local)
            if case.guard is not None:
                # A failed guard can leave captures bound for the next case.
                _invalidate(bindings, (case.pattern, case.guard))
            elif isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
                break
        else:
            paths.append(bindings.copy())
        _merge_bindings(bindings, paths)
        return
    if isinstance(tree, ast.Try | ast.TryStar):
        # A handler can observe any prefix of the try block, not its final assignments.
        interrupted = bindings.copy()
        _invalidate(interrupted, tree.body)
        success = bindings.copy()
        for statement in tree.body:
            yield from _scoped_nodes(statement, success, indirect)
        paths = []
        if not isinstance((tree.orelse or tree.body)[-1], ast.Return | ast.Raise):
            paths.append(success)
        for handler in tree.handlers:
            local = interrupted.copy()
            yield from _scoped_nodes(handler, local, indirect)
            if handler.name:
                local.pop(handler.name, None)
            if not isinstance(handler.body[-1], ast.Return | ast.Raise):
                paths.append(local)
            if isinstance(tree, ast.TryStar):
                _invalidate(interrupted, (handler,))
        for statement in tree.orelse:
            yield from _scoped_nodes(statement, success, indirect)
        _merge_bindings(bindings, paths)
        if tree.finalbody:
            # Finally also runs on unhandled exceptions. Only its own writes supersede normal exits.
            if not isinstance(tree, ast.TryStar):
                _invalidate(interrupted, tree.handlers)
            _invalidate(interrupted, tree.orelse)
            for statement in tree.finalbody:
                yield from _scoped_nodes(statement, interrupted, indirect)
            _invalidate(bindings, tree.finalbody)
            bindings.update(interrupted)
        return
    if isinstance(tree, ast.Assign | ast.AnnAssign) and tree.value is not None:
        values = tuple(dict.fromkeys(_branches(tree.value, bindings)))
        yield from _scoped_nodes(tree.value, bindings, indirect)
        targets = tree.targets if isinstance(tree, ast.Assign) else [tree.target]
        for target in targets:
            yield from _scoped_nodes(target, bindings, indirect)
            if isinstance(target, ast.Name):
                bindings[target.id] = values
        return
    if isinstance(tree, ast.For | ast.AsyncFor | ast.While):
        # A loop may run zero times; don't let the last visited path determine later bindings.
        local = bindings.copy()
        for child in ast.iter_child_nodes(tree):
            yield from _scoped_nodes(child, local, indirect)
            if indirect and isinstance(tree, ast.For) and child is tree.target:
                for target in ast.walk(child):
                    if isinstance(target, ast.Name) and isinstance(target.ctx, ast.Store):
                        local[target.id] = ()
        for name in tuple(bindings):
            if local.get(name) != bindings[name]:
                del bindings[name]
        return
    for child in ast.iter_child_nodes(tree):
        yield from _scoped_nodes(child, bindings, indirect)


def _declared_key(expr: ast.expr, methods: set[str], *, field_spec: bool, indirect: bool) -> bool:
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        if expr.func.attr in methods and not expr.args and not expr.keywords:
            return True
        if field_spec and ast.unparse(expr.func) == "self.text_key":
            return True
        if indirect and ast.unparse(expr.func) == "_UPGRADE_KEYS.get":
            return True
    return field_spec and isinstance(expr, ast.Subscript) and ast.unparse(expr.value) == "self.choice_labels"


def _scan(
    path: str,
    tree: ast.Module,
    names: Mapping[str, str],
    methods: set[str],
    translations: Mapping[str, str],
    indirect_prefix: str | None,
    used: set[str],
) -> Iterator[str]:
    # Only opted-in label tables and widget helpers may register keys outside translation calls.
    indirect: dict[ast.Constant, str] = {}
    direct: set[ast.Constant] = set()
    guarded: set[ast.Call] = set()
    field_spec = path == "app/gui/config/fields/spec.py"
    for node, bindings in _scoped_nodes(tree, {}, indirect_prefix is not None):
        if isinstance(node, ast.If | ast.IfExp):
            guarded.update(_guarded_calls(node, names))
        if isinstance(node, ast.Call) and (kind := names.get(ast.unparse(node.func))):
            expr = _key_argument(node)
            location = f"{path}:{node.lineno}"
            if expr is None:
                yield f"{location}: unresolved {ast.unparse(node)}"
                continue
            supplied = {kw.arg for kw in node.keywords if kw.arg is not None and kw.arg != "key"}
            for literal in _branches(expr, bindings):
                if _declared_key(literal, methods, field_spec=field_spec, indirect=indirect_prefix is not None):
                    continue
                if not isinstance(literal, ast.Constant) or not isinstance(literal.value, str):
                    yield f"{location}: unresolved {ast.unparse(literal)}"
                    continue
                direct.add(literal)
                key = literal.value
                used.add(key)
                if kind == "has_translation":
                    continue
                if key not in translations:
                    if node not in guarded:
                        yield f"{location}: missing {key}"
                elif missing := placeholders(translations[key]) - supplied:
                    reason = (
                        "unverified **kwargs for"
                        if any(kw.arg is None for kw in node.keywords)
                        else "missing arguments"
                    )
                    yield f"{location}: {key} {reason} {sorted(missing)}"
        elif indirect_prefix and isinstance(node, ast.Call | ast.Tuple | ast.List | ast.Dict | ast.IfExp):
            for item in ast.iter_child_nodes(node):
                # Class keywords such as tr_prefix declare namespaces, not translated labels.
                if isinstance(item, ast.keyword):
                    item = item.value
                if (
                    isinstance(item, ast.Constant)
                    and isinstance(item.value, str)
                    and item.value.startswith(indirect_prefix)
                    and all(part.isidentifier() for part in item.value.split("."))
                ):
                    indirect[item] = item.value
    for literal, key in indirect.items():
        if literal not in direct:
            used.add(key)
            if key not in translations:
                yield f"{path}:{literal.lineno}: missing {key}"


def check_coverage(
    sources: Iterable[tuple[str, str]],
    translations: Mapping[str, str],
    *,
    required: set[str],
    optional: set[str],
    enum_arguments: Mapping[str, set[str]] | None = None,
    indirect_prefix: Mapping[str, str] | None = None,
) -> list[str]:
    used = required | optional
    contracts = enum_arguments or {}
    unmatched = set(contracts)
    methods: set[str] = set()
    consumers: list[tuple[str, ast.Module, dict[str, str]]] = []
    errors = [f"Missing {key}" for key in sorted(required - translations.keys())]
    for path, source in sources:
        tree = ast.parse(source, filename=path)
        names, bases = _imports(path, tree)
        if path == "app/i18n.py":
            bases.add("TranslatableEnum")
        if names:
            consumers.append((path, tree, names))
        for domain in discover_enums(path, tree, bases):
            for key, method, origin in enum_keys(domain):
                methods.add(method)
                used.add(key)
                unmatched.discard(key)
                if key not in translations:
                    errors.append(f"Missing {key}: {origin}")
                    continue
                expected = contracts.get(key, set())
                actual = placeholders(translations[key])
                if actual != expected:
                    errors.append(f"{origin}: {key} expected {sorted(expected)}, got {sorted(actual)}")
    for path, tree, names in consumers:
        prefix = indirect_prefix.get(path) if indirect_prefix else None
        errors.extend(_scan(path, tree, names, methods, translations, prefix, used))
    errors.extend(f"Unknown enum key contract: {key}" for key in sorted(unmatched))
    errors.extend(f"Unused {key}" for key in sorted(translations.keys() - used))
    return errors

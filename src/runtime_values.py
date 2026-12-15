"""Narrow syntactic evidence for runtime credential bindings. Never evaluate source."""

import ast
import re
from collections.abc import Iterator

CREDENTIAL_NAME = r"(?:[\w-]*[_-])?(?:password|passwd|token|secret|api[_-]?key|private[_-]?key|client[_-]?secret|authorization|credential|auth)"
CREDENTIAL_KEY = re.compile(CREDENTIAL_NAME, re.IGNORECASE)
_GENERATOR = re.compile(r"secrets\.token_(?:hex|urlsafe|bytes)")
_SELECTOR = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,63}")
_SCOPE = re.compile(r"[a-z]+(?::[a-z]+)+")


def _reference(node: ast.expr) -> bool:
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name)


def _source(node: ast.expr) -> bool:
    if _reference(node):
        return True
    match node:
        case ast.Subscript(value=base, slice=key) if (
            _reference(base) and ast.unparse(base) == "os.environ"
        ):
            pass
        case ast.Call(func=func, args=[key, *rest], keywords=[]) if _reference(
            func
        ) and ast.unparse(func) in {"os.getenv", "os.environ.get"}:
            if rest and not (
                len(rest) == 1
                and isinstance(rest[0], ast.Constant)
                and rest[0].value in (None, "")
            ):
                return False
        case ast.Call(func=func, args=args, keywords=[]) if _reference(
            func
        ) and _GENERATOR.fullmatch(ast.unparse(func)):
            return not args or (
                len(args) == 1
                and isinstance(args[0], ast.Constant)
                and type(args[0].value) is int
                and 16 <= args[0].value <= 128
            )
        case _:
            return False
    return (
        isinstance(key, ast.Constant)
        and isinstance(key.value, str)
        and bool(_SELECTOR.fullmatch(key.value))
    )


def _settings(node: ast.Call) -> bool:
    if node.args or not node.keywords:
        return False
    for item in node.keywords:
        value = item.value
        if item.arg in {"issuer_url", "resource_server_url"}:
            match value:
                case ast.Call(
                    func=ast.Name(id="AnyHttpUrl"), args=[inner], keywords=[]
                ):
                    value = inner
            if not (
                _reference(value)
                or isinstance(value, ast.Constant)
                and value.value is None
            ):
                return False
        elif item.arg == "required_scopes" and isinstance(value, ast.List):
            if not all(
                isinstance(s, ast.Constant)
                and isinstance(s.value, str)
                and _SCOPE.fullmatch(s.value)
                for s in value.elts
            ):
                return False
        else:
            return False
    return True


def runtime_binding(name: str, value: ast.expr | None) -> bool:
    if value is None or _source(value):
        return True
    match value:
        case ast.Constant(value=None):
            return True
        case ast.Call(
            func=ast.Name(id="field"),
            args=[],
            keywords=[ast.keyword(arg="repr", value=ast.Constant(value=False))],
        ):
            return True
        case ast.IfExp(test=test, body=body, orelse=ast.Constant(value=None)) if (
            _reference(test)
        ):
            return runtime_binding(name, body)
        case ast.Call(func=ast.Name(id="AuthSettings")) if name.lower() == "auth":
            return _settings(value)
        case ast.Dict(keys=[ast.Constant(value="Authorization")], values=[header]) if (
            name.lower() == "auth"
        ):
            return runtime_binding("Authorization", header)
        case ast.JoinedStr(
            values=[
                ast.Constant(value="Bearer "),
                ast.FormattedValue(value=source, conversion=-1, format_spec=None),
            ]
        ):
            return name.lower() == "authorization" and _source(source)
        case _:
            return False


def bindings(
    node: ast.AST,
) -> Iterator[tuple[ast.expr | ast.arg | ast.keyword, str, ast.expr | None]]:
    """Yield binding locations (UTF-8 byte columns), names and complete expressions."""
    pairs: list[tuple[ast.expr | ast.arg | ast.keyword, str, ast.expr | None]] = []
    match node:
        case ast.Assign(targets=targets, value=value):
            pairs.extend(
                (key, key.id if isinstance(key, ast.Name) else key.attr, value)
                for key in targets
                if isinstance(key, (ast.Name, ast.Attribute))
            )
            for target in targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and isinstance(target.slice.value, str)
                ):
                    pairs.append((target.slice, target.slice.value, value))
        case ast.AnnAssign(target=ast.Name(id=name) as key, value=value):
            pairs.append((key, name, value))
        case ast.Dict(keys=keys, values=values):
            pairs.extend(
                (key, key.value, value)
                for key, value in zip(keys, values)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            )
        case ast.keyword(arg=str(name), value=value):
            pairs.append((node, name, value))
        case ast.arguments(
            posonlyargs=posonly,
            args=args,
            defaults=defaults,
            kwonlyargs=kwonly,
            kw_defaults=kwdefaults,
        ):
            positional = posonly + args
            positional_defaults = [None] * (len(positional) - len(defaults)) + defaults
            pairs.extend(
                (key, key.arg, value)
                for key, value in zip(
                    positional + kwonly, positional_defaults + kwdefaults
                )
            )
    yield from pairs


class Provenance:
    """Follow unique, straight-line definitions in the same scope, at most eight hops."""

    def __init__(self, tree: ast.Module) -> None:
        self.scopes: dict[ast.AST, ast.AST] = {}
        self.definitions: dict[tuple[ast.AST, str], ast.expr | ast.arg | None] = {}
        direct: set[ast.AST] = set(tree.body)
        pending: list[tuple[ast.AST, ast.AST, ast.AST]] = [(tree, tree, tree)]
        while pending:
            node, parent, scope = pending.pop()
            self.scopes[node] = scope
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                scope = node
                if not isinstance(node, ast.Lambda):
                    direct.update(node.body)
            if isinstance(node, ast.Name) and isinstance(
                node.ctx, (ast.Store, ast.Del)
            ):
                value = None
                if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent in direct:
                    value = parent.value
                self._record(scope, node.id, value)
            elif isinstance(node, ast.arguments):
                for arg, name, default in bindings(node):
                    # Required parameters are runtime inputs, never inferred from their names.
                    self._record(
                        scope,
                        name,
                        arg
                        if isinstance(arg, ast.arg) and default is None
                        else default,
                    )
            elif isinstance(node, ast.alias):
                self._record(scope, node.asname or node.name.split(".")[0], None)
            pending.extend((child, node, scope) for child in ast.iter_child_nodes(node))

    def _record(
        self, scope: ast.AST, name: str, value: ast.expr | ast.arg | None
    ) -> None:
        key = scope, name
        self.definitions[key] = None if key in self.definitions else value

    def origin(self, value: ast.expr | None) -> str:
        """Classify the source of a syntactically recognised credential expression."""
        for _ in range(8):
            match value:
                case ast.Dict(values=[child]) | ast.IfExp(body=child):
                    value = child
                case ast.JoinedStr(values=[_, ast.FormattedValue(value=child)]):
                    value = child
                case ast.Attribute():
                    return "unknown"
                case ast.Name(id=name):
                    definition = self.definitions.get((self.scopes[value], name))
                    if definition is None:
                        return "unknown"
                    if isinstance(definition, ast.arg):
                        return "runtime"
                    if (definition.lineno, definition.col_offset) >= (
                        value.lineno,
                        value.col_offset,
                    ):
                        return "unknown"
                    if isinstance(definition, ast.Constant) and isinstance(
                        definition.value, (bytes, str)
                    ):
                        return "literal"
                    if not _source(definition):
                        return "unknown"
                    value = definition
                case _:
                    return "runtime"
        return "unknown"


def _credential_output(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    sink = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
    if sink not in {
        "print",
        "write",
        "debug",
        "info",
        "warning",
        "error",
        "critical",
        "exception",
        "log",
    }:
        return False
    for child in ast.walk(node):
        match child:
            case (
                ast.Name(id=name)
                | ast.Attribute(attr=name)
                | ast.keyword(arg=str(name))
                | ast.Constant(value=str(name))
            ):
                if CREDENTIAL_KEY.fullmatch(name):
                    return True
    return False


def python_keys(source: str) -> Iterator[tuple[int, int, int, bool]]:
    """Only discount the binding key. Keep all values, comments and other keys visible."""
    tree = ast.parse(source)
    if any(_credential_output(node) for node in ast.walk(tree)):
        return
    origins = Provenance(tree)
    lines = source.split("\n")
    for node in ast.walk(tree):
        # Numeric keyword syntax is distinct from the same text inside a literal.
        if (
            isinstance(node, ast.keyword)
            and node.arg
            and isinstance(node.value, ast.Constant)
            and type(node.value.value) is int
            and 0 <= node.value.value <= 99999
            and re.fullmatch(r"[a-z]{2,10}(?:_[a-z]{2,10}){2,}", node.arg)
        ):
            start = len(
                lines[node.lineno - 1].encode()[: node.col_offset].decode()
            ) + len(node.arg)
            if lines[node.lineno - 1].startswith("=", start):
                yield node.lineno - 1, start, 1, False
        for key, name, value in bindings(node):
            if not CREDENTIAL_KEY.fullmatch(name) or not runtime_binding(name, value):
                continue
            if origins.origin(value) != "runtime":
                continue
            annotation = getattr(key, "annotation", None)
            if isinstance(node, ast.AnnAssign):
                annotation = node.annotation
            if annotation is not None and not _reference(annotation):
                continue
            if isinstance(key, ast.Attribute):
                # The target may itself contain calls or subscripts.
                if not _reference(key):
                    continue
                line, column = key.end_lineno, key.end_col_offset
                if line is None or column is None:
                    continue
                column -= len(name.encode())
            else:
                line, column = key.lineno, key.col_offset
            start = len(lines[line - 1].encode()[:column].decode())
            if isinstance(key, ast.Constant):
                start += 1
            if lines[line - 1].startswith(name, start):
                yield line - 1, start, len(name), True

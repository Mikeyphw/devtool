"""Lower a deliberately small Python source profile to inert, bounded IR.

No source is executed by CPython. The measured guest host interprets the IR;
imports are resolved at execution time from the reviewed virtual module table.
This is not a general Python implementation or a CPython sandbox.
"""
from __future__ import annotations

import ast
import json
import re

IDENT = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,63}\Z')
MAX_SOURCE = 65536
MAX_NODES = 20000


class SourceRefusal(ValueError):
    pass


def require(ok, reason='PYTHON_SYNTAX_UNSUPPORTED'):
    if not ok:
        raise SourceRefusal(reason)


def ident(value):
    require(type(value) is str and IDENT.fullmatch(value) and '__' not in value,
            'PYTHON_IDENTIFIER_REFUSED')
    return value


def module_name(value):
    require(type(value) is str and 0 < len(value) <= 128 and len(value.split('.')) <= 8,
            'PYTHON_IMPORT_NAME_REFUSED')
    return '.'.join(ident(part) for part in value.split('.'))


class Lower:
    def __init__(self):
        self.nodes = 0

    def lower(self, node, depth=0):
        self.nodes += 1
        require(self.nodes <= MAX_NODES and depth <= 48, 'PYTHON_AST_LIMIT')
        def x(child):
            return self.lower(child, depth + 1)
        def xs(children):
            return [x(child) for child in children]
        t = type(node)
        if t is ast.Module:
            return ['block', xs(node.body)]
        if t is ast.Constant:
            v = node.value
            if v is None or type(v) is bool:
                return ['literal', v]
            if type(v) is int:
                require(-(1 << 63) <= v < (1 << 63), 'PYTHON_INTEGER_LIMIT')
                return ['integer', str(v)]
            if type(v) is str:
                require(v.isascii() and len(v) <= MAX_SOURCE, 'PYTHON_TEXT_LIMIT')
                return ['literal', v]
            if type(v) is bytes:
                require(len(v) <= MAX_SOURCE, 'PYTHON_BYTES_LIMIT')
                return ['bytes', v.hex()]
        if t is ast.Name and type(node.ctx) is ast.Load:
            return ['name', ident(node.id)]
        if t is ast.Attribute and type(node.ctx) is ast.Load:
            return ['attribute', x(node.value), ident(node.attr)]
        if t is ast.Subscript and type(node.ctx) is ast.Load:
            return ['index', x(node.value), x(node.slice)]
        if t is ast.Tuple and type(node.ctx) is ast.Load:
            require(len(node.elts) <= 1024, 'PYTHON_TUPLE_LIMIT')
            return ['tuple', xs(node.elts)]
        if t is ast.Call and not node.keywords:
            require(len(node.args) <= 16, 'PYTHON_ARGUMENT_LIMIT')
            return ['call', x(node.func), xs(node.args)]
        if t is ast.BinOp and type(node.op) in (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod):
            return ['binary', type(node.op).__name__, x(node.left), x(node.right)]
        if t is ast.UnaryOp and type(node.op) in (ast.Not, ast.USub, ast.UAdd):
            return ['unary', type(node.op).__name__, x(node.operand)]
        if t is ast.BoolOp and type(node.op) in (ast.And, ast.Or):
            return ['boolean', type(node.op).__name__, xs(node.values)]
        if t is ast.Compare and all(type(op) in (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE) for op in node.ops):
            return ['compare', x(node.left), [type(op).__name__ for op in node.ops], xs(node.comparators)]
        if t is ast.IfExp:
            return ['choose', x(node.test), x(node.body), x(node.orelse)]
        if t is ast.Assign and len(node.targets) == 1 and type(node.targets[0]) is ast.Name:
            return ['assign', ident(node.targets[0].id), x(node.value)]
        if t is ast.Expr:
            return ['expression', x(node.value)]
        if t is ast.Return:
            return ['return', x(node.value) if node.value is not None else ['literal', None]]
        if t is ast.If:
            return ['if', x(node.test), xs(node.body), xs(node.orelse)]
        if t is ast.For and type(node.target) is ast.Name and not node.orelse:
            return ['for', ident(node.target.id), x(node.iter), xs(node.body)]
        if t is ast.While and not node.orelse:
            return ['while', x(node.test), xs(node.body)]
        if t is ast.Assert and node.msg is None:
            return ['assert', x(node.test)]
        if t is ast.Pass:
            return ['pass']
        if t is ast.Import:
            return ['import', [[module_name(a.name), ident(a.asname) if a.asname else None] for a in node.names]]
        if t is ast.ImportFrom:
            require(0 <= node.level <= 8 and (node.module is not None or node.level > 0),
                    'PYTHON_IMPORT_NAME_REFUSED')
            return ['from', module_name(node.module) if node.module else '', node.level,
                    [[ident(a.name), ident(a.asname or a.name)] for a in node.names]]
        if t is ast.FunctionDef:
            args = node.args
            require(not (node.decorator_list or node.returns or getattr(node, 'type_params', ()) or
                         args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults or
                         any(a.annotation for a in args.args)), 'PYTHON_FUNCTION_SIGNATURE_UNSUPPORTED')
            names = [ident(a.arg) for a in args.args]
            require(len(names) <= 16 and len(set(names)) == len(names), 'PYTHON_ARGUMENT_LIMIT')
            # Function scope is statically local for any bound name, including
            # conditional assignments and imports. No closures/nested functions.
            local = set(names)
            todo = list(node.body)
            while todo:
                stmt = todo.pop()
                require(type(stmt) is not ast.FunctionDef, 'PYTHON_NESTED_FUNCTION_REFUSED')
                if type(stmt) is ast.Assign and len(stmt.targets) == 1 and type(stmt.targets[0]) is ast.Name:
                    local.add(ident(stmt.targets[0].id))
                if type(stmt) is ast.For and type(stmt.target) is ast.Name:
                    local.add(ident(stmt.target.id))
                if type(stmt) in (ast.Import, ast.ImportFrom):
                    local.update(ident(a.asname or a.name.split('.')[0]) for a in stmt.names)
                if type(stmt) in (ast.If, ast.For, ast.While):
                    todo.extend(stmt.body); todo.extend(stmt.orelse)
                require(len(local) <= 256, 'PYTHON_LOCAL_LIMIT')
            return ['function', ident(node.name), names, sorted(local), xs(node.body)]
        raise SourceRefusal('PYTHON_SYNTAX_UNSUPPORTED:' + t.__name__)


def lower(source):
    require(type(source) is bytes and 0 < len(source) <= MAX_SOURCE, 'PYTHON_SOURCE_LIMIT')
    try:
        text = source.decode('ascii')
        # Compile checks Python's actual syntax/context (e.g. return outside a
        # function). Only AST output is retained; no code object is executed.
        tree = compile(text, '<closed-python>', 'exec', ast.PyCF_ONLY_AST, dont_inherit=True)
        # AST-only compilation does not reject all contextual syntax errors.
        # Validate the lowered subset with the compiler; discard bytecode.
        result = Lower().lower(tree)
        compile(tree, '<closed-python>', 'exec', dont_inherit=True)
        return result
    except (SyntaxError, UnicodeError, RecursionError, ValueError) as exc:
        if isinstance(exc, SourceRefusal):
            raise
        raise SourceRefusal('PYTHON_SOURCE_INVALID') from exc


def import_model(mapping):
    """Explicit module-to-slot aliases for reviewed generated/external sources."""
    require(type(mapping) is dict and len(mapping) <= 128, 'PYTHON_IMPORT_MAP_SCHEMA')
    for name, spec in mapping.items():
        module_name(name)
        require(name.split('.')[0] not in ('devtool', 'importlib'), 'PYTHON_RESERVED_MODULE')
        require(type(spec) is dict and set(spec) == {'slot', 'package'} and
                type(spec['package']) is bool and type(spec['slot']) is str and
                re.fullmatch(r'[A-Za-z0-9_./-]{1,128}', spec['slot']) and
                all(p and p not in ('.', '..') for p in spec['slot'].split('/')),
                'PYTHON_IMPORT_MAP_SCHEMA')
    return mapping


def programs(source, slots, mapping=None):
    """Preparse reviewed source; defer invalid unused modules until imported."""
    entry = lower(source)
    modules = {}
    total = len(json.dumps(entry, ensure_ascii=True, separators=(',', ':')))

    def add(name, path, package):
        nonlocal total
        require(name.split('.')[0] not in ('devtool', 'importlib'), 'PYTHON_RESERVED_MODULE')
        require(name not in modules, 'PYTHON_MODULE_NAMESPACE_CONFLICT')
        require(path in slots, 'PYTHON_IMPORT_SLOT_UNDECLARED')
        metadata = {'package': package, 'slot': path}
        try:
            modules[name] = {**metadata, 'ir': lower(slots[path])}
        except SourceRefusal as exc:
            modules[name] = {**metadata, 'refusal': str(exc)}
        total += len(json.dumps(modules[name], ensure_ascii=True, separators=(',', ':')))
        require(total <= 2 * 1024 * 1024, 'PYTHON_PROGRAM_LIMIT')

    for path in sorted(slots):
        if not path.startswith('source/python/') or not path.endswith('.py'):
            continue
        parts = path[len('source/python/'):-3].split('/')
        package = parts[-1] == '__init__'
        if package:
            parts.pop()
        if not parts or any(not IDENT.fullmatch(p) or '__' in p for p in parts):
            continue  # ordinary data, not an importable module name
        add(module_name('.'.join(parts)), path, package)
    if mapping is not None:
        for name, spec in sorted(import_model(mapping).items()):
            add(name, spec['slot'], spec['package'])
    return {'entry': entry, 'modules': modules}

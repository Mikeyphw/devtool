# Closed Python source qualification (`python-closed-source-v1`)

This is an opt-in, bounded Python **source subset**, not general CPython, a
virtualenv, a pytest replacement, or an arbitrary untrusted-code sandbox. The
reviewed local controller parses Python into inert IR without executing guest
bytecode. The measured Node guest interprets the IR with explicit capabilities.
Native pytest/OCI workloads retain their fresh-only rules. Local guest evidence
is not CI24, hosted qualification or release authority.

Set the existing deterministic gate review's `abi` to
`python-closed-source-v1`, `module` to a committed Python entry path or a direct
producer output specification, and pin a current `runtime` from
`qualification_deterministic_runtime.measure_backend`. The entry must define
`qualify()` without arguments and return an integer status from 0 to 255. An
assertion failure returns status 1; other capability, syntax or resource
refusals do not grant a passing receipt.

Example entry (the source projection must include `python/` and `data`):

```python
from importlib import import_module
from devtool import read_text, emit


def qualify():
    plugin = import_module(read_text("virtual/selector"))
    emit(plugin.transform(read_text("source/data")))
    return 0
```

`source/python/plugins/__init__.py` and `source/python/plugins/alpha.py` are
importable as `plugins` and `plugins.alpha` respectively. All parent packages
must have reviewed `__init__.py` files. Runtime selection and module caching,
ordinary imports, aliased imports, `from` imports, and relative package imports
are supported in this subset. `importlib.import_module` is a virtual capability,
not the standard library's actual import system. There is no sys.path, namespace
package, extension-module, host standard-library or installed-package fallback.
The entry module is not itself automatically importable. Unused unsupported
module sources are refused if selected; their exact bytes still participate in
the input identity, conservatively invalidating a gate if changed.

For reviewed generated or external modules, the optional Python-only review
field `python_imports` maps names to exact input slots:

```json
{"built": {"slot": "prerequisite/build/output", "package": false}}
```

This example requires a direct reviewed prerequisite `build`. External aliases
can bind `external/<name>` and virtual aliases can bind `virtual/<name>`;
explicit mappings may also bind other exact source slots. A missing slot,
ambiguous name, reserved module override or invalid path is refused. Parent
package modules require `package: true` (or a projected `__init__.py`). The
input roster, source bytes, module-to-slot map, lowered IR, actual prerequisite
receipt and producer origin, runtime and review are all bound to the existing
qualification identity. No static import scan is used to grant retention.

Supported syntax: ASCII source/text, bytes, signed 64-bit integers, booleans,
None, immutable tuples, positional functions (no closures/defaults/decorators),
assignments, conditionals, `for` over supported sequences/ranges, `while`,
returns, assertions, ordinary and relative imports, calls, indexing, selected
arithmetic/comparison/boolean operations. Unsupported combinations refuse;
this is not a claim of full Python semantic compatibility. Virtual `devtool`
provides `read_bytes`, `read_text`, `emit`, `clock_ns`, `entropy_u32`; the small
builtin roster includes `len`, `range`, `int`, `str`, `bool`. No arbitrary
attribute reflection, file writes, host environment, network, native processes,
`eval`, `exec`, host time, or host random data. No classes, general mutable
containers, floating point, async, generators, comprehensions, exceptions,
reflection, native libraries or general package distribution support.

The profile limits individual source/value sizes, AST depth/nodes, total IR,
input count/bytes, call/import depth, namespace sizes, deterministic fuel and
output. The existing worker lifetime guard and mapped Node runtime checks are
used. The Python parser/lowerer and measured Python identity are included in the
backend review. Existing runtime reviews need remeasurement when that trusted
implementation changes. A new execution or explicit resume remains subject to
the existing graph, origin/revocation and recovery rules.

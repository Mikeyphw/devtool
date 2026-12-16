# Closed JavaScript CommonJS qualification (`javascript-closed-commonjs-v1`)

This opt-in strict JavaScript source subset interprets inert, bounded AST IR.
It does not run guest code in native Node, `vm`, `eval`, `Function`, or an
unrestricted CommonJS loader. The measured Node executable supplies its own
embedded Acorn parser (currently qualified on Node 22.16.0). The pinned
`--expose-internals` launcher flag permits only the trusted host to obtain the
embedded parser. The guest has no access to the host module loader or Node
objects. If the embedded parser is unavailable, this profile refuses rather
than resolving a parser from disk. Native Node or browser tests are not replaced
by this subset, and no arbitrary native reuse is authorized.

Set the existing deterministic gate review's `abi` to
`javascript-closed-commonjs-v1`; `module` may identify a committed entry file
or actual output of a direct reviewed producer. The entry must export a
zero-argument qualification function (as `module.exports` or its `qualify`
property), returning a safe integer status 0–255. A virtual assertion failure
returns status 1. Capability, syntax or resource errors refuse.

```js
const d = require("devtool");
module.exports = () => {
    const plugin = require("./plugins/" + d.readText("virtual/selector") + ".js");
    d.emit(plugin.transform(d.readText("source/data")));
    return 0;
};
```

`source/javascript/plugins/alpha.js` has virtual ID `plugins/alpha.js`.
Relative paths resolve against the importing module's virtual ID, without
escaping the virtual root. Exact IDs and file extensions are required; there
is no Node filesystem search, package.json, extension inference, npm or
node_modules fallback. Modules execute once within a request and use the
closed CommonJS exports/cache semantics, including partially initialized
exports when encountering a cycle. The optional `javascript_imports` review
field maps explicit module IDs to exact reviewed slots, for example:

```json
{"built": "prerequisite/build/output"}
```

A generated module requires the actual direct reviewed prerequisite output;
external and virtual source can also be bound explicitly. Missing slots,
conflicting module names, and attempts to override virtual `devtool` refuse.
A module's path resolution uses its virtual ID, not its physical slot. Every
supplied byte and the module map participates in the request identity;
selected source modules are parsed and lowered at runtime. Unselected bytes
remain part of the conservative input closure. The result binds the actual
lowered program roster, and the host/parser/launch identity is measured.

Supported subset: ASCII source/text, safe integer Number, signed 64-bit
BigInt, Boolean, null/undefined, read-only arrays, restricted mutable own-field
objects, positional functions and closures, `const`/`let` lexical scope,
assignments, strict equality, selected arithmetic/comparison/boolean
operators, conditional expressions, `if`, `while`, `for...of`, break/continue,
return, CommonJS `require` and exports. Numeric coercion, operators, property
access and values outside the supported subset refuse. No host prototypes,
reflection, `this`, classes, general floating point, arbitrary builtins,
ESM/async/Promise, native modules, timers, network, file writes or subprocesses.
Virtual `devtool` provides `readBytes`, `readText`, `emit`, `clockNs` (BigInt),
`entropyU32` and `assert`; a limited `Number`, `String`, `Boolean` roster is
provided. Read-only virtual bytes expose only length and indexed reads.

Source/IR, module/slot, output/value, scope/call/import-depth and deterministic
fuel limits are enforced. The existing measured backend, graph proof,
revocation, exact source, native epoch and durable recovery mechanisms remain
in effect. Runtime reviews must be remeasured for the new host and launch
identity. This is local reviewed deterministic evidence, not CI24 or release
admission.

"""Local Drawit integration. Provision the trusted checkout at the pinned revision."""

import ast
import difflib
import hashlib
import json
import os
import posixpath
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from . import project, runtime
from .project import unified_patch


RELEASE = "5d30b841863c9f81bb2c1016513667e85470253c"
_LIB_DIGEST = "b256caba79631bef7ca73bc5386f0731e14d0290a396b0c3d39bce6b3104873a"
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}")
_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_EVIDENCE = re.compile(r"(?:diff:[a-f0-9]{64}|review:[A-Za-z0-9][A-Za-z0-9_.-]{0,63})")
_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}")
_HASH = re.compile(r"[a-f0-9]{64}")
_TITLE = "Reviewed architecture changes"
_LIMIT = 524288
_LIB_DIRECTORIES = 64
_LIB_FILES = 42
_LIB_FILE_BYTES = 4 * 1024 * 1024
_LIB_TOTAL_BYTES = 16 * 1024 * 1024
_LIB_SECONDS = 5
_JS = (".js", ".jsx", ".ts", ".tsx", ".mjs")
_KINDS = ("Component", "Function", "Class", "Module", "Method")
_ACTIONS = {
    "load": "Load", "read": "Read", "get": "Retrieve", "fetch": "Fetch",
    "save": "Save", "write": "Write", "store": "Store", "create": "Create",
    "update": "Update", "delete": "Delete", "remove": "Remove", "parse": "Parse",
    "validate": "Validate", "check": "Check", "render": "Render", "build": "Build",
    "send": "Send", "handle": "Handle", "process": "Process", "export": "Export",
    "import": "Import", "review": "Review", "verify": "Verify", "search": "Search",
    "filter": "Filter", "format": "Format", "convert": "Convert", "run": "Run",
    "normalize": "Normalize", "clean": "Clean", "transform": "Transform",
    "encode": "Encode", "decode": "Decode", "sort": "Sort", "merge": "Merge",
    "select": "Select", "calculate": "Calculate", "compute": "Compute",
    "connect": "Connect", "dispatch": "Dispatch", "submit": "Submit",
    "resolve": "Resolve", "map": "Map", "find": "Find", "match": "Match",
}
_OPERATIONS = {
    "strip": "Trim", "trim": "Trim", "lstrip": "Trim start", "rstrip": "Trim end",
    "trimStart": "Trim start", "trimEnd": "Trim end", "casefold": "Case folding",
    "lower": "Lowercase", "toLowerCase": "Lowercase", "upper": "Uppercase",
    "toUpperCase": "Uppercase", "split": "Split", "join": "Join", "replace": "Replace",
    "startswith": "Check prefix", "endswith": "Check suffix", "append": "Append",
    "extend": "Extend", "dumps": "Serialize", "loads": "Deserialize",
    "stringify": "Serialize", "filter": "Filter", "map": "Map", "sort": "Sort",
    "sorted": "Sort", "len": "Measure length", "sum": "Sum", "round": "Round",
}
_SUBJECTS = {
    "user", "users", "account", "profile", "data", "file", "files", "request",
    "response", "report", "reports", "result", "results", "record", "records",
    "task", "tasks", "order", "orders", "item", "items", "page", "form", "list",
    "view", "table", "chart", "diagram", "document", "message", "messages", "event",
    "events", "config", "settings", "state", "cache", "session", "input", "output",
    "model", "service", "services", "client", "server", "api", "route", "panel", "button",
    "label", "labels", "text", "name", "value", "values", "key", "keys", "path",
    "url", "address", "email", "date", "time", "number", "string", "content",
}
_LABELS = set(_KINDS) | set(_ACTIONS.values()) | set(_OPERATIONS.values())
_LABELS.update(subject.title() for subject in _SUBJECTS)
_LABELS.update(f"{action} {subject}" for action in _ACTIONS.values() for subject in _SUBJECTS)
_LABELS.update({"Check membership", "Check condition", "Reject value", "Add value"})
_LABELS.update(f"Removed {label}" for label in tuple(_LABELS))
_SCRIPT = r"""
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
const lib = pathToFileURL(process.argv[1] + '/skill/scripts/lib/');
const {renderSpec} = await import(new URL('render.mjs', lib));
const {svgFromHtml} = await import(new URL('export/svg.mjs', lib));
const r = renderSpec(JSON.parse(readFileSync(0, 'utf8')));
if (!r.ok) process.exit(1);
const svg = await svgFromHtml(r.html);
if (typeof svg !== 'string' || Buffer.byteLength(svg) > 524288) process.exit(1);
process.stdout.write(svg);
"""


def enabled():
    return os.path.isabs(os.environ.get("SAARANG_DRAWIT_ROOT", ""))


def _require(condition):
    if not condition:
        raise ValueError("Invalid diagram data")


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _digest(value):
    return _sha(json.dumps(value, sort_keys=True, separators=(",", ":")))


def _path(value):
    return isinstance(value, str) and _PATH.fullmatch(value) and all(
        part and not part.startswith(".") for part in value.split("/")
    )


def _label(name, kind):
    name = name.rsplit(".", 1)[-1].strip("_")
    words = re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower().split("_")
    action = _ACTIONS.get(words[0], "")
    subject = next((word for word in words if word in _SUBJECTS), "")
    return " ".join(filter(None, (action, subject if action else subject.title()))) or kind


def _qualified(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    elif parts:
        parts.append("")
    return ".".join(reversed(parts))


def _branches(parent):
    for _, body in ast.iter_fields(parent):
        if not isinstance(body, list):
            continue
        for index, branch in enumerate(body):
            if not isinstance(branch, ast.If):
                continue
            test = branch.test
            membership = isinstance(test, ast.Compare) and any(
                isinstance(op, (ast.In, ast.NotIn)) for op in test.ops
            )
            label = "Check membership" if membership else "Check condition"
            outcomes = [("if true", branch.body[0])]
            if branch.orelse:
                outcomes.append(("if false", branch.orelse[0]))
            elif isinstance(branch.body[0], ast.Raise) and index + 1 < len(body):
                outcomes.append(("if false", body[index + 1]))
            yield label, branch.lineno, test.end_lineno, outcomes


def _python(text, flows=None, expressions=None, supplies=None):
    tree = ast.parse(text)
    declarations, imports = {}, {}
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)

    def collect(body, owner=""):
        for node in body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module = alias.name if alias.asname else alias.name.split(".")[0]
                    imports[alias.asname or module] = (module, "")
            elif isinstance(node, ast.ImportFrom):
                module = "." * node.level + (node.module or "")
                for alias in node.names:
                    if alias.name != "*":
                        imports[alias.asname or alias.name] = (module, alias.name)
            elif isinstance(node, ast.ClassDef):
                declarations[node.name] = ("Class", node.lineno, node.end_lineno, [])
                collect(node.body, node.name)
            elif isinstance(node, functions):
                name = f"{owner}.{node.name}" if owner else node.name
                calls = []
                if flows is not None:
                    flows[name] = list(_branches(node))
                stack = list(reversed(node.body))
                while stack:
                    item = stack.pop()
                    if isinstance(item, functions + (ast.ClassDef, ast.Lambda)):
                        continue
                    if flows is not None and isinstance(item, (ast.stmt, ast.ExceptHandler)):
                        flows[name].extend(_branches(item))
                    if isinstance(item, ast.Call):
                        callee = _qualified(item.func)
                        if callee:
                            line = item.func.end_lineno or item.lineno
                            calls.append((callee, line, item.lineno, item.end_lineno))
                            if expressions is not None:
                                expressions[id(calls[-1])] = item
                    stack.extend(reversed(list(ast.iter_child_nodes(item))))
                calls.sort(key=lambda call: (call[1], call[3] - call[2]))
                if supplies is not None and expressions is not None:
                    occurrences = {expressions[id(call)]: id(call) for call in calls}
                    for outer, occurrence in occurrences.items():
                        inputs = list(outer.args) + [keyword.value for keyword in outer.keywords]
                        if isinstance(outer.func, ast.Attribute):
                            inputs.append(outer.func.value)
                        supplies[occurrence] = [occurrences[item] for item in inputs if item in occurrences]
                kind = "Method" if owner else "Function"
                declarations[name] = (kind, node.lineno, node.end_lineno, calls)

    collect(tree.body)
    return declarations, imports


_JS_MASK = re.compile(
    r'''//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`''',
    re.S,
)
_JS_DECL = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(function|class|const|let)\s+([A-Za-z_$][\w$]*)\b(.*)"
)
_JS_METHOD = re.compile(
    r"^\s*(?:(?:public|private|protected|static|async|get|set)\s+)*"
    r"([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?::[^{}]+)?\s*\{"
)
_JS_CALL = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\(|<([A-Z][\w$]*)\b")
_JS_IMPORT = re.compile(r'''^\s*import\s+([^;'"\n]+?)\s+from\s+['"](\.[^'"\n]+)['"]''')
_JS_KEYWORDS = {"if", "for", "while", "switch", "catch", "function", "return", "typeof"}


def _javascript(text, supplies=None):
    clean = _JS_MASK.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), text)
    lines = clean.split("\n")
    declarations, imports = {}, {}
    for index, original in enumerate(text.split("\n")):
        match = _JS_IMPORT.match(original)
        if not match or not lines[index].lstrip().startswith("import "):
            continue
        bindings, module = match.groups()
        default, _, named = bindings.partition("{")
        default = default.strip(" ,")
        if default.startswith("* as "):
            imports[default[5:]] = (module, "")
        elif default:
            imports[default] = (module, "default")
        for binding in named.rstrip(" } ").split(","):
            name, _, alias = binding.strip().partition(" as ")
            if name:
                imports[alias or name] = (module, name)

    def declaration(index, name, kind, rest):
        depth, calls = 0, []
        parentheses = []
        nested = []
        completed = {}
        starts = {}
        offset = 0
        previous = ""
        opened = False
        arrow_body = False
        for end in range(index, min(len(lines), index + 500)):
            part = rest if end == index else lines[end]
            opened = opened or "{" in part
            depth += part.count("{") - part.count("}")
            if kind != "Class":
                openings, beginnings = {}, {}
                for match in _JS_CALL.finditer(part):
                    callee = match[1] or match[2]
                    if callee not in _JS_KEYWORDS:
                        if match[1]:
                            openings[match.end() - 1] = len(calls)
                            beginnings[match.start()] = len(calls)
                        calls.append((callee, end + 1, end + 1, end + 1))
                for position, char in enumerate(part):
                    if char.isspace():
                        continue
                    if position in beginnings:
                        index_in_calls = beginnings[position]
                        starts[index_in_calls] = offset
                        receiver = completed.get(offset - 1) if previous == "." else None
                        if receiver is not None:
                            starts[index_in_calls] = starts[receiver]
                            nested.append((receiver, index_in_calls))
                    if char in "([{":
                        parentheses.append((char, openings.get(position), offset + 1))
                    elif char in ",)]}" and parentheses:
                        opening, call_index, argument = parentheses[-1]
                        if opening == "(" and char in ",)" and call_index is not None:
                            inner = completed.get(offset)
                            if inner is not None and starts[inner] == argument:
                                nested.append((inner, call_index))
                        if char == ",":
                            parentheses[-1] = (opening, call_index, offset + 1)
                        elif opening + char in ("()", "[]", "{}"):
                            parentheses.pop()
                            if call_index is not None:
                                calls[call_index] = (*calls[call_index][:3], end + 1)
                                completed[offset + 1] = call_index
                    previous = char
                    offset += 1
            if depth <= 0 and not parentheses and part.rstrip().endswith("=>"):
                arrow_body = True
                continue
            if depth <= 0 and not parentheses and (
                opened or ";" in part or "=>" in part or (arrow_body and part.strip())
            ):
                if (arrow_body or "=>" in part) and not part.rstrip().endswith(";"):
                    if end + 1 < min(len(lines), index + 500) and lines[end + 1].lstrip().startswith((".", "?.")):
                        arrow_body = True
                        continue
                if supplies is not None:
                    for call in calls:
                        supplies[id(call)] = []
                    for inner, outer in nested:
                        supplies[id(calls[outer])].append(id(calls[inner]))
                declarations[name] = (kind, index + 1, end + 1, calls)
                return end
        return index

    index = 0
    while index < len(lines):
        match = _JS_DECL.match(lines[index])
        if not match:
            index += 1
            continue
        keyword, name, rest = match.groups()
        if keyword in ("const", "let") and "=>" not in rest:
            index += 1
            continue
        kind = "Component" if name[0].isupper() else "Function"
        if keyword == "class":
            kind = "Class"
        end = declaration(index, name, kind, rest)
        if kind == "Class":
            current = index + 1
            while current < end:
                method = _JS_METHOD.match(lines[current])
                if method and method[1] not in _JS_KEYWORDS:
                    rest = lines[current][method.end() - 1:]
                    current = declaration(current, f"{name}.{method[1]}", "Method", rest)
                current += 1
        index = end + 1
    return declarations, imports


def _module(path, module, paths):
    if path.endswith(".py"):
        level = len(module) - len(module.lstrip("."))
        base = posixpath.dirname(path) if level else ""
        for _ in range(max(0, level - 1)):
            base = posixpath.dirname(base)
        target = posixpath.join(base, module.lstrip(".").replace(".", "/")).rstrip("/")
        candidates = (target + ".py", target + "/__init__.py")
    else:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(path), module))
        candidates = [target] + [target + ext for ext in _JS] + [target + "/index" + ext for ext in _JS]
    matches = [candidate for candidate in candidates if candidate in paths]
    return matches[0] if len(matches) == 1 else None


def _opcodes(before, after):
    return difflib.SequenceMatcher(None, before.split("\n"), after.split("\n")).get_opcodes()


def _changes(source, edits, candidate):
    _require(type(source) is dict and type(edits) is dict and 0 < len(edits) <= 32)
    _require(all(_path(p) and p in source and type(source[p]) is str and type(edits[p]) is str
                 for p in edits))
    _require(sum(len(source[p]) + len(edits[p]) for p in edits) <= 300000)
    _require(all(source[p].count("\n") + edits[p].count("\n") <= 6000 for p in edits))
    _require(candidate in (_digest(edits), _sha(json.dumps(edits, sort_keys=True))))
    patch = unified_patch(source, edits)
    _require(patch)
    changes = {}
    for path in sorted(edits):
        if source[path] == edits[path]:
            continue
        removed, added = set(), set()
        for op, a, b, c, d in _opcodes(source[path], edits[path]):
            if op != "equal":
                removed.update(range(a + 1, b + 1))
                added.update(range(c + 1, d + 1))
        changes[path] = (removed, added)
    return changes, _sha(patch)


def _deletion_ranks(before, after):
    ranks = {}
    for op, a, b, c, d in _opcodes(before, after):
        for line in range(a + 1, b + 1):
            aligned = c + line - a
            ranks[line] = (op, aligned if aligned <= d else None)
    return ranks


def _removed_calls(calls, surviving, ranks, counts, expressions):
    remaining = Counter((callee, line) for callee, line, _, _ in surviving)
    matched = set()
    if expressions:
        available = {}
        for call in surviving:
            if counts[call[0]] > 0:
                key = (call[0], ast.dump(expressions[id(call)]))
                available.setdefault(key, Counter())[call[1]] += 1
        pending = []
        for call in sorted(calls, key=lambda item: ranks[item[1]][0] != "equal"):
            callee, line, _, _ = call
            if counts[callee] <= 0:
                continue
            key = (callee, ast.dump(expressions[id(call)]))
            locations = available.get(key)
            if not locations:
                continue
            aligned = ranks[line][1]
            if locations[aligned]:
                locations[aligned] -= 1
                remaining[callee, aligned] -= 1
                matched.add(id(call))
            else:
                pending.append((call, locations))
        for call, locations in pending:
            while locations:
                line = next(iter(locations))
                if not locations[line]:
                    del locations[line]
                    continue
                locations[line] -= 1
                remaining[call[0], line] -= 1
                matched.add(id(call))
                break
    candidates = {}
    for call in calls:
        if id(call) in matched:
            continue
        callee, line, _, _ = call
        if counts[callee] <= 0:
            continue
        op, aligned = ranks[line]
        key = (callee, aligned)
        if remaining[key]:
            remaining[key] -= 1
            continue
        rank = 3 if op == "delete" else 2 if op == "replace" else 1
        candidates.setdefault((rank, callee), []).append(call)
    selected = []
    for (rank, callee), group in sorted(candidates.items(), key=lambda item: -item[0][0]):
        excess = counts[callee]
        if excess > 0 and (len(group) <= excess or len({call[1] for call in group}) == 1):
            selected.extend(group[:excess])
        counts[callee] -= len(group)
    return selected


def _build(source, edits, changes):
    cache, nodes, refs, edges, ids = {}, [], [], [], {}
    flows, expressions, supplies = {}, {}, {}
    budget = 600000

    def parse(path, side):
        nonlocal budget
        key = (path, side if path in changes else 0)
        if key not in cache:
            text = edits.get(path, source[path]) if side else source[path]
            _require(_path(path) and type(text) is str and len(text) <= 300000)
            _require(text.count("\n") <= 6000 and len(cache) < 96)
            budget -= len(text)
            _require(budget >= 0)
            if path.endswith(".py"):
                cache[key] = _python(
                    text, flows.setdefault(key, {}) if path in changes else None,
                    expressions if path in changes else None,
                    supplies if path in changes else None,
                )
            elif path.endswith(_JS):
                cache[key] = _javascript(text, supplies if path in changes else None)
            else:
                cache[key] = ({}, {})
        return cache[key]

    def resolve(path, owner, callee, side):
        declarations, imports = parse(path, side)
        first, _, tail = callee.partition(".")
        if first in ("self", "cls", "this") and "." in owner:
            callee = owner.split(".")[0] + "." + tail
        elif first in imports:
            module, symbol = imports[first]
            target = _module(path, module, source)
            if symbol and tail and path.endswith(".py"):
                submodule = module + ("" if module.endswith(".") else ".") + symbol
                child = _module(path, submodule, source)
                if child:
                    target, symbol = child, ""
            if not target:
                return None
            path = target
            declarations, _ = parse(path, side)
            if symbol == "default":
                text = edits.get(path, source[path]) if side else source[path]
                match = re.search(r"(?m)^\s*export\s+default\s+(?:(?:async\s+)?function\s+|class\s+)?(\w+)",
                                  _JS_MASK.sub(" ", text))
                if not match:
                    return None
                symbol = match[1]
            callee = ".".join(filter(None, (symbol, tail)))
        if callee in declarations:
            return path, callee, declarations[callee]
        return None

    def add(key, label, path, line, side):
        if key in ids:
            return ids[key]
        if len(nodes) >= 10:
            return None
        _require(label in _LABELS)
        number = len(nodes) + 1
        node_id = f"n{number}"
        ids[key] = node_id
        nodes.append({"id": node_id, "label": f"{label} {number}",
                      "row": (number - 1) // 3, "col": (number - 1) % 3})
        refs.append({"node": node_id, "path": path, "line": line,
                     "side": "after" if side else "before"})
        return node_id

    def connect(origin, target, relation, path, line, side):
        edge = [origin, target, relation]
        if origin and target and origin != target and edge not in edges and len(edges) < 14:
            edges.append(edge)
            refs.append({"edge": len(edges), "path": path, "line": line,
                         "side": "after" if side else "before"})

    entries = []
    for path, sides in changes.items():
        ranks = None
        for side in (1, 0):
            lines = sides[side]
            if not lines:
                continue
            declarations, _ = parse(path, side)
            other, _ = parse(path, 1 - side)
            for name, (kind, start, end, calls) in declarations.items():
                evidence = {line for line in lines if start <= line <= end}
                if kind == "Class":
                    for child, (_, first, last, _) in declarations.items():
                        if child.startswith(name + "."):
                            evidence.difference_update(range(first, last + 1))
                if not evidence:
                    continue
                previous = other.get(name)
                changed_calls = []
                if not side:
                    removed_counts = Counter(call[0] for call in calls)
                    if previous:
                        removed_counts.subtract(call[0] for call in previous[3])
                        if any(count > 0 for count in removed_counts.values()):
                            if ranks is None:
                                ranks = _deletion_ranks(source[path], edits[path])
                            calls = _removed_calls(
                                calls, previous[3], ranks, removed_counts.copy(),
                                expressions if path.endswith(".py") else None,
                            )
                for occurrence in calls:
                    callee, line, first, last = occurrence
                    changed = line if line in evidence else next(
                        (n for n in range(first, last + 1) if n in evidence), None
                    )
                    if changed is None:
                        continue
                    if not side:
                        if removed_counts[callee] <= 0:
                            continue
                        removed_counts[callee] -= 1
                    changed_calls.append((id(occurrence), callee, changed))
                if not side and previous and not changed_calls:
                    if any(entry[:2] == (path, name) for entry in entries):
                        continue
                    if sides[1] and any(previous[1] <= n <= previous[2] for n in sides[1]):
                        continue
                removed = not side and not previous
                label = _label(name, kind)
                if removed:
                    label = "Removed " + label
                entries.append((path, name, side, min(evidence), label, changed_calls, removed))
    _require(entries)
    for path, name, side, line, label, calls, removed in entries:
        key = (path, name, removed)
        caller = add(key, label, path, line, side)
        if not caller:
            break
        guarded = {}
        targets = {}
        lines = changes[path][side]
        prefix = "" if side else "Removed "
        for check, first, last, outcomes in flows.get((path, side), {}).get(name, []):
            changed = next((n for n in range(first, last + 1) if n in lines), None)
            if changed is None or len(edges) >= 14:
                continue
            guard = add((key, side, first, check), prefix + check, path, changed, side)
            if not guard:
                break
            connect(caller, guard, "checks" if side else "removed check", path, changed, side)
            for relation, statement in outcomes:
                if statement.lineno not in lines or len(edges) >= 14:
                    continue
                if isinstance(statement, ast.Raise):
                    action = "Reject value"
                elif (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                      and isinstance(statement.value.func, ast.Attribute)
                      and statement.value.func.attr == "add"):
                    call = statement.value
                    callee = _qualified(call.func)
                    if resolve(path, name, callee, side):
                        continue
                    action = "Add value"
                else:
                    continue
                target = add((guard, relation), prefix + action, path, statement.lineno, side)
                connect(guard, target, relation, path, statement.lineno, side)
                if action == "Add value":
                    guarded[call] = target
        # Keep changed evidence on edges and the supplier's own location on nodes.
        locations = {}
        if side and calls:
            locations = {id(call): call[:2] for call in parse(path, side)[0][name][3]}
        pending = list(calls)
        seen = {occurrence for occurrence, _, _ in calls}
        context = {}

        def include_suppliers(outer, evidence_line):
            if not side or not targets.get(outer):
                return
            for inner in supplies.get(outer, ()):
                if len(context) >= 32:
                    break
                if inner in seen or inner not in locations:
                    continue
                seen.add(inner)
                callee, location = locations[inner]
                context[inner] = location
                pending.append((inner, callee, evidence_line))

        for occurrence, callee, call_line in pending:
            expression = expressions.get(occurrence)
            if expression in guarded:
                targets[occurrence] = guarded[expression]
                include_suppliers(occurrence, call_line)
                continue
            if len(edges) >= 14:
                break
            resolved = resolve(path, name, callee, side)
            if resolved:
                target_path, target_name, (kind, start, _, _) = resolved
                deleted = not side and target_name not in parse(target_path, 1)[0]
                target_key = (target_path, target_name, deleted)
                target_label = _label(target_name, kind)
                if deleted:
                    target_label = "Removed " + target_label
                target = add(target_key, target_label, target_path, start, side)
            else:
                operation = _OPERATIONS.get(callee.rsplit(".", 1)[-1])
                if path.endswith(".py") and callee.endswith(".add"):
                    operation = "Add value"
                if not operation:
                    continue
                target_label = operation if side else "Removed " + operation
                location = context.get(occurrence, call_line)
                target = add((key, target_label), target_label, path, location, side)
            targets[occurrence] = target
            connect(caller, target, "calls" if side else "removed call", path, call_line, side)
            include_suppliers(occurrence, call_line)
        for occurrence, _, call_line in pending:
            if len(edges) >= 14:
                break
            for inner in supplies.get(occurrence, ()):
                connect(targets.get(inner), targets.get(occurrence),
                        "supplies" if side else "removed supply", path, call_line, side)
    spec = {"type": "architecture", "title": _TITLE, "motion": "none", "nodes": nodes, "edges": edges}
    return spec, refs


def _metadata(run_id, revision, attempt, candidate, reviewer, evidence, task):
    _require(type(revision) is int and 0 < revision < 2**53)
    _require(type(attempt) is int and 0 <= attempt < 2**53)
    for value in (run_id, reviewer):
        _require(type(value) is str and _TOKEN.fullmatch(value) and ".." not in value and "://" not in value)
    _require(type(candidate) is str and _HASH.fullmatch(candidate))
    _require(type(evidence) is str and _EVIDENCE.fullmatch(evidence) and ".." not in evidence)
    result = {"run_id": run_id, "revision": revision, "attempt": attempt, "candidate": candidate,
              "reviewer": reviewer, "evidence": evidence}
    if task is not None:
        _require(type(task) is str and _TASK.fullmatch(task) and ".." not in task)
        result["task"] = task
    return result


def _bind_diff(evidence, fingerprint):
    if evidence.startswith("diff:"):
        _require(evidence == f"diff:{fingerprint}")


def _record_metadata(record):
    result = _metadata(record["run_id"], record["revision"], record["attempt"], record["candidate"],
                       record["reviewer"], record["evidence"], record.get("task"))
    created = record["created"]
    _require(type(created) is int and 0 < created <= int(time.time()) + 60)
    return dict(result, created=created)


def _seal(record):
    record["integrity"] = _digest({k: v for k, v in record.items() if k != "integrity"})
    return record


def _failed(metadata=None, *, sources=None, diff_digest=None, refs=None):
    result = dict(metadata or {}, status="failed", sources=[], reason="Diagram unavailable")
    if sources is not None:
        result.update(sources=list(sources), diff_digest=diff_digest, refs=[dict(ref) for ref in refs])
    if metadata:
        result["release"] = RELEASE
        return _seal(result)
    return result


def _validate(spec, refs):
    _require(type(spec) is dict and set(spec) == {"type", "title", "motion", "nodes", "edges"})
    _require(spec["type"] == "architecture" and spec["title"] == _TITLE and spec["motion"] == "none")
    nodes, edges = spec["nodes"], spec["edges"]
    _require(type(nodes) is list and 0 < len(nodes) <= 10)
    _require(type(edges) is list and len(edges) <= 14)
    _require(type(refs) is list and len(refs) == len(nodes) + len(edges))
    ids = set()
    for number, node in enumerate(nodes, 1):
        _require(type(node) is dict and set(node) == {"id", "label", "row", "col"})
        _require(node["id"] == f"n{number}" and type(node["label"]) is str)
        label, _, suffix = node["label"].rpartition(" ")
        _require(label in _LABELS and suffix == str(number))
        _require(type(node["row"]) is int and type(node["col"]) is int)
        _require((node["row"], node["col"]) == divmod(number - 1, 3))
        ids.add(node["id"])
    for index, edge in enumerate(edges):
        _require(type(edge) is list and len(edge) == 3 and edge not in edges[:index])
        _require(edge[0] in ids and edge[1] in ids and edge[0] != edge[1])
        _require(edge[2] in ("calls", "removed call", "supplies", "removed supply",
                             "checks", "removed check", "if true", "if false"))
    _validate_refs(refs, len(nodes), len(edges))


def _validate_refs(refs, node_count, edge_count):
    _require(type(refs) is list and 1 <= node_count <= 10 and 0 <= edge_count <= 14)
    _require(len(refs) == node_count + edge_count)
    expected = {("node", f"n{index}") for index in range(1, node_count + 1)}
    expected.update(("edge", index) for index in range(1, edge_count + 1))
    for ref in refs:
        _require(type(ref) is dict and _path(ref["path"]))
        _require(type(ref["line"]) is int and 0 < ref["line"] <= 6001)
        _require(ref["side"] in ("before", "after"))
        kind = "node" if "node" in ref else "edge"
        _require(set(ref) == {kind, "path", "line", "side"})
        _require(type(ref[kind]) is (str if kind == "node" else int))
        expected.remove((kind, ref[kind]))
    _require(not expected)


def review(source, edits, *, run_id, revision, attempt, candidate, reviewer, evidence, task=None):
    metadata = {}
    try:
        metadata = _metadata(run_id, revision, attempt, candidate, reviewer, evidence, task)
        metadata["created"] = int(time.time())
        changes, fingerprint = _changes(source, edits, candidate)
        _bind_diff(evidence, fingerprint)
        spec, refs = _build(source, edits, changes)
        _validate(spec, refs)
        return _seal(dict(metadata, sources=sorted(changes), diff_digest=fingerprint, release=RELEASE,
                          status="pending", spec=spec, refs=refs))
    except Exception:
        return _failed(metadata)


def _verified_lib(root):
    deadline = time.monotonic() + _LIB_SECONDS
    lib = root / "skill" / "scripts" / "lib"
    _require(lib.is_dir() and lib.resolve(strict=True) == lib)
    _require(not any(char in str(lib) for char in ("*", ",", "\n", "\r")))
    mapping = {}
    directories = [lib]
    directory_count = 1
    total = 0
    while directories:
        _require(time.monotonic() < deadline)
        directory = directories.pop()
        _require(not directory.is_symlink())
        with os.scandir(directory) as entries:
            for entry in entries:
                _require(time.monotonic() < deadline and not entry.is_symlink())
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    directory_count += 1
                    _require(directory_count <= _LIB_DIRECTORIES)
                    directories.append(path)
                    continue
                _require(entry.is_file(follow_symlinks=False) and len(mapping) < _LIB_FILES)
                size = entry.stat(follow_symlinks=False).st_size
                _require(size <= _LIB_FILE_BYTES and total + size <= _LIB_TOTAL_BYTES)
                _require(time.monotonic() < deadline and not path.is_symlink())
                digest = hashlib.sha256()
                consumed = 0
                with path.open("rb") as stream:
                    while True:
                        _require(time.monotonic() < deadline)
                        remaining = min(_LIB_FILE_BYTES - consumed, _LIB_TOTAL_BYTES - total)
                        chunk = stream.read(min(65536, remaining + 1))
                        _require(time.monotonic() < deadline and len(chunk) <= remaining)
                        if not chunk:
                            break
                        consumed += len(chunk)
                        total += len(chunk)
                        digest.update(chunk)
                mapping[path.relative_to(lib).as_posix()] = digest.hexdigest()
    _require(time.monotonic() < deadline)
    _require(len(mapping) == _LIB_FILES and _digest(mapping) == _LIB_DIGEST)
    return lib


def _render(spec):
    _require(enabled())
    root = Path(os.environ["SAARANG_DRAWIT_ROOT"]).resolve(strict=True)
    lib = _verified_lib(root)
    schemas = root / "skill" / "schemas"
    _require(schemas.is_dir() and schemas.resolve(strict=True) == schemas)
    pins = {
        "common.schema.json": "53d5d9dbf049aecc3aebd488356d6c65ae7be56596d8237413a9188b499fa083",
        "graph.schema.json": "97693a3b20fbbea7ac56c2243e6b110b2313d79f3c894e7e64087dda280efc1e",
    }
    schema_flags = []
    for name, expected in pins.items():
        path = schemas / name
        _require(not path.is_symlink() and path.is_file())
        _require(0 < path.stat().st_size <= _LIMIT)
        with path.open("rb") as stream:
            data = stream.read(_LIMIT + 1)
        _require(len(data) <= _LIMIT and hashlib.sha256(data).hexdigest() == expected)
        schema_flags.append(f"--allow-fs-read={path}")
    binary = runtime.executable("node")
    _require(binary)
    command = [binary, "--permission", f"--allow-fs-read={lib}", *schema_flags,
               "--input-type=module", "-e", _SCRIPT, str(root)]
    result = project.run(command, lambda: True, 12, payload=json.dumps(spec),
                         env=runtime.environment(), cwd=root, max_output=_LIMIT)
    _require(result.returncode == 0 and 0 < len(result.stdout.encode()) <= _LIMIT)
    return result.stdout


def _check_css(css, links):
    _require(not re.search(
        r"https?:|javascript:|vbscript:|data:|file:|//|/\*|\*/|\\|[<>]|"
        r"(?:expression|image-set|image|src|paint|element)\s*\(|(?:behavior|-moz-binding)\s*:",
        css, re.I,
    ))
    if "@" in css:
        allowed = re.compile(
            r"@(?:keyframes[ \t\r\n\f]+sc-[a-zA-Z0-9_-]+|"
            r"media[ \t\r\n\f]+(?:print|"
            r"\(prefers-reduced-motion: no-preference\)))[ \t\r\n\f]*\{"
        )
        depth = 0
        quote = None
        start = 0
        for index, char in enumerate(css):
            if char == "@":
                _require(quote is None and depth == 0)
                _require(not css[start:index].strip(" \t\r\n\f"))
                _require(allowed.match(css, index))
            elif quote is not None:
                if char == quote:
                    quote = None
            elif char in "'\"":
                quote = char
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                _require(depth >= 0)
                if depth == 0:
                    start = index + 1
        _require(quote is None and depth == 0)
    for match in re.finditer(r"url\s*\(", css, re.I):
        target = re.compile(r"\s*(['\"]?)#([\w.-]+)\1\s*\)").match(css, match.end())
        _require(target)
        links.add(target[2])


def _style(text, links):
    if "/*" not in text:
        _check_css(text, links)
        return text
    parts = []
    start = 0
    index = 0
    while index < len(text):
        if text[index] in ("'", '"'):
            end = text.find(text[index], index + 1)
            _require(end != -1)
            index = end + 1
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            _require(end != -1)
            comment = text[index + 2:end]
            _require(not re.search(r"[<>@\\]|/\*|//|(?:https?|javascript|vbscript|data|file)\s*:|"
                                   r"(?:url|expression)\s*\(", comment, re.I))
            parts.append(text[start:index])
            start = index = end + 2
        else:
            index += 1
    parts.append(text[start:])
    _check_css("".join(parts), links)
    cleaned = " ".join(parts)
    _check_css(cleaned, links)
    return cleaned


def _svg_label(item, visible, ns, painted):
    parts = []

    def collect(element):
        if element in painted and element.text:
            parts.append(element.text)
        for child in element:
            if child in visible and child.tag == ns + "tspan":
                collect(child)
            if element in painted and child.tail:
                parts.append(child.tail)

    collect(item)
    return {" ".join(separator.join(parts).split()) for separator in ("", " ")}


_SVG_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|"
    r"opacity\s*:\s*[+-]?(?:0+(?:\.0*)?|\.0+)(?:e[+-]?[0-9]+)?%?)"
    r"\s*(?:!\s*important\s*)?(?:;|$)",
    re.I,
)


def _positive_length(value):
    match = re.fullmatch(rf"\s*({_SVG_NUMBER})(?:px|pt|pc|mm|cm|in|em|ex|%)?\s*", value, re.I)
    return match is not None and 0 < float(match[1]) < float("inf")


def _drawable_path(data, *, stroke=True, fill=False):
    if not re.match(r"[Mm]\s*[-+.0-9]", data):
        return False
    sizes = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7}
    tokens = re.findall(rf"{_SVG_NUMBER}|[^\s,]", data)
    x = y = start_x = start_y = 0.0
    direction = None
    command = ""
    index = 0

    def draws(a, b):
        nonlocal direction
        if stroke and (a, b) != (x, y):
            return True
        if fill:
            dx, dy = a - start_x, b - start_y
            if direction is not None:
                return direction[0] * dy != direction[1] * dx
            if dx or dy:
                direction = (dx, dy)
        return False
    while index < len(tokens):
        if tokens[index].isalpha():
            command = tokens[index]
            index += 1
        if command in ("Z", "z"):
            x, y = start_x, start_y
            command = ""
            continue
        size = sizes.get(command.upper())
        if size is None:
            return False
        values = tokens[index:index + size]
        if len(values) != size or not all(re.fullmatch(_SVG_NUMBER, v) for v in values):
            return False
        index += size
        relative = command.islower()
        if command in "Aa" and any(flag not in ("0", "1") for flag in values[3:5]):
            return False
        if command in "CcSsQq":
            for offset in range(0, size - 2, 2):
                control_x = float(values[offset]) + (x if relative else 0)
                control_y = float(values[offset + 1]) + (y if relative else 0)
                if draws(control_x, control_y):
                    return True
        next_x = x if command in "Vv" else float(values[-2 if size > 1 else 0]) + (x if relative else 0)
        next_y = y if command in "Hh" else float(values[-1]) + (y if relative else 0)
        if command in "Mm":
            start_x, start_y = next_x, next_y
            direction = None
            command = "l" if relative else "L"
        elif draws(next_x, next_y):
            return True
        elif (fill and command in "Aa" and (next_x, next_y) != (x, y)
              and float(values[0]) > 0 and float(values[1]) > 0):
            return True
        x, y = next_x, next_y
    return False


def _drawable_polygon(points):
    values = re.split(r"[\s,]+", points.strip())
    if len(values) < 6 or len(values) % 2 or not all(re.fullmatch(_SVG_NUMBER, v) for v in values):
        return False
    coords = list(map(float, values))
    vertices = list(zip(coords[::2], coords[1::2]))
    x, y = vertices[0]
    for a, b in vertices[1:]:
        if (a, b) != (x, y):
            return any((a - x) * (d - y) != (b - y) * (c - x) for c, d in vertices)
    return False


_PAINT_DEFAULTS = {
    "fill": "black", "stroke": "none", "color": "black", "stroke-width": "1",
    "fill-opacity": "1", "stroke-opacity": "1", "opacity": "1",
    "stop-color": "black", "stop-opacity": "1", "display": "inline", "visibility": "visible",
    "font-size": "16px", "transform": "none", "scale": "none",
}
_PAINT_COLORS = frozenset(
    "black white red green blue yellow orange purple pink gray grey silver navy teal olive "
    "maroon lime aqua cyan fuchsia magenta brown gold indigo violet coral tomato skyblue "
    "darkgray darkgrey lightgray lightgrey darkblue darkgreen darkred rebeccapurple".split()
)
_PAINT_URL = re.compile(r"url\(\s*(['\"]?)#([\w.-]+)\1\s*\)", re.I)


_FONT_SHORTHAND = re.compile(
    r"((?:(?:italic|oblique|normal|small-caps|bold|bolder|lighter|[1-9]00)\s+){0,3})"
    r"([^\s/]{1,64})(?:\s*/\s*([^\s/]{1,64}))?\s+(.+)",
    re.ASCII | re.S,
)
_FONT_FAMILY = re.compile(
    r'''[a-z][a-z0-9_-]*(?:\s+[a-z][a-z0-9_-]*)*|"[a-z0-9 _-]+"|'[a-z0-9 _-]+' ''',
    re.ASCII | re.X,
)


def _shorthand_font_size(value):
    # An unresolved size participates in the cascade but cannot establish visible text.
    if len(value) > 2048 or not value.isascii():
        return ""
    match = _FONT_SHORTHAND.fullmatch(value.lower())
    if not match:
        return ""
    prefix, size, height, family = match.groups()
    modifiers = prefix.split()
    if "small-caps" in modifiers:
        modifiers.remove("small-caps")
    if "small-caps" in modifiers or len(modifiers) > 2:
        return ""
    styles = ("italic", "oblique")
    if len(modifiers) == 2 and "normal" not in modifiers:
        if (modifiers[0] in styles) == (modifiers[1] in styles):
            return ""
    if re.fullmatch(_SVG_NUMBER, size) or not _positive_font_size(size):
        return ""
    if height and height != "normal" and not _positive_length(height):
        return ""
    families = family.split(",")
    if len(families) > 16:
        return ""
    reserved = {"inherit", "initial", "unset", "revert", "revert-layer", "default"}
    for part in families:
        part = part.strip()
        if not _FONT_FAMILY.fullmatch(part):
            return ""
        if part[0] not in "'\"" and not reserved.isdisjoint(part.split()):
            return ""
    return size


def _paint_declarations(text):
    for declaration in text.split(";"):
        name, separator, value = declaration.partition(":")
        name = name.strip()
        if not name.startswith("--"):
            name = name.lower()
            _require(name != "all")
            if name != "font" and name not in _PAINT_DEFAULTS:
                continue
        if separator:
            important = re.search(r"!\s*important\s*$", value, re.I)
            if important:
                value = value[:important.start()]
            value = value.strip()
            if name == "font":
                name, value = "font-size", _shorthand_font_size(value)
            yield name, value, bool(important)


def _inert_renderer_rules(root):
    root_id = root.get("id", "")
    if not re.fullmatch(r"[A-Za-z_][\w-]{0,254}", root_id):
        return {}
    scope = "#" + root_id
    attributes = {key.split("}")[-1].lower() for item in root.iter() for key in item.attrib}
    inert = {}
    if "data-discussion" not in attributes:
        for selector, declaration in (
            ('[data-discussion="agreed"] .n-box', "stroke:#27765b"),
            ('[data-discussion="proposed"] .e-line', "stroke-dasharray:6 4"),
            ('[data-discussion="rejected"] .e-line', "opacity:.45;stroke-dasharray:3 4"),
            ('.sc-node[data-discussion="proposed"] .n-box', "stroke-dasharray:6 4"),
            ('.sc-node[data-discussion="rejected"]', "opacity:.55"),
            ('.sc-node[data-discussion="unresolved"] .n-box', "stroke:#b07820"),
        ):
            inert["", f"{scope} {selector}"] = declaration
    if "data-sc-motion" in attributes:
        return inert
    media = "@media (prefers-reduced-motion: no-preference)"
    motion = scope + ".sc-svg[data-sc-motion]:not(.sc-still) "
    trace = (f'{scope}.sc-svg:is([data-sc-motion="trace"],{scope} '
             '[data-sc-motion="loop"]):not(.sc-still) ')
    step = "[data-sc-step]"
    enter = "var(--sc-enter) cubic-bezier(.2,.7,.2,1) var(--d) both"
    inert[media, motion + step] = "--d:calc(var(--step) * var(--sc-stagger))"
    inert[media, motion + ".sc-node" + step + "," + motion + ".sc-enter" + step] = (
        "animation:sc-in " + enter
    )
    edge = motion + ".sc-edge" + step
    inert[media, edge] = "animation:sc-fade 240ms ease-out var(--d) both"
    parts = ",".join(edge + " .e-" + part for part in ("head", "glyph", "label-g"))
    inert[media, parts] = "animation:sc-fade 200ms ease-out calc(var(--d) + var(--sc-draw) * .8) both"
    inert[media, trace + ".sc-edge" + step + " .e-line.sc-draw"] = (
        "stroke-dasharray:1;animation:sc-draw var(--sc-draw) cubic-bezier(.4,0,.2,1) var(--d) both"
    )
    for axis, origin in (("y", "50% 100%"), ("x", "0 50%")):
        inert[media, motion + ".sc-grow-" + axis + step] = (
            f"transform-box:fill-box;transform-origin:{origin};animation:sc-grow-{axis} {enter}"
        )
    for name in ("sc-wipe", "sc-wipe-down"):
        inert[media, motion + "." + name + step] = (
            f"animation:{name} var(--sc-draw) cubic-bezier(.4,0,.2,1) var(--d) both"
        )
    inert[media, motion + ".sc-pop" + step] = (
        "transform-box:fill-box;transform-origin:50% 50%;"
        "animation:sc-pop var(--sc-enter) cubic-bezier(.2,.9,.3,1.2) var(--d) both"
    )
    inert[media, motion + ".sc-fade" + step] = "animation:sc-fade var(--sc-enter) ease-out var(--d) both"
    inert[media, motion + ".iso-part" + step] = "animation:none"
    inert[media, motion + ".iso-part.sc-lift" + step] = (
        "animation:sc-lift calc(var(--sc-enter) * 1.6) cubic-bezier(.3,.6,.2,1) var(--d) both"
    )
    inert[media, motion + ".iso-label" + step] = (
        "animation:sc-fade var(--sc-enter) ease-out calc(var(--d) + var(--sc-enter) * 1.2) both"
    )
    inert[media, motion + ".sc-drop" + step] = "animation:sc-drop " + enter
    inert[media, trace + ".e-token"] = (
        "display:inline;offset-rotate:0deg;animation:sc-token var(--tok-dur,1800ms) linear "
        "calc(var(--sc-settle) + var(--tok-delay,0ms)) infinite both"
    )
    inert[media, motion + ".k-change .n-box"] = "animation:sc-pulse 1.6s ease-in-out var(--sc-settle) 3"
    return inert


_FRAME_PROPERTIES = {
    "sc-in": {
        "from": "opacity:0;transform:translateY(6px)",
        "to": "opacity:1;transform:none",
    },
    "sc-fade": {"from": "opacity:0", "to": "opacity:1"},
    "sc-draw": {"from": "stroke-dashoffset:1", "to": "stroke-dashoffset:0"},
    "sc-grow-y": {"from": "transform:scaleY(0)", "to": "transform:scaleY(1)"},
    "sc-grow-x": {"from": "transform:scaleX(0)", "to": "transform:scaleX(1)"},
    "sc-wipe": {
        "from": "clip-path:inset(0 100% 0 0)",
        "to": "clip-path:inset(0 0 0 0)",
    },
    "sc-wipe-down": {
        "from": "clip-path:inset(0 0 100% 0)",
        "to": "clip-path:inset(0 0 0 0)",
    },
    "sc-pop": {
        "from": "opacity:0;transform:scale(.4)",
        "to": "opacity:1;transform:scale(1)",
    },
    "sc-token": {
        "from": "offset-distance:0%;opacity:0",
        "8%": "opacity:1",
        "92%": "opacity:1",
        "to": "offset-distance:100%;opacity:0",
    },
    "sc-pulse": {"0%,100%": "stroke-opacity:1", "50%": "stroke-opacity:.35"},
    "sc-lift": {"from": "transform:translateY(var(--lift))", "to": "transform:none"},
    "sc-drop": {
        "from": "opacity:0;transform:translateY(-16px)",
        "to": "opacity:1;transform:none",
    },
}
_ANIMATION = re.compile(r"(?:^|;)\s*(?:-webkit-)?animation(?:-[a-z-]+)?\s*:", re.I)


def _renderer_frame(name, selector, block):
    _require(name in _FRAME_PROPERTIES and _FRAME_PROPERTIES[name].get(selector) == block)


def _paint_rules(root, ns):
    rules = []
    keyframes = set()
    inert = _inert_renderer_rules(root)
    for style in root.iter(ns + "style"):
        # Drawit scopes its class rules to the exported SVG's id.
        stack = []
        start = 0
        css = style.text or ""
        for match in re.finditer(r"[{}]", css):
            block = css[start:match.start()].strip()
            start = match.end()
            if match[0] == "{":
                _require(block and (not stack or (len(stack) == 1 and stack[0].startswith("@"))))
                if block.startswith("@keyframes"):
                    name = block.split()[-1]
                    _require(name in _FRAME_PROPERTIES and name not in keyframes)
                    keyframes.add(name)
                stack.append(block)
                continue
            _require(stack)
            selector = stack.pop()
            if selector.startswith("@"):
                _require(not block)
                continue
            declarations = tuple(_paint_declarations(block))
            if stack and stack[0].startswith("@keyframes"):
                _renderer_frame(stack[0].split()[-1], selector, block)
                continue
            if "[" in selector or "]" in selector:
                _require(len(selector) <= 4096)
                _require(inert.get((stack[0] if stack else "", selector)) == block)
                continue
            if (stack == ["@media print"] and block == "animation:none!important"
                    and re.fullmatch(r"[A-Za-z_][\w-]{0,254}", root.get("id", ""))
                    and selector == f"#{root.get('id')}.sc-svg *"):
                continue
            _require(not _ANIMATION.search(block))
            if not declarations:
                _require(not re.search(r"(?:^|;)\s*(?:filter|mask|clip-path|transform|font-size|"
                                       r"content-visibility|-webkit-text-fill-color)\s*:", block, re.I)
                         or not re.search(r"[\[\]:+~|()]", selector))
                continue
            _require(len(declarations) <= 128 and len(selector) <= 4096)
            for part in selector.split(","):
                tokens = part.replace(">", " > ").split()
                _require(0 < len(tokens) <= 40 and tokens[0] != ">" and tokens[-1] != ">")
                _require(all(len(token) <= 256 and re.fullmatch(
                    r"(?:[\w-]+|\*|:root)?(?:[.#][\w-]+)*|>", token
                ) for token in tokens))
                _require(all(a != ">" or b != ">" for a, b in zip(tokens, tokens[1:])))
                if stack:
                    _require(tokens[-1] == ".e-token" and all(
                        name == "display" and value.lower() == "none" for name, value, _ in declarations
                    ))
                    continue
                specificity = (0, part.count("#"), part.count(".") + part.count(":root"),
                               sum(token[0].isalpha() for token in tokens))
                _require(len(rules) < 512)
                compiled = [None if token == ">" else frozenset(re.findall(r"[.#]?[\w-]+|:root|\*", token))
                            for token in tokens]
                rules.append((compiled, specificity, declarations))
        _require(not stack and not css[start:].strip())
    return rules


def _paint_matches(tokens, ancestry):
    if not tokens[-1].issubset(ancestry[-1]):
        return False
    positions = {len(ancestry) - 1}
    direct = False
    for parts in reversed(tokens[:-1]):
        if parts is None:
            direct = True
            continue
        candidates = (i - 1 for i in positions if i) if direct else range(max(positions))
        positions = {i for i in candidates if parts.issubset(ancestry[i])}
        if not positions:
            return False
        direct = False
    return True


_ABSOLUTE_FONT_SIZES = frozenset({
    "xx-small", "x-small", "small", "medium", "large", "x-large", "xx-large", "xxx-large",
})
_RELATIVE_FONT_SIZES = frozenset({"smaller", "larger", "math"})


def _positive_font_size(value):
    return value in _ABSOLUTE_FONT_SIZES or value in _RELATIVE_FONT_SIZES or _positive_length(value)


def _paint_style(item, parent, ancestry, rules):
    winners = {}

    def apply(declarations, specificity):
        for name, value, important in declarations:
            priority = (important, specificity)
            if name not in winners or priority >= winners[name][0]:
                winners[name] = (priority, value)

    attributes = ((name, item.get(name).strip(), False) for name in _PAINT_DEFAULTS if name in item.attrib)
    apply(attributes, (0, 0, 0, 0))
    for tokens, specificity, declarations in rules:
        if _paint_matches(tokens, ancestry):
            apply(declarations, specificity)
    inline = item.get("style", "")
    _require(not _ANIMATION.search(inline))
    apply(_paint_declarations(inline), (1, 0, 0, 0))
    result = dict(parent, opacity="1", display="inline", transform="none", scale="none")
    for name, (_, value) in winners.items():
        _require(len(value) <= 2048)
        if value.lower() == "inherit" or (
            value.lower() == "unset" and name not in ("opacity", "display", "transform", "scale")
        ):
            result[name] = parent.get(name, "")
        elif value.lower() in ("initial", "unset"):
            result[name] = _PAINT_DEFAULTS.get(name, "")
        else:
            result[name] = value
    _require(len(result) <= 256)
    # Resolve variables where declared, before descendants can shadow them.
    resolved = {name: _paint_value(result, name) for name in winners}
    result.update(resolved)
    size = result["font-size"]
    relative = size.endswith(("%", "em", "ex")) or size in _RELATIVE_FONT_SIZES
    if relative and not _positive_font_size(parent["font-size"]):
        result["font-size"] = "0"
    return result


def _paint_value(style, name):
    value = style[name]
    for _ in range(12):
        match = re.fullmatch(r"var\(\s*(--[\w-]+)\s*(?:,\s*(.*))?\)", value)
        if not match:
            value = value.strip()
            return value if _PAINT_URL.fullmatch(value) else value.lower()
        value = style.get(match[1], match[2] or "").strip()
    return ""


def _positive_opacity(value):
    return bool(re.fullmatch(rf"{_SVG_NUMBER}%?", value) and 0 < float(value.rstrip("%")) < float("inf"))


def _painted(style, name, gradients):
    opacity = "stop-opacity" if name == "stop-color" else name + "-opacity"
    if not _positive_opacity(_paint_value(style, opacity)):
        return False
    if name == "stroke" and not _positive_length(_paint_value(style, "stroke-width")):
        return False
    value = _paint_value(style, name)
    target = _PAINT_URL.fullmatch(value)
    if target:
        return name != "stop-color" and target[2] in gradients
    if value == "currentcolor":
        value = _paint_value(style, "color")
    if value in ("", "none", "transparent"):
        return False
    if value.startswith("#"):
        return bool(re.fullmatch(r"#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})", value)
                    and not (len(value) == 5 and value.endswith("0"))
                    and not (len(value) == 9 and value.endswith("00")))
    color = re.fullmatch(r"(rgba?|hsla?)\(([^()]*)\)", value)
    if color:
        channels = color[2].strip()
        if "," in channels:
            parts = [part.strip() for part in channels.split(",")]
            if len(parts) == 4 and not _positive_opacity(parts.pop()):
                return False
        else:
            channels, separator, alpha = channels.partition("/")
            if separator and not _positive_opacity(alpha.strip()):
                return False
            parts = channels.split()
        if len(parts) != 3:
            return False
        if color[1].startswith("hsl"):
            return bool(re.fullmatch(rf"{_SVG_NUMBER}(?:deg|grad|rad|turn)?", parts[0])
                        and all(re.fullmatch(rf"{_SVG_NUMBER}%", part) for part in parts[1:]))
        return all(re.fullmatch(rf"{_SVG_NUMBER}%?", part) for part in parts)
    return value in _PAINT_COLORS


def _visible_transform(style):
    def nonzero(values):
        return all(re.fullmatch(rf"{_SVG_NUMBER}%?", value)
                   and 0 < abs(float(value.rstrip("%"))) < float("inf") for value in values)

    scale = _paint_value(style, "scale")
    if scale != "none" and not (1 <= len(scale.split()) <= 3 and nonzero(scale.split())):
        return False
    transform = _paint_value(style, "transform")
    if transform == "none":
        return True
    start = 0
    for match in re.finditer(r"([a-z0-9]+)\s*\(([^()]*)\)", transform):
        if transform[start:match.start()].strip(" \t\r\n,"):
            return False
        start = match.end()
        name, args = match.groups()
        values = re.split(r"[\s,]+", args.strip())
        if name in ("scale", "scalex", "scaley", "scalez", "scale3d"):
            if not nonzero(values):
                return False
        elif name == "matrix":
            if len(values) != 6 or not all(re.fullmatch(_SVG_NUMBER, value) for value in values):
                return False
            a, b, c, d = map(float, values[:4])
            if not 0 < abs(a * d - b * c) < float("inf"):
                return False
        elif name not in ("translate", "translatex", "translatey", "translatez", "translate3d",
                          "rotate", "rotatez", "skew", "skewx", "skewy"):
            return False
    return bool(start and not transform[start:].strip())


def _gradient_fraction(value):
    value = value.strip()
    if not re.fullmatch(rf"{_SVG_NUMBER}%?", value):
        return None
    number = float(value.rstrip("%")) / (100 if value.endswith("%") else 1)
    return number if 0 <= number <= 1 else None


def _visible_gradient(item, ns, painted_stops):
    if item.get("gradientUnits", "objectBoundingBox") != "objectBoundingBox":
        return False
    if any(key.split("}")[-1] in ("href", "gradientTransform") for key in item.attrib):
        return False
    if item.tag == ns + "linearGradient":
        defaults = {"x1": "0", "y1": "0", "x2": "1", "y2": "0"}
        coords = [_gradient_fraction(item.get(key, default)) for key, default in defaults.items()]
        if None in coords or coords[:2] == coords[2:]:
            return False
    else:
        if any(key in item.attrib for key in ("fx", "fy", "fr")):
            return False
        cx, cy, radius = (_gradient_fraction(item.get(key, "50%")) for key in ("cx", "cy", "r"))
        if None in (cx, cy, radius) or not 0 < radius <= min(cx, cy, 1 - cx, 1 - cy):
            return False
    previous = None
    previous_painted = False
    painted_interval = False
    for stop in item:
        if stop.tag != ns + "stop":
            continue
        offset = _gradient_fraction(stop.get("offset", "0"))
        if offset is None or (previous is not None and offset <= previous):
            return False
        painted = stop in painted_stops
        if previous is not None and (previous_painted or painted):
            painted_interval = True
        previous, previous_painted = offset, painted
    return painted_interval


def _drawn_groups(root, visible, ns, spec):
    nodes = {node["id"]: node["label"] for node in spec["nodes"]}
    edges = {tuple(edge) for edge in spec["edges"]}
    groups = {}
    painted = set()
    texts = []
    rules = _paint_rules(root, ns)
    painted_stops = set()
    pending = []
    stack = [(root, None, _PAINT_DEFAULTS, (), True, None)]
    while stack:
        item, owner, parent, ancestry, opaque, ancestor = stack.pop()
        classes = item.get("class", "").split()
        selectors = {"*", item.tag[len(ns):], *("." + name for name in classes)}
        if item is root:
            selectors.add(":root")
        if "id" in item.attrib:
            selectors.add("#" + item.get("id"))
        ancestry = (*ancestry, selectors)
        style = _paint_style(item, parent, ancestry, rules)
        opaque = (opaque and _positive_opacity(_paint_value(style, "opacity"))
                  and _paint_value(style, "display") in ("inline", "block", "contents")
                  and _paint_value(style, "visibility") == "visible"
                  and _visible_transform(style))
        if (opaque and item.tag == ns + "stop" and ancestor is not None
                and ancestor.tag in (ns + "linearGradient", ns + "radialGradient")
                and ancestor.get("id") and _painted(style, "stop-color", ())):
            painted_stops.add(item)
        node = "sc-node" in classes or "data-sc-node" in item.attrib
        edge = "sc-edge" in classes or "data-sc-edge" in item.attrib
        if node or edge:
            _require(node != edge and owner is None and item in visible and item.tag == ns + "g")
            owner = item
            groups[owner] = (node, set(), set())
        elif owner is not None and item in visible and opaque:
            pending.append((item, owner, style))
        stack.extend((child, owner, style, ancestry, opaque, item) for child in item)
    # Definitions can follow their references. Check offsets in document order.
    gradients = {
        item.get("id") for item in root.iter()
        if item.tag in (ns + "linearGradient", ns + "radialGradient")
        and item.get("id") and _visible_gradient(item, ns, painted_stops)
    }
    for item, owner, style in pending:
        _, labels, shapes = groups[owner]
        tag = item.tag[len(ns):]
        stroke = _painted(style, "stroke", gradients)
        fill = _painted(style, "fill", gradients)
        if tag in ("text", "tspan"):
            if (stroke or fill) and _positive_font_size(_paint_value(style, "font-size")):
                painted.add(item)
            if tag == "text":
                texts.append((item, labels))
        elif tag == "path":
            if (stroke or fill) and _drawable_path(item.get("d", "").strip(), stroke=stroke, fill=fill):
                shapes.add(tag)
        elif tag == "polygon" and (stroke or fill) and _drawable_polygon(item.get("points", "")):
            shapes.add(tag)
        elif tag in ("rect", "circle", "ellipse") and (stroke or fill):
            dimensions = {"rect": ("width", "height"), "circle": ("r",), "ellipse": ("rx", "ry")}
            if all(_positive_length(item.get(key, "")) for key in dimensions[tag]):
                shapes.add(tag)
    for item, labels in texts:
        labels.update(_svg_label(item, visible, ns, painted))
    for group, (node, labels, shapes) in groups.items():
        if node:
            node_id = group.get("data-sc-node")
            _require(node_id in nodes and shapes and nodes[node_id] in labels)
            del nodes[node_id]
        else:
            origin, target = group.get("data-from"), group.get("data-to")
            _require(group.get("data-sc-edge") == f"{origin}-{target}" and "path" in shapes)
            matches = [edge for edge in edges if edge[:2] == (origin, target) and edge[2] in labels]
            _require(len(matches) == 1)
            edges.remove(matches[0])
    _require(not nodes and not edges)


def _svg(svg, spec):
    _require(type(svg) is str and 0 < len(svg.encode()) <= _LIMIT)
    _require(not re.search(r"<!DOCTYPE|<!ENTITY|<\?(?!xml\s)|<!--|\\|@import|expression\s*\(", svg, re.I))
    root = ET.fromstring(svg)
    ns = "{http://www.w3.org/2000/svg}"
    _require(root.tag == ns + "svg")
    for key in ("width", "height"):
        if key in root.attrib:
            _require(_positive_length(root.get(key)))
    if "viewBox" in root.attrib:
        bounds = re.split(r"[\s,]+", root.get("viewBox").strip())
        _require(len(bounds) == 4 and all(0 < float(v) < float("inf") for v in bounds[2:]))
    allowed = set("svg g defs style title desc rect path circle ellipse line polyline polygon text tspan "
                  "marker linearGradient radialGradient stop clipPath mask filter feGaussianBlur feOffset "
                  "feMerge feMergeNode feColorMatrix feFlood feComposite feDropShadow pattern use symbol".split())
    visible, ids, links = set(), set(), set()
    hidden_classes, hidden_ids = set(), set()
    cleaned = False
    stack = [(root, True, 0)]
    count = 0
    while stack:
        item, shown, depth = stack.pop()
        count += 1
        _require(count <= 5000 and depth <= 40 and item.tag.startswith(ns))
        tag = item.tag[len(ns):]
        _require(tag in allowed)
        for attr, value in item.attrib.items():
            key = attr.split("}")[-1].lower()
            _require(not key.startswith("on") and key not in ("src", "base", "action"))
            if key == "href":
                _require(re.fullmatch(r"#[\w.-]+", value))
                links.add(value[1:])
            if key == "id":
                _require(value not in ids and re.fullmatch(r"[\w.-]+", value))
                ids.add(value)
            if (key in ("display", "visibility") and value.strip().lower() in ("none", "hidden", "collapse")) or (
                key == "opacity" and not float(value.strip().rstrip("%")) > 0
            ):
                shown = False
        for value in item.attrib.values():
            _check_css(value, links)
        if tag == "style":
            _require(len(item) == 0)
            original = item.text or ""
            item.text = _style(original, links)
            blocks = re.split(r"[{}]", item.text)
            for index, block in enumerate(blocks[1:], 1):
                if not _HIDDEN_STYLE.search(block):
                    continue
                for selector in blocks[index - 1].split(","):
                    selector = selector.strip()
                    if re.fullmatch(r"(?:from|to|[0-9]+(?:\.[0-9]+)?%)", selector, re.I):
                        continue
                    root_id = root.get("id")
                    if root_id and re.fullmatch(
                        rf"#{re.escape(root_id)}\s+(?:\.sc-still\s+)?\.e-token", selector
                    ) and re.fullmatch(r"\s*display\s*:\s*none\s*(?:!\s*important\s*)?;?\s*", block):
                        hidden_classes.add("e-token")
                        continue
                    match = re.fullmatch(r"([.#])([a-zA-Z_][\w-]*)", selector)
                    _require(match)
                    if match[1] == ".":
                        hidden_classes.add(match[2])
                    else:
                        hidden_ids.add(match[2])
            cleaned = cleaned or item.text != original
        shown = shown and tag not in ("defs", "symbol", "mask", "clipPath", "marker", "pattern",
                                      "title", "desc", "style", "filter", "linearGradient", "radialGradient")
        shown = shown and not _HIDDEN_STYLE.search(item.get("style", ""))
        if shown:
            visible.add(item)
        stack.extend((child, shown, depth + 1) for child in item)
    _require(links <= ids)
    if hidden_classes or hidden_ids:
        stack = [(root, False)]
        while stack:
            item, hidden = stack.pop()
            hidden = hidden or item.get("id") in hidden_ids or not hidden_classes.isdisjoint(
                item.get("class", "").split()
            )
            if hidden:
                visible.discard(item)
            stack.extend((child, hidden) for child in item)
    _drawn_groups(root, visible, ns, spec)
    if cleaned:
        for item in root.iter():
            item.tag = item.tag[len(ns):]
        root.set("xmlns", ns[1:-1])
        svg = ET.tostring(root, encoding="unicode")
        _require(0 < len(svg.encode()) <= _LIMIT)
    return svg


def qa(record, source, edits, *, run_id, revision, attempt, candidate):
    metadata = {}
    try:
        _require(type(record) is dict)
        validated = _record_metadata(record)
        expected = _metadata(run_id, revision, attempt, candidate, validated["reviewer"],
                             validated["evidence"], validated.get("task"))
        _require(validated == dict(expected, created=validated["created"]))
        _require(record.get("status") == "pending" and record["release"] == RELEASE)
        _require(set(record) == set(validated) | {"status", "release", "sources", "diff_digest",
                                                  "spec", "refs", "integrity"})
        spec, refs = record["spec"], record["refs"]
        _validate(spec, refs)
        changes, fingerprint = _changes(source, edits, candidate)
        _bind_diff(validated["evidence"], fingerprint)
        _require(record["sources"] == sorted(changes) and record["diff_digest"] == fingerprint)
        _require(record["integrity"] == _seal(dict(record))["integrity"])
        for ref in refs:
            path = ref["path"]
            _require(path in source and type(source[path]) is str)
            text = edits.get(path, source[path]) if ref["side"] == "after" else source[path]
            _require(len(text) <= 300000 and ref["line"] <= text.count("\n") + 1)
            if "edge" in ref:
                side = int(ref["side"] == "after")
                _require(path in changes and ref["line"] in changes[path][side])
        verified_spec, verified_refs = _build(source, edits, changes)
        _require(spec == verified_spec and refs == verified_refs)
        metadata = validated
        try:
            svg = _svg(_render(verified_spec), verified_spec)
        except Exception:
            return _failed(metadata, sources=sorted(changes), diff_digest=fingerprint, refs=verified_refs)
        return _seal(dict(metadata, sources=sorted(changes), diff_digest=fingerprint, release=RELEASE,
                          status="ready", spec=verified_spec, refs=verified_refs, svg=svg))
    except Exception:
        return _failed(metadata)


def public(record):
    try:
        _require(type(record) is dict and record.get("status") in ("pending", "ready", "failed"))
        _require(record["release"] == RELEASE and record["integrity"] == _seal(dict(record))["integrity"])
        result = _record_metadata(record)
        status = record["status"]
        if status == "failed" and "refs" not in record:
            _require(record == _failed(result))
            return dict(result, status=status, sources=[], reason="Diagram unavailable")
        paths = record["sources"]
        _require(type(paths) is list and 0 < len(paths) <= 32 and all(_path(p) for p in paths))
        _require(paths == sorted(set(paths)) and _HASH.fullmatch(record["diff_digest"]))
        _bind_diff(result["evidence"], record["diff_digest"])
        if status == "failed":
            refs = record["refs"]
            _require(type(refs) is list and 0 < len(refs) <= 24)
            node_count = sum(1 for ref in refs if "node" in ref)
            _validate_refs(refs, node_count, len(refs) - node_count)
            _require(all(ref["path"] in paths for ref in refs if "edge" in ref))
            _require(refs[0].get("node") == "n1" and refs[0]["path"] in paths)
            _require(record == _failed(result, sources=paths, diff_digest=record["diff_digest"], refs=refs))
            return dict(result, status=status, sources=list(paths), diff_digest=record["diff_digest"],
                        refs=[dict(ref) for ref in refs], reason="Diagram unavailable")
        spec, refs = record["spec"], record["refs"]
        _validate(spec, refs)
        result.update(status=status, sources=list(paths), diff_digest=record["diff_digest"],
                      refs=[dict(ref) for ref in refs])
        if status == "ready":
            result["svg"] = _svg(record["svg"], spec)
        return result
    except Exception:
        return _failed()

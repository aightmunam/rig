#!/usr/bin/env python3
"""Split src/rig/__init__.py into the rig modules and point tests/test_rig.py at them.

Usage: python3 tools/split_modules.py [--check]
"""
from __future__ import annotations

import ast
import io
import re
import symtable
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "src" / "rig"

MODULES = [
    "errors", "config", "checkout", "process", "lanes", "context", "validate",
    "probes", "teardown", "command", "run_commands", "drive_commands", "cli",
]

GROUPS = {
    "errors": "RigError ConfigError StartFailed StateError",
    "config": "verify_root cache_root private_dir docker_bin Step Probe Deps Mode Config _need _get _table "
              "_str_list _step PROBE_KEYS _probe READY_TIMEOUT _ready _env _mode_env _mode _deps _ports "
              "_max_runs _list TOP_KEYS DEFAULT_MODE _config load_config PLACEHOLDER expand",
    "checkout": "MAIN_LANE Checkout _git resolve_checkout run_name lane_name current_lane",
    "process": "port_owner process_cwd owns_port alive KILL_WAIT stop leads_group tail spawn SETUP_PID "
               "APP_PID process_started record_process recorded_process is_recorded run_step run_bounded",
    "lanes": "Phase MOVES RunState phase_name move Lane read_state write_state SLOT_STRIDE slot_ports "
             "slot_project Lease lease_slot already_up repo_lanes lane_states readable_lane_states "
             "stateless_slot slot_zero_maybe_held max_runs_reached running_setup readable_state hold_lane "
             "start_lease starting_elsewhere is_live",
    "context": "POETRY venv_path VENV_LATER placeholders app_env port_vars compose_env compose_argv "
               "compose_path compose_cmd run_ctx pick_mode",
    "validate": "_step_templates _probe_templates templates LOCAL_HOSTS URL url_problems PG_URL "
                "libpq_extra_hosts check_config invalid deps_problems slot_problems HOST_PORT "
                "PUBLISHED_PORT PORT_VAR compose_problems",
    "probes": "PROBE_TIMEOUT call_headers header_dict header_lines probe_body failing_probes not_ready",
    "teardown": "COMPOSE_TIMEOUT recover evidence_kept TeardownPlan teardown_plan tear_down",
    "command": "Result emit Group Ctx no_args Command check_owner require_up lane_slot failed_start",
    "run_commands": "check up_args up down_leftover claim launch run_dep prepare_deps reclaim record_failure "
                    "start doctor cleanup clean_lane info_args info",
    "drive_commands": "routes_args db_args url_path header_arg call_args append_proof db HTTP_TIMEOUT send "
                      "parsed SECRET_HEADER mask_headers header_block call OPENAPI_METHODS routes logs_args "
                      "wait_settle_args publish_args publish parse_queues read_queues queues wait_settle logs",
    "cli": "COMMANDS build_parser run_thoughts main cli",
}

HOME: dict[str, str] = {name: module for module, names in GROUPS.items() for name in names.split()}

LINE_LIMIT = 120


class Refusal(Exception):
    pass


def defined_names(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [n.id for target in node.targets for n in ast.walk(target) if isinstance(n, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    raise Refusal(f"line {node.lineno}: not a definition or an assignment: {ast.unparse(node)[:60]}")


def statement_start(lines: list[str], node: ast.stmt) -> int:
    start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))]) - 1
    while start > 0 and lines[start - 1].lstrip().startswith("#") and not lines[start - 1].startswith("#!"):
        start -= 1
    return start


def global_refs(text: str) -> set[str]:
    table = symtable.symtable(text, "<statement>", "exec")
    found = {s.get_name() for s in table.get_symbols() if s.is_referenced()}

    def walk(scope: symtable.SymbolTable) -> None:
        for s in scope.get_symbols():
            if s.is_referenced() and s.is_global():
                found.add(s.get_name())
        for child in scope.get_children():
            walk(child)

    for child in table.get_children():
        walk(child)
    return found


def attribute_chains(text: str) -> set[str]:
    return {f"{n.value.id}.{n.attr}" for n in ast.walk(ast.parse(text))
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}


def import_line(module: str, names: list[str]) -> str:
    line = f"from {module} import {', '.join(names)}"
    if len(line) <= LINE_LIMIT:
        return line
    return f"from {module} import (\n" + "".join(f"    {name},\n" for name in names) + ")"


class Stdlib:
    def __init__(self, nodes: list[ast.stmt]):
        self.nodes = nodes

    def lines(self, refs: set[str], chains: set[str]) -> list[str]:
        out = []
        for node in self.nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root, _, sub = alias.name.partition(".")
                    if root in refs and (not sub or alias.name in chains):
                        out.append(f"import {alias.name}")
            elif node.module != "__future__":
                used = [alias.name for alias in node.names if alias.name in refs]
                if used:
                    out.append(import_line(node.module, used))
        return out


class Statement:
    def __init__(self, node: ast.stmt, text: str, text_start: int):
        self.node = node
        self.text = text
        self.text_start = text_start
        self.names = defined_names(node)
        self.refs = global_refs(text)
        self.chains = attribute_chains(text)


def parse_source(source: Path) -> tuple[str, Stdlib, list[Statement], list[str]]:
    text = source.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    tree = ast.parse(text)
    doc = ast.get_docstring(tree, clean=False)
    if doc is None:
        raise Refusal(f"{source}: no docstring")
    imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    body = [n for n in tree.body[1:] if not isinstance(n, (ast.Import, ast.ImportFrom))]
    statements = []
    for node in body:
        start = statement_start(lines, node)
        statements.append(Statement(node, "".join(lines[start:node.end_lineno]), start))
    return doc, Stdlib(imports), statements, lines


def module_body(statements: list[Statement], order: dict[int, int]) -> str:
    parts = []
    previous = None
    for st in statements:
        if previous is not None:
            adjacent = order[id(previous)] + 1 == order[id(st)]
            gap = st.text_start - previous.node.end_lineno + 1 if adjacent else 3
            parts.append("\n" * gap)
        parts.append(st.text.rstrip("\n"))
        previous = st
    return "".join(parts) + "\n"


def split(source: Path, tests: Path, table: dict[str, str]) -> dict[Path, str]:
    doc, stdlib, statements, _ = parse_source(source)
    order = {id(st): index for index, st in enumerate(statements)}
    for st in statements:
        for name in st.names:
            if name not in table:
                raise Refusal(f"no HOME entry: {name}")
    rig_names = {name for st in statements for name in st.names}
    by_module: dict[str, list[Statement]] = {m: [] for m in MODULES}
    for st in statements:
        by_module[table[st.names[0]]].append(st)
    users: dict[str, set[str]] = {}
    out: dict[Path, str] = {}
    for module, members in by_module.items():
        own = {name for st in members for name in st.names}
        refs = set().union(*(st.refs for st in members)) if members else set()
        chains = set().union(*(st.chains for st in members)) if members else set()
        needed: dict[str, list[str]] = {}
        for name in sorted(refs & rig_names - own):
            home = table[name]
            if MODULES.index(home) >= MODULES.index(module):
                raise Refusal(f"{module} imports {name} from the later module {home}")
            needed.setdefault(home, []).append(name)
        for name in refs & rig_names:
            users.setdefault(name, set()).add(module)
        body = module_body(members, order)
        rig_lines = [import_line(f"rig.{home}", names) for home, names in sorted(needed.items())]
        if module == "cli":
            if "description=__doc__," not in body:
                raise Refusal("cli: description=__doc__ not found")
            body = body.replace("description=__doc__,", "description=rig.__doc__,")
            rig_lines.insert(0, "import rig")
        header = ["from __future__ import annotations"]
        for group in (stdlib.lines(refs, chains), rig_lines):
            if group:
                header += [""] + group
        out[source.parent / f"{module}.py"] = "\n".join(header) + "\n\n\n" + body
    out[source] = f'"""{doc}"""\nfrom rig.cli import cli\n'
    out[tests] = rewrite_tests(tests.read_text(encoding="utf-8"), table, users)
    return out


LAUNCHER = re.compile(r"'import rig\\n'(\s*)'with mock\.patch\.object\(rig, \"(\w+)\", ([^)]*)\):\\n'")


def launcher_patch(match: re.Match, users: dict[str, set[str]]) -> str:
    space, name, value = match.groups()
    modules = sorted(users.get(name, ()), key=MODULES.index)
    if not modules:
        raise Refusal(f"tests patch {name}, which no module uses")
    imports = ", ".join(f"rig.{m}" for m in modules)
    patches = f", '{space}'".join(f'mock.patch.object(rig.{m}, "{name}", {value})' for m in modules)
    return f"'import {imports}\\n'{space}'with {patches}:\\n'"


def tokens_of(text: str) -> list[tokenize.TokenInfo]:
    return list(tokenize.generate_tokens(io.StringIO(text).readline))


def offsets(text: str) -> list[int]:
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    for start, end, new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    return text


def rig_target(table: dict[str, str], name: str) -> tuple[str, str]:
    module = table[name]
    return (module, name) if module != "cli" else ("", name)


def realign(text: str, toks: list[tokenize.TokenInfo], shifts: list[tuple[tuple[int, int], int]]) -> list:
    at = offsets(text)
    edits = []
    moved: dict[int, int] = {}
    brackets: list[tuple[int, int]] = []
    previous = None
    for tok in toks:
        if brackets and previous is not None and tok.start[0] != previous.end[0] and tok.type not in (
                tokenize.NL, tokenize.COMMENT):
            line, indent = tok.start
            row, col = brackets[-1]
            delta = 0
            if indent in (col, col + 1):
                delta = moved.get(row, 0) + sum(d for (r, c), d in shifts if r == row and c < col)
            moved[line] = delta
            start = at[line - 1]
            if delta > 0:
                edits.append((start, start, " " * delta))
            elif delta < 0 and text[start:start - delta].strip() == "":
                edits.append((start, start - delta, ""))
        if tok.type == tokenize.OP and tok.string in "([{":
            brackets.append(tok.start)
        elif tok.type == tokenize.OP and tok.string in ")]}":
            brackets.pop()
        previous = tok
    return edits


def rename_clashing_locals(text: str, table: dict[str, str]) -> str:
    tree = ast.parse(text)
    at = offsets(text)
    toks = tokens_of(text)
    edits = []
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        used = {table[t.attr] for t in ast.walk(fn) if isinstance(t, ast.Attribute)
                and isinstance(t.value, ast.Name) and t.value.id == "rig" and t.attr in table}
        stored = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        for module in used & stored:
            for i, tok in enumerate(toks):
                if (tok.type == tokenize.NAME and tok.string == module and fn.lineno <= tok.start[0] <= fn.end_lineno
                        and toks[i - 1].string != "."):
                    start = at[tok.start[0] - 1] + tok.start[1]
                    edits.append((start, start + len(module), f"{module}_"))
    return apply_edits(text, edits)


def rewrite_tests(text: str, table: dict[str, str], users: dict[str, set[str]]) -> str:
    text = LAUNCHER.sub(lambda m: launcher_patch(m, users), text)
    text = rename_clashing_locals(text, table)
    at = offsets(text)
    toks = tokens_of(text)
    edits = []
    shifts: list[tuple[tuple[int, int], int]] = []
    modules: set[str] = set()
    direct: set[str] = set()
    for i, tok in enumerate(toks):
        if tok.type != tokenize.NAME:
            continue
        if tok.string == "rig" and toks[i + 1].string == "." and toks[i - 1].string != ".":
            first = i
        elif tok.string == "load_rig" and [t.string for t in toks[i + 1:i + 4]] == ["(", ")", "."]:
            first = i + 2
        else:
            continue
        name = toks[first + 2].string
        if name not in table:
            continue
        module, attr = rig_target(table, name)
        if module:
            modules.add(module)
        else:
            direct.add(attr)
        start = at[tok.start[0] - 1] + tok.start[1]
        end = at[toks[first + 2].end[0] - 1] + toks[first + 2].end[1]
        new = f"{module}.{attr}" if module else attr
        edits.append((start, end, new))
        shifts.append((tok.start, len(new) - (end - start)))
    text = apply_edits(text, edits + realign(text, toks, shifts))
    text = re.sub(r"^[ \t]*rig = load_rig\(\)\n", "", text, flags=re.M)
    text = re.sub(r"\n\ndef load_rig\(\) -> ModuleType:\n    return importlib\.import_module\(\"rig\"\)\n\n", "\n", text)
    text = text.replace("return rig, ", "return ")
    text = re.sub(r"\brig, (\w+) = self\.", r"\1 = self.", text)
    text = text.replace(", rig: ModuleType", "")
    text = re.sub(r"(self\.\w+)\(rig, ", r"\1(", text)
    for unused, pattern in (("importlib", r"^import importlib\n"), ("ModuleType", r"^from types import ModuleType\n")):
        if not re.search(rf"\b{unused}\b", re.sub(pattern, "", text, flags=re.M)):
            text = re.sub(pattern, "", text, flags=re.M)
    anchor = 'sys.path.insert(0, str(ROOT / "src"))\n'
    if anchor not in text:
        raise Refusal(f"tests: anchor not found: {anchor.strip()}")
    lines = [f"from rig import {', '.join(sorted(modules))}\n"] if modules else []
    lines += [f"from rig.cli import {', '.join(sorted(direct))}\n"] if direct else []
    text = text.replace(anchor, anchor + "".join(lines), 1)
    leftover = global_refs(text) & {"rig", "load_rig"}
    if leftover:
        raise Refusal(f"tests still use {', '.join(sorted(leftover))} as a global name")
    return text


def is_split(init: Path) -> bool:
    tree = ast.parse(init.read_text(encoding="utf-8"))
    rest = tree.body[1:]
    return (len(rest) == 1 and isinstance(rest[0], ast.ImportFrom) and rest[0].module == "rig.cli"
            and [a.name for a in rest[0].names] == ["cli"])


def check(package: Path) -> int:
    status = 0
    for index, module in enumerate(MODULES):
        tree = ast.parse((package / f"{module}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("rig."):
                other = node.module.split(".", 1)[1]
                if other in MODULES and MODULES.index(other) >= index:
                    print(f"{module} imports the later module {other}", file=sys.stderr)
                    status = 1
    return status


def main(argv: list[str]) -> int:
    init = PACKAGE / "__init__.py"
    if argv == ["--check"]:
        return check(PACKAGE)
    if argv:
        print("usage: split_modules.py [--check]", file=sys.stderr)
        return 2
    if is_split(init):
        print("already split")
        return 0
    try:
        files = split(init, ROOT / "tests" / "test_rig.py", HOME)
    except Refusal as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    for path, text in files.items():
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

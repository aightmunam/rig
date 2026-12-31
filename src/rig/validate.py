from __future__ import annotations

import re
import shlex
import subprocess
import urllib.parse
from dataclasses import fields
from pathlib import Path
from typing import get_args

from rig.checkout import Checkout
from rig.config import MAX_PORT, expand
from rig.context import placeholders, port_vars
from rig.domain.app import AppShape, CmdProbe, Config, LogProbe, Mode, Probe, Step, app_shape
from rig.domain.slots import SLOT_STRIDE, slot_ports
from rig.errors import ConfigError, RigError
from rig.lanes import Lane
from rig.process import OUTPUT_TAIL


def _step_templates(step: Step, key: str) -> list[tuple[str, str]]:
    return [(f"{key}.cwd", step.cwd), *((f"{key}.cmd[{i}]", t) for i, t in enumerate(step.cmd))]


def _probe_templates(probe: Probe, key: str) -> list[tuple[str, str]]:
    return [(f"{key}.{k}", t) for k, t in probe.templates()]


NOT_TEMPLATES = {
    "repo",
    "skill_dir",
    "venv",
    "ports",
    "compose_project",
    "compose_file",
    "compose_services",
    "ready_timeout",
    "default_mode",
    "settle_queues",
    "settle_timeout",
    "deps",
    "max_runs",
}
TOML_KEYS = {"call_header_cmd": "call.header_cmd"}


def _walk(key: str, value: object) -> list[tuple[str, str]]:
    if isinstance(value, str):
        return [(key, value)]
    if isinstance(value, Step):
        return _step_templates(value, key)
    if isinstance(value, get_args(Probe)):
        return _probe_templates(value, key)
    if isinstance(value, Mode):
        return _walk(f"{key}.env", value.env) + _walk(f"{key}.app", value.app)
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in _walk(f"{key}.{k}", v)]
    if isinstance(value, tuple):
        return [t for i, v in enumerate(value) for t in _walk(f"{key}[{i}]", v)]
    return []


def templates(cfg: Config) -> list[tuple[str, str]]:
    return [
        t
        for f in fields(cfg)
        if f.name not in NOT_TEMPLATES
        for t in _walk(TOML_KEYS.get(f.name, f.name), getattr(cfg, f.name))
    ]


LOCAL_HOSTS = {"127.0.0.1", "localhost"}
# The first branch is for an IPv6 host. Only there can the URL hold a ].
URL = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://"
    r"(?:[^\s\"',/\[\]]*\[[^\s\"',\[\]]*\][^\s\"',\]]*|[^\s\"',\]]+)"
)


def url_problems(text: str) -> list[str]:
    problems = []
    for url in URL.findall(text):
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname
        except ValueError as e:
            problems.append(f"URL {url} does not parse ({e}), use 127.0.0.1 or localhost")
            continue
        # Clients such as curl read http:///x as host x.
        if not parts.netloc and parts.scheme not in ("http", "https"):
            continue
        if host not in LOCAL_HOSTS:
            problems.append(f"host {host or '(none)'} is not local, use 127.0.0.1 or localhost")
    for host in libpq_extra_hosts(text):
        if host not in LOCAL_HOSTS and not host.startswith("/"):
            problems.append(f"host {host} is not local, use 127.0.0.1 or localhost")
    return problems


PG_URL = re.compile(r"postgres(?:ql)?(?:\+\w+)?://[^\s\"']+", re.IGNORECASE)


def libpq_extra_hosts(text: str) -> list[str]:
    """The hosts that libpq also tries.

    They are the 2nd and later hosts of the list, and host= or hostaddr= in the query.
    """
    items: list[str] = []
    for url in PG_URL.findall(text):
        rest = url.split("://", 1)[1]
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0].rsplit("@", 1)[-1]
        items += authority.split(",")[1:]
        query = rest.split("?", 1)[1].split("#", 1)[0] if "?" in rest else ""
        for key, value in urllib.parse.parse_qsl(query):
            if key in ("host", "hostaddr"):
                items += value.split(",")
    hosts = [
        i[1 : i.find("]")] if i.startswith("[") else re.sub(r"^([^:]*):\d*$", r"\1", i)
        for i in items
    ]
    return [h for h in hosts if h]


def check_config(cfg: Config, checkout: Checkout, lane: Lane, prepared: bool = True) -> list[str]:
    try:
        subs = placeholders(cfg, checkout, lane, venv=prepared or cfg.deps is None)
    except ConfigError as e:
        return [f"{e.msg} ({e.fix})"]
    return (
        port_clashes(cfg)
        + cross_key_problems(cfg)
        + deps_template_problems(cfg, subs)
        + template_problems(cfg, subs)
        + slot_problems(cfg)
    )


def port_clashes(cfg: Config) -> list[str]:
    ports = list(cfg.ports.values())
    return [
        f"ports: {port} is used by {', '.join(k for k, v in cfg.ports.items() if v == port)}"
        for port in sorted({v for v in ports if ports.count(v) > 1})
    ]


def cross_key_problems(cfg: Config) -> list[str]:
    problems = []
    if cfg.settle_queues and cfg.queues is None:
        problems.append(
            f"settle_queues: {', '.join(cfg.settle_queues)} needs a queues step to read them"
        )
    if cfg.default_mode not in cfg.modes:
        problems.append(
            f"default_mode: {cfg.default_mode} is not in modes ({', '.join(cfg.modes)})"
        )
    apps = [cfg.app, *(m.app for m in cfg.modes.values() if m.app)]
    if not cfg.ready and any(app_shape(app, cfg.ports) is AppShape.WORKER for app in apps):
        problems.append(
            "ready: an app without ports.app needs a ready probe, for example a log probe"
        )
    if cfg.compose_file and not (compose := cfg.skill_dir / cfg.compose_file).exists():
        problems.append(f"compose.file: {compose} does not exist (rig expands no placeholder here)")
    problems += [
        f"setup[{i}].name: {step.name} holds a /, and rig names the log file of the step after it"
        for i, step in enumerate(cfg.setup)
        if "/" in step.name
    ]
    # A base URL that ends in its port would take the first letters of openapi into the port.
    if re.fullmatch(r"[^/]*//[^/?#]*", cfg.base_url or "") and cfg.openapi[:1] not in "/?#":
        problems.append(f"openapi: {cfg.openapi} must start with /, it is appended to the base URL")
    kinds = (("ready", cfg.ready), ("doctor", cfg.doctor))
    if any((mode.app or cfg.app) is None for mode in cfg.modes.values()):
        problems += [
            f"{kind}: probe {p.name} reads app.log, and no app runs (add app to rig.toml)"
            for kind, probes in kinds
            for p in probes
            if isinstance(p, LogProbe) and p.log == "app.log"
        ]
    if not cfg.compose_project:
        problems += [
            f"{kind}[{i}]: probe {p.name} has a cmd, which needs compose, and rig.toml has none"
            for kind, probes in kinds
            for i, p in enumerate(probes)
            if isinstance(p, CmdProbe)
        ]
    return problems


def deps_template_problems(cfg: Config, subs: dict[str, str]) -> list[str]:
    deps_subs = {k: v for k, v in subs.items() if k != "venv"}
    problems = []
    for step in (cfg.deps.check, cfg.deps.sync) if cfg.deps else ():
        for template in (*step.cmd, step.cwd):
            try:
                expand(template, deps_subs)
            except ConfigError as e:
                problems.append(f"{step.name}: {e.msg} (deps run before the venv exists)")
    return problems


SKILL_PATH = re.compile(r"\{skill\}[^\s\"':;,]*")


def template_problems(cfg: Config, subs: dict[str, str]) -> list[str]:
    problems = []
    for key, template in templates(cfg):
        try:
            expand(template, {"base": "", **subs})
        except ConfigError as e:
            problems.append(f"{key}: {e.msg}")
            continue
        try:
            text = expand(template, subs)
        except ConfigError:
            problems.append(f"{key}: {{base}} needs ports.app or base_url in rig.toml")
            continue
        problems += [f"{key}: {p}" for p in url_problems(text)]
        if "{skill}" in template and not Path(text).exists():
            problems += [
                f"{key}: {path} does not exist in the skill dir"
                for path in (expand(t, subs) for t in SKILL_PATH.findall(template))
                if not Path(path).exists()
            ]
    return problems


def invalid(config: Config, problems: list[str]) -> RigError:
    return RigError(
        f"rig.toml for {config.repo} has {len(problems)} problem(s):\n  " + "\n  ".join(problems),
        f"edit {config.skill_dir / 'rig.toml'}, then run rig check again",
    )


def deps_problems(cfg: Config, checkout: Checkout, lane: Lane) -> list[str]:
    if cfg.deps is None:
        return []
    ctx = placeholders(cfg, checkout, lane, venv=False)
    step = cfg.deps.check
    argv, cwd = [expand(t, ctx) for t in step.cmd], expand(step.cwd, ctx)
    try:
        r = subprocess.run(
            argv, check=False, cwd=cwd, capture_output=True, text=True, errors="replace"
        )
    except OSError as e:
        return [f"deps.check: {shlex.join(argv)} did not start: {e}"]
    if r.returncode == 0:
        return []
    out = (r.stdout + r.stderr).strip()[-(OUTPUT_TAIL // 2) :]
    return [
        f"deps.check: {shlex.join(argv)} exited {r.returncode} in {cwd}"
        + (f"\n{out}" if out else "")
    ]


def slot_problems(cfg: Config) -> list[str]:
    if cfg.max_runs == 1:
        return []
    top = cfg.max_runs - 1
    problems = [
        f"ports.{k}: port {p} of slot {top} is above {MAX_PORT} (lower it, or lower max_runs)"
        for k, p in slot_ports(cfg, top).items()
        if p > MAX_PORT
    ]
    span = max(cfg.ports.values(), default=0) - min(cfg.ports.values(), default=0)
    if span >= SLOT_STRIDE:
        problems.append(
            f"ports span {span}, must be under {SLOT_STRIDE} (slot ports step by {SLOT_STRIDE})"
        )
    if cfg.compose_file and (compose := cfg.skill_dir / cfg.compose_file).is_file():
        problems += compose_problems(
            cfg.compose_file, compose.read_text(encoding="utf-8"), set(port_vars(cfg.ports))
        )
    return problems


HOST_PORT = re.compile(
    r"(?<![\d.:\]-])(?:\d{1,3}(?:\.\d{1,3}){3}:|\[[0-9A-Fa-f:.]*\]:)?(\d{2,5})(?:-\d{2,5})?:\d+"
)
PUBLISHED_PORT = re.compile(r"^\s*-?\s*published\s*:\s*[\"']?(\d+)")
PORT_VAR = re.compile(r"\$\{(VERIFY_\w+_PORT)\b")


def compose_problems(name: str, text: str, rig_vars: set[str]) -> list[str]:
    uncommented = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    problems = [
        f"{name}: {var} is not set by rig (rig sets {', '.join(sorted(rig_vars))})"
        for var in dict.fromkeys(PORT_VAR.findall(uncommented))
        if var not in rig_vars
    ]
    ports_indent = None
    for line in text.splitlines():
        body = line.split("#", 1)[0]
        if not body.strip():
            continue
        indent = len(body) - len(body.lstrip())
        if ports_indent is not None and (
            indent < ports_indent or indent == ports_indent and not body.lstrip().startswith("-")
        ):
            ports_indent = None
        if m := re.match(r"\s*ports\s*:(.*)", body):
            ports_indent, body = indent, m.group(1)
        hosts = (
            HOST_PORT.findall(body) if ports_indent is not None else []
        ) + PUBLISHED_PORT.findall(body)
        problems += [
            f"{name}: host port {p} is fixed, "
            f"so a second run clashes (use ${{VERIFY_<KEY>_PORT:-{p}}})"
            for p in hosts
        ]
        if re.match(r"\s*container_name\s*:", body):
            problems.append(f"{name}: container_name is fixed, so a second run clashes (remove it)")
    return problems

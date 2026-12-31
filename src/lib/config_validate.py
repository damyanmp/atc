"""`atc config validate` — read config.yaml without starting anything.

The two ways config goes wrong are both silent: a key atc doesn't recognise
is dropped without a word (`notifiy:` instead of `notify:`), and a secret
reference that isn't in the keyring only surfaces as a `Secret needed:`
prompt in the middle of some unrelated command.

How unknown keys are found: rather than keep a second hand-written schema
that drifts from `config.build_config`, the parsed YAML is wrapped in
dicts/lists that record every key the loader reads or asks for, and
`build_config` is run on it with a secret resolver that never touches the
keyring. Any key in the file the loader never looked at is unknown; the
keys it asked for at the same level are the suggestions. A mapping the
loader iterates (`ssh.guest_users`) is free-form and never flagged.

Never prints or stores a secret value — findings name the key path only.
"""
from __future__ import annotations

import difflib
import os
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

KEYCHAIN_PREFIX = "keychain:"


# ── tracking containers ──────────────────────────────────────────────────────

class _Tracker:
    def __init__(self) -> None:
        self.asked: dict[str, set[str]] = {}     # path -> keys the loader asked for
        self.read: set[tuple[str, str]] = set()  # (path, key) actually read
        self.freeform: set[str] = set()          # mappings the loader iterated
        self.last_path = ""                      # most recent key read (for error context)

    def ask(self, path: str, key: object) -> None:
        self.asked.setdefault(path, set()).add(str(key))

    def touch(self, path: str, key: object) -> None:
        self.ask(path, key)
        self.read.add((path, str(key)))
        self.last_path = _join(path, key)


def _join(path: str, key: object) -> str:
    return f"{path}.{key}" if path else str(key)


class MissingKey(KeyError):
    """A required key the loader indexed directly (`raw["host"]`) isn't there."""

    def __init__(self, path: str, key: str) -> None:
        super().__init__(_join(path, key))
        self.parent = path
        self.key = key


class TrackedDict(dict):
    def __init__(self, data: dict, path: str, tracker: _Tracker) -> None:
        super().__init__()
        self._path = path
        self._t = tracker
        for k, v in data.items():
            super().__setitem__(k, _wrap(v, _join(path, k), tracker))

    def __getitem__(self, key):
        self._t.touch(self._path, key)
        try:
            return super().__getitem__(key)
        except KeyError:
            raise MissingKey(self._path, str(key)) from None

    def get(self, key, default=None):
        self._t.touch(self._path, key)
        return super().get(key, default)

    def __contains__(self, key) -> bool:
        self._t.ask(self._path, key)
        return super().__contains__(key)

    def _iterated(self) -> None:
        self._t.freeform.add(self._path)

    def __iter__(self):
        self._iterated()
        return super().__iter__()

    def keys(self):
        self._iterated()
        return super().keys()

    def items(self):
        self._iterated()
        return super().items()

    def values(self):
        self._iterated()
        return super().values()

    def raw_items(self):
        """Items without marking the mapping free-form (for the report walk)."""
        return dict.items(self)


class TrackedList(list):
    def __init__(self, data: list, path: str, tracker: _Tracker) -> None:
        super().__init__(_wrap(v, f"{path}[{i}]", tracker) for i, v in enumerate(data))


def _wrap(v, path: str, tracker: _Tracker):
    if isinstance(v, dict):
        return TrackedDict(v, path, tracker)
    if isinstance(v, list):
        return TrackedList(v, path, tracker)
    return v


# ── YAML line numbers ────────────────────────────────────────────────────────

def _key_lines(node, path: str = "", out: dict[str, int] | None = None) -> dict[str, int]:
    """Map dotted key paths (`pihole[1].password`) to 1-based line numbers."""
    if out is None:
        out = {}
    if isinstance(node, yaml.MappingNode):
        for k_node, v_node in node.value:
            key = k_node.value
            p = _join(path, key)
            out[p] = k_node.start_mark.line + 1
            _key_lines(v_node, p, out)
    elif isinstance(node, yaml.SequenceNode):
        for i, item in enumerate(node.value):
            p = f"{path}[{i}]"
            out[p] = item.start_mark.line + 1
            _key_lines(item, p, out)
    return out


# ── report ───────────────────────────────────────────────────────────────────

@dataclass
class Finding:
    level: str              # "error" | "warning" | "info"
    path: str               # dotted key path, "" for the file itself
    message: str
    hint: str = ""
    line: int | None = None


@dataclass
class Section:
    name: str
    status: str             # "ok" | "not set" | "error" | "not checked"
    detail: str = ""


@dataclass
class Report:
    config_path: str
    resolved_by: str
    sections: list[Section] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> int:
        return sum(1 for f in self.findings if f.level == "error")

    @property
    def warnings(self) -> int:
        return sum(1 for f in self.findings if f.level == "warning")

    def exit_code(self, strict: bool = False) -> int:
        if self.errors or (strict and self.warnings):
            return 1
        return 0

    def to_dict(self) -> dict:
        return {
            "config_path": self.config_path,
            "resolved_by": self.resolved_by,
            "summary": {
                "errors": self.errors,
                "warnings": self.warnings,
                "info": sum(1 for f in self.findings if f.level == "info"),
            },
            "sections": [asdict(s) for s in self.sections],
            "findings": [asdict(f) for f in self.findings],
        }


def _describe(value) -> str:
    if isinstance(value, list):
        return f"{len(value)} entr{'y' if len(value) == 1 else 'ies'}"
    if isinstance(value, dict):
        return f"{len(value)} key{'' if len(value) == 1 else 's'}"
    if value is None:
        return "empty"
    return "set"


def _suggest(key: str, candidates: set[str]) -> str:
    m = difflib.get_close_matches(key, sorted(candidates), n=1, cutoff=0.75)
    return f'did you mean "{m[0]}"?' if m else ""


def validate(
    config_path: Path,
    resolved_by: str,
    keyring_names: set[str] | None = None,
) -> Report:
    """Validate one config.yaml. `keyring_names` is the set of secret names
    the keyring index holds (None = don't check references against it)."""
    from config import build_config

    rep = Report(config_path=str(config_path), resolved_by=resolved_by)

    if not config_path.exists():
        rep.findings.append(Finding("error", "", f"no config.yaml at {config_path}",
                                    hint="atc init, or copy config.yaml.example"))
        return rep

    text = config_path.read_text()
    try:
        node = yaml.compose(text)
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        rep.findings.append(Finding("error", "", f"YAML does not parse: {getattr(e, 'problem', None) or e}",
                                    line=(mark.line + 1) if mark else None))
        return rep
    if data is None:
        data = {}
    if not isinstance(data, dict):
        rep.findings.append(Finding("error", "", "top level must be a mapping of sections"))
        return rep
    lines = _key_lines(node) if node is not None else {}

    def line_of(path: str) -> int | None:
        p = path
        while p:
            if p in lines:
                return lines[p]
            p = p.rsplit(".", 1)[0] if "." in p else ""
        return None

    # ── run the real loader on tracked data ──────────────────────────────────
    t = _Tracker()
    tracked = TrackedDict(data, "", t)
    secrets: list[tuple[str, str]] = []   # (path, raw value) — value never leaves this function

    def record_secret(raw_value, key_hint: str):
        secrets.append((t.last_path, raw_value if isinstance(raw_value, str) else ""))
        return raw_value

    failed_at: str | None = None
    try:
        build_config(tracked, config_path, record_secret)
    except MissingKey as e:
        failed_at = e.parent.split(".")[0].split("[")[0]
        rep.findings.append(Finding(
            "error", e.parent or e.key,
            f'missing required key "{e.key}"' + (f" in {e.parent}" if e.parent else ""),
            line=line_of(e.parent) if e.parent else None,
        ))
    except yaml.YAMLError:
        # a sidecar (guest_users.yaml / guest_update_cmds.yaml) the ssh block
        # reads didn't parse — reported with its file name further down
        failed_at = "ssh"
    except (ValueError, TypeError, AttributeError) as e:
        where = t.last_path
        failed_at = where.split(".")[0].split("[")[0] if where else ""
        rep.findings.append(Finding("error", where, f"invalid value: {e}", line=line_of(where)))

    # Sections the loader never reached because it stopped early aren't judged.
    reached = {p.split(".")[0].split("[")[0] for p, _ in t.read} | {
        k for p, ks in t.asked.items() if p == "" for k in ks}
    known_sections = t.asked.get("", set())

    # ── sections table ───────────────────────────────────────────────────────
    for name in sorted(set(data) | known_sections):
        if name not in data:
            rep.sections.append(Section(name, "not set"))
        elif failed_at is not None and name == failed_at:
            rep.sections.append(Section(name, "error", _describe(data[name])))
        elif failed_at is not None and name not in reached:
            rep.sections.append(Section(name, "not checked", "loader stopped at an earlier error"))
        elif name not in known_sections:
            rep.sections.append(Section(name, "unknown", _describe(data[name])))
        else:
            rep.sections.append(Section(name, "ok", _describe(data[name])))

    # ── unknown keys ─────────────────────────────────────────────────────────
    def walk(obj, path: str) -> None:
        if isinstance(obj, TrackedDict):
            if path in t.freeform:
                return
            for k, v in obj.raw_items():
                p = _join(path, k)
                top = p.split(".")[0].split("[")[0]
                if failed_at is not None and (top not in reached or top == failed_at):
                    continue   # the loader never finished reading this section
                if (path, str(k)) in t.read:
                    walk(v, p)
                    continue
                asked = t.asked.get(path, set())
                if str(k) in asked:
                    # asked with `in` but never read — the loader knows it
                    continue
                if path == "":
                    msg = f'unknown section "{k}" — atc ignores it'
                else:
                    msg = f'unknown key "{k}" in {path} — atc ignores it'
                rep.findings.append(Finding("warning", p, msg, hint=_suggest(str(k), asked), line=line_of(p)))
        elif isinstance(obj, TrackedList):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]")

    walk(tracked, "")

    # ── secrets ──────────────────────────────────────────────────────────────
    plaintext = 0
    for path, value in secrets:
        if not value:
            continue
        if value.startswith(KEYCHAIN_PREFIX):
            name = value[len(KEYCHAIN_PREFIX):]
            if keyring_names is not None and name not in keyring_names:
                rep.findings.append(Finding(
                    "error", path, f'secret "{name}" is not in the keyring — atc will stop and prompt for it',
                    hint=f"atc secrets set {name}", line=line_of(path)))
        else:
            plaintext += 1
            rep.findings.append(Finding(
                "warning", path, "plaintext secret in config.yaml",
                hint=f"atc secrets set <name>, then set {path.rsplit('.', 1)[-1]}: keychain:<name>",
                line=line_of(path)))

    # ── deprecations ─────────────────────────────────────────────────────────
    bz = data.get("beszel")
    if isinstance(bz, dict):
        has_key = bool(bz.get("api_key"))
        has_login = bool(bz.get("email")) and bool(bz.get("password"))
        if has_login and not has_key:
            rep.findings.append(Finding(
                "warning", "beszel.password", "email/password auth is deprecated (removal planned in 0.8.0)",
                hint="create an API key in Beszel > Settings > API Keys, set beszel.api_key, "
                     "then remove email/password",
                line=line_of("beszel.password")))
        elif has_login and has_key:
            rep.findings.append(Finding(
                "info", "beszel.password", "api_key is used; email/password are ignored and can be removed",
                line=line_of("beszel.password")))

    # ── file permissions ─────────────────────────────────────────────────────
    if os.name == "posix":
        mode = stat.S_IMODE(config_path.stat().st_mode)
        if mode & 0o077:
            rep.findings.append(Finding(
                "warning" if plaintext else "info", "",
                f"config.yaml is readable by other users (mode {mode:o})"
                + (" and holds plaintext secrets" if plaintext else ""),
                hint=f"chmod 600 {config_path}"))

    # ── sidecars that follow config.yaml ─────────────────────────────────────
    for side in ("guest_users.yaml", "guest_update_cmds.yaml"):
        sp = config_path.parent / side
        if not sp.exists():
            continue
        try:
            sd = yaml.safe_load(sp.read_text())
        except yaml.YAMLError as e:
            rep.findings.append(Finding("error", side, f"{side} does not parse: {e}"))
            continue
        if sd is not None and not isinstance(sd, dict):
            rep.findings.append(Finding("error", side, f"{side} must be a mapping of guest name → value"))
        else:
            rep.sections.append(Section(side, "ok", _describe(sd or {})))

    order = {"error": 0, "warning": 1, "info": 2}
    rep.findings.sort(key=lambda f: (order[f.level], f.line or 0))
    return rep

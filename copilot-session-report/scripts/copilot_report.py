#!/usr/bin/env python3
"""Measures GitHub Copilot sessions (CLI and VS Code) and produces HTML reports, for a month or one session.

Python 3.9+, no dependencies. Copilot's logs are read, never modified. Pull requests are read with gh
(GitHub), merge requests with glab (GitLab).

  python copilot_report.py list           [--month YYYY-MM | --all] [--project P] [--search T] [--sort date|human|prompts]
  python copilot_report.py find           [WORD ...] [--period P] [--project P] [--git] [--limit N]
  python copilot_report.py extract        ID [--all-turns]
  python copilot_report.py deep-dive      ID [--phase N]
  python copilot_report.py doctor
  python copilot_report.py check-reviews  [ID | --month YYYY-MM]
  python copilot_report.py annotate       ID --file note.json
  python copilot_report.py annotate-month YYYY-MM --file note.json
  python copilot_report.py report         [--month YYYY-MM | --session ID] [--output file.html]
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

USD_PER_CREDIT = 0.01          # GitHub public price: 1 AI credit = 0.01 USD
NANO = 1_000_000_000           # 1 credit = 1e9 nano-AIU in the logs
COMMIT_MARGIN = timedelta(minutes=30)
STATUSES = {"done": "Done", "partial": "Partial", "abandoned": "Abandoned"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]
DEFAULT_CONFIG = {
    "name": "",                 # shown at the top of the report
    "pause_cap_min": 10,        # maximum time counted between a response and the next prompt
    "hourly_rate_eur": None,    # optional: values the estimated time saved in euros
    "eur_per_usd": None,        # optional: required with hourly_rate_eur
    "hours_per_day": 8,         # converts estimates given in days or weeks
    "days_per_week": 5,
    "estimate_check_ratio": 20,
    "gitlab_hosts": [],         # self-hosted GitLab servers whose name does not contain "gitlab", e.g. "git.acme.be"  # an estimate above this many times the human time is checked with the user
}
ESTIMATE_CHECK_MIN = 240        # below 4 h, an estimate cannot swing a month: not checked however high the ratio
# Estimates of the time without Copilot: the user answers in hours, days or weeks, the script converts.
ESTIMATE_UNITS = {"minutes": ("min", "mins", "minute", "minutes"), "hours": ("h", "hr", "hrs", "hour", "hours"),
                  "days": ("d", "day", "days"), "weeks": ("w", "wk", "wks", "week", "weeks")}
UNIT_NAMES = {alias: unit for unit, aliases in ESTIMATE_UNITS.items() for alias in aliases}


# --------------------------------------------------------------------------- helpers

def copilot_dir() -> Path:
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def data_dir() -> Path:
    return Path(os.environ.get("COPILOT_REPORT_HOME") or copilot_dir() / "session-report")


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        sys.exit(f"Invalid JSON file: {path} ({e})")


def write_json(path: Path, content) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_config() -> dict:
    path = data_dir() / "config.json"
    if not path.exists():
        write_json(path, DEFAULT_CONFIG)
    config = {**DEFAULT_CONFIG, **read_json(path, {})}
    for key in ("pause_cap_min", "hourly_rate_eur", "eur_per_usd", "hours_per_day", "days_per_week", "estimate_check_ratio"):
        v = config[key]
        if v is None and key in ("hourly_rate_eur", "eur_per_usd"):
            continue
        if number(v) is None or v <= 0:
            sys.exit(f'config.json: "{key}" must be a positive number.')
    if not (isinstance(config["gitlab_hosts"], list) and all(isinstance(h, str) for h in config["gitlab_hosts"])):
        sys.exit('config.json: "gitlab_hosts" must be a list of host names, for example ["git.acme.be"].')
    if config["hours_per_day"] > 24 or config["days_per_week"] > 7:
        sys.exit('config.json: "hours_per_day" must be 24 at most and "days_per_week" 7 at most.')
    return config


def parse_estimate(v):
    """Reads "3 days", "1.5 h", {"value": 2, "unit": "weeks"}. Returns ((value, unit), None) or (None, error)."""
    if isinstance(v, dict):
        value, unit = v.get("value"), v.get("unit")
    elif isinstance(v, str):
        m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([A-Za-z]+)\.?\s*", v)
        if not m:
            return None, "a single value and a unit, for example \"3 days\""
        value, unit = float(m.group(1).replace(",", ".")), m.group(2)
    else:
        return None, "a value with a unit (hours, days or weeks)"
    unit = UNIT_NAMES.get(str(unit).lower())
    if number(value) is None or unit is None:
        return None, "a positive number with the unit minutes, hours, days or weeks"
    return (int(value) if float(value).is_integer() else value, unit), None


def estimate(note: dict):
    """(value, unit) of the time the work would have taken without Copilot, or None."""
    e = note.get("time_without_copilot")
    if isinstance(e, dict) and number(e.get("value")) is not None and e.get("unit") in ESTIMATE_UNITS:
        return e["value"], e["unit"]
    if number(note.get("time_without_copilot_min")) is not None:   # notes saved before units were supported
        return note["time_without_copilot_min"], "minutes"
    return None


def estimate_minutes(note: dict, config: dict):
    e = estimate(note)
    if e is None:
        return None
    hours = {"minutes": 1 / 60, "hours": 1, "days": config["hours_per_day"],
             "weeks": config["hours_per_day"] * config["days_per_week"]}[e[1]]
    return e[0] * hours * 60


def estimate_check(note: dict, human_min: float, config: dict):
    """Why an estimate looks doubtful and must be confirmed by the user, or None. Never suggests a value."""
    if not note or note.get("status") == "abandoned" or note.get("estimate_confirmed"):
        return None
    without = estimate_minutes(note, config)
    if without is None:
        return None
    if without < human_min:
        return (f"{estimate_text(note)} without Copilot is less than the {duration(human_min)} of human time "
                "measured: the time saved will be negative. Check the value and the unit.")
    ratio = config["estimate_check_ratio"]
    if without >= ESTIMATE_CHECK_MIN and without > ratio * max(human_min, 1):
        return (f"{estimate_text(note)} without Copilot is more than {qty(ratio)} times the {duration(human_min)} "
                "of human time measured. Check that it is working time for this result only.")
    return None


def estimate_text(note: dict) -> str:
    value, unit = estimate(note)
    return f"{qty(value)} {unit[:-1] if value == 1 else unit}"


def load_notes() -> dict:
    notes = read_json(data_dir() / "annotations.json", {})
    notes.setdefault("sessions", {})
    notes.setdefault("months", {})
    return notes


def as_dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def iso_date(v):
    if not isinstance(v, str):
        return None
    # Python 3.9/3.10 only accept 3 or 6 decimals and no Z suffix
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", v.strip())
    if not m:
        return None
    tz = m.group(3) or "Z"
    tz = "+00:00" if tz == "Z" else tz if ":" in tz else tz[:3] + ":" + tz[3:]
    frac = ((m.group(2) or "") + "000000")[:6]
    return datetime.fromisoformat(f"{m.group(1)}.{frac}{tz}")


def ms_date(v):
    if number(v) is None or v == 0:
        return None
    try:
        return datetime.fromtimestamp(v / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


# Prompts may be written in English or French: both are detected.
SECRETS = [
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(-----END [^-]*PRIVATE KEY-----|\Z)", re.S), "[PRIVATE KEY]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{15,}|sk-[\w-]{16,}|"
                r"xox[abprs]-[\w-]{10,}|AKIA[0-9A-Z]{16}|AIza[\w-]{30,})"), "[SECRET]"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"), "[TOKEN]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{12,}"), r"\1 [SECRET]"),
    (re.compile(r"(\w+://[^\s:/@]+):[^\s@]+@"), r"\1:[SECRET]@"),
    (re.compile(r"""(?i)([\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|account[_-]?key|mot de passe)[\w-]*"""
                r"""["']?\s*(?:[:=]|\s+(?:is|est)\s+)\s*)("[^"]*"|'[^']*'|[^\s;,"']+)"""), r"\1[SECRET]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
]


def mask(text: str) -> str:
    for pattern, repl in SECRETS:
        text = pattern.sub(repl, text)
    return text


def truncate(text: str, n: int) -> str:
    text = text.strip()
    return text if len(text) <= n else text[:n].rstrip() + " […]"


# --------------------------------------------------------------------------- model

class Session:
    def __init__(self, sid: str, source: str):
        self.id, self.source = sid, source
        self.session_start = None
        self.folder = None              # working directory, if known
        self.branches: set = set()
        self.turns: list = []           # a turn = one human prompt and the agent's work
        self.credits: list = []         # [(date, credits)]
        self.credits_complete = True
        self.models: dict = {}
        self.unknown_ends = 0
        self.repo = None                # "owner/name" repository given by the CLI

    def add_turn(self, start, prompt):
        self.turns.append({"start": start, "end": start, "prompt": prompt or "",
                           "waits": [], "files": [], "commands": [], "failed": [],
                           # what the agent did and said: [{"verb", "target", "ok", "added", "removed"}], texts
                           "actions": [], "replies": [], "intents": [], "plans": []})

    @property
    def start(self):
        return self.turns[0]["start"]

    @property
    def end(self):
        return max(t["end"] for t in self.turns)

    @property
    def project(self):
        if self.repo:
            return self.repo.rstrip("/").split("/")[-1]
        if self.folder:
            return re.split(r"[\\/]", self.folder.rstrip("\\/"))[-1] or self.folder
        return "No project"

    def human_intervals(self, cap: timedelta) -> list:
        """Human time: reading and writing before each prompt, and answers to the agent's requests."""
        res, previous = [], self.session_start
        for t in self.turns:
            if previous and t["start"] > previous:
                res.append((max(previous, t["start"] - cap), t["start"]))
            for a, b in t["waits"]:
                res.append((max(a, b - cap), b))
            previous = t["end"]
        return res

    def agent_intervals(self) -> list:
        res = []
        for t in self.turns:
            cursor = t["start"]
            for a, b in merge(t["waits"]):
                if a > cursor:
                    res.append((cursor, a))
                cursor = max(cursor, b)
            if t["end"] > cursor:
                res.append((cursor, t["end"]))
        return res


def merge(intervals: list) -> list:
    res: list = []
    for a, b in sorted(intervals):
        if res and a <= res[-1][1]:
            res[-1] = (res[-1][0], max(res[-1][1], b))
        elif b > a:
            res.append((a, b))
    return res


def minutes(intervals: list, period=None) -> float:
    total = 0.0
    for a, b in merge(intervals):
        if period:
            a, b = max(a, period[0]), min(b, period[1])
        if b > a:
            total += (b - a).total_seconds() / 60
    return total


def period_credits(s: Session, period=None):
    """Credits in the period, or None if Copilot recorded none for the session."""
    if not s.credits:
        return None
    return sum(c for d, c in s.credits if not period or period[0] <= d < period[1])


# --------------------------------------------------------------------------- reading: Copilot CLI

QUESTION_TOOLS = {"ask_user", "exit_plan_mode"}


def files_and_commands(args) -> tuple:
    files, commands = [], []
    if isinstance(args, str):
        files += re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", args, re.M)
    elif isinstance(args, dict):
        for key in ("input", "patch"):
            if isinstance(args.get(key), str):
                files += re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", args[key], re.M)
        if isinstance(args.get("command"), str):
            commands.append(args["command"])
    return files, commands


# Tool names of Copilot CLI and VS Code, grouped by what the agent was doing.
TOOL_VERBS = [
    ("intent", r"report_intent"),
    ("plan", r"exit_plan_mode|plan"),
    ("todo", r"todo"),
    ("delegate", r"^task$|subagent|delegate|^agent"),
    ("ask", r"ask_user|ask_question|askquestions"),
    ("edit", r"edit|str_replace|replace_string|insert|apply_patch|write|create|new_file|notebook"),
    ("run", r"bash|powershell|shell|terminal|run_in|^run|execute|command"),
    ("search", r"grep|glob|search|find|rg|list_code_usages|usages|list_dir|^ls"),
    ("read", r"view|read|get_file|open_file|cat|problems|changes|get_errors"),
    ("fetch", r"fetch|web|http|url|browser"),
]
TOOL_VERBS = [(v, re.compile(r, re.I)) for v, r in TOOL_VERBS]
TARGET_KEYS = ("path", "file_path", "filePath", "filepath", "dirPath", "pattern", "query", "regex", "command",
               "url", "urls", "description", "intent", "summary", "title", "prompt", "question")


def lines(text) -> int:
    return len(text.splitlines()) if isinstance(text, str) and text else 0


def todo_text(v) -> str:
    """A todo list given as text or as items with a title and a status."""
    if isinstance(v, str):
        return v
    items = []
    for x in v if isinstance(v, list) else []:
        x = as_dict(x)
        title = x.get("title") or x.get("content") or x.get("description")
        if isinstance(title, str):
            items.append(f"[{x.get('status') or ''}] {title}")
    return "\n".join(items)


def tool_action(name: str, args) -> dict:
    """What a tool call did, in one line: verb, target, size of the change. Never its output."""
    a = args if isinstance(args, dict) else {}
    if isinstance(args, str):
        try:
            a = as_dict(json.loads(args))       # VS Code stores the arguments as JSON text
        except ValueError:
            a = {"input": args}
    if name == "str_replace_editor" and a.get("command") == "view":
        verb = "read"
    else:
        verb = next((v for v, r in TOOL_VERBS if r.search(name)), name or "tool")
    target = next((a[k] for k in TARGET_KEYS if isinstance(a.get(k), (str, list)) and a.get(k)), "")
    if isinstance(target, list):
        target = ", ".join(str(x) for x in target[:5])
    act = {"verb": verb, "tool": name, "target": target, "ok": None, "added": 0, "removed": 0, "text": ""}
    if verb == "edit":
        patch = a.get("input") or a.get("patch")
        if isinstance(patch, str) and "*** " in patch:
            body = [x for x in patch.splitlines() if not x.startswith("***")]
            act["added"] = sum(x.startswith("+") for x in body)
            act["removed"] = sum(x.startswith("-") for x in body)
            act["target"] = act["target"] if act["target"] != patch else ", ".join(
                re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", patch, re.M))
        else:
            act["added"] = lines(a.get("new_str") or a.get("newString") or a.get("file_text") or a.get("content")
                                 or a.get("code") or a.get("text"))
            act["removed"] = lines(a.get("old_str") or a.get("oldString"))
    elif verb in ("plan", "todo", "delegate", "intent"):
        act["text"] = (todo_text(a.get("todos") or a.get("todoList")) if verb == "todo" else
                       next((a[k] for k in ("plan", "summary", "prompt", "description", "intent", "content")
                             if isinstance(a.get(k), str)), ""))
    return act


def read_cli(path: Path, ids: set, seen_calls: set):
    s = Session(path.parent.name, "Copilot CLI")
    waits: dict = {}
    calls: dict = {}                    # toolCallId -> (turn, commands, action), to spot failed calls
    total, base, call_sum = 0.0, 0.0, 0.0
    has_calls = foreign_calls = False
    last_cumulative = last_response = None

    def count(value, when):
        nonlocal total
        if value > total + 1e-9 or not s.credits:
            s.credits.append((when, max(0.0, value - total)))
            total = max(total, value)

    try:
        stream = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with stream:
        for line in stream:
            try:
                ev = json.loads(line)
            except ValueError:
                continue                # truncated line (session in progress, crash)
            if not isinstance(ev, dict):
                continue
            kind, data, when = str(ev.get("type") or ""), as_dict(ev.get("data")), iso_date(ev.get("timestamp"))
            if when is None:
                continue
            turn = s.turns[-1] if s.turns else None

            if kind in ("session.start", "session.resume", "session.context_changed"):
                ctx = as_dict(data.get("context")) or data
                if kind == "session.start":
                    s.session_start = s.session_start or when
                s.folder = s.folder or ctx.get("gitRoot") or ctx.get("cwd")
                s.repo = s.repo or (ctx.get("repository") if isinstance(ctx.get("repository"), str) else None)
                if isinstance(ctx.get("branch"), str):
                    s.branches.add(ctx["branch"])

            elif kind == "user.message":
                # "source" marks a message injected by a skill or agent, not typed by the human
                origin = data.get("source")
                if ev.get("agentId") or (isinstance(origin, str) and origin not in ("", "user")):
                    if turn:
                        turn["end"] = max(turn["end"], when)
                    continue
                s.add_turn(when, data.get("content") if isinstance(data.get("content"), str) else "")

            elif kind.startswith("permission."):
                rid = data.get("requestId")
                if kind == "permission.requested":
                    waits[rid] = when
                elif rid in waits and turn:
                    turn["waits"].append((waits.pop(rid), when))

            elif kind.startswith(("assistant.", "tool.execution_")):
                if turn:
                    turn["end"] = max(turn["end"], when)
                if kind == "assistant.message":
                    last_response = when
                    if turn and isinstance(data.get("content"), str) and data["content"].strip():
                        turn["replies"].append(data["content"])
                        turn["actions"].append({"verb": "says", "text": data["content"]})
                    if isinstance(data.get("model"), str):
                        s.models[data["model"]] = s.models.get(data["model"], 0) + 1
                if kind == "tool.execution_start" and turn:
                    name, args = str(data.get("toolName") or ""), data.get("arguments")
                    if name in QUESTION_TOOLS:
                        waits[data.get("toolCallId")] = when
                    f, c = files_and_commands(args)
                    if name in ("edit", "create", "str_replace_editor", "write", "str_replace", "insert"):
                        a = as_dict(args)
                        is_view = a.get("command") == "view"
                        p = a.get("path") or a.get("file_path") or a.get("filePath")
                        f, c = ([p] if isinstance(p, str) and not is_view else []), []
                    turn["files"] += f
                    turn["commands"] += c
                    act = tool_action(name, args)
                    turn["actions"].append(act)
                    if act["verb"] == "intent" and act["text"]:
                        turn["intents"].append(act["text"])
                    elif act["verb"] in ("plan", "todo") and act["text"]:
                        turn["plans"].append(act["text"])
                    calls[data.get("toolCallId")] = (turn, c, act)
                elif kind == "tool.execution_complete":
                    if turn and data.get("toolCallId") in waits:
                        turn["waits"].append((waits.pop(data["toolCallId"]), when))
                    done = calls.pop(data.get("toolCallId"), None)
                    if done and isinstance(data.get("success"), bool):   # field name not yet checked on real logs
                        done[2]["ok"] = data["success"]
                        if not data["success"]:
                            done[0]["failed"] += done[1]

            if kind == "session.usage_record":
                u = as_dict(data.get("usage"))
                if isinstance(u.get("model"), str):
                    s.models[u["model"]] = s.models.get(u["model"], 0) + 1
                if u.get("isByok") or data.get("isByok"):
                    continue
                origin = data.get("sourceSessionId") or u.get("sourceSessionId") or s.id
                seq = data.get("sequence") or u.get("sequence")
                key = (origin, seq) if seq else (s.id, u.get("apiCallId") or ev.get("id"))
                if origin != s.id and origin in ids:
                    foreign_calls = True    # call copied from another session: counted there
                    continue
                if key in seen_calls:
                    continue
                seen_calls.add(key)
                n = number(as_dict(u.get("copilotUsage")).get("totalNanoAiu"))
                if n is None:
                    s.credits_complete = False
                    continue
                if not has_calls:
                    has_calls, base = True, total
                call_sum += n / NANO
                count(base + call_sum, when)
                last_cumulative = when

            elif kind in ("session.usage_checkpoint", "session.shutdown") and not foreign_calls:
                n = number(data.get("totalNanoAiu"))
                if n is None:           # otherwise, sum of the per-model totals
                    values = [number(as_dict(m).get("totalNanoAiu")) for m in as_dict(data.get("modelMetrics")).values()]
                    values = [v for v in values if v is not None]
                    n = sum(values) if values else None
                if n is not None:       # cumulative value since the session started
                    count(n / NANO, when)
                    last_cumulative = when

    if not s.turns:
        return None
    if last_response and last_cumulative and last_response > last_cumulative + timedelta(minutes=1):
        s.credits_complete = False
    return s


# --------------------------------------------------------------------------- reading: VS Code

def vscode_dirs() -> list:
    if os.environ.get("COPILOT_REPORT_VSCODE"):
        return [Path(os.environ["COPILOT_REPORT_VSCODE"])]
    if sys.platform == "win32":
        root = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return [root / v / "User" for v in ("Code", "Code - Insiders")]


def uri_path(uri) -> str | None:
    if not isinstance(uri, str) or not uri.startswith("file:"):
        return None                     # remote workspace (WSL, SSH, container): no local folder
    p = unquote(urlparse(uri).path)
    return p[1:] if re.match(r"^/[A-Za-z]:", p) else p


def replay(path: Path):
    """VS Code stores a session as an initial state followed by changes."""
    root = None
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                op = json.loads(line)
            except ValueError:
                continue
            if not isinstance(op, dict):
                continue
            kind, keys, value = op.get("kind"), op.get("k") or [], op.get("v")
            if kind == 0 or (kind is None and "requests" in op):
                root = value if kind == 0 else op
                continue
            if root is None or not keys:
                continue
            try:
                node = root
                for i, key in enumerate(keys[:-1]):
                    if isinstance(node, dict) and node.get(key) is None:
                        node[key] = [] if isinstance(keys[i + 1], int) else {}
                    node = node[key]
                last = keys[-1]
                if kind == 1:
                    if isinstance(node, list) and last == len(node):
                        node.append(value)
                    else:
                        node[last] = value
                elif kind == 2:
                    if isinstance(node, dict) and not isinstance(node.get(last), list):
                        node[last] = []
                    items = node[last]
                    if isinstance(op.get("i"), int):
                        del items[op["i"]:]
                    if value is not None:
                        items.extend(value if isinstance(value, list) else [value])
                elif kind == 3:
                    del node[last]
            except (KeyError, IndexError, TypeError):
                continue
    return root if isinstance(root, dict) else None


def read_vscode(path: Path, folder):
    try:
        doc = read_vscode_json(path) if path.suffix == ".json" else replay(path)
    except OSError:
        return None
    if not doc:
        return None
    s = Session(str(doc.get("sessionId") or path.stem), "VS Code")
    s.folder = folder
    s.session_start = ms_date(doc.get("creationDate"))
    session_totals = [number(doc.get("sessionCopilotCredits"))]
    requests = [r for r in doc.get("requests") or [] if isinstance(r, dict) and ms_date(r.get("timestamp"))]
    for r in sorted(requests, key=lambda r: r["timestamp"]):
        start = ms_date(r["timestamp"])
        result = as_dict(r.get("result"))
        meta = as_dict(result.get("metadata"))
        msg = r.get("message")
        s.add_turn(start, msg if isinstance(msg, str) else as_dict(msg).get("text"))
        turn = s.turns[-1]
        end = ms_date(as_dict(r.get("modelState")).get("completedAt"))
        if end is None:
            elapsed = number(as_dict(result.get("timings")).get("totalElapsed")) or number(r.get("elapsedMs"))
            end = start + timedelta(milliseconds=elapsed) if elapsed else None
        if end is None:
            s.unknown_ends += 1
        turn["end"] = max(start, end or start)
        waiting = number(r.get("timeSpentWaiting"))
        if waiting and turn["end"] > start:
            turn["waits"].append((max(start, turn["end"] - timedelta(milliseconds=waiting)), turn["end"]))
        model = meta.get("resolvedModel") or r.get("modelId")
        if isinstance(model, str):
            name = model.split("/", 1)[-1]
            s.models[name] = s.models.get(name, 0) + 1
        credit = next((c for c in (number(o.get("copilotCredits")) for o in (result, meta, r)) if c is not None), None)
        session_totals += [number(o.get("sessionCopilotCredits")) for o in (result, meta, r)]
        if credit is not None:
            s.credits.append((start, credit))
        elif not (isinstance(r.get("modelId"), str) and "/" in r["modelId"] and not r["modelId"].startswith("copilot/")):
            s.credits_complete = False
        read_vscode_agent(turn, r, meta)
        for part in r.get("response") or []:
            if not isinstance(part, dict):
                continue
            if part.get("kind") == "textEditGroup":
                uri = as_dict(part.get("uri"))
                p = uri.get("fsPath") or uri.get("path")
                if isinstance(p, str):
                    turn["files"].append(p)
            terminal = as_dict(part.get("toolSpecificData"))
            if terminal.get("kind") == "terminal":
                cmd = terminal.get("command") or as_dict(terminal.get("commandLine")).get("original")
                if isinstance(cmd, str):
                    turn["commands"].append(cmd)
                    code = terminal.get("exitCode", as_dict(terminal.get("terminalCommandState")).get("exitCode"))
                    if number(code) and code != 0:              # field name not yet checked on real logs
                        turn["failed"].append(cmd)
    if not s.turns:
        return None
    totals = [c for c in session_totals if c is not None]
    if totals:                          # session total published by VS Code: it wins if higher
        missing = max(totals) - sum(c for _, c in s.credits)
        if missing > 1e-9 or not s.credits:
            s.credits.append((s.turns[-1]["start"], max(0.0, missing)))
        s.credits_complete = True
    return s


def vscode_message(v) -> str:
    """Text of a VS Code message ("Read [](file:///c:/x/y.cs)"), with links reduced to their file name."""
    text = v if isinstance(v, str) else as_dict(v).get("value") if isinstance(as_dict(v).get("value"), str) else ""
    return re.sub(r"\[([^\]]*)\]\((?:file|vscode[\w-]*):[^)]*?([^/)]+)\)", lambda m: m.group(1) or unquote(m.group(2)), text)


def read_vscode_agent(turn: dict, r: dict, meta: dict) -> None:
    """The agent's text and tool calls in a VS Code request, in order."""
    for part in r.get("response") or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("kind")
        if kind in (None, "markdownContent") and vscode_message(part.get("value") or part.get("content")):
            text = vscode_message(part.get("value") or part.get("content"))
            if turn["actions"] and turn["actions"][-1]["verb"] == "says":
                turn["actions"][-1]["text"] += text         # a reply arrives in several pieces
            else:
                turn["actions"].append({"verb": "says", "text": text})
        elif kind in ("toolInvocation", "toolInvocationSerialized"):
            name = str(part.get("toolId") or part.get("toolName") or "")
            act = tool_action(name, part.get("arguments") or part.get("input"))
            if not act["target"]:       # no arguments recorded: VS Code's own description of the call
                act["target"] = vscode_message(part.get("pastTenseMessage") or part.get("invocationMessage"))
                act["described"] = True
            data = as_dict(part.get("toolSpecificData"))
            if data.get("kind") == "todoList" or "todo" in name.lower():
                act["verb"], act["text"] = "todo", todo_text(data.get("todoList") or data.get("todos")) or act["text"]
            turn["actions"].append(act)
    # Agent mode also keeps the tool calls of each round, with their arguments
    rounds = [as_dict(x) for x in meta.get("toolCallRounds") or [] if isinstance(x, dict)]
    if rounds and not any(a["verb"] != "says" for a in turn["actions"]):
        says = [a for a in turn["actions"] if a["verb"] == "says"]
        turn["actions"] = []
        for rnd in rounds:
            if isinstance(rnd.get("response"), str) and rnd["response"].strip():
                turn["actions"].append({"verb": "says", "text": rnd["response"]})
            for call in rnd.get("toolCalls") or []:
                call = as_dict(call)
                turn["actions"].append(tool_action(str(call.get("name") or ""), call.get("arguments")))
        if says and (not turn["actions"] or turn["actions"][-1].get("text") != says[-1]["text"]):
            turn["actions"].append(says[-1])
    for act in turn["actions"]:
        if act["verb"] == "says":
            turn["replies"].append(act["text"])
        elif act["verb"] in ("plan", "todo") and act.get("text"):
            turn["plans"].append(act["text"])
        elif act["verb"] == "intent" and act.get("text"):
            turn["intents"].append(act["text"])
        elif act["verb"] == "edit" and not any(isinstance(p, dict) and p.get("kind") == "textEditGroup"
                                               for p in r.get("response") or []):
            path = act["target"]
            if isinstance(path, str) and path and not act.get("described"):
                turn["files"].append(path)                  # no edit group recorded: use the tool's file
        elif act["verb"] == "run" and isinstance(act["target"], str) and act["target"] and not act.get("described"):
            if not any(as_dict(p.get("toolSpecificData")).get("kind") == "terminal"
                       for p in r.get("response") or [] if isinstance(p, dict)):
                turn["commands"].append(act["target"])


def read_vscode_json(path: Path):
    try:
        doc = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def load_sessions() -> list:
    sessions: dict = {}
    logs = sorted((copilot_dir() / "session-state").glob("*/events.jsonl"))
    ids, seen = {p.parent.name for p in logs}, set()
    for p in logs:
        s = read_cli(p, ids, seen)
        if s:
            sessions[s.id] = s
    for base in vscode_dirs():
        batches = [(base / "globalStorage" / "emptyWindowChatSessions", None)]
        for ws in sorted((base / "workspaceStorage").glob("*")):
            info = {}
            if (ws / "workspace.json").is_file():
                info = as_dict(read_vscode_json(ws / "workspace.json"))
            batches.append((ws / "chatSessions", uri_path(info.get("folder"))))
        for folder, project in batches:
            # .jsonl first: it is the current format, .json is the old one
            for p in sorted(folder.glob("*.jsonl")) + sorted(folder.glob("*.json")):
                s = read_vscode(p, project)
                if s and s.id not in sessions:
                    sessions[s.id] = s
    return sorted(sessions.values(), key=lambda s: s.start)


# --------------------------------------------------------------------------- git and pull requests

RUN_ERRORS: dict = {}                   # (program, folder) -> why the last call failed, for check-reviews


def run(cmd: list, folder: str):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GIT_OPTIONAL_LOCKS": "0",
           "NO_PROMPT": "1", "GLAB_NO_PROMPT": "1"}
    try:
        r = subprocess.run(cmd, cwd=folder, capture_output=True, timeout=60, env=env)
    except OSError:
        RUN_ERRORS[(cmd[0], folder)] = f"{cmd[0]} is not installed or not in PATH"
        return None
    except subprocess.TimeoutExpired:
        RUN_ERRORS[(cmd[0], folder)] = f"{cmd[0]} did not answer within 60 s"
        return None
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        RUN_ERRORS[(cmd[0], folder)] = truncate(err[0] if err else f"exit code {r.returncode}", 300)
        return None
    return r.stdout.decode("utf-8", "replace")


def remote_host(url: str) -> str:
    m = re.match(r"^(?:[\w+.-]+://)?(?:[^@/]+@)?([^/:]+)", url.strip())
    return m.group(1).lower() if m else ""


def forge_of(url: str, gitlab_hosts=()):
    """Hosting service of a git remote: "github", "gitlab", or None when the host name does not say."""
    host = remote_host(url)
    if host in {h.lower() for h in gitlab_hosts} or "gitlab" in host:
        return "gitlab"
    return "github" if "github" in host else None


# Pull requests (GitHub, gh) and merge requests (GitLab, glab) are read the same way, then normalised.
REVIEW_COMMANDS = {
    "github": ["gh", "pr", "list", "--author", "@me", "--state", "all", "--limit", "200", "--json",
               "number,title,url,state,headRefName,headRefOid,mergeCommit,createdAt,closedAt,mergedAt,body"],
    # query string in the endpoint: understood by every glab version, unlike -f on a GET
    "gitlab": ["glab", "api", "projects/:id/merge_requests?scope=created_by_me&state=all&per_page=100&order_by=created_at"],
}


def normalise_reviews(forge: str, items) -> list:
    res = []
    for r in items if isinstance(items, list) else []:
        if not isinstance(r, dict):
            continue
        if forge == "github":
            shas = [r.get("headRefOid"), as_dict(r.get("mergeCommit")).get("oid")]
            res.append({"kind": "PR", "number": r.get("number"), "title": r.get("title"), "url": r.get("url"),
                        "state": str(r.get("state") or "").lower(), "branch": r.get("headRefName"),
                        "created": r.get("createdAt"), "closed": r.get("closedAt") or r.get("mergedAt"),
                        "body": r.get("body"), "shas": [x for x in shas if isinstance(x, str) and x]})
        else:
            shas = [r.get("sha"), r.get("merge_commit_sha"), r.get("squash_commit_sha")]
            res.append({"kind": "MR", "number": r.get("iid"), "title": r.get("title"), "url": r.get("web_url"),
                        "state": {"opened": "open", "locked": "open"}.get(r.get("state"), str(r.get("state") or "")),
                        "branch": r.get("source_branch"), "created": r.get("created_at"),
                        "closed": r.get("closed_at") or r.get("merged_at"), "body": r.get("description"),
                        "shas": [x for x in shas if isinstance(x, str) and x]})
    return res


def review_ref(r) -> str:
    return f"{r['kind']} {'#' if r['kind'] == 'PR' else '!'}{r['number']}"


BRANCH_IN_COMMAND = re.compile(
    r"\bgit\s+(?:checkout\s+-[bB]|switch\s+-[cC]|branch|push\s+(?:-u|--set-upstream)\s+\S+)\s+([\w./-]+)"
    r"|\bglab\s+mr\s+create\b.*?(?:--source-branch|-s)[\s=]+([\w./-]+)"
    r"|\bgh\s+pr\s+create\b.*?(?:--head|-H)[\s=]+([\w./-]+)")


def command_branches(s: Session) -> set:
    """Branches the session created or pushed, seen in its commands."""
    res = set()
    for t in s.turns:
        for c in t["commands"]:
            for m in BRANCH_IN_COMMAND.finditer(c):
                name = next(x for x in m.groups() if x)
                if not name.startswith("-"):
                    res.add(name)
    return res


class Repos:
    def __init__(self, gitlab_hosts=()):
        self.roots, self.prs, self.no_pr, self.forges = {}, {}, set(), {}
        self.gitlab_hosts, self.log = tuple(gitlab_hosts), {}

    def root(self, folder):
        if folder not in self.roots:
            r = run(["git", "rev-parse", "--show-toplevel"], folder) if folder and os.path.isdir(folder) else None
            self.roots[folder] = os.path.normpath(r.strip()) if r else None
        return self.roots[folder]

    def session_roots(self, s: Session) -> list:
        """Repositories of a session: its folder's, and those of the files it edited (a workspace can hold several)."""
        res = [self.root(s.folder)] if self.root(s.folder) else []
        folders = []
        for t in s.turns:
            for f in t["files"]:
                f = re.sub(r"^/([A-Za-z]:)", r"\1", f)
                if not (os.path.isabs(f) or s.folder):
                    continue            # relative path without a folder: it would resolve against the cwd
                d = os.path.dirname(f if os.path.isabs(f) else os.path.join(s.folder, f))
                if d and d not in folders:
                    folders.append(d)
        for d in folders[:30]:
            r = self.root(d) if os.path.isdir(d) else None
            if r and r not in res:
                res.append(r)
        return res

    def commits(self, s: Session) -> list:
        """The user's commits during the session, in all its repositories, with their message body and size."""
        res = []
        for root in self.session_roots(s):
            author = (run(["git", "config", "user.email"], root) or "").strip()
            if not author:
                continue
            raw = run(["git", "log", "--branches", "--source", "--no-merges", "--fixed-strings", f"--author=<{author}>",
                       f"--since={s.start.isoformat()}", f"--until={(s.end + COMMIT_MARGIN).isoformat()}",
                       "--numstat", "--format=%x1e%H%x1f%cI%x1f%S%x1f%s%x1f%b%x1d"], root) or ""
            for record in raw.split("\x1e")[1:]:
                head, _, stats = record.partition("\x1d")
                fields = head.split("\x1f", 4)
                when = iso_date(fields[1]) if len(fields) == 5 else None
                if not (when and any(t["start"] <= when <= t["end"] + COMMIT_MARGIN for t in s.turns)):
                    continue
                changes = [re.match(r"^(\d+|-)\t(\d+|-)\t(.+)$", x) for x in stats.splitlines()]
                changes = [m for m in changes if m]
                res.append({"hash": fields[0], "date": when, "title": mask(fields[3]), "body": mask(fields[4].strip()),
                            "branch": fields[2].replace("refs/heads/", ""), "files": [m.group(3) for m in changes],
                            "root": root,
                            "insertions": sum(int(m.group(1)) for m in changes if m.group(1) != "-"),
                            "deletions": sum(int(m.group(2)) for m in changes if m.group(2) != "-")})
        return sorted(res, key=lambda c: c["date"])

    def functions(self, root, commit: str) -> dict:
        """Functions or sections touched by a commit, from the diff's hunk headers: {file: [names]}."""
        raw = run(["git", "show", "-U0", "--format=", "--no-color", "--no-ext-diff", commit], root) or ""
        res, current = {}, None
        for line in raw.splitlines():
            m = re.match(r"^diff --git a/.* b/(.+)$", line)
            if m:
                current = m.group(1)
                res.setdefault(current, [])
                continue
            m = re.match(r"^@@ [^@]* @@ ?(.*)$", line)
            if m and current and m.group(1).strip():
                name = truncate(mask(m.group(1).strip()), 120)
                if name not in res[current] and len(res[current]) < 10:
                    res[current].append(name)
        return res

    def uncommitted(self, s: Session) -> list:
        res = []
        for root in self.session_roots(s):
            raw = run(["git", "status", "--porcelain"], root)
            res += [x[3:].strip().strip('"') for x in (raw or "").splitlines() if len(x) > 3]
        return res

    def forge(self, root):
        if root not in self.forges:
            remote = (run(["git", "remote"], root) or "").split()
            name = "origin" if "origin" in remote else (remote[0] if remote else None)
            url = (run(["git", "remote", "get-url", name], root) or "").strip() if name else ""
            self.forges[root] = (forge_of(url, self.gitlab_hosts), url)
        return self.forges[root]

    def reviews(self, root) -> list:
        """The user's pull requests (GitHub) or merge requests (GitLab) in this repository."""
        if root not in self.prs:
            forge, url = self.forge(root)
            self.prs[root], self.log[root] = [], []
            if not url:
                self.log[root].append("no git remote: nothing to look up")
                return []
            for name in [forge] if forge else ["github", "gitlab"]:
                tool = REVIEW_COMMANDS[name][0]
                raw = run(REVIEW_COMMANDS[name], root)
                try:
                    items = json.loads(raw) if raw else None
                except ValueError:
                    items = None
                if isinstance(items, list):
                    self.prs[root] = normalise_reviews(name, items)
                    self.log[root].append(f"{tool}: ok, {len(items)} found")
                    break
                self.log[root].append(f"{tool}: failed, " + (RUN_ERRORS.get((tool, root)) or "unexpected answer"))
            else:
                self.no_pr.add(root)    # gh or glab missing, not signed in, or unknown host
        return self.prs[root]

    def pull_requests(self, s: Session, commits: list) -> list:
        """The user's PRs/MRs that belong to the session: same branch, one of its commits, or opened during it."""
        branches = ({c["branch"] for c in commits} | s.branches | command_branches(s)) - {"main", "master", "develop", ""}
        hashes = {c["hash"] for c in commits}
        lo, hi = s.start - timedelta(minutes=5), s.end + COMMIT_MARGIN
        res, seen = [], set()
        for root in self.session_roots(s):
            for pr in self.reviews(root):
                created, closed = iso_date(pr.get("created")), iso_date(pr.get("closed"))
                if any(h in hashes for h in pr.get("shas") or []):
                    why = "contains a commit of the session"
                elif created and lo <= created <= hi:
                    why = "opened during the session"
                elif pr.get("branch") in branches and (closed is None or closed >= s.start):
                    why = "same branch"
                else:
                    continue
                if pr.get("url") in seen:
                    continue
                seen.add(pr.get("url"))
                res.append({**pr, "title": mask(str(pr.get("title") or "")), "body": mask(str(pr.get("body") or "")),
                            "match": why})
        return res


# --------------------------------------------------------------------------- commands

def month_period(text):
    now = datetime.now()
    if text:
        m = re.fullmatch(r"(\d{4})-(\d\d)", text)
        if not m or not 1 <= int(m.group(2)) <= 12:
            sys.exit("Write the month as YYYY-MM, for example 2026-11.")
        y, mo = int(m.group(1)), int(m.group(2))
    else:
        y, mo = now.year, now.month
    start = datetime(y, mo, 1).astimezone()
    end = datetime(y + mo // 12, mo % 12 + 1, 1).astimezone()
    return f"{y:04d}-{mo:02d}", f"{MONTHS[mo - 1]} {y}", (start, end)


def active(s: Session, period) -> bool:
    return any(period[0] <= t["start"] < period[1] for t in s.turns)


def find(sessions: list, prefix: str) -> Session:
    res = [s for s in sessions if s.id.startswith(prefix)]
    if len(res) != 1:
        sys.exit("No session matches this ID." if not res else
                 "Several sessions start with this ID: give more characters.")
    return res[0]


def num(v: float, dec=0) -> str:
    return f"{v:,.{dec}f}".replace("-", "−")


def qty(v: float) -> str:
    return num(v, 0 if float(v).is_integer() else 2).rstrip("0") if not float(v).is_integer() else num(v)


def duration(mn: float) -> str:
    sign, mn = ("−" if mn < -0.5 else ""), int(round(abs(mn)))
    return f"{sign}{mn} min" if mn < 60 else f"{sign}{num(mn // 60)} h {mn % 60:02d} min"


def usd(credits) -> str:
    if credits is None:
        return "not available"
    v = credits * USD_PER_CREDIT
    return "< $0.01" if 0 < v < 0.005 else f"${num(v, 2)}"


def cmd_list(args, config):
    if args.all:
        label, period = "all months", None
    else:
        _, label, period = month_period(args.month)
    notes = load_notes()["sessions"]
    rows = [s for s in load_sessions() if period is None or active(s, period)]
    if args.project:
        rows = [s for s in rows if args.project.lower() in s.project.lower()]
    if args.search:
        query = args.search.lower()
        rows = [s for s in rows if any(query in t["prompt"].lower() for t in s.turns)]
    filters = " matching the filters" if args.project or args.search else ""
    if not rows:
        print(f"No Copilot session found for {label}{filters}.")
        print("Locations read:", copilot_dir() / "session-state", *vscode_dirs(), sep="\n  ")
        return
    cap = timedelta(minutes=config["pause_cap_min"])
    human = {s.id: minutes(s.human_intervals(cap), period) for s in rows}
    if args.sort == "human":
        rows.sort(key=lambda s: -human[s.id])
    elif args.sort == "prompts":
        rows.sort(key=lambda s: -len(s.turns))
    print(f"Sessions in {label}{filters}: {len(rows)}\n")
    for s in rows:
        n = notes.get(s.id)
        state = STATUSES[n["status"]] if n else "TO DESCRIBE"
        print(f"{s.id[:13]:<14} {s.start.astimezone():%Y-%m-%d %H:%M}  {s.source:<12} {state:<11} "
              f"{len(s.turns):>4} prompt(s)  {duration(human[s.id]):>13} human  "
              f"{usd(period_credits(s, period)):>15}  {s.project}")


# First match wins: a command line often chains several tools ("cd app && npm test").
COMMAND_KINDS = [
    ("tests", r"\b(pytest|jest|vitest|mocha|karma|phpunit|rspec|unittest|ctest|tox|playwright test|cypress run|"
              r"(go|cargo|dotnet|swift) test|(npm|pnpm|yarn|bun)( run)? test|(mvnw?|\./mvnw|gradlew?|\./gradlew)\b.*\btest)\b"),
    ("build", r"\b((npm|pnpm|yarn|bun)( run)? build|(dotnet|cargo|go|swift) build|msbuild|mvnw?|gradlew?|make|cmake|"
              r"tsc|webpack|vite build|docker build|docker compose build)\b"),
    ("lint and format", r"\b(eslint|prettier|ruff|black|isort|flake8|pylint|mypy|dotnet format|stylelint|"
                        r"golangci-lint|clippy|rustfmt|gofmt|(npm|pnpm|yarn)( run)? (lint|format))\b"),
    ("pull or merge requests", r"(^|[;&|]\s*)(gh|glab)\s"),
    ("version control", r"(^|[;&|]\s*)git\s"),
    ("dependencies", r"\b((npm|pnpm|bun) (install|i|ci|add)|yarn (add|install)|pip3? install|poetry (add|install)|"
                     r"uv (add|pip|sync)|dotnet (add|restore)|nuget|cargo add|go (get|mod)|composer (install|require))\b"),
    ("run and deploy", r"\b((npm|pnpm|yarn|bun)( run)? (start|dev|serve|deploy)|dotnet run|docker (run|compose up)|"
                       r"kubectl|terraform|helm|az |aws |gcloud )"),
    ("exploration", r"^\s*(cd|ls|dir|cat|type|head|tail|less|grep|rg|find|findstr|tree|pwd|wc|"
                    r"Get-ChildItem|Get-Content|Select-String|Get-Location)\b"),
]
COMMAND_KINDS = [(k, re.compile(r, re.I)) for k, r in COMMAND_KINDS]


def command_kind(cmd: str) -> str:
    return next((k for k, r in COMMAND_KINDS if r.search(cmd)), "other")


def rel_path(path: str, folder) -> str:
    """Path inside the project, so that user names in absolute paths are not shown."""
    norm = lambda x: re.sub(r"^/([A-Za-z]:)", r"\1", x.replace("\\", "/")).rstrip("/")
    p = norm(path)
    if folder:
        f = norm(folder)
        if p.lower().startswith(f.lower() + "/"):
            return p[len(f) + 1:]
    if not re.match(r"^([A-Za-z]:)?/", p):
        return p
    return "/".join(p.split("/")[-2:])


def work_done(s: Session, commits: list, prs: list) -> dict:
    """What the session did, from the agent's actions and from git: the material for the summary."""
    edits: dict = {}
    for t in s.turns:
        for f in t["files"]:
            path = mask(rel_path(f, s.folder))
            edits[path] = edits.get(path, 0) + 1
    areas: dict = {}
    types: dict = {}
    for path in edits:
        folder = path.rsplit("/", 1)[0] if "/" in path else "(project root)"
        areas[folder] = areas.get(folder, 0) + 1
        ext = os.path.splitext(path)[1].lower() or "(none)"
        types[ext] = types.get(ext, 0) + 1
    commands: dict = {}
    for t in s.turns:
        failed = list(t["failed"])
        for c in t["commands"]:
            k = commands.setdefault(command_kind(c), {"runs": 0, "failed": 0})
            k["runs"] += 1
            if c in failed:
                failed.remove(c)
                k["failed"] += 1
    days: dict = {}
    for t in s.turns:
        d = days.setdefault(t["start"].astimezone().strftime("%Y-%m-%d"), {"prompts": 0, "files": set(), "commits": 0})
        d["prompts"] += 1
        d["files"].update(t["files"])
    for c in commits:
        day = c["date"].astimezone().strftime("%Y-%m-%d")
        days.setdefault(day, {"prompts": 0, "files": set(), "commits": 0})["commits"] += 1
    top = lambda d, n: [{"name": k, "files": v} for k, v in sorted(d.items(), key=lambda x: (-x[1], x[0]))[:n]]
    return {
        "prompts": len(s.turns),
        "first_prompt": s.start.astimezone().strftime("%Y-%m-%d %H:%M"),
        "last_activity": s.end.astimezone().strftime("%Y-%m-%d %H:%M"),
        "active_days": len(days),
        "timeline": [{"date": k, "prompts": v["prompts"], "files_changed": len(v["files"]), "commits": v["commits"]}
                     for k, v in sorted(days.items())],
        "files_changed": [{"path": k, "edits": v} for k, v in sorted(edits.items(), key=lambda x: (-x[1], x[0]))[:60]],
        "files_changed_total": len(edits),
        "areas": top(areas, 12),
        "file_types": top(types, 10),
        "commands": dict(sorted(commands.items(), key=lambda x: -x[1]["runs"])),
        "commits_total": {"commits": len(commits), "files": len({f for c in commits for f in c["files"]}),
                          "insertions": sum(c["insertions"] for c in commits),
                          "deletions": sum(c["deletions"] for c in commits)},
        "commits": [{"title": c["title"], "body": truncate(c["body"], 500), "branch": c["branch"],
                     "files": len(c["files"]), "insertions": c["insertions"], "deletions": c["deletions"]}
                    for c in commits[:40]],
        "pull_requests": [{"ref": review_ref(p), "title": p["title"], "state": p["state"], "linked_because": p["match"],
                           "opened": (iso_date(p.get("created")) or s.start).astimezone().strftime("%Y-%m-%d"),
                           "description": truncate(p["body"], 1500)} for p in prs],
    }


def find_period(text: str, now=None):
    """Period the user remembers: today, yesterday, this-week, last-week, this-month, last-month,
    last-N-days, YYYY-MM, YYYY-MM-DD or YYYY-MM-DD..YYYY-MM-DD. Weeks start on Monday, local time."""
    now = (now or datetime.now()).astimezone()
    day = lambda d: datetime(d.year, d.month, d.day).astimezone()
    today, t = day(now), text.strip().lower().replace(" ", "-").replace("_", "-")
    monday = today - timedelta(days=today.weekday())
    m = re.fullmatch(r"last-(\d{1,3})-days?", t)
    if t in ("today", "yesterday"):
        start = today - timedelta(days=t == "yesterday")
        return start, start + timedelta(days=1)
    if t in ("this-week", "last-week"):
        start = monday - timedelta(weeks=t == "last-week")
        return start, start + timedelta(weeks=1)
    if t in ("this-month", "last-month"):
        y, mo = today.year, today.month
        if t == "last-month":
            y, mo = (y - 1, 12) if mo == 1 else (y, mo - 1)
        return month_period(f"{y:04d}-{mo:02d}")[2]
    if m:
        return today - timedelta(days=int(m.group(1)) - 1), today + timedelta(days=1)
    if re.fullmatch(r"\d{4}-\d\d", t):
        return month_period(t)[2]
    m = re.fullmatch(r"(\d{4}-\d\d-\d\d)(?:\.\.(\d{4}-\d\d-\d\d))?", t)
    if m:
        try:
            a = datetime.strptime(m.group(1), "%Y-%m-%d").astimezone()
            b = datetime.strptime(m.group(2) or m.group(1), "%Y-%m-%d").astimezone()
        except ValueError:
            m = None
        else:
            return min(a, b), max(a, b) + timedelta(days=1)
    sys.exit("Unknown period. Use today, yesterday, this-week, last-week, this-month, last-month, "
             "last-N-days, YYYY-MM, YYYY-MM-DD or YYYY-MM-DD..YYYY-MM-DD.")


def plain(text: str) -> str:
    """Lower case without accents, so that "facture" matches "Facturé"."""
    return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")


def find_sessions(sessions: list, words: list, period=None, project=None, repos=None) -> list:
    """Candidates for a session the user remembers, best first: [(session, matched words)].
    With repos, the session's commit messages and pull or merge request titles are searched too."""
    words = [plain(w) for w in words if w.strip()]
    res = []
    for s in sessions:
        if period and not (s.start < period[1] and s.end >= period[0]):
            continue
        if project and plain(project) not in plain(s.project):
            continue
        haystack = plain(" ".join([s.project, *s.branches] + [t["prompt"] for t in s.turns] +
                                  [f for t in s.turns for f in t["files"]]))
        if repos and words:
            commits = repos.commits(s)
            haystack += " " + plain(" ".join([c["title"] + " " + c["body"] for c in commits] +
                                             [p["title"] for p in repos.pull_requests(s, commits)]))
        matched = [w for w in words if w in haystack or (len(w) > 3 and w.endswith("s") and w[:-1] in haystack)]
        if words and not matched:
            continue
        res.append((s, matched))
    return sorted(res, key=lambda x: (-len(x[1]), -len(x[0].turns), -x[0].start.timestamp()))


def cmd_find(args, config):
    period = find_period(args.period) if args.period else None
    notes = load_notes()["sessions"]
    repos = Repos(config["gitlab_hosts"]) if args.git else None
    found = find_sessions(load_sessions(), args.words, period, args.project, repos)
    where = (f"between {period[0]:%Y-%m-%d} and {period[1] - timedelta(days=1):%Y-%m-%d}" if period else "in all months")
    if not found:
        print(f"No session found {where} matching the criteria.")
        return
    cap = timedelta(minutes=config["pause_cap_min"])
    best = len(found[0][1])
    # One candidate, or a single one matching more words than all the others: suggest it for confirmation
    suggested = found[0][0] if len(found) == 1 or (args.words and best > len(found[1][1])) else None
    if repos and repos.no_pr:
        print("Pull or merge requests not searched: gh (GitHub) or glab (GitLab) missing or not signed in.")
    print(f"{len(found)} candidate session(s) {where}" + (f", searched words: {', '.join(args.words)}" if args.words else ""))
    if suggested:
        print(f"Suggested: {suggested.id[:13]} (ask the user to confirm)")
    else:
        print("No single best match: show the candidates and let the user choose.")
    print()
    for i, (s, matched) in enumerate(found[:args.limit], 1):
        n = notes.get(s.id)
        start, end = s.start.astimezone(), s.end.astimezone()
        span = f"{start:%Y-%m-%d %H:%M}" + (f" to {end:%Y-%m-%d}" if end.date() != start.date() else f"–{end:%H:%M}")
        print(f"{i}. {s.id[:13]}  {span}  {s.source}  {s.project}"
              + (f" ({', '.join(sorted(s.branches))})" if s.branches else ""))
        print(f"   {plural(len(s.turns), 'prompt')}, {duration(minutes(s.human_intervals(cap)))} human, "
              f"{STATUSES[n['status']] if n else 'to describe'}"
              + (f", matches: {', '.join(matched)}" if args.words else ""))
        if n:
            print(f"   Title: {n['title']}")
        if repos:
            commits = repos.commits(s)
            prs = repos.pull_requests(s, commits)
            if commits:
                print(f"   Commits: {plural(len(commits), 'commit')}, e.g. {truncate(commits[0]['title'], 100)}")
            for pr in prs[:2]:
                print(f"   {review_ref(pr)}: {truncate(pr['title'], 100)} ({pr['state']})")
        print(f"   First prompt: {truncate(mask(' '.join(s.turns[0]['prompt'].split())), 140)}")
        if len(s.turns) > 1:
            print(f"   Last prompt: {truncate(mask(' '.join(s.turns[-1]['prompt'].split())), 140)}")
    if len(found) > args.limit:
        print(f"\n{len(found) - args.limit} more: add words or narrow the period.")


PHASE_GAP = timedelta(hours=1)          # a longer pause starts a new phase
PHASE_TURNS = 20                        # at most this many prompts per phase page


def phases(s: Session) -> list:
    """The session cut into phases: lists of turn indexes, at long pauses, day changes and every 20 prompts."""
    res = []
    for i, t in enumerate(s.turns):
        prev = s.turns[i - 1] if i else None
        if (not res or len(res[-1]) >= PHASE_TURNS or t["start"] - prev["end"] > PHASE_GAP
                or t["start"].astimezone().date() != prev["start"].astimezone().date()):
            res.append([])
        res[-1].append(i)
    return res


def action_lines(t: dict, folder) -> list:
    """The agent's actions in a turn, one line each, consecutive reads and searches grouped."""
    out, group = [], None
    acts = t["actions"]
    final = max((i for i, a in enumerate(acts) if a["verb"] == "says"), default=None)
    for i, a in enumerate(acts):
        verb = a["verb"]
        target = a.get("target") or ""
        if verb in ("edit", "read") and isinstance(target, str) and target:
            target = rel_path(target, folder)
        target = truncate(mask(" ".join(str(target).split())), 160)
        if verb in ("read", "search") and group and group[0] == verb:
            group[1].append(target)
            continue
        if group:
            out.append(f"{group[0]}: " + ", ".join(group[1][:8]) + (f" (+{len(group[1]) - 8} more)" if len(group[1]) > 8 else ""))
            group = None
        if verb in ("read", "search"):
            group = (verb, [target])
        elif verb == "says":
            if i != final:
                out.append("says: " + truncate(mask(" ".join(a["text"].split())), 400))
        elif verb == "edit":
            size = f" (+{a['added']} −{a['removed']})" if a["added"] or a["removed"] else ""
            out.append(f"edit {target}{size}" + (" → failed" if a["ok"] is False else ""))
        elif verb == "run":
            status = {True: " → ok", False: " → failed"}.get(a["ok"], "")
            out.append(f"run [{command_kind(target)}] {target}{status}")
        elif verb in ("plan", "todo"):
            out.append(f"{verb} updated (see plans)")
        elif verb in ("intent", "delegate", "ask", "fetch"):
            out.append(f"{verb}: {truncate(mask(' '.join((a.get('text') or target).split())), 300)}")
        else:
            out.append(f"{verb}: {target}".rstrip(": "))
    if group:
        out.append(f"{group[0]}: " + ", ".join(group[1][:8]) + (f" (+{len(group[1]) - 8} more)" if len(group[1]) > 8 else ""))
    return out if len(out) <= 150 else out[:150] + [f"… {len(out) - 150} more actions"]


def last_status(s: Session) -> dict:
    """Outcome of the last test and build runs, when Copilot recorded it."""
    res = {}
    for t in s.turns:
        for a in t["actions"]:
            if a["verb"] == "run" and isinstance(a.get("target"), str):
                kind = command_kind(a["target"])
                if kind in ("tests", "build", "lint and format"):
                    res[kind] = {None: "status not recorded", True: "ok", False: "failed"}[a["ok"]]
    return res


def deep_dive(s: Session, repos: Repos, phase=None) -> dict:
    """Everything known about a session, for an analysis read phase by phase."""
    parts = phases(s)
    if phase is not None:
        if not 1 <= phase <= len(parts):
            sys.exit(f"This session has {len(parts)} phase(s): give --phase 1 to {len(parts)}.")
        idx = parts[phase - 1]
        turns = [s.turns[i] for i in idx]
        lo, hi = turns[0]["start"], max(t["end"] for t in turns) + COMMIT_MARGIN
        commits = [c for c in repos.commits(s) if lo <= c["date"] <= hi]
        return {
            "id": s.id, "phase": phase, "phases_total": len(parts),
            "from": lo.astimezone().strftime("%Y-%m-%d %H:%M"),
            "to": max(t["end"] for t in turns).astimezone().strftime("%Y-%m-%d %H:%M"),
            "turns": [{
                "prompt_number": i + 1,
                "date": t["start"].astimezone().strftime("%Y-%m-%d %H:%M"),
                "prompt": truncate(mask(t["prompt"]), 4000),
                "agent_intents": [truncate(mask(x), 160) for x in dict.fromkeys(t["intents"])][:12],
                "agent_actions": action_lines(t, s.folder),
                "agent_plans": [truncate(mask(x), 1500) for x in t["plans"][-2:]],
                "agent_final_reply": truncate(mask(t["replies"][-1]), 3000) if t["replies"] else "",
                "files_changed": sorted({mask(rel_path(f, s.folder)) for f in t["files"]})[:40],
                "failed_commands": [truncate(mask(c), 200) for c in t["failed"][:10]],
            } for i, t in zip(idx, turns)],
            "commits": [{"title": c["title"], "body": truncate(c["body"], 800), "date": c["date"].astimezone().strftime("%Y-%m-%d %H:%M"),
                         "insertions": c["insertions"], "deletions": c["deletions"],
                         "changed": repos.functions(c["root"], c["hash"])} for c in commits[:30]],
        }
    commits = repos.commits(s)
    prs = repos.pull_requests(s, commits)
    edited = {rel_path(f, s.folder) for t in s.turns for f in t["files"]}
    pending = [mask(x) for x in repos.uncommitted(s) if any(x.endswith(e) or e.endswith(x) for e in edited)]
    verbs: dict = {}
    for t in s.turns:
        for a in t["actions"]:
            verbs[a["verb"]] = verbs.get(a["verb"], 0) + 1
    res = {
        "id": s.id, "source": s.source, "project": s.project, "branches": sorted(s.branches),
        "how_to_read": f"Overview only. Read each phase with `deep-dive {s.id[:13]} --phase N`, from 1 to {len(parts)}, "
                       "before writing anything.",
        "agent_activity": dict(sorted(verbs.items(), key=lambda x: -x[1])),
        "phases": [{
            "phase": n, "prompts": len(idx),
            "from": s.turns[idx[0]]["start"].astimezone().strftime("%Y-%m-%d %H:%M"),
            "to": max(s.turns[i]["end"] for i in idx).astimezone().strftime("%Y-%m-%d %H:%M"),
            "first_prompt": truncate(mask(" ".join(s.turns[idx[0]]["prompt"].split())), 300),
            "agent_intents": [truncate(mask(x), 120) for x in dict.fromkeys(x for i in idx for x in s.turns[i]["intents"])][:10],
            "files_changed": len({f for i in idx for f in s.turns[i]["files"]}),
            "agent_actions": sum(len(s.turns[i]["actions"]) for i in idx),
        } for n, idx in enumerate(parts, 1)],
        "final_state": {
            "last_checks": last_status(s),
            "edited_files_still_uncommitted_now": pending[:40],
            "last_prompt": truncate(mask(s.turns[-1]["prompt"]), 600),
            "last_agent_reply": truncate(mask(s.turns[-1]["replies"][-1]), 1500) if s.turns[-1]["replies"] else "",
        },
        "work_done": work_done(s, commits, prs),
    }
    if repos.no_pr:
        res["work_done"]["pull_requests"] = "not available: gh (GitHub) or glab (GitLab) missing or not signed in"
    return res


def cmd_check_reviews(args, config):
    """Why pull or merge requests are, or are not, found for a session: repositories, remote, tool, error."""
    sessions = load_sessions()
    if args.id:
        chosen = [find(sessions, args.id)]
    else:
        _, label, period = month_period(args.month)
        chosen = [s for s in sessions if active(s, period)]
    repos = Repos(config["gitlab_hosts"])
    for s in chosen:
        commits = repos.commits(s)
        prs = repos.pull_requests(s, commits)
        print(f"{s.id[:13]}  {s.start.astimezone():%Y-%m-%d}  {s.project}: {plural(len(commits), 'commit')}, "
              f"{len(prs)} PR/MR linked" + (f" ({', '.join(review_ref(p) + ': ' + p['match'] for p in prs)})" if prs else ""))
        roots = repos.session_roots(s)
        if not roots:
            print("   no git repository found for this session (folder: "
                  + (s.folder or "unknown") + ")")
        for root in roots:
            forge, url = repos.forge(root)
            print(f"   {root}: remote {remote_host(url) or 'none'}, "
                  f"{ {'github': 'GitHub', 'gitlab': 'GitLab'}.get(forge, 'host not recognised: gh then glab') }")
            for line in repos.log.get(root, []):
                print(f"      {line}")
    print("\nA self-hosted GitLab whose name does not contain \"gitlab\" goes in \"gitlab_hosts\" in config.json."
          "\nglab must be signed in to that host: glab auth login --hostname HOST")


def cmd_deep_dive(args, config):
    s = find(load_sessions(), args.id)
    print(json.dumps(deep_dive(s, Repos(config["gitlab_hosts"]), args.phase), ensure_ascii=False, indent=2))


def cmd_extract(args, config):
    s = find(load_sessions(), args.id)
    repos = Repos(config["gitlab_hosts"])
    commits = repos.commits(s)
    turns = s.turns
    omitted = 0 if args.all_turns else max(0, len(turns) - 40)
    if omitted:
        turns = turns[:15] + turns[-25:]
    content = {
        "id": s.id, "source": s.source, "project": s.project, "branches": sorted(s.branches),
        "start": s.start.astimezone().strftime("%Y-%m-%d %H:%M"),
        "work_done": work_done(s, commits, repos.pull_requests(s, commits)),
        "prompts_omitted_in_middle": omitted,
        "turns": [{
            "date": t["start"].astimezone().strftime("%Y-%m-%d %H:%M"),
            "prompt": truncate(mask(t["prompt"]), 1200),
            "files_changed": sorted({mask(rel_path(f, s.folder)) for f in t["files"]})[:30],
            "commands": [truncate(mask(c), 200) for c in t["commands"][:15]],
            "failed_commands": len(t["failed"]),
            "agent_intents": [truncate(mask(x), 120) for x in dict.fromkeys(t["intents"])][:8],
            "agent_final_reply": truncate(mask(t["replies"][-1]), 600) if t["replies"] else "",
        } for t in turns],
        "existing_annotation": load_notes()["sessions"].get(s.id),
    }
    if repos.no_pr:
        content["work_done"]["pull_requests"] = "not available: gh (GitHub) or glab (GitLab) missing or not signed in"
    print(json.dumps(content, ensure_ascii=False, indent=2))


# Optional parts of a description, used by the single-session report (2 to 3 pages at most)
NOTE_TEXTS = ("context", "impact", "verification", "challenges", "outcome")
NOTE_LISTS = ("steps", "deliverables", "next_steps")


def cmd_annotate(args, config):
    s = find(load_sessions(), args.id)
    note = as_dict(read_json(Path(args.file), None))
    errors = []
    if note.get("status") not in STATUSES:
        errors.append('"status" must be done, partial or abandoned')
    for key in ("title", "summary"):
        if not isinstance(note.get(key), str) or not note[key].strip():
            errors.append(f'"{key}" is required')
    given = None
    if note.get("time_without_copilot") is not None and note.get("time_without_copilot_min") is not None:
        errors.append('give "time_without_copilot" or "time_without_copilot_min", not both')
    elif note.get("time_without_copilot") is not None:
        given, error = parse_estimate(note["time_without_copilot"])
        if error:
            errors.append(f'"time_without_copilot" must be {error}, or null')
    elif note.get("time_without_copilot_min") is not None:
        if number(note["time_without_copilot_min"]) is None:
            errors.append('"time_without_copilot_min" must be a number of minutes or null')
        else:
            given = (note["time_without_copilot_min"], "minutes")
    for key in NOTE_TEXTS:
        if note.get(key) is not None and not isinstance(note[key], str):
            errors.append(f'"{key}" must be text or null')
    for key in NOTE_LISTS:
        v = note.get(key)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v) and len(v) <= 15):
            errors.append(f'"{key}" must be a list of 15 sentences at most, or null')
    if note.get("estimate_confirmed") not in (None, True, False):
        errors.append('"estimate_confirmed" must be true or false')
    if errors:
        sys.exit("Note rejected: " + "; ".join(errors) + ".")
    optional = {k: mask(note[k].strip()) if isinstance(note.get(k), str) and note[k].strip() else None
                for k in NOTE_TEXTS}
    optional.update({k: [mask(x.strip()) for x in note[k]] if note.get(k) else None for k in NOTE_LISTS})
    notes = load_notes()
    notes["sessions"][s.id] = {
        "status": note["status"], "title": mask(note["title"].strip()), "summary": mask(note["summary"].strip()),
        **optional, "time_without_copilot": {"value": given[0], "unit": given[1]} if given else None,
        "annotated_at": datetime.now().astimezone().isoformat(timespec="seconds")}
    if given and note.get("estimate_confirmed"):
        notes["sessions"][s.id]["estimate_confirmed"] = True
    write_json(data_dir() / "annotations.json", notes)
    saved = notes["sessions"][s.id]
    detail = (f" Time without Copilot: {estimate_text(saved)} = {duration(estimate_minutes(saved, config))}."
              if given else "")
    print(f"Session {s.id[:13]} saved.{detail}")
    check = estimate_check(saved, minutes(s.human_intervals(timedelta(minutes=config["pause_cap_min"]))), config)
    if check:
        print(f"Estimate to confirm: {check}")
        print('Ask the user to confirm or correct it, then save again, with "estimate_confirmed": true if confirmed.')


SAFE_KEY = re.compile(r"[A-Za-z_$][\w.$-]{0,40}")


def shape(v, depth=2):
    """Structure of a value: key names and types only, never the values."""
    if isinstance(v, dict):
        if depth == 0:
            return "object"
        res = {}
        for k, x in v.items():
            k = k if isinstance(k, str) and SAFE_KEY.fullmatch(k) else "<other key>"
            res[k] = shape(x, depth - 1)
        return res
    if isinstance(v, list):
        return "list" if depth == 0 or not v else [shape(v[0], depth - 1)]
    return "null" if v is None else type(v).__name__


def merge_shape(store: dict, key: str, sh) -> None:
    store.setdefault(key, {"count": 0, "shape": sh})
    store[key]["count"] += 1
    old = store[key]["shape"]
    if isinstance(old, dict) and isinstance(sh, dict):
        for k, x in sh.items():
            old.setdefault(k, x)


def safe_name(x) -> str:
    return x if isinstance(x, str) and SAFE_KEY.fullmatch(x) else "<other>"


def cmd_doctor(args, _config):
    """Field names and counts found in the logs, and what the parsing got from them. No content at all."""
    cli: dict = {"files": 0, "events": {}, "tools": {}, "tool_arguments": {}}
    for path in sorted((copilot_dir() / "session-state").glob("*/events.jsonl")):
        cli["files"] += 1
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                kind = safe_name(ev.get("type"))
                merge_shape(cli["events"], kind, {k: shape(v) for k, v in ev.items() if k != "type"})
                data = as_dict(ev.get("data"))
                if kind == "tool.execution_start":
                    name = safe_name(data.get("toolName"))
                    cli["tools"][name] = cli["tools"].get(name, 0) + 1
                    merge_shape(cli["tool_arguments"], name, shape(data.get("arguments"), 1))
    vs: dict = {"files": 0, "session": {}, "request": {}, "result": {}, "metadata": {}, "response_parts": {},
                "tool_specific_data": {}, "tools": {}, "tool_call_rounds": {}}
    for base in vscode_dirs():
        for path in sorted(base.glob("workspaceStorage/*/chatSessions/*.json*")) + \
                sorted(base.glob("globalStorage/emptyWindowChatSessions/*.json*")):
            doc = read_vscode_json(path) if path.suffix == ".json" else replay(path)
            if not doc:
                continue
            vs["files"] += 1
            merge_shape(vs["session"], "session", shape({k: v for k, v in doc.items() if k != "requests"}, 1))
            for r in doc.get("requests") or []:
                r = as_dict(r)
                merge_shape(vs["request"], "request", shape(r, 1))
                result = as_dict(r.get("result"))
                merge_shape(vs["result"], "result", shape(result, 1))
                merge_shape(vs["metadata"], "metadata", shape(as_dict(result.get("metadata")), 1))
                for rnd in as_dict(result.get("metadata")).get("toolCallRounds") or []:
                    merge_shape(vs["tool_call_rounds"], "round", shape(rnd, 2))
                    for call in as_dict(rnd).get("toolCalls") or []:
                        name = safe_name(as_dict(call).get("name"))
                        vs["tools"][name] = vs["tools"].get(name, 0) + 1
                for part in r.get("response") or []:
                    part = as_dict(part)
                    merge_shape(vs["response_parts"], safe_name(part.get("kind") or "(no kind)"), shape(part, 1))
                    if part.get("toolSpecificData"):
                        tsd = as_dict(part["toolSpecificData"])
                        merge_shape(vs["tool_specific_data"], safe_name(tsd.get("kind") or "(no kind)"), shape(tsd, 1))
                    if part.get("toolId"):
                        name = safe_name(part["toolId"])
                        vs["tools"][name] = vs["tools"].get(name, 0) + 1
    coverage = {}
    for s in load_sessions():
        c = coverage.setdefault(s.source, {"sessions": 0, "prompts": 0, "prompts_with_files": 0, "prompts_with_commands": 0,
                                           "prompts_with_agent_actions": 0, "prompts_with_agent_reply": 0,
                                           "commands_with_status": 0, "sessions_without_cost": 0, "unknown_ends": 0})
        c["sessions"] += 1
        c["prompts"] += len(s.turns)
        c["sessions_without_cost"] += not s.credits
        c["unknown_ends"] += s.unknown_ends
        for t in s.turns:
            c["prompts_with_files"] += bool(t["files"])
            c["prompts_with_commands"] += bool(t["commands"])
            c["prompts_with_agent_actions"] += any(a["verb"] != "says" for a in t["actions"])
            c["prompts_with_agent_reply"] += bool(t["replies"])
            c["commands_with_status"] += sum(a["verb"] == "run" and a.get("ok") is not None for a in t["actions"])
    print(json.dumps({"note": "Structure only: field names, types and counts. No prompt, reply, path or value.",
                      "parsing_coverage": coverage, "copilot_cli": cli, "vscode": vs}, ensure_ascii=False, indent=1))


def cmd_annotate_month(args, _config):
    key, label, _ = month_period(args.month)
    text = as_dict(read_json(Path(args.file), None)).get("summary")
    if not isinstance(text, str) or not text.strip():
        sys.exit('Note rejected: "summary" is required.')
    notes = load_notes()
    notes["months"][key] = mask(text.strip())
    write_json(data_dir() / "annotations.json", notes)
    print(f"Summary for {label} saved.")


def analyse(sessions: list, notes: dict, config: dict, period, repos: Repos) -> dict:
    """Computes every figure in the report. The HTML rendering only displays them."""
    cap = timedelta(minutes=config["pause_cap_min"])
    cards = []
    for s in sessions:
        if not active(s, period):
            continue
        commits = [c for c in repos.commits(s) if period[0] <= c["date"] < period[1] + COMMIT_MARGIN]
        note = notes["sessions"].get(s.id)
        human = s.human_intervals(cap)
        f = {"s": s, "note": note, "human_iv": human, "agent_iv": s.agent_intervals(),
             "human": minutes(human, period), "agent": minutes(s.agent_intervals(), period),
             "credits": period_credits(s, period), "commits": commits,
             "prs": repos.pull_requests(s, commits),
             "prompts": sum(period[0] <= t["start"] < period[1] for t in s.turns),
             "start": min(t["start"] for t in s.turns if period[0] <= t["start"] < period[1]),
             "gain": None, "gain_other_month": False, "estimate_check": estimate_check(note, minutes(human), config)}
        if note:
            # an abandoned session saved nothing: its human time is a loss
            without = 0 if note["status"] == "abandoned" else estimate_minutes(note, config)
            if without is not None:
                if max(t["start"] for t in s.turns) < period[1]:
                    f["gain"] = without - minutes(human)     # whole session, counted once
                else:
                    f["gain_other_month"] = True
        cards.append(f)

    def summarise(batch):
        credits = [f["credits"] for f in batch if f["credits"] is not None]
        gains = [f["gain"] for f in batch if f["gain"] is not None]
        return {"sessions": len(batch),
                "human": minutes([i for f in batch for i in f["human_iv"]], period),
                "agent": minutes([i for f in batch for i in f["agent_iv"]], period),
                "credits": sum(credits) if credits else None,
                "no_credits": len(batch) - len(credits),
                "partial_credits": sum(f["credits"] is not None and not f["s"].credits_complete for f in batch),
                "commits": len({c["hash"] for f in batch for c in f["commits"]}),
                "prs": len({p["url"] for f in batch for p in f["prs"]}),
                "gain": sum(gains) if gains else None, "gain_n": len(gains)}

    projects: dict = {}
    for f in cards:
        projects.setdefault(f["s"].project, []).append(f)
    return {"cards": cards, "total": summarise(cards),
            "projects": sorted(((n, summarise(b)) for n, b in projects.items()),
                               key=lambda x: -(x[1]["credits"] or 0)),
            "statuses": {k: sum(bool(f["note"]) and f["note"]["status"] == k for f in cards) for k in STATUSES},
            "to_describe": sum(not f["note"] for f in cards),
            "to_confirm": [f["s"].id[:13] for f in cards if f["estimate_check"]],
            "unknown_ends": sum(f["s"].unknown_ends for f in cards)}


def session_period(s: Session) -> tuple:
    """The whole session, whatever the months it spans."""
    return (min(s.session_start or s.start, s.start), s.end + COMMIT_MARGIN + timedelta(seconds=1))


def print_warnings(r) -> None:
    t = r["total"]
    if r["to_describe"]:
        print(f"Warning: {r['to_describe']} session(s) still to describe.")
    if t["no_credits"] or t["partial_credits"]:
        print(f"Warning: cost missing for {t['no_credits']} session(s), incomplete for {t['partial_credits']}.")
    if r["to_confirm"]:
        print(f"Warning: estimate to confirm for {len(r['to_confirm'])} session(s): {', '.join(r['to_confirm'])} "
              "(run annotate again after asking the user).")


def cmd_report(args, config):
    if args.session:
        return report_session(args, config)
    key, label, period = month_period(args.month)
    notes, repos = load_notes(), Repos(config["gitlab_hosts"])
    r = analyse(load_sessions(), notes, config, period, repos)
    if not r["cards"]:
        sys.exit(f"No Copilot session found for {label}: report not created.")
    output = Path(args.output) if args.output else data_dir() / "reports" / f"copilot-{key}.html"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render(r, label, notes["months"].get(key), config, period, bool(repos.no_pr)), encoding="utf-8")
    t = r["total"]
    print(f"Report created: {output}")
    print(f"{t['sessions']} sessions, human time {duration(t['human'])}, cost {usd(t['credits'])}")
    print_warnings(r)


def report_session(args, config):
    s = find(load_sessions(), args.session)
    repos = Repos(config["gitlab_hosts"])
    r = analyse([s], load_notes(), config, session_period(s), repos)
    output = Path(args.output) if args.output else data_dir() / "reports" / f"copilot-session-{s.id[:8]}.html"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_session(r["cards"][0], config, bool(repos.no_pr)), encoding="utf-8")
    t = r["total"]
    print(f"Report created: {output}")
    print(f"Session {s.id[:13]}: human time {duration(t['human'])}, agent {duration(t['agent'])}, cost {usd(t['credits'])}")
    print_warnings(r)


# --------------------------------------------------------------------------- HTML rendering

CSS = """
:root{--bg:#f9f9f7;--card:#fff;--ink:#0b0b0b;--ink2:#52514e;--line:#e1e0d9;--bar:#2a78d6;--warn:#fdf3dc}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,"Segoe UI",sans-serif}
main{max-width:960px;margin:0 auto;padding:40px 24px}h1{font-size:30px;line-height:1.2;margin:0 0 4px}
h2{font-size:20px;margin:36px 0 12px}h3{font-size:17px;margin:0}p{margin:0 0 10px}.sub{color:var(--ink2)}
.intro{font-size:18px;margin:20px 0;max-width:70ch;white-space:pre-line}.text{max-width:70ch;white-space:pre-line}
.kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin:24px 0}
.kpi div,.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px}
.kpi b{display:block;font-size:26px;line-height:1.25;font-weight:600}.kpi span{display:block}.kpi small,.note{color:var(--ink2);font-size:14px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left;white-space:normal}th{font-size:14px;font-weight:600;color:var(--ink2)}
.b{display:inline-block;height:10px;background:var(--bar);border-radius:0 4px 4px 0;vertical-align:middle}.track{display:inline-block;width:90px;margin-right:12px;text-align:left}
.warn{background:var(--warn);border-radius:8px;padding:12px 16px;margin:16px 0}
.card{margin:0 0 14px;break-inside:avoid}.head{display:flex;justify-content:space-between;gap:16px;align-items:baseline}
.status{border:1px solid var(--line);border-radius:20px;padding:2px 10px;font-size:14px;white-space:nowrap}
.measures{display:flex;flex-wrap:wrap;gap:4px 24px;margin:10px 0;font-size:15px}ul,ol{margin:6px 0 0;padding-left:20px}li{overflow-wrap:anywhere}
a{color:#1c5cab}.method li{margin-bottom:6px}
@media print{:root{--bg:#fff}body{font-size:12px}main{padding:0;max-width:none}.appendix{break-before:page}.kpi{grid-template-columns:repeat(4,1fr)}
.kpi b{font-size:20px}.kpi small,.note,th,.status{font-size:11px}.measures{font-size:12px}.intro{font-size:14px}h2{margin-top:22px}.b{print-color-adjust:exact;-webkit-print-color-adjust:exact}@page{margin:15mm}}
"""


def e(x) -> str:
    return html.escape(str(x), quote=True)


def plural(n, word) -> str:
    return f"{num(n)} {word}{'s' if n != 1 else ''}"


def signed(mn) -> str:
    return ("+" if mn >= 0.5 else "") + duration(mn)


def page(title, body: list) -> str:
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{e(title)}</title><style>{CSS}</style></head><body><main>{''.join(body)}</main></body></html>")


def kpis(items) -> list:
    o = ['<div class="kpi">']
    o += [f"<div><span>{title}</span><b>{e(value)}</b><small>{e(note)}</small></div>" for title, value, note in items]
    return o + ["</div>"]


def cost_kpi(t) -> tuple:
    note = "value of the AI credits used, at public price"
    gaps = []
    if t["no_credits"]:
        gaps.append(f"missing for {plural(t['no_credits'], 'session')}")
    if t["partial_credits"]:
        gaps.append(f"incomplete for {plural(t['partial_credits'], 'session')}")
    if gaps:
        note += ". Lower bound: cost " + " and ".join(gaps)
    return "Copilot cost", usd(t["credits"]), note


def evidence(f, limit=8) -> list:
    if not (f["commits"] or f["prs"]):
        return []
    o = ["<ul>"]
    for p in f["prs"]:
        url = p["url"] if str(p.get("url", "")).startswith("https://") else "#"
        kind, ref = review_ref(p).split(" ", 1)
        why = f", {p['match']}" if limit > 8 and p.get("match") else ""
        o.append(f'<li>{kind} <a href="{e(url)}">{e(ref)}</a> {e(p["title"])} ({e(p["state"])}{e(why)})</li>')
    for c in f["commits"][:limit]:
        o.append(f'<li><code>{e(c["hash"][:7])}</code> {e(c["title"])}</li>')
    if len(f["commits"]) > limit:
        o.append(f"<li>and {plural(len(f['commits']) - limit, 'more commit')}</li>")
    return o + ["</ul>"]


def estimated_return(gain, credits, config, scope) -> list:
    o = ["<h2>Estimated return</h2>",
         f"<p>Based on the estimates given, Copilot saved a net <strong>{e(duration(gain))}</strong>: "
         "the time the work would have taken without Copilot, minus the human time actually spent. "
         "Abandoned sessions are deducted. Estimates given in days or weeks count "
         f"{e(qty(config['hours_per_day']))} working hours per day and {e(qty(config['days_per_week']))} days per week.</p>"]
    rate, fx = config["hourly_rate_eur"], config["eur_per_usd"]
    if rate and fx and credits is not None:
        value, cost = gain / 60 * rate, credits * USD_PER_CREDIT * fx
        o.append(f"<p>At €{e(num(rate, 2))} per hour, this time is worth <strong>€{e(num(value))}</strong>, "
                 f"for €{e(num(cost, 2))} of credits {scope}.</p>")
    o.append('<p class="note">This is an assumption, not a measurement: it relies on the user\'s own judgement, '
             "session by session. The licence price is not included.</p>")
    return o


def method(config, no_pr, unknown_ends) -> list:
    o = ['<h2>How to read these figures</h2><ul class="method note">',
         f"<li><strong>Active human time</strong>: time between the end of a response and the next prompt, capped at "
         f"{e(num(config['pause_cap_min']))} min, plus time spent answering the agent's requests. Minutes spent on "
         "several sessions in parallel count only once in the totals. Reviewing after the last response "
         "cannot be measured and is not counted.</li>",
         "<li><strong>Cost</strong>: AI credits recorded locally by Copilot, at $0.01 per credit. The subscription already "
         "includes some credits, so this amount is not necessarily extra spending. GitHub's usage report is authoritative.</li>",
         "<li><strong>Commits</strong>: the user's own, made in the project during a session or within the next 30 min. "
         "They accompany the session, without proving that Copilot wrote them.</li>"]
    if no_pr:
        o.append("<li><strong>Pull and merge requests</strong>: some could not be read (“–”) because the gh (GitHub) "
                 "or glab (GitLab) command is missing or not signed in.</li>")
    if unknown_ends:
        o.append(f"<li>{plural(unknown_ends, 'response')} without an end time in VS Code: human time may be overstated there.</li>")
    return o + ["</ul>"]


def render(r, label, summary, config, period, no_pr) -> str:
    t, st = r["total"], r["statuses"]
    o = []
    name = f"{e(config['name'])} · " if config["name"] else ""
    o.append(f"<h1>GitHub Copilot usage, {e(label)}</h1>")
    ongoing = " · month in progress, provisional figures" if datetime.now().astimezone() < period[1] else ""
    o.append(f'<p class="sub">{name}generated on {datetime.now():%Y-%m-%d}{ongoing}</p>')
    if summary:
        o.append(f'<p class="intro">{e(summary)}</p>')

    if t["gain"] is None:
        gain, gain_note = "not estimated", "no estimate given"
    else:
        gain = signed(t["gain"])
        gain_note = f"assumption given for {num(t['gain_n'])} of {plural(t['sessions'], 'session')}"
    detail = [f"{num(st[k])} {k}" for k in STATUSES if st[k]]
    if r["to_describe"]:
        detail.append(f"{r['to_describe']} to describe")
    o += kpis((("Sessions", num(t["sessions"]), ", ".join(detail)),
               ("Active human time", duration(t["human"]), f"the agent worked {duration(t['agent'])}"),
               cost_kpi(t),
               ("Estimated time saved", gain, gain_note)))
    if r["to_describe"]:
        o.append(f'<p class="warn">{plural(r["to_describe"], "session")} without a description: '
                 "cost and time are counted, but not the outcome.</p>")

    done = [f for f in r["cards"] if f["note"] and f["note"]["status"] == "done"]
    if done:
        o.append("<h2>What was delivered</h2><ul>")
        o += [f"<li>{e(f['note']['title'])} <span class=\"note\">({e(f['s'].project)})</span></li>" for f in done]
        o.append("</ul>")

    o.append('<h2>By project</h2><div class="scroll"><table><thead><tr><th scope="col">Project</th><th scope="col">Sessions</th>'
             '<th scope="col">Human time</th><th scope="col">Commits</th><th scope="col">PRs / MRs</th><th scope="col">Cost</th></tr></thead><tbody>')
    top = max((p["credits"] or 0 for _, p in r["projects"]), default=0)
    for project, p in r["projects"]:
        width = round(90 * (p["credits"] or 0) / top) if top else 0
        bar = f'<span class="track"><i class="b" style="width:{width}px"></i></span>'
        o.append(f"<tr><td>{e(project)}</td><td>{p['sessions']}</td><td>{duration(p['human'])}</td><td>{p['commits']}</td>"
                 f"<td>{'–' if no_pr and not p['prs'] else p['prs']}</td><td>{bar}{e(usd(p['credits']))}</td></tr>")
    o.append("</tbody></table></div>")

    if t["gain"] is not None:
        o += estimated_return(t["gain"], t["credits"], config, "over the whole month")
    o += method(config, no_pr, r["unknown_ends"])

    o.append('<section class="appendix"><h2>Appendix: session cards</h2>')
    for f in r["cards"]:
        s, n = f["s"], f["note"]
        o.append(f'<article class="card"><div class="head"><h3>{e(n["title"] if n else "Session to describe")}</h3>'
                 f'<span class="status">{STATUSES[n["status"]] if n else "To describe"}</span></div>')
        models = ", ".join(sorted(s.models, key=s.models.get, reverse=True)[:3])
        o.append(f'<p class="note">{f["start"].astimezone():%Y-%m-%d %H:%M} · {e(s.project)} · {s.source}'
                 f'{" · " + e(models) if models else ""} · {e(s.id[:13])}</p>')
        if n:
            o.append(f'<p class="text">{e(n["summary"])}</p>')
            if n.get("impact"):
                o.append(f'<p class="text"><strong>Value delivered:</strong> {e(n["impact"])}</p>')
            if n.get("deliverables"):
                o.append("<ul>" + "".join(f"<li>{e(x)}</li>" for x in n["deliverables"][:5]) + "</ul>")
        cost = usd(f["credits"]) + (" (incomplete)" if f["credits"] is not None and not s.credits_complete else "")
        o.append(f'<div class="measures"><span>Human time: <b>{duration(f["human"])}</b></span><span>Agent: <b>{duration(f["agent"])}</b></span>'
                 f'<span>Cost: <b>{e(cost)}</b></span><span>{plural(f["prompts"], "prompt")}</span>')
        if f["gain"] is not None:
            o.append(f'<span>Estimated time saved: <b>{signed(f["gain"])}</b></span>')
        if n and n["status"] != "abandoned" and estimate(n):
            o.append(f'<span>Without Copilot (estimate): <b>{e(estimate_text(n))}</b></span>')
        o.append("</div>")
        if f["gain_other_month"]:
            o.append('<p class="note">Session continued the following month: its time saved is counted there.</p>')
        o += evidence(f)
        o.append("</article>")
    o.append("</section>")
    return page(f"GitHub Copilot usage, {label}", o)


def render_session(f, config, no_pr) -> str:
    """Report on one whole session, for the work sessions worth presenting on their own."""
    s, n = f["s"], f["note"]
    start, end = s.start.astimezone(), s.end.astimezone()
    span = (f"{start:%Y-%m-%d}, {start:%H:%M}–{end:%H:%M}" if start.date() == end.date()
            else f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M}")
    models = ", ".join(sorted(s.models, key=s.models.get, reverse=True)[:3])
    name = f"{e(config['name'])} · " if config["name"] else ""
    title = n["title"] if n else "Session to describe"
    o = [f"<h1>{e(title)}</h1>",
         f'<p class="sub">{name}{e(s.project)} · {s.source} · {e(span)}{" · " + e(models) if models else ""}'
         f' · session {e(s.id[:13])} · generated on {datetime.now():%Y-%m-%d}</p>']
    if n:
        o.append(f'<p class="sub">Status: <span class="status">{STATUSES[n["status"]]}</span></p>')
    else:
        o.append('<p class="warn">This session has not been described yet: time and cost are measured, but not the outcome.</p>')

    if f["gain"] is None:
        gain, gain_note = "not estimated", "no estimate given"
    else:
        gain, gain_note = signed(f["gain"]), "assumption given by the user"
        if n["status"] != "abandoned" and estimate(n):
            gain_note += f": {estimate_text(n)} of work without Copilot"
    files = len({x for t in s.turns for x in t["files"]})
    commands = sum(len(t["commands"]) for t in s.turns)
    t = {"no_credits": int(f["credits"] is None), "partial_credits": int(f["credits"] is not None and not s.credits_complete),
         "credits": f["credits"]}
    o += kpis((("Active human time", duration(f["human"]), f"the agent worked {duration(f['agent'])}"),
               cost_kpi(t),
               ("Estimated time saved", gain, gain_note),
               ("Work volume", plural(f["prompts"], "prompt"),
                f"{plural(files, 'file')} changed, {plural(commands, 'command')} run")))

    n = n or {}
    text = lambda key, heading: ["<h2>" + heading + "</h2>", f'<p class="text">{e(n[key])}</p>'] if n.get(key) else []
    items = lambda key, heading, tag="ul": ([f"<h2>{heading}</h2><{tag}>"] + [f"<li>{e(x)}</li>" for x in n[key]] + [f"</{tag}>"]
                                           if n.get(key) else [])
    o += text("context", "Context")
    o += text("summary", "What was done")
    o += items("steps", "Main steps", "ol")
    o += items("deliverables", "What was delivered")
    o += text("verification", "How it was checked")
    o += text("challenges", "Difficulties")
    o += text("impact", "Value delivered")
    o += text("outcome", "Where it stands")
    o += items("next_steps", "Still open")
    parts = phases(s)
    if len(parts) > 1:
        o.append('<h2>Timeline</h2><div class="scroll"><table><thead><tr><th scope="col">Phase</th><th scope="col">When</th>'
                 '<th scope="col">Prompts</th><th scope="col">Files changed</th><th scope="col">Commits</th></tr></thead><tbody>')
        for i, idx in enumerate(parts, 1):
            a, b = s.turns[idx[0]]["start"], max(s.turns[j]["end"] for j in idx)
            when = f"{a.astimezone():%Y-%m-%d %H:%M}–{b.astimezone():%H:%M}"
            n_commits = sum(a <= c["date"] <= b + COMMIT_MARGIN for c in f["commits"])
            o.append(f"<tr><td>{i}</td><td>{e(when)}</td><td>{len(idx)}</td>"
                     f"<td>{len({x for j in idx for x in s.turns[j]['files']})}</td><td>{n_commits}</td></tr>")
        o.append("</tbody></table></div>")
    if f["commits"] or f["prs"]:
        o += ["<h2>Evidence</h2>"]
        if f["commits"]:
            changed = len({x for c in f["commits"] for x in c["files"]})
            plus, minus = sum(c["insertions"] for c in f["commits"]), sum(c["deletions"] for c in f["commits"])
            o.append(f'<p>{plural(len(f["commits"]), "commit")}: {plural(changed, "file")} changed, '
                     f'{num(plus)} lines added and {num(minus)} removed.</p>')
        o += evidence(f, 20)
    if f["gain"] is not None:
        o += estimated_return(f["gain"], f["credits"], config, "for this session")
    o += method(config, no_pr, s.unknown_ends)
    return page(f"Copilot session: {title}", o)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="GitHub Copilot session analysis")
    sp = p.add_subparsers(dest="command", required=True)
    c = sp.add_parser("list", help="list sessions, to describe them or find a large one")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--month")
    g.add_argument("--all", action="store_true", help="every month")
    c.add_argument("--project", help="only projects whose name contains this text")
    c.add_argument("--search", help="only sessions whose prompts contain this text")
    c.add_argument("--sort", choices=("date", "human", "prompts"), default="date")
    c.set_defaults(f=cmd_list)
    c = sp.add_parser("find", help="find a session the user remembers, from words and a period")
    c.add_argument("words", nargs="*", help="words from the prompts, project, branch or files (any of them)")
    c.add_argument("--period", help="today, yesterday, this-week, last-week, this-month, last-month, "
                                    "last-N-days, YYYY-MM, YYYY-MM-DD or YYYY-MM-DD..YYYY-MM-DD")
    c.add_argument("--project", help="only projects whose name contains this text")
    c.add_argument("--limit", type=int, default=10)
    c.add_argument("--git", action="store_true", help="also search commit messages and pull or merge request titles")
    c.set_defaults(f=cmd_find)
    c = sp.add_parser("deep-dive", help="full analysis of a session: overview, then each phase with --phase N")
    c.add_argument("id")
    c.add_argument("--phase", type=int)
    c.set_defaults(f=cmd_deep_dive)
    c = sp.add_parser("check-reviews", help="why pull or merge requests are, or are not, found")
    c.add_argument("id", nargs="?")
    c.add_argument("--month")
    c.set_defaults(f=cmd_check_reviews)
    c = sp.add_parser("doctor", help="field names found in the logs and parsing coverage, without any content")
    c.set_defaults(f=cmd_doctor)
    c = sp.add_parser("extract", help="filtered extract of a session, to write its summary")
    c.add_argument("id")
    c.add_argument("--all-turns", action="store_true", help="do not omit the middle of long sessions")
    c.set_defaults(f=cmd_extract)
    c = sp.add_parser("annotate", help="save a session's description")
    c.add_argument("id")
    c.add_argument("--file", required=True)
    c.set_defaults(f=cmd_annotate)
    c = sp.add_parser("annotate-month", help="save a month's summary")
    c.add_argument("month")
    c.add_argument("--file", required=True)
    c.set_defaults(f=cmd_annotate_month)
    c = sp.add_parser("report", help="create the HTML report of a month or of one session")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--month")
    g.add_argument("--session", help="ID of one session: report on the whole session")
    c.add_argument("--output")
    c.set_defaults(f=cmd_report)
    args = p.parse_args()
    args.f(args, load_config())


if __name__ == "__main__":
    main()

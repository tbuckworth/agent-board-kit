"""Latest recorded plans for Mail's exact senders. Mail receives checklist text, statuses and source metadata.

Native tool results and explicit Researcher progress records confirm changes; conversation prose, sidechains and
failed calls cannot mark a step complete. The
private incremental cache uses sources.read_appended, so a large transcript is read once and then only its new end.
"""
import functools
import hashlib
import json
import logging
import math
import os
import re
import socket
import sqlite3
from pathlib import Path

from . import sources

CACHE = sources.BOARD_STATE / "mail-plans"
CONFIG = Path(os.environ.get("AGENT_BOARD_MAIL_PLANS_CONFIG") or sources.HOME / ".config/agent-board/mail-plans.json")
STATUSES = ("pending", "in_progress", "completed")
EXPERIMENT_ID_RE = re.compile(r"[A-Za-z][\w-]*")
STALE_SECONDS = 86400     # a reading older than a day is explicitly labelled; its recorded steps are still shown
# the Researcher's state.md statuses for a run that has ended (its closed runs show no active or upcoming step)
TERMINAL = ("complete", "failed", "aborted_rethink", "timed_out")
LOG = logging.getLogger(__name__)


def _researcher_binding(text):
    """An initial Researcher task envelope, never an embedded example or a path mentioned in prose."""
    lines = [line for _, line in sources.markdown_lines(text) if line.strip()]
    starts = ("# Injected Runtime Configuration", "# Autonomous Email Handoff", "# Autonomous Research Step Executor")
    if not lines or lines[0] not in starts:
        return None
    headings = [line for line in lines if line in starts[1:]]
    if len(headings) > 1:
        raise ValueError("the initial task identifies several Researcher handoffs")
    if len(headings) != 1:
        return None
    text = "\n".join(lines)
    if headings[0] == "# Autonomous Email Handoff":
        run = re.search(r"^- Run directory on the run host: (/[^\n]+)$", text, re.M)
        plugin = re.search(r"^- Plugin directory on the run host: (/[^\n]+)$", text, re.M)
        hosts = re.findall(r"^- Run host SSH alias: ([^\n]+)$", text, re.M)
        if run and plugin:
            if len(hosts) != 1:
                raise ValueError("the research handoff has no unambiguous host")
            return run.group(1), plugin.group(1), hosts[0]
        return None
    if "# Autonomous Research Step Executor" in text:
        run = re.search(r"^The argument is: \*\*\d+ (/[^\n]+)\*\*$", text, re.M)
        roots = re.findall(r"^- Plugin root: (/[^\n]+)$", text, re.M)
        if len(roots) > 1:
            raise ValueError("the runtime configuration names several plugin roots")
        if roots:
            return (run.group(1), roots[0], None) if run else None
        workflow = re.search(r"^\s*Read (/[^\n]+?)/docs/WORKFLOW.md\s*$", text, re.M)
        return (run.group(1), workflow.group(1), None) if run and workflow else None
    return None


def _bind(state, content):
    text = sources.message_text(content, "\n").strip()
    if not text or text.startswith(("# AGENTS.md instructions", "<environment_context>")):
        return
    if state.get("assignment_seen"):
        return
    state["assignment_seen"] = True
    binding = _researcher_binding(text)
    if binding:
        bindings = state.setdefault("researcher", [])
        if list(binding) not in bindings:
            bindings.append(list(binding))


def _timestamp(value):
    try:
        ts = sources.iso_ts(value) if isinstance(value, str) else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return ts if math.isfinite(ts) and ts > 0 else None


def _steps(items, text_key):
    if not isinstance(items, list) or any(not isinstance(i, dict) or not isinstance(i.get(text_key), str)
                                          or not i[text_key].strip() for i in items):
        raise ValueError("the recorded checklist is not understood")
    return [{"text": i[text_key], "status": i.get("status") if i.get("status") in STATUSES else "unknown"}
            for i in items]


def parse(lines, state, path, *, cli, sid):
    """Parse complete transcript lines for cli/sid into the incremental state (None on first read); path is the
    read_appended parser interface's source path. Returns state, changed in place, containing plan data, pending
    plan calls and explicit Researcher bindings alone. No writes; raises ValueError for unreadable plan records.
    """
    state = state or {"plan": None, "pending": {}}
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            raise ValueError("a transcript record could not be read") from None
        if not isinstance(d, dict) or d.get("isSidechain"):
            continue
        if cli == "claude" and d.get("sessionId") != sid:
            continue
        ts = _timestamp(d.get("timestamp"))
        if cli == "codex":
            p = d.get("payload")
            if d.get("type") == "session_meta" and isinstance(p, dict) and p.get("id") != sid:
                raise ValueError("the transcript belongs to another session")
            if d.get("type") != "response_item" or not isinstance(p, dict):
                continue
            if p.get("type") == "message" and p.get("role") == "user":
                _bind(state, p.get("content"))
            elif p.get("type") == "message" and p.get("role") == "assistant":
                state["assignment_seen"] = True
            elif p.get("type") in ("function_call", "custom_tool_call", "reasoning"):
                state["assignment_seen"] = True
            if p.get("type") == "function_call" and p.get("name") in ("update_plan", "functions.update_plan"):
                if not isinstance(p.get("call_id"), str) or not p["call_id"]:
                    raise ValueError("the plan call has no identity")
                try:
                    data = json.loads(p.get("arguments", ""))
                except (TypeError, ValueError):
                    data = None
                state["pending"][p["call_id"]] = {"items": data.get("plan") if isinstance(data, dict) else None,
                                                  "updated_at": ts}
            elif p.get("type") == "function_call_output":
                update = state["pending"].pop(p.get("call_id"), None)
                if update and p.get("output") == "Plan updated":
                    state["plan"] = {"steps": _steps(update["items"], "step"),
                                     "updated_at": update["updated_at"], "source": "Codex plan"}
        else:
            msg = d.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if d.get("type") == "user" and not d.get("isMeta"):
                _bind(state, content)
            elif d.get("type") == "assistant":
                state["assignment_seen"] = True
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if d.get("type") == "assistant" and b.get("type") == "tool_use" and b.get("name") == "TodoWrite":
                    if not isinstance(b.get("id"), str) or not b["id"]:
                        raise ValueError("the checklist call has no identity")
                    data = b.get("input")
                    state["pending"][b["id"]] = {"items": data.get("todos") if isinstance(data, dict) else None,
                                                "updated_at": ts}
                elif d.get("type") == "user" and b.get("type") == "tool_result":
                    update = state["pending"].pop(b.get("tool_use_id"), None)
                    if update and not b.get("is_error"):
                        state["plan"] = {"steps": _steps(update["items"], "content"),
                                         "updated_at": update["updated_at"], "source": "Claude checklist"}
    return state


def _workflow_checklist(text):
    """The last specific plan section, with its position; older checklist versions are not concatenated."""
    out, level, start, latest = [], None, None, (None, [])
    for pos, line in sources.markdown_lines(text):
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading:
            n = len(heading.group(1))
            if heading.group(2).casefold() in ("workflow progress", "plan", "latest plan", "updated plan"):
                if out:
                    latest = start, out
                level, start, out = n, pos, []
            elif level is not None and n <= level:
                if out:
                    latest = start, out
                level, out = None, []
        if level is not None and (item := re.match(r"^\s*[-*] \[([ xX>])\] (.+)$", line)):
            out.append(item.groups())
            start = pos
    return (start, out) if out else latest


def settings():
    """Return authorized Researcher roots and exact operator-verified run/log bindings. Reads CONFIG, whose defaults
    are the Researcher checkout <repos root>/researcher, its output directory and RESEARCHER_OUTPUT_DIR when set;
    writes nothing. Raises OSError/ValueError for unreadable or invalid settings.
    """
    plugin = sources.REPOS_ROOT / "researcher"
    runs = [os.environ["RESEARCHER_OUTPUT_DIR"]] if os.environ.get("RESEARCHER_OUTPUT_DIR") else []
    defaults = {"run_roots": runs + [str(plugin / "output")], "plugin_roots": [str(plugin)], "runner_logs": {}}
    cfg = sources.load_config(defaults, CONFIG)
    if set(cfg) != set(defaults):
        raise ValueError("unknown Mail plan setting")
    for key in ("run_roots", "plugin_roots"):
        if not isinstance(cfg[key], list) or not cfg[key] or any(
                not isinstance(p, str) or not Path(p).is_absolute() for p in cfg[key]):
            raise ValueError("%s must list absolute authorized roots" % key)
        cfg[key] = [Path(p).resolve() for p in cfg[key]]
    logs = cfg["runner_logs"]
    if not isinstance(logs, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                        or not Path(k).is_absolute() or not Path(v).is_absolute()
                                        for k, v in logs.items()):
        raise ValueError("runner_logs must map absolute run directories to verified log paths")
    cfg["runner_logs"] = {Path(k).resolve(): Path(v) for k, v in logs.items()}
    return cfg


def _inside(path, roots):
    resolved = path.resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        raise ValueError("the research source is outside its authorized roots")
    return resolved


def _reference(text, titles):
    text = text.strip().casefold().removeprefix("the ")
    number = re.fullmatch(r"(?:step\s+)?(\d+)", text)
    if number and int(number[1]) in titles:
        return int(number[1])
    words = re.sub(r"[^\w]+", " ", text).strip()
    matches = [n for n, title in titles.items() if words and words in re.sub(r"[^\w]+", " ", title.casefold())]
    if len(matches) != 1:
        raise ValueError("the reopened workflow step is not unambiguous")
    return matches[0]


def _progress_events(text, titles):
    events = []
    for pos, line in sources.markdown_lines(text):
        record = re.match(r"^#{1,6}\s+Step (\d+) (complete[d]?|reopened|in progress|started)\b(.*)$", line, re.I)
        if not record:
            continue
        n, status, detail = int(record[1]), record[2].casefold(), record[3]
        events.append((pos, "completed" if status.startswith("complete") else "reopen", n))
        returned = re.search(r"\b(?:return to|reopen|restart|revisit)\s+(.+?)(?:[.;,]|$)", detail, re.I)
        if returned:
            events.append((pos, "reopen", _reference(returned[1], titles)))
    return events


def _apply_progress(statuses, events):
    for _, status, n in events:
        if n not in statuses:
            raise ValueError("the progress record names a step outside the workflow")
        if status == "reopen":
            for later in statuses:
                if later >= n:
                    statuses[later] = "unknown"
            statuses[n] = "in_progress"
        else:
            statuses[n] = "completed"


def _parse_runner(lines, state, path):
    """Incremental log parser retaining exact run markers and progress alone; never stores log prose."""
    state = state or {"current": None, "runs": {}}
    for line in lines:
        line = line.decode("utf-8").strip()
        timestamp, sep, message = line.partition(" ")
        # A scheduler may start a new worker before the runner identifies its run. Do not carry the old binding over it.
        if re.fullmatch(r"\d{2}:\d{2}:\d{2} worker: (?:starting|resuming) .+", message):
            state["current"] = None
        marker = re.fullmatch(r"(?:Created run directory:|Resuming in-progress run:) (.+)", message)
        if marker:
            state["current"] = str(Path(marker[1]).resolve())
            state["runs"].setdefault(state["current"], [])
        completed = re.fullmatch(r"Step (\d+) completed\. State now at step (\d+), status: (.+)", message)
        started = re.fullmatch(r"(?:Starting|Retrying) step (\d+).*", message)
        if state["current"] and (completed or started):
            ts = _timestamp(timestamp) if sep else None
            if ts is None:
                raise ValueError("the runner progress record has no valid time")
            events = state["runs"][state["current"]]
            if completed:
                n, at, status = int(completed[1]), int(completed[2]), completed[3]
                events.append((ts, "completed", n))
                if at < n or status == "audit_remediating":
                    events.append((ts, "reopen", at + 1 if at < n else at))
            else:
                events.append((ts, "reopen", int(started[1])))
    return state


def _runner_events(run, cfg):
    """Read the run's verified per-run log (runner_logs), using only matching exact run markers; none without one."""
    path = cfg["runner_logs"].get(run)
    if path is None:
        return [], None
    path = _inside(path, cfg["run_roots"] + cfg["plugin_roots"])
    key = hashlib.sha256(str(path).encode()).hexdigest()
    cache = CACHE / "runner-v1" / (key + ".json")
    with sources.file_lock(cache.with_suffix(".lock")):
        records = sources.read_appended([(str(path), _parse_runner)], 0, cache, LOG.warning)
    runs = records.get(str(path), {}).get("runs", {})
    if set(runs) != {str(run)}:
        raise ValueError("the configured runner log does not identify its run")
    events = runs.get(str(run), [])
    return events, max((event[0] for event in events), default=None)


def _legacy_experiments(text):
    """Structured experiment headings or ID/name tables from a legacy plan; no prose-based status inference.
    Explicit order tables replace catalogues; otherwise headings, then ID/name tables, preserve document order.
    """
    headings, tables, active, scope, ordered = [], [], None, 0, False
    identifier = r"(?:(?:Experiment|Exp\.?|E)[ -]*)?(\d+)"
    for pos, line in sources.markdown_lines(text):
        heading = re.match(r"^#{1,6}\s+(.+)$", line)
        if heading:
            scope, active = pos, None
            ordered = bool(re.search(r"\b(?:order|ordered|ranked)\b", heading[1], re.I))
            if re.match(r"^(?:Experiment|Exp\.?|E)[ -]*\d", heading[1], re.I):
                match = re.fullmatch(identifier + r"(?:\s*(?::|—|–|-|\()\s*(.*))?", heading[1], re.I)
                if not match:
                    raise ValueError("the legacy experiment heading has an ambiguous ID")
                headings.append((int(match[1]), (match[2] or "").strip(" :—–-()")))
        if not line.startswith("|"):
            active = None
            continue
        cells = [c.strip().strip("*` ") for c in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r"[-: ]+", c) for c in cells):
            continue
        if active is None:
            keys = [c.casefold() for c in cells]
            id_col = next((i for i, k in enumerate(keys) if k in ("#", "id", "exp", "exp.", "experiment")), None)
            title_col = next((i for i, k in enumerate(keys)
                              if i != id_col and k in ("name", "experiment", "component", "description")), None)
            if id_col is not None and title_col is not None:
                active = {"id": id_col, "title": title_col, "scope": scope, "ordered": ordered, "entries": []}
                tables.append(active)
            continue
        if max(active["id"], active["title"]) >= len(cells):
            raise ValueError("the legacy experiment table has an incomplete row")
        match = re.fullmatch(identifier, cells[active["id"]], re.I)
        label = cells[active["title"]]
        if not match or not label:
            raise ValueError("the legacy experiment table has an invalid ID or empty title")
        active["entries"].append((int(match[1]), label))
    explicit = [t for t in tables if t["ordered"]]
    if explicit:
        latest = explicit[-1]["scope"]
        entries = [item for t in explicit if t["scope"] == latest for item in t["entries"]]
    else:
        entries = headings or [item for t in tables for item in t["entries"]]
    if not entries or len({n for n, _ in entries}) != len(entries):
        raise ValueError("the legacy experiment plan has no unambiguous structured list")
    return entries


def _record_scalar(value):
    """A plain/quoted scalar in the recorded experiment schema; complex YAML values are not evaluated."""
    first, _, rest = value.partition("\n")
    if not first.strip() and rest.strip():
        raise ValueError("the experiment scalar contains nested data")
    parts = value.strip().splitlines()
    if parts and parts[0] in (">", ">-", "|", "|-"):
        parts = parts[1:]
    elif parts and not parts[0].startswith(('"', "'")) and any(
            re.match(r"(?:-\s|[^\s:#][^:]*:(?:\s|$))", part.strip()) for part in parts[1:]):
        raise ValueError("the experiment scalar contains nested data")
    value = " ".join(part.strip() for part in parts)
    if value.startswith('"'):
        parsed = json.loads(value)
        if not isinstance(parsed, str):
            raise ValueError("the experiment field is not a string")
        return parsed
    if value.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')*'", value):
            raise ValueError("the experiment field has invalid quoting")
        return value[1:-1].replace("''", "'")
    if value.startswith(("!", "&", "*", "[", "{", "|", ">")):
        raise ValueError("the experiment field is not a supported scalar")
    return value


def _record_list(value):
    """Recorded flat scalar lists in block or flow notation; nested/ambiguous syntax is rejected."""
    if value.strip().startswith("["):
        value = value.strip()
        if not value.endswith("]"):
            raise ValueError("the recorded order has an unclosed list")
        items = value[1:-1].split(",") if value[1:-1].strip() else []
    else:
        if value.partition("\n")[0].strip():
            raise ValueError("the recorded order is not a list")
        items = []
        for line in value.splitlines()[1:]:
            if not line.strip():
                continue
            item = re.fullmatch(r" *- (.+)", line)
            if not item:
                raise ValueError("the recorded order has a malformed item")
            items.append(item[1])
    return [_record_scalar(item) for item in items]


def _experiment_identity(value):
    if re.fullmatch(r"exp-[\w-]+", value, re.I):
        return value
    number = re.fullmatch(r"(?:(?:E|Exp|Experiment)[ -]*)?(\d+)", value, re.I)
    if number:
        return "exp-%03d" % int(number[1])
    if not EXPERIMENT_ID_RE.fullmatch(value):
        raise ValueError("the state experiment ID is unsafe or ambiguous")
    return value


def _experiment_records(block):
    """Raw mapping items in a recorded sequence. Only fields needed to display experiments are decoded.
    No I/O or input mutation; returns fresh records and rejects malformed sequence/mapping structure.
    """
    chunks, row, indent = [], None, None
    for line in block.splitlines()[1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"^( *)- ([a-z_]+):\s*(.*)$", line)
        if indent is None:
            if not item:
                raise ValueError("the recorded experiment sequence has no mapping items")
            indent = len(item[1])
        if item and len(item[1]) == indent:
            row = [" " * (indent + 2) + item[2] + ": " + item[3]]
            chunks.append(row)
        else:
            if len(line) - len(line.lstrip()) <= indent:
                raise ValueError("the recorded experiment sequence has a malformed item")
            row.append(line)
    wanted = ("experiment_id", "id", "exp", "exp_num", "experiment", "unit", "component", "title", "name",
              "status", "execution_order", "execution_position", "experiments")
    return [{k: _record_list(v) if k == "experiments" else _record_scalar(v)
             for k, v in sources.mapping_blocks(chunk, indent + 2).items() if k in wanted} for chunk in chunks]


def _state_experiments(text):
    """Explicit experiment sequences, nested experiment maps or phase orders in state frontmatter.
    Decodes identity/title/status/order alone; criteria and unrelated fields never become checklist text.
    No I/O or input mutation; returns fresh ordered records, None without a plan, or raises on ambiguity.
    """
    blocks = sources.frontmatter_blocks(text)
    keys = [key for key in ("experiment_plan", "approved_experiments") if key in blocks]
    if not keys:
        return None
    if len(keys) != 1 or blocks[keys[0]].partition("\n")[0].strip():
        raise ValueError("the state does not identify one supported experiment sequence")
    block = blocks[keys[0]]
    first = next((line.strip() for line in block.splitlines()[1:] if line.strip()), "")
    if first.startswith("- "):
        records = _experiment_records(block)
    else:
        nested = sources.mapping_blocks(block.splitlines()[1:], 2)
        if "experiments" in nested:
            records = _experiment_records(nested["experiments"])
        elif "execution_phases" in nested:
            phases = _experiment_records(nested["execution_phases"])
            if any("experiments" not in phase for phase in phases):
                raise ValueError("the recorded phase has no experiment list")
            records = [{"id": eid} for phase in phases for eid in phase["experiments"]]
        else:
            raise ValueError("the state has no supported experiment sequence")
    for record in records:
        if "experiment_id" in record:
            identity = record["experiment_id"]
            if not EXPERIMENT_ID_RE.fullmatch(identity):
                raise ValueError("the recorded experiment directory ID is unsafe")
        else:
            identity = next((record[k] for k in ("id", "exp", "exp_num", "experiment", "unit") if record.get(k)), "")
            record["experiment_id"] = _experiment_identity(identity)
        record["_recorded_id"] = identity
        record["component"] = next((record[k] for k in ("component", "title", "name") if record.get(k)), "")
        if "execution_position" in record and "execution_order" not in record:
            record["execution_order"] = record["execution_position"]
    ids = [r["experiment_id"] for r in records]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("the state experiment IDs are missing, unsafe or duplicated")
    selection_block = blocks.get("experiment_plan_selection", "")
    if selection_block.partition("\n")[0].strip():
        raise ValueError("the state experiment selection is not a supported mapping")
    selection = sources.mapping_blocks(selection_block.splitlines()[1:], 2)
    if "order" in selection:
        order = [value if value in ids else _experiment_identity(value) for value in _record_list(selection["order"])]
        if len(order) != len(ids) or set(order) != set(ids):
            raise ValueError("the selected experiment order does not match the recorded plan")
        by_id = {r["experiment_id"]: r for r in records}
        records = [by_id[eid] for eid in order]
    elif any("execution_order" in r for r in records):
        ranks = [r.get("execution_order", "") for r in records]
        if len(set(ranks)) != len(ranks) or any(not re.fullmatch(r"[1-9]\d*", rank) for rank in ranks):
            raise ValueError("the experiment execution order is ambiguous")
        records.sort(key=lambda r: int(r["execution_order"]))
    return records


def _execution_status(value):
    value = value.upper()
    if value in ("PASS", "FAIL", "INCONCLUSIVE", "COMPLETED", "COMPLETE"):
        return "completed"
    if value in ("NOT_RUN", "NOT_RUN_FAIL_FAST", "SKIPPED"):
        return "not_run"
    return value.lower() if value.lower() in STATUSES else "unknown"


def _numbered_experiment_id(run, number):
    """Resolve a recorded numeric alias only within its run; reject competing directory spellings.
    Reads directory names alone, writes nothing. Returns the sole directory ID or the canonical planned ID.
    """
    directory = _inside(run / "experiments", [run])
    matches = [p.name for p in directory.glob("exp-*")
               if re.fullmatch(r"exp-\d+", p.name) and int(p.name[4:]) == number]
    if len(matches) > 1:
        raise ValueError("several experiment directories identify the same experiment")
    return matches[0] if matches else _experiment_identity(str(number))


def _experiment_plan(run, state_path, state_text):
    """The current methods order or legacy experiment plan and recorded execution evidence within this run.
    Results record finished work regardless of scientific outcome; later starts or statuses can reopen it.
    """
    order = _inside(run / "methods-order.json", [run])
    kind, labels, statuses_by_id = "ordered", {}, {}
    state = _state_experiments(state_text) if not order.exists() else None
    if state is not None:
        kind, order = "state", state_path
        for record in state:
            if record["_recorded_id"] != record["experiment_id"]:
                record["experiment_id"] = _numbered_experiment_id(run, int(record["experiment_id"][4:]))
        if len({r["experiment_id"] for r in state}) != len(state):
            raise ValueError("the state experiment aliases identify the same directory")
        labels = {r["experiment_id"]: r.get("component") or r["experiment_id"] for r in state}
        statuses_by_id = {r["experiment_id"]: _execution_status(r["status"]) for r in state if r.get("status")}
        ids = list(labels)
    elif not order.exists():
        kind = "legacy"
        order = _inside(run / "experiment-plan.md", [run])
        if not order.exists():
            return None
        entries = _legacy_experiments(order.read_text())
        for number, title in entries:
            eid = _numbered_experiment_id(run, number)
            labels[eid] = title or eid
        ids = list(labels)
    else:
        ids = json.loads(order.read_text())
        if (not isinstance(ids, list) or any(not isinstance(i, str) or not re.fullmatch(r"exp-[\w-]+", i) for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("the experiment order must contain unique experiment directory names")
    steps, recorded_at = [], order.stat().st_mtime
    updated = recorded_at
    for eid in ids:
        directory = _inside(run / "experiments" / eid, [run])
        if directory.name != eid:
            raise ValueError("the experiment directory redirects to another experiment")
        label = labels.get(eid, eid)
        evidence = [(recorded_at, 2, statuses_by_id[eid])] if eid in statuses_by_id else []
        for name, status in (("plan.md", None), ("started", "in_progress"), ("results.md", "completed")):
            path = _inside(directory / name, [run])
            if not path.exists():
                continue
            modified = path.stat().st_mtime
            updated = max(updated, modified)
            if name == "plan.md":
                text = path.read_text()
                title = next((line[2:].strip() for _, line in sources.markdown_lines(text)
                              if line.startswith("# ")), "")
                label = re.sub(r"^Experiment Plan:\s*", "", title, flags=re.I).strip() or label
                recorded = sources.frontmatter(path).get("status")
                if recorded:
                    evidence.append((modified, 2, _execution_status(recorded)))
            elif name == "started" or path.read_text().strip():
                evidence.append((modified, 1 if status == "completed" else 0, status))
        status = max(evidence)[2] if evidence else "pending" if kind == "ordered" else "unknown"
        steps.append({"text": label, "status": status})
    LOG.debug("Read an ordered Researcher plan with %d experiments", len(steps))
    note = {"legacy": "Legacy experiment plan; unrecorded execution remains unknown.",
            "state": "Recorded experiment plan from run state; unrecorded execution remains unknown.",
            "ordered": "Recorded experiment execution order."}[kind]
    return {"steps": steps, "source": "Researcher experiments", "updated_at": updated, "specific": True,
            "note": note + " Completion records finished work, regardless of outcome."}


def _closed_run(plan, fields):
    """For an explicitly terminal run, demote unresolved active/upcoming work without inventing completion.
    Mutates and returns plan; performs no I/O. Explicit completed/not-run/unknown records remain intact.
    """
    if fields.get("status") in TERMINAL:
        for step in plan["steps"]:
            if step["status"] in ("in_progress", "pending"):
                step["status"] = "unknown"
        plan["note"] += " Run is closed; unresolved execution is not active."
    return plan


def researcher_plan(bindings, host):
    """Read the explicit run/plugin/host bindings for the local mailroom host. Returns its plan, or None without a
    binding. Reads authorized state/experiment/workflow sources and configured runner records;
    caches runner progress privately. The internal specific flag distinguishes recorded plans/progress from
    a generic outline. Raises OSError for unreadable files, ValueError for unauthorized/ambiguous sources or an
    unrecognised definition. A step number alone never checks off earlier steps.
    """
    if not bindings:
        return None
    if len(bindings) != 1:
        raise ValueError("this session is associated with several research runs")
    run_path, plugin_path, run_host = bindings[0]
    if run_host is not None and run_host not in (host, socket.gethostname(), "local"):
        raise ValueError("the research run is on another host")
    cfg = settings()
    run = _inside(Path(run_path), cfg["run_roots"])
    plugin = Path(plugin_path).resolve()
    if run in cfg["run_roots"] or plugin not in cfg["plugin_roots"]:
        raise ValueError("the handoff does not identify an authorized run and plugin")
    if Path(run_path).name != run.name:
        raise ValueError("the run path redirects to another run")
    path = _inside(run / "state.md", [run])
    fields = sources.frontmatter(path)
    if fields.get("run_id") != run.name:
        raise ValueError("the research state does not identify the bound run")
    text = path.read_text()
    status = fields.get("status", "unknown").replace("_", " ")
    note = "Recorded workflow state: %s; recorded step: %s." % (status, fields.get("current_step", "unknown"))
    experiments = _experiment_plan(run, path, text)
    plan_pos, checklist = _workflow_checklist(text)
    updated = path.stat().st_mtime
    # Workflow progress is execution state, not a replacement experiment plan. Only a newer specific checklist
    # supersedes that order here; reading() still compares its time with the session's native checklist.
    if experiments is not None and (not checklist or experiments["updated_at"] >= updated):
        experiments["note"] += " " + note
        return _closed_run(experiments, fields)
    workflow_path = _inside(plugin / "docs" / "WORKFLOW.md", [plugin])
    workflow = workflow_path.read_text()
    titles = {int(n): title for n, title in re.findall(r"^## Step (\d+): (.+)$",
                                                      workflow.split("## State Management")[0], re.M)}
    if not titles:
        raise ValueError("the research workflow has no recorded steps")
    state_events = _progress_events(text, titles)
    log_events, log_time = _runner_events(run, cfg)
    if checklist:
        steps = [{"text": label, "status": {"x": "completed", "X": "completed", ">": "in_progress",
                                              " ": "pending"}[mark]} for mark, label in checklist]
        # Only unambiguous workflow step identifiers can join a specific plan to later progress records.
        mapped = {}
        for i, step in enumerate(steps):
            numbered = re.match(r"^(?:Step\s+)?(\d+)[.):\s]", step["text"], re.I)
            matches = [int(numbered[1])] if numbered else [n for n, title in titles.items()
                                                         if step["text"].casefold() == title.casefold()]
            if len(matches) == 1 and matches[0] in titles:
                mapped.setdefault(matches[0], []).append(i)
        mapped = {n: indices[0] for n, indices in mapped.items() if len(indices) == 1}
        statuses = {n: steps[mapped[n]]["status"] if n in mapped else "unknown" for n in titles}
        _apply_progress(statuses, [e for e in state_events if e[0] > plan_pos])
        _apply_progress(statuses, [e for e in log_events if e[0] > updated])
        for n, i in mapped.items():
            steps[i]["status"] = statuses[n]
    else:
        statuses = dict.fromkeys(titles, "unknown")
        _apply_progress(statuses, [e for e in log_events if e[0] <= updated])
        _apply_progress(statuses, state_events)
        _apply_progress(statuses, [e for e in log_events if e[0] > updated])
        steps = [{"text": "%s. %s" % (n, title), "status": statuses[n]} for n, title in titles.items()]
    if log_events:
        note += " Includes verified runner progress records."
    if any(s["status"] == "unknown" for s in steps):
        note += " Unrecorded or reopened downstream completion remains unknown."
    return _closed_run({"steps": steps, "source": "Researcher workflow", "updated_at": max(updated, log_time or 0),
                        "note": note, "specific": bool(checklist or state_events or log_events)}, fields)


def claude_tasks(sid):
    """Claude's native task lists keyed by this exact session id, across its logins. Custom shared list IDs are
    deliberately not guessed. Returns the newest plan or None; reads task files, writes nothing. Only subjects
    and statuses are retained. Raises OSError for unreadable files and ValueError for malformed task records.
    """
    candidates = []
    for _, home in sources.claude_logins():
        paths = sorted((Path(home) / "tasks" / sid).glob("[0-9]*.json"), key=lambda p: int(p.stem))
        if not paths:
            continue
        items = [sources.read_json(p) for p in paths]
        if any(not isinstance(i, dict) for i in items):
            raise ValueError("a native task is not understood")
        updated = max(p.stat().st_mtime for p in paths)
        candidates.append({"steps": _steps([i for i in items if i.get("status") != "deleted"], "subject"),
                           "updated_at": updated, "source": "Claude tasks"})
    return max(candidates, key=lambda p: p["updated_at"]) if candidates else None


def reading(agent, now):
    """Read agent's latest checklist ({cli, id, name, cwd, host}), at epoch time now. Returns a plan object including
    explicit absence/read errors, without source paths or transcripts. Reads routing-selected native sources and
    the bound Researcher state; writes a private incremental plan cache under CACHE, holding its per-session lock.
    Bound Researcher reads also check root settings and any verified per-run log. Expected source errors are
    returned as unavailable and logged; unexpected programming errors propagate.
    """
    base = {"agent": agent.get("name") or agent["cli"], "steps": [], "updated_at": None, "stale": None,
            "source": None, "availability": "unavailable", "note": ""}
    if agent["cli"] not in ("claude", "codex") or not sources.SESSION_ID_RE.fullmatch(agent["id"] or ""):
        return dict(base, note="This sender has no supported session identity.")
    try:
        tasks = claude_tasks(agent["id"]) if agent["cli"] == "claude" else None
        try:
            path, _ = sources.conversation(agent)
        except LookupError:
            if not tasks:
                raise
            path = None
        plan, record = None, {}
        if path is not None:
            cache = CACHE / "v3" / (agent["cli"] + "-" + agent["id"] + ".json")
            parser = functools.partial(parse, cli=agent["cli"], sid=agent["id"])
            CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
            with sources.file_lock(cache.with_suffix(".lock")):
                records = sources.read_appended([(str(path), parser)], 0, cache, LOG.warning)
            record = records.get(str(path), {})
            plan = record.get("plan")
        if tasks and (not plan or tasks["updated_at"] > (plan["updated_at"] or 0)):
            plan = tasks
        research = researcher_plan(record.get("researcher"), agent["host"])
        if research is not None:
            specific = research.pop("specific")
            if not plan or (specific and research["updated_at"] >= (plan["updated_at"] or 0)):
                plan = research
        if not plan:
            return dict(base, availability="absent", note="No recorded checklist for this session.")
        updated = plan["updated_at"]
        return dict(base | plan, availability="available" if plan["steps"] else "absent",
                    stale=now - updated > STALE_SECONDS if updated is not None else None,
                    note=plan.get("note", "") if plan["steps"] else "The latest recorded checklist is empty.")
    except (OSError, sqlite3.Error, LookupError, ValueError) as e:
        LOG.warning("Mail plan for %s %s could not be read: %s", agent["cli"], agent["id"], type(e).__name__)
        return dict(base, note="The session's plan source could not be read.")


def for_message(store, thread, sent_id, now):
    """Read the latest plan for sent_id in thread from the read-only MailStore store at epoch now. Returns the plan
    or explicit unavailability; remote/unrouted mail never borrows a plan. Reads the routing database and sources;
    reading() owns the private cache writes. Expected store errors are logged and returned as unavailable.
    """
    unavailable = {"availability": "unavailable", "agent": None, "source": None, "updated_at": None,
                   "stale": None, "steps": [], "note": "No local session is recorded for this message."}
    try:
        agent = store.sent_agents([sent_id], thread=thread).get(sent_id)
    except (OSError, sqlite3.Error):
        LOG.warning("Mail plan sender lookup failed for message s%d", sent_id)
        return dict(unavailable, note="The message's session identity could not be read.")
    return reading(agent, now) if agent else unavailable

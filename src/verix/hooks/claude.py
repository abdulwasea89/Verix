"""Conservative Claude Code adapter: exact full-file reads only become complete evidence."""

import json
from pathlib import Path
import shlex
import sys
import tempfile

from verix.engine.git import VerixError, digest
from verix.engine.service import identifier, relevant

# Agents may ignore a timed-out hook, so allow time for a busy machine to answer.
TIMEOUT_SECONDS = 60
ATTEMPTS = 3


def _installed(handler, subcommand: str) -> bool:
    command = handler.get("command") if isinstance(handler, dict) else None
    return isinstance(command, str) and command.endswith(f" -m verix {subcommand}")


def install(root, agent="claude-code"):
    codex = agent == "codex"
    directory = root / (".codex" if codex else ".claude")
    if directory.is_symlink() or directory.is_junction():
        raise VerixError("Agent configuration directory cannot be a symlink")
    directory.mkdir(exist_ok=True)
    config = directory / "config.toml"
    if codex and config.is_symlink():
        raise VerixError("Agent configuration cannot be a symlink")
    target = directory / ("hooks.json" if codex else "settings.local.json")
    if target.is_symlink():
        raise VerixError("Agent settings cannot be a symlink")
    data = json.loads(target.read_text()) if target.exists() else {}
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise VerixError("Agent settings and hooks must be JSON objects")
    hooks = data.setdefault("hooks", {})
    subcommand = "codex-hook" if codex else "hook"
    command = f"{shlex.quote(sys.executable)} -m verix {subcommand}"
    for event, matcher in (
        ("SessionStart", None),
        ("PreToolUse", None if codex else "Read|Edit|Write"),
        ("PostToolUse", None if codex else "Read|Edit|Write"),
        ("PreCompact", None),
    ):
        handler = {"type": "command", "command": command, "timeout": TIMEOUT_SECONDS}
        entry = {"hooks": [handler]}
        if matcher:
            entry["matcher"] = matcher
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise VerixError(f"Agent {event} hooks must be a list")
        # Replace earlier Verix handlers, even from another interpreter, so none run twice.
        kept, position = [], None
        for existing in entries:
            handlers = existing.get("hooks") if isinstance(existing, dict) else None
            if isinstance(handlers, list):
                others = [h for h in handlers if not _installed(h, subcommand)]
                if len(others) < len(handlers):
                    position = len(kept) if position is None else position
                    if not others:
                        continue
                    existing = {**existing, "hooks": others}
            kept.append(existing)
        kept.insert(len(kept) if position is None else position, entry)
        hooks[event] = kept
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".json", delete=False) as output:
        temporary = Path(output.name)
    try:
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    if codex and not config.exists():
        with config.open("x", encoding="utf-8") as output:
            output.write("[features]\nhooks = true\n")


def handle(engine, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise VerixError("Hook input must be a JSON object")
    event = payload.get("hook_event_name")
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        raise VerixError("Hook requires session_id")
    if event not in ("SessionStart", "PreToolUse", "PostToolUse", "PreCompact"):
        raise VerixError("Unsupported hook event")
    if event in ("SessionStart", "PreCompact"):
        engine.start("claude-code", session)
        return {
            "session": session,
            "note": "Capture persists locally; session completeness requires explicit acknowledgement",
        }
    return deliver(engine, "claude-code", [payload])[0]


def deliver(engine, agent: str, payloads: list[dict], incomplete: bool = False) -> list[dict]:
    """Apply one session's tool events atomically, keeping most Git and file work outside the lock."""
    targets = [_target(engine, payload) for payload in payloads]
    session = payloads[0]["session_id"]
    engine.start(agent, session)
    for attempt in range(ATTEMPTS):
        before = engine.store.snapshot(session)
        prepared = [_prepare(engine, *pair) for pair in zip(payloads, targets)]
        decisions = [work["decision"] for work in prepared if "decision" in work]
        with engine.store.transaction():
            # Waiting for the lock can outlast the evidence, so confirm it before committing.
            current = not decisions or (
                engine.store.snapshot(session) == before
                and all(d["fingerprints"] == decisions[0]["fingerprints"] for d in decisions)
                and all(d["bound_revision"] == decisions[0]["bound_revision"] for d in decisions)
                and engine.unchanged(decisions[0])
            )
            if not current and attempt + 1 < ATTEMPTS:
                continue
            if not current:
                # Constant change would retry forever; evaluate once while writers are held.
                prepared = [_prepare(engine, *pair) for pair in zip(payloads, targets)]
            if incomplete:
                engine.store.db.execute("UPDATE sessions SET incomplete=1 WHERE id=?", (session,))
            return [_commit(engine, *triple) for triple in zip(payloads, targets, prepared)]


def _event(engine, key):
    row = engine.store.db.execute("SELECT data FROM events WHERE id=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _target(engine, payload: dict) -> dict:
    event, session, tool = (
        payload.get(key) for key in ("hook_event_name", "session_id", "tool_name")
    )
    inputs = payload.get("tool_input")
    event_id = payload.get("tool_use_id")
    if not isinstance(inputs, dict) or not isinstance(event_id, str):
        raise VerixError("Malformed hook tool input")
    if tool not in ("Read", "Edit", "Write"):
        raise VerixError("Unsupported hook tool")
    path = engine.repo.path(inputs.get("file_path", ""))
    return {"path": path, "key": f"{session}:{event}:{event_id}"}


def _prepare(engine, payload: dict, target: dict) -> dict:
    event, session, tool = (payload[key] for key in ("hook_event_name", "session_id", "tool_name"))
    inputs, event_id, path = payload["tool_input"], payload["tool_use_id"], target["path"]
    work = {}
    if _event(engine, target["key"]) is not None:
        return work
    if event == "PreToolUse" and tool == "Read":
        work["read"] = {
            "path": path,
            "fingerprint": engine.repo.fingerprint(path),
            "revision": engine.repo.revision(),
            "partial": "offset" in inputs or "limit" in inputs,
        }
    elif tool == "Read":
        before = _event(engine, f"{session}:PreToolUse:{event_id}")
        response = payload.get("tool_response", {})
        file = response.get("file", {}) if isinstance(response, dict) else {}
        content = file.get("content") if isinstance(file, dict) else None
        current = engine.repo.fingerprint(path)
        complete = bool(
            before
            and not before["partial"]
            and isinstance(content, str)
            and before["fingerprint"] == current
            and before["revision"] == engine.repo.revision()
            and digest(content.encode()) == current["sha256"]
        )
        work["observation"] = engine.capture(
            path,
            complete,
            expected=current,
            expected_revision=before["revision"] if complete else None,
        )
    elif event == "PreToolUse":
        work["decision"] = engine.decide(session, path, tool.lower())
        work["parents"] = [
            key
            for key, value in engine.store.nodes(session).items()
            if value["kind"] in ("claim", "decision") and relevant(value, path)
        ]
    return work


def _commit(engine, payload: dict, target: dict, work: dict) -> dict:
    event, session, tool = (payload[key] for key in ("hook_event_name", "session_id", "tool_name"))
    path, event_id = target["path"], payload["tool_use_id"]
    previous = _event(engine, target["key"])
    if previous is not None:
        return previous
    if tool == "Read" and event == "PreToolUse":
        result = work["read"]
    elif tool == "Read":
        node = identifier()
        engine.store.add(session, "observation", node, work["observation"])
        result = {"observation": node}
    elif event == "PreToolUse":
        verdict = engine.record(work["decision"])["verdict"]
        action_id = engine.link(
            session, "action", f"Proposed {tool} of {path}", work["parents"], targets=[path]
        )
        engine.store.db.execute(
            "INSERT INTO events VALUES(?,?,?)",
            (f"action:{session}:{event_id}", session, json.dumps({"node": action_id})),
        )
        output = {"hookEventName": event}
        if engine.policy["mode"] == "blocking" and verdict != "allow":
            output["permissionDecision"] = "deny"
            output["permissionDecisionReason"] = (
                f"Verix {verdict}: {path}. Inspect verix report --session {session}; "
                "reverify current evidence."
            )
        else:
            output["additionalContext"] = f"Verix {verdict} for {path}; inspect the local report."
        result = {"hookSpecificOutput": output}
    else:
        action = _event(engine, f"action:{session}:{event_id}")
        if action:
            engine.store.update(
                action["node"], {**engine.store.node(action["node"]), "executed": True}
            )
        result = {"executed": path, "tool": tool}
    engine.store.db.execute(
        "INSERT INTO events VALUES(?,?,?)", (target["key"], session, json.dumps(result))
    )
    return result

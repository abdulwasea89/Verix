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
        # Replace an earlier Verix entry so reinstalling upgrades it instead of running it twice.
        ours = [
            index
            for index, existing in enumerate(entries)
            if isinstance(existing, dict)
            and existing.get("matcher") == matcher
            and [h.get("command") for h in existing.get("hooks") or [] if isinstance(h, dict)]
            == [command]
        ]
        if ours:
            entries[ours[0]] = entry
        else:
            entries.append(entry)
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
    """Apply one session's tool events atomically, keeping Git and file reads outside the lock."""
    session = payloads[0]["session_id"]
    base = None if engine.store.exists(session) else engine.repo.revision()
    before = engine.store.snapshot(session)
    prepared = [_prepare(engine, payload) for payload in payloads]
    with engine.store.transaction():
        # Concurrent tools in one session can add claims; stale decisions are evaluated again.
        current = before is not None and engine.store.snapshot(session) == before
        engine.start(agent, session, base)
        if incomplete:
            engine.store.db.execute("UPDATE sessions SET incomplete=1 WHERE id=?", (session,))
        return [
            _commit(engine, payload, work if current else {**work, "decision": None})
            for payload, work in zip(payloads, prepared)
        ]


def _event(engine, key):
    row = engine.store.db.execute("SELECT data FROM events WHERE id=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _prepare(engine, payload: dict) -> dict:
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
    work = {"path": path, "key": f"{session}:{event}:{event_id}"}
    if _event(engine, work["key"]) is not None:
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
    elif event == "PreToolUse" and engine.store.exists(session):
        work["decision"] = engine.decide(session, path, tool.lower())
    return work


def _commit(engine, payload: dict, work: dict) -> dict:
    event, session, tool = (payload[key] for key in ("hook_event_name", "session_id", "tool_name"))
    path, event_id = work["path"], payload["tool_use_id"]
    previous = _event(engine, work["key"])
    if previous is not None:
        return previous
    if tool == "Read" and event == "PreToolUse":
        result = work["read"]
    elif tool == "Read":
        node = identifier()
        engine.store.add(session, "observation", node, work["observation"])
        result = {"observation": node}
    elif event == "PreToolUse":
        decision = work.get("decision") or engine.decide(session, path, tool.lower())
        verdict = engine.record(decision)["verdict"]
        action_id = engine.claim(
            session,
            f"Proposed {tool} of {path}",
            [],
            [
                key
                for key, value in engine.store.nodes(session).items()
                if value["kind"] in ("claim", "decision") and relevant(value, path)
            ],
            kind="action",
            targets=[path],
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
            node = engine.store.nodes(session)[action["node"]]
            engine.store.update(
                action["node"],
                {k: v for k, v in {**node, "executed": True}.items() if k not in ("id", "kind")},
            )
        result = {"executed": path, "tool": tool}
    engine.store.db.execute(
        "INSERT INTO events VALUES(?,?,?)", (work["key"], session, json.dumps(result))
    )
    return result

"""Drive hundreds of simulated agents through real hook processes; no model calls.

Every simulated agent is a separate session whose hook events run as separate operating-system
processes, all delivered at once. Half rely on a shared contract that a peer changes mid-run, so
their edits must be denied; the other half rely on private files, so their edits must be allowed.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

from verix.engine.service import Engine


def git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        check=True,
        capture_output=True,
        timeout=600,
    )


def simulate(agents: int, layout: str, timeout: float) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "repo"
        root.mkdir()
        git(root, "init", "-q", "--template=")
        git(root, "config", "user.name", "Verix stress fixture")
        git(root, "config", "user.email", "stress@example.invalid")
        (root / "contract.py").write_text('AUTH = "jwt"\n', newline="\n")
        for number in range(agents):
            (root / f"own_{number}.py").write_text(f"VALUE = {number}\n", newline="\n")
        (root / ".verix.yml").write_text("mode: blocking\nrisk: {'*': high}\n", newline="\n")
        git(root, "add", ".")
        git(root, "commit", "-qm", "stress fixture")
        roots = [root] * agents
        if layout == "worktrees":
            roots = [Path(directory) / f"worktree-{number}" for number in range(agents)]
            for target in roots:
                git(root, "worktree", "add", "-q", "--detach", str(target), "HEAD")
        timings, failures = [], []

        def hook(number, event, tool=None, path=None, identifier="", **extra):
            payload = {"session_id": f"agent-{number}", "hook_event_name": event, **extra}
            if tool:
                payload.update(
                    tool_name=tool,
                    tool_use_id=f"{identifier}-{number}",
                    tool_input={"file_path": str(roots[number] / path)},
                )
            started = time.monotonic()
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "verix", "--repo", str(roots[number]), "hook"],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                failures.append(f"agent-{number} {event} {tool}: exceeded {timeout}s")
                return {}
            timings.append(time.monotonic() - started)
            if result.returncode:
                failures.append(f"agent-{number} {event} {tool}: {result.stderr.strip()}")
                return {}
            return json.loads(result.stdout)

        def source(number):
            return f"own_{number}.py" if number % 2 else "contract.py"

        def capture(number):
            hook(number, "SessionStart")
            path = source(number)
            content = (roots[number] / path).read_text()
            hook(number, "PreToolUse", "Read", path, "read")
            return hook(
                number,
                "PostToolUse",
                "Read",
                path,
                "read",
                tool_response={"file": {"content": content}},
            )

        def edit(number):
            result = hook(number, "PreToolUse", "Edit", f"own_{number}.py", "edit")
            decision = result.get("hookSpecificOutput", {})
            return (
                "deny"
                if decision.get("permissionDecision") == "deny"
                else (
                    "allow" if "Verix allow" in decision.get("additionalContext", "") else "error"
                )
            )

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=agents) as pool:
            list(pool.map(capture, range(agents)))
            for target in dict.fromkeys(roots):
                engine = Engine(target)
                try:
                    for number in range(agents) if layout == "shared" else [roots.index(target)]:
                        try:
                            engine.claim(
                                f"agent-{number}", "Relies on source", [source(number)], []
                            )
                        except Exception as exc:
                            failures.append(f"agent-{number} claim: {exc}")
                    with engine.store.transaction():
                        engine.store.db.execute("UPDATE sessions SET incomplete=0")
                finally:
                    engine.store.db.close()
                (target / "contract.py").write_text('AUTH = "session"\n', newline="\n")
            verdicts = list(pool.map(edit, range(agents)))
        elapsed = time.monotonic() - started
        unsafe = sum(v == "allow" for v in verdicts[0::2])
        false_blocks = sum(v == "deny" for v in verdicts[1::2])
        replays = mismatches = 0
        corrupt = []
        for target in dict.fromkeys(roots):
            engine = Engine(target)
            try:
                check = engine.store.db.execute("PRAGMA integrity_check").fetchone()[0]
                if check != "ok":
                    corrupt.append(check)
                for row in engine.store.db.execute("SELECT id FROM audit").fetchall():
                    replays += 1
                    mismatches += not engine.replay(row[0])["matches"]
            except sqlite3.Error as exc:
                corrupt.append(str(exc))
            finally:
                engine.store.db.close()
        ordered = sorted(timings) or [0.0]
        return {
            "agents": agents,
            "layout": layout,
            "cpus": os.cpu_count(),
            "hook_processes": len(timings),
            "seconds": round(elapsed, 2),
            "hooks_per_second": round(len(timings) / elapsed, 1),
            "median_seconds": round(statistics.median(ordered), 3),
            "p95_seconds": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
            "max_seconds": round(ordered[-1], 3),
            "operational_failures": len(failures),
            "failure_samples": sorted({f.split(": ", 1)[-1] for f in failures})[:5],
            "unsafe_allows": unsafe,
            "false_blocks": false_blocks,
            "unrecognized_responses": verdicts.count("error"),
            "audit_replays": replays,
            "audit_mismatches": mismatches,
            "database_corruption": corrupt,
            "passed": not failures
            and not unsafe
            and not false_blocks
            and "error" not in verdicts
            and not mismatches
            and not corrupt
            and replays == agents,
            "limits": "Simulated agents and hook payloads; excludes model latency and agent transport.",
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agents", type=int, nargs="+", default=[200])
    parser.add_argument("--layout", choices=["shared", "worktrees"], default="shared")
    parser.add_argument("--timeout", type=float, default=60, help="seconds allowed per hook")
    args = parser.parse_args()
    if min(args.agents) < 2:
        parser.error("at least two agents are required")
    reports = [simulate(count, args.layout, args.timeout) for count in args.agents]
    print(json.dumps(reports, indent=2))
    raise SystemExit(0 if all(report["passed"] for report in reports) else 1)

"""Production-shaped edge cases: odd names and bytes, Git states, scopes, scale, and contention."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest

from verix import receipts
from verix.engine import policy
from verix.engine.git import VerixError
from verix.engine.service import Engine
from verix.hooks import claude, codex

SOURCE = str(Path(__file__).resolve().parents[1] / "src")
posix_only = pytest.mark.skipif(os.name == "nt", reason="Name or mode unavailable on Windows")


class Project:
    def __init__(self, root):
        self.root = root
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "commit.gpgsign", "false")
        self.write("a.py", "VALUE = 1\n")
        self.write("b.py", "OTHER = 1\n")
        self.commit("base")
        self.engine = Engine(root)
        self.session = self.engine.start("test")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args], check=True, capture_output=True
        ).stdout.decode()

    def write(self, name, content):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())

    def commit(self, message):
        self.git("add", "-A", "--", ".", ":!.verix")
        self.git("commit", "-qm", message)

    def claim(self, *paths, targets=None, parents=()):
        for path in paths:
            self.engine.observe(self.session, path)
        return self.engine.claim(
            self.session, "Contract", list(paths), list(parents), targets=targets
        )

    def complete(self):
        with self.engine.store.transaction():
            self.engine.store.db.execute("UPDATE sessions SET incomplete=0")

    def state(self, node):
        return self.engine.analyze(self.session)["states"][node]

    def verdict(self, path, action="edit"):
        return self.engine.check(self.session, path, action)["verdict"]

    def hook(self, event, tool, path, identifier="1", session=None, **extra):
        return {
            "session_id": session or self.session,
            "hook_event_name": event,
            "tool_name": tool,
            "tool_use_id": identifier,
            "tool_input": {"file_path": path},
            **extra,
        }


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    value = Project(root)
    yield value
    value.engine.store.db.close()


# File names found in real codebases.


@pytest.mark.parametrize(
    "name",
    [
        "with space.py",
        "ünïcode/файл.py",
        "emoji-🚀.ts",
        "app/[id]/page.tsx",
        "app/[...slug]/page.tsx",
        "app/(group)/layout.tsx",
        "-leading-dash.py",
        "quote's.py",
        "semi;colon&amp.py",
        "$HOME.py",
        "%PATH%.py",
        "#hash.py",
        "a/b/c/d/e/f/g/h/i/j/deep.py",
        "noextension",
        ".hidden/config",
        "x" * 120 + ".py",
        pytest.param("new\nline.py", marks=posix_only),
        pytest.param('double"quote.py', marks=posix_only),
        pytest.param("star*.py", marks=posix_only),
        pytest.param("question?.py", marks=posix_only),
    ],
)
def test_unusual_names_detect_changes_in_worktree_and_commits(project, name):
    project.write(name, "before\n")
    project.commit("add")
    node = project.claim(name)
    assert project.state(node) == "valid"
    assert project.engine.fingerprint(name) == project.engine.fingerprint(name, "HEAD")
    project.write(name, "after\n")
    assert project.state(node) == "suspect"
    project.commit("change")
    assert project.engine.analyze(project.session, "HEAD")["states"][node] == "suspect"


# Content that commonly breaks naive comparison.


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"", b"x"),
        (b"x", b""),
        (b"line\n", b"line\r\n"),
        (b"line", b"line\n"),
        (b"text\n", b"\xef\xbb\xbftext\n"),
        (b"\x00\xff\xfe", b"\x00\xff\xfd"),
        (b"caf\xe9\n", "café\n".encode()),
        ("é".encode(), "e\u0301".encode()),
        (b"a" * 5_000_000, b"a" * 4_999_999 + b"b"),
        (b"version https://git-lfs.github.com/spec/v1\noid 1\n", b"real binary"),
    ],
    ids=[
        "empty-to-text",
        "text-to-empty",
        "crlf",
        "final-newline",
        "bom",
        "binary",
        "latin1-to-utf8",
        "unicode-normalization",
        "five-megabytes",
        "lfs-pointer",
    ],
)
def test_byte_level_changes_are_never_missed(project, before, after):
    project.write("data.txt", before)
    node = project.claim("data.txt")
    assert project.state(node) == "valid"
    project.write("data.txt", after)
    assert project.state(node) == "suspect"
    project.write("data.txt", before)
    assert project.state(node) == "valid"


# Formatting normalization must forgive layout and nothing else.


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ("LIMIT=10\n", "valid"),
        ("# note\nLIMIT = 10\n", "valid"),
        ("LIMIT = (\n    10\n)\n", "valid"),
        ("LIMIT = 10\r\n", "valid"),
        ("LIMIT = 11\n", "suspect"),
        ("LIMIT = 10.0\n", "suspect"),
        ("LIMIT = '10'\n", "suspect"),
        ("LIMIT = 10  # type: int\n", "suspect"),
        ("limit = 10\n", "suspect"),
        ("LIMIT = 10\nLIMIT = 20\n", "suspect"),
        ("LIMIT = \n", "suspect"),
        ("", "suspect"),
    ],
)
def test_initialized_policy_ignores_only_python_layout(project, after, expected):
    subprocess.run(
        [sys.executable, "-m", "verix", "--repo", str(project.root), "init"],
        check=True,
        capture_output=True,
        env={**os.environ, "PYTHONPATH": SOURCE},
    )
    project.engine.policy = policy.load(project.root / ".verix.yml")
    assert project.engine.policy["ignore_python_formatting"] is True
    project.write("limits.py", "LIMIT = 10\n")
    node = project.claim("limits.py")
    project.write("limits.py", after)
    assert project.state(node) == expected


def test_policies_without_the_setting_keep_exact_comparison(project):
    project.write(".verix.yml", "mode: blocking\n")
    project.engine.policy = policy.load(project.root / ".verix.yml")
    project.write("limits.py", "LIMIT = 10\n")
    node = project.claim("limits.py")
    project.write("limits.py", "LIMIT=10\n")
    assert project.state(node) == "suspect"


# Git states agents leave behind.


def test_branch_switch_and_return(project):
    node = project.claim("a.py")
    start = project.git("rev-parse", "--abbrev-ref", "HEAD").strip()
    project.git("checkout", "-qb", "other")
    project.write("a.py", "VALUE = 2\n")
    project.commit("other")
    assert project.state(node) == "suspect"
    project.git("checkout", "-q", start)
    assert project.state(node) == "valid"


def test_detached_head_and_amended_history(project):
    node = project.claim("a.py")
    project.git("checkout", "-q", "--detach")
    project.git("commit", "--amend", "-qm", "rewritten")
    assert project.state(node) == "valid"


def test_delete_then_restore(project):
    node = project.claim("a.py")
    (project.root / "a.py").unlink()
    assert project.state(node) == "suspect"
    project.git("checkout", "--", "a.py")
    assert project.state(node) == "valid"


def test_file_replaced_by_directory_fails_closed(project):
    project.claim("a.py")
    (project.root / "a.py").unlink()
    project.write("a.py/__init__.py", "VALUE = 1\n")
    with pytest.raises((VerixError, OSError)):
        project.engine.analyze(project.session)


@posix_only
def test_file_replaced_by_symlink_fails_closed(project):
    project.claim("a.py")
    (project.root / "a.py").unlink()
    (project.root / "a.py").symlink_to("b.py")
    with pytest.raises(VerixError):
        project.engine.analyze(project.session)


def test_merge_conflict_is_never_treated_as_current_evidence(project):
    node = project.claim("a.py")
    start = project.git("rev-parse", "--abbrev-ref", "HEAD").strip()
    project.git("checkout", "-qb", "peer")
    project.write("a.py", "VALUE = 2\n")
    project.commit("peer")
    project.git("checkout", "-q", start)
    project.write("a.py", "VALUE = 3\n")
    project.commit("mine")
    with pytest.raises(subprocess.CalledProcessError):
        project.git("merge", "peer")
    assert b"<<<<<<<" in (project.root / "a.py").read_bytes()
    # Windows takes file modes from the index, which has no single answer during a conflict.
    with patch("verix.engine.service.WINDOWS", True):
        with pytest.raises(VerixError, match="Resolve Git index conflicts"):
            project.state(node)
    if os.name != "nt":
        assert project.state(node) == "suspect"


def test_untracked_and_ignored_evidence(project):
    project.write(".gitignore", "generated.py\n")
    project.write("generated.py", "VALUE = 1\n")
    node = project.claim("generated.py")
    project.write("generated.py", "VALUE = 2\n")
    assert project.state(node) == "suspect"


def test_subdirectory_invocation_uses_one_database(project):
    (project.root / "packages" / "web").mkdir(parents=True)
    nested = Engine(project.root / "packages" / "web")
    try:
        assert nested.repo.root == project.engine.repo.root
        assert nested.store.exists(project.session)
    finally:
        nested.store.db.close()


# Scoped claims keep unrelated work moving without hiding stale evidence.


@pytest.mark.parametrize(
    ("target", "path", "expected"),
    [
        ("auth/*", "auth/login.py", "block"),
        ("auth/*", "auth/deep/session.py", "block"),
        ("auth/*", "AUTH/login.py", "block"),
        ("auth/*", "billing/pay.py", "allow"),
        ("app/[id]/page.tsx", "app/[id]/page.tsx", "block"),
        ("app/[id]/page.tsx", "app/other/page.tsx", "allow"),
        ("*", "billing/pay.py", "block"),
    ],
)
def test_scope_selects_only_matching_edits(project, target, path, expected):
    project.engine.policy["risk"] = {"*": "high"}
    project.claim("a.py", targets=[target])
    project.claim("b.py")
    project.complete()
    project.write("a.py", "VALUE = 2\n")
    assert project.verdict(path) == expected


def test_scope_never_narrows_a_merge(project):
    project.engine.policy["risk"] = {"*": "high"}
    project.claim("a.py", targets=["auth/*"])
    project.claim("b.py")
    project.complete()
    project.write("a.py", "VALUE = 2\n")
    assert project.verdict("billing/pay.py") == "allow"
    assert project.verdict("billing/pay.py", "merge") == "block"


def test_path_outside_every_scope_is_unresolved_not_allowed(project):
    project.claim("a.py", targets=["auth/*"])
    project.complete()
    assert project.verdict("billing/pay.py") == "unresolved"


def test_scoped_child_still_inherits_stale_parent(project):
    parent = project.claim("a.py", targets=["auth/*"])
    project.claim(targets=["billing/*"], parents=[parent])
    project.complete()
    project.write("a.py", "VALUE = 2\n")
    assert project.verdict("billing/pay.py") == "verify"


def test_scope_is_local_and_receipts_keep_their_contract(project):
    node = project.claim("a.py", targets=["auth/*"])
    receipt = receipts.export(project.engine, project.session)
    assert "targets" not in receipt["nodes"][node]
    receipts.validate(receipt)


@pytest.mark.parametrize(
    "target", ["", "  ", "/etc/*", "../x", "a/../../x", "./a", "a\\b", "C:/src/*", "C:src"]
)
def test_invalid_scopes_are_rejected(project, target):
    with pytest.raises(VerixError):
        project.claim("a.py", targets=[target])


def test_denied_edit_does_not_contaminate_other_files(project):
    project.engine.policy.update(mode="blocking", risk={"*": "high"})
    project.claim("a.py", targets=["a.py"])
    project.claim("b.py", targets=["b.py"])
    project.complete()
    project.write("a.py", "VALUE = 2\n")
    denied = claude.handle(project.engine, project.hook("PreToolUse", "Edit", "a.py", "1"))
    allowed = claude.handle(project.engine, project.hook("PreToolUse", "Edit", "b.py", "2"))
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Verix allow" in allowed["hookSpecificOutput"]["additionalContext"]


# Policy patterns for frameworks and monorepos.


def test_literal_bracket_paths_match_policy():
    data = {"risk": {"app/[id]/page.tsx": "high"}, "exclude": ["keys/[prod].pem"]}
    assert policy.risk(data, "app/[id]/page.tsx") == "high"
    assert policy.excluded(data, "keys/[prod].pem")


@pytest.mark.parametrize("path", [".env", ".env.local", "apps/web/.env", "a/b/.env.production"])
def test_environment_files_are_excluded_at_every_depth(path):
    assert policy.excluded(policy.DEFAULT, path)


@pytest.mark.parametrize("path", ["environment.py", "src/env.ts", "docs/sample.env.md"])
def test_similar_names_are_not_excluded(path):
    assert not policy.excluded(policy.DEFAULT, path)


# Evidence graphs at scale.


def test_diamond_dependencies_do_not_grow_exponentially(project):
    left = right = project.claim("a.py")
    for _ in range(40):
        left, right = (
            project.claim(parents=[left, right]),
            project.claim(parents=[left, right]),
        )
    project.write("a.py", "VALUE = 2\n")
    report = project.engine.analyze(project.session)
    assert report["states"][left] == "suspect"
    assert len(report["reasons"][left]) == 1


def chain(length):
    observation = {
        "id": "n0",
        "kind": "observation",
        "path": "a.py",
        "revision": "HEAD",
        "fingerprint": {"sha256": "0" * 64, "mode": "100644"},
        "complete": True,
    }
    nodes = {"n0": observation}
    for index in range(1, length):
        key = f"n{index}"
        nodes[key] = {"id": key, "kind": "claim", "text": "", "groups": [[f"n{index - 1}"]]}
    return {
        "schema_version": 1,
        "session": {"id": "chain", "base": "HEAD", "agent": "x", "incomplete": 0},
        "nodes": dict(reversed(nodes.items())),
    }


def test_longest_allowed_receipt_chain_is_validated_and_analyzed(project):
    data = chain(10_000)
    started = time.monotonic()
    receipts.ingest(project.engine, data)
    states = project.engine.analyze("chain")["states"]
    assert set(states.values()) == {"suspect"}
    assert time.monotonic() - started < 20


def test_long_receipt_cycle_is_rejected():
    data = chain(5_000)
    data["nodes"]["n1"]["groups"] = [["n4999"]]
    with pytest.raises(VerixError, match="cycle"):
        receipts.validate(data)


def test_corrupted_local_graphs_are_rejected(project):
    first = project.claim("a.py")
    second = project.claim(parents=[first])
    with project.engine.store.transaction():
        project.engine.store.update(first, {"text": "x", "groups": [[second]]})
    with pytest.raises(VerixError, match="cycle"):
        project.engine.analyze(project.session)
    with project.engine.store.transaction():
        project.engine.store.update(first, {"text": "x", "groups": [["missing"]]})
    with pytest.raises(VerixError, match="missing node"):
        project.engine.analyze(project.session)


def test_audit_entries_stay_small_in_long_sessions(project):
    project.claim("a.py")
    project.complete()
    sizes = []
    for index in range(40):
        for event in ("PreToolUse", "PostToolUse"):
            claude.handle(project.engine, project.hook(event, "Edit", "b.py", str(index)))
        row = project.engine.store.db.execute(
            "SELECT length(data) FROM audit ORDER BY id DESC LIMIT 1"
        ).fetchone()
        sizes.append(row[0])
    assert sizes[-1] <= sizes[0] + 100


# Many agents, one repository.


def test_writers_wait_for_a_busy_database_instead_of_failing(project):
    other = sqlite3.connect(project.root / ".verix" / "state.sqlite3", check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    release = threading.Timer(6, other.rollback)
    release.start()
    try:
        # The previous five-second limit failed here with "database is locked".
        project.engine.observe(project.session, "a.py")
    finally:
        release.join()
        other.close()


@pytest.mark.parametrize("change", ["file", "revision"])
def test_evidence_changed_while_waiting_for_the_lock_is_not_allowed(project, change):
    project.engine.policy.update(mode="blocking", risk={"*": "high"})
    node = project.claim("a.py")
    project.complete()
    if change == "revision":
        # A reaffirmed claim is bound to the revision, so a new commit must expire it.
        project.write("a.py", "VALUE = 2\n")
        project.engine.verify(project.session, node, reaffirm=True)
    original = project.engine.decide
    verdicts = []

    def waiting(*args, **kwargs):
        decision = original(*args, **kwargs)
        if not verdicts:
            if change == "file":
                project.write("a.py", "VALUE = 2\n")
            else:
                project.git("commit", "--allow-empty", "-qm", "moved")
        verdicts.append(decision["verdict"])
        return decision

    project.engine.decide = waiting
    result = claude.handle(project.engine, project.hook("PreToolUse", "Edit", "b.py"))
    assert verdicts == ["allow", "block"]
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_constant_change_is_evaluated_once_while_holding_the_lock(project):
    project.claim("a.py")
    project.complete()
    original = project.engine.decide
    held = []

    def unstable(*args, **kwargs):
        decision = original(*args, **kwargs)
        held.append(project.engine.store.db.in_transaction)
        project.write("a.py", f"VALUE = {len(held) + 10}\n")
        return decision

    project.engine.decide = unstable
    result = claude.handle(project.engine, project.hook("PreToolUse", "Edit", "b.py"))
    assert held == [False] * claude.ATTEMPTS + [True]
    assert "Verix verify" in result["hookSpecificOutput"]["additionalContext"]


def test_rejected_events_leave_no_session_behind(project):
    with pytest.raises(VerixError):
        claude.handle(project.engine, project.hook("PreToolUse", "Edit", "../x", session="new"))
    assert not project.engine.store.exists("new")


def test_hooks_hold_the_write_lock_only_to_confirm_the_revision(project):
    project.claim("a.py")
    project.complete()
    original = project.engine.repo.git
    locked = []

    def observed(*args):
        if project.engine.store.db.in_transaction:
            locked.append(args[0])
        return original(*args)

    project.engine.repo.git = observed
    content = {"tool_response": {"file": {"content": "VALUE = 1\n"}}}
    claude.handle(project.engine, project.hook("PreToolUse", "Read", "a.py", "r"))
    claude.handle(project.engine, project.hook("PostToolUse", "Read", "a.py", "r", **content))
    claude.handle(project.engine, project.hook("PreToolUse", "Edit", "b.py", "e"))
    # Every agent in the repository queues behind this lock.
    # Windows also reads file modes from the index, in one batched call.
    assert locked == ["rev-parse"] + (["ls-files"] if os.name == "nt" else [])


def test_claim_added_during_evaluation_forces_a_fresh_decision(project):
    project.engine.policy.update(mode="blocking", risk={"*": "high"})
    project.claim("b.py")
    project.engine.observe(project.session, "a.py")
    project.complete()
    project.write("a.py", "VALUE = 2\n")
    original = project.engine.decide
    calls = []

    def racing(*args, **kwargs):
        decision = original(*args, **kwargs)
        if not calls:
            assert decision["verdict"] == "allow"
            peer = Engine(project.root)
            try:
                peer.claim(project.session, "Relies on a.py", ["a.py"], [])
            finally:
                peer.store.db.close()
        calls.append(True)
        return decision

    project.engine.decide = racing
    result = claude.handle(project.engine, project.hook("PreToolUse", "Edit", "b.py"))
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert len(calls) == 2


def test_concurrent_first_use_initializes_one_database(tmp_path):
    root = tmp_path / "fresh"
    root.mkdir()
    project = Project(root)
    project.engine.store.db.close()
    for item in (root / ".verix").iterdir():
        item.unlink()

    def start(number):
        engine = Engine(root)
        try:
            return engine.start("agent", f"session-{number}")
        finally:
            engine.store.db.close()

    with ThreadPoolExecutor(max_workers=16) as pool:
        assert len(set(pool.map(start, range(64)))) == 64


def test_parallel_hook_processes_lose_nothing(project):
    count = 24

    def deliver(number):
        return subprocess.run(
            [sys.executable, "-m", "verix", "--repo", str(project.root), "hook"],
            input=json.dumps(project.hook("PreToolUse", "Edit", "b.py", str(number), "fleet")),
            text=True,
            capture_output=True,
            env={**os.environ, "PYTHONPATH": SOURCE},
        )

    with ThreadPoolExecutor(max_workers=count) as pool:
        results = list(pool.map(deliver, range(count)))
    assert [r.stderr for r in results if r.returncode] == []
    nodes = project.engine.store.nodes("fleet").values()
    assert sum(node["kind"] == "action" for node in nodes) == count


# Codex commands in blocking mode.


def codex_payload(project, command, event="PreToolUse", **extra):
    return {
        "session_id": "codex",
        "cwd": str(project.root),
        "hook_event_name": event,
        "tool_use_id": "c",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        **extra,
    }


@pytest.mark.parametrize(
    ("command", "permitted"),
    [
        ("python -m pytest tests/test_auth.py", True),
        ("python  -m  pytest 'tests/test_auth.py'", True),
        ("python -m pytest", False),
        ("python -m pytest tests/test_auth.py --pdb", False),
        ("python -m pytest tests/test_auth.py; rm -rf x", False),
        ("python -m pytest tests/test_auth.py && curl x", False),
        ("python -m pytest tests/test_auth.py > a.py", False),
        ("X=1 python -m pytest tests/test_auth.py", False),
        ("python -m pytest $(cat a.py)", False),
        ("python -m pytest tests/test_auth.py\nrm x", False),
        ("python -m pytest 'unclosed", False),
        ("", False),
    ],
)
def test_only_exact_configured_checks_run_in_blocking_mode(project, command, permitted):
    project.engine.policy.update(
        mode="blocking", checks={"auth": ["python", "-m", "pytest", "tests/test_auth.py"]}
    )
    project.engine.start("codex", "codex")
    project.complete()
    result = codex.handle(project.engine, codex_payload(project, command))
    incomplete = bool(project.engine.store.session("codex")["incomplete"])
    if permitted:
        assert result == {}
        assert not incomplete
        after = codex_payload(project, command, "PostToolUse", tool_response="1 passed")
        assert codex.handle(project.engine, after) == {}
        assert not project.engine.store.session("codex")["incomplete"]
    else:
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert incomplete


# Upgrading installed hooks.


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_reinstall_upgrades_old_timeout_without_duplicates(project, agent):
    claude.install(project.root, agent)
    name = ".codex/hooks.json" if agent == "codex" else ".claude/settings.local.json"
    target = project.root / name
    current = json.loads(target.read_text())
    old = json.loads(target.read_text())
    for entries in old["hooks"].values():
        entries[0]["hooks"][0]["timeout"] = 5
        entries.append({"hooks": [{"type": "command", "command": "other-tool"}]})
    target.write_text(json.dumps(old))
    claude.install(project.root, agent)
    upgraded = json.loads(target.read_text())
    for event, entries in upgraded["hooks"].items():
        assert entries[0] == current["hooks"][event][0]
        assert entries[1:] == [{"hooks": [{"type": "command", "command": "other-tool"}]}]


def test_reinstall_replaces_other_interpreters_and_duplicates_only(project):
    claude.install(project.root)
    target = project.root / ".claude" / "settings.local.json"
    data = json.loads(target.read_text())
    current = data["hooks"]["PreCompact"][0]
    old = {"type": "command", "command": "/old/python -m verix hook", "timeout": 5}
    other = {"type": "command", "command": "other-tool"}
    data["hooks"]["PreCompact"] = [
        {"hooks": 1},
        {"hooks": [old, other]},
        {"hooks": [old]},
        current,
    ]
    target.write_text(json.dumps(data))
    claude.install(project.root)
    entries = json.loads(target.read_text())["hooks"]["PreCompact"]
    assert entries == [{"hooks": 1}, current, {"hooks": [other]}]


def test_configured_check_starting_with_cat_keeps_completeness(project):
    project.engine.policy["checks"] = {"show": ["cat", "a.py"]}
    project.engine.start("codex", "codex")
    project.complete()
    assert codex.handle(project.engine, codex_payload(project, "cat a.py")) == {}
    assert not project.engine.store.session("codex")["incomplete"]


def test_hook_without_tool_name_reports_a_clean_error(project):
    payload = project.hook("PreToolUse", "Read", "a.py")
    del payload["tool_name"]
    with pytest.raises(VerixError, match="Unsupported hook tool"):
        claude.handle(project.engine, payload)

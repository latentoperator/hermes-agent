"""Two lifecycle invariants, using real SQLite and a local GitHub HTTP contract."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect


@pytest.fixture
def github(tmp_path, monkeypatch):
    state = {"conclusion": "success", "head": "a" * 40, "reads": 0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            sha = state["head"]
            if "/rules/branches/" in self.path and state.get("rules_403"):
                code = state.get("rules_status", 403)
                body = json.dumps({"message": state["rules_403"], "status": str(code),
                                   **state.get("rules_extra", {})}).encode()
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/graphql":
                value = {"data": {"repository": {"pullRequest": {
                    "headRefOid": sha, "baseRefName": "main", "state": "OPEN",
                    "baseRef": {"branchProtectionRule": None if state.get("unprotected") else {"requiredStatusChecks": [
                        {"context": "required", "app": {"databaseId": 1}}]}}}}}}
            elif "/rules/branches/" in self.path:
                value = [[]]
            elif "/check-runs" in self.path:
                run = {"id": 42, "name": "required", "head_sha": sha,
                       "app": {"id": 1}, "status": "in_progress" if state["conclusion"] == "pending" else "completed", "conclusion": state["conclusion"],
                       "html_url": "https://github.com/acme/repo/actions/runs/42"}
                if state.get("stale"):
                    run["head_sha"] = "b" * 40
                runs = [] if state.get("missing") else [run]
                value = [{"total_count": 100 + len(runs), "check_runs": [
                    {**run, "id": 1000 + i, "name": "optional", "conclusion": "skipped"}
                    for i in range(100)]}, {"total_count": 100 + len(runs), "check_runs": runs}]
                if "runs" in state:
                    runs = [{"id": i, "name": n, "head_sha": sha, "app": {"id": 1}, "status": "completed",
                             "conclusion": c, "check_suite": {"id": _ACTIONS_SUITE}}
                            for i, (n, c) in enumerate(state["runs"])]
                    value = [{"total_count": len(runs), "check_runs": runs}]
                if state.get("race"):
                    state["race"]()
                if state.get("head_change"):
                    state["head"] = "b" * 40
            elif "/check-suites" in self.path:
                suites = [{"id": i, "head_sha": sha, "app": {"slug": app}, "status": status,
                           "conclusion": conclusion, "latest_check_runs_count": count}
                          for i, (app, status, conclusion, count) in enumerate(state["suites"])]
                value = [{"total_count": len(suites), "check_suites": suites}]
            elif "/statuses" in self.path:
                value = [state.get("statuses", [])]
            elif "/pulls/" in self.path:
                value = {"head": {"sha": sha}, "base": {"ref": "main"}, "state": "open"}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Like real gh: an HTTP error prints the body on stdout, the message on stderr, and exits 1.
    gh.write_text(f"#!{sys.executable}\nimport json,sys,urllib.error,urllib.request\n"
                  f"u='http://127.0.0.1:{server.server_port}/'+sys.argv[2]\n"
                  "try:\n    print(urllib.request.urlopen(u).read().decode())\n"
                  "except urllib.error.HTTPError as e:\n    body = e.read().decode()\n    print(body)\n"
                  "    sys.exit(f\"gh: {json.loads(body)['message']} (HTTP {e.code})\")\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.platforms("linux")
def test_pr_completion_requires_current_required_evidence(github):
    with connect() as conn:
        for conclusion in ("failure", "pending", "cancelled", "timed_out", "action_required", "neutral", "skipped", None, "success"):
            github.update(conclusion=conclusion, head="a" * 40)
            tid = kb.create_task(conn, title="Publish", completion_contract="acme/repo")
            ok = kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert ok is (conclusion == "success")
            task = kb.get_task(conn, tid)
            assert (task.status == "done") is ok
            receipts = [json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
            assert receipts and receipts[-1]["head_sha"] == "a" * 40
            if not ok:
                assert task.status in {"running", "ready", "blocked", "review"}
                assert "retry" in receipts[-1]["recovery"]
                assert receipts[-1]["checks"][0]["id"] == 42
        for fault in ("missing", "stale", "head_change"):
            github.update(conclusion="success", head="a" * 40)
            github[fault] = True
            tid = kb.create_task(conn, title=fault, completion_contract="acme/repo")
            assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).status != "done"
            github.pop(fault)
        # Omission and a sibling repository cannot downgrade the stored declaration.
        tid = kb.create_task(conn, title="publish", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, summary="local green")
        assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/other/repo/pull/7"})
        before = len(github["requests"])
        local = kb.create_task(conn, title="local", completion_contract="local-only")
        assert kb.complete_task(conn, local, summary="https://github.com/acme/repo/pull/7 is background context")
        assert len(github["requests"]) == before


@pytest.mark.platforms("linux")
def test_acceptance_receipts_and_terminal_write_share_run_ownership(github):
    with connect() as conn:
        for conclusion in ("success", "failure"):
            tid = kb.create_task(conn, title="race", completion_contract="acme/repo")
            owner = kb.claim_task(conn, tid)
            run_id = owner.current_run_id
            def reclaim():
                with connect() as rival:
                    assert kb.block_task(rival, tid, reason="Reassigned during acceptance")
                    assert kb.unblock_task(rival, tid)
                    github["replacement"] = kb.claim_task(rival, tid).current_run_id
            github.update(conclusion=conclusion, race=reclaim)
            assert not kb.complete_task(conn, tid, result="done", expected_run_id=run_id,
                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).current_run_id == github["replacement"]
            assert github["replacement"] != run_id
            assert kb.get_task(conn, tid).status != "done"
            assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0] == 0
            github.pop("race")


# --- Repositories that declare no required checks (private repos on GitHub Free cannot) ---

_PLAN_403 = "Upgrade to GitHub Pro or make this repository public to enable this feature."
_ACTIONS_SUITE = 1  # A suite's id is its position in ``suites``; the fixture's runs belong to this one.


def _actions(status, conclusion, count):
    """Suites on a head: installed apps leave a queued, run-less one on every commit."""
    return [("claude", "queued", None, 0), ("github-actions", status, conclusion, count)]


_GREEN = {"runs": [("tests", "success"), ("docs", "skipped")], "suites": _actions("completed", "success", 2)}


def _complete_from(conn, lane):
    """Complete a PR card as the reviewer's run (``review``) or the implementer's (``ready``)."""
    tid = kb.create_task(conn, title="Publish", completion_contract="acme/repo")
    run = kb.claim_task(conn, tid)
    if lane == "review":
        assert kb.request_review(conn, tid, summary="ready", expected_run_id=run.current_run_id)
        run = kb.claim_review_task(conn, tid)
    ok = kb.complete_task(conn, tid, result="done", expected_run_id=run.current_run_id,
                          metadata={"published_pr": "https://github.com/acme/repo/pull/7", "review_outcome": "approved"})
    assert (kb.get_task(conn, tid).status == "done") is ok
    receipt = json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance' "
                                      "ORDER BY id DESC", (tid,)).fetchone()[0])
    assert receipt["ok"] is ok
    return receipt


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("rules_403", [_PLAN_403, None])
def test_repo_without_required_checks_needs_green_head_and_review_lane(github, rules_403):
    github.update(_GREEN, unprotected=True, rules_403=rules_403)
    with connect() as conn:
        assert _complete_from(conn, "review")["classification"] == "success"
        # A metadata claim of approval is not a review: only the lane proves one.
        unreviewed = _complete_from(conn, "ready")
        assert unreviewed["classification"] == "unreviewed"
        assert "kanban_request_review" in unreviewed["recovery"]


@pytest.mark.platforms("linux")
@pytest.mark.parametrize(("fault", "classification"), [
    ({"runs": [("tests", "success"), ("lint", "failure")]}, "failure"),
    ({"runs": [], "suites": [("claude", "queued", None, 0)]}, "missing"),
    ({"runs": [("docs", "skipped")], "suites": _actions("completed", "skipped", 1)}, "missing"),
    ({"runs": [], "suites": _actions("completed", "success", 0)}, "missing"),
    # Jobs behind ``needs:`` have no check run until the first job ends.
    ({"suites": _actions("in_progress", None, 2)}, "pending"),
    # An invalid workflow file fails its suite without ever creating a job.
    ({"suites": _actions("completed", "success", 2) + [("github-actions", "completed", "startup_failure", 0)]}, "infra"),
    ({"statuses": [{"id": 1, "context": "deploy", "state": "success"},
                   {"id": 2, "context": "deploy", "state": "failure"}]}, "failure"),
])
def test_every_check_counts_when_none_is_required(github, fault, classification):
    github.update({**_GREEN, **fault}, unprotected=True, rules_403=_PLAN_403)
    with connect() as conn:
        assert _complete_from(conn, "review")["classification"] == classification


@pytest.mark.platforms("linux")
@pytest.mark.parametrize(("late_run", "late_suites", "classification"), [
    (("deploy", "failure"), _actions("completed", "failure", 2), "failure"),
    (("deploy", "timed_out"), _actions("completed", "timed_out", 2), "infra"),
    # Same job count: a rerun of the job that was read as green has failed since.
    (None, _actions("completed", "failure", 1), "failure"),
    # Nothing failed, but a job nobody read exists: collect again rather than guess.
    (("deploy", "success"), _actions("completed", "success", 2), "stale"),
    # Another app's first run lands late; its suite conclusion alone is never consulted.
    (None, [("claude", "completed", "failure", 1), ("github-actions", "completed", "success", 1)], "stale"),
])
def test_ci_moving_between_the_run_read_and_the_suite_read_is_refused(github, late_run, late_suites, classification):
    """Runs are read first, so a job that starts and ends before the suite read is only visible there."""
    def job_finishes():
        github["runs"] = [("build", "success")] + ([late_run] if late_run else [])
        github["suites"] = late_suites

    github.update(unprotected=True, rules_403=_PLAN_403, runs=[("build", "success")],
                  suites=_actions("in_progress", None, 1), race=job_finishes)
    with connect() as conn:
        receipt = _complete_from(conn, "review")
        assert receipt["classification"] == classification
        assert "retry" in receipt["recovery"]


def _one_build(app, conclusion):
    """A head with one ``build`` run from *app*, next to an installed app's idle suite."""
    return {"runs": [("build", conclusion)],
            "suites": [("claude", "queued", None, 0), (app, "completed", conclusion, 1)]}


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("app", ["ci-app", "github-actions"])
@pytest.mark.parametrize(("after_read", "conclusion", "classification"), [
    (1, "failure", "failure"),
    (1, "cancelled", "infra"),
    (2, "failure", {"ci-app": "stale", "github-actions": "failure"}),
])
def test_checks_that_were_never_green_together_are_refused(github, app, after_read, conclusion, classification):
    """The build fails in place (same run, same count) and only then does deploy turn green, so each
    was green when it was read but the head never was."""
    def build_fails_then_deploy_succeeds():
        if sum("/check-runs" in path for path in github["requests"]) == after_read:
            github.update(_one_build(app, conclusion))
            github["statuses"] = [*github["statuses"], {"id": 102, "context": "deploy", "state": "success"}]

    github.update(_one_build(app, "success"), unprotected=True, rules_403=_PLAN_403,
                  statuses=[{"id": 101, "context": "deploy", "state": "pending"}])
    with connect() as conn:
        assert _complete_from(conn, "review")["classification"] == "pending"
        github.update(requests=[], race=build_fails_then_deploy_succeeds)
        receipt = _complete_from(conn, "review")
        expected = classification if isinstance(classification, str) else classification[app]
        assert receipt["classification"] == expected and "retry" in receipt["recovery"]
        github.pop("race")
        # A fresh read of the same head still fails; the same head accepts once everything is green.
        assert _complete_from(conn, "review")["classification"] == ("infra" if conclusion == "cancelled" else "failure")
        github.update(_one_build(app, "success"))
        assert _complete_from(conn, "review")["classification"] == "success"


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("conclusion", ["skipped", "neutral"])
def test_skipped_workflow_with_jobs_does_not_veto_a_green_head(github, conclusion):
    github.update(_GREEN, unprotected=True, rules_403=_PLAN_403)
    # A workflow whose jobs were all skipped: same head, its own suite, jobs already in the run list.
    github["suites"] = _actions("completed", conclusion, 2)
    with connect() as conn:
        assert _complete_from(conn, "review")["classification"] == "success"


@pytest.mark.platforms("linux")
def test_plan_limited_rules_keep_classic_protection_and_real_403_stays_auth(github):
    with connect() as conn:
        github["rules_403"] = _PLAN_403  # Classic protection still names the required check.
        assert _complete_from(conn, "ready")["policy"] == "required-checks"
        github["rules_403"] = "Resource not accessible by personal access token"
        denied = _complete_from(conn, "review")
        assert denied["classification"] == "auth" and "HTTP 403" in denied["detail"]


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("unprotected", [True, False])
@pytest.mark.parametrize(("status", "message", "extra"), [
    (401, _PLAN_403, {}),
    (404, _PLAN_403, {}),
    (403, "Resource not accessible by personal access token", {"hint": _PLAN_403}),
    (403, "Resource not accessible by personal access token", {"errors": [{"message": _PLAN_403}]}),
    (403, f"Access denied. {_PLAN_403}", {}),
    (403, f"{_PLAN_403} Access denied.", {}),
    (401, f"{_PLAN_403} (HTTP 403)", {}),
    (401, f"{_PLAN_403} (HTTP 403)\nAccess denied.", {}),
])
def test_only_the_plan_message_on_a_rules_403_means_no_rules(github, unprotected, status, message, extra):
    """Plan wording anywhere else is still a refused read, with or without classic protection."""
    github.update(_GREEN, runs=[("required", "success"), ("docs", "skipped")], unprotected=unprotected,
                  rules_403=message, rules_status=status, rules_extra=extra)
    with connect() as conn:
        receipt = _complete_from(conn, "review")
        assert receipt["classification"] == "auth" and "HTTP 40" in receipt["detail"]


# --- #122689: acceptance must read the repo as the ASSIGNEE profile's gh login ---

@pytest.mark.platforms("posix")
def test_acceptance_runs_gh_as_the_assignee_profile(tmp_path, monkeypatch):
    """The gh child env carries the assignee's own GH credentials (its .env),
    never the ambient/launch residue, and an invisible repo is classified
    `auth` naming the repository — not a retryable `infra` failure."""
    from pathlib import Path

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=b-token\nBWS_ACCESS_TOKEN=b-vault\n"
                                        "OP_SERVICE_ACCOUNT_TOKEN=b-op\n", encoding="utf-8")
    # Ambient residue that must NOT decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport json, os\n"
                  f"json.dump(dict(os.environ), open({str(env_dump)!r}, 'w'))\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status != "done"
        receipts = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
        assert receipts[-1]["classification"] == "auth"
        assert "acme/repo" in receipts[-1]["detail"]
    captured = json.loads(env_dump.read_text())
    assert captured["GH_TOKEN"] == "b-token"
    # gh never needs the profile's vault bootstrap token, even though its .env holds one.
    assert "BWS_ACCESS_TOKEN" not in captured and "OP_SERVICE_ACCOUNT_TOKEN" not in captured
    assert captured.get("GH_CONFIG_DIR") != "/nonexistent/launch/gh"
    assert "credentials" in (kb.get_task(conn, tid).last_failure_error or "")


@pytest.mark.platforms("posix")
def test_assignee_without_own_gh_login_never_falls_through_to_ambient_login(tmp_path, monkeypatch):
    """An assignee profile with no GH_TOKEN/GH_CONFIG_DIR of its own must not inherit the
    launch user's ~/.config/gh (HOME/XDG_CONFIG_HOME stay the launch process's): gh is pinned
    to a profile-owned config dir, its 'not logged in' exit is classified `auth` naming the profile."""
    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "launch-xdg"))

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Real gh: GH_CONFIG_DIR wins; a config dir without hosts.yml means "not logged in" (exit 4).
    gh.write_text(f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                  f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
                  "if 'GH_CONFIG_DIR' in os.environ and not os.path.exists(os.environ['GH_CONFIG_DIR']):\n"
                  "    sys.exit(4)\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'b'" in receipt["detail"] and "no login" in receipt["detail"]
    captured = json.loads(env_dump.read_text(encoding="utf-8-sig"))
    assert captured["GH_CONFIG_DIR"] == str(assignee_home / "gh")
    assert "GH_TOKEN" not in captured and "GITHUB_TOKEN" not in captured


@pytest.mark.platforms("posix")
def test_gh_env_carries_only_gh_credentials_not_the_whole_profile_scope(tmp_path, monkeypatch):
    """#134669: gh needs only its own login, so the child env must not overlay the assignee
    profile's entire secret scope — provider keys and adapter secrets stay out — while the
    #122689 identity guarantees still hold (the assignee's own GH_TOKEN wins over ambient)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(
        "GH_TOKEN=b-token\nWEIXIN_ADAPTER_SECRET=wx-secret-xyz\nPROVIDER_API_KEY=sk-zzz-999\n",
        encoding="utf-8")
    # Ambient residue that must not decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env["GH_TOKEN"] == "b-token"  # assignee identity preserved over ambient
    assert "WEIXIN_ADAPTER_SECRET" not in env  # non-gh profile secret stays out
    assert "PROVIDER_API_KEY" not in env  # the assignee's provider key stays out too
    # Ambient GH_CONFIG_DIR is dropped and no fail-closed pin fires (a GH_TOKEN exists),
    # so gh's config dir is simply absent from the child env.
    assert "GH_CONFIG_DIR" not in env


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("token_key", ["GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"])
def test_enterprise_only_profile_still_gets_the_fail_closed_pin(tmp_path, monkeypatch, token_key):
    """Every acceptance call targets github.com, where gh ignores the enterprise token vars and
    GH_HOST. A profile holding only an enterprise login therefore has no github.com login: it
    must get the pin, not fall through to the launcher's ~/.config/gh/hosts.yml (#134669)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(f"GH_HOST=ghe.corp\n{token_key}=ghe-token\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env.get("GH_TOKEN") != "launch-token"
    assert token_key not in env and "GH_HOST" not in env
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_drops_ambient_enterprise_login_on_loginless_profile(tmp_path, monkeypatch):
    """#134669 follow-up: the enterprise login keys are on no strip list, so an ambient
    GHE token (the launcher's) surviving into a routed profile with no gh login of its
    own would satisfy the fail-closed check and run gh as the launcher — the #122689
    identity leak for GitHub Enterprise. The trio must be dropped, and the pin must fire."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("OPENAI_API_KEY=sk-aaa\n", encoding="utf-8")
    # Ambient enterprise login the launcher happens to carry.
    monkeypatch.setenv("GH_HOST", "ghe.corp")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "launch-ghe")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "launch-ghe-2")

    env = _gh_env(str(assignee_home)) or {}
    assert "GH_HOST" not in env and "GH_ENTERPRISE_TOKEN" not in env
    assert "GITHUB_ENTERPRISE_TOKEN" not in env
    # No login of its own survived, so the fail-closed pin fires instead of a fall-through.
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_keeps_the_assignee_profiles_own_proxy(tmp_path, monkeypatch):
    """A routed child loses the launcher's .env, so a proxy in the assignee's own .env must still
    reach gh or it cannot reach github.com; a proxy is not a login, so the pin still fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("HTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=localhost\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == "localhost"
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_empty_transport_var_in_assignee_env_clears_the_inherited_one(tmp_path, monkeypatch):
    """``NO_PROXY=`` in the assignee's .env clears a shell-wide ``NO_PROXY=*`` (else gh would bypass
    the assignee's proxy); an empty login key still is no login, so the pin fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.setenv("NO_PROXY", "*")
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=\nHTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == ""
    assert "GH_TOKEN" not in env and env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


def test_assigned_card_with_unresolvable_profile_is_auth_not_ambient(tmp_path, monkeypatch):
    """A card assigned to a profile that no longer exists must not run gh as the completing
    process's ambient login: classification `auth` naming the profile, gh never invoked."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))  # any gh spawn would fail as infra
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-ghost", completion_contract="acme/repo", assignee="ghost")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'ghost'" in receipt["detail"] and "cannot be resolved" in receipt["detail"]

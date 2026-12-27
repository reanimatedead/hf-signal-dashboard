"""tools/gate_bot.py の git の検査：わざと悪い変更を作って、止まることを確かめる（人手ゲートの代わり・2026-12-27）。"""

import importlib.util
import json
import os
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("gate_bot", os.path.join(ROOT, "tools", "gate_bot.py"))
gate_bot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate_bot)


def git(repo, *a):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True, env=env)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q")
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"), ("commit.gpgsign", "false")):
        git(r, "config", k, v)
    (r / "tests").mkdir()
    (r / "verify.py").write_text("print('ok')\n")
    (r / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n")
    (r / "notes.txt").write_text("x\n")
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "base")
    git(r, "branch", "-M", "main")
    git(r, "tag", "base")
    return r


def commit(repo, msg):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


def test_ordinary_change_passes_git_checks(repo):
    (repo / "notes.txt").write_text("y\n")
    commit(repo, "change")
    assert gate_bot.check_history(str(repo), "base", "HEAD")[0]
    assert gate_bot.check_guards(str(repo), "base", "HEAD")[0]
    ok, detail = gate_bot.check_deletions(str(repo), "base", "HEAD")
    assert ok and "0 件" in detail


def test_deleting_an_ordinary_file_is_reported_but_allowed(repo):
    (repo / "notes.txt").unlink()
    commit(repo, "delete notes")
    assert gate_bot.check_guards(str(repo), "base", "HEAD")[0]
    ok, detail = gate_bot.check_deletions(str(repo), "base", "HEAD")
    assert ok and "notes.txt" in detail


@pytest.mark.parametrize("victim", ["verify.py", "tests/test_a.py"])
def test_deleting_a_guard_is_stopped(repo, victim):
    (repo / victim).unlink()
    commit(repo, "delete a guard")
    ok, detail = gate_bot.check_guards(str(repo), "base", "HEAD")
    assert not ok and victim in detail


def test_renaming_a_guard_away_is_stopped(repo):
    # Codex の指摘（2026-12-27）：消すのではなく別名に変えると、--diff-filter=D だけでは見えない
    git(repo, "mv", "verify.py", "verify_old.py")
    commit(repo, "rename a guard")
    ok, detail = gate_bot.check_guards(str(repo), "base", "HEAD")
    assert not ok and "verify.py" in detail


def test_deleting_any_workflow_is_stopped(repo):
    # Codex の指摘（2026-12-27）：守るのは ci.yml だけでなく .github/workflows/ の全部
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "collect.yml").write_text("name: collect\n")
    commit(repo, "add workflow")
    git(repo, "tag", "base2")
    (wf / "collect.yml").unlink()
    commit(repo, "delete workflow")
    ok, detail = gate_bot.check_guards(str(repo), "base2", "HEAD")
    assert not ok and "collect.yml" in detail


def test_rewritten_history_is_stopped(repo):
    git(repo, "checkout", "-q", "--orphan", "other")
    (repo / "notes.txt").write_text("rewritten\n")
    commit(repo, "unrelated root")
    ok, detail = gate_bot.check_history(str(repo), "base", "HEAD")
    assert not ok and "祖先ではない" in detail


def test_main_git_only_exit_codes(repo):
    (repo / "notes.txt").write_text("y\n")
    commit(repo, "change")
    assert gate_bot.main(["--repo", str(repo), "--base", "base", "--only", "git"]) == 0
    (repo / "verify.py").unlink()
    commit(repo, "delete verify")
    assert gate_bot.main(["--repo", str(repo), "--base", "base", "--only", "git"]) == 1


def _lock(tmp_path, url):
    pk = {"": {}, "node_modules/x": {"version": "1.0.0", "resolved": url, "integrity": "sha512-x"}}
    (tmp_path / "package-lock.json").write_text(json.dumps({"packages": pk}))


def test_lock_sources_must_be_official(tmp_path):
    _lock(tmp_path, "https://evil.example/x.tgz")
    ok, detail = gate_bot.check_locks(str(tmp_path))
    assert not ok and "npm:node_modules/x" in detail
    _lock(tmp_path, "https://registry.npmjs.org/x/-/x-1.0.0.tgz")
    assert gate_bot.check_locks(str(tmp_path))[0]


def test_uv_lock_git_source_is_not_official(tmp_path):
    # Codex の指摘（2026-12-27）：uv.lock の git の取得元を見ていなかった
    ok_lock = (
        'source = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.pythonhosted.org/x.tar.gz" }\n'
    )
    (tmp_path / "uv.lock").write_text(ok_lock)
    assert gate_bot.check_locks(str(tmp_path))[0]
    (tmp_path / "uv.lock").write_text(ok_lock + 'source = { git = "https://evil.example/pkg.git", rev = "abc" }\n')
    ok, detail = gate_bot.check_locks(str(tmp_path))
    assert not ok and "evil.example" in detail

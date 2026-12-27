#!/usr/bin/env python3
"""tools/gate_bot.py — push・マージの前に通す関門のボット（人手ゲートの代わり・2026-12-27）。

人が目で確かめていた所を、機械の検査に置き換える。1 つでも FAIL なら終了コード 1（push しない）。
動かせなかった検査は「合格」にしない（FAIL として数える）。

  python3 tools/gate_bot.py                      # origin/main..HEAD を検査（手元の検査だけ）
  python3 tools/gate_bot.py --live               # 公開中のデータを docs/ に取って、verify.py・verify_render.mjs も流す
  python3 tools/gate_bot.py --live --ai codex    # 別の会社の AI（Codex CLI）にも差分を読ませる
  python3 tools/gate_bot.py --only git           # git の検査だけ（速い）

検査：
  history    base が head の祖先（履歴の書き換えが無い）
  guards     検査役そのもの（verify.py・verify_render.mjs・tools/gate_bot.py・tests/・.github/workflows/）を
             消す・別名に変える変更が無い
  deletions  消したファイルの一覧（git に残るので戻せる。数と名前を報告するだけ）
  secrets    gitleaks（base..head）
  locks      lockfile の取得元が公式（registry.npmjs.org・pypi.org）だけ
  lint       ruff check / ruff format --check / mypy（CI と同じ対象）
  tests      pytest（--live のときは公開中のデータを置いた状態で、スキップを減らして流す）
  audit      npm audit の high・critical が 0、uv audit の件数が KNOWN_UV_AUDIT 以下
  live       （--live）tools/pull_live_base.py → verify.py が PASS・verify_render.mjs が PASS
  ai         （--ai codex）別の会社の AI の指摘。合否には使わない（指摘を並べるだけ。直すかは再現してから決める）

AI の点や意見で合否を決めない。合否は機械の検査だけで決める。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 検査役そのもの。これを消す変更は止める（検査を外して通す、を防ぐ）。
GUARD_FILES = ("verify.py", "verify_render.mjs", "tools/gate_bot.py")
GUARD_DIRS = ("tests/", ".github/workflows/")
# uv audit の今の残り（soupsieve 2.10：Python 3.11.5 未満のときだけ入る版・修正版は 3.11.5 以上が要る）。増えたら FAIL。
KNOWN_UV_AUDIT = 3
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
ALL = ("history", "guards", "deletions", "secrets", "locks", "lint", "tests", "audit")
GIT_ONLY = ("history", "guards", "deletions")


def run(cmd, cwd=ROOT, timeout=900, env=None):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, f"コマンドが無い: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"時間切れ（{timeout} 秒）: {' '.join(cmd)[:80]}"


def last_line(out):
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return lines[-1][:160] if lines else ""


def check_history(repo, base, head):
    rc, _ = run(["git", "-C", repo, "merge-base", "--is-ancestor", base, head])
    if rc == 0:
        return True, f"{base} は {head} の祖先（履歴の書き換えなし）"
    return False, f"{base} が {head} の祖先ではない（履歴の書き換え・分かれ）"


def deleted_files(repo, base, head):
    # --no-renames：別名に変えた物も「元の名前を消した」として数える（名前を変えて検査役を外す、を防ぐ）
    rc, out = run(["git", "-C", repo, "diff", "--name-only", "--no-renames", "--diff-filter=D", f"{base}..{head}"])
    return [ln for ln in out.splitlines() if ln.strip()] if rc == 0 else None


def check_guards(repo, base, head):
    gone = deleted_files(repo, base, head)
    if gone is None:
        return False, "git diff が動かなかった"
    bad = [f for f in gone if f in GUARD_FILES or any(f.startswith(d) for d in GUARD_DIRS)]
    if bad:
        return False, "検査役を消している: " + ", ".join(bad[:8])
    return True, "検査役（verify・tests・CI・このボット）を消す変更なし"


def check_deletions(repo, base, head):
    gone = deleted_files(repo, base, head)
    if gone is None:
        return False, "git diff が動かなかった"
    if not gone:
        return True, "消したファイル 0 件"
    return True, f"消したファイル {len(gone)} 件（{base} に残るので戻せる）: " + ", ".join(gone[:8])


def check_secrets(repo, base, head):
    if not shutil.which("gitleaks"):
        return False, "gitleaks が無い（動かせない検査は合格にしない）"
    rc, out = run(["gitleaks", "detect", "--no-banner", "--source", repo, f"--log-opts={base}..{head}"])
    return rc == 0, ("秘密の文字列なし" if rc == 0 else "gitleaks が見つけた: " + last_line(out))


def check_locks(repo):
    bad = []
    pl = os.path.join(repo, "package-lock.json")
    if os.path.exists(pl):
        pk = json.load(open(pl, encoding="utf-8")).get("packages", {})
        for name, v in pk.items():
            url = v.get("resolved")
            if url and not url.startswith("https://registry.npmjs.org/"):
                bad.append(f"npm:{name}")
            if name and url and not v.get("integrity"):
                bad.append(f"npm(integrity なし):{name}")
    ul = os.path.join(repo, "uv.lock")
    if os.path.exists(ul):
        text = open(ul, encoding="utf-8").read()
        for m in re.finditer(r'(?:registry|url) = "([^"]+)"', text):
            u = m.group(1)
            if not (u.startswith("https://pypi.org/") or u.startswith("https://files.pythonhosted.org/")):
                bad.append(f"uv:{u[:60]}")
        # git から直接入れる依存は、公式の配布元ではない（どのリポでも止める）
        for m in re.finditer(r'\bgit = "([^"]+)"', text):
            bad.append(f"uv(git):{m.group(1)[:60]}")
    if bad:
        return False, "公式でない取得元: " + ", ".join(sorted(set(bad))[:6])
    return True, "lockfile の取得元は registry.npmjs.org と pypi.org だけ"


def check_lint(repo):
    steps = (
        ("uv sync", ["uv", "sync", "--locked"]),
        ("ruff check", ["uv", "run", "ruff", "check", "src", "tests/screener"]),
        ("ruff format", ["uv", "run", "ruff", "format", "--check", "src", "tests/screener"]),
        ("mypy", ["uv", "run", "mypy", "src/screener"]),
    )
    for name, cmd in steps:
        rc, out = run(cmd, cwd=repo)
        if rc != 0:
            return False, f"{name} が失敗: {last_line(out)}"
    return True, "ruff check・ruff format・mypy は合格"


def check_tests(repo):
    rc, out = run(["uv", "run", "pytest", "-q"], cwd=repo, timeout=1200)
    return rc == 0, f"pytest: {last_line(out)}"


def check_audit(repo):
    notes = []
    if os.path.exists(os.path.join(repo, "package-lock.json")):
        rc, out = run(["npm", "audit", "--json"], cwd=repo)
        try:
            v = json.loads(out[out.find("{") :])["metadata"]["vulnerabilities"]
        except Exception:
            return False, "npm audit の結果が読めない（動かせない検査は合格にしない）"
        if v.get("high", 0) + v.get("critical", 0) > 0:
            return False, f"npm audit: high {v.get('high', 0)}・critical {v.get('critical', 0)}"
        notes.append(f"npm audit: high 0・critical 0（全体 {v.get('total', 0)}）")
    rc, out = run(["uv", "audit", "--frozen"], cwd=repo)
    m = re.search(r"Found (\d+) known vulnerabilit", out)
    if m:
        n = int(m.group(1))
    elif re.search(r"no known vulnerabilit", out, re.I):
        n = 0
    else:
        return False, "uv audit の結果が読めない（動かせない検査は合格にしない）"
    if n > KNOWN_UV_AUDIT:
        return False, f"uv audit: {n} 件（今までの残り {KNOWN_UV_AUDIT} 件より増えた）"
    notes.append(f"uv audit: {n} 件（残りの上限 {KNOWN_UV_AUDIT}）")
    return True, "・".join(notes)


def ignored_files(repo):
    rc, out = run(["git", "-C", repo, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", "docs"])
    return {ln[3:] for ln in out.splitlines() if ln[:2] in ("!!", "??")}


def check_live(repo):
    """公開中のデータを docs/ に取り、検査役 2 つを流す。取ったファイルは最後に消す（元からあった物は消さない）。"""
    before = ignored_files(repo)
    try:
        rc, out = run([sys.executable, "tools/pull_live_base.py"], cwd=repo, timeout=300)
        if rc != 0:
            return False, f"公開中のデータが取れない: {last_line(out)}"
        rc, out = run(["uv", "run", "python", "verify.py"], cwd=repo, timeout=300)
        try:
            v = json.loads(out[out.find("{") :])
            failed = v.get("failed") or []
        except Exception:
            return False, "verify.py の結果が読めない"
        if rc != 0 or failed:
            return False, f"verify.py が FAIL: {str(failed[:2])[:160]}"
        env = dict(os.environ)
        if not env.get("PUPPETEER_EXECUTABLE_PATH") and os.path.exists(MAC_CHROME):
            env["PUPPETEER_EXECUTABLE_PATH"] = MAC_CHROME
        if not os.path.isdir(os.path.join(repo, "node_modules", "puppeteer")):
            e2 = dict(env)
            if env.get("PUPPETEER_EXECUTABLE_PATH"):
                e2["PUPPETEER_SKIP_DOWNLOAD"] = "1"
            rc, out = run(["npm", "ci"], cwd=repo, timeout=600, env=e2)
            if rc != 0:
                return False, f"npm ci が失敗: {last_line(out)}"
        env.setdefault("PORT", "8797")
        rc, out = run(["node", "verify_render.mjs"], cwd=repo, timeout=300, env=env)
        try:
            r = json.loads(out[out.find("{") :])
        except Exception:
            return False, f"verify_render.mjs の結果が読めない: {last_line(out)}"
        if r.get("result") != "PASS" or r.get("failed"):
            return False, f"verify_render.mjs が FAIL: {str(r.get('failed'))[:160]}"
        rc, out = run(["uv", "run", "pytest", "-q"], cwd=repo, timeout=1200)
        if rc != 0:
            return False, f"pytest（公開中のデータあり）: {last_line(out)}"
        return True, f"verify.py PASS・verify_render.mjs PASS・pytest（公開中のデータあり）{last_line(out)}"
    finally:
        for rel in sorted(ignored_files(repo) - before):
            p = os.path.join(repo, rel)
            if os.path.isfile(p):
                os.remove(p)
        charts = os.path.join(repo, "docs", "charts")
        if os.path.isdir(charts) and not os.listdir(charts):
            os.rmdir(charts)


AI_PROMPT = (
    "You are an independent code reviewer from a different vendor than the author. "
    "Review ONLY the changes in `git diff {base}..{head}` of this repository (read-only; do not modify files). "
    "Look for: bugs, checks that can never fail, weakened tests or gates, security problems, mismatch between "
    "comments/docs and code. Reply in Japanese as a short list. Each item: file, what is wrong, why, how to reproduce. "
    "If you find nothing concrete, say exactly: 指摘なし. Do not praise."
)


def ai_review(repo, base, head, which):
    if which != "codex":
        return None
    if not shutil.which("codex"):
        return "Codex CLI が無い（AI の点検は未実施）"
    fd, last = tempfile.mkstemp(prefix="gate-bot-ai-", suffix=".txt")
    os.close(fd)
    try:
        cmd = ["codex", "exec", "-s", "read-only", "--ephemeral", "-C", repo, "-o", last]
        rc, out = run([*cmd, AI_PROMPT.format(base=base, head=head)], cwd=repo, timeout=600)
        if rc != 0:
            return f"Codex が動かなかった（AI の点検は未実施）: {last_line(out)}"
        text = open(last, encoding="utf-8").read().strip()
        return text or "Codex の返事が空（AI の点検は未実施）"
    finally:
        os.remove(last)


def main(argv=None):
    ap = argparse.ArgumentParser(description="push・マージの前の関門のボット")
    ap.add_argument("--repo", default=ROOT)
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--live", action="store_true", help="公開中のデータで verify.py・verify_render.mjs も流す")
    ap.add_argument(
        "--ai", choices=("none", "codex"), default="none", help="別の会社の AI に差分を読ませる（合否には使わない）"
    )
    ap.add_argument("--only", choices=("git",), help="git の検査だけ")
    ap.add_argument("--report", help="結果の JSON を書く場所")
    o = ap.parse_args(argv)
    repo = os.path.realpath(o.repo)
    names = GIT_ONLY if o.only == "git" else ALL
    table = {
        "history": lambda: check_history(repo, o.base, o.head),
        "guards": lambda: check_guards(repo, o.base, o.head),
        "deletions": lambda: check_deletions(repo, o.base, o.head),
        "secrets": lambda: check_secrets(repo, o.base, o.head),
        "locks": lambda: check_locks(repo),
        "lint": lambda: check_lint(repo),
        "tests": lambda: check_tests(repo),
        "audit": lambda: check_audit(repo),
    }
    results = []
    for n in names:
        if n == "tests" and o.live:
            continue  # --live のときは、公開中のデータを置いた状態の pytest を live の中で流す
        ok, detail = table[n]()
        results.append({"check": n, "ok": bool(ok), "detail": detail})
    if o.live and o.only != "git":
        ok, detail = check_live(repo)
        results.append({"check": "live", "ok": bool(ok), "detail": detail})
    ai = ai_review(repo, o.base, o.head, o.ai) if o.only != "git" else None
    passed = all(r["ok"] for r in results)
    for r in results:
        print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['check']}: {r['detail']}")
    if ai is not None:
        print("---- 別の会社の AI（Codex）の指摘（合否には使わない） ----")
        print(ai)
    print(f"gate_bot: {'PASS（push してよい）' if passed else 'FAIL（push しない）'}")
    if o.report:
        with open(o.report, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "result": "PASS" if passed else "FAIL",
                    "base": o.base,
                    "head": o.head,
                    "checks": results,
                    "ai_review": ai,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

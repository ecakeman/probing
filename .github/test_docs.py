"""Exercise real commit pairs without touching the checkout's index, refs, or remotes."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / ".github/check_docs.py"
ROW = ("| 2026-12-28 | P0 | F-06, F-11 | §11.5 | 不变：沿用现有决策条目 | "
       "不变：未改变任何产品行为 | 不变：未改变升级条件和发布方式 | 复核项目入口的文档链接 |\n")


def exercise(repo):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
             "-c", "core.autocrlf=false", *args], cwd=repo, text=True,
        ).strip()

    def snapshot(*parents):
        git("add", "-A")
        flags = [v for parent in parents for v in ("-p", parent)]
        return git("commit-tree", git("write-tree"), "-m", "fixture", *flags)

    def expect(start, end, error=None):
        run = subprocess.run([sys.executable, "-I", str(CHECK), start, end], cwd=repo,
                             capture_output=True, encoding="utf-8", errors="replace")
        if error is None and run.returncode == 0:
            return
        if error and run.returncode == 1 and error in run.stderr:
            return
        raise RuntimeError(f"expected {error or 'success'}; got {run.returncode}: {run.stderr}")

    git("init", "-q", "-b", "main")
    for filename in ("README.md", "AGENTS.md", ".gitattributes", ".github/check_docs.py",
                     ".github/workflows/ci.yml"):
        (repo / filename).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / filename, repo / filename)
    shutil.copytree(ROOT / "research", repo / "research")
    register = repo / "research/PROBING_DECISION_REGISTER.md"
    original = register.read_text(encoding="utf-8")
    base = snapshot()
    (repo / "README.md").write_text("Review example\n", encoding="utf-8")

    def proposal(row):
        register.write_text(original + row, encoding="utf-8", newline="\n")
        return snapshot(base)

    valid = proposal(ROW)
    expect(base, valid)
    expect(base, proposal(""), "Append one new sync row")
    expect(base, proposal(ROW.replace("F-06", "F-99")), "existing F/R/G IDs")
    expect(base, proposal(ROW.replace("§11.5", "§11.1")), "Phase 0 requires")
    expect(base, proposal(ROW.replace("未改变任何产品行为", "未改变产品行为 §99")),
           "section does not exist")
    expect(base, proposal(ROW.replace("沿用现有决策条目", "占位____")), "explain actual impact")
    expect(valid, proposal(ROW.replace("复核", "检查")), "Sync with the current base")

    release = repo / "research/PROBING_UPDATE_RELEASE_AND_ROLLOUT.md"
    with release.open("a", encoding="utf-8") as f:
        f.write("\nAdditional release requirement\n")
    expect(base, proposal(ROW), "explain actual impact")
    updated = ROW.replace("不变：未改变升级条件和发布方式", "改：§4.1 补充发布条件及验证方式")
    expect(base, proposal(updated))
    expect(base, proposal(updated.replace("§4.1", "§4.1、§99")), "section does not exist")
    (repo / "outside-phase-zero").touch()
    expect(base, proposal(updated), "Phase 0: only approved docs")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp))
    print("Document contract regression checks passed.")

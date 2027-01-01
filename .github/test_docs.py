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

    def expect(start, end, error=None, *, build=False, disk_full=False):
        flags = ["--probe"] if build else []
        runner = [sys.executable, "-I"]
        if disk_full:
            runner.extend(["-c", "import runpy, sys, unittest.mock as m\n"
                           "sys.argv.pop(0)\n"
                           "with m.patch('zipapp.create_archive', side_effect=OSError('disk full')):\n"
                           "    runpy.run_path(sys.argv[0], run_name='__main__')"])
        run = subprocess.run([*runner, str(CHECK), start, end, *flags], cwd=repo,
                             capture_output=True, encoding="utf-8", errors="replace")
        if error is None and run.returncode == 0:
            if "P1-A document sync passed" in run.stdout and "§11.1、§11.2" not in run.stdout:
                raise RuntimeError("Missing UTF-8 acceptance references")
            if build and "P1-A static checks, zipapp build" not in run.stdout:
                raise RuntimeError("Missing component result")
            return
        if error and run.returncode == 1 and error in run.stderr:
            return
        raise RuntimeError(f"expected {error or 'success'}; got {run.returncode}: {run.stderr}")

    git("init", "-q", "-b", "main")
    for filename in ("README.md", "AGENTS.md", ".gitattributes", ".github/check_docs.py",
                     ".github/test_docs.py", ".github/workflows/ci.yml"):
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
    (repo / "outside-phase-zero").unlink()
    shutil.copyfile(ROOT / "research" / release.name, release)
    shutil.copyfile(ROOT / "README.md", repo / "README.md")

    # Temporary CI fixtures only. Never import or execute a working-tree Probe.
    row = ROW.replace("P0", "P1-A").replace("§11.5", "§11.1、§11.2").replace(
        "F-06, F-11", "F-01,F-02,F-03,F-06,F-11,R-03")
    expect(base, proposal(row), "Only Probe changes")
    src = repo / "probe/src"
    src.mkdir(parents=True)
    test = repo / "probe/tests/test_probe.py"
    test.parent.mkdir()
    for module in ("config", "diagnose", "capabilities"):
        (src / f"{module}.py").write_text("FIXTURE = 42\n", encoding="utf-8")
    expect(base, proposal(row), "P1-A requires all sources")
    entry = src / "__main__.py"
    entry.write_text("pass\n", encoding="utf-8")
    expect(base, proposal(row), "P1-A requires all sources")
    test.write_text("pass\n", encoding="utf-8")
    expect(base, proposal(ROW), "Probe changes require P1-A")
    expect(base, proposal(row), "First P1-A delivery must update product docs")
    with (repo / "research/PROBING_PRODUCT_RESEARCH.md").open("a", encoding="utf-8") as f:
        f.write("\nFixture delivery\n")
    row = row.replace("不变：未改变任何产品行为", "改：§10.1 记录首批交付边界")
    expect(base, proposal(row))
    expect(base, proposal(row.replace("、§11.2", "")), "Probe changes require P1-A")
    expect(base, proposal(row.replace(",R-03", "")), "Missing P1-A decision IDs")
    extra = src / "outsider.py"
    extra.touch()
    expect(base, proposal(row), "Phase 0: only approved docs")
    extra.unlink()
    ci = repo / ".github/workflows/ci.yml"
    ci.write_text("changed\n", encoding="utf-8")
    expect(base, proposal(row), "Separate P1-A")
    shutil.copyfile(ROOT / ".github/workflows/ci.yml", ci)

    # Exercise each layer against the previous committed tree. These are
    # structural fixtures, not a substitute for executing the real Probe.
    product = repo / "research/PROBING_PRODUCT_RESEARCH.md"
    governance = repo / "AGENTS.md"
    parent = snapshot(base)
    history = original + row
    previous_batch = "P1-A"
    previous_files = []
    for batch, modules, tests, ids in (
        ("P1-B", ("runtime", "scheduler", "http_provider", "storage"),
         ("runtime", "http", "storage", "mysql"), "F-05,R-01"),
        ("P1-C", ("journal",), ("journal", "replay"), "F-05,R-01,R-02,G-05,G-06"),
        ("P1-D", ("health",), ("health",), "F-05,R-01,R-02,G-06"),
        ("P1-E", ("https_provider",), ("https",), "F-05,R-01,R-02,G-06"),
    ):
        record = row.replace("P1-A", batch).replace("R-03", "R-03," + ids)
        files = [src / f"{name}.py" for name in modules]
        files.extend(test.parent / f"test_{name}.py" for name in tests)
        for path in files:
            path.write_text("pass\n", encoding="utf-8")

        def candidate(sync, start=parent):
            register.write_text(history + sync, encoding="utf-8", newline="\n")
            return snapshot(start)

        unchanged = record.replace("改：§10.1 记录首批交付边界", "不变：未改变任何产品行为")
        expect(parent, candidate(unchanged), f"First {batch}")
        with product.open("a", encoding="utf-8") as f:
            f.write(f"\n{batch} fixture\n")
        valid_batch = candidate(record)
        expect(parent, valid_batch)
        expect(parent, candidate(record.replace(batch, previous_batch)), f"require {batch}")
        for missing in ids.split(","):
            expect(parent, candidate(record.replace("," + missing, "")), f"Missing {batch}")
        governance.write_text("changed\n", encoding="utf-8")
        expect(parent, candidate(record), f"Separate {batch}")
        shutil.copyfile(ROOT / "AGENTS.md", governance)
        for path in (files[0], files[-1]):
            path.unlink()
            expect(parent, candidate(record), f"{batch} requires all sources")
            path.write_text("pass\n", encoding="utf-8")
        # Give each invalid tree its own well-formed sync row so only the
        # missing prerequisite / removed batch explains the rejection.
        if previous_files:
            register.write_text(prior_history + record, encoding="utf-8", newline="\n")
            expect(prior_parent, snapshot(prior_parent), f"{batch} needs the preceding")
        for removed in (files, previous_files):
            if removed:
                for path in removed:
                    path.unlink()
                expect(valid_batch, candidate(record * 2, valid_batch), f"{batch} cannot remove")
                for path in removed:
                    path.write_text("pass\n", encoding="utf-8")
        if batch == "P1-B":
            for path in files:
                path.unlink()
            journal = src / "journal.py"
            replay = [journal, test.parent / "test_journal.py", test.parent / "test_replay.py"]
            for path in replay:
                path.write_text("pass\n", encoding="utf-8")
            expect(parent, candidate(record.replace(batch, "P1-C")), "P1-C needs the preceding")
            for path in replay:
                path.unlink()
            for path in files:
                path.write_text("pass\n", encoding="utf-8")
        if batch == "P1-E":
            register.write_text(
                prior_history + record.replace("P1-E", "P1-D") + record,
                encoding="utf-8", newline="\n",
            )
            expect(prior_parent, snapshot(prior_parent), "Append one new sync row")
            # The two E paths constrain additions. Existing Probe paths can
            # change for integration, subject to review of the actual diff.
            for module in ("capabilities", "config", "scheduler"):
                existing = src / f"{module}.py"
                with existing.open("a", encoding="utf-8") as f:
                    f.write("# HTTPS integration fixture\n")
            expect(parent, candidate(record))
            with (src / "health.py").open("a", encoding="utf-8") as f:
                f.write("# HTTPS health counters fixture\n")
            expect(parent, candidate(record))
            extra.write_text("pass\n", encoding="utf-8")
            expect(parent, candidate(record), "Phase 0: only approved docs")
            extra.unlink()
            ci.write_text("changed\n", encoding="utf-8")
            expect(parent, candidate(record), "Separate P1-E")
            shutil.copyfile(ROOT / ".github/workflows/ci.yml", ci)
            for path in previous_files:
                path.unlink()
            expect(parent, candidate(record), "P1-E cannot remove")
            git("restore", "--source", valid_batch, "--staged", "--worktree", "--", "probe")
        prior_parent, prior_history = parent, history
        previous_batch, previous_files = batch, files
        parent, history = valid_batch, history + record

    if sys.platform != "linux":
        return
    isolated = repo / "tests"
    isolated.mkdir()
    (isolated / "test_probe.py").write_text("import unittest\nclass Test(unittest.TestCase):\n"
                                          "    def test_good(self): pass\n", encoding="utf-8")
    for stage, name in (("P1-B", "mysql"), ("P1-C", "replay"),
                        ("P1-D", "health"), ("P1-E", "https")):
        empty = isolated / f"test_{name}.py"
        empty.write_text("pass\n", encoding="utf-8")
        run = subprocess.run([sys.executable, "-I", str(CHECK), "--unit"], cwd=repo, capture_output=True)
        error = f"{stage}: No Probe tests discovered in {empty.name}".encode()
        if run.returncode != 1 or error not in run.stderr:
            raise RuntimeError(f"Empty {stage} suite was not rejected")
        empty.unlink()
    shutil.rmtree(isolated)
    for path in [*src.glob("*.py"), *test.parent.glob("*.py")]:
        if path.name not in {"__main__.py", "config.py", "capabilities.py", "diagnose.py", "test_probe.py"}:
            path.unlink()
    expect(base, proposal(row), "No Probe tests discovered", build=True)
    fixture = ("import unittest\nimport config\nclass Fixture(unittest.TestCase):\n"
               "    def test_import(self):\n        self.assertEqual(config.FIXTURE, 42)\n")
    for method in ("def test_bad(self): self.fail()",
                   "def test_bad(self): self.skipTest('fixture')",
                   "async def test_bad(self): self.fail()",
                   "def test_bad(self): yield self.fail()"):
        test.write_text(fixture + f"    {method}\n", encoding="utf-8")
        expect(base, proposal(row), "Probe tests failed, skipped or incomplete", build=True)
    test.write_text(fixture, encoding="utf-8")
    for source, error in (("invalid : :", "SyntaxError"),
                          ("import external_fixture", "Undeclared import"),
                          ("raise SystemExit(2)", "non-zero exit status 2"),
                          ("print('{}')", "Invalid offline self-check result")):
        entry.write_text(source + "\n", encoding="utf-8")
        expect(base, proposal(row), error, build=True)
    entry.write_text('import sys\nassert sys.argv[1:] == ["diagnose", "--json"]\n'
                     'print(\'{"status":"ok","checks":{"mysql":"not_configured",'
                     '"smtp":"not_configured"}}\')\n', encoding="utf-8")
    test.write_text("import warnings\nwarnings.warn('discovery', RuntimeWarning)\n" + fixture,
                    encoding="utf-8")
    expect(base, proposal(row), "RuntimeWarning: discovery", build=True)
    test.write_text(fixture + "    async def verify(self): self.fail()\n"
                    "    def test_bad(self): self.verify()\n", encoding="utf-8")
    expect(base, proposal(row), "Probe subprocess emitted unexpected stderr", build=True)
    test.write_text(fixture + "import atexit, warnings\n"
                    "atexit.register(warnings.warn, 'shutdown', RuntimeWarning)\n", encoding="utf-8")
    expect(base, proposal(row), "Probe subprocess emitted unexpected stderr", build=True)
    test.write_text(fixture, encoding="utf-8")
    complete = proposal(row)
    expect(base, complete, "OSError: disk full", build=True, disk_full=True)
    register.write_text(original + row + ROW, encoding="utf-8", newline="\n")
    expect(complete, snapshot(complete), build=True)
    entry.unlink()  # The approved snapshot must still build independently of this checkout.
    expect(base, complete, build=True)
    expect(complete, snapshot(complete), "P1-A requires all sources")
    shutil.rmtree(repo / "probe")
    expect(complete, snapshot(complete), "P1-A cannot remove the entire component")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp))
    print("Document contract regression checks passed.")

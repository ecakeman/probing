"""F-11: check committed trees; only the Ubuntu gate executes the P1-A suite."""

import ast
import datetime
import json
import re
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipapp
from pathlib import Path

REGISTER = "research/PROBING_DECISION_REGISTER.md"
PRODUCT = "research/PROBING_PRODUCT_RESEARCH.md"
RELEASE = "research/PROBING_UPDATE_RELEASE_AND_ROLLOUT.md"
DOCS = (REGISTER, PRODUCT, RELEASE)
LOG = "\n## 6. 同步记录\n"
CI_FILES = {".github/check_docs.py", ".github/workflows/ci.yml", ".github/test_docs.py"}
PHASE_ZERO = CI_FILES | set(DOCS) | {
    "README.md", "AGENTS.md", "LICENSE", ".gitattributes", ".github/pull_request_template.md",
}
PROBE = {
    "probe/src/__main__.py", "probe/src/config.py", "probe/src/capabilities.py",
    "probe/src/diagnose.py", "probe/tests/test_probe.py",
}
P1A_IDS = {"F-01", "F-02", "F-03", "F-06", "F-11", "R-03"}


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def git(*args):
    return subprocess.check_output(["git", *args]).decode("utf-8")


def resolve(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()


def read_docs(sha):
    docs = [git("show", f"{sha}:{path}") for path in DOCS]
    require(docs[0].count(LOG) == 1, "Keep the decision register and its sync log")
    docs[0], log = docs[0].split(LOG)
    return docs, log


def clean(value):
    return re.sub(r"\s+", "", value)


def check(base, head):
    head = resolve(head)
    files = set(git("ls-tree", "-rz", "--name-only", head).strip("\0").split("\0"))
    require(files <= PHASE_ZERO | PROBE, "Phase 0: only approved docs and CI files or P1-A allowed")
    require(set(DOCS) | {"README.md", "AGENTS.md"} | CI_FILES <= files,
            "Missing required baseline file")
    if files & PROBE:
        require(PROBE <= files, "P1-A requires all sources, entry point and tests")
    for entry in git("ls-tree", "-rz", head).split("\0"):
        require(not entry or entry.startswith("100644 blob "), "Expected regular text files")
    docs, log = read_docs(head)
    register, product, release = docs
    ids = re.findall(r"^\| ([FRG]-\d{2}) \|", register, re.M)
    require(len(ids) == len(set(ids)), "Duplicate decision ID")
    for prefix, count in (("F", 11), ("R", 8), ("G", 7)):
        require(all(f"{prefix}-{n:02d}" in ids for n in range(1, count + 1)),
                "Keep stable IDs; mark superseded decisions in place")
    require(all(f"### Phase {n}：" in product for n in range(6)), "Missing product phase")
    require(all(f"### 11.{n} " in product for n in range(1, 6)), "Missing acceptance section")
    require("### 4.1 " in release and "### 4.2 " in release and "## 10. " in release,
            "Keep CI, release and rollout acceptance separate")
    if base == "0" * 40:
        require(len(git("rev-list", "--parents", "-n1", head).split()) == 1,
                "An empty base is only allowed on the root commit")
        old = ["", "", ""]
        added = log.strip().splitlines()[2:]
        changed = files
    else:
        base = resolve(base)
        require(git("merge-base", base, head).strip() == base, "Sync with the current base first")
        old, history = read_docs(base)
        require(log.startswith(history), "Sync history is append-only")
        added = log[len(history):].strip().splitlines()
        changed = set(git("diff", "--no-renames", "--name-only", "-z", base, head).split("\0")) - {""}
    require(len(added) == 1, "Append one new sync row per PR in register section 6")
    fields = [item.strip() for item in added[0].split("|")]
    require(len(fields) == 10 and not fields[0] and not fields[-1], "Invalid sync table row")
    date, phase, refs, acceptance, *impact, evidence = fields[1:-1]
    datetime.date.fromisoformat(date)
    referenced = {ref.strip() for ref in refs.split(",")}
    require(referenced <= set(ids), "Use existing F/R/G IDs separated by commas")
    if changed & PROBE:
        require(PROBE <= files, "P1-A cannot remove the entire component")
        require(changed <= PROBE | set(DOCS) | {"README.md"},
                "Separate P1-A from CI and governance changes")
        require(phase == "P1-A" and acceptance == "§11.1、§11.2",
                "Probe changes require P1-A and §11.1、§11.2")
        require(P1A_IDS <= referenced, "Missing P1-A decision IDs")
        require(base != "0" * 40, "Probe needs a reviewed CI baseline")
        if not git("ls-tree", base, "probe"):
            require(impact[1].startswith("改："), "First P1-A delivery must update product docs")
    else:
        require(phase == "P0", "Only Probe changes can use P1-A")
        require(acceptance == "§11.5", "Phase 0 requires product acceptance §11.5")
    for path, before, after, note in zip(DOCS, old, docs, impact, strict=True):
        edited = clean(before) != clean(after)
        prefix = "改：" if edited else "不变："
        detail = note.removeprefix(prefix)
        reason = re.sub(r"§\d+(?:\.\d+)*", "", detail)
        require(note.startswith(prefix) and sum(c.isalnum() for c in reason) >= 6,
                f"{path}: explain actual impact with {prefix}")
        if edited:
            require(re.match(r"§\d", detail), f"{path}: cite the changed section after 改：")
        headings = set(re.findall(r"^#{2,4} (\d+(?:\.\d+)*)\.? ", after, re.M))
        sections = re.findall(r"§(\d+(?:\.\d+)*)", detail)
        require(len(sections) == detail.count("§") and set(sections) <= headings,
                f"{path}: referenced section does not exist")
    require(len(clean(evidence)) >= 8 and any(c.isalnum() for c in evidence),
            "Provide a reproducible check or evidence")
    if changed & CI_FILES:
        require("F-11" in referenced and impact[2].startswith("改："),
                "CI changes must cite F-11 and update the release contract")
    print(f"{phase} document sync passed: {refs} / {acceptance}.", flush=True)
    return head if files & PROBE else None


def run_unit_tests():
    """Run the tests against the built archive, in a separate interpreter."""
    sys.path.insert(0, str(Path("probe.pyz").resolve()))
    suite = unittest.TestLoader().discover("tests")
    count = suite.countTestCases()
    require(count, "No Probe tests discovered")
    # A coroutine returned from a regular TestCase is counted but never awaited.
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2, warnings="error").run(suite)
    require(result.wasSuccessful() and not result.skipped and not result.expectedFailures
            and result.testsRun == count, "Probe tests failed, skipped or incomplete")
    print("Probe tests complete")


def build_probe(head, root):
    """Materialize exactly the approved Git blobs, not local/untracked files."""
    (root / "src").mkdir()
    (root / "tests").mkdir()
    modules = sys.stdlib_module_names | {Path(f).stem for f in PROBE if f.startswith("probe/src/")}
    for name in sorted(PROBE):
        data = subprocess.check_output(["git", "show", f"{head}:{name}"])
        with warnings.catch_warnings():
            warnings.simplefilter("error", SyntaxWarning)
            compile(data, name, "exec")
        tree = ast.parse(data, filename=name)
        require(tree.body, f"Empty module: {name}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imports = [node.module or ""]
            else:
                continue
            for module in imports:
                require(module.split(".")[0] in modules, f"Undeclared import {module} in {name}")
        (root / Path(name).relative_to("probe")).write_bytes(data)
    zipapp.create_archive(root / "src", root / "probe.pyz")


def run_checked(root, *args, timeout):
    # Enable strict warnings before imports. Unraisable exceptions (including
    # coroutine cleanup at interpreter shutdown) may only be visible on stderr.
    command = [sys.executable, "-I", "-S", "-B", "-Werror", *args]
    proc = subprocess.run(command, cwd=root, capture_output=True, timeout=timeout)
    if proc.returncode or proc.stderr:
        sys.stderr.buffer.write(proc.stdout + proc.stderr)
        proc.check_returncode()
        raise SystemExit("Probe subprocess emitted unexpected stderr")
    return proc.stdout


def verify_probe(head):
    require(sys.version_info[:2] == (3, 12), "P1-A requires Python 3.12")
    with tempfile.TemporaryDirectory() as tmp:
        build_probe(head, Path(tmp))
        tests = run_checked(tmp, str(Path(__file__).resolve()), "--unit", timeout=60)
        require(tests.splitlines()[-1:] == [b"Probe tests complete"],
                "Probe test runner did not complete")
        sys.stdout.buffer.write(tests)
        report = json.loads(run_checked(tmp, "probe.pyz", "diagnose", "--json", timeout=10))
        require(isinstance(report, dict) and report.get("status") == "ok"
                and report.get("checks") == {"mysql": "not_configured", "smtp": "not_configured"},
                "Invalid offline self-check result")
    print("P1-A static checks, zipapp build, tests and offline self-check passed.")


if __name__ == "__main__":
    # -I ignores PYTHONUTF8; Windows pipes otherwise default to the local code page.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--unit"]:
        run_unit_tests()
    else:
        require(len(sys.argv) == 3 or (len(sys.argv) == 4 and sys.argv[3] == "--probe"),
                "Usage: check_docs.py BASE HEAD [--probe]")
        commit = check(*sys.argv[1:3])
        if not commit:
            print("No Probe sources; policy only. No product build or release.")
        elif len(sys.argv) == 4:
            verify_probe(commit)

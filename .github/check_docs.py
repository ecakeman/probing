"""F-11: check committed trees; only Ubuntu builds and runs Probe."""

import ast
import contextlib
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import warnings
import zipapp
import zipfile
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
P1A = {
    "probe/src/__main__.py", "probe/src/config.py", "probe/src/capabilities.py",
    "probe/src/diagnose.py", "probe/tests/test_probe.py",
}
P1B = {
    "probe/src/runtime.py", "probe/src/scheduler.py", "probe/src/http_provider.py",
    "probe/src/storage.py", "probe/tests/test_runtime.py", "probe/tests/test_http.py",
    "probe/tests/test_storage.py", "probe/tests/test_mysql.py",
}
P1C = {"probe/src/journal.py", "probe/tests/test_journal.py", "probe/tests/test_replay.py"}
P1D = {"probe/src/health.py", "probe/tests/test_health.py"}
P1E = {"probe/src/https_provider.py", "probe/tests/test_https.py"}
P1A_IDS = {"F-01", "F-02", "F-03", "F-06", "F-11", "R-03"}
P1B_IDS = P1A_IDS | {"F-05", "R-01"}
PHASES = {
    "P1-A": (P1A, P1A_IDS),
    "P1-B": (P1B, P1B_IDS),
    "P1-C": (P1C, P1B_IDS | {"R-02", "G-05", "G-06"}),
    "P1-D": (P1D, P1B_IDS | {"R-02", "G-06"}),
    "P1-E": (P1E, P1B_IDS | {"R-02", "G-06"}),
}
# Delivery order defines the complete set of required predecessor files.
PROBE = set()
PREREQUISITES = {}
for phase_name, (phase_files, _) in PHASES.items():
    PREREQUISITES[phase_name] = PROBE.copy()
    PROBE.update(phase_files)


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
    require(files <= PHASE_ZERO | PROBE, "Phase 0: only approved docs and CI files or Probe allowed")
    require(set(DOCS) | {"README.md", "AGENTS.md"} | CI_FILES <= files,
            "Missing required baseline file")
    for name, (group, _) in PHASES.items():
        if files & group:
            require(group <= files, f"{name} requires all sources, entry point and tests")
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
        require(base != "0" * 40, "Probe needs a reviewed CI baseline")
        previous = set(git("ls-tree", "-r", "--name-only", base, "probe").splitlines())
        stage = next(name for name in reversed(PHASES) if (files | previous) & PHASES[name][0])
        group, required_ids = PHASES[stage]
        require(previous <= files, f"{stage} cannot remove the entire component or a batch")
        require(PREREQUISITES[stage] <= previous, f"{stage} needs the preceding batch first")
        require(changed <= PROBE | set(DOCS) | {"README.md"},
                f"Separate {stage} from CI and governance changes")
        require(phase == stage and acceptance == "§11.1、§11.2",
                f"Probe changes require {stage} and §11.1、§11.2")
        require(required_ids <= referenced, f"Missing {stage} decision IDs")
        if not previous & group:
            require(impact[1].startswith("改："), f"First {stage} delivery must update product docs")
    else:
        require(phase == "P0", "Only Probe changes can use a P1 batch")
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
    suite = unittest.TestSuite()
    for path in sorted(Path("tests").glob("test_*.py")):
        batch = next(name for name, (group, _) in PHASES.items()
                     if f"probe/tests/{path.name}" in group)
        cases = unittest.TestLoader().discover("tests", pattern=path.name)
        require(cases.countTestCases(), f"{batch}: No Probe tests discovered in {path.name}")
        suite.addTests(cases)
    count = suite.countTestCases()
    require(count, "No Probe tests discovered")
    # A coroutine returned from a regular TestCase is counted but never awaited.
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2, warnings="error").run(suite)
    require(result.wasSuccessful() and not result.skipped and not result.expectedFailures
            and result.testsRun == count, "Probe tests failed, skipped or incomplete")
    print("Probe tests complete")


def bundle_driver(destination):
    """Use the pinned pure-Python wheel without modifying the host interpreter."""
    url = ("https://files.pythonhosted.org/packages/a3/60/"
           "acffa1e7261fdc68fadf6f196b66058e03dcb3df239f2c0acbfd11165845/"
           "pymysql-1.2.4-py3-none-any.whl")
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read(1 << 20)
    require(hashlib.sha256(data).hexdigest() ==
            "e169bed906168fffd0088925f45b3df024c2775c6fd128da0df773d47c458840",
            "Unexpected PyMySQL wheel digest")
    with zipfile.ZipFile(io.BytesIO(data)) as wheel:
        wheel.extractall(destination)


def build_probe(head, root):
    """Materialize exactly the approved Git blobs, not local/untracked files."""
    (root / "src").mkdir()
    (root / "tests").mkdir()
    files = set(git("ls-tree", "-r", "--name-only", head, "probe").splitlines())
    modules = sys.stdlib_module_names | {Path(f).stem for f in files if f.startswith("probe/src/")}
    if files & P1B:
        modules |= {"pymysql"}
    for name in sorted(files):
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
    if files & P1B:
        bundle_driver(root / "src")
    zipapp.create_archive(root / "src", root / "probe.pyz")
    return next(name for name in reversed(PHASES) if files & PHASES[name][0])


def run_checked(root, *args, timeout, env=None):
    # Enable strict warnings before imports. Unraisable exceptions (including
    # coroutine cleanup at interpreter shutdown) may only be visible on stderr.
    command = [sys.executable, "-I", "-S", "-B", "-Werror", *args]
    proc = subprocess.run(command, cwd=root, capture_output=True, timeout=timeout, env=env)
    if proc.returncode or proc.stderr:
        sys.stderr.buffer.write(proc.stdout + proc.stderr)
        proc.check_returncode()
        raise SystemExit("Probe subprocess emitted unexpected stderr")
    return proc.stdout


@contextlib.contextmanager
def mysql_fixture():
    """Yield the private Unix socket of a fresh, network-isolated MySQL 8.4."""
    image = "mysql:8.4@sha256:dda33f32f0a2dce4cdbf3ffc3ea4db2a99d8f3fa4f22ad41986995f5b9fa46e5"
    with tempfile.TemporaryDirectory(prefix="probing-mysql-") as tmp:
        sockets = Path(tmp) / "sockets"
        sockets.mkdir(mode=0o700)
        socket = sockets / "mysql.sock"
        # Docker records the new ID outside the mount before starting the container.
        cidfile = Path(tmp) / "container.id"
        container = ""
        try:
            subprocess.run([
                "docker", "run", "--detach", "--cidfile", str(cidfile), "--network", "none",
                "--init=false", "--user", f"{os.getuid()}:{os.getgid()}", "--tmpfs", "/var/lib/mysql",
                "--mount", f"type=bind,src={sockets},dst=/sockets",
                "-e", "MYSQL_RANDOM_ROOT_PASSWORD=1", "-e", "MYSQL_DATABASE=probing",
                "-e", "MYSQL_USER=probing", "-e", "MYSQL_PASSWORD=probing-test",
                image, "--skip-networking", "--mysqlx=OFF", "--socket=/sockets/mysql.sock",
            ], check=True, timeout=150, stdout=subprocess.DEVNULL)
            container = cidfile.read_text().strip()
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                # Only the final server replaces the entrypoint as PID 1.
                pid_one = subprocess.check_output(
                    ["docker", "exec", container, "cat", "/proc/1/comm"], timeout=5)
                if pid_one.strip() == b"mysqld" and socket.is_socket():
                    result = subprocess.run([
                        "docker", "exec", "-e", "MYSQL_PWD=probing-test", container,
                        "mysql", "--no-defaults", "--protocol=SOCKET", "--socket=/sockets/mysql.sock",
                        "--user=probing", "--database=probing", "-NBe", "SELECT 1",
                    ], capture_output=True, timeout=5)
                    if result.returncode == 0 and result.stdout.strip() == b"1":
                        yield str(socket)
                        return
                time.sleep(0.5)
            raise TimeoutError("MySQL 8.4 did not become ready on the test socket")
        finally:
            if not container and cidfile.is_file():
                container = cidfile.read_text().strip()
            if re.fullmatch(r"[0-9a-f]{64}", container):
                subprocess.run(["docker", "rm", "--force", "--volumes", container], check=True,
                               timeout=20, stdout=subprocess.DEVNULL)


def verify_probe(head):
    require(sys.version_info[:2] == (3, 12), "Probe requires Python 3.12")
    with tempfile.TemporaryDirectory() as tmp:
        stage = build_probe(head, Path(tmp))
        runner = str(Path(__file__).resolve())
        if stage == "P1-A":
            tests = run_checked(tmp, runner, "--unit", timeout=60)
        else:
            with mysql_fixture() as socket:
                tests = run_checked(tmp, runner, "--unit", timeout=180,
                                    env={**os.environ, "PROBING_TEST_SOCKET": socket})
        require(tests.splitlines()[-1:] == [b"Probe tests complete"],
                "Probe test runner did not complete")
        sys.stdout.buffer.write(tests)
        report = json.loads(run_checked(tmp, "probe.pyz", "diagnose", "--json", timeout=10))
        require(isinstance(report, dict) and report.get("status") == "ok"
                and report.get("checks") == {"mysql": "not_configured", "smtp": "not_configured"},
                "Invalid offline self-check result")
    print(f"{stage} static checks, zipapp build, tests and offline self-check passed.")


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

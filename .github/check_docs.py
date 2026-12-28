"""F-11: validate the committed change, never the runner's working tree."""

import datetime
import re
import subprocess
import sys

REGISTER = "research/PROBING_DECISION_REGISTER.md"
PRODUCT = "research/PROBING_PRODUCT_RESEARCH.md"
RELEASE = "research/PROBING_UPDATE_RELEASE_AND_ROLLOUT.md"
DOCS = (REGISTER, PRODUCT, RELEASE)
LOG = "\n## 6. 同步记录\n"
CI_FILES = {".github/check_docs.py", ".github/workflows/ci.yml", ".github/test_docs.py"}
# Expand only by a separately reviewed policy change when real component checks exist.
PHASE_ZERO = CI_FILES | set(DOCS) | {
    "README.md", "AGENTS.md", "LICENSE", ".gitattributes", ".github/pull_request_template.md",
}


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
    require(files <= PHASE_ZERO, "Phase 0: only approved docs and CI files are allowed")
    require(set(DOCS) | {"README.md", "AGENTS.md", ".github/check_docs.py",
                         ".github/workflows/ci.yml"} <= files, "Missing required baseline file")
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
        changed = set(git("diff", "--no-renames", "--name-only", "-z", base, head).split("\0"))
    require(len(added) == 1, "Append one new sync row per PR in register section 6")
    fields = [item.strip() for item in added[0].split("|")]
    require(len(fields) == 10 and not fields[0] and not fields[-1], "Invalid sync table row")
    date, phase, refs, acceptance, *impact, evidence = fields[1:-1]
    datetime.date.fromisoformat(date)
    require(phase == "P0", "Business phases need explicit approval and component CI first")
    referenced = {ref.strip() for ref in refs.split(",")}
    require(referenced <= set(ids), "Use existing F/R/G IDs separated by commas")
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
    print(f"Phase 0 document sync passed: {refs} / {acceptance}. No product build or release.")


if __name__ == "__main__":
    require(len(sys.argv) == 3, "Usage: check_docs.py BASE HEAD")
    check(*sys.argv[1:])

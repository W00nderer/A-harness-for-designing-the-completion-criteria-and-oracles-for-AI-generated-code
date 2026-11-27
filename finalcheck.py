"""
Final Check
===========

Harness-level verification of the FINISHED product. No agent is involved: every verdict here is
computed from git, the file system, a real build, the running app, or the independent Tester's report.

Order (cheapest first; a stage only runs when the previous one is clean):

  Stage 1  static    repository integrity, required files, manifests, source rules      (this module)
  Stage 2  runtime   install, production build, boot through init.sh, HTTP probes       (this module)
  Stage 3  tests     full independent Tester run over every test                         (agent.py)

Routing failures. A finding that names files is attributed to the group that delivered them
(`creates`, else the latest `may_modify`), so agent.py can recall exactly that group with the finding as
feedback. A finding nobody owns (protected files, environment, init.sh, .gitignore ...) cannot be repaired by a
Coder, so the run stops and a human decides.

Fail closed: a check that crashes is reported as a blocking finding, never skipped silently.

Standalone mode (no agents, no API key, no recall):

    python finalcheck.py --project-dir ./my_project

runs stages 1 and 2, then replaces the Tester run of stage 3 with a check that the verdicts the harness ALREADY
recorded still describe this exact code: every group approved, the last full Tester report passed every test,
and no source file changed since the commit that report ran against. It re-tests nothing.

Every expectation below comes from app_spec.md, the Foundation/Coder prompts, or the harness itself; the file
is not allowed to invent product requirements.
"""

import argparse
import asyncio
import json
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional

from appserver import APP_PORTS, AppServer, port_open
from deps import _exec, install_all, validate_manifests
from prompts import PROMPTS_DIR
from workspace import SECRET_FILE_SUFFIXES, Workspace, path_matches, read_json, write_json


ORACLE_TAG = "phase/oracle"          # set by agent.py when the Oracle phase is accepted: baseline for protected files
FINAL_TAG = "final-check/verified"   # set on the exact commit that passed every stage
FROZEN_CRITERIA_NAME = "success_criteria.frozen.md"   # same file agent.py calls FROZEN_CRITERIA
BACKEND_PORT, FRONTEND_PORT = APP_PORTS   # appserver.APP_PORTS is (backend, frontend), from app_spec.md
BUILD_TIMEOUT_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 10

# Files every finished project must contain. server/db.js is named in app_spec.md (Implementation Steps, step 1);
# the rest are the Foundation phase's own deliverables.
REQUIRED_FILES = ("app_spec.md", "success_criteria.md", "init.sh", ".gitignore", "README.md",
                  "claude-progress.md", "server/db.js")

# app_spec.md "Version Control": these must never be committed, so .gitignore must cover them.
IGNORE_PROBES = {
    "node_modules/": ["node_modules/pkg/index.js", "server/node_modules/pkg/index.js"],
    "dist/": ["dist/index.html"],
    ".env": [".env", "server/.env"],
    "SQLite database files": ["data.db", "server/data.db", "data.sqlite", "server/data.sqlite",
                              "data.sqlite3", "server/data.sqlite3"],
}


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

@dataclass
class Finding:
    check: str
    message: str
    paths: list = field(default_factory=list)    # repo-relative files the message is about (used to find the owner)
    groups: list = field(default_factory=list)   # group ids known to own the problem when no file says so
    blocking: bool = True

    def as_dict(self) -> dict:
        return {"check": self.check, "message": self.message, "paths": self.paths,
                "groups": self.groups, "blocking": self.blocking}


@dataclass
class FinalReport:
    commit: str = ""
    ran: list = field(default_factory=list)          # names of the checks that actually ran
    findings: list = field(default_factory=list)

    def add(self, check: str, message: str, paths: Optional[list] = None, groups: Optional[list] = None,
            blocking: bool = True) -> None:
        self.findings.append(Finding(check, message, list(paths or []), list(groups or []), blocking))

    def errors(self) -> list:
        return [f for f in self.findings if f.blocking]

    def warnings(self) -> list:
        return [f for f in self.findings if not f.blocking]

    def as_dict(self) -> dict:
        return {"commit": self.commit, "ran": self.ran, "findings": [f.as_dict() for f in self.findings]}


def save_report(ws: Workspace, report: FinalReport) -> Path:
    dest = ws.private_dir / "final_check"
    n = len(list(dest.glob("HARNESS_REPORT_*.json"))) + 1 if dest.exists() else 1
    path = dest / f"HARNESS_REPORT_{n:02d}.json"
    write_json(path, report.as_dict())
    return path


def print_report(report: FinalReport) -> None:
    print(f"[Final check] harness checks ran: {', '.join(report.ran) or '(none)'}")
    if not report.findings:
        print("[Final check] harness checks: all clean")
        return
    for f in report.findings:
        lines = f.message.splitlines() or [""]
        print(f"  [final check] {'ERROR' if f.blocking else 'warning'} ({f.check}) {lines[0]}")
        for extra in lines[1:]:
            print(f"      {extra}")
        if f.paths:
            print(f"      files: {', '.join(f.paths[:8])}" + (" ..." if len(f.paths) > 8 else ""))


def record_verified(ws: Workspace, report: FinalReport, commit: str, tests_total: int,
                    extra: Optional[dict] = None) -> None:
    """Mark the exact commit that passed everything (git tag + a result file next to the archived reports)."""
    ws.tag(FINAL_TAG)
    write_json(ws.private_dir / "final_check" / "RESULT.json", {
        "commit": commit, "tests_passing": tests_total, "tests_total": tests_total,
        "warnings": [f.as_dict() for f in report.warnings()],
        **(extra or {}),
    })


# --------------------------------------------------------------------------- #
# who owns a finding
# --------------------------------------------------------------------------- #

def _covers(path: str, pattern: str) -> bool:
    return path_matches(path, pattern) or path_matches(path + "/", pattern)


def owning_group(path: str, groups: list) -> Optional[str]:
    """The group that delivered `path` (creates), else the latest group that was allowed to edit it (may_modify)."""
    for key in ("creates", "may_modify"):
        exact = next((g["group_id"] for g in groups if path in g.get(key, [])), None)
        if exact:
            return exact
        covering = [g["group_id"] for g in groups if any(_covers(path, p) for p in g.get(key, []))]
        if covering:
            return covering[-1]
    return None


def attribute_findings(findings: list, groups: list) -> tuple[dict, list]:
    """Returns ({group_id: [findings]}, [findings nobody owns])."""
    valid = {g["group_id"] for g in groups}
    owned: dict = {}
    unowned: list = []
    for f in findings:
        owners = {o for p in f.paths if (o := owning_group(p, groups))} | {g for g in f.groups if g in valid}
        if not owners:
            unowned.append(f)
            continue
        for gid in sorted(owners):
            owned.setdefault(gid, []).append(f)
    return owned, unowned


# --------------------------------------------------------------------------- #
# stage 1: static checks
# --------------------------------------------------------------------------- #

def _read(path: Path) -> str:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def baseline_commit(ws: Workspace) -> Optional[str]:
    """
    The commit right after the Oracle phase was accepted: init.sh and every INSTRUCTIONS.md must still match it.
    Projects that passed the Oracle phase before the tag existed fall back to the parent of the first Coder commit.
    """
    tagged = ws.git("rev-parse", "-q", "--verify", f"{ORACLE_TAG}^{{commit}}")
    if tagged:
        return tagged
    firsts = ws.git("log", "--reverse", "--format=%H", "-E", "--grep",
                    r": coder round [0-9]+ session [0-9]+$").splitlines()
    return (ws.git("rev-parse", "-q", "--verify", f"{firsts[0]}^") or None) if firsts else None


def _check_required_files(tree: set, report: FinalReport) -> None:
    report.ran.append("required-files")
    for f in REQUIRED_FILES:
        if f not in tree:
            report.add("required-files", f"{f} is missing from the repository.", [f])


def _check_protected_files(ws: Workspace, frozen_criteria: Path, report: FinalReport) -> None:
    report.ran.append("protected-files")
    root = ws.project_dir

    canonical = PROMPTS_DIR / "app_spec.md"
    if canonical.exists() and _read(root / "app_spec.md") != _read(canonical):
        report.add("protected-files", "app_spec.md differs from the spec shipped with the harness (prompts/app_spec.md). "
                                      "It is read-only for every agent.")
    if Path(frozen_criteria).exists() and _read(root / "success_criteria.md") != _read(frozen_criteria):
        report.add("protected-files", "success_criteria.md differs from the copy frozen when the Foundation phase was "
                                      "approved. It is read-only for every agent.")

    base = baseline_commit(ws)
    if base is None:
        report.add("protected-files", "no baseline commit found (no `phase/oracle` tag and no Coder commits), so "
                                      "init.sh and the INSTRUCTIONS.md files could not be compared.", blocking=False)
        return
    changed = ws.git("diff", "--name-only", base, "HEAD", "--", "init.sh",
                     ":(glob)workflow/*/INSTRUCTIONS.md").splitlines()
    for path in changed:
        report.add("protected-files",
                   f"{path} changed after the Oracle phase was accepted; it is protected. If the change was a "
                   f"deliberate manual edit, accept it with `git tag -f {ORACLE_TAG}` and re-run.")


def _ignored(ws: Workspace, path: str) -> Optional[bool]:
    r = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ws.project_dir,
                       capture_output=True, timeout=30)
    return {0: True, 1: False}.get(r.returncode)


def _is_junk(path: str) -> bool:
    parts = path.split("/")
    return ("node_modules" in parts[:-1] or "dist" in parts[:-1] or parts[-1] == ".env"
            or parts[-1].endswith((".db", ".sqlite", ".sqlite3")))


def _check_git_hygiene(ws: Workspace, tree: set, report: FinalReport) -> None:
    report.ran.append("git-hygiene")

    for label, probes in IGNORE_PROBES.items():
        results = {p: _ignored(ws, p) for p in probes}
        if None in results.values():
            report.add("git-hygiene", f"could not evaluate .gitignore for {label}.", blocking=False)
        elif not all(results.values()):
            report.add("git-hygiene", f".gitignore does not exclude {label} (app_spec.md, Version Control).")

    tracked = sorted(p for p in tree if _is_junk(p))
    if tracked:
        report.add("git-hygiene", "files that must never be committed are tracked "
                                  "(`git rm --cached` them): " + ", ".join(tracked[:10]), tracked)

    names = set(ws.git("log", "--all", "--pretty=format:", "--name-only").splitlines())
    leaked = sorted(n for n in names if n.endswith(SECRET_FILE_SUFFIXES) or n.startswith((".oracle/", ".tester/")))
    if leaked:
        report.add("git-hygiene", f"oracle/tester files exist in git history (a Coder could read them): {leaked[:5]}")
    in_history = sorted(n for n in names if _is_junk(n) and n not in tree)
    if in_history:
        report.add("git-hygiene", "files that must never be committed appear in git history (no longer tracked): "
                                  + ", ".join(in_history[:5]), blocking=False)


def _check_manifests(ws: Workspace, report: FinalReport) -> None:
    report.ran.append("manifests")
    for problem in validate_manifests(ws.project_dir):
        report.add("manifests", problem)


_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT = re.compile(r"(?m)(^|\s)//.*$")
_NATIVE_DIALOG = re.compile(r"(?<![\w$.])((?:window\.)?(?:alert|confirm|prompt))\s*\(")
_DEFINITION = re.compile(r"(?:function|async)\s+$")
_HTML_SINK = re.compile(r"dangerouslySetInnerHTML|\.innerHTML\s*=(?!=)|insertAdjacentHTML")
_SANITIZER = re.compile(r"sanitiz|purify", re.I)


def _strip_comments(text: str) -> str:
    text = _BLOCK_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)   # keep line numbers
    return _LINE_COMMENT.sub(r"\1", text)


def _check_source_rules(ws: Workspace, tree: set, report: FinalReport) -> None:
    """Rules the project already states: no native dialogs (coder prompt), HTML sanitized on render (app_spec.md)."""
    report.ran.append("source-rules")
    files = sorted(p for p in tree if p.startswith("src/") and p.endswith((".js", ".jsx", ".ts", ".tsx")))
    sinks: dict = {}
    sanitizer_files: set = set()

    for path in files:
        text = _strip_comments(_read(ws.project_dir / path))

        hits = []
        for m in _NATIVE_DIALOG.finditer(text):
            if not _DEFINITION.search(text[:m.start()]):
                hits.append(f"line {text.count(chr(10), 0, m.start()) + 1}: {m.group(1)}(...)")
        if hits:
            report.add("native-dialogs", f"{path} uses a native browser dialog ({'; '.join(hits[:3])}). "
                                         "Use an in-app modal instead.", [path])

        if _SANITIZER.search(text):
            sanitizer_files.add(path)
        sink = _HTML_SINK.search(text)
        if sink:
            sinks[path] = text.count("\n", 0, sink.start()) + 1

    if not sinks:
        return
    if not sanitizer_files:
        report.add("html-sanitizing",
                   "HTML is rendered into the page but nothing in src/ sanitizes it. app_spec.md (Content Security) "
                   "requires all HTML to be sanitized on render.", sorted(sinks))
    else:
        for path, line in sorted(sinks.items()):
            if path not in sanitizer_files:
                report.add("html-sanitizing",
                           f"{path} (line {line}) renders HTML but does not reference a sanitizer; the harness could "
                           "not see where the value is sanitized. Verify it is sanitized on render.",
                           [path], blocking=False)


def static_checks(ws: Workspace, frozen_criteria: Path, report: FinalReport) -> None:
    tree = ws.files_at("HEAD")
    _check_required_files(tree, report)
    _check_protected_files(ws, frozen_criteria, report)
    _check_git_hygiene(ws, tree, report)
    _check_manifests(ws, report)
    _check_source_rules(ws, tree, report)


# --------------------------------------------------------------------------- #
# stage 2: runtime checks
# --------------------------------------------------------------------------- #

_SPEC_GET = re.compile(r"\bGET\s+`?(/api/[^\s`]*)")
_SOURCE_PATH = re.compile(r"(?:src|server)/[\w./\-]+\.\w+")


def spec_get_endpoints(spec_text: str) -> list[str]:
    """Parameter-free GET endpoints named in app_spec.md (they can be probed without creating any data)."""
    found: list = []
    for raw in _SPEC_GET.findall(spec_text):
        path = raw.rstrip(":.,;)")
        if not any(c in path for c in ":{<*") and path not in found:
            found.append(path)
    return found


def _group_naming(endpoint: str, ws: Workspace, groups: list) -> list[str]:
    """The first group whose instructions name the endpoint: it is the one that builds it."""
    for g in groups:
        text = _read(ws.project_dir / "workflow" / g["group_id"] / "INSTRUCTIONS.md") + "\n" + str(g.get("instructions", ""))
        if re.search(rf"\bGET\s+`?{re.escape(endpoint)}(?![\w/])", text):
            return [g["group_id"]]
    return []


def _paths_in_output(text: str, project_dir: Path, tree: set) -> list[str]:
    text = text.replace(str(project_dir) + "/", "")
    return sorted({m for m in _SOURCE_PATH.findall(text) if m in tree})


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never route localhost through a proxy


def _http_get(url: str) -> tuple[Optional[int], str, bytes]:
    try:
        with _OPENER.open(url, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read(2_000_000)
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get("Content-Type", "") if e.headers else ""), b""
    except OSError as e:
        return None, "", str(e).encode()


async def _build(ws: Workspace, report: FinalReport) -> None:
    report.ran.append("build")
    pkg = read_json(ws.project_dir / "package.json", {})
    if not (isinstance(pkg, dict) and "build" in (pkg.get("scripts") or {})):
        report.add("build", 'package.json has no "build" script, so the production build was not checked.',
                   blocking=False)
        return
    print("[Final check] building the frontend for production...", flush=True)
    code, tail = await _exec(ws.project_dir, "pnpm", "run", "build", timeout=BUILD_TIMEOUT_SECONDS)
    if code != 0:
        report.add("build", f"`pnpm run build` failed (exit {code}):\n{tail}",
                   _paths_in_output(tail, ws.project_dir, ws.files_at("HEAD")))


async def _probe(ws: Workspace, groups: list, report: FinalReport) -> None:
    report.ran.append("http-probes")
    url = f"http://localhost:{FRONTEND_PORT}/"
    status, ctype, _ = await asyncio.to_thread(_http_get, url)
    if status != 200 or "html" not in ctype.lower():
        report.add("http-probes", f"GET {url} returned {status or 'no response'} ({ctype or 'no content type'}); "
                                  "expected the frontend's HTML page.")

    for path in spec_get_endpoints(_read(ws.project_dir / "app_spec.md")):
        url = f"http://localhost:{BACKEND_PORT}{path}"
        status, ctype, body = await asyncio.to_thread(_http_get, url)
        owners = _group_naming(path, ws, groups)
        if status != 200:
            report.add("http-probes", f"GET {path} on the backend returned {status or 'no response'} "
                                      f"{body.decode(errors='replace')[:200] if status is None else ''}".strip(),
                       groups=owners)
            continue
        try:
            json.loads(body)
        except ValueError:
            report.add("http-probes", f"GET {path} returned 200 but the body is not valid JSON.", groups=owners)


async def runtime_checks(ws: Workspace, groups: list, report: FinalReport,
                         app: Optional[AppServer], manage: bool) -> None:
    if manage:
        report.ran.append("install")
        print("[Final check] installing dependencies (harness side)...", flush=True)
        error = await install_all(ws.project_dir)
        if error:
            report.add("install", f"The harness could not install the dependencies:\n{error}")
            return

    await _build(ws, report)

    started = False
    if app is not None:
        report.ran.append("app-boot")
        print("[Final check] starting the app through init.sh...", flush=True)
        error = await app.start()
        if error:
            report.add("app-boot", f"init.sh did not bring the app up on ports {list(app.ports)}:\n{error}")
            return
        started = True
    elif not all(port_open(p) for p in APP_PORTS):
        report.add("app-boot", "the app is not running and the harness is not managing it, so the HTTP probes "
                               "were skipped.", blocking=False)
        return
    try:
        await _probe(ws, groups, report)
    finally:
        if started:
            await app.stop()


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

async def _guarded(report: FinalReport, name: str, work: Callable[[], Optional[Awaitable]]) -> None:
    try:
        result = work()
        if asyncio.iscoroutine(result):
            await result
    except Exception as exc:   # fail closed: a crashed check is a finding, not a silent pass
        report.add(f"{name}-crashed", f"the {name} checks crashed ({exc!r}). This is a harness bug, not a product "
                                      "failure; the product was NOT verified.")


async def run_harness_checks(ws: Workspace, groups: list, app: Optional[AppServer],
                             frozen_criteria: Path, manage: bool = True) -> FinalReport:
    """Stage 1, then (only if clean) stage 2. `ws` must be committed (HEAD == the working tree)."""
    report = FinalReport(commit=ws.head())
    await _guarded(report, "static", lambda: static_checks(ws, frozen_criteria, report))
    if report.errors():
        print("[Final check] static checks failed; the runtime checks run once those are fixed.")
        return report
    await _guarded(report, "runtime", lambda: runtime_checks(ws, groups, report, app, manage))
    return report


# --------------------------------------------------------------------------- #
# stage 3 WITHOUT agents: do the verdicts the harness already recorded still describe this code?
# --------------------------------------------------------------------------- #

# Files whose change can alter behaviour. Docs, workflow notes, .gitignore, lockfiles and harness-managed install
# files are deliberately not on this list.
_SOURCE_ROOT_FILES = {"package.json", "index.html", "init.sh"}
_SOURCE_ROOT_PREFIXES = ("vite.config.", "tailwind.config.", "postcss.config.")


def _is_source(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if path.startswith(("src/", "server/")):
        return name not in ("pnpm-lock.yaml", "pnpm-workspace.yaml") and not name.endswith((".db", ".sqlite", ".sqlite3", ".md"))
    return name in _SOURCE_ROOT_FILES or (("/" not in path) and name.startswith(_SOURCE_ROOT_PREFIXES))


def _commit_exists(ws: Workspace, sha: str) -> bool:
    if not sha:
        return False
    r = subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=ws.project_dir, capture_output=True)
    return r.returncode == 0


def _latest_report(private_dir: Path, gid: str) -> tuple:
    files = sorted((private_dir / gid).glob("TEST_REPORT_*.json"),
                   key=lambda f: int(f.stem.rsplit("_", 1)[-1]) if f.stem.rsplit("_", 1)[-1].isdigit() else -1)
    if not files:
        return None, None
    data = read_json(files[-1], None)
    return files[-1], (data if isinstance(data, dict) else None)


def recorded_verdict_checks(ws: Workspace, groups: list, report: FinalReport, repair_passes: bool = False) -> dict:
    """
    Evidence chain, all of it already on disk: every group approved -> the LAST group's newest archived Tester
    report covers every test and passed all of them -> no source file changed since the commit that report ran
    against. Returns the evidence for RESULT.json. Re-tests nothing.
    """
    report.ran.append("recorded-verdicts")
    evidence: dict = {}
    if not groups:
        report.add("recorded-groups", "group_divide.json lists no groups.")
        return evidence

    status = ws.load_status()
    not_approved = [g["group_id"] for g in groups if (status.get(g["group_id"]) or {}).get("status") != "approved"]
    if not_approved:
        report.add("recorded-groups", f"these groups are not approved: {not_approved}")

    features = ws.load_features()
    total = len(features)
    last = groups[-1]["group_id"]
    path, data = _latest_report(ws.private_dir, last)
    if data is None:
        report.add("recorded-tests", f"no readable archived Tester report for the last group ({last}) in "
                                     f"{ws.private_dir / last}; there is no recorded evidence to rely on.")
        return evidence

    results = {r.get("id"): r for r in data.get("results", []) if isinstance(r, dict)}
    missing = [i for i in range(1, total + 1) if i not in results]
    failing = [i for i in range(1, total + 1) if i in results and results[i].get("verdict") != "pass"]
    if missing:
        report.add("recorded-tests", f"the last full Tester report ({path.name}) has no verdict for tests {missing}.")
    if failing:
        report.add("recorded-tests", f"the last full Tester report ({path.name}) still has failing tests {failing}.")
    passing = total - len(missing) - len(failing)
    commit = str(data.get("commit", ""))
    evidence.update(report_file=str(path), report_commit=commit, tests_total=total, tests_passing_in_report=passing)

    approved_commit = str((status.get(last) or {}).get("commit", ""))
    base = commit if _commit_exists(ws, commit) else approved_commit
    if base and base != commit:
        report.add("recorded-drift", f"the commit the Tester report names ({commit[:8] or '?'}) no longer exists; "
                                     f"compared against the approved commit {base[:8]} instead.", blocking=False)
    if base and _commit_exists(ws, base):
        changed = [p for p in ws.git("diff", "--name-only", base, "HEAD").splitlines() if p and _is_source(p)]
        evidence.update(compared_against=base, source_files_changed_since=len(changed))
        if changed:
            report.add("recorded-drift", f"{len(changed)} source file(s) changed after the last full test pass "
                                         f"({base[:8]}), so that pass no longer describes this code: "
                                         + ", ".join(changed[:8]) + (" ..." if len(changed) > 8 else ""))
    else:
        report.add("recorded-drift", "cannot find the commit the last full test pass ran against.")

    stale = [i for i, f in enumerate(features, 1) if f.get("passes") is not True]
    if stale and not missing and not failing:
        if repair_passes:
            for i in stale:
                features[i - 1]["passes"] = True
            ws.save_features(features)
            report.add("recorded-tests", f"feature_list.json marked tests {stale} as failing (written by a later, "
                                         "unaccepted Tester session); restored them from the approved report.", blocking=False)
        else:
            report.add("recorded-tests", f"feature_list.json currently marks tests {stale} as failing, but the approved "
                                         "report passed them. A later Tester session overwrote them; re-run with "
                                         "--repair-passes to restore the recorded verdicts.", blocking=False)
    return evidence

def _resolve_project_dir(p: Path) -> Path:
    p = Path(p)
    if p.is_absolute() or str(p).startswith("generations/"):
        return p
    return Path("generations") / p                      # same convention as autonomous_agent_demo.py


async def _run_cli(args: argparse.Namespace) -> int:
    project_dir = _resolve_project_dir(args.project_dir)
    if not (project_dir / ".git").exists():
        print(f"{project_dir} is not a git project (no .git).")
        return 2
    ws = Workspace(project_dir)
    groups = ws.load_divide().get("groups", [])
    print("=" * 70 + f"\n  FINAL CHECK (no agents): {project_dir}\n" + "=" * 70)
    ws.commit_all("final check (no agents): snapshot")

    app = AppServer(ws.project_dir, ws.project_dir / ".app.log", ports=APP_PORTS, allow_reuse=False)
    report = await run_harness_checks(ws, groups, app, ws.private_dir / FROZEN_CRITERIA_NAME, manage=not args.no_install)
    evidence: dict = {}
    await _guarded(report, "recorded", lambda: evidence.update(recorded_verdict_checks(ws, groups, report, args.repair_passes)))
    print(f"[Final check] report saved to {save_report(ws, report)}")
    print_report(report)

    errors = report.errors()
    if errors:
        print("\nFINAL CHECK FAILED. No agent was run. Problems:")
        for f in errors:
            print(f"  - ({f.check}) {f.message.splitlines()[0] if f.message else ''}")
        return 1

    head = ws.head()
    total = evidence.get("tests_total", len(ws.load_features()))
    passing = evidence.get("tests_passing_in_report", total)
    summary_en = (f"FINAL CHECK PASSED (no agents): {len(report.ran)} harness checks clean ({len(report.warnings())} warning(s)); "
                  f"last full Tester report {passing}/{total} passing; {evidence.get('source_files_changed_since', 0)} source "
                  f"file(s) changed since; verified commit {head[:8]}")
    record_verified(ws, report, head, total, extra={"mode": "harness-only", "evidence": evidence, "summary_en": summary_en})
    print("\n" + summary_en)
    print(f"Result written to {ws.private_dir / 'final_check' / 'RESULT.json'} and tagged {FINAL_TAG}.")
    print("Note: this mode re-tests nothing; the behavioural verdicts are the recorded Tester verdicts.")
    return 0


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="Final check WITHOUT any agent: harness checks + recorded verdicts.")
    ap.add_argument("--project-dir", type=Path, required=True, help="same value you pass to autonomous_agent_demo.py")
    ap.add_argument("--no-install", action="store_true", help="skip the harness-side pnpm install")
    ap.add_argument("--repair-passes", action="store_true",
                    help="restore feature_list.json passes from the approved report if a later Tester session overwrote them")
    return asyncio.run(_run_cli(ap.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())

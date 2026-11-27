"""
Workspace
=========
Everything the orchestrator needs to know about WHERE things live and WHAT
state is trusted.

Layout:

    generations/myproject/             <- repo; Coder / Tester / Senior Coder cwd
    ├── app_spec.md, success_criteria.md, init.sh, src/, server/ ...
    ├── workflow/<group_id>/           <- Coder-visible: INSTRUCTIONS.md, PROGRESS.md,
    │                                     FEEDBACK.json, REVIEW.json, READY
    ├── .oracle/                       <- gitignored; only exists while the Oracle runs
    └── .tester/                       <- gitignored; only exists while the Tester runs

    generations/myproject.private/     <- not seen by Coder
    ├── feature_list.json              <- 50 tests + oracles; only the orchestrator writes "passes"
    ├── group_divide.json              <- ordered groups (list order == execution order)
    ├── group_status.json              <- checkpoint, lets a restart skip approved groups
    ├── *_complete.txt                 <- phase markers
    ├── final_check/                   <- HARNESS_REPORT_NN.json, TEST_REPORT_NN.json, RESULT.json
    └── <group_id>/TEST_REPORT_NN.json <- archived Tester reports
"""

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


EXPECTED_TESTS = 50
GROUP_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Paths git must never track (orchestrator-managed state).
IGNORED_PATHS = [
    ".oracle/", ".tester/", ".claude_settings.json", ".app.log", "preflight_report.md",
    # The SDK sandbox bind-mounts /dev/null over these dotfiles inside the project dir; `git add -A`
    # then fails with "can only add regular files" (and outside the sandbox they are junk empty files).
    ".bashrc", ".bash_profile", ".bash_login", ".profile", ".zshrc", ".zprofile", ".zshenv",
    ".gitconfig", ".gitmodules", ".ripgreprc", ".mcp.json", ".vscode/", ".idea/", ".claude/",
]

# Files any agent may legitimately touch (installing a dependency changes them),
# so they never count as a scope violation. Patterns use fnmatch; "*" crosses "/".
ALWAYS_ALLOWED = [
    "package.json",
    "pnpm-lock.yaml",
    "package-lock.json",
    "*/package.json",
    "*/pnpm-lock.yaml",
    "*/package-lock.json",
    "pnpm-workspace.yaml",    
    "*/pnpm-workspace.yaml",
]

# Never editable by a group unless a human lists it in that group's may_modify.
# Everything else that already existed when the group began IS editable (see out_of_scope).
PROTECTED_PATHS = ["app_spec.md", "success_criteria.md", "init.sh", ".gitignore", "workflow/"]

# Substrings that must never appear in git history (the Coder can run `git log -p`).
SECRET_FILE_SUFFIXES = ("feature_list.json", "group_divide.json", "TESTS.json")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def path_matches(path: str, pattern: str) -> bool:
    """Directory prefix ("src/") or fnmatch glob ("src/components/Task*.jsx")."""
    pattern = pattern.removeprefix("./")
    if pattern.endswith("/"):
        return path.startswith(pattern)
    return path == pattern or fnmatch.fnmatchcase(path, pattern)


# A "pass" is only accepted with one of these as `method`: evidence from actually
# running the app. Reading source code is never evidence.
EVIDENCE_METHODS = ("ui", "dom", "api", "db")


@dataclass
class TesterOutcome:
    commit: str
    # test id -> {"ok": bool, "observed": str, "feedback": str}
    results: dict = field(default_factory=dict)
    # Non-empty when the ENVIRONMENT (no browser, app unreachable) made testing impossible.
    # That is not a code failure: nobody is sent back to fix code, a human is asked to fix the setup.
    blocked: str = ""

    def failed(self) -> list[int]:
        return sorted(i for i, r in self.results.items() if not r["ok"])

    def passed(self) -> list[int]:
        return sorted(i for i, r in self.results.items() if r["ok"])


# --------------------------------------------------------------------------- #
# Workspace
# --------------------------------------------------------------------------- #

class Workspace:
    def __init__(self, project_dir: Path):
        self.project_dir = Path(project_dir).resolve()
        self.private_dir = self.project_dir.parent / f"{self.project_dir.name}.private"
        self.oracle_dir = self.project_dir / ".oracle"
        self.tester_dir = self.project_dir / ".tester"
        self.workflow_dir = self.project_dir / "workflow"
        self.report_error = ""   # why the last read_report() returned None

    # ---- paths ----------------------------------------------------------- #

    @property
    def features_file(self) -> Path:
        return self.private_dir / "feature_list.json"

    @property
    def divide_file(self) -> Path:
        return self.private_dir / "group_divide.json"

    @property
    def status_file(self) -> Path:
        return self.private_dir / "group_status.json"

    def group_dir(self, group_id: str) -> Path:
        return self.workflow_dir / group_id

    def marker(self, name: str) -> Path:
        return self.private_dir / f"{name}_complete.txt"

    def current_phase(self) -> str:
        for name in ("foundation", "oracle", "coder"):
            if not self.marker(name).exists():
                return name.upper()
        return "FINAL_CHECK"

    # ---- git ------------------------------------------------------------- #

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args], cwd=self.project_dir, capture_output=True, text=True
        )

    def git(self, *args: str) -> str:
        return self._git(*args).stdout.strip()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def dirty_paths(self) -> list[str]:
        """Tracked changes + untracked (non-ignored) files, as repo-relative paths."""
        out = self._git("status", "--porcelain", "-z", "--untracked-files=all").stdout
        entries = out.split("\0")
        paths, i = [], 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if len(entry) < 4:
                continue
            paths.append(entry[3:])
            if entry[0] in "RC": 
                i += 1
        return paths

    def changed_files(self, base: str) -> list[str]:
        out = self._git("diff", "--name-only", "-z", "--no-renames", base, "HEAD").stdout
        return [p for p in out.split("\0") if p]

    def commit_all(self, message: str) -> bool:
        """Snapshot the working tree so every Tester run has an exact commit to point at."""
        added = self._git("add", "-A")
        if added.returncode != 0:
            print(f"  [git] WARNING: `git add -A` failed, nothing was committed: {added.stderr.strip()[:300]}")
            return False
        if not self._git("status", "--porcelain").stdout.strip():
            return False
        result = self._git(
            "-c", "user.name=orchestrator", "-c", "user.email=orchestrator@localhost",
            "commit", "-q", "-m", message,
        )
        return result.returncode == 0

    def tag(self, name: str) -> None:
        self._git("tag", "-f", name)

    def revert_to(self, commit: str) -> None:
        """Discard everything after `commit`, tracked or untracked. Ignored files survive."""
        self._git("reset", "--hard", "-q", commit)
        self._git("clean", "-fdq")

    def ensure_ignored(self) -> None:
        """Make sure orchestrator-managed paths are gitignored and untracked. Idempotent."""
        gitignore = self.project_dir / ".gitignore"
        text = gitignore.read_text() if gitignore.exists() else ""
        existing = set(text.splitlines())
        missing = [p for p in IGNORED_PATHS if p not in existing]
        if missing:
            prefix = "" if (not text or text.endswith("\n")) else "\n"
            gitignore.write_text(
                text + prefix + "\n# orchestrator-managed\n" + "\n".join(missing) + "\n"
            )
        self._git("rm", "--cached", "--ignore-unmatch", "-q", ".claude_settings.json")
        self.commit_all("chore: ignore orchestrator-managed paths")

    # ---- scope enforcement ---------------------------------------------- #

    def scope_patterns(self, group_id: str, scope_groups: list[dict]) -> list[str]:
        patterns = [*ALWAYS_ALLOWED, f"workflow/{group_id}/"]
        for g in scope_groups:
            patterns += g.get("creates", []) + g.get("may_modify", [])
        return patterns

    def files_at(self, commit: str) -> set[str]:
        out = self._git("ls-tree", "-r", "--name-only", "-z", commit).stdout
        return {p for p in out.split("\0") if p}

    def out_of_scope(
        self,
        paths: list[str],
        group_id: str,
        scope_groups: list[dict],
        base_commit: Optional[str] = None,
    ) -> list[str]:
        """
        A changed path is allowed if it matches the group's creates / may_modify / ALWAYS_ALLOWED /
        own workflow folder. With a base_commit it is ALSO allowed when it is an existing file from earlier
        work (small edits to earlier groups' files are normal at seams) unless it is protected.
        New files must live inside `creates`. Without a base_commit the rule is strict.
        """
        patterns = self.scope_patterns(group_id, scope_groups)
        existing = self.files_at(base_commit) if base_commit else set()
        bad = []
        for p in paths:
            if any(path_matches(p, pat) for pat in patterns):
                continue
            if p in existing and not any(path_matches(p, prot) for prot in PROTECTED_PATHS):
                continue
            bad.append(p)
        return bad

    def earlier_files_edited(self, paths: list[str], group_id: str, scope_groups: list[dict], base_commit: str) -> list[str]:
        """Existing files changed by this group that its own `creates` does not cover (for the reviewer)."""
        creates = [c for g in scope_groups for c in g.get("creates", [])]
        existing = self.files_at(base_commit)
        return [p for p in paths if p in existing and not any(path_matches(p, c) for c in creates)
                and not p.startswith(f"workflow/{group_id}/")]

    def unexpected_changes(self, commit: str, ignore: Optional[list[str]] = None) -> list[str]:
        """What a read-only role (Tester / Senior Coder) must NOT have changed."""
        problems = []
        if self.head() != commit:
            problems.append(f"HEAD moved from {commit[:8]} to {self.head()[:8]}")
        allowed = [*ALWAYS_ALLOWED, *(ignore or [])]
        problems += [
            p for p in self.dirty_paths()
            if not any(path_matches(p, pat) for pat in allowed)
        ]
        return problems

    # ---- oracle / features ---------------------------------------------- #

    def load_features(self) -> list[dict]:
        return read_json(self.features_file, [])

    def save_features(self, features: list[dict]) -> None:
        write_json(self.features_file, features)

    def load_divide(self) -> dict:
        return read_json(self.divide_file, {})

    def load_status(self) -> dict:
        return read_json(self.status_file, {})

    def save_status(self, status: dict) -> None:
        write_json(self.status_file, status)

    def feature(self, test_id: int) -> dict:
        return self.load_features()[test_id - 1]

    def tests_for(self, ids: list[int]) -> list[dict]:
        """Tests as the Tester sees them: stable id, no previous verdict (avoids anchoring)."""
        features = self.load_features()
        return [
            {"id": i, **{k: v for k, v in features[i - 1].items() if k != "passes"}}
            for i in ids
        ]

    def passing_ids(self) -> list[int]:
        return [i for i, f in enumerate(self.load_features(), 1) if f.get("passes") is True]

    def regression_ids(self, group_id: str) -> list[int]:
        """
        Tests of every OTHER approved group. Derived from group status rather than from
        current "passes", so a test that just regressed to false stays in the set until
        it is verified passing again.
        """
        status = self.load_status()
        ids: list[int] = []
        for g in self.load_divide().get("groups", []):
            if g["group_id"] != group_id and status.get(g["group_id"], {}).get("status") == "approved":
                ids += g.get("test_cases", [])
        return ids

    def apply_outcome(self, outcome: TesterOutcome) -> None:
        """The ONLY place "passes" is ever written."""
        features = self.load_features()
        for test_id, r in outcome.results.items():
            features[test_id - 1]["passes"] = bool(r["ok"])
        self.save_features(features)

    def validate_oracle_files(self) -> list[str]:
        """Return a list of problems (empty list == valid)."""
        src = self.oracle_dir if (self.oracle_dir / "feature_list.json").exists() else self.private_dir
        features = read_json(src / "feature_list.json")
        divide = read_json(src / "group_divide.json")
        errors: list[str] = []

        if not isinstance(features, list):
            return ["feature_list.json missing or not a JSON array"]
        if not isinstance(divide, dict):
            return ["group_divide.json missing or not a JSON object"]

        if len(features) != EXPECTED_TESTS:
            errors.append(f"feature_list.json has {len(features)} tests, expected {EXPECTED_TESTS}")
        for n, f in enumerate(features, 1):
            if not isinstance(f, dict) or not all(k in f for k in ("description", "steps", "oracle", "passes")):
                errors.append(f"test #{n} is missing description/steps/oracle/passes")
            elif f["passes"] is not False:
                errors.append(f"test #{n} must start with passes=false")

        groups = divide.get("groups")
        if not isinstance(groups, list) or not 2 <= len(groups) <= 8:
            errors.append("group_divide.json needs 2-8 groups")
            return errors

        seen_ids, assigned = set(), []
        for g in groups:
            gid = g.get("group_id", "")
            if not isinstance(gid, str) or not GROUP_ID_RE.match(gid):
                errors.append(f"bad group_id {gid!r} (letters, digits, _ and - only)")
                continue
            if gid in seen_ids:
                errors.append(f"duplicate group_id {gid}")
            seen_ids.add(gid)
            if not (self.workflow_dir / gid / "INSTRUCTIONS.md").exists():
                errors.append(f"workflow/{gid}/INSTRUCTIONS.md missing")
            creates, may_modify = g.get("creates"), g.get("may_modify")
            if not (isinstance(creates, list) and all(isinstance(p, str) for p in creates)):
                errors.append(f"{gid}: 'creates' must be a list of paths")
            if not (isinstance(may_modify, list) and all(isinstance(p, str) for p in may_modify)):
                errors.append(f"{gid}: 'may_modify' must be a list of paths (may be empty)")
            ids = g.get("test_cases")
            if not (isinstance(ids, list) and ids and all(isinstance(i, int) for i in ids)):
                errors.append(f"{gid}: 'test_cases' must be a non-empty list of ints")
                continue
            assigned += ids

        if sorted(assigned) != list(range(1, EXPECTED_TESTS + 1)):
            errors.append(f"test_cases must cover 1..{EXPECTED_TESTS} exactly once across groups")

        history = self.git("log", "--all", "--pretty=format:", "--name-only")
        leaked = sorted({n for n in history.splitlines() if n.endswith(SECRET_FILE_SUFFIXES)})
        if leaked:
            errors.append(f"oracle files were committed to git (Coder could read them): {leaked}")
        return errors

    def promote_oracle(self) -> None:
        """Move oracle output out of the repo into the private dir."""
        self.private_dir.mkdir(parents=True, exist_ok=True)
        for name in ("feature_list.json", "group_divide.json"):
            src = self.oracle_dir / name
            if src.exists():
                dest = self.private_dir / name
                dest.unlink(missing_ok=True)
                shutil.move(str(src), str(dest))
        shutil.rmtree(self.oracle_dir, ignore_errors=True)
        if not self.status_file.exists():
            self.save_status({})

    # ---- feedback to the Coder ------------------------------------------ #

    def write_feedback(self, group_id: str, feedback: Optional[dict]) -> None:
        path = self.group_dir(group_id) / "FEEDBACK.json"
        if feedback is None:
            path.unlink(missing_ok=True)
        else:
            write_json(path, feedback)

    # ---- tester plumbing ------------------------------------------------- #

    def stage_tester_input(self, commit: str, assigned: list[int], regression: list[int]) -> None:
        shutil.rmtree(self.tester_dir, ignore_errors=True)
        write_json(self.tester_dir / "TESTS.json", {
            "commit": commit,
            "assigned": self.tests_for(assigned),
            "regression": self.tests_for(regression),
        })

    def clear_tester_dir(self) -> None:
        shutil.rmtree(self.tester_dir, ignore_errors=True)

    def read_report(self, commit: str, expected_ids: list[int]) -> Optional[TesterOutcome]:
        """
        Parse .tester/TEST_REPORT.json. Returns None (and sets self.report_error) if the
        report is unusable so the caller can retry: wrong commit, malformed, missing a
        verdict, or a "pass" not backed by runtime evidence (see EVIDENCE_METHODS).
        A report with a "blocked" reason means the environment prevented testing.
        """
        self.report_error = ""
        data = read_json(self.tester_dir / "TEST_REPORT.json")
        if not isinstance(data, dict):
            self.report_error = "report missing or not valid JSON"
            return None
        if data.get("commit") != commit:
            self.report_error = "report is for a different commit"
            return None
        blocked = str(data.get("blocked", "")).strip()
        if blocked:
            return TesterOutcome(commit, {}, blocked=blocked)

        results = {}
        for r in data.get("results", []):
            if not isinstance(r, dict) or not isinstance(r.get("id"), int):
                self.report_error = "malformed result entry"
                return None
            if r.get("verdict") not in ("pass", "fail"):
                self.report_error = f"test {r.get('id')}: verdict must be 'pass' or 'fail'"
                return None
            observed = str(r.get("observed", "")).strip()
            feedback = str(r.get("feedback", "")).strip()
            if r["verdict"] == "pass":
                method = str(r.get("method", "")).strip().lower()
                if not observed or method not in EVIDENCE_METHODS:
                    self.report_error = (
                        f"test {r['id']}: a pass needs 'observed' evidence and method in "
                        f"{EVIDENCE_METHODS}; reading source code is not evidence"
                    )
                    return None
            results[r["id"]] = {"ok": r["verdict"] == "pass", "observed": observed, "feedback": feedback}
        missing = [i for i in expected_ids if i not in results]
        if missing:
            self.report_error = f"no verdict for tests {missing}"
            return None
        return TesterOutcome(commit, {i: results[i] for i in expected_ids})

    def archive_report(self, label: str) -> None:
        src = self.tester_dir / "TEST_REPORT.json"
        if not src.exists():
            return
        dest_dir = self.private_dir / label
        dest_dir.mkdir(parents=True, exist_ok=True)
        n = len(list(dest_dir.glob("TEST_REPORT_*.json"))) + 1
        shutil.copy(src, dest_dir / f"TEST_REPORT_{n:02d}.json")
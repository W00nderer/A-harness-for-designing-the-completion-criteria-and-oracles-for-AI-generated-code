"""
Agent Session Logic
===================

Sequential pipeline:

    FOUNDATION -> ORACLE -> for each group, in order:
                              Coder  ->  Tester  ->  Senior Coder (loop on failure)
                         -> FINAL CHECK (harness checks + full Tester run, or no Tester, 
                                         depends on the version)

Trust model:
  * Only this module writes "passes" in feature_list.json, and only from a
    Tester report whose commit hash matches the code that was tested.
  * The Coder never sees test cases or oracles.
  * Tester and Senior Coder are read-only on source code, verify with git.
"""
import asyncio
import json
from pathlib import Path
from typing import Optional

from claude_code_sdk import ClaudeSDKClient

from appserver import APP_PORTS, AppServer
from client import create_client, role_policy
from progress import print_session_header, print_progress_summary
from prompts import (
    get_foundation_prompt,
    get_oracle_prompt,
    get_coder_prompt,
    get_tester_prompt,
    get_senior_coder_prompt,
    copy_spec_to_project,
)
from deps import DependencySync, install_all, validate_manifests
from preflight import (
    check_group_rights, check_init_script, check_oracle_alignment, check_role_path_conflicts, check_success_criteria,
    freeze_success_criteria, missing_deliverables, run_preflight,
)
from workspace import Workspace, TesterOutcome
from finalcheck import (
    ORACLE_TAG, attribute_findings, print_report, record_verified, run_harness_checks, save_report,
)


# Configuration
AUTO_CONTINUE_DELAY_SECONDS = 3
MAX_RETRIES = 3            # Foundation / Oracle attempts
MAX_CYCLES = 4             # Coder -> Tester -> Senior Coder rounds per group
MAX_CODER_SESSIONS = 4     # Max Coder sessions per round
MAX_TESTER_ATTEMPTS = 2    # Max Tester sessions per round
MAX_REVIEW_ATTEMPTS = 2    # Max Senior Coder sessions per round
MAX_FINAL_CHECK_CYCLES = 5 # Max finalcheck rounds
RUN_REGRESSION = True      # Tester re-checks previously passing tests after every group
MANAGE_APP = True          # harness starts/stops init.sh around every Coder and Tester session
REUSE_RUNNING_APP = False  # Test against an app the harness did not start
CODER_PRESTART_TIMEOUT = 60  # Wait for the app before a Coder session 
PREFLIGHT = True           # Check Chrome's shared libraries before spending any Coder round
RESTART_TIMEOUT = 120      # Wait for the app after the harness installs new dependencies
SCOPE_PRECHECK = True      # Audit file rights before a group starts and verify its hand-over files before it is approved
SPEC_CHECKS = True         # Compare success_criteria.md / feature_list.json / INSTRUCTIONS.md with app_spec.md
FROZEN_CRITERIA = "success_criteria.frozen.md"   # Ready and approved success_criteria.md


# --------------------------------------------------------------------------- #
# Validators for the single-session phases
# --------------------------------------------------------------------------- #

def validate_foundation(ws: Workspace) -> list[str]:
    required = ["success_criteria.md", "init.sh", ".gitignore", "README.md", "claude-progress.md"]
    problems = [f"required file missing: {f}" for f in required if not (ws.project_dir / f).exists()]
    if not (ws.project_dir / ".git").exists():
        problems.append("the project is not a git repository (run `git init`)")
    if not problems:
        problems += check_init_script(ws.project_dir)
    if SPEC_CHECKS and (ws.project_dir / "success_criteria.md").exists():
        problems += check_success_criteria(ws.project_dir)
    for problem in problems:
        print(f"  [foundation validation] {problem}")
    return problems

def validate_oracle(ws: Workspace) -> list[str]:
    problems = ws.validate_oracle_files()                 
    if not problems and SPEC_CHECKS:
        src = ws.oracle_dir if (ws.oracle_dir / "feature_list.json").exists() else ws.private_dir
        problems = check_oracle_alignment(ws.project_dir, src, ws.private_dir / FROZEN_CRITERIA,
                                          coder_forbidden=role_policy(ws.project_dir, "coder")[1])
    for e in problems:
        print(f"  [oracle validation] {e}")
    return problems

def write_preflight_report(project_dir: Path, phase: str, problems: list[str]) -> None:
    report_path = project_dir / "preflight_report.md"
    lines = [
        f"# Preflight & Validation Report ({phase} Phase)",
        "",
        f"Validation failed with **{len(problems)}** blocking error(s). "
        "Review and resolve every item below before finishing your correction pass.",
        "",
        "## Blocking Errors",
        "",
    ]
    for idx, p in enumerate(problems, 1):
        lines.append(f"{idx}. {p}")
    report_path.write_text("\n".join(lines) + "\n")

def correction_block(phase: str, problems: list[str]) -> str:
    """
    Appended to the prompt of a retried Foundation/Oracle attempt. Directs the agent to read
    preflight_report.md in the project root while keeping a concise summary in the prompt.
    """
    shown = [p if len(p) <= 600 else p[:600] + " ..." for p in problems[:40]]
    hidden = len(problems) - len(shown)
    scope = {
        "FOUNDATION": "This includes success_criteria.md: it may be rewritten in this pass.",
        "ORACLE": "This includes .oracle/feature_list.json, .oracle/group_divide.json and every workflow/<group>/INSTRUCTIONS.md: "
                  "correct only what the problems below name, keep exactly 50 tests, and keep every test's \"passes\": false.",
    }[phase]
    return (
        "=== HARNESS VALIDATION FAILED ON YOUR PREVIOUS ATTEMPT ===\n"
        "This is a CORRECTION PASS of the same phase.\n"
        "FIRST, read `preflight_report.md` in your working directory for the full list of validation errors.\n"
        "Edit your existing files to fix every problem listed in `preflight_report.md` and keep everything "
        "that is already correct; do not start over. Correcting your own output from this phase is allowed here, "
        f"even where the instructions above say a file must never be altered once written. {scope}\n"
        "app_spec.md is read-only; the harness restores it if it changes. Use only facts (ports, endpoints, colours, "
        "fonts, timings, field names, libraries, features) that app_spec.md states.\n"
        "Summary of problems (see `preflight_report.md` for full details):\n" + "\n".join(f"- {p}" for p in shown)
        + (f"\n(+{hidden} more problems in `preflight_report.md`)" if hidden > 0 else "") + "\n"
    )


VALIDATORS = {"FOUNDATION": validate_foundation, "ORACLE": validate_oracle}


# --------------------------------------------------------------------------- #
# One SDK session
# --------------------------------------------------------------------------- #

async def run_agent_session(
    client: ClaudeSDKClient,
    message: str,
    project_dir: Path,
) -> tuple[str, str]:
    """
    Run a single agent session using Claude Agent SDK.

    Returns:
        (status, response_text) where status is "continue" or "error".
    """
    print("Sending prompt to Claude Agent SDK...\n")

    try:
        await client.query(message)

        response_text = ""

        while True:
            try:
                # Use an asynchronous iterator approach or safe wrapping
                async for msg in client.receive_response():
                    msg_type = type(msg).__name__

                    if msg_type == "AssistantMessage" and hasattr(msg, "content"):
                        for block in msg.content:
                            block_type = type(block).__name__

                            if block_type == "TextBlock" and hasattr(block, "text"):
                                response_text += block.text
                                print(block.text, end="", flush=True)

                            elif block_type == "ToolUseBlock" and hasattr(block, "name"):
                                print(f"\n[Tool: {block.name}]", flush=True)
                                if hasattr(block, "input"):
                                    input_str = str(block.input)
                                    if len(input_str) > 200:
                                        print(f"   Input: {input_str[:200]}...", flush=True)
                                    else:
                                        print(f"   Input: {input_str}", flush=True)

                    elif msg_type == "UserMessage" and hasattr(msg, "content"):
                        for block in msg.content:
                            block_type = type(block).__name__

                            if block_type == "ToolResultBlock":
                                result_content = getattr(block, "content", "")
                                is_error = getattr(block, "is_error", False)

                                if "blocked" in str(result_content).lower():
                                    print(f"   [BLOCKED] {result_content}", flush=True)
                                elif is_error:
                                    error_str = str(result_content)[:500]
                                    print(f"   [Error] {error_str}", flush=True)
                                else:
                                    print("   [Done]", flush=True)
                break
            except Exception as stream_err:
                # If the error is an unknown message type (e.g. tool_progress), ignore and continue streaming
                err_str = str(stream_err)
                if "tool_progress" in err_str or "Unknown message type" in err_str:
                    print(f"   [Notice] Bypassing unrecognized SDK message event: {err_str}", flush=True)
                    continue
                raise stream_err

        print("\n" + "-" * 70 + "\n")
        return "continue", response_text

    except Exception as e:
        print(f"Error during agent session: {e}")
        return "error", str(e)


async def run_role_session(
    ws: Workspace, model: str, role: str, prompt: str, dep_sync: Optional[DependencySync] = None
) -> tuple[str, str]:
    """Fresh client with the role's guards, one session. All agents go through here."""
    client = create_client(ws.project_dir, model, role=role, dep_sync=dep_sync)
    async with client:
        return await run_agent_session(client, prompt, ws.project_dir)


def make_app(ws: Workspace, timeout: Optional[float] = None) -> AppServer:
    # The log agents can read with the Read tool.
    kwargs = {"timeout": timeout} if timeout else {}
    return AppServer(ws.project_dir, ws.project_dir / ".app.log",
                     ports=APP_PORTS, allow_reuse=REUSE_RUNNING_APP, **kwargs)


def make_dep_sync(ws: Workspace, app: Optional[AppServer]) -> DependencySync:
    """Installs package.json changes OUTSIDE the agent sandbox, then restarts the app (if there is one)."""
    async def restart() -> Optional[str]:
        if app is None:
            return None
        await app.stop()
        app.timeout = RESTART_TIMEOUT
        return await app.start()   
    return DependencySync(ws.project_dir, on_installed=restart)


async def install_deps(ws: Workspace) -> Optional[str]:
    print("[deps] installing dependencies (harness side)...", flush=True)
    error = await install_all(ws.project_dir)
    print(f"[deps] FAILED:\n{error}" if error else "[deps] ok", flush=True)
    return error


async def verify_foundation_runtime(ws: Workspace) -> bool:
    """The  Foundation agent cannot run init.sh in its sandbox, so the harness proves it works."""
    error = await install_deps(ws)
    if not error:
        app = make_app(ws)
        error = await app.start()
        await app.stop()
    if error:
        print(f"  [foundation validation] the project does not install/start:\n{error}")
        return False
    return True


# --------------------------------------------------------------------------- #
# Coder
# --------------------------------------------------------------------------- #

def assignment_block(
    group: dict,
    shared_contract: dict,
    scope_groups: list[dict],
    cycle: int,
    session: int,
    has_feedback: bool,
    app_status: str = "not managed",
) -> str:
    gid = group["group_id"]
    creates = sorted({p for g in scope_groups for p in g.get("creates", [])})
    may_modify = sorted({p for g in scope_groups for p in g.get("may_modify", [])})
    recall_note = ""
    if len(scope_groups) > 1:
        recall_note = (
            "Scope note: this group was recalled during the final check, so you may touch files from any "
            "group's scope. Keep changes minimal and only fix what the feedback describes.\n"
        )
    feedback_line = (
        f"YES - read workflow/{gid}/FEEDBACK.json before doing anything else"
        if has_feedback else "no"
    )
    return (
        "=== YOUR CURRENT ASSIGNMENT ===\n"
        f"Group ID: {gid}\n"
        f"Group Dir: workflow/{gid}\n"
        f"Instructions file: workflow/{gid}/INSTRUCTIONS.md\n"
        f"Creates (new files go here): {json.dumps(creates)}\n"
        f"May Modify (expected edits to earlier files): {json.dumps(may_modify)}\n"
        "Other existing files: you may make small, necessary edits. Never rewrite them."
        "Protected files: "
        "app_spec.md, success_criteria.md, init.sh, .gitignore, other groups' workflow/ files. "
        "Do not create .npmrc or other package-manager config. Dependencies: only edit package.json; the harness "
        "installs approved packages for you and restarts the app (you cannot install anything yourself).\n"
        f"{recall_note}"
        f"Pending feedback: {feedback_line}\n"
        f"App status: {app_status}\n"
        f"Round {cycle} of {MAX_CYCLES}, Coder session {session} of {MAX_CODER_SESSIONS}\n"
        f"Group summary: {group.get('instructions', '')}\n"
        f"Shared Contracts: {json.dumps(shared_contract)}\n"
    )


async def run_coder_round(
    ws: Workspace,
    model: str,
    group: dict,
    shared_contract: dict,
    scope_groups: list[dict],
    cycle: int,
    has_feedback: bool,
) -> bool:
    """Run Coder sessions (fresh context each) until the Coder writes READY. Returns True if it did."""
    gid = group["group_id"]
    ready = ws.group_dir(gid) / "READY"
    ready.unlink(missing_ok=True)
    base_prompt = get_coder_prompt()

    for session in range(1, MAX_CODER_SESSIONS + 1):
        app = make_app(ws, CODER_PRESTART_TIMEOUT)
        app_status = "not managed by the harness"
        if MANAGE_APP:
            error = await install_deps(ws) or await app.start()
            ports = ", ".join(str(p) for p in app.ports)
            if error:
                app_status = (f"NOT RUNNING - the harness could not start it (ports {ports}). Reason:\n{error}\n")
            else:
                app_status = (f"RUNNING on ports {ports}, started by the harness. Frontend changes hot-reload; "
                              "the backend should reload on file changes. Log: .app.log")
        block = assignment_block(group, shared_contract, scope_groups, cycle, session, has_feedback, app_status)
        try:
            await run_role_session(ws, model, "coder", f"{base_prompt}\n\n{block}",
                                   dep_sync=make_dep_sync(ws, app if MANAGE_APP else None))
        finally:
            if MANAGE_APP:
                await app.stop()
        ws.commit_all(f"{gid}: coder round {cycle} session {session}")
        if ready.exists():
            return True
        print(f"[{gid}] Coder has not signalled READY after session {session}/{MAX_CODER_SESSIONS}.")
    return False


# --------------------------------------------------------------------------- #
# Tester
# --------------------------------------------------------------------------- #

async def run_tester(
    ws: Workspace,
    model: str,
    label: str,
    assigned_ids: list[int],
    regression_ids: list[int],
) -> Optional[TesterOutcome]:
    """
    Independent verification of the code at HEAD. On success the verdicts are
    applied to feature_list.json and the outcome is returned. 
    Returns None if no trustworthy report could be obtained.
    """
    expected = list(assigned_ids) + [i for i in regression_ids if i not in assigned_ids]

    for attempt in range(1, MAX_TESTER_ATTEMPTS + 1):
        ws.commit_all(f"{label}: snapshot before test")
        commit = ws.head()
        ws.stage_tester_input(commit, assigned_ids, regression_ids)

        prompt = (
            f"{get_tester_prompt()}\n\n"
            "=== TEST ASSIGNMENT ===\n"
            f"Label: {label}\n"
            f"Commit under test: {commit}\n"
            f"Assigned tests: {len(assigned_ids)}  |  Regression tests: {len(regression_ids)}\n"
            "Input file: .tester/TESTS.json\n"
            "Output file: .tester/TEST_REPORT.json\n"
        )
        print(f"[Tester:{label}] attempt {attempt}/{MAX_TESTER_ATTEMPTS} at {commit[:8]} "
              f"({len(assigned_ids)} assigned, {len(regression_ids)} regression)")

        app = make_app(ws)
        if MANAGE_APP:
            error = await app.start()
            if error:
                print(f"[Tester:{label}] ENVIRONMENT PROBLEM: {error}")
                ws.clear_tester_dir()
                return TesterOutcome(commit, {}, blocked=error)
            print(f"[Tester:{label}] app is up ({'already running, reusing' if app.reused else 'started by harness'})")
        try:
            await run_role_session(ws, model, "tester", prompt)
        finally:
            if MANAGE_APP:
                await app.stop()

        problems = ws.unexpected_changes(commit)
        ws.revert_to(commit)
        if problems:
            print(f"[Tester:{label}] INVALID - Tester modified the repo: {problems[:5]}")
            continue

        outcome = ws.read_report(commit, expected)
        if outcome is None:
            print(f"[Tester:{label}] INVALID - {ws.report_error}")
            continue

        ws.archive_report(label)
        ws.clear_tester_dir()
        if outcome.blocked:
            print(f"[Tester:{label}] BLOCKED by the environment, not by the code: {outcome.blocked}")
            return outcome 
        ws.apply_outcome(outcome)
        print(f"[Tester:{label}] {len(outcome.passed())} passed, {len(outcome.failed())} failed")
        return outcome

    ws.clear_tester_dir()
    return None


def tester_feedback(ws: Workspace, outcome: TesterOutcome, assigned_ids: list[int]) -> dict:
    items = []
    for test_id in outcome.failed():
        r = outcome.results[test_id]
        items.append({
            "kind": "assigned" if test_id in assigned_ids
                    else "regression (worked before this group; your changes broke it)",
            "feature": ws.feature(test_id).get("description", ""),
            "problem": r["feedback"] or r["observed"] or "Tester reported a failure without details.",
        })
    return {"source": "tester", "failures": items}


# --------------------------------------------------------------------------- #
# Senior Coder (reviewer)
# --------------------------------------------------------------------------- #

async def run_review(
    ws: Workspace,
    model: str,
    group: dict,
    shared_contract: dict,
    scope_groups: list[dict],
    outcome: TesterOutcome,
    base_commit: str,
) -> Optional[dict]:
    gid = group["group_id"]
    review_file = ws.group_dir(gid) / "REVIEW.json"
    creates = sorted({p for g in scope_groups for p in g.get("creates", [])})
    may_modify = sorted({p for g in scope_groups for p in g.get("may_modify", [])})

    for attempt in range(1, MAX_REVIEW_ATTEMPTS + 1):
        review_file.unlink(missing_ok=True)
        prompt = (
            f"{get_senior_coder_prompt()}\n\n"
            "=== REVIEW DATA ===\n"
            f"Group ID: {gid}\n"
            f"Group Dir: workflow/{gid}\n"
            f"Review output file: workflow/{gid}/REVIEW.json\n"
            f"Creates: {json.dumps(creates)}\n"
            f"May Modify: {json.dumps(may_modify)}\n"
            f"Shared Contracts: {json.dumps(shared_contract)}\n"
            f"Group base commit: {base_commit}  (use `git diff {base_commit[:12]}..HEAD` to see the group's changes)\n"
            f"Commit under review: {outcome.commit}\n"
            f"Existing files from EARLIER work that this group edited (review these with extra care; "
            f"they can break other groups): "
            f"{json.dumps(ws.earlier_files_edited(ws.changed_files(base_commit), gid, scope_groups, base_commit))}\n"
            f"Independent Tester result at this commit: all {len(outcome.results)} checks passed "
            f"(assigned and regression). You do NOT need to re-run functional tests.\n"
            f"Coder's note for you: see workflow/{gid}/PROGRESS.md\n"
        )
        await run_role_session(ws, model, "reviewer", prompt)

        review = None
        try:
            review = json.loads(review_file.read_text())
        except (OSError, json.JSONDecodeError):
            pass

        problems = ws.unexpected_changes(outcome.commit, ignore=[f"workflow/{gid}/"])
        ws.revert_to(outcome.commit)
        if problems:
            print(f"[Review:{gid}] INVALID - reviewer modified the repo: {problems[:5]}")
            continue
        if not isinstance(review, dict) or review.get("status") not in ("APPROVED", "UNAPPROVED"):
            print(f"[Review:{gid}] INVALID - REVIEW.json missing or malformed.")
            continue

        review_file.parent.mkdir(parents=True, exist_ok=True)
        review_file.write_text(json.dumps(review, indent=2)) 
        return review
    return None


def review_feedback(review: dict) -> dict:
    issues = review.get("issues", {}) or {}
    return {
        "source": "senior_coder",
        "must_fix": issues.get("Must fix", []),
        "should_fix": issues.get("Should fix", []),
        "observations": issues.get("Observations", []),
    }


# --------------------------------------------------------------------------- #
# One group: Coder -> Tester -> Senior Coder
# --------------------------------------------------------------------------- #

async def run_group(
    ws: Workspace,
    model: str,
    group: dict,
    shared_contract: dict,
    scope_groups: Optional[list[dict]] = None,
    initial_feedback: Optional[dict] = None,
) -> dict:
    gid = group["group_id"]
    scope_groups = scope_groups or [group]
    test_ids = list(group["test_cases"])
    base_commit = ws.head()
    feedback = initial_feedback
    result = {"status": "unapproved", "cycles": 0, "last_feedback": None}
    violation_counts: dict[str, int] = {}

    print(f"\n[Group {gid}] {len(test_ids)} tests, creates={group.get('creates')}")

    if SCOPE_PRECHECK and len(scope_groups) == 1:
        errors, warnings = check_group_rights(ws.project_dir, ws.load_divide(), gid, ws.files_at("HEAD"),
                                              role_policy(ws.project_dir, "coder")[1])
        for w in warnings:
            print(f"  [rights check] WARNING {w}")
        if errors:
            result["status"] = "scope_blocked"
            result["blocker"] = "; ".join(errors)
            print(f"\n[Group {gid}] STOPPED BEFORE CODING: this group cannot succeed with its current rights:")
            print("\n".join(f"  - {e}" for e in errors))
            print(f"  Fix \"creates\" / \"may_modify\" in {ws.divide_file} (or the instructions in "
                  f"workflow/{gid}/INSTRUCTIONS.md) and re-run. No Coder session has been spent.")
            return result

    for cycle in range(1, MAX_CYCLES + 1):
        result["cycles"] = cycle
        ws.write_feedback(gid, feedback)

        # ---- Coder --------------------------------------------------------
        await run_coder_round(ws, model, group, shared_contract, scope_groups, cycle, feedback is not None)
        ws.commit_all(f"{gid}: coder round {cycle}")

        violations = ws.out_of_scope(ws.changed_files(base_commit), gid, scope_groups, base_commit)
        if violations:
            print(f"[Group {gid}] scope violation: {violations}")
            for v in violations:
                violation_counts[v] = violation_counts.get(v, 0) + 1
            repeated = sorted(v for v in violations if violation_counts[v] >= 2)
            if repeated:
                result["status"] = "scope_blocked"
                result["blocker"] = (f"The Coder keeps needing files outside this group's scope: {repeated}")
                print(f"\n[Group {gid}] STOPPED: {result['blocker']}.\n"
                      f"  If the change is legitimate, add the file(s) to this group's \"may_modify\" in\n"
                      f"  {ws.divide_file}\n"
                      f"  and re-run. The Coder's reasons, if it gave any, are under '## Scope request' in\n"
                      f"  workflow/{gid}/PROGRESS.md. Otherwise the problem is probably not in that file.")
                return result
            feedback = {
                "source": "orchestrator",
                "scope_violations": violations,
                "message": ("You changed files outside this group's Creates/May Modify. "
                            "Revert those changes (git checkout <file> or delete new files) and "
                            "achieve the same result inside your scope. If you are convinced the change is "
                            "required, do NOT make it: add a '## Scope request' section to PROGRESS.md naming "
                            "the file and why, and a human will decide."),
            }
            result["last_feedback"] = feedback
            continue

        dep_problems = validate_manifests(ws.project_dir)
        if dep_problems:
            print(f"[Group {gid}] dependency policy violation: {dep_problems}")
            feedback = {"source": "orchestrator", "dependency_problems": dep_problems,
                        "message": "package.json contains packages or specs that are not approved. Remove them."}
            result["last_feedback"] = feedback
            continue

        # ---- hand-over: later groups depend on files this group must deliver, at exactly those paths
        if SCOPE_PRECHECK and len(scope_groups) == 1:
            missing = missing_deliverables(ws.project_dir, ws.load_divide(), gid, ws.files_at("HEAD"))
            if missing:
                print(f"[Group {gid}] round {cycle}/{MAX_CYCLES}: files later groups depend on are missing: {missing}")
                feedback = {"source": "orchestrator", "missing_files": missing,
                            "message": ("Later groups are going to build on these files, but they do not exist. Create "
                                        "them at exactly these paths (do not rename or relocate them) and make them "
                                        "provide what your instructions and the Shared Contract describe.")}
                result["last_feedback"] = feedback
                continue

        if MANAGE_APP:
            install_error = await install_deps(ws)
            if install_error:
                feedback = {"source": "orchestrator", "message": "The harness could not install your dependencies. "
                            "Fix package.json (wrong package name or version?):\n" + install_error}
                result["last_feedback"] = feedback
                continue

        # ---- Tester -------------------------------------------------------
        regression_ids = ws.regression_ids(gid) if RUN_REGRESSION else []
        outcome = await run_tester(ws, model, gid, test_ids, regression_ids)
        if outcome is None:
            result["status"] = "tester_error"
            print(f"[Group {gid}] No trustworthy Tester report; stopping. Re-run to retry this group.")
            return result
        if outcome.blocked:
            result["status"] = "environment_blocked"
            result["blocker"] = outcome.blocked
            print(f"\n[Group {gid}] STOPPED: the Tester could not test because of the environment.\n"
                  f"  {outcome.blocked}\n"
                  "  Nothing is wrong with the code as far as anyone knows. Fix the environment and re-run.")
            return result
        if outcome.failed():
            feedback = tester_feedback(ws, outcome, test_ids)
            result["last_feedback"] = feedback
            print(f"[Group {gid}] round {cycle}/{MAX_CYCLES}: {len(outcome.failed())} test(s) failing")
            continue

        # ---- Senior Coder -------------------------------------------------
        review = await run_review(ws, model, group, shared_contract, scope_groups, outcome, base_commit)
        if review is None:
            result["status"] = "reviewer_error"
            print(f"[Group {gid}] No valid review; stopping. Re-run to retry this group.")
            return result

        if review["status"] == "APPROVED" and ws.head() == outcome.commit:
            ws.write_feedback(gid, None)
            (ws.group_dir(gid) / "READY").unlink(missing_ok=True)
            ws.commit_all(f"{gid}: approved")
            ws.tag(f"group/{gid}")
            result.update(status="approved", last_feedback=None, commit=ws.head())
            print(f"[Group {gid}] APPROVED after {cycle} round(s).")
            return result

        feedback = review_feedback(review)
        result["last_feedback"] = feedback
        print(f"[Group {gid}] round {cycle}/{MAX_CYCLES}: Senior Coder requested changes")

    print(f"[Group {gid}] not approved after {MAX_CYCLES} rounds.")
    return result


async def run_groups(ws: Workspace, model: str, groups: list[dict], shared_contract: dict) -> bool:
    """Run groups strictly in order. Stops at the first group that is not approved."""
    status = ws.load_status()
    for idx, group in enumerate(groups, 1):
        gid = group["group_id"]
        if status.get(gid, {}).get("status") == "approved":
            print(f"[Group {gid}] already approved, skipping ({idx}/{len(groups)})")
            continue
        print(f"\n{'=' * 70}\n  GROUP {idx}/{len(groups)}: {gid}\n{'=' * 70}")
        # Resuming after a failed run: start from the feedback that run ended with (run_group would otherwise
        # delete FEEDBACK.json in round 1 and spend a round rediscovering the same failures).
        status[gid] = await run_group(ws, model, group, shared_contract,
                                      initial_feedback=(status.get(gid) or {}).get("last_feedback"))
        ws.save_status(status)
        if status[gid]["status"] != "approved":
            print(f"Group {gid} ended as '{status[gid]['status']}'. Later groups build on it, so stopping.")
            return False
    return True


# --------------------------------------------------------------------------- #
# Final check
# --------------------------------------------------------------------------- #

def _group_of(test_id: int, groups: list[dict]) -> Optional[str]:
    for g in groups:
        if test_id in g.get("test_cases", []):
            return g["group_id"]
    return None


async def run_final_check(
    ws: Workspace,
    model: str,
    groups: list[dict],
    shared_contract: dict,
    group_status: dict,
) -> bool:
    """
    Verify the finished product without an agent. Each cycle:

      1. Harness checks (finalcheck.py): static rules, then install + build + boot + HTTP probes.
      2. A full independent Tester run over every test. (for no Tester version, run the correct finalcheck.py yourself)

    Failures are routed to the group that owns them and exactly those groups are recalled, in order, with the failures as feedback. 
    A finding that no group owns cannot be repaired by a Coder, so the run stops and a human decides.
    """
    all_ids = list(range(1, len(ws.load_features()) + 1))
    frozen = ws.private_dir / FROZEN_CRITERIA

    for cycle in range(1, MAX_FINAL_CHECK_CYCLES + 1):
        print(f"\n[Final check] cycle {cycle}/{MAX_FINAL_CHECK_CYCLES}")
        ws.commit_all("final check: snapshot")

        # ---- 1. harness checks ---------------------------------------------
        app = make_app(ws) if MANAGE_APP else None
        report = await run_harness_checks(ws, groups, app, frozen, manage=MANAGE_APP)
        print(f"[Final check] report saved to {save_report(ws, report)}")
        print_report(report)

        recall: dict[str, dict] = {}   # group id -> {"findings": [...], "failing_tests": [...]}
        errors = report.errors()
        if errors:
            owned, unowned = attribute_findings(errors, groups)
            if unowned:
                print("\n[Final check] STOPPED: these problems belong to no group, so no Coder can repair them.\n"
                      "  Fix them by hand (or adjust creates/may_modify in "
                      f"{ws.divide_file} if a group should own the file) and re-run:")
                for f in unowned:
                    print(f"  - ({f.check}) {f.message.splitlines()[0] if f.message else ''}")
                return False
            for gid, findings in owned.items():
                recall[gid] = {
                    "findings": [{"check": f.check, "problem": f.message, "files": f.paths} for f in findings],
                    "failing_tests": [],
                }
        else:
            # ---- 2. full independent test run -------------------------------
            outcome = await run_tester(ws, model, "final_check", all_ids, [])
            if outcome is None:
                print("[Final check] No trustworthy Tester report. Re-run to retry.")
                return False
            if outcome.blocked:
                print(f"[Final check] STOPPED: environment problem, not a code problem: {outcome.blocked}")
                return False

            if not outcome.failed():
                if len(ws.passing_ids()) != len(all_ids):
                    print("[Final check] STOPPED: every verdict is a pass but feature_list.json does not show "
                          f"{len(all_ids)} passing tests. Inspect {ws.features_file}.")
                    return False
                record_verified(ws, report, outcome.commit, len(all_ids))
                print(f"[Final check] VERIFIED: commit {outcome.commit[:8]} passed the harness checks and all "
                      f"{len(all_ids)} independent tests.")
                if report.warnings():
                    print(f"[Final check] {len(report.warnings())} warning(s) were reported above.")
                return True

            for test_id in outcome.failed():
                gid = _group_of(test_id, groups)
                if gid is None:
                    print(f"[Final check] STOPPED: test {test_id} belongs to no group in group_divide.json.")
                    return False
                r = outcome.results[test_id]
                recall.setdefault(gid, {"findings": [], "failing_tests": []})["failing_tests"].append({
                    "feature": ws.feature(test_id).get("description", ""),
                    "problem": r["feedback"] or r["observed"] or "Tester reported a failure without details.",
                })

        # ---- 3. recall the owners, in their original order -----------------
        print(f"[Final check] recalling groups: {sorted(recall)}")
        for group in groups:
            gid = group["group_id"]
            if gid not in recall:
                continue
            fb = {
                "source": "final_check",
                "message": "The finished product failed the final check. Fix only what is listed here.",
                **recall[gid],
            }
            group_status[gid] = await run_group(
                ws, model, group, shared_contract, scope_groups=groups, initial_feedback=fb
            )
            ws.save_status(group_status)
            if group_status[gid]["status"] != "approved":
                print(f"[Final check] recalled group {gid} ended as '{group_status[gid]['status']}'.")
                return False

    print(f"[Final check] not verified after {MAX_FINAL_CHECK_CYCLES} cycles.")
    return False


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

async def run_autonomous_agent(
    project_dir: Path,
    model: str,
    max_iterations: Optional[int] = None,
) -> None:
    """
    Run the autonomous agent loop.

    Args:
        project_dir: Directory for the project (the git repo)
        model: Claude model to use
        max_iterations: Maximum number of loop iterations (None for unlimited)
    """
    print("\n" + "=" * 70)
    print("  AUTONOMOUS CODING AGENT DEMO")
    print("=" * 70)
    print(f"\nProject directory: {project_dir}")
    print(f"Model: {model}")
    if max_iterations:
        print(f"Max iterations: {max_iterations}")
    else:
        print("Max iterations: Unlimited (will run until completion)")
    print()

    ws = Workspace(project_dir)
    ws.project_dir.mkdir(parents=True, exist_ok=True)
    ws.private_dir.mkdir(parents=True, exist_ok=True)
    print(f"Private state (tests/oracles/checkpoints): {ws.private_dir}")

    if PREFLIGHT:
        print("\nRunning preflight checks...")
        problem = run_preflight()
        if problem:
            print("\nPREFLIGHT FAILED - fix this first; no agent session has been spent:\n")
            print(problem)
            return

    if SCOPE_PRECHECK:
        roles = ("foundation", "oracle", "coder", "reviewer", "tester")
        clash = check_role_path_conflicts(ws.project_dir, {r: role_policy(ws.project_dir, r)[1] for r in roles})
        if clash:
            print("\nPROJECT PATH CONFLICTS WITH A ROLE'S PATH GUARD - no agent session has been spent:\n")
            print("\n".join(f"  - {c}" for c in clash))
            return

    phase = ws.current_phase()
    if phase == "FOUNDATION":
        print("Fresh start - will use foundation agent")
        print()
        copy_spec_to_project(ws.project_dir)
    else:
        print("Continuing existing project")
        print_progress_summary(ws.project_dir)

    iteration = 0
    retries = {"FOUNDATION": 0, "ORACLE": 0}
    retry_notes: dict[str, list[str]] = {"FOUNDATION": [], "ORACLE": []}   # why the last attempt was rejected

    while True:
        iteration += 1

        if max_iterations and iteration > max_iterations:
            print(f"\nReached max iterations ({max_iterations})")
            print("To continue, run the script again without --max-iterations")
            break

        print_session_header(iteration, phase)

        # ---- single-session phases -----------------------------------------
        if phase in ("FOUNDATION", "ORACLE"):
            if phase == "ORACLE":
                ws.ensure_ignored()         
                ws.oracle_dir.mkdir(exist_ok=True)
                prompt = get_oracle_prompt()
            else:
                prompt = get_foundation_prompt()

            if retry_notes[phase]:
                prompt = f"{prompt}\n\n{correction_block(phase, retry_notes[phase])}"

            status, _ = await run_role_session(
                ws, model, phase.lower(), prompt,
                dep_sync=make_dep_sync(ws, None) if phase == "FOUNDATION" else None,
            )

            problems: list[str] = []
            if status == "continue":
                problems = VALIDATORS[phase](ws)
                if not problems and phase == "FOUNDATION" and not await verify_foundation_runtime(ws):
                    problems = ["The project does not install or start. The harness output is above and the log is "
                                "in .app.log; fix the cause."]

            if status == "continue" and not problems:
                retry_notes[phase] = []
                (ws.project_dir / "preflight_report.md").unlink(missing_ok=True)
                if phase == "FOUNDATION":
                    ws.marker("foundation").write_text("done")
                    freeze_success_criteria(ws.project_dir, ws.private_dir / FROZEN_CRITERIA)
                    phase = "ORACLE"
                else:
                    ws.promote_oracle()      
                    ws.marker("oracle").write_text("done")
                    ws.commit_all("oracle: coder instructions")
                    ws.tag(ORACLE_TAG)    
                    phase = "CODER"
                print(f"\nAgent will auto-continue in {AUTO_CONTINUE_DELAY_SECONDS}s...")
                print_progress_summary(ws.project_dir)
                await asyncio.sleep(AUTO_CONTINUE_DELAY_SECONDS)
            else:
                retry_notes[phase] = problems
                if problems:
                    write_preflight_report(ws.project_dir, phase, problems)
                retries[phase] += 1
                if retries[phase] >= MAX_RETRIES:
                    print(f"Phase '{phase}' failed {MAX_RETRIES} times; stopping.")
                    if problems:
                        print("Last problems:\n" + "\n".join(f"  - {p}" for p in problems[:20]))
                    return
                print("\nSession encountered an error" if status != "continue" else
                      f"\nValidation found {len(problems)} problem(s)")
                print("Will retry with a fresh session" + (" (the problems are passed to the agent)..." if problems else "..."))
                await asyncio.sleep(AUTO_CONTINUE_DELAY_SECONDS)
            continue

        # ---- sequential coding ---------------------------------------------
        if phase == "CODER":
            ws.ensure_ignored()
            divide = ws.load_divide()
            groups = divide.get("groups", [])
            if not groups:
                print("Error: group_divide.json missing or empty in " + str(ws.private_dir))
                return
            shared_contract = divide.get("shared_contract", {})
            print(f"\nFound {len(groups)} groups (executed in this order): "
                  f"{[g['group_id'] for g in groups]}")

            if not await run_groups(ws, model, groups, shared_contract):
                print("Coding stopped before all groups were approved. Re-run to resume.")
                return
            ws.marker("coder").write_text("done")
            phase = "FINAL_CHECK"
            await asyncio.sleep(AUTO_CONTINUE_DELAY_SECONDS)
            continue

        # ---- final check ---------------------------------------------------
        divide = ws.load_divide()
        ok = await run_final_check(
            ws, model, divide.get("groups", []), divide.get("shared_contract", {}), ws.load_status()
        )
        if not ok:
            print("Final check did not pass. Fix the cause shown above and re-run to resume here.")
            return
        break

    # Final summary
    print("\n" + "=" * 70)
    print("  SESSION COMPLETE")
    print("=" * 70)
    print(f"\nProject directory: {ws.project_dir}")
    print_progress_summary(ws.project_dir)

    print("\n" + "-" * 70)
    print("  TO RUN THE GENERATED APPLICATION:")
    print("-" * 70)
    print(f"\n  cd {ws.project_dir}")
    print("  ./init.sh           # installs dependencies and starts both servers")
    print("\n  Then open http://localhost:5173 (API on http://localhost:3001)")
    print("-" * 70)

    print("\nDone!")
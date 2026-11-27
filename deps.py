"""
Dependency Install, Sync and Environment Checks
===============================================

Agents run inside the SDK sandbox: no registry access, and they can only edit
package.json. Everything that needs the network or a native build therefore runs
HERE, in the harness process, which is outside the sandbox.

Three entry points:

  install_all(project_dir)      Approve known native builds in package.json, then
                                `pnpm install` in every package dir (long timeout) and
                                make sure better-sqlite3's native binding loads.
                                Call it BEFORE every AppServer.start(), so the app's
                                short boot timeout never has to cover an install.

  DependencySync + hook         PostToolUse hook: when an agent edits package.json
                                mid-session, validate it against the allowlist, run
                                install_all, restart the app, and tell the agent.

  check_toolchain / check_chrome_launches   Cheap checks used by preflight.py.

Why the approval step exists: pnpm >= 10 refuses to run dependency build scripts unless
the package is approved, and newer releases turn the refusal into a hard error
(ERR_PNPM_IGNORED_BUILDS) that makes `pnpm install` exit non-zero. Where the approval
lives depends on the pnpm version (see ensure_build_approvals). Agents cannot fix that
reliably (an `.npmrc` tweak does not), so the harness writes the approval itself for the
small set of packages in NATIVE_BUILD_ALLOWED.
"""

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Awaitable, Callable, Optional

# --------------------------------------------------------------------------- #
# Policy: what agents may add. Keep this list in the harness, not in a prompt.
# --------------------------------------------------------------------------- #

APPROVED_EXACT = {
    # frontend
    "react", "react-dom", "vite", "@vitejs/plugin-react", "zustand", "axios",
    "lucide-react", "tailwindcss", "postcss", "autoprefixer", "dompurify",
    "@tailwindcss/vite", "@tailwindcss/postcss",
    # backend
    "express", "cors", "dotenv", "better-sqlite3", "nodemon",
    # tooling
    "eslint", "prettier",
}
APPROVED_PREFIXES = ("@tiptap/", "@dnd-kit/", "@types/")

# Packages whose install scripts (native builds) may run. Everything else stays blocked.
NATIVE_BUILD_ALLOWED = {"better-sqlite3", "esbuild"}

PACKAGE_DIRS = (".", "server")          # where package.json files live
INSTALL_TIMEOUT_SECONDS = 600
_NON_REGISTRY_SPEC = re.compile(r"^(git|git\+|github:|http|https:|file:|link:|workspace:)", re.I)


# --------------------------------------------------------------------------- #
# manifests
# --------------------------------------------------------------------------- #

def _is_approved(name: str) -> bool:
    return name in APPROVED_EXACT or name.startswith(APPROVED_PREFIXES)


def _read_manifest(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _declared(data: dict) -> dict:
    return {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}


def validate_manifests(project_dir: Path) -> list[str]:
    """Problems with the current package.json files (empty list == fine)."""
    problems: list[str] = []
    for rel in PACKAGE_DIRS:
        path = Path(project_dir) / rel / "package.json"
        if not path.exists():
            continue
        data = _read_manifest(path)
        if data is None:
            problems.append(f"{rel}/package.json is not a valid JSON object.")
            continue
        for name, spec in _declared(data).items():
            if not _is_approved(name):
                problems.append(f"{rel}/package.json: '{name}' is not on the approved package list.")
            if isinstance(spec, str) and _NON_REGISTRY_SPEC.match(spec):
                problems.append(f"{rel}/package.json: '{name}' uses a non-registry spec '{spec}'.")
        pnpm_cfg = data.get("pnpm") if isinstance(data.get("pnpm"), dict) else {}
        built = pnpm_cfg.get("onlyBuiltDependencies") or []
        extra = sorted(set(built) - NATIVE_BUILD_ALLOWED)
        if extra:
            problems.append(f"{rel}/package.json: onlyBuiltDependencies may only contain "
                            f"{sorted(NATIVE_BUILD_ALLOWED)}, found extra {extra}.")
    return problems


def manifest_fingerprint(project_dir: Path) -> str:
    h = hashlib.sha256()
    for rel in PACKAGE_DIRS:
        p = Path(project_dir) / rel / "package.json"
        h.update(p.read_bytes() if p.exists() else b"-")
    return h.hexdigest()


WORKSPACE_FILE = "pnpm-workspace.yaml"


def pnpm_major() -> Optional[int]:
    try:
        out = subprocess.run(["pnpm", "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
        return int(out.split(".")[0])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _render_workspace_yaml(packages: set[str]) -> str:
    lines = ["# Managed by the harness: dependency build scripts allowed to run during install.",
             "allowBuilds:"]
    lines += [f"  {name}: true" for name in sorted(packages)]
    return "\n".join(lines) + "\n"


def ensure_build_approvals(project_dir: Path) -> list[str]:
    """
    Approve the build scripts of the approved native packages that are in use
    (root: esbuild, a transitive dependency of vite; server: better-sqlite3).

    pnpm changed where this setting lives, so both forms are written as needed:
      * pnpm >= 11 ignores the package.json "pnpm" field and reads `allowBuilds` from
        pnpm-workspace.yaml. The harness owns that file and regenerates it from scratch, so an
        agent cannot use it to approve anything else.
      * pnpm <= 10 reads `pnpm.onlyBuiltDependencies` in package.json.
    Only writes when something differs. Returns the files it changed.
    """
    changed: list[str] = []
    major = pnpm_major()
    for rel in PACKAGE_DIRS:
        pkg_dir = Path(project_dir) / rel
        path = pkg_dir / "package.json"
        data = _read_manifest(path) if path.exists() else None
        if data is None:
            continue
        declared = _declared(data)
        needed = {n for n in NATIVE_BUILD_ALLOWED if n in declared}
        if "vite" in declared:
            needed.add("esbuild")
        if not needed:
            continue

        ws_file = pkg_dir / WORKSPACE_FILE
        content = _render_workspace_yaml(needed)
        if not ws_file.exists() or ws_file.read_text() != content:
            ws_file.write_text(content)
            changed.append(f"{rel}/{WORKSPACE_FILE}")

        if major is None or major < 11:
            pnpm_cfg = data.get("pnpm") if isinstance(data.get("pnpm"), dict) else {}
            current = list(pnpm_cfg.get("onlyBuiltDependencies") or [])
            if needed - set(current):
                pnpm_cfg["onlyBuiltDependencies"] = sorted(set(current) | needed)
                data["pnpm"] = pnpm_cfg
                path.write_text(json.dumps(data, indent=2) + "\n")
                changed.append(f"{rel}/package.json")
    return changed


# --------------------------------------------------------------------------- #
# running pnpm / node (async, outside the sandbox)
# --------------------------------------------------------------------------- #

async def _exec(cwd: Path, *argv: str, timeout: float = INSTALL_TIMEOUT_SECONDS) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        return 127, f"`{argv[0]}` not found on PATH"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, f"`{' '.join(argv)}` timed out after {timeout:.0f}s"
    text = out.decode(errors="replace")
    return proc.returncode or 0, "\n".join(text.splitlines()[-15:])


_SQLITE_PROBE = "new (require('better-sqlite3'))(':memory:').close()"


async def _ensure_sqlite_binding(server_dir: Path) -> Optional[str]:
    """If better-sqlite3 is installed but its native binding does not load, rebuild it once."""
    if not (server_dir / "node_modules" / "better-sqlite3").exists():
        return None
    code, _ = await _exec(server_dir, "node", "-e", _SQLITE_PROBE, timeout=60)
    if code == 0:
        return None
    code, tail = await _exec(server_dir, "pnpm", "rebuild", "better-sqlite3")
    if code == 0:
        code, tail = await _exec(server_dir, "node", "-e", _SQLITE_PROBE, timeout=60)
    if code != 0:
        return ("better-sqlite3 is installed but its native binding will not load "
                "(needs make, g++ and python3 if no prebuilt binary matches):\n" + tail)
    return None


async def install_all(project_dir: Path) -> Optional[str]:
    """Approve builds, install everything, verify the native binding. None == success."""
    project_dir = Path(project_dir)
    ensure_build_approvals(project_dir)
    for rel in PACKAGE_DIRS:
        cwd = project_dir / rel
        if not (cwd / "package.json").exists():
            continue
        # --no-frozen-lockfile: pnpm defaults to frozen installs when CI is set, which fails
        # as soon as an agent has edited package.json.
        code, tail = await _exec(cwd, "pnpm", "install", "--no-frozen-lockfile")
        if code != 0:
            return f"`pnpm install` failed in {rel}/ (exit {code}):\n{tail}"
    return await _ensure_sqlite_binding(project_dir / "server")


# --------------------------------------------------------------------------- #
# mid-session sync (PostToolUse hook)
# --------------------------------------------------------------------------- #

class DependencySync:
    def __init__(
        self,
        project_dir: Path,
        on_installed: Optional[Callable[[], Awaitable[Optional[str]]]] = None,
    ):
        self.project_dir = Path(project_dir)
        self.on_installed = on_installed       # e.g. restart the AppServer; returns an error string or None
        # Baseline = what the harness installed before the session. Only LATER edits trigger a sync.
        self._last = manifest_fingerprint(self.project_dir)
        self._lock = asyncio.Lock()

    async def sync(self, force: bool = False) -> Optional[str]:
        """None if nothing changed, otherwise a short message for the agent."""
        async with self._lock:
            fp = manifest_fingerprint(self.project_dir)
            if not force and fp == self._last:
                return None

            print("[deps] package.json changed during a session; checking and installing...", flush=True)
            problems = validate_manifests(self.project_dir)
            if problems:
                print("[deps] REJECTED:\n  - " + "\n  - ".join(problems), flush=True)
                # Do not record the fingerprint: keep reporting until it is fixed.
                return ("DEPENDENCY CHANGE REJECTED by the harness. Nothing was installed:\n- "
                        + "\n- ".join(problems)
                        + "\nRemove those entries. If the feature truly needs one, add a "
                          "`## Scope request` section to PROGRESS.md.")

            error = await install_all(self.project_dir)
            self._last = manifest_fingerprint(self.project_dir)   # install_all may have added approvals
            print(f"[deps] FAILED:\n{error}" if error else "[deps] ok (app restart follows)", flush=True)
            if error:
                return "Dependency install failed (the harness runs it; you cannot):\n" + error

            restart_error = await self.on_installed() if self.on_installed else None
            if restart_error:
                return ("Dependencies were installed, but the app did not come back up:\n"
                        + restart_error + "\nRead .app.log, fix the cause, and edit a file to retry.")
            return ("Dependencies were installed by the harness and the app was restarted. "
                    "Reload the page in the browser before continuing.")


def make_dependency_hook(sync: DependencySync):
    """PostToolUse hook: if package.json changed, validate + install outside the sandbox."""
    async def dependency_hook(input_data, tool_use_id=None, context=None):
        msg = await sync.sync()
        if not msg:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}
    return dependency_hook


# --------------------------------------------------------------------------- #
# environment checks (used by preflight.run_preflight)
# --------------------------------------------------------------------------- #

def check_toolchain() -> tuple[list[str], list[str]]:
    """Returns (blocking problems, warnings). Only a missing core tool blocks the run."""
    blocking, warnings = [], []
    for tool in ("node", "pnpm", "git", "npx"):
        if shutil.which(tool) is None:
            blocking.append(f"`{tool}` is not on PATH.")
    if shutil.which("pnpm"):
        out = subprocess.run(["pnpm", "--version"], capture_output=True, text=True).stdout.strip()
        try:
            if int(out.split(".")[0]) < 10:
                warnings.append(f"pnpm {out} runs every dependency's install scripts; pnpm >= 10 is recommended "
                                "so only onlyBuiltDependencies may build.")
        except ValueError:
            warnings.append(f"Could not parse pnpm version {out!r}.")
    for tool in ("make", "g++", "python3"):
        if shutil.which(tool) is None:
            warnings.append(f"`{tool}` not found: better-sqlite3 only needs it if no prebuilt binary matches "
                            "your platform. If the first install fails on better-sqlite3, install build-essential.")
    return blocking, warnings


def check_chrome_launches(chrome: Path) -> Optional[str]:
    """Actually start Chrome headless once. Stronger than the `ldd` check alone."""
    try:
        r = subprocess.run(
            [str(chrome), "--headless=new", "--no-sandbox", "--disable-gpu", "--dump-dom", "about:blank"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return f"Chrome failed to run: {e}"
    return None if r.returncode == 0 else f"Chrome exited {r.returncode}: {r.stderr.strip()[-400:]}"
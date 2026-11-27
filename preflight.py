"""
Preflight Checks
================

Harness checks that run BEFORE an AI agent round is spent.
Makes sure the environment is ready for the run, and that the spec 
fidelity is good enough to avoid wasted agent iterations.

"""

import json
import os
import re
import shutil
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from deps import APPROVED_EXACT, APPROVED_PREFIXES, check_chrome_launches, check_toolchain
from prompts import PROMPTS_DIR
from workspace import ALWAYS_ALLOWED, PROTECTED_PATHS, path_matches, read_json

# shared library -> apt package. Ubuntu 24.04+ renamed some to *t64, so both are given.
APT_PACKAGES = {
    "libasound.so.2": "libasound2t64 (or libasound2 on Ubuntu <= 22.04)",
    "libnss3.so": "libnss3",
    "libnspr4.so": "libnspr4",
    "libatk-1.0.so.0": "libatk1.0-0t64 (or libatk1.0-0)",
    "libatk-bridge-2.0.so.0": "libatk-bridge2.0-0t64 (or libatk-bridge2.0-0)",
    "libcups.so.2": "libcups2t64 (or libcups2)",
    "libdrm.so.2": "libdrm2",
    "libgbm.so.1": "libgbm1",
    "libxkbcommon.so.0": "libxkbcommon0",
    "libXcomposite.so.1": "libxcomposite1",
    "libXdamage.so.1": "libxdamage1",
    "libXfixes.so.3": "libxfixes3",
    "libXrandr.so.2": "libxrandr2",
    "libX11.so.6": "libx11-6",
    "libpango-1.0.so.0": "libpango-1.0-0",
    "libcairo.so.2": "libcairo2",
}


def find_puppeteer_chrome() -> Optional[Path]:
    """Locate the Chrome binary puppeteer downloaded, if any."""
    cache = Path(os.environ.get("PUPPETEER_CACHE_DIR", Path.home() / ".cache" / "puppeteer"))
    if not cache.exists():
        return None
    for pattern in ("chrome/*/chrome-linux*/chrome", "chrome-headless-shell/*/chrome-headless-shell-linux*/chrome-headless-shell"):
        found = sorted(cache.glob(pattern))
        if found:
            return found[-1]
    return None


def parse_missing_libs(ldd_output: str) -> list[str]:
    """Names of shared libraries `ldd` reports as 'not found'."""
    return sorted({m.group(1) for m in re.finditer(r"^\s*(\S+)\s+=>\s+not found", ldd_output, re.M)})


def check_browser_environment() -> Optional[str]:

    chrome = find_puppeteer_chrome()
    if chrome is None:
        return None
    try:
        out = subprocess.run(["ldd", str(chrome)], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    missing = parse_missing_libs(out)
    if not missing:
        return None

    lines = [f"Chrome ({chrome}) cannot start; it is missing shared libraries:"]
    for lib in missing:
        lines.append(f"  - {lib}  ->  {APT_PACKAGES.get(lib, 'find the package with: apt-file search ' + lib)}")
    lines += [
        "",
        "Install them (WSL/Ubuntu), then re-run:",
        "  sudo apt-get update && sudo apt-get install -y <packages above>",
        "Verify with:  ldd " + str(chrome) + " | grep 'not found'   (should print nothing)",
    ]
    return "\n".join(lines)


def check_init_script(project_dir: Path) -> list[str]:
    problems: list[str] = []
    project_dir = Path(project_dir)
    init = project_dir / "init.sh"
    text = init.read_text(errors="replace") if init.exists() else ""

    if re.search(r'\[\s+!\s+-d\s+"?(\./)?(server/)?node_modules', text):
        problems.append(
            "init.sh skips `pnpm install` when node_modules already exists. Agents can only add packages to "
            "package.json, so dependencies added later would never be installed. Install unconditionally.")
    if re.search(r"\b(setsid|nohup)\b", text):
        problems.append("init.sh uses setsid/nohup, so the harness cannot stop the servers it started.")
    
    # Corrected regex: safely checks if 'cd server' is guarded by a -d directory check
    if "cd server" in text:
        has_directory_check = bool(re.search(r'\[\s*-d\s+["\']?server["\']?\s*\]', text))
        if not has_directory_check:
            problems.append(
                "init.sh performs `cd server` without checking if the 'server' directory exists "
                "(e.g., `if [ -d \"server\" ]; then cd server ... fi`). Wrap directory navigation "
                "in conditional checks to prevent ERR_PNPM_NO_IMPORTER_MANIFEST_FOUND.")

    pkg = project_dir / "server" / "package.json"
    if pkg.exists():
        try:
            dev = json.loads(pkg.read_text()).get("scripts", {}).get("dev", "")
        except json.JSONDecodeError:
            dev = ""
            problems.append("server/package.json is not valid JSON.")
        else:
            if "--watch" not in dev and "nodemon" not in dev:
                problems.append(
                    f'server/package.json "dev" script is {dev!r}; it must auto-reload '
                    '(for example "node --watch index.js") so backend edits take effect.')
    return problems

def ensure_chrome() -> Optional[str]:
    if find_puppeteer_chrome() is not None:
        return None
    print("Chrome for puppeteer not found; downloading it (one time)...", flush=True)
    try:
        r = subprocess.run(["npx", "-y", "puppeteer", "browsers", "install", "chrome"],
                           capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError) as e:
        return f"Could not download Chrome: {e}. Run `npx -y puppeteer browsers install chrome` yourself."
    if r.returncode != 0 or find_puppeteer_chrome() is None:
        return ("Could not download Chrome:\n" + (r.stderr or r.stdout).strip()[-600:] +
                "\nRun `npx -y puppeteer browsers install chrome` yourself and re-run.")
    return None


def run_preflight() -> Optional[str]:
    blocking, warnings = check_toolchain()
    if blocking:
        return "Toolchain problems:\n  - " + "\n  - ".join(blocking)

    error = ensure_chrome()
    if error:
        warnings.append(error)

    problem = check_browser_environment()
    if problem:
        return problem

    chrome = find_puppeteer_chrome()
    if chrome is not None:
        launch_error = check_chrome_launches(chrome)
        if launch_error:
            warnings.append(f"Chrome is installed but a test launch failed: {launch_error}")

    for w in warnings:
        print(f"Preflight WARNING: {w}")
    print("Preflight OK" + (f" (with {len(warnings)} warning(s) above)" if warnings else
          ": toolchain, Chrome libraries and a headless Chrome launch all check out."))
    return None

# =========================================================================== #
# Spec fidelity: success_criteria.md / feature_list.json / INSTRUCTIONS.md
#                compared with app_spec.md
# =========================================================================== #
#
# The checks are deterministic. They judge only what can be judged mechanically:
#   * concrete facts  - ports, endpoints, colours, fonts, timings, field names, libraries, tech stack
#   * visibility      - a Tester may only verify what the Coder was told (spec, criteria, instructions)
#   * structure       - required sections, task format, observable oracles, no oracle text in instructions
#   * ownership       - a group's instructions and tests may not lean on a later group's work
# Whether a sentence means the same thing as the spec stays a job for the agents.
#
# Trust layers (each may only use facts from the layers above it):
#
#     app_spec.md  ->  success_criteria.md  ->  INSTRUCTIONS.md / group summary / contract  ->  tests
#
# Errors block the phase and are sent back to the agent that wrote the file. Warnings are printed only.
# If a check is wrong for your spec, add the lowercase token to FACT_ALLOWLIST (or extend the catalogs).

FACT_ALLOWLIST: frozenset = frozenset({
    "shared_contract", 
    "global_css_classes", 
    "task_groups",
})  

BASELINE_COLORS = {"ffffff", "000000"}    # "white", "black" and transparent are implicit in any design
BASELINE_FIELD = re.compile(r"^(?:puppeteer_\w+|node_modules|app_spec|success_criteria|feature_list|group_divide"
                            r"|snake_case|test_report|claude_progress)$")
NODE_BUILTINS = {"fs", "path", "http", "https", "crypto", "os", "url", "util", "events", "stream", "net",
                 "child_process", "assert", "buffer", "zlib", "readline", "process", "timers"}

# Well-known fonts. A font in this list that app_spec.md does not mention is an invented choice.
FONT_NAMES = (
    "Arial", "Helvetica Neue", "Helvetica", "Times New Roman", "Verdana", "Tahoma", "Trebuchet MS", "Garamond",
    "Palatino", "Lucida Grande", "Calibri", "Cambria", "Segoe UI", "Open Sans", "Lato", "Poppins", "Montserrat",
    "Nunito", "Source Sans Pro", "Merriweather", "Playfair Display", "Fira Code", "JetBrains Mono", "Roboto Mono",
    "Monaco", "Menlo", "Consolas", "Raleway", "Oswald", "Papyrus", "Brush Script MT",
    "Courier New", "Comic Sans MS", "Georgia", "Inter", "Roboto", "SF Pro", "system-ui",
)
# Technology that is not in a typical spec. Mentioned but absent from app_spec.md = a stack deviation.
STACK_TERMS = (
    r"Redux", r"MobX", r"Recoil", r"Jotai", r"React Router", r"react-router(?:-dom)?", r"Next\.js", r"Gatsby",
    r"Angular", r"Vue(?:\.js)?", r"Svelte", r"Bootstrap", r"Material[- ]UI", r"@mui/[\w-]+", r"Chakra UI",
    r"Ant Design", r"jQuery", r"styled-components", r"Framer Motion", r"framer-motion", r"react-spring",
    r"GSAP", r"animate\.css", r"react-beautiful-dnd", r"react-dnd", r"SortableJS", r"MongoDB", r"Mongoose",
    r"PostgreSQL", r"MySQL", r"Prisma", r"Sequelize", r"Knex", r"TypeORM", r"GraphQL", r"Apollo",
    r"Socket\.io", r"Firebase", r"Supabase", r"[Ll]odash", r"Moment\.js", r"dayjs", r"date-fns",
    r"React Query", r"@tanstack/react-query", r"Formik", r"React Hook Form", r"Zod", r"SweetAlert2?",
    r"react-toastify", r"react-hot-toast", r"Draft\.js", r"CKEditor", r"TinyMCE", r"sanitize-html", r"jsdom",
    r"body-parser", r"jsonwebtoken", r"Webpack", r"Create React App", r"Fastify", r"NestJS",
    r"Jest", r"Vitest", r"Playwright", r"Cypress", r"Storybook",
)
# Features agents like to add to a to-do app. Hits are only WARNINGS, and only when the
# spec never uses the word itself.
CREEP_TERMS = (
    r"due[- ]dates?\b", r"deadlines?\b", r"priorit(?:y|ies|i[sz]e)\b", r"reminders?\b", r"notifications?\b",
    r"toasts?\b", r"snackbars?\b", r"sub-?tasks?\b", r"\bundo\b", r"\bredo\b", r"keyboard shortcuts?\b",
    r"search (?:bar|box|field|input|tasks?)\b", r"filter(?:ing)? (?:by|tasks?|bar|dropdown|tabs?)\b",
    r"sort(?:ing)? by (?!position)", r"export (?:to|as)\b", r"import (?:from file|tasks)\b",
    r"log[- ]?in\b", r"sign[- ]?(?:in|up)\b", r"authenticat\w+", r"user accounts?\b", r"passwords?\b", r"oauth\b",
    r"calendar\b", r"recurring\b", r"repeat(?:ing)? tasks?\b", r"attachments?\b", r"pagination\b",
    r"infinite scroll", r"\boffline\b", r"service workers?\b", r"\bpwa\b", r"i18n\b", r"locali[sz]ation\b",
    r"web ?sockets?\b", r"real-?time\b", r"archiv\w+", r"favou?rites?\b", r"bookmarks?\b", r"assignee\b",
    r"collaborat\w+", r"analytics\b", r"confetti\b", r"sound effects?\b",
)
_STACK_RES = {p: re.compile(rf"(?<![\w-])(?:{p})(?![\w-])") for p in STACK_TERMS}
_CREEP_RES = {p: re.compile(p, re.I) for p in CREEP_TERMS}
_FONT_RE = re.compile(r"(?<![\w-])(" + "|".join(re.escape(f) for f in sorted(FONT_NAMES, key=len, reverse=True))
                      + r")(?![\w-])")

# Lines containing these are instructions NOT to do something; mentioning the thing there is fine.
_NEGATION = re.compile(r"\b(?:do not|don't|never|must not|should not|shouldn't|without|avoid|instead of|"
                       r"rather than|not use|no additional|no extra|no other)\b", re.I)

# --------------------------------------------------------------------------- #
# Fact extraction (the same code reads the spec and the artifacts, so they compare like with like)
# --------------------------------------------------------------------------- #

_PORT_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\]):(\d{2,5})\b")
_PORT_WORD = re.compile(r"\bports?\b([^.\n]{0,40})", re.I)
_ROUTE = re.compile(r"(?:\b(GET|POST|PUT|PATCH|DELETE)[\s`]+)?(?<!/)(/api/[\w\-./:{}<>*]*[\w}>*])")
_PARAM_SEG = re.compile(r":\w+|\{\w+\}|<\w+>|\*|\d+|[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}")
_HEX = re.compile(r"#([0-9a-fA-F]{6})\b")
_RGB = re.compile(r"\brgba?\(\s*(\d{1,3})[\s,]+(\d{1,3})[\s,]+(\d{1,3})")
_DUR = re.compile(r"(?<![\w.#:])(\d+(?:\.\d+)?)(?:\s*(?:-|–|—|to)\s*(\d+(?:\.\d+)?))?([ -]?)"
                  r"(ms|milliseconds?|seconds?|secs?|s)\b", re.I)
_FIELD = re.compile(r"(?<![\w/.\-])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?![\w\-]|\.(?:md|json|jsx?|tsx?|py|txt|css|html"
                    r"|ya?ml|sh|db|sqlite3?|lock)\b)")
_PKG_CMD = re.compile(r"\b(?:pnpm|npm|yarn)\s+(?:add|install|i)\b([^\n`;&|]*)")
_PKG_IMPORT = re.compile(r"""(?:\bfrom\s+|\brequire\(\s*)['"]([^'"\s]+)['"]""")


def _norm_route(method: Optional[str], path: str, literals: Optional[set]) -> str:
    out = ["api"]
    for seg in [s for s in path.split("/") if s][1:]:
        if _PARAM_SEG.fullmatch(seg) or (literals is not None and seg not in literals):
            out.append(":id")
        else:
            out.append(seg)
    norm = "/" + "/".join(out)
    return f"{method} {norm}" if method else norm


def _pkg_root(spec: str) -> Optional[str]:
    if spec.startswith((".", "/", "~", "#", "@/", "node:")):
        return None
    parts = spec.split("/")
    root = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
    root = re.sub(r"(?<=.)@[^/]*$", "", root)            # name@1.2.3 -> name
    return None if root in NODE_BUILTINS or not root else root


def _line_facts(line: str, literals: Optional[set] = None, skip_negated: bool = False) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for m in _PORT_HOST.finditer(line):
        out.append(("port", m.group(1), m.group(1)))
    for m in _PORT_WORD.finditer(line):
        out += [("port", n, n) for n in re.findall(r"\b\d{4,5}\b", m.group(1))]
    for m in _ROUTE.finditer(line):
        out.append(("route", _norm_route(m.group(1), m.group(2), literals),
                    (m.group(1) + " " if m.group(1) else "") + m.group(2)))
    for m in _HEX.finditer(line):
        out.append(("color", m.group(1).lower(), "#" + m.group(1).upper()))
    for m in _RGB.finditer(line):
        rgb = tuple(int(x) for x in m.groups())
        if max(rgb) <= 255:
            out.append(("color", "%02x%02x%02x" % rgb, m.group(0) + ")"))
    for m in _FONT_RE.finditer(line):
        out.append(("font", m.group(1).lower(), m.group(1)))
    for m in _DUR.finditer(line):
        lo, hi, sep, unit = float(m.group(1)), m.group(2), m.group(3), m.group(4).lower()
        if unit == "s" and sep:                           # "5 s" is too ambiguous; "5s" is a duration
            continue
        scale = 1 if unit.startswith("m") else 1000
        hi = float(hi) if hi else lo
        out.append(("duration", f"{lo * scale:g}:{hi * scale:g}", m.group(0).strip()))
    for m in _FIELD.finditer(line):
        if not BASELINE_FIELD.match(m.group(1)):
            out.append(("field", m.group(1), m.group(1)))
    if skip_negated and _NEGATION.search(line):
        return out
    for m in _PKG_CMD.finditer(line):
        for tok in m.group(1).split():
            root = None if tok.startswith("-") or "=" in tok else _pkg_root(tok)
            if root:
                out.append(("package", root, root))
    for m in _PKG_IMPORT.finditer(line):
        root = _pkg_root(m.group(1))
        if root:
            out.append(("package", root, root))
    for pat, rx in _STACK_RES.items():
        for m in rx.finditer(line):
            out.append(("stack", pat, m.group(0)))
    for pat, rx in _CREEP_RES.items():
        for m in rx.finditer(line):
            out.append(("creep", pat, m.group(0).strip()))
    return out


@dataclass
class FactSet:
    """Everything an artifact has declared, by kind. Built from the spec and from success_criteria.md."""
    keys: dict = field(default_factory=lambda: defaultdict(set))
    paths: set = field(default_factory=set)       
    ranges: list = field(default_factory=list)  

    def add(self, kind: str, key: str) -> None:
        if kind == "route":
            self.paths.add(key.split()[-1])
        if kind == "duration":
            self.ranges.append(tuple(float(x) for x in key.split(":")))
        self.keys[kind].add(key)

    @classmethod
    def from_text(cls, text: str, literals: Optional[set] = None) -> "FactSet":
        fs = cls()
        for line in text.splitlines():
            for kind, key, _ in _line_facts(line, literals):
                fs.add(kind, key)
        return fs

    def allows(self, kind: str, key: str) -> bool:
        if kind == "route":                          
            return key in self.keys["route"] if " " in key else key in self.paths
        if kind == "duration":
            lo, hi = (float(x) for x in key.split(":"))
            return any(a <= lo and hi <= b for a, b in self.ranges)
        return key in self.keys[kind]

    def literals(self) -> set:
        return {s for p in self.paths for s in p.split("/") if s and s != ":id"}


# What each kind of fact is held to.  allowed-source: facts from the spec only, or spec + success_criteria.md
# Severities: E = error, W = warning; per document kind.
#   criteria      success_criteria.md itself (values the spec leaves open may be pinned -> warning)
#   instructions  INSTRUCTIONS.md, group summary, shared contract (read by the Coder)
#   tests         feature_list.json descriptions, steps and oracles (read by the Tester)
_RULES = {
    #             allowed from    criteria  instructions  tests
    "port":     ("spec",          "E",      "E",          "E"),
    "route":    ("spec",          "E",      "E",          "E"),
    "font":     ("spec",          "E",      "E",          "E"),
    "field":    ("spec",          "E",      "E",          "E"),
    "stack":    ("spec",          "E",      "E",          "E"),
    "package":  ("approved",      "E",      "E",          "E"),
    "color":    ("spec+criteria", "W",      "E",          "E"),
    "duration": ("spec+criteria", "W",      "E",          "W"),
    "creep":    ("spec",          "W",      "W",          "W"),
}
_DOC_COL = {"criteria": 1, "instructions": 2, "tests": 3}


def _fact_message(kind: str, display: str, spec: FactSet, doc: str) -> str:
    also = "" if doc == "criteria" else " or success_criteria.md"
    return {
        "port": f"port {display} is not in app_spec.md (spec ports: {sorted(spec.keys['port'], key=int)})",
        "route": f"endpoint '{display}' is not defined in app_spec.md; use only the endpoints listed there",
        "font": f"font '{display}' is not one of the fonts app_spec.md names",
        "field": f"identifier '{display}' appears nowhere in app_spec.md (invented column / field / name?)",
        "stack": f"'{display}' is not part of the tech stack in app_spec.md",
        "package": f"package '{display}' is not on the approved list in deps.py; build it with the approved stack",
        "color": f"colour {display} is not defined in app_spec.md{also}"
                 + (" (pinning a value the spec leaves open is allowed, but it must not contradict the spec)"
                    if doc == "criteria" else ""),
        "duration": f"timing '{display}' does not match any timing in app_spec.md{also}",
        "creep": f"'{display}' looks like a feature that app_spec.md never mentions",
    }[kind]


@dataclass
class SpecReport:
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def add(self, severity: str, message: str) -> None:
        (self.errors if severity == "E" else self.warnings).append(message)


def _where(locs: set, limit: int = 6) -> str:
    items = sorted(locs, key=lambda s: (len(s), s))
    return " [" + ", ".join(items[:limit]) + (f", +{len(items) - limit} more" if len(items) > limit else "") + "]"


def _check_facts(units: list, spec: FactSet, criteria: FactSet, report: SpecReport) -> None:
    found: dict = {}
    literals = spec.literals() or None
    for doc, label, loc, text in units:
        for line in text.splitlines():
            for kind, key, display in _line_facts(line, literals, skip_negated=True):
                entry = found.setdefault((label, doc, kind, key), [display, set()])
                entry[1].add(loc)
    for (label, doc, kind, key), (display, locs) in sorted(found.items()):
        source, *sev = _RULES[kind]
        if kind == "package":
            ok = key in APPROVED_EXACT or key.startswith(APPROVED_PREFIXES)
        else:
            ok = spec.allows(kind, key) or (source == "spec+criteria" and doc != "criteria"
                                            and criteria.allows(kind, key))
        if kind == "color" and key in BASELINE_COLORS:
            ok = True
        if ok or key in FACT_ALLOWLIST or display.lower() in FACT_ALLOWLIST:
            continue
        where = "" if locs == {label} else _where(locs)
        report.add(sev[_DOC_COL[doc] - 1], f"{label}: {_fact_message(kind, display, spec, doc)}{where}")


# --------------------------------------------------------------------------- #
# Structure: success_criteria.md
# --------------------------------------------------------------------------- #

CRITERIA_SECTIONS = ("functionality", "user experience", "technical quality", "design polish")
MIN_CRITERIA_BULLETS = 10
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+\S")


def _criteria_structure(text: str, report: SpecReport) -> None:
    sections: dict = {}
    current = None
    for line in text.splitlines():
        head = re.match(r"^#{1,6}\s*(.+?)\s*:?\s*$", line)
        if head:
            current = head.group(1).lower().strip(" *_")
            sections.setdefault(current, [])
        elif current is not None and _BULLET.match(line):
            sections[current].append(line)
    for want in CRITERIA_SECTIONS:
        bullets = next((b for name, b in sections.items() if want in name), None)
        if bullets is None:
            report.add("E", f"success_criteria.md: missing the '{want.title()}' section (a ### heading).")
        elif len(bullets) < MIN_CRITERIA_BULLETS:
            report.add("E", f"success_criteria.md: '{want.title()}' has {len(bullets)} bullet(s) on their own "
                            f"lines; at least {MIN_CRITERIA_BULLETS} are required.")
    glued = [l.strip()[:60] for b in sections.values() for l in b if re.search(r"[.!?)]\s+[-*•]\s+[A-Z]", l)]
    if glued:
        report.add("E", f"success_criteria.md: bullets run together on one line (put each on its own line): "
                        f"{glued[:3]}")


# --------------------------------------------------------------------------- #
# Structure: feature_list.json
# --------------------------------------------------------------------------- #

_REPO_EVIDENCE = re.compile(r"\.gitignore|\bgit\s+(?:log|ls-files|status|check-ignore|diff)\b|\bpackage\.json\b|"
                            r"\bsource (?:code|files?)\b|\bin the code\b|\bcodebase\b|\bnode_modules\b", re.I)
_DB_EVIDENCE = re.compile(r"\bsqlite3?\b|\bSELECT\s|\bINSERT\s+INTO\b|\bdatabase (?:file|rows?|records?|tables?)\b"
                          r"|\bdb\.js\b|\bbetter-sqlite3\b", re.I)


def _test_text(f: dict) -> str:
    return "\n".join([str(f.get("description", "")), *map(str, f.get("steps") or []), str(f.get("oracle", ""))])


def _check_tests(features: list, report: SpecReport) -> None:
    categories, long_tests = set(), 0
    for n, f in enumerate(features, 1):
        if not isinstance(f, dict):
            continue                                    
        if f.get("category") not in ("functional", "style"):
            report.add("E", f"feature_list.json: test #{n} has category {f.get('category')!r}; "
                            "it must be 'functional' or 'style'.")
        categories.add(f.get("category"))
        steps, oracle = f.get("steps"), f.get("oracle")
        if not (isinstance(steps, list) and len(steps) >= 2 and all(isinstance(s, str) and s.strip() for s in steps)):
            report.add("E", f"feature_list.json: test #{n} needs a list of at least 2 non-empty step strings.")
        else:
            long_tests += len(steps) >= 10
        if not (isinstance(oracle, str) and len(oracle.strip()) >= 30):
            report.add("E", f"feature_list.json: test #{n} needs a specific, checkable oracle (>= 30 characters).")
            continue
        if _REPO_EVIDENCE.search(oracle):
            report.add("E", f"feature_list.json: test #{n}'s oracle depends on repository or source files "
                            "(.gitignore, package.json, git, code). The Tester may only use runtime evidence "
                            "(UI, DOM/computed style, API responses); rewrite it as something observable in "
                            "the running app, or drop the test.")
        elif _DB_EVIDENCE.search(oracle) and not re.search(r"\bGET\s+/api/", oracle):
            report.add("E", f"feature_list.json: test #{n}'s oracle needs direct database access. Express it "
                            "through a GET endpoint that exposes the value, or through the UI.")
    if long_tests < 10:
        report.add("E", f"feature_list.json: only {long_tests} test(s) have 10+ steps; at least 10 are required.")
    if not {"functional", "style"} <= categories:
        report.add("E", "feature_list.json: both 'functional' and 'style' tests are required.")


# --------------------------------------------------------------------------- #
# Structure + ownership: INSTRUCTIONS.md
# --------------------------------------------------------------------------- #

_TASK_HEAD = re.compile(r"(?m)^##\s+TASK\s+(\d+)\b.*$")
_LEAK_WORDS = re.compile(r"\btests?(?:\s+cases?)?\s*#?\s*\d+\b|\boracles?\b|\bfeature_list\b|\bgroup_divide\b"
                         r"|\bTESTS\.json\b", re.I)


def _check_instruction_format(gid: str, text: str, report: SpecReport) -> None:
    label = f"workflow/{gid}/INSTRUCTIONS.md"
    parts = _TASK_HEAD.split(text)
    numbers = [int(n) for n in parts[1::2]]
    if not numbers:
        report.add("E", f"{label}: no '## TASK n' sections found.")
        return
    if numbers != list(range(1, len(numbers) + 1)):
        report.add("E", f"{label}: task headings must be numbered 1..{len(numbers)} in order, found {numbers}.")
    for n, body in zip(numbers, parts[2::2]):
        for lab in ("Feature name", "Implementation steps"):
            if not re.search(rf"(?i){lab}\s*:", body):
                report.add("E", f"{label}: TASK {n} has no '{lab}:' line.")
        final = re.search(r"(?is)final check\s*:\s*(.*)", body)
        if not final or len(final.group(1).strip()) < 20:
            report.add("E", f"{label}: TASK {n} needs a 'Final check:' that describes the behaviour to deliver.")
    if _LEAK_WORDS.search(text):
        report.add("E", f"{label}: refers to test numbers, oracles or test files. The Coder must not know the "
                        "tests exist; describe behaviour only.")


# --------------------------------------------------------------------------- #
# File rights: can every group actually do what its instructions ask of it?
# --------------------------------------------------------------------------- #
#
# The harness's rights model (workspace.out_of_scope, client.role_policy):
#   * a NEW file is allowed only if the group's own `creates` covers it;
#   * an EXISTING file may be edited, except protected ones unless listed in `may_modify`;
#   * the Coder's tools are confined to the project folder, and a path containing a hidden word
#     (feature_list, group_divide, .oracle, ...) is refused outright.
# Breaking any of these is only discovered after a whole Coder round and ends in `scope_blocked`.

_OUTSIDE = re.compile(r"(?<![\w:/.])(?:~|\.\.)/[\w./\-]*[\w/]|(?<![\w:/.])/(?:home|usr|etc|var|tmp|mnt|opt|Users)/[\w./\-]*[\w/]")
_ROOT_FILE = re.compile(r"(?<![\w/.\-])(\.env(?:\.\w+)?|\.npmrc|\.gitignore|init\.sh|app_spec\.md|success_criteria\.md"
                        r"|index\.html|[\w\-]+\.config\.[cm]?[jt]s)(?![\w/\-])")
_GLOB = re.compile(r"[*?\[]")
_SENTENCE_END = re.compile(r"\.\s|;")            
_VERB = re.compile(r"\b(create|creates|creating|generate|scaffold|new (?:file|module|component)|put|place|add|"
                   r"edit|modify|change|update|rewrite|replace|append|overwrite|delete|remove|register|mount|wire|"
                   r"include|extend|import|call|use|read|open|render|reuse|export)\b", re.I)
_CREATING = {"create", "creates", "creating", "generate", "scaffold"}
_EDITING = {"edit", "modify", "change", "update", "rewrite", "replace", "append", "overwrite", "delete", "remove",
            "register", "mount", "wire", "include", "extend"}
_READ_CUE = re.compile(r"\b(?:per|see|from|according to|matching|following|consult|check|"
                       r"(?:defined|described|specified|listed|stated|named) in)\s*[`'\"(]?$", re.I)
_TO_WORD = re.compile(r"\b(?:to|in|into|inside|within|from)\s*[`'\"(]?$", re.I)


def _covers(path: str, pattern: str) -> bool:
    return path_matches(path, pattern) or path_matches(path + "/", pattern)


def _exists(path: str, tree: set) -> bool:
    return path in tree or any(t.startswith(path.rstrip("/") + "/") for t in tree)


def _intent(window: str) -> tuple[bool, bool]:
    window = _SENTENCE_END.split(window)[-1]
    if _READ_CUE.search(window):
        return False, False
    verbs = list(_VERB.finditer(window))
    if not verbs:
        return False, False
    verb = verbs[-1].group(1).lower()
    rest = window[verbs[-1].end():]
    if verb in _CREATING or verb.startswith("new "):
        return True, True
    if verb in ("put", "place"):
        made = bool(re.search(r"\b(?:in|into|under)\s*[`'\"(]?$", rest, re.I))
        return made, made
    if verb == "add":
        made = not _TO_WORD.search(rest)                  
        return made, True
    return False, verb in _EDITING


def _path_roots(groups: list, tree: set) -> set:
    roots = {p.split("/")[0] for g in groups for p in [*g.get("creates", []), *g.get("may_modify", [])] if "/" in p}
    return roots | {t.split("/")[0] for t in tree if "/" in t}


def _paths_in(line: str, roots: set, tree: set) -> list[tuple[str, int]]:
    found = []
    if roots:
        rx = re.compile(r"(?<![\w/.\-])((?:" + "|".join(map(re.escape, sorted(roots))) + r")/[\w.\-/]*[\w/])")
        found += [(m.group(1), m.start(1)) for m in rx.finditer(line)]
    found += [(m.group(1), m.start(1)) for m in _ROOT_FILE.finditer(line)]
    for name in {t for t in tree if "/" not in t}:
        found += [(name, m.start()) for m in re.finditer(rf"(?<![\w/.\-]){re.escape(name)}(?![\w/\-])", line)]
    return found


def _blocked_word(path: str, forbidden: list) -> Optional[str]:
    low = path.lower()
    return next((w for w in forbidden if w and w in low), None)


def _group_rights(groups: list, i: int, text: str, tree: set, plan: bool, forbidden: list) -> list[tuple[str, str]]:
    g, out = groups[i], []
    gid = g.get("group_id", "")
    label = f"workflow/{gid}/INSTRUCTIONS.md"
    own = [*g.get("creates", []), *g.get("may_modify", []), *ALWAYS_ALLOWED, f"workflow/{gid}/"]
    earlier = [(h.get("group_id", ""), list(h.get("creates", []))) for h in groups[:i]]
    later = [(h.get("group_id", ""), list(h.get("creates", []))) for h in groups[i + 1:]]
    fix = f"Add it to {gid}'s \"creates\" in group_divide.json, or take it out of the instructions."

    for entry in [*g.get("creates", []), *g.get("may_modify", [])]:
        word = _blocked_word(entry, forbidden)
        if word:
            out.append(("E", f"{gid}: '{entry}' (group_divide.json) contains '{word}', a word the Coder's path guard "
                             "refuses to touch. Rename the file or folder."))
    for entry in g.get("creates", []):
        twin = next((og for og, cs in earlier if entry in cs), None)
        if twin:
            out.append(("W", f"{gid}: creates '{entry}', which group {twin} already creates. One owner per file: "
                             "list it under may_modify here instead."))
        for m in g.get("may_modify", []):
            if m.endswith("/") or _GLOB.search(m):
                continue
            planned = plan and any(_covers(m, c) for _, cs in earlier for c in cs)
            if not (_exists(m, tree) or planned):       
                who = next((og for og, cs in earlier if any(_covers(m, c) for c in cs)), None)
                out.append(("W", f"{gid}: may_modify lists '{m}', which does not exist"
                                 + (f" although group {who} was to create it." if who else
                                    " and no earlier group creates it; is the name right, or should it be in creates?")))
            if any(path_matches(m, prot) for prot in PROTECTED_PATHS) and not m.startswith(f"workflow/{gid}/"):
                out.append(("W", f"{gid}: may_modify lists the protected file '{m}'. It is allowed only because a human "
                                 "put it there; make sure that is intended."))

    roots = _path_roots(groups, tree)
    for line in text.splitlines():
        if _NEGATION.search(line):
            continue
        for m in _OUTSIDE.finditer(line):
            out.append(("E", f"{label}: names '{m.group(0)}', which is outside the project folder. The Coder's "
                             "tools cannot reach it; bring the content into the repository or drop the reference."))
        for path, start in dict.fromkeys(_paths_in(line, roots, tree)):
            create, write = _intent(line[max(0, start - 60):start])
            if any(_covers(path, pat) for pat in own) or (path.endswith("/") and any(q.startswith(path) for q in own)):
                continue
            word = _blocked_word(path, forbidden)
            if word:
                out.append(("E", f"{label}: names '{path}', which contains '{word}'; the Coder's path guard refuses "
                                 "every access to such paths. Use a different name."))
            elif write and any(path_matches(path, prot) for prot in PROTECTED_PATHS):
                out.append(("E", f"{label}: asks the Coder to change '{path}', which is protected (app_spec.md, "
                                 "success_criteria.md, init.sh, .gitignore, other groups' workflow files). The harness "
                                 "reverts such edits; drop the request."))
            elif tree and _exists(path, tree):
                continue                                
            elif (owner := next((og for og, cs in earlier if path in cs), None)):
                if not plan:
                    out.append(("E", f"{label}: relies on '{path}', which group {owner} was to create but which is not "
                                     f"in the repository. Group {owner} has to deliver it first."))
            elif (owner := next((og for og, cs in earlier if any(_covers(path, c) for c in cs)), None)):
                if create and tree:
                    out.append(("E", f"{label}: asks for a NEW file '{path}' inside group {owner}'s folder, but only "
                                     f"{gid}'s own \"creates\" allows new files. {fix}"))
                elif not plan:
                    out.append(("W", f"{label}: names '{path}' (group {owner}'s folder), which does not exist yet."))
            elif (owner := next((og for og, cs in later if any(_covers(path, c) for c in cs)), None)):
                out.append(("E", f"{label}: names '{path}', which belongs to the later group {owner}. "
                                 "Remove it or move the work there."))
            elif create:
                out.append(("E", f"{label}: asks the Coder to create '{path}', which no group's \"creates\" covers and "
                                 f"which does not exist. The scope check would reject it. {fix}"))
            else:
                out.append(("W", f"{label}: names '{path}', which is in no group's creates / may_modify and does "
                                 "not exist."))
    return out


def _tracked_files(project_dir: Path) -> set:
    try:
        r = subprocess.run(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD"], cwd=project_dir,
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return set()
    return {p for p in r.stdout.split("\0") if p} if r.returncode == 0 else set()


def check_group_rights(project_dir: Path, divide: dict, gid: str, tree: set, coder_forbidden: list) -> tuple[list, list]:
    project_dir = Path(project_dir)
    groups = [g for g in divide.get("groups", []) if isinstance(g, dict)]
    idx = next((n for n, g in enumerate(groups) if g.get("group_id") == gid), None)
    if idx is None:
        return [], []
    text = _read_text(project_dir / "workflow" / gid / "INSTRUCTIONS.md") + "\n" + str(groups[idx].get("instructions", ""))
    found = _group_rights(groups, idx, text, tree, False, coder_forbidden)
    return [m for sev, m in found if sev == "E"], [m for sev, m in found if sev == "W"]


def _owner(path: str, earlier: list) -> Optional[str]:
    exact = next((og for og, cs in earlier if path in cs), None)
    return exact or next((og for og, cs in reversed(earlier) if any(_covers(path, c) for c in cs)), None)


def missing_deliverables(project_dir: Path, divide: dict, gid: str, tree: set) -> list[str]:
    """
    Files that LATER groups depend on and that this group is the one to deliver, 
    but that do not exist yet. The group is not approved until they do.
    """
    project_dir = Path(project_dir)
    groups = [g for g in divide.get("groups", []) if isinstance(g, dict)]
    idx = next((n for n, g in enumerate(groups) if g.get("group_id") == gid), None)
    if idx is None or not tree:
        return []
    roots = _path_roots(groups, tree)
    contract = "\n".join(_flatten_strings(divide.get("shared_contract", {})))

    def is_file(path: str) -> bool:
        return not _GLOB.search(path) and bool(re.search(r"\.\w+$", path))

    needed: set = set()
    for j in range(idx + 1, len(groups)):
        h = groups[j]
        earlier_than_h = [(x.get("group_id", ""), list(x.get("creates", []))) for x in groups[:j]]
        text = _read_text(project_dir / "workflow" / h.get("group_id", "") / "INSTRUCTIONS.md")
        refs = [p for line in text.splitlines() if not _NEGATION.search(line) for p, _ in _paths_in(line, roots, tree)]
        refs += [m for m in h.get("may_modify", []) if is_file(m)]
        if j == idx + 1:                                   # the Shared Contract is shown to every group
            refs += [p for line in contract.splitlines() for p, _ in _paths_in(line, roots, tree)]
        for path in refs:
            if (is_file(path) and not any(_covers(path, c) for c in h.get("creates", []))
                    and _owner(path, earlier_than_h) == gid):
                needed.add(path)
    return sorted(p for p in needed if p not in tree)


def check_role_path_conflicts(project_dir: Path, forbidden_by_role: dict) -> list[str]:
    here = str(Path(project_dir).resolve()).lower()
    return [f"The project path '{here}' contains '{w}', which the {role} role's path guard refuses, so every file access "
            "by that role would be blocked. Rename or move the project folder."
            for role, words in forbidden_by_role.items() for w in words if w and w in here]


# --------------------------------------------------------------------------- #
# Visibility + leakage
# --------------------------------------------------------------------------- #

def _route_paths(text: str, literals: Optional[set]) -> set:
    return {k.split()[-1] for line in text.splitlines()
            for kind, k, _ in _line_facts(line, literals) if kind == "route"}


def _check_endpoint_visibility(groups: list, tests_text: dict, instr: dict, contract_text: str,
                               spec: FactSet, report: SpecReport) -> None:
    """A test may only exercise an endpoint that its group (or an earlier one) was told to build."""
    literals = spec.literals() or None
    told = _route_paths(contract_text, literals)          
    for g in groups:
        gid = g.get("group_id", "")
        told |= _route_paths(instr.get(gid, ""), literals) | _route_paths(str(g.get("instructions", "")), literals)
        for tid in g.get("test_cases", []):
            for path in sorted(_route_paths(tests_text.get(tid, ""), literals) & spec.paths - told):
                report.add("E", f"feature_list.json: test #{tid} (group {gid}) exercises '{path}', but neither "
                                f"{gid}'s nor any earlier group's INSTRUCTIONS.md or the Shared Contract mentions "
                                "it, so no Coder was told to build it by then. Name the endpoint in the right "
                                "group's instructions, or move the test to a later group.")
    for path in sorted(spec.paths - told):
        report.add("E", f"No group's INSTRUCTIONS.md, group summary or Shared Contract mentions the endpoint "
                        f"'{path}' from app_spec.md; nobody owns it. Assign it to the group that builds the backend.")


LEAK_WINDOW = 12   # identical consecutive words that count as copied text


def _shingles(text: str, n: int = LEAK_WINDOW) -> set:
    words = re.findall(r"[a-z0-9_]+", text.lower())
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


def _check_leakage(features: list, visible: dict, public_text: str, report: SpecReport) -> None:
    """The Coder reads INSTRUCTIONS.md. Oracle and step text must not appear there."""
    public = _shingles(public_text)
    hidden: dict = {}
    for n, f in enumerate(features, 1):
        if not isinstance(f, dict):
            continue
        pieces = [str(f.get("oracle", ""))] + [re.sub(r"(?i)^\s*step\s*\d+\s*:\s*", "", str(s))
                                               for s in f.get("steps") or []]
        for piece in pieces:
            for sh in _shingles(piece) - public:
                hidden.setdefault(sh, (n, piece))
    for label, text in visible.items():
        hits = {hidden[sh][0]: sh for sh in _shingles(text) if sh in hidden}
        for n, sh in sorted(hits.items()):
            report.add("E", f"{label}: repeats {LEAK_WINDOW}+ consecutive words of test #{n}'s oracle/steps (\"{sh[:60]}...\"). "
                            "The Coder must not see test text; describe the behaviour in your own words.")


# --------------------------------------------------------------------------- #
# Coverage: does anything mention each spec section?
# --------------------------------------------------------------------------- #

_STOP = set("""this that with from into have will shall must should when where which what then than them they
their there these those been being also only each every other such some more most very your about after before
over under between through using used uses make makes made main area list item items page pages button buttons
default input state states style styles section sections feature features general information""".split())


def _stem(word: str) -> str:
    for suf in ("ations", "ation", "ments", "ment", "ions", "ion", "ings", "ing", "ed", "es", "s"):
        if word.endswith(suf) and len(word) - len(suf) >= 3:
            word = word[: -len(suf)]
            break
    return word[:-1] if word.endswith("e") and len(word) > 4 else word


def _stems(text: str) -> set:
    return {_stem(w) for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _STOP}


def _spec_sections(spec_text: str) -> list:
    raw, head, body = [], None, []
    for line in spec_text.splitlines() + ["# end"]:
        m = re.match(r"^#{2,6}\s*(.+?)\s*:?\s*$", line)
        if m:
            if head and any(_BULLET.match(b) for b in body):
                raw.append((head, _stems(head), _stems("\n".join(body))))
            head, body = m.group(1), []
        else:
            body.append(line)
    df = Counter(s for _, h, b in raw for s in h | b)
    limit = max(2, len(raw) // 5)          
    return [(name, {s for s in h if df[s] <= 2 * limit} | {s for s in b if df[s] <= limit}) for name, h, b in raw]


def _coverage(spec_text: str, corpora: list, report: SpecReport) -> None:
    """A section counts as mentioned when two of its distinctive words (one, if it has only one) appear."""
    sections = _spec_sections(spec_text)
    for label, noun, text in corpora:
        have = _stems(text)
        gaps = [h for h, keys in sections if keys and len(keys & have) < min(2, len(keys))]
        if gaps:
            report.add("W", f"{label}: nothing seems to mention these app_spec.md sections: "
                            + "; ".join(f"'{g}'" for g in gaps[:8]) + (f" (+{len(gaps) - 8} more)" if len(gaps) > 8 else "")
                            + f". If a {noun} is missing, add it.")


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #

def _read_text(path: Path) -> str:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _flatten_strings(obj) -> list:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _flatten_strings(v)]
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _flatten_strings(v)]
    return []


def _canonical_spec(project_dir: Path) -> tuple[str, list[str]]:
    canonical, mine = PROMPTS_DIR / "app_spec.md", Path(project_dir) / "app_spec.md"
    if not canonical.exists():
        return _read_text(mine), []
    text = _read_text(canonical)
    if _read_text(mine) == text:
        return text, []
    shutil.copyfile(canonical, mine)
    return text, ["app_spec.md was modified or deleted. The harness restored the original; it is read-only for "
                  "every agent. Re-check your work against the restored file."]


def freeze_success_criteria(project_dir: Path, frozen_path: Path) -> None:
    Path(frozen_path).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(project_dir) / "success_criteria.md", frozen_path)


def _restore_frozen(current: Path, frozen: Optional[Path]) -> list[str]:
    if frozen is None or not Path(frozen).exists() or _read_text(current) == _read_text(frozen):
        return []
    shutil.copyfile(frozen, current)
    return ["success_criteria.md was changed after the Foundation phase approved it. The harness restored the "
            "approved version; it is read-only from now on. Do not edit it; adapt the tests and instructions."]


def _emit(report: SpecReport) -> list[str]:
    for w in report.warnings:
        print(f"  [spec check] WARNING {w}")
    return report.errors


def check_success_criteria(project_dir: Path) -> list[str]:
    project_dir, report = Path(project_dir), SpecReport()
    try:
        spec_text, errors = _canonical_spec(project_dir)
        report.errors += errors
        text = _read_text(project_dir / "success_criteria.md")
        if not text.strip():
            report.add("E", "success_criteria.md is missing or empty.")
            return _emit(report)
        spec = FactSet.from_text(spec_text)
        spec.keys["color"] |= BASELINE_COLORS
        _criteria_structure(text, report)
        _check_facts([("criteria", "success_criteria.md", "success_criteria.md", text)], spec, FactSet(), report)
        _coverage(spec_text, [("success_criteria.md", "criterion", text)], report)
    except Exception as exc:    
        print(f"  [spec check] WARNING the success_criteria check crashed and was skipped: {exc!r}")
        return report.errors
    return _emit(report)


def check_oracle_alignment(project_dir: Path, oracle_src: Path, frozen_criteria: Optional[Path] = None,
                           coder_forbidden: Optional[list] = None) -> list[str]:
    project_dir, oracle_src, report = Path(project_dir), Path(oracle_src), SpecReport()
    try:
        spec_text, errors = _canonical_spec(project_dir)
        report.errors += errors + _restore_frozen(project_dir / "success_criteria.md", frozen_criteria)
        criteria_text = _read_text(project_dir / "success_criteria.md")
        features = read_json(oracle_src / "feature_list.json", [])
        divide = read_json(oracle_src / "group_divide.json", {})
        groups = [g for g in (divide.get("groups") or []) if isinstance(g, dict)]
        if not isinstance(features, list) or not groups:
            return _emit(report)

        spec = FactSet.from_text(spec_text)
        spec.keys["color"] |= BASELINE_COLORS
        criteria = FactSet.from_text(criteria_text, spec.literals() or None)

        gids = [g.get("group_id", "") for g in groups]
        instr = {gid: _read_text(project_dir / "workflow" / gid / "INSTRUCTIONS.md") for gid in gids}
        tests_text = {n: _test_text(f) for n, f in enumerate(features, 1) if isinstance(f, dict)}
        contract_text = "\n".join(_flatten_strings(divide.get("shared_contract", {})))
        summaries = {g.get("group_id", ""): f"{g.get('feature_name', '')}\n{g.get('instructions', '')}" for g in groups}

        _check_tests(features, report)
        for gid in gids:
            _check_instruction_format(gid, instr[gid], report)
        for orphan in sorted(d.parent.name for d in (project_dir / "workflow").glob("*/INSTRUCTIONS.md")
                             if d.parent.name not in gids):
            report.add("E", f"workflow/{orphan}/INSTRUCTIONS.md belongs to no group in group_divide.json "
                            "(renamed or removed group?). Delete the folder or add the group.")

        units = [("tests", "feature_list.json", f"test #{n}", t) for n, t in tests_text.items()]
        units += [("instructions", f"workflow/{gid}/INSTRUCTIONS.md", f"workflow/{gid}/INSTRUCTIONS.md", instr[gid])
                  for gid in gids]
        units += [("instructions", "group_divide.json", f"group {gid}", t) for gid, t in summaries.items()]
        units.append(("instructions", "group_divide.json", "shared_contract", contract_text))
        _check_facts(units, spec, criteria, report)

        _check_endpoint_visibility(groups, tests_text, instr, contract_text, spec, report)
        tree = _tracked_files(project_dir)
        if not tree:
            report.add("W", "the git tree could not be read; file-existence checks were skipped.")
        for i, gid in enumerate(gids):
            for sev, msg in _group_rights(groups, i, instr[gid] + "\n" + summaries[gid], tree, True, coder_forbidden or []):
                report.add(sev, msg)

        visible = {f"workflow/{gid}/INSTRUCTIONS.md": t for gid, t in instr.items()}
        visible |= {name: _read_text(project_dir / name) for name in ("README.md", "claude-progress.md")}
        _check_leakage(features, {k: v for k, v in visible.items() if v}, spec_text + "\n" + criteria_text, report)

        _coverage(spec_text, [
            ("feature_list.json", "test", "\n".join(tests_text.values())),
            ("INSTRUCTIONS.md files", "task", "\n".join([*instr.values(), *summaries.values()])),
        ], report)
    except Exception as exc:
        print(f"  [spec check] WARNING the oracle alignment check crashed and was skipped: {exc!r}")
        return report.errors
    return _emit(report)
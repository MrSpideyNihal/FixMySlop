"""
Repo-poisoning guard: code-hiding tricks that make building or opening a repo run an attacker's code.

The motivating case: a pull request that looked like a refactor appended ~700 spaces and an obfuscated
payload to `export default config;` in postcss.config.mjs. Nobody sees it in a diff or editor, and it runs
on the first `npm run dev`.

These checks treat the repository as the attacker. Nothing the repo controls can switch them off:
`.fixmyslop.yml` (disable/exclude), `fixmyslop-ignore` comments and `fixmyslop-ignore-file`, the baseline,
the minified/vendored/generated/test-file skips and the file-size limit all leave this pass alone. Files
are read, never executed.
"""
import json
import os
import re
from pathlib import Path
from typing import Iterable, Optional

from fixmyslop.core.issue import Issue
from fixmyslop.core.slop.rule import RULES, Rule
from fixmyslop.macros import CATEGORY_SECURITY, SEVERITY_CRITICAL, SEVERITY_HIGH, SLOP_TOOL

HIDDEN_CODE = "sec/hidden-code"
TROJAN_SOURCE = "sec/trojan-source"
OBFUSCATED_CONFIG = "sec/obfuscated-config"
INSTALL_SCRIPT = "sec/install-script"
EDITOR_AUTORUN = "sec/editor-autorun"
GUARD_RULES = (HIDDEN_CODE, TROJAN_SOURCE, OBFUSCATED_CONFIG, INSTALL_SCRIPT, EDITOR_AUTORUN)

_DONT_RUN = ("Don't install, build, test or open this repo in an editor until the code is reviewed. If you "
             "already ran it, treat the machine as compromised: rotate GitHub, npm and cloud tokens, SSH keys "
             "and browser sessions from a clean device.")

for _id, _title, _sev, _why, _fix in (
    (HIDDEN_CODE, "Code hidden off-screen", SEVERITY_CRITICAL,
     "Code placed after a long run of spaces or tabs sits far to the right of the visible line: diffs, "
     "reviews and editors show a harmless line while the hidden part runs. This is how poisoned pull "
     "requests hide payloads in config files.",
     "Remove everything after the whitespace and find out who added it (git log -p, git blame). " + _DONT_RUN),
    (TROJAN_SOURCE, "Bidirectional control characters in code", SEVERITY_HIGH,
     "Unicode bidi overrides and isolates make code display differently from how it runs "
     "(Trojan Source, CVE-2021-42574).",
     "Delete the control characters and re-read the line as it really is (cat -A, or an editor that shows "
     "control characters)."),
    (OBFUSCATED_CONFIG, "Obfuscated or dangerous build config", SEVERITY_CRITICAL,
     "Build and tool configs (postcss, tailwind, next, vite, eslint, jest…) run automatically on dev, build "
     "and test. Obfuscation, eval or an oversized config there means code you can't read will "
     "run on every build.",
     "Replace the config with a known-good version from before the change (git log -p on the file). " + _DONT_RUN),
    (INSTALL_SCRIPT, "Install script downloads or executes code", SEVERITY_HIGH,
     "npm runs preinstall/install/postinstall/prepare (and pre-scripts like predev/prebuild) automatically. "
     "Downloading or evaluating code there runs it on your machine the moment you install.",
     "Remove the script or make it run only local, reviewed commands. Install with `npm install "
     "--ignore-scripts` until it's reviewed."),
    (EDITOR_AUTORUN, "Editor task runs when the folder is opened", SEVERITY_HIGH,
     "A VS Code task with runOptions.runOn = folderOpen runs a command as soon as the project is opened in a "
     "trusted window: no build or install needed.",
     "Remove runOn: folderOpen from .vscode/tasks.json, and open untrusted repos in Restricted Mode."),
):
    RULES[_id] = Rule(id=_id, title=_title, severity=_sev, category=CATEGORY_SECURITY, kinds=frozenset(),
                      why=_why, fix=_fix)          # no per-file check: this pass runs outside the engine

# Where executable code can live. Docs and stylesheets can't run, so they're not read here.
GUARD_EXTENSIONS = {
    ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".vue", ".svelte", ".astro", ".html", ".htm",
    ".py", ".rb", ".php", ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".swift", ".scala", ".dart", ".groovy",
    ".c", ".h", ".cpp", ".hpp", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd",
}
_HASH_COMMENTS = {".py", ".rb", ".sh", ".bash", ".zsh", ".ps1"}
_PRUNE = {".git", "node_modules", ".venv", "venv", "site-packages", "__pycache__", ".fixmyslop"}
MAX_READ = 8 * 1024 * 1024
LARGE_CONFIG = 256 * 1024

_BUILD_CONFIG = re.compile(
    r"^(?:postcss|tailwind|next|vite|vitest|webpack|rollup|babel|eslint|jest|playwright|astro|nuxt|svelte|"
    r"remix|metro|prettier|stylelint|commitlint|tsup|esbuild|parcel|vue|quasar|gatsby-config|gatsby-node|"
    r"electron\.vite|uno|panda|drizzle|cypress)\.config\.(?:js|cjs|mjs|ts|mts|cts)$"
    r"|^\.(?:eslintrc|babelrc|prettierrc|stylelintrc|lintstagedrc)\.(?:js|cjs|mjs)$"
    r"|^(?:gulpfile|gruntfile)\.(?:js|cjs|mjs|ts)$|^(?:setup|conftest|noxfile)\.py$",
    re.IGNORECASE)

# Code that resumes after 100+ blanks (any Unicode space, not just ASCII), at column 120 or later.
_HIDDEN = re.compile("[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]{100,}(?=\\S)")
# Bidi overrides and isolates (LRO, RLO, LRI, RLI, FSI, PDI): what Trojan Source attacks use to reorder code.
_INVISIBLE = re.compile("[\u202d\u202e\u2066-\u2069]")

_CONFIG_SIGNALS = (
    (re.compile(r"\b_0x[0-9a-f]{4,}\b|\b_\$_[0-9a-f]{3,}\b", re.IGNORECASE), "obfuscated identifiers"),
    (re.compile(r"\beval\s*\("), "eval()"),
    (re.compile(r"\bnew\s+Function\s*\(|\bFunction\s*\(\s*['\"`]return"), "new Function()"),
    (re.compile(r"child_process|\bexecSync\b|\bspawnSync\b"), "child_process"),
    (re.compile(r"(?:\\x[0-9a-f]{2}){12}", re.IGNORECASE), "hex-escaped strings"),
    (re.compile(r"fromCharCode\s*\((?:\s*\d+\s*,){7}"), "String.fromCharCode() payload"),
    (re.compile(r"\bglobal(?:This)?\s*\[\s*['\"`]|\bglobal\.\w+\s*=", re.IGNORECASE), "writes to global"),
)
_WEAK_SIGNALS = {"writes to global", "child_process"}
_CONFIG_DOWNLOAD = re.compile(
    r"\b(?:curl|wget|Invoke-WebRequest|iwr|Invoke-Expression|iex|certutil|bitsadmin|powershell|pwsh)\b"
    r"|\bbase64\b|\|\s*(?:ba|z)?sh\b", re.IGNORECASE)
_LIFECYCLE = ("preinstall", "install", "postinstall", "prepare", "preprepare", "postprepare", "prepublish",
              "predev", "prebuild", "prestart", "pretest")
_INSTALL_DANGER = re.compile(
    r"\b(?:curl|wget|Invoke-WebRequest|iwr|Invoke-Expression|iex|certutil|bitsadmin)\b"
    r"|\b(?:bash|sh|zsh|powershell|pwsh|cmd)(?:\.exe)?\s+(?:-c|/c|-Command|-EncodedCommand|-enc)\b"
    r"|\bbase64\b|\|\s*(?:ba|z)?sh\b|https?://",
    re.IGNORECASE)
_INLINE_CODE = re.compile(r"\bnode\s+(?:-e|--eval|-p|--print)\b|\bpython3?\s+-c\b", re.IGNORECASE)
_INLINE_DANGER = re.compile(
    r"child_process|\bexec(?:Sync)?\s*\(|\bspawn(?:Sync)?\s*\(|\beval\s*\(|\bFunction\s*\(|Buffer\.from|\batob\b"
    r"|\bfetch\s*\(|require\(\s*\\?['\"](?:node:)?(?:https?|net|dgram|tls|child_process)\\?['\"]"
    r"|\b(?:subprocess|socket|urllib|requests|os\.system|exec)\b|\\x[0-9a-f]{2}",
    re.IGNORECASE)
_GAP = r"(?:\s|/\*(?:[^*]|\*(?!/))*\*/|//[^\n]*\n)*"
_FOLDER_OPEN = re.compile(r"\"runOn\"" + _GAP + ":" + _GAP + r"\"folderOpen\"")
_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def candidates(root: Path, targets: Iterable[Path], only_files: Optional[list[Path]]) -> list[Path]:
    """Files to guard: the given files for partial scans, otherwise every file under the targets."""
    if only_files is not None:
        return [p for p in only_files if p.is_file() and _guarded(p)]
    found = []
    for target in targets:
        if target.is_file():
            found += [target] if _guarded(target) else []
            continue
        for folder, dirs, names in os.walk(target):
            dirs[:] = [d for d in dirs if d not in _PRUNE]
            found += [Path(folder) / n for n in names if _guarded(Path(folder) / n)]
    return sorted(set(found))


def _guarded(path: Path) -> bool:
    name = path.name.lower()
    return (path.suffix.lower() in GUARD_EXTENSIONS or name == "package.json"
            or (name == "tasks.json" and path.parent.name == ".vscode"))


def guard_scan(root: Path, files: Iterable[Path]) -> list[Issue]:
    issues: list[Issue] = []
    for path in files:
        try:
            size = path.stat().st_size
            with open(path, "rb") as handle:
                text = handle.read(MAX_READ).decode("utf-8", errors="replace")
        except OSError:
            continue
        issues += check_text(path, text, size)
    return issues


def check_text(path: Path, text: str, size: Optional[int] = None) -> list[Issue]:
    """All guard findings for one file's contents (also used directly by tests)."""
    name = path.name.lower()
    size = len(text.encode("utf-8", errors="replace")) if size is None else size
    if name == "package.json":
        found = _install_scripts(path, text)
        if not found and size > MAX_READ:
            found = [_issue(INSTALL_SCRIPT, path, 1, path.name, f"{size // 1024:,} KB manifest, too large to check")]
        return found
    if name == "tasks.json":
        return _editor_autorun(path, text)
    issues = _hidden_code(path, text) + _invisible(path, text)
    if _BUILD_CONFIG.match(path.name):
        issues += _obfuscated_config(path, text, size)
    return issues


def _issue(rule_id: str, path: Path, line: int, evidence: str, message: str = "") -> Issue:
    rule = RULES[rule_id]
    return Issue(file_path=str(path), line_start=line, line_end=line, severity=rule.severity,
                 category=rule.category, rule_id=rule_id, title=rule.title,
                 description=f"{message}. {rule.why}" if message else rule.why, evidence=evidence[:300],
                 suggested_fix=rule.fix, source_tool=SLOP_TOOL)


def _hidden_code(path: Path, text: str) -> list[Issue]:
    for n, line in enumerate(text.splitlines(), 1):
        for match in _HIDDEN.finditer(line):
            hidden = line[match.end():]
            leading = match.start() == 0                  # indentation, not padding after code
            if (match.end() < (160 if leading else 120) or _only_a_comment(path, hidden)
                    or _inside_line_comment(path, line[:match.start()])):
                continue
            shown = line[:match.start()].rstrip()
            evidence = f"{shown[:80]}  [{match.end() - match.start()} spaces]  {hidden[:120]}"
            message = f"{len(hidden):,} characters of code start at column {match.end() + 1}"
            return [_issue(HIDDEN_CODE, path, n, evidence, message)]
    return []


def _line_markers(path: Path) -> tuple:
    suffix = path.suffix.lower()
    if suffix in _HASH_COMMENTS:
        return ("#",)
    if suffix == ".php":
        return ("//", "#")
    return () if suffix in (".bat", ".cmd", ".html", ".htm") else ("//",)


def _inside_line_comment(path: Path, before: str) -> bool:
    """The whole line is already a comment, with nothing that could close an enclosing block or string."""
    before = before.strip()
    return (before.startswith(_line_markers(path) or ("\0",))
            and not any(closer in before for closer in ("*/", "`", "?>")))


def _only_a_comment(path: Path, hidden: str) -> bool:
    """True when the hidden part is entirely a comment (an aligned trailing comment, not `/**/payload`)."""
    hidden = hidden.rstrip()
    if _line_markers(path) and hidden.startswith(_line_markers(path)):
        return True
    for opener, closer in (("/*", "*/"), ("<!--", "-->")):
        if hidden.startswith(opener):
            end = hidden.find(closer, len(opener))
            return end != -1 and not hidden[end + len(closer):].strip()
    return False


def _invisible(path: Path, text: str) -> list[Issue]:
    for n, line in enumerate(text.splitlines(), 1):
        match = _INVISIBLE.search(line)
        if match:
            code = f"U+{ord(match.group()):04X}"
            return [_issue(TROJAN_SOURCE, path, n, line.strip().encode("unicode_escape").decode()[:200],
                           f"bidirectional control character {code} in code")]
    return []


def _obfuscated_config(path: Path, text: str, size: int) -> list[Issue]:
    reasons = [label for pattern, label in _CONFIG_SIGNALS if pattern.search(text)]
    longest = max((len(line) for line in text.splitlines()), default=0)
    if longest > 1000:
        reasons.insert(0, f"a {longest:,}-character line")
    if size > LARGE_CONFIG:
        reasons.insert(0, f"{size // 1024:,} KB (configs are normally tiny)")
    if not reasons:
        return []
    if "child_process" in reasons and _CONFIG_DOWNLOAD.search(text):
        reasons.append("runs a download or shell command")
    if set(reasons) <= _WEAK_SIGNALS:
        return []                                  # alone they're normal in configs
    line = next((n for n, row in enumerate(text.splitlines(), 1) if len(row) == longest), 1) if longest > 1000 else 1
    return [_issue(OBFUSCATED_CONFIG, path, line, path.name, "found " + ", ".join(reasons))]


def _dangerous_command(command: str) -> bool:
    if _INSTALL_DANGER.search(command):
        return True
    return bool(_INLINE_CODE.search(command) and _INLINE_DANGER.search(command))


def _install_scripts(path: Path, text: str) -> list[Issue]:
    try:
        scripts = json.loads(text.lstrip(chr(0xFEFF))).get("scripts")
    except (ValueError, AttributeError, RecursionError):
        return []
    if not isinstance(scripts, dict):
        return []
    issues = []
    for key in _LIFECYCLE:
        command = scripts.get(key)
        if isinstance(command, str) and _dangerous_command(command):
            line = next((n for n, row in enumerate(text.splitlines(), 1) if f'"{key}"' in row), 1)
            issues.append(_issue(INSTALL_SCRIPT, path, line, f'"{key}": "{command[:200]}"',
                                 f"`{key}` runs automatically and fetches or evaluates code"))
    return issues


def _editor_autorun(path: Path, text: str) -> list[Issue]:
    plain = _JSON_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    match = _FOLDER_OPEN.search(plain)
    if not match:
        return []
    line = plain.count("\n", 0, match.start()) + 1
    return [_issue(EDITOR_AUTORUN, path, line, " ".join(match.group().split()))]

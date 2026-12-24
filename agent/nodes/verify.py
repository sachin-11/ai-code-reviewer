"""Verify each staged patch before it goes into a fix PR.

Both checks are *differential*: a patch is judged by what it changes, not by
the state of the file it lands in. A file that already has a lint violation
(say, the pickle.loads the patch doesn't touch) or a test that was already
failing must not fail every patch in it -- only a violation or a failing
test the patch introduces does. Each patch records which checks actually
ran (`verify_ran`), so "verified" never silently means "nothing ran".

Tests and eslint execute code from the repo under review, so they go through
agent.sandbox, and are skipped (recorded in `verify_skipped`) when the PR's
code may not be executed at all. ruff and flake8 only read files, so they
run here, still with a scrubbed environment. flake8 gets --isolated, since
a repo config's [flake8:local-plugins] would otherwise import PR code.
"""

import glob
import json
import logging
import os
import re
import tempfile
from collections import Counter

from agent import sandbox
from agent.schemas import AgentState, Patch

logger = logging.getLogger(__name__)

PYTHON_EXTENSIONS = {".py"}
JS_EXTENSIONS = {".ts", ".tsx", ".js", ".jsx"}

LINT_TIMEOUT_SECONDS = 60
TEST_TIMEOUT_SECONDS = 120

_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__"}
_FLAKE8_LINE = re.compile(r"^.*?:\d+:\d+: (\S+) (.*)$")
_PYTEST_FAILURE = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)

# A lint result: (tool name, violation counts keyed by (code, message)).
# Keyed without line numbers, because a patch shifts every line below it.
Violations = Counter


def _run_capture(cmd: list[str], timeout: int, cwd: str | None = None) -> tuple[int | None, str]:
    """A static tool that reads repo files but never runs them.
    (returncode, combined output); returncode None if it couldn't run."""
    return sandbox.run_local(cmd, timeout=timeout, cwd=cwd)


def _run_repo_code(cmd: list[str], timeout: int, workspace: str, cwd: str | None = None) -> tuple[int | None, str]:
    """A command that executes code from the repo under review."""
    return sandbox.run(cmd, timeout=timeout, cwd=cwd, workspace=workspace)


# --- lint -------------------------------------------------------------------


def _lint_python(filepath: str) -> tuple[str | None, Violations | None, str]:
    if sandbox.has_tool_locally("ruff"):
        cmd = ["ruff", "check", "--select=E,F,S", "--output-format=json", "--no-cache", filepath]
        code, out = _run_capture(cmd, LINT_TIMEOUT_SECONDS)
        if code is None:
            return "ruff", None, out
        try:
            start = out.index("[")
            items = json.loads(out[start : out.rindex("]") + 1])
        except ValueError:
            return "ruff", None, out.strip()[:2000]
        return "ruff", Counter((i.get("code"), i.get("message")) for i in items), ""

    if sandbox.has_tool_locally("flake8"):
        # --isolated: ignore the repo's setup.cfg/tox.ini/.flake8. Their
        # [flake8:local-plugins] section makes flake8 import modules from
        # the checkout, which would run the PR's code here, unsandboxed.
        code, out = _run_capture(["flake8", "--isolated", filepath], LINT_TIMEOUT_SECONDS)
        if code is None:
            return "flake8", None, out
        found = Counter(
            (m.group(1), m.group(2)) for m in map(_FLAKE8_LINE.match, out.splitlines()) if m
        )
        return "flake8", found, ""

    return None, None, ""


def _lint_js(filepath: str, workspace: str) -> tuple[str | None, Violations | None, str]:
    # eslint loads the repo's own config file, which is JavaScript: this
    # runs repo code. In the container eslint is installed globally and
    # there is no network for npx to fetch it with.
    eslint = ["eslint"] if sandbox.isolated() else ["npx", "eslint"]
    if not sandbox.has_tool(eslint[0]):
        return None, None, ""
    code, out = _run_repo_code(eslint + ["--format", "json", filepath], LINT_TIMEOUT_SECONDS, workspace)
    if code is None:
        return "eslint", None, out
    try:
        start = out.index("[")
        files = json.loads(out[start : out.rindex("]") + 1])
    except ValueError:
        return "eslint", None, out.strip()[:2000]
    found = Counter(
        (msg.get("ruleId"), msg.get("message")) for f in files for msg in f.get("messages", [])
    )
    return "eslint", found, ""


def _lint(ext: str, filepath: str, workspace: str) -> tuple[str | None, Violations | None, str]:
    if ext in PYTHON_EXTENSIONS:
        return _lint_python(filepath)
    if ext in JS_EXTENSIONS:
        return _lint_js(filepath, workspace)
    return None, None, ""


def _lint_content(full_path: str, ext: str, content: str, workspace: str) -> tuple[str | None, Violations | None, str]:
    # Same directory as the real file, so the repo's lint config applies.
    fd, temp_path = tempfile.mkstemp(suffix=ext, dir=os.path.dirname(full_path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        return _lint(ext, temp_path, workspace)
    finally:
        try:
            os.remove(temp_path)
        except OSError:
            pass


def _new_lint_violations(
    full_path: str, ext: str, original: str, patched: str, workspace: str
) -> tuple[str | None, str | None]:
    """(tool that ran or None, error or None). An error means the patch
    introduced violations, or the linter couldn't give an answer."""
    tool, before, err = _lint_content(full_path, ext, original, workspace)
    if tool is None:
        return None, None
    if before is None:
        return tool, f"{tool} could not lint the original file: {err}"

    _, after, err = _lint_content(full_path, ext, patched, workspace)
    if after is None:
        return tool, f"{tool} could not lint the patched file: {err}"

    new = after - before
    if not new:
        return tool, None
    listed = "; ".join(f"{code}: {msg}" + (f" (x{n})" if n > 1 else "") for (code, msg), n in new.items())
    return tool, f"{sum(new.values())} new {tool} violation(s): {listed}"[:2000]


# --- tests ------------------------------------------------------------------


def _related_python_tests(workspace: str, file: str) -> list[str]:
    """Test files named for the patched module: test_<stem>.py / <stem>_test.py."""
    stem = os.path.splitext(os.path.basename(file))[0]
    found: list[str] = []
    for pattern in (f"test_{stem}.py", f"{stem}_test.py"):
        for path in glob.glob(os.path.join(workspace, "**", pattern), recursive=True):
            rel = os.path.relpath(path, workspace)
            if not set(rel.replace("\\", "/").split("/")) & _SKIP_DIRS:
                found.append(rel)
    return sorted(set(found))


def _pytest(workspace: str, test_files: list[str]) -> tuple[int | None, str]:
    # `<interpreter> -m pytest`, not a bare "pytest" resolved off PATH: on a
    # machine with multiple projects' venvs, PATH can put an unrelated
    # project's pytest.exe first. See sandbox.python().
    cmd = sandbox.python() + ["-m", "pytest", "--tb=short", "-q", "-rfE", "-p", "no:cacheprovider"]
    # --timeout without pytest-timeout installed is a usage error that would
    # fail every run, so only pass it when the plugin is there.
    if sandbox.has_python_module("pytest_timeout"):
        cmd.append("--timeout=30")
    return _run_repo_code(cmd + test_files, TEST_TIMEOUT_SECONDS, workspace, cwd=workspace)


def _run_python_tests(
    workspace: str, file: str, full_path: str, original: str, patched: str
) -> tuple[str | None, str | None]:
    """(description of what ran or None, error or None)."""
    if not sandbox.has_python_module("pytest"):
        return None, None
    test_files = _related_python_tests(workspace, file)
    if not test_files:
        return None, None

    base_code, base_out = _pytest(workspace, test_files)
    try:
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(patched)
        code, out = _pytest(workspace, test_files)
    finally:
        _restore(full_path, original)

    ran = f"pytest {len(test_files)} file(s)"
    if code == 0:
        return ran, None
    if code is None:
        return ran, out
    if base_code == 0:
        return ran, out.strip()[-2000:]

    # Already failing before the patch: fail only on tests the patch broke.
    new = set(_PYTEST_FAILURE.findall(out)) - set(_PYTEST_FAILURE.findall(base_out))
    if new:
        return ran, f"newly failing: {', '.join(sorted(new))}"[:2000]
    return ran + " (pre-existing failures ignored)", None


def _run_js_tests(
    workspace: str, full_path: str, original: str, patched: str
) -> tuple[str | None, str | None]:
    try:
        with open(os.path.join(workspace, "package.json"), "r", encoding="utf-8") as f:
            package_json = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None, None
    if not package_json.get("scripts", {}).get("test"):
        return None, None

    cmd = ["npm", "test", "--", "--passWithNoTests"]
    base_code, _ = _run_repo_code(cmd, TEST_TIMEOUT_SECONDS, workspace, cwd=workspace)
    try:
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(patched)
        code, out = _run_repo_code(cmd, TEST_TIMEOUT_SECONDS, workspace, cwd=workspace)
    finally:
        _restore(full_path, original)

    if code == 0 or (base_code not in (0, None) and code is not None):
        # Suite already red before the patch: npm gives no per-test ids to
        # compare, so a still-red suite isn't held against the patch.
        return "npm test" + ("" if code == 0 else " (already failing)"), None
    return "npm test", out.strip()[-2000:]


def _restore(full_path: str, original: str) -> None:
    try:
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(original)
    except OSError as exc:
        logger.critical("failed to restore %s: %s", full_path, exc)


# --- node -------------------------------------------------------------------


def _verify_patch(patch: Patch, workspace: str, may_execute: bool = True) -> Patch:
    """`may_execute` False: run no check that executes the repo's code
    (tests, eslint); each one skipped is recorded in `verify_skipped`."""
    full_path = os.path.join(workspace, patch.file)
    ext = os.path.splitext(patch.file)[1]
    skipped: list[str] = []

    def failed(error: str, ran: list[str]) -> Patch:
        return patch.model_copy(
            update={"verified": False, "verify_error": error, "verify_ran": ran, "verify_skipped": skipped}
        )

    try:
        with open(full_path, "r", encoding="utf-8") as f:
            original = f.read()
    except OSError as exc:
        return failed(f"could not read file: {exc}", [])

    if patch.original_snippet not in original:
        return failed("original_snippet not found in current file", [])

    patched = original.replace(patch.original_snippet, patch.fixed_snippet, 1)
    ran: list[str] = []

    if ext in JS_EXTENSIONS and not may_execute:
        tool, lint_error = None, None
        if sandbox.has_tool("npx") or sandbox.has_tool("eslint"):
            skipped.append("eslint")
    else:
        tool, lint_error = _new_lint_violations(full_path, ext, original, patched, workspace)
    if tool:
        ran.append(tool)
    if lint_error:
        return failed(f"lint failed: {lint_error}", ran)

    try:
        if not may_execute:
            tests, test_error = None, None
            if ext in PYTHON_EXTENSIONS or ext in JS_EXTENSIONS:
                skipped.append("tests")
        elif ext in PYTHON_EXTENSIONS:
            tests, test_error = _run_python_tests(workspace, patch.file, full_path, original, patched)
        elif ext in JS_EXTENSIONS:
            tests, test_error = _run_js_tests(workspace, full_path, original, patched)
        else:
            tests, test_error = None, None
    except Exception as exc:  # noqa: BLE001 -- any crash here fails the patch, never the review
        _restore(full_path, original)
        tests, test_error = "tests", str(exc)
    if tests:
        ran.append(tests)
    if test_error:
        return failed(f"tests failed: {test_error}", ran)

    return patch.model_copy(
        update={"verified": True, "verify_error": None, "verify_ran": ran, "verify_skipped": skipped}
    )


def verify_node(state: AgentState) -> AgentState:
    may_execute = state.allow_code_execution and sandbox.can_execute()
    if not may_execute:
        logger.info(
            "Not executing repo code for this PR (%s): tests and eslint are skipped",
            "SANDBOX_MODE=off" if not sandbox.can_execute() else "untrusted author, no isolated sandbox",
        )
    verified_patches = [_verify_patch(patch, state.workspace, may_execute) for patch in state.patches]

    passed = sum(1 for p in verified_patches if p.verified)
    unchecked = sum(1 for p in verified_patches if p.verified and not p.verify_ran)
    logger.info(
        "%d/%d patch(es) passed verification%s",
        passed, len(verified_patches),
        f" ({unchecked} with no linter or tests available)" if unchecked else "",
    )

    return state.model_copy(update={"verified_patches": verified_patches})

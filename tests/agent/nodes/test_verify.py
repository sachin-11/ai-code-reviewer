import json
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch as mock_patch

import pytest

from agent.nodes import verify
from agent.nodes.verify import verify_node
from agent.schemas import AgentState, Issue, Patch

# A file that already has a lint violation (pickle) the patch doesn't touch,
# like examples/order_service.py on PR #13 where every fix failed verify.
ORIGINAL = (
    "import pickle\n\n"
    "def load(b):\n"
    "    return pickle.loads(b)\n\n"
    "def avg(nums):\n"
    "    return sum(nums) / len(nums)\n"
)


def _patch(original="    return sum(nums) / len(nums)", fixed="    return sum(nums) / len(nums) if nums else 0"):
    issue = Issue(
        file="a.py", line_start=7, line_end=7, severity="high", category="bug",
        title="ZeroDivisionError", description="d", suggestion="s", confidence=0.9,
    )
    return Patch(issue=issue, file="a.py", original_snippet=original, fixed_snippet=fixed, commit_message="fix")


def _result(code=0, stdout="", stderr=""):
    r = MagicMock()
    r.returncode, r.stdout, r.stderr = code, stdout, stderr
    return r


def _fake_ruff(cmd):
    """Report S301 per pickle.loads and S307 per eval( in the linted file."""
    with open(cmd[-1], encoding="utf-8") as f:
        content = f.read()
    items = [{"code": "S301", "message": "pickle unsafe"}] * content.count("pickle.loads")
    items += [{"code": "S307", "message": "eval unsafe"}] * content.count("eval(")
    return _result(1 if items else 0, json.dumps(items))


@pytest.fixture(autouse=True)
def _local_sandbox(monkeypatch):
    monkeypatch.delenv("SANDBOX_MODE", raising=False)


def _run(tmp_path, patch, pytest_rc=None, which=("ruff",), allow_code_execution=True):
    """Run verify with ruff faked; pytest_rc(content) -> (rc, output) fakes tests."""
    (tmp_path / "a.py").write_text(ORIGINAL, encoding="utf-8")

    def run_side_effect(cmd, cwd=None, capture_output=True, text=True, timeout=None, env=None):
        assert env is not None and "OPENAI_API_KEY" not in env, "child must get a scrubbed env"
        if cmd[0] == "ruff":
            return _fake_ruff(cmd)
        if cmd[1:3] == ["-m", "pytest"]:
            content = (tmp_path / "a.py").read_text(encoding="utf-8")
            rc, out = pytest_rc(content)
            return _result(rc, out)
        raise AssertionError(f"unexpected command {cmd}")

    with mock_patch("agent.sandbox.shutil.which", side_effect=lambda n: f"/fake/{n}" if n in which else None), \
            mock_patch("agent.sandbox.subprocess.run", side_effect=run_side_effect):
        state = verify_node(AgentState(
            patches=[patch], workspace=str(tmp_path), allow_code_execution=allow_code_execution,
        ))
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == ORIGINAL, "real file must be restored"
    return state.verified_patches[0]


def test_pre_existing_violation_does_not_fail_an_unrelated_fix(tmp_path):
    result = _run(tmp_path, _patch())
    assert result.verified is True
    assert result.verify_ran == ["ruff"]


def test_violation_introduced_by_the_patch_fails_it(tmp_path):
    result = _run(tmp_path, _patch(fixed="    return eval('sum(nums)') / len(nums)"))
    assert result.verified is False
    assert "1 new ruff violation(s): S307" in result.verify_error
    assert "S301" not in result.verify_error


def test_adding_another_copy_of_an_existing_violation_fails(tmp_path):
    result = _run(tmp_path, _patch(fixed="    return pickle.loads(nums)"))
    assert result.verified is False
    assert "S301" in result.verify_error


def test_fix_that_removes_a_violation_passes(tmp_path):
    result = _run(tmp_path, _patch(original="    return pickle.loads(b)", fixed="    return json.loads(b)"))
    assert result.verified is True


def test_no_linter_and_no_tests_is_verified_but_records_nothing_ran(tmp_path):
    result = _run(tmp_path, _patch(), which=())
    assert result.verified is True
    assert result.verify_ran == []


def test_related_tests_run_and_a_newly_failing_test_fails_the_patch(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")

    def tests(content):
        if "else 0" in content:
            return 1, "FAILED tests/test_a.py::test_avg - assert 0 == 1"
        return 0, "1 passed"

    result = _run(tmp_path, _patch(), pytest_rc=tests)
    assert result.verified is False
    assert "tests failed" in result.verify_error
    assert result.verify_ran == ["ruff", "pytest 1 file(s)"]


def test_already_failing_test_is_not_held_against_the_patch(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")

    def tests(content):
        return 1, "FAILED tests/test_a.py::test_load - broken before the PR"

    result = _run(tmp_path, _patch(), pytest_rc=tests)
    assert result.verified is True
    assert result.verify_ran == ["ruff", "pytest 1 file(s) (pre-existing failures ignored)"]


def test_patch_breaking_a_new_test_alongside_an_old_failure_fails(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")

    def tests(content):
        out = "FAILED tests/test_a.py::test_load - old"
        if "else 0" in content:
            out += "\nFAILED tests/test_a.py::test_avg - new"
        return 1, out

    result = _run(tmp_path, _patch(), pytest_rc=tests)
    assert result.verified is False
    assert "newly failing: tests/test_a.py::test_avg" in result.verify_error


def test_unrelated_test_files_are_not_run(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_other.py").write_text("", encoding="utf-8")

    def tests(content):
        raise AssertionError("pytest should not run without related tests")

    result = _run(tmp_path, _patch(), pytest_rc=tests)
    assert result.verified is True
    assert result.verify_ran == ["ruff"]


def test_related_tests_skip_vendored_dirs(tmp_path):
    for d in ("tests", ".venv/lib", "node_modules/x"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "test_a.py").write_text("", encoding="utf-8")
    assert verify._related_python_tests(str(tmp_path), "src/a.py") == [str(tmp_path.joinpath("tests", "test_a.py").relative_to(tmp_path))]


def test_timeout_flag_only_passed_when_plugin_installed(tmp_path):
    seen = []

    def fake_run(cmd, timeout, workspace, cwd=None):
        seen.append(cmd)
        return 0, ""

    with mock_patch("agent.nodes.verify._run_repo_code", side_effect=fake_run), \
            mock_patch("agent.sandbox.importlib.util.find_spec", return_value=None):
        verify._pytest(str(tmp_path), ["tests/test_a.py"])
    assert not any(arg.startswith("--timeout") for arg in seen[0])


def test_untrusted_pr_skips_tests_but_still_lints(tmp_path):
    (tmp_path / "test_a.py").write_text("", encoding="utf-8")

    def tests(content):
        raise AssertionError("tests must not run for a PR whose code may not be executed")

    result = _run(tmp_path, _patch(), tests, allow_code_execution=False)
    assert result.verified is True
    assert result.verify_ran == ["ruff"]
    assert result.verify_skipped == ["tests"]


def test_sandbox_off_skips_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_MODE", "off")
    (tmp_path / "test_a.py").write_text("", encoding="utf-8")

    def tests(content):
        raise AssertionError("SANDBOX_MODE=off must never run repo code")

    result = _run(tmp_path, _patch(), tests)
    assert result.verify_skipped == ["tests"]


def test_snippet_missing_fails_without_running_anything(tmp_path):
    result = _run(tmp_path, _patch(original="not in the file"))
    assert result.verified is False
    assert result.verify_error == "original_snippet not found in current file"
    assert result.verify_ran == []


# The venv's Scripts/bin dir, where ruff lives when installed from requirements.
_VENV_BIN = str(Path(sys.executable).parent)


@pytest.mark.skipif(not shutil.which("ruff", path=_VENV_BIN + os.pathsep + os.environ.get("PATH", "")),
                    reason="ruff not installed")
def test_real_ruff_judges_only_new_violations(tmp_path, monkeypatch):
    # End to end against the real linter, no mocks.
    monkeypatch.setenv("PATH", _VENV_BIN + os.pathsep + os.environ.get("PATH", ""))
    (tmp_path / "a.py").write_text(ORIGINAL, encoding="utf-8")
    good = verify._verify_patch(_patch(), str(tmp_path))
    bad = verify._verify_patch(_patch(fixed="    return eval('sum(nums)') / len(nums)"), str(tmp_path))
    assert good.verified is True, good.verify_error
    assert good.verify_ran == ["ruff"]
    assert bad.verified is False
    assert "S307" in bad.verify_error


def test_flake8_ignores_repo_config_so_local_plugins_cannot_load(tmp_path):
    seen = []

    def fake_run(cmd, timeout, cwd=None):
        seen.append(cmd)
        return 0, ""

    with mock_patch("agent.sandbox.shutil.which", side_effect=lambda n: "/fake/flake8" if n == "flake8" else None), \
            mock_patch("agent.nodes.verify._run_capture", side_effect=fake_run):
        tool, _, _ = verify._lint_python(str(tmp_path / "a.py"))
    assert tool == "flake8"
    assert "--isolated" in seen[0]

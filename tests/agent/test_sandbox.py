import os
import subprocess
import sys
from unittest.mock import MagicMock
from unittest.mock import patch as mock_patch

import pytest

from agent import sandbox
from agent.tools import agent_tools


@pytest.fixture(autouse=True)
def _clear_mode(monkeypatch):
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    monkeypatch.delenv("SANDBOX_IMAGE", raising=False)


def test_default_mode_is_local():
    assert sandbox.mode() == "local"
    assert sandbox.can_execute() and not sandbox.isolated()


def test_unknown_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("SANDBOX_MODE", "dokcer")
    assert sandbox.mode() == "off"
    assert not sandbox.can_execute()


def test_off_mode_never_starts_a_process(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_MODE", "off")
    with mock_patch("agent.sandbox.subprocess.run") as run:
        code, out = sandbox.run(["python", "-c", "1"], timeout=5, workspace=str(tmp_path))
    run.assert_not_called()
    assert code is None and "disabled" in out


def test_local_child_does_not_see_secrets(monkeypatch, tmp_path):
    # A real child process, the way a malicious conftest.py would look.
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_APP_PRIVATE_KEY", "DATABASE_URL", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "s3cret-" + name)
    code, out = sandbox.run(
        [sys.executable, "-c", "import os; print(sorted(os.environ))"],
        timeout=30, cwd=str(tmp_path), workspace=str(tmp_path),
    )
    assert code == 0, out
    assert "s3cret" not in out
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_APP_PRIVATE_KEY", "DATABASE_URL", "GITHUB_TOKEN"):
        assert f"'{name}'" not in out
    assert "'PATH'" in out


def test_docker_command_isolates_the_child(tmp_path):
    ws = str(tmp_path)
    test_file = os.path.join(ws, "tests", "test_a.py")
    cmd = sandbox.docker_command(["python", "-m", "pytest", test_file], name="sbx", cwd=ws, workspace=ws)
    joined = " ".join(cmd)

    assert cmd[:3] == ["docker", "run", "--rm"]
    assert cmd[cmd.index("--network") + 1] == "none"
    assert "--read-only" in cmd
    assert cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in cmd
    assert f"{os.path.abspath(ws)}:/workspace:ro" in cmd
    assert cmd[cmd.index("-w") + 1] == "/workspace"
    assert cmd[cmd.index("--user") + 1] != "0:0"
    # Host paths inside the workspace are rewritten to the mount point.
    assert cmd[-1] == "/workspace/tests/test_a.py"
    assert sandbox.DEFAULT_IMAGE in cmd
    # Only these -e values reach the container, never the worker's env.
    env_values = [cmd[i + 1] for i, part in enumerate(cmd) if part == "-e"]
    assert set(env_values) == {"HOME=/tmp", "PYTHONDONTWRITEBYTECODE=1", "CI=true"}
    assert "OPENAI" not in joined


def test_paths_outside_the_workspace_are_left_alone(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = str(tmp_path / "elsewhere.py")
    assert sandbox._to_container(outside, str(ws)) == outside
    assert sandbox._to_container("--timeout=30", str(ws)) == "--timeout=30"


def test_docker_timeout_removes_the_container(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_MODE", "docker")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, 5)
        return MagicMock(returncode=0)

    with mock_patch("agent.sandbox.subprocess.run", side_effect=fake_run):
        code, out = sandbox.run(["python", "-m", "pytest"], timeout=5, cwd=str(tmp_path), workspace=str(tmp_path))

    assert code is None and "timed out" in out
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[1] == ["docker", "rm", "-f", name]


def test_docker_start_failure_is_reported_as_could_not_run(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_MODE", "docker")
    result = MagicMock(returncode=125, stdout="", stderr="Unable to find image")
    with mock_patch("agent.sandbox.subprocess.run", return_value=result):
        code, out = sandbox.run(["python"], timeout=5, workspace=str(tmp_path))
    assert code is None and "Unable to find image" in out


def test_docker_mode_uses_the_container_interpreter(monkeypatch):
    monkeypatch.setenv("SANDBOX_MODE", "docker")
    assert sandbox.python() == ["python"]
    assert sandbox.has_python_module("pytest_timeout")


def test_run_tests_tool_refuses_when_execution_not_allowed(tmp_path):
    with mock_patch("agent.sandbox.subprocess.run") as run:
        result = agent_tools.run_tests("tests/test_a.py", str(tmp_path), allow_code_execution=False)
    run.assert_not_called()
    assert result["ran"] is False
    assert "disabled" in result["output"]


def test_run_tests_tool_goes_through_the_sandbox(tmp_path):
    with mock_patch("agent.tools.agent_tools.sandbox.run", return_value=(0, "1 passed")) as run:
        result = agent_tools.run_tests("missing.py", str(tmp_path))
    assert result == {"ran": True, "passed": True, "output": "1 passed"}
    assert run.call_args.kwargs["workspace"] == str(tmp_path)


def test_docker_timeout_survives_a_failing_cleanup(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_MODE", "docker")

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, 5)
        raise subprocess.TimeoutExpired(cmd, 30)  # daemon hung on `docker rm -f` too

    with mock_patch("agent.sandbox.subprocess.run", side_effect=fake_run):
        code, out = sandbox.run(["python"], timeout=5, cwd=str(tmp_path), workspace=str(tmp_path))
    assert code is None and "timed out" in out


def test_docker_hides_the_checkouts_git_dir(tmp_path):
    ws = str(tmp_path)
    assert "/workspace/.git:ro,size=1k" not in sandbox.docker_command(["python"], name="s", cwd=ws, workspace=ws)
    (tmp_path / ".git").mkdir()
    cmd = sandbox.docker_command(["python"], name="s", cwd=ws, workspace=ws)
    assert cmd[cmd.index("/workspace/.git:ro,size=1k") - 1] == "--tmpfs"

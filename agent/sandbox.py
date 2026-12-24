"""Run code that comes from the repository under review.

pytest imports the repo's conftest.py and test files, eslint loads the repo's
JS config, and `npm test` runs whatever package.json says. All of that is the
PR author's code. Run naively inside the worker, it inherits every secret the
worker holds (LLM API keys, the GitHub App private key, DATABASE_URL), so a
single `conftest.py` in a pull request could send them anywhere.

SANDBOX_MODE picks how such code runs:

  local   (default) In this process's machine, with a scrubbed environment:
          no API key, token or database URL reaches the child. This is
          defense in depth, not isolation: the child still has the network
          and the worker user's filesystem. Use it only where the code is
          trusted anyway: a CI runner, or a PR from a repo collaborator
          (the hosted service enforces this, see service/jobs.py).
  docker  In a throwaway container: no network, read-only root filesystem
          and workspace mount, no environment, all capabilities dropped,
          unprivileged user, CPU/memory/pid limits. Build the image from
          sandbox/Dockerfile and name it in SANDBOX_IMAGE.
  off     Never run repo code. Checks that need it are skipped and say so.

An unknown value counts as `off`: a typo must not silently fall back to
running untrusted code.
"""

import importlib.util
import logging
import os
import shutil
import subprocess
import sys
import uuid

logger = logging.getLogger(__name__)

MODES = ("local", "docker", "off")
DEFAULT_IMAGE = "ai-reviewer-sandbox:latest"
CONTAINER_WORKSPACE = "/workspace"
# Tools the sandbox image ships (sandbox/Dockerfile); checked by name in
# docker mode, where the host's PATH says nothing about the container.
IMAGE_TOOLS = {"python", "node", "npm", "npx", "eslint"}
IMAGE_PYTHON_MODULES = {"pytest", "pytest_timeout"}

# Variables a child needs to start and find its tools. Everything else,
# including every secret, is dropped.
_ENV_ALLOWLIST = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LANG", "LC_ALL", "LC_CTYPE",
}


def mode() -> str:
    value = os.environ.get("SANDBOX_MODE", "local").strip().lower()
    if value not in MODES:
        logger.warning("Unknown SANDBOX_MODE %r; treating it as 'off'", value)
        return "off"
    return value


def isolated() -> bool:
    """True when repo code runs in a container cut off from this process."""
    return mode() == "docker"


def can_execute() -> bool:
    return mode() != "off"


def python() -> list[str]:
    """The interpreter to run repo code with. Locally that is this very
    interpreter, not a `python` off PATH, which on a machine with several
    venvs can belong to an unrelated project."""
    return ["python"] if isolated() else [sys.executable]


def has_tool(name: str) -> bool:
    """Whether a tool exists where repo code runs (the container in docker mode)."""
    return name in IMAGE_TOOLS if isolated() else has_tool_locally(name)


def has_tool_locally(name: str) -> bool:
    """Whether a tool exists here, for static tools that always run locally."""
    return shutil.which(name) is not None


def has_python_module(name: str) -> bool:
    if isolated():
        return name in IMAGE_PYTHON_MODULES
    return importlib.util.find_spec(name) is not None


def scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_ALLOWLIST}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CI"] = "true"  # keeps test runners out of watch/interactive modes
    return env


def run(cmd: list[str], *, timeout: int, cwd: str | None = None, workspace: str | None = None) -> tuple[int | None, str]:
    """Run repo-controlled code. (returncode, combined output); returncode is
    None when it could not run or timed out. `workspace` is the checkout the
    command may read; in docker mode it is the only host path mounted."""
    current = mode()
    if current == "off":
        return None, "repo code execution is disabled (SANDBOX_MODE=off)"
    if current == "docker":
        return _run_docker(cmd, timeout=timeout, cwd=cwd, workspace=workspace or cwd)
    return run_local(cmd, timeout=timeout, cwd=cwd)


def run_local(cmd: list[str], *, timeout: int, cwd: str | None = None) -> tuple[int | None, str]:
    """Run a command here with a scrubbed environment. Also used for static
    tools (ruff, flake8) that read repo files but never execute them."""
    try:
        result = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=scrubbed_env()
        )
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s: {' '.join(cmd)}"
    except OSError as exc:
        return None, f"failed to run {' '.join(cmd)}: {exc}"
    return result.returncode, _combine(result.stdout, result.stderr)


def _combine(stdout: str | None, stderr: str | None) -> str:
    return (stdout or "") + ("\n" + stderr if stderr else "")


def _to_container(path: str, workspace: str) -> str:
    """Map a host path inside the workspace to its path in the container.
    Anything else (flags, relative paths) passes through unchanged."""
    if not os.path.isabs(path):
        return path
    root = os.path.abspath(workspace)
    full = os.path.abspath(path)
    if full == root:
        return CONTAINER_WORKSPACE
    if full.startswith(root + os.sep):
        return CONTAINER_WORKSPACE + "/" + os.path.relpath(full, root).replace(os.sep, "/")
    return path


def _container_user() -> str:
    # The workspace is created 0700 by the worker, so the container runs as
    # the worker's own uid to read it. Never as root: if the worker itself
    # is root, fall back to `nobody` (and the workspace must then be readable).
    getuid = getattr(os, "getuid", None)
    if getuid is None or getuid() == 0:
        return "65534:65534"
    return f"{getuid()}:{os.getgid()}"


def docker_command(cmd: list[str], *, name: str, cwd: str | None, workspace: str) -> list[str]:
    image = os.environ.get("SANDBOX_IMAGE", DEFAULT_IMAGE)
    # Cover .git with an empty tmpfs: a checkout's git config can hold
    # credentials (actions/checkout saves its token there), and nothing a
    # check runs needs git history.
    hide_git = (
        ["--tmpfs", f"{CONTAINER_WORKSPACE}/.git:ro,size=1k"]
        if os.path.isdir(os.path.join(workspace, ".git"))
        else []
    )
    return [
        "docker", "run", "--rm", "--name", name,
        "--network", "none",
        "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,size=256m",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", os.environ.get("SANDBOX_PIDS_LIMIT", "256"),
        "--memory", os.environ.get("SANDBOX_MEMORY", "1g"),
        "--cpus", os.environ.get("SANDBOX_CPUS", "1"),
        "--user", _container_user(),
        "-e", "HOME=/tmp",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "CI=true",
        "-v", f"{os.path.abspath(workspace)}:{CONTAINER_WORKSPACE}:ro",
        *hide_git,
        "-w", _to_container(cwd, workspace) if cwd else CONTAINER_WORKSPACE,
        image,
        *[_to_container(part, workspace) for part in cmd],
    ]


def _run_docker(cmd: list[str], *, timeout: int, cwd: str | None, workspace: str | None) -> tuple[int | None, str]:
    if not workspace:
        return None, "docker sandbox needs a workspace to mount"
    name = f"ai-review-sbx-{uuid.uuid4().hex[:12]}"
    full = docker_command(cmd, name=name, cwd=cwd, workspace=workspace)
    try:
        # The docker CLI itself needs no secrets either.
        result = subprocess.run(
            full, capture_output=True, text=True, timeout=timeout, env=scrubbed_env()
        )
    except subprocess.TimeoutExpired:
        # Killing the CLI leaves the container running: remove it explicitly.
        # Best effort: a hung or missing daemon must fail this check, not
        # raise out of verify and take the whole review down with it.
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30, env=scrubbed_env())
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.error("Could not remove timed-out sandbox container %s: %s", name, exc)
        return None, f"timed out after {timeout}s: {' '.join(cmd)}"
    except OSError as exc:
        return None, f"docker sandbox unavailable: {exc}"
    # 125: docker could not start the container (no image, no daemon...),
    # not the command failing. Report it as "could not run".
    if result.returncode == 125:
        return None, f"docker sandbox failed to start: {_combine(result.stdout, result.stderr).strip()[:500]}"
    return result.returncode, _combine(result.stdout, result.stderr)

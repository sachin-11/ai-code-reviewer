"""Authenticate one git command over HTTPS without saving the token anywhere.

A token in the clone URL (https://x-access-token:<token>@github.com/...) is
saved by git in <workspace>/.git/config, where every later process that can
read the checkout finds it, including the PR code verify runs. Here the
token goes only into the environment of the single git process that needs
it, and an inline credential helper hands it to git when GitHub asks for
credentials. Nothing reaches the command line or the disk.

Where the checkout already authenticates (GitHub Actions: actions/checkout
saves an http.extraheader), GitHub never asks, so the helper never runs and
no second Authorization header is sent.
"""

import os

TOKEN_ENV = "AI_REVIEW_GIT_TOKEN"

# The first, empty helper clears any configured ones (a desktop keychain,
# say), so only this token is offered. The helper only answers `get`.
_HELPER = (
    '!f() { test "$1" = get || exit 0; '
    "echo username=x-access-token; "
    f'echo "password=${TOKEN_ENV}"; }}; f'
)


def git_auth(token: str | None) -> tuple[list[str], dict[str, str] | None]:
    """(arguments to put right after `git`, env for the git process).
    With no token: no extra arguments and the inherited environment."""
    if not token:
        return [], None
    return (
        ["-c", "credential.helper=", "-c", f"credential.helper={_HELPER}"],
        {**os.environ, TOKEN_ENV: token},
    )

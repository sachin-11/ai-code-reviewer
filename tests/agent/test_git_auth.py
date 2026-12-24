import subprocess

from agent.git_auth import TOKEN_ENV, git_auth


def test_no_token_changes_nothing():
    assert git_auth(None) == ([], None)
    assert git_auth("") == ([], None)


def test_token_is_only_in_the_environment():
    args, env = git_auth("tok-123")
    assert not any("tok-123" in a for a in args)
    assert env[TOKEN_ENV] == "tok-123"


def test_real_git_gets_the_token_from_the_helper():
    # What git itself does when GitHub asks for credentials.
    args, env = git_auth("tok-123")
    out = subprocess.run(
        ["git", *args, "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True, text=True, env=env, timeout=30, check=True,
    ).stdout
    assert "username=x-access-token" in out
    assert "password=tok-123" in out

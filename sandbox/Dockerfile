# Image the worker runs PR code in when SANDBOX_MODE=docker (agent/sandbox.py).
# It runs with no network, a read-only root, and the PR checkout mounted
# read-only, so everything a check needs must already be in here.
#
#   docker build -t ai-reviewer-sandbox:latest sandbox/
#
# The repo under review's own dependencies are not installed (no network
# to fetch them with). Tests that import them fail the same way before and
# after a patch, and verify only fails a patch on tests it newly breaks.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "pytest>=8.0" "pytest-timeout>=2.3" \
    && npm install -g eslint@9 \
    && npm cache clean --force

# Overridden by `docker run --user` (the worker's uid), never root.
USER 65534:65534
WORKDIR /workspace

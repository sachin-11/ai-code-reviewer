# ai-code-reviewer

An AI agent that reviews GitHub pull requests: it finds bugs/security/performance/style
issues, proposes and verifies patches, opens a fix PR, remembers what reviewers have
already dismissed, and answers follow-up questions left on its own comments — all
built on a [LangGraph](https://langchain-ai.github.io/langgraph/) state machine backed
by GPT-4o.

It ships in two deployment shapes that run the **exact same agent graph**:

1. **CI mode** — a GitHub Actions workflow that runs the agent once per PR event, no infrastructure to host.
2. **Hosted service mode** — a FastAPI webhook + Redis queue + worker + Postgres + a Next.js dashboard, for running the agent continuously across many repos with history, cost, and quality tracking.

---

## How the review works

Every PR review — whether triggered by CI or by the hosted webhook — runs the same
five-node LangGraph:

```mermaid
flowchart TD
    A([PR opened / synchronize / reopened]) --> fetch["fetch\nload diff + changed files"]
    fetch --> analyze["analyze\nagentic ReAct loop (GPT-4o)"]
    analyze -->|patches already staged by a tool call| verify
    analyze -->|issues found, nothing staged yet| fix
    analyze -->|no issues| publish
    fix["fix\ngenerate patches for staged issues (GPT-4o)"] -->|patches produced| verify
    fix -->|no patches| publish
    verify["verify\napply each patch in a scratch copy,\nlint + run tests, restore workspace"] --> publish
    publish["publish\ninline comments + summary + fix PR"] --> Z([END])
```

**`analyze`** is not a single LLM call — it's a tool-calling loop (max iterations
capped, tracked as `iteration_count` / `hit_max_iterations` on the run) where the model
decides which of these tools to call, in what order, before producing its final list of
issues:

| Tool | What it does |
|---|---|
| `search_codebase` | Regex/literal search across the workspace's source files |
| `read_file` | Read a file's full contents |
| `run_tests` | Run `pytest`, optionally scoped to one file |
| `search_similar_bugs` | Search this repo's GitHub issues for similar past reports |
| `web_search` | Look up matching CVEs via the NVD database |
| `check_bug_history` | Find past commits on this file whose message starts with `fix:` |
| `check_author_style` | Look up the file's last editor and any notes on findings they've dismissed before |
| `search_semantic_memory` | Embedding search over past findings and their outcome (Pinecone, optional) |
| `apply_fix` | Stage a minimal verbatim patch (validated, not written to disk yet) |
| `post_comment` | Post a comment directly on the PR |

`verify` is the safety gate: every staged patch is applied to a **scratch copy** of the
workspace, linted/tested, and the real workspace is restored regardless of outcome — a
patch only reaches `publish` marked `verified=True` if it survived that.

### Hosted service request flow

```mermaid
sequenceDiagram
    participant GH as GitHub
    participant API as FastAPI (service/main.py)
    participant Q as Redis queue (RQ)
    participant W as Worker (service/worker.py)
    participant G as LangGraph agent
    participant DB as Postgres

    GH->>API: POST /webhook/github (HMAC-signed)
    API->>API: verify signature, parse event
    API->>Q: enqueue review_pr / handle_conversation
    API-->>GH: 200 {"status": "queued"}
    Q->>W: job picked up
    W->>G: build_graph().invoke(state)
    G-->>W: final state (issues, patches, cost, latency, iterations)
    W->>GH: inline comments + summary + fix PR
    W->>DB: record_review(...) — history, cost, latency, node timings
```

---

## Key features

- **Agentic analysis** — GPT-4o tool-calling loop, not a single-shot prompt; see table above.
- **Verified fixes** — patches are lint/test-checked in a scratch copy before ever being proposed; unverified patches are reported but not opened as a PR.
- **Sandboxed PR code** (`agent/sandbox.py`) — tests and eslint execute the PR author's code, so they never run next to the worker's secrets: either in a locked-down container (`SANDBOX_MODE=docker`) or, without one, only for PRs from a branch of the repo by someone with write access. See "Running PR code safely" below.
- **Idempotent webhooks** — each `X-GitHub-Delivery` id is claimed atomically in Redis (`SET NX`, 24h TTL), so GitHub's retries and manual redeliveries never start a second review, a second set of comments or a second fix PR.
- **Approve/reject fix PRs by comment** — a fix PR carries a marker + an approval-prompt comment; replying `approve` or `reject` on that thread (via the `issue_comment` webhook, `agent/nodes/fix_pr_decision.py`) merges or closes it, but only for commenters with write access to the repo (checked via the GitHub API, not assumed). Nothing merges without that explicit approval — the bot never merges on its own.
- **GitHub App auth** (hosted mode) — set `GITHUB_APP_ID` + `GITHUB_APP_PRIVATE_KEY` (+ `GITHUB_APP_SLUG`) and every GitHub API call and git clone/push uses a per-installation token instead of `GITHUB_TOKEN`. This is what makes the approve/reject guard above actually work correctly: a shared personal token gives the bot and a human reviewer the same identity, so the "ignore my own comment" check would block that person from ever approving (confirmed live before this existed) -- a GitHub App has a genuinely separate identity (`<slug>[bot]`). It also means adding the tool to a new repo is just installing the App on it, no per-repo webhook to configure (see "New repo, one deployment" below). CI mode keeps using `GITHUB_TOKEN` as-is -- GitHub Actions already provides its own scoped per-run token.
- **Memory & learning** (`agent/memory_store.py`) — findings are fingerprinted; a 👎 reaction on a bot comment is scanned and recorded as a dismissal on a dedicated `ai-review-memory` git branch (`memory.json`), so the same finding is never reported again, and a per-author `dismiss_counts` profile feeds the `check_author_style` tool.
- **Conversation mode** (`agent/nodes/conversation.py`) — a reply to one of the bot's own review comments is classified as `question` / `disagreement` / `other`; questions get an explanation, disagreements get acknowledged and recorded as a dismissal.
- **Semantic memory** (`agent/pinecone_store.py`, optional) — past findings embedded in Pinecone so `search_semantic_memory` can match by meaning, not just keyword; the agent degrades gracefully (skips the tool) if `PINECONE_API_KEY` is unset.
- **Cost tracking** — every OpenAI call's cost is computed (`agent/llm_cost.py`) and rolled up per review (`cost_usd`) and per repo (`/api/reviews/cost`).
- **Cost circuit breakers** — two independent caps, since they guard against different failure modes: `MAX_COST_PER_REVIEW_USD` (default $0.50) stops a single review's own ReAct loop early if one huge diff or a chatty tool-calling run burns through it; `DAILY_COST_CAP_USD` (default $5.00) is a rolling 24h cap on total spend across every repo this deployment reviews — once hit, new reviews are skipped (with a PR comment explaining why, not silently) until usage rolls off.
- **Latency & loop tracking** — wall-clock latency and per-node timing (via LangSmith trace child-runs) plus `iteration_count` / `hit_max_iterations` are recorded per review and surfaced on the dashboard (`/api/reviews/latency`).
- **LLM-as-judge eval** — offline (`eval/run_offline_eval.py`, a golden dataset with known expected issues, weekly + on-demand CI) and online (a sampled fraction of real production reviews, judged for plausibility with no ground truth needed) — both use the same judge (`eval/judge.py`).
- **LangSmith tracing** — optional; when `LANGCHAIN_TRACING_V2=true` is set, every OpenAI call and every graph node is traced, and the trace URL is stored per review.
- **Structured logging** — every node and the worker/web service use Python's `logging` (not `print()`), configured once via `agent/logging_config.py` (`LOG_LEVEL`, default `INFO`) so operational messages carry a real level and are actually emitted (without a configured handler, `INFO`-level records are silently dropped) -- errors are distinguishable from routine progress in the hosted deployment's log stream.
- **Dashboard** (`dashboard/`) — Next.js app with three views:
  - **Overview** (`/?repo=`): cost, latency, false-positive and live-accuracy tiles, the latest benchmark recall, and the review history with a per-PR accuracy column.
  - **Review detail** (`/reviews/<id>`): every finding with its severity, `file:line` link, description, suggested fix, model confidence and the LLM judge's verdict and reason, plus where the time went per pipeline node.
  - **Benchmark** (`/benchmark`): golden-dataset recall and false-positive rate, each case's planted bugs marked caught or missed, extra findings marked valid or false positive, and the run history.

---

## Repo layout

```
agent/                  the LangGraph agent (shared by both deployment modes)
  schemas.py             Pydantic models: Issue, Patch, ReviewResult, AgentState
  graph.py                wires fetch -> analyze -> fix -> verify -> publish
  github_client.py       PyGithub wrapper (auth, file/diff access, comments, PRs)
  memory_store.py        dismissal + author-style memory, stored on a git branch
  pinecone_store.py      optional semantic memory over past findings
  llm_client.py          OpenAI client (LangSmith-wrapped when tracing is on)
  llm_cost.py             per-call cost computation
  fingerprint.py          stable id for an issue (file+category+title) for dismissal tracking
  main.py                 CI-mode entrypoint (reads PR_* env vars, runs one review)
  conversation_main.py    CI-mode entrypoint for the conversation-mode workflow
  nodes/                  fetch / agentic_analyze / fix / verify / publish / conversation / fix_pr_decision
  tools/                  agent_tools.py (the ReAct tool implementations), detect_lang.py

service/                 hosted deployment: webhook -> queue -> worker -> Postgres -> API
  main.py                 FastAPI app (webhook + reviews API)
  worker.py                RQ worker entrypoint (SimpleWorker on Windows, Worker elsewhere)
  jobs.py                  job handlers: handle_review_pr, handle_conversation
  webhooks/                signature verification + GitHub event parsing
  queue/                   RedisJobQueue (+ InMemoryJobQueue fallback for local/dev)
  reviews_repo.py           Postgres reads/writes (history, cost, latency, eval, false-positive rate)
  reviews_router.py         GET /api/reviews, /stats, /cost, /eval, /latency, /repos
  schema.sql                reviews / review_issues / eval_samples tables

dashboard/               Next.js dashboard reading service/'s API
eval/                    golden dataset, LLM-as-judge, offline eval runner
tests/                   pytest suite (agent/ and service/ mirrored)
.github/workflows/       code-review.yml, conversation.yml, eval.yml, tests.yml
docker-compose.yml       local Redis + Postgres for the hosted service
```

---

## Running it

### Option A — CI mode only (no infrastructure)

Copy `.env.example` values into GitHub Actions repo secrets (`OPENAI_API_KEY`,
`GITHUB_TOKEN`) and `.github/workflows/code-review.yml` runs automatically on every
`pull_request` event. Nothing to host.

### Option B — hosted service (webhook-driven, multi-repo, dashboard)

```bash
# 1. infra
docker compose up -d          # Redis on :6390, Postgres on :5442

# 2. python deps
python -m venv .venv && .venv/Scripts/activate   # (or source .venv/bin/activate)
pip install -r service/requirements.txt

# 3. configure
cp .env.example .env                              # OPENAI_API_KEY, GITHUB_TOKEN
# create service/.env with: GITHUB_WEBHOOK_SECRET, REDIS_URL, DATABASE_URL

# 4. run
python -m uvicorn service.main:app --reload --port 8000
python -m service.worker

# 5. expose it to GitHub (local dev) and register the webhook
ngrok http 8000
# repo Settings -> Webhooks -> Payload URL = https://<ngrok>/webhook/github,
# content type application/json, secret = GITHUB_WEBHOOK_SECRET, events: pull_request,
# pull_request_review_comment, issue_comment

# 6. dashboard
cd dashboard && npm install && npm run dev        # http://localhost:3000
```

### New repo, one deployment

The service is repo-agnostic (each job carries its own `repo_full_name`), so
adding another project to an already-running hosted deployment needs no new
infra or code:

- **With GitHub App auth**: install the App on the new repo (its settings
  page → Configure → add the repository). That's it — the App's webhook
  already covers every repo it's installed on.
- **With a `GITHUB_TOKEN` PAT**: add a webhook on the new repo by hand
  (same URL/secret/events as step 5 above), and make sure the token has
  access to it.

### Environment variables

| Variable | Where | Required | Purpose |
|---|---|---|---|
| `OPENAI_API_KEY` | root `.env` | yes | LLM calls |
| `GITHUB_TOKEN` | root `.env` | yes, unless using a GitHub App | PyGithub auth (PR reads, comments, fix PRs) |
| `GITHUB_APP_ID` / `GITHUB_APP_SLUG` / `GITHUB_APP_PRIVATE_KEY` | root `.env` | no (hosted mode alternative to `GITHUB_TOKEN`) | per-installation auth instead of a shared PAT; private key as one line with real newlines escaped to `\n` |
| `GITHUB_WEBHOOK_SECRET` | `service/.env` | yes (hosted) | HMAC verification of inbound webhooks -- same value goes in the GitHub App's own webhook config (or a plain repo webhook, in PAT mode) |
| `REDIS_URL` | `service/.env` | yes (hosted) | job queue |
| `DATABASE_URL` | `service/.env` | yes (hosted) | review history storage |
| `PINECONE_API_KEY` / `PINECONE_INDEX_NAME` | `.env` | no | enables `search_semantic_memory`; skipped gracefully if unset |
| `LANGCHAIN_TRACING_V2` / `LANGCHAIN_API_KEY` / `LANGCHAIN_PROJECT` | `.env` | no | LangSmith tracing + per-node latency capture |
| `ONLINE_EVAL_SAMPLE_RATE` | `service/.env` | no (default `0.15`) | fraction of production reviews sampled for LLM-judge quality checks |
| `MAX_COST_PER_REVIEW_USD` | `.env` | no (default `0.50`) | hard cap on a single review's own OpenAI spend |
| `DAILY_COST_CAP_USD` | `service/.env` | no (default `5.00`) | rolling 24h cap on total spend across every repo; new reviews are skipped once reached |
| `SANDBOX_MODE` | `.env` | no (default `local`) | how PR code (tests, eslint) runs: `docker` (isolated container), `local` (scrubbed env; hosted mode then runs it only for trusted authors), `off` (never). Unknown values count as `off` |
| `SANDBOX_IMAGE` / `SANDBOX_MEMORY` / `SANDBOX_CPUS` / `SANDBOX_PIDS_LIMIT` | `.env` | no (`ai-reviewer-sandbox:latest` / `1g` / `1` / `256`) | container image and limits for `SANDBOX_MODE=docker` |

`load_dotenv()` is called with explicit paths in every entrypoint (root `.env` then a
local `.env` if present) — see the comment in `service/main.py` — because an unqualified
call resolves relative to the *calling file's* directory, not the CWD.

---

## Running PR code safely

Verifying a patch means running the repo's tests, and `pytest` imports the
PR's `conftest.py`. That file is written by whoever opened the pull request.
Run inside the worker, it would see the LLM API keys, the GitHub App private
key (which can act on *every* installation, not just this repo) and
`DATABASE_URL`. So code from the PR goes through `agent/sandbox.py`:

| `SANDBOX_MODE` | Where PR code runs | Hosted mode runs it for |
|---|---|---|
| `docker` | throwaway container: `--network none`, read-only root and read-only checkout, no env vars, `--cap-drop ALL`, `no-new-privileges`, non-root user, memory/CPU/pid limits, killed on timeout | every PR |
| `local` (default) | the worker machine, with only `PATH`/`HOME`-style variables passed on. This is defense in depth, not isolation: the code still has the network and the worker user's files | only PRs from a branch of the repo itself whose author is `OWNER`, `MEMBER` or `COLLABORATOR` |
| `off` | nowhere | nobody |

When a check is skipped, the patch records it in `verify_skipped`, and the
fix PR says "not run for this PR's code: tests". It never claims a check ran
when it didn't. ruff and flake8 only read files, so they always run locally,
also with a scrubbed environment. flake8 runs with `--isolated`: a repo's
`[flake8:local-plugins]` config would otherwise make it import the PR's own
modules.

Enabling docker mode:

```bash
docker build -t ai-reviewer-sandbox:latest sandbox/
# worker env: SANDBOX_MODE=docker
```

The worker needs a Docker daemon. If the worker itself runs in a container
and reaches the host's daemon through `/var/run/docker.sock`, the checkout
must live at the same path on the host and in the worker (for example, set
`TMPDIR=/srv/ai-review` and mount `/srv/ai-review:/srv/ai-review`), because
bind-mount paths are resolved on the host.

The checkout itself holds no credential either: `service/workspace.py`
clones from a plain `https://github.com/...` URL, and the token for clone and
fix-PR push reaches git only through that one process's environment, via an
inline credential helper (`agent/git_auth.py`). In docker mode, `.git` is also
covered by an empty tmpfs inside the container. Platforms without a Docker daemon,
Railway included, stay on `local` with the trusted-author rule.

CI mode uses the default as well: the Actions runner is thrown away after
each run, and a `pull_request` run from a fork gets no secrets.

---

## Testing & eval

```bash
pytest tests/ -q                    # unit + integration (real Postgres via TEST_DATABASE_URL)
python -m eval.run_offline_eval     # golden-dataset recall / false-positive rate, gated in CI
python -m eval.run_offline_eval --save          # also store the run for the dashboard's Benchmark page (needs DATABASE_URL)
python -m eval.backfill_online_eval --repo o/r  # LLM-judge past reviews the worker didn't sample
```

`tests.yml` runs on every push/PR against a real Postgres service container.
`eval.yml` runs the offline eval weekly plus on-demand, to catch silent quality drift
from model or prompt changes without spending API budget on every push.

---

## Models

| Node | Model | Why |
|---|---|---|
| `analyze` (tool-calling loop) | `gpt-4o` | offline eval showed `gpt-4o-mini` recall dropped to 50–67% with a 25–37.5% false-positive rate vs. `gpt-4o`'s 83.3%/16.7% — reverted after measuring, not guessing |
| `fix` | `gpt-4o` | same reasoning — patch quality matters as much as detection |
| `conversation` classification | `gpt-4o-mini` | short classification task (question/disagreement/other), not generation-heavy |

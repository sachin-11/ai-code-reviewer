# Interview Prep — AI Code Reviewer Project

Is project me tumne kya banaya (short recap):
Ek AI agent jo GitHub PRs ko automatically review karta hai — bugs/security/perf/style issues
dhoondta hai, verified fixes propose karta hai, apna khud ka fix PR khol sakta hai (human
approve/reject karta hai), reviewer feedback se seekhta hai (memory), aur bot ke comments ke
reply par conversation bhi karta hai. Poora agent ek **LangGraph state machine** hai (ab Claude
Opus 5.5 + Haiku 5.5 par; pehle GPT-4o tha — provider env se switch hota hai),
jo do jagah deploy hota hai — GitHub Actions (CI mode, no infra) aur ek hosted FastAPI +
Redis + Postgres + Next.js service (multi-repo, dashboard, history).

Use this as interview Q&A — questions ordered roughly easy → deep, so you can pick a
starting depth based on the interviewer.

---

## 1. Architecture & System Design

**Q: Walk me through the overall architecture. What happens when a PR is opened?**
A: PR opens → GitHub sends the event (via Actions in CI mode, or a webhook in hosted mode)
→ a 5-node LangGraph runs: `fetch` (loads diff + changed files) → `analyze` (agentic
tool-calling loop with Claude Opus 5.5 that finds issues) → `fix` (generates patches for anything
found) → `verify` (applies each patch in a scratch copy, lints + runs tests, restores the
real workspace) → `publish` (inline PR comments, a summary, and optionally a fix PR). In
hosted mode this runs inside an RQ worker pulled off a Redis queue that a FastAPI webhook
enqueued; the result (issues, patches, cost, latency, iteration count) is written to
Postgres for the dashboard.

**Q: Why two deployment modes (CI vs hosted service) instead of just one?**
A: Different cost/complexity tradeoffs for different users. CI mode needs zero
infrastructure — just GitHub Actions secrets — so a single repo can adopt it in minutes.
Hosted mode adds a queue/worker/DB so it can run across *many* repos continuously, keep
history, track cost/latency trends, and support things CI can't easily do — like reacting
to a comment left days later, or a 👎 reaction. Both modes call the exact same
`build_graph()` — the LangGraph agent itself doesn't know or care which mode invoked it,
so there's no logic duplicated between them.

**Q: Why LangGraph instead of just a single big prompt or a plain Python if/else pipeline?**
A: Two reasons. First, `analyze` isn't one LLM call — it's a ReAct-style loop where the
model decides which tools to call (search the codebase, read a file, run tests, check
this file's bug history, etc.) before it commits to a final issue list, and LangGraph
gives that loop a typed, resumable state (`AgentState`) instead of hand-rolled control
flow. Second, having named nodes (`fetch`/`analyze`/`fix`/`verify`/`publish`) with
conditional edges (e.g. "if the tool loop already staged patches, skip straight to
verify") makes the control flow inspectable and traceable per-node — that's what feeds
the per-node latency breakdown on the dashboard.

---

## 2. The Agentic Analysis Loop

**Q: You call `analyze` "agentic" — what does that actually mean here, concretely?**
A: It's a bounded tool-calling loop, not a single prompt-response. The model gets a set
of tools — `search_codebase`, `read_file`, `run_tests`, `search_similar_bugs` (past GitHub
issues), `web_search` (CVE lookup via NVD), `check_bug_history` (past `fix:` commits on
this file), `check_author_style` (this author's dismissal history), and optionally
`search_semantic_memory` (Pinecone embedding search over past findings) — and it decides
which to call, in what order, before producing its final issue list. Iterations are
capped (`iteration_count` / `hit_max_iterations` tracked on the run) so a confused loop
can't run forever or blow the cost budget.

**Q: What happens if the model hits the max iteration cap without finishing?**
A: `hit_max_iterations` gets set on the state and it's surfaced on the dashboard per
review, so it's visible as a signal rather than a silent failure — you can look at how
often reviews are hitting the cap and decide whether to raise it, simplify the tool set,
or investigate a specific repo/diff that's making the loop thrash.

**Q: Why gpt-4o and not gpt-4o-mini, given the cost pressure you clearly cared about
(circuit breakers, per-call cost tracking)?**
A: We actually tried mini first for cost, then built the offline LLM-judge eval specifically
to check whether that was safe — it wasn't: `gpt-4o-mini` recall dropped to 50–67% with a
25–37.5% false-positive rate, versus `gpt-4o`'s 83.3%/16.7%. We reverted `analyze` and `fix`
back to `gpt-4o` based on that measurement, and kept `gpt-4o-mini` only for the conversation
classification node, where the task is a short question/disagreement/other classification,
not generation — cheap model, low-stakes task. The point for an interview: the model choice
was decided by evaluation data, not intuition, and reverted in production once the data
came in.

**Q: You later moved from OpenAI to Claude. How did you do that safely?**
A: Through the official Anthropic SDK, not an OpenAI-compatible shim — the tool loop is
different enough (`tool_use`/`tool_result` blocks, all tool results returned in one user
message, the assistant's `content` passed back unchanged) that faking it through a shim
hides bugs. `agent/llm_client.py` picks the provider (`LLM_PROVIDER`, else whichever key is
present) and maps the two roles: the strong model (`claude-opus-5-5`, effort medium) for
analyze/fix/judge, the fast one (`claude-haiku-5-5`) for classification. Opus calls also
use the server-side refusal fallback and prompt caching (each tool-loop iteration only
pays full price for what's new). Then the same offline eval decided whether it was a
regression — see section 8 for the numbers.

---

## 3. Safety: Verification Before Anything Ships

**Q: How do you make sure the AI doesn't propose a patch that breaks the code?**
A: Every staged patch goes through `verify` before it can go into a fix PR, and both checks
are *differential* — a patch is judged by what it changes, not by the file it lands in:
- **Lint**: the original and the patched file are both linted (ruff `E,F,S` / flake8 /
  eslint, JSON output) and the violations compared as a multiset keyed by (rule, message)
  — not line number, since a patch shifts every line below it. The patch fails only if it
  *adds* a violation.
- **Tests**: only the test files named for the patched module (`test_<stem>.py`) run,
  first on the original, then on the patched file. A test that was already failing isn't
  held against the patch; a newly failing one is.
The original content is always restored in a `finally`. Each patch records what actually
ran (`verify_ran`, e.g. `["ruff", "pytest 1 file(s)"]`), and the fix PR body lists it per
fix — so "verified" can never silently mean "nothing was checked".

**Q: Was it always differential? (good "bug I found in my own design" story)**
A: No — the first version linted the whole patched file and ran the whole test suite, and
it looked fine because in CI neither ruff nor pytest was installed, so every patch was
"verified" with nothing having run. On the hosted worker ruff *was* installed, and on a
demo PR every one of 3 correct fixes failed: the file had a `pickle.loads` (S301) the
patches didn't touch. So the same patches were 3/3 verified in CI and 0/3 on Railway —
both wrong for opposite reasons. Fix: the differential checks above, ruff/pytest added to
the agent's requirements, and `verify_ran` plus a trajectory check that fails any patch
marked verified with nothing run. Along the way: `--timeout=30` was passed to pytest
unconditionally, which is a usage error without `pytest-timeout` — now it's only passed
when the plugin is installed.

**Q: Why `sys.executable -m pytest` instead of just calling `pytest`?**
A: On a machine that has multiple Python projects each with their own venv, a bare
`pytest` resolves off `PATH`, which can pick up a different project's `pytest.exe` first —
that binary then runs against *this* workspace's dependencies and fails with a confusing,
unrelated error. Pinning to `sys.executable -m pytest` guarantees it's always this
process's own interpreter and environment. It's the kind of bug that only shows up on a
dev machine with several projects around, which is exactly why it needed a comment, not
just a fix.

**Q: The "scratch copy" claim in the README vs. what verify.py actually does — are those
the same thing?**
A: Functionally yes, mechanically it's simpler than a full copy: `verify` reads the real
file's original content into memory first, writes the patched content in place to lint
and test it, then restores the original content from memory in a `finally` block
regardless of outcome. So the *workspace* is what's temporarily mutated and always
restored — there's no separate directory copy. If asked to defend this: it's simpler and
faster than `shutil.copytree`-ing the whole workspace per patch, and the `finally` +
in-memory original gives the same safety guarantee (workspace always ends up unchanged)
without the I/O cost.

---

## 4. GitHub Integration, Auth & the Approve/Reject Flow

**Q: How does the bot open a fix PR and who is allowed to merge it?**
A: The bot never merges anything on its own. A fix PR gets a marker plus an
approval-prompt comment asking a human to reply `approve` or `reject`. That reply comes in
as an `issue_comment` webhook, handled by `handle_fix_pr_decision` in
`agent/nodes/fix_pr_decision.py`: it checks the comment isn't the bot's own, checks the PR
is actually one of the bot's fix PRs (not just any comment saying "approve"), and — this is
the important part — calls the real GitHub API (`has_write_access`) to check the
commenter's permission rather than trusting anything client-side. Only then does it merge
(squash) or close.

**Q: Why did you add GitHub App auth on top of a personal access token? What broke
without it?**
A: With a shared `GITHUB_TOKEN` PAT, the bot's GitHub identity *is* the token owner's
identity — so the "ignore the bot's own comment" check in `fix_pr_decision.py` would also
match a real human reviewer who happens to own that token, silently blocking them from
ever approving their own bot's fix PR. This was confirmed live before the App existed —
not a hypothetical. A GitHub App has a genuinely separate identity (`<slug>[bot]`), so
that collision goes away. It also removes the "configure a webhook on every new repo"
step — installing the App on a repo is enough, since the App's webhook already covers
every repo it's installed on. CI mode doesn't need any of this since GitHub Actions
already hands it a fresh scoped token per run.

**Q: How does the installation token get managed — do you fetch a new one per API call?**
A: No — GitHub App installation tokens are short-lived (~1 hour), and the worker process
is long-lived and handles many jobs against the same repo over its lifetime. So there's an
in-memory cache (`_installation_token_cache`) keyed by `repo_full_name`, storing the token
and its expiry; a cached token is reused as long as it has more than 5 minutes left,
otherwise it's refetched. Refetching per call would be both slow and would hammer
GitHub's token endpoint for no reason.

---

## 5. Memory & Learning From Reviewer Feedback

**Q: You say the bot "learns" from dismissed findings — how, concretely?**
A: Every issue gets a stable fingerprint (file + category + title, in
`agent/fingerprint.py`), embedded as an HTML comment marker on the PR comment
(`<!-- ai-review-fp:... -->`). A background scan (`scan_for_new_dismissals`) looks at the
bot's own review comments for a 👎 reaction that isn't yet recorded, and when it finds one,
records the fingerprint as dismissed in a JSON file (`memory.json`) committed to a
dedicated `ai-review-memory` git branch — chosen so the memory travels with the repo and
needs no separate database for CI-mode users who have no Postgres at all. The same
fingerprint is then never reported again. It also increments a per-author
`dismiss_counts` profile, which the `check_author_style` tool in the analyze loop can read
— so the agent can factor in "this author usually dismisses style nits" during its own
reasoning.

**Q: Why a git branch instead of just Postgres, given the hosted service already has a
database?**
A: CI mode has no database at all — it's meant to run with zero infrastructure — so the
memory has to live somewhere that exists in both modes. A git branch on the repo itself is
available either way, requires no extra service, and is naturally versioned/auditable
(you can see the memory's history in `git log`).

**Q: What's `search_semantic_memory` and why is it optional?**
A: It's an embedding-based search (`agent/pinecone_store.py`) over past findings and their
outcomes, so the agent can match "this looks like something like X we saw before" by
meaning rather than exact fingerprint match. It's optional and degrades gracefully — if
`PINECONE_API_KEY` isn't set, the tool is simply skipped rather than the agent erroring —
because Pinecone is a paid external dependency that most users of the CI-only mode
wouldn't want to be forced into.

---

## 6. Cost Control & Reliability

**Q: You have two separate cost caps — why two, not one?**
A: Because they guard against different failure modes. `MAX_COST_PER_REVIEW_USD`
(default $0.50) stops a *single* review's own tool-calling loop early — protects against
one huge diff or a chatty ReAct loop burning budget on its own. `DAILY_COST_CAP_USD`
(default $5.00) is a rolling 24h cap on total spend *across every repo* the hosted
deployment reviews — protects against the aggregate, e.g. many repos reviewing normally
but the sum still running away. Once the daily cap is hit, new reviews are skipped with an
explanation posted as a PR comment, not silently dropped — so a user isn't left wondering
why nothing happened.

**Q: How is per-call cost actually computed?**
A: `agent/llm_cost.py` computes the cost of each LLM call (OpenAI or Claude) from its token
usage and the model's per-token pricing — for Claude including prompt-cache writes (1.25x)
and reads (0.1x), and that's rolled up two ways: `cost_usd` per review (stored in
Postgres) and aggregated per repo via `/api/reviews/cost` for the dashboard.

**Q: What production bugs did you actually find and fix in this project? (good one to have
a real answer for)**
A: A few concrete ones from the commit history:
- Postgres was opening a new connection per call — switched to a connection pool
  ("critical 3/3" in the commit log), since per-call connections don't scale under load.
- RQ's default `Worker` forks a child process per job via `os.fork()`, which doesn't exist
  on Windows — `service/worker.py` picks `SimpleWorker` (in-process) on Windows and the
  normal forking `Worker` elsewhere, checked via `platform.system()`.
- `load_dotenv()` with no explicit path searches from the *calling file's* directory
  upward and stops at the first `.env` it finds — since `service/.env` exists, an
  unqualified call from `service/worker.py` would find that one and never reach the repo
  root's `.env`, silently dropping `OPENAI_API_KEY`/`GITHUB_TOKEN`. Fixed by loading both
  paths explicitly, root first.
- Queued jobs had no `job_timeout`, so a hung job could block the queue indefinitely —
  added an explicit timeout.
- **The model reviewed code it never saw.** The diff was hard-cut at 8,000 characters; on a
  PR whose first file was a workflow YAML, Claude saw only the YAML and reported "0
  issues" for the Python below it. Found it in the LangSmith trace (input was ~8K chars
  for a much bigger PR). Fix: `MAX_DIFF_CHARS` (default 100K), code files packed first,
  whole files dropped rather than cut mid-hunk, and the prompt lists omitted files so the
  agent can `read_file` them.
- **One fix applied four times.** Staged fixes were keyed by file, so with several fixes in
  one file each `apply_fix` overwrote the last and every issue got the same patch. Fix:
  match each fix to its issue by line proximity, each fix used at most once.
- **Fix PRs targeted the wrong branch** (main instead of the PR's own branch), so accepting
  a fix didn't update the PR being reviewed.
- **Railway outage**: the worker crash-looped on `redis.railway.internal: Name or service
  not known` — the Redis and Postgres services had no active deployment, so private DNS
  had nothing to resolve. Redeployed them; the lesson is a readiness check that covers
  Redis and the DB, not just "the API process is up".

These are good "tell me about a bug you fixed" answers because each one has a real, non-obvious
root cause you can explain in one or two sentences.

---

## 7. Structured Logging

**Q: Why replace `print()` with `logging`? What's the actual functional difference, not
just "best practice"?**
A: It's not just style — it fixes a real correctness gap. Python's `logging` module, if
never configured with a handler, silently drops `INFO`-level records by default (the
"no handlers" root logger only surfaces `WARNING`+). So before `agent/logging_config.py`
existed, `print()` was arguably *more* reliable than an unconfigured `logging` call in
this codebase, which is backwards for a hosted service where you need operational
visibility. `configure_logging()` sets up a real handler once (level controlled by
`LOG_LEVEL`, default `INFO`), called from both the worker and the web service, so
`logger.info(...)` calls actually get emitted, and — crucially — errors become
distinguishable from routine progress in the log stream, which `print()` never
distinguished in the first place.

---

## 8. Evaluation & Quality

**Q: How do you know the agent's review quality isn't silently regressing when you change
a prompt or swap a model?**
A: Two eval layers, both using the same LLM-as-judge (`eval/judge.py`), so they're
directly comparable:
- **Offline**: `eval/run_offline_eval.py` runs against a golden dataset of diffs with
  known expected issues, computing recall and false-positive rate. Runs in CI weekly plus
  on-demand — this is the eval that caught the `gpt-4o-mini` regression mentioned above.
- **Online**: a sampled fraction (`ONLINE_EVAL_SAMPLE_RATE`, default 0.15) of *real*
  production reviews is judged for plausibility, with no ground truth needed — this
  catches drift the golden dataset might not represent, from real-world diffs.

- **Trajectory** (`eval/trajectory_checks.py`): the two layers above only judge the
  *outcome* — which issues were reported. An agent can score well there while working
  badly. So the analyze node records every tool call (iteration, tool, args, error) plus
  which diff files reached the model, and eight deterministic checks run over that:
  every changed code file was seen (in the diff or via `read_file`), issues point at
  changed lines, every staged fix is claimed by an issue, no two patches carry the same
  edit, no identical tool call repeated (looping), no invented tool names, the run
  finished within its iteration/cost budget, and no patch is "verified" with nothing
  run. Each check is modeled on a real bug this project had (see section 6), they cost
  nothing to run, and they run on any saved state — golden case, CI run or production.

**Q: So how did Claude compare with GPT-4o?**
A: On the golden dataset (8 cases, 6 expected bugs): recall the same at 83.3% (5/6),
false-positive rate 16.7% → 9.1% (1 of 11 reported), all 8 trajectories passing, about
$0.23 of agent spend for the whole run. Two honest caveats to say before the interviewer
does: the dataset is small — one bug moves recall by ~17 points — and the judge changed
too (GPT-4o then, Claude Opus now), so part of the false-positive drop may be the judge.
The next step is a 20–30 case dataset scored by one fixed judge for both models.

**Q: Did the trajectory eval catch anything real?**
A: Building it surfaced that the offline eval sent `gpt-4o` to Claude locally (model names
resolved at import time, before `.env` was loaded). And the reviewer itself, reviewing the
PR that added the eval, found a real gap in it: a file whose diff was sent only partway
still counted as "seen". Fixed with a test.

**Q: Why not just eyeball a few reviews manually instead of building an eval harness?**
A: Manual spot-checking doesn't scale and doesn't give you a number to compare before/after
a change — the actual decision to revert `gpt-4o-mini` back to `gpt-4o` came directly from
comparing recall/false-positive numbers, not a vibe. An eval harness turns "does this
model change make things worse" into a measurable, CI-gated question instead of a guess
you find out about from user complaints.

---

## 9. Tracing & Observability

**Q: How do you debug a specific review that behaved oddly, in production, after the
fact?**
A: LangSmith tracing (`LANGCHAIN_TRACING_V2=true`) wraps every LLM call (`wrap_openai` /
`wrap_anthropic` — the latter needs `langsmith>=0.18`; 0.11 patched an API the Anthropic
SDK 2.x no longer has) and every graph node when enabled, in CI as well as hosted, and the trace URL is stored per review — so you can jump straight from
a row in the dashboard to the exact trace of that run: every tool call, every prompt, every
node's timing. That per-node timing is also what powers the dashboard's per-review latency
breakdown, without having to hand-instrument each node separately.

---

## 10. Dashboard (Next.js)

**Q: What does the dashboard actually show and why does it matter operationally?**
A: A repo selector, a review history table, and stat tiles for cost, latency,
false-positive rate, and eval quality, with a per-review node-latency breakdown on hover.
It reads the same `service/` FastAPI endpoints (`/api/reviews`, `/stats`, `/cost`, `/eval`,
`/latency`, `/repos`) that back the eval and cost-tracking work above — the dashboard is
really just a window onto data the service was already collecting for its own operational
needs (cost caps, eval sampling), not a separate reporting system bolted on afterward.

**Q: One of your recent commits is "show all GitHub App installed repos in the picker, not
just reviewed ones" — what was wrong before, and why?**
A: The repo picker was previously derived from repos that already had review rows in
Postgres — so a repo you'd just installed the App on (but hadn't triggered a review on
yet) was invisible in the dashboard, even though the service was already capable of
reviewing it. Fixed by sourcing the picker from the GitHub App's actual installed-repos
list instead of inferring it from review history, so a newly onboarded repo shows up
immediately instead of only after its first PR review completes.

---

## 11. Likely "So what would you do differently / what's the weakest part?" answers

Be ready with an honest answer here — interviewers probe this on purpose.
- The `verify` node mutates the real file in place (write patched → test → restore in
  `finally`) rather than a fully isolated copy; fine for a single-worker, single-job-at-a-time
  setup, but wouldn't be safe if the same workspace could be touched concurrently — a real
  scratch directory/copy would be a fix if reviews on the same repo ever needed to run
  concurrently.
- Cost caps are process-local counters, not a distributed rate limiter — fine for one
  worker, would need something like Redis-backed counters if the deployment scaled to
  multiple worker processes sharing the same daily cap.
- The eval dataset is small (8 cases) and synthetic: good for catching regressions, too
  small to rank models with confidence. Growing it from real reviewed PRs is the next step.
- Inline comments are deduplicated by exact body text, so a CI review and a hosted review
  of the same PR (worded differently) both post — dedupe should use the issue fingerprint.
- Fix PRs push to a branch in the base repo, so PRs from forks can't get one.
- Semantic memory (Pinecone) and LangSmith tracing are both optional/best-effort — good
  for graceful degradation, but means quality of "have we seen this before" reasoning is
  inconsistent across deployments depending on what's configured.

---

*Tip: agar interviewer deep dive kare kisi ek node par (analyze/verify/memory/auth), un
sections ko phir se padh lena — har jawab me ek concrete file/behavior quote kiya hai taaki
generic na lage.*

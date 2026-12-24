from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Category(str, Enum):
    SECURITY = "security"
    BUG = "bug"
    PERFORMANCE = "performance"
    STYLE = "style"


class Issue(BaseModel):
    file: str
    line_start: int
    line_end: int
    severity: Severity
    category: Category
    title: str = Field(max_length=80)
    description: str
    suggestion: str
    confidence: float = Field(ge=0, le=1)
    fixable: bool = True


class Patch(BaseModel):
    issue: Issue
    file: str
    original_snippet: str
    fixed_snippet: str
    commit_message: str
    verified: bool = False
    verify_error: Optional[str] = None
    # Which checks actually ran on this patch, e.g. ["ruff", "pytest 1 file(s)"].
    # Empty on a verified patch means nothing was available to check it.
    verify_ran: list[str] = Field(default_factory=list)
    # Checks deliberately not run because they would execute the PR's code
    # and that was not allowed (see AgentState.allow_code_execution).
    verify_skipped: list[str] = Field(default_factory=list)


class ReviewResult(BaseModel):
    issues: list[Issue] = Field(default_factory=list)
    patches: list[Patch] = Field(default_factory=list)
    summary: str = ""
    fix_branch: Optional[str] = None
    fix_pr_url: Optional[str] = None


class AgentState(BaseModel):
    diff: str = ""
    changed_files: list[str] = Field(default_factory=list)
    file_contents: dict[str, str] = Field(default_factory=dict)
    repo_lang: str = "mixed"
    issues: list[Issue] = Field(default_factory=list)
    patches: list[Patch] = Field(default_factory=list)
    verified_patches: list[Patch] = Field(default_factory=list)
    fix_branch: Optional[str] = None
    fix_pr_url: Optional[str] = None
    pr_number: int = 0
    head_sha: str = ""
    base_sha: str = ""
    head_branch: str = ""
    base_branch: str = ""
    repo_full_name: str = ""
    workspace: str = ""
    # Whether checks may execute code from the PR (tests, eslint, the
    # run_tests tool). True in CI mode, where the runner is throwaway and a
    # fork's PR gets no secrets; the hosted service decides per PR (see
    # service/jobs.py). agent/sandbox.py decides *how* such code runs.
    allow_code_execution: bool = True
    cost_usd: float = 0.0
    iteration_count: int = 0
    hit_max_iterations: bool = False
    hit_cost_cap: bool = False
    # What the analyze agent did, not just what it concluded -- read by the
    # trajectory eval (eval/trajectory_checks.py). One entry per tool call:
    # {"iteration", "tool", "args", "error"}.
    trajectory: list[dict] = Field(default_factory=list)
    diff_files_sent: list[str] = Field(default_factory=list)
    diff_files_omitted: list[str] = Field(default_factory=list)
    # apply_fix calls that staged a change no reported issue claimed.
    unmatched_fix_count: int = 0

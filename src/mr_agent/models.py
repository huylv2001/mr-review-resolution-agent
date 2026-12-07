from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class State(StrEnum):
    NEW = "NEW"
    TRIAGED = "TRIAGED"
    PLANNED = "PLANNED"
    IMPLEMENTING = "IMPLEMENTING"
    VALIDATING = "VALIDATING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    AWAITING_CI = "AWAITING_CI"
    DELIVERED = "DELIVERED"
    DONE = "DONE"
    ESCALATED = "ESCALATED"
    REJECTED = "REJECTED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


_S = State
TERMINAL = {_S.DONE, _S.REJECTED, _S.SKIPPED, _S.FAILED}
_FORWARD: dict[State, set[State]] = {
    _S.NEW: {_S.TRIAGED},
    _S.TRIAGED: {_S.PLANNED},
    _S.PLANNED: {_S.IMPLEMENTING},
    _S.IMPLEMENTING: {_S.VALIDATING},
    _S.VALIDATING: {_S.AWAITING_APPROVAL, _S.IMPLEMENTING, _S.APPROVED},  # retry / auto_deliver
    _S.AWAITING_APPROVAL: {_S.APPROVED, _S.REJECTED},
    _S.APPROVED: {_S.DELIVERED, _S.AWAITING_APPROVAL},  # back to approval when hashes no longer match
    _S.DELIVERED: {_S.AWAITING_CI, _S.DONE},
    _S.AWAITING_CI: {_S.DONE, _S.IMPLEMENTING},
    _S.ESCALATED: set(),
}
_ANY_NON_TERMINAL = {_S.ESCALATED, _S.SKIPPED, _S.FAILED, _S.TRIAGED}
ALLOWED: dict[State, set[State]] = {
    s: (set() if s in TERMINAL else (_FORWARD.get(s, set()) | (_ANY_NON_TERMINAL - {s})))
    for s in State
}


class Category(StrEnum):
    rename_typo = "rename_typo"
    null_check = "null_check"
    add_test = "add_test"
    small_refactor = "small_refactor"
    answer_question = "answer_question"
    skip = "skip"  # an agent skip is never a model answer (the plan schema omits it); the orchestrator assigns it
    other = "other"


@dataclass(frozen=True)
class User:
    id: int
    username: str
    bot: bool = False


@dataclass
class Note:
    id: int
    author: User
    body: str
    created_at: str
    system: bool = False


@dataclass
class Discussion:
    id: str
    resolvable: bool
    resolved: bool
    notes: list[Note]
    path: str | None
    line: int | None


@dataclass
class MergeRequest:
    project_id: int
    iid: int
    title: str
    source_branch: str
    target_branch: str
    state: str
    author_id: int
    sha: str
    web_url: str
    source_project_id: int | None = None  # differs from project_id for fork MRs
    merge_status: str = ""  # GitLab detailed_merge_status ("need_rebase", "conflict", ...); "" if unknown

    def __post_init__(self):
        if self.source_project_id is None:
            self.source_project_id = self.project_id


@dataclass
class Plan:
    kind: Literal["code_change", "question", "optional_suggestion", "unclear", "skip"]
    category: Category
    ui_signal: bool
    summary: str
    steps: list[str]
    files: list[str]
    draft_reply: str
    # A concrete, checkable test scenario for the comment (precondition, action, expected result before and after the
    # fix). The coder's regression test and the UI verifier both work from it. "" = an older plan or not applicable.
    scenario: str = ""


@dataclass
class ValidationReport:
    build_ok: bool
    tests_ok: bool
    flaky: bool
    lint_only: bool
    reviewer_verdict: Literal["resolves", "does_not_resolve", "unsure"]
    reviewer_notes: str
    diff: str
    lines_changed: int
    files_changed: list[str]
    violations: list[str]
    # Which checks actually ran: None = not applicable (a reply) or an older report, [] = applicable but no lint/build/test
    # command is configured (nothing verified the change), else the names of the checks that ran, e.g. ["lint", "test"].
    checks_run: list[str] | None = None
    # The regression test for the comment: {"status": added|not_possible|not_needed|undeclared, "files": [...],
    # "note": str, "proof": verified|not_reproducing|unverified|missing|None}. None = an older report or a reply.
    regression_test: dict | None = None


@dataclass
class Decision:
    action: Literal["auto_deliver", "require_approval", "escalate", "retry"]
    reasons: list[str]
    ui_change: bool


@dataclass
class Evidence:
    """One UI-verification result of one item on one built tip (see store.evidence_*)."""
    id: int
    item_id: int
    tip_sha: str
    platform: str
    status: str  # running | ok | not_reached | unavailable | error
    dir: str
    summary: str
    steps: list[str]
    pid: int | None
    started_at: float
    created_at: float


@dataclass
class WorkItem:
    id: int
    project_id: int
    mr_iid: int
    discussion_id: str
    last_note_id: int
    state: State
    plan: Plan | None = None
    report: ValidationReport | None = None
    decision: Decision | None = None
    attempts: int = 0
    commit_sha: str | None = None
    diff_hash: str | None = None
    reply_hash: str | None = None
    reply_text: str | None = None
    guidance: str | None = None
    base_sha: str = ""
    category: Category | None = None
    approved_sha: str | None = None
    comment_text: str | None = None  # the reviewer note that started this item (untrusted)
    comment_author: str | None = None

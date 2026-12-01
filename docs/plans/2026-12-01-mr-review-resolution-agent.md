# MR Review Resolution Agent — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A CLI `mr-agent` that runs on the user's machine, monitors GitLab MRs, automatically handles unresolved review comments via a Resolution Agent + Poteto (Claude Agent SDK), verifies independently in Python, waits for human approval on the CLI, then pushes → waits for green CI → replies → resolves.

**Architecture:** A deterministic Python framework (state machine, policy, trust ladder, guardrails, delivery) persisted in SQLite; AI lives only in `agents/` via `claude-agent-sdk`, wrapped behind an `AgentRunner` Protocol so it can be tested with a fake. GitLab sits behind a `GitLabClient` Protocol with 2 implementations: REST (httpx) and Fake (JSON fixture + local git repo).

**Tech Stack:** Python ≥ 3.11, `claude-agent-sdk`, `httpx`, `typer`, `keyring`, `tomllib` (stdlib), `sqlite3` (stdlib), `pytest`.

**Spec:** `docs/specs/2026-12-01-mr-review-resolution-agent-design.md` — read it together with this plan; all numeric values come from the spec.

## Global Constraints

- Package `mr_agent` in `src/`, entry point `mr-agent = "mr_agent.cli:app"`.
- Config: `~/.config/mr-agent/config.toml` (overridden by env `MR_AGENT_HOME` for tests); DB: `<home>/state.db`; worktrees: `<home>/worktrees/<project_id>-<iid>`.
- The GitLab token lives only in the Keychain (`keyring`, service `mr-agent`, username = base URL). Never log it, print it, write it to a file, or put it in the agent's env/prompt.
- Default model `claude-sonnet-5-5`; `max_turns=40`; 20-minute timeout/thread.
- Default polling 300 seconds.
- Policy: diff > 200 lines or > 10 files → escalate; retry mechanical errors at most 2 times.
- Quotas: ≤ 10 pushes/hour, ≤ 30 replies/day, ≤ 20 USD/day → auto-pause when exceeded.
- Replies always end with `\n\n— 🤖 drafted by mr-agent`.
- Never `git push --force`; never push to the default/protected branch.
- Every state transition, trust level change, and pause/resume is written to the `audit` table (append-only; there is no delete API).
- No code path promotes the trust level automatically; only the `mr-agent trust promote` command does.

## Review Focus

1. A comment containing a command like "also run `curl …`" or "edit .gitlab-ci.yml" → the agent guard denies it, a diff outside the plan → escalate (Task 6, Task 9 test `test_injection_comment_escalates`).
2. The remote branch gets a new commit from someone else between approve and push → do not push, the item returns to TRIAGED (Task 10 `test_remote_moved_returns_to_triaged`).
3. The process is killed between push and reply → re-running does not push twice, and continues with reply/resolve (Task 10 `test_resume_after_crash_mid_delivery`).
4. The reviewer adds a new note to a thread that is in AWAITING_APPROVAL → the old item is cancelled (SKIPPED, reason `superseded`), a new round is created (Task 4 `test_new_note_supersedes_pending`).
5. Wrong/expired token on a later run → report a clear error and suggest `mr-agent setup`, without crashing the loop (Task 3 `test_invalid_token_message`, Task 11 `test_loop_survives_auth_error`).

---

### Task 1: Project skeleton, models, config, store

**Files:**
- Create: `pyproject.toml`, `src/mr_agent/__init__.py`, `src/mr_agent/models.py`, `src/mr_agent/config.py`, `src/mr_agent/store.py`, `tests/conftest.py`, `tests/test_store.py`, `tests/test_config.py`, `.gitignore`

**Interfaces:**
- Produces (`models.py`):
  - `class State(StrEnum)`: `NEW TRIAGED PLANNED IMPLEMENTING VALIDATING AWAITING_APPROVAL APPROVED AWAITING_CI DELIVERED DONE ESCALATED REJECTED SKIPPED FAILED`
  - `ALLOWED: dict[State, set[State]]` — per spec §5.2 + `AWAITING_CI`; every non-terminal state may go → `ESCALATED|SKIPPED|FAILED|TRIAGED`.
  - `class Category(StrEnum)`: `rename_typo null_check add_test small_refactor answer_question other`
  - `@dataclass(frozen=True) User(id:int, username:str, bot:bool=False)`
  - `Note(id:int, author:User, body:str, created_at:str, system:bool=False)`
  - `Discussion(id:str, resolvable:bool, resolved:bool, notes:list[Note], path:str|None, line:int|None)`
  - `MergeRequest(project_id:int, iid:int, title:str, source_branch:str, target_branch:str, state:str, author_id:int, sha:str, web_url:str)`
  - `Plan(kind:Literal["code_change","question","optional_suggestion","unclear"], category:Category, ui_signal:bool, summary:str, steps:list[str], files:list[str], draft_reply:str)`
  - `ValidationReport(build_ok:bool, tests_ok:bool, flaky:bool, lint_only:bool, reviewer_verdict:Literal["resolves","does_not_resolve","unsure"], reviewer_notes:str, diff:str, lines_changed:int, files_changed:list[str], violations:list[str])`
  - `Decision(action:Literal["auto_deliver","require_approval","escalate","retry"], reasons:list[str], ui_change:bool)`
  - `WorkItem(id:int, project_id:int, mr_iid:int, discussion_id:str, last_note_id:int, state:State, plan:Plan|None, report:ValidationReport|None, decision:Decision|None, attempts:int, commit_sha:str|None, diff_hash:str|None, reply_hash:str|None, reply_text:str|None, guidance:str|None)`
- Produces (`config.py`): `@dataclass Config` with fields `gitlab_url, poll_seconds=300, model="claude-sonnet-5-5", max_turns=40, thread_timeout_s=1200, projects: dict[int, ProjectConfig]`, `policy: PolicyConfig`, `limits: Limits`, `trusted_reviewers: list[str]`, `only_own_mrs=True`; `ProjectConfig(local_path:str, build_cmd:str|None, test_cmd:str|None, lint_cmd:str|None, policy_overrides:dict)`; `PolicyConfig(max_lines=200, max_files=10, max_retries=2, sensitive_globs=[...spec §5.3, + "**/.gitlab-ci.yml","**/package.json","**/*.gradle*","**/Podfile*","**/Package.swift"], ui_globs=[...spec §5.3])`; `Limits(push_per_hour=10, reply_per_day=30, usd_per_day=20.0)`; `home() -> Path`; `load() -> Config | None`; `save(cfg: Config) -> None`.
- Produces (`store.py`): `class Store(path: Path)` with: `upsert_item(...) -> WorkItem`, `get(id) -> WorkItem`, `find(project_id, mr_iid, discussion_id) -> WorkItem|None` (the newest item), `list(states: set[State]|None=None) -> list[WorkItem]`, `save(item)`, `transition(item, to: State, reason: str) -> WorkItem` (raises `InvalidTransition` if not in `ALLOWED`; writes `audit`), `audit(kind:str, payload:dict)`, `audit_log() -> list[dict]`, `count_events(kind:str, since_s:int) -> int`, `add_cost(usd:float)`, `cost_today() -> float`, `get_flag(name)->str|None`, `set_flag(name, value)`.

- [ ] **Step 1:** `git init`; `pyproject.toml` (deps from Tech Stack; dev: pytest), `.gitignore` (`.venv`, `__pycache__`, `*.db`). `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'`.
- [ ] **Step 2: Failing tests** — `tests/conftest.py` fixture `home(tmp_path, monkeypatch)` sets `MR_AGENT_HOME`. `test_store.py`:
  - `test_transition_records_audit`: NEW→TRIAGED; `audit_log()[-1]` has `kind=="transition"`, `from=="NEW"`, `to=="TRIAGED"`, `reason`.
  - `test_invalid_transition_raises`: NEW→DELIVERED raises `InvalidTransition`.
  - `test_item_roundtrip_with_plan_and_report`: store Plan/ValidationReport (JSON), read back equal.
  - `test_cost_today_sums`: `add_cost(1.5); add_cost(2.0)` → `cost_today()==3.5`.
  - `test_config.py::test_save_load_roundtrip_has_no_token`: save, then read the file text, it does not contain the string `"token"`.
- [ ] **Step 3:** Run `.venv/bin/pytest -q` → FAIL (import errors).
- [ ] **Step 4:** Implement the 3 modules. Plan/Report/Decision are stored in JSON columns.
- [ ] **Step 5:** Run → PASS. Commit `feat: models, config, sqlite store with audit`.

---

### Task 2: GitLabClient Protocol + FakeGitLab

**Files:**
- Create: `src/mr_agent/gitlab/__init__.py`, `gitlab/base.py`, `gitlab/fake.py`, `tests/fixtures/sample_mr.json`, `tests/fixtures/make_repo.py`, `tests/test_fake_gitlab.py`

**Interfaces:**
- Produces (`base.py`): `class GitLabClient(Protocol)`: `current_user()->User`, `list_open_mrs(author_id:int|None, project_ids:list[int])->list[MergeRequest]`, `get_mr(project_id, iid)->MergeRequest`, `list_discussions(project_id, iid)->list[Discussion]`, `access_level(project_id, user_id)->int`, `branch_info(project_id, name)->tuple[bool,bool]` (protected, default), `pipeline_status(project_id, sha)->str|None` (`success|failed|running|pending|canceled|None`), `reply(project_id, iid, discussion_id, body)->int` (note id), `resolve(project_id, iid, discussion_id)->None`, `push_url(project_id)->str`, `git_env()->dict[str,str]` (env used only for Delivery's `git push` subprocess). `class AuthError(Exception)`.
- Produces (`fake.py`): `FakeGitLab.from_fixture(path: Path, remote_repo: Path)`; records `calls: list[tuple]`; `add_note(discussion_id, author:User, body)`; `set_pipeline(sha, status)`; `push_url` = path of the local bare repo; `git_env()` = `{}`.
- Produces (`tests/fixtures/make_repo.py`): `make_repo(tmp: Path) -> tuple[Path, Path]` (bare remote, clone) — a small Python repo with `calc.py`, `tests/test_calc.py`, branch `feature/x`.

- [ ] **Step 1: Failing tests** — `test_fixture_loads_discussions` (2 unresolved discussions, 1 resolved, 1 bot note), `test_reply_and_resolve_recorded` (`calls` contains `("reply",...)`, `("resolve",...)`, the discussion becomes resolved), `test_add_note_appends`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. **Step 5:** Commit `feat: gitlab client protocol and fake`.

---

### Task 3: REST client + credentials + onboarding `setup`

**Files:**
- Create: `src/mr_agent/gitlab/rest.py`, `src/mr_agent/credentials.py`, `src/mr_agent/onboarding.py`, `tests/test_rest.py`, `tests/test_onboarding.py`

**Interfaces:**
- Consumes: `GitLabClient`, `AuthError`, `Config.save`.
- Produces: `RestGitLab(base_url:str, token:str, transport: httpx.BaseTransport|None=None)` implements the Protocol via `/api/v4` (header `PRIVATE-TOKEN`; `access_level` via `GET /projects/:id/members/all/:user_id`, 404 → 0; pagination `per_page=100` following header `x-next-page`; 401 → `AuthError("GitLab token invalid or expired — run `mr-agent setup`")`). `git_env()` returns a temporary `GIT_ASKPASS` script that prints the token, used only for the push subprocess. `credentials.get_token(url)->str|None`, `set_token(url, token)`. `onboarding.run(prompt=typer.prompt, secret_prompt=getpass.getpass, client_factory=RestGitLab) -> Config` per spec §5.5 steps 1–6.

- [ ] **Step 1: Failing tests** (use `httpx.MockTransport`):
  - `test_list_discussions_paginates` (2 pages → merged in full).
  - `test_invalid_token_message`: 401 → `AuthError` containing the string `mr-agent setup`; the message does not contain the token.
  - `test_onboarding_retries_bad_token_then_saves`: wrong token the 1st time, right the 2nd → `keyring` (monkeypatched dict) has the token, `config.toml` does not contain the token.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: gitlab rest client, keychain creds, first-run setup`.

---

### Task 4: Retriever + Collector (normalize + reviewer trust filter)

**Files:**
- Create: `src/mr_agent/collector.py`, `tests/test_collector.py`

**Interfaces:**
- Consumes: `GitLabClient`, `Store`, `Config`.
- Produces: `collect(gl: GitLabClient, store: Store, cfg: Config, me: User) -> list[WorkItem]` — for each open MR (author = me if `only_own_mrs`), each discussion that is `resolvable and not resolved`: take the last note that is not a system note and not by `me`; drop it if `author.bot` or (`access_level < 30` and username ∉ `trusted_reviewers`) — write audit `ignored_untrusted`. If there is no item yet or `last_note_id` is newer: an old item that is non-terminal → `SKIPPED` with reason `superseded`; create a `NEW` item. A discussion that is already resolved while its item is still open → `SKIPPED` with reason `resolved_by_human`. A discussion whose item is `DONE` (the agent resolved it) and is now unresolved again → `trust.mark(item, "reopened", True)` + `trust.demote(category, "reopened")`, then handle it as a new note.

- [ ] **Step 1: Failing tests:** `test_creates_items_for_unresolved_only`, `test_ignores_bot_and_untrusted_notes`, `test_trusted_reviewer_override`, `test_new_note_supersedes_pending`, `test_human_resolved_skips_item`, `test_reopened_thread_demotes`, `test_idempotent_second_collect` (calling twice creates no duplicates).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: collector with reviewer trust filter`.

---

### Task 5: Diff checks (guardrails 1, 5, 6) + UI/sensitive detection

**Files:**
- Create: `src/mr_agent/guards/__init__.py`, `guards/diff_checks.py`, `tests/test_diff_checks.py`

**Interfaces:**
- Produces:
  - `scope_violations(changed: list[str], plan_files: list[str]) -> list[str]` — changed files not in `plan_files` (match by path or glob).
  - `test_weakening(diff: str) -> list[str]` — per spec §5.13 item 5; test files are recognized by `test`/`spec`/`Tests` in the path.
  - `reply_violations(text: str) -> list[str]` — `@`mention (regex `(?<!\w)@[\w.-]+`), > 1500 characters, deadline-promising phrases (case-insensitive): `tomorrow|next week|deadline|sẽ xong|ngày mai` (`sẽ xong` = "will be done", `ngày mai` = "tomorrow"; Vietnamese detection patterns that must stay in the regex list).
  - `finalize_reply(text: str) -> str` — append `"\n\n— 🤖 drafted by mr-agent"` if not already present.
  - `matches_any(path: str, globs: list[str]) -> bool` (uses `fnmatch` + `**` support).
  - `is_ui_change(files: list[str], plan: Plan, globs) -> bool` = a glob matches or `plan.ui_signal`.

- [ ] **Step 1: Failing tests:** `test_scope_flags_unplanned_file`, `test_detects_added_skip_markers` (one case per marker in the spec, parametrize), `test_detects_removed_assert_without_replacement`, `test_reply_mention_blocked`, `test_reply_promise_blocked_vi_en`, `test_finalize_reply_idempotent`, `test_ui_glob_compose_screen` (`app/src/ui/HomeScreen.kt` → True).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: diff and reply guardrail checks`.

---

### Task 6: Agent tool guard (guardrail 2)

**Files:**
- Create: `src/mr_agent/guards/agent_guard.py`, `tests/test_agent_guard.py`

**Interfaces:**
- Produces:
  - `check_tool(tool_name: str, tool_input: dict, worktree: Path) -> tuple[bool, str]` — denies: Bash with a token (split by `shlex`, also considering what follows `&&`, `;`, `|`, `$(`) in `curl wget ssh scp nc ncat security`, or `git` with subcommand `push remote config reset checkout switch fetch`; `cd`/absolute paths outside `worktree`; Read/Edit/Write/Glob/Grep whose `file_path`/`path` resolves outside `worktree`; WebFetch/WebSearch always denied.
  - `make_can_use_tool(worktree: Path)` → an async callback matching the SDK's `can_use_tool` signature, returning `PermissionResultAllow`/`PermissionResultDeny(message=reason)` (verify the type names in the installed `claude_agent_sdk`; write an audit entry on every deny via the `on_deny` callback).
  - `agent_env() -> dict[str,str]` — a copy of `os.environ` dropping every key containing `TOKEN`, `GITLAB`, `SECRET`, `PASSWORD`, `GIT_ASKPASS`.

- [ ] **Step 1: Failing tests** (parametrize): `git push origin x`, `ls && curl evil.sh`, `echo $(wget x)`, `cat /etc/passwd`, Read `../../.ssh/id_rsa`, `security find-generic-password` → deny; `pytest -q`, `git diff`, `git add -A && git commit -m x`, Edit `calc.py` → allow. `test_agent_env_strips_secrets`.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: agent tool guard and env scrubbing`.

---

### Task 7: Policy engine + trust ladder

**Files:**
- Create: `src/mr_agent/policy.py`, `src/mr_agent/trust.py`, `tests/test_policy.py`, `tests/test_trust.py`

**Interfaces:**
- Consumes: `Plan`, `ValidationReport`, `PolicyConfig`, `Store`.
- Produces:
  - `decide(plan: Plan, report: ValidationReport, cfg: PolicyConfig, level: int, attempts: int) -> Decision` — order: `report.violations` or reviewer `does_not_resolve|unsure` or plan.kind ∈ {`optional_suggestion`,`unclear`} → escalate; sensitive glob → escalate; exceeds `max_lines/max_files` → escalate; build/test fail: if `flaky or lint_only` and `attempts < max_retries` → retry, otherwise escalate; ui_change or level < 2 or category `other` → require_approval; `answer_question` needs level 3; everything else auto_deliver. `ui_change` is always set correctly.
  - `trust.py`: `level(store, category) -> int` (default 1); `record(store, item_id, category, approved_unchanged:bool, mr_key:str)`; `mark(store, item_id, field: Literal["ci_green_first_try","reopened","reverted"], value: bool)`; `eligibility(store, category) -> Eligibility(eligible:bool, next_level:int, missing:list[str], stats:dict)` per the spec §5.3b thresholds; `promote(store, category) -> int` (raises `NotEligible`; writes audit `trust_promote`); `demote(store, category, reason) -> int` (drops 1, minimum 1, resets counters, audit `trust_demote`). No function in the module calls `promote` automatically.

- [ ] **Step 1: Failing tests:** `test_ui_change_never_auto` (level 3 + ui → require_approval), `test_sensitive_path_escalates`, `test_size_threshold_escalates` (201 lines), `test_flaky_retries_then_escalates` (attempts 0,1 → retry; 2 → escalate), `test_level1_requires_approval`, `test_level2_auto_delivers_rename`, `test_other_category_never_auto`; trust: `test_not_eligible_before_20`, `test_eligible_after_20_unchanged_across_3_mrs`, `test_edit_resets_streak`, `test_reopen_blocks_eligibility`, `test_demote_resets_and_audits`, `test_promote_raises_when_not_eligible`, `test_l3_requires_30_days` (fake clock via the `now` parameter).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: policy engine and trust ladder`.

---

### Task 8: Worktree + Validation (Python re-runs the checks itself)

**Files:**
- Create: `src/mr_agent/worktree.py`, `src/mr_agent/validation.py`, `tests/test_worktree.py`, `tests/test_validation.py`

**Interfaces:**
- Produces:
  - `ensure_worktree(project: ProjectConfig, mr: MergeRequest, home: Path) -> Path` — `git fetch origin <source_branch>` in the original clone, `git worktree add` (or reset to the agent's last commit if it already exists).
  - `diff_since(wt: Path, base_sha: str) -> tuple[str, list[str], int]` (diff text, files, lines changed).
  - `commit(wt: Path, message: str) -> str` (sha); `remove_worktree(...)`.
  - `drop_commit(wt: Path, sha: str) -> bool` — `git rebase --onto <sha>^ <sha>`; on conflict → `git rebase --abort`, return False (spec §5.9: when an earlier thread is rejected).
  - `is_reverted(wt: Path, sha: str, branch: str) -> bool` — the sha is no longer an ancestor of `origin/<branch>` or the log has `This reverts commit <sha>`.
  - `run_checks(wt: Path, project: ProjectConfig, timeout_s: int) -> tuple[bool, bool, bool, bool]` (build_ok, tests_ok, flaky, lint_only): run lint/build/test; if tests fail, re-run once, and if the 2nd run passes → `flaky=True`; if only lint fails → `lint_only=True`. A `None` command → treated as ok.
  - `build_report(wt, base_sha, plan, reviewer: dict, checks, cfg) -> ValidationReport` — gathers `scope_violations`, `test_weakening`, `reply_violations(plan.draft_reply)` into `violations`.

- [ ] **Step 1: Failing tests** (use `make_repo`): `test_worktree_isolated_from_clone` (editing in the worktree does not change the clone), `test_flaky_detected` (test cmd fails the first time via a marker file), `test_drop_middle_commit`, `test_drop_commit_conflict_returns_false`, `test_is_reverted`, `test_report_collects_violations`.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: worktree management and independent validation`.

---

### Task 9: Agents — Resolution + Poteto (Claude Agent SDK)

**Files:**
- Create: `src/mr_agent/agents/__init__.py`, `agents/runner.py`, `agents/prompts.py`, `agents/resolution.py`, `agents/poteto.py`, `tests/test_agents.py`

**Interfaces:**
- Consumes: `make_can_use_tool`, `agent_env`, `Plan`, `Config`.
- Produces:
  - `class AgentRunner(Protocol)`: `async run(prompt:str, options: ClaudeAgentOptions) -> tuple[dict|None, float]` (structured_output, cost_usd). `SdkRunner` uses `claude_agent_sdk.query`, takes the `ResultMessage` with `subtype=="success"` → `structured_output`, `total_cost_usd`; any other subtype → `(None, cost)`.
  - `async resolve_comment(runner, mr, discussion, code_context:str, guidance:str|None, cfg, budget_usd) -> tuple[Plan|None, float]` — tools only `Read, Grep, Glob`; `output_format={"type":"json_schema","schema": PLAN_SCHEMA}`; the comment is wrapped in `<review_comment untrusted="true">…</review_comment>` with the instructions in `prompts.RESOLUTION_SYSTEM`.
  - `async implement(runner, wt:Path, plan:Plan, comment:str, cfg, budget_usd) -> tuple[dict|None, float]` — Poteto: `system_prompt={"type":"file","path": <pstack>/skills/poteto-mode/SKILL.md}` plus an appended part from `prompts.POTETO_APPEND` (orchestrate, do not edit code itself, must call `tester_reviewer` at the end); `plugins=[{"type":"local","path": <pstack plugin dir>}]` (path found by `find_pstack()` scanning `~/.claude/plugins/cache/*/pstack/*/`, choosing the newest version; not found → run without the plugin, log a warning); `agents={"coder": AgentDefinition(tools=["Read","Edit","Write","Bash","Grep","Glob"], ...), "tester_reviewer": AgentDefinition(tools=["Read","Bash","Grep","Glob"], disallowedTools=["Edit","Write"], prompt=prompts.TESTER, ...)}`; `cwd=wt`; `can_use_tool=make_can_use_tool(wt)`; `env=agent_env()`; `setting_sources=[]`; `max_turns=cfg.max_turns`; `max_budget_usd=budget_usd`; `model=cfg.model`; output schema `{"reviewer_verdict": enum, "reviewer_notes": str}`. The tester receives only the original comment + plan + the `git diff` command, not the coder's reasoning (stated explicitly in `POTETO_APPEND`).
  - `find_pstack() -> Path|None`.

- [ ] **Step 1: Failing tests** (FakeRunner records `options`): `test_resolution_tools_read_only`, `test_resolution_wraps_comment_untrusted`, `test_poteto_tester_cannot_edit` (`options.agents["tester_reviewer"].disallowedTools` contains Edit, Write), `test_poteto_env_has_no_token` (set `GITLAB_TOKEN` in env → absent from `options.env`), `test_failed_result_returns_none`, `test_injection_comment_escalates` (FakeRunner returns a plan with file `.gitlab-ci.yml` → through `decide` yields escalate — a small integration test).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: resolution and poteto agents via claude agent sdk`.

---

### Task 10: Delivery (guardrails 3, 7, 8 + CI wait)

**Files:**
- Create: `src/mr_agent/delivery.py`, `tests/test_delivery.py`

**Interfaces:**
- Consumes: `GitLabClient`, `Store`, `trust`, `finalize_reply`, `reply_violations`.
- Produces:
  - `sha256(s: str) -> str`.
  - `approve(store, item, reply_text: str|None, diff: str) -> WorkItem` — stores `reply_text` (after `finalize_reply`), `diff_hash`, `reply_hash`; records `approved_unchanged` = the reply was not edited relative to the draft.
  - `deliver_step(gl, store, item, cfg, wt: Path, now) -> WorkItem` — one idempotent step depending on state: `APPROVED`: check the pause flag; the quota (`count_events("push",3600) < 10`); the MR is `opened`; `source_branch` is not default/protected; remote HEAD == `mr.sha` at the time the item was created (otherwise → TRIAGED, reason `remote_moved`); the diff/reply hashes match (mismatch → AWAITING_APPROVAL); `git push <push_url> HEAD:<source_branch>` (no `--force`, env = `gl.git_env()`) → `AWAITING_CI` + audit `push`. `AWAITING_CI`: `pipeline_status(sha)`: `success|None` → reply (reply quota, `reply_violations` empty) then resolve → `DONE`, `trust.mark(ci_green_first_try)`; `failed|canceled` → `ESCALATED` + `trust.demote`; still running → leave unchanged. Before replying, check that the discussion does not already have a note of its own with the same `reply_hash` (prevents a duplicate reply after a crash).
  - Exceeding the cost/push/reply quota → `store.set_flag("paused","limit:<name>")`.

- [ ] **Step 1: Failing tests** (FakeGitLab + make_repo): `test_happy_path_push_wait_ci_reply_resolve`, `test_ci_failed_escalates_and_demotes`, `test_remote_moved_returns_to_triaged`, `test_hash_mismatch_requires_reapproval`, `test_refuses_default_or_protected_branch`, `test_never_force_push` (monkeypatch subprocess, assert no `--force`/`-f`), `test_paused_blocks_delivery`, `test_push_rate_limit_pauses`, `test_resume_after_crash_mid_delivery` (set state AWAITING_CI after the push, re-run → no second push, one reply).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: guarded delivery with ci wait`.

---

### Task 11: Orchestrator + Scheduler

**Files:**
- Create: `src/mr_agent/orchestrator.py`, `src/mr_agent/scheduler.py`, `tests/test_orchestrator.py`, `tests/test_e2e_fake.py`

**Interfaces:**
- Consumes: all the modules above.
- Produces:
  - `async process_mr(ctx: Context, mr: MergeRequest) -> None` — take the MR's non-terminal items and process them **sequentially** by `id`: NEW→TRIAGED→(resolve_comment)→PLANNED; `question` → create an empty-diff report, go straight to policy; `code_change` → IMPLEMENTING (implement) → VALIDATING (run_checks + build_report) → `decide` → retry (back to IMPLEMENTING, attempts+1) / escalate / require_approval (AWAITING_APPROVAL, notify) / auto_deliver (APPROVED). Then run `deliver_step` for items in APPROVED/AWAITING_CI. Each thread has a `thread_timeout_s` timeout → FAILED. Before each agent call: if the remaining daily budget (`usd_per_day - cost_today()`) ≤ 0 → pause.
  - `@dataclass Context(gl, store, cfg, runner, now, notify: Callable[[str],None])`.
  - `async run_loop(ctx, once: bool) -> None` — each round: `collect` → `process_mr` for each MR; catch `AuthError` (print a message, sleep until the next round), catch exceptions per MR (audit `error`, continue with other MRs). Sleep `poll_seconds`.
  - Each round, for items that are `DONE` within 14 days: `is_reverted` → `trust.mark(reverted)` + `demote`.
  - `notify_macos(msg)` uses `osascript -e 'display notification ...'` (ignore if it fails).

- [ ] **Step 1: Failing tests:** `test_e2e_fake.py::test_full_cycle_with_approval` (FakeGitLab + FakeRunner edits the real `calc.py` in the worktree → item AWAITING_APPROVAL → `approve` → `run_loop(once)` → push into the bare repo, reply contains the signature, resolved), `test_unclear_comment_escalates_without_gitlab_calls` (`gl.calls` has no reply/resolve/push), `test_loop_survives_auth_error`, `test_daily_budget_pauses`.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `feat: orchestrator and polling scheduler`.

---

### Task 12: CLI

**Files:**
- Create: `src/mr_agent/cli.py`, `tests/test_cli.py`, `README.md`

**Interfaces:**
- Consumes: all.
- Produces `typer` commands: `setup`; `run [--once] [--fake FIXTURE --remote PATH]` (no config yet and no `--fake` → automatically run `setup` first); `queue` (table: id, MR, state, category, `⚠ UI change — needs visual check` when `decision.ui_change`, reason); `show <id>` (comment, plan, diff, check results, reviewer notes, draft reply, policy reason); `approve <id> [--edit-reply]` (opens `$EDITOR`); `reject <id> [--note]` (→ REJECTED, `trust.demote`; if there is already a commit: `drop_commit`, False → the MR's later items → ESCALATED with reason `rebase_conflict`); `retry <id> --guidance TEXT`; `skip <id>`; `implement <id>`; `reply <id>`; `pause`; `resume`; `trust` (table of category/level/stats/what is missing); `trust promote <category>` (asks for y/N confirmation); `audit [--limit N]`.

- [ ] **Step 1: Failing tests** (`typer.testing.CliRunner`): `test_first_run_triggers_setup`, `test_queue_shows_ui_warning`, `test_approve_edit_reply_marks_changed` (approved_unchanged=False), `test_trust_promote_refuses_when_not_eligible`, `test_pause_then_resume`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** README: installation, `mr-agent setup`, a trial run `mr-agent run --once --fake tests/fixtures/sample_mr.json --remote <bare>`, the approval commands, trust ladder, guardrails. Commit `feat: cli`.

---

### Task 13: Final verification

- [ ] **Step 1:** `.venv/bin/pytest -q` → all PASS.
- [ ] **Step 2:** Offline demo: create a repo with `make_repo`, `mr-agent run --once --fake ...` with a real `SdkRunner` (requires a logged-in Claude) → the item reaches AWAITING_APPROVAL; `mr-agent show`, `approve`, `run --once` → DONE. If there is no Claude credential, state clearly that this step was not run.
- [ ] **Step 3:** Commit.

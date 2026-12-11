import pytest

from mr_agent.config import PolicyConfig
from mr_agent.models import Category, Plan, ValidationReport
from mr_agent.policy import decide


def plan(kind="code_change", category=Category.rename_typo, ui=False):
    return Plan(kind=kind, category=category, ui_signal=ui, summary="s", steps=[], files=["a.py"], draft_reply="r")


def report(**kw):
    d = dict(build_ok=True, tests_ok=True, flaky=False, lint_only=False, reviewer_verdict="resolves",
             reviewer_notes="", diff="", lines_changed=5, files_changed=["src/a.py"], violations=[])
    d.update(kw)
    return ValidationReport(**d)


CFG = PolicyConfig()


def test_ui_change_never_auto():
    d = decide(plan(), report(files_changed=["app/LoginView.swift"]), CFG, 3, 0)
    assert d.action == "require_approval" and d.ui_change is True
    d = decide(plan(ui=True), report(), CFG, 3, 0)
    assert d.action == "require_approval" and d.ui_change is True


def test_sensitive_path_escalates():
    d = decide(plan(), report(files_changed=["db/migrations/001.sql"]), CFG, 3, 0)
    assert d.action == "escalate" and d.ui_change is False


def test_size_threshold_escalates():
    assert decide(plan(), report(lines_changed=201), CFG, 3, 0).action == "escalate"
    assert decide(plan(), report(lines_changed=200), CFG, 3, 0).action == "auto_deliver"
    files = [f"src/f{i}.py" for i in range(11)]
    assert decide(plan(), report(files_changed=files), CFG, 3, 0).action == "escalate"


def test_flaky_retries_then_escalates():
    r = report(tests_ok=False, flaky=True)
    assert decide(plan(), r, CFG, 2, 0).action == "retry"
    assert decide(plan(), r, CFG, 2, 1).action == "retry"
    assert decide(plan(), r, CFG, 2, 2).action == "escalate"
    assert decide(plan(), report(build_ok=False, lint_only=True), CFG, 2, 0).action == "retry"
    assert decide(plan(), report(build_ok=False), CFG, 2, 0).action == "escalate"


def test_escalate_conditions():
    assert decide(plan(), report(violations=["x"]), CFG, 3, 0).action == "escalate"
    assert decide(plan(), report(reviewer_verdict="does_not_resolve"), CFG, 3, 0).action == "escalate"
    assert decide(plan(), report(reviewer_verdict="unsure"), CFG, 3, 0).action == "escalate"
    assert decide(plan(kind="optional_suggestion"), report(), CFG, 3, 0).action == "escalate"
    assert decide(plan(kind="unclear"), report(), CFG, 3, 0).action == "escalate"


def test_level1_requires_approval():
    d = decide(plan(), report(), CFG, 1, 0)
    assert d.action == "require_approval" and d.ui_change is False


def test_level2_auto_delivers_rename():
    assert decide(plan(), report(), CFG, 2, 0).action == "auto_deliver"


def test_other_category_never_auto():
    assert decide(plan(category=Category.other), report(), CFG, 3, 0).action == "require_approval"


def test_answer_question_needs_level_3():
    p = plan(kind="question", category=Category.answer_question)
    assert decide(p, report(), CFG, 2, 0).action == "require_approval"
    assert decide(p, report(), CFG, 3, 0).action == "auto_deliver"


# --- I3: the plan kind decides which trust applies ---

def test_question_needs_level_3_whatever_its_category():
    p = plan(kind="question", category=Category.other)
    assert decide(p, report(), CFG, 2, 0).action == "require_approval"


def test_inconsistent_plans_escalate():
    for kind, cat in (("code_change", Category.answer_question), ("question", Category.rename_typo),
                      ("question", Category.null_check), ("question", Category.add_test),
                      ("question", Category.small_refactor)):
        d = decide(plan(kind=kind, category=cat), report(), CFG, 3, 0)
        assert d.action == "escalate" and "inconsistent plan" in d.reasons[0], (kind, cat)


def test_trust_category():
    from mr_agent.policy import trust_category
    assert trust_category(plan(kind="question", category=Category.other)) == Category.answer_question
    assert trust_category(plan()) == Category.rename_typo


# --- no checks configured is not success ---

def test_a_code_change_with_no_checks_needs_approval_even_at_level_2():
    d = decide(plan(), report(checks_run=[]), CFG, 2, 0)
    assert d.action == "require_approval" and "no lint/build/test command is configured" in d.reasons[0]


def test_the_same_change_with_a_check_auto_delivers_at_level_2():
    assert decide(plan(), report(checks_run=["test"]), CFG, 2, 0).action == "auto_deliver"


def test_require_checks_false_allows_auto_delivery_without_checks():
    assert decide(plan(), report(checks_run=[]), PolicyConfig(require_checks=False), 2, 0).action == "auto_deliver"


def test_reports_without_checks_information_are_not_affected():
    assert decide(plan(), report(), CFG, 2, 0).action == "auto_deliver"  # None: older report or not applicable


def test_a_question_is_not_a_code_change_so_checks_do_not_apply():
    q = plan(kind="question", category=Category.answer_question)
    assert decide(q, report(checks_run=[]), CFG, 3, 0).action == "auto_deliver"


def test_the_no_checks_reason_shows_before_the_trust_level_reason():
    d = decide(plan(), report(checks_run=[]), CFG, 1, 0)
    assert d.action == "require_approval" and "no lint/build/test command" in d.reasons[0]


def test_ui_and_other_keep_their_own_reasons_first():
    ui = decide(plan(), report(files_changed=["app/LoginView.swift"], checks_run=[]), CFG, 3, 0)
    assert "UI change" in ui.reasons[0]
    other = decide(plan(category=Category.other), report(checks_run=[]), CFG, 3, 0)
    assert "other" in other.reasons[0]


def skip_plan(category=Category.skip, files=None):
    return Plan(kind="skip", category=category, ui_signal=False, summary="s" * 30, steps=[],
                files=files or [], draft_reply="reason")


def test_skip_needs_approval_below_level_2():
    d = decide(skip_plan(), report(lines_changed=0, files_changed=[]), CFG, 1, 0)
    assert d.action == "require_approval" and "skip" in d.reasons[0]


def test_skip_is_delivered_from_level_2():
    d = decide(skip_plan(), report(lines_changed=0, files_changed=[]), CFG, 2, 0)
    assert d.action == "auto_deliver"


def test_skip_with_violations_escalates():
    r = report(lines_changed=0, files_changed=[], violations=["reply mentions someone"])
    assert decide(skip_plan(), r, CFG, 3, 0).action == "escalate"


def test_skip_with_a_code_category_is_inconsistent():
    d = decide(skip_plan(category=Category.rename_typo), report(lines_changed=0, files_changed=[]), CFG, 3, 0)
    assert d.action == "escalate" and "inconsistent" in d.reasons[0]


def test_code_change_with_the_skip_category_is_inconsistent():
    d = decide(plan(category=Category.skip), report(), CFG, 3, 0)
    assert d.action == "escalate" and "inconsistent" in d.reasons[0]


def test_trust_category_of_a_skip_is_skip():
    from mr_agent.policy import trust_category
    assert trust_category(skip_plan(category=Category.other)) == Category.skip


# --- ui_signal_auto_lines: a UI flag raised only by the model (no ui_globs file) may be auto-delivered ---

SIGNAL_CFG = PolicyConfig(ui_signal_auto_lines=20)


def test_model_only_ui_signal_stays_gated_by_default():
    d = decide(plan(ui=True), report(), CFG, 3, 0)
    assert d.action == "require_approval" and d.ui_change is True


def test_model_only_ui_signal_auto_delivers_at_level2_when_small():
    d = decide(plan(ui=True), report(lines_changed=20), SIGNAL_CFG, 2, 0)
    assert d.action == "auto_deliver" and d.ui_change is True


@pytest.mark.parametrize("level,lines", [(1, 5), (2, 21)])
def test_model_only_ui_signal_needs_level2_and_a_small_diff(level, lines):
    d = decide(plan(ui=True), report(lines_changed=lines), SIGNAL_CFG, level, 0)
    assert d.action == "require_approval"


def test_ui_glob_file_is_always_gated_even_with_the_signal_setting():
    d = decide(plan(ui=True), report(files_changed=["app/LoginView.swift"], lines_changed=1), SIGNAL_CFG, 3, 0)
    assert d.action == "require_approval" and d.ui_change is True
    d = decide(plan(), report(files_changed=["app/LoginView.swift"], lines_changed=1), SIGNAL_CFG, 3, 0)
    assert d.action == "require_approval"


def test_ui_signal_setting_does_not_lift_other_gates():
    assert decide(plan(category=Category.other, ui=True), report(), SIGNAL_CFG, 3, 0).action == "require_approval"
    assert decide(plan(ui=True), report(tests_ok=False), SIGNAL_CFG, 3, 0).action == "escalate"
    assert decide(plan(ui=True), report(violations=["x"]), SIGNAL_CFG, 3, 0).action == "escalate"
    assert decide(plan(kind="question", category=Category.answer_question, ui=True), report(), SIGNAL_CFG, 2, 0
                  ).action == "require_approval"

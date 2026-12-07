"""Policy engine (spec §5.3): decides what happens to a validated work item."""
from mr_agent.config import PolicyConfig
from mr_agent.guards.diff_checks import is_ui_change, matches_any
from mr_agent.models import Category, Decision, Plan, ValidationReport

CODE_CATEGORIES = {Category.rename_typo, Category.null_check, Category.add_test, Category.small_refactor}


def trust_category(plan: Plan) -> Category:
    """The category whose trust level governs the plan: a question is always answer_question, a skip is always skip."""
    if plan.kind == "skip":
        return Category.skip
    return Category.answer_question if plan.kind == "question" else plan.category


def decide(plan: Plan, report: ValidationReport, cfg: PolicyConfig, level: int, attempts: int) -> Decision:
    ui = is_ui_change(report.files_changed, plan, cfg.ui_globs)

    def out(action: str, *reasons: str) -> Decision:
        return Decision(action=action, reasons=list(reasons), ui_change=ui)

    if (plan.kind == "code_change" and plan.category in (Category.answer_question, Category.skip)
            or plan.kind == "question" and plan.category in CODE_CATEGORIES
            or plan.kind == "skip" and plan.category != Category.skip):
        return out("escalate", f"inconsistent plan: {plan.kind} with category {str(plan.category)}")
    if report.violations:
        return out("escalate", *report.violations)
    if report.reviewer_verdict in ("does_not_resolve", "unsure"):
        return out("escalate", f"reviewer verdict: {report.reviewer_verdict}")
    if plan.kind in ("optional_suggestion", "unclear"):
        return out("escalate", f"plan kind: {plan.kind}")

    sensitive = [f for f in report.files_changed if matches_any(f, cfg.sensitive_globs)]
    if sensitive:
        return out("escalate", f"sensitive paths touched: {', '.join(sensitive)}")
    if report.lines_changed > cfg.max_lines or len(report.files_changed) > cfg.max_files:
        return out("escalate", f"diff too large ({report.lines_changed} lines, {len(report.files_changed)} files)")

    if not (report.build_ok and report.tests_ok):
        if (report.flaky or report.lint_only) and attempts < cfg.max_retries:
            return out("retry", f"mechanical failure, attempt {attempts + 1} of {cfg.max_retries}")
        return out("escalate", "build/test failure")

    if ui:
        return out("require_approval", "UI change - needs visual check")
    if plan.category == Category.other:
        return out("require_approval", "category 'other' is never auto-delivered")
    if plan.kind == "code_change" and cfg.require_checks and report.checks_run == []:
        return out("require_approval", "no lint/build/test command is configured for this project: "
                                       "nothing verified the change")
    if plan.kind == "skip":  # a model-written reason: posted only after approval, or once `skip` earned level 2
        if level < 2:
            return out("require_approval", f"trust level {level} for skip")
        return out("auto_deliver", f"trust level {level} for skip")
    if level < 2:
        return out("require_approval", f"trust level {level} for {plan.category.value}")
    if plan.kind == "question" and level < 3:
        return out("require_approval", "answer_question needs trust level 3")
    return out("auto_deliver", f"trust level {level} for {plan.category.value}")

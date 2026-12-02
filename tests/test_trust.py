import pytest

from mr_agent import trust
from mr_agent.models import Category
from mr_agent.store import Store

DAY = 86400.0
CAT = Category.rename_typo.value
T0 = 1_000_000.0


@pytest.fixture
def store(home):
    return Store(home / "state.db")


def fill(store, n, start_id=1, mrs=3, t0=T0, step=60.0, ci=True, cat=CAT):
    for i in range(n):
        item = start_id + i
        trust.record(store, item, cat, True, f"mr{i % mrs}", now=t0 + i * step)
        if ci is not None:  # None = no CI evidence at all (unknown)
            trust.mark(store, item, "ci_green_first_try", ci)


def test_default_level_is_1(store):
    assert trust.level(store, CAT) == 1


def test_not_eligible_before_20(store):
    fill(store, 19)
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert not e.eligible and e.next_level == 2 and e.missing
    assert e.stats["streak"] == 19


def test_eligible_after_20_unchanged_across_3_mrs(store):
    fill(store, 20)
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert e.eligible and e.missing == []


def test_needs_3_distinct_mrs(store):
    fill(store, 20, mrs=2)
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert not e.eligible and any("MR" in m for m in e.missing)


def test_edit_resets_streak(store):
    fill(store, 15)
    trust.record(store, 100, CAT, False, "mr9", now=T0 + 10_000)
    fill(store, 5, start_id=200, t0=T0 + 20_000)
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert not e.eligible and e.stats["streak"] == 5


def test_reopen_blocks_eligibility(store):
    fill(store, 21)
    trust.mark(store, 5, "reopened", True)
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert not e.eligible
    assert any("reopen" in m for m in e.missing)


def test_low_ci_rate_blocks(store):
    fill(store, 20)
    trust.mark(store, 3, "ci_green_first_try", False)
    trust.mark(store, 4, "ci_green_first_try", False)
    assert not trust.eligibility(store, CAT, now=T0 + DAY).eligible


def test_other_never_eligible(store):
    fill(store, 25, cat="other")
    e = trust.eligibility(store, "other", now=T0 + DAY)
    assert not e.eligible and e.missing == ["category 'other' is never promoted"]


def test_promote_raises_when_not_eligible(store):
    fill(store, 5)
    with pytest.raises(trust.NotEligible):
        trust.promote(store, CAT, now=T0 + DAY)
    assert trust.level(store, CAT) == 1


def test_promote_audits_and_resets_streak(store):
    fill(store, 20)
    assert trust.promote(store, CAT, now=T0 + DAY) == 2
    assert trust.level(store, CAT) == 2
    assert store.audit_log()[-1]["kind"] == "trust_promote"
    assert trust.eligibility(store, CAT, now=T0 + DAY).stats["streak"] == 0


def test_demote_resets_and_audits(store):
    fill(store, 20)
    trust.promote(store, CAT, now=T0 + DAY)
    assert trust.demote(store, CAT, "user edited diff", now=T0 + 2 * DAY) == 1
    entry = store.audit_log()[-1]
    assert entry["kind"] == "trust_demote" and entry["reason"] == "user edited diff"
    assert trust.eligibility(store, CAT, now=T0 + 2 * DAY).stats["streak"] == 0
    assert trust.demote(store, CAT, "again", now=T0 + 3 * DAY) == 1  # floor at 1


def test_l3_requires_30_days(store):
    fill(store, 20)
    trust.promote(store, CAT, now=T0 + DAY)
    start = T0 + 2 * DAY
    fill(store, 50, start_id=1000, t0=start, step=3600.0)  # spans ~2 days
    e = trust.eligibility(store, CAT, now=start + 3 * DAY)
    assert e.next_level == 3 and not e.eligible
    assert any("30 days" in m for m in e.missing)
    e = trust.eligibility(store, CAT, now=start + 31 * DAY)
    assert not e.eligible  # span is measured across counted tasks, not to now
    fill(store, 50, start_id=2000, t0=start + 31 * DAY, step=3600.0)
    e = trust.eligibility(store, CAT, now=start + 33 * DAY)
    assert e.eligible
    assert trust.promote(store, CAT, now=start + 33 * DAY) == 3


def test_answer_question_can_be_promoted_without_ci_data(store):
    fill(store, 20, cat="answer_question", ci=None)  # a reply has no CI to run
    e = trust.eligibility(store, "answer_question", now=T0 + DAY)
    assert e.eligible and e.missing == []


def test_a_code_category_still_needs_ci_data(store):
    fill(store, 20, ci=None)
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert not e.eligible and any("CI" in m for m in e.missing)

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


# --- evidence source: who approved ---

def _source(store, item_id):
    return store.conn.execute("SELECT source FROM trust_evidence WHERE item_id=?", (item_id,)).fetchone()[0]


def test_record_stores_the_source_and_defaults_to_human(store):
    trust.record(store, 1, CAT, True, "mr1", now=T0)
    trust.record(store, 2, CAT, True, "mr2", now=T0 + 1, source="auto")
    assert (_source(store, 1), _source(store, 2)) == ("human", "auto")


def test_auto_rows_do_not_extend_the_streak(store):
    fill(store, 10)
    for i in range(10):
        trust.record(store, 100 + i, CAT, True, f"mr{i % 3}", now=T0 + 10_000 + i, source="auto")
        trust.mark(store, 100 + i, "ci_green_first_try", True)
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert e.stats["streak"] == 10 and not e.eligible


def test_auto_rows_neither_extend_nor_break_a_clean_streak(store):
    fill(store, 20)
    for i in range(5):  # newer than every human row, so the loop meets them first
        trust.record(store, 100 + i, CAT, True, "mr0", now=T0 + 10_000 + i, source="auto")
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert e.eligible and e.stats["streak"] == 20 and e.stats["auto_delivered"] == 5


def test_a_reopened_or_reverted_auto_row_breaks_the_streak(store):
    fill(store, 20)
    trust.record(store, 100, CAT, True, "mr0", now=T0 + 10_000, source="auto")
    trust.mark(store, 100, "reopened", True)  # the unreviewed work turned out wrong
    e = trust.eligibility(store, CAT, now=T0 + DAY)
    assert not e.eligible and e.stats["streak"] == 0


def test_an_edited_auto_row_breaks_the_streak(store):
    fill(store, 20)
    trust.record(store, 100, CAT, False, "mr0", now=T0 + 10_000, source="auto")
    assert trust.eligibility(store, CAT, now=T0 + DAY).stats["streak"] == 0


def test_stats_report_zero_auto_delivered_when_there_are_none(store):
    fill(store, 3)
    assert trust.eligibility(store, CAT, now=T0 + DAY).stats["auto_delivered"] == 0


def test_a_database_without_the_source_column_is_migrated(store):
    store.conn.executescript("""
        CREATE TABLE trust_evidence (item_id INTEGER PRIMARY KEY, category TEXT NOT NULL, mr_key TEXT NOT NULL,
          approved_unchanged INTEGER NOT NULL, ci_green_first_try INTEGER, reopened INTEGER, reverted INTEGER,
          created_at REAL NOT NULL);
        INSERT INTO trust_evidence VALUES (1, 'rename_typo', 'mr1', 1, 1, NULL, NULL, 1000000.0);""")
    e = trust.eligibility(store, CAT, now=T0 + DAY)  # opens the table and migrates it
    assert e.stats["streak"] == 1 and _source(store, 1) == "human"
    trust.record(store, 2, CAT, True, "mr2", now=T0 + 5, source="auto")  # and the new column is writable
    assert _source(store, 2) == "auto"


def test_skip_can_be_promoted_without_ci_data(store):
    fill(store, 20, cat="skip", ci=None)  # a skip is a reply: there is no CI to run
    e = trust.eligibility(store, "skip", now=T0 + DAY)
    assert e.eligible and e.missing == []


def test_floor_is_the_level_of_a_category_with_no_stored_level(store):
    assert trust.level(store, CAT, floor=2) == 2
    assert trust.level(store, CAT, floor=1) == 1


def test_a_demotion_sticks_under_the_floor(store):
    assert trust.demote(store, CAT, "rejected", now=T0) == 1
    assert trust.level(store, CAT, floor=2) == 1  # the stored level wins: the floor does not undo a demotion
    assert trust.level(store, Category.null_check.value, floor=2) == 2  # other categories keep the floor

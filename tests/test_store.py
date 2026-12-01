import pytest

from mr_agent.models import Category, Plan, State, ValidationReport
from mr_agent.store import InvalidTransition, Store


@pytest.fixture
def store(home):
    return Store(home / "state.db")


def new_item(store):
    return store.upsert_item(project_id=1, mr_iid=2, discussion_id="d1", last_note_id=10, base_sha="abc")


def test_transition_records_audit(store):
    item = store.transition(new_item(store), State.TRIAGED, "triaged ok")
    assert item.state == State.TRIAGED
    entry = store.audit_log()[-1]
    assert entry["kind"] == "transition"
    assert entry["from"] == "NEW" and entry["to"] == "TRIAGED"
    assert entry["reason"] == "triaged ok"


def test_invalid_transition_raises(store):
    with pytest.raises(InvalidTransition):
        store.transition(new_item(store), State.DELIVERED, "nope")


def test_item_roundtrip_with_plan_and_report(store):
    item = new_item(store)
    item.plan = Plan("code_change", Category.null_check, False, "s", ["a"], ["f.py"], "reply")
    item.report = ValidationReport(True, True, False, False, "resolves", "n", "diff", 3, ["f.py"], [])
    item.category = Category.null_check
    store.save(item)
    again = store.get(item.id)
    assert again == item
    assert store.find(1, 2, "d1") == item


def test_cost_today_sums(store):
    store.add_cost(1.5)
    store.add_cost(2.0)
    assert store.cost_today() == 3.5


def test_flags_and_count_events(store):
    assert store.get_flag("x") is None
    store.set_flag("x", "1")
    assert store.get_flag("x") == "1"
    store.audit("push", {})
    assert store.count_events("push", 3600) == 1
    assert store.count_events("reply", 3600) == 0


def test_list_filters_by_state(store):
    item = new_item(store)
    store.transition(item, State.TRIAGED, "r")
    assert store.list({State.NEW}) == []
    assert len(store.list({State.TRIAGED})) == 1
    assert len(store.list()) == 1

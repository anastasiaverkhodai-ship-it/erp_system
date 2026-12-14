"""State and role matrix. Integration tests exercise the independent DB enforcement."""
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest
from pydantic import ValidationError

from app.schemas.control import Decision
from app.services.control import AUDIT, READ, REVIEW, SUBMIT, actions, _state


def test_permissions_are_in_the_existing_rbac_catalogue():
    seed = (Path(__file__).resolve().parents[1] / "scripts/seed_rbac.py").read_text()
    required = set(AUDIT).union(*READ.values(), REVIEW.values(), SUBMIT.values())
    assert all(f'"{p}"' in seed for p in required)


@pytest.mark.parametrize("value", ["-1", "01", "1e2", "0.00", "1.001", "0", "999999999999999", 100, None, True])
def test_limit_is_an_explicit_positive_decimal(value):
    with pytest.raises(ValidationError):
        Decision(kind="policy", action="propose", limit=value, reason="Перевірка", target_id=1,
                 hash="1"*64, request_key="policy_01")


@pytest.mark.parametrize("key, value", [
    ("reason", "  "), ("reason", "платіж\nсума"), ("reason", "x"*241), ("actor_id", 9),
    ("rule_id", 5), ("limit", None), ("target_id", True), ("target_id", -1),
    ("hash", "bad"), ("request_key", "bad"), ("action", "confirm"), ("kind", "raw")])
def test_untrusted_fields_are_rejected(key, value):
    data = dict(kind="trade", action="approve", reason="Звірено", target_id=5, hash="a"*64, request_key="approve_01")
    with pytest.raises(ValidationError):
        Decision(**{**data, key: value})


@pytest.mark.parametrize("kind", list(READ))
def test_no_combination_of_permissions_allows_self_approval(kind):
    rights = set(AUDIT).union(*READ.values(), REVIEW.values(), SUBMIT.values())
    card = dict(author=1)
    prior = Obj(submitter_id=1, reviewer_id=2)
    if kind in ("policy", "period"):
        card["author"] = None
    for actor in (1, 2, 3):
        viewer = Obj(actor_id=actor, rights=rights)
        assert not actions(viewer, kind, card, "blocked", prior)
        result = actions(viewer, kind, card, "pending", prior)
        assert result == (["withdraw"] if actor == 1 else ["approve", "reject"])
        if kind in ("payment", "trade", "warehouse"):
            assert ("allow" in actions(viewer, kind, card, "exception", prior)) == (actor == 3)
            assert ("submit" in actions(viewer, kind, card, "draft", None)) == (actor == 1)


def test_changes_to_policy_or_source_invalidate_prior_approval():
    previous = Obj(action="allow", policy_id=5, source_hash="a")
    card = dict(ready=True, source_hash="a")
    assert _state("trade", card, previous, Obj(id=5)) == "approved"
    assert _state("trade", card, previous, Obj(id=6)) == "stale"
    assert _state("trade", dict(card, source_hash="b"), previous, Obj(id=5)) == "stale"
    assert _state("trade", dict(card, ready=False), previous, Obj(id=5)) == "blocked"


@pytest.mark.parametrize("instant, expected", [
    ("2026-12-31T21:59:59+00:00", "2026-12-31"),
    ("2026-12-31T22:00:00+00:00", "2027-01-01"),
    ("2026-06-30T20:59:59+00:00", "2026-06-30"),
    ("2026-06-30T21:00:00+00:00", "2026-07-01"),
])
def test_payment_reversal_day_matches_kyiv_calendar(instant, expected):
    from datetime import datetime
    from app.services.payment_lifecycle_service import _cancellation_date

    assert _cancellation_date(datetime.fromisoformat(instant)).isoformat() == expected

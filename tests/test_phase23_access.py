"""The permission needed for a posting must be assignable, never granted by this change."""
from scripts.seed_rbac import PERMISSIONS
from scripts.seed_role_permissions import ROLE_PERMISSIONS


def test_asset_posting_is_separate_from_read_approval_and_reversal():
    for permission in ("journal_entries.read", "journal_entries.approve", "journal_entries.post",
                       "journal_entries.reverse"):
        assert PERMISSIONS.count(permission) == 1
    assert not any("journal_entries.post" in grants for grants in ROLE_PERMISSIONS.values())

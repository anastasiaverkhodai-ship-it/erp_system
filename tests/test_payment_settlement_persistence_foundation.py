from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKeyConstraint,
    Index,
    Integer,
    UniqueConstraint,
)

from app.models.payment import Payment
from app.models.payment_settlement_allocation import (
    PaymentSettlementAllocation,
)
from app.services.payment_types import (
    PaymentDirection,
    PaymentSettlementAllocationStatus,
    PaymentStatus,
)


def constraint_names(table, cls):
    return {
        constraint.name
        for constraint in table.constraints
        if isinstance(
            constraint,
            cls,
        )
    }


def index_names(table):
    return {
        index.name
        for index in table.indexes
    }


def test_payment_type_values():
    assert (
        PaymentDirection.INCOMING.value
        == "incoming"
    )

    assert (
        PaymentDirection.OUTGOING.value
        == "outgoing"
    )

    assert (
        PaymentStatus.DRAFT.value
        == "draft"
    )

    assert (
        PaymentStatus.CONFIRMED.value
        == "confirmed"
    )

    assert (
        PaymentStatus.CANCELLED.value
        == "cancelled"
    )

    assert (
        PaymentSettlementAllocationStatus.ACTIVE.value
        == "active"
    )

    assert (
        PaymentSettlementAllocationStatus.REVERSED.value
        == "reversed"
    )


def test_payment_table_contract():
    table = Payment.__table__

    assert table.name == "payments"

    assert set(
        table.columns.keys()
    ) == {
        "id",
        "company_id",
        "bank_account_id",
        "cash_desk_id",
        "cash_account_id_snapshot",
        "counterparty_id",
        "contract_id",
        "number",
        "direction",
        "status",
        "payment_date",
        "currency_code",
        "amount",
        "external_reference",
        "description",
        "created_by",
        "created_at",
        "updated_at",
        "confirmed_at",
        "cancelled_by",
        "cancelled_at",
        "cancellation_entry_date",
    }
    day = table.c.cancellation_entry_date
    assert type(day.type) is Date
    assert day.nullable and day.server_default is None
    rule, = (c for c in table.constraints if c.name == "ck_payment_cancellation_day")
    assert isinstance(rule, CheckConstraint)
    assert " ".join(str(rule.sqltext).split()) == (
        "cancellation_entry_date IS NULL OR (status = 'cancelled' AND confirmed_at IS NOT NULL "
        "AND cancelled_at IS NOT NULL AND cancellation_entry_date >= payment_date "
        "AND cancellation_entry_date = (cancelled_at AT TIME ZONE 'Europe/Kyiv')::date)"
    )


def test_cash_account_snapshot_contract_matches_migration_c054():
    snapshot = Payment.__table__.c.cash_account_id_snapshot
    assert isinstance(snapshot.type, Integer)
    assert snapshot.nullable and snapshot.server_default is None
    fk, = snapshot.foreign_keys
    assert fk.target_fullname == "accounts.id"
    assert fk.constraint.name == "fk_payment_cash_account_snapshot"
    assert fk.ondelete == "RESTRICT"
    rule, = (c for c in Payment.__table__.constraints
             if isinstance(c, CheckConstraint) and c.name == "ck_payment_cash_snapshot_source")
    assert " ".join(str(rule.sqltext).split()) == (
        "(cash_desk_id IS NOT NULL OR cash_account_id_snapshot IS NULL) AND "
        "(bank_account_id IS NULL OR cash_account_id_snapshot IS NULL)"
    )


def test_payment_has_no_warehouse_or_gl_source_fields():
    columns = set(
        Payment.__table__.columns.keys()
    )

    forbidden = {
        "document_id",
        "warehouse_id",
        "accounting_rule_id",
        "journal_entry_id",
        "stock_ledger_id",
        "open_amount",
        "settled_amount",
    }

    assert not (
        columns & forbidden
    )


def test_payment_unique_constraints():
    names = constraint_names(
        Payment.__table__,
        UniqueConstraint,
    )

    assert (
        "uq_payments_company_id_id"
        in names
    )

    assert (
        "uq_payments_company_direction_number"
        in names
    )


def test_payment_foreign_key_constraints():
    names = constraint_names(
        Payment.__table__,
        ForeignKeyConstraint,
    )

    assert (
        "fk_payments_company_counterparty"
        in names
    )

    assert (
        "fk_payments_company_counterparty_contract"
        in names
    )


def test_payment_check_constraints():
    names = constraint_names(
        Payment.__table__,
        CheckConstraint,
    )

    assert {
        "ck_payments_direction",
        "ck_payments_status",
        "ck_payments_amount_positive",
        "ck_payments_currency_code_length",
        "ck_payments_lifecycle_state",
    } <= names


def test_settlement_allocation_table_contract():
    table = (
        PaymentSettlementAllocation.__table__
    )

    assert (
        table.name
        == "payment_settlement_allocations"
    )

    assert set(
        table.columns.keys()
    ) == {
        "id",
        "company_id",
        "payment_id",
        "open_item_id",
        "amount",
        "status",
        "created_by",
        "created_at",
        "reversed_by",
        "reversed_at",
    }


def test_settlement_allocation_has_no_mutable_balances():
    columns = set(
        PaymentSettlementAllocation
        .__table__
        .columns
        .keys()
    )

    assert "open_amount" not in columns
    assert "settled_amount" not in columns


def test_settlement_allocation_constraints():
    table = (
        PaymentSettlementAllocation.__table__
    )

    unique_names = constraint_names(
        table,
        UniqueConstraint,
    )

    fk_names = constraint_names(
        table,
        ForeignKeyConstraint,
    )

    check_names = constraint_names(
        table,
        CheckConstraint,
    )

    assert (
        "uq_payment_settlement_allocations_company_id_id"
        in unique_names
    )

    assert {
        "fk_payment_settlement_allocations_payment",
        "fk_payment_settlement_allocations_open_item",
    } <= fk_names

    assert {
        "ck_payment_settlement_allocations_amount_positive",
        "ck_payment_settlement_allocations_status",
        "ck_payment_settlement_allocations_reversal_state",
    } <= check_names


def test_settlement_allocation_partial_indexes():
    table = (
        PaymentSettlementAllocation.__table__
    )

    names = index_names(
        table
    )

    assert {
        "ix_payment_settlement_payment_active",
        "ix_payment_settlement_open_item_active",
        "uq_payment_settlement_active_pair",
    } <= names

    active_pair = next(
        index
        for index in table.indexes
        if (
            index.name
            == "uq_payment_settlement_active_pair"
        )
    )

    assert isinstance(
        active_pair,
        Index,
    )

    assert active_pair.unique is True


def test_settlement_amount_is_currency_precision():
    column = (
        PaymentSettlementAllocation
        .__table__
        .c
        .amount
    )

    assert column.type.precision == 18
    assert column.type.scale == 2


def test_payment_amount_is_currency_precision():
    column = (
        Payment.__table__.c.amount
    )

    assert column.type.precision == 18
    assert column.type.scale == 2

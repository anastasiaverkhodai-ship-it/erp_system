"""Scoped runtime privileges for real migration-owned evidence E2E only."""
import pytest_asyncio
from contextlib import asynccontextmanager


def require_private_socket(runtime, observer):
    """Match both URLs and the actual socket before opening any connection."""
    import os
    import re
    assert os.environ.get("RUN_POSTGRES_E2E") == "1"
    assert re.fullmatch(r"erp_r3_copy_[0-9a-f]{16}", runtime.database or "")
    assert runtime.username == "erp_user"
    from pathlib import Path
    import stat
    directory = Path(os.environ["PGHOST"])
    assert directory.is_absolute() and directory.resolve() == directory
    assert re.fullmatch(r"p13cluster_[a-z0-9_]{8}", directory.name)
    assert directory.is_dir() and directory.stat().st_uid == os.geteuid()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert os.environ["PGUSER"] == "anastasia" and os.environ["PGPORT"] == "55437"
    assert os.environ["PGDATABASE"] == runtime.database
    assert runtime.drivername == "postgresql+asyncpg"
    assert runtime.host is runtime.port is runtime.password is None
    assert runtime.query == {"host": str(directory), "port": "55437"}
    assert observer == runtime.set(username="anastasia")
    socket_path = directory / ".s.PGSQL.55437"
    assert stat.S_ISSOCK(socket_path.lstat().st_mode)
    assert socket_path.stat().st_uid == os.geteuid() and not socket_path.stat().st_mode & 0o077
    return directory


@asynccontextmanager
async def migrated_evidence_context(profile="payroll", audit_label=None):
    """Explicit seed/row-lock ACLs on a fully migrated disposable database.

    Keep migration-owned public tables and their real triggers. Restore added
    privileges after this fixture so subsequent negative tests cannot inherit
    this writer's access. Never change role membership or production ACLs.
    """
    import os
    import re
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    assert os.environ.get("RUN_POSTGRES_E2E") == "1"
    runtime = make_url(os.environ["DATABASE_URL"])
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    assert re.fullmatch(r"erp_r3_copy_[0-9a-f]{16}", runtime.database or "")
    assert observer.database == runtime.database
    private = "host" in runtime.query
    if private:
        directory = require_private_socket(runtime, observer)
    else:
        assert runtime.host in ("localhost", "127.0.0.1", "::1")
        assert observer.host in (None, "localhost", "127.0.0.1", "::1")
        assert (runtime.port or 5432) == (observer.port or 5432) == 5432
        assert not runtime.query and not observer.query
    assert runtime.username == "erp_user" and observer.username == "anastasia"
    engine = create_async_engine(runtime.set(drivername="postgresql+asyncpg"),
        poolclass=NullPool, connect_args={"server_settings": {"search_path": "public"}})
    owner = create_async_engine(observer.set(drivername="postgresql+asyncpg"), poolclass=NullPool)
    # Executed E2E reads plus dependencies of triggers on the write allowlist.
    tables = ('accounting_periods',
     'accounts',
     'alembic_version',
     'bank_accounts',
     'cash_desks',
     'companies',
     'employee_salary_rates',
     'employees',
     'employment_contracts',
     'employment_events',
     'employment_schedule_assignments',
     'hr_changes',
     'journal_entries',
     'journal_entry_lines',
     'leave_requests',
     'payments',
     'payroll_advance_tax_remittances',
     'payroll_advances',
     'payroll_attendance_correction_requests',
     'payroll_attendance_corrections',
     'payroll_calculation_lines',
     'payroll_calculations',
     'payroll_corrections',
     'payroll_d5_professional_evidence',
     'payroll_d6_evidence',
     'payroll_d6_evidence_reviews',
     'payroll_dated_statutory_seals',
     'payroll_deduction_assessments',
     'payroll_deduction_beneficiaries',
     'payroll_deduction_instructions',
     'payroll_deduction_legal_evidence',
     'payroll_deduction_results',
     'payroll_deduction_rule_approval_events',
     'payroll_deduction_rule_approvals',
     'payroll_disbursements',
     'payroll_earnings_history',
     'payroll_employee_tax_profiles',
     'payroll_input_salary_slices',
     'payroll_inputs',
     'payroll_insurance_evidence',
     'payroll_insurance_funding',
     'payroll_leave_compensation_extra_sources',
     'payroll_leave_compensations',
     'payroll_leave_corrections',
     'payroll_paid_income',
     'payroll_periods',
     'payroll_recipient_remittance_lines',
     'payroll_recipient_remittances',
     'payroll_regulatory_internal_snapshots',
     'payroll_regulatory_report_rows',
     'payroll_regulatory_reports',
     'payroll_severance_adjustment_journals',
     'payroll_severance_independent_reviews',
     'payroll_sick_correction_applications',
     'payroll_sick_leave_calculation_sources',
     'payroll_sick_leave_calculations',
     'payroll_sick_payroll_revisions',
     'payroll_sick_returns',
     'payroll_statutory_base_rules',
     'payroll_statutory_line_sources',
     'payroll_statutory_rates',
     'payroll_statutory_result_lines',
     'payroll_statutory_results',
     'payroll_supplements',
     'payroll_tax_remittance',
     'payroll_tax_remittance_lines',
     'payroll_vacation_calculations',
     'payroll_withholding_batches',
     'payroll_withholding_lines',
     'permissions',
     'role_permissions',
     'roles',
     'user_company_roles',
     'users')
    inserts = {'accounting_periods',
     'accounts',
     'bank_accounts',
     'companies',
     'employees',
     'employment_contracts',
     'journal_entries',
     'journal_entry_lines',
     'leave_requests',
     'payroll_calculation_lines',
     'payroll_calculations',
     'payroll_disbursements',
     'payroll_earnings_history',
     'payroll_inputs',
     'payroll_insurance_evidence',
     'payroll_periods',
     'payroll_regulatory_report_rows',
     'payroll_regulatory_reports',
     'payroll_sick_leave_calculation_sources',
     'payroll_sick_leave_calculations',
     'payroll_statutory_rates',
     'payroll_statutory_result_lines',
     'payroll_statutory_results',
     'payroll_tax_remittance',
     'payroll_tax_remittance_lines',
     'users'}
    inserts.add("payroll_deduction_results")
    # Fresh statutory results always retain dated income provenance. These
    # append-only test writer privileges are restored by the ACL audit below.
    inserts.update({"payroll_statutory_line_sources", "payroll_dated_statutory_seals"})
    # Synthetic salary setup now supplies genuine dated rate/slice sources.
    # These are INSERT-only fixture grants; teardown restores the exact ACL.
    inserts.update({"employee_salary_rates", "payroll_input_salary_slices"})
    added = []
    column_updates = {'accounting_periods': ['id'],
     'companies': ['id'],
     'employees': ['tax_number', 'payment_iban', 'updated_at'],
     'employment_contracts': ['start_date', 'updated_at'],
     'journal_entries': ['status', 'posted_at'],
     'leave_requests': ['leave_type', 'start_date', 'end_date', 'updated_at'],
     'payroll_disbursements': ['confirmed_at'],
     'payroll_inputs': ['history_sealed', 'history_epoch'],
     'payroll_insurance_evidence': ['case_start', 'status', 'reviewed_by', 'reviewed_at'],
     'payroll_periods': ['month', 'start_date', 'end_date', 'updated_at'],
     'payroll_regulatory_report_rows': ['payroll_calculation_id', 'payload_json'],
     'payroll_regulatory_reports': ['id'],
     'payroll_sick_leave_calculations': ['insurance_evidence_id', 'insurance_assessment']}
    if profile in {"short_insurance", "reference_insurance", "contract_insurance_correction", "calendar_contract_insurance", "coordinated_insurance"}:
        tables=(*tables,"payroll_short_insurance_earnings","employee_salary_rates")
        inserts.update({"payroll_short_insurance_earnings","employee_salary_rates"})
        column_updates["employment_contracts"].extend(["employment_kind","work_arrangement"])
        column_updates["payroll_short_insurance_earnings"]=["earnings"]
    if profile in {"contract_insurance_correction", "calendar_contract_insurance", "coordinated_insurance"}:
        # Atomic case correction reads and transitions its own request registry.
        tables=(*tables,"payroll_sick_corrections")
        inserts.update({"payroll_sick_corrections","payroll_sick_correction_applications","payroll_sick_payroll_revisions"})
        column_updates["payroll_sick_corrections"]=["status"]
    if profile == "coordinated_insurance":
        column_updates["employee_salary_rates"]=["amount","updated_at"]
    if profile == "calendar_contract_insurance":
        inserts.update({"payroll_attendance_correction_requests", "payroll_attendance_corrections", "payroll_corrections"})
    if profile in {"reference_insurance", "calendar_contract_insurance"}:
        # Completed ERP history reads attendance to reject unexplained absence.
        # SELECT only; the common fixture audits and restores the original ACL.
        tables=(*tables,"attendance_records")
    if profile == "external_insurance":
        column_updates["employment_contracts"].append("employment_kind")
    column_updates["payroll_calculations"] = ["id"]  # FOR UPDATE; history trigger still rejects mutation.
    if profile in ("deduction", "severance_execution"):
        inserts.update({"roles", "permissions", "role_permissions", "user_company_roles",
                        "payroll_deduction_instructions", "payroll_deduction_legal_evidence",
                        "payroll_deduction_rule_approvals", "payroll_deduction_rule_approval_events",
                        "payroll_deduction_beneficiaries", "payroll_deduction_assessments"})
        column_updates.update({
            "payroll_deduction_rule_approvals": ["status", "approved_by", "approved_at"],
            "payroll_deduction_beneficiaries": ["status", "verified_by", "verified_at"],
            "payroll_deduction_legal_evidence": ["id"],
        })
    if profile in ("deduction_ledger", "deduction_ledger_immutability"):
        tables = ("companies", "users", "employees", "employment_contracts",
                  "payroll_deduction_instructions", "payroll_deduction_remainders",
                  "payroll_deduction_remainder_events", "payroll_deduction_remittance_plans",
                  "payroll_deduction_remittance_events")
        inserts = set(tables)
        column_updates = {t: ["id"] for t in (
            "payroll_deduction_instructions", "payroll_deduction_remainders",
            "payroll_deduction_remittance_plans")}
        if profile == "deduction_ledger_immutability":
            # Exercise real rejecting triggers, not only ACL rejection. Restored below.
            column_updates["payroll_deduction_remittance_plans"] += ["available_amount"]
            column_updates["payroll_deduction_remittance_events"] = ["amount"]
    elif profile == "advance_migration_read":
        tables = ("alembic_version", "payroll_advance_tax_remittances")
        inserts, column_updates = set(), {}
    elif profile == "cash_inventory":
        tables = ("cash_desks", "payments", "journal_entries", "payroll_disbursements",
                  "cash_desk_opening_evidence", "cash_desk_opening_reviews")
        inserts, column_updates = set(), {}
    elif profile == "cash_security":
        tables = tuple(sorted(set(tables) | {"cash_desk_opening_evidence", "cash_desk_opening_reviews"}))
        inserts.add("cash_desks")
    elif profile in ("cash_financial", "payroll_financial", "payslip", "severance_financial", "severance_execution", "severance_snapshot_mutation", "advance_financial", "bank_batch", "payout_bank", "payout_cash", "cross_calculation"):
        tables = tuple(sorted(set(tables) | {'payroll_leave_day_corrections', 'counterparty_open_items', 'payroll_leave_openings', 'payroll_severance_statutory_snapshots', 'payroll_leave_transfers', 'payroll_leave_compensation_lines', 'payroll_leave_compensation_reversals', 'payroll_termination_severances', 'payroll_leave_accruals', 'payroll_leave_accounts', 'payment_settlement_allocations', 'work_schedule_days', 'payroll_leave_balance_entries', 'attendance_records', 'payroll_vacation_calculation_sources', 'work_schedules'}))
        tables = tuple(sorted(set(tables) | {"payroll_cash_documents", "counterparties", "contracts", "cash_desk_opening_evidence", "cash_desk_opening_reviews"}))
        inserts.update({"payroll_cash_documents", "cash_desks", "counterparties", "employee_salary_rates", "payroll_input_salary_slices", "cash_desk_opening_evidence", "cash_desk_opening_reviews", "payments"})
        column_updates.update({"cash_desk_opening_evidence": ["id"], "cash_desks": ["id"], "payments": ["status", "confirmed_at", "cash_account_id_snapshot", "updated_at", "number", "direction", "currency_code", "amount"]})
        if profile in ("payroll_financial", "payslip", "severance_financial", "severance_execution", "severance_snapshot_mutation", "advance_financial", "bank_batch", "payout_bank", "payout_cash", "cross_calculation"):
            tables = tuple(sorted(set(tables) | {"payroll_insurance_funding_lines", "purchase_landed_cost_events", "purchase_landed_cost_valuation_events", "purchase_landed_cost_capitalizations", "fixed_asset_acquisition_costs", "fixed_asset_repair_improvements", "fixed_asset_disposals", "bank_statement_reconciliation_active_links"}))
            inserts -= {"payroll_cash_documents", "cash_desks", "counterparties", "cash_desk_opening_evidence", "cash_desk_opening_reviews", "payments"}
            column_updates.pop("cash_desk_opening_evidence")
            column_updates.pop("cash_desks")
            column_updates.pop("payments")
            column_updates["journal_entries"] += ["reversed_at", "reversed_by"]
        if profile in ("advance_financial", "bank_batch", "payout_bank", "cross_calculation"):
            # Advance E2E includes statement matching/unmatching and period finalization.
            bank_tables = {"bank_statements", "bank_statement_lines", "bank_statement_reconciliations", "bank_statement_reconciliation_active_links"}
            tables = tuple(sorted(set(tables) | bank_tables))
            inserts.update(bank_tables | {"payroll_advances"})
            column_updates["bank_statement_lines"] = ["id"]
            column_updates["bank_statement_reconciliations"] = ["id"]
            column_updates["bank_statement_reconciliation_active_links"] = ["id"]
            column_updates["payroll_periods"] += ["status", "finalized_by", "finalized_at"]
        if profile == "bank_batch":
            tables = tuple(sorted(set(tables) | {"payroll_bank_batches", "payroll_bank_batch_allocations"}))
            inserts.discard("payroll_advances")
            column_updates["bank_statement_lines"] += ["amount", "currency_code"]
            column_updates["payroll_disbursements"] += ["reversed_on"]
        if profile in ("payout_bank", "payout_cash", "cross_calculation"):
            tables = tuple(sorted(set(tables) | {"payroll_bank_batches", "payroll_bank_batch_allocations"}))
            inserts.discard("payroll_advances")
            column_updates["payroll_disbursements"] += ["reversed_on", "cancelled_at", "cancelled_by"]
        if profile == "cross_calculation":
            column_updates["bank_statement_lines"] += ["amount"]
        if profile == "payout_bank":
            tables = tuple(sorted(set(tables) | {"payroll_opening_debts", "payroll_opening_packages", "opening_balances"}))
            column_updates["accounts"] = ["is_system"]
        if profile == "payout_cash":
            tables = tuple(sorted(set(tables) | {"cash_documents"}))
            inserts.update({"cash_desks", "cash_desk_opening_evidence", "cash_desk_opening_reviews", "payroll_cash_documents"})
            column_updates["cash_desks"] = ["id", "is_active", "currency_code", "accounting_account_id", "updated_at"]
            column_updates["accounts"] = ["is_postable"]
            column_updates["cash_desk_opening_evidence"] = ["id", "declared_amount"]
            column_updates["cash_desk_opening_reviews"] = ["review_reference"]
            column_updates["payroll_cash_documents"] = ["amount"]
            column_updates["payroll_disbursements"] += ["cash_account_id_snapshot"]
        if profile in ("severance_financial", "severance_execution", "severance_snapshot_mutation"):
            # Negative financial entrypoints assert payslip row counts unchanged.
            tables = tuple(sorted(set(tables) | {"payroll_payslips"}))
            inserts.update({"employment_events", "payroll_termination_severances", "payroll_severance_statutory_snapshots"})
            column_updates["employment_contracts"] += ["end_date", "status"]
        if profile == "payslip":
            # The isolated snapshot writer can append a payslip and its lines.
            snapshot = {"payroll_payslips", "payroll_payslip_lines"}
            reads = {"payroll_income_date_approvals", "payroll_income_date_requests",
                     "payroll_deduction_result_lines"}
            tables = tuple(sorted(set(tables) | snapshot | reads))
            inserts.update(snapshot)
        if profile == "severance_execution":
            # Full reviewed correction scenario: source history, revision and financial delta.
            extra = {"payroll_severance_correction_cases", "payroll_severance_financial_proposals"}
            tables = tuple(sorted(set(tables) | {"payroll_deduction_assessment_closures", "payroll_deduction_result_lines",
                "payroll_payslip_lines", "payroll_opening_debts", "payroll_opening_packages", "opening_balances"}))
            inserts.update({"payroll_payslips", "payroll_payslip_lines", "payroll_advances",
                "payroll_deduction_result_lines", "payroll_withholding_batches", "payroll_withholding_lines"})
            tables = tuple(sorted(set(tables) | extra))
            inserts.update(extra | {"payroll_severance_independent_reviews",
                "payroll_severance_adjustment_journals", "roles", "permissions", "role_permissions",
                "user_company_roles", "work_schedules", "work_schedule_days",
                "employment_schedule_assignments", "attendance_records",
                "payroll_sick_correction_applications", "payroll_sick_payroll_revisions",
                "payroll_sick_returns", "payroll_corrections"})
            column_updates["journal_entries"] += ["payroll_calculation_id"]
            column_updates["user_company_roles"] = ["is_active"]
            column_updates["payroll_severance_correction_cases"] = ["status"]
            column_updates["payroll_severance_financial_proposals"] = ["status"]
            column_updates["payroll_severance_independent_reviews"] = ["decision"]
            column_updates["employment_events"] = ["id"]
            column_updates["payroll_sick_correction_applications"] = ["id"]
            column_updates["payroll_disbursements"] += ["reversed_on", "withheld_amount", "amount"]
        if profile == "severance_snapshot_mutation":
            column_updates["payroll_severance_statutory_snapshots"] = ["policy_code"]
    elif profile == "severance_average_read":
        tables = ("companies", "employment_contracts", "payroll_periods", "payroll_inputs",
                  "payroll_calculations", "payroll_calculation_lines", "payroll_earnings_history",
                  "attendance_records", "employment_schedule_assignments", "work_schedule_days")
        inserts, column_updates = set(), {}
    elif profile == "severance_snapshot_catalog":
        tables = ("alembic_version", "payroll_severance_statutory_snapshots")
        inserts, column_updates = set(), {}
    elif profile == "salary_rates":
        tables = ("companies", "users", "employees", "employment_contracts", "employee_salary_rates", "hr_changes", "payroll_inputs", "payroll_input_salary_slices", "payroll_calculations", "payroll_corrections", "payroll_periods")
        inserts = {"companies", "users", "employees", "employment_contracts", "employee_salary_rates", "hr_changes"}
        column_updates = {"companies": ["id"], "employment_contracts": ["id", "end_date", "status", "updated_at"], "employee_salary_rates": ["id", "amount", "updated_at"]}
    elif profile == "severance_read":
        tables = ("payroll_severance_financial_proposals", "payroll_severance_independent_reviews",
                  "payroll_severance_statutory_snapshots", "payroll_calculations")
        inserts, column_updates = set(), {}
    if profile == "tax_rules":
        # Dated tax-rule E2E creates reviewed evidence and checks that later
        # policy edits do not rewrite persisted results. Scope these writes
        # to this fixture; the common teardown proves full ACL restoration.
        tables = tuple(sorted(set(tables) | {
            "payroll_employee_tax_evidence",
        }))
        inserts.update({"payroll_employee_tax_profiles", "payroll_statutory_base_rules",
                        "payroll_employee_tax_evidence"})
        column_updates["employment_contracts"] += ["employment_kind"]
        column_updates["payroll_statutory_base_rules"] = ["benefit_amount", "rule_code", "updated_at"]
        column_updates["payroll_employee_tax_profiles"] = ["benefit_code", "updated_at"]
        column_updates["payroll_employee_tax_evidence"] = ["verification_status", "verified_by", "verified_at", "updated_at"]
    if profile == "psp_recovery":
        # Owner setup is synthetic and rolls back. The tested role may read
        # legacy financial sources and post a salary payment. All recovery
        # and paid-income table privileges come from the real migrations.
        tables = tuple(sorted(set(tables) | {
            "work_schedule_days", "work_schedules", "attendance_records",
            "payroll_insurance_funding_lines", "payroll_termination_severances",
            "payroll_severance_statutory_snapshots", "payroll_leave_compensation_lines",
            "payroll_leave_compensation_reversals", "payroll_vacation_calculation_sources",
            "payroll_cash_documents", "payroll_deduction_result_lines",
            "payroll_deduction_assessment_closures", "payroll_sick_corrections",
            "bank_statement_reconciliation_active_links", "payroll_leave_day_corrections",
            "purchase_landed_cost_events", "purchase_landed_cost_valuation_events",
            "purchase_landed_cost_capitalizations", "fixed_asset_acquisition_costs",
            "fixed_asset_repair_improvements", "fixed_asset_disposals",
        }))
        inserts = {"journal_entries", "journal_entry_lines", "payroll_disbursements",
                   "payroll_deduction_results"}
        column_updates = {"companies": ["id"], "accounting_periods": ["id"],
            "payroll_calculations": ["id"], "journal_entries": ["status", "posted_at"],
            "payroll_disbursements": ["confirmed_at"]}
    if profile == "personnel_facts":
        # Only old native source reads and the company serialization row lock
        # are fixture baseline privileges. New append-only fact/review rights
        # come unchanged from the actual migration; teardown restores all ACLs.
        tables = ("companies", "employees", "employment_contracts", "employment_events")
        inserts = set()
        column_updates = {"companies": ["id"]}
    if profile == "regulatory_artifact":
        # Owner seeds only this test's synthetic source in an outer rollback.
        # The runtime operation only reads legacy sources and locks three rows;
        # its INSERT/sequence rights on the new artifact table come from the
        # real migration. No source INSERT, payload UPDATE or broad UPDATE.
        tables = tuple(sorted(set(tables) | {"payroll_taxpayer_identity_reviews"}))
        inserts = set()
        column_updates = {name: ["id"] for name in (
            "companies", "payroll_periods", "payroll_regulatory_reports")}
    deletes, truncates = set(), set()
    if profile in ("advance_financial", "bank_batch", "payout_bank", "cross_calculation"):
        deletes.add("bank_statement_reconciliation_active_links")
    if profile == "deduction_ledger_immutability":
        deletes.update({"payroll_deduction_remittance_plans", "payroll_deduction_remittance_events"})
    if profile == "severance_execution":
        deletes.update({"payroll_severance_correction_cases", "payroll_severance_financial_proposals",
                        "payroll_severance_independent_reviews"})
    if profile == "severance_snapshot_mutation":
        deletes.add("payroll_severance_statutory_snapshots")
    if profile == "severance_snapshot_catalog":
        truncates.add("payroll_severance_statutory_snapshots")
    # Capture table names only (no values/secrets) to review read scope.
    from sqlalchemy import event
    touched = set()
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_tables(conn, cursor, statement, parameters, context, executemany):
        touched.update(t for t in tables if re.search(r"\b" + t + r"\b", statement))

    async def acl_snapshot(conn):
        table_acl = (await conn.execute(text("""
            SELECT c.relname, a.attname,
                   has_table_privilege('erp_user', c.oid, 'SELECT') AS sel,
                   has_table_privilege('erp_user', c.oid, 'INSERT') AS ins,
                   has_table_privilege('erp_user', c.oid, 'UPDATE') AS upd,
                   has_table_privilege('erp_user', c.oid, 'DELETE') AS del,
                   has_table_privilege('erp_user', c.oid, 'TRUNCATE') AS trunc,
                   has_column_privilege('erp_user', c.oid, a.attnum, 'UPDATE') AS colupd
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
            WHERE n.nspname='public' AND c.relkind='r' ORDER BY c.relname,a.attname
        """))).all()
        sequence_acl = (await conn.execute(text("""
            SELECT c.relname, has_sequence_privilege('erp_user', c.oid, 'USAGE'),
                   has_sequence_privilege('erp_user', c.oid, 'SELECT'),
                   has_sequence_privilege('erp_user', c.oid, 'UPDATE')
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind='S' ORDER BY c.relname
        """))).all()
        return table_acl, sequence_acl
    async with owner.connect() as conn:
        if private:
            assert await conn.scalar(text("SHOW data_directory")) == str(directory / "pg")
            assert await conn.scalar(text("SHOW listen_addresses")) == ""
            assert await conn.scalar(text("SELECT inet_server_addr() IS NULL"))
            assert await conn.scalar(text("SELECT current_database()")) == runtime.database
            assert await conn.scalar(text("SELECT session_user")) == "anastasia"
        before = await acl_snapshot(conn)
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT current_database()")) == runtime.database
            assert await conn.scalar(text("SELECT current_user")) == "erp_user"
            assert await conn.scalar(text("SHOW search_path")) == "public"
        async with owner.begin() as conn:
            assert await conn.scalar(text("SELECT current_database()")) == runtime.database
            assert await conn.scalar(text("SELECT current_user")) == "anastasia"
            for table in tables:
                qualified = "public." + table
                assert await conn.scalar(text(
                    "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass(:t)"
                ), {"t": qualified}) in ("anastasia", "erp_snapshot_owner")
                for privilege in (("SELECT", "INSERT") if table in inserts else ("SELECT",)):
                    if not await conn.scalar(text(
                        "SELECT has_table_privilege('erp_user', :t, :p)"
                    ), {"t": qualified, "p": privilege}):
                        await conn.execute(text(f"GRANT {privilege} ON TABLE {qualified} TO erp_user"))
                        added.append(("TABLE", qualified, privilege))
                # Explicit destructive-test privileges exercise rejecting real triggers.
                for privilege, allowed in (("DELETE", deletes), ("TRUNCATE", truncates)):
                    if table in allowed and not await conn.scalar(text(
                        "SELECT has_table_privilege('erp_user', :t, :p)"), {"t": qualified, "p": privilege}):
                        await conn.execute(text(f"GRANT {privilege} ON TABLE {qualified} TO erp_user"))
                        added.append(("TABLE", qualified, privilege))
                for column in column_updates.get(table, ()):
                    if not await conn.scalar(text(
                        "SELECT has_column_privilege('erp_user', :t, :c, 'UPDATE')"
                    ), {"t": qualified, "c": column}):
                        privilege = f"UPDATE ({column})"
                        await conn.execute(text(f"GRANT {privilege} ON TABLE {qualified} TO erp_user"))
                        added.append(("TABLE", qualified, privilege))
                if table in inserts:
                    # pg_depend links serial and identity sequences to actual
                    # owning columns, including non-id/composite-key tables.
                    sequences = (await conn.execute(text("""
                        SELECT ns.nspname || '.' || seq.relname
                        FROM pg_depend d
                        JOIN pg_class seq ON seq.oid=d.objid AND seq.relkind='S'
                        JOIN pg_namespace ns ON ns.oid=seq.relnamespace
                        JOIN pg_attribute a ON a.attrelid=d.refobjid
                            AND a.attnum=d.refobjsubid AND NOT a.attisdropped
                        WHERE d.classid='pg_class'::regclass
                          AND d.refclassid='pg_class'::regclass
                          AND d.refobjid=to_regclass(:t)
                          AND d.deptype IN ('a','i')
                    """), {"t": qualified})).scalars().all()
                    for sequence in sequences:
                        assert re.fullmatch(r"public\.[a-z_][a-z0-9_]*", sequence)
                        assert await conn.scalar(text(
                            "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass(:t)"
                        ), {"t": sequence}) in ("anastasia", "erp_snapshot_owner")
                        if not await conn.scalar(text("SELECT has_sequence_privilege('erp_user', :t, 'USAGE')"), {"t": sequence}):
                            await conn.execute(text(f"GRANT USAGE ON SEQUENCE {sequence} TO erp_user"))
                            added.append(("SEQUENCE", sequence, "USAGE"))
        async with engine.connect() as conn:
            for table in tables:
                assert (await conn.execute(text(
                    "SELECT has_table_privilege(current_user,:t,'SELECT'), "
                    "has_table_privilege(current_user,:t,'INSERT'), "
                    "has_table_privilege(current_user,:t,'UPDATE'), "
                    "has_table_privilege(current_user,:t,'DELETE'), "
                    "has_table_privilege(current_user,:t,'TRUNCATE')"
                ), {"t": "public." + table})).one() == (True, table in inserts or table in {"payroll_regulatory_internal_snapshots", "payroll_regulatory_aggregate_snapshots", "payroll_bank_batches", "payroll_bank_batch_allocations", "payroll_paid_income", "payroll_payment_tax_document_integrity", "payroll_payment_tax_document_reviews", "payroll_payment_tax_secure_custody", "payroll_external_receipt_registry"}, False, table in deletes, table in truncates)
                actual_updates = set((await conn.execute(text(
                    "SELECT attname FROM pg_attribute WHERE attrelid=to_regclass(:t) "
                    "AND attnum > 0 AND NOT attisdropped "
                    "AND has_column_privilege(current_user, attrelid, attnum, 'UPDATE')"
                ), {"t": "public." + table})).scalars())
                assert actual_updates == set(column_updates.get(table, ()))
        yield engine
    finally:
        await engine.dispose()
        try:
            if added:
                async with owner.begin() as conn:
                    for kind, qualified, privilege in reversed(added):
                        await conn.execute(text(f"REVOKE {privilege} ON {kind} {qualified} FROM erp_user"))
            async with owner.connect() as conn:
                assert await acl_snapshot(conn) == before
            print("COMBINED ACL RESTORATION = PASS", flush=True)
        finally:
            await owner.dispose()
        audit_path = os.environ.get("ERP_TEST_SQL_TABLE_AUDIT")
        if audit_path:
            import json
            from pathlib import Path
            with Path(audit_path).open("a") as log:
                log.write(json.dumps({"test": audit_label or profile, "tables": sorted(touched)}) + "\n")



async def seed_deduction_ledger_identity(db):
    """Own every identity inside the caller's rollback-only transaction."""
    from datetime import date
    from uuid import uuid4
    from app.models.company import Company
    from app.models.user import User
    from app.models.employee import Employee
    from app.models.employment_contract import EmploymentContract

    token = uuid4().hex
    company = Company(name=f"Ledger E2E {token}")
    actor = User(email=f"ledger-{token}@example.invalid", password_hash="not-a-login",
                 first_name="Test", last_name="Ledger")
    db.add_all([company, actor])
    await db.flush()
    employee = Employee(company_id=company.id, employee_number=token,
                        first_name="Test", last_name="Ledger", hire_date=date(2025, 1, 1), created_by=actor.id)
    db.add(employee)
    await db.flush()
    contract = EmploymentContract(company_id=company.id, employee_id=employee.id,
                                  contract_number=token, contract_type="employment",
                                  start_date=date(2025, 1, 1), created_by=actor.id)
    db.add(contract)
    await db.flush()
    return company.id, contract.id, actor.id


async def assert_deduction_identity_rolled_back(conn, company, contract, actor):
    from sqlalchemy import text
    for table, column, value in (("companies", "id", company),
                                 ("employees", "company_id", company),
                                 ("employment_contracts", "id", contract),
                                 ("users", "id", actor)):
        assert await conn.scalar(text(f"SELECT count(*) FROM {table} WHERE {column}=:value"),
                                 {"value": value}) == 0


@pytest_asyncio.fixture
async def migrated_evidence_engine(request):
    async with migrated_evidence_context(getattr(request, "param", "payroll"), request.node.nodeid) as engine:
        yield engine

from app.api.v1.accounting_controls import router as accounting_controls_router
from app.api.v1.input_vat_credit_claims import router as input_vat_credit_claims_router
from app.api.v1.tax_invoices import router as tax_invoices_router
from app.api.v1.tax_invoice_corrections import router as tax_invoice_corrections_router
from app.api.v1.output_vat_controls import router as output_vat_controls_router
from app.api.v1.order_vat_advances import router as order_vat_advances_router
from fastapi import FastAPI

from app.api.v1.accounts import router as accounts_router
from app.api.v1.accounting_periods import router as accounting_periods_router
from app.api.v1.auth import router as auth_router
from app.api.v1.companies import router as companies_router
from app.api.v1.counterparties import router as counterparties_router
from app.api.v1.payments import router as payments_router
from app.api.v1.bank_accounts import router as bank_accounts_router
from app.api.v1.bank_statements import router as bank_statements_router
from app.api.v1.cash_desks import router as cash_desks_router
from app.api.v1.cash_documents import router as cash_documents_router
from app.api.v1.counterparty_open_items import router as counterparty_open_items_router
from app.api.v1.contracts import router as contracts_router
from app.api.v1.company_users import router as company_users_router
from app.api.v1.documents import router as documents_router
from app.api.v1.trade_documents import router as trade_documents_router
from app.api.v1.products import router as products_router
from app.api.v1.warehouses import router as warehouses_router
from app.api.v1.journal_entries import router as journal_entries_router
from app.api.v1.opening_balances import router as opening_balances_router
from app.api.v1.general_ledger import router as general_ledger_router
from app.api.v1.trial_balance import router as trial_balance_router
from app.api.v1.accounting_rules import router as accounting_rules_router
from app.api.v1.purchase_landed_costs import router as purchase_landed_costs_router
from app.api.v1.purchase_quotes import router as purchase_quotes_router

app = FastAPI(
    title="ERP System API",
    version="1.0.0",
)

app.include_router(accounting_controls_router, prefix="/api/v1")


app.include_router(
    auth_router,
    prefix="/api/v1",
)

app.include_router(
    companies_router,
    prefix="/api/v1",
)

app.include_router(
    company_users_router,
    prefix="/api/v1",
)

app.include_router(
    accounting_periods_router,
    prefix="/api/v1",
)

app.include_router(
    accounts_router,
    prefix="/api/v1",
)

app.include_router(
    documents_router,
    prefix="/api/v1",
)

app.include_router(
    products_router,
    prefix="/api/v1",
)

app.include_router(
    counterparties_router,
    prefix="/api/v1",
)

app.include_router(
    payments_router,
    prefix="/api/v1",
)
app.include_router(
    counterparty_open_items_router,
    prefix="/api/v1",
)


app.include_router(
    contracts_router,
    prefix="/api/v1",
)

app.include_router(
    trade_documents_router,
    prefix="/api/v1",
)
app.include_router(
    warehouses_router,
    prefix="/api/v1",
)

app.include_router(
    journal_entries_router,
    prefix="/api/v1",
)
app.include_router(opening_balances_router, prefix="/api/v1")

app.include_router(
    general_ledger_router,
    prefix="/api/v1",
)

app.include_router(
    trial_balance_router,
    prefix="/api/v1",
)

app.include_router(
    accounting_rules_router,
    prefix="/api/v1",
)

app.include_router(purchase_landed_costs_router, prefix="/api/v1")
app.include_router(purchase_quotes_router, prefix="/api/v1")

@app.get("/")
async def root():
    return {"message": "ERP API is running"}


@app.get("/health")
async def health():
    return {"status": "ok"}
app.include_router(
    bank_accounts_router,
    prefix="/api/v1",
)

app.include_router(
    bank_statements_router,
    prefix="/api/v1",
)

app.include_router(
    cash_desks_router,
    prefix="/api/v1",
)
app.include_router(
    cash_documents_router,
    prefix="/api/v1",
)

from app.api.v1.company_vat_policies import router as company_vat_policies_router
from app.api.v1.vat_declarations import router as vat_declarations_router
app.include_router(company_vat_policies_router, prefix='/api/v1')

app.include_router(order_vat_advances_router, prefix='/api/v1')

app.include_router(output_vat_controls_router, prefix="/api/v1")

app.include_router(input_vat_credit_claims_router, prefix="/api/v1")
app.include_router(tax_invoices_router, prefix="/api/v1")
app.include_router(tax_invoice_corrections_router, prefix="/api/v1")
app.include_router(vat_declarations_router, prefix="/api/v1")

from app.api.v1.vat_registers import router as vat_registers_router
app.include_router(vat_registers_router, prefix="/api/v1")

from app.api.v1.year_end_closings import router as year_end_closings_router
from app.api.v1.fixed_assets import router as fixed_assets_router
from app.api.v1.fixed_asset_repair_improvements import router as fixed_asset_repair_improvements_router
from app.api.v1.fixed_asset_revaluation_impairments import router as fixed_asset_revaluation_impairments_router
from app.api.v1.fixed_asset_disposals import router as fixed_asset_disposals_router
from app.api.v1.fixed_asset_acquisitions import router as fixed_asset_acquisitions_router
from app.api.v1.fixed_asset_commissionings import router as fixed_asset_commissionings_router
from app.api.v1.fixed_asset_depreciations import router as fixed_asset_depreciations_router
app.include_router(year_end_closings_router, prefix="/api/v1")
app.include_router(fixed_assets_router, prefix="/api/v1")
app.include_router(fixed_asset_repair_improvements_router, prefix="/api/v1")
app.include_router(fixed_asset_revaluation_impairments_router, prefix="/api/v1")
app.include_router(fixed_asset_disposals_router, prefix="/api/v1")
app.include_router(fixed_asset_acquisitions_router, prefix="/api/v1")
app.include_router(fixed_asset_commissionings_router, prefix="/api/v1")
app.include_router(fixed_asset_depreciations_router, prefix="/api/v1")

from app.api.v1.fixed_asset_reports import router as fixed_asset_reports_router
app.include_router(fixed_asset_reports_router, prefix="/api/v1")

from app.api.v1.employees import router as employees_router
from app.api.v1.employment_structure import router as employment_structure_router
from app.api.v1.employee_salary_rates import router as employee_salary_rates_router
from app.api.v1.time_attendance import router as time_attendance_router
from app.api.v1.leave_requests import router as leave_requests_router
from app.api.v1.payroll import router as payroll_router
from app.api.v1.payroll_regulatory_reports import router as payroll_regulatory_reports_router
from app.api.v1.payroll_statutory import router as payroll_statutory_router
from app.api.v1 import payroll_calculations as payroll_calculations_api
from app.api.v1 import payroll_advances
from app.api.v1 import payroll_deductions
app.include_router(employees_router, prefix="/api/v1")
app.include_router(employment_structure_router, prefix="/api/v1")
app.include_router(employee_salary_rates_router, prefix="/api/v1")
app.include_router(time_attendance_router, prefix="/api/v1")
app.include_router(leave_requests_router, prefix="/api/v1")
app.include_router(payroll_router, prefix="/api/v1")
app.include_router(payroll_regulatory_reports_router, prefix="/api/v1")
app.include_router(payroll_calculations_api.router, prefix="/api/v1")
app.include_router(payroll_statutory_router, prefix="/api/v1")

from app.api.v1.hr_history import router as hr_history_router
from app.api.v1.payroll_accounting import router as payroll_accounting_router
from app.api.v1.payroll_disbursements import router as payroll_disbursements_router
app.include_router(hr_history_router, prefix="/api/v1")
app.include_router(payroll_accounting_router)
app.include_router(payroll_disbursements_router, prefix="/api/v1")

from app.api.v1.employment_events import router as employment_events_router
app.include_router(employment_events_router, prefix='/api/v1')
from app.api.v1.payroll_opening import router as payroll_opening_router
app.include_router(payroll_opening_router, prefix='/api/v1')
from app.api.v1.payroll_supplements import router as payroll_supplements_router
app.include_router(payroll_supplements_router, prefix='/api/v1')
app.include_router(payroll_advances.router, prefix="/api/v1")
app.include_router(payroll_deductions.router, prefix="/api/v1")

from app.api.v1.payroll_leave_pay import router as payroll_leave_pay_router
app.include_router(payroll_leave_pay_router, prefix='/api/v1')

from app.api.v1.payroll_tax_policy import router as payroll_tax_policy_router
app.include_router(payroll_tax_policy_router, prefix='/api/v1')
from app.api.v1.payroll_tax_policy_corrections import router as payroll_tax_policy_corrections_router
app.include_router(payroll_tax_policy_corrections_router, prefix='/api/v1')
from app.api.v1.payroll_psp import router as payroll_psp_router
app.include_router(payroll_psp_router, prefix='/api/v1')
from app.api.v1.payroll_psp_recalculations import router as payroll_psp_recalculations_router
app.include_router(payroll_psp_recalculations_router, prefix='/api/v1')

from app.api.v1.payroll_tax_evidence import router as payroll_tax_evidence_router
app.include_router(payroll_tax_evidence_router, prefix="/api/v1")

from app.api.v1.payroll_insurance_evidence import router as payroll_insurance_evidence_router
app.include_router(payroll_insurance_evidence_router, prefix='/api/v1')

from app.api.v1.payroll_insurance_funding import router as payroll_insurance_funding_router
app.include_router(payroll_insurance_funding_router, prefix='/api/v1')

from app.api.v1.payroll_tax_remittance import router as payroll_tax_remittance_router
app.include_router(payroll_tax_remittance_router, prefix='/api/v1')

from app.api.v1.payroll_leave_balances import router as payroll_leave_balances_router
app.include_router(payroll_leave_balances_router, prefix='/api/v1')

from app.api.v1.payroll_sick_correction_applications import router as payroll_sick_correction_applications_router
app.include_router(payroll_sick_correction_applications_router, prefix='/api/v1')
from app.api.v1.payroll_leave_corrections import router as payroll_leave_corrections_router
app.include_router(payroll_leave_corrections_router, prefix='/api/v1')

from app.api.v1.payroll_attendance_corrections import router as payroll_attendance_corrections_router
app.include_router(payroll_attendance_corrections_router, prefix='/api/v1')

from app.api.v1.payroll_income_dates import router as payroll_income_dates_router
app.include_router(payroll_income_dates_router, prefix='/api/v1')

from app.api.v1.payroll_severance_corrections import router as payroll_severance_corrections_router
app.include_router(payroll_severance_corrections_router, prefix='/api/v1')

from app.api.v1.payroll_d6_evidence import router as payroll_d6_evidence_router
app.include_router(payroll_d6_evidence_router, prefix="/api/v1")

from app.api.v1.payroll_minimum_wage_corrections import router as payroll_minimum_wage_corrections_router
app.include_router(payroll_minimum_wage_corrections_router, prefix="/api/v1")

from app.api.v1.payroll_income_classifications import router as payroll_income_classifications_router
app.include_router(payroll_income_classifications_router, prefix='/api/v1')

from app.api.v1.payroll_psp_recovery import router as payroll_psp_recovery_router
app.include_router(payroll_psp_recovery_router, prefix='/api/v1')

from app.api.v1.payroll_employment_expansions import router as payroll_employment_expansions_router
app.include_router(payroll_employment_expansions_router, prefix="/api/v1")

from app.api.v1.payroll_personnel_reporting_facts import router as payroll_personnel_reporting_facts_router
app.include_router(payroll_personnel_reporting_facts_router, prefix='/api/v1')

from app.api.v1.payroll_mapping_review import router as payroll_mapping_review_router
app.include_router(payroll_mapping_review_router, prefix="/api/v1")

from app.api.v1.payroll_annex_archives import router as payroll_annex_archives_router
app.include_router(payroll_annex_archives_router, prefix="/api/v1")

from app.api.v1.payroll_annex_panel import router as payroll_annex_panel_router
app.include_router(payroll_annex_panel_router, prefix="/api/v1")

from app.api.v1.payroll_setup import router as payroll_setup_router
app.include_router(payroll_setup_router, prefix="/api/v1")

from app.api.v1.profit_tax import router as profit_tax_router
app.include_router(profit_tax_router, prefix="/api/v1")

from app.api.v1.management import router as management_router
app.include_router(management_router, prefix="/api/v1")

from app.api.v1.budget import router as budget_router
app.include_router(budget_router, prefix="/api/v1")

from app.api.v1.treasury import router as treasury_router
app.include_router(treasury_router, prefix="/api/v1")

from app.api.v1.fx import router as fx_router
app.include_router(fx_router, prefix="/api/v1")

from app.api.v1.reports import router as reports_router
app.include_router(reports_router, prefix="/api/v1")

from app.services.control_identity import ControlTrace
app.add_middleware(ControlTrace)

from app.api.v1.control import router as control_router
app.include_router(control_router, prefix="/api/v1")

from app.api.v1.exchange import router as exchange_router
app.include_router(exchange_router, prefix="/api/v1")

from app.api.v1.desk import router as desk_router
app.include_router(desk_router)


from app.api.v1.office_copies import router as office_copies_router
app.include_router(office_copies_router, prefix="/api/v1")

from app.api.v1.opening_wizard import router as opening_wizard_router
app.include_router(opening_wizard_router, prefix="/api/v1")

from app.api.v1.team import router as team_router

app.include_router(team_router, prefix="/api/v1")

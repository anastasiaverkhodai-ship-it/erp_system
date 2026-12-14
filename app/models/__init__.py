from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.bank_statement import BankStatement
from app.models.bank_statement_line import BankStatementLine
from app.models.accounting_period import AccountingPeriod
from app.models.audit_log import AuditLog
from app.models.company import Company
from app.models.counterparty import Counterparty
from app.models.contract import Contract
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.document_line import DocumentLine
from app.models.permission import Permission
from app.models.product import Product
from app.models.role import Role
from app.models.stock_ledger import StockLedger, StockMovementType
from app.models.stock_lot import StockLot
from app.models.stock_lot_consumption import StockLotConsumption
from app.models.inventory_cost_entry import InventoryCostEntry
from app.models.idempotency_record import IdempotencyRecord
from app.models.idempotency_result import IdempotencyResult
from app.models.outbox_event import OutboxEvent
from app.models.outbox_delivery_attempt import OutboxDeliveryAttempt
from app.models.moving_average_balance import MovingAverageBalance
from app.models.moving_average_movement import MovingAverageMovement
from app.models.user import User
from app.models.user_company import user_companies
from app.models.user_company_role import UserCompanyRole
from app.models.warehouse import Warehouse
from app.models.stock_balance import StockBalance
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.models.accounting_rule import AccountingRule
from app.models.accounting_rule_line import (
    AccountingAmountSource,
    AccountingRuleLine,
    AccountingRuleSide,
)
from app.models.rbac import (
    role_permissions,
    user_roles,
)
from app.models.recalculation_request import RecalculationRequest
from app.models.reservation_movement import ReservationMovement
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.models.trade_fulfillment import TradeFulfillment
from app.models.trade_fulfillment_line import TradeFulfillmentLine

from app.models.counterparty_open_item import (
    CounterpartyOpenItem,
)
from app.models.invoice_fulfillment_allocation import InvoiceFulfillmentAllocation
from app.models.input_vat_fulfillment_bridge_event import InputVatFulfillmentBridgeEvent

from app.models.payment import Payment
from app.models.payment_settlement_allocation import (
    PaymentSettlementAllocation,
)
from app.models.tax_calculation import TaxCalculation
from app.models.tax_recognition_event import TaxRecognitionEvent
from app.models.sales_recognition_event import SalesRecognitionEvent
from app.models.tax_credit_evidence import TaxCreditEvidence
from app.models.vat_advance_bridge_event import VatAdvanceBridgeEvent
from app.models.supplier_advance_clearing_event import SupplierAdvanceClearingEvent
from app.models.customer_advance_clearing_event import CustomerAdvanceClearingEvent
from app.models.trade_return_event import TradeReturnEvent
from app.models.trade_value_correction_event import TradeValueCorrectionEvent
from app.models.purchase_value_correction_allocation_event import PurchaseValueCorrectionAllocationEvent
from app.models.sales_return_recognition_event import SalesReturnRecognitionEvent

from app.models.sales_return_cost_restoration_event import (
    SalesReturnCostRestorationEvent,
)
from app.models.sales_return_cost_restoration_fifo_slice import (
    SalesReturnCostRestorationFifoSlice,
)

from app.models.purchase_return_recognition_event import (
    PurchaseReturnRecognitionEvent,
)

from app.models.purchase_return_vat_adjustment_event import (
    PurchaseReturnVatAdjustmentEvent,
)

from app.models.purchase_return_input_vat_credit_correction_event import (
    PurchaseReturnInputVatCreditCorrectionEvent,
)
from app.models.purchase_value_correction_fifo_impact_event import PurchaseValueCorrectionFifoImpactEvent
from app.models.purchase_value_correction_moving_average_replay_event import PurchaseValueCorrectionMovingAverageReplayEvent

from app.models.purchase_value_correction_vat_adjustment_event import PurchaseValueCorrectionVatAdjustmentEvent

from app.models.purchase_value_correction_input_vat_credit_correction_event import PurchaseValueCorrectionInputVatCreditCorrectionEvent
from app.models.warehouse_transfer_event import WarehouseTransferEvent
from app.models.inventory_count_event import InventoryCountEvent
from app.models.inventory_count_variance_event import InventoryCountVarianceDirection, InventoryCountVarianceEvent
from app.models.warehouse_transfer_line import WarehouseTransferLine
from app.models.warehouse_transfer_valuation_layer import WarehouseTransferValuationLayer

from app.models.bank_statement_reconciliation import (
    BankStatementReconciliation,
    BankStatementReconciliationActiveLink,
)

from app.models.cash_desk import CashDesk

from app.models.cash_document import CashDocument

from app.models.price_type import PriceType
from app.models.product_price import ProductPrice

from app.models.purchase_landed_cost_event import PurchaseLandedCostEvent
from app.models.purchase_landed_cost_allocation_event import (
    PurchaseLandedCostAllocationEvent,
)

from app.models.purchase_landed_cost_capitalization import PurchaseLandedCostCapitalization
from app.models.purchase_landed_cost_valuation_event import PurchaseLandedCostValuationEvent
from app.models.purchase_quote import PurchaseQuote

from app.models.company_vat_policy import CompanyVatPolicy
from app.models.counterparty_vat_registration import CounterpartyVatRegistration
from app.models.order_vat_advance import OrderVatAdvance, OrderVatAdvanceLine, OrderVatAdvanceTransfer
from app.models.input_vat_credit_claim import InputVatCreditClaim
from app.models.product_tax_classification import ProductTaxClassification
from app.models.tax_invoice import TaxInvoice
from app.models.tax_invoice_credit_evidence_link import TaxInvoiceCreditEvidenceLink
from app.models.tax_invoice_line import TaxInvoiceLine
from app.models.tax_invoice_registration_event import TaxInvoiceRegistrationEvent
from app.models.tax_invoice_correction import TaxInvoiceCorrection
from app.models.tax_invoice_correction_line import TaxInvoiceCorrectionLine
from app.models.tax_invoice_correction_registration_event import TaxInvoiceCorrectionRegistrationEvent

from app.models.vat_declaration import VatDeclaration
from app.models.vat_declaration_source_line import VatDeclarationSourceLine
from app.models.vat_declaration_carry_forward_line import VatDeclarationCarryForwardLine
from app.models.vat_declaration_status_event import VatDeclarationStatusEvent
from app.models.vat_declaration_export_artifact import VatDeclarationExportArtifact
from app.models.opening_balance import OpeningBalance

from app.models.year_end_closing import YearEndClosing

from app.models.opening_balance_detail import OpeningBalanceDetail
from app.models.fixed_asset import (
    FixedAsset,
    FixedAssetCardHistory,
    FixedAssetDepreciationMethod,
    FixedAssetGroup,
    FixedAssetLocation,
    FixedAssetResponsiblePerson,
    FixedAssetStatus,
)

from app.models.fixed_asset_acquisition import FixedAssetAcquisitionCost, FixedAssetAcquisitionCostType
from app.models.fixed_asset_commissioning import FixedAssetCommissioning
from app.models.fixed_asset_opening_balance import FixedAssetOpeningBalance
from app.models.fixed_asset_depreciation import FixedAssetDepreciation
from app.models.fixed_asset_repair_improvement import (
    FixedAssetRepairImprovement,
    FixedAssetRepairImprovementType,
)

from app.models.fixed_asset_revaluation_impairment import FixedAssetRevaluationImpairment, FixedAssetRevaluationImpairmentType
from app.models.fixed_asset_disposal import FixedAssetDisposal
from app.models.employee import Employee, EmployeeStatus
from app.models.department import Department
from app.models.position import Position
from app.models.employment_contract import EmploymentContract

from app.models.hr_change import HRChange
from app.models.employee_salary_rate import EmployeeSalaryRate, SalaryRateType

from app.models.time_attendance import (
    AttendanceRecord,
    AttendanceSource,
    AttendanceStatus,
    EmploymentScheduleAssignment,
    WorkSchedule,
    WorkScheduleDay,
)
from app.models.leave_request import LeaveRequest, LeaveRequestStatus, LeaveType

from app.models.payroll import (
    PayrollInput,
    PayrollInputSalarySlice,
    PayrollInputSource,
    PayrollPeriod,
    PayrollPeriodStatus,
    PayrollCalculation,
    PayrollCalculationLine,
    PayrollCalculationStatus,
)
from app.models.payroll_statutory import PayrollStatutoryComponent, PayrollStatutoryRate, PayrollStatutoryResult, PayrollStatutoryResultLine

from app.models.payroll_payslip import PayrollPayslip, PayrollPayslipLine

from app.models.payroll_disbursement import PayrollDisbursement
from app.models.employment_event import EmploymentEvent
from app.models.payroll_opening import PayrollOpeningPackage, PayrollOpeningDebt, PayrollEarningsHistory, PayrollLeaveOpening
from app.models.payroll_supplement import PayrollSupplement

from app.models.payroll_advance import PayrollAdvance

from app.models.payroll_deduction import PayrollDeductionInstruction
from app.models.payroll_deduction_legal_evidence import PayrollDeductionLegalEvidence
from app.models.payroll_deduction_result import PayrollDeductionResult, PayrollDeductionResultLine
from app.models.payroll_vacation import PayrollVacationCalculation, PayrollVacationCalculationSource
from app.models.payroll_sick_leave import (
    PayrollSickLeaveCalculation,
    PayrollSickLeaveCalculationSource,
)

from app.models.payroll_tax import (
    PayrollEmployeeTaxProfile,
    PayrollStatutoryBaseMode,
    PayrollStatutoryBaseRule,
    PayrollTaxProfileCategory,
)
from app.models.payroll_correction import PayrollCorrection

from app.models.payroll_regulatory_report import (
    PayrollRegulatoryReport,
    PayrollRegulatoryReportKind,
    PayrollRegulatoryReportRow,
    PayrollRegulatoryReportStatus,
)


# Payroll employee tax documentary evidence
from app.models.payroll_employee_tax_evidence import PayrollEmployeeTaxEvidence

from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_insurance_funding import PayrollInsuranceFunding, PayrollInsuranceFundingLine

from app.models.payroll_tax_remittance import PayrollTaxRemittance, PayrollTaxRemittanceLine

from app.models.payroll_deduction_rule_approval import PayrollDeductionRuleApproval

from app.models.payroll_deduction_rule_approval_event import PayrollDeductionRuleApprovalEvent
from app.models.payroll_deduction_remainder import PayrollDeductionRemainder, PayrollDeductionRemainderEvent

from app.models.payroll_deduction_remittance import (
    PayrollDeductionRemittancePlan,
    PayrollDeductionRemittanceEvent,
)

from app.models.payroll_deduction_beneficiary import PayrollDeductionBeneficiary
from app.models.payroll_deduction_execution import (
    PayrollDeductionAssessment, PayrollWithholdingBatch, PayrollWithholdingLine,
    PayrollRecipientRemittance, PayrollRecipientRemittanceLine,
)
from app.models.payroll_leave_balance import PayrollLeaveAccount, PayrollLeaveBalanceEntry, PayrollLeaveAccrual
from app.models.payroll_leave_compensation import PayrollLeaveCompensation, PayrollLeaveCompensationLine

from app.models.payroll_leave_compensation import PayrollLeaveCompensationReversal
from app.models.payroll_termination_severance import PayrollTerminationSeverance

from app.models.payroll_severance_statutory_record import PayrollSeveranceStatutoryRecord

from app.models.payroll_sick_correction_application import (
    PayrollSickCorrectionApplication, PayrollSickPayrollRevision,
)

from app.models.payroll_sick_return import PayrollSickReturn

from app.models.payroll_sick_correction import PayrollSickCorrection

from app.models.payroll_leave_correction import PayrollLeaveCorrection

from app.models.payroll_attendance_correction import PayrollAttendanceCorrectionRequest, PayrollAttendanceCorrection

from app.models.payroll_income_dates import PayrollIncomeDateRequest, PayrollIncomeDateApproval

from app.models.payroll_taxpayer_identity_review import PayrollTaxpayerIdentityReview

from app.models.payroll_d6_evidence import PayrollD6Evidence, PayrollD6EvidenceReview

from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_bank_batch import PayrollBankBatch, PayrollBankBatchAllocation

from app.models.payroll_regulatory_aggregate_snapshot import PayrollRegulatoryAggregateSnapshot
from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact

from app.models.payroll_short_insurance_earnings import PayrollShortInsuranceEarnings

from app.models.payroll_tax_policy_correction import (
    PayrollTaxPolicyCorrectionRequest, PayrollTaxPolicyCorrectionReview,
    PayrollCalculationTaxPolicyBinding,
)

from app.models.payroll_psp import (PayrollPSPDocument, PayrollPSPClaim, PayrollPSPClaimReview,
    PayrollPSPMonthlyDecision, PayrollCalculationPSPBinding)

from app.models.payroll_minimum_wage_correction import PayrollMinimumWageCorrectionRequest, PayrollMinimumWageCorrectionReview

from app.models.payroll_income_classification import PayrollIncomeClassificationRequest, PayrollIncomeClassificationReview

from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvidence, PayrollPSPRecoveryCase, PayrollPSPRecoveryReview, PayrollPSPRecoveryEvent, PayrollPSPRestorationProof

from app.models.payroll_employment_expansion import PayrollEmploymentExpansionRequest, PayrollEmploymentExpansionReview

from app.models.payroll_personnel_reporting_fact import PayrollPersonnelReportingFact, PayrollPersonnelReportingFactReview

from app.models.payroll_mapping_review import PayrollMappingReviewEvent
from app.models.payroll_product_review import PayrollProductReviewEvent

from app.models.payroll_annex_archive import PayrollAnnexArchive

from app.models.profit_tax import ProfitTaxProfile, ProfitTaxDraft, ProfitTaxPosting

from app.models.management import ManagementCenter, ManagementReport
from app.models.budget import BudgetPlan
from app.models.treasury import TreasuryEvent

from app.models.fx import FxEvent
from app.models.control_audit import ControlAudit
from app.models.control import ControlEvent, ControlFence
from app.models.exchange import ExchangeEvent, ExchangeFile

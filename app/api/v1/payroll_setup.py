"""One private payroll setup screen. Writes go through the existing ERP routes."""
from pathlib import Path
import secrets

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.api.deps import get_current_user
from app.api.v1.payroll_annex_archives import ConfidentialRoute, Identifier, Reader, Session
from app.models.company import Company
from app.models.employee import Employee
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence as Insurance
from app.models.payroll_psp import PayrollPSPDocument as Document
from app.models.permission import Permission
from app.models.rbac import role_permissions, user_roles
from app.models.user import User
from app.models.user_company import user_companies
from app.models.user_company_role import UserCompanyRole as Assignment
from app.services.payroll_mapping_review_service import READ_DECISION, SET_POLICY, profile_rights


router = APIRouter(prefix="/payroll-setup", tags=["Налаштування зарплати"], route_class=ConfidentialRoute)


@router.get("/panel", response_class=HTMLResponse)
async def panel():
    assets = Path(__file__).resolve().parents[2] / "data"
    nonce = secrets.token_urlsafe(24)
    html = (assets / "payroll_setup.html").read_text(encoding="utf-8")
    script = (assets / "payroll_setup.js").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__NONCE__", nonce).replace("__SCRIPT__", script), headers={
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    })


@router.get("/access")
async def access(db: Session, actor: User = Depends(get_current_user)):
    """Display hints only. Every write and protected read rechecks its own permission."""
    create = await db.scalar(select(Permission.id).join(
        role_permissions, role_permissions.c.permission_id == Permission.id
    ).join(user_roles, user_roles.c.role_id == role_permissions.c.role_id).where(
        user_roles.c.user_id == actor.id, Permission.name == "companies.create").limit(1))
    granted = await db.execute(select(Assignment.company_id, Permission.name).select_from(Assignment)
        .join(Company, Company.id == Assignment.company_id)
        .join(user_companies, (user_companies.c.company_id == Company.id)
              & (user_companies.c.user_id == Assignment.user_id))
        .join(role_permissions, role_permissions.c.role_id == Assignment.role_id)
        .join(Permission, Permission.id == role_permissions.c.permission_id)
        .where(Assignment.user_id == actor.id, Assignment.is_active.is_(True), Company.is_active.is_(True),
               Permission.name.in_(("companies.update", "employees.read", "employees.manage",
                                    READ_DECISION, SET_POLICY))).distinct())
    by_company = {}
    for company, permission in granted:
        by_company.setdefault(company, set()).add(permission)
    permissions = {}
    for company, codes in by_company.items():
        basic = codes - {READ_DECISION, SET_POLICY}
        effective = basic | profile_rights(codes, product=False)
        if effective:
            permissions[company] = sorted(effective)
    return dict(can_create=create is not None, permissions=permissions)


@router.get("/companies/{company_id}/employees/{employee_id}/records")
async def records(company_id: Identifier, employee_id: Identifier, db: Session, actor: Reader):
    """Show references only. Never return uploaded bytes, insurance details or archive paths."""
    member = await db.scalar(select(Employee.id).join(user_companies,
        user_companies.c.company_id == Employee.company_id).where(
        Employee.company_id == company_id, Employee.id == employee_id, user_companies.c.user_id == actor.id))
    if member is None:
        raise HTTPException(404, "Employee unavailable")
    documents = (await db.execute(select(
        Document.id, Document.document_kind, Document.internal_registration_id, Document.received_on,
    ).where(Document.employee_id == employee_id, Document.company_id == company_id)
        .order_by(Document.received_on.desc(), Document.id.desc()))).mappings().all()
    insurance = (await db.execute(select(
        Insurance.id, Insurance.case_start, Insurance.issued_on, Insurance.status,
    ).where(Insurance.employee_id == employee_id, Insurance.company_id == company_id)
        .order_by(Insurance.case_start.desc(), Insurance.id.desc()))).mappings().all()
    return dict(employee_id=employee_id, company_id=company_id, documents=documents, insurance=insurance)

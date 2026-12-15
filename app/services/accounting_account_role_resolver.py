from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.company import Company
from app.services.chart_of_accounts_template_types import ChartOfAccountsTemplateType
from app.services.accounting_account_roles import (
    AccountingAccountRole,
)
from app.services.ukrainian_chart_working_profiles import (
    get_ukrainian_chart_working_profile,
)


class AccountingAccountRoleResolutionError(
    Exception
):
    pass


class AccountingCompanyNotFoundError(
    AccountingAccountRoleResolutionError
):
    pass


class AccountingRoleNotConfiguredError(
    AccountingAccountRoleResolutionError
):
    pass


class AccountingRoleAccountInvalidError(
    AccountingAccountRoleResolutionError
):
    pass


_PAYROLL_TAX_ROLES = frozenset((
    AccountingAccountRole.PAYROLL_PIT_PAYABLE,
    AccountingAccountRole.PAYROLL_MILITARY_LEVY_PAYABLE,
))


def _payroll_tax_codes(role_to_code, by_code):
    """Distinguish a flat legacy ledger from the hierarchical 291 chart."""
    parent = by_code.get("64")
    if parent is None or not parent.is_system or not parent.is_active or parent.account_type != "liability":
        raise AccountingRoleAccountInvalidError("Missing or invalid system account 64")
    # Older standalone payroll ledgers used a system leaf 64. Never route
    # around a blocked, partial or incorrectly linked chart by falling back.
    if parent.is_postable:
        if any(code != "64" and code.startswith("64") for code in by_code):
            raise AccountingRoleAccountInvalidError("Postable 64 conflicts with its subaccounts")
        return {r: ("64" if r in _PAYROLL_TAX_ROLES else c) for r, c in role_to_code.items()}

    for code in ("641", "642"):
        leaf = by_code.get(code)
        if (leaf is None or leaf.parent_id != parent.id or not leaf.is_system or not leaf.is_active
                or not leaf.is_postable or leaf.account_type != "liability"
                or leaf.normal_balance != "debit_credit"):
            raise AccountingRoleAccountInvalidError(f"Invalid payroll tax subaccount {code} under 64")
    return role_to_code


async def resolve_company_account_roles(
    db: AsyncSession,
    *,
    company_id: int,
    roles: Iterable[
        AccountingAccountRole
    ],
) -> dict[
    AccountingAccountRole,
    Account,
]:
    requested_roles = tuple(
        dict.fromkeys(
            roles
        )
    )

    if not requested_roles:
        return {}

    company = (
        await db.execute(
            select(
                Company
            ).where(
                Company.id
                == company_id,
                Company.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()

    if company is None:
        raise AccountingCompanyNotFoundError(
            "Active company not found"
        )

    profile = (
        get_ukrainian_chart_working_profile(
            company.chart_of_accounts_template
        )
    )

    role_to_code: dict[
        AccountingAccountRole,
        str,
    ] = {}

    missing_roles: list[
        AccountingAccountRole
    ] = []

    for role in requested_roles:
        code = (
            profile.get_code_or_none(
                role
            )
        )

        if code is None:
            missing_roles.append(
                role
            )
            continue

        role_to_code[
            role
        ] = code

    if missing_roles:
        raise AccountingRoleNotConfiguredError(
            "Accounting account roles are not "
            "configured for company chart "
            f"template "
            f"{company.chart_of_accounts_template.value}: "
            + ", ".join(
                role.value
                for role
                in missing_roles
            )
        )

    codes = tuple(
        dict.fromkeys(
            role_to_code.values()
        )
    )

    split_payroll = (profile.template_type == ChartOfAccountsTemplateType.GENERAL_291
                     and not _PAYROLL_TAX_ROLES.isdisjoint(role_to_code))
    selection = Account.code.in_(codes)
    if split_payroll:
        selection = selection | Account.code.like("64%")

    accounts = tuple(
        (
            await db.execute(
                select(
                    Account
                ).where(
                    Account.company_id
                    == company_id,
                    selection,
                )
            )
        ).scalars().all()
    )

    account_by_code = {
        account.code: account
        for account
        in accounts
    }

    if split_payroll:
        role_to_code = _payroll_tax_codes(role_to_code, account_by_code)

    resolved: dict[
        AccountingAccountRole,
        Account,
    ] = {}

    for role, code in role_to_code.items():
        account = (
            account_by_code.get(
                code
            )
        )

        if account is None:
            raise AccountingRoleAccountInvalidError(
                f"Accounting account {code} "
                f"for role {role.value} "
                "does not exist"
            )

        if not account.is_system:
            raise AccountingRoleAccountInvalidError(
                f"Accounting account {code} "
                f"for role {role.value} "
                "is not a system account"
            )

        if not account.is_active:
            raise AccountingRoleAccountInvalidError(
                f"Accounting account {code} "
                f"for role {role.value} "
                "is inactive"
            )

        if not account.is_postable:
            raise AccountingRoleAccountInvalidError(
                f"Accounting account {code} "
                f"for role {role.value} "
                "is not postable"
            )

        resolved[
            role
        ] = account

    return resolved

"""Initialize one empty migrated installation. Default command validates offline."""
import argparse
import asyncio
from base64 import b64encode
from contextlib import chdir
from getpass import GetPassWarning, getpass
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import warnings

from pydantic import BaseModel, ConfigDict, EmailStr, Field, ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool


class SetupError(ValueError):
    """Safe message without values from the profile, password or database URL."""


class Owner(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: EmailStr = Field(max_length=255)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)


def require(ok, message):
    if not ok:
        raise SetupError(message)


def _unique_pairs(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Повторюється ключ JSON.")
    return result


def _check_data(value):
    if isinstance(value, dict):
        for item in value.values():
            _check_data(item)
    elif isinstance(value, list):
        for item in value:
            _check_data(item)
    elif isinstance(value, str):
        require(value.isprintable(), "Текст містить керівні символи.")


def _distinct(values, field):
    keys = [v.casefold() for v in values if v]
    require(len(keys) == len(set(keys)), f"Повторюється {field}.")


def load_profile(path):
    """No connection, SQL, password or generated identifiers in this step."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_pairs)
    except SetupError:
        raise
    except (OSError, ValueError, RecursionError):
        raise SetupError("Перевірте файл UTF-8 і формат імпорту контрагентів.") from None
    return validate_profile(raw)


def validate_profile(raw):
    """Same validation for file setup and the local wizard. No temporary profile file."""
    from app.schemas.company import CompanyCreate
    from app.schemas.product import ProductCreate
    from app.schemas.warehouse import WarehouseCreate
    from app.services.exchange_data import parse
    from app.services.uom_catalog_service import SYSTEM_UOM_CATALOG, UnitOfMeasureNotFoundError

    class CompanyInput(CompanyCreate):
        model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
        edrpou: str = Field(pattern=r"^[0-9]{8}$")
        vat_number: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$")

    class ProductInput(ProductCreate):
        model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    class WarehouseInput(WarehouseCreate):
        model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    class Profile(BaseModel):
        model_config = ConfigDict(extra="forbid")
        owner: Owner
        company: CompanyInput
        products: list[ProductInput] = Field(default_factory=list)
        warehouses: list[WarehouseInput] = Field(default_factory=list)
        counterparties: list[dict] = Field(default_factory=list)

    try:
        _check_data(raw)
        profile = Profile.model_validate(raw)
        company = profile.company
        require(company.chart_of_accounts_template == "general_291" and
                company.inventory_valuation_method == "fifo", "Початковий профіль підтримує план 291 і FIFO.")
        _distinct((w.name for w in profile.warehouses), "назва складу")
        _distinct((p.sku for p in profile.products), "артикул")
        for product in profile.products:
            SYSTEM_UOM_CATALOG.get(product.base_uom_code.lower())
        parties = [parse("counterparty", _encode(doc), None)[0] for doc in profile.counterparties]
        _distinct([company.edrpou] + [p.edrpou for p in parties], "ЄДРПОУ")
        _distinct([company.vat_number] + [p.vat_number for p in parties], "номер ПДВ")
        _distinct((p.tax_number for p in parties), "податковий номер")
        return profile
    except SetupError:
        raise
    except ValidationError:
        # Never echo supplied field values, even when a password was put in the wrong file.
        raise SetupError("Перевірте склад та формат полів JSON за прикладом.") from None
    except UnitOfMeasureNotFoundError:
        raise SetupError("Вкажіть одиницю з довідника ERP, наприклад pcs або kg.") from None
    except (OSError, ValueError, RecursionError):
        raise SetupError("Перевірте файл UTF-8 і формат імпорту контрагентів.") from None


def _encode(doc):
    return json.dumps(doc, ensure_ascii=False, allow_nan=False).encode()


def destination(url, expected_database):
    try:
        connection = make_url(url)
        valid = connection.drivername == "postgresql+asyncpg" and connection.database == expected_database
        valid = valid and expected_database not in ("postgres", "template0", "template1")
        valid = valid and connection.username and connection.username != "erp_user"
        socket = connection.query.get("host")
        port = connection.query.get("port", "5432")
        valid = valid and not connection.host and connection.port is None
        valid = valid and set(connection.query) <= {"host", "port"}
        valid = valid and isinstance(socket, str) and socket.startswith("/") and "," not in socket
        valid = valid and isinstance(port, str) and port.isascii() and port.isdecimal() and 0 < int(port) < 65536
        valid = valid and re.fullmatch(r"[a-zA-Z0-9_-]+", expected_database)
    except Exception:
        valid = False
    require(valid, "Потрібні окремий власник схеми, локальний сокет і точна назва нової бази.")
    return connection


async def _ensure_role(db, role_name, allowed):
    from app.models.permission import Permission
    from app.models.role import Role
    from app.models.rbac import role_permissions
    role = await db.scalar(select(Role).where(Role.name == role_name))
    if role is None:
        role = Role(name=role_name)
        db.add(role)
        await db.flush()
    current = set(await db.scalars(select(Permission.name).join(
        role_permissions, role_permissions.c.permission_id == Permission.id
    ).where(role_permissions.c.role_id == role.id)))
    require(current <= allowed, f"Роль {role_name} містить непередбачені дозволи.")
    permissions = {p.name: p for p in await db.scalars(select(Permission).where(Permission.name.in_(allowed)))}
    for name in sorted(allowed - permissions.keys()):
        permissions[name] = Permission(name=name)
        db.add(permissions[name])
    await db.flush()
    if allowed - current:
        await db.execute(role_permissions.insert(), [
            dict(role_id=role.id, permission_id=permissions[name].id) for name in sorted(allowed - current)])
    return role.id


async def _admin(db, *, office=False):
    from sqlalchemy import text
    from scripts.seed_role_permissions import ROLE_PERMISSIONS

    allowed = set(ROLE_PERMISSIONS["admin"])
    if office:
        allowed.add("journal_entries.post")
    await _ensure_role(db, "admin", allowed)
    if office:
        # Keep each employee profile within the owner's scope, with no administration.
        for name in ("director", "accountant", "manager", "seller"):
            rights = {p for p in ROLE_PERMISSIONS[name] if p in allowed
                      and not p.startswith(("users.", "companies."))}
            rights.add("companies.read")
            rid = await _ensure_role(db, name, rights)
            await db.execute(text("""
                INSERT INTO erp_team.profiles (role_id,name,permissions)
                VALUES (:rid,:name,:rights)
            """), dict(rid=rid, name=name, rights=sorted(rights)))
    return allowed


async def _populate(db, profile, password, *, office=False):
    from app.api.v1.companies import create_company
    from app.api.v1.management import _access
    from app.api.v1.products import create_product
    from app.api.v1.warehouses import create_warehouse
    from app.schemas.auth import RegisterRequest
    from app.schemas.exchange import FileRequest
    from app.services.auth import register_user
    from app.services.control_identity import _BIND
    from app.services import exchange

    expected = await _admin(db, office=office)
    user = await register_user(RegisterRequest(password=password, **profile.owner.model_dump()), db)
    # identify() supports engine-bound HTTP sessions. Here the owner transaction
    # binds one connection, so use the same local actor statement on that connection.
    await db.execute(_BIND, {"actor": str(user.id)})
    company = await create_company(profile.company, current_user=user, db=db)
    access = await _access(db, company.id, user.id)
    require(access.rights == expected, "Невідповідні дозволи першого користувача.")
    access.check("warehouse.create", "products.create")
    for row in profile.warehouses:
        await create_warehouse(company.id, row, db=db)
    for row in profile.products:
        await create_product(company.id, row, db=db)
    for i, row in enumerate(profile.counterparties):
        await exchange.create(db, access, FileRequest(
            flow="import", kind="counterparty", request_key=f"release-party-{i:08d}",
            content=b64encode(_encode(row)).decode("ascii")))
    await db.commit()
    return {"company_id": company.id, "user_id": user.id}


async def provision(profile, password, url, expected_database, *, office=False, factors=None):
    destination_url = destination(url, expected_database)
    if office:
        require(expected_database == "erp_workspace" and destination_url.username == "erp_installer"
                and Path(destination_url.query["host"]).parts[-2:] == ("Office", "cluster"),
                "Потрібна нова локальна інсталяція ERP.")
    require(isinstance(password, str) and len(password.strip()) >= 12,
            "Виберіть пароль із щонайменше 12 символів.")
    engine = create_async_engine(destination_url, poolclass=NullPool, hide_parameters=True, echo=False)
    try:
        # Reused ERP handlers may commit their own savepoints. Only this outer transaction
        # can make the company, credentials, permissions and directories visible together.
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL search_path TO public"))
            identity = (await conn.execute(text("""
                select current_database(), current_user, inet_server_addr() is null
            """))).one()
            require(identity[:3] == (expected_database, destination_url.username, True),
                    "Невірна база, з’єднання або обліковий запис.")
            require(await conn.scalar(text("select bool_and(relowner = current_user::regrole) from pg_class "
                "where oid in ('public.users'::regclass,'public.companies'::regclass)")),
                "Використайте окремого власника таблиць інсталяції.")
            require((await conn.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
                    == ["p21ex261214"], "Спочатку перевірте міграції нової бази.")
            await conn.execute(text("""LOCK TABLE users, companies, roles, permissions, role_permissions,
                user_roles, user_companies, user_company_roles IN SHARE ROW EXCLUSIVE MODE NOWAIT"""))
            require(not await conn.scalar(text("select exists(select from users) or exists(select from companies)")),
                    "База вже містить користувачів або компанії. Налаштування зупинено.")
            async with AsyncSession(bind=conn, join_transaction_mode="create_savepoint",
                                    expire_on_commit=False) as db:
                if office:
                    profile.owner.email = profile.owner.email.casefold()
                result = await _populate(db, profile, password, office=office)
                if factors is not None:
                    require(office, "Невірна база для двоетапного входу.")
                    from app.cloud_auth import activate_otp
                    await activate_otp(db, profile.owner.email, *factors)
                    await db.commit()
                return result
    finally:
        await engine.dispose()


def main(argv=None, *, source_dir=None):
    parser = argparse.ArgumentParser(description="Підготовка нової інсталяції ERP")
    parser.add_argument("profile", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="Перевірити JSON без звернення до БД")
    action.add_argument("--apply", action="store_true", help="Створити першу компанію в порожній базі")
    parser.add_argument("--database", help="Точна назва цільової бази")
    args = parser.parse_args(argv)
    try:
        profile = load_profile((source_dir or Path.cwd()) / args.profile)
        print(f"Перевірено. Складів {len(profile.warehouses)}, товарів {len(profile.products)}, "
              f"контрагентів {len(profile.counterparties)}.")
        if not args.apply:
            print("Звернень до бази не було.")
            return 0
        url = os.environ.get("ERP_SETUP_DATABASE_URL", "")
        destination(url, args.database)
        require(sys.stdin.isatty(), "Введіть пароль у локальному терміналі.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("Новий пароль адміністратора компанії: ")
            require(password == getpass("Повторіть пароль: "), "Паролі не збігаються.")
        result = asyncio.run(provision(profile, password, url, args.database))
        print(f"Створено компанію №{result['company_id']} і користувача №{result['user_id']}.")
        return 0
    except SetupError as exc:
        print(str(exc), file=sys.stderr)
    except Exception:
        print("Налаштування не завершено. Перевірте права власника, міграції й дані.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    # Imported ERP schemas initialize settings. Keep the application engine offline
    # and isolate .env discovery. Only provision() can open the explicit owner connection.
    os.environ["DATABASE_URL"] = "postgresql+asyncpg://offline@127.0.0.1:1/offline"
    os.environ["JWT_SECRET"] = secrets.token_urlsafe(48)
    argv_path = Path.cwd()
    with tempfile.TemporaryDirectory() as isolated:
        with chdir(isolated):
            sys.exit(main(source_dir=argv_path))

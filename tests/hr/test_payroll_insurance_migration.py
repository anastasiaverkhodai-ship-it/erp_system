import importlib.util
import os
from pathlib import Path
import pytest
from sqlalchemy import select,func
from sqlalchemy.schema import AddConstraint, DropConstraint
from sqlalchemy.ext.asyncio import AsyncSession
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.autogenerate import compare_metadata
from app.core.database import Base
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from test_employee_foundation import employee_engine
from test_payroll_insurance_evidence import insurance_setup
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='PostgreSQL required')]


async def test_insurance_schema_roundtrip_and_history_guard(employee_engine):
    spec=importlib.util.spec_from_file_location('insurance_migration',Path('alembic/versions/13d4a7b8c016_payroll_insurance_evidence.py'))
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    replacement_spec=importlib.util.spec_from_file_location('replacement_migration',Path('alembic/versions/13d4a7b8c019_first_day_sick_salary.py'))
    replacement=importlib.util.module_from_spec(replacement_spec);replacement_spec.loader.exec_module(replacement)
    care_spec=importlib.util.spec_from_file_location('care_migration',Path('alembic/versions/p13care261129_child_care_evidence.py'))
    care=importlib.util.module_from_spec(care_spec);care_spec.loader.exec_module(care)
    external_spec=importlib.util.spec_from_file_location('external_migration',Path('alembic/versions/p13ext261130_external_insurance_evidence.py'))
    external=importlib.util.module_from_spec(external_spec);external_spec.loader.exec_module(external)
    short_spec=importlib.util.spec_from_file_location('short_migration',Path('alembic/versions/p13short261130_short_insurance_earnings.py'))
    short=importlib.util.module_from_spec(short_spec);short_spec.loader.exec_module(short)
    async with employee_engine.begin() as connection:
        def roundtrip(sync):
            with Operations.context(MigrationContext.configure(sync)):
                # The registry introduced in 060 references this older table.
                # Suspend only that later FK in this empty schema round trip.
                later_fk=next(c for c in Base.metadata.tables['payroll_sick_corrections'].foreign_key_constraints
                              if c.name=='fk_sick_correction_evidence')
                short_fk=next(c for c in Base.metadata.tables['payroll_short_insurance_earnings'].foreign_key_constraints
                              if c.name=='fk_payroll_short_insurance_evidence')
                sync.execute(DropConstraint(short_fk,isolate_from_table=False))
                sync.execute(DropConstraint(later_fk,isolate_from_table=False))
                replacement.downgrade();migration.downgrade();migration.upgrade();replacement.upgrade();care.upgrade();external.upgrade()
                from sqlalchemy import Column
                from sqlalchemy.dialects.postgresql import JSONB
                from alembic import op
                op.add_column('payroll_insurance_evidence',Column('short_earnings',JSONB(none_as_null=True),nullable=True))
                op.create_check_constraint('ck_payroll_insurance_short_earnings','payroll_insurance_evidence',"short_earnings IS NULL OR jsonb_typeof(short_earnings) = 'object'")
                op.drop_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',type_='check')
                op.create_check_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',short.NEW)
                op.add_column('payroll_insurance_evidence',Column('excluded_reference',JSONB(none_as_null=True),nullable=True))
                op.create_check_constraint('ck_payroll_insurance_excluded_reference','payroll_insurance_evidence',"excluded_reference IS NULL OR jsonb_typeof(excluded_reference)='object'")
                op.add_column('payroll_insurance_evidence',Column('reference_absences',JSONB(none_as_null=True),nullable=True))
                op.create_check_constraint('ck_payroll_insurance_reference_absences','payroll_insurance_evidence',"reference_absences IS NULL OR jsonb_typeof(reference_absences)='object'")
                op.add_column('payroll_insurance_evidence',Column('minimum_salary',JSONB(none_as_null=True),nullable=True))
                op.create_check_constraint('ck_payroll_insurance_minimum_salary','payroll_insurance_evidence',"minimum_salary IS NULL OR jsonb_typeof(minimum_salary)='object'")
                op.drop_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',type_='check')
                op.create_check_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',short.NEW[:-1]+",'replacement_minimum_wage_evidence')")
                sync.execute(AddConstraint(short_fk,isolate_from_table=False))
                sync.execute(AddConstraint(later_fk,isolate_from_table=False))
            assert compare_metadata(MigrationContext.configure(sync),Base.metadata)==[]
        await connection.run_sync(roundtrip)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        await insurance_setup(db)
        def downgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
        with pytest.raises(RuntimeError,match='historical records'):
            await (await db.connection()).run_sync(downgrade)
        assert await db.scalar(select(func.count(PayrollInsuranceEvidence.id)))==1

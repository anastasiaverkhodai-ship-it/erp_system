"""Company-scoped internal XML; all downloads explicitly unsuitable for filing."""
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.models.user import User
from app.api.permissions import require_company_permission
from app.schemas.payroll_regulatory_artifact import RegulatoryArtifactCreate
from app.services.payroll_regulatory_artifact_service import (
    persist_regulatory_xml_artifact,read_regulatory_artifact,artifact_response)
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError,RegulatoryArtifactNotFound
router=APIRouter(tags=['Internal payroll report artifacts'])


@router.post('/payroll-regulatory-reports/{report_id}/internal-artifacts',status_code=201)
async def create_artifact(company_id:int,report_id:int,data:RegulatoryArtifactCreate,
        db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        result=await persist_regulatory_xml_artifact(db,company_id=company_id,report_id=report_id,data=data,actor_id=actor.id)
        await db.commit()
        return result
    except RegulatoryArtifactNotFound as exc:
        await db.rollback()
        raise HTTPException(404,'Internal report source not found') from exc
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(409,'Internal XML source or reconciliation requirements are not satisfied') from exc
    except Exception:
        await db.rollback()
        raise HTTPException(500,'Internal artifact could not be retained') from None


@router.get('/payroll-regulatory-artifacts/{artifact_id}')
async def artifact_metadata(company_id:int,artifact_id:int,db:AsyncSession=Depends(get_db),
        _:User=Depends(require_company_permission('employees.read'))):
    try:
        row=await read_regulatory_artifact(db,company_id=company_id,artifact_id=artifact_id)
        return artifact_response(row)
    except RegulatoryArtifactNotFound as exc:
        raise HTTPException(404,'Internal artifact not found') from exc
    except RegulatoryArtifactError as exc:
        raise HTTPException(409,'Retained internal artifact integrity failed') from exc


@router.get('/payroll-regulatory-artifacts/{artifact_id}/internal.xml',response_class=Response)
async def artifact_xml(company_id:int,artifact_id:int,db:AsyncSession=Depends(get_db),
        _:User=Depends(require_company_permission('employees.read'))):
    try:
        row=await read_regulatory_artifact(db,company_id=company_id,artifact_id=artifact_id)
        month=row.source_snapshot['reporting_month']
        return Response(content=bytes(row.xml_bytes),media_type='application/xml',headers={
            'Content-Disposition':f'attachment; filename="INTERNAL_4DF_{month}_v{row.version}.xml"',
            'X-ERP-Filing-Status':'BLOCKED','X-Content-Type-Options':'nosniff',
            'X-ERP-Artifact-SHA256':row.artifact_sha256,'Cache-Control':'no-store'})
    except RegulatoryArtifactNotFound as exc:
        raise HTTPException(404,'Internal artifact not found') from exc
    except RegulatoryArtifactError as exc:
        raise HTTPException(409,'Retained internal artifact integrity failed') from exc


@router.get('/payroll-regulatory-artifacts/{artifact_id}/evidence')
async def artifact_evidence(company_id:int,artifact_id:int,db:AsyncSession=Depends(get_db),
        _:User=Depends(require_company_permission('employees.read'))):
    try:
        row=await read_regulatory_artifact(db,company_id=company_id,artifact_id=artifact_id)
        return dict(artifact=artifact_response(row),source_snapshot=row.source_snapshot,manifest=row.manifest)
    except RegulatoryArtifactNotFound as exc:
        raise HTTPException(404,'Internal artifact not found') from exc
    except RegulatoryArtifactError as exc:
        raise HTTPException(409,'Retained internal artifact integrity failed') from exc

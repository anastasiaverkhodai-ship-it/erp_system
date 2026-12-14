"""Company audit reader. The caller verifies the company's audit permission."""
from sqlalchemy import select

from app.models.control_audit import ControlAudit as Entry
from app.services.management_analysis import ManagementError


async def history(db, company_id, *, before=None, limit=100, entity=None, actor_id=None):
    if (type(company_id) is not int or company_id <= 0 or type(limit) is not int or not 1 <= limit <= 500
            or before is not None and (type(before) is not int or not 0 < before <= 9223372036854775807)
            or actor_id is not None and (type(actor_id) is not int or not 0 < actor_id <= 2147483647)
            or entity is not None and (not isinstance(entity, str) or not 1 <= len(entity) <= 255)):
        raise ManagementError("Перевірте фільтри журналу дій.")
    stmt = select(Entry).where(Entry.company_id == company_id)
    if before is not None:
        stmt = stmt.where(Entry.id < before)
    if entity is not None:
        stmt = stmt.where(Entry.entity == entity)
    if actor_id is not None:
        stmt = stmt.where(Entry.actor_id == actor_id)
    entries = await db.scalars(stmt.order_by(Entry.id.desc()).limit(limit))
    return [dict(id=e.id, actor_id=e.actor_id, entity=e.entity, entity_id=e.entity_id, operation=e.operation,
                 changed=e.changed, created_at=e.created_at.isoformat(), transaction_id=str(e.transaction_id),
                 previous_hash=e.previous_hash, current_hash=e.current_hash) for e in entries]

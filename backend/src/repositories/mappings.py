"""Mapping lifecycle persistence in caller-owned transactions."""

from __future__ import annotations

import uuid
from copy import deepcopy

from models import MappingColumn, MappingSpec, MappingSpecStatus
from sqlalchemy import func
from sqlmodel import Session, select


def lock_mapping(session: Session, spec_id: uuid.UUID) -> MappingSpec:
    """Serialize mapping mutations and approval on the same row."""
    spec = session.exec(
        select(MappingSpec)
        .where(MappingSpec.id == spec_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if spec is None:
        raise ValueError("Mapping spec not found")
    return spec


def require_editable(session: Session, spec_id: uuid.UUID) -> MappingSpec:
    """Lock an editable version; approved contracts must be revised instead."""
    spec = lock_mapping(session, spec_id)
    if spec.status not in {MappingSpecStatus.DRAFT, MappingSpecStatus.PROPOSED}:
        raise ValueError("Mapping is immutable; create a draft revision before editing")
    return spec


def create_revision(session: Session, spec_id: uuid.UUID) -> MappingSpec:
    """Clone a version and its columns, retaining immutable ancestry."""
    original = session.get(MappingSpec, spec_id)
    if original is None:
        raise ValueError("Mapping spec not found")
    root_id = original.root_mapping_spec_id or original.id
    lock_mapping(session, root_id)
    original = lock_mapping(session, spec_id)
    highest = session.exec(
        select(func.max(MappingSpec.version)).where(
            (MappingSpec.id == root_id) | (MappingSpec.root_mapping_spec_id == root_id)
        )
    ).one()
    revision = MappingSpec(
        client_id=original.client_id,
        version=(highest or 1) + 1,
        parent_mapping_spec_id=original.id,
        root_mapping_spec_id=root_id,
        source_raw_file_ids=deepcopy(original.source_raw_file_ids),
        context_evidence_ids=deepcopy(original.context_evidence_ids),
        target_schema_json=deepcopy(original.target_schema_json),
        description=f"Revision of mapping {original.id}",
    )
    session.add(revision)
    session.flush()
    columns = session.exec(
        select(MappingColumn).where(MappingColumn.mapping_spec_id == original.id)
    ).all()
    for column in columns:
        values = deepcopy(column.model_dump(exclude={"id", "mapping_spec_id"}))
        session.add(MappingColumn(mapping_spec_id=revision.id, **values))
    session.flush()
    return revision

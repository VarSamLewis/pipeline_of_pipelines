"""Raw-file persistence without hidden commits."""

from __future__ import annotations

import uuid
from typing import Any

from models import IngestionBatch, RawFile
from sqlmodel import Session, select


def lock_batch(session: Session, batch_id: uuid.UUID, client_id: uuid.UUID) -> None:
    """Serialize batch quotas and ensure the batch belongs to the client."""
    batch = session.exec(
        select(IngestionBatch)
        .where(IngestionBatch.id == batch_id, IngestionBatch.client_id == client_id)
        .with_for_update()
    ).first()
    if batch is None:
        raise ValueError("Batch not found")


def list_batch_files(session: Session, batch_id: uuid.UUID) -> list[RawFile]:
    return list(
        session.exec(
            select(RawFile).where(RawFile.ingestion_batch_id == batch_id)
        ).all()
    )


def register_file(session: Session, **values: Any) -> RawFile:
    """Stage a raw-file record in the caller-owned transaction."""
    raw_file = RawFile(**values)
    session.add(raw_file)
    session.flush()
    return raw_file

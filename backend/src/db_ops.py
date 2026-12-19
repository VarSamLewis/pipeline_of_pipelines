"""Database operations for metadata, evidence search, and lineage.

This module handles PostgreSQL metadata, profiles, and pgvector evidence search.
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from config import get_settings
from file_ops import (
    ObjectStore,
    compute_sha256,
    detect_file_type,
    store_raw_upload,
)
from models import (
    AuditLog,
    BusinessRule,
    BusinessRuleStatus,
    Client,
    ExecutionRun,
    ExtractedEvidence,
    FileStatus,
    FolderIngestionResult,
    GeneratedArtifact,
    MappingColumn,
    MappingFeedback,
    MappingSpec,
    MappingSpecStatus,
    Organization,
    OrganizationApiKey,
    OrganizationMembership,
    OrganizationRole,
    PlatformRole,
    RawFile,
    SpreadsheetProfile,
    TargetSchema,
    User,
)
from parser import (
    discover_source_tables,
    extract_evidence_chunks,
    parse_email_to_dict,
    parse_pdf_to_text,
    parse_text_document,
)
from repositories.clients import (
    create_ingestion_batch,
    get_client_by_id,
)
from sqlalchemy import Engine, event, text
from sqlmodel import Session, SQLModel, create_engine, select

_settings = get_settings()
DEFAULT_DATABASE_URL = _settings.database_url
INGEST_LOGGER = logging.getLogger("pipeline.ingestion")


def get_embedding(
    content: str,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> list[float]:
    """Generate an embedding vector for a text chunk using OpenAI."""
    if not api_key:
        raise RuntimeError("An organization API key is required for embeddings.")

    from openai import OpenAI

    if not base_url:
        raise RuntimeError("An organization provider URL is required for embeddings.")
    client = OpenAI(api_key=api_key, base_url=base_url)
    response = client.embeddings.create(
        model=model or _settings.embedding_model,
        input=content,
    )
    return response.data[0].embedding


_engine: Engine | None = None
APPLICATION_SCHEMA = "pipeline"


def get_engine(database_url: str | None = None) -> Engine:
    """Create and return a SQLAlchemy engine for the given database URL."""
    global _engine
    url = database_url or DEFAULT_DATABASE_URL
    if _engine is None:
        _engine = create_engine(
            url,
            execution_options={"schema_translate_map": {None: APPLICATION_SCHEMA}},
        )
        event.listen(_engine, "connect", _set_application_search_path)
    return _engine


def _set_application_search_path(dbapi_connection: Any, _: Any) -> None:
    """Ensure every pooled PostgreSQL connection resolves app tables in pipeline."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"SET search_path TO {APPLICATION_SCHEMA}, public")
        # A pool rollback must not undo the session-level search path.
        dbapi_connection.commit()
    finally:
        cursor.close()


def create_application_schema(engine: Engine | None = None) -> None:
    """Create the dedicated schema before application tables are initialized."""
    if engine is None:
        engine = get_engine()
    with engine.connect() as connection:
        connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {APPLICATION_SCHEMA}"))
        connection.commit()


def create_pgvector_extension(engine: Engine | None = None) -> None:
    """Enable the pgvector extension in PostgreSQL."""
    if engine is None:
        engine = get_engine()
    with engine.connect() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        connection.commit()


def create_tables(engine: Engine | None = None) -> None:
    """Legacy schema bootstrap, invoked only by the Alembic baseline revision."""
    if engine is None:
        engine = get_engine()
    create_application_schema(engine)
    create_pgvector_extension(engine)
    SQLModel.metadata.create_all(engine)
    with engine.connect() as connection:
        connection.execute(
            text(
                "ALTER TABLE organizationapikey "
                "ADD COLUMN IF NOT EXISTS provider_base_url VARCHAR NOT NULL DEFAULT ''"
            )
        )
        connection.execute(
            text(
                'ALTER TABLE "user" ADD COLUMN IF NOT EXISTS '
                "session_version INTEGER NOT NULL DEFAULT 1"
            )
        )
        connection.execute(
            text(
                'ALTER TABLE "user" ADD COLUMN IF NOT EXISTS '
                "platform_role VARCHAR NOT NULL DEFAULT 'USER'"
            )
        )
        connection.execute(
            text(
                "DO $$ DECLARE role_is_enum BOOLEAN; BEGIN "
                "SELECT t.typtype = 'e' INTO role_is_enum "
                "FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
                "WHERE a.attrelid = 'user'::regclass AND a.attname = 'platform_role'; "
                "IF role_is_enum THEN "
                'UPDATE "user" SET platform_role = '
                "CASE WHEN platform_role::text = 'platform_admin' "
                "THEN 'PLATFORM_ADMIN'::platformrole "
                "ELSE 'USER'::platformrole END "
                "WHERE platform_role::text NOT IN ('PLATFORM_ADMIN', 'USER'); "
                'ELSE UPDATE "user" SET platform_role = '
                "CASE WHEN platform_role::text = 'platform_admin' "
                "THEN 'PLATFORM_ADMIN' ELSE 'USER' END "
                "WHERE platform_role::text NOT IN ('PLATFORM_ADMIN', 'USER'); "
                "END IF; END $$"
            )
        )
        connection.execute(
            text(
                "DO $$ BEGIN "
                "IF EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'user' AND column_name = 'role') "
                'THEN ALTER TABLE "user" ALTER COLUMN role DROP NOT NULL; '
                "END IF; END $$"
            )
        )
        connection.execute(
            text(
                "DO $$ BEGIN "
                "IF EXISTS (SELECT 1 FROM pg_type WHERE typname = 'organizationrole') "
                "THEN ALTER TYPE organizationrole ADD VALUE IF NOT EXISTS 'ORG_ADMIN'; "
                "ALTER TYPE organizationrole ADD VALUE IF NOT EXISTS 'MEMBER'; "
                "END IF; END $$"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE executionrun ADD COLUMN IF NOT EXISTS organization_id UUID"
            )
        )
        connection.execute(
            text("ALTER TABLE executionrun ADD COLUMN IF NOT EXISTS error_message TEXT")
        )
        connection.execute(
            text("ALTER TABLE client ADD COLUMN IF NOT EXISTS organization_id UUID")
        )
        connection.execute(
            text(
                "ALTER TABLE betainvitation "
                "ADD COLUMN IF NOT EXISTS organization_id UUID"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE organizationapikey "
                "ADD COLUMN IF NOT EXISTS organization_id UUID"
            )
        )
        connection.execute(
            text(
                "DO $$ BEGIN "
                "IF EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'organizationapikey' "
                "AND column_name = 'client_id') "
                "THEN ALTER TABLE organizationapikey "
                "ALTER COLUMN client_id DROP NOT NULL; "
                "END IF; END $$"
            )
        )
        connection.execute(
            text(
                "DO $$ BEGIN "
                "IF EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'betainvitation' AND column_name = 'client_id') "
                "THEN ALTER TABLE betainvitation ALTER COLUMN client_id DROP NOT NULL; "
                "END IF; END $$"
            )
        )
        connection.commit()
    with engine.connect() as connection:
        connection.execute(
            text(
                "UPDATE organizationmembership SET role = "
                "CASE WHEN role::text IN ('admin', 'ADMIN', 'org_admin', 'ORG_ADMIN') "
                "THEN 'ORG_ADMIN'::organizationrole "
                "ELSE 'MEMBER'::organizationrole END "
                "WHERE role::text NOT IN ('ORG_ADMIN', 'MEMBER')"
            )
        )
        connection.commit()
    with Session(engine) as session:
        legacy_clients = list(
            session.exec(
                select(Client).where(cast(Any, Client.organization_id).is_(None))
            ).all()
        )
        if legacy_clients:
            organization = Organization(name="Legacy organization")
            session.add(organization)
            session.flush()
            for client in legacy_clients:
                client.organization_id = organization.id
                session.add(client)
            for user in session.exec(select(User)):
                session.add(
                    OrganizationMembership(
                        organization_id=organization.id,
                        user_id=user.id,
                        role=OrganizationRole.ORG_ADMIN,
                    )
                )
            for key in session.exec(
                select(OrganizationApiKey).where(
                    cast(Any, OrganizationApiKey.organization_id).is_(None)
                )
            ):
                key.organization_id = organization.id
                session.add(key)
            session.commit()
        for user in session.exec(select(User)):
            user.platform_role = (
                PlatformRole.PLATFORM_ADMIN
                if user.email.lower() in _settings.bootstrap_admin_emails
                else PlatformRole.USER
            )
            session.add(user)
        for run in session.exec(
            select(ExecutionRun).where(
                cast(Any, ExecutionRun.organization_id).is_(None)
            )
        ):
            run_client = session.get(Client, run.client_id)
            if run_client is not None:
                run.organization_id = run_client.organization_id
                session.add(run)
        session.commit()


def upgrade_database(engine: Engine | None = None) -> None:
    """Serialize and apply versioned schema upgrades across app instances."""
    from alembic import command
    from alembic.config import Config

    engine = engine or get_engine()
    create_application_schema(engine)
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    with engine.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(5381764)"))
        connection.commit()
        try:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            connection.commit()
        finally:
            connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(5381764)"))
            connection.commit()


def get_session(engine: Engine | None = None) -> Session:
    """Yield a new SQLModel database session."""
    if engine is None:
        engine = get_engine()
    return Session(engine)


# ---------------------------------------------------------------------------
# Client and ingestion batch operations
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Raw file operations
# ---------------------------------------------------------------------------


def create_raw_file(
    session: Session,
    client_id: uuid.UUID,
    ingestion_batch_id: uuid.UUID,
    original_filename: str,
    storage_key: str,
    sha256: str,
    size_bytes: int,
    mime_type: str,
    metadata: dict[str, Any] | None = None,
) -> RawFile:
    """Register an immutable raw file record."""
    raw_file = RawFile(
        client_id=client_id,
        ingestion_batch_id=ingestion_batch_id,
        original_filename=original_filename,
        storage_key=storage_key,
        sha256=sha256,
        size_bytes=size_bytes,
        mime_type=mime_type,
        status=FileStatus.RECEIVED,
        meta=metadata or {},
    )
    session.add(raw_file)
    session.commit()
    session.refresh(raw_file)
    return raw_file


def get_raw_file_by_id(session: Session, raw_file_id: uuid.UUID) -> RawFile | None:
    """Fetch a raw file by UUID."""
    return session.get(RawFile, raw_file_id)


def update_raw_file_status(
    session: Session,
    raw_file_id: uuid.UUID,
    status: FileStatus,
) -> RawFile | None:
    """Update the processing status of a raw file."""
    raw_file = session.get(RawFile, raw_file_id)
    if raw_file is None:
        return None
    raw_file.status = status
    session.add(raw_file)
    session.commit()
    session.refresh(raw_file)
    return raw_file


def list_raw_files_by_batch(
    session: Session,
    ingestion_batch_id: uuid.UUID,
) -> Sequence[RawFile]:
    """List all raw files in an ingestion batch."""
    return session.exec(
        select(RawFile).where(RawFile.ingestion_batch_id == ingestion_batch_id)
    ).all()


# ---------------------------------------------------------------------------
# Folder ingestion
# ---------------------------------------------------------------------------


def ingest_client_folder(
    session: Session,
    client_id: uuid.UUID,
    folder_path: str,
    object_store: ObjectStore,
    label: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> FolderIngestionResult:
    """Ingest an entire client folder of heterogeneous files as one batch."""
    from pathlib import Path

    folder = Path(folder_path)
    if not folder.exists():
        raise ValueError(f"Folder not found: {folder_path}")

    batch = create_ingestion_batch(session, client_id, label or folder.name)
    client = get_client_by_id(session, client_id)
    if client is None:
        raise ValueError(f"Client not found: {client_id}")

    raw_file_ids: list[uuid.UUID] = []
    evidence_ids: list[uuid.UUID] = []
    parsed_count = 0
    failed_count = 0

    from file_ops import discover_client_files

    files = discover_client_files(folder)
    for file_path in files:
        file_bytes = file_path.read_bytes()
        sha256 = compute_sha256(file_bytes)
        mime_type = "application/octet-stream"
        file_type = detect_file_type(file_path.name, file_bytes)
        if file_type == "csv":
            mime_type = "text/csv"
        elif file_type == "xlsx":
            mime_type = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
        elif file_type == "pdf":
            mime_type = "application/pdf"
        elif file_type == "eml":
            mime_type = "message/rfc822"
        elif file_type == "txt":
            mime_type = "text/plain"
        elif file_type == "md":
            mime_type = "text/markdown"
        elif file_type == "docx":
            mime_type = (
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            )

        organization = session.get(Organization, client.organization_id)
        if organization is None:
            raise ValueError("Client organization not found")
        storage_key = store_raw_upload(
            object_store,
            organization.name,
            str(organization.id),
            client.name,
            str(client.id),
            file_path.name,
            file_bytes,
        )

        raw_file = create_raw_file(
            session=session,
            client_id=client_id,
            ingestion_batch_id=batch.id,
            original_filename=file_path.name,
            storage_key=storage_key,
            sha256=sha256,
            size_bytes=len(file_bytes),
            mime_type=mime_type,
        )
        raw_file_ids.append(raw_file.id)

        try:
            parse_raw_file_with_status(
                session,
                raw_file,
                file_bytes,
                file_type,
                api_key=api_key,
                base_url=base_url,
            )
            parsed_count += 1
        except Exception:
            failed_count += 1

    return FolderIngestionResult(
        client_id=client_id,
        ingestion_batch_id=batch.id,
        raw_file_ids=raw_file_ids,
        parsed_count=parsed_count,
        failed_count=failed_count,
        evidence_ids=evidence_ids,
    )


def _parse_raw_file(
    session: Session,
    raw_file: RawFile,
    file_bytes: bytes,
    file_type: str,
    api_key: str | None = None,
    base_url: str | None = None,
) -> None:
    """Parse a raw file and store profiles/evidence."""
    if file_type in {"csv", "xlsx"}:
        catalog = discover_source_tables(
            file_bytes,
            file_type,
            raw_file_id=raw_file.id,
            file_sha256=raw_file.sha256,
            original_filename=raw_file.original_filename,
        )
        create_spreadsheet_profile(
            session,
            raw_file.id,
            catalog.model_dump(mode="json"),
            commit=False,
        )

    parsed: dict[str, Any] = {}
    if file_type == "pdf":
        parsed = parse_pdf_to_text(file_bytes)
    elif file_type == "eml":
        parsed = parse_email_to_dict(file_bytes)
    elif file_type in {"txt", "md", "docx"}:
        parsed = parse_text_document(file_bytes, raw_file.mime_type)
    else:
        parsed = {"text": "", "note": f"no text parser for {file_type}"}

    chunks = extract_evidence_chunks(parsed, str(raw_file.id))
    for chunk in chunks:
        embedding = get_embedding(chunk["content"], api_key=api_key, base_url=base_url)
        evidence = create_extracted_evidence(
            session=session,
            client_id=raw_file.client_id,
            raw_file_id=raw_file.id,
            evidence_type=chunk["evidence_type"],
            content=chunk["content"],
            embedding=embedding,
            page_ref=chunk.get("page_ref"),
            chunk_index=chunk.get("chunk_index"),
            metadata=chunk.get("metadata") or {},
            commit=False,
        )
        _supersede_matching_chunks(session, evidence)
    # The caller commits the profile, chunks, and final status together.


def parse_raw_file_with_status(
    session: Session,
    raw_file: RawFile,
    file_bytes: bytes,
    file_type: str,
    api_key: str | None = None,
    base_url: str | None = None,
) -> None:
    """Publish a complete parse or roll back partial profiles and chunks."""
    if raw_file.status == FileStatus.PARSED:
        return
    started = time.perf_counter()
    update_raw_file_status(session, raw_file.id, FileStatus.PARSING)
    try:
        _parse_raw_file(
            session,
            raw_file,
            file_bytes,
            file_type,
            api_key=api_key,
            base_url=base_url,
        )
        update_raw_file_status(session, raw_file.id, FileStatus.PARSED)
        INGEST_LOGGER.info(
            json.dumps(
                {
                    "event": "raw_file_parsed",
                    "client_id": str(raw_file.client_id),
                    "raw_file_id": str(raw_file.id),
                    "embedding_model": _settings.embedding_model,
                    "duration_ms": round((time.perf_counter() - started) * 1000),
                }
            )
        )
    except Exception as exc:
        session.rollback()
        failed_file = session.get(RawFile, raw_file.id)
        if failed_file is not None:
            failed_file.status = FileStatus.FAILED
            failed_file.meta = {
                **failed_file.meta,
                "parse_error": {"code": "parse_failed", "message": str(exc)},
            }
            session.add(failed_file)
            session.commit()
        INGEST_LOGGER.warning(
            json.dumps(
                {
                    "event": "raw_file_parse_failed",
                    "client_id": str(raw_file.client_id),
                    "raw_file_id": str(raw_file.id),
                    "duration_ms": round((time.perf_counter() - started) * 1000),
                }
            )
        )
        raise


# ---------------------------------------------------------------------------
# Profile and evidence operations
# ---------------------------------------------------------------------------


def create_spreadsheet_profile(
    session: Session,
    raw_file_id: uuid.UUID,
    profile_json: dict[str, Any],
    *,
    commit: bool = True,
) -> SpreadsheetProfile:
    """Store a spreadsheet profile extracted from a raw file."""
    profile = get_spreadsheet_profile(session, raw_file_id)
    if profile is None:
        profile = SpreadsheetProfile(raw_file_id=raw_file_id, profile_json=profile_json)
    else:
        profile.profile_json = profile_json
    session.add(profile)
    if commit:
        session.commit()
        session.refresh(profile)
    else:
        session.flush()
    return profile


def get_spreadsheet_profile(
    session: Session,
    raw_file_id: uuid.UUID,
) -> SpreadsheetProfile | None:
    """Fetch the spreadsheet profile for a raw file."""
    return session.exec(
        select(SpreadsheetProfile).where(SpreadsheetProfile.raw_file_id == raw_file_id)
    ).first()


def create_extracted_evidence(
    session: Session,
    client_id: uuid.UUID,
    raw_file_id: uuid.UUID,
    evidence_type: str,
    content: str,
    embedding: list[float] | None,
    page_ref: str | None,
    chunk_index: int | None,
    metadata: dict[str, Any],
    *,
    commit: bool = True,
) -> ExtractedEvidence:
    """Store a piece of extracted evidence and optionally its vector embedding.

    Callers ingesting several chunks can defer the commit and persist the batch
    once all records have been added.
    """
    evidence = ExtractedEvidence(
        client_id=client_id,
        raw_file_id=raw_file_id,
        evidence_type=evidence_type,
        content=content,
        embedding=embedding,
        embedding_model=_settings.embedding_model if embedding is not None else None,
        page_ref=page_ref,
        chunk_index=chunk_index,
        meta=metadata,
    )
    session.add(evidence)
    if commit:
        session.commit()
        session.refresh(evidence)
    return evidence


def _supersede_matching_chunks(
    session: Session, replacement: ExtractedEvidence
) -> None:
    """Retire confident matches from the same client's active context only."""
    active = (
        ExtractedEvidence.client_id == replacement.client_id,
        ExtractedEvidence.active == True,  # noqa: E712 - SQLAlchemy expression
        ExtractedEvidence.evidence_type == replacement.evidence_type,
        ExtractedEvidence.raw_file_id != replacement.raw_file_id,
    )
    # Exact matches remain safe to supersede across embedding-model upgrades.
    exact = session.exec(
        select(ExtractedEvidence).where(
            *active, ExtractedEvidence.content == replacement.content
        )
    ).all()
    matches = list(exact)
    vector = replacement.embedding
    norm = sum(value * value for value in vector) if vector else 0.0
    if not matches and vector and math.isfinite(norm) and norm > 0:
        embedding_column = cast(Any, ExtractedEvidence.embedding)
        distance = embedding_column.cosine_distance(vector)
        neighbors = session.exec(
            select(ExtractedEvidence, distance)
            .where(
                *active,
                ExtractedEvidence.embedding_model == replacement.embedding_model,
                embedding_column.is_not(None),
            )
            .order_by(distance)
            .limit(2)
        ).all()
        if neighbors:
            best, score = neighbors[0]
            second_score = neighbors[1][1] if len(neighbors) > 1 else None
            # An equally close second chunk makes the replacement ambiguous.
            if (
                score is not None
                and math.isfinite(score)
                and score <= 0.03
                and (second_score is None or second_score - score >= 0.03)
            ):
                matches = [best]
    for old in matches:
        old.active = False
        old.superseded_by_id = replacement.id
        old.superseded_at = datetime.now(UTC).replace(tzinfo=None)
        session.add(old)


def search_evidence(
    session: Session,
    query_embedding: list[float],
    client_id: uuid.UUID,
    top_k: int = 5,
) -> Sequence[ExtractedEvidence]:
    """Perform vector similarity search over extracted evidence using pgvector."""
    embedding_column = cast(Any, ExtractedEvidence.embedding)
    distance = embedding_column.cosine_distance(query_embedding)
    statement = (
        select(ExtractedEvidence, distance.label("distance"))
        .where(
            ExtractedEvidence.client_id == client_id,
            ExtractedEvidence.active == True,  # noqa: E712 - SQLAlchemy expression
        )
        .order_by(distance)
    )
    statement = statement.limit(top_k)
    results = session.exec(statement).all()
    return [r[0] for r in results]


def search_evidence_by_text(
    session: Session,
    query: str,
    client_id: uuid.UUID,
    top_k: int = 5,
    api_key: str | None = None,
    base_url: str | None = None,
) -> Sequence[ExtractedEvidence]:
    """Embed a text query and search extracted evidence by vector similarity."""
    query_embedding = get_embedding(query, api_key=api_key, base_url=base_url)
    return search_evidence(session, query_embedding, client_id, top_k=top_k)


# ---------------------------------------------------------------------------
# Business rule operations
# ---------------------------------------------------------------------------


def create_business_rule(
    session: Session,
    client_id: uuid.UUID,
    rule_text: str,
    evidence_ids: list[uuid.UUID],
    metadata: dict[str, Any] | None = None,
) -> BusinessRule:
    """Create a new business rule draft."""
    rule = BusinessRule(
        client_id=client_id,
        rule_text=rule_text,
        evidence_ids=evidence_ids,
        meta=metadata or {},
    )
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return rule


def approve_business_rule(
    session: Session,
    rule_id: uuid.UUID,
    reviewer: str,
) -> BusinessRule | None:
    """Approve a business rule."""
    from datetime import datetime

    rule = session.get(BusinessRule, rule_id)
    if rule is None:
        return None
    rule.status = BusinessRuleStatus.APPROVED
    rule.approved_by = reviewer
    rule.approved_at = datetime.now(UTC)
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return rule


def list_business_rules(
    session: Session,
    client_id: uuid.UUID,
    status: str | None = None,
) -> Sequence[BusinessRule]:
    """List business rules for a client, optionally filtered by status."""
    statement = select(BusinessRule).where(BusinessRule.client_id == client_id)
    if status:
        statement = statement.where(BusinessRule.status == status)
    return session.exec(statement).all()


# ---------------------------------------------------------------------------
# Mapping specification operations
# ---------------------------------------------------------------------------


def create_mapping_spec(
    session: Session,
    client_id: uuid.UUID,
    source_raw_file_ids: list[uuid.UUID],
    target_schema: TargetSchema,
    description: str | None,
    version: int = 1,
) -> MappingSpec:
    """Create a new mapping specification draft."""
    spec = MappingSpec(
        client_id=client_id,
        version=version,
        source_raw_file_ids=[str(x) for x in source_raw_file_ids],
        target_schema_json=target_schema.model_dump(mode="json"),
        description=description,
    )
    session.add(spec)
    session.commit()
    session.refresh(spec)
    return spec


def get_mapping_spec(
    session: Session,
    mapping_spec_id: uuid.UUID,
) -> MappingSpec | None:
    """Fetch a mapping specification by UUID."""
    return session.get(MappingSpec, mapping_spec_id)


def create_mapping_feedback(
    session: Session,
    *,
    mapping_spec_id: uuid.UUID,
    mapping_column_id: uuid.UUID,
    author_user_id: uuid.UUID,
    comment: str,
) -> MappingFeedback:
    """Persist reviewer feedback for a proposed mapping column."""
    feedback = MappingFeedback(
        mapping_spec_id=mapping_spec_id,
        mapping_column_id=mapping_column_id,
        author_user_id=author_user_id,
        comment=comment,
    )
    session.add(feedback)
    session.commit()
    session.refresh(feedback)
    return feedback


def list_mapping_feedback(
    session: Session,
    mapping_spec_id: uuid.UUID,
) -> Sequence[MappingFeedback]:
    """List feedback in creation order for a mapping revision."""
    statement = (
        select(MappingFeedback)
        .where(MappingFeedback.mapping_spec_id == mapping_spec_id)
        .order_by(cast(Any, MappingFeedback.created_at))
    )
    return session.exec(statement).all()


def approve_mapping_spec(
    session: Session,
    mapping_spec_id: uuid.UUID,
    reviewer: str,
    notes: str | None,
) -> MappingSpec | None:
    """Approve a proposed mapping specification."""
    from datetime import datetime

    from repositories.mappings import lock_mapping, require_editable

    spec = lock_mapping(session, mapping_spec_id)
    if spec.status == MappingSpecStatus.APPROVED:
        return spec
    require_editable(session, mapping_spec_id)
    spec.status = MappingSpecStatus.APPROVED
    spec.approved_by = reviewer
    spec.approved_at = datetime.now(UTC)
    if notes:
        spec.description = (spec.description or "") + f"\nApproved notes: {notes}"
    session.add(spec)
    session.commit()
    session.refresh(spec)
    return spec


def update_mapping_spec_status(
    session: Session,
    mapping_spec_id: uuid.UUID,
    status: MappingSpecStatus,
) -> MappingSpec | None:
    """Update the status of a mapping specification."""
    spec = session.get(MappingSpec, mapping_spec_id)
    if spec is None:
        return None
    spec.status = status
    session.add(spec)
    session.commit()
    session.refresh(spec)
    return spec


def create_mapping_columns(
    session: Session,
    mapping_spec_id: uuid.UUID,
    columns: list[dict[str, Any]],
    *,
    commit: bool = True,
) -> Sequence[MappingColumn]:
    """Bulk-create column mappings within a specification."""
    records = []
    for idx, col in enumerate(columns):
        record = MappingColumn(
            mapping_spec_id=mapping_spec_id,
            target_table=col["target_table"],
            target_column=col["target_column"],
            source_columns_json=col.get("source_columns", []),
            transformation_logic=col.get("transformation_logic", ""),
            polars_expression=col.get("polars_expression"),
            transformation_type=col.get("transformation_type", "expression"),
            aggregation_source_table=col.get("aggregation_source_table"),
            aggregation_expression=col.get("aggregation_expression"),
            aggregation_group_key=col.get("aggregation_group_key"),
            lookup_source_table=col.get("lookup_source_table"),
            lookup_key=col.get("lookup_key"),
            lookup_value=col.get("lookup_value"),
            filter_expression=col.get("filter_expression"),
            tests=col.get("tests", []),
            evidence_ids=col.get("evidence_ids", []),
            business_rule_ids=col.get("business_rule_ids", []),
            confidence=col.get("confidence"),
            sort_order=idx,
        )
        session.add(record)
        records.append(record)
    session.commit() if commit else session.flush()
    for record in records:
        session.refresh(record)
    return records


def get_mapping_columns(
    session: Session,
    mapping_spec_id: uuid.UUID,
) -> Sequence[MappingColumn]:
    """Fetch all column mappings for a specification."""
    return session.exec(
        select(MappingColumn).where(MappingColumn.mapping_spec_id == mapping_spec_id)
    ).all()


def delete_mapping_columns(
    session: Session, mapping_spec_id: uuid.UUID, *, commit: bool = True
) -> None:
    """Remove all column mappings for a specification."""
    for col in get_mapping_columns(session, mapping_spec_id):
        session.delete(col)
    session.commit() if commit else session.flush()


# ---------------------------------------------------------------------------
# Artifact and execution operations
# ---------------------------------------------------------------------------


def create_generated_artifact(
    session: Session,
    mapping_spec_id: uuid.UUID,
    artifact_type: str,
    file_path: str,
    content: str,
    mapping_column_ids: list[uuid.UUID],
) -> GeneratedArtifact:
    """Store a generated transformation artifact."""
    artifact = GeneratedArtifact(
        mapping_spec_id=mapping_spec_id,
        artifact_type=artifact_type,
        file_path=file_path,
        content=content,
        mapping_column_ids=[str(x) for x in mapping_column_ids],
    )
    session.add(artifact)
    session.commit()
    session.refresh(artifact)
    return artifact


# ---------------------------------------------------------------------------
# Audit and lineage operations
# ---------------------------------------------------------------------------


def write_audit_log(
    session: Session,
    event_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    actor: str | None,
    payload: dict[str, Any],
) -> AuditLog:
    """Append an audit event to the database."""
    # Local-development bypass identities are deliberately in-memory and cannot
    # satisfy the audit-log foreign key in a freshly rebuilt database.
    if actor_user_id is not None and session.get(User, actor_user_id) is None:
        actor_user_id = None
    log = AuditLog(
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_user_id=actor_user_id,
        actor=actor,
        payload=payload,
    )
    session.add(log)
    session.commit()
    session.refresh(log)
    return log


def get_lineage_for_staging_column(
    session: Session,
    staging_column_id: uuid.UUID,
) -> dict[str, Any]:
    """Return the full provenance graph for a staging column."""
    from models import LineageEdge

    edges = session.exec(
        select(LineageEdge).where(
            (LineageEdge.source_id == staging_column_id)
            | (LineageEdge.target_id == staging_column_id)
        )
    ).all()
    return {
        "staging_column_id": staging_column_id,
        "edges": [
            {
                "source_type": e.source_type,
                "source_id": str(e.source_id),
                "target_type": e.target_type,
                "target_id": str(e.target_id),
                "edge_type": e.edge_type,
            }
            for e in edges
        ],
    }

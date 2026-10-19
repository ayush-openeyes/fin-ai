"""Bookkeeping tables for the Ingenium bridge.

All four are new and nothing else references them. That is deliberate: deploys
here don't run Alembic, and create_all() only ever adds *missing tables*, so a
new table is picked up safely on the next startup, while a new column on an
existing table (candidates, applications, roles) would break every query on it
until someone ran an ALTER by hand. Mapping lives beside the recruitment
tables, never inside them.
"""
from sqlalchemy import BigInteger, Column, DateTime, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from ...database import Base

OUTBOX_PENDING = "pending"
OUTBOX_SENDING = "sending"
OUTBOX_SENT = "sent"
OUTBOX_DEAD = "dead"

LINK_JOB = "job"            # Ingenium job id      -> roles.id
LINK_UPLOAD = "upload"      # Ingenium application -> resume_uploads.id (analysis in flight)
LINK_APPLICATION = "application"  # Ingenium application -> applications.id
LINK_INTERVIEW = "interview"      # Ingenium interview   -> interviews.id


class IngeniumLink(Base):
    """Which Fin AI row mirrors which Ingenium row."""

    __tablename__ = "ingenium_links"
    __table_args__ = (
        UniqueConstraint("entity_type", "external_org_id", "external_id", name="uq_ingenium_link_external"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_type = Column(String, nullable=False)
    external_org_id = Column(Integer, nullable=False, index=True)
    external_id = Column(Integer, nullable=False)
    local_id = Column(String, nullable=False, index=True)
    # Version of the newest Ingenium state applied through this link (the
    # source row's updated_at in microseconds). An older event retried after a
    # newer one has a lower version and is skipped as stale.
    last_version = Column(BigInteger, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class IngeniumInboundEvent(Base):
    """Every Ingenium event already applied, so a redelivery is a no-op."""

    __tablename__ = "ingenium_inbound_events"

    event_id = Column(String, primary_key=True)
    event_type = Column(String, nullable=False)
    received_at = Column(DateTime(timezone=True), server_default=func.now())


class IngeniumOutbox(Base):
    """What Fin AI still has to tell Ingenium."""

    __tablename__ = "ingenium_outbox"
    __table_args__ = (UniqueConstraint("event_id", name="uq_ingenium_outbox_event_id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    external_org_id = Column(Integer, nullable=False, index=True)
    event_id = Column(String, nullable=False)
    event_type = Column(String, nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    status = Column(String, nullable=False, default=OUTBOX_PENDING, index=True)
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    locked_until = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=False, default="")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    sent_at = Column(DateTime(timezone=True), nullable=True)


class IngeniumSyncState(Base):
    """Where the relay's activity feed resumes from: the last (created_at, id)."""

    __tablename__ = "ingenium_sync_state"

    key = Column(String, primary_key=True)
    cursor_ts = Column(DateTime(timezone=True), nullable=True)
    cursor_id = Column(String, nullable=False, default="")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

from sqlalchemy import Column, Integer, String, DateTime, Float, Boolean
from sqlalchemy.sql import func
from app.core.database import Base

class Media(Base):
    __tablename__ = "media"

    id = Column(Integer, primary_key=True, index=True)
    filename = Column(String, nullable=False)
    original_filename = Column(String, nullable=False)
    title = Column(String, nullable=True)
    duration = Column(Float, nullable=True)          # in seconds
    filepath = Column(String, nullable=False)
    # "video" (plays on screen) or "audio" (music for separate-audio channels).
    kind = Column(String, nullable=False, default="video", server_default="video")
    folder = Column(String, nullable=False, default="Unsorted", server_default="Unsorted")
    # Conversion: pending -> converting -> ready | failed. Only "ready" media can be streamed.
    status = Column(String, nullable=False, default="pending", server_default="ready")
    error = Column(String, nullable=True)
    original_path = Column(String, nullable=True)   # uploaded file, kept until original_expires
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Audio rotation: a disabled track stays in the library and on channel lists but
    # is skipped when choosing what to play.
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    # Where `duration` came from: "measured" = scanned from the converted station
    # file; NULL = file metadata (old uploads, or not converted yet).
    duration_source = Column(String, nullable=True)
    # Optional tag: "vocals" (has lyrics), "instrumental", or NULL (not tagged).
    vocals = Column(String, nullable=True)

    # Ingest normalizer result for videos: "passed" (already on spec), "normalized"
    # (changed; `changes` is a JSON list of plain-words changes) or "rejected"
    # (status "failed", reason in `error`). NULL for audio and for older uploads.
    outcome = Column(String, nullable=True)
    changes = Column(String, nullable=True)
    # SHA-256 of the decoded picture of the upload and of the stored file, for
    # finding duplicates even when the file was re-wrapped.
    source_hash = Column(String, nullable=True)
    video_hash = Column(String, nullable=True)
    # Station spec the stored file was verified against (see ingest.spec_stamp);
    # NULL = not verified (older uploads). Copy playout trusts only verified files.
    spec_stamp = Column(String, nullable=True)
    # Upload policies. A possible duplicate (same decoded picture as another library
    # video) is accepted and flagged; "Keep anyway" sets duplicate_ok. original_expires
    # is when the kept original may be removed (epoch seconds; NULL = never touched).
    # note is a soft, informational note (for example a Filler clip's length).
    duplicate_of = Column(Integer, nullable=True)
    duplicate_name = Column(String, nullable=True)
    duplicate_ok = Column(Boolean, nullable=False, default=False, server_default="false")
    original_expires = Column(Float, nullable=True)
    note = Column(String, nullable=True)

    # Library backfill (services/backfill.py). backfilled_at: when the one-time backfill
    # stamped or replaced this file. replaced_path: the file the backfill replaced, kept
    # until replaced_expires (epoch seconds) so it can be put back; backfill_error: why
    # the backfill left this file alone (it is skipped until retried).
    backfilled_at = Column(Float, nullable=True)
    replaced_path = Column(String, nullable=True)
    replaced_expires = Column(Float, nullable=True)
    backfill_error = Column(String, nullable=True)

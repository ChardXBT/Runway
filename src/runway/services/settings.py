from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from runway.config import Settings
from runway.db.base import Database
from runway.db.models import BlockedSource, Proposal, PublishAttempt
from runway.db.repositories import audit, get_channel, publish_attempt_may_be_unsettled
from runway.domain.enums import ProposalStatus
from runway.domain.state_machine import attempt_blocks_new_work


def _already_live(status: str, planned_publish_at: str, now: datetime) -> bool:
    """A verified YouTube-scheduled post whose slot has passed is finished work.

    Nothing moves such a post to ``published``, so counting it as active would
    block a timezone change forever. Its instant is fixed on YouTube, so the
    channel timezone no longer affects it.
    """
    if status != ProposalStatus.EXTERNALLY_SCHEDULED.value:
        return False
    try:
        planned = datetime.fromisoformat(planned_publish_at)
    except ValueError:
        return False
    if planned.tzinfo is None:
        return False
    return planned <= now


class SettingsService:
    editable = {
        "timezone",
        "default_post_time",
        "duplicate_window_days",
    }

    def __init__(self, database: Database, settings: Settings):
        self.database = database
        self.settings = settings

    def get(self) -> dict[str, object]:
        with self.database.session() as session:
            channel = get_channel(session, self.settings.channel_handle)
            blocked = session.scalars(
                select(BlockedSource).order_by(BlockedSource.source_type, BlockedSource.value)
            ).all()
            result = self.settings.public_dict()
            result.update(
                {
                    "channel_name": channel.name,
                    "channel_handle": channel.handle,
                    "timezone": channel.timezone,
                    "default_post_time": channel.default_post_time,
                    "duplicate_window_days": channel.duplicate_window_days,
                    "blocked_sources": [
                        {
                            "id": item.id,
                            "type": item.source_type,
                            "value": item.value,
                            "reason": item.reason,
                        }
                        for item in blocked
                    ],
                }
            )
            return result

    def update(self, fields: dict[str, Any]) -> dict[str, object]:
        unexpected = set(fields) - self.editable
        if unexpected:
            raise ValueError(f"unsupported settings: {', '.join(sorted(unexpected))}")
        if "timezone" in fields:
            ZoneInfo(str(fields["timezone"]))
        if "default_post_time" in fields:
            parts = str(fields["default_post_time"]).split(":")
            if len(parts) != 2 or not all(part.isdigit() for part in parts):
                raise ValueError("default_post_time must be HH:MM")
            hour, minute = (int(part) for part in parts)
            if hour not in range(24) or minute not in range(60):
                raise ValueError("default_post_time is invalid")
        for key in ("duplicate_window_days",):
            if key in fields and int(fields[key]) < 1:
                raise ValueError(f"{key} must be positive")
        # BEGIN IMMEDIATE makes the active-Lineup check and settings write one
        # serializable unit with approval, which reads the same configuration
        # inside its own immediate scheduling transaction.
        with self.database.immediate_session() as session:
            channel = get_channel(session, self.settings.channel_handle)
            requested_timezone = str(fields.get("timezone", channel.timezone))
            if requested_timezone != channel.timezone:
                active_statuses = {
                    ProposalStatus.APPROVED.value,
                    ProposalStatus.INTERNALLY_SCHEDULED.value,
                    ProposalStatus.PUBLISHING.value,
                    ProposalStatus.EXTERNALLY_SCHEDULED.value,
                    ProposalStatus.PUBLISH_UNVERIFIED.value,
                    ProposalStatus.PUBLISH_FAILED.value,
                }
                now = datetime.now(UTC)
                active_proposal = next(
                    (
                        proposal_id
                        for proposal_id, status, planned_publish_at in session.execute(
                            select(Proposal.id, Proposal.status, Proposal.planned_publish_at).where(
                                Proposal.channel_id == channel.id,
                                Proposal.status.in_(active_statuses),
                            )
                        )
                        if not _already_live(status, planned_publish_at, now)
                    ),
                    None,
                )
                unfinished_attempts = session.scalars(
                    select(PublishAttempt)
                    .join(Proposal, Proposal.id == PublishAttempt.proposal_id)
                    .where(
                        Proposal.channel_id == channel.id,
                        publish_attempt_may_be_unsettled(),
                    )
                ).all()
                # Fail closed: a row resolving to UNKNOWN may be a corrupt
                # in-flight submission, so it blocks like unfinished work.
                active_attempt = next(
                    (
                        attempt.id
                        for attempt in unfinished_attempts
                        if attempt_blocks_new_work(attempt)
                    ),
                    None,
                )
                if active_proposal is not None or active_attempt is not None:
                    raise ValueError(
                        "timezone cannot change while Lineup or publisher work is active; "
                        "complete or remove those posts first"
                    )
            before = {key: getattr(channel, key) for key in fields}
            for key, value in fields.items():
                setattr(channel, key, value)
            audit(
                session,
                "settings_updated",
                "channel",
                channel.id,
                {"old": before, "new": fields},
            )
        return self.get()

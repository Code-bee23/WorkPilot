"""Human-in-the-loop ApprovalManager enforcing cryptographic payload binding and ownership."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from backend.agent.tool_registry import PermissionLevel, ToolRegistry
from backend.config import Settings, get_settings
from backend.models import ActionLog, PendingApproval


class ApprovalError(Exception):
    """Base exception for human-in-the-loop approval errors."""


class ApprovalNotFoundError(ApprovalError):
    """Raised when an approval record does not exist."""


class ApprovalForbiddenError(ApprovalError):
    """Raised when a user attempts to access or act on another user's approval."""


class ApprovalExpiredError(ApprovalError):
    """Raised when an approval request has passed its expiration timestamp."""


class ApprovalStateError(ApprovalError):
    """Raised when an approval is not in 'pending' state (already executed, rejected, etc.)."""


class ApprovalIntegrityError(ApprovalError):
    """Raised when an approval payload fails hash or schema verification."""


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize SQLite naive datetimes to UTC-aware datetimes."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def canonical_json(data: Any) -> str:
    """Serialize data deterministically for hashing and storage."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_payload_hash(action_type: str, action_arguments: dict[str, Any]) -> str:
    """Compute SHA-256 hash binding an approval ID to the exact action and arguments."""
    canonical = canonical_json(
        {
            "action_type": action_type,
            "action_arguments": action_arguments,
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalManager:
    """Manages creation, verification, expiration, and rejection of pending approvals."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    def create_approval(
        self,
        db: Session,
        user_id: str,
        action_type: str,
        action_arguments: dict[str, Any],
        registry: ToolRegistry,
        expiry_minutes: int | None = None,
    ) -> PendingApproval:
        """Validate a sensitive tool action and persist a bound pending approval record."""
        tool_def = registry.get(action_type)
        if tool_def is None:
            raise ApprovalIntegrityError(f"Unregistered tool '{action_type}' cannot be queued for approval.")
        if tool_def.permission_level != PermissionLevel.SENSITIVE:
            raise ApprovalIntegrityError(
                f"Tool '{action_type}' is classified as '{tool_def.permission_level.value}', not sensitive."
            )

        validated = tool_def.args_schema.model_validate(action_arguments)
        canonical_args = validated.model_dump(mode="json")
        args_json = canonical_json(canonical_args)
        payload_hash = compute_payload_hash(action_type, canonical_args)

        ttl_minutes = expiry_minutes if expiry_minutes is not None else self._settings.approval_expiry_minutes
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)

        record = PendingApproval(
            user_id=user_id,
            action_type=action_type,
            action_arguments=args_json,
            payload_hash=payload_hash,
            status="pending",
            expires_at=expires_at,
        )
        db.add(record)
        db.flush()
        db.add(
            ActionLog(
                user_id=user_id,
                action_type=action_type,
                arguments=args_json,
                status="pending",
                result=canonical_json({"approval_id": record.id, "message": "Awaiting human approval"}),
            )
        )
        db.commit()
        db.refresh(record)
        return record

    def expire_stale_approvals(self, db: Session, user_id: str | None = None) -> int:
        """Mark expired pending approvals as 'expired' and return count updated."""
        now = datetime.now(timezone.utc)
        stmt = select(PendingApproval).where(PendingApproval.status == "pending")
        if user_id is not None:
            stmt = stmt.where(PendingApproval.user_id == user_id)

        rows = db.execute(stmt).scalars().all()
        expired_count = 0
        for row in rows:
            if _ensure_utc(row.expires_at) <= now:
                row.status = "expired"
                db.add(
                    ActionLog(
                        user_id=row.user_id,
                        action_type=row.action_type,
                        arguments=row.action_arguments,
                        status="expired",
                        result=canonical_json({"approval_id": row.id, "reason": "Approval expired"}),
                    )
                )
                expired_count += 1

        if expired_count:
            db.commit()
        return expired_count

    def list_approvals(
        self,
        db: Session,
        user_id: str,
        status_filter: str | None = None,
    ) -> list[PendingApproval]:
        """List approvals owned by user_id after updating expired pending records."""
        self.expire_stale_approvals(db, user_id=user_id)
        stmt = (
            select(PendingApproval)
            .where(PendingApproval.user_id == user_id)
            .order_by(PendingApproval.created_at.desc())
        )
        if status_filter:
            stmt = stmt.where(PendingApproval.status == status_filter)
        return list(db.execute(stmt).scalars().all())

    def get_approval(self, db: Session, approval_id: str, user_id: str) -> PendingApproval:
        """Fetch an approval record and strictly verify ownership."""
        self.expire_stale_approvals(db)
        record = db.execute(
            select(PendingApproval).where(PendingApproval.id == approval_id)
        ).scalar_one_or_none()
        if record is None:
            raise ApprovalNotFoundError("Approval request not found.")
        if record.user_id != user_id:
            raise ApprovalForbiddenError("You do not have permission to access this approval request.")
        return record

    def verify_payload_integrity(
        self,
        record: PendingApproval,
        expected_payload_hash: str | None = None,
        expected_arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Verify stored payload matches its cryptographic hash and any client confirmation."""
        try:
            stored_args = json.loads(record.action_arguments)
        except json.JSONDecodeError as exc:
            raise ApprovalIntegrityError("Stored approval payload is corrupted.") from exc

        if not isinstance(stored_args, dict):
            raise ApprovalIntegrityError("Stored approval arguments must be a JSON object.")

        recomputed_hash = compute_payload_hash(record.action_type, stored_args)
        if not hmac.compare_digest(recomputed_hash, record.payload_hash):
            raise ApprovalIntegrityError(
                "Approval payload integrity check failed; stored payload was modified."
            )

        if expected_payload_hash is not None and not hmac.compare_digest(
            expected_payload_hash, record.payload_hash
        ):
            raise ApprovalIntegrityError(
                "Approval payload hash mismatch; a fresh approval is required for modified arguments."
            )

        if expected_arguments is not None:
            supplied_hash = compute_payload_hash(record.action_type, expected_arguments)
            if not hmac.compare_digest(supplied_hash, record.payload_hash):
                raise ApprovalIntegrityError(
                    "Submitted arguments differ from the approved payload; create a new approval request."
                )

        return stored_args

    def claim_for_execution(
        self,
        db: Session,
        approval_id: str,
        user_id: str,
        expected_payload_hash: str | None = None,
        expected_arguments: dict[str, Any] | None = None,
    ) -> tuple[PendingApproval, dict[str, Any]]:
        """Atomically verify ownership, expiration, integrity, and transition pending -> approved."""
        record = self.get_approval(db, approval_id=approval_id, user_id=user_id)

        if record.status == "expired" or _ensure_utc(record.expires_at) <= datetime.now(timezone.utc):
            if record.status == "pending":
                record.status = "expired"
                db.add(
                    ActionLog(
                        user_id=user_id,
                        action_type=record.action_type,
                        arguments=record.action_arguments,
                        status="expired",
                        result=canonical_json({"approval_id": record.id, "reason": "Approval expired"}),
                    )
                )
                db.commit()
            raise ApprovalExpiredError("Approval request has expired and cannot be executed.")

        if record.status != "pending":
            raise ApprovalStateError(
                f"Approval request cannot be executed because its status is '{record.status}'."
            )

        parsed_args = self.verify_payload_integrity(
            record,
            expected_payload_hash=expected_payload_hash,
            expected_arguments=expected_arguments,
        )

        # Atomic compare-and-set transition prevents duplicate execution under concurrent requests.
        res = db.execute(
            update(PendingApproval)
            .where(
                PendingApproval.id == approval_id,
                PendingApproval.user_id == user_id,
                PendingApproval.status == "pending",
            )
            .values(status="approved")
        )
        if res.rowcount != 1:
            db.rollback()
            raise ApprovalStateError("Approval request was already processed.")

        db.commit()
        db.refresh(record)
        return record, parsed_args

    def finalize_execution(
        self,
        db: Session,
        record: PendingApproval,
        executed_ok: bool,
        result_payload: dict[str, Any],
    ) -> PendingApproval:
        """Persist final execution status ('executed' or 'failed') and write ActionLog."""
        final_status = "executed" if executed_ok else "failed"
        record.status = final_status
        db.add(
            ActionLog(
                user_id=record.user_id,
                action_type=record.action_type,
                arguments=record.action_arguments,
                status=final_status,
                result=canonical_json(result_payload),
            )
        )
        db.commit()
        db.refresh(record)
        return record

    def reject_approval(
        self,
        db: Session,
        approval_id: str,
        user_id: str,
        reason: str | None = None,
    ) -> PendingApproval:
        """Reject a pending approval without executing it and log the rejection."""
        record = self.get_approval(db, approval_id=approval_id, user_id=user_id)

        if record.status == "expired":
            raise ApprovalExpiredError("Approval request has already expired.")
        if record.status != "pending":
            raise ApprovalStateError(
                f"Approval request cannot be rejected because its status is '{record.status}'."
            )

        res = db.execute(
            update(PendingApproval)
            .where(
                PendingApproval.id == approval_id,
                PendingApproval.user_id == user_id,
                PendingApproval.status == "pending",
            )
            .values(status="rejected")
        )
        if res.rowcount != 1:
            db.rollback()
            raise ApprovalStateError("Approval request was already processed.")

        db.add(
            ActionLog(
                user_id=user_id,
                action_type=record.action_type,
                arguments=record.action_arguments,
                status="rejected",
                result=canonical_json(
                    {
                        "approval_id": record.id,
                        "reason": reason or "Rejected by user",
                    }
                ),
            )
        )
        db.commit()
        db.refresh(record)
        return record

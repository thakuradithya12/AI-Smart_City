from datetime import timedelta

from django.contrib.gis.db.models import GeometryField, PointField
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BooleanField, F, Func, Value
from django.db.models.functions import Cast
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.complaints.models import Complaint, ComplaintMessage, Evidence, Resolution, StatusEvent
from apps.complaints.services import delete_private_files, store_citizen_image
from apps.geography.models import RoutingRule
from apps.notifications.services import (
    notify_assigned_worker,
    notify_overdue_supervisors,
    notify_transition,
)

DUPLICATE_DISTANCE_METERS = 30
DUPLICATE_WINDOW_DAYS = 7


@transaction.atomic
def flag_sla_breach(complaint, *, now=None):
    """Record one audited SLA breach and notify supervisors without changing status."""
    current_time = now or timezone.now()
    if (
        not complaint.due_at
        or complaint.due_at > current_time
        or complaint.sla_paused_at
        or complaint.sla_breached_at
        or complaint.status in {
            Complaint.Status.INFO_REQUESTED,
            Complaint.Status.VERIFIED_CLOSED,
            Complaint.Status.REJECTED,
            Complaint.Status.CANCELLED,
        }
    ):
        return False
    complaint.sla_breached_at = current_time
    complaint.save(update_fields=["sla_breached_at"])
    AuditEvent.objects.create(
        actor=None,
        role="system",
        action="sla_breached",
        object_type="Complaint",
        object_id=str(complaint.pk),
        before={"sla_breached_at": None},
        after={"sla_breached_at": current_time.isoformat()},
        reason="The complaint due time passed while the SLA clock was active.",
    )
    notify_overdue_supervisors(complaint)
    return True


@transaction.atomic
def set_complaint_priority(complaint, actor, priority, *, reason):
    if not actor or not actor.is_authenticated or not actor.is_active or actor.role not in {"triage_reviewer", "admin"}:
        raise ValidationError("Only an active reviewer or administrator can set complaint priority.")
    if priority not in Complaint.Priority.values:
        raise ValidationError("Choose a supported priority.")
    cleaned_reason = (reason or "").strip()
    if len(cleaned_reason) < 5 or len(cleaned_reason) > 500:
        raise ValidationError("A priority reason of 5 to 500 characters is required.")
    locked = Complaint.objects.select_for_update().get(pk=complaint.pk)
    if locked.status not in {Complaint.Status.SUBMITTED, Complaint.Status.IN_TRIAGE}:
        raise ValidationError("Priority can only be set before department acknowledgement.")
    previous = locked.priority
    if previous == priority:
        return locked
    locked.priority = priority
    locked.save(update_fields=["priority"])
    AuditEvent.objects.create(
        actor=actor,
        role=actor.role,
        action="complaint_priority_changed",
        object_type="Complaint",
        object_id=str(locked.pk),
        before={"priority": previous},
        after={"priority": priority},
        reason=cleaned_reason,
    )
    return locked

# One table controls every valid status transition; later days add console actions through this service.
TRANSITIONS = {
    ("submitted", "in_triage"): {"system"},
    ("in_triage", "info_requested"): {"triage_reviewer"},
    ("info_requested", "in_triage"): {"citizen", "system"},
    ("in_triage", "routed"): {"triage_reviewer", "admin"},
    ("in_triage", "rejected"): {"triage_reviewer", "admin"},
    ("routed", "acknowledged"): {"department_official", "supervisor"},
    ("routed", "in_triage"): {"department_official", "supervisor"},
    ("acknowledged", "assigned"): {"department_official", "supervisor"},
    ("assigned", "in_progress"): {"field_worker"},
    ("in_progress", "resolved_pending_verification"): {"field_worker"},
    ("resolved_pending_verification", "verified_closed"): {"supervisor", "citizen"},
    ("resolved_pending_verification", "reopened"): {"supervisor", "citizen"},
    ("reopened", "assigned"): {"supervisor"},
    ("submitted", "cancelled"): {"citizen", "admin"},
    ("in_triage", "cancelled"): {"citizen", "admin"},
    ("info_requested", "cancelled"): {"admin", "citizen"},
    ("routed", "cancelled"): {"citizen", "admin"},
    ("acknowledged", "cancelled"): {"admin"},
    ("assigned", "cancelled"): {"admin"},
    ("in_progress", "cancelled"): {"admin"},
    ("resolved_pending_verification", "cancelled"): {"admin"},
    ("reopened", "cancelled"): {"admin"},
}


def active_routing_rule(complaint):
    # Ward-specific active routing rules take precedence over all-ward defaults.
    rules = RoutingRule.objects.filter(
        category=complaint.category,
        effective_from__lte=timezone.now(),
    ).order_by("-version")
    ward_rule = rules.filter(ward_id=complaint.ward_id).first() if complaint.ward_id else None
    return ward_rule or rules.filter(ward__isnull=True).first()


def potential_duplicates(complaint, *, now=None):
    """Return recent open reports of the same category within a metre-based radius."""
    if not complaint.pk or not complaint.location:
        return Complaint.objects.none()
    current_time = now or timezone.now()
    # Cast WGS84 points to geography so PostGIS interprets the radius in metres.
    within_radius = Func(
        Cast(F("location"), GeometryField(srid=4326, geography=True)),
        Cast(Value(complaint.location, output_field=PointField(srid=4326)), GeometryField(srid=4326, geography=True)),
        Value(DUPLICATE_DISTANCE_METERS),
        function="ST_DWithin",
        output_field=BooleanField(),
    )
    final_statuses = (Complaint.Status.VERIFIED_CLOSED, Complaint.Status.REJECTED, Complaint.Status.CANCELLED)
    return Complaint.objects.filter(
        category_id=complaint.category_id,
        created_at__gte=current_time - timedelta(days=DUPLICATE_WINDOW_DAYS),
        created_at__lte=current_time,
    ).exclude(pk=complaint.pk).exclude(status__in=final_statuses).filter(
        within_radius
    ).select_related("category", "ward").order_by("-created_at")


@transaction.atomic
def link_duplicate(complaint, candidate_id, actor):
    if actor is None or not actor.is_authenticated or not actor.is_active or actor.role != "triage_reviewer":
        raise ValidationError("Only an active triage reviewer can link a duplicate report.")
    locked = Complaint.objects.select_for_update().get(pk=complaint.pk)
    if locked.status != Complaint.Status.IN_TRIAGE:
        raise ValidationError("Only a complaint in triage can be marked as a duplicate.")
    if locked.duplicate_of_id:
        raise ValidationError("This complaint already links to a duplicate report.")
    try:
        candidate = Complaint.objects.select_for_update().get(pk=candidate_id)
    except Complaint.DoesNotExist as exc:
        raise ValidationError("The selected report is no longer available.") from exc
    if not potential_duplicates(locked).filter(pk=candidate.pk).exists():
        raise ValidationError("Choose a recent, open report in the same category within 30 metres.")

    locked.duplicate_of = candidate
    locked.save(update_fields=["duplicate_of"])
    AuditEvent.objects.create(
        actor=actor,
        role=actor.role,
        action="complaint_duplicate_linked",
        object_type="Complaint",
        object_id=str(locked.pk),
        before={"duplicate_of_id": None},
        after={"duplicate_of_id": candidate.pk, "public_id": candidate.public_id},
    )
    return locked


@transaction.atomic
def route_complaint(complaint, actor, department_override=None, reason=None):
    locked = Complaint.objects.select_for_update().select_related("category").get(pk=complaint.pk)
    if locked.status != Complaint.Status.IN_TRIAGE:
        raise ValidationError("Only complaints in triage can be routed.")
    rule = active_routing_rule(locked)
    if rule is None:
        raise ValidationError("No active ward or category routing rule is configured.")
    department = department_override or rule.department
    reason = (reason or "").strip()
    overridden = department.pk != rule.department_id
    if overridden and not reason:
        raise ValidationError("A reason is required when overriding the routing rule.")
    if actor.role == "admin" and not reason:
        raise ValidationError("An administrator routing decision requires a reason.")

    transition(
        locked,
        Complaint.Status.ROUTED,
        actor=actor,
        reason=reason if overridden or actor.role == "admin" else None,
        department=department,
        rule_version=rule.version,
    )
    AuditEvent.objects.create(
        actor=actor,
        role=actor.role,
        action="complaint_routed",
        object_type="Complaint",
        object_id=str(locked.pk),
        after={
            "department_id": department.pk,
            "routing_rule_version": rule.version,
            "overridden": overridden,
        },
        reason=reason if overridden or actor.role == "admin" else "",
    )
    return locked


@transaction.atomic
def reassign_complaint(complaint, actor, assignee, reason):
    """Change the responsible worker without changing complaint status."""
    locked = Complaint.objects.select_for_update().get(pk=complaint.pk)
    reason = (reason or "").strip()
    if actor is None or not actor.is_authenticated or not actor.is_active:
        raise ValidationError("An active staff member is required to reassign work.")
    if actor.role not in {"supervisor", "department_official", "admin"}:
        raise ValidationError("Only a supervisor, department official, or admin may reassign work.")
    if not Complaint.objects.visible_to(actor).filter(pk=locked.pk).exists():
        raise ValidationError("This user cannot act on this complaint.")
    if locked.status not in {Complaint.Status.ASSIGNED, Complaint.Status.IN_PROGRESS}:
        raise ValidationError("Only assigned or in-progress complaints can be reassigned.")
    if not locked.department_id:
        raise ValidationError("The complaint must have a department before reassignment.")
    if actor.role != "admin" and actor.department_id != locked.department_id:
        raise ValidationError("The complaint must belong to your department.")
    if not 5 <= len(reason) <= 500:
        raise ValidationError("A reassignment reason of 5 to 500 characters is required.")
    if (assignee.role != "field_worker" or not assignee.is_active
            or assignee.department_id != locked.department_id):
        raise ValidationError("Choose an active field worker from the complaint department.")
    if locked.assignee_id == assignee.pk:
        raise ValidationError("Choose a different field worker.")

    previous_assignee_id = locked.assignee_id
    locked.assignee = assignee
    locked.save(update_fields=["assignee"])
    assignment_event = AuditEvent.objects.create(
        actor=actor,
        role=actor.role,
        action="admin_override" if actor.role == "admin" else "complaint_reassigned",
        object_type="Complaint",
        object_id=str(locked.pk),
        before={"assignee_id": previous_assignee_id},
        after={"assignee_id": assignee.pk, **({"operation": "complaint_reassigned"} if actor.role == "admin" else {})},
        reason=reason,
    )
    notify_assigned_worker(locked, assignment_event)
    return locked


def add_field_evidence(complaint, actor, upload, kind):
    paths = []
    try:
        with transaction.atomic():
            locked = Complaint.objects.select_for_update().get(pk=complaint.pk)
            if actor.role != "field_worker" or locked.assignee_id != actor.pk:
                raise ValidationError("Only the assigned field worker can add work evidence.")
            if locked.status != Complaint.Status.IN_PROGRESS:
                raise ValidationError("Work evidence can only be added while work is in progress.")
            if kind not in {Evidence.Kind.FIELD_BEFORE, Evidence.Kind.FIELD_AFTER}:
                raise ValidationError("Choose a before or after work photo.")

            original_path, display_path, thumbnail_path, digest = store_citizen_image(upload)
            paths.extend((original_path, display_path, thumbnail_path))
            evidence = Evidence.objects.create(
                complaint=locked,
                kind=kind,
                original_path=original_path,
                display_path=display_path,
                thumbnail_path=thumbnail_path,
                sha256=digest,
                uploaded_by=actor,
            )
            AuditEvent.objects.create(
                actor=actor,
                role=actor.role,
                action="evidence_uploaded",
                object_type="Evidence",
                object_id=str(evidence.pk),
                after={"complaint_id": locked.pk, "kind": kind, "sha256": digest},
            )
        return evidence
    except Exception:
        delete_private_files(paths)
        raise


@transaction.atomic
def transition(complaint, to_status, actor=None, reason=None, **data):
    locked = Complaint.objects.select_for_update().get(pk=complaint.pk)
    role = actor.role if actor else "system"
    allowed_roles = TRANSITIONS.get((locked.status, to_status), set())
    if role not in allowed_roles:
        raise ValidationError("This status transition is not allowed.")
    if actor and not Complaint.objects.visible_to(actor).filter(pk=locked.pk).exists():
        raise ValidationError("This user cannot act on this complaint.")
    if (locked.status, to_status) == ("in_triage", "info_requested") and not data.get("message"):
        raise ValidationError("An information request message is required.")
    if (locked.status, to_status) == ("info_requested", "in_triage") and not (data.get("reply") or data.get("timeout")):
        raise ValidationError("A citizen reply or timeout is required.")
    if to_status in {"rejected", "reopened"} or (locked.status, to_status) == ("routed", "in_triage") or role == "admin":
        if not reason or not 5 <= len(reason.strip()) <= 500:
            raise ValidationError("A reason of 5 to 500 characters is required.")
    if (locked.status, to_status) in {("in_triage", "routed"), ("acknowledged", "assigned"), ("reopened", "assigned")}:
        if not data.get("department") and not getattr(locked, "department_id", None):
            raise ValidationError("A department is required.")
    if (locked.status, to_status) == ("in_progress", "resolved_pending_verification"):
        work_started_at = StatusEvent.objects.filter(
            complaint=locked,
            to_status=Complaint.Status.IN_PROGRESS,
        ).order_by("-created_at", "-pk").values_list("created_at", flat=True).first()
        if (
            not work_started_at
            or not locked.evidence.filter(kind="field_after", uploaded_at__gte=work_started_at).exists()
            or not data.get("note", "").strip()
        ):
            raise ValidationError("After evidence and a note are required.")
    if (locked.status, to_status) == ("resolved_pending_verification", "verified_closed"):
        if not data.get("method"):
            raise ValidationError("A verification method is required.")
        if role == "citizen" and data["method"] != "citizen_confirmation":
            raise ValidationError("Citizen confirmation must be recorded as the verification method.")
        if role == "supervisor" and data["method"] != "site_review":
            raise ValidationError("Supervisor verification must use the site review method.")
    if (locked.status, to_status) == ("routed", "in_triage") and not reason:
        raise ValidationError("A transfer reason is required.")
    if actor and role == "admin" and not reason:
        raise ValidationError("An administrator override requires a reason.")
    if (locked.status, to_status) == ("in_triage", "rejected") and not reason:
        raise ValidationError("A rejection reason is required.")
    if (locked.status, to_status) == ("in_triage", "routed") and not data.get("rule_version"):
        raise ValidationError("A routing rule version is required.")
    if (locked.status, to_status) in {("acknowledged", "assigned"), ("reopened", "assigned")}:
        assignee = data.get("assignee")
        if not assignee:
            raise ValidationError("An assignee is required.")
        if locked.department_id and assignee.department_id != locked.department_id:
            raise ValidationError("The assignee must belong to the complaint department.")

    previous = locked.status
    previous_department_id = locked.department_id
    transition_time = timezone.now()
    resetting_reopened_sla = previous == Complaint.Status.REOPENED and to_status == Complaint.Status.ASSIGNED
    if previous != Complaint.Status.INFO_REQUESTED and not resetting_reopened_sla:
        # Flag an elapsed active clock before any transition can hide it in a paused or terminal state.
        flag_sla_breach(locked, now=transition_time)
    if to_status == Complaint.Status.INFO_REQUESTED:
        locked.sla_paused_at = transition_time
    elif previous == Complaint.Status.INFO_REQUESTED and to_status == Complaint.Status.IN_TRIAGE:
        if locked.sla_paused_at and locked.due_at:
            locked.due_at += transition_time - locked.sla_paused_at
        locked.sla_paused_at = None
    resolution_before = None
    resolution_after = None
    locked.status = to_status
    if resetting_reopened_sla:
        previous_due_at = locked.due_at
        previous_sla_breached_at = locked.sla_breached_at
        locked.due_at = transition_time + timedelta(hours=locked.category.default_due_hours)
        locked.sla_breached_at = None
    # A transfer back to triage clears the prior department so its officials lose visibility.
    if (previous, to_status) == ("routed", "in_triage"):
        locked.department = None
    for field in ("department", "assignee"):
        if field in data:
            setattr(locked, field, data[field])
    locked.save()
    if (previous, to_status) == ("in_progress", "resolved_pending_verification"):
        prior_resolution = Resolution.objects.filter(complaint=locked).first()
        if prior_resolution:
            resolution_before = {
                "claimed_by_id": prior_resolution.claimed_by_id,
                "claimed_at": prior_resolution.claimed_at.isoformat(),
                "claim_note": prior_resolution.claim_note,
                "verified_by_id": prior_resolution.verified_by_id,
                "verified_at": prior_resolution.verified_at.isoformat() if prior_resolution.verified_at else None,
                "method": prior_resolution.method,
                "outcome": prior_resolution.outcome,
            }
        resolution, _created = Resolution.objects.update_or_create(
            complaint=locked,
            defaults={
                "claimed_by": actor,
                "claimed_at": timezone.now(),
                "claim_note": data["note"].strip(),
                "verified_by": None,
                "verified_at": None,
                "method": "",
                "outcome": "",
            },
        )
        resolution_after = {
            "claimed_by_id": resolution.claimed_by_id,
            "claimed_at": resolution.claimed_at.isoformat(),
            "claim_note": resolution.claim_note,
            "outcome": resolution.outcome,
        }
    elif (previous, to_status) in {
        ("resolved_pending_verification", "verified_closed"),
        ("resolved_pending_verification", "reopened"),
    }:
        resolution = Resolution.objects.select_for_update().get(complaint=locked)
        resolution_before = {
            "verified_by_id": resolution.verified_by_id,
            "verified_at": resolution.verified_at.isoformat() if resolution.verified_at else None,
            "method": resolution.method,
            "outcome": resolution.outcome,
        }
        resolution.verified_by = actor
        resolution.verified_at = timezone.now()
        resolution.method = data.get("method") or f"{role}_dispute"
        resolution.outcome = "verified" if to_status == "verified_closed" else "disputed"
        resolution.save(update_fields=["verified_by", "verified_at", "method", "outcome"])
        resolution_after = {
            "verified_by_id": resolution.verified_by_id,
            "verified_at": resolution.verified_at.isoformat(),
            "method": resolution.method,
            "outcome": resolution.outcome,
        }
    status_event = StatusEvent.objects.create(complaint=locked, from_status=previous, to_status=to_status, actor=actor, role=role, reason=reason or "")
    after = {"status": to_status}
    if (previous, to_status) == ("routed", "in_triage"):
        after["department_id"] = None
    if "department" in data:
        after["department_id"] = data["department"].pk
    if "assignee" in data:
        after["assignee_id"] = data["assignee"].pk
    if "rule_version" in data:
        after["routing_rule_version"] = data["rule_version"]
    if resolution_after:
        after["resolution"] = resolution_after
    before = {"status": previous, "department_id": previous_department_id}
    if resetting_reopened_sla:
        before["due_at"] = previous_due_at.isoformat() if previous_due_at else None
        before["sla_breached_at"] = previous_sla_breached_at.isoformat() if previous_sla_breached_at else None
        after["sla_reset"] = {
            "due_at": locked.due_at.isoformat(),
            "sla_breached_at": None,
            "policy": "category_default_due_hours",
        }
    if resolution_before:
        before["resolution"] = resolution_before
    action = "admin_override" if role == "admin" else "status_transition"
    AuditEvent.objects.create(actor=actor, role=role, action=action, object_type="Complaint", object_id=str(locked.pk), before=before, after=after, reason=reason or "")
    message_body = data.get("message") if to_status == "info_requested" else data.get("reply") if previous == "info_requested" and to_status == "in_triage" else None
    if message_body:
        message = ComplaintMessage.objects.create(complaint=locked, author=actor, body=message_body)
        AuditEvent.objects.create(actor=actor, role=role, action="complaint_message_added", object_type="ComplaintMessage", object_id=str(message.pk), after={"complaint_id": locked.pk, "body": message_body})
    notify_transition(locked, previous, to_status, status_event)
    return locked

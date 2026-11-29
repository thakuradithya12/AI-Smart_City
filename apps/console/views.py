import csv
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import OuterRef, Subquery
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render

from apps.accounts.models import User
from apps.audit.services import visible_audit_events
from apps.complaints.listing import filter_and_paginate_complaints
from apps.complaints.models import Complaint, StatusEvent
from apps.geography.models import Department
from apps.workflow.permissions import can_link_duplicate, can_transition, can_view_audit
from apps.workflow.services import (
    add_field_evidence,
    link_duplicate as link_duplicate_service,
    route_complaint as route_complaint_service,
    reassign_complaint as reassign_complaint_service,
    set_complaint_priority,
    transition,
)

from .forms import (AssignComplaintForm, DuplicateLinkForm, FieldEvidenceForm, MessageForm, ReasonForm, PriorityForm,
                    AuditFilterForm, RejectComplaintForm, RouteComplaintForm, TransferComplaintForm,
                    VerifyForm, WorkDoneForm)


def _filtered_audit_events(request):
    form = AuditFilterForm(request.GET)
    events = visible_audit_events(request.user)
    if form.is_valid():
        filters = form.cleaned_data
        if filters["action"]:
            events = events.filter(action=filters["action"])
        if filters["object_type"]:
            events = events.filter(object_type=filters["object_type"])
        if filters["date_from"]:
            events = events.filter(created_at__date__gte=filters["date_from"])
        if filters["date_to"]:
            events = events.filter(created_at__date__lte=filters["date_to"])
    elif form.is_bound:
        events = events.none()
    return form, events


def safe_csv_cell(value):
    cell = "" if value is None else str(value)
    if cell.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return f"'{cell}"
    return cell


@login_required
def audit_workspace(request):
    if not can_view_audit(request.user):
        raise Http404
    form, events = _filtered_audit_events(request)
    page_obj = Paginator(events, 25).get_page(request.GET.get("page"))
    return render(request, "console/audit_workspace.html", {
        "filter_form": form,
        "page_obj": page_obj,
        "events": page_obj.object_list,
    })


@login_required
def audit_export_csv(request):
    if not can_view_audit(request.user):
        raise Http404
    form, events = _filtered_audit_events(request)
    if not form.is_valid():
        return HttpResponseBadRequest("Invalid audit filters.")
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="audit-events.csv"'
    response["Cache-Control"] = "private, no-store"
    writer = csv.writer(response)
    writer.writerow(["created_at", "actor", "role", "action", "object_type", "object_id", "before", "after", "reason", "ip"])
    for event in events.iterator(chunk_size=500):
        writer.writerow([
            safe_csv_cell(event.created_at.isoformat()),
            safe_csv_cell(event.actor.name if event.actor_id else "System"),
            safe_csv_cell(event.role),
            safe_csv_cell(event.action),
            safe_csv_cell(event.object_type),
            safe_csv_cell(event.object_id),
            safe_csv_cell(json.dumps(event.before, ensure_ascii=False, sort_keys=True, default=str)),
            safe_csv_cell(json.dumps(event.after, ensure_ascii=False, sort_keys=True, default=str)),
            safe_csv_cell(event.reason),
            safe_csv_cell(event.ip),
        ])
    return response


def _triage_user(user):
    return user.is_authenticated and user.role in {User.Role.TRIAGE_REVIEWER, User.Role.ADMIN}


def _department_user(user):
    return user.is_authenticated and user.role in {User.Role.DEPARTMENT_OFFICIAL, User.Role.SUPERVISOR}


@login_required
def triage_queue(request):
    if not _triage_user(request.user):
        raise Http404
    complaints = Complaint.objects.visible_to(request.user).select_related(
        "citizen", "category", "ward", "department"
    ).exclude(status__in=[Complaint.Status.VERIFIED_CLOSED, Complaint.Status.REJECTED, Complaint.Status.CANCELLED])
    latest_reason = StatusEvent.objects.filter(complaint_id=OuterRef("pk")).order_by("-created_at", "-pk").values("reason")[:1]
    complaints = complaints.annotate(latest_status_reason=Subquery(latest_reason)).order_by("due_at", "created_at", "pk")
    context = filter_and_paginate_complaints(complaints, request)
    for complaint in context["complaints"]:
        complaint.info_request_timed_out = complaint.status == Complaint.Status.IN_TRIAGE and (complaint.latest_status_reason or "").startswith("no reply within ")
    context["departments"] = Department.objects.order_by("name")
    return render(request, "console/triage_queue.html", context)


@login_required
def change_complaint_priority(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or request.user.role not in {User.Role.TRIAGE_REVIEWER, User.Role.ADMIN}:
        raise Http404
    form = PriorityForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Choose a priority and give a reason of 5 to 500 characters.")
        return redirect("complaint_detail", pk=pk)
    try:
        set_complaint_priority(
            complaint, request.user, form.cleaned_data["priority"],
            reason=form.cleaned_data["reason"].strip(),
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("complaint_detail", pk=pk)
    messages.success(request, "Complaint priority updated.")
    return redirect("complaint_detail", pk=pk)


@login_required
def route_complaint(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if not _triage_user(request.user) or not can_transition(request.user, complaint, Complaint.Status.ROUTED):
        raise Http404
    if request.method != "POST":
        raise Http404
    form = RouteComplaintForm(request.POST)
    if form.is_valid():
        try:
            route_complaint_service(
                complaint,
                actor=request.user,
                department_override=form.cleaned_data["department"],
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, "Complaint routed to the department.")
            return redirect("triage_queue")
    else:
        messages.error(request, "Choose a valid department and provide any required override reason.")
    return redirect("triage_queue")


@login_required
def link_duplicate(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not can_link_duplicate(request.user, complaint):
        raise Http404
    form = DuplicateLinkForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Choose a valid nearby report to link as a duplicate.")
        return redirect("complaint_detail", pk=pk)
    try:
        link_duplicate_service(complaint, form.cleaned_data["duplicate_of"], request.user)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("complaint_detail", pk=pk)
    messages.success(request, "The reports are linked. The original report remains visible to its citizen.")
    return redirect("complaint_detail", pk=pk)


@login_required
def reject_complaint(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if not _triage_user(request.user) or not can_transition(request.user, complaint, Complaint.Status.REJECTED):
        raise Http404
    if request.method != "POST":
        raise Http404
    form = RejectComplaintForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a rejection reason of 5 to 500 characters.")
        return redirect("triage_queue")
    transition(complaint, Complaint.Status.REJECTED, actor=request.user, reason=form.cleaned_data["reason"].strip())
    messages.success(request, "Complaint rejected with the recorded reason.")
    return redirect("triage_queue")


@login_required
def department_inbox(request):
    if not _department_user(request.user):
        raise Http404
    complaints = Complaint.objects.visible_to(request.user).filter(
        status__in=[Complaint.Status.ROUTED, Complaint.Status.ACKNOWLEDGED, Complaint.Status.ASSIGNED, Complaint.Status.IN_PROGRESS, Complaint.Status.RESOLVED_PENDING_VERIFICATION, Complaint.Status.REOPENED]
    ).select_related("citizen", "category", "ward", "department", "assignee").order_by("due_at", "created_at", "pk")
    context = filter_and_paginate_complaints(complaints, request)
    # Build the shared worker choices once rather than issuing a department query for every complaint row.
    field_workers = User.objects.none()
    if request.user.department_id:
        field_workers = User.objects.filter(
            department_id=request.user.department_id,
            role=User.Role.FIELD_WORKER,
            is_active=True,
        ).order_by("name")
    context["field_workers"] = field_workers
    return render(request, "console/department_inbox.html", context)


@login_required
def acknowledge_complaint(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not _department_user(request.user) or not can_transition(request.user, complaint, Complaint.Status.ACKNOWLEDGED):
        raise Http404
    transition(complaint, Complaint.Status.ACKNOWLEDGED, actor=request.user)
    messages.success(request, "Complaint acknowledged.")
    return redirect("department_inbox")


@login_required
def transfer_to_triage(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not _department_user(request.user) or not can_transition(request.user, complaint, Complaint.Status.IN_TRIAGE):
        raise Http404
    form = TransferComplaintForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a transfer or rejected-responsibility reason.")
        return redirect("department_inbox")
    transition(complaint, Complaint.Status.IN_TRIAGE, actor=request.user, reason=form.cleaned_data["reason"].strip())
    messages.success(request, "Complaint returned to triage for manual review and routing.")
    return redirect("department_inbox")


@login_required
def assign_complaint(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not _department_user(request.user) or not can_transition(request.user, complaint, Complaint.Status.ASSIGNED):
        raise Http404
    form = AssignComplaintForm(request.POST, department=complaint.department)
    if not form.is_valid():
        messages.error(request, "Choose an active field worker from this department.")
        return redirect("department_inbox")
    transition(complaint, Complaint.Status.ASSIGNED, actor=request.user,
        department=complaint.department, assignee=form.cleaned_data["assignee"])
    messages.success(request, "Complaint assigned to the field worker.")
    return redirect("department_inbox")


@login_required
def field_tasks(request):
    if request.user.role != User.Role.FIELD_WORKER:
        raise Http404
    complaints = Complaint.objects.visible_to(request.user).filter(
        status__in=[Complaint.Status.ASSIGNED, Complaint.Status.IN_PROGRESS]
    ).select_related("category", "ward", "department").order_by("due_at", "created_at", "pk")
    context = filter_and_paginate_complaints(
        complaints, request, allowed_statuses={Complaint.Status.ASSIGNED, Complaint.Status.IN_PROGRESS}
    )
    return render(request, "console/field_tasks.html", context)


@login_required
def field_task_detail(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.user.role != User.Role.FIELD_WORKER:
        raise Http404
    return render(request, "console/field_task_detail.html", {"complaint": complaint, "evidence_form": FieldEvidenceForm(), "done_form": WorkDoneForm()})


@login_required
def start_work(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or request.user.role != User.Role.FIELD_WORKER or not can_transition(request.user, complaint, Complaint.Status.IN_PROGRESS):
        raise Http404
    transition(complaint, Complaint.Status.IN_PROGRESS, actor=request.user)
    return redirect("field_task_detail", pk=pk)


@login_required
def upload_field_evidence(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or request.user.role != User.Role.FIELD_WORKER or complaint.status != Complaint.Status.IN_PROGRESS:
        raise Http404
    form = FieldEvidenceForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "Choose a valid before or after photo.")
        return redirect("field_task_detail", pk=pk)
    try:
        add_field_evidence(complaint, request.user, form.cleaned_data["photo"], form.cleaned_data["kind"])
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("field_task_detail", pk=pk)
    messages.success(request, "Photo added to the complaint timeline.")
    return redirect("field_task_detail", pk=pk)


@login_required
def mark_work_done(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or request.user.role != User.Role.FIELD_WORKER or not can_transition(request.user, complaint, Complaint.Status.RESOLVED_PENDING_VERIFICATION):
        raise Http404
    form = WorkDoneForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a work note of at least five characters.")
        return redirect("field_task_detail", pk=pk)
    try:
        transition(complaint, Complaint.Status.RESOLVED_PENDING_VERIFICATION, actor=request.user, note=form.cleaned_data["note"])
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("field_task_detail", pk=pk)
    return redirect("complaint_detail", pk=pk)


@login_required
def verify_resolution(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not can_transition(request.user, complaint, Complaint.Status.VERIFIED_CLOSED):
        raise Http404
    form = VerifyForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Choose a verification method.")
        return redirect("complaint_detail", pk=pk)
    method = form.cleaned_data["method"]
    if request.user.role == User.Role.CITIZEN:
        method = "citizen_confirmation"
    elif method != "site_review":
        messages.error(request, "A supervisor verification must use the site review method.")
        return redirect("complaint_detail", pk=pk)
    transition(complaint, Complaint.Status.VERIFIED_CLOSED, actor=request.user, method=method)
    return redirect("complaint_detail", pk=pk)


@login_required
def dispute_resolution(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not can_transition(request.user, complaint, Complaint.Status.REOPENED):
        raise Http404
    form = ReasonForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a dispute reason of 5 to 500 characters.")
        return redirect("complaint_detail", pk=pk)
    transition(complaint, Complaint.Status.REOPENED, actor=request.user, reason=form.cleaned_data["reason"].strip())
    return redirect("complaint_detail", pk=pk)


@login_required
def citizen_cancel(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not can_transition(request.user, complaint, Complaint.Status.CANCELLED):
        raise Http404
    transition(complaint, Complaint.Status.CANCELLED, actor=request.user)
    return redirect("complaint_detail", pk=pk)


@login_required
def admin_cancel_complaint(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if (request.method != "POST" or request.user.role != User.Role.ADMIN
            or not can_transition(request.user, complaint, Complaint.Status.CANCELLED)):
        raise Http404
    form = ReasonForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter an admin cancellation reason of 5 to 500 characters.")
        return redirect("complaint_detail", pk=pk)
    transition(
        complaint,
        Complaint.Status.CANCELLED,
        actor=request.user,
        reason=form.cleaned_data["reason"].strip(),
    )
    messages.success(request, "Complaint cancelled with an audited admin override.")
    return redirect("complaint_detail", pk=pk)


@login_required
def request_information(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or not _triage_user(request.user) or not can_transition(request.user, complaint, Complaint.Status.INFO_REQUESTED):
        raise Http404
    form = MessageForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter an information request message.")
        return redirect("triage_queue")
    transition(complaint, Complaint.Status.INFO_REQUESTED, actor=request.user, message=form.cleaned_data["message"])
    return redirect("triage_queue")


@login_required
def citizen_reply(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if request.method != "POST" or request.user.role != User.Role.CITIZEN or not can_transition(request.user, complaint, Complaint.Status.IN_TRIAGE):
        raise Http404
    form = MessageForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a reply of at least five characters.")
        return redirect("complaint_detail", pk=pk)
    transition(complaint, Complaint.Status.IN_TRIAGE, actor=request.user, reply=form.cleaned_data["message"])
    return redirect("complaint_detail", pk=pk)


@login_required
def supervisor_reassign(request, pk):
    complaint = get_object_or_404(Complaint.objects.visible_to(request.user), pk=pk)
    if (request.method == "POST" and request.user.role == User.Role.SUPERVISOR
            and can_transition(request.user, complaint, Complaint.Status.ASSIGNED)
            and complaint.status == Complaint.Status.REOPENED):
        form = AssignComplaintForm(request.POST, department=complaint.department)
        if not form.is_valid():
            messages.error(request, "Choose an active field worker from this department.")
            return redirect("complaint_detail", pk=pk)
        transition(complaint, Complaint.Status.ASSIGNED, actor=request.user, assignee=form.cleaned_data["assignee"])
        return redirect("complaint_detail", pk=pk)
    if (request.method != "POST"
            or request.user.role not in {User.Role.SUPERVISOR, User.Role.DEPARTMENT_OFFICIAL, User.Role.ADMIN}
        or complaint.status not in {Complaint.Status.ASSIGNED, Complaint.Status.IN_PROGRESS}
            or (request.user.role != User.Role.ADMIN and request.user.department_id != complaint.department_id)):
        raise Http404
    form = AssignComplaintForm(request.POST, department=complaint.department)
    reason_form = ReasonForm(request.POST)
    if not form.is_valid() or not reason_form.is_valid():
        messages.error(request, "Choose an active field worker from this department.")
        return redirect("complaint_detail", pk=pk)
    try:
        reassign_complaint_service(complaint, request.user, form.cleaned_data["assignee"], reason_form.cleaned_data["reason"])
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect("complaint_detail", pk=pk)

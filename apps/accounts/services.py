from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError, PermissionDenied
from apps.core.utils import secure_token

from .models import StaffInvitation, StaffMembership, StaffShift, User
from .permissions import ASSIGNABLE_BY, Role


def assert_can_assign(actor_membership, role):
    if role not in ASSIGNABLE_BY.get(actor_membership.role, set()):
        raise PermissionDenied("You are not allowed to assign this role.")


@transaction.atomic
def create_staff(restaurant, *, actor_membership, email, full_name, phone, role, password, branches, all_branches=False,
                 job_title=""):
    from apps.subscriptions.services import check_limit

    assert_can_assign(actor_membership, role)
    check_limit(restaurant, "staff_limit",
                StaffMembership.objects.filter(restaurant=restaurant, is_active=True).count(), "staff accounts")
    email = email.strip().lower()
    user = User.objects.filter(email=email).first()
    if user is None:
        if not password:
            raise BusinessError("Set an initial password for the new account.")
        user = User.objects.create_user(email=email, password=password, full_name=full_name, phone=phone)
    elif StaffMembership.objects.filter(user=user, restaurant=restaurant).exists():
        raise BusinessError("This person is already on your staff.")
    m = StaffMembership.objects.create(user=user, restaurant=restaurant, role=role, all_branches=all_branches,
                                       job_title=job_title, invited_by=actor_membership.user)
    valid = [b for b in branches if b.restaurant_id == restaurant.pk]
    m.branches.set(valid)
    return m


def update_staff(membership, *, actor_membership, role, branches, all_branches, is_active, job_title=""):
    if membership.role == Role.OWNER and actor_membership.role != Role.OWNER:
        raise PermissionDenied("Only the owner can change the owner account.")
    if membership.user_id == actor_membership.user_id and not is_active:
        raise BusinessError("You cannot deactivate yourself.")
    if role != membership.role:
        assert_can_assign(actor_membership, role)
    membership.role = role
    membership.all_branches = all_branches
    membership.is_active = is_active
    membership.job_title = job_title
    membership.save()
    membership.branches.set([b for b in branches if b.restaurant_id == membership.restaurant_id])
    return membership


def invite_staff(restaurant, *, actor_membership, email, role, branches):
    from django.conf import settings
    from django.urls import reverse

    from apps.notifications.services import send_message

    assert_can_assign(actor_membership, role)
    inv = StaffInvitation.objects.create(restaurant=restaurant, email=email.strip().lower(), role=role,
                                         token=secure_token(24), invited_by=actor_membership.user,
                                         expires_at=timezone.now() + timedelta(days=7))
    inv.branches.set([b for b in branches if b.restaurant_id == restaurant.pk])
    link = settings.PUBLIC_BASE_URL.rstrip("/") + reverse("accounts:accept_invite", args=[inv.token])
    send_message(restaurant, event="staff_invite", channel="email", recipient=inv.email, context={"link": link},
                 dedup_key=f"invite-{inv.pk}")
    return inv, link


@transaction.atomic
def accept_invite(inv, user):
    if inv.accepted_at or inv.expires_at < timezone.now():
        raise BusinessError("This invitation has expired.")
    if user.email.lower() != inv.email:
        raise BusinessError("Sign in with the invited email address.")
    m, _ = StaffMembership.objects.get_or_create(user=user, restaurant=inv.restaurant,
                                                 defaults={"role": inv.role, "invited_by": inv.invited_by})
    m.branches.set(inv.branches.all())
    inv.accepted_at = timezone.now()
    inv.save(update_fields=["accepted_at"])
    return m


def clock_in(membership, branch):
    if StaffShift.objects.filter(membership=membership, clock_out__isnull=True).exists():
        raise BusinessError("You are already clocked in.")
    return StaffShift.objects.create(restaurant=membership.restaurant, branch=branch, membership=membership,
                                     clock_in=timezone.now())


def clock_out(membership):
    shift = StaffShift.objects.filter(membership=membership, clock_out__isnull=True).first()
    if not shift:
        raise BusinessError("You are not clocked in.")
    shift.clock_out = timezone.now()
    shift.save(update_fields=["clock_out", "updated_at"])
    return shift

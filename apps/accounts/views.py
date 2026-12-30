from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.core.exceptions import BusinessError
from apps.core.utils import client_ip, hash_value, rate_limited

from .forms import LoginForm, PasswordChangeForm, RegisterForm
from .models import LoginHistory, StaffInvitation, StaffMembership
from .permissions import ROLE_HOME


def login_view(request):
    if request.user.is_authenticated:
        return redirect("accounts:post_login")
    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"].lower()
        ip = client_ip(request)
        if rate_limited(f"login:{hash_value(ip)}", "10/m") or rate_limited(f"login-u:{email}", "8/m"):
            messages.error(request, "Too many attempts. Please wait a minute.")
        else:
            user = authenticate(request, email=email, password=form.cleaned_data["password"])
            if user is None:
                from .models import User

                u = User.objects.filter(email=email).first()
                if u:
                    LoginHistory.objects.create(user=u, ip_address=ip, success=False,
                                                user_agent=request.META.get("HTTP_USER_AGENT", "")[:255])
                messages.error(request, "Email or password is incorrect.")
            else:
                login(request, user)
                m = StaffMembership.objects.filter(user=user, is_active=True).first()
                LoginHistory.objects.create(user=user, restaurant=m.restaurant if m else None, ip_address=ip,
                                            user_agent=request.META.get("HTTP_USER_AGENT", "")[:255])
                nxt = request.GET.get("next")
                if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, request.is_secure()):
                    return redirect(nxt)
                return redirect("accounts:post_login")
    return render(request, "accounts/login.html", {"form": form})


@login_required
def post_login(request):
    m = request.membership
    if m is None:
        if request.user.is_superuser:
            return redirect("platform:overview")
        return render(request, "dashboard/no_access.html", {"reason": "no_membership"}, status=403)
    r = m.restaurant
    if not r.onboarding_done and m.role == "owner":
        return redirect("dashboard:onboarding")
    return redirect(ROLE_HOME.get(m.role, "dashboard:home"))


@require_POST
def logout_view(request):
    logout(request)
    return redirect("accounts:login")


def register(request):
    from apps.subscriptions.models import Plan
    from apps.tenants.services import register_restaurant

    if request.user.is_authenticated and request.membership:
        return redirect("dashboard:home")
    plan = Plan.objects.filter(slug=request.GET.get("plan"), is_active=True).first()
    form = RegisterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if rate_limited(f"register:{hash_value(client_ip(request))}", "5/h"):
            messages.error(request, "Too many sign-ups from this network. Try again later.")
        else:
            d = form.cleaned_data
            try:
                user, restaurant = register_restaurant(
                    owner_email=d["email"], owner_password=d["password"], owner_name=d["full_name"],
                    owner_phone=d["phone"], restaurant_name=d["restaurant_name"],
                    restaurant_type=d["restaurant_type"], city=d["city"], plan=plan)
            except BusinessError as exc:
                form.add_error(None, exc.message)
            else:
                login(request, user, backend="django.contrib.auth.backends.ModelBackend")
                messages.success(request, f"Welcome! {restaurant.name} is on a free trial. Let's set it up.")
                return redirect("dashboard:onboarding")
    return render(request, "accounts/register.html", {"form": form, "plan": plan})


def accept_invite(request, token):
    from .services import accept_invite as _accept

    inv = get_object_or_404(StaffInvitation, token=token)
    if not request.user.is_authenticated:
        messages.info(request, f"Sign in (or create an account) with {inv.email} to join {inv.restaurant.name}.")
        return redirect(f"/accounts/login/?next={request.path}")
    if request.method == "POST":
        try:
            _accept(inv, request.user)
        except BusinessError as exc:
            messages.error(request, exc.message)
        else:
            request.session["active_restaurant_id"] = inv.restaurant_id
            messages.success(request, f"You joined {inv.restaurant.name}.")
            return redirect("accounts:post_login")
    return render(request, "accounts/accept_invite.html", {"inv": inv})


@login_required
def account(request):
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        request.user.set_password(form.cleaned_data["new"])
        request.user.save()
        update_session_auth_hash(request, request.user)
        messages.success(request, "Password updated.")
        return redirect("accounts:account")
    memberships = StaffMembership.objects.filter(user=request.user, is_active=True).select_related("restaurant")
    return render(request, "accounts/account.html", {"form": form, "memberships": memberships,
                                                     "history": request.user.login_history.all()[:10]})


@login_required
@require_POST
def switch_restaurant(request):
    try:
        rid = int(request.POST.get("restaurant_id") or 0)
    except (TypeError, ValueError):
        rid = 0
    if rid and StaffMembership.objects.filter(user=request.user, restaurant_id=rid, is_active=True).exists():
        request.session["active_restaurant_id"] = rid
        request.session.pop("active_branch_id", None)
    return redirect("accounts:post_login")

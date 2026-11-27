from datetime import time

from django.db import transaction

from apps.accounts.models import StaffMembership, User
from apps.accounts.permissions import Role
from apps.core.exceptions import BusinessError

from .models import Branch, BusinessHours, Restaurant, RestaurantSettings

ONBOARDING_STEPS = [
    ("profile", "Restaurant profile", "Logo, type, address and contact details", False),
    ("branch", "Branch & hours", "Your first branch and opening hours", False),
    ("finance", "Currency, tax & service charge", "VAT, tax, service charge and payment methods", False),
    ("menu", "Menu", "Create categories and add your first dishes", False),
    ("tables", "Tables & QR codes", "Create tables and print QR cards", False),
    ("staff", "Invite staff", "Add managers, cashiers, kitchen and waiters", True),
    ("plan", "Subscription", "Choose a plan or continue your free trial", True),
    ("launch", "Launch", "Publish your website and start taking orders", False),
]

DEFAULT_STATIONS = [("Main Kitchen", "main", "#1F7A4D", True), ("Grill", "grill", "#C2410C", False),
                    ("Drinks", "drinks", "#2563EB", False), ("Dessert", "dessert", "#BE185D", False)]


@transaction.atomic
def register_restaurant(*, owner_email, owner_password, owner_name, owner_phone, restaurant_name, restaurant_type,
                        city="", plan=None):
    from apps.kitchen.models import KitchenStation
    from apps.subscriptions.services import start_trial

    email = owner_email.strip().lower()
    if User.objects.filter(email=email).exists():
        raise BusinessError("An account with this email already exists. Sign in instead.")
    user = User.objects.create_user(email=email, password=owner_password, full_name=owner_name.strip(),
                                    phone=owner_phone.strip())
    restaurant = Restaurant.objects.create(name=restaurant_name.strip(), owner=user, restaurant_type=restaurant_type,
                                           city=city, phone=owner_phone, email=email)
    RestaurantSettings.objects.create(restaurant=restaurant, enabled_payment_methods=["cash", "card", "bkash"])
    branch = Branch.objects.create(restaurant=restaurant, name=f"{restaurant.name} – Main", is_main=True, city=city,
                                   phone=owner_phone, code="MAIN")
    for wd in range(7):
        BusinessHours.objects.create(branch=branch, weekday=wd, opens_at=time(10, 0), closes_at=time(23, 0))
    StaffMembership.objects.create(user=user, restaurant=restaurant, role=Role.OWNER, all_branches=True)
    for i, (name, code, color, default) in enumerate(DEFAULT_STATIONS):
        KitchenStation.objects.create(restaurant=restaurant, name=name, code=code, color=color, is_default=default,
                                      sort_order=i)
    start_trial(restaurant, plan)
    return user, restaurant


def onboarding_state(restaurant):
    from apps.menu.models import MenuItem
    from apps.tables.models import Table

    done = set(restaurant.onboarding_completed or [])
    # Auto-detect steps that are satisfied by real data
    if restaurant.logo or restaurant.address:
        done.add("profile")
    if MenuItem.objects.for_tenant(restaurant).exists():
        done.add("menu")
    if Table.objects.for_tenant(restaurant).exists():
        done.add("tables")
    if restaurant.onboarding_done:
        done.add("launch")
    steps = [{"key": k, "title": t, "desc": d, "optional": o, "done": k in done} for k, t, d, o in ONBOARDING_STEPS]
    completed = sum(1 for s in steps if s["done"])
    return {"steps": steps, "completed": completed, "total": len(steps),
            "percent": int(completed * 100 / len(steps))}


def complete_step(restaurant, key):
    done = list(restaurant.onboarding_completed or [])
    if key not in done:
        done.append(key)
    restaurant.onboarding_completed = done
    fields = ["onboarding_completed"]
    if key == "launch":
        restaurant.onboarding_done = True
        restaurant.status = Restaurant.Status.ACTIVE
        fields += ["onboarding_done", "status"]
    restaurant.save(update_fields=fields + ["updated_at"])


def create_branch(restaurant, **fields):
    from apps.subscriptions.services import check_limit

    check_limit(restaurant, "branch_limit", Branch.objects.filter(restaurant=restaurant).count(), "branches")
    branch = Branch.objects.create(restaurant=restaurant, **fields)
    for wd in range(7):
        BusinessHours.objects.get_or_create(branch=branch, weekday=wd,
                                            defaults={"opens_at": time(10, 0), "closes_at": time(23, 0)})
    return branch

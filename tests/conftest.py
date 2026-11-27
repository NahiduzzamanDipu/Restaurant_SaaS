from decimal import Decimal

import pytest
from django.core.cache import cache

from apps.accounts.models import StaffMembership, User
from apps.accounts.permissions import Role
from apps.inventory.models import BranchStock, Ingredient, RecipeLine
from apps.menu.models import Addon, AddonGroup, Category, MenuItem, Variation
from apps.subscriptions.models import Plan
from apps.tables.models import Table
from apps.tenants.services import register_restaurant

ALL_FEATURES = ["qr_ordering", "kds", "pos", "inventory", "purchasing", "analytics", "advanced_reports", "reservations",
                "loyalty", "promotions", "delivery", "api", "sms", "multi_branch"]
PW = "Str0ng-test-pass!"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def plan(db):
    return Plan.objects.create(name="Pro", slug="pro", monthly_price=Decimal("1000"), features=ALL_FEATURES,
                               branch_limit=5, staff_limit=50, table_limit=100, menu_item_limit=500, is_default=True)


def _make_restaurant(name, email, plan):
    owner, r = register_restaurant(owner_email=email, owner_password=PW, owner_name=f"{name} Owner",
                                   owner_phone="01700000000", restaurant_name=name, restaurant_type="restaurant",
                                   plan=plan)
    r.status = "active"
    r.save()
    s = r.settings
    s.vat_rate, s.service_charge_rate = Decimal("5"), Decimal("10")
    s.enabled_payment_methods = ["cash", "card", "bkash"]
    s.save()
    branch = r.branches.get(is_main=True)
    cat = Category.objects.create(restaurant=r, name="Burgers")
    burger = MenuItem.objects.create(restaurant=r, category=cat, name="Burger", price=Decimal("300"),
                                     prep_time_minutes=10)
    fries = MenuItem.objects.create(restaurant=r, category=cat, name="Fries", price=Decimal("100"))
    pizza = MenuItem.objects.create(restaurant=r, category=cat, name="Pizza", price=Decimal("600"))
    Variation.objects.create(item=pizza, name="Small", price=Decimal("500"))
    Variation.objects.create(item=pizza, name="Large", price=Decimal("800"), is_default=True)
    g = AddonGroup.objects.create(restaurant=r, name="Extras", selection_type="multiple", max_select=2)
    cheese = Addon.objects.create(group=g, name="Cheese", price=Decimal("50"))
    Addon.objects.create(group=g, name="Egg", price=Decimal("30"))
    burger.addon_groups.add(g)
    chicken = Ingredient.objects.create(restaurant=r, name="Chicken", unit="g", cost_per_unit=Decimal("0.5"),
                                        min_stock=100)
    BranchStock.objects.create(restaurant=r, branch=branch, ingredient=chicken, quantity=Decimal("1000"))
    RecipeLine.objects.create(menu_item=burger, ingredient=chicken, quantity=Decimal("150"))
    table = Table.objects.create(restaurant=r, branch=branch, number="08", capacity=4)
    return {"r": r, "owner": owner, "branch": branch, "burger": burger, "fries": fries, "pizza": pizza,
            "cheese": cheese, "chicken": chicken, "table": table, "category": cat}


@pytest.fixture
def ta(plan):
    return _make_restaurant("Alpha Kitchen", "owner@alpha.test", plan)


@pytest.fixture
def tb(plan):
    return _make_restaurant("Beta Bistro", "owner@beta.test", plan)


def make_staff(t, role, email):
    u = User.objects.create_user(email=email, password=PW, full_name=role.title())
    m = StaffMembership.objects.create(user=u, restaurant=t["r"], role=role)
    m.branches.set([t["branch"]])
    return u


@pytest.fixture
def staff(ta):
    return {role: make_staff(ta, role, f"{role}@alpha.test") for role in
            (Role.MANAGER, Role.CASHIER, Role.KITCHEN_STAFF, Role.WAITER)}


@pytest.fixture
def login():
    def _login(client, user):
        client.force_login(user)
        return client

    return _login

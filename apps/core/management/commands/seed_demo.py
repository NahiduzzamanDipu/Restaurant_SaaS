"""Seed subscription plans, a platform admin and two demo restaurants.

    python manage.py seed_demo            # idempotent
    python manage.py seed_demo --reset    # delete demo tenants first

Demo logins are listed in README.md ("Demo data"). They are for local development only.
"""

from datetime import time
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.accounts.models import StaffMembership, User
from apps.accounts.permissions import Role
from apps.inventory.models import BranchStock, Ingredient, RecipeLine, Supplier
from apps.kitchen.models import KitchenStation
from apps.menu.models import Addon, AddonGroup, Category, MenuItem, Variation
from apps.promotions.models import Coupon, Promotion
from apps.subscriptions.models import Plan
from apps.tables.models import Floor, Section, Table
from apps.tenants.models import Branch, Restaurant
from apps.tenants.services import register_restaurant

DEMO_PASSWORD = "Demo@12345"

PLANS = [
    dict(slug="starter", name="Starter", monthly_price=1500, annual_price=15000, trial_days=14, branch_limit=1,
         staff_limit=5, table_limit=15, menu_item_limit=80, sort_order=1, support_level="Email",
         description="Everything a single café needs to take QR orders.",
         features=["qr_ordering", "promotions"]),
    dict(slug="growth", name="Growth", monthly_price=3500, annual_price=35000, trial_days=14, branch_limit=2,
         staff_limit=20, table_limit=50, menu_item_limit=300, sort_order=2, support_level="Priority email",
         description="Kitchen display, POS and inventory for busy restaurants.", is_default=True,
         features=["qr_ordering", "kds", "pos", "inventory", "purchasing", "analytics", "reservations", "promotions",
                   "delivery", "sms"]),
    dict(slug="premium", name="Premium", monthly_price=7500, annual_price=75000, trial_days=14, branch_limit=5,
         staff_limit=60, table_limit=200, menu_item_limit=1000, sort_order=3, support_level="Phone & chat",
         description="Multi-branch groups with loyalty, API and advanced analytics.",
         features=["qr_ordering", "kds", "pos", "inventory", "purchasing", "analytics", "advanced_reports",
                   "reservations", "loyalty", "promotions", "delivery", "api", "sms", "multi_branch"]),
    dict(slug="enterprise", name="Enterprise", monthly_price=0, annual_price=0, trial_days=30, branch_limit=50,
         staff_limit=1000, table_limit=2000, menu_item_limit=10000, sort_order=4, support_level="Dedicated manager",
         description="Custom limits, custom domain and integrations.", is_public=True,
         features=["qr_ordering", "kds", "pos", "inventory", "purchasing", "analytics", "advanced_reports",
                   "reservations", "loyalty", "promotions", "delivery", "api", "sms", "multi_branch",
                   "custom_domain"]),
]

MENU = {
    "Starters": {"bn": "স্টার্টার", "station": "main", "items": [
        ("Crispy Chicken Wings", "ক্রিস্পি চিকেন উইংস", 380, None, "6 pcs, honey-chili glaze", ["spicy"], ["gluten"], 12,
         {"popular": True}),
        ("Vegetable Spring Rolls", "ভেজিটেবল স্প্রিং রোল", 220, 190, "Hand-rolled, sweet chili dip", ["veg"],
         ["gluten", "soy"], 10, {}),
        ("Loaded Fries", "লোডেড ফ্রাইজ", 260, None, "Cheese sauce, jalapeño, spring onion", ["veg"], ["dairy"], 8,
         {"recommended": True}),
    ]},
    "Burgers": {"bn": "বার্গার", "station": "grill", "items": [
        ("Classic Chicken Burger", "ক্লাসিক চিকেন বার্গার", 350, None, "Grilled chicken, lettuce, house sauce",
         ["halal"], ["gluten", "egg"], 14, {"featured": True, "popular": True}),
        ("Smoky Beef Burger", "স্মোকি বিফ বার্গার", 450, None, "Beef patty, cheddar, caramelised onion",
         ["halal"], ["gluten", "dairy"], 15, {"featured": True}),
    ]},
    "Pizza": {"bn": "পিজ্জা", "station": "grill", "items": [
        ("Margherita", "মার্গারিটা", 650, None, "Tomato, mozzarella, basil", ["veg"], ["gluten", "dairy"], 18, {}),
        ("Chicken Tikka Pizza", "চিকেন টিক্কা পিজ্জা", 820, 760, "Tikka chicken, onion, green chili", ["spicy", "halal"],
         ["gluten", "dairy"], 20, {"recommended": True}),
    ]},
    "Rice & Mains": {"bn": "ভাত ও মেইন", "station": "main", "items": [
        ("Kacchi Biryani", "কাচ্চি বিরিয়ানি", 480, None, "Mutton, aromatic basmati, borhani on the side",
         ["halal"], ["dairy"], 5, {"popular": True, "featured": True}),
        ("Thai Fried Rice", "থাই ফ্রাইড রাইস", 320, None, "Egg, vegetables, chicken", ["halal"], ["egg", "soy"], 12, {}),
    ]},
    "Desserts": {"bn": "ডেজার্ট", "station": "dessert", "items": [
        ("Chocolate Lava Cake", "চকলেট লাভা কেক", 290, None, "Warm centre, vanilla ice cream", ["veg"],
         ["gluten", "dairy", "egg"], 10, {"recommended": True}),
        ("Mishti Doi", "মিষ্টি দই", 120, None, "Traditional sweet yoghurt", ["veg"], ["dairy"], 2, {}),
    ]},
    "Beverages": {"bn": "পানীয়", "station": "drinks", "items": [
        ("Fresh Lime Soda", "ফ্রেশ লাইম সোডা", 120, None, "Sweet or salted", ["vegan"], [], 3, {}),
        ("Mango Lassi", "ম্যাংগো লাচ্ছি", 180, None, "Alphonso mango, yoghurt", ["veg"], ["dairy"], 4, {"popular": True}),
    ]},
    "Coffee": {"bn": "কফি", "station": "drinks", "items": [
        ("Cappuccino", "ক্যাপুচিনো", 220, None, "Double shot, steamed milk", ["veg"], ["dairy"], 5, {}),
        ("Iced Americano", "আইসড আমেরিকানো", 200, None, "Cold, bold, refreshing", ["vegan"], [], 4, {}),
    ]},
}


class Command(BaseCommand):
    help = "Seed plans and demo restaurants"

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true")

    @transaction.atomic
    def handle(self, *args, **opts):
        if opts["reset"]:
            for slug in ("spice-garden", "bella-napoli"):
                r = Restaurant.objects.filter(slug=slug).first()
                if r:
                    from apps.ordering.models import Order
                    from apps.payments.models import Payment, Refund

                    Refund.objects.filter(restaurant=r).delete()
                    Payment.objects.filter(restaurant=r).delete()
                    Order.objects.filter(restaurant=r).delete()
                    MenuItem.all_objects.filter(restaurant=r).delete()
                    Category.all_objects.filter(restaurant=r).delete()
                    owner = r.owner
                    r.delete()
                    owner.delete()
            User.objects.filter(email__endswith="@demo.test").delete()

        for p in PLANS:
            Plan.objects.update_or_create(slug=p["slug"], defaults=p)
        self.stdout.write("Plans ready")

        if not User.objects.filter(email="admin@platform.test").exists():
            User.objects.create_superuser(email="admin@platform.test", password=DEMO_PASSWORD, full_name="Platform Admin")
        self.stdout.write("Super admin ready")

        if not Restaurant.objects.filter(slug="spice-garden").exists():
            self._spice_garden()
        if not Restaurant.objects.filter(slug="bella-napoli").exists():
            self._bella()
        self.stdout.write(self.style.SUCCESS("Demo data seeded. See README.md → Demo data for logins."))

    # ------------------------------------------------------------------
    def _spice_garden(self):
        growth = Plan.objects.get(slug="premium")
        owner, r = register_restaurant(owner_email="owner@spice.demo.test", owner_password=DEMO_PASSWORD,
                                       owner_name="Rahim Ahmed", owner_phone="01700000001",
                                       restaurant_name="Spice Garden", restaurant_type="restaurant", city="Dhaka",
                                       plan=growth)
        r.slug = "spice-garden"
        r.tagline = "Modern Bangladeshi & global comfort food"
        r.description = ("Spice Garden brings Dhaka's favourite comfort dishes together with wood-fired pizza and "
                         "great coffee. Order from your table, we'll do the rest.")
        r.address = "House 12, Road 45, Gulshan 2"
        r.status = Restaurant.Status.ACTIVE
        r.onboarding_done = True
        r.onboarding_completed = ["profile", "branch", "finance", "menu", "tables", "staff", "plan", "launch"]
        r.social_links = {"facebook": "https://facebook.com/", "instagram": "https://instagram.com/"}
        r.save()
        s = r.settings
        s.vat_rate, s.service_charge_rate = Decimal("5"), Decimal("10")
        s.enabled_payment_methods = ["cash", "card", "bkash", "nagad", "rocket", "bank"]
        s.order_number_prefix = ""
        s.sms_notifications_enabled = False
        s.delivery_enabled = True
        s.delivery_base_fee = Decimal("60")
        s.save()
        main = Branch.objects.get(restaurant=r, is_main=True)
        main.name, main.address, main.city = "Gulshan", "House 12, Road 45, Gulshan 2", "Dhaka"
        main.save()
        second = Branch.objects.create(restaurant=r, name="Dhanmondi", address="Road 27, Dhanmondi", city="Dhaka",
                                       code="DMD")
        from apps.tenants.models import BusinessHours

        for wd in range(7):
            BusinessHours.objects.create(branch=second, weekday=wd, opens_at=time(11, 0), closes_at=time(23, 30))

        stations = {st.code: st for st in KitchenStation.objects.for_tenant(r)}
        KitchenStation.objects.create(restaurant=r, name="Coffee Bar", code="coffee", color="#7C4A2D", sort_order=5)

        sizes = AddonGroup.objects.create(restaurant=r, name="Extras", name_bn="অতিরিক্ত", kind="addon",
                                          selection_type="multiple", max_select=4)
        for n, p in [("Extra cheese", 60), ("Fried egg", 40), ("Extra patty", 150), ("Jalapeños", 30)]:
            Addon.objects.create(group=sizes, name=n, price=p)
        spice = AddonGroup.objects.create(restaurant=r, name="Spice level", name_bn="ঝাল", kind="option",
                                          selection_type="single", is_required=True)
        for i, n in enumerate(["Mild", "Medium", "Hot"]):
            Addon.objects.create(group=spice, name=n, price=0, is_default=i == 1, sort_order=i)
        remove = AddonGroup.objects.create(restaurant=r, name="Remove", kind="option", selection_type="multiple")
        for n in ["No onion", "No mayo", "No lettuce"]:
            Addon.objects.create(group=remove, name=n, price=0)
        sugar = AddonGroup.objects.create(restaurant=r, name="Sugar level", kind="option", selection_type="single")
        for n in ["No sugar", "Less sugar", "Regular"]:
            Addon.objects.create(group=sugar, name=n, price=0)
        ice = AddonGroup.objects.create(restaurant=r, name="Ice", kind="option", selection_type="single")
        for n in ["No ice", "Less ice", "Regular ice"]:
            Addon.objects.create(group=ice, name=n, price=0)
        sides = AddonGroup.objects.create(restaurant=r, name="Add a side", kind="addon", selection_type="multiple",
                                          max_select=2)
        for n, p in [("Fries", 90), ("Coleslaw", 60), ("Soft drink", 60)]:
            Addon.objects.create(group=sides, name=n, price=p)

        items = {}
        for ci, (cname, cdata) in enumerate(MENU.items()):
            cat = Category.objects.create(restaurant=r, name=cname, name_bn=cdata["bn"], sort_order=ci,
                                          station=stations.get(cdata["station"]))
            if cname == "Coffee":
                cat.station = KitchenStation.objects.get(restaurant=r, code="coffee")
                cat.save()
            for ii, (name, bn, price, disc, desc, diet, allergens, prep, flags) in enumerate(cdata["items"]):
                m = MenuItem.objects.create(
                    restaurant=r, category=cat, name=name, name_bn=bn, price=price, discounted_price=disc,
                    description=desc, dietary_tags=diet, allergens=allergens, prep_time_minutes=prep,
                    sku=f"SG-{ci}{ii:02d}", is_popular=flags.get("popular", False),
                    is_featured=flags.get("featured", False), is_recommended=flags.get("recommended", False),
                    sort_order=ii, cost_price=Decimal(price) * Decimal("0.35"))
                items[name] = m
        for n in ("Classic Chicken Burger", "Smoky Beef Burger"):
            items[n].addon_groups.add(sizes, spice, remove, sides)
        for n in ("Margherita", "Chicken Tikka Pizza"):
            Variation.objects.create(item=items[n], name='Small 8"', price=items[n].effective_price - 200, sort_order=0)
            Variation.objects.create(item=items[n], name='Medium 10"', price=items[n].effective_price, is_default=True,
                                     sort_order=1)
            Variation.objects.create(item=items[n], name='Large 12"', price=items[n].effective_price + 250, sort_order=2)
            items[n].addon_groups.add(sizes)
        items["Crispy Chicken Wings"].addon_groups.add(spice)
        items["Thai Fried Rice"].addon_groups.add(spice)
        for n in ("Cappuccino", "Iced Americano", "Mango Lassi", "Fresh Lime Soda"):
            items[n].addon_groups.add(sugar)
        items["Iced Americano"].addon_groups.add(ice)
        Variation.objects.create(item=items["Cappuccino"], name="Regular", price=220, is_default=True)
        Variation.objects.create(item=items["Cappuccino"], name="Large", price=280, sort_order=1)
        Variation.objects.create(item=items["Kacchi Biryani"], name="Half", price=320)
        Variation.objects.create(item=items["Kacchi Biryani"], name="Full", price=480, is_default=True, sort_order=1)
        items["Kacchi Biryani"].track_stock = True
        items["Kacchi Biryani"].stock_qty = 40
        items["Kacchi Biryani"].save()
        items["Chocolate Lava Cake"].available_from = time(12, 0)
        items["Chocolate Lava Cake"].available_until = time(23, 59)
        items["Chocolate Lava Cake"].save()

        # Tables
        for branch, count in ((main, 12), (second, 6)):
            f1 = Floor.objects.create(restaurant=r, branch=branch, name="Ground floor", sort_order=0)
            f2 = Floor.objects.create(restaurant=r, branch=branch, name="Rooftop", sort_order=1)
            indoor = Section.objects.create(restaurant=r, branch=branch, floor=f1, name="Main hall", kind="indoor")
            roof = Section.objects.create(restaurant=r, branch=branch, floor=f2, name="Rooftop", kind="rooftop",
                                          color="#E7F2EC")
            for n in range(1, count + 1):
                on_roof = n > count - 3
                Table.objects.create(
                    restaurant=r, branch=branch, floor=f2 if on_roof else f1, section=roof if on_roof else indoor,
                    number=f"{n:02d}", capacity=[2, 4, 4, 6][n % 4], shape=["square", "round", "rect"][n % 3],
                    pos_x=40 + ((n - 1) % 4) * 150, pos_y=40 + ((n - 1) // 4) * 140,
                    width=110 if n % 3 == 2 else 90)

        # Staff
        staff = [("manager", Role.MANAGER, "Nadia Islam"), ("cashier", Role.CASHIER, "Karim Hossain"),
                 ("kitchen", Role.KITCHEN_STAFF, "Chef Jamal"), ("waiter", Role.WAITER, "Sumon Das"),
                 ("inventory", Role.INVENTORY_MANAGER, "Farhana Akter")]
        for key, role, name in staff:
            u = User.objects.create_user(email=f"{key}@spice.demo.test", password=DEMO_PASSWORD, full_name=name,
                                         phone=f"0171000000{len(key)}")
            m = StaffMembership.objects.create(user=u, restaurant=r, role=role, all_branches=role == Role.MANAGER)
            m.branches.set([main])
        waiter = User.objects.get(email="waiter@spice.demo.test")
        Table.objects.filter(branch=main, number__in=["01", "02", "03", "04", "05", "06"]).update(assigned_waiter=waiter)

        # Inventory
        sup = Supplier.objects.create(restaurant=r, name="Fresh Farm Supplies", contact_person="Mr. Alam",
                                      phone="01811111111", email="orders@freshfarm.test")
        ing = {}
        for name, unit, cost, min_s, qty in [
            ("Chicken breast", "g", "0.45", 2000, 12000), ("Burger bun", "pcs", "15", 20, 120),
            ("Cheddar slice", "pcs", "12", 30, 200), ("House sauce", "ml", "0.20", 500, 4000),
            ("Lettuce", "g", "0.10", 300, 2500), ("Beef patty", "pcs", "90", 10, 60),
            ("Pizza dough", "pcs", "35", 10, 80), ("Mozzarella", "g", "1.20", 1000, 8000),
            ("Coffee beans", "g", "2.50", 500, 3000), ("Milk", "ml", "0.12", 2000, 15000),
        ]:
            i = Ingredient.objects.create(restaurant=r, name=name, unit=unit, cost_per_unit=Decimal(cost),
                                          min_stock=min_s, max_stock=min_s * 10, supplier=sup)
            for b in (main, second):
                BranchStock.objects.create(restaurant=r, branch=b, ingredient=i, quantity=qty)
            ing[name] = i
        for item, lines in {
            "Classic Chicken Burger": [("Chicken breast", 150), ("Burger bun", 1), ("Cheddar slice", 1),
                                       ("House sauce", 20), ("Lettuce", 15)],
            "Smoky Beef Burger": [("Beef patty", 1), ("Burger bun", 1), ("Cheddar slice", 2), ("House sauce", 20)],
            "Margherita": [("Pizza dough", 1), ("Mozzarella", 120)],
            "Chicken Tikka Pizza": [("Pizza dough", 1), ("Mozzarella", 100), ("Chicken breast", 120)],
            "Cappuccino": [("Coffee beans", 18), ("Milk", 150)],
            "Iced Americano": [("Coffee beans", 18)],
        }.items():
            for ingname, q in lines:
                RecipeLine.objects.create(menu_item=items[item], ingredient=ing[ingname], quantity=q)

        Coupon.objects.create(restaurant=r, code="WELCOME10", kind="percent", value=10, max_discount=200,
                              description="10% off your order", min_order_amount=300)
        happy = Promotion.objects.create(restaurant=r, name="Happy Hour Drinks", kind="happy_hour", value=20,
                                         description="20% off all beverages, 3–6 pm", start_time=time(15, 0),
                                         end_time=time(18, 0))
        happy.categories.add(Category.objects.get(restaurant=r, name="Beverages"))
        Promotion.objects.create(restaurant=r, name="Weekend Feast", kind="percent", value=0, is_active=False,
                                 description="Configure and enable for weekends")
        self.stdout.write("Spice Garden ready")

    def _bella(self):
        starter = Plan.objects.get(slug="growth")
        owner, r = register_restaurant(owner_email="owner@bella.demo.test", owner_password=DEMO_PASSWORD,
                                       owner_name="Marco Rossi", owner_phone="01900000002",
                                       restaurant_name="Bella Napoli", restaurant_type="fine_dining", city="Dhaka",
                                       plan=starter)
        r.slug = "bella-napoli"
        r.brand_color = "#8B2E2E"
        r.accent_color = "#D4A24C"
        r.tagline = "Neapolitan pizza, slow-cooked sauces"
        r.address = "Banani 11, Dhaka"
        r.status = Restaurant.Status.ACTIVE
        r.onboarding_done = True
        r.save()
        branch = Branch.objects.get(restaurant=r, is_main=True)
        cat = Category.objects.create(restaurant=r, name="Pizza")
        MenuItem.objects.create(restaurant=r, category=cat, name="Diavola", price=950, description="Spicy salami")
        MenuItem.objects.create(restaurant=r, category=cat, name="Quattro Formaggi", price=1050)
        for n in range(1, 6):
            Table.objects.create(restaurant=r, branch=branch, number=f"{n:02d}", capacity=4)
        self.stdout.write("Bella Napoli ready")

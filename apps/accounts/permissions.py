"""Role based access control.

Permissions are short codes checked by views, API permission classes, services and
WebSocket consumers. A membership may receive extra codes or have codes revoked
through ``StaffMembership.extra_permissions`` / ``revoked_permissions``.
"""


class Role:
    OWNER = "owner"
    ADMIN = "admin"
    MANAGER = "manager"
    BRANCH_MANAGER = "branch_manager"
    CASHIER = "cashier"
    KITCHEN_MANAGER = "kitchen_manager"
    KITCHEN_STAFF = "kitchen_staff"
    WAITER = "waiter"
    INVENTORY_MANAGER = "inventory_manager"

    CHOICES = [
        (OWNER, "Restaurant Owner"),
        (ADMIN, "Restaurant Admin"),
        (MANAGER, "Manager"),
        (BRANCH_MANAGER, "Branch Manager"),
        (CASHIER, "Cashier"),
        (KITCHEN_MANAGER, "Kitchen Manager"),
        (KITCHEN_STAFF, "Kitchen Staff"),
        (WAITER, "Waiter"),
        (INVENTORY_MANAGER, "Inventory Manager"),
    ]


ALL_PERMISSIONS = {
    "dashboard.view": "View dashboard",
    "orders.view": "View orders",
    "orders.manage": "Accept / edit / cancel orders",
    "orders.discount": "Apply discounts & financial adjustments",
    "menu.manage": "Manage menu, categories, add-ons",
    "tables.view": "View tables",
    "tables.manage": "Manage tables, floors, QR",
    "staff.manage": "Manage staff",
    "reports.view": "View reports",
    "pos.use": "Use POS",
    "payments.manage": "Record payments & refunds",
    "payments.refund": "Approve refunds",
    "kitchen.use": "Kitchen display",
    "kitchen.manage": "Manage kitchen stations",
    "inventory.manage": "Inventory, recipes",
    "purchasing.manage": "Suppliers & purchases",
    "reservations.manage": "Reservations",
    "customers.view": "Customers & loyalty",
    "promotions.manage": "Promotions & coupons",
    "settings.manage": "Restaurant settings & website",
    "branches.manage": "Branches",
    "integrations.manage": "Integrations, API keys, webhooks",
    "billing.manage": "SaaS subscription & billing",
    "waiter.use": "Waiter app",
    "service_requests.handle": "Handle customer service requests",
    "reviews.manage": "Respond to / hide reviews",
}

_MANAGER = {
    "dashboard.view", "orders.view", "orders.manage", "orders.discount", "menu.manage", "tables.view",
    "tables.manage", "staff.manage", "reports.view", "pos.use", "payments.manage", "payments.refund",
    "kitchen.use", "kitchen.manage", "inventory.manage", "purchasing.manage", "reservations.manage",
    "customers.view", "promotions.manage", "waiter.use", "service_requests.handle", "reviews.manage",
}

ROLE_PERMISSIONS = {
    Role.OWNER: set(ALL_PERMISSIONS),
    Role.ADMIN: set(ALL_PERMISSIONS) - {"billing.manage"},
    Role.MANAGER: _MANAGER | {"settings.manage"},
    Role.BRANCH_MANAGER: _MANAGER,
    Role.CASHIER: {
        "dashboard.view", "orders.view", "orders.manage", "pos.use", "payments.manage", "tables.view",
        "customers.view", "service_requests.handle",
    },
    Role.KITCHEN_MANAGER: {"orders.view", "kitchen.use", "kitchen.manage", "menu.manage", "inventory.manage"},
    Role.KITCHEN_STAFF: {"orders.view", "kitchen.use"},
    Role.WAITER: {"orders.view", "tables.view", "waiter.use", "service_requests.handle"},
    Role.INVENTORY_MANAGER: {"inventory.manage", "purchasing.manage", "reports.view"},
}

# Where each role lands after login.
ROLE_HOME = {
    Role.KITCHEN_STAFF: "dashboard:kitchen",
    Role.KITCHEN_MANAGER: "dashboard:kitchen",
    Role.WAITER: "dashboard:waiter",
    Role.CASHIER: "dashboard:pos",
    Role.INVENTORY_MANAGER: "dashboard:ingredients",
}

# Roles that every branch-scoped role may grant – owners/admins only can create admins.
ASSIGNABLE_BY = {
    Role.OWNER: {r for r, _ in Role.CHOICES},
    Role.ADMIN: {r for r, _ in Role.CHOICES} - {Role.OWNER},
    Role.MANAGER: {Role.BRANCH_MANAGER, Role.CASHIER, Role.KITCHEN_MANAGER, Role.KITCHEN_STAFF, Role.WAITER,
                   Role.INVENTORY_MANAGER},
    Role.BRANCH_MANAGER: {Role.CASHIER, Role.KITCHEN_STAFF, Role.WAITER, Role.KITCHEN_MANAGER},
}

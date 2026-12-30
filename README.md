# Tablefy – Multi-tenant Restaurant SaaS

Python 3.12+ · Django 5.2 LTS · MySQL 8.0+ · Django REST Framework · Django Channels · Celery · Redis ·
Django Templates + HTMX + Alpine.js + Tailwind · Chart.js

A restaurant operating system: QR table ordering, live order tracking with item-level editing, kitchen display,
POS/cashier, waiter app, tables & floor plan, inventory & recipes, suppliers & purchasing, reservations,
loyalty, promotions, notifications (SMS/email), reports, a public website per restaurant, SaaS subscriptions
and a super-admin platform.

---

## Quick start (local)

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (source .venv/bin/activate on Linux/macOS)
pip install -r requirements.txt
copy .env.example .env            # then set DEBUG=True and the DB_* values for your MySQL
python manage.py migrate
python manage.py seed_demo        # plans, platform admin, 2 demo restaurants
python manage.py runserver 127.0.0.1:8010
```

`runserver` is ASGI (Daphne), so WebSockets work. Without `REDIS_URL` the app uses an in-memory channel layer,
a local-memory cache and eager Celery – fine for one dev process. **Production must set `REDIS_URL`.**

Tests (need a MySQL/MariaDB user that may create `test_<DB_NAME>`):

```bash
pytest            # 39 tests: tenant isolation, pricing, editing rules, KDS, payments, concurrency, WebSockets, full scenario
```

Standalone unit checks (run without MySQL/Django or Node dependencies):

```bash
python -m unittest tests/test_unit_helpers.py -v
node --test tests/test_static_js.mjs
```

### Demo data (local development only)

`seed_demo` creates these accounts, all with password **`Demo@12345`**:

| Login | Role | Lands on |
|---|---|---|
| admin@platform.test | SaaS super admin | `/platform/` |
| owner@spice.demo.test | Owner – Spice Garden (Premium plan, 2 branches) | `/dashboard/` |
| manager@spice.demo.test | Manager | `/dashboard/` |
| cashier@spice.demo.test | Cashier | `/dashboard/pos/` |
| kitchen@spice.demo.test | Kitchen staff | `/dashboard/kitchen/` |
| waiter@spice.demo.test | Waiter | `/dashboard/waiter/` |
| inventory@spice.demo.test | Inventory manager | `/dashboard/inventory/` |
| owner@bella.demo.test | Owner – Bella Napoli (second tenant, for isolation checks) | `/dashboard/` |

Guest ordering: Dashboard → Tables & floor → pick a table → open its QR URL (`/q/<token>/`) on a phone.
Website: `/r/spice-garden/`. API docs: `/api/docs/`.

---

## Architecture

```
config/                 settings (env-driven), ASGI (HTTP + WebSocket router), Celery app + beat schedule
apps/core               tenant-scoped base models/managers, tenant-context middleware, utils (money, rate limit,
                        Fernet field encryption), upload validation, template tags, seed command
apps/accounts           custom User (email login), StaffMembership (role + branch access), RBAC map, login
                        history, shifts/attendance, invitations
apps/tenants            Restaurant (tenant), RestaurantSettings (tax/VAT/SC/payments/loyalty…), Branch, hours,
                        registration + onboarding services
apps/subscriptions      Plan (DB-driven limits/features), Subscription, SaaS invoices, lifecycle task
apps/menu               Category, MenuItem (bn/en, availability windows, stock), Variation, AddonGroup/Addon
apps/kitchen            KitchenStation, KitchenTicket (per order per station, versioned), delay alerts
apps/tables             Floor, Section, Table (secure QR token), TableSession, ServiceRequest, QR scans
apps/ordering           Order, OrderItem (item-level status), add-ons, status/edit history, change requests,
                        realtime event log; services/: pricing, orders, status, editing; consumers + events
apps/payments           Payment, Refund, FinancialAdjustment, CashShift; gateway adapter interface
apps/inventory          Ingredient, BranchStock, StockBatch, StockTransaction ledger, RecipeLine, Supplier,
                        PurchaseOrder(+items), SupplierPayment
apps/reservations       Reservation with conflict-checked table allocation, reminders
apps/customers          Customer, OTP login, addresses, favourites, loyalty ledger, reviews
apps/promotions         Coupon, Promotion (percent / fixed / BOGO / happy hour)
apps/notifications      templates, in-app notifications, delivery log, BulkSMSBD + email providers, retries
apps/integrations       Integration (encrypted credentials), logs, webhooks (HMAC-signed, retried), API keys
apps/audit              AuditLog
apps/reports            analytics/report services (sales, items, hours, kitchen, staff, tables, inventory, COGS)
apps/dashboard          restaurant staff UI (manager, KDS, POS, waiter, settings…) – views call services only
apps/storefront         public site, QR/online ordering, live tracking, customer account, sitemap, domains
apps/platform_admin     SaaS super-admin UI
apps/api                DRF v1 API, API-key/token auth, tenant permission, OpenAPI
```

**Tenant isolation.** Every tenant-owned model has `restaurant` (and `branch` where relevant). Views, API views
and services obtain querysets with `Model.objects.for_tenant(request.restaurant)`; the middleware resolves the
tenant from the user's active `StaffMembership` and re-validates the session-selected branch on every request.
Dashboard forms (`TenantModelForm`) restrict every FK/M2M choice to the tenant. API tenants come from the API
key or the user's membership – never from request data. WebSocket consumers re-check membership, branch access
and permissions on connect. Cross-tenant access returns 404 (tested).

**Order engine.** One central `Order` per placement; screens subscribe to it. Creation runs in one transaction:
server-side re-pricing (client never sends prices), add-on rule validation, portion-stock row locks
(`SELECT … FOR UPDATE`), per-branch daily order number counter (row-locked), idempotency key (unique
constraint), station routing → kitchen tickets, recipe stock deduction, status history. Realtime events are
persisted and broadcast **after commit** to `staff.b<branch>` and `order.<token>` groups; clients de-duplicate by
`event_id`, reconnect with backoff, ask for a catch-up, and fall back to HTMX polling when the socket is down.

**Editing rules (per item).** pending → editable; accepted → editable if the restaurant allows it; preparing →
change request only; ready/served → locked. Every edit re-prices, adjusts stock, bumps the kitchen ticket
version (KDS shows “CHANGED”), writes `OrderEditHistory`, and – if money was already taken – creates a
`FinancialAdjustment` (credits need approval when configured). Nothing changes financial records silently.

**Money.** `Decimal` everywhere, 2dp `ROUND_HALF_UP`. Tax/VAT/service-charge rates are snapshotted onto each
order. Payments lock the order row, reject over-payment (except cash → change), enforce unique transaction IDs
and idempotency keys; failed gateway payments are recorded without touching balances.

## Database schema (main tables)

`accounts_user`, `accounts_staffmembership`(+branches), `accounts_loginhistory`, `accounts_staffshift`,
`tenants_restaurant`, `tenants_restaurantsettings`, `tenants_branch`, `tenants_businesshours`,
`subscriptions_plan`, `subscriptions_subscription`, `subscriptions_subscriptioninvoice`,
`menu_category`, `menu_menuitem`, `menu_menuitemimage`, `menu_variation`, `menu_addongroup`, `menu_addon`,
`kitchen_kitchenstation`, `kitchen_kitchenticket`,
`tables_floor`, `tables_section`, `tables_table`, `tables_qrscan`, `tables_tablesession`, `tables_servicerequest`,
`ordering_order`, `ordering_ordernumbercounter`, `ordering_orderitem`, `ordering_orderitemaddon`,
`ordering_orderstatushistory`, `ordering_orderedithistory`, `ordering_orderchangerequest`, `ordering_realtimeevent`,
`payments_payment`, `payments_refund`, `payments_financialadjustment`, `payments_cashshift`,
`inventory_ingredient`, `inventory_branchstock`, `inventory_stockbatch`, `inventory_stocktransaction`,
`inventory_recipeline`, `inventory_supplier`, `inventory_purchaseorder`, `inventory_purchaseorderitem`,
`inventory_supplierpayment`, `reservations_reservation`, `customers_customer`, `customers_customerotp`,
`customers_customeraddress`, `customers_favoriteitem`, `customers_loyaltytransaction`, `customers_review`,
`promotions_coupon`, `promotions_promotion`, `notifications_notificationtemplate`, `notifications_notification`,
`notifications_notificationlog`, `integrations_integration`, `integrations_integrationlog`,
`integrations_webhook`, `integrations_webhookdelivery`, `integrations_apikey`, `audit_auditlog`.

Key constraints: unique `(restaurant, idempotency_key)` on orders and payments, unique
`(restaurant, method, transaction_id)` on payments, unique `(branch, business_date, seq)` order numbers,
unique `(branch, number)` tables, unique QR tokens, unique `(branch, ingredient)` stock rows,
`(order, kind)` loyalty rows, `(webhook, event_id)` deliveries; composite indexes on hot tenant/branch/status/date
columns.

## API (`/api/v1/`, docs at `/api/docs/`, schema at `/api/schema/`)

Auth: `Authorization: Token <token>` (`POST /api/v1/auth/token/` with staff email + password) or
`X-API-Key: <key>` (Dashboard → Integrations & API, Premium+). Branch: `X-Branch-Id` header.
Errors: `{"error": {"code", "message", ...}}` – 401/403/404/422; throttled (anon 120/min, user 600/min,
public orders 20/min).

| Resource | Endpoints |
|---|---|
| Me | `GET me/` |
| Branches | `GET branches/`, `GET branches/{id}/` |
| Categories | CRUD `categories/` |
| Menu items | CRUD `menu-items/`, `POST menu-items/{id}/availability/` |
| Tables | `GET tables/`, `POST tables/{id}/regenerate-qr/` |
| Orders | `GET/POST orders/`, `POST orders/{id}/status/`, `POST orders/{id}/items/`, `PATCH/DELETE orders/{id}/items/{item}/`, `POST orders/{id}/items/{item}/status/`, `GET/POST orders/{id}/payments/` |
| Kitchen | `GET kitchen/tickets/` |
| Reservations | `GET/POST reservations/`, `POST reservations/{id}/status/` |
| Inventory | CRUD `ingredients/`, `POST ingredients/{id}/stock/` |
| Customers, Payments, Notifications, Staff | list/detail |
| Analytics | `GET analytics/summary/?start=&end=` |
| Public (no auth) | `GET public/qr/{token}/menu/`, `POST public/qr/{token}/orders/`, `GET public/orders/{tracking}/` |

Webhooks (`order.created`, `order.updated`, `order.status_changed`, `order.item_status_changed`,
`payment.received`, `refund.processed`, `reservation.created/updated`) are POSTed with
`X-Webhook-Signature = HMAC_SHA256(secret, "<X-Webhook-Timestamp>." + body)` and retried with backoff.

## Real-time

`ws/staff/<branch_id>/` (session auth, membership + branch + permission checked) and `ws/order/<token>/`
(customer). Events: order.created / updated / status, item.status, change_request.created / resolved,
payment.received, refund.processed, table.status, table.transfer, service.request / updated,
reservation.created / updated, notification. Screens: live order board, dashboard cards, KDS (sound alerts,
timers, modification flags), POS open orders/bill requests, waiter board, table plan, customer tracking.

## Environment variables

See `.env.example` – core (`SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `PUBLIC_BASE_URL`,
`PLATFORM_DOMAIN`, `FIELD_ENCRYPTION_KEY`), MySQL (`DB_*`, `MYSQL_ROOT_PASSWORD` for Compose), Redis/Celery
(`REDIS_URL`, `CELERY_*`), email (`EMAIL_*`), SMS (`SMS_PROVIDER`, `BULKSMSBD_*`), ops (`LOG_LEVEL`,
`SENTRY_DSN`, `SECURE_*`, throttles).

## Deployment (Docker Compose)

```bash
cp .env.example .env        # fill every secret; DEBUG=False; REDIS_URL=redis://redis:6379/0; DB_HOST=mysql
mkdir -p deploy/certs        # fullchain.pem + privkey.pem (e.g. from certbot)
docker compose up -d --build # mysql 8.4, redis, migrate, web (gunicorn+uvicorn ASGI), celery, celery-beat, nginx
docker compose exec web python manage.py createsuperuser
docker compose exec web python manage.py seed_demo   # optional: plans only need the first part; or create plans in /platform/plans/
```

Nginx terminates TLS, serves `/static/` and `/media/`, and upgrades `/ws/` to WebSockets. Point
`*.yourplatform.com` (and tenant custom domains) at the server; `RestaurantDomainMiddleware` maps
`slug.PLATFORM_DOMAIN` / custom domains to the restaurant website.

### Backups & restore

```bash
sh deploy/backup.sh                                   # mysqldump --single-transaction + media tarball, 14-day retention
sh deploy/restore.sh backups/db-YYYYmmdd-HHMMSS.sql.gz [backups/media-….tgz]   # destructive, asks for confirmation
```

Schedule `deploy/backup.sh` nightly via cron and copy `backups/` off-site.

## Integrations

| Integration | Status |
|---|---|
| BulkSMSBD SMS | Implemented (HTTP API, `response_code 202` = accepted, balance check as connection test). Needs `api_key` + `sender_id`; verify against your account's official docs before go-live. |
| Email (SMTP) | Implemented via Django mail; configure `EMAIL_*`. |
| Webhooks | Implemented (signed, retried, delivery log). |
| Manual mobile banking (bKash/Nagad/Rocket send-money), bank, card terminal, cash | Implemented at POS with transaction-ID uniqueness. |
| bKash / Nagad / SSLCommerz / Stripe online checkout | Adapter interface + credential storage + credential test only. **Awaiting merchant credentials and official API docs** – checkout/verify raise `GatewayNotConfigured`. |
| Network ESC/POS printer | Reachability test only; printing uses browser print of 58/80 mm receipt and kitchen-ticket templates. |
| WhatsApp, push, Google Maps distance pricing | Data model/config slots only (future). |

## Known limitations / next steps

- Tailwind runs from the `@tailwindcss/browser` CDN build; for production, compile CSS with the Tailwind
  standalone CLI and serve it from `static/` (no Node backend needed).
- Online gateway checkout (bKash/Nagad/SSLCommerz) awaits merchant credentials.
- Hardware (thermal printers, cash drawer, customer display, barcode scanner) uses browser print / keyboard-wedge
  scanning; direct device drivers need real hardware to test.
- Delivery fee is the configured base fee; distance-based pricing needs a maps provider key.
- Floor-plan editing is drag-to-move (sizes via table form); no rotation handles yet.
- Reports aggregate on `business_date`; very large tenants should add nightly summary tables.
- Local development here used MariaDB 10.11 (same Django MySQL backend); production/Docker targets MySQL 8.4.

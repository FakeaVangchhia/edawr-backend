# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository. Also, whenever you work on another worktree created by me or you, never touch another worktree, you must remain on your current worktree. 

Do not `git push`. Stage and commit; leave pushing to the user.

## Overview

This repository is `edawr-backend` — **the API**, and the only place business
rules live. eDawr is a quick-commerce grocery platform for Aizawl, Mizoram:
customers order from a web storefront and a rider delivers on a 15-minute
promise.

Django 6 + DRF + **PostgreSQL**. Three clients call it and none of them holds a
rule of its own:

- **`../edawr-frontend`** — Next.js customer storefront. UI only. Its own
  repository (`edawr-frontend`), no CI.
- **`../customer-app`** — Expo customer app, a route-for-route port of the
  storefront. Its own repository (`edawr-app`), no CI.
- **`../admin`** — Next.js staff console, port 3001. Its own repository
  (`edawr-admin`), its own `CLAUDE.md`, its own deployment, and CI.
- **`../edawr-delivery`** — Expo rider app. Two commits and **no remote**, so its
  history is one disk. Jest, with one test file so far.

The containing directory `F:\Projects\eDawr` **is not a git repository and must
not become one.** Run git only from inside an application directory.
`deployment.md` in this repository is the runbook for **this API only** — Render.
The other three applications deploy separately and are not described there.

**Two ways to build, and the Docker one is what runs today.** `render.yaml`
describes the intended service: `runtime: python`, reading `.python-version`
and installing with uv from `uv.lock`. The live service was created by hand
with the Docker runtime — its build log pulls `ghcr.io/astral-sh/uv` — so the
`Dockerfile`, `docker-entrypoint.sh` and `.dockerignore` are what deploy it
until the service is re-created from the Blueprint. Keep both paths working;
see "The service is not the one `render.yaml` describes" in `deployment.md`.

`../admin/CLAUDE.md` restates the API contracts below (money, the state machine,
401-vs-403, the two roles) because that file travels with its own repository.
**If you change one of those contracts, change both**, or the next person in the
console repo reads a rule that is no longer true.

`docs/drf.md` explains how this project uses Django REST Framework and why each
choice was made; read it before adding a view.

## Commands

**Dependencies are managed with uv, not pip** — there is no `requirements.txt`.
Never run `pip install`; use `uv add`, which updates `pyproject.toml` and
`uv.lock` together. See `docs/uv.md`.

```bash
uv sync                                  # install from uv.lock
uv run manage.py migrate                 # create/update the schema
uv run manage.py seed                    # sample data — DELETES ALL ROWS
uv run manage.py runserver 8000          # 0.0.0.0:8000 to reach it from the phone
uv run manage.py makemigrations          # after editing api/models.py
uv run manage.py test                    # 738 tests, ~20s on a local Postgres
uv run manage.py check --deploy          # before shipping
```

Run one test module, class or method — the suite is fast, but this is faster:

```bash
uv run manage.py test api.tests.test_checkout
uv run manage.py test api.tests.test_checkout.CheckoutTests.test_stock_is_decremented
uv run manage.py test api.tests.test_checkout --keepdb   # skip create/drop
```

Because `seed` is destructive and cannot be re-run against live data, three
other commands exist:

```bash
uv run manage.py seed_admin --email you@example.com --password '...' --role admin
uv run manage.py demo_clear --dry-run     # then without the flag
uv run manage.py backup_database --dry-run
```

Uploads have their own verifier, because both halves of an image fail silently:

```bash
uv run manage.py check_uploads            # every image_url is in the store
uv run manage.py check_uploads --public   # ...and a browser can read it back
```

Seeded credentials: admin `admin@edawr.local` / `admin1234`, rider
`+919000000002` / PIN `4813`. Interactive docs at `/docs` when `SERVE_API_DOCS`.

**Postgres in development too, not SQLite.** `select_for_update()` — the thing
that stops the last unit of stock being sold twice — is a **no-op** on SQLite, so
a suite that passes there leaves the invariant it exists to protect entirely
unverified. The test runner creates and drops `test_edawr`, so the role needs
`CREATEDB`.

CI (`.github/workflows/ci.yml`) runs against a Postgres service container:
`uv sync --frozen`, `makemigrations --check`, `migrate`, `test`, and
`check --deploy` under production environment variables.

## Where the code lives

`config/` is the Django *project* (settings, WSGI/ASGI, gunicorn, log format,
error handlers). `api/` is the single Django *app*. The modules that carry
design rather than plumbing:

| Module | What it owns |
|---|---|
| `api/models.py` | tables, and `Order.TRANSITIONS` / `advance_status()` |
| `api/pricing.py` | **the only place money is computed** |
| `api/checkout.py` | place / cancel / restock, transactionally |
| `api/payments.py` | online payment: start, confirm, refund, expire |
| `api/razorpay.py` | the wire to Razorpay — HTTP and signatures only |
| `api/dispatch.py` | which riders may see an order, and auto-assign |
| `api/authentication.py` | *who is this?* — never rejects |
| `api/permissions.py` | *may they?* — rejects |
| `api/throttling.py` | one rate-limit class per identity table |
| `api/security.py` | password/PIN hashing, JWT sign + verify |
| `api/audit.py` | one `AuditLog` row per mutating admin action |
| `api/storage.py` | **where an uploaded image goes** — disk or R2 |
| `api/push.py` | best-effort Expo notifications |
| `api/location.py` | live rider/customer positions, and their retention |
| `api/urls.py` | **the complete routing table, marked public or guarded** |
| `api/views/` | one module per resource |

`api/urls.py` is the fastest way to audit the security boundary: every
`(public)` marker there should make you ask "should it be?".

## The rules that matter

### Money is Decimal, and it is never computed on the client
Every price, fee and total is `DecimalField` server-side and quantised
ROUND_HALF_UP in `api/pricing.py` (not Python's default ROUND_HALF_EVEN, which
rounds 0.125 to 0.12 and makes a bill look wrong at a doorstep). A float cannot
represent 0.1, so a basket totalled in floats drifts.

**The checkout request carries product ids and quantities only.** No price, no
fee, no total, and the server reads none from it. `/api/store/quote` exists so
the cart drawer can show the arithmetic that will actually charge the customer.
DRF sets `COERCE_DECIMAL_TO_STRING = False` so money arrives as a JSON number —
the clients display it, they never recompute it.

**Cash carries a fee, and it is a choice-dependent line like the tier.**
`pricing.cod_fee_for` adds `COD_FEE` (₹10) to a cash order, snapshotted as
`Order.cod_fee` and inside `grand_total`, **only while
`ONLINE_PAYMENTS_ENABLED`** — a surcharge on the only way to pay is a price
rise, not a choice. The quote takes `payment_method` and defaults it to cash
exactly as checkout does, so a client that never sends it is quoted what it
is charged. `Basket` carries the method for the same reason it carries the
tier: so nothing can price for UPI and store as cash.

### Order status is a state machine
Legal moves are declared in `Order.TRANSITIONS` and enforced by
`Order.advance_status()`, which also stamps the matching timestamp exactly once.
**Never assign `order.status` directly.** An illegal move raises `ValueError`,
which views turn into a **409** — a conflict with the order's state, not a bad
request.

```
Awaiting payment → Placed               (online only; payments.confirm)
       └──────────→ Cancelled           (abandoned / window closed)
Placed → Packing → Ready → Dispatched → Delivered
   └────────┴────────┴──────────────────→ Cancelled
                Ready → Packing           (bag reopened)
                       Dispatched → Ready    (rider hands it back)
                       Dispatched → Failed   (attempted, did not happen)
```

*What is legal* is `TRANSITIONS`. *Who may ask for it* is `ADMIN_TARGETS` /
`RIDER_TARGETS` in `views/orders.py`, and both checks apply. A rider can never
cancel (that decision, and the refund conversation behind it, belongs to the
store); a manager can never dispatch (that means a specific rider physically
took the bag).

Cancelling goes through `checkout.cancel_order()`, never `advance_status` alone,
because it must also restore stock under a lock.

`Failed` is terminal and restores **nothing** — when the rider reports it the bag
is on a bike, and restocking then would list units the store cannot pick.
`checkout.restock_failed_order()` is the separate step behind
`POST /api/orders/{id}/restock`, idempotent on `restocked_at`, and takes no body.
The reason belongs to the move to `Failed` itself, which refuses an empty one
(stored as `cancellation_reason`): that sentence is what the store reads when
the customer rings.

### Checkout is one transaction, with rows locked in primary-key order
`api/checkout.py` locks product rows with `select_for_update()` ordered by id, so
two baskets containing the same products cannot deadlock. Stock check, item
insert and stock decrement land together or not at all.

### Checkout is idempotent on `Idempotency-Key`
A retried POST used to create a second order and decrement stock twice, and on
Aizawl mobile data a retry is the normal case. The key arrives as a **header**,
never a body field — the checkout body is the money boundary and stays ids and
quantities only — and is deduped by a unique constraint on
`Order.idempotency_key`. A replay answers **200**, not 201: it created nothing.

`place_order` is a thin non-atomic wrapper around `_place_order`, and the
ordering is load-bearing: the dedupe read is *outside* the transaction, or every
retry holds product locks while it looks; and the `IntegrityError` recovery is in
the wrapper, because a rolled-back atomic block cannot run another query.

### Online payment: the order exists before the money, and waits for it
`payment_method="online"` creates the order as **`Awaiting payment`** with its
stock already decremented — held, so the last unit cannot be sold to someone
else while this customer types a card number. Nothing acts on it in that state:
no staff or rider target includes `Placed`, the console's board and every
analytics figure read through `Order.objects.sales()`, and the rider feed only
ever shows `Ready`. `payments.confirm()` is the one route to `Placed`.

**The browser is never trusted about money.** Checkout's response carries
Razorpay Checkout options for a Razorpay order created for exactly
`to_paise(grand_total)`; the browser reports back a payment id and signature,
and `confirm` verifies the signature, **fetches the payment from Razorpay**, and
refuses it unless the Razorpay order, currency and amount all match. The webhook
(`/api/payments/razorpay/webhook`, HMAC over the raw body) and the expiry sweep
converge on the same idempotent `confirm`. `razorpay_payment_id` is unique, so
one payment settles one order.

**Abandoned payments are cancelled, never silently kept.**
`payments.expire_unpaid_orders()` cancels and restocks anything older than
`PAYMENT_WINDOW_MINUTES`; with no background worker it runs lazily at checkout,
on the staff order list and on the tracking page (plus `manage.py
expire_payments` for a cron). It **asks Razorpay first** and confirms instead
of cancelling if a payment was captured, so a lost verify call never loses a
customer's money. Money arriving after cancellation is recorded and refunded.

For an online order `paid_at` / `amount_collected` are stamped by `confirm` and
`collected_by` stays NULL; `advance_status` stamps them on Delivered **only for
cash**. The cash reconciliation filters `payment_method="cod"`, and the status
view refuses `amount_collected` on an online order — a rider must never record
cash for a card payment, or the customer is asked to pay twice.

**Refunds.** `cancel_order` refunds a paid online order after commit
(`payments.refund_on_commit`, never able to fail the cancel); a refusal is kept
in `refund_error` and `POST /api/orders/{id}/refund` is the retry, idempotent on
`refunded_at`. A failed delivery is not refunded automatically.

**No third-party call under a row lock**, except `refund`, which holds one order
row across the call on purpose: a double refund is worse than a slow request.

### Reaching Delivered records the cash
`payment_method = "cod"` is an intention. `paid_at`, `amount_collected` and
`collected_by` are what happened, and `advance_status()` stamps the first two on
the move to Delivered — in the model, not in a view, so no route there can omit
them. `amount_collected` defaults to `grand_total`; a rider revises it down when
the customer paid short, and above the total is a 400 (that is change owed back,
not revenue).

`GET /api/analytics/cash` is the only endpoint in `views/analytics.py` bucketed
by `paid_at` rather than `created_at`, because it answers "what is in the till
tonight" and an order placed at 23:50 and delivered at 00:05 is tomorrow's cash.

### Two product serializers, on purpose
`ProductSerializer` (admin) carries cost price, supplier and shelf location.
`StoreProductSerializer` (public) carries none of them and reduces `stock` to
`in_stock` + `low_stock`. Separate classes so exposing margin data would need a
deliberate edit rather than a forgotten exclusion. The same reasoning splits
`OrderSerializer` from `OrderTrackingSerializer`.

`views/store.py` is the module-level version of that boundary: everything in it
is reachable without a token, so nothing in it may return a staff-only
serializer. Authenticated customer endpoints live in `views/customer.py` for
exactly that reason, not in `store.py`.

### Dispatch is a pull, and a reject is remembered
Every available rider in range sees every `Ready` order **except ones they have
declined**; first to accept wins, the loser gets a 409. Declines live in
`order_rejections`. The alternative — offering to one rider at a time with a
timeout — needs a scheduler and a background worker to be correct, because an
offer nobody answers has to expire and something has to expire it. The pull
design needs neither and fails honestly: the worst case is an order nobody
takes, which `GET /api/orders?stalled=true` shows the manager directly.

### Coordinates are nullable, and that is load-bearing
`Order.customer_latitude/longitude` are `null=True` with **no default**. They
used to default to the *store's own* position, so an order carrying no position
recorded the customer as standing at the counter: every rider measured 0.00 km
away, the radius filter matched everyone, and the rider app showed a confident,
false `0.0 km`. Geolocation is opt-in at checkout and declining it is a supported
outcome — `dispatch._rank` returns every rider at distance `None` for such an
order, sorted last. Distance is straight-line haversine; Aizawl is built on
ridges, so it decides whether an order is plausibly in a rider's area and is
never presented as an ETA.

### Live position is telemetry, and it never becomes authority
`api/location.py` records where a rider is (`RiderLocation`, one row per rider,
overwritten), where they went during a delivery (`OrderLocationPing`,
append-only, **written only while an order is `Dispatched`**) and where the
customer says they are waiting (`OrderCustomerLocation`, one row per order,
opt-in).

Four rules hold this together, and each exists because the obvious alternative
is worse:

- **Freshness is `received_at`, the server's clock — never `recorded_at`.** A
  handset's clock can be wrong by an hour, and staleness read from a client's
  own timestamp is staleness the client decides. `recorded_at` is stored anyway,
  because the gap between the two is how a burst replayed after a dead spot is
  told apart from a live fix.
- **A stale position is hidden from the customer and shown to the manager.**
  Past `LOCATION_STALE_SECONDS` (90) the tracking page shows nothing, because a
  marker that stopped moving reads as a rider who is nearly there. The console
  shows the last known fix with its age, because "last seen 4 minutes ago near
  Chanmari" is exactly what a manager needs and an empty map is not.
- **The customer's live position never touches `Order.customer_latitude`.**
  That column is the checkout position the radius check and dispatch were
  decided on. A fix taken later from a moving car must not be able to move where
  the bag is going.
- **None of it feeds dispatch.** `dispatch._rank` still ranks on the rider's
  static `base_latitude`. Ranking on live positions changes who gets offered
  work, so it needs its own reasoning about a rider whose phone is off — it is a
  separate decision, not a free improvement.

`GET /api/store/orders/{token}/rider-location` is a **separate route rather than
fields on `OrderTrackingSerializer`**, whose docstring promises "no rider
identity, no distances". It answers `{"rider": null}` for every reason the answer
is no — not dispatched, already delivered, never reported, gone stale — because
distinguishing them would tell a token holder when a rider's phone went dark. It
carries a point, a heading and a distance, and never a rider's id, name, phone or
`base_latitude`, which is where a member of staff lives.

`distance_km` is `None`, never `0`, for an order with no coordinates — the same
invariant as `_rank`, for the same reason.

**The trail is pruned and nothing else prunes it.** `manage.py prune_locations`
must be scheduled; see `deployment.md`. `Order.advance_status` deletes the
customer's position on any terminal move — in the model, so no route can omit
it, and it is the one write in an otherwise write-free method.

### A notification is a prompt, never the delivery mechanism
`api/push.py` wakes a rider's phone when an order is assigned or lands in the
pull feed. The rider app's fifteen-second poll remains the source of truth —
every path here is best-effort, off unless `PUSH_ENABLED`, and silent on every
failure, because it runs inside the transaction that assigns an order and must
never be able to fail it. Same contract as `api/audit.py`, for the same reason.

Two things to know before editing it. **The send is deferred to
`transaction.on_commit` and then to a daemon thread**: never buzz a phone about
an assignment a rollback undid, and never hold `select_for_update` locks across a
call to a third party. **The commit hook has its own `try`** — hooks run after the
caller returned, inline on the connection, so anything raised there is a 500 on a
request whose work already committed.

`RiderDevice.expo_token` is unique across the table, not per rider: a handset
that changes hands at shift change must belong to whoever signed in last, or one
order buzzes two riders. Notifications carry the address and the amount only —
they render on a lock screen, so the customer's name and number stay in the app.

### Buying needs an account, and an unverified one sees less
`Customer` is the third identity table (`AdminUser`, `User`, `Customer`), keyed
on the phone number `normalise_phone` already produces at checkout. **Checkout
requires a customer token** (`CheckoutView.permission_classes = [IsCustomer]`):
no token is **401**, which sends both clients to sign-in and back; a staff token
is 403. Browsing, the basket and `/api/store/quote` stay public. Guest checkout
was the main path until the shop chose otherwise, so `Order.customer` stays
nullable — every order placed before then has none, and tracking, claiming and
`visible_orders` still serve them. The customer comes from the token and never
from the body, exactly as the rider does; no customer id appears in any path
under `/api/customer/`. Tests place orders through `place_order` (signs in as a
shared `shopper()`) or `guest_order` (the same, detached, for the old rows).

`phone_verified_at` is the seam the design hangs on. Setting a password proves
someone *knows* a number, not that they hold the SIM, so
`views/customer.py::visible_orders` shows an unverified account only the orders
linked to it; a verified one additionally sees unclaimed orders carrying its
number — and `customer__isnull=True` inside that clause is small and
load-bearing, because Indian mobile numbers are recycled and an order already
belonging to somebody must never be matched by phone.

**The OTP flow is built and stateless, and it kept the no-migration promise.**
`api/otp.py` signs a `TimestampSigner` token carrying the customer id, the
number, and an **HMAC of the code** under `SECRET_KEY` — never the code, because
the client holds the token and six digits is a second of offline work against a
bare hash. `POST /api/customer/phone/challenge` and `.../verify` are the two
routes; neither takes a phone number in the body.

The cost of statelessness is that **there is no attempt counter**, so the `otp`
throttle scope *is* the attempt limit. Ten an hour against a six-digit code is
0.001% of the space per hour; loosening it is removing the lock, not tuning a
convenience. `test_throttling.py::OtpScopeTests` is the guard.

What is still missing is only the wire: `api/sms.py` has `console` and
`disabled` backends and no provider, because sending to an Indian number needs
DLT registration before an operator will deliver it. `disabled` answers 503
rather than a silent 200, and `check_production_safety()` refuses to boot on
`console`. See "Phone verification" in `deployment.md`.

**A forgotten password is reset with a one-time code, from either of two
routes** (`api/password_reset.py`). An Admin issues one from the console
(`POST /api/customers/<id>/password-reset`) and reads it out; or, once an SMS
provider exists, `POST /api/auth/customer/password/forgot` texts one. Both are
redeemed at `POST /api/auth/customer/password/reset`, which bumps
`token_version` and answers with a session. Unlike the OTP challenge, **a reset
code is a row** (`customer_password_resets`, HMAC only, never the code): the
redeemer is anonymous, so an IP-keyed throttle is no attempt limit, and the
counter on the row is — `PASSWORD_RESET_MAX_ATTEMPTS` wrong guesses delete it.
The counter must commit on a failed request, so `redeem` raises only after its
`atomic()` block. **Only an SMS code stamps `phone_verified_at`**; a staff code
proves somebody convinced the shop, not that they hold the SIM.

The escape hatch is the tracking token: `POST /api/customer/orders/claim`, and
`claim_token` on signup, link one order the caller can prove they hold.
**Possession of the token is the evidence, not the phone number** — it is already
the whole credential for public tracking, so claiming grants nothing new.

### Adding a fourth identity means adding a fourth throttle class
DRF's `AnonRateThrottle` returns no key once a request is authenticated, and each
per-account throttle returns none for a caller it does not recognise, so
`DEFAULT_THROTTLE_CLASSES` covers everyone exactly once only while the two sets
match. Getting it wrong is silent: nothing raises, and the new caller is simply
unmetered everywhere. It has already happened twice.

`throttle_ident` in `api/throttling.py` is the one place that knows how to name a
caller, and it namespaces by table — admin #3, rider #3 and customer #3 all exist
and are three different people, so a key built on `pk` alone merges them.
`api/tests/test_throttling.py` is the regression guard.

`NUM_PROXIES` is the other half of this. Left at DRF's default of `None`, the
throttle key for an anonymous caller is the *entire* client-supplied
`X-Forwarded-For` header, so a fresh bucket is one header away and the login,
checkout and tracking limits become decoration.

### Auth
- `api/authentication.py` answers *who is this?* and never rejects.
  `api/permissions.py` answers *may they?* and rejects.
- All three token kinds share a secret and are told apart by a `typ` claim. Each
  authentication class returns `None` — never raises — for the others' tokens,
  because DRF stops at the first class that returns a user.
- **The rider comes from the token, never the body.** `accept`/`reject`/`status`
  take no rider id and each checks ownership.
- `is_active` is re-checked on every request, so deactivating a rider revokes
  access immediately rather than when their 12-hour token expires.
- **Tokens carry `ver`, and a bump signs out every device.** `ver` is the
  account's `token_version`, compared against the row the auth class already
  reads; the logout endpoints increment it, as do password and PIN resets. A
  retired token is **401** — we no longer know who is calling — so the client
  clears its session. Per-device revocation would need a blacklist that outlives
  the token; this is deliberately coarser.
- **`ait` bounds the session, not the token.** `/api/auth/me` mints a fresh token
  on every call, so without a claim that survives refresh a stolen token renews
  itself forever. `ait` records when the session began, is copied forward
  unchanged, and `/me` refuses past `SESSION_MAX_HOURS`. Ordinary requests are
  unaffected — only renewal is capped.
- A valid token of the **wrong kind** gets **403**, not 401. 401 means "I don't
  know who you are" and is what makes the web clients clear their stored session;
  clearing it on 403 would sign an admin out of pages they merely lack rights
  for. `test_auth.py` asserts this contract.

### Two console roles, decided by the row and never by the token
`AdminUser.role` is `admin` or `manager`. A **Manager** runs the store: products,
categories, orders, riders, prices, settings, every figure in analytics. An
**Admin** adds three things — `/api/admins`, `/api/audit`, and `/api/customers`
(finding a shopper's account and issuing a password-reset code for it, which
hands someone a way into that account on the strength of a phone call).

- `IsAdmin` means "an active AdminUser", i.e. either role. `IsOwnerAdmin` is the
  Admin-only guard. **Do not change `IsAdmin`.**
- **The role is not a JWT claim.** `AdminJWTAuthentication` re-reads the row on
  every request, which is what makes `is_active` an immediate revocation; the
  role inherits that, so a demotion takes effect on the next request rather than
  in twelve hours. Adding a role claim would trade that for a stale copy.
- `views/admins.py` refuses, with **409**, to let you change your own role,
  deactivate yourself, or demote the last active Admin. Without the third, one
  click leaves the console unadministrable.

### Images live in a bucket, and the path in the database does not say so
`api/storage.py` has two backends behind one pair of functions, chosen by
`UPLOAD_BACKEND`: `local` writes to a directory, `r2` writes to Cloudflare R2.
Production runs `r2`.

**The stored value is the same under both.** `image_url` on Product, Category
and OrderItem keeps holding `/uploads/<name>`, and the R2 object key is that
same path without its leading slash. So switching backends moves where new
bytes land and nothing else — no row changes, no migration, and the hostname
still never reaches the database. `manage.py migrate_uploads_to_r2` copies the
files; it walks **rows**, not the upload directory, because a working tree
accumulates orphans no product ever pointed at.

That relative path is also what protects `OrderItem.image_url`, a snapshot
frozen at checkout. A column holding absolute URLs would make every change of
image host a rewrite of financial history.

Three things about the R2 backend are wrong by default, and each fails quietly:

- **`ContentType` must be set explicitly.** R2 stores what it is given and
  defaults to `application/octet-stream`, which a browser downloads instead of
  rendering. It comes from the magic-byte sniff, never from the client's header.
- **The endpoint must not name the bucket.** Cloudflare's dashboard shows an
  "S3 API" address ending in `/<bucket>`; boto3 appends the bucket itself.
  `settings.py` derives the endpoint from the account id so that mistake is not
  available.
- **The bucket is private until you say otherwise.** `R2_PUBLIC_BASE_URL` is the
  r2.dev subdomain or custom domain a browser actually reads from, and without
  it uploads succeed while every image 404s. `check_production_safety()` refuses
  to boot without it, because nothing on this side would otherwise notice. The
  clients need the same value in `NEXT_PUBLIC_MEDIA_URL` /
  `EXPO_PUBLIC_MEDIA_URL`, baked in at build time — so a change here is a
  rebuild of three applications, not a restart of one.

**`local` is refused outside development unless the disk is declared.** This is
the failure the object store was built to end, and it is the only one in
`check_production_safety()` whose symptom is a *successful* request: an upload to
a container filesystem returns 200, the row keeps its `/uploads/<name>`, the
console shows the picture — and the next deploy discards the bytes, so the
storefront is a grid of empty tiles the following morning and somebody has to
photograph the shelf again. `UPLOAD_DISK_PERSISTENT=true` is the opt-out for a
genuinely mounted volume (`render.yaml` still mounts one); it has to be typed
because nothing else notices.

**`manage.py check_uploads` is how you know.** It walks the rows and confirms
each `image_url` is in the configured store; `--public` additionally fetches it
from `R2_PUBLIC_BASE_URL` and checks the `Content-Type` is an image, which is the
only check that catches a private bucket or a client built against the wrong
media host. It exits non-zero, so it belongs in a deploy check. Run it after the
first upload following any change to the bucket, its public access, or either
media variable.

`save` raises `StorageError` and the view answers **502**. That is deliberately
unlike `api/audit.py` and `api/push.py`, which are best-effort and silent: a
manager told nothing here saves a product with no picture. `delete` keeps the
old contract — it never raises, and it refuses anything that is not a
`/uploads/<name>` path this application produced.

**`settings.TESTING` pins `UPLOAD_BACKEND` to `local`.** A developer whose
`.env` carries `r2` would otherwise have the upload suite write into the live
bucket and the cleanup tests delete from it, and every test would still pass.
The R2 path is exercised against a stub client in `test_uploads.py`.

### Every mutating admin view records who did it
`api/audit.py::record(...)` writes one `AuditLog` row. It never raises — an audit
failure must not fail the request that already committed — and it strips anything
named like a credential, so a PIN reset is logged as `pin_reset` and not as a
PIN.

### Operational settings are a table, commerce settings are the environment
`StoreSettings` (singleton, `pk=1`) holds opening hours, the accept-orders kill
switch, the delivery radius and the store's coordinates. Fees, thresholds and the
delivery tiers stay in environment variables.

The line is *operational vs commercial*. The first four change within a shift and
the person changing them is behind the counter, so requiring a redeploy to pause
checkout during a power cut means the shop keeps promising 15-minute delivery it
cannot make. Prices are decisions that should change with the care of a deploy.
`GET`/`PATCH /api/settings`, either console role, audited.

`StoreSettings.load()` is a plain SELECT with a `get_or_create` fallback, not
`get_or_create` outright — it is on the checkout path and on every
`/api/store/config`, and the savepoint plus INSERT attempt was measurable.

### The app refuses to boot on insecure configuration
`api/apps.py::check_production_safety()` raises outside development if
`JWT_SECRET` is the published placeholder, `ALLOWED_HOSTS` is `*` or empty,
`DJANGO_SECRET_KEY` is unset (it would fall back to `JWT_SECRET`, so one leak
would be two), `CACHE_URL` is unset (throttle counters would go in per-process
memory and every limit would be silently multiplied by the worker count — and the
login limit is what makes a 4-digit rider PIN a credential), or `CORS_ORIGINS` is
empty or `*`. Each is exploitable, not merely untidy. `test_startup.py` covers
them.

Two more are about uploads rather than exposure, and are there because the damage
is permanent instead: `UPLOAD_BACKEND=r2` with any R2 variable missing, and
`UPLOAD_BACKEND=local` without `UPLOAD_DISK_PERSISTENT`. See "Images live in a
bucket" above — both fail while returning 200, which is why boot is the only
place left to catch them.

## Conventions & gotchas

- Error responses are always `{"detail": "..."}` (`api/exceptions.py`). Raise
  `NotFound`/`ValidationError`, or return `Response({"detail": ...}, status=...)`.
  Never return a bare error dict. `config/handlers.py` covers the paths DRF never
  sees, so a 404 on a mistyped URL is JSON too.
- A bad request body is **400**, not 422.
- **DRF `CharField` rejects `""`.** Optional text fields use the shared
  `OPTIONAL_TEXT` kwargs in `serializers.py`.
- **`default=` is what makes PUT replace.** `required=False` alone leaves an
  omitted field unchanged.
- URLs carry **no trailing slash** and `APPEND_SLASH = False`, because a
  redirected POST loses its body.
- Nest-heavy queries need `.prefetch_related("items")` and
  `.select_related("delivery_boy")`, or listing 50 orders is 101 queries.
- `OrderItem.product` is `on_delete=PROTECT` on purpose; the delete view counts
  references first and returns a 409 telling the caller to deactivate instead.
- Uploads return a **relative** `/uploads/<name>` path; the clients prefix it
  with their media base. See "Images live in a bucket" above.
- Phone numbers are normalised to `+91XXXXXXXXXX` by `api/validators.py` on both
  storage and login. Two spellings of one number would otherwise be two accounts.
- Every model pins `Meta.db_table`, so a table name is a decision here rather
  than something Django derives. Keep doing that on new models.
- `manage.py seed` deletes and reinserts **rows** only; it never touches the
  schema, but it does wipe hand-added admins.
- Migrations are source code — commit them, and write them to survive existing
  data. `0003_quick_commerce` is the worked example: it renames the old status
  vocabulary, backfills totals, dedupes category names before a unique
  constraint, and populates tracking tokens row by row before making the column
  unique (a single `AddField` with a callable default evaluates it once and gives
  every row the *same* value — for a tracking token, that means any holder could
  read every order).
- Tests swap in an MD5 password hasher (`settings.TESTING`). PBKDF2 must stay
  slow in production; it turned a 6-second suite into 53 seconds.
- `api/tests/base.py` clears the cache between tests (throttle counters are not
  in the transaction Django rolls back), opens the store around the clock (the
  default 07:00–22:00 would make every checkout test fail after ten at night),
  and returns money as `Decimal` so assertions mean what they say. Use its
  fixtures rather than building rows by hand.
- `api/schema.py` teaches drf-spectacular about the three custom auth classes.
  A new token kind needs an entry there or `/docs` will describe it as public.

## Known gaps

No partial refunds (full only), and no reconciliation job against Razorpay
settlements. No token revocation list (a
leaked token is valid until it expires; deactivating the account is the
revocation path and is immediate). No background worker, so no scheduled
dispatch, no delivery-time analytics job, no email or SMS — though `render.yaml`
does schedule `prune_locations` as a cron service, which is the one recurring
task that exists.

**Live location is half live.** `api/location.py`, its three tables and four
routes, and the console's rider panel were complete and dormant for want of a
client; the rider app now reports. `edawr-delivery/src/location.ts` and the loop in
`DeliveryScreen` POST `/api/delivery/location` every fifteen seconds **while the
app is in the foreground and the rider is carrying a `Dispatched` order**, and
stop on `order_id: null` — which is the contract `RiderLocationReportView`'s
docstring already specified. Nothing on this side changed to enable it.

So "Never reported" is now the ordinary state of an idle rider rather than
evidence of a missing client, and the console's roster says so.

**The customer-facing half is built, without a map.** The storefront's
tracking page (`src/app/order/[token]/LiveRider.tsx`) and the customer app's
(`src/components/LiveRider.tsx`) poll `/api/store/orders/<token>/rider-location`
every five seconds while the order is `Dispatched` and the page is visible, and
show distance, direction and freshness — never an ETA. "Share my location" is
the opt-in that POSTs the customer's own `/location` (re-sent every minute while
the page is open), and the rider app's Navigate button prefers that point over
the checkout coordinates while `is_stale` is false. What is still missing is a
tile map: it needs a provider, a key and a tile origin in both CSPs, which is
the shop's decision rather than a default. The storefront draws a radar of the
two points instead, and the data source is one hook (`useRiderPosition`) that a
push listener could replace.

**Phone verification has nowhere to send a code — and that is now the only
thing missing.** The challenge, the verification, the throttle and the tests are
built (`api/otp.py`, `api/sms.py`, `test_phone_verification.py`); what does not
exist is a provider, because sending to an Indian number needs DLT registration
first. `SMS_BACKEND=disabled` is the default and answers **503** rather than a
silent 200, so `Customer.phone_verified_at` stays null and an unverified account
still sees only the orders placed while signed in to it. "Phone verification" in
`deployment.md` lists the four steps that finish it. The same provider switches
on "Forgot password?" by SMS; until then a password reset goes through an Admin
at the shop, which works today.

**`manage.py backup_database` cannot run on Render**: it needs `pg_dump`, and the
native runtime has no `apt-get`. Neon's point-in-time recovery is the backup, and
the command still runs from a laptop against the production URL. See "Backups" in
`deployment.md`.

**Online payment is built but only tested against a stub.** `api/payments.py`
and `test_payments.py` cover the whole lifecycle against an in-memory fake of
`api/razorpay.py`; settings under `TESTING` point the API base at a closed port
so a test can never reach the merchant account. A real test-mode payment end to
end, the webhook registration, and the storefront CSP are the steps in "Online
payment" in `deployment.md`. The Expo customer app pays by opening the
storefront's `/order/<token>` page in the browser (Razorpay's React Native SDK
would need a native build); its tracking screen picks up the result. A lazy
sweep failure is logged and swallowed (`payments.sweep_quietly`), and a checkout
whose Razorpay order could not be created releases its idempotency key so the
retry is a fresh order.

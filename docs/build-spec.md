# Build specification: ClaimBucket

This document fully describes an application to be built from scratch. Build exactly what is described: the same stack, data model, behaviour, screens, API and integration. Where it gives names (models, fields, URLs, NetSuite script IDs), use them exactly.

---

## 0. Purpose and scope
A multi-tenant SaaS web application (plus a REST API for a future mobile app):
- Employees of client companies **enter Expense Reports without a NetSuite licence**.
- Reports are checked against an expense policy and approved in the portal through configurable approval rules.
- Approved reports are posted to the company's NetSuite account as native `expenseReport` transactions, with receipts.
- NetSuite reports payment status and deletions back.

Each client company is an **account** (tenant). One installation serves many accounts. The system owner (platform operator) manages accounts. Each account's administrator manages everything else inside the portal.

The UI imitates NetSuite's concepts wherever NetSuite has an equivalent: the account/role switcher, role permissions and restrictions, sublists, segment names (Subsidiary, Department, Class, Location).

---

## 1. Technology stack
| Part | Choice |
|---|---|
| Language/framework | Python 3.12, **Django 5.2 LTS** (server-rendered templates) |
| API | Django REST Framework, `djangorestframework-simplejwt` (JWT with rotation and blacklist), `drf-spectacular` + `drf-spectacular-sidecar` (OpenAPI 3, Swagger UI, ReDoc) |
| Background jobs | `django-q2` (ORM broker), scheduled jobs |
| Audit | `django-simple-history` |
| Database | PostgreSQL in production (`dj-database-url`, `psycopg[binary]`); SQLite for local development |
| Files | Local filesystem, or S3 via `django-storages[s3]` (`RECEIPT_STORAGE=s3`) |
| Images | `Pillow`, `pillow-heif` (HEIC) |
| NetSuite | `requests`, `requests-oauthlib` (TBA/OAuth 1.0a), `PyJWT[crypto]` + `cryptography` (OAuth 2.0 M2M client assertion) |
| Encryption | `cryptography` Fernet (MultiFernet, key rotation) |
| Static files | `whitenoise`; **Tailwind CSS v4** (`@tailwindcss/cli` 4.x) compiled to `static/css/app.css` and **committed** (Node is needed only to rebuild CSS) |
| Icons/fonts | Bootstrap Icons font, Inter and Sora fonts, all self-hosted under `static/vendor/` (no CDN) |
| Server | `gunicorn` |
| Monitoring | `sentry-sdk` (optional, via `SENTRY_DSN`) |
| Virus scan | Optional ClamAV (`CLAMAV_HOST`/`CLAMAV_PORT`, INSTREAM protocol) |
| Dependencies | `requirements.in` (ranges) → `pip-compile --generate-hashes --allow-unsafe` → `requirements.txt` (pinned with hashes) |
| Containers | `Dockerfile` (one image; roles `web`, `worker`, `release` chosen by an entrypoint argument), `docker-compose.yml` (web, worker, Postgres) |
| CI | GitHub Actions + Dependabot (pip, npm, GitHub Actions, Docker) |

### Project layout
```
config/            settings.py (everything from environment variables; reads .env in development), urls.py, wsgi/asgi
tenants/           accounts, memberships, roles, NetSuite connection, auth backend, middleware, scoping, jobs, admin
expenses/          models, services (workflow), routing (approval rules), policy, visibility, custom_fields,
                   setup (generic Setup framework), views, forms, notifications, receipts, rates, tasks, demo, templates
api/               DRF serializers, views, urls, JWT auth with X-Role, idempotency, netsuite_inbound
netsuite/          auth.py (OAuth2 M2M / TBA), client.py (REST, SuiteQL, metadata, mock), sync.py, integration_log.py
netsuite_scripts/  SuiteScript 2.1 files + objects/ (SDF XML)
templates/         base.html, registration/login.html
assets/app.css     Tailwind source with component classes
static/            compiled CSS, vendor fonts/icons, logo
docker/            entrypoint
```

---

## 2. Multi-tenancy (row level, one database)

### 2.1 Context
- `tenants/context.py` holds two `ContextVar`s:
  - `_current`: the active `Tenant`;
  - `_role`: `(user_id, role_key)`.
- Functions:
  - `get_current_tenant()`, and `require_tenant()`, which raises `NoActiveTenant(RuntimeError)`;
  - `activate(tenant)` / `deactivate(token)`;
  - `get_current_role(user)`, which returns the role key only when the user id matches;
  - `activate_role`, `activate_time_zone(tenant)`;
  - the context managers `tenant_context(tenant, user=None, role=None)` and `no_tenant()`.
- Role key values:
  - `"admin"`: account administrator;
  - `"employee"`: no extra permissions;
  - the string id of a `TenantRole`.

### 2.2 Scoping (`tenants/scoping.py`)
- `TenantOwned` (abstract): `tenant = FK(Tenant, CASCADE)`. On save, if no tenant is set, it is filled from the active tenant (the save fails if none is active).
- `TenantScoped` (abstract): has no tenant column. `TENANT_PATH` names the path to it, e.g. `"report__tenant"` for lines and `"rule__tenant"` for rule steps.
- **`TenantManager` / `TenantQuerySet`**:
  - The default manager `objects` returns only rows of the active tenant.
  - A queryset built while **no** tenant is active (module-level form/DRF querysets) is *pending*. Every clone made later applies the tenant active at that moment.
  - Executing a pending queryset with no tenant active raises `NoActiveTenant`; executing the pending original directly raises `RuntimeError`.
  - This makes a missing tenant fail loudly instead of leaking data.
- `all_tenants`: an unscoped manager, used only by the Django admin, migrations and loops over accounts.
- Following foreign keys uses the base manager (unscoped). That is safe, because rows only point within their own tenant.

### 2.3 Request, API and job context
- **`TenantMiddleware`:**
  - reads `session["tenant_role"] = "<tenant_id>:<role_key>"`;
  - validates it against the user's active memberships in active tenants;
  - activates tenant, role and time zone.
  - With no valid choice it uses the membership's `last_role_key` (most recent `last_used_at`).
  - If the user has no membership, it shows a "no access" page (superusers can still open `/admin/`).
  - It resets the context at the end of the request.
- **API:** the JWT authentication class activates tenant and role from the `X-Role: <tenant_id>:<role_key>` header (default: the last used). The inbound NetSuite authentication activates the tenant that owns the API key.
- **Jobs:**
  - `tenants.jobs.enqueue(func_path, *args)` queues `run_in_tenant(tenant_id, func_path, *args)`, which runs the function inside the tenant.
  - `@per_tenant` wraps a scheduled function so it runs once per active tenant.
  - Management commands accept `--account <slug>` (all active accounts when omitted, where that makes sense).
- **Time zone:** `Tenant.time_zone`, or the `DJANGO_TIME_ZONE` setting when empty, is activated for every request and job.

### 2.4 Models (`tenants`)
- **Tenant** (verbose name "account"):
  - `name`, `slug` (unique, used by `--account`);
  - `is_active`;
  - `time_zone` (CharField, **no model choices**; the form offers `TIME_ZONES` = zoneinfo names with "/" and not "Etc/"; this keeps migrations stable across servers);
  - `logo` (TextField data URI of a small PNG, not editable directly; uploaded through the settings form, resized to ≤ 64 px high, PNG);
  - `created_at`.
  - Property `badge`: "Demo" if the connection is mock, "SB" if the account ID contains `_SB`/`-SB`, otherwise empty.
  - Property `netsuite`: get-or-create the connection.
- **Restriction** (TextChoices):
  - `none` "None";
  - `own_unassigned` "Own and unassigned";
  - `segment_subordinates` "Own and segment's subordinates";
  - `employee_subordinates` "Own and employee's subordinates".
- **TenantRole** (TenantOwned, verbose name "role"):
  - `name` (unique per tenant), `description`;
  - `permissions` M2M `auth.Permission`;
  - `restriction` (default `employee_subordinates`);
  - `restrict_department` (default True), `restrict_class`, `restrict_location`;
  - property `restricted_segments` → a list of `department` / `ns_class` / `location`.
- **Membership** (TenantOwned):
  - `user` FK → User;
  - `is_admin` ("account administrator");
  - `roles` M2M TenantRole;
  - `is_active`, `created_at`;
  - `last_role_key`, `last_used_at`.
  - Unique `(tenant, user)`.
- **NetSuiteConnection** (one-to-one Tenant, created with the tenant):
  - `auth_mode`: `mock` "Demo (no NetSuite, simulated)" | `oauth2` "OAuth 2.0 machine-to-machine (recommended)" | `tba`;
  - `account_id` (regex `^[0-9A-Za-z_-]*$`);
  - OAuth2: `client_id`, `certificate_id`, `private_key` (encrypted), `jwt_algorithm` (PS256 default | ES256 | RS256);
  - TBA: `consumer_key`, `consumer_secret`, `token_id`, `token_secret` (all encrypted);
  - behaviour: `sync_on_approve` (True), `mark_supervisor_approved` (True), `external_id_prefix` ("EXPPORTAL-"), `receipt_restlet_script_id`, `receipt_restlet_deploy_id`, `timeout` (60);
  - inbound key: `inbound_token_hash` (SHA-256, indexed), `inbound_token_hint` (last 4 characters);
  - `updated_at`.
  - Methods:
    - `new_inbound_token()` returns a `secrets.token_urlsafe(48)` once and stores the hash;
    - `for_inbound_token(token)` (class method, active tenants only);
    - `as_config()` = `settings.NETSUITE` overlaid with this connection's values, plus a `CACHE_KEY`.
- **`EncryptedTextField`:**
  - Fernet with the keys from `FIELD_ENCRYPTION_KEYS` (comma-separated; the first key encrypts, all decrypt).
  - In DEBUG or tests, a key is derived from `SECRET_KEY`.
  - In production, missing keys are a startup error (the deploy check).
- `tenants.netsuite.ns_config()` returns the active tenant's `as_config()`. `get_client()` returns a NetSuite client cached per tenant and `CACHE_KEY`.

### 2.5 Login and permissions (`tenants/backends.py`, `EmailBackend`)
- **Login:**
  - by email, case-insensitive; the first matching user wins (emails are unique in practice);
  - by username if the input has no "@";
  - unknown users take the same time as a wrong password.
- Django's user and group permissions are ignored. `get_all_permissions(user)`:
  - **superuser:** everything;
  - **no active tenant:** nothing;
  - **role `admin`** (and `is_admin`): every permission of the apps `expenses` and `tenants` (account admin permissions);
  - **role `employee`:** nothing;
  - **role id:** that role's permissions (only if the membership holds the role);
  - **no role chosen** (jobs, or looking at another person): the union of all their roles, or all admin permissions if `is_admin`.
  - Results are cached on the user object per tenant and role.
- **Rules on granting:**
  - Nobody can grant a permission they don't have themselves (enforced in the role form and the user form).
  - Only admins can make admins.
- **The Django admin:**
  - only superusers can open it (`admin.site.has_permission = superuser_only`);
  - the menu link shows only for superusers;
  - `TenantAdmin` adds a tenant with its first administrator (email, name, password; reuses an existing user with that email) and a time zone;
  - tenants cannot be deleted (only deactivated).
- **Switching account and role:**
  - `/account/switch/` (`tenants:switch_role`) lists all `tenant_id:role_key` choices: Administrator if `is_admin`, each role, and "Employee" if the person has an employee record or no roles;
  - posting a choice stores it in the session and updates `last_role_key` / `last_used_at`;
  - after login the user lands in the last used choice.
- Management command `create_account --name --slug --admin-email --admin-password [--time-zone]`.

---

## 3. Expense domain models (`expenses`)
All models below are `TenantOwned` unless marked *(scoped)*. Users edit most of them, so most have `history = audit_trail()` (simple-history with a `history_user` that takes the request user, and change reasons in `_change_reason`).

### 3.1 NetSuite reference data
- Abstract **NetSuiteRecord**:
  - fields: `ns_id`, `name`, `is_active`, `last_synced`;
  - unique `(tenant, ns_id)`;
  - ordered by name.
- **Subsidiary** (+ `currency` FK Currency, the base currency).
- Abstract **Segment(NetSuiteRecord)**:
  - `parent` = FK self (null, SET_NULL);
  - `with_descendants()` returns the ids of the record and all records below it (iterative, cycle-safe);
  - concrete models: **Department**, **NsClass** (verbose "class"), **Location**.
- **Currency** (+ `symbol`).
- **ExpenseCategory** (+ `description`, `requires_receipt`).
- **ExpenseTransactionType** (+ `kind`: `reimbursement` | `petty_cash` | `cash_advance`).
- **AccountingPeriod**:
  - fields: `start_date`, `end_date`, `closed`, `ap_locked`, `all_locked`;
  - property `accepts_expense_reports` = not closed/locked.
- **CurrencyRate**: `ns_id`, `base_currency`, `currency`, `rate` (Decimal 20,10), `effective_date`, `last_synced`.

### 3.2 People
- **Employee(NetSuiteRecord)**:
  - `user` FK User (null), `entity_id`, `email`;
  - `subsidiary`, `department`, `ns_class`, `location`;
  - `supervisor` FK self;
  - **`expense_delegates` M2M User**: users who may enter reports for this employee. Label "Expense delegates", help text "These people can enter expense reports for this employee."
- One user may have **several employee records** (one per subsidiary). The user picks one (`/subsidiary/`, stored in the session; in the API, `employee` in the request).
- Users are linked to employees by matching email (`link_users_to_employees`).

### 3.3 Reports
- **ExpenseReport**, header fields:
  - `employee`, `tran_date`, `purpose`;
  - `subsidiary`, `department`, `ns_class`, `location`, always copied from the employee (`apply_employee_segments()`);
  - `transaction_type`;
  - settlement: `is_settlement`, `settles` (OneToOne self, related `settlement`), `return_payment_date`, `return_proof` (File), `ns_return_proof_file_id`.
- **Status and workflow fields:**
  - `status`: `draft` | `pending_approval` | `approved` | `paid`;
  - `submitted_at`;
  - **`entered_by`** FK User (who created it, e.g. a delegate);
  - `approved_by`, `approved_at`, `approved_on_behalf_of`, `last_reminded_at`, `rejection_reason`;
  - `paid_date`, `payment_reference`, `ns_status`.
- **NetSuite sync fields:**
  - `sync_status`: `not_sent` | `sent` | `failed` | `deleted` | `not_needed`;
  - `external_id` (UUID, unique per report; rotated after a NetSuite deletion);
  - `ns_internal_id`, `ns_tran_id`, `sync_attempts`, `last_sync_error`, `synced_at`, `ns_deleted_at`, `ns_deleted_by`.
- Other fields: `custom_values` JSON (`{key: value}`), `created_at`, `updated_at`.
- **Properties:**
  - `reference` = `ER-<pk zero-padded to 5>`;
  - `total` (in base currency), `advance_total`, `amount_due`, `amount_to_return`;
  - `is_cash_advance`, `is_editable` (draft);
  - `netsuite_external_id` = prefix + UUID;
  - `entered_on_behalf` (`entered_by` exists and isn't the employee's user).
- **Queryset helper:** search by number, matching `ER-00012`, `12` or `ns_tran_id` (case-insensitive contains), and a date range on `tran_date`.
- **ExpenseLine** *(scoped via report)*:
  - `expense_date`, `category`, `amount` (Decimal 14,2, ≥ 0), `currency`, `exchange_rate` (Decimal 20,10), `memo`;
  - `receipt` (File), `ns_receipt_file_id`;
  - `advance_line` (OneToOne self, for settlements);
  - `custom_values` JSON;
  - property `base_amount` = amount × rate, rounded to 2 decimals.

### 3.4 Approval
- **ApprovalGroup**: `name`, `description`, `is_finance` (at most one per tenant), `members` M2M User.
- **ApproverType**: `person` | `supervisor` | `group` | `finance`.
- **ApprovalRule**:
  - `name`, `priority`, `is_active`, `description`;
  - conditions (null means any): `subsidiary`, `department`, `ns_class`, `location`, `transaction_type`, `settlement` (`any` | `only` | `exclude`), `min_amount`, `max_amount`;
  - `matches(report, total)`.
- **ApprovalRuleStep** *(scoped via rule)*: `sequence`, `approver_type`, `user`, `supervisor_level` (≥ 1), `group`, `min_amount` (step only needed above this amount).
- **ReportApprovalStep** *(scoped via report)*:
  - a copy of the rule's steps when the report is submitted: `sequence`, `rule`, `rule_name`, `approver_type`, `user`, `supervisor_level`, `group`;
  - `status` (`pending` | `approved` | `skipped`), `note`, `acted_by`, `acted_on_behalf_of`, `acted_at`.
- **ApprovalDelegation** (out of office): `delegator`, `delegate`, `start_date`, `end_date`, `reason`. Delegator ≠ delegate; dates are valid.

### 3.5 Policy and configuration
- **CategoryLimit**:
  - `category`, `currency` (the base currency the limit is in), `max_amount`;
  - **`blocking`** (False = warning only);
  - `departments`, `classes`, `locations` (M2M; empty = all);
  - `specificity` = the number of non-empty dimensions;
  - `scope` (text such as "Sales, Jakarta Office").
- **CustomField**:
  - `scope`: `header` "Header (body)" | `line` "Line (column)";
  - `label`, `key` (slug, unique per tenant and scope; generated from the label);
  - `field_type`: `text` | `number` | `date` | `checkbox` | `list` | `ns_list`;
  - `ns_field` (the NetSuite field ID: `custbody_…` for header, `custcol_…` for line; validated by prefix);
  - `ns_list` (the NetSuite list or record type, for `ns_list`);
  - `required`, `default`, `help_text`, `order`, `is_active`;
  - `transaction_types` M2M (empty = all types).
- **CustomFieldOption** *(scoped via field)*: `value` (NetSuite internal ID for `ns_list`), `label`, `is_active`, `order`. For `ns_list` fields, options are pulled from NetSuite.

### 3.6 Logs and API support
- **SyncLog**: `kind` (`push_report` | `pull_reference` | `status_update`), `report`, `success`, `message`, `request_payload`, `created_at`.
- **IntegrationLog**:
  - `direction` (`outbound` | `inbound`), `activity`, `method`, `endpoint`;
  - `record_type`, `record_id`, `ns_record_id`, `report`;
  - `request_payload` (secrets masked: `client_assertion`, `client_secret`, `password`, `token`, `access`, `refresh`, `access_token`);
  - `response_status`, `response_body` (truncated), `success`, `error`, `duration_ms`.
  - Purged after N days by a job.
- **IdempotencyKey** (not tenant-owned): `user`, `key`, `method`, `path`, `fingerprint` (hash of the body), `completed`, `response_status`, `response_body`, `created_at`.

---

## 4. Business rules

### 4.1 Who may enter for whom (expense delegates)
- `acts_for(user, employee)`: the employee's own user, or a user in `employee.expense_delegates`.
- `enterable_employees(user)`: the user's own employee records, plus the employees who list the user as a delegate.
- **New report:**
  - a single **New report** button;
  - the form shows an **Employee** select only when there is more than one possible employee (the active employee record plus the employees the user enters for); default: the user's active employee record;
  - segments, currency and exchange rates follow the **selected employee**;
  - `entered_by` = the user.
- The report belongs to the employee. The delegate can edit, submit and create settlements; both employee and delegate receive status emails.
- **A delegate can never approve a report they entered.**

### 4.2 Visibility (`expenses/visibility.py`)
- A user always sees:
  - their own reports;
  - reports they entered (`entered_by`);
  - reports they are an approver of (current or past steps, including as an out-of-office delegate).
- Other people's reports follow the **role restriction** (`role_restrictions(user)` → a list of `(restriction, segments)`; when several roles apply, the union):

  | Restriction | Other people's reports visible |
  |---|---|
  | `none` | all reports in the account |
  | `employee_subordinates` | reports of every employee below the user's employee records in the supervisor hierarchy (recursive) |
  | `own_unassigned` | for **each ticked segment** (AND across segments): the report's segment equals one of the user's employee segments, **or is empty** |
  | `segment_subordinates` | for each ticked segment (AND): the report's segment is one of the user's segments **or any descendant** (`with_descendants`) |

- **Which restriction applies:**
  - superuser, or the active role `admin` (with `is_admin`): `none`;
  - the active role `employee`, or a member without roles: `employee_subordinates` (the default);
  - with no chosen role (jobs): all roles, plus `none` if `is_admin`.
- `others_filter(user)` → a `Q`, or `None` (meaning all); it is cached on the user object. `sees_all(user)` = `others_filter is None`.
- **Lists:**
  - `visible_reports(user)` = own ∪ entered ∪ approver ∪ `others_filter`;
  - `team_reports(user)` = other people's visible reports, excluding drafts;
  - `has_team(user)` = true if the restriction is `none`/segment based, or the user has subordinates.

### 4.3 Expense policy (`expenses/policy.py`, `check(report)` → errors and warnings)
Checked on submit. Errors block; warnings are shown on the report and to the approver. `check_many` runs it for lists without N+1 queries.
- **Errors:**
  - report date in the future;
  - report date in a NetSuite period that is closed or locked;
  - a line date in the future, or older than `EXPENSE_MAX_AGE_DAYS` (default 90, 0 = off). Not checked for Cash Advances (a plan) or settlements;
  - a missing receipt where `category.requires_receipt` and amount > 0 (not on Cash Advances);
  - a line over a **blocking** category limit ("Reduce the amount to submit.");
  - required custom fields missing (header and lines; zero-amount settlement lines are skipped);
  - no lines; on a non-settlement, any amount ≤ 0.
- **Warnings:**
  - a line over a warning-only limit;
  - a line's exchange rate more than `EXPENSE_RATE_TOLERANCE` (default 5%) away from NetSuite's rate for that date;
  - a possible duplicate: same person, category, date, amount and currency in another line or report (ignore the advance line a settlement copied);
  - a settlement with an amount to return but no return payment date or proof.
- **Limit selection:**
  - among limits for the line's category and the report's base currency whose dimensions match the report (empty dimension = any);
  - pick the **most specific**; on a tie, the **lowest** `max_amount`;
  - compare with `line.base_amount`.

### 4.4 Submitting and approval (`expenses/services.py`, `expenses/routing.py`)
- **`submit(report, user)`:**
  1. requires `acts_for` and a draft;
  2. runs the policy check (errors → ValidationError);
  3. applies the employee segments;
  4. sets the status to pending approval and `submitted_at`, and clears the rejection reason;
  5. builds the approval chain and notifies the approvers.
- **Building the chain (`build_chain`):**
  - The first active rule by `(priority, id)` that `matches` wins; its steps are copied to `ReportApprovalStep`s.
  - A step with `min_amount` is skipped when total ≤ `min_amount` (note: "Only needed above X").
  - A `person` step whose user is the author becomes `supervisor` level 1.
  - A step with the same single approver as the previous step is skipped.
  - If every step was skipped, the first becomes pending ("At least one approval is always required").
  - No matching rule → no steps → **default routing**.
- **Default routing:**
  - the employee's supervisor;
  - if the supervisor has no portal user or is inactive, escalate up the chain;
  - if nobody is found, the **Finance approval group** (`ApprovalGroup.is_finance`; any member).
- **Approvers of a step:**
  - `person` → that user;
  - `supervisor` (level N) → the N-th supervisor up (escalating past unavailable ones);
  - `group` → any member;
  - `finance` → any member of the Finance group.
  - **Out-of-office:** an active `ApprovalDelegation` (today within the dates) lets the delegate act for the delegator; recorded as `acted_on_behalf_of` / `approved_on_behalf_of`, with the role text "Delegated by X".
  - **Never** the report's own employee user, and never its `entered_by` delegate.
  - There is **no** "approve anything" permission.
- **`approve`:**
  - marks the current step approved;
  - if more steps remain, notifies the next approvers;
  - otherwise sets the status to approved and `sync_status = not_sent` and notifies the employee;
  - if `SYNC_ON_APPROVE`, enqueues `push_report` (the approver never waits for NetSuite).
- **`reject(report, user, reason)`:**
  - allowed while pending, or when approved with no NetSuite transaction yet; a reason is required;
  - back to draft with the reason; approval and sync fields reset after approval;
  - notifies the employee.
  - Who may reject: the current approvers, and Finance (`sees_all` + `expenses.change_expensereport`) for approved reports.
- **Editing:** only drafts (including rejected ones), by `acts_for` users. Delete: drafts only.
- **Reminders:** a daily job emails approvers of reports pending longer than `APPROVAL_REMINDER_DAYS` (default 3) since `submitted_at`/`last_reminded_at`.
- **Rule tester:** on the approval rules page, choose an employee, transaction type, settlement flag and amount; it shows the matching rule and the approver(s) of each step (`routing.preview`).

### 4.5 Transaction types, Cash Advance and settlement
- Types come from the NetSuite custom record `customrecord_exp_txn_type`, whose field `custrecord_exp_ett_kind` (`reimbursement` | `petty_cash` | `cash_advance`) gives the kind. The default for a new report is the first `reimbursement` type.
- A **Cash Advance** is a plan: future dates are allowed and no receipts are needed. It's approved and paid like any report.
- **Settlement** (`create_settlement(advance, user)`, idempotent, one per advance):
  - only for a **paid** Cash Advance, by `acts_for` users;
  - creates a draft with `is_settlement=True`, `settles=advance`, the same type and employee, and `entered_by` = the user;
  - purpose "Settlement of ER-…: …"; custom values copied;
  - one line per advance line (`advance_line` set, same fields, amount starting at the advanced amount).
- **The settlement form:**
  - only the actual amounts (≥ 0; 0 allowed), receipts and line custom fields can be changed;
  - lines cannot be added or removed;
  - the return payment date and the return proof file can be entered.
- **Amounts:**
  - `advance_total` = the advance's total;
  - `amount_due` = total − advance_total (negative means the employee returns money);
  - `amount_to_return` = max(0, −amount_due).
- **On push:**
  - if every actual amount is 0, nothing is posted (`sync_status = not_needed`);
  - otherwise zero lines are omitted, and the custom body fields link the advance and the settlement (see 6.4);
  - after posting, the advance in NetSuite gets `custbody_exp_settlement_ref` = the settlement.

### 4.6 Receipts (`expenses/receipts.py`)
- **Accepted types:** JPEG, PNG, HEIC/HEIF, WebP and PDF, detected by content, not by extension. Maximum `MAX_RECEIPT_SIZE_MB` (10).
- **Images:**
  - EXIF orientation applied;
  - converted to JPEG (HEIC/WebP → JPEG);
  - resized to a maximum of 2000 px on the long side;
  - all metadata (GPS) stripped.
- **Optional ClamAV scan:** infected files are rejected; the upload is refused if the scanner is configured but unreachable.
- **Storage:** file names `receipts/<tenant>/<yyyy>/<mm>/<uuid>.<ext>`. Downloads only through a view that checks report visibility.
- Phone camera capture works: `<input accept="image/*,application/pdf" capture>` is optional; the regular picker also allows the camera.

### 4.7 Exchange rates (`expenses/rates.py`)
- Pulled from NetSuite (`currencyrate`) for the last `EXCHANGE_RATE_HISTORY_DAYS` (400).
- `rate_for(currency, base, date)`:
  - the latest rate on or before the date;
  - 1 for the same currency;
  - also tries the inverse.
- The report form fetches the rate via `GET /exchange-rate/?currency=&date=&employee=` (JSON) when the currency or date changes. The user may override it (a policy warning appears if it's beyond the tolerance).

### 4.8 Email notifications (`expenses/notifications.py`)
- **Events** (subject; audience):
  - `submitted` ("{ref} from {employee} needs your approval"; the current approvers and their active out-of-office delegates);
  - `approved`, `returned` (with the reason), `paid`, `payment_reversed`, `netsuite_deleted` (the employee's user and the `entered_by` delegate);
  - `reminder` (approvers).
- **Templates:**
  - text and HTML for every event, in `expenses/templates/emails/`: `base.html`, `_message.html`, `_details.txt` (reference, employee, purpose, total, lines), and one `.txt` per event;
  - links use `PORTAL_BASE_URL`.
- Sent in the background (enqueue); failures are logged and never block the action.

### 4.9 Audit trail
Every change to reports, lines, approval steps, rules, groups, limits, custom fields, delegations, roles, memberships and employees is recorded with the user and a change reason. The report detail page shows a **History** section (date, who, what changed, reason). Setup edit pages show "Last changed by … on …".

---

## 5. Web interface

### 5.1 Look
- **Light theme** in the style of the Algolia documentation:
  - white background, slate text, light borders;
  - the primary colour is indigo/blue (`#003dff`-like); rounded-lg cards; subtle shadows;
  - Inter for text, Sora for headings.
- **Tailwind component classes** in `assets/app.css`: `btn`, `btn-primary`, `btn-secondary`, `btn-danger`, `btn-sm`, `card`, `field` (inputs), `label`, `badge-*` for statuses, `table-portal`, `sublist` styles, `checklist`.
- Use full class names in templates (Tailwind can't see classes built from pieces).
- Status badges: Draft grey, Pending Approval amber, Approved green, Paid blue; a sync badge when failed or deleted.

### 5.2 Layout (`templates/base.html`)
- **Top bar (NetSuite-style), left to right:**
  - a menu toggle button;
  - the **app logo**, then a divider, then the **account logo** (if any), the **account name**, and a small tag `Demo` or `SB` (from `badge`).
- **Top right:** the **user's name** and the active role name. Hovering (or focusing/clicking on touch) opens a menu:
  - the name and email;
  - **Log out** (a POST form);
  - **View my roles** (`/account/switch/`);
  - the roles in this account (click to switch);
  - **Switch to another account**: the other accounts with their roles (click to switch);
  - the **Django admin** link, for superusers only.
- **Left sidebar:**
  - **Expense:**
    - My reports;
    - Approvals (with a count badge);
    - Team reports (if `has_team`);
    - Out of office;
  - **Setup:** each item shown only if the user has at least one permission on it:
    - Approval rules;
    - Approval groups;
    - Category limits;
    - Expense categories;
    - Custom fields;
    - Out-of-office delegations;
    - Users;
    - Roles;
    - Employees;
    - NetSuite data (subsidiaries, departments, classes, locations, currencies, transaction types, accounting periods, exchange rates);
    - NetSuite integration (logs);
    - NetSuite connection;
    - Account settings.
  - **Collapse:**
    - The sidebar collapses to icons only (`html[data-sidebar=collapsed]`), remembered in `localStorage` (wrapped in try/catch).
    - On phones it is hidden and slides in over the page (`data-sidebar-open`), with a backdrop.
- Flash messages under the top bar. Responsive down to 360 px, with no horizontal scroll (tables scroll inside their card).
- **Checklist picker** (for M2M selections such as delegates, members, limit dimensions, role permissions):
  - a bordered box with a **filter** input, a "*n* selected" count and two columns of checkboxes;
  - the filter JS lives in `base.html` (`data-checklist`).

### 5.3 Pages
- **Login** (`/accounts/login/`): Email and Password. Then the account/role switcher, or straight in if there's one choice.
- **Subsidiary choice** (`/subsidiary/`): appears when a user has several employee records.
- **My reports** (`/`):
  - the reports the user can enter or entered;
  - status tabs (All, Draft, Pending Approval, Approved, Paid);
  - a search box (`number` = `ER-…`, number or NetSuite number), `date_from`, `date_to`;
  - an **Employee filter** when the user enters for others;
  - pagination (25);
  - columns: Number, Date, Employee (when relevant), Purpose, Type, Total, Status, NetSuite number;
  - the **New report** button.
- **Report form** (`/reports/new/`, `/reports/<pk>/edit/`):
  - **Header:**
    - Employee (only when choosable);
    - Date, Purpose, Transaction type;
    - read-only Subsidiary / Department / Class / Location from the employee;
    - header custom fields.
  - **Expenses sublist (NetSuite-style table):** Date, Category, Currency, Amount, Exchange rate, Amount in base currency (computed live), Memo, Receipt (upload, replace, remove), line custom-field columns, and row actions **Add**, **Copy previous**, **Remove**.
  - Totals; Save; Save & submit.
  - Rejected drafts show the rejection reason at the top.
- **Report detail** (`/reports/<pk>/`):
  - header fields, including custom fields, "Entered by X" when entered on behalf, and the transaction type;
  - lines with receipt links;
  - the total in base currency;
  - policy errors and warnings;
  - the **approval chain** (each step: label, status, who acted, on behalf of, note; or "Pending with: …");
  - NetSuite info: sync status, NetSuite number, internal ID, last error, and a *Send to NetSuite* button for users with the sync permission;
  - payment info;
  - settlement info (advance, actual, amount due/to return, return date and proof);
  - **actions** depending on permissions: Edit, Submit, Delete, Approve, Reject (asks for a reason), Create settlement, Send to NetSuite;
  - the history table.
- **Approvals** (`/approvals/`): reports waiting for the user (including as out-of-office delegate), with policy warnings shown in the list, search and pagination. Quick Approve / Reject.
- **Team reports** (`/team/`): `team_reports`, with filters for status, employee, number and dates.
- **Out of office** (`/out-of-office/`): the user's own delegations (add, end, delete); who delegated to me.
- **NetSuite integration** (`/integration/`, permission `expenses.view_integrationlog`):
  - tabs: All logs, Failed and queued (reports with `sync_status` failed/not_sent and approved);
  - filters for direction, success, activity, report and dates;
  - **Send** buttons (one, or all selected); a button to pull reference data now.
- **Approval rules** (`/approval-rules/`): the rule list plus the tester (see 4.4). Rules are edited in Setup.
- **Setup** (`/setup/<key>/`, `/setup/<key>/new/`, `/setup/<key>/<pk>/`, `/setup/<key>/<pk>/delete/`): see 5.4.
- **NetSuite connection** (`/setup/netsuite-connection/`, permission `tenants.change_netsuiteconnection`):
  - auth mode, and the fields per mode;
  - secret fields are write-only (show "saved", leave blank to keep);
  - behaviour options and RESTlet IDs;
  - **Test connection** (runs a SuiteQL `SELECT 1`-like query and shows the result or error);
  - **Create / replace the inbound key**: shown once, with copy instructions and the inbound URLs.
- **Account settings** (`/account/settings/`, admin only): name, logo upload/remove, time zone.
- **Switch role** (`/account/switch/`): a table of all accounts and roles, NetSuite-style, with the current one marked.
- **Django admin** (`/admin/`, superusers only): Tenants (with the first admin), plus everything else for support.

### 5.4 Generic Setup framework (`expenses/setup.py`)
- **A `Section(key, label, singular, icon, model, columns, form=..., search=(...), can_add, can_delete, read_only, family)`** registry, `SECTIONS`. Each section gets:
  - a list page with columns, search and pagination;
  - an add/edit form page (with an audit footer);
  - delete with confirmation.
- **Permissions:**
  - list needs `view_<model>`, add needs `add_<model>`, edit needs `change_<model>`, delete needs `delete_<model>`;
  - without `change` the form is read-only.
- **The sidebar** shows sections with any permission.
- **Sections:**

| key | Model | Notes |
|---|---|---|
| `approval-rules` | ApprovalRule | Conditions plus an inline step formset (sequence, type, person, level, group, min amount; JS shows the right fields per type) |
| `approval-groups` | ApprovalGroup | Members as a checklist; the "Finance group" checkbox (only one) |
| `category-limits` | CategoryLimit | Category, currency, max amount, **Block submission** checkbox ("Unticked: warning only"), departments/classes/locations as checklists ("None selected = all") |
| `expense-categories` | ExpenseCategory | Only `requires_receipt` and description editable (the rest comes from NetSuite); no add or delete |
| `custom-fields` | CustomField | See 5.5 |
| `delegations` | ApprovalDelegation | Everyone's out-of-office delegations (admin view) |
| `users` | Membership | See 5.6 |
| `roles` | TenantRole | See 5.7 |
| `employees` | Employee | From NetSuite; only `user` (portal login) and **Expense delegates** (a checklist of the account's users) are editable |
| `subsidiaries`, `departments`, `classes`, `locations`, `currencies`, `transaction-types`, `accounting-periods`, `exchange-rates` | reference models | Read-only lists ("NetSuite data" family); segments show a **Parent** column |

### 5.5 Custom fields setup
- **Form fields:**
  - Applies to (Header/Line), Label, Key (auto);
  - Type;
  - **NetSuite field**: a select filled from NetSuite's metadata catalog for `expenseReport` (body fields `custbody*` for header, sublist `expense` fields `custcol*` for line), each shown with label, ID and type; a free-text fallback;
  - for `ns_list`: the NetSuite list/record (from the field's metadata, or typed);
  - for `list`: an inline option editor (value, label, order, active);
  - required, default, help text, order, active, transaction types (checklist; empty = all).
- **Validation:**
  - the prefix must match the scope;
  - the type must be compatible with the NetSuite field type (e.g. checkbox ↔ boolean; ns_list ↔ select);
  - the default must be valid for the type;
  - the key must be unique.
- **Behaviour:**
  - Saving an `ns_list` field pulls its options from NetSuite (also refreshed nightly).
  - On the report form, header fields appear in the header and line fields as sublist columns, only for applicable transaction types.
  - Values are stored in `custom_values` (date ISO, number as string, checkbox bool, list as the option value).
  - In the NetSuite payload: `{ns_field: value}` (number as float, checkbox bool, date ISO, list/ns_list as `{"id": value}`).
  - The API exposes them as `custom_fields` on reports and lines, with validation.

### 5.6 Users setup (Membership)
- **Adding a user:**
  - by email, first name, last name, password (for new logins), account administrator flag, roles (checklist), active;
  - if a user with that email already exists (from another account), the same login is given access: name, email and password are **not** editable from here ("This login is shared with other accounts").
- **List columns:** Email, Name, Administrator, Roles, Active, Last used.
- The checklist label for users is "Full name (email)", or just the email when there is no name.
- You cannot remove your own admin flag, or grant roles holding permissions you lack.

### 5.7 Roles setup (NetSuite style)
- **Fields:** name, description.
- **Permissions:**
  - shown in tabs **Transactions / Lists / Setup**, each with a table: Record, View, Add, Change, Delete (and *Push to NetSuite* on expense reports = `expenses.sync_expensereport`);
  - tab labels show counts of selected permissions;
  - child records (Expense line → Expense report; Approval rule step → Approval rule; Custom field option → Custom field) don't have their own row; they **follow their parent's** checkboxes.
  - Groups (`PERMISSION_GROUPS`):
    - **Transactions:** Expense report, Out-of-office delegation;
    - **Lists:** Employee, Expense category, Subsidiary, Department, Class, Location, Currency, Transaction type, Accounting period, Exchange rate;
    - **Setup:** Approval rule, Approval group, Category limit, Custom field, User (membership), Role, NetSuite connection, Integration log, Sync log.
- **Restrictions tab:**
  - radio buttons for the 4 restriction options, each with a one-line explanation;
  - "Restrict by" checkboxes Department / Class / Location, required (at least one) for the two segment options.
  - If the restriction isn't posted, the current value is kept.

---

## 6. NetSuite integration

### 6.1 Authentication (`netsuite/auth.py`)
- **OAuth 2.0 client credentials (M2M):**
  - A JWT client assertion signed with the private key (`PS256` default, `ES256`, `RS256`) and header `kid` = the certificate ID.
  - Claims: `iss` = client ID, `scope` = `["restlets","rest_webservices"]`, `aud` = the token URL, `iat`, `exp` (+ 1 h).
  - POST to `https://<account>.suitetalk.api.netsuite.com/services/rest/auth/oauth2/v1/token` with `grant_type=client_credentials`, `client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer`, `client_assertion`.
  - The token is cached until shortly before expiry.
  - Account ID in URLs: lowercase, `_` → `-`.
- **TBA:** OAuth 1.0a HMAC-SHA256 with `realm` = the account ID (uppercase, `-`→`_`).
- **Mock:** no network.

### 6.2 Client (`netsuite/client.py`)
- **Methods:**
  - `suiteql(query, limit)`: POST `/services/rest/query/v1/suiteql` with header `Prefer: transient`, paginated;
  - `get_record`, `upsert_record(type, external_id, body, replace_sublists)`: PUT `/record/v1/<type>/eid:<external_id>?replace=expense`; returns the internal ID from the `Location` header;
  - `patch_record`;
  - `metadata(record_type)`: `/record/v1/metadata-catalog/<type>` with `Accept: application/schema+json`;
  - `call_restlet(script, deploy, payload)`: `/app/site/hosting/restlet.nl`.
- **Errors:** raise `NetSuiteError`, with the message extracted from `o:errorDetails`. Retry on 429 and 5xx with backoff.
- Every call is written to `IntegrationLog`, via the `activity(...)` context manager plus the low-level request hook.
- **Mock client:** returns deterministic demo data for every query, upserts (fake internal IDs, `tranId` "EXP<n>"), metadata (a few `custbody_…` / `custcol_…` fields) and list options. Include hierarchy: departments **Sales** with children **Sales East** and **Sales West**; locations **Jakarta Office** with child **Jakarta Warehouse**.

### 6.3 Pulling reference data (`netsuite/sync.py`, `pull_reference_data`)
- **Nightly (02:00), per account, via SuiteQL:**
  - `subsidiary` (with currency);
  - `department`, `classification`, `location` (with `parent`; parents are set after all rows are upserted);
  - `currency`, `expensecategory`;
  - the transaction type custom record;
  - `employee` (name, entityid, email, subsidiary, department, class, location, supervisor, isinactive);
  - `accountingperiod` (closed/locked flags);
  - `currencyrate`;
  - the options of every `ns_list` custom field.
- **Upsert by `ns_id`:** missing rows are marked inactive.
- After syncing, users are linked to employees by email.
- Command `sync_netsuite_reference [--account]`; also a button on the integration page and an API endpoint.

### 6.4 Pushing expense reports
- **Trigger:**
  - on approval (background job), if `sync_on_approve`;
  - retried every 15 minutes for `failed`/`not_sent`, up to `MAX_PUSH_ATTEMPTS` (5);
  - manual *Send*;
  - command `push_expense_reports`.
- **Payload (`expenseReport`):**
  - `entity` = employee, `tranDate`, `memo` = purpose;
  - `subsidiary`/`department`/`class`/`location` as `{"id": ns_id}`;
  - `supervisorApproval: true` (if configured);
  - `custbody_exp_txn_type` = the type;
  - `custbody_exp_is_settlement`;
  - for settlements: `custbody_exp_ca_ref` = the advance's internal ID, `custbody_exp_advance_amount`, `custbody_exp_amount_due`, `custbody_exp_return_date`;
  - the header custom fields;
  - `expense.items[]`: `expenseDate`, `category`, `currency`, `foreignAmount`, `exchangeRate`, `amount` (base), `memo`, `department`/`class`/`location` (= header), plus the line custom fields;
  - None/empty values dropped.
- **Upsert** by external ID `<prefix><uuid>` with sublist replace (idempotent).
- **On success:**
  - store `ns_internal_id`, read `tranId` into `ns_tran_id`, set `sync_status=sent`;
  - upload each receipt and the return proof through the RESTlet (base64 `contents`, `fileName` `ER-xxxxx_<lineid>_<name>`, `expenseReportId`; stores the returned file ID);
  - for settlements, patch the advance's `custbody_exp_settlement_ref`.
- **On failure:** `sync_status=failed` (unless a transaction already exists), store the error, write a SyncLog.
- **Field mapping table** (put this in the README):

| Portal | NetSuite |
|---|---|
| Employee | `entity` |
| Date | `tranDate` |
| Purpose | `memo` |
| Subsidiary / Department / Class / Location | `subsidiary` / `department` / `class` / `location` |
| Report UUID | external ID (`EXPPORTAL-<uuid>`) |
| Approval in portal | `supervisorApproval = true` (configurable) |
| Line date / category | `expense.items[].expenseDate` / `category` |
| Line currency / amount / rate | `currency` / `foreignAmount` / `exchangeRate`; `amount` = foreign × rate |
| Line memo and segments | `memo`, `department`, `class`, `location` |
| Receipt | A File Cabinet file attached to the transaction (RESTlet) |

### 6.5 Calls from NetSuite (inbound, `api/netsuite_inbound.py`)
- **Auth:**
  - header `Authorization: Api-Key <key>`; the key is looked up by hash and identifies the tenant;
  - throttle scope `netsuite` (300/min);
  - every call is logged (inbound IntegrationLog), including rejected ones.
- **`POST /api/v1/netsuite/expense-report-status/`:**
  - body: `{ns_internal_id, external_id, status: "paid"|"approved", paid_date, payment_reference, ns_status}`;
  - `apply_netsuite_status`:
    - approved → paid (requires `paid_date`; notifies "paid");
    - paid → approved (payment voided/deleted; clears the paid fields; notifies "payment_reversed");
    - only for approved/paid reports;
    - idempotent (returns `changed: false`);
  - 404 if not found, 409 for a wrong state.
- **`POST /api/v1/netsuite/expense-report-deleted/`:**
  - body: `{ns_internal_id, external_id, deleted_by}`;
  - `mark_deleted_in_netsuite`: `sync_status=deleted`, clears `ns_internal_id`/`ns_tran_id`, **rotates `external_id`** (a new UUID, so re-approval creates a new transaction), records who and when;
  - a paid report goes back to approved;
  - notifies "netsuite_deleted".
  - The approver (or Finance) then **rejects** it; the employee corrects and resubmits; on approval a new NetSuite transaction is created.
  - A report whose transaction was deleted can't be pushed until rejected and re-approved.
- **Finding reports:** by `ns_internal_id`, else by external ID (including past external IDs via the history table), within the tenant.

### 6.6 SuiteScript files (`netsuite_scripts/`, SuiteScript 2.1)
- `exp_portal_log_lib.js`: a shared library that writes `customrecord_exp_portal_log` records and does the HTTPS POST to the portal with `Authorization: Api-Key` from a script parameter (the key stored as an **API Secret**, `custscript_exp_portal_secret`) and the portal base URL as a parameter.
- `customscript_exp_portal_receipt_rl.js`: a RESTlet that receives `{expenseReportId, fileName, contents (base64), fileType}`, saves the file to a File Cabinet folder (parameter) and attaches it to the expense report; returns `{fileId}`.
- `customscript_exp_portal_payment_ue.js`: a User Event on **Vendor Payment / Bill Payment** (afterSubmit, create/edit/delete). For applied expense reports with a portal external ID, it calls the status endpoint (paid with date and payment number; on delete/void it sends approved).
- `customscript_exp_portal_er_ue.js`: a User Event on **Expense Report** (afterSubmit delete). For reports with a portal external ID, it calls the deletion endpoint.
- **`objects/` (SDF XML):**
  - `customrecord_exp_portal_log`: fields Date/Time, Direction, Activity, HTTP Method, Endpoint, Record Type, Record ID, Portal Record ID, Payload, Response Code, Response Body, Success, Error, Duration (ms);
  - `customrecord_exp_txn_type`: field `custrecord_exp_ett_kind`, with instances Reimbursement, Petty Cash, Cash Advance;
  - custom body fields on expense reports: `custbody_exp_txn_type`, `custbody_exp_is_settlement`, `custbody_exp_ca_ref`, `custbody_exp_settlement_ref`, `custbody_exp_advance_amount`, `custbody_exp_amount_due`, `custbody_exp_return_date`.
- The script IDs are configurable in `settings.NETSUITE["FIELDS"]`, `TXN_TYPE_RECORD` and `TXN_TYPE_KIND_FIELD`.

---

## 7. REST API (`/api/v1/`)
- **Auth:**
  - `POST auth/token/` (`username` = email, `password`) → `access` (15 min), `refresh` (14 days, rotated, blacklisted after use);
  - `POST auth/token/refresh/`, `POST auth/logout/` (blacklists the refresh token);
  - login throttle 10/min per IP;
  - the session auth also works (for the docs' "Try it out");
  - header **`X-Role: <tenant_id>:<role_key>`** selects the account and role.
- **Endpoints:**
  - `GET me/`: user; `roles` (key, account, role name, current); `employees` (each with subsidiary, currency, department, class, location); `can_enter_for` (employees the user may enter for); `is_finance`, `has_team`, `approval_count`.
  - `GET expense-categories/`, `currencies/`, `transaction-types/`, `custom-fields/` (key, label, scope, type, required, default, help, options, transaction types), `exchange-rates/?currency=&date=&employee=`.
  - `GET reports/`:
    - `scope=mine` (default; own and entered), `scope=team`, or `scope=approvals`;
    - filters: `status`, `employee`, `number`, `date_from`, `date_to`;
    - paginated.
  - `POST reports/`: create a draft, with `employee` (optional; must be enterable), header fields, `custom_fields` and optional `lines`.
  - `GET/PATCH/PUT/DELETE reports/{id}/`: a `lines` list on update replaces the lines (with `id` = update, without = create, missing = delete); only drafts by `acts_for` users; delete drafts only.
  - `POST reports/{id}/submit/`, `approve/`, `reject/` (`reason`), `sync/` (requires the sync permission; 502 on a NetSuite error), `create-settlement/`.
  - `GET/POST/PATCH/DELETE reports/{id}/lines/[{line_id}/]`.
  - `GET/POST/DELETE reports/{id}/lines/{line_id}/receipt/` (multipart `file`).
  - `GET/POST/DELETE delegations/`.
  - `GET integration/sync-logs/`, `integration/logs/`, `POST integration/refresh-reference-data/` (permission-gated).
  - `schema/`, `docs/` (Swagger), `redoc/`.
- **Every report includes:**
  - `reference`, `status`, totals, `entered_by`, `custom_fields`;
  - `policy` (`errors`, `warnings`), the approval chain;
  - `permissions`: `can_edit`, `can_submit`, `can_delete`, `can_approve`, `can_reject`, `can_sync`, `can_create_settlement`.
- **Errors:** invisible → 404; not allowed → 403; validation → 400 with field messages.
- **Idempotency** (`api/idempotency.py`), for POST/PUT/PATCH/DELETE on reports, lines, receipts and delegations, with the optional `Idempotency-Key` header:
  - a finished request is replayed with the original response and `Idempotent-Replayed: true`;
  - a request still running → 409;
  - the same key with a different body → 422;
  - 5xx and 429 are not stored;
  - keys are per user and expire after `IDEMPOTENCY_KEY_TTL_HOURS` (24).
- **Throttles:** anon 30/min, user 600/min. The OpenAPI schema must validate with no warnings.

---

## 8. Background jobs (django-q2)
- **`setup_schedules` command** (idempotent; also run by the `release` role). Each scheduled job is `@per_tenant`:
  - **Retry failed NetSuite pushes:** every 15 min;
  - **Refresh reference data from NetSuite:** daily 02:00;
  - **Purge old integration logs:** daily 03:30 (`INTEGRATION_LOG_RETENTION_DAYS`);
  - **Send approval reminders:** daily 07:00.
- One-off jobs (`push_report`, emails, custom field option pulls) are queued with `tenants.jobs.enqueue` so they run in the right account.
- `Q_CLUSTER`: ORM broker, `TASK_WORKERS` (2), `TASK_TIMEOUT` (300), retry longer than the timeout. In tests, tasks run synchronously.

---

## 9. Settings (environment variables)
- **Django:**
  - `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`;
  - `DJANGO_TIME_ZONE` (default UTC);
  - `DATABASE_URL` (or `DB_ENGINE=postgresql` + `DB_NAME`/`DB_USER`/`DB_PASSWORD`/`DB_HOST`/`DB_PORT`), `DB_CONN_MAX_AGE`.
- **Security:** `FIELD_ENCRYPTION_KEYS`; when DEBUG is off, `SECURE_*` (HSTS, SSL redirect, secure cookies, `SECURE_REFERRER_POLICY=same-origin`) so that `check --deploy` passes.
- **Storage and receipts:** `RECEIPT_STORAGE` (`filesystem` | `s3`) + `AWS_STORAGE_BUCKET_NAME`, `AWS_S3_REGION_NAME`, `AWS_S3_ENDPOINT_URL`, `AWS_LOCATION`; `MAX_RECEIPT_SIZE_MB`; `CLAMAV_HOST`, `CLAMAV_PORT`.
- **Email and links:** `EMAIL_*`, `DEFAULT_FROM_EMAIL`, `PORTAL_BASE_URL`.
- **NetSuite:** `NETSUITE_*` (environment-wide defaults; accounts override them on their connection), `NETSUITE_MAX_PUSH_ATTEMPTS`, `NETSUITE_TXN_TYPE_RECORD`, `NETSUITE_TXN_TYPE_KIND_FIELD`.
- **Policy and rates:** `APPROVAL_REMINDER_DAYS` (3), `EXPENSE_MAX_AGE_DAYS` (90), `EXPENSE_RATE_TOLERANCE` (0.05), `EXCHANGE_RATE_HISTORY_DAYS` (400).
- **API:** `API_THROTTLE_*`, `JWT_ACCESS_MINUTES`, `JWT_REFRESH_DAYS`, `IDEMPOTENCY_KEY_TTL_HOURS`.
- **Jobs and monitoring:** `TASK_WORKERS`, `TASK_TIMEOUT`, `SENTRY_DSN`.
- A `.env` file in the project root is read in development; it doesn't override variables that are already set.
- Logging: JSON-ish to the console. `/healthz` (DB check) for load balancers.

---

## 10. Demo data (`load_demo_data`)
- Creates **two accounts** (e.g. "Demo Indonesia" and "Demo Singapore"), both with a mock NetSuite connection, and pulls their mock reference data.
- **Users** (password `demo1234` for all):

| Login | Role in the demo |
|---|---|
| `admin@example.com` | Administrator in both accounts |
| `manager@example.com` | Employee in one account, Finance in the other |
| `finance@example.com` | Finance role (restriction None); expense delegate of the manager |
| `employee@`, `staff@`, `cfo@`, `sales.director@`, `eng.lead@`, `treasury@`, `country.manager@`, `engineer@example.com` | Supervisor hierarchy and approvers |
| `platform@example.com` | Superuser (system owner) |

- **Also creates:**
  - a Finance approval group;
  - example approval rules (e.g. a CFO step above an amount);
  - category limits (one blocking, one warning, one scoped to Sales);
  - custom fields (a header list and a line text);
  - sample reports in every status, a Cash Advance with a settlement, an out-of-office delegation.
- Safe to run again (it resets the demo data).

---

## 10a. Production hardening
- **Sign-in lockout** (`tenants/lockout.py`, model `LoginAttempt` with e-mail, IP, stage password/code/sso, success, locked_out): checked in the auth backend (web, admin, API) and the 2FA step; 5 failures per e-mail or 30 per IP within 15 minutes lock for 15 minutes; success (signal `user_logged_in`, API login) clears the e-mail's count; client IP from `X-Forwarded-For` with `NUM_PROXIES`; admin list with an *unlock* action; daily purge after 90 days.
- **Content Security Policy** (`config/csp.py`): `script-src 'self' 'nonce-…'`, `style-src 'self' 'unsafe-inline'`, `img-src 'self' data: blob:`, `object-src 'none'`, `frame-ancestors 'none'`, `form-action 'self'` (+ the SSO provider's origin while redirecting), `report-uri /csp-report/`; context variable `csp_nonce`; no inline event handlers (global `data-confirm`, `data-autosubmit`, `data-href`, `data-select-all` handlers in the base layout); Swagger UI through `SpectacularSwaggerSplitView`; `CSP_REPORT_ONLY`.
- **Single sign-on** (`tenants/sso.py`, model `SsoConfig` per account: enabled, provider, issuer, client ID, encrypted secret, e-mail domains, enforce, create logins): OIDC discovery (cached), authorization code + PKCE + state + nonce, ID token verified with the provider's JWKS (issuer, audience, expiry, nonce), e-mail from `email`/`preferred_username`/`upn`, refuse `email_verified=false`; login found by e-mail with membership, or created for an active employee (plan limit); session `sso_tenant` skips the 2FA requirement; *require SSO* redirects non-admins to the SSO start page and refuses their API tokens; Setup page with the redirect URI and provider instructions.
- **Bounces** (`tenants/mail.py`, model `EmailSuppression`): webhook `/webhooks/email/<postmark|sendgrid|mailgun|ses>/<EMAIL_WEBHOOK_TOKEN>/` (hard bounces and complaints only; SNS subscription confirmed for amazonaws.com URLs only); `EMAIL_BACKEND = SuppressingBackend` wrapping `EMAIL_DELIVERY_BACKEND`; shown as a banner to the person, "(bounces)" in Users, "not notified" on the approval chain, and a clearable list on Account settings.
- **Monitoring** (`tenants/monitoring.py`, model `Heartbeat`): `/healthz/deep/` (token `HEALTHZ_TOKEN`) with checks database, worker heartbeat, queue size, failed jobs in the last hour, reports failed to post; job *Check operations* every 10 minutes writes the heartbeat and e-mails `OPS_ALERT_EMAILS` (default superusers) once an hour per open problem and once when resolved; admin *System status* page.
- **Export and deletion** (`tenants/lifecycle.py`, model `AccountExport`): zip with a CSV per account-owned model (encrypted fields left out), `users.csv`, receipts and return proofs, README; built in the background, downloadable by account admins for `EXPORT_KEEP_DAYS`; admin action for the owner. Permanent deletion only for inactive accounts, with a typed confirmation: clears the self-reference, deletes rows in dependency order (retrying on `ProtectedError`), then their audit history, logins of no other account, and the files after commit.
- **Languages** (`tenants/i18n.py`, `locale/id`): `LANGUAGES = en, id`; `UserSettings.language` and `Tenant.language`; middleware person → account → browser; `set_language` view (also before sign-in); e-mails rendered under `translation.override(language_for(recipient))`; employee/approver templates, e-mails, policy and view messages, status labels and the sidebar translated; local number/date formats with `|unlocalize` for values read by scripts; a test fails on untranslated or fuzzy entries.

## 10b. Spending features
- `expenses/analytics.py`: spending = lines of reports in Pending Approval/Approved/Paid, excluding a Cash Advance whose settlement is submitted; amount × rate in the subsidiary currency; `period_bounds(month|quarter|year, day)`.
- `Budget` (TenantOwned, history): name, active, year, period, amount, currency, optional subsidiary/department/class/location (including descendants) and category, blocking. `budgets.Budgets` loads them once per policy batch and caches usage per (budget, period start); `problems` adds an error (blocking, draft) or a warning; `overview(year)` for the dashboard.
- `ApprovalRule.custom_conditions` / `CategoryLimit.custom_conditions` (JSON {key: [values]}): list option value, "yes"/"no", or text (case-insensitive); limits count them in specificity; rule shadowing respects them; Setup forms add `cond__<key>` fields; the rule tester accepts values.
- `CorporateCard` (employee, name, last4 unique per account), `CardTransaction` (card, employee, date, merchant, amount, currency, reference unique when set, line OneToOne SET_NULL, excluded, imported by): CSV import with header detection (English/Indonesian names), delimiter sniffing, `1,234.50`/`1.234,50`, date formats; `add_to_report` creates lines with `_pending_card`; `ExpenseLine.paid_by_company` set in `save`, amount/date/currency forced from the card; `ExpenseReport.company_paid_total`, `reimbursable_total` (= `amount_due` for non-settlements); payload `isNonReimbursable`. Pages: Setup sections (with an *Import statement* action), Expense → Card transactions (menu badge); API list + add-to-report.
- `RecurringReport` (employee, created by, type, purpose, lines JSON, custom values, day 1–28, next date, active, last report): `from_report`, `create_draft` (rates of the day), `run_due` (daily per account, e-mail `recurring_created`); pages list/edit and *Repeat monthly* on the report.
- Dashboard view with filters (year, currency, breakdown), stat tiles, month columns, horizontal bars, budget table; CSS-only charts with table views.
- Mobile SSO: `MOBILE_SSO_REDIRECTS`; `/accounts/sso/` accepts `app_redirect` + `code_challenge`; the callback stores a one-time code (cache, 2 minutes) and redirects to the app; `POST /api/v1/auth/sso/token/` checks the PKCE verifier and returns tokens with claim `sso_tenant`, which `activate_for` accepts for accounts that require SSO.

## 11. Quality requirements
- **Tests** (Django `TestCase`, ~460), covering:
  - tenant isolation: no data crosses accounts; a pending queryset without a tenant raises;
  - the login, role switching and permission backend, and the grant rules;
  - each restriction option and the segment hierarchy;
  - expense delegates;
  - the policy checks and category limit selection;
  - approval rules and default routing, out-of-office delegation, reminders;
  - Cash Advance and settlement;
  - receipts (conversion, metadata stripped, size and type);
  - the NetSuite payload, push and retry, pull (mock), inbound status and deletion;
  - the API (every endpoint, permissions, idempotency);
  - the Setup pages and custom fields;
  - query-count tests for the list pages (no N+1).
- Test helpers in `tenants/testing.py`: `TenantTestCase`, `grant`, `grant_permissions`, `restrict(user, restriction, *segments)`, `switch(client, tenant, role)`, `with_netsuite(**settings)`.
- **CI jobs:**
  1. `pip install --require-hashes -r requirements.txt`;
  2. `makemigrations --check --dry-run`;
  3. `test --parallel 2` on PostgreSQL;
  4. `check --deploy --fail-level WARNING` with production-like environment variables;
  5. `spectacular --validate --fail-on-warn`;
  6. lock check: copy `requirements.txt` to a temp file and `pip-compile` from it, so the committed pins are kept; fail if the result differs;
  7. `npm ci && npm run build:css`, fail if `static/css/app.css` changed;
  8. Docker build.
- **README** documenting:
  - every feature;
  - the quick start (mock mode);
  - **NetSuite sign-in step by step**: enable features; an integration record with only Client Credentials (no Redirect URI); a role and integration user; `openssl` key pair and uploading `public.pem` under *OAuth 2.0 Client Credentials (M2M) Setup*; entering the IDs in Setup → NetSuite connection; Test connection; the first sync;
  - deploying the SuiteScripts and SDF objects, the inbound key as an API Secret, and a tunnel for local testing;
  - the field-mapping table, the API, styling, performance, CI and deployment.

---

## 12. Build order (suggested)
1. Project skeleton, settings, Docker, CI, Tailwind pipeline and base layout.
2. The tenants app: models, scoping, context, middleware, email login backend, role switcher, Django admin (superuser only), `create_account`.
3. Reference models and the NetSuite client (with mock), auth and pull sync.
4. Reports and lines, the report form with sublist, receipts, exchange rates.
5. Policy checks and category limits.
6. Approval (default routing, rules, groups, Finance group, out of office, reminders), notifications, audit trail.
7. Push to NetSuite, the integration logs, inbound status and deletion endpoints, SuiteScripts and SDF objects.
8. Transaction types, Cash Advance and settlement.
9. The generic Setup framework and all sections; roles with permission tabs and restrictions; users; account settings; the NetSuite connection page.
10. Custom fields; expense delegates; search.
11. The REST API with idempotency and OpenAPI.
12. Demo data, tests and README.

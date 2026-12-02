# ClaimBucket: feature summary

**Repository:** `rie-hilmi/netsuite-expense-portal`, branch **`main`**. Everything below is on `main`; CI passes; 370 automated tests.

**Stack:** Django 5.2 LTS, Django REST Framework (JWT), django-q2 background jobs, Tailwind CSS v4, PostgreSQL (SQLite locally), Docker.

A web app (plus an API for a future mobile app) where employees enter **Expense Reports without a NetSuite licence**. Approvers approve in the portal. Approved reports are posted to NetSuite as native `expenseReport` transactions, and NetSuite reports payment status back. One installation serves many client companies ("accounts").

---

## 1. Accounts, logins and roles
- **Accounts (multi-tenant):** each client company is an *account* with its own users, roles, NetSuite connection, data and settings.
  - Separation is enforced in the data layer: with no account active, data can't be read at all.
- **Managing accounts:** only the **system owner** (Django superuser) creates, changes and deactivates accounts, in the **Django admin** at `/admin/`. There's no account page in the portal.
  - The Django admin, and its menu link, are available to superusers only.
  - Accounts can be deactivated, not deleted.
- **Login by email, NetSuite-style:**
  - one login per email address, which can belong to several accounts and roles;
  - after login you pick an **account + role** (default: the last one used) and can switch at any time.
- **Roles per account** (Setup → Roles):
  - **Permissions** in **Transactions / Lists / Setup** tabs (view, add, change, delete, plus *push to NetSuite*). Expense lines, approval rule steps and custom field options follow their parent record.
  - **Restrictions** tab: which of **other people's** reports the role sees:

    | Option | Sees |
    |---|---|
    | None | every report in the account |
    | Own and unassigned | own department/class/location, plus reports where it's empty |
    | Own and segment's subordinates | own segment and every segment below it |
    | Own and employee's subordinates | everyone below the user in the supervisor hierarchy |

    For the segment options, *restrict by* Department, Class and/or Location.
  - **Permissions follow the active role only.** No one can grant permissions they don't hold themselves.
- **Account administrator:** can do everything in their own account.
- **Users** (Setup → Users): added by email. If the email already has a login from another account, that same login gets access. A shared login's name, email and password can't be changed by one account.
- **Visibility:** you always see your own reports, reports you entered as an expense delegate, and reports you're asked to approve or have approved. Beyond that, the role's restriction applies. Members with no role follow the supervisor hierarchy.

## 2. Entering expense reports
- **One login, several subsidiaries:** a person with employee records in several subsidiaries picks which one to work in.
- **Segments from the employee record:** the header's subsidiary, department, class and location come from the employee record and can't be changed; lines inherit them.
- **NetSuite-style sublist** for lines, with *Add*, *Copy previous* and *Remove*.
- **Receipts** from phone or desktop: HEIC/WebP converted to JPEG, resized, location and other metadata removed, optional ClamAV virus scan.
- **Exchange rates from NetSuite:** filled in by currency and date; can be overridden.
- **Transaction types:** Reimbursement (default), Petty Cash and Cash Advance, from a NetSuite custom record.
- **Cash Advance Settlement:**
  - starts as a copy of a paid advance; only the actual amounts (zero allowed) and receipts can change;
  - the difference is paid out or returned; the approver is warned if a return has no payment date or proof.
- **Expense delegates (entering on behalf):** set in Setup → Employees → *Expense delegates*.
  - A delegate gets one **New report** button, with an *Employee* choice listing themselves and everyone they enter for. *My reports* gets an *Employee* filter.
  - The report stays the employee's (segments, approval chain, reimbursement) and records **Entered by**.
  - Delegates receive the status emails and never approve what they entered.
- **Custom fields per account** (Setup → Custom fields):
  - header fields or sublist columns;
  - types: text, number, date, checkbox, a typed list, or a **list from NetSuite**;
  - settings: required, default, help text, order, and which transaction types they apply to;
  - each maps to a `custbody_…`/`custcol_…` field, chosen from a list read from NetSuite, with type checks.
- **Document numbering** (Setup → Document numbering): like NetSuite's Auto-Generated Numbers, exactly **one row per document type**: **Cash Advance**, **Petty Cash**, **Reimbursement** and **Settlement** (a settlement has its own numbering, not the Cash Advance's). Rows are created with the account and cannot be added or deleted, only edited.
  - **Settings:** *Use this numbering* (off for a new account), Prefix, Suffix and Minimum digits (zero padding, e.g. 4 → `0001`).
  - **Parameters** in the prefix or suffix:
    - `{subsidiary}` `{department}` `{class}` `{location}`: the record's *Document number prefix* (the report's segments, which follow the employee);
    - `{yyyy}` `{yy}` `{mm}` `{dd}`: the report date.
  - **Checked when you leave the field:** an unknown parameter shows "{dddd} is invalid. Valid parameters are: {subsidiary}, {department}, {class}, {location}, {yyyy}, {yy}, {mm}, {dd}."; a stray brace is also rejected. The same check runs on save.
  - The page shows a live **example** number and **when numbering restarts**; the list shows both per type.
  - **The parameters used decide when numbering restarts at 1:**

    | Parameter used | Restarts |
    |---|---|
    | `{yyyy}` or `{yy}` | every year |
    | `{mm}` | every month |
    | `{dd}` | every day |
    | `{subsidiary}` `{department}` `{class}` `{location}` | a separate sequence per prefix value |
    | none | never |

    Example: `RB/{subsidiary}/{yy}{mm}/` with 4 digits gives `RB/PC/2611/0001`, then `RB/PC/2612/0001` in December.
  - **Numbers never repeat:** types with the same prefix and suffix share one sequence, and a number already in use is skipped (e.g. `{mm}` without a year).
  - **When a report gets its number:** on its first save, like NetSuite (*To Be Generated* until then). A draft never submitted is renumbered if its type or date calls for another prefix; once submitted, the number never changes.
  - **Types not in use**, and reports created before a type was put in use, keep the portal reference `ER-00012`.
  - The document number is the report's reference everywhere: lists, e-mails, receipt file names, search and the API.
  - **Document number prefix** on subsidiaries, departments, classes and locations (Setup → NetSuite data → open the record; the other NetSuite fields stay read-only):
    - subsidiaries and locations take NetSuite's **Transaction Prefix** (`tranprefix`) at every refresh; an override in the portal is kept, and entering NetSuite's value again follows NetSuite again;
    - departments and classes have no such field in NetSuite: the prefix is set in the portal;
    - a record without a prefix adds nothing to the number.
  - **Optional:** *Send the document number to NetSuite* (on the NetSuite connection, off by default) posts it as the Transaction Number (`tranId`). NetSuite must have *Allow Override* on Expense Report auto-numbering.
- **Mileage and per diem:** rates per km or per day (Setup → Mileage and per diem); choose the rate and enter the quantity on a line: category, currency and amount follow, no receipt needed, no category limit; NetSuite gets quantity and rate.
- **Search** by transaction number (document number, portal `ER-…` or NetSuite number) and date range, on all lists and in the API.

- **Saved searches** (Searches → Saved searches), like NetSuite's:
  - search type *Expense report* or *Expense report line*;
  - criteria rows (all must match) with conditions per field type, relative dates, *any of, including children* for segments, *none of* matching empty values;
  - result columns with custom labels and summary types (group / count / sum / min / max / average, with a total row), and sorting;
  - audience: only me, selected roles or everyone, plus *Show in the menu*;
  - results never exceed what the person running it may see; CSV export; *Save as*; API.
  - Ready-made in every account: *Pending approval by approver*, *Spending by department this month*, *Failed NetSuite postings*, **Cash Advance Aging** (days since payment, buckets 0–30 / 31–60 / 61–90 / over 90).

## 3. Checks before submitting (expense policy)
- **Cash advance policy** (Setup → Cash advance policy): maximum open advances and maximum outstanding amount per employee (per currency), a settle-within deadline (no new advance while one is overdue), block or warn, and settlement reminders at chosen days (the last one copies the supervisor). Approvers see the same facts as warnings.
- **Errors (block submitting):**
  - missing receipt where the category requires one;
  - expense or report date in the future, or older than the allowed age;
  - report date in a closed or locked NetSuite period;
  - missing required custom fields;
  - lines over a *blocking* category limit.
- **Warnings (shown to the approver):**
  - over a *warning-only* category limit;
  - exchange rate far from NetSuite's;
  - possible duplicate claims.
- **Category limits:** per category and currency, optionally narrowed to departments, classes and locations (picked from tree checklists, children indented under their parent). The most specific limit wins; on a tie, the lower one.

## 4. Approval
- **Statuses:** Draft → Pending Approval → Approved → Paid.
- **Configurable approval rules** (Setup → Approval rules):
  - the first matching rule wins (by subsidiary, department, class, location, transaction type, settlement, and amount range);
  - steps: a specific person, the supervisor (level N), an approval group (any one member), or the Finance group;
  - amount thresholds per step;
  - a tester shows who would approve a given case;
  - reports already in progress keep their chain.
- **Default** when no rule matches: the supervisor (escalating up the chain), then the **Finance approval group**. There is no "approve anything" override.
- **Out-of-office delegation** of approvals, reminders after N days, and a fallback when an approver is unavailable. Nobody approves their own report, and an expense delegate never approves what they entered.
- **Approve from the e-mail:** personal, signed Approve / Reject buttons in approval e-mails (confirmation page, no login; valid 7 days and only while the report is still at that step).
- **Bulk approval:** tick reports on Approvals → Approve selected / Reject selected (one reason); API `bulk-approve` / `bulk-reject`.
- **Communication:** comments on every report, e-mailed to everyone involved (employee, delegate, approvers, earlier commenters); API.
- **Never stuck:** when that leaves a step with nobody (e.g. the only Finance member entered the report), it goes up the employee's supervisor chain, then to the account administrators.

## 4b. Security, onboarding and plans
- **Two-factor authentication:** authenticator app (QR code) with 10 recovery codes; asked at every sign-in (web and API `otp`).
- **Account security settings:** require 2FA, minimum password length, complexity, inactivity timeout. The strictest rules apply to people in several accounts.
- **Security & language page** (user menu): change password, manage 2FA, choose the language. **Forgot your password?** sends a single-use link.
- **Getting started** (administrators): steps detected from the data, a banner and a menu counter until done, and **Invite everyone without a login** (e-mail with a set-password link).
- **Plans and usage** (system owner, Django admin):
  - plans (price, included users, extra-user price, user limit), each account's plan and trial;
  - monthly usage (active users, reports…) with the estimated bill and CSV export;
  - a daily *Record usage* job; user limit enforced; account admins see their plan read-only.

## 4c. Production hardening
- **Sign-in lockout:** 5 failures per e-mail or 30 per IP in 15 minutes block sign-in for 15 minutes (web, admin, API, 2FA codes); every attempt logged in the Django admin with *unlock*.
- **Single sign-on** per account (Setup → Account settings → Single sign-on): Microsoft Entra ID, Google Workspace, Okta or any OpenID Connect provider; matched by e-mail domain; logins created for active employees; optional *require single sign-on* (administrators keep their password).
- **Content Security Policy:** only the app's own scripts run (per-request nonce); no inline handlers; violations logged.
- **Monitoring:** `/healthz/deep/` for an uptime monitor (database, worker heartbeat, queue, failed jobs, NetSuite posting); e-mail alerts to the system owner every hour while a problem lasts, and when resolved; *System status* in the admin.
- **E-mail bounces:** provider webhooks (Postmark, SendGrid, Mailgun, Amazon SES) build a suppression list; nobody is e-mailed at a bouncing address; the person, the Users list, the approval chain and Account settings show it; administrators clear an address once fixed.
- **Leaving:** *Export all data* (zip with CSV per record type, users and every receipt; 7 days to download); the system owner can delete an inactive account permanently (typed confirmation).
- **Languages:** English and Bahasa Indonesia per person (Security & language) or per account (default language); employee and approver pages, e-mails and policy messages translated; dates and amounts in the language's format.

## 4d. Spending
- **Dashboard** (Expense → Dashboard): the reports the person may see, per year and currency: spent, number of reports, waiting for approval, average approval time; spending by month; breakdown by category, department, class, location, employee or a header custom list field; top spenders; budget against actual. Bar charts with table views; works on phones.
- **Budgets** (Setup → Budgets): amount per month, quarter or year for subsidiary/department/class/location (with children) and category; reports that would exceed it get a warning or cannot be submitted.
- **Corporate cards** (Setup → Corporate cards, Card transactions → Import statement): CSV statements, charges routed to the card holder by the last 4 digits, duplicates skipped, refunds excluded; employees add charges to reports (Expense → Card transactions); card lines are fixed, not reimbursed, and sent to NetSuite as Non-reimbursable. API endpoints too.
- **Recurring reports:** *Repeat monthly* on a report; a draft is created on the chosen day each month and the employee is e-mailed.
- **Custom fields in rules and limits:** approval rules and category limits can require header custom field values (e.g. route by project or cost center); the rule tester takes them too.
- **Audit and deleted records:** full history (who, when, from Web/API/job, old → new) for reports, setup records, roles, users, SSO, account settings and the NetSuite connection (no secrets); **Setup → Deleted records** lists every deleted record with filters, CSV and the values it had; permission *Deleted records: View* for auditors; retention documented.
- **Comments with @ tags and replies:** type @ to tag anyone who can open the report (they get their own e-mail and follow the conversation); *Reply* answers a comment, shown under it. Also in the API.
- **Single sign-on in the mobile app:** system browser → company provider → one-time code → `POST /api/v1/auth/sso/token/`; accepted by accounts that require SSO.

## 5. NetSuite integration
- **NetSuite connection per account** (Setup → NetSuite connection):
  - sign-in: OAuth 2.0 machine-to-machine (recommended), TBA, or Demo (simulated); a private key that cannot be read is refused when saving;
  - secrets encrypted with `FIELD_ENCRYPTION_KEYS`;
  - a *Test connection* button;
  - *Send the document number to NetSuite* (as `tranId`), off by default.
- **Pulled nightly:** employees, categories, currencies, subsidiaries, departments, classes and locations (with their parents; subsidiaries and locations also with NetSuite's Transaction Prefix), transaction types, accounting periods, exchange rates, and the options of custom-field lists.
- **Pushed on approval:** the expense report is created or updated by external ID, with receipts uploaded through a RESTlet. Failures are retried. With the option on, the document number is sent as `tranId`.
- **From NetSuite:** Paid status (and its reversal) and deleted transactions. On deletion, the approver rejects the report, the employee fixes it, and re-approval creates a new transaction. Each account has its own inbound key, which also identifies the account.
- **Integration logs on both sides:** every call in either direction is logged (portal and a NetSuite custom record), with a failed-and-queued view and *Send* (Setup → NetSuite integration).

## 6. Interface
- Light theme in the style of the Algolia docs, with self-hosted Inter and Sora fonts.
- **Header (NetSuite-style):**
  - the app logo, then the account's **logo and name** (tagged *Demo* or *SB*);
  - your name at the top right; hovering shows **Log out**, **View my roles**, the roles in this account and **Switch to another account**.
- **Left menu:**
  - **Expense:** My reports, Approvals, Team reports, Out of office;
  - **Setup:** each item shown only with a permission on it;
  - collapses to icons (remembered); slides in on phones.
- **Setup pages in the portal:** approval rules and groups, category limits, expense categories, document numbering, custom fields, delegations, users, roles, employees, NetSuite data (read-only except the document number prefix; subsidiaries, departments, classes and locations listed as an indented tree), NetSuite connection, account settings (name, logo, time zone).
- **Checklist pickers** for fields that take several records (category limit segments, custom field transaction types, approval group members, expense delegates, user roles): a filter box, an "*n* selected" count and two columns. Department, class and location checklists are shown as a tree in one column, each child under its parent; their dropdowns (approval rules) are indented the same way.
- **Time zone per account** for pages, dates and jobs.
- **Audit trail:** each record shows who changed it and when.

## 7. API (for the mobile app)
- JWT login by email. An `X-Role` header chooses the account and role.
- `/me/` returns the user's roles, employee records and `can_enter_for`.
- Reports and lines with `custom_fields`; `GET /custom-fields/`. Reports include `document_number` (read-only) and `reference`.
- Search filters; idempotency keys for safe retries.
- Docs at `/api/v1/docs/`.

## 8. Operations
- Docker (web, worker and release roles); background jobs and schedules run per account.
- Demo data: 24 employees and about 850 sample reports covering every state and scenario (marked [Demo]; `load_demo_data --samples 0` skips them).
- Commands: `create_account`, `sync_netsuite_reference --account`, `push_expense_reports`, `load_demo_data`.
- CI (GitHub Actions):
  - tests on PostgreSQL;
  - production settings check;
  - dependency lock check (keeps committed pins);
  - compiled CSS check;
  - Docker build.
- Dependabot proposes upgrades.

---

## Key decisions
| Topic | Decision |
|---|---|
| Framework | Stay on **Django** (compared with Node.js on performance, security and cost) |
| Hosting | e.g. Render (managed Postgres, worker, cron); IP allow-lists discussed |
| Single sign-on | Later: a hub shipped with the product, **Keycloak** recommended (Zitadel has an AGPL licence; Supabase Auth's OAuth server is still in beta). Clients may connect their own login provider. |
| Visibility vs approval | Approval comes only from rules and groups; visibility comes from the role's restriction |
| Naming | "Account" (as in NetSuite's account/role switcher) for each client company |
| Accounts | Managed by the system owner in the Django admin only |
| Document numbers | Given on the first save like NetSuite; fixed once submitted; restarts follow the parameters used; never repeated |

## Running it
```bash
python manage.py migrate
python manage.py load_demo_data      # two demo accounts, simulated NetSuite
python manage.py runserver
```
Every demo password is `demo1234`.

| Login | What it shows |
|---|---|
| `admin@example.com` | administrator of both demo accounts |
| `andi@`, `putri@`, `bayu@`, `citra@`, `fajar@`, `gita@`, `hendra@`, `indah@`, `joko@`, `rudi@`, `kartika@`, `lukman@`, `maya@`, `nanda@example.com` | more employees (see `docs/test-script.md` 1.8) |
| `manager@example.com` | employee in one account, Finance in the other |
| `finance@example.com` | Finance role (restriction None); expense delegate of Alex Manager |
| `employee@`, `staff@`, `cfo@`, `sales.director@`, `eng.lead@`, `treasury@`, `country.manager@`, `engineer@example.com` | demo hierarchy and approvers |
| `platform@example.com` | system owner (superuser): Django admin at `/admin/` |

After every `git pull`, run `python manage.py migrate`. In production, set `FIELD_ENCRYPTION_KEYS`.

## Connecting a real NetSuite account
Step by step in the README, section *NetSuite sign-in step by step*:
1. Enable REST Web Services, SuiteScript and OAuth 2.0.
2. Create an integration record with Client Credentials (M2M) only; no Redirect URI is needed.
3. Create a role and an integration user.
4. Generate a key pair with `openssl`, and upload `public.pem` under *OAuth 2.0 Client Credentials (M2M) Setup*.
5. In the portal, open **Setup → NetSuite connection**: enter the account ID, client ID and certificate ID, paste the private key, then **Test connection**.
6. Run `python manage.py sync_netsuite_reference --account <slug>`.

To receive payment status and deletions from NetSuite: create the inbound key on the connection page, store it as the API Secret in NetSuite, and deploy the User Event scripts in `netsuite_scripts/`. When testing locally, use a tunnel (e.g. cloudflared or ngrok).

## Open items
- Single sign-on hub (Keycloak) and an app launcher for the planned **inventory app**.
- Check against a real NetSuite account:
  - the metadata-catalog field picker;
  - custom-list options;
  - segment parent fields;
  - payment status codes;
  - the receipt RESTlet.
- Possible next steps:
  - custom fields as conditions in approval rules and limits;
  - employees setting their own expense delegates.

---

# For an AI session continuing development

Read this section first. It tells you how to work in this codebase without breaking what's already there.

## Getting started
```bash
git clone https://github.com/rie-hilmi/netsuite-expense-portal.git && cd netsuite-expense-portal
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements.txt
python manage.py migrate && python manage.py load_demo_data
python manage.py test --parallel 2          # all ~370 tests must pass
python manage.py runserver                   # http://localhost:8000, admin@example.com / demo1234
```
- Work on `main` unless the user asks for a branch. Commit and push only when the user asks.
- Commit messages: a short imperative summary line, then the trailers the session gives you. Never put a model name in commits or code.
- `db.sqlite3`, `media/`, `netsuite_expense.bundle` and `netsuite_expense.zip` in the working folder are local only (not in git). Don't commit them.

## CI checks you must pass before pushing (`.github/workflows/ci.yml`)
1. `python manage.py makemigrations --check --dry-run`: every model change needs a migration. Data migrations must use `apps.get_model` and the `all_tenants` manager (or a plain `objects`, because historical models aren't scoped).
2. `python manage.py test --parallel 2` on PostgreSQL. Don't rely on SQLite-only behaviour.
3. `python manage.py check --deploy --fail-level WARNING` with production-like environment variables.
4. `python manage.py spectacular --validate --fail-on-warn`: every API view needs a serializer or `@extend_schema`. A warning fails CI.
5. **Lock file:** `requirements.txt` must match `requirements.in`. After changing `requirements.in`, run `pip-compile --generate-hashes --allow-unsafe --output-file=requirements.txt requirements.in`.
6. **CSS:** `npm ci && npm run build:css` must produce exactly the committed `static/css/app.css`. After changing any template classes or `assets/app.css`, rebuild and commit the CSS.
   - Tailwind only generates classes it can find literally in templates. Classes built from string pieces or filters (e.g. `sm:col-span-2,`) aren't generated. Write full class names.
7. Docker build.

## Architecture map
| Path | What it holds |
|---|---|
| `config/settings.py` | All settings from environment variables (`.env` is read in development); the `NETSUITE` dict holds product-wide defaults |
| `tenants/` | Accounts, memberships, roles, the NetSuite connection, the login backend, middleware, scoping, jobs, account settings and the role switcher |
| `tenants/context.py` | `_current` (active tenant) and `_role` context variables; `activate`, `tenant_context(tenant, user, role)`, `no_tenant()`; `NoActiveTenant` |
| `tenants/scoping.py` | `TenantOwned`, `TenantScoped` (`TENANT_PATH`), `TenantManager`/`TenantQuerySet` (pending querysets), `all_tenants` |
| `tenants/backends.py` | `EmailBackend`: email login and permissions from the active role (`admin`, `employee` or a role id; `*` means all roles) |
| `tenants/middleware.py` | Activates tenant and role per request from the session (`tenant_role` = `tenant_id:role_key`) |
| `tenants/jobs.py` | `enqueue` → `run_in_tenant`; `@per_tenant` for scheduled jobs |
| `tenants/admin.py` | Django admin for superusers only (`superuser_only`); `TenantAdmin` creates the first admin; no delete |
| `tenants/testing.py` | Test helpers: `TenantTestCase`, `grant`, `grant_permissions`, `restrict(user, restriction, *segments)`, `switch(client, tenant, role)`, `with_netsuite(...)` |
| `expenses/models.py` | Reference data (`Segment` base with `parent` for Department/NsClass/Location), Employee, ExpenseReport/Line, approval, limits, custom fields, logs |
| `expenses/services.py` | **The workflow, shared by web and API:** submit/approve/reject, `can_*`, `visible_reports`, `team_reports`, `reports_awaiting`, `acts_for`, `enterable_employees`, settlements, NetSuite status |
| `expenses/visibility.py` | Role restrictions → `others_filter(user)` (Q, or None meaning everything) and `sees_all` |
| `expenses/routing.py` | Approval rules: `match_rule`, `build_chain`, `approvers_for`, `preview` (rule tester) |
| `expenses/policy.py` | Pre-submit checks (`check`, `check_many`), category limits with specificity |
| `expenses/searches.py` + `search_views.py` | Saved searches: field registry per search type (`fields_for`), criteria (`_condition`), `run` (detail in the database, summaries in Python), CSV, audience (`available`, `can_change`), `READY_MADE` definitions |
| `expenses/advances.py` | Cash advance policy: open advances per employee (`open_advances`), the checks used by `policy.py` (`problems`), settlement reminders |
| `expenses/email_actions.py` + `approval_views.py` | Signed Approve / Reject links in approval e-mails (`links`, `resolve`; token bound to user, report and step) and bulk approval (`services.decide_many`) |
| `tenants/security.py` + `auth_views.py` | TOTP two-factor (`verify`, recovery codes), account password rules (`check_password`: strictest of the person's accounts), login code step, Security page, set/forgot password; `AccountSecurityMiddleware` enforces required 2FA and the inactivity timeout |
| `expenses/onboarding.py` | Getting started steps (detected from data), invitations (`invite_employees`, set-password links) |
| `tenants/usage.py` | Plans and usage: monthly figures (`compute`, `record`), estimated bill, user limit (`user_limit_problem`); admin views in `tenants/admin.py` |
| `expenses/numbering.py` | Document numbering: parameter validation, rendering, restart keys, `assign(report)` (called from `ExpenseReport.save`), `next_number` with a locked `DocumentNumberSequence` |
| `expenses/custom_fields.py` | Custom field definitions → form fields, validation and NetSuite payload values |
| `expenses/setup.py` + `setup_views.py` | **The generic Setup framework:** a `Section(...)` registry in `SECTIONS` (list columns, form, permissions, search, family) plus forms (`RoleForm` with `PERMISSION_GROUPS`, `CustomFieldForm`, `MemberForm`, `ConnectionForm`…) |
| `expenses/views.py`, `forms.py`, `templates/expenses/` | Report pages (list, form with sublist, detail, approvals, team, integration, out of office) |
| `templates/base.html` | Layout: top bar, account logo/name, user hover menu, collapsible sidebar, checklist filter JS |
| `api/` | DRF API: `views.py`, `serializers.py`, `authentication.py` (JWT + `X-Role`), `idempotency.py`, `netsuite_inbound.py` (calls from NetSuite) |
| `netsuite/` | `auth.py` (OAuth 2.0 M2M/TBA), `client.py` (REST, SuiteQL, metadata, **mock data**), `sync.py` (push report, pull reference data), `integration_log.py` |
| `netsuite_scripts/` | SuiteScript 2.1: receipt RESTlet, expense report and payment User Events, log library; `objects/` SDF XML (custom record and body fields) |
| `expenses/demo.py` + `load_demo_data` | Demo data for two accounts; keep it working and extend it when you add features |
| `expenses/demo_samples.py` | The demo's 24 employees and ~850 sample transactions through the real workflow (`generate`); add a scenario there when you add a state. Tests load the demo with `samples=0` (or a small `limit`) because the full set takes ~1.5 minutes |

## Rules that keep the code correct
- **Every account-owned model** inherits `TenantOwned` (has `tenant`), or `TenantScoped` with `TENANT_PATH` (e.g. lines through `report__tenant`).
  - Use `objects` (scoped) in app code.
  - Use `all_tenants` only in platform code: the Django admin, migrations, loops over accounts.
  - Never filter by tenant by hand in views.
- **Module-level querysets** (form `queryset=`, DRF `queryset`) are *pending*. Always use a copy (`.all()`) at request time; running the original with no account active raises an error.
- **Background work:** use `tenants.jobs.enqueue(...)` (never `async_task` directly), so the job runs in the right account. Scheduled jobs are decorated `@per_tenant`. Management commands take `--account <slug>`.
- **Permissions:**
  - Check with `user.has_perm("expenses.change_x")`. The backend computes permissions from the **active role only**.
  - A new model with a Setup page gets a `Section` entry and appears automatically in the role permission tabs. Add its model to `PERMISSION_GROUPS` (Transactions/Lists/Setup), or to `PERMISSION_CHILDREN` if it's a child record.
  - Keep "no one can grant permissions they don't hold".
- **Visibility of reports:** always go through `services.visible_reports(user)` / `team_reports` / `reports_awaiting`. Don't add new ad-hoc visibility rules; extend `visibility.py`.
- **Approval:** only rules/groups decide who approves (`routing.py`). Nobody approves their own report, or one they entered as a delegate.
- **Web and API parity:** business rules live in `services.py`, `policy.py` and `custom_fields.py`, never in a view or serializer only. A feature added to the web form usually also needs the API serializer, `GET /me/` or a list endpoint, plus API tests.
- **Performance:** list pages are tested for query counts (`expenses/test_performance.py`).
  - Use `select_related`/`prefetch_related`.
  - When you use `.only()`, include every field the template touches (e.g. `entered_by_id`).
- **Time zones:** each account has `Tenant.time_zone`, activated per request and per job. Keep choices (`TIME_ZONES`) on the form only, never as model `choices`; otherwise migrations change between servers.
- **Secrets:** use `EncryptedTextField` for anything secret; store inbound tokens hashed. Never log secrets (the integration log masks them).
- **Audit:** models use django-simple-history. New models that users edit should get `history = audit_trail()`.
- **NetSuite mock:** `auth_mode = mock` uses `netsuite/client.py` mock data. Add mock responses for any new NetSuite call so tests and the demo work without NetSuite.

## Conventions and the user's preferences
- **The UI imitates NetSuite** wherever NetSuite has an equivalent: account/role switcher, role permission tabs, Restrictions tab, sublists, field names. When in doubt, ask "how does NetSuite do it?".
- Light Algolia-docs style using Tailwind component classes in `assets/app.css` (`btn`, `card`, `field`…) and Bootstrap Icons (`bi-…`), bundled locally with no CDN.
- **Compact UI:**
  - no button per item when a list can grow long; use one action plus a choice or a filter;
  - checklist pickers have a filter box and a count;
  - hierarchies (subsidiaries, departments, classes, locations) are shown as indented trees, in lists, checklists and dropdowns (`tree_order` in `expenses/models.py`, `tree_choices` in `expenses/setup.py`).
- Compact but accurate labels (e.g. "Expense delegates").
- Only the system owner (superuser) manages accounts, in the Django admin. Everything an account admin does happens in the portal's Setup.
- After a feature:
  - update `README.md` (it's the user's main documentation) and the demo data;
  - add tests;
  - check the page in a browser (Playwright is installed; take screenshots to verify layouts).
- The user is a NetSuite professional and writes short requests. Ask a question only when a decision is really theirs; otherwise pick the NetSuite-like option and say so.

## How to add common things
- **A Setup page:**
  1. Write the model (with `TenantOwned`, history) and its migration.
  2. Write a `ModelForm` in `setup.py`.
  3. Add a `Section("key", "Label", "singular", "icon", Model, [col(...)], form=..., search=(...))` to `SECTIONS`.
  4. Put the model in `PERMISSION_GROUPS`.
  5. Write tests in `expenses/test_setup.py`.
  - The menu item appears automatically for users with any permission on it.
- **A NetSuite reference list:**
  1. Write the model on the `NetSuiteRecord` (or `Segment`) base.
  2. Add a SuiteQL query and upsert in `netsuite/sync.py`, plus mock data in `client.py`.
  3. Add a `_reference(...)` Section (read-only).
- **A field sent to NetSuite:**
  1. Map it in `netsuite/sync.py` (payload building).
  2. Add it to the README field-mapping table.
  3. Add a test in `netsuite` or `expenses` tests using the mock client.
- **A field in saved searches:** add a `Field` in `_report_fields` or `_line_fields` (`expenses/searches.py`) with its kind, filter expression and choices; criteria, columns, CSV and the API pick it up. New ready-made searches go in `READY_MADE` plus a data migration for existing accounts.
- **A new restriction or visibility case:** extend `visibility.py` and `expenses/test_restrictions.py`.

## Known gaps / things to verify against a real NetSuite account
- **Metadata catalog** used for the custom-field picker: `/services/rest/record/v1/metadata-catalog`. Field names and types may differ per account.
- **Field names in the SuiteQL queries:** the `parent` fields on subsidiary/department/classification/location, `tranprefix` (Transaction Prefix) on subsidiary/location, and custom list options.
- **Sending the document number as `tranId`** needs *Allow Override* on Expense Report auto-numbering; not yet tried against a real account.
- **Payment status codes** sent by `customscript_exp_portal_payment_ue.js`, and the receipt RESTlet deployment.
- Not built yet:
  - SSO (a Keycloak hub);
  - the inventory app;
  - custom fields as rule/limit conditions;
  - self-service expense delegates.
- The README's API table still describes `scope=team` as "everyone below you in the hierarchy". It now follows the role restriction; update that row when you next touch the API docs.

## Launch checklist: claimbucket.com (owner's to-do)
Things to do outside the code before going live on the new domain (details in README → Deployment → *Domain*):
- [ ] Set `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, `PORTAL_BASE_URL=https://claimbucket.com` and `DEFAULT_FROM_EMAIL=ClaimBucket <no-reply@claimbucket.com>` on the hosting platform.
- [ ] DNS: point `claimbucket.com` and `www` at the web service; add both as custom domains (HTTPS certificates).
- [ ] Redirect `www.claimbucket.com` → `claimbucket.com`.
- [ ] E-mail: verify the domain with the e-mail provider and add SPF, DKIM and DMARC records.
- [ ] HSTS: start with `DJANGO_HSTS_SECONDS=3600`, raise it once HTTPS works on both hosts.
- [ ] NetSuite: set `custscript_exp_portal_status_url` and `custscript_exp_portal_deleted_url` to the new address.
- [ ] Optional: rename the GitHub repository to `claimbucket` (old URL keeps redirecting).
- [ ] Users with 2FA set up before the rename see the old label in their authenticator app; codes still work.

## Pending work for the owner (outside the code)
These need decisions, accounts or paperwork on the owner's side; the code is ready for them.

### Backups you have actually restored
- [ ] Turn on daily automatic backups (with point-in-time recovery if the provider offers it) for the managed PostgreSQL database; keep at least 14 days.
- [ ] Turn on **versioning** (and a lifecycle rule that keeps old versions for 30 days) on the receipts bucket, so a deleted or overwritten receipt can be recovered.
- [ ] Write down the restore procedure: restore the database backup into a *new* database, point a staging copy of the app at it (`DATABASE_URL`), run `manage.py migrate --check`, sign in, open a few reports and their receipts.
- [ ] Do one restore drill now and then once a quarter; note how long it took (this is your real recovery time).
- [ ] Keep one backup copy in a different region or provider.

### Staging environment
- [ ] A second deployment of the same image (e.g. `staging.claimbucket.com`) with its own database, receipts bucket, `DJANGO_SECRET_KEY` and `NETSUITE_INBOUND_TOKEN`.
- [ ] Connect it to a **NetSuite sandbox** account, never production.
- [ ] Use a test mail service (e.g. Mailtrap) or `EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend` so staging never e-mails real people.
- [ ] Deploy every change to staging first; promote the same image tag to production after a quick check (sign in, submit, approve, post to the sandbox).
- [ ] Mark it visibly as staging (e.g. `SENTRY_ENVIRONMENT=staging`) and keep search engines out.

### Legal pages
- [ ] **Terms of service:** the subscription, plans and billing, acceptable use, availability, liability, termination and data export on leaving.
- [ ] **Privacy policy:** what personal data is processed (employee names, e-mails, expenses, receipts), why, where it is stored, sub-processors (hosting, e-mail, error monitoring, NetSuite), retention, and people's rights.
- [ ] **Data processing agreement (DPA):** for business customers (ClaimBucket processes their employees' data on their behalf); include the sub-processor list and security measures (encryption, 2FA, access control, backups).
- [ ] Have a lawyer review them for the countries you sell in (e.g. Indonesia's PDP law, GDPR for EU customers).
- [ ] Publish them on claimbucket.com and link them from the sign-in page footer.

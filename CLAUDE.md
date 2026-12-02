# CLAUDE.md: notes for AI sessions working on this repository

The product is **ClaimBucket** (claimbucket.com). The repository, package names and technical identifiers keep the old names on purpose: the `EXPPORTAL-` external ID prefix, NetSuite script/record/field IDs (`customscript_exp_portal_*`, `customrecord_exp_portal_log`, `custbody_exp_*`), the `expense_portal` database. Don't rename them; NetSuite records and posted reports depend on them.

Read this file before changing code. It explains how to work in this codebase without breaking what already exists. For what the product does, see README.md.

## Getting started
```bash
git clone https://github.com/rie-hilmi/netsuite-expense-portal.git && cd netsuite-expense-portal
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements.txt
python manage.py migrate && python manage.py load_demo_data
python manage.py test --parallel 2          # all ~460 tests must pass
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
| `tenants/lockout.py` | Sign-in lockout per e-mail and IP (`locked_minutes`, `record`, `client_ip` with `NUM_PROXIES`); checked in `EmailBackend.authenticate`, the 2FA code step and the API login; `LoginAttempt` |
| `tenants/sso.py` | Per-account OpenID Connect single sign-on (`SsoConfig`): discovery, PKCE/state/nonce, ID-token verification, `find_login` (JIT logins for employees); session key `sso_tenant` skips 2FA and satisfies "require SSO" (`AccountSecurityMiddleware`); the app flow (`app_redirect` + `code_challenge` → one-time code → `POST /api/v1/auth/sso/token/`, tokens with claim `sso_tenant`) |
| `tenants/i18n.py` + `locale/` | Languages: `LanguageMiddleware` (person → account default → browser), `language_for(user)` for e-mails, `set_language` view; `UserSettings.language`, `Tenant.language` |
| `tenants/mail.py` | Bounce/complaint webhooks per provider → `EmailSuppression`; `SuppressingBackend` (the `EMAIL_BACKEND`) drops suppressed recipients before `EMAIL_DELIVERY_BACKEND` sends |
| `tenants/monitoring.py` | `/healthz/deep/` checks (database, worker heartbeat, queue, failed jobs, NetSuite posting), `check_operations` alerts (once an hour per problem, plus "resolved"); `Heartbeat` |
| `tenants/lifecycle.py` | Account data export zip (`request_export` → `build_export`, `AccountExport`) and permanent deletion (`delete_account`: rows in dependency order, audit history, files, logins of no other account) |
| `tenants/audit.py` + `expenses/deleted_records.py` | `audit_trail()` (history with `history_source`: web/api/job/system, set by `AuditSourceMiddleware` and `jobs.run_in_tenant`); Setup → Deleted records (`deleted`, `detail`, CSV) over every account model's "-" history rows, parts grouped under their parent; permission `expenses.view_deletedrecord` (model `DeletedRecord`, no table) |
| `config/csp.py` | Content Security Policy middleware with a per-request script nonce (`{{ csp_nonce }}`), `/csp-report/` |
| `expenses/analytics.py` | What counts as spending (submitted reports; a Cash Advance until its settlement is submitted), `period_bounds`; shared by budgets and the dashboard |
| `expenses/budgets.py` | `Budget` checks before submitting (`problems`, via `policy.py`), usage per period (`Budgets.used`, segment trees), `overview` for the dashboard |
| `expenses/dashboard_views.py` | Expense → Dashboard: spending of `visible_reports`, per year and currency; HTML/CSS bar charts (`.chart-*` in `assets/app.css`) with table views |
| `expenses/cards.py` + `card_views.py` | Corporate cards: CSV statement import (`import_statement`), `open_for(user)`, `add_to_report` (card lines: `ExpenseLine.paid_by_company`, amount fixed by `ExpenseLine.save`, `isNonReimbursable` to NetSuite) |
| `expenses/recurring.py` + `recurring_views.py` | Monthly recurring reports: `from_report`, `create_draft`, daily `run_due` (job *Create recurring reports*) |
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
- **Approval:** only rules/groups decide who approves (`routing.py`). Nobody approves their own report, or one they entered as a delegate. When that leaves nobody, `OrgChart.last_resort` sends it up the supervisor chain, then to account administrators (`routing.default_approvers` for reports without a rule); keep a report from ever waiting for nobody.
- **E-mail approval links act as the approver without a login:** keep every action behind `services.approve` / `reject` (they re-check `can_approve`), keep the GET confirmation step, and include anything that changes the approval state in `email_actions._step_key` so old links stop working.
- **Passwords:** always validate with `tenants.security.check_password` (account rules + Django's), never `validate_password` alone.
- **Comments:** always through `services.add_comment(report, user, text, parent=, mentions=)`. Tags are kept only for people in `services.mentionable(report)` (who can open the report) whose `@Name` is in the text; they get the `mention` e-mail and are excluded from the `comment` one. Replies are one level deep (a reply to a reply attaches to the top comment). Render text with the `comment_text` filter (escapes, then highlights tags).
- **Custom field conditions:** `custom_conditions` on `ApprovalRule` and `CategoryLimit` ({header field key: [allowed values]}); match with `custom_fields.conditions_match`, shadowing with `conditions_cover`. Forms add them with `CustomConditionsMixin` (`setup.py`).
- **Spending figures** (dashboard, budgets) always come from `analytics.counted_reports` / `spending_lines`, so both agree; the dashboard starts from `services.visible_reports`.
- **Corporate card lines:** created only through `cards.add_to_report`; `ExpenseLine.save` keeps their date, currency and amount equal to the card transaction. Reimbursement figures use `ExpenseReport.reimbursable_total` (`amount_due`).
- **Mileage / per diem lines:** `ExpenseLine.save` sets category, currency and amount from the rate; keep it there so every path agrees.
- **Content Security Policy:** inline `<script>` blocks need `nonce="{{ csp_nonce }}"`; never use inline event handlers (`onclick=`, `onsubmit=`…). Use the data attributes handled in `templates/base.html`: `data-confirm="…"` (forms/buttons), `data-autosubmit` (selects), `data-href` (table rows), `data-select-all`. `config/tests.py` fails on inline handlers. No CDN: every asset is local.
- **Translations:** wrap every text employees or approvers see: templates with `{% load i18n %}` + `{% translate %}` / `{% blocktranslate with x=… %}` (whole sentences, never fragments glued around variables), Python with `gettext`/`gettext_lazy` and `%(name)s` placeholders (never f-strings), model choice labels with `gettext_lazy`. Text inside page scripts: `'{{ _("…")|escapejs }}'`. Then `python manage.py makemessages -l id --ignore=node_modules --ignore=staticfiles --ignore="*/test*" --ignore=docs`, translate the new entries in `locale/id/LC_MESSAGES/django.po` (no fuzzy entries), `python manage.py compilemessages -l id` and commit `.po` and `.mo` (`tenants/test_i18n.py` fails on untranslated or fuzzy entries). Don't name a local variable `_` in a function that calls `_()`. Setup pages are English for now.
- **Numbers for scripts:** decimals in templates are localized (Indonesian `1.234,50`, or the subsidiary's own format). Values read by JavaScript (data attributes, inline JSON) use `|unlocalize` (`{% load l10n %}`); format amounts in JS with the separators on `<html data-decimal data-group>` (see the `fmt` helper in `report_form.html`). Form fields stay unlocalized.
- **Date and amount formats per subsidiary** (`expenses/local_formats.py`): `Subsidiary.date_format` / `number_format` override Django's `get_format` while that subsidiary is active (`SubsidiaryFormatMiddleware` for pages, `local_formats.use(subsidiary)` in `notifications.send`). Render dates with `|date:"DATE_FORMAT"` or plain `{{ value }}` so they follow it; a literal format (`|date:"j M Y"`) does not. Code that renders outside a request (jobs, e-mails) must wrap itself in `use(...)` to get them.
- **Optional features** (`tenants/features.py`, Setup → Enable features): check `enabled("key")` in the service, the API (`FeatureGate` / `feature = "…"` on views) and the template (`features.key` from the context processor), never only in the menu. Pages of a feature: wrap the URL with `require_feature("key")`. Setup sections: `BY_KEY[...].feature`. Fields of a feature in Setup forms: `SetupForm.FEATURE_FIELDS`. Turning a feature off must keep existing records (they apply again when it is back on) and let work in progress finish (pending approvals, paid advances). A new feature: add a `Feature` to `GROUPS` (default on), its effects, a row in README → Enable features, and tests in `expenses/test_features.py`.
- **E-mails:** send them in the recipient's language: `with translation.override(language_for(user)):` around rendering (see `notifications.send`, `onboarding`). Every message goes through `tenants.mail.SuppressingBackend`; don't bypass `EMAIL_BACKEND`.
- **Sign-in:** every login path goes through `EmailBackend.authenticate` (lockout) or `sso.callback`; a new login path must record attempts with `lockout.record`.
- **Account data:** a new account-owned model is picked up automatically by export and deletion (`lifecycle.account_models`) when it inherits `TenantOwned`/`TenantScoped`; stored files must be added to `lifecycle._stored_files`.
- **Posting to NetSuite never breaks the action that triggered it:** `tasks.push_report` records any failure on the report.
- **Web and API parity:** business rules live in `services.py`, `policy.py` and `custom_fields.py`, never in a view or serializer only. A feature added to the web form usually also needs the API serializer, `GET /me/` or a list endpoint, plus API tests.
- **Performance:** list pages are tested for query counts (`expenses/test_performance.py`).
  - Use `select_related`/`prefetch_related`.
  - When you use `.only()`, include every field the template touches (e.g. `entered_by_id`).
- **Time zones:** each account has `Tenant.time_zone`, activated per request and per job. Keep choices (`TIME_ZONES`) on the form only, never as model `choices`; otherwise migrations change between servers.
- **Secrets:** use `EncryptedTextField` for anything secret; store inbound tokens hashed. Never log secrets (the integration log masks them).
- **Audit:** models use django-simple-history via `tenants.audit.audit_trail()` (never `HistoricalRecords` directly, so the source column is there). New models that users edit get `history = audit_trail()`, with `excluded_fields` for secrets; they then appear in Setup → Deleted records by themselves. Children of a record (TENANT_PATH through a parent) are grouped under the parent there. Permanent account deletion removes the account's history too (`lifecycle.delete_account`).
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
  6. Put its key in a group of `SETUP_GROUPS` (`setup.py`) so it shows in the Setup menu and the Setup manager; if it belongs to an optional feature, set `feature` (see the mapping under `SETUP_GROUPS`).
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
- **SSO** is tested against a simulated provider only; try it with a real Entra ID / Google / Okta tenant, and the app flow with the real mobile app.
- **Card lines as `isNonReimbursable`** on the expense sublist: verify the field name in your account (some accounts use the Corporate Card feature with `corporatecard` instead).
- Not built yet:
  - translated Setup pages (administrators see English);
  - the inventory app;
  - self-service expense delegates.

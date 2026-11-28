# NetSuite Expense Portal

A Django web app that lets employees enter **Expense Reports** without a
NetSuite licence. Supervisors approve the reports in the portal, and approved
reports are posted to NetSuite as native `expenseReport` transactions through
SuiteTalk REST Web Services.

```
 Employee ──enter + receipts──▶ Portal ──approve──▶ Supervisor
                                  │
     NetSuite ◀── PUT expenseReport (upsert by externalId) ── on approval / cron
     NetSuite ──▶ SuiteQL: employees, categories, currencies, subsidiaries,
                  departments, classes, locations ──▶ Portal
     NetSuite ◀── RESTlet: receipt files → File Cabinet, attached to the report
```

## Features

* Employees log in with a normal portal account, which is linked to their NetSuite
  employee record by email address.
* **One login, several subsidiaries.** NetSuite ties each employee record to a single
  subsidiary, so a person who claims expenses in several subsidiaries has several
  employee records. All of those records link to one portal login. After logging in,
  the person picks which subsidiary to work in, and can switch from the top bar at any
  time. (See [Multi-subsidiary employees](#multi-subsidiary-employees).)
* Expense reports entered in a **NetSuite-style Expenses sublist**: an inline-editable
  grid with line numbers, a running total, and Add / Copy previous / Remove buttons.
  Pressing Enter on the last line adds another. Each line has a date, category, memo,
  currency, foreign amount, exchange rate and receipt (PDF/PNG/JPG).
* **Subsidiary, department, class and location are read-only.** They always come from
  the employee record and apply to every line. They are applied again on every save
  and submit, so changes synced from NetSuite are picked up and nothing typed into
  the form can override them.
* Workflow: **Draft → Pending approval → Approved → Posted to NetSuite**. The approver
  can also reject a report with a reason, and the employee can then fix it and
  resubmit.
  * The NetSuite **supervisor** of the employee approves. Users with
    `approve_any_expensereport` (the *Finance* group) can approve any report.
  * Nobody can approve their own report.
  * Expense categories can require a receipt (`requires_receipt`, managed in the admin).
* Integration:
  * The push is **idempotent**. It uses `PUT /record/v1/expenseReport/eid:<externalId>`
    with `replace=expense`, so a retry never creates a duplicate.
  * The NetSuite document number and internal ID are stored back on the portal report.
  * Failures are stored on the report and in the `SyncLog`. The *NetSuite integration*
    page lists failed and queued reports, and Finance can re-send a report with one click.
  * Reference data is pulled with SuiteQL, with pagination.
  * Supports **OAuth 2.0 client credentials (M2M)**, which is recommended, or
    **Token-Based Auth**.
  * **Mock mode** lets you develop and demo without a NetSuite account.

## Quick start (mock mode)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py load_demo_data      # demo users + fake NetSuite reference data
python manage.py createsuperuser     # optional, for /admin
python manage.py runserver
```

Demo hierarchy: `staff` → `employee` → `manager`, plus `finance`. The password for
all of them is `demo1234`. Log in as `employee`; this demo employee has records in
two subsidiaries, so you are asked to pick one. Create and submit a report, then log
in as `manager` / `demo1234` to approve it. The *finance* user sees the integration
page.

Run the tests with `python manage.py test`.

## Connecting to NetSuite

### 1. NetSuite setup
1. Go to **Setup → Company → Enable Features → SuiteCloud** and enable *REST Web
   Services*, *SuiteScript* (for receipts), and *OAuth 2.0* or *Token-Based Authentication*.
2. Create an **integration record** with *Client Credentials (M2M)* checked
   (or *TBA* for token-based auth). Note the client ID.
3. Create a role for the integration. Least privilege:
   * Transactions: *Expense Report* – Full
   * Lists: *Employees*, *Expense Categories*, *Currency*, *Subsidiaries*, *Departments*,
     *Classes*, *Locations* – View
   * Lists: *Documents and Files* – Create (only for receipts)
   * Setup: *REST Web Services*, *Log in using OAuth 2.0 Access Tokens*
     (or *User Access Tokens* for TBA)
   * Reports: *SuiteAnalytics Workbook* (needed for SuiteQL)
4. **OAuth 2.0 M2M:** generate a key pair, then upload the certificate under
   *Setup → Integration → OAuth 2.0 Client Credentials (M2M) Setup* for the
   integration and role.
   ```bash
   openssl req -new -x509 -newkey rsa:3072 -keyout netsuite_private_key.pem \
     -sigopt rsa_padding_mode:pss -sha256 -sigopt rsa_pss_saltlen:64 -out public.pem -nodes -days 730
   ```
   Put the certificate ID, client ID and key path in `.env`, and set
   `NETSUITE_AUTH_MODE=oauth2`.
   **TBA:** create an access token for the integration, user and role, put the four
   keys in `.env`, and set `NETSUITE_AUTH_MODE=tba`.
5. **Receipts (optional):** upload `netsuite_scripts/customscript_exp_portal_receipt_rl.js`
   as a RESTlet script.
   * Add an Integer parameter `custscript_exp_portal_folder` that holds the File Cabinet
     folder ID for receipts.
   * Deploy it for the integration role.
   * Set `NETSUITE_RECEIPT_RESTLET_SCRIPT_ID` and `NETSUITE_RECEIPT_RESTLET_DEPLOY_ID`.

### 2. Portal setup
```bash
python manage.py sync_netsuite_reference   # pull employees, categories, etc.
```
* Create portal users (in `/admin`, or through your SSO) whose **email matches the
  NetSuite employee email**. Running `sync_netsuite_reference` again links them.
* Add Finance staff to the *Finance* group. `load_demo_data` creates this group;
  in production, create it in the admin with the `approve_any_expensereport` and
  `sync_expensereport` permissions.

### Multi-subsidiary employees
* The portal links **every** NetSuite employee record with the same email address to
  the same portal login.
  * If a person's records use different emails, set the *User* field on the extra
    records in **Admin → Employees**. Manual links are kept on the next sync.
* At each login, a person with more than one active employee record sees a
  **"Which subsidiary are you working in?"** page. It shows each subsidiary with its
  currency, department, and counts of drafts and pending reports.
  * Until they choose, every page redirects to this one.
  * A person with a single record skips this page.
* The chosen record decides:
  * which employee (`entity`) and subsidiary are sent to NetSuite;
  * the default currency, department, class and location of new reports;
  * which reports appear under *My reports*.
* A person can open their own reports from any subsidiary. To edit or submit one, they
  switch to that report's subsidiary; the report page offers a one-click switch.
* **Approvals follow the person, not the selected subsidiary.** A supervisor sees every
  report where they are the NetSuite supervisor, in any subsidiary, and the list shows
  each report's subsidiary.
  * Nobody can approve their own report, even one filed under another subsidiary's
    employee record.

### Who can see what
The NetSuite **supervisor** hierarchy, pulled with the employee records, decides access.

| Who | Can see | Can approve |
|---|---|---|
| Everyone | Their own reports, in every subsidiary they belong to | – |
| A manager | Their own reports, plus the submitted reports of **everyone below them in the hierarchy**: direct reports, their reports, and so on. See *Team reports*. | Only reports of their **direct** reports |
| Finance (`approve_any_expensereport` / `sync_expensereport`) | All submitted reports | Any report |

* Nobody sees reports of their peers or of anyone above them.
* Drafts stay private to their author until they are submitted.
* The hierarchy is followed **record by record**, as NetSuite defines it. For a
  person with records in several subsidiaries, each record's own supervisor decides
  who sees the reports filed under that record. Loops in the supervisor data are
  handled safely.
* One rule (`expenses.services.visible_reports`) is used for the report page, receipt
  downloads, approve and reject. A report the user may not see returns *404 Not Found*.
* Receipts are never served as plain files. They can only be downloaded through the
  portal, which checks access first. In production, do **not** expose `MEDIA_ROOT`
  through the web server.
* Django admin (`/admin`) is not restricted by the hierarchy. Give admin access only
  to Finance and IT.

### 3. Scheduling
If `NETSUITE_SYNC_ON_APPROVE=true`, a report is posted as soon as it is approved.
Either way, schedule the retry job and the reference data refresh:

```cron
*/15 * * * *  cd /srv/expense-portal && .venv/bin/python manage.py push_expense_reports
0 2 * * *     cd /srv/expense-portal && .venv/bin/python manage.py sync_netsuite_reference
```

## Field mapping (portal → NetSuite `expenseReport`)

| Portal | NetSuite |
|---|---|
| Employee | `entity` |
| Date | `tranDate` |
| Purpose | `memo` |
| Subsidiary / Department / Class / Location | `subsidiary` / `department` / `class` / `location` |
| Report UUID | external ID (`EXPPORTAL-<uuid>`) |
| Approval in portal | `supervisorApproval = true` (configurable) |
| Line date / category | `expense.items[].expenseDate` / `category` |
| Line currency / amount / rate | `currency` / `foreignAmount` / `exchangeRate`, and `amount` = foreign × rate |
| Line memo and segments | `memo`, `department`, `class`, `location` (fall back to header values) |
| Receipt | File Cabinet file attached to the transaction (RESTlet) |

Accounting approval stays in NetSuite. Finance reviews the posted reports there
before they become payable.

## Project layout

```
config/              Django settings & URLs
expenses/            models, approval workflow (services.py), views, forms, templates, tests
netsuite/            auth.py (OAuth2/TBA), client.py (REST + SuiteQL + mock), sync.py (mapping, push, pull)
netsuite_scripts/    SuiteScript 2.1 RESTlet for receipt upload
static/src/app.css   Tailwind CSS source (component classes + sublist styles)
static/css/app.css   compiled Tailwind CSS, committed
static/vendor/       Bootstrap Icons font (bundled, no CDN required)
```

## Styling (Tailwind CSS)
The UI uses **Tailwind CSS v4**.
* `static/css/app.css` is compiled and committed, so running the app does **not** need
  Node.js.
* Reusable classes such as `.btn`, `.input`, `.card`, `.badge-*` and the `.sublist-*`
  grid are defined in `static/src/app.css`. Django form widgets get `.input` / `.select`
  from `expenses/forms.py`.

After changing templates or `static/src/app.css`, rebuild the CSS (Node.js 20+):
```bash
npm install
npm run build:css      # or: npm run watch:css while developing
```
Commit the updated `static/css/app.css`. Tailwind only generates classes it finds in
`templates/`, `expenses/templates/` and `expenses/forms.py`.

## Production notes

* Set `DJANGO_DEBUG=false`, a strong `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS` and
  `DJANGO_CSRF_TRUSTED_ORIGINS`.
* Run `collectstatic`. Static files are served by WhiteNoise.
* Use PostgreSQL (`DB_ENGINE=postgresql`).
* Serve with `gunicorn config.wsgi` behind HTTPS.
* Store receipts (`MEDIA_ROOT`) on persistent or object storage, and keep the
  private key / tokens out of the repository.

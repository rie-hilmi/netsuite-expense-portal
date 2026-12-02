# ClaimBucket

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
* **Transaction types:** Reimbursement, Petty Cash and Cash Advance, with **Cash
  Advance Settlement** (actual vs advance, the difference paid out or returned).
* **Exchange rates from NetSuite** are filled in for each line's currency and date.
* **Expense policy checks:** receipts, dates, closed NetSuite periods, category limits,
  rate deviations and possible duplicates.
* **Configurable approval rules:** by subsidiary, department, class, location, type and
  amount; multi-step chains of named people, supervisor levels and approval groups;
  managed and tested in the portal.
* **Audit trail** of every change to a report: who, when, why, and old → new values.
* **Phone-friendly receipts:** HEIC photos are converted, photos are shrunk and stripped
  of GPS and other metadata, and an optional ClamAV malware scan runs on every upload.
* Expense reports entered in a **NetSuite-style Expenses sublist**: an inline-editable
  grid with line numbers, a running total, and Add / Copy previous / Remove buttons.
  Pressing Enter on the last line adds another. Each line has a date, category, memo,
  currency, foreign amount, exchange rate and receipt (PDF/PNG/JPG).
* **Subsidiary, department, class and location are read-only.** They always come from
  the employee record and apply to every line. They are applied again on every save
  and submit, so changes synced from NetSuite are picked up and nothing typed into
  the form can override them.
* **Statuses, as in NetSuite:** **Draft → Pending Approval → Approved → Paid**. The
  status is shown in a NetSuite-style record header: the record type, document number
  and employee, with the status label next to the title.
  * **Draft:** being entered. If the approver rejects a report, it goes back to Draft
    with the reason and is marked *Returned*.
  * **Pending Approval:** submitted, waiting for the direct supervisor.
  * **Approved:** approved in the portal and posted to NetSuite. Whether the push to
    NetSuite succeeded is tracked separately (*Not sent*, *Posted to NetSuite*,
    *Sync failed*, *Deleted in NetSuite*).
  * **Paid:** set **by NetSuite** when the employee is reimbursed. See
    [Payment status from NetSuite](#payment-status-from-netsuite).
  * The **approval rules** decide who approves (by default the NetSuite **supervisor**).
    The **Finance group** steps in only when no approver is available. Nobody can
    override the rules.
  * Nobody can approve their own report.
  * Expense categories can require a receipt (`requires_receipt`, managed in the admin).
* **Spending:** dashboard (by month, category, department, project…, top spenders), budgets with
  warnings or blocks, corporate card statements imported and added to reports, and recurring
  monthly reports.
* **Security:** two-factor authentication, account password rules, sign-in lockout, single
  sign-on (Microsoft Entra ID, Google Workspace, Okta), a strict Content Security Policy and an
  audit trail.
* **Languages:** English and Bahasa Indonesia, per person or per account, with local date and
  number formats; e-mails in each recipient's language.
* **Operations:** deep health check for uptime monitors, e-mail alerts, bounce handling, data
  export and permanent account deletion.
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
python manage.py load_demo_data      # two demo accounts with simulated NetSuite data
python manage.py runserver
```

Log in **by e-mail**; every demo password is `demo1234`.

| Login | What it shows |
|---|---|
| `admin@example.com` | Administrator of **both** demo accounts: switch with *Change role* in the sidebar |
| `manager@example.com` | Employee in *Demo Company*, **Finance** role in *Second Company* |
| `employee@example.com` | Has records in two subsidiaries, so it asks which one to work in |
| `staff@example.com`, `finance@example.com` | Rest of the demo hierarchy (`staff` → `employee` → `manager`, plus Finance) |
| `cfo@`, `sales.director@`, `eng.lead@`, `treasury@`, `country.manager@`, `engineer@example.com` | Approvers named in the sample approval rules (they are employees too) |
| `andi@`, `putri@`, `bayu@`, `citra@`, `fajar@`, `gita@`, `hendra@`, `indah@`, `joko@`, `rudi@`, `kartika@`, `lukman@`, `maya@`, `nanda@example.com` | More employees: Sales East/West teams, engineers, Finance staff and the Indonesian team |
| `admin@second.example.com` | Administrator of *Second Company* only |
| `platform@example.com` | System owner (superuser): the Django admin at `/admin/`, where accounts are created |

*Demo Company* also has **sample approval rules** (`expenses/demo.py`) covering every
transaction type, department (Sales, Engineering, Finance) and subsidiary (USD and
IDR), approval groups (Finance Controllers, Treasury, Sales Leadership, Engineering
Leads) and category limits. *Second Company* starts from the same simulated NetSuite
data but has none of that: its data is completely separate.

* **Trying it:** log in as `employee@example.com`, create and submit a report, then log
  in as `manager@example.com` to approve it. `finance@example.com` can open *Approval
  rules*, whose tester shows the chain for any employee, type and amount.
* **Employees:** 24 people in a hierarchy across both subsidiaries and every department, location and class.
  It includes expense delegates and one employee without a portal login (Oscar), whose subordinate's
  approvals escalate past him.
* **Sample transactions:** every employee record gets 10 Reimbursements, 10 Petty Cash reports and
  10 Cash Advances with their settlements, about 850 reports marked **[Demo]**. They go through the real
  workflow and cover every state:
  * drafts, including some that cannot be submitted and why;
  * returned, pending at each step, approved, posted, posting failed, paid;
  * deleted in NetSuite, payment reversed;
  * entered by a delegate, approved by an out-of-office delegate;
  * foreign currency, policy warnings, duplicates;
  * Cash Advances open in every aging bucket, and settlements with money returned, extra money due or nothing spent.

  The full list is in `docs/test-script.md`, section 1.8. Loading them takes about 1.5 minutes;
  `--samples 0` skips them and `--samples 5` limits them to five employee records. They are
  created once: reloading keeps them.
* **Reloading:** re-running `load_demo_data` resets the sample rules. Rules added by
  hand are kept.

Run the tests with `python manage.py test`.

The REST API for the mobile app is documented at http://127.0.0.1:8000/api/v1/docs/
(see [REST API](#rest-api-for-the-mobile-app)).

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
4. **Sign-in for the portal:** OAuth 2.0 M2M (recommended) or TBA. See
   [NetSuite sign-in step by step](#netsuite-sign-in-step-by-step) below.
5. **Receipts (optional):** upload `netsuite_scripts/customscript_exp_portal_receipt_rl.js`
   as a RESTlet script.
   * Add an Integer parameter `custscript_exp_portal_folder` that holds the File Cabinet
     folder ID for receipts.
   * Deploy it for the integration role.
   * Enter its script and deployment IDs on *Setup → NetSuite connection*.

### NetSuite sign-in step by step
The portal signs in to NetSuite as an integration, with no person logging in.
**OAuth 2.0 Client Credentials (M2M)** is recommended: the portal signs a short-lived
request with a **private key**, and NetSuite checks it against the matching
**certificate** you uploaded. No password or token is stored in NetSuite.

**A. Before you start** (in NetSuite, as an administrator)
1. *Setup → Company → Enable Features → SuiteCloud*: tick **REST Web Services**,
   **SuiteScript** (server and client) and **OAuth 2.0**.
2. Create the **integration role** with the permissions listed above, including
   *Setup → Log in using OAuth 2.0 Access Tokens* and *REST Web Services*.
3. Choose the **integration user**: an employee record (ideally a dedicated one, e.g.
   "ClaimBucket Integration") with **Give Access** ticked and the integration role
   on its *Access* tab.
4. *Setup → Integration → Manage Integrations → New*:
   * **State:** Enabled.
   * **Token-based Authentication / TBA: Authorization Flow:** off.
   * **OAuth 2.0 → Authorization Code Grant:** off (so no Redirect URI is needed).
   * **OAuth 2.0 → Client Credentials (Machine to Machine) Grant:** on.
   * **Scope:** **REST Web Services** and **RESTlets** on (the portal asks for both).
   * Save, and copy the **Client ID** (shown only once).
     The client secret is not used with M2M; store it safely anyway.
5. Note your **Account ID** (*Setup → Company → Company Information*), e.g.
   `1234567_SB1` for a sandbox.

**B. Create the key pair** (on your computer, or wherever the portal runs)
1. Make a folder **outside the project**, so the key can never be committed:
   ```bash
   mkdir -p ~/.netsuite && cd ~/.netsuite
   ```
2. Check your OpenSSL: `openssl version`. macOS ships *LibreSSL*; if the next command
   fails there, install OpenSSL 3 (`brew install openssl@3`) and run it as
   `$(brew --prefix openssl@3)/bin/openssl`.
3. Generate the private key and a self-signed certificate (valid 2 years, the maximum
   NetSuite accepts):
   ```bash
   openssl req -new -x509 -newkey rsa:3072 -nodes -sha256 \
     -sigopt rsa_padding_mode:pss -sigopt rsa_pss_saltlen:64 \
     -keyout netsuite_private_key.pem -out public.pem -days 730 \
     -subj "/CN=ClaimBucket"
   chmod 600 netsuite_private_key.pem
   ```
   * `netsuite_private_key.pem`: the **secret**. It stays with the portal only; never
     upload, e-mail or commit it (`*.pem` is in `.gitignore`).
   * `public.pem`: the **certificate**. This one goes to NetSuite.
4. Check the certificate: `openssl x509 -in public.pem -noout -subject -enddate`.
   Put the expiry date in your calendar: the portal stops connecting when it passes.

**C. Upload the certificate to NetSuite**
1. *Setup → Integration → OAuth 2.0 Client Credentials (M2M) Setup → Create New*.
2. **Entity:** the integration user from A3. **Role:** the integration role.
   **Application:** the integration record from A4.
3. **Certificate:** choose `public.pem` (not the private key). Save.
4. Copy the **Certificate ID** shown in the list.

**D. Configure the portal** (*Setup → NetSuite connection*, as the account's administrator)

Each account has its own connection, stored in the database. Secrets are encrypted
(see `FIELD_ENCRYPTION_KEYS` under [Accounts](#accounts-multi-tenant)) and never
shown again; leaving a secret empty keeps the stored one.

| Field | Value |
|---|---|
| Sign-in mode | *OAuth 2.0 machine-to-machine* |
| Account ID | e.g. `1234567_SB1` (A5) |
| Client ID | from the integration record (A4) |
| Certificate ID | from the M2M setup (C4) |
| Private key | paste the content of `netsuite_private_key.pem`, or upload the file. A key that cannot be read (incomplete, or protected with a password) is refused when saving |
| Signing algorithm | PS256 |

*Demo (no NetSuite, simulated)* is the mode every new account starts in.

**E. Test**
Click **Test connection** on the same page (it signs in and reads one currency), then
pull the reference data: `python manage.py sync_netsuite_reference --account <slug>`.
It prints what it pulled (employees, categories, subsidiaries, …). If it fails, the
request and NetSuite's answer are in **Setup → NetSuite integration** (integration log).

| Error | Usual cause |
|---|---|
| `invalid_client` | Wrong Client ID or account ID, or the integration record is disabled |
| `unauthorized_client` | *Client Credentials (M2M) Grant* not ticked on the integration record |
| `invalid_scope` | *REST Web Services* or *RESTlets* scope not ticked on the integration record |
| `invalid_grant` | Wrong Certificate ID; certificate mapped to another entity/role; the entity lacks the role or *Give Access*; certificate expired; the computer's clock is off by minutes |
| `401` on data calls | Role lacks *Log in using OAuth 2.0 Access Tokens* or *REST Web Services* |
| `403` / permission errors on SuiteQL | Role lacks a list permission or *SuiteAnalytics Workbook* |
| "not the certificate" when saving | You pasted `public.pem`; the portal needs `netsuite_private_key.pem` |

**F. In production**
* The private key lives encrypted in the database. Set `FIELD_ENCRYPTION_KEYS` on the
  host and keep it as safe as the database backups: one without the other is useless.
  Delete the local `.pem` copy once it is saved.
* Use **one key pair per environment** (sandbox, production), each uploaded to its own
  account.
* **Renewing:** before the expiry date, create a new key pair, upload the new
  certificate as an additional mapping (C), enter the new Certificate ID and private key
  on the connection page, then revoke the old mapping. No downtime.
* **If the private key leaks:** revoke its mapping in *OAuth 2.0 Client Credentials
  (M2M) Setup* immediately and create a new pair.

**Alternative: Token-Based Authentication (TBA)**
1. On the integration record, tick **Token-based Authentication** (and leave OAuth 2.0
   off). Save and copy the **Consumer Key** and **Consumer Secret**.
2. Give the integration role *Setup → User Access Tokens* (and *Access Token
   Management* for whoever creates the token).
3. *Setup → Users/Roles → Access Tokens → New*: choose the application, the integration
   user and role. Save and copy the **Token ID** and **Token Secret** (shown once).
4. On *Setup → NetSuite connection*: sign-in mode *Token-based authentication* and the
   four values. Test as in E.

### 2. Portal setup
1. The system owner creates the account in the **Django admin** (`/admin/` → *Accounts* →
   *Add*), or with `python manage.py create_account "Acme Indonesia" --admin-email it@acme.example`.
2. The account's administrator logs in and fills in **Setup → NetSuite connection**
   (see [NetSuite sign-in step by step](#netsuite-sign-in-step-by-step)), then clicks
   *Test connection*.
3. Pull the reference data: `python manage.py sync_netsuite_reference --account acme`
   (it also runs nightly for every account).
* Give people access in **Setup → Users** with the **e-mail address of their NetSuite
  employee record**; the next reference-data pull links them (or set *Portal login* in
  *Setup → Employees*).
* Add Finance staff to the **Finance approval group** (*Setup → Approval groups*; the
  database migration creates it) so they approve Finance steps and fallbacks. To let
  them see every report and re-send to NetSuite, give them a role (*Setup → Roles*) with
  restriction *None* and *push expense reports to NetSuite*. `load_demo_data`
  sets up both for the `finance` user.

### Receipts from phones
Every upload, from the web form or the API, goes through `expenses/receipts.py`:

* **Content check:** the file must really be a PDF or an image, whatever its name says.
  Executables renamed to `.jpg`, broken files, and images over 50 megapixels
  (decompression bombs) are refused.
* **Format conversion:** iPhone **HEIC/HEIF** and **WebP** photos are converted to
  JPEG, so NetSuite only ever receives PDF, JPG or PNG.
* **Resizing:** photos are shrunk to at most 2000 px on the longest side (JPEG quality
  85). A 12-megapixel phone photo typically becomes 0.1–0.5 MB.
* **Metadata removal:** photos are turned upright first, then **all metadata is
  removed, including GPS location** and camera details.
* **File names:** names are cleaned, and the original name is kept for display
  (`IMG_0042.jpg`).
* **Malware scan (optional):** set `CLAMAV_HOST` (and `CLAMAV_PORT`, default 3310) to
  scan every receipt with a ClamAV daemon, for example the `clamav/clamav` container
  next to the worker. While the scanner is unreachable, uploads are refused; set
  `CLAMAV_FAIL_CLOSED=false` to accept them instead.
* **Phones:** on the web, the file picker offers the camera.

### Expense policy
The checks live in `expenses/policy.py` and are shared by the web pages, the API and
submission. **Errors** block submission. **Warnings** are shown to the employee and the
approver (on the report page, as a count in the approval queue, and as `policy` in the
API), and the approver decides.

| Rule | Type |
|---|---|
| Receipt required for the category (`requires_receipt`) | error |
| Expense date or report date in the future | error |
| Expense older than `EXPENSE_MAX_AGE_DAYS` (default 90, `0` = no limit) | error |
| Report date in a NetSuite accounting period that is closed, A/P-locked or fully locked | error |
| Line over the category limit that applies (see *Category limits* below) | warning, or error if the limit has **Block submission** ticked |
| Exchange rate more than `EXPENSE_RATE_TOLERANCE` (default 5%) away from NetSuite's | warning |
| Possible duplicate: same person, category, date, amount and currency in any report | warning |

* **Accounting periods** are pulled from NetSuite with the reference data (months only,
  same history window as exchange rates).
* **Verify in your account:** the SuiteQL query uses the standard `accountingperiod`
  fields (`periodname`, `startdate`, `enddate`, `closed`, `aplocked`, `alllocked`,
  `isyear`, `isquarter`).

### Category limits
Limits are maintained in **Setup → Category limits** in the portal. The demo Finance
role can manage them (categories themselves come from NetSuite; only their receipt rule
is edited in the portal).

* **Per line**, in the **subsidiary currency** (the line's converted amount is compared).
* **Departments, classes, locations:** multi-select. Leave a field empty to apply to all.
  A report matches when its department, class and location (from the employee record) are
  each in the limit's selection, or that selection is empty.
* **Several limits can match** the same category and currency. The **most specific** one
  applies (the one restricted on the most of department / class / location). On a tie,
  the **lowest** maximum applies. Example: Meals 100 USD for everyone, 150 USD for Sales.
* **Block submission:** unticked, an over-limit line is a warning and the approver
  decides. Ticked, the employee cannot submit until the amount is reduced (web and API).
* **Custom fields:** a limit can also require values of the account's **header custom fields**
  (list, checkbox or text), e.g. Meals 250 USD for cost center *Head Office*. Each value counts
  towards "most specific". The same conditions are available in **approval rules** (route by
  project or cost center) and in the rule tester.
* The demo data loads examples: Meals (warning; higher for Sales; 250 USD for cost center Head
  Office) and Lodging (blocking; lower for the Jakarta Office in IDR).

### Budgets
**Setup → Budgets.** An amount per **month, quarter or year** for any combination of subsidiary,
department, class and location (each including its children) and expense category; empty = all.

* **Spending** = lines of submitted reports (Pending Approval, Approved, Paid) dated in the period,
  in the subsidiary currency; only reports of subsidiaries in the budget's currency count. A Cash
  Advance counts until its settlement is submitted; then the settlement's actual amounts count.
* **Before submitting**, a report that would take a budget over its amount gets a message such as
  *"Budget Sales travel (Dec 2026): 3,800.00 USD of 4,000.00 USD is already used; this report adds
  350.00 USD, 150.00 USD over budget."* With *Block submission* it cannot be submitted; otherwise
  it is a warning that the approver also sees.
* The **Dashboard** shows budget against actual for the current period of each budget.

### Corporate cards
* **Setup → Corporate cards:** who holds which card (last 4 digits).
* Card transactions are bank records: they can't be deleted, only marked *excluded*; one that is on a
  report can't be changed until its line is removed from the report.
* **Setup → Card transactions → Import statement:** a CSV from the bank. The first row names the
  columns; recognised: *Date*, *Merchant* (or *Description*), *Amount*, *Currency*, *Card* (number or
  last 4 digits) and *Reference* (the bank's transaction ID). Date format and a default currency are
  chosen on the page; `1,234.50` and `1.234,50` both work; commas, semicolons or tabs.
  * Each charge goes to the card holder; charges of unknown cards wait under *Unknown card* until
    the card is added and assigned.
  * Rows already imported (same reference) are skipped; refunds and payments (zero or negative)
    are imported as excluded.
* **Expense → Card transactions** (employees and their expense delegates, with a count in the
  menu): tick charges, choose a category and **Add to report** (a draft expense report or a new one;
  not a Cash Advance or a settlement).
  * Each charge becomes a line marked **Card**: date, currency and amount come from the
    statement and cannot be changed; the employee adds the category, memo, custom fields and the
    receipt.
  * Card lines are **not reimbursed**: the report shows "… paid by corporate card · … to reimburse",
    and NetSuite receives them as **Non-reimbursable** (`isNonReimbursable`).
  * Removing the line or deleting the draft makes the charge available again.
* API: `GET /card-transactions/` and `POST /card-transactions/add-to-report/`.
* The demo has three cards (Andi, Dewi, Sam) with charges, a refund and two charges of an unknown
  card; two of Sam's charges are already on a draft report.

### Recurring reports
Monthly expenses (phone, internet, parking): on a report, **Repeat monthly** creates a template.
Every month on the chosen day (1–28) a **draft** with the same type, purpose, custom fields and
lines is created (exchange rates of that day) and the employee gets an e-mail to check it,
attach the receipt and submit. **Expense → Recurring reports** lists them: change the day or
purpose, stop or delete. Card lines and mileage lines are not repeated. Job: *Create recurring
reports* (daily 05:30).

### Dashboard
**Expense → Dashboard**, for everyone: the spending of the reports the person may see (their own;
their team's or everyone's as their role allows), for one **year** and one **currency**.
* Headline figures: spent this year, number of reports, amount waiting for approval, average
  approval time (submission to final approval).
* Spending by month; a breakdown by category, department, class, location, employee or a header
  custom list field (e.g. project, cost center); top spenders; budget against actual.
* Every chart has a table view (*Show as table*) and a tooltip per bar.

### Exchange rates
The portal uses **NetSuite's currency exchange rates**, so expense amounts match what
NetSuite will book.

* **Where they come from:** the nightly reference-data refresh pulls the `currencyrate`
  table for the last `EXCHANGE_RATE_HISTORY_DAYS` (default 400) days.
* **Choosing a rate:** for each line, the portal uses the latest rate effective on or
  before the expense date, into the subsidiary's currency. If only the reverse direction
  exists, it uses the inverse.
* **Expense grid:** changing a line's currency or date fills in the rate, with a hint
  such as "NetSuite, 2026-11-01". Typing a rate by hand overrides it. When NetSuite has
  no rate for that date, the box is cleared and the user is asked to enter one.
* **API:** leave out `exchange_rate` and the portal fills in NetSuite's rate. If there is
  none, the request is refused with a 400 instead of silently using 1. Look-ups:
  `GET /api/v1/exchange-rates/?currency=&date=&employee=`.
* **No Multiple Currencies feature:** if your account doesn't have it enabled, the rate
  pull is skipped and rates are entered by hand.
* **Verify in your account:** the SuiteQL query uses the standard `currencyrate`
  fields (`basecurrency`, `transactioncurrency`, `exchangerate`, `effectivedate`).

### Transaction types, Cash Advance and settlement
Every expense report has a **Transaction Type**:

| Type | Behaviour |
|---|---|
| **Reimbursement** (default) | the employee paid; the company pays them back |
| **Petty Cash** | same flow, recorded as petty cash |
| **Cash Advance** | money paid to the employee **before** a trip or task; settled afterwards |

The types come from the NetSuite custom record **Expense Transaction Type**
(`customrecord_exp_txn_type`). Its **Kind** field (`reimbursement`, `petty_cash`,
`cash_advance`) tells the portal how each type behaves, so names can be changed or
translated in NetSuite. The type is sent in the custom body field
`custbody_exp_txn_type`.

**Cash Advance**
1. The employee enters the expected expenses. Planned **future dates are allowed**, and
   receipts aren't required yet.
2. It is approved, posted to NetSuite and **paid** like any report.
3. Once it is Paid, its author gets a **Create Settlement** button. The advance shows
   *Not settled*, *Settlement in progress* or *Settled* (when the settlement is
   approved or paid).

**Cash Advance Settlement**
* **What it is:** a pre-filled **draft copy** of the advance with type Cash Advance,
  **Cash Advance Settlement** ticked, and a reference to the advance. The advance
  references its settlement too. Deleting the draft brings the button back. Each
  advance has at most one settlement.
* **Lines are fixed:** each line shows the *Advance* amount, and the employee enters the
  *Actual* amount (**zero allowed**) and attaches receipts. Lines cannot be added or
  removed, and category, date, currency and rate cannot change. This is enforced on the
  web, in the API and on submit.
* **The difference decides who pays** (`amount_due` = actual − advance):
  * **Actual higher:** the company pays the employee the difference, through the normal
    NetSuite payment, which then marks it **Paid**.
  * **Actual lower:** the employee returns the difference and records the **payment
    date** and **transfer proof**. If either is missing, the approver gets a warning.
    Nothing is paid out, so the settlement is complete once **Approved**.
  * **Equal:** nothing to pay either way.
* **Posting to NetSuite:** after approval, the settlement is posted as an expense report
  with the custom fields below. Lines with an actual amount of 0 are left out. If
  *every* amount is 0, nothing is posted (*Nothing to post*). The return proof is
  attached through the receipt RESTlet. On the advance's NetSuite record,
  `custbody_exp_settlement_ref` is set to the new settlement.
* **API:**
  * `POST /reports/{id}/create-settlement/` creates the settlement draft;
  * `PATCH /reports/{id}/lines/{line_id}/ {"amount": …}` updates an actual amount;
  * `PATCH /reports/{id}/ {"return_payment_date": …}` records the return date;
  * `POST /reports/{id}/return-proof/` uploads the transfer proof;
  * `GET /transaction-types/` lists the types.

**NetSuite setup** (definitions in `netsuite_scripts/objects/`; validate with
`suitecloud project:validate`):

| Object | Purpose |
|---|---|
| `customrecord_exp_txn_type` + `custrecord_exp_ett_kind` | the types, with the three records |
| `custbody_exp_txn_type` (List/Record → the custom record) | transaction type |
| `custbody_exp_is_settlement` (Check box) | settlement flag |
| `custbody_exp_ca_ref` (List/Record → Transaction) | on a settlement: its Cash Advance |
| `custbody_exp_settlement_ref` (List/Record → Transaction) | on a Cash Advance: its settlement |
| `custbody_exp_advance_amount`, `custbody_exp_amount_due` (Currency) | advance, and actual − advance |
| `custbody_exp_return_date` (Date) | when the unspent advance was returned |

* **Different field IDs:** if your account uses other IDs, set them in
  `NETSUITE["FIELDS"]` (`config/settings.py`).
* **Accounting:** decide with your accountant how a Cash Advance posts (usually expense
  categories that post to an *employee advances* asset account) and how the returned
  difference is recorded (for example a deposit). The portal only carries the amounts
  and references.

#### Cash advance policy
**Setup → Cash advance policy** (one page per account) limits the Cash Advances an employee can have open.
An advance is **open** when it is submitted, approved or paid and its settlement is not approved yet.

| Setting | Effect |
|---|---|
| Maximum open advances | A new advance is refused when the employee already has this many open |
| Maximum outstanding (per currency) | A new advance is refused when the open advances would total more |
| Settle within (days) | A paid advance not settled after this many days is **overdue**; no new advance while one is |
| Block submission | Unticked: the same checks are warnings only |
| Remind after (days) | E.g. `30, 60, 90`: after each, the employee (and their delegate) gets an e-mail to settle; the last one also goes to their supervisor. A settlement handed in (pending approval) stops the reminders |

* The checks run with the other [expense policy](#expense-policy) checks: on the report
  page, when submitting, and in the API.
* Approvers see the same facts as **warnings** on advances waiting for them, e.g.
  "already has 5 open Cash Advances", even if the limits were set after it was submitted.
* Every setting is off until an administrator fills it in. The demo uses: 3 open, USD 3,000
  / IDR 45,000,000, settle within 30 days, block, reminders at 30, 60 and 90 days.
* Reminders are sent by the daily job *Send settlement reminders* (07:15). Use the
  **Cash Advance Aging** saved search to see every open advance by age.

#### Mileage and per diem
**Setup → Mileage and per diem** holds rates per kilometre (mileage) or per day (per diem), each
with a currency and the NetSuite expense category it is posted to (e.g. Car 0.58 USD/km →
*Mileage*; Domestic 45 USD/day → *Meals*).

* On an expense line, choose the rate in **Mileage / per diem** and enter the kilometres or days
  in **Qty**. The category, currency and amount (quantity × rate) are filled in, and the amount
  is locked.
* The server always recalculates the amount, so the web form and the API can never disagree.
* These lines need **no receipt** and are **not** checked against category limits: the rate is
  the policy.
* NetSuite receives the line's `quantity` and `rate` as well as the amount.
* API: `GET /allowance-rates/`; on lines, send `allowance_rate` and `quantity` instead of
  `category`, `currency` and `amount`.
* Rates in use cannot be deleted: deactivate them (lines keep their rate).

### Who approves
**Approval rules** (managed in the portal) decide who approves which reports. When no
rule matches, the **default** applies:
1. **The direct supervisor** in NetSuite.
2. **Escalation:** if the supervisor is inactive in NetSuite, has no portal login, or
   their login is disabled, the next available supervisor up the chain approves.
3. **Finance group:** if nobody up the chain is available, the report goes to the
   members of the **Finance approval group** (the group with *Finance group* ticked;
   there is exactly one). Finance cannot override: while the rule's approver is
   available, only they (or their out-of-office delegate) can approve. The approval
   rules page warns when the Finance group is missing or has no active members, and the
   Finance group cannot be deleted.
4. **Account administrators, as a last resort:** nobody approves their own report, and an
   expense delegate never approves a report they entered. If that leaves a step with no
   one (e.g. the only Finance member entered the report for someone else), the report
   goes up the employee's supervisor chain to the first person who may approve, and
   otherwise to the account administrators ("Account administrator: nobody else can
   approve"). The same applies to steps of approval rules, so a report is never left
   waiting for nobody.

#### Approval rules
**Setup → Approval rules / Approval groups** in the portal.

* **Conditions:** subsidiary, department, class, location, transaction type, settlement
  (any / only / not), and a minimum and maximum amount in the report's subsidiary
  currency. Empty conditions match anything.
* **Order:** rules are checked by **priority**, lowest number first, and **the first
  matching rule is used**. Priorities can be edited straight in the admin list.
* **Steps:** approved one after another. Each step is one of:
  * a **specific person**;
  * the **employee's supervisor**: level 1 = direct, 2 = their supervisor, …;
    unavailable people are passed over;
  * an **approval group**, where any one active member approves;
  * the **Finance group**.

  A step can carry an amount threshold ("only needed above 1,000").
* **Example:**

  | Priority | Rule | Steps |
  |---|---|---|
  | 10 | Reimbursement · Department A | 1. Person 1 → 2. Person 2 |
  | 20 | Reimbursement · Department B | 1. Person 1 |
  | – | Default | Supervisor (escalating) → Finance group |
* **On submit:** the matching rule's steps are copied onto the report. **Later rule
  changes don't affect reports already submitted.** Who approves a supervisor or group
  step is decided when it is that step's turn.
* **Automatic adjustments:**
  * a step whose named approver *is* the employee goes to their supervisor instead;
  * a step with the same approver as the step before is skipped;
  * steps under their amount threshold are skipped, but at least one approval is always
    required;
  * a step nobody can approve (an empty group, or an approver who has left) goes to
    the Finance group.
* **One step at a time:** only the current step's approvers see the report in their
  queue, with their role ("Named approver (step 1 of 2)", "Controllers member (step 2
  of 2)", "Delegated by …"). Only they get the email, and reminders restart at each
  step.
* **Rejecting** at any step returns the report to the employee; on resubmit, approval
  starts again from step 1. The report is *Approved* (and sent to NetSuite) after the
  last step.
* **Visibility:** people named in a chain can open the report before their turn.
  Delegation, the audit trail and the integration log work per step.
* **Where to see the chain:** each report shows its chain (step, status, who approved,
  on whose behalf). The API returns it as `approval_chain`.
* **Tools:**
  * **"Which rule applies?" tester:** on the Approval rules page, pick an employee,
    type and amount to see the rule and the people who would approve.
  * **Shadowed-rule warning:** a rule that can never match, because a rule above it
    catches the same reports, is flagged.
  * **Validation:** a rule must have at least one step.
  * **History:** every change to rules, steps and groups is kept in the history.

#### Out of office and reminders
* **Out of office:** an approver can name a delegate for a date range (*Approvals → Out
  of office*, or `POST /api/v1/delegations/`). While it is active, the delegate sees and
  can approve what is waiting for the approver. The approval is recorded as "Rina Staff
  on behalf of Alex Manager", and the approver can still approve too.
* **Your own reports:** nobody can approve their own report, including as a delegate.
* **What people see:** the approval queue shows each approver *why* they can approve and
  how long each report has been waiting. Employees see who their report is waiting for.
* **Reminders:** approvers get an email when a report has been waiting at their step for
  `APPROVAL_REMINDER_DAYS` (default 3) days, repeated every 3 days.

#### Approving from the e-mail and several at once
* **From the e-mail:** each approver's "needs your approval" and reminder e-mails have
  personal **Approve** and **Reject** buttons, so approvers who rarely log in can decide
  straight from their inbox.
  * A button opens a page showing the report (lines, total, policy warnings). The action
    happens only when they press **Approve** there, or **Reject** with a reason, so e-mail
    scanners that open links approve nothing.
  * The link is signed for that person, that report and that approval step. It works for
    `EMAIL_ACTION_DAYS` days (default 7), and stops working as soon as the report moves on
    (approved, returned, next step, resubmitted).
  * The usual rules still apply when the button is pressed: nobody approves their own
    report, out-of-office delegates can use their own links, and so on.
  * No login is needed: the link itself identifies the approver.
* **Several at once:** on **Approvals**, tick reports (or all on the page) and click
  **Approve selected**, or type one reason and click **Reject selected**.
  * Each report is checked on its own; the page lists what was done and what could not be.
  * API: `POST /reports/bulk-approve/` and `POST /reports/bulk-reject/` with `ids`
    (and `reason`), returning a result per report.

### Communication (comments)
Every report has a **Communication** section, like NetSuite's Communication subtab.
* **Who can comment:** everyone who can open the report, i.e. the employee, their expense
  delegates, approvers and Finance. They can ask questions and answer them.
* **Who is told:** a new comment is e-mailed to the employee, the delegate who entered the
  report, the current approvers, whoever approved it and everyone who commented before,
  except its author.
* **Tag people (@):** type `@` and a few letters of a name or e-mail address, then pick the person
  (arrow keys and Enter, or click). Only people who can open the report are offered: the employee
  and their delegates, the supervisor chain, approvers, Finance and anyone whose role sees every
  report. A tagged person gets their own e-mail ("… mentioned you on …") and follows the
  conversation from then on. Tags are highlighted in the comment.
* **Reply:** *Reply* under a comment answers it; replies are shown under it, one level deep. A
  reply is e-mailed like a comment ("… replied").
* Comments are kept as written (no editing or deleting), next to the report's history.
* API: `GET` / `POST /reports/{id}/comments/` (with `parent` to reply and `mentions` with the ids of
  the tagged people, written as `@Name` in the text) and `GET /reports/{id}/comments/people/` (who can
  be tagged).

### Email notifications
Emails are sent by the background worker, so a slow mail server never delays a page.
Each email has a plain-text and an HTML version with a link to the report.

| Event | Sent to |
|---|---|
| Report submitted | the approver and any active delegates (see [Who approves](#who-approves)), one e-mail each with personal Approve / Reject buttons |
| Still pending after `APPROVAL_REMINDER_DAYS` | the same people, repeated every N days |
| Approved / returned (with the reason) | the employee |
| Paid / payment reversed (reported by NetSuite) | the employee |
| New comment | everyone involved in the report except its author (see [Communication](#communication-comments)) |
| Tagged in a comment (@) | the tagged person (instead of the general comment e-mail) |
| Cash Advance not settled after the *Remind after* days | the employee and their delegate; the last reminder also goes to their supervisor |

* **Setup:** set `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`,
  `DEFAULT_FROM_EMAIL` and `PORTAL_BASE_URL` (used for links). Any SMTP service works,
  such as Microsoft 365, Google Workspace, Amazon SES, SendGrid or Mailgun.
* **Development:** emails are printed to the console.
* **Switching off:** set `EMAIL_NOTIFICATIONS=false`.
* **No duplicates:** a repeated status message from NetSuite does not send a second
  email.
* **Language:** each e-mail is in the recipient's language (see [Languages](#languages-english-bahasa-indonesia)).
* **Bounces and spam complaints:** point your mail provider's bounce webhook to
  `https://claimbucket.com/webhooks/email/<provider>/<EMAIL_WEBHOOK_TOKEN>/`, where `<provider>` is
  `postmark`, `sendgrid`, `mailgun` or `ses` (Amazon SES through an SNS HTTPS subscription; it is
  confirmed automatically). Set `EMAIL_WEBHOOK_TOKEN` to a long random value.
  * Hard bounces and complaints put the address on a **suppression list**: ClaimBucket stops
    e-mailing it (protects your sending reputation). Soft bounces are ignored.
  * The person sees a banner; *Setup → Users* marks the address "(bounces)"; on a report waiting
    for them, the approval chain says they are not notified (approvals still appear under
    *Approvals*).
  * *Account settings → E-mail delivery* lists this account's bounced addresses; an administrator
    clears one once it is fixed. The system owner sees all of them in the Django admin
    (*E-mail suppressions*).

### Multi-subsidiary employees
* The portal links **every** NetSuite employee record with the same email address to
  the same portal login.
  * If a person's records use different emails, set the *User* field on the extra
    records in **Setup → Employees** (the *Portal login* field). Manual links are kept on
    the next sync.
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
Like NetSuite, each **role** has a **Restrictions** tab (*Setup → Roles → Restrictions*)
that decides which of **other people's** expense reports it sees:

| Restriction | Sees |
|---|---|
| **None** | every report in the account |
| **Own and unassigned** | reports in the user's own department / class / location, plus reports where that segment is empty |
| **Own and segment's subordinates** | reports in the user's own segment **and every segment below it** (e.g. Sales → Sales East, Sales West) |
| **Own and employee's subordinates** | reports of everyone below the user in the NetSuite **supervisor** hierarchy, at any depth |

* **Restrict by** (for the two segment options): tick Department, Class and/or Location.
  "Own" is the value on the user's employee record(s); with several ticked, a report must
  match each of them. The segment tree comes from NetSuite's parent field (*Subdepartment
  of*, …), pulled with the reference data and shown as *Parent* under *NetSuite data*.
* **Always visible, whatever the restriction:** your own reports (every subsidiary),
  reports you enter as an expense delegate, and reports you are asked to approve or
  have approved.
* **Which restriction applies:** the role you are working in. Members without a role
  (*Employee*) get *own and employee's subordinates*; *Administrator* gets *None*. In
  background jobs, everything a person's roles allow applies.
* **Visibility is not approval:** approving follows the approval rules and the Finance
  group only.
* Upgrading: roles that had the former *view all expense reports* permission (or *push to
  NetSuite*) become *None*; other roles keep *own and employee's subordinates*.

* Drafts stay private to their author until they are submitted.
* The supervisor hierarchy is followed **record by record**, as NetSuite defines it. For a
  person with records in several subsidiaries, each record's own supervisor decides
  who sees the reports filed under that record. Loops in the supervisor data are
  handled safely.
* One rule (`expenses.services.visible_reports`) is used for the report page, receipt
  downloads, approve and reject. A report the user may not see returns *404 Not Found*.
* Receipts are never served as plain files. They can only be downloaded through the
  portal, which checks access first. In production, do **not** expose `MEDIA_ROOT`
  through the web server.
* The Django admin (`/admin`) is not restricted by roles; only superusers (the system
  owner) can open it.

### When a transaction is deleted in NetSuite
If accounting finds a problem with an approved report, they **delete the expense
report in NetSuite**. The portal then routes it back to the employee:

1. **Internal ID is the proof of creation:** a push only counts as successful when
   NetSuite returns the new transaction's internal ID. The portal saves it on the
   report. Without one, the push is recorded as failed.
2. **Deletion notice:** when a portal-created expense report is deleted, the
   `customscript_exp_portal_er_ue.js` User Event script (deployed on **Expense Report**)
   calls `POST /api/v1/netsuite/expense-report-deleted/`. The portal then:
   * clears the NetSuite internal ID and document number;
   * marks the report *Deleted in NetSuite*, recording who deleted it and when;
   * does **not** re-send it, neither automatically nor through Finance's "Send" button;
   * gives it a new external ID for the transaction that will replace it.
3. **Last approver reminded:** the last approver gets an email right away, and again
   every `APPROVAL_REMINDER_DAYS` until the report is rejected. The report also appears
   under **Needs action** on their approval queue. If that person's login is no longer
   active, the reminder goes to whoever may approve the report now.
4. **Reject:** an approved report **without a NetSuite internal ID** can be rejected by
   its approver (or Finance). This covers deleted transactions and pushes that failed.
   It goes back to the employee as Draft with the reason.
5. **Re-approval creates a new transaction:** the employee corrects and resubmits it.
   After approval, the portal creates a **new** NetSuite transaction.

Paid reports cannot be deleted or rejected; the endpoint answers *409*. Every step is
in the report's history and in the integration logs on both sides.

Setup in NetSuite: upload `customscript_exp_portal_er_ue.js` (next to
`exp_portal_log_lib.js`) as a User Event script, deploy it on **Expense Report**, and
set the parameter `custscript_exp_portal_deleted_url` to
`https://<portal>/api/v1/netsuite/expense-report-deleted/`. Allow the same API Secret
(`custsecret_exp_portal_inbound_token`) for it.

### Payment status from NetSuite
The **Paid** status comes from NetSuite. When a bill payment pays an expense report
that the portal created, NetSuite calls the portal:

```
POST /api/v1/netsuite/expense-report-status/
Authorization: Api-Key <the account's inbound key>
{ "ns_internal_id": "1234", "external_id": "EXPPORTAL-<uuid>", "status": "paid",
  "paid_date": "2026-12-05", "payment_reference": "BILLPMT-0042", "ns_status": "Paid In Full" }
```

* **Allowed changes:** `status` can only be `paid` (Approved → Paid) or `approved`
  (Paid → Approved, when the payment is deleted, voided, or no longer applied to the
  report). Anything else returns
  *409 Conflict*. For example, NetSuite cannot mark a report Paid while it is still
  Pending Approval in the portal.
* **Retries are safe:** repeated calls return `changed: false`. Every change is written
  to the integration log.
* **Separate key per account:** the key also tells the portal **which account** is
  calling (only its hash is stored). It works only on the NetSuite endpoints, and portal
  logins cannot call them.

Setup:
1. On *Setup → NetSuite connection*, click **Create key** and copy it (it is shown
   once). The page also shows the two URLs to use below. Until a key exists, the
   endpoints refuse every call for that account.
2. In NetSuite, create an **API Secret** (Setup → Company → API Secrets) with the ID
   `custsecret_exp_portal_inbound_token`, the same value, and allow it for the script
   in the next step.
3. Upload `netsuite_scripts/customscript_exp_portal_payment_ue.js` as a **User Event
   script** and deploy it on **Bill Payment**.
   * Set the script parameter `custscript_exp_portal_status_url` (Free-Form Text) to
     `https://<portal>/api/v1/netsuite/expense-report-status/`.
4. Test in a sandbox. Pay an expense report one at a time and through *Pay Bills*, then
   void the payment, and check the portal after each step.
   * The script uses the standard apply-sublist field ids (`apply`, `doc`) and the
     expense report status code `I` (*Paid In Full*). Confirm them in your account's
     Records Browser.
   * A partial payment leaves the report *Approved*.

### Audit trail
Every change is recorded with `django-simple-history`: who, when, from where, why, and each
changed field with its old and new value.

* **What's audited:** expense reports, lines and approval steps; approval rules, steps and groups;
  category limits, budgets, the cash advance policy, mileage and per diem rates; custom fields and
  their list options; document numbering; saved searches; out-of-office delegations; corporate cards
  and card transactions; recurring reports; **roles** (with their permissions), **users** (access,
  administrator, roles given); **single sign-on** settings; **account settings** (security policy,
  language, plan) and the **NetSuite connection**. Secrets (keys, tokens, the SSO client secret) are
  never copied into the history; the account logo isn't either.
* **Why:** "Submitted for approval", "Approved on behalf of …", "Returned to the employee",
  "Posted to NetSuite as …", "NetSuite: paid"…
* **Who and from where:** the person for changes made in the browser or through the API; *System*
  for NetSuite, background jobs and commands. Each change also records its source: **Web**, **API**
  (mobile app), **Background job** or **System**; the report history marks API and job changes.
* **Where to see it:**
  * the *History* section on each report, for everyone who can open the report;
  * the *History* on Setup records;
  * **Setup → Deleted records** (below);
  * `GET /api/v1/reports/{id}/history/`; *History* in `/admin`.

### Deleted records
**Setup → Deleted records**, like NetSuite's *Deleted Record* search: every record deleted in the
account, newest first.

* Columns: when, record type, record (document number, name), deleted by, from (Web, API, Background
  job, System) and what was deleted with it. Filters: record type, person (or *System*), date range.
  **Export CSV** exports the filtered list.
* Lines, approval steps and list options deleted together with their report, rule or custom field
  are listed under it (e.g. "2 parts"), not as rows of their own; a line removed from a draft on its
  own is its own row.
* Opening a row shows **every value the record had when it was deleted**, what was deleted with it,
  and the record's full history before that.
* Who can see it: account administrators, and any role with the permission **Deleted records: View**
  (Setup → Roles → Permissions → Setup), e.g. for auditors or Finance.
* Records are not restored from here: the values are there to re-enter anything that was deleted by
  mistake. Setup data is normally made inactive rather than deleted.

### Retention
| Data | Kept |
|---|---|
| Records, their audit history and deleted records | for the life of the account |
| Integration logs | `INTEGRATION_LOG_RETENTION_DAYS` (default 180 days) |
| Sign-in attempts | `LOGIN_ATTEMPT_RETENTION_DAYS` (default 90 days) |
| Data exports | `EXPORT_KEEP_DAYS` (default 7 days) |
| Everything of an account, including its history | until the system owner deletes the account permanently |

Personal data in deleted records stays in the history until the account is deleted; say so in your
privacy policy.

### Integration logs (both directions)
Every call between the portal and NetSuite is logged on **both** sides with the same
information: date/time, direction, activity name, endpoint, record ID(s), the payload
sent, and the response.

**Portal side – `IntegrationLog` table**
* **What's logged:** every call the portal makes to NetSuite, plus every call NetSuite
  makes to the portal, including rejected ones (wrong key, invalid data, conflicts).
  * Outbound calls go through the HTTP client, so nothing is missed: pulling reference
    data, pushing an expense report, reading its document number, uploading receipts,
    and fetching OAuth tokens.
* **Where to see it:**
  * the *NetSuite integration* page, with filters for direction and failed calls;
  * each report's page, for Finance;
  * `/admin` (read-only);
  * the API at `GET /api/v1/integration/logs/` (Finance only).
* **Never stored:** API keys, OAuth assertions, tokens and receipt file contents.
  Receipts appear as `<N characters omitted>`.
* **Failed pulls are kept:** network calls run outside database transactions, so a
  failed pull still leaves its log rows.
* **Retention:** `python manage.py purge_integration_logs` deletes rows older than
  `INTEGRATION_LOG_RETENTION_DAYS` (default 180). Schedule it daily.

**NetSuite side – custom record *ClaimBucket Integration Log***
(`customrecord_exp_portal_log`)
* **Fields:** Date/Time, Direction, Activity, HTTP Method, Endpoint, Record Type,
  Record ID, Portal Record ID, Payload, Response Code, Response Body, Success, Error,
  Duration.
* **Definition:** `netsuite_scripts/objects/customrecord_exp_portal_log.xml` (SDF).
  Deploy it with your SDF project, or create the record by hand with these field IDs.
  Run `suitecloud project:validate` first.
* **Logging library:** `netsuite_scripts/exp_portal_log_lib.js` sends each call to the
  portal and writes the log record. Logging never throws, so a logging problem can't
  block a payment.
* **Setup:** upload the library to the same File Cabinet folder as
  `customscript_exp_portal_payment_ue.js`. Any future script that pushes to the portal
  should use `portalLog.post(...)` so it is logged the same way.
* **Access:** the integration role, and anyone reviewing the log, needs permission on
  the custom record. Plan a saved search or a scheduled cleanup to keep its size in
  check.

### 3. Background jobs and schedules
Background work runs in a separate **worker** process (`python manage.py qcluster`, or
the Docker `worker` role). The job queue lives in the same PostgreSQL database, so no
Redis is needed.

* **On approval,** the push to NetSuite is queued and the approver gets an instant
  response. If the push fails, it is recorded on the report and in the integration
  log, then retried.
* **Per account:** a queued job runs for the account it was queued in; each scheduled
  job runs once for every active account (one account's failure does not stop the
  others).
* **Schedules** are created by `python manage.py setup_schedules`, which the Docker
  `release` role runs on every deploy:

  | Job | When |
  |---|---|
  | Retry failed NetSuite pushes (up to `NETSUITE_MAX_PUSH_ATTEMPTS`, default 5) | every 15 minutes |
  | Refresh reference data from NetSuite | daily 02:00 |
  | Purge old integration logs | daily 03:30 |
  | Approval reminders | daily 07:00 |
  | Settlement reminders | daily 07:15 |
  | Record usage | daily 03:45 |
  | Purge old sign-in attempts / expired data exports | daily 03:50 / 03:55 |
  | Check operations (worker heartbeat, owner alerts) | every 10 minutes |
  | Create recurring reports | daily 05:30 |

  You can see them, and every job run, in `/admin` under *Django Q*.
* **Development:** while `DJANGO_DEBUG` is true, jobs run immediately inside the web
  process (`TASKS_SYNC`), so the demo works without a worker.
* **Without a worker,** you can still use cron with the management commands
  `push_expense_reports`, `sync_netsuite_reference` and `purge_integration_logs`.

## Security: two-factor authentication and password rules
* **Two-factor authentication (per person):** *user menu → Security & language → Set up two-factor
  authentication*.
  * Scan the QR code with any authenticator app (Google Authenticator, Microsoft
    Authenticator, 1Password…), enter a code, and save the 10 single-use **recovery codes**.
  * From then on every sign-in asks for a code after the password, in the portal and in the
    API (`otp` on `POST /auth/token/`).
  * A code works once. After 5 wrong codes the person signs in again from the start.
* **Account rules** (*Setup → Account settings → Security*, administrators):

  | Setting | Effect |
  |---|---|
  | Require two-factor authentication | Everyone working in the account must use it. People without it are sent to set it up before anything else, and the API refuses them. An administrator must set it up for themselves first |
  | Minimum password length | At least 8 |
  | Require upper and lower case and a digit | For new passwords |
  | Log out after (minutes of inactivity) | Ends idle sessions |

  People who work in several accounts get the **strictest** password rules among them. Turning
  two-factor off is refused while an account they work in requires it.
* **Passwords:** everyone can change theirs on *Security*. *Forgot your password?* on the sign-in
  page e-mails a link to set a new one; the page never says whether an address exists.
  Links work for `PASSWORD_LINK_DAYS` days (default 14) and only once.

### Sign-in protection (lockout)
* After **5 failed sign-ins** for one e-mail address within 15 minutes, that address is blocked
  for 15 minutes, even with the right password. Wrong two-factor codes count too.
* After **30 failures from one IP address** in the same window, that IP is blocked (password
  spraying across many logins).
* It works the same in the portal, the Django admin and the API, and for addresses that have no
  login (so it reveals nothing about which logins exist). A successful sign-in clears the count.
* The system owner sees every attempt in the Django admin (**Login attempts**: e-mail, IP,
  web/code/SSO, result) and can **unlock** selected addresses. Attempts are kept 90 days.
* Settings: `LOGIN_MAX_FAILURES`, `LOGIN_IP_MAX_FAILURES`, `LOGIN_LOCKOUT_MINUTES`,
  `LOGIN_ATTEMPT_RETENTION_DAYS`. Behind a load balancer the client IP is read from
  `X-Forwarded-For` (`NUM_PROXIES`, default 1 in production).

### Single sign-on (Microsoft Entra ID, Google Workspace, Okta)
*Setup → Account settings → Single sign-on* (account administrators). Any OpenID Connect provider
works (Keycloak too).
1. In the provider, register ClaimBucket as a **web application** with the redirect URI shown on
   the page (`https://claimbucket.com/accounts/sso/callback/`). Copy the client ID and secret.
2. In ClaimBucket enter the issuer URL, client ID, client secret and your **e-mail domains**:

   | Provider | Issuer URL |
   |---|---|
   | Microsoft Entra ID | `https://login.microsoftonline.com/<directory (tenant) ID>/v2.0` |
   | Google Workspace | `https://accounts.google.com` (e-mail domain required) |
   | Okta | `https://<your-org>.okta.com` (or your authorization server) |

3. People click **Sign in with single sign-on** and enter their work e-mail; ClaimBucket finds the
   account by its domains (or by membership) and sends them to the provider.

* People are matched by **e-mail address**. With *Create logins for employees*, an active
  NetSuite employee who signs in for the first time gets a login automatically (within the
  plan's user limit).
* The provider's own MFA applies: ClaimBucket's two-factor step is skipped for SSO sessions.
* **Require single sign-on:** everyone except account administrators must come through the
  provider (administrators keep their password, so a provider outage cannot lock everyone out).
  The API then refuses password tokens for them; the app signs in with single sign-on (see the
  REST API section).
* Security: authorization code flow with PKCE, state and nonce; the ID token's signature
  (provider's published keys), issuer, audience and expiry are verified; unverified e-mails are
  refused. The client secret is stored encrypted.

### Languages (English, Bahasa Indonesia)
* Each person picks a language on *user menu → Security & language*; otherwise the account's
  **default language** (*Setup → Account settings*), otherwise the browser's. The sign-in page
  has a language switcher.
* E-mails (notifications, approval requests, invitations, password resets) go out in each
  recipient's language.
* Dates and amounts follow the language: `1,234.50` and `Dec. 1, 2026` in English,
  `1.234,50` and `1 Des. 2026` in Indonesian, unless the subsidiary sets its own formats
  (below).
* **Date and amount formats per subsidiary** (*Setup → Company → Regional formats*, which
  opens the subsidiaries list; edit a subsidiary): a date format (`31/12/2026`, `12/31/2026`,
  `2026-12-31`, `31.12.2026`, `31-12-2026`, `31 Dec 2026`, `Dec 31, 2026`) and an amount format
  (`1,234.56`, `1.234,56`, `1 234,56`, `1'234.56`). Empty: the person's language decides. They
  apply to the pages of everyone working in that subsidiary, to the running totals on the report
  form, and to e-mails about that subsidiary's reports (whatever the recipient works in). Input is
  not affected: dates use the date picker, amounts are typed with a dot. The demo's Indonesia
  Operations uses `31/12/2026` and `1.234,56` (`expenses/local_formats.py`).
* Translated: everything employees and approvers use (reports, approvals, team reports, out of
  office, saved search results, sign-in, security, e-mails, policy messages). Setup pages for
  administrators are in English for now. Data from NetSuite (names, categories, transaction
  types) is shown as it is in NetSuite.
* The demo's *Second Company* uses Indonesian as its default language.
* **Adding a language:** add it to `LANGUAGES` in `config/settings.py`, run
  `python manage.py makemessages -l <code>`, translate `locale/<code>/LC_MESSAGES/django.po`,
  then `python manage.py compilemessages` and commit both files.

### Content Security Policy
Every page carries a strict **Content Security Policy**: the browser runs only ClaimBucket's own
scripts (inline scripts need the page's random nonce), loads nothing from other sites and
cannot be framed. A script injected into a page through user data would not run. Violations are
logged (`/csp-report/`). `CSP_REPORT_ONLY=true` reports without blocking (useful after a
change); `CSP_EXTRA_IMG_SRC` allows extra image hosts.

## Getting started (new accounts)
**Setup → Getting started** guides a new account's administrator. Each step is ticked by itself
once the data shows it is done:
1. Name, logo and time zone.
2. Connect NetSuite (out of demo mode).
3. Pull the data.
4. Finance approval group with members.
5. Logins for employees.
6. Recommended: approval rules, document numbering, expense policy, security.

* Until the required steps are done, administrators see a banner and a counter (e.g. *4/5*) in the menu.
* **Invite everyone without a login:**
  * every active NetSuite employee with an e-mail address and no login gets one, plus an
    invitation e-mail with a link to set a password;
  * people who already have a login (from another account) get access with it and an e-mail
    saying so;
  * the plan's user limit is respected.

## Plans and usage (system owner)
In the **Django admin** (system owner only):
* **Plans:** name, monthly price and currency, included users, price per extra user, and an
  optional user limit.
* **Accounts:** a plan and an optional trial end date. The list shows members, active users and
  the estimated bill this month. Opening an account shows its usage month by month.
* **Usage by month:** every account's figures per month (active users, members, reports
  created, submitted, approved and posted to NetSuite, plan, estimated bill), with
  **Export to CSV** for invoicing.
  * *Active users* are people who worked in that account that month: entered, submitted,
    approved or commented on a report there, or opened the account.
  * Estimated bill = monthly price + active users above the included number × price per extra
    user.
  * Usage is recorded by the daily job *Record usage* (03:45). Run it any time with
    `python manage.py record_usage [--account slug] [--month YYYY-MM]`, or with the action on
    the accounts list.
* **User limit:** adding users (Setup → Users) or inviting employees beyond the plan's limit is
  refused with a message.
* Account administrators see their plan, users and this month's usage, read-only, at the
  bottom of *Account settings*.
* The demo has three plans (Starter, Business, Enterprise): *Demo Company* is on Business,
  *Second Company* on a Starter trial.

## Leaving: data export and account deletion
* **Export all data** (*Setup → Account settings*, account administrators; or the system owner's
  *Export all data* action on the accounts list): a zip prepared in the background with
  * one CSV file per record type (reports, lines, approval steps, comments, employees, setup,
    integration logs…), secrets left out;
  * `users.csv` (e-mail and name of everyone with access);
  * every receipt and return proof, in a folder per report number;
  * a README describing the files.
  It can be downloaded on *Account settings* for `EXPORT_KEEP_DAYS` days (default 7), then it is
  deleted by the daily job.
* **Delete permanently** (system owner only, Django admin → Accounts → *Delete permanently…*):
  1. Untick *Active* on the account first (people lose access immediately).
  2. Export the data if the customer may need it.
  3. Run the action: the page lists what will be deleted; type the account ID to confirm.

  Deleted: every record of the account and its audit history, receipts and other stored files,
  the NetSuite connection, usage and exports, and the logins that belong to no other account.
  Transactions already posted to NetSuite stay in NetSuite. It cannot be undone.

## Accounts (multi-tenant)
One installation serves many client accounts. Each account has its own users, roles,
NetSuite connection, reference data, approval rules, limits, reports and logs, all in
one database.

**Isolation.** Every account-owned row carries its account. Each request, API call,
background job and command runs for exactly one active account, and the data layer
(`tenants/scoping.py`) only returns that account's rows. Code that queries without an
active account fails with `NoActiveTenant` instead of seeing other accounts' data.
The tests in `tenants/tests.py` check this for pages, the API, pickers, jobs and the
NetSuite callbacks.

**Logins (like NetSuite).** One login per **e-mail address** (case-insensitive,
unique). A person who works for several accounts, or has several roles, uses the same
login. They pick a **account and role** after logging in (default: the one they used
last) and switch with **Change role** in the sidebar.

* **Permissions come from the active role only.** Working as *Clerk* gives the Clerk's
  permissions, even if the same person also has *Finance*. Background jobs, and checks
  about *other* people (who to notify, who may approve), use all of that person's roles
  in the account.
* **Roles belong to an account** (*Setup → Roles*). A role in one account grants
  nothing in another.
* **Account administrator** (*Setup → Users*, tick *Account administrator*): every
  permission in that account, including users, roles and the NetSuite connection.
* **System owner** (a Django superuser, i.e. you): the only one who creates, changes and
  deactivates accounts, in the **Django admin** (there is no account page in the portal).
  A superuser can also open any account as its administrator.
* **Shared logins are protected:** an account can give an existing login access, but
  cannot change its name, e-mail or password; the person manages those.
* **API:** `GET /me/` lists `roles`. Send one as the header `X-Role: <key>` to choose
  the account and role (default: the last one used).

**Accounts and subsidiaries.** An account is one customer and their **NetSuite
account**; its subsidiaries come from that NetSuite account (OneWorld), so every
subsidiary, like every other record, belongs to exactly one account. The account is set
automatically from the account you are working in and never changes; it is shown on
Setup pages (header) and in the Django admin (read-only column and field).

**Header and switching (like NetSuite).** The top bar shows the application logo, then
the active account's **logo and name** (with *Demo* for simulated NetSuite or *SB* for a
sandbox account). Your name sits at the top right; hover it (or tap it) for **Log out**,
**View my roles**, the roles in this account (✓ = current) and **Switch to another
account** (which opens in your last role there). The side menu collapses to icons with
the menu button or *Collapse menu* (remembered per browser); on phones it slides in.

**Account settings** (*Setup → Account settings*, account administrators): name, logo
(PNG/JPG/WebP, resized to 256 px and stored in the database) and time zone.

**Time zone per account** (*Setup → Account settings* or the Django admin, e.g. `Asia/Jakarta`): pages, report
dates, "today" in policy checks and scheduled jobs use it. Empty: `DJANGO_TIME_ZONE`.

**Each account's NetSuite** is configured on *Setup → NetSuite connection*: sign-in mode,
account, keys (encrypted), behaviour, receipt RESTlet, and the key NetSuite uses to
call back. Jobs and commands run per account (`--account <slug>`, default all).

**Creating an account:** Django admin → *Accounts* → *Add* (with its first administrator's
e-mail), or `python manage.py create_account "Acme Indonesia" --admin-email
it@acme.example`. Accounts cannot be deleted, only deactivated, so their data and history stay. New accounts start in demo mode with a Finance approval group.

**Encryption key (production).** Generate one and set `FIELD_ENCRYPTION_KEYS`:
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```
Several comma-separated keys allow rotation (the first encrypts, all decrypt). Without
it, saving NetSuite secrets is refused (in `DEBUG` and tests a key derived from
`DJANGO_SECRET_KEY` is used). Losing the key means re-entering every account's secrets.

**Upgrading a single-account installation.** `python manage.py migrate` moves
everything into a first account (named by `FIRST_ACCOUNT_NAME`, default *My company*):

* every login becomes a member, and superusers become its administrators;
* Django groups become account roles with the same permissions;
* `NETSUITE_*` values in `.env` become its NetSuite connection, including the private
  key file's content (encrypted) and the inbound key (hashed).

After that, the `NETSUITE_*` connection settings in `.env` are no longer read; the
product-wide ones (`NETSUITE_FIELDS`, transaction type record, retry count) still are.
Logins become e-mail based, so make sure everyone has an e-mail address; a username
without "@" still works for a break-glass administrator.

## Setup (administration in the portal)
Administrators work in the portal, not in the Django admin. After signing in, everyone lands on
the **Dashboard**, which is the first item of the left menu. Then:

* **Expense:** My reports, Approvals, Team reports, Card transactions, Recurring reports, Out of
  office (everyone; items of features that are turned off are left out).
* **Searches:** saved searches and the ones pinned to the menu.
* **Setup** (the active account), in collapsible groups like NetSuite's Setup menu; the group of
  the page you are on is open, and the menu remembers which other groups you opened. **Setup
  manager** shows every group and page on one page.

| Group | Pages |
|---|---|
| Company | Getting started, Account settings, Enable features, Regional formats (date and amount format per subsidiary) |
| Users and roles | Users, Roles, Employees, Deleted records |
| Approvals | Approval rules, Approval groups, Out-of-office delegations |
| Expense policies | Expense categories, Category limits, Budgets, Mileage and per diem, Cash advance policy |
| Corporate cards | Corporate cards, Card transactions |
| Customization | Custom fields, Document numbering |
| NetSuite integration | NetSuite connection, NetSuite data (subsidiaries, departments, classes, locations, currencies, transaction types, accounting periods, exchange rates), NetSuite integration / Integration log |

Expense report pages (new, view, edit) have **List** (my reports) and **Search** (saved
searches) links at the top right, like NetSuite.

### Enable features
*Setup → Company → Enable features* (account administrators) turns optional features on or off
for the account, grouped like NetSuite's *Enable Features* page. Everything is on by default; the
choice is stored on the account (`Tenant.features`, with history) and read with
`tenants.features.enabled("key")`.

| Group | Feature | When it is off |
|---|---|---|
| Classifications | Departments, Classes, Locations | Not shown on reports or forms, left empty on new and edited reports, not sent to NetSuite, not used by role restrictions; approval rules, limits and budgets that name one no longer match; its Setup tab is closed |
| Transactions | Petty cash, Cash advances | The type cannot be chosen (web and API); drafts keep their type; paid advances can still be settled; the cash advance policy and its reminders stop |
| Expenses | Corporate cards | Card pages, Setup pages and the API answer 404 |
| | Mileage and per diem | No rate column on expense lines; the API refuses `allowance_rate` |
| | Recurring reports | No *Repeat monthly*, the pages answer 404, the daily job creates nothing |
| | Expense delegates | People enter and see only their own reports (the delegates field is hidden on employees) |
| Approvals and controls | Approval routing | A submitted report is approved at once and sent to NetSuite; reports already pending can still be decided; rules, groups, out of office and reminders are closed |
| | Approve from e-mail (needs approval routing) | No Approve / Reject buttons in e-mails; old links show a message |
| | Budgets | No budget checks, no Budgets page or dashboard table |
| Collaboration and analytics | Comments | No Communication section; the API answers 404 |
| | Saved searches | No Searches menu; the pages and the API answer 404 |

Turning a feature off keeps its records; they apply again when it is turned back on. The page shows
what is still in use (e.g. reports pending approval) next to each feature. The mobile app reads
the flags from `GET /me/` (`features`).

**Permissions decide what is shown.** A Setup item appears when the user holds *any*
permission on it (view, add, change or delete), and the Setup group appears when at least
one item does. On the page:

| Permission | Allows |
|---|---|
| any | open the list and the records (read-only with *view* alone) |
| add | *New …* |
| change | save changes |
| delete | delete (records still in use are refused: deactivate them instead) |

* **Roles** belong to the company: a name plus a permission grid (view / add / change /
  delete per area in Transactions / Lists / Setup tabs, plus *push to NetSuite*) and a
  **Restrictions** tab (see [Who can see what](#who-can-see-what)). People get
  roles on the **Users** page (by e-mail address), which also sets the *Account
  administrator* flag and, for a login used by this account only, the password.
* **No privilege escalation:** someone who is not an administrator can only grant
  permissions they hold themselves (in the role they are working in), can only assign
  roles made of those, cannot make administrators and cannot edit administrators. Permissions they cannot see on
  a role are kept as they are.
* **NetSuite data** is read-only: it comes from the reference-data refresh. Expense
  categories allow only the portal's *receipt required* rule; employees only the
  *Portal login* link and *Expense delegates*; subsidiaries, departments, classes and
  locations only their *Document number prefix* (see [Document numbering](#document-numbering)).
  Subsidiaries, departments, classes and locations are listed as a **tree**, like NetSuite:
  each child right under its parent, indented one step per level (search keeps the
  indentation). Parents come from NetSuite at every refresh. Department, class and location
  checklists (category limits) and dropdowns (approval rules) are indented the same way.
* Changes keep a **history** (who, when), shown at the bottom of each record.
* The **Django admin** (`/admin/`) is the system owner's tool: only **superusers** can open
  it (a "staff" flag alone is not enough), and only they see its link at the bottom of
  the menu. Accounts are managed there. For other records it shows the account you are
  working in.

## Expense delegates (entering on behalf)
An employee's **expense delegates** can enter, edit and submit expense reports for them,
for example an assistant entering for a manager. Set them in **Setup → Employees →
Expense delegates** (one or more people with access to the account).

Example: on *Fakhri Hilmi*'s employee record, *Damar Galih* is an expense delegate. Damar's
**New report** form then has an **Employee** choice: himself or Fakhri (or anyone else who
made him their delegate). *My reports* shows all of their reports, with an **Employee**
filter when he enters for others.

* **The report is Fakhri's:** his subsidiary, department, class and location, his approval
  chain and his reimbursement. It records **Entered by Damar Galih** (report page, list,
  API `entered_by`, history).
* **Damar** sees Fakhri's reports in *My reports*, can edit drafts, submit, create Cash
  Advance settlements, and gets the status e-mails (approved, returned, paid) with Fakhri.
* **Damar never approves a report he entered**, even when an approval rule names him; the
  step then goes to the next available approver (or the Finance group).
* Removing the delegate removes that access at once. Fakhri keeps full access to his own
  reports.
* **API:** `GET /me/` → `can_enter_for` lists the employee records the user may enter for;
  pass one as `employee` on `POST /reports/`.

## Custom fields
Each account can add its own fields to expense reports, without code changes:
**Setup → Custom fields → New custom field** (permission: custom fields).

| Setting | Meaning |
|---|---|
| Where | **Header** (once per report) or **Line** (a column in the expense sublist) |
| Label / key | What people see / the internal name (from the label; cannot change later) |
| Type | Text, Number, Date, Checkbox, **List** (options typed on the same page) or **List from NetSuite** |
| NetSuite field | Where the value goes: `custbody_…` (header) or `custcol_…` (line). Empty = portal only |
| NetSuite list or record | For *List from NetSuite*: the `customlist_…` / `customrecord_…` the options come from |
| Required, default, help text, order | As they say. Tick *Required* when the field is mandatory in NetSuite |
| Transaction types | Only for these types (e.g. only Cash Advance); empty = all |
| Active | Untick to hide the field; values already entered are kept |

* **Picking the NetSuite field:** the box suggests the account's custom fields on Expense
  Report, read from NetSuite's REST metadata catalog (cached 10 minutes), with their
  type. The portal refuses a mapping whose types do not fit (e.g. a checkbox to a text
  field) and a header field mapped to a `custcol_` field. If NetSuite cannot be reached,
  type the ID from NetSuite's Records Browser.
* **NetSuite lists:** the options (internal ID + name) are read when the field is saved and
  with every reference-data refresh. Options made inactive or removed in NetSuite are
  hidden but kept, so old reports still read correctly (each list value is stored with
  its label).
* **Where they appear:** the report form (header fields under the segments, line fields as
  sublist columns, shown only for the transaction types they apply to), the report page,
  the API (`custom_fields` on reports and lines, definitions at `GET /custom-fields/`), and
  the NetSuite record on approval. A Cash Advance settlement copies the advance's values.
* **Checks:** the web form checks types, list options and required fields on save; the API
  checks types and options on save; **required fields are always checked on submit**, for
  every report and line the field applies to.
* **Guardrails:** once reports hold values, a field's key, where and type cannot change,
  and it cannot be deleted (deactivate it instead). Each account's fields are its own.
* **Verify in your account:** the metadata catalog is read from
  `GET /record/v1/metadata-catalog/expensereport` with `Accept: application/schema+json`;
  sublist fields come from the `expense` sublist's item schema.

## Document numbering
**Setup → Document numbering** sets how expense reports are numbered. Like NetSuite's
Auto-Generated Numbers, it has exactly **one row per document type**: **Cash Advance**,
**Petty Cash**, **Reimbursement** and **Settlement** (a settlement has its own numbering,
not the Cash Advance's). Rows are created with the account; they cannot be added or
deleted, only edited.

| Setting | Meaning |
|---|---|
| Use this numbering | Unticked (the default for a new account): reports of this type keep the portal reference `ER-00012` |
| Prefix | Text and parameters before the number, e.g. `RB/{subsidiary}/{yy}{mm}/` |
| Suffix | Text and parameters after the number, e.g. `/{department}` |
| Minimum digits | The number is padded with zeros, e.g. 4 → `0001` (it grows past that when needed) |

Parameters (in curly braces):

| Parameter | Value |
|---|---|
| `{subsidiary}` `{department}` `{class}` `{location}` | The record's **Document number prefix** (the report's segments, which follow the employee) |
| `{yyyy}` `{yy}` `{mm}` `{dd}` | Year (2026 / 26), month and day of the report date |

* **Checked as you type:** leaving the Prefix or Suffix field with an unknown parameter,
  e.g. `{dddd}`, shows "{dddd} is invalid. Valid parameters are: {subsidiary},
  {department}, {class}, {location}, {yyyy}, {yy}, {mm}, {dd}." The same check runs when
  saving. The page also shows an example number and when numbering restarts.
* **The parameters decide when numbering restarts at 1:**
  * `{yyyy}` or `{yy}`: every new year; `{mm}`: every month; `{dd}`: every day;
  * `{subsidiary}`, `{department}`, `{class}`, `{location}`: a separate sequence for
    each prefix value;
  * no parameter: never.
  * Example: `RB/{subsidiary}/{yy}/` gives `RB/ID/26/0001`, `RB/ID/26/0002`, … and
    `RB/PC/26/0001` for another subsidiary; `RB/ID/27/0001` in 2027.
* **Numbers never repeat.** Document types with the same prefix and suffix share a
  sequence. If a number already exists (e.g. `{mm}` without a year, or after changing
  the setup), the next free number is used.
* **When a report gets its number:** when it is first saved, like NetSuite (the new form
  shows *To Be Generated*). While a draft has never been submitted, it gets a new number
  if its type or date calls for another prefix or suffix. Once submitted, the number
  never changes.
* **Types not in use**, and reports created before a type was put in use, keep the portal
  reference `ER-00012`. Drafts never submitted get a number at their next save.
* **Document number prefix** is a field on subsidiaries, departments, classes and
  locations (Setup → NetSuite data → open a record):
  * **Subsidiaries and locations** take NetSuite's **Transaction Prefix** (`tranprefix`)
    at every refresh. Change it to override; the override is kept at the next refresh.
    Enter NetSuite's value again to follow NetSuite again. The list shows overridden
    prefixes with NetSuite's value.
  * **Departments and classes** have no such field in NetSuite: set the prefix in the
    portal.
  * A record without a prefix adds nothing to the number.
* **NetSuite's Transaction Number:** by default NetSuite numbers the expense report
  itself, and the portal shows both numbers. To post the portal's number as the
  transaction number, tick **Send the document number to NetSuite** on Setup → NetSuite
  connection. NetSuite must allow it: Setup → Company → Auto-Generated Numbers →
  Expense Report → *Allow Override*.
* The document number is the report's reference everywhere: lists, e-mails, receipts'
  file names in NetSuite, and `document_number` / `reference` in the API.

## Saved searches
Like NetSuite's saved searches: **Searches → Saved searches** in the left menu.

| Tab | What you set |
|---|---|
| Search type | **Expense report** (one row per report) or **Expense report line** (one row per line; the report's fields are available too) |
| Criteria | Rows of *field · condition · value*, all of which must match. Conditions follow the field: *contains / is / starts with*, *= / > / between…*, *on / before / within / is in this month…*, *any of / none of / any of, including children* (segments), *is empty*. *None of* also matches empty values, as in NetSuite |
| Results | Columns in order, with an optional custom label and a **summary type**: Group, Count, Sum, Minimum, Maximum, Average. With summaries you get one row per group and a total row. Sort by up to two fields |
| Audience | **Only me**, **Selected roles** or **Everyone in the account**, and **Show in the menu** |

* **Fields:**
  * number, dates, purpose, employee, entered by, approved by;
  * subsidiary, department, class and location;
  * currency, transaction type and *Type kind*, settlement;
  * status, total, *Pending with*, date paid, *Days since paid*, *Aging* (0–30 / 31–60 / 61–90 / over 90 days);
  * payment reference, settlement status;
  * NetSuite sync status, number, error and attempts;
  * the account's **custom fields**;
  * for lines: expense date, category, currency, amounts, exchange rate, memo, has receipt.
* **Results never show more than the person running the search may see.** Their role's
  restriction applies, whoever made the search, so sharing a search never shares data.
* **Running a search:**
  * click a row to open its report;
  * **Export CSV** exports every row;
  * **Save as** copies the search.
  * Summaries are calculated over at most 20,000 records (the page says so when the limit is reached).
* **Permissions** (role → Lists tab → *Saved searches*):
  * *Add* lets someone create their own private searches.
  * *Change* lets them edit every search and share searches with roles, everyone, or the menu, like NetSuite's *Publish Search*.
* **Ready-made:** every account starts with these four, which can be changed or deleted:

  | Search | Shows |
  |---|---|
  | Pending approval by approver | Pending reports per approver: count, total, oldest submission |
  | Spending by department this month | Approved and paid reports dated this month, per department and currency |
  | Failed NetSuite postings | Reports that could not be posted, with attempts and the error |
  | Cash Advance Aging | Paid Cash Advances not yet settled (no settlement, or one not approved yet), with days since payment and the aging bucket, oldest first |

* **API:** `GET /api/v1/saved-searches/` lists the searches you may run;
  `GET /api/v1/saved-searches/{id}/results/?page=` returns the columns, rows (with `report_id`),
  the total row and paging.

## Searching reports
*My reports*, *Approvals* and *Team reports* have a search bar:

* **Transaction number:** the document number (partial match, e.g. `RB/ID/26`), the
  portal reference (`ER-00012`, `er12` or `12`) or the NetSuite transaction number /
  internal ID (partial match, e.g. `EXP-77`).
* **Date from / Date to:** the report (transaction) date, both ends included.

The status and employee filters keep working with the search. The API takes the same
filters: `GET /reports/?number=&date_from=YYYY-MM-DD&date_to=YYYY-MM-DD`.

## Field mapping (portal → NetSuite `expenseReport`)

| Portal | NetSuite |
|---|---|
| Employee | `entity` |
| Date | `tranDate` |
| Purpose | `memo` |
| Subsidiary / Department / Class / Location | `subsidiary` / `department` / `class` / `location` |
| Report UUID | external ID (`EXPPORTAL-<uuid>`) |
| Document number | `tranId`, only with *Send the document number to NetSuite* (see [Document numbering](#document-numbering)) |
| Approval in portal | `supervisorApproval = true` (configurable) |
| Line date / category | `expense.items[].expenseDate` / `category` |
| Line currency / amount / rate | `currency` / `foreignAmount` / `exchangeRate`, and `amount` = foreign × rate |
| Line memo and segments | `memo`, `department`, `class`, `location` (fall back to header values) |
| Corporate card line | `isNonReimbursable = true` |
| Receipt | File Cabinet file attached to the transaction (RESTlet) |

Accounting approval stays in NetSuite. Finance reviews the posted reports there
before they become payable.

## Project layout

```
config/              Django settings & URLs
api/                 REST API for the mobile app (DRF serializers, views, tests)
expenses/            models, approval workflow (services.py), views, forms, templates, tests
netsuite/            auth.py (OAuth2/TBA), client.py (REST + SuiteQL + mock), sync.py (mapping, push, pull)
docker/, Dockerfile, docker-compose.yml   container image (web / worker / release roles)
netsuite_scripts/    SuiteScript 2.1: receipt RESTlet, Bill Payment user event, logging library,
                     objects/ (SDF custom record for the NetSuite-side integration log)
assets/app.css       Tailwind CSS source (component classes + sublist styles), not published
static/css/app.css   compiled Tailwind CSS, committed
static/vendor/       Bootstrap Icons font (bundled, no CDN required)
```

## REST API (for the mobile app)
A versioned REST API built with **Django REST Framework** lives under `/api/v1/`. It uses
the same rules as the web portal: the approval workflow, visibility through the supervisor
hierarchy, and subsidiary/department/class/location following the employee record. Both
call the same `expenses/services.py`.

* **Interactive docs:** `/api/v1/docs/` (Swagger UI, with "Try it out") and
  `/api/v1/redoc/`.
* **OpenAPI 3 schema:** `/api/v1/schema/`. Use it to generate a typed client for the
  mobile app, e.g. with `openapi-generator` for Kotlin, Swift or Dart.
* **Authentication:** JWT.
  1. `POST /api/v1/auth/token/` with `username` (the **e-mail address**) and `password`
     returns `access` (15 min) and `refresh` (14 days).
  2. Send `Authorization: Bearer <access>` on every request, plus `X-Role: <key>` from
     `GET /me/` → `roles` to choose the account and role (default: the last one used).
  3. `POST /auth/token/refresh/` returns a new access token. The refresh token is
     **rotated**: store the new one, because the old one stops working.
  4. `POST /auth/logout/` with `refresh` revokes it.
  * Login attempts are limited to 10 per minute per IP.
  * **Single sign-on in the app:** open
    `/accounts/sso/?email=<work e-mail>&app_redirect=<registered URI>&code_challenge=<S256 hash of a
    random verifier>` in the system browser. After the company's provider, the browser opens
    `<app_redirect>?code=…`; post `code` and `code_verifier` to `POST /auth/sso/token/` within two
    minutes to get `access` and `refresh`. These tokens are accepted by accounts that require single
    sign-on. Allowed redirect URIs: `MOBILE_SSO_REDIRECTS` (default `claimbucket://sso`).
* **Subsidiaries:** the API keeps no session state. `GET /me/` lists the user's employee
  records (one per subsidiary). The app passes the chosen one as `employee` when creating
  a report. If the user has only one record, it can be left out.

| Endpoint | Purpose |
|---|---|
| `GET /me/` | User, employee records (subsidiary, currency, department, class, location), `is_finance`, `has_team`, `approval_count` |
| `POST /auth/sso/token/` | Single sign-on in the app: exchange the one-time code and PKCE verifier for tokens |
| `GET /card-transactions/` | Corporate card charges waiting to be added to a report |
| `POST /card-transactions/add-to-report/` | `transactions`, `category`, optional `report` (a draft) or `purpose` (new report) |
| `GET /expense-categories/`, `GET /currencies/` | Active reference data for pickers |
| `GET /reports/?scope=mine\|team\|approvals&status=&employee=&number=&date_from=&date_to=` | Paginated lists: own reports, other people's reports your role lets you see (its restriction: subordinates, segments or everyone; drafts excluded), or reports waiting for your approval |
| `GET /custom-fields/` | The account's custom fields (key, type, options, which types they apply to) |
| `GET /allowance-rates/` | Active mileage and per diem rates |
| `GET/POST /reports/{id}/comments/` | Read and add comments (Communication) |
| `POST /reports/bulk-approve/`, `POST /reports/bulk-reject/` | Approve or reject several reports (`ids`, `reason`), one result per report |
| `POST /reports/` | Create a draft, optionally with `lines` in the same request (both accept `custom_fields`) |
| `GET/PATCH/PUT/DELETE /reports/{id}/` | Read; edit (drafts and rejected reports, author only); delete (drafts only). A `lines` list on update replaces the lines: with `id` = update, without = create, missing = delete. |
| `POST /reports/{id}/submit/` · `approve/` · `reject/` (`reason`) · `sync/` | Workflow actions. `sync` is Finance only. |
| `GET/POST/PATCH/DELETE /reports/{id}/lines/[{line_id}/]` | Manage single lines |
| `GET/POST/DELETE /reports/{id}/lines/{line_id}/receipt/` | Download, upload (multipart field `file`) or remove a receipt photo or PDF |
| `GET /integration/sync-logs/`, `POST /integration/refresh-reference-data/` | Finance only |

* **Safe retries (`Idempotency-Key`):** for every POST, PUT, PATCH or DELETE on
  reports, lines, receipts and delegations, the app can send an `Idempotency-Key`
  header. Use a new UUID for each user action and **the same value when retrying that
  action**, for example after a timeout on a bad connection.
  * **Retry after the first request finished:** returns the original response with
    `Idempotent-Replayed: true`. Nothing is created or submitted twice.
  * **Retry while the first request is still running:** `409`. Wait and retry.
  * **Same key with a different request:** `422`.
  * **Server error (5xx) or 429:** nothing is stored, so the retry runs for real.
    Validation errors (4xx) are replayed as they were.
  * Keys belong to one user and expire after `IDEMPOTENCY_KEY_TTL_HOURS` (default 24).
    The header is optional.
* **Permissions on reports:** every report includes a `permissions` object
  (`can_edit`, `can_submit`, `can_delete`, `can_approve`, `can_sync`), so the app can
  show or hide buttons without copying the rules.
* **Error codes:** reports the user may not see return 404. Actions they may not take
  return 403. Validation errors return 400 with field messages. NetSuite failures on
  `sync` return 502.
* **Browser use:** the API also accepts the web session, so the docs' "Try it out" works
  after logging in to the portal. Native apps don't need CORS. If a browser-based client
  on another domain is added later, add `django-cors-headers`.

## Styling (Tailwind CSS)
The UI uses **Tailwind CSS v4** with a light theme in the style of the Algolia docs:
white surfaces, cool blue-grey neutrals (mapped onto Tailwind's `slate-*` scale in
`assets/app.css`), a blue accent (`brand-*`), Inter for text and Sora for headings.
The fonts are self-hosted in `static/vendor/fonts` (SIL Open Font License), so pages make
no third-party requests.
* `static/css/app.css` is compiled and committed, so running the app does **not** need
  Node.js.
* Reusable classes such as `.btn`, `.input`, `.card`, `.badge-*` and the `.sublist-*`
  grid are defined in `assets/app.css`. Django form widgets get `.input` / `.select`
  from `expenses/forms.py`.

After changing templates or `assets/app.css`, rebuild the CSS (Node.js 20+):
```bash
npm install
npm run build:css      # or: npm run watch:css while developing
```
Commit the updated `static/css/app.css`. Tailwind only generates classes it finds in
`templates/`, `expenses/templates/`, `expenses/forms.py` and `expenses/setup.py`.

## Performance
List pages and the API load what they show in a **fixed number of queries**, however
many reports there are:
* **Org chart:** employees, supervisors, logins, Finance users and delegations are
  loaded once per request (`expenses/org.py`). Approval routing, visibility and names
  then work from memory.
* **Policy checks:** run in batches. Limits, periods and rates are loaded once, and
  duplicate detection is a single query (`expenses/policy.py: check_many`).
* **Report totals:** computed from lines that are already loaded
  (`ExpenseReport.objects.for_lists()`).
* **Pagination:** list pages show 50 reports per page.

`expenses/test_performance.py` keeps it that way: it fails if a page's query count
grows with the number of reports.

Measured on PostgreSQL with 1,000 pending reports (3 lines each):

| Page | Before | After |
|---|---|---|
| Approval queue | 17 s, over 9,000 queries | 0.2 s, 22 queries |
| Team reports | 2.4 s, 2,015 queries | 0.08 s, 16 queries |

## Dependencies and CI
* **Python:** `requirements.in` lists the direct dependencies. `requirements.txt` is
  the generated **lock file**, with exact versions and SHA-256 hashes for all 44
  packages. It is what Docker, CI and deployments install (`pip install
  --require-hashes -r requirements.txt`). To add or upgrade a package:
  ```bash
  pip install pip-tools
  # edit requirements.in, then:
  pip-compile --generate-hashes --allow-unsafe --strip-extras --output-file=requirements.txt requirements.in
  ```
* **Node (CSS build only):** `package-lock.json` pins Tailwind. Use `npm ci`.
* **CI** (`.github/workflows/ci.yml`, on every push to `main` and every pull request):

  | Job | Checks |
  |---|---|
  | Tests (PostgreSQL) | full test suite on PostgreSQL 16; no missing migrations; `check --deploy` with production settings; valid OpenAPI schema |
  | Lock file | `requirements.txt` matches `requirements.in` |
  | CSS | `static/css/app.css` was rebuilt after template changes |
  | Docker | the production image builds |
* **Dependabot** (`.github/dependabot.yml`) opens update pull requests:
  * weekly for Python packages and the Docker base image;
  * monthly for npm and GitHub Actions.

  CI runs on each pull request, so a green one is safe to merge.
  * **Tailwind updates** (one grouped pull request) always need one manual step: check
    out the branch, run `npm ci && npm run build:css`, and commit
    `static/css/app.css`. Until then, the CSS check fails on purpose.
  * **Major upgrades** (for example Django 5.2 → 6.x) can pass CI but still deserve a
    read of the release notes and a quick manual test before merging.

## Monitoring and alerts
* **`/healthz/`** – for the hosting platform: the app and the database answer.
* **`/healthz/deep/`** – for an external uptime monitor (UptimeRobot, Better Stack, Pingdom…):
  `200` when healthy, `503` with the failing checks otherwise. Set `HEALTHZ_TOKEN` and call
  `/healthz/deep/?token=…` (or send `X-Health-Token`). Checks:

  | Check | Fails when |
  |---|---|
  | database | it does not answer |
  | worker | no heartbeat for `MONITOR_WORKER_STALE_MINUTES` (25) – the worker is down |
  | queue | more than `MONITOR_QUEUE_MAX` (200) jobs waiting |
  | failed_jobs | more than `MONITOR_FAILED_JOBS_MAX` (0) background jobs failed in the last hour |
  | netsuite_posting | more than `MONITOR_SYNC_FAILED_MAX` (20) reports failed to post to NetSuite |

* **Alerts by e-mail:** the *Check operations* job (every 10 minutes) e-mails `OPS_ALERT_EMAILS`
  (default: the system owners) when a check fails – once an hour while it lasts – and once more
  when it is resolved. A dead worker cannot send e-mail, so also point an uptime monitor at
  `/healthz/deep/`.
* **System status** in the Django admin shows the live checks.
* Errors go to Sentry when `SENTRY_DSN` is set.

## Deployment
The app ships as one Docker image with four roles: `web` (gunicorn), `worker`
(background jobs), `release` (migrations and schedules, run once per deploy) and
`manage <command>`. It runs on any container platform: Render, Railway, Fly.io, Google
Cloud Run, AWS App Runner/ECS, or Azure Container Apps.

**Local production-like stack**
```bash
cp .env.example .env                # set DJANGO_SECRET_KEY etc.
docker compose up --build -d db web worker
docker compose run --rm release
docker compose run --rm web manage createsuperuser       # system owner (e-mail + password)
docker compose run --rm web manage create_account "Acme" --admin-email it@acme.example
# http://localhost:8000
```

**What a production deployment needs**

| Piece | How |
|---|---|
| Web service | image, command `web`, port `$PORT` (default 8000), health check `GET /healthz/` |
| Worker | same image, command `worker` (one instance is enough) |
| Release step | same image, command `release` before each rollout (pre-deploy command / job) |
| Database | managed PostgreSQL; set `DATABASE_URL` (`DB_SSL_REQUIRE=true` if the provider requires TLS). Turn on automatic backups and **test a restore**. |
| Receipts | private S3-compatible bucket: `RECEIPT_STORAGE=s3`, `AWS_STORAGE_BUCKET_NAME`, `AWS_S3_REGION_NAME`, credentials (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`, or the platform's IAM role); for Cloudflare R2, MinIO or Google Cloud Storage (interoperability/HMAC keys) also set `AWS_S3_ENDPOINT_URL` |
| Secrets | `DJANGO_SECRET_KEY` (50+ random characters; the app refuses to start without it when not in debug), NetSuite credentials and private key, `NETSUITE_INBOUND_TOKEN`, all in the platform's secret store |
| Settings | `DJANGO_DEBUG=false`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, `PORTAL_BASE_URL`, `DEFAULT_FROM_EMAIL` (see *Domain* below) |
| Monitoring | optional `SENTRY_DSN` for error reports (no personal data is sent); `HEALTHZ_TOKEN` and an uptime monitor on `/healthz/deep/`; `OPS_ALERT_EMAILS` (see [Monitoring and alerts](#monitoring-and-alerts)) |
| E-mail bounces | `EMAIL_WEBHOOK_TOKEN` plus the provider's webhook (see [Email notifications](#email-notifications)) |
| Proxy | `NUM_PROXIES` = load balancers in front of the app (default 1), so sign-in lockout sees the real client IP |

**Domain: claimbucket.com**

| Setting | Value |
|---|---|
| `DJANGO_ALLOWED_HOSTS` | `claimbucket.com,www.claimbucket.com` |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | `https://claimbucket.com,https://www.claimbucket.com` |
| `PORTAL_BASE_URL` | `https://claimbucket.com` (used in e-mail links: approve/reject, invitations, password resets) |
| `DEFAULT_FROM_EMAIL` | `ClaimBucket <no-reply@claimbucket.com>` |

1. **DNS:** point `claimbucket.com` (A/ALIAS or the platform's CNAME flattening) and `www`
   (CNAME) to the web service, then add both as custom domains on the platform so it
   issues the HTTPS certificates.
2. **One address:** redirect `www.claimbucket.com` to `claimbucket.com` at the platform or
   DNS provider, so links and logins always use one host.
3. **E-mail:** verify `claimbucket.com` with the e-mail provider (`EMAIL_HOST` and its credentials) and add its
   **SPF**, **DKIM** and a **DMARC** record; without them approval e-mails land in spam.
4. **HSTS:** start with `DJANGO_HSTS_SECONDS=3600` on the new domain and raise it once
   HTTPS works on both hosts.
5. **NetSuite:** set the script parameters `custscript_exp_portal_status_url` and
   `custscript_exp_portal_deleted_url` to `https://claimbucket.com/...` (same paths as
   before), and allow the domain in the account's outbound HTTPS settings if restricted.

**Security defaults when `DJANGO_DEBUG=false`**
* HTTP is redirected to HTTPS (`/healthz/` is exempt for platform health checks), and
  the app trusts the platform's `X-Forwarded-Proto` header.
* **HSTS** is set for one year (`DJANGO_HSTS_SECONDS`). On a brand-new domain, start
  with `3600` and raise it once HTTPS is confirmed.
* Subdomain HSTS and browser preloading are off; switch them on with
  `DJANGO_HSTS_INCLUDE_SUBDOMAINS` / `DJANGO_HSTS_PRELOAD` once you are sure.
* Cookies are secure-only, framing is denied, and the referrer policy is `same-origin`.
* Receipts in S3 are private and encrypted at rest, and are only served through the
  portal's access check.
* Static files are collected into the image at build time and served by WhiteNoise.

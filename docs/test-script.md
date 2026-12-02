# ClaimBucket: test script and scenarios

A manual test script for user acceptance testing (UAT) of every feature. Each test case lists:
- who logs in;
- what must already be in place;
- each step with its expected result;
- a Pass / Fail line to fill in.

The automated tests (`python manage.py test`) cover the same rules in code. This script checks them through the screens, as a user would.

---

## 0. Before you start

### 0.1 Environment
1. Get the latest code and prepare the database:
   ```bash
   git pull
   python manage.py migrate
   python manage.py load_demo_data
   python manage.py runserver
   ```
2. Open http://127.0.0.1:8000. Every demo password is `demo1234`.
3. Leave the terminal running `runserver` visible. In development, **e-mails are printed there** instead of being sent; several test cases check them.
4. **Background jobs:** in development they run immediately (`TASKS_SYNC` follows `DEBUG`), so posting to NetSuite happens straight after approval.
5. **NetSuite:** both demo accounts use **Demo (simulated)** mode. Nothing reaches a real NetSuite account; the simulated NetSuite returns internal IDs from 1000 upwards and transaction numbers `EXP1000`, `EXP1001`, …
6. **Starting again:** to reset, stop the server and delete `db.sqlite3`. Then run `migrate` and `load_demo_data` again.

### 0.2 Dates used in this script
The simulated NetSuite has these accounting periods. The scenarios assume you test in **December 2026**.

| Period | State | Effect in the portal |
|---|---|---|
| Sep 2026 | Closed | Report date not allowed |
| Oct 2026 | A/P locked | Report date not allowed |
| Nov 2026 | Open | Allowed |
| Dec 2026 | Open | Allowed |

If you test later, choose dates in an open period. In a month with no period, the period check does not run.

Other rules with fixed values:
- expense lines older than **90 days** are refused;
- an exchange rate more than **5%** away from NetSuite's gives a warning;
- approvers get a reminder after **3 days**.

### 0.3 Test files to prepare
| File | Use |
|---|---|
| `receipt.jpg` | A normal photo of a receipt, under 10 MB |
| `receipt.pdf` | A small PDF |
| `receipt.heic` | An iPhone photo (HEIC), if you have one |
| `photo-with-gps.jpg` | A phone photo with location turned on |
| `big.jpg` | Any file over 10 MB |
| `notes.txt` | A text file (not allowed) |

**Every demo expense category requires a receipt**, so attach `receipt.jpg` to every line you submit unless a step says otherwise.

### 0.4 How to record results
- Tick **Pass** when every expected result matches.
- Otherwise tick **Fail** and write in *Notes* what happened, with a screenshot.
- IDs are stable, so failures can be reported as e.g. "POL-05 fails at step 3".

---

## 1. Demo data reference

### 1.1 Logins (Demo Company unless stated)
| Login | Person | What they are |
|---|---|---|
| `admin@example.com` | Ada Admin | Administrator of **Demo Company** and **Second Company**. No employee record (cannot enter reports). |
| `manager@example.com` | Alex Manager | Employee (Parent Company, **Finance** dept, Headquarters). Top of the hierarchy. In **Second Company** he has the **Finance** role. |
| `employee@example.com` | Sam Employee | Employee with **two** records: Parent Company (Sales, Product A, Headquarters) and Indonesia Operations (Sales, Services, Jakarta Office). Supervisor: Alex. |
| `staff@example.com` | Rina Staff | Employee (Parent Company, Sales, Product A, Headquarters). Supervisor: **Sam**. |
| `engineer@example.com` | Eko Engineer | Employee (Parent Company, Engineering, Services, Headquarters). Supervisor: Alex. |
| `finance@example.com` | Fiona Finance | **Finance** role (sees every report). Member of the **Finance** approval group, **Finance Controllers** and **Treasury**. **Expense delegate** of Alex. No employee record of her own. |
| `cfo@example.com` | Carla Wijaya (CFO) | Approver (named in rules) |
| `sales.director@example.com` | Dewi Santoso | Approver; **Sales Leadership** group |
| `eng.lead@example.com` | Eka Pratama | Approver; **Engineering Leads** group |
| `treasury@example.com` | Tara Halim | **Treasury** group |
| `country.manager@example.com` | Budi Hartono | Approver for Indonesia |
| `admin@second.example.com` | Sid Second | Administrator of **Second Company** only |
| `platform@example.com` | Pat Platform | **System owner** (superuser): Django admin |

### 1.2 Segments and document number prefixes
| Record | Prefix | Parent |
|---|---|---|
| Subsidiary Parent Company (USD) | PC | – |
| Subsidiary Indonesia Operations (IDR) | ID | Parent Company |
| Department Sales / Sales East / Sales West | SLS / SLE / SLW | Sales East and Sales West → Sales |
| Department Engineering / Finance | ENG / FIN | – |
| Class Product A / Services | PRA / SVC | – |
| Location Headquarters / Jakarta Office / Jakarta Warehouse | HQ / JKT / JKW | Jakarta Warehouse → Jakarta Office |

### 1.3 Currencies and exchange rates (from the simulated NetSuite)
| From → To | Rate | From date |
|---|---|---|
| EUR → USD | 1.08 | 1 Jan 2026 |
| EUR → USD | 1.095 | 1 Nov 2026 |
| IDR → USD | 0.0000632 | 1 Jan 2026 |
| USD → IDR | 15,820 | 1 Jan 2026 |
| EUR → IDR | 17,310 | 1 Jan 2026 |

### 1.4 Category limits (Setup → Category limits)
| Category | Currency | Max per line | Action | Scope |
|---|---|---|---|---|
| Meals | USD | 100 | Warning | All |
| Meals | USD | 150 | Warning | Sales |
| Meals | IDR | 1,500,000 | Warning | All |
| Meals | IDR | 2,500,000 | Warning | Sales |
| Lodging | USD | 400 | **Blocks** | All |
| Lodging | IDR | 3,000,000 | **Blocks** | All |
| Lodging | IDR | 1,500,000 | **Blocks** | Jakarta Office |

### 1.5 Custom fields (Setup → Custom fields)
| Field | Where | Type | Required | Applies to |
|---|---|---|---|---|
| Cost center | Header | List from NetSuite: Head Office, Sales East, Sales West (Old Branch is inactive) | **Yes** | All types |
| Project code | Header | Text | No | All types |
| Attendees | Line | Number | No | Reimbursement only |
| Customer ref. | Line | Text | No | All types |

### 1.6 Approval rules (first match by priority wins)
| Prio | Rule | When | Approvers in order |
|---|---|---|---|
| 10 | Cash Advance settlements | Settlement | Supervisor → Treasury |
| 20 | Cash Advance – Indonesia | Indonesia, not settlement | Supervisor → Budi (only above IDR 30,000,000) → Treasury |
| 30 | Cash Advance – large | Parent Company, ≥ USD 2,000 | Supervisor → Carla (CFO) → Treasury |
| 40 | Cash Advance – Sales | Sales | Supervisor → Sales Leadership → Treasury |
| 41 | Cash Advance – Engineering | Engineering | Supervisor → Engineering Leads → Treasury |
| 42 | Cash Advance – Finance | Finance | Carla → Treasury |
| 100 | Reimbursement – Indonesia, large | Indonesia, ≥ IDR 15,000,000 | Supervisor → Budi → Finance Controllers |
| 110 | Reimbursement – Indonesia | Indonesia | Supervisor |
| 120 | Sales reimbursements over 500 | Sales, ≥ 500.01 | Supervisor → Finance Controllers |
| 130 | Reimbursement – Sales | Sales | Supervisor → Dewi (only above 200) |
| 140 | Reimbursement – Engineering | Engineering | Supervisor → Engineering Leads (only above 1,000) |
| 150 | Reimbursement – Finance | Finance | Carla → Finance group (only above 1,000) |
| 200 | Petty Cash – Indonesia | Indonesia | Finance Controllers |
| 210 | Petty Cash – small | ≤ 100 | Supervisor |
| 220 | Petty Cash – Sales | Sales | Supervisor → Finance Controllers |
| 230 | Petty Cash – Engineering | Engineering | Engineering Leads → Finance Controllers |
| 240 | Petty Cash – Finance | Finance | Carla |
| 900 | Old travel policy | (inactive) | ignored |
| – | Default (no rule matches) | – | Supervisor (escalating up), then the Finance group |

Group members:
- **Finance Controllers:** Fiona.
- **Treasury:** Tara and Fiona.
- **Sales Leadership:** Dewi.
- **Engineering Leads:** Eka.
- **Finance** (the Finance approval group): Fiona.

### 1.7 Document numbering (Setup → Document numbering)
| Type | In use | Prefix | Suffix | Digits | Restarts |
|---|---|---|---|---|---|
| Cash Advance | ✓ | `CA/{subsidiary}/{yy}/` | | 4 | Every year; per subsidiary |
| Petty Cash | ✓ | `PC/{location}/{yyyy}/` | | 4 | Every year; per location |
| Reimbursement | ✓ | `RB/{subsidiary}/{yy}{mm}/` | | 4 | Every month; per subsidiary |
| Settlement | ✓ | `ST/{subsidiary}/{yy}/` | `/{department}` | 4 | Every year; per subsidiary, department |

The demo's sample reports (section 1.8) already use some numbers, and every test you run uses more, so expected numbers are given as the **form** of the number (e.g. `RB/PC/2612/nnnn`): check the prefix and suffix, and that numbers go up by one.

### 1.8 Employees, sample transactions and saved searches
**Employees (Demo Company):** 24 people (25 employee records, since Sam has one in each subsidiary). All have the password `demo1234`.

| Person (login) | Subsidiary · Department · Location | Supervisor |
|---|---|---|
| Alex Manager (`manager@`) | Parent · Finance · Headquarters | – |
| Carla Wijaya, CFO (`cfo@`) | Parent · Finance · Headquarters | – |
| Tara Halim (`treasury@`), Indah Sari (`indah@`), Joko Susilo (`joko@`) | Parent · Finance | Carla |
| Dewi Santoso, Sales Director (`sales.director@`) | Parent · Sales | Alex |
| Sam Employee (`employee@`) | Parent · Sales **and** Indonesia · Sales · Jakarta Office | Alex |
| Rina Staff (`staff@`) | Parent · Sales | Sam |
| Andi Wijaya (`andi@`) → Putri Lestari (`putri@`) | Parent · Sales East | Dewi → Andi |
| Bayu Saputra (`bayu@`) → Citra Dewanti (`citra@`) | Parent · Sales West | Dewi → Bayu |
| Eka Pratama, Engineering Lead (`eng.lead@`) | Parent · Engineering | Alex |
| Eko Engineer (`engineer@`), Fajar Nugroho (`fajar@`), Gita Permata (`gita@`) | Parent · Engineering | Alex / Eka / Eka |
| Hendra Kusuma (`hendra@`) | Parent · Engineering | Fajar |
| Oscar Pranata (**no portal login**) → Rudi Hartanto (`rudi@`) | Parent · Engineering | Eka → Oscar (Rudi's approvals **escalate** past Oscar to Eka) |
| Budi Hartono, Country Manager (`country.manager@`) | Indonesia · Sales · Jakarta Office | Alex |
| Kartika Ayu (`kartika@`) → Nanda Pratiwi (`nanda@`, Jakarta Warehouse) | Indonesia · Sales | Budi → Kartika |
| Lukman Hakim (`lukman@`, Jakarta Warehouse), Maya Anggraini (`maya@`) | Indonesia · Engineering / Finance | Budi |

Logins are `<name>@example.com`.

**Expense delegates:**
- Fiona enters for Alex.
- Putri enters for Andi.
- Gita enters for Oscar; all of Oscar's reports are entered by her.
- Indah enters for Carla.

**Sample transactions:** `load_demo_data` gives **every employee record 10 Reimbursements, 10 Petty Cash reports and 10 Cash Advances**, plus their settlements. That is about 850 reports, all with purposes starting **[Demo]**. They go through the real workflow, so approval chains, history, document numbers and policy warnings are genuine. Each employee's ten cover:

| Reimbursement / Petty Cash | Cash Advance |
|---|---|
| Draft, ready to submit | Draft (planned trip, future expense dates) |
| Draft that **cannot be submitted**: missing receipt, over a blocking limit, dated next week, or in the closed Oct 2026 period | Returned by the approver |
| **Returned** by the approver, with a reason | Pending approval |
| Pending at the first step | Approved, not paid yet |
| Pending at a later step (where the chain has several) | Paid, open, in the aging buckets (0–30 / 31–60 / 61–90 / over 90 days) |
| Approved and posted to NetSuite (`EXP5xxxx`) | Paid, open (another bucket) |
| Approved, **posting failed** (3 attempts, an error) | Paid, settlement **draft** |
| **Paid** | Paid, settlement **pending** (money to return) |
| A NetSuite event: **deleted in NetSuite**, **payment reversed**, or waiting to be posted | Settled, **money returned** (return date and proof) |
| Special: **entered by an expense delegate**, **approved by an out-of-office delegate**, **foreign currency** (some with an exchange-rate warning), possible **duplicates** | Settled with **extra money due** (paid), or settled with **nothing spent** (nothing posted) |

Notes:
- E-mails are not sent for the samples.
- NetSuite numbers `EXP5xxxx` are set directly, without calling the simulated NetSuite.
- To load the demo without samples: `python manage.py load_demo_data --samples 0`. For a smaller set: `--samples 5` (the first 5 employee records).

Every account has four **ready-made saved searches**: *Pending approval by approver*, *Spending by department this month*, *Failed NetSuite postings* and *Cash Advance Aging*.

---

## 2. Login, accounts and roles (AUTH)

#### AUTH-01 · Log in by e-mail
**Login:** – · **Pre:** logged out
| # | Step | Expected result |
|---|---|---|
| 1 | Open http://127.0.0.1:8000 | Redirected to the login page |
| 2 | Enter `EMPLOYEE@example.com` (capitals) and `demo1234` | Logged in (e-mail is not case-sensitive) |
| 3 | Log out (hover your name, top right → **Log out**) | Back on the login page |
| 4 | Enter `employee@example.com` with a wrong password | "Please enter a correct…" error; not logged in |

**Result:** ☐ Pass ☐ Fail · Notes:

#### AUTH-02 · One login, two accounts, switch account and role
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Log in | You land in the account and role used last (first time: Demo Company – Administrator). The header shows the app logo, the **Demo Company** logo and name and a **Demo** tag |
| 2 | Hover your name (top right) | Menu with **Log out**, **View my roles**, the roles in this account and **Switch to another account** listing Second Company |
| 3 | Click **Second Company – Administrator** | Header shows **Second Company**. Setup lists show only Second Company's data (e.g. Setup → Document numbering: all four rows *not in use*) |
| 4 | Log out and log in again | You land in **Second Company** (last used) |
| 5 | Open **View my roles** (`/switch-role/`) | A table of both accounts and their roles, the current one marked |

**Result:** ☐ Pass ☐ Fail · Notes:

#### AUTH-03 · Same person, different role per account
**Login:** `manager@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Switch to **Demo Company – Employee** | Left menu: Expense group only (My reports, Approvals, Team reports, Out of office). No Setup group |
| 2 | Switch to **Second Company – Finance** | Setup group appears (approval rules, groups, category limits, NetSuite integration…) |
| 3 | In Second Company open Team reports | Only Second Company reports (none from Demo Company) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### AUTH-04 · Permissions follow the active role only
**Login:** `finance@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Log in (Finance role) | Setup items visible: Approval rules, Approval groups, Category limits, Expense categories (view), NetSuite integration |
| 2 | Open Setup → Roles by typing `/setup/roles/` | **403 Forbidden** (the Finance role has no permission on roles) |
| 3 | Open `/setup/users/` | 403 |

**Result:** ☐ Pass ☐ Fail · Notes:

#### AUTH-06 · Two-factor authentication
**Login:** `joko@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | User menu → **Security** → **Set up two-factor authentication** | A QR code and a key to type in |
| 2 | Scan it with an authenticator app; enter the code; **Turn on** | "Two-factor authentication is on"; 10 recovery codes shown once |
| 3 | Log out and sign in again | After the password: "Enter the 6-digit code…". The right code signs in; a wrong one says so; 5 wrong codes send you back to sign in |
| 4 | Sign in with a recovery code instead | Works once; using the same code again fails |
| 5 | API: `POST /api/v1/auth/token/` without `otp` | 400 with `otp`; with the current code: tokens |
| 6 | Security → enter a code → **Turn off** | Off (unless an account requires it) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### AUTH-07 · Account security rules
**Login:** `admin@example.com` (Demo Company – Administrator)
| # | Step | Expected result |
|---|---|---|
| 1 | Account settings → tick **Require two-factor authentication**, Save, without 2FA yourself | Refused: "Set up two-factor authentication for yourself first…" |
| 2 | Set up 2FA (AUTH-06), then tick it and save | Saved |
| 3 | Sign in as `citra@example.com` (no 2FA) | Every page goes to **Security** with "Demo Company requires two-factor authentication"; the API answers 403 |
| 4 | Minimum password length 14 and complexity on; as Citra change password to `short1` | "at least 14 characters" and "upper-case letter, a lower-case letter and a digit" |
| 5 | Log out after 5 minutes; stay idle 6 minutes | Signed out |
| 6 | Untick everything again | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### AUTH-08 · Forgot password
| # | Step | Expected result |
|---|---|---|
| 1 | Sign-in page → **Forgot your password?** → `employee@example.com` | "If that address has a login, an e-mail … is on its way"; the console shows the e-mail with a link |
| 2 | An unknown address | The same message; no e-mail |
| 3 | Open the link, set a password that breaks the rules, then a good one | Rules shown; then signed in |
| 4 | Open the link again | "This link can't be used" |

**Result:** ☐ Pass ☐ Fail · Notes:

#### AUTH-05 · No access to an account
**Login:** `platform@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Log in | A "no access" page (the system owner is not a member of any account) |
| 2 | Open `/admin/` | The Django admin opens (see UI-02) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### MT-03 · Getting started and invitations
**Login:** `admin@second.example.com` (Second Company)
| # | Step | Expected result |
|---|---|---|
| 1 | Any page | Banner "Finish setting up Second Company: n of 5 steps done"; menu **Getting started** with a counter |
| 2 | **Getting started** | Steps with ticks: Name/logo/time zone, Connect NetSuite (*Demo mode*), Pull the data, Finance approval group, Give employees a login ("n of m employees can sign in"); then Recommended |
| 3 | Add yourself to the Finance group, come back | That step is ticked |
| 4 | **Invite everyone without a login** | "Invited n employee(s)…"; console e-mails: new logins get "Set your password", existing logins "You already have a login" |
| 5 | Open a "Set your password" link in a private window | Set a password → signed in to Second Company |

**Result:** ☐ Pass ☐ Fail · Notes:

#### MT-04 · Plans and usage (system owner)
**Login:** `platform@example.com` → `/admin/`
| # | Step | Expected result |
|---|---|---|
| 1 | **Plans** | Starter (49, 10 users included, +5, max 25), Business (199, 50, +4), Enterprise (990, 300, +3) |
| 2 | **Accounts** | Columns Plan, Trial ends on (Second Company: in 14 days), Members, Active users (this month), Estimated bill |
| 3 | Open **Demo Company** | Usage by month at the bottom |
| 4 | **Usage by month** → select rows → **Export the selected rows to CSV** | A CSV with account, month, plan, active users, reports and estimated bill |
| 5 | Set Second Company's plan to one with **max users** = its current number of members; as its admin add a user | Refused: "The … plan allows N users…" |
| 6 | As `admin@example.com` → Account settings | **Plan and usage** card: Business, users, active this month, reports submitted |
| 7 | `python manage.py record_usage --account demo` | Prints the active users and reports |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 3. Account separation (MT)

#### MT-01 · Data never crosses accounts
**Login:** `admin@example.com`, then `admin@second.example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | As Ada in **Demo Company**, open Setup → Approval rules | 18 rules (Cash Advance…, Reimbursement…, Petty Cash…, Old travel policy) |
| 2 | Switch to **Second Company** → Approval rules | No rules (only the default routing text) |
| 3 | Log in as `admin@second.example.com` | Only Second Company in the account menu; Demo Company is not offered |
| 4 | Note the ID of any Demo Company report (from MT-02 or later tests, e.g. `/reports/1/`) and open that URL as Sid | **404 Not Found** |

**Result:** ☐ Pass ☐ Fail · Notes:

#### MT-02 · Account settings (name, logo, time zone)
**Login:** `admin@example.com` (Demo Company – Administrator)
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → **Account settings** | Name, logo and time zone (Asia/Jakarta) |
| 2 | Upload a small PNG logo and save | The new logo appears next to the app logo at once |
| 3 | Change the time zone to `Europe/London`, save, open any report | Dates and times on pages follow London time |
| 4 | Set the time zone back to `Asia/Jakarta` | – |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 4. Interface (UI)

#### UI-01 · Header, menu and collapse
**Login:** `finance@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Look at the left menu | Two groups: **Expense** and **Setup**. Setup shows only items the role has a permission on |
| 2 | Click **Collapse menu** (bottom of the menu) | Menu shrinks to icons; hovering an icon shows its name |
| 3 | Reload the page | Still collapsed (remembered) |
| 4 | Expand it again | Full menu |
| 5 | Make the browser narrow (phone width, ~375 px) | Menu hidden; the ☰ button slides it in over the page; tapping outside closes it. No sideways scrolling of the page |

**Result:** ☐ Pass ☐ Fail · Notes:

#### UI-02 · Django admin only for the system owner
| # | Step | Expected result |
|---|---|---|
| 1 | As `admin@example.com`, look at the bottom of the menu | **No** "Django admin" link |
| 2 | Open http://127.0.0.1:8000/admin/ | The admin login page (Ada cannot use the admin) |
| 3 | Log in as `platform@example.com` and open `/admin/` | Django admin opens; **Accounts** are listed there |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 5. Entering expense reports (ER)

#### ER-01 · Choose the subsidiary (two employee records)
**Login:** `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Log in | Asked to choose **Parent Company** or **Indonesia Operations** (or the last one is used) |
| 2 | Choose **Parent Company** | The menu shows *Subsidiary: Parent Company*; My reports title shows Parent Company |
| 3 | Use the subsidiary switch in the menu to change to **Indonesia Operations** | Lists and new reports now use Indonesia Operations (currency IDR) |
| 4 | Switch back to **Parent Company** | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-02 · Create and save a draft reimbursement
**Login:** `employee@example.com` (Parent Company)
| # | Step | Expected result |
|---|---|---|
| 1 | My reports → **New report** | Form with title **To Be Generated**. Subsidiary Parent Company, Department Sales, Class Product A, Location Headquarters are shown **read-only**. Transaction type defaults to **Reimbursement** |
| 2 | Purpose `Client visit Surabaya`; Date = today; Cost center **Sales East** | – |
| 3 | Line 1: today, **Meals**, USD, 45.00, memo `Lunch with client`, attach `receipt.jpg`, Attendees 3 | Exchange rate **1** (USD is the subsidiary currency); amount in base currency 45.00 |
| 4 | Click **Add**, then line 2: **Ground Transport**, USD 18.50, attach `receipt.pdf` | Total 63.50 USD |
| 5 | Click **Save draft** | Saved as **Draft**. Number in the form **RB/PC/2612/nnnn** (the next free number) |
| 6 | Open My reports | The report is listed with its number, Draft status and total 63.50 USD |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-03 · Sublist: Copy previous and Remove
**Login:** `employee@example.com` · **Pre:** ER-02 draft
| # | Step | Expected result |
|---|---|---|
| 1 | Open the draft → **Edit** | Lines shown in a NetSuite-style sublist |
| 2 | On line 2 click **Copy previous** | A new line with the same date, category, currency and amount as line 2 |
| 3 | **Remove** the copied line, then **Save draft** | Two lines remain; total unchanged |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-04 · Exchange rate from NetSuite and override warning
**Login:** `employee@example.com` (Parent Company)
| # | Step | Expected result |
|---|---|---|
| 1 | New report; line: date **20 Nov 2026**, Meals, currency **EUR**, amount 40 | Exchange rate fills in **1.095**; base amount 43.80 |
| 2 | Change the line date to **15 Oct 2026** | Rate changes to **1.08** |
| 3 | Set the date back to 20 Nov 2026 and type rate **1.20** | Accepted; base amount 48.00 |
| 4 | Cost center Head Office, attach a receipt, **Save & submit for approval** | Submitted. The report shows a **warning**: "exchange rate 1.2 differs from NetSuite's 1.095 by more than 5%" |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-05 · Indonesian subsidiary in IDR
**Login:** `employee@example.com` → switch to **Indonesia Operations**
| # | Step | Expected result |
|---|---|---|
| 1 | New report | Subsidiary Indonesia Operations, Department Sales, Class Services, Location **Jakarta Office**, read-only |
| 2 | Line: Meals, **USD** 10 | Rate **15,820**; base amount 158,200 IDR |
| 3 | Line: Meals, IDR 250,000 | Rate 1 |
| 4 | Cost center Head Office, receipts, **Save draft** | Number in the form **RB/ID/2612/nnnn** (subsidiary prefix ID) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-06 · Receipts: formats, size and privacy
**Login:** `employee@example.com` · **Pre:** a draft report
| # | Step | Expected result |
|---|---|---|
| 1 | Attach `receipt.heic` to a line and save | Accepted; opening the receipt shows a **JPEG** |
| 2 | Attach `photo-with-gps.jpg` and save; download it and check its properties | No GPS/location data in the downloaded file; long side at most 2000 px |
| 3 | Attach `big.jpg` (over 10 MB) | Refused with a size message |
| 4 | Attach `notes.txt` | Refused: file type not allowed |
| 5 | On a phone, tap the receipt field | The camera can be used |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-07 · Form shown again after an error keeps working
**Login:** `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | New report; leave **Purpose empty**; one line with Meals USD 20 and `receipt.jpg` attached | – |
| 2 | **Save draft** | The form is shown again with "This field is required" under Purpose; **no error page**. The line's receipt shows **Attach again** |
| 3 | Fill Purpose, attach the receipt again, save | Saved |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-08 · Delete a draft; submitted reports cannot be edited
**Login:** `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Open a Draft → Delete (confirm) | Report removed from My reports |
| 2 | Open a **Pending Approval** report | No Edit or Delete buttons |
| 3 | Type its edit URL (`/reports/<id>/edit/`) | Refused (not editable) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-10 · Mileage and per diem
**Login:** `andi@example.com` (Parent Company, USD)
| # | Step | Expected result |
|---|---|---|
| 1 | New report; on a line choose **Mileage / per diem: Car (0.58 USD/km)**, Qty `120` | Category **Mileage**, currency USD, amount **69.60** (locked), base amount 69.60 |
| 2 | Add a line: **Domestic (45 USD/day)**, Qty `3` | Category Meals, amount **135.00**. No limit warning even though Meals is limited to 100/150 |
| 3 | Leave both without receipts; Cost center; **Save & submit for approval** | Submitted: no "receipt is required" for these lines |
| 4 | Open the report | Under the category: "Car: 120 km × 0.58" and "Domestic: 3 days × 45" |
| 5 | A rate without Qty | "Enter the kilometres." (or days) |
| 6 | As admin, Setup → **Mileage and per diem** | Six demo rates with "Used on lines" counts; adding "car" again is refused ("already a rate with this name") |
| 7 | Approve it (as Andi's approver) and open NetSuite integration → the push | Each line has `quantity` and `rate` besides the amounts |

**Result:** ☐ Pass ☐ Fail · Notes:

#### ER-09 · Approval chain preview
**Login:** `employee@example.com` (Parent Company)
| # | Step | Expected result |
|---|---|---|
| 1 | New report with one Meals line USD 300 | – |
| 2 | Click **Show the approval chain** | Rule **Reimbursement – Sales**: Alex Manager, then Dewi Santoso (Sales Director) |
| 3 | Change the amount to USD 150 and show the chain again | Only Alex; Dewi's step is shown as skipped ("only needed above 200") |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 6. Custom fields (CF)

#### CF-01 · Required header list field
**Login:** `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | New report | **Cost center** (required) and **Project code** in the header; **Attendees** and **Customer ref.** as line columns |
| 2 | Open the Cost center list | Head Office, Sales East, Sales West. **Old Branch is not offered** (inactive in NetSuite) |
| 3 | Leave Cost center empty, add a valid line and **Save & submit for approval** | Not submitted: "Cost center is required." (Saving as draft is allowed) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CF-02 · Field limited to a transaction type
**Login:** `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | New report, type **Reimbursement** | The **Attendees** column is shown |
| 2 | Change the type to **Petty Cash** | Attendees is hidden (Reimbursement only); Customer ref. stays |
| 3 | Type `abc` in Attendees (Reimbursement) and save | Refused: a number is required |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CF-03 · Administrator adds a custom field mapped to NetSuite
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Custom fields → New | Form with Applies to, Label, Type, **NetSuite field** picker |
| 2 | Applies to **Header**, Label `Trip end`, Type **Date**; open the NetSuite field list | Lists `custbody_…` fields read from NetSuite with label and type, e.g. *Trip End Date (custbody_trip_end, date)* |
| 3 | Choose `custbody_trip_end`, save | Saved; appears in the list |
| 4 | Edit it: Type **Checkbox** with `custbody_trip_end` | Refused: the type does not match NetSuite's (date) |
| 5 | Applies to **Line** with a `custbody_` field | Refused: line fields must be `custcol_…` |
| 6 | Open a new report as Sam | **Trip end** date field in the header |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CF-04 · Custom values are posted to NetSuite
**Pre:** a reimbursement with Cost center and Customer ref. approved (see APR-01)
| # | Step | Expected result |
|---|---|---|
| 1 | As `finance@example.com`, NetSuite integration → All → the *Push expense report* entry for that report | Request payload contains `custbody_cost_center: {"id": …}`, `custbody_project_code`, and on the line `custcol_customer_ref` / `custcol_attendees` |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 7. Expense policy checks (POL)

Errors **block** submission (the report stays Draft and the messages are listed). Warnings are shown on the report and to the approver.

#### POL-01 · Future dates
**Login:** `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Report date = tomorrow; line date today; submit | Error: "The report date … is in the future." |
| 2 | Report date today; line date tomorrow; submit | Error: "Line 1 (…): the expense date is in the future." |

**Result:** ☐ Pass ☐ Fail · Notes:

#### POL-02 · Line older than 90 days
| # | Step | Expected result |
|---|---|---|
| 1 | Line date **15 Aug 2026**, report date today; submit | Error: "expenses older than 90 days cannot be claimed." |

**Result:** ☐ Pass ☐ Fail · Notes:

#### POL-03 · Closed or locked NetSuite period
| # | Step | Expected result |
|---|---|---|
| 1 | Report date **15 Oct 2026** (Oct is A/P locked); line date 14 Oct; submit | Error: "The report date falls in Oct 2026, which is closed for expense reports in NetSuite…" |
| 2 | Report date **10 Sep 2026** | Same error for Sep 2026 (closed) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### POL-04 · Missing receipt and zero amount
| # | Step | Expected result |
|---|---|---|
| 1 | One Meals line without a receipt; submit | Error: "Line 1 (Meals, …): a receipt is required." |
| 2 | Amount 0 | Error: "Every expense line needs an amount greater than zero." |
| 3 | No lines at all | Error: "Add at least one expense line before submitting." |

**Result:** ☐ Pass ☐ Fail · Notes:

#### POL-05 · Blocking category limit
**Login:** `employee@example.com` (Parent Company)
| # | Step | Expected result |
|---|---|---|
| 1 | Line **Lodging USD 450** with receipt; submit | Error: "…USD 450.00 is over the Lodging limit of USD 400.00. Reduce the amount to submit." Report stays Draft |
| 2 | Change to USD 400; submit | Submitted |

**Result:** ☐ Pass ☐ Fail · Notes:

#### POL-06 · Warning limit and the most specific limit
| # | Step | Expected result |
|---|---|---|
| 1 | As **Sam** (Sales): line Meals USD **120**; submit | Submitted with **no** limit warning (the Sales limit of 150 applies, not the general 100) |
| 2 | As **Sam**: Meals USD **160** | Submitted with a **warning**: over the Meals limit (Sales) of 150 |
| 3 | As **Eko** (Engineering): Meals USD **120** | Submitted with a warning: over the Meals limit of 100 |

**Result:** ☐ Pass ☐ Fail · Notes:

#### POL-07 · Limit narrowed to a location (IDR)
**Login:** `employee@example.com` → **Indonesia Operations** (location Jakarta Office)
| # | Step | Expected result |
|---|---|---|
| 1 | Line Lodging **IDR 2,000,000** | Error: over the Lodging limit (Jakarta Office) of IDR 1,500,000 (blocks), even though the general IDR limit is 3,000,000 |
| 2 | Change to IDR 1,400,000 | Submittable |

**Result:** ☐ Pass ☐ Fail · Notes:

#### POL-08 · Possible duplicate
**Login:** `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Submit a report with Ground Transport USD 22.00 on 25 Nov 2026 | Submitted |
| 2 | Create another report with the **same** category, date, amount and currency; submit | Submitted with a warning: "possible duplicate – the same Ground Transport amount on 25 Nov 2026 is already in <number>" |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 8. Approval (APR)

For each case, after submitting:
- log in as the approver;
- open **Approvals** and then the report;
- click **Approve**, or **Reject** with a reason.

The report page shows the approval chain: each step's approver, status and who acted.

#### APR-01 · Small Sales reimbursement: supervisor only
**Login:** `employee@example.com` (Parent Company)
| # | Step | Expected result |
|---|---|---|
| 1 | Submit a reimbursement totalling **USD 150** (Cost center Sales East) | Status **Pending Approval**; rule *Reimbursement – Sales*; pending with **Alex Manager**; Dewi's step **skipped** (≤ 200). E-mail "… needs your approval" to manager@ in the console |
| 2 | Log in as `manager@example.com` → Approvals | The report is listed (with any policy warnings) |
| 3 | Approve | Status **Approved**; e-mail to Sam "…was approved". Posted to NetSuite: NetSuite number e.g. **EXP1000** shown on the report |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-02 · Two steps: supervisor, then Sales Director (201–500)
| # | Step | Expected result |
|---|---|---|
| 1 | As Sam submit **USD 300** | Pending with Alex (step 1 of 2) |
| 2 | Alex approves | Still **Pending Approval**; now pending with **Dewi Santoso**; e-mail to sales.director@ |
| 3 | `sales.director@example.com` approves | **Approved** |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-03 · Over 500: Finance Controllers
| # | Step | Expected result |
|---|---|---|
| 1 | As Sam submit **USD 650** (e.g. Airfare) | Rule *Sales reimbursements over 500*: Alex → Finance Controllers |
| 2 | Alex approves, then `finance@example.com` approves | **Approved** |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-04 · Supervisor who is not at the top (Rina → Sam)
| # | Step | Expected result |
|---|---|---|
| 1 | As `staff@example.com` (Rina) submit USD 50 | Pending with **Sam Employee** (her supervisor) |
| 2 | Sam approves | Approved |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-05 · Engineering: lead only above 1,000
| # | Step | Expected result |
|---|---|---|
| 1 | As `engineer@example.com` submit USD 800 | Alex only (Engineering Leads step skipped) |
| 2 | Submit USD 1,200 | Alex → Engineering Leads (Eka) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-06 · Finance department: CFO, then the Finance group above 1,000
| # | Step | Expected result |
|---|---|---|
| 1 | As `manager@example.com` (Alex, Finance dept) submit USD 300 | Pending with **Carla Wijaya (CFO)** only. Alex never approves his own report |
| 2 | As Alex submit USD 1,500 | Carla → **Finance** group (Fiona) |
| 3 | Carla approves, then Fiona approves | Approved |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-07 · Indonesia: large reimbursement
**Login:** `employee@example.com` → Indonesia Operations
| # | Step | Expected result |
|---|---|---|
| 1 | Submit IDR 2,000,000 | Rule *Reimbursement – Indonesia*: Alex only |
| 2 | Submit IDR **16,000,000** (Airfare) | Rule *Indonesia, large*: Alex → Budi (country.manager@) → Finance Controllers |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-08 · Petty Cash routing
| # | Step | Expected result |
|---|---|---|
| 1 | As Sam (Parent), type **Petty Cash**, total USD 80 | Rule *Petty Cash – small*: Alex only |
| 2 | Same, USD 250 | Rule *Petty Cash – Sales*: Alex → Finance Controllers |
| 3 | As Eko, Petty Cash USD 250 | Engineering Leads → Finance Controllers |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-09 · Reject and resubmit
| # | Step | Expected result |
|---|---|---|
| 1 | Sam submits USD 150; Alex clicks **Reject** without a reason | Refused: a reason is required |
| 2 | Alex rejects with reason `Attach the taxi receipt` | Report back to **Draft**; the reason is shown at the top; e-mail "…was returned to you" to Sam |
| 3 | Sam edits and resubmits | Pending again with Alex; the **document number is unchanged** |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-10 · Rule tester
**Login:** `finance@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Approval rules; in the tester choose Sam Employee (Parent Company), Reimbursement, amount 650 | Shows rule *Sales reimbursements over 500* and approvers Alex → Fiona |
| 2 | Employee Eko, Cash Advance, 2,500 | Rule *Cash Advance – large (USD 2,000+)*: Alex → Carla → Treasury |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-11 · Editing a rule does not change reports in progress
| # | Step | Expected result |
|---|---|---|
| 1 | Sam submits USD 300 (Alex → Dewi) | – |
| 2 | Finance edits *Reimbursement – Sales*, removes Dewi's step, saves | – |
| 3 | Open the pending report | Still shows Alex → Dewi (its chain was fixed at submission) |
| 4 | A new USD 300 submission | Alex only |
| 5 | Put Dewi's step back (Person, Dewi, only above 200) | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-12 · Out-of-office delegation
| # | Step | Expected result |
|---|---|---|
| 1 | As Alex: **Out of office** → delegate to **Eko Engineer** from today to next week | Saved |
| 2 | Sam submits USD 100 | Pending with Alex; e-mail also to Eko |
| 3 | As `engineer@example.com` → Approvals | The report is listed as *Delegated by Alex* |
| 4 | Eko approves | Approved; shows "approved by Eko Engineer on behalf of Alex Manager" |
| 5 | Alex ends the delegation | Eko no longer sees Alex's approvals |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-13 · Approval reminders (technical tester)
| # | Step | Expected result |
|---|---|---|
| 1 | Leave a report pending, then make it 4 days old: `python manage.py shell -c "from datetime import timedelta; from django.utils import timezone; from expenses.models import ExpenseReport; ExpenseReport.all_tenants.filter(status='pending_approval').update(submitted_at=timezone.now()-timedelta(days=4), last_reminded_at=None)"` | – |
| 2 | Run `python manage.py shell -c "from expenses.tasks import send_approval_reminders; send_approval_reminders()"` | A reminder e-mail per pending report in the console ("…has been waiting for your approval since…") |
| 3 | Run step 2 again | No new reminders (once per 3 days) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-14 · Nobody else can approve: fallback to the supervisor chain, then administrators
**Pre:** Fiona is Alex's expense delegate and the **only** member of the Finance group
| # | Step | Expected result |
|---|---|---|
| 1 | As Fiona, enter a reimbursement **for Alex** of USD 1,500 and submit | Pending with Carla (CFO) |
| 2 | Carla approves | The next step is the Finance group, but Fiona entered the report, so she cannot approve it. Alex has no supervisor, so the report goes to the **account administrator**: pending with **Ada Admin**; e-mail to admin@ |
| 3 | As Fiona → Approvals | The report is **not** listed |
| 4 | As `admin@example.com` (Demo Company – Administrator) → Approvals | The report is listed; role "Account administrator: nobody else can approve (step 2 of 2)" |
| 5 | Ada approves | **Approved** |
| 6 | Variation: make **Tara** (Treasury) the delegate of Eko, create a temporary rule (priority 1, Petty Cash) whose only step is the **Treasury** group, remove Fiona from Treasury, and let Tara enter a Petty Cash report for Eko | Pending with **Alex** (Eko's supervisor): "Escalated: nobody else can approve". Undo the temporary changes afterwards |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-15 · Approve from the e-mail
**Pre:** console e-mails visible (`runserver` terminal)
| # | Step | Expected result |
|---|---|---|
| 1 | As Sam submit a reimbursement of USD 150 | The console shows **one e-mail per approver** ("… needs your approval") with *Approve:* and *Reject (with a reason):* links |
| 2 | Open the Approve link in a **private window** (not logged in) | A page with the account logo, "Signed in by this e-mail link as Alex Manager", the lines, total and any policy warnings, and **Approve ER…** / **Reject…** buttons. Nothing has changed yet |
| 3 | Click **Approve** | "Approved. … is fully approved." The report is Approved, by Alex |
| 4 | Open the same link again | "This link can't be used: … has moved on since this e-mail was sent" |
| 5 | Submit another report; open its **Reject** link; press **Reject and return** with an empty reason | "Please give a reason for the rejection." |
| 6 | Enter a reason and press it again | Returned to the employee with that reason |
| 7 | Change one character in a link | "This link is not valid." |
| 8 | Multi-step report (e.g. Sam USD 300: Alex → Dewi): use Alex's link, then Alex's link again | First approves step 1; the second time it has moved on. Dewi gets her own e-mail with her own links |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-16 · Approve or reject several at once
**Login:** `eng.lead@example.com` (Eka, who has many demo reports waiting)
| # | Step | Expected result |
|---|---|---|
| 1 | **Approvals** | A bar "Tick reports to approve or reject several at once", a checkbox on each row and one in the header |
| 2 | Tick two reports | "2 selected"; **Approve selected** enabled; **Reject selected** stays disabled until a reason is typed |
| 3 | **Approve selected**, confirm | "Approved 2 reports: …"; they leave the list (or move to their next step) |
| 4 | Tick one, type a reason, **Reject selected** | "Returned 1 report: …"; the employee gets the reason |
| 5 | Header checkbox | Ticks every report on the page |

**Result:** ☐ Pass ☐ Fail · Notes:

#### APR-17 · Communication
| # | Step | Expected result |
|---|---|---|
| 1 | As Sam open one of his pending reports → **Communication**, write "The taxi was shared", **Add comment** | The comment shows with his name, an *Employee* tag and the time; the approver gets an e-mail "New comment on …" with the text |
| 2 | As the approver open the report and reply | Sam gets the reply by e-mail (the author never gets their own comment) |
| 3 | Open a demo report that was returned (e.g. *[Demo] Trip: returned for a missing detail*) | An exchange between the approver and the employee |
| 4 | As someone who cannot open the report, post to `/reports/<id>/comments/` | 404 |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 9. Cash Advance and settlement (CA)

#### CA-01 · Cash Advance: future dates allowed, no receipts
**Login:** `employee@example.com` (Parent Company)
| # | Step | Expected result |
|---|---|---|
| 1 | New report, type **Cash Advance**; lines for next week: Airfare USD 600, Lodging USD 350, **no receipts** | – |
| 2 | Submit | Submitted (future dates and missing receipts allowed for a Cash Advance). Number in the form **CA/PC/26/nnnn** (the next free number). Chain: Alex → Sales Leadership (Dewi) → Treasury |
| 3 | Alex, Dewi, then `treasury@example.com` approve | **Approved**, posted to NetSuite |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CA-02 · Large Cash Advance needs the CFO
| # | Step | Expected result |
|---|---|---|
| 1 | Sam submits a Cash Advance of USD **2,500** | Rule *Cash Advance – large*: Alex → Carla → Treasury |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CA-03 · Settlement after payment, money returned
**Pre:** CA-01 approved. Mark it **paid** from NetSuite (NS-04) using its NetSuite internal ID
| # | Step | Expected result |
|---|---|---|
| 1 | As Sam open the paid Cash Advance | Status **Paid**; button **Create Settlement** |
| 2 | Click **Create Settlement** | A settlement draft with exactly the advance's lines (Airfare 600, Lodging 350). Number in the form **ST/PC/26/nnnn/SLS** (Sam's department prefix at the end) |
| 3 | Try to add or remove a line | Not possible: only actual amounts and receipts can change |
| 4 | Actual amounts: Airfare 600 (receipt), Lodging **0** | Advance 950, actual 600: **350 to return** |
| 5 | Submit without a return date or proof | Submitted with a **warning** that the return payment date and transfer proof are missing |
| 6 | Chain | Rule *Cash Advance settlements*: Alex → Treasury |
| 7 | Open the Cash Advance again | **Create Settlement** is gone; a link **Settlement ST/PC/26/…/SLS** shows instead (one settlement per advance) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CA-04 · Settlement with nothing spent
| # | Step | Expected result |
|---|---|---|
| 1 | On another paid advance, create a settlement with every actual amount 0, a return date and proof; submit and approve | Approved; **"Nothing to post"**: no expense report is created in NetSuite (the whole advance is returned) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CA-05 · Cash advance policy
**Login:** `admin@example.com`, then `employee@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → **Cash advance policy** | One row: Maximum open advances 3, Maximum outstanding IDR 45,000,000.00, USD 3,000.00; Settle within 30 days; Blocks submission; Reminders after 30, 60, 90 days |
| 2 | Open it; type `soon` in *Remind after (days)*; Save | Refused: "Enter whole numbers of days separated by commas…" |
| 3 | As Sam (Parent Company), open his Cash Advance draft *Advance: … (planning)* | Expense policy in red: "already has N open Cash Advances (…); the maximum is 3", "would total … over the maximum of 3,000.00 USD", and "… was paid N days ago and is not settled yet (settle within 30 days)" |
| 4 | Try **Submit for approval** | Not submitted; the same messages |
| 5 | As admin untick **Block submission**, save; as Sam submit again | Submitted; the messages are now warnings, and the approver sees them on Approvals and on the report |
| 6 | As an approver of a pending advance, open it | The same facts shown as warnings (they never block an approver) |
| 7 | Tick **Block submission** again | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### CA-06 · Settlement reminders (technical tester)
| # | Step | Expected result |
|---|---|---|
| 1 | Run `python manage.py shell -c "from expenses.tasks import send_settlement_reminders; print(send_settlement_reminders())"` | One e-mail per open advance that passed a new threshold: "Please settle your Cash Advance …", to the employee (and delegate). For advances older than the last threshold (90 days) the supervisor is copied |
| 2 | Run it again | No new reminders (each threshold once) |
| 3 | Hand in a settlement for one of them (submit it) and move another day | That advance gets no more reminders |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 10. Expense delegates (DEL)

#### DEL-01 · Set expense delegates
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Employees | Column *Expense delegates*: Alex Manager shows Fiona Finance |
| 2 | Open **Eko Engineer** | *Expense delegates* checklist with a filter box and "*n* selected" |
| 3 | Tick **Rina Staff**, save | Eko's row shows Rina |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DEL-02 · Delegate enters a report for someone else
**Login:** `finance@example.com` (Fiona, delegate of Alex)
| # | Step | Expected result |
|---|---|---|
| 1 | My reports | **One** New report button; an **Employee** filter |
| 2 | New report | No Employee choice (Alex is the only person she can enter for), so the report is for **Alex Manager**: segments show Parent Company, Finance, Headquarters |
| 3 | Fill a line (Meals USD 40, receipt), Cost center Head Office, **Save & submit for approval** | Submitted; the report shows **Entered by Fiona Finance**. Approver: Carla (rule *Reimbursement – Finance*) |
| 4 | As Alex, My reports | The report is Alex's; he can see it |
| 5 | When approved, check the console | E-mail goes to Alex **and** Fiona |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DEL-03 · A delegate never approves what they entered
| # | Step | Expected result |
|---|---|---|
| 1 | Rina (delegate of Eko after DEL-01) enters a report for Eko | Pending with Alex |
| 2 | Create a temporary rule (priority 1) whose only step is the person **Rina Staff** and submit another report as Rina for Eko | Rina does **not** see it in Approvals (she entered it) |
| 3 | Delete the temporary rule | – |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 11. Who sees which reports (VIS)

#### VIS-01 · Default: own and employee's subordinates
| # | Step | Expected result |
|---|---|---|
| 1 | As Alex (Employee role) → **Team reports** | Reports of everyone below him: Sam and Rina, Eko, Dewi's Sales East/West teams, Eka's engineers (incl. Rudi under Oscar), Budi's Indonesian team. **Not** Carla's Finance team (not below Alex). No drafts |
| 2 | As Sam → Team reports | Rina's only |
| 2a | As Dewi (`sales.director@`) → Team reports | Andi, Putri, Bayu and Citra |
| 3 | As Rina | No Team reports menu item (nobody below her) |
| 4 | As Rina, open Sam's report by URL | **404** |

**Result:** ☐ Pass ☐ Fail · Notes:

#### VIS-02 · Restriction None
| # | Step | Expected result |
|---|---|---|
| 1 | As Fiona (Finance role: restriction None) → Team reports | Every submitted report in Demo Company |

**Result:** ☐ Pass ☐ Fail · Notes:

#### VIS-03 · Own and segment's subordinates
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Roles → New role `Sales viewer`; **Restrictions** tab: **Own and segment's subordinates**, Restrict by **Department** | Saving without any *Restrict by* ticked is refused |
| 2 | Setup → Users → Eko: give him **Sales viewer** | – |
| 3 | As Eko switch to **Demo Company – Sales viewer** → Team reports | Engineering reports and those of departments below Engineering. **Not** Sales reports |
| 4 | Change Eko's role to **Own and unassigned** + Department | Engineering reports plus reports with no department |
| 5 | As Eko switch back to **Employee** | Back to his subordinates only (none) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### VIS-04 · Approvers always see what they approve
| # | Step | Expected result |
|---|---|---|
| 1 | Dewi (no team, no role) approves a Sam report (APR-02) | She can open that report from Approvals, but not other reports |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 12. Document numbering (DN)

#### DN-01 · One row per type; no New or Delete
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → **Document numbering** | Exactly four rows: Cash Advance, Petty Cash, Reimbursement, Settlement. Columns: In use, Prefix, Suffix, Minimum digits, Example, Restarts at 1. **No New button** |
| 2 | Open **Reimbursement** | Document type is locked; **no Delete button** |
| 3 | Type `/setup/document-numbering/new/` | **403** |
| 4 | Switch to **Second Company** → Document numbering | Four rows, none **In use**; Example shows `ER-00012` |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DN-02 · Invalid parameter is reported when leaving the field
| # | Step | Expected result |
|---|---|---|
| 1 | In Reimbursement, change Prefix to `RB/{dddd}/` and press Tab | Under the field at once: "{dddd} is invalid. Valid parameters are: {subsidiary}, {department}, {class}, {location}, {yyyy}, {yy}, {mm}, {dd}." |
| 2 | Click **Save** anyway | Not saved; the same message from the server |
| 3 | Prefix `RB/{yy` (no closing brace) | "Curly braces are only used around a parameter…" |
| 4 | Restore `RB/{subsidiary}/{yy}{mm}/` | Message disappears when you leave the field |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DN-03 · Example and restart preview
| # | Step | Expected result |
|---|---|---|
| 1 | Type Prefix `EXP-{yyyy}-`, Suffix empty, Minimum digits 5 | Example: `EXP-2026-00001`; restarts: **Every year** |
| 2 | Prefix `EXP-` only | Restarts: **Never** |
| 3 | Prefix `EXP-{mm}-`, Suffix `/{location}` | **Every month; separately per location** |
| 4 | Cancel without saving | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DN-04 · Number given on the first save; restarts by month
**Login:** `employee@example.com` (Parent Company)
| # | Step | Expected result |
|---|---|---|
| 1 | New reimbursement dated **30 Nov 2026**, save draft | `RB/PC/2611/nnnn` (the next free November number) |
| 2 | New reimbursement dated **1 Dec 2026** | `RB/PC/2612/…` (December has its own counter) |
| 3 | New reimbursement on **Indonesia Operations** | `RB/ID/2612/…` (separate counter per subsidiary) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DN-05 · Renumbering a draft; never after submission
| # | Step | Expected result |
|---|---|---|
| 1 | Save a draft reimbursement (gets `RB/PC/…`) | – |
| 2 | Edit it, change the type to **Petty Cash**, save | New number `PC/HQ/2026/…` (petty cash, location Headquarters) |
| 3 | Submit it, have it rejected, change the type back to Reimbursement and save | Number **stays** `PC/HQ/2026/…` (fixed once submitted) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DN-06 · Type not in use keeps the portal reference
| # | Step | Expected result |
|---|---|---|
| 1 | As admin untick **Use this numbering** on Petty Cash, save | List: In use empty, Example `ER-00012` |
| 2 | As Sam create a Petty Cash draft | Number `ER-000nn` (the portal reference) |
| 3 | Tick **Use this numbering** again | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DN-07 · Search by document number
| # | Step | Expected result |
|---|---|---|
| 1 | My reports → Transaction number `RB/PC` → Search | Only reports whose number contains `RB/PC` |
| 2 | Search the number of a report you created, or its NetSuite number (e.g. `EXP1000`) | The matching report |

**Result:** ☐ Pass ☐ Fail · Notes:

#### DN-08 · Send the number to NetSuite as the Transaction Number
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Approve a reimbursement with *Send the document number to NetSuite* **off** | NetSuite number `EXP…`; the report shows both numbers |
| 2 | Setup → NetSuite connection: tick **Send the document number to NetSuite**, save | – |
| 3 | Approve another reimbursement | Integration log payload contains `tranId: "RB/PC/…"`; the NetSuite number equals the document number |
| 4 | Untick the option again | – |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 13. NetSuite data, prefixes and trees (SEG)

#### SEG-01 · Lists as an indented tree
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → NetSuite data → **Subsidiaries** | Parent Company, then ↳ **Indonesia Operations** indented below it; Parent column filled |
| 2 | **Departments** | Engineering, Finance, Sales, then ↳ Sales East and ↳ Sales West indented under Sales |
| 3 | **Locations** | Headquarters, Jakarta Office, ↳ Jakarta Warehouse |
| 4 | Search departments for `East` | Only Sales East, still indented |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SEG-02 · Trees in checklists and dropdowns
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Category limits → New | Departments / Classes / Locations checklists in **one column**, children indented under their parent (Sales → ↳ Sales East, ↳ Sales West) |
| 2 | Setup → Approval rules → New rule; open the Subsidiary, Department and Location dropdowns | Options indented: `↳ Indonesia Operations`, `↳ Sales East`, `↳ Jakarta Warehouse` under their parents |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SEG-03 · Document number prefix from NetSuite, with override
| # | Step | Expected result |
|---|---|---|
| 1 | Open subsidiary **Parent Company** | Name, Parent, Currency read-only ("From NetSuite."); Document number prefix **PC**; help text "NetSuite's Transaction Prefix: “PC”" |
| 2 | Change the prefix to `PARENT`, save | List shows `PARENT (NetSuite: PC)` |
| 3 | NetSuite integration → **Refresh reference data** | Prefix stays `PARENT` (override kept) |
| 4 | Set it back to `PC`, save | List shows `PC` (follows NetSuite again) |
| 5 | Open department **Sales**, enter `S{` | Refused: "A prefix cannot contain curly braces." |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SEG-04 · NetSuite data is otherwise read-only
| # | Step | Expected result |
|---|---|---|
| 1 | Open Currencies, Transaction types, Accounting periods, Exchange rates | Read-only pages; no Save button |
| 2 | Setup → Expense categories → Meals | Only *Receipt required* can be changed |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 14. Setup pages and permissions (SET)

#### SET-01 · Roles: permission tabs
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Roles → **Finance** | Tabs **Transactions / Lists / Setup / Restrictions**, each tab label with a count |
| 2 | Transactions tab | Expense reports with View/Add/Change/Delete and **Push to NetSuite**. No separate row for expense lines |
| 3 | Setup tab | Approval rules, Approval groups, Category limits, Custom fields, Document numbering, Users, Roles, NetSuite connection… No separate rows for rule steps or custom field options |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SET-02 · No privilege escalation
| # | Step | Expected result |
|---|---|---|
| 1 | As admin create role `Limits admin` with all Category limit permissions **and** *Change role*; give it to **Fiona** | – |
| 2 | As Fiona switch to **Limits admin**, open Roles → a new role | She can only tick permissions she holds in that role (category limits, roles). Others are not offered |
| 3 | She cannot tick *Account administrator* on Users, nor edit administrators | Refused |
| 4 | Remove *Limits admin* from Fiona | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SET-03 · Users: shared login
**Login:** `admin@second.example.com` (Second Company)
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Users → New: e-mail `staff@example.com` | Message: this login already exists in another account; it is given access with the same password. Name/e-mail/password are not editable ("shared with other accounts") |
| 2 | Log in as `staff@example.com` | Rina can now switch to Second Company |
| 3 | In Second Company untick **Active** for Rina | She can no longer open Second Company; her Demo Company access is unchanged |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SET-04 · Category limit form
**Login:** `finance@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Category limits → New: Airfare, USD, 1,000, **Block submission** ticked, Department **Engineering** | Saved; list shows "Blocks submission", Departments Engineering, Classes All, Locations All |
| 2 | As Eko submit Airfare USD 1,200 | Error: over the Airfare limit (Engineering) |
| 3 | Delete the limit | – |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SET-05 · Approval groups and the Finance group
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → Approval groups | Finance (Finance group ✓), Finance Controllers, Treasury, Sales Leadership, Engineering Leads, with members |
| 2 | Tick *Finance group* on **Treasury** and save | Treasury becomes the Finance group and **Finance** is no longer ticked (there is only one) |
| 2a | Tick *Finance group* on **Finance** again | Back as before |
| 3 | Try to delete **Treasury** | Refused: still in use by approval rules |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SET-06 · Audit trail
| # | Step | Expected result |
|---|---|---|
| 1 | Edit any approval rule, save, reopen it | **History** at the bottom: Changed, by you, date and time |
| 2 | Open an approved report | History lists Created, Submitted (with rule name), Approved, Posted to NetSuite as … |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 15. NetSuite integration (NS)

#### NS-01 · Test connection (demo mode)
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Setup → NetSuite connection | Sign-in **Demo (no NetSuite, simulated)** |
| 2 | **Test connection** | Success message |

**Result:** ☐ Pass ☐ Fail · Notes:

#### NS-02 · Posting on approval and the integration log
**Login:** `finance@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | After APR-01, open **NetSuite integration** | Entries *Push expense report* and *Read expense report number*, outbound, success, with endpoint `…/record/v1/expenseReport/eid:EXPPORTAL-…?replace=expense` |
| 2 | Open the push entry | Payload: `entity`, `tranDate`, `memo`, `subsidiary`, `department`, `class`, `location`, `supervisorApproval: true`, `expense.items[]` with `foreignAmount`, `exchangeRate`, `amount` |
| 3 | Open the report | Sync status **Posted to NetSuite**; NetSuite number and internal ID |

**Result:** ☐ Pass ☐ Fail · Notes:

#### NS-03 · Failed push and re-send
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Make a test key: `openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out test-key.pem`. Setup → NetSuite connection: **OAuth 2.0**, account ID `TEST123`, client ID `x`, certificate ID `x`, paste the contents of `test-key.pem`; save | Saved. **Test connection** fails with a message (NetSuite account TEST123 cannot be reached or refuses the token) |
| 2 | Approve a report | Report Approved; sync status **Sync failed** with the error |
| 3 | NetSuite integration → **Failed only** | The failed call and the report under failed/queued |
| 4 | Switch the connection back to **Demo**, save; click **Send** on the report | Posted; status **Posted to NetSuite** |

**Result:** ☐ Pass ☐ Fail · Notes:

#### NS-04 · Paid status from NetSuite (technical tester)
**Pre:** an approved, posted report; note its **NetSuite internal ID** (e.g. 1000)
| # | Step | Expected result |
|---|---|---|
| 1 | As admin, NetSuite connection → **Create key**; copy the key shown once | Page shows "set (ends in …)" |
| 2 | `curl -X POST http://127.0.0.1:8000/api/v1/netsuite/expense-report-status/ -H "Authorization: Api-Key <key>" -H "Content-Type: application/json" -d '{"ns_internal_id":"1000","status":"paid","paid_date":"2026-12-01","payment_reference":"BP-77"}'` | `200`; the report is **Paid** on 1 Dec 2026, payment BP-77; e-mail "…has been paid" |
| 3 | Send the same request again | `200`, `changed: false` (no duplicate e-mail) |
| 4 | Send `"status":"approved"` | Back to **Approved** (payment reversed); e-mail "payment … was reversed" |
| 5 | Send with a wrong key | `401` |
| 6 | Send `"status":"paid"` without `paid_date` | `400` |

**Result:** ☐ Pass ☐ Fail · Notes:

#### NS-05 · Transaction deleted in NetSuite → reject → new transaction
| # | Step | Expected result |
|---|---|---|
| 1 | `curl -X POST http://127.0.0.1:8000/api/v1/netsuite/expense-report-deleted/ -H "Authorization: Api-Key <key>" -H "Content-Type: application/json" -d '{"ns_internal_id":"1000","deleted_by":"Jane AP"}'` | `200`. Report shows **Deleted in NetSuite** by Jane AP; NetSuite number cleared; e-mail to the employee |
| 2 | Try **Send** | Refused: reject it first |
| 3 | The approver rejects it with a reason; the employee resubmits; approvers approve | A **new** NetSuite transaction (new internal ID and number) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### NS-06 · Refresh reference data
| # | Step | Expected result |
|---|---|---|
| 1 | NetSuite integration → **Refresh reference data** | Success; log entries *Pull reference data: …* for currencies, departments, subsidiaries, employees, rates, periods, transaction types |
| 2 | Setup → NetSuite data → any tab | *Last synced* updated |

**Result:** ☐ Pass ☐ Fail · Notes:

#### NS-07 · A private key that cannot be read
**Login:** `admin@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | NetSuite connection: OAuth 2.0, account ID `TEST123`, client ID `x`, certificate ID `x`, private key text `-----BEGIN PRIVATE KEY-----` / `abc` / `-----END PRIVATE KEY-----`; save | **Refused**: "This private key cannot be read. Paste the whole private key file, from -----BEGIN PRIVATE KEY----- to -----END PRIVATE KEY-----." The previous connection settings are kept |
| 2 | A password-protected key | Refused: "This private key is protected with a password…" |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 15a. Saved searches (SS)

#### SS-01 · Ready-made searches
**Login:** `finance@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Menu **Searches → Saved searches** | Four searches marked *Ready-made*, audience *Everyone in the account*, owner *System* |
| 2 | Open **Cash Advance Aging** | Criteria chips: Type kind any of Cash Advance · Settlement is false · Status any of Paid · Settlement status none of Approved, Paid. About 100 open advances (two per employee record plus those with a settlement draft or pending), sorted by **Days outstanding**, highest first. The **Aging** column shows all four buckets; *Settlement status* is empty, Draft or Pending Approval, never Approved or Paid |
| 3 | Click a number | Opens that Cash Advance; it is Paid and has no approved settlement |
| 4 | Edit → Results: set Employee **Group**, Aging **Group**, Number **Count**, Total **Sum**, clear the others; **Save as** (or Save & run on a copy) | One row per employee and bucket, with counts, sums and a **Total** row |
| 5 | Open **Pending approval by approver** | One row per approver (e.g. Alex Manager, Carla Wijaya (CFO), Dewi Santoso, Eka Pratama, Finance) with number of reports, total and oldest submission date, and a **Total** row |
| 6 | Open **Failed NetSuite postings** | About 50 reports, each with 3 attempts and "Token request failed (401)…" |
| 7 | Open **Spending by department this month** | Approved and paid reports dated this month, grouped by department and currency, with a total |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SS-02 · Results follow what the person may see
| # | Step | Expected result |
|---|---|---|
| 1 | As `employee@example.com` (Sam, Parent Company) open **Cash Advance Aging** | Only his own open advances (both subsidiaries) and Rina's |
| 2 | As `engineer@example.com` (Eko) | Only Eko's own open advances |
| 3 | As Eko, open **Edit** on the search by URL (`/searches/<id>/edit/`) | 403 (only people with permission to change saved searches) |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SS-03 · Build a search: criteria, columns, sort
**Login:** `finance@example.com`
| # | Step | Expected result |
|---|---|---|
| 1 | Saved searches → **New saved search**; Name `Meals over 50`; Search type **Expense report line** | – |
| 2 | Criteria: *Category* **any of** Meals; *Amount* **>** 50; *Date* (Report) **is in** *the last 90 days* | Each condition offers only what fits the field (lists get a multi-select, dates get periods) |
| 3 | Results: Number, Employee, Expense date, Category, Amount; Sort by **Amount**, Descending | – |
| 4 | Type a field with an invalid value (e.g. *Amount* > `abc`) and **Save & run** | Not saved: "…abc is not a number." Your rows are kept |
| 5 | Correct it, **Save & run** | Results show only Meals lines over 50, largest first; clicking a row opens its report |
| 6 | **Export CSV** | A CSV file with the same columns and every row (all pages); amounts unformatted |
| 7 | On the results page, **Save as** | A new search pre-filled as "Meals over 50 (copy)" |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SS-04 · Summary search
| # | Step | Expected result |
|---|---|---|
| 1 | New search, type Expense report, criteria *Status* any of Approved, Paid | – |
| 2 | Results: Employee **Group**, Currency **Group**, Number **Count**, Total **Sum**, Date **Max** | – |
| 3 | Set one column's summary back to "–" and save | Refused: "In a summary search every result column needs a summary type…" |
| 4 | Restore it, **Save & run** | One row per employee and currency with count, sum and latest date; a **Total** row with the counts and sums |
| 5 | Set *Purpose* with **Sum** | Refused: "Sum needs a number field." |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SS-05 · Segments including children, empty values and custom fields
| # | Step | Expected result |
|---|---|---|
| 1 | Criteria *Department* **any of, including children** Sales | Reports of Sales, Sales East and Sales West |
| 2 | *Department* **none of** Sales | Includes reports with **no** department (like NetSuite) |
| 3 | Criteria *Cost center* (custom field) any of **Head Office** | Only reports with that cost center; the column shows the option name |
| 4 | Criteria *Days since paid* **>** 60 | Only reports paid more than 60 days ago |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SS-06 · Audience, menu and permissions
| # | Step | Expected result |
|---|---|---|
| 1 | As Fiona, edit *Meals over 50*: Audience **Selected roles** without a role | Refused: "Choose at least one role." |
| 2 | Audience **Everyone in the account**, tick **Show in the menu**, save | The search appears under **Searches** in the left menu, for Fiona and every user |
| 3 | As Sam, open it from the menu | Runs; only reports Sam may see |
| 4 | As admin, give the **Employee**-only user Eko a role with *Add* on Saved searches (Roles → Lists tab → Saved searches) | – |
| 5 | As Eko create a search | Audience offers only **Only me**; no *Show in the menu*. Fiona does not see Eko's private search |
| 6 | As Fiona delete *Meals over 50* | Removed from the list and the menu |

**Result:** ☐ Pass ☐ Fail · Notes:

#### SS-07 · API
| # | Step | Expected result |
|---|---|---|
| 1 | `GET /api/v1/saved-searches/` with Fiona's token | The searches she may run |
| 2 | `GET /api/v1/saved-searches/<id>/results/?page=1` | `columns`, `rows` (with `report_id`), `total` (summaries), `count`, `page`, `pages` |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 16. Search (SR)

#### SR-01 · Number and date range
**Login:** `finance@example.com` (Team reports)
| # | Step | Expected result |
|---|---|---|
| 1 | Date from 1 Dec 2026, Date to 31 Dec 2026 | Only reports dated in December |
| 2 | Add status tab **Approved** | Both filters apply |
| 3 | Transaction number `12` | Reports `ER-00012`, numbers containing 12, NetSuite numbers containing 12 |
| 4 | **Clear** | All reports again |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 17. REST API (API) – technical tester

Open http://127.0.0.1:8000/api/v1/docs/ (Swagger).

#### API-01 · Login, roles and profile
| # | Step | Expected result |
|---|---|---|
| 1 | `curl -X POST http://127.0.0.1:8000/api/v1/auth/token/ -H "Content-Type: application/json" -d '{"username":"employee@example.com","password":"demo1234"}'` | `access` and `refresh` tokens |
| 2 | `GET /api/v1/me/` with `Authorization: Bearer <access>` | `roles` (keys like `1:employee`), two `employees` (Parent Company and Indonesia Operations) |
| 3 | Same with header `X-Role: 999:admin` | `403` "X-Role is not one of your roles" |
| 4 | 11 wrong logins within a minute | `429` on the 11th |

**Result:** ☐ Pass ☐ Fail · Notes:

#### API-02 · Create, submit and the permissions object
| # | Step | Expected result |
|---|---|---|
| 1 | `GET /api/v1/expense-categories/` and `/currencies/` | IDs for Meals and USD |
| 2 | `POST /api/v1/reports/` with `{"employee": <Parent Company employee id>, "tran_date": "2026-12-01", "purpose": "API test", "custom_fields": {"cost_center": "1"}, "lines": [{"expense_date": "2026-12-01", "category": <Meals id>, "currency": <USD id>, "amount": "25.00"}]}` | `201`; `document_number` e.g. `RB/PC/2612/…`; `permissions.can_submit: true` |
| 3 | Upload a receipt: `POST /api/v1/reports/<id>/lines/<line id>/receipt/` (multipart `file=@receipt.jpg`) | Success (2xx); the line now has a receipt |
| 4 | `POST /api/v1/reports/<id>/submit/` | `200`; status `pending_approval` |
| 5 | As Rina, `GET /api/v1/reports/<id>/` | `404` |

**Result:** ☐ Pass ☐ Fail · Notes:

#### API-03 · Idempotency
| # | Step | Expected result |
|---|---|---|
| 1 | Send the step-2 POST of API-02 with header `Idempotency-Key: 6f1c…` (any new UUID) | `201` |
| 2 | Send exactly the same request again | Same response, header `Idempotent-Replayed: true`; **no second report** |
| 3 | Same key with a different purpose | `422` |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 18. E-mail notifications (MAIL)

Check the `runserver` console after each step.

| ID | Trigger | Expected e-mail |
|---|---|---|
| MAIL-01 | Report submitted | To the current approver(s) and their out-of-office delegate: "<number> from <employee> needs your approval", with purpose, date, subsidiary, total and an *Open* link |
| MAIL-02 | Approved (final step) | To the employee and the delegate who entered it: "…was approved" |
| MAIL-03 | Rejected | "…was returned to you for changes", with the reason |
| MAIL-04 | Paid / payment reversed (NS-04) | "…has been paid. Payment date: … Payment: BP-77." / "payment was reversed" |
| MAIL-09 | Set Sam's language to Bahasa Indonesia (Security & language), then submit a report he approves | His e-mail arrives in Indonesian ("… memerlukan persetujuan Anda"); English recipients of the same event get English |
| MAIL-05 | Deleted in NetSuite (NS-05) | To the employee, naming who deleted it |
| MAIL-06 | Reminder (APR-13) | "…has been waiting for your approval since…", with Approve / Reject links |
| MAIL-07 | New comment (APR-17) | "New comment on …" to everyone involved except the author |
| MAIL-08 | Settlement reminder (CA-06) | "Please settle your Cash Advance …"; the last one copies the supervisor |

Each e-mail has a plain-text and an HTML part; the link opens the report.

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 19. Security spot checks (SEC)

| ID | Step | Expected result |
|---|---|---|
| SEC-01 | As Sam open `/setup/roles/` | 403 |
| SEC-02 | As Sam open a report of another account or a colleague outside his team by URL | 404 |
| SEC-03 | As Sam open `/receipts/<line id>/` of a report he cannot see | 404 |
| SEC-04 | Log out and press the browser Back button, then reload | Login page, no data |
| SEC-05 | Setup → NetSuite connection after saving a private key | The key is never shown again ("stored – leave empty to keep") |
| SEC-06 | `GET /api/v1/reports/` without a token | 401 |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 19a. Production hardening (HARD)

| ID | Step | Expected result |
|---|---|---|
| HARD-01 | Sign in as `staff@example.com` with a wrong password 5 times | The 5th attempt shows "Too many failed sign-in attempts… blocked for 15 minutes" |
| HARD-02 | Now sign in with the right password | Still refused with the same message |
| HARD-03 | As `platform@example.com`: Django admin → Login attempts, filter *Failed*, select the rows, action *Unlock* | `staff@` can sign in again |
| HARD-04 | Enter a wrong two-factor code 5 times (for a login with 2FA) | Back to sign-in; the address is locked as in HARD-01 |
| HARD-05 | Open any page with the browser's developer tools → Console | No "Content Security Policy" errors; response header `Content-Security-Policy` present |
| HARD-06 | Delete a draft, change the *Employee* filter, click a report row | Confirmation dialog, filter submits, row opens (all without inline scripts) |
| HARD-07 | Sign-in page: switch the language to *Bahasa Indonesia* | Page in Indonesian ("Masuk", "Lupa kata sandi?") |
| HARD-08 | As `admin@second.example.com` (Second Company's default language is Indonesian) | Menu and pages in Indonesian; amounts like `1.234,50`, dates like `1 Des. 2026` |
| HARD-09 | Security & language → Language = English | Pages switch to English for this login in every account |
| HARD-10 | As admin: Account settings → Default language | The choice applies to everyone who has not picked a language |
| HARD-11 | Account settings → *Export all data*, wait a minute, refresh | A *Ready* export with *Download*; the zip has README, one CSV per record type, `users.csv` and `receipts/<number>/…` |
| HARD-12 | As Second Company's admin open the download link of Demo Company's export | 404 |
| HARD-13 | Django admin → Accounts → select an *active* account → *Delete permanently…* | Refused: "Deactivate … first" |
| HARD-14 | Untick *Active*, run the action again, type a wrong account ID | Nothing deleted |
| HARD-15 | Type the right ID (use a throw-away account) | Account, its data and logins without another account are gone; other accounts unchanged |
| HARD-16 | `curl -X POST /webhooks/email/postmark/<EMAIL_WEBHOOK_TOKEN>/ -d '{"RecordType":"Bounce","Type":"HardBounce","Email":"sam@example.com"}'` | `{"suppressed": 1}`; Sam sees the bounce banner; Users list shows "(bounces)"; his approvals show "not notified" |
| HARD-17 | Account settings → E-mail delivery → *Clear* for Sam | He receives e-mails again |
| HARD-18 | Same webhook with a wrong token | 403 |
| HARD-19 | `GET /healthz/deep/?token=<HEALTHZ_TOKEN>` with the worker running | 200, every check ok |
| HARD-20 | Stop the worker for 30 minutes, call it again | 503, `worker` failing; the owners get one alert e-mail when it was running, and "Resolved" after restarting |
| HARD-21 | Django admin → System status | The live checks at the top |
| HARD-22 | SSO (needs a test tenant of Entra ID / Google / Okta): Setup → Account settings → Single sign-on, enter issuer, client ID/secret, domain; register the redirect URI shown | Saved (the issuer is checked) |
| HARD-23 | Sign out → *Sign in with single sign-on* → work e-mail | Sent to the provider; back signed in to that account without the ClaimBucket 2FA step |
| HARD-24 | An active employee without a login signs in with SSO | A login is created and works |
| HARD-25 | Tick *Require single sign-on*; an employee signs in with a password | Sent to single sign-on; an account administrator can still use the password |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 19b. Spending features (SPD)

| ID | Step | Expected result |
|---|---|---|
| SPD-01 | As admin open Expense → Dashboard | Spent, reports, waiting, approval time; monthly bars; By Category; Top spenders; Budget against actual |
| SPD-02 | Change Breakdown to Department, then Cost center | Bars per department / per cost center; *Show as table* lists the figures |
| SPD-03 | As `staff@example.com` open the Dashboard | Only Rina's own spending |
| SPD-04 | Dashboard on a phone | Charts fit the width; the budget table scrolls sideways |
| SPD-05 | Setup → Budgets: new monthly budget 100 USD for Sales, warning | Saved |
| SPD-06 | As a Sales employee enter a report over 100 USD this month | Expense policy shows "Budget …: … this report adds …, … over budget"; Submit still works |
| SPD-07 | Tick *Block submission* on the budget and try again | Submit refused with the same message |
| SPD-08 | Setup → Corporate cards → New: Sam, last 4 digits 4403 (demo already has it) | Saved; duplicate last 4 digits refused |
| SPD-09 | Setup → Card transactions → Import statement with a CSV (Date, Merchant, Amount, Currency, Card, Reference) | "*n* imported"; a second import of the same file: all skipped as already imported |
| SPD-10 | Import a row with an unknown card | Listed under *Unknown card*; edit it and choose the card: it goes to that card holder |
| SPD-11 | As `employee@example.com`: Expense → Card transactions (badge with a count) | Open charges; tick two, choose a category, *Add to report*: a draft opens with two Card lines |
| SPD-12 | On the report form, try to change a card line's amount | Amount, date and currency cannot be changed; line shows *Card* on the report |
| SPD-13 | Report detail | "… paid by corporate card · … to reimburse"; after approval NetSuite receives the lines as Non-reimbursable |
| SPD-14 | Delete the draft | The charges are back under Card transactions |
| SPD-15 | On a report click *Repeat monthly* | Recurring report created; Expense → Recurring reports lists it with the next date |
| SPD-16 | Change the day to today's day (or run `python manage.py shell -c "from expenses.tasks import create_recurring_reports as r; r()"` when it is due) | A new draft with the same lines; e-mail "Your monthly report … is ready" |
| SPD-17 | Setup → Approval rules → New: condition Cost center = Sales East | Rule shows "Cost center: Sales East"; the rule tester with that cost center picks the rule |
| SPD-18 | Setup → Category limits: Meals 250 USD for cost center Head Office (demo) | A Meals line of 200 USD with cost center Head Office: no warning; with another cost center: over the general limit |
| SPD-19 | Mobile app (or curl): open `/accounts/sso/?email=…&app_redirect=claimbucket://sso&code_challenge=…`, sign in at the provider | Browser opens `claimbucket://sso?code=…`; `POST /api/v1/auth/sso/token/` with the verifier returns tokens; a second use of the code fails |

| SPD-20 | As Alex on a report waiting for him: in Communication type `Hi @fi` | A list shows Fiona Finance (only people who can open the report) |
| SPD-21 | Press Enter, finish the sentence and *Add comment* | "@Fiona Finance" is highlighted; Fiona gets "Alex Manager mentioned you on …"; Sam gets "New comment on …" |
| SPD-22 | Click *Reply* under the comment, write and send | The reply appears under the comment; Sam and Fiona get an e-mail saying Alex replied |
| SPD-23 | Type `@eve` (someone who cannot see the report) | "Nobody with that name can see this report" |

| SPD-24 | As Sam delete a draft with two lines; as admin open Setup → Deleted records | One row: the report, deleted by Sam, from Web, "2 parts" |
| SPD-25 | Open the row | Every value of the report, the two lines deleted with it, and its history |
| SPD-26 | Filter by record type, person and dates; *Export CSV* | The list narrows; the CSV has the same rows |
| SPD-27 | Delete a draft through the API (mobile app) | The row shows *API* |
| SPD-28 | As a user without the permission open `/setup/deleted-records/` | 403; give their role *Deleted records: View* → the page opens |
| SPD-29 | Change a role's permissions and a user's roles; open the role / user | Their History shows who changed what |

**Result:** ☐ Pass ☐ Fail · Notes:

---

## 20. Sign-off

| Area | Cases | Passed | Failed | Tester | Date |
|---|---|---|---|---|---|
| Login and accounts (AUTH, MT, UI) | 14 | | | | |
| Report entry and custom fields (ER, CF) | 14 | | | | |
| Policy checks (POL) | 8 | | | | |
| Approval (APR) | 17 | | | | |
| Cash Advance (CA) | 6 | | | | |
| Delegates and visibility (DEL, VIS) | 7 | | | | |
| Document numbering and segments (DN, SEG) | 12 | | | | |
| Setup (SET) | 6 | | | | |
| Production hardening (HARD) | 25 | | | | |
| Spending features (SPD) | 29 | | | | |
| Saved searches (SS) | 7 | | | | |
| NetSuite integration (NS) | 7 | | | | |
| Search, API, e-mail, security (SR, API, MAIL, SEC) | 6 groups | | | | |

**Known issues:** none open. APR-14 and NS-07 were found while writing this script and have been fixed.

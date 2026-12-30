# Askiy utility data bot: prototype v2

A working model of the design in `../04-design-document.pdf`: one application, one database, a job queue that is a table, and two kinds of worker. The first prototype is kept unchanged in `../prototype`. It runs entirely on this machine against a **mock utility portal**. It never contacts a real utility website.

## Run it

```
pip install -r requirements.txt
python -m streamlit run app.py
```

Streamlit opens the control room in the browser. The first visit asks you to create an operator: choose a username and a password of at least 12 characters, then scan the QR code with an authenticator app and enter the code it shows. Every later visit needs the password and a fresh code.

If you lose the authenticator, stop the app and delete the `data/` folder to start again. For a demo without a phone, start the app with the environment variable `ASKIY_DEMO_AUTH=1` and the sign-in screen shows the current code.

The mock utility portal starts with it at http://127.0.0.1:5077 and can be opened like a normal website. Sign-in details for it are on the "Connect and consent" screen.

To check the engine without the UI:

```
python tests/smoke.py        # 103 end-to-end checks of the engine
python tests/ui_check.py     # signs in, renders every screen and drives a short scenario
```

Both tests wipe the `data/` folder first, including operator accounts. Stop the app before running them, because they need the mock portal's port.

## What is in here

| Path | What it is |
|---|---|
| `mock_portal/` | Four made-up utilities on one local web server: logins, 2FA by authenticator, SMS and email, account lockout after 3 bad logins, two page layouts, fault switches, a Green Button style API. |
| `askiybot/config.py` | One small entry per utility. This is the whole "connector". |
| `askiybot/connector.py` | Login, 2FA, account discovery, bill list, downloads, recovery when a field moves. |
| `askiybot/jobs.py` | The queue: add a job, claim one with a lease, renew the lease. |
| `askiybot/worker.py` | Workers: claim a job, run it, repeat. Browser jobs and general jobs can run in separate pools. |
| `askiybot/orchestrator.py` | Running a job: consent, login, 2FA, the coverage ledger, data checks, planner, breakers, failure handling. |
| `askiybot/agent.py` | The maintenance agent (simulated). Two jobs: propose selectors from a saved page, and propose a limit for the history check. |
| `askiybot/parsers.py` | Green Button XML, two CSV dialects and bill PDFs into one canonical shape. |
| `askiybot/vault.py` | Encrypted credential storage, file encryption and log redaction. |
| `askiybot/auth.py` | Operator sign-in: password, mandatory authenticator code, lockout. |
| `app.py` | The Streamlit control room, seven screens. |
| `data/` | Created at run time: SQLite database, raw files, page snapshots, master key. Safe to delete. |

## The four mock utilities

| Utility | Customer 2FA | Usage format | What it is for |
|---|---|---|---|
| Maple Hydro | Authenticator app | Green Button XML, 15 min | Fully automatic 2FA, 3 accounts on one login, official API rung |
| Northern Power | SMS | CSV with offsets, 15 min | Human in the loop, portal keeps only 13 months of bills |
| Lakeshore Electric | Email | CSV with local times and no offset, hourly | Customer enters the emailed code, daylight saving ambiguity |
| Harbour Co-op | SMS | CSV, hourly | Terms prohibit automation, so customer upload only |

## What is new in v2

| Part of the refined design | How it works here | Where to see it |
|---|---|---|
| The queue is a table | Jobs are rows. A worker claims one and holds a lease that it renews while working. If the lease runs out, another worker takes the job. | "Run the bot", the queue table |
| One place for job progress | Only the jobs table has statuses: QUEUED, RUNNING, WAITING_CUSTOMER, RETRY_WAIT, DONE, PARTIAL, FAILED, CANCELLED, each with a reason. The ledger tables only record what data is held or missing. | Queue table and "Coverage ledger" tab |
| Same work is never queued twice | One unfinished job per customer and utility, enforced by a unique index. Readings are written with insert-or-ignore, so a job that runs twice writes nothing twice. | Press Run twice quickly |
| Planner | Reads the ledger, and queues a customer job only when a bill or usage month is missing. Nothing missing means no login. | "Run the scheduler" twice on the same day |
| Canary first | The scheduler queues each utility's canary. Customer jobs for that utility are queued only when the canary passes with its known answers. | "Run the scheduler" |
| Two worker types | Portal jobs are `browser` jobs. Upload checks are `general` jobs. A worker only claims the kinds it is given. | "Worker" column in the queue table |
| Authenticator: customer's choice | Stored secret means the bot generates the code. No stored secret means the job waits for the customer to type it. | Connect with the secret left empty |
| SMS and email codes | The login session is held for 90 seconds (300 in the design). In time: the same session continues. Too late: the session is closed, nothing of it is saved, and "I am ready" starts a fresh login with a new code. Three wrong codes end the attempt. | Backfill Northern Power |
| Cap on held sessions | At most 2 sessions per utility wait for customers. Past that, a job waits in the queue without logging in. | Covered by the tests |
| File type check | A bill download must be a PDF and a usage download must not be a web page, judged by content. | Covered by the tests |
| History check | A bill more than 5 times above or below the account's usual consumption is held for review. An operator can release it. | "Quarantine and gaps" tab |
| Tenant ID on every data row | Bills, readings, ledger rows and file references are keyed by tenant. Two customers with the same account number do not collide, and erasing one leaves the other. | Tenant selector on "Data and ledger" |
| Retries | An unreachable utility puts the job in RETRY_WAIT with a growing delay. After 3 claims it fails and the breaker opens. | "Site is down" switch |
| Maintenance agent, job 1: page repair (the only AI, simulated here) | When a bills page changes, a general worker runs the agent on the saved page, which has account numbers removed. It proposes new selectors. Nothing changes until an operator approves the proposal and the canary passes. Typing a fix by hand still works. | Redesign switch, then "Health and repair" |
| Maintenance agent, job 2: data-check rule | On request, a general worker runs the same agent on a utility's accepted bills. It is given only numbers (how far each bill was from its account's usual). It proposes a limit for the history check, the proposal is replayed over the bills already held, and the limit changes for that utility only when an operator approves. The check itself stays a fixed rule. | "Health and repair", Data checks: agent review |
| Capacity estimate | Calculator for browser workers needed and the per-utility ceiling. | "Overview" |

## What each requirement in the brief maps to

| Brief | Where to see it |
|---|---|
| Backfill and incremental, duplicates, gaps | Run the bot twice; "Coverage ledger" tab; the planner table |
| 2FA with the account holder in control | Northern (SMS, held session), Maple (authenticator), Lakeshore (email) |
| Changing interfaces | "Break the utility site" redesign switch, then "Health and repair" (agent proposal, approval, canary) |
| Data handling | "Data and ledger": versions, DST day counts, bill versus meter check, history check, quarantine |
| Scale and reliability | The queue, leases, canary-first scheduling, breakers, retries, capacity estimate |
| Security and responsible access | "Security and audit", plus the refusal on Harbour Co-op |

## Privacy and access controls

| Control | How it works here |
|---|---|
| Operator sign-in | Password plus an authenticator code, with no way to skip the second step. Codes work once, 5 failures lock the account for 5 minutes, sessions end after 15 idle minutes. |
| Original files | Each bill and usage file is encrypted on disk with its own key. "Raw files" on the data screen shows the ciphertext and can decrypt and verify one, which is audited. |
| Withdrawing consent | Always deletes the stored sign-in details and cancels every unfinished job, including one waiting for a code. With erase ticked it also deletes the parsed data, the original files and the job logs for that customer and utility, and writes a receipt to the audit trail. |
| What is kept after erasure | The consent history and the audit trail, as the record of what was done. |
| Page snapshots | Account numbers are removed before a snapshot is saved for repair. |
| Uploads | Refused when there is no active consent. |

## Where the prototype is simpler than the design

- The maintenance agent is a rule-based stand-in, not a model call, so the demo runs offline with no API key. The input limits, the output checks, the replay, the approval step and the canary gate around it are real. Its repair job handles the bills page only and reads the saved page; it does not browse the portal. Its rule job tunes one limit (the history check); the design lets it propose new rules as well.
- SQLite stands in for PostgreSQL. The claim is a select and update inside one write transaction; in PostgreSQL it is one statement with `FOR UPDATE SKIP LOCKED`. Row-level security is not modelled.
- Workers run inside the app process, because the mock portal and its simulated clock live there. The tests prove the claim logic with six concurrent workers, but there are no separate worker processes.
- A held login session is a connector object in memory, standing in for a live browser. If the app restarts while a customer is finding a code, the job moves to "waiting for the customer" and a fresh login is needed, which is the designed behaviour.
- The cap on held sessions is checked before a login that is expected to need the customer. A portal that unexpectedly asks a trusted device for a code can exceed it.
- The bot uses HTTP requests and an HTML parser. Real portals need a real browser (Playwright) behind the same connector methods.
- The master encryption key is a file in `data/`. The design calls for a key service.
- Waits are compressed: 0.02 s between requests stands for about 2 s, and retry delays of under a second stand for minutes.
- Operator sign-in lives in the browser tab's session. The design uses the company identity provider.
- The database itself is not encrypted, so parsed readings and bill totals are in plain SQLite. Credentials, authenticator keys and original files are encrypted.
- Backups are not modelled. In the design, erasure also has to expire the data from backups within a stated period.

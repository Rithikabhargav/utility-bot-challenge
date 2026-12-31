# Askiy Utility Data Bot — Prototype v2

**A secure, resilient and intelligent utility data collection solution.**

Askiy automates utility billing and consumption data collection on behalf of authorized customers. It combines account discovery, consent-based access, automated collection, data validation, reconciliation and operational monitoring into one application.

This repository contains the working Python prototype developed for the Utility Data Collection Bot Design Challenge. It runs locally against simulated utility portals and does not connect to real utility websites.

## Video walkthrough

**[Watch the prototype demonstration](https://github.com/Rithikabhargav/utility-bot-challenge/releases/download/v2-demo/Video.walkthrough.of.prototype.mp4)**

The walkthrough demonstrates the application workflow, utility connections, account discovery and scoping, backfill, data validation, security controls, reliability mechanisms and maintenance capabilities.

## 1. Solution overview

Askiy supports four simulated utility-provider scenarios:

| Utility | Access approach | Key scenario |
|---|---|---|
| Maple Hydro | Portal automation and Green Button-style API | Authenticator-based 2FA and account discovery |
| Northern Power | Portal automation and portal exports | SMS verification and limited bill history |
| Lakeshore Electric | Portal automation | Email verification and daylight-saving handling |
| Harbour Co-op | Customer upload | Automated access prohibited by terms |

The solution follows an access strategy that prioritizes official data interfaces where available, uses authorized portal automation where permitted, and supports customer uploads when automation is not permitted.

## 2. Key capabilities

### Secure onboarding and consent
- Operator authentication using a password and mandatory authenticator-based MFA.
- Customer authorization and consent recording.
- Encrypted utility credential storage and sensitive file protection.
- Account-level collection scope.

### Automated data collection
- Utility account discovery.
- Historical backfill and incremental collection.
- Bill PDF and interval consumption data retrieval.
- Green Button-style integration where supported.
- Customer-upload workflow.

### Data quality and integrity
- Coverage ledger identifying missing billing periods and usage data.
- Bill and interval data validation.
- Bill-to-meter reconciliation.
- Quarantine handling for suspicious or inconsistent records.
- Tracking of source gaps and collection outcomes.

### Reliability and operational controls
- Database-backed job queue and worker processing.
- Job leases and retry handling.
- Circuit breakers for failing utility capabilities.
- Utility canary checks before customer processing.
- Health monitoring and operational audit trails.

### AI-assisted maintenance
- Maintenance agent for detecting potential utility portal changes.
- Proposed selector repairs and data-quality rule adjustments.
- Validation and replay of proposed changes.
- Human approval before changes are applied.
- Canary checks before repaired configurations are used for customer collection.

The prototype uses a simulated, rule-based maintenance agent rather than an external LLM call. This allows the maintenance workflow to be demonstrated without an API key.

## 3. Architecture and technology

The prototype uses a modular Python architecture with a Streamlit interface, orchestration layer, utility connectors, data processing components and local persistence.

| Component | Technology |
|---|---|
| User interface | Streamlit |
| Application logic | Python |
| Utility connectivity | Requests and BeautifulSoup |
| Database | SQLite |
| Data processing | Python |
| Operator authentication | Password hashing and TOTP |
| Encryption | Fernet-based encryption and local key management |
| Testing | Python test suite |

### Repository structure

```text
.
├── app.py
├── askiybot/
│   ├── config.py
│   ├── connector.py
│   ├── jobs.py
│   ├── worker.py
│   ├── orchestrator.py
│   ├── agent.py
│   ├── parsers.py
│   ├── vault.py
│   ├── auth.py
│   └── db.py
├── mock_portal/
├── tests/
├── requirements.txt
├── .gitignore
└── README.md
```

## 4. Running the prototype

### Prerequisites
- Python 3.10 or later
- pip

### Install dependencies

```bash
pip install -r requirements.txt
```

### Start the application

```bash
python -m streamlit run app.py
```

Open the local URL displayed in the terminal.

The mock utility portal is available at:

`http://127.0.0.1:5077`

The application provides the operator registration and authenticator setup workflow on first use. Utility portal sign-in details are available on the Connect and Consent screen.

### Optional demo authentication mode

For demonstration without a physical authenticator device:

```bash
ASKIY_DEMO_AUTH=1
```

This environment variable enables the demo authentication helper.

## 5. Testing

The prototype includes automated engine and UI checks.

```bash
python tests/smoke.py
python tests/ui_check.py
```

- `smoke.py` runs 103 end-to-end engine checks.
- `ui_check.py` signs in, renders the application screens and drives a short scenario.

**Important:** Both test scripts wipe the `data/` folder, including operator accounts. Stop the application before running them.

## 6. What is demonstrated in v2

| Capability | Implementation |
|---|---|
| Persistent job queue | Jobs stored as database records with worker leases |
| Duplicate prevention | Unique active-job constraint and idempotent data writes |
| Coverage planner | Identifies missing data and schedules collection |
| Canary-first scheduling | Utility canaries run before customer jobs |
| Worker separation | Browser and general job types |
| Customer-controlled 2FA | Stored authenticator secret or customer-entered verification code |
| Data validation | File checks, history checks and reconciliation |
| Tenant isolation | Tenant identifiers included in data records |
| Retry and circuit breaker | Controlled retries and failure handling |
| Maintenance agent | Repair and data-check proposals with human approval |
| Capacity planning | Worker and utility capacity estimation |

## 7. Security and privacy

| Control | Implementation |
|---|---|
| Operator authentication | Password plus mandatory authenticator code |
| Password protection | Salted password hashing using scrypt |
| Failed login protection | Five failed attempts trigger a temporary lockout |
| Session security | Automatic sign-out after 15 minutes of inactivity |
| Original files | Encrypted at rest with individual file keys |
| Credential storage | Encrypted credential vault |
| Consent withdrawal | Cancels unfinished jobs and removes stored credentials and sessions |
| Auditability | Consent and security actions recorded in the audit trail |
| Page snapshots | Account numbers removed before maintenance snapshots are saved |
| Upload authorization | Uploads require active consent |

## 8. Prototype scope and production considerations

The prototype demonstrates the core workflows against simulated utility providers. It is not connected to real customer utility accounts.

Some production-oriented components are represented through simplified implementations:

- SQLite is used as the prototype database; PostgreSQL is proposed for production.
- Workers run within the application process; production would use independently scalable worker services.
- The maintenance agent is rule-based and simulated rather than an external model integration.
- Utility connectivity uses HTTP requests and HTML parsing; JavaScript-heavy production portals would require browser automation such as Playwright.
- The encryption master key is stored locally; production would use managed key services.
- The operator authentication flow is local; production would integrate with an enterprise identity provider.
- The prototype database itself is not encrypted, although credentials, authenticator keys and original files are protected.

These distinctions are intentional and are documented as part of the production design.

## 9. Submission information

**Project:** Askiy Utility Data Collection Bot  
**Deliverable:** Working prototype and video walkthrough  
**Technical design:** Submitted separately by email.

The accompanying technical design document provides the detailed architecture, production deployment approach, security model, technology rationale, scalability considerations and implementation decisions.

---

**Askiy — Secure utility data collection, with customer control and operational reliability.**
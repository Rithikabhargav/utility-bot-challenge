"""What the bot knows about each utility. One small entry per utility: this is the "connector".

Adding a utility means adding an entry here (and a parser if the file format is new),
not writing a new program.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
BASE_URL = "http://127.0.0.1:5077"
TZ = "America/Toronto"

CUSTOMER = "Acme Foods Ltd."
CANARY = "Askiy Canary"
AGENT = "Maintenance agent"       # owner name on agent jobs; it is not a customer and has no credentials

USER_AGENT = "AskiyDataBot/0.1 (authorized customer access; contact bot-ops@askiy.example)"

# Default page selectors. They are deliberately tied to today's layout so a redesign is detectable.
SELECTORS = dict(
    login_form="form#login-form",
    username="#username",
    password="#password",
    bills_container="table#bills",
    bill_row="table#bills tbody tr",
    bill_link="a.download",
)

UTILS = {
    "maple": dict(
        name="Maple Hydro", freq_min=15, fmt="espi", account_re=r"MH-\d{4}", canary_account="MH-9000",
        green_button_api=True, automation_allowed=True, min_interval=0.02,
        tos="Permits access by a customer's authorized agent. Green Button Connect My Data offered.",
        ladder="1 Official API for usage, 3 portal bot for bill PDFs"),
    "northern": dict(
        name="Northern Power", freq_min=15, fmt="csv_a", account_re=r"NP-\d{4}", canary_account="NP-9000",
        green_button_api=False, automation_allowed=True, min_interval=0.02,
        tos="Permits access by a customer's authorized agent. No third-party API.",
        ladder="2 portal export for usage, 3 portal bot for bill PDFs"),
    "lakeshore": dict(
        name="Lakeshore Electric", freq_min=60, fmt="csv_b", account_re=r"LE-\d{4}", canary_account="LE-9000",
        green_button_api=False, automation_allowed=True, min_interval=0.02,
        tos="Permits access by a customer's authorized agent. No third-party API.",
        ladder="2 portal export for usage, 3 portal bot for bill PDFs"),
    "harbour": dict(
        name="Harbour Co-op", freq_min=60, fmt="csv_b", account_re=r"HC-\d{4}",
        green_button_api=False, automation_allowed=False, min_interval=0.02,
        tos="Terms of use prohibit automated access to the customer portal.",
        ladder="4 customer upload only"),
}

BACKFILL_MONTHS = 24

# Job queue
LEASE_SECONDS = 120            # a worker that stops renewing its lease loses the job to another worker
MAX_ATTEMPTS = 3               # times one job may be claimed before it is failed
RETRY_DELAY = 0.3              # seconds, multiplied by the attempt number (stands in for minutes)

# 2FA codes typed by the customer
HOLD_SECONDS = 90              # how long a login session is kept open for the code (production default: 300)
MAX_HELD_PER_UTILITY = 2       # held sessions per utility, so waiting customers cannot use up the workers
MAX_CODE_ATTEMPTS = 3

# History check: a bill far outside the account's own past is held for review
HISTORY_MIN_BILLS = 6
HISTORY_FACTOR = 5
MAX_REQUESTS_PER_RUN = 400
OUTAGE_BREAKER_THRESHOLD = 3
RECON_TOLERANCE_PCT = 1.0

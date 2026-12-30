"""Deterministic fake data for the mock utility portals.

Everything here belongs to the MOCK UTILITY side. The bot never imports this
module; it only sees what the portal serves over HTTP.
"""
import hashlib
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
from fpdf import FPDF

TZ = "America/Toronto"

UTILITIES = {
    "maple": dict(name="Maple Hydro", freq_min=15, fmt="espi", retention=24),
    "northern": dict(name="Northern Power", freq_min=15, fmt="csv_a", retention=13),
    "lakeshore": dict(name="Lakeshore Electric", freq_min=60, fmt="csv_b", retention=24),
    "harbour": dict(name="Harbour Co-op", freq_min=60, fmt="csv_b", retention=24),
}

# username -> password, 2FA method, accounts
USERS = {
    "maple": {
        "acme": dict(password="Tr0ub4dor&3", twofa="totp", totp="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                     phone="***-***-4471", email="ap@acmefoods.example",
                     accounts={"MH-1001": "12 Front St Bakery", "MH-1002": "Warehouse 7",
                               "MH-1003": "Head Office"}),
        "canary": dict(password="canary-pass-1", twofa="totp", totp="KRSXG5CTMVRXEZLUKRSXG5CTMVRXEZLU",
                       phone="", email="", accounts={"MH-9000": "Askiy test meter"}),
    },
    "northern": {
        "acme": dict(password="Tr0ub4dor&3", twofa="sms", totp=None,
                     phone="***-***-4471", email="ap@acmefoods.example",
                     accounts={"NP-2001": "Cold Storage North", "NP-2002": "Retail Unit 4"}),
        "canary": dict(password="canary-pass-1", twofa="totp", totp="KRSXG5CTMVRXEZLUKRSXG5CTMVRXEZLU",
                       phone="", email="", accounts={"NP-9000": "Askiy test meter"}),
    },
    "lakeshore": {
        "acme": dict(password="Tr0ub4dor&3", twofa="email", totp=None,
                     phone="***-***-4471", email="ap@acmefoods.example",
                     accounts={"LE-3001": "Lakeshore Plant"}),
        "canary": dict(password="canary-pass-1", twofa="totp", totp="KRSXG5CTMVRXEZLUKRSXG5CTMVRXEZLU",
                       phone="", email="", accounts={"LE-9000": "Askiy test meter"}),
    },
    "harbour": {
        "acme": dict(password="Tr0ub4dor&3", twofa="sms", totp=None,
                     phone="***-***-4471", email="ap@acmefoods.example",
                     accounts={"HC-4001": "Harbour Depot"}),
    },
}


# ---------------------------------------------------------------- periods
def month_bounds(period):
    y, m = map(int, period.split("-"))
    first = date(y, m, 1)
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return first, nxt


def month_add(period, n):
    y, m = map(int, period.split("-"))
    k = y * 12 + (m - 1) + n
    return f"{k // 12:04d}-{k % 12 + 1:02d}"


def issue_date(period):
    """Bills are issued on the 5th of the month after the billing period."""
    return month_bounds(period)[1] + timedelta(days=4)


def bill_periods(util, today):
    """Periods the portal currently lists, newest first."""
    p = f"{today.year:04d}-{today.month:02d}"
    out = []
    while len(out) < UTILITIES[util]["retention"]:
        p = month_add(p, -1)
        if issue_date(p) <= today:
            out.append(p)
    return out


# ---------------------------------------------------------------- usage
def usage(account, start, end, freq_min):
    """Interval readings for [start, end) local days. Index is tz-aware local time."""
    idx = pd.date_range(pd.Timestamp(start, tz=TZ), pd.Timestamp(end, tz=TZ),
                        freq=f"{freq_min}min", inclusive="left")
    epoch = np.asarray((idx.tz_convert("UTC") - pd.Timestamp("1970-01-01", tz="UTC"))
                       // pd.Timedelta(seconds=1), dtype=np.uint64)
    seed = int(hashlib.sha1(account.encode()).hexdigest()[:8], 16)
    noise = ((epoch // np.uint64(freq_min * 60)) * np.uint64(2654435761) + np.uint64(seed)) \
        % np.uint64(1000) / 1000.0
    hour = np.asarray(idx.hour + idx.minute / 60.0)
    base = 8 + seed % 7
    shape = 1 + 0.45 * np.sin((hour - 9) / 24 * 2 * np.pi)
    weekday = np.where(np.asarray(idx.dayofweek) < 5, 1.0, 0.6)
    kw = base * shape * weekday * (0.9 + 0.2 * noise)
    return pd.DataFrame({"epoch": epoch.astype("int64"), "kwh": np.round(kw * freq_min / 60, 3),
                         "quality": np.where(noise > 0.995, "E", "A")}, index=idx)


def usage_csv_a(df, freq_min):
    out = pd.DataFrame({
        "Interval Start": [t.isoformat() for t in df.index],
        "Interval End": [(t + pd.Timedelta(minutes=freq_min)).isoformat() for t in df.index],
        "Usage (kWh)": df["kwh"].values,
        "Quality": np.where(df["quality"] == "E", "Estimated", "Actual"),
    })
    return out.to_csv(index=False).encode()


def usage_csv_b(df):
    """Naive local timestamps, the awkward kind: no offset, repeated hour on fall-back day."""
    out = pd.DataFrame({
        "Date": df.index.strftime("%m/%d/%Y"),
        "Time": df.index.strftime("%H:%M"),
        "kWh": df["kwh"].values,
        "Est": np.where(df["quality"] == "E", "Y", ""),
    })
    return out.to_csv(index=False).encode()


def usage_espi(df, account, freq_min):
    """Simplified Green Button (ESPI) Atom feed. Values in Wh, uom 72, like the real standard."""
    dur = freq_min * 60
    readings = "".join(
        f"<espi:IntervalReading>"
        + ("<espi:ReadingQuality><espi:quality>8</espi:quality></espi:ReadingQuality>" if q == "E" else "")
        + f"<espi:timePeriod><espi:duration>{dur}</espi:duration><espi:start>{e}</espi:start>"
        f"</espi:timePeriod><espi:value>{int(round(k * 1000))}</espi:value></espi:IntervalReading>"
        for e, k, q in zip(df["epoch"].values, df["kwh"].values, df["quality"].values))
    start = int(df["epoch"].iloc[0]) if len(df) else 0
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi">'
        f"<title>Green Button Usage Feed</title><id>urn:usagepoint:{account}</id>"
        f"<entry><title>{account}</title><content><espi:UsagePoint><espi:ServiceCategory>"
        "<espi:kind>0</espi:kind></espi:ServiceCategory></espi:UsagePoint></content></entry>"
        "<entry><content><espi:ReadingType><espi:powerOfTenMultiplier>0</espi:powerOfTenMultiplier>"
        f"<espi:uom>72</espi:uom><espi:intervalLength>{dur}</espi:intervalLength>"
        "</espi:ReadingType></content></entry>"
        "<entry><content><espi:IntervalBlock><espi:interval>"
        f"<espi:duration>{dur * len(df)}</espi:duration><espi:start>{start}</espi:start></espi:interval>"
        f"{readings}</espi:IntervalBlock></content></entry></feed>").encode()


def usage_file(util, account, start, end, drop_day=None):
    u = UTILITIES[util]
    df = usage(account, start, end, u["freq_min"])
    if drop_day is not None:
        df = df[df.index.date != drop_day]
    if u["fmt"] == "espi":
        return usage_espi(df, account, u["freq_min"]), "application/atom+xml"
    if u["fmt"] == "csv_a":
        return usage_csv_a(df, u["freq_min"]), "text/csv"
    return usage_csv_b(df), "text/csv"


# ---------------------------------------------------------------- bills
def bill_data(util, account, period, mismatch=False, corrected_on=None):
    u = UTILITIES[util]
    first, nxt = month_bounds(period)
    df = usage(account, first, nxt, u["freq_min"])
    kwh = round(float(df["kwh"].sum()), 1)
    peak_kw = round(float(df["kwh"].max()) * 60 / u["freq_min"], 1)
    if mismatch:
        kwh = round(kwh * 1.08, 1)
    seed = int(hashlib.sha1(account.encode()).hexdigest()[:8], 16)
    items = [("Energy charge", round(kwh * 0.102, 2)),
             ("Delivery charge", round(45 + kwh * 0.031, 2)),
             ("Demand charge", round(peak_kw * 9.5, 2))]
    if (seed + first.month) % 5 == 0:
        items.append(("Power factor penalty", round(kwh * 0.102 * 0.02, 2)))
    if corrected_on:
        items.append(("Adjustment", -25.00))
    sub = round(sum(v for _, v in items), 2)
    items.append(("HST (13%)", round(sub * 0.13, 2)))
    total = round(sum(v for _, v in items), 2)
    status = f"Corrected {corrected_on.isoformat()}" if corrected_on \
        else f"Issued {issue_date(period).isoformat()}"
    return dict(utility=u["name"], account=account, period=period, first=first,
                last=nxt - timedelta(days=1), kwh=kwh, peak_kw=peak_kw, items=items,
                total=total, status=status)


def money(v):
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def bill_pdf(b, address=""):
    pdf = FPDF()
    # Fixed creation date so the same bill is the same bytes on every download.
    d = issue_date(b["period"])
    pdf.creation_date = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    pdf.add_page()

    def line(text, size=11, style=""):
        pdf.set_font("Helvetica", style, size)
        pdf.cell(0, 8, text, new_x="LMARGIN", new_y="NEXT")

    line(b["utility"], 18, "B")
    line("Electricity Statement", 13)
    pdf.ln(4)
    line(f"Account number: {b['account']}")
    line(f"Service address: {address}")
    line(f"Billing period: {b['period']} ({b['first'].isoformat()} to {b['last'].isoformat()})")
    line(f"Statement status: {b['status']}")
    pdf.ln(4)
    line(f"Total consumption: {b['kwh']:.1f} kWh")
    line(f"Peak demand: {b['peak_kw']:.1f} kW")
    pdf.ln(4)
    for name, v in b["items"]:
        line(f"{name}: {money(v)}")
    line(f"Total amount due: {money(b['total'])}", 12, "B")
    return bytes(pdf.output())

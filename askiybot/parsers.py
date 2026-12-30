"""Turn each utility's file format into one canonical shape.

Canonical interval reading: ts (UTC epoch seconds, start of interval), dur (seconds),
kwh, quality ('A' actual, 'E' estimated). This mirrors the Green Button model.
"""
import io
import re

import pandas as pd
from lxml import etree
from pypdf import PdfReader

from .config import TZ

ESPI = {"e": "http://naesb.org/espi"}


class ParseError(Exception):
    pass


def _epoch(series):
    return ((series.dt.tz_convert("UTC") - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(seconds=1)).astype("int64")


def parse_espi(b):
    """Green Button XML. Values are scaled by powerOfTenMultiplier and uom 72 means Wh."""
    root = etree.fromstring(b)
    mult = int((root.xpath("//e:powerOfTenMultiplier/text()", namespaces=ESPI) or ["0"])[0])
    uom = (root.xpath("//e:uom/text()", namespaces=ESPI) or ["72"])[0]
    if uom != "72":
        raise ParseError(f"unexpected unit of measure code {uom}; only Wh (72) is handled")
    rows = []
    for r in root.xpath("//e:IntervalReading", namespaces=ESPI):
        rows.append((int(r.findtext("e:timePeriod/e:start", namespaces=ESPI)),
                     int(r.findtext("e:timePeriod/e:duration", namespaces=ESPI)),
                     int(r.findtext("e:value", namespaces=ESPI)) * 10 ** mult / 1000.0,
                     "E" if r.find("e:ReadingQuality", namespaces=ESPI) is not None else "A"))
    return pd.DataFrame(rows, columns=["ts", "dur", "kwh", "quality"])


def parse_csv_a(b):
    """Timestamps carry their own UTC offset. The easy case."""
    df = pd.read_csv(io.BytesIO(b))
    need = {"Interval Start", "Interval End", "Usage (kWh)", "Quality"}
    if not need <= set(df.columns):
        raise ParseError(f"missing columns: {sorted(need - set(df.columns))}")
    start = pd.to_datetime(df["Interval Start"], utc=True)
    end = pd.to_datetime(df["Interval End"], utc=True)
    return pd.DataFrame({"ts": _epoch(start), "dur": (end - start).dt.total_seconds().astype("int64"),
                         "kwh": df["Usage (kWh)"].astype(float),
                         "quality": df["Quality"].map(lambda v: "E" if str(v).startswith("Est") else "A")})


def parse_csv_b(b, freq_min=60):
    """Local wall-clock times with no offset. The repeated hour on the fall-back day
    is resolved from row order; a time that does not exist (spring forward) is an error."""
    df = pd.read_csv(io.BytesIO(b), dtype={"Est": str})
    need = {"Date", "Time", "kWh"}
    if not need <= set(df.columns):
        raise ParseError(f"missing columns: {sorted(need - set(df.columns))}")
    naive = pd.to_datetime(df["Date"] + " " + df["Time"], format="%m/%d/%Y %H:%M")
    try:
        local = naive.dt.tz_localize(TZ, ambiguous="infer", nonexistent="raise")
    except Exception as e:
        raise ParseError(f"cannot place local times on the clock: {e}")
    return pd.DataFrame({"ts": _epoch(local), "dur": freq_min * 60, "kwh": df["kWh"].astype(float),
                         "quality": df.get("Est", pd.Series([""] * len(df))).fillna("").map(lambda v: "E" if v == "Y" else "A")})


def parse_usage(b, fmt, freq_min):
    head = b[:200].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        raise ParseError("got a web page instead of a data file")
    if fmt == "espi":
        return parse_espi(b)
    if fmt == "csv_a":
        return parse_csv_a(b)
    return parse_csv_b(b, freq_min)


def sniff_format(b):
    head = b[:400].lstrip()
    if head.startswith(b"<?xml") or b"naesb.org/espi" in b[:2000]:
        return "espi"
    if head.startswith(b"Interval Start"):
        return "csv_a"
    if head.startswith(b"Date,Time"):
        return "csv_b"
    return None


MONEY = re.compile(r"^(.+?):\s*(-?)\$([\d,]+\.\d{2})\s*$")


def parse_bill(b):
    if not b.startswith(b"%PDF"):
        raise ParseError("file is not a PDF")
    text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(b)).pages)

    def grab(pattern):
        m = re.search(pattern, text)
        return m.group(1) if m else None

    items = []
    total = None
    for ln in text.splitlines():
        m = MONEY.match(ln.strip())
        if not m:
            continue
        v = float(m.group(3).replace(",", "")) * (-1 if m.group(2) else 1)
        if m.group(1).lower().startswith("total amount due"):
            total = v
        else:
            items.append([m.group(1), v])
    out = dict(account=grab(r"Account number:\s*(\S+)"), period=grab(r"Billing period:\s*(\d{4}-\d{2})"),
               issued=grab(r"Statement status:\s*(.+)"), kwh=grab(r"Total consumption:\s*([\d.]+)\s*kWh"),
               peak_kw=grab(r"Peak demand:\s*([\d.]+)\s*kW"), items=items, total=total)
    missing = [k for k in ("account", "period", "kwh", "total") if out[k] is None]
    if missing:
        raise ParseError(f"could not read {', '.join(missing)} from the bill")
    out["kwh"] = float(out["kwh"])
    out["peak_kw"] = float(out["peak_kw"]) if out["peak_kw"] else None
    out["issued"] = (out["issued"] or "").strip()
    return out

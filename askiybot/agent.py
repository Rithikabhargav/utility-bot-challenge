"""The maintenance agent. One agent, two jobs, and in both it only proposes:

  1. repair       a utility changed its bills page: propose new selectors (`propose`)
  2. rule review  look at the bills already accepted for a utility: propose a better limit for the
                  history check (`propose_rule`)

SIMULATED. `_think` and `_think_rule` below are rule-based stand-ins so the demo runs offline with no API key. In a real
deployment each is one model call with the same input and the same output shape. Everything around
it stays exactly as it is here, and that is the part that matters:

  in   repair: only the saved page snapshot, which already has account numbers removed.
       rule review: only a list of numbers (how far each accepted bill was from its account's usual).
       No credentials, no customer identifiers, no database access.
  out  repair: two CSS selectors and a short note. rule review: one number inside fixed bounds and a
       short note. Nothing else is accepted (`safe`, `safe_limit`), so text on a page that tries to
       instruct the agent has nowhere to go.
  then the caller tests the proposal (selectors on the snapshot, a limit by replaying it over the bills
       already held), and a person approves it. A repair must also pass the canary before any customer
       job runs. The agent cannot change configuration or close a breaker.
"""
import re

from bs4 import BeautifulSoup

PERIOD = re.compile(r"\b20\d{2}-\d{2}\b")
_SAFE = re.compile(r"[A-Za-z0-9 _.#>\[\]=$^*'\"~:()+-]{1,80}")


def safe(selector):
    """True when the text is short and uses only characters a CSS selector needs."""
    return isinstance(selector, str) and bool(_SAFE.fullmatch(selector.strip()))


def _name(el):
    """Shortest stable selector for an element: its tag and first class."""
    cls = el.get("class") or []
    return f"{el.name}.{cls[0]}" if cls else el.name


def _think(html):
    """Stand-in for the model call. Finds the repeated block that holds one billing period and one PDF link."""
    soup = BeautifulSoup(html, "lxml")
    links = [a for a in soup.find_all("a", href=True) if a["href"].lower().split("?")[0].endswith(".pdf")]
    if not links:
        return None, "No links to PDF files on the saved page."
    rows = []
    for a in links:
        el = a.parent
        while el is not None and el.name not in ("body", "html") and not PERIOD.search(el.get_text(" ")):
            el = el.parent
        if el is None or el.name in ("body", "html"):
            return None, "A PDF link has no billing period near it."
        rows.append(el)
    names = {_name(r) for r in rows}
    if len(names) != 1:
        return None, f"The PDF links sit in different kinds of block ({', '.join(sorted(names))})."
    row = names.pop()
    return dict(row=row, link="a[href$='.pdf']"), (
        f"Found {len(links)} PDF links. Each sits inside a '{row}' block that also shows a billing period, "
        f"so that block is one bill.")


def propose(html):
    """Returns (proposal or None, note). A proposal is {'row': selector, 'link': selector}."""
    proposal, note = _think(html)
    if proposal and not (safe(proposal.get("row")) and safe(proposal.get("link"))):
        return None, "The agent's answer was not two plain CSS selectors, so it was discarded."
    return proposal, note


# ---------------------------------------------------------------- rule review
LIMIT_MIN, LIMIT_MAX = 2.0, 20.0     # the agent may only propose a history-check limit inside these bounds
MIN_BILLS_FOR_REVIEW = 12


def safe_limit(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and LIMIT_MIN <= value <= LIMIT_MAX


def _think_rule(ratios, current):
    """Stand-in for the model call. `ratios` says how many times each accepted bill differed from its
    account's usual consumption (1.0 = identical). Proposes a limit with a 50% margin over the largest."""
    top = max(ratios)
    limit = min(LIMIT_MAX, max(LIMIT_MIN, -(-top * 1.5 // 0.5) * 0.5))      # round up to the next half
    way = "tighter" if limit < current else "looser" if limit > current else "the same"
    return limit, (f"Across {len(ratios)} accepted bills the largest difference from an account's usual is "
                   f"{top:.1f} times. A limit of {limit:g} times keeps a 50% margin over that and is {way} than "
                   f"today's {current:g} times.")


def propose_rule(ratios, current):
    """Returns (limit or None, note)."""
    if len(ratios) < MIN_BILLS_FOR_REVIEW:
        return None, f"Only {len(ratios)} accepted bills with enough history. Not enough to judge the limit."
    limit, note = _think_rule(ratios, current)
    if not safe_limit(limit):
        return None, "The agent's answer was not a number inside the allowed bounds, so it was discarded."
    return limit, note

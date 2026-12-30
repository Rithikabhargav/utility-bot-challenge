"""Talks to a utility portal: login, 2FA, account discovery, bill list, downloads.

This prototype drives the portal with plain HTTP requests and an HTML parser.
A production build would use a real browser (Playwright) behind the same methods,
because real portals need JavaScript. The decisions shown here do not change.
"""
import json
import re
import time

from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from . import db
from .config import BASE_URL, MAX_REQUESTS_PER_RUN, SELECTORS, USER_AGENT, UTILS


class BotError(Exception):
    """kind: AUTH_FAILED, LOCKED, CAPTCHA, OUTAGE, SITE_CHANGED, BAD_CODE, BUDGET, SESSION"""

    def __init__(self, kind, msg, capability="login", step=None, html=None):
        super().__init__(msg)
        self.kind, self.capability, self.step, self.html = kind, capability, step, html


def by_label(scope, names):
    """Find an input by the words a human reads next to it, not by its id or class."""
    for label in scope.find_all("label"):
        text = label.get_text(" ", strip=True).lower()
        if any(n in text for n in names):
            target = scope.find(id=label.get("for")) if label.get("for") else None
            target = target or label.find("input")
            if target is not None:
                return target
    return None


class PortalConnector:
    def __init__(self, utility, log, cookies=None):
        self.u = utility
        self.spec = UTILS[utility]
        self.log = log
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT     # the bot says who it is
        host = urlparse(BASE_URL).hostname
        for k, v in (cookies or {}).items():          # same domain and path the site uses, so new values replace old
            self.http.cookies.set(k, v, domain=host, path="/")
        self.requests = 0
        self.twofa_method = None
        self._verify_soup = None
        self._last = 0.0

    # ------------------------------------------------------------ transport
    @property
    def cookies(self):
        return self.http.cookies.get_dict()

    def _request(self, method, path, capability, **kw):
        if self.requests >= MAX_REQUESTS_PER_RUN:
            raise BotError("BUDGET", "request budget for this run is used up", capability)
        url = path if path.startswith("http") else BASE_URL + path
        delays = [0.3, 0.6]                       # stands in for 30 s and 60 s in production
        for attempt in range(3):
            wait = self.spec["min_interval"] - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)                  # polite spacing between requests
            self._last = time.time()
            self.requests += 1
            try:
                r = self.http.request(method, url, timeout=15, **kw)
                if r.status_code < 500:
                    return r
                reason = f"HTTP {r.status_code}"
            except requests.RequestException as e:
                reason = type(e).__name__
            if attempt < 2:
                self.log("warn", f"{reason} from {self.spec['name']}; backing off before retry {attempt + 2} of 3")
                time.sleep(delays[attempt])
        raise BotError("OUTAGE", f"{self.spec['name']} is not responding ({reason})", capability)

    def _soup(self, r):
        return BeautifulSoup(r.text, "lxml")

    # ------------------------------------------------------------ change detection
    def _locate(self, step, scope, css, fallback):
        el = scope.select_one(css)
        if el is not None:
            return el
        el = fallback(scope)
        if el is not None:
            self.log("warn", f"Selector '{css}' no longer matches the {step}. Recovered by reading the page "
                             f"the way a person would. Recorded as drift.")
            db.x("INSERT INTO drift(ts, utility, step, detail) VALUES(?,?,?,?)",
                 (db.now(), self.u, step, f"primary selector {css} missed; semantic fallback worked"))
        return el

    # ------------------------------------------------------------ login and 2FA
    def session_valid(self):
        r = self._request("GET", f"/{self.u}/accounts", "login")
        return not r.url.rstrip("/").endswith("/login") and re.search(self.spec["account_re"], r.text) is not None

    def login(self, username, password):
        r = self._request("GET", f"/{self.u}/login", "login")
        soup = self._soup(r)
        if soup.select_one("[data-captcha], .g-recaptcha, iframe[src*='captcha']"):
            raise BotError("CAPTCHA", "The site is showing a CAPTCHA. The bot does not try to get past it.")
        form = self._locate("login form", soup, SELECTORS["login_form"],
                            lambda s: next((f for f in s.find_all("form")
                                            if f.find("input", {"type": "password"})), None))
        if form is None:
            raise BotError("SITE_CHANGED", "No login form found on the login page", "login", "login form", r.text)
        user_in = self._locate("username field", form, SELECTORS["username"],
                               lambda s: by_label(s, ["username", "user id", "email", "login id"]))
        pw_in = self._locate("password field", form, SELECTORS["password"],
                             lambda s: s.find("input", {"type": "password"}))
        if user_in is None or pw_in is None or not user_in.get("name") or not pw_in.get("name"):
            raise BotError("SITE_CHANGED", "Login fields not found", "login", "login fields", r.text)
        payload = {i["name"]: i.get("value", "") for i in form.find_all("input", {"type": "hidden"}) if i.get("name")}
        payload[user_in["name"]] = username
        payload[pw_in["name"]] = password
        r = self._request("POST", form.get("action") or f"/{self.u}/login", "login", data=payload)
        return self._after_auth(r)

    def _after_auth(self, r):
        soup = self._soup(r)
        alert = soup.find(attrs={"role": "alert"})
        if alert is not None:
            text = alert.get_text(" ", strip=True).lower()
            if "locked" in text:
                raise BotError("LOCKED", "The utility reports this account is locked")
            if "code" in text:
                self._verify_soup = soup
                raise BotError("BAD_CODE", "The utility rejected the verification code")
            if "incorrect" in text or "invalid" in text:
                raise BotError("AUTH_FAILED", "The utility rejected the username or password")
        if by_label(soup, ["verification code", "security code", "one-time"]) is not None:
            self._verify_soup = soup
            text = soup.get_text(" ", strip=True).lower()
            self.twofa_method = "sms" if "text message" in text else "email" if "email" in text else "totp"
            return "2fa"
        if re.search(self.spec["account_re"], r.text):
            return "ok"
        raise BotError("SITE_CHANGED", "After login the page is neither a 2FA prompt nor the account list",
                       "login", "post-login check", r.text)

    def submit_code(self, code):
        soup = self._verify_soup
        if soup is None:                                   # resumed job: fetch the prompt again
            soup = self._soup(self._request("GET", f"/{self.u}/verify", "login"))
        code_in = by_label(soup, ["verification code", "security code", "one-time"])
        if code_in is None:
            raise BotError("SITE_CHANGED", "Verification form not found", "login", "2FA form")
        form = code_in.find_parent("form")
        payload = {code_in["name"]: code}
        remember = by_label(form, ["remember", "trust"])    # fewer prompts next time
        if remember is not None and remember.get("name"):
            payload[remember["name"]] = "on"
        r = self._request("POST", form.get("action"), "login", data=payload)
        return self._after_auth(r)

    # ------------------------------------------------------------ data
    def discover_accounts(self):
        r = self._request("GET", f"/{self.u}/accounts", "login")
        found = sorted(set(re.findall(self.spec["account_re"], r.text)))
        if not found:
            raise BotError("SITE_CHANGED", "No account numbers found on the accounts page", "login",
                           "account discovery", r.text)
        return found

    def list_bills(self, account):
        r = self._request("GET", f"/{self.u}/bills?account={account}", "bills")
        soup = self._soup(r)
        ov = db.one("SELECT selectors FROM overrides WHERE utility=? AND capability='bills'", (self.u,))
        if ov:
            sel = json.loads(ov["selectors"])
            rows, link_sel = soup.select(sel["row"]), sel["link"]
            if not rows and "no statements" not in soup.get_text(" ").lower():
                raise BotError("SITE_CHANGED", "Approved selector no longer matches the bills page", "bills",
                               "bill list", r.text)
        else:
            if soup.select_one(SELECTORS["bills_container"]) is None:
                raise BotError("SITE_CHANGED", f"'{SELECTORS['bills_container']}' is missing from the bills page",
                               "bills", "bill list", r.text)
            rows, link_sel = soup.select(SELECTORS["bill_row"]), SELECTORS["bill_link"]
        out = []
        for row in rows:
            text = row.get_text(" ", strip=True)
            period = re.search(r"\b(20\d{2}-\d{2})\b", text)
            issued = re.search(r"\b((?:Issued|Corrected) \d{4}-\d{2}-\d{2})", text)
            link = row.select_one(link_sel)
            if not (period and link is not None and link.get("href")):
                raise BotError("SITE_CHANGED", "A bill row is missing its period or its download link", "bills",
                               "bill row", r.text)
            out.append(dict(period=period.group(1), issued=issued.group(1) if issued else "", url=link["href"]))
        return out

    def download(self, url, capability, expect):
        """Step check: a download must be the kind of file that was asked for, judged by its content."""
        r = self._request("GET", url, capability)
        if r.url.rstrip("/").endswith("/login"):
            raise BotError("SESSION", "The portal sent the bot back to the login page mid-run", capability)
        if r.status_code != 200:
            raise BotError("SITE_CHANGED", f"Download returned HTTP {r.status_code}", capability, "download", r.text)
        head = r.content[:200].lstrip().lower()
        is_page = head.startswith((b"<!doctype html", b"<html"))
        if (expect == "pdf" and not r.content.startswith(b"%PDF")) or (expect == "data" and is_page):
            raise BotError("SITE_CHANGED", f"The {capability} download is not a {expect} file "
                                           f"({'a web page' if is_page else 'unknown content'} came back)",
                           capability, "file type check", r.text if is_page else None)
        return r.content

    def usage_export(self, account, month):
        return self.download(f"/{self.u}/usage/export?account={account}&month={month}", "usage", "data")


def green_button_fetch(utility, token, account, month):
    """Rung 1 of the access ladder: the utility's official API. No login, no page parsing."""
    r = requests.get(f"{BASE_URL}/{utility}/api/espi/1_1/resource/Batch/Subscription/{account}",
                     params={"month": month}, headers={"Authorization": f"Bearer {token}",
                                                       "User-Agent": USER_AGENT}, timeout=15)
    if r.status_code == 401:
        raise BotError("AUTH_FAILED", "Green Button authorization is no longer valid", "usage")
    if r.status_code >= 500:
        raise BotError("OUTAGE", f"Green Button API returned HTTP {r.status_code}", "usage")
    if r.status_code != 200:
        raise BotError("SITE_CHANGED", f"Green Button API returned HTTP {r.status_code}", "usage")
    return r.content

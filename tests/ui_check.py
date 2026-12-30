"""Renders every screen of the Streamlit app headlessly and drives a short scenario."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from streamlit.testing.v1 import AppTest

from askiybot import auth, db
from mock_portal.server import STATE
db.reset(); STATE.reset()
at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=300).run()
bad = 0

def visit(p, label=""):
    global bad
    at.sidebar.radio[0].set_value(p).run()
    errs = [e.value for e in at.exception] + [e.value for e in at.error]
    print(("FAIL " if at.exception else "ok   ") + p + " " + label, errs[:2] if at.exception else "")
    bad += bool(at.exception)

def click(label):
    b = next(b for b in at.button if b.label.startswith(label))
    b.click().run()
    global bad
    if at.exception:
        bad += 1; print("FAIL click", label, [e.value for e in at.exception][:2])

# ---- sign-in gate: nothing is reachable until password + authenticator are done
print("ok   gate blocks the app" if not at.sidebar.radio else "FAIL app visible without sign-in"); bad += bool(at.sidebar.radio)
at.text_input(key="su_user").set_value("opsadmin"); at.text_input(key="su_pw").set_value("short"); at.text_input(key="su_pw2").set_value("short")
click("Create operator")
print("ok   weak password refused" if at.error and not auth.get("opsadmin") else "FAIL weak password accepted"); bad += bool(auth.get("opsadmin"))
at.text_input(key="su_pw").set_value("correct horse battery"); at.text_input(key="su_pw2").set_value("correct horse battery")
click("Create operator")
at.text_input(key="enroll_code").set_value("000000").run(); click("Confirm authenticator")
print("ok   wrong enrolment code refused" if not at.sidebar.radio else "FAIL"); bad += bool(at.sidebar.radio)
at.text_input(key="enroll_code").set_value(auth.demo_code("opsadmin")).run(); click("Confirm authenticator")
print("ok   signed in" if at.sidebar.radio else "FAIL not signed in after enrolment"); bad += not at.sidebar.radio
click("Sign out")
at.text_input(key="si_user").set_value("opsadmin"); at.text_input(key="si_pw").set_value("wrong password!!"); click("Continue")
print("ok   wrong password refused" if at.error and not at.sidebar.radio else "FAIL"); bad += bool(at.sidebar.radio)
at.text_input(key="si_pw").set_value("correct horse battery"); click("Continue")
print("ok   password alone is not enough" if not at.sidebar.radio else "FAIL"); bad += bool(at.sidebar.radio)
at.text_input(key="login_code").set_value(auth.demo_code("opsadmin", 1)).run(); click("Verify")
print("ok   signed in with code" if at.sidebar.radio else "FAIL code sign-in"); bad += not at.sidebar.radio
pages = at.sidebar.radio[0].options
for p in pages: visit(p, "(empty)")
visit(pages[1]); click("Load demo setup")
visit(pages[2])
at.selectbox[1].set_value("maple").run(); click("Run")
print("     maple backfill ->", at.session_state["last_run"]["result"]["status"])
at.selectbox[1].set_value("northern").run(); click("Run")
print("     northern backfill ->", at.session_state["last_run"]["result"]["status"])
first = [m for m in STATE.outbox if m["utility"] == "northern"][-1]["code"]
click("Let the window"); st_ = db.one("SELECT status FROM jobs ORDER BY id DESC")["status"]
print(("ok   " if st_ == "WAITING_CUSTOMER" else "FAIL ") + "window ran out -> " + st_); bad += st_ != "WAITING_CUSTOMER"
click("I am ready")
code = [m for m in STATE.outbox if m["utility"] == "northern"][-1]["code"]
print(("ok   " if code != first else "FAIL ") + "fresh login sent a new code"); bad += code == first
at.text_input[0].set_value(code).run(); click("Submit code")
print("     after code ->", at.session_state["last_run"]["result"]["status"])
visit(pages[3]); click("Advance")
visit(pages[2]); click("Run the scheduler")
res = at.session_state["last_run"]["result"]
print("     scheduler ->", [(r["tenant"][:5], r["utility"], r["status"]) for r in res]); bad += not all(r["status"] == "DONE" or r["phase"] == "awaiting_code" for r in res)
STATE.u["northern"].layout = "v2"; visit(pages[3]); click("Advance")
visit(pages[2]); at.selectbox[1].set_value("northern").run(); at.selectbox[2].set_value("incremental").run(); click("Run")
print("     northern after redesign ->", at.session_state["last_run"]["result"]["status"])
visit(pages[5], "(with incident)")
inc_id = db.one("SELECT id FROM incidents WHERE status='open'")["id"]
at.text_input(key=f"row_{inc_id}").set_value("div.nothing-here"); click("Check against")
print("ok   wrong selectors refused" if at.error else "FAIL wrong selectors accepted"); bad += not at.error
prop = db.one("SELECT * FROM proposals WHERE incident=?", (inc_id,))
print(("ok   " if prop and prop["row"] == "article.stmt-card" else "FAIL ") + "agent repair proposal shown"); bad += not prop
click("Approve proposal"); click("Run the canary")
print("     canary ->", at.session_state["last_run"]["result"]["status"])
visit(pages[5]); at.selectbox(key="rule_u").set_value("maple").run(); click("Ask the agent to review")
rp = db.one("SELECT * FROM rule_proposals ORDER BY id DESC")
print(("ok   " if rp and rp["status"] == "waiting for approval" else "FAIL ") + f"agent rule proposal shown ({rp and rp['proposed']})"); bad += not rp
click("Approve rule")
ok_ = db.one("SELECT value FROM rules WHERE utility='maple'")
print(("ok   " if ok_ else "FAIL ") + "rule approved"); bad += not ok_
for p in pages: visit(p, "(with data)")
visit(pages[4]); at.selectbox[0].set_value("maple").run()
raw_before = db.one("SELECT COUNT(*) c FROM raw_files")["c"]
visit(pages[1]); b = next(b for b in at.button if b.key == "rv_Acme Foods Ltd._maple"); b.click().run()
left = db.one("SELECT COUNT(*) c FROM bills WHERE utility='maple' AND account LIKE 'MH-1%'")["c"]
print(("ok   " if left == 0 else "FAIL ") + f"revoke erased Maple data (raw files {raw_before} -> {db.one('SELECT COUNT(*) c FROM raw_files')['c']})"); bad += left != 0
for p in pages: visit(p, "(after erase)")
print(bad, "screens failed")
sys.exit(1 if bad else 0)

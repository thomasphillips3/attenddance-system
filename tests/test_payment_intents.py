"""Parent payments: the row comes first, then the destination.

Wilkanda: "if they pay on the app, make it mandatory that I approve it and it
applies to their account... some don't show up at all but I'll get the Zelle or
Cash App for it." The portal showed the handles first and asked parents to come
back and report; many never did. What has to hold now:

  1. Parents get no handle, QR or link until a payment row exists.
  2. The row carries a short code for the memo; "I sent it" queues it once.
  3. The studio can find a row by code, confirm one never marked sent, and
     record money that arrived with no report without crediting it twice.

Run:  RFID_ENABLED=false python3 tests/test_payment_intents.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("RFID_ENABLED", "false")
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp.name}"

from app import create_app, db  # noqa: E402
from app.api import routes  # noqa: E402
from app.helpers import calc_balance  # noqa: E402
from app.models import (  # noqa: E402
    Family, ParentStudent, PendingPayment, Setting, Student, Transaction, User,
)

app = create_app("development")
app.config["TESTING"] = True

results = []


def record(name, passed, detail=""):
    results.append(bool(passed))
    print(f"[{'PASS' if passed else 'FAIL'}] {name}" + (f" - {detail}" if detail and not passed else ""))


def user(username, role, **extra):
    u = User(username=username, email=f"{username}@example.test", role=role,
             first_name=username.title(), last_name="Test", **extra)
    u.set_password("pw12345")
    db.session.add(u)
    db.session.flush()
    return u


with app.app_context():
    admin = User.query.filter_by(username="admin").first()
    admin.set_password("pw12345")
    user("teach", "teacher")
    fam = Family(name="Harris", primary_email="harris@example.test")
    db.session.add(fam)
    db.session.flush()
    ava = Student(first_name="Ava", last_name="Harris", family_id=fam.id)
    ben = Student(first_name="Ben", last_name="Harris", family_id=fam.id)
    zed = Student(first_name="Zed", last_name="Other")
    db.session.add_all([ava, ben, zed])
    db.session.flush()
    mom = user("mom", "parent")
    dad = user("dad", "parent")   # linked to Ava only
    for sid in (ava.id, ben.id):
        db.session.add(ParentStudent(parent_id=mom.id, student_id=sid))
    db.session.add(ParentStudent(parent_id=dad.id, student_id=ava.id))
    for sid in (ava.id, ben.id):
        db.session.add(Transaction(student_id=sid, type="charge", amount=100,
                                   category="tuition", fund="studio", created_by=admin.id))
    for key, value in (("payments_zelle_enabled", "1"), ("payments_zelle_name", "Studio Zelle"),
                       ("payments_cashapp_enabled", "1"), ("payments_cashapp_tag", "$TheStudio"),
                       ("company_payments_cashapp_enabled", "1"),
                       ("company_payments_cashapp_tag", "$TheFoundation")):
        Setting.set(key, value)
    db.session.commit()
    ids = {"fam": fam.id, "ava": ava.id, "ben": ben.id, "zed": zed.id}

notified = []
routes._notify_admins_of_claim = lambda p: notified.append(p.id)


def client(username):
    c = app.test_client()
    c.post("/auth/login", data={"username": username, "password": "pw12345"})
    return c


mom, dad, studio, teach = client("mom"), client("dad"), client("admin"), client("teach")
anon = app.test_client()


def intent(c, **body):
    body = {"amount": 40, "method": "cashapp", "student_id": ids["ava"], **body}
    return c.post("/api/payments/intent", json=body)


def status_of(pid):
    with app.app_context():
        return db.session.get(PendingPayment, pid).status


def balance(sid):
    with app.app_context():
        return calc_balance(sid)["studio"]["balance"]


# ── 1. No destination before a row exists ──
text = mom.get("/api/payment-options").get_data(as_text=True)
record("parent options carry no handle or link",
       "TheStudio" not in text and "cash.app" not in text and "Studio Zelle" not in text, text)
record("parent options still say which buttons to show",
       [o["type"] for o in mom.get("/api/payment-options").get_json()["payment_options"]["studio"]]
       == ["zelle", "cashapp"])
record("staff still see the destinations",
       "TheStudio" in studio.get("/api/payment-options").get_data(as_text=True))
record("parent portal HTML carries no handle", "TheStudio" not in mom.get("/parent").get_data(as_text=True))

r = intent(mom)
d = r.get_json()
pid = d["pending_payment"]["id"]
code = d["pending_payment"]["ref_code"]
record("an intent records the row first", r.status_code == 201 and status_of(pid) == "started", f"{r.status_code} {d}")
record("and returns that method's destination", d["destination"]["cashtag"] == "TheStudio", str(d))
record("with a 6 character code from the safe alphabet",
       len(code) == 6 and set(code) <= set(routes.REF_CODE_ALPHABET), code)
record("the memo leads with the code", d["memo"] == f"{code} Ava Harris", d["memo"])
again = intent(mom)
record("asking again reuses the row and code",
       again.status_code == 200 and again.get_json()["pending_payment"]["id"] == pid)
other = intent(mom, amount=41)
record("a different amount is a new row with a new code",
       other.status_code == 201 and other.get_json()["pending_payment"]["ref_code"] != code)
record("no admin email just for starting", notified == [], str(notified))
record("an unsent payment is not in the badge count",
       studio.get("/api/pending-payments/count").get_json()["count"] == 0)
company = intent(mom, fund="company").get_json()
record("a Company intent returns only the Foundation's destination",
       company["destination"]["cashtag"] == "TheFoundation", str(company))
record("a method that isn't set up is refused", intent(mom, method="paypal").status_code == 400)
record("a method only the other fund has is refused", intent(mom, method="zelle", fund="company").status_code == 400)

# ── Authorization ──
record("a parent can't start one for someone else's dancer", intent(mom, student_id=ids["zed"]).status_code == 403)
record("a family payment needs every active dancer",
       intent(dad, student_id=None, family_id=ids["fam"]).status_code == 403)
record("a linked parent can start a family payment",
       intent(mom, student_id=None, family_id=ids["fam"], amount=60).status_code == 201)
record("a teacher can't start one", intent(teach).status_code == 403)
record("signed out gets 401 JSON",
       intent(anon).status_code == 401 and intent(anon).get_json().get("signed_out") is True)
record("another parent can't read or act on the row",
       dad.get(f"/api/payments/intent/{pid}").status_code == 404
       and dad.post(f"/api/payments/intent/{pid}/sent", json={}).status_code == 404
       and dad.post(f"/api/payments/intent/{pid}/cancel").status_code == 404)
record("a parent can't record received money",
       mom.post("/api/pending-payments/record", json={"student_id": ids["ava"], "amount": 1, "method": "zelle"}).status_code == 403)

# ── 2. Sent / cancel ──
shown = mom.get(f"/api/payments/intent/{pid}").get_json()
record("the code and destination can be shown again", shown["pending_payment"]["ref_code"] == code)
r = mom.post(f"/api/payments/intent/{pid}/sent", json={"reference": "conf 9"})
record("'I sent it' queues it", r.status_code == 200 and status_of(pid) == "pending", r.get_data(as_text=True))
r2 = mom.post(f"/api/payments/intent/{pid}/sent", json={})
record("a second tap is harmless and emails once", r2.status_code == 200 and notified == [pid], str(notified))
record("a sent payment can't be cancelled", mom.post(f"/api/payments/intent/{pid}/cancel").status_code == 400)
oid = other.get_json()["pending_payment"]["id"]
record("an unsent one can", mom.post(f"/api/payments/intent/{oid}/cancel").status_code == 200
       and status_of(oid) == "cancelled")
record("a cancelled one can't then be marked sent",
       mom.post(f"/api/payments/intent/{oid}/sent", json={}).status_code == 400)

# ── 3. Studio inbox ──
rows = studio.get("/api/pending-payments?status=open").get_json()["pending_payments"]
states = [x["status"] for x in rows]
record("the main inbox lists reported rows, then unfinished ones",
       set(states) == {"pending", "started"} and states == sorted(states), str(states))
rows = studio.get("/api/pending-payments?status=started").get_json()["pending_payments"]
record("the studio can see started payments", rows and all(x["status"] == "started" for x in rows), str(rows))
rows = studio.get(f"/api/pending-payments?status=pending&q={code.lower()}").get_json()["pending_payments"]
record("search finds a row by its code", [x["id"] for x in rows] == [pid], str(rows))
rows = studio.get("/api/pending-payments?q=ava%20harris").get_json()["pending_payments"]
record("search finds rows by dancer name", pid in [x["id"] for x in rows])
record("search treats % literally",
       studio.get("/api/pending-payments?q=%25%25").get_json()["pending_payments"] == [])

r = studio.post(f"/api/pending-payments/{pid}/confirm", json={})
record("confirming credits the dancer", r.status_code == 200 and balance(ids["ava"]) == 60.0,
       f"{r.status_code} {balance(ids['ava'])}")

# A started row confirmed at the amount that actually arrived.
r = intent(mom, amount=50, student_id=ids["ben"])
sid_row = r.get_json()["pending_payment"]["id"]
r = studio.post(f"/api/pending-payments/{sid_row}/confirm", json={"amount": "45", "received_on": "2026-01-05"})
with app.app_context():
    row = db.session.get(PendingPayment, sid_row)
    txn = db.session.get(Transaction, row.transaction_id)
    record("a never-sent payment can be confirmed at the received amount",
           r.status_code == 200 and float(txn.amount) == 45 and str(txn.transaction_date) == "2026-01-05"
           and "Reported $50.00, received $45.00" in row.admin_note, f"{r.status_code} {row.admin_note}")
record("a future received date is refused",
       studio.post(f"/api/pending-payments/{oid}/confirm", json={"received_on": "2999-01-01"}).status_code == 400)


def rec(**body):
    body = {"student_id": ids["ben"], "amount": 45, "method": "zelle", **body}
    return studio.post("/api/pending-payments/record", json=body)


before = balance(ids["ben"])
r = rec()
record("recording money already confirmed warns instead",
       r.status_code == 409 and r.get_json()["possible_match"] and r.get_json()["already_recorded"]
       and balance(ids["ben"]) == before, r.get_data(as_text=True))
intent(mom, student_id=ids["ben"], amount=20)
r = rec(amount=20)
record("an open claim for that dancer is offered first",
       r.status_code == 409 and any(x["amount"] == "20.00" for x in r.get_json()["open"]), r.get_data(as_text=True))
r = rec(amount=20, force=True)
record("'record anyway' posts it", r.status_code == 201 and balance(ids["ben"]) == before - 20,
       f"{r.status_code} {balance(ids['ben'])} {r.get_data(as_text=True)}")
record("studio-recorded rows name no parent",
       r.get_json()["pending_payment"]["source"] == "admin" and r.get_json()["pending_payment"]["parent_name"] is None)
with app.app_context():
    n = PendingPayment.query.count()
r = rec(student_id=None, family_id=999, amount=5)
record("an unknown family is a 404", r.status_code == 404, r.get_data(as_text=True))
r = studio.post("/api/pending-payments/record", json={
    "family_id": ids["fam"], "amount": 30, "method": "zelle", "force": True,
    "allocations": [{"student_id": ids["zed"], "amount": 30}]})
with app.app_context():
    record("a bad split records nothing", r.status_code == 400 and PendingPayment.query.count() == n,
           f"{r.status_code} {PendingPayment.query.count()} vs {n}")

# ── Parent sees rejections ──
rid = intent(mom, amount=12).get_json()["pending_payment"]["id"]
studio.post(f"/api/pending-payments/{rid}/reject", json={"admin_note": "Never arrived"})
mine = {x["id"]: x for x in mom.get("/api/my-payments").get_json()["pending"]}
record("the parent can read why it was rejected", mine[rid]["admin_note"] == "Never arrived", str(mine.get(rid)))
record("a rejected payment can't be confirmed",
       studio.post(f"/api/pending-payments/{rid}/confirm", json={}).status_code == 400)

# ── Old pages and reminders ──
r = mom.post("/api/payments/claim", json={"student_id": ids["ava"], "amount": 7, "method": "zelle"})
record("the one-step claim still works and gets a code",
       r.status_code == 201 and r.get_json()["pending_payment"]["ref_code"], r.get_data(as_text=True))
with app.app_context():
    link = routes._portal_link()
record("reminders link into the pay flow", "next=" in link and "pay" in link, link)
r = mom.get("/auth/login?next=/parent?pay=1")
record("a signed-in parent follows that link", r.location.endswith("/parent?pay=1"), r.location)

# ── Square invoices the app did not send (autopay) ──
import base64, hashlib, hmac, json  # noqa: E401,E402

from app.crypto import encrypt  # noqa: E402
from app.models import AuditLog  # noqa: E402

with app.app_context():
    Setting.set("payments_square_webhook_signature_key", encrypt("squarekey"))
admin_mail = []
routes._email_admins = lambda subject, body: admin_mail.append(subject)
routes.square_service.customer_email = lambda customer_id: {"cust_1": "Harris@Example.test"}.get(customer_id)


def hook(invoice_id, email=None, cents=4500, kind="invoice.payment_made", customer_id=None, status="PAID"):
    recipient = {"given_name": "Pat", "family_name": "Payer"}
    if email:
        recipient["email_address"] = email
    if customer_id:
        recipient["customer_id"] = customer_id
    body = json.dumps({"type": kind, "data": {"object": {"invoice": {
        "id": invoice_id, "status": status, "version": 2, "primary_recipient": recipient,
        "payment_requests": [{"total_completed_amount_money": {"amount": cents, "currency": "USD"}}],
    }}}})
    url = "http://localhost/api/webhooks/square"
    sig = base64.b64encode(hmac.new(b"squarekey", (url + body).encode(), hashlib.sha256).digest()).decode()
    return anon.post("/api/webhooks/square", data=body, content_type="application/json",
                     headers={"x-square-hmacsha256-signature": sig})


def rows(invoice_id):
    with app.app_context():
        return [(p.student_id, p.family_id, float(p.amount), p.status, p.source, p.id)
                for p in PendingPayment.query.filter_by(reference=invoice_id).all()]


before = balance(ids["ava"]) + balance(ids["ben"])
r = hook("inv_family", email="harris@example.test", cents=4700)
got = rows("inv_family")
record("an autopay invoice waits for approval", r.get_json()["status"] == "queued" and len(got) == 1
       and got[0][3:5] == ("pending", "square"),
       f"{r.get_json()} {got}")
record("it matches the household by email", got[0][:2] == (None, ids["fam"]) and got[0][2] == 47.0, str(got))
record("nothing posts until she confirms", balance(ids["ava"]) + balance(ids["ben"]) == before)
record("admins are told", len(admin_mail) == 1, str(admin_mail))
r = hook("inv_family", email="harris@example.test", cents=4700)
record("a redelivery adds nothing", r.get_json()["status"] == "already_recorded" and len(rows("inv_family")) == 1
       and len(admin_mail) == 1, r.get_data(as_text=True))
r = studio.post(f"/api/pending-payments/{got[0][5]}/confirm", json={})
asked = r.get_json()
record("she is asked which dancer before a shared address splits it",
       r.status_code == 409 and asked.get("needs_allocation")
       and round(sum(float(s["suggested"]) for s in asked["students"]), 2) == 47.0, r.get_data(as_text=True))
r = studio.post(f"/api/pending-payments/{got[0][5]}/confirm", json={"allocations": [
    {"student_id": s["id"], "amount": s["suggested"]} for s in asked["students"] if float(s["suggested"]) > 0]})
record("confirming splits it across the family", r.status_code == 200
       and round(before - balance(ids["ava"]) - balance(ids["ben"]), 2) == 47.0, r.get_data(as_text=True))

hook("inv_lookup", customer_id="cust_1")
record("the email is looked up when the event omits it", rows("inv_lookup")[0][1] == ids["fam"], str(rows("inv_lookup")))

# ── One child's address must not spread money over siblings ──
with app.app_context():
    Student.query.get(ids["ben"]).parent_email = "benonly@example.test"
    db.session.commit()
hook("inv_one_child", email="benonly@example.test", cents=1100)
record("an address on one dancer matches that dancer", rows("inv_one_child")[0][:2] == (ids["ben"], None),
       str(rows("inv_one_child")))
hook("inv_partial_login", email="dad@example.test", cents=1200)
record("a login linked to one child matches that child", rows("inv_partial_login")[0][:2] == (ids["ava"], None),
       str(rows("inv_partial_login")))
hook("inv_full_login", email="mom@example.test", cents=1300)
record("a login linked to every child matches the family", rows("inv_full_login")[0][:2] == (None, ids["fam"]),
       str(rows("inv_full_login")))
with app.app_context():
    Family.query.get(ids["fam"]).secondary_email = "dad@example.test"
    db.session.commit()
hook("inv_partial_household", email="dad@example.test", cents=1400)
record("a partial login outranks the household field", rows("inv_partial_household")[0][:2] == (ids["ava"], None),
       str(rows("inv_partial_household")))

with app.app_context():
    for child in ("ava", "ben"):
        Student.query.get(ids[child]).parent_email_2 = "dad@example.test"
    db.session.commit()
hook("inv_partial_everywhere", email="dad@example.test", cents=1500)
record("a partial login is never suggested a family split",
       rows("inv_partial_everywhere")[0][:2] == (None, None), str(rows("inv_partial_everywhere")))

hook("inv_stranger", email="nobody@example.test")
got = rows("inv_stranger")
record("an unknown payer still reaches the inbox", got and got[0][:2] == (None, None), str(got))
r = studio.post(f"/api/pending-payments/{got[0][5]}/confirm", json={})
record("it asks who it is for", r.status_code == 409 and r.get_json().get("needs_target"), r.get_data(as_text=True))
before = balance(ids["zed"])
r = studio.post(f"/api/pending-payments/{got[0][5]}/confirm", json={"student_id": ids["zed"]})
record("and posts to the chosen dancer", r.status_code == 200 and balance(ids["zed"]) == before - 45.0,
       r.get_data(as_text=True))

r = hook("inv_partial", email="harris@example.test", status="PARTIALLY_PAID")
record("a part-paid invoice is ignored", r.get_json()["status"] == "ignored" and not rows("inv_partial"))

sent = len(admin_mail)
r1 = hook("inv_declined", email="harris@example.test", kind="invoice.scheduled_charge_failed", status="UNPAID")
r2 = hook("inv_declined", email="harris@example.test", kind="invoice.scheduled_charge_failed", status="UNPAID")
with app.app_context():
    logged = AuditLog.query.filter_by(action="payment.square_autopay_failed").count()
record("a failed autopay is logged and mailed once",
       r1.get_json()["status"] == "logged" and r2.get_json()["status"] == "already_recorded"
       and logged == 1 and len(admin_mail) == sent + 1 and not rows("inv_declined"),
       f"{r1.get_json()} {r2.get_json()} {logged}")

# ── One transfer, one credit ──
before = balance(ids["zed"])
r = studio.post("/api/pending-payments/record",
                json={"student_id": ids["zed"], "amount": 61, "method": "zelle", "reference": "BANK-778899"})
record("studio records a bank payment", r.status_code == 201, r.get_data(as_text=True))
with app.app_context():
    twin = PendingPayment(student_id=ids["zed"], parent_id=1, amount=61, method="zelle", fund="studio",
                          status="pending", ref_code="TWIN22")
    other = PendingPayment(student_id=ids["zed"], parent_id=1, amount=59, method="zelle", fund="studio",
                           status="pending", ref_code="TWIN33", reference="BANK-778899")
    db.session.add_all([twin, other])
    db.session.commit()
    twin_id, other_id = twin.id, other.id
r = studio.post(f"/api/pending-payments/{twin_id}/confirm", json={})
record("confirming a later report of it is stopped",
       r.status_code == 409 and r.get_json()["possible_duplicate"] and balance(ids["zed"]) == before - 61,
       r.get_data(as_text=True))
r = studio.post(f"/api/pending-payments/{other_id}/confirm", json={})
record("a matching reference is caught even when the amount differs",
       r.status_code == 409 and r.get_json().get("possible_duplicate"), r.get_data(as_text=True))
r = studio.post(f"/api/pending-payments/{twin_id}/confirm", json={"force": True})
record("she can still record a true second payment",
       r.status_code == 200 and balance(ids["zed"]) == before - 122, r.get_data(as_text=True))

r = hook("inv_noamount", email="nobody@example.test", cents=0)
got = rows("inv_noamount")
record("a paid invoice with no amount is still queued", r.get_json()["status"] == "queued" and got and got[0][2] == 0,
       f"{r.get_json()} {got}")
r = studio.post(f"/api/pending-payments/{got[0][5]}/confirm", json={"student_id": ids["zed"]})
record("it can't be confirmed without an amount", r.status_code == 400, r.get_data(as_text=True))
hook("inv_noamount", email="nobody@example.test", cents=1234)
record("a later notice fills the amount in", rows("inv_noamount")[0][2] == 12.34, str(rows("inv_noamount")))

first = intent(mom, amount=33).get_json()
again = intent(mom, amount=33).get_json()
fresh = intent(mom, amount=33, new=True).get_json()
record("a repeat says it resumed the same code",
       again["resumed"] and again["pending_payment"]["ref_code"] == first["pending_payment"]["ref_code"], str(again))
record("a second transfer gets its own code",
       not fresh["resumed"] and fresh["pending_payment"]["ref_code"] != first["pending_payment"]["ref_code"], str(fresh))

# ── Wider review ──
from datetime import date, datetime, timedelta  # noqa: E402

from app.models import PendingPayment as Row  # noqa: E402


def add_row(**fields):
    fields = {"student_id": ids["zed"], "parent_id": 1, "method": "zelle", "fund": "studio",
              "status": "pending", **fields}
    with app.app_context():
        row = Row(**fields)
        db.session.add(row)
        db.session.commit()
        return row.id


def confirm(pid, **body):
    return studio.post(f"/api/pending-payments/{pid}/confirm", json=body)


def ledger(amount):
    with app.app_context():
        return Transaction.query.filter_by(student_id=ids["zed"], type="payment", amount=amount).all()


long_ago = datetime.utcnow() - timedelta(days=40)
with app.app_context():
    db.session.add(Transaction(student_id=ids["zed"], type="payment", amount=73, category="tuition",
                               fund="studio", payment_method="cash", created_by=1,
                               transaction_date=date.today() - timedelta(days=30),
                               created_at=datetime.utcnow() - timedelta(days=30)))
    db.session.commit()
r = confirm(add_row(amount=73, created_at=long_ago, ref_code="OLDROW"))
record("an old row still sees money entered since it began", r.status_code == 409, r.get_data(as_text=True))

r = confirm(add_row(amount=74, reference="tuition"))
record("a wordy reference doesn't flag every tuition payment", r.status_code == 200, r.get_data(as_text=True))

gone = add_row(amount=75)
confirm(gone)
with app.app_context():
    txn = Row.query.get(gone).transaction_id
studio.delete(f"/api/transactions/{txn}")
r = confirm(add_row(amount=75))
record("a deleted entry is called out as deleted",
       r.status_code == 409 and "later deleted" in r.get_json()["already_recorded"][0], r.get_data(as_text=True))

r = confirm(add_row(amount=76, method="cashapp", ref_code="ITSTHS"), method="zelle", reference="ZL-5566")
paid = ledger(76)
record("the bank's method and number are kept",
       r.status_code == 200 and paid[0].payment_method == "zelle" and "ZL-5566" in paid[0].description,
       r.get_data(as_text=True))

sq = add_row(amount=77, source="square", method="square", reference="inv_dated",
             sent_at=datetime.utcnow() - timedelta(days=15))
r = confirm(sq, method="cash", reference="nope")
paid = ledger(77)
record("a Square payment is dated when collected and keeps its invoice id",
       r.status_code == 200 and (date.today() - paid[0].transaction_date).days in (14, 15, 16)
       and paid[0].payment_method == "square" and "inv_dated" in paid[0].description,
       f"{r.get_data(as_text=True)} {[t.transaction_date for t in paid]}")

with app.app_context():
    mom_id = User.query.filter_by(username="mom").first().id
    Row.query.filter_by(parent_id=mom_id, status="started").delete()
    db.session.commit()
for n in range(20):
    add_row(student_id=ids["ava"], parent_id=mom_id, amount=500 + n, status="started",
            ref_code=f"STALE{n}", created_at=long_ago)
mine = mom.get("/api/my-payments").get_json()["pending"]
record("old unfinished payments stay on the portal",
       sum(x["status"] == "started" for x in mine) == 20, str(len(mine)))
r = intent(mom, amount=19)
record("so they count against the limit", r.status_code == 429, r.get_data(as_text=True))

with app.app_context():
    for child in ("ava", "ben", "ava", "ben"):
        db.session.add(Transaction(student_id=ids[child], type="payment", amount=41, category="tuition",
                                   fund="studio", payment_method="zelle", created_by=1,
                                   description="Online payment via zelle", transaction_date=date.today()))
    db.session.commit()
r = confirm(add_row(student_id=None, family_id=ids["fam"], amount=82))
record("two like family payments in a day still flag a third",
       r.status_code == 409 and r.get_json().get("possible_duplicate"), r.get_data(as_text=True))
warned = " ".join(r.get_json().get("already_recorded", []))
record("the warning lists the rows it added up, not one claimed payment",
       "Ava" in warned and "Ben" in warned and "$41.00" in warned and "separate ones" in warned, warned)

with app.app_context():
    db.session.add(Transaction(student_id=ids["zed"], type="charge", amount=88, category="company_other",
                               fund="company", created_by=1, transaction_date=date.today()))
    db.session.commit()
sq = add_row(amount=88, source="square", method="square", reference="inv_company")
r = confirm(sq)
record("a Square payment for a Company dancer asks which balance",
       r.status_code == 409 and r.get_json().get("needs_fund") and not ledger(88), r.get_data(as_text=True))
record("an unknown fund is refused", confirm(sq, fund="pizza").status_code == 400)
r = confirm(sq, fund="company")
record("and posts to the one chosen", r.status_code == 200 and ledger(88)[0].fund == "company",
       r.get_data(as_text=True))

page = anon.get("/auth/login?next=/parent?pay%3D1").get_data(as_text=True)
record("the sign-in form keeps the pay link", 'action="/auth/login?next=' in page)

print(f"\nSUMMARY: {sum(results)}/{len(results)} passed.")
sys.exit(0 if all(results) else 1)

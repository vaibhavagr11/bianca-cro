from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import html
import json

import pytest
from fastapi.testclient import TestClient

from app import brief_api, brief_v2
from app.brief_verification import Verdict
from app.main import app


NOW = datetime(2026, 11, 5, 14, tzinfo=UTC)
SALES = "deal_progression"
DELIVERY = "delivery"
SALES_ASK = "Send pricing for the paid rollout"


def deal(key: str) -> dict:
    return {"id": f"{key}-opportunity", "company_id": key, "name": key,
            "stage": "2. In Talks", "stage_rank": 2, "owner_code": "RG", "removed_at": None}


def email(key: str, company: str, body: str, *, days: int = 2, outgoing: bool = False,
          thread: str | None = None) -> dict:
    ours = {"address": "rafael@bianca.example", "name": "Rafael"}
    theirs = {"address": f"buyer@{company}.example", "name": "Buyer"}
    at = NOW - timedelta(days=days)
    expectation = ({"state": "expected", "latest_message_id": key, "latest_content_hash": f"h-{key}",
                    "evidence_message_id": key, "evidence_content_hash": f"h-{key}"} if outgoing else None)
    return {"id": key, "thread_id": thread or key, "company_id": company, "subject": key,
            "body": body, "source": "gmail", "occurred_at": at, "created_at": at, "meta": {},
            "participants": {"from": [ours if outgoing else theirs], "to": [theirs if outgoing else ours]},
            "external_id": key, "content_hash": f"h-{key}", "unclassified": False, "reply_expectation": expectation}


def insight(key: str, company: str, text: str, scope: str | None, *, type_: str = "commitment",
            origin: dict | None = None, quote: str | None = None, owner_side: str | None = "bianca",
            dated: bool = True) -> dict:
    at = origin["occurred_at"] if origin else NOW - timedelta(days=2)
    return {"id": key, "opportunity_id": f"{company}-opportunity", "company_id": company, "type": type_,
            "text": text, "quote": quote or text, "owner_side": owner_side, "owner_name": None,
            "due_date": NOW.date() if dated else None, "status": "open", "action_scope": scope,
            "source": origin["source"] if origin else "notes", "unit_id": origin["thread_id"] if origin else key,
            "origin_record_id": origin["id"] if origin else key, "source_record_ids": [origin["id"] if origin else key],
            "occurred_at": at, "created_at": at, "meta": {}, "last_extracted_at": at,
            "origin_occurred_at": at if origin else None, "updated_at": at}


class Result(list):
    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return list(self)


class BriefData:
    def __init__(self, deals, messages, insights, profiles, *, meetings=(), changes=(), domains=(), contacts=()):
        self.deals = deals
        self.messages = messages
        self.insights = insights
        self.profiles = profiles
        self.meetings = meetings
        self.changes = changes
        self.domains = domains
        self.contacts = contacts
        self.last_contact_days = 2
        self.briefed = []           # days a brief was already sent, for the weekly nudge
        self.resurfaced = []        # per earlier brief, the quiet In Talks deals it listed
        self.last_contact = {}      # company id -> days since the last record (None: no record at all)

    def transaction(self):
        return nullcontext()

    def execute(self, query, params=()):
        if "from company_domains" in query:
            return Result(self.domains)
        if "from contacts" in query:
            return Result(self.contacts)
        if "from workspaces" in query:
            return Result([{"timezone": "UTC", "internal_domains": ["bianca.example"]}])
        if "from team_members" in query:
            return Result([{"owner_code": "RG", "full_name": "Rafael Gómez", "email": "rafael@bianca.example",
                            "receives_brief": True}])
        if "from briefs" in query:
            if "resurfaced" in query:
                return Result([{"deals": names} for names in self.resurfaced])
            if "for_date" in query:
                return Result([{"for_date": day} for day in self.briefed])
            return Result([{"created_at": NOW - timedelta(hours=6)}])
        if "from opportunity_profiles" in query:
            return Result(self.profiles)
        if "from opportunities o" in query:
            return Result(self.deals)
        if "from insights i" in query:
            return Result() if "count(*)" in query else Result(self.insights)
        if "from opportunity_changes" in query:
            return Result(self.changes)
        if "source = 'calendar'" in query:
            cancelled = "and meta->>'status' = 'cancelled'" in query
            return Result(m for m in self.meetings if (m["meta"]["status"] == "cancelled") == cancelled)
        if "from sync_runs" in query:
            return Result()
        if "max(occurred_at) as last" in query:
            days = {d["company_id"]: self.last_contact.get(d["company_id"], self.last_contact_days) for d in self.deals}
            return Result([{"company_id": company, "last": NOW - timedelta(days=n)} for company, n in days.items()
                           if n is not None])
        if "created_at >" in query or "occurred_at > %s" in query:
            return Result(m for m in self.messages if m["occurred_at"] > params[1])
        if "from source_records" in query and "source = 'gmail'" in query:
            if "distinct on (thread_id)" in query:
                latest = {}
                for message in sorted(self.messages, key=lambda m: m["occurred_at"]):
                    latest[message["thread_id"]] = message
                return Result(latest.values())
            latest_first = "occurred_at desc" in query
            return Result(sorted(self.messages, key=lambda m: (m["thread_id"], -m["occurred_at"].timestamp()
                                                                 if latest_first else m["occurred_at"].timestamp())))
        if "from source_records" in query and "id = any" in query:
            return Result([m for m in self.messages if m["id"] in params[0]])
        raise AssertionError(f"Unexpected query: {query}")


@pytest.fixture
def brief_client(monkeypatch):
    monkeypatch.setattr(brief_api.timeline, "utcnow", lambda: NOW)
    monkeypatch.setattr(brief_api.actions, "latest", lambda *_: {})
    monkeypatch.setattr(brief_api, "_workspace_id", lambda _: "workspace")
    monkeypatch.setattr(brief_api, "_claude", lambda: None)

    def unavailable_plan(*_):
        raise ValueError("Simulate the planner being unavailable")

    monkeypatch.setattr(brief_api.brief, "plan_for", unavailable_plan)

    def client_for(data):
        monkeypatch.setattr(brief_api.db, "connect", lambda: nullcontext(data))
        return TestClient(app)

    return client_for


@pytest.fixture
def scoped_brief(brief_client):
    rollout_ask = "Can you send pricing for the paid rollout by November 5?"
    dashboard_ask = "Please fix the sales dashboard export."
    inbound = email("mixed-email", "mixed", f"{rollout_ask} {dashboard_ask}")
    old_quote = "Could you send the renewal proposal?"
    old = email("old-email", "repeat", old_quote, days=6, thread="repeat-thread")
    repeat = email("quoted-support-email", "repeat", f"Could you fix the export? Earlier: {old_quote}",
                   thread="repeat-thread")
    outgoing = email("outbound-sales-ask", "sales-wait", "Can you approve the proposal?", days=8, outgoing=True)
    support = email("outbound-support-ask", "support-wait", "Can you retry the report?", days=8, outgoing=True)
    later_support = email("later-support-ask", "sales-wait", "Can you retry the export?", outgoing=True)
    stale = email("unscoped-support-email", "unscoped", "Could you add another dashboard?", days=2)
    messages = [inbound, old, repeat, outgoing, support, later_support, stale]
    insights = [
        insight("pricing", "mixed", "Share the pricing deck", SALES),
        insight("pilot", "mixed", "Send the pilot terms", SALES),
        insight("dashboard", "mixed", "Fix the sales dashboard export", DELIVERY, type_="next_step",
                origin=inbound, quote=dashboard_ask),
        insight("incoming", "mixed", SALES_ASK, SALES, type_="next_step", origin=inbound,
                quote=rollout_ask),
        insight("old-ask", "repeat", "Send the renewal proposal", SALES, type_="next_step",
                origin=old, quote=old_quote, dated=False),
        insight("outgoing", "sales-wait", "Customer to approve the proposal", SALES, type_="next_step",
                origin=outgoing, quote=outgoing["body"], owner_side="customer", dated=False),
        insight("outgoing-support", "support-wait", "Customer to retry the report", DELIVERY, type_="next_step",
                origin=support, quote=support["body"], owner_side="customer", dated=False),
        insight("later-support", "sales-wait", "Customer to retry the export", DELIVERY, type_="next_step",
                origin=later_support, quote=later_support["body"], owner_side="customer", dated=False),
        insight("legacy", "unscoped", "Add another dashboard", None, type_="next_step", origin=stale),
        insight("budget", "renewal", "Buyer confirmed the renewal budget", SALES, type_="buying_signal",
                owner_side=None, dated=False),
    ]
    profiles = [
        {"opportunity_id": "mixed-opportunity", "generated_at": NOW, "profiler_version": "profile-v3",
         "profile": {"refs": {"I1": "dashboard"}, "recommended_actions": [
             {"action": "Refactor the analytics exporter", "why": "Support request", "urgency": "high",
              "evidence": ["I1"], "action_scope": SALES}
         ]}},
        {"opportunity_id": "renewal-opportunity", "generated_at": NOW, "profiler_version": "profile-v3",
         "profile": {"refs": {"I1": "budget"}, "recommended_actions": [
             {"action": "Confirm the renewal decision date", "why": "The buyer has budget", "urgency": "high",
              "evidence": ["I1"], "action_scope": SALES},
             {"action": "Repair the data connector", "why": "An existing customer needs help", "urgency": "high",
              "evidence": ["I1"], "action_scope": DELIVERY},
         ]}},
    ]
    deals = [deal(key) for key in ("repeat", "sales-wait", "support-wait", "unscoped")]
    deals.append({**deal("mixed"), "stage": "4. Pilot", "stage_rank": 4})
    deals.append({**deal("renewal"), "stage": "5. Working Client", "stage_rank": 5})
    return brief_client(BriefData(deals, messages, insights, profiles))


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_brief_requires_sales_scope_for_stored_actions_and_exact_email_asks(scoped_brief, version):
    response = scoped_brief.post(f"/brief/build?dry_run=true&version={version}",
                                 headers={"X-Ingest-Token": "test-token"})
    assert response.status_code == 200
    result = response.json()
    html = result["html"]
    assert "Share the pricing deck" in html
    assert "Send the pilot terms" in html
    assert SALES_ASK in html
    assert "Confirm the renewal decision date" not in html
    assert "Fix the sales dashboard export" not in html
    assert "Refactor the analytics exporter" not in html
    assert "Repair the data connector" not in html
    assert "Add another dashboard" in html       # extracted before scopes existed: shown until re-extracted
    assert "quoted-support-email" not in html
    # (the not-yet-scoped "Add another dashboard" row now shows, linking to its own email)

    if version == "v2":
        founder = result["payload"]["sections"][0]
        due_now = {row["text"] for row in founder["today"] if row["tag"] == "Due now"}
        assert due_now == {"Share the pricing deck", "Send the pilot terms"}
        assert any(row["tag"] == "Reply needed" and row["text"] == SALES_ASK for row in founder["today"])
        assert [row["thread_id"] for row in founder["waiting"]] == ["outbound-sales-ask"]
        assert "Customer to approve the proposal" in html
    else:
        ask_row, = [row for row in html.split("</tr>") if SALES_ASK in row]
        assert f"{NOW:%b} {NOW.day}" not in ask_row


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("excluded_stage, rank", [(" 5.  WORKING CLIENTS ", 5), ("0. Paused", 0), (" PAUSED ", 0)])
def test_brief_excludes_clients_after_sheet_status_changes(brief_client, version, excluded_stage, rank):
    working = deal("Existing Account") | {"stage": "4. Pilot", "stage_rank": 4}
    pilot = deal("Sales Pilot") | {"stage": "4. Pilot", "stage_rank": 4}
    work_text = "Send the operational delivery report"
    pilot_text = "Send the pilot acceptance terms"
    insights = [
        insight("working-promise", working["company_id"], work_text, SALES),
        insight("pilot-promise", pilot["company_id"], pilot_text, SALES),
    ]

    def calendar(title, company, *, rules_company=None, status="confirmed"):
        return {"id": title, "subject": title, "company_id": company, "rules_company_id": rules_company,
                "occurred_at": NOW + timedelta(hours=2),
                "participants": {"attendees": [{"address": "rafael@bianca.example"}]}, "meta": {"status": status}}

    meetings = [
        calendar("Delivery check-in", working["company_id"]),
        calendar("Rescheduled implementation workshop", None, rules_company=working["company_id"]),
        calendar("Onboarding review called off", None, rules_company=working["company_id"], status="cancelled"),
        calendar("Pilot scoping call", pilot["company_id"]),
        calendar("Partner discussion", None),
    ]
    messages = [email("Operations agenda", working["company_id"], "We have an update for the operations team.", days=0)]
    changes = [{"company_id": pilot["company_id"], "name": pilot["name"], "owner_code": "RG",
                "field": "stage", "old_value": "3. Proposal", "new_value": "4. Pilot", "sync_run_id": "sync"}]
    data = BriefData([working, pilot], messages, insights, [], meetings=meetings, changes=changes)
    client = brief_client(data)

    def build():
        response = client.post(f"/brief/build?dry_run=true&version={version}", headers={"X-Ingest-Token": "test-token"})
        assert response.status_code == 200
        return response.json()

    before = build()
    for text in (working["name"], work_text, "Delivery check-in", "Rescheduled implementation workshop",
                 "Operations agenda", pilot_text, "Pilot scoping call", "Partner discussion"):
        assert text in before["html"]
    if version == "v1":
        assert "Onboarding review called off" in before["html"]

    working.update(stage=excluded_stage, stage_rank=rank)
    changes.insert(0, {"company_id": working["company_id"], "name": working["name"], "owner_code": "RG",
                       "field": "stage", "old_value": "4. Pilot", "new_value": working["stage"],
                       "sync_run_id": "next-sync"})

    after = build()
    output = json.dumps(after)
    for text in (working["name"], work_text, "Delivery check-in", "Rescheduled implementation workshop",
                 "Onboarding review called off", "Operations agenda", excluded_stage, "working-promise"):
        assert text not in output
    for text in (pilot_text, "Pilot scoping call", "Partner discussion"):
        assert text in after["html"] and text in after["text"]
    assert "3. Proposal" in after["html"]
    # Exclusion preserves the evidence, so returning to an active status restores the account's work.
    working.update(stage="4. Pilot", stage_rank=4)
    resumed = build()
    for text in (working["name"], work_text, "Delivery check-in", "Rescheduled implementation workshop"):
        assert text in resumed["html"]


@pytest.mark.parametrize("excluded_stage", ["5. Working client", "0. Paused", "Paused"])
def test_waiting_rows_disappear_when_the_account_is_excluded(brief_client, excluded_stage):
    company = deal("Awaiting Customer")
    message = email("scope-approval", company["company_id"], "Can you approve the scope?", days=8, outgoing=True)
    ask = insight("scope-ask", company["company_id"], "Customer to approve the scope", SALES,
                  type_="next_step", origin=message, owner_side="customer", dated=False)
    client = brief_client(BriefData([company], [message], [ask], []))

    def build():
        response = client.post("/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"})
        assert response.status_code == 200
        return response.json()

    before = build()
    assert [row["deal"] for row in before["payload"]["sections"][0]["waiting"]] == [company["name"]]
    company.update(stage=excluded_stage, stage_rank=5 if excluded_stage.startswith("5") else 0)
    after = json.dumps(build())
    assert company["name"] not in after and message["thread_id"] not in after


@pytest.mark.parametrize("verification", ["off", "shadow"])
@pytest.mark.parametrize("customer_commitment", [False, True], ids=["original-ask", "customer-commitment"])
def test_waiting_on_a_reply_excludes_the_same_action_across_founder_sections(
        monkeypatch, brief_client, verification, customer_commitment):
    company = {**deal("buyer"), "owner_code": "NC"}
    quote = "I'll confirm approval." if customer_commitment else "Can you approve the proposal?"
    waiting_action = "Customer to approve the proposal"
    duplicate_move = "Ask again for proposal approval"
    other_move = "Send the revised pricing sheet"
    other_quote = "The pricing sheet needs to be revised."
    original = email("original", "buyer", f"{quote} {other_quote}", days=11, outgoing=not customer_commitment,
                     thread="proposal")
    followup = "Thanks, I'll look out for it." if customer_commitment else "Checking in on this."
    latest = email("latest", "buyer", followup, days=8, outgoing=True, thread="proposal")
    latest["reply_expectation"].update(evidence_message_id=original["external_id"],
                                       evidence_content_hash=original["content_hash"],
                                       evidence_quote=quote, response=waiting_action)
    insights = [
        insight("approval", "buyer", waiting_action, SALES, type_="commitment" if customer_commitment else "next_step",
                origin=original, quote=quote, owner_side="customer", dated=False),
        insight("pricing", "buyer", other_move, SALES, type_="need", origin=original, quote=other_quote,
                owner_side=None, dated=False),
    ]
    profiles = [{"opportunity_id": company["id"], "generated_at": NOW, "profile": {
        "refs": {"I1": "approval", "I2": "pricing"},
        "recommended_actions": [
            {"action": duplicate_move, "evidence": ["I1"], "action_scope": SALES},
            {"action": other_move, "evidence": ["I1", "I2"], "action_scope": SALES},
        ],
    }}]
    checked = []

    class Gate:
        as_of = NOW
        audit = {}

        def __call__(self, actions):
            checked.extend(actions)
            return {a.key: Verdict("waiting" if a.kind == "waiting" else "still_owed", "fixture") for a in actions}

        def ready_fields(self):
            return {}

        def finalize(self, conn, response):
            pass

    monkeypatch.setattr(brief_api, "create_gate", lambda *_: Gate())
    client = brief_client(BriefData([company], [original, latest], insights, profiles))
    response = client.post(f"/brief/build?dry_run=true&version=v2&verification={verification}",
                           headers={"X-Ingest-Token": "test-token"})
    assert response.status_code == 200
    result = response.json()
    sections = {s["owner"]: s for s in result["payload"]["sections"]}
    assert [h["move"]["text"] for h in sections["NC"]["highlights"]] == [other_move]
    assert [(w["thread_id"], w["action"]) for w in sections["RG"]["waiting"]] == [("proposal", waiting_action)]
    for body in (result["html"], result["text"]):
        assert body.count(waiting_action) == 1
        assert duplicate_move not in body
        assert other_move in body
    if verification == "shadow":
        assert {a.kind for a in checked} == {"waiting", "recommendation"}
        assert all(a.text != duplicate_move for a in checked)


def test_waiting_row_beyond_display_cap_stays_out_of_highlights_and_followups(monkeypatch, brief_client):
    monkeypatch.setattr(brief_v2, "MAX_WAITING", 1)
    deals, messages, insights, profiles = [], [], [], []
    for name, age in (("visible", 7), ("capped", 8)):
        company = deal(name)
        quote = f"Can you approve the {name} proposal?"
        action = f"Customer to approve the {name} proposal"
        ask = email(f"{name}-ask", name, quote, days=age, outgoing=True)
        ask["reply_expectation"].update(evidence_quote=quote, response=action)
        deals.append(company)
        messages.append(ask)
        insights.append(insight(f"{name}-approval", name, action, SALES, type_="next_step", origin=ask, quote=quote,
                                owner_side="customer", dated=False))
        profiles.append({"opportunity_id": company["id"], "generated_at": NOW, "profile": {
            "refs": {"I1": f"{name}-approval"},
            "recommended_actions": [
                {"action": f"Follow up on the {name} proposal approval", "evidence": ["I1"], "action_scope": SALES},
            ],
        }})
    client = brief_client(BriefData(deals, messages, insights, profiles))
    response = client.post("/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"})
    assert response.status_code == 200
    result = response.json()
    founder = result["payload"]["sections"][0]
    assert [w["deal"] for w in founder["waiting"]] == ["visible"]
    assert founder["more_waiting"] == 1
    assert not founder["highlights"]
    assert not founder["followups"]
    for body in (result["html"], result["text"]):
        assert "Customer to approve the visible proposal" in body
        assert "Customer to approve the capped proposal" not in body
        assert "Follow up on the capped proposal approval" not in body


@pytest.mark.parametrize("with_next_move", [False, True], ids=["follow-up-only", "with-next-move"])
@pytest.mark.parametrize("tagged", [False, True], ids=["legacy-profile", "tagged-profile"])
def test_profile_followup_stays_out_of_deals_to_move(brief_client, with_next_move, tagged):
    company = deal("Prospect Co")
    company_id = company["company_id"]
    followup = ("See whether the buyer has an answer on last week's proposal." if tagged else
                "Check in with the buyer on the proposal we sent last week.")
    next_move = "Send a revised proposal with the requested pricing options."
    refs = {"I1": "sent-proposal"}
    recommendations = [{"action": followup, "evidence": ["I1"], "action_scope": SALES}]
    if tagged:
        recommendations[0]["followup_only"] = True
    insights = [insight("sent-proposal", company_id, "The buyer received the proposal last week.", SALES,
                        type_="buying_signal", dated=False)]
    if with_next_move:
        refs["I2"] = "pricing-options"
        insights.append(insight("pricing-options", company_id, "The buyer asked to compare pricing options.", SALES,
                                type_="need", dated=False))
        recommendations.append({"action": next_move, "evidence": ["I2"], "action_scope": SALES})
    profiles = [{"opportunity_id": company["id"], "generated_at": NOW, "profile": {
        "refs": refs, "recommended_actions": recommendations,
    }}]
    data = BriefData([company], [], insights, profiles)
    data.last_contact_days = 9
    client = brief_client(data)
    response = client.post("/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"})
    assert response.status_code == 200
    result = response.json()
    founder = result["payload"]["sections"][0]
    assert [h["move"]["text"] for h in founder["highlights"]] == ([next_move] if with_next_move else [])
    assert len(founder["followups"]) == 1
    assert founder["followups"][0]["tag"] == "Follow up"
    # B-10 (11/12): the check-in is not printed as written; the row says how long it has been and what to do.
    topic = "last week's proposal" if tagged else "the proposal we sent last week"
    nudge = f"Prospect Co: 9 days since the last contact on record - follow up this week (re: {topic})."
    assert founder["followups"][0]["text"] == nudge
    assert not founder["waiting"]
    for body, wording in ((result["html"], html.escape(nudge)), (result["text"], nudge)):
        assert body.count(wording) == 1
        assert body.index("Follow-ups that may be needed") < body.index(wording)
        assert (next_move in body) == with_next_move
        assert followup not in body and html.escape(followup) not in body


# ---- finding 15 (11/09 evals): a vendor's support ticket was reported as "Delta: Customer replied"

def test_vendor_ticket_or_help_desk_mail_is_never_reported_as_a_customer_reply(brief_client):
    delta = deal("delta")
    reply = email("Re: store list", "delta", "Thanks, received.", days=0)
    ticket = email("[VIP Help Center] Request #48213: store file", "delta", "Your request was updated.", days=0)
    ticket["participants"]["from"] = [{"address": "support@datavendor.zendesk.com", "name": "VIP Support"}]
    agent = email("Re: VIP data access", "delta", "We reset the access.", days=0)
    agent["participants"]["from"] = [{"address": "support@datavendor.zendesk.com", "name": "VIP Support"}]
    vendor = email("Data feed timing", "delta", "The feed runs on Mondays.", days=0)
    vendor["participants"]["from"] = [{"address": "ops@datavendor.com", "name": "Vendor Ops"}]
    domains = [{"domain": "delta.example", "company_id": "delta", "evidence_count": 9, "origin": "learned"},
               {"domain": "datavendor.com", "company_id": "delta", "evidence_count": 2, "origin": "learned"}]
    for message in (ticket, agent, vendor):          # one record per thread, so each can produce a change row
        client = brief_client(BriefData([delta], [message], [], [], domains=domains))
        result = client.post("/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"}).json()
        assert "Customer replied" not in result["html"]
        changes = [c["text"] for c in result["payload"]["changes"]]
        if message is ticket:
            assert changes == []                     # a ticket notice is not a development at all
        else:
            sender = message["participants"]["from"][0]["address"].split("@")[1]
            assert changes == [f"Email from {sender} on this deal (nothing new extracted): {message['subject']}"]
    client = brief_client(BriefData([delta], [reply], [], [], domains=domains))
    result = client.post("/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"}).json()
    assert [c["text"] for c in result["payload"]["changes"]] == ["Customer replied (nothing new extracted): Re: store list"]
    v1 = brief_client(BriefData([delta], [ticket], [], [])).post(
        "/brief/build?dry_run=true&version=v1", headers={"X-Ingest-Token": "test-token"}).json()
    assert "Customer replied" not in v1["html"]


# ---- findings 11 and 5 (11/09 evals): prep was blank on every meeting; prep ignored the invite's guest

def _meeting(title, company, guests=(), *, hours=3):
    people = [{"address": "rafael@bianca.example", "name": "Rafael", "response": "accepted"}, *guests]
    return {"id": title, "subject": title, "company_id": company, "rules_company_id": None,
            "occurred_at": NOW + timedelta(hours=hours), "participants": {"attendees": people},
            "meta": {"status": "confirmed"}}


class PassingGate:
    """A pre-send check that keeps every row, so the test exercises the verified path without a model."""
    as_of = NOW
    audit = {}

    def __call__(self, actions):
        return {a.key: Verdict("waiting" if a.kind == "waiting" else "still_owed", "fixture") for a in actions}

    def ready_fields(self):
        return {}

    def finalize(self, conn, response):
        pass


def status_check_data():
    company = deal("Legal Review Co")
    action = "Confirm whether legal approved the pilot terms before sending the order form."
    quote = "Bianca needs to confirm whether legal approved the pilot terms before sending the order form."
    original = email("legal-status-evidence", company["company_id"], quote)
    evidence = insight("legal-status", company["company_id"], quote, SALES, type_="need", origin=original,
                       quote=quote, owner_side=None, dated=False)
    entry = {
        "action": action, "action_kind": "status_check", "responsible_side": "bianca",
        "status_question": "Has legal approved the pilot terms?",
        "commercial_impact": "The answer determines whether Bianca can send the order form.",
        "why": "The legal approval determines whether the order form can be sent.",
        "evidence": ["I1"], "action_scope": SALES,
    }
    profile = {"opportunity_id": company["id"], "generated_at": NOW, "profile": {
        "refs": {"I1": evidence["id"]}, "recommended_actions": [entry],
    }}
    return BriefData([company], [original], [evidence], [profile])


@pytest.mark.parametrize("verification", ["off", "shadow"])
def test_explicit_status_check_uses_its_source_and_rec_ref_in_brief_and_full_view(
        monkeypatch, brief_client, verification):
    checked = []

    class Gate(PassingGate):
        def __call__(self, actions):
            checked.extend(actions)
            return super().__call__(actions)

    monkeypatch.setattr(brief_api, "create_gate", lambda *_: Gate())
    monkeypatch.setattr(brief_api.settings, "brief_action_secret", __import__("pydantic").SecretStr("secret"))
    monkeypatch.setattr(brief_api.actions, "link", lambda ref, *_: f"https://actions.example/{ref}")
    data = status_check_data()
    action = data.profiles[0]["profile"]["recommended_actions"][0]["action"]
    ref = f"rec:{brief_api._recommendation_ref(data.deals[0]['id'], action)}"
    result = brief_client(data).post(f"/brief/build?dry_run=true&version=v2&verification={verification}",
                                     headers={"X-Ingest-Token": "test-token"}).json()
    for payload in (result["payload"], result["full_payload"]):
        founder = payload["sections"][0]
        [highlight] = founder["highlights"]
        assert highlight["deal"] == "Legal Review Co"
        assert highlight["move"]["tag"] == "Confirm status"
        assert highlight["move"]["text"] == action
        assert "Nov 3" in highlight["move"]["when"]
        assert founder["also_active"] == []
    for body in (html.unescape(result["html"]), result["text"], html.unescape(result["full_html"])):
        assert action in body and "Confirm status" in body
    for body in (result["html"], result["full_html"]):
        assert "Email · Nov 3" in html.unescape(body) and f"https://actions.example/{ref}" in body
    if verification == "shadow":
        assert checked
        assert all(a.key.startswith(ref) and a.origin_record_id == "legal-status-evidence"
                   and a.kind == "recommendation" for a in checked)


@pytest.mark.parametrize("verdict", ["handled", "unclear", "waiting"])
def test_status_check_verdict_removes_it_from_both_brief_and_full_highlights(monkeypatch, brief_client, verdict):
    checked = []

    class Gate(PassingGate):
        def __call__(self, actions):
            checked.extend(actions)
            return {a.key: Verdict(verdict, "fixture") for a in actions}

    monkeypatch.setattr(brief_api, "create_gate", lambda *_: Gate())
    result = brief_client(status_check_data()).post("/brief/build?dry_run=true&version=v2&verification=shadow",
                                                    headers={"X-Ingest-Token": "test-token"}).json()
    assert checked and all(a.origin_record_id == "legal-status-evidence" for a in checked)
    for payload in (result["payload"], result["full_payload"]):
        assert payload["sections"][0]["highlights"] == []
    if verdict == "handled":
        for body in (result["html"], result["text"], result["full_html"]):
            assert "Confirm whether legal approved" not in body


@pytest.mark.parametrize("verification", ["off", "shadow"])
@pytest.mark.parametrize("invalid", [
    "stage-only", "legacy-generic", "missing-evidence", "pipeline-evidence", "customer-owned", "unclear-owner",
    "missing-question", "missing-impact", "generic-question", "missing-source", "bad-quote", "stale-profile",
    "inferred-source-date",
])
def test_ineligible_status_checks_do_not_surface_in_brief_or_full_view(
        monkeypatch, brief_client, verification, invalid):
    monkeypatch.setattr(brief_api, "create_gate", lambda *_: PassingGate())
    data = status_check_data()
    entry = data.profiles[0]["profile"]["recommended_actions"][0]
    if invalid == "stage-only":
        data.messages = data.insights = data.profiles = []
    elif invalid == "legacy-generic":
        entry.clear()
        entry.update(action="Check where this deal stands", evidence=["I1"], action_scope=SALES)
    elif invalid == "missing-evidence":
        entry["evidence"] = []
    elif invalid == "pipeline-evidence":
        entry["evidence"] = ["P1"]
    elif invalid == "customer-owned":
        entry["responsible_side"] = "customer"
    elif invalid == "unclear-owner":
        entry.pop("responsible_side")
    elif invalid == "missing-question":
        entry.pop("status_question")
    elif invalid == "missing-impact":
        entry.pop("commercial_impact")
    elif invalid == "generic-question":
        entry["status_question"] = "What is the status?"
    elif invalid == "missing-source":
        data.messages = []
    elif invalid == "bad-quote":
        data.insights[0]["quote"] = "An unsupported status question."
    elif invalid == "stale-profile":
        data.profiles[0]["generated_at"] = NOW - timedelta(days=3)
    elif invalid == "inferred-source-date":
        data.messages[0]["meta"]["date_inferred"] = True
    result = brief_client(data).post(f"/brief/build?dry_run=true&version=v2&verification={verification}",
                                     headers={"X-Ingest-Token": "test-token"}).json()
    for payload in (result["payload"], result["full_payload"]):
        founder = payload["sections"][0]
        assert founder["highlights"] == [] and founder["also_active"] == []
    for body in (html.unescape(result["html"]), result["text"], html.unescape(result["full_html"])):
        assert "Confirm whether legal approved" not in body and "Check where this deal stands" not in body


@pytest.mark.parametrize("verification", ["off", "shadow"])
def test_every_meeting_tied_to_a_deal_gets_a_prep_line(monkeypatch, brief_client, verification):
    monkeypatch.setattr(brief_api, "create_gate", lambda *_: PassingGate())
    ana = {"address": "ana@owing.example", "name": "Ana Ruiz", "response": "accepted"}
    ally = {"address": "ally@freestylesnacks.example", "name": "", "response": "accepted"}
    stranger = {"address": "sam@unknown-firm.com", "name": "Sam", "response": "needsAction"}
    deals = [deal("owing"), deal("quiet"), {**deal("Freestyle Snacks"), "company_id": "freestyle"}]
    insights = [insight("promise", "owing", "Send the pilot pricing", SALES)]
    meetings = [
        _meeting("Pricing review", "owing", [ana]),
        _meeting("Catch-up", "quiet", [{"address": "leo@quiet.example", "name": "Leo", "response": "declined"}]),
        _meeting("30 Minute Call (Rafael Gómez)", None, [ally]),
        _meeting("Intro call", None, [stranger]),
    ]
    client = brief_client(BriefData(deals, [], insights, [], meetings=meetings))
    response = client.post(f"/brief/build?dry_run=true&version=v2&verification={verification}",
                           headers={"X-Ingest-Token": "test-token"})
    assert response.status_code == 200
    result = response.json()
    prep = {m["title"]: (m["deal"], m["prep"]) for m in result["payload"]["sections"][0]["meetings"]}
    assert prep["Pricing review"] == ("owing", "With Ana Ruiz (accepted). Due now: Send the pilot pricing.")
    assert prep["Catch-up"] == ("quiet", "Leo declined the invite - confirm it is still on. "
                                         "No open item on record - last contact Nov 3.")
    # Finding 5: the accepted guest's domain names a pipeline company, so the meeting is tied to that deal.
    assert prep["30 Minute Call (Rafael Gómez)"] == (
        "Freestyle Snacks", "With ally@freestylesnacks.example (accepted). No open item on record - last contact Nov 3. "
                            "(deal matched by guest domain freestylesnacks.example)")
    assert prep["Intro call"] == (None, "With Sam (not yet answered). No pipeline deal matched - check who this is with.")
    for title, (linked, line) in prep.items():
        assert line and line in html.unescape(result["html"]) and line in result["text"]
    assert all(line for linked, line in prep.values() if linked)


@pytest.mark.parametrize("excluded_stage", ["5. Working client", "0. Paused", "Paused"])
def test_guest_domain_matching_needs_one_distinctive_company_and_respects_exclusions(brief_client, excluded_stage):
    grupo = {"address": "ana@grupobimbo.com", "name": "Ana", "response": "accepted"}
    koala = {"address": "kim@koala.example", "name": "Kim", "response": "accepted"}
    known = {"address": "pat@kof.example", "name": "Pat", "response": "accepted"}
    deals = [{**deal("Grupo Pelon"), "company_id": "pelon"}, {**deal("FEMSA MX"), "company_id": "femsa"},
             {**deal("Koala Eco"), "company_id": "koala", "stage": excluded_stage,
              "stage_rank": 0 if "Paused" in excluded_stage else 5}]
    meetings = [_meeting("Bimbo intro", None, [grupo]), _meeting("Koala sync", None, [koala]),
                _meeting("Whitespace review", None, [known])]
    domains = [{"domain": "kof.example", "company_id": "femsa", "evidence_count": 4, "origin": "learned"}]
    client = brief_client(BriefData(deals, [], [], [], meetings=meetings, domains=domains))
    result = client.post("/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"}).json()
    found = {m["title"]: m["deal"] for m in result["payload"]["sections"][0]["meetings"]}
    # A generic name cannot pick a deal; an excluded client's meeting stays out; a learned domain links.
    assert found == {"Bimbo intro": None, "Whitespace review": "FEMSA MX"}


# ---- B-10 / B-11 (11/12): weekly "follow up this week" nudge; Paused suggested after five unanswered emails

def test_waiting_rows_nudge_weekly_and_suggest_paused_after_five_unanswered_emails(brief_client):
    silent = [email(f"silent-{n}", "silent", "Can you confirm the pilot dates?", days=days, outgoing=True,
                    thread="silent-thread") for n, days in enumerate((42, 35, 28, 21, 14))]
    midweek = [email(f"mid-{n}", "midweek", "Can you confirm the pilot dates?", days=days, outgoing=True,
                     thread="mid-thread") for n, days in enumerate((40, 33, 26, 19, 12))]
    weekly = email("weekly-ask", "weekly", "Can you approve the proposal?", days=14, outgoing=True)
    told = email("told-ask", "told", "Can you share the store list?", days=15, outgoing=True)
    data = BriefData([deal("silent"), deal("midweek"), deal("weekly"), deal("told")],
                     [*silent, *midweek, weekly, told], [], [])
    data.briefed = [NOW.date() - timedelta(days=1)]          # yesterday's brief carried "told"'s day-14 nudge
    result = brief_client(data).post("/brief/build?dry_run=true&version=v2",
                                     headers={"X-Ingest-Token": "test-token"}).json()
    rows = {w["deal"]: w for w in result["payload"]["sections"][0]["waiting"]}
    assert rows["silent"]["nudges"] == 5
    text = result["text"]
    # Decision 11/17: the Paused suggestion keeps the weekly cadence and takes the nudge's place on that day.
    assert "• silent: To Buyer · 5 emails with no reply - consider moving to Paused (14d since Oct 22)" in text
    assert "• midweek: To Buyer · no reply to our 5 emails (12d since Oct 24)" in text    # its day-7 mark has passed
    assert text.count("consider moving to Paused") == 1 and text.count("follow up this week") == 1
    assert "• weekly: To Buyer · no reply yet, 2 weeks since your last email - follow up this week (14d since Oct 22)" in text
    assert "• told: To Buyer · no reply yet (15d since Oct 21)" in text      # at most one nudge per 7 days


def test_nudge_thresholds_are_settings(monkeypatch, brief_client):
    monkeypatch.setattr(brief_api.settings, "brief_pause_after_emails", 2)
    monkeypatch.setattr(brief_api.settings, "brief_nudge_every_days", 10)
    two = [email(f"two-{n}", "two", "Can you confirm?", days=days, outgoing=True, thread="two-thread")
           for n, days in enumerate((20, 10))]
    ten = email("ten-ask", "ten", "Can you approve the proposal?", days=10, outgoing=True)
    result = brief_client(BriefData([deal("two"), deal("ten")], [*two, ten], [], [])).post(
        "/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"}).json()
    assert "2 emails with no reply - consider moving to Paused" in result["text"]
    assert "10 days since your last email - follow up this week" in result["text"]


# ---- B-02 (11/12): an item in "Waiting on their reply" never also appears in "Deals to move"

@pytest.mark.parametrize("verification", ["off", "shadow"])
def test_waiting_deal_with_only_waiting_statements_has_no_deals_to_move_row(monkeypatch, brief_client, verification):
    monkeypatch.setattr(brief_api, "create_gate", lambda *_: PassingGate())
    ask = email("proposal-ask", "farmater", "Can you approve the proposal?", days=9, outgoing=True)
    ask["reply_expectation"].update(evidence_quote=ask["body"], response="Customer to approve the proposal")
    insights = [
        insight("approval", "farmater", "Customer to approve the proposal", SALES, type_="next_step", origin=ask,
                quote=ask["body"], owner_side="customer", dated=False),
        insight("waiting-note", "farmater", "Wait for the buyer's reply on the proposal", SALES, type_="next_step",
                dated=False),
        insight("silence", "farmater", "No reply since Oct 27", SALES, type_="blocker", owner_side=None, dated=False),
    ]
    profiles = [{"opportunity_id": "farmater-opportunity", "generated_at": NOW, "profile": {
        "refs": {"I1": "silence", "I2": "waiting-note"},
        "blockers": [{"text": "No reply since Oct 27", "evidence": ["I1"]}],
        "recommended_actions": [{"action": "Keep following up with the buyer", "evidence": ["I2"],
                                 "action_scope": SALES}]}}]
    client = brief_client(BriefData([deal("farmater")], [ask], insights, profiles))
    result = client.post(f"/brief/build?dry_run=true&version=v2&verification={verification}",
                         headers={"X-Ingest-Token": "test-token"}).json()
    founder = result["payload"]["sections"][0]
    assert [w["deal"] for w in founder["waiting"]] == ["farmater"]
    assert founder["highlights"] == [] and founder["followups"] == [] and founder["today"] == []
    for body in (result["html"], result["text"]):
        assert body.count("farmater") == 1               # one row: the Waiting row
        for leak in ("No reply since", "Wait for the buyer", "Keep following up", "Check where this deal stands"):
            assert leak not in body


# ---- B-09 (11/12): no table longer than 7 rows, and nothing left out silently

@pytest.mark.parametrize("verification", ["off", "shadow"])
def test_no_table_lists_more_than_seven_rows_and_says_how_many_were_left_out(monkeypatch, brief_client, verification):
    monkeypatch.setattr(brief_api, "create_gate", lambda *_: PassingGate())
    names = [f"Deal {n:02d}" for n in range(1, 10)]
    deals = [deal(name) for name in names]
    insights = [insight(f"promise-{name}", name, f"Send the proposal to {name}", SALES) for name in names]
    waits = []
    for name in names:
        ask = email(f"ask-{name}", name, "Can you approve the proposal?", days=8, outgoing=True)
        waits.append(ask)
    meetings = [_meeting(f"Call {n}", name, hours=n) for n, name in enumerate(names, start=1)]
    client = brief_client(BriefData(deals, waits, insights, [], meetings=meetings))
    result = client.post(f"/brief/build?dry_run=true&version=v2&verification={verification}",
                         headers={"X-Ingest-Token": "test-token"}).json()
    founder = result["payload"]["sections"][0]
    assert len(founder["today"]) == 9 and founder["more_today"] == 0     # decision 11/17: this table is never cut
    assert len(founder["highlights"]) <= 7 and len(founder["followups"]) <= 7
    assert len(founder["meetings"]) == 7 and founder["more_meetings"] == 2
    assert len(founder["waiting"]) <= 7
    assert len(founder["waiting"]) + founder["more_waiting"] == (9 if verification == "off" else len(founder["waiting"]))
    assert f"{brief_api.DISPLAY['RG'][0]} 9 today" in result["subject"]
    page = html.unescape(result["html"])
    assert "Needs you today (9)" in page and "more need you today" not in page + result["text"]
    for body in (page, result["text"]):                                 # a capped table names what it left out
        assert "+ 2 more on your calendar: Deal 08, Deal 09" in body
        if verification == "off":
            assert "+ 3 more in the Sheet waiting on a reply: Deal 07, Deal 08, Deal 09" in body
    for table in page.split("<table")[1:]:
        rows = table.split("</table>")[0]
        assert rows.count("<tr>") - 1 <= (9 if ">Due now<" in rows else 7)        # header row aside


def test_table_limit_is_a_setting(monkeypatch, brief_client):
    monkeypatch.setattr(brief_api.settings, "brief_max_table_rows", 4)
    names = [f"Deal {n}" for n in range(1, 7)]
    insights = [insight(f"promise-{name}", name, f"Send the proposal to {name}", SALES) for name in names]
    result = brief_client(BriefData([deal(name) for name in names], [], insights, [])).post(
        "/brief/build?dry_run=true&version=v2", headers={"X-Ingest-Token": "test-token"}).json()
    founder = result["payload"]["sections"][0]
    assert len(founder["today"]) == 6 and founder["more_today"] == 0 and len(founder["highlights"]) <= 4


# ---- B-12 (11/12): frozen In Talks deals come back in small batches, never all at once

def test_quiet_in_talks_deals_come_back_three_a_day_longest_untouched_first(monkeypatch, brief_client):
    quiet = {f"Quiet {n}": days for n, days in enumerate((70, 50, 40, 30, 20), start=1)}
    deals = [{**deal(name), "next_step": "- Reconnect after their reorg"} for name in quiet]
    deals += [deal("Never Seen"), deal("Active"), {**deal("Proposal"), "stage": "3. Proposal", "stage_rank": 3},
              {**deal("On Hold"), "stage": "0. Paused", "stage_rank": 0},
              {**deal("Dated"), "next_step": "- Call in January (complete by Jan 15, 2027)"}, deal("Waiting")]
    ask = email("waiting-ask", "Waiting", "Can you approve the proposal?", days=20, outgoing=True)
    data = BriefData(deals, [ask], [], [])
    data.last_contact = {**quiet, "Never Seen": None, "Active": 3, "Proposal": 60, "On Hold": 60, "Dated": 60,
                         "Waiting": 20}

    def build():
        result = brief_client(data).post("/brief/build?dry_run=true&version=v2",
                                         headers={"X-Ingest-Token": "test-token"}).json()
        return result, result["payload"]["sections"][0]

    result, founder = build()
    # In Talks only, nothing else open, not dated in the Sheet, not waiting: 6 qualify, 3 are shown.
    assert [r["deal"] for r in founder["resurfaced"]] == ["Never Seen", "Quiet 1", "Quiet 2"]
    assert founder["quiet_in_talks"] == 6
    page = html.unescape(result["html"])
    assert "Quiet In Talks deals to revisit (3 of 6)" in page
    assert "last contact Aug 27 (10 weeks ago) · Sheet next step: Reconnect after their reorg" in page
    assert "no email, meeting or note on record" in page
    assert "A few each day, longest-untouched first." in page
    assert "• Quiet 1 - last contact Aug 27 (10 weeks ago) · Sheet next step: Reconnect after their reorg" in result["text"]
    for name in ("Quiet 3", "Quiet 4", "Quiet 5"):
        assert f"<b>{name}</b>" not in page

    data.resurfaced = [["Never Seen", "Quiet 1", "Quiet 2"]]         # yesterday's brief listed those
    _, founder = build()
    assert [r["deal"] for r in founder["resurfaced"]] == ["Quiet 3", "Quiet 4", "Quiet 5"]
    data.resurfaced.append(["Quiet 3", "Quiet 4", "Quiet 5"])        # all six listed inside the cooldown
    _, founder = build()
    assert founder["resurfaced"] == []

    data.resurfaced = []
    monkeypatch.setattr(brief_api.settings, "brief_resurface_per_day", 1)
    assert [r["deal"] for r in build()[1]["resurfaced"]] == ["Never Seen"]
    monkeypatch.setattr(brief_api.settings, "brief_resurface_per_day", 0)
    result, founder = build()
    assert founder["resurfaced"] == [] and "Quiet In Talks deals" not in result["html"]


# ---- B-07 (11/12): pilots stay in the funnel under a stricter sales-only filter (the Smearcase card)

@pytest.mark.parametrize("version", ["v1", "v2"])
def test_pilot_deal_shows_only_items_classified_as_deal_progression(monkeypatch, brief_client, version):
    product_work = ["Add the store-level export to the dashboard", "Fix the SKU mapping for the pilot stores",
                    "Build the weekly out-of-stock report"]
    pricing = "Send pricing for the paid rollout"
    pilot = {**deal("Smearcase"), "stage": "4. Pilot", "stage_rank": 4}
    talks = deal("Prospect")
    insights = [insight(f"legacy-{n}", "Smearcase", text, None) for n, text in enumerate(product_work)]
    insights += [insight("pricing", "Smearcase", pricing, SALES),
                 insight("delivery", "Smearcase", "Reset the pilot users' passwords", DELIVERY),
                 insight("legacy-prospect", "Prospect", "Share the onboarding checklist", None)]
    profiles = [{"opportunity_id": pilot["id"], "generated_at": NOW, "profile": {
        "refs": {"I1": "legacy-0"}, "recommended_actions": [
            {"action": "Ship the export before the pilot review", "evidence": ["I1"], "action_scope": SALES}]}}]
    client = brief_client(BriefData([pilot, talks], [], insights, profiles))
    result = client.post(f"/brief/build?dry_run=true&version={version}", headers={"X-Ingest-Token": "test-token"}).json()
    assert pricing in result["html"] and "Smearcase" in result["html"]          # the pilot is still in the funnel
    for text in (*product_work, "Reset the pilot users", "Ship the export before the pilot review"):
        assert text not in result["html"] and text not in result["text"]
    assert "Share the onboarding checklist" in result["html"]                   # other stages keep legacy items

    monkeypatch.setattr(brief_api.settings, "brief_pilot_strict_scope", False)
    relaxed = client.post(f"/brief/build?dry_run=true&version={version}", headers={"X-Ingest-Token": "test-token"}).json()
    assert product_work[0] in relaxed["html"]


# ---- findings 4 and 16 (11/09 evals): "Send Patricio the overview" although Rafael had already replied to him

@pytest.mark.parametrize("verification", ["off", "shadow"])
def test_suggestion_whose_thread_we_already_answered_is_flagged_or_left_to_the_pre_send_check(
        monkeypatch, brief_client, verification):
    checked = []

    class Gate(PassingGate):
        def __call__(self, actions):
            checked.extend(actions)
            return super().__call__(actions)

    monkeypatch.setattr(brief_api, "create_gate", lambda *_: Gate())
    ask = email("patricio-ask", "FEMSA MX", "Could you walk us through the whitespace analysis?", days=6,
                thread="femsa-thread")
    reply = email("rafael-reply", "FEMSA MX", "Hi Patricio, here is the overview.", days=4, outgoing=True,
                  thread="femsa-thread")
    reply["reply_expectation"] = None
    other = email("other-ask", "Other Co", "Could you share a case study?", days=6, thread="other-thread")
    elsewhere = email("elsewhere", "Other Co", "Intro to our partner.", days=4, outgoing=True, thread="second-thread")
    elsewhere["reply_expectation"] = None
    suggestion = "Send Patricio the whitespace-analysis overview"
    control = "Send the case study to Other Co"
    insights = [
        insight("femsa-need", "FEMSA MX", "Patricio wants a walkthrough of the whitespace analysis", SALES,
                type_="need", origin=ask, quote=ask["body"], owner_side=None, dated=False),
        insight("other-need", "Other Co", "The buyer wants a case study", SALES, type_="need", origin=other,
                quote=other["body"], owner_side=None, dated=False),
    ]
    profiles = [
        {"opportunity_id": "FEMSA MX-opportunity", "generated_at": NOW, "profile": {"refs": {"I1": "femsa-need"},
         "recommended_actions": [{"action": suggestion, "evidence": ["I1"], "action_scope": SALES}]}},
        {"opportunity_id": "Other Co-opportunity", "generated_at": NOW, "profile": {"refs": {"I1": "other-need"},
         "recommended_actions": [{"action": control, "evidence": ["I1"], "action_scope": SALES}]}},
    ]
    client = brief_client(BriefData([deal("FEMSA MX"), deal("Other Co")], [ask, reply, other, elsewhere],
                                    insights, profiles))
    result = client.post(f"/brief/build?dry_run=true&version=v2&verification={verification}",
                         headers={"X-Ingest-Token": "test-token"}).json()
    moves = {h["deal"]: h["move"] for h in result["payload"]["sections"][0]["highlights"]}
    assert moves["FEMSA MX"]["text"] == suggestion and moves["Other Co"]["text"] == control
    if verification == "off":
        # No pre-send check ran: the row is kept but says we already wrote back in that thread.
        assert moves["FEMSA MX"]["when"].endswith("· you wrote back Nov 1 - still open?")
        assert "still open?" not in moves["Other Co"]["when"]          # an email in another thread proves nothing
    else:
        # The pre-send check receives the suggestion anchored to Patricio's email, so it can read the reply.
        anchored = {a.text: a for a in checked}
        assert anchored[suggestion].origin_record_id == "patricio-ask" and anchored[suggestion].kind == "recommendation"
        assert "still open?" not in moves["FEMSA MX"]["when"]

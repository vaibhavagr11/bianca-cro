"""Regression tests for brief v2. Each mirrors a failure seen in the Oct 28 briefs (v1, then the first v2 draft)."""

import re
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from app.brief import Meeting
from app.brief_v2 import (
    ChangeRow, DealView, Item, Note, TodayRow, Unanswered, _stage_badge, bucket, build_section, classify_event, completable,
    deal_status, describe_change,
    reply_text, first_sentence, has_request,
    is_new_insight, item_kind, norm, plain_text, primary_move, render, reply_label, resolve_owner, select_changes, subject,
    to_payload,
)
from app.main import app

TODAY = date(2026, 10, 28)
TEAM = {norm("Rafael Gómez"): "RG", norm("Nora Castro"): "NC", norm("Nadia de Luna"): "NDL"}
FOUNDERS = {"RG", "NC"}
DISPLAY = {"RG": "Rafael", "NC": "Nico", "NDL": "Nico DL"}
STAGES = {0: "0. Paused", 1: "1. Opening", 2: "2. In Talks", 3: "3. Proposal", 4: "4. Pilot", 5: "5. Working client"}


def item(deal, text="x", due=None, recorded=TODAY - timedelta(days=5), owner_name=None, deal_owner="NC", id="i",
         kind="owed"):
    route, basis, delegated = resolve_owner(owner_name, deal_owner, TEAM, FOUNDERS, DISPLAY)
    return Item(id, deal, text, due, recorded, owner_name, route, basis, delegated, "Notes · Oct 5", f"https://src/{id}",
                bucket(due, recorded, TODAY, 3, 14), kind)


def view(deal, rank, owner="NC", last=TODAY - timedelta(days=3), **kw):
    return DealView(deal, STAGES[rank], rank, owner, last, **kw)


def section(code, views, items):
    return build_section(code, code, DISPLAY[code], {v.deal: v for v in views}, items, [], TODAY, DISPLAY)


# ---- commitment classification (point 2): history, proposals and requests are not "We owe"

def test_item_kind_separates_promises_requests_proposals_and_notes():
    assert item_kind("commitment", None, "notes", "Nosotros mandamos el deck") == "owed"
    assert item_kind("next_step", TODAY, "notes", "revisar el jueves") == "next_step"
    assert item_kind("next_step", TODAY, "customer", "Can you send the proposal by Thursday?") == "customer_request"
    assert item_kind("next_step", TODAY, "bianca", "Could we review the pilot by Thursday?") == "proposed"
    # Campari: "les compartimos una breve presentacion" written by Bianca -> done/proposed, not owed
    assert item_kind("next_step", None, "bianca", "les compartimos una breve presentacion") == "proposed"
    # Arca Peru: "Nos gustaría reconectar" in Bianca's own email -> proposed, the next move is theirs
    assert item_kind("next_step", None, "bianca", "Nos gustaría reconectar y mostrarte") == "proposed"
    # Koala: "Se sumó el David, pidió un walkthrough" in the notes -> customer request
    assert item_kind("next_step", None, "notes", "Se sumó el David, pidió un walkthrough de la plataforma") == "customer_request"
    assert item_kind("next_step", None, "customer", "Can you share the file") == "customer_request"
    assert item_kind("next_step", None, "notes", "Armar mapa de zonas") == "next_step"


@pytest.mark.parametrize("days", [9, 21])
def test_unanswered_proposal_without_a_waiting_row_only_appears_in_followups(days):
    sent = TODAY - timedelta(days=days)
    proposal = item("Arca Peru", "Bianca proposed reconnecting with Renzo", recorded=sent,
                    deal_owner="RG", id="proposal", kind="proposed")
    v = view(proposal.deal, 2, owner="RG", last=sent)

    s = section("RG", [v], [proposal])

    assert not s.waiting and not s.highlights
    move, = s.followups
    assert move.tag == "Follow up" and proposal.text in move.text
    assert move.done == "insight:proposal"


def test_followup_only_proposals_leave_slots_for_deals_with_concrete_moves():
    proposals = [
        item("FEMSA MX", "Ask which commercial questions they want to answer", recorded=TODAY - timedelta(days=8),
             deal_owner="RG", id="femsa-ask", kind="proposed"),
        item("CCU Chile", "Ask for a date to show recent progress", recorded=TODAY - timedelta(days=9),
             deal_owner="RG", id="ccu-ask", kind="proposed"),
    ]
    moves = [
        item(f"Prospect {n}", f"Send draft terms for pilot {n}", due=TODAY + timedelta(days=4),
             deal_owner="RG", id=f"pilot-{n}")
        for n in range(6)
    ]
    views = [view(i.deal, 2, owner="RG", last=i.recorded) for i in proposals + moves]

    s = section("RG", views, proposals + moves)

    assert {v.deal for v, _, _ in s.highlights} == {i.deal for i in moves}
    assert {m.item_id for m in s.followups} == {i.id for i in proposals}
    assert {record.deal for record in s.audit if not record.selected and not record.signals} == {
        i.deal for i in proposals
    }


def test_completed_or_proposed_history_does_not_fill_the_deal_row():
    hist = item("Campari", "Bianca shared a presentation", deal_owner="RG", kind="proposed", id="h")
    rec = Note("Book the On Premise demo and handover", verified=True, link="https://ev")
    s = section("RG", [view("Campari", 4, owner="RG", recommendation=rec)], [hist])
    (_, move, _), = s.highlights
    assert move.tag == "AI recommendation" and "presentation" not in move.text


# ---- urgency (point 3)

def test_unanswered_email_needs_an_extracted_request_and_recency_to_be_today():
    assert reply_label(Unanswered("Next steps?", 1, None, True, "Share proposal")) == "reply_needed"
    assert reply_label(Unanswered("Presentación", 9, None, False)) is None
    assert reply_label(Unanswered("Contrato CCO", 13, None, True, "Confirm NDA terms")) == "follow_up"
    assert has_request("¿Podrían confirmar?") and has_request("please send")
    assert not has_request("Les comparto la presentación")


def test_reply_needed_in_today_but_fyi_email_is_not():
    s = section("RG", [view("Pernod", 3, owner="RG", unanswered=Unanswered("Próximos pasos?", 1, "l", True,
                                                                         "Confirm pilot criteria")),
                       view("Campari", 4, owner="RG", unanswered=Unanswered("Les comparto", 9, "l2", False))], [])
    assert [(r.deal, r.tag) for r in s.today] == [("Pernod", "Reply needed")]


@pytest.mark.parametrize("with_promise", [False, True], ids=["followup-only", "independent-promise"])
def test_older_inbound_ask_stays_in_followups(with_promise):
    received = TODAY - timedelta(days=9)
    request = item("Pernod", "Confirm the NDA terms", recorded=received, deal_owner="RG", id="request",
                   kind="customer_request")
    promise = item(request.deal, "Send the revised pricing sheet", due=TODAY + timedelta(days=4),
                   deal_owner="RG", id="pricing")
    unanswered = Unanswered("NDA terms", 9, request.link, True, action=request.text, item_id=request.id)
    v = view(request.deal, 2, owner="RG", unanswered=unanswered)

    s = section("RG", [v], [request, promise] if with_promise else [request])

    expected = [("We owe", promise.id)] if with_promise else []
    assert [(move.tag, move.item_id) for _, move, _ in s.highlights] == expected
    assert [(move.tag, move.item_id) for move in s.followups] == [("Follow up", request.id)]


def test_due_now_only_for_promises_due_within_three_days_or_tomorrow():
    assert bucket(TODAY + timedelta(days=1), TODAY, TODAY, 3, 14) == "today"
    assert bucket(TODAY - timedelta(days=3), TODAY, TODAY, 3, 14) == "today"
    assert bucket(TODAY - timedelta(days=4), TODAY, TODAY, 3, 14) == "overdue"
    assert bucket(TODAY - timedelta(days=27), TODAY, TODAY, 3, 14) == "stale"          # Campari Oct 1
    s = section("NC", [view("Smearcase", 4)],
                [item("Smearcase", "Send fix", due=TODAY, id="a"),
                 item("Smearcase", "Review data", due=TODAY, kind="next_step", id="b")])
    assert [r.text for r in s.today] == ["Send fix"]
    assert s.highlights[0][1].tag == "Next step noted"


def test_dated_customer_request_remains_visible_as_a_request():
    due = TODAY + timedelta(days=1)
    request = item("Smearcase", "Customer asked for the pilot proposal", due=due, kind="customer_request")
    s = section("NC", [view("Smearcase", 4)], [request])
    assert not s.today
    assert s.highlights[0][1].tag == "Customer asked"
    assert s.highlights[0][1].when == "requested by Oct 29"


# ---- stale opportunities and coverage (point 4)

def test_old_last_contact_means_confirm_status_not_active():
    assert deal_status(view("Bakr", 2, last=TODAY - timedelta(days=5)), TODAY) == "active"
    assert deal_status(view("Bakr", 2, last=TODAY - timedelta(days=22)), TODAY) == "unclear"
    assert deal_status(view("Bakr", 2, last=TODAY - timedelta(days=60)), TODAY) == "dormant"
    assert deal_status(view("Bakr", 2, last=None), TODAY) == "untracked"     # never seen: not listed
    s = section("NC", [view("Bakr", 2, last=TODAY - timedelta(days=22)), view("Zabs", 2, last=TODAY - timedelta(days=70))], [])
    assert s.highlights == [] and [v.deal for v in s.unclear] == ["Bakr"] and s.dormant == 1
    html = render([s], [], [], TODAY, 2, "c", True)
    assert "Confirm status" in html and "Nico&#x27;s inbox isn&#x27;t connected" in html


# ---- density and stale noise (points 1 and 5)

def test_deals_to_move_has_six_distinct_deals_and_the_same_heading_in_both_formats():
    views = [view(f"Deal {n}", 2) for n in range(8)]
    its = [item(f"Deal {n}", f"promise {n}-{k}", due=TODAY + timedelta(days=4), id=f"{n}-{k}")
           for n in range(8) for k in range(3)]
    s = section("NC", views, its)
    assert len(s.highlights) == len({v.deal for v, _, _ in s.highlights}) == 6
    assert len(s.also_active) == 2
    assert all(m.tag == "We owe" for _, m, _ in s.highlights)
    html = render([s], [], [], TODAY, 8, "c", False)
    assert "Deals to Move" in re.findall(r"<h3[^>]*>([^<]*)</h3>", html)
    assert "Deals to Move" in plain_text([s], TODAY).splitlines()
    assert html.count("promise 0-") == 1                                   # one move shown, not the whole list


def test_backlog_is_summarized_with_rare_exceptions_and_all_items_preserved():
    views = [view("FEMSA Arg", 5), view("Pernod", 3)]
    old = [item("FEMSA Arg", f"old {n}", due=TODAY - timedelta(days=20 + n), id=f"o{n}") for n in range(12)]
    promised = item("Pernod", "Send pilot proposal", due=TODAY - timedelta(days=18), id="p")
    s = section("NC", views, old + [promised])
    assert s.backlog.count >= 12 and s.backlog.top[0] == "FEMSA Arg"
    assert [i.id for i in s.backlog.exceptions] == ["p"]                   # only a promise to an active-stage deal
    html = render([s], [], [], TODAY, 2, "c", False)
    assert html.count("old ") <= 2                                          # no long list in the email
    assert len(to_payload([s], [], [])["sections"][0]["all_items"]) == 13   # nothing lost


# ---- ownership (kept from the first v2 draft)

def test_named_founder_beats_deal_owner_and_non_founders_are_delegated():
    assert resolve_owner("NORA CASTRO", "RG", TEAM, FOUNDERS, DISPLAY) == ("NC", "named", None)
    assert resolve_owner("Rob Rivers", "NC", TEAM, FOUNDERS, DISPLAY) == ("NC", "delegated", "Rob Rivers")
    assert resolve_owner("Nadia de Luna", "RG", TEAM, FOUNDERS, DISPLAY) == ("RG", "delegated", "Nico DL")
    assert resolve_owner(None, "RG", TEAM, FOUNDERS, DISPLAY) == ("RG", "deal_owner", None)


def test_delegated_never_today_and_other_founders_deal_not_duplicated():
    v = [view("Alicorp", 2), view("Pernod", 3, owner="RG", recommendation=Note("Confirm NDA", verified=True))]
    s = section("NC", v, [item("Alicorp", "Rob meets Stibo", due=TODAY, owner_name="Rob Rivers", id="r"),
                          item("Pernod", "Send deck", due=TODAY + timedelta(days=5), owner_name="Nora Castro",
                               deal_owner="RG", id="d")])
    assert s.today == [] and s.backlog.delegated == 1
    assert all(v.deal != "Pernod" for v, _, _ in s.highlights)              # Rafael's deal stays in Rafael's section
    assert {i["id"] for i in to_payload([s], [], [])["sections"][0]["all_items"]} == {"r", "d"}


# ---- recommendations and evidence

def test_unverified_recommendation_does_not_become_a_move():
    v = view("FEMSA MX", 2, recommendation=Note("Re-engage the buyer", verified=False))
    assert primary_move(v, TODAY, set()) is None


@pytest.mark.parametrize("full", [False, True], ids=["email", "full-brief"])
def test_recent_activity_and_summary_do_not_create_a_status_action(full):
    idle = [view(f"Quiet {rank}", rank, owner="RG", developments=1,
                 summary=Note("The pilot was discussed", verified=True)) for rank in (1, 2, 3, 4)]
    actual = item("Actual work", "Send the pilot agreement", due=TODAY + timedelta(days=4), deal_owner="RG")
    views = {v.deal: v for v in [*idle, view(actual.deal, 3, owner="RG")]}

    s = build_section("RG", "Rafael", "Rafael", views, [actual], [], TODAY, DISPLAY, full=full)

    assert [(v.deal, move.item_id) for v, move, _ in s.highlights] == [(actual.deal, actual.id)]
    assert s.also_active == []
    assert all(not record.selected for record in s.audit if record.deal.startswith("Quiet"))
    assert "Check where this deal stands" not in render([s], [], [], TODAY, len(views), "c", False, full=full)


def status_check_note(**changes):
    note = Note("Confirm the signing entity before preparing the pilot contract", verified=True,
                evidence=frozenset({"signatory"}), source="Email · Oct 26", on=TODAY - timedelta(days=2),
                ref="signing-entity", action_kind="status_check", responsible_side="bianca",
                status_question="Which legal entity will sign the pilot contract?",
                commercial_impact="The signing entity determines the contract and invoice terms",
                status_evidence_valid=True)
    return replace(note, **changes)


def test_evidence_backed_status_check_preserves_its_source_and_completion_ref():
    check = status_check_note()
    v = view("Andina Chile", 3, owner="RG", recommendation=check, recommendations=[check])

    s = section("RG", [v], [])

    _, move, _ = s.highlights[0]
    assert move.text == check.text and move.source == "Email · Oct 26"
    assert move.tag == "Confirm status" and move.when == "evidence Oct 26"
    assert move.done == "rec:signing-entity"
    assert completable([s], [])[move.done] == (v.deal, check.text)


@pytest.mark.parametrize("changes", [
    {"verified": False},
    {"status_evidence_valid": False},
    {"responsible_side": "customer"},
    {"responsible_side": "unclear"},
    {"status_question": None},
    {"status_question": "   "},
    {"commercial_impact": None},
    {"commercial_impact": "   "},
    {"commercial_impact": "Move the deal forward"},
    {"commercial_impact": "Determine the next steps"},
    {"evidence": frozenset()},
    {"source": ""},
    {"ref": None},
    {"on": None},
    {"on": TODAY + timedelta(days=1)},
    {"text": "   "},
    {"text": "Check where this deal stands"},
    {"status_question": "What is the current status?"},
    {"commercial_impact": "Confirm the current status"},
    {"status_question": "Has the buyer replied to our proposal?"},
    {"text": "Follow up on the pilot approval", "status_question": "Has the buyer approved our proposal yet?"},
    {"text": "Wait for the buyer's response", "status_question": "Has the buyer replied to our proposal?"},
])
def test_status_check_requires_a_grounded_question_with_commercial_impact(changes):
    check = status_check_note(**changes)
    v = view("Andina Chile", 3, owner="RG", recommendation=check, recommendations=[check])

    assert primary_move(v, TODAY, set()) is None
    s = section("RG", [v], [])
    assert s.highlights == s.also_active == []


@pytest.mark.parametrize("text", [
    "Check where this deal stands", "Confirm the current status",
    "Check where this opportunity stands with the buyer", "Confirm the customer status and next steps",
    "Check the status of this deal", "Confirm the current status of the pilot",
])
def test_legacy_generic_status_recommendation_cannot_supply_missing_status_evidence(text):
    check = Note(text, verified=True, evidence=frozenset({"recent-email"}), source="Email · Oct 26")
    v = view("Andina Chile", 3, owner="RG", recommendation=check, recommendations=[check])

    assert primary_move(v, TODAY, set()) is None
    assert section("RG", [v], []).highlights == []


def test_invalid_status_recommendation_leaves_a_separate_next_move_available():
    check = status_check_note(status_evidence_valid=False)
    actual = Note("Send the pilot agreement", verified=True, evidence=frozenset({"contract"}), ref="contract")
    v = view("Andina Chile", 3, owner="RG", recommendation=check, recommendations=[check, actual])

    s = section("RG", [v], [])

    assert [move.done for _, move, _ in s.highlights] == ["rec:contract"]


def test_still_open_customer_request_does_not_need_a_generic_status_fallback():
    request = item("Andina Chile", "Send the revised pilot agreement", recorded=TODAY - timedelta(days=22),
                   deal_owner="RG", kind="customer_request", id="agreement")
    s = section("RG", [view(request.deal, 3, owner="RG")], [request])

    assert [move.done for _, move, _ in s.highlights] == ["insight:agreement"]


def test_status_check_does_not_repeat_an_action_already_due_today():
    check = status_check_note()
    promise = item("Andina Chile", check.text, due=TODAY, deal_owner="RG", id="signatory")
    v = view(promise.deal, 3, owner="RG", recommendation=check, recommendations=[check])

    s = section("RG", [v], [promise])

    assert [row.done for row in s.today] == ["insight:signatory"]
    assert s.highlights == []
    separate = replace(check, text="Reconcile the signing entity with our billing team")
    v.recommendation, v.recommendations = separate, [separate]
    assert [move.done for _, move, _ in section("RG", [v], [promise]).highlights] == ["rec:signing-entity"]


def test_legacy_followup_recommendation_leaves_room_for_an_independent_move():
    followup = Note("Follow up on pilot approval", verified=True, evidence=frozenset({"approval"}), ref="approval")
    next_move = Note("Send the revised pricing sheet", verified=True, evidence=frozenset({"pricing"}), ref="pricing")
    v = view("Andina Chile", 2, owner="RG", recommendation=followup, recommendations=[followup, next_move])

    s = section("RG", [v], [])

    assert [move.text for _, move, _ in s.highlights] == [next_move.text]
    assert s.followups == []                         # B-10: three days after the last contact is too soon to nudge

    v.last_contact = TODAY - timedelta(days=9)
    s = section("RG", [v], [])
    assert [move.text for _, move, _ in s.highlights] == [next_move.text]
    assert [move.done for move in s.followups] == ["rec:approval"]
    assert all(move.tag == "Follow up" for move in s.followups)
    # B-10: the vague wording is replaced by how long it has been and what to do.
    assert [move.text for move in s.followups] == [
        "Andina Chile: 9 days since the last contact on record - follow up this week (re: pilot approval)."]


def test_first_sentence_keeps_moves_short():
    assert first_sentence("Call Ale. Ask for intros to the MDM owners. Then book.") == "Call Ale. Ask for intros to the MDM owners."
    assert first_sentence("Email Zach to follow up on the store data. Offer a template.") == "Email Zach to follow up on the store data."
    assert len(first_sentence("word " * 80)) <= 96
    assert first_sentence("Sharing data depends on the NDA. It is now at signature.") == "Sharing data depends on the NDA."


# ---- what changed (point 6)

def test_new_insight_requires_its_quote_in_a_newly_stored_record():
    assert is_new_insight("Necesitamos  la base", "hola necesitamos la base de cerveza")
    assert not is_new_insight("old quote", "only new text")


def test_changes_show_up_to_seven_rows_prospects_first_and_customer_replies_before_our_own_notes():
    # Until 11/17 this kept 3 prospect rows + 2 reserved for working clients (who are no longer in the brief at all)
    # and none for Opening deals, so a customer's reply could vanish on a busy day (finding 14, Campari).
    rows = [ChangeRow(f"P{n}", 3, "Next step noted: x", "Email", None) for n in range(6)]
    rows += [ChangeRow("Opening Co", 1, "Customer replied: hello", "Email", None, from_customer=True),
             ChangeRow("Campari", 4, "Customer replied (nothing new extracted): Re: pilot", "Email", None,
                       from_customer=True),
             ChangeRow("Late Co", 3, "Buying signal", "Notes", None, "late")]
    picked = select_changes(rows)
    assert [c.deal for c in picked] == ["Campari", "P0", "P1", "P2", "P3", "P4", "P5"]
    assert [c.deal for c in select_changes(rows, limit=9)][-2:] == ["Late Co", "Opening Co"]
    html = render([], [], picked, TODAY, 0, "c", False, more_changes=2)
    assert "What changed since the last brief (9)" in html and "+ 2 more changes on record, not shown" in html


def test_subject_and_meetings():
    m = Meeting(datetime(2026, 10, 28, 15, tzinfo=timezone.utc), "Gus <> Rafael", "Campari", "4. Pilot", ["RG"])
    s = build_section("RG", "Rafael", "Rafael", {}, [], [(m, "Lock handover date")], TODAY, DISPLAY)
    assert subject([s], TODAY) == "Bianca pipeline · Wed, Oct 28 · Rafael 0 today, 0 deals"
    assert "Lock handover date" in render([s], [], [], TODAY, 0, "c", False)


def test_v2_endpoint_requires_token():
    assert TestClient(app).post("/brief/build?version=v2&dry_run=true").status_code == 401


def test_quiet_deal_is_not_highlighted_even_with_a_recommendation():  # Maxine's (71d), Cumin Club (38d)
    rec = Note("Ask for contract status", verified=True)
    s = section("NC", [view("Maxine", 3, last=TODAY - timedelta(days=71), recommendation=rec),
                       view("Cumin", 4, last=TODAY - timedelta(days=38), recommendation=rec)], [])
    assert s.highlights == [] and [v.deal for v in s.unclear] == ["Cumin"] and s.dormant == 1


def test_untracked_pipeline_rows_are_not_listed_for_confirmation():
    s = section("RG", [view(f"Row {n}", 1, owner="RG", last=None) for n in range(12)], [])
    assert s.unclear == [] and s.dormant == 0


def test_sentence_split_ignores_numbered_stages():
    assert first_sentence("Early-stage deal (stage '2. In Talks') with no project yet. Next.") == \
        "Early-stage deal (stage '2. In Talks') with no project yet."


def test_planner_cannot_tag_or_select_deals():  # selection and tags are deterministic; no "Recommended today"
    v = view("Campari", 4, owner="RG", recommendation=Note("Book demo", verified=True))
    owed = item("Campari", "Add On Premise data", due=TODAY + timedelta(days=2), deal_owner="RG", id="c")
    html = render([section("RG", [v], [owed])], [], [], TODAY, 1, "c", False)
    assert "We owe" in html and "Recommended today" not in html


# ---- change detection by event time (round 3)

CUTOFF = datetime(2026, 10, 22, 14, 36, tzinfo=timezone.utc)   # the Oct 22 brief
NOW = datetime(2026, 10, 28, 17, 0, tzinfo=timezone.utc)
STORED_TODAY = datetime(2026, 10, 28, 16, 36, tzinfo=timezone.utc)


def test_femsa_oct14_meeting_is_backfill_not_new():
    assert classify_event(datetime(2026, 10, 14, 3, tzinfo=timezone.utc), STORED_TODAY, CUTOFF, NOW, 7) == "backfill"


def test_koala_oct21_meeting_is_not_a_new_development():
    kind = classify_event(datetime(2026, 10, 21, 3, tzinfo=timezone.utc), STORED_TODAY, CUTOFF, NOW, 7)
    assert kind != "new" and kind == "late"
    assert classify_event(datetime(2026, 10, 21, 3, tzinfo=timezone.utc), STORED_TODAY, CUTOFF, NOW, 0) == "backfill"


def test_campari_oct21_email_is_recorded_late_within_the_window():
    assert classify_event(datetime(2026, 10, 21, 23, 49, tzinfo=timezone.utc),
                          datetime(2026, 10, 23, 10, 17, tzinfo=timezone.utc), CUTOFF, NOW, 7) == "late"


def test_event_time_rules_new_seen_scheduled_undated():
    assert classify_event(datetime(2026, 10, 23, 3, tzinfo=timezone.utc), STORED_TODAY, CUTOFF, NOW, 7) == "new"  # Smearcase
    assert classify_event(datetime(2026, 10, 23, 3, tzinfo=timezone.utc), CUTOFF, CUTOFF, NOW, 7) == "seen"
    assert classify_event(datetime(2026, 11, 3, 14, tzinfo=timezone.utc), STORED_TODAY, CUTOFF, NOW, 7) == "scheduled"
    assert classify_event(None, STORED_TODAY, CUTOFF, NOW, 7) == "undated"
    assert classify_event(datetime(2026, 10, 25, tzinfo=timezone.utc), STORED_TODAY, CUTOFF, NOW, 7, reliable=False) == "undated"


def test_late_changes_are_labelled_with_their_event_date():
    c = ChangeRow("Campari", 4, "New blocker: x", "Email · Oct 21", None, "late", date(2026, 10, 21))
    html = render([], [], [c], TODAY, 0, "c", False, "Not shown as new: 3 older development(s)")
    assert "from Oct 21, recorded late" in html and "Not shown as new" in html


def test_new_changes_rank_before_late_ones():
    rows = [ChangeRow("A", 3, "x", "s", None, "late"), ChangeRow("B", 3, "y", "s", None, "new")]
    assert [c.deal for c in select_changes(rows)] == ["B", "A"]


# ---- deterministic deal selection (round 3)

def rg_oct28():
    """Rafael's eligible deals as of Oct 28, reduced to the signals the selection uses."""
    vb = Note("The pilot pricing terms need the budget owner's approval", verified=True,
              evidence=frozenset({"terms"}))
    rec = Note("Send the revised pilot terms for approval", verified=True, evidence=frozenset({"terms"}))
    d = lambda n: TODAY - timedelta(days=n)
    views = [
        view("Pernod Ricard", 3, owner="RG", last=d(2), blocker=vb, recommendation=rec, recommendations=[rec],
             unanswered=Unanswered("Próximos pasos?", 1, "l", True, "Confirm the pilot decision date")),
        view("Campari", 4, owner="RG", last=d(6), blocker=vb, recommendation=rec, recommendations=[rec], developments=1),
        view("Farmater", 4, owner="RG", last=d(1), blocker=vb, recommendation=rec, recommendations=[rec], developments=1),
        view("Andina Chile", 2, owner="RG", last=d(9), blocker=vb, recommendation=rec, recommendations=[rec]),
        view("Chifles", 2, owner="RG", last=d(9), recommendation=rec),
        view("Arca Peru", 2, owner="RG", last=d(9), blocker=vb),
        view("Martin Albretch", 1, owner="RG", last=d(13), recommendation=rec),
    ]
    items = [item("Campari", "Add On Premise data", due=TODAY + timedelta(days=2), deal_owner="RG", id="c1"),
             item("Farmater", "New zone for Luis", due=TODAY - timedelta(days=9), deal_owner="RG", id="f1"),
             item("Arca Peru", "Proposed reconnecting", recorded=d(21), deal_owner="RG", kind="proposed", id="a1")]
    return views, items


def test_in_talks_deals_get_considered_and_two_are_shown():
    views, items = rg_oct28()
    views += [view(f"Pilot {n}", 4, owner="RG", developments=1,
                   recommendation=Note("Send draft terms", verified=True)) for n in range(2)]
    s = section("RG", views, items)
    shown = [v.deal for v, _, _ in s.highlights]
    assert {"Pernod Ricard", "Campari"} <= set(shown)                       # time-critical first
    assert sum(1 for v, _, _ in s.highlights if v.rank == 2) == 2           # In Talks preference met
    audit = {r.deal: r for r in s.audit}
    assert audit["Arca Peru"].signals and audit["Chifles"].signals          # both evaluated with evidence
    assert all(r.reason for r in s.audit)                                   # every eligible deal has a reason
    assert not audit["Pilot 1"].selected and audit["Pilot 1"].reason.startswith("outranked")


def test_time_critical_pilots_are_never_displaced_for_in_talks():
    pilots = [view(f"Pilot {n}", 4, owner="RG") for n in range(6)]
    talks = [view("Talks co", 2, owner="RG", recommendation=Note("Send the commercial proposal", verified=True))]
    items = [item(v.deal, "promise", due=TODAY + timedelta(days=2), deal_owner="RG", id=f"p{n}")
             for n, v in enumerate(pilots)]
    s = section("RG", pilots + talks, items)
    assert {v.deal for v, _, _ in s.highlights} == {v.deal for v in pilots}
    assert {r.deal: r for r in s.audit}["Talks co"].reason.startswith("outranked")


def test_in_talks_without_evidence_is_not_forced_in():
    pilot = view("Pilot", 4, owner="RG", recommendation=Note("Send the pilot agreement", verified=True))
    s = section("RG", [view("Quiet talks", 2, owner="RG"), pilot], [])
    reasons = {r.deal: r.reason for r in s.audit}
    assert "In Talks preference" not in reasons.get("Quiet talks", "")


def test_selection_is_stable_for_identical_inputs():
    import random
    views, items = rg_oct28()
    first = section("RG", views, items)
    for seed in range(5):
        v2, i2 = views[:], items[:]
        random.Random(seed).shuffle(v2)
        random.Random(seed + 1).shuffle(i2)
        again = section("RG", v2, i2)
        assert [v.deal for v, _, _ in again.highlights] == [v.deal for v, _, _ in first.highlights]
        assert [(r.deal, r.reason) for r in again.audit] == [(r.deal, r.reason) for r in first.audit]



# ---- round 4: semantic correctness

def test_femsa_completed_zha_adjustment_is_progress_not_a_commitment():
    # Rafael's own email: "Con eso, los 12 clientes ... ya no deberían salir con ZHA". The current profile cites it
    # only under "Validate the ZHA assignment fix" owned by FEMSA, so our part is done.
    quote = "Con eso, los 12 clientes que marcaron como RUTA ZHA = NO ya no deberían salir con ZHA."
    assert item_kind("commitment", None, "bianca", quote, profile_side="customer") == "progress"
    assert item_kind("commitment", None, "bianca", quote, profile_side="none") == "progress"
    assert item_kind("commitment", None, "notes", "Mandamos el deck", profile_side="bianca") == "owed"
    assert item_kind("commitment", None, "notes", "Mandamos el deck", profile_side=None) == "owed"   # no profile to ask
    assert item_kind("commitment", date(2026, 10, 30), "bianca", quote, profile_side="customer") == "owed"  # deadline
    _, text = describe_change("commitment", "bianca", "progress", False, "gmail",
                              "Rafael adjusted the ZHA assignment logic so the 12 clients no longer get ZHA.", "Re: AJUSTES ZHA",
                              date(2026, 10, 26))
    assert text.startswith("Progress made:") and "commitment" not in text.lower()


def test_pernod_title_only_buying_signal_reports_the_fact_not_the_interpretation():
    cat, text = describe_change("buying_signal", None, None, True, "calendar",
                                "A project kick-off meeting is confirmed, suggesting the project is moving forward.",
                                "Kick Off proyecto PRA <> Bianca", date(2026, 10, 26))
    assert cat == "recorded" and text == "Meeting on Oct 26: Kick Off proyecto PRA <> Bianca"
    _, text = describe_change("buying_signal", None, None, False, "gmail",
                              "Legal accepted Bianca's NDA changes and sent it via DocuSign.", "Re: NDA", date(2026, 10, 20))
    assert text.startswith("Buying signal:")                                 # body evidence: shown as a signal
    _, text = describe_change("commitment", "customer", None, False, "gmail", "Tomas will share the sell-out data.",
                              "RE: Próximos Pasos", date(2026, 10, 26))
    assert text.startswith("Customer committed:")
    _, text = describe_change("next_step", "customer", None, False, "gmail", "Bianca proposed a pilot review.",
                              "RE: Próximos Pasos", date(2026, 10, 26))
    assert text.startswith("Next step noted:")


def campari_view(recs):
    blocker = Note("Bianca cannot filter Plan Kiosco stores until Campari shares the list.", verified=True,
                   link="https://b", evidence=frozenset({"I1"}))
    return view("Campari", 4, owner="RG", blocker=blocker, recommendations=recs,
                recommendation=recs[0] if recs else None)


def test_campari_next_move_addresses_the_blocker_and_keeps_the_promise_visible():
    handover = Note("Book the On Premise demo and handover.", verified=True, link="https://r1", evidence=frozenset({"I5", "I18", "I2"}))
    owed_list = Note("Send Campari the list of data they owe and deadlines: the Plan Kiosco list.", verified=True,
                     link="https://r2", evidence=frozenset({"I1", "I15", "I16"}))
    promise = item("Campari", "Add On Premise data to the platform", due=TODAY + timedelta(days=2), deal_owner="RG", id="I2")
    s = section("RG", [campari_view([handover, owed_list])], [promise])
    (_, move, sit), = s.highlights
    assert move.tag == "AI recommendation" and "Plan Kiosco" in move.text and sit.text.startswith("Bianca cannot filter")
    assert any("Add On Premise data" in m.text for m in s.followups)       # the unrelated promise is not lost


def test_no_matching_move_says_clarify_instead_of_an_unrelated_task():
    unrelated = Note("Turn the pilot into a written proposal.", verified=True, evidence=frozenset({"I7"}))
    promise = item("Campari", "Add On Premise data", due=TODAY + timedelta(days=2), deal_owner="RG", id="I2")
    (_, move, _), = section("RG", [campari_view([unrelated])], [promise]).highlights
    assert move.tag == "Clarify next action" and "On Premise" not in move.text


def test_reply_needed_uses_the_extracted_request_without_duplicating_it_as_a_move():
    generic = Unanswered("RE: Próximos Pasos: Pernod Ricard <> Bianca", 1, "l", True)
    assert reply_label(generic) is None
    specific = Unanswered("RE: NDA", 1, "l", True, action="Confirm the NDA terms.", item_id="i")
    assert reply_text(specific) == "Confirm the NDA terms."
    request = item("Pernod", "Confirm the NDA terms.", deal_owner="RG", kind="customer_request")
    s = section("RG", [view("Pernod", 3, owner="RG", unanswered=specific)], [request])
    assert [(row.tag, row.text) for row in s.today] == [("Reply needed", request.text)]
    assert s.today[0].done == "insight:i"
    # B-09 (11/12): the deal is already in Needs you today with its one open thing, so it gets no second,
    # generic "Check where this deal stands" row in Deals to move (until 11/17 it did).
    assert s.highlights == []
    assert [r.reason for r in s.audit] == ["not eligible: already in Needs you today and nothing else is open"]


def test_semantic_fixes_do_not_change_deal_selection():
    views, items = rg_oct28()
    before = [v.deal for v, _, _ in section("RG", views, items).highlights]
    for v in views:                                                         # moves change, selection must not
        v.recommendations = [Note("unrelated", verified=True, evidence=frozenset({"X"}))]
    assert [v.deal for v, _, _ in section("RG", views, items).highlights] == before


def test_backfill_is_never_reported_as_new_or_late():
    for occurred in (datetime(2026, 10, 9, tzinfo=timezone.utc), datetime(2026, 10, 14, 3, tzinfo=timezone.utc)):
        assert classify_event(occurred, STORED_TODAY, CUTOFF, NOW, 7) == "backfill"



# ---- round 5: final verification fixes

def test_buying_signal_written_by_bianca_is_progress_not_customer_intent():  # Coca-Cola USA supplier onboarding
    cat, text = describe_change("buying_signal", None, None, False, "gmail",
                                "Bianca has completed supplier onboarding with Coca-Cola Company.", "Re: Possible Femsa MDM",
                                date(2026, 10, 22), speaker="bianca")
    assert cat == "progress" and text.startswith("Progress made:")
    cat, _ = describe_change("buying_signal", None, None, False, "gmail", "Legal accepted the NDA changes.", "Re: NDA",
                             date(2026, 10, 20), speaker="customer")
    assert cat == "buying_signal"


def test_calendar_change_without_a_link_is_named_not_invented():
    c = ChangeRow("Pernod Ricard", 3, "Meeting on Oct 26: Kick Off proyecto PRA <> Bianca", "Meeting · Oct 26", None)
    html = render([], [], [c], TODAY, 0, "c", False)
    row = html.split("Kick Off proyecto")[1].split("</tr>")[0]
    assert "Meeting · Oct 26" in row and "href" not in row


# ---- Sheet status highlights (Nov 3 request)

class _BadgeParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.spans = []
        self.label = ""
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        assert tag == "span"
        self.spans.append(dict(attrs))

    def handle_data(self, data):
        self.label += data


BADGE_PALETTE = [
    ("Paused", "#ffcfc8", "#b10202"),
    ("Opening", "#bfe1f6", "#0953a8"),
    ("In Talks", "#ffe59f", "#473821"),
    ("Proposal", "#e6cff3", "#5b3286"),
    ("Pilot", "#d4edbb", "#13734b"),
    ("Working Client", "#13734b", "#d4edbb"),
]


def _luminance(hex_color):
    rgb = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


@pytest.mark.parametrize("label,background,foreground", BADGE_PALETTE)
def test_stage_badges_match_sheet_palette_and_have_readable_text(label, background, foreground):
    for raw in (label, f"2. {label}", f"  2.  {label.upper().replace(' ', '   ')}  "):
        parsed = _BadgeParser(_stage_badge(raw))
        assert len(parsed.spans) == 1 and parsed.label == label
        styles = dict(part.split(":", 1) for part in parsed.spans[0]["style"].split(";") if part)
        assert styles["background-color"] == background and styles["color"] == foreground
        light, dark = sorted((_luminance(styles["color"]), _luminance(styles["background-color"])), reverse=True)
        assert (light + 0.05) / (dark + 0.05) >= 4.5


@pytest.mark.parametrize("stage,expected", [(None, "—"), ("  ", "—"), ("9. On Hold", "On Hold"),
                                            ('<img src=x onerror="bad()">', '<img src=x onerror="bad()">')])
def test_missing_and_unknown_stage_badges_are_neutral_and_escape_html(stage, expected):
    parsed = _BadgeParser(_stage_badge(stage))
    assert len(parsed.spans) == 1 and parsed.label == expected
    assert parsed.spans[0]["class"] == "deal-stage deal-stage--unknown"
    assert "background-color:#e5e7eb;color:#344054" in parsed.spans[0]["style"]


def test_dark_mode_rules_preserve_both_badge_colors_without_opting_in_the_whole_email():
    html = render([], [], [], TODAY, 0, "c", False)
    css = html.split("<style>", 1)[1].split("</style>", 1)[0]
    assert "@media (prefers-color-scheme:dark)" in css
    assert '<meta' not in html and '<div class="bianca-brief"' in html
    for label, background, foreground in BADGE_PALETTE:
        suffix = label.lower().replace(" ", "-")
        for selector in (f".bianca-brief .deal-stage--{suffix}",
                         f"[data-ogsc] .bianca-brief .deal-stage--{suffix},[data-ogsb] .bianca-brief .deal-stage--{suffix}"):
            assert selector + "{background-color:" + background + "!important;color:" + foreground + "!important}" in css


def test_stage_badges_sit_below_escaped_company_names():
    paused = item("Cedar & Co", due=TODAY, deal_owner="RG", id="paused")
    opening = item("Harbor Foods", due=TODAY + timedelta(days=2), deal_owner="RG", id="opening")
    customer = item("Willow Retail", due=TODAY, deal_owner="RG", id="customer")
    views = [view("Cedar & Co", 0, owner="RG"), view("Harbor Foods", 1, owner="RG")]
    views += [view(label + " Co", rank, owner="RG") for rank, (label, _, _) in enumerate(BADGE_PALETTE[2:5], start=2)]
    views += [view("Willow Retail", 5, owner="RG")]
    steps = [item(v.deal, "Send the pilot proposal", deal_owner="RG", id=f"stage-{v.rank}", kind="next_step")
             for v in views if v.rank in (2, 3, 4)]
    s = section("RG", views, [paused, opening, customer, *steps])
    urgent = TodayRow("Nico <Urgent>", "4. Pilot", "Due now", "Review the file", "due today", "Nico DL", None)
    html = render([s], [urgent], [], TODAY, 7, "c", False, action_url=lambda ref: f"https://x/done?r={ref}")
    for company, label in (("Cedar &amp; Co", "Paused"), ("Harbor Foods", "Opening"), ("In Talks Co", "In Talks"),
                           ("Proposal Co", "Proposal"), ("Pilot Co", "Pilot"), ("Willow Retail", "Working Client"),
                           ("Nico &lt;Urgent&gt;", "Pilot")):
        cell = re.search(r"<td[^>]*><b>" + re.escape(company) + r"</b><br>(.*?)</td>", html).group(1)
        assert _BadgeParser(cell).label == label
    assert "https://x/done?r=insight:paused" in html and "https://x/done?r=insight:opening" in html
    assert "Notes · Oct 5" in html and ">Source<" in html


# ---- plain Source column, no evidence links, "Mark as complete" buttons (Nov 2 request)

def _brief_with_rows():
    owed = item("Campari", "Add On Premise data", due=TODAY + timedelta(days=2), deal_owner="RG", id="c")
    sit = Note("Waiting on the sell-out file", verified=True, link="https://src/blocker", source="Notes · Oct 20",
               evidence=frozenset({"x"}))
    rec = Note("Book a demo with the new buyer", verified=True, link="https://src/rec", source="Email · Oct 22",
               ref="opp:abc")
    campari = view("Campari", 4, owner="RG", items=[owed], summary=sit)
    arca = view("Arca Peru", 2, owner="RG", recommendation=rec, recommendations=[rec],
                unanswered=Unanswered("Pricing?", 2, "https://mail/t1", True, "Send the price proposal",
                                      source="Email · Oct 26", thread_id="t1"))
    return section("RG", [campari, arca], [owed])


def test_source_column_is_plain_text_and_situation_has_no_evidence_link():
    html = render([_brief_with_rows()], [], [], TODAY, 2, "c", False)
    assert ">Source<" in html and "Notes · Oct 5" in html and "Email · Oct 26" in html
    assert "evidence" not in html and "href" not in html  # no links at all without buttons


def test_done_buttons_link_each_closable_row_and_skip_the_rest():
    s = _brief_with_rows()
    refs = completable([s], [])
    assert "insight:c" in refs and "thread:t1" in refs and refs["insight:c"][0] == "Campari"
    html = render([s], [], [], TODAY, 2, "c", False, action_url=lambda ref: f"https://x/done?r={ref}")
    assert html.count("✓ Done") >= len(refs)
    assert "https://x/done?r=insight:c" in html and "https://x/done?r=thread:t1" in html
    assert primary_move(view("Quiet Co", 2, owner="RG"), TODAY, set()) is None


# ---------------------------------------------------------------- Nov 4 founder feedback: automated mail, waiting list

from app.brief_v2 import Waiting, is_automated, pick_waiting, waiting_on_them, waiting_text  # noqa: E402

NOV4 = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
INTERNAL = {"bianca-ai.com"}


@pytest.mark.parametrize("senders,subject", [
    (["juan@bottler.example"], "Respuesta automática: Bianca"),          # Andina Chile, Nov 4 "Reply needed"
    (["ana@campari.com"], "Automatic reply: [EXTERNAL] Re: Pilot"),  # Campari, Nov 4 "Reply needed"
    (["x@pernod-ricard.com"], "Out of Office Re: Bianca"),
    (["gemini-notes@google.com"], "Notes: “Menús PRA” Oct 29, 2026"),  # Pernod, Nov 4: internal meeting notes
    (["noreplysupplierportal@coca-cola.com"], "Supplier registration"),
    (["mailer-daemon@googlemail.com"], "Delivery Status Notification (Failure)"),
])
def test_auto_replies_and_bots_are_not_people(senders, subject):
    assert is_automated(senders, subject)


@pytest.mark.parametrize("senders,subject", [
    (["juan@bottler.example"], "Fwd: Out of Office: Business review"),   # a person forwarded it
    (["juan@bottler.example"], "Re: Automatic replenishment pilot"),
    (["support@datavendor.zendesk.com"], "Re: VIP data access"),
])
def test_people_are_not_automated(senders, subject):
    assert not is_automated(senders, subject)


def msg(days_ago, frm, to=("juan@bottler.example",), automated=False, name="Juan Pérez"):
    return {"at": NOV4 - timedelta(days=days_ago), "from": [frm], "automated": automated,
            "to": [{"address": a, "name": name if "bottler" in a else ""} for a in to], "cc": [],
            "external_id": f"m-{days_ago}", "content_hash": f"hash-{days_ago}"}


def expect_reply(latest, evidence=None, **overrides):
    evidence = latest if evidence is None else evidence
    latest["reply_expectation"] = {
        "state": "expected",
        "latest_message_id": latest["external_id"],
        "latest_content_hash": latest["content_hash"],
        "evidence_message_id": evidence["external_id"],
        "evidence_content_hash": evidence["content_hash"],
        "evidence_quote": "Could you send the signed agreement?",
        "response": "Send the signed agreement",
        **overrides,
    }
    return latest


def test_waiting_counts_our_unanswered_emails_and_sees_through_an_out_of_office():
    ask = msg(20, "rafael@bianca-ai.com")
    nudge = expect_reply(msg(9, "rafael@bianca-ai.com"), evidence=ask)
    thread = [msg(40, "juan@bottler.example", to=("rafael@bianca-ai.com",)), ask, nudge,
              msg(8.9, "juan@bottler.example", to=("rafael@bianca-ai.com",), automated=True)]
    w = waiting_on_them(thread, INTERNAL, NOV4)
    assert (w["to"], w["days"], w["nudges"], w["replied_before"], w["auto_reply"]) == ("Juan Pérez", 9, 2, True, True)


def test_no_wait_when_they_answered_last_or_latest_email_is_internal_only():
    ask = expect_reply(msg(10, "rafael@bianca-ai.com"))
    assert waiting_on_them([ask, msg(5, "juan@bottler.example")], INTERNAL, NOV4) is None
    internal = expect_reply(msg(10, "rafael@bianca-ai.com", to=("nora@bianca-ai.com",)))
    assert waiting_on_them([internal], INTERNAL, NOV4) is None


@pytest.mark.parametrize("days,eligible", [(6, False), (7, True), (60, True), (61, False)])
def test_waiting_age_is_seven_through_sixty_days(days, eligible):
    waiting = waiting_on_them([expect_reply(msg(days, "rafael@bianca-ai.com"))], INTERNAL, NOV4)
    assert (waiting is not None) is eligible


@pytest.mark.parametrize("overrides", [
    {"state": "closed"},
    {"state": "unclear"},
    {"latest_message_id": "old-outbound"},
    {"latest_content_hash": "old-outbound-body"},
    {"evidence_message_id": "missing-message"},
    {"evidence_content_hash": "old-evidence-body"},
])
def test_waiting_requires_current_expected_reply_with_current_evidence(overrides):
    outbound = expect_reply(msg(10, "rafael@bianca-ai.com"), **overrides)
    assert waiting_on_them([outbound], INTERNAL, NOV4) is None


def test_waiting_omits_outbound_with_no_reply_expectation():
    assert waiting_on_them([msg(10, "rafael@bianca-ai.com")], INTERNAL, NOV4) is None


def wait(deal, days, owner="RG", rank=2, **kw):
    return Waiting(deal, STAGES[rank], "Juan Pérez", kw.get("sent", NOV4.date() - timedelta(days=days)), days,
                   kw.get("nudges", 1),
                   kw.get("replied", False), kw.get("auto", False), "https://mail/t", "Email · Oct 1", f"t-{deal}",
                   owner, rank, kw.get("action"), evidence=kw.get("evidence", frozenset()))


def test_waiting_list_is_per_founder_prospects_first_newest_silence_first():
    ws = [wait("Customer Co", 60, rank=5), wait("Andina Chile", 9), wait("Arca Peru", 50), wait("Nico deal", 7, owner="NC")]
    shown, more = pick_waiting(ws, "RG")
    assert [w.deal for w in shown] == ["Andina Chile", "Arca Peru", "Customer Co"] and more == 0
    assert waiting_text(wait("Arca Peru", 50, nudges=3, auto=True)) == "To Juan Pérez · no reply to our 3 emails, out-of-office received"
    assert waiting_text(wait("Farmater", 7, nudges=4, replied=True)) == "To Juan Pérez · 4 emails since their last reply"
    # B-11: from the fifth unanswered email the row suggests Paused - on the deal's weekly day only (decision 11/17).
    assert waiting_text(replace(wait("Farmater", 7, nudges=8, replied=True), nudge=True)) == \
        "To Juan Pérez · 8 emails with no reply - consider moving to Paused"
    assert waiting_text(wait("Farmater", 9, nudges=8, replied=True)) == "To Juan Pérez · 8 emails since their last reply"


@pytest.mark.parametrize("has_evidence", [True, False])
def test_waiting_proposal_leaves_its_highlight_slot_for_another_deal(has_evidence):
    sent = TODAY - timedelta(days=9)
    proposal = item("Andina Chile", "Confirm the pilot approval date", recorded=sent, deal_owner="RG",
                    id="proposal", kind="proposed")
    other_deals = [view(f"Prospect {n}", 3, owner="RG") for n in range(6)]
    views = [view(proposal.deal, 4, owner="RG", last=sent), *other_deals]
    actual_moves = [item(v.deal, "Send the pilot agreement", due=TODAY + timedelta(days=4), deal_owner="RG",
                         id=f"agreement-{n}") for n, v in enumerate(other_deals)]
    action = "Customer to confirm the pilot approval date" if has_evidence else proposal.text
    evidence = frozenset({proposal.id}) if has_evidence else frozenset()
    waiting = wait(proposal.deal, 9, rank=4, sent=sent, action=action, evidence=evidence)
    proposal.link = waiting.link
    brief = build_section("RG", "Rafael", "Rafael", {v.deal: v for v in views}, [proposal, *actual_moves], [], TODAY, DISPLAY,
                          waiting=[waiting])

    assert brief.waiting == [waiting]
    assert {v.deal for v, _, _ in brief.highlights} == {v.deal for v in other_deals}
    assert not brief.followups
    audit = {record.deal: record for record in brief.audit}
    assert not audit[proposal.deal].selected and not audit[proposal.deal].signals


def test_deal_with_waiting_proposal_can_show_a_separate_commitment_on_the_same_thread():
    sent = TODAY - timedelta(days=9)
    waiting = wait("Andina Chile", 9, sent=sent, action="Confirm the pilot approval date",
                   evidence=frozenset({"proposal"}))
    proposal = item(waiting.deal, waiting.action, recorded=sent, deal_owner="RG", id="proposal", kind="proposed")
    promise = item(waiting.deal, "Send the revised pricing sheet", due=TODAY + timedelta(days=4), recorded=sent,
                   deal_owner="RG", id="pricing")
    proposal.link = promise.link = waiting.link
    v = view(waiting.deal, 2, owner="RG", last=sent)

    brief = build_section("RG", "Rafael", "Rafael", {v.deal: v}, [proposal, promise], [], TODAY, DISPLAY,
                          waiting=[waiting])

    assert brief.waiting == [waiting]
    assert [(deal.deal, move.tag, move.item_id) for deal, move, _ in brief.highlights] == [
        (waiting.deal, "We owe", promise.id)
    ]
    assert "next milestone: our proposal awaiting reply" not in brief.audit[0].signals


def test_capped_wait_prevents_a_duplicate_followup_or_highlight():
    sent = TODAY - timedelta(days=9)
    proposal = item("Andina Chile", "Confirm the pilot approval date", recorded=sent, deal_owner="RG",
                    id="proposal", kind="proposed")
    waiting = wait(proposal.deal, 9, owner="NC", sent=sent, action=proposal.text, evidence=frozenset({proposal.id}))
    recommendation = Note("Check the pilot approval date again", verified=True, evidence=waiting.evidence)
    v = view(proposal.deal, 2, owner="RG", last=sent, recommendation=recommendation)

    brief = build_section("RG", "Rafael", "Rafael", {v.deal: v}, [proposal], [], TODAY, DISPLAY,
                          waiting_candidates=[waiting])

    assert not brief.waiting and not brief.highlights and not brief.followups


def test_same_wording_can_refer_to_two_actions_with_separate_evidence():
    action = "Send the signed agreement"
    recommendation = Note(action, verified=True, evidence=frozenset({"bianca-copy"}), ref="signed-copy")
    v = view("Andina Chile", 2, owner="RG", recommendation=recommendation, recommendations=[recommendation])
    waiting = wait(v.deal, 9, action=action, evidence=frozenset({"customer-copy"}))

    brief = build_section("RG", "Rafael", "Rafael", {v.deal: v}, [], [], TODAY, DISPLAY, waiting=[waiting])

    assert brief.waiting == [waiting]
    assert [move.done for _, move, _ in brief.highlights] == ["rec:signed-copy"]


def test_waiting_list_renders_with_a_done_button():
    s = section("RG", [], [])
    s.waiting = [wait("Andina Chile", 9, auto=True, action="We asked for the pilot approval date.")]
    html = render([s], [], [], TODAY, 1, "c", False, action_url=lambda ref: f"https://x/done?r={ref}")
    assert "Waiting on their reply" in html and "out-of-office received" in html and "r=thread:t-Andina Chile" in html
    assert "We asked for the pilot approval date." in html
    assert "thread:t-Andina Chile" in completable([s], [])


# ---- finding 15 (11/09 evals): "Delta: Customer replied" was a Zendesk update from Delta's data vendor

from app.brief_v2 import helpdesk_host, reply_origin  # noqa: E402


@pytest.mark.parametrize("senders,subject", [
    (["support@datavendor.zendesk.com"], "[VIP Help Center] Request #48213: Delta store file"),
    (["agent@vendor.com"], "Re: [Acme Help Center] Request #48213 has been updated"),
    (["helpdesk@vendor.com"], "Ticket #9917 updated: data refresh"),
    (["soporte@proveedor.com.ar"], "[Mesa de Ayuda] Solicitud N° 4410"),
])
def test_help_desk_ticket_notices_are_not_people(senders, subject):
    assert is_automated(senders, subject)


@pytest.mark.parametrize("subject", ["Re: Request for pricing", "Pilot support plan", "Business case 2 for the pilot"])
def test_ordinary_subjects_are_not_ticket_notices(subject):
    assert not is_automated(["juan@bottler.example"], subject)


@pytest.mark.parametrize("senders,subject", [
    (["compras@molino.example"], "Solicitud N° 4521 - alta de proveedor Bianca"),      # a buyer's procurement request
    (["rafael@bianca-ai.com"], "Re: Purchase request #7731 - Bianca pilot"),           # our own reply in that thread
    (["ana@delta.com"], "Fwd: ticket #88 from our IT team, can you look?"),
    ([], "Request #123"),
])
def test_a_ticket_number_alone_does_not_make_a_persons_email_a_system_notice(senders, subject):
    """Review 11/17: the bare-number rule dropped real customer threads from Reply needed and Waiting."""
    assert not is_automated(senders, subject)


@pytest.mark.parametrize("senders,subject", [
    (["support@datavendor.com"], "Request #48213 updated"),
    (["tickets+4410@proveedor.com.ar"], "Solicitud n° 4410 actualizada"),
    (["agent@acme.zendesk.com"], "Ticket #17 solved"),
    (["juan@bottler.example"], "Re: [Andina Service Desk] acceso al portal"),
])
def test_a_ticket_number_from_a_support_mailbox_or_a_desk_label_is_a_system_notice(senders, subject):
    assert is_automated(senders, subject)


def test_customer_replied_is_only_said_for_the_customers_own_senders():
    own = {"delta.com"}
    assert reply_origin(["ana@delta.com"], own, set()) is None
    assert reply_origin(["ana@gmail.com"], own, {"ana@gmail.com"}) is None           # a known contact on free mail
    assert reply_origin(["ana@newdeal.com"], None, set()) is None                    # nothing learned yet: no claim
    assert reply_origin(["agent@datavendor.com"], own, set()) == "datavendor.com"            # the data vendor copied in
    assert reply_origin(["support@datavendor.zendesk.com"], None, set()) == "datavendor.zendesk.com"
    assert helpdesk_host("support@datavendor.zendesk.com") and not helpdesk_host("ana@delta.com")


# ---- B-10 / B-11 (11/12 founder session): time-based nudges, weekly at most, and Paused after five emails

from app.brief_v2 import Cadence, elapsed, nudge_text  # noqa: E402


def test_nudge_is_due_once_per_seven_days_on_the_first_brief_after_each_mark():
    sent = date(2026, 11, 2)                                     # a Monday
    weekly = Cadence(7, 5, frozenset())
    assert not weekly.due(sent, sent + timedelta(days=6))        # under a week: no nudge
    assert weekly.due(sent, sent + timedelta(days=7))
    told = Cadence(7, 5, frozenset({sent + timedelta(days=7)}))  # a brief went out on the mark day
    assert not told.due(sent, sent + timedelta(days=8)) and not told.due(sent, sent + timedelta(days=13))
    assert told.due(sent, sent + timedelta(days=14))             # the next week's mark
    # A mark on a Saturday is shown on Monday's brief, once.
    friday = date(2026, 10, 31) - timedelta(days=7)
    assert Cadence(7, 5, frozenset()).due(friday + timedelta(days=1), date(2026, 11, 2))
    assert not Cadence(7, 5, frozenset({date(2026, 11, 2)})).due(friday + timedelta(days=1), date(2026, 11, 3))


def test_elapsed_time_reads_in_days_then_whole_weeks():
    assert [elapsed(n) for n in (1, 9, 13, 14, 20, 36)] == ["1 day", "9 days", "13 days", "2 weeks", "2 weeks", "5 weeks"]
    assert nudge_text(36) == "5 weeks since your last email - follow up this week"


def test_waiting_row_carries_the_weekly_nudge_and_suggests_paused_after_five_emails():
    assert waiting_text(Waiting("Andina", "2. In Talks", "Juan", TODAY - timedelta(days=21), 21, 2, False, False, None,
                                nudge=True)) == \
        "To Juan · no reply to our 2 emails, 3 weeks since your last email - follow up this week"
    quiet_day = Waiting("Andina", "2. In Talks", "Juan", TODAY - timedelta(days=22), 22, 2, False, False, None)
    assert waiting_text(quiet_day) == "To Juan · no reply to our 2 emails"
    fifth = Waiting("Andina", "2. In Talks", "Juan", TODAY - timedelta(days=21), 21, 5, True, False, None, nudge=True)
    assert waiting_text(fifth) == "To Juan · 5 emails with no reply - consider moving to Paused"
    assert waiting_text(Waiting("Andina", "2. In Talks", "Juan", TODAY, 21, 3, True, False, None, pause_after=3,
                                nudge=True)) == "To Juan · 3 emails with no reply - consider moving to Paused"
    # Between two weekly days the row only states the silence: the suggestion shows at most once per 7 days.
    assert waiting_text(replace(fifth, nudge=False)) == "To Juan · 5 emails since their last reply"


def test_vague_follow_up_is_replaced_by_one_time_based_nudge_per_deal():
    vague = [item("Andina", "Keep following up with the buyer", id="a", kind="next_step", deal_owner="RG"),
             item("Andina", "Check in with Juan on the store data", id="b", kind="next_step", deal_owner="RG")]
    v = view("Andina", 2, owner="RG", last_outbound=TODAY - timedelta(days=36), unanswered_emails=2)
    s = build_section("RG", "RG", "Rafael", {"Andina": v}, vague, [], TODAY, DISPLAY)
    assert s.highlights == []
    [move] = s.followups                                        # one row for the deal, not one per vague item
    assert move.text == "Andina: 5 weeks since your last email - follow up this week."
    assert move.when == "your last email Sep 22" and move.done == "insight:a"
    assert "Keep following up" not in render([s], [], [], TODAY, 1, "c", False)

    told = Cadence(7, 5, frozenset({TODAY - timedelta(days=1)}))   # yesterday's brief already carried this week's nudge
    quiet = build_section("RG", "RG", "Rafael", {"Andina": v}, vague, [], TODAY, DISPLAY, cadence=told)
    assert quiet.followups == [] and quiet.highlights == []        # and no generic "Confirm status" row instead

    v.unanswered_emails = 5                                        # on the weekly day, Paused replaces the nudge
    paused = build_section("RG", "RG", "Rafael", {"Andina": v}, vague, [], TODAY, DISPLAY)
    assert [m.text for m in paused.followups] == ["Andina: 5 emails with no reply - consider moving to Paused."]
    again = build_section("RG", "RG", "Rafael", {"Andina": v}, vague, [], TODAY, DISPLAY, cadence=told)
    assert again.followups == []                                   # already shown this week: not repeated daily

    v.unanswered_emails, v.last_reply = 0, TODAY - timedelta(days=3)     # they wrote last: nothing to nudge
    assert build_section("RG", "RG", "Rafael", {"Andina": v}, vague, [], TODAY, DISPLAY).followups == []


def test_proposal_reminder_says_how_long_ago_and_keeps_what_was_proposed():
    proposal = item("Arca Peru", "Bianca proposed reconnecting with Renzo", recorded=TODAY - timedelta(days=9),
                    deal_owner="RG", id="proposal", kind="proposed")
    s = section("RG", [view("Arca Peru", 2, owner="RG", last=proposal.recorded)], [proposal])
    assert [m.text for m in s.followups] == [
        "Arca Peru: 9 days since we proposed this - follow up this week: Bianca proposed reconnecting with Renzo."]


# ---- B-02 (11/12): what is with the customer never fills a Deals-to-move row

def test_waiting_statement_or_no_reply_blocker_is_never_a_deal_to_move():
    wait_step = item("Campari", "Wait for Franco's reply on the proposal", id="w", kind="next_step", deal_owner="RG")
    blocker = Note("No reply since Oct 21", verified=True, evidence=frozenset({"w"}), source="Email · Oct 21")
    stuck = view("Campari", 4, owner="RG", blocker=blocker, last_outbound=TODAY - timedelta(days=7))
    real = item("Andina", "Send the revised pricing sheet", id="p", kind="next_step", deal_owner="RG")
    no_reply = Note("Juan has not replied to the pilot proposal", verified=True, source="Email · Oct 20")
    andina = view("Andina", 2, owner="RG", blocker=no_reply, last_outbound=TODAY - timedelta(days=3))
    s = build_section("RG", "RG", "Rafael", {"Campari": stuck, "Andina": andina}, [wait_step, real], [], TODAY, DISPLAY)
    # Campari has nothing for Bianca to do: no row, only the time-based reminder. Andina keeps its real move,
    # and its "has not replied" blocker is not shown as the situation or turned into "Clarify next action".
    assert [(v.deal, m.text, sit) for v, m, sit in s.highlights] == [("Andina", "Send the revised pricing sheet", None)]
    assert [m.text for m in s.followups] == [
        "Campari: 7 days since your last email - follow up this week (re: the proposal)."]
    page = render([s], [], [], TODAY, 2, "c", False)
    assert "No reply since" not in page and "Wait for Franco" not in page and "has not replied" not in page


# ---- finding 14 (11/09 evals): Campari replied Tue; Wed still said "no recorded action addresses this blocker"

def test_blocker_older_than_the_customers_latest_reply_is_not_presented_as_untouched():
    blocker = Note("Franco must confirm the On Premise data owner", verified=True, source="Email · Oct 21",
                   on=date(2026, 10, 21))
    stale = view("Campari", 4, owner="RG", blocker=blocker, last_reply=date(2026, 10, 27))
    move = primary_move(stale, TODAY, set())
    assert (move.tag, move.text) == ("Clarify next action", "The customer replied on Oct 27, after this blocker was "
                                     "recorded - read the reply and check whether it still stands")
    quiet = view("Campari", 4, owner="RG", blocker=blocker, last_reply=date(2026, 10, 20))
    assert primary_move(quiet, TODAY, set()).text == "No recorded action or suggestion addresses this blocker yet"


# ---- finding 19 (11/09 evals): "10 without a reliable event date" did not say what those records were

def test_undated_developments_are_explained_and_their_deals_named():
    from app.brief_v2 import undated_note
    assert undated_note(10, ["Andina", "Campari", "Farmater", "Pernod"]) == (
        "Also not shown as new: 10 item(s) from meeting notes whose heading has no date (Andina, Campari, Farmater "
        "+1 more). Add the meeting date to the heading in the notes doc to have them listed.")

"""POST /brief/build: assemble today's brief from the commercial memory. n8n sends the returned email."""

import hashlib
import json
import logging
from itertools import chain
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import anthropic
from fastapi import APIRouter, Header, HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from app import actions, brief, brief_review, brief_sheet_steps, brief_v2, db, extractor, resolution, timeline
from app.brief_delivery import DeliveryGate, VerificationPending, create_gate
from app.brief_review import ActionSource
from app.brief_text import prepare_table_text
from app.config import settings
from app.gmail import domain
from app.ingest import _workspace_id, require_token
from app.pipeline import is_excluded_sales_status, is_paused, is_pilot, normalize_name
from app.pipeline_freshness import check_fresh_pipeline, require_fresh_pipeline
from app.process import _claude

log = logging.getLogger("bianca_cro.brief")


def _dumps(obj) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)
router = APIRouter(prefix="/brief")

FOUNDER_ORDER = ["RG", "NC", "MG"]  # sales-owner sections in this order; NDL gets the small shared table
# Two founders are named Nicolás, so the brief uses these names, not first names.
DISPLAY = {"RG": ("Ramiro", "Ramiro Godfrid"), "NC": ("Nico", "Nico Casaux"), "NDL": ("Nico DL", "Nico de León"),
           "MG": ("Matias", "Matias Grinberg")}


def _optional(conn, what: str, read, default):
    """Run a read the brief can do without. If it fails, log why and build the brief without it.

    The read runs in a savepoint, so a failed statement does not poison the queries that follow it.
    """
    try:
        with conn.transaction():
            return read()
    except Exception:
        log.exception("brief built without %s", what)
        return default


def _safely(what: str, compute, default=None):
    """An extra the brief can do without, computed from data already read: on failure log why and leave it out."""
    try:
        return compute()
    except Exception:
        log.exception("brief built without %s", what)
        return default


def _sales_deals(conn, workspace_id) -> tuple[dict[str, dict], dict[str, str]]:
    """(eligible deals by company id, excluded clients as company id -> name). Paused and working clients stay out."""
    active = {}
    excluded_clients = {}
    for deal in conn.execute(
            "select o.id, o.company_id, c.name, o.stage, o.stage_rank, o.owner_code, o.removed_at, o.next_step"
            " from opportunities o"
            " join companies c on c.id = o.company_id where o.workspace_id = %s order by o.id",
            (workspace_id,)):
        company_id = str(deal["company_id"])
        if is_excluded_sales_status(deal["stage"]):
            excluded_clients[company_id] = deal["name"]
        elif deal["removed_at"] is None:
            active[company_id] = deal
    return active, excluded_clients


def _excluded_client_record(record: dict, excluded_clients: dict[str, str]) -> bool:
    # A rules link can identify the company even when the primary link is absent or disputed.
    return str(record["company_id"]) in excluded_clients or str(record.get("rules_company_id")) in excluded_clients


def _company_addresses(conn, workspace_id, names: dict[str, str]) -> tuple[dict[str, set[str]], dict[str, str], dict[str, str]]:
    """What entity resolution has learned: (company -> its own domains, domain -> company, contact email -> company).

    A company's own domains are those carrying its name plus the one with the most linked records. A second domain
    seen on its threads may be a vendor or partner copied in, so it is not assumed to be the customer.
    """
    rows = conn.execute("select domain, company_id, evidence_count, origin from company_domains"
                        " where workspace_id = %s", (workspace_id,)).fetchall()
    by_company: dict[str, list[dict]] = {}
    for row in rows:
        if not brief_v2.helpdesk_host(row["domain"]):
            by_company.setdefault(str(row["company_id"]), []).append(row)
    own: dict[str, set[str]] = {}
    for company_id, found in by_company.items():
        most = max(r["evidence_count"] or 0 for r in found)
        own[company_id] = {r["domain"].lower() for r in found
                           if (r["evidence_count"] or 0) == most or r.get("origin") == "manual"
                           or resolution._name_in_domain(names.get(company_id, ""), r["domain"].lower())}
    domain_company = {r["domain"].lower(): str(r["company_id"]) for r in rows if not brief_v2.helpdesk_host(r["domain"])}
    contacts = {r["email"].lower(): str(r["company_id"]) for r in conn.execute(
        "select email, company_id from contacts where workspace_id = %s and company_id is not null", (workspace_id,))}
    return own, domain_company, contacts


def _insight_rows(conn, workspace_id) -> list[dict]:
    return conn.execute(
        "select i.id, i.opportunity_id, i.type, i.text, i.quote, i.owner_side, i.owner_name, i.due_date, i.status,"
        " i.source, i.unit_id, i.occurred_at, i.created_at, i.company_id, i.source_record_ids, m.meta,"
        " i.action_scope, i.origin_record_id, i.origin_occurred_at, i.last_extracted_at, i.updated_at"
        " from insights i left join source_records m"
        " on m.id = coalesce(i.origin_record_id, i.source_record_ids[1]) where i.workspace_id = %s"
        " order by i.occurred_at desc nulls last, i.id",
        (workspace_id,),
    ).fetchall()


def _scoped_rows(rows: list[dict], deals: dict[str, dict]) -> list[dict]:
    """Sales items, plus not-yet-scoped ones; only delivery and out-of-scope work is hidden.

    Pilots are stricter (founders, 11/12: "only truly sales-related items; a missed feature request is fine"):
    on a Pilot deal a not-yet-scoped item is hidden too, because most of what a pilot generates is product work.
    """
    strict = settings.brief_pilot_strict_scope
    return [r for r in rows if r["action_scope"] in extractor.SALES_SCOPES
            and (deal := deals.get(str(r["company_id"]))) is not None
            and str(deal["id"]) == str(r["opportunity_id"])
            and not (strict and r["action_scope"] is None and is_pilot(deal["stage"]))]


def _email_asks(rows: list[dict]) -> dict[tuple[str, str, str], list[dict]]:
    asks: dict[tuple[str, str, str], list[dict]] = {}
    for r in rows:
        reply_evidence = r["type"] == "next_step" or (r["type"] == "commitment" and r["owner_side"] == "customer")
        if (r["source"] == "gmail" and r["origin_record_id"] and r["status"] == "open"
                and reply_evidence and r["owner_side"] in ("bianca", "customer")):
            key = (str(r["origin_record_id"]), str(r["company_id"]), r["owner_side"])
            asks.setdefault(key, []).append(r)
    return asks


def _message_asks(asks: dict[tuple[str, str, str], list[dict]], message: dict, side: str) -> list[dict]:
    key = str(message["id"]), str(message["company_id"]), side
    # The subject can be inherited from an earlier email. The actual ask must be in the message body.
    return [r for r in asks.get(key, []) if extractor.quote_in_record(r["quote"], message, body_only=True)]


def _waiting_action(asks: dict[tuple[str, str, str], list[dict]], wait: dict) -> tuple[str | None, frozenset[str]]:
    expectation = wait["last"]["reply_expectation"]
    quote = " ".join((expectation.get("evidence_quote") or "").casefold().split())
    if not quote:
        # Older expectations may only identify the message. Keep the existing latest-message ask.
        customer_asks = [ask for ask in _message_asks(asks, wait["last"]["row"], "customer")
                         if ask["type"] == "next_step"][:1]
        matched = customer_asks
    else:
        evidence = wait["evidence"]["row"]

        def matches(ask: dict) -> bool:
            extracted = " ".join(ask["quote"].casefold().split())
            return bool(extracted) and (extracted in quote or quote in extracted)

        customer_asks = [ask for ask in _message_asks(asks, evidence, "customer") if matches(ask)]
        matched = customer_asks
        if wait["evidence_outbound"]:
            # Older extractions can record our outbound ask as a Bianca-side proposal.
            matched = matched + [ask for ask in _message_asks(asks, evidence, "bianca") if matches(ask)]
    action = customer_asks[0]["text"] if customer_asks else expectation.get("response")
    return action, frozenset(str(ask["id"]) for ask in matched)


def _profile_sales_entry(entry: dict, profile: dict, sales_by_id: dict[str, dict], deal: dict) -> bool:
    """Every cited insight is a current sales (or not-yet-scoped) item. Profiles from before scopes still count."""
    refs = profile["profile"].get("refs") or {}
    evidence = [sales_by_id.get(str(refs.get(ref))) for ref in entry.get("evidence") or []]
    return bool(evidence) and all(r and str(r["opportunity_id"]) == str(deal["id"])
                                  and (r.get("updated_at") or r["created_at"]) <= profile["generated_at"]
                                  and (r["type"] not in ("commitment", "next_step") or r["status"] == "open")
                                  for r in evidence)


def _status_source_valid(insight: dict, records: dict[str, dict], deal: dict, now: datetime) -> bool:
    record = records.get(str(insight.get("origin_record_id")))
    return bool(
        record
        and insight["action_scope"] == "deal_progression"
        and insight["status"] == "open"
        and str(insight["opportunity_id"]) == str(deal["id"])
        and str(insight["company_id"]) == str(record["company_id"]) == str(deal["company_id"])
        and insight["source"] == record["source"]
        and record["source"] in ("gmail", "notes")
        and not (record.get("meta") or {}).get("date_inferred")
        and record["occurred_at"] is not None
        and record["occurred_at"] <= now
        and insight["origin_occurred_at"] == record["occurred_at"]
        and extractor.quote_in_record(insight["quote"], record, body_only=True)
    )


# Words too common in company names to tie a guest's email domain to one deal on their own.
_GENERIC_NAME_WORDS = frozenset("grupo group foods food wines wine brands brand company companies club coca cola "
                                "distribuidora distri bebidas drinks snacks snack global international holding "
                                "holdings corp corporation limited industrias mexico argentina peru chile usa".split())


def _deal_for_guests(guests: list[dict], deals: dict[str, dict], excluded_clients: dict[str, str],
                     domain_company: dict[str, str], contact_company: dict[str, str]) -> tuple[str | None, str | None]:
    """(company id, the domain that decided it) for a meeting no other rule linked, from who is invited.

    First what entity resolution already learned (a guest's address or domain tied to one company). Failing that,
    a guest domain that carries exactly one pipeline company's distinctive name (freestylesnacking.com -> Freestyle
    Snacks). Two different companies on one invite, or a free-mail guest we do not know, decide nothing.
    """
    found: dict[str, str] = {}
    for guest in guests:
        address = guest["address"]
        host = domain(address)
        company = contact_company.get(address) or (None if host in resolution.FREEMAIL else domain_company.get(host))
        if company:
            found.setdefault(company, host)
    if not found:
        for guest in guests:
            host = domain(guest["address"])
            if host in resolution.FREEMAIL or brief_v2.helpdesk_host(host):
                continue
            label = host.split(".")[0].replace("-", "")
            names = {**excluded_clients, **{company_id: d["name"] for company_id, d in deals.items()}}
            for company_id, name in names.items():
                words = [w.replace("-", "") for w in normalize_name(name).split()]
                if any(len(w) >= 5 and w not in _GENERIC_NAME_WORDS and w in label for w in words):
                    found.setdefault(company_id, host)
    if len(found) != 1:
        return None, None
    return next(iter(found.items()))


def _upcoming_meetings(conn, workspace_id, today, tz, deals, excluded_clients, email_to_code, sales, *,
                       internal: set[str] = frozenset(), domain_company: dict[str, str] | None = None,
                       contact_company: dict[str, str] | None = None) -> list[brief.Meeting]:
    # Preserve prep only when a qualifying action is supported by this particular meeting.
    prep: dict[str, str] = {}
    for r in sales:
        if (r["source"] == "calendar" and r["status"] == "open" and r["owner_side"] == "bianca"
                and r["type"] in ("commitment", "next_step")):
            prep.setdefault(str(r["origin_record_id"]), r["text"])
    start = datetime.combine(today, time.min, tz)
    ours = set(internal) | {d.lower() for d in settings.project_team_domains}
    meetings = []
    for m in conn.execute(
            "select id, subject, occurred_at, participants, company_id, rules_company_id from source_records"
            " where workspace_id = %s and source = 'calendar' and occurred_at >= %s and occurred_at < %s"
            " and coalesce(meta->>'status', 'confirmed') <> 'cancelled' and (classification->>'is_commercial')::bool"
            " order by occurred_at", (workspace_id, start, start + timedelta(days=2))):
        if _excluded_client_record(m, excluded_clients):
            continue
        attendees = [a for a in (m["participants"] or {}).get("attendees") or [] if a.get("address")]
        guests = [{"address": a["address"].lower(), "name": (a.get("name") or "").strip(), "response": a.get("response")}
                  for a in attendees if "@" in a["address"] and domain(a["address"].lower()) not in ours
                  and domain(a["address"].lower()) not in resolution.IGNORED_DOMAINS]
        # The classifier's link first, then the people-based link, then the guests' own domains.
        deal = deals.get(str(m["company_id"])) or deals.get(str(m.get("rules_company_id")))
        matched_by = None
        if deal is None and not m["company_id"] and internal:
            try:
                company_id, matched_by = _deal_for_guests(guests, deals, excluded_clients, domain_company or {},
                                                          contact_company or {})
            except Exception:           # the meeting is still listed, just not tied to a deal
                log.exception("guest matching skipped for meeting %s", m["id"])
                company_id, matched_by = None, None
            if company_id in excluded_clients:
                continue            # an excluded client's meeting stays out, like the rest of its activity
            deal = deals.get(company_id)
        codes = sorted({email_to_code[a["address"]] for a in attendees if a.get("address") in email_to_code})
        meetings.append(brief.Meeting(m["occurred_at"].astimezone(tz), m["subject"] or "(no title)",
                                      deal["name"] if deal else None, deal["stage"] if deal else None, codes,
                                      context=prep.get(str(m["id"]), ""), guests=guests, matched_by=matched_by))
    return meetings


def _apply_sheet_dates(deals: dict[str, dict], views: dict[str, brief_v2.DealView], items: list[brief_v2.Item],
                       insight_rows: list[dict], closed: dict, today) -> list[brief_v2.Item]:
    """Read "(complete by <date>)" notes from each deal's Sheet Next step and return the items still to show.

    Every dated bullet of a deal that is not Paused becomes a SheetDue on its view. When the same step also exists
    as an open extracted item, the Sheet date wins: before the date the item is held back (the founder said when to
    look at it), and from the date on the Sheet row stands in for it, so one step is never listed twice. A bullet
    whose matching item was already closed, or that a founder marked Done, is not raised again.
    """
    for d in deals.values():
        views[d["name"]].sheet_next = brief_sheet_steps.first_bullet(d.get("next_step"))
    if not settings.brief_sheet_dates:
        return items
    overdue_days, hold = settings.brief_sheet_step_overdue_days, settings.brief_sheet_hold_matching
    # An item that is due (or due tomorrow) or overdue by its own date is never held for a later Sheet date: the
    # promise the customer heard stands until someone closes it.
    due_now = {i.id for i in items if i.due is not None and (i.due - today).days <= 1}
    actions_by_deal: dict[str, list[dict]] = {}
    for r in insight_rows:
        if r["type"] in ("commitment", "next_step"):
            actions_by_deal.setdefault(str(r["opportunity_id"]), []).append(r)
    open_ids = {i.id for i in items}
    taken: set[str] = set()
    for d in deals.values():
        view = views[d["name"]]
        if is_paused(d["stage"]):
            continue
        try:
            taken |= _deal_sheet_dates(d, view, actions_by_deal.get(str(d["id"]), []), open_ids, due_now, closed,
                                       today, overdue_days, hold)
        except Exception:               # one unreadable cell must not stop the brief or the other deals' dates
            log.exception("sheet dates skipped for opportunity %s", d["id"])
            view.sheet_steps, view.held = [], 0
    return [i for i in items if i.id not in taken]


def _deal_sheet_dates(d: dict, view: brief_v2.DealView, deal_actions: list[dict], open_ids: set[str],
                      due_now: set[str], closed: dict, today, overdue_days: int, hold: bool) -> set[str]:
    """One deal's dated Sheet bullets onto its view; returns the ids of the items they hold back or stand in for."""
    kept_keys, deal_taken = [], set()
    for step in brief_sheet_steps.parse_cell(d.get("next_step"), today):
        ref = _recommendation_ref(d["id"], f"sheet step: {step.key} {step.due.isoformat()}")
        if closed.get(("rec", ref), ("",))[0] == "done":
            continue
        same = [r for r in deal_actions
                if brief_sheet_steps.same_step(step.key, brief_sheet_steps.match_key(r["text"]))]
        matched = [str(r["id"]) for r in same if str(r["id"]) in open_ids]
        if same and not matched and any(r["status"] in ("done", "dismissed", "possibly_done") for r in same):
            continue                # the step itself was closed; the Sheet text is just not updated yet
        late = (today - step.due).days
        current = late <= overdue_days
        if current and late >= 0:   # due now: the Sheet row replaces the item
            deal_taken.update(matched)
            kept_keys.append(step.key)
        elif current and hold:      # not yet due: hold the item until then, unless its own date has come
            held = [i for i in matched if i not in due_now]
            deal_taken.update(held)
            view.held += len(held)
            if len(held) == len(matched):
                kept_keys.append(step.key)
        view.sheet_steps.append(brief_v2.SheetDue(step.text, step.due, ref,
                                                  matched[0] if matched and 0 <= late and current else None))
    if kept_keys:
        def repeats(note: brief_v2.Note) -> bool:
            return bool(note.evidence and note.evidence <= deal_taken) or any(
                brief_sheet_steps.same_step(key, brief_sheet_steps.match_key(note.text)) for key in kept_keys)
        view.recommendations = [n for n in view.recommendations if not repeats(n)]
        if view.recommendation and repeats(view.recommendation):
            view.recommendation = next(iter(view.recommendations), None)
        if view.unanswered and view.unanswered.item_id in deal_taken:
            view.unanswered = None
    return deal_taken


class BuildSyncReceipts(BaseModel):
    sync_run_ids: list[UUID] = Field(default_factory=list)


@router.post("/build")
def build_brief(dry_run: bool = False, version: str = "v1", x_ingest_token: str | None = Header(default=None),
                verification: Literal["off", "shadow", "required"] = "off",
                build_id: UUID | None = None, receipts: BuildSyncReceipts | None = None,
                pipeline_sync_run_id: UUID | None = None) -> dict:
    require_token(x_ingest_token)
    if pipeline_sync_run_id is not None:
        require_fresh_pipeline(pipeline_sync_run_id)
    if settings.brief_verification_required and not dry_run and verification != "required":
        raise HTTPException(status_code=409, detail="This brief requires action verification before sending.")
    if verification == "shadow" and not dry_run:
        raise HTTPException(status_code=422, detail="Shadow verification requires dry_run=true.")
    builder = build_brief_v2 if version == "v2" else build_brief_v1
    pipeline_args = {"pipeline_sync_run_id": pipeline_sync_run_id} if pipeline_sync_run_id is not None else {}
    if verification == "off":
        return builder(dry_run, **pipeline_args)
    try:
        gate = create_gate(receipts.sync_run_ids if receipts else [], build_id,
                           "v2" if version == "v2" else "v1", dry_run)
        return builder(dry_run, gate=gate, **pipeline_args)
    except VerificationPending as pending:
        return pending.response


def _finish(workspace_id, for_date, payload: dict, recipients: list[str], response: dict,
            dry_run: bool, gate: DeliveryGate | None, pipeline_sync_run_id: UUID | None = None) -> dict:
    brief_id = UUID(response.setdefault("brief_id", str(uuid4())))
    if gate is not None:
        response.update(gate.ready_fields())
    if dry_run:
        if gate is not None:
            gate.finalize(None, response)
        if pipeline_sync_run_id is not None:
            require_fresh_pipeline(pipeline_sync_run_id)
        return response
    with db.connect() as conn:
        if pipeline_sync_run_id is not None:
            check_fresh_pipeline(conn, workspace_id, pipeline_sync_run_id)
        if gate is not None:
            gate.finalize(conn, response)
        conn.execute("insert into briefs (id, workspace_id, for_date, subject, html, payload, recipients, full_html, full_payload)"
                     " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (brief_id, workspace_id, for_date, response["subject"], response["html"],
                      Jsonb(payload, dumps=_dumps), recipients, response.get("full_html"),
                      Jsonb(response["full_payload"], dumps=_dumps) if "full_payload" in response else None))
    return response


def _recommendation_ref(opportunity_id, text: str) -> str:
    return f"{opportunity_id}:{hashlib.sha1(brief_v2.norm(text).encode()).hexdigest()[:12]}"


def _reply_to(subject: str | None) -> str:
    return f"Reply to the customer's email ({subject or 'no subject'})."


def build_brief_v1(dry_run: bool = False, since: datetime | None = None,
                   gate: DeliveryGate | None = None, pipeline_sync_run_id: UUID | None = None) -> dict:
    """The production brief. `since` overrides the change window for side-by-side replays only."""
    now = gate.as_of if gate else timeline.utcnow()
    sources: dict[str, ActionSource] = {}
    with db.connect() as conn:
        workspace_id = _workspace_id(conn)
        conn.row_factory = dict_row
        ws = conn.execute("select timezone, internal_domains from workspaces where id = %s", (workspace_id,)).fetchone()
        tz = ZoneInfo(ws["timezone"])
        today = now.astimezone(tz).date()
        internal = {d.lower() for d in ws["internal_domains"]} | {d.lower() for d in settings.project_team_domains}
        team = conn.execute("select owner_code, full_name, email, receives_brief from team_members"
                            " where workspace_id = %s", (workspace_id,)).fetchall()
        email_to_code = {t["email"].lower(): t["owner_code"] for t in team}
        last = conn.execute("select created_at from briefs where workspace_id = %s order by created_at desc limit 1",
                            (workspace_id,)).fetchone()
        since = since or (last["created_at"] if last else now - timedelta(hours=24))

        deals, excluded_clients = _sales_deals(conn, workspace_id)
        profiles = {str(r["opportunity_id"]): r for r in conn.execute(
            "select distinct on (opportunity_id) opportunity_id, profile, generated_at, profiler_version"
            " from opportunity_profiles"
            " where workspace_id = %s order by opportunity_id, generated_at desc", (workspace_id,))}
        sales = _scoped_rows(_insight_rows(conn, workspace_id), deals)
        sales_by_id = {str(r["id"]): r for r in sales}
        email_asks = _email_asks(sales)
        insight_origins = {str(r["id"]): r for r in conn.execute(
            "select id, origin_record_id, origin_occurred_at from insights where workspace_id = %s",
            (workspace_id,))} if gate else {}
        closed = actions.latest(conn, workspace_id) if gate else {}

        cands: list[brief.Candidate] = []
        seq = iter(range(1, 10_000))

        def cid() -> str:
            return f"C{next(seq)}"

        # Only agreed commitments with a firm deadline belong in the dated obligations.
        dated: list[brief.Row] = []
        hidden: dict[str, int] = {}
        first_due = today - timedelta(days=brief.OVERDUE_WINDOW_DAYS)
        last_due = today + timedelta(days=brief.WEEK_DAYS)
        for i in sales:
            if (i["type"] != "commitment" or i["owner_side"] != "bianca" or not i["due_date"]
                    or not first_due <= i["due_date"] <= last_due):
                continue
            d = deals[str(i["company_id"])]
            if i["status"] == "possibly_done" and not gate:   # verified builds re-check these instead
                hidden[d["owner_code"]] = hidden.get(d["owner_code"], 0) + 1
            if i["status"] not in (("open", "possibly_done") if gate else ("open",)):
                continue
            when = _event_day(i, tz) if i["occurred_at"] else None
            label = SOURCE_LABEL.get(i["source"], i["source"])
            link = _link_for(i["source"], i["unit_id"], i["meta"])
            ref = f"insight:{i['id']}" if gate else None
            if ref:
                sources[ref] = ActionSource.insight("commitment", i)
            dated.append(brief.Row(d["name"], i["text"], i["due_date"], i["owner_name"], d["stage"],
                                   f"{label} · {when:%b} {when.day}" if when else label, link,
                                   owner_code=d["owner_code"], verification_ref=ref))

        # Profile recommendations and blockers need current, sales-scoped evidence.
        open_sales_by_deal: dict[str, int] = {}
        for company_id, d in deals.items():
            prow = profiles.get(str(d["id"]))
            if not prow:
                continue
            prof = prow["profile"]
            for a in prof.get("recommended_actions") or []:
                if a.get("action_scope") not in extractor.SALES_SCOPES or not _profile_sales_entry(a, prow, sales_by_id, d):
                    continue
                score = {"high": 70, "medium": 50, "low": 30}.get(a.get("urgency"), 30)
                rec_id = _recommendation_ref(d["id"], a["action"])
                if closed.get(("rec", rec_id), ("",))[0] == "done":
                    continue
                ref = f"rec:{rec_id}" if gate else None
                if ref:
                    sources[ref] = brief_review.profile_source(prof, a, insight_origins)
                detail = a["action"]
                cands.append(brief.Candidate(cid(), d["name"], d["stage"], d["owner_code"], "recommended",
                                              "AI recommendation", detail, score, verification_ref=ref))
            open_sales_by_deal[company_id] = sum(_profile_sales_entry(e, prow, sales_by_id, d)
                                                for e in (prof.get("open_commitments") or []) + (prof.get("blockers") or []))
            if (d["stage_rank"] or 0) >= 1:
                for b in (prof.get("blockers") or [])[:2]:
                    if not _profile_sales_entry(b, prow, sales_by_id, d):
                        continue
                    cands.append(brief.Candidate(cid(), d["name"], d["stage"], d["owner_code"], "blocker",
                                                 "Blocker",
                                                 f"Blocker: {b['text']}", 60))

        # Unanswered customer emails: thread's latest message is from outside Bianca.
        seen_threads = set()
        for t in conn.execute(
                "select id, thread_id, company_id, rules_company_id, subject, body, occurred_at, participants"
                " from source_records where workspace_id = %s and source = 'gmail' and company_id is not null"
                " and (classification->>'is_commercial')::bool and occurred_at >= %s"
                " and occurred_at <= %s order by thread_id, occurred_at desc, id",
                (workspace_id, now - timedelta(days=brief.UNANSWERED_MAX_DAYS), now)):
            if _excluded_client_record(t, excluded_clients):
                continue
            d = deals.get(str(t["company_id"]))
            senders = [p["address"] for p in (t["participants"] or {}).get("from") or []]
            thread = t["thread_id"]
            if thread in seen_threads or brief_v2.is_automated(senders, t["subject"]):
                continue  # an out-of-office or bot: the thread's latest real message decides it
            seen_threads.add(thread)
            handled = closed.get(("thread", thread))
            if handled and handled[0] == "done" and handled[1] >= t["occurred_at"]:
                continue
            asks = _message_asks(email_asks, t, "bianca")
            if d and asks and senders and all(domain(s) not in internal for s in senders):
                c = brief.unanswered_candidate(cid(), d["name"], d["stage"], d["owner_code"], t["subject"],
                                               t["occurred_at"], now, timeline.GMAIL_THREAD_URL.format(t["thread_id"]))
                if c:
                    c.detail = "Customer asked: " + " · ".join(a["text"] for a in asks)
                    if gate:
                        c.verification_ref = f"thread:{thread}"
                        sources[c.verification_ref] = ActionSource("reply", str(t["id"]), t["occurred_at"])
                    cands.append(c)

        for i in sales:
            if (i["status"] != "open" or i["owner_side"] != "bianca" or i["type"] != "next_step"
                    or i["source"] == "gmail" or not i["occurred_at"]):
                continue
            recorded = _event_day(i, tz)
            if (today - recorded).days > brief_v2.UNDATED_WINDOW_DAYS:
                continue
            d = deals[str(i["company_id"])]
            label = SOURCE_LABEL.get(i["source"], i["source"])
            cands.append(brief.Candidate(cid(), d["name"], d["stage"], d["owner_code"], "next_step", "Next step",
                                         i["text"], 60, link=_link_for(i["source"], i["unit_id"], i["meta"]),
                                         source=f"{label} · {recorded:%b} {recorded.day}"))

        # Quiet active deals that still have open items.
        last_activity = {str(r["company_id"]): r["last"] for r in conn.execute(
            "select company_id, max(occurred_at) as last from source_records where workspace_id = %s"
            " and company_id is not null and occurred_at <= now() group by company_id", (workspace_id,))}
        for company_id, d in deals.items():
            la = last_activity.get(company_id)
            c = brief.quiet_candidate(cid(), d["name"], d["stage"], d["stage_rank"], d["owner_code"],
                                      la.astimezone(tz).date() if la else None, open_sales_by_deal.get(company_id, 0), today)
            if c:
                cands.append(c)

        # Meetings today and tomorrow (local time), not cancelled.
        meetings = _upcoming_meetings(conn, workspace_id, today, tz, deals, excluded_clients, email_to_code, sales,
                                      internal=internal)

        # Changes since the last brief.
        changes: list[brief.Change] = []
        first_pipeline_run = conn.execute(
            "select id from sync_runs where workspace_id = %s and source = 'pipeline' and status = 'succeeded'"
            " order by started_at limit 1", (workspace_id,)).fetchone()
        for ch in conn.execute(
                "select c.name, o.company_id, o.owner_code, x.field, x.old_value, x.new_value, x.sync_run_id"
                " from opportunity_changes x"
                " join opportunities o on o.id = x.opportunity_id join companies c on c.id = o.company_id"
                " where x.workspace_id = %s and x.detected_at > %s and x.field in ('stage', 'created', 'removed', 'owner_code')"
                " order by x.detected_at desc", (workspace_id, since)):
            if str(ch["company_id"]) in excluded_clients:
                continue
            if ch["field"] == "created" and first_pipeline_run and ch["sync_run_id"] == first_pipeline_run["id"]:
                continue
            text = {"created": "New deal in pipeline", "removed": "Removed from pipeline"}.get(
                ch["field"], f"{'Stage' if ch['field'] == 'stage' else 'Owner'}: {ch['old_value']} → {ch['new_value']}")
            changes.append(brief.Change(ch["name"], text, ch["owner_code"]))
        for r in conn.execute(
                "select distinct on (source, thread_id) source, thread_id, subject, company_id, rules_company_id,"
                " participants, meta"
                " from source_records where workspace_id = %s and company_id is not null and occurred_at > %s"
                " and occurred_at <= now() and (classification->>'is_commercial')::bool"
                " order by source, thread_id, occurred_at desc", (workspace_id, since)):
            d = deals.get(str(r["company_id"]))
            if not d or _excluded_client_record(r, excluded_clients):
                continue
            if r["source"] == "gmail":
                senders = [p["address"] for p in (r["participants"] or {}).get("from") or []]
                if (senders and all(domain(s) not in internal for s in senders)
                        and not brief_v2.is_automated(senders, r["subject"])
                        and not any(brief_v2.helpdesk_host(s) for s in senders)):
                    changes.append(brief.Change(d["name"], f"Customer replied: {r['subject'] or '(no subject)'}",
                                                d["owner_code"], timeline.GMAIL_THREAD_URL.format(r["thread_id"])))
            elif r["source"] == "notes":
                changes.append(brief.Change(d["name"], f"New meeting notes: {r['subject'] or '(no subject)'}", d["owner_code"],
                                            timeline.DOC_URL.format((r["meta"] or {}).get("doc_id", ""))))
        for r in conn.execute(
                "select subject, company_id, rules_company_id from source_records where workspace_id = %s and source = 'calendar'"
                " and meta->>'status' = 'cancelled' and updated_at > %s and occurred_at >= now()",
                (workspace_id, since)):
            if _excluded_client_record(r, excluded_clients):
                continue
            d = deals.get(str(r["company_id"]))
            changes.append(brief.Change(d["name"] if d else "-", f"Meeting cancelled: {r['subject'] or '(no subject)'}",
                                        d["owner_code"] if d else None))

    # Per-founder sections.
    names = {t["owner_code"]: t["full_name"] for t in team}
    client = None if gate else (_claude() if any(c.owner_code in FOUNDER_ORDER for c in cands) else None)
    sections, payload = [], {"sections": [], "ndl": [], "changes": []}
    for code in FOUNDER_ORDER:
        mine = [c for c in cands if c.owner_code == code]
        my_meetings = [m for m in meetings if code in m.attendees]
        if gate or not mine:
            plan = brief.fallback_plan(mine)   # source wording, ranked by score
        else:
            try:
                plan = brief.plan_for(client, settings.anthropic_model, names.get(code, code), mine, today)
            except (anthropic.APIStatusError, anthropic.APIConnectionError, ValueError) as exc:
                log.warning("brief plan failed for %s: %s", code, type(exc).__name__)
                plan = brief.fallback_plan(mine)
        todo, week = brief.split_dated([r for r in dated if r.owner_code == code], today)
        todo += brief.priority_rows(brief.resolve_plan(plan, mine))
        meet_rows = [(m, m.context) for m in my_meetings]
        short, full = DISPLAY.get(code, (code, names.get(code, code)))
        sections.append({"owner": code, "name": full, "short": short, "today": todo, "week": week,
                         "meetings": meet_rows, "hidden": 0 if gate else hidden.get(code, 0)})
    ndl_today, _ = brief.split_dated([r for r in dated if r.owner_code == "NDL"], today)
    ndl_unanswered = [brief.Row(c.deal, c.detail, None, None, c.stage, c.source or "Email", c.link,
                               verification_ref=c.verification_ref)
                      for c in cands if c.owner_code == "NDL" and c.kind == "unanswered_email"]
    ndl = (ndl_today + ndl_unanswered)[:brief.MAX_NDL]
    ndl_review = None
    if gate:
        companies = {d["name"]: key for key, d in deals.items()}
        ndl_review = brief_review.verify_v1(sections, ndl, companies, sources, gate)
        payload["verification"] = gate.audit
        payload["ndl_verification"] = ndl_review.sections()
    for s in sections:
        payload["sections"].append({
            "owner": s["owner"],
            "today": [{"company": r.company, "what": r.what, "due": r.due, "why": r.why, "source": r.source}
                      for r in s["today"]],
            "week": [{"company": r.company, "what": r.what, "due": r.due, "source": r.source} for r in s["week"]],
            "meetings": [{"at": m.at.isoformat(), "title": m.title, "deal": m.deal, "prep": p}
                         for m, p in s["meetings"]],
        })
        if gate:
            payload["sections"][-1]["verification"] = s["verification"].sections()
    payload["ndl"] = [{"company": r.company, "what": r.what, "due": r.due} for r in ndl]
    payload["changes"] = [{"deal": c.deal, "text": c.text, "owner": c.owner_code} for c in changes[:brief.MAX_CHANGES]]

    # Verified builds keep wording stable across polls: no model rewrite, only the deterministic cut.
    display = prepare_table_text(brief.table_text_fields(sections, ndl, changes), client, settings.anthropic_model)
    html_body = brief.render(sections, ndl, changes, today, len(deals), ndl_review, display=display)
    text_body = brief.plain_text(sections, today, ndl_review, display=display)
    subj = brief.subject(sections, today)
    to = settings.brief_to or [t["email"] for t in team if t["receives_brief"]]
    log.info("brief built for %s: candidates=%s meetings=%s changes=%s dry_run=%s",
             today, len(cands), len(meetings), len(changes), dry_run)
    response = {"subject": subj, "html": html_body, "text": text_body, "to": ",".join(to), "for_date": today.isoformat(),
                "candidates": len(cands), "dry_run": dry_run}
    if gate:
        response["payload"] = json.loads(_dumps(payload))
    return _finish(workspace_id, today, payload, to, response, dry_run, gate, pipeline_sync_run_id)


# ---------------------------------------------------------------- v2 (deal-grouped, owner-checked, stage-aware)

SOURCE_LABEL = {"gmail": "Email", "notes": "Notes", "calendar": "Meeting"}


def source_coverage(connected: list[str]) -> tuple[str, bool]:
    """(the brief's source footer, whether Nico's inbox is missing) for the mailboxes n8n ingests.

    The names follow the brief's section order. With the default ["RG", "NC"] the footer reads exactly as it
    did while the two inboxes were fixed in code.
    """
    codes = {str(code).strip().upper() for code in connected}
    names = [f"{DISPLAY[code][0]}'s" for code in FOUNDER_ORDER if code in codes] or [f"{DISPLAY['RG'][0]}'s"]
    whose = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    nico_gap = "NC" not in codes
    missing = "Nico's inbox and calendar, WhatsApp" if nico_gap else "WhatsApp"
    return (f"Sources: pipeline Sheet, {whose} Gmail and Calendar, meeting notes. Not connected: {missing}, "
            "so missing activity is not proof nothing happened."), nico_gap


def _link_for(source: str, unit_id: str | None, meta: dict | None) -> str | None:
    if source == "gmail" and unit_id:
        return timeline.GMAIL_THREAD_URL.format(unit_id)
    if source == "notes" and (meta or {}).get("doc_id"):
        return timeline.DOC_URL.format(meta["doc_id"])
    return None


def _event_day(rec: dict, tz) -> "date":
    """The day the source event happened. Notes carry a date only (stored as midnight UTC), so no zone shift."""
    return rec["occurred_at"].date() if rec["source"] == "notes" else rec["occurred_at"].astimezone(tz).date()


def build_brief_v2(dry_run: bool = False, since: datetime | None = None,
                   gate: DeliveryGate | None = None, pipeline_sync_run_id: UUID | None = None) -> dict:
    """Build the sales brief with compact deal-level selection (see brief_v2).

    `since` overrides the change window for side-by-side replays only.
    """
    now = gate.as_of if gate else timeline.utcnow()
    sources: dict[str, ActionSource] = {}
    with db.connect() as conn:
        workspace_id = _workspace_id(conn)
        conn.row_factory = dict_row
        ws = conn.execute("select timezone, internal_domains from workspaces where id = %s", (workspace_id,)).fetchone()
        tz = ZoneInfo(ws["timezone"])
        today = now.astimezone(tz).date()
        internal = {d.lower() for d in ws["internal_domains"]} | {d.lower() for d in settings.project_team_domains}
        team = conn.execute("select owner_code, full_name, email, receives_brief from team_members"
                            " where workspace_id = %s", (workspace_id,)).fetchall()
        email_to_code = {t["email"].lower(): t["owner_code"] for t in team}
        team_by_name = {brief_v2.norm(t["full_name"]): t["owner_code"] for t in team}
        display = {code: DISPLAY[code][0] for code in DISPLAY}
        last = conn.execute("select created_at from briefs where workspace_id = %s order by created_at desc limit 1",
                            (workspace_id,)).fetchone()
        since = since or (last["created_at"] if last else now - timedelta(hours=24))

        deals, excluded_clients = _sales_deals(conn, workspace_id)
        own_domains, domain_company, contact_company = _optional(
            conn, "learned company domains (guest matching, reply origin)", lambda: _company_addresses(
                conn, workspace_id, {company_id: d["name"] for company_id, d in deals.items()}), ({}, {}, {}))
        profiles = {str(r["opportunity_id"]): r for r in conn.execute(
            "select distinct on (opportunity_id) opportunity_id, profile, generated_at, profiler_version"
            " from opportunity_profiles"
            " where workspace_id = %s order by opportunity_id, generated_at desc", (workspace_id,))}
        ins_rows = _insight_rows(conn, workspace_id)
        sales = _scoped_rows(ins_rows, deals)
        sales_by_id = {str(r["id"]): r for r in sales}
        email_asks = _email_asks(sales)
        # An email whose extracted items are all delivery or out-of-scope work does not move the sales conversation:
        # it neither answers our sales ask nor counts as our follow-up. An email with nothing extracted still does.
        email_scopes: dict[str, set] = {}
        for r in ins_rows:
            if r["source"] == "gmail" and r["origin_record_id"]:
                email_scopes.setdefault(str(r["origin_record_id"]), set()).add(r["action_scope"])
        not_sales = {mid for mid, scopes in email_scopes.items() if not scopes & set(extractor.SALES_SCOPES)}
        newest_insight: dict[str, datetime] = {}
        for r in ins_rows:
            k = str(r["opportunity_id"])
            if k not in newest_insight or r["last_extracted_at"] > newest_insight[k]:
                newest_insight[k] = r["last_extracted_at"]
        ins_by_id = {str(r["id"]): r for r in ins_rows}
        closed = actions.latest(conn, workspace_id)  # founders' "Mark as complete" clicks: (kind, ref) -> (action, at)
        eligible_statuses = ("open", "possibly_done") if gate else ("open",)
        bianca_actions = [r for r in sales if r["type"] in ("commitment", "next_step") and r["owner_side"] == "bianca"]
        open_items = [r for r in bianca_actions if r["status"] in eligible_statuses]
        status_record_ids = {
            r["origin_record_id"]
            for profile in profiles.values()
            for entry in profile["profile"].get("recommended_actions") or []
            if entry.get("action_kind") == "status_check"
            for ref in entry.get("evidence") or []
            if (r := sales_by_id.get(str((profile["profile"].get("refs") or {}).get(ref))))
            and r["origin_record_id"]
        }
        # Who wrote the passage each open item quotes: Bianca, the customer, or the notes doc.
        recs = {str(r["id"]): r for r in conn.execute(
            "select id, source, company_id, subject, body, occurred_at, participants, meta"
            " from source_records where id = any(%s)",
            (list({rid for r in open_items for rid in r["source_record_ids"]} | status_record_ids),))}
        last_contact = {str(r["company_id"]): r["last"].astimezone(tz).date() for r in conn.execute(
            "select company_id, max(occurred_at) as last from source_records where workspace_id = %s"
            " and company_id is not null and occurred_at <= now() group by company_id", (workspace_id,))}
        hidden: dict[str, int] = {}
        for r in bianca_actions:
            if r["status"] == "possibly_done":
                code = deals[str(r["company_id"])]["owner_code"]
                hidden[code] = hidden.get(code, 0) + 1

        # An inbound last message may be unanswered; an outbound last message needs a verified reply expectation.
        unanswered: dict[str, brief_v2.Unanswered] = {}
        threads: dict[str, list[dict]] = {}
        unclassified_latest: dict[str, datetime] = {}
        for t in conn.execute(
                "select id, thread_id, company_id, rules_company_id, subject, body, occurred_at, participants,"
                " external_id, content_hash,"
                " classification is null as unclassified, classification->'reply_expectation' as reply_expectation"
                " from source_records where workspace_id = %s and source = 'gmail' and occurred_at <= %s"
                " and (classification is null or (company_id is not null and (classification->>'is_commercial')::bool))"
                " order by thread_id, occurred_at, external_id", (workspace_id, now)):
            if _excluded_client_record(t, excluded_clients):
                continue
            p = t["participants"] or {}
            frm = [x["address"] for x in p.get("from") or []]
            automated = brief_v2.is_automated(frm, t["subject"])
            if t["unclassified"]:
                if not automated:
                    unclassified_latest[t["thread_id"]] = t["occurred_at"]
                continue
            if str(t["id"]) in not_sales:
                continue
            threads.setdefault(t["thread_id"], []).append(
                {"at": t["occurred_at"], "from": frm, "to": p.get("to") or [], "cc": p.get("cc") or [],
                 "automated": automated, "row": t, "external_id": t["external_id"], "content_hash": t["content_hash"],
                 "reply_expectation": t["reply_expectation"]})
        from_customer = lambda m: bool(m["from"]) and all(domain(a) not in internal for a in m["from"])
        last_reply: dict[str, datetime] = {}         # deal -> the customer's latest real email, any thread
        last_ours: dict[str, datetime] = {}          # deal -> our latest email, any thread
        ours_sent: dict[str, list[datetime]] = {}    # deal -> every email we sent outside Bianca
        last_auto: dict[str, datetime] = {}          # deal -> latest out-of-office/bounce (they arrive as own threads)
        outside = lambda m: any(domain(x.get("address")) not in internal for x in m["to"] + m["cc"])
        for msgs in threads.values():
            for m in msgs:
                d = deals.get(str(m["row"]["company_id"]))
                if not d:
                    continue
                if m["automated"]:
                    if from_customer(m) and (d["name"] not in last_auto or m["at"] > last_auto[d["name"]]):
                        last_auto[d["name"]] = m["at"]
                    continue
                if not from_customer(m) and outside(m):
                    ours_sent.setdefault(d["name"], []).append(m["at"])
                latest = last_reply if from_customer(m) else last_ours
                if d["name"] not in latest or m["at"] > latest[d["name"]]:
                    latest[d["name"]] = m["at"]
        # Both read the archive of sent briefs. Briefs archived before 11/17 have no "resurfaced" key: they count
        # as days a brief was sent and as listing no quiet deal.
        cadence = None                  # None: time-based nudges are switched off (see _split_followups)
        if settings.brief_followup_nudges:
            cadence = brief_v2.Cadence(settings.brief_nudge_every_days, settings.brief_pause_after_emails, _optional(
                conn, "the days a brief was sent (a weekly nudge may repeat)", lambda: frozenset(
                    r["for_date"] for r in conn.execute(
                        "select distinct for_date from briefs where workspace_id = %s and for_date >= %s",
                        (workspace_id, today - timedelta(days=settings.brief_nudge_every_days))) if r.get("for_date")),
                frozenset()))
        # Quiet In Talks deals listed by an earlier day's brief wait out the cooldown (today's own rebuilds do not
        # count, so a retry shows the same batch).
        resurface = settings.brief_resurface_per_day
        resurfaced_recently = _optional(conn, "the quiet-deal batch (earlier batches unreadable)", lambda: frozenset(
            name for r in conn.execute(
                "select jsonb_path_query_array(payload, '$.sections[*].resurfaced[*].deal') as deals from briefs"
                " where workspace_id = %s and for_date >= %s and for_date < %s",
                (workspace_id, today - timedelta(days=settings.brief_resurface_cooldown_days), today))
            for name in r.get("deals") or [] if isinstance(name, str)), None) if resurface > 0 else frozenset()
        if resurfaced_recently is None:     # without the cooldown the same deals would repeat daily: skip the batch
            resurface, resurfaced_recently = 0, frozenset()
        def answered_after(thread_id: str | None, at: datetime | None) -> datetime | None:
            """When we last sent a real email to someone outside Bianca in this thread after the given moment."""
            if at is None:
                return None
            return max((m["at"] for m in threads.get(thread_id or "", [])
                        if not m["automated"] and not from_customer(m) and outside(m) and m["at"] > at), default=None)

        waiting_candidates: list[brief_v2.Waiting] = []
        waiting: dict[str, brief_v2.Waiting] = {}
        for thread_id, msgs in threads.items():
            real = [m for m in msgs if not m["automated"]]
            if not real:
                continue
            t = real[-1]["row"]
            d = deals.get(str(t["company_id"]))
            handled = closed.get(("thread", thread_id))
            if not d or (handled and handled[0] == "done" and handled[1] >= t["occurred_at"]):
                continue  # a founder marked it handled after its latest real message
            if not from_customer(real[-1]):
                unclassified_at = unclassified_latest.get(thread_id)
                if unclassified_at is not None and unclassified_at >= t["occurred_at"]:
                    continue  # newer real mail can resolve or change the request before it is classified
                w = brief_v2.waiting_on_them(msgs, internal, now)
                if not w or (not gate and (last_reply.get(d["name"], t["occurred_at"]) > t["occurred_at"]
                                           or last_ours.get(d["name"], t["occurred_at"]) > t["occurred_at"])):
                    continue  # legacy mode uses a deal-wide activity shortcut
                sender = next((email_to_code.get(a.lower()) for a in w["last"]["from"]), None)
                sent = t["occurred_at"].astimezone(tz)
                replied = last_reply.get(d["name"])
                nudges = sum(1 for at in ours_sent.get(d["name"], []) if not replied or at > replied)  # every thread
                action, evidence = _waiting_action(email_asks, w)
                timed = cadence is not None and not is_paused(d["stage"])   # a Paused deal is never nudged
                candidate = brief_v2.Waiting(
                    d["name"], d["stage"], w["to"], sent.date(), w["days"], max(nudges, w["nudges"]), replied is not None,
                    w["auto_reply"] or last_auto.get(d["name"], t["occurred_at"]) > t["occurred_at"],
                    timeline.GMAIL_THREAD_URL.format(thread_id), f"Email · {sent:%b} {sent.day}",
                    thread_id, sender if sender in FOUNDER_ORDER else d["owner_code"], d["stage_rank"],
                    action=action, evidence=evidence,
                    nudge=bool(timed and _safely("a weekly nudge", lambda: cadence.due(sent.date(), today), False)),
                    pause_after=cadence.pause_after if timed else None)
                waiting_candidates.append(candidate)
                if d["name"] not in waiting or sent.date() > waiting[d["name"]].sent:
                    waiting[d["name"]] = candidate
                    if gate:
                        sources[f"wait:{thread_id}"] = ActionSource("waiting", str(t["id"]), t["occurred_at"])
                continue
            asks = [r for r in _message_asks(email_asks, t, "bianca")
                    if (not r["owner_name"] or team_by_name.get(brief_v2.norm(r["owner_name"])) == d["owner_code"])]
            if not asks:
                continue
            c = brief.unanswered_candidate("x", d["name"], d["stage"], d["owner_code"], t["subject"],
                                           t["occurred_at"], now, timeline.GMAIL_THREAD_URL.format(thread_id))
            if c:
                days = max(1, (now - t["occurred_at"]).days)
                if d["name"] not in unanswered or days < unanswered[d["name"]].days:
                    sent = t["occurred_at"].astimezone(tz)
                    unanswered[d["name"]] = brief_v2.Unanswered(
                        t["subject"] or "", days, c.link, True, action=asks[0]["text"],
                        source=f"Email · {sent:%b} {sent.day}", thread_id=thread_id, item_id=str(asks[0]["id"]))
                    if gate:
                        sources[f"thread:{thread_id}"] = ActionSource("reply", str(t["id"]), t["occurred_at"])

        meetings = _upcoming_meetings(conn, workspace_id, today, tz, deals, excluded_clients, email_to_code, sales,
                                      internal=internal, domain_company=domain_company,
                                      contact_company=contact_company)

        # What changed: only records stored since the last brief can hold a development; each is then dated by
        # its source event time (email sent, meeting date), never by when we stored it.
        new_records = [record for record in conn.execute(
            "select id, source, thread_id, subject, body, company_id, rules_company_id, participants, meta,"
            " occurred_at, created_at"
            " from source_records where workspace_id = %s and company_id is not null and created_at > %s"
            " and (classification->>'is_commercial')::bool order by occurred_at", (workspace_id, since))
            if not _excluded_client_record(record, excluded_clients)]
        stage_changes = conn.execute(
            "select c.name, o.company_id, x.field, x.old_value, x.new_value, x.sync_run_id from opportunity_changes x"
            " join opportunities o on o.id = x.opportunity_id join companies c on c.id = o.company_id"
            " where x.workspace_id = %s and x.detected_at > %s and x.field in ('stage', 'created', 'removed', 'owner_code')"
            " order by x.detected_at desc", (workspace_id, since)).fetchall()
        first_pipeline_run = conn.execute(
            "select id from sync_runs where workspace_id = %s and source = 'pipeline' and status = 'succeeded'"
            " order by started_at limit 1", (workspace_id,)).fetchone()

    def note(d: dict, entry: dict | None, prof_row: dict | None, with_why: bool) -> brief_v2.Note | None:
        if not entry or not prof_row:
            return None
        prof = prof_row["profile"]
        refs = [r for r in entry.get("evidence") or [] if r.startswith("I")]
        resolved = [ins_by_id[i] for i in ((prof.get("refs") or {}).get(r) for r in refs) if i in ins_by_id]
        fresh = prof_row["generated_at"] >= newest_insight.get(str(d["id"]), prof_row["generated_at"])
        verified = bool(refs) and len(resolved) == len(refs) and fresh
        link = _link_for(resolved[0]["source"], resolved[0]["unit_id"], resolved[0]["meta"]) if resolved else None
        text = entry.get("action") or entry.get("text") or ""
        dated = [(r["origin_occurred_at"] or r["occurred_at"], r) for r in resolved
                 if r["origin_occurred_at"] or r["occurred_at"]]
        when, newest = max(dated, key=lambda pair: pair[0]) if dated else (None, None)
        if when and newest["source"] != "notes":
            when = when.astimezone(tz)  # notes carry the meeting's calendar date in UTC
        source = f"{SOURCE_LABEL.get(newest['source'], newest['source'])} · {when:%b} {when.day}" if newest else ""
        ref = _recommendation_ref(d["id"], text)
        action_kind = entry.get("action_kind", "next_move") if with_why else "next_move"
        status_evidence_valid = False
        if action_kind == "status_check":
            cited = entry.get("evidence") or []
            status_evidence_valid = (verified and len(refs) == len(cited)
                                     and _profile_sales_entry(entry, prof_row, sales_by_id, d)
                                     and bool(source) and when is not None
                                     and any(r["type"] in ("blocker", "objection", "need", "commitment", "next_step")
                                             for r in resolved)
                                     and all(_status_source_valid(r, recs, d, now) for r in resolved))
        if gate and with_why:
            sources[f"rec:{ref}"] = brief_review.profile_source(prof, entry, ins_by_id)
        return brief_v2.Note(text, entry.get("why") if with_why else None, verified, entry.get("basis"),
                             link if verified else None, frozenset(str(x["id"]) for x in resolved), source, ref,
                             followup_only=with_why and entry.get("followup_only") is True,
                             on=when.date() if when else None, action_kind=action_kind,
                             responsible_side=entry.get("responsible_side", "unclear") if with_why else "unclear",
                             status_question=entry.get("status_question") if with_why else None,
                             commercial_impact=entry.get("commercial_impact") if with_why else None,
                             status_evidence_valid=status_evidence_valid)

    def replied_since(evidence: frozenset):
        """Already-done cue for builds without the pre-send check (11/09 evals, FEMSA): the day we last wrote in
        the email threads a suggestion rests on, if in every one of them we wrote after the newest thing it cites.

        A later email is not proof the suggestion was carried out (it may be a thank-you), so the row is kept and
        only marked "you wrote back <day> - still open?". A verified build asks the pre-send check instead.
        """
        cited = [ins_by_id[i] for i in evidence if i in ins_by_id]
        times = [r["origin_occurred_at"] or r["occurred_at"] for r in cited if r["origin_occurred_at"] or r["occurred_at"]]
        mail = {r["unit_id"] for r in cited if r["source"] == "gmail"}
        replies = [answered_after(thread_id, max(times)) for thread_id in mail] if times else []
        return max(replies).astimezone(tz).date() if replies and all(replies) else None

    views: dict[str, brief_v2.DealView] = {}
    for company_id, d in deals.items():
        prow = profiles.get(str(d["id"]))
        prof = prow["profile"] if prow else {}
        blockers = [n for b in prof.get("blockers") or [] if _profile_sales_entry(b, prow, sales_by_id, d)
                    and (n := note(d, b, prow, False)) and n.verified]
        recs_ = [n for a in prof.get("recommended_actions") or [] if a.get("action_scope") in extractor.SALES_SCOPES
                 and _profile_sales_entry(a, prow, sales_by_id, d)
                 and (n := note(d, a, prow, True)) and n.verified
                 and closed.get(("rec", n.ref), ("",))[0] != "done"]
        if not gate:                    # a verified build asks the pre-send check instead
            for n in recs_:
                n.replied = _safely("the wrote-back cue on a suggestion", lambda: replied_since(n.evidence))
        views[d["name"]] = brief_v2.DealView(
            d["name"], d["stage"], d["stage_rank"], d["owner_code"], last_contact.get(company_id),
            blocker=blockers[0] if blockers else None,
            recommendation=recs_[0] if recs_ else None,
            recommendations=recs_,
            summary=note(d, prof.get("summary"), prow, False), unanswered=unanswered.get(d["name"]),
            last_outbound=max(sent).astimezone(tz).date() if (sent := ours_sent.get(d["name"])) else None,
            last_reply=replied.astimezone(tz).date() if (replied := last_reply.get(d["name"])) else None,
            unanswered_emails=sum(1 for at in ours_sent.get(d["name"], [])
                                  if not last_reply.get(d["name"]) or at > last_reply[d["name"]]))

    bianca_names = {brief_v2.norm(t["full_name"]) for t in team} | {"bianca"}

    def owner_side_of(owner: str | None) -> str:
        o = brief_v2.norm((owner or "").split("(")[0])
        return "bianca" if o in bianca_names or o.startswith("bianca") else "customer"

    profile_side: dict[str, str] = {}   # insight id -> side of the open commitment that cites it ("none" if not listed)
    fresh_opps: set[str] = set()
    for d in deals.values():
        prow = profiles.get(str(d["id"]))
        if not prow or prow["generated_at"] < newest_insight.get(str(d["id"]), prow["generated_at"]):
            continue                    # no current profile: no second reading available
        fresh_opps.add(str(d["id"]))
        refs = prow["profile"].get("refs") or {}
        for oc in prow["profile"].get("open_commitments") or []:
            for ref in oc.get("evidence") or []:
                if ref in refs:
                    side = owner_side_of(oc.get("owner"))
                    if profile_side.get(refs[ref]) != "bianca":
                        profile_side[refs[ref]] = side

    def side_for(r: dict) -> str | None:
        if str(r["opportunity_id"]) not in fresh_opps:
            return None
        return profile_side.get(str(r["id"]), "none")

    def speaker(r: dict) -> str:
        if r["source"] != "gmail":
            return r["source"]
        quote = " ".join(r["quote"].split()).lower()
        record_ids = [r["origin_record_id"]] if r["origin_record_id"] else r["source_record_ids"]
        for rid in record_ids:
            rec = recs.get(str(rid))
            if rec and quote in " ".join(f"{rec['subject'] or ''} {rec['body'] or ''}".split()).lower():
                frm = [p["address"] for p in (rec["participants"] or {}).get("from") or []]
                if brief_v2.is_automated(frm, rec["subject"]):
                    return "notes"      # a meeting-notes bot (Gemini) wrote it, not the customer
                return "bianca" if frm and all(domain(a) in internal for a in frm) else "customer"
        return "unknown"

    founders = set(FOUNDER_ORDER)
    t1, t2 = settings.brief_today_overdue_days, settings.brief_stale_overdue_days
    items: list[brief_v2.Item] = []
    for r in open_items:
        d = deals[str(r["company_id"])]
        route, basis, delegated = brief_v2.resolve_owner(r["owner_name"], d["owner_code"], team_by_name, founders, display)
        timestamp = r["origin_occurred_at"] or r["occurred_at"]
        recorded = brief_v2.recorded_on(timestamp, tz)
        when = timestamp.astimezone(tz) if timestamp else None
        kind = brief_v2.item_kind(r["type"], r["due_date"], speaker(r), r["quote"], side_for(r))
        if gate:
            sources[f"insight:{r['id']}"] = ActionSource.insight("recommendation" if kind == "proposed" else "commitment", r)
        replied = None
        if not gate and kind == "customer_request" and r["source"] == "gmail":
            # The customer asked by email and we have written back in that thread since: flag it, do not hide it.
            replied = _safely("the wrote-back cue on a request", lambda: answered_after(r["unit_id"], timestamp))
        items.append(brief_v2.Item(
            str(r["id"]), d["name"], r["text"], r["due_date"], recorded, r["owner_name"], route, basis, delegated,
            f"{SOURCE_LABEL.get(r['source'], r['source'])} · {when:%b} {when.day}" if when else r["source"],
            _link_for(r["source"], r["unit_id"], r["meta"]),
            brief_v2.bucket(r["due_date"], recorded, today, t1, t2), kind,
            replied=replied.astimezone(tz).date() if replied else None))

    items_before_sheet = items
    items = _apply_sheet_dates(deals, views, items, ins_rows, closed, today)

    # ---- classify every newly extracted insight by the event time of the record its quote comes from
    lookback = settings.brief_late_lookback_days
    records_by_id = {str(rec["id"]): rec for rec in new_records}
    events: list[tuple[dict, dict, str]] = []          # (insight, record, new|late|backfill|undated|scheduled)
    for r in sales:
        if not (r["last_extracted_at"] > since and r["type"] in brief_v2.CHANGE_TYPES):
            continue
        rec = records_by_id.get(str(r["origin_record_id"]))
        if rec is None:
            continue                                   # quote is in a record we already had: not a change
        reliable = not (rec["meta"] or {}).get("date_inferred")
        kind = brief_v2.classify_event(rec["occurred_at"], rec["created_at"], since, now, lookback, reliable)
        if kind != "seen":
            events.append((r, rec, kind))
    for r, _, kind in events:                          # late-recorded developments still count for prioritization
        if kind in ("new", "late"):
            views[deals[str(r["company_id"])]["name"]].developments += 1

    names = {t["owner_code"]: t["full_name"] for t in team}
    waits = list(waiting.values())
    max_rows = settings.brief_max_table_rows
    picked_waits = {code: brief_v2.pick_waiting(waits, code, max_rows) for code in FOUNDER_ORDER}
    sections = []
    full_sections = []
    for code in FOUNDER_ORDER:
        short, full_name = DISPLAY.get(code, (code, names.get(code, code)))
        shown, more = picked_waits[code]
        full_waits, _ = brief_v2.pick_waiting(waits, code, max_rows, full=True)

        def section(views, items, cadence, resurface, *, full=False):
            return brief_v2.build_section(
                code, full_name, short, views, items, [(m, m.context) for m in meetings if code in m.attendees], today,
                display, 0 if gate else hidden.get(code, 0), settings.brief_critical_ahead_days,
                settings.brief_in_talks_target, waiting=full_waits if full else shown,
                more_waiting=0 if full else more,
                left_waiting=[] if full else brief_v2.waiting_left_out(waits, code, shown), waiting_candidates=waiting_candidates,
                sheet_overdue_days=settings.brief_sheet_step_overdue_days, cadence=cadence, max_rows=max_rows,
                resurface=resurface, resurfaced_recently=resurfaced_recently, full=full)
        try:
            email_section = section(views, items, cadence, resurface)
            full_section = section(views, items, cadence, resurface, full=True)
        except Exception:
            # The 11/17 additions are extras. If one of them breaks on today's data, send the brief without them
            # rather than no brief: no Sheet dates, no time-based nudges, no quiet-deal batch for this founder.
            log.exception("brief section %s rebuilt without Sheet dates, nudges and the quiet-deal batch", code)
            plain = {name: replace(v, sheet_steps=[], held=0) for name, v in views.items()}
            email_section = section(plain, items_before_sheet, None, 0)
            full_section = section(plain, items_before_sheet, None, 0, full=True)
        sections.append(email_section)
        full_sections.append(full_section)

    ndl = [brief_v2.TodayRow(i.deal, views[i.deal].stage, "Due now", i.text, f"due {i.due:%b} {i.due.day}", "Nico DL",
                             i.link, i.id, i.source, f"insight:{i.id}", late=(today - i.due).days)
           for i in items if i.route == "NDL" and i.kind == "owed" and i.bucket in ("today", "overdue")]
    ndl += [brief_v2.TodayRow(v.deal, v.stage, "Reply needed", brief_v2.reply_text(v.unanswered),
                              f"received {v.unanswered.days}d ago", "Nico DL", v.unanswered.link, v.unanswered.item_id,
                              v.unanswered.source, v.unanswered.completion_ref)
            for v in views.values() if v.owner == "NDL" and v.unanswered and brief_v2.reply_label(v.unanswered) == "reply_needed"]
    for v in views.values():
        if v.owner == "NDL":
            ndl += _safely("a Sheet date for Nico DL", lambda: brief_v2.sheet_rows(
                v, today, settings.brief_sheet_step_overdue_days, "Nico DL (Sheet)")[0], [])
    full_ndl = brief_v2.sort_today(ndl)
    ndl = full_ndl[:brief.MAX_NDL]
    full_ndl_review = brief.VerificationNotes() if gate else None
    ndl_review = brief_review.verify_v2(
        sections, ndl, {d["name"]: key for key, d in deals.items()}, sources, gate,
        full_sections=full_sections, full_ndl=full_ndl, full_ndl_notes=full_ndl_review) if gate else None
    # Prep is written last, from the rows that survived the check above, so it never revives a closed action.
    for s in sections:
        s.meetings = [(m, prep or _safely("a meeting's prep line", lambda: brief_v2.meeting_prep(
            m, s, views.get(m.deal), today, checked=gate is not None), ""))
                      for m, prep in s.meetings]
    meeting_prep = {(s.code, m.at, m.title, m.deal): prep for s in sections for m, prep in s.meetings}
    for s in full_sections:
        s.meetings = [(m, meeting_prep.get((s.code, m.at, m.title, m.deal), prep)) for m, prep in s.meetings]
    for s in sections:
        brief_v2.cap_tables(s, max_rows)    # after the check, so rows that passed it fill the tables

    changes: list[brief_v2.ChangeRow] = []
    for ch in stage_changes:
        if str(ch["company_id"]) in excluded_clients:
            continue
        if ch["field"] == "created" and first_pipeline_run and ch["sync_run_id"] == first_pipeline_run["id"]:
            continue
        text = {"created": "New deal in the pipeline Sheet", "removed": "Removed from the pipeline Sheet"}.get(
            ch["field"], f"{'Stage' if ch['field'] == 'stage' else 'Owner'} changed in the Sheet: "
                         f"{ch['old_value']} → {ch['new_value']}")
        changes.append(brief_v2.ChangeRow(ch["name"], views[ch["name"]].rank if ch["name"] in views else None,
                                          text, "Sheet", None))
    full_change_candidates = list(changes)
    explained: set[tuple[str, str]] = set()
    per_deal: dict[str, int] = {}
    order = {"blocker": 0, "buying_signal": 1, "objection": 2, "commitment": 3, "next_step": 4, "need": 5}
    for r, rec, kind in sorted(events, key=lambda e: (e[2] != "new", order[e[0]["type"]])):
        if kind not in ("new", "late"):
            continue
        d = deals[str(r["company_id"])]
        explained.add((r["source"], r["unit_id"]))
        show_in_email = per_deal.get(d["name"], 0) == 0
        per_deal[d["name"]] = per_deal.get(d["name"], 0) + 1
        event = _event_day(rec, tz)
        q = " ".join(r["quote"].split()).lower()
        title_only = q in " ".join((rec["subject"] or "").split()).lower() and q not in " ".join((rec["body"] or "").split()).lower()
        frm = [x["address"] for x in (rec["participants"] or {}).get("from") or []]
        spk = (r["source"] if r["source"] != "gmail" else "notes" if brief_v2.is_automated(frm, None) else
               "bianca" if frm and all(domain(a) in internal for a in frm) else "customer")
        ikind = (brief_v2.item_kind(r["type"], r["due_date"], spk, r["quote"], side_for(r))
                 if r["type"] in ("commitment", "next_step") and r["owner_side"] == "bianca" else None)
        _, text = brief_v2.describe_change(r["type"], r["owner_side"], ikind, title_only, r["source"], r["text"],
                                           rec["subject"], event, spk)
        if gate and ikind == "owed" and not title_only:
            text = f"Commitment recorded: {brief_v2.first_sentence(r['text'], 120)}"
        change = brief_v2.ChangeRow(d["name"], d["stage_rank"], text,
                                          f"{SOURCE_LABEL.get(r['source'], r['source'])} · {event:%b} {event.day}",
                                          _link_for(r["source"], r["unit_id"], r["meta"]), kind, event,
                                          title_only=title_only, from_customer=spk == "customer")
        full_change_candidates.append(change)
        if show_in_email:
            changes.append(change)
    seen: set[tuple[str, str]] = set()
    for rec in reversed(new_records):  # plain facts only where nothing was extracted, dated the same way
        key, d = (rec["source"], rec["thread_id"]), deals.get(str(rec["company_id"]))
        if not d or key in explained or key in seen or rec["source"] not in ("gmail", "notes"):
            continue
        seen.add(key)
        kind = brief_v2.classify_event(rec["occurred_at"], rec["created_at"], since, now, lookback,
                                       not (rec["meta"] or {}).get("date_inferred"))
        if kind not in ("new", "late"):
            continue
        if rec["source"] == "gmail":
            senders = [x["address"] for x in (rec["participants"] or {}).get("from") or []]
            if not senders or any(domain(a) in internal for a in senders) or brief_v2.is_automated(senders, rec["subject"]):
                continue  # ours, or an out-of-office/notification: nobody replied
            company_id = str(rec["company_id"])
            other = brief_v2.reply_origin(senders, own_domains.get(company_id),
                                          {a for a, c in contact_company.items() if c == company_id})
            who = f"Email from {other} on this deal" if other else "Customer replied"
            text = f"{who} (nothing new extracted): {rec['subject'] or '(no subject)'}"
        else:
            other = None
            text = f"Meeting notes added (nothing new extracted): {rec['subject'] or '(no subject)'}"
        change = brief_v2.ChangeRow(d["name"], d["stage_rank"], text, SOURCE_LABEL[rec["source"]],
                                          _link_for(rec["source"], rec["thread_id"], rec["meta"]), kind,
                                          _event_day(rec, tz), title_only=True,
                                          from_customer=rec["source"] == "gmail" and not other)
        changes.append(change)
        full_change_candidates.append(change)
    every_change = changes
    changes = brief_v2.select_changes(changes, max_rows)
    full_changes = brief_v2.select_changes(full_change_candidates, max_rows, full=True)
    more_changes = len(every_change) - len(changes)
    left_changes = [c.deal for c in every_change if all(c is not shown for shown in changes)]
    backfill_events = [(r, rec) for r, rec, kind in events if kind == "backfill"]
    undated = sorted({deals[str(r["company_id"])]["name"] for r, _, kind in events if kind == "undated"})
    undated_events = sum(1 for _, _, kind in events if kind == "undated")
    backfill = None
    if backfill_events:
        dates = sorted(_event_day(rec, tz) for _, rec in backfill_events)
        backfill = (f"Not shown as new: {len(backfill_events)} older development(s) newly recorded "
                    f"(events from {dates[0]:%b} {dates[0].day} to {dates[-1]:%b} {dates[-1].day}, "
                    f"more than {lookback} days before the last brief).")
    if undated_events:
        from_notes = all(rec["source"] == "notes" for _, rec, kind in events if kind == "undated")
        backfill = (backfill + " " if backfill else "") + brief_v2.undated_note(undated_events, undated, from_notes)

    coverage, nico_gap = source_coverage(settings.brief_connected_mailboxes)
    labels = brief_v2.completable(sections + full_sections, full_ndl)
    completion_urls = {ref: actions.link(ref, *label) for ref, label in labels.items()} \
        if settings.brief_action_secret else {}
    action_url = completion_urls.__getitem__ if settings.brief_action_secret else None
    client = None if gate else _claude()   # verified builds keep wording stable: deterministic cut only
    display = prepare_table_text(chain(brief_v2.table_text_fields(sections, ndl, changes),
                                       brief_v2.table_text_fields(full_sections, full_ndl, full_changes)),
                                 client, settings.anthropic_model)
    brief_id = uuid4()
    brief_url = None if dry_run else f"{settings.public_base_url.rstrip('/')}/review/app?tab=daily-brief&brief={brief_id}"
    html_body = brief_v2.render(sections, ndl, changes, today, len(deals), coverage, nico_gap,
                                backfill, action_url, ndl_review, display=display, more_changes=more_changes,
                                left_changes=left_changes, hub_url=brief_url)
    full_backfill = backfill
    if undated_events:
        full_undated = brief_v2.undated_note(undated_events, undated, from_notes, full=True)
        full_backfill = backfill.replace(brief_v2.undated_note(undated_events, undated, from_notes), full_undated)
    full_html = brief_v2.render(full_sections, full_ndl, full_changes, today, len(deals), coverage,
                                nico_gap, full_backfill, action_url, full_ndl_review,
                                display=display, full=True)
    text_body = brief_v2.plain_text(sections, today, ndl_review, display=display, hub_url=brief_url)
    subj = brief_v2.subject(sections, today)
    to = settings.brief_to or [t["email"] for t in team if t["receives_brief"]]
    payload = brief_v2.to_payload(sections, ndl, changes)
    full_payload = brief_v2.to_payload(full_sections, full_ndl, full_changes)
    if gate:
        payload["verification"] = gate.audit
        payload["ndl_verification"] = ndl_review.sections()
    payload["change_audit"] = [{"deal": deals[str(r["company_id"])]["name"], "type": r["type"], "text": r["text"],
                                "event": _event_day(rec, tz).isoformat(),
                                "stored": rec["created_at"].astimezone(tz).isoformat(), "class": kind}
                               for r, rec, kind in events]
    payload["more_changes"] = more_changes
    payload["change_cutoff"] = since.astimezone(tz).isoformat()
    log.info("brief v2 built for %s: items=%s changes=%s dry_run=%s", today, len(items), len(changes), dry_run)
    response = {"subject": subj, "html": html_body, "text": text_body, "to": ",".join(to), "for_date": today.isoformat(),
                "candidates": len(items), "dry_run": dry_run, "version": "v2", "payload": json.loads(_dumps(payload)),
                "brief_id": str(brief_id), "brief_url": brief_url, "full_html": full_html,
                "full_payload": json.loads(_dumps(full_payload))}
    return _finish(workspace_id, today, payload, to, response, dry_run, gate, pipeline_sync_run_id)

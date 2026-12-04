"""Persistent founder review queue and recoverable, explicit Sheet approvals.

The queue consumes stable source-content identities, not brief dates or insight UUIDs.
No generated suggestion writes to Google until an authenticated founder approves it.
"""

from __future__ import annotations

import hashlib
import json
import re
import anthropic
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from time import monotonic
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg.errors import UniqueViolation

from app import db, review_selection
from app.config import settings
from app.extractor import SALES_SCOPES
from app.pipeline import PipelineRow, TRACKED_FIELDS, is_excluded_sales_status, normalize_name, parse_stage
from app.review_sheets import SheetsClient, SheetConflict, SheetError, SheetWorkingClient, SheetWriteUncertain
from app.review_identity import REVIEW_ACTORS
from app.review_content import (
    Content, answered_email_asks, approved_lineage, is_email_ask, is_waiting_on_them, proposal_content, reviewed_content,
    review_next_step_bullets, source_id, source_version, validate_lineage,
)


class ReviewConflict(ValueError):
    """A reviewed version changed, or another decision already owns the update."""


class ReviewNotFound(ValueError):
    """The requested proposal does not belong to this workspace."""


class ReviewUnavailable(RuntimeError):
    """The service cannot confirm a write. Pending intent remains available for recovery."""


SOURCE_NAMES = {"gmail": "Email", "notes": "Meeting notes", "calendar": "Calendar"}
CONTEXT_NAMES = {"need": "Customer need", "buying_signal": "Buying signal", "objection": "Objection",
                 "blocker": "Blocker"}
_BULLET = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+)")
MAX_CELL_CHARS = 45_000
ROUTING_VERSION = 1
ACTION_TYPES = {"commitment", "next_step", "blocker"}
CONTEXT_TYPES = {"need", "buying_signal", "objection"}
OUTSIDE_SALES_PIPELINE = "This update is outside the sales pipeline."


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _stamp(value: Any) -> str:
    return value.isoformat() if isinstance(value, (date, datetime)) else str(value or "")


def _squash(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def _cell(value: Any) -> str:
    return "" if value is None else str(value)


def _same_cells(a: dict, b: dict) -> bool:
    # Pipeline ingestion strips outer whitespace. Compare its view without discarding the live Sheet's bytes.
    return all(_cell(a.get(k)).strip() == _cell(b.get(k)).strip() for k in ("lastProgress", "nextStep", "clientContext"))


def _cells(last_progress: Any, next_step: Any, client_context: Any = "") -> dict:
    return {"lastProgress": _cell(last_progress), "nextStep": _cell(next_step),
            "clientContext": _cell(client_context)}


def clean_bullets(bullets: list[str], *, allow_empty: bool = False) -> list[str]:
    if not isinstance(bullets, list) or (not bullets and not allow_empty) or len(bullets) > 200:
        raise ValueError("Provide between 1 and 200 nonempty bullets.")
    clean = []
    for bullet in bullets:
        if not isinstance(bullet, str) or not bullet.strip():
            raise ValueError("Every bullet must contain text.")
        if "\n" in bullet or "\r" in bullet:
            raise ValueError("Use one bullet per line.")
        text = _BULLET.sub("", bullet.strip()).strip()
        if not text or "\x00" in text or len(text) > 4_000:
            raise ValueError("Every bullet must contain valid text.")
        clean.append(text)
    if len("\n".join("- " + x for x in clean)) > MAX_CELL_CHARS:
        raise ValueError("The proposed update is too long for one Sheet cell. Shorten the bullets.")
    return clean


def _review_next_steps(proposal: dict, dated_source_ids: frozenset[str]) -> list[str]:
    original = proposal["next_step_bullets"]
    formatted = review_next_step_bullets(proposal, dated_source_ids)
    if formatted != original:
        try:
            clean_bullets(list(dict.fromkeys(formatted)), allow_empty=True)
        except ValueError:
            # The display format adds characters near the existing Sheet limits.
            return original
    return formatted


def _source_key(version: dict) -> tuple:
    return version["source"], version["external_id"], version["version"]


def _dated_source_ids(records: Iterable[dict]) -> frozenset[str]:
    return frozenset(source_id(record) for record in records
                     if record.get("occurred_at") and not (record.get("meta") or {}).get("date_inferred"))


def _workspace_dated_source_ids(conn, workspace_id, proposals: list[dict]) -> frozenset[str]:
    record_ids = set()
    for proposal in proposals:
        if (proposal["status"] != "pending" or proposal.get("lineage_version") != 1
                or proposal.get("routing_version") != ROUTING_VERSION or not proposal.get("next_step_bullets")):
            continue
        for source in proposal.get("sources") or []:
            record_id = source.get("recordId") if isinstance(source, dict) else None
            if isinstance(record_id, str):
                try:
                    record_ids.add(UUID(record_id))
                except ValueError:
                    continue
    if not record_ids:
        return frozenset()
    return _dated_source_ids(conn.execute(
        "select source, external_id, content_hash, occurred_at, subject, meta from source_records"
        " where workspace_id = %s and id = any(%s)", (workspace_id, list(record_ids))))


def _instant(value: Any) -> datetime | None:
    """Source timestamps are UTC instants; an unknown initial date cannot prove recency."""
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _in_bootstrap_window(record: dict, state: dict) -> bool:
    occurred = _instant(record.get("occurred_at"))
    return occurred is not None and state["bootstrap_cutoff"] <= occurred <= state["initialized_at"]


def _cycle(conn, workspace_id, *, force: bool) -> tuple[dict, bool]:
    """Persist one initial source boundary and one resumable cycle per workspace day."""
    clock = conn.execute("select now() as now, timezone from workspaces where id = %s", (workspace_id,)).fetchone()
    if not clock:
        raise ReviewUnavailable("The review workspace is unavailable.")
    now = _instant(clock["now"])
    today = now.astimezone(ZoneInfo(clock["timezone"])).date()
    state = conn.execute("select * from review_queue_state where workspace_id = %s for update", (workspace_id,)).fetchone()
    if state is None:
        state = conn.execute(
            "insert into review_queue_state (workspace_id, initialized_at, bootstrap_cutoff, cycle_for_date, cycle_started_at)"
            " values (%s, %s, %s, %s, %s) returning *",
            (workspace_id, now, now - timedelta(days=14), today, now)).fetchone()
        # Snapshot every existing source version, even if unclassified or unlinked.
        # These exclusions are not approvals and never consume a future changed version.
        records = conn.execute(
            "select source, external_id, content_hash, occurred_at, subject, meta, created_at"
            " from source_records where workspace_id = %s and created_at <= %s", (workspace_id, now)).fetchall()
        excluded = []
        for record in records:
            if not _in_bootstrap_window(record, state):
                version = source_version(record)
                excluded.append({**version, "reason": "undated" if _instant(record.get("occurred_at")) is None
                                 else "outside_initial_window"})
        if excluded:
            conn.execute(
                "insert into review_bootstrap_exclusions (workspace_id, source, external_id, version, reason)"
                " select %s, item.source, item.external_id, item.version, item.reason"
                " from jsonb_to_recordset(%s) as item(source text, external_id text, version text, reason text)"
                " on conflict do nothing", (workspace_id, Jsonb(excluded)))
        return state, False
    if state["cycle_completed_at"] is None:
        return state, False  # Batch continuations must drain even across midnight.
    if not force and state["last_completed_on"] is not None and state["last_completed_on"] >= today:
        return state, True
    state = conn.execute(
        "update review_queue_state set cycle_for_date = %s, cycle_started_at = %s, cycle_completed_at = null"
        " where workspace_id = %s returning *", (today, now, workspace_id)).fetchone()
    return state, False


def _cycle_info(state: dict) -> dict:
    return {"forDate": state["cycle_for_date"].isoformat(),
            "bootstrap": {"initializedAt": _stamp(state["initialized_at"]),
                          "cutoff": _stamp(state["bootstrap_cutoff"]), "days": 14,
                          "completed": bool(state["bootstrap_completed"])}}


def _proposal_data(row: dict) -> dict:
    return {"id": str(row["id"]), "company": row["company_name"], "owner": row.get("owner_code") or "",
            "stage": row.get("stage") or "", "country": row.get("country") or "",
            "nextStepBullets": row.get("next_step_bullets") or [],
            "clientContextBullets": row.get("client_context_bullets") or [], "sources": row["sources"],
            "routingVersion": row.get("routing_version", 0),
            "lineageVersion": row.get("lineage_version", 0),
            "bulletLineage": row.get("bullet_lineage") or {"nextStep": [], "clientContext": []},
            "lastProgress": row["snapshot_last_progress"], "nextStep": row["snapshot_next_step"],
            "clientContext": _cell(row.get("snapshot_client_context")),
            "revision": row["revision"], "status": row["status"],
            **({"supportingDetails": _supporting_details(row["selection_snapshot"])}
               if row.get("selection_snapshot") else {})}


def _supporting_details(snapshot: dict) -> dict:
    """Disclosure only: these bullets never enter the approval payload."""
    content = snapshot["candidates"]
    keys = review_selection.candidate_keys(content)
    selected = snapshot["selection"]
    return {destination: [text for key, text in zip(keys[destination], content[index])
                          if key not in selected[destination]]
            for index, destination in enumerate(("nextStep", "clientContext"))}


def _card_limit(name: str) -> int | None:
    value = getattr(settings, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _answered_asks(conn, workspace_id, company_id, insights: list[dict], cutoff) -> frozenset[str]:
    """Emailed asks on this card that Bianca already answered in the same thread (see `answered_email_asks`).

    Only mail and brief Done clicks stored by `cutoff` - the start of the review cycle that built the card -
    are read, so the approval re-check sees exactly what the build saw. Without a cutoff the queue's current
    cycle start is used.
    """
    origins = [i["origin_record_id"] for i in insights if is_email_ask(i)]
    if not origins:
        return frozenset()
    if cutoff is None:
        state = conn.execute("select cycle_started_at from review_queue_state where workspace_id = %s",
                             (workspace_id,)).fetchone()
        cutoff = state["cycle_started_at"] if state else None
        if cutoff is None:
            return frozenset()
    messages = conn.execute(
        "select id, thread_id, occurred_at, subject, participants from source_records where workspace_id = %s"
        " and company_id = %s and source = 'gmail' and status = 'classified'"
        " and classification->>'is_commercial' = 'true' and occurred_at is not null and created_at <= %s"
        " and thread_id in (select thread_id from source_records where workspace_id = %s and id = any(%s::uuid[])"
        " and source = 'gmail' and thread_id is not null) order by occurred_at, id",
        (workspace_id, company_id, cutoff, workspace_id, origins)).fetchall()
    threads = sorted({m["thread_id"] for m in messages})
    if not threads:
        return frozenset()
    workspace = conn.execute("select internal_domains from workspaces where id = %s", (workspace_id,)).fetchone()
    internal = frozenset({d.lower() for d in (workspace or {}).get("internal_domains") or []}
                         | {d.lower() for d in getattr(settings, "project_team_domains", None) or []})
    # As in the brief: an email whose extracted items are all outside sales is not an answer to a sales ask.
    scopes: dict[str, set] = {}
    for row in conn.execute("select origin_record_id, action_scope from insights where workspace_id = %s"
                            " and origin_record_id = any(%s::uuid[])", (workspace_id, [m["id"] for m in messages])):
        scopes.setdefault(str(row["origin_record_id"]), set()).add(row["action_scope"])
    not_sales = frozenset(record_id for record_id, found in scopes.items() if not found & set(SALES_SCOPES))
    # A founder's "Mark as complete" on the thread in the brief; an Undo after it reopens the ask.
    # The table arrives with the brief's migrations; a workspace without it simply has no such clicks.
    done = {}
    if conn.execute("select to_regclass('brief_actions') as found").fetchone()["found"] is not None:
        done = {row["ref"]: row["created_at"] for row in conn.execute(
            "select distinct on (ref) ref, action, created_at from brief_actions where workspace_id = %s"
            " and kind = 'thread' and ref = any(%s::text[]) and created_at <= %s order by ref, created_at desc",
            (workspace_id, threads, cutoff)) if row["action"] == "done"}
    return answered_email_asks(insights, messages, internal, thread_done=done, not_sales=not_sales)


def _current_content(conn, workspace_id, deal: dict, records: list[dict], *,
                     cutoff=None, uncapped: bool = False) -> tuple[Content, list[dict]]:
    """Current card content, plus the versions of every source the card accounts for.

    The versions include sources whose only bullets fell outside the card limits, so a decision retires them too.
    `cutoff` is the review cycle start the build is working from; the approval re-check leaves it out and
    reads the same value from the queue state.
    """
    insights = conn.execute(
        "select * from insights where workspace_id = %s and company_id = %s and opportunity_id = %s"
        " and source_record_ids && %s::uuid[] order by id",
        (workspace_id, deal["company_id"], deal["opportunity_id"], [r["id"] for r in records]),
    ).fetchall() if records else []
    answered = _answered_asks(conn, workspace_id, deal["company_id"], insights, cutoff)
    content, retired = reviewed_content(records, insights,
                                        max_next_steps=None if uncapped else _card_limit("review_max_next_steps"),
                                        max_context=None if uncapped else _card_limit("review_max_context"), answered=answered)
    return content, sorted(_content_versions(content[2]) + retired, key=_source_key)


def _content_versions(sources: list[dict]) -> list[dict]:
    return sorted(({"source": s["source"], "external_id": s["externalId"], "version": s["version"]}
                   for s in sources), key=_source_key)


def _priority_enabled() -> bool:
    return bool(getattr(settings, "review_priority_selection_enabled", False))


def _priority_active(conn) -> bool:
    """Priority selection also needs its optional migration (021_review_priority_selection).

    The setting defaults to on. A deployment that has not applied the migration must keep the
    legacy source-level path: otherwise every build fails on the missing cache table and every
    decision on an existing card is refused as "predates priority selection".
    """
    if not _priority_enabled():
        return False
    migrated = conn.execute("select to_regclass('review_selection_cache') as found").fetchone()
    return bool(migrated and migrated["found"] is not None)


def _require_safe_legacy_build(conn, workspace_id) -> None:
    """Disabling a deployed selector must not revive or retire candidate-level work."""
    if _priority_enabled():
        return
    migrated = conn.execute("select to_regclass('review_selection_cache') as found").fetchone()
    if not migrated or migrated["found"] is None:
        return  # The compatibility path also runs before the optional migration.
    used = conn.execute(
        "select exists(select 1 from review_candidate_receipts where workspace_id = %s)"
        " or exists(select 1 from review_proposals where workspace_id = %s and selection_snapshot is not null"
        " and status in ('pending', 'applying')) as started", (workspace_id, workspace_id)).fetchone()
    if used and used["started"]:
        raise ReviewUnavailable("Priority review is already in use. Re-enable priority selection before rebuilding.")


def _priority_deal(deal: dict) -> dict:
    """The same facts at build and approval, independent of database column aliases."""
    return {"company_name": deal.get("company_name"), "owner_code": deal.get("owner_code"),
            "stage": deal.get("current_stage", deal.get("stage")), "country": deal.get("country"),
            "last_progress": deal.get("snapshot_last_progress", deal.get("last_progress", "")),
            "next_step": deal.get("snapshot_next_step", deal.get("next_step", "")),
            "client_context": deal.get("snapshot_client_context", deal.get("client_context", ""))}


def _unreviewed_candidates(conn, workspace_id, company_id, content: Content) -> Content:
    receipts = [row["candidate_key"] for row in conn.execute(
        "select candidate_key from review_candidate_receipts where workspace_id = %s and company_id = %s",
        (workspace_id, company_id))]
    return review_selection.filter_reviewed(content, receipts)


def _select_priorities(content: Content, deal: dict, as_of: str) -> tuple[Content, dict]:
    if settings.anthropic_api_key is None:
        raise ReviewUnavailable("Priority selection requires the configured model connection. The queue was not changed.")
    headers = {"anthropic-workspace-id": settings.anthropic_workspace_id} if settings.anthropic_workspace_id else None
    try:
        with anthropic.Anthropic(api_key=settings.anthropic_api_key.get_secret_value(), default_headers=headers,
                                 timeout=45, max_retries=0) as client:
            return review_selection.select(client, settings.anthropic_model, content, deal, as_of)
    except (anthropic.APIError, ValueError, review_selection.SelectionError) as exc:
        # Never publish a broad fallback or expose source text/model responses in the error.
        raise ReviewUnavailable("Priority selection could not be verified. Retry the review build.") from exc


def _priority_content(conn, workspace_id, deal: dict, records: list[dict], state: dict,
                      budget: list[int], deadline: float) -> tuple[Content, list[dict], dict] | None:
    full, observed = _current_content(conn, workspace_id, deal, records,
                                      cutoff=state["cycle_started_at"], uncapped=True)
    candidates = _unreviewed_candidates(conn, workspace_id, deal["company_id"], full)
    facts = _priority_deal(deal)
    as_of = state["cycle_for_date"].isoformat()
    digest = review_selection.fingerprint(candidates, facts, as_of)
    cached = conn.execute(
        "select input_fingerprint, snapshot from review_selection_cache where workspace_id = %s and company_id = %s",
        (workspace_id, deal["company_id"])).fetchone()
    if cached and cached["input_fingerprint"] == digest:
        snapshot = cached["snapshot"]
        try:
            if snapshot["selection"]["fingerprint"] != digest:
                raise ValueError("Cached selection fingerprint mismatch")
            selected = review_selection.apply_selection(candidates, snapshot["selection"])
        except (KeyError, ValueError, review_selection.SelectionError) as exc:
            raise ReviewUnavailable("The stored priority selection needs to be rebuilt.") from exc
        return selected, observed, snapshot
    if candidates[0] or candidates[1]:
        if budget[0] <= 0 or monotonic() >= deadline:
            return None
        budget[0] -= 1  # Empty selections count too; cached results let later batches advance.
        selected, selection = _select_priorities(candidates, facts, as_of)
        if selection.get("fingerprint") != digest:
            raise ReviewUnavailable("Priority selection did not match the reviewed evidence.")
    else:
        selection = {"version": review_selection.VERSION, "fingerprint": digest, "nextStep": [], "clientContext": []}
        selected = review_selection.apply_selection(candidates, selection)
    snapshot = {"asOf": as_of, "selection": selection, "candidates": list(candidates)}
    conn.execute(
        "insert into review_selection_cache (workspace_id, company_id, input_fingerprint, snapshot) values (%s, %s, %s, %s)"
        " on conflict (workspace_id, company_id) do update set input_fingerprint = excluded.input_fingerprint,"
        " snapshot = excluded.snapshot, updated_at = now()",
        (workspace_id, deal["company_id"], digest, Jsonb(snapshot)))
    return selected, observed, snapshot


def build_proposals(conn, workspace_id, *, force: bool = False) -> dict:
    """Resume today's bounded build; only the initial import has a 14-day window."""
    # Do not start another 45-second model request after the first minute. This
    # leaves time to return/commit within the existing 120-second workflow request.
    selection_deadline = monotonic() + 60
    conn.row_factory = dict_row
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"review-build:{workspace_id}",))
    _require_safe_legacy_build(conn, workspace_id)
    state, skip = _cycle(conn, workspace_id, force=force)
    counts = {"created": 0, "updated": 0, "unchanged": 0, "applying": 0, "remaining": 0}
    if skip:
        return {**counts, "done": True, "skipped": True, **_cycle_info(state)}
    deals = conn.execute(
        "select o.id as opportunity_id, o.company_id, c.name as company_name, o.owner_code, o.stage, c.country,"
        " o.last_progress, o.next_step, o.client_context from opportunities o join companies c on c.id = o.company_id"
        " where o.workspace_id = %s and o.removed_at is null order by c.name", (workspace_id,)).fetchall()
    receipts = {_source_key(r) + (str(r["company_id"]),) for r in conn.execute(
        "select company_id, source, external_id, version from review_source_receipts where workspace_id = %s", (workspace_id,))}
    exclusions = {_source_key(r) for r in conn.execute(
        "select source, external_id, version from review_bootstrap_exclusions where workspace_id = %s", (workspace_id,))}
    limit = max(1, settings.review_build_batch)
    priority = _priority_active(conn)
    selection_budget = [min(limit, max(1, getattr(settings, "review_selection_batch", 2)))]
    for deal in deals:
        existing = conn.execute(
            "select * from review_proposals where workspace_id = %s and company_id = %s"
            " and status in ('pending', 'applying') for update", (workspace_id, deal["company_id"])).fetchone()
        if is_excluded_sales_status(deal["stage"]):
            if existing and existing["status"] == "pending":
                if counts["created"] + counts["updated"] >= limit:
                    counts["remaining"] += 1
                    continue
                _supersede_pending(conn, existing["id"])
                counts["updated"] += 1
            continue
        if existing and existing["status"] == "applying":
            counts["applying"] += 1
            continue
        records = conn.execute(
            "select * from source_records where workspace_id = %s and company_id = %s and status = 'classified'"
            " and classification->>'is_commercial' = 'true' and created_at <= %s"
            " order by occurred_at nulls last, source, external_id",
            (workspace_id, deal["company_id"], state["cycle_started_at"])).fetchall()
        records = [r for r in records
                   if _source_key(source_version(r)) not in exclusions
                   and _source_key(source_version(r)) + (str(deal["company_id"]),) not in receipts
                   and (state["bootstrap_completed"] or _in_bootstrap_window(r, state))]
        # Re-extraction can change an insight's scope without changing its source version.
        snapshot = None
        if priority:
            result = _priority_content(conn, workspace_id, deal, records, state, selection_budget, selection_deadline)
            if result is None:
                counts["remaining"] += 1
                continue
            (next_steps, context, sources, lineage), observed, snapshot = result
            versions = _content_versions(sources)
        else:
            (next_steps, context, sources, lineage), versions = _current_content(
                conn, workspace_id, deal, records, cutoff=state["cycle_started_at"])
            observed = versions
        if not existing and not (next_steps or context):
            counts["unchanged"] += 1
            continue
        baseline = _cells(deal["last_progress"], deal["next_step"], deal.get("client_context"))
        data = {"company_name": deal["company_name"], "owner_code": deal["owner_code"], "stage": deal["stage"],
                "country": deal["country"], "bullets": next_steps + context, "sources": sources, "source_versions": versions,
                "next_step_bullets": next_steps, "client_context_bullets": context, "routing_version": ROUTING_VERSION,
                "snapshot_last_progress": baseline["lastProgress"], "snapshot_next_step": baseline["nextStep"],
                "snapshot_client_context": baseline["clientContext"], "observed_source_versions": observed,
                "bullet_lineage": lineage, "lineage_version": 1}
        if priority or (existing and existing.get("selection_snapshot")):
            data["selection_snapshot"] = snapshot
        if existing and (next_steps or context) and all(existing.get(k) == value for k, value in data.items()):
            counts["unchanged"] += 1
            continue
        if counts["created"] + counts["updated"] >= limit:
            counts["remaining"] += 1
            continue
        if not (next_steps or context):
            _supersede_pending(conn, existing["id"])
            counts["updated"] += 1
            continue
        if existing:
            conn.execute(
                "update review_proposals set company_name = %s, owner_code = %s, stage = %s, country = %s,"
                " bullets = %s, sources = %s, source_versions = %s, snapshot_last_progress = %s,"
                " snapshot_next_step = %s, snapshot_client_context = %s, next_step_bullets = %s,"
                " client_context_bullets = %s, routing_version = %s, observed_source_versions = %s,"
                " bullet_lineage = %s, lineage_version = %s"
                + (", selection_snapshot = %s" if priority else ", selection_snapshot = null"
                   if existing.get("selection_snapshot") else "")
                + ", revision = revision + 1 where id = %s",
                (data["company_name"], data["owner_code"], data["stage"], data["country"], Jsonb(next_steps + context), Jsonb(sources),
                 Jsonb(versions), baseline["lastProgress"], baseline["nextStep"], baseline["clientContext"],
                 Jsonb(next_steps), Jsonb(context), ROUTING_VERSION, Jsonb(observed), Jsonb(lineage), 1)
                + ((Jsonb(snapshot),) if priority else ()) + (existing["id"],))
            counts["updated"] += 1
        else:
            conn.execute(
                "insert into review_proposals (workspace_id, company_id, opportunity_id, company_name, owner_code,"
                " stage, country, bullets, sources, source_versions, snapshot_last_progress, snapshot_next_step,"
                " snapshot_client_context, next_step_bullets, client_context_bullets, routing_version,"
                " observed_source_versions, bullet_lineage, lineage_version"
                + (", selection_snapshot" if priority else "")
                + ") values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s"
                + (", %s" if priority else "") + ")",
                (workspace_id, deal["company_id"], deal["opportunity_id"], data["company_name"], data["owner_code"],
                 data["stage"], data["country"], Jsonb(next_steps + context), Jsonb(sources), Jsonb(versions),
                 baseline["lastProgress"], baseline["nextStep"], baseline["clientContext"],
                 Jsonb(next_steps), Jsonb(context), ROUTING_VERSION, Jsonb(observed), Jsonb(lineage), 1)
                + ((Jsonb(snapshot),) if priority else ()))
            counts["created"] += 1
    done = counts["remaining"] == 0
    if done:
        state = conn.execute(
            "update review_queue_state set cycle_completed_at = now(), last_completed_on = cycle_for_date,"
            " bootstrap_completed = true where workspace_id = %s returning *", (workspace_id,)).fetchone()
    return {**counts, "done": done, "skipped": False, **_cycle_info(state)}


def _supersede_pending(conn, proposal_id) -> None:
    conn.execute("update review_proposals set status = 'superseded', revision = revision + 1"
                 " where id = %s and status = 'pending'", (proposal_id,))


def _activity(row: dict, company: str) -> dict:
    return {"id": str(row["id"]), "proposalId": str(row["proposal_id"]), "company": company,
            "kind": "approved" if row["action"] == "approve" else "ignored", "edited": row["edited"],
            "actor": row["actor"], "at": _stamp(row.get("completed_at") or row["created_at"]),
            "before": row["before_cells"], "after": row["after_cells"],
            "mirror_refreshed": row.get("mirror_refreshed"),
            "lineageVersion": row.get("lineage_version", 0),
            "bulletLineage": row.get("bullet_lineage") or {"nextStep": [], "clientContext": []}}


def workspace_view(conn, workspace_id) -> dict:
    conn.row_factory = dict_row
    try:
        statuses = SheetsClient().read_company_statuses()
    except SheetError as exc:
        raise ReviewUnavailable("Current sales status could not be confirmed from the Sheet. Refresh to try again.") from exc
    live_sales = {name for name, stage in statuses.items() if stage is not None and not is_excluded_sales_status(stage)}
    eligible = [r for r in conn.execute(
        "select o.*, c.name, c.normalized_name, (select count(*) from review_proposals p where p.workspace_id = o.workspace_id"
        " and p.opportunity_id = o.id and p.status = 'approved') as approved from opportunities o"
        " join companies c on c.id = o.company_id where o.workspace_id = %s"
        " and (c.normalized_name = any(%s) or (o.removed_at is not null and c.normalized_name <> all(%s)))"
        " order by c.name", (workspace_id, sorted(live_sales), sorted(statuses))) if not is_excluded_sales_status(r["stage"])]
    eligible_ids = [r["id"] for r in eligible if r["normalized_name"] in live_sales]
    historical_ids = [r["id"] for r in eligible]
    proposals = []
    proposal_rows = conn.execute(
        "select p.* from review_proposals p join opportunities o on o.id = p.opportunity_id"
        " where p.workspace_id = %s and p.opportunity_id = any(%s) and p.status in ('pending', 'applying')"
        " and (o.removed_at is null or p.status = 'applying') order by p.company_name",
        (workspace_id, eligible_ids)).fetchall()
    dated_source_ids = _workspace_dated_source_ids(conn, workspace_id, proposal_rows)
    for row in proposal_rows:
        item = _proposal_data(row)
        if row["status"] == "applying":
            intent = conn.execute(
                "select idempotency_key, revision, next_step_bullets, client_context_bullets, routing_version,"
                " sheet_target, error, bullet_lineage, lineage_version, proposal_id, request_hash"
                " from review_decisions where workspace_id = %s"
                " and proposal_id = %s and status = 'applying'", (workspace_id, row["id"])).fetchone()
            if intent and row.get("routing_version") == ROUTING_VERSION and intent.get("routing_version") == ROUTING_VERSION:
                item["nextStepBullets"] = intent["next_step_bullets"]
                item["clientContextBullets"] = intent["client_context_bullets"]
                item["bulletLineage"] = intent.get("bullet_lineage") or {"nextStep": [], "clientContext": []}
                item["lineageVersion"] = intent.get("lineage_version", 0)
                if _target_is_pinned(intent.get("sheet_target")) and intent["sheet_target"] == _sheet_target():
                    item["retry"] = {"idempotency_key": intent["idempotency_key"], "revision": intent["revision"],
                                     "next_step_bullets": intent["next_step_bullets"],
                                     "client_context_bullets": intent["client_context_bullets"]}
                    if _saved_next_step_mode(intent) == "append":
                        # Older pages ignore this field; their retry is then refused, never applied as a replace.
                        item["retry"]["next_step_mode"] = "append"
                    item["error"] = intent.get("error") or "Sheet update awaiting confirmation. Retry the same approval."
                else:
                    item["error"] = "The saved approval targets a different Sheet configuration. An operator must reconcile it before retrying."
            else:
                item["error"] = "This approval predates column routing. An operator must reconcile its original Sheet write before it can be reviewed again."
        elif row.get("routing_version") != ROUTING_VERSION:
            item["error"] = "This proposal predates column routing. Rebuild the review queue before deciding."
        if row["status"] == "pending":
            if row.get("lineage_version") != 1:
                item["error"] = "This proposal predates source lineage. Rebuild the review queue before deciding."
            elif row.get("routing_version") == ROUTING_VERSION:
                formatted = _review_next_steps(row, dated_source_ids)
                if formatted != item["nextStepBullets"]:
                    item["reviewNextStepBullets"] = formatted
                # H-10: the agenda lists cards that are only waiting on the customer below the ones needing action.
                waiting = is_waiting_on_them(row.get("bullet_lineage"))
                if waiting is not None:
                    item["waiting"] = waiting
        proposals.append(item)
    rows = [{"id": str(r["id"]), "company": r["name"], "owner": r["owner_code"] or "", "stage": r["stage"] or "",
             "lastProgress": _cell(r["last_progress"]), "nextStep": _cell(r["next_step"]),
             "clientContext": _cell(r.get("client_context")), "revision": r["approved"],
             "lastSyncedAt": _stamp(r.get("last_seen_at"))} for r in eligible if r["removed_at"] is None]
    activity = [_activity(r, r["company_name"]) for r in conn.execute(
        "select d.*, p.company_name from review_decisions d join review_proposals p on p.id = d.proposal_id"
        " where d.workspace_id = %s and p.opportunity_id = any(%s) and d.status = 'succeeded'"
        " order by d.completed_at desc limit 200", (workspace_id, historical_ids))]
    target = _sheet_target()
    sheet_url = None
    if _target_is_pinned(target):
        sheet_url = (f"https://docs.google.com/spreadsheets/d/{target['spreadsheet_id']}/edit"
                     f"?gid={target['sheet_id']}#gid={target['sheet_id']}")
    return {"proposals": proposals, "rows": rows, "activity": activity, "sheetUrl": sheet_url,
            "routingVersion": ROUTING_VERSION, "clientContextMode": settings.review_client_context_mode,
            "statusOptions": status_options(statuses),
            "owners": [{"code": "RG", "name": "Ramiro"}, {"code": "NC", "name": "Nico"}, {"code": "NDL", "name": "Nico"}, {"code": "MG", "name": "Matias"}]}


def status_options(statuses: dict[str, str | None]) -> list[str]:
    """The statuses a founder may choose: exactly the labels already used in the Sheet's Status column."""
    return sorted({status.strip() for status in statuses.values() if isinstance(status, str) and status.strip()})


def change_status(workspace_id, row_id: str, actor: str, expected_status: str, new_status: str) -> dict:
    """A founder's explicit Status change for one pipeline company. Writes that one Sheet cell and nothing else."""
    if actor not in REVIEW_ACTORS:
        raise ValueError("A valid reviewer is required.")
    if not isinstance(expected_status, str) or not isinstance(new_status, str) or not new_status.strip():
        raise ValueError("Choose a status.")
    new_status = new_status.strip()
    with db.connect() as conn:
        conn.row_factory = dict_row
        lookup = ("select o.*, c.name, c.country from opportunities o join companies c on c.id = o.company_id"
                  " where o.workspace_id = %s and o.id::text = %s")
        row = conn.execute(lookup, (workspace_id, row_id)).fetchone()
        if not row or row["removed_at"] is not None:
            raise ReviewNotFound("This company is not in the active Pipeline sheet.")
        conn.commit()  # hold no database lock while the Sheet is read and written
        try:
            sheets = SheetsClient()
            options = status_options(sheets.read_company_statuses())
            if new_status not in options:
                raise ValueError("Choose one of the statuses already used in the Pipeline sheet.")
            live = sheets.set_status(row["name"], expected_status, new_status)
        except SheetConflict as exc:
            raise ReviewConflict(str(exc)) from exc
        except SheetWriteUncertain as exc:
            raise ReviewUnavailable(str(exc)) from exc
        except SheetError as exc:
            raise ReviewUnavailable("The Sheet could not be reached. Refresh to check the Status before trying again.") from exc
        # The Sheet now holds the new status. Bring the pipeline cache in step unless a sync moved it meanwhile.
        company = row["name"]
        row = conn.execute(lookup + " for update of o", (workspace_id, row_id)).fetchone() or {"name": company}
        previous = _cell(row.get("stage"))
        mirror_refreshed = (row.get("id") is not None and row.get("removed_at") is None
                            and previous.strip() in (expected_status.strip(), new_status))
        if mirror_refreshed and previous.strip() != new_status:
            # Keep the pipeline cache and its history in step, exactly as the next full sync would record it.
            fields = {k: (str(row[k]).strip() or None) if row.get(k) is not None else None for k in TRACKED_FIELDS}
            fields["stage"] = new_status
            pipeline_row = PipelineRow(row["name"], normalize_name(row["name"]), fields)
            # stage_rank moves with the label. The next sync sees a matching row_hash and skips this row,
            # so a rank left behind here would stay wrong (stage filters in the sales chat read it).
            conn.execute("update opportunities set stage = %s, stage_rank = %s, row_hash = %s where id = %s",
                         (new_status, parse_stage(new_status), pipeline_row.row_hash, row["id"]))
            run = conn.execute(
                "insert into sync_runs (workspace_id, source, status, rows_received, rows_updated, finished_at)"
                " values (%s, %s, 'succeeded', 1, 1, now()) returning id",
                (workspace_id, f"sheet_review_status:{actor}")).fetchone()
            conn.execute(
                "insert into opportunity_changes (workspace_id, opportunity_id, sync_run_id, field, old_value, new_value)"
                " values (%s, %s, %s, 'stage', %s, %s)", (workspace_id, row["id"], run["id"], row.get("stage"), new_status))
        conn.commit()
        return {"rowId": row_id, "company": company, "previous": expected_status.strip(),
                "status": live.status, "actor": actor, "mirror_refreshed": mirror_refreshed,
                "inSalesPipeline": not is_excluded_sales_status(live.status)}


def _sheet_target() -> dict:
    return {"spreadsheet_id": settings.review_spreadsheet_id, "sheet_tab": settings.review_sheet_tab,
            "sheet_id": settings.review_sheet_id}


def _target_is_pinned(target: dict | None) -> bool:
    return (isinstance(target, dict) and isinstance(target.get("spreadsheet_id"), str)
            and bool(target["spreadsheet_id"]) and isinstance(target.get("sheet_tab"), str)
            and bool(target["sheet_tab"]) and type(target.get("sheet_id")) is int and target["sheet_id"] >= 0)


NEXT_STEP_MODES = ("replace", "append")


def _request_hash(proposal_id: str, action: str, revision: int, next_steps: list[str], context: list[str],
                  next_step_mode: str = "replace") -> str:
    """Identity of one decision. The write mode is part of it, so a key cannot be reused to switch modes.

    Replace is hashed exactly as before the mode existed, so approvals saved earlier stay retryable.
    """
    identity = {"proposal_id": str(proposal_id), "action": action, "revision": revision,
                "next_step_bullets": next_steps, "client_context_bullets": context,
                "routing_version": ROUTING_VERSION}
    if next_step_mode != "replace":
        identity["next_step_mode"] = next_step_mode
    return _hash(identity)


def _saved_next_step_mode(intent: dict) -> str:
    """The mode a saved approval was made with, recovered from its request hash (no column stores it)."""
    for mode in NEXT_STEP_MODES:
        if intent.get("request_hash") == _request_hash(intent.get("proposal_id"), "approve", intent.get("revision"),
                                                       intent.get("next_step_bullets"),
                                                       intent.get("client_context_bullets"), mode):
            return mode
    return "replace"


def _append_context(existing: str, bullets: list[str]) -> str:
    """Preserve existing bytes and append only genuinely new normalized bullet lines.

    Used for Client Context, and for Next step when the founder chose Keep current bullets + add these.
    """
    seen = {_squash(_BULLET.sub("", line.strip())) for line in existing.splitlines() if line.strip()}
    additions = []
    for bullet in bullets:
        key = _squash(bullet)
        if key not in seen:
            seen.add(key)
            additions.append("- " + bullet)
    if not additions:
        return existing
    separator = "" if not existing or existing.endswith(("\n", "\r")) else "\n"
    return existing + separator + "\n".join(additions)


def _consume_sources(conn, proposal: dict) -> None:
    if proposal.get("selection_snapshot"):
        selected = proposal["selection_snapshot"]["selection"]
        for key in selected["nextStep"] + selected["clientContext"]:
            conn.execute(
                "insert into review_candidate_receipts (workspace_id, company_id, candidate_key, proposal_id)"
                " values (%s, %s, %s, %s) on conflict do nothing",
                (proposal["workspace_id"], proposal["company_id"], key, proposal["id"]))
        return
    for version in proposal["source_versions"]:
        conn.execute(
            "insert into review_source_receipts (workspace_id, company_id, source, external_id, version, proposal_id)"
            " values (%s, %s, %s, %s, %s, %s) on conflict do nothing",
            (proposal["workspace_id"], proposal["company_id"], version["source"], version["external_id"],
             version["version"], proposal["id"]))


def _mirror_approval(conn, proposal: dict, before: dict, after: dict) -> bool:
    """Refresh the pipeline cache only if a newer source sync has not replaced the reviewed cells."""
    row = conn.execute(
        "select o.*, c.name, c.country from opportunities o join companies c on c.id = o.company_id"
        " where o.workspace_id = %s and o.id = %s for update of o",
        (proposal["workspace_id"], proposal["opportunity_id"])).fetchone()
    if not row or row["removed_at"] is not None:
        return False
    current = _cells(row["last_progress"], row["next_step"], row.get("client_context"))
    if not (_same_cells(current, before) or _same_cells(current, after)):
        return False
    # Match the ingest parser's canonical whitespace/null handling so the next full sync stays idempotent.
    fields = {k: (str(row[k]).strip() or None) if row.get(k) is not None else None for k in TRACKED_FIELDS}
    fields["last_progress"] = after["lastProgress"].strip() or None
    fields["next_step"] = after["nextStep"].strip() or None
    fields["client_context"] = after["clientContext"].strip() or None
    pipeline_row = PipelineRow(row["name"], normalize_name(row["name"]), fields)
    conn.execute("update opportunities set last_progress = %s, next_step = %s, client_context = %s, row_hash = %s where id = %s",
                 (fields["last_progress"], fields["next_step"], fields["client_context"], pipeline_row.row_hash, row["id"]))
    changes = [(field, row.get(field), fields[field]) for field in ("last_progress", "next_step", "client_context") if row.get(field) != fields[field]]
    if changes:
        run = conn.execute(
            "insert into sync_runs (workspace_id, source, status, rows_received, rows_updated, finished_at)"
            " values (%s, 'sheet_review', 'succeeded', 1, 1, now()) returning id", (proposal["workspace_id"],)).fetchone()
        for field, old, new in changes:
            conn.execute(
                "insert into opportunity_changes (workspace_id, opportunity_id, sync_run_id, field, old_value, new_value)"
                " values (%s, %s, %s, %s, %s, %s)",
                (proposal["workspace_id"], proposal["opportunity_id"], run["id"], field, old, new))
    return True


def _result(intent: dict, proposal: dict, mirror_refreshed: bool | None = None) -> dict:
    data = {"proposalId": str(proposal["id"]), "company": proposal["company_name"],
            "status": "approved" if intent["action"] == "approve" else "ignored",
            "revision": proposal["revision"], "activity": _activity(intent, proposal["company_name"]),
            "idempotency_key": intent["idempotency_key"]}
    refreshed = intent.get("mirror_refreshed", mirror_refreshed)
    if refreshed is not None:
        data["mirror_refreshed"] = refreshed
    return data


def _require_current_content(conn, workspace_id, proposal: dict) -> list[dict]:
    # Extraction locks source rows before changing their insights. Keep the displayed evidence stable until
    # the new decision is durable. Revalidate the original card even when the founder supplies edited text.
    by_version = {_source_key(source_version(r)): r for r in conn.execute(
        "select * from source_records where workspace_id = %s and company_id = %s and status = 'classified'"
        " and classification->>'is_commercial' = 'true' order by id for share", (workspace_id, proposal["company_id"]))}
    expected = [_source_key(v) for v in proposal.get("observed_source_versions", [])]
    if any(key not in by_version for key in expected):
        raise ReviewConflict("The source material changed since this card was generated. Refresh the review queue before deciding.")
    records = [by_version[key] for key in expected]
    snapshot = proposal.get("selection_snapshot")
    if snapshot:
        full, _ = _current_content(conn, workspace_id, proposal, records, uncapped=True)
        candidates = _unreviewed_candidates(conn, workspace_id, proposal["company_id"], full)
        try:
            digest = review_selection.fingerprint(candidates, _priority_deal(proposal), snapshot["asOf"])
            if digest != snapshot["selection"]["fingerprint"]:
                raise ValueError("Selection evidence changed")
            next_steps, context, sources, lineage = review_selection.apply_selection(candidates, snapshot["selection"])
        except (KeyError, ValueError, review_selection.SelectionError) as exc:
            raise ReviewConflict("The sales evidence changed since this card was generated. Refresh the review queue before deciding.") from exc
        versions = _content_versions(sources)
    else:
        if _priority_active(conn):
            raise ReviewConflict("This card predates priority selection. Rebuild the review queue before deciding.")
        (next_steps, context, sources, lineage), versions = _current_content(conn, workspace_id, proposal, records)
    if (not (next_steps or context) or next_steps != proposal["next_step_bullets"]
            or context != proposal["client_context_bullets"] or lineage != proposal["bullet_lineage"]
            or versions != proposal["source_versions"]):
        raise ReviewConflict("The sales evidence changed since this card was generated. Refresh the review queue before deciding.")
    return records


def _require_live_sales_status(sheets: SheetsClient, company: str) -> None:
    status = sheets.read_company_statuses().get(normalize_name(company))
    if status is None or is_excluded_sales_status(status):
        raise ReviewConflict(OUTSIDE_SALES_PIPELINE)


def _prepare(conn, workspace_id, proposal_id: str, actor: str, action: str, revision: int,
             idempotency_key: str, next_step_bullets: list[str] | None,
             client_context_bullets: list[str] | None, sheets: SheetsClient,
             next_step_mode: str = "replace") -> tuple[dict, dict, bool]:
    proposal = conn.execute(
        "select p.*, o.removed_at, o.stage as current_stage, c.name as current_company_name"
        " from review_proposals p join opportunities o on o.id = p.opportunity_id join companies c on c.id = o.company_id"
        " where p.workspace_id = %s and p.id::text = %s for update of p", (workspace_id, proposal_id)).fetchone()
    if not proposal:
        raise ReviewNotFound("This company update was not found.")
    excluded = is_excluded_sales_status(proposal["current_stage"])
    if excluded and proposal["status"] != "applying":
        raise ReviewConflict(OUTSIDE_SALES_PIPELINE)
    if proposal.get("routing_version") != ROUTING_VERSION:
        raise ReviewConflict("This proposal predates column routing. Rebuild pending proposals; reconcile legacy applying approvals before retrying.")
    next_steps: list[str] = []
    context: list[str] = []
    if action == "approve":
        next_steps = clean_bullets(proposal["next_step_bullets"] if next_step_bullets is None else next_step_bullets,
                                   allow_empty=True)
        context = clean_bullets(proposal["client_context_bullets"] if client_context_bullets is None else client_context_bullets,
                               allow_empty=True)
        if not next_steps and not context:
            raise ValueError("Provide at least one Next Step or Client Context bullet.")
    request_hash = _request_hash(proposal_id, action, revision, next_steps, context, next_step_mode)
    intent = conn.execute(
        "select * from review_decisions where workspace_id = %s and idempotency_key = %s for update",
        (workspace_id, idempotency_key)).fetchone()
    if intent:
        if intent.get("routing_version") != ROUTING_VERSION:
            raise ReviewConflict("This saved approval predates column routing and requires operator reconciliation.")
        if str(intent["proposal_id"]) != str(proposal["id"]) or intent["request_hash"] != request_hash:
            raise ReviewConflict("This approval key belongs to a different decision. Reload the review queue.")
        if intent["status"] == "succeeded":
            _require_live_sales_status(sheets, proposal["current_company_name"])
            return proposal, intent, True
        if intent["status"] != "applying" or proposal["status"] != "applying":
            raise ReviewConflict("This attempt could not be applied. Resync the Pipeline sheet and reload before approving again.")
        if not _target_is_pinned(intent.get("sheet_target")) or intent["sheet_target"] != _sheet_target():
            raise ReviewConflict("The saved approval targets a different Sheet configuration. An operator must reconcile it before retrying.")
        return proposal, intent, False
    if proposal["status"] != "pending":
        raise ReviewConflict("This update is already reviewed or being applied. Reload the review queue.")
    if proposal["revision"] != revision:
        raise ReviewConflict("This company has a newer update. Reload it before deciding.")
    if proposal["removed_at"] is not None:
        raise ReviewConflict("This company is no longer in the active Pipeline sheet.")
    if proposal.get("lineage_version") != 1:
        raise ReviewConflict("This proposal predates source lineage. Rebuild the review queue before deciding.")
    if not validate_lineage(proposal["next_step_bullets"], proposal["client_context_bullets"],
                            proposal["sources"], proposal["bullet_lineage"]):
        raise ReviewConflict("This proposal has invalid source lineage. Rebuild the review queue before deciding.")
    records = _require_current_content(conn, workspace_id, proposal)
    before = _cells(proposal["snapshot_last_progress"], proposal["snapshot_next_step"], proposal.get("snapshot_client_context"))
    after = dict(before)
    target = None
    decision_lineage = {"nextStep": [], "clientContext": []}
    edited = False
    if action == "approve":
        target = _sheet_target()
        if not _target_is_pinned(target):
            raise ReviewUnavailable("Pin REVIEW_SPREADSHEET_ID, REVIEW_SHEET_TAB, and a numeric REVIEW_SHEET_ID before approving.")
        live = sheets.read_company(proposal["current_company_name"])
        if is_excluded_sales_status(live.status):
            raise ReviewConflict(OUTSIDE_SALES_PIPELINE)
        exact_live = _cells(live.last_progress, live.next_step, live.client_context)
        if not _same_cells(before, exact_live):
            raise ReviewConflict("The Sheet row changed since this card was generated. Resync the Pipeline sheet and reload before approving.")
        before, after = exact_live, dict(exact_live)
        if next_steps and next_step_mode == "append":
            # Keep current bullets + add these: Last progress is not touched and nothing already there is rewritten.
            after["nextStep"] = _append_context(before["nextStep"], next_steps)
            if len(after["nextStep"]) > 50_000:
                raise ValueError("The resulting Next step exceeds one Sheet cell. Shorten the steps or replace the cell instead.")
        elif next_steps:
            after.update(lastProgress=before["nextStep"], nextStep="\n".join("- " + b for b in next_steps))
        if context:
            after["clientContext"] = (_append_context(before["clientContext"], context)
                                      if settings.review_client_context_mode == "append"
                                      else "\n".join("- " + b for b in context))
        if context and len(after["clientContext"]) > 50_000:
            raise ValueError("The resulting Client Context exceeds one Sheet cell. Shorten the context or update the existing cell first.")
        review_next_steps = _review_next_steps(proposal, _dated_source_ids(records))
        decision_lineage = approved_lineage(proposal, next_steps, context, review_next_steps=review_next_steps)
        edited = (context != proposal["client_context_bullets"]
                  or next_steps not in (proposal["next_step_bullets"], list(dict.fromkeys(review_next_steps))))
    else:
        _require_live_sales_status(sheets, proposal["current_company_name"])
    intent = conn.execute(
        "insert into review_decisions (workspace_id, proposal_id, actor, action, revision, idempotency_key, request_hash,"
        " bullets, before_cells, after_cells, edited, status, next_step_bullets, client_context_bullets, routing_version, sheet_target, bullet_lineage, lineage_version)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning *",
        (workspace_id, proposal["id"], actor, action, revision, idempotency_key, request_hash, Jsonb(next_steps + context),
         Jsonb(before), Jsonb(after), edited, "applying" if action == "approve" else "succeeded",
         Jsonb(next_steps), Jsonb(context), ROUTING_VERSION, Jsonb(target) if target is not None else None,
         Jsonb(decision_lineage), 1)).fetchone()
    if action == "ignore":
        intent = conn.execute("update review_decisions set completed_at = now() where id = %s returning *",
                              (intent["id"],)).fetchone()
        conn.execute("update review_proposals set status = 'ignored', decided_by = %s, decided_at = now() where id = %s",
                     (actor, proposal["id"]))
        _consume_sources(conn, proposal)
        return proposal, intent, True
    conn.execute("update review_proposals set status = 'applying' where id = %s", (proposal["id"],))
    return proposal, intent, False


def _record_error(conn, proposal: dict, intent: dict, message: str, *, conflict: bool) -> None:
    if conflict:
        conn.execute("update review_decisions set status = 'conflict', error = %s, completed_at = now() where id = %s",
                     (message, intent["id"]))
        conn.execute("update review_proposals set status = 'pending' where id = %s and status = 'applying'",
                     (proposal["id"],))
    else:
        conn.execute("update review_decisions set error = %s where id = %s", (message, intent["id"]))
    conn.commit()


class _LazySheets:
    """Validate stored decisions before opening the live Sheet."""

    def __init__(self):
        self.client = None

    def _get(self):
        if self.client is None:
            self.client = SheetsClient()
        return self.client

    def read_company(self, *args):
        return self._get().read_company(*args)

    def read_company_statuses(self):
        return self._get().read_company_statuses()

    def apply_update(self, *args, **kwargs):
        return self._get().apply_update(*args, **kwargs)


def decide(workspace_id, proposal_id: str, actor: str, action: str, revision: int, idempotency_key: str,
           next_step_bullets: list[str] | None = None, client_context_bullets: list[str] | None = None,
           next_step_mode: str = "replace") -> dict:
    """An explicit founder decision. Fixed intents and locks make retries recoverable, not a second rotation.

    ``next_step_mode`` is "replace" (approved steps become Next step, the old Next step moves to Last progress)
    or "append" (approved steps are added below the existing Next step text; Last progress is left alone).
    """
    if action not in ("approve", "ignore") or actor not in REVIEW_ACTORS:
        raise ValueError("A valid reviewer and decision are required.")
    if next_step_mode not in NEXT_STEP_MODES or (action == "ignore" and next_step_mode != "replace"):
        raise ValueError("Choose whether to replace Next step or add to it.")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise ValueError("A valid proposal revision is required.")
    if not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 128 or idempotency_key.strip() != idempotency_key:
        raise ValueError("Provide an approval key between 8 and 128 characters.")
    # A new connection per request releases this session lock even on an exception or process disconnect.
    with db.connect() as conn:
        conn.row_factory = dict_row
        locked = conn.execute("select pg_try_advisory_lock(hashtextextended(%s, 0)) as locked",
                              (f"review-apply:{workspace_id}:{proposal_id}",)).fetchone()["locked"]
        conn.commit()
        if not locked:
            raise ReviewConflict("This update is already being processed. Retry after it finishes.")
        sheets = _LazySheets()
        try:
            proposal, intent, finished = _prepare(conn, workspace_id, proposal_id, actor, action, revision,
                                                  idempotency_key, next_step_bullets, client_context_bullets, sheets,
                                                  next_step_mode)
        except SheetConflict as exc:
            raise ReviewConflict(str(exc)) from exc
        except SheetError as exc:
            raise ReviewUnavailable("The Sheet could not be read. Nothing was changed; retry when the connection is restored.") from exc
        except UniqueViolation as exc:
            raise ReviewConflict("This approval key is already in use. Reload the review queue before deciding.") from exc
        conn.commit()  # Durable before/after values must survive before any Google write.
        if finished:
            return _result(intent, proposal)
        before, after = intent["before_cells"], intent["after_cells"]
        prior_attempts = intent["write_attempts"]
        intent = conn.execute(
            "update review_decisions set write_attempts = write_attempts + 1 where id = %s returning *",
            (intent["id"],)).fetchone()
        conn.commit()  # A process interruption after this point may follow an accepted Google write.
        excluded = is_excluded_sales_status(proposal["current_stage"])
        try:
            live = sheets.apply_update(proposal["current_company_name"], before["lastProgress"], before["nextStep"],
                                       after["lastProgress"], after["nextStep"],
                                       expected_client_context=before["clientContext"], new_client_context=after["clientContext"],
                                       allow_write=not excluded, recovering=bool(prior_attempts))
        except SheetWorkingClient as exc:
            _record_error(conn, proposal, intent, OUTSIDE_SALES_PIPELINE, conflict=not prior_attempts)
            raise ReviewConflict(OUTSIDE_SALES_PIPELINE) from exc
        except SheetConflict as exc:
            if prior_attempts:
                message = ("A previous Sheet write is unconfirmed and the row has changed. Keep this saved approval; "
                           "reconcile its before/after values with the Sheet before retrying. Nothing else was written.")
                _record_error(conn, proposal, intent, message, conflict=False)
                raise ReviewUnavailable(message) from exc
            message = "The Sheet changed while this update was waiting. Resync the Pipeline sheet and review it again."
            _record_error(conn, proposal, intent, message, conflict=True)
            raise ReviewConflict(message) from exc
        except (SheetWriteUncertain, SheetError) as exc:
            # Even a failed read on a recovery attempt must not erase a previous uncertain write's intent.
            message = "Sheet update not confirmed. Retry this saved approval to check and finish the same update."
            _record_error(conn, proposal, intent, message, conflict=False)
            raise ReviewUnavailable(message) from exc
        except Exception as exc:
            # An unexpected client failure may follow a successful write. Keep the immutable intent.
            message = "Sheet update not confirmed. Retry this saved approval to check and finish the same update."
            _record_error(conn, proposal, intent, message, conflict=False)
            raise ReviewUnavailable(message) from exc
        try:
            mirror_refreshed = _mirror_approval(conn, proposal, before, after)
            intent = conn.execute(
                "update review_decisions set status = 'succeeded', error = null, completed_at = now(), mirror_refreshed = %s"
                " where id = %s returning *", (mirror_refreshed, intent["id"])).fetchone()
            conn.execute("update review_proposals set status = 'approved', bullets = %s, next_step_bullets = %s,"
                         " client_context_bullets = %s, bullet_lineage = %s, lineage_version = %s, decided_by = %s, decided_at = now() where id = %s",
                         (Jsonb(intent["bullets"]), Jsonb(intent["next_step_bullets"]),
                          Jsonb(intent["client_context_bullets"]), Jsonb(intent.get("bullet_lineage") or {"nextStep": [], "clientContext": []}),
                          intent.get("lineage_version", 0), intent["actor"], proposal["id"]))
            _consume_sources(conn, proposal)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            # The earlier committed intent remains applying. A retry recognizes Google's exact after-values.
            raise ReviewUnavailable("The Sheet write needs confirmation. Retry the saved approval to finish recording it.") from exc
        if excluded or is_excluded_sales_status(live.status):
            raise ReviewConflict(OUTSIDE_SALES_PIPELINE)
        return _result(intent, proposal, mirror_refreshed)


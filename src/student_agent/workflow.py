from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

_MAX_ENTITIES = 20
_MAX_EVIDENCE_REFS = 30
_MAX_TRACE_REFS = 20
_MAX_CONFLICTS = 5
_MAX_PARTIES = 5


def _parse_dt(value: str | None) -> datetime | None:
    """Parse gateway/input timestamps into naive UTC datetimes for comparison."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


def _classify_intent(message: str) -> str:
    """Classify the customer's stated complaint into an investigation track."""
    lower = message.lower()
    if any(
        kw in lower
        for kw in ("late", "promised date", "never received", "arrived", "package")
    ):
        return "delivery"
    if any(
        kw in lower
        for kw in (
            "twice",
            "double",
            "more than one",
            "more than the price",
            "does not match",
            "several payments",
            "wrong with the payment",
            "amount taken",
            "overcharg",
        )
    ):
        return "payment"
    if any(kw in lower for kw in ("cancel", "refund", "unavailable", "out of stock")):
        return "cancel_refund"
    return "general"


def _round2(value: float) -> float:
    return round(float(value) + 1e-12, 2) if value >= 0 else round(float(value) - 1e-12, 2)


def _dedupe(items: list[str], limit: int) -> list[str]:
    return list(dict.fromkeys(x for x in items if x))[:limit]


def _payment_refs(payments: list[dict[str, Any]]) -> list[str]:
    return [p["payment_reference"] for p in payments if p.get("payment_reference")]


class _CaseSession:
    """Per-case coordinator state, trace emitter, and consumed-evidence registry."""

    def __init__(self, case_id: str, gateway: ResilientGateway, trace: TraceWriter) -> None:
        self.case_id = case_id
        self.gateway = gateway
        self.trace = trace
        self.consumed_refs: set[str] = set()

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=agent,
            decision_code=code,
        )

    def handoff(self, agent: str, code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=agent,
            target="coordinator",
            decision_code=code,
        )

    def policy_decided(self, code: str, evidence: dict[str, Any]) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=code,
            evidence_refs=[evidence["evidence_ref"]],
        )

    async def call_tool(
        self, agent: str, tool_name: str, **arguments: str
    ) -> dict[str, Any]:
        evidence = await self.gateway.call(tool_name, case_id=self.case_id, **arguments)
        ref = evidence["evidence_ref"]
        self.consumed_refs.add(ref)
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=agent,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return evidence


def _build_output(
    case_id: str,
    *,
    primary_issue: str,
    case_status: str,
    confidence: float,
    order_ids: list[str] | None = None,
    item_ids: list[str] | None = None,
    seller_ids: list[str] | None = None,
    payment_references: list[str] | None = None,
    shipment_ids: list[str] | None = None,
    ranked_causes: list[dict[str, Any]] | None = None,
    responsible_parties: list[dict[str, Any]] | None = None,
    evidence_refs: list[str] | None = None,
    data_conflicts: list[dict[str, Any]] | None = None,
    recommended_refund_brl: float = 0.0,
    refund_lines: list[dict[str, Any]] | None = None,
    resolution_actions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": round(float(confidence), 4),
        },
        "affected_entities": {
            "order_ids": _dedupe(order_ids or [], _MAX_ENTITIES),
            "item_ids": _dedupe(item_ids or [], _MAX_ENTITIES),
            "seller_ids": _dedupe(seller_ids or [], _MAX_ENTITIES),
            "payment_references": _dedupe(payment_references or [], _MAX_ENTITIES),
            "shipment_ids": _dedupe(shipment_ids or [], _MAX_ENTITIES),
        },
        "root_cause_analysis": {
            "ranked_causes": (ranked_causes or [])[:5],
            "responsible_parties": (responsible_parties or [])[:_MAX_PARTIES],
        },
        "evidence_refs": _dedupe(evidence_refs or [], _MAX_EVIDENCE_REFS),
        "data_conflicts": (data_conflicts or [])[:_MAX_CONFLICTS],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _round2(recommended_refund_brl),
            "refund_lines": (refund_lines or [])[:10],
        },
        "resolution_actions": _dedupe(resolution_actions or [], 8),
    }


def _insufficient_output(
    case_id: str,
    *,
    cause_code: str,
    evidence_refs: list[str],
    confidence: float = 0.25,
    order_ids: list[str] | None = None,
) -> dict[str, Any]:
    return _build_output(
        case_id,
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=confidence,
        order_ids=order_ids or [],
        ranked_causes=[{"cause_code": cause_code, "rank": 1}],
        responsible_parties=[{"party_type": "unknown", "party_id": None}],
        evidence_refs=evidence_refs,
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )


def _verify_and_finalize(
    session: _CaseSession, output: dict[str, Any]
) -> dict[str, Any]:
    """Verifier invariant checks before finalizing output; downgrades on violation."""
    assessment = output["assessment"]
    primary_issue = assessment["primary_issue"]
    case_status = assessment["case_status"]
    confidence = assessment["confidence"]
    fin = output["financial_resolution"]
    total_refund = float(fin["recommended_refund_brl"])
    lines = fin["refund_lines"]
    lines_sum = round(sum(float(line["amount_brl"]) for line in lines), 2)
    refs = output["evidence_refs"]
    entities = output["affected_entities"]
    parties = output["root_cause_analysis"]["responsible_parties"]
    actions = output["resolution_actions"]

    failure_reason: str | None = None
    if not (0.0 <= confidence <= 1.0):
        failure_reason = "INVALID_CONFIDENCE_BOUNDS"
    elif any(ref not in session.consumed_refs for ref in refs):
        failure_reason = "UNCONSUMED_EVIDENCE_REF"
    elif round(total_refund, 2) != lines_sum:
        failure_reason = "REFUND_TOTAL_MISMATCH"
    elif case_status == "no_action" and (total_refund > 0.0 or lines):
        failure_reason = "NO_ACTION_WITH_REFUND"
    elif case_status == "action_required" and not actions:
        failure_reason = "ACTION_REQUIRED_WITHOUT_ACTIONS"
    elif primary_issue == "insufficient_evidence" and (
        case_status != "needs_investigation" or total_refund > 0.0 or confidence > 0.4
    ):
        failure_reason = "INSUFFICIENT_EVIDENCE_INCONSISTENT"
    elif any(
        p["party_type"] == "seller"
        and (not p["party_id"] or p["party_id"] not in entities["seller_ids"])
        for p in parties
    ):
        failure_reason = "SELLER_RESPONSIBILITY_MISMATCH"

    if failure_reason is not None:
        valid_refs = [ref for ref in refs if ref in session.consumed_refs]
        downgraded = _insufficient_output(
            session.case_id,
            cause_code=f"VERIFIER_{failure_reason}",
            evidence_refs=valid_refs,
            confidence=0.25,
        )
        session.trace.emit(
            case_id=session.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=f"DOWNGRADED_{failure_reason}",
            evidence_refs=downgraded["evidence_refs"][:_MAX_TRACE_REFS],
            attributes={
                "primary_issue": downgraded["assessment"]["primary_issue"],
                "case_status": downgraded["assessment"]["case_status"],
                "recommended_refund_brl": 0.0,
            },
        )
        return downgraded

    session.trace.emit(
        case_id=session.case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code="PASS",
        evidence_refs=refs[:_MAX_TRACE_REFS],
        attributes={
            "primary_issue": primary_issue,
            "case_status": case_status,
            "recommended_refund_brl": round(total_refund, 2),
        },
    )
    return output


async def _investigate_canceled_order(
    session: _CaseSession,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    cid = session.case_id

    session.assign("refund-agent", "CHECK_REFUNDS")
    refund_ev = await session.call_tool("refund-agent", "get_refunds", order_id=order_id)
    refunds = refund_ev["data"].get("refunds") or []

    failed = [r for r in refunds if r.get("status") == "failed"]
    if failed:
        session.handoff("refund-agent", "REFUND_FAILED_FOUND")
        session.assign("policy-agent", "CHECK_POLICY_REFUND_SLA")
        policy_ev = await session.call_tool("policy-agent", "get_policy", topic="refund_sla")
        session.policy_decided("REISSUE_FAILED_REFUND", policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")

        refund_lines = [
            {
                "reason_code": "FAILED_REFUND_REISSUE",
                "amount_brl": _round2(float(r["amount"])),
                "entity_id": r.get("refund_id") or order_id,
            }
            for r in failed
        ]
        total_refund = _round2(sum(line["amount_brl"] for line in refund_lines))
        payment_refs = [r["payment_reference"] for r in failed if r.get("payment_reference")]
        return _build_output(
            cid,
            primary_issue="refund_failed",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            payment_references=payment_refs,
            ranked_causes=[{"cause_code": "REFUND_FAILED_PAYMENT_PROVIDER", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=[
                order_ev["evidence_ref"],
                refund_ev["evidence_ref"],
                policy_ev["evidence_ref"],
            ],
            recommended_refund_brl=total_refund,
            refund_lines=refund_lines,
            resolution_actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
        )

    pending = [r for r in refunds if r.get("status") == "pending"]
    if pending:
        session.handoff("refund-agent", "REFUND_PENDING_FOUND")
        session.assign("policy-agent", "CHECK_POLICY_REFUND_SLA")
        policy_ev = await session.call_tool("policy-agent", "get_policy", topic="refund_sla")
        session.policy_decided("REFUND_PENDING_WITHIN_SLA", policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")

        payment_refs = [r["payment_reference"] for r in pending if r.get("payment_reference")]
        return _build_output(
            cid,
            primary_issue="refund_pending",
            case_status="no_action",
            confidence=0.95,
            order_ids=[order_id],
            payment_references=payment_refs,
            ranked_causes=[{"cause_code": "REFUND_IN_PROGRESS_WITHIN_SLA", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=[
                order_ev["evidence_ref"],
                refund_ev["evidence_ref"],
                policy_ev["evidence_ref"],
            ],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["INFORM_CUSTOMER_REFUND_PENDING"],
        )

    session.handoff("refund-agent", "NO_REFUND_FOUND")

    session.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await session.call_tool("payment-agent", "get_payments", order_id=order_id)
    payments = pay_ev["data"].get("payments") or []
    captured = [p for p in payments if p.get("status", "captured") == "captured"]
    paid_total = _round2(sum(float(p["payment_value"]) for p in captured))
    session.handoff("payment-agent", "PAYMENTS_CHECKED")

    session.assign("policy-agent", "CHECK_POLICY_REFUND")
    policy_ev = await session.call_tool("policy-agent", "get_policy", topic="refund")
    if paid_total > 0.0:
        session.policy_decided("FULL_REFUND_CANCELED_ORDER", policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")
        return _build_output(
            cid,
            primary_issue="canceled_order_paid",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            payment_references=_payment_refs(captured),
            ranked_causes=[{"cause_code": "CANCELED_ORDER_CHARGED_WITHOUT_REFUND", "rank": 1}],
            responsible_parties=[{"party_type": "platform", "party_id": None}],
            evidence_refs=[
                order_ev["evidence_ref"],
                pay_ev["evidence_ref"],
                refund_ev["evidence_ref"],
                policy_ev["evidence_ref"],
            ],
            recommended_refund_brl=paid_total,
            refund_lines=[
                {
                    "reason_code": "CANCELED_ORDER_FULL_REFUND",
                    "amount_brl": paid_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
        )

    session.policy_decided("CANCELED_ORDER_NOT_CHARGED", policy_ev)
    session.handoff("policy-agent", "POLICY_APPLIED")
    return _build_output(
        cid,
        primary_issue="unsupported_claim",
        case_status="no_action",
        confidence=0.9,
        order_ids=[order_id],
        ranked_causes=[{"cause_code": "NO_CAPTURED_PAYMENT_ON_CANCELED_ORDER", "rank": 1}],
        responsible_parties=[{"party_type": "customer", "party_id": None}],
        evidence_refs=[
            order_ev["evidence_ref"],
            pay_ev["evidence_ref"],
            refund_ev["evidence_ref"],
            policy_ev["evidence_ref"],
        ],
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["DENY_CLAIM_EXPLAIN_EVIDENCE"],
    )


async def _investigate_unavailable_order(
    session: _CaseSession,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    cid = session.case_id

    session.assign("order-agent", "LOOKUP_ORDER_ITEMS")
    items_ev = await session.call_tool("order-agent", "get_order_items", order_id=order_id)
    items = items_ev["data"].get("items") or []
    seller_ids = sorted({i["seller_id"] for i in items if i.get("seller_id")})
    seller_evs: list[dict[str, Any]] = []
    for seller_id in seller_ids:
        seller_evs.append(await session.call_tool("order-agent", "get_seller", seller_id=seller_id))
    session.handoff("order-agent", "UNAVAILABLE_ITEMS_CHECKED")

    session.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await session.call_tool("payment-agent", "get_payments", order_id=order_id)
    payments = pay_ev["data"].get("payments") or []
    captured = [p for p in payments if p.get("status", "captured") == "captured"]
    paid_total = _round2(sum(float(p["payment_value"]) for p in captured))
    session.handoff("payment-agent", "PAYMENTS_CHECKED")

    session.assign("policy-agent", "CHECK_POLICY_REFUND")
    policy_ev = await session.call_tool("policy-agent", "get_policy", topic="refund")
    refs = [
        order_ev["evidence_ref"],
        items_ev["evidence_ref"],
        *(ev["evidence_ref"] for ev in seller_evs),
        pay_ev["evidence_ref"],
        policy_ev["evidence_ref"],
    ]

    if paid_total > 0.0:
        session.policy_decided("FULL_REFUND_UNAVAILABLE_ORDER", policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")
        parties = (
            [{"party_type": "seller", "party_id": sid} for sid in seller_ids[:_MAX_PARTIES]]
            if seller_ids
            else [{"party_type": "platform", "party_id": None}]
        )
        return _build_output(
            cid,
            primary_issue="unavailable_order_paid",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=[i["item_id"] for i in items if i.get("item_id")],
            seller_ids=seller_ids,
            payment_references=_payment_refs(captured),
            ranked_causes=[{"cause_code": "UNAVAILABLE_ORDER_CHARGED", "rank": 1}],
            responsible_parties=parties,
            evidence_refs=refs,
            recommended_refund_brl=paid_total,
            refund_lines=[
                {
                    "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                    "amount_brl": paid_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
        )

    session.policy_decided("UNAVAILABLE_ORDER_NOT_CHARGED", policy_ev)
    session.handoff("policy-agent", "POLICY_APPLIED")
    return _build_output(
        cid,
        primary_issue="unsupported_claim",
        case_status="no_action",
        confidence=0.9,
        order_ids=[order_id],
        item_ids=[i["item_id"] for i in items if i.get("item_id")],
        seller_ids=seller_ids,
        ranked_causes=[{"cause_code": "NO_CAPTURED_PAYMENT_ON_UNAVAILABLE_ORDER", "rank": 1}],
        responsible_parties=[{"party_type": "customer", "party_id": None}],
        evidence_refs=refs,
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["DENY_CLAIM_EXPLAIN_EVIDENCE"],
    )


async def _investigate_payment_issue(
    session: _CaseSession,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    cid = session.case_id

    session.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await session.call_tool("payment-agent", "get_payments", order_id=order_id)
    pay_data = pay_ev["data"]
    if pay_data.get("found") is False:
        session.handoff("payment-agent", "PAYMENTS_NOT_FOUND")
        return _insufficient_output(
            cid,
            cause_code="PAYMENTS_NOT_FOUND",
            evidence_refs=[order_ev["evidence_ref"], pay_ev["evidence_ref"]],
            confidence=0.3,
            order_ids=[order_id],
        )

    payments = pay_data.get("payments") or []
    captured = [p for p in payments if p.get("status", "captured") == "captured"]

    groups: dict[tuple[str, float], list[dict[str, Any]]] = defaultdict(list)
    for payment in captured:
        auth_id = payment.get("authorization_id")
        if auth_id:
            groups[(str(auth_id), _round2(float(payment["payment_value"])))].append(payment)

    duplicates: list[dict[str, Any]] = []
    for entries in groups.values():
        if len(entries) >= 2:
            ordered = sorted(
                entries,
                key=lambda p: (
                    int(p.get("payment_sequential", 0)),
                    str(p.get("captured_at") or ""),
                    str(p.get("payment_reference") or ""),
                ),
            )
            duplicates.extend(ordered[1:])

    if duplicates:
        session.handoff("payment-agent", "DUPLICATE_CAPTURE_FOUND")
        session.assign("policy-agent", "CHECK_POLICY_PAYMENTS")
        policy_ev = await session.call_tool("policy-agent", "get_policy", topic="payments")
        session.policy_decided("REFUND_DUPLICATE_CAPTURE", policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")

        refund_lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE_REFUND",
                "amount_brl": _round2(float(dup["payment_value"])),
                "entity_id": dup.get("payment_reference") or order_id,
            }
            for dup in duplicates
        ]
        total_refund = _round2(sum(line["amount_brl"] for line in refund_lines))
        return _build_output(
            cid,
            primary_issue="duplicate_charge",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            payment_references=_payment_refs(captured),
            ranked_causes=[{"cause_code": "DUPLICATE_PAYMENT_CAPTURE", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=[
                order_ev["evidence_ref"],
                pay_ev["evidence_ref"],
                policy_ev["evidence_ref"],
            ],
            recommended_refund_brl=total_refund,
            refund_lines=refund_lines,
            resolution_actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
        )

    session.handoff("payment-agent", "PAYMENTS_NEED_ITEM_COMPARISON")

    session.assign("order-agent", "LOOKUP_ORDER_ITEMS")
    items_ev = await session.call_tool("order-agent", "get_order_items", order_id=order_id)
    if items_ev["data"].get("found") is False:
        session.handoff("order-agent", "ITEMS_NOT_FOUND")
        return _insufficient_output(
            cid,
            cause_code="ORDER_ITEMS_NOT_FOUND",
            evidence_refs=[
                order_ev["evidence_ref"],
                pay_ev["evidence_ref"],
                items_ev["evidence_ref"],
            ],
            confidence=0.3,
            order_ids=[order_id],
        )

    items = items_ev["data"].get("items") or []
    session.handoff("order-agent", "ITEMS_RETRIEVED")

    session.assign("policy-agent", "CHECK_POLICY_PAYMENTS")
    policy_ev = await session.call_tool("policy-agent", "get_policy", topic="payments")

    expected_total = _round2(
        sum(float(i["price"]) + float(i["freight_value"]) for i in items)
    )
    paid_total = _round2(sum(float(p["payment_value"]) for p in captured))
    diff = _round2(paid_total - expected_total)

    item_ids = [i["item_id"] for i in items if i.get("item_id")]
    seller_ids = sorted({i["seller_id"] for i in items if i.get("seller_id")})
    payment_refs = [p["payment_reference"] for p in captured if p.get("payment_reference")]
    refs = [
        order_ev["evidence_ref"],
        items_ev["evidence_ref"],
        pay_ev["evidence_ref"],
        policy_ev["evidence_ref"],
    ]

    if diff > 0.01:
        session.policy_decided("REFUND_OVERCHARGE", policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")
        entity_id = payment_refs[0] if len(payment_refs) == 1 else order_id
        return _build_output(
            cid,
            primary_issue="payment_mismatch",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            ranked_causes=[{"cause_code": "PAYMENT_OVERCHARGE", "rank": 1}],
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=refs,
            recommended_refund_brl=diff,
            refund_lines=[
                {
                    "reason_code": "OVERCHARGE_REFUND",
                    "amount_brl": diff,
                    "entity_id": entity_id,
                }
            ],
            resolution_actions=["REFUND_OVERCHARGE_DIFFERENCE", "NOTIFY_CUSTOMER"],
        )

    if abs(diff) <= 0.01 and len(captured) >= 2:
        session.policy_decided("VALID_SPLIT_PAYMENT", policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")
        return _build_output(
            cid,
            primary_issue="valid_split_payment",
            case_status="no_action",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            ranked_causes=[{"cause_code": "VALID_SPLIT_PAYMENT", "rank": 1}],
            responsible_parties=[{"party_type": "customer", "party_id": None}],
            evidence_refs=refs,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["EXPLAIN_SPLIT_PAYMENT"],
        )

    session.policy_decided("NO_PAYMENT_ANOMALY", policy_ev)
    session.handoff("policy-agent", "POLICY_APPLIED")
    return _build_output(
        cid,
        primary_issue="unsupported_claim",
        case_status="no_action",
        confidence=0.9,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        payment_references=payment_refs,
        ranked_causes=[{"cause_code": "PAYMENT_MATCHES_ORDER_TOTAL", "rank": 1}],
        responsible_parties=[{"party_type": "customer", "party_id": None}],
        evidence_refs=refs,
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["DENY_CLAIM_EXPLAIN_EVIDENCE"],
    )


async def _investigate_delivery_issue(
    session: _CaseSession,
    order_id: str,
    order_ev: dict[str, Any],
) -> dict[str, Any]:
    cid = session.case_id
    order_data = order_ev["data"]

    session.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_ev = await session.call_tool("shipment-agent", "get_shipment", order_id=order_id)
    ship_data = ship_ev["data"]
    if ship_data.get("found") is False:
        session.handoff("shipment-agent", "SHIPMENT_NOT_FOUND")
        return _insufficient_output(
            cid,
            cause_code="SHIPMENT_NOT_FOUND",
            evidence_refs=[order_ev["evidence_ref"], ship_ev["evidence_ref"]],
            confidence=0.3,
            order_ids=[order_id],
        )

    session.handoff("shipment-agent", "SHIPMENT_FOUND")
    shipment_id = ship_data.get("shipment_id")
    shipment_ids = [shipment_id] if shipment_id else []

    data_conflicts: list[dict[str, Any]] = []
    extra_refs: list[str] = []

    conflict_pairs = [
        ("delivered_at", "order_delivered_customer_date", "delivered_at"),
        ("handed_to_carrier_at", "order_delivered_carrier_date", "handed_to_carrier_at"),
        ("estimated_delivery_date", "order_estimated_delivery_date", "estimated_delivery_date"),
    ]
    detected_conflicts: list[str] = []
    for field_name, order_key, ship_key in conflict_pairs:
        order_val = _parse_dt(order_data.get(order_key))
        ship_val = _parse_dt(ship_data.get(ship_key))
        if order_val is not None and ship_val is not None and order_val != ship_val:
            detected_conflicts.append(field_name)

    if detected_conflicts:
        session.assign("policy-agent", "RESOLVE_DATA_CONFLICT")
        ds_policy_ev = await session.call_tool("policy-agent", "get_policy", topic="data_sources")
        session.policy_decided("PREFER_SHIPMENT_DELIVERY_DATE", ds_policy_ev)
        session.handoff("policy-agent", "DATA_CONFLICT_RESOLVED")
        extra_refs.append(ds_policy_ev["evidence_ref"])
        for field_name in detected_conflicts:
            data_conflicts.append(
                {
                    "field": field_name,
                    "sources": ["order", "shipment"],
                    "selected_source": "shipment",
                    "resolution_code": "AUTHORITATIVE_CARRIER_TRACKING",
                }
            )

    delivered_dt = _parse_dt(
        ship_data.get("delivered_at") or order_data.get("order_delivered_customer_date")
    )
    estimated_dt = _parse_dt(
        ship_data.get("estimated_delivery_date") or order_data.get("order_estimated_delivery_date")
    )

    if delivered_dt is None or estimated_dt is None:
        return _insufficient_output(
            cid,
            cause_code="DELIVERY_TIMESTAMPS_INCOMPLETE",
            evidence_refs=[order_ev["evidence_ref"], ship_ev["evidence_ref"], *extra_refs],
            confidence=0.3,
            order_ids=[order_id],
        )

    is_late = delivered_dt.date() > estimated_dt.date()

    session.assign("policy-agent", "CHECK_POLICY_LATE_DELIVERY")
    late_policy_ev = await session.call_tool("policy-agent", "get_policy", topic="late_delivery")

    if not is_late:
        session.policy_decided("DELIVERED_ON_TIME_UNSUPPORTED_CLAIM", late_policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")
        return _build_output(
            cid,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.95,
            order_ids=[order_id],
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "CLAIM_CONTRADICTED_BY_DELIVERY_EVIDENCE", "rank": 1}],
            responsible_parties=[{"party_type": "customer", "party_id": None}],
            evidence_refs=[
                order_ev["evidence_ref"],
                ship_ev["evidence_ref"],
                late_policy_ev["evidence_ref"],
                *extra_refs,
            ],
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["DENY_CLAIM_PROVIDE_DELIVERY_PROOF"],
        )

    session.handoff("policy-agent", "LATE_DELIVERY_CONFIRMED_NEED_ITEMS")

    session.assign("order-agent", "LOOKUP_ORDER_ITEMS")
    items_ev = await session.call_tool("order-agent", "get_order_items", order_id=order_id)
    if items_ev["data"].get("found") is False:
        session.handoff("order-agent", "ITEMS_NOT_FOUND")
        return _insufficient_output(
            cid,
            cause_code="ORDER_ITEMS_NOT_FOUND",
            evidence_refs=[
                order_ev["evidence_ref"],
                ship_ev["evidence_ref"],
                late_policy_ev["evidence_ref"],
                items_ev["evidence_ref"],
                *extra_refs,
            ],
            confidence=0.3,
            order_ids=[order_id],
        )

    items = items_ev["data"].get("items") or []
    session.handoff("order-agent", "ITEMS_RETRIEVED")

    handed_at = _parse_dt(
        ship_data.get("handed_to_carrier_at") or order_data.get("order_delivered_carrier_date")
    )
    limits = [dt for i in items if (dt := _parse_dt(i.get("shipping_limit_date"))) is not None]
    latest_limit = max(limits) if limits else _parse_dt(ship_data.get("shipping_limit_date"))

    seller_fault = (
        handed_at is not None and latest_limit is not None and handed_at > latest_limit
    )
    freight = _round2(sum(float(i["freight_value"]) for i in items))
    item_ids = [i["item_id"] for i in items if i.get("item_id")]
    seller_ids = sorted({i["seller_id"] for i in items if i.get("seller_id")})
    refund_lines = [
        {
            "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
            "amount_brl": freight,
            "entity_id": order_id,
        }
    ]
    refs = [
        order_ev["evidence_ref"],
        items_ev["evidence_ref"],
        ship_ev["evidence_ref"],
        late_policy_ev["evidence_ref"],
        *extra_refs,
    ]

    session.assign("policy-agent", "ASSIGN_LATE_DELIVERY_RESPONSIBILITY")
    if seller_fault:
        session.policy_decided("LATE_DELIVERY_SELLER_FAULT", late_policy_ev)
        session.handoff("policy-agent", "POLICY_APPLIED")
        parties = (
            [{"party_type": "seller", "party_id": sid} for sid in seller_ids[:_MAX_PARTIES]]
            if seller_ids
            else [{"party_type": "unknown", "party_id": None}]
        )
        return _build_output(
            cid,
            primary_issue="late_delivery_seller",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            shipment_ids=shipment_ids,
            ranked_causes=[{"cause_code": "SELLER_LATE_HANDOFF_TO_CARRIER", "rank": 1}],
            responsible_parties=parties,
            evidence_refs=refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=freight,
            refund_lines=refund_lines,
            resolution_actions=["REFUND_FREIGHT", "NOTIFY_SELLER_SLA_BREACH", "NOTIFY_CUSTOMER"],
        )

    session.policy_decided("LATE_DELIVERY_LOGISTICS_FAULT", late_policy_ev)
    session.handoff("policy-agent", "POLICY_APPLIED")
    return _build_output(
        cid,
        primary_issue="late_delivery_logistics",
        case_status="action_required",
        confidence=0.95,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        shipment_ids=shipment_ids,
        ranked_causes=[{"cause_code": "CARRIER_TRANSIT_DELAY", "rank": 1}],
        responsible_parties=[
            {"party_type": "logistics_provider", "party_id": ship_data.get("carrier_id")}
        ],
        evidence_refs=refs,
        data_conflicts=data_conflicts,
        recommended_refund_brl=freight,
        refund_lines=refund_lines,
        resolution_actions=["REFUND_FREIGHT", "ESCALATE_TO_CARRIER", "NOTIFY_CUSTOMER"],
    )


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinate specialist agents over MCP Evidence Gateway and verify output."""
    cid = case["case_id"]
    session = _CaseSession(cid, gateway, trace)

    order_ids = case.get("referenced_order_ids") or []
    session.assign("order-agent", "LOOKUP_ORDER")
    if not order_ids:
        session.handoff("order-agent", "NO_ORDER_ID")
        draft = _insufficient_output(
            cid,
            cause_code="NO_REFERENCED_ORDER_ID",
            evidence_refs=[],
            confidence=0.2,
        )
        return _verify_and_finalize(session, draft)

    order_id = order_ids[0]
    order_ev = await session.call_tool("order-agent", "get_order", order_id=order_id)
    order_data = order_ev["data"]
    if order_data.get("found") is False:
        session.handoff("order-agent", "ORDER_NOT_FOUND")
        draft = _insufficient_output(
            cid,
            cause_code="ORDER_NOT_FOUND",
            evidence_refs=[order_ev["evidence_ref"]],
            confidence=0.25,
        )
        return _verify_and_finalize(session, draft)

    session.handoff("order-agent", "ORDER_FOUND")

    status = str(order_data.get("order_status") or "").lower()
    intent = _classify_intent(case.get("customer_message") or "")

    if status == "canceled":
        draft = await _investigate_canceled_order(session, order_id, order_ev)
    elif status == "unavailable":
        draft = await _investigate_unavailable_order(session, order_id, order_ev)
    elif intent == "delivery":
        draft = await _investigate_delivery_issue(session, order_id, order_ev)
    elif intent == "payment":
        draft = await _investigate_payment_issue(session, order_id, order_ev)
    elif intent == "cancel_refund":
        session.assign("refund-agent", "CHECK_REFUNDS")
        refund_ev = await session.call_tool("refund-agent", "get_refunds", order_id=order_id)
        refunds = refund_ev["data"].get("refunds") or []
        if any(r.get("status") in {"failed", "pending"} for r in refunds):
            session.handoff("refund-agent", "REFUND_RECORD_FOUND")
            draft = await _investigate_canceled_order(session, order_id, order_ev)
        else:
            session.handoff("refund-agent", "NO_REFUND_ORDER_ACTIVE")
            if status == "delivered":
                draft = await _investigate_delivery_issue(session, order_id, order_ev)
            else:
                draft = await _investigate_payment_issue(session, order_id, order_ev)
    elif status == "delivered":
        draft = await _investigate_delivery_issue(session, order_id, order_ev)
    else:
        draft = await _investigate_payment_issue(session, order_id, order_ev)

    return _verify_and_finalize(session, draft)

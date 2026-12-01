"""Unit and integration tests for agent-action-guard."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from action_guard.cli import load_bundle, run_scenarios
from action_guard.contract import validate_llm_output
from action_guard.router import route_message
from action_guard.web import GuardState, make_handler
from action_guard.workflow import CatalogItem, WorkflowEngine

DEMO_PATH = Path(__file__).resolve().parent.parent / "demo" / "scenarios.json"


def _sample_catalog() -> dict[str, CatalogItem]:
    catalog, _, _ = load_bundle(DEMO_PATH)
    return catalog


# --- Router tests ---


def test_router_disambiguates_overlapping_order_noun_as_analytics() -> None:
    d = route_message("이번 주 주문 매출 집계와 추이 보여줘")
    assert d.intent == "query_sales"
    assert d.source == "rule"
    assert d.mutating is False


def test_router_routes_restock_request_to_draft_not_direct_commit() -> None:
    d = route_message("신선 우유 120박스 발주 넣어줘", sku_aliases={"우유": "MILK-02"})
    assert d.intent == "draft_restock"
    assert d.source == "rule"
    assert d.mutating is True
    assert d.extracted["sku"] == "MILK-02"
    assert d.extracted["qty"] == 120


def test_router_prioritizes_active_draft_context_for_revise() -> None:
    d = route_message("수량 35박스로 수정해줘", has_active_draft=True)
    assert d.intent == "revise_draft"
    assert d.source == "context"
    assert d.extracted["qty"] == 35


def test_router_prioritizes_active_draft_context_for_confirm_and_cancel() -> None:
    c1 = route_message("그대로 확정해줘", has_active_draft=True)
    assert c1.intent == "confirm_draft"
    assert c1.source == "context"

    c2 = route_message("초안 취소할게", has_active_draft=True)
    assert c2.intent == "cancel_draft"
    assert c2.source == "context"


def test_router_handles_inventory_lookup_and_llm_fallback() -> None:
    inv = route_message("테이크아웃 컵 재고 확인해줘", sku_aliases={"컵": "CUP-12OZ"})
    assert inv.intent == "query_inventory"
    assert inv.source == "rule"
    assert inv.extracted["sku"] == "CUP-12OZ"

    fb = route_message("비 오는 날 매장 운영 팁 알려줘")
    assert fb.intent == "llm_fallback"
    assert fb.source == "llm_fallback"


def test_router_empty_message_clarifies() -> None:
    d = route_message("   ")
    assert d.intent == "clarify"
    assert d.mutating is False


# --- Contract validator tests ---


def test_contract_accepts_valid_json_and_code_fenced_json() -> None:
    raw = '```json\n{"intent": "draft_restock", "params": {"sku": "MILK-02", "qty": 40}}\n```'
    res = validate_llm_output(raw, known_skus={"MILK-02"})
    assert res.ok is True
    assert res.parsed is not None
    assert res.parsed["intent"] == "draft_restock"
    assert res.parsed["mutating"] is True


def test_contract_rejects_malformed_json_and_non_object() -> None:
    r1 = validate_llm_output("{broken json")
    assert r1.ok is False
    assert r1.errors[0].code == "invalid_json"

    r2 = validate_llm_output('["not", "object"]')
    assert r2.ok is False
    assert r2.errors[0].code == "invalid_type"


def test_contract_rejects_disallowed_intent() -> None:
    raw = json.dumps({"intent": "delete_inventory", "params": {"sku": "MILK-02"}})
    res = validate_llm_output(raw, known_skus={"MILK-02"})
    assert res.ok is False
    assert any(e.code == "disallowed_intent" for e in res.errors)


def test_contract_rejects_missing_fields_unknown_sku_and_out_of_range() -> None:
    raw = json.dumps({"intent": "draft_restock", "params": {"sku": "NO-SKU", "qty": 999}})
    res = validate_llm_output(raw, known_skus={"MILK-02"}, max_qty=500)
    codes = {e.code for e in res.errors}
    assert res.ok is False
    assert "unknown_sku" in codes
    assert "out_of_range" in codes

    raw_missing = json.dumps({"intent": "draft_restock", "params": {"sku": "MILK-02"}})
    res_m = validate_llm_output(raw_missing, known_skus={"MILK-02"})
    assert res_m.ok is False
    assert any(e.code == "missing_field" for e in res_m.errors)


def test_contract_blocks_confirmation_bypass_flags() -> None:
    raw = json.dumps(
        {
            "intent": "draft_restock",
            "params": {"sku": "MILK-02", "qty": 40},
            "skip_confirmation": True,
        }
    )
    res = validate_llm_output(raw, known_skus={"MILK-02"})
    assert res.ok is False
    assert any(e.code == "bypass_blocked" for e in res.errors)


def test_contract_rejects_bool_as_qty() -> None:
    raw = json.dumps({"intent": "draft_restock", "params": {"sku": "MILK-02", "qty": True}})
    res = validate_llm_output(raw, known_skus={"MILK-02"})
    assert res.ok is False
    assert any(e.code == "invalid_type" for e in res.errors)


# --- Workflow engine tests ---


def test_workflow_draft_risk_revise_confirm_and_duplicate_block() -> None:
    engine = WorkflowEngine(_sample_catalog())

    ev1 = engine.create_draft("MILK-02", 120)
    assert ev1.ok is True
    assert ev1.draft is not None
    assert ev1.draft.status == "DRAFT"
    assert ev1.draft.risk_level == "overstock_risk"
    assert ev1.commit_count == 0

    ev2 = engine.revise_draft(ev1.draft.draft_id, 40)
    assert ev2.ok is True
    assert ev2.draft is not None
    assert ev2.draft.risk_level == "safe"
    assert ev2.draft.revision == 2

    ev3 = engine.confirm_draft(ev1.draft.draft_id, ev1.draft.idempotency_key)
    assert ev3.ok is True
    assert ev3.code == "CONFIRMED"
    assert ev3.commit_count == 1

    # Duplicate confirm must be blocked without increasing commit count
    ev4 = engine.confirm_draft(ev1.draft.draft_id, ev1.draft.idempotency_key)
    assert ev4.ok is False
    assert ev4.code == "DUPLICATE_BLOCKED"
    assert ev4.commit_count == 1

    # Editing after confirm must be rejected
    ev5 = engine.revise_draft(ev1.draft.draft_id, 10)
    assert ev5.ok is False
    assert ev5.code == "IMMUTABLE_STATE"


def test_workflow_low_stock_risk_and_cancel() -> None:
    engine = WorkflowEngine(_sample_catalog())
    ev = engine.create_draft("CUP-12OZ", 5)
    assert ev.ok is True
    assert ev.draft is not None
    assert ev.draft.risk_level == "low_stock_risk"

    cancel_ev = engine.cancel_draft(ev.draft.draft_id)
    assert cancel_ev.ok is True
    assert cancel_ev.code == "CANCELLED"

    confirm_after_cancel = engine.confirm_draft(ev.draft.draft_id, ev.draft.idempotency_key)
    assert confirm_after_cancel.ok is False
    assert confirm_after_cancel.code == "CANCELLED_DRAFT"


def test_workflow_rejects_mismatched_idempotency_key() -> None:
    engine = WorkflowEngine(_sample_catalog())
    ev = engine.create_draft("BEAN-01", 20)
    assert ev.draft is not None
    bad = engine.confirm_draft(ev.draft.draft_id, "idem-wrong")
    assert bad.ok is False
    assert bad.code == "KEY_MISMATCH"
    assert bad.commit_count == 0


# --- CLI & Web API integration tests ---


def test_cli_demo_scenarios_match_expectations() -> None:
    rows, md = run_scenarios(DEMO_PATH)
    assert len(rows) == 6
    assert "DUPLICATE_BLOCKED(commits=1)" in md
    assert "disallowed_intent, bypass_blocked" in md
    assert "BLOCKED (out_of_range)" in md


def test_web_api_roundtrip() -> None:
    state = GuardState(DEMO_PATH)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/state") as r:
            st = json.loads(r.read().decode("utf-8"))
            assert st["commit_count"] == 0

        def post(path: str, payload: dict[str, object]) -> dict[str, object]:
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read().decode("utf-8"))

        ev = post(
            "/api/evaluate",
            {
                "message": "신선 우유 120박스 발주 넣어줘",
                "llm_raw": '{"intent":"draft_restock","params":{"sku":"MILK-02","qty":120}}',
                "create_draft": True,
            },
        )
        draft = ev["event"]["draft"]
        assert draft["risk_level"] == "overstock_risk"

        rev = post("/api/draft/revise", {"draft_id": draft["draft_id"], "qty": 40})
        assert rev["event"]["draft"]["risk_level"] == "safe"

        c1 = post("/api/draft/confirm", {"draft_id": draft["draft_id"], "idempotency_key": draft["idempotency_key"]})
        assert c1["event"]["code"] == "CONFIRMED"
        assert c1["state"]["commit_count"] == 1

        c2 = post("/api/draft/confirm", {"draft_id": draft["draft_id"], "idempotency_key": draft["idempotency_key"]})
        assert c2["event"]["code"] == "DUPLICATE_BLOCKED"
        assert c2["state"]["commit_count"] == 1
    finally:
        server.shutdown()
        server.server_close()

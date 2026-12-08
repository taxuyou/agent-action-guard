# agent-action-guard

상태를 바꾸는 AI Agent 액션 앞에 규칙 우선 라우팅, JSON 계약 검증, `Draft → Revise → Confirm` 2단계 확정과 중복 실행 차단(idempotency)을 두는 Python 가드레일 라이브러리입니다.

English: deterministic-first intent router, strict JSON contract validator, and two-phase Draft → Revise → Confirm state machine with idempotency protection for state-changing AI agents.

```text
$ python -m action_guard --scenarios demo/scenarios.json
# agent-action-guard scenario report

Scenarios checked: **6**

| ID | Route (source) | Contract | Workflow / Guard Result |
|---|---|---|---|
| `s01` | `draft_restock` (`rule`) | PASS | DRAFT_CREATED(overstock_risk) -> DRAFT_REVISED(safe) -> CONFIRMED(commits=1) -> DUPLICATE_BLOCKED(commits=1) |
| `s02` | `query_sales` (`rule`) | PASS | - |
| `s03` | `llm_fallback` (`llm_fallback`) | BLOCKED (disallowed_intent, bypass_blocked) | - |
| `s04` | `draft_restock` (`rule`) | BLOCKED (out_of_range) | - |
| `s05` | `revise_draft` (`context`) | PASS | - |
| `s06` | `query_inventory` (`rule`) | PASS | - |
```

## 왜 필요한가

업무 API에 연결된 Agent에서 LLM에게 의도 분류와 상태 변경 실행을 한꺼번에 맡기면 세 가지 문제가 반복됩니다.

1. **겹치는 도메인 단어 오분류**: 같은 `"주문"`이라도 `"이번 주 주문 매출 집계"`는 읽기 전용 조회이고, `"우유 120박스 발주"`는 상태 변경 액션입니다.
2. **계약 이탈과 확정 우회**: LLM이 허용 목록 밖의 의도(`delete_inventory`)를 출력하거나, 허용 범위를 넘긴 수량·확정 우회 플래그를 보냅니다.
3. **재시도·이중 클릭으로 인한 중복 반영**: 도구 호출 재시도나 중복 확정 요청이 그대로 실행되면 발주·결제가 두 번 반영됩니다.

`agent-action-guard`는 이 경계를 코드로 고정합니다.

| 계층 | 모듈 | 역할 |
|---|---|---|
| 라우터 | `action_guard/router.py` | 진행 중인 초안 컨텍스트와 명시 규칙을 LLM보다 먼저 적용 |
| 계약 검증 | `action_guard/contract.py` | JSON 파싱, 허용 의도 화이트리스트, 필수 필드·수량 범위·확정 우회 검사 |
| 상태 머신 | `action_guard/workflow.py` | `DRAFT → CONFIRMED / CANCELLED`, 수량 수정 시 위험도 재계산, `idempotency_key` 중복 확정 차단 |

## 빠른 시작

외부 런타임 의존성 없이 Python 3.10+ 표준 라이브러리로 동작합니다.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/pytest -q
```

### 시나리오 검증 CLI

```bash
python -m action_guard --scenarios demo/scenarios.json --out report.md
```

### 로컬 웹 플레이그라운드

```bash
python -m action_guard.web --scenarios demo/scenarios.json --port 8767
# http://127.0.0.1:8767
```

예제 카탈로그와 시나리오(`demo/scenarios.json`)는 모두 가상의 카페 원부자재 데이터입니다.

## 코드 사용 예

```python
from action_guard import CatalogItem, WorkflowEngine, route_message, validate_llm_output

decision = route_message("이번 주 주문 매출 집계 보여줘")
# RouteDecision(intent='query_sales', source='rule', mutating=False, ...)

check = validate_llm_output(
    '{"intent": "draft_restock", "params": {"sku": "MILK-02", "qty": 120}}',
    known_skus={"MILK-02"},
)
assert check.ok

engine = WorkflowEngine({
    "MILK-02": CatalogItem("MILK-02", "신선 우유 1L", on_hand=18, daily_usage=15.0, shelf_life_days=5, unit_cost=16000, recommended_qty=40),
})
draft_ev = engine.create_draft("MILK-02", 120)          # risk_level == "overstock_risk", commits == 0
revise_ev = engine.revise_draft(draft_ev.draft.draft_id, 40)  # risk_level == "safe"
ok_ev = engine.confirm_draft(draft_ev.draft.draft_id, draft_ev.draft.idempotency_key)      # CONFIRMED, commits == 1
dup_ev = engine.confirm_draft(draft_ev.draft.draft_id, draft_ev.draft.idempotency_key)     # DUPLICATE_BLOCKED, commits == 1
```

## 라이선스

MIT

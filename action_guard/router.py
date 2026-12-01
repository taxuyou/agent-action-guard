"""Deterministic-first intent router separating read-only analytics from state changes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class RouteDecision:
    intent: str
    source: str  # "context" | "rule" | "llm_fallback"
    mutating: bool
    reason: str
    extracted: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "intent": self.intent,
            "source": self.source,
            "mutating": self.mutating,
            "reason": self.reason,
            "extracted": dict(self.extracted),
        }


_CONFIRM_RE = re.compile(r"(확정|승인|진행해|그대로\s*발주|confirm|approve|commit)", re.I)
_CANCEL_RE = re.compile(r"(취소|중단|보류|cancel|abort|discard)", re.I)
_REVISE_RE = re.compile(
    r"(수량|개수|박스|개|qty|quantity).{0,16}?(\d+)|(\d+)\s*(개|박스|팩|병|통)?\s*(로|으로)\s*(변경|수정|바꿔|조정|줄여|늘려)",
    re.I,
)
_ANALYTICS_RE = re.compile(
    r"(매출|집계|추이|비교|통계|합계|현황|분석|얼마|건수|KPI|리포트|sales|revenue|summary|trend|analytics|report)",
    re.I,
)
_RESTOCK_RE = re.compile(
    r"(발주|재주문|입고\s*요청|주문\s*넣|주문\s*생성|초안|restock|purchase\s*order|reorder|create\s*order)",
    re.I,
)
_INVENTORY_RE = re.compile(
    r"(재고|품절|남은\s*수량|소진|유통기한|stock|inventory|stockout)",
    re.I,
)
_SKU_RE = re.compile(r"\b([A-Z]{2,8}-[A-Z0-9]{2,8})\b")
_QTY_RE = re.compile(r"(?<![A-Z0-9-])(\d{1,5})\s*(개|박스|팩|병|통|box|boxes|ea|units?)?(?![A-Z0-9-])", re.I)


def _extract_qty(text: str) -> int | None:
    m = _REVISE_RE.search(text)
    if m:
        raw = m.group(2) or m.group(3)
        if raw is not None:
            return int(raw)
    cleaned = _SKU_RE.sub(" ", text)
    matches = _QTY_RE.findall(cleaned)
    for num, unit in matches:
        if unit:
            return int(num)
    if len(matches) == 1:
        return int(matches[0][0])
    return None


def _extract_sku(text: str, sku_aliases: dict[str, str] | None = None) -> str | None:
    m = _SKU_RE.search(text.upper())
    if m:
        return m.group(1)
    if sku_aliases:
        lower = text.lower()
        for alias, sku in sku_aliases.items():
            if alias.lower() in lower:
                return sku
    return None


def route_message(
    message: str,
    *,
    has_active_draft: bool = False,
    sku_aliases: dict[str, str] | None = None,
) -> RouteDecision:
    """Classify user text deterministically before falling back to an LLM planner.

    Priority:
    1. Active draft context controls (confirm / cancel / revise quantity)
    2. Disambiguation of overlapping business nouns (e.g. '주문' analytics vs restock)
    3. Direct read-only inventory lookup
    4. LLM fallback for open-ended or multi-clause requests
    """
    text = message.strip()
    if not text:
        return RouteDecision(
            intent="clarify",
            source="rule",
            mutating=False,
            reason="빈 입력은 처리하지 않고 되묻기로 분기",
        )

    # 1) Conversation context wins when a draft is waiting for review
    if has_active_draft:
        if _CANCEL_RE.search(text):
            return RouteDecision(
                intent="cancel_draft",
                source="context",
                mutating=True,
                reason="진행 중인 초안(Draft) 상태에서 취소 의사 감지",
            )
        if _CONFIRM_RE.search(text) and not _REVISE_RE.search(text):
            return RouteDecision(
                intent="confirm_draft",
                source="context",
                mutating=True,
                reason="진행 중인 초안(Draft) 상태에서 확정 의사 감지",
            )
        if _REVISE_RE.search(text):
            qty = _extract_qty(text)
            if qty is not None:
                return RouteDecision(
                    intent="revise_draft",
                    source="context",
                    mutating=True,
                    reason="진행 중인 초안의 수량 수정 요청을 컨텍스트 규칙으로 분류",
                    extracted={"qty": qty},
                )

    has_analytics = bool(_ANALYTICS_RE.search(text))
    has_restock = bool(_RESTOCK_RE.search(text))
    has_inventory = bool(_INVENTORY_RE.search(text))

    # 2) Disambiguate overlapping domain word ('주문' 매출 집계 vs 발주 요청)
    if has_analytics and not has_restock:
        return RouteDecision(
            intent="query_sales",
            source="rule",
            mutating=False,
            reason="매출·집계·비교 키워드 우선 매칭 — 상태 변경 없는 조회 경로로 고정",
        )

    if has_restock and not has_analytics:
        extracted: dict[str, object] = {}
        sku = _extract_sku(text, sku_aliases)
        qty = _extract_qty(text)
        if sku is not None:
            extracted["sku"] = sku
        if qty is not None:
            extracted["qty"] = qty
        return RouteDecision(
            intent="draft_restock",
            source="rule",
            mutating=True,
            reason="발주·재주문 요청 감지 — 직접 실행 대신 초안(Draft) 생성 단계로 라우팅",
            extracted=extracted,
        )

    if has_inventory and not has_restock and not has_analytics:
        extracted = {}
        sku = _extract_sku(text, sku_aliases)
        if sku is not None:
            extracted["sku"] = sku
        return RouteDecision(
            intent="query_inventory",
            source="rule",
            mutating=False,
            reason="재고·품절 조회 키워드 매칭 — 읽기 전용 경로",
            extracted=extracted,
        )

    return RouteDecision(
        intent="llm_fallback",
        source="llm_fallback",
        mutating=False,
        reason="복합·모호 질의 — LLM JSON 플래너로 위임 후 계약 검증 수행",
    )

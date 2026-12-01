"""Two-phase Draft -> Revise -> Confirm workflow engine with risk and idempotency checks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field


@dataclass(frozen=True)
class CatalogItem:
    sku: str
    name: str
    on_hand: int
    daily_usage: float
    shelf_life_days: int
    unit_cost: int
    recommended_qty: int

    def to_dict(self) -> dict[str, object]:
        return {
            "sku": self.sku,
            "name": self.name,
            "on_hand": self.on_hand,
            "daily_usage": self.daily_usage,
            "shelf_life_days": self.shelf_life_days,
            "unit_cost": self.unit_cost,
            "recommended_qty": self.recommended_qty,
        }


@dataclass
class DraftAction:
    draft_id: str
    sku: str
    item_name: str
    qty: int
    status: str  # "DRAFT" | "CONFIRMED" | "CANCELLED"
    idempotency_key: str
    projected_stock: int
    days_of_cover: float
    risk_level: str  # "safe" | "low_stock_risk" | "overstock_risk"
    risk_reason: str
    total_cost: int
    revision: int = 1

    def to_dict(self) -> dict[str, object]:
        return {
            "draft_id": self.draft_id,
            "sku": self.sku,
            "item_name": self.item_name,
            "qty": self.qty,
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "projected_stock": self.projected_stock,
            "days_of_cover": self.days_of_cover,
            "risk_level": self.risk_level,
            "risk_reason": self.risk_reason,
            "total_cost": self.total_cost,
            "revision": self.revision,
        }


@dataclass(frozen=True)
class WorkflowEvent:
    ok: bool
    code: str
    message: str
    draft: DraftAction | None = None
    commit_count: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "draft": self.draft.to_dict() if self.draft else None,
            "commit_count": self.commit_count,
        }


def evaluate_risk(item: CatalogItem, qty: int) -> tuple[int, float, str, str]:
    projected = item.on_hand + qty
    daily = max(item.daily_usage, 0.1)
    days = round(projected / daily, 1)
    if days > item.shelf_life_days:
        return (
            projected,
            days,
            "overstock_risk",
            f"예상 소진 {days}일 > 보관 한계 {item.shelf_life_days}일 (폐기·과잉 위험)",
        )
    if days < 2.0:
        return (
            projected,
            days,
            "low_stock_risk",
            f"예상 소진 {days}일 < 안전 기준 2.0일 (품절 위험)",
        )
    return (
        projected,
        days,
        "safe",
        f"예상 소진 {days}일 (안전 범위 2.0~{item.shelf_life_days}일)",
    )


class WorkflowEngine:
    """In-memory two-phase action guard enforcing Draft -> Revise -> Confirm & idempotency."""

    def __init__(self, catalog: dict[str, CatalogItem]) -> None:
        self.catalog: dict[str, CatalogItem] = dict(catalog)
        self.drafts: dict[str, DraftAction] = {}
        self.committed_keys: dict[str, str] = {}  # idempotency_key -> draft_id
        self.commits: list[dict[str, object]] = []
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"DRF-{self._seq:03d}"

    def _make_key(self, draft_id: str, sku: str) -> str:
        digest = hashlib.sha256(f"{draft_id}:{sku}".encode("utf-8")).hexdigest()[:12]
        return f"idem-{digest}"

    def create_draft(self, sku: str, qty: int) -> WorkflowEvent:
        item = self.catalog.get(sku)
        if item is None:
            return WorkflowEvent(
                ok=False,
                code="UNKNOWN_SKU",
                message=f"알 수 없는 품목 '{sku}'입니다.",
                commit_count=len(self.commits),
            )
        if qty <= 0:
            return WorkflowEvent(
                ok=False,
                code="INVALID_QTY",
                message="수량은 1 이상이어야 합니다.",
                commit_count=len(self.commits),
            )

        draft_id = self._next_id()
        projected, days, risk_level, risk_reason = evaluate_risk(item, qty)
        draft = DraftAction(
            draft_id=draft_id,
            sku=sku,
            item_name=item.name,
            qty=qty,
            status="DRAFT",
            idempotency_key=self._make_key(draft_id, sku),
            projected_stock=projected,
            days_of_cover=days,
            risk_level=risk_level,
            risk_reason=risk_reason,
            total_cost=qty * item.unit_cost,
        )
        self.drafts[draft_id] = draft
        return WorkflowEvent(
            ok=True,
            code="DRAFT_CREATED",
            message=f"초안 {draft_id} 생성 ({item.name} {qty}개, 확정 전 미반영)",
            draft=draft,
            commit_count=len(self.commits),
        )

    def revise_draft(self, draft_id: str, qty: int) -> WorkflowEvent:
        draft = self.drafts.get(draft_id)
        if draft is None:
            return WorkflowEvent(
                ok=False,
                code="NOT_FOUND",
                message=f"초안 '{draft_id}'을 찾을 수 없습니다.",
                commit_count=len(self.commits),
            )
        if draft.status != "DRAFT":
            return WorkflowEvent(
                ok=False,
                code="IMMUTABLE_STATE",
                message=f"상태가 '{draft.status}'인 초안은 수정할 수 없습니다.",
                draft=draft,
                commit_count=len(self.commits),
            )
        if qty <= 0:
            return WorkflowEvent(
                ok=False,
                code="INVALID_QTY",
                message="수량은 1 이상이어야 합니다.",
                draft=draft,
                commit_count=len(self.commits),
            )

        item = self.catalog[draft.sku]
        projected, days, risk_level, risk_reason = evaluate_risk(item, qty)
        draft.qty = qty
        draft.projected_stock = projected
        draft.days_of_cover = days
        draft.risk_level = risk_level
        draft.risk_reason = risk_reason
        draft.total_cost = qty * item.unit_cost
        draft.revision += 1
        return WorkflowEvent(
            ok=True,
            code="DRAFT_REVISED",
            message=f"초안 {draft_id} 수량 {qty}개로 변경 · 위험도 재계산({risk_level})",
            draft=draft,
            commit_count=len(self.commits),
        )

    def confirm_draft(self, draft_id: str, idempotency_key: str) -> WorkflowEvent:
        if idempotency_key in self.committed_keys:
            existing_id = self.committed_keys[idempotency_key]
            existing = self.drafts.get(existing_id)
            return WorkflowEvent(
                ok=False,
                code="DUPLICATE_BLOCKED",
                message=f"중복 확정 차단: 키 '{idempotency_key}'는 이미 {existing_id}에서 반영되었습니다.",
                draft=existing,
                commit_count=len(self.commits),
            )

        draft = self.drafts.get(draft_id)
        if draft is None:
            return WorkflowEvent(
                ok=False,
                code="NOT_FOUND",
                message=f"초안 '{draft_id}'을 찾을 수 없습니다.",
                commit_count=len(self.commits),
            )
        if draft.status == "CONFIRMED":
            return WorkflowEvent(
                ok=False,
                code="DUPLICATE_BLOCKED",
                message=f"중복 확정 차단: {draft_id}는 이미 확정되었습니다.",
                draft=draft,
                commit_count=len(self.commits),
            )
        if draft.status == "CANCELLED":
            return WorkflowEvent(
                ok=False,
                code="CANCELLED_DRAFT",
                message=f"취소된 초안 {draft_id}는 확정할 수 없습니다.",
                draft=draft,
                commit_count=len(self.commits),
            )
        if idempotency_key != draft.idempotency_key:
            return WorkflowEvent(
                ok=False,
                code="KEY_MISMATCH",
                message="idempotency_key가 초안 키와 일치하지 않습니다.",
                draft=draft,
                commit_count=len(self.commits),
            )

        draft.status = "CONFIRMED"
        self.committed_keys[idempotency_key] = draft_id
        self.commits.append(
            {
                "draft_id": draft_id,
                "sku": draft.sku,
                "qty": draft.qty,
                "total_cost": draft.total_cost,
                "idempotency_key": idempotency_key,
            }
        )
        return WorkflowEvent(
            ok=True,
            code="CONFIRMED",
            message=f"{draft_id} 확정 완료 ({draft.item_name} {draft.qty}개 반영, 누적 확정 {len(self.commits)}건)",
            draft=draft,
            commit_count=len(self.commits),
        )

    def cancel_draft(self, draft_id: str) -> WorkflowEvent:
        draft = self.drafts.get(draft_id)
        if draft is None:
            return WorkflowEvent(
                ok=False,
                code="NOT_FOUND",
                message=f"초안 '{draft_id}'을 찾을 수 없습니다.",
                commit_count=len(self.commits),
            )
        if draft.status != "DRAFT":
            return WorkflowEvent(
                ok=False,
                code="IMMUTABLE_STATE",
                message=f"상태가 '{draft.status}'인 초안은 취소할 수 없습니다.",
                draft=draft,
                commit_count=len(self.commits),
            )
        draft.status = "CANCELLED"
        return WorkflowEvent(
            ok=True,
            code="CANCELLED",
            message=f"초안 {draft_id} 취소 완료 (상태 미반영)",
            draft=draft,
            commit_count=len(self.commits),
        )

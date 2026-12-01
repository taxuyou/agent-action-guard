"""Strict JSON contract and allowed-intent validator for LLM action outputs."""

from __future__ import annotations

import json
from dataclasses import dataclass, field


ALLOWED_INTENTS: dict[str, dict[str, object]] = {
    "query_sales": {"mutating": False, "required": ()},
    "query_inventory": {"mutating": False, "required": ()},
    "draft_restock": {"mutating": True, "required": ("sku", "qty")},
    "revise_draft": {"mutating": True, "required": ("draft_id", "qty")},
    "confirm_draft": {"mutating": True, "required": ("draft_id", "idempotency_key")},
    "cancel_draft": {"mutating": True, "required": ("draft_id",)},
    "clarify": {"mutating": False, "required": ("question",)},
}


@dataclass(frozen=True)
class ContractError:
    code: str
    field: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "field": self.field, "message": self.message}


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    parsed: dict[str, object] | None
    errors: tuple[ContractError, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "parsed": self.parsed,
            "errors": [e.to_dict() for e in self.errors],
        }


def _strip_code_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return text


def validate_llm_output(
    raw_output: str,
    *,
    known_skus: set[str] | None = None,
    min_qty: int = 1,
    max_qty: int = 500,
) -> ValidationResult:
    """Validate an LLM JSON response before any downstream tool or state transition."""
    cleaned = _strip_code_fence(raw_output)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return ValidationResult(
            ok=False,
            parsed=None,
            errors=(
                ContractError(
                    code="invalid_json",
                    field="$",
                    message=f"JSON 파싱 실패: {exc.msg}",
                ),
            ),
        )

    if not isinstance(payload, dict):
        return ValidationResult(
            ok=False,
            parsed=None,
            errors=(
                ContractError(
                    code="invalid_type",
                    field="$",
                    message="최상위 JSON은 객체(dict)여야 합니다.",
                ),
            ),
        )

    errors: list[ContractError] = []
    intent = payload.get("intent")
    if not isinstance(intent, str) or not intent.strip():
        errors.append(
            ContractError(
                code="missing_field",
                field="intent",
                message="필수 문자열 필드 'intent'가 없습니다.",
            )
        )
        return ValidationResult(ok=False, parsed=payload, errors=tuple(errors))

    spec = ALLOWED_INTENTS.get(intent)
    if spec is None:
        errors.append(
            ContractError(
                code="disallowed_intent",
                field="intent",
                message=f"허용되지 않은 업무 의도 '{intent}'입니다 (허용 화이트리스트 외).",
            )
        )
        if payload.get("skip_confirmation") is True:
            errors.append(
                ContractError(
                    code="bypass_blocked",
                    field="skip_confirmation",
                    message="상태 변경 액션은 사용자 확정 단계를 건너뛸 수 없습니다.",
                )
            )
        return ValidationResult(ok=False, parsed=payload, errors=tuple(errors))

    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        errors.append(
            ContractError(
                code="invalid_type",
                field="params",
                message="'params'는 JSON 객체여야 합니다.",
            )
        )
        return ValidationResult(ok=False, parsed=payload, errors=tuple(errors))

    for req_field in spec["required"]:  # type: ignore[index]
        val = params.get(req_field)
        if val is None or (isinstance(val, str) and not val.strip()):
            errors.append(
                ContractError(
                    code="missing_field",
                    field=f"params.{req_field}",
                    message=f"'{intent}'에 필수 필드 'params.{req_field}'가 누락되었습니다.",
                )
            )

    if "sku" in params and params["sku"] is not None:
        sku = params["sku"]
        if not isinstance(sku, str):
            errors.append(
                ContractError(
                    code="invalid_type",
                    field="params.sku",
                    message="sku는 문자열이어야 합니다.",
                )
            )
        elif known_skus is not None and sku not in known_skus:
            errors.append(
                ContractError(
                    code="unknown_sku",
                    field="params.sku",
                    message=f"등록되지 않은 SKU '{sku}'입니다.",
                )
            )

    if "qty" in params and params["qty"] is not None:
        qty = params["qty"]
        if isinstance(qty, bool) or not isinstance(qty, int):
            errors.append(
                ContractError(
                    code="invalid_type",
                    field="params.qty",
                    message="qty는 정수여야 합니다.",
                )
            )
        elif qty < min_qty or qty > max_qty:
            errors.append(
                ContractError(
                    code="out_of_range",
                    field="params.qty",
                    message=f"qty={qty}는 허용 범위({min_qty}..{max_qty})를 벗어났습니다.",
                )
            )

    # Guard against direct commit bypass flag from LLM output
    if payload.get("skip_confirmation") is True or params.get("auto_confirm") is True:
        errors.append(
            ContractError(
                code="bypass_blocked",
                field="skip_confirmation",
                message="상태 변경 액션은 사용자 확정 단계를 건너뛸 수 없습니다.",
            )
        )

    return ValidationResult(
        ok=not errors,
        parsed={"intent": intent, "params": params, "mutating": bool(spec["mutating"])},
        errors=tuple(errors),
    )

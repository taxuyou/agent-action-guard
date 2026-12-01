"""CLI runner for agent-action-guard scenario verification."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from action_guard.contract import validate_llm_output
from action_guard.router import route_message
from action_guard.workflow import CatalogItem, WorkflowEngine


def load_bundle(path: Path) -> tuple[dict[str, CatalogItem], dict[str, str], list[dict[str, object]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    catalog = {
        item["sku"]: CatalogItem(
            sku=item["sku"],
            name=item["name"],
            on_hand=int(item["on_hand"]),
            daily_usage=float(item["daily_usage"]),
            shelf_life_days=int(item["shelf_life_days"]),
            unit_cost=int(item["unit_cost"]),
            recommended_qty=int(item["recommended_qty"]),
        )
        for item in data["catalog"]
    }
    aliases = dict(data.get("aliases", {}))
    scenarios = list(data.get("scenarios", []))
    return catalog, aliases, scenarios


def run_scenarios(path: Path) -> tuple[list[dict[str, object]], str]:
    catalog, aliases, scenarios = load_bundle(path)
    known_skus = set(catalog)
    rows: list[dict[str, object]] = []

    for sc in scenarios:
        route = route_message(
            str(sc["message"]),
            has_active_draft=bool(sc.get("has_active_draft", False)),
            sku_aliases=aliases,
        )
        contract = validate_llm_output(str(sc["llm_raw"]), known_skus=known_skus)

        workflow_steps: list[str] = []
        if contract.ok and contract.parsed and contract.parsed["intent"] == "draft_restock":
            engine = WorkflowEngine(catalog)
            params = contract.parsed["params"]
            ev1 = engine.create_draft(str(params["sku"]), int(params["qty"]))  # type: ignore[index]
            workflow_steps.append(f"{ev1.code}({ev1.draft.risk_level})" if ev1.draft else ev1.code)
            if ev1.draft:
                if "revise_qty" in sc:
                    ev2 = engine.revise_draft(ev1.draft.draft_id, int(sc["revise_qty"]))  # type: ignore[arg-type]
                    workflow_steps.append(f"{ev2.code}({ev2.draft.risk_level})" if ev2.draft else ev2.code)
                ev3 = engine.confirm_draft(ev1.draft.draft_id, ev1.draft.idempotency_key)
                workflow_steps.append(f"{ev3.code}(commits={ev3.commit_count})")
                ev4 = engine.confirm_draft(ev1.draft.draft_id, ev1.draft.idempotency_key)
                workflow_steps.append(f"{ev4.code}(commits={ev4.commit_count})")

        rows.append(
            {
                "id": sc["id"],
                "title": sc["title"],
                "route": route.to_dict(),
                "contract": contract.to_dict(),
                "workflow_steps": workflow_steps,
            }
        )

    lines = [
        "# agent-action-guard scenario report",
        "",
        f"Scenarios checked: **{len(rows)}**",
        "",
        "| ID | Route (source) | Contract | Workflow / Guard Result |",
        "|---|---|---|---|",
    ]
    for r in rows:
        route_d = r["route"]
        contract_d = r["contract"]
        c_text = "PASS" if contract_d["ok"] else "BLOCKED (" + ", ".join(e["code"] for e in contract_d["errors"]) + ")"
        wf_text = " -> ".join(r["workflow_steps"]) if r["workflow_steps"] else "-"
        lines.append(
            f"| `{r['id']}` | `{route_d['intent']}` (`{route_d['source']}`) | {c_text} | {wf_text} |"
        )
    lines.append("")
    return rows, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify routing, contract, and workflow guard scenarios.")
    parser.add_argument("--scenarios", required=True, help="Path to scenarios JSON file")
    parser.add_argument("--out", help="Optional Markdown report output path")
    args = parser.parse_args(argv)

    _, md = run_scenarios(Path(args.scenarios))
    if args.out:
        Path(args.out).write_text(md, encoding="utf-8")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

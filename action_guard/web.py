"""Local web playground for agent-action-guard (stdlib http.server, zero external deps)."""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from action_guard.cli import load_bundle
from action_guard.contract import validate_llm_output
from action_guard.router import route_message
from action_guard.workflow import CatalogItem, WorkflowEngine

STATIC_DIR = Path(__file__).parent / "static"


class GuardState:
    def __init__(self, bundle_path: Path) -> None:
        self.bundle_path = bundle_path
        self.catalog, self.aliases, self.scenarios = load_bundle(bundle_path)
        self.engine = WorkflowEngine(self.catalog)

    def reset(self) -> None:
        self.engine = WorkflowEngine(self.catalog)

    def snapshot(self) -> dict[str, Any]:
        active = next((d for d in reversed(list(self.engine.drafts.values())) if d.status == "DRAFT"), None)
        latest = next(iter(reversed(list(self.engine.drafts.values()))), None)
        return {
            "catalog": [c.to_dict() for c in self.catalog.values()],
            "scenarios": self.scenarios,
            "active_draft": active.to_dict() if active else None,
            "latest_draft": latest.to_dict() if latest else None,
            "commits": list(self.engine.commits),
            "commit_count": len(self.engine.commits),
        }


def make_handler(state: GuardState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                html = (STATIC_DIR / "index.html").read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if self.path == "/api/state":
                self._send_json(state.snapshot())
                return
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            body = self._read_json()

            if self.path == "/api/reset":
                state.reset()
                self._send_json({"ok": True, "state": state.snapshot()})
                return

            if self.path == "/api/evaluate":
                message = str(body.get("message", ""))
                llm_raw = str(body.get("llm_raw", ""))
                has_active = bool(body.get("has_active_draft", False))
                auto_draft = bool(body.get("create_draft", False))

                route = route_message(
                    message,
                    has_active_draft=has_active,
                    sku_aliases=state.aliases,
                )
                contract = validate_llm_output(llm_raw, known_skus=set(state.catalog))
                event = None
                if auto_draft and contract.ok and contract.parsed and contract.parsed["intent"] == "draft_restock":
                    params = contract.parsed["params"]
                    event = state.engine.create_draft(str(params["sku"]), int(params["qty"])).to_dict()  # type: ignore[index]

                self._send_json(
                    {
                        "route": route.to_dict(),
                        "contract": contract.to_dict(),
                        "event": event,
                        "state": state.snapshot(),
                    }
                )
                return

            if self.path == "/api/draft/revise":
                draft_id = str(body.get("draft_id", ""))
                qty = int(body.get("qty", 0))
                ev = state.engine.revise_draft(draft_id, qty)
                self._send_json({"event": ev.to_dict(), "state": state.snapshot()})
                return

            if self.path == "/api/draft/confirm":
                draft_id = str(body.get("draft_id", ""))
                idem_key = str(body.get("idempotency_key", ""))
                ev = state.engine.confirm_draft(draft_id, idem_key)
                self._send_json({"event": ev.to_dict(), "state": state.snapshot()})
                return

            if self.path == "/api/draft/cancel":
                draft_id = str(body.get("draft_id", ""))
                ev = state.engine.cancel_draft(draft_id)
                self._send_json({"event": ev.to_dict(), "state": state.snapshot()})
                return

            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local web playground for agent-action-guard.")
    parser.add_argument("--scenarios", default="demo/scenarios.json")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args(argv)

    state = GuardState(Path(args.scenarios))
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(f"agent-action-guard web running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

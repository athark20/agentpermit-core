"""Serve :class:`~agentpermit.testing.FakeGateway` over HTTP on localhost.

For trying the SDK and the examples on a machine with neither Docker nor .NET::

    python -m agentpermit.testing.server --port 8080 --agent demo-agent

It listens on the same paths as ``docker compose up`` (the real gateway's standalone
mode), so the README quickstart's ``curl`` commands work against it too.

Like a fresh gateway it registers the whole action catalogue and has rules for refunds
only, so any other action is denied until it has a rule. To try the other domains::

    python -m agentpermit.testing.server --policy sample                 # a rule for every action
    python -m agentpermit.testing.server --policy my-rules.json          # your own snapshot
    python -m agentpermit.testing.server --policy sample --domain Banking --domain HR

.. warning:: A test double. It binds to 127.0.0.1 only and enforces nothing real.
"""

from __future__ import annotations

import argparse
import json
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import catalog
from .fake_gateway import BASELINE_POLICY, FakeGateway

__all__ = ["serve", "make_server", "build_gateway", "main"]


def _handler_for(gateway: FakeGateway, quiet: bool) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _dispatch(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            path = self.path.split("?", 1)[0]
            try:
                status, headers, payload = gateway.handle(self.command, path, dict(self.headers.items()), body)
            except Exception:  # an injected transport fault: drop the connection, as a network would
                self.close_connection = True
                self.connection.close()
                return
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_DELETE = _dispatch

        def log_message(self, format: str, *args: object) -> None:
            if not quiet:
                super().log_message(format, *args)

    return Handler


def make_server(gateway: FakeGateway, port: int = 0, *, quiet: bool = True) -> ThreadingHTTPServer:
    """An HTTP server for ``gateway`` on 127.0.0.1 (``port=0`` picks a free port)."""
    return ThreadingHTTPServer(("127.0.0.1", port), _handler_for(gateway, quiet))


class _Running:
    def __init__(self, server: ThreadingHTTPServer, thread: threading.Thread) -> None:
        self.server = server
        self.thread = thread
        self.url = f"http://127.0.0.1:{server.server_address[1]}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def __enter__(self) -> _Running:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


def serve(gateway: FakeGateway, port: int = 0, *, quiet: bool = True) -> _Running:
    """Start serving ``gateway`` on a background thread. Use as a context manager::

    with serve(FakeGateway(agents=["demo-agent"])) as running:
        client = AgentPermitClient(running.url, agent_id="demo-agent")
    """
    server = make_server(gateway, port, quiet=quiet)
    thread = threading.Thread(target=server.serve_forever, name="agentpermit-fake-gateway", daemon=True)
    thread.start()
    return _Running(server, thread)


def _load_policy(choice: str) -> tuple[dict[str, Any], str]:
    """The policy for ``--policy`` and a line describing it."""
    if choice == "baseline":
        return BASELINE_POLICY, (
            "baseline: rules for Refund.Issue only, as on a fresh gateway. "
            "Every other action is denied until it has a rule (try --policy sample)."
        )
    if choice == "sample":
        return catalog.sample_policy(), (
            "sample: a rule for every action. Refunds and finance keep the repository's amount bands; "
            "elsewhere LOW and MEDIUM run, HIGH needs one approver, CRITICAL needs two."
        )
    path = Path(choice)
    if not path.is_file():
        raise SystemExit(f"--policy expects 'baseline', 'sample' or the path of a policy snapshot; no file at {choice}")
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise SystemExit(f"{choice} is not valid JSON: {error}") from None
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("rules"), list):
        raise SystemExit(
            f"{choice} is not a policy snapshot: it needs a 'rules' list (see policies/ in the repository)"
        )
    return snapshot, f"{path.name}: {len(snapshot['rules'])} rules, default {snapshot.get('defaultDecision') or 'DENY'}"


def build_gateway(
    *, agents: Sequence[str] = (), policy: str = "baseline", only_domains: Sequence[str] = ()
) -> tuple[FakeGateway, list[str]]:
    """The gateway the command line describes, and the lines that say what it holds."""
    snapshot, policy_line = _load_policy(policy)
    try:
        if only_domains:
            chosen: dict[str, dict[str, Any]] = {}
            for name in only_domains:
                for item in catalog.definitions(domain=name):
                    chosen.setdefault(str(item["actionId"]).lower(), item)
            actions = list(chosen.values())
        else:
            actions = catalog.definitions()
        gateway = FakeGateway(agents=list(agents) or ["demo-agent"], policy=snapshot, actions=actions)
    except ValueError as error:  # an unknown domain, or a rule the test double cannot evaluate
        raise SystemExit(str(error)) from None
    counts: dict[str, int] = {}
    for item in actions:
        counts[str(item.get("domain") or "")] = counts.get(str(item.get("domain") or ""), 0) + 1
    listed = ", ".join(
        f"{name} {count}" for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    )
    return gateway, [
        f"Registered agents: {', '.join(agents) or 'demo-agent'}",
        f"Actions: {len(actions)} across {len(counts)} domain{'' if len(counts) == 1 else 's'} ({listed})",
        f"Policy: {policy_line}",
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agentpermit.testing.server",
        description="Run the AgentPermit test double (NOT an enforcement gateway) on localhost.",
    )
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--agent", action="append", default=[], help="register this agent id (repeatable)")
    parser.add_argument(
        "--policy",
        default="baseline",
        metavar="baseline|sample|FILE",
        help="the rules to start with: the gateway's seeded refund rules (default), a sample with a rule for "
        "every catalogue action, or the path of your own policy snapshot",
    )
    parser.add_argument(
        "--domain",
        action="append",
        default=[],
        metavar="NAME",
        help=f"register only this domain's actions (repeatable); one of: {', '.join(catalog.domains())}",
    )
    parser.add_argument("--verbose", action="store_true", help="log each request")
    args = parser.parse_args(argv)

    gateway, summary = build_gateway(agents=args.agent, policy=args.policy, only_domains=args.domain)
    server = make_server(gateway, args.port, quiet=not args.verbose)
    print(f"AgentPermit TEST DOUBLE listening on http://127.0.0.1:{server.server_address[1]}")
    print("It mirrors the gateway's API for local development. It enforces nothing real.")
    for line in summary:
        print(line)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

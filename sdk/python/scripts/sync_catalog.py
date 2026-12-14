"""Copy the gateway's action catalogue into the SDK's test kit.

The gateway loads its governed actions from ``config/`` at startup (see
``Registry`` in ``backend/src/AgentPermit.Gateway/appsettings.json``). The test double
ships the same definitions so an agent for any domain can be tested with no gateway.
This script regenerates that packaged copy::

    python scripts/sync_catalog.py            # rewrite the packaged copy
    python scripts/sync_catalog.py --check    # exit 1 if it is out of date

Run it whenever a file under ``config/`` or ``policies/`` changes. ``tests/test_catalog.py``
fails when the copy and the repository disagree, so a forgotten run is caught in CI.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SDK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SDK_ROOT.parents[1]
OUTPUT = SDK_ROOT / "src" / "agentpermit" / "testing" / "data" / "registry.json"
APPSETTINGS = REPO_ROOT / "backend" / "src" / "AgentPermit.Gateway" / "appsettings.json"

#: The policy snapshots the sample policy builds on, by the name the test kit uses.
POLICIES = {"refund-and-finance": "policies/refund-and-finance.snapshot.json"}


def seed_to_repo(path: str) -> str:
    """``seed/...`` is where the build copies ``config/...`` (see the gateway's .csproj)."""
    if not path.startswith("seed/"):
        raise SystemExit(f"appsettings.json lists '{path}', which is not under seed/; update this script.")
    return "config/" + path[len("seed/") :]


def action_sources() -> list[str]:
    """Repository paths of every action definition, in the order the gateway loads them."""
    registry = json.loads(APPSETTINGS.read_text(encoding="utf-8"))["Registry"]
    sources = [seed_to_repo(path) for path in registry["ActionDefinitionFiles"]]
    for directory in registry["ActionDefinitionDirectories"]:
        root = REPO_ROOT / seed_to_repo(directory)
        sources.extend(sorted(path.relative_to(REPO_ROOT).as_posix() for path in root.rglob("*.json")))
    return sources


def load(relative: str) -> Any:
    return json.loads((REPO_ROOT / relative).read_text(encoding="utf-8"))


def compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def render() -> str:
    """One action per line: small on disk, and a changed action is a one-line diff."""
    lines = ["{", '"generatedBy": "sdk/python/scripts/sync_catalog.py (do not edit by hand)",', '"actions": [']
    sources = action_sources()
    seen: dict[str, str] = {}
    for index, source in enumerate(sources):
        definition = load(source)
        action_id = str(definition.get("actionId", ""))
        if not action_id:
            raise SystemExit(f"{source} has no actionId")
        if action_id.lower() in seen:
            # The gateway keeps the first definition of an id; a duplicate is silently ignored there.
            raise SystemExit(f"{source} repeats the action id of {seen[action_id.lower()]}")
        seen[action_id.lower()] = source
        comma = "," if index < len(sources) - 1 else ""
        lines.append(compact({"source": source, "definition": definition}) + comma)
    lines.append("],")
    policies = {name: {"source": source, "snapshot": load(source)} for name, source in POLICIES.items()}
    lines.append('"policies": ' + compact(policies))
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="do not write; exit 1 if the packaged copy is stale")
    args = parser.parse_args(argv)

    text = render()
    count = len(json.loads(text)["actions"])  # also proves the hand-assembled document is valid JSON
    current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else None
    if args.check:
        if current != text:
            print(f"{OUTPUT.relative_to(REPO_ROOT)} is out of date; run sdk/python/scripts/sync_catalog.py")
            return 1
        print(f"The packaged catalogue matches the repository ({count} actions).")
        return 0
    if current == text:
        print("Already up to date.")
        return 0
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"Wrote {OUTPUT.relative_to(REPO_ROOT)} ({count} actions).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

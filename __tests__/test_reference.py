import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def test_all_ruby_docker_calls_are_mapped() -> None:
    commands = ROOT / "reference/kamal/lib/kamal/commands"
    if not commands.exists():
        pytest.skip("Optional upstream checkout absent")
    found = set()
    for path in commands.parent.rglob("*.rb"):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith(("#", "def ")):
                continue
            if re.search(
                r'\bdocker(?:\s*\(?\s*:[a-z]|\s+"-|\s+\\$|\s+(?:rm|rmi|container|logs|info|buildx|run)\b)',
                line,
            ):
                name = path.with_suffix("").relative_to(commands, walk_up=True)
                found.add(f"{name}:{number}")
    inventory = (ROOT / "docs/docker-commands.md").read_text()
    inventory = "\n".join(
        row.split("|")[1] for row in inventory.splitlines() if row.startswith("|")
    )
    assert set(re.findall(r"[a-z_./]+:\d+\b", inventory)) == found

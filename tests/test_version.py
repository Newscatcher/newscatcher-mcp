"""Every release states one version everywhere, and the changelog's newest section is that version."""

import json
import re
import tomllib
from pathlib import Path

from src import VERSION

ROOT = Path(__file__).resolve().parent.parent


def _manifest_versions() -> dict[str, str]:
    """The version each packaging file states.

    Returns:
        dict[str, str]: File path (relative to the repository) to its version.
    """
    out = {"pyproject.toml": tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]}
    for rel in ("plugin/.claude-plugin/plugin.json", "plugin/.codex-plugin/plugin.json", "plugin/.cursor-plugin/plugin.json"):
        out[rel] = json.loads((ROOT / rel).read_text(encoding="utf-8"))["version"]
    market = json.loads((ROOT / ".cursor-plugin/marketplace.json").read_text(encoding="utf-8"))
    for i, plugin in enumerate(market.get("plugins") or []):
        if "version" in plugin:
            out[f".cursor-plugin/marketplace.json plugins[{i}]"] = plugin["version"]
    if "version" in market:
        out[".cursor-plugin/marketplace.json"] = market["version"]
    if "version" in (market.get("metadata") or {}):
        out[".cursor-plugin/marketplace.json metadata"] = market["metadata"]["version"]
    return out


def test_every_file_states_the_same_version():
    """pyproject, src/__init__.py, the three plugin manifests and the marketplace file agree."""
    found = _manifest_versions()
    assert any(k.startswith(".cursor-plugin/marketplace.json") for k in found), "marketplace.json states no version"
    wrong = {k: v for k, v in found.items() if v != VERSION}
    assert not wrong, f"src/__init__.py says {VERSION}, these differ: {wrong}"


def test_changelog_top_section_is_this_version_and_unreleased_is_empty():
    """A change ships with its version: the newest dated section is VERSION and [Unreleased] holds nothing."""
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sections = re.findall(r"^## \[([^\]]+)\]", text, flags=re.M)
    assert sections and sections[0] == "Unreleased", "CHANGELOG.md must start with an empty [Unreleased] section"
    assert len(sections) > 1 and sections[1] == VERSION, (
        f"the newest CHANGELOG.md release is {sections[1] if len(sections) > 1 else 'missing'}, the code says {VERSION}: bump both"
    )
    unreleased = text.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    assert not unreleased.strip(), "entries under [Unreleased]: move them to a new version section and bump the version"
    assert re.search(rf"^## \[{re.escape(VERSION)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", text, flags=re.M), "the version section needs a date"

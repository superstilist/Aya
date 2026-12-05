"""Tests for the skills system: parsing, index, discovery, script runner, SDK.

No network, no Aya server: the broker is exercised in-process and script tools
are checked against their discovery/registration contract.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from aya.skills import (
    SkillRegistry,
    build_skill_index,
    get_default_skill_registry,
    parse_frontmatter,
)
from aya.skills.registry import load_skill
from aya.tools.runtime import ToolRegistry, build_registry
from aya.tools.skills import SkillTool

PROJECT_ROOT = Path(__file__).parent.parent


def script_env(**extra: str) -> dict[str, str]:
    """Minimal env that can import aya_sdk and aya from the project root."""
    import os

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"AYA_SDK_URL", "AYA_SDK_TOKEN", "AYA_SKILL_NAME"}
    }
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra)
    return env


def write_skill(root: Path, name: str, body: str, tools: dict | None = None) -> Path:
    """Create ``root/name/SKILL.md``. `root` is the folder holding skills."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(textwrap.dedent(body), encoding="utf-8")
    if tools:
        tools_dir = skill_dir / "tools"
        tools_dir.mkdir(exist_ok=True)
        for filename, content in tools.items():
            (tools_dir / filename).write_text(textwrap.dedent(content), encoding="utf-8")
    return skill_dir


class TestFrontmatter:
    def test_block_list(self) -> None:
        fields, body = parse_frontmatter(
            "---\nname: demo\ndescription: Demo skill\nprovides:\n"
            "  - one\n  - two\n---\n# Body\n\nText.\n"
        )
        assert fields["name"] == "demo"
        assert fields["provides"] == ["one", "two"]
        assert body.startswith("# Body")

    def test_inline_list(self) -> None:
        fields, _ = parse_frontmatter(
            "---\nname: demo\ncapabilities: [diary.read, http.network]\n---\nx"
        )
        assert fields["capabilities"] == ["diary.read", "http.network"]

    def test_no_frontmatter_is_all_body(self) -> None:
        fields, body = parse_frontmatter("# Just text\n")
        assert fields == {}
        assert body == "# Just text\n"

    def test_unterminated_frontmatter_is_all_body(self) -> None:
        fields, body = parse_frontmatter("---\nname: x\n")
        assert fields == {}
        assert "name: x" in body

    def test_quoted_values_are_unwrapped(self) -> None:
        fields, _ = parse_frontmatter(
            '---\nname: "demo"\ndescription: \'quoted\'\n---\n'
        )
        assert fields["name"] == "demo"
        assert fields["description"] == "quoted"


class TestSkillLoading:
    def test_load_skill_falls_back_to_directory_name(self, tmp_path: Path) -> None:
        skill_dir = write_skill(tmp_path, "nameless", "---\ndescription: d\n---\nbody")
        skill = load_skill(skill_dir / "SKILL.md")
        assert skill is not None
        assert skill.name == "nameless"

    def test_description_falls_back_to_first_body_line(self, tmp_path: Path) -> None:
        skill_dir = write_skill(tmp_path, "demo", "---\nname: demo\n---\n# Title\n\nDesc here.")
        skill = load_skill(skill_dir / "SKILL.md")
        assert skill is not None
        assert skill.description == "Desc here."

    def test_duplicate_names_keep_the_first(self, tmp_path: Path) -> None:
        write_skill(tmp_path, "a", "---\nname: same\ndescription: first\n---\n")
        write_skill(tmp_path, "b", "---\nname: same\ndescription: second\n---\n")
        registry = SkillRegistry.discover([tmp_path])
        assert len(registry) == 1
        assert registry.get("same").description == "first"

    def test_missing_root_is_ignored(self, tmp_path: Path) -> None:
        registry = SkillRegistry.discover([tmp_path / "nope"])
        assert len(registry) == 0


class TestIndex:
    def test_index_is_small_and_names_every_skill(self, tmp_path: Path) -> None:
        write_skill(tmp_path, "one", "---\nname: one\ndescription: First\nprovides:\n  - a\n  - b\n---\n")
        write_skill(tmp_path, "two", "---\nname: two\ndescription: Second\n---\n")
        index = build_skill_index(SkillRegistry.discover([tmp_path]))
        assert "## one" in index
        assert "## two" in index
        assert "a · b" in index
        assert "skill(name)" in index

    def test_empty_registry_gives_empty_index(self) -> None:
        assert build_skill_index(SkillRegistry()) == ""

    def test_long_tool_list_wraps(self, tmp_path: Path) -> None:
        names = [f"tool_{index:02d}" for index in range(30)]
        body = "---\nname: big\ndescription: Many\nprovides:\n" + "".join(
            f"  - {name}\n" for name in names
        ) + "---\n"
        write_skill(tmp_path, "big", body)
        index = build_skill_index(SkillRegistry.discover([tmp_path]))
        longest = max(len(line) for line in index.splitlines())
        assert longest <= 90


class TestShippedSkills:
    def test_real_skills_load(self) -> None:
        registry = get_default_skill_registry(refresh=True)
        assert "native" in registry
        assert "harness" in registry
        assert "morning" in registry

    def test_every_provided_tool_exists(self) -> None:
        registry = get_default_skill_registry(refresh=True)
        tool_registry = build_registry()
        missing = [tool for tool in registry.provided_tools() if tool_registry.get(tool) is None]
        assert missing == []

    def test_index_stays_under_budget(self) -> None:
        index = build_skill_index(get_default_skill_registry(refresh=True))
        assert len(index) < 3000


class TestSkillTool:
    def test_list_mode(self) -> None:
        import asyncio

        result = asyncio.run(SkillTool().run({}))
        assert result.success
        assert "native" in result.output
        assert "harness" in result.output

    def test_load_mode_returns_body_and_tool_docs(self) -> None:
        import asyncio

        result = asyncio.run(SkillTool().run({"name": "harness"}))
        assert result.success
        assert "separate service" in result.output

    def test_unknown_skill_fails_with_available_list(self) -> None:
        import asyncio

        result = asyncio.run(SkillTool().run({"name": "does-not-exist"}))
        assert not result.success
        assert "native" in result.output


class TestScriptRunner:
    def test_morning_script_lists_its_tool(self) -> None:
        script = PROJECT_ROOT / "aya/skills/morning/tools/brief.py"
        completed = subprocess.run(
            [sys.executable, str(script), "--list"],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(PROJECT_ROOT),
            env=script_env(),
        )
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout)
        assert payload["ok"] is True
        assert payload["tools"][0]["name"] == "morning_brief"

    def test_script_without_token_reports_configuration_error(self) -> None:
        script = PROJECT_ROOT / "aya/skills/morning/tools/brief.py"
        env = script_env()
        env.pop("AYA_SDK_URL", None)
        env.pop("AYA_SDK_TOKEN", None)
        completed = subprocess.run(
            [sys.executable, str(script), "--tool", "morning_brief", "--args", "{}"],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(PROJECT_ROOT),
            env=env,
        )
        payload = json.loads(completed.stdout)
        assert payload["ok"] is False
        assert "chat_id" in payload["error"] or "not configured" in payload["error"]

    def test_script_tools_are_registered(self) -> None:
        registry = build_registry()
        assert "morning_brief" in registry.all()


class TestSdkBroker:
    def test_token_capabilities_are_enforced(self) -> None:
        from aya.api.routes.sdk import _allowed

        capabilities = {"diary.read"}
        assert _allowed(capabilities, "diary.search")
        assert not _allowed(capabilities, "telegram.send")
        assert not _allowed(capabilities, "http.request")

    def test_issue_and_resolve_token(self) -> None:
        from aya.api.routes.sdk import issue_skill_token, revoke_skill_token, _TOKEN_STORE

        token = issue_skill_token("demo", ["diary.read"])
        resolved = _TOKEN_STORE.resolve(token)
        assert resolved is not None
        assert resolved[0] == "demo"
        revoke_skill_token(token)
        assert _TOKEN_STORE.resolve(token) is None

    def test_expired_token_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from aya.api.routes import sdk

        token = sdk.issue_skill_token("demo", ["diary.read"])
        monkeypatch.setattr(sdk.time, "time", lambda: 10**12)
        assert sdk._TOKEN_STORE.resolve(token) is None

    def test_unknown_action_is_not_allowed(self) -> None:
        from aya.api.routes.sdk import _allowed

        assert not _allowed({"diary.read"}, "shell.exec")


class TestScriptToolResultHandling:
    def test_non_json_output_is_reported_not_raised(self, tmp_path: Path) -> None:
        import asyncio

        from aya.tools.script_runner import ScriptTool, ScriptToolSpec

        script = tmp_path / "noisy.py"
        script.write_text("print('hello')\n", encoding="utf-8")
        spec = ScriptToolSpec(
            name="noisy",
            skill="demo",
            script=script,
            tool_name="noisy",
            capabilities=[],
        )
        result = asyncio.run(ScriptTool(spec).run({}))
        assert not result.success
        assert "not JSON" in result.error

    def test_failure_payload_is_surfaced(self, tmp_path: Path) -> None:
        import asyncio

        from aya.tools.script_runner import ScriptTool, ScriptToolSpec

        script = tmp_path / "fails.py"
        script.write_text(
            "import json\nprint(json.dumps({'ok': False, 'error': 'nope'}))\n",
            encoding="utf-8",
        )
        spec = ScriptToolSpec(
            name="fails",
            skill="demo",
            script=script,
            tool_name="fails",
            capabilities=[],
        )
        result = asyncio.run(ScriptTool(spec).run({}))
        assert not result.success
        assert result.error == "nope"

    def test_secrets_are_scrubbed_from_script_env(self) -> None:
        from aya.tools.script_runner import _script_env

        env = _script_env({"AYA_SDK_TOKEN": "t"})
        assert "AYA_ROUTER_API_KEY" not in env or not env["AYA_ROUTER_API_KEY"]
        assert env["AYA_SDK_TOKEN"] == "t"
        assert env["PYTHONPATH"]

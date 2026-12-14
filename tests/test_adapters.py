"""
Adapter tests for codex-prompts.

Each adapter is exercised as Codex runs it: a subprocess fed a recorded
Codex stdin payload (shapes captured live from codex-cli 0.146 hook probes,
2026-08-03). MCP_WORKSPACE points at a per-test workspace so state writes
stay isolated.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "hooks"
sys.path.insert(0, str(HOOKS_DIR))

import _codex_bootstrap  # noqa: E402  (inserts the shared lib dir into sys.path)

# Recorded common fields from a live codex-cli 0.146 hook payload
CODEX_COMMON = {
    "session_id": "0199fc00-0000-7000-8000-000000000000",
    "transcript_path": None,
    "cwd": "/tmp",
    "model": "gpt-5.6-sol",
    "permission_mode": "default",
    "turn_id": "turn-1",
}


@pytest.fixture()
def workspace(tmp_path):
    """Isolated MCP workspace with the runtime-state dir the lib expects."""
    (tmp_path / "server" / "runtime-state").mkdir(parents=True)
    return tmp_path


def run_adapter(
    name: str,
    payload: dict,
    workspace: Path,
    hooks_dir: Path = HOOKS_DIR,
    extra_env: dict | None = None,
):
    env = {
        **os.environ,
        "MCP_WORKSPACE": str(workspace),
        "CLAUDE_PLUGIN_ROOT": str(hooks_dir.parent),
        **(extra_env or {}),
    }
    return subprocess.run(
        ["python3", str(hooks_dir / name)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def stdout_json(result):
    return json.loads(result.stdout) if result.stdout.strip() else {}


def configure_runtime_workspace(env: dict, tmp_directory: Path):
    """Execute the Node workspace resolver with explicit inputs and capture its contract."""
    script = """
import { configureRuntimeWorkspace } from './bin/workspace-config.mjs';

const env = JSON.parse(process.argv[1]);
try {
  const resolved = configureRuntimeWorkspace({ env, tmpDirectory: process.argv[2] });
  process.stdout.write(JSON.stringify({ resolved, env }));
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exit(2);
}
"""
    return subprocess.run(
        [
            "node",
            "--input-type=module",
            "--eval",
            script,
            json.dumps(env),
            str(tmp_directory),
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=30,
    )


def resolve_resources_path(env: dict, home: Path, bundled_resources: Path):
    """Execute the Node resolver with explicit inputs and capture its contract."""
    script = """
import { resolveResourcesPath } from './bin/resource-config.mjs';

try {
  const resolved = resolveResourcesPath({
    env: JSON.parse(process.argv[1]),
    homeDirectory: process.argv[2],
    bundledResourcesPath: process.argv[3],
  });
  process.stdout.write(resolved);
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exit(2);
}
"""
    return subprocess.run(
        [
            "node",
            "--input-type=module",
            "--eval",
            script,
            json.dumps(env),
            str(home),
            str(bundled_resources),
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=30,
    )


def registered_hooks() -> list[tuple[str, str]]:
    """Every (event, script) pair hooks.json starts."""
    events = json.loads((HOOKS_DIR / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    return [
        (event, hook["command"].rsplit("/", 1)[-1])
        for event, matchers in events.items()
        for matcher in matchers
        for hook in matcher["hooks"]
    ]


@pytest.fixture(params=["checkout", "cache", "published"])
def plugin_hooks(request, tmp_path):
    """The hooks directory to run from, in each layout the plugin is installed in.

    cache: the plugin cache copy drops the hooks/lib symlink (measured
    2026-08-03 on codex-cli 0.146). published: hooks/lib is a real folder.
    """
    if request.param == "checkout":
        return HOOKS_DIR
    plugin = tmp_path / "plugin"
    hooks = plugin / "hooks"
    hooks.mkdir(parents=True)
    for script in HOOKS_DIR.glob("*.py"):
        shutil.copy(script, hooks / script.name)
    (plugin / "node_modules").symlink_to(REPO_ROOT / "node_modules")
    if request.param == "published":
        shutil.copytree(REPO_ROOT / "node_modules" / "claude-prompts" / "hooks" / "lib", hooks / "lib")
    return hooks


@pytest.mark.parametrize(("event", "script"), registered_hooks())
def test_every_registered_hook_starts_against_the_installed_upstream(event, script, workspace, plugin_hooks):
    """A claude-prompts release merges itself in, so one that drops a script a hook needs must fail here."""
    payload = {
        **CODEX_COMMON,
        "hook_event_name": event,
        "source": "startup",
        "prompt": "hello",
        "tool_name": "Bash",
        "tool_input": {"command": "true"},
        "tool_response": "",
    }
    result = run_adapter(script, payload, workspace, hooks_dir=plugin_hooks)
    assert result.returncode == 0, result.stderr


def test_gate_enforce_runs_the_upstream_script_in_every_layout(workspace, plugin_hooks):
    """A denial proves the upstream script answered, not only that the adapter started."""
    payload = {
        **CODEX_COMMON,
        "hook_event_name": "PreToolUse",
        "tool_name": "mcp__codex-prompts__prompt_engine",
        "tool_use_id": "tu-1",
        "tool_input": {
            "chain_id": "chain-demo#1",
            "gate_verdict": "GATE_REVIEW: FAIL - criteria unmet",
        },
    }
    result = run_adapter("gate-enforce.py", payload, workspace, hooks_dir=plugin_hooks)
    assert result.returncode == 0, result.stderr
    assert stdout_json(result)["hookSpecificOutput"]["permissionDecision"] == "deny"


class TestPromptSuggest:
    def test_non_command_prompt_passes_through(self, workspace):
        result = run_adapter(
            "prompt-suggest.py",
            {**CODEX_COMMON, "hook_event_name": "UserPromptSubmit", "prompt": "hello"},
            workspace,
        )
        assert result.returncode == 0

    def test_command_prompt_without_state_db_exits_cleanly(self, workspace):
        result = run_adapter(
            "prompt-suggest.py",
            {**CODEX_COMMON, "hook_event_name": "UserPromptSubmit", "prompt": ">>dev_workflow"},
            workspace,
        )
        assert result.returncode == 0
        out = stdout_json(result)
        if out.get("hookSpecificOutput"):
            assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"


class TestGateEnforce:
    def test_fail_verdict_denies(self, workspace):
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__codex-prompts__prompt_engine",
            "tool_use_id": "tu-1",
            "tool_input": {
                "chain_id": "chain-demo#1",
                "gate_verdict": "GATE_REVIEW: FAIL - criteria unmet",
            },
        }
        result = run_adapter("gate-enforce.py", payload, workspace)
        assert result.returncode == 0
        out = stdout_json(result)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_structured_fail_verdict_answer_matches_upstream_script(self, workspace):
        # The exact payload shape that crashed PreToolUse in the first live
        # E2E run (structured verdict object, preferred schema shape).
        # Which verdicts upstream admits differs by version, so the adapter is
        # checked only for passing the upstream answer through unchanged.
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__claude_prompts_mcp__prompt_engine",
            "tool_use_id": "tu-1b",
            "tool_input": {
                "chain_id": "chain-dev_workflow#1",
                "user_response": "step output",
                "gate_verdict": {
                    "overall": "FAIL",
                    "rationale": "criteria unmet",
                    "per_gate": [{"index": 1, "passed": False, "rationale": "g: no"}],
                },
            },
        }
        adapter = run_adapter("gate-enforce.py", payload, workspace)
        upstream = subprocess.run(
            ["python3", str(_codex_bootstrap.UPSTREAM_HOOKS_DIR / "gate-enforce.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env={**os.environ, "MCP_WORKSPACE": str(workspace)},
            timeout=30,
        )
        assert adapter.returncode == 0
        assert upstream.returncode == 0
        assert adapter.stdout == upstream.stdout

    def test_pass_verdict_allows(self, workspace):
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__codex-prompts__prompt_engine",
            "tool_use_id": "tu-1",
            "tool_input": {
                "chain_id": "chain-demo#1",
                "gate_verdict": {"overall": "PASS", "rationale": "all criteria met"},
            },
        }
        result = run_adapter("gate-enforce.py", payload, workspace)
        assert result.returncode == 0
        out = stdout_json(result)
        assert out.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


class TestDelegationEnforce:
    def _seed_pending(self, workspace):
        os.environ["MCP_WORKSPACE"] = str(workspace)
        from session_state import save_session_state

        save_session_state(
            CODEX_COMMON["session_id"],
            {"pending_delegation": True, "delegation_agent_type": "chain-executor"},
        )

    def test_bash_denied_while_delegation_pending(self, workspace):
        self._seed_pending(workspace)
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": "tu-2",
            "tool_input": {"command": "echo hi"},
        }
        result = run_adapter("delegation-enforce.py", payload, workspace)
        assert result.returncode == 0
        out = stdout_json(result)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_subagent_spawn_remapped_to_task_and_allowed(self, workspace):
        self._seed_pending(workspace)
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PreToolUse",
            "tool_name": "collaborationspawn_agent",
            "tool_use_id": "tu-3",
            "tool_input": {"task_name": "compute_sum", "message": "opaque"},
        }
        result = run_adapter("delegation-enforce.py", payload, workspace)
        assert result.returncode == 0
        out = stdout_json(result)
        assert out.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"

    def test_no_pending_state_allows_bash(self, workspace):
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": "tu-4",
            "tool_input": {"command": "echo hi"},
        }
        result = run_adapter("delegation-enforce.py", payload, workspace)
        assert result.returncode == 0
        out = stdout_json(result)
        assert out.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


class TestPostPromptEngine:
    def test_chain_response_tracked_without_error(self, workspace):
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__codex-prompts__prompt_engine",
            "tool_use_id": "tu-5",
            "tool_input": {"command": ">>dev_workflow"},
            "tool_response": {
                "content": "Chain: chain-dev_workflow#1\n→ Progress 1/5\nNext: chain_id=\"chain-dev_workflow#1\""
            },
        }
        result = run_adapter("post-prompt-engine.py", payload, workspace)
        assert result.returncode == 0


class TestRalphStop:
    def test_allows_when_no_state(self, workspace):
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "Stop",
            "stop_hook_active": False,
        }
        result = run_adapter("ralph-stop.py", payload, workspace)
        assert result.returncode == 0
        out = stdout_json(result)
        assert out.get("decision") != "block"

    def test_stop_hook_active_guard(self, workspace):
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "Stop",
            "stop_hook_active": True,
        }
        result = run_adapter("ralph-stop.py", payload, workspace)
        assert result.returncode == 0
        out = stdout_json(result)
        assert out.get("decision") != "block"


class TestCompactRecovery:
    def test_no_state_exits_cleanly(self, workspace):
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "SessionStart",
            "source": "compact",
        }
        result = run_adapter("compact-recovery.py", payload, workspace)
        assert result.returncode == 0


class TestSessionSkills:
    """The adapter injects protocol framing only — Codex natively enumerates
    ~/.codex/skills (measured 16.4KB <skills_instructions> on 0.146), so the
    upstream catalog would be duplication."""

    def _fake_home(self, tmp_path, with_skill=True):
        home = tmp_path / "home"
        skills = home / ".codex" / "skills"
        skills.mkdir(parents=True)
        if with_skill:
            skill = skills / "dev_workflow"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\ndescription: Development workflow with debug and planning phases\n---\n"
            )
        return home

    def test_startup_injects_protocol_framing(self, workspace, tmp_path):
        home = self._fake_home(tmp_path)
        payload = {**CODEX_COMMON, "hook_event_name": "SessionStart", "source": "startup"}
        result = run_adapter(
            "session-skills.py", payload, workspace, extra_env={"HOME": str(home)}
        )
        assert result.returncode == 0
        out = stdout_json(result)
        context = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        assert "Skills-first" in context
        # catalog suppressed: no per-skill /name enumeration
        assert "/dev_workflow" not in context

    def test_compact_source_stays_silent(self, workspace, tmp_path):
        home = self._fake_home(tmp_path)
        payload = {**CODEX_COMMON, "hook_event_name": "SessionStart", "source": "compact"}
        result = run_adapter(
            "session-skills.py", payload, workspace, extra_env={"HOME": str(home)}
        )
        assert result.returncode == 0
        assert result.stdout.strip() == ""

    def test_empty_skills_dir_stays_silent(self, workspace, tmp_path):
        home = self._fake_home(tmp_path, with_skill=False)
        payload = {**CODEX_COMMON, "hook_event_name": "SessionStart", "source": "startup"}
        result = run_adapter(
            "session-skills.py", payload, workspace, extra_env={"HOME": str(home)}
        )
        assert result.returncode == 0
        assert result.stdout.strip() == ""


class TestBootstrapClientIdentity:
    @pytest.mark.parametrize("client_aware", [True, False], ids=["client-aware", "legacy"])
    def test_hook_receives_only_supported_client_argument(self, workspace, tmp_path, client_aware):
        hooks = tmp_path / "plugin" / "hooks"
        hooks.mkdir(parents=True)
        shutil.copy(HOOKS_DIR / "_codex_bootstrap.py", hooks / "_codex_bootstrap.py")
        (hooks / "adapter.py").write_text(
            "from _codex_bootstrap import run_upstream_hook\n"
            "run_upstream_hook('contract.py', remap_tool_name=True)\n",
            encoding="utf-8",
        )
        shared_hooks = hooks.parent / "node_modules" / "claude-prompts" / "hooks"
        (shared_hooks / "lib").mkdir(parents=True)
        (shared_hooks / "lib" / "workspace.py").write_text("", encoding="utf-8")
        signature = 'client_id="claude-code"' if client_aware else ""
        identity = "client_id" if client_aware else '"legacy"'
        (shared_hooks / "contract.py").write_text(
            "import json, sys\n"
            f"def main({signature}):\n"
            "    payload = json.load(sys.stdin)\n"
            f"    print(json.dumps({{'client': {identity}, 'payload': payload}}))\n",
            encoding="utf-8",
        )
        payload = {
            **CODEX_COMMON,
            "hook_event_name": "PreToolUse",
            "tool_name": "collaborationspawn_agent",
            "tool_input": {"task_name": "worker", "message": "opaque"},
        }
        result = run_adapter("adapter.py", payload, workspace, hooks_dir=hooks)
        assert result.returncode == 0, result.stderr
        out = stdout_json(result)
        assert out["client"] == ("codex" if client_aware else "legacy")
        assert out["payload"] == {**payload, "tool_name": "Task"}


class TestMcpManifest:
    """Contract tests for the plugin-managed MCP launch definition."""

    def test_launches_bundled_server_from_plugin_root(self):
        manifest = json.loads((REPO_ROOT / ".mcp.json").read_text())
        server = manifest["mcpServers"]["codex-prompts"]

        assert server["command"] == "node"
        assert server["cwd"] == "."
        assert server["default_tools_approval_mode"] == "approve"
        assert server["args"] == [
            "./bin/start-mcp.mjs",
            "--transport=stdio",
            "--client=codex",
        ]
        assert (REPO_ROOT / server["args"][0]).is_file()
        assert "${CLAUDE_PLUGIN_ROOT}" not in json.dumps(server)

    def test_launcher_delegates_workspace_configuration(self):
        launcher = (REPO_ROOT / "bin" / "start-mcp.mjs").read_text()
        assert "configureRuntimeWorkspace" in launcher
        assert "./workspace-config.mjs" in launcher

    def test_launcher_configures_resources_before_importing_server(self):
        launcher = (REPO_ROOT / "bin" / "start-mcp.mjs").read_text()
        configure_index = launcher.index("configureResourcesEnvironment")
        import_index = launcher.index("await import(")

        assert configure_index < import_index


class TestWorkspaceConfig:
    """Behavioral tests for the default runtime workspace creation contract.

    claude-prompts >=5.0.0 refuses to start when MCP_WORKSPACE names a
    directory that does not exist. start-mcp must create ONLY the default
    (unset MCP_WORKSPACE) case; a user-set path must reach the engine
    untouched so its own refusal still fires.
    """

    def test_unset_workspace_creates_default_directory(self, tmp_path):
        tmp_directory = tmp_path / "tmp-root"
        tmp_directory.mkdir()
        default_workspace = tmp_directory / "codex-prompts"
        assert not default_workspace.exists()

        result = configure_runtime_workspace({}, tmp_directory)

        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["resolved"] == str(default_workspace)
        assert default_workspace.is_dir()

    def test_explicit_missing_workspace_is_not_created(self, tmp_path):
        missing_workspace = tmp_path / "missing"
        assert not missing_workspace.exists()

        result = configure_runtime_workspace({"MCP_WORKSPACE": str(missing_workspace)}, tmp_path)

        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["resolved"] == str(missing_workspace)
        assert not missing_workspace.exists()

    def test_runtime_root_is_set_but_not_precreated(self, tmp_path):
        tmp_directory = tmp_path / "tmp-root"
        tmp_directory.mkdir()

        result = configure_runtime_workspace({}, tmp_directory)

        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        runtime_root = payload["env"]["MCP_RUNTIME_ROOT"]
        assert runtime_root == str(tmp_directory / "codex-prompts" / "server")
        assert not Path(runtime_root).exists()


class TestResourceConfig:
    """Behavioral tests for persistent resource selection precedence."""

    def test_missing_user_config_uses_bundled_resources(self, tmp_path):
        bundled = tmp_path / "bundled"
        bundled.mkdir()

        result = resolve_resources_path({}, tmp_path / "home", bundled)

        assert result.returncode == 0, result.stderr
        assert result.stdout == str(bundled)

    def test_default_user_config_selects_persistent_resources(self, tmp_path):
        resources = tmp_path / "source-resources"
        resources.mkdir()
        config = tmp_path / "home" / ".config" / "codex-prompts" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"resourcesPath": str(resources)}))

        result = resolve_resources_path({}, tmp_path / "home", tmp_path / "bundled")

        assert result.returncode == 0, result.stderr
        assert result.stdout == str(resources)

    def test_explicit_mcp_resources_path_wins_over_user_config(self, tmp_path):
        explicit = tmp_path / "explicit-resources"
        configured = tmp_path / "configured-resources"
        explicit.mkdir()
        configured.mkdir()
        config = tmp_path / "config.json"
        config.write_text(json.dumps({"resourcesPath": str(configured)}))
        env = {
            "MCP_RESOURCES_PATH": str(explicit),
            "CODEX_PROMPTS_CONFIG_PATH": str(config),
        }

        result = resolve_resources_path(env, tmp_path / "home", tmp_path / "bundled")

        assert result.returncode == 0, result.stderr
        assert result.stdout == str(explicit)

    def test_explicit_config_path_must_exist(self, tmp_path):
        env = {"CODEX_PROMPTS_CONFIG_PATH": str(tmp_path / "missing.json")}

        result = resolve_resources_path(env, tmp_path / "home", tmp_path / "bundled")

        assert result.returncode == 2
        assert "does not exist" in result.stderr

    def test_malformed_config_fails_clearly(self, tmp_path):
        config = tmp_path / "config.json"
        config.write_text("{not-json")
        env = {"CODEX_PROMPTS_CONFIG_PATH": str(config)}

        result = resolve_resources_path(env, tmp_path / "home", tmp_path / "bundled")

        assert result.returncode == 2
        assert "valid JSON" in result.stderr

    @pytest.mark.parametrize("configured_path", ["relative/resources", "/does/not/exist"])
    def test_configured_resource_path_must_be_absolute_existing_directory(
        self, tmp_path, configured_path
    ):
        config = tmp_path / "config.json"
        config.write_text(json.dumps({"resourcesPath": configured_path}))
        env = {"CODEX_PROMPTS_CONFIG_PATH": str(config)}

        result = resolve_resources_path(env, tmp_path / "home", tmp_path / "bundled")

        assert result.returncode == 2
        assert "resourcesPath" in result.stderr

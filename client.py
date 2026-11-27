"""
Claude SDK Client Configuration
===============================

Functions for creating and configuring the Claude Agent SDK client.
"""

import json
import os
from pathlib import Path
from typing import Optional

from claude_code_sdk import ClaudeCodeOptions, ClaudeSDKClient
from claude_code_sdk.types import HookMatcher

from security import bash_security_hook, make_path_guard, make_write_guard
from deps import DependencySync, make_dependency_hook


# Puppeteer MCP tools for browser automation
PUPPETEER_TOOLS = [
    "mcp__puppeteer__puppeteer_navigate",
    "mcp__puppeteer__puppeteer_screenshot",
    "mcp__puppeteer__puppeteer_click",
    "mcp__puppeteer__puppeteer_fill",
    "mcp__puppeteer__puppeteer_select",
    "mcp__puppeteer__puppeteer_hover",
    "mcp__puppeteer__puppeteer_evaluate",
]

# Built-in tools
BUILTIN_TOOLS = [
    "Read",
    "Write",
    "Edit",
    "Glob", # Searches for files matching specific path patterns
    "Grep", # Searches for specific text patterns or keywords inside files
    "Bash", # Executes shell commands directly in the terminal.
]


def role_policy(project_dir: Path, role: str) -> tuple[Optional[list[str]], list[str]]:
    """
    Returns (write_prefixes, forbidden_path_substrings) for a role.

    write_prefixes: None = may write anywhere in the repo (scope is then enforced
                    by the orchestrator via git diff); a list = may only write there.
    forbidden:      path substrings the role's tool calls may not touch.
    """
    private_name = f"{Path(project_dir).resolve().name}.private".lower()
    hidden_from_builders = [
        private_name, ".oracle", ".tester",
        "feature_list", "group_divide", "tests.json", "test_report",
    ]
    policies = {
        "foundation": (None, []),
        "oracle": (None, []),
        "coder": (None, hidden_from_builders),
        "reviewer": (["workflow/"], hidden_from_builders),
        # The Tester needs .tester/TESTS.json but must not see the Coder's
        # self-assessment (PROGRESS.md, FEEDBACK.json, notes).
        "tester": ([".tester/"], [private_name, ".oracle", "feature_list",
                                  "group_divide", "workflow", "claude-progress"]),
    }
    if role not in policies:
        raise ValueError(f"Unknown role {role!r}; expected one of {sorted(policies)}")
    return policies[role]


def create_client(project_dir: Path, model: str, role: str = "coder",
                  dep_sync: Optional[DependencySync] = None) -> ClaudeSDKClient:
    """
    Create a Claude Agent SDK client with multi-layered security.

    Args:
        project_dir: Directory for the project
        model: Claude model to use
        role: foundation | oracle | coder | tester | reviewer.
              Controls which write/path guards are installed (see role_policy).

    Returns:
        Configured ClaudeSDKClient

    Security layers (defense in depth):
    1. Sandbox - OS-level bash command isolation prevents filesystem escape
    2. Permissions - File operations restricted to project_dir only
    3. Security hooks - Bash commands validated against an allowlist
       (see security.py for ALLOWED_COMMANDS)
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError(
            "ANTHROPIC_API_KEY environment variable not set.\n"
            "Get your API key from: https://console.anthropic.com/"
        )

    # Create comprehensive security settings
    # Note: Using relative paths ("./**") restricts access to project directory
    # since cwd is set to project_dir
    security_settings = {
        "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True},
        "permissions": {
            "defaultMode": "acceptEdits",  # Auto-approve edits within allowed directories
            "allow": [
                # Allow all file operations within the project directory
                "Read(./**)",
                "Write(./**)",
                "Edit(./**)",
                "Glob(./**)",
                "Grep(./**)",
                # Bash permission granted here, but actual commands are validated
                # by the bash_security_hook (see security.py for allowed commands)
                "Bash(*)",
                # Allow Puppeteer MCP tools for browser automation
                *PUPPETEER_TOOLS,
            ],
        },
    }

    # Ensure project directory exists before creating settings file
    project_dir.mkdir(parents=True, exist_ok=True)

    # Write settings to a file in the project directory
    settings_file = project_dir / ".claude_settings.json"
    with open(settings_file, "w") as f:
        json.dump(security_settings, f, indent=2)

    print(f"Created security settings at {settings_file}")
    print("   - Sandbox enabled (OS-level bash isolation)")
    print(f"   - Filesystem restricted to: {project_dir.resolve()}")
    print("   - Bash commands restricted to allowlist (see security.py)")
    print("   - MCP servers: puppeteer (browser automation)")
    print()

    write_prefixes, forbidden = role_policy(project_dir, role)
    pre_tool_use = [HookMatcher(matcher="Bash", hooks=[bash_security_hook])]
    if write_prefixes is not None:
        pre_tool_use.append(
            HookMatcher(matcher="Write|MultiEdit|Edit",
                        hooks=[make_write_guard(project_dir, write_prefixes)])
        )
    if forbidden:
        pre_tool_use.append(
            HookMatcher(matcher="Bash|Read|Glob|Grep|Write|MultiEdit|Edit",
                        hooks=[make_path_guard(forbidden)])
        )
    hooks = {"PreToolUse": pre_tool_use}
    if dep_sync is not None and role in ("foundation", "coder"):
        # Runs in the harness process (outside the sandbox): validates + installs package.json changes.
        hooks["PostToolUse"] = [
            HookMatcher(matcher="Write|Edit|MultiEdit|Bash", hooks=[make_dependency_hook(dep_sync)])
        ]
    print(f"   - Role: {role}"
          + (f" (writes limited to {write_prefixes})" if write_prefixes is not None else ""))
    print()

    return ClaudeSDKClient(
        options=ClaudeCodeOptions(
            model=model,
            system_prompt="You are an expert full-stack developer building a " \
                          "production-quality web application.",
            allowed_tools=[
                *BUILTIN_TOOLS,
                *PUPPETEER_TOOLS,
            ],
            mcp_servers={
                "puppeteer": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-puppeteer"]}
            },
            hooks=hooks,
            max_turns=1000,
            cwd=str(project_dir.resolve()),
            settings=str(settings_file.resolve()),  # Use absolute path
        )
    )
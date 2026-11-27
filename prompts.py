"""
Prompt Loading Utilities
========================

Functions for loading prompt templates from the prompts directory.
"""

import shutil
from pathlib import Path


PROMPTS_DIR = Path(__file__).parent / "prompts"


def load_prompt(name: str) -> str:
    """Load a prompt template from the prompts directory."""
    prompt_path = PROMPTS_DIR / f"{name}.md"
    return prompt_path.read_text()


def get_foundation_prompt() -> str:
    """Load the foundation prompt."""
    return load_prompt("foundation_prompt")

def get_oracle_prompt() -> str:
    """Load the oracle prompt."""
    return load_prompt("oracle_prompt")

def get_coder_prompt() -> str:
    """Load the coding agent prompt."""
    return load_prompt("coder_prompt")

def get_tester_prompt() -> str:
    """Load the independent tester prompt."""
    return load_prompt("tester_prompt")

def get_senior_coder_prompt() -> str:
    """Load the senior coder review prompt."""
    return load_prompt("senior_coder_prompt")

def copy_spec_to_project(project_dir: Path) -> None:
    """Copy the app spec file into the project directory for the agent to read."""
    spec_source = PROMPTS_DIR / "app_spec.md"
    spec_dest = project_dir / "app_spec.md"
    if not spec_dest.exists():
        shutil.copy(spec_source, spec_dest)
        print("Copied app_spec.md to project directory")
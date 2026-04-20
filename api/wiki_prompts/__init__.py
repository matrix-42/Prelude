"""
Wiki prompt templates stored as .md files.

Each template uses Python str.format() placeholders like {page_title}, {file_tree}, etc.
Load with: from api.wiki_prompts import load
"""

from pathlib import Path

_DIR = Path(__file__).parent


def load(name: str) -> str:
    """Load a prompt template from a .md file.

    Args:
        name: Template name without extension (e.g., "round1_api")

    Returns:
        Template string with {placeholder} variables.
    """
    path = _DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"Prompt template not found: {path}")
    return path.read_text(encoding='utf-8')

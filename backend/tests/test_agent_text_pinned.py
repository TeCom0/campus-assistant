"""What the model is told, pinned byte for byte.

The first fixture was captured from the code deployed at c907a33, while A2.2 moved the text
around: same input to the model means a refactor can't change its answers, so it needs no LLM
calls. A deliberate change replaces the fixture in the same commit, and re-measures.

A2.5 step 2 dropped the prestigious scholarships page from the registry, so the generated
document words in the search tool's description went from "scholarship pages" to "scholarship
page". That is the only difference (A2.5 rule item 2), pinned below between the two fixture
files, so the record holds whatever later fixtures replace the current one.
"""

import json
from pathlib import Path

from langchain_core.utils.function_calling import convert_to_openai_tool

from app.agent.graph import MODEL_TOOLS, SYSTEM_PROMPT_TEMPLATE

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURES / "agent_text_a2_5.json"
BEFORE_A2_5 = FIXTURES / "agent_text_c907a33.json"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _pinned() -> dict:
    return _read(FIXTURE)


def _tool_schemas() -> list[dict]:
    # search_documents is already a schema; query_courses is still a tool object.
    return [t if isinstance(t, dict) else convert_to_openai_tool(t) for t in MODEL_TOOLS]


def test_the_system_prompt_template_is_unchanged():
    assert SYSTEM_PROMPT_TEMPLATE == _pinned()["system_prompt_template"]


def test_the_tool_schemas_are_unchanged():
    assert _tool_schemas() == _pinned()["tools"]


def test_a2_5_changed_only_the_generated_document_words():
    before, after = _read(BEFORE_A2_5), _read(FIXTURE)
    assert after["system_prompt_template"] == before["system_prompt_template"]
    old_words = "academic catalog and scholarship pages."
    new_words = "academic catalog and scholarship page."
    [search_before, courses_before] = before["tools"]
    [search_after, courses_after] = after["tools"]
    assert courses_after == courses_before
    description = search_before["function"]["description"]
    assert description.count(old_words) == 1
    expected = {
        **search_before,
        "function": {
            **search_before["function"],
            "description": description.replace(old_words, new_words),
        },
    }
    assert search_after == expected

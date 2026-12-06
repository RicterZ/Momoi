"""One smoke check for model-facing schemas; behavior belongs to workflow tests."""

from pathlib import Path

from jsonschema import Draft202012Validator

from momoi.runtime.tool_contracts.context import RECALL_TOOL_SPEC, heartbeat_begin_spec
from momoi.runtime.tool_contracts.conversation import (
    HEARTBEAT_ACTIVITY_TOOL_SPEC,
)
from momoi.runtime.tool_contracts.reflection import REFLECTION_FINISH_SPEC
from momoi.runtime.tool_contracts.runtime import READ_TOOL_RESULT_SPEC, TOOL_ENABLE_SPEC, tool_search_spec
from momoi.runtime.tool_contracts.reply import REPLY_TOOL_SPEC
from momoi.runtime.workflows.episode.contracts import (
    EPISODE_CLASSIFY_TURNS_SPEC,
    EPISODE_SUMMARY_FINISH_SPEC,
)
from momoi.runtime.workflows.memory_operation.contracts import (
    MEMORY_OPERATION_FINISH_SPEC,
    MEMORY_OPERATION_SEARCH_SPEC,
)
from momoi.tools.contracts.agenda import AGENDA_TOOL_SPECS, GOAL_REVIEW_SCHEMA
from momoi.tools.contracts.builtin import BUILTIN_TOOL_SPECS
from momoi.tools.contracts.memory import MEMORY_TOOL_SPECS


def test_model_tool_schemas_compile_and_examples_validate():
    specs = [
        HEARTBEAT_ACTIVITY_TOOL_SPEC,
        RECALL_TOOL_SPEC,
        heartbeat_begin_spec(),
        REPLY_TOOL_SPEC,
        READ_TOOL_RESULT_SPEC,
        tool_search_spec(),
        TOOL_ENABLE_SPEC,
        REFLECTION_FINISH_SPEC,
        EPISODE_CLASSIFY_TURNS_SPEC,
        EPISODE_SUMMARY_FINISH_SPEC,
        MEMORY_OPERATION_FINISH_SPEC,
        MEMORY_OPERATION_SEARCH_SPEC,
        *AGENDA_TOOL_SPECS,
        *BUILTIN_TOOL_SPECS,
        *MEMORY_TOOL_SPECS,
    ]
    for spec in specs:
        schema = spec["input_schema"]
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        for example in schema.get("examples", []):
            validator.validate(example)
    Draft202012Validator.check_schema(GOAL_REVIEW_SCHEMA)
    assert "examples" not in GOAL_REVIEW_SCHEMA


def test_tool_enable_description_reflects_worker_task_scope():
    description = TOOL_ENABLE_SPEC["description"]
    assert "共享 transcript" not in description
    assert "当前阶段权限限制" not in description
    assert "Worker" in description


def test_prompts_and_tool_contracts_avoid_hardcoded_persona_names():
    root = Path(__file__).resolve().parents[1] / "src" / "momoi"
    targets = [
        *(root / "prompts").glob("*.md"),
        *(root / "tools" / "contracts").glob("*.py"),
        *(root / "runtime" / "tool_contracts").glob("*.py"),
    ]
    forbidden = ("老师", "小桃", "主人")
    leaks: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for term in forbidden:
            if term in text:
                leaks.append(f"{path.relative_to(root)}:{term}")
    assert not leaks, f"Hardcoded persona names found: {leaks}"

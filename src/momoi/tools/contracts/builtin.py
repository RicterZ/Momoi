from typing import Any

PLANNER_BUILTIN_NAMES = frozenset({
    "read_file", "write_file", "list_dir", "glob_files",
    "makedirs", "move_file", "delete_file",
})


BUILTIN_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "read_file",
        "description": (
            '按行范围或返回的字符偏移量读取 UTF-8 文本。返回原文 content 和起止行号；默认最多 200 行，偏移量指原始文件文本中的位置。'
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": '绝对路径或相对于工作区的路径。',
                },
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "content_offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": (
                        '返回的零基偏移量；覆盖 start_line。'
                    ),
                },
                "max_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 4000,
                    "default": 200,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "glob_files",
        "description": (
            '在 path 下使用通配符模式查找文件。path 可为绝对路径或相对于工作区。使用 ** 进行递归搜索。'
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": '搜索目录；默认为工作区。'},
                "pattern": {"type": "string", "description": '相对通配符模式，例如 **/*.py。'},
                "include_hidden": {"type": "boolean", "default": False},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_dir",
        "description": '非递归列出单个目录：名称、类型和大小。',
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": '绝对路径或相对于工作区的路径。',
                },
                "include_hidden": {"type": "boolean", "default": False},
                "max_entries": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 2000,
                    "default": 200,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_file",
        "description": (
            '原子性地创建或替换 UTF-8 文本。'
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": '绝对路径或相对于工作区的路径。',
                },
                "content": {"type": "string"},
                "create_parents": {"type": "boolean", "default": False},
                "expected_sha256": {
                    "type": "string",
                    "description": '预期的当前文件哈希值；防止并发更改。',
                },
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "makedirs",
        "description": '创建目录及其所有缺失的父目录。',
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": '绝对路径或相对于工作区的路径。',
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "move_file",
        "description": (
            '移动或重命名一个文件。目标父目录必须存在，且永远不会覆盖已存在的目标。'
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": '绝对路径或相对于工作区的路径。',
                },
                "destination": {
                    "type": "string",
                    "description": '绝对路径或相对于工作区的路径。',
                },
            },
            "required": ["source", "destination"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_file",
        "description": '删除一个文件。从不删除目录。',
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": '绝对路径或相对于工作区的路径。',
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]

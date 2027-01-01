"""Momoi context rendering and reflection source adapter."""
from collections.abc import Sequence
import time

from .presentation import REFLECTION_MEMORY_CAUTION, format_reflection_memory, format_memory
from ...memory.retrieval.models import MemoryRecallQuery


class MemoryContextStore:
    def _memory_context(self, rows):
        return "\n".join(format_memory(dict(row)) for row in sorted(rows, key=lambda row: (row["kind"], row["key"], row["id"])))

    def always_memory_context(self) -> str:
        return self._memory_context(self.memories.repository.rows("always"))

    def scoped_memory_context(self, scope: str) -> str:
        return self._memory_context(self.memories.repository.rows("scoped", scope=scope))

    def gated_scoped_memory_context(
        self,
        scope: str,
        text: str | Sequence[str],
        *,
        limit: int = 12,
        token_budget: int = 2400,
    ) -> tuple[str, dict[str, int]]:
        result = self.memories.gated_scoped(scope, text, limit=limit, token_budget=token_budget)
        rendered = "\n".join(format_memory(dict(row)) for row in result["rows"])
        stats = {
            "total": int(result["total"]),
            "always": int(result["always_count"]),
            "triggered": int(result["triggered_count"]),
            "skipped": int(result["skipped_count"]),
        }
        return rendered, stats

    def memory_catalog_context(self, *, scope: str = "") -> str:
        return memory_catalog_text(self.memories.repository, scope=scope)

    def _reflection_recall_rows(self):
        return self._db.execute(
            """SELECT rm.id, rm.kind, rm.key, rm.content, rm.confidence, rm.evidence,
                      rm.updated_at, r.local_date
               FROM reflection_memories AS rm
               LEFT JOIN reflections AS r ON r.id=rm.source_reflection_id
               WHERE NOT EXISTS (
                   SELECT 1 FROM reflection_memory_tombstones AS t
                   WHERE t.kind=rm.kind AND t.key=rm.key
               )
               ORDER BY rm.updated_at DESC"""
        ).fetchall()

    def ranked_memory_context(
        self,
        query: str,
        max_results: int,
        *,
        include_reflections: bool = False,
    ) -> tuple[str, str]:
        """Render independently ranked confirmed and reflection result sets."""

        if max_results <= 0 or not query.strip():
            return "", ""
        ranked = self.memories.rank(
            [MemoryRecallQuery(query.strip())],
            max_results,
            include_reflections=include_reflections,
        )
        confirmed: list[str] = []
        reflected: list[str] = []
        reflection_header = REFLECTION_MEMORY_CAUTION
        for row in ranked:
            line = (
                format_reflection_memory(row)
                if row["source"] == "reflection"
                else format_memory(row)
            )
            if row["source"] == "confirmed":
                confirmed.append(line)
            else:
                reflected.append(line)
        return (
            "\n".join(confirmed),
            "\n".join([reflection_header, *reflected]) if reflected else "",
        )


def memory_catalog_text(repository, *, scope: str = "", now: float | None = None) -> str:
    """Topic counts over recallable memory."""
    tags = repository.tags.tags
    topics: dict[str, list[dict]] = {}
    rows = repository.recall_rows(now=time.time() if now is None else now, filters={"scope": scope})
    for row in sorted(rows, key=lambda row: int(row["id"])):
        names = [tag for tag in row["meta"]["tags"] if tag in tags] if row["meta"]["tags"] else ["untagged"]
        for name in names:
            topics.setdefault(name, []).append(row)
    if not topics:
        return ""
    lines = ["仅表示有记录，不是事实依据；以 recall 的结果为准。"]
    for name in sorted(topics, key=lambda name: (name == "untagged", -len(topics[name]), name)):
        label = "untagged（未标主题）" if name == "untagged" else f"{name}（{tags[name]}）"
        lines.append(f"{label} {len(topics[name])} 条")
    return "\n".join(lines)

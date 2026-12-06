import copy
import time
from datetime import datetime
from xml.etree import ElementTree

from ...models import IncomingMessage
from ...memory import Memory, MemoryRecallQuery
from ...storage.episode.episode_ranking import EpisodeRecallQuery
from .memory_search import filtered_candidates
from ...storage.memory.catalog import MOMOI_MEMORY_TAGS
from .selection import RecallSelection, TOPIC_CANDIDATE_LIMIT, select_topics
from ..agent.context_window import context_compaction_tokens
from ..turn_support import context_data_message, mark_message_cache_breakpoint
from .presentation import heartbeat_self_state_lines, recent_episode_lines
from .rendering import _goal_directory_lines, assemble_main_context
from .retrieval import build_plan_retrieval, recall_episode_window, select_plan_recall_queries


class ContextService:
    memory: Memory

    async def _select_recall_topics(self, request, selected, dense_evidence, diagnostics=None, *, model_selection=True, exclude_episode_ids=()):
        if diagnostics is not None:
            diagnostics.update(
                status="skipped", skip_reason="no_queries" if not selected else "disabled",
                fallback_reason=dense_evidence.fallback_reason if dense_evidence else "disabled",
                candidate_count=0, selected_ids=[], candidates=[], memory_candidates=[],
                reflection_candidates=[], selected_memory_ids=[], selected_reflection_ids=[],
            )
        if not selected:
            return RecallSelection([], [], [])
        after, before = recall_episode_window(selected)
        windowed = after is not None or before is not None
        if all(not item["semantic_expression"] and not item["expression"] for item in selected):
            memories = []
            if any((selected[0].get("memory_filters") or {}).values()) or not windowed:
                memories = self.memory.rank(
                    [], min(6, max(0, self.config.memory_results)),
                    filters=selected[0].get("memory_filters"),
                )
            for row in memories:
                row["unit_ids"] = selected[0]["unit_ids"]
            episodes = self._browse_recall_window(selected[0], after, before, exclude_episode_ids) if windowed else []
            if diagnostics is not None:
                diagnostics.update(status="skipped", skip_reason="time_window_browse" if windowed else "metadata_only",
                                   candidate_count=len(episodes), selected_ids=[str(row["id"]) for row in episodes],
                                   memory_candidates=memories, selected_memory_ids=[row["id"] for row in memories])
            return RecallSelection(episodes, memories, [])
        queries = [EpisodeRecallQuery(
            expression=str(item["expression"]),
            unit_ids=tuple(str(value) for value in item["unit_ids"]),
            priority=int(item["priority"]),
            semantic_expression=str(item["semantic_expression"]),
        ) for item in selected]
        candidates = (
            self.store.search_topic_queries(
                queries, TOPIC_CANDIDATE_LIMIT, dense_evidence=dense_evidence,
                minimum_confidence=0,
                exclude_episode_ids=exclude_episode_ids,
                after=after, before=before,
            )
            if self.config.summary_results > 0 else []
        )
        if not model_selection:
            if diagnostics is not None:
                diagnostics.update(status="skipped", skip_reason="workflow_selects_candidates",
                                   candidate_count=len(candidates),
                                   selected_ids=[str(row["id"]) for row in candidates])
            return RecallSelection(candidates, [], [])
        memory_queries = [
            MemoryRecallQuery(
                expression=str(item["expression"]),
                unit_ids=tuple(str(value) for value in item["unit_ids"]),
                priority=int(item["priority"]),
                semantic_expression=str(item["semantic_expression"]),
                kinds=tuple(str(kind) for kind in item.get("kinds") or []),
            )
            for item in selected
        ]
        selection = RecallSelection([], [], [])

        async def joint_reranker(current_request, memory_candidates):
            nonlocal selection
            selection = await select_topics(
                self.provider, self.store, current_request, queries, candidates,
                memory_candidates=memory_candidates,
                thinking_effort=self.config.thinking_stages.get("topic_selection", "low"),
                diagnostics=diagnostics,
            )
            return [*selection.memories, *selection.reflections]

        if any(item.get("memory_filters") for item in selected):
            candidates_memory = (await filtered_candidates(self.memory, selected, dense_evidence)
                                 if self.config.memory_results > 0 else [])
            memories = (await joint_reranker(request, candidates_memory))[:min(6, max(0, self.config.memory_results))]
        else:
            memories = await self.memory.search(
                memory_queries, max(0, self.config.memory_results), request=request,
                dense_evidence=dense_evidence, reranker=joint_reranker,
            )
        return RecallSelection(
            selection.episodes,
            [row for row in memories if row["source"] == "confirmed"],
            [row for row in memories if row["source"] == "reflection"],
        )

    def _browse_recall_window(self, query, after, before, exclude_episode_ids=()):
        limit = max(0, self.config.summary_results)
        excluded = set(exclude_episode_ids)
        rows = [row for row in self.store.search_episodes("", limit + len(excluded), after=after, before=before)
                if str(row["id"]) not in excluded][:limit]
        for row in rows:
            row["matched_queries"] = [{"expression": "", "unit_ids": list(query["unit_ids"]), "priority": 0}]
        return rows

    def _context_compaction_tokens(self) -> int:
        return context_compaction_tokens(self.config)

    def _episode_raw_token_budget(self) -> int:
        return max(1000, self._context_compaction_tokens() // 2)

    def _recent_conversation_rows(
        self, before_timestamp: float | None = None
    ) -> list[dict[str, object]]:
        turn_limit = self.store.transcript_window_turn_limit(
            self.config.transcript_turns_min,
            self.config.transcript_turns_max,
        )
        return self.store.recent_conversation_messages(
            turn_limit,
            self._context_compaction_tokens(),
            before_timestamp,
            include_images=True,
            compact_on_budget=True,
        )

    def self_state_section(self) -> tuple[str, str]:
        return ("self_state", heartbeat_self_state_lines(
            self.store.self_state_context(affinity_enabled=self.config.affinity_enabled),
            current_time=datetime.now(self.store.timezone).isoformat(timespec="seconds"),
        ))

    def owner_idle_gap(self, shared: dict[str, object]) -> str:
        from ..transcript.rendering import owner_idle_gap_line

        return owner_idle_gap_line(shared["rows"], now=time.time(), timezone=self.store.timezone)

    def autonomous_turn_messages(self, shared: dict[str, object], current_input: str) -> list[dict[str, object]]:
        return [
            *shared["messages"],
            {"role": "user", "content": [
                {"type": "text", "text": current_input, "cache_control": {"type": "ephemeral"}},
            ]},
        ]

    @staticmethod
    def recent_message_refs(shared: dict[str, object], role: str, prefix: str) -> str:
        transcript = shared["transcript"]
        return ", ".join(dict.fromkeys(
            f"{prefix}{message_id}"
            for group in (*transcript.orphaned, *transcript.groups)
            if group.role == role
            for message_id in group.message_ids
        ))

    def shared_turn_context(self, turn_id: str) -> dict[str, object]:
        """One canonical prefix and transcript for every conversation executor."""
        from ..transcript.building import build_transcript
        from ..transcript.rendering import render_messages

        self.store.prepare_transcript_context(
            turn_id, self.config.transcript_turns_min, self.config.transcript_turns_max,
            self.config.transcript_idle_compaction_seconds, now=time.time(),
        )
        cutoff = float(self.store.turn_usage(turn_id)["started_at"])
        rows = self.store.retained_transcript_rows(self._recent_conversation_rows(cutoff))
        rows = [row for row in rows if str(row["turn_id"]) != turn_id]
        ids = list(dict.fromkeys(str(row["turn_id"]) for row in rows))
        exchanges = self.store.turn_exchanges(ids, include_reply_messages=True)
        # Runtime failure notices, events and silent turns need no LLM exchange.
        legacy_speech = {str(row["turn_id"]) for row in rows
                         if row["role"] == "assistant"
                         and row.get("delivery_state") != "internal"
                         and not row.get("turn_failure_reason")
                         and not exchanges.get(str(row["turn_id"]))}
        last_legacy = max(
            (index for index, identifier in enumerate(ids) if identifier in legacy_speech),
            default=-1,
        )
        ids = ids[last_legacy + 1:]
        retained = set(ids)
        rows = [row for row in rows if str(row["turn_id"]) in retained]
        activity = self.store.turn_activity(ids)
        transcript = build_transcript(rows, timezone=self.store.timezone, tool_activity=activity)
        memory_state = self.store.transcript_memory_context(ids)
        history = render_messages(
            [*transcript.orphaned, *transcript.groups],
            timezone=self.store.timezone, tool_activity=activity,
            native_exchanges={identifier: exchanges.get(identifier, []) for identifier in ids},
            history_format=memory_state["history_format"],
            result_store=self.tool_results,
        )
        from ..transcript.recall import compact_recall_messages
        compact_recall_messages(history, ids, result_store=self.tool_results)
        from ..transcript.recall import remove_folded_memory_evidence
        remove_folded_memory_evidence(history, memory_state.get("folded_overrides", {}))
        memories = {int(key): value for key, value in memory_state["observed"].items()
                    if value["activation"] == "always"}
        snapshot = [value for value in memory_state["snapshot"].values()
                    if value["activation"] == "always"]
        goal_state = self.store.transcript_goal_directory_context(ids, self._visible_goals())
        catalog = self.store.transcript_memory_catalog_snapshot(self.store.memory_catalog_context)
        goals = self.goal_directory_context([
            {"id": identifier, "title": title}
            for identifier, title in goal_state["snapshot"].items()
        ])
        # Insert immutable events after their observed historical turn, never
        # inside a native assistant/tool exchange.
        delta_events = [
            ("_memory_change", 0, event) for event in memory_state["events"]
        ] + [
            ("_goal_directory_change", 1, event) for event in goal_state["events"]
        ]
        delta_events.sort(
            key=lambda item: (int(item[2].get("seq", 0)), item[1], int(item[2]["revision"]))
        )
        for marker, _order, event in reversed(delta_events):
            indexes = [i for i, message in enumerate(history)
                       if event["anchor"] in message.get("_history_turn_ids", ())]
            index = max(indexes) + 1 if indexes else 0
            history.insert(index, {
                "role": "user", "content": event["content"],
                marker: event["revision"], "_context_prefix": True,
            })
        if history:
            mark_message_cache_breakpoint(history[-1])
        prefix = context_data_message(
            ("long_term_memories", self.store._memory_context(snapshot)),
            ("memory_overrides", "\n".join(memory_state["snapshot_overrides"].values())),
            ("goal_directory", goals),
            ("memory_catalog", catalog),
            required=True,
            cache_control=False,
        )
        from ...storage.memory.presentation import format_memory
        prefix["_memory_snapshot"] = {
            "access_generation": memory_state["access_generation"],
            "access_ids": [row["id"] for row in snapshot],
            "catalog": catalog,
            "revision": memory_state["revision"],
            "goal_revision": goal_state["revision"],
            "turn_ids": ids,
            "overrides": "\n".join(memory_state["overrides"].values()),
            "current": self.store._memory_context(list(memories.values())),
            "observed_memories": {
                str(key): format_memory(value) for key, value in memories.items()
            },
            "goals": goals,
        }
        episode_message = self.episode_context_message(ids, before_timestamp=cutoff)
        return {
            "rows": rows, "transcript": transcript, "history": history,
            "memories": memories,
            "episode_ids": self._episode_ids_from_message(episode_message),
            "messages": [prefix, episode_message, *history],
        }

    @staticmethod
    def _episode_ids_from_message(message: dict[str, object]) -> set[str]:
        ids: set[str] = set()
        content = message.get("content")
        if isinstance(content, str):
            texts = [content]
        elif isinstance(content, list):
            texts = [
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
        else:
            return ids
        for text in texts:
            if "<episode" not in text:
                continue
            try:
                root = ElementTree.fromstring(f"<root>{text}</root>")
            except ElementTree.ParseError:
                continue
            for node in root.findall(".//episode"):
                episode_id = node.attrib.get("id")
                if episode_id:
                    ids.add(episode_id)
        return ids

    def _plan_from_submission(
        self,
        events: list[IncomingMessage],
        arguments: dict[str, object],
        *,
        turn_id: str,
        revision: int,
    ) -> dict[str, object]:
        """Store query provenance internally without exposing routing fields to the model."""
        from ..tool_contracts.context import recall_search_arguments
        search = recall_search_arguments(arguments)
        event_ids = [event.event_id for event in events]
        units = [{
            "id": f"u{index}", "event_ids": event_ids, "intent": semantic,
            "recall_queries": [{"semantic": semantic, "keywords": search["keyword"]}],
            "memory_filters": search["filters"],
            **({"episode_time_range": search["time_range"]} if search["time_range"] else {}),
        } for index, semantic in enumerate(search["semantic"] or [""], 1)]
        return {
            "version": 7,
            "intent_units": units,
            "episode_links": [],
            "uncertainty": [],
        }

    def _visible_goals(self) -> list[dict[str, object]]:
        return self.store.list_goals()[: self.config.policies.context.max_visible_goals]

    def goal_directory_context(self, goals: list[dict[str, object]] | None = None) -> str:
        """Render the lightweight directory of visible Goals without running full recall."""
        rows = self._visible_goals() if goals is None else goals
        return _goal_directory_lines(rows)

    def owner_context_baseline(self) -> dict[str, str]:
        """Assemble the context that holds before any recall decision is made.

        The fixed memory baseline and Goals do not
        depend on what this input turns out to need, so they are available
        before the Owner decides anything. Query-driven evidence arrives later,
        as the result of that decision.
        """

        retrieval = build_plan_retrieval(
            self.store,
            {"version": 7, "intent_units": []},
            self.config,
        )
        return assemble_main_context(
            self.store,
            retrieval,
            self.config.summary_tokens,
        )

    def _recent_episode_candidates(self, turn_ids: list[str]) -> list[dict[str, object]]:
        limit = max(0, self.config.summary_results)
        if not limit:
            return []
        selected = self.store.episode_directory_for_turns(
            turn_ids, exclude_runtime_archives=True
        )[:limit]
        seen = {str(item["id"]) for item in selected}
        if len(selected) < limit:
            for episode in self.store.list_recent_episode_directory(
                limit + len(selected), exclude_runtime_archives=True
            ):
                episode_id = str(episode["id"])
                if episode_id in seen:
                    continue
                selected.append({
                    "id": episode_id,
                    "title": episode["title"],
                    "narrative_summary": episode["narrative_summary"],
                    "last_activity_timestamp": episode["last_activity_timestamp"],
                    "turn_ids": [],
                })
                seen.add(episode_id)
                if len(selected) == limit:
                    break
        return selected

    def episode_context_message(
        self, turn_ids: list[str], *, before_timestamp: float
    ) -> dict[str, object]:
        """Index episodes with historical turns outside the retained transcript."""
        def build_content():
            summaries = recent_episode_lines(
                self.store.compacted_episode_directory(
                    turn_ids, self.config.summary_results, before_timestamp=before_timestamp
                ),
                {},
            )
            return context_data_message(
                ("recent_episodes", summaries or "No episode summaries available."),
                required=True,
            )["content"]

        message = context_data_message(("recent_episodes", ""), required=True)
        assert message is not None
        message["content"] = self.store.transcript_episode_snapshot(build_content)
        message["_episode_summary_before"] = before_timestamp
        return message

    def owner_context_candidates(
        self, turn_ids: list[str], labels: dict[str, str] | None = None
    ) -> dict[str, str]:
        """List the open Episodes an Owner context decision can continue."""

        return {
            "recent_episodes": recent_episode_lines(
                self._recent_episode_candidates(turn_ids),
                labels or {},
            ),
        }

    async def submit_owner_context(
        self,
        events: list[IncomingMessage],
        turn_id: str,
        arguments: dict[str, object],
        *,
        model_selection: bool = True,
        current_episode_ids: tuple[str, ...] = (),
    ) -> dict[str, str]:
        """Persist the Owner's context decision and return the evidence it asked for."""

        record = self.store.context_plan(turn_id)
        revision = int(record["revision"]) + 1 if record is not None else 1
        plan = self._plan_from_submission(
            events,
            arguments,
            turn_id=turn_id,
            revision=revision,
        )
        selected, _emitted, _skipped = select_plan_recall_queries(plan)
        dense_evidence = None
        if any(item["semantic_expression"] or item["expression"] for item in selected):
            dense_evidence = await self.semantic_recall.prepare(
                [
                    MemoryRecallQuery(
                        expression=str(item["expression"]),
                        unit_ids=tuple(str(value) for value in item["unit_ids"]),
                        priority=int(item["priority"]),
                        semantic_expression=str(item["semantic_expression"]),
                        kinds=tuple(str(kind) for kind in item.get("kinds") or []),
                    )
                    for item in selected
                ],
                output_limit=max(self.config.memory_results, TOPIC_CANDIDATE_LIMIT),
            )
        topic_selection = {}
        current_episode_ids = tuple(set(current_episode_ids) | {
            item["episode_id"] for item in self.store.episodes_for_turns([turn_id]).values()
        })
        selection = await self._select_recall_topics(
            ("\n".join(event.text for event in events) or
             "\n".join(str(unit["intent"]) for unit in plan["intent_units"])),
            selected, dense_evidence, topic_selection, model_selection=model_selection,
            exclude_episode_ids=current_episode_ids,
        )
        retrieval = build_plan_retrieval(
            self.store, plan, self.config, dense_evidence=dense_evidence,
            selected_episode_rows=selection.episodes,
            selected_memory_rows=[*selection.memories, *selection.reflections],
            topic_selection=topic_selection,
        )
        # The tool observation returns only this call's searched evidence.
        observation = copy.deepcopy(retrieval)
        search_units = {
            str(unit_id) for query in selected for unit_id in query.get("unit_ids", [])
        }
        for field in ("recall_memories", "reflection_memories", "episodes"):
            observation[field] = [
                item for item in observation.get(field, [])
                if search_units.intersection(str(value) for value in item.get("unit_ids", []))
            ]
        source_ids = [event.event_id for event in events]
        if record is not None and record["state"] == "recalled":
            # A new query angle is not a new owner request. Only new owner input
            # can revise the original intent/routing. Keep each search separately.
            if record["source_event_ids"] == source_ids:
                query_plan = plan
                plan = copy.deepcopy(record["plan"])
                plan.setdefault("supplemental_queries", []).append(query_plan)
            for field, identity in (
                ("recall_memories", "id"),
                ("episodes", "episode_id"),
            ):
                combined = {item[identity]: item for item in record["retrieval"].get(field, [])}
                combined.update({item[identity]: item for item in retrieval.get(field, [])})
                retrieval[field] = list(combined.values())
            retrieval["effective_recall_queries"] = list(dict.fromkeys([
                *record["retrieval"].get("effective_recall_queries", []),
                *retrieval.get("effective_recall_queries", []),
            ]))
            retrieval["query_recall"] = "\n".join(filter(None, [
                record["retrieval"].get("query_recall", ""),
                f"recall_revision={revision}", retrieval.get("query_recall", ""),
            ]))
        # Do not supersede the previous successful recall before retrieval succeeds.
        saved = self.store.save_context_plan(turn_id, revision, source_ids, plan)
        self.store.save_context_retrieval(
            turn_id, int(saved["revision"]), retrieval, state="recalled"
        )
        return assemble_main_context(
            self.store,
            observation,
            self.config.summary_tokens,
            include_episode_xml=False,
        )

    async def prepare_heartbeat_context(
        self, arguments: dict[str, object]
    ) -> dict[str, object]:
        activity = " ".join(str(arguments.get("activity") or "").split())[:300]
        mode = str(arguments.get("mode") or "")
        recall_mode = str(arguments.get("recall_mode") or "")
        strategy = [
            " ".join(str(item).split())[:300]
            for item in (arguments.get("strategy") or [])
            if str(item).strip()
        ][:4]
        raw_queries = arguments.get("recall_queries")
        queries = [
            {
                "semantic": " ".join(str(query.get("semantic") or "").split())[:240],
                "keywords": [
                    " ".join(str(keyword).split())[:60]
                    for keyword in (query.get("keywords") or [])
                    if " ".join(str(keyword).split())
                ][:6],
            }
            for query in (raw_queries if isinstance(raw_queries, list) else [])
            if isinstance(query, dict)
        ][:6]
        if not activity or mode not in {"work", "rest"}:
            raise ValueError("heartbeat_begin requires an activity and work/rest mode")
        if recall_mode not in {"search", "skip"}:
            raise ValueError("heartbeat recall_mode must be search or skip")
        if recall_mode == "search" and not queries:
            raise ValueError("heartbeat search requires at least one recall query")
        if recall_mode == "skip" and queries:
            raise ValueError("heartbeat skip requires empty recall_queries")
        if mode == "rest" and strategy:
            raise ValueError("heartbeat rest requires an empty strategy")
        if mode == "work" and not strategy:
            raise ValueError("heartbeat work requires an execution strategy")
        plan = {
            "version": 4,
            "activity": {
                "intent": activity,
                "kind": arguments.get("kind", []),
                "memory_filters": MOMOI_MEMORY_TAGS.filters(arguments.get("memory_filters")),
                "recall_mode": recall_mode,
                "recall_queries": queries if recall_mode == "search" else [],
                **({"episode_time_range": arguments["episode_time_range"]}
                   if recall_mode == "search" and arguments.get("episode_time_range") else {}),
            },
            "strategy": strategy,
        }
        selected, _emitted, _skipped = select_plan_recall_queries(plan)
        dense_evidence = None
        if any(item["semantic_expression"] or item["expression"] for item in selected):
            dense_evidence = await self.semantic_recall.prepare(
                [
                    MemoryRecallQuery(
                        expression=str(item["expression"]),
                        unit_ids=tuple(str(value) for value in item["unit_ids"]),
                        priority=int(item["priority"]),
                        semantic_expression=str(item["semantic_expression"]),
                        kinds=tuple(str(kind) for kind in item.get("kinds") or []),
                    )
                    for item in selected
                ],
                output_limit=max(self.config.memory_results, TOPIC_CANDIDATE_LIMIT),
            )
        topic_selection = {}
        selection = await self._select_recall_topics(activity, selected, dense_evidence, topic_selection)
        retrieval = build_plan_retrieval(
            self.store, plan, self.config, dense_evidence=dense_evidence,
            selected_episode_rows=selection.episodes,
            selected_memory_rows=[*selection.memories, *selection.reflections],
            topic_selection=topic_selection,
        )
        return {
            "plan": plan,
            "memory_snapshots": self.memory.snapshots([
                item["id"] for item in retrieval["recall_memories"]
            ]),
            "context": assemble_main_context(
                self.store,
                retrieval,
                self.config.summary_tokens,
                include_episode_xml=False,
            ),
        }

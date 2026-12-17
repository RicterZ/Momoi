"""Bounded private candidates; similarity proposes comparisons, never mutations."""
from copy import deepcopy
from itertools import zip_longest
import math
import unicodedata

from ..retrieval.bm25 import bm25_scores
from ..retrieval.models import MemoryRecallQuery
from ..retrieval.sparse import StringSearchBackend, search_expression
from ..text import estimate_tokens
from ..storage.records import memory_scope

MAX_REQUESTS = 8
# Production replay: larger caps add context cost without gains once known targets are retained.
# See docs/memory-candidate-calibration.md for the dataset and limits.
PER_REQUEST = 8
MAX_CANDIDATES = 32
CANDIDATE_TOKENS = 8000


class CandidateBudgetExceeded(ValueError):
    pass


def normalized(text):
    return unicodedata.normalize('NFC', text).strip()


def check_budget(rows):
    if len(rows) > MAX_CANDIDATES or sum(estimate_tokens(str(row['content'])) for row in rows.values()) > CANDIDATE_TOKENS:
        raise CandidateBudgetExceeded('memory candidate budget exceeded; split or defer this batch')


class WriteCandidates:
    def __init__(self, repository, recall):
        self.repository = repository
        self.recall = recall

    async def collect(self, context, expressions=None, *, tags=None):
        rows = self.repository.planning_rows()
        tag_filter = list(dict.fromkeys(tags or ()))
        if expressions is None:
            queries = [str(request['content']) for request in context.requests]
        else:
            queries = list(expressions)
        if len(queries) > MAX_REQUESTS:
            raise CandidateBudgetExceeded('at most eight memory requests or searches per batch')
        by_id = {row['id']: row for row in rows}
        mandatory = {identifier: row for identifier, row in context.snapshots.items() if identifier in by_id}
        scopes_all = {
            r.get('scope', memory_scope(by_id[r['target_id']]) if r.get('target_id') in by_id else None)
            for r in context.requests
        }
        pools = {}
        for query in queries:
            relevant_requests = context.requests if expressions is not None else [r for r in context.requests if r['content'] == query]
            scopes = {r.get('scope', memory_scope(by_id[r['target_id']]) if r.get('target_id') in by_id else None)
                      for r in relevant_requests}
            eligible = [
                row for row in rows
                if (None in scopes or memory_scope(row) in scopes)
                and (not tag_filter or any(t in row['meta'].get('tags', []) for t in tag_filter))
            ]
            pools[query] = frozenset(str(row['id']) for row in eligible)
            for row in eligible:
                if (row['id'] in {r.get('target_id') for r in relevant_requests}
                        or normalized(row['content']) in {normalized(str(r['content'])) for r in relevant_requests}):
                    mandatory[row['id']] = deepcopy(row)
        check_budget(mandatory)
        dense = None
        if queries and self.recall is not None and self.recall.dense_recall is not None and rows:
            dense = await self.recall.dense_recall(
                [MemoryRecallQuery(query) for query in queries], PER_REQUEST, eligible_ids=pools,
            )
        fallback = getattr(dense, 'fallback_reason', '') if dense is not None else ('disabled' if queries else '')
        # Preserve a failed query across subsequent successful searches in this plan.
        if fallback and context.retrieval_fallback in ('', 'disabled', 'no_active_space', 'building_initial_space'):
            context.retrieval_fallback = fallback
        additions = []
        if tag_filter and not queries:
            bucket = [
                row for row in rows
                if (not scopes_all or None in scopes_all or memory_scope(row) in scopes_all)
                and any(t in row['meta'].get('tags', []) for t in tag_filter)
            ]
            bucket.sort(key=lambda row: (row['updated_at'], row['id']), reverse=True)
            additions.extend(bucket[: PER_REQUEST * 2])
        for query in queries:
            literal, semantic = [], []
            eligible_rows = [row for row in rows if str(row['id']) in pools[query]]
            bm25 = (
                bm25_scores(query, [f"{row['key']}\n{row['content']}" for row in eligible_rows])
                if eligible_rows
                else []
            )
            bm25_floor = min(1.5, 0.25 * math.log(1 + len(eligible_rows))) if eligible_rows else 1.5
            for row, bm25_score in zip(eligible_rows, bm25):
                match = search_expression(query, (row['key'], row['content']), StringSearchBackend())
                hit = dense.memory.get(query, {}).get(('confirmed_memory', str(row['id']))) if dense else None
                thresholds = dense.thresholds('confirmed_memory') if dense else None
                cosine = hit.cosine if hit and thresholds and hit.cosine >= thresholds.support else 0.0
                bm25_hit = bm25_score > 0 and bm25_score >= bm25_floor
                coverage = match.score if match else (bm25_score * 0.1 if bm25_hit else 0.0)
                if match or bm25_hit:
                    literal.append((coverage, cosine, row['updated_at'], row['id'], row))
                if cosine:
                    semantic.append((cosine, coverage, row['updated_at'], row['id'], row))
            literal.sort(key=lambda item: item[:-1], reverse=True)
            semantic.sort(key=lambda item: item[:-1], reverse=True)
            # Give both retrieval paths space: literal noise must not hide a paraphrase.
            selected = {}
            for pair in zip_longest(semantic, literal):
                for item in pair:
                    if item is not None and len(selected) < PER_REQUEST:
                        selected.setdefault(item[-1]['id'], item[-1])
                if len(selected) == PER_REQUEST:
                    break
            additions.extend(selected.values())
        # Mandatory records cannot be silently trimmed; optional records fit the remaining budget.
        for row in additions:
            proposed = dict(mandatory)
            proposed[row['id']] = deepcopy(row)
            try:
                check_budget(proposed)
            except CandidateBudgetExceeded:
                context.retrieval_fallback = 'candidate_budget_exceeded'
                continue
            mandatory = proposed
        context.snapshots.clear()
        context.snapshots.update(mandatory)
        return context

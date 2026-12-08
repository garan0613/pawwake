"""Conversation, partition state, token usage, and conversation exports."""

import json
from datetime import datetime, timedelta, timezone as dt_timezone

import shared
from db import core as db_core
from db import search as db_search


SUPERSEDED_EVENT_RETENTION_DAYS = 30
SUPERSEDED_EVENT_CLEANUP_BATCH_SIZE = 100
SUPERSEDED_EVENT_CLEANUP_INITIAL_DELAY_SECONDS = 60
SUPERSEDED_EVENT_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60


async def _park_session_cache_states(conn, session_ids: list):
    """寄存第一次整段删除前的缓存；后续删除不得覆盖最早快照。"""
    if not session_ids:
        return
    await conn.execute(
        """INSERT INTO session_cache_state AS scs (
               session_id, summary, a_start_round,
               deleted_summary, deleted_a_start_round, deleted_cache_valid,
               updated_at
           )
           SELECT sid, '', 0, '', 0, TRUE, NOW()
           FROM unnest($1::text[]) AS ids(sid)
           ON CONFLICT (session_id) DO UPDATE
           SET deleted_summary = CASE
                   WHEN scs.deleted_cache_valid IS NULL THEN COALESCE(scs.summary, '')
                   ELSE scs.deleted_summary
               END,
               deleted_a_start_round = CASE
                   WHEN scs.deleted_cache_valid IS NULL THEN COALESCE(scs.a_start_round, 0)
                   ELSE scs.deleted_a_start_round
               END,
               deleted_cache_valid = COALESCE(scs.deleted_cache_valid, TRUE),
               summary = '',
               a_start_round = 0,
               updated_at = NOW()""",
        session_ids,
    )


async def _restore_session_cache_states(conn, session_ids: list):
    """有效快照覆盖删后缓存；失效快照安全降级为整段重算。"""
    if not session_ids:
        return
    await conn.execute(
        """UPDATE session_cache_state
           SET summary = CASE
                   WHEN deleted_cache_valid IS TRUE THEN COALESCE(deleted_summary, '')
                   ELSE ''
               END,
               a_start_round = CASE
                   WHEN deleted_cache_valid IS TRUE THEN COALESCE(deleted_a_start_round, 0)
                   ELSE 0
               END,
               deleted_summary = NULL,
               deleted_a_start_round = NULL,
               deleted_cache_valid = NULL,
               updated_at = NOW()
           WHERE session_id = ANY($1)""",
        session_ids,
    )


async def _invalidate_deleted_cache_states(conn, session_ids: list, clear_active: bool = False):
    """旧段被改动时让寄存失效；旧段清空后允许下一次重新寄存。"""
    if not session_ids:
        return
    await conn.execute(
        """UPDATE session_cache_state AS scs
           SET summary = CASE WHEN $2::boolean THEN '' ELSE scs.summary END,
               a_start_round = CASE WHEN $2::boolean THEN 0 ELSE scs.a_start_round END,
               deleted_summary = NULL,
               deleted_a_start_round = NULL,
               deleted_cache_valid = CASE WHEN EXISTS (
                   SELECT 1 FROM conversations c
                   WHERE c.session_id = scs.session_id
                     AND c.deletion_scope = 'conversation'
               ) THEN FALSE ELSE NULL END,
               updated_at = NOW()
           WHERE scs.session_id = ANY($1)
             AND scs.deleted_cache_valid IS NOT NULL""",
        session_ids,
        clear_active,
    )


# ============================================================
# 对话记录操作
# ============================================================

async def save_message(
    session_id: str,
    role: str,
    content: str,
    model: str = "",
    metadata: str = None,
    event_id: str = None,
):
    event_id = (
        db_core.normalize_event_id(event_id)
        if event_id is not None
        else db_core.new_event_id()
    )
    tsv_text = (
        db_search.jieba_tokenize_for_tsv(content or "")
        if shared.CONVERSATION_RECALL_ENABLED
        else None
    )
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO conversations (
                   event_id, session_id, role, content, model, metadata, content_tsv
               ) VALUES (
                   $1, $2, $3, $4, $5, $6,
                   array_to_tsvector(string_to_array($7, ' '))
               )
               ON CONFLICT (event_id) DO NOTHING
               RETURNING id""",
            event_id, session_id, role, content, model, metadata, tsv_text,
        )
        if row is None:
            existing = await conn.fetchrow(
                """SELECT id, session_id, role, content, model, metadata
                   FROM conversations WHERE event_id = $1""",
                event_id,
            )
            if not existing or any((
                existing["session_id"] != session_id,
                existing["role"] != role,
                existing["content"] != content,
                (existing["model"] or "") != (model or ""),
                existing["metadata"] != metadata,
            )):
                raise ValueError(f"event_id {event_id!r} 已对应另一条消息")
            row = existing
    message_id = row["id"] if row else None
    if (
        message_id is not None
        and shared.CONVERSATION_RECALL_ENABLED
        and shared.EMBEDDING_API_KEY
        and content
        and content.strip()
    ):
        db_search.kick_embedding_backfill()
    return message_id


async def get_last_user_content(session_id: str) -> str:
    """获取指定session最后一条user消息的content"""
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT content FROM conversations
            WHERE session_id = $1 AND role = 'user' AND deleted_at IS NULL
            ORDER BY created_at DESC
            LIMIT 1
        """, session_id)
        return row['content'] if row else ""


async def get_last_user_event_id(session_id: str) -> str | None:
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """SELECT event_id FROM conversations
               WHERE session_id = $1 AND role = 'user' AND deleted_at IS NULL
               ORDER BY created_at DESC, id DESC LIMIT 1""",
            session_id,
        )


async def update_last_assistant_message(
    session_id: str,
    new_content: str,
    model: str = "",
    event_id: str = None,
):
    """追加 re-roll 版本并隐藏旧回复，保留旧 event 供来源下钻。"""
    event_id = (
        db_core.normalize_event_id(event_id)
        if event_id is not None
        else db_core.new_event_id()
    )
    pool = await db_core.get_pool()
    replacement_id = None
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("""
                SELECT id, event_id, metadata, created_at FROM conversations
                WHERE session_id = $1 AND role = 'assistant' AND deleted_at IS NULL
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                FOR UPDATE
            """, session_id)
            if not row:
                return None
            embedding_column = "embedding" if db_core.HAS_PGVECTOR else "embedding_json"
            tsv_text = (
                db_search.jieba_tokenize_for_tsv(new_content or "")
                if shared.CONVERSATION_RECALL_ENABLED
                else None
            )
            replacement = await conn.fetchrow(
                f"""INSERT INTO conversations (
                       event_id, session_id, role, content, model, metadata, created_at,
                       content_tsv, supersedes_event_id, {embedding_column}
                   ) VALUES (
                       $1, $2, 'assistant', $3, $4, $5, $6,
                       array_to_tsvector(string_to_array($7, ' ')), $8, NULL
                   )
                   RETURNING id""",
                event_id, session_id, new_content, model, row["metadata"],
                row["created_at"], tsv_text, row["event_id"],
            )
            await conn.execute(
                """UPDATE conversations
                   SET deleted_at = NOW(), deletion_scope = 'superseded'
                   WHERE id = $1""",
                row["id"],
            )
            replacement_id = int(replacement["id"])
    if (
        shared.CONVERSATION_RECALL_ENABLED
        and shared.EMBEDDING_API_KEY
        and new_content
        and new_content.strip()
    ):
        db_search.kick_embedding_backfill()
    return replacement_id


async def search_conversations(query: str, limit: int = 20, offset: int = 0):
    """搜索对话内容，返回匹配的session列表"""
    keywords = db_search.extract_search_keywords(query)
    if not keywords:
        return [], 0

    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        where_parts = []
        params = []
        for i, kw in enumerate(keywords):
            where_parts.append(f"c.content ILIKE '%' || ${i+1} || '%'")
            params.append(kw)
        where_clause = " OR ".join(where_parts)

        count_sql = f"""
            SELECT COUNT(DISTINCT c.session_id) as total
            FROM conversations c
            WHERE c.deleted_at IS NULL AND ({where_clause})
        """
        total_row = await conn.fetchrow(count_sql, *params)
        total = total_row['total'] if total_row else 0

        if total == 0:
            return [], 0

        limit_idx = len(params) + 1
        offset_idx = len(params) + 2
        params.extend([limit, offset])

        sql = f"""
            WITH matched_sessions AS (
                SELECT DISTINCT c.session_id
                FROM conversations c
                WHERE c.deleted_at IS NULL AND ({where_clause})
            ),
            session_info AS (
                SELECT
                    ms.session_id,
                    MIN(c.created_at) as first_time,
                    MAX(c.created_at) as last_time,
                    COUNT(*) as message_count
                FROM matched_sessions ms
                JOIN conversations c ON c.session_id = ms.session_id
                                    AND c.deleted_at IS NULL
                GROUP BY ms.session_id
            )
            SELECT
                si.session_id,
                si.first_time,
                si.last_time,
                si.message_count
            FROM session_info si
            ORDER BY si.last_time DESC
            LIMIT ${limit_idx} OFFSET ${offset_idx}
        """
        rows = await conn.fetch(sql, *params)

        results = []
        for r in rows:
            results.append({
                'session_id': r['session_id'],
                'first_time': r['first_time'].isoformat() if r['first_time'] else None,
                'last_time': r['last_time'].isoformat() if r['last_time'] else None,
                'message_count': r['message_count'],
            })

        return results, total


async def update_message_content(message_id: int, new_content: str):
    """追加消息编辑版本并隐藏旧版本。"""
    tsv_text = (
        db_search.jieba_tokenize_for_tsv(new_content or "")
        if shared.CONVERSATION_RECALL_ENABLED
        else None
    )
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        embedding_column = "embedding" if db_core.HAS_PGVECTOR else "embedding_json"
        result = await conn.execute(
            f"""WITH old AS (
                   UPDATE conversations
                   SET deleted_at = NOW(), deletion_scope = 'superseded'
                   WHERE id = $4 AND deleted_at IS NULL
                   RETURNING event_id, session_id, role, model, metadata, created_at
               )
               INSERT INTO conversations (
                   event_id, session_id, role, content, model, metadata, created_at,
                   content_tsv, supersedes_event_id, {embedding_column}
               )
               SELECT $3, session_id, role, $1, model, metadata, created_at,
                      array_to_tsvector(string_to_array($2, ' ')), event_id, NULL
               FROM old""",
            new_content, tsv_text, db_core.new_event_id(), message_id,
        )
    updated = int(result.split()[-1]) if result else 0
    if (
        updated
        and shared.CONVERSATION_RECALL_ENABLED
        and shared.EMBEDDING_API_KEY
        and new_content
        and new_content.strip()
    ):
        db_search.kick_embedding_backfill()
    return updated


async def delete_single_message(message_id: int):
    """软删除单条对话消息。"""
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            session_id = await conn.fetchval(
                """UPDATE conversations
                   SET deleted_at = NOW(), deletion_scope = 'message'
                   WHERE id = $1 AND deleted_at IS NULL
                   RETURNING session_id""",
                message_id,
            )
            return int(bool(session_id))


async def restore_single_message(message_id: int):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            session_id = await conn.fetchval(
                """UPDATE conversations SET deleted_at = NULL, deletion_scope = NULL
                   WHERE id = $1 AND deleted_at IS NOT NULL
                     AND deletion_scope IS DISTINCT FROM 'superseded'
                   RETURNING session_id""",
                message_id,
            )
            if session_id:
                await _invalidate_deleted_cache_states(conn, [session_id], clear_active=True)
            return int(bool(session_id))


async def _permanently_delete_archived_chains(
    conn,
    *,
    message_id: int = None,
    session_ids: list = None,
):
    return await conn.fetch(
        """WITH RECURSIVE chain AS (
               SELECT event_id, supersedes_event_id, session_id
               FROM conversations
               WHERE deleted_at IS NOT NULL
                 AND deletion_scope IS DISTINCT FROM 'superseded'
                 AND (($1::integer IS NOT NULL AND id = $1)
                      OR ($1::integer IS NULL AND session_id = ANY($2::text[])))
               UNION
               SELECT candidate.event_id, candidate.supersedes_event_id,
                      candidate.session_id
               FROM conversations AS candidate
               JOIN chain ON candidate.session_id = chain.session_id
                 AND (candidate.event_id = chain.supersedes_event_id
                      OR candidate.supersedes_event_id = chain.event_id)
           )
           DELETE FROM conversations AS message
           USING chain
           WHERE message.event_id = chain.event_id
           RETURNING message.session_id, message.deletion_scope""",
        message_id,
        session_ids or [],
    )


async def permanently_delete_single_message(message_id: int):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await _permanently_delete_archived_chains(
                conn,
                message_id=message_id,
            )
            if rows:
                session_ids = sorted({row['session_id'] for row in rows})
                if any(row['deletion_scope'] == 'conversation' for row in rows):
                    await _invalidate_deleted_cache_states(conn, session_ids)
                await conn.execute(
                    """DELETE FROM session_cache_state scs
                       WHERE scs.session_id = ANY($1::text[])
                         AND NOT EXISTS (
                             SELECT 1 FROM conversations c
                             WHERE c.session_id = scs.session_id
                         )""",
                    session_ids,
                )
            return int(bool(rows))


async def cleanup_unreferenced_superseded_events(
    days: int = SUPERSEDED_EVENT_RETENTION_DAYS,
):
    cutoff = datetime.now(dt_timezone.utc) - timedelta(days=days)
    deleted = 0
    pool = await db_core.get_pool()
    while True:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("LOCK TABLE memories IN SHARE MODE")
                rows = await conn.fetch(
                    """SELECT message.id
                       FROM conversations AS message
                       WHERE message.deletion_scope = 'superseded'
                         AND message.deleted_at < $1
                         AND NOT EXISTS (
                             SELECT 1 FROM memories AS memory
                             WHERE message.event_id = ANY(
                                 COALESCE(memory.source_event_ids, '{}'::text[])
                             )
                         )
                       ORDER BY message.deleted_at DESC, message.id DESC
                       LIMIT $2
                       FOR UPDATE SKIP LOCKED""",
                    cutoff,
                    SUPERSEDED_EVENT_CLEANUP_BATCH_SIZE,
                )
                if not rows:
                    return deleted
                for row in rows:
                    candidate = await conn.fetchrow(
                        """SELECT event_id, supersedes_event_id, session_id
                           FROM conversations
                           WHERE id = $1 AND deletion_scope = 'superseded'
                           FOR UPDATE""",
                        row["id"],
                    )
                    if not candidate:
                        continue
                    await conn.execute(
                        """UPDATE conversations
                           SET supersedes_event_id = $1
                           WHERE session_id = $2 AND supersedes_event_id = $3""",
                        candidate["supersedes_event_id"],
                        candidate["session_id"],
                        candidate["event_id"],
                    )
                    result = await conn.execute(
                        """DELETE FROM conversations
                           WHERE id = $1 AND deletion_scope = 'superseded'""",
                        row["id"],
                    )
                    deleted += int(result.split()[-1]) if result else 0


# ============================================================
# 对话历史读取（分区缓存用）
# ============================================================

async def get_conversation_messages(session_id: str, limit: int = 100):
    """按时间正序读取session的消息"""
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, event_id, role, content, metadata, created_at
            FROM conversations
            WHERE session_id = $1 AND deleted_at IS NULL
            ORDER BY created_at ASC, id ASC
            LIMIT $2
        """, session_id, limit)
        return [dict(r) for r in rows]


# ============================================================
# 分区缓存状态管理
# ============================================================

def _active_seen_fragment_ids(seen_fragment_times, ttl_hours: float, now=None) -> list:
    """Return fragment IDs whose individual seen timestamps are still inside TTL."""
    if ttl_hours <= 0:
        return []
    if isinstance(seen_fragment_times, str):
        try:
            seen_fragment_times = json.loads(seen_fragment_times)
        except (json.JSONDecodeError, ValueError):
            return []
    if not isinstance(seen_fragment_times, dict):
        return []

    now = now or datetime.now(dt_timezone.utc)
    cutoff = now - timedelta(hours=ttl_hours)
    active = []
    for fragment_id, raw_seen_at in seen_fragment_times.items():
        try:
            if isinstance(raw_seen_at, datetime):
                seen_at = raw_seen_at
            else:
                seen_at = datetime.fromisoformat(str(raw_seen_at).replace("Z", "+00:00"))
            if seen_at.tzinfo is None:
                seen_at = seen_at.replace(tzinfo=dt_timezone.utc)
            if seen_at >= cutoff:
                active.append(str(fragment_id))
        except (TypeError, ValueError):
            continue
    return sorted(set(active))


def _active_seen_memory_ids(seen_memory_times, ttl_hours: float, now=None) -> list:
    """Return integer memory IDs whose individual seen timestamps are inside TTL."""
    active = []
    for memory_id in _active_seen_fragment_ids(seen_memory_times, ttl_hours, now):
        try:
            active.append(int(memory_id))
        except (TypeError, ValueError):
            continue
    return sorted(set(active))


async def get_active_seen_memory_ids(session_id: str, ttl_hours: float = 6) -> list:
    """Read only the memory seen ledger for one partition session."""
    ttl_hours = float(ttl_hours)
    if not session_id or ttl_hours <= 0:
        return []
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        seen_memory_times = await conn.fetchval(
            """SELECT seen_memory_times
               FROM session_cache_state WHERE session_id = $1""",
            session_id,
        )
    return _active_seen_memory_ids(seen_memory_times or {}, ttl_hours)


async def get_session_cache_state(session_id: str, seen_ttl_hours: float = None) -> dict:
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT summary, a_start_round, seen_fragment_ids,
                      seen_fragment_times, updated_at
               FROM session_cache_state WHERE session_id = $1""",
            session_id
        )
        if row:
            raw_summary = row['summary'] or ''
            summary_parts = []
            if raw_summary:
                try:
                    parsed = json.loads(raw_summary)
                    if isinstance(parsed, list):
                        summary_parts = parsed
                    else:
                        summary_parts = [raw_summary]
                except (json.JSONDecodeError, ValueError):
                    summary_parts = [raw_summary]
            raw_seen_times = row.get('seen_fragment_times') or {}
            if isinstance(raw_seen_times, str):
                try:
                    raw_seen_times = json.loads(raw_seen_times)
                except (json.JSONDecodeError, ValueError):
                    raw_seen_times = {}
            if not raw_seen_times and row['seen_fragment_ids']:
                legacy_seen_at = row['updated_at'] or datetime.now(dt_timezone.utc)
                raw_seen_times = {
                    str(fragment_id): legacy_seen_at.isoformat()
                    for fragment_id in row['seen_fragment_ids']
                }
            seen_fragment_ids = (
                _active_seen_fragment_ids(raw_seen_times, seen_ttl_hours)
                if seen_ttl_hours is not None
                else sorted(str(fragment_id) for fragment_id in raw_seen_times)
            )
            return {
                'summary_parts': summary_parts,
                'a_start_round': row['a_start_round'] or 0,
                'seen_fragment_ids': seen_fragment_ids,
                'updated_at': row['updated_at'],
            }
        return {
            'summary_parts': [],
            'a_start_round': 0,
            'seen_fragment_ids': [],
            'updated_at': None,
        }


async def save_session_cache_state(session_id: str, summary_parts: list, a_start_round: int):
    summary_json = json.dumps(summary_parts, ensure_ascii=False)
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO session_cache_state (session_id, summary, a_start_round, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (session_id)
            DO UPDATE SET summary = $2, a_start_round = $3, updated_at = NOW()
        """, session_id, summary_json, a_start_round)


async def _merge_seen_ledger(session_id: str, column: str, fresh_seen: str, ttl_hours: float):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"""INSERT INTO session_cache_state (
                   session_id, {column}, updated_at
               ) VALUES ($1, $2::jsonb, NOW())
               ON CONFLICT (session_id) DO UPDATE
               SET {column} = (
                       SELECT COALESCE(
                           jsonb_object_agg(active.key, active.value),
                            '{{}}'::jsonb
                       )
                       FROM jsonb_each(
                           COALESCE(
                               session_cache_state.{column},
                               '{{}}'::jsonb
                           )
                       ) AS active(key, value)
                        WHERE (active.value #>> '{{}}')::timestamptz >=
                             NOW() - ($3::double precision * INTERVAL '1 hour')
                   ) || EXCLUDED.{column},
                   updated_at = NOW()""",
            session_id, fresh_seen, ttl_hours,
        )


async def mark_fragments_seen(session_id: str, fragment_ids: list, ttl_hours: float = 6):
    """成功请求结束后原子合并已注入 fragment_id，不覆盖分区摘要状态。"""
    ids = sorted({str(value) for value in fragment_ids if value})
    ttl_hours = float(ttl_hours)
    if not session_id or not ids or ttl_hours <= 0:
        return 0
    seen_at = datetime.now(dt_timezone.utc).isoformat()
    fresh_seen = json.dumps(
        {fragment_id: seen_at for fragment_id in ids},
        ensure_ascii=False,
    )
    await _merge_seen_ledger(
        session_id,
        "seen_fragment_times",
        fresh_seen,
        ttl_hours,
    )
    return len(ids)


async def mark_memories_seen(session_id: str, memory_ids: list, ttl_hours: float = 6):
    """成功请求结束后原子合并已注入 memory id，不覆盖分区与对话召回状态。"""
    ids = sorted({
        int(value)
        for value in memory_ids
        if isinstance(value, int) and not isinstance(value, bool)
    })
    ttl_hours = float(ttl_hours)
    if not session_id or not ids or ttl_hours <= 0:
        return 0
    seen_at = datetime.now(dt_timezone.utc).isoformat()
    fresh_seen = json.dumps(
        {str(memory_id): seen_at for memory_id in ids},
        ensure_ascii=False,
    )
    await _merge_seen_ledger(
        session_id,
        "seen_memory_times",
        fresh_seen,
        ttl_hours,
    )
    return len(ids)


# ============================================================
# Token 使用记录
# ============================================================

async def ensure_token_usage_table():
    """确保token_usage表存在（在init_tables里调用）"""
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS token_usage (
                id              SERIAL PRIMARY KEY,
                session_id      TEXT,
                model           TEXT,
                prompt_tokens   INTEGER DEFAULT 0,
                completion_tokens INTEGER DEFAULT 0,
                total_tokens    INTEGER DEFAULT 0,
                usage_type      TEXT DEFAULT 'chat',
                created_at      TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_token_usage_created ON token_usage (created_at DESC);
        """)


async def save_token_usage(session_id: str, model: str, prompt_tokens: int, completion_tokens: int, total_tokens: int, usage_type: str = "chat"):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO token_usage (session_id, model, prompt_tokens, completion_tokens, total_tokens, usage_type)
            VALUES ($1, $2, $3, $4, $5, $6)
        """, session_id, model, prompt_tokens, completion_tokens, total_tokens, usage_type)


# ============================================================
# 对话记录管理
# ============================================================

async def get_conversations_paginated(page: int = 1, per_page: int = 20, deleted: bool = False):
    offset = (page - 1) * per_page
    state_filter = (
        "deleted_at IS NOT NULL AND deletion_scope IS DISTINCT FROM 'superseded'"
        if deleted else "deleted_at IS NULL"
    )
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        total_row = await conn.fetchrow(
            f"SELECT COUNT(DISTINCT session_id) as total FROM conversations WHERE {state_filter}"
        )
        total = total_row['total'] if total_row else 0

        rows = await conn.fetch(f"""
            WITH session_info AS (
                SELECT session_id, MIN(created_at) as first_time, MAX(created_at) as last_time,
                       MAX(deleted_at) as deleted_at, COUNT(*) as message_count
                FROM conversations
                WHERE {state_filter}
                GROUP BY session_id
                ORDER BY {"deleted_at" if deleted else "last_time"} DESC
                LIMIT $1 OFFSET $2
            )
            SELECT si.*,
                   COALESCE(tu.total_all, 0) as total_tokens
            FROM session_info si
            LEFT JOIN (
                SELECT session_id, SUM(total_tokens) as total_all FROM token_usage WHERE usage_type = 'chat' GROUP BY session_id
            ) tu ON si.session_id = tu.session_id
            ORDER BY si.last_time DESC
        """, per_page, offset)

        results = []
        for r in rows:
            preview_row = await conn.fetchrow(
                f"""SELECT content FROM conversations
                    WHERE session_id = $1 AND role = 'user' AND {state_filter}
                    ORDER BY created_at LIMIT 1""",
                r['session_id']
            )
            preview = preview_row['content'][:80] if preview_row else ''
            title = (preview[:30] + '...' if len(preview) > 30 else preview) or r['session_id']
            results.append({
                'session_id': r['session_id'],
                'title': title,
                'first_time': r['first_time'].isoformat() if r['first_time'] else None,
                'last_time': r['last_time'].isoformat() if r['last_time'] else None,
                'message_count': r['message_count'],
                'preview': preview,
                'total_tokens': r['total_tokens'],
                'deleted_at': r['deleted_at'].isoformat() if r['deleted_at'] else None,
            })
        return results, total


async def delete_conversation(session_id: str):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute(
                """UPDATE conversations
                   SET deleted_at = NOW(), deletion_scope = 'conversation'
                   WHERE session_id = $1 AND deleted_at IS NULL""",
                session_id,
            )
            deleted = int(result.split()[-1]) if result else 0
            if deleted:
                await _park_session_cache_states(conn, [session_id])
            return deleted


async def batch_delete_conversations(session_ids: list):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """UPDATE conversations
                   SET deleted_at = NOW(), deletion_scope = 'conversation'
                   WHERE session_id = ANY($1) AND deleted_at IS NULL
                   RETURNING session_id""",
                session_ids,
            )
            deleted_ids = sorted({row['session_id'] for row in rows})
            await _park_session_cache_states(conn, deleted_ids)
            return len(deleted_ids)


async def restore_conversation(session_id: str):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute(
                """UPDATE conversations SET deleted_at = NULL, deletion_scope = NULL
                   WHERE session_id = $1 AND deletion_scope = 'conversation'""",
                session_id,
            )
            restored = int(result.split()[-1]) if result else 0
            if restored:
                await _restore_session_cache_states(conn, [session_id])
            return restored


async def batch_restore_conversations(session_ids: list):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """UPDATE conversations SET deleted_at = NULL, deletion_scope = NULL
                   WHERE session_id = ANY($1) AND deletion_scope = 'conversation'
                   RETURNING session_id""",
                session_ids,
            )
            restored_ids = sorted({row['session_id'] for row in rows})
            await _restore_session_cache_states(conn, restored_ids)
            return len(restored_ids)


async def permanently_delete_conversation(session_id: str):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await _permanently_delete_archived_chains(
                conn,
                session_ids=[session_id],
            )
            deleted = len(rows)
            if deleted:
                await _invalidate_deleted_cache_states(conn, [session_id])
                await conn.execute(
                    """DELETE FROM session_cache_state scs
                       WHERE scs.session_id = $1
                         AND NOT EXISTS (
                             SELECT 1 FROM conversations c
                             WHERE c.session_id = scs.session_id
                         )""",
                    session_id,
                )
            return deleted


async def batch_permanently_delete_conversations(session_ids: list):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await _permanently_delete_archived_chains(
                conn,
                session_ids=session_ids,
            )
            deleted_ids = sorted({row['session_id'] for row in rows})
            if deleted_ids:
                await _invalidate_deleted_cache_states(conn, deleted_ids)
                await conn.execute(
                    """DELETE FROM session_cache_state scs
                       WHERE scs.session_id = ANY($1)
                         AND NOT EXISTS (
                             SELECT 1 FROM conversations c
                             WHERE c.session_id = scs.session_id
                         )""",
                    deleted_ids,
                )
            return len(deleted_ids)


async def merge_sessions_to_target(source_ids: list, target_id: str) -> dict:
    if not source_ids:
        return {'merged_sessions': 0, 'merged_messages': 0, 'merged_token_records': 0}
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            merge_shape = await conn.fetchrow(
                """SELECT
                       (SELECT MIN(created_at) FROM conversations
                        WHERE session_id = ANY($1) AND deleted_at IS NULL)
                       >
                       (SELECT MAX(created_at) FROM conversations
                        WHERE session_id = $2 AND deleted_at IS NULL)
                           AS preserve_active_cache,
                       EXISTS (
                           SELECT 1 FROM conversations
                           WHERE session_id = ANY($1)
                             AND deletion_scope = 'conversation'
                       ) AS source_has_deleted_history""",
                source_ids,
                target_id,
            )
            preserve_active_cache = bool(merge_shape['preserve_active_cache'])
            source_has_deleted_history = merge_shape['source_has_deleted_history']
            msg_count = await conn.fetchval(
                "SELECT COUNT(*) FROM conversations WHERE session_id = ANY($1) AND deleted_at IS NULL",
                source_ids,
            )
            await conn.execute(
                "UPDATE conversations SET session_id = $1 WHERE session_id = ANY($2)",
                target_id,
                source_ids,
            )
            token_count = await conn.fetchval(
                "SELECT COUNT(*) FROM token_usage WHERE session_id = ANY($1)",
                source_ids,
            )
            await conn.execute(
                "UPDATE token_usage SET session_id = $1 WHERE session_id = ANY($2)",
                target_id,
                source_ids,
            )
            has_deleted_history = await conn.fetchval(
                """SELECT EXISTS (
                       SELECT 1 FROM conversations
                       WHERE session_id = $1 AND deletion_scope = 'conversation'
                   )""",
                target_id,
            )
            invalidate_deleted_cache = bool(
                has_deleted_history
                and (not preserve_active_cache or source_has_deleted_history)
            )
            await conn.execute(
                """INSERT INTO session_cache_state AS scs (
                       session_id, summary, a_start_round, deleted_cache_valid, updated_at
                   ) VALUES ($1, '', 0, CASE WHEN $2::boolean THEN FALSE ELSE NULL END, NOW())
                   ON CONFLICT (session_id) DO UPDATE
                   SET summary = CASE WHEN $3::boolean THEN scs.summary ELSE '' END,
                       a_start_round = CASE WHEN $3::boolean THEN scs.a_start_round ELSE 0 END,
                       deleted_summary = CASE
                           WHEN $3::boolean AND NOT $2::boolean THEN scs.deleted_summary
                           ELSE NULL
                       END,
                       deleted_a_start_round = CASE
                           WHEN $3::boolean AND NOT $2::boolean THEN scs.deleted_a_start_round
                           ELSE NULL
                       END,
                       deleted_cache_valid = CASE
                           WHEN $2::boolean THEN FALSE
                           WHEN $3::boolean THEN scs.deleted_cache_valid
                           ELSE NULL
                       END,
                       updated_at = NOW()""",
                target_id,
                invalidate_deleted_cache,
                preserve_active_cache,
            )
            await conn.execute(
                "DELETE FROM session_cache_state WHERE session_id = ANY($1)",
                source_ids,
            )
            return {
                'merged_sessions': len(source_ids),
                'merged_messages': msg_count or 0,
                'merged_token_records': token_count or 0,
            }


async def list_all_session_cache_states() -> list:
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT scs.session_id, scs.summary, scs.a_start_round, scs.updated_at,
                   COALESCE(c.message_count, 0) as message_count,
                   COALESCE(tu.chat_tokens, 0) as chat_tokens
            FROM session_cache_state scs
            LEFT JOIN (
                SELECT session_id, COUNT(*) as message_count
                FROM conversations WHERE deleted_at IS NULL GROUP BY session_id
            ) c ON scs.session_id = c.session_id
            LEFT JOIN (SELECT session_id, SUM(total_tokens) as chat_tokens FROM token_usage WHERE usage_type = 'chat' GROUP BY session_id) tu ON scs.session_id = tu.session_id
            WHERE scs.deleted_cache_valid IS NULL OR c.message_count IS NOT NULL
            ORDER BY scs.updated_at DESC
        """)
        results = []
        for r in rows:
            raw_summary = r['summary'] or ''
            try:
                parsed = json.loads(raw_summary)
                if isinstance(parsed, list):
                    summary_parts = parsed
                else:
                    summary_parts = [raw_summary] if raw_summary else []
            except (json.JSONDecodeError, ValueError):
                summary_parts = [raw_summary] if raw_summary else []
            results.append({
                'session_id': r['session_id'],
                'summary': '\n\n'.join(summary_parts),
                'summary_length': sum(len(p) for p in summary_parts),
                'summary_count': len(summary_parts),
                'a_start_round': r['a_start_round'],
                'updated_at': r['updated_at'].isoformat() if r['updated_at'] else None,
                'message_count': r['message_count'],
                'chat_tokens': r['chat_tokens'],
            })
        return results


async def delete_session_cache_state(session_id: str):
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM session_cache_state WHERE session_id = $1", session_id)


async def get_session_name_conflict(session_id: str):
    """区分活跃占名与只留在回收站中的对话线。"""
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT deleted_cache_valid,
                      EXISTS (
                          SELECT 1 FROM conversations
                          WHERE session_id = $1 AND deleted_at IS NULL
                      ) AS has_active_messages
               FROM session_cache_state WHERE session_id = $1""",
            session_id,
        )
    if not row:
        return None
    if row["deleted_cache_valid"] is not None and not row["has_active_messages"]:
        return "recycle_bin"
    return "exists"


async def rename_session_id(old_id: str, new_id: str) -> bool:
    """重命名对话线ID（事务内同时修改三个表）"""
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # 检查新ID是否已存在
            exists = await conn.fetchval(
                "SELECT 1 FROM session_cache_state WHERE session_id = $1", new_id
            )
            if exists:
                return False
            # session_cache_state
            await conn.execute(
                "UPDATE session_cache_state SET session_id = $1 WHERE session_id = $2",
                new_id, old_id
            )
            # conversations
            await conn.execute(
                "UPDATE conversations SET session_id = $1 WHERE session_id = $2",
                new_id, old_id
            )
            # token_usage
            await conn.execute(
                "UPDATE token_usage SET session_id = $1 WHERE session_id = $2",
                new_id, old_id
            )
            return True


def db_row_to_message(row: dict) -> dict:
    """
    把DB记录还原成API消息格式。

    普通消息: {"role": "user", "content": "你好"}
    工具调用: {"role": "assistant", "content": null, "tool_calls": [...]}
    工具结果: {"role": "tool", "content": "结果", "tool_call_id": "call_xxx"}
    思维链:   {"role": "assistant", "content": "回答", "reasoning_content": "思维链"}
    """
    import json as _json
    msg = {"role": row["role"], "content": row.get("content") or ""}

    meta_str = row.get("metadata")
    if meta_str:
        try:
            meta = _json.loads(meta_str)
            # assistant 带 tool_calls
            if "tool_calls" in meta:
                msg["tool_calls"] = meta["tool_calls"]
                if not row.get("content"):
                    msg["content"] = None
            # assistant 带 reasoning_content（deepseek thinking mode）
            if "reasoning_content" in meta:
                msg["reasoning_content"] = meta["reasoning_content"]
            # tool 消息带 tool_call_id
            if "tool_call_id" in meta:
                msg["tool_call_id"] = meta["tool_call_id"]
            # 其他可能的字段（name 等）
            if "name" in meta:
                msg["name"] = meta["name"]
        except Exception:
            pass

    return msg


async def export_all_conversations():
    """导出所有对话记录（用于备份）"""
    pool = await db_core.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT event_id, supersedes_event_id, session_id, role, content,
                   model, metadata, created_at, deleted_at, deletion_scope
            FROM conversations
            WHERE deleted_at IS NULL OR deletion_scope = 'superseded'
            ORDER BY session_id, created_at
        """)
        return [
            {
                'event_id': r['event_id'],
                'supersedes_event_id': r['supersedes_event_id'],
                'session_id': r['session_id'],
                'role': r['role'],
                'content': r['content'],
                'model': r['model'] or '',
                'metadata': r['metadata'],
                'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                'deleted_at': r['deleted_at'].isoformat() if r['deleted_at'] else None,
                'deletion_scope': r['deletion_scope'],
            }
            for r in rows
        ]


async def import_conversations(records: list):
    """
    导入对话记录（自动去重）

    records: [{ event_id?, session_id, role, content, model?, created_at? }, ...]
    有 event_id 时按稳定事件号去重；旧备份仍按 session_id + role + created_at 去重。
    返回 (导入数量, 跳过数量)
    """
    if not records:
        return 0, 0

    pool = await db_core.get_pool()
    async with pool.acquire() as conn, conn.transaction():
        imported = 0
        skipped = 0
        changed_sessions = set()
        for r in records:
            session_id = r.get('session_id')
            role = r.get('role')
            content = r.get('content')

            if not all([session_id, role, content]):
                continue

            model = r.get('model', '')
            metadata = r.get('metadata')
            event_id = r.get('event_id')
            if event_id is not None:
                event_id = db_core.normalize_event_id(event_id)
            else:
                event_id = db_core.new_event_id()
            supersedes_event_id = r.get('supersedes_event_id')
            if supersedes_event_id is not None:
                supersedes_event_id = db_core.normalize_event_id(
                    supersedes_event_id,
                    "supersedes_event_id",
                )
            created_at = r.get('created_at')
            deleted_at = r.get('deleted_at')
            deletion_scope = r.get('deletion_scope')
            if deletion_scope not in (None, 'superseded'):
                deleted_at = None
                deletion_scope = None
            tsv_text = (
                db_search.jieba_tokenize_for_tsv(content)
                if shared.CONVERSATION_RECALL_ENABLED
                else None
            )

            # 解析时间
            if created_at and isinstance(created_at, str):
                try:
                    created_at = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
                except:
                    created_at = None
            if deleted_at and isinstance(deleted_at, str):
                try:
                    deleted_at = datetime.fromisoformat(deleted_at.replace('Z', '+00:00'))
                except (TypeError, ValueError):
                    deleted_at = None
            if deletion_scope == 'superseded' and deleted_at is None:
                deleted_at = datetime.now(dt_timezone.utc)

            supplied_event_id = r.get('event_id') is not None

            # 旧备份没有 event_id，只能继续按原时间去重。
            if created_at and not supplied_event_id:
                existing = await conn.fetchrow("""
                    SELECT id, deleted_at FROM conversations
                    WHERE session_id = $1 AND role = $2 AND created_at = $3
                      AND deletion_scope IS DISTINCT FROM 'superseded'
                    LIMIT 1
                """, session_id, role, created_at)

                if existing:
                    if existing['deleted_at']:
                        await conn.execute(
                            """UPDATE conversations
                               SET deleted_at = NULL, deletion_scope = NULL
                               WHERE id = $1""",
                            existing['id'],
                        )
                        imported += 1
                        changed_sessions.add(session_id)
                    else:
                        skipped += 1
                    continue

            inserted_id = await conn.fetchval("""
                INSERT INTO conversations (
                    event_id, supersedes_event_id, session_id, role, content, model,
                    metadata, created_at, deleted_at, deletion_scope, content_tsv
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, COALESCE($8, NOW()), $9, $10,
                    array_to_tsvector(string_to_array($11, ' '))
                )
                ON CONFLICT (event_id) DO NOTHING
                RETURNING id
            """, event_id, supersedes_event_id, session_id, role, content, model,
                metadata, created_at, deleted_at, deletion_scope, tsv_text)

            if inserted_id is None:
                existing = await conn.fetchrow(
                    """SELECT session_id, role, content, model, metadata
                       FROM conversations WHERE event_id = $1""",
                    event_id,
                )
                if not existing or any((
                    existing['session_id'] != session_id,
                    existing['role'] != role,
                    existing['content'] != content,
                    (existing['model'] or '') != (model or ''),
                    existing['metadata'] != metadata,
                )):
                    raise ValueError(f"event_id {event_id!r} 在备份中对应不同消息")
                skipped += 1
                continue

            imported += 1
            changed_sessions.add(session_id)

        await _invalidate_deleted_cache_states(
            conn,
            sorted(changed_sessions),
            clear_active=True,
        )

        if skipped:
            print(f"📥 导入对话: {imported} 条新增, {skipped} 条已存在跳过")
        else:
            print(f"📥 导入对话: {imported} 条新增")

        if (
            imported
            and shared.CONVERSATION_RECALL_ENABLED
            and shared.EMBEDDING_API_KEY
        ):
            db_search.kick_embedding_backfill()
        return imported, skipped

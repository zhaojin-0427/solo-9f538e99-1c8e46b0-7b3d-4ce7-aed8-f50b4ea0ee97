"""业务服务层：录入、改稿、遮盖发布、轮次管理、观众续取。

并发模型
========
SQLite 单连接 + 每场一把 ``asyncio.Lock``：同一场次的录入/改稿串行化，
不同场次互不阻塞；每个写操作独立提交。

位置模型
========
一轮内所有 entry 的 ``text`` 按录入顺序拼成整轮原文 ``full``：

    entry_k -> full[entry.start_pos : entry.start_pos + len(entry.text)]

已发布部分覆盖 ``full[:covered_pos]``；候播区为 ``full[covered_pos:]``。
遮盖字符 ``█`` 与原文字符等长，发布块拼回来与 ``full`` 位置严格对应，
因此可以直接做"已发文字是否被改动"的逐字核对。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

import aiosqlite

from . import anonymizer
from .db import fetch_all, fetch_one

_session_locks: dict[int, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()


async def session_lock(session_id: int) -> asyncio.Lock:
    async with _locks_guard:
        lock = _session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            _session_locks[session_id] = lock
        return lock


class ServiceError(Exception):
    """业务错误，由路由层翻译成 HTTP 状态码。"""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


# ---------------- 场次 / 姓名表 ----------------


async def create_session(
    conn: aiosqlite.Connection, title: str, raw_names: list[str]
) -> dict[str, Any]:
    names = anonymizer.normalize_names(raw_names)
    if not names:
        raise ServiceError(422, "姓名表至少要有一个非空姓名")
    cur = await conn.execute("INSERT INTO sessions(title) VALUES (?)", (title,))
    session_id = cur.lastrowid
    await conn.executemany(
        "INSERT INTO names(session_id, name, position) VALUES (?, ?, ?)",
        [(session_id, name, i) for i, name in enumerate(names)],
    )
    await conn.commit()
    return await get_session(conn, session_id)  # type: ignore[return-value]


async def get_session(
    conn: aiosqlite.Connection, session_id: int
) -> Optional[dict[str, Any]]:
    row = await fetch_one(conn, "SELECT * FROM sessions WHERE id = ?", (session_id,))
    if row is None:
        return None
    names = [
        r["name"]
        for r in await fetch_all(
            conn,
            "SELECT name FROM names WHERE session_id = ? ORDER BY position",
            (session_id,),
        )
    ]
    return {"id": row["id"], "title": row["title"], "names": names,
            "created_at": row["created_at"]}


async def get_names(conn: aiosqlite.Connection, session_id: int) -> list[str]:
    rows = await fetch_all(
        conn,
        "SELECT name FROM names WHERE session_id = ? ORDER BY position",
        (session_id,),
    )
    return [r["name"] for r in rows]


# ---------------- 轮次 ----------------


async def _get_open_turn(
    conn: aiosqlite.Connection, session_id: int
) -> Optional[aiosqlite.Row]:
    return await fetch_one(
        conn,
        "SELECT * FROM turns WHERE session_id = ? AND status = 'open' "
        "ORDER BY turn_no DESC LIMIT 1",
        (session_id,),
    )


async def _get_turn(
    conn: aiosqlite.Connection, turn_id: int
) -> Optional[aiosqlite.Row]:
    return await fetch_one(conn, "SELECT * FROM turns WHERE id = ?", (turn_id,))


async def create_turn(
    conn: aiosqlite.Connection, session_id: int, speaker: Optional[str]
) -> dict[str, Any]:
    if await get_session(conn, session_id) is None:
        raise ServiceError(404, "场次不存在")
    if await _get_open_turn(conn, session_id) is not None:
        raise ServiceError(409, "当前轮次尚未结束，请先结束本轮再开新轮（换人后重新匹配）")
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(turn_no), 0) AS m FROM turns WHERE session_id = ?",
        (session_id,),
    )
    turn_no = (row["m"] if row else 0) + 1
    cur = await conn.execute(
        "INSERT INTO turns(session_id, turn_no, speaker) VALUES (?, ?, ?)",
        (session_id, turn_no, speaker),
    )
    await conn.commit()
    turn = await _get_turn(conn, cur.lastrowid)
    return _turn_dict(turn)  # type: ignore[arg-type]


def _turn_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {"id": row["id"], "turn_no": row["turn_no"], "speaker": row["speaker"],
            "status": row["status"]}


async def _ensure_open_turn(
    conn: aiosqlite.Connection, session_id: int
) -> aiosqlite.Row:
    """录入时若没有开放轮次，自动开一轮，省去额外调用。"""
    turn = await _get_open_turn(conn, session_id)
    if turn is not None:
        return turn
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(turn_no), 0) AS m FROM turns WHERE session_id = ?",
        (session_id,),
    )
    turn_no = (row["m"] if row else 0) + 1
    cur = await conn.execute(
        "INSERT INTO turns(session_id, turn_no, speaker) VALUES (?, ?, NULL)",
        (session_id, turn_no),
    )
    await conn.commit()
    return await _get_turn(conn, cur.lastrowid)  # type: ignore[return-value]


# ---------------- 轮内状态拼装 ----------------


async def _entries_of_turn(
    conn: aiosqlite.Connection, turn_id: int
) -> list[aiosqlite.Row]:
    return await fetch_all(
        conn,
        "SELECT * FROM entries WHERE turn_id = ? ORDER BY entry_no",
        (turn_id,),
    )


async def _covered_pos(conn: aiosqlite.Connection, turn_id: int) -> int:
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(covered_pos), 0) AS p FROM chunks WHERE turn_id = ?",
        (turn_id,),
    )
    return row["p"] if row else 0


async def _last_seq(conn: aiosqlite.Connection, session_id: int) -> int:
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(seq), 0) AS s FROM chunks WHERE session_id = ?",
        (session_id,),
    )
    return row["s"] if row else 0


async def _entry_dicts(
    conn: aiosqlite.Connection, turn_id: int
) -> tuple[list[dict[str, Any]], str, int, bool]:
    rows = await _entries_of_turn(conn, turn_id)
    covered = await _covered_pos(conn, turn_id)
    turn = await _get_turn(conn, turn_id)
    closed = turn["status"] == "closed"  # type: ignore[index]
    full = "".join(r["text"] for r in rows)
    out: list[dict[str, Any]] = []
    cursor = 0
    for r in rows:
        state = "final" if closed else (
            "released" if cursor + len(r["text"]) <= covered
            else "partial" if cursor < covered
            else "draft"
        )
        out.append({
            "id": r["id"], "turn_id": r["turn_id"], "entry_no": r["entry_no"],
            "text": r["text"], "state": state, "updated_at": r["updated_at"],
            "_start_pos": cursor,
        })
        cursor += len(r["text"])
    return out, full, covered, closed


# ---------------- 发布 ----------------


async def _chunks_since(
    conn: aiosqlite.Connection, turn_id: int, after_covered: int
) -> list[dict[str, Any]]:
    rows = await fetch_all(
        conn,
        "SELECT * FROM chunks WHERE turn_id = ? AND covered_pos > ? ORDER BY seq",
        (turn_id, after_covered),
    )
    return [_chunk_dict(r) for r in rows]


def _chunk_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {"seq": row["seq"], "turn_id": row["turn_id"], "text": row["text"],
            "final": bool(row["final"]), "created_at": row["created_at"]}


async def _publish_up_to(
    conn: aiosqlite.Connection,
    session_id: int,
    turn_id: int,
    full: str,
    names: list[str],
    target_pos: int,
    final: bool = False,
) -> list[dict[str, Any]]:
    """把整轮原文 ``full`` 中 ``(已覆盖, target_pos]`` 段发布为新字幕块。"""
    covered = await _covered_pos(conn, turn_id)
    if target_pos <= covered:
        return []
    segment = anonymizer.render_segment(full, covered, target_pos, names)
    if segment == "":
        # 纯位置推进（理论上不会发生，防御性处理）
        target_pos = covered
        return []
    next_seq = await _last_seq(conn, session_id) + 1
    await conn.execute(
        "INSERT INTO chunks(seq, session_id, turn_id, text, covered_pos, final) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (next_seq, session_id, turn_id, segment, target_pos, 1 if final else 0),
    )
    return await _chunks_since(conn, turn_id, covered)


async def _flush_decidable(
    conn: aiosqlite.Connection,
    session_id: int,
    turn_id: int,
    full: str,
    names: list[str],
) -> list[dict[str, Any]]:
    """录入/改稿后：把当前能判定的字发出去，末尾姓名前缀继续扣留。"""
    covered = await _covered_pos(conn, turn_id)
    safe_pos, _tent = anonymizer.compute_safe_boundary(full, names)
    if safe_pos > covered:
        return await _publish_up_to(conn, session_id, turn_id, full, names, safe_pos)
    return []


async def _summary(
    conn: aiosqlite.Connection,
    turn_id: int,
    full: str,
    covered: int,
    new_chunks: list[dict[str, Any]],
) -> dict[str, Any]:
    rows = await fetch_all(
        conn,
        "SELECT text FROM chunks WHERE turn_id = ? ORDER BY seq",
        (turn_id,),
    )
    released_text = "".join(r["text"] for r in rows)
    return {
        "released_text": released_text,
        "covered_pos": covered,
        "pending_text": full[covered:],
        "new_chunks": new_chunks,
    }


# ---------------- 录入 ----------------


async def add_entry(
    conn: aiosqlite.Connection,
    session_id: int,
    text: str,
    hold: bool,
) -> dict[str, Any]:
    if await get_session(conn, session_id) is None:
        raise ServiceError(404, "场次不存在")
    names = await get_names(conn, session_id)
    turn = await _ensure_open_turn(conn, session_id)
    turn_id = turn["id"]

    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(entry_no), 0) AS m FROM entries WHERE turn_id = ?",
        (turn_id,),
    )
    entry_no = (row["m"] if row else 0) + 1
    cur = await conn.execute(
        "INSERT INTO entries(turn_id, session_id, entry_no, text) VALUES (?, ?, ?, ?)",
        (turn_id, session_id, entry_no, text),
    )
    entry_id = cur.lastrowid
    await conn.commit()

    entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
    new_chunks: list[dict[str, Any]] = []
    if not hold:
        new_chunks = await _flush_decidable(conn, session_id, turn_id, full, names)
        await conn.commit()
    entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
    entry = next(e for e in entries if e["id"] == entry_id)
    turn_row = await _get_turn(conn, turn_id)
    return {
        "entry": {k: v for k, v in entry.items() if not k.startswith("_")},
        "turn": _turn_dict(turn_row),  # type: ignore[arg-type]
        "published": await _summary(conn, turn_id, full, covered, new_chunks),
    }


# ---------------- 改稿 ----------------


async def edit_entry(
    conn: aiosqlite.Connection,
    entry_id: int,
    new_text: str,
    hold: bool,
) -> dict[str, Any]:
    entry = await fetch_one(conn, "SELECT * FROM entries WHERE id = ?", (entry_id,))
    if entry is None:
        raise ServiceError(404, "字幕条目不存在")
    turn_id = entry["turn_id"]
    session_id = entry["session_id"]
    turn = await _get_turn(conn, turn_id)
    if turn is None:  # pragma: no cover - 外键保证
        raise ServiceError(404, "轮次不存在")
    if turn["status"] == "closed":
        return await _reject(
            conn, entry_id, entry["text"], new_text,
            "本轮发言已结束，字幕已全部发布，不能再改稿",
        )

    names = await get_names(conn, session_id)
    entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
    target = next((e for e in entries if e["id"] == entry_id), None)
    if target is None:  # pragma: no cover
        raise ServiceError(404, "字幕条目不存在")

    # 规则一：已有部分发布的条目不能改（改动必然触及已发文字）。
    if target["_start_pos"] < covered:
        return await _reject(
            conn, entry_id, entry["text"], new_text,
            "该条目已有文字发布给观众，改稿会改变已发部分，已退回并保留原稿",
        )

    # 用候播稿替换该条目，重建整轮原文（已发布前缀位置不变）。
    rebuilt = (
        full[: target["_start_pos"]]
        + new_text
        + full[target["_start_pos"] + len(target["text"]):]
    )

    # 规则二核对：已发前缀（full[:covered]）的遮盖结果必须逐字不变。
    # 能走到这里的条目起点 >= covered，所以原文前缀未动；本核对作为
    # 安全网，保证任何情况下观众已经看到的文字都不会被改稿改变。
    old_published_masked = anonymizer.render_segment(full, 0, covered, names)
    new_published_masked = anonymizer.render_segment(rebuilt, 0, covered, names)
    if old_published_masked != new_published_masked:
        return await _reject(
            conn, entry_id, entry["text"], new_text,
            "改稿会改变已发部分的文字或遮盖结果，已退回并保留原稿",
        )

    # 规则三核对：尚待确认的姓名开头不能反向吞进已发文字。
    _safe, tent_start = anonymizer.compute_safe_boundary(rebuilt, names)
    if tent_start < covered:
        return await _reject(
            conn, entry_id, entry["text"], new_text,
            "改稿会让已发文字落入尚待确认的姓名开头，已退回并保留原稿",
        )

    # 接受改稿。
    await conn.execute(
        "UPDATE entries SET text = ?, updated_at = datetime('now') WHERE id = ?",
        (new_text, entry_id),
    )
    audit_cur = await conn.execute(
        "INSERT INTO edit_attempts(entry_id, old_text, proposed_text, accepted, reason) "
        "VALUES (?, ?, ?, 1, NULL)",
        (entry_id, entry["text"], new_text),
    )
    audit_id = audit_cur.lastrowid
    await conn.commit()

    entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
    new_chunks: list[dict[str, Any]] = []
    if not hold:
        new_chunks = await _flush_decidable(conn, session_id, turn_id, full, names)
        await conn.commit()
    entries, full, covered, _closed = await _entry_dicts(conn, turn_id)
    updated = next(e for e in entries if e["id"] == entry_id)
    turn_row = await _get_turn(conn, turn_id)
    return {
        "accepted": True,
        "reason": None,
        "original_text": entry["text"],
        "entry": {k: v for k, v in updated.items() if not k.startswith("_")},
        "turn": _turn_dict(turn_row),  # type: ignore[arg-type]
        "published": await _summary(conn, turn_id, full, covered, new_chunks),
        "audit_id": audit_id,
    }


async def _reject(
    conn: aiosqlite.Connection,
    entry_id: int,
    old_text: str,
    proposed_text: str,
    reason: str,
) -> dict[str, Any]:
    """退回改稿：原稿不动，尝试过程留痕。"""
    audit_cur = await conn.execute(
        "INSERT INTO edit_attempts(entry_id, old_text, proposed_text, accepted, reason) "
        "VALUES (?, ?, ?, 0, ?)",
        (entry_id, old_text, proposed_text, reason),
    )
    await conn.commit()
    return {
        "accepted": False,
        "reason": reason,
        "original_text": old_text,
        "entry": None,
        "turn": None,
        "published": None,
        "audit_id": audit_cur.lastrowid,
    }


# ---------------- 手动补发 / 结束本轮 ----------------


async def release_pending(
    conn: aiosqlite.Connection, turn_id: int
) -> dict[str, Any]:
    turn = await _get_turn(conn, turn_id)
    if turn is None:
        raise ServiceError(404, "轮次不存在")
    if turn["status"] == "closed":
        raise ServiceError(409, "本轮已结束")
    session_id = turn["session_id"]
    names = await get_names(conn, session_id)
    _entries, full, covered, _c = await _entry_dicts(conn, turn_id)
    new_chunks = await _flush_decidable(conn, session_id, turn_id, full, names)
    await conn.commit()
    _entries, full, covered, _c = await _entry_dicts(conn, turn_id)
    return {
        "turn": _turn_dict(turn),
        "published": await _summary(conn, turn_id, full, covered, new_chunks),
    }


async def end_turn(conn: aiosqlite.Connection, turn_id: int) -> dict[str, Any]:
    turn = await _get_turn(conn, turn_id)
    if turn is None:
        raise ServiceError(404, "轮次不存在")
    if turn["status"] == "closed":
        raise ServiceError(409, "本轮已经结束")
    session_id = turn["session_id"]
    names = await get_names(conn, session_id)
    _entries, full, covered, _c = await _entry_dicts(conn, turn_id)

    # 发言结束：发完余下字幕。完整姓名遮盖；残缺前缀原样发。
    new_chunks: list[dict[str, Any]] = []
    if len(full) > covered:
        new_chunks = await _publish_up_to(
            conn, session_id, turn_id, full, names, len(full), final=True
        )
    else:
        # 没有剩余文字：不产生空字幕块，只把本轮已有最后一块标记为 final。
        await conn.execute(
            "UPDATE chunks SET final = 1 WHERE turn_id = ? "
            "AND seq = (SELECT MAX(seq) FROM chunks WHERE turn_id = ?)",
            (turn_id, turn_id),
        )
        new_chunks = await _chunks_since(conn, turn_id, covered)
    await conn.execute(
        "UPDATE turns SET status = 'closed', closed_at = datetime('now') WHERE id = ?",
        (turn_id,),
    )
    await conn.commit()

    turn_row = await _get_turn(conn, turn_id)
    _entries, full, covered, _c = await _entry_dicts(conn, turn_id)
    return {
        "turn": _turn_dict(turn_row),  # type: ignore[arg-type]
        "published": await _summary(conn, turn_id, full, covered, new_chunks),
    }


# ---------------- 查询 ----------------


async def list_entries(
    conn: aiosqlite.Connection, turn_id: int
) -> list[dict[str, Any]]:
    if await _get_turn(conn, turn_id) is None:
        raise ServiceError(404, "轮次不存在")
    entries, _full, _covered, _closed = await _entry_dicts(conn, turn_id)
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in entries]


async def list_chunks(
    conn: aiosqlite.Connection, session_id: int, after_seq: int
) -> list[dict[str, Any]]:
    if await get_session(conn, session_id) is None:
        raise ServiceError(404, "场次不存在")
    rows = await fetch_all(
        conn,
        "SELECT * FROM chunks WHERE session_id = ? AND seq > ? ORDER BY seq",
        (session_id, after_seq),
    )
    return [_chunk_dict(r) for r in rows]


async def session_state(conn: aiosqlite.Connection, session_id: int) -> dict[str, Any]:
    session = await get_session(conn, session_id)
    if session is None:
        raise ServiceError(404, "场次不存在")
    turn_row = await _get_open_turn(conn, session_id)
    return {
        "session": session,
        "open_turn": _turn_dict(turn_row) if turn_row else None,
        "last_seq": await _last_seq(conn, session_id),
    }


# ---------------- 叫号队列 ----------------
#
# 状态机：waiting --预叫--> called --确认开轮--> served（出队，不可回退）。
# 轮换依据 = 最近一次 status='served' 的号的立场，直接由队列表推导，
# 只有确认开轮成功才改变；预叫、确认失败都不动它。

STANCE_FOR = "赞成"
STANCE_AGAINST = "反对"


def _ticket_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "ticket_no": row["ticket_no"],
        "resident": row["resident"],
        "stance": row["stance"],
        "status": row["status"],
        "created_at": row["created_at"],
        "called_at": row["called_at"],
        "turn_id": row["served_turn_id"],
    }


async def _get_ticket(
    conn: aiosqlite.Connection, session_id: int, ticket_no: int
) -> Optional[aiosqlite.Row]:
    return await fetch_one(
        conn,
        "SELECT * FROM queue_tickets WHERE session_id = ? AND ticket_no = ?",
        (session_id, ticket_no),
    )


async def _unserved_tickets(
    conn: aiosqlite.Connection, session_id: int
) -> list[aiosqlite.Row]:
    """尚未凭号开轮的号（候场中 + 已预叫），按报名先后。"""
    return await fetch_all(
        conn,
        "SELECT * FROM queue_tickets WHERE session_id = ? AND status != 'served' "
        "ORDER BY ticket_no",
        (session_id,),
    )


async def _last_served_stance(
    conn: aiosqlite.Connection, session_id: int
) -> Optional[str]:
    row = await fetch_one(
        conn,
        "SELECT stance FROM queue_tickets WHERE session_id = ? AND status = 'served' "
        "ORDER BY ticket_no DESC LIMIT 1",
        (session_id,),
    )
    return row["stance"] if row else None


def _pick_next(
    unserved: list[aiosqlite.Row], last_served_stance: Optional[str]
) -> Optional[aiosqlite.Row]:
    """按轮换规则选出当前应叫的号（``unserved`` 已按报名先后排序）。

    - 双方都有人等：叫上次凭号开轮的另一方中最早报名者；
    - 只有一方有人，或还没凭号开过轮：叫最早报名者。
    """
    if not unserved:
        return None
    stances = {r["stance"] for r in unserved}
    if last_served_stance is not None and len(stances) == 2:
        other = STANCE_AGAINST if last_served_stance == STANCE_FOR else STANCE_FOR
        return next(r for r in unserved if r["stance"] == other)
    return unserved[0]


async def register_ticket(
    conn: aiosqlite.Connection, session_id: int, resident: str, stance: str
) -> dict[str, Any]:
    if await get_session(conn, session_id) is None:
        raise ServiceError(404, "场次不存在")
    resident = resident.strip()
    if not resident:
        raise ServiceError(422, "居民称呼不能为空")
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(ticket_no), 0) AS m FROM queue_tickets "
        "WHERE session_id = ?",
        (session_id,),
    )
    ticket_no = (row["m"] if row else 0) + 1
    await conn.execute(
        "INSERT INTO queue_tickets(session_id, ticket_no, resident, stance) "
        "VALUES (?, ?, ?, ?)",
        (session_id, ticket_no, resident, stance),
    )
    await conn.commit()
    ticket = await _get_ticket(conn, session_id, ticket_no)
    return _ticket_dict(ticket)  # type: ignore[arg-type]


async def queue_state(conn: aiosqlite.Connection, session_id: int) -> dict[str, Any]:
    if await get_session(conn, session_id) is None:
        raise ServiceError(404, "场次不存在")
    unserved = await _unserved_tickets(conn, session_id)
    waiting = [r for r in unserved if r["status"] == "waiting"]
    called = next((r for r in unserved if r["status"] == "called"), None)
    last = await _last_served_stance(conn, session_id)
    pick = _pick_next(unserved, last)
    return {
        "waiting": [_ticket_dict(r) for r in waiting],
        "called": _ticket_dict(called) if called else None,
        "last_served_stance": last,
        "next_candidate": _ticket_dict(pick) if pick else None,
    }


async def call_next(
    conn: aiosqlite.Connection, session_id: int, recall: bool
) -> dict[str, Any]:
    """预叫下一位。只改候场号状态，不影响当前开放轮录字幕。"""
    if await get_session(conn, session_id) is None:
        raise ServiceError(404, "场次不存在")
    called = await fetch_one(
        conn,
        "SELECT * FROM queue_tickets WHERE session_id = ? AND status = 'called' "
        "ORDER BY ticket_no LIMIT 1",
        (session_id,),
    )
    if called is not None and not recall:
        raise ServiceError(
            409,
            f"已有预叫 {called['ticket_no']} 号未确认；请先确认，"
            "或以 recall=true 作废原预叫重新叫号",
        )
    unserved = await _unserved_tickets(conn, session_id)
    last = await _last_served_stance(conn, session_id)
    pick = _pick_next(unserved, last)
    if pick is None:
        raise ServiceError(409, "当前无人候场")
    recalled_no: Optional[int] = None
    if called is not None and called["ticket_no"] != pick["ticket_no"]:
        # 重叫且优先人选已变：原预叫作废重回候场
        await conn.execute(
            "UPDATE queue_tickets SET status = 'waiting', called_at = NULL "
            "WHERE id = ?",
            (called["id"],),
        )
        recalled_no = called["ticket_no"]
    if called is None or called["ticket_no"] != pick["ticket_no"]:
        await conn.execute(
            "UPDATE queue_tickets SET status = 'called', "
            "called_at = datetime('now') WHERE id = ?",
            (pick["id"],),
        )
    await conn.commit()
    ticket = await _get_ticket(conn, session_id, pick["ticket_no"])
    return {"ticket": _ticket_dict(ticket), "recalled_ticket_no": recalled_no}  # type: ignore[arg-type]


async def confirm_ticket(
    conn: aiosqlite.Connection,
    session_id: int,
    ticket_no: int,
    honor_stale: bool,
) -> dict[str, Any]:
    """收轮后凭预叫结果确认：为该号开新字幕轮。

    幂等：开轮成功后该号即出队，之后（含收轮、进程重启后）再确认只回原轮号。
    任何失败都不出队、不改轮换依据；开轮与出队在同一事务里完成。
    """
    if await get_session(conn, session_id) is None:
        raise ServiceError(404, "场次不存在")
    ticket = await _get_ticket(conn, session_id, ticket_no)
    if ticket is None:
        raise ServiceError(404, "候场号不存在")
    if ticket["status"] == "served":
        turn = await _get_turn(conn, ticket["served_turn_id"])
        return {
            "turn": _turn_dict(turn),  # type: ignore[arg-type]
            "ticket": _ticket_dict(ticket),
            "reused": True,
        }
    if ticket["status"] != "called":
        raise ServiceError(409, "该号尚未被预叫，请先叫号")
    if await _get_open_turn(conn, session_id) is not None:
        raise ServiceError(
            409,
            "当前字幕轮尚未结束：请先收轮，再凭预叫结果确认开轮"
            "（本次确认无效，队列与轮换依据保持不变）",
        )
    # 优先人选核对：预叫后若原本空着的一方有人报名，当前应叫者可能已变
    unserved = await _unserved_tickets(conn, session_id)
    last = await _last_served_stance(conn, session_id)
    pick = _pick_next(unserved, last)
    if pick is not None and pick["ticket_no"] != ticket_no and not honor_stale:
        raise ServiceError(
            409,
            f"优先人选已变为 {pick['ticket_no']} 号（{pick['resident']}）："
            "请重新叫号；若需兑现原叫号，请以 honor_stale=true 再次确认",
        )
    row = await fetch_one(
        conn,
        "SELECT COALESCE(MAX(turn_no), 0) AS m FROM turns WHERE session_id = ?",
        (session_id,),
    )
    turn_no = (row["m"] if row else 0) + 1
    cur = await conn.execute(
        "INSERT INTO turns(session_id, turn_no, speaker) VALUES (?, ?, ?)",
        (session_id, turn_no, ticket["resident"]),
    )
    turn_id = cur.lastrowid
    await conn.execute(
        "UPDATE queue_tickets SET status = 'served', served_turn_id = ? WHERE id = ?",
        (turn_id, ticket["id"]),
    )
    await conn.commit()
    turn = await _get_turn(conn, turn_id)
    ticket = await _get_ticket(conn, session_id, ticket_no)
    return {
        "turn": _turn_dict(turn),  # type: ignore[arg-type]
        "ticket": _ticket_dict(ticket),  # type: ignore[arg-type]
        "reused": False,
    }

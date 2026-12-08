"""叫号（候场排队）端到端测试：报名、预叫、轮换、确认开轮、幂等。"""

import asyncio
import concurrent.futures
import os
import tempfile

import pytest

_tmp = tempfile.mkdtemp(prefix="subtitle-queue-test-")
os.environ["SUBTITLE_DB_PATH"] = os.path.join(_tmp, "test.db")
os.environ["LONG_POLL_SECONDS"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def session(client):
    r = client.post("/sessions", json={
        "title": "叫号测试场",
        "names": ["张伟", "李娜"],
    })
    assert r.status_code == 200
    return r.json()["id"]


def _register(client, sid, resident, stance):
    return client.post(
        f"/sessions/{sid}/queue", json={"resident": resident, "stance": stance}
    )


def _call(client, sid, recall=None):
    body = {} if recall is None else {"recall": recall}
    return client.post(f"/sessions/{sid}/queue/call", json=body)


def _confirm(client, sid, no, honor=None):
    body = {} if honor is None else {"honor_stale": honor}
    return client.post(f"/sessions/{sid}/queue/{no}/confirm", json=body)


def _queue(client, sid):
    return client.get(f"/sessions/{sid}/queue").json()


def _open_and_close(client, sid, no):
    """确认开轮后立刻收轮，返回轮 id（用于铺垫轮换依据）。"""
    r = _confirm(client, sid, no)
    assert r.status_code == 200
    turn_id = r.json()["turn"]["id"]
    assert client.post(f"/turns/{turn_id}/end").status_code == 200
    return turn_id


# ---------------- 报名 ----------------


def test_register_and_validation(client, session):
    sid = session
    r = _register(client, sid, "居民甲", "赞成")
    assert r.status_code == 200
    t = r.json()
    assert t["ticket_no"] == 1
    assert t["status"] == "waiting"
    assert t["stance"] == "赞成"
    assert t["turn_id"] is None

    r = _register(client, sid, "居民乙", "反对")
    assert r.json()["ticket_no"] == 2

    # 非法立场 / 空白称呼 / 场次不存在
    assert _register(client, sid, "居民丙", "中立").status_code == 422
    assert _register(client, sid, "   ", "赞成").status_code == 422
    assert _register(client, 999999, "居民丙", "赞成").status_code == 404


# ---------------- 叫号规则 ----------------


def test_call_empty_queue_409(client, session):
    assert _call(client, session).status_code == 409
    assert client.get("/sessions/999999/queue").status_code == 404


def test_same_side_fifo(client, session):
    """同一方按报名先后叫号。"""
    sid = session
    _register(client, sid, "甲", "赞成")   # 1
    _register(client, sid, "乙", "赞成")   # 2
    assert _call(client, sid).json()["ticket"]["ticket_no"] == 1
    _open_and_close(client, sid, 1)
    assert _call(client, sid).json()["ticket"]["ticket_no"] == 2


def test_rotation_between_stances(client, session):
    """双方都有人：叫上次凭号开轮的另一方；从未开轮则叫最早报名者。"""
    sid = session
    _register(client, sid, "赞成一", "赞成")   # 1
    _register(client, sid, "反对一", "反对")   # 2
    _register(client, sid, "赞成二", "赞成")   # 3

    # 双方都有人、还没凭号开过轮 → 最早报名者（1 号）
    r = _call(client, sid)
    assert r.status_code == 200
    assert r.json()["ticket"]["ticket_no"] == 1
    _open_and_close(client, sid, 1)

    # 上次凭号开轮的是赞成方 → 叫反对方最早的 2 号
    assert _call(client, sid).json()["ticket"]["ticket_no"] == 2
    _open_and_close(client, sid, 2)

    # 只剩赞成方 3 号：一方有人即叫其最早者
    assert _call(client, sid).json()["ticket"]["ticket_no"] == 3
    q = _queue(client, sid)
    assert q["last_served_stance"] == "反对"
    assert q["next_candidate"]["ticket_no"] == 3


def test_repeat_call_409_and_recall(client, session):
    sid = session
    _register(client, sid, "甲", "赞成")   # 1
    _register(client, sid, "乙", "赞成")   # 2
    assert _call(client, sid).json()["ticket"]["ticket_no"] == 1

    # 已有预叫未确认：不重叫直接再叫 → 409
    assert _call(client, sid).status_code == 409

    # recall=true 且优先人选未变：保持原预叫，无人被作废
    r = _call(client, sid, recall=True)
    assert r.status_code == 200
    assert r.json()["ticket"]["ticket_no"] == 1
    assert r.json()["recalled_ticket_no"] is None


# ---------------- 预叫后优先人选变化 ----------------


def _seed_stale_scene(client, sid):
    """铺垫：赞成方凭号开过轮 → 只有赞成方有人时预叫 → 反对方突然来报名。"""
    _register(client, sid, "赞一", "赞成")       # 1
    _call(client, sid)
    _open_and_close(client, sid, 1)              # 上次凭号开轮 = 赞成
    _register(client, sid, "赞二", "赞成")       # 2
    assert _call(client, sid).json()["ticket"]["ticket_no"] == 2
    _register(client, sid, "反一", "反对")       # 3：原本空着的一方来人了
    q = _queue(client, sid)
    assert q["next_candidate"]["ticket_no"] == 3  # 优先人选已变


def test_stale_precall_prompts_recall(client, session):
    sid = session
    _seed_stale_scene(client, sid)

    # 严格确认 → 409 提示重叫；队列与轮换依据不变
    r = _confirm(client, sid, 2)
    assert r.status_code == 409
    assert "3" in r.json()["detail"]
    q = _queue(client, sid)
    assert q["called"]["ticket_no"] == 2
    assert q["last_served_stance"] == "赞成"

    # 主持人重叫：原预叫作废，叫到 3 号并确认开轮
    r = _call(client, sid, recall=True)
    assert r.json()["ticket"]["ticket_no"] == 3
    assert r.json()["recalled_ticket_no"] == 2
    _open_and_close(client, sid, 3)

    # 轮换依据更新为反对方，下一应叫者为重回候场的 2 号
    q = _queue(client, sid)
    assert q["last_served_stance"] == "反对"
    assert q["next_candidate"]["ticket_no"] == 2


def test_stale_precall_can_be_honored(client, session):
    sid = session
    _seed_stale_scene(client, sid)
    assert _confirm(client, sid, 2).status_code == 409

    # 兑现原叫号：honor_stale=true 直接为 2 号开轮
    r = _confirm(client, sid, 2, honor=True)
    assert r.status_code == 200
    assert r.json()["turn"]["speaker"] == "赞二"
    assert r.json()["ticket"]["status"] == "served"
    q = _queue(client, sid)
    assert q["last_served_stance"] == "赞成"
    assert [t["ticket_no"] for t in q["waiting"]] == [3]


# ---------------- 确认开轮 ----------------


def test_confirm_requires_called_ticket(client, session):
    sid = session
    _register(client, sid, "甲", "赞成")
    assert _confirm(client, sid, 1).status_code == 409   # 未预叫先确认
    assert _confirm(client, sid, 99).status_code == 404  # 号不存在
    assert _confirm(client, 999999, 1).status_code == 404


def test_open_turn_blocks_confirm_and_queue_kept(client, session):
    """开轮失败（当前轮未收）：队列与轮换依据原样保留；当前轮照常录字幕。"""
    sid = session
    _register(client, sid, "甲", "赞成")
    _call(client, sid)

    # 预叫不影响当前开放轮：速记员照常录入、照常遮盖发布
    r = client.post(f"/sessions/{sid}/entries", json={"text": "请张伟继续"})
    open_turn = r.json()["turn"]["id"]
    assert r.json()["published"]["released_text"] == "请██继续"

    # 未收轮就确认 → 409，队列与轮换依据不变
    r = _confirm(client, sid, 1)
    assert r.status_code == 409
    q = _queue(client, sid)
    assert q["called"]["ticket_no"] == 1
    assert q["last_served_stance"] is None

    # 当前轮仍可继续录字幕
    r = client.post(f"/sessions/{sid}/entries", json={"text": "补充一句"})
    assert r.json()["turn"]["id"] == open_turn

    # 收轮后确认成功：为 1 号开新轮，该号出队，轮换依据更新
    client.post(f"/turns/{open_turn}/end")
    r = _confirm(client, sid, 1)
    assert r.status_code == 200
    assert r.json()["reused"] is False
    new_turn = r.json()["turn"]["id"]
    assert new_turn != open_turn
    q = _queue(client, sid)
    assert q["called"] is None and q["waiting"] == []
    assert q["last_served_stance"] == "赞成"

    # 速记员接着往新轮录稿
    r = client.post(f"/sessions/{sid}/entries", json={"text": "下一位张伟发言"})
    assert r.json()["turn"]["id"] == new_turn
    assert r.json()["published"]["released_text"] == "下一位██发言"


def test_confirm_idempotent_and_concurrent(client, session):
    """同号并发确认至多开一轮；成功后再确认只回原轮号（收轮后亦同）。"""
    sid = session
    _register(client, sid, "甲", "反对")
    _call(client, sid)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: _confirm(client, sid, 1), range(8)))
    assert all(r.status_code == 200 for r in results)
    turn_ids = {r.json()["turn"]["id"] for r in results}
    assert len(turn_ids) == 1                                  # 至多开一轮
    assert sum(1 for r in results if not r.json()["reused"]) == 1
    turn_id = turn_ids.pop()

    # 成功后再确认只回原轮号
    r = _confirm(client, sid, 1)
    assert r.json()["reused"] is True
    assert r.json()["turn"]["id"] == turn_id

    # 收轮后再确认仍回原轮号
    client.post(f"/turns/{turn_id}/end")
    r = _confirm(client, sid, 1)
    assert r.json()["reused"] is True
    assert r.json()["turn"]["id"] == turn_id
    assert r.json()["turn"]["status"] == "closed"


def test_confirm_after_restart_returns_original_turn(client, session):
    """进程重启（换新数据库连接）后，确认已出队的号仍回原轮号。"""
    sid = session
    _register(client, sid, "甲", "赞成")
    _call(client, sid)
    turn_id = _open_and_close(client, sid, 1)

    from app import service
    from app.config import settings
    from app.db import open_db

    async def reconfirm():
        conn = await open_db(settings.db_path)   # 新连接模拟进程重启后重开库
        try:
            return await service.confirm_ticket(
                conn, sid, 1, honor_stale=False
            )
        finally:
            await conn.close()

    result = asyncio.run(reconfirm())
    assert result["reused"] is True
    assert result["turn"]["id"] == turn_id

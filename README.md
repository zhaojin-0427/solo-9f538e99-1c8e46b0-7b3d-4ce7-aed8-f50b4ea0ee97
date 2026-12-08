# 社区听证会字幕匿名发布服务

社区听证会直播场景下的字幕发布接口。速记员逐条录入字幕，系统按**会前给定的姓名表**
自动遮住全名，支持姓名被拆在同一轮的多条字幕里、流式发布能判定的字、候播稿修改，
以及观众凭最后收到的序号续取。

居民发言按**叫号候场**管理：报名时填立场（赞成/反对）领候场号，主持人在上一位
还在发言时即可预叫下一位到麦克风旁候场，收轮后凭预叫结果确认，为该号开出新的
字幕轮，速记员接着往新轮录稿。

## 一、启动

### Docker Compose（交付方式）

```bash
docker compose up --build
# 服务在 http://localhost:8000
# 交互式文档：http://localhost:8000/docs   （可直接在页面上演示全部接口）
# ReDoc：      http://localhost:8000/redoc
```

SQLite 数据文件落在命名卷 `subtitle-data` 的 `/data/subtitles.db`（WAL 模式），
容器重建不丢数据。

### 本地直接运行

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
SUBTITLE_DB_PATH=./subtitles.db .venv/bin/uvicorn app.main:app --reload
```

## 二、核心规则

| 规则 | 实现方式 |
| --- | --- |
| 按姓名表遮全名 | 姓名每个字符替换为一个 `█`，遮盖后长度不变，位置与原稿严格对应 |
| 姓名拆在同一轮几条字幕里也要遮全 | 按**整轮拼接文本**匹配，不按单条字幕匹配 |
| 换人后重新匹配 | 一轮发言结束后开新轮，匹配状态归零，轮间互不影响 |
| 先发能判定的字 | 文本末尾"恰好是某个姓名前缀"的部分先行扣留，其余普通字立即发布；完整姓名命中整体遮盖后即可发布 |
| 也可等整条能判定再发 | 录入/改稿时传 `hold=true` 只入库不发布，之后调 `/turns/{id}/release` 手动补发 |
| 发言结束发完余下 | `POST /turns/{id}/end` 冲刷全部候播文字：完整姓名遮盖，残缺前缀原样发出 |
| 改稿危害已发内容则退回 | 三重校验（见下），退回时原稿不动，尝试过程写入 `edit_attempts` 审计表 |
| 观众按序号续取 | `GET /sessions/{id}/stream?after_seq=N`，支持长轮询 |
| 报名领号 | `POST /sessions/{id}/queue` 填立场（赞成/反对），候场号场内从 1 递增 |
| 同一方按报名先后叫号 | 候场号即报名顺序，同方小号先叫 |
| 双方都有人则轮换 | 叫"上次凭号开轮的另一方"；从未凭号开轮则叫最早报名者 |
| 预叫不扰当前轮 | 预叫只改候场号状态，当前开放轮照常录入、照常发布 |
| 预叫后优先人选变了 | 确认时 409 提示重叫；也可 `honor_stale=true` 兑现原叫号，或 `recall=true` 重叫 |
| 收轮后凭预叫开新轮 | `POST /sessions/{id}/queue/{no}/confirm`：每场仍只允许一个开放轮，未收轮确认 409 |
| 失败不动队列 | 仅开轮成功才出队并更新轮换依据；任何失败都保留原队列与轮换依据 |
| 确认幂等 | 同号并发确认至多开一轮；成功后（含收轮、重启后）再确认只回原轮号 |

### 改稿三重校验

1. **条目已有部分发布（partial）→ 退回**：改动必然触及已发文字。
2. **已发前缀的遮盖结果变化 → 退回**：对重建前后的整轮原文分别渲染
   `full[:covered]`，逐字比对，不一样就退回。
3. **尚待确认的姓名开头反向吞进已发文字 → 退回**：重建后若扣留区起点
   `tent_start < covered`，说明已发文字会落入新的姓名开头，退回。

> 说明：在流式状态机下，能发出去的姓名首字后面必然跟着断档字符（否则当时就会被
> 扣留），而改稿只能动候播区、删不掉已发的断档字符，因此规则 2、3 在真实流程中
> 属于防御性兜底，高频命中的是规则 1。两条兜底分支均有测试覆盖。

## 三、/docs 演示脚本（按顺序调用）

1. `POST /sessions`，body：
   ```json
   {"title": "社区听证会-2026-12-07", "names": ["张伟", "李娜", "王建国"]}
   ```
   记下返回的 `id`（下面记作 `{sid}`）。
2. 录入第一条（姓名被拆开）：`POST /sessions/{sid}/entries`
   ```json
   {"text": "下面请张"}
   ```
   → 返回 `released_text="下面请"`、`pending_text="张"`，末尾"张"作为姓名前缀扣留。
3. 录入第二条补齐姓名：
   ```json
   {"text": "伟发言"}
   ```
   → `released_text="下面请██发言"`，全名整体遮盖，之前扣留的"张"在遮盖块中发出。
4. 暂存一条不发布：`POST /sessions/{sid}/entries`
   ```json
   {"text": "王建国你好", "hold": true}
   ```
   → `new_chunks=[]`、`state="draft"`；再调 `POST /turns/{turnId}/release` 手动补发，
   得到 `███你好`。
5. 改稿：先录一条 partial 的 `"大家好我是张"`，再 `PATCH /entries/{id}`
   改成 `"大家好我是李"` → `accepted=false`，`reason` 说明退回原因，`original_text`
   保留原稿。
6. 结束本轮：`POST /turns/{turnId}/end` → 候播清零，最后一块 `final=true`，
   残缺前缀原样发出（单字"张"不是全名，不遮盖）。
7. 观众续取：`GET /sessions/{sid}/stream?after_seq=0` 取全部；之后把 `after_seq`
   设为上一批最大序号即可增量续取，断线重连不重复、不遗漏。`wait=true` 时长轮询。

### 叫号与字幕入轮（接着上面的 `{sid}` 演示）

8. 居民报名领号：`POST /sessions/{sid}/queue`
   ```json
   {"resident": "居民甲", "stance": "赞成"}
   ```
   再报 `{"resident": "居民乙", "stance": "反对"}` → 分别领到 1、2 号。
9. 预叫下一位：`POST /sessions/{sid}/queue/call`，body `{}`
   → 双方都有人且还没凭号开过轮，叫到最早报名的 1 号。
   此时当前轮若仍开放，速记员照常录入字幕，互不影响。
10. 收轮：`POST /turns/{turnId}/end`（若提前确认会 409，且队列原样保留）。
11. 凭预叫结果确认：`POST /sessions/{sid}/queue/1/confirm`，body `{}`
    → 为 1 号开出新字幕轮（`speaker=居民甲`），该号出队；重复调用只回原轮号。
12. 速记员 `POST /sessions/{sid}/entries` 录稿自动进入新轮，遮盖、发布规则不变。
13. 查看队列：`GET /sessions/{sid}/queue` → 候场名单、当前预叫、
    上次凭号开轮的一方（轮换依据）、按规则算出的下一应叫人选。
14. 轮换演示：再报一位赞成方居民，预叫 → 因上次凭号开轮的是赞成方（1 号），
    轮到反对方 2 号；确认 2 号开轮后，再预叫又回到赞成方。
15. 变卦演示：某方空着时预叫了另一方，随后空方有人来报名 → 确认时 409 提示
    重叫；可 `POST .../queue/call` 带 `{"recall": true}` 重叫新优先人选，
    或确认时带 `{"honor_stale": true}` 兑现原叫号。

## 四、接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sessions` | 建场次、登记姓名表 |
| GET | `/sessions/{id}` | 场次状态（姓名表、当前轮、最后序号） |
| POST | `/sessions/{id}/turns` | 显式开始新一轮（换人） |
| POST | `/sessions/{id}/queue` | 居民报名：填立场，领候场号 |
| GET | `/sessions/{id}/queue` | 候场队列、当前预叫、轮换依据、下一应叫人选 |
| POST | `/sessions/{id}/queue/call` | 预叫下一位候场（`recall=true` 可作废重叫） |
| POST | `/sessions/{id}/queue/{no}/confirm` | 收轮后确认为该号开新字幕轮（幂等） |
| POST | `/sessions/{id}/entries` | 录入一条字幕（`hold` 控制是否暂存） |
| PATCH | `/entries/{id}` | 改候播稿（危害已发内容则退回） |
| GET | `/turns/{id}/entries` | 本轮原稿与每条状态 |
| POST | `/turns/{id}/release` | 手动补发当前能判定的字 |
| POST | `/turns/{id}/end` | 结束本轮，发完余下字幕 |
| GET | `/sessions/{id}/stream` | 观众按 `after_seq` 续取（长轮询） |
| GET | `/healthz` | 健康检查 |

## 五、数据模型（SQLite）

- `sessions` / `names`：场次与姓名表
- `turns`：一轮发言（`open` / `closed`）
- `entries`：速记原稿，改稿直接更新并在审计表留痕
- `chunks`：已发布字幕块，`(session_id, seq)` 联合主键，序号场内连续
- `edit_attempts`：全部改稿尝试（接受/退回、原稿、拟稿、原因）
- `queue_tickets`：候场号（立场、`waiting`/`called`/`served` 状态、凭号开出的轮 id）；
  "上次凭号开轮的一方"由已出队记录推导，重启后轮换依据不丢

## 六、自测

```bash
.venv/bin/python -m pytest -q
```

覆盖：算法层前缀扣留/跨条姓名/包含关系/轮末放行；接口层流式遮盖、hold 补发、
三种改稿退回、轮次结束与切换、观众序号续取、长轮询唤醒；叫号层报名校验、
同方先后、双方轮换、重复预叫与重叫、预叫后优先人选变化（提示重叫/兑现原叫号）、
未收轮确认失败且队列不动、并发确认只开一轮、确认幂等（含收轮后、换新连接
模拟重启后），共 36 个用例。

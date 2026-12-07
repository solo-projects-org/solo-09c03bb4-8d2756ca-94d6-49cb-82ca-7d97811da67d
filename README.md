# 观看覆盖 API（FastAPI + SQLite）

课程剪出长短两版后，需要把观众在**成片**上的观看记录还原到**原片**，找出少人看的段落。
本服务接收各版剪辑表与观看上报，按原速把观看区间归回原片，并按原片+时段输出每秒独立观众覆盖。

## 1. 数据模型与核心约定

所有位置均为**整数秒、含起点、不含终点**，即 `[start, end)`。

### 剪辑表（每版一份，整份登记/替换）

| 字段 | 含义 |
| --- | --- |
| `edit_start` / `edit_end` | 成片上的起止秒 |
| `source_no` | 原片号 |
| `source_start` | 原片起点秒 |

* 按**原速**映射：成片秒 `t`（落在该段内）对应原片秒 `source_start + (t - edit_start)`。
* 同一版内成片区间**互不重叠**（相邻允许，如 `[0,10)` 与 `[10,20)`），登记时强校验。
* 表内没有覆盖的成片位置视为**空档**；观看落在空档或界外的秒不计入，但原始记录保留。

### 观看记录

接收 `viewer_id`（观众号）、`version_id`（版号）、`watch_start`、`watch_end`（成片上的连续区间）。
跨剪接点的观看自动按各剪辑段切开、分别归回原片；空档秒丢弃。

### 去重与合并

* 同一观众跨版观看、或同版重看，在原片任一秒只计**一次**（按 `viewer_id` 去重）。
* 覆盖查询把**独立观众数相同的相邻秒**合并成一个区间输出；没人看的秒标 `viewers: 0`。

## 2. 存储与事务设计

SQLite（WAL 模式 + `busy_timeout=30s` + 外键），三张表：

* `cut_table`：每版一行，带 `table_revision`（每次整份换表 +1）。
* `cut_segment`：剪辑行，外键级联到版头。
* `viewing_raw`：**只存原始观看事实**，不存归位结果。

关键决策：归位在查询时按当前已提交剪辑表实时计算，因此**更正成功后旧记录自动按新表计数**，
无需做数据迁移。整份换表在单事务内完成「删旧版头/旧行 + 插新版头/新行」：

* 成功 → 新表整体成为唯一可见状态；
* 校验失败或数据库错误 → 回滚，旧表原封不动（失败沿用原表）；
* 任何查询都只读到一个已提交快照，看不到换表中间态。

## 3. API

服务启动后交互文档：`http://localhost:8000/docs`

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 |
| `PUT` | `/cut-tables` | 整份登记/替换某版剪辑表（请求体为全量表） |
| `GET` | `/cut-tables/{version_id}` | 查看当前已提交剪辑表 |
| `POST` | `/viewings` | 上报一条连续观看记录，返回按当前表归位的原片段 |
| `GET` | `/coverage?source_no=&start=&end=` | 原片时段覆盖，相邻同值秒合并、无人秒标 0 |

秒数字段使用 Pydantic `StrictInt`，`60.0` 这类浮点会被 422 拒绝；`end <= start` 返回 400。

## 4. Docker Compose 启动

```bash
docker compose up -d --build
docker compose logs -f coverage-api      # 等待 startup 完成
curl http://localhost:8000/health        # {"status":"ok"}
```

SQLite 数据文件位于容器内 `/data/viewing.db`，通过命名卷 `coverage-data` 持久化。
停止与清理：

```bash
docker compose down          # 保留数据卷
docker compose down -v       # 连数据卷一起删除
```

### 不用 Docker 的本地运行方式

```bash
pip install -r requirements.txt
export VIEW_DB_PATH=./data/viewing.db
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 5. API 示例：跨版重看 + 换表前后

可直接运行（需 curl，jq 可选）：

```bash
./examples/api_demo.sh
```

示例剪辑表：

* 长版 `long`：成片 `[0,120)`→原片 A`[0,120)`；成片 `[120,180)`→原片 B`[200,260)`
* 短版 `short`：成片 `[0,60)`→原片 A`[30,90)`；成片 `[60,90)`→原片 B`[210,240)`

### 5.1 登记两版剪辑表

```bash
curl -X PUT http://localhost:8000/cut-tables -H 'Content-Type: application/json' -d '{
  "version_id": "long",
  "segments": [
    {"edit_start": 0,   "edit_end": 120, "source_no": "A", "source_start": 0},
    {"edit_start": 120, "edit_end": 180, "source_no": "B", "source_start": 200}
  ]
}'

curl -X PUT http://localhost:8000/cut-tables -H 'Content-Type: application/json' -d '{
  "version_id": "short",
  "segments": [
    {"edit_start": 0,  "edit_end": 60, "source_no": "A", "source_start": 30},
    {"edit_start": 60, "edit_end": 90, "source_no": "B", "source_start": 210}
  ]
}'
```

### 5.2 跨剪接点观看（空档不计）

观众 `u1` 看长版成片 `[100,140)`，120 秒是剪接点：

```bash
curl -X POST http://localhost:8000/viewings -H 'Content-Type: application/json' -d '{
  "viewer_id": "u1", "version_id": "long", "watch_start": 100, "watch_end": 140
}'
```

响应（`[100,120)` 归 A，`[120,140)` 归 B）：

```json
{
  "id": 1, "viewer_id": "u1", "version_id": "long",
  "watch_start": 100, "watch_end": 140,
  "mapped": [
    {"source_no": "A", "source_start": 100, "source_end": 120},
    {"source_no": "B", "source_start": 200, "source_end": 220}
  ]
}
```

### 5.3 跨版重看，同一观众只计一次

```bash
# u1 再看短版 [0,40) -> A[30,70)
curl -X POST http://localhost:8000/viewings -H 'Content-Type: application/json' -d '{
  "viewer_id": "u1", "version_id": "short", "watch_start": 0, "watch_end": 40
}'
# u2 看短版 [0,20) -> A[30,50)
curl -X POST http://localhost:8000/viewings -H 'Content-Type: application/json' -d '{
  "viewer_id": "u2", "version_id": "short", "watch_start": 0, "watch_end": 20
}'

curl 'http://localhost:8000/coverage?source_no=A&start=0&end=90'
```

```json
{
  "source_no": "A", "query_start": 0, "query_end": 90,
  "intervals": [
    {"source_no": "A", "start": 0,  "end": 30, "viewers": 0},
    {"source_no": "A", "start": 30, "end": 50, "viewers": 2},
    {"source_no": "A", "start": 50, "end": 70, "viewers": 1},
    {"source_no": "A", "start": 70, "end": 90, "viewers": 0}
  ]
}
```

### 5.4 整份换表：旧记录按新表计数

把长版第一段改映射到原片 A 的 `1000` 秒处：

```bash
curl -X PUT http://localhost:8000/cut-tables -H 'Content-Type: application/json' -d '{
  "version_id": "long",
  "segments": [
    {"edit_start": 0,   "edit_end": 120, "source_no": "A", "source_start": 1000},
    {"edit_start": 120, "edit_end": 180, "source_no": "B", "source_start": 200}
  ]
}'
# table_revision 变为 2；u1 早先的长版记录无需改写，重新查询即按新表归位：
curl 'http://localhost:8000/coverage?source_no=A&start=1100&end=1130'
```

```json
{
  "source_no": "A", "query_start": 1100, "query_end": 1130,
  "intervals": [
    {"source_no": "A", "start": 1100, "end": 1120, "viewers": 1},
    {"source_no": "A", "start": 1120, "end": 1130, "viewers": 0}
  ]
}
```

### 5.5 换表失败沿用原表

提交成片区间重叠的表会被 400 拒绝，已提交的 revision 2 保持不变：

```bash
curl -X PUT http://localhost:8000/cut-tables -H 'Content-Type: application/json' -d '{
  "version_id": "long",
  "segments": [
    {"edit_start": 0, "edit_end": 10, "source_no": "A", "source_start": 0},
    {"edit_start": 5, "edit_end": 20, "source_no": "A", "source_start": 90}
  ]
}'
# {"detail":"成片区间重叠：[0,10) 与 [5,20)"}
curl http://localhost:8000/cut-tables/long   # 仍是 revision 2 的旧表
```

## 6. 测试

```bash
pip install pytest httpx
PYTHONPATH=. pytest tests/ -v
```

覆盖的场景（14 个用例）：

* 剪辑表登记/读取、重叠拒绝、相邻区间允许、整数秒强校验
* 跨剪接点归位、空档/界外不计、记录仍保留
* 相邻同值秒合并、无人秒标 0
* 跨版观看与重看去重、多观众独立计数
* 换表成功后旧记录按新表计数、换表失败回滚沿用旧表
* 无表时先收记录、建表后自动纳入计数
* 换表事务打开期间并发上报/查询：查询只读已提交旧状态、写入排队不丢失

## 7. 交付核对清单

### 已实现

- [x] 剪辑表登记（成片起止秒、原片号、原片起点），原速映射，成片区间互不重叠校验
- [x] 整数秒、含起点不含终点；浮点秒请求被拒绝
- [x] 观看上报跨剪接点分段归回原片，空档不计
- [x] 按原片+时段查询，独立观众数相同的相邻秒合并，无人秒标 0
- [x] 同一观众跨版/重看只计一次
- [x] 整份换表单事务原子提交；更正成功后旧记录按新表计数；失败回滚沿用旧表
- [x] 换表期间照常收记录与查询，每次查询只用一个已提交状态（WAL + 单事务）
- [x] Dockerfile / docker-compose（命名卷持久化、healthcheck）
- [x] 跨版重看与换表前后的可执行 API 示例

### 已验证

- [x] `pytest` 14/14 通过（含并发事务测试）
- [x] 真实 uvicorn 进程上跑通 `examples/api_demo.sh` 全流程（见第 5 节响应）
- [x] 失败换表后 `GET /cut-tables/long` 确认旧 revision 未被破坏

### 未完成 / 已知边界

- [ ] 当前环境未安装 Docker，compose 文件随代码交付但未在本机实际 `docker compose up`；
      已用本地 uvicorn + 同一应用入口完成等价验证
- [ ] 覆盖统计为查询时全表扫描 + Python 逐秒归位，面向演示/中等数据量；
      超大观看量需引入归位结果表或增量聚合（当前刻意保留「换表即重算」的简单正确性）
- [ ] 无鉴权/多租户隔离，接口默认内网可信
- [ ] 未做分页与单次查询窗口长度上限

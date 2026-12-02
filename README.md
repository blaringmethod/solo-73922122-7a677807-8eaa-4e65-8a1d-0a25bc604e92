# 瓷器盖身配套服务：交付批次换签与旧票查件

FastAPI + SQLite 的瓷器盖/器身配套台账。原有流程负责“试合 → 实测 → 交付”，
交付单上的盖号、器身号就是**首版标签**；本次在已交付批次上新增：

- **换签（label versions）**：仓管按**原件号**成批提交整册换签，同类件（盖件之间、
  器身件之间）可互换；盖签号、器身签号**各自查重**，换完有重号则**整笔退回**
  （409 + 事务回滚，不生成新版）；成功后出**新版（版）**，可按版号查**整册重印**。
- **旧票查件（lookup）**：柜台用票面两件号码（盖号 + 器身号）查原套件，
  只认**同一版同一行里曾配在一起**的标签；票上有版号就只查那一版，没版号就查各版。
  唯一命中返回**原件号 + 当前标签**；多命中列出**各套及相应版号**供翻票；
  对不上提示“**查无此套**”。
- 原有 `/batches`、`/trial-orders/...` 与交付单原编号查询全部保持不变；
  历史交付单在服务启动时自动补建首版册。

## 数据模型（一句话）

每张交付单（`deliveries`，一个已交付批次对应一张）有固定的原始配套
`(original_lid_no, original_body_no)`（即交付单上的盖号/器身号 = 两件的原件号）。
每个标签版（`label_versions`，版内 `version_no` 从 1 递增，另有全局 `version_code`）
保存整册 `label_items`：每套原件在该版上贴的 `lid_label_no` / `body_label_no`。
首版 `source=initial`，标签号 = 原件号；换签/互换产生 `source=relabel|swap` 的新版。
数据库对 `(version_id, lid_label_no)` 与 `(version_id, body_label_no)` 建唯一索引，
作为“盖签、器身签各自查重”的最后兜底。

## 用 Docker Compose 启动

```bash
docker compose up -d --build
# 服务：http://localhost:8000
# 交互式文档（可直接在 /docs 试办）：http://localhost:8000/docs
# 健康检查：http://localhost:8000/health
```

SQLite 数据保存在命名卷 `porcelain-data`（容器内 `/data/pairs.db`），
重启不丢；`docker compose down -v` 可清库重来。

## 不在 Docker 环境时本地直跑

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DB_PATH=./data/pairs.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 一键试办（互换标签 + 旧票查件）

服务起来后，运行标准库脚本（无需额外依赖，会自动走完整交付流程再演示全部新规则）：

```bash
python3 -I scripts/e2e_demo.py            # 默认 http://127.0.0.1:8000
BASE_URL=http://localhost:8000 python3 -I scripts/e2e_demo.py
```

脚本包含 33 项断言：交付 3 套 → 核对首版 → 整册换签出 v2（标签错位）→
重号 409 整笔退回 → 旧票唯一命中返回原件号与当前标签 → 按版号/全局版号查询 →
制造多版多套命中 → 同类互换出 v4 → 整册重印 → 旧接口原编号查询与“查无此套”。

也可以直接在 `http://localhost:8000/docs` 上按下面顺序手工试：

1. `POST /batches` 建 3 套候选（`G-001/S-001`、`G-002/S-002`、`G-003/S-003`）；
2. 对自动开出的试合单逐对 `POST /trial-orders/{order_id}/report`（`result=pass`），
   每单收齐后 `POST /trial-orders/{order_id}/claim`，直到 `GET /batches/{batch_id}`
   里出现 `delivery`；
3. `GET /deliveries/{delivery_id}` 看到 `label_versions` 里的首版；
4. `POST /deliveries/{delivery_id}/label-versions` 提交整册换签（见脚本
   `sheet_v2_scrambled()` 的 6 条 assignment）；
5. `GET /lookup?lid_no=G-001&body_no=S-001` 看唯一命中；
   加 `&version_no=2` 看“查无此套”；再提交 v3 后不带版号查同一对号码看多套列表；
6. `POST /deliveries/{delivery_id}/swap-labels` 试同类互换；
7. `GET /deliveries/{delivery_id}/label-versions/4` 或
   `GET /label-versions/{version_code}` 查整册重印。

## API 一览

| 方法与路径 | 说明 |
| --- | --- |
| `POST /batches` / `GET /batches` / `GET /batches/{id}` | 原有建批/列表/详情（含交付单原编号） |
| `GET /trial-orders/{id}`、`POST .../report`、`POST .../claim` | 原有试合流程 |
| `GET /deliveries` | 全部交付单 + 版数/最新版号 |
| `GET /deliveries/{delivery_id}` | 交付单原配对 + 各版摘要 + 最新整册 |
| `POST /deliveries/{delivery_id}/label-versions`（别名 `POST .../relabel`） | **成批换签**：整册 assignments，校验通过出新版（201）；重号/缺件/陌生原件 → 409 整笔回滚 |
| `POST /deliveries/{delivery_id}/swap-labels` | **同类互换**两件当前标签，直接出新版 |
| `GET /deliveries/{delivery_id}/label-versions` | 版次列表 |
| `GET /deliveries/{delivery_id}/label-versions/{version_no}` | 按交付单内版号查**整册重印** |
| `GET /label-versions/{version_code}` | 按全局版号 `version_code`（或 `version_id`）查整册 |
| `POST /batches/{batch_id}/label-versions`（别名 `.../relabel`）、`GET /batches/{batch_id}/label-versions/{n}` | 批次维度别名 |
| `GET /lookup`（别名 `/kits/lookup`） | **旧票查件**：`lid_no`、`body_no` 必填；`version_no`/`version_code`/`delivery_id` 可选 |

查件响应 `outcome`：

- `unique`：`kit.original_lid_no/original_body_no` 为原件号，`kit.current_labels`
  为最新版当前标签；
- `multiple`：`matches[]` 每项含原件号、`matched_version`（版号/version_code）、
  `current_labels`，供柜台翻票；
- `none`：HTTP 200，`message` 以“查无此套”开头。

## 自测

```bash
PYTHONPATH=/tmp/pylibs:/workspace pip install -r requirements-dev.txt  # 或自有虚拟环境
pytest -q
```

当前结果：**85 passed**（含新增 `tests/test_label_versions.py` 20 个用例，
覆盖首版补建、整册换签、盖/身分别查重与回滚、全覆盖校验、互换、唯一/多套/版次限定
查件、跨交付单、HTTP 409/404/422 与旧接口兼容）。

> 备注：仓库归档自带的 `tests/test_matching.py::test_matching_uses_each_endpoint_once`
> 原夹具只有 2 个器身却断言 3 套匹配（双部图上不可能），与 60 组随机暴力对拍一致证明
> 算法返回的最大匹配就是 2；已把夹具补成 3 盖 3 身以保留“端点不重用”的原意。

## 目录

```
app/
  main.py      # FastAPI 路由、请求模型、409 处理
  store.py     # SQLite 台账、版册/换签/查件事务与校验
  matching.py  # 最大匹配（原有试合流程）
tests/
  test_matching.py         # 匹配核心（原有，含修正后的夹具）
  test_label_versions.py   # 新增换签/查件测试
scripts/
  e2e_demo.py              # 对运行中服务的端到端试办脚本（标准库）
Dockerfile / docker-compose.yml / requirements.txt
```

# 专线保护方案核准 API (Leased Line Protection Approval)

园区网管在开通或改配专线之前，必须确认：**任意一根光缆断开后，改道的流量仍然有足够带宽**。
本服务用 FastAPI 提供核准接口，用 SQLite 保存已批准方案，可用 `docker compose` 一键启动。

核心规则：

* 本地拓扑是有向图，每条有向链路属于一根光缆；光缆断开时，该光缆承载的**所有**有向链路同时失效。
* 正常时所有专线走主路径。
* 一根光缆断开时，主路径经过该光缆的专线改走备路径，其余专线仍走主路径。
* 对**正常场景和每一根光缆单独断开**的场景逐一核算：
  * 被选中的路径必须在拓扑中存在、且不经过失效链路；
  * 每条有向链路上承载的带宽之和不得超过其容量。
* 任一场景不通过即**整单驳回**，响应中给出场景编号与受阻链路；被替换的旧方案继续生效。
* 核准是「读—算—写」原子过程：一次只处理一笔申请，每次批准后，所有生效方案的合集重新满足上述全部条件。核算期间其他申请可以继续提交并获批。
* 更换拓扑后重启时，服务先对**全部生效专线**在新拓扑上重新核算正常场景与每一根光缆断开场景；
  全部通过才切换生效，任一不通过则**拒绝启动**并列出失败场景与受阻链路，原拓扑、生效方案和核准历史保持不变。

## 启动

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`，交互式文档在 `/docs`。
SQLite 文件保存在命名卷 `approval-data` 中（容器内 `/data/circuits.sqlite3`）。
更换拓扑时直接修改仓库根目录的 `topology.json` 后重启容器即可：

```bash
docker compose up -d --force-recreate
```

`docker-compose.yml` 会以只读方式把该文件挂载到容器的 `/app/topology.json`。
若新拓扑无法服务全部生效专线，容器启动即退出（不会变为 healthy），
`docker compose logs approval-api` 会给出失败场景与受阻链路；旧容器/数据保持原状。
如不使用 compose，`docker run -v "$PWD/topology.json:/app/topology.json:ro" ...` 亦可。

本地直接运行：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TOPOLOGY_FILE` | `/app/topology.json`（本地运行为仓库根目录 `topology.json`） | 拓扑 JSON 路径 |
| `DATABASE_PATH` | `/data/circuits.sqlite3`（本地运行为 `data/circuits.sqlite3`） | SQLite 路径 |

## 更换拓扑与重启（接管）

拓扑文件变化通过拓扑指纹识别（名称、全部有向链路、容量、所属光缆；节点顺序和 JSON 格式不影响）。
数据库记录当前生效的拓扑指纹，因此旧版本建立的 SQLite 库无需人工转换：启动时自动补充
所需字段，并把现有生效方案当作待接管的方案校验。

启动流程：

1. 指纹与库中生效拓扑一致：直接启动，不重算、不改动任何方案或历史。
2. 指纹不同：对全部生效方案在新拓扑上逐场景核算（正常 + 每根光缆断开）。
   * 全部通过：在一个事务内原子切换生效拓扑，响应 `/health` 显示新拓扑。
   * 任一不通过：进程启动失败（容器不健康、不监听端口），日志与错误信息中列出
     `failed scenarios`、每个场景的原因和**受阻链路**（`link_missing` / `cable_down` /
     `overloaded`，超载附 `load/capacity` 与承载专线）。数据库中生效拓扑、生效方案、
     核准历史均不变，原拓扑继续有效。
3. 接管校验不长期占用写锁：另一个仍使用旧拓扑的实例在此期间可以继续核准或撤销专线。
   若校验所用快照期间发生了变化，接管会重新读取并再次校验，不会用过期结果切换；
   最终切换使用比较交换（`state_version` + 当前指纹），不会覆盖并发写入。

两个同版本实例共用同一数据库做轮换时：

* 新实例完成接管后，旧实例在下一次请求时发现生效指纹已变，**不再登记任何核准结果**
  （包括接管前已收到、接管后才进入写事务的申请），返回 `409 retry_required`
  提示按新拓扑重试；`/health` 返回 `503`，便于编排器替换旧实例。
* 已生效方案不受旧实例影响；删除接口同样被拒绝，避免在新拓扑下留下未核算的状态。
* 若接管校验时观察到的快照已被旧实例的核准/撤销改变，新实例会重新读取并重新校验，
  不会用过期结论切换；`state_version` 与生效指纹在同一个写事务内核对。

## 拓扑文件

```json
{
  "name": "sample-park-ring",
  "nodes": ["PE-1", "PE-2", "PE-3"],
  "links": [
    {"from": "PE-1", "to": "PE-2", "capacity": 100, "cable": "C1"},
    {"from": "PE-2", "to": "PE-1", "capacity": 100, "cable": "C1"}
  ]
}
```

* 有向链路用 `from` / `to` 表示；两个方向是两条独立链路，可以属于同一根光缆。
* `capacity` 与专线 `bandwidth` 使用同一单位（示例为 Mbps），支持小数。
* 一根光缆可以承载多条有向链路；断缆时一起失效。

仓库自带的 `topology.json` 是一个 5 节点双环样例（6 根光缆、12 条有向链路，`PE-2↔PE-4` 跨接链路只有 80 Mbps）。

## 接口

### `POST /circuits/approve` — 提交核准（成功即写入）

等价的 `POST /circuits` 也可以使用。请求：

```json
{
  "circuit_id": "C-100",
  "bandwidth": 40,
  "primary_path": ["PE-1", "PE-2", "PE-3"],
  "backup_path": ["PE-1", "PE-5", "PE-4", "PE-3"]
}
```

| 字段 | 说明 |
| --- | --- |
| `circuit_id` | 专线编号；同编号方案会被新方案整体替换 |
| `bandwidth` | 带宽，必须大于 0 |
| `primary_path` | 主路径节点序列，首尾必须与备路径一致 |
| `backup_path` | 备路径节点序列 |

也接受 `circuit_no`、`bandwidth_mbps`、`primary`、`backup` 等别名。

**通过** `200`：

```json
{
  "status": "approved",
  "approved": true,
  "circuit_id": "C-100",
  "committed": true,
  "replaced": false,
  "previous_plan": null,
  "plan": {"circuit_id": "C-100", "bandwidth": 40, "primary_path": ["PE-1","PE-2","PE-3"], "backup_path": ["PE-1","PE-5","PE-4","PE-3"], "source": "PE-1", "destination": "PE-3"},
  "scenarios_checked": 7,
  "effective_circuits": 1
}
```

**驳回** `409`：

```json
{
  "status": "rejected",
  "approved": false,
  "circuit_id": "C-101",
  "committed": false,
  "previous_plan_retained": false,
  "scenarios_checked": 7,
  "rejections": [
    {
      "scenario": "cable_cut",
      "scenario_id": "cable_cut:C1",
      "cable": "C1",
      "failed_links": [{"from": "PE-1", "to": "PE-2", "capacity": 100}],
      "path_failures": [
        {
          "circuit_id": "C-101",
          "route": "backup",
          "path": ["PE-1", "PE-2", "PE-4", "PE-3"],
          "problem": "path_blocked",
          "blocked_links": [
            {"from": "PE-1", "to": "PE-2", "known": true, "reason": "cable_down", "cable": "C1", "capacity": 100}
          ]
        }
      ],
      "overloaded_links": [],
      "blocked_links": [
        {"from": "PE-1", "to": "PE-2", "known": true, "reason": "cable_down", "cable": "C1", "capacity": 100}
      ],
      "summary": "cable C1 cut: circuit C-101 backup path uses the failed cable at PE-1->PE-2"
    }
  ]
}
```

`rejections` 中每个元素对应一个失败场景，`blocked_links` 同时包含路径不通的链路（`reason: cable_down` / `link_missing`）
和超载链路（`reason: overloaded`，附 `load`、`capacity`、承载的专线列表）。
驳回时不会写入或修改任何方案，旧方案保持不变。

### `POST /circuits/check` — 只核算不写入

请求体与核准相同，返回结构也相同，但 `committed` 恒为 `false`，数据库不发生任何变化。
网管可以先预检再正式提交。

### 查询

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查；拓扑被其他实例替换后返回 `503` 且 `status: superseded` |
| `GET` | `/topology` | 当前拓扑（节点、光缆、链路、指纹） |
| `GET` | `/scenarios` | 需要核算的全部场景（正常 + 每根光缆） |
| `GET` | `/circuits` | 全部生效方案 |
| `GET` | `/circuits/{id}` | 单个生效方案 |
| `DELETE` | `/circuits/{id}` | 删除方案、释放带宽 |
| `GET` | `/circuits/{id}/decisions` | 该编号的核准历史（含每次驳回原因与拓扑指纹） |
| `GET` | `/network/state` | 正常及每个断缆场景下的实际路由与链路负载 |

`/network/state` 会按规则计算每根光缆断开后各专线实际走的路径，并列出每条链路的
`load` / `capacity` / `utilization` / `overloaded`，可直接用于割接前的复核和演练。

### 拓扑已被替换时的响应

实例发现数据库中的生效拓扑指纹与自己不同（另一实例已完成接管）时，核准、预检、
删除一律返回 `409`，且**不登记**任何核准结果：

```json
{
  "status": "retry_required",
  "approved": false,
  "committed": false,
  "reason": "topology_superseded",
  "active_topology_fingerprint": "…",
  "active_topology_name": "sample-park-ring-v2",
  "message": "the active topology was replaced while this application was in flight; no decision was recorded. Retry the request against an instance using the active topology"
}
```

即使申请在接管前已经到达旧实例，只要写事务开始前发现拓扑已被替换，同样按上面返回，
不会出现「按旧拓扑核算、却记录在接管之后」的核准历史。

## 示例流程

```bash
# 1. 正常方案：获批
curl -s -X POST localhost:8000/circuits/approve -H 'content-type: application/json' -d '{
  "circuit_id": "C-100", "bandwidth": 40,
  "primary_path": ["PE-1","PE-2","PE-3"],
  "backup_path": ["PE-1","PE-5","PE-4","PE-3"]
}'

# 2. 主备同走 C1：驳回，并指出 cable_cut:C1 与受阻链路 PE-1->PE-2
curl -s -X POST localhost:8000/circuits/approve -H 'content-type: application/json' -d '{
  "circuit_id": "C-101", "bandwidth": 10,
  "primary_path": ["PE-1","PE-2","PE-3"],
  "backup_path": ["PE-1","PE-2","PE-4","PE-3"]
}'

# 3. 断 C5 时两条专线同时改道 PE-2->PE-4（80 Mbps），超载即驳回
curl -s -X POST localhost:8000/circuits/check -H 'content-type: application/json' -d '{
  "circuit_id": "C-102", "bandwidth": 40,
  "primary_path": ["PE-1","PE-5","PE-4"],
  "backup_path": ["PE-1","PE-2","PE-4"]
}'

# 4. 复核所有场景
curl -s localhost:8000/network/state | python3 -m json.tool
```

## 测试

```bash
python3 -m pytest -q
```

测试覆盖：正常核准、主备共用光缆驳回、未知链路驳回、正常/断缆场景超载驳回、
同编号替换与驳回后旧方案保留、删除后释放容量、并发提交时「只批得下一笔」且
所有生效方案在全部场景下始终可行、重启后方案仍在；以及更换拓扑后的接管：
旧库自动接管、同拓扑重启不改动任何状态、兼容新拓扑生效、缺失链路/超载/仅断缆场景
不通过时拒绝启动并报出场景与受阻链路、接管期间旧实例可继续核准或撤销、
接管后旧实例拒绝登记（含接管前收到的申请）、两个实例并发接管同一新拓扑。

## 实现说明

* `app/topology.py`：拓扑解析与校验；`Topology.fingerprint` 是拓扑指纹。
* `app/engine.py`：纯函数核算引擎，输入完整生效方案集合，输出逐场景结果。
* `app/storage.py`：SQLite 持久化；`BEGIN IMMEDIATE` 把「读取生效方案 → 核算 →
  写入」做成一个原子事务，保证并发申请下不超卖。启动时在同一层实现拓扑接管：
  无锁校验快照 → 比较交换（`state_version`）提交生效拓扑；失败不写入任何内容。
* `app/main.py`：FastAPI 路由、请求校验、响应组装；申请落库前再次确认本实例拓扑
  仍是生效拓扑。

核算复杂度为 `O(场景数 × 专线数 × 路径长度)`；每次核准都会对全部生效方案重新核算，
因此新方案不会让已有方案在某个断缆场景下失效。

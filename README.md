# 机构论文份额核算 API（FastAPI + SQLite）

科研统计组调整机构署名对照后，年报中各机构论文份额需要重算。本服务按年导入题录与别名对照，
用**精确分数**核算每个机构的论文份额，支持成批别名更正的**事务化增量重算与版本化整表换新**，
并把每次核算“当时是怎么分的”**核算依据（basis）随版冻结**，供机构对年报份额提出异议时追溯。

## 核算规则

1. 每篇论文总量记为 **1 份**。
2. 在该论文的**不同作者间均分**：每位作者得 `1 / 作者数`。
3. 每位作者所得再均分给其**归并去重后的机构集合**：
   - 机构原名按别名对照归并到标准名；无对照时标准名直接用原名；
   - 同一作者的多个原名若归并到同一标准名，只计一次（去重）；
   - 作者 A 对机构 I 的贡献为 `1 / (作者数 × A 的去重机构数)`。
4. 论文内按机构汇总。份额全部以 Python `Fraction` 计算、以约分后的
   **分子/分母整数对**存库，无浮点误差；接口另给出 18 位小数仅供展示。

## 核算依据（basis）：机构有异议时怎么追溯

每次全量/增量核算都会在**同一事务**内把依据随版写入两张不可变表：

| 表 | 内容 |
|---|---|
| `paper_basis_raws` | 版本 × 论文 × 作者 × 机构原名 → 该原名**当时**归并到的标准机构（含作者去重机构数） |
| `paper_basis_shares` | 版本 × 论文 × 作者 × 去重后机构的**精确份额**，即 `1/(作者数×该作者去重机构数)` |

关键性质：

- **作者份额按机构加总，与同版该论文的 `share_entries` 逐机构一致**（份额守恒，每篇合计为 1）；
- 全量核算为全部论文保存依据；增量核算时，**重算过的论文即使份额没变也按本次核算重存依据**，
  其他论文的依据从上一版原样复制沿用；
- 依据与别名更正、版本指针更新在**同一个 SQLite 事务**内提交；任一写入失败整体回滚，
  本次别名更正与年报发布都不生效；
- 依据一旦随版生成即冻结，**历史依据不随以后的题录导入或别名更正而改变**；
- 查询接口只对依据表做**主键点查**（外加份额表一次点查取年份），
  **不重读现行题录与别名，也不扫描整版**；
- 该论文在指定版本没有留下依据时接口返回 **404**，即无法追溯。

查询接口：`GET /versions/{version_id}/papers/{paper_id}/basis`，返回逐作者的机构原名、
每个原名当时归到的机构、去重后各机构的精确份额，以及按机构加总的论文级结果。

## 关键设计：批量更正怎么做

`POST /aliases/batch-correct` 在**单个 SQLite 事务**内完成：

1. **批内冲突检查（先于一切写操作）**：同一原名在批内指向不同标准名 → HTTP 400，整批退回，库内零改动。
2. 与库内现行对照比较，只保留真正变动的别名；无变动返回 `no_changes`。
3. **只回查用过变动别名的论文**：`SELECT DISTINCT paper_id FROM records WHERE inst_raw IN (...)`。
4. 应用新别名后，只对受影响论文重算其上**所有机构**的份额，并按本次核算重写这些论文的依据
   （即使份额没变也重存）；未受影响论文的份额条目与依据均从上一版原样复制。
5. 组装新版本：未受影响论文的旧条目（份额+依据）原样复制 + 受影响论文的新条目（份额+依据）。
6. 同一事务内把 `meta.current_version` 指向新版本后提交 —— **成功后整表换新**；
   任一步骤失败整体回滚，别名更正、依据与年报发布都不生效。

因此：

- **重算时仍能查旧数**：提交前任何外部连接读到的都是旧版本（WAL 快照隔离）；
- **成功后整表换新**：旧版本行不删除、不覆盖，通过 `/versions/{id}/...` 仍可查；
- **查年报不重读题录**：年报只读 `share_entries` 份额表（含冗余 `year` 列），不碰 `records`。

## 表结构

| 表 | 作用 |
|---|---|
| `records` | 题录三元组（论文号, 年份, 作者号, 机构原名），主键天然去重 |
| `aliases` | 机构原名 → 标准名，原名唯一 |
| `versions` | 不可变版本（full / incremental） |
| `share_entries` | 版本 × 论文 × 机构的精确份额（numerator/denominator + year） |
| `paper_basis_raws` | 版本 × 论文 × 作者 × 机构原名 → 当时归并到的标准机构（核算依据快照） |
| `paper_basis_shares` | 版本 × 论文 × 作者 × 去重后机构的精确份额（核算依据快照） |
| `meta` | `current_version` 指针 |

## 启动（Docker Compose）

```bash
docker compose up -d --build
# 文档与交互调试： http://localhost:8000/docs
```

SQLite 数据文件位于命名卷 `accounting-data`（容器内 `/data/accounting.db`），重启不丢数据。

本地裸跑（无 Docker 时）：

```bash
pip install -r requirements.txt
APP_DB_PATH=./.data/accounting.db uvicorn app.main:app --reload
```

## 演示更正前后差异（API 请求）

先 `docker compose up -d --build`，然后：

```bash
./demo/demo.sh
```

脚本依次调用全部接口，并演示一次成功的增量更正与一次整批退回。演示数据（2024 年两篇论文）：

| | 清华大学 | 北京大学 | 首都儿研所 | 合作实验室 |
|---|---|---|---|---|
| 更正前（v1 全量） | 1 | 2/3 | 1/6 | 1/6 |
| 更正后（v2 增量，首都儿研所→北京大学） | 1 | **3/4** | 消失 | **1/4** |

注意“合作实验室”与本次别名无任何关系，但作者 B 的去重机构数从 3 变为 2，
其份额由 1/6 升到 1/4 —— 即“别家机构的份额也跟着变”。

手工请求示例：

```bash
# 1. 导入题录
curl -X POST localhost:8000/imports/records -H 'Content-Type: application/json' \
  --data @demo/payloads/records.json
# 2. 导入别名
curl -X POST localhost:8000/imports/aliases -H 'Content-Type: application/json' \
  --data @demo/payloads/aliases_initial.json
# 3. 全量核算
curl -X POST 'localhost:8000/admin/recompute?note=initial'
# 4. 更正前年报
curl localhost:8000/reports/year/2024
# 5. 成批更正（增量重算，返回受影响论文与新旧版本号）
curl -X POST localhost:8000/aliases/batch-correct -H 'Content-Type: application/json' \
  --data @demo/payloads/alias_correction.json
# 6. 更正后年报 / 旧版本年报 / 版本清单
curl localhost:8000/reports/year/2024
curl localhost:8000/versions/1/reports/year/2024
curl localhost:8000/versions
# 7. 整批退回（批内同一别名指向不同机构 -> 400）
curl -i -X POST localhost:8000/aliases/batch-correct -H 'Content-Type: application/json' \
  --data @demo/payloads/alias_conflict.json
# 8. 核算依据对照：同篇 P2 更正前（v1）与更正后（v2）当时是怎么分的
curl localhost:8000/versions/1/papers/P2/basis
curl localhost:8000/versions/2/papers/P2/basis
# 9. 指定版本没留依据 -> 404，无法追溯
curl -i localhost:8000/versions/1/papers/NO-SUCH-PAPER/basis
```

## 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/imports/records` | 按年导入题录（重复三元组跳过） |
| POST | `/imports/aliases` | 导入/覆盖别名对照 |
| POST | `/admin/recompute` | 全量重算，生成 full 版本并切换（份额+依据同事务保存） |
| POST | `/aliases/batch-correct` | 成批更正 + 增量重算（冲突整批退回；依据随版保存/沿用） |
| GET | `/reports/year/{year}` | 当前版本年报（精确分数 + 展示小数） |
| GET | `/versions/{id}/reports/year/{year}` | 任意历史版本年报 |
| GET | `/papers/{paper_id}` | 单篇论文各机构份额（核对用） |
| GET | `/versions/{id}/papers/{paper_id}/basis` | **指定版本某论文的核算依据：逐作者原名→当时机构、去重后份额、按机构加总** |
| GET | `/versions` | 版本清单及当前生效标记 |
| GET | `/health` | 健康检查 |

## 自测

```bash
python -m pytest tests/ -v          # 端到端用例（TestClient + 临时库），含依据专项
python tests/concurrency_check.py   # 20 个并发写事务的串行化、份额守恒与依据一致性
```

## 目录

```
app/            FastAPI 应用（db / models / accounting 核心核算 / main 路由）
tests/          pytest 端到端用例 + 并发检查
demo/           演示脚本与请求载荷
Dockerfile, docker-compose.yml, requirements.txt
```

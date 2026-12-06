# 摄影卡交接盘核验与擦卡许可服务

FastAPI + SQLite 实现摄影卡（card）交接盘（disk）素材核验，只有两块不同盘
各自把某一拍摄轮次（round）的素材核验齐全后，才签发擦卡许可（wipe permit）。

## 业务模型

- **轮次 round**：`card_number + round_no`，登记源文件相对路径与 SHA-256。
  卡号复用时登记新的 `round_no`，历史轮次与已签许可保持不变。
- **核验单 ticket**：按 `(round, disk_id, generation)` 领单。每块盘在同一代
  只能有一张核验单；凭单提交本盘文件清单。
- **退盘/重拷**：`POST /returns` 把该盘 `generation + 1`，并把旧一代核验单
  置为 `revoked`。旧单哪怕提交得晚也一律拒绝（`ticket_revoked` /
  `stale_ticket`），也不再计入许可条件。
- **核验判定**：按源文件清单比对，报告 `missing`（缺文件）、`mismatched`
  （摘要不符，含期望/提交两个摘要）、`unexpected`（多出的文件）。
  三者皆空才算 `verified_complete`。
- **擦卡许可**：同轮次需要两块**不同**盘、均基于各自**当前代**核验齐全；
  每轮次至多一张。签发时把两份核验清单（逐文件路径+摘要）完整快照存入
  `permits.snapshot_json`，之后的退盘或新一轮都不改动它。
- **签发与退盘的先后**：两者都在 `BEGIN IMMEDIATE` 写事务中执行，由 SQLite
  串行化写者。谁先拿到写者锁谁先提交：
  - 许可先提交：退盘不撤回许可，证据已快照保留；
  - 退盘先提交：旧核验单已作废，签发返回 `409 not_enough_verified_disks`。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET  | `/healthz` | 健康检查 |
| POST | `/rounds` | 登记卡号、轮次、源文件清单 `{card_number, round_no, files:[{rel_path, sha256}]}` |
| POST | `/tickets` | 领核验单 `{card_number, round_no, disk_id}` |
| POST | `/tickets/{ticket_id}/manifest` | 凭单提交本盘文件清单 `{files:[...]}`，返回核验结果 |
| POST | `/returns` | 退盘重拷 `{card_number, round_no, disk_id, note?}` |
| GET  | `/cards/{card_number}` | 查卡：每轮每盘的缺件/摘要不符/多件 |
| GET  | `/cards/{card_number}/rounds/{round_no}` | 查单轮 |
| POST | `/permits` | 签擦卡许可 `{card_number, round_no, disks?}`；恰好两块盘时可省略 `disks` |
| GET  | `/permits/{permit_id}` | 读许可及所据两份核验清单 |

错误统一为 `{"error": {"code": ..., "message": ...}}`，状态码 404/409/422。
路径校验拒绝绝对路径、`..`、反斜杠、空段；摘要必须为 64 位小写十六进制。

## 启动（Docker Compose）

```bash
docker compose up --build -d
curl -s localhost:8000/healthz
python3 scripts/demo.py            # 或 API_BASE=http://host:port python3 scripts/demo.py
docker compose down                # 数据在命名卷 diskverify-data
```

镜像基于 `python:3.12-slim`，以非 root 用户运行，SQLite 放在 `/data` 命名卷；
健康检查走 `GET /healthz`。

`scripts/demo.py` 仅用标准库，按序演示：登记 → 两盘领单 → A 缺一份、B 摘要
不符 → 查卡 → 退两盘并收到迟到旧单 409 → 新单两盘齐全 → 签发许可 → 回读
许可证据 → 卡号复用新一轮须重新核验。

## 本地测试

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
python3 -m pytest tests -q
```

## 已知余项 / 边界

- 单进程 SQLite，适合片场单机部署；多副本需换 Postgres 或加分布式锁。
- 一份许可只覆盖一个轮次；同一卡多轮需逐轮签发。
- 退盘不撤回已签许可（需求要求许可保留所据清单）；如需作废许可应另立流程。
- 未做鉴权/人员身份，按片场内网使用。
- 源文件清单在登记时固化，不支持事后更正（需新轮次或换卡号）。
- 提交清单中的“多出文件”会让核验判为不齐全，这是有意为之的严格口径。
- 本环境无 Docker 守护进程，Compose 未在本机实际拉起；镜像构建等价性已用
  `pip wheel` + 安装后的包在 uvicorn 下启动验证（见交付说明）。

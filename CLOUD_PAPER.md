# 操作虚拟账户

账户使用 SQLite。所有金额、现金股息、仓位、费用和盈亏只计入两个独立的虚拟资金账户，分别使用 CNY 和 USD。

## 启动和观察

```sh
python tools/cloud_checkpoint.py start --db state/paper.sqlite
python -m quant_lab.cloud_paper --db state/paper.sqlite status
python -m quant_lab.cloud_paper --db state/paper.sqlite observe --symbol MSFT
```

把证券代码换为 `000001.SZ`、`600519.SH` 或 `AAPL` 可以观察其他股票。每次观察会保存供应商原始回执，计算已收完的五分钟 K 线指标，并返回 `packet_id`、质量、账户和持仓。先检查交易时段、数据新鲜度、可用指标和行情质量。运营者可观察迟到的数据；自动模拟成交需通过程序内的行情质量和账户风控检查。

## 决定与你能看到的成交

把本次决定写为 `state/decision.json`。下面是一条格式示例。

```json
{"action":"wait","shares":0,"reason":"价格站回短均线，但成交量不足，暂缓开仓","risk":"放量突破前高会使本次判断失效"}
```

```sh
python -m quant_lab.cloud_paper --db state/paper.sqlite submit --packet-id '<刚才实际返回的ID>' --decision state/decision.json
python tools/cloud_checkpoint.py save --db state/paper.sqlite
```

买卖填 `buy` 或 `sell` 和正整数股数，持有或等待填 `hold` 或 `wait` 和零股。同一证据包的决定只能封存一次，重试时使用原决定。订单产生后，在后续交易时段再执行一次 `observe`。模拟买卖使用下单后开始的整根五分钟 K 线和固定的费用、10 个基点的不利滑点。成交金额和现金以输出账本为准。有效期为 15 分钟，时间过后第一次观察可能只会得到到期记录。

每个账户只允许现金做多；单股和总仓位上限分别为 20% 和 40%。A 股每次买入以 100 股为单位，当天买入的股份需等下个交易日才能卖出。错过盘中时段后，按任务重新运行时的实际行情继续。

## 跨任务保存和恢复

在开始时使用 `start`，每次封存决定、产生成交和任务结束前使用 `save`。已有本地数据库时 `start` 会核验其与远端账本的关系；本地无数据库时恢复已有远端账本。首次无远端记录时初始化全新虚拟账户。遇到账本分叉或远端更新先保存本地副本，再恢复到一个新路径，以便核对。

```sh
python tools/cloud_checkpoint.py save --db state/paper.sqlite
python tools/cloud_checkpoint.py restore --db state/restored.sqlite
```

跨任务恢复需要能够访问私有仓库 `origin`。保存需要 `gh` 能核验私有可见性，且 Git 有写入 `paper-state` 的权限。账户检查点包含决策理由、行情摘要、订单、成交及余额。完整行情响应位于数据库旁的 `raw/`；公司行动证据位于采集时指定的目录，需要保留原文时，另存于私有持久存储。

如果环境只有仓库读取权限，可使用独立文件快照。

```sh
python -m quant_lab.cloud_paper --db state/paper.sqlite backup --out outputs/checkpoint-01.sqlite
python -m quant_lab.cloud_paper --db state/new.sqlite restore --from outputs/checkpoint-01.sqlite
```

将快照保存到下一次任务能够访问的私有存储，使用新路径进行恢复。程序校验数据库和日志哈希链。关掉云端任务前核实远端保存或文件转存已经成功。

## 导出账户

```sh
python tools/report_cloud_paper.py --db state/paper.sqlite --out outputs/account.html
```

报告读取当前账户的账本，可离线查看。导出使用新文件名，为不同时间点分别留存记录。

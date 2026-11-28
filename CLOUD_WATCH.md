# 开盘期间每分钟观察与模拟决策

常驻程序以 60 秒为目标周期检查仓库中的交易所日历，仅在相应市场开市时请求行情。默认证券为平安银行 `000001.SZ`、贵州茅台 `600519.SH`、苹果 `AAPL`、微软 `MSFT`。A 股午休、交易所节假日和美股提前收盘由日历控制；美股日期按纽约时区解释。日历只覆盖至 **2026 年末**，超出覆盖范围会停止该市场的行情请求，须先更新日历。

每分钟轮询不等于每分钟一定有新 K 线或成交。程序保留原有五分钟策略：只在新的、已完成五分钟 K 线出现后调用 Codex，给出 `buy`、`sell`、`hold` 或 `wait`，并记录股数、判断依据和风险。同一根已封存 K 线不重复下单。没有新 K 线、模型超时、行情过期或请求失败时，同样记录不操作及其原因。任何模拟成交仍需下单之后的完整合格 K 线；决策、挂单和实际模拟成交是不同记录。

这不是精确的实时调度服务：网络或模型处理超时会使某轮延后，程序不会为错过的分钟伪造行情。东方财富和 Yahoo 公共接口不保证数据延迟，原始接收时间、数据时间与质量检查结果用于判断可否模拟成交。

## 运行条件

- 一台长期在线的 Windows 电脑或 Linux 云服务器，Python 3.12、Git 和已安装并登录的 Codex CLI。电脑睡眠、关机或断网期间无法观察。
- 行情网络可达 `push2his.eastmoney.com` 和 `query1.finance.yahoo.com`；Codex 登录及模型服务也需可达。公司行动资料可能需要额外来源，见[分红与拆股](CLOUD_CORPORATE_ACTIONS.md)。
- 私有、可持久保存的磁盘目录。不要把账户、行情原文、模型判断或导出报告提交到公开仓库。

**ChatGPT 定时任务最快每小时一次，不能承担此处的分钟级循环。** 在临时聊天工作区启动后台进程也不等于部署成功，不能保证聊天结束后继续运行。本说明中的服务只有在指定主机实际安装、启动且持续在线后才会运行。

本程序只操作虚拟账户，不接券商下单接口。它沿用每个币种 100,000 的初始虚拟资金、现金做多、单股 20% / 单市场 40% 的仓位上限，以及 A 股 100 股买入单位和 T+1 卖出约束。Codex 可选择等待；运行成功不代表策略盈利。

## 首次准备与检查

在仓库根目录使用 Python 3.12 创建虚拟环境。Linux 示例：

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: -r requirements-cloud.txt
.venv/bin/python -m pip check
codex login status
.venv/bin/python tools/cloud_checkpoint.py start --db state/paper.sqlite
.venv/bin/python -m quant_lab.cloud_paper --db state/paper.sqlite status
.venv/bin/python -B -m unittest discover -s tests -p 'test_cloud*.py'
.venv/bin/python -m quant_lab.cloud_watch --db state/paper.sqlite once
```

Windows PowerShell 示例：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-cloud.txt
.\.venv\Scripts\python.exe -m pip check
codex login status
.\deploy\start-cloud-watch.ps1 -Once
```

若 `codex login status` 表明未登录，先完成 `codex login`。由运行服务的同一个操作系统用户登录。程序使用登录凭据调用模型，消耗相应账户的额度；不要把密钥写入脚本或 Git。若依赖安装失败，先解决环境问题，不要把未完成安装视为已部署。

首次启动可能建立全新模拟账户。已有账户应恢复同一份账本，不能在多个主机分别初始化后将其视为一个账户。同一数据库只运行一个操作进程；常驻程序运行时不要再手工执行 `observe`、`submit` 或另一份常驻程序。

`once` 只运行一轮并退出。盘后运行只能检验休市记录与保存流程，**不能验证开盘行情可达或模型调用成功**。正式开市后应核查至少一条真实行情回执、一个新 K 线的封存决定和相应分钟日志；不要用合成数据冒充上线验证。

## Windows 前台运行

```powershell
.\deploy\start-cloud-watch.ps1
```

脚本先执行现有账户恢复检查，然后在当前 PowerShell 窗口持续运行。关闭窗口或按 `Ctrl+C` 会停止。Windows 不应进入睡眠；需要登录后自动运行时，可在本机任务计划程序中配置此脚本，但仓库中的脚本本身不会注册计划任务，也不会启动云端服务。

可指定已有 Python、数据库和证券：

```powershell
.\deploy\start-cloud-watch.ps1 -Python C:\Python312\python.exe -Db D:\QuantState\paper.sqlite -Symbols AAPL,MSFT
```

## Linux 用户服务

模板位于 [`deploy/ai-quant-watch.service`](deploy/ai-quant-watch.service)，默认仓库路径为 `~/ai-quant-lab`，Python 位于其 `.venv/bin/python`。先核对这两个路径，并把 `Environment=PATH=...` 改为包含实际 `codex`、`git` 和 `gh` 可执行文件的目录。模板不会自动安装，也不会自动启用。

完成首次检查后，以运行账户的用户执行：

```sh
mkdir -p ~/.config/systemd/user
cp deploy/ai-quant-watch.service ~/.config/systemd/user/ai-quant-watch.service
systemctl --user daemon-reload
systemctl --user enable --now ai-quant-watch.service
systemctl --user status ai-quant-watch.service
journalctl --user -u ai-quant-watch.service -n 50 --no-pager
```

服务启动失败时查看日志；`enabled` 只表示设置了自启动，不代表进程正在运行或行情可达。退出登录后继续运行需要主机管理员为该用户配置 systemd linger；未配置时不可假定用户服务会一直存活。主机应持续供电和联网。

停止服务：

```sh
systemctl --user stop ai-quant-watch.service
```

## 查看与保存记录

导出 CSV 前先按 `Ctrl+C` 或 `systemctl --user stop ai-quant-watch.service` 停止常驻程序，避免与它争用账户锁；导出后再按前述命令启动。下列命令在仓库根目录、已安装依赖的 Python 环境中执行：

```sh
python -m quant_lab.cloud_paper --db state/paper.sqlite status
python -m quant_lab.cloud_watch --db state/paper.sqlite export --out outputs/minute-log.csv
python tools/report_cloud_paper.py --db state/paper.sqlite --out outputs/account.html
```

分钟审计和账户事件保存在同一 SQLite 账本中；完整行情响应位于数据库旁的 `raw/`。CSV 用于检查每轮观察和不操作原因，HTML 用于查看原有账户、封存决策与模拟成交。报告文件使用新文件名以保留不同时间点的版本。

宿主机的持久磁盘是常驻运行时的保存位置。**自动运行不会把公开 `origin` 改成私有，也不会向公开 `paper-state` 分支推送账户。** 原有远端 `save` 会拒绝公开仓库。需要跨机器恢复时，停止常驻程序后建立经校验的独立快照，并将快照及所需 `raw/`、公司行动证据备份到私有持久存储：

```sh
python -m quant_lab.cloud_paper --db state/paper.sqlite backup --out outputs/checkpoint-2026-11-28.sqlite
```

每次备份使用新的输出路径。若 `origin` 本身是已授权的私有仓库且具有 `gh` 登录及 Git 写权限，也可使用原有 `python tools/cloud_checkpoint.py save --db state/paper.sqlite`；不得绕过它的私有可见性检查。

## 隔夜持仓与公司行动

原有引擎要求持仓跨日推进前提供完整且已审核的公司行动证据，不能把缺失材料解释成“没有分红或拆股”。按[公司行动说明](CLOUD_CORPORATE_ACTIONS.md)生成并审核资料后，准备私有索引文件，例如 `state/coverage-index.json`：

```json
{
  "MSFT": {
    "path": "/absolute/private/path/MSFT.json",
    "sha256": "填写独立审核确认的完整 SHA-256"
  }
}
```

然后启动：

```sh
python -m quant_lab.cloud_watch --db state/paper.sqlite --coverage-index state/coverage-index.json run
```

Windows 脚本可传入 `-CoverageIndex state\coverage-index.json`；Linux 服务可在 `ExecStart` 的 `run` 前加入相同的 CLI 参数。路径和摘要必须指向真实、已审核、覆盖所需日期的材料。资料不足时程序记录等待，不会自动豁免。定期更新这份材料和交易日历是长期运行的必要维护工作。

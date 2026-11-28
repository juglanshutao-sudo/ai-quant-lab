# 云端 Codex 模拟炒股助手

克隆这个仓库，在云端 Codex 环境中使用 Python 3.12，先安装 `requirements-cloud.txt` 中的依赖。然后让 Codex 在项目根目录启动账户：

```sh
python tools/cloud_checkpoint.py start --db state/paper.sqlite
```

第一次启动会建立两个虚拟账户，各有 100,000 CNY 和 100,000 USD。再次启动会优先核对本地账本，或从 `paper-state` 分支恢复。开始操作前需要能读取 `origin`；远端保存要求 `origin` 是私有仓库，并具有认证的 `gh` 和 Git 写权限。公开仓库不能用于保存账户检查点。

## 开盘期间每分钟运行

新增常驻程序在交易时段每分钟请求行情，并记录买入、卖出、持有或等待及原因。新的已完成五分钟 K 线由已登录的 Codex CLI 分析；同一根 K 线不会重复下单。记录保存在本地 SQLite，可导出 CSV。启动、Windows 脚本、Linux 服务和持久保存方式见[分钟级运行说明](CLOUD_WATCH.md)。需要持续开机的电脑或云服务器；ChatGPT 的定时任务不支持每分钟运行。

**把这段话交给云端 Codex 即可开始：**

> 请按 AGENTS.md 启动或恢复我的虚拟账户。在交易时段观察平安银行、贵州茅台、苹果和微软的最新已完成五分钟 K 线。根据趋势、量能、波动和现有仓位，为每只股票给出买入股数、卖出股数、持有或等待。记录依据与风险。封存决定后再观察后续行情，报告实际模拟成交、尚未成交的订单和余额，把新状态保存到这个私有仓库。

每次决定都来自当前执行任务的 Codex。观察和成交需要任务在对应时点再次运行；单次命令执行完即退出。盘后、行情过期、行情不完整或隔夜持仓缺少公司行动证据时，页面和报告中可能只出现观察或等待。日历截至 2026 年末，超出范围需补充交易所日历。

## 安装与自检

```sh
python -m pip install --only-binary=:all: -r requirements-cloud.txt
python -m pip check
python -B -m unittest discover -s tests -p 'test_cloud*.py'
python -B tools/demo_cloud_paper.py --out outputs/demo-1
```

离线演示用合成行情检查买入、恢复、隔夜拆股、分红和卖出。每次演示使用新的输出目录。运行实际的虚拟账户时，A 股行情来自东方财富，美股行情来自 Yahoo。环境需允许访问 `push2his.eastmoney.com` 和 `query1.finance.yahoo.com`。供应商未承诺实时延迟，每次观察均报告数据时间、收到时间和可否模拟成交。

## 查看账户

```sh
python -m quant_lab.cloud_paper --db state/paper.sqlite status
python tools/report_cloud_paper.py --db state/paper.sqlite --out outputs/account.html
```

打开导出的 HTML 可以查看虚拟账户、决策依据和模拟成交。所有金额都使用虚拟资金。操作命令、仓位限制和保存方法见[账户操作](CLOUD_PAPER.md)。跨日持仓需要的证据和目前支持的证券见[分红与拆股](CLOUD_CORPORATE_ACTIONS.md)。

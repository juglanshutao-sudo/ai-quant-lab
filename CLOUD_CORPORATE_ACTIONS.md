# 跨交易日处理分红和拆股

已有隔夜持仓时，程序需要知道从上次观察的下一日到本次交易日之间，这只股票有哪些分红、拆股，或这段时间是否确实无相关事件。周末和假期也包含在检查窗口中。证据不足时，相关持仓暂停推进；补齐后可以重试。

## 微软自动核对

把 `START` 和 `END` 换成实际日期（YYYY-MM-DD），输出目录使用新路径。命令从微软投资者 FAQ、Nasdaq 股息清单和 Yahoo 的带行情事件窗口获取资料，为最近 100 日内最长 32 个日历日生成证据。终止日的日线尚不可观察时需稍后再试；已知来源分歧、特殊派发或新拆股需要人工复核。

```sh
python tools/collect_msft_actions.py --start START --end END --out state/actions-msft-01
python tools/review_cloud_actions.py inspect state/actions-msft-01/MSFT.json --expected-sha256 "$(cat state/actions-msft-01/MSFT.sha256)"
python -m quant_lab.cloud_paper --db state/paper.sqlite observe --symbol MSFT --coverage state/actions-msft-01/MSFT.json --coverage-sha256 "$(cat state/actions-msft-01/MSFT.sha256)"
```

允许访问 `www.microsoft.com`、`api.nasdaq.com` 和 `query1.finance.yahoo.com`。保存完整证据目录，后续可核对原始回执。

## 其他证券或需要人工审核的事件

1. 对照发行人、交易所公告或有完整性说明的数据服务，检查所需日期内的全部除权、支付和拆股事件。核对证券、币种、金额、股数基准、生效与支付日期。仅查到一篇公告或一个空结果不足以确认覆盖完整。[微软投资者 FAQ](https://www.microsoft.com/en-us/investor/faq) · [巨潮资讯](https://www.cninfo.com.cn/)
2. 将获得授权的原始材料保存到私有目录。可使用 `python tools/review_cloud_actions.py fetch --url <来源HTTPS地址> --out state/proof/source.html` 保存回执和 SHA-256。
3. 以 `examples/cloud_actions/demo/MSFT.json` 为格式参照，在证据原文旁建立新的 `manifest.json`。真实观察使用 `mode: live`，记录起止日期、证券、币种、审核者、带时区的审核时间、各个 HTTPS 来源和文件摘要。按公告逐一填写事件及对应的来源文件。确认覆盖全期且无行动才可填写空事件清单。示例中的数据仅适用于合成自检。
4. 执行 `python tools/review_cloud_actions.py inspect state/proof/manifest.json`。将与原始公告核对过的摘要单独保存，在 `observe` 命令传入 `--coverage state/proof/manifest.json --coverage-sha256 <审核过的摘要>`。哈希用于识别材料变更，完整性仍取决于来源和审核。

## 账户如何记账

- 除息日按行动前一交易日收盘持股数确认税前应收股息。支付日或其后首次实际观察时转入可用现金，卖出股票后仍保留已经取得的应收。每笔金额四舍五入到分。
- 支持可以在生效日交易且结果为整股的普通拆并股。换股后股数按“新股数 / 旧股数”变更。同日分红和拆股各使用行动前股数。
- 多日中断时按日期顺序推进。重复观察和恢复沿用已有进度。配股、特殊派发、延迟可交易的红股和零碎股处置需要另行核验与实现。

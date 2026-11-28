"""Export a verified SQLite snapshot of the virtual account to a read-only HTML file."""
import argparse
import math
from datetime import datetime, timezone
from html import escape
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quant_lab.assistant.journal import Journal
from quant_lab.cloud_paper import MARKETS, MAX_AGE, snapshot, status, timestamp


def table(headers, rows):
    head = ''.join(f'<th>{escape(col)}</th>' for col in headers)
    body = []
    for row in rows:
        cells = ''.join(f'<td>{escape(str(value))}</td>' for value in row)
        body.append(f'<tr>{cells}</tr>')
    if not body:
        body.append(f'<tr><td colspan="{len(headers)}">暂无记录</td></tr>')
    return f'<table><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>'


def sealed_candles(packets):
    """Merge overlapping saved windows by instant while preserving observed bars."""
    candles = {}
    for packet in packets:
        until = timestamp(packet['bar_end'])
        for bar in packet.get('candles', []):
            if not isinstance(bar, dict) or not isinstance(bar.get('end'), str):
                continue
            if not all(type(bar.get(k)) in (int, float) and math.isfinite(bar[k])
                       for k in ('open', 'high', 'low', 'close', 'volume')):
                continue
            try:
                end = timestamp(bar['end'])
            except ValueError:
                continue
            if end <= until:
                candles.setdefault(end, bar)
        candles[until] = packet['bar']
    return [(end.isoformat(), candles[end]) for end in sorted(candles)]


def candle_chart(candles):
    """Plot distinct recorded bars; never interpolate a missing period."""
    points = candles[-60:]
    low = min(bar['low'] for _, bar in points)
    high = max(bar['high'] for _, bar in points)
    width = max(320, 75 + 13 * len(points))
    def y(value):
        return 90 if high == low else 163 - 144 * (value-low) / (high-low)
    chart = [f'<svg class="candles" role="img" aria-label="已观测五分钟 K 线图" viewBox="0 0 {width} 190">',
             f'<text x="5" y="23">{high:.2f}</text><text x="5" y="166">{low:.2f}</text>']
    for i, (when, bar) in enumerate(points):
        x = 63 + i * 13
        op, close = y(bar['open']), y(bar['close'])
        color = '#15714d' if bar['close'] >= bar['open'] else '#a13c3b'
        title = escape(f"{when} · O {bar['open']} H {bar['high']} L {bar['low']} C {bar['close']}")
        chart.append(f'<g><title>{title}</title><line x1="{x}" x2="{x}" y1="{y(bar["high"]):.2f}" '
                     f'y2="{y(bar["low"]):.2f}" stroke="{color}"/><rect x="{x-3.5}" '
                     f'y="{min(op, close):.2f}" width="7" height="{max(1.2, abs(op-close)):.2f}" fill="{color}"/></g>')
    return ''.join(chart) + '</svg>'


def market_panel(packets, at):
    parts = ['<section><h2>关注行情 · 已完成五分钟 K 线</h2>',
             f'<p>静态快照生成于 {escape(at.isoformat(timespec="seconds"))}。时间均带时区。</p>']
    for symbol, rows in packets.items():
        parts.append(f'<article><h3>{escape(symbol)}</h3>')
        if not rows:
            parts.append(f'<p>尚无行情。运行 <code>observe --symbol {escape(symbol)}</code> 获取后重新导出。</p></article>')
            continue
        latest = rows[-1]
        quality = latest['quality']
        if latest['mode'] == 'demo':
            freshness = '合成演示'
        elif at - timestamp(latest['bar_end']) > MAX_AGE:
            freshness = '已超过五分钟新鲜度窗口'
        else:
            freshness = '导出时仍在五分钟新鲜度窗口内'
        status_text = '当时通过撮合质量检查' if quality['tradable'] else '当时仅可观察'
        parts.append(table(['数据源','最近收线','接收时间','行情状态','采集时质量','原因'],
                           [(latest['provider'], latest['bar_end'], latest['observed_at'], freshness,
                             status_text, quality['reason'])]))
        candles = sealed_candles(rows)
        parts.append(candle_chart(candles))
        parts.append(f'<p>已保存 {len(candles)} 根，图示最近 {min(60, len(candles))} 根。每根占一格。</p>')
        indicators = latest['indicators']
        if indicators:
            parts.append(table(['最新五分钟指标','值'], [(key, '—' if val is None else val) for key,val in indicators.items()]))
        else:
            parts.append('<p>该行情快照未提供指标。</p>')
        raw = [(key, b['open'], b['high'], b['low'], b['close'], b['volume']) for key,b in reversed(candles)]
        parts.append('<details><summary>查看全部已保存五分钟行情</summary>')
        parts.append(table(['收线时间','开','高','低','收','成交量（股）'], raw))
        parts.append('</details></article>')
    return ''.join(parts) + '</section>'


def export(db, out):
    out = Path(out)
    if out.exists():
        raise ValueError('use a new report path')
    with tempfile.TemporaryDirectory() as d:
        frozen = Path(d)/'verified.sqlite'
        snapshot(db, frozen)
        j = Journal(frozen)
        try:
            state = status(j)
            events = j.events()
        finally:
            j.db.close()
    mode = '合成行情演示' if state['mode']=='demo' else '当前行情模拟交易'
    accounts = []
    for market, account in state['accounts'].items():
        net = state['equity'][market]
        ar = sum(r['amount'] for symbol,p in state['positions'].items()
                 if MARKETS[symbol] == market for r in p['receivables'])
        unsettled = sum(r['amount'] for r in account['unsettled_sales'])
        accounts.append((market, 'CNY' if market=='CN' else 'USD', f'{net:,.2f}', f'{net-100000:,.2f}',
                         f'{account["cash"]:,.2f}', f'{ar:,.2f}', f'{unsettled:,.2f}', f'{account["fees"]:,.2f}'))
    positions = [(s, p['session'], p['bar_end'], p['shares'], f'{p["mark"]:.4f}', f'{p["shares"]*p["mark"]:,.2f}')
                 for s,p in state['positions'].items()]
    decisions, fills, actions, polls = [], [], [], []
    packets = {symbol: [] for symbol in MARKETS}
    daily = {}
    intents = {}
    for e in events:
        obj = e['payload']
        if e['kind'] == 'minute_poll':
            polls.append((obj['scheduled_minute'], obj['symbol'], obj['status'],
                          obj['action'], obj['shares'], obj.get('bar_end') or '—',
                          obj['reason'], obj.get('error', '—')))
        elif e['kind'] == 'startup_probe':
            polls.append((obj['at'], obj['symbol'], obj['status'], obj['action'],
                          0, '—', '首次行情连通性检查', obj.get('error', '—')))
        elif e['kind']=='decision':
            d = obj['decision']
            intents[obj['packet_id']] = d
            decisions.append((obj['decided_at'], obj['packet_id'], d['action'], d['shares'], d['reason'], d['risk']))
        elif e['kind'] == 'expiry':
            intent = intents[obj['decision_packet_id']]
            fills.append((e['logical_at'], obj['symbol'], intent['action'], 'expired', 0, '—', '—', '超过订单有效期'))
        elif e['kind']=='observation':
            p = obj['packet']
            packets[p['symbol']].append(p)
            daily[p['session'], p['market']] = (p['observed_at'], obj['equity'])
            outcome = obj.get('order_result')
            if outcome:
                intent = intents[outcome['decision_packet_id']]
                fills.append((p['bar_end'], p['symbol'], intent['action'], outcome['status'], outcome.get('shares',0),
                              outcome.get('price','—'), outcome.get('fee','—'), outcome.get('reason','—')))
            for event in obj.get('corporate_actions',[]):
                if event['kind'] == 'split':
                    posting = f"{event['old_shares']} 股 → {event['new_shares']} 股"
                    kind = '拆股'
                else:
                    posting = f"{event['amount']:.2f} {p['currency']}，支付日 {event['pay_date']}"
                    kind = '确认应收股息' if event['kind']=='dividend_entitlement' else '股息入账'
                actions.append((p['session'],p['symbol'],kind,posting))
    pending = [(s,o['action'],o['shares'],o['session'],o['expires']) for s,o in state['pending'].items()]
    for symbol, order in state['expired_pending'].items():
        fills.append((order['expires'], symbol, order['action'], 'expired', 0, '—', '—', '已到期，等待下次行情轮询记账'))
    day_rows = []
    previous = {}
    for (day, market), (when, net) in sorted(daily.items()):
        change = '—' if market not in previous else f'{net - previous[market]:,.2f}'
        day_rows.append((day, market, when, f'{net:,.2f}', change))
        previous[market] = net
    sections = [
        ('虚拟账户', ['市场','币种','净值','累计盈亏','可用现金','应收股息','待交收卖款','累计费用'], accounts),
        ('分钟检查（最近 200 条，含不操作和失败）', ['检查分钟（UTC）','证券','状态','动作','计划股数','K 线截止时间','原因','错误'], reversed(polls[-200:])),
        ('各观测日末次估值', ['交易日','市场','末次观测时间','虚拟净值（本币）','较上次观测日变动'], reversed(day_rows)),
        ('持仓与最近估值', ['证券','交易日','行情截止时间','股数','估值价格','持仓市值'], positions),
        ('待成交模拟单', ['证券','动作','股数','决策交易日','失效时间'], pending),
        ('模拟撮合', ['行情或到期时间','证券','动作','状态','成交股数','含滑点价','费用','说明'], reversed(fills)),
        ('决策与依据', ['提交时间','行情记录','动作','计划股数','依据','风险'], reversed(decisions)),
        ('分红与拆股', ['核算交易日','证券','事件','核算记录'], reversed(actions))]
    parts = ['<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
             '<title>虚拟账户复盘</title><style>body{font:16px system-ui;color:#172b38;background:#fafbfc;max-width:1200px;margin:2rem auto;padding:0 1rem}h1,h2{font-weight:650}section{overflow-x:auto}table{border-collapse:collapse;width:100%;background:white}td,th{padding:.55rem;border-bottom:1px solid #ddd;text-align:left}small{overflow-wrap:anywhere}</style>',
             '<style>.candles{display:block;width:100%;max-width:980px;height:190px;background:#f4f7f9;margin:1rem 0}.candles text{font:12px system-ui;fill:#263b48}article{margin-bottom:2rem}summary{cursor:pointer}</style>',
             f'<h1>{mode} · 虚拟账户</h1>', market_panel(packets, datetime.now(timezone.utc))]
    for title, heads, rows in sections:
        parts.append(f'<section><h2>{title}</h2>{table(heads, rows)}</section>')
    parts.append(f'<p><small>记录摘要 SHA-256 {state["chain_hash"]}</small></p></html>')
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x',encoding='utf-8') as f:
        f.write('\n'.join(parts))
    return state['chain_hash']


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True,type=Path)
    parser.add_argument('--out',required=True,type=Path)
    args = parser.parse_args()
    print(export(args.db,args.out))

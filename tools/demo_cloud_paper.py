"""Run a synthetic MSFT order, interrupted session, dividend, split, sale and payment."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quant_lab.cloud_paper import main as paper
from report_cloud_paper import export


def run(out):
    out = Path(out)
    out.mkdir(parents=True,exist_ok=False)
    db = out/'initial.sqlite'
    def command(*words):
        return paper(['--db',str(db),*map(str,words)])
    def save(name, data):
        path = out/name
        with path.open('x',encoding='utf-8') as f:
            json.dump(data,f,indent=2,ensure_ascii=False)
        return path
    def observe(end,price,*coverage):
        at = datetime.fromisoformat(end).replace(tzinfo=timezone.utc)
        packet = {'schema':'cloud-bar-v1','mode':'demo','symbol':'MSFT','market':'US','currency':'USD',
                  'timeframe':'5m','session':str(at.date()),'bar_start':(at-timedelta(minutes=5)).isoformat(),
                  'bar_end':at.isoformat(),'observed_at':(at+timedelta(seconds=1)).isoformat(),
                  'provider':'synthetic corporate action demonstration',
                  'bar':{'open':price,'high':price+1,'low':price-1,'close':price,'volume':100000},
                  'quality':{'tradable':True,'reason':'synthetic fixture'},'indicators':{}}
        path = save(at.strftime('packet-%Y%m%d-%H%M.json'),packet)
        return command('observe','--packet',path,*coverage)
    def decide(packet,side,shares,reason,risk):
        path = save('decision-'+side+'.json',{'action':side,'shares':shares,'reason':reason,'risk':risk})
        return command('submit','--packet-id',packet['packet_id'],'--decision',path)
    command('init','--mode','demo')
    first = observe('2024-05-20T14:35',100)
    decide(first,'buy',3,'Scripted synthetic entry to exercise next-bar matching.','The next open can gap.')
    pending_before = command('status')
    snapshot = out/'checkpoint.sqlite'
    command('backup','--out',snapshot)
    db = out/'resumed.sqlite'
    command('restore','--from',snapshot)
    if command('status') != pending_before:
        raise ValueError('interrupted account did not resume at the same journal head')
    bought = observe('2024-05-20T14:45',100)
    manifest = ROOT/'examples/cloud_actions/demo/MSFT.json'
    pin = manifest.with_suffix('.sha256').read_text().strip().split()[0]
    posted = observe('2024-05-21T14:35',49.5,'--coverage',manifest,'--coverage-sha256',pin)
    decide(posted,'sell',6,'Scripted exit after verified split.','Fees and adverse slippage apply.')
    sold = observe('2024-05-21T14:45',49.5)
    paid = observe('2024-05-22T14:35',49.5)
    final = command('status')
    if not (bought['position']['shares']==3 and posted['position']['shares']==6
            and sum(x['amount'] for x in posted['position']['receivables'])==3
            and abs(posted['equity']-bought['equity'])<1e-8 and sold['position']['shares']==0
            and sold['account']['unsettled_sales'] and not paid['account']['unsettled_sales']
            and not paid['position']['receivables'] and abs(paid['account']['cash']-sold['equity'])<1e-8):
        raise ValueError('synthetic lifecycle reconciliation failed')
    export(db,out/'report.html')
    summary = {'mode':'synthetic行情与脚本决策','restored_pending_order':True,
               'restored_chain':pending_before['chain_hash'],'buy':bought['order_result'],
               'ex_date':posted['corporate_actions'],'sale':sold['order_result'],
               'pay_date':paid['corporate_actions'],'final_account':final,
               'report':'report.html','ledger':'resumed.sqlite'}
    save('summary.json',summary)
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,required=True)
    args = parser.parse_args()
    summary = run(args.out)
    print(json.dumps({'summary':str(args.out/'summary.json'),'US_equity':summary['final_account']['equity']['US']}))

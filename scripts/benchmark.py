#!/usr/bin/env python3
"""Opt-in anonymous benchmark for one or two MuseX checkouts. No secrets required.

Example: python3 scripts/benchmark.py --live --repo current=. --repo baseline=/tmp/musex-v1
"""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

QUERIES = ("AI agents", "MiniMax Muse", "人工智能", "比特币 ETF", "OpenAI release", "机器人")
CREDENTIALS = ("XREAD_XAI_API_KEY","XAI_API_KEY","XREAD_GROK_COOKIES",
               "XREAD_GROK_COOKIE_FILE","XREAD_GROK_BACKEND","X_BEARER_TOKEN",
               "X_AUTH_TOKEN","X_CT0")


def metrics(payload, elapsed):
    posts = payload.get("posts", [])
    ids = [str(p["id"]) for p in posts if p.get("id")]
    now = time.time()
    recent = [p for p in posts if now-86400 <= (p.get("timestamp") or 0) <= now]
    return {"elapsed_s":round(elapsed,3), "returned":len(posts), "unique":len(set(ids)),
            "duplicate_ids":len(ids)-len(set(ids)), "with_timestamp":sum(bool(p.get("timestamp")) for p in posts),
            "with_likes":sum(p.get("likes") is not None for p in posts),
            "last_24h":len(recent), "coverage":payload.get("coverage"),
            "outcome":payload.get("outcome", "matches" if posts else "unknown_empty"),
            "working_legs":sum(bool(l.get("returned")) for l in payload.get("legs", [])),
            "ids":ids}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live",action="store_true",help="explicitly permit live anonymous requests")
    p.add_argument("--repo",action="append",default=[],metavar="LABEL=PATH")
    p.add_argument("--count",type=int,default=10,choices=range(1,21))
    p.add_argument("--runs",type=int,default=1,choices=(1,2,3))
    args=p.parse_args()
    if not args.live:
        p.error("live requests require --live; unit tests are the offline gate")
    repos=[]
    for spec in args.repo or ["current=."]:
        label,sep,path=spec.partition("=")
        if not sep or not (Path(path)/"xread"/"__main__.py").is_file():
            p.error("repo must be LABEL=PATH for a MuseX checkout")
        repos.append((label,Path(path).resolve()))
    if len(repos)>2 or len({l for l,_ in repos})!=len(repos):
        p.error("choose one or two uniquely labelled checkouts")
    rows=[]
    env={k:v for k,v in os.environ.items() if k not in CREDENTIALS}
    env.update(XREAD_TOR="0",XREAD_NO_DAEMON="1",XREAD_NO_CACHE="1")
    with tempfile.TemporaryDirectory() as temp:
        for run in range(args.runs):
            for query in QUERIES:
                for label,root in repos:
                    env["XREAD_STATE"]=str(Path(temp)/("state-"+str(len(rows))+".db"))
                    start=time.monotonic()
                    try:
                        proc=subprocess.run([sys.executable,"-m","xread","search",query,"--json","--count",str(args.count),
                                             "--sort","latest","--leg-budget","10","--budget","20"],
                                             cwd=root,env=env,capture_output=True,text=True,timeout=30)
                        payload=json.loads(proc.stdout)
                        row=metrics(payload,time.monotonic()-start)
                        row["exit_code"]=proc.returncode
                    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
                        row={"elapsed_s":round(time.monotonic()-start,3),"outcome":type(exc).__name__}
                    rows.append(dict(row,engine=label,query=query,run=run+1))
                    time.sleep(1)
    summary={}
    for label,_ in repos:
        subset=[r for r in rows if r["engine"]==label]
        returned=[r for r in subset if "returned" in r]
        summary[label]={"queries":len(subset),"p50_seconds":statistics.median(r["elapsed_s"] for r in subset),
                        "queries_with_matches":sum(r.get("returned",0)>0 for r in subset),
                        "unique_ids_returned":sum(r.get("unique",0) for r in returned),
                        "duplicate_ids":sum(r.get("duplicate_ids",0) for r in returned),
                        "last_24h":sum(r.get("last_24h",0) for r in returned)}
    print(json.dumps({"version":1,"anonymous":True,"queries":list(QUERIES),
                      "summary":summary,"rows":rows,
                      "limitation":"Coverage, relevance and recall superiority require independently labeled ground truth."},
                     ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()

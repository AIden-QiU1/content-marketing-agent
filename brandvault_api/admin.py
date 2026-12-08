"""运维命令（服务停机时运行：与服务共用单进程锁）。

python -m brandvault_api.admin reprocess --all          # 换 embedder / ASR 后重跑全部素材
python -m brandvault_api.admin reprocess --asset ast_x  # 重跑单个素材
python -m brandvault_api.admin adapters                 # 打印当前环境变量组装出的适配器

重跑走阶段缓存：只有适配器或上游产物变了的阶段会真正执行。
"""

from __future__ import annotations

import argparse
import json
import sys

from .config import build_from_env
from .service import BrandvaultService, ProcessLock, Settings
from .tasks import InlineExecutor


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="brandvault_api.admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("reprocess")
    g = rp.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--asset")
    sub.add_parser("adapters")
    a = ap.parse_args(argv)

    settings = Settings.from_env()
    adapters, fetcher, summary = build_from_env(settings.object_root)
    if a.cmd == "adapters":
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    lock = ProcessLock(settings.db_path)
    lock.acquire()  # 服务在跑时这里会失败：先停服务
    svc = BrandvaultService(settings, adapters=adapters, fetcher=fetcher,
                            executor_factory=InlineExecutor, recover=False)
    try:
        ids = svc.tasks.ids_for_reprocess(svc.pipeline_version, None if a.all else a.asset)
        ok = failed = 0
        for tid in ids:
            if svc.tasks.requeue(tid, from_statuses=("done", "failed")):
                svc.run_ingest_task(tid)
            st = svc.tasks.get(tid)["status"]
            ok += st == "done"
            failed += st != "done"
            print(f"{tid} {st}", flush=True)
        print(f"reprocessed {len(ids)}: done={ok} failed={failed}  adapters={summary}")
        return 0 if failed == 0 else 1
    finally:
        svc.shutdown()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())

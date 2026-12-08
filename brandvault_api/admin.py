"""运维命令（服务停机时运行 reprocess：与服务共用单进程锁）。

python -m brandvault_api.admin adapters                 # 打印当前环境变量组装出的适配器
python -m brandvault_api.admin check [--object-key K]   # 实测连通：向量服务、OSS（HEAD 指定对象）
python -m brandvault_api.admin reprocess --all          # 换 embedder / ASR / 阶段版本后重跑全部素材
python -m brandvault_api.admin reprocess --asset ast_x  # 重跑单个素材

reprocess 走阶段缓存，只有适配器或上游产物变了的阶段会真正执行。开始前先实测一次向量服务，
连续失败 3 个素材即中止，避免一次故障把整库素材从检索里撤下（失败素材状态为 failed，不参与检索）。
"""

from __future__ import annotations

import argparse
import json
import sys

from .config import build_from_env
from .service import BrandvaultService, ProcessLock, Settings
from .tasks import InlineExecutor

MAX_CONSECUTIVE_FAILURES = 3


def _check(adapters, fetcher, object_key: str | None) -> int:
    ok = True
    try:
        vec = adapters.embedder.embed_text("连通性检查")
        print(f"embedder {adapters.embedder.name}: OK dim={len(vec)}")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"embedder {adapters.embedder.name}: FAIL {type(exc).__name__} {getattr(exc, 'code', '')}")
    if object_key:
        try:
            print(f"object store {getattr(fetcher, 'name', '?')}: exists({object_key})={fetcher.exists(object_key)}")
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"object store: FAIL {type(exc).__name__} {getattr(exc, 'error_code', '')} {getattr(exc, 'message', '')}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="brandvault_api.admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("reprocess")
    g = rp.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--asset")
    sub.add_parser("adapters")
    ck = sub.add_parser("check")
    ck.add_argument("--object-key")
    a = ap.parse_args(argv)

    settings = Settings.from_env()
    adapters, fetcher, summary = build_from_env(settings.object_root)
    if a.cmd == "adapters":
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "check":
        return _check(adapters, fetcher, a.object_key)

    try:
        adapters.embedder.embed_text("预检")
    except Exception as exc:  # noqa: BLE001
        print(f"向量服务预检失败（{type(exc).__name__} {getattr(exc, 'code', '')}），未改动任何素材")
        return 2

    lock = ProcessLock(settings.db_path)
    lock.acquire()  # 服务在跑时这里会失败：先停服务
    svc = BrandvaultService(settings, adapters=adapters, fetcher=fetcher,
                            executor_factory=InlineExecutor, recover=False)
    try:
        ids = svc.tasks.latest_per_asset(None if a.all else a.asset)
        done = failed = streak = 0
        for tid in ids:
            if svc.tasks.requeue(tid, from_statuses=("done", "failed"), pipeline_version=svc.pipeline_version):
                svc.run_ingest_task(tid)
            st = svc.tasks.get(tid)["status"]
            print(f"{tid} {st}", flush=True)
            if st == "done":
                done, streak = done + 1, 0
            else:
                failed, streak = failed + 1, streak + 1
                if streak >= MAX_CONSECUTIVE_FAILURES:
                    print(f"连续 {streak} 个失败，中止；剩余素材保持原状态")
                    break
        print(f"reprocessed {done + failed}/{len(ids)}: done={done} failed={failed}  adapters={summary}")
        return 0 if failed == 0 else 1
    finally:
        svc.shutdown()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())

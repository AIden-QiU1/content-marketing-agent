"""用真实凭据验收云端适配器（I2）。拿到百炼 API Key / OSS 凭据后运行一次，把输出贴进进度表。

    DASHSCOPE_API_KEY=sk-... python scripts/smoke_real_services.py embed
    DASHSCOPE_API_KEY=sk-... OSS_BUCKET=... OSS_REGION=cn-hangzhou OSS_ACCESS_KEY_ID=... \
      OSS_ACCESS_KEY_SECRET=... python scripts/smoke_real_services.py oss-asr <已上传的含人声视频 object_key>

embed：同一模型下「文本-文本」相似度应明显高于「不相关文本」，并检查维度与耗时。
oss-asr：HEAD → 下载 → 签发 URL → Paraformer 转写，打印句级时间戳。
不打印任何密钥。
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def embed() -> None:
    from brandvault_adapters.embed import DashScopeMultimodalEmbedder

    e = DashScopeMultimodalEmbedder(os.environ["DASHSCOPE_API_KEY"],
                                    model=os.environ.get("BRANDVAULT_EMBED_MODEL", "qwen3-vl-embedding"),
                                    dimension=int(os.environ.get("BRANDVAULT_EMBED_DIM", "1024")))
    t = time.time()
    q, near, far = (e.embed_text(x) for x in ("门店里现磨的拿铁咖啡", "咖啡师在吧台做拿铁", "汽车轮胎更换教程"))
    print(f"model={e.name} dim={len(q)} 3 calls {time.time() - t:.1f}s")
    print(f"sim(拿铁, 咖啡师做拿铁)={cos(q, near):.3f}  sim(拿铁, 换轮胎)={cos(q, far):.3f}")
    assert cos(q, near) > cos(q, far), "语义相近的文本相似度应更高"
    print("EMBED OK")


def oss_asr(key: str) -> None:
    from brandvault_adapters.asr import ParaformerTranscriber
    from brandvault_adapters.oss_store import OssFetcher

    f = OssFetcher(os.environ["OSS_BUCKET"], os.environ["OSS_REGION"], endpoint=os.environ.get("OSS_ENDPOINT"),
                   credentials=(os.environ["OSS_ACCESS_KEY_ID"], os.environ["OSS_ACCESS_KEY_SECRET"],
                                os.environ.get("OSS_SESSION_TOKEN")))
    print("exists:", f.exists(key))
    p = f.fetch(key)
    print("downloaded bytes:", os.path.getsize(p))
    f.release(p)
    url = f.url_for(key)
    t = time.time()
    segs = ParaformerTranscriber(os.environ["DASHSCOPE_API_KEY"]).transcribe(p, url=url)
    print(f"paraformer {time.time() - t:.1f}s, {len(segs)} sentences")
    for s in segs[:10]:
        print(f"  [{s['start']:7.2f}-{s['end']:7.2f}] words={len(s.get('words') or [])} {s['text'][:60]}")
    print("OSS+ASR OK")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "embed":
        embed()
    elif cmd == "oss-asr" and len(sys.argv) > 2:
        oss_asr(sys.argv[2])
    else:
        print(__doc__)
        sys.exit(2)

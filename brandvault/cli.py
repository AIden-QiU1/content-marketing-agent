"""brandvault CLI：入库 / 检索 / 查看 / 品牌档案。

用法示例：
    python -m brandvault.cli brand add --db vault.db --brand-id b1 --name 拾光咖啡 \
        --banned-words 最,第一 --palette "#6c4cf6,#ffb34d"
    python -m brandvault.cli ingest --db vault.db --brand-id b1 --path ./assets
    python -m brandvault.cli search --db vault.db --brand-id b1 --query "通勤 咖啡" --top-k 5
    python -m brandvault.cli inspect --db vault.db
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .content_address import asset_uid_from_sha256, sha256_file
from .models import Asset, AssetType, BrandProfile, License, LogoRules
from .pipeline import build_default_pipeline
from .retrieval import HybridSearch
from .stages import HashEmbedder
from .store import Store


def _cmd_brand_add(args: argparse.Namespace) -> int:
    store = Store(args.db)
    brand = BrandProfile(
        brand_id=args.brand_id,
        name=args.name,
        slogan=args.slogan or "",
        tone_tags=[t for t in (args.tone or "").split(",") if t],
        audience=args.audience or "",
        banned_words=[w for w in (args.banned_words or "").split(",") if w],
        palette_hex=[c for c in (args.palette or "").split(",") if c],
        fonts=[f for f in (args.fonts or "").split(",") if f],
        logo_rules=LogoRules() if args.with_logo_rules else None,
    )
    store.save_brand(brand)
    print(json.dumps({"ok": True, "brand_id": brand.brand_id}, ensure_ascii=False))
    return 0


def _iter_files(path: str):
    if os.path.isfile(path):
        yield path
        return
    for root, _dirs, files in os.walk(path):
        for f in sorted(files):
            yield os.path.join(root, f)


def _cmd_ingest(args: argparse.Namespace) -> int:
    store = Store(args.db)
    brand = store.get_brand(args.brand_id)
    if brand is None:
        print(f"brand not found: {args.brand_id}", file=sys.stderr)
        return 2
    pipe = build_default_pipeline(store)
    summary = []
    for path in _iter_files(args.path):
        sha = sha256_file(path)
        uid = asset_uid_from_sha256(sha)
        asset = store.get_asset(uid) or Asset(
            asset_uid=uid,
            brand_id=args.brand_id,
            path=path,
            asset_type=AssetType.OTHER,
            sha256=sha,
            size_bytes=os.path.getsize(path),
        )
        asset.path = path
        if args.license_scope:
            asset.license = License(
                license_id=args.license_id or f"lic-{uid[:12]}",
                scope=args.license_scope,
                channels=tuple(c for c in (args.channels or "").split(",") if c),
                valid_from=args.valid_from,
                valid_until=args.valid_until,
            )
        if args.tags:
            asset.tags_manual = [t for t in args.tags.split(",") if t]
        store.upsert_asset(asset)
        results = pipe.run(asset, brand)
        summary.append(
            {
                "asset_uid": uid,
                "path": path,
                "status": asset.status,
                "stages": [r.to_dict() for r in results],
            }
        )
    print(json.dumps({"ok": True, "ingested": len(summary), "detail": summary}, ensure_ascii=False, indent=2))
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    store = Store(args.db)
    hs = HybridSearch(store, HashEmbedder())
    hits = hs.search(
        args.query,
        top_k=args.top_k,
        brand_id=args.brand_id,
        kind=args.kind,
        channel=args.channel,
        day=args.day,
        require_commercial=not args.allow_non_commercial,
    )
    print(json.dumps({"ok": True, "count": len(hits), "hits": [h.to_dict() for h in hits]}, ensure_ascii=False, indent=2))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    store = Store(args.db)
    assets = store.list_assets(args.brand_id)
    chunks = store.chunks(brand_id=args.brand_id)
    print(
        json.dumps(
            {
                "ok": True,
                "assets": len(assets),
                "chunks": len(chunks),
                "by_status": _count(a.status for a in assets),
                "by_kind": _count(c.kind for c in chunks),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _count(iterable) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in iterable:
        out[x] = out.get(x, 0) + 1
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="brandvault", description="品牌素材库 MVP")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("brand", help="品牌档案")
    bsub = b.add_subparsers(dest="brand_cmd", required=True)
    ba = bsub.add_parser("add", help="新增/更新品牌档案")
    ba.add_argument("--db", default="vault.db")
    ba.add_argument("--brand-id", required=True)
    ba.add_argument("--name", required=True)
    ba.add_argument("--slogan")
    ba.add_argument("--tone", help="逗号分隔")
    ba.add_argument("--audience")
    ba.add_argument("--banned-words", help="逗号分隔")
    ba.add_argument("--palette", help="逗号分隔的 hex，含 #")
    ba.add_argument("--fonts", help="逗号分隔")
    ba.add_argument("--with-logo-rules", action="store_true")
    ba.set_defaults(func=_cmd_brand_add)

    i = sub.add_parser("ingest", help="入库（目录或单文件）")
    i.add_argument("--db", default="vault.db")
    i.add_argument("--brand-id", required=True)
    i.add_argument("--path", required=True)
    i.add_argument("--tags", help="手动标签，逗号分隔")
    i.add_argument("--license-scope", default="commercial", choices=["commercial", "internal", "personal"])
    i.add_argument("--license-id")
    i.add_argument("--channels", help="逗号分隔，如 抖音,小红书")
    i.add_argument("--valid-from")
    i.add_argument("--valid-until")
    i.set_defaults(func=_cmd_ingest)

    s = sub.add_parser("search", help="混合检索")
    s.add_argument("--db", default="vault.db")
    s.add_argument("--brand-id")
    s.add_argument("--query", required=True)
    s.add_argument("--top-k", type=int, default=10)
    s.add_argument("--kind", choices=["shot", "image", "audio", "text"])
    s.add_argument("--channel")
    s.add_argument("--day", help="ISO 日期，默认今天")
    s.add_argument("--allow-non-commercial", action="store_true")
    s.set_defaults(func=_cmd_search)

    ins = sub.add_parser("inspect", help="库内统计")
    ins.add_argument("--db", default="vault.db")
    ins.add_argument("--brand-id")
    ins.set_defaults(func=_cmd_inspect)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

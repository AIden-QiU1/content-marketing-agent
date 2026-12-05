"""文本工具：中英混合分词。

中文没有空格分词，MVP 用「单字 + 二元组」保证召回；生产可换 jieba / BGE-M3 的 tokenizer。
"""

from __future__ import annotations

import re

_WORD = re.compile(r"[A-Za-z0-9_]+")
_CJK = re.compile(r"[\u4e00-\u9fff]")


def tokenize(text: str) -> list[str]:
    if not text:
        return []
    lowered = text.lower()
    tokens: list[str] = [m.group(0) for m in _WORD.finditer(lowered)]
    cjk = _CJK.findall(lowered)
    tokens.extend(cjk)
    tokens.extend(a + b for a, b in zip(cjk, cjk[1:]))
    return tokens


def bm25_scores(
    query: str, docs: dict[str, str], k1: float = 1.5, b: float = 0.75
) -> dict[str, float]:
    """Okapi BM25。docs: {doc_id: text}。返回 {doc_id: score}（只含命中词项的文档）。"""
    if not docs:
        return {}
    q_terms = set(tokenize(query))
    if not q_terms:
        return {}

    doc_tokens = {did: tokenize(text) for did, text in docs.items()}
    n_docs = len(doc_tokens)
    avgdl = sum(len(t) for t in doc_tokens.values()) / max(1, n_docs)

    df: dict[str, int] = {}
    for toks in doc_tokens.values():
        for term in set(toks) & q_terms:
            df[term] = df.get(term, 0) + 1

    scores: dict[str, float] = {}
    for did, toks in doc_tokens.items():
        if not toks:
            continue
        tf: dict[str, int] = {}
        for t in toks:
            if t in q_terms:
                tf[t] = tf.get(t, 0) + 1
        if not tf:
            continue
        dl = len(toks)
        s = 0.0
        for term, freq in tf.items():
            idf = _idf(n_docs, df.get(term, 0))
            denom = freq + k1 * (1 - b + b * dl / max(1.0, avgdl))
            s += idf * (freq * (k1 + 1)) / denom
        scores[did] = s
    return scores


def _idf(n_docs: int, df: int) -> float:
    import math

    return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))

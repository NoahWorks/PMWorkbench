"""中文按字分词：让 SQLite FTS5 支持中文任意子串搜索。

原理：FTS5 的 unicode61 分词器会把连续 CJK 字符当作一个整体 token，
导致"项目"搜不到"项目管理系统"。存入前把每个汉字拆成独立 token，
查询时同样处理，即可实现按字匹配（召回优先）。
"""

from __future__ import annotations


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def tokenize_cjk(text: str) -> str:
    """把文本切分为空格分隔的 token：汉字一字一词，英文/数字保持整词。"""
    if not text:
        return ""
    tokens: list[str] = []
    buf: list[str] = []
    for ch in text:
        if _is_cjk(ch):
            if buf:
                tokens.append("".join(buf))
                buf = []
            tokens.append(ch)
        elif ch.isalnum():
            buf.append(ch)
        else:
            if buf:
                tokens.append("".join(buf))
                buf = []
    if buf:
        tokens.append("".join(buf))
    return " ".join(t.lower() for t in tokens)


def build_match_expr(query: str) -> str:
    """把用户查询转为 FTS5 MATCH 表达式（token 间 AND）。

    每个 token 按前缀匹配：输入「wcf011」能命中「WCF0110」「WCF0111」，输入「catdraw」能命中扩展名。
    完整输入一个词时结果完全一样，只是少打几个字也能搜到。
    """
    tokenized = tokenize_cjk(query)
    if not tokenized:
        return ""
    return " AND ".join(f"{t}*" for t in tokenized.split())

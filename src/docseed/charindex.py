"""2 文字以下の語のための全文検索（chunks_chars）。docs/design/search.md 4.3、data-model.md 3.5。

chunks_fts（trigram）は 3 文字未満の語を探せない（「契約」「税」）。そこで、日本語の文字（ひらがな・カタカナ・
漢字など）を 1 文字ずつ空白で区切った本文を、FTS5 の unicode61（空白・記号で区切る）で別の表に入れる。
語は「その文字が並んでいる」フレーズ（"契 約"）で探す。英数字の並び（"PDF" "A4"）は 1 語のまま入るので、
英数字の 2 文字の語は単語として一致したときだけ当たる（"AI" は "OpenAI" には当たらない）。

本文の変換は SQL ではできないので、db.connect で関数 ds_split_chars を登録し、トリガーから呼ぶ。
この関数を変えたら、chunks_chars を作り直すマイグレーションを足すこと（入っている索引と合わなくなる）。
"""

from __future__ import annotations

import re

# 1 文字ずつ区切る文字: ひらがな・カタカナ（長音符を含む）・CJK 統合漢字（拡張 A・互換を含む）・々〆ヶ
_CJK = r"぀-ヿ㐀-䶿一-鿿豈-﫿々〆ヶ"
_CJK_CHAR = re.compile(f"([{_CJK}])")
_SPACES = re.compile(r"\s+")


def split_chars(text: str | None) -> str:
    """日本語の文字の前後に空白を入れる（英数字の並びはそのまま）。"""
    if not text:
        return ""
    return _SPACES.sub(" ", _CJK_CHAR.sub(r" \1 ", text)).strip()


def phrase(term: str) -> str | None:
    """語を chunks_chars で探す FTS5 のフレーズ（"契 約"）。区切ると何も残らない語（記号だけ）は None。"""
    body = split_chars(term)
    if not re.search(r"\w", body):
        return None
    return '"' + body.replace('"', '""') + '"'


def register(conn) -> None:
    conn.create_function("ds_split_chars", 1, split_chars, deterministic=True)

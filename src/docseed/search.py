"""ハイブリッド検索（意味検索 + キーワード検索、RRF で統合）。docs/design/search.md。"""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .i18n import N_, _
from .users import User

K_VEC = 200
K_VEC_MAX = 2000
K_KW = 200
RRF_K = 60
SEM_MIN = 0.80       # 意味検索だけでヒットしたチャンクの類似度の下限（ruri-v3-70m で実測して決定。設定で変更可）
SEM_BAND = 0.08      # 意味検索だけのヒットは、最上位の類似度からこの幅以内だけを残す
SEM_LOOSE_MIN = 0.75  # 「関連が弱い結果」に含める意味検索の類似度の下限（search.md 6.1。設定で変更可）
FILENAME_LIMIT = 200  # 「関連が弱い結果」でファイル名だけが一致する文書を探す上限
SNIPPET_LEN = 160
SNIPPETS_PER_DOC = 3
MAX_OFFSET = 500
MODES = ("hybrid", "semantic", "keyword")
FILTER_KEYS = ("type", "tag", "folder", "after", "before", "taken")
LIST_FILTERS = ("type", "tag", "folder", "after", "before", "taken")   # 検索語が無くても、これがあれば一覧を出す
_TOKEN = re.compile(r'-?"[^"]*"|\S+')
JA_CHAR = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


# ---------------------------------------------------------------------------
# クエリの解釈（search.md 2 章）
# ---------------------------------------------------------------------------

@dataclass
class ParsedQuery:
    raw: str
    semantic_text: str = ""
    terms: list[str] = field(default_factory=list)      # キーワード（AND）
    phrases: list[str] = field(default_factory=list)    # ダブルクォート（必須一致）
    excludes: list[str] = field(default_factory=list)   # -語（除外）
    filters: dict[str, str] = field(default_factory=dict)

    @property
    def positive(self) -> list[str]:
        return self.terms + self.phrases

    @property
    def empty(self) -> bool:
        return not self.semantic_text and not self.positive


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).strip()


def parse_query(q: str) -> ParsedQuery:
    pq = ParsedQuery(raw=q)
    sem: list[str] = []
    for tok in _TOKEN.findall(_norm(q)):
        m = re.fullmatch(r"(type|tag|folder|after|before|taken):(.+)", tok)
        if m:
            pq.filters[m.group(1)] = m.group(2).strip('"')
            continue
        if tok.startswith("-") and len(tok) > 1:
            t = tok[1:].strip('"')
            if t:
                pq.excludes.append(t)
            continue
        if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
            t = tok[1:-1].strip()
            if t:
                pq.phrases.append(t)
                sem.append(t)
            continue
        pq.terms.append(tok)
        sem.append(tok)
    pq.semantic_text = " ".join(sem)
    return pq


def fts_query(terms: list[str], excludes: list[str]) -> str | None:
    """3 文字以上の語だけで FTS5 の検索式を作る（利用者に FTS5 の構文を使わせない）。"""
    def quote(t: str) -> str:
        return '"' + t.replace('"', '""') + '"'
    pos = [quote(t) for t in terms if len(t) >= 3]
    if not pos:
        return None
    expr = " AND ".join(pos)
    for ex in excludes:
        if len(ex) >= 3:
            expr += " NOT " + quote(ex)
    return expr


def chars_query(terms: list[str], excludes: list[str], any_term: bool = False) -> str | None:
    """chunks_chars（日本語の文字を 1 文字ずつ区切った索引）の検索式。2 文字以下の語と、日本語を含む語を使う。

    3 文字以上の英数字だけの語は、部分一致の trigram（chunks_fts）に任せる（こちらは単語の一致になるため）。"""
    from .charindex import phrase
    use = [p for t in dict.fromkeys(terms) if len(t) < 3 or JA_CHAR.search(t) if (p := phrase(t))]
    if not use or not any(len(t) < 3 for t in terms):
        return None
    expr = (" OR " if any_term else " AND ").join(use)
    if not any_term:
        for ex in excludes:
            if (p := phrase(ex)):
                expr = f"({expr}) NOT {p}"
    return expr


def keyword_candidates(conn: sqlite3.Connection, terms: list[str], excludes: list[str],
                       any_term: bool = False) -> list[int]:
    """キーワードの候補チャンク（bm25 の順。chunks_chars で当たったものを先に）。

    すべての語を含むか（any_term なら、どれかを含むか）は、呼び出し側が本文で確かめる。"""
    out: list[int] = []
    cq = chars_query(terms, excludes, any_term)
    if cq:
        out += [r[0] for r in conn.execute(
            "SELECT rowid FROM chunks_chars WHERE chunks_chars MATCH ? ORDER BY bm25(chunks_chars) LIMIT ?",
            (cq, K_KW))]
    fq = fts_or_query(terms) if any_term else fts_query(terms, excludes)
    if fq:
        out += [r[0] for r in conn.execute(
            "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?", (fq, K_KW))]
    return list(dict.fromkeys(out))


def _ranks(ids: list[int]) -> dict[int, int]:
    return {c: i + 1 for i, c in enumerate(ids)}


def fts_or_query(terms: list[str]) -> str | None:
    """どれかの語（3 文字以上）を含むチャンクを探す FTS5 の検索式（関連が弱い結果の候補）。"""
    pos = ['"' + t.replace('"', '""') + '"' for t in dict.fromkeys(terms) if len(t) >= 3]
    return " OR ".join(pos) if pos else None


# ---------------------------------------------------------------------------
# 結果
# ---------------------------------------------------------------------------

@dataclass
class Snippet:
    chunk_id: int
    page_no: int | None
    html: str
    match: list[str]
    summary: bool = False      # 要約（LLM）のチャンクでヒットした


@dataclass
class Hit:
    document: dict[str, Any]
    score: float
    snippets: list[Snippet]
    match: list[str] = field(default_factory=list)   # 文書としての当たり方（"filename" など。関連が弱い結果だけ）
    terms_found: int | None = None                   # 検索語のうち、文書（本文・ファイル名）に含まれた数（同上）


@dataclass
class SearchResult:
    query: str
    mode: str
    total: int
    took_ms: int
    hits: list[Hit]
    notices: list[str]
    parsed: ParsedQuery
    more_total: int = 0        # 「関連が弱い結果」の件数（search.md 6.1）
    tier: str = "main"         # main（ふつうの結果）か loose（関連が弱い結果）


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------

def accessible_folders(conn: sqlite3.Connection, user: User) -> set[int]:
    rows = conn.execute(
        """
        WITH RECURSIVE acc(folder_id) AS (
          SELECT id FROM folders WHERE owner_id = :u AND deleted_at IS NULL
          UNION
          SELECT m.folder_id FROM folder_members m JOIN folders f ON f.id = m.folder_id
           WHERE m.user_id = :u AND f.deleted_at IS NULL
          UNION
          SELECT f.id FROM folders f JOIN acc a ON f.parent_id = a.folder_id WHERE f.deleted_at IS NULL
        )
        SELECT folder_id FROM acc
        """, {"u": user.id}).fetchall()
    return {r[0] for r in rows}


def _subtree(conn: sqlite3.Connection, folder_id: int) -> set[int]:
    rows = conn.execute(
        "WITH RECURSIVE s(id) AS (SELECT ? UNION SELECT f.id FROM folders f JOIN s ON f.parent_id = s.id"
        " WHERE f.deleted_at IS NULL) SELECT id FROM s", (folder_id,)).fetchall()
    return {r[0] for r in rows}


def _date(s: str) -> str | None:
    try:
        return dt.date.fromisoformat(s.replace("/", "-")).isoformat()
    except ValueError:
        return None


def _taken_bound(s: str, end: bool) -> str | None:
    """「2026」「2026-05」「2026-05-03」→ その期間の初日（end なら翌日）。"""
    s = s.strip().replace("/", "-")
    try:
        if re.fullmatch(r"\d{4}", s):
            y = int(s)
            return dt.date(y + 1 if end else y, 1, 1).isoformat()
        if re.fullmatch(r"\d{4}-\d{1,2}", s):
            y, m = (int(x) for x in s.split("-"))
            d = dt.date(y, m, 1)
            if end:
                d = dt.date(y + 1, 1, 1) if m == 12 else dt.date(y, m + 1, 1)
            return d.isoformat()
        d = dt.date.fromisoformat(s if len(s) == 10 else "-".join(f"{int(x):02d}" for x in s.split("-")))
        return (d + dt.timedelta(days=1) if end else d).isoformat()
    except ValueError:
        return None


def taken_range(v: str) -> tuple[str | None, str | None] | None:
    """taken: の値 → (この日以降, この日より前)。「2026-05」「2026-05-01..2026-05-10」「..2025」など。

    撮影日時は写真に記録された現地の日付で比べる（時差は見ない）。読めなければ None。
    """
    if ".." in v:
        a, _, b = v.partition("..")
        start = _taken_bound(a, False) if a.strip() else None
        end = _taken_bound(b, True) if b.strip() else None
        if (a.strip() and start is None) or (b.strip() and end is None) or (start is None and end is None):
            return None
        return start, end
    start, end = _taken_bound(v, False), _taken_bound(v, True)
    return (start, end) if start and end else None


def search(conn: sqlite3.Connection, user: User, q: str, *, mode: str = "hybrid", embedder=None,
           limit: int = 20, offset: int = 0, filters: dict[str, str] | None = None,
           embed_error: str | None = None, sem_min: float | None = None, loose: bool = False,
           sem_loose_min: float | None = None) -> SearchResult:
    """loose=True なら「関連が弱い結果」（ふつうの結果に入らなかった文書。search.md 6.1）を返す。

    どちらでも more_total に「関連が弱い結果」の件数が入る。"""
    from .web.helpers import kind_of  # 種類の判定は一覧の表示と同じ規則を使う

    t0 = time.perf_counter()
    pq = parse_query(q)
    pq.filters.update({k: v for k, v in (filters or {}).items() if v and k in FILTER_KEYS})
    mode = mode if mode in MODES else "hybrid"
    limit = max(1, min(limit, 100))
    offset = max(0, min(offset, MAX_OFFSET))
    notices: list[str] = []
    taken = None
    if "taken" in pq.filters:
        taken = taken_range(pq.filters["taken"])
        if taken is None:
            notices.append(_("taken: は 2026、2026-05、2026-05-03 か、2026-05-01..2026-05-10 のように指定してください"))
            pq.filters.pop("taken")
    if pq.empty:
        if any(k in pq.filters for k in LIST_FILTERS):
            return _filter_only(conn, user, q, pq, taken, limit, offset, notices, t0)
        return SearchResult(q, mode, 0, 0, [], notices, pq)

    use_sem = mode in ("hybrid", "semantic") and bool(pq.semantic_text)
    use_kw = mode in ("hybrid", "keyword")
    if use_sem and embedder is None:
        use_sem = False
        notices.append(_("意味検索は使えないため、キーワードだけで検索しました（{error}）", error=_(embed_error))
                       if embed_error else _("意味検索は使えないため、キーワードだけで検索しました"))
        use_kw = True

    # ---- 絞り込みの準備 ----------------------------------------------------
    allowed = accessible_folders(conn, user)
    if "folder" in pq.filters:
        try:
            fid = int(pq.filters["folder"])
            allowed &= _subtree(conn, fid) if fid in allowed else set()
        except ValueError:
            notices.append(_("folder: にはフォルダの番号を指定してください"))
    after = _date(pq.filters["after"]) if "after" in pq.filters else None
    before = _date(pq.filters["before"]) if "before" in pq.filters else None
    if before:
        before = (dt.date.fromisoformat(before) + dt.timedelta(days=1)).isoformat()  # その日を含める

    # ---- (A) 意味検索 ------------------------------------------------------
    sem_rank: dict[int, int] = {}
    sem_sim: dict[int, float] = {}
    qvec = embedder.embed_query(pq.semantic_text) if use_sem else None

    # ---- (B) キーワード検索 ------------------------------------------------
    # キーワードの候補（3 文字以上は trigram の chunks_fts、2 文字以下を含むときは chunks_chars も。4.2・4.3）
    kw_rank = _ranks(keyword_candidates(conn, pq.positive, pq.excludes)) if use_kw else {}
    # 関連が弱い結果の候補: どれかの語を含むチャンク（語が 2 つ以上のときだけ。1 つなら上と同じ）
    kw_or_rank = _ranks(keyword_candidates(conn, pq.positive, [], any_term=True)) \
        if use_kw and len(pq.positive) > 1 else {}

    k = K_VEC
    while True:
        if qvec is not None:
            rows = conn.execute(
                "SELECT rowid, distance FROM chunk_vectors WHERE embedding MATCH ? AND k = ?",
                (np.asarray(qvec, dtype=np.float32).tobytes(), k)).fetchall()
            sem_rank = {r[0]: i + 1 for i, r in enumerate(rows)}
            sem_sim = {r[0]: 1.0 - r[1] for r in rows}
        cand = set(sem_rank) | set(kw_rank) | set(kw_or_rank)
        docs, chunk_docs, texts = _resolve(conn, cand, allowed, after, before, pq, kind_of, taken)
        # 本文で条件を確かめる: 除外語を含まない・ダブルクォートの語を含む（必須）
        # キーワードのヒット = すべての語を含むチャンク（3 文字以上は FTS、2 文字以下は本文で照合）
        valid: set[int] = set()
        kw_hits: set[int] = set()
        for cid, text in texts.items():
            low = text.lower()
            if any(ex.lower() in low for ex in pq.excludes):
                continue
            if any(ph.lower() not in low for ph in pq.phrases):
                continue
            valid.add(cid)
            if use_kw and pq.positive and all(t.lower() in low for t in pq.positive):
                kw_hits.add(cid)
        # キーワード側の順位: FTS の順位、続いて意味検索の候補の中で見つかったものを意味検索の順に
        extra = sorted((c for c in kw_hits if c not in kw_rank), key=lambda c: sem_rank.get(c, 10 ** 9))
        ranked = [c for c in sorted(kw_rank, key=kw_rank.get) if c in kw_hits] + extra
        kw_final = {c: i + 1 for i, c in enumerate(ranked)}
        # 意味検索だけのヒットは、類似度が低いものを落とす
        top = max((sem_sim[c] for c in valid if c in sem_sim), default=0.0)
        floor = SEM_MIN if sem_min is None else sem_min
        sem_ok = {c for c in valid if c in sem_sim and sem_sim[c] >= max(floor, top - SEM_BAND)}
        if mode == "keyword":
            keep = set(kw_final)
        elif mode == "semantic":
            keep = sem_ok
        else:
            keep = set(kw_final) | sem_ok
        n_docs = len({d for c in keep for d in chunk_docs.get(c, [])})
        if qvec is None or n_docs >= offset + limit or len(sem_rank) < k or k >= K_VEC_MAX:
            break
        k *= 2  # 権限・絞り込みで減りすぎたので取り直す（search.md 4.1）

    # ---- RRF で統合し、文書単位にまとめる（search.md 6 章） ---------------
    w_kw = 1.5 if pq.phrases else 1.0
    chunk_score: dict[int, float] = {}
    for c in keep:
        s = 0.0
        if c in sem_rank and mode != "keyword":
            s += 1.0 / (RRF_K + sem_rank[c])
        if c in kw_final and mode != "semantic":
            s += w_kw / (RRF_K + kw_final[c])
        chunk_score[c] = s
    per_doc: dict[int, list[int]] = {}
    for c in keep:
        for d in chunk_docs.get(c, []):
            per_doc.setdefault(d, []).append(c)
    scored = []
    for d, cs in per_doc.items():
        cs.sort(key=lambda c: -chunk_score[c])
        s = chunk_score[cs[0]] + 0.1 * sum(chunk_score[c] for c in cs[1:])
        name = docs[d]["filename"].lower()
        if any(t.lower() in name for t in pq.positive):
            s += 1.0 / RRF_K
        scored.append((s, d, cs))
    scored.sort(key=lambda x: (-x[0], x[1]))

    # ---- 関連が弱い結果（search.md 6.1） -----------------------------------
    terms = list(dict.fromkeys(t.lower() for t in pq.positive))
    found = {c: {t for t in terms if t in texts[c].lower()} for c in valid}
    lfloor = min(floor, SEM_LOOSE_MIN if sem_loose_min is None else sem_loose_min)
    loose_sem = {c for c in valid if c in sem_sim and sem_sim[c] >= lfloor} if mode != "keyword" else set()
    loose_kw = {c for c in valid if found[c]} if use_kw and terms else set()
    loose_chunks = (loose_sem | loose_kw) - keep
    sem_l = {c: i + 1 for i, c in enumerate(sorted(loose_sem - keep, key=lambda c: -sem_sim[c]))}
    kw_l = {c: i + 1 for i, c in enumerate(sorted(
        loose_kw - keep, key=lambda c: (-len(found[c]), kw_or_rank.get(c, kw_rank.get(c, 10 ** 9)),
                                        sem_rank.get(c, 10 ** 9))))}
    loose_score: dict[int, float] = {}
    for c in loose_chunks:
        sc = 1.0 / (RRF_K + sem_l[c]) if c in sem_l else 0.0
        if c in kw_l:   # 含む語が少ないほど低くする
            sc += w_kw / (RRF_K + kw_l[c]) * len(found[c]) / len(terms)
        loose_score[c] = sc
    strict_docs = set(per_doc)
    loose_doc: dict[int, list[int]] = {}
    for c in loose_chunks:
        for d in chunk_docs.get(c, []):
            if d not in strict_docs:
                loose_doc.setdefault(d, []).append(c)
    # ファイル名にどれかの語を含む文書（中の文字が無い・まだ読み取っていない文書も、名前で見つける）
    if use_kw and terms:
        for d, row in _filename_docs(conn, terms, allowed, after, before, pq, kind_of, taken).items():
            if d not in strict_docs:
                docs.setdefault(d, row)
                loose_doc.setdefault(d, [])
    loose_scored = []
    for d, cs in loose_doc.items():
        cs.sort(key=lambda c: -loose_score[c])
        sc = (loose_score[cs[0]] + 0.1 * sum(loose_score[c] for c in cs[1:])) if cs else 0.0
        name = docs[d]["filename"].lower()
        in_name = {t for t in terms if t in name}
        have = in_name.union(*(found[c] for c in cs)) if cs else in_name
        if terms:
            sc += len(have) / len(terms) / RRF_K   # 文書のどこかに含む語が多いほど上げる
        if in_name:
            sc += 1.0 / RRF_K
        loose_scored.append((sc, d, cs, have, bool(in_name)))
    loose_scored.sort(key=lambda x: (-x[0], x[1]))

    marks = pq.positive or pq.semantic_text.split()
    hits = []
    if not loose:
        for sc, d, cs in scored[offset:offset + limit]:
            snippets = []
            for c in cs[:SNIPPETS_PER_DOC]:
                match = []
                if c in kw_final:
                    match.append("keyword")
                if c in sem_rank and c not in kw_final:
                    match.append("semantic")
                snippets.append(_snippet(conn, c, texts[c], marks, match))
            hits.append(Hit(docs[d], round(sc, 5), snippets))
    else:
        for sc, d, cs, have, in_name in loose_scored[offset:offset + limit]:
            snippets = []
            for c in cs[:SNIPPETS_PER_DOC]:
                match = []
                if terms and len(found[c]) == len(terms):
                    match.append("keyword")
                elif found[c]:
                    match.append("partial")
                if c in sem_sim and "keyword" not in match:
                    match.append("semantic")
                snippets.append(_snippet(conn, c, texts[c], marks, match))
            hits.append(Hit(docs[d], round(sc, 5), snippets, ["filename"] if in_name else [],
                            len(have) if terms else None))
    took = int((time.perf_counter() - t0) * 1000)
    total = len(loose_scored) if loose else len(scored)
    return SearchResult(q, mode, total, took, hits, notices, pq, more_total=len(loose_scored),
                        tier="loose" if loose else "main")


def _snippet(conn: sqlite3.Connection, chunk_id: int, text: str, marks: list[str], match: list[str]) -> Snippet:
    page_no, source = chunk_place(conn, chunk_id)
    return Snippet(chunk_id, page_no, make_snippet(text, marks), match, source == "summary")


def chunk_place(conn: sqlite3.Connection, chunk_id: int) -> tuple[int | None, str]:
    """(ページ番号, 本文か要約か)。"""
    r = conn.execute("SELECT page_no, source FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
    return (r[0], r[1]) if r else (None, "body")


def _doc_dict(r: sqlite3.Row) -> dict:
    return {"id": r["id"], "filename": r["filename"], "kind": r["kind"], "folder_id": r["folder_id"],
            "mime_type": r["mime_type"], "size_bytes": r["size_bytes"], "status": r["status"],
            "updated_at": r["updated_at"], "created_at": r["created_at"], "taken_at": r["taken_at"]}


def _taken_ok(taken_at: str | None, taken: tuple[str | None, str | None] | None) -> bool:
    if taken is None:
        return True
    if not taken_at:
        return False
    day = taken_at[:10]
    return (taken[0] is None or day >= taken[0]) and (taken[1] is None or day < taken[1])


def _filter_only(conn: sqlite3.Connection, user: User, q: str, pq: ParsedQuery, taken, limit: int, offset: int,
                 notices: list[str], t0: float) -> SearchResult:
    """検索語が無く絞り込みだけのとき: 条件に合う文書を並べる（撮影日で絞ったら撮影日の新しい順、ほかは更新日順）。

    文字の無い写真（チャンクが無い）も撮影日で探せるように、索引を通さず文書から選ぶ。
    """
    from .web.helpers import kind_of
    allowed = accessible_folders(conn, user)
    if "folder" in pq.filters:
        try:
            fid = int(pq.filters["folder"])
            allowed &= _subtree(conn, fid) if fid in allowed else set()
        except ValueError:
            notices.append(_("folder: にはフォルダの番号を指定してください"))
            allowed = set()
    after = _date(pq.filters["after"]) if "after" in pq.filters else None
    before = _date(pq.filters["before"]) if "before" in pq.filters else None
    if before:
        before = (dt.date.fromisoformat(before) + dt.timedelta(days=1)).isoformat()
    sql = ("SELECT d.id, d.filename, d.kind, d.folder_id, d.updated_at, d.created_at, b.mime_type, b.size_bytes,"
           " b.status, json_extract(b.image_meta, '$.taken_at') AS taken_at"
           " FROM documents d JOIN blobs b ON b.id = d.blob_id"
           " WHERE d.deleted_at IS NULL AND d.folder_id IN (SELECT value FROM json_each(?))")
    args: list[Any] = [json.dumps(sorted(allowed))]
    if after:
        sql += " AND d.updated_at >= ?"
        args.append(after)
    if before:
        sql += " AND d.updated_at < ?"
        args.append(before)
    if taken:
        sql += " AND taken_at IS NOT NULL"
        if taken[0]:
            sql += " AND substr(taken_at, 1, 10) >= ?"
            args.append(taken[0])
        if taken[1]:
            sql += " AND substr(taken_at, 1, 10) < ?"
            args.append(taken[1])
    if pq.filters.get("tag"):
        sql += (" AND d.id IN (SELECT dt.document_id FROM document_tags dt JOIN tags t ON t.id = dt.tag_id"
                " WHERE t.name = ?)")
        args.append(pq.filters["tag"])
    sql += " ORDER BY taken_at DESC, d.id DESC" if taken else " ORDER BY d.updated_at DESC, d.id DESC"
    want_type = pq.filters.get("type")
    rows = [r for r in conn.execute(sql, args)
            if not want_type or kind_of(r["mime_type"], r["filename"], r["kind"]) == want_type]
    hits = [Hit(_doc_dict(r), 0.0, []) for r in rows[offset:offset + limit]]
    took = int((time.perf_counter() - t0) * 1000)
    return SearchResult(q, "filter", len(rows), took, hits, notices, pq)


def _resolve(conn, cand: set[int], allowed: set[int], after, before, pq: ParsedQuery, kind_of, taken=None):
    """候補チャンク → 見られる文書。(文書の辞書, チャンク→文書 ID の一覧, チャンク本文) を返す。"""
    if not cand or not allowed:
        return {}, {}, {}
    ids = list(cand)
    rows = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        rows += conn.execute(
            f"SELECT c.id AS chunk_id, c.text, d.id, d.filename, d.kind, d.folder_id, d.updated_at, d.created_at,"
            f" b.mime_type, b.size_bytes, b.status, json_extract(b.image_meta, '$.taken_at') AS taken_at"
            f" FROM chunks c JOIN documents d ON d.blob_id = c.blob_id AND d.deleted_at IS NULL"
            # 手で直した要約のチャンクはその文書だけ。手で直した（消した）文書は、自動の要約では当てない
            f" AND (c.document_id IS NULL OR c.document_id = d.id)"
            f" AND NOT (c.source = 'summary' AND c.document_id IS NULL"
            f"          AND d.id IN (SELECT document_id FROM document_summaries))"
            f" JOIN blobs b ON b.id = c.blob_id WHERE c.id IN ({','.join('?' * len(part))})", part).fetchall()
    ok = _row_filter(conn, allowed, after, before, pq, kind_of, taken)
    docs: dict[int, dict] = {}
    chunk_docs: dict[int, list[int]] = {}
    texts: dict[int, str] = {}
    for r in rows:
        if not ok(r):
            continue
        docs[r["id"]] = _doc_dict(r)
        chunk_docs.setdefault(r["chunk_id"], []).append(r["id"])
        texts[r["chunk_id"]] = r["text"]
    return docs, chunk_docs, texts


def _row_filter(conn, allowed: set[int], after, before, pq: ParsedQuery, kind_of, taken):
    """文書の行が、権限・更新日・タグ・種類・撮影日の絞り込みに合うかを返す関数。"""
    tag = pq.filters.get("tag")
    tagged: set[int] | None = None
    if tag:
        tagged = {r[0] for r in conn.execute(
            "SELECT dt.document_id FROM document_tags dt JOIN tags t ON t.id = dt.tag_id WHERE t.name = ?", (tag,))}
    want_type = pq.filters.get("type")

    def ok(r) -> bool:
        return (r["folder_id"] in allowed
                and not (after and r["updated_at"] < after)
                and not (before and r["updated_at"] >= before)
                and (tagged is None or r["id"] in tagged)
                and not (want_type and kind_of(r["mime_type"], r["filename"], r["kind"]) != want_type)
                and _taken_ok(r["taken_at"], taken))
    return ok


def _filename_docs(conn, terms: list[str], allowed: set[int], after, before, pq: ParsedQuery, kind_of,
                   taken) -> dict[int, dict]:
    """ファイル名にどれかの語を含む文書（新しい順に FILENAME_LIMIT 件まで）。

    除外語を名前に含むもの・ダブルクォートの語を名前に含まないものは除く（本文は確かめられないため）。"""
    if not allowed or not terms:
        return {}
    rows = conn.execute(
        "SELECT d.id, d.filename, d.kind, d.folder_id, d.updated_at, d.created_at, b.mime_type, b.size_bytes,"
        " b.status, json_extract(b.image_meta, '$.taken_at') AS taken_at"
        " FROM documents d JOIN blobs b ON b.id = d.blob_id"
        " WHERE d.deleted_at IS NULL AND d.folder_id IN (SELECT value FROM json_each(?))"
        f" AND ({' OR '.join(['instr(lower(d.filename), ?) > 0'] * len(terms))})"
        " ORDER BY d.updated_at DESC, d.id DESC LIMIT ?",
        [json.dumps(sorted(allowed)), *terms, FILENAME_LIMIT]).fetchall()
    ok = _row_filter(conn, allowed, after, before, pq, kind_of, taken)
    out = {}
    for r in rows:
        name = r["filename"].lower()
        if any(ex.lower() in name for ex in pq.excludes) or any(ph.lower() not in name for ph in pq.phrases):
            continue
        if ok(r):
            out[r["id"]] = _doc_dict(r)
    return out


def make_snippet(text: str, terms: list[str]) -> str:
    """検索語の付近を SNIPPET_LEN 文字ほど切り出し、HTML エスケープしてから語を <mark> で囲む。"""
    flat = re.sub(r"\s+", " ", text).strip()
    low = flat.lower()
    pos = min((p for p in (low.find(t.lower()) for t in terms if t) if p >= 0), default=-1)
    start = max(0, pos - SNIPPET_LEN // 3) if pos >= 0 else 0
    piece = flat[start:start + SNIPPET_LEN]
    prefix = "…" if start > 0 else ""
    suffix = "…" if start + SNIPPET_LEN < len(flat) else ""
    out = html.escape(piece)
    for t in sorted({t for t in terms if t}, key=len, reverse=True):
        esc = html.escape(t)
        out = re.sub(re.escape(esc), lambda m: f"<mark>{m.group(0)}</mark>", out, flags=re.IGNORECASE)
    out = re.sub(r"<mark>(<mark>)+", "<mark>", re.sub(r"(</mark>)+</mark>", "</mark>", out))
    return html.escape(prefix) + out + html.escape(suffix)


# ---------------------------------------------------------------------------
# クエリの埋め込み（api プロセスで 1 つだけ持つ）
# ---------------------------------------------------------------------------

class QueryEmbedder:
    """検索クエリの埋め込み。モデルは最初の検索で読み込み、同じクエリは LRU で使い回す。"""

    def __init__(self, models_dir, model_name: str, threads: int = 1, cache_size: int = 256):
        import threading
        from collections import OrderedDict
        self._args = (models_dir, model_name, threads)
        self._model = None
        self._error: str | None = None
        self._failed_at = 0.0
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._size = cache_size

    def get(self):
        """(埋め込み器 or None, 使えない理由)。"""
        with self._lock:
            # 失敗しても 60 秒たてば読み込みを試し直す（後からモデルを取得した場合に再起動を不要にする）
            if self._model is None and (self._error is None or time.monotonic() - self._failed_at > 60):
                from .pipeline.embed import OnnxEmbedder
                try:
                    self._model = OnnxEmbedder(*self._args[:2], threads=self._args[2])
                    self._error = None
                except Exception as e:  # noqa: BLE001 - モデルが無い等。キーワード検索だけで続ける
                    self._error = N_("埋め込みモデルが読み込めません") if "fetch-models" in str(e) else str(e)[:200]
                    self._failed_at = time.monotonic()
            return (self if self._model is not None else None), self._error

    def embed_query(self, text: str) -> np.ndarray:
        with self._lock:
            v = self._cache.get(text)
            if v is not None:
                self._cache.move_to_end(text)
                return v
            v = self._model.embed_query(text)
            self._cache[text] = v
            if len(self._cache) > self._size:
                self._cache.popitem(last=False)
            return v

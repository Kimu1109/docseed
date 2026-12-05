"""2 文字以下の語の索引（chunks_chars。docs/design/search.md 4.3、data-model.md 3.5）。"""

from docseed import charindex
from docseed.search import chars_query

from .test_search import indexed, names  # noqa: F401 - indexed はフィクスチャ


def test_split_chars_and_phrase():
    assert charindex.split_chars("請求書のA4用紙") == "請 求 書 の A4 用 紙"
    assert charindex.split_chars("コーヒー々") == "コ ー ヒ ー 々"
    assert charindex.split_chars("  PDF\n\n形式 ") == "PDF 形 式"
    assert charindex.split_chars("") == ""
    assert charindex.phrase("契約") == '"契 約"'
    assert charindex.phrase('a"b') == '"a""b"'
    assert charindex.phrase("・・") is None


def test_chars_query():
    assert chars_query(["請求書", "振込先"], []) is None          # 3 文字以上だけなら trigram に任せる
    assert chars_query(["契約", "invoice"], []) == '"契 約"'      # 英数字の長い語は入れない
    assert chars_query(["契約", "期間満了"], ["下書き"]) == '("契 約" AND "期 間 満 了") NOT "下 書 き"'
    assert chars_query(["税", "AI"], [], any_term=True) == '"税" OR "AI"'


def test_two_char_terms_anywhere(indexed):  # noqa: F811
    alice, _ = indexed
    # 意味検索を使わなくても（キーワード）、2 文字の語で本文のどこからでも見つかる
    assert names(alice.get("/api/v1/search", params={"q": "契約", "mode": "keyword"})) == ["契約書.txt"]
    assert names(alice.get("/api/v1/search", params={"q": "会議", "mode": "keyword"})) == ["会議メモ.txt"]
    # 2 文字の語と長い語を組み合わせる（すべてを含む部分だけ）
    assert names(alice.get("/api/v1/search", params={"q": "契約 自動更新", "mode": "keyword"})) == ["契約書.txt"]
    assert names(alice.get("/api/v1/search", params={"q": "契約 振込先", "mode": "keyword"})) == []
    # 除外語
    assert names(alice.get("/api/v1/search", params={"q": "会議 -下書き", "mode": "keyword"})) == []
    # 本文に無い 2 文字の語は当たらない
    assert names(alice.get("/api/v1/search", params={"q": "賃貸", "mode": "keyword"})) == []


def test_index_follows_chunks(indexed, conn):  # noqa: F811
    alice, ids = indexed
    n_chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    assert n_chunks and conn.execute("SELECT count(*) FROM chunks_chars").fetchone()[0] == n_chunks
    cid, text = conn.execute("SELECT id, text FROM chunks LIMIT 1").fetchone()
    stored = conn.execute("SELECT text FROM chunks_chars WHERE rowid = ?", (cid,)).fetchone()[0]
    assert stored == charindex.split_chars(text)
    # 文書をゴミ箱から完全に削除すると、索引からも消える
    did = ids["契約書.txt"]
    assert alice.delete(f"/api/v1/documents/{did}").status_code == 204
    assert alice.delete(f"/api/v1/trash/document/{did}").status_code == 204
    left = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    assert left < n_chunks and conn.execute("SELECT count(*) FROM chunks_chars").fetchone()[0] == left


def test_migration_fills_existing_chunks(tmp_path):
    """0014 は、それまでにあったチャンクも索引に入れる。"""
    from docseed import db
    conn = db.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    for version, _name, sql in db._migrations():
        if version >= 14:
            break
        conn.executescript("BEGIN;\n" + sql + f"\nINSERT INTO schema_migrations VALUES ({version}, 'x');\nCOMMIT;")
    conn.execute("INSERT INTO blobs(sha256, size_bytes, mime_type, storage_path, status, created_at, updated_at)"
                 " VALUES ('a', 1, 'text/plain', 'a', 'ready', 'x', 'x')")
    conn.execute("INSERT INTO chunks(blob_id, page_no, seq, char_start, char_end, text)"
                 " VALUES (1, 1, 0, 0, 5, '契約の期間')")
    assert "0014_chars_index.sql" in db.migrate(conn)
    rows = conn.execute("SELECT rowid FROM chunks_chars WHERE chunks_chars MATCH ?", ('"契 約"',)).fetchall()
    assert [r[0] for r in rows] == [1]

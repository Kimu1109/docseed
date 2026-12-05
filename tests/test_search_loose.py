"""検索の「関連が弱い結果」（docs/design/search.md 6.1）。"""

from docseed.db import Tx, now

from .test_search import indexed, names  # noqa: F401 - indexed はフィクスチャ


def _search(client, **params):
    return client.get("/api/v1/search", params=params).json()


def test_partial_terms_go_to_loose_tier(indexed):  # noqa: F811
    alice, _ = indexed
    # 「振込先」と「バックアップ」を両方含む部分は無い: ふつうの結果には出ず、関連が弱い結果に出る
    main = _search(alice, q="振込先 バックアップ", mode="keyword")
    assert main["total"] == 0 and main["tier"] == "main" and main["more_total"] == 2
    loose = _search(alice, q="振込先 バックアップ", mode="keyword", loose="true")
    assert loose["tier"] == "loose" and loose["total"] == 2
    assert sorted(x["document"]["filename"] for x in loose["results"]) == ["会議メモ.txt", "請求書_A社.txt"]
    r = loose["results"][0]
    assert r["terms_found"] == 1 and r["snippets"][0]["match"] == ["partial"]


def test_loose_excludes_main_results(indexed):  # noqa: F811
    alice, _ = indexed
    main = _search(alice, q="会議 フォルダ", mode="keyword")
    assert names_of(main) == ["会議メモ.txt"]
    loose = _search(alice, q="会議 フォルダ", mode="keyword", loose="true")
    assert "会議メモ.txt" not in names_of(loose)


def test_loose_respects_excludes_and_phrases(indexed):  # noqa: F811
    alice, _ = indexed
    loose = _search(alice, q="振込先 バックアップ -下書き", mode="keyword", loose="true")
    assert names_of(loose) == ["請求書_A社.txt"]          # 会議メモ は「下書き」を含む
    loose = _search(alice, q='"振込先" バックアップ', mode="keyword", loose="true")
    assert "会議メモ.txt" not in names_of(loose)          # 必ず含む語は、関連が弱い結果でも必ず含む


def test_filename_only_match(indexed):  # noqa: F811
    alice, _ = indexed
    # 中の文字を取り出せない（保存のみの）ファイルも、名前で見つかる
    alice.upload(alice.root, {"見積書_2026.bin": b"\x00\x01\x02binary"})
    main = _search(alice, q="見積書")
    assert names_of(main) == [] and main["more_total"] == 1
    loose = _search(alice, q="見積書", loose="true")
    [r] = loose["results"]
    assert r["document"]["filename"] == "見積書_2026.bin" and r["match"] == ["filename"] and r["snippets"] == []
    # 除外語を名前に含むものは出さない
    assert _search(alice, q="見積書 -2026", loose="true")["total"] == 0


def test_loose_access_control(indexed, login, conn, users):  # noqa: F811
    alice, _ = indexed
    bob = login("bob")
    assert _search(bob, q="振込先 バックアップ", mode="keyword", loose="true")["total"] == 0
    with Tx(conn):
        conn.execute("INSERT INTO folder_members VALUES (?, ?, 'viewer', ?, ?)",
                     (alice.root, users["bob"].id, users["alice"].id, now()))
    assert _search(bob, q="振込先 バックアップ", mode="keyword", loose="true")["total"] == 2


def test_search_page_shows_loose_button_and_fragment(indexed):  # noqa: F811
    alice, _ = indexed
    page = alice.get("/search", params={"q": "振込先 バックアップ", "mode": "keyword"}).text
    assert "関連が弱い結果も表示（2 件）" in page and 'hx-trigger="load"' in page   # ふつうの結果が無ければすぐ出す
    frag = alice.get("/x/search/more", params={"q": "振込先 バックアップ", "mode": "keyword"}).text
    assert "関連が弱いかもしれない結果" in frag and "請求書_A社.txt" in frag and "会議メモ.txt" in frag
    assert "1 / 2 語を含む" in frag and "一部の語" in frag
    # ふつうの結果があるときは、押したときだけ出す
    page = alice.get("/search", params={"q": "振込先", "mode": "keyword"}).text
    assert 'hx-trigger="load"' not in page


def test_loose_more_button_pages(indexed):  # noqa: F811
    alice, _ = indexed
    for i in range(23):
        alice.upload(alice.root, {f"見積書_{i:02d}.bin": f"\x00{i}".encode()})
    frag = alice.get("/x/search/more", params={"q": "見積書"}).text
    assert frag.count('class="result"') == 20 and "さらに表示" in frag and "page=2" in frag
    frag2 = alice.get("/x/search/more", params={"q": "見積書", "page": 2}).text
    assert frag2.count('class="result"') == 3 and "さらに表示" not in frag2 and "loose-list" not in frag2


def names_of(r: dict) -> list[str]:
    return [x["document"]["filename"] for x in r["results"]]

"""テキストファイルを作る・書き換える（docs/design/ui.md S13、api.md 3.3）。"""

import re

from docseed import texts as tx


def _create(client, filename: str, content: str = "", **kw):
    return client.post("/api/v1/texts", json={"folder_id": client.root, "filename": filename, "content": content,
                                              **kw})


def _form_csrf(client, url: str) -> str:
    html = client.get(url).text
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_new_text_name():
    assert tx.new_text_name("メモ") == "メモ.md"
    assert tx.new_text_name("メモ", "txt") == "メモ.txt"
    assert tx.new_text_name("data.csv") == "data.csv"
    assert tx.new_text_name("報告.v2") == "報告.v2.md"
    assert tx.new_text_name("README.MD", "txt") == "README.MD"


def test_api_create_and_save_keeps_versions(login):
    alice = login("alice")
    r = _create(alice, "メモ", "# 見出し\n本文\n")
    assert r.status_code == 201, r.text
    doc = r.json()
    assert doc["filename"] == "メモ.md" and doc["mime_type"] == "text/markdown"
    assert alice.get(f"/api/v1/documents/{doc['id']}/content").content == "# 見出し\n本文\n".encode()
    r = alice.put(f"/api/v1/documents/{doc['id']}/content", json={"content": "# 見出し\n直した\n",
                                                                  "base_sha256": doc["sha256"]})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True
    assert alice.get(f"/api/v1/documents/{doc['id']}/content").content == "# 見出し\n直した\n".encode()
    [v] = alice.get(f"/api/v1/documents/{doc['id']}/versions").json()["versions"]
    assert alice.get(f"/api/v1/documents/{doc['id']}/versions/{v['id']}/content").content == \
        "# 見出し\n本文\n".encode()
    # 同じ中身なら版は増えない
    new_sha = r.json()["document"]["sha256"]
    r = alice.put(f"/api/v1/documents/{doc['id']}/content", json={"content": "# 見出し\n直した\n",
                                                                  "base_sha256": new_sha})
    assert r.json()["changed"] is False
    assert len(alice.get(f"/api/v1/documents/{doc['id']}/versions").json()["versions"]) == 1


def test_create_does_not_overwrite(login):
    alice = login("alice")
    assert _create(alice, "a.txt").status_code == 201
    r = _create(alice, "a.txt", "x")
    assert r.status_code == 409 and r.json()["code"] == "name_conflict"


def test_content_that_looks_like_pdf_stays_text(login):
    alice = login("alice")
    doc = _create(alice, "note.txt", "%PDF-1.4 ではない").json()
    assert doc["mime_type"] == "text/plain"
    r = alice.put(f"/api/v1/documents/{doc['id']}/content", json={"content": "%PDF-1.7 やはり違う"})
    assert r.status_code == 200 and r.json()["document"]["mime_type"] == "text/plain"


def test_conflict_when_changed_meanwhile(login):
    alice = login("alice")
    doc = _create(alice, "a.md", "one").json()
    alice.put(f"/api/v1/documents/{doc['id']}/content", json={"content": "two", "base_sha256": doc["sha256"]})
    r = alice.put(f"/api/v1/documents/{doc['id']}/content", json={"content": "three", "base_sha256": doc["sha256"]})
    assert r.status_code == 409 and r.json()["code"] == "edit_conflict"
    assert alice.get(f"/api/v1/documents/{doc['id']}/content").content == b"two"


def test_keeps_crlf_and_bom(login, conn, app):
    alice = login("alice")
    body = b"\xef\xbb\xbfa\r\nb\r\n"
    did = alice.upload(alice.root, {"win.txt": body}).json()["results"][0]["document"]["id"]
    from docseed import documents as dm
    from docseed.users import get_user
    d = dm.get_document(conn, get_user(conn, alice.user["id"]), did)
    assert tx.read_text(app.state.store, d) == "a\nb\n"
    r = alice.put(f"/api/v1/documents/{did}/content", json={"content": "a\nb\nc\n"})
    assert r.status_code == 200, r.text
    assert alice.get(f"/api/v1/documents/{did}/content").content == b"\xef\xbb\xbfa\r\nb\r\nc\r\n"


def test_not_editable(login):
    alice = login("alice")
    pdf = alice.upload(alice.root, {"a.pdf": b"%PDF-1.4\n%%EOF"}).json()["results"][0]["document"]
    r = alice.put(f"/api/v1/documents/{pdf['id']}/content", json={"content": "x"})
    assert r.status_code == 422
    html = alice.upload(alice.root, {"a.html": b"<p>x</p>"}).json()["results"][0]["document"]
    assert alice.put(f"/api/v1/documents/{html['id']}/content", json={"content": "x"}).status_code == 422
    sjis = alice.upload(alice.root, {"s.txt": "日本語".encode("shift_jis")}).json()["results"][0]["document"]
    assert alice.get(f"/d/{sjis['id']}/edit").status_code == 422
    big = _create(alice, "big.txt", "あ" * (tx.EDIT_MAX_BYTES // 3 + 1))
    assert big.status_code == 413


def test_viewer_cannot_edit(login):
    alice, bob = login("alice"), login("bob")
    doc = _create(alice, "a.md", "one").json()
    alice.put(f"/api/v1/folders/{alice.root}/members/{bob.user['id']}", json={"role": "viewer"})
    assert bob.get(f"/api/v1/documents/{doc['id']}/content").status_code == 200
    assert bob.put(f"/api/v1/documents/{doc['id']}/content", json={"content": "x"}).status_code == 403
    assert bob.get(f"/d/{doc['id']}/edit").status_code == 403
    assert "/edit" not in bob.get(f"/d/{doc['id']}").text


def test_screens_create_edit_and_save(login, conn):
    alice = login("alice")
    token = _form_csrf(alice, f"/f/{alice.root}")
    assert "新しいテキスト" in alice.get(f"/f/{alice.root}").text
    r = alice.http.post(f"/f/{alice.root}/texts", data={"name": "議事録", "kind": "md", "csrf_token": token},
                        follow_redirects=False)
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    m = re.match(r"/d/(\d+)/edit", loc)
    assert m, loc
    did = int(m.group(1))
    page = alice.get(loc)
    assert page.status_code == 200 and "議事録.md" in page.text and "data-text-edit" in page.text
    base = re.search(r'name="base_sha256" value="([0-9a-f]+)"', page.text).group(1)
    r = alice.http.post(f"/d/{did}/edit", data={"content": "# 議事録\r\n- 決めたこと\r\n", "base_sha256": base,
                                                "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("done=text_saved")
    assert alice.get(f"/api/v1/documents/{did}/content").content == "# 議事録\n- 決めたこと\n".encode()
    doc_page = alice.get(f"/d/{did}").text
    assert f"/d/{did}/edit" in doc_page
    assert conn.execute("SELECT count(*) FROM audit_log WHERE action = 'text_edit'").fetchone()[0] == 1
    # 開いた後に別の画面で変わっていたら、書いた中身を残したまま同じ画面に戻す
    r = alice.http.post(f"/d/{did}/edit", data={"content": "古い画面から", "base_sha256": base,
                                                "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 409 and "古い画面から" in r.text and "ほかの人" in r.text


def test_markdown_preview_fragment(login):
    alice = login("alice")
    r = alice.post("/x/text-preview", data={"content": "# 見出し\n<script>x</script>"})
    assert r.status_code == 200
    assert "<h1>見出し</h1>" in r.text and "<script>" not in r.text


def test_empty_content_is_not_kept_as_version(login):
    alice = login("alice")
    doc = _create(alice, "空.md").json()
    assert doc["size_bytes"] == 0
    r = alice.put(f"/api/v1/documents/{doc['id']}/content", json={"content": "書いた"})
    assert r.json()["changed"] is True
    assert alice.get(f"/api/v1/documents/{doc['id']}/versions").json()["versions"] == []

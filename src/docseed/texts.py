"""テキストファイル（Markdown・テキストなど）を画面で作る・書き換える。docs/design/ui.md S13、api.md 3.3。

- 作る: 空の（または書いた中身の）テキストを、ふつうのアップロードと同じ道（documents.upload）で保存する。
  拡張子が無い・テキストでない拡張子なら、選んだ種類（.md / .txt）を後ろに付ける
- 書き換える: 書いた中身を新しい blob にして文書の中身を差し替える（前の中身は過去の版に残る。versions.py と同じ）。
  開いたときの SHA-256（base_sha256）と今の中身が違えば、ほかの人の変更を消さないよう EditConflict で断る
- 書き換えられるのは、テキストの拡張子で、UTF-8 として読めて、EDIT_MAX_BYTES 以下のものだけ（Web クリップは除く）
- 改行は元のファイルに合わせる（元が CRLF なら CRLF で保存する）。先頭の BOM も元にあれば残す
- 空のファイルを書き換えたときは、空の中身を過去の版に残さない（作ってすぐ書いたときに空の版が並ばないように）
"""

from __future__ import annotations

import io
import sqlite3

from . import documents as dm
from . import folders as fo
from .audit import audit
from .db import Tx
from .errors import EditConflict, FileTooLarge, ValidationFailed
from .i18n import N_
from .storage import BlobStore, detect_mime
from .users import User

# 画面で作れる・書き換えられる拡張子（storage._TEXT_EXTS のうち、人が手で書くもの）
TEXT_EXTS = ("md", "markdown", "txt", "csv", "tsv", "json", "log", "yaml", "yml", "ini", "toml")
# 新しく作るときに選べる種類（拡張子が無いときに付ける）
NEW_KINDS = ("md", "txt")
# 拡張子からの判定で text/ にならないもの（JSON・YAML・TOML）
TEXT_LIKE_MIMES = {"application/json", "application/yaml", "application/x-yaml", "application/toml"}
NEVER_EDIT = {"text/html", "text/xml", "text/javascript"}
EDIT_MAX_BYTES = 1024 * 1024   # 画面で書き換えられる大きさ（1 MB）
BOM = b"\xef\xbb\xbf"


def ext_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name.strip(".") else ""


def _text_like(mime: str | None) -> bool:
    m = (mime or "").split(";")[0].strip().lower()
    return m not in NEVER_EDIT and (m.startswith("text/") or m in TEXT_LIKE_MIMES)


def not_editable_reason(d: sqlite3.Row) -> str | None:
    """画面で書き換えられない理由。書き換えられるなら None。"""
    if d["kind"] == "webclip":
        return N_("Web クリップは書き換えられません（「再取得」で新しい版にしてください）")
    if ext_of(d["filename"]) not in TEXT_EXTS or not _text_like(d["mime_type"]):
        return N_("この種類のファイルは画面で書き換えられません")
    if d["size_bytes"] > EDIT_MAX_BYTES:
        return N_("1 MB を超えるテキストは画面で書き換えられません（ダウンロードして直してください）")
    return None


def is_editable(d: sqlite3.Row) -> bool:
    return not_editable_reason(d) is None


def _check_editable(d: sqlite3.Row) -> None:
    reason = not_editable_reason(d)
    if reason is not None:
        raise ValidationFailed(reason)


def _read_raw(store: BlobStore, d: sqlite3.Row) -> bytes:
    p = store.path(d["storage_path"])
    if not p.exists():
        raise ValidationFailed("ファイルの実体が見つかりません。管理者に連絡してください")
    return p.read_bytes()


def read_text(store: BlobStore, d: sqlite3.Row) -> str:
    """書き換えるための中身（改行は LF にそろえる。BOM は外す）。UTF-8 でなければ断る。"""
    _check_editable(d)
    raw = _read_raw(store, d)
    try:
        text = raw.removeprefix(BOM).decode("utf-8")
    except UnicodeDecodeError:
        raise ValidationFailed("UTF-8 でないテキストは画面で書き換えられません") from None
    return text.replace("\r\n", "\n")


def _encode(content: str, *, crlf: bool = False, bom: bool = False) -> bytes:
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    if crlf:
        text = text.replace("\n", "\r\n")
    data = (BOM if bom else b"") + text.encode("utf-8")
    if len(data) > EDIT_MAX_BYTES:
        raise FileTooLarge("1 MB を超えるテキストは画面で保存できません")
    return data


def new_text_name(filename: str, kind: str = "md") -> str:
    """作るファイルの名前。テキストの拡張子が無ければ、選んだ種類の拡張子を付ける。"""
    if kind not in NEW_KINDS:
        raise ValidationFailed("種類は md か txt です")
    name = fo.clean_name(filename, what="ファイル名")
    if ext_of(name) not in TEXT_EXTS:
        name = fo.clean_name(f"{name}.{kind}", what="ファイル名")
    return name


def create_text(conn: sqlite3.Connection, store: BlobStore, user: User, folder_id: int, filename: str,
                content: str = "", *, kind: str = "md", max_bytes: int,
                keep_versions: int = dm.DEFAULT_KEEP_VERSIONS, ip: str | None = None) -> dm.UploadResult:
    """新しいテキストファイルを作る。同じ名前があれば NameConflict（上書きしない）。"""
    name = new_text_name(filename, kind)
    data = _encode(content)
    # 中身の先頭が「%PDF-」などでも、拡張子どおりのテキストとして扱う
    return dm.upload(conn, store, user, folder_id, name, io.BytesIO(data), max_bytes=max_bytes,
                     on_conflict="error", ip=ip, mime_type=detect_mime(b"", name), keep_versions=keep_versions)


def save_text(conn: sqlite3.Connection, store: BlobStore, user: User, doc_id: int, content: str, *,
              base_sha256: str | None, max_bytes: int, keep_versions: int = dm.DEFAULT_KEEP_VERSIONS,
              ip: str | None = None) -> bool:
    """書き換えた中身を保存する（前の中身は過去の版になる）。中身が今と同じなら False。

    base_sha256 は書き換えを始めたときの中身の SHA-256。今の中身と違えば EditConflict（None なら確かめない）。"""
    first = dm.get_document(conn, user, doc_id, "editor")
    _check_editable(first)
    raw = _read_raw(store, first)
    data = _encode(content, crlf=b"\r\n" in raw, bom=raw.startswith(BOM))
    from . import limits
    owner_id = first["owner_id"]
    limits.check(conn, owner_id, 0, owner_is_actor=owner_id == user.id)
    store.check_free_space()
    stored = store.receive(io.BytesIO(data), first["filename"], max_bytes)
    stored.mime_type = first["mime_type"]   # 種類は変えない（中身の先頭で別の種類と判定されないように）
    try:
        with Tx(conn):
            d = dm.get_document(conn, user, doc_id, "editor")
            if base_sha256 and d["sha256"] != base_sha256:
                raise EditConflict("書き換えている間に、ほかの人（または別の画面）が中身を変えました。"
                                   "今の中身を確かめてから、もう一度書き換えてください")
            limits.check(conn, owner_id, stored.size, owner_is_actor=owner_id == user.id)
            blob_id, dedup = dm._register_blob(conn, store, stored)
            changed = dm.replace_blob(conn, doc_id, blob_id, user.id, keep_versions)
            if changed and d["size_bytes"] == 0:
                # 作ったばかりの空の中身は、過去の版に残さない（版の一覧が空の版で埋まらないように）
                conn.execute("DELETE FROM document_versions WHERE document_id = ? AND blob_id = ?",
                             (doc_id, d["blob_id"]))
            if changed:
                audit(conn, "text_edit", user_id=user.id, target_type="document", target_id=doc_id, ip=ip,
                      filename=d["filename"], size=stored.size)
    except BaseException:
        store.discard(stored)
        raise
    dm.gc_blobs(conn, store)
    return changed

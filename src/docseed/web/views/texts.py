"""テキストファイル（Markdown・テキストなど）を作る・書き換える画面。docs/design/ui.md S13。"""

from __future__ import annotations

import sqlite3

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ... import documents as dm
from ... import folders as fo
from ... import texts as tx
from ...config import Settings
from ...deps import (
    Auth,
    client_ip,
    get_conn,
    get_settings,
    get_store,
    require_auth,
)
from ...errors import EditConflict
from ...mdview import is_markdown, render
from ...storage import BlobStore
from ..common import (
    base_context,
    router,
    templates,
)


@router.post("/f/{folder_id}/texts")
def text_create(folder_id: int, request: Request, name: str = Form(""), kind: str = Form("md"),
                conn: sqlite3.Connection = Depends(get_conn), auth: Auth = Depends(require_auth),
                store: BlobStore = Depends(get_store), settings: Settings = Depends(get_settings)):
    """空のテキストファイルを作って、書き換える画面を開く。"""
    r = tx.create_text(conn, store, auth.user, folder_id, name, kind=kind, max_bytes=settings.max_upload_bytes,
                       keep_versions=settings.versions_keep, ip=client_ip(request))
    return RedirectResponse(f"/d/{r.document_id}/edit?done=text_created", status_code=303)


def _edit_page(request: Request, conn: sqlite3.Connection, auth: Auth, d: sqlite3.Row, content: str,
               base_sha256: str, error: str | None = None, status_code: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(request, "text_edit.html", base_context(
        request, conn, auth, doc=d, content=content, base_sha256=base_sha256, error=error,
        is_md=is_markdown(d["mime_type"], d["filename"]), max_bytes=tx.EDIT_MAX_BYTES,
        crumbs=fo.path(conn, d["folder_id"]),
        nav="files" if d["owner_id"] == auth.user.id else "shared"), status_code=status_code)


@router.get("/d/{doc_id}/edit", response_class=HTMLResponse)
def text_edit_page(doc_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn),
                   auth: Auth = Depends(require_auth), store: BlobStore = Depends(get_store)):
    d = dm.get_document(conn, auth.user, doc_id, "editor")
    return _edit_page(request, conn, auth, d, tx.read_text(store, d), d["sha256"])


@router.post("/d/{doc_id}/edit", response_class=HTMLResponse)
def text_edit_save(doc_id: int, request: Request, content: str = Form(""), base_sha256: str = Form(""),
                   conn: sqlite3.Connection = Depends(get_conn), auth: Auth = Depends(require_auth),
                   store: BlobStore = Depends(get_store), settings: Settings = Depends(get_settings)):
    try:
        changed = tx.save_text(conn, store, auth.user, doc_id, content, base_sha256=base_sha256 or None,
                               max_bytes=settings.max_upload_bytes, keep_versions=settings.versions_keep,
                               ip=client_ip(request))
    except EditConflict as e:
        # 書いた中身を失わないよう、同じ画面に戻す。次に保存すると今の中身を上書きする（前の中身は過去の版に残る）
        d = dm.get_document(conn, auth.user, doc_id, "editor")
        return _edit_page(request, conn, auth, d, content, d["sha256"], error=e.detail, status_code=e.status)
    return RedirectResponse(f"/d/{doc_id}?done={'text_saved' if changed else 'text_same'}", status_code=303)


@router.post("/x/text-preview", response_class=HTMLResponse)
def text_preview(content: str = Form(""), auth: Auth = Depends(require_auth)):
    """書き換える画面の Markdown の「プレビュー」（文書の画面と同じ mdview.render）。"""
    return HTMLResponse(str(render(content[: tx.EDIT_MAX_BYTES])))

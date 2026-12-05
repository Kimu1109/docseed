"""検索品質の評価スクリプト（scripts/eval_search.py。docs/design/search.md 9 章）。

サーバーの代わりに、TestClient でアプリの API を呼ぶ Client を使う。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from .test_search import indexed  # noqa: F401 - indexed はフィクスチャ

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("eval_search", ROOT / "scripts" / "eval_search.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def ev(indexed, monkeypatch):  # noqa: F811
    """スクリプトの Client.get を、ログイン済みの TestClient に向ける。"""
    mod = _script()
    alice, _ = indexed

    def get(self, path, params=None):
        r = alice.get(path, params=params)
        assert r.status_code == 200, r.text
        return r.json()
    monkeypatch.setattr(mod.Client, "get", get)
    return mod, mod.Client("http://x", "t", None)


CASES = [
    {"q": "振込先", "expect": ["請求書_A社.txt"], "kind": "語"},
    {"q": "契約", "expect": ["契約書.txt"], "kind": "短い語"},
    {"q": "振込先 バックアップ", "expect": ["会議メモ.txt"], "kind": "語"},   # 関連が弱い結果にだけある
    {"q": "存在しない語句です", "expect": ["契約書.txt"]},
]


def test_metrics():
    mod = _script()
    m = mod.metrics([1, 3, None, 10], [False, False, True, False])
    assert m == {"recall@5": 0.5, "recall@20": 0.75, "mrr": pytest.approx((1 + 1 / 3 + 1 / 10) / 4), "loose": 0.25}


def test_evaluate_and_report(ev, capsys):
    mod, client = ev
    run = mod.evaluate(CASES, client, "keyword", None, verbose=True)
    assert run["ranks"] == [1, 1, None, None]
    assert run["loose_found"] == [False, False, True, False]
    mod.report(CASES, [run], None)
    out = capsys.readouterr()
    assert "| keyword | 設定値 | 0.50 | 0.50 | 0.50 | 0.25 |" in out.out
    assert "種類ごとの Recall@20" in out.out and "短い語（1）" in out.out
    assert "（関連が弱い結果にはある）" in out.err


def test_baseline_comparison(ev, capsys, tmp_path):
    mod, client = ev
    run = mod.evaluate(CASES, client, "keyword", None, verbose=False)
    old = dict(run, ranks=[2, None, None, None])
    base = {"questions": [c["q"] for c in CASES], "runs": [old]}
    mod.report(CASES, [run], base)
    out = capsys.readouterr().out
    assert "0.50 (+0.25)" in out                                   # Recall@5: 0.25 → 0.50
    assert "良くなった: '契約' 圏外 → 1" in out and "良くなった: '振込先' 2 → 1" in out
    # 質問ファイルが違えば、質問ごとの比較は出さない
    mod.report(CASES[:2], [dict(run, ranks=run["ranks"][:2], loose_found=[False, False])], base)
    assert "質問ごとの比較は出しません" in capsys.readouterr().out


def test_template(ev, tmp_path, capsys):
    mod, client = ev
    path = tmp_path / "q.json"
    mod.make_template(client, str(path), 10)
    items = json.loads(path.read_text(encoding="utf-8"))
    assert len(items) == 4 and all(x["q"] == "" and len(x["expect"]) == 1 for x in items)
    assert {x["expect"][0] for x in items} == {"請求書_A社.txt", "会議メモ.txt", "契約書.txt", "税金の手引き.txt"}
    with pytest.raises(SystemExit):
        mod.make_template(client, str(path), 10)                    # 上書きしない

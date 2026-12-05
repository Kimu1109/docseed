"""検索品質の評価（docs/design/search.md 9 章、docs/admin/tuning.md）。

自分の文書に対する「質問」と「正解のファイル名」の組を用意し、動いている docseed に対して検索して
Recall@5 / Recall@20 / MRR を検索方法ごとに出す。意味検索の類似度の下限（DOCSEED_SEARCH_SEM_MIN）を
いくつか試して比べたり、更新の前後の結果を比べたりできる。

質問ファイル（JSON。リポジトリには入れず手元に置く）:
    [
      {"q": "振込先の口座番号", "expect": ["請求書_A社.pdf"]},
      {"q": "契約", "expect": ["業務委託契約書.pdf", "契約書_写し.pdf"], "kind": "短い語"}
    ]
    expect のどれか 1 つが見つかれば正解とする（ファイル名で照合）。
    kind（省略可）を付けると、種類ごとの数字も出す（例: 「短い語」「言い換え」「型番」）。

使い方:
    # 設定画面で発行した API トークン（閲覧のみで可）を使う
    export DOCSEED_URL=https://docseed.local DOCSEED_TOKEN=dsk_...
    python scripts/eval_search.py --template queries.json      # 最近の文書から質問ファイルのひな形を作る
    python scripts/eval_search.py queries.json                 # 測る
    python scripts/eval_search.py queries.json --sem-min 0.75,0.80,0.85
    python scripts/eval_search.py queries.json --save before.json        # 結果を残す（更新の前など）
    python scripts/eval_search.py queries.json --baseline before.json    # 残した結果と比べる
    python scripts/eval_search.py queries.json --insecure      # Caddy の内部 CA の証明書を検証しない

数字の意味:
    Recall@5 / @20  正解が上位 5 / 20 件に入った質問の割合
    MRR             正解の順位の逆数の平均（1 位なら 1、2 位なら 0.5）
    弱い結果         ふつうの結果に正解が無く、「関連が弱い結果」の上位 20 件に正解があった質問の割合
                    （高ければ、ふつうの結果の条件を緩める余地がある。search.md 6.1）

外部ライブラリは使わない（Python 3.10 以上の標準ライブラリだけで動く）。
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request

MODES = ["hybrid", "semantic", "keyword"]
TOP = 20


class Client:
    def __init__(self, base: str, token: str, ctx):
        self.base, self.token, self.ctx = base.rstrip("/"), token, ctx

    def get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.base}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, context=self.ctx, timeout=60) as r:
            return json.load(r)

    def search(self, q: str, mode: str, sem_min: float | None, loose: bool = False) -> list[str]:
        params = {"q": q, "mode": mode, "limit": TOP}
        if sem_min is not None:
            params["sem_min"] = sem_min
        if loose:
            params["loose"] = "true"
        return [x["document"]["filename"] for x in self.get("/api/v1/search", params)["results"]]


def evaluate(cases, client: Client, mode: str, sem_min, verbose: bool) -> dict:
    """1 つの設定（検索方法・下限）での結果。ranks は質問ごとの正解の順位（無ければ null）。"""
    ranks: list[int | None] = []
    loose_found: list[bool] = []
    misses = []
    for c in cases:
        names = client.search(c["q"], mode, sem_min)
        expect = set(c["expect"])
        rank = next((i + 1 for i, n in enumerate(names) if n in expect), None)
        ranks.append(rank)
        found = False
        if rank is None:
            found = any(n in expect for n in client.search(c["q"], mode, sem_min, loose=True))
            misses.append((c["q"], names[:3], found))
        loose_found.append(found)
    if verbose and misses:
        print(f"  見つからなかった質問（{mode}）:", file=sys.stderr)
        for q, top, found in misses:
            note = "（関連が弱い結果にはある）" if found else ""
            print(f"    {q!r}{note} → 上位: {top}", file=sys.stderr)
    return {"mode": mode, "sem_min": sem_min, "ranks": ranks, "loose_found": loose_found}


def metrics(ranks: list, loose_found: list) -> dict[str, float]:
    n = len(ranks) or 1
    return {"recall@5": sum(1 for r in ranks if r and r <= 5) / n,
            "recall@20": sum(1 for r in ranks if r and r <= TOP) / n,
            "mrr": sum(1 / r for r in ranks if r) / n,
            "loose": sum(loose_found) / n}


def _floor(run: dict) -> str:
    return "設定値" if run["sem_min"] is None else str(run["sem_min"])


def _key(run: dict) -> str:
    return f"{run['mode']}|{run['sem_min']}"


def _fmt(v: float, base: float | None) -> str:
    if base is None:
        return f"{v:.2f}"
    d = v - base
    return f"{v:.2f} ({'+' if d >= 0 else ''}{d:.2f})"


def report(cases, runs: list[dict], baseline: dict | None) -> None:
    base_runs = {_key(r): r for r in (baseline or {}).get("runs", [])}
    kinds = sorted({c.get("kind") for c in cases if c.get("kind")})
    print(f"質問 {len(cases)} 件" + ("（かっこの中は --baseline との差）" if baseline else "") + "\n")
    print("| 検索方法 | 類似度の下限 | Recall@5 | Recall@20 | MRR | 弱い結果 |")
    print("|---|---|---|---|---|---|")
    for run in runs:
        m = metrics(run["ranks"], run["loose_found"])
        b = base_runs.get(_key(run))
        bm = metrics(b["ranks"], b["loose_found"]) if b and len(b["ranks"]) == len(run["ranks"]) else None
        cells = [_fmt(m[k], bm[k] if bm else None) for k in ("recall@5", "recall@20", "mrr", "loose")]
        print(f"| {run['mode']} | {_floor(run)} | " + " | ".join(cells) + " |")
    if kinds:
        print("\n種類ごとの Recall@20\n")
        print("| 検索方法 | 類似度の下限 | " + " | ".join(f"{k}（{sum(c.get('kind') == k for c in cases)}）"
                                                for k in kinds) + " |")
        print("|---|---|" + "---|" * len(kinds))
        for run in runs:
            cells = []
            for k in kinds:
                idx = [i for i, c in enumerate(cases) if c.get("kind") == k]
                cells.append(f"{metrics([run['ranks'][i] for i in idx], [False] * len(idx))['recall@20']:.2f}")
            print(f"| {run['mode']} | {_floor(run)} | "
                  + " | ".join(cells) + " |")
    if baseline:
        _changes(cases, runs, base_runs, baseline)


def _changes(cases, runs, base_runs, baseline) -> None:
    """--baseline と比べて、順位が変わった質問を出す（同じ質問ファイルのときだけ）。"""
    if [c["q"] for c in cases] != baseline.get("questions"):
        print("\n（質問ファイルが --baseline のときと違うので、質問ごとの比較は出しません）")
        return
    for run in runs:
        b = base_runs.get(_key(run))
        if not b:
            continue
        better = [(c["q"], old, new) for c, old, new in zip(cases, b["ranks"], run["ranks"], strict=True)
                  if (new or 99) < (old or 99)]
        worse = [(c["q"], old, new) for c, old, new in zip(cases, b["ranks"], run["ranks"], strict=True)
                 if (new or 99) > (old or 99)]
        if better or worse:
            print(f"\n{run['mode']}（下限 {_floor(run)}）で順位が変わった質問:")
            for label, items in (("良くなった", better), ("悪くなった", worse)):
                for q, old, new in items:
                    print(f"  {label}: {q!r} {old or '圏外'} → {new or '圏外'}")


def make_template(client: Client, path: str, count: int) -> None:
    """最近更新した文書のファイル名を expect に入れたひな形を書く（q は自分で書く）。"""
    if os.path.exists(path):
        sys.exit(f"{path} はもうあります（上書きしません）")
    root = client.get("/api/v1/me")["root_folder_id"]
    body = client.get("/api/v1/search", {"folder": root, "limit": min(count, 100)})
    items = [{"q": "", "expect": [x["document"]["filename"]], "kind": ""} for x in body["results"]]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"{path} に {len(items)} 件のひな形を書きました。各ファイルを探すときに入れそうな語を q に書き、"
          "q が空のものは消してください（kind は省略できます）")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("queries", help="質問ファイル（JSON）")
    ap.add_argument("--url", default=os.environ.get("DOCSEED_URL", "http://localhost:8000"))
    ap.add_argument("--token", default=os.environ.get("DOCSEED_TOKEN"))
    ap.add_argument("--modes", default=",".join(MODES))
    ap.add_argument("--sem-min", help="意味検索の類似度の下限（カンマ区切りで複数試せる。省略時はサーバーの設定値）")
    ap.add_argument("--template", action="store_true", help="質問ファイルのひな形を作る（測らない）")
    ap.add_argument("--count", type=int, default=40, help="--template で入れる文書の数（既定 40、最大 100）")
    ap.add_argument("--save", help="結果を JSON に残す（--baseline で比べるため）")
    ap.add_argument("--baseline", help="--save で残した結果と比べる")
    ap.add_argument("--insecure", action="store_true", help="HTTPS の証明書を検証しない（内部 CA の場合）")
    ap.add_argument("-v", "--verbose", action="store_true", help="見つからなかった質問を表示する")
    args = ap.parse_args()
    if not args.token:
        sys.exit("API トークンを --token か環境変数 DOCSEED_TOKEN で指定してください（設定画面で発行できます）")
    ctx = ssl._create_unverified_context() if args.insecure else None  # noqa: S323 - 利用者が明示した場合だけ
    client = Client(args.url, args.token, ctx)
    if args.template:
        make_template(client, args.queries, args.count)
        return
    with open(args.queries, encoding="utf-8") as f:
        cases = [c for c in json.load(f) if c.get("q", "").strip() and c.get("expect")]
    if not cases:
        sys.exit("質問がありません（q と expect が両方あるものだけを使います）")
    baseline = None
    if args.baseline:
        with open(args.baseline, encoding="utf-8") as f:
            baseline = json.load(f)
    floors = [float(x) for x in args.sem_min.split(",")] if args.sem_min else [None]
    runs = [evaluate(cases, client, mode, floor, args.verbose)
            for mode in args.modes.split(",") for floor in (floors if mode != "keyword" else [None])]
    report(cases, runs, baseline)
    if args.save:
        with open(args.save, "w", encoding="utf-8") as f:
            json.dump({"questions": [c["q"] for c in cases], "runs": runs}, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"\n結果を {args.save} に残しました")


if __name__ == "__main__":
    main()

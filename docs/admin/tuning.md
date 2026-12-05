# 検索と候補の調整

既定の値は Pi 5 での計測で決めたもので、ふつうは変えなくて構いません。「関係のない結果が多い」「あるはずのものが見つからない」と言われたときに使います。

## 検索の品質を測る

自分の文書に対する「質問」と「正解のファイル名」を 30 件ほど JSON に書き、`scripts/eval_search.py` で Recall@5・Recall@20・MRR を検索方法（hybrid・semantic・keyword）ごとに測れます。スクリプトは Python の標準ライブラリだけで動くので、手元の PC からでも実行できます。API トークン（閲覧のみで可）は設定画面で発行します。

```bash
export DOCSEED_URL=https://docseed.local DOCSEED_TOKEN=dsk_...
```

1. ひな形を作る。最近の文書 40 件（`--count` で変更、最大 100）のファイル名が入った質問ファイルができます

   ```bash
   python scripts/eval_search.py --template queries.json
   ```

2. `queries.json` の各項目の `q` に、そのファイルを探すときに入れそうな語を書く。`q` が空の項目は使われません。`kind` に「短い語」「言い換え」「型番」などの種類を書くと、種類ごとの数字も出ます（省略可）

   ```json
   [{"q": "振込先の口座番号", "expect": ["請求書_A社.pdf"], "kind": "言い換え"}]
   ```

3. 測る。`-v` で見つからなかった質問も出ます

   ```bash
   python scripts/eval_search.py queries.json -v
   ```

| 列 | 意味 |
|---|---|
| Recall@5・Recall@20 | 正解が上位 5・20 件に入った質問の割合 |
| MRR | 正解の順位の逆数の平均（1 位なら 1、2 位なら 0.5） |
| 弱い結果 | ふつうの結果に正解が無く、「関連が弱い結果」には正解があった質問の割合。高ければ、下の類似度の下限を下げる余地があります |

更新や設定の変更の前に `--save` で結果を残し、あとで `--baseline` で比べると、数字の差と、順位が良くなった・悪くなった質問が出ます。

```bash
python scripts/eval_search.py queries.json --save before.json
```

```bash
python scripts/eval_search.py queries.json --baseline before.json
```

意味検索で無関係なファイルが多く出る・逆に見つからない場合は、`--sem-min 0.75,0.80,0.85` で類似度の下限を比べ、良かった値を `.env` の `DOCSEED_SEARCH_SEM_MIN` に設定します（既定 0.80）。

```bash
python scripts/eval_search.py queries.json --sem-min 0.75,0.80,0.85
```

- 質問ファイルと `--save` の結果には文書の中身やファイル名が含まれるので、リポジトリには入れず手元に置いてください
- 内部 CA の証明書のときは `--insecure`
- 値を変えたら `docker compose up -d api` で読み直します

## 置き場所の候補のしきい値

候補のしきい値は仮の値です。分類済みの文書がある程度たまったら、次で正解率を確かめられます（1 位の正解率・上位 3 の正解率・「おすすめ」の正しさ）。

```bash
docker compose exec api docseed eval-suggest --username <名前>
```

`--sim-min`・`--conf-min` で比べる値を変えられます（[コマンドの一覧](cli.md)）。置き場所・タグの候補そのものを止めるには `DOCSEED_SUGGEST_ENABLED=false`。

## 文字の読み取り（OCR）

| 設定 | 既定 | 変えるとき |
|---|---|---|
| `DOCSEED_OCR_ENGINE` | `ppocrv6_small` | 精度を優先するなら `ppocrv6_medium`（約 4 倍遅い） |
| `DOCSEED_OCR_DPI` | 200 | 小さな文字のスキャンが読めないとき上げる（遅くなる） |
| `DOCSEED_OCR_THREADS`・`DOCSEED_EMBED_THREADS` | 3 | 4 コアのうち 1 つは Web 画面用に残す |

変えたあと読み直すには、管理画面の再処理か `docseed reprocess`（[状態の確認](monitoring.md#文字の読み取りのやり直し)）。計測の記録は [Phase 0 計測結果](../research/phase0-results.md)。

## 要約のモデル

[小型の LLM のモデルを比べる](llm.md#モデルを比べる)。

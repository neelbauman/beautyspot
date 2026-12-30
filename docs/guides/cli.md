# CLI & Dashboard

`beautyspot` コマンドで、保存された結果の確認と整理ができます。`pip install beautyspot` だけで、追加のライブラリなしに使えます（ダッシュボードを除く）。

```bash
beautyspot --help
beautyspot <command> --help
```

多くのコマンドは、最初の引数にデータベースファイルのパスを取ります。`bs.Spot("my_app")` で作成した場合、パスは `.beautyspot/my_app.db` です。

## 確認する

### `list` — 一覧

```bash
beautyspot list                                   # ./.beautyspot/（または $BEAUTYSPOT_DIR）のデータベースの一覧
beautyspot list .beautyspot/my_app.db             # 保存された結果の一覧（新しい順に 20 件）
beautyspot list .beautyspot/my_app.db -n 100      # 件数を指定
beautyspot list .beautyspot/my_app.db --func ask_llm   # 関数で絞り込む
```

```text
beautyspot Tasks (2 records)
Function     Cache Key  Input ID                 Version  Type         Content  Updated              Expires
-----------  ---------  -----------------------  -------  -----------  -------  -------------------  -------
app.ask_llm  0eba925a   f15e721a3790a6a12a07...  v1       DIRECT_BLOB  -        2026-12-28 15:06:41  -
app.ask_llm  5d911f6d   73d60b862a8887ce2297...  v1       DIRECT_BLOB  -        2026-12-28 15:06:41  -
```

日時はローカル時刻です。`Type` は保存先（`DIRECT_BLOB`: データベース内、`FILE`: blob ストレージ）を表します。

### `show` — 1 件の詳細

```bash
beautyspot show .beautyspot/my_app.db 3f9a2c      # キャッシュキー（前方一致で可）
```

### `stats` — 統計

```bash
beautyspot stats .beautyspot/my_app.db            # 関数ごとの件数とサイズ
```

## 削除する

| コマンド | 何を削除するか | 使う場面 |
|---|---|---|
| `clear` | すべて、または特定の関数の結果 | やり直したい、不要になった関数の結果を消したい |
| `prune` | 指定した日数より古い結果 | ディスクを空けたい |
| `gc` | 期限切れの結果と、孤立したファイル | 定期的な掃除 |
| `clean` | データベースに記録の無い孤立ファイル | 異常終了の後の修復 |

削除系のコマンドは、実行前に確認を求めます。`--force`（`-y`）で確認を省略できます。

### `clear` — まとめて削除

```bash
beautyspot clear .beautyspot/my_app.db                    # すべて削除
beautyspot clear .beautyspot/my_app.db --func ask_llm     # 特定の関数の結果だけ削除
```

### `prune` — 古い結果を削除

```bash
beautyspot prune .beautyspot/my_app.db --days 30               # 30 日以上前の結果を削除
beautyspot prune .beautyspot/my_app.db --days 30 --dry-run     # 何が削除されるかを確認するだけ
```

`clear` と `prune` は、既定で関連する blob ファイルも削除します（`--no-clean-blobs` で無効化）。

### `gc` — 期限切れと孤立ファイルの掃除

カレントディレクトリの `.beautyspot/`（環境変数 `BEAUTYSPOT_DIR` を設定している場合はそのディレクトリ）にあるすべてのデータベースを対象に、次のものを削除します。

1. `retention` で指定した期限を過ぎた結果
2. データベースが削除されて取り残された blob ディレクトリ（`.beautyspot/blobs/` の中で、それを使うデータベースがもう無いもの）

`.beautyspot/` の外に置いたデータベースと、その隣の blob には触れません。そちらは `beautyspot clean <DB のパス>` で掃除します。

```bash
beautyspot gc                # 掃除を実行
beautyspot gc --dry-run      # 何が削除されるかを確認するだけ
beautyspot gc --no-expired   # 期限切れの削除は行わず、取り残されたディレクトリだけ削除
```

保持期間の指定方法は [Data Lifecycle](lifecycle.md) を参照してください。

### `clean` — 孤立ファイルの修復

プロセスの異常終了などで「記録は消えたが、ファイルだけ残っている」状態になった場合に使います。通常は必要ありません。

```bash
beautyspot clean .beautyspot/my_app.db
```

!!! note "関数名の指定について"
    `--func` には、短い関数名（`ask_llm`）と完全修飾名（`my_package.llm.ask_llm`）のどちらも指定できます。
    同名の関数が複数のモジュールにある場合は、完全修飾名を指定してください。

## Dashboard

保存された結果を、ブラウザで確認できます。

```bash
pip install "beautyspot[dashboard]"
beautyspot ui .beautyspot/my_app.db
```

!!! warning "ダッシュボードには認証がありません"
    ダッシュボードからは、キャッシュされた結果の閲覧と削除ができます。そのため、既定では `localhost` でのみ待ち受けます。
    別のマシンから接続する必要がある場合は `--host` で待ち受けアドレスを指定できますが、信頼できるネットワーク内に限ってください。

    ```bash
    beautyspot ui .beautyspot/my_app.db --host 0.0.0.0
    ```

ダッシュボードは、開発中の確認のための簡易ビューアです。`ui` 以外のコマンドは、追加の依存なしで動作します。

## コーディングエージェント向けスキル

```bash
beautyspot skill install     # ./.claude/skills/beautyspot/ にスキルをインストール
beautyspot skill show        # スキルの内容を標準出力に表示
```

詳しくは [Coding Agent との連携](agent_skill.md) を参照してください。

## スクリプトから使う

* **出力先:** 結果は標準出力に、エラーメッセージは標準エラー出力に書かれます。
* **形式:** 表は桁を揃えたプレーンテキストです。`grep` や `awk` でそのまま扱えます。色は、出力先が端末のときだけ付きます（環境変数 `NO_COLOR` で無効にできます）。
* **確認の省略:** 削除系のコマンドは `--force` で確認を省略できます。入力が得られない場合（パイプや CI）は「いいえ」として扱われ、何も削除しません。

| 終了コード | 意味 |
|---|---|
| 0 | 成功（確認での中止、対象なしを含む） |
| 1 | エラー（データベースが無い、キーが見つからない、など） |
| 2 | 使い方の誤り（未知のオプション、必須の引数の不足） |

```bash
# 例: 特定の関数のキャッシュキー（先頭 8 桁）を取り出す
beautyspot list .beautyspot/my_app.db --func ask_llm | awk 'NR>3 {print $2}'
```

## その他

```bash
beautyspot version           # バージョンを表示（beautyspot --version でも可）
```

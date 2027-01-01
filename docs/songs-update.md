# 曲データ（songs.json）の自動生成

曲データの主形式は `songs.json` です。マスターデータから生成できます。
取得元は [Sekai-World/sekai-master-db-diff](https://github.com/Sekai-World/sekai-master-db-diff)
の `musics.json` / `musicDifficulties.json` / `limitedTimeMusics.json` です。

`songs.json` の形は、曲ごとに `id` / `title` / `jacket`（ジャケットの
アセット名）と、難易度ごとの `level` / `plus`（「29+」表記の+）/ `notes`
（最大コンボ数）を持つカタログ形式です。

従来の `songs.csv` はフォールバックとして残してあります。DB取り込みは
`songs.json` があればそちらを優先し、無い場合だけCSVを読みます。

## 手動更新

```bash
python scripts/update_songs.py --dry-run  # 差分表示のみ
python scripts/update_songs.py            # songs.json を生成
python scripts/update_songs.py --format csv  # 従来形式の songs.csv を生成
```

- 未公開曲（publishedAtが未来）と、公開期間外の期間限定曲は除外します。
- 書き換えは一時ファイル経由なので、途中で失敗しても既存ファイルは壊れません。
- 生成後はBot再起動でDBへupsert取り込みされます。

## 起動時自動更新

環境変数 `SONGS_AUTO_UPDATE=1` を付けると、起動時に自動で生成し直します。
既定は無効です。取得に失敗した場合は既存の曲データ / DB のまま起動を
続行し、ログに残ります。

Dockerの場合、`songs.json` はイメージ内にあるためコンテナ再作成で戻りますが、
自動更新を有効にしておけば起動のたびに最新化されます。

# Dockerでの起動

このカスタム版は docker compose で
Bot 本体＋PostgreSQL＋SEKAI-calc（OCR用サイドカー）の3サービスを
常駐させる構成です。必要メモリの目安は合計 1〜2GB 程度です。

```bash
cp .env.example .env   # DISCORD_TOKEN と POSTGRES_PASSWORD を記入
docker compose up -d --build
docker compose logs -f
```

- ポイント・設定・ランキングは PostgreSQL（ボリューム `pgdata`）に保存されます。
  SQLite（`./data/community.db`）に既存データがある場合は、初回起動時に
  ポイント・設定だけ PostgreSQL へ移行します。
- 曲データ・進行中セッションは `./data/community.db`、
  ジャケット画像キャッシュは `./data/assets/jackets/`（上限は
  `JACKET_CACHE_MAX_MB`、既定 2048MB）に保存されます。
- Bot は PostgreSQL と SEKAI-calc の healthcheck が通ってから起動します。
- ログは標準出力に出ます。ファイルにも残したい場合は環境変数 `LOG_FILE` にパスを指定してください（例: `LOG_FILE=data/bot.log`）。
- 停止は `docker compose down`。データは `./data` と `pgdata` ボリュームに残ります。

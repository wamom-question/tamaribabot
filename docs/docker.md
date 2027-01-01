# Dockerでの起動

```bash
cp .env.example .env   # DISCORD_TOKEN を記入
docker compose up -d --build
docker compose logs -f
```

- DBは `./data/community.db` に保存されます（ボリュームマウント）。
- ログは標準出力に出ます。ファイルにも残したい場合は環境変数 `LOG_FILE` にパスを指定してください（例: `LOG_FILE=data/bot.log`）。
- 停止は `docker compose down`。データは `./data` に残ります。

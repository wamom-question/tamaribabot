# リザルトOCR連携

リザルト入力パネルに「📷 画像から入力」ボタンを追加し、アップロードされた
リザルト画像から判定数を読み取って入力できます。OCRが失敗した場合や
読み取り結果が違う場合は、そのまま手入力に切り替えられます（手入力の
経路は常時残ります）。

対応モード: たまり場サバイバー（個人）/ 溜場螺旋 / みんなでタマリバー /
プロセカ対抗戦。マルチのリザルト画像では、読み取り後に自分のプレイヤーを
選んでから確定します。

## 方式の選択（OCR_PROVIDER）

`.env` の `OCR_PROVIDER` で選びます。既定は `none`（手入力のみで、
画像入力ボタン自体が表示されません）。

### api（ネネロボ公開API）

```sh
OCR_PROVIDER=api
OCR_API_URL=https://nenelobo-calc.wamom.f5.si
OCR_API_KEY=<ダッシュボードで発行したキー>
```

キーは https://nenelobo.wamom.f5.si にDiscordでログインし、
「公開APIキー」カードで発行します（1ユーザー3つまで）。
ユーザーキーにはレート制限（同時1・15秒間隔・1日200回）があります。
曲名・難易度も読み取ります。仕様は
https://github.com/wamom-question/NENELoBo/blob/main/docs/api.md を参照。

### sekai-calc（同梱サイドカー）

[SEKAI-calc](https://github.com/wamom-question/SEKAI-calc)（MIT）を
composeのprofileで一緒に起動します。通常起動では立ち上がりません。

```sh
OCR_PROVIDER=sekai-calc docker compose --profile ocr up -d --build
```

判定数のみ読み取ります（曲名・難易度・認証・キューなし）。
初回ビルドはtorch等の取得で時間がかかります。
接続先は `OCR_SEKAI_CALC_URL`（既定 `http://sekai-calc:5000`）で
変えられます。別ホストで動かす場合はそのURLを指定してください。

## 使い方

1. リザルト入力で「📷 画像から入力」を押す
2. 同じチャンネルにリザルト画像（PNG / JPEG / WebP）をアップロードする
   （押した本人・120秒以内のみ受け付けます）
3. 読み取り結果を確認して「この内容で確定」。違う場合は
   「手入力で直す」から通常の手入力に切り替えられます

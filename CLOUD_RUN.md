# Semi-notes Cloud Run版

このフォルダは、セミナー会場でiPadから使うためのCloud Run版です。

## 何が変わるか

- iPadからHTTPSのURLを開いて使えます。
- OpenAI APIキーはサーバー側の環境変数に置くため、iPadへ直接置きません。
- `ffmpeg` はDockerイメージに同梱します。
- ログはローカル互換で `/tmp/seminotes_logs` に保存されます。
- ログは `.txt`（最新全文）、`.history.txt`（追記履歴）、`.md`、`.jsonl` で残します。
- `SEMINOTES_LOG_BUCKET` を設定すると、Cloud Storageにもログファイルを保存します。
- `SEMINOTES_PASSWORD` を設定するとログイン画面で保護します。

## 事前準備

Google Cloud CLIでログインします。

```powershell
gcloud auth login
gcloud auth application-default login
```

プロジェクトを用意します。

```powershell
gcloud projects create YOUR_PROJECT_ID
gcloud config set project YOUR_PROJECT_ID
```

既存プロジェクトを使う場合は `projects create` は不要です。

## まず試す最短デプロイ

```powershell
.\deploy-cloud-run.ps1 -ProjectId YOUR_PROJECT_ID
```

デプロイ後、Cloud Runの画面またはCLIで環境変数を設定します。

- `GOOGLE_API_KEY`
- `OPENAI_API_KEY`
- `TRANSCRIBE_PROVIDER=openai`
- `SUMMARY_PROVIDER=openai`
- `SEMINOTES_PASSWORD`
- `SEMINOTES_SECRET_KEY`

`SEMINOTES_SECRET_KEY` は長いランダム文字列にしてください。PowerShellなら例:

```powershell
[guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
```

CLIで設定する例:

```powershell
gcloud run services update seminotes `
  --region asia-northeast1 `
  --timeout 3600 `
  --set-env-vars OPENAI_API_KEY="YOUR_OPENAI_API_KEY",TRANSCRIBE_PROVIDER="openai",SUMMARY_PROVIDER="openai",OPENAI_TRANSCRIBE_MODEL="gpt-4o-transcribe",OPENAI_REALTIME_TRANSCRIBE_MODEL="gpt-realtime-whisper",OPENAI_SUMMARY_MODEL="gpt-5.4-mini",GEMINI_SUMMARY_MODEL="gemini-3.5-flash",ALLOW_GEMINI_FALLBACK="0",SEMINOTES_PASSWORD="YOUR_LOGIN_PASSWORD",SEMINOTES_SECRET_KEY="YOUR_LONG_RANDOM_SECRET"
```

環境変数を設定すると新しいリビジョンが作られます。

Geminiを使う場合は `GOOGLE_API_KEY` または `GEMINI_API_KEY` を追加してください。Claudeを要約に使う場合は `ANTHROPIC_API_KEY` を追加してください。通常はOpenAI固定を推奨します。

後からAPIキーだけ追加・更新する場合:

```powershell
gcloud run services update seminotes `
  --region asia-northeast1 `
  --update-env-vars GEMINI_API_KEY="YOUR_GEMINI_API_KEY",ANTHROPIC_API_KEY="YOUR_ANTHROPIC_API_KEY"
```

OpenAIキーも差し替える場合:

```powershell
gcloud run services update seminotes `
  --region asia-northeast1 `
  --update-env-vars OPENAI_API_KEY="YOUR_OPENAI_API_KEY"
```

Geminiモデル表示が古い場合は、Cloud Runに残っている環境変数を更新します。

```powershell
gcloud run services update seminotes `
  --region asia-northeast1 `
  --update-env-vars GEMINI_SUMMARY_MODEL="gemini-3.5-flash"
```

ローカルで起動する場合だけ、このフォルダの `.env` に同じ名前で書きます。Cloud Runで使うiPad版は `.env` を読みません。

B RealtimeはWebSocketを使います。Cloud Runのタイムアウトが短いと録音中に切れるため、`--timeout 3600` を推奨します。

より安全にする場合は、Google Secret Managerに `OPENAI_API_KEY` や `GOOGLE_API_KEY` を保存し、Cloud RunからSecretとして参照してください。

## Cloud Storageへログ保存する場合

バケットを作ります。

```powershell
gcloud storage buckets create gs://YOUR_BUCKET_NAME --location=asia-northeast1
```

Cloud Runのサービスアカウントに書き込み権限を付けます。

```powershell
gcloud storage buckets add-iam-policy-binding gs://YOUR_BUCKET_NAME `
  --member="serviceAccount:YOUR_SERVICE_ACCOUNT" `
  --role="roles/storage.objectAdmin"
```

Cloud Runの環境変数に追加します。

- `SEMINOTES_LOG_BUCKET=YOUR_BUCKET_NAME`

CLIで設定する例:

```powershell
gcloud run services update seminotes `
  --region asia-northeast1 `
  --update-env-vars SEMINOTES_LOG_BUCKET="YOUR_BUCKET_NAME"
```

## 本番前チェック

1. iPadでCloud RunのURLを開く
2. ログインできることを確認
3. マイク許可が出ることを確認
4. 30秒区切りで短い録音テスト
5. 文字起こし、要約、重要、ログ保存を確認
6. セミナー本番前に会場回線で一度テスト

## iPadでホーム画面に置く

1. SafariでCloud RunのHTTPS URLを開く
2. 共有ボタンを押す
3. 「ホーム画面に追加」を選ぶ
4. 追加したアイコンから起動する

録音中はページを閉じたり再読み込みしないでください。別タブへ移っても動く場合がありますが、iPadOSの省電力やメモリ解放で止まることがあります。本番ではSemi-notesを前面に出したまま使うのが安全です。

## 注意

Cloud Runのファイルシステムは永続保存先として使わないでください。長期保存したいログはCloud Storageへ保存してください。


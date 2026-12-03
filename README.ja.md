# OrchX

[English](README.md) | [简体中文](README.zh-CN.md) | **日本語**

> **Execution is probabilistic. Governance must be deterministic. Trust evidence, not agents.**
>
> **Archived / Stable Snapshot**
>
> OrchX は、長いあいだ私に寄り添ってくれたマルチエージェント決定論的オーケストレーションおよびゼロトラスト・ガバナンスのコントロールプレーンです。大規模言語モデルのハルシネーションが深刻で、エンジニアリング実行の安定性がまだ弱かった時期に生まれ、物理的隔離、書き込みスコープ境界、タスクフェンス、そして構造化された証跡ゲートを通じて、信頼できない AI コーディングを制御可能で監査可能な決定論的トランザクションへと作り替えてきました。
>
> 新世代モデル自体の能力が大きく向上した今、私自身はもう日常的にこれを使っておらず、本プロジェクトを継続的に進化させたりリファクタリングしたりする予定もありません。今回のオープンソース公開は、**長期間安定稼働していた過去のツールスナップショット（as-is archive）**として、マルチエージェントの境界制約、隔離環境からの制御付き書き戻し、ゼロトラスト監督メカニズムに関心のある開発者の参考・再利用のために提供するものです。
>
> **Status**: Frozen / No active development planned. Licensed under Apache-2.0.

---

## 基本理念

OrchX の設計哲学は、次の 3 つに集約されます。

1. **薄いスケジューリング、厚い監督**：スケジューラは決定論的な処理（契約検証、依存関係チェック、隔離ディスパッチ、競合ブロック）のみを担います。監督と承認は構造化状態と外部証跡だけを見て判断し、実行者の自然言語による自己申告は信用しません。
2. **並列化の前に境界あり**：いかなるタスクも、`write_scope`、`forbidden_scope`、`acceptance` などの契約フィールドを明示しない限りディスパッチできません。ワーカーは隔離ワークスペース（独立した `git worktree` またはコピー複製）内でのみ作業し、完了後はベースラインハッシュをファイル単位で照合して制御付き書き戻しを行います。スコープ外の変更はデフォルトでブロックされ、スコープ拡張リクエストが生成されます。
3. **品質はレビューで作り込むものではない。この境界メカニズムが、低品質な変更を物理的に着地させないのだ。**

OrchX の背景にある物語、内部のランタイム機構、実践データ、および 17 の不変条件リストについては、以下を参照してください。

- [docs/ja/STORY.md](docs/ja/STORY.md) — 誕生の経緯、5 か月間の共闘、36 時間オールグリーン連続稼働、そしてそのままの姿で退役・公開する理由
- [docs/ja/INVARIANTS.md](docs/ja/INVARIANTS.md) — ランタイム不変条件（R1–R8）と方法論上の不変条件（M1–M9）の 1 ページ一覧
- [docs/ja/RUNTIME_MECHANICS.md](docs/ja/RUNTIME_MECHANICS.md) — コードマップ、3 つの直交ステートマシン、実行・書き戻しパイプライン、実践での失敗要因分析
- [docs/ja/SCHEDULING_AND_SUPERVISION.md](docs/ja/SCHEDULING_AND_SUPERVISION.md) — ロール境界、タスクカードモデル、および監督の設計原則
- [docs/ja/MODULE_REGISTRY_TEMPLATE.md](docs/ja/MODULE_REGISTRY_TEMPLATE.md) — 大規模プロジェクト向けモジュール台帳テンプレート

---

## 主な機能

- **構造化タスクカードと契約ゲート**（`src/orchx/planning/`）
  - mission Markdown に基づいてタスク DAG、所有ドメイン、`write_scope` / `forbidden_scope`、入出力契約、受け入れ条件を宣言します。必須フィールドが欠けているタスクはディスパッチできません。
- **3 つの直交ステートマシン**（`src/orchx/state/statuses.py`）
  - `TaskStatus`（タスク遷移）、`VerifyStatus`（検収結果およびコントロールプレーンによるブロック）、`LifecycleStatus`（プロセス起動、権限取得、プロンプト受理、終了）を分離し、「AI が間違えた」ことと「プラットフォームやプロセスがそもそも起動していなかった」ことを明確に区別します。
- **隔離ワークスペースと制御付き書き戻し**（`src/orchx/execution/isolated_workspace.py`）
  - `git worktree` またはコピー方式で隔離実行します。書き戻し前にタスクフェンス（task fence）を検証し、ベースラインハッシュをファイル単位で照合してスコープ外への書き込みや厳格成果物（テスト・ゲート・証跡）の削除をブロックし、署名付きレシートを出力します。
- **ゼロトラスト承認と監査**（`src/orchx/policy/`, `src/orchx/supervision/`）
  - `status + verify_status + evidence` の三者を分離します。スコープ拡張リクエスト（`scope request/decide`）、実行中介入（`intervention`）、組み込みの読み取り専用監査（`audit`）、独立 Auditor の助言記録、無人での有界ウェーブ実行（`autopilot`）、連番とハッシュチェーンを備えた追記専用イベント台帳をサポートします。
- **Provider 中立とログのマスキング**（`src/orchx/execution/worker_provider.py`, `src/orchx/shared/redaction.py`）
  - Codex や Claude などの CLI ワーカーアダプタを統一的に抽象化し、リスクとロールに応じたルーティングを行います（失敗時にサイレントなフォールバックは行いません）。永続化ログ、trace、レシート、監視 API/SSE のすべてに統一的なマスキングを適用します。
- **リアルタイム監視コンソール**（`src/orchx/monitoring/`, `web/`）
  - サードパーティ Python 依存ゼロの HTTP + SSE 監視サーバと `web/` の React フロントエンドボードにより、タスクレーン、稼働中ワーカー、リアルタイムログ、制御付き操作を表示します。LAN 公開時のトークン認証にも対応します。
- **テスト可能な手綱**（`src/orchx/tools/mock_agent.py`, `tests/`）
  - 決定論的な mock agent シナリオと 485 件の自動テストを備え、実モデルを呼び出すことなく状態遷移、隔離書き戻し、監視契約を検証できます。

---

## ディレクトリ構成

```text
orchx/
├── AGENTS.md                           # OrchX リポジトリの協調ルールと境界規約
├── LICENSE                             # Apache License 2.0
├── README.md                           # English README (default)
├── README.zh-CN.md                     # 简体中文 README
├── README.ja.md                        # 日本語 README
├── config.toml                         # 独立したサンプル設定（profiles/example を参照）
├── pyproject.toml                      # Python パッケージ定義（標準ライブラリのみ、Python >= 3.11）
├── src/orchx/                          # コアランタイム、状態ストア、監督、監視バックエンド
│   ├── cli/                            # CLI コマンドインターフェース
│   ├── config/                         # 設定の読み込みと検証
│   ├── domains/                        # ドメイン契約とイベントモデル
│   ├── execution/                      # 隔離ワークスペース、ディスパッチ、preflight、書き戻し、provider アダプタ
│   ├── knowledge/                      # shadow 依存インデックス、context refs、ナレッジ検索
│   ├── monitoring/                     # HTTP/SSE サーバ、board read model、LAN 向け制御付き操作
│   ├── planning/                       # タスクカード解析、登録、wave/lane 計画、ルールテンプレート architect
│   ├── policy/                         # 承認ゲート、モジュール所有・依存ポリシー、厳格成果物ガード
│   ├── prompts/                        # バージョン管理されたプロンプトテンプレートとマーカー契約
│   ├── runtime/                        # worker trace tee とイベントストリームの永続化
│   ├── shared/                         # 共通ユーティリティとログのマスキング
│   ├── state/                          # タスク・イベント・介入状態の永続化とリポジトリ
│   ├── supervision/                    # autopilot、audit、checkpoint、プロセス回収、全体レビュー
│   └── tools/                          # advisory provider レジストリと決定論的 mock agent
├── web/                                # React + Vite リアルタイム監視フロントエンド
├── scripts/                            # Shell ランタイムエントリポイント（launch-team / run-worker / dashboard）
├── agents/                             # Architect / Executor / Verifier / Click-Verifier のロール定義
├── templates/                          # 汎用プロンプトおよび architect ルールテンプレート
├── policies/                           # OrchX 自身のモジュール所有と依存ポリシー
├── config/module-registry.json         # OrchX 自身のモジュール台帳
├── profiles/example/                   # 最小限の中立サンプル profile と mission タスクカード
├── missions/                           # 互換性に関する説明用ディレクトリ
├── docs/                               # 多言語ドキュメント（en / zh / ja）
└── tests/                              # 485 件のユニットテストおよび統合回帰テスト
```

---

## クイックスタート

### 動作環境

- Python `>= 3.11`（コアバックエンドはサードパーティ依存なし。テスト実行には `pytest` が必要）
- Node.js `>= 20`（`web/` フロントエンドコンソールのビルドまたは開発時のみ必要）
- `git`（`git_worktree` 隔離モードに必要）
- オプション：`tmux`、`codex` または `claude` CLI（実際の外部ワーカーを実行する際に必要）

### 1. テストを実行してベースラインを検証する

```bash
PYTHONPATH=src pytest -q
```

### 2. 設定とサンプルタスクカードを確認する

リポジトリには最小限の中立設定 [config.toml](config.toml) とサンプル profile [profiles/example/](profiles/example/) が同梱されています。

```bash
# 現在の設定と検証結果を確認する
PYTHONPATH=src python -m orchx.cli config

# タスクカードとレーン状態を確認する
PYTHONPATH=src python -m orchx.cli status
PYTHONPATH=src python -m orchx.cli lanes --sprint 1 --parallel 1

# mission 登録をドライランする（ディスクへの書き込みなし）
PYTHONPATH=src python -m orchx.cli register --sprint 1 --dry-run
```

ご自身のプロジェクトに接続する場合は、`profiles/example/` を新しい `profiles/<your-profile>/` として複製し、`config.toml` の `[profile]`、`[workspace]`、`[worker]`、`[sprint_modules]` を環境に合わせて編集してください。

### 3. リアルタイム監視コンソールを起動する

初回利用前に、静的フロントエンド資産をビルドします。

```bash
cd web && npm install && npm run build && cd ..
```

その後、監視サービスを起動します（デフォルトの待ち受け先は `http://127.0.0.1:38765`）。

```bash
# フォアグラウンドで起動
bash scripts/serve-monitor.sh

# またはバックグラウンドで起動・停止
bash scripts/start-dashboard.sh
bash scripts/stop-dashboard.sh
```

主な監視 API：

- `GET /health` — ヘルスチェック
- `GET /api/overview` — 完全な状態スナップショット（タスク、ワーカー、アラート、イベント、ログ要約）
- `GET /api/board` / `GET /api/board/stream` — ボード軽量ビューと SSE リアルタイムストリーム
- `GET /api/tasks` / `GET /api/events` / `GET /api/stream` — タスクカード、イベントストリーム、スナップショット SSE
- `GET /api/workers/<worker_id>/timeline` / `stream` — 単一ワーカーのライフサイクルと進捗のライブ配信

> LAN アドレスで待ち受ける場合は、`config.toml` に `[monitor].host` を明示的に設定し、環境変数 `ORCHX_MONITOR_TOKEN` を指定してください。`auth_required = "auto"` の場合、ローカルホスト以外へのバインドではトークン認証が強制されます。

### 4. 主な CLI コマンド一覧

```bash
# 環境チェックおよび実行前の厳格ゲート
PYTHONPATH=src python -m orchx.cli doctor --strict
PYTHONPATH=src python -m orchx.cli preflight --mode sandbox --json

# 依存インデックス構築とタスクのブラックボックス境界パッケージ生成
PYTHONPATH=src python -m orchx.cli shadow build
PYTHONPATH=src python -m orchx.cli prep <task-id> --role executor --json

# ディスパッチ、無人ウェーブ実行、監査および裁定
PYTHONPATH=src python -m orchx.cli dispatch --sprint 1 --dry-run
PYTHONPATH=src python -m orchx.cli autopilot run --sprint 1 --max-waves 1 --dry-run
PYTHONPATH=src python -m orchx.cli audit <task-id> --json
PYTHONPATH=src python -m orchx.cli task <task-id> approve --evidence "pytest passed"

# スコープ拡張リクエストと実行中介入
PYTHONPATH=src python -m orchx.cli scope request <task-id> --path tests/test_demo.py --reason "add regression test"
PYTHONPATH=src python -m orchx.cli scope decide <task-id> 1 approve --rationale "inside acceptance slice"
PYTHONPATH=src python -m orchx.cli intervention send <task-id> --message "verify edge case" --response-required
```

---

## 既知の境界とアーカイブに関する注記

過去のツールスナップショットとして、OrchX は以下の設計上のトレードオフを意図的にそのまま残しています（変更予定はありません）。

- **タスクカードに厳格な構造化が必要**：`architect draft` は LLM による計画生成ではなくルールテンプレートを採用しており、mission Markdown に境界と受け入れ条件のフィールドを明示しなければ登録できません。
- **実行コードより監督コードが重い**：`supervision + monitoring` のコード量は `execution` より約 70% 多く、実際の実行コストも通常のシングルスレッド開発の約 5〜6 倍になります。書き込みスコープが広いタスクではロングテールのリトライや履歴状態の肥大化も起きやすくなりますが、これらはいずれもコストと引き換えに確実性を得るための現実的なトレードオフです。
- **エンジニアリング・ガバナンス層のゼロトラスト境界**：隔離 worktree や書き戻しガードはエンジニアリングのコントロールプレーン上の制約であり、OS やカーネルレベルの強固なサンドボックスと同等ではありません。実際の隔離強度は `execution_mode`、依存マウント設定、ホスト権限に依存します。
- **上流モデル CLI の仕様変更には追従しない**：CLI ワーカーアダプタは当時のバージョン仕様に合わせて実装されています。今後サードパーティ CLI の引数が変更された場合は、利用者自身で調整するか、中核となる不変条件のみを参考にしてください。

---

## License

Copyright 2026 OrchX Authors. Licensed under the [Apache License, Version 2.0](LICENSE).

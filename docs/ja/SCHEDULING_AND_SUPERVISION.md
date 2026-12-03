# OrchX スケジューリングと監督の設計

[← README に戻る](../../README.ja.md) · [English](../en/SCHEDULING_AND_SUPERVISION.md) | [简体中文](../zh/SCHEDULING_AND_SUPERVISION.md) | **日本語**

> 目標：OrchX を単なる「複数のコーディングエージェントを並列起動する仕組み」にとどめず、制御可能・監査可能・ロールバック可能なマルチエージェント・オーケストレーションシステムとして成立させること。

---

## 一言でいう結論

`OrchX は「薄いスケジューリング、厚い監督」であるべきだ。`

すなわち、以下の原則を意味します。

- スケジューラは決定論的な処理だけを担う
- 監督システムは証跡だけを見て判断し、自己申告を信じない
- 1 つのエージェントに「設計 + 実装 + 正しさの自己証明」という 3 つの責務を同時に負わせない

OrchX の本質的な価値は「ワーカーをたくさん同時に立ち上げること」ではなく、次の点にあります。

- タスクを明確な境界へ分解できるか
- スコープ外のファイル書き込みを防げるか
- 「コードは書いたがシステムに接続していない」見せかけの完了を見抜けるか
- 複数ワーカーの並列実行下でもコードベースの一貫性を守り抜けるか

---

## 設計原則

### 原則 1：スケジューラに業務ロジックを背負わせすぎない

スケジューラの責務は次の範囲に限定します。

- タスク分割
- 依存関係の順序付け
- owner の割り当て
- 並列度の制御
- タイムアウト / リトライ / キャンセル

スケジューラが担わないこと：

- 実装が本当に正しいかの判断
- テストに欺瞞がないかの判断
- アーキテクチャがドリフトしていないかの判断

これらは `architect / verifier / integrator` の責務です。

### 原則 2：境界なき並列化は競合を生むだけ

並列キューに入れるタスクは、事前に以下を定義していなければなりません。

- `write_scope`
- `read_scope`
- `acceptance`
- `risk`

これらのフィールドが欠けているタスクは、ワーカーによる claim を許可しません。

### 原則 3：証跡ファースト

ワーカーの「完了」は自然言語の説明ではなく、`evidence` によって判断します。

証跡には最低限以下を含めます。

- 変更ファイル一覧
- 実際に実行した検証コマンド
- 主要なテスト結果
- 残存リスクまたは未カバー項目

### 原則 4：監督は実装者をデフォルトで信用しない

verifier と integrator は、以下をデフォルトで検査します。

- adapter を書いただけで実経路に配線していない箇所がないか
- unit test だけを書いて実呼び出し経路をカバーしていないことがないか
- stub を本物の機能であるかのように装っていないか
- 部分コミット、状態ドリフト、権限チェックの断絶がないか

---

## ロールと責務

### Architect

責務：

- タスク分解
- 依存グラフの生成
- 契約および境界のレビュー
- 受け入れ基準の定義

非責務：

- 業務コードの直接実装
- 自身の設計に対する最終検収

成果物：

- mission DAG
- task cards
- owner proposal
- acceptance checklist

### Executor

責務：

- 明確な境界内でのコード実装
- 割り当てられた書き込みスコープのみの変更
- 最小限の検証実行
- evidence の提出

非責務：

- 未承認ディレクトリの変更
- システムレベルの完了宣言
- 他ワーカーの成果物の正誤評価

### Verifier

責務：

- タスクの acceptance に基づく検証
- 配線漏れ、リグレッション、見せかけの完了の検出
- 失敗レポートと修正提案の作成

非責務：

- 権限なしでの実装の直接書き換え

### Integrator

責務：

- マージ順序の制御
- コンフリクトの解消
- モジュール横断の回帰検証
- タスクを merged に進めるかどうかの最終判断

非責務：

- 設計全体のやり直し

---

## タスクカードモデル

OrchX の基本スケジューリング単位は「自然言語のタスク説明」ではなく、構造化されたタスクカードであるべきです。

推奨される構造：

```yaml
id: runtime-consent-bridge
title: SafeExecutor と consent bridge を接続する
goal: requires_consent が有効なツールが実際に確認フローへ入るようにする
owner: executor-consent
depends_on: []
priority: P0
write_scope:
  - runtime/capabilities/executor.py
  - runtime/consent/confirmation.py
  - tests/unit/runtime/capabilities/test_executor.py
read_scope:
  - runtime/consent/evaluator.py
  - runtime/capabilities/registry.py
acceptance:
  - ask 系の操作が確認フローに入る
  - requires_consent が単なるメタデータで終わらない
  - 関連する回帰テストがすべて通る
risk:
  - 既存の shell tool 実行を壊さないこと
evidence: []
status: ready
```

### 主要フィールドの説明

#### `write_scope`

もっとも重要なフィールドであり、以下を定義します。

- ワーカーが変更してよいファイル
- 他タスクと競合する可能性のあるファイル
- 並列実行可能なタスクの組み合わせ

2 つのタスクの `write_scope` に重なりがある場合、デフォルトでは並列実行できません。

#### `acceptance`

検証可能でなければならず、曖昧な言葉で書いてはいけません。

悪い例：

- 「機能をより完全にする」
- 「アーキテクチャに整合させる」

良い例：

- 「tool registry に `apps.list` が一覧表示される」
- 「kernel のデフォルト起動後に builtin capability schema が参照できる」
- 「一括 mutation が失敗した際、partial result を返すかアトミックにロールバックする」

#### `evidence`

ワーカーはタスク完了時に以下を必ず記録します。

- 変更ファイル
- テストコマンド
- テスト結果
- 残存リスク

---

## ステートマシン

タスク状態は `todo / doing / done` だけで済ませるべきではありません。中核となる状態遷移は以下の通りです。

- `draft`：タスクが提案されたばかりで、まだ並列実行の前提条件を満たしていない
- `ready`：タスクカードの構造が揃い、ワーカーが claim できる状態
- `claimed`：あるワーカーが引き受けたが、まだ成果物の生成に着手していない
- `in_progress`：ワーカーがコードを変更している状態
- `blocked`：外部依存、競合、環境問題、または上流タスク未完了により停止中（`blocked_reason` / `blocking_task_ids` の記録が必須）
- `review`：ワーカーが完了を申告し、verifier / supervisor のレビュー待ち
- `verified`：acceptance と証跡の検査を通過したが、まだメインラインへ未マージ
- `merged`：統合検証を通過し、メインラインへマージ済み
- `rejected` / `superseded`：差し戻しまたは別タスクによる置き換えでクローズ

---

## 並列スケジューリングのルール

### 並列実行可能なタスク

以下の条件をすべて満たす場合のみ並列実行を許可します。

- `depends_on` がすべて完了している
- `write_scope` が重複していない
- 共有グローバル状態の変更を含まない
- 受け入れ基準が互いに独立している

### 直列実行が必須のタスク

以下のケースでは必ず直列で実行します。

- 同一のコアファイルを同時に変更する
- 同一の公開契約に影響を与える
- 広範囲のリグレッションを誘発する
- 2 つ目のタスクの設計が、1 つ目のタスクの実装結果に依存している

---

## 監督メカニズム

OrchX における監督とは「タスクが終わったかを見ること」ではなく、「その完了が信頼に足るかを見ること」です。

### Verifier のチェックリスト

各タスクについて、最低限以下を検査します。

1. タスクがスコープ外のファイルを変更していないか
2. acceptance が本当に満たされているか
3. テストが実呼び出し経路をカバーしているか
4. デフォルト経路への配線漏れがないか
5. 見せかけの完了になっていないか

### 見せかけの完了の典型パターン

1. **ファイルは書いたが配線されていない**：adapter や schema を作成しただけで、メインの処理経路に登録されていない。
2. **テストが mock しか検証せず、システム経路を通っていない**：ユニットテストが局所オブジェクトを直接インスタンス化しており、実際の呼び出しチェーンを通過していない。
3. **stub データを返しているだけなのに機能完了とみなされている**：クエリ API が常に空リストを返しているのに、schema とユニットテストがすべて緑になっている。
4. **部分的な成功をそのまま成功や曖昧な失敗として報告している**：一括書き込みで前半だけ永続化され後半が失敗したにもかかわらず、partial result や rollback の説明がない。

---

## 独立プロジェクト化に向けた 3 層構造

1. **Core Runtime**（`src/orchx/`、`scripts/`、`state/`）：タスクカードスキーマ、状態遷移、隔離書き戻し、ロール制約を担当。
2. **Workspace Profile**（`profiles/<profile-id>/`、`templates/`、`config.toml`）：具体的な対象プロジェクトの mission、ディレクトリマッピング、コンテキストを注入し、コアと完全に疎結合に保つ。
3. **Monitor Surface**（`src/orchx/monitoring/`、`web/`）：構造化状態とイベントストリームのみを消費し、「誰が何をしているか」「どこで詰まっているか」「完了を主張しながら証跡が欠けているタスクはどれか」「リスクが高まっていないか」に答える。

参照用ロール定義ファイル：

- [AGENTS.md](../../AGENTS.md)
- [agents/architect.md](../../agents/architect.md)
- [agents/executor.md](../../agents/executor.md)
- [agents/verifier.md](../../agents/verifier.md)
- [agents/click-verifier.md](../../agents/click-verifier.md)

---

## 汎用 Advisory Provider の境界

外部のコード解析ツールや補助検索ツールは、読み取り専用の advisory provider として接続しなければならず、Supervisor の権限を貫通させてはなりません。

- 入力は OrchX の汎用状態（タスクカード、書き込みスコープ、changed files、evidence、audit findings、shadow context）から与えます。
- 出力は advisory report（リスク指摘、候補ファイル、影響範囲、検証提案）とします。
- provider は対象プロジェクトを直接変更できず、`write_scope` を拡張することも、Supervisor に代わってタスクを承認することもできません。

```text
OrchX task/evidence/diff/shadow
  -> advisory provider
  -> supervisor judgment
  -> task card / retry / verify / wait
```

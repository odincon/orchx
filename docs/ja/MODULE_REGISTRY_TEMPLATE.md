# OrchX モジュール台帳テンプレート

[← README に戻る](../../README.ja.md) · [English](../en/MODULE_REGISTRY_TEMPLATE.md) | [简体中文](../zh/MODULE_REGISTRY_TEMPLATE.md) | **日本語**

モジュール台帳（Module Registry）は、大規模プロジェクトにおける機能・責務の全体マップです。profile、対象プロジェクトのドキュメント、あるいはタスクコンテキストの中に配置できます。OrchX コアは構造化タスクカードのみを消費し、特定業務プロジェクトのモジュール構成をハードコードしません。

## レジストリレコード

```yaml
module_id: "<stable-id>"
display_name: "<human name>"
owner_lane: "<lane name>"
status: "draft | active | stable | deprecated"
responsibility: "<one sentence>"
public_contracts:
  - "<contract doc or schema>"
owned_state:
  - "<state source of truth>"
commands:
  - "<mutation command>"
queries:
  - "<read/query API>"
events:
  publishes:
    - "<event>"
  subscribes:
    - "<event>"
indexes:
  - "<derived index/shadow table>"
permissions:
  - "<capability or consent scope>"
audit:
  - "<audit record>"
adapters:
  - "<provider/runtime/storage adapter>"
allowed_dependencies:
  - "<module_id>"
forbidden_dependencies:
  - "<module_id or internal path>"
high_fan_in_files:
  - "<public index/facade/barrel>"
test_gate:
  - "<command or smoke>"
notes:
  - "<risk or migration note>"
```

## サンプル初期レジストリ

以下は汎用的なフルスタックプロジェクトの最小サンプルです。モジュール境界を OrchX の `write_scope` や依存ガードとどのように組み合わせて運用するかを示しています。

### core-contracts

- owner_lane: Contracts Lane
- responsibility: 共通スキーマ、API DTO、および公開エラーエンベロープを所有する。
- public_contracts: OpenAPI / JSON Schema / 型付き SDK インターフェース。
- owned_state: 契約バージョンのメタデータのみ。
- allowed_dependencies: なし。
- forbidden_dependencies: 具象アダプタ、UI コンポーネント、永続化層の内部実装。
- high_fan_in_files: 契約の barrel / index ファイル。
- test_gate: スキーマ検証、契約互換性テスト。

### storage

- owner_lane: Storage Lane
- responsibility: 永続ドメインデータ、ファイル成果物、およびトランザクションを伴うマイグレーションを所有する。
- public_contracts: リポジトリインターフェース、マイグレーションスクリプト。
- owned_state: プライマリデータベースのテーブルおよび Blob ストレージのレイアウト。
- allowed_dependencies: `core-contracts`, `identity`, `audit`
- forbidden_dependencies: UI 状態、外部プロバイダの内部実装。
- test_gate: マイグレーション往復テスト、パストラバーサル回帰テスト、トランザクションロールバックテスト。

### runtime

- owner_lane: Runtime Lane
- responsibility: バックグラウンドジョブ、ビルド、およびサンドボックス化されたタスクの実行ゲートウェイを提供する。
- public_contracts: ジョブ投入、状態照会、キャンセル、実行レシート。
- owned_state: 実行セッションの状態およびレシート。
- allowed_dependencies: `core-contracts`, `storage`, `audit`
- forbidden_dependencies: UI への直接結合、ホスト認証情報の漏洩。
- test_gate: 隔離実行スモークテスト、タイムアウト・キャンセル時のクリーンアップテスト。

### observability

- owner_lane: Observability Lane
- responsibility: 読み取り専用のヘルスチェック、メトリクス、監査ログ、および運用者向けビューを公開する。
- public_contracts: 読み取り専用の状態 API および監査 API。
- owned_state: 運用者 UI の設定値のみ。
- allowed_dependencies: `core-contracts`, audit read models
- forbidden_dependencies: ドメインテーブルの直接変更、生シークレットの露出。
- test_gate: マスキング回帰テスト、読み取り専用認可チェック。

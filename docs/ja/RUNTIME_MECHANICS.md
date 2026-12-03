# OrchX ランタイム機構と不変条件

[← README に戻る](../../README.ja.md) · [English](../en/RUNTIME_MECHANICS.md) | [简体中文](../zh/RUNTIME_MECHANICS.md) | **日本語**

> 注記：本ドキュメントは `src/orchx` のソースコード通読、および実際の大規模フルスタックプロジェクトにおける過去 892 枚のタスクカードの全量実行実測に基づいて整理したものです（業務プロジェクトの識別子は匿名化済み）。
> 位置づけ：OrchX が**実際にどのように動作しているか**、**どの機構が触れてはならない不変条件か**、そして長期運用の実践で露見した**現実的なコストとボトルネック**に答える文書です。

---

## 1. コードマップ

`src/orchx` コアバックエンドは約 4 万行超の純 Python 標準ライブラリコードで構成されており、サブシステムは以下のように分割されています。

| サブシステム | 責務 |
|---|---|
| `supervision` | 監督、ステージ監査、着地監査、全体レビュー、変更要求の修復、autopilot、プロセス回収 |
| `execution` | ワークスペース隔離、ディスパッチ、制御付き書き戻し、失敗パケット、preflight、provider アダプタ、介入配信 |
| `monitoring` | ランタイム観測、HTTP/SSE 監視サーバ、board view-model |
| `state` | タスク・ワーカー・イベント状態のストアおよび読み取り専用インデックス |
| `cli` | コマンドラインエントリポイントと出力フォーマット |
| `planning` | タスクカード解析、登録、レーン計画、ルールテンプレート architect、モジュール所有権 |
| `domains` | ドメイン契約、イベント、受け入れ検証モデル |
| `policy` | 承認ゲート、権限、スコープガード、モジュール依存および owner ポリシー |
| `knowledge` | shadow 依存インデックス、context refs、ナレッジ検索 |
| `runtime` | worker trace tee とイベントストリームの永続化 |
| `tools` | advisory tool レジストリと決定論的 mock agent ハーネス |
| `prompts` | ワーカープロンプトテンプレートとマーカー契約 |
| `config` | 設定の読み込みとスキーマ検証 |
| `shared` | 共通ユーティリティおよびログ・API のマスキング |

**構造的な事実**：`supervision` + `monitoring` のコード量は、`execution` より約 **70%** 多くなっています。
OrchX のコードの半分以上は実行そのものではなく、**実行を監督するため**に書かれています。これは意図的な設計であり、「制約は重いが安定している」という性質の直接的な源泉です。

---

## 2. コア抽象

### 2.1 Task Card 契約

`src/orchx/planning/task_contract.py` で定義されています。

```python
DISPATCH_TASK_CONTRACT_FIELDS = [
    "task_kind", "owner_domain", "module_owner",   # 所有権
    "goal",                                        # 目標
    "write_scope", "forbidden_scope",              # 境界 ← 並列モデル全体の土台
    "input_contracts", "output_contracts",         # インターフェース
    "affected_tests", "acceptance",                # 受け入れ条件
]
```

必須フィールドが欠けている場合 → `task_contract_status()` が `contract_fields_missing` を返し → タスクはディスパッチ不可となります。
例外：`legacy_readonly` フラグが付いたタスクは書き込み契約チェックをスキップします（`task_is_legacy_readonly`）。

`write_scope` / `forbidden_scope` は、「このワーカーが触れてよいファイルはどれか」を機械的に判定可能なアサーションへと変換します。**後続のすべての隔離および書き戻し機構は、この 2 つのフィールドの上に成り立っています。**

### 2.2 3 つの直交ステートマシン

`src/orchx/state/statuses.py` で定義されています。

```text
TaskStatus       draft → pending → ready → claimed → in_progress → running
                 → review → verified → merged
                 ↘ blocked / failed / rejected / superseded

VerifyStatus     unknown → pending → changes_requested → verified / pass / fail
                 ↘ control_plane_blocked          ← 「コードの誤り」と「プラットフォーム障害」を分離

LifecycleStatus  spawning → trust_required → tool_permission_required
                 → ready_for_prompt → prompt_sent → prompt_accepted
                 → running → finished / stale_finish / failed
```

3 つの中でもっとも重要な設計が `LifecycleStatus` です。「モデルプロセスが起動したか」「ツール権限を取得できたか」「送信したプロンプトが受理されたか」を独立した状態として分離することで、OrchX は **「AI が間違えた」** ことと **「AI がそもそも走っていなかった」** ことを区別できます。

実測データもこの設計の価値を裏付けています。496 件の失敗パケットのうち、真の `worker_provider_exit_nonzero` はわずか **3 件（0.6%）** でした。

### 2.3 Provider 中立

`src/orchx/execution/worker_provider.py` は外部 CLI モデル（Codex、Claude、ローカルモデルなど）の接続を抽象化しています。モデルを入れ替えてもオーケストレーションのロジックを変更する必要はなく、失敗は具体的な provider に帰属できます。承認や完了判定も特定のモデルブランドに依存しません。

---

## 3. 実行と制御付き書き戻しフロー

```text
Task Card 契約検証
        ↓
capture_task_fence            isolated_workspace.py       タスクフェンスのスナップショット取得
        ↓
prepare_workspace             isolated_workspace.py       ソースワークスペースのロック取得
  └─ materialize_git_worktree isolated_workspace.py       git worktree の実体化
  └─ apply_dependency_mounts  isolated_workspace.py       必要に応じて node_modules/.venv 等をマウント
        ↓
build_base_hashes             isolated_workspace.py       write_scope 内ファイルのベースラインハッシュ生成
        ↓
boundary レベル分類           boundary.py                 4 段階のサンドボックス強度
        ↓
Provider 実行                                             ワーカーが隔離ワークスペース内で作業
        ↓
validate_task_fence           isolated_workspace.py       フェンスの有効性検証（失効チェック）
        ↓
isolated_scope_violations     isolated_workspace.py       スコープ外変更の検出
        ├─ 越境あり → scope_expansion_request_for_violations  権限拡張リクエスト生成（自動許可しない）
        └─ 適合 ↓
sync_back                     isolated_workspace.py       制御付き書き戻し（base_hashes と照合）
        ↓
finalize_sync_back            isolated_workspace.py
write_sync_back_receipt       isolated_workspace.py       署名付きレシート出力
```

**中核にあるのは `prepare_workspace` → `sync_back` のペアです**。ワーカーはメイン作業ツリー上では一切作業せず、独立した `git worktree`（またはコピー複製）の中で作業します。完了後に制御付きで書き戻しを行い、その際に `base_hashes` をファイル単位で照合して、スコープ外の変更は直接適用せず `violations` へ振り分けます。

これこそが、複数タスクを並列実行しても互いに破壊し合わないための**物理的な保証**であり、ワーカーの自発的な規律には依存しません。

### 3.1 境界レベル

`src/orchx/execution/boundary.py`：

```python
HARD_JAIL = "hard_jail"
SOFT_ISOLATED = "soft_isolated"
ADVISORY = "advisory"
SOFT_ISOLATED_REVIEW_ONLY = "soft_isolated_review_only"
```

`SOFT_ISOLATED_REVIEW_ONLY` は物理的に書き戻しを禁止するモードで、読み取り専用のレビュータスクに用いられ、証跡には `boundary_review_only_no_sync_back` として記録されます。

### 3.2 並列度ゲート

`src/orchx/supervision/parallel_safety.py`：

```python
def effective_worker_parallel(config, requested):
    if requested <= 1 or shared_worktree_parallel_allowed(config):
        return requested
    return 1        # 隔離未有効 → サイレントに直列実行へフォールバック
```

設計意図：**共有作業ツリー上での複数ワーカーによる並列書き込みを許すくらいなら、直列実行へ退化するほうを選ぶ。** 並列実行が有効になっていないと感じた場合は、まず `parallel_safety_record()` が出力する `reason` フィールドを確認してください。

---

## 4. パス分類と厳格成果物

`src/orchx/policy/scope_guard.py`：

```text
classify_path(p) → "evidence" | "test" | "gate" | "docs" | "config" | "source"
```

このうち `evidence` / `test` / `gate` は **strict artifact**（厳格成果物）として追加の保護を受けます。

- `is_strict_artifact_path()` — 判定
- `strict_artifact_delete_changes()` — **削除をブロック**
- `split_strict_artifact_violations()` — 違反を strict / ordinary に振り分け

**設計意図**：ワーカーがゲートを緑に通すために、テストを削除したり、証跡を消したり、テストや CI 設定を改ざんしたりする行為を防ぐためです。

**既知のコスト**：証跡ディレクトリは増加する一方となり、過去の蓄積は自動的には回収されません。これは欠陥ではなく、意図的なトレードオフです。

---

## 5. 過去の実践データ（実タスクカード 892 枚のサンプル）

以下のデータは、OrchX が大規模なフロントエンド・バックエンドのフルスタックプロジェクトを長期間駆動していた際の全量状態ログ（2026-07 時点の集計）に基づいています。

### 5.1 タスク総数と状態分布

サンプル総計 **892 タスク**：

| 状態 | 件数 | 割合 |
|---|---:|---:|
| `verified` | 569 | 64% |
| `superseded` | 125 | 14% |
| `ready` | 83 | 9% |
| `blocked` | 73 | 8% |
| `review` | 41 | 5% |
| `rejected` | 1 | 0.1% |

### 5.2 リトライコスト

`attempts` 記録が残る 817 タスクで合計 **1,433 回の実行**が行われました。実行記録のあるタスクの約 70%（575 件）は 1 回のみの実行で終えていますが（注：1 回のみの実行は 1 回での検収合格とは同義ではありません）、少数のタスクがロングテールのリトライに陥り（最多 35 回）、7 回以上リトライした 23 タスクだけで合計 287 回の実行を消費しています。全体のリソース消費としては、厳格な制約と複数ロールによる複層確認の総合コストは通常のシングルスレッド開発の約 5〜6 倍でした。

### 5.3 タスク粒度がリトライ倍率に与える影響

| フェーズ | 実行回数 | 対象タスク数 | リトライ倍率 |
|---|---:|---:|---:|
| 1 か月目（細粒度タスク） | 643 | 364 | 1.77x |
| 2 か月目（細粒度タスク） | 701 | 445 | 1.58x |
| 3 か月目（粗粒度タスク） | 89 | 9 | **9.89x** |

3 か月目はわずか 9 タスクを進めるのに 89 回もの実行を消費し、リトライ倍率は前期の 6 倍以上に跳ね上がりました。変化した変数はアーキテクチャではなく**タスク粒度**です。`write_scope` が広がり、単一タスクの実行時間が延びると、並列ワーカーが同じファイルに衝突してベースラインハッシュ競合を起こす確率が非線形に上昇します。

### 5.4 失敗の内訳

496 件の構造化失敗パケットの分布は以下の通りです。

| reason | 回数 | 割合 |
|---|---:|---:|
| `isolated_write_scope_violation` | 199 | 40% |
| `isolated_workspace_sync_back_blocked` | 151 | 30% |
| `hash_conflict` | 60 | 12% |
| `strict_artifact_scope_violation` | 24 | 5% |
| `strict_artifact_delete_guard` | 24 | 5% |
| `immutable_evidence_path_violation` | 16 | 3% |
| `sync_back_delete_guard` | 11 | 2% |
| `stale_task_attempt` | 6 | 1% |
| `worker_provider_exit_nonzero` | **3** | **0.6%** |
| `source_guard_blocked` | 2 | 0.4% |

**境界制御に分類される失敗パケットは合計 97.8%（485 件）、provider プロセスの非ゼロ終了は 0.6%（3 件）でした。**
> 集計口径の注記：上記は実際のエンジニアリング運用ログにおける構造化失敗原因の分類であり、変数を厳密に統制したモデル能力ベンチマークではありません。97.8% が境界制御によるブロックであることは「すべての誤りがモデルと無関係である」ことを意味せず、0.6% の非ゼロ終了も「99.4% のコード正答率」を意味するものではありません。

もっとも、控えめに見積もったとしても、このデータは明快な事実を示しています。強い制約下でのマルチエージェント協調において、観測されるブロックの大半は書き込みスコープ逸脱、ランタイム生成物による汚染、並列ハッシュ競合、証跡ガードに起因します。実際に `isolated_workspace_exclude` を適切にメンテナンスしたことで、スコープ外誤検知を 90% 以上削減できました。

### 5.5 単一ファイル状態の肥大化特性

長期稼働後、単一ファイルの `state/tasks.json` は 67.3 MB まで肥大化しました。そのうち **87% は過去の失敗記録（`attempts`、`failure_packets`、`evidence*`）** であり、真にアクティブなタスク契約は 2% 未満でした。これは、長期稼働するオーケストレーションシステムをさらに発展させるのであれば、過去の試行履歴とホットパスのタスク契約を分離してシャーディング保存すべきであることを示しています。

---

## 6. 不変条件リスト

以下の 8 つの機構が OrchX のランタイム正当性保証を担っています（詳細は [INVARIANTS.md](INVARIANTS.md) を参照）。

| # | 不変条件 | 実装箇所 | 防ぐ失敗モード | 破られた場合の結果 |
|---|---|---|---|---|
| 1 | ワーカーは隔離 worktree 内でのみ作業する | `prepare_workspace` (`isolated_workspace.py`) | 複数ワーカーによる相互上書き | 並列実行時にメイン作業ツリーが破損する |
| 2 | 書き戻し前にベースラインハッシュをファイル単位で照合する | `build_base_hashes` + `sync_back` | 他者の変更のサイレント上書き | 並列ブランチの作業成果が失われる |
| 3 | スコープ外の変更を自動承認しない | `isolated_scope_violations` | ワーカーによる無関係モジュールへの越権変更 | 境界が崩壊し、モジュール結合が制御不能になる |
| 4 | strict artifact の削除を禁止する | `strict_artifact_delete_changes` (`scope_guard.py`) | ゲート通過のためのテスト・証跡の削除 | ワーカーが自らゲートを迂回できてしまう |
| 5 | タスクフェンスにより古い書き戻しを防ぐ | `capture_task_fence` / `validate_task_fence` | 置き換え済みタスクの完了後に古い結果が書き戻される | 完了済みの作業が巻き戻される |
| 6 | ワークスペースのメタデータに署名する | `sign_metadata` / `metadata_signature_status` | メタデータ改ざんによる成功の偽装 | 監査チェーンが無効化される |
| 7 | ソースワークスペースの実体化時にロックを取得する | `source_workspace_lock` | 並列な `git worktree add` の衝突 | git インデックスが破損する |
| 8 | 隔離が無効な場合は並列度を 1 にフォールバックする | `effective_worker_parallel` (`parallel_safety.py`) | 共有作業ツリー上での並列書き込み | #1 と同じ |

---

## 7. まとめ

> OrchX は「AI に作業させること」を、**契約・境界・フェンス・レシート・原因帰属可能な失敗を備えた制御付きトランザクション**へと変換します。
> AI が正しく振る舞うことは前提とせず、どこかで必ず越境するか、古い結果を返すか、そもそも起動に失敗すると仮定し、それぞれの失敗モードに対して構造化された着地先を用意しています。

代償は、重い監督コード、高いタスクカード維持コスト、そしてデフォルトで増加し続ける証跡ストレージです。一方で得られる利益は、大規模言語モデルがまだ十分に信頼できない段階であっても、多系統の並列改修において高い決定性を保てることです。

**品質はレビューで作り込むものではない。この境界メカニズムが、低品質な変更を物理的に着地させないのだ。**

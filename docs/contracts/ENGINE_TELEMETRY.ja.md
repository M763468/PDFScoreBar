# エンジンの構造化テレメトリ契約

<!-- translation: {"original":"ENGINE_TELEMETRY.md","source":{"sha256":"26791ba44b6eefb16044513809672f29a2d6e1cfcddce17d3cba0fa083e5e0c9"},"state":"reviewed"} -->

[English / 原文](ENGINE_TELEMETRY.md)（英語正本）

翻訳元: same PR / SHA-256 `045d547ba9588702bd90346b7e157c57f881b1a5d954e4f804e512972b78b86b`。状態: `reviewed`。全文の意味・制約・例外を原文と照合し、日本語の可読性も確認済み。

> **状態: エンジンジョブ契約 v1を基盤とするIssue #339の構造化テレメトリ契約。**
>
> シリアライズされたjob/result/error境界は[エンジンジョブ契約](ENGINE_JOB_CONTRACT.ja.md)、終端ライフサイクルの意味は[ライフサイクル契約](ENGINE_JOB_LIFECYCLE.ja.md)で定義する。本書は、エンジンの呼び出し側が使う安定した進捗、粗粒度の時間計測、任意のリソース観測の語彙を定義する。

再利用可能な実装は `src/pipeline/engine_telemetry.py` にある。現在の設定起点の `run_pipeline()` は、明示的に要求された場合に同じ構造化イベントを出せる。これは引き続き設定起点のランナーであり、`src.pipeline.engine_executor.PipelineJobExecutor` が別のv1 アダプターである。

## 1. 設計境界

構造化テレメトリは、エンジンの観測用の窓口である。別の実行契約になったり、呼び出し側に `pipeline.log` の解析を要求したりしてはならない。

契約は次の3層を分ける。

1. **公開進捗イベント**: CLI、ワーカー、デスクトップアプリ、サービスアダプター向けの、小さく安定したProgressEventレコード。
2. **コンパクトなジョブテレメトリサマリー**: `JobResult.resources` への射影やデバッグ成果物に適した、ステージの実時間と任意のリソースピーク。
3. **開発者用プロファイリング・トレース**: Issue固有の詳細トレース、CUDA プロファイリング、サブプロセスログ、内部パス。これらは診断用のままであり、公開の進捗フィールドではない。

テレメトリは、detector、HOMR、グルーピング、番号付け、MMR、補正、成果物公開の意味を変更してはならない。

### 1.1 受理とエンジン開始

v1 エンジンの進捗ストリームは、エンジン実行開始時に始まる。最初のジョブレベルイベントは `job_started` であり、`job_accepted` という `ProgressKind` は意図的に設けない。

リクエストの受付・受理は、呼び出し側、ワーカー、キュー、将来のサービスラッパーが担う。ラッパーは自身のライフサイクルでaccepted/queued状態を公開してよいが、それを新しいv1 エンジン `ProgressEvent` 種別としてシリアライズしてはならない。これによりキューへの受付の意味を1ジョブエンジン契約の外に保ちつつ、外部アダプターに対してaccepted -> startedの境界を明確にする。

## 2. 安定したProgressEvent語彙

Issue #339は、新しいv1 列挙型値やステージレジストリ値を追加しない。既存の閉じたv1語彙を引き続き正とする。

イベント種別:

- job_started
- stage_started
- stage_progress
- stage_completed
- job_succeeded
- job_review_required
- job_failed
- job_cancelled

ステージ ID:

- job
- input_validation
- pdf_render
- score_detection
- measure_construction
- measure_number_recognition
- correction_application
- numbering
- artifact_materialization

これらは呼び出し側向けの作業単位であり、内部関数名ではない。dense detectorのサブプロセス名、モデルファイル名、実行ディレクトリ名、Issue固有のプロファイラースパン名を必須の進捗フィールドにしてはならない。

### 2.1 v1の追加的テレメトリフィールド

Issue #339は、ProgressEventに2つの任意フィールドを追加する。

- elapsed_ms: 完了した粗粒度スパンまたはジョブ終端イベントの、非負整数の実経過時間。
- detail_code: イベントの詳細を示す、空でない名前空間付きの機械可読値。

どちらも、[エンジンジョブ契約](ENGINE_JOB_CONTRACT.ja.md)の互換性方針に従う追加的なv1フィールドである。読み手は、どちらかが欠けても引き続き動作しなければならない。

`detail_code` は意図的に開いた文字列名前空間とする。利用側は文書化されたコードを認識してよいが、将来の未知のコードも許容し、契約バージョンの失敗と扱ってはならない。

現在の設定起点のコードには次がある。

| コード | 意味 |
| --- | --- |
| pdf_render.page_prepared | メモリ内のレンダリング・リサイズ済みページが1つ準備できた。そのページのレンダリング完了直後に出力する |
| detection.source_generation_and_scoring | dense/standard 検出の粗粒度スパン |
| detection.sr_completed | 拡大した楽譜画像の一括準備と検証が完了し、楽譜認識は継続中 |
| detection.source_page_completed | 1ページ分の検出用ソースデータを回収して検証した。score_detectionは継続中 |
| measure_construction.page_completed | 1ページの基礎構築・番号付け処理が完了した |
| mmr.page_completed | 準備済みの1ページでMMR バッチ出力が完了した |
| mmr.skipped_missing_numbering_base | 必須の基礎番号付け成果物がなく、MMRがそのページを処理できなかった |
| numbering.page_completed | 1ページの最終番号付け処理が完了した |
| page_skipped.user_excluded | 報告対象ステージで、呼び出し側・運用者の除外指定により意図的にそのページをスキップした |

未知の詳細 コードは、追加的な観測であり、新しい終端状態ではない。

### 2.2 警告とスキップページ

ジョブの実行中に有用で、公開用に安全な警告は、安定した名前空間付き `detail_code` と、意味のある場合には `page_number` を付けた `stage_progress` イベントとして提示してよい。進捗ストリームに任意の診断文、内部パス、スタックトレースは含めない。

終端での警告保持は、引き続き `JobResult.warnings` が担う。その安定した `code` / 呼び出し側向けに安全な `message` 契約は、[エンジンジョブ契約](ENGINE_JOB_CONTRACT.ja.md)で定義する。したがって、進捗詳細は観測であり、終端結果の代わりではない。

スキップページの詳細にも同じ規則を適用する。`page_skipped.user_excluded` のようなスキップだけでは、失敗、レビュー必須、成功のどれも意味しない。終端状態は、ジョブに使うものと同じライフサイクル・結果判定で決定する。

## 3. 順序と終端の意味

v1の順序規則は変更しない。

- 1つのストリームは1つのjob_idを含む。
- sequenceは厳密に増加する。
- 終端イベントの後にイベントは続かない。
- 終端進捗種別は、終端JobStatusから導出する。

`TelemetryRecorder.terminal()` は、次のとおり正確にマッピングする。

| JobStatus | ProgressKind |
| --- | --- |
| succeeded | job_succeeded |
| review_required | job_review_required |
| failed | job_failed |
| cancelled | job_cancelled |

実行期限と明示的なキャンセルの解釈は、引き続き[ライフサイクル契約](ENGINE_JOB_LIFECYCLE.ja.md)が担い、テレメトリが再定義してはならない。

設定起点の `run_pipeline()` を直接呼び、レコーダーを自身で所有する場合は、正常に処理から戻った場合を `job_succeeded`、未処理の通常例外を `job_failed` として報告する。EngineErrorは構築せず、`review_required` を推定しない。対して現在の `PipelineJobExecutor` は、自身の `telemetry_recorder` を渡し、成果物の公開・クリーンアップ後の終端出力を担う。その判定には、JobResultと同じsucceeded/failedを使う。現在はreview_requiredやcancelled結果を生成しないが、これらは引き続きv1 レコーダー・契約で対応する値である。

## 4. 進捗の単位

ページ単位の進捗は、現在の実行境界において正確な値を把握できる箇所でのみ報告する。

`page_number` は、そのステージが報告する作業集合内の1始まりの通し番号である。元PDFのページインデックスが連続するという保証ではない。設定起点のランナーが順序付きのパイプラインページ集合を収集した後は、下流の構築・MMR・番号付けステージが同じページ通し番号を使う。

前処理の作業集合は異なっていてもよい。たとえば、現在の設定起点のランナーはPDF レンダリング後に `page_limit` を適用するため、`pdf_render` が報告する準備済みページ数は、後続ステージが処理する数より多くなり得る。したがって呼び出し側は、ページ通し番号をステージ間で共通の元ページ識別子と扱わず、各イベントの `stage_id`、`completed_units`、`total_units` を組み合わせて使わなければならない。

completed_units / total_unitsがある場合:

- どちらも整数である。
- completed_units <= total_unitsである。
- `unit` は作業単位を示し、現在は通常 `page` である。

呼び出し側はcompleted_units / total_unitsを表示してよいが、ページごとの作業量が同じとは仮定してはならない。特にdense ソース生成やモデル処理はフェーズごとのバッチになり得て、ページの処理コストも大きく異なる。UIが動いているように見せるためだけに、架空の滑らかな進捗率を出してはならない。

そのため、現在のdense 検出境界は、内部の全ページSR・ページ別ワーカーグラフを均一なページカウンターに見せかけず、粗粒度のscore_detection スパンとして報告する。

このスパン内の `detection.source_page_completed` は、ページ別の検出用ソース生成という一部の作業単位を表す `stage_progress` イベントである。`completed_units` / `total_units`（unitは`page`）はエンジンが回収して検証したページ結果の数で、`page_number` はその最新の通し番号である。`score_detection` 全体の完了率ではない。両者が等しくなった後も、hybrid consensus、dense候補の再構成、CNN scoringが続く。結果は入力順に回収するため、複数ワーカーでは先に終わった後続ページも、前のページの回収後に報告する。失敗・取り消しになったページは数えず、dry runではこのイベントを出さない。先行するSRバッチ（`detection.sr_completed` まで）、最初のページ結果までの処理、最後のページ結果より後の処理には、途中の通知がない。

## 5. 時間計測の意味

elapsed_msは、粗粒度のエンジン処理区間の前後で単調増加クロックを使って計測した実経過時間を表す。

これは意図的にCUDA カーネルの時間計測とはしない。

- 公開テレメトリは `torch.cuda.synchronize()` を呼ばない。
- CUDA イベントを挿入しない。
- 非同期GPU実行をプロファイラー相当のモデル推論時間として読み替えない。

これにより構造化進捗を軽量に保ち、テレメトリを得るためだけにGPU スケジューリングを変更することを避ける。GPU同期を正しく反映した詳細な処理時間の内訳分析は、過去の #281の方法論など、開発者用プロファイリングの作業とする。

例外によって終了したステージは、コンパクトサマリーに `state = aborted` として保持し、誤ったstage_completedイベントを出さない。その後、ジョブは適切な失敗・キャンセルの終端イベントを出せる。

## 6. リソースサマリー

リソースサンプリングは、**明示的な有効化が必要**である。通常の本番・設定起点実行では無効とする。

有効にした場合、ResourceSamplerはCUDA同期を行わず、可能な範囲で定期的にサンプリングする。

- psutilが利用可能なら、再帰的なプロセスツリーのRSSとCPU使用率
- サンプリングしたプロセスPIDをnvidia-smiのcompute-app集計と対応させた、プロセスツリーのGPUメモリ
- nvidia-smiによるデバイスレベルのGPU使用率

コンパクトな数値射影には、JobResult.resourcesと互換な次のフィールドを使う。

- wall_time_seconds
- progress_sink_error_count
- resource_sample_count
- resource_sample_interval_seconds
- プロセスツリー計測が可能な場合のpeak_process_tree_rss_bytes
- プロセスツリー計測が可能な場合のpeak_process_tree_cpu_percent
- プロセスツリー計測が可能な場合のpeak_process_count
- NVIDIAのプロセス集計が可能な場合のpeak_gpu_memory_bytes
- NVIDIAのデバイスサンプリングが可能な場合のpeak_device_gpu_utilization_percent

すべて、v1 JobResult.resourcesが要求する有限かつ非負の数値である。

サンプリングは観測用であり、強制クォータの仕組みではない。定期サンプリングでは短いスパイクを見逃し得る。またデバイス使用率には、共有GPU上の無関係な処理が含まれ得る。CPU/RAM/GPU/ディスクの強制上限は、引き続き[入力安全性契約](ENGINE_INPUT_SAFETY.ja.md)と[ライフサイクル契約](ENGINE_JOB_LIFECYCLE.ja.md)に基づくワーカー・コンテナの責務である。

実装は意図的にpsutilを任意依存とする。任意の計測元がない場合、エンジンジョブを失敗させず、対応するピークフィールドを省く。

## 7. コンパクトサマリー

`TelemetryRecorder.summary()` は次を生成する。

- schema pdfscorebar.engine.telemetry_summary.v1
- job_id
- 安定したステージ ID、経過ミリ秒、completed / aborted状態を含む粗粒度のstage_spans
- 数値のresources オブジェクト

サマリーに内部実行ディレクトリのパス、モデルパス、サブプロセスのコマンドライン、生ログを含めない。現在のPipelineJobExecutorは、数値のリソース射影をJobResult.resourcesへコピーし、デバッグプロファイルでは、より詳細なサマリーをデバッグ成果物として保持する。

進捗シンクの失敗は楽譜処理から分離し、progress_sink_error_countへ計数する。観測側の失敗によって、本来は正常な楽譜処理を黙って異なるdetector/MMR結果にしてはならない。

## 8. 現在の設定起点の統合

`src.pipeline.main.run_pipeline()` は、現在、任意引数として次を受け付ける。

- on_progress
- telemetry_summary_path
- sample_resources
- resource_sample_interval_seconds
- telemetry_recorder（エグゼキューター所有のレコーダー）

どれも要求しなければTelemetryRecorderを構築せず、既存のパイプライン実行経路が既定のままとなる。エグゼキューター所有のtelemetry_recorderと、on_progress、telemetry_summary_path、sample_resourcesは同時指定できない。このモードでは、終端出力、レコーダーのクローズ、サマリー保持をエグゼキューターが担う。

リポジトリ内CLIは、対応する明示的有効化用フラグを公開する。

~~~bash
python -m src.pipeline.main \
  --config configs/dense_full_pipeline.yaml \
  --progress-jsonl artifacts/progress.jsonl \
  --telemetry-summary artifacts/telemetry.json
~~~

リソースサンプリングは別途有効化する。

~~~bash
python -m src.pipeline.main \
  --config configs/dense_full_pipeline.yaml \
  --progress-jsonl artifacts/progress.jsonl \
  --telemetry-summary artifacts/telemetry.json \
  --sample-resources
~~~

明示的なtelemetry サマリーパスなしでリソースサンプリングを有効にした場合、設定起点のランナーは、サンプル値を捨てずに実行ディレクトリ内の `telemetry.json` としてコンパクトサマリーを保持する。

JSONL進捗は機械可読であり、コンソール・ファイルログの文言から独立している。診断用pipeline.logは引き続き開発者に役立つが、呼び出し側の状態契約ではない。

## 9. 検証と非影響契約

対象を絞ったテストは次をカバーする。

- 追加的なProgressEventのシリアライズ
- 厳密なsequence・終端の挙動
- 正確なJobStatus -> 終端ProgressKindマッピング
- 終端後にイベントがないこと
- 中断ステージの挙動
- 進捗シンク失敗の分離
- JobResult.resourcesの互換性
- 現在のrun_pipeline()の既定無効の挙動
- 現在の設定ランナーによる成功・失敗の終端出力

テレメトリ統合は、モデル・ランタイム選択、detector閾値、画像形状、グルーピング/MMR/番号付け規則、成果物公開規則を変更しない。既定の実行ではレコーダーを構築しない。明示的に有効にする粗粒度の時間計測はホストの単調増加クロックだけを使う。任意のリソースサンプリングは観測用のホスト・NVIDIA問い合わせを使い、GPU処理を同期しない。

現在の実装はパイプライン・オーケストレーターに触れるため、テレメトリが既定無効であっても、リポジトリ検証方針は該当するパイプラインスモークテストを要求する。このスモークテストが検証するのは接続・ランタイム互換性であり、数値精度の変更を主張することとは異なる。

候補生成、ルーティング、数値的挙動、出力の意味が変わらないため、この観測だけの契約変更でdetector/full68精度再実行を行う因果的な必要性はない。今後、数値に敏感なGPU カーネル内へテレメトリを移す、プロセス・モデルの寿命やスケジューリングを変える、出力を変える場合は、[検証方針（英語・未翻訳）](../dev/VALIDATION_POLICY.md)に従って検証分類を見直さなければならない。

## 10. ローカルブラウザーの進捗表示（#561）

`ProgressEstimate` は v1 イベントと呼び出し側が渡す工程順を使います。ランチャーは
成果物準備の2区間をまとめ、エンジン成功通知後にローカル公開を加えます。
`detection.sr_completed` で検出の計測を区切ります。工程表示の番号は共通です。
工程順が変わった場合は観測した工程を表示し、残りの工程と推定を不明にします。
終端状態は保存された `result.json` に従います。

ワーカー開始から公開の確認までを単調時計で測ります。成功した全工程の計測を最大50件、
結果フォルダー内のローカル JSON に保存します。実行環境の識別子、設定・重複除外用の
入力ダイジェスト、対象ページ数、描画画素数、セッション初回成功の別、工程時間を保持します。
実行環境の識別には配布ビルドの情報と NVIDIA GPU 1台およびドライバー情報が必要です。
履歴が非互換・読み込み不能・保存不能でも、通常どおり結果を公開します。
履歴はジョブ API で公開しません。

現在の入力を除く別譜面から、ページ数・ページあたり平均画素数・最大ページ画素数の
比の最大値で近い3件を選びます。それぞれの比の上限は1.5で、実測時間を直接使います。
画像準備が残っている段階では、参照実績にセッション初回とその後の両方を必要とします。
画像準備の終了通知後は、以降の検出と後続工程を画像準備の時間と分けて推定できます。
セッション内の実行順は GPU キャッシュのヒットを表しません。

各実績の現工程の時間から現工程の経過を引き、後続工程の実測を足します。その最小値と
最大値を、観測した幅の半分だけ外へ広げて推定範囲にします。現工程が観測最大時間に
その幅の半分を加えた時間を超えたとき、または範囲の幅が60秒と残時間中央値の半分の
うち大きい方を超えたときは推定を表示しません。全体進捗は完了工程の実測を、完了実測と
未完了工程の予測中央値の合計で割った値です。公開までは99%を上限とし、工程の境界で更新します。
待機列の先頭には実行中ジョブの推定範囲を使用できます。最終通知からの時間は通知受領間隔です。

最新のイベントが `detection.source_page_completed` の間、`activity` は
`detection_source_pages: true` を持ち、`progress` のページ数がページ別ソース生成の数であることを
示します。ブラウザーはそのように表示します。このイベントは計測区間を分けず、推定と計測履歴を
変えません。最終エンジン通知からの時間だけが更新されます。

`GET /api/jobs` は実行中のジョブに `activity` で工程と時間を返します。
`remaining_seconds` と、待機中の `start_remaining_seconds` は秒単位の上下限の組か null です。
ブラウザーでは分単位に外側へ丸めて表示します。補正は既存レビューサービスの要求と排他を使用します。

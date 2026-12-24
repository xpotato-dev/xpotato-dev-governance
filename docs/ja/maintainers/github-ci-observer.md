# 信頼済みホストで GitHub CI の証跡を取得する（任意機能）

通常の XDG CLI とローカル検証に、GitHub、`gh`、鍵、サービス、管理者権限は不要です。`devgov.github_ci` は、別途選定した信頼できるホストで、必要な場合だけ使う**読み取り専用**の証跡取得機能です。リポジトリの設定変更、信頼関係の初期化、受領証の発行・署名、マージの認可、マージや公開は行いません。

## 対応範囲

まずは、同一リポジトリ内の GitHub ホスト型 `pull_request` ワークフローを対象にします。1 回の実行試行（attempt）に実ジョブが 1 件だけ存在し、必要な検査の失敗がジョブの失敗になる構成に限ります。REST API のアーティファクト情報は実行には紐づきますが、生成元のジョブ ID とは紐づきません。そのため、成功・スキップ・失敗のいずれであっても、別のジョブを含む試行は保留します。信頼済みホストは、リポジトリ・オーナー・PR の不変 ID、現在の base/head の ref と SHA、検査対象の SHA とソースのダイジェスト、実行 ID と現在の attempt、審査済みのワークフローのパス・ID・Git blob・内容のハッシュ、ジョブのキーと名前、必須ステップ名の順序、project/target/stage/profile/snapshot/gate、予定している発行者を事前に指定する必要があります。

観測できた事実は権限の委任ではありません。ワーカーがこの対象範囲を作成したり、認証付きの通信経路を制御したりしてはいけません。

リポジトリのコードを実行する前に、既存の[証跡採取手順](../../../examples/pr-merge-evidence.yml)を使います。この例では、チェックアウトとアップロードの Action を公式の上流リポジトリの完全なコミット SHA で固定し、マージ情報の記録時には候補のモジュールを読み込まないよう Python の分離モードを使用しています。Action のリビジョンと実行環境は、候補の外部で審査してください。承認済みのワークフローの blob を選び、実際に検査するチェックアウト、順序を含む親コミット、リポジトリとワークフローの識別情報、attempt とジョブの情報を採取し、単一の `pr-merge.json` を `pr-merge-RUN_ID-ATTEMPT` としてアップロードします。採取・アップロードのステップ名は例と同じにし、先頭の 2 件を必須ステップとして設定した後に、本来の必須検査を続けてください。バージョン付きの情報を含まない従来の証跡は、このアダプターでは受け入れられません。実際のジョブでも、同じ検査対象のチェックアウトを維持します。

ワークフローと合否判定の仕組みは独立に審査し、固定・保護しなければなりません。候補自身が作成して内容を申告したワークフローだけでは、CI の信頼性を確立できません。その確定したワークフローから、期待するステップ名を独立に選んでください。

フォーク、異なるワークフロー SHA の再利用可能ワークフロー、失敗を許容するワークフロー（`continue-on-error` を含む）、匿名または不明な識別情報、対応範囲外の証跡形式は保留します。複数ジョブを使う場合は、生成元ジョブとの紐付けについて別途審査済みの契約ができるまで保留します。単一ジョブのワークフローを複数使う場合は、必須ワークフローをそれぞれ独立に指定してください。この観測機能は、他のすべての CI ジョブやゲートまで満たしたとは判定しません。

アダプターは、独立に取得したローカルの Git オブジェクトと既存の `publication.merge_candidate` を使用します。対象は作業ツリーのルートであり、候補のコマンドやフィルターは実行しません。親コミットの順序、ソース全体のダイジェストと変更内容、API の不変 ID と現在の ref の先端、最新の実行と現在の厳密な attempt、必須の実ジョブ・実ステップの結果、承認済みのワークフローの blob とバイト列、対象 attempt 固有で重複がなく期限内のアーティファクト、提供元のダイジェストと取得した ZIP の一致、サイズ制限内の通常ファイルである採取 JSON が 1 件だけあることを確認します。

結果を返す直前に、関係する最新のメタデータを再取得します。実行の head SHA を、実際のチェックアウトの SHA とみなすことはありません。証跡が不足・失効・曖昧・不完全（ページ分割による取得漏れを含む）・不一致・取得不能の場合は `ObservationHeld` になります。代わりの実行や認証主体を選び直すことはありません。

## 読み取り専用の通信経路を接続する

運用者は、ホストが管理する `get(relative_api_endpoint, max_bytes) -> bytes` インターフェースの GET 通信を使用できます。すでに認証済みで独立管理されている GitHub CLI 向けには、任意で `GhGetTransport(absolute_gh_executable, approved_sha256)` も利用できます。実行ファイルのフィンガープリントを検証し、シェルを介さず、上限を設けて github.com に GET を送ります。対話プロンプトや標準エラー出力を抑え、ログイン・トークン取得コマンドを実行したり資格情報を表示したりしません。この接続だけで新たな信頼関係が生じることはありません。

候補からアクセスできない場所で管理してください。指定どおりの attempt・ジョブ・アーティファクトの API を読めなければ保留します。結果の要約、手入力した URL、ワーカーの汎用的な認証で代用してはいけません。公式の[実行](https://docs.github.com/en/rest/actions/workflow-runs)、[ジョブ](https://docs.github.com/en/rest/actions/workflow-jobs)、[アーティファクト](https://docs.github.com/en/rest/actions/artifacts)、[ワークフロー変数](https://docs.github.com/en/actions/reference/workflows-and-actions/variables)の仕様を参照してください。

```python
from devgov.github_ci import GitHubCIObserver, GitHubCIScope, GhGetTransport

# Values from the trusted host's independently approved scope, not PR input.
scope = GitHubCIScope(**host_selected_scope)
transport = GhGetTransport(host_selected_gh, host_selected_gh_sha256)
observation = GitHubCIObserver(trusted_worktree_root, transport).observe(scope)
# Existing publication binding shape; raw evidence remains within the host.
expected = observation.publication
# Preserve observation.evidence_json and observation.capture_archive.
# observation.evidence_sha256 checks that exact observation manifest.
assert not observation.receipt_issued and not observation.evidence_authenticated
```

証跡のマニフェストは正規化したバイト列です。アーカイブは別のバイト列として元のまま保持し、SHA を記録します。候補の外部にある容量制限付きの証跡保管先へ保存し、独立に認可された発行処理の直前に、バイト列と期限を再確認してください。観測機能は署名鍵を検証せず、結果が認証された証跡であるとも宣言しません。また、すべてのテストログの意味を独立に読み解いたり、XDG の `check_report` を作成したり、パッケージを認証したり、規範への適合を承認したり、実際のリリースを支援したりする機能ではありません。審査済みのジョブ定義と、必須テストの実際の結果を確認してください。たとえば Hub の必須 mTLS 検査（TAP の名前が一致すること、スキップがないこと）は、事前に固定したワークフローで失敗時に実行が失敗するステップにしておく必要があります。Windows GUI の失敗を許容した場合、それを成功として報告してはいけません。

信頼された発行者は、保存した証跡、対象ゲートに固有の正確な主体、最新のソースを確認してから、既存の EvidenceAuthority とホストポリシーを使用できます。既存の厳密な形式 `observation.publication` は、返された `expected` と変わらず一致している必要があります。不変 ID、attempt、ワークフロー、blob、ステップ、アーカイブのダイジェストなどの詳細な証跡は、別途保持するバイト列と認証済みの証跡参照に含めます。マージ要求全体では、**revision=head SHA** と **source_sha256=検査対象マージのソース**を紐づけます。check-report の再確認は、元の信頼済み CI 環境で実行しなければなりません。取得した報告書の元のパスを書き換えたり、元の環境で再確認したと主張したりしてはいけません。PublicationController、対象を限定した L0 と規範への適合承認、保護対象の変更に対する独立認可、発行者の管理、ゲートの正確な対応付け、最新状態の再観測、base と head を同時に条件照合して書き込む仕組みは、引き続き別の要件です。標準の GitHub マージ機能で head SHA を指定するだけでは、base は保護されません。このモジュールにマージ操作はありません。

テストは、隔離した実際の Git オブジェクトと合成の API 応答を使用します。確認できるのはデータ形式と拒否の動作までで、配備済みの観測主体の実在や実際の GitHub での証跡取得の成功を証明するものではありません。

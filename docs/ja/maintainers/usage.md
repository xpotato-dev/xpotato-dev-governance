# XDGの利用実績を確認する

[English](../../maintainers/usage.md) | [日本語](usage.md)

XDGを導入するか検討している方と、開発での利用を追う保守担当者向けの記録です。
ここでは、実際の変更に検査を実行した回数と、失敗を受けて修正した事例を確認できます。
利用者の端末から情報を送信する機能はありません。

## XDG自身の開発での実測

2026年12月9日から[0.4.5のmain検証](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48687073256)まで（UTC）の
[Bootstrap checks](../../maintainers/usage-baseline.jsonl)を集計しました。
64回から、PRと重複し得る作業ブランチへのpush 24回を除いています。

| 対象 | 実行回数 | 検証合格 | 検証失敗 | 結果未確認 |
| --- | ---: | ---: | ---: | ---: |
| PR | 22 | 20 | 1 | 1 |
| mainへのpush | 18 | 14 | 0 | 4 |
| 合計 | 40 | 34 | 1 | 5 |

- 40回中35回（87.5%）で検証結果を確認できました。35件はすべて異なるリビジョンで、検査中に対象ソースの変化を検出した例はありません。初期の5回には参照可能な検証結果がなく、CIの合否から補っていません。
- 35件の検証時間の中央値は33.711秒、95パーセンタイルは55.064秒でした。環境の準備や待ち時間は含みません。
- **0.4.5と確認できたのは3回**（PR 2回、main 1回）で、各7項目すべて合格しました。版が不明の12件は版別の集計から外しています。PRとマージ後の実行は別々に数えます。同じ変更が両方に含まれる場合があります。

### 失敗から修正まで確認できた1件

[PR #2の初回検証](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48355421448/job/148487172598)では、7項目のうち受け入れ試験 `CHK-006` が失敗しました。
[パッケージをビルドする処理](https://github.com/Xpotato1024/xpotato-dev-governance/blob/9010a4926fa3082789f52f0eccd66d338074a96b/scripts/acceptance.py#L33)で `setuptools` が見つからないと[エラーログ](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48355421448/artifacts/16311500158)に出ていました。
[開発用の依存関係とCIのインストール手順を修正](https://github.com/Xpotato1024/xpotato-dev-governance/commit/237b6e01df97b82a52a109d0927a0130310cf554)した後、同じ試験を含む[次の検証](https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/48356312574/job/148490383484)で全7項目が合格しました。
これは0.4.5より前の事例です。ログには保存期限があります。照合した `006.stderr.log` のSHA-256は `c7ad5ad82991d6ec7868e98e80f983a67d791f17dd55c70074d4f3df88db2c11` です。

## 別プロジェクトでの試用

同じ保守者の[READMEスキルの変更](https://github.com/xpotato-skills/development/pull/4)を一時クローンに取り出し、0.4.5に既存テストを登録しました。
[0.4.5の導入手順](https://github.com/Xpotato1024/xpotato-dev-governance/releases/tag/v0.4.5)でCLIを用意し、Bashで次の例を実行できます。

```sh
trial="$(mktemp -d)"
git clone https://github.com/xpotato-skills/development.git "$trial"
cd "$trial"
git checkout --detach c61168d3bc96a5434fdd02c324c638fdcc7f514c
xdg init --project-id readme-skill --goal 'Check the skills repository' \
  --criterion 'All six output boundary tests pass' \
  --check-argv '["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"]'
xdg plan --stage local
xdg verify --stage local --pretty
cat .evidence/verification/run-*/001.stderr.log
```

初回は0.268秒で既存テスト6件が合格しました。再実行時にも同じ `source_before.source_sha256`（`765bac048187f5e653bfb686f2642c686ad714fc97dcbe3535a1c42da347927c`）を確認しました。
生成した `.gitignore` と `governance/` が未コミットなので `dirty` は `true` です。先方のリポジトリには追加していません。
この試用で確認したのは既存テストの実行と記録です。テストは生成物へのライセンス表記の混入などを調べます。READMEの読みやすさは測っていません。

## 再集計と継続収集

XDGのリポジトリのルートで、Python 3.10以降を使います。

```sh
python3 scripts/usage_metrics.py summarize docs/maintainers/usage-baseline.jsonl
python3 scripts/usage_metrics.py summarize docs/maintainers/usage-baseline.jsonl --version 0.4.5
```

個々の変更はローカルで検査し、独立レビューを受けます。
レビューした変更をこのリポジトリの `integration/*` ブランチにまとめ、`main` 宛てのドラフトPRを開きます。
レビュー可能に切り替えたときだけ、[Bootstrap](../../../.github/workflows/bootstrap.yml)がテストマージを検査します。
権限のあるクライアントでは `gh pr ready PR番号` を使えます。ワークフローの `GITHUB_TOKEN` ではこのイベントを起動できません。
PR作成、追加コミット、マージやタグのpushでは起動しません。
検査中に公開中のmain、PRのhead、テストマージをイベントのSHAと照合します。
取得できない場合も引き渡しを止めます。マージ時には信頼された発行側が再照合します。
baseまたはheadが変わったら古い実行を再試行せず、ドラフトに戻して再度レビュー可能にします。
[引き渡し](../verification.md)には検査リビジョン、base、headのすべてが一致する合格証跡が必要です。
ブランチ名、スキップ、古い証跡は承認になりません。リリース用の検査、形式検証、継続性の確認は別に行います。

検証が失敗しても集計を試みます。候補の検査ごとに概要欄と `xdg-usage-*` 成果物に1行を保存します。
過去のmainへのpushも集計対象ですが、スキップしたジョブには記録がありません。
スキップしても実行が成功と表示される場合は、集計漏れと判断する前にジョブを確認します。
保存期間は最長90日です。長期比較用には期限前に取得し、レビュー済みの記録を保管してください。
GitHub CLIにログインし、信頼できるチェックアウトでBashから以下を実行すると、ダウンロードできた記録を初回集計に加えられます。

```sh
dest="$(mktemp -d)"
gh api --paginate 'repos/Xpotato1024/xpotato-dev-governance/actions/workflows/bootstrap.yml/runs?per_page=100' --jq '.workflow_runs[] | select(.status=="completed" and .conclusion!="skipped" and (.event=="pull_request" or (.event=="push" and .head_branch=="main"))) | {run:.id,attempt:.run_attempt,event:.event}' > "$dest/runs.jsonl"
gh run download -R Xpotato1024/xpotato-dev-governance -p 'xdg-usage-*' -D "$dest"
mapfile -d '' files < <(find "$dest" -name xdg-usage.jsonl -print0)
python3 scripts/usage_metrics.py summarize --inventory "$dest/runs.jsonl" docs/maintainers/usage-baseline.jsonl "${files[@]}"
```

- 初回分はジョブのログにある `xdg verify --stage pr` のJSONとインストール記録を使いました。各行の `run` は `https://github.com/Xpotato1024/xpotato-dev-governance/actions/runs/<run>` に対応します。以後は `result.json` とインストール済みの版を使います。PRでは実際に検証したマージ用リビジョンを記録します。
- [集計スクリプト](../../../scripts/usage_metrics.py)は実行IDと試行番号が一致する重複を除き、内容が矛盾すれば停止します。再試行は別の1回です。時間の95パーセンタイルは昇順で件数の95%を切り上げた順位の値です。
- `missing` は結果なし、`invalid` は不整合や形式不備などを示し、どちらも合否や時間に算入しません。`check_slots` は計画上の項目数で、`unpassed` には未実行も含めます。収集前のキャンセルや取得期限切れで行自体がない場合、集計が漏れます。上のコマンドは完了した実行一覧と照合します。`coverage.absent` は対応する行のない試行数、`unmatched_records` は実行一覧と対応しない行数です。どちらかが正なら欠落や取り違えを確認してください。
- 集計用の行にはコマンド、ログ本文、作業パス、ユーザー名を含めません。通常のCIログや検査結果は別途管理されます。PRの成果物はそのPRのコードで生成され、真正性は保証されません。検証合格後にデモなどが失敗する場合もあり、CI全体の成否や独立した承認、自動修正の有無は別途確認します。

[再現デモ](../development-demo.md)と別プロジェクトでの試用は上の40回から除外しています。第三者による継続利用や工数削減は未測定です。
今後の利用事例は、同意を得た公開可能なプロジェクトごとに、対象期間・検査したPR数と対象PR総数・失敗した検査と修正差分・再検証結果・独立した受け入れの有無を記録してください。

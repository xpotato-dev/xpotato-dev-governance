# Xpotato Development Governance（XDG）

![XDG：テストの記録とレビュー対象の変更を結び付ける](docs/hero.svg)

[![GitHub Actions: Bootstrap checks on main](https://github.com/xpotato-dev/xpotato-dev-governance/actions/workflows/bootstrap.yml/badge.svg?branch=main&event=push)](https://github.com/xpotato-dev/xpotato-dev-governance/actions/workflows/bootstrap.yml?query=branch%3Amain) [![Release: v0.4.7](https://img.shields.io/badge/release-v0.4.7-6d28d9)](https://github.com/xpotato-dev/xpotato-dev-governance/releases/tag/v0.4.7) [![Python requirement: 3.10 or newer](https://img.shields.io/badge/Python-3.10%2B-0369a1)](pyproject.toml) [![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-475569)](LICENSE)

`xdg verify` で既存のテストを実行し、コマンド・ログ・検証したソースのハッシュを残せます。コミット前の変更も対象です。

**[最初の検証を実行する](#最小の利用例)** · [インストール](#インストール) · [実際の修正を再現する](docs/ja/development-demo.md) · [English](README.md)

追加の作業管理機能では、レビュー済みのファイルが変わると、テストが再び通っても `xdg host sync` で以前のレビューを無効にできます。

## 主な機能

- 目標、受け入れ基準、プロジェクトのルールを`governance/`に記録。
- 検証計画を実行し、JSON形式の結果、コマンドのログ、検証対象のソースを識別する情報を保存。
- CLIまたはMCPから、ファイルや作業に関連する要件とルールを取得。
- 追加の作業管理機能で、未完了作業の保存、許可したコマンドの実行、上限付きの再試行を管理。

## インストール

公開版 v0.4.7 のローカル検査は、Linux または Windows 上の WSL で行います。この開発版を試す場合は、[Windows ネイティブ版の導入手順](docs/ja/windows-local-verification.md)から始めてください。PowerShell で管理者権限や WSL を使わずに検査できます。macOS の実機検証はまだ行っていません。

LinuxまたはWindows上のWSLで、Bash、Git、
[uv](https://docs.astral.sh/uv/getting-started/installation/)を使用します。
uvがXDGのPython環境を管理し、必要に応じてPython 3.12も取得します。導入にはインターネット接続が必要です。
以下の例では、モデルのアカウントやNode.jsは不要です。

[0.4.7](https://github.com/xpotato-dev/xpotato-dev-governance/releases/tag/v0.4.7)を指定してインストールします。

```sh
uv tool install --python 3.12 git+https://github.com/xpotato-dev/xpotato-dev-governance.git@v0.4.7
export PATH="$(uv tool dir --bin):$PATH"
xdg --help
```

これで、このターミナルではディレクトリを移動した後も`xdg`、`xdg-mcp`、`xdg-pre-push`を使えます。
新しいターミナルでも使えるようにするには、`uv tool update-shell`を実行してください。
導入時のトラブルは、[はじめてのプロジェクト](docs/ja/getting-started.md)で説明しています。

## 最小の利用例

同じBashターミナルで次のコマンドを実行します。
一時ディレクトリにGitプロジェクトを作り、加算関数と、`add(2, 3)`が`5`を返すことを確かめる検証を用意します。

```sh
xdg_example_dir="$(mktemp -d)"
cd "$xdg_example_dir"
git init -q

cat > calculator.py <<'PY'
def add(a, b):
    return a + b
PY

cat > check_add.py <<'PY'
from calculator import add
if add(2, 3) != 5:
    raise AssertionError("Expected add(2, 3) to return 5")
PY

xdg --root . init \
  --project-id addition-example \
  --goal 'Add two numbers' \
  --criterion 'add(2, 3) returns 5' \
  --check-argv '["{python}", "check_add.py"]'

git add calculator.py check_add.py .gitignore governance
git -c user.name="XDG Example" -c user.email="xdg-example@example.invalid" \
  commit -qm "Register addition check"

xdg --root . validate
xdg --root . plan --stage local
xdg --root . verify --stage local --pretty
```

`init`は`governance/`を作成し、コミットは例の初期状態を記録します。
`init`の出力にある外部ホスト（external host）は、後述する追加の作業管理機能の案内です。
この例の検証にはホストの設定は不要です。
`validate`は設定を確認し、`plan`は実行予定のコマンドを表示します。
`verify`は`{python}`をXDG自身のPythonに置き換えて`check_add.py`を実行し、`"status": "pass"`と
`"program_completion_authorized": false`を含むJSON形式の結果を返します。
結果とコマンドのログは、例のプロジェクト内の`.evidence/verification/`に保存されます。
検証全体の成否は最上位の `status`、検証前のソースのハッシュは `source_before.source_sha256`、結果の保存先は `report_path` で確認できます。
`.evidence/` はGitの管理対象外です。別の環境に引き継ぐときは、機密情報の有無を確認し、必要な記録を別途共有してください。

この例で検証するのは`add(2, 3)`だけです。実際のプロジェクトでは、要件を確かめられる検証を選び、
製品の完了判断には独立した受け入れも行います。
検証の失敗、実装の修正、再実行による成功までの実習は、[はじめてのプロジェクト](docs/ja/getting-started.md)を参照してください。

## 既存のテストを使う

Gitにコミットがあり、`governance/` がまだない信頼できるプロジェクトのルートで実行します。
次は `tests/` にPython標準ライブラリだけを使う出力テストがある例です。
ID、目標、合格条件、検証コマンドを自分のプロジェクトに合わせてください。
`{python}` はXDGのPythonです。追加の依存があれば、プロジェクト用の実行ファイルを指定します。

```sh
xdg init --project-id export-checks --goal 'Preserve exported data' \
  --criterion 'Export tests pass' \
  --check-argv '["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"]'
xdg plan --stage local
xdg verify --stage local --pretty
```

`init` は `governance/` を作り、必要な除外設定を `.gitignore` に追加します。既存の設定は上書きしません。
`plan` でコマンドを確認してから検証し、`report_path` と同じディレクトリの標準エラーログで、
想定したテストが実際に走ったかを確認してください。テストが0件でもunittestは成功する場合があります。
設定を共有する前に差分を確認し、設定をコミットしたら、その版でもう一度検証します。

導入済みなら `init` をやり直す必要はありません。XDGをインストールしただけでは、検証しないまま変更を送れてしまいます。
[push や CI で現在のコミットの検証記録を必須にする方法](docs/ja/verification.md)を参照してください。
必要に応じて導入するブランチ用フックが確認するのはローカル計画であり、公開の承認ではありません。

## 作業の自動実行

追加の作業管理機能を使うには、プロジェクトの作業ディレクトリ外に置くデータベース、権限のルール、
実行コマンドまたはモデルの設定、信頼できるレビューの証拠が必要です。
無人で継続するには定期実行も設定します。インストールだけでエージェントが起動することはありません。
設定は[ローカルでの作業管理](docs/ja/local-host.md)と[運用](docs/ja/operations.md)を参照してください。

コマンドは、作業管理機能を実行するOSユーザーの権限で動きます。
隔離が必要な場合は、別アカウント、コンテナ、外部の実行サービスなどを用意してください。
作業管理機能自体は隔離を提供しません。

## ドキュメント

| 目的 | ガイド |
| --- | --- |
| 初期設定済みのプロジェクトで検証を実行する | [単独利用の手順](docs/ja/standalone-workflow.md) |
| 目標、検証結果、受け入れの関係を理解する | [基本的な考え方](docs/ja/concepts.md)・[図で理解するXDG](docs/ja/visual-guide.md) |
| 開発でどれだけ検査を実行したか、失敗後に何を修正したかを調べる | [利用実績と集計方法](docs/ja/maintainers/usage.md) |
| 実装済みの範囲と運用の証拠を確認する | [実装状況](docs/ja/implementation-status.md) |
| コーディング用コマンドやモデルAPIを接続する | [モデルの実行](docs/ja/model-execution.md) |
| AIクライアントや既存の開発ツールと接続する | [MCP](docs/ja/mcp.md)・[既存ツールへの組み込み](docs/ja/integration-boundary.md) |
| 別パッケージのNode評価関数を使う | [Nodeパッケージ](packages/xdg-core/README.ja.md) |

利用者、運用者、API利用者向けのガイド全体は、[ドキュメント一覧](docs/ja/README.md)を参照してください。

## 開発

脆弱性の報告には[非公開の報告手順](SECURITY.ja.md)を使ってください。
開発環境の準備、不具合報告、必要な検証は[貢献ガイド](CONTRIBUTING.ja.md)を参照してください。
XDG自身の開発には、PythonとGitに加えてNode.js 24以上とnpmが必要です。

## ライセンス

XDGは[Apache License 2.0](LICENSE)で提供します。
帰属表示と取り込んだコードの出典は、[NOTICE](NOTICE)と
[PROVENANCE.json](packages/xdg-core/PROVENANCE.json)に記録しています。

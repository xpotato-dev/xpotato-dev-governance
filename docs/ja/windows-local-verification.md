# Windows ネイティブ版：最初の検査
対象は、WSL や管理者権限を使わず、手元の変更を自分で検査したい人です。この手順は **未公開の開発版を手元に持っている場合** のものです。公開タグ v0.4.7 では Windows ネイティブの verify は実行できません。Git と uv が入っている Windows 10 以降で、PowerShell を使います。

## 一時環境に入れる
開発版ソースのルートで実行します。インストール先は一時フォルダです。既存の XDG を書き換えず、PATH の変更もこのターミナルだけに限ります。

```powershell
# Run at the root of this trusted candidate source checkout.
$preview = Join-Path $env:TEMP ("xdg-preview-" + [guid]::NewGuid())
uv venv --python 3.12 $preview
if ($LASTEXITCODE -ne 0) { throw "Cannot create private preview" }
uv pip install --python (Join-Path $preview "Scripts\python.exe") .
if ($LASTEXITCODE -ne 0) { throw "Cannot install candidate" }
$env:PATH = (Join-Path $preview "Scripts") + ";" + $env:PATH
xdg --help
```

## 小さい例で試す
空の一時プロジェクトに足し算の検査を一つ登録します。ユーザー全体の Git 設定は変えません。既に XDG を使っているプロジェクトで init を繰り返さないでください。

```powershell
$project = Join-Path $env:TEMP ("xdg-example-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $project | Out-Null
Set-Location $project
git init -q
[IO.File]::WriteAllBytes((Join-Path $project "check.py"), [Text.Encoding]::ASCII.GetBytes("assert 2 + 3 == 5" + [char]10))
# Pass JSON without relying on PowerShell-version-specific quoting.
'import json, subprocess; subprocess.run(["xdg", "init", "--project-id", "addition", "--goal", "Add two numbers", "--criterion", "2+3=5", "--check-argv", json.dumps(["{python}", "check.py"])], check=True)' | python -
if ($LASTEXITCODE -ne 0) { throw "Init failed" }
git add check.py .gitignore governance
git -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false commit -qm "Register addition check"
if ($LASTEXITCODE -ne 0) { throw "Commit failed" }
```

既存プロジェクトでは、登録済みプロジェクトのルートから次の手順を実行します。plan に表示されるコマンドを確認してから verify を実行してください。

```powershell
xdg validate
if ($LASTEXITCODE -ne 0) { throw "Invalid registry" }
xdg plan --stage local
if ($LASTEXITCODE -ne 0) { throw "Invalid plan" }
# Inspect the plan. Only run commands you trust.
$revision = git rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw "Expected a committed checkout" }
$output = Join-Path $env:TEMP ("xdg-check-" + [guid]::NewGuid())
$result = xdg verify --stage local --output $output
if ($LASTEXITCODE -ne 0) { throw "The local check did not pass" }
$report = ($result | ConvertFrom-Json).report_path
xdg verify --stage local --revision $revision --check-report $report
if ($LASTEXITCODE -ne 0) { throw "Report does not match this checkout" }
```

pass は「このコミットの足し算の検査を通過した」という意味です。第三者の承認や公開許可ではありません。検査は自分の権限でコードを実行します。知らないプロジェクトのコマンドは実行前に plan で確認してください。

既存プロジェクトでは、そのプロジェクトの検査依存も必要です。Git の改行変換や実行ビットの違いでコミットと作業ファイルが異なる場合や、ジャンクションなどの再解析ポイントがある場合は、手元で動いても証跡を引き渡せない場合があります。コマンドは実行ファイルを明示してください。cmd/bat は暗黙には実行しません。ソース内容や POSIX ツールを Windows 上に正確に再現できない場合は、既存の Linux/WSL の手順を使います。macOS はまだ実機で確認していません。

チームの .gitattributes が改行を定めていれば、それに従います。改行が LF のプロジェクトに設定がない場合、引き渡し検査用の別クローンだけを「git clone --config core.autocrlf=false <URL> <新しいフォルダ>」で最初から作る方法があります。元の作業コピーや全体設定は変更しません。既存コピーでの検査合格と、コミットのバイト列と一致する証跡の引き渡しは別です。

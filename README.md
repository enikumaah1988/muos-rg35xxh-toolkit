# muOS Device Studio

Windows PCからUSB経由でRG35XX Hを操作し、muOSのテーマ開発と実機検証を進めるツールです。PC上で本体の画面を見ながら操作し、キャプチャの色や画素差分を確認できます。

![Device Studioの現行モックGUI。接続状態、640×480の合成画面、キャプチャ操作、仮想コントローラーを表示](docs/device-studio-readme.png)

*現行GUIのモック画面です。表示内容はサンプルです。*

## できること

| 状況 | 機能 |
| --- | --- |
| **実機で確認済み** | USB接続・端末識別、640×480の画面・ライブ表示、GUIボタンとキーボード操作、画像保存・原寸コピー、端末情報の表示、読み取り中の停止とGUIでの切断・再接続、校正済みのCLI方向キー1遷移 |
| **実機で未検証** | 入力中の強制停止やUSB切断時のキー解放、複数の実USB端末が接続された状態、下記以外の機種・OS・環境での互換性 |
| **保留・対象外** | 標準UIによる実機テーマ切替は、起動・充電画像に影響する可能性があるため保留中です。端末への直接ファイル書き込み、テーマのインストール、BMP復元は対象外です。 |

## 対象と準備

- **対象端末** RG35XX H、muOS Andromeda 2606.0（ビルド db2a3bd0）、640×480。
- **確認環境** Windows（ビルド26340、PowerShell）、Python 3.13.3、PySide6 6.12.1、Pillow 13.0.0、ADB 1.0.41（Platform-Tools 37.0.3）。他のWindows環境や依存バージョンの動作は保証していません。
- **PCに用意するもの** Git、Python 3.13（pip付き）、USBデータケーブル。実機利用にはAndroid SDK Platform-ToolsのADBと、Windowsが対象端末を認識できるUSB環境が必要です。モックはADBなしで起動できます。

### Windowsでセットアップ

1. [Git](https://git-scm.com/download/win) と [Python](https://www.python.org/downloads/windows/) を用意します。実機も使う場合は [Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools) を展開し、`adb.exe` の場所を控えます。
2. PowerShellで以下を実行します。Python 3.13 をインストール済みで `py` が使えない場合は、仮想環境の作成行を `python -m venv local/.venv` に置き換えます。以降のコマンドはリポジトリのルートで実行してください。

```powershell
git clone --branch implementation-preparation https://github.com/enikumaah1988/muos-rg35xxh-toolkit.git
Set-Location muos-rg35xxh-toolkit
py -3.13 -m venv local/.venv
$studioPython = ".\local\.venv\Scripts\python.exe"
& $studioPython -m pip install "PySide6-Essentials==6.12.1" "Pillow==13.0.0"
```

## GUIの起動と基本操作

セットアップ後、以下を一度実行すると、デスクトップに専用アイコン付きの **muOS Device Studio** ショートカットが作成されます。以降はダブルクリックで起動できます。コンソールは開きません。ADBがPATHにない場合は、ショートカットのリンク先の末尾に `--adb "C:\platform-tools\adb.exe"` を追加してください。ショートカットはUSBで対象を一意に確認できた場合にリモート操作を有効にします。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\create-device-studio-shortcut.ps1
```

Pythonから `--mode device` で起動する場合は既定で読み取り専用です。

```powershell
# モックで画面と操作を試す
& $studioPython -X utf8 tools/device-studio-gui.py --mode mock

# 実機を読み取り専用で使う。ADBのパスは展開先に合わせて変更
$studioAdb = "C:\platform-tools\adb.exe"
& $studioPython -X utf8 tools/device-studio-gui.py --mode device --adb $studioAdb
```

1. RG35XX HをUSB接続した状態で実機モードを起動すると、対象を一意に特定できた場合に自動接続します。未接続の状態からはツールバーの **接続** を押します。`rg35xx-h` と本体の画面が表示されたら、必要に応じて**ライブ表示**をオンにします。
2. Pythonからの起動でキー操作も使う場合はGUIを閉じ、下記のコマンドで操作対象を明示して起動します。仮想コントローラーとキーボードの両方を使えます。
3. 中断・再開は**操作**メニューの**操作停止**・**停止解除**を使います。終了時はツールバーの**切断**を押します。

```powershell
# 対象のRG35XX HだけをUSB接続した状態で実行
$studioSerial = & $studioAdb -d get-serialno
if ($LASTEXITCODE -ne 0 -or -not $studioSerial) { throw "USB端末を一意に確認できません" }
& $studioPython -X utf8 tools/device-studio-gui.py --mode device --adb $studioAdb --serial $studioSerial --operate
```

| Windowsのキー | RG35XX H |
| --- | --- |
| ↑ ↓ ← → | 方向キー |
| Z / X | A / B |
| A / S | X / Y |
| Esc | MENU |
| F1 / F2 | L1 / L2 |
| F3 / F4 | R1 / R2 |
| F5 / F6 | SELECT / START |

画面のコントローラーは15キーです。「長押し・同時押し」で1〜3キーを選び、30〜1000 msの保持時間を設定して送信できます。

### 画面を保存・比較する

- **画像保存**で原寸の画面を `local/device-data/` に保存します。**画像コピー**で表示中の画像を原寸640×480のままクリップボードにコピーします。
- **端末情報**タブでは機種名、OS名、OSバージョン、解像度、適用中テーマ、言語を確認できます。
- 連続取得、画像比較、RGB値の取得は下記のCLIを使います。

## CLIで使う

以下は端末の識別、単発PNG、連続取得、全画面のRGB照合と色計測の例です。同じ範囲の signature を2画像で比較するとRGB完全一致を確認できます。保存先には `local/device-data/` 内の未使用名を指定してください。

```powershell
& $studioPython -X utf8 tools/device-studio.py --adb $studioAdb identify
& $studioPython -X utf8 tools/device-studio.py --adb $studioAdb screenshot local/device-data/screen.png
& $studioPython -X utf8 tools/studio-workflow.py --adb $studioAdb capture-series local/device-data/series --count 5 --interval 1.1
& $studioPython -X utf8 tools/studio-workflow.py signature local/device-data/screen.png 0 0 640 480
& $studioPython -X utf8 tools/studio-workflow.py metrics local/device-data/screen.png 0 0 640 480
```

画面を確認してから十字キーを一度送る場合は `tap` を使います。GUIの起動は不要です。前後の原寸PNGと実行結果を指定ディレクトリに保存します。

```powershell
& $studioPython -X utf8 tools/device-studio.py --adb $studioAdb --serial $studioSerial --operate tap right local/device-data/tap-right
```

短い自動操作では、現在のテーマ・描画条件で校正済みのプロファイルを指定します。次は `before` 画面から右キーを1回送り、`after` 画面を照合する例です。プロファイルの準備には [ワークフローガイド](docs/studio-workflow.md) を参照してください。

```powershell
& $studioPython -X utf8 tools/studio-workflow.py --adb $studioAdb --serial $studioSerial --operate press right --from-state before --to-state after --profile local/device-data/profile.json --out local/device-data/navigation
```

## トラブルシューティング

| 症状 | 確認すること |
| --- | --- |
| GUIを起動できない | リポジトリのルートで `$studioPython` を使い、同じ仮想環境にライブラリを入れているか確認します。 |
| 実機を検出できない | ADBのパス、データ通信対応ケーブル、USBドライバーを確認します。`& $studioAdb devices -l` で対象が `device` になるようにし、ほかのUSB端末を外します。 |
| キーが効かない | GUIのフォーカスと接続・停止状態を確認します。Pythonから起動した場合は `--serial` と `--operate` を確認します。画面が古い場合はライブ表示などで更新します。「状態不明」が表示された場合は読み取りで状態を確認します。 |
| 保存や自動操作が失敗する | 保存先はGit管理外の `local/device-data/` に新規名で指定します。画面照合が失敗した場合は現在画面とプロファイルの適用条件を確認します。 |

## 詳細情報とライセンス

- [GUI・CLIの詳しい操作](docs/studio-integration.md)
- [端末CLIと読み取り項目](docs/device-studio.md)
- [画面校正と自動操作](docs/studio-workflow.md)
- [操作許可と停止時の扱い](docs/studio-safety.md)

現時点で、このリポジトリにプロジェクト全体のライセンスを定める `LICENSE` ファイルや明示的なライセンス宣言はありません。依存ソフトウェアの利用条件は各配布元で確認してください。

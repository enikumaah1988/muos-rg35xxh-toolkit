# muOS Device Studio

Windows PCからUSB経由でRG35XX Hを操作し、muOSのテーマ開発と実機検証を支援します。

- **GUI** は人が本体の画面を見ながらリモート操作するための画面です。
- **CLI** はCodexがテーマ開発・実機検証を支援するための入口です。画面取得、画像のRGB照合、色計測などをコマンドで実行できます。

![現行のモックGUI。左側に640×480の画面、右側に15キーのコントローラー、上部に4項目のツールバー](docs/device-studio-readme.png)

*モックモードの画面です。表示内容は合成データです。*

## 対象とセットアップ

- **確認済みの実機** RG35XX H、muOS Andromeda 2606.0（ビルド db2a3bd0）、640×480。
- **確認済みのPC環境** Windows（ビルド26340、PowerShell）、Python 3.13.3、PySide6 6.12.1、Pillow 13.0.0、ADB 1.0.41（Platform-Tools 37.0.3）。
- **準備するもの** Git、pip付きのPython 3.13、実機利用時はAndroid SDK Platform-ToolsのADBとUSBデータケーブル。モックはADBなしで起動できます。 [Git](https://git-scm.com/download/win) · [Python](https://www.python.org/downloads/windows/) · [Platform-Tools](https://developer.android.com/tools/releases/platform-tools)

PowerShellで `main` を取得し、仮想環境を作成します。Python 3.13をインストール済みで `py` が使えない場合は、仮想環境の作成に `python -m venv local/.venv` を使います。以降のコマンドはリポジトリのルートで実行します。

```powershell
git clone --branch main https://github.com/enikumaah1988/muos-rg35xxh-toolkit.git
Set-Location muos-rg35xxh-toolkit
py -3.13 -m venv local/.venv
$studioPython = ".\local\.venv\Scripts\python.exe"
& $studioPython -m pip install "PySide6-Essentials==6.12.1" "Pillow==13.0.0"
```

## GUIで操作する

次のコマンドを一度実行すると、デスクトップに専用アイコン付きの **muOS Device Studio** ショートカットが作成されます。以降はダブルクリックで起動できます。ADBがPATHにない場合は、ショートカットのリンク先の末尾に `--adb "C:\platform-tools\adb.exe"` を追加し、パスを実際の展開先に合わせます。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\create-device-studio-shortcut.ps1
```

1. RG35XX HをUSB接続して起動します。対象端末を一意に特定できれば、自動接続してリモート操作が有効になります。起動後にUSB接続した場合は、ツールバーの **接続** を押します。
2. **操作**タブの15キーの仮想コントローラーか、下表のキーを使います。**長押し・同時押し**では1〜3キーを選び、30〜1000 msの保持時間を指定できます。
3. **ライブ表示**で画面を約1.1秒周期で取得します。**画像保存**は原寸PNGを `local/device-data/` に保存し、**画像コピー**は表示中の画像を原寸640×480でクリップボードへ送ります。
4. **端末情報**タブで機種名、OS名、OSバージョン、解像度、適用中テーマ、言語を確認します。中断・再開は **操作**メニューの **操作停止**・**停止解除**、終了時はツールバーの **切断** を使います。

| Windowsのキー | RG35XX Hのボタン |
| --- | --- |
| ↑ ↓ ← → | 方向キー |
| Z / X | A / B |
| A / S | X / Y |
| Esc | MENU |
| F1 / F2 | L1 / L2 |
| F3 / F4 | R1 / R2 |
| F5 / F6 | SELECT / START |

実機なしで画面を試すには `& $studioPython -X utf8 tools/device-studio-gui.py --mode mock` を実行します。

## CLIでテーマ開発・実機検証を支援する

Codexから端末識別、PNG保存、連続取得、色計測を実行できます。同じ矩形について2画像の `signature` を比べると、RGBの完全一致を確認できます。保存先には `local/device-data/` 内の未使用の名前を指定します。

```powershell
$studioPython = ".\local\.venv\Scripts\python.exe"
$studioAdb = "C:\platform-tools\adb.exe"  # ADBの実際の展開先に合わせる
& $studioPython -X utf8 tools/device-studio.py --adb $studioAdb identify
& $studioPython -X utf8 tools/device-studio.py --adb $studioAdb screenshot local/device-data/screen.png
& $studioPython -X utf8 tools/studio-workflow.py --adb $studioAdb capture-series local/device-data/series --count 5 --interval 1.1
& $studioPython -X utf8 tools/studio-workflow.py signature local/device-data/screen.png 0 0 640 480
& $studioPython -X utf8 tools/studio-workflow.py metrics local/device-data/screen.png 0 0 640 480
```

画面を確認してから十字キーを一度送る場合は `tap` を使います。方向キーを120 ms押して解放し、前後の原寸PNGと実行結果を新規ディレクトリに保存します。

```powershell
$studioSerial = & $studioAdb -d get-serialno
if ($LASTEXITCODE -ne 0 -or -not $studioSerial) { throw "USB端末を一意に確認できません" }
& $studioPython -X utf8 tools/device-studio.py --adb $studioAdb --serial $studioSerial --operate tap right local/device-data/tap-right
```

校正済みの短い方向キー操作もCLIで実行できます。対象を明示して画面の遷移前後を照合する手順は [自動操作と画面校正](docs/studio-integration.md#cli-の短い自動操作) を参照してください。

## 制限とトラブルシューティング

- 実機テーマの適用は保留中です。端末への直接書き込み、テーマのインストール、BMP復元は対象外です。
- 入力中に強制停止やUSB切断が起きた場合のキー解放、複数の実USB端末、記載環境以外での互換性は未検証です。Windowsアプリへの画像貼り付けと、実利用時のコンソールちらつきの最終目視も未確認です。

| 症状 | 確認すること |
| --- | --- |
| ショートカットで起動できない | 仮想環境を作成済みか確認します。リポジトリを移動した場合はショートカットを新しい場所から作成し直します。 |
| 自動接続できない | ADBのパス、USBデータケーブル、ドライバーを確認します。`& $studioAdb devices -l` で対象が `device` になっているか確認し、ほかのUSB端末を外して **接続** を押します。 |
| キーが効かない | 画面を更新し、ウィンドウのフォーカスと接続・停止状態を確認します。「状態不明」の場合は読み取りで端末の状態を確認します。 |
| コピー・保存に失敗する | GUIのメッセージを確認します。クリップボードを使えない場合は **画像保存** でPNGを取得できます。CLIでは未使用の保存先を指定します。 |

詳細は [GUIとCLIの操作ガイド](docs/studio-integration.md)、[端末CLI](docs/device-studio.md)、[ワークフロー](docs/studio-workflow.md)、[停止時の扱い](docs/studio-safety.md) を参照してください。

リポジトリ全体のライセンス宣言はありません。依存ソフトウェアの利用条件は各配布元で確認してください。

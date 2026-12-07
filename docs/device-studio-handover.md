# Device Studio Windows ローカル開発引き継ぎ

この文書は移行時点の記録です。現行 CLI の仕様は [操作許可と中断からの復旧](studio-safety.md) と [画面照合と自動遷移](studio-workflow.md) を参照してください。

## 対象と移行時点

Device Studio は Windows PC から USB ADB で RG35XX H を操作し、muOS の画面・テーマ・設定の検証を自動化するホスト側ツール。対象 OS は muOS Andromeda 2606.0。開発環境は Windows、PowerShell、Git、ローカル Codex、Python。実機検証段階では Android SDK Platform-Tools の ADB と Windows の USB ドライバーを使用する。

- リポジトリは `enikumaah1988/muos-rg35xxh-toolkit`。開発先は `implementation-preparation`。[Draft PR #1](https://github.com/enikumaah1988/muos-rg35xxh-toolkit/pull/1)
- 独立レビューと今回の動作照合の基準は `dd8305c812ba18abf4b97861d0baa790b6f30760`。引き継ぎ文書の反映前、GitHub 上のブランチと PR の HEAD はこのコミットで一致していた。
- クラウドに残っていた取得済みの作業コピーには Git メタデータがなかった。GitHub の基準ツリーにある17ファイルすべてを Git blob ハッシュで比較し、差分なしを確認した。追加ファイルは無視対象の Python キャッシュだけで、引き継ぐ未コミットの実装差分やクラウド側の未 Push コミットは確認されなかった。Windows 側の既存作業ツリーはローカル Codex が確認する。
- 今回の反映はこの引き継ぎ文書のみ。開発を再開する際は、処理前に最新 HEAD と [AGENTS.md](../AGENTS.md) を確認する。

## 現行アーキテクチャと主要ファイル

| ファイル | 責務と実装済みの機能 |
| --- | --- |
| [tools/device-studio.py](../tools/device-studio.py) | `Studio` が ADB を呼び出す。USB 属性・シリアル・ボード名の確認、シリアル単位のホスト排他、許可リストの設定読出し、テーマ一覧・照合・標準選択画面の起動、単押し、PNG 取得、証跡、保全・固定2 BMP 復元を提供する。 |
| [tools/studio-workflow.py](../tools/studio-workflow.py) | `Studio` を読み込んで `Flow` から利用する。領域の RGB 署名、一括校正、支配色と一致画素の測定、連続取得、画面照合付きのキー操作・テーマ選択・シナリオ、前後証跡を提供する。 |
| [tools/device-studio-gui.py](../tools/device-studio-gui.py) | PySide6 のモック UI。モック表示、仮想ボタンとキー入力、サンプルテーマ切替、PNG 保存、5枚のメモリ内連続キャプチャ、RGB 差分、メモリ内バックアップと復元、操作ログと入力・復元シナリオ。方向キーは選択行を動かし、他の仮想キーはログに反映される。色温度と明るさは固定のサンプル値。 |
| [tools/studio_mock.py](../tools/studio_mock.py) | 端末状態を模擬し、Pillow で 640×480 の合成 PNG を生成する。モック GUI の接続先はこのクラスだけ。 |
| [tools/test-offline-tools.py](../tools/test-offline-tools.py)、[tools/test-studio-workflow.py](../tools/test-studio-workflow.py)、[tools/test-studio-gui.py](../tools/test-studio-gui.py) | ADB モック、合成フレームの状態遷移、Qt のモック操作を検証する。 |
| [docs/device-studio.md](device-studio.md)、[docs/studio-workflow.md](studio-workflow.md)、[docs/device-studio-development.md](device-studio-development.md) | CLI と保全範囲、画面プロファイルと R01〜R15、GUI 設計と段階的な検証計画。初期 CLI 文書の9件というテスト件数は当時の結果。最新件数は下記を参照。 |
| [docs/device-studio-preview.png](device-studio-preview.png) | 合成画面を使って実際に描画した GUI プレビュー。 |

## 設計判断と実装上の境界

- **Python / PySide6** を採用。既存 CLI と画像処理を Python で再利用でき、Qt の描画・キー処理・ワーカー分離を利用できる。実機接続用ワーカー、GUI の接続・解除、ライブキャプチャの調停、機器情報・設定の表示、実機入力、永続バックアップ・復元は設計段階。現状は `Studio` に通信と機器操作が同居している。GUI は将来、型付きの操作要求をキュー経由で渡す方針。
- **完全一致と無再送**。自動遷移では 640×480 PNG の領域を RGB 完全一致で照合し、入力前と到達確認時に複数フレームを見る。未知画面は停止する。単押しと長押し・同時押しは同じ押下／解放経路を通る。長押しは30〜1000 ms、同時は最大3キー。入力の完了が不明な場合は再送しない。単体の `key` と `theme-picker` は明示的な操作許可が必要で、画面プロファイル照合はワークフロー側で行う。
- **標準 UI と独立した結果照合**。テーマ選択は標準 UI を操作し、既知画面と active 名を確認する。設定ファイルへの直接書換えによるテーマ切替は未実装。安定した標準画面状態 API の有無、複数領域やテンプレート照合の誤一致率も未検証。
- **保全範囲を限定**。保全対象は active と起動・充電の2 BMP。既存の復元は固定パスと事前ハッシュを確認し、2 BMP を1件ずつ置換する。テーマ素材・Catalogue・任意設定・ROM・セーブの復元は範囲外。
- **証跡はローカルに保存**。既存の成功出力はコマンドごとに異なる。実行時エラーは標準エラーの JSON、ワークフロー中断は `stopped.json` に結果コードと確認済みステップ数を記録する。共通の成功 JSON、保持期間、Windows ACL、自動再開は未実装。端末固有のプロファイル、実機画像、ログ、設定、認証情報は GitHub に登録しない。保存先は無視対象の `local/` を使う。

## Windows での起動とオフラインテスト

新規取得の場合は空の作業先で以下を実行する。既存のクローンでは先に `git status --short --branch` と `git remote -v` を確認し、ローカル変更を保全してから追跡ブランチと比較する。

```powershell
git clone --branch implementation-preparation https://github.com/enikumaah1988/muos-rg35xxh-toolkit.git
Set-Location muos-rg35xxh-toolkit
git fetch origin
git status --short --branch
git log --oneline origin/implementation-preparation..HEAD
py -3.12 -m venv local/.venv
$studioPython = ".\local\.venv\Scripts\python.exe"
& $studioPython -m pip install Pillow PySide6-Essentials
& $studioPython tools/device-studio.py --help
& $studioPython tools/studio-workflow.py --help
& $studioPython tools/device-studio-gui.py
```

`device-studio.py` は Python 標準ライブラリで動く。実機コマンドは ADB が必要で、既定では PATH の `adb`、明示する場合はグローバル引数 `--adb` を使う。実機操作を伴うコマンドは引数の前方に `--serial` と `--operate` が必要。実機接続前はヘルプ、合成 PNG を使う `signature`、`calibrate`、`metrics`、モック GUI とテストを使う。CLI の実機コマンドとプロファイル書式は上記資料を参照。

`studio-workflow.py` は Pillow、GUI と GUI テストは Pillow と PySide6-Essentials（shiboken6 は推移依存）を使用する。依存の固定ファイルはない。移行時の確認環境は Linux、Python 3.12.14、Pillow 13.0.0、PySide6 6.12.1。

```powershell
& $studioPython tools/test-offline-tools.py
& $studioPython tools/test-studio-workflow.py
& $studioPython tools/test-studio-gui.py
```

移行時の再実行は順に **11 / 7 / 2 件 PASS（計20件）**。GUI テストは Qt の offscreen モードを既定にする。クラウドでは Fontconfig のキャッシュ警告と Pillow の `Image.getdata()` 非推奨警告が出た。Windows 上の結果は未取得。USB と実機を使うテストは今回実施していない。

## 既知の制約と実機検証順

1. **Windows オフライン**。同一コミットから起動・テストし、DPI と日本語フォント、ウィンドウフォーカス、キーリピート、保存ダイアログを確認する。Pillow の非推奨 API と依存固定・配布・Qt ライセンスの扱いを別途整理する。
2. **許可後に USB 読み取り**。Windows ADB の版とドライバーごとに `adb devices -l` の USB 属性、未承認・オフライン・複数端末、ボード名を確認する。USB 属性が欠ける環境では現行 CLI が選択を拒否する。Windows のロックは同じ一時ディレクトリにある同じシリアルを対象とし、外部 ADB 操作と本体操作は管理範囲外。両 CLI 間の排他を Windows で確認する。
3. **読み取り保全と校正**。MONO の active、設定、2 BMP、640×480 PNG をローカル保全する。画面方向、キャプチャ間隔、色温度と明るさのノード・単位を確認し、変動領域と似た画面を含めてプロファイルを校正する。液晶の見え方は外部カメラや目視で確認する。
4. **操作許可後の入力**。安全な画面で単押し・長押し・同時押しと解放を確認する。USB 断・Ctrl+C・スリープ復帰の直後は再送せずに状態を読み取る。端末側トラップは強制終了や接続断で解放を保証できない。遷移待ち時間が短くても、単一の ADB 呼び出しに最大45秒かかりうる。
5. **テーマと復元**。標準 UI で RETRO へ切り替え、画面と active 名を照合する。R03/R04/R06 を優先し、MONO に切り戻して active・設定・両 BMP を照合する。予備 SD での BMP 復元試験は保全と復元確認、書き込み許可を前提とする。2ファイルの原子性と切断時の一時ファイル回収は未実装。途中停止の場合は両 BMP を読み直して更新済み側を判定し、状態に合わせて再計画する。

AGENTS.md の制約に従い、MONO の保全と復元確認が完了するまで実機へのインストール、共有ブート領域への書き込み、共有 Catalogue の変更は禁止。OS・カーネル・フロントエンド C、Cloud Sync、他リポジトリ、MONO・RETRO のデザインは変更範囲外。Wi-Fi への ADB 公開は禁止。

## 独立レビューの状況と次の作業

基準 HEAD `dd8305c812ba18abf4b97861d0baa790b6f30760` の独立レビュー結果は **63点・C判定**。内訳は **Critical 1件、Major 8件、Minor 5件**。PR のレビュー、インラインコメント、会話欄とクラウド作業コピーに指摘の原文・ID・正式な Close 記録は見つからなかった。従って14件すべての個別対応状況は未照合で、正式 Close の確認済み件数は0件。この文書の既知の制約はコードと設計資料の照合結果であり、レビュー指摘への割当ては未確定。

1. ローカル Codex の最初の作業は、`implementation-preparation` の最新 HEAD と作業ツリーを確認し、独立レビュー原文を入手して14件の ID・重要度・再現条件・完了条件を整理すること。並行して上記の Windows オフラインテストを再実行する。
2. Critical を最初に扱い、原文と基準 HEAD を根拠に安全なオフライン再現と回帰テストを計画する。Major、Minor も個別に証拠を対応付け、正式な Close 判定を記録するまでは未確認の状態を維持する。
3. 実機検証が必要な指摘は USB 接続や書き込みの許可が出るまで保留する。実機バックエンド、永続的な復旧と証跡、Windows 配布はレビューの優先順位を確認した後に進める。変更は既存 Draft PR #1 に積み、main への直接コミット、マージ、リリースは行わない。

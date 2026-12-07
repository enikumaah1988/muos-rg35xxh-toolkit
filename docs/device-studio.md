# muOS Device StudioとCatalogueのオフライン試作

対象はRG35XX H／Andromeda 2606.0。GUIに先行するPC用Python CLIです。今回は実機接続を行わず、ADB応答のモックと架空のCatalogue入力のみで検証しました。

## 操作

Phase 2 の実機 CLI は [読み取り専用](studio-phase2.md) です。変更操作の例は許可条件を説明するためのもので、この段階では実行できません。

```text
python tools/device-studio.py identify
python tools/device-studio.py settings local/device-data/settings.json
python tools/device-studio.py themes local/device-data/themes.json
python tools/device-studio.py screenshot local/device-data/screen.png
python tools/device-studio.py evidence local/device-data/evidence
python tools/device-studio.py backup local/device-data/mono
python tools/device-studio.py --serial <ADB-ID> --operate theme-picker --screen-sha256 <確認した画面のSHA>
python tools/device-studio.py screenshot local/device-data/picker.png
python tools/device-studio.py --serial <ADB-ID> --operate key down --screen-sha256 <確認した画面のSHA>
python tools/device-studio.py --serial <ADB-ID> --operate key a --screen-sha256 <再取得して確認した画面のSHA>
python tools/device-studio.py theme-verify <選択したテーマ名>
python tools/device-studio.py --serial <ADB-ID> --operate restore-boot local/device-data/mono --expect <起動BMPの現行SHA> <充電BMPの現行SHA>
```

実機操作は [操作許可と中断からの復旧](studio-safety.md) に記載した ユーザーが正常動作を確認した現行環境の保全・独立復元確認と操作許可を前提とします。

- 物理ADB端末を一意に選択し、端末上のボード名を確認します。認証情報や任意の設定ファイルを収集しません。読み取り設定はハードコードした許可リストに限ります。
- PNGは標準 `fbgrab` から標準出力へ直接取得し、PC側で Pillow により PNG の完全性と640×480を確認します。証跡にはシリアルを含めません。PNGはローカル保管です。
- テーマは一覧の候補を確認し、ホーム画面から標準フロントエンドのテーマ選択モジュールを開きます。スクリーンショットで位置を確認しながら `muinput` の標準キー操作で選び、選択ファイルを再読出しして確認します。名前指定の自動選択は、校正済み画面プロファイルを使用する別CLIで実行できます。[自動遷移と実機検証計画](studio-workflow.md)を参照してください。画面照合で対象を確認してから決定入力を送ります。
- 保全は選択ファイルと起動・充電BMPの3件です。バックアップを既存フォルダーに上書きしません。復元は保全時のテーマへの標準UIでの復帰と、現在のBMPの事前ハッシュ照合を条件とし、固定のSD1マウント先の2 BMPだけを書き戻します。1ファイルずつ同一ボリューム内で置換するため、2件を一括で原子的に戻すものではありません。途中で停止した場合は、リンク先の復旧専用手順で両 BMP を再照合してください。テーマ素材・Catalogue・任意パス・端末設定の復元は実装範囲外です。

## Scrappyの偽バックエンド

`catalogue-preview.py` は外部バックエンドの結果を受け取り、新規PC出力先にだけ試作ファイルを生成します。日本語 `ja-JP → ja → jp` を優先し、英語を代替とします。Andromedaのコンテンツ詳細読出しに合わせ `catalogue/<機種>/text/<項目>.txt` をUTF-8で作成し、画像は `box/<項目>.png` に配置できます。新規出力先が必要で、共有Catalogueへ接続しません。導入済みScrappyの実API、認証、日本語の取得率、複数アプリの上書き競合は未検証です。

`python tools/test-offline-tools.py` の9件がPASS。端末の選択異常、ボード不一致、PNG寸法、キー許可リスト、テーマ選択を開く標準処理、保全・競合拒否・固定BMPへの置換コマンドのモック、架空バックエンドの日本語優先・代替・異常応答を含みます。実機のUSB識別・スクリーンショット・テーマ選択・復元成功、R11などの操作は未確認。正本のテーマ資産は各テーマ、共有設定と復元方針はPersonal Config、同期はCloud Syncが担当します。

Windows GUI と実機情報取得の準備は [共通操作サービスと GUI](studio-integration.md) を参照。

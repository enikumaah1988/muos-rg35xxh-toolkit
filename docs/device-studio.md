# muOS Device StudioとCatalogueのオフライン試作

対象はRG35XX H／Andromeda 2606.0。Windows GUIとCLIでUSB経由の画面確認・限定キー入力を扱います。

## 操作

実機操作は既定で読み取り専用です。許可範囲内の通常キー入力では、対象シリアルと操作許可を明示します。通常の実機検証に包括許可がある場合、操作ごとの再確認は不要です。

```text
python tools/device-studio.py identify
python tools/device-studio.py settings local/device-data/settings.json
python tools/device-studio.py themes local/device-data/themes.json
python tools/device-studio.py screenshot local/device-data/screen.png
python tools/device-studio.py evidence local/device-data/evidence
python tools/device-studio.py backup local/device-data/mono
python tools/device-studio.py --serial <ADB-ID> --operate key down --screen-sha256 <確認した画面のSHA>
python tools/device-studio.py --serial <ADB-ID> --operate tap down local/device-data/tap-down
python tools/device-studio.py theme-verify <選択したテーマ名>
```

限定キー入力と状態不明時の扱いは [操作許可と中断からの復旧](studio-safety.md) を参照してください。

`tap` は `up`、`down`、`left`、`right` のいずれかを120msだけ押して解放します。実行前に `screenshot` で、方向キーによる選択移動を許容できる画面を確認してください。スクリーンセーバー中は、背後の画面が通常メニューだと確認できている場合に使えます。送信時にセーバーが終了していた場合は選択位置が移動することがあります。

出力先には `local/device-data/` 内の新規ディレクトリを指定します。直前の `before.png` を保存してからキーを送り、`after.png` と `operation.json` を記録します。画面のハッシュは証跡に使用します。復帰や選択移動は保存画像で確認してください。`confirmed_steps: 1` は押下と解放の完了を示します。送信結果が不明な場合や操作後画像を取得できなかった場合も自動再送しません。

- 物理ADB端末を一意に選択し、端末上のボード名を確認します。認証情報や任意の設定ファイルを収集しません。読み取り設定はハードコードした許可リストに限ります。
- PNGは標準 `fbgrab` から標準出力へ直接取得し、PC側で Pillow により PNG の完全性と640×480を確認します。証跡にはシリアルを含めません。PNGはローカル保管です。
- テーマ一覧・現在値は読み取りできます。標準UIによるテーマ変更と自動遷移は別段階で検証します。
- 読み取り保全は active・起動BMP・充電BMPの3件をPCに保存します。復元は初回版の操作対象外です。

## Scrappyの偽バックエンド

`catalogue-preview.py` は外部バックエンドの結果を受け取り、新規PC出力先にだけ試作ファイルを生成します。日本語 `ja-JP → ja → jp` を優先し、英語を代替とします。Andromedaのコンテンツ詳細読出しに合わせ `catalogue/<機種>/text/<項目>.txt` をUTF-8で作成し、画像は `box/<項目>.png` に配置できます。新規出力先が必要で、共有Catalogueへ接続しません。導入済みScrappyの実API、認証、日本語の取得率、複数アプリの上書き競合は未検証です。

旧オフライン試作では `python tools/test-offline-tools.py` の9件がPASS。端末の選択異常、ボード不一致、PNG寸法、キー許可リスト、テーマ選択を開く標準処理、保全・競合拒否・固定BMPへの置換コマンドのモック、架空バックエンドの日本語優先・代替・異常応答を含みます。実機のUSB識別・スクリーンショット・テーマ選択・復元成功、R11などの操作は未確認。正本のテーマ資産は各テーマ、共有設定と復元方針はPersonal Config、同期はCloud Syncが担当します。

Windows GUI の起動方法と接続手順は [共通操作サービスと GUI](studio-integration.md) を参照してください。

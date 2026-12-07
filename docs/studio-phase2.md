# Phase 2 実機環境取得と読み取り通信

対象は RG35XX H の MustardOS 2606.0 Andromeda、配布ビルド `db2a3bd0`。Phase 2 の実機経路は読み取り専用。環境取得が成功しても、入力・テーマ変更・復元・承認登録や再承認は有効にならない。既存の端末別 OS 排他、v3 安全台帳、MONO 承認契約を保持する。

## USB 選択と接続の固定

`adb devices -l` と USB 専用の `adb -d get-serialno` を照合する。選択結果とシリアルが一致する行が1件で、状態が `device`、かつ有効な `transport_id` が必要。明示シリアルがあればさらに一致させる。`adb -t <ID> get-serialno` で ID と選択結果を照合し、シェルは `-t <ID>` で送信する。各送信前に USB 選択と一覧を再検査する。選択結果の変化や ID の変化で現在のセッションを停止し、再接続には新規選択が必要。Windows の一覧で欠落する `usb:` は判断条件にしない。シリアルだけで USB と扱わない。

Windows Platform-Tools 37.0.3-16887417（ADB 1.0.41）でこの経路を読み取り検証した。ADB サーバーの再起動と ID 再利用が照合・送信の間に重なるケース、物理抜き差し、複数の実 USB 端末は未検証。対象機種のボード照合と操作ごとのシリアル排他は引き続き必須。

## 取得元と必須性

| キー | 取得元 | 形式と欠損時 |
| --- | --- | --- |
| board | `/opt/muos/device/config/board/name` | 厳密な UTF-8、`rg35xx-h` 必須 |
| os、build | `/etc/os-release` の ID・VERSION_ID・BUILD_ID、`/opt/muos/config/system/version` と同 `build` | 必須。OS 表記と16進8桁ビルドを正規化し照合する。対象版の定数は実測との比較にだけ使用 |
| storage | `/proc/mounts` の `/mnt/boot` と、元デバイスの親に対応する `/sys/block/mmcblkN/device/cid` | 必須。既存復元条件の `/dev/mmcblk0p2`・vfat の一致行が1件、CID は有効な32桁の16進表現。正規化した CID バイト列の SHA-256 を使用 |
| language | `/opt/muos/config/settings/general/language` | UTF-8 の非空一行。画面プロファイルに必須 |
| display | 下表 | すべて取得できた場合だけ描画条件一式を返す。1項目でも欠損または形式不正なら画面プロファイルを適用しない |

表示設定のパスは `/opt/muos/config/settings/` 配下。数値は取得した十進整数表記を文字列で保持する。単位や意味、負値の意味は推定しない。

| キー | 取得元 | 形式 |
| --- | --- | --- |
| font | advanced/font | 非負整数 |
| footer-glyph、footer-height | theme/glyph_size_footer、theme/footer_height | 符号付き整数 |
| orientation、theme-resolution、theme-scaling、brightness | general/orientation、general/theme_resolution、general/theme_scaling、general/brightness | 非負整数 |
| colour-mode、colour-sunrise、colour-sunset、colour-sunrise-time、colour-sunset-time | colour/schedule_mode、colour/sunrise_temp、colour/sunset_temp、colour/sunrise_time、colour/sunset_time | 非負整数 |
| colour-temperature | `/sys/class/disp/disp/attr/color_temperature` | 符号付き整数 |

言語・描画条件の不足で復元識別を変更しない。v3 台帳形式は変更せず、異なる媒体ハッシュや OS・ビルドに対応する以前の承認は再利用しない。CID の媒体交換追随、単位、表示の方向・発色は追加調査事項。

## PNG と期限

PTY で `set -o pipefail && fbgrab -a -w 640 -h 480 /dev/stdout 2>&- | base64` を実行する。パイプ全体が成功したときだけ送る完了マーカー、正規 Base64、最初の IEND でバイト列が終わること、PNG 検査と640×480完全デコードを確認する。端末一時ファイルへの代替はない。既存の期限・キャンセル・連続取得の欠落検出と画面照合回数を維持する。

製品 CLI の出力先は Git 管理外の `local/device-data/`。例は `device-studio.py environment local/device-data/environment.json`。実機の本番変更を検討する前に、独立レビュー、MONO 保全と独立復元確認、個別の許可を要する。自動遷移の期限は後続の入力試験で確定する。


## 読み取り性能の実測

Windows の製品コードで、端末識別、環境、設定、テーマ一覧、PNG、3種類の連続取得を読み取り専用で確認した。単発のサービス全体は 1414 ms（対象照合・PNG 検査・PC の保存を含む）。連続取得のフレーム処理時間には対象再照合と PNG 検査を含む。

| 予定間隔 | 取得結果 | 開始間隔・遅延 |
| --- | --- | --- |
| 500 ms | 6枠中3枚 | 3枠を欠落として記録 |
| 1000 ms | 6枠中6枚 | 平均1060.2 ms、最後の開始遅延301 ms |
| 1100 ms | 6枠中6枚 | 平均1100.0 ms、開始間隔1089〜1115 ms、フレーム処理1016〜1063 ms |

500 ms を実機の通常更新周期として使うと欠落する。今回の短い測定では約1.1秒が候補だが、負荷・長時間の性能は未確認。画面照合を複数回行う実機遷移の既定3秒はこの結果で妥当と判断できない。期限と照合回数は維持し、実際の遷移期限は後続の許可済み試験で確認する。

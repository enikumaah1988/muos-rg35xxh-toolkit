# 独自タスクの復元前確認

対象はRG35XX H、Andromeda 2606.0（db2a3bd0）です。

| 対象 | 依存・確認項目 |
| --- | --- |
| Auto Scrape Artwork | `/opt/muos/share/task/Auto Scrape Artwork.sh` がSD2の `MUOS/scripts/run-auto-scrape.sh` を経由して `auto-scrape.sh` を呼ぶ。Python 3、Scrappy、対応するSkyscraper、Catalogueを参照する |
| Backup Customizations | `/opt/muos/share/task/Backup Customizations.sh` がSD2の `MUOS/scripts/backup-custom.sh` を呼ぶ。Python 3とローカルの保全先を参照する |
| 標準タスク | 同梱ファイルを使用。別パスで同一内容のタスクは、配置を再現する必要があるか先に確認する |

復元する独自スクリプトと起動タスクは、それぞれローカルのハッシュ台帳、実行属性、参照パスを照合します。Scrappyの実機導入版は未確定です。Skyscraperを含むバイナリは、適合する上流パッケージを特定してから復元します。認証設定・キャッシュ・取得済み画像はローカルで管理します。

予備SDでタスクの表示名と呼び出し経路を確認し、実データへの取得・上書き・バックアップ作成は別途承認された検証で行います。

## PC側の試作

[muOS Device StudioとCatalogueのオフライン試作](device-studio.md)で、ADB CLIと架空バックエンドの検証範囲を管理します。Scrappyの実API・実機への適用は未検証です。

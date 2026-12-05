# 追加タスクと依存関係

Andromeda 2606.0の公式rootfsとの差分を確認しました。同じパス・同じSHA-256のタスクは42本、別パスで内容が一致する標準タスクは6本でした。固有の追加として確認したのは次の2本です。

| タスク | 呼び出し経路 |
| --- | --- |
| Auto Scrape Artwork | `MUOS/scripts/run-auto-scrape.sh` → `auto-scrape.sh` → Scrappy同梱の `Skyscraper.aarch64` |
| Backup Customizations | `MUOS/scripts/backup-custom.sh` → ローカルアーカイブ |

サムネイル取得経路の復元にはPython 3、互換性のあるScrappyとSkyscraper、SD2のCatalogue配置が必要です。Scrappyの実機導入版は未確定です。バックアップの復元範囲と両タスクの実行動作は未検証です。実物の依存バイナリ、取得済み画像、設定ファイルはローカル管理です。

上流の[Scrappy原版](https://github.com/gabrielfvale/scrappy)と[保守フォーク](https://github.com/saitamasahil/scrappy)はMIT、[Skyscraper](https://github.com/muldjord/skyscraper)はGPL-3.0を掲示しています。実機導入版と同梱物の出所を確定してから、個別素材の適用条件を判断します。

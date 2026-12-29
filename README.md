# Game Trend Radar — 內容後端

只處理主後端已通過官方 Followers 與確切日期驗證的遊戲。此 Repo 不查 Followers、不擴大候選、不以補圖時間冒充 Followers 查詢時間。

## 兩條觸發路徑

- 即時事件：`steam_game_qualified`／`steam_game_refresh`／`steam_game_twitch_discovered`，補充單一 AppID，成功後合併公開資料。主後端剛送出事件就中斷時，下一小時會再送一次同一個事件；公開資料已經是這個事件的內容而且沒有缺漏，就不再查 Steam。`steam_game_refresh` 和手動執行一律重查。
- 定時對帳：台灣時間每日 07:30、19:30，由既有 [Cloudflare 排程控制器](https://github.com/danielet087/game-trend-radar-twitch-backend/tree/main/scheduler/cloudflare) 透過 `workflow_dispatch` 觸發；原 GitHub `schedule` 已移除。比對主後端與公開資料，先補未來新作，再補已收錄的歷史遊戲。每輪最多 60 款、40 分鐘內停止啟動新請求。既有 `repository_dispatch` 內容事件繼續即時處理。

Twitch 正式新作是獨立收錄來源，可低於 5,000 Steam Followers。新事件與後續 refresh 必須提供完整 `twitch_admission`；內容後端從資料庫讀取證據指定的同一版本（較早證據記的 GitHub commit 由資料庫的投影紀錄對到），核對 Twitch 正式入列、IGDB 身分與官方 Steam 外部 AppID，再驗證台灣商店正式遊戲、確切日期及成人內容規則。官方 Followers 仍由主後端查詢並提供，失敗不補零。沒有有效來源證據的事件沿用既有門檻。

正式 Twitch 新作的確切台灣商店日期與 Store Browse 時間戳不同時，以同一 AppID 的 `cc=TW`、`l=tchinese` 官方完整日期作月曆依據，記錄 `release_date_normalization=steam_taiwan_store_date_authoritative`、來源與驗證時間。原始 UTC、實際換算的台灣日期與衝突診斷仍完整保存，不偽造時間戳。只有完整來源、日期與診斷互相一致的紀錄能使用此規則；沒有完整日期仍延後處理。既有 UTC 跨午夜一天的正常化規則保留。

直接執行 `enrich_game.py` 時，以 `--twitch-admission JSON_PATH` 傳入來源；來源證據會保留於完整遊戲檔、catalog、月曆、清單與後續對帳，不因一般內容更新消失。

## 內容完整度與重試

檢查大圖、2x 圖片是否已確認、語言資料、TAG 是否已取得、繁中介紹是否已查詢、Followers／日期是否和主後端一致。不是「有 header 就完成」。Steam 未提供 2x 或確實沒有 TAG 可以記為已確認；請求失敗與空白不能混為一談。

TAG 抓取失敗時保留先前有效 TAG，紀錄 `tags_fetch_status=retry`。單款失敗記錄原因並延後 6 小時重試，其餘遊戲繼續；遇 429 停止當輪。`content_refresh_status.json` 記錄實際完成／待補與重試時間，Actions summary 也會列出剩餘量。

## 圖片與內容

直接保存 Store Browse 回傳的 `header`、`main_capsule` 與對應 `_2x` 網址，完整保留各資產的 hash，不自行換檔名猜圖。語言支援、繁中／簡中名稱分別保存；簡中顯示名稱另轉繁體，不篡改原始名稱。

## 台灣商店的 TAG 與遊戲類型

內容補充使用 `cc=TW`、`l=tchinese`。TAG 與遊戲類型直接取自同一款遊戲的台灣繁中商店頁；補充用的 appdetails 也採繁中。頁面資料取不到時，使用同為台灣區繁中的 Store Browse、官方標籤字典與 appdetails 補足，來源欄位會如實區分頁面與 API。名稱與介紹延續繁中優先、簡中轉繁的既有流程。

`tags` 和 `genres` 保留原有英文識別，另存 Steam 官方的 `tag_labels_zh_tw` 與 `genre_labels_zh_tw`。TAG 以 Steam tag ID 對應（`tag_ids`），每個工作階段只查一次官方英文標籤字典，不依不同語言的列表位置硬配。新增但尚無英文名稱的 TAG 使用穩定的 `steam-tag:<id>` 識別。前端官方繁中名稱優先，舊英文 TAG 網址與跨遊戲篩選仍相容。

來源網址、語言、查詢時間及 TAG／類型的成功狀態分別保存。網頁改版、地區不可用或暫時抓取失敗時保留既有標籤與對照資料，交由對帳重試；429 會停止當輪。未取得的類型不會被當成成功的空白清單。

已收錄遊戲可單獨補 TAG／類型，無須重查 Followers、發售日期、介紹或圖片：

```sh
python content_backend/localize_taxonomy.py --data-dir /path/to/frontend/data --cache-dir /path/to/new-run-cache
```

## 繁體中文介紹

同一 AppID 的 Steam 官方繁中優先，其次是官方簡中經 OpenCC `s2tw` 轉成繁體字。沒有官方中文時，保留既有、原文 SHA-256 相符的本站翻譯，再直接顯示 Steam 英文原文。沒有任何介紹時才標記為尚未提供，不進行自動機器翻譯。原文與翻譯分開保存，簡介的語言不代表遊戲本身支援中文。

`short_description` 保存顯示用繁中或英文，`short_description_en` 保存新鮮英文原文，並記錄 `short_description_language`、`short_description_source`、來源網址及 `description_checked_at`。每一輪都取得英文、繁中、簡中三語，不以原文未變、已有英文或已填寫檢查時間作為永久跳過的理由。Steam 日後新增官方中文會自動取代英文。

簡介有獨立排程與到期佇列，不依賴 Followers、成長追蹤、圖片、TAG 或一般內容缺漏。既有 Cloudflare 排程控制器在台灣時間 01:30、07:30、13:30、19:30 觸發 `steam-description-refresh.yml`，每輪最多 100 款、每批 25 款，在 9 分鐘收集預算後停止啟動下一批。合併到 main 的簡介流程更新也會觸發一次，便於立即驗證及補資料。

| 狀態 | 官方簡介回查間隔 |
| --- | --- |
| 缺官方中文，距上市超過 60 天 | 7 天 |
| 缺官方中文，上市前 60 天至上市後 30 天 | 1 天 |
| 已有官方繁中或簡中 | 7 天 |
| 上市超過 30 天的歷史詳情頁 | 30 天 |

`description_refresh_status.json` 保存每款到期與重試 checkpoint。傳輸失敗或三語回應不完整時，保留舊的有效中文與成功檢查時間，6 小時後重試；429 會停止當輪，其餘未處理項目下輪續跑。英文是有效介紹，依正常每日／每週／每月間隔回查，不因缺中文而每 6 小時重抓。

英文備援使用 `short_description_language=en`、`short_description_source=steam_english`，中文則維持 `zh-TW` 與各自官方／人工來源。既有有效官方中文在暫時缺中文時仍保留；舊機器翻譯不能優先於英文。官方日後補上中文，下一次到期回查就會升級。

可單獨執行介紹更新：

```sh
python content_backend/localize_descriptions.py --data-dir /path/to/frontend/data --max-games 100 --max-seconds 540
```

`--force` 可忽略到期時間，但仍遵守每輪數量上限。`--cache-dir` 只輸出本輪診斷資料，絕不讀取舊三語回應來冒充新鮮官方查詢。

簡介、月份、清單、catalog 與 checkpoint 在同一次資料庫寫入發布。發布衝突使用共用 `publish_with_retry`，僅重播已凍結的簡介欄位，不重新呼叫 Steam，也不覆蓋併發更新的 Followers、日期或其他內容。較新的官方簡介檢查時間優先。發布收據保存資料庫版本，`data/publication/steam_descriptions.json` 保存最後發布的排程 slot 以避免同一 slot 重做。

## 主視覺、截圖與預告（`data/media/{appid}.json`）

遊戲頁要用的媒體資料單獨存一個檔，不放進單款紀錄。原因是單款紀錄會被完整複製到月份檔與 `steam_upcoming.json`，而只有遊戲頁需要這些清單。

- **內容**：
  - `hero_image`／`hero_image_2x`：Steam 的 `library_hero` 寬版主視覺，沒有 Logo。
  - `screenshots`：最多 12 張，每張有 600×338 縮圖與原圖。只取全年齡截圖。
  - `trailers`：最多 3 支，只取全年齡預告。每支有封面、短預告 mp4／webm、完整預告的 HLS 與 DASH（h264）。
  - `developers`、`publishers`、`franchises`。
- **網址**：全部指向 Steam CDN（`shared.akamai.steamstatic.com`、`video.akamai.steamstatic.com`），本站不存任何圖片或影片。Steam 的影片伺服器回應 `access-control-allow-origin: *`，網頁可以直接播放。
- **排程**：`steam-media-refresh.yml` 跟在簡介更新之後跑（`workflow_run`），每款新收錄遊戲的內容補完（`Steam qualified game content enrichment`）之後也跑一次，所以新遊戲在下一次整點部署就有媒體檔；合併到 main 時也會跑一次。用台灣 Store Browse 一次查 50 款，還沒到期的遊戲不會重抓。
- **回查**：每週回查一次。內容沒變就只更新 `media_refresh_status.json` 的檢查時間，不改媒體檔。失敗或 Steam 沒回這款時保留舊檔，6 小時後重試；429 會停止當輪。
- **移除**：遊戲離開目錄或被成人審核排除時，下一輪移除它的媒體檔。
- **發布**：用共用 `publish_with_retry` 重播已凍結的媒體檔，只動 `data/media/`、狀態檔與 `data/publication/steam_media.json`（語言或 TAG 有變時還有那幾款的目錄紀錄，見下一節）。主線上若已有較新的媒體檔，以較新的為準。沒有到期也沒有移除時跳過發布，不製造 commit。

```sh
python content_backend/refresh_media.py --data-dir /path/to/frontend/data --max-games 300 --max-seconds 300
```

## 售價、分級、Steam Deck、提前玩、搶先體驗、上市時間、Demo（`data/store_facts.json`）與語言、TAG

同一個工作每一輪都查全部遊戲（台灣 Store Browse，一次 50 款）：售價與特價、台灣分級、Steam Deck 狀態、Steam 的 **Advance Access**（買部分版本可以在正式上市前先玩，https://partner.steamgames.com/doc/store/advancedaccess）、**搶先體驗**、Steam **現在的上市時間**，以及有沒有 **Demo**（免費試玩版）。每款記下 Steam 最後確認的時間。

- **提前玩怎麼查**：Steam 把開始時間放在版本（package）的上市資料 `release.advance_access_date`，商店頁也是讀這個。所以還沒上市、有販售版本的遊戲，會再用 package ID 查一次這些版本（一輪通常多 1～2 個請求）。存成 `advance_access: {starts_at, editions}`，`editions` 是有提前玩的版本名稱；開始時間要早於正式上市才算。豪華版價錢（2026-12-06 起，擁有者：「豪華版價錢也附上」）：遊戲本身的商店資料（`include_all_purchase_options`）就列了每個版本的價錢，不用多請求；有提前玩的版本裡最便宜的那個，照遊戲價錢的讀法存成 `advance_access.price: {free: false, final_cents, (original_cents, discount_pct, discount_ends_at), preorder}`，`preorder` 是遊戲還沒上市（例：《進擊的巨人３》數位豪華版 package 1725136，NT$2,670）；沒有價錢就不放。
- **保留規則**：版本查不到（Steam 錯誤或 429）時保留上次的結果；已經開始的提前玩，正式上市後 Steam 不再回傳也繼續保留；還沒開始、Steam 卻不再列出的就拿掉。
- **上市時間**：存成 `release: {at, coming_soon, display}`。`at` 是 Steam 現在的上市時間（`release.steam_release_date`），`coming_soon` 是還沒上市（Steam 沒說時是 `null`），`display` 是商店怎麼顯示日期（`date_full` 是完整日期；`date_month`、`date_quarter`、`date_year`、`text_comingsoon`、`text_tba` 是只有月份、季、年或文字）。Steam 後端每天拿它跟目錄比，延期或提早上市的遊戲當天就改，不用多查 Steam。
- **搶先體驗**：搶先體驗是另一次上市，大家都能玩，正式上市可能隔一兩年。Steam 的上市資料有 `release.is_early_access`（現在是不是搶先體驗）和 `release.release_from_early_access_date`（結束搶先體驗、正式上市的時間）。存成 `early_access: {active, started_at, full_release_at}`：搶先體驗中時，`started_at` 是 Steam 上市日；結束後 Steam 上市日會變成正式上市日，所以開始時間沿用上次的紀錄（或 `original_steam_release_date`），Steam 沒給正式上市時間時就用新的 Steam 上市日。從來不是搶先體驗的遊戲是 `null`。
- **Demo**：Steam 跟遊戲一起列出的試玩版（`related_items.demo_appid`；Store Browse 只列已經推出的 Demo，有時同一個列兩次）。Demo 是另一個 App，上架時間是它自己的 `release.steam_release_date`：第一次看到時查一次（一輪通常 0～1 個請求），存成 `demo: {appid, released_at}`，之後 Steam 還列著同一個 Demo 就沿用；查不到下一輪再查。Steam 不再列出就是 `null`。網站的月曆在 Demo 上架那天標 Demo，遊戲頁寫有 Demo 可以試玩，開台選題的快上市卡片提醒上市前的實況可能是在玩 Demo。
- **評論**（2026-12-29 起，擁有者同意）：同一個請求順便問 Steam 評論（`include_reviews`），不多發請求。存成 `reviews: {count, percent, level, label}`：評論數、好評百分比、Steam 的評價等級（1～9）和它的字（例：「大多好評」），算所有語言。一則都沒有是 `null`；不到 10 則時 Steam 不評等級，`level` 和 `label` 是 `null`。評論數一直在變，所以只有它變不會提早發布，跟著下一次發布更新（最慢 20 小時）。
- **語言和 TAG**（2026-12-23 起，擁有者同意定期更新）：同一個請求順便問支援語言和 TAG（`include_supported_languages`、`include_tag_count`），不多發請求。跟目錄裡的不一樣才改那款的單款紀錄、月份檔和 catalog，只動語言和 TAG 這幾欄；在這之前，上市後的遊戲平常不會再讀這兩樣。Steam 沒回這兩個清單時保留原來的。有 TAG 不一樣的那一輪會多問一次官方標籤字典（英文、繁中各一次）；讀不到就只先改語言，TAG 下一輪再改。一輪最多改 100 款，其餘下一輪接著改。發布時以最新的紀錄為底，這段時間整款重讀過的遊戲不覆蓋。這幾款列在狀態檔的 `labels_updated_appids`。

## 主機遊戲與 Twitch 遊戲的 Steam 版（`data/steam_references.json`）

公開的主機遊戲（`data/nintendo_upcoming.json`）在 IGDB 上只連到一個 Steam 商品時，網站的遊戲頁改以那個 Steam 版為主。Steam 版不在 Steam 清單裡的，這裡另外存一份 Steam 參考資料，給遊戲頁合併用。這份資料**不是 Steam 收錄**：沒有 Followers、不進 Steam 月曆與清單、不產生雷達動態。

Twitch 才收錄、網站只有簡易遊戲頁的遊戲（`data/twitch_profiles.json`，Twitch 收集寫的 IGDB 資料）也一樣（2026-12-08，擁有者的「34 款」）：IGDB 只列一個 Steam 商品（`steam_appids` 只有一個；之前抓的資料沒有這欄，不算）、不是成人內容（`content_withheld`）的，用同一套核對做 Steam 參考資料，網站把它的遊戲頁換成這個 Steam 版的頁面。同一個商品同時被主機遊戲和 Twitch 遊戲連到時是同一筆，名稱都要對得上；`reference` 另記 `twitch_game_ids`、`twitch_titles`（只連到主機遊戲的那筆跟以前一模一樣）。Twitch 遊戲的資料拿掉或改連別的商品，參考資料也拿掉。Twitch 資料檔讀不懂時整輪不動（`twitch_profiles_unavailable`）；沒有這個檔就當沒有 Twitch 遊戲。每輪的報告（工作紀錄）列出這輪查的每個商品、結果和連到它的遊戲（`checked`），沒通過的名單從這裡看。

- **哪些商品**：主機遊戲的 IGDB 網站欄只連到一個 Steam 商品（`steam_appid` 若有，必須一致；跟網站 `nintendoSteamIdentity` 同一條規則），而且這個商品不在 Steam 目錄、也沒被成人審核排除。
- **名稱核對**：連到同一個商品的每一款主機遊戲，英文名稱都要對得上 Steam 的英文商品名。Steam 名稱可以多出分隔符號後的副標或版本（「KINGDOM HEARTS III + Re Mind (DLC)」「Mafia III: Definitive Edition」），或前後多出品牌字（「Disney Epic Mickey: Rebrushed」），但不能多出數字（「Hela 2」是另一款）；主機遊戲的名稱一個字都不能少，所以合輯（「KINGDOM HEARTS -HD 1.5+2.5 ReMIX-」）不會被當成其中一款。羅馬數字視同阿拉伯數字。
- **內容篩選**：跟 Steam 收錄一樣用 `decide_content` 看同一個 AppID 的分級描述與商店介紹；被排除或待審的都不存。appdetails 的類型必須是 `game`。
- **內容**：台灣商店的英文／繁中／簡中名稱（簡中轉繁）、語言支援、遊玩方式、發售日（照台灣商店顯示的日期；未上市只收已公布確切日期的）、圖片、簡介（同一套繁中／簡中轉繁／英文規則）、TAG 與類型。只留遊戲頁要讀的欄位，檔案不縮排（清單頁會跟目錄一起讀）。
- **影音與售價**：這些 AppID 跟目錄遊戲一樣有 `data/media/{appid}.json` 與 `store_facts.json` 的資料；參考資料拿掉時一起移除。
- **頻率**：每 3 天重查；主機遊戲的連結或名稱變了就立刻重查；失敗 6 小時後重試，已發布的那筆保留；429 停止當輪。每輪最多 60 款、150 秒，跑在影音更新同一個 workflow 的前一步。
- **發布**：跟影音同一個發布（`publish_media`）。重播時以主線最新的主機清單、Steam 目錄與排除清單再過濾一次：主機遊戲下架、Twitch 遊戲的資料拿掉、改連別的商品、商品進了 Steam 目錄，參考資料就拿掉。狀態檔 `data/steam_reference_status.json` 記每個商品最近一次的結果（`accepted`、`title_mismatch`、`excluded`、`content_review`、`not_a_game`、`unavailable`、`error`）。

```sh
python content_backend/refresh_references.py --data-dir /path/to/frontend/data --max-games 60 --max-seconds 150
```

## 同步契約

- `data/games/{appid}.json`：完整單款紀錄。
- `data/catalog.json`：精簡、壓縮排版的清單資料，含內容版本指紋。
- `data/calendar/{YYYY-MM}.json`：月份完整紀錄。
- `data/index.json`、`data/lists/*.json`：索引。
- `data/steam_upcoming.json`：一致的舊格式備援。

上述檔案在同一次資料庫寫入發布。比對完整欄位，不能只比筆數或事件 signature。發布衝突時重新合併最新前端；已抓取的成功內容保存在 runner 暫存，重試發布時不再次呼叫 Steam。較舊官方事件不能覆蓋較新已公開的 Followers／日期。

發布由 `radar_backend.jobs.publish_content` 組裝固定版本 radar-core 的 `publish_with_retry` 與 `DatabaseWorkspace`：每次嘗試在暫存資料夾放主庫最新快照、重播凍結批次，再以世代檢查（compare-and-swap）寫回；被別的寫入搶先就從最新快照重試。單款最多 12 次、對帳最多 8 次；對帳的來源收集和失敗冷卻只執行一次。`data/publication/steam_content.json` 與 catalog 同一次寫入保存來源及實際資料版本，寫入確認後才另產生包含資料庫版本的 artifact 收據。同一批重複發布視為同一次寫入、不會改動資料；用完重試次數會失敗，partial 批次仍如實回報 partial。

發布前先嚴格檢查既有 JSON；損壞檔案不會被當成空資料覆蓋。AppID、月份、清單、index、legacy 及 v3 browser catalog 的內容必須一致。架構細節見 [backend-architecture.md](docs/backend-architecture.md)。

`data/publication/activity_origins.json` 與公開 catalog 在同一次寫入記錄本次實際新增或改日期的遊戲，保留最近 1,000 筆。觸發事件於收集後凍結，發布衝突只重新比較最新公開 catalog；重試及僅修改圖片、名稱等內容不會重複產生活動。`steam_game_twitch_discovered` 標為 `twitch_rankings`、`steam_game_qualified` 標為 `steam_official_verification`、`steam_game_refresh` 標為 `steam_metadata_refresh`，定時對帳標為 `steam_catalog_sync`。既有 Twitch 收錄證據不代表本次日期更新也來自 Twitch。只有上游明示 `discovery_source=steam_daily_search`，且來源 repository 與 workflow 分別為 `danielet087/game-trend-radar-backend`、`steam-two-phase.yml` 時，官方資格事件才標為 `steam_daily_search`；目前未提供這組證據的事件沿用官方驗證標示。

`public_catalog.py` 的欄位投影與主後端同名模組同步維護。

## 驗證

```bash
python -m pip install -r content_backend/requirements.txt
PYTHONPATH=content_backend python -m unittest discover -s content_backend -p "test_*.py" -q
```

正式工作只需要 `TURSO_DATABASE_URL`、`TURSO_AUTH_TOKEN`：輸入從資料庫寫進一般資料夾，發布寫回資料庫，不 clone、不 push，2026-12-02 起不再使用 `FRONTEND_REPO_TOKEN`。離線測試用自己的 SQLite 資料庫，workflow 跑測試的那一步把 Turso 設定清空。

## 一般限制級作品的通用內容判斷

收集與內容發布共用 `radar_core.domain.mature_content` 的同一套判斷，所有新 AppID 都適用。
Descriptor 3 仍排除；descriptor 4 會依同一 AppID 的官方遊戲介紹判斷主要內容，不能只因裸露或性內容警語就當成色情遊戲。
資料不足／衝突時標成可重查的 `content review pending`，沿用既有失敗重試與定期補資料流程，不寫成永久色情排除。
當前官方介紹、原始 descriptors 與判斷原因保存於內容記錄，快取重播同樣檢查證據；沒有證據的舊快取會重新收集。
歷史清單中僅有 descriptor 4 的項目會重新調查，這些歷史資料不作為個別 AppID 的收錄白名單。

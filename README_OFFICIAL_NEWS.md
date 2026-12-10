# 台港澳官網公告分流

沿用 `scan_official_news.py` 和同一份官網去重 Issue，每 30 分鐘排程掃描一次（第 7、37 分；GitHub 排程可能延遲）。兌換碼、YouTube 與陸服商品工作流程維持各自的設定與紀錄。

## 分流規則

| 新公告 | 燕雲快報 | 止戈為武論壇 |
| --- | --- | --- |
| 標題含「流派平衡調整公告」 | 不發送 | 每篇公告建立一篇論壇貼文，收錄流派、PvE 與 PvP 內容並附官方連結 |
| 一般公告有明確流派或戰鬥調整章節 | 照常發完整公告連結 | 另外發布該篇的流派、PvE 或 PvP 章節 |
| 其他活動、外觀或維護公告 | 照常發送 | 不發送 |

專屬流派平衡公告收錄完整內文，包含一般、PvE 與 PvP 改動。一般公告只依明確章節標題收錄流派、武學、奇術、基礎體驗、戰鬥、止戈、副本、覺障林或百業戰等調整，不以內文關鍵字猜測。長內容依段落拆成同一篇論壇中的訊息，每段小於 Discord 2,000 字限制；章節使用 `## **小標題**`，流派與次級章節使用 `### **小標題**`，放大加粗。官方來源與日期另附卡片。舊版已排程快照仍沿用原格式。

## 設定

1. Discord 伺服器設定 → 整合 → Webhooks，新增 Webhook，頻道選「止戈為武」論壇。
2. GitHub Settings → Environments → `discord-production` → Add environment secret。
3. 名稱填 `PVP_DISCORD_WEBHOOK_URL`，內容填該論壇的原始 Webhook 網址；只填一個，不附 `thread_id`。
4. 保留 `OFFICIAL_DISCORD_WEBHOOK_URLS`。一般公告繼續使用原有的一個或多個 Webhook。

一篇公告建立一篇論壇貼文；後續公告另開新篇，方便各版本討論。自動標籤使用既有「更新情報」的 ID：可在 `official-forum-settings.json` 的 `channels` 下按論壇頻道 ID 設定 `{ "更新情報": "標籤ID" }`。也可在同一 Environment 提供 `PVP_DISCORD_BOT_TOKEN`；若已有 `DISCORD_BOT_TOKEN` 則沿用，程式會讀取並核對同一伺服器／論壇的標籤，不建立新標籤。Bot 另需原有的檢視頻道及管理貼文權限，才能編輯既有論壇標題與標籤；程式不會自行授予權限。只有 Webhook 時仍可更新內文與建立新貼文，但無法改既有論壇標題。密鑰不公開、不放程式碼或聊天。

## 排程與手動模式

Actions → **Scan WWM official news** → Run workflow：

- `scan`：正常掃描與分流；推送成功才記錄各收件頻道的回執。
- `preview`：唯讀公告列表。
- `preview-routing`：唯讀分流預覽；可在 `article_url` 指定官網公告，不發 Discord、不改去重紀錄。
- `test`：對燕雲快報各發一則既有公告測試；不改去重紀錄。
- `test-pvp`：向止戈論壇開一篇標有「測試」的貼文；預設選最新流派平衡公告，也可填 `article_url`；不改去重紀錄。

修改監控程式或其測試時，push 也會觸發同一個序列工作流程，先跑測試再正常掃描。所有排程、手動、push 使用原有 concurrency group，避免同時更新去重狀態。

## 紀錄與重試

- 新分流沿用既有已讀紀錄，不會把歷史公告整批補推到論壇。第一次部署到全新儲存庫時仍只建立基準，不推舊文。
- 已排入佇列的舊版公告保留原投遞計畫與已送達回執，避免升級時改投或重送。
- 新公告保存分流快照；各頻道成功回執分別保留。快報已送達、論壇暫時失敗時，不重發快報。
- 缺少或無法驗證止戈 Webhook 時，一般公告繼續處理；需要論壇的資料保留待發。
- 一般公告內文無法解析時保留待分流，避免漏掉未能核對的流派或戰鬥章節。專屬流派平衡公告可依確定標題分流，只提供完整原文連結。
- 以公告網址判斷新文；同網址公告後續編修不會自動觸發另一篇通知。
- 論壇發送前先保存傳送狀態。收到明確拒絕時可重試；連線中斷、5xx 或發送後回執失敗時，保留待確認狀態，避免重複開篇。

若論壇已出現訊息、工作流程卻顯示待確認：複製該篇**訊息連結**，手動執行 `scan`，填入 `recover_pvp_message_url`。程式會使用同一 Webhook 讀回訊息並比對官方網址、標題、章節快照與伺服器；符合才補記回執，不發新篇。若未收到，保留待確認狀態供維護者核對，不要清空去重 Issue。

## 測試

```sh
python -m unittest discover -s test -p test_official_news.py
```

只使用 Python 標準函式庫；測試採模擬 HTTP 與狀態儲存，不會傳送真實 Discord 訊息。

## 官方參考

- 流派平衡公告範例：https://www.wherewindsmeetgame.com/hmt/news/official/1113PathBalance.html
- 一般公告內的流派平衡章節：https://www.wherewindsmeetgame.com/hmt/news/official/723update.html
- Discord 論壇 Webhook：https://docs.discord.com/developers/resources/webhook#execute-webhook

## 補發指定歷史公告

`official-pvp-backfill.json` 列出已授權補發的網址與 request_id；每個 request_id／網址只補發一次，只發到止戈論壇。原本的官網已讀基準不變。發送完成後保留貼文與訊息 ID，重跑、排程或合併重複狀態 Issue 都不會再開一篇。

持續更新的彙整公告可指定 `section_title` 和 `section_date`，只擷取該日期章節；例如 2.0 的 7 月 23 日內容。這類貼文顯示「本次調整日期」，避免與來源頁後續更新日期混淆。

此次清單僅補發使用者指定的 1.7、2.0、2.3、2.4 四篇。傳送結果不明時沿用待確認保護，亦可用完整訊息連結補記回執。

## 原篇修訂

`official-forum-updates.json` 以 revision、原歷史 request_id 與官方網址指定原篇修訂。只更新既有 Webhook 訊息，長內容接續至同篇討論；保留原討論與已讀基準，不刪除或重建貼文。完成回執會跳過已做的修訂。段落 POST 前也保存待確認狀態；結果不明時，可使用原有 `recover_pvp_message_url` 核對該段訊息，避免重複發送。

2.0 的顯示標題統一為「7月23日2.0版本流派平衡調整公告」，來源仍連到官方原文；僅擷取彙整頁內 7 月 23 日的流派平衡章節，不混入其他日期。

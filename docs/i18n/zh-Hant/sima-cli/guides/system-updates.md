# 系統更新操作

使用 `sima-cli update` 操作每日建置、已簽署的 eLxr 3.0 SWU 組合包、A/B 檢查、儲存空間暫存，以及持久性覆蓋層處理。

命令參考：[`sima-cli update`](../../../../sima-cli/commands/sima-cli-update.md)

## eLxr 3.0+ 公開版本

eLxr 3.0+ 的公開 SWU 流程在未指定版本時，會解析已發佈的 GA 版本。明確指定 `ga`、`beta` 或 `alpha` 時，也會使用相同的 Developer Portal 版本中繼資料。明確指定版本、SWU 檔案及 URL 的既有行為維持不變。內部每日建置使用既有目錄。

執行 eLxr 2.1.3 的裝置只使用 Debian APT 鏡像站：未指定版本時安裝最新套件，明確指定的套件版本則會透過 APT 檢查。此流程不讀取 `releases.json`，也不接受發行通道選擇器。若要從 eLxr 2.1.3 移轉至 3.0+，請依照[從 2.1.3 轉換至 3.0.0](https://developer.sima.ai/hardware/reference/tech-notes/convert-2-1-3-to-3-0-0)指南操作。

## 在 Modalix eLxr 3.0+ 開發板上單獨更新 tRoot

> **警告：單獨更新 tRoot 可能導致兩個 OS 插槽都無法開機。**
> 此操作保留 eLxr，並寫入開機所需的 SPI 韌體。切換 OS 插槽可能無法還原舊韌體，復原時可能需要外接 SPI 燒錄器。請先停止應用程式並確保供電穩定。燒錄和驗證期間切勿重新開機、斷電或中斷連線。

指定 Net Boot 使用的本機 `troot_blob.be`，無須額外的簽署金鑰或核准檔案。請只使用來源可信、符合開發板、載板、安全開機設定與已安裝 OS 版本的映像檔。CLI 無法在寫入前驗證檔案真偽、判斷組建版本或防止降級。簽署金鑰錯誤可能導致無法開機。若有可信的發行版 SHA-256，請與顯示值核對。傳輸檢查與 SPI 回讀只能確認資料一致。

遠端操作前，請透過其他管道驗證 SSH 主機金鑰並儲存至 known_hosts。在板上執行時省略 `--ip`。套用前請確認裝置識別資訊、現有韌體、OS 插槽及檔案雜湊值。

```bash
sima-cli update --ip 192.0.2.1 --troot_only --troot_file ./troot_blob.be --dryrun
sima-cli update --ip 192.0.2.1 --troot_only --troot_file ./troot_blob.be
```

預設回答為 **No**。無人值守時須同時指定 `--yes` 與 `--accept-troot-risk`，仍會執行驗證。原有的 Yocto 轉換流程仍指定發行版本，無須 `--troot_file`。

開發板會獨立於 SSH 工作階段執行 `simaai-trootctl full-flash`。**若驗證失敗、連線中斷或結果不明，請維持供電，切勿重試或重新開機。** 請保存畫面所示診斷目錄中的 `flash.log` 與 `tool.log`，再聯絡支援團隊。`/run` 內的紀錄會在重新開機後消失。逾時不會停止燒錄程序。

驗證成功後可手動重新開機，或在套用時指定 `--reboot`。遠端自動重新開機後會確認開機 ID 已變更、裝置相符、正常開機且 OS 插槽與版本維持不變。本機或手動重新開機後，請將 `sudo simaai-trootctl version` 與 `sima-cli update --inspect` 的輸出與預覽比對。請核對執行中的 tRoot 組建是否符合目標發行版。自動驗證會指出版本降低或組建時間未推進，但這項檢查在重新開機後才執行，無法防止寫入不相容的韌體。

## eLxr 3.0+ 內部每日更新

內部模式會顯示預先發行警告。在已執行 eLxr 3.0+ 的 Modalix 裝置上，`sima-cli -i update` 會先查詢 Artifactory。若缺少認證資訊、收到 HTTP 401/403 或 5xx 回應、連線失敗或逾時，會改用[每日平台索引](https://artifacts.neat.sima.ai/daily-platform-images/index.json)。若查詢成功但沒有符合建置，則不會改用備援來源。

```bash
sima-cli -i update -f -v 3.0
sima-cli -i update -f -v 3.0.0_daily_develop_B1247
```

精確符合結果優先。部分查詢會篩選索引，並由新到舊顯示符合結果。只有包含 palette SWU 的建置符合資格。鏡像站下載會在簽署安裝前驗證索引中的大小與 SHA-256。使用 `-f` 時，Artifactory 成品下載失敗只可改用同一個已選定建置。缺少成品或完整性檢查失敗會在安裝前停止。

執行 eLxr 2.1.3 的裝置保留原有 APT 更新行為及 `--force` 政策。若要將這些裝置移轉至 3.0，請依照上方連結的轉換指南操作。

## eLxr 3.0 已簽署 A/B 更新

在已佈建 A/B 的 Modalix 系統上，`update` 會將已簽署的完整系統 SWU 安裝至非作用中槽位，同時保留執行中槽位及 `/data`。

```bash
sima-cli update /path/to/full-system.swu
sima-cli update --ip 192.168.6.5 /path/to/full-system.swu
sima-cli update --inspect
sima-cli update --ip 192.168.6.5 --inspect
```

暫存作業依序檢查 `/data`、`/media/nvme/swupdate`，再檢查 `/tmp`，需要組合包大小再加 64 MiB 餘裕。SWUpdate 也需要 `/tmp` 中的解壓縮空間。若 `/tmp` 位於 RAM，即使 `df` 顯示空間足夠，仍會檢查可用 RAM。只有在系統仍保留至少 512 MiB 或 RAM 的 10%（取較大者）時，才可針對目前掛載擴大專用 tmpfs。`--dryrun` 只回報可行的擴充，不變更掛載。

除 `--dryrun` 外，使用 NVMe 前會以讀寫模式掛載或重新掛載。成功安裝後立即移除下載的組合包與暫存內容。失敗時保留暫存組合包供診斷；絕不移除使用者提供的來源檔案。

遠端更新在主機下載，傳輸到選定的板端儲存空間、驗證傳輸校驗碼，再於板端執行 SWUpdate。本機與遠端模式都會驗證已簽署組合包並選取 `update,full`。若沒有 `/etc/swupdate/public.pem`，會暫時佈建隨附的 SiMa 憑證，之後移除；既有金鑰會保留。`--force` 只改變鏡像站備援行為，絕不停用簽章驗證。

成功安裝後需要重新開機。使用 `--reboot` 時，遠端更新會重新連線並驗證新槽位及健康確認。連線中斷或安裝失敗應先檢查，再重試。

## A/B 檢查

`--inspect` 顯示兩個槽位、版本與有效性、執行中及下次開機槽位、待處理更新與回復狀態，以及開機次數。絕不下載或安裝韌體、切換槽位、重新開機，或自我更新 sima-cli。

對持久性覆蓋層映像，檢查會先驗證底層裝置，再從 `/oldroot` 的原始根檔案系統讀取作用中版本。必要時會停用日誌重播，暫時將另一個根檔案系統掛載為唯讀，然後還原先前 LVM 啟用狀態。缺失或無法驗證的中繼資料維持未知。

### 回復後還原已停用的插槽

執行 `sima-cli update --inspect`。如果開機模式為 `rollback boot`，請重新啟動一次，再次檢查。正常開機後仍可能顯示 `Rolled back: yes`。只有在檢查結果指出失敗的啟用作業仍在等待處理時，才在開發板上執行 `sudo simaai-trootctl upgrade-flag clr`，然後再次檢查。

執行 `sima-cli update image.swu`，將 `image.swu` 換成已確認可正常運作且已簽署的完整套件路徑。切換插槽或部分更新無法還原已停用的插槽。安裝成功後，請保留新啟用作業的待處理旗標並重新啟動。確認兩個插槽均有效、系統正從已還原的插槽執行，且待處理和回復旗標均已清除。

## 處理持久性覆蓋層自訂內容

檢查與一般 3.0 更新會顯示唯讀的覆蓋層概覽。報告比較實際生效與下層的 dpkg 資料庫，並將上層項目分類為設定／服務、本機軟體候選、刪除項目、套件狀態、快取／日誌及其他檔案。`--verbose` 加入完整套件比較與各類別數量。

當 `simaai-palette-*` 指出不同的套件集合建置 ID 時，sima-cli 會警告持久性中繼資料來自較早映像，且 APT 可能回報錯誤版本或混用映像與覆蓋層檔案。複製至上層的檔案不會自動被視為刻意自訂；無法取得或讀取的基準資料會直接回報，不會猜測。

更新期間若套件建置不相符，會提供清理覆蓋層流程：

1. 驗證選定 SWU 支援 `SWUPDATE_CLEAN_OVERLAY`。
2. 在 `/data/.overlay-backup` 儲存清冊並計算校驗碼。
3. 啟用覆蓋層清理後執行 SWUpdate。
4. 印出重新開機後的驗證與重新安裝指引。

使用 `-y` 時，偵測到不相符會自動選擇清理。未使用 `-y` 時，使用者可保留覆蓋層。缺少清理契約的組合包會在安裝或備份前被拒絕。清冊記錄套件選擇、映像識別資訊、路徑、擁有權及權限，但不包含檔案內容、dpkg 資料庫、APT 快取或完整上層。這是復原資訊，不是自動還原封存檔。遠端 DevKit 也可透過 `--ip` 使用相同流程。

### 不更新韌體，僅重設覆蓋層

使用 `sima-cli update --reset-overlay`，即可在不下載套件包或切換插槽的情況下，捨棄目前的 eLxr 3.0+ 覆蓋層。加入 `--dryrun` 可預覽操作，加入 `--reboot` 可在清理後重新啟動，或使用 `--ip ADDRESS` 指定遠端開發板。除非指定 `-y`，否則需要確認。重設後請儘速重新啟動。

此操作會移除本機套件、軟體、設定、憑證資料及家目錄中的檔案。請先備份所需檔案。其他 `/data` 檔案會保留。相同且已驗證的中繼資料清單會儲存在 `/data/.overlay-backup` 下，但不包含檔案內容。網路與 SSH 設定可能還原為映像的預設值。重新啟動後，請重新連線並執行 `sima-cli update --inspect`。

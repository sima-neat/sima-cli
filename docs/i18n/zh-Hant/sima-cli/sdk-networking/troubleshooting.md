# 疑難排解：SDK 網路問題

當 SDK 容器、Insight UI、DevKit SSH、RTSP、WebRTC 視訊或工作區同步未如預期運作時，請使用網路診斷工具。

診斷指令為唯讀模式。它會檢查主機路由、Docker 容器狀態、已發布的連接埠、Insight 連接埠對應、防火牆狀態以及選取的 Linux 網路詳細資訊。

## 快速檢查一下。

```bash
sima-cli sdk doctor network --devkit <devkit-ip>
```

如果存在多個 SDK 容器，請提供容器名稱：

```bash
sima-cli sdk doctor network --devkit <devkit-ip> --container <container-name>
```

## 收集一份支援資料包。

當您需要 SiMa 支援時，請收集以下資料：

```bash
sima-cli sdk doctor network --devkit <devkit-ip> --collect
```

選擇輸出位置：

```bash
sima-cli sdk doctor network --devkit <devkit-ip> --collect --output ~/sima-sdk-network-doctor.tar.gz
```

這個套件包含經過清理的主機、Docker、路由、防火牆、NetworkManager，以及 Insight 埠對應診斷工具。它的用途是提供網路支援。請勿手動將 SSH 金鑰、Docker 憑證檔案、瀏覽器 Cookie 或其他機密資訊新增到封存檔中。

## 常見發現。

| 尋找 | 意義 | 建議的行動方案 |
| --- | --- | --- |
| `vpn-route` | 前往 DevKit 的路徑會經過 VPN 或隧道介面。 | 斷開 VPN 連線，或調整路由設定，讓 DevKit 使用面對實際 DevKit 的介面。 |
| `missing-simasdkbridge` | SDK 容器正在執行，但尚未連接到 `simasdkbridge`。 | 重新建立或重新啟動 SDK，使用 `sima-cli sdk setup`。避免直接啟動 VS Code 開發容器，以用於 DevKit 工作流程。 |
| `host-network-mode` | SDK 容器已使用 Docker 主機網路啟動。 | 重新建立 SDK，使用 `sima-cli sdk setup`；主機網路不是支援的 Insight 埠模型。 |
| `port-map-mismatch` | Docker 公布的端口與產生的 Insight 端口映射不符。 | 重新建立 SDK 容器，以便 `sima-cli` 可以重新產生連接埠，並與 Insight 的設定一起使用。 |
| `stale-port-bindings` | 已停止的 SDK 容器已儲存 Docker 埠繫結，但這些繫結現在已無法使用。 | 透過 `sima-cli sdk setup` 移除或重新建立容器。 |
| `nm-shared-iptables-blocking` | NetworkManager 的共享網路功能會在達到 Docker 規則之前，拒絕 SDK 橋接流量。 | 執行 `sima-cli sdk network repair --devkit <devkit-ip>`；如果修復程式必須在重新連線或重新啟動後仍然有效，請新增 `--persist`。 |
| `container-devkit-reachability` | SDK 容器無法確認是否能透過 SSH 或 ping 命令連線至 DevKit。 | 確認 DevKit 的 IP 位址、線纜/網路路徑、DevKit 的 SSH 服務，以及主機防火牆。 |

## DevKit 依賴套件下載失敗。

當 DevKit 使用建議的共用網路連線時，它會依賴主機來取得網際網路連線。如果 DevKit 上發生套件安裝、相依性下載或外部服務存取失敗的情況，請檢查：

- 主機電腦可以連接到網際網路。
- 主機的共用網路介面仍然處於啟用狀態。
- VPN 路由未正確擷取 DevKit 路由。
- Linux 如果 NetworkManager 重新建立共用連線，轉發／NAT 規則仍然存在。

執行：

```bash
sima-cli sdk doctor network --devkit <devkit-ip>
```

如果醫生回報了 NetworkManager 共享網路出現封鎖問題，請執行醫生回報中顯示的修復指令。

## 修復 Linux 共用網路的路由設定。

在採用 NetworkManager 共享網路的 Ubuntu/Linux 主機上，執行：

```bash
sima-cli sdk network repair --devkit <devkit-ip>
```

在套用執行階段修復後，安裝持續性分派器掛鉤：

```bash
sima-cli sdk network repair --devkit <devkit-ip> --persist
```

本次修復的範圍僅限於 SDK 橋接和偵測到的面向 DevKit 的共享網路路徑。它不會將 Docker 切換到主機網路，也不會將全域 `FORWARD` 原則設定為 `ACCEPT`。

## 維修後請進行確認。

再次執行診斷程式：

```bash
sima-cli sdk doctor network --devkit <devkit-ip>
```

然後開啟以下由系統提供的 Insight URL：

```bash
neat --json
```

如果瀏覽器無法開啟 Insight，請確認 `mainUI` 主機的連接埠是否可從主機瀏覽器存取，以及 SDK 容器是否由 `sima-cli sdk setup` 啟動。

## Insight 檢視器 URL 路由

建立或重新建立已啟用 Insight 的 SDK 容器時，SDK 設定程序會將 `direct` 寫入從主機掛載的 `insight-config/url-routing` 檔案。這會取代先前的路由宣告，包括 `proxy`。不需要命令列參數。Insight 會使用瀏覽器請求的主機與已發布的 `videoUI` 連接埠來建立檢視器 URL，而不會將本機啟動提示視為共用 Proxy 來源。

SDK 設定程序不會變更 `launch-url`。除了下文說明的 WSL2 情況之外，也不會變更 `browser-ice-address`。CloudEx DevKit 配對與瀏覽器 URL 路由是分開的。`--no-insight` 與 `--minimal` 不會寫入路由宣告。重複使用現有容器時，不會執行這個建立時的初始化程序。

在使用預設 NAT 模式並於發行版內安裝 Docker Engine 的 WSL2 上，sima-cli 會在建立 SDK 容器時，以及每次啟動現有容器之前，將發行版 `eth0` 介面卡的位址寫入 `browser-ice-address`，因為此位址可能會在 WSL 重新啟動後變更。Insight 會將此位址提供給瀏覽器用於 WebRTC（視訊檢視器與網路攝影機發布）。由於 Windows 只會將 TCP 轉送至 WSL，Windows 上的瀏覽器無法為此使用 `localhost`，也無法連線到 CloudEx 或 VPN 通道位址。`CONTAINER_HOST_IP` 仍是供 DevKit 使用的位址。手動寫入的值會在下次啟動時被取代。在鏡像模式等其他網路模式下，或使用 Docker Desktop 時，sima-cli 不會寫入此檔案。先前由 sima-cli 寫入的位址會被移除，讓 Insight 改回使用 `CONTAINER_HOST_IP`，但手動變更的值會保留。Insight 會在啟動時讀取此檔案：若在執行中的容器內變更此檔案，請在該容器內執行 `insight-admin restart`。

託管 ALB／共用入口的佈建程序必須在 **SDK 設定完成後**套用路由覆寫：將公開 URL 寫入 `launch-url`，並將 `proxy` 寫入 `url-routing`，然後重新啟動 Insight 並驗證 `/api/health` 與 `/api/viewer-url`。重新建立 SDK 容器會將路由重設為 `direct`，因此託管佈建步驟每次都必須重新套用 `proxy`。此整合由託管團隊負責。CloudEx 傳輸與 ALB/nginx 規則需另外設定。

如果舊版本機容器傳回使用 Insight 後端連接埠的檢視器 URL，並出現 404，請將 `direct` 寫入 `/home/docker/.insight-config/url-routing`，然後在該容器內執行 `insight-admin restart`。請勿將此本機修復方式套用至託管 ALB／Proxy 環境。

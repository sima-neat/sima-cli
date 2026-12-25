# sima-cli 指令參考

為 sima-cli 命令列介面所產生的 Markdown 參考文件。

## 安裝

對於大多數使用者來說，請從您作業系統的官方公開安裝程式網址下載並安裝最新版本。

### Linux、macOS 和 DevKit

從終端機執行安裝程式：

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash
```

安裝完成後，開啟一個新的終端機或重新載入您的 shell 設定檔，然後驗證安裝是否成功：

```bash
sima-cli --version
```

### Windows PowerShell

從 PowerShell 下載並執行 Windows 安裝程式：

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/windows.bat -OutFile windows.bat
.\windows.bat
```

安裝完成後，開啟新的命令提示字元或 PowerShell 視窗，然後驗證安裝是否成功：

```powershell
sima-cli --version
```

### 進階：選擇一個分支或版本。

僅在您需要選擇特定的經過測試的分支版本或發布版本，而不是安裝最新的官方 PyPI 發布版本時，才使用 `install.py`。

在 Linux、macOS 或 DevKit 上：

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/install.py -o sima-cli-install.py
python3 sima-cli-install.py
```

安裝特定分支或版本：

```bash
python3 sima-cli-install.py feature/my-branch latest
python3 sima-cli-install.py v2.1.6 latest
```

在 Windows 的 PowerShell 中：

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/install.py -OutFile sima-cli-install.py
python .\sima-cli-install.py
```

若要安裝特定分支或版本：

```powershell
python .\sima-cli-install.py feature/my-branch latest
python .\sima-cli-install.py v2.1.6 latest
```

發布標籤，例如 `v2.1.6`，可從公用 PyPI 安裝。分支名稱可安裝來自 `artifacts.neat.sima.ai/sima-cli` 的經過測試的成品。

也可以直接安裝公用 PyPI 的發布版本：

```bash
pip install sima-cli
```

## 指南

| 指南 | 描述 |
| --- | --- |
| [開機映像與網路開機操作](guides/boot-image-and-netboot.md) | 使用 `sima-cli bootimg` 準備本機或下載的映像、安全設定遠端網路開機、處理位址變更，並準備要燒錄的 eMMC。 |
| [SDK 設定與擴充功能管理](guides/sdk-setup.md) | 執行 `sima-cli sdk setup` 時，選擇選用 SDK 服務、瀏覽器版 VS Code 擴充功能，以及 Model Compiler 安裝來源。 |
| [tRoot SPI 快閃記憶體燒錄](guides/spi-flash.md) | 使用 `sima-cli update --spi-flash`，從 Windows、macOS 或 Linux 電腦透過 Total Phase Aardvark I2C/SPI Host Adapter 燒錄 Modalix tRoot SPI 快閃記憶體。 |
| [系統更新操作](guides/system-updates.md) | 使用 `sima-cli update` 操作每日建置、已簽署的 eLxr 3.0 SWU 組合包、A/B 檢查、儲存空間暫存，以及持久性覆蓋層處理。 |
| [Neat SDK 網路設定](sdk-networking/index.md) | Neat SDK，也稱為 Neat 開發環境，在 Docker 容器中執行。`sima-cli sdk setup` 會建立容器、準備主機工作區掛載點、在啟用時啟動 Insight，並發布主機瀏覽器和 DevKit 在開發期間使用的容器連接埠。 |
| [將 SDK 網路變更還原。](sdk-networking/rollback.md) | 當您想要檢查或撤銷 SDK 設定或網路修復所做的 Linux 主機網路變更時，請使用「還原」功能。 |
| [疑難排解：SDK 網路問題](sdk-networking/troubleshooting.md) | 當 SDK 容器、Insight UI、DevKit SSH、RTSP、WebRTC 視訊或工作區同步未如預期運作時，請使用網路診斷工具。 |

## 頂層指令

| 指令 | 描述 |
| --- | --- |
| [`sima-cli appzoo`](../../../sima-cli/commands/sima-cli-appzoo.md) | 從 App Zoo 取得範例應用程式。 |
| [`sima-cli bootimg`](../../../sima-cli/commands/sima-cli-bootimg.md) | 為 SiMa DevKit 準備一個可開機的映像檔。 |
| [`sima-cli cloudex`](../../../sima-cli/commands/sima-cli-cloudex.md) | 透過加密通道連線到指派給您的 DevKit。 |
| [`sima-cli device`](../../../sima-cli/commands/sima-cli-device.md) | 在區域網路中搜尋附近的 SiMa.ai 裝置。 |
| [`sima-cli download`](../../../sima-cli/commands/sima-cli-download.md) | 從指定的網址下載檔案或整個資料夾。 |
| [`sima-cli install`](../../../sima-cli/commands/sima-cli-install.md) | 安裝 SiMa 套件。 |
| [`sima-cli login`](../../../sima-cli/commands/sima-cli-login.md) | 透過 SiMa 開發者入口網站進行驗證。 |
| [`sima-cli logout`](../../../sima-cli/commands/sima-cli-logout.md) | 登出時，請刪除快取中的憑證和設定檔。 |
| [`sima-cli media`](../../../sima-cli/commands/sima-cli-media.md) | 列出並下載公開 Insight 媒體目錄中的影片。 |
| [`sima-cli mla`](../../../sima-cli/commands/sima-cli-mla.md) | 機器學習加速器工具。 |
| [`sima-cli models`](../../../sima-cli/commands/sima-cli-models.md) | 預設瀏覽並下載正式環境的 Model Registry 成品。 |
| [`sima-cli modelzoo`](../../../sima-cli/commands/sima-cli-modelzoo.md) | 從 Model Zoo 存取模型。 |
| [`sima-cli neat`](../../../sima-cli/commands/sima-cli-neat.md) | 尋找、下載並安裝 Neat 建置產生的成品。 |
| [`sima-cli network`](../../../sima-cli/commands/sima-cli-network.md) | 在 DevKit 上設定網路 IP 位址。 |
| [`sima-cli nvme`](../../../sima-cli/commands/sima-cli-nvme.md) | 在搭載 NVMe 儲存裝置的 Modalix SoM 與 DVT DevKit 上執行 NVMe 作業。 |
| [`sima-cli packages`](../../../sima-cli/commands/sima-cli-packages.md) | 管理 sima-cli 套件登錄檔（列出、檢查、清理等）。 |
| [`sima-cli palette`](../../../sima-cli/commands/sima-cli-palette.md) | 尋找、下載並安裝 Neat 建置產生的成品。 |
| [`sima-cli peripherals`](../../../sima-cli/commands/sima-cli-peripherals.md) | 顯示連接到此 DevKit 的攝影機與麥克風。 |
| [`sima-cli playbooks`](../../../sima-cli/commands/sima-cli-playbooks.md) | 安裝並管理劇本（Codex/Claude）。 |
| [`sima-cli sdcard`](../../../sima-cli/commands/sima-cli-sdcard.md) | 為 MLSoc DevKit 或 Modalix 的早期測試版本，準備好 SD 卡作為資料儲存裝置。 |
| [`sima-cli sdk`](../../../sima-cli/commands/sima-cli-sdk.md) | 管理並啟動 SiMa SDK 容器環境。 |
| [`sima-cli selfupdate`](../../../sima-cli/commands/sima-cli-selfupdate.md) | 手動從 PyPI 或直接的 wheel URL 更新 sima-cli。 |
| [`sima-cli serial`](../../../sima-cli/commands/sima-cli-serial.md) | 連接到 DevKit 的 UART 序列埠控制台。 |
| [`sima-cli tls-info`](../../../sima-cli/commands/sima-cli-tls-info.md) | 顯示 sima-cli 使用的 TLS 程式庫，以及 HTTPS 端點協商的結果。 |
| [`sima-cli update`](../../../sima-cli/commands/sima-cli-update.md) | 更新 SiMa DevKit、遠端裝置或 Linux PCIe 主機。 |

## 完整指令清單

- [`sima-cli`](../../../sima-cli/commands/sima-cli.md)
- [`sima-cli appzoo`](../../../sima-cli/commands/sima-cli-appzoo.md)
- [`sima-cli bootimg`](../../../sima-cli/commands/sima-cli-bootimg.md)
- [`sima-cli cloudex`](../../../sima-cli/commands/sima-cli-cloudex.md)
- [`sima-cli device`](../../../sima-cli/commands/sima-cli-device.md)
- [`sima-cli download`](../../../sima-cli/commands/sima-cli-download.md)
- [`sima-cli install`](../../../sima-cli/commands/sima-cli-install.md)
- [`sima-cli login`](../../../sima-cli/commands/sima-cli-login.md)
- [`sima-cli logout`](../../../sima-cli/commands/sima-cli-logout.md)
- [`sima-cli media`](../../../sima-cli/commands/sima-cli-media.md)
- [`sima-cli mla`](../../../sima-cli/commands/sima-cli-mla.md)
- [`sima-cli models`](../../../sima-cli/commands/sima-cli-models.md)
- [`sima-cli modelzoo`](../../../sima-cli/commands/sima-cli-modelzoo.md)
- [`sima-cli neat`](../../../sima-cli/commands/sima-cli-neat.md)
- [`sima-cli network`](../../../sima-cli/commands/sima-cli-network.md)
- [`sima-cli nvme`](../../../sima-cli/commands/sima-cli-nvme.md)
- [`sima-cli packages`](../../../sima-cli/commands/sima-cli-packages.md)
- [`sima-cli palette`](../../../sima-cli/commands/sima-cli-palette.md)
- [`sima-cli peripherals`](../../../sima-cli/commands/sima-cli-peripherals.md)
- [`sima-cli playbooks`](../../../sima-cli/commands/sima-cli-playbooks.md)
- [`sima-cli sdcard`](../../../sima-cli/commands/sima-cli-sdcard.md)
- [`sima-cli sdk`](../../../sima-cli/commands/sima-cli-sdk.md)
- [`sima-cli selfupdate`](../../../sima-cli/commands/sima-cli-selfupdate.md)
- [`sima-cli serial`](../../../sima-cli/commands/sima-cli-serial.md)
- [`sima-cli tls-info`](../../../sima-cli/commands/sima-cli-tls-info.md)
- [`sima-cli update`](../../../sima-cli/commands/sima-cli-update.md)
- [`sima-cli appzoo clone`](../../../sima-cli/commands/sima-cli-appzoo-clone.md)
- [`sima-cli appzoo describe`](../../../sima-cli/commands/sima-cli-appzoo-describe.md)
- [`sima-cli appzoo get`](../../../sima-cli/commands/sima-cli-appzoo-get.md)
- [`sima-cli appzoo list`](../../../sima-cli/commands/sima-cli-appzoo-list.md)
- [`sima-cli cloudex connect`](../../../sima-cli/commands/sima-cli-cloudex-connect.md)
- [`sima-cli cloudex devices`](../../../sima-cli/commands/sima-cli-cloudex-devices.md)
- [`sima-cli cloudex disconnect`](../../../sima-cli/commands/sima-cli-cloudex-disconnect.md)
- [`sima-cli cloudex list`](../../../sima-cli/commands/sima-cli-cloudex-list.md)
- [`sima-cli cloudex login`](../../../sima-cli/commands/sima-cli-cloudex-login.md)
- [`sima-cli cloudex logout`](../../../sima-cli/commands/sima-cli-cloudex-logout.md)
- [`sima-cli cloudex power-cycle`](../../../sima-cli/commands/sima-cli-cloudex-power-cycle.md)
- [`sima-cli cloudex release`](../../../sima-cli/commands/sima-cli-cloudex-release.md)
- [`sima-cli cloudex update`](../../../sima-cli/commands/sima-cli-cloudex-update.md)
- [`sima-cli device discover`](../../../sima-cli/commands/sima-cli-device-discover.md)
- [`sima-cli media get`](../../../sima-cli/commands/sima-cli-media-get.md)
- [`sima-cli media list`](../../../sima-cli/commands/sima-cli-media-list.md)
- [`sima-cli mla meminfo`](../../../sima-cli/commands/sima-cli-mla-meminfo.md)
- [`sima-cli models branches`](../../../sima-cli/commands/sima-cli-models-branches.md)
- [`sima-cli models download`](../../../sima-cli/commands/sima-cli-models-download.md)
- [`sima-cli models list`](../../../sima-cli/commands/sima-cli-models-list.md)
- [`sima-cli models versions`](../../../sima-cli/commands/sima-cli-models-versions.md)
- [`sima-cli modelzoo describe`](../../../sima-cli/commands/sima-cli-modelzoo-describe.md)
- [`sima-cli modelzoo get`](../../../sima-cli/commands/sima-cli-modelzoo-get.md)
- [`sima-cli modelzoo list`](../../../sima-cli/commands/sima-cli-modelzoo-list.md)
- [`sima-cli neat artifacts`](../../../sima-cli/commands/sima-cli-neat-artifacts.md)
- [`sima-cli neat download`](../../../sima-cli/commands/sima-cli-neat-download.md)
- [`sima-cli neat install`](../../../sima-cli/commands/sima-cli-neat-install.md)
- [`sima-cli neat sdk`](../../../sima-cli/commands/sima-cli-neat-sdk.md)
- [`sima-cli packages build`](../../../sima-cli/commands/sima-cli-packages-build.md)
- [`sima-cli packages list`](../../../sima-cli/commands/sima-cli-packages-list.md)
- [`sima-cli packages show`](../../../sima-cli/commands/sima-cli-packages-show.md)
- [`sima-cli palette artifacts`](../../../sima-cli/commands/sima-cli-palette-artifacts.md)
- [`sima-cli palette download`](../../../sima-cli/commands/sima-cli-palette-download.md)
- [`sima-cli palette install`](../../../sima-cli/commands/sima-cli-palette-install.md)
- [`sima-cli palette sdk`](../../../sima-cli/commands/sima-cli-palette-sdk.md)
- [`sima-cli peripherals describe`](../../../sima-cli/commands/sima-cli-peripherals-describe.md)
- [`sima-cli peripherals list`](../../../sima-cli/commands/sima-cli-peripherals-list.md)
- [`sima-cli playbooks apply`](../../../sima-cli/commands/sima-cli-playbooks-apply.md)
- [`sima-cli playbooks delete`](../../../sima-cli/commands/sima-cli-playbooks-delete.md)
- [`sima-cli playbooks describe`](../../../sima-cli/commands/sima-cli-playbooks-describe.md)
- [`sima-cli playbooks install`](../../../sima-cli/commands/sima-cli-playbooks-install.md)
- [`sima-cli playbooks list`](../../../sima-cli/commands/sima-cli-playbooks-list.md)
- [`sima-cli playbooks remove`](../../../sima-cli/commands/sima-cli-playbooks-remove.md)
- [`sima-cli playbooks update`](../../../sima-cli/commands/sima-cli-playbooks-update.md)
- [`sima-cli sdk doctor`](../../../sima-cli/commands/sima-cli-sdk-doctor.md)
- [`sima-cli sdk elxr`](../../../sima-cli/commands/sima-cli-sdk-elxr.md)
- [`sima-cli sdk ls`](../../../sima-cli/commands/sima-cli-sdk-ls.md)
- [`sima-cli sdk model`](../../../sima-cli/commands/sima-cli-sdk-model.md)
- [`sima-cli sdk mpk`](../../../sima-cli/commands/sima-cli-sdk-mpk.md)
- [`sima-cli sdk neat`](../../../sima-cli/commands/sima-cli-sdk-neat.md)
- [`sima-cli sdk network`](../../../sima-cli/commands/sima-cli-sdk-network.md)
- [`sima-cli sdk remove`](../../../sima-cli/commands/sima-cli-sdk-remove.md)
- [`sima-cli sdk ros2`](../../../sima-cli/commands/sima-cli-sdk-ros2.md)
- [`sima-cli sdk run`](../../../sima-cli/commands/sima-cli-sdk-run.md)
- [`sima-cli sdk setup`](../../../sima-cli/commands/sima-cli-sdk-setup.md)
- [`sima-cli sdk start`](../../../sima-cli/commands/sima-cli-sdk-start.md)
- [`sima-cli sdk stop`](../../../sima-cli/commands/sima-cli-sdk-stop.md)
- [`sima-cli sdk yocto`](../../../sima-cli/commands/sima-cli-sdk-yocto.md)
- [`sima-cli sdk doctor network`](../../../sima-cli/commands/sima-cli-sdk-doctor-network.md)
- [`sima-cli sdk network repair`](../../../sima-cli/commands/sima-cli-sdk-network-repair.md)
- [`sima-cli sdk network rollback`](../../../sima-cli/commands/sima-cli-sdk-network-rollback.md)

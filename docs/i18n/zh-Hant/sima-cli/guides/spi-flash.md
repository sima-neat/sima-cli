# tRoot SPI 快閃記憶體燒錄

使用 `sima-cli update --spi-flash`，從 Windows、macOS 或 Linux 電腦透過 Total Phase Aardvark I2C/SPI Host Adapter 燒錄 Modalix tRoot SPI 快閃記憶體。

命令參考：[`sima-cli update`](../../../../sima-cli/commands/sima-cli-update.md)

## 準備項目

- 一台 Windows、macOS 或 Linux 電腦。不支援 WSL 及 DevKit 本身。
- 一個 Total Phase Aardvark I2C/SPI Host Adapter，並依照下列說明接線至開發板：
  [將 Aardvark 連接至 Modalix DevKit](https://developer.sima.ai/hardware/deployment/factory-build-and-test#connect-the-aardvark-to-the-modalix-devkit)。
- 下方列出的、依作業系統而定的主機驅動程式先決條件。

## 主機先決條件

sima-cli 會在下載任何內容或操作開發板之前檢查所有先決條件。若有缺少的項目，
會說明要安裝什麼以及從何處取得。

| 主機 | USB 驅動程式 | Aardvark 程式庫 |
| --- | --- | --- |
| Windows x86_64 | 在連接介面卡之前，**由您自行安裝** Total Phase USB 驅動程式。 | sima-cli 會在詢問後安裝。 |
| macOS，Intel | 不需要。 | sima-cli 會在詢問後安裝。 |
| macOS，Apple Silicon | 不需要。 | PyPI 上僅有 Intel 版本：請透過 Rosetta 2 執行 sima-cli（見下文）。 |
| Linux x86_64 | 不需要核心驅動程式。sima-cli 會在詢問後安裝 udev 規則（使用 `sudo`）。 | sima-cli 會在詢問後安裝。 |
| Linux arm64 | 與 Linux x86_64 相同。 | PyPI 上沒有。若 Total Phase 有提供，請使用適用於您主機的 Aardvark Software API。 |

### Windows：Total Phase USB 驅動程式

sima-cli 無法安裝此驅動程式：Total Phase 僅透過其網站發佈，且需要免費的
Total Phase 帳戶才能下載。

1. 從下列位置下載 **USB Drivers - Windows**：
   [totalphase.com/products/usb-drivers-windows](https://www.totalphase.com/products/usb-drivers-windows/)。
2. 請在連接 Aardvark **之前**執行安裝程式。若介面卡已經連接，請在安裝完成後
   拔除並重新連接。
3. 在裝置管理員中，介面卡會顯示在 **Universal Serial Bus controllers**（通用序列匯流排控制器）底下。

請在 Windows 本身的 PowerShell 或命令提示字元中執行 sima-cli，而非在 WSL 中執行：
預設情況下，WSL 內看不到 USB 裝置。

### macOS

macOS 不需要驅動程式，也不需要設定權限：連接 Aardvark 後執行命令即可。

Total Phase 僅針對 Intel Mac 發佈 `aardvark_py`，因此在 Apple Silicon 上，
sima-cli 必須透過 Rosetta 2 以 Intel（x86_64）版 Python 執行。Xcode Command
Line Tools 隨附的 Python（`/usr/bin/python3`）兩種架構皆可執行：

```bash
softwareupdate --install-rosetta --agree-to-license   # once, if Rosetta is not installed
arch -x86_64 /usr/bin/python3 -m venv ~/sima-cli-x86
arch -x86_64 ~/sima-cli-x86/bin/python -m pip install "sima-cli[aardvark]"
arch -x86_64 ~/sima-cli-x86/bin/python -m sima_cli update --spi-flash
```

如上所示，每次執行都要以 `arch -x86_64` 開頭；若省略，同一個 Python 會以原生
架構執行，因而無法載入程式庫。設定正確時，摘要的 Host 行會顯示
`(x86_64 under Rosetta)`。若 Total Phase 提供了為 Apple Silicon 建置的 Aardvark
Software API，請改將其 `python` 資料夾加入 `PYTHONPATH`。

### Linux：udev 規則

Linux 不需要核心驅動程式，但在 udev 規則允許之前，一般使用者無法開啟介面卡。
當 sima-cli 發現無法開啟的 Aardvark 時，會提議以 `sudo` 安裝
`/etc/udev/rules.d/99-totalphase.rules` 並重新載入 udev。若要自行安裝規則：

```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="e0d0", MODE="0666"' | sudo tee /etc/udev/rules.d/99-totalphase.rules
sudo chmod 644 /etc/udev/rules.d/99-totalphase.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

接著拔除並重新連接介面卡。請勿以 root 身分執行 sima-cli。

### Aardvark 程式庫（所有主機）

sima-cli 透過 PyPI 上 Total Phase 的 `aardvark_py` 套件控制介面卡。此套件由
Total Phase 依 Total Phase License 發佈，且僅可搭配 Total Phase 硬體使用，因此
sima-cli 不會內附此套件。首次使用時，sima-cli 會先詢問，再將其安裝至自身的 Python
環境（`-y` 表示接受）。若要事先安裝：

```bash
pip install "sima-cli[aardvark]"
```

## 燒錄快閃記憶體

```bash
sima-cli update --spi-flash                          # stock tRoot from the GA release
sima-cli update --spi-flash -v 3.0.0                 # stock tRoot from a given release
sima-cli -i update --spi-flash -v <internal-build>   # internal builds (SiMa employees)
sima-cli update --spi-flash --troot_file ./troot_blob.be
```

未指定 `--troot_file` 時，sima-cli 會以與 `bootimg --netboot` 相同的方式解析版本，
僅將該版本的最小網路開機封存檔（不含 eMMC 映像）下載至受管理的網路開機快取，並從中
取出 `troot_blob.be`。搭配 `-i` 時，`-f` 允許在無法使用 Artifactory 時改用每日鏡像站。
摘要會顯示版本、封存檔及 blob 的 SHA-256，讓工廠記錄可追溯至特定版本。

`--troot_file` 會燒錄您自己的檔案，例如經過安全開機簽署的 blob 或 OTP 燒錄韌體。
sima-cli 不會檢查安全開機簽章：以錯誤金鑰簽署的 blob 可能導致開發板無法開機。

| 選項 | 行為 |
| --- | --- |
| `--port N` | Aardvark 連接埠。預設值：唯一連接的介面卡。若有多個，sima-cli 會列出並要求指定 `--port`。 |
| `--no-verify` | 略過讀回驗證。驗證預設為開啟。 |
| `--retry N` | 從晶片抹除重新開始之前的 SPI 傳輸重試次數（預設為 10）。完整嘗試三次後，sima-cli 會停止。 |
| `-y` | 略過確認提示並接受先決條件的安裝，適用於工廠腳本。 |
| `--verbose` | 顯示非預期錯誤的追蹤資訊。 |

`--spi-flash` 不可與 `--ip`、`--troot_only`、`--swap`、`--reset-overlay`、
`--inspect`、`--dryrun` 或 `--reboot` 一起使用。

## 執行過程

1. **進入復原模式**：sima-cli 將核心保持在重設狀態（Aardvark SCL），將
   `FORCE_RECOVERY` 拉低（Aardvark SDA）以將 SPI 多工器切換至快閃記憶體，並讀取
   快閃記憶體的 JEDEC ID。若快閃記憶體沒有回應，會在抹除任何內容之前於此停止。
2. **抹除快閃記憶體**：整片晶片抹除。
3. **寫入**：從位址 0 開始以 256 位元組頁面燒錄。
4. **驗證**：讀回快閃記憶體並與映像比對。

無論成功、發生錯誤或按下 Ctrl-C，sima-cli 都會將多工器切回 SoC、解除核心重設，
並關閉介面卡。若燒錄在抹除後中斷，快閃記憶體內容將不完整：請在關閉開發板電源之前
再次執行命令。

## 疑難排解

| 訊息 | 處理方式 |
| --- | --- |
| The Total Phase USB driver is not installed | 安裝上述 Windows 驅動程式，然後拔除並重新連接介面卡。 |
| This user does not have permission to open the Aardvark adapter | 安裝上述 udev 規則，然後拔除並重新連接介面卡。 |
| No Aardvark adapter was found | 檢查 USB 纜線，並確認介面卡的 LED 已亮起。 |
| The Total Phase Aardvark library is not available for Apple Silicon Python | 依照 macOS 一節的說明，透過 Rosetta 2 執行 sima-cli。 |
| The Aardvark on port N is already in use | 關閉 Total Phase Flash Center、Control Center 或另一個 sima-cli。 |
| The Aardvark firmware is too old | 使用 Aardvark 韌體下載中 Total Phase 的 `aaflash` 公用程式更新韌體。 |
| No response from the SPI flash | 檢查開發板電源及接線。在 SoM Rev 1 上，MISO 與 MOSI 的腳位與 SoM Rev 2 相反。 |
| Verify failed at offset 0x... | 再次執行命令。在驗證通過之前，請勿關閉開發板電源或使用開發板。 |

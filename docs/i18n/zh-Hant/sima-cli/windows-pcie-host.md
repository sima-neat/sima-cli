# 在 Windows 安裝 Neat PCIe Host

在 Windows 上安裝、升級或解除安裝 Neat PCIe 主機套件。

關於必要條件、檢查與疑難排解，請參閱[安裝 PCIe 主機](/getting-started/neat-library/pcie-host)。

## 安裝、修復或升級

請先關閉執行中的 PCIe 應用程式，再於 PowerShell 執行此命令：

```powershell
sima-cli neat install core/pciehost/windows/amd64@v<Neat version>
```

請將 `<Neat version>` 替換為包含 Windows 主機套件的 Neat 發行版本。
請核准 Windows 管理員提示。若要求輸入卡片密碼，請輸入密碼。

若要修復安裝，請再次執行此命令。若要升級，請指定較新的版本。
若要改回較舊的版本，請先解除安裝。

視需要加上選項：

- `--native-only`: 只安裝 C++ 支援，不含 Python。
- `--python-executable <path>`: 使用您自己的 `python.exe`，而非 `%USERPROFILE%\pyneatpcie` 中的 Python。

若看到代碼 `3010`，請重新啟動 Windows，再執行相同的命令。
代碼 `1625` 表示 Windows 原則封鎖了套件。請向 Windows 管理員尋求協助。

## 解除安裝

1. 移除套件。請將 `INSTALLED_VERSION` 替換為 `packages list` 顯示的版本。
   若要求重新啟動，請重新啟動 Windows。

   ```powershell
   sima-cli packages list
   sima-cli packages remove gh:sima-neat/core/pciehost/windows/amd64 --version INSTALLED_VERSION --yes
   ```

2. 移除 Python 套件與程式設計代理技能。步驟 1 會顯示適合您設定的確切命令。
   預設安裝的命令如下：

   ```powershell
   & "$env:USERPROFILE\pyneatpcie\Scripts\python.exe" -m pip uninstall -y pyneatpcie
   sima-cli playbooks remove neat-pcie-application-builder --yes
   ```

若有多個 Windows 帳戶安裝了套件，請在每個帳戶中解除安裝。
套件會在最後一個帳戶解除安裝時移除。

若 `packages list` 不再顯示此套件，請開啟**設定 > 應用程式 > 已安裝的應用程式**。
先解除安裝 `sima-pcie-host`，再解除安裝 `simaai-scheduler-pcie-host`。

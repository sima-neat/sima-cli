# sima-cli コマンドリファレンス

sima-cli コマンドラインインターフェースの Markdown 形式の参照ドキュメントを生成しました。

## インストール

ほとんどのユーザーは、お使いのオペレーティングシステムに対応する公開インストーラーのURLから、最新の公式リリース版をインストールしてください。

### Linux、macOS、およびDevKit

ターミナルからインストーラーを実行してください。

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash
```

インストール後、新しいターミナルを開くか、シェルのプロファイルを再読み込みし、インストールが正しく行われたことを確認してください。

```bash
sima-cli --version
```

### Windows PowerShell

PowerShellから、Windowsのインストーラーをダウンロードして実行してください。

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/windows.bat -OutFile windows.bat
.\windows.bat
```

インストール後、新しいコマンドプロンプトまたはPowerShellウィンドウを開き、インストールが正常に完了したことを確認してください。

```powershell
sima-cli --version
```

新しいウィンドウで別の `sima-cli` が実行される場合、インストーラーはそのコピーを示す警告と、それまでの間に新しいコピーを実行するためのフルパスを表示します。Windows はユーザー PATH より先にシステム PATH を検索します。別のコピーをアンインストールするか、そのフォルダーを該当する PATH から削除してください。それが別のアカウントの `.sima-cli-env\Scripts` の場合は、そのアカウントで管理者ウィンドウから `windows.bat` を実行してください。その項目がそのアカウントのユーザー PATH に移動します。`where.exe sima-cli` は、Windows が検索する順序ですべてのコピーを表示します。

`sima-cli` を更新する場合や、PyPI リリースとブランチビルドを切り替える場合は、インストーラーを再実行してください。ブランチビルドについては次のセクションを参照してください。Windows では、`sima-cli selfupdate` と更新の案内はその場で更新せず、`pip` コマンドを表示します。新しいウィンドウで実行されるバージョンを確認するには、新しいウィンドウを開いて `sima-cli --version` を実行してください。

`sima-cli` を削除するには、まず `sima-cli` が Windows Installer でインストールしたパッケージ（Windows PCIe ホストパッケージなど）を `sima-cli packages remove` で削除してください。その後、次を実行します。

```powershell
.\windows.bat uninstall
```

これにより `%USERPROFILE%\.sima-cli-env` とその PATH 項目が削除されます。そのようなパッケージがまだ記録されている場合は停止し、それぞれを削除するコマンドを表示します。`.\windows.bat uninstall --force` を使うと、それでも `sima-cli` を削除します。サインイン情報、パッケージの記録、設定は `%USERPROFILE%\.sima-cli` に残ります。これらも削除する場合はそのフォルダーを削除してください。Python は削除されません。

### 詳細設定：ブランチまたはリリースを選択してください。

最新の公式 PyPI リリースをインストールする代わりに、特定のテスト済みのブランチビルドまたはリリースを選択する必要がある場合にのみ、`install.py` を使用してください。

Linux、macOS、または DevKit の場合：

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/install.py -o sima-cli-install.py
python3 sima-cli-install.py
```

特定のブランチまたはリリースをインストールします。

```bash
python3 sima-cli-install.py feature/my-branch latest
python3 sima-cli-install.py v2.1.6 latest
```

Windows の PowerShell で：

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/install.py -OutFile sima-cli-install.py
python .\sima-cli-install.py
```

特定のブランチまたはリリースをインストールするには：

```powershell
python .\sima-cli-install.py feature/my-branch latest
python .\sima-cli-install.py v2.1.6 latest
```

`v2.1.6`などのリリースタグは、公開されているPyPIからインストールされます。ブランチ名は、`artifacts.neat.sima.ai/sima-cli`からテスト済みのアーティファクトをインストールします。

公開されているPyPIのリリースも、直接インストールできます。

```bash
pip install sima-cli
```

## ガイド

| ガイド | 説明 |
| --- | --- |
| [ブートイメージとネットワークブートの操作](guides/boot-image-and-netboot.md) | `sima-cli bootimg` でローカルまたはダウンロードしたイメージを準備し、リモートネットワークブートを安全に設定し、アドレス変更から復旧し、書き込み用の eMMC を準備します。 |
| [SDK のセットアップと拡張機能の管理](guides/sdk-setup.md) | `sima-cli sdk setup` の実行時に、任意の SDK サービス、ブラウザー版 VS Code の拡張機能、Model Compiler のインストール元を選択します。 |
| [システム更新の操作](guides/system-updates.md) | `sima-cli update` で日次ビルド、署名済み eLxr 3.0 SWU バンドル、A/B 検査、ストレージへのステージング、永続オーバーレイの処理を利用します。 |
| [Neat SDK ネットワーク設定](sdk-networking/index.md) | Neat SDK、別名Neat開発環境は、Dockerコンテナ内で実行されます。`sima-cli sdk setup`は、コンテナを作成し、ホストのワークスペースのマウントを準備し、有効になっている場合はInsightを起動し、ホストのブラウザとDevKitが開発中に使用するコンテナのポートを公開します。 |
| [SDKネットワークの変更をロールバックする](sdk-networking/rollback.md) | SDK のセットアップまたはネットワークの修復によって行われた Linux ホストのネットワーク変更を検査または元に戻したい場合は、ロールバックを使用してください。 |
| [SDK ネットワークの問題解決](sdk-networking/troubleshooting.md) | SDKコンテナ、Insight UI、DevKit SSH、RTSP、WebRTCビデオ、またはワークスペースの同期が期待どおりに動作しない場合は、ネットワーク診断ツールを使用してください。 |
| [Windows に Neat PCIe Host をインストールする](windows-pcie-host.md) | 1 つの `sima-cli` コマンドで Windows PCIe ホストのリリースをインストールします。リリースマニフェストは対応する Scheduler と Core の MSI パッケージ、順序、バージョン、チェックサムを指定します。`sima-cli` は一式をダウンロードして検証した後、各ネイティブパッケージを Windows Installer に渡します。 |

## 最上位レベルのコマンド

| コマンド | 説明 |
| --- | --- |
| [`sima-cli appzoo`](../../../sima-cli/commands/sima-cli-appzoo.md) | App Zooからサンプルアプリにアクセスしてください。 |
| [`sima-cli bootimg`](../../../sima-cli/commands/sima-cli-bootimg.md) | SiMa DevKit の起動可能なイメージを準備してください。 |
| [`sima-cli cloudex`](../../../sima-cli/commands/sima-cli-cloudex.md) | 割り当てられた DevKit に暗号化されたトンネルで接続します。 |
| [`sima-cli device`](../../../sima-cli/commands/sima-cli-device.md) | ローカルネットワーク上で、近くにあるSiMa.aiデバイスを検出します。 |
| [`sima-cli download`](../../../sima-cli/commands/sima-cli-download.md) | 指定されたURLから、ファイルまたはフォルダ全体をダウンロードします。 |
| [`sima-cli install`](../../../sima-cli/commands/sima-cli-install.md) | SiMaパッケージをインストールしてください。 |
| [`sima-cli login`](../../../sima-cli/commands/sima-cli-login.md) | SiMa開発者ポータルで認証を行ってください。 |
| [`sima-cli logout`](../../../sima-cli/commands/sima-cli-logout.md) | キャッシュされた認証情報と設定ファイルを削除することでログアウトできます。 |
| [`sima-cli mla`](../../../sima-cli/commands/sima-cli-mla.md) | 機械学習アクセラレータ用ユーティリティ。 |
| [`sima-cli models`](../../../sima-cli/commands/sima-cli-models.md) | デフォルトで本番環境の Model Registry アーティファクトを参照・ダウンロードします。 |
| [`sima-cli modelzoo`](../../../sima-cli/commands/sima-cli-modelzoo.md) | Model Zooからモデルにアクセスしてください。 |
| [`sima-cli neat`](../../../sima-cli/commands/sima-cli-neat.md) | Neatのビルドアーティファクトを検索、ダウンロード、インストールしてください。 |
| [`sima-cli network`](../../../sima-cli/commands/sima-cli-network.md) | DevKit のネットワーク IP アドレスを設定します。 |
| [`sima-cli nvme`](../../../sima-cli/commands/sima-cli-nvme.md) | NVMe ストレージを搭載した Modalix SoM および DVT DevKit で NVMe 操作を実行します。 |
| [`sima-cli packages`](../../../sima-cli/commands/sima-cli-packages.md) | sima-cli パッケージレジストリを管理します（リスト表示、詳細確認、クリーンアップなど）。 |
| [`sima-cli palette`](../../../sima-cli/commands/sima-cli-palette.md) | Neatのビルドアーティファクトを検索、ダウンロード、インストールしてください。 |
| [`sima-cli peripherals`](../../../sima-cli/commands/sima-cli-peripherals.md) | この DevKit に接続されているカメラとマイクを表示します。 |
| [`sima-cli playbooks`](../../../sima-cli/commands/sima-cli-playbooks.md) | プレイブックをインストールおよび管理します（Codex/Claude）。 |
| [`sima-cli sdcard`](../../../sima-cli/commands/sima-cli-sdcard.md) | MLSoc DevKitまたはModalixの早期アクセスユニット用のデータストレージデバイスとして、SDカードを準備してください。 |
| [`sima-cli sdk`](../../../sima-cli/commands/sima-cli-sdk.md) | SiMa SDK のコンテナ環境を管理および起動します。 |
| [`sima-cli selfupdate`](../../../sima-cli/commands/sima-cli-selfupdate.md) | sima-cli を手動で、PyPI または直接的な wheel URL から更新してください。 |
| [`sima-cli serial`](../../../sima-cli/commands/sima-cli-serial.md) | DevKit の UART シリアルコンソールに接続します。 |
| [`sima-cli update`](../../../sima-cli/commands/sima-cli-update.md) | SiMa DevKit、リモートデバイス、または Linux PCIe ホストを更新します。 |

## コマンド一覧（完全版）

- [`sima-cli`](../../../sima-cli/commands/sima-cli.md)
- [`sima-cli appzoo`](../../../sima-cli/commands/sima-cli-appzoo.md)
- [`sima-cli bootimg`](../../../sima-cli/commands/sima-cli-bootimg.md)
- [`sima-cli cloudex`](../../../sima-cli/commands/sima-cli-cloudex.md)
- [`sima-cli device`](../../../sima-cli/commands/sima-cli-device.md)
- [`sima-cli download`](../../../sima-cli/commands/sima-cli-download.md)
- [`sima-cli install`](../../../sima-cli/commands/sima-cli-install.md)
- [`sima-cli login`](../../../sima-cli/commands/sima-cli-login.md)
- [`sima-cli logout`](../../../sima-cli/commands/sima-cli-logout.md)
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
- [`sima-cli update`](../../../sima-cli/commands/sima-cli-update.md)
- [`sima-cli appzoo clone`](../../../sima-cli/commands/sima-cli-appzoo-clone.md)
- [`sima-cli appzoo describe`](../../../sima-cli/commands/sima-cli-appzoo-describe.md)
- [`sima-cli appzoo get`](../../../sima-cli/commands/sima-cli-appzoo-get.md)
- [`sima-cli appzoo list`](../../../sima-cli/commands/sima-cli-appzoo-list.md)
- [`sima-cli cloudex connect`](../../../sima-cli/commands/sima-cli-cloudex-connect.md)
- [`sima-cli cloudex disconnect`](../../../sima-cli/commands/sima-cli-cloudex-disconnect.md)
- [`sima-cli cloudex list`](../../../sima-cli/commands/sima-cli-cloudex-list.md)
- [`sima-cli cloudex login`](../../../sima-cli/commands/sima-cli-cloudex-login.md)
- [`sima-cli cloudex logout`](../../../sima-cli/commands/sima-cli-cloudex-logout.md)
- [`sima-cli cloudex power-cycle`](../../../sima-cli/commands/sima-cli-cloudex-power-cycle.md)
- [`sima-cli cloudex update`](../../../sima-cli/commands/sima-cli-cloudex-update.md)
- [`sima-cli device discover`](../../../sima-cli/commands/sima-cli-device-discover.md)
- [`sima-cli mla meminfo`](../../../sima-cli/commands/sima-cli-mla-meminfo.md)
- [`sima-cli models branches`](../../../sima-cli/commands/sima-cli-models-branches.md)
- [`sima-cli models download`](../../../sima-cli/commands/sima-cli-models-download.md)
- [`sima-cli models list`](../../../sima-cli/commands/sima-cli-models-list.md)
- [`sima-cli modelzoo describe`](../../../sima-cli/commands/sima-cli-modelzoo-describe.md)
- [`sima-cli modelzoo get`](../../../sima-cli/commands/sima-cli-modelzoo-get.md)
- [`sima-cli modelzoo list`](../../../sima-cli/commands/sima-cli-modelzoo-list.md)
- [`sima-cli neat artifacts`](../../../sima-cli/commands/sima-cli-neat-artifacts.md)
- [`sima-cli neat download`](../../../sima-cli/commands/sima-cli-neat-download.md)
- [`sima-cli neat install`](../../../sima-cli/commands/sima-cli-neat-install.md)
- [`sima-cli neat sdk`](../../../sima-cli/commands/sima-cli-neat-sdk.md)
- [`sima-cli packages build`](../../../sima-cli/commands/sima-cli-packages-build.md)
- [`sima-cli packages list`](../../../sima-cli/commands/sima-cli-packages-list.md)
- [`sima-cli packages remove`](../../../sima-cli/commands/sima-cli-packages-remove.md)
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

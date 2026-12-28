# tRoot SPI フラッシュの書き込み

`sima-cli update --spi-flash` で、Windows、macOS、または Linux の PC から Total Phase Aardvark I2C/SPI Host Adapter を介して Modalix の tRoot SPI フラッシュに書き込みます。

コマンドリファレンス: [`sima-cli update`](../../../../sima-cli/commands/sima-cli-update.md)

## 必要なもの

- Windows、macOS、または Linux の PC。WSL と DevKit 自体はサポートされていません。
- 次のページのとおりにボードに接続した Total Phase Aardvark I2C/SPI Host Adapter:
  [Aardvark を Modalix DevKit に接続する](https://developer.sima.ai/hardware/deployment/factory-build-and-test#connect-the-aardvark-to-the-modalix-devkit)。
- 下記の、使用する OS に応じたホストドライバーの前提条件。

## ホストの前提条件

sima-cli は、何かをダウンロードしたりボードに触れたりする前に、すべての前提条件を
確認します。不足しているものがあれば、何をどこからインストールするかを表示します。

| ホスト | USB ドライバー | Aardvark ライブラリ |
| --- | --- | --- |
| Windows x86_64 | アダプターを接続する前に、Total Phase USB ドライバーを**ご自身でインストール**します。 | 確認後に sima-cli がインストールします。 |
| macOS、Intel | 不要。 | 確認後に sima-cli がインストールします。 |
| macOS、Apple Silicon | 不要。 | PyPI には Intel 版のみ: Rosetta 2 上で sima-cli を実行します (後述)。 |
| Linux x86_64 | カーネルドライバーは不要。確認後に sima-cli が udev ルールをインストールします (`sudo` を使用)。 | 確認後に sima-cli がインストールします。 |
| Linux arm64 | Linux x86_64 と同じ。 | PyPI にはありません。Total Phase が提供している場合は、ホスト用の Aardvark Software API を使用します。 |

### Windows: Total Phase USB ドライバー

sima-cli はこのドライバーをインストールできません。Total Phase は自社の Web サイトでのみ
ドライバーを配布しており、ダウンロードには無料の Total Phase アカウントが必要です。

1. 次の場所から **USB Drivers - Windows** をダウンロードします。
   [totalphase.com/products/usb-drivers-windows](https://www.totalphase.com/products/usb-drivers-windows/)
2. Aardvark を接続する**前に**インストーラーを実行します。アダプターがすでに
   接続されていた場合は、インストール完了後にいったん抜いて接続し直します。
3. デバイス マネージャーの **Universal Serial Bus controllers** (ユニバーサル シリアル バス コントローラー) の下にアダプターが表示されます。

sima-cli は WSL ではなく、Windows 上の PowerShell またはコマンド プロンプトから実行してください。
既定では、WSL 内から USB デバイスは見えません。

### macOS

macOS ではドライバーも権限の設定も不要です。Aardvark を接続してコマンドを
実行するだけです。

Total Phase は Intel Mac 向けの `aardvark_py` しか公開していないため、Apple Silicon
では Rosetta 2 を介した Intel (x86_64) 版 Python で sima-cli を実行する必要があります。
Xcode Command Line Tools に含まれる Python (`/usr/bin/python3`) は、どちらの
アーキテクチャでも実行できます。

```bash
softwareupdate --install-rosetta --agree-to-license   # once, if Rosetta is not installed
arch -x86_64 /usr/bin/python3 -m venv ~/sima-cli-x86
arch -x86_64 ~/sima-cli-x86/bin/python -m pip install "sima-cli[aardvark]"
arch -x86_64 ~/sima-cli-x86/bin/python -m sima_cli update --spi-flash
```

上記のとおり、毎回 `arch -x86_64` を付けて実行してください。付けないと同じ Python が
ネイティブで動作し、ライブラリを読み込めません。正しく設定されていれば、概要の
Host 行に `(x86_64 under Rosetta)` と表示されます。Total Phase から Apple Silicon
向けにビルドされた Aardvark Software API を受け取っている場合は、代わりにその `python`
フォルダーを `PYTHONPATH` に追加してください。

### Linux: udev ルール

Linux ではカーネルドライバーは不要ですが、udev ルールで許可するまで一般ユーザーは
アダプターを開けません。開けない Aardvark を検出すると、sima-cli は
`/etc/udev/rules.d/99-totalphase.rules` を `sudo` でインストールして udev を再読み込み
することを提案します。ルールを自分でインストールするには、次を実行します。

```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="e0d0", MODE="0666"' | sudo tee /etc/udev/rules.d/99-totalphase.rules
sudo chmod 644 /etc/udev/rules.d/99-totalphase.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

その後、アダプターを抜いて接続し直します。sima-cli を root で実行しないでください。

### Aardvark ライブラリ (すべてのホスト)

sima-cli は、PyPI にある Total Phase の `aardvark_py` パッケージを介してアダプターを
制御します。このパッケージは Total Phase が Total Phase License の下で公開しており、
Total Phase のハードウェアでのみ使用できるため、sima-cli には同梱されていません。
初回使用時、sima-cli は自身の Python 環境にインストールする前に確認を求めます (`-y`
で承諾)。事前にインストールするには、次を実行します。

```bash
pip install "sima-cli[aardvark]"
```

## フラッシュへの書き込み

```bash
sima-cli update --spi-flash                          # stock tRoot from the GA release
sima-cli update --spi-flash -v 3.0.0                 # stock tRoot from a given release
sima-cli -i update --spi-flash -v <internal-build>   # internal builds (SiMa employees)
sima-cli update --spi-flash --troot_file ./troot_blob.be
```

`--troot_file` を指定しない場合、sima-cli は `bootimg --netboot` と同じ方法でリリースを
解決し、そのリリースの最小ネットワークブートアーカイブ (eMMC イメージは除く) だけを
管理対象のネットワークブートキャッシュにダウンロードして、その中の `troot_blob.be` を
使用します。`-i` と併用した場合、`-f` を指定すると Artifactory が利用できないときに日次
ミラーを使用できます。概要にはリリース、アーカイブ、blob の SHA-256 が表示されるため、
工場のログからリリースを追跡できます。

`--troot_file` は、セキュアブート署名済みの blob や OTP 書き込み用ファームウェアなど、
独自のファイルを書き込みます。sima-cli はセキュアブートの署名を確認しません。誤った
鍵で署名された blob を書き込むと、ボードが起動しなくなる可能性があります。

| オプション | 動作 |
| --- | --- |
| `--port N` | Aardvark のポート。既定値: 接続されている唯一のアダプター。複数ある場合は sima-cli が一覧を表示し、`--port` の指定を求めます。 |
| `--no-verify` | 読み戻しによる検証をスキップします。検証は既定で有効です。 |
| `--retry N` | チップ消去からやり直すまでの SPI 転送の再試行回数 (既定値 10)。全体の試行が 3 回に達すると sima-cli は停止します。 |
| `-y` | 工場でのスクリプト実行向けに、確認プロンプトをスキップし、前提条件のインストールを承諾します。 |
| `--verbose` | 予期しないエラーのトレースバックを表示します。 |

`--spi-flash` は `--ip`、`--troot_only`、`--swap`、`--reset-overlay`、
`--inspect`、`--dryrun`、`--reboot` と併用できません。

## 処理の流れ

1. **リカバリーモードへの移行**: sima-cli はコアをリセット状態に保持し (Aardvark SCL)、
   `FORCE_RECOVERY` を Low に駆動して (Aardvark SDA) SPI マルチプレクサーをフラッシュ側に
   切り替え、フラッシュの JEDEC ID を読み取ります。フラッシュが応答しない場合は、何も
   消去する前にここで停止します。
2. **フラッシュの消去**: チップ全体を消去します。
3. **書き込み**: アドレス 0 から 256 バイトのページ単位で書き込みます。
4. **検証**: フラッシュを読み戻してイメージと比較します。

成功時、エラー時、Ctrl-C の押下時のいずれでも、sima-cli はマルチプレクサーを SoC 側に
戻し、コアのリセットを解除して、アダプターを閉じます。消去後に書き込みが中断された場合、
フラッシュは不完全な状態です。ボードの電源を切る前に、コマンドを再実行してください。

## トラブルシューティング

| メッセージ | 対処 |
| --- | --- |
| The Total Phase USB driver is not installed | 上記の Windows ドライバーをインストールし、アダプターを抜いて接続し直します。 |
| This user does not have permission to open the Aardvark adapter | 上記の udev ルールをインストールし、アダプターを抜いて接続し直します。 |
| No Aardvark adapter was found | USB ケーブルと、アダプターの LED が点灯していることを確認します。 |
| The Total Phase Aardvark library is not available for Apple Silicon Python | macOS のセクションの説明に従い、Rosetta 2 上で sima-cli を実行します。 |
| The Aardvark on port N is already in use | Total Phase Flash Center、Control Center、または別の sima-cli を終了します。 |
| The Aardvark firmware is too old | Aardvark ファームウェアのダウンロードに含まれる Total Phase の `aaflash` ユーティリティで更新します。 |
| No response from the SPI flash | ボードの電源と配線を確認します。SoM Rev 1 では、MISO と MOSI のピンが SoM Rev 2 と逆です。 |
| Verify failed at offset 0x... | コマンドを再実行します。検証に合格するまで、ボードの電源を切ったりボードを使用したりしないでください。 |

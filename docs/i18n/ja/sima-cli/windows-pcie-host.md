# Windows に Neat PCIe Host をインストールする

Windows で Neat PCIe ホストパッケージをインストール、アップグレード、またはアンインストールします。

前提条件、確認方法、トラブルシューティングについては、[PCIe ホストのインストール](/getting-started/neat-library/pcie-host) を参照してください。

## インストール、修復、アップグレード

実行中の PCIe アプリケーションを終了してから、PowerShell で次のコマンドを実行します。

```powershell
sima-cli neat install core/pciehost/windows/amd64@v<Neat version>
```

`<Neat version>` は、Windows ホストパッケージを含む Neat リリースに置き換えてください。
Windows の管理者承認プロンプトを承認します。カードのパスワードを求められたら入力してください。

インストールを修復するには、コマンドを再実行します。アップグレードするには、新しいバージョンを指定します。
古いバージョンに戻すには、先にアンインストールしてください。

必要に応じて、次のオプションを追加します。

- `--native-only`: Python なしで、C++ 用のみをインストールします。
- `--python-executable <path>`: `%USERPROFILE%\pyneatpcie` の Python の代わりに、自分の `python.exe` を使用します。

コード `3010` が表示された場合は、Windows を再起動して同じコマンドを再実行してください。
コード `1625` は、Windows のポリシーがパッケージをブロックしたことを示します。Windows 管理者に相談してください。

## アンインストール

1. パッケージを削除します。`INSTALLED_VERSION` は `packages list` に表示されるバージョンに置き換えてください。
   再起動を求められたら、Windows を再起動してください。

   ```powershell
   sima-cli packages list
   sima-cli packages remove gh:sima-neat/core/pciehost/windows/amd64 --version INSTALLED_VERSION --yes
   ```

2. Python パッケージとコーディングエージェント用スキルを削除します。
   手順 1 で、お使いの環境に合った正確なコマンドが表示されます。デフォルトのインストールでは次のとおりです。

   ```powershell
   & "$env:USERPROFILE\pyneatpcie\Scripts\python.exe" -m pip uninstall -y pyneatpcie
   sima-cli playbooks remove neat-pcie-application-builder --yes
   ```

複数の Windows アカウントでパッケージをインストールした場合は、各アカウントでアンインストールしてください。
パッケージは最後のアカウントで削除されます。

`packages list` にパッケージが表示されなくなった場合は、**設定 > アプリ > インストールされているアプリ**を開きます。
`sima-pcie-host`、続いて `simaai-scheduler-pcie-host` をアンインストールしてください。

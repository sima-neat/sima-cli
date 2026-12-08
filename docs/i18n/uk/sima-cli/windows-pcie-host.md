# Установлення Neat PCIe Host у Windows

Установлюйте, оновлюйте або видаляйте пакети хоста Neat PCIe у Windows.

Передумови, перевірку й усунення несправностей описано на сторінці
[Встановлення хоста PCIe](/getting-started/neat-library/pcie-host).

## Установлення, відновлення або оновлення

Закрийте запущені застосунки PCIe, а потім виконайте цю команду в PowerShell:

```powershell
sima-cli neat install core/pciehost/windows/amd64@v<Neat version>
```

Замініть `<Neat version>` на випуск Neat, який містить пакети хоста Windows.
Схваліть запит адміністратора Windows. Якщо з'явиться запит, введіть пароль карти.

Щоб відновити інсталяцію, виконайте команду ще раз. Щоб оновити, укажіть новішу
версію. Щоб повернутися до старішої версії, спочатку видаліть установлену.

За потреби додайте параметр:

- `--native-only`: Установити лише підтримку C++, без Python.
- `--python-executable <path>`: Використати власний `python.exe` замість того, що в
  `%USERPROFILE%\pyneatpcie`.

Якщо ви бачите код `3010`, перезапустіть Windows і знову виконайте ту саму команду.
Код `1625` означає, що політика Windows заблокувала пакет. Зверніться по допомогу до
адміністратора Windows.

## Видалення

1. Видаліть пакети. Замініть `INSTALLED_VERSION` на версію, яку показує
   `packages list`. Якщо з'явиться запит, перезапустіть Windows.

   ```powershell
   sima-cli packages list
   sima-cli packages remove gh:sima-neat/core/pciehost/windows/amd64 --version INSTALLED_VERSION --yes
   ```

2. Видаліть пакет Python і навичку для агента програмування. Крок 1 виводить точні
   команди для вашої конфігурації. Для стандартної інсталяції це:

   ```powershell
   & "$env:USERPROFILE\pyneatpcie\Scripts\python.exe" -m pip uninstall -y pyneatpcie
   sima-cli playbooks remove neat-pcie-application-builder --yes
   ```

Якщо пакети встановлювали кілька облікових записів Windows, виконайте видалення в
кожному з них. Пакети буде видалено під час видалення в останньому з них.

Якщо `packages list` більше не показує пакет, відкрийте
**Параметри > Програми > Інстальовані програми**. Видаліть `sima-pcie-host`, а потім
`simaai-scheduler-pcie-host`.

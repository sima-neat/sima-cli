# sima-cli Довідник з команд

Згенеровано довідкову документацію у форматі Markdown для інтерфейсу командного рядка sima-cli.

## Встановлення

Для більшості користувачів рекомендується встановити останню офіційну версію, завантаживши її за посиланням на публічний інсталятор, призначений для вашої операційної системи.

### Linux, macOS та DevKit.

Запустіть програму встановлення з командного рядка:

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash
```

Після встановлення відкрийте нову консоль або перезавантажте профіль вашої оболонки, а потім перевірте, чи правильно встановлено програму:

```bash
sima-cli --version
```

### Windows PowerShell

Завантажте та запустіть інсталятор Windows з PowerShell:

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/windows.bat -OutFile windows.bat
.\windows.bat
```

Після встановлення відкрийте нове вікно командного рядка або PowerShell, а потім перевірте, чи правильно встановлено програму:

```powershell
sima-cli --version
```

Якщо нове вікно запускатиме інший `sima-cli`, інсталятор виводить попередження з назвою цієї копії та повний шлях, щоб тим часом запускати нову. Windows шукає в системному PATH раніше, ніж у PATH користувача. Видаліть іншу копію або приберіть її папку з відповідного PATH. Якщо це `.sima-cli-env\Scripts` іншого облікового запису, запустіть `windows.bat` у тому обліковому записі з вікна адміністратора: запис буде перенесено до PATH користувача того облікового запису. `where.exe sima-cli` показує всі копії в порядку, у якому їх шукає Windows.

Щоб оновити `sima-cli` або перейти між випуском із PyPI і збіркою гілки, запустіть інсталятор ще раз; про збірки гілок див. наступний розділ. У Windows `sima-cli selfupdate` і запрошення до оновлення виводять команду `pip` замість оновлення на місці. Щоб побачити, яку версію запускає нове вікно, відкрийте його та виконайте `sima-cli --version`.

Щоб видалити `sima-cli`, спочатку видаліть пакети, які `sima-cli` встановив через Windows Installer, наприклад пакети хоста Windows PCIe, командою `sima-cli packages remove`. Потім виконайте:

```powershell
.\windows.bat uninstall
```

Ця команда видаляє `%USERPROFILE%\.sima-cli-env` і його записи в PATH. Поки такі пакети ще записані, вона зупиняється й показує команду, що видаляє кожен із них; `.\windows.bat uninstall --force` усе одно видаляє `sima-cli`. Дані входу, записи пакетів і налаштування залишаються в `%USERPROFILE%\.sima-cli`; щоб видалити й їх, видаліть цю папку. Python не видаляється.

### Розширені налаштування: оберіть гілку або версію.

Використовуйте `install.py` лише тоді, коли вам потрібно вибрати певну протестовану гілку або версію, а не встановлювати останню офіційну версію з PyPI.

Для Linux, macOS або DevKit:

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/install.py -o sima-cli-install.py
python3 sima-cli-install.py
```

Встановіть певну гілку або версію:

```bash
python3 sima-cli-install.py feature/my-branch latest
python3 sima-cli-install.py v2.1.6 latest
```

У Windows за допомогою PowerShell:

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/install.py -OutFile sima-cli-install.py
python .\sima-cli-install.py
```

Щоб встановити певну гілку або версію:

```powershell
python .\sima-cli-install.py feature/my-branch latest
python .\sima-cli-install.py v2.1.6 latest
```

Релізи, позначені тегами, наприклад, `v2.1.6`, встановлюються з загальнодоступного репозиторію PyPI. Встановлення з гілок передбачає використання протестованих артефактів з `artifacts.neat.sima.ai/sima-cli`.

Публічні релізи з PyPI також можна встановлювати безпосередньо:

```bash
pip install sima-cli
```

## Посібники

| Посібник | Опис. |
| --- | --- |
| [Операції з образами завантаження та мережевим завантаженням](guides/boot-image-and-netboot.md) | За допомогою `sima-cli bootimg` підготуйте локальні або завантажені образи, безпечно налаштуйте віддалене мережеве завантаження, відновіть доступ після зміни адреси та підготуйте eMMC до запису. |
| [Налаштування SDK та керування розширеннями](guides/sdk-setup.md) | Під час запуску `sima-cli sdk setup` виберіть додаткові служби SDK, розширення браузерного VS Code та джерело встановлення Model Compiler. |
| [Операції оновлення системи](guides/system-updates.md) | Використовуйте `sima-cli update` для щоденних збірок, підписаних пакетів SWU eLxr 3.0, перевірки A/B, підготовки сховища та обробки постійного накладеного шару. |
| [Neat SDK Налаштування мережі.](sdk-networking/index.md) | Neat SDK, також відомий як Neat Development Environment, працює всередині контейнера Docker. `sima-cli sdk setup` створює контейнер, готує точку монтування робочого простору хоста, запускає Insight, якщо його активовано, і публікує порти контейнера, які використовуються браузером хоста та DevKit під час розробки. |
| [Відмініть зміни мережевих налаштувань SDK.](sdk-networking/rollback.md) | Використовуйте функцію відкату, коли потрібно перевірити або скасувати зміни мережевих налаштувань хоста Linux, внесені під час налаштування SDK або відновлення мережі. |
| [Вирішення проблем із мережею SDK.](sdk-networking/troubleshooting.md) | Використовуйте мережевого лікаря, коли контейнер SDK, Insight інтерфейс користувача, DevKit SSH, RTSP, відео WebRTC або синхронізація робочого простору працюють не так, як очікувалося. |
| [Установлення Neat PCIe Host у Windows](windows-pcie-host.md) | Установіть випуск хоста Windows PCIe однією командою `sima-cli`. Маніфест визначає узгоджені MSI-пакети Scheduler і Core, порядок, версії та контрольні суми. `sima-cli` завантажує й перевіряє весь комплект, перш ніж передати кожен нативний пакет до Windows Installer. |

## Команди вищого рівня.

| Команда | Опис. |
| --- | --- |
| [`sima-cli appzoo`](../../../sima-cli/commands/sima-cli-appzoo.md) | Отримайте доступ до прикладів програм із App Zoo. |
| [`sima-cli bootimg`](../../../sima-cli/commands/sima-cli-bootimg.md) | Підготуйте завантажувальний образ для SiMa DevKit. |
| [`sima-cli cloudex`](../../../sima-cli/commands/sima-cli-cloudex.md) | Підключіться до DevKit, виділеного вам, через зашифрований тунель. |
| [`sima-cli device`](../../../sima-cli/commands/sima-cli-device.md) | Знайдіть пристрої, розташовані поблизу, в локальній мережі SiMa.ai. |
| [`sima-cli download`](../../../sima-cli/commands/sima-cli-download.md) | Завантажте файл або цілу папку за вказаним URL-адресою. |
| [`sima-cli install`](../../../sima-cli/commands/sima-cli-install.md) | Встановіть пакети SiMa. |
| [`sima-cli login`](../../../sima-cli/commands/sima-cli-login.md) | Авторизуйтеся на порталі для розробників SiMa. |
| [`sima-cli logout`](../../../sima-cli/commands/sima-cli-logout.md) | Вийдіть зі системи, видаливши збережені облікові дані та файли конфігурації. |
| [`sima-cli mla`](../../../sima-cli/commands/sima-cli-mla.md) | Утиліти для прискорення машинного навчання. |
| [`sima-cli models`](../../../sima-cli/commands/sima-cli-models.md) | Переглядайте та завантажуйте артефакти Model Registry із виробничого середовища за замовчуванням. |
| [`sima-cli modelzoo`](../../../sima-cli/commands/sima-cli-modelzoo.md) | Отримайте доступ до моделей із Model Zoo. |
| [`sima-cli neat`](../../../sima-cli/commands/sima-cli-neat.md) | Знайдіть, завантажте та встановіть артефакти збірки Neat. |
| [`sima-cli network`](../../../sima-cli/commands/sima-cli-network.md) | Налаштуйте мережеву IP-адресу на DevKit. |
| [`sima-cli nvme`](../../../sima-cli/commands/sima-cli-nvme.md) | Виконуйте операції NVMe на Modalix SoM і DVT DevKit зі сховищем NVMe. |
| [`sima-cli packages`](../../../sima-cli/commands/sima-cli-packages.md) | Керуйте реєстром пакетів sima-cli (переглядайте список, здійснюйте перевірку, очищайте тощо). |
| [`sima-cli palette`](../../../sima-cli/commands/sima-cli-palette.md) | Знайдіть, завантажте та встановіть артефакти збірки Neat. |
| [`sima-cli peripherals`](../../../sima-cli/commands/sima-cli-peripherals.md) | Показуйте камери та мікрофони, підключені до цього DevKit. |
| [`sima-cli playbooks`](../../../sima-cli/commands/sima-cli-playbooks.md) | Встановіть і керуйте сценаріями (Codex/Claude). |
| [`sima-cli sdcard`](../../../sima-cli/commands/sima-cli-sdcard.md) | Підготуйте SD-карту як пристрій для зберігання даних для ранньої версії MLSoc DevKit або Modalix. |
| [`sima-cli sdk`](../../../sima-cli/commands/sima-cli-sdk.md) | Керуйте контейнерними середовищами SiMa SDK і запускайте їх. |
| [`sima-cli selfupdate`](../../../sima-cli/commands/sima-cli-selfupdate.md) | Оновіть sima-cli вручну, завантаживши його з PyPI або за допомогою прямого посилання на файл. |
| [`sima-cli serial`](../../../sima-cli/commands/sima-cli-serial.md) | Підключіться до послідовного інтерфейсу UART на платі розробника DevKit. |
| [`sima-cli update`](../../../sima-cli/commands/sima-cli-update.md) | Оновлює SiMa DevKit, віддалений пристрій або хост Linux PCIe. |

## Повний перелік команд.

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

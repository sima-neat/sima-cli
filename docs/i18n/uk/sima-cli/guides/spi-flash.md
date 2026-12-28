# Програмування SPI-флеш-пам’яті tRoot

За допомогою `sima-cli update --spi-flash` запрограмуйте SPI-флеш-пам’ять tRoot Modalix через Total Phase Aardvark I2C/SPI Host Adapter з ПК під керуванням Windows, macOS або Linux.

Довідка команди: [`sima-cli update`](../../../../sima-cli/commands/sima-cli-update.md)

## Що потрібно

- ПК під керуванням Windows, macOS або Linux. WSL і сам DevKit не підтримуються.
- Total Phase Aardvark I2C/SPI Host Adapter, під’єднаний до плати, як показано в розділі
  [Під’єднання Aardvark до Modalix DevKit](https://developer.sima.ai/hardware/deployment/factory-build-and-test#connect-the-aardvark-to-the-modalix-devkit).
- Передумови драйвера хоста для вашої операційної системи, описані нижче.

## Передумови для хоста

sima-cli перевіряє всі передумови, перш ніж щось завантажувати або звертатися до
плати. Якщо чогось бракує, він повідомляє, що встановити і звідки.

| Хост | USB-драйвер | Бібліотека Aardvark |
| --- | --- | --- |
| Windows x86_64 | **Ви встановлюєте** USB-драйвер Total Phase самостійно, перш ніж під’єднати адаптер. | sima-cli встановлює її після підтвердження. |
| macOS, Intel | Не потрібен. | sima-cli встановлює її після підтвердження. |
| macOS, Apple Silicon | Не потрібен. | На PyPI є лише версія для Intel: запускайте sima-cli через Rosetta 2 (див. нижче). |
| Linux x86_64 | Драйвер ядра не потрібен. sima-cli встановлює правило udev після підтвердження (використовує `sudo`). | sima-cli встановлює її після підтвердження. |
| Linux arm64 | Як для Linux x86_64. | Немає на PyPI. Використайте Aardvark Software API для вашого хоста від Total Phase, якщо вони його надають. |

### Windows: USB-драйвер Total Phase

sima-cli не може встановити цей драйвер: Total Phase поширює його лише зі свого
вебсайту, а для завантаження потрібен безкоштовний обліковий запис Total Phase.

1. Завантажте **USB Drivers - Windows** зі сторінки
   [totalphase.com/products/usb-drivers-windows](https://www.totalphase.com/products/usb-drivers-windows/).
2. Запустіть інсталятор **до того**, як під’єднаєте Aardvark. Якщо адаптер уже був
   під’єднаний, від’єднайте та знову під’єднайте його після завершення встановлення.
3. У диспетчері пристроїв адаптер з’явиться в розділі **Universal Serial Bus controllers** (Контролери USB).

Запускайте sima-cli з PowerShell або командного рядка в самій Windows, а не з WSL:
за замовчуванням USB-пристрої всередині WSL не видно.

### macOS

macOS не потребує ні драйвера, ні налаштування дозволів: під’єднайте Aardvark і
виконайте команду.

Total Phase публікує `aardvark_py` лише для Mac з процесорами Intel, тому на Apple
Silicon sima-cli потрібно запускати в Intel-версії Python (x86_64) через Rosetta 2.
Python, що постачається з Xcode Command Line Tools (`/usr/bin/python3`), може
працювати в обох режимах:

```bash
softwareupdate --install-rosetta --agree-to-license   # once, if Rosetta is not installed
arch -x86_64 /usr/bin/python3 -m venv ~/sima-cli-x86
arch -x86_64 ~/sima-cli-x86/bin/python -m pip install "sima-cli[aardvark]"
arch -x86_64 ~/sima-cli-x86/bin/python -m sima_cli update --spi-flash
```

Починайте кожен запуск з `arch -x86_64`, як показано вище; без цього той самий Python
працює нативно й не може завантажити бібліотеку. Якщо все налаштовано правильно, рядок
Host у підсумку містить `(x86_64 under Rosetta)`. Якщо Total Phase надала вам Aardvark
Software API, зібраний для Apple Silicon, натомість додайте його теку `python` до
`PYTHONPATH`.

### Linux: правило udev

Linux не потребує драйвера ядра, але звичайний користувач не може відкрити адаптер,
доки це не дозволить правило udev. Коли sima-cli знаходить Aardvark, який не може
відкрити, він пропонує встановити `/etc/udev/rules.d/99-totalphase.rules` за допомогою
`sudo` і перезавантажити udev. Щоб установити правило самостійно:

```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="e0d0", MODE="0666"' | sudo tee /etc/udev/rules.d/99-totalphase.rules
sudo chmod 644 /etc/udev/rules.d/99-totalphase.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

Потім від’єднайте та знову під’єднайте адаптер. Не запускайте sima-cli від імені root.

### Бібліотека Aardvark (усі хости)

sima-cli керує адаптером через пакет Total Phase `aardvark_py` з PyPI. Його публікує
Total Phase на умовах Total Phase License, і його можна використовувати лише з
обладнанням Total Phase, тому sima-cli не містить його у своєму складі. Під час першого
використання sima-cli запитує підтвердження, перш ніж установити його у власне
середовище Python (`-y` означає згоду). Щоб установити його заздалегідь:

```bash
pip install "sima-cli[aardvark]"
```

## Програмування флеш-пам’яті

```bash
sima-cli update --spi-flash                          # stock tRoot from the GA release
sima-cli update --spi-flash -v 3.0.0                 # stock tRoot from a given release
sima-cli -i update --spi-flash -v <internal-build>   # internal builds (SiMa employees)
sima-cli update --spi-flash --troot_file ./troot_blob.be
```

Без `--troot_file` sima-cli визначає випуск так само, як `bootimg --netboot`,
завантажує лише мінімальний архів мережевого завантаження цього випуску (без образу
eMMC) до керованого кешу мережевого завантаження та бере з нього `troot_blob.be`. З
`-i` параметр `-f` дозволяє використовувати щоденне дзеркало, коли Artifactory
недоступний. У підсумку показано випуск, архів і SHA-256 blob, тож заводський журнал
можна відстежити до конкретного випуску.

`--troot_file` програмує ваш власний файл, наприклад blob, підписаний для безпечного
завантаження, або мікропрограму для програмування OTP. sima-cli не перевіряє підписи
безпечного завантаження: blob, підписаний неправильним ключем, може зробити плату
нездатною завантажитися.

| Параметр | Поведінка |
| --- | --- |
| `--port N` | Порт Aardvark. За замовчуванням: єдиний під’єднаний адаптер. Якщо їх кілька, sima-cli показує їх список і просить указати `--port`. |
| `--no-verify` | Пропустити перевірку зворотним читанням. За замовчуванням перевірку ввімкнено. |
| `--retry N` | Кількість повторних спроб передавання SPI перед перезапуском зі стирання мікросхеми (за замовчуванням 10). Після трьох повних спроб sima-cli зупиняється. |
| `-y` | Пропустити запит на підтвердження та погодитися на встановлення передумов — для заводських сценаріїв. |
| `--verbose` | Показати трасування для неочікуваних помилок. |

`--spi-flash` не можна поєднувати з `--ip`, `--troot_only`, `--swap`,
`--reset-overlay`, `--inspect`, `--dryrun` або `--reboot`.

## Що відбувається

1. **Перехід у режим відновлення**: sima-cli утримує ядро в стані скидання (Aardvark SCL),
   встановлює низький рівень `FORCE_RECOVERY` (Aardvark SDA), щоб перемкнути SPI-мультиплексор
   на флеш-пам’ять, і зчитує JEDEC ID флеш-пам’яті. Якщо флеш-пам’ять не відповідає,
   процес зупиняється тут, ще до будь-якого стирання.
2. **Стирання флеш-пам’яті**: стирання всієї мікросхеми.
3. **Запис**: програмування сторінками по 256 байтів, починаючи з адреси 0.
4. **Перевірка**: зчитування флеш-пам’яті та порівняння з образом.

У разі успіху, помилки або Ctrl-C sima-cli перемикає мультиплексор назад на SoC,
знімає скидання ядра й закриває адаптер. Якщо програмування зупинилося після стирання,
вміст флеш-пам’яті неповний: виконайте команду ще раз, перш ніж вимикати живлення плати.

## Усунення несправностей

| Повідомлення | Що робити |
| --- | --- |
| The Total Phase USB driver is not installed | Установіть драйвер Windows, описаний вище, потім від’єднайте та знову під’єднайте адаптер. |
| This user does not have permission to open the Aardvark adapter | Установіть правило udev, описане вище, потім від’єднайте та знову під’єднайте адаптер. |
| No Aardvark adapter was found | Перевірте USB-кабель і те, що світлодіод адаптера світиться. |
| The Total Phase Aardvark library is not available for Apple Silicon Python | Запускайте sima-cli через Rosetta 2, як описано в розділі macOS. |
| The Aardvark on port N is already in use | Закрийте Total Phase Flash Center, Control Center або інший екземпляр sima-cli. |
| The Aardvark firmware is too old | Оновіть її утилітою Total Phase `aaflash` із завантаження мікропрограми Aardvark. |
| No response from the SPI flash | Перевірте живлення плати й підключення. На SoM Rev 1 контакти MISO і MOSI розташовані навпаки порівняно з SoM Rev 2. |
| Verify failed at offset 0x... | Виконайте команду ще раз. Не вимикайте живлення і не використовуйте плату, доки перевірка не пройде успішно. |

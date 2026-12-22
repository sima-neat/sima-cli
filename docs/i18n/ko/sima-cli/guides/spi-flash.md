# tRoot SPI 플래시 프로그래밍

`sima-cli update --spi-flash`로 Windows, macOS 또는 Linux PC에서 Total Phase Aardvark I2C/SPI Host Adapter를 통해 Modalix tRoot SPI 플래시를 프로그래밍합니다.

명령 참조: [`sima-cli update`](../../../../sima-cli/commands/sima-cli-update.md)

## 준비물

- Windows, macOS 또는 Linux PC. WSL과 DevKit 자체에서는 지원되지 않습니다.
- 다음 문서와 같이 보드에 연결된 Total Phase Aardvark I2C/SPI Host Adapter:
  [Aardvark를 Modalix DevKit에 연결](https://developer.sima.ai/hardware/deployment/factory-build-and-test#connect-the-aardvark-to-the-modalix-devkit).
- 아래에 설명된 운영 체제별 호스트 드라이버 사전 요구 사항.

## 호스트 사전 요구 사항

sima-cli는 무엇이든 다운로드하거나 보드를 건드리기 전에 모든 사전 요구 사항을
확인합니다. 누락된 항목이 있으면 무엇을 어디에서 설치해야 하는지 알려 줍니다.

| 호스트 | USB 드라이버 | Aardvark 라이브러리 |
| --- | --- | --- |
| Windows x86_64 | 어댑터를 연결하기 전에 Total Phase USB 드라이버를 **직접 설치**합니다. | sima-cli가 확인을 받은 후 설치합니다. |
| macOS, Intel | 필요 없음. | sima-cli가 확인을 받은 후 설치합니다. |
| macOS, Apple Silicon | 필요 없음. | PyPI에는 Intel용만 있습니다. Rosetta 2에서 sima-cli를 실행하세요(아래 참조). |
| Linux x86_64 | 커널 드라이버는 필요 없습니다. sima-cli가 확인을 받은 후 udev 규칙을 설치합니다(`sudo` 사용). | sima-cli가 확인을 받은 후 설치합니다. |
| Linux arm64 | Linux x86_64와 같습니다. | PyPI에 없습니다. Total Phase가 제공하는 경우 해당 호스트용 Aardvark Software API를 사용하세요. |

### Windows: Total Phase USB 드라이버

sima-cli는 이 드라이버를 설치할 수 없습니다. Total Phase는 자사 웹사이트에서만
드라이버를 배포하며, 다운로드하려면 무료 Total Phase 계정이 필요합니다.

1. 다음 위치에서 **USB Drivers - Windows**를 다운로드합니다.
   [totalphase.com/products/usb-drivers-windows](https://www.totalphase.com/products/usb-drivers-windows/).
2. Aardvark를 연결하기 **전에** 설치 프로그램을 실행합니다. 어댑터가 이미
   연결되어 있었다면 설치가 끝난 후 어댑터를 뽑았다가 다시 연결합니다.
3. 장치 관리자의 **Universal Serial Bus controllers**(범용 직렬 버스 컨트롤러) 아래에 어댑터가 표시됩니다.

sima-cli는 WSL이 아닌 Windows 자체의 PowerShell 또는 명령 프롬프트에서 실행하세요.
기본적으로 WSL 내부에서는 USB 장치가 보이지 않습니다.

### macOS

macOS에서는 드라이버나 권한 설정이 필요 없습니다. Aardvark를 연결하고 명령을
실행하면 됩니다.

Total Phase는 Intel Mac용 `aardvark_py`만 배포하므로 Apple Silicon에서는
sima-cli를 Rosetta 2를 통한 Intel(x86_64) Python으로 실행해야 합니다. Xcode
Command Line Tools에 포함된 Python(`/usr/bin/python3`)은 두 방식 모두로
실행할 수 있습니다.

```bash
softwareupdate --install-rosetta --agree-to-license   # once, if Rosetta is not installed
arch -x86_64 /usr/bin/python3 -m venv ~/sima-cli-x86
arch -x86_64 ~/sima-cli-x86/bin/python -m pip install "sima-cli[aardvark]"
arch -x86_64 ~/sima-cli-x86/bin/python -m sima_cli update --spi-flash
```

위와 같이 매번 `arch -x86_64`로 시작하세요. 이것이 없으면 같은 Python이
네이티브로 실행되어 라이브러리를 불러올 수 없습니다. 올바르게 설정되면 요약의
Host 줄에 `(x86_64 under Rosetta)`가 표시됩니다. Total Phase에서 Apple
Silicon용으로 빌드된 Aardvark Software API를 받은 경우에는 대신 해당 `python`
폴더를 `PYTHONPATH`에 추가하세요.

### Linux: udev 규칙

Linux에는 커널 드라이버가 필요 없지만, udev 규칙으로 허용하기 전까지 일반 사용자는
어댑터를 열 수 없습니다. sima-cli가 열 수 없는 Aardvark를 발견하면
`/etc/udev/rules.d/99-totalphase.rules`를 `sudo`로 설치하고 udev를 다시 로드하겠다고
제안합니다. 규칙을 직접 설치하려면 다음을 실행합니다.

```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="e0d0", MODE="0666"' | sudo tee /etc/udev/rules.d/99-totalphase.rules
sudo chmod 644 /etc/udev/rules.d/99-totalphase.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

그런 다음 어댑터를 뽑았다가 다시 연결합니다. sima-cli를 root로 실행하지 마세요.

### Aardvark 라이브러리(모든 호스트)

sima-cli는 PyPI에 있는 Total Phase의 `aardvark_py` 패키지를 통해 어댑터를
제어합니다. 이 패키지는 Total Phase가 Total Phase License에 따라 배포하며 Total
Phase 하드웨어에서만 사용할 수 있으므로 sima-cli에 포함되어 있지 않습니다. 처음
사용할 때 sima-cli는 자체 Python 환경에 설치하기 전에 확인을 요청합니다(`-y`를
지정하면 수락). 미리 설치하려면 다음을 실행합니다.

```bash
pip install "sima-cli[aardvark]"
```

## 플래시 프로그래밍

```bash
sima-cli update --spi-flash                          # stock tRoot from the GA release
sima-cli update --spi-flash -v 3.0.0                 # stock tRoot from a given release
sima-cli -i update --spi-flash -v <internal-build>   # internal builds (SiMa employees)
sima-cli update --spi-flash --troot_file ./troot_blob.be
```

`--troot_file`이 없으면 sima-cli는 `bootimg --netboot`와 같은 방식으로 릴리스를
확인하고, 해당 릴리스의 최소 네트워크 부팅 아카이브(eMMC 이미지 제외)만 관리되는
네트워크 부팅 캐시에 다운로드한 뒤 그 안의 `troot_blob.be`를 사용합니다. `-i`와
함께 `-f`를 사용하면 Artifactory를 사용할 수 없을 때 일일 미러를 허용합니다. 요약에는
릴리스, 아카이브 및 blob의 SHA-256이 표시되므로 공장 로그를 릴리스까지 추적할 수
있습니다.

`--troot_file`은 보안 부팅 서명된 blob이나 OTP 프로그래밍 펌웨어 같은 사용자
파일을 프로그래밍합니다. sima-cli는 보안 부팅 서명을 검사하지 않습니다. 잘못된
키로 서명된 blob은 보드가 부팅되지 않게 할 수 있습니다.

| 옵션 | 동작 |
| --- | --- |
| `--port N` | Aardvark 포트. 기본값: 연결된 유일한 어댑터. 둘 이상이면 sima-cli가 목록을 표시하고 `--port`를 요청합니다. |
| `--no-verify` | 읽기 검증을 건너뜁니다. 검증은 기본적으로 켜져 있습니다. |
| `--retry N` | 칩 삭제부터 다시 시작하기 전의 SPI 전송 재시도 횟수(기본값 10). 전체 시도를 세 번 하면 sima-cli가 중단합니다. |
| `-y` | 공장 스크립트용으로 확인 프롬프트를 건너뛰고 사전 요구 사항 설치를 수락합니다. |
| `--verbose` | 예기치 않은 오류의 트레이스백을 표시합니다. |

`--spi-flash`는 `--ip`, `--troot_only`, `--swap`, `--reset-overlay`,
`--inspect`, `--dryrun` 또는 `--reboot`와 함께 사용할 수 없습니다.

## 진행 과정

1. **복구 모드 진입**: sima-cli는 코어를 리셋 상태로 유지하고(Aardvark SCL),
   `FORCE_RECOVERY`를 low로 구동하여(Aardvark SDA) SPI 멀티플렉서를 플래시로
   전환한 뒤 플래시 JEDEC ID를 읽습니다. 플래시가 응답하지 않으면 아무것도
   삭제하기 전에 여기서 중단합니다.
2. **플래시 삭제**: 칩 전체 삭제.
3. **쓰기**: 주소 0부터 256바이트 페이지 단위로 프로그래밍.
4. **검증**: 플래시를 다시 읽어 이미지와 비교.

성공, 오류 또는 Ctrl-C 시 sima-cli는 멀티플렉서를 SoC로 되돌리고, 코어 리셋을
해제하고, 어댑터를 닫습니다. 삭제 후 프로그래밍이 중단되면 플래시가 불완전한
상태이므로 보드 전원을 끄기 전에 명령을 다시 실행하세요.

## 문제 해결

| 메시지 | 조치 |
| --- | --- |
| The Total Phase USB driver is not installed | 위의 Windows 드라이버를 설치한 다음 어댑터를 뽑았다가 다시 연결합니다. |
| This user does not have permission to open the Aardvark adapter | 위의 udev 규칙을 설치한 다음 어댑터를 뽑았다가 다시 연결합니다. |
| No Aardvark adapter was found | USB 케이블과 어댑터 LED가 켜져 있는지 확인합니다. |
| The Total Phase Aardvark library is not available for Apple Silicon Python | macOS 섹션에 설명된 대로 Rosetta 2에서 sima-cli를 실행합니다. |
| The Aardvark on port N is already in use | Total Phase Flash Center, Control Center 또는 다른 sima-cli를 종료합니다. |
| The Aardvark firmware is too old | Aardvark 펌웨어 다운로드에 포함된 Total Phase의 `aaflash` 유틸리티로 업데이트합니다. |
| No response from the SPI flash | 보드 전원과 배선을 확인합니다. SoM Rev 1에서는 MISO와 MOSI가 SoM Rev 2와 반대 핀에 있습니다. |
| Verify failed at offset 0x... | 명령을 다시 실행합니다. 검증에 통과할 때까지 보드 전원을 끄거나 보드를 사용하지 마세요. |

# sima-cli 명령어 참조

sima-cli 명령줄 인터페이스에 대한 마크다운 형식의 참고 문서를 생성했습니다.

## 설치 방법

대부분의 사용자는 해당 운영체제용 공개 설치 프로그램 URL에서 최신 공식 버전을 다운로드하여 설치하십시오.

### Linux, macOS, 그리고 DevKit

터미널에서 설치 프로그램을 실행합니다.

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash
```

설치가 완료되면 새 터미널을 열거나 셸 프로필을 다시 로드한 다음, 설치가 제대로 되었는지 확인합니다.

```bash
sima-cli --version
```

### Windows PowerShell

PowerShell에서 Windows 설치 파일을 다운로드하여 실행합니다.

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/windows.bat -OutFile windows.bat
.\windows.bat
```

설치가 완료되면 새 명령 프롬프트 또는 PowerShell 창을 열고 설치를 확인합니다.

```powershell
sima-cli --version
```

새 창에서 다른 `sima-cli`가 실행될 경우, 설치 프로그램은 그 사본을 알려 주는 경고와 그동안 새 사본을 실행할 전체 경로를 출력합니다. Windows는 사용자 PATH보다 시스템 PATH를 먼저 검색합니다. 다른 사본을 제거하거나 그 폴더를 해당 PATH에서 삭제하세요. 다른 계정의 `.sima-cli-env\Scripts`인 경우에는 그 계정에서 관리자 창으로 `windows.bat`를 실행하면 해당 항목이 그 계정의 사용자 PATH로 옮겨집니다. `where.exe sima-cli`는 Windows가 검색하는 순서대로 모든 사본을 표시합니다.

`sima-cli`를 업데이트하거나 PyPI 릴리스와 브랜치 빌드 사이를 전환하려면 설치 프로그램을 다시 실행하세요. 브랜치 빌드는 다음 섹션을 참조하세요. Windows에서는 `sima-cli selfupdate`와 업데이트 안내가 제자리에서 업데이트하지 않고 `pip` 명령을 출력합니다. 새 창에서 실행되는 버전을 확인하려면 새 창을 열고 `sima-cli --version`을 실행하세요.

`sima-cli`를 제거하려면 먼저 `sima-cli`가 Windows Installer로 설치한 패키지(예: Windows PCIe 호스트 패키지)를 `sima-cli packages remove`로 제거하세요. 그런 다음 다음을 실행합니다.

```powershell
.\windows.bat uninstall
```

이 명령은 `%USERPROFILE%\.sima-cli-env`와 그 PATH 항목을 제거합니다. 그런 패키지가 아직 기록되어 있으면 중지하고 각 패키지를 제거하는 명령을 표시합니다. `.\windows.bat uninstall --force`는 그래도 `sima-cli`를 제거합니다. 로그인 정보, 패키지 기록과 설정은 `%USERPROFILE%\.sima-cli`에 남으며, 이것들도 제거하려면 그 폴더를 삭제하세요. Python은 제거되지 않습니다.

### 고급: 브랜치 또는 릴리스를 선택하세요.

최신 공식 PyPI 릴리스를 설치하는 대신 특정 테스트 버전의 빌드 또는 릴리스를 선택해야 하는 경우에만 `install.py`를 사용하십시오.

Linux, macOS 또는 DevKit에서:

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/install.py -o sima-cli-install.py
python3 sima-cli-install.py
```

특정 브랜치 또는 버전을 설치합니다.

```bash
python3 sima-cli-install.py feature/my-branch latest
python3 sima-cli-install.py v2.1.6 latest
```

Windows의 PowerShell에서:

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/install.py -OutFile sima-cli-install.py
python .\sima-cli-install.py
```

특정 브랜치 또는 버전을 설치하려면:

```powershell
python .\sima-cli-install.py feature/my-branch latest
python .\sima-cli-install.py v2.1.6 latest
```

`v2.1.6`과 같은 릴리스 태그는 공개 PyPI에서 설치합니다. 브랜치 이름은 `artifacts.neat.sima.ai/sima-cli`에서 테스트된 아티팩트를 설치합니다.

공개 PyPI 릴리스도 직접 설치할 수 있습니다.

```bash
pip install sima-cli
```

## 안내

| 안내 | 설명 |
| --- | --- |
| [부팅 이미지 및 네트워크 부팅 작업](guides/boot-image-and-netboot.md) | `sima-cli bootimg`로 로컬 또는 다운로드한 이미지를 준비하고, 원격 네트워크 부팅을 안전하게 구성하고, 주소 변경에 대응하고, 플래싱할 eMMC를 준비합니다. |
| [SDK 설정 및 확장 관리](guides/sdk-setup.md) | `sima-cli sdk setup`을 실행할 때 선택적 SDK 서비스, 브라우저 VS Code 확장 및 Model Compiler 설치 원본을 선택합니다. |
| [시스템 업데이트 작업](guides/system-updates.md) | `sima-cli update`로 일일 빌드, 서명된 eLxr 3.0 SWU 번들, A/B 검사, 저장소 스테이징 및 영구 오버레이 처리를 사용합니다. |
| [Neat SDK 네트워크 설정](sdk-networking/index.md) | Neat SDK는 Neat 개발 환경이라고도 하며, Docker 컨테이너 내에서 실행됩니다. `sima-cli sdk setup`은 컨테이너를 생성하고, 호스트 작업 공간 마운트를 준비하며, 활성화된 경우 Insight를 시작하고, 호스트 브라우저와 DevKit가 개발 중에 사용하는 컨테이너 포트를 게시합니다. |
| [SDK 네트워크 변경 사항 되돌리기](sdk-networking/rollback.md) | SDK 설정 또는 네트워크 복구를 통해 이루어진 Linux 호스트 네트워킹 변경 사항을 검사하거나 되돌리려면 롤백을 사용하세요. |
| [SDK 네트워킹 문제 해결](sdk-networking/troubleshooting.md) | SDK 컨테이너, Insight UI, DevKit SSH, RTSP, WebRTC 비디오 또는 작업 공간 동기화가 예상대로 작동하지 않을 때 네트워크 진단 도구를 사용하십시오. |
| [Windows에 Neat PCIe Host 설치](windows-pcie-host.md) | `sima-cli` 명령 하나로 Windows PCIe 호스트 릴리스를 설치합니다. 릴리스 매니페스트는 호환되는 Scheduler 및 Core MSI 패키지, 순서, 버전, 체크섬을 지정합니다. `sima-cli`는 전체를 다운로드하고 검증한 뒤 각 네이티브 패키지를 Windows Installer에 전달합니다. |

## 최상위 명령어

| 명령 | 설명 |
| --- | --- |
| [`sima-cli appzoo`](../../../sima-cli/commands/sima-cli-appzoo.md) | App Zoo에서 샘플 앱에 접속하세요. |
| [`sima-cli bootimg`](../../../sima-cli/commands/sima-cli-bootimg.md) | SiMa DevKit를 부팅할 수 있는 이미지를 준비합니다. |
| [`sima-cli cloudex`](../../../sima-cli/commands/sima-cli-cloudex.md) | 할당된 DevKit에 암호화된 터널로 연결합니다. |
| [`sima-cli device`](../../../sima-cli/commands/sima-cli-device.md) | 로컬 네트워크에서 주변의 SiMa.ai 장치를 찾아보세요. |
| [`sima-cli download`](../../../sima-cli/commands/sima-cli-download.md) | 지정된 URL에서 파일 또는 전체 폴더를 다운로드합니다. |
| [`sima-cli install`](../../../sima-cli/commands/sima-cli-install.md) | SiMa 패키지를 설치합니다. |
| [`sima-cli login`](../../../sima-cli/commands/sima-cli-login.md) | SiMa 개발자 포털을 통해 인증하세요. |
| [`sima-cli logout`](../../../sima-cli/commands/sima-cli-logout.md) | 캐시된 자격 증명과 구성 파일을 삭제하여 로그아웃합니다. |
| [`sima-cli mla`](../../../sima-cli/commands/sima-cli-mla.md) | 머신 러닝 가속기 유틸리티. |
| [`sima-cli models`](../../../sima-cli/commands/sima-cli-models.md) | 기본적으로 프로덕션 Model Registry 아티팩트를 탐색하고 다운로드합니다. |
| [`sima-cli modelzoo`](../../../sima-cli/commands/sima-cli-modelzoo.md) | Model Zoo에서 모델에 접근하세요. |
| [`sima-cli neat`](../../../sima-cli/commands/sima-cli-neat.md) | Neat 빌드 아티팩트를 찾아 다운로드하고 설치하세요. |
| [`sima-cli network`](../../../sima-cli/commands/sima-cli-network.md) | DevKit에서 네트워크 IP 주소를 설정합니다. |
| [`sima-cli nvme`](../../../sima-cli/commands/sima-cli-nvme.md) | NVMe 스토리지를 갖춘 Modalix SoM 및 DVT DevKit에서 NVMe 작업을 수행합니다. |
| [`sima-cli packages`](../../../sima-cli/commands/sima-cli-packages.md) | sima-cli 패키지 레지스트리를 관리합니다(목록 표시, 검사, 정리 등). |
| [`sima-cli palette`](../../../sima-cli/commands/sima-cli-palette.md) | Neat 빌드 아티팩트를 찾아 다운로드하고 설치하세요. |
| [`sima-cli peripherals`](../../../sima-cli/commands/sima-cli-peripherals.md) | 이 DevKit에 연결된 카메라와 마이크를 표시합니다. |
| [`sima-cli playbooks`](../../../sima-cli/commands/sima-cli-playbooks.md) | 플레이북을 설치하고 관리합니다(Codex/Claude). |
| [`sima-cli sdcard`](../../../sima-cli/commands/sima-cli-sdcard.md) | MLSoc DevKit 또는 Modalix 얼리 액세스 장치의 데이터 저장 장치로 SD 카드를 준비합니다. |
| [`sima-cli sdk`](../../../sima-cli/commands/sima-cli-sdk.md) | SiMa SDK 컨테이너 환경을 관리하고 실행합니다. |
| [`sima-cli selfupdate`](../../../sima-cli/commands/sima-cli-selfupdate.md) | sima-cli를 PyPI 또는 직접적인 휠 URL에서 수동으로 업데이트하세요. |
| [`sima-cli serial`](../../../sima-cli/commands/sima-cli-serial.md) | DevKit의 UART 직렬 콘솔에 연결합니다. |
| [`sima-cli update`](../../../sima-cli/commands/sima-cli-update.md) | SiMa DevKit, 원격 장치 또는 Linux PCIe 호스트를 업데이트합니다. |

## 전체 명령어 목록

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

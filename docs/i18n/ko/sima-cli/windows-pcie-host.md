# Windows에 Neat PCIe Host 설치

Windows PCIe 호스트 릴리스는 `sima-cli` 명령 하나로 설치할 수 있습니다.
릴리스 매니페스트에는 서로 호환되는 Scheduler 및 Core MSI 패키지,
설치 순서, 버전, 체크섬이 기록됩니다. `sima-cli`는 전체 패키지를 다운로드하고
검증한 다음 각 네이티브 패키지를 Windows Installer에 전달합니다.

이 페이지에서는 `sima-cli` 명령만 설명합니다. 필수 조건, 카드 등록, 확인, 복구는
[PCIe 호스트 설치](/getting-started/neat-library/pcie-host)를 따르세요.

`sima-cli install drivers/windows`로 설치하는 Platform PCIe 패키지, x64 GStreamer MSVC 런타임, 그리고
`--native-only`를 사용하지 않는 경우 64비트 Python 3.14를 설치한 뒤
PowerShell에서 명령을 실행하세요.
권한이 상승되지 않은 PowerShell 창에서는 컴퓨터 전체에 설치되는 Scheduler 및 Core MSI
패키지에 대해 Windows 관리자 승인 프롬프트를 한 번만 승인합니다. 권한이 상승된 하나의 단계에서 Scheduler를
설치한 뒤 Core를 설치하며, Scheduler가 실패하면 Core를 시작하지 않습니다. 권한이
상승하는 것은 이 단계뿐입니다. CLI,
관리형 Python 환경 및 고객 스킬은 현재 사용자의 세션과 프로필에 그대로 유지됩니다.
Windows가 승인 프롬프트를 표시할 수 있도록 대화형 PowerShell 창에서 명령을 실행하세요.
관리자 권한으로 실행으로 연 창에서는 프롬프트가 필요하지 않습니다.

```powershell
sima-cli neat install core/pciehost/windows/amd64@v<Neat version>
```

`<Neat version>`은 Windows 호스트 패키지를 게시하는 Neat 릴리스로 바꾸세요.
Ubuntu 호스트 패키지와 같은 릴리스 태그입니다.

MSI를 실행하기 전에 `sima-cli`는 Windows OpenSSH 도구, 실행 중인 Platform 서비스,
GStreamer, 호환되는 Python 버전과 아키텍처, pip, wheel 태그(프리 스레드
Python은 wheel을 받아들이지 않음)를 확인합니다. 필수 조건이
충족되지 않으면 네이티브 설치 상태를 변경하지 않고 중단합니다. 기본적으로
`%USERPROFILE%\pyneatpcie`를 만들거나 재사용하고, 해당 `pyneatpcie` wheel을
설치한 다음 버전과 가져오기를 확인합니다. 다른 애플리케이션 환경을 선택하려면
`--python-executable <path>`, C++만 설치하려면 `--native-only`를 사용하세요.

Windows Installer가 완료되면 CLI는 설치된 호스트 진단 도구를 실행하고,
패키지에 맞는 `neat-pcie-application-builder` 스킬을 현재 사용자의 Codex 및
Claude 스킬 디렉터리에 동기화합니다. 두 MSI 중 하나를 실행하기 전에 CLI는 해당
스킬 ID가 사용되지 않았거나 같은 설치 패키지 경로로 이미 등록되어 있는지도
확인합니다. 다른 소스의 스킬이나 같은 ID를 사용하는 등록되지 않은 스킬 디렉터리는
변경하지 않고 설치를 중단합니다. 패키지를 다시 설치할 때는 같은 패키지 경로로
등록된 스킬만 교체할 수 있습니다.

마지막으로, Ubuntu 설치 프로그램이 `pcie-setup.sh`를 실행하는 것처럼 CLI는 설치된
`pcie-setup.cmd`를 같은 창에서 그 창의 권한으로 실행하며, `--native-only`일 때도
실행합니다. 이 단계는 각 카드에 대한 암호 없는 SSH를 설정하며 카드 암호를 물을 수
있습니다. 건너뛰려면 명령 전에 `$env:SIMAPCIE_SKIP_SETUP = "1"`을 설정하세요. 처음
등록할 때는 암호가 필요하므로 대화형 입력이 없는 세션에서도 이 단계를 건너뜁니다.
단계를 건너뛰면 나중에 실행할 명령을 표시합니다. 이 단계가 실패하면 설치된 패키지는
유지되고, 기록 상태는 `setup-failed`가 되며, 명령은 0이 아닌 종료 코드로 끝나고
이 단계를 다시 실행하는 명령을 표시합니다.

같은 명령을 다시 실행하면 같은 검사를 수행하고 이미 설치된 각 MSI를 같은 순서로
복구합니다. `sima-cli`는 각 MSI를 `/fomus`와 함께 Windows Installer에 전달하며, 이는
없거나 이 릴리스보다 오래된 파일을 다시 설치하고 패키지의 레지스트리 항목과 바로 가기를
다시 씁니다. 존재하며 최신인 파일은 그대로 둡니다. 교체해야 하는 파일이 사용 중이면
Windows Installer가 다시 시작을 요청할 수 있으므로, 명령을 다시 실행하기 전에 실행 중인
PCIe 애플리케이션을 닫으세요. 더 새로운 릴리스는 패키지를 제자리에서 업그레이드하고
이전 릴리스의 레지스트리 기록을 대체합니다. Windows Installer는 패키지를 제자리에서
다운그레이드하지 않습니다. 이전 릴리스를 설치하려면 아래 설명대로 설치된 릴리스를
제거한 뒤 이전 릴리스를 설치하세요. Python 패키지는 이 릴리스의 wheel로
설치되었고 여전히 import할 수 있을 때만 그대로 둡니다. 그렇지 않으면 `sima-cli`가
wheel을 다시 설치합니다. 네이티브 패키지나
pip 단계가 실패하면 표시된 문제를 해결하세요. Windows Installer가 다시 시작을
요청하면 명령은 종료 코드 `3010`으로 끝나며, Windows를 다시 시작해야 합니다. 그런 다음
`sima-cli`가 표시하는 재시도 명령을 실행하세요. 이 명령은 이번 실행에서 확인된 정확한
릴리스를 지정하므로 재시도 시 다른 릴리스가 선택되지 않습니다.
설치 프로그램은 실패 전에 설치가 완료된 네이티브 패키지를 알려줍니다.
Windows Installer 오류 `1625`는 호스트의 애플리케이션 제어 정책이 패키지를
거부했다는 뜻입니다. 첫 릴리스의 Neat MSI 패키지, DLL, Python 확장 모듈은
코드 서명되지 않았습니다. `sima-cli`는 릴리스 채널에서 HTTPS로 이를 다운로드하고,
각 패키지의 SHA-256 체크섬을 다운로드 후와 Windows Installer 또는 pip를 시작하기 전에
다시 검증하며(권한이 상승되지 않은 창에서는 승인 프롬프트 전과 권한이 상승된 단계 안에서 모두
검증합니다), 더 이상 일치하지 않는 패키지가 있으면 중단합니다. 기업의 애플리케이션 제어 정책이 서명되지
않은 바이너리를 차단할 수 있습니다. Windows 관리자에게 정책 검토를 요청하세요.
`sima-cli`는 Windows 보안 제어를 비활성화하지 않습니다.
Windows Installer를 시작할 수 없으면 `sima-cli`는 시도한 패키지, 권한 안내,
예정된 설치 로그 위치를 표시합니다.

`sima-cli`는 릴리스를 설치할 때 각 MSI의 제품 코드를 레지스트리 기록에 저장합니다.
하나의 명령이 이 코드를 사용해 한 번의 관리자 승인 프롬프트로, 권한이 상승된 하나의
단계에서 Core를 제거한 뒤 Scheduler를 제거하고, 이후 기록을 삭제합니다.

```powershell
sima-cli packages list
sima-cli packages remove gh:sima-neat/core/pciehost/windows/amd64 --version INSTALLED_VERSION --yes
```

`INSTALLED_VERSION`을 `packages list`에 표시된 정확한 값으로 바꾸세요. 이미 없는
패키지는 제거된 것으로 간주합니다. Windows Installer가 실패하면 Core가 남아 있는 동안
Scheduler는 제거하지 않고, 기록은 `remove-failed` 상태로 유지되므로 같은 명령을 다시
실행할 수 있습니다. 종료 코드 `3010`은 두 패키지가 모두 제거되었으며 완료하려면
Windows를 다시 시작해야 한다는 뜻입니다.

이 명령은 현재 사용자의 Python 패키지, 관리형 Python 환경 또는 동기화된 고객 스킬을
삭제하지 않으며, 이를 제거하는 명령을 출력합니다.

```powershell
& "$env:USERPROFILE\pyneatpcie\Scripts\python.exe" -m pip uninstall -y pyneatpcie
sima-cli playbooks remove neat-pcie-application-builder --yes
```

`sima-cli`는 `%USERPROFILE%\.sima-cli\registry.json`의 기록으로 패키지를 찾으므로,
`sima-cli`나 그 폴더를 제거하기 전에 패키지를 먼저 제거하세요. 기록이 없어졌다면
설치된 릴리스의 설치 명령을 다시 실행해 기록을 복원한 뒤 위와 같이 패키지를
제거하거나, 설정 > 앱 > 설치된 앱에서 `sima-pcie-host`를 제거한 다음
`simaai-scheduler-pcie-host`를 제거하세요. `%USERPROFILE%\.sima-cli` 폴더 전체를
삭제했다면, 설치 명령은 먼저 스킬이 sima-cli 레지스트리 밖에 이미 있다는
메시지와 함께 중지됩니다. 메시지에 표시된 스킬 폴더를 삭제한 다음 설치 명령을
다시 실행하세요.

기록은 설치를 실행한 Windows 계정에 속하고, 패키지는 컴퓨터 전체에 설치됩니다.
다른 계정은 같은 설치 명령을 실행해 자신의 기록, Python 환경, 스킬과 카드 SSH 키를
얻습니다. 이때 패키지는 다시 설치되지 않고 복구됩니다. `sima-cli packages remove`는
패키지를 제거하기 전에 관리자 권한 단계에서 다른 계정의 기록을 읽습니다. 다른 계정의
기록에 포함된 패키지나, 그 기록을 읽을 수 없어 포함되었을 수 있는 패키지는 모두
유지하고, 해당 계정을 표시한 뒤 현재 계정의 기록만 삭제합니다. 마지막으로 기록을
삭제하는 계정이 패키지를 제거합니다.

## 오프라인 번들에서 설치

인터넷에 연결할 수 없는 호스트는 Windows 오프라인 번들의 사본에서 릴리스를
설치합니다. 인터넷에 연결된 컴퓨터에서 번들을 다운로드하고 호스트에 필수 조건과
`sima-cli`를 설치하는 방법은 [PCIe 호스트 설치](/getting-started/neat-library/pcie-host)를
참조하세요. 번들은 호스트의 로컬 디스크에 복사하세요. 설치 프로그램 로그가 패키지 옆에
기록됩니다. 그런 다음 번들의 `metadata.json`이 있는 폴더에서 다음을 실행합니다.

```powershell
sima-cli install -m .\metadata.json
```

`sima-cli`는 그 폴더에 있는 파일을 설치합니다. 아무것도 다운로드하지 않으며 새로운
`sima-cli`가 있는지 확인하지 않습니다. 첫 번째 MSI 전에 위에서 설명한 필수 조건을
확인하고, 번들의 모든 파일을 `metadata.json`의 SHA-256과 대조합니다. 파일이 없거나
변경되었다면 해당 파일 이름을 표시하고 아무것도 설치하지 않으므로, 번들을 다시
복사하세요. pip는 `pyneatpcie`와, 설치되지 않았거나 다른 버전인 종속성을 번들에서만
설치합니다. 패키지 인덱스와 pip 구성 파일을 사용하지 않으며, 번들에 SHA-256이
기록된 파일만 설치합니다. 번들과 같은 버전으로 이미 설치된 종속성은 파일을 확인하지
않고 그대로 둡니다. 업그레이드하면 종속성이 새 번들의 버전으로 설정됩니다.

나머지는 모두 위에서 설명한 대로 같은 기록으로 동작합니다. `--python-executable`,
`--native-only`와 설정 단계를 사용할 수 있습니다. 복구하려면 명령을 다시 실행하고,
업그레이드하려면 새 번들에서 실행하며, 릴리스는 `sima-cli packages remove`로
제거합니다. 단계가 실패하면 보고된 문제를 해결한 다음 같은 명령을 다시 실행하세요.
다른 `sima-cli` 명령은 계속 새로운 `sima-cli`를 확인하려고 시도하고,
확인할 수 없으면 그대로 진행합니다. 이 확인을 건너뛰려면 먼저
`$env:SIMA_CLI_CHECK_FOR_UPDATE = "0"`을 설정하세요.

번들에는 SiMa Platform Windows 드라이버 패키지가 포함되어 있지 않습니다. 이 패키지는
인터넷에 연결된 호스트에서 `sima-cli install drivers/windows`가 설치하는 패키지입니다.
인터넷에 연결된 컴퓨터에서 SiMa.ai 로그인으로 다운로드하세요. 이 명령은 패키지 파일을
설치하지 않고 저장하며, 어떤 운영 체제에서도 실행할 수 있습니다.

```text
sima-cli install drivers/windows --download-only -d platform
```

`platform` 폴더를 호스트에 복사하고 번들보다 먼저 설치하세요. 관리자 권한으로 시작한
명령 프롬프트에서 해당 폴더의 `install.bat`을 실행합니다.

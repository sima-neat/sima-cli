# Windows에 Neat PCIe Host 설치

Windows에서 Neat PCIe 호스트 패키지를 설치, 업그레이드 또는 제거합니다.

필수 조건, 확인 방법, 문제 해결은 [PCIe 호스트 설치](/getting-started/neat-library/pcie-host)를 참조하세요.

## 설치, 복구 또는 업그레이드

실행 중인 PCIe 애플리케이션을 닫은 다음 PowerShell에서 이 명령을 실행하세요.

```powershell
sima-cli neat install core/pciehost/windows/amd64@v<Neat version>
```

`<Neat version>`은 Windows 호스트 패키지가 포함된 Neat 릴리스로 바꾸세요.
Windows 관리자 승인 프롬프트를 승인하세요. 카드 암호를 물으면 입력하세요.

설치를 복구하려면 명령을 다시 실행하세요. 업그레이드하려면 더 새로운 버전을 지정하세요.
이전 버전으로 돌아가려면 먼저 제거하세요.

필요하면 다음 옵션을 추가하세요.

- `--native-only`: Python 없이 C++ 지원만 설치합니다.
- `--python-executable <path>`: `%USERPROFILE%\pyneatpcie`의 Python 대신 자신의 `python.exe`를 사용합니다.

코드 `3010`이 표시되면 Windows를 다시 시작하고 같은 명령을 다시 실행하세요.
코드 `1625`는 Windows 정책이 패키지를 차단했다는 뜻입니다. Windows 관리자에게 도움을 요청하세요.

## 제거

1. 패키지를 제거합니다. `INSTALLED_VERSION`을 `packages list`에 표시된 버전으로 바꾸세요.
   다시 시작하라는 메시지가 표시되면 Windows를 다시 시작하세요.

   ```powershell
   sima-cli packages list
   sima-cli packages remove gh:sima-neat/core/pciehost/windows/amd64 --version INSTALLED_VERSION --yes
   ```

2. Python 패키지와 코딩 에이전트 스킬을 제거합니다. 1단계에서 사용자의 설정에 맞는 정확한 명령이 표시됩니다.
   기본 설치의 경우 다음과 같습니다.

   ```powershell
   & "$env:USERPROFILE\pyneatpcie\Scripts\python.exe" -m pip uninstall -y pyneatpcie
   sima-cli playbooks remove neat-pcie-application-builder --yes
   ```

둘 이상의 Windows 계정에서 패키지를 설치했다면 각 계정에서 제거하세요.
패키지는 마지막 계정에서 제거할 때 삭제됩니다.

`packages list`에 패키지가 더 이상 표시되지 않으면 **설정 > 앱 > 설치된 앱**을 여세요.
`sima-pcie-host`를 제거한 다음 `simaai-scheduler-pcie-host`를 제거하세요.

# Hardware Dashboard v3

> **2026-12-06 역할 축소**: 이 대시보드는 이제 `127.0.0.1:8088`에서만 수신하며, `minipc-telemetry-push`가 읽는 **서버 지표 원본** 역할만 한다.
> LAN 화면(`192.168.0.3:8088`)과 메인 PC 호환 수집 경로는 닫았다(메인 PC는 miniPC로 직접 보고, 화면은 miniPC 키오스크와
> [제어 페이지](../minipc/minipc-control/README.md)). 방 온습도 센서도 더 읽지 않는다 — miniPC hub만 읽는다(동시 LAN 연결 방지).
> 이전 compose: `docker-compose.yml.bak-20261206`. 되돌리려면 그 파일로 복원 후 `docker compose up -d`.

메인 PC의 경량 에이전트가 보낸 CPU·RAM·GPU 사용률과 `eruinserver`의
CPU·RAM·GPU·온도·스토리지·네트워크 상태를 한 화면에 표시합니다. 물리 화면은
`miniserver`의 Xorg/Openbox와 C/GTK 앱이 담당합니다. HDMI-2의
1920×1200 출력을 왼쪽으로 회전해 1200×1920으로 표시합니다.
화면 서비스와 장애 진단은 [miniPC 운영 문서](../minipc/minipc-ops/README.md)를 참고하세요.
메인 PC와 서버의 최근 그래프 데이터는 메모리에 보관하며 컨테이너 재시작 시
이력만 초기화됩니다.

PC와 서버는 같은 CPU·RAM·GPU 사용률, CPU·GPU 온도, GPU 전력 구성을 씁니다.
서버 GPU의 VRAM 사용량·모델명·전력 제한도 표시합니다. 물리 모니터의 네이티브 UI는
[rtk-hardware-monitor](../minipc/rtk-hardware-monitor/README.md) 앱으로 miniPC 허브의 상태를 표시합니다.

사용자 서비스 `server-status-gpu.service`는 Rust 수집기에서 호스트의 NVIDIA
NVML을 직접 호출합니다. 기본 PCI 주소 `0000:01:00.0`의 센서를 3초마다 읽고,
`~/.local/state/server-status-gpu/metrics.json`을 원자적으로 교체합니다.
이 디렉터리만 컨테이너의 `/run/host-gpu`에 읽기 전용으로
마운트하므로 컨테이너에 GPU 장치나 NVIDIA Toolkit을 추가할 필요가 없습니다.
드라이버 조회 실패 또는 10초 이상 오래된 값은 수치를 숨기고 그래프도 비웁니다.
수집기는 GPU 설정을 변경하지 않습니다.

수집기 설치·확인:

```sh
cargo build --release --locked --manifest-path gpu-collector/Cargo.toml
mkdir -p ~/.local/bin
install -m 755 gpu-collector/target/release/server-status-gpu ~/.local/bin/server-status-gpu
install -d -m 700 ~/.local/state/server-status-gpu
install -m 644 server-status-gpu.service ~/.config/systemd/user/server-status-gpu.service
systemctl --user daemon-reload
systemctl --user enable server-status-gpu.service
systemctl --user restart server-status-gpu.service
systemctl --user status server-status-gpu.service
```

메인 PC 에이전트가 보내는 `network.receivedBps`와
`network.transmittedBps`를 송수신 속도로 표시합니다.
방 온도와 습도는 Smart IR 장치(`192.168.0.105`, Tuya LAN 3.5)의
DP 101(온도, 0.1°C)과 DP 102(습도, %)를 TCP 6668로 30초마다 직접 읽습니다.
Tuya 클라우드 API나 클라우드 토큰 갱신은 사용하지 않습니다.
120초 이상 조회에 성공하지 못하면 이전 수치를 숨기고 `—`로 표시합니다.
로컬 설정 파일이 없는 환경에서는 `ROOM_TEMPERATURE_URL`의 HTTP JSON 조회를
기존 호환 경로로 사용합니다. 현재 Smart IR은 TCP 6668로 조회하며,
로컬 설정을 읽지 못할 때 클라우드로 전환하지 않습니다.

로컬 키는 `~/.config/tuya-automation/room-sensor.json`(사용자 소유, mode 600)에
보관하며 컨테이너에는 `/run/secrets/room_sensor`로 읽기 전용 마운트합니다.
파일에는 `id`, `ip`, `local_key`, `version`만 필요합니다. 기존 클라우드 인증
파일은 대시보드에 마운트하지 않습니다. 장치를 재등록해 키가 바뀌면 이
파일의 키를 갱신합니다. 실패 시 클라우드로 전환하지 않습니다.

`/etc/nftables.d/lan-guard.nft`에서 호스트의 센서 TCP 6668 연결과 Docker
대시보드 네트워크(`172.19.0.0/16`)의 같은 목적지 연결만 허용합니다.
Docker 네트워크 대역을 변경할 때는 해당 전달 규칙도 함께 갱신합니다.

## 온습도 로컬 조회 확인

```bash
cd /home/eruin/project/server-status
docker compose exec -T server-status python3 -B -c 'import json, status_dashboard as app; print(json.dumps(app.read_room_sensor()))'
stat -c '%a %U' /home/eruin/.config/tuya-automation/room-sensor.json
sudo nft list table inet lan_guard
```

첫 명령은 온도·습도만 출력하고 장치 상태를 변경하지 않습니다. 설정 권한은
`600 eruin`이어야 합니다. 상태 API에서도 `room_temperature.celsius`와
`room_temperature.humidity_percent`를 확인할 수 있습니다.

조회 실패 시 센서 주소와 로컬 키를 확인한 뒤 방화벽의 두 경로를 점검합니다.

- 호스트 조회: `output_guard`에서 `192.168.0.105:6668/TCP` 허용.
- Docker 조회: `forward_guard`에서 Docker 브리지의 `172.19.0.0/16` 출발지에
  대해 같은 목적지 허용.
- 자동 검색: UDP 6666/6667/7000 수신이나 검색 요청 송신이 차단되면 장치가
  온라인이어도 검색되지 않을 수 있습니다. 검색 결과만으로 오프라인을 판단하지 않습니다.

영구 규칙은 `/etc/nftables.d/lan-guard.nft`이며 부팅 시 `lan-guard.service`가
적용합니다. 규칙을 수정한 뒤에는 아래 명령으로 테이블 교체를 모의 검증합니다.
`--check`는 실제 규칙을 삭제하거나 적용하지 않습니다.

```bash
{ printf '%s\n' 'delete table inet lan_guard'; cat /etc/nftables.d/lan-guard.nft; } | sudo nft --check -f -
```

`sudo systemctl reload lan-guard.service`는 테이블을
다시 만들기 때문에 `router_tcp_ports`의 기존 임시 허용 목록도 초기화합니다.

2026-10-06에는 센서의 실제 IP와 MAC(`d0:82:eb:c2:12:b5`)을 ARP로 대조했고,
LAN 3.5로 직접 조회하는 데 성공했습니다. Docker에서 클라우드·HTTP 호출과
다른 주소 연결을 차단한 시험도 통과했습니다. 전환 당시 실제 대시보드 값은
26.8°C·습도 39%였고, 컨테이너 정상 상태와 메인 PC 온라인 상태를 확인했습니다.
대시보드 테스트 16개는 호스트 Python과 새 Docker 이미지에서 각각 통과했습니다.

```bash
cd /home/eruin/project/server-status
/home/eruin/project/power-tuya/.venv/bin/python -B -m unittest -v test_status_dashboard
```

## 접속 주소

- 본 서버의 로컬 웹 대시보드: `http://127.0.0.1:8088/`
- 메인 PC 기본 수집 주소: `http://192.168.0.5:8088/api/v1/main-pc` (miniPC)
- ~~호환 수집 주소 `http://192.168.0.3:8088/api/v1/main-pc`~~ — 2026-12-06 LAN 바인딩 제거로 폐지. 메인 PC는 miniPC `192.168.0.5:8088`로 직접 보고한다.
- 본 서버 상태 API: `http://127.0.0.1:8088/status.json`
- 본 서버 HTTP 생존 확인: `http://127.0.0.1:8088/health`

본 서버의 호환 수집 API는 UFW와 Nginx에서 `192.168.0.2`만 허용하고 Bearer 토큰도 검증합니다.
일반 대시보드 페이지는 LAN에 공개하지 않습니다.

Windows 메인 PC에서 화면을 확인하려면 SSH 터널을 연 뒤 브라우저에서
`http://127.0.0.1:18088/`에 접속합니다.

```powershell
ssh -L 18088:127.0.0.1:8088 eruin@192.168.0.3
```

## 운영

개별 호스트 지표를 읽지 못하거나 0.3초 안에 완료하지 못하면 해당 값은
`null`(화면에서는 `N/A` 또는 `—`/`정보 없음`)로 표시하고 다른 지표는 계속 제공합니다.
디스크별로 읽기를 분리하며, 멈춘 읽기는 지표당 작업 스레드 하나만 유지합니다.
Python은 멈춘 시스템 호출을 취소할 수 없으므로 장기간 멈춘 마운트는 호스트에서
복구해야 합니다. 네트워크는 시작·오류 복구 직후 기준 표본만 기록하고 다음 표본부터
속도를 계산합니다. 알 수 없는 네트워크 값이 오면 화면의 세션 그래프를 초기화합니다.
`/health`는 지표나 센서의 정상 여부와 관계없이 HTTP 서버의 생존만 확인합니다.

컨테이너는 기존 UID/GID `1000:1000`으로 실행합니다. 호스트 센서 설정 파일과
`secrets/main_pc_token`은 이 UID가 읽을 수 있어야 합니다. 접근 실패 시 센서는
기존 120초 유효 기간 후 숨겨지며, 토큰 접근 실패 시 수집 API는 401을 반환합니다.
권한을 전체 공개하지 말고 호스트 소유권을 확인합니다. `.dockerignore`는 빌드
컨텍스트에서 `secrets/`를 제외하며 런타임 마운트에는 영향을 주지 않습니다.

오프라인 회귀 테스트(표준 라이브러리만 사용, 센서 및 호스트 파일은 가짜 데이터):

```bash
python3 -B -m unittest discover -v
```

```bash
cd /home/eruin/project/server-status
docker compose ps
docker compose up -d --build
curl -fsS http://127.0.0.1:8088/health
```

## Code antislop (offline)

From the project directory, run `python3 -B tools/antislop.py .` or
`python3 -B tools/antislop.py . --json`. The standard-library checker scans Python,
JavaScript, and inline HTML scripts. Rules, patterns, severity, and path exclusions
live in `tools/antislop.json`. It reports comments/placeholders, stubs, swallowed
errors, generic errors, unreachable code, and secret-looking literals (kind only).
Exit codes: 0 = no errors (warnings may remain), 1 = error findings, 2 = scan/config
failure. `secrets/`, symlinks, vendor/generated directories, and configured globs
are skipped; generated comment headers and license headers are recognized. A
same-line `antislop: ignore - reason` comment suppresses an intentional pattern;
Python abstract methods and Protocol hooks are recognized automatically.
Run offline checker and application tests with `python3 -B -m unittest discover -v`.
JavaScript checks use lexical heuristics, not a full parser; this is a review aid.
The requested `knoopx/eslint-antislop` reference returned 404 during integration;
the implemented rules follow the supplied task specification.

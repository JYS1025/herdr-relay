# herdr-relay

연구실 서버의 [Herdr](https://herdr.dev) AI 코딩 에이전트를 **아이폰 채팅 화면**으로 확인하고 조작하는 셀프호스팅 중계기입니다. 서버는 외부 아웃바운드가 막혀 있고 KAIST KVPN 안에서만 SSH가 열리므로, 라즈베리파이 5(ARM64)가 KVPN 스플릿 터널과 SSH를 유지하면서 폰과 서버 사이를 중계합니다. 서버가 여러 대면 한 화면에서 서버별로 묶어 봅니다.

![아키텍처](docs/architecture.png)

```
iPhone PWA ──HTTPS/WSS──▶ Raspberry Pi 5 ──SSH(서버별 단일 세션)──▶ Lab servers ──▶ herdr agent
   (Tailscale/Cloudflare)   FastAPI + SQLite(WAL)                 (KVPN 안, 1대 이상)
```

## 화면

| 에이전트 목록 (서버별 그룹) | 승인 대기 중인 방 | 승인 후 스트리밍 |
| --- | --- | --- |
| ![목록](docs/ui-list.png) | ![승인 대기](docs/ui-chat-blocked.png) | ![승인 후](docs/ui-chat-approved.png) |

| 마크다운·표·코드 렌더링 | 프롬프트 전송 | 다크 모드 대화 |
| --- | --- | --- |
| ![마크다운](docs/ui-chat-markdown.png) | ![프롬프트](docs/ui-chat-prompt.png) | ![다크 대화](docs/ui-chat-dark.png) |

모두 `RELAY_MODE=mock`으로 찍은 실제 화면입니다(390×844 @2x). Apple HIG의 iOS 시스템 컬러·타이포 스케일을 따르고, 내비게이션 바·필터·입력 도크는 Liquid Glass, 목록 행과 말풍선은 표준 시스템 머티리얼로 그립니다. 시스템 테마(라이트/다크)를 그대로 따릅니다.

## 무엇을 하는가

- **에이전트 목록**: 메신저 대화 목록처럼 마지막 출력 한 줄과 상대 시간을 보여줍니다. `blocked`는 맨 위 "확인 필요" 섹션으로 올라오고(각 행에 `gpu-node-01` 같은 서버 태그), 나머지는 **서버별 inset 그룹 섹션**으로 묶입니다. 상단 칩(`전체` · `확인 필요` · `작업 중`)도 서버별로 묶어 보여줍니다.
- **채팅방**: 에이전트별로 `herdr agent read`의 터미널 출력을 대화처럼 보여주고, 입력창에서 `herdr agent prompt`를 보냅니다. 연속된 출력 델타는 한 말풍선으로 합칩니다. 상단에는 `서버 · 에이전트종류 · 상태`가 표시됩니다.
- **빠른 키**: `승인(Enter)` · `취소(Esc)` · `중지(Ctrl+C)`를 `herdr agent send-keys`로 보냅니다. 에이전트가 `blocked`이면 입력창 위에 승인 버튼이 주황색으로 점등됩니다.
- **음성 입력**: 입력창 오른쪽 마이크 버튼을 누르고 말하면 받아쓴 한국어가 입력창에 바로 채워집니다. 문장이 끝나면 자동으로 멈추고, 말하는 도중 한 번 더 누르면 그 자리에서 확정합니다. 기존에 치던 글 뒤에 이어 붙고, 받아쓰는 동안 버튼은 `systemRed`로 점등됩니다.
- **즉시 히스토리**: 모든 대화는 Pi의 SQLite(WAL)에 델타로 저장됩니다. 폰은 서버가 아니라 Pi에서 기록을 읽으므로 KVPN/SSH가 끊겨도 채팅이 바로 열립니다.
- **알림**: 목록 상단의 종 아이콘을 켜면 에이전트가 답을 기다리게 되거나(`blocked`) 작업이 끝났을 때(`working` → `done`/`idle`) 잠금화면·배너로 Web Push가 옵니다. 알림을 누르면 그 에이전트의 채팅방이 바로 열립니다.
- **온디맨드 폴링**: 폰이 WebSocket으로 보고 있는 방이 있을 때만 `read`를 폴링합니다. 클라이언트가 없을 때 SSH를 건드리는 것은 알림 감시의 `list` 하나뿐입니다(기본 5분에 한 번).

### 알림 (Web Push)

폰이 앱을 닫아 둔 상태에서도 “확인 필요”를 놓치지 않게 하는 기능입니다. 별도 메신저 앱이나 APNs 인증서는 필요 없고, iOS 16.4 이상에서 **홈 화면에 추가한 PWA**로 동작합니다.

- **켜기**: 목록 우상단의 종 아이콘 → 권한 허용. 켜지면 종이 파란색으로 점등되고, 다시 누르면 구독을 해제합니다.
- **감시 주기**: `NOTIFY_POLL_INTERVAL`(기본 `300`초)마다 `herdr agent list` 한 번만 실행하고 상태 전이만 비교합니다. `read`는 부르지 않고, 알림 본문은 이미 저장된 마지막 출력에서 한 줄만 씁니다. `0`이면 감시를 끕니다.
- **중복 없음**: 같은 상태가 이어지는 동안에는 보내지 않고, 전이한 순간에만 보냅니다. 서버가 응답하지 않은 턴은 캐시를 그대로 두므로 돌아왔을 때 모든 방이 "새 상태"로 다시 알리지 않습니다.
- **누르면 그 방으로**: 알림을 탭하면 `/frontend/?agent=<id>`로 열리고, 앱이 이미 떠 있으면 그 방으로 바로 이동합니다.
- **VAPID 키**: `VAPID_PRIVATE_KEY`가 없으면 첫 실행 때 `data/vapid.json`에 키 쌍을 만들어 저장합니다(0600). Pi를 새로 설치해도 키 작업 없이 바로 켤 수 있습니다. 키가 깨져 있어도 채팅은 그대로 돌고, 알림 API만 503과 이유를 돌려줍니다.
- **아이폰 조건**: HTTPS로 열어야 하고, Safari의 **공유 → 홈 화면에 추가**로 설치한 뒤 그 아이콘에서 켜야 합니다. Safari 탭에서는 `PushManager`가 없어서 종을 누르면 그 안내만 뜹니다.
- **확인**: `curl -X POST -H "X-Relay-Token: $RELAY_TOKEN" https://herdr.example.com/api/push/test` — 구독한 모든 폰으로 테스트 알림을 보내고 `{"sent", "failed", "removed"}`를 돌려줍니다.

만료된 구독(앱 삭제·권한 철회)은 푸시 서비스가 404/410으로 답하는 순간 SQLite에서 지워집니다.

### iOS PWA 감각

웹앱이지만 홈 화면 앱처럼 동작하도록 다듬었습니다.

- **키보드**: `visualViewport`의 `resize`/`scroll`로 키보드가 덮는 높이(`--kb-inset`)를 계산해 입력 도크를 키보드 바로 위로 올리고, 대화 영역은 그만큼 아래를 비웁니다. `window.scrollY`는 0으로 고정합니다.
- **화면 전환**: 목록 ↔ 채팅을 `document.startViewTransition()`으로 바꿔 오른쪽에서 밀려 들어오고 오른쪽으로 빠지는 UIKit식 push/pop(0.32s)을 씁니다. `prefers-reduced-motion`이면 애니메이션 없이 즉시 전환합니다.
- **엣지 스와이프**: 화면 왼쪽 24pt 안에서 오른쪽으로 끌면 뒤의 목록이 드러나고, 1/3 이상 끌거나 빠르게 튕기면 목록으로 돌아갑니다.
- **당겨서 새로고침**: 목록 맨 위에서 아래로 당기면 iOS식 링 인디케이터가 차오르고, 임계값을 넘겨 놓으면 목록을 새로고침합니다.
- **길게 누르기**: 내비게이션·행·버튼에서는 텍스트 선택과 콜아웃을 막고(`-webkit-user-select: none`), 말풍선과 코드 블록, 입력창은 그대로 선택·복사할 수 있습니다.
- **즉시 반응**: 행·버튼은 누르는 순간 `:active` 피드백이 뜨고(전환 지연 없음), 프롬프트 전송과 승인/취소/중지도 응답을 기다리지 않고 먼저 화면에 반영한 뒤 실패하면 되돌립니다.

### 음성 입력 (받아쓰기)

입력창 오른쪽의 마이크 버튼은 브라우저의 음성 인식 엔진(`SpeechRecognition` / `webkitSpeechRecognition`)을 그대로 씁니다. 받은 음성을 중계기(Pi)나 연구실 서버로 보내지 않으므로, SSH/KVPN이 끊겨 있어도 받아쓰기는 됩니다.

- **동작**: 버튼을 누르면 듣기 시작(`.is-listening` — `systemRed` 점등 + 펄스 링) → 말하는 동안 중간 결과가 입력창에 실시간으로 바뀌고 → 말이 끝나면(`continuous = false`) 자동으로 멈춥니다. 말하는 도중에 한 번 더 누르면 그 자리에서 확정합니다.
- **기존 텍스트**: 입력창에 이미 치던 글이 있으면 공백 하나를 두고 뒤에 이어 붙습니다. 받아쓴 글도 일반 타이핑과 똑같이 `resizeInput()`을 거치므로 보내기 버튼이 자동으로 켜집니다.
- **오류 안내**: `not-allowed`(마이크 권한 거부), `no-speech`(음성 없음), `network`(인식 서버 연결 실패), `audio-capture`(마이크를 못 찾음)을 짧은 한국어 토스트로 알려 줍니다.
- **지원하지 않는 환경**: 엔진이 없거나 `start()`가 거부되면(인앱 WebView 등) “이 환경에서는 음성 인식을 지원하지 않습니다. 키보드 받아쓰기를 이용해 주세요.” 토스트만 띄우고 입력창은 그대로 둡니다. 이때는 키보드의 받아쓰기 키를 대신 쓰면 됩니다.

### 에이전트 말풍선의 마크다운

코딩 에이전트의 터미널 출력은 마크다운을 그대로 뱉습니다. 그래서 **에이전트 말풍선만** 의존성 없는 렌더러를 거칩니다(사용자 말풍선은 iMessage 파란 말풍선 그대로 플레인 텍스트).

- `## 제목` · `**굵게**` · `` `인라인 코드` `` · `- 목록` / `1. 목록` · `> 인용`
- ```` ```lang ```` 펜스: 언어 라벨 + `복사` 버튼 + `overflow-x` 가로 스크롤(SF Mono, 줄바꿈 없음)
- `| 표 |` + `|---|`: iOS 헤어라인 격자·옅은 헤더 배경의 카드, 가로 스크롤
- 렌더러는 **HTML을 해석하지 않습니다**. 모든 노드를 `textContent`로만 만들기 때문에 에이전트가 무엇을 출력하든 마크업이 될 수 없습니다.
- 터미널 fidelity: 펜스 안은 원본 그대로, 들여쓴 줄(디프 `- old line`, 서브 항목)은 목록으로 바꾸지 않고, 마크다운 블록은 빈 줄 뒤에서만 시작합니다. 그래서 셸 주석 `# ...`, 이어쓰기 `> ...`, 디프가 제목·인용·목록으로 오인되지 않습니다.

## 저장소 구조

```
herdr-relay/
├── README.md
├── .env.example                # 모든 환경변수 템플릿
├── .gitignore                  # .env, DB, 키 제외
├── backend/
│   ├── pyproject.toml          # 패키지/의존성
│   ├── requirements.txt        # Pi에 설치할 고정 버전
│   └── app/
│       ├── config.py           # 설정(+ SSH_HOSTS/서버 라벨 검증) + 불변 4-명령 allowlist + 셸 인용
│       ├── ssh_client.py       # 서버별 asyncssh 세션 풀/재연결 + 두 대짜리 MockHerdrTransport
│       ├── herdr.py            # herdr CLI 래퍼·JSON 파서·델타 계산
│       ├── db.py               # SQLite WAL: 스냅샷·메시지·이벤트·푸시 구독
│       ├── poller.py           # 활성 WebSocket이 있을 때만 폴링/브로드캐스트
│       ├── push.py             # VAPID 키·구독·Web Push 발송 + 5분 상태 감시
│       ├── main.py             # REST + WebSocket + PWA 정적 서빙
│       └── __main__.py         # `python -m app` 실행 진입점
├── frontend/                   # 빌드 없는 모바일 PWA
│   ├── index.html · app.js · styles.css
│   ├── manifest.json · sw.js · icon.svg
│   ├── apple-touch-icon.png · icon-180.png · icon-192.png · icon-512.png
├── infra/
│   ├── scripts/setup-pi.sh     # openconnect·vpn-slice·venv 설치
│   ├── scripts/test-kvpn.sh    # KVPN+SSH+herdr 단발 검증
│   ├── scripts/kvpn-connect.sh # systemd용 split-tunnel 실행 파일
│   ├── kvpn.env.example        # /etc/herdr-relay/kvpn.env 템플릿
│   └── systemd/
│       ├── kvpn-split.service
│       └── herdr-relay.service
├── pytest.ini                  # 테스트 경로/파이썬 경로
├── tests/                      # 155개 테스트 (Mock 모드, 네트워크 불필요)
│   ├── test_herdr_allowlist.py
│   ├── test_delta_sync.py
│   ├── test_multiserver.py     # 서버 라벨/ID/라우팅/캐시 보호
│   ├── test_push.py            # VAPID 키·구독 API·발송·410 정리·상태 감시
│   └── test_api_ws.py
└── docs/
    ├── architecture.png
    └── ui-*.png                # 실제 화면 캡처
```

## 빠른 시작 — 서버 없이 Mock 모드

Python 3.10+ 이면 노트북에서 전체 UI를 바로 볼 수 있습니다.

```bash
cd projects/herdr-relay
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt

cp .env.example .env
# .env 에서 RELAY_MODE=mock 로 바꾸거나, 아래처럼 환경변수로 실행
RELAY_MODE=mock .venv/bin/uvicorn --app-dir backend app.main:app --host 127.0.0.1 --port 8787
# 또는: cd backend && RELAY_MODE=mock ../.venv/bin/python -m app   (.env의 HOST/PORT 사용)
```

브라우저에서 <http://127.0.0.1:8787/frontend/> 를 엽니다. 가짜 서버 두 대(`gpu-node-01`, `gpu-node-02`)에 에이전트 6개가 뜹니다 — `builder`·`eval` 승인 대기, `reviewer`·`trainer` 작업 중, `docs` 완료(마크다운 표·코드 블록), 무명 셸 대기. 승인/취소/중지를 누르면 상태가 바뀌며 출력이 한 줄씩 흘러갑니다. 알림을 시험하려면 데스크톱 Chrome에서 종 아이콘을 켜고 `curl -X POST localhost:8787/api/push/test`를 보내면 됩니다(HTTPS나 localhost면 구독이 됩니다).

```bash
curl -s localhost:8787/api/health | python3 -m json.tool
```

## 라즈베리파이 5 설치

### 1) OS 준비

64비트 Raspberry Pi OS Lite 권장. 유선 LAN, 5V/5A PD 전원, 그리고 **고정 IP 또는 Tailscale** 중 하나를 준비합니다.

```bash
git clone <this-repo> ~/herdr-relay      # 또는 파일 복사
sudo bash ~/herdr-relay/infra/scripts/setup-pi.sh
```

`setup-pi.sh`가 설치하는 것: `openconnect`, `vpn-slice`, `python3-venv`, `sqlite3`, `iproute2`, `openssh-client`, 그리고 `~/herdr-relay/.venv`에 백엔드 의존성. ARM64에서 Ivanti 공식 리눅스 클라이언트는 동작하지 않지만 `openconnect --protocol=pulse`는 ARM64를 지원합니다.

### 2) 설정

```bash
cp ~/herdr-relay/.env.example ~/herdr-relay/.env
nano ~/herdr-relay/.env
```

핵심 값:

| 변수 | 설명 |
| --- | --- |
| `RELAY_MODE` | `ssh` (실서버) 또는 `mock` |
| `KVPN_HOST` / `KVPN_USER` | `kvpn.kaist.ac.kr`, KAIST 계정 |
| `LAB_SUBNETS` | 연구실 서버 대역만 터널링 (예: `10.10.0.0/16`) |
| `SSH_HOST` / `SSH_USER` / `SSH_PORT` | 서버 한 대일 때 접속 정보 |
| `SSH_HOSTS` | 서버 여러 대: `label=host[:port]` 쉼표 구분 (설정하면 `SSH_HOST`보다 우선) |
| `MOCK_SERVERS` | `RELAY_MODE=mock`일 때 가짜 서버 라벨 (기본 `gpu-node-01,gpu-node-02`) |
| `SSH_KEY_PATH` | Pi의 개인키 경로 (비밀번호 없는 키 권장) |
| `SSH_KNOWN_HOSTS` | 호스트 키 검증용 known_hosts (첫 테스트 후 반드시 설정) |
| `HERDR_BIN` | 보통 `herdr`. PATH에 없으면 절대경로(예: `/home/lab/.local/bin/herdr`). `~`는 셸에서 확장되지 않으므로 쓰지 않습니다 |
| `RELAY_TOKEN` | 터널로 노출할 때 켜는 공유 비밀값 |
| `NOTIFY_POLL_INTERVAL` | 알림 감시 주기(초, 기본 `300`). `0`이면 감시를 끕니다 |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | Web Push 키 쌍. 비워 두면 첫 실행 때 `data/vapid.json`에 자동 생성 |
| `VAPID_SUBJECT` | 푸시 서비스에 알려줄 연락처(`mailto:` 또는 `https:`). 비워 두면 `mailto:herdr-relay@localhost` |

KVPN 비밀번호는 `.env`가 아니라 root 전용 파일에 둡니다.

```bash
sudo install -d -m 0700 /etc/herdr-relay
sudo install -m 0600 ~/herdr-relay/infra/kvpn.env.example /etc/herdr-relay/kvpn.env
sudoedit /etc/herdr-relay/kvpn.env      # KVPN_PASSWORD 채우기
```

### 3) KVPN 스플릿 터널 검증

단발 스크립트가 `openconnect → vpn-slice → ssh → herdr agent list`를 한 번에 확인합니다.

```bash
sudo bash ~/herdr-relay/infra/scripts/test-kvpn.sh
```

성공하면 `herdr agent list`의 JSON이 그대로 출력됩니다. 여기서 막히면 systemd를 켜기 전에 아래를 확인하세요.

- **2차 인증/인증서**: KVPN이 OTP나 인증서를 요구하면 `--non-interactive`로는 붙지 않습니다. `openconnect --protocol=pulse --user=<id> https://kvpn.kaist.ac.kr`로 대화형 접속해 요구사항을 확인하고, 인증서 기반이면 `--certificate`/`--sslkey`, OTP면 `--token-mode` 옵션을 `kvpn-connect.sh`에 추가합니다.
- **서브넷**: `LAB_SUBNETS`가 연구실 서버 대역과 다르면 `ip route get <SSH_HOST>`가 터널을 가리키지 않습니다.
- **DNS**: 서버를 호스트명으로 접속한다면 `vpn-slice`의 `--dns` 옵션이나 `/etc/hosts` 고정을 사용합니다.

### 4) systemd

```bash
sudo cp ~/herdr-relay/infra/systemd/kvpn-split.service /etc/systemd/system/
sudo cp ~/herdr-relay/infra/systemd/herdr-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kvpn-split.service
sudo systemctl enable --now herdr-relay.service
systemctl status herdr-relay kvpn-split --no-pager
journalctl -u herdr-relay -f
```

`herdr-relay.service`는 `127.0.0.1:8787`에만 바인딩하고(uvicorn 워커는 1개 — SQLite와 단일 SSH 세션을 공유하므로 `--workers`를 늘리지 마세요), `data/`만 쓰기 가능하게 두는 하드닝이 들어 있습니다. 서비스 사용자(`pi`)와 경로가 다르면 유닛의 `User`, `WorkingDirectory`, `ExecStart`, `ReadWritePaths`를 수정하세요.

### 5) 아이폰에서 접속

**Tailscale (가장 간단)**

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

아이폰에 Tailscale 앱을 설치하고 같은 계정으로 로그인한 뒤 `http://<pi-tailscale-ip>:8787/frontend/`를 엽니다. 사설망이라 HTTPS 인증서는 없지만, PWA 설치는 Safari의 **공유 → 홈 화면에 추가**로 됩니다. (iOS는 HTTP에서도 standalone 실행은 허용하지만, service worker와 **Web Push는 보안 컨텍스트가 필요해 HTTPS에서만 동작합니다.** 알림을 쓰려면 아래 Cloudflare Tunnel 경로를 쓰세요.)

**Cloudflare Tunnel + Access (HTTPS, 외부에서도)**

```bash
# Pi (arm64)
curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64.deb -o cloudflared.deb
sudo dpkg -i cloudflared.deb
cloudflared tunnel login
cloudflared tunnel create herdr-relay
# ~/.cloudflared/config.yml
#   tunnel: <id>
#   credentials-file: /home/pi/.cloudflared/<id>.json
#   ingress:
#     - hostname: herdr.example.com
#       service: http://127.0.0.1:8787
#     - service: http_status:404
cloudflared tunnel route dns herdr-relay herdr.example.com
sudo cloudflared service install
```

Cloudflare Access 정책으로 본인 이메일만 허용하고, `.env`의 `RELAY_TOKEN`도 함께 켜세요. 토큰을 켜면 `/api`는 `X-Relay-Token`(또는 `?token=`)이, WebSocket은 `?token=`이 필요합니다.

```bash
# 예: 토큰이 있을 때
curl -H "X-Relay-Token: $RELAY_TOKEN" https://herdr.example.com/api/health
```

PWA는 URL에 `?token=...`을 한 번 붙여 열면 localStorage에 저장하고 이후 요청에 자동으로 실어 보냅니다.

**알림 켜기 (아이폰)**

1. 위 HTTPS 주소를 Safari로 연다.
2. **공유 → 홈 화면에 추가**로 설치하고, 홈 화면의 **HERDR** 아이콘으로 다시 연다(탭에서는 `PushManager`가 없습니다).
3. 목록 우상단 **종 아이콘** → 알림 허용.
4. `POST /api/push/test`로 테스트 알림을 받아 확인한다.

구독은 `data/herdr-relay.db` 옆 테이블에 저장되고, 폰을 바꾸거나 앱을 지우면 다음 발송의 404/410에서 자동으로 정리됩니다.

## 서버가 여러 대일 때

한 중계기가 여러 연구실 서버를 동시에 볼 수 있습니다. 라벨과 호스트를 적으면 서버별로 SSH 세션을 하나씩 유지합니다.

```dotenv
SSH_HOSTS=gpu-node-01=10.10.1.5,gpu-node-02=10.10.1.6:2222
```

- 라벨은 폰에 그대로 뜨며 `A-Za-z0-9._-`(32자 이내)만 허용합니다. 호스트도 같은 규칙으로 검증해 `.env` 오타가 셸로 가지 않습니다.
- 목록은 **확인 필요 → 서버별 섹션** 순서로 묶이고, 채팅 상단에는 `gpu-node-01 · codex · 완료`가 표시됩니다.
- **에이전트 id**: 서버가 한 대면 지금까지처럼 herdr 이름 그대로(`reviewer`)이고, 두 대 이상이면 DB 기본키·채팅 URL이 겹치지 않도록 `서버:이름`(`gpu-node-02:reviewer`)이 됩니다. `read`/`prompt`/`send-keys`에 실제로 나가는 값은 캐시가 들고 있는 herdr 이름(`reviewer`)이고, 그 명령은 해당 서버의 세션으로만 보냅니다.
- 한 서버가 응답하지 않아도 나머지 서버 목록은 그대로 뜨고, 응답 없는 서버의 방은 캐시에서 지우지 않습니다(다시 붙으면 이어짐). 모든 서버가 실패할 때만 오류입니다.
- 기존 단일 서버 캐시(`schema_version=1`)는 SQLite에 `server` 열을 더하는 방식으로 그 자리에서 마이그레이션됩니다.

## herdr CLI가 필요한 것

이 중계기는 `herdr` CLI의 다음 네 명령만 사용합니다.

```bash
herdr agent list
herdr agent read <name|w1:p2> --source recent-unwrapped --lines 200
herdr agent prompt <name|w1:p2> "<text>"
herdr agent send-keys <name|w1:p2> enter|esc|ctrl+c
```

- `herdr agent list`의 JSON은 `{"result":{"agents":[{...}]}}` 형태이며, `name`이 없는 에이전트는 `pane_id`(예: `w1:p2`)로 식별합니다. 이 중계기도 같은 규칙을 씁니다.
- SSH 사용자는 **herdr 서버를 실행 중인 사용자와 같아야** 합니다. herdr는 사용자별 로컬 소켓을 사용합니다.
- **herdr vs hc**: herdr.dev의 새 앱은 `herdr-core`/`hc` 계열 CLI를 함께 제공합니다. 연구실에 `herdr` 대신 `hc`만 있다면 서버에서 `hc agent list`가 같은 JSON을 내는지 먼저 확인하세요. 같다면 `.env`의 `HERDR_BIN=hc`로 바꾸면 되고, 명령 체계가 다르면 이 저장소의 `config.py`/`herdr.py` 네 명령 부분만 맞춰 주면 됩니다. (현재 코드는 `herdr` CLI 기준으로 검증되어 있습니다.)
- `herdr prompt`는 에이전트가 이미 `blocked`이면 `agent_blocked`를 돌려주고 입력을 보내지 않습니다. 이때 UI는 409를 받아 “승인/취소를 먼저 누르세요”를 표시합니다.

## API

| Method | Path | 설명 |
| --- | --- | --- |
| GET | `/api/health` | 모드, DB(WAL) 상태, 폴러 카운터, allowlist. `?probe=1`이면 실제 `herdr` 왕복까지 확인 |
| GET | `/api/agents` | 캐시된 에이전트 목록(blocked 우선, 각 행에 `server`). `?refresh=true`면 herdr 재조회 |
| POST | `/api/refresh` | 목록 강제 갱신 |
| GET | `/api/agents/{id}/messages?limit=200&before_id=` | SQLite 히스토리(오래된→새 순) |
| POST | `/api/agents/{id}/prompt` | `{"text":"..."}` → `herdr agent prompt` |
| POST | `/api/agents/{id}/keys` | `{"key":"approve\|cancel\|stop"}` → `herdr agent send-keys` |
| GET | `/api/push/vapid-public-key` | 브라우저 구독에 쓰는 VAPID 공개키 `{"public_key"}` |
| POST | `/api/push/subscribe` | `{"endpoint","keys":{"p256dh","auth"}}` 구독 저장(같은 endpoint는 갱신) |
| POST | `/api/push/unsubscribe` | `{"endpoint"}` 구독 삭제 |
| POST | `/api/push/test` | 구독한 모든 기기로 테스트 알림, `{"total","sent","failed","removed"}` |
| WS | `/ws/agents` | 접속 즉시 `{"type":"agents"}`, 상태 변화 시 갱신 |
| WS | `/ws/agents/{id}` | 접속 즉시 `{"type":"history"}`, 이후 `message` · `agent` · `error` |

WebSocket 프레임은 모두 JSON이고, 클라이언트가 `"ping"`을 보내면 `{"type":"pong"}`이 돌아옵니다. 25초마다 핑을 보내면 중간 NAT/프록시가 유휴 연결을 끊지 않습니다.

## 보안 모델

- **명령은 4개뿐**: `list`, `read`, `prompt`, `send-keys`. 이 집합은 `config.py`의 `frozenset`으로 고정되어 있고 환경변수로 늘릴 수 없습니다. 셸 실행 경로 자체가 없습니다.
- **모든 인자는 `shlex.quote`**: 에이전트 이름/텍스트에 `$(...)`, `;`, 백틱, 공백이 들어와도 원격에서는 하나의 argv로만 전달됩니다.
- **타깃 검증**: `[a-z][a-z0-9_-]{0,31}` 또는 `w1:p2` 형식만 허용합니다. 셸로 나가는 값은 캐시가 가진 herdr 이름이고, API가 받은 복합 id(`서버:이름`)를 그대로 셸에 넘기지 않습니다.
- **서버 설정 검증**: `SSH_HOSTS`의 라벨·호스트는 시작 시점에 정규식으로 검사합니다. 라벨은 `[A-Za-z0-9][A-Za-z0-9._-]{0,31}`, 호스트는 공백·세미콜론·달러·백틱을 허용하지 않습니다.
- **키 검증**: `enter`, `esc`, `ctrl+c`만 허용합니다.
- **SSH**: 키 기반 인증 권장. 첫 테스트 뒤 `SSH_KNOWN_HOSTS`를 설정해 호스트 키를 고정하세요. (미설정 시 편의를 위해 검증을 끕니다 — 신뢰할 수 있는 망에서만.)
- **노출**: 기본 바인딩은 `127.0.0.1`. 외부 노출은 Tailscale 또는 Cloudflare Access 뒤에서만 하고, `RELAY_TOKEN`을 함께 켜세요.
- **비밀값 분리**: `.env`(환경변수)와 `/etc/herdr-relay/kvpn.env`(KVPN 비밀번호)는 `.gitignore`로 제외되고, systemd 유닛은 root 전용 파일을 읽습니다.
- **알림 범위**: 알림 감시도 `herdr agent list`만 부릅니다. 저장하는 것은 브라우저가 준 구독 정보(endpoint·공개키)뿐이고, VAPID 개인키는 `data/vapid.json`(0600, `data/`는 gitignore)에만 있으며 응답으로 나가지 않습니다. 공개키만 `/api/push/vapid-public-key`로 내보내고, 이 API도 `RELAY_TOKEN`을 요구합니다.

## 문제 해결

| 증상 | 확인 |
| --- | --- |
| `/api/health`는 200인데 에이전트가 없음 | `journalctl -u herdr-relay -n 50`; `poller.last_error` 확인. SSH 사용자가 herdr 서버 사용자와 같은지 |
| `herdr: command not found` | 연구실 서버에서 `command -v herdr`; PATH가 비대화형 SSH에 없으면 `HERDR_BIN=/home/<user>/.local/bin/herdr`처럼 절대경로 |
| 승인 버튼을 눌러도 반응 없음 | 에이전트가 정말 `blocked`인지 `herdr agent read --source visible`로 확인. `send-keys`는 herdr가 키를 검증하므로 실패 시 502와 코드가 옵니다 |
| KVPN이 30초마다 재시작 | `journalctl -u kvpn-split -f`; 2차 인증/인증서 요구 여부, `LAB_SUBNETS` 오타 |
| 폰에서 WebSocket이 자꾸 끊김 | HTTPS/WSS인지, 리버스 프록시가 업그레이드를 허용하는지, `RELAY_TOKEN`이 WS URL에 붙었는지 |
| 히스토리가 두 번 보임 | `dedupe_key`와 델타 계산이 막지만, DB 파일을 지우지 않고 서버를 재시작하면 이어집니다. `data/herdr-relay.db*`를 지우면 새로 시작 |

## 테스트

```bash
cd projects/herdr-relay
.venv/bin/python -m pytest -v
```

- `test_herdr_allowlist.py` — 허용된 4개 명령만 통과, 셸 인젝션/타깃/키 거부, SSH 명령 조립, 끊김 후 재연결
- `test_delta_sync.py` — WAL 모드, 델타 병합(중복 없음), 롤링 윈도우, 페이지네이션, 재시작 후 유지
- `test_multiserver.py` — `SSH_HOSTS` 파싱/거부, 단일 서버 하위호환 id, 서버별 라우팅, 동명 에이전트 분리, 응답 없는 서버 캐시 보존, 스키마 마이그레이션, mock 마크다운 픽스처
- `test_push.py` — VAPID 자동 생성/환경 우선/불일치 거부, 구독 API와 토큰 보호, 테스트 발송·410 정리, 전이 감지와 중복 억제, 감시 주기/`0` 비활성, 프론트엔드 훅
- `test_api_ws.py` — Mock 모드 REST/WebSocket, 프롬프트·승인·취소·중지, 히스토리, 정적 파일, 토큰 보호, **클라이언트가 없을 때 온디맨드 폴링 0회**

모든 테스트는 `RELAY_MODE=mock`으로 돌며 네트워크·연구실 서버가 필요 없습니다.

## 한계와 다음 단계

- 지금은 **방 하나를 보는 동안 그 방만** 폴링합니다. 여러 방을 동시에 열어두는 UI는 없습니다(서버는 여러 room WebSocket을 이미 지원).
- 알림은 **상태 전이만** 알립니다. 5분 사이에 지나가 버린 짧은 변화나 새로 생긴 에이전트가 바로 `blocked`인 경우는 다음 전이까지 기다립니다. 주기를 짧게 하고 싶으면 `NOTIFY_POLL_INTERVAL`을 줄이되 서버 부하를 봐야 합니다.
- Web Push는 HTTPS + 홈 화면 PWA에서만 동작합니다(iOS 16.4+). Tailscale의 HTTP 주소로는 채팅은 되지만 알림은 켜지지 않습니다.
- herdr의 `--wait` 옵션은 쓰지 않습니다. 폴링이 상태를 따라가므로 요청이 오래 붙잡히지 않습니다.
- 터미널 화면은 `recent-unwrapped` 윈도우의 **추가분(delta)** 으로 저장합니다. 에이전트 TUI가 화면을 크게 다시 그리면 같은 줄이 한 번 더 보일 수 있습니다(대화 기록 손실은 없음).
- 라즈베리파이 5에서 `asyncssh`는 ARM64 휠로 설치됩니다. 휠이 없으면 `pip`가 빌드 툴체인을 요구할 수 있습니다(`build-essential`, `libssl-dev`).

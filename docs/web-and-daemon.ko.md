<p><a href="./web-and-daemon.md">English</a> · <strong>한국어</strong> · <a href="../README.ko.md">README로 돌아가기</a></p>

# 웹 UI와 데몬 운영

`hc-commander`는 상태 조회와 터미널 변경 경로를 분리합니다. 백그라운드 데몬이 `herdr-core`(`hc`)로 가는 큐 기반 쓰기 작업을 전담하고, `hcc-web`은 `state.db`를 읽기 전용으로 조회하면서 토큰 인증을 통과한 요청만 `operator_commands` 테이블에 적재합니다.

## 백그라운드 데몬 (`hcc daemon run`)

디버깅을 위해 1회만 실행하거나, 상시 감독 루프를 포그라운드로 실행할 수 있습니다.

```sh
hcc daemon run --once
hcc daemon run --poll-interval 2.0
```

`run_daemon_loop`의 동작 순서는 다음과 같습니다.

1. `~/.local/state/hc-commander/daemon.lock`에 배타적 논블로킹 `flock`을 잡아 같은 상태 디렉토리에서 데몬이 중복 실행되지 않게 막습니다.
2. `events.subscribe`(`docs=["hcc.*"]`) 백그라운드 스레드를 지수 백오프(`0.5s`~`10s`)로 유지해 문서 변경 시 즉시 루프를 깨우고, `--poll-interval`(기본 `2.0s`) 폴백 폴링을 병행합니다.
3. 매 사이클(`run_daemon_once`)마다 다음을 수행합니다.
   - `meta` 테이블에 `daemon_heartbeat_at`을 갱신합니다.
   - `operator_commands`의 `pending` 행(`send`, `keys`, `pause`, `resume`, `decision_accept`, `decision_reply`, `decision_resolve`)을 꺼내 처리합니다. `send`, `keys`, `decision_accept`, `decision_reply`를 실행하기 전에는 `expected_group`이 현재 터미널 그룹과 일치하는지 확인하고 fail-closed `PolicyGuard`를 통과시킵니다.
   - `interval_seconds` 주기가 지난 `Watcher` 플러그인을 실행해 `spawn`, `send`, `notify`, `decision` 인텐트를 처리합니다.
   - `auto_decide_enabled = "1"`이고 `watch_only != "1"`이면 `core.decide_interval_seconds`(기본 `600초`) 주기로 `run_decide_cycle`을 실행합니다.
4. `SIGTERM`, `SIGINT`를 받아 깔끔하게 종료합니다(systemd `SuccessExitStatus=143`).

## `systemd --user`로 상시 운영하기

저장소의 `scripts/setup-systemd.sh`와 `scripts/service-ctl.sh`를 감싼 `just` 명령으로 두 서비스를 관리합니다.

```sh
just setup     # hc-commander-daemon.service, hc-commander-web.service 등록
just up        # 두 서비스 시작
just status    # systemctl --user status 확인
just logs      # 최근 journalctl 로그 확인
just restart   # 두 서비스 재시작
just down      # 두 서비스 중지
```

`hc-commander-daemon.service`는 `~/.config/hc-commander/daemon.env` 파일이 있으면 `EnvironmentFile`로 읽어옵니다. 데몬에만 `HCC_CONFIG_PATH`나 `HC_SESSION`을 넘기고 싶을 때 이 파일을 사용하면 됩니다.

systemd 웹 서비스의 바인드 주소나 포트를 바꾸려면 다음과 같이 등록합니다(`HOST`/`PORT`를 생략하면 `just setup`이 `config.toml`의 `[web].host`, `[web].port`를 자동으로 읽습니다).

```sh
HOST=127.0.0.1,192.168.4.2 PORT=8776 just setup
just restart
```

## 웹 대시보드 (`hcc-web`)

`just serve`, `hcc web`, 또는 `hcc-web`으로 서버를 직접 실행할 수 있습니다(`--host 127.0.0.1,192.168.4.2`처럼 콤마로 여러 주소를 넘기면 하나의 컨텍스트를 공유해 루프백 Tailscale Serve와 사내 LAN을 같은 포트에서 충돌 없이 동시에 열 수 있습니다).

```sh
just serve                     # http://0.0.0.0:8776/ (HOST/PORT로 변경)
hcc web --host 127.0.0.1,192.168.4.2 --port 8776
```

주요 동작 특징:

- **테마**: OS의 `prefers-color-scheme` 설정과 무관하게 기본은 라이트 테마로 열리며, Atom One Dark(`#282c34`, `data-theme="dark"`) 다크 모드를 선택할 수 있습니다.
- **모바일 퍼스트 PWA 및 VAPID 웹 푸시**: `/manifest.webmanifest`와 `/sw.js`를 통해 iOS/Android 홈 화면에 설치할 수 있으며, 모바일 카드 레이아웃, 하단 고정 내비게이션 바, RFC 8291/8292 VAPID 웹 푸시(`~/.config/hc-commander/vapid.json`, `HCC_VAPID_PATH`로 변경)로 화면 잠금 상태에서도 에스컬레이션/정책 차단 알림을 받을 수 있습니다.
- **실시간 SSE**: `/api/events`(`text/event-stream`)로 화면에 보이는 `state.db` 변경과 `herdr-core` 터미널 이벤트를 받습니다. 데몬 heartbeat만으로는 화면을 다시 그리지 않습니다.
- **View와 Control**: 터미널 드로어에는 두 모드가 있습니다. **View**는 출력을 읽는 화면이며, 여기서 보내는 글과 키는 데몬 큐와 정책 가드를 거칩니다. **Control**은 `hc attach`(`/api/terminals/{key}/ws`, 내장 `xterm.js`)로 터미널에 직접 입력하므로 가드가 적용되지 않습니다. 로그인이 필요하고, 접속마다 `pty_attach` 감사 로그를 남깁니다. Control을 열어도 터미널의 실제 크기는 그대로이고, **Fit to window**를 누를 때만 접속한 모두의 크기가 바뀝니다.
- **같은 Origin만 쓰기 허용**: `POST` 경로와 Control WebSocket은 다른 사이트의 페이지에서 온 요청을 거부합니다(`CROSS_ORIGIN`). `curl`처럼 `Origin` 헤더가 없는 클라이언트는 토큰으로 계속 쓸 수 있습니다.
- **파일·이미지 첨부**: `/api/terminals/{key}/put`(`terminal.put`)을 통해 모바일 스크린샷이나 파일을 터미널 옆에 업로드하고 선택적으로 가드 검사를 거친 프롬프트를 함께 전송할 수 있습니다.
- **읽기 전용 스냅샷**: 상태 요약, 터미널, Decision, 명령 큐, 감사 로그, 플러그인 정보는 모두 `state.db`를 `mode=ro`로 열어 조회합니다.
- **터미널 제어**: 터미널 화면과 스크롤백(`/api/terminals/{key}/screen`)을 보고, 텍스트·키 입력, 인터럽트, `CloseGate` 기반 종료, 새 터미널 생성(`spawn`), 자동 결정 모드 전환, 일시정지·재개·대기 중인 명령 취소·Sticky Decision 승인을 처리할 수 있습니다.
- **OpenAPI 및 Scalar UI**: `/api-docs`에서 대화형 API 문서를 보고, `/openapi.json`에서 OpenAPI 3.1.0 스펙을 받을 수 있습니다.

## 인증 (쓰기 토큰 및 선택적 Tailscale Serve 인증)

대시보드 조회와 헬스 체크가 바로 동작하도록 읽기 라우트는 인증 없이 열려 있습니다. 반면 `/api/auth/login`, `/api/auth/logout`을 제외한 모든 `POST` 변경 라우트는 아래 중 하나가 필요합니다.

- `Authorization: Bearer <token>` 헤더
- `POST /api/auth/login`이 발급하는 `HttpOnly; SameSite=Lax` HMAC-SHA256 쿠키(`hcc_session`)
- **선택적 Tailscale 신원 인증** (`[web].tailscale_auth = true` 또는 `--tailscale-auth`): 연결 피어 IP가 `[web].trusted_proxy_ips`(기본값 `127.0.0.1`, `::1`)에 속하고 `Tailscale-User-Login` 헤더가 `[web].tailscale_allowed_users`(미지정 시 로컬 `tailscale status --self` 소유자 계정으로 제한, 확인 불가 시 fail-closed 거부)와 일치할 때 인증됩니다. `hcc-web`을 `0.0.0.0`에 바인드할 때는 LAN 클라이언트가 헤더를 위조하지 못하도록 `tailscale serve`가 루프백(`http://127.0.0.1:<port>`)으로 프록시하게 설정하세요.

`hcc-web`은 시작 시 `~/.config/hc-commander/web-token`(`HCC_WEB_TOKEN_PATH` 또는 `--token-path`로 변경 가능)에 `0600` 권한의 토큰을 읽거나 새로 만듭니다. 서버 호스트에서 다음 명령으로 토큰을 확인하세요.

```sh
cat ~/.config/hc-commander/web-token
```

## REST API 라우트

| 메서드 | 경로 | 인증 | 설명 |
| --- | --- | --- | --- |
| `GET` | `/` | 공개 | 웹 상태 UI (PWA) |
| `GET` | `/manifest.webmanifest` | 공개 | PWA 웹 앱 매니페스트 |
| `GET` | `/sw.js` | 공개 | PWA 서비스 워커 |
| `GET` | `/api-docs` | 공개 | Scalar OpenAPI 문서 UI |
| `GET` | `/openapi.json` | 공개 | OpenAPI 3.1.0 JSON 스펙 |
| `GET` | `/healthz` | 공개 | 서버 헬스 체크 (`{ "ok": true, "version": ... }`) |
| `GET` | `/api/events` | 공개 | 실시간 SSE 이벤트 스트림 (`connected`, `change`) |
| `GET` | `/api/status` | 공개 | 데몬, `hc` 코어, 상태 요약 카운트 |
| `GET` | `/api/launchers` | 공개 | `spawn` UI용 인터랙티브 런처 목록 |
| `GET` | `/api/terminals` | 공개 | 상태 오버레이와 플러그인 배지가 포함된 살아있는 터미널 목록 |
| `GET` | `/api/terminals/{key}/screen` | 공개 | 현재 터미널 화면과 스크롤백 (`?lines=120`) |
| `GET` | `/api/terminals/{key}/ws` | 인증 (`observe=1` 공개) | `hc attach` 기반 Control WebSocket (같은 Origin만 허용) |
| `GET` | `/api/push/vapid-public-key` | 공개 | VAPID 공개 키 및 구독 수 조회 |
| `POST` | `/api/push/subscribe` | 인증 | 브라우저 Web Push 구독 등록 |
| `POST` | `/api/push/unsubscribe` | 인증 | 브라우저 Web Push 구독 해지 |
| `POST` | `/api/push/test` | 인증 | 등록된 브라우저에 테스트 Web Push 전송 |
| `GET` | `/api/decisions` | 공개 | Sticky Decision 목록 (`?status=open\|resolved\|dismissed\|all`) |
| `GET` | `/api/commands` | 공개 | `operator_commands` 큐 목록 (`?status=...`) |
| `GET` | `/api/audit` | 공개 | 최근 감사 로그 목록 |
| `GET` | `/api/plugins` | 공개 | 로드된 플러그인과 진단 정보 |
| `GET` | `/api/auth/status` | 공개 | 현재 인증 상태, 인증 방식, 토큰 확인 힌트 |
| `POST` | `/api/auth/login` | 공개 | `{ "token": "..." }` 검증 후 `hcc_session` 쿠키 발급 |
| `POST` | `/api/auth/logout` | 공개 | `hcc_session` 쿠키 삭제 |
| `POST` | `/api/auto/mode` | 인증 | 데몬 자동 결정 모드 변경 큐 적재 (`auto\|watch_only\|off`) |
| `POST` | `/api/terminals/spawn` | 인증 | 새 관리 터미널 생성(`spawn`) 큐 적재 |
| `POST` | `/api/decisions/{id}/act` | 인증 | `accept_recommended`(`reply_prompt` 전송), `custom_reply`, `resolve_only` 명령 큐 적재 |
| `POST` | `/api/terminals/{key}/send` | 인증 | 텍스트 전송 큐 적재 (`{ "text": "...", "expected_group": ..., "force": false }`) |
| `POST` | `/api/terminals/{key}/keys` | 인증 | 1~20개 키 이름 입력 큐 적재 (`{ "keys": ["enter"], "delay_ms": 50, "if_status": "blocked" }`) |
| `POST` | `/api/terminals/{key}/put` | 인증 | `terminal.put` 파일 업로드 및 선택적 프롬프트 전송 큐 적재 |
| `POST` | `/api/terminals/{key}/pause` | 인증 | 터미널 일시정지 큐 적재 (`{ "reason": "..." }`) |
| `POST` | `/api/terminals/{key}/resume` | 인증 | 터미널 재개 및 서킷 브레이커 초기화 큐 적재 |
| `POST` | `/api/terminals/{key}/interrupt` | 인증 | `PolicyGuard` 검증 후 터미널 인터럽트 큐 적재 |
| `POST` | `/api/terminals/{key}/close` | 인증 | `CloseGate` 검증 후 터미널 종료 큐 적재 |
| `POST` | `/api/commands/{id}/cancel` | 인증 | `pending` 상태 명령 취소 |

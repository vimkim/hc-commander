<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="herdr-core용 오케스트레이션 CLI, 백그라운드 데몬, 웹 상태 UI, 플러그인 호스트 hc-commander">
  </picture>
</p>

<p align="center"><a href="./README.md">English</a> · <strong>한국어</strong></p>

<p align="center"><a href="https://vimkim.github.io/hc-commander/">라이브 데모 구경하기</a>: 실제 웹 UI를 가짜 데이터로 보여줍니다. 설치는 필요 없습니다.</p>

`hc-commander`(`hcc`, `hcc-web`)는 `herdr-core`(`hc`) 위에서 동작하는 오케스트레이션 CLI, 백그라운드 감독 데몬, 읽기 전용 웹 상태 UI, 플러그인 호스트입니다. `hc`가 유닉스 소켓으로 개별 에이전트 터미널(`claude`, `codex`, `pi`, `agy`, `shell`)을 띄우고 입출력을 다룬다면, `hc-commander`는 그룹 중복 실행 방지, fail-closed 안전 가드, 0-토큰 변화량 점검, 백그라운드 자동 결정, 사람 개입용 Decision 큐를 제공합니다.

## 동작 구조

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="CLI, hcc-web, SQLite state.db, hcc daemon, Triage and Auto-Decider, PolicyGuard and CloseGate, Plugin Host v1, herdr-core 흐름을 보여주는 아키텍처 다이어그램">
  </picture>
</p>

사용자나 상위 에이전트는 `hcc` CLI로 터미널을 직접 지휘하거나, `hcc-web`에서 상태를 확인하고 SQLite `state.db`의 `operator_commands` 테이블에 명령을 적재합니다. 직접 전송, 데몬 큐 전송, 자동 결정기의 응답은 모두 fail-closed `PolicyGuard` 검증(종료 시에는 `CloseGate` 검증)을 거친 뒤에만 `herdr-core`(`hc`)로 전달됩니다. 마지막 커서 이후 터미널 상태, 턴, 시그널, 정책에 변화가 없으면 `digest`와 `check`는 LLM을 호출하지 않고 즉시 종료합니다.

| 핵심 개념 | 역할 |
| --- | --- |
| 그룹과 역할 (`hcc.group`, `hcc.role`) | `hcc spawn --group <이름>`으로 라벨을 붙이며, 기본값 `--on-existing fail`로 같은 작업 터미널의 중복 생성을 막습니다. |
| 주의 우선순위 (Attention rank) | `hcc status`는 `blocked`, `error`, `first_message_unsent`를 맨 위에 두고 `done`, `idle`, `working`, `unreported`, `finished` 순으로 정렬합니다. |
| 2단계 커서 (`digest` / `check`) | `state.db`에 스냅샷 커서를 기록해, 바뀐 터미널이나 주의 대상이 있을 때만 1-shot LLM 브리핑을 실행합니다. |
| 자동 결정기와 서킷 브레이커 | 데몬이 600초마다 유휴 터미널을 점검해 단순 응답은 자동 전송하고, 연속 5회 자동 전송 시 서킷 브레이커로 일시정지합니다. 에스컬레이션은 Sticky Decision으로 남깁니다. |
| 웹 UI와 명령 큐 | `hcc-web`은 `state.db`를 읽기 전용으로 조회하며, `0600` 토큰 로그인 후 변경 요청을 `operator_commands`에 넣어 데몬이 안전하게 실행하도록 넘깁니다. |

## 빠른 시작

Python 3.11+, [`uv`](https://docs.astral.sh/uv/), 실행 중인 `herdr-core` 세션(`hc server status`)이 필요합니다. LLM 요약을 쓰는 `hcc check`와 `hcc auto`는 `PATH`에 `claude`, `codex`, `agy` 중 하나가 있어야 동작합니다.

```sh
uv sync
uv run hcc config init
uv run hcc auto doctor
uv run hcc status
```

`systemd --user`로 백그라운드 데몬과 웹 UI를 띄우거나, 에이전트 스킬을 설치하거나, `just` 레시피를 골라 실행하려면 아래 명령을 씁니다.

```sh
just install-skills
just setup && just up
just status
just --choose
```

포트 기본값은 실행 방식에 따라 다릅니다. `just serve`와 `just setup`은 `http://0.0.0.0:8776/`(`PORT`로 변경)으로 띄우고, `hcc web`이나 `hcc-web`을 직접 실행하면 `config.toml`의 `[web].port`(기본 `8779`, `--port`로 변경)를 사용합니다.

## 주요 사용 시나리오

### 1. 직접(또는 상위 에이전트로) 터미널 지휘하기

그룹 단위로 터미널을 생성하고, 주의 순서를 확인한 뒤 `idle` 상태일 때만 가드를 거쳐 후속 지시를 보냅니다. 작업이 끝나면 인수인계 노트를 남기고 `CloseGate`를 통과해 정리합니다.

```sh
hcc spawn --group auth-fix --cwd /path/to/repo --launcher claude \
  --prompt "Run unit tests and summarize failures."
hcc status --managed
hcc find --group auth-fix
hcc read <target> --lines 60
hcc send <target> --text "Apply the fix and re-run tests." --if idle
hcc keys <target> down enter --if blocked --delay-ms 50
hcc wait <target> --timeout 180
hcc handoff write --summary "auth-fix tests passing" --next "Open PR"
hcc close <target>
```

### 2. 토큰을 아끼는 변화량 점검

터미널이 많을 때 화면을 일일이 열지 않고, 직전 커서 이후 달라진 내용만 추려 확인합니다. 변화가 없으면 LLM을 부르지 않습니다.

```sh
hcc digest --since-last
hcc check
hcc check --dry-run --no-advance
```

### 3. 백그라운드 상시 감독과 Decision 처리

주기적 1-shot 자동 결정기를 켜거나, LLM 호출 없이 명령 큐와 `Watcher` 플러그인만 돌릴 수 있습니다(`--watch-only`). `hcc auto off`는 주기적 LLM 자동 결정만 끄며, 데몬이 떠 있는 동안 `operator_commands` 큐와 `Watcher`는 계속 동작합니다.

```sh
hcc auto on
hcc auto on --watch-only
hcc auto decide --dry-run
hcc decision list --status open
hcc decision act 12 --action accept
hcc auto pause <target> --reason "manual debugging"
hcc auto resume <target>
```

웹 UI(`/`)나 API 문서(`/api-docs`)에서 터미널 입력이나 Decision 승인을 실행하려면 호스트의 `~/.config/hc-commander/web-token`(`HCC_WEB_TOKEN_PATH`로 변경 가능) 값으로 로그인해야 합니다.

### 4. 정책 설정과 플러그인 확장

`~/.config/hc-commander/config.toml`에서 정책 파일, 커스텀 LLM 런처, 웹훅/명령/데스크톱 알림을 설정하거나, `PLUGIN_API_VERSION = 1` 파이썬 플러그인을 연결해 동작을 검증합니다.

```sh
hcc config show
hcc plugin list
hcc plugin doctor
hcc plugin signals
```

## 명령어 요약

모든 명령에 `--json`을 주면 `{ "ok": true, "schema_version": 1, "data": ... }` 형식으로 출력하고, `status`와 `find`에 `--plain`을 주면 탭 구분 행으로 출력합니다. 기본 `hc` 외의 소켓을 쓰려면 `--session`이나 `--socket`을 지정합니다.

| 명령어 | 용도 |
| --- | --- |
| `hcc status` | 주의 우선순위 순으로 살아있는 터미널과 플러그인 시그널 조회 |
| `hcc find` | `--group`, `--role`, `--cwd`, `--label key=value` 조건으로 터미널 검색 |
| `hcc spawn` | 중복 방지와 `max_session_agents` 상한을 적용해 `hcc.*` 라벨 터미널 실행 |
| `hcc send` | `PolicyGuard` 검증 후 직접 전송 또는 `--via-daemon`으로 큐 적재 |
| `hcc keys` | `PolicyGuard` 검증 후 네임드 키 시퀀스 전송 (`blocked` TUI 대화형 메뉴 지원, `--if`, `--delay-ms`, `--via-daemon`, `submit` -> `enter`) |
| `hcc read` | 터미널 현재 화면과 스크롤백 히스토리(`--lines`) 읽기 |
| `hcc wait` | 특정 터미널, 출력 문자열, 또는 `--children any\|all` 완료 대기 |
| `hcc close` | `CloseGate` 검증 후 터미널 종료 및 제거 |
| `hcc handoff write\|read` | `hc doc`에 구조화된 인수인계 기록 저장 및 조회 |
| `hcc digest` | LLM 호출 없이 마지막 커서 이후 변화량만 요약 |
| `hcc check` | 2단계 델타 브리핑 (0-토큰 빠른 경로 + 1-shot LLM) |
| `hcc auto on\|off\|status\|decide\|pause\|resume\|doctor` | 자동 결정 모드, 터미널별 일시정지, 환경 점검 |
| `hcc daemon run [--once]` | 이벤트 기반 감독 데몬 루프 실행 또는 1회 실행 |
| `hcc decision list\|act\|resolve\|reopen` | Sticky Decision 목록 조회 및 처리 |
| `hcc web` / `hcc-web` | 상태 웹 UI, OpenAPI 스펙(`/openapi.json`), Scalar 문서(`/api-docs`) 실행 |
| `hcc plugin list\|doctor\|signals` | 로드된 플러그인, 진단 결과, 수집된 시그널 확인 |
| `hcc config init\|show` | `~/.config/hc-commander/config.toml` 생성 및 현재 설정 출력 |

## 상세 문서

| 문서 | 다루는 내용 |
| --- | --- |
| [시작하기](./docs/getting-started.ko.md) | 사전 요구사항, 설치, `config init`, `doctor`, 첫 5분 실습 |
| [워크플로우 가이드](./docs/workflows.ko.md) | 그룹 관리, 주의 우선순위, 델타 점검, 자동 결정기, 서킷 브레이커, Decision 처리 |
| [설정 레퍼런스](./docs/configuration.ko.md) | `config.toml` 전체 항목, 정책 파일, 런처, 알림, 환경 변수 |
| [웹 UI와 데몬 운영](./docs/web-and-daemon.ko.md) | `systemd --user` 구성, `operator_commands` 큐, 토큰 인증, REST API 라우트 |
| [플러그인 API v1](./docs/plugins.ko.md) | 8종 플러그인 프로토콜, 등록 방법, fail-closed/fail-open 규칙, 실행 가능한 예제 |
| [hcmd에서 마이그레이션](./docs/migration-from-hcmd.ko.md) | `herdr-commander`와의 차이점, 일상 운영, 작업 추가 방법, 1:1 명령 매핑 |

## 개발 및 검증

런타임 외부 의존성은 없으며(Python 3.11+ 표준 라이브러리만 사용), 통합 테스트는 임시 `XDG_*` 경로에 격리된 `herdr-core` 세션을 띄우므로 기본 `hc` 세션을 건드리지 않습니다.

```sh
just --list
just check
just test-unit
just test-integration
just readme-diagrams
```

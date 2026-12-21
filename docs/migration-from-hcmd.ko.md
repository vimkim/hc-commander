<p><a href="./migration-from-hcmd.md">English</a> · <strong>한국어</strong> · <a href="../README.ko.md">README로 돌아가기</a></p>

# herdr-commander(hcmd)에서 마이그레이션

기존 `herdr-commander`(`hcmd`)는 맨 위 Workspace에 전용 Commander 패인을 띄워 `/hcmd-init`으로 초기화한 뒤 계층형으로 작업 공간을 지휘했습니다. `hc-commander`(`hcc`)는 이러한 레이아웃 의존 구조를 없애고 `herdr-core`(`hc`) 터미널을 평면/부모-자식(`hcc.group`, `hcc.role`, `--parent`) 구조로 다루며, 상태와 감독을 백그라운드 데몬과 SQLite `state.db`로 옮겼습니다. 따라서 별도 초기화 없이 아무 셸이나 에이전트 세션에서 바로 `hcc`를 실행할 수 있습니다.

## 무엇이 달라졌는가 (`hcmd` vs `hcc`)

| 구분 | 기존 `herdr-commander` (`hcmd`) | 신규 `hc-commander` (`hcc`) |
| --- | --- | --- |
| **구조와 계층** | Herdr의 `Workspace -> Tab 1 -> Pane 1` 레이아웃 계층에 강결합 (4단계 역할: `Commander` / `Space Lead` / `Tab Lead` / `Pane Worker`). | `herdr-core`(`hc`) 터미널이 모두 동등한 1급 객체이며, `hcc.group`, `hcc.role` (`lead` / `worker` / `review`), `--parent`로 묶는 flat/parented 구조 (`herdr.space`, `herdr.tab` 라벨은 배치 메타데이터로 자동 부착). |
| **전용 Commander와 초기화** | 맨 위 Workspace에 에이전트를 켜고 `/hcmd-init`(`hcmd commander claim`)으로 등록. 컨텍스트가 차면 `hcmd rotate`로 교체. | **`hcmd-init`과 `claim` 없음.** 커서, 스냅샷, Decision, `operator_commands` 큐가 모두 `state.db`와 데몬에 저장되므로 어디서나 `hcc` 실행 가능. |
| **터미널 생성과 하위 워커** | 계층별로 명령이 분리됨 (`hcmd ensure`, `hcmd tab`, `hcmd pane`). | **`hcc spawn` 하나로 통일.** `--group`, `--role`, `--parent`, `--on-existing fail|reuse|new`, 선택적 `--provisioner`로 통합 제어. |
| **가드레일과 확장 방식** | 도메인 규칙과 런처가 코어에 직접 내장됨. | 코어 `PolicyGuard` / `CloseGate` 엔진과 `PLUGIN_API_VERSION = 1` 플러그인(`LauncherPlugin`, `SignalProvider`, `PolicyGuard`, `Watcher`, `Provisioner`, `CloseGate`, `Notifier`, `WebContributor`)으로 분리. |
| **웹 UI (`hcc-web`)** | 상태 조회 및 Decision 승인 중심. | `state.db` 읽기 전용 조회 + 실시간 터미널 화면/스크롤백 뷰어 + `0600` 토큰 인증 후 `operator_commands` 큐 제어(`send`, `keys`, `pause`, `resume`, Decision `accept`/`reply`/`resolve`). |
| **`auto off`의 의미** | `hcmd auto down` / `off`가 `systemd` 데몬 자체를 중지. | `hcc auto off`는 **주기적 1-shot LLM 자동 결정기만 끔.** 데몬 프로세스가 떠 있는 동안 `operator_commands` 큐 처리와 `Watcher` 플러그인 실행은 계속 동작. |

## 추가 작업을 시키려면 어떻게 해야 하는가

상태가 특정 Commander 세션에 묶여 있지 않으므로 상황에 맞는 세 가지 방법 중 편한 방식을 선택해 작업을 지시할 수 있습니다.

### 1. 아무 터미널에서 직접 `hcc`로 지시하기

```sh
# 새 작업 터미널 생성 (같은 group+cwd에 살아있는 터미널이 있으면 기본 --on-existing fail로 중복 방지)
hcc spawn --group auth-fix --cwd /path/to/repo --launcher claude \
  --prompt "토큰 갱신 실패를 재현하고 원인을 요약해줘."

# 같은 그룹에 기존 리더 아래 보조 워커 추가
hcc spawn --group auth-fix --cwd /path/to/repo --launcher codex \
  --role worker --parent <target> --on-existing new \
  --prompt "수정에 대한 회귀 테스트를 추가해줘."

# 기존 터미널 재사용 또는 Provisioner 플러그인으로 작업 환경 준비 후 실행
hcc spawn --group auth-fix --cwd /path/to/repo --launcher claude --on-existing reuse
hcc spawn --group auth-fix --provisioner my-provisioner --launcher claude --prompt "..."

# 에이전트가 idle 상태일 때만 후속 지시 전송
hcc send <target> --text "단위 테스트를 실행하고 결과를 보고해줘." --if idle
```

### 2. 총괄 에이전트 세션을 두고 자연어로 지시하기

예전처럼 상단에 코딩 에이전트(`claude`, `codex`, `agy` 등)를 하나 띄워두고 자연어로 지시하는 방식도 그대로 쓸 수 있습니다. 다만 `/hcmd-init`이나 `commander claim` 같은 초기화 없이 바로 요청하면 되며, 설치된 스킬(`hcc-commander`, `hcc-check`, `hcc-auto`)을 따라 에이전트가 `hcc` 명령을 실행합니다.

총괄 세션의 컨텍스트가 커져서 새 세션으로 넘길 때는 `hcmd rotate` 대신 `hc doc` 기반 인수인계를 사용합니다.

```sh
hcc handoff write --summary "auth-fix 원인 파악 완료, 테스트 실행 중" \
  --next "변경 사항 검토 후 PR 생성"

# 새 세션에서 이어받기
hcc handoff read
```

### 3. 웹 UI (`hcc-web`)에서 추가 지시 및 Decision 처리하기

`~/.config/hc-commander/web-token`(`HCC_WEB_TOKEN_PATH`로 변경 가능)의 `0600` 토큰으로 웹 UI에 로그인하면, 브라우저에서 터미널 화면과 스크롤백을 확인하고 후속 텍스트나 키 입력, 일시정지/재개, 열린 Sticky Decision 승인/답변을 큐에 넣을 수 있습니다. 단, 새 터미널을 처음 띄우는 작업(`spawn`)은 CLI나 에이전트에서 실행합니다.

## 주로 사용하는 일상 흐름

1. **백그라운드 상시 감독 (`hcc auto on`)**: `just setup && just up`으로 데몬을 띄우고 `hcc auto on`을 켭니다. 데몬이 `decide_interval_seconds`(기본 `600`초)마다 유휴 터미널을 점검해 단순 응답을 처리하고, 연속 5회 자동 전송 시 서킷 브레이커로 일시정지합니다. 에스컬레이션이나 `PolicyGuard` 보류가 발생하면 Sticky Decision이 생성되고 `Notifier` 알림이 전달됩니다.
   ```sh
   hcc decision list --status open
   hcc decision act 12 --action accept
   hcc decision act 12 --action reply --message "옵션 B로 진행해줘."
   ```
2. **수시 상태 조회와 0-토큰 델타 점검 (`hcc status` / `hcc check`)**:
   - `hcc status --managed`: 주의 우선순위(`blocked`/`error`/`first_message_unsent` 우선)로 살아있는 터미널 목록을 확인합니다.
   - `hcc digest --since-last`: LLM을 호출하지 않고 마지막 커서 이후 바뀐 내용만 확인합니다.
   - `hcc check`: 변화가 없으면 LLM을 건너뛰고, 변화가 있을 때만 1-shot 요약을 제공합니다.
3. **작업 추가·화면 확인·디버깅 (`hcc spawn` / `hcc read` / `hcc send`)**: 새 작업은 `hcc spawn`, 화면 확인은 `hcc read <target> --lines 60`, 추가 지시는 `hcc send <target> --text "..." --if idle`을 사용합니다. 특정 터미널을 직접 디버깅할 때는 `hcc auto pause <target>`으로 자동 결정을 잠시 끄고, 끝나면 `hcc auto resume <target>`으로 복귀시킵니다.
4. **`CloseGate` 검증 후 종료 (`hcc close`)**: 끝난 터미널은 `hcc close <target>`으로 닫아 등록된 `CloseGate` 플러그인의 사전 조건 검사를 통과한 뒤 안전하게 정리합니다.

## 1:1 마이그레이션 레퍼런스

### 명령어 매핑

| 기존 `hcmd` | 신규 `hcc` | 비고 |
| --- | --- | --- |
| `/hcmd-init`, `hcmd commander claim` | *(불필요)* | 초기화 없이 아무 셸이나 에이전트에서 바로 사용 |
| `hcmd status --workers-only` | `hcc status --managed` | 주의 우선순위(Attention rank) 순 정렬 |
| `hcmd find --label X --cwd Y` | `hcc find --group X --cwd Y` | `--role`, `--label k=v` 필터 지원 |
| `hcmd ensure --label X --cwd Y --launcher L` | `hcc spawn --group X --cwd Y --launcher L` | 기본 `--on-existing fail` (`reuse`, `new` 선택 가능) |
| `hcmd tab spawn --label R ...` / `hcmd pane spawn ...` | `hcc spawn --group X --role R --parent <target> --on-existing new` | `tab`/`pane` 구분 없이 `spawn`으로 통합 |
| `hcmd send <ws> --prompt "..."` | `hcc send <target> --text "..." --if idle` | 전송 플래그가 `--prompt`에서 `--text`로 변경 (`--text -`로 stdin) |
| `hcmd peek <ws> --lines 60` | `hcc read <target> --lines 60` | 화면 및 스크롤백 읽기 |
| `hcmd wait <ws> --timeout 180` | `hcc wait <target> --timeout 180` | `--output`, `--children any\|all` 지원 |
| `hcmd digest --since-last` | `hcc digest --since-last` | 0-토큰 델타 출력 |
| `hcmd check` | `hcc check` | 2단계 델타 브리핑 |
| `hcmd auto on` / `on --watch-only` | `hcc auto on` / `on --watch-only` | 전체 자동 또는 워처 전용 모드 전환 |
| `hcmd auto down` / `off` | `hcc auto off` *(LLM만 중지)* / `just down` *(데몬 중지)* | `auto off`는 명령 큐와 워처를 계속 실행 |
| `hcmd auto status` | `hcc auto status` | 모드, 데몬 상태, 열린 Decision, paused 수 조회 |
| `hcmd auto pause <ws>` / `resume <ws>` | `hcc auto pause <target>` / `resume <target>` | `resume` 시 서킷 브레이커도 함께 초기화 |
| `hcmd auto decision list` / `resolve <id>` | `hcc decision list --status open` / `act <id>` / `resolve <id>` | 최상위 `hcc decision` 명령으로 승격 |
| `hcmd rotate` | `hcc handoff write` / `hcc handoff read` | 자동 패인 교체 대신 `hc doc` 인수인계 사용 |
| `hcmd auto serve` | *(제거됨)* | 백그라운드 데몬 + `hcc-web` + 필요 시 `hcc check`로 대체 |
| 수동 종료 + close-gate 스킬 | `hcc close <target>` | `CloseGate` 훅 검증 후 종료 |

### 스킬 매핑

| 기존 `herdr-commander` 스킬 | 신규 `hc-commander` 스킬 |
| --- | --- |
| `hcmd-init`, `hcmd-role`, `herdr-commander` | `hcc-commander` |
| `hcmd-check` | `hcc-check` |
| `hcmd-auto-on`, `hcmd-auto-off`, `hcmd-auto-status`, `hcmd-auto-serve` | `hcc-auto` |

### 설정, 상태 DB, systemd 유닛 매핑

| 항목 | `herdr-commander` | `hc-commander` |
| --- | --- | --- |
| 설정 파일 | `~/.config/herdr-commander/config.toml` | `~/.config/hc-commander/config.toml` |
| 정책 파일 | `~/.config/herdr-commander/decider-policy.md` | `[policy].files`에 등록 (예: `~/.config/hc-commander/decider-policy.md`) |
| 웹 토큰 | `~/.config/herdr-commander/web-token` | `~/.config/hc-commander/web-token` |
| SQLite DB | `~/.local/state/herdr-commander/auto.db` | `~/.local/state/hc-commander/state.db` |
| systemd 사용자 유닛 | `herdr-commander-auto.service`, `herdr-commander-web.service` | `hc-commander-daemon.service`, `hc-commander-web.service` |

### 마이그레이션 시 주의할 점

1. **`--prompt`와 `--text` 구분**: `hcc spawn`은 초기 프롬프트에 `--prompt`를 쓰지만, 이미 실행 중인 터미널에 보낼 때 쓰는 `hcc send`는 `--text`를 사용합니다. AI 에이전트에 보낼 때는 `--if idle`을 함께 붙이세요.
2. **`hcc auto off`는 데몬 종료가 아님**: `hcc auto off`는 주기적 LLM 자동 결정기만 비활성화하며, `operator_commands` 큐와 `Watcher` 플러그인은 계속 실행됩니다. 데몬 프로세스를 내리려면 `just down`(또는 `systemctl --user stop hc-commander-daemon.service`)을 실행해야 합니다.
3. **서브에이전트나 자동화에서 보낼 때는 `--via-daemon`**: `--via-daemon`을 붙이면 데몬의 `operator_commands` 큐를 거쳐 `--actor` 출처와 `PolicyGuard` 감사 기록이 남습니다.
4. **기존 `herdr-commander` 서비스 먼저 중지**: `just setup` 기준으로 두 도구 모두 기본 웹 포트로 `8776`을 사용합니다. 포트 충돌과 이중 자동 결정을 막으려면 기존 `herdr-commander-auto.service`와 `herdr-commander-web.service`를 먼저 중지하고 비활성화해야 합니다.
5. **사용자 정의 정책과 도메인 확장 분리**: 정책 마크다운은 `~/.config/hc-commander/config.toml`의 `[policy].files`에 연결하고([설정 레퍼런스](./configuration.ko.md)), 도메인별 런처·워처·게이트·알림은 `PLUGIN_API_VERSION = 1` 플러그인으로 구성하세요([플러그인 API v1](./plugins.ko.md)).

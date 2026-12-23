<p><a href="./workflows.md">English</a> · <strong>한국어</strong> · <a href="../README.ko.md">README로 돌아가기</a></p>

# 워크플로우 가이드

`hc-commander`는 `herdr-core`(`hc`) 터미널을 다루는 네 가지 작업 방식을 지원합니다. 직접 CLI 지휘, 0-토큰 델타 점검, 백그라운드 데몬과 자동 결정기, 그리고 사람 판단용 Sticky Decision 큐입니다.

> 기존 `herdr-commander`(`hcmd`)에서 넘어오셨다면 [herdr-commander(hcmd)에서 마이그레이션](./migration-from-hcmd.ko.md)에서 구조 차이, `/hcmd-init` 없이 추가 작업을 맡기는 방법, 1:1 명령 매핑을 먼저 확인하세요.

## 핵심 개념

### 터미널 식별자, 라벨, 중복 방지

`hc`가 반환하는 모든 터미널은 내부적으로 `terminal_key`(`<core_id>:<address>`)로 식별합니다. `hcc spawn --group <이름>`을 실행하면 `hc-commander`가 다음 라벨을 자동으로 붙입니다.

- `hcc.managed = "1"`
- `hcc.group = <group>`
- `hcc.role = <role>` (기본값 `lead`)
- `hcc.owner = <actor>` (기본값 `user`)
- `hcc.launcher = <template_or_launcher>`
- 배치 메타데이터용 `herdr.space = <group>`, `herdr.tab = <role>`

새 프로세스를 띄우기 전에 `spawn`은 같은 `group`(+ `--cwd` 지정 시 같은 디렉토리)에 살아있는 `hcc.managed=1` 터미널이 있는지 확인합니다.

- `--on-existing fail` (기본값): `TARGET_EXISTS` 오류와 함께 기존 터미널 목록을 반환합니다.
- `--on-existing reuse`: 새 터미널을 띄우지 않고 기존 터미널을 재사용합니다.
- `--on-existing new`: 같은 그룹에 새 터미널을 추가로 띄웁니다.

`shell`이 아닌 AI 런처를 띄울 때는 현재 살아있는 AI 에이전트(`is_managed` 또는 `reported`, `shell` 제외) 수를 세어 `core.max_session_agents`(기본값 `50`)에 도달하면 새 스폰을 차단합니다.

`shell`이 아닌 런처에 `--template` 없이 `--prompt`를 넘기면, `spawn`은 에이전트가 `idle` 또는 `done`을 보고할 때까지 최대 30초 기다린 뒤 프롬프트를 보냅니다. JSON 필드 `prompt_ready`는 준비 보고를 받았으면 `true`, 시간이 초과되어 그대로 전송했으면 `false`입니다. 에이전트가 종료되거나, 폴더 신뢰 확인 창 등으로 30초 뒤에도 `blocked` 또는 `error` 상태이면 `PROMPT_NOT_DELIVERED` 오류를 반환하고 터미널은 그대로 둡니다.

### 주의 우선순위 (Attention rank)

`hcc status`는 급한 터미널이 맨 위에 오도록 다음 순위로 정렬합니다.

| 순위 | 유효 상태 (`effective_status`) | 의미 |
| --- | --- | --- |
| `0` | `blocked`, `error`, `first_message_unsent` | 즉각적인 개입이 필요하거나 초기 메시지 전달 실패 |
| `1` | `done` | 현재 작업을 끝내고 다음 지시를 기다리는 상태 |
| `2` | `idle` | 입력을 받을 수 있는 유휴 상태 |
| `3` | `working` | 현재 턴을 실행 중인 상태 |
| `4` | `unreported` | OSC 7501 상태 보고가 없는 일반 살아있는 터미널 |
| `5` | `finished` | 종료된 터미널 (`--all` 지정 시 표시) |

## 워크플로우 1: 직접 CLI 오케스트레이션

사람이나 상위 에이전트가 터미널을 직접 제어할 때 쓰는 흐름입니다.

```sh
hcc status --managed
hcc find --group auth-fix --role worker
hcc spawn --group auth-fix --role worker --cwd /path/to/repo --launcher codex \
  --prompt "Add regression tests for token refresh."
hcc send p2 --text "Run pytest tests/unit -v" --if idle --wait --timeout 180
hcc wait p2 --output "passed" --timeout 120
hcc close p2
```

자동화 스크립트에서 함께 쓰면 좋은 옵션은 다음과 같습니다.

- `--if idle`: `hc` 내부에서 상태를 원자적으로 확인해 작업 중인 에이전트에 프롬프트가 끼어드는 일을 막습니다.
- `--via-daemon`: `hc`에 바로 보내지 않고 `operator_commands` 큐에 `expected_group` 및 `--actor` 출처와 함께 적재해, 데몬이 `PolicyGuard` 검증 후 전송하게 합니다.
- `--json`: 표준 출력으로 `{ "ok": true, "schema_version": 1, "data": ... }` (오류 시 표준 에러로 `{ "ok": false, ... }`)를 반환합니다.
- `--plain`: `status`와 `find` 결과를 탭 구분 행으로 출력합니다.

종료 코드는 명령 전반에서 일관됩니다. `0` 성공, `1` 도메인/헬스 오류, `2` 잘못된 사용법, `75` 일시적 `hc`/LLM 장애, `78` 설정 또는 실행 파일 누락, `130` 인터럽트입니다.

### 세션 인수인계 (`handoff`)

`hc doc`에 구조화된 인수인계 기록을 남기고 낙관적 CAS로 `hcc.commander`를 갱신합니다.

```sh
hcc handoff write --summary "Refactored auth middleware" \
  --next "Run integration suite" \
  --next "Update changelog"
hcc handoff read
```

`handoff write`는 `hcc.handoff.<id>` 문서에 요약을 저장하고 `hcc.commander.latest_handoff_id`를 갱신합니다. `--id`를 주면 특정 ID로 저장할 수 있고, 인자 없이 `handoff read`를 실행하면 `latest_handoff_id`를 읽어옵니다.

## 워크플로우 2: 2단계 델타 점검 (`digest` / `check`)

터미널이 많을 때 매번 전체 화면을 읽지 않고, `state.db`의 커서 이후 바뀐 것만 추려 확인합니다.

```sh
hcc digest --since-last
hcc check
hcc check --scope review-loop --managed
hcc check --dry-run --no-advance
```

`hcc check`가 토큰을 아끼는 과정은 다음과 같습니다.

1. 현재 살아있는 터미널 스냅샷을 `--scope`(기본값 `"default"`)의 커밋된 커서와 비교합니다.
2. 새로 생겼거나 `effective_status`·`turn`이 바뀐 터미널이 없고, rank `0` 터미널이나 미해결 Decision도 없으면 커서를 갱신한 뒤 LLM을 부르지 않고(`skipped_llm: true`) 즉시 끝냅니다.
3. 변화가 있거나 rank `0`인 터미널만 화면 마지막 40줄(rank `0`은 60줄)을 읽어 ANSI 코드와 공백을 정규화합니다. 화면 끝, 상태, 턴, 정책 지문, 플러그인 시그널 다이제스트를 묶어 `handled_key` 해시를 만들고, rank `0`이 아닌데 키가 그대로이거나 `paused`/`excluded`/`breaker_tripped`/`working` 상태면 건너뜁니다.
4. 1-shot LLM 호출 직전에 스냅샷을 `pending_json`에 스테이징하고, `CHECK_RESPONSE_SCHEMA`(`decision`, `routine`, `wait_external`, `noop`) 응답을 받아 `terminal_state`에 저장한 뒤 성공 시에만 커서를 커밋합니다.

## 워크플로우 3: 백그라운드 감독과 자동 결정기

`just setup && just up`(또는 포그라운드 `hcc daemon run`)으로 데몬을 띄운 뒤 자동 모드를 선택합니다.

```sh
hcc auto on                # 워처 + 명령 큐 + 주기적 1-shot LLM 자동 결정
hcc auto on --watch-only   # 워처 + 명령 큐만 실행 (LLM 호출 없음)
hcc auto off               # 주기적 LLM 자동 결정 끄기
hcc auto status
hcc auto decide --dry-run  # 0-토큰 필터 결과와 프롬프트 미리보기
```

여기서 한 가지 구분할 점이 있습니다. `hcc auto off`와 `hcc auto on --watch-only`는 모두 주기적 1-shot LLM 자동 결정(`run_decide_cycle`)만 끕니다. 데몬이 실행 중이라면 `operator_commands` 큐 처리와 주기가 도래한 `Watcher` 플러그인 실행은 계속 이어집니다.

전체 `auto` 모드에서는 `core.decide_interval_seconds`(기본 `600`초)마다 한 사이클씩 돕니다.

1. 사라진 터미널을 `state.db`에 `finished_at`으로 기록하고, 종료된 지 24시간이 지난 터미널의 열린 Decision을 자동 정리(`dismiss`)합니다.
2. 0-토큰 필터로 미관리·미보고 터미널, `working` 또는 비활성 터미널, `paused`/`excluded`/`breaker_tripped` 터미널, `core.user_cooldown_seconds`(기본 `300`초) 이내 터미널, 직전 사이클과 `handled_key`가 같은 터미널을 제외합니다.
3. 남은 후보를 `llm.decider_launcher`에 1-shot으로 보내 `DECIDE_RESPONSE_SCHEMA`(`send`, `wait_external`, `escalate`, `noop`) 판단을 받습니다.
4. `send`로 결정되면 `action="auto_send"`로 모든 `PolicyGuard`를 검사한 뒤, `hc`에서 터미널이 여전히 살아있고 `working`이 아닌지 재확인하고 전송합니다(`reported`가 참이면 `if_status="idle"` 적용). 전송 후 `consecutive_auto`를 1 올립니다.
5. `consecutive_auto`가 `core.max_consecutive_auto`(기본 `5`회)에 도달하면 **서킷 브레이커**가 작동해 터미널을 일시정지(`paused`)하고 `circuit_breaker` Decision을 만든 뒤 알림을 보냅니다. `wait_external`과 `noop`은 `consecutive_auto`를 `0`으로 초기화합니다.

특정 터미널만 자동 결정 대상에서 잠시 빼거나 다시 포함할 때는 아래 명령을 씁니다.

```sh
hcc auto pause <target> --reason "debugging locally"
hcc auto resume <target>
```

`hcc auto resume`은 `paused` 플래그를 끄고 `consecutive_auto`와 `breaker_tripped`를 함께 초기화합니다.

## 워크플로우 4: Sticky Decision 처리

자동 결정기가 `escalate`를 선택하거나, `PolicyGuard`가 `escalate`를 반환하거나, 서킷 브레이커가 걸리거나, `Watcher`가 `decision` 인텐트를 내면 해당 터미널이 일시정지되고 `decisions` 테이블에 중복 제거된 행이 생깁니다.

```sh
hcc decision list --status open
hcc decision act 12 --action accept
hcc decision act 12 --action reply --message "Proceed with option B."
hcc decision act 12 --action resolve --message "Handled out of band"
hcc decision resolve 12 --note "No longer needed"
hcc decision reopen 12
```

- `decision act ... --action accept|reply`는 `operator_commands`에 `decision_accept`(사람용 `recommendation`과 구분된 에이전트 전송용 `reply_prompt` 전송) 또는 `decision_reply` 명령을 적재합니다. 데몬이 이를 꺼내 `PolicyGuard` 검사와 `expected_group` 일치를 확인한 뒤 `hc`로 전송하고, Decision을 `resolved`로 바꾸며 터미널의 `paused`와 서킷 브레이커를 해제합니다.
- 터미널에 직접 답변해 `turn`이 증가하거나 `working` 상태로 전환되면, 데몬이 이전 턴의 미결 Decision(`circuit_breaker` 제외)을 `"auto-resolved: answered directly in terminal"`로 자동 해결하고, 자동 에스컬레이션 일시정지를 해제하며(수동 일시정지 및 서킷 브레이커는 유지), `core.user_cooldown_seconds`용 `last_user_activity_at`을 기록합니다.
- `decision resolve`와 `decision reopen`은 터미널에 아무것도 보내지 않고 `state.db`의 Decision 상태만 즉시 변경합니다.
- 웹 UI에서도 동일한 Decision 목록 조회와 응답 큐 적재가 가능합니다. 자세한 내용은 [웹 UI와 데몬 운영](./web-and-daemon.ko.md)을 참고하세요.

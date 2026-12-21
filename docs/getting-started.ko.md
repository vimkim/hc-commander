<p><a href="./getting-started.md">English</a> · <strong>한국어</strong> · <a href="../README.ko.md">README로 돌아가기</a></p>

# 시작하기

`hc-commander`(`hcc`, `hcc-web`)는 실행 중인 `herdr-core`(`hc`) 터미널 서버 위에서 동작합니다. 런타임에는 Python 3.11+ 표준 라이브러리만 사용하므로 별도 런타임 의존성 없이 설치하고 실행할 수 있습니다.

## 사전 요구사항

1. **Python 3.11 이상**과 [`uv`](https://docs.astral.sh/uv/).
2. 설치 및 실행 중인 **`herdr-core` (`hc`)**. `hcc`를 쓰기 전에 기본 소켓이 열려 있는지 먼저 확인합니다.

   ```sh
   hc server status
   ```

3. **(선택) 스크립트 모드 LLM CLI**: `hcc check`나 `hcc auto`의 LLM 요약·판단 기능을 쓰려면 `PATH`에 `claude`, `codex`, `agy` 중 하나가 있어야 합니다. 일반 터미널 조작(`status`, `spawn`, `send`, `read`, `wait`, `close`, `digest`, `handoff`)과 `--watch-only` 모드는 LLM CLI 없이도 동작합니다.

## 설치

저장소를 클론한 뒤 `uv`로 개발 환경을 맞추거나 CLI 도구를 전역으로 설치합니다.

```sh
uv sync
uv tool install .
```

이후 코드를 받아 최신 상태로 갱신할 때는 `just sync`를 실행하면 `uv sync --locked`, `hcc`/`hc-commander`/`hcc-web` 재설치, 스킬 재설치, 실행 중인 `systemd --user` 서비스 재시작까지 한 번에 끝납니다.

## 초기 설정 및 상태 점검

`~/.config/hc-commander/config.toml` 기본 설정 파일을 만들고 환경이 정상인지 확인합니다.

```sh
hcc config init
hcc config show
hcc auto doctor
```

`hcc auto doctor`는 다음 항목을 읽기 전용으로 점검합니다.

- `hc_socket`: `herdr-core`에 연결해 프로토콜 generation 1 핸드셰이크를 확인합니다.
- `state_db`: `~/.local/state/hc-commander/state.db` 읽기 가능 여부를 확인합니다(아직 생성 전이면 정상으로 표시).
- `plugins`: 설정된 entry point 및 로컬 경로 플러그인이 오류 없이 로드되었는지 확인합니다.
- `llm_launcher`: 설정된 스크립트 모드 런처 실행 파일을 확인합니다(`auto`는 `PATH`에서 `claude`, `codex`, `agy` 순으로 탐색).
- `systemd_user` (선택): `PATH`에 `systemctl`이 있는지 확인합니다.

기본 세션이 아닌 다른 `hc` 세션이나 소켓을 대상으로 실행할 때는 `--session <이름>` 또는 `--socket <경로>`를 주거나 `HC_SESSION`, `HC_SOCKET` 환경 변수를 지정합니다. 소켓 탐색 순서는 다음과 같습니다.

1. `--socket` CLI 옵션
2. `HC_SOCKET` 환경 변수
3. `$XDG_RUNTIME_DIR/herdr-core/<session>.sock` (`XDG_RUNTIME_DIR`이 없으면 `/tmp/herdr-core-<uid>/<session>.sock`). `<session>`은 `--session`, `HC_SESSION`, `default` 순으로 결정됩니다.

## 첫 5분 실습

테스트 저장소에서 `demo-task` 그룹을 만들어 기본 생명주기를 순서대로 실행해 봅니다.

```sh
# 1. 관리 터미널 생성 (같은 cwd에 demo-task가 이미 있으면 중복 방지로 실패)
hcc spawn --group demo-task --cwd /path/to/repo --launcher shell \
  --prompt "echo hello from hc-commander"

# 2. 주의 우선순위 순으로 관리 터미널 목록 조회
hcc status --managed

# 3. 그룹으로 터미널을 찾고 최근 화면 출력 읽기
hcc find --group demo-task
hcc read <target> --lines 40

# 4. PolicyGuard 검증을 거쳐 명령 전송
hcc send <target> --text "git status -sb"

# 5. hc doc에 인수인계 기록 저장 및 조회
hcc handoff write --summary "Checked demo repository status" --next "Run test suite"
hcc handoff read

# 6. CloseGate 검사 후 터미널 종료 및 제거
hcc close <target>
```

`<target>` 자리에는 `hcc spawn`이나 `hcc status`가 출력한 터미널 주소(예: `p1`) 또는 터미널 이름을 넣습니다.

`claude`, `codex`, `pi`, `agy` 같은 AI 에이전트를 띄웠다면 `hcc send`에 `--if idle`을 붙이세요. 에이전트가 아직 턴을 처리 중일 때 잘못 끼어드는 것을 `herdr-core`가 막아줍니다.

## 에이전트 스킬 설치

Claude Code, Codex, Antigravity에서 `hcc` 스킬을 바로 쓰려면 아래 명령을 실행합니다.

```sh
just install-skills
```

`hcc-commander`, `hcc-check`, `hcc-auto` 스킬을 `~/.agents/skills/`에 복사하고 `~/.claude/skills`, `~/.codex/skills`, `~/.gemini/config/skills`에 심볼릭 링크를 생성합니다.

## 다음 문서

- 그룹 관리, 주의 우선순위, 델타 점검, 자동 결정기 흐름은 [워크플로우 가이드](./workflows.ko.md)를 확인하세요.
- 정책 파일, 런처, 알림 설정은 [설정 레퍼런스](./configuration.ko.md)를 확인하세요.
- 상시 데몬과 웹 대시보드 운영은 [웹 UI와 데몬 운영](./web-and-daemon.ko.md)을 확인하세요.
- 기존 `herdr-commander`(`hcmd`) 사용자라면 [herdr-commander(hcmd)에서 마이그레이션](./migration-from-hcmd.ko.md)을 참고하세요.

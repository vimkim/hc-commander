<p><a href="./configuration.md">English</a> · <strong>한국어</strong> · <a href="../README.ko.md">README로 돌아가기</a></p>

# 설정 레퍼런스

`hc-commander`는 `~/.config/hc-commander/config.toml` 파일에서 설정을 읽습니다(`HCC_CONFIG_PATH` 또는 `--config`로 경로 변경 가능). 파일이 없으면 내장 기본값으로 동작합니다. `hcc config init`으로 기본 설정 파일을 생성하고, `hcc config show`로 최종 해석된 설정을 확인할 수 있습니다.

## 주요 파일 경로

| 항목 | 기본 경로 | 변경 방법 |
| --- | --- | --- |
| 설정 파일 | `~/.config/hc-commander/config.toml` | `HCC_CONFIG_PATH`, `--config`, `XDG_CONFIG_HOME` |
| 상태 데이터베이스 | `~/.local/state/hc-commander/state.db` | `HCC_STATE_DIR`, `XDG_STATE_HOME` |
| 데몬 락 파일 | `~/.local/state/hc-commander/daemon.lock` | `HCC_STATE_DIR`, `XDG_STATE_HOME` |
| 웹 쓰기 토큰 | `~/.config/hc-commander/web-token` | `HCC_WEB_TOKEN_PATH`, `--token-path`, `XDG_CONFIG_HOME` |
| systemd 환경 파일 | `~/.config/hc-commander/daemon.env` | `hc-commander-daemon.service`가 선택적으로 읽는 `EnvironmentFile` |

## `config.toml` 전체 항목

### `[core]`

```toml
[core]
max_session_agents = 50
default_launcher = "claude"
user_cooldown_seconds = 300
max_consecutive_auto = 5
decide_interval_seconds = 600
trusted_cwd_prefixes = []
```

| 키 | 기본값 | 설명 |
| --- | --- | --- |
| `max_session_agents` | `50` | `hcc spawn` 시 허용하는 최대 살아있는 비-shell AI 에이전트 수 (`0`이면 무제한) |
| `default_launcher` | `"claude"` | `hcc spawn`에서 `--launcher`와 `--template`을 생략했을 때 사용할 인터랙티브 런처 |
| `user_cooldown_seconds` | `300` | 사용자 활동이 기록된 뒤 자동 결정기 판단을 유예할 초 단위 시간 |
| `max_consecutive_auto` | `5` | 한 터미널에 연속 `auto_send`를 허용하는 최대 횟수 (도달 시 서킷 브레이커 작동) |
| `decide_interval_seconds` | `600` | `hcc daemon run`에서 주기적 자동 결정 사이클 실행 간격(초) |
| `trusted_cwd_prefixes` | `[]` | 비-shell 런처에 대해 `cwd` 신뢰를 자동 처리할 상위 디렉터리 접두사 목록(`hcc spawn` 시 플러그인용 `HCC_TRUSTED_CWD`를 설정하고 `agy`에는 세션 한정 `--settings '{"trustedWorkspaces":[...]}'`, `codex`에는 `-c projects."...".trust_level="trusted"`, `claude`에는 `.claude.json`의 `hasTrustDialogAccepted`를 기록하며, 자동 결정기도 신뢰 폴더의 신뢰 확인 프롬프트를 LLM 토큰 없이 자동 수락) |

`hcc spawn --launcher`에 기본 내장된 인터랙티브 런처는 다음 다섯 가지입니다.

- `claude` -> `claude` (`--model`, `--effort` 전달 지원)
- `codex` -> `codex --no-daemon` (`hc` 명령이 터미널 내부에서 실행되도록 `--no-daemon`을 항상 강제, `--model` 지원)
- `pi` -> `pi` (`--model` 지원)
- `agy` -> `agy` (`--model` 지원)
- `shell` -> `/bin/sh`

### `[llm]`

`hcc check`와 `hcc auto decide`가 호출하는 비대화형 스크립트 모드 LLM을 설정합니다.

```toml
[llm]
# "auto"는 PATH에서 claude -> codex -> agy 순으로 탐색
check_launcher = "auto"
decider_launcher = "auto"
decider_timeout_seconds = 120
# default_model = "sonnet"
# default_effort = "medium"

[llm.launchers.custom]
protocol = "argv_json"
executable = "my-llm-cli"
command = ["my-llm-cli", "-p", "{prompt}", "--json-schema", "{schema_path}"]
extra_args = []
stdin_prompt = false
```

| 키 | 기본값 | 설명 |
| --- | --- | --- |
| `check_launcher` | `"auto"` | `hcc check`용 스크립트 모드 런처 (`"auto"`는 `claude`, `codex`, `agy` 순 탐색) |
| `decider_launcher` | `"auto"` | `hcc auto decide`와 데몬 자동 결정기용 스크립트 모드 런처 |
| `decider_timeout_seconds` | `120` | 1-shot LLM 호출 타임아웃(초) |
| `default_model` | 미설정 | CLI 옵션이 없을 때 스크립트 모드 런처에 넘길 기본 `--model` |
| `default_effort` | 미설정 | `claude_print` 또는 `{effort}` 치환에 넘길 기본 `--effort` |

`[llm.launchers.<name>]`에서 지원하는 `protocol` 값:

- `claude_print`: `<executable> -p --output-format json --json-schema <schema_text>`를 실행하고 stdin으로 프롬프트를 전달합니다.
- `codex_exec`: `<executable> exec --output-schema <schema_path>`를 실행하고 stdin(또는 `stdin_prompt = false`면 마지막 인자)으로 프롬프트를 전달합니다.
- `argv_json`: `command` 배열 안의 `{prompt}`, `{schema_path}`, `{model}`, `{effort}` 자리표시자를 치환해 실행합니다.

### `[policy]`

```toml
[policy]
locale = "ko"
files = ["~/.config/hc-commander/policies/*.md"]
forbid_send_patterns = ["rm\\s+-rf\\s+/", "git\\s+push\\s+--force"]
forbid_verdict = "deny"
```

| 키 | 기본값 | 설명 |
| --- | --- | --- |
| `locale` | `"en"` | `check` 및 `auto decide` 프롬프트에 주입할 출력 언어 힌트 (예: `"ko"`, `"en"`) |
| `files` | `[]` | 정렬된 글롭 패턴 목록. 일치하는 파일 내용을 1-shot 프롬프트의 상시 정책 블록에 포함 |
| `forbid_send_patterns` | `[]` | 내장 `RegexForbidGuard`가 모든 전송 시 검사할 정규식 패턴 목록 |
| `forbid_verdict` | `"deny"` | 정규식 일치 시 처리 방식 (`"deny"`는 즉시 차단, `"escalate"`는 일시정지 후 Sticky Decision 생성) |

### `[notifiers.<name>]`

에스컬레이션이나 서킷 브레이커 작동 시 호출할 알림 대상을 여러 개 등록할 수 있습니다.

```toml
[notifiers.desktop]
kind = "desktop"

[notifiers.webhook]
kind = "webhook"
url = "https://example.invalid/hooks/hcc"
headers = { Authorization = "Bearer example-token" }

[notifiers.local_script]
kind = "command"
command = ["/path/to/notify-script.sh"]
```

- `desktop`: `notify-send <title> <summary>`를 실행합니다.
- `webhook`: `NotificationEvent` JSON을 지정한 `url`로 `POST`합니다(타임아웃 10초).
- `command`: `NotificationEvent` JSON을 stdin으로 넘겨 명령을 실행합니다(타임아웃 15초).

### `[plugins]`

```toml
[plugins]
paths = ["/path/to/dir:my_plugin_module:create_plugin"]
enabled = []
disabled = []

[plugins.settings.my_plugin]
flag = true
```

- `paths`: `<디렉토리>:<모듈>[:<팩토리>]` 형식의 로컬 경로 지정(팩토리 기본값 `create_plugin`).
- `enabled`: 허용 목록. 비어 있지 않으면 여기에 적힌 플러그인 ID만 로드합니다.
- `disabled`: 차단 목록. `enabled`보다 우선 적용됩니다.

### `[web]`

```toml
[web]
host = "0.0.0.0"
port = 8779
tailscale_auth = false
tailscale_allowed_users = []
trusted_proxy_ips = ["127.0.0.1", "::1"]
```

| 키 | 기본값 | 설명 |
| --- | --- | --- |
| `host` | `"0.0.0.0"` | 바인드 주소 또는 `"127.0.0.1,192.168.4.2"` 같은 콤마 구분 목록 (`--host`로 재정의 가능) |
| `port` | `8779` | 바인드 포트 (`--port`로 재정의 가능) |
| `tailscale_auth` | `false` | `trusted_proxy_ips`에서 온 `Tailscale-User-Login` 헤더 신뢰 여부 |
| `tailscale_allowed_users` | `[]` | 허용할 Tailscale 로그인 목록 (비어 있으면 로컬 `tailscale status --self` 소유자만 허용, 확인 불가 시 fail-closed) |
| `trusted_proxy_ips` | `["127.0.0.1", "::1"]` | `Tailscale-User-Login` 헤더를 신뢰할 로컬 프록시 피어 IP 목록 |

`hcc web`이나 `hcc-web`을 직접 실행할 때는 `--host`, `--port`를 주지 않으면 `[web].host`와 `[web].port`(기본 `0.0.0.0:8779`)를 씁니다. `just setup`은 `HOST`/`PORT`가 비어 있을 때 `config.toml`의 `[web].host`와 `[web].port`를 읽습니다(미설정 시 `0.0.0.0`, `8776`). `tailscale serve`가 같은 포트를 쓰면 `0.0.0.0`은 `Address already in use`로 실패하므로 주소를 직접 나열하세요.

## 환경 변수

| 변수명 | 역할 |
| --- | --- |
| `HCC_CONFIG_PATH` | `config.toml` 경로 재정의 |
| `HCC_STATE_DIR` | `state.db`와 `daemon.lock`이 저장되는 상태 디렉토리 재정의 |
| `HCC_WEB_TOKEN_PATH` | `0600` 웹 쓰기 토큰 파일 경로 재정의 |
| `HCC_VAPID_PATH` | `0600` VAPID Web Push 키쌍 JSON 경로 재정의 (`~/.config/hc-commander/vapid.json`) |
| `HC_SESSION` | `--session` 미지정 시 사용할 기본 `herdr-core` 세션 이름 |
| `HC_SOCKET` | `--socket` 미지정 시 사용할 `herdr-core` 유닉스 소켓 경로 |
| `HC_TERMINAL_ID` | `hcc handoff write`가 기본 출처(`from_terminal`)로 읽는 터미널 ID |
| `HOST` / `PORT` | `just serve`와 `scripts/setup-systemd.sh`의 바인드 호스트·포트 재정의 |
| `XDG_CONFIG_HOME` / `XDG_STATE_HOME` / `XDG_RUNTIME_DIR` | 표준 XDG 기본 디렉토리 |

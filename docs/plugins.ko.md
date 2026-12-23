<p><a href="./plugins.md">English</a> · <strong>한국어</strong> · <a href="../README.ko.md">README로 돌아가기</a></p>

# 플러그인 API v1

`hc-commander` 코어는 특정 작업 도메인에 묶이지 않도록 설계되었습니다. 커스텀 런처, 외부 상태 조회, 프롬프트 정책 가드, 백그라운드 워처, 작업 공간 프로비저너, 종료 감사, 알림, 웹 UI 배지는 모두 `PLUGIN_API_VERSION = 1` 플러그인으로 분리해 붙입니다.

## 탐색 및 로딩 방식

플러그인은 다음 순서로 로드됩니다.

1. **`hc_commander.plugins` Python entry point** 그룹 (entry point 이름 오름차순)
2. **`config.toml`의 `[plugins].paths` 로컬 경로 지정**:

   ```toml
   [plugins]
   paths = ["/path/to/plugin_dir:my_plugin:create_plugin"]
   ```

   형식은 `<디렉토리>:<모듈>[:<팩토리>]`이며, `<팩토리>`를 생략하면 `create_plugin`을 찾습니다.

필터링과 진단 규칙:

- `plugins.disabled`에 적힌 플러그인 ID는 로드하지 않습니다.
- `plugins.enabled`가 비어 있지 않으면 목록에 포함된 플러그인 ID만 로드합니다.
- 이미 같은 `id`가 로드되었으면 중복 로드를 건너뜁니다.
- `hcc plugin list`, `hcc plugin doctor`, `hcc plugin signals`로 언제든 로드 상태와 수집 결과를 확인할 수 있습니다.

## 안전 계약: fail-closed vs fail-open

| 훅 | 예외 발생 시 동작 | 용도 |
| --- | --- | --- |
| `PolicyGuard` | **Fail-closed** (`escalate`) | 직접 전송, 큐 전송, 자동 전송 전 텍스트 검사 |
| `CloseGate` | **Fail-closed** (`HOLD`) | `--force` 없이는 `hcc close` 차단 |
| `Provisioner` | **Fail-closed** (오류 반환) | `spawn` 전 작업 디렉토리, 라벨, 템플릿, 환경 변수 준비 |
| `LauncherPlugin` | **Fail-closed** (오류 반환) | 용량 확인 및 인터랙티브 `argv`/`env` 결정 |
| `SignalProvider` | **Fail-open** (경고 추가) | 터미널별 읽기 전용 facts, 배지, 링크, 배너 제공 |
| `WebContributor` | **Fail-open** (경고 추가) | `hcc-web` 스냅샷에 추가 배지·배너 삽입 |
| `Notifier` | **Fail-open** (경고 추가) | 에스컬레이션 및 서킷 브레이커 `NotificationEvent` 발송 |
| `Watcher` | **격리** (감사 로그 기록 후 계속) | 데몬 루프 안에서 주기적 `WatchIntent` 생성 |

## 8가지 프로토콜 요약

모든 플러그인은 `CommanderPlugin` 프로토콜을 구현합니다.

```python
class CommanderPlugin(Protocol):
    id: str
    api_version: int  # 반드시 1

    def register(self, registry: PluginRegistry) -> None: ...
```

`register(registry)` 안에서 `hc_commander.plugins.api`의 아래 8개 메서드 중 필요한 것을 등록합니다.

1. **`registry.register_launcher(plugin)`** (`LauncherPlugin`)
   - 속성: `plugin_id: str`, `launchers: tuple[str, ...]`
   - 메서드: `check_capacity(name) -> CapacityResult`, `resolve(name, *, model=None, effort=None) -> LaunchPlan`, `pre_launch(cwd, env) -> None`
2. **`registry.register_signal_provider(provider)`** (`SignalProvider`)
   - 속성: `plugin_id: str`
   - 메서드: `collect(targets: Sequence[Target]) -> SignalBatch`
3. **`registry.register_policy_guard(guard)`** (`PolicyGuard`)
   - 속성: `guard_id: str`
   - 메서드: `prompt_fragments(target, signals) -> list[str]`, `evaluate_action(target, *, text, action, signals) -> GuardDecision`
   - 큐에 쌓인 명령에서는 `signals`에 출처 메타데이터(`actor`, `source` (`"web"` 또는 `"cli"`), `auth_method` (`"tailscale"`, `"cookie"`, `"bearer"`), `operator_direct` (인증된 웹 전송·첨부·결정 승인/답장일 때만 `True`), `operator_confirmed` (2단계 확인 모달 승인 시 `True`), `override_mutex`, `command_action`, `command_id`, `decision_id`)가 함께 전달됩니다. `hcc spawn --prompt`의 초기 프롬프트는 터미널 생성 전에 `action="spawn_prompt"`로 선행 평가됩니다.
   - 여러 가드의 우선순위는 `deny > escalate > rewrite > allow`이며, `rewrite` 결과는 다음 가드로 전달됩니다.
4. **`registry.register_watcher(watcher)`** (`Watcher`)
   - 속성: `plugin_id: str`, `interval_seconds: int`
   - 메서드: `tick(context: WatcherContext) -> list[WatchIntent]` (`kind`는 `"spawn" | "send" | "notify" | "decision"`)
5. **`registry.register_provisioner(provisioner)`** (`Provisioner`)
   - 속성: `name: str` (`hcc spawn --provisioner <name>`으로 선택)
   - 메서드: `prepare(spec: WorkSpec) -> ProvisionResult`
6. **`registry.register_close_gate(gate)`** (`CloseGate`)
   - 속성: `gate_id: str`
   - 메서드: `audit_close(target, signals) -> CloseAudit` (`HOLD > RECORD > ALLOW`), `post_close(target) -> None`
7. **`registry.register_notifier(notifier)`** (`Notifier`)
   - 속성: `name: str`
   - 메서드: `send(event: NotificationEvent) -> None`
8. **`registry.register_web_contributor(contributor)`** (`WebContributor`)
   - 속성: `plugin_id: str`
   - 메서드: `enrich(snapshot: Mapping[str, Any]) -> WebEnrichment`

## 최소 실행 예제

아래 코드를 `/path/to/my_plugins/git_guard_plugin.py`로 저장합니다.

```python
from collections.abc import Mapping, Sequence
from typing import Any

from hc_commander.domain.models import (
    CloseAudit,
    CloseCheckItem,
    GuardDecision,
    SignalBatch,
    SignalEntry,
    Target,
)
from hc_commander.plugins.api import PLUGIN_API_VERSION, PluginRegistry


class BranchSignalProvider:
    plugin_id = "demo.branch_signal"

    def collect(self, targets: Sequence[Target]) -> SignalBatch:
        entries = {
            t.terminal_key: SignalEntry(
                target_key=t.terminal_key,
                facts={"has_group": bool(t.group)},
                badges=({"label": t.group or "ungrouped", "tone": "info"},),
            )
            for t in targets
        }
        return SignalBatch(plugin_id=self.plugin_id, entries=entries)


class ConfirmDeleteGuard:
    guard_id = "demo.confirm_reset"

    def prompt_fragments(self, target: Target, signals: Mapping[str, Any]) -> list[str]:
        return ["Never send `git reset --hard` without human confirmation."]

    def evaluate_action(
        self,
        target: Target,
        *,
        text: str,
        action: str,
        signals: Mapping[str, Any],
    ) -> GuardDecision:
        if "git reset --hard" in text:
            return GuardDecision(
                verdict="escalate",
                rule_id=self.guard_id,
                reason="Hard reset requires explicit human approval.",
            )
        return GuardDecision(verdict="allow", rule_id=self.guard_id, reason="")


class CleanCloseGate:
    gate_id = "demo.require_group"

    def audit_close(self, target: Target, signals: Mapping[str, Any]) -> CloseAudit:
        if target.group == "protected":
            item = CloseCheckItem(
                name="protected_group",
                verdict="HOLD",
                detail="Terminals in group 'protected' require --force to close.",
            )
            return CloseAudit.combine((item,))
        return CloseAudit(verdict="ALLOW")

    def post_close(self, target: Target) -> None:
        return None


class DemoPlugin:
    id = "demo.guardrails"
    api_version = PLUGIN_API_VERSION

    def register(self, registry: PluginRegistry) -> None:
        registry.register_signal_provider(BranchSignalProvider())
        registry.register_policy_guard(ConfirmDeleteGuard())
        registry.register_close_gate(CleanCloseGate())


def create_plugin() -> DemoPlugin:
    return DemoPlugin()
```

`~/.config/hc-commander/config.toml`에 등록한 뒤 확인합니다.

```toml
[plugins]
paths = ["/path/to/my_plugins:git_guard_plugin:create_plugin"]
```

```sh
hcc plugin doctor
hcc plugin list
hcc plugin signals
```

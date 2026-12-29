---
name: cross-review
description: 구현 주체와 반대 모델로 교차 리뷰한다 (Claude 작성→Codex, Codex 작성→Claude). 작업 단위 승인 재사용, 근거 검증, 수정분 재리뷰, 유효한 지적이 이어지는 동안 반복(안전 한도 10라운드).
user-invocable: true
allowed-tools: Bash, Read, Grep, Glob, Edit
effort: high
---

## 호출 시점

관련 테스트를 통과한 구현 작업을 마무리하기 직전, 커밋 전에 한 번 실행한다.
**리뷰 대상은 스테이징된 diff(HEAD → index)뿐이다** — save.sh가 커밋하는 것과 정확히 같다.
먼저 이 작업 단위의 파일만 `git add <paths>`로 스테이징한다. 다른 세션의 미스테이징 변경,
untracked 파일은 리뷰에도 커밋 게이트에도 들어가지 않는다. 다른 작업이 index에 섞여 있으면
`git restore --staged <paths>`로 빼고 리뷰한다. 아무것도 스테이징하지 않으면 exit 2로 끝난다.
문서만 고친 작업은 생략할 수 있지만 에이전트 지침·실행 설정은 구현 변경으로 취급한다.
작은 인증·권한·설정 변경도 파일 수나 줄 수로 생략하지 않는다.

## 주석 리뷰 (첫 리뷰 전)

코드 리뷰어(codex)는 주석을 보지 않는다. 스테이징 직후, 첫 리뷰 전에 한 번 실행한다:

```bash
uv run -q --script ~/.claude/scripts/comment_review.py --cached
```

foreground, `timeout: 300000`. 스테이징된 diff가 추가한 주석만 본다. comment-guard 규칙에 걸린
것과 Haiku·Sonnet이 둘 다 trim/delete로 본 것을 목록으로 낸다(exit 1). 각 항목을 코드와 대조해
타당한 것만 지우거나 제안 문안을 참고해 줄인 뒤 다시 `git add` 한다. 원인을 모르는 기존 주석과 타당하지
않은 지적은 그대로 두고 brief에 한 줄로 남긴다. 권고 단계라 승인과는 무관하다. exit 2(모델 호출 실패)는
보고만 하고 리뷰를 이어간다. 문서만 바꾼 작업은 생략한다. 같은 index로 다시 돌릴 필요는 없다.

## 변경분 뮤테이션 (첫 리뷰 전)

테스트가 이번 변경의 회귀를 실제로 잡는지 본다. 스테이징된 프로덕션 코드 줄에 연산자 뮤턴트를 만들어
제자리에 쓰고, 이 작업 단위를 덮는 테스트 명령을 돌린다:

```bash
python3 ~/.claude/scripts/mutate_changed.py --cmd "<이 변경을 덮는 가장 좁은 테스트 명령>"
```

foreground, `timeout: 900000`. 실행 중에는 그 저장소의 파일을 편집하지 않는다(뮤턴트가 제자리에 쓰인다). `--cmd`는 저장소 루트에서 실행되며 전체 스위트가 아니라 이 변경을 덮는
패키지·파일만 돈다(`cargo test -p x`, `go test ./pkg/x`, `pnpm vitest run path`). 기본 상한은 뮤턴트
15개·600초이고 넘친 개수를 알려 준다. 작업 트리와 index가 다른 파일은 건너뛴다.
생존자(exit 1)를 하나씩 코드와 대조한다:

- 사용자에게 보이는 동작이 바뀌는데 아무 테스트도 실패하지 않으면 빈틈이다. Tests 규칙(지키는 계약,
  실패시킬 회귀, 기존 테스트가 놓치는 이유)을 통과하는 경우에만 기존 테스트에 케이스를 더하고 다시 `git add` 한다.
- 결과가 같은 변형(동치), 로그·메시지 문구만 바뀌는 것은 테스트를 더하지 않는다. brief에 `생존: file:line 연산자 — 동치/문구`로
  한 줄씩 남겨 리뷰어가 판정하게 한다. 점수나 개수는 brief에 쓰지 않는다.

exit 2(기준 실행 실패, 남은 백업, 실행 중 파일·index 변경)는 원인을 보고하고 리뷰는 이어간다. 남은 백업은
`--restore`로 되돌린다. 테스트만 바꾼 작업, 문서·설정만 바꾼 작업, 테스트 명령이 없는 저장소, 지원 확장자 밖의 코드만 바뀐 작업("Nothing to
mutate")은 생략하고 이유를 한 줄 남긴다.
권고 단계라 승인과는 무관하다. 리뷰 라운드마다 다시 돌리지 않는다.

## 미사용 코드 (첫 리뷰 전)

이번 변경이 호출하는 곳 없는 코드를 남기는지 본다. 언어 도구 없이 git만 쓰므로 Go·TS·Kotlin·Rust·Swift·
Python·셸, 단일 저장소와 모노레포에서 같은 명령이다:

```bash
python3 ~/.claude/scripts/unused_changed.py
```

foreground, 보통 수 초. 네 가지를 낸다(exit 1): 추가했는데 다른 코드가 이름을 부르지 않는 정의, 테스트만
부르는 정의(테스트용 seam), 이번 변경이 마지막 프로덕션 호출을 지워 고아가 된 기존 정의, 새로 넣은
미사용 경고 억제(`allow(dead_code)`, `@Suppress("unused")`, `nolint:unused`, eslint `no-unused-vars`).
이름으로만 맞추므로 각 항목을 코드와 대조한다:

- 쓰는 곳이 없으면 지운다. 테스트만 부르는 seam은 테스트를 공개 경계로 옮기거나 seam을 지운다. 고아가 된
  정의는 같이 지운다. 고친 뒤 다시 `git add` 한다.
- 라이브러리 공개 API, 리플렉션·DI·라우팅처럼 이름 없이 불리는 진입점, 다음 작업 단위에서 쓸 코드는 두고
  brief에 `미사용: file:line name — 이유`로 한 줄 남긴다.

exit 2(git grep 실패·시간 초과)는 보고하고 리뷰를 이어간다. 권고 단계라 승인과는 무관하고, 리뷰
라운드마다 다시 돌리지 않는다.

## Rust lint (첫 리뷰 전, 스테이징한 .rs가 있을 때)

개인 lint 묶음(`scripts/rust-lints/lints.toml`)을 index 사본에 돌려 컴파일 에러와 스테이징한 줄의 lint를 본다:

```bash
python3 ~/.claude/scripts/rust_lints.py check --cached
```

foreground, `timeout: 600000`. 변경된 패키지마다 `cargo clippy --all-targets`를 실제 target 디렉터리로 돌리고,
결과를 이 HEAD/index 쌍에 기록한다. **pre-commit-gate는 .rs가 스테이징된 커밋을 이 기록이 0이나 2일 때만 통과시킨다.**

- exit 1: 컴파일 에러(어느 파일이든)와 스테이징한 줄의 lint를 고친다. 의도한 경우만
  `#[expect(clippy::<lint>, reason = "..")]`로 이유를 남긴다. `Could not check`(타임아웃, cargo 실패, clippy 없음)는
  원인을 고친다. 다시 `git add` 하고 exit 0이나 2가 될 때까지 돌린다.
- exit 2: 이 호스트에서 확인할 수 없는 것만 남았다(`Not verified on this host`: 컴파일되지 않는 cfg 파일, 시스템
  라이브러리가 없는 -sys 패키지). brief에 한 줄씩 남기고 리뷰를 이어간다.
- `Added allow()` 목록은 권고다. `allow` 대신 이유를 남긴 `expect`로 바꾸거나 brief에 이유를 남긴다.

규칙과 근거는 `~/.claude/profile/110-rust-patterns.md`. mutate_changed와 동시에 돌리지 않는다. index를 바꾸면 다시 돌린다.

## 첫 리뷰

구현 주체에 따라 리뷰어를 **명시적으로** 선택한다:

- Claude가 구현 → `REVIEWER=codex`
- Codex가 구현 → `REVIEWER=claude`

`~/.claude/state/codex-delegate-pending-<repo-hash>`가 있으면 부모와 위임자의 코드가
섞일 수 있으므로 **Claude와 Codex 양쪽**을 같은 스테이징 tree로 리뷰시킨다.
위임 작업이 끝난 뒤 `--reviewer claude`, `--reviewer codex`를 각각 실행한다.
한쪽 APPROVED만으로는 커밋 게이트가 열리지 않는다.
수정으로 스테이징 tree가 바뀌면 양쪽 모두 새 내용에 대한 승인이 필요하다.

모든 호출에 `--reviewer "$REVIEWER"`를 전달한다. `codex-review.sh`는 호환성을 위해
이름만 유지한 공통 엔진이다. 기본값 codex에 의존하지 않는다. 선택한 CLI 실행·인증에
실패하면 오류를 보고하고 멈춘다. 같은 모델 리뷰로 조용히 대체하지 않는다.
Claude 리뷰어는 Read/Glob/Grep만 제공하고 Bash·Edit·Write·MCP·훅·다른 스킬은 로드하지 않는다.
관련 파일은 직접 읽지만 테스트 실행은 구현 주체가 맡고 리뷰어는 그 결과를 검증한다.

현재 저장소와 세션 ID를 확인한다. `--session`은 HEAD → index만 검토하므로 기준점·`--base`가
필요 없다(`--base`를 주면 거부한다).

```bash
. "$HOME/.claude/hooks/_lib.sh"
REPO_ROOT=$(git rev-parse --show-toplevel)
REPO_HASH=$(repo_hash "$REPO_ROOT")
INTENT_MARKER="$HOME/.claude/state/intent-active-${SESSION_ID}-${REPO_HASH}.path"
```

활성 intent가 있으면 `--intent-file`로 전달한다. 없으면 150단어 이하의 brief 파일에
요구사항만 쓴다: 원래 사용자 요청, 수용 기준, 범위 밖, 의도적으로 정한 트레이드오프, 미구현 사항.
"모든·항상·절대" 같은 절대적 요구에는 지원 범위(입력 형식, 문법, 값 범위)를 함께 적는다.
리뷰어는 그 범위 밖 반례를 CRITICAL로 올리지 않는다.
작성자의 자기 평가("안전하다", "검증했다", 구현이 옳은 이유)는 쓰지 않는다. 리뷰어를 그 프레임에 묶는다.
테스트는 주장 대신 실행한 명령과 exit code로만 적는다. 테스트를 `verify.py run`으로 돌렸으면 같은 스테이징 내용의
기록을 스크립트가 리뷰어에게 직접 보낸다(`verify.py status`로 미리 볼 수 있다). 다음 세 가지를 한 줄씩 적고, 없으면 "없음"과 이유를 쓴다:
운영에서 만나는 가장 큰 입력(메모리·시간·쿼리 수), 바뀐 동작에 기대는 쪽(호출자·저장된 데이터·다른 플랫폼), 실제 환경에서 확인한 방법. 임시 파일은 저장소 밖에 둔다.

```bash
bash ~/.claude/scripts/codex-review.sh --reviewer "$REVIEWER" --session "$SESSION_ID" --intent-file "$INTENT_FILE"
# intent가 없는 경우
bash ~/.claude/scripts/codex-review.sh --reviewer "$REVIEWER" --session "$SESSION_ID" --context-file "$BRIEF"
```

Bash 호출은 foreground, `timeout: 600000`을 사용한다. Round 1에는 `--resume`을 붙이지 않는다.
`--uncommitted`·기본(branch) 모드는 참고용 리뷰이며 커밋 승인을 발급하지 않는다.
`--files`와 `--focus`는 부분 검토이며 커밋을 위한 전체 승인을 발급하지 않는다.

## 지적 처리와 재리뷰

- exit 0: APPROVED. 같은 코드로 커밋할 때 추가 리뷰하지 않는다.
- exit 1: REVISE. 각 CRITICAL을 원래 요청·관련 코드·재현 결과로 검증한다.
- exit 2: 실행 오류·변경 경합·라운드 한도. 원인을 보고하며 승인으로 취급하지 않는다.

각 지적을 `수용 / 근거 있는 반박 / 사용자 판단 필요`로 분류한다.
수용한 지적은 최소 수정하고 관련 테스트를 실행한 뒤 **다시 `git add`** 한다(재리뷰도 index를 본다). INTENT-MISMATCH도 먼저
요청과 소유권을 확인한다. 태그만 보고 기능을 추가하거나 타 작업의 변경을 revert하지 않는다.
스타일·네이밍·추후 개선·커버리지 요구는 기존 AGENTS.md 억제 규칙을 따른다.

저장소 밖 response 파일에 지적 ID, 처리 판단, 코드 근거, 수정 경로, 실행한 테스트 결과를 기록한다.
반박은 `file:line` 인용으로 근거를 댄다. 사용자 판단이 필요한 지적은 `OWNER-DECISION`으로 표시한다.
리뷰어는 이를 승인을 막지 않는 `## OWNER DECISION`으로 옮기고, 사용자에게는 최종 보고에서 묻는다.

같은 종류의 엣지 케이스가 두 번째 나오면(또 다른 문법 변형, 또 다른 극단값) 또 패치하지 않는다.
접근을 바꾸거나(실제 파서·도구 출력 사용, 코드를 지우거나 범위를 좁히기) 지원 범위를 response에 명시한다.
brief는 고치지 않는다. brief가 바뀌면 context hash가 달라져 라운드 1부터 다시 시작하고 이전 지적 기록을 잃는다.
리뷰어가 `class remains:`로 알려준 종류도 같다.
원래 intent/brief는 유지하고, 같은 명령에 다음 인자를 추가한다:

```bash
bash ~/.claude/scripts/codex-review.sh --reviewer "$REVIEWER" --session "$SESSION_ID" --context-file "$BRIEF" \
    --resume --response-file "$RESPONSES"
```

재리뷰는 직전 스테이징 tree 이후 diff와 response만 전달한다. 관련 호출자 검토는 허용한다.
컨텍스트가 달라졌거나 thread가 없으면 전체 리뷰로 전환한다.
같은 미완료 작업을 다시 호출하면 자동으로 resume한다. 라운드 수 자체로 멈추지 않는다 — 매 라운드 지적이
검증된 유효·범위 내 지적이면 수정하고 계속 재리뷰한다. 다음 경우에만 자동 루프를 멈추고 양쪽 근거를 사용자에게 제시한다:

- 같은 CRITICAL이 수정·반박 후에도 반복된다. 스크립트가 파일과 문구로 비교해
  `⚠ DISPUTED`(response 이후 반복) 또는 `⚠ finding repeated`를 출력한다. 줄 번호가 바뀌어도 잡힌다.
- 남은 지적이 전부 무효이거나 범위 밖이다(직전 수정과 무관한, 이번 변경이 건드리지 않은 코드의 새 지적).

`CODEX_REVIEW_MAX_ROUNDS`(기본 10, `0`=무제한)는 반복 감지를 놓쳤을 때의 폭주 방지 장치일 뿐이다.
한도에 걸리면 보고한다. 한도를 우회하려고 fresh로 다시 시작하지 않는다.

## 승인과 보고

승인은 저장소·리뷰어·(HEAD tree, index tree) 쌍에 묶인다(`reviewed-<repo-hash>-<index-tree>`).
세션에는 묶이지 않으므로 어느 세션이 리뷰했든 같은 스테이징 내용이면 커밋할 수 있고,
세션끼리 승인을 덮어쓰지 않는다. 다른 모델의 재시도 스레드는 재사용하지 않는다.
위임 작업에서는 동일 tree에 대한 양쪽 승인을 합쳐 전체 승인을 완성하며, 리뷰어를 바꿔도
같은 tree에 승인이 추가될 뿐이다.
미스테이징 편집은 승인을 무효화하지 않는다. index나 HEAD가 바뀌면(추가 `git add`, 다른 커밋)
승인이 맞지 않게 되어 재리뷰가 필요하다.
`touch reviewed-*`는 승인으로 인정하지 않는다. 전역 opt-out은 기존
`~/.claude/state/auto-review-disabled`이며 사용자가 요청한 경우에만 사용한다.

사용자 언어로 최종 판정, 라운드 수, 수용한 수정, 테스트 결과, 남은 판단 사항만 간결하게 보고한다.
사용량은 Codex의 `~/.claude/state/codex-usage.jsonl`, Claude의
`~/.claude/state/claude-review-usage.jsonl`에 각 CLI가 제공한 정보로 기록된다.
`usage_reported=false`인 호출의 0은 사용량 미확인이며 무료 실행을 뜻하지 않는다.
실제 모델을 CLI가 알려주지 않으면 `actual_model=null`로 남긴다.

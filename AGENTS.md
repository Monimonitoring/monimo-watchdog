# AGENTS.md — 작업을 시작하기 전에 읽는 파일

> **사람이든 AI 도구든, 이 레포에서 무언가를 고치기 전에 이 파일을 먼저 읽는다.**
> 여기에는 레포 구조, 깨면 안 되는 규칙, 지금까지 한 일, 지금 막혀 있는 것이 들어 있다.
>
> 작업을 끝내면 **§5(지금까지 한 일)와 §6(막혀 있는 것)을 갱신해서 같은 PR 에 넣는다.**

## 0. 정본이 어디인가

| 무엇 | 정본 |
|---|---|
| 설계 결정(ADR) — Watchdog 은 `#01` `#13` `#18` `#41` | `monimo-backend` 레포 `docs/design/01-decisions.md` |
| 한 주기 · 로컬 실행 · 환경변수 · 배포 | 이 레포 `README.md` |
| 카나리 조회 문 명세 (`GET /api/v1/internal/canary/freshness`) | `monimo-backend` 레포 `docs/design/web-v2/api-spec.md` (사본) · 노션 「API 명세」(정본) |
| 카나리 표식이 저장되는 자리 | `monimo-backend` `AGENTS.md` §6 — CH `spans.attributes['monimo.canary']` |

## 1. 레포 한눈에

**Watchdog.** 우리 관제 스택 *바깥*(AWS Lambda)에서 1분마다 쇼핑몰에 카나리 주문 1건을 넣고, 그 신호가 에이전트 → Collector → Kafka → Ingester → ClickHouse → API server 를 실제로 끝까지 지나갔는지 묻는다. 스택이 통째로 죽어도 알림이 가야 하므로 스택 안에 두지 않는다 (ADR `#01` `#13`).

Python 3.13 · 표준 라이브러리만 · Terraform · AWS Lambda · EventBridge Scheduler. 배포는 `src/` 를 zip 으로 묶어 올리는 것이 전부다.

| 폴더 | 하는 일 |
|---|---|
| `src/handler.py` | 한 주기를 조립한다. 환경변수를 `Config` 로 읽고 아래 둘을 차례로 부른다 |
| `src/canary.py` | `traceparent` 생성 · `tracestate: monimon=canary` · 쇼핑몰 주문 호출 · 신선도 조회 |
| `src/notify.py` | Slack 웹훅 · Healthchecks.io 핑 |
| `tests/` | pytest. 바깥 네트워크(AWS · 쇼핑몰 · Slack)를 타지 않는다 |
| `scripts/run-local.sh` | 로컬 전용. 1분마다 한 주기를 부른다 — 운영에서 EventBridge 가 하는 일 |
| `infra/` | Terraform — Lambda · EventBridge Scheduler · IAM · 로그 그룹. 기본값 없음 |
| `.github/workflows/` | `ci`(pytest + `terraform fmt` · `validate`) · `deploy`(main 의 `src/` 변경 → zip 교체) · 라벨 · Slack |

## 2. 깨면 안 되는 규칙

- **표준 라이브러리만 쓴다.** `requirements-dev.txt` 는 테스트용이다. 의존성을 넣으면 zip 배포가 깨지고 Lambda 레이어가 필요해진다.
- **판정하지 않는다.** `fresh` 는 API server 가 낸다. 기준값(`MONIMO_CANARY_THRESHOLD_SEC`)은 API server 쪽 설정이다. Watchdog 에 판정 로직을 넣으면 기준을 조일 때마다 Lambda 를 다시 배포해야 한다.
- **기다리지 않는다.** 조회에서 보이는 것은 직전 주기(60초 전)의 카나리다. 내 것이 도착하기를 기다리면 Lambda 가 30~60초를 붙잡아 상주 서버와 다를 게 없어진다.
- **`tracestate` 는 `traceparent` 와 짝으로만 보낸다.** 혼자 보내면 버려진다. 값 `monimon=canary` 는 Collector 샘플링 예외(backend `#46`)와 적재 표식(backend `#58`, ADR `#41`)이 그대로 읽는 약속이다. 바꾸면 카나리가 1% 샘플링에 걸려 사라진다.
- **테스트는 네트워크를 타지 않는다.** CI 가 AWS 에도 쇼핑몰에도 닿지 않는다.
- **인프라는 Terraform 으로만 바꾼다.** 일정 · IAM · 환경변수를 콘솔에서 고치면 다음 `apply` 가 되돌린다. `deploy.yml` 은 코드(zip)만 교체한다.
- **비밀값은 레포에 올리지 않는다.** `.env.example` · `terraform.tfvars.example` 에 이름만 둔다. AWS 는 영구 키가 아니라 GitHub Actions OIDC 로 역할을 빌린다. 레포는 퍼블릭이다.
- **쇼핑몰 주문 API 모양(`SHOP_ORDER_URL` · 본문)은 `monimo-shop` 과의 약속이다.** 바뀌면 shop 담당(승조)이 알려 주기로 했다 — 받으면 `src/canary.py` 의 `ORDER_BODY` 를 같은 PR 에서 맞춘다.

## 3. 작업 흐름

1. GitHub 이슈를 만든다. 제목은 커밋 형식과 같게 (`feat: ...`).
2. 브랜치를 판다. `feat/<이슈번호>-<설명>` · `fix/<이슈번호>-<설명>` · `chore/<설명>`. **`origin/develop` 에서 새로 판다.**
3. 커밋 메시지는 `<타입>: <요약> (#이슈)`. 타입은 feat · fix · docs · chore · refactor · test · ci. **모듈이 하나라 범위를 붙이지 않는다.**
4. PR 의 base 는 `develop`. `main` · `develop` 직접 push 는 막혀 있다. `main` 은 배포 단위로 `develop` 에서 한 번에 올린다.

CI 는 **test**(pytest) 와 **terraform**(`fmt -check` · `init -backend=false` · `validate`) 두 개를 돈다. state 에 닿지 않으므로 PR 에서 돌려도 안전하다. `main` 에 `src/` 가 바뀌어 올라가면 `deploy.yml` 이 zip 을 다시 올린다 — 단, 레포 Variable `LAMBDA_FUNCTION_NAME` 이 비어 있으면 통째로 건너뛴다.

## 4. 담당

| 폴더 | 담당 |
|---|---|
| 전체 | 재범 `@jaebeom79` |
| `infra/` · `.github/` | 재범 · 승조 `@SeungJo-02` (배포 · CI 는 같이 본다) |

## 5. 지금까지 한 일

- 레포 초기 구성 — README · LICENSE · PR 템플릿 · CODEOWNERS, PR 라벨 자동화 + 머지 Slack 알림 (`#1`), `.env.example` (`#2`), CODEOWNERS 담당 확정 (`#3`)
- **`#4`** 카나리 한 주기 — `traceparent` 주입 · `tracestate: monimon=canary` · 쇼핑몰 주문 1건 · `GET /api/v1/internal/canary/freshness` 조회 · `fresh` 가 false 면 Slack · 끝나면 Healthchecks.io 핑. 기다리지 않고 판정하지 않는 구조로
- **`#5`** Terraform — Lambda · EventBridge Scheduler(1분, **꺼진 채로 생성** `schedule_enabled = false`) · IAM · 로그 그룹. GitHub Actions OIDC 로 역할을 빌려 `deploy.yml` 이 zip 을 교체
- **`#8`** 라벨러 3개를 한 워크플로로 합침 — 따로 돌면 `type` 라벨이 지워지는 문제
- **`#9`** develop 브랜치 전략 — 워크플로 트리거 `[main, develop]`, 기여 규칙
- **`#12`** `AGENTS.md` · `CLAUDE.md`, README 「AI 와 일한 방법」 절(승조가 맡은 부분만), `docs/prompts/`. 하네스 정본은 backend `docs/seungjo/harness.md` 한 곳
- **`#13`** 카나리 주문을 게이트웨이(8090) · 재고 있는 상품 `P-100` 으로, 리전 서울 권장 (`#14`). 카나리가 한 건도 없을 때 문구의 `None초 전` 제거 (`#15` · `#16`)
- **`#20`** 한 주기에 **자기 점검** 단계 — 카나리 뒤에 `GET /api/v1/internal/self-check`(backend `#226`)를 불러 PG 두드림 · Detector · Collector 낡음 게이지(ADR `#54`) 중 `ok=false` 인 항목마다 Slack 한 줄(한 메시지). 카나리 결과와 따로 본다 : backend `#208` ⑥ 실측에서 PG 를 멈추자 Detector · Notifier 가 PG 에 막혀 경보 0건이었고 probe · 카나리도 PG 를 안 봐서, 밖(Lambda)에 있는 Watchdog 이 그 눈이 됐다. 조회가 터지면 `UNREACHABLE` 로 따로 알린다
- 2026-10-26 문서 · 주석의 우리말 조어를 현업 이름으로 바꿨다 (backend `#240` · ADR `#73`).
- 2026-10-26 코드 안 문자열도 같은 이름으로 바꿨다 (backend `#241`) : Slack 경보의 「파수꾼」 을 `Watchdog` 으로, 항목은 「Detector 평가」 · 「Collector 비율 갱신」 · Terraform 변수 설명. 그때 머리말 `:rotating_light: Watchdog —` 은 `#26` 에서 `[PROBLEM]` · `[RECOVERED]` 틀로 바뀌어 지금은 없다. 지금 머리말은 `[monimo-watchdog]` 다 (`#28`)
- **`#24`** 자기 점검에 Notifier 둘 (backend `#267`) — 낡음 게이지 `notifier`(큐 읽기 멈춤)와 발송 큐 `outbox`(PENDING · IN_FLIGHT 중 가장 오래된 줄 나이 · 최근 FAILED 수). 게이지는 큐 읽기 성공이라 웹훅이 틀려도 작게 남아 발송 큐를 따로 본다. 응답에 없는 항목은 건너뛴다 : 옛 API server 에서 「못 읽음」 으로 울리지 않게
- **`#26`** 상태 기억 — 지난 주기 결과를 DynamoDB 항목 하나(로컬 파일 · 테스트 메모리)에 두고 바뀐 항목만 Slack 으로 : 문제는 `[PROBLEM][심각도] 이름 — 값 · 뜻 (감지)` 한 번, 풀리면 `[RECOVERED] 이름 — 복구 (감지, 복구, 걸린 시간)` 한 번. 항목마다 심각도 · 뜻 한 줄. 조회가 터져 알 수 없는 항목은 지난 상태를 그대로 두고, 저장소가 없거나 못 읽으면 현재 문제를 전부 다시 알린다. Terraform 에 표 `monimo-watchdog-state` · GetItem · PutItem · `STATE_TABLE`
- **`#28`** Slack 문구 · Ingester 항목 · 두 주기 연속 규칙 — ① 보이는 시각(감지 · 복구 · 카나리 마지막 신호)만 한국 시각 `2026-10-29 21:33:00 KST`(초까지, API server 의 나노초는 버린다). 저장 · 걸린 시간 계산은 UTC 그대로 ② 줄마다 머리말 `[monimo-watchdog]` ③ 에러 단어를 한글 + 영어로 : `관리 포트 접속 못 함 (unreachable)` · `5초 안에 응답 없음 (timeout, 5003ms)` · `응답 없음 (TimeoutError)` · `접속 못 함 (ConnectionError)`. 모르는 예외 이름은 영어 그대로. `urlopen` 이 접속 실패를 `URLError` 로 싸서 던지므로 벗겨서 안의 이름으로 본다 ④ 자기 점검 조회가 실패한 줄에 그 주기에 확인 못 한 항목(`SELF_CHECK_ITEMS`) ⑤ 자기 점검 `ingester`(backend `#290` · ADR `#75` · `#77`) : `unreachable` 접속 못 함 · `stale` 랙을 N초째 못 잼 · error 없음 토픽이 N초째 밀림, M건. 기준값은 응답의 `max_sec` · `refresh_max_sec` 그대로. 응답에 없으면 건너뛴다 ⑥ **두 주기 연속 규칙** : 한 번 접속에 실패한 것(주문 · 신선도 조회 · 자기 점검 조회, Detector · Collector · Notifier · Ingester 의 `unreachable`)은 처음엔 상태의 `pending` 에만 두고, 다음 주기도 같으면 처음 본 시각으로 `[PROBLEM]`, 그 사이 정상이 되면 `[RECOVERED]` 없이 지운다. 조회 실패로 그 항목을 못 본 주기가 끼면 연속이 아니라 대기를 새로 시작한다. 배포 · 재시작의 몇 초 공백에 우연히 물어 울리는 것을 막는다(backend `AGENTS.md` §6). 게이지 기준 넘김 · Ingester `stale` · 밀림 · PG · 발송 큐의 timeout · 예외 · 카나리 끊김은 이미 오래 이어진 것이거나 배포 탓이 아니라 바로 보낸다. 대가로 진짜 죽은 것도 접속 실패면 한 주기(약 1분) 늦게 온다. `pending` 칸이 없는 `#26` 상태도 그대로 읽고, 기억을 못 읽거나 못 쓰면 대기 없이 바로 보낸다(대기를 써 두지 못하면 두 번째를 알아볼 수 없어 영영 조용해진다)
- 2026-12-08 PR 라벨 워크플로 트리거를 `pull_request_target` → `pull_request` 로 바꿨다 (`#28` 에 함께). GitHub 가 2026-12-02 부터 공개 레포의 `pull_request_target` 을 기본으로 막아 `#30` 의 라벨 작업이 `startup_failure` 로 시작도 못 했다(backend 도 12/3 부터 같다). 비밀값 없이 `GITHUB_TOKEN` 만 쓰므로 `pull_request` 로 된다. 포크 PR 은 토큰이 읽기 전용이라 라벨이 안 붙는다
- **`#29`** 로컬 실행은 운영 신호와 구분한다 — Lambda 밖(`AWS_LAMBDA_FUNCTION_NAME` 없음)이면 Slack 머리말 뒤에 `[TEST]`, 핑은 `PING_URL` 대신 `TEST_PING_URL`(Healthchecks 테스트용 체크 `monimo-watchdog-test`, 비면 안 보냄). 설정값으로 가르지 않는다 : 빠뜨리면 로컬 글이 운영 경보처럼, 또는 운영 경보가 테스트처럼 보인다. 계기는 `#28` 을 실제 `#watchdog-alert` 로 확인하려다 로컬 글이 운영 경보와 똑같이 생긴 것 · 로컬 `.env` 의 운영 핑 주소가 Dead Man's Switch 를 속일 수 있는 것.
- **`#33`** `scripts/run-local.sh` — 로컬에는 1분마다 깨워 줄 것이 없어 `.env` 를 읽고 Lambda 와 같은 진입(`run(Config.from_env(), store=state.from_env())`)으로 한 주기씩 부른다. 간격은 직전 주기 시작에서 60초(길면 남은 시간만 쉰다), `--once` 는 한 번. Ctrl+C 로 멈출 때 `TEST_PING_URL` 을 쓰고 있었으면 테스트 체크를 Pause 하라고 안내한다(안 하면 몇 분 뒤 DOWN). Docker · compose 에는 넣지 않았다 : 운영은 zip 이고 Watchdog 은 스택 바깥에 둔다(ADR `#01` · `#13`)
- **`#31`** Slack 전송이 실패하면 그 줄을 보낸 것으로 기억하지 않는다 — 전에는 기억을 먼저 저장해, 웹훅이 한 번 실패하면 그 `[PROBLEM]` 은 다시 안 가고 나중에 `[RECOVERED]` 만 갔다(`#28` 실제 채널 확인 때 드러남). 이제 보낸 뒤 실패하면 이번에 연 문제는 처음 본 시각의 대기로, 닫은 문제는 열린 채로 다시 저장해 다음 주기에 같은 줄을 보낸다. 그사이 풀린 문제는 알린 적이 없으니 조용히 지운다. 결과의 `sent` 는 실제로 보낸 줄 수
- **`#32`** 직전에 넣은 카나리가 없으면 카나리 끊김을 판정하지 않는다 — 조회는 직전 주기의 카나리를 보므로, Watchdog 이 3분 넘게 못 돌다 살아나면(일정 오류 · 배포 · 처음 켬) 수집 길이 멀쩡해도 첫 주기에 「카나리 끊김」 이 갔다(`#29` 확인 때 드러남). 상태에 `canary_sent_at`(주문 성공 시각)을 두고, `fresh=false` 인데 직전 카나리가 응답의 `threshold_sec` 안에 없으면 그 주기는 알 수 없음(`UNJUDGED`)으로 둔다. 진짜 끊김이면 한 주기 늦게 간다. 기억이 없으면 지금처럼 알린다

## 6. 지금 막혀 있는 것

| 무엇 | 누가 풀어야 하나 | 안 풀면 |
|---|---|---|
| 카나리 조회 문 `GET /api/v1/internal/canary/freshness` 가 API server 에 없다 | 조회 파트 (Nova) | **일정을 켤 수 없다.** 켜면 1분마다 오탐 Slack 이 하루 1,440번. 적재는 표식을 `attributes['monimo.canary']` 로 남기고 있으니(backend `#58`) 조회 문은 `mapContains(attributes, 'monimo.canary')` 기준으로 만들면 된다. 명세의 `service_name=canary-probe` 기준은 0건이 나온다(backend `AGENTS.md` §6) |
| 배포 변수가 비어 있다 — 레포 Secret `AWS_DEPLOY_ROLE_ARN`, Variable `AWS_REGION` · `LAMBDA_FUNCTION_NAME`, `terraform.tfvars`, backend 버킷 | 배포 (승조) + Watchdog (재범) | `terraform plan` 이 돌지 않고 `deploy.yml` 이 건너뛴다. AWS 계정이 정해져야 한다 |
| 명세는 "서비스 6개가 `/readyz` 를 연다" 고 적는데 Watchdog 은 Lambda 라 상주 문이 없다 | 팀 결정 (backend `02-open-questions.md`) | 화면 S10 「우리 서비스 6개」카드에서 Watchdog 줄을 어떻게 채울지 정해야 한다. Healthchecks.io 핑 상태를 대신 보여 주는 것이 한 방법 |
| EKS 의 API server 에 `MONIMO_INGESTER_MANAGEMENT_URL` 이 없다 (monimo-deploy `#31` 머지 전) | 배포 (승조) | EKS 에서 자기 점검 `ingester` 가 늘 `unreachable` 이라 두 번째 주기에 `[PROBLEM] Ingester 적재 밀림 — 관리 포트 접속 못 함` 이 한 번 가고 열린 채 남는다. 로컬 compose 에는 있다 |
| 카나리 주문이 쇼핑몰 MySQL 에 실제 줄로 남는다 | 쇼핑몰 (승조) · Watchdog (재범) | 하루 1,440건. 지금은 로컬이라 문제 없지만 배포 뒤에는 `productId = canary` 를 주기적으로 지우거나 쇼핑몰이 카나리 주문을 저장하지 않게 해야 한다 |

## 7. 참고

- 설계 문서: https://github.com/2026-techeer-project-team-b/monimo-backend/tree/HEAD/docs/design
- Collector → ClickHouse 가 이어져 있는지 로컬에서 보려면 `monimo-backend` 의 `scripts/check-pipeline.sh`

"""한 주기를 조립한다. 바깥과는 canary · notify · state 를 통해서만 말한다."""

import logging
import os
from datetime import datetime, timezone
from typing import NamedTuple, Optional

import canary
import notify
import report
import state

log = logging.getLogger(__name__)

logging.basicConfig(level=logging.INFO)
# Lambda 런타임이 루트 핸들러를 미리 달아 두어 위 줄이 아무 일도 하지 않는다. 평문 로그의
# 파이썬 런타임 기본 레벨은 WARN 이라, 직접 올리지 않으면 age_sec 이 CloudWatch 에 남지 않는다
logging.getLogger().setLevel(logging.INFO)


class Config(NamedTuple):
    shop_order_url: str
    api_server_url: str
    internal_token: str
    slack_webhook: str
    ping_url: str
    # False 면 Slack 머리말에 [TEST] 를 붙이고 핑은 test_ping_url 로 보낸다
    deployed: bool = False
    # Lambda 밖에서 핑할 Healthchecks 테스트용 체크. 비면 로컬은 핑하지 않는다
    test_ping_url: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            shop_order_url=os.environ["SHOP_ORDER_URL"],
            api_server_url=os.environ["API_SERVER_URL"],
            internal_token=os.environ["MONIMO_INTERNAL_TOKEN"],
            slack_webhook=os.environ["SLACK_WEBHOOK"],
            ping_url=os.environ["PING_URL"],
            # Lambda 런타임이 늘 넣는 값으로 가른다. 설정값으로 두면 빠뜨렸을 때 로컬 글이 운영 경보처럼, 또는 운영 경보가 테스트처럼 보인다
            deployed=bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME")),
            test_ping_url=os.environ.get("TEST_PING_URL", ""),
        )


def lambda_handler(event, context):
    return run(Config.from_env(), store=state.from_env())


def run(
    config: Config,
    send_order=canary.send_order,
    fetch_freshness=canary.fetch_freshness,
    fetch_self_check=canary.fetch_self_check,
    post_slack=notify.post_slack,
    ping=notify.ping,
    store=None,
    now: Optional[datetime] = None,
) -> dict:
    """결과를 돌려주되 던지지 않는다. 한 주기가 실패해도 다음 주기는 그대로 돈다.
    Slack 은 지난 주기와 달라진 항목만 : 문제가 생기면 [PROBLEM] 한 번, 풀리면 [RECOVERED] 한 번 (#26).
    한 번 접속에 실패한 것은 두 주기 이어져야 [PROBLEM] 이다. Slack 전송이 실패하면 그 줄은 보낸 것으로 기억하지 않는다 (#31)"""
    moment = report.stamp(now or datetime.now(timezone.utc))
    try:
        previous, remembered = _load(store)
        last_sent = (previous or {}).get("canary_sent_at")
        result, problems, flaky, unknown, sent_at = _observe(config, send_order, fetch_freshness, fetch_self_check, moment, last_sent, remembered)
        memory = (previous, remembered, sent_at or last_sent)
        lines, unsent = _reconcile(store, memory, problems, flaky, unknown, moment, report.header(config.deployed))
        delivered = bool(lines) and _quietly("Slack", post_slack, config.slack_webhook, "\n".join(lines))
        if lines and not delivered and unsent is not None:
            # 보낸 것으로 기억하면 그 [PROBLEM] 은 다시 안 가고 나중에 [RECOVERED] 만 간다
            _save(store, unsent)
        result["sent"] = len(lines) if delivered else 0
        return result
    finally:
        # 판정이 어떻게 끝났든 보낸다. 안 보내면 Healthchecks 가 Watchdog 이 죽은 것으로 본다.
        # 로컬은 운영 주소로 보내지 않는다 : 운영 Lambda 가 죽어도 로컬 핑 때문에 Healthchecks 가 살아 있다고 본다
        target = config.ping_url if config.deployed else config.test_ping_url
        if target:
            _quietly("Healthchecks 핑", ping, target)
        else:
            log.info("Lambda 밖이고 TEST_PING_URL 이 없어 핑하지 않는다")


def _observe(config, send_order, fetch_freshness, fetch_self_check, now, last_sent, remembered):
    """이번 주기에 본 것. problems = 문제인 항목(key → 상세), flaky = 그중 한 번 접속에 실패한 것(두 주기 규칙),
    unknown = 이번 주기에 알 수 없었던 항목(지난 상태를 그대로 둔다), sent_at = 이번에 카나리를 넣은 시각(못 넣었으면 None)"""
    problems, flaky, unknown = {}, set(), set()
    canary_result, sent_at = _canary(config, send_order, fetch_freshness, problems, flaky, unknown, now, last_sent, remembered)
    result = {"result": canary_result}
    # 카나리가 어떻게 끝났든 자기 점검은 따로 본다. 둘은 서로 다른 것을 잡는다 (파이프라인 vs PG · Detector · Collector · Notifier)
    result["self_check"] = _self_check(config, fetch_self_check, problems, flaky, unknown)
    return result, problems, flaky, unknown, sent_at


def _canary(config, send_order, fetch_freshness, problems, flaky, unknown, now, last_sent, remembered):
    try:
        traceparent = send_order(config.shop_order_url)
    except Exception as e:
        log.exception("카나리 주문 호출 실패")
        # 카나리를 못 넣었으니 조회하면 직전 주기 것이 잡혀 "정상"으로 오판한다
        problems["order"] = report.failure_detail("주문 호출 실패", e)
        flaky.add("order")
        unknown.update({"canary", "freshness"})
        return "ORDER_FAILED", None

    log.info("카나리 주문 전송 traceparent=%s", traceparent)

    try:
        freshness = fetch_freshness(config.api_server_url, config.internal_token)
    except Exception as e:
        log.exception("카나리 신선도 조회 실패")
        problems["freshness"] = report.failure_detail("조회 실패", e)
        flaky.add("freshness")
        unknown.add("canary")
        return "FRESHNESS_UNREACHABLE", now

    if freshness.get("fresh"):
        log.info("카나리 정상 age_sec=%s", freshness.get("age_sec"))
        return "FRESH", now

    # 조회는 직전 주기에 넣은 카나리를 본다. 그 사이 Watchdog 이 카나리를 안 넣었다면(쉬었다 돌아옴 · 처음 켬) 오래된 것이 당연해 끊김으로 못 친다.
    # 기억이 없으면 넣었는지 알 수 없으니 지금처럼 알린다 : 조용해지는 쪽으로 실패하지 않게
    if remembered and not _sent_within(last_sent, now, freshness.get("threshold_sec")):
        log.info("직전 카나리(%s)가 기준 %s초 안에 없어 이번 주기는 카나리를 판정하지 않는다", last_sent, freshness.get("threshold_sec"))
        unknown.add("canary")
        return "UNJUDGED", now

    problems["canary"] = report.stale_detail(freshness)
    return "STALE", now


def _sent_within(last_sent, now: str, threshold_sec) -> bool:
    """직전에 넣은 카나리가 기준(API server 가 준 threshold_sec) 안인가. 기준이 응답에 없으면 지금처럼 판정한다"""
    if threshold_sec is None:
        return True
    if not last_sent:
        return False
    return (report.parse(now) - report.parse(last_sent)).total_seconds() <= threshold_sec


def _self_check(config, fetch_self_check, problems, flaky, unknown) -> str:
    """PG · Detector · Collector · Notifier 가 멈췄는지, 발송 큐가 쌓이는지, 적재가 밀리는지 (backend #226 · #267 · #290).
    Detector 가 PG 에 막히면 경보 체계 전체가 조용해지고, Notifier 가 죽으면 그 사실을 알릴 것도 Notifier 라 밖에서 본다"""
    try:
        data = fetch_self_check(config.api_server_url, config.internal_token)
    except Exception as e:
        log.exception("자기 점검 조회 실패")
        problems["self_check"] = report.failure_detail("조회 실패", e)
        flaky.add("self_check")
        unknown.update(report.SELF_CHECK_ITEMS)
        return "UNREACHABLE"

    found = report.self_check_problems(data)
    problems.update(found)
    flaky.update(report.unreachable_items(data))
    log.info("자기 점검 %s %s", "문제 " + ",".join(found) if found else "정상", _summary(data))
    return "PROBLEM" if found else "OK"


def _reconcile(store, memory, problems: dict, flaky: set, unknown: set, now: str, header: str):
    """지난 주기와 비교해 바뀐 항목의 줄과, Slack 이 실패하면 저장할 상태(연 것은 처음 본 시각의 대기로, 닫은 것은 열린 채로)를 돌려준다.
    기억이 없으면(첫 주기 · 저장소 못 읽음 · 저장소 없음) 현재 문제를 전부 새로 알린다 — 조용해지는 쪽으로 실패하지 않게. flaky 는 처음 보면 대기로만
    기억하고, 다음 주기도 문제면 처음 본 시각으로 [PROBLEM], 정상이면 [RECOVERED] 없이 지운다 : 배포 · 재시작의 몇 초 공백에 우연히 물어 울리지 않게"""
    previous, remembered, canary_sent_at = memory
    was_active = (previous or {}).get("active") or {}
    # #26 이 저장한 상태에는 pending 칸이 없다
    was_pending = (previous or {}).get("pending") or {}
    active, pending, opened, closed = {}, {}, [], []
    for key in report.ITEMS:
        was, first = was_active.get(key), was_pending.get(key)
        if key in unknown:
            # 대기는 버린다 : 못 본 주기를 건너뛴 두 번은 연속이 아니다
            if was:
                active[key] = was
            continue
        if key not in problems:
            if was:
                closed.append((key, report.recovered_line(key, was["since"], now, header)))
            continue
        detail = problems[key]
        if was:
            active[key] = dict(was, detail=detail)
            continue
        since = first["since"] if first else now
        waiting = key in flaky and not first and remembered
        if waiting:
            pending[key] = {"since": since, "detail": detail}
        else:
            active[key] = {"since": since, "detail": detail}
        opened.append((key, report.problem_line(key, detail, since, header), waiting))
    if pending:
        log.info("대기 %s", ",".join(pending))
    # 대기를 써 두지 못하면 다음 주기에 두 번째를 알아볼 수 없어 영영 조용해진다. 그때는 대기 없이 바로 보낸다
    saved = _save(store, {"active": active, "pending": pending, "updated_at": now, "canary_sent_at": canary_sent_at})
    lines = [line for _, line, waiting in opened if not waiting or not saved] + [line for _, line in closed]
    if not saved:
        return lines, None
    sent_open = [key for key, _, waiting in opened if not waiting]
    unsent_active = {key: entry for key, entry in active.items() if key not in sent_open}
    unsent_active.update({key: was_active[key] for key, _ in closed})
    unsent_pending = dict(pending, **{key: active[key] for key in sent_open})
    return lines, {"active": unsent_active, "pending": unsent_pending, "updated_at": now, "canary_sent_at": canary_sent_at}


def _load(store):
    """(지난 상태, 기억을 읽었나). 표가 비어 있으면 (None, True) 다 : 기억은 되고 지난 것이 없을 뿐"""
    if store is None:
        return None, False
    try:
        return store.load(), True
    except Exception:
        log.exception("지난 상태를 못 읽음 — 기억 없이 간다 (현재 문제를 다시 알린다)")
        return None, False


def _save(store, snapshot: dict) -> bool:
    if store is None:
        return False
    return _quietly("상태 저장", store.save, snapshot)


def _quietly(what: str, call, *args) -> bool:
    """실패를 로그로만 남긴다. 알림 · 핑 · 저장이 터져도 나머지 주기는 끝까지 간다"""
    try:
        call(*args)
        return True
    except Exception:
        log.exception("%s 실패", what)
        return False


def _summary(data: dict) -> str:
    pg = data.get("postgres") or {}
    ages = " ".join(f"{key}_age={(data.get(key) or {}).get('age_sec')}" for key in report.AGE_ITEMS if key in data)
    outbox = data.get("outbox") or {}
    ingester = data.get("ingester") or {}
    return (
        f"pg_ms={pg.get('ms')} {ages} outbox_oldest={outbox.get('oldest_pending_sec')} outbox_failed={outbox.get('failed_recent')}"
        f" ingester_age={ingester.get('age_sec')} ingester_topic={ingester.get('topic')} ingester_refresh={ingester.get('refresh_age_sec')}"
    )

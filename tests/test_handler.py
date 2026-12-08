from datetime import datetime, timedelta, timezone

from handler import Config, run
from state import MemoryStateStore

# 운영(Lambda) 꼴 문구를 본다. 로컬 꼴([TEST])은 따로 본다
CONFIG = Config(
    shop_order_url="http://shop/api/orders",
    api_server_url="http://api",
    internal_token="token",
    slack_webhook="http://slack",
    ping_url="http://ping",
    deployed=True,
)

STALE = {"last_signal_at": "2026-10-01T00:00:00Z", "age_sec": 900, "threshold_sec": 180, "fresh": False}
FRESH = {"last_signal_at": "2026-10-01T00:00:00Z", "age_sec": 15, "threshold_sec": 180, "fresh": True}

# 자기 점검 응답 (backend #226 · #267 · #290). 여섯 다 ok
ALL_OK = {
    "postgres": {"ok": True, "ms": 3, "error": None},
    "detector": {"ok": True, "age_sec": 11.2, "max_sec": 180, "error": None},
    "collector": {"ok": True, "age_sec": 8.0, "max_sec": 180, "error": None},
    "notifier": {"ok": True, "age_sec": 2.5, "max_sec": 180, "error": None},
    "outbox": {"ok": True, "oldest_pending_sec": None, "failed_recent": 0, "max_sec": 180, "error": None},
    "ingester": {
        "ok": True, "age_sec": 0.0, "max_sec": 60, "topic": "raw.traces", "lag_records": 0.0,
        "refresh_age_sec": 4.1, "refresh_max_sec": 60, "error": None,
    },
}

T0 = datetime(2026, 10, 29, 12, 33, 0, tzinfo=timezone.utc)


def minutes(n: int) -> datetime:
    return T0 + timedelta(minutes=n)


def running() -> MemoryStateStore:
    """이미 돌던 Watchdog : 1분 전에 카나리를 넣었다. 빈 기억으로 시작하면 첫 주기는 카나리를 판정하지 않는다 (#32)"""
    return MemoryStateStore({"active": {}, "pending": {}, "updated_at": "2026-10-29T12:32:00Z", "canary_sent_at": "2026-10-29T12:32:00Z"})


class Spy:
    """부른 횟수만 센다. 네트워크를 타지 않는다"""

    def __init__(self, result=None, error=None):
        self.calls = []
        self._result = result
        self._error = error

    def __call__(self, *args):
        self.calls.append(args)
        if self._error:
            raise self._error
        return self._result


class BrokenStore:
    """저장소가 죽은 상황"""

    def load(self):
        raise ConnectionError("dynamodb down")

    def save(self, state):
        raise ConnectionError("dynamodb down")


def cycle(store, slack, *, freshness=FRESH, self_check=ALL_OK, order=Spy("tp"), at=T0, ping=None, config=CONFIG):
    """한 주기. 기본은 전부 정상"""
    fetch_freshness = freshness if isinstance(freshness, Spy) else Spy(freshness)
    fetch_self_check = self_check if isinstance(self_check, Spy) else Spy(self_check)
    return run(
        config,
        send_order=order,
        fetch_freshness=fetch_freshness,
        fetch_self_check=fetch_self_check,
        post_slack=slack,
        ping=ping or Spy(),
        store=store,
        now=at,
    )


def texts(slack: Spy) -> list:
    return [call[1] for call in slack.calls]


# ── 문제 · 복구를 한 번씩


def test_카나리가_끊기면_PROBLEM_한_줄_심각도와_뜻과_감지_시각이_있다():
    store, slack = running(), Spy()

    result = cycle(store, slack, freshness=STALE)

    assert result == {"result": "STALE", "self_check": "OK", "sent": 1}
    assert texts(slack) == [
        "[monimo-watchdog][PROBLEM][CRITICAL] 카나리 끊김 — 마지막 신호 2026-10-01 09:00:00 KST, 900초 전 (기준 180초)"
        " · 수집 길(shop → Collector → Kafka → Ingester → ClickHouse) 어딘가 멈춤 (감지 2026-10-29 21:33:00 KST)"
    ]


def test_같은_문제가_이어지면_다시_보내지_않는다():
    store, slack = running(), Spy()
    cycle(store, slack, freshness=STALE, at=minutes(0))

    result = cycle(store, slack, freshness=STALE, at=minutes(1))

    assert result["sent"] == 0
    assert len(slack.calls) == 1


def test_풀리면_RECOVERED_한_줄에_걸린_시간이_있다():
    store, slack = running(), Spy()
    cycle(store, slack, freshness=STALE, at=minutes(0))

    result = cycle(store, slack, freshness=FRESH, at=minutes(8))

    assert result == {"result": "FRESH", "self_check": "OK", "sent": 1}
    assert texts(slack)[1] == "[monimo-watchdog][RECOVERED] 카나리 끊김 — 복구 (감지 2026-10-29 21:33:00 KST, 복구 2026-10-29 21:41:00 KST, 8분)"
    # 복구 뒤에는 기억에서 지워져 다음 주기는 조용하다
    assert cycle(store, slack, at=minutes(9))["sent"] == 0


def test_전부_정상이면_처음부터_조용하다():
    store, slack = running(), Spy()

    result = cycle(store, slack)

    assert result == {"result": "FRESH", "self_check": "OK", "sent": 0}
    assert slack.calls == []
    assert store.state["active"] == {}


# ── 로컬에서 보낸 글은 운영 경보와 구분된다


def test_Lambda_밖에서_돌면_머리말_뒤에_TEST_가_붙는다():
    store, slack = running(), Spy()
    local = CONFIG._replace(deployed=False)

    cycle(store, slack, freshness=STALE, at=minutes(0), config=local)
    cycle(store, slack, at=minutes(8), config=local)

    assert texts(slack)[0].startswith("[monimo-watchdog][TEST][PROBLEM][CRITICAL] 카나리 끊김 — ")
    assert texts(slack)[1].startswith("[monimo-watchdog][TEST][RECOVERED] 카나리 끊김 — 복구")


def test_Lambda_인지는_런타임이_넣는_함수_이름으로_가른다(monkeypatch):
    for name, value in (("SHOP_ORDER_URL", "s"), ("API_SERVER_URL", "a"), ("MONIMO_INTERNAL_TOKEN", "t"), ("SLACK_WEBHOOK", "w"), ("PING_URL", "p")):
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("TEST_PING_URL", "http://test-ping")
    assert Config.from_env().deployed is False
    assert Config.from_env().test_ping_url == "http://test-ping"

    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "monimo-watchdog")
    assert Config.from_env().deployed is True


def test_핑은_Lambda_에서만_운영_주소로_로컬은_테스트_주소로_없으면_안_보낸다():
    # 로컬이 운영 주소로 핑하면 운영 Lambda 가 죽어도 Healthchecks 가 살아 있다고 본다
    local = CONFIG._replace(deployed=False)
    cases = (
        (CONFIG, [(CONFIG.ping_url,)]),
        (local._replace(test_ping_url="http://test-ping"), [("http://test-ping",)]),
        (local, []),
    )
    for config, expected in cases:
        heartbeat = Spy()
        cycle(running(), Spy(), ping=heartbeat, config=config)
        assert heartbeat.calls == expected, config


# ── 카나리 쪽 실패


def test_카나리가_한_건도_없어도_STALE_이고_문구에_None_이_없다():
    slack = Spy()
    none = {"last_signal_at": None, "age_sec": None, "threshold_sec": 180, "fresh": False}

    result = cycle(running(), slack, freshness=none)

    assert result["result"] == "STALE"
    assert "None" not in texts(slack)[0]
    assert "마지막 신호 없음 (기준 180초)" in texts(slack)[0]


def test_Slack_시각은_한국_시각_초까지이고_저장하는_시각은_UTC_그대로다():
    store, slack = running(), Spy()
    # API server 의 Instant 는 나노초까지 온다. 자정 넘김도 한국 날짜로
    nanos = dict(STALE, last_signal_at="2026-10-01T23:59:59.987654321Z")

    cycle(store, slack, freshness=nanos)

    assert "마지막 신호 2026-10-02 08:59:59 KST, 900초 전" in texts(slack)[0]
    assert store.state["active"]["canary"]["since"] == "2026-10-29T12:33:00Z"
    assert store.state["updated_at"] == "2026-10-29T12:33:00Z"


def test_주문이_실패하면_조회를_건너뛰고_두_주기째에_PROBLEM_이_가고_핑은_나간다():
    store, slack, heartbeat, freshness = running(), Spy(), Spy(), Spy(STALE)
    failing = Spy(error=ConnectionError())

    result = cycle(store, slack, order=failing, freshness=freshness, ping=heartbeat, at=minutes(0))
    cycle(store, slack, order=failing, freshness=freshness, at=minutes(1))

    # 조회했으면 직전 주기 카나리가 잡혀 "정상" 으로 오판했을 자리다
    assert result["result"] == "ORDER_FAILED"
    assert result["sent"] == 0
    assert freshness.calls == []
    assert texts(slack) == [
        "[monimo-watchdog][PROBLEM][CRITICAL] 카나리 주문 실패 — 접속 못 함 (ConnectionError) · 쇼핑몰 주문 API 가 안 받음"
        " · 신선도 조회는 건너뜀 (감지 2026-10-29 21:33:00 KST)"
    ]
    assert heartbeat.calls == [(CONFIG.ping_url,)]


def test_신선도_조회가_터지면_카나리_상태는_모르는_것으로_두고_복구로_치지_않는다():
    store, slack = running(), Spy()
    cycle(store, slack, freshness=STALE, at=minutes(0))

    result = cycle(store, slack, freshness=Spy(error=TimeoutError()), at=minutes(1))
    cycle(store, slack, freshness=Spy(error=TimeoutError()), at=minutes(2))

    assert result["result"] == "FRESHNESS_UNREACHABLE"
    assert texts(slack)[1] == (
        "[monimo-watchdog][PROBLEM][CRITICAL] API server 신선도 조회 실패 — 응답 없음 (TimeoutError)"
        " · 파이프라인이 아니라 API server 쪽일 수 있음 (감지 2026-10-29 21:34:00 KST)"
    )
    assert "canary" in store.state["active"]  # 끊김은 아직 열려 있다


# ── 자기 점검 쪽


def test_PG_만_멈추면_그_한_줄만_간다():
    slack = Spy()
    pg_down = dict(ALL_OK, postgres={"ok": False, "ms": 5003, "error": "timeout"})

    result = cycle(running(), slack, self_check=pg_down)

    assert result == {"result": "FRESH", "self_check": "PROBLEM", "sent": 1}
    assert texts(slack) == [
        "[monimo-watchdog][PROBLEM][CRITICAL] PostgreSQL 응답 없음 — 5초 안에 응답 없음 (timeout, 5003ms) · 경보 판정 · 설정 · 발송 전부 멈춤 (감지 2026-10-29 21:33:00 KST)"
    ]


def test_여러_항목이_한_번에_멈추면_한_메시지에_줄마다_심각도가_붙는다():
    slack = Spy()
    all_bad = {
        "postgres": {"ok": False, "ms": 5001, "error": "timeout"},
        "detector": {"ok": False, "age_sec": 251.4, "max_sec": 180, "error": None},
        "collector": {"ok": False, "age_sec": 300.0, "max_sec": 180, "error": None},
    }

    cycle(running(), slack, self_check=all_bad)

    assert len(slack.calls) == 1
    lines = texts(slack)[0].split("\n")
    assert lines[0].startswith("[monimo-watchdog][PROBLEM][CRITICAL] PostgreSQL 응답 없음 — 5초 안에 응답 없음 (timeout, 5001ms)")
    assert lines[1].startswith("[monimo-watchdog][PROBLEM][CRITICAL] Detector 평가 멈춤 — 251초째 (기준 180초) · 경보가 안 만들어짐")
    assert lines[2].startswith("[monimo-watchdog][PROBLEM][WARNING] Collector 비율 갱신 멈춤 — 300초째 (기준 180초) · 샘플링이 낡은 값으로 돔")
    # 줄마다 머리말이 붙어 Slack 에서 Watchdog 이 보낸 줄로 거를 수 있다. 이모지는 넣지 않는다
    assert all(line.startswith("[monimo-watchdog][PROBLEM][") for line in lines)


def test_Notifier_큐_읽기가_멈추면_경보가_안_나간다는_뜻이_붙는다():
    slack = Spy()
    stuck = dict(ALL_OK, notifier={"ok": False, "age_sec": 412.0, "max_sec": 180, "error": None})

    cycle(running(), slack, self_check=stuck)

    assert texts(slack) == [
        "[monimo-watchdog][PROBLEM][CRITICAL] Notifier 큐 읽기 멈춤 — 412초째 (기준 180초) · 경보가 Slack 으로 안 나감 (감지 2026-10-29 21:33:00 KST)"
    ]


def test_발송_큐가_쌓이면_적체_한_줄_실패만_있으면_실패_수만_못_보면_error():
    slack = Spy()
    backlog = dict(ALL_OK, outbox={"ok": False, "oldest_pending_sec": 301, "failed_recent": 2, "max_sec": 180, "error": None})
    failed_only = dict(ALL_OK, outbox={"ok": False, "oldest_pending_sec": None, "failed_recent": 1, "max_sec": 180, "error": None})
    unreadable = dict(ALL_OK, outbox={"ok": False, "oldest_pending_sec": None, "failed_recent": 0, "max_sec": 180, "error": "timeout"})

    cycle(running(), slack, self_check=backlog)
    cycle(running(), slack, self_check=failed_only)
    cycle(running(), slack, self_check=unreadable)

    assert "[monimo-watchdog][PROBLEM][CRITICAL] 발송 적체 — 미발송 가장 오래된 것 301초째 (기준 180초), 최근 실패 2건 · 경보가 Slack 으로 안 나감" in texts(slack)[0]
    assert "발송 적체 — 최근 실패 1건 (재시도 한도 도달)" in texts(slack)[1]
    assert "발송 적체 — 발송 큐 조회 응답 없음 (timeout)" in texts(slack)[2]
    assert all("None" not in t for t in texts(slack))


def test_응답에_notifier_outbox_ingester_가_없으면_옛_API_server_로_보고_건너뛴다():
    slack = Spy()
    before_267 = {k: v for k, v in ALL_OK.items() if k in ("postgres", "detector", "collector")}
    before_290 = {k: v for k, v in ALL_OK.items() if k != "ingester"}
    ingester_null = dict(ALL_OK, ingester=None)

    for old in (before_267, before_290, ingester_null):
        result = cycle(running(), slack, self_check=old)
        assert result == {"result": "FRESH", "self_check": "OK", "sent": 0}
    assert slack.calls == []


def ingester(**fields) -> dict:
    return dict(ALL_OK, ingester=dict(ALL_OK["ingester"], ok=False, **fields))


def test_Ingester_는_error_로_나눠_접속_못_함_랙_못_잼_밀림을_응답의_기준값으로_적는다():
    slack = Spy()
    unreachable = ingester(age_sec=None, topic=None, lag_records=None, refresh_age_sec=None, error="unreachable")
    stale = ingester(refresh_age_sec=95.3, refresh_max_sec=45, error="stale")
    behind = ingester(age_sec=124.6, max_sec=90, topic="raw.logs", lag_records=1834.0)

    store = running()
    cycle(store, slack, self_check=unreachable, at=minutes(0))
    cycle(store, slack, self_check=unreachable, at=minutes(1))
    # 랙을 못 잼 · 밀림은 이미 오래 이어진 것만 오므로 첫 주기에 바로 간다
    for data in (stale, behind):
        cycle(running(), slack, self_check=data)

    meaning = " · 새 신호가 ClickHouse 에 늦게 들어감 · 화면 · 경보가 늦음 (감지 2026-10-29 21:33:00 KST)"
    assert texts(slack) == [
        "[monimo-watchdog][PROBLEM][CRITICAL] Ingester 적재 밀림 — 관리 포트 접속 못 함 (unreachable)" + meaning,
        "[monimo-watchdog][PROBLEM][CRITICAL] Ingester 적재 밀림 — 랙을 95초째 못 잼 (stale, 기준 45초)" + meaning,
        "[monimo-watchdog][PROBLEM][CRITICAL] Ingester 적재 밀림 — raw.logs 이 125초째 밀림, 1834건 (기준 90초)" + meaning,
    ]


def test_자기_점검_조회가_터지면_그것만_알리고_항목_상태는_그대로_둔다():
    store, slack = running(), Spy()
    pg_down = dict(ALL_OK, postgres={"ok": False, "ms": 5003, "error": "timeout"})
    cycle(store, slack, self_check=pg_down, at=minutes(0))

    result = cycle(store, slack, self_check=Spy(error=TimeoutError()), at=minutes(1))
    cycle(store, slack, self_check=Spy(error=TimeoutError()), at=minutes(2))

    assert result["self_check"] == "UNREACHABLE"
    # 그 주기에 못 본 항목을 같이 적는다 : 조용한 것이 "정상" 이 아니라 "모름" 이다
    assert texts(slack)[1] == (
        "[monimo-watchdog][PROBLEM][CRITICAL] API server 자기 점검 조회 실패 — 응답 없음 (TimeoutError)"
        " · API server 가 죽었거나 내부 문이 막힘 · 그동안 PostgreSQL · Detector · Collector · Notifier · 발송 큐 · Ingester 는 확인 못 함"
        " (감지 2026-10-29 21:34:00 KST)"
    )
    assert "postgres" in store.state["active"]  # PG 문제는 복구로 안 친다 : 이번 주기엔 알 수 없었다

    # 조회가 돌아오고 PG 도 멀쩡하면 둘 다 복구
    result = cycle(store, slack, at=minutes(5))
    assert result["sent"] == 2
    assert "[monimo-watchdog][RECOVERED] API server 자기 점검 조회 실패 — 복구 (감지 2026-10-29 21:34:00 KST, 복구 2026-10-29 21:38:00 KST, 4분)" in texts(slack)[2]
    assert "[monimo-watchdog][RECOVERED] PostgreSQL 응답 없음 — 복구 (감지 2026-10-29 21:33:00 KST, 복구 2026-10-29 21:38:00 KST, 5분)" in texts(slack)[2]


def test_에러_단어는_한글과_영어를_같이_모르는_이름은_영어_그대로():
    from urllib.error import URLError

    from report import failure_detail

    # urlopen 은 접속 실패를 URLError 로 싸서 던진다. 벗겨서 안의 이름으로 본다
    assert failure_detail("조회 실패", URLError(ConnectionRefusedError())) == "접속 못 함 (ConnectionRefusedError)"
    assert failure_detail("조회 실패", URLError(TimeoutError())) == "응답 없음 (TimeoutError)"
    assert failure_detail("조회 실패", ValueError("bad json")) == "조회 실패 (ValueError)"

    slack = Spy()
    pg_error = dict(ALL_OK, postgres={"ok": False, "ms": 12, "error": "CannotGetJdbcConnectionException"})
    cycle(running(), slack, self_check=pg_error)
    assert "PostgreSQL 응답 없음 — 12ms, CannotGetJdbcConnectionException ·" in texts(slack)[0]


# ── 두 주기 연속 : 한 번 접속에 실패한 것은 대기로 기억하고 다음 주기도 같을 때만 알린다


def unreachable(key: str) -> dict:
    return dict(ALL_OK, **{key: dict(ALL_OK[key], ok=False, age_sec=None, error="unreachable")})


def test_API_server_배포처럼_한_주기만_실패하면_대기로_두었다가_조용히_지운다():
    store, slack = running(), Spy()
    down = Spy(error=ConnectionRefusedError())

    first = cycle(store, slack, freshness=down, self_check=down, at=minutes(0))

    # 신선도 · 자기 점검이 같이 실패한다. 둘 다 대기로만 기억한다
    assert first == {"result": "FRESHNESS_UNREACHABLE", "self_check": "UNREACHABLE", "sent": 0}
    assert set(store.state["pending"]) == {"freshness", "self_check"}
    assert store.state["pending"]["self_check"]["since"] == "2026-10-29T12:33:00Z"

    second = cycle(store, slack, at=minutes(1))

    assert second["sent"] == 0
    assert slack.calls == []  # [RECOVERED] 도 없다
    assert store.state == {"active": {}, "pending": {}, "updated_at": "2026-10-29T12:34:00Z", "canary_sent_at": "2026-10-29T12:34:00Z"}


def test_관리_포트_접속_실패가_두_주기_이어지면_처음_본_시각으로_PROBLEM_이_간다():
    store, slack = running(), Spy()

    cycle(store, slack, self_check=unreachable("detector"), at=minutes(0))
    assert slack.calls == []
    cycle(store, slack, self_check=unreachable("detector"), at=minutes(1))
    cycle(store, slack, at=minutes(2))

    assert texts(slack) == [
        "[monimo-watchdog][PROBLEM][CRITICAL] Detector 평가 멈춤 — 관리 포트 접속 못 함 (unreachable) · 경보가 안 만들어짐"
        " (감지 2026-10-29 21:33:00 KST)",
        "[monimo-watchdog][RECOVERED] Detector 평가 멈춤 — 복구 (감지 2026-10-29 21:33:00 KST, 복구 2026-10-29 21:35:00 KST, 2분)",
    ]


def test_못_본_주기를_건너뛴_두_번은_연속이_아니라_대기를_새로_시작한다():
    store, slack = running(), Spy()
    api_down = Spy(error=TimeoutError())

    cycle(store, slack, freshness=api_down, at=minutes(0))
    # 주문이 실패한 주기에는 신선도를 묻지 않는다 : 그 주기는 연속을 잇지 못한다
    cycle(store, slack, order=Spy(error=ConnectionError()), at=minutes(1))
    cycle(store, slack, freshness=api_down, at=minutes(2))

    assert slack.calls == []
    assert store.state["pending"]["freshness"]["since"] == "2026-10-29T12:35:00Z"


def test_대기_규칙_밖은_첫_주기에_바로_간다():
    slack = Spy()
    # 게이지 기준 넘김 · PG · 발송 큐의 timeout 은 배포 공백이 아니라 이미 이어진 것이다
    over = dict(ALL_OK, collector={"ok": False, "age_sec": 200.0, "max_sec": 180, "error": None})
    pg = dict(ALL_OK, postgres={"ok": False, "ms": 5002, "error": "timeout"})
    outbox = dict(ALL_OK, outbox={"ok": False, "oldest_pending_sec": None, "failed_recent": 0, "max_sec": 180, "error": "timeout"})

    for data in (over, pg, outbox):
        assert cycle(running(), slack, self_check=data)["sent"] == 1
    assert cycle(running(), slack, freshness=STALE)["sent"] == 1


def test_대기가_없던_옛_저장_모양도_그대로_읽힌다():
    # #26 이 저장한 꼴 : pending 칸이 없다
    store, slack = MemoryStateStore({
        "active": {"canary": {"since": "2026-10-29T12:30:00Z", "detail": "마지막 신호 없음 (기준 180초)"}},
        "updated_at": "2026-10-29T12:32:00Z",
    }), Spy()

    cycle(store, slack, freshness=STALE, self_check=unreachable("notifier"), at=minutes(0))

    assert slack.calls == []
    assert set(store.state["active"]) == {"canary"}
    assert set(store.state["pending"]) == {"notifier"}


# ── Slack 전송이 실패하면 보낸 것으로 기억하지 않는다 (#31)


def test_PROBLEM_전송이_실패하면_다음_주기에_처음_본_시각으로_다시_보낸다():
    store, down, up = running(), Spy(error=ConnectionError()), Spy()

    failed = cycle(store, down, freshness=STALE, at=minutes(0))
    cycle(store, up, freshness=STALE, at=minutes(1))

    assert failed["sent"] == 0
    assert texts(up) == [
        "[monimo-watchdog][PROBLEM][CRITICAL] 카나리 끊김 — 마지막 신호 2026-10-01 09:00:00 KST, 900초 전 (기준 180초)"
        " · 수집 길(shop → Collector → Kafka → Ingester → ClickHouse) 어딘가 멈춤 (감지 2026-10-29 21:33:00 KST)"
    ]


def test_RECOVERED_전송이_실패하면_열린_채로_두고_다음_주기에_다시_보낸다():
    store, up, down = running(), Spy(), Spy(error=ConnectionError())
    cycle(store, up, freshness=STALE, at=minutes(0))

    cycle(store, down, at=minutes(1))
    assert "canary" in store.state["active"]

    cycle(store, up, at=minutes(2))
    assert texts(up)[1] == "[monimo-watchdog][RECOVERED] 카나리 끊김 — 복구 (감지 2026-10-29 21:33:00 KST, 복구 2026-10-29 21:35:00 KST, 2분)"


# ── 카나리를 넣지 않은 동안의 끊김은 판정하지 않는다 (#32)


def test_직전_카나리가_기준보다_오래전이거나_없으면_그_주기는_판정하지_않고_다음_주기에_본다():
    paused = {"active": {}, "pending": {}, "updated_at": "2026-10-29T12:20:00Z", "canary_sent_at": "2026-10-29T12:20:00Z"}
    # 13분 쉬었다 돌아옴 · 처음 켬. 카나리를 안 넣었으니 오래된 것이 당연하다
    for state in (paused, None):
        store, slack = MemoryStateStore(state), Spy()

        first = cycle(store, slack, freshness=STALE, at=minutes(0))
        second = cycle(store, slack, freshness=STALE, at=minutes(1))

        assert first == {"result": "UNJUDGED", "self_check": "OK", "sent": 0}
        # 첫 주기에 넣은 카나리가 다음 주기에도 안 보이면 진짜 끊김이다
        assert second["result"] == "STALE"
        assert len(texts(slack)) == 1
        assert texts(slack)[0].startswith("[monimo-watchdog][PROBLEM][CRITICAL] 카나리 끊김 — ")
        assert texts(slack)[0].endswith("(감지 2026-10-29 21:34:00 KST)")


# ── 기억이 없을 때


def test_저장소가_없으면_매_주기_현재_문제를_다시_알린다():
    slack = Spy()

    cycle(None, slack, freshness=STALE, at=minutes(0))
    cycle(None, slack, freshness=STALE, at=minutes(1))

    assert len(slack.calls) == 2


class ReadOnlyStore(MemoryStateStore):
    """읽기는 되고 쓰기만 막힌 상황 (IAM 에 PutItem 이 빠졌을 때)"""

    def save(self, state):
        raise PermissionError("AccessDenied")


def test_대기를_기억할_수_없으면_접속_실패도_첫_주기에_바로_알린다():
    # 대기만 해 두고 기억을 못 하면 두 번째를 알아볼 수 없어 영영 조용해진다
    for store in (None, BrokenStore(), ReadOnlyStore()):
        slack = Spy()

        result = cycle(store, slack, self_check=Spy(error=TimeoutError()))

        assert result["sent"] == 1, store
        assert "API server 자기 점검 조회 실패 — 응답 없음 (TimeoutError)" in texts(slack)[0]


def test_저장소를_못_읽거나_못_써도_현재_문제는_보내고_주기는_끝난다():
    slack, heartbeat = Spy(), Spy()

    result = cycle(BrokenStore(), slack, freshness=STALE, ping=heartbeat)

    assert result["sent"] == 1
    assert "카나리 끊김" in texts(slack)[0]
    assert heartbeat.calls == [(CONFIG.ping_url,)]


def test_기억에_걸린_시간은_초_분_시간으로_읽기_좋게():
    from report import duration_text

    assert duration_text("2026-10-29T12:00:00Z", "2026-10-29T12:00:45Z") == "45초"
    assert duration_text("2026-10-29T12:00:00Z", "2026-10-29T12:08:00Z") == "8분"
    assert duration_text("2026-10-29T12:00:00Z", "2026-10-29T12:08:30Z") == "8분 30초"
    assert duration_text("2026-10-29T12:00:00Z", "2026-10-29T13:05:00Z") == "1시간 5분"

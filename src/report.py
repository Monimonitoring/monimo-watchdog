"""판정 결과를 항목(finding)으로 모으고 Slack 문구를 만든다. 항목마다 심각도와 "그래서 무엇이 안 되는가" 를 붙인다 (#26)."""

from datetime import datetime, timedelta, timezone
from urllib.error import URLError

# Slack 에 보이는 시각만 한국 시각. 저장 · 걸린 시간 계산은 UTC 그대로다 (이미 저장된 상태를 같은 꼴로 읽어야 한다)
KST = timezone(timedelta(hours=9), "KST")

# 모든 줄 앞에 붙는다. 같은 채널에 다른 경보가 섞여도 Watchdog 이 보낸 줄로 거를 수 있게
HEADER = "[monimo-watchdog]"
# 운영(Lambda) 밖에서 보낸 글. 로컬 확인이 실제 채널로 가도 팀이 장애로 오해하지 않게
TEST_HEADER = HEADER + "[TEST]"

CRITICAL = "CRITICAL"
WARNING = "WARNING"

# key → (이름, 심각도, 뜻). 순서가 Slack 줄 순서다. 수집 길 → API server → 경보 길 순
ITEMS = {
    "order": ("카나리 주문 실패", CRITICAL, "쇼핑몰 주문 API 가 안 받음 · 신선도 조회는 건너뜀"),
    "canary": ("카나리 끊김", CRITICAL, "수집 길(shop → Collector → Kafka → Ingester → ClickHouse) 어딘가 멈춤"),
    "ingester": ("Ingester 적재 밀림", CRITICAL, "새 신호가 ClickHouse 에 늦게 들어감 · 화면 · 경보가 늦음"),
    "freshness": ("API server 신선도 조회 실패", CRITICAL, "파이프라인이 아니라 API server 쪽일 수 있음"),
    "self_check": ("API server 자기 점검 조회 실패", CRITICAL, "API server 가 죽었거나 내부 문이 막힘"),
    "postgres": ("PostgreSQL 응답 없음", CRITICAL, "경보 판정 · 설정 · 발송 전부 멈춤"),
    "detector": ("Detector 평가 멈춤", CRITICAL, "경보가 안 만들어짐"),
    "collector": ("Collector 비율 갱신 멈춤", WARNING, "샘플링이 낡은 값으로 돔"),
    "notifier": ("Notifier 큐 읽기 멈춤", CRITICAL, "경보가 Slack 으로 안 나감"),
    "outbox": ("발송 적체", CRITICAL, "경보가 Slack 으로 안 나감"),
}

# 자기 점검 응답에서 "마지막 성공 뒤 몇 초" 게이지로 오는 항목
AGE_ITEMS = ("detector", "collector", "notifier")
# Watchdog 의 호출이 터진 예외 중 이름만으로 뜻이 분명한 것. 나머지는 이름 그대로 둔다
EXCEPTION_WORDS = ((TimeoutError, "응답 없음"), (ConnectionError, "접속 못 함"))

# 자기 점검 조회가 터지면 상태를 알 수 없는 항목
SELF_CHECK_ITEMS = ("postgres", *AGE_ITEMS, "outbox", "ingester")
# 자기 점검 조회 실패 줄에 "그동안 확인 못 함" 으로 적는 이름
SUBJECTS = {"postgres": "PostgreSQL", "detector": "Detector", "collector": "Collector", "notifier": "Notifier", "outbox": "발송 큐", "ingester": "Ingester"}


def stale_detail(freshness: dict) -> str:
    """카나리가 한 건도 없으면 last_signal_at · age_sec 이 null 로 온다 (backend #160). 그때는 시각을 적지 않는다"""
    threshold = freshness.get("threshold_sec")
    if freshness.get("age_sec") is None:
        return f"마지막 신호 없음 (기준 {threshold}초)"
    return f"마지막 신호 {local(freshness['last_signal_at'])}, {freshness['age_sec']}초 전 (기준 {threshold}초)"


def failure_detail(what: str, error: BaseException) -> str:
    # urlopen 은 접속 실패 · 접속 시간 초과를 URLError 로 한 겹 싸서 던진다. 벗기지 않으면 늘 URLError 로만 보인다
    if isinstance(error, URLError) and isinstance(error.reason, BaseException):
        error = error.reason
    name = type(error).__name__
    for kind, word in EXCEPTION_WORDS:
        if isinstance(error, kind):
            return f"{word} ({name})"
    return f"{what} ({name})"


def self_check_problems(data: dict) -> dict:
    """ok=false 인 항목마다 key → 상세. 응답에 없는 항목은 건너뛴다 (옛 API server 에서 "못 읽음" 으로 울리지 않게)"""
    problems = {}
    pg = data.get("postgres")
    if pg is not None and not pg.get("ok"):
        problems["postgres"] = _postgres_detail(pg)
    for key in AGE_ITEMS:
        if key not in data:
            continue
        item = data.get(key) or {}
        if item.get("ok"):
            continue
        if item.get("age_sec") is None:
            problems[key] = _unread_detail(item.get("error"))
        else:
            problems[key] = f"{round(item['age_sec'])}초째 (기준 {item.get('max_sec')}초)"
    outbox = _outbox_detail(data)
    if outbox:
        problems["outbox"] = outbox
    ingester = _ingester_detail(data)
    if ingester:
        problems["ingester"] = ingester
    return problems


def unreachable_items(data: dict) -> set:
    """관리 포트 접속에 실패한 항목. 배포 · 재시작의 몇 초 공백에도 나오므로 두 주기 규칙을 탄다.
    기준 넘김 · stale · 밀림은 이미 오래 이어진 것만 false 로 오므로 여기 넣지 않는다"""
    return {key for key in (*AGE_ITEMS, "ingester") if (data.get(key) or {}).get("error") == "unreachable"}


def _postgres_detail(pg: dict) -> str:
    """API server 가 SELECT 1 을 기한에 끊으면 error=timeout 과 그때까지 걸린 ms 가 온다. 기한은 응답에 없어 ms 에서 읽는다"""
    ms, error = pg.get("ms"), pg.get("error")
    if error == "timeout" and ms is not None:
        return f"{int(ms // 1000)}초 안에 응답 없음 (timeout, {ms}ms)"
    return f"{ms}ms, {error}"


def _unread_detail(error) -> str:
    """게이지를 못 읽었을 때. unreachable = API server 가 그 모듈의 관리 포트에 못 붙음"""
    if error == "unreachable":
        return "관리 포트 접속 못 함 (unreachable)"
    return f"게이지 못 읽음 ({error})"


def _outbox_detail(data: dict):
    """발송 큐 적체 (backend #267). Notifier 게이지가 작아도 웹훅이 틀리거나 서킷이 열리면 여기만 커진다"""
    if "outbox" not in data:
        return None
    item = data.get("outbox") or {}
    if item.get("ok"):
        return None
    if item.get("error") == "timeout":
        return "발송 큐 조회 응답 없음 (timeout)"
    if item.get("error"):
        return f"발송 큐를 못 봄 ({item.get('error')})"
    failed = f"최근 실패 {item.get('failed_recent')}건"
    oldest = item.get("oldest_pending_sec")
    # 웹훅이 틀리면 줄이 재시도 한도에 닿아 FAILED 로 끝나므로 미발송이 없어도 온다. 그때는 실패 수만 적는다
    if oldest is None:
        return f"{failed} (재시도 한도 도달)"
    return f"미발송 가장 오래된 것 {round(oldest)}초째 (기준 {item.get('max_sec')}초), {failed}"


def _ingester_detail(data: dict):
    """컨슈머 랙 (backend #290 · ADR #75 · #77). 기준값은 응답의 max_sec · refresh_max_sec 을 그대로 적는다"""
    item = data.get("ingester")
    if item is None or item.get("ok"):
        return None
    error = item.get("error")
    if error == "unreachable":
        return "관리 포트 접속 못 함 (unreachable)"
    if error == "stale":
        return f"랙을 {_seconds(item.get('refresh_age_sec'))}못 잼 (stale, 기준 {item.get('refresh_max_sec')}초)"
    if error:
        return f"랙을 못 읽음 ({error})"
    records = item.get("lag_records")
    count = "" if records is None else f", {round(records)}건"
    return f"{item.get('topic')} 이 {_seconds(item.get('age_sec'))}밀림{count} (기준 {item.get('max_sec')}초)"


def _seconds(value) -> str:
    # 숫자가 null 로 와도 한 주기가 터지지 않게 그 토막만 뺀다
    return "" if value is None else f"{round(value)}초째 "


def header(deployed: bool) -> str:
    return HEADER if deployed else TEST_HEADER


def problem_line(key: str, detail: str, since: str, head: str = HEADER) -> str:
    name, severity, meaning = ITEMS[key]
    if key == "self_check":
        meaning += f" · 그동안 {' · '.join(SUBJECTS[item] for item in SELF_CHECK_ITEMS)} 는 확인 못 함"
    return f"{head}[PROBLEM][{severity}] {name} — {detail} · {meaning} (감지 {local(since)})"


def recovered_line(key: str, since: str, now: str, head: str = HEADER) -> str:
    name, _, _ = ITEMS[key]
    return f"{head}[RECOVERED] {name} — 복구 (감지 {local(since)}, 복구 {local(now)}, {duration_text(since, now)})"


def duration_text(since: str, now: str) -> str:
    seconds = int((parse(now) - parse(since)).total_seconds())
    if seconds < 60:
        return f"{seconds}초"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}분" if rest == 0 else f"{minutes}분 {rest}초"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}시간" if minutes == 0 else f"{hours}시간 {minutes}분"


def stamp(moment: datetime) -> str:
    """저장하는 시각. UTC · 초 단위 (2026-10-16T08:22:00Z)"""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def local(text: str) -> str:
    """ISO 시각을 Slack 에 보일 한국 시각으로. API server 의 Instant 는 나노초까지 올 수 있어 초 아래는 버린다.
    못 읽는 글자는 그대로 둔다 : 시각 꼴 하나 때문에 경보가 안 나가면 안 된다"""
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return str(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")

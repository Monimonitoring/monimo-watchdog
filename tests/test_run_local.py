"""scripts/run-local.sh. 주소를 전부 닫힌 로컬 포트로 두어 바깥 네트워크를 타지 않는다"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLOSED = "http://127.0.0.1:9"


def test_once_는_한_주기를_돌고_결과_한_줄과_기억을_남긴다(tmp_path):
    state = tmp_path / "state.json"
    env_file = tmp_path / "env"
    env_file.write_text(
        f"SHOP_ORDER_URL={CLOSED}/api/orders\nAPI_SERVER_URL={CLOSED}\nMONIMO_INTERNAL_TOKEN=t\n"
        f"SLACK_WEBHOOK={CLOSED}/slack\nPING_URL={CLOSED}/ping\nSTATE_FILE={state}\n",
        encoding="utf-8",
    )

    out = subprocess.run(
        ["bash", str(ROOT / "scripts" / "run-local.sh"), "--once"],
        env={**os.environ, "ENV_FILE": str(env_file), "PYTHON": sys.executable},
        capture_output=True, text=True, timeout=60,
    )

    assert out.returncode == 0, out.stderr
    # 주문 · 자기 점검이 다 접속 실패라 둘 다 대기로만 기억하고 Slack 은 안 보낸다
    assert "result=ORDER_FAILED self_check=UNREACHABLE sent=0" in out.stdout
    assert state.exists()

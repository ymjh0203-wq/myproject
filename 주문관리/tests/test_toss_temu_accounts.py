# ==========================================================
# 토스·테무 계정 등록/연결 테스트 코드 점검 (프로덕션 DB·실제 키 사용 안 함)
# ----------------------------------------------------------
#  1) 테무 서명이 기존 검증된 코드(market-workbench)와 똑같이 나오는지
#  2) 가짜 키로 실제 서버를 불러도 오류가 깔끔한 한국어 메시지로 나오는지(인증 실패)
#  3) 임시 SQLite에 토스·테무 계정 저장·조회(Access Token 컬럼 포함)
# 실행:  .venv\Scripts\python.exe tests\test_toss_temu_accounts.py
# ==========================================================
import importlib.util
import os
import sys
import tempfile

_TMP = tempfile.NamedTemporaryFile(prefix="tt_test_", suffix=".db", delete=False)
_TMP.close()
os.environ["DATABASE_URL"] = ""
os.environ["DB_PATH"] = _TMP.name
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

config.DATABASE_URL = ""
config.DB_PATH = _TMP.name
import database  # noqa: E402
from integrations import temu_client, toss_client  # noqa: E402
from repositories import market_repository  # noqa: E402

assert not config.use_postgres(), "프로덕션에 붙으려 함 — 중단"
ok = True


def check(name, cond, detail=""):
    global ok
    print(("  [OK]   " if cond else "  [FAIL] ") + name + (f" {detail}" if detail else ""))
    ok = ok and bool(cond)


# 1) 테무 서명 == 기존 검증 코드
wb = os.path.join(os.path.dirname(ROOT), "market-workbench", "src", "temu_connection.py")
if os.path.exists(wb):
    spec = importlib.util.spec_from_file_location("wb_temu", wb)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)  # tkinter import 포함
        old = mod.signed_parameters("AK", "SECRET", "TOKEN", timestamp=1700000000)
        new = temu_client.signed_params(temu_client.TOKEN_INFO, "AK", "SECRET", "TOKEN", timestamp=1700000000)
        check("테무 서명이 기존 검증 코드와 동일", old == new, f"{old.get('sign')} vs {new.get('sign')}")
    except Exception as e:  # noqa: BLE001
        print("  [SKIP] 기존 코드 로드 실패:", e)
else:
    print("  [SKIP] market-workbench 없음")

# 2) 가짜 키 → 깔끔한 오류
for label, fn in (
    ("토스 가짜키", lambda: toss_client.check_connection("fake-access", "fake-secret")),
    ("토스 빈 키", lambda: toss_client.check_connection("", "")),
    ("테무 가짜키", lambda: temu_client.check_connection("fake", "fake", "fake")),
    ("테무 빈 키", lambda: temu_client.check_connection("", "", "")),
):
    try:
        fn()
        check(label + " → 실패해야 함", False, "성공해버림")
    except (toss_client.TossError, temu_client.TemuError) as e:
        check(label + " → 한국어 오류", any("가" <= ch <= "힣" for ch in str(e)), str(e)[:70])
    except Exception as e:  # noqa: BLE001
        check(label + " → 예상 못한 예외", False, repr(e))

# 3) 임시 DB 저장·조회
database.init_db()
tid = market_repository.create_market_account(
    "토스테스트", "api", platform=market_repository.PLATFORM_TOSS,
    api_access_key="AK1", api_secret_key="SK1")
pid = market_repository.create_market_account(
    "테무테스트", "api", platform=market_repository.PLATFORM_TEMU,
    api_access_key="APPKEY", api_secret_key="APPSECRET", api_access_token="TOKEN1")
t = market_repository.get_market_account(tid)
p = market_repository.get_market_account(pid)
check("토스 계정 저장", t["platform"] == "toss" and t["api_access_key"] == "AK1" and t["api_secret_key"] == "SK1")
check("테무 계정 저장(Access Token 포함)", p["platform"] == "temu" and p["api_access_token"] == "TOKEN1")
# 같은 이름이라도 플랫폼이 다르면 공존
cid = market_repository.create_market_account("굿디얼", "api", platform=market_repository.PLATFORM_COUPANG,
                                              api_vendor_id="V", api_access_key="A", api_secret_key="S")
tid2 = market_repository.create_market_account("굿디얼", "api", platform=market_repository.PLATFORM_TOSS,
                                               api_access_key="AK2", api_secret_key="SK2")
check("쿠팡 '굿디얼' + 토스 '굿디얼' 공존", cid != tid2)
# 쿠팡 수집 대상에 토스·테무가 섞이지 않는지
coupang_names = {a["market_name"] for a in market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)}
check("쿠팡 목록에 토스·테무 안 섞임", "토스테스트" not in coupang_names and "테무테스트" not in coupang_names, str(coupang_names))

print("\n결과:", "모두 통과" if ok else "실패 있음")
sys.exit(0 if ok else 1)

# ==========================================================
# 배대지 환불 알림 점검 (임시 SQLite·가짜 데이터만 사용, 운영 DB·실제 API 호출 없음)
#  - 배대지(GR) 접수 주문에 쿠팡이 자동 확정한(CS_CONFIRM) 완료 환불만 새 알림으로 센다
#  - 제외: 내가 승인(VENDOR_CONFIRM), 철회(NOT_IN_COUPANG_LIST), GR 없는 주문, 진행 중 접수
#  - 배대지 단계 풀이(describe_application_state)
# 실행:  .venv\Scripts\python.exe tests\test_agency_refund_alarm.py
# ==========================================================
import os
import sys
import tempfile

_TMP = tempfile.NamedTemporaryFile(prefix="agency_alarm_", suffix=".db", delete=False)
_TMP.close()
os.environ["DATABASE_URL"] = ""
os.environ["DB_PATH"] = _TMP.name
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

config.DATABASE_URL = ""
config.DB_PATH = _TMP.name
import database  # noqa: E402
import models  # noqa: E402
from integrations import quickstar_client  # noqa: E402
from repositories import claims_repository as cr  # noqa: E402
from repositories import market_repository as mr  # noqa: E402
from repositories import order_repository as repo  # noqa: E402
from services import alarm_service  # noqa: E402

assert not config.use_postgres(), "프로덕션에 붙으려 함 — 중단"
database.init_db()
ok = True


def check(name, cond, detail=""):
    global ok
    print(("  [OK]   " if cond else "  [FAIL] ") + name + (f" {detail}" if detail else ""))
    ok = ok and bool(cond)


acc = mr.create_market_account("쿠팡점", "api", platform="coupang", api_vendor_id="V", api_access_key="A", api_secret_key="S")


def make(order_no, gr, confirm_type, status="RETURNS_COMPLETED", work=models.WORK_STATUS_CLOSED):
    oid = repo.insert_order(market_name="coupang", market_order_id=order_no, shipment_box_id="B" + order_no,
                            ordered_at="2026-12-01T10:00:00", market_status="FINAL_DELIVERY", raw_response_json="{}",
                            work_status=work, shipping_fee=0, settlement_amount=None, market_account_id=acc)
    if gr:
        repo.backfill_quickstar_order_no(oid, gr, None)
    cr.insert_claim("coupang", "RETURN", "R" + order_no, order_no, status, "고객변심", "", "", "2026-12-05T10:00:00",
                    confirm_type, "2026-12-05T10:00:01", "{}", acc)


make("1", "GR1", "CS_CONFIRM")                              # ✔ 쿠팡 자동환불 + GR → 센다
make("2", "GR2", "VENDOR_CONFIRM")                          # ✖ 내가 승인
make("3", "GR3", "NOT_IN_COUPANG_LIST")                     # ✖ 철회
make("4", None, "CS_CONFIRM")                               # ✖ GR 없음(배대지 미접수)
make("5", "GR5", "UNDEFINED", status="RETURNS_UNCHECKED")   # ✖ 진행 중(기존 반품요청 알림 담당)
make("6", "GR6", "CS_CONFIRM", work=models.WORK_STATUS_DELIVERED)  # ✔ 주문종료 여부와 무관

n = alarm_service._count_for_key("refund_agency", "2000-01-01T00:00:00")
check("자동환불+GR만 센다(1·6번 = 2건)", n == 2, f"count={n}")
check("미래 기준선 이후에는 0건(이미 본 건은 안 울림)", alarm_service._count_for_key("refund_agency", "2999-01-01T00:00:00") == 0)
check("알림 종류에 등록·환불알림 화면으로 연결", "refund_agency" in alarm_service.ALARM_KEYS and alarm_service.ALARM_VIEWS["refund_agency"] == "환불알림")

rows = cr.list_agency_refunds(since_date="2000-01-01")
check("환불알림 목록: 1·6번 + 진행 중 5번(승인·철회·GR없음 제외, 주문종료 포함)", sorted(r["market_order_id"] for r in rows) == ["1", "5", "6"],
      str(sorted(r["market_order_id"] for r in rows)))
rows_v = cr.list_agency_refunds(since_date="2000-01-01", include_vendor=True)
check("'내가 승인한 것도 보기'면 2번 포함, 철회는 계속 제외", sorted(r["market_order_id"] for r in rows_v) == ["1", "2", "5", "6"])
cr.mark_refund_alerts_checked([rows[0]["claim_id"]], True)
check("확인 처리하면 목록에서 빠짐(3건→2건)", len(cr.list_agency_refunds(since_date="2000-01-01")) == 2)

d = quickstar_client.describe_application_state
check("배대지 단계: 출고완료=되돌리기 어려움", (lambda r: r["can_stop"] is False and "출고완료" in r["label"])(d({"orderState": "307", "outday": "2026-11-25 08:00:00"})))
check("배대지 단계: 입고대기=폐기 가능", (lambda r: r["can_stop"] and r["label"] == "입고대기")(d({"orderState": "", "inday": None})))
check("배대지 단계: 입고완료·출고 전=보류 가능", (lambda r: r["can_stop"] and "입고완료" in r["label"])(d({"orderState": "", "inday": "2026-12-01 10:00:00"})))
check("배대지 단계: 출고준비=지금 보류", (lambda r: r["can_stop"] and r["label"].startswith("출고준비"))(d({"orderState": "306", "inday": "2026-12-01"})))
check("배대지 단계: 폐기됨", d({"orderState": "_peki"})["label"].startswith("폐기됨"))

print("\n결과:", "모두 통과" if ok else "실패 있음")
sys.exit(0 if ok else 1)

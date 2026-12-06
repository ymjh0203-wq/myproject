# ==========================================================
# 토스 주문 수집 점검 (임시 SQLite·가짜 주문만 사용, 운영 DB·실제 API 호출 없음)
# ----------------------------------------------------------
#  - 토스 상태 → 앱 단계 분류, 상품 단위(orderProductId) 저장, market_name='toss'
#  - 재수집 시 중복 없음, 단계 전진, 취소/반품 → 주문종료(없던 주문은 저장 안 함)
#  - 쿠팡 수집(sync_orders_for_stage)에 토스가 합류하고, 토스 오류가 쿠팡 수집을 막지 않음
#  - 쿠팡 전용 동작(발송대기 이동·송장 등록·송장 수정) 차단
# 실행:  .venv\Scripts\python.exe tests\test_toss_sync.py
# ==========================================================
import os
import sys
import tempfile
from datetime import date

_TMP = tempfile.NamedTemporaryFile(prefix="toss_sync_", suffix=".db", delete=False)
_TMP.close()
os.environ["DATABASE_URL"] = ""
os.environ["DB_PATH"] = _TMP.name
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

config.DATABASE_URL = ""
config.DB_PATH = _TMP.name
import database  # noqa: E402
import models  # noqa: E402
from integrations import temu_client, toss_client  # noqa: E402
from repositories import market_repository as mr  # noqa: E402
from repositories import order_repository as repo  # noqa: E402
from services import market_sync_service, sync_service  # noqa: E402

assert not config.use_postgres(), "프로덕션에 붙으려 함 — 중단"
database.init_db()
ok = True


def check(name, cond, detail=""):
    global ok
    print(("  [OK]   " if cond else "  [FAIL] ") + name + (f" {detail}" if detail else ""))
    ok = ok and bool(cond)


def raw(order_id, product_id, status, **extra):
    base = {
        "orderId": order_id, "orderProductId": product_id, "orderProductStatus": status,
        "productName": f"테스트상품{product_id}", "optionName": "옵션", "quantity": 2, "price": 20000,
        "orderedAt": "2026-12-05T12:58:36", "ordererName": "구매자", "ordererPhone": "050-1111-2222",
        "ordererRealPhone": "010-1111-2222", "receiverName": "수령자", "receiverPhone": "050-3333-4444",
        "receiverRealPhone": "010-3333-4444", "address": "서울시 테스트구 1", "detailAddress": "101호",
        "zipCode": "12345", "deliveryFee": 3000, "deliveryLocationType": "NORMAL",
        "deliveryCompanyCode": None, "shippingTrackingNumber": None, "productManagementCode": "SKU1",
    }
    base.update(extra)
    return base


toss_acc = mr.create_market_account("토스점", "api", platform="toss", api_access_key="AK", api_secret_key="SK")
mr.create_market_account("테무점", "api", platform="temu", api_access_key="A", api_secret_key="S", api_access_token="T")
mr.create_market_account("쿠팡점", "api", platform="coupang", api_vendor_id="V", api_access_key="A", api_secret_key="S")

DATA = [
    raw(1001, 5001, "PAID"),
    raw(1002, 5002, "PREPARING_PRODUCT"),
    raw(1003, 5003, "DELIVERING", deliveryCompanyCode="CJ대한통운", shippingTrackingNumber="123456789012"),
    raw(1004, 5004, "DELIVERED"),
    raw(1005, 5005, "CONFIRMED_ORDER"),
    raw(1006, 5006, "CANCELED_PAYMENT"),          # 없던 취소 주문 → 저장 안 함
    raw(1007, 5007, "BEFORE_PAYMENT"),            # 분류 불가 → 저장 안 함
    raw(1002, 5008, "PREPARING_PRODUCT", productName="같은주문 다른상품"),  # 한 주문에 상품 2개
]
toss_client.fetch_orders = lambda *a, **k: list(DATA)
market_sync_service._ORDER_CACHE.clear()
temu_client.count_orders = lambda *a, **k: 0

# 1) 첫 수집
r = market_sync_service.sync_other_markets(models.WORK_STATUS_READY_TO_SHIP, date(2026, 12, 1), date(2026, 12, 6))
by_box = {o["shipment_box_id"]: o for o in repo.list_orders_by_work_status(models.WORK_STATUS_NEW)
          + repo.list_orders_by_work_status(models.WORK_STATUS_READY_TO_SHIP)
          + repo.list_orders_by_work_status(models.WORK_STATUS_SHIPPING)
          + repo.list_orders_by_work_status(models.WORK_STATUS_DELIVERED)
          + repo.list_orders_by_work_status(models.WORK_STATUS_PURCHASE_CONFIRMED)}
stage = {k: v["work_status"] for k, v in by_box.items()}
check("저장 건수 6건(상품 단위)", r["new"] == 6, str(r))
check("상태→단계 분류", stage == {
    "5001": "신규주문", "5002": "발송대기", "5008": "발송대기", "5003": "배송중", "5004": "배송완료", "5005": "구매확정"}, str(stage))
check("취소·분류불가 주문은 저장 안 함", "5006" not in by_box and "5007" not in by_box)
check("market_name=toss, 상점 연결", all(o["market_name"] == "toss" and o["market_account_id"] == toss_acc for o in by_box.values()))
o = by_box["5003"]
check("송장·택배사 저장", o.get("market_invoice_number") == "123456789012" and o.get("market_delivery_company_name") == "CJ대한통운")
full = repo.get_order_with_details(o["id"]) if hasattr(repo, "get_order_with_details") else None
sh = (full or {}).get("shipping") or o.get("shipping") or {}
if sh:
    check("수취인·실번호 저장(customs_phone=실번호)", sh.get("receiver_name") == "수령자" and sh.get("customs_phone") == "010-3333-4444", str(sh))
check("테무 0건이면 안내 없음", not r["notes"], str(r["notes"]))

# 2) 재수집 → 중복 없이 그대로
market_sync_service._ORDER_CACHE.clear()
r2 = market_sync_service.sync_other_markets(models.WORK_STATUS_READY_TO_SHIP, date(2026, 12, 1), date(2026, 12, 6))
check("재수집 시 신규·갱신 0건(중복 없음)", r2["new"] == 0 and r2["updated"] == 0, str(r2))

# 3) 상태 변화: 5002 발송대기→배송중(전진), 5001 신규→취소(주문종료)
DATA[1] = raw(1002, 5002, "DELIVERING", deliveryCompanyCode="CJ대한통운", shippingTrackingNumber="999")
DATA[0] = raw(1001, 5001, "CLAIM_REQUESTED_CANCEL")
market_sync_service._ORDER_CACHE.clear()
r3 = market_sync_service.sync_other_markets(models.WORK_STATUS_READY_TO_SHIP, date(2026, 12, 1), date(2026, 12, 6))
after = {o["shipment_box_id"]: o["work_status"] for st in models.WORK_STATUS_LIST for o in repo.list_orders_by_work_status(st)}
check("발송대기→배송중 전진", after.get("5002") == "배송중", str(after))
check("취소 요청 → 신규주문에서 빠짐(주문종료)", "5001" not in after)
conn = database.get_connection()
closed = conn.execute("SELECT work_status FROM orders WHERE market_name='toss' AND shipment_box_id='5001'").fetchone()
conn.close()
check("주문종료로 기록", closed and closed["work_status"] == models.WORK_STATUS_CLOSED)

# 4) 쿠팡 수집에 토스 합류 + 토스 오류가 쿠팡 수집을 막지 않음
sync_service._fetch_statuses_with_retry = lambda *a, **k: []
market_sync_service._ORDER_CACHE.clear()
DATA[:] = [raw(1010, 5010, "PREPARING_PRODUCT")]
res = sync_service.sync_orders_for_stage(models.WORK_STATUS_READY_TO_SHIP, date(2026, 12, 1), date(2026, 12, 6))
check("쿠팡 수집에 토스 합류(신규 1건)", res["new_count"] == 1 and res["status"] in ("success", "partial"), str(res))


def boom(*a, **k):
    raise toss_client.TossError("테스트 오류")


toss_client.fetch_orders = boom
market_sync_service._ORDER_CACHE.clear()
res = sync_service.sync_orders_for_stage(models.WORK_STATUS_READY_TO_SHIP, date(2026, 12, 1), date(2026, 12, 6))
check("토스 오류 → 쿠팡 수집은 계속, 메시지만 남김", "토스" in (res.get("error_message") or "") and res["status"] != "fail", str(res))

# 5) 테무 주문 감지 안내
temu_client.count_orders = lambda *a, **k: 3
r5 = market_sync_service.sync_other_markets(models.WORK_STATUS_NEW, date(2026, 12, 1), date(2026, 12, 6))
check("테무 주문 있으면 안내", any("테무" in n and "3건" in n for n in r5["notes"]), str(r5["notes"]))

# 6) 쿠팡 전용 동작 차단
toss_order = repo.list_orders_by_work_status(models.WORK_STATUS_READY_TO_SHIP)[0]
check("송장 등록 차단", sync_service.register_invoice_and_move_to_shipping(toss_order, "CJGLS", "123", "")["succeeded"] is False)
check("송장 수정 차단", sync_service.update_invoice_for_shipping(toss_order, "CJGLS", "123")["succeeded"] is False)
mv = sync_service.move_orders_to_ready_to_ship([toss_order])
check("발송대기 이동 차단(실패로 안내)", mv["moved_count"] == 0 and len(mv["failed"]) == 1 and "토스" in mv["failed"][0]["message"], str(mv))

# 7) 국내 위탁상품: 통관검증 불필요 → '해당없음(국내)', 발송 가능, 검증·GR 매칭 대상 제외
from services import customs_service  # noqa: E402
from ui import common  # noqa: E402

conn = database.get_connection()
vs = [r["validation_status"] for r in conn.execute(
    "SELECT s.validation_status FROM shipping_information s JOIN orders o ON o.id = s.order_id WHERE o.market_name = 'toss'").fetchall()]
conn.close()
check("토스 주문 통관검증=해당없음(국내)", vs and all(v == models.VALIDATION_STATUS_NOT_REQUIRED for v in vs), str(vs))
toss_now = [o for o in repo.list_orders_by_work_status(models.WORK_STATUS_READY_TO_SHIP) if o["market_name"] == "toss"][0]
row = common.build_full_row(toss_now, 1, reveal=True)
check("표에서 '발송 가능 여부'=가능", row["발송 가능 여부"] == "가능" and row["통관검증 상태"] == "해당없음(국내)",
      f"{row['통관검증 상태']}/{row['발송 가능 여부']}")
res = customs_service.run_official_check(toss_now)   # 네트워크 없이 끝나야 함(유니패스 조회 안 함)
check("관세청 공식검증 건너뜀(해당없음)", res.status_code == models.VALIDATION_STATUS_NOT_REQUIRED and res.is_success, res.status_code)
repo.insert_order(market_name="coupang", market_order_id="C-1", shipment_box_id="CB-1", ordered_at="2026-12-05T10:00:00",
                  market_status="INSTRUCT", raw_response_json="{}", work_status=models.WORK_STATUS_READY_TO_SHIP,
                  shipping_fee=0, settlement_amount=None, market_account_id=mr.list_market_accounts(platform="coupang")[0]["id"])
missing = {o["market_order_id"] for o in repo.list_ready_to_ship_missing_gr()}
check("GR 채우기 대상: 쿠팡만, 토스 제외", "C-1" in missing and not (missing & {"1002", "1010"}), str(missing))

print("\n결과:", "모두 통과" if ok else "실패 있음")
sys.exit(0 if ok else 1)

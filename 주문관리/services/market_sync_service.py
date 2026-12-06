# ==========================================================
# 쿠팡 외 마켓(토스·테무) 주문 수집 (services/market_sync_service.py)
# ----------------------------------------------------------
# 쿠팡 수집(sync_service.sync_orders_for_stage) 뒤에 같이 호출돼, 등록된 토스·테무 계정의
# 주문을 가져와 같은 주문 표(orders)에 저장합니다. orders.market_name='toss'/'temu'로 구분합니다.
#
# 토스: 주문 API 응답을 앱 형식으로 변환해 저장(단계 분류는 아래 TOSS_STAGE_BY_STATUS).
#       한 번의 조회로 모든 상태를 받아 단계 이동·취소 정리를 함께 합니다.
# 테무: 주문이 0건이라 응답 구조를 확인하지 못해 변환은 아직 없습니다.
#       주문이 생기면 건수로 감지해 결과 메시지로 알려줍니다.
# ==========================================================

import json
import time
from datetime import date, timedelta

import models
from integrations import temu_client, toss_client
from repositories import market_repository, order_repository
from services import sync_service

# 토스 주문상품 상태 → 앱 단계. ★문서에 상태 뜻이 없어 이름 기준 추정입니다(실주문 흐름으로 확인하며 보정).
TOSS_STAGE_BY_STATUS = {
    "PAID": models.WORK_STATUS_NEW,
    "PREPARING_PRODUCT": models.WORK_STATUS_READY_TO_SHIP,
    "DELIVERING": models.WORK_STATUS_SHIPPING,
    "DELIVERED": models.WORK_STATUS_DELIVERED,
    "CONFIRMED_ORDER": models.WORK_STATUS_PURCHASE_CONFIRMED,
}
# 취소·반품 계열 → 주문종료(발송하면 안 되는 주문). 쿠팡의 '반품신청 → 주문종료'와 같은 취급.
TOSS_CLOSED_STATUSES = {
    "CANCELED_PAYMENT", "CLAIM_REQUESTED_CANCEL", "REQUESTED_RETURN", "ONGOING_RETURN", "COMPLETED_RETURN",
}
# 알려졌지만 단계를 정하지 않는 상태(결제 전, 교환 계열, 클레임 반려·회수 진행 등): 새로 저장하지도, 기존 단계를
# 바꾸지도 않고 조용히 건너뜁니다. 이 목록에도 없는 '모르는 상태'가 오면 결과 메시지로 알려줍니다.
TOSS_IGNORED_STATUSES = {
    "BEFORE_PAYMENT", "REQUESTED_EXCHANGE", "ONGOING_EXCHANGE", "COMPLETED_EXCHANGE",
    "CLAIM_REJECTED_CANCEL", "CLAIM_REJECTED_RETURN", "CLAIM_REJECTED_EXCHANGE",
    "CLAIM_COLLECTING", "CLAIM_COLLECTED", "CLAIM_DELIVERING",
}

_ORDER_CACHE: dict = {}      # (계정id, 시작, 끝) → (시각, 변환된 주문들)  — 한 번의 수집 안에서 4개 단계가 같은 조회를 반복하지 않게
_CACHE_SECONDS = 20


def _fetch_toss(account: dict, period_from: date, period_to: date) -> list:
    key = (account["id"], period_from.isoformat(), period_to.isoformat())
    cached = _ORDER_CACHE.get(key)
    if cached and time.time() - cached[0] < _CACHE_SECONDS:
        return cached[1]
    raws = toss_client.fetch_orders(account["api_access_key"] or "", account["api_secret_key"] or "",
                                    period_from, period_to)
    orders = [toss_client.to_internal_order(r) for r in raws]
    _ORDER_CACHE[key] = (time.time(), orders)
    return orders


def _sync_toss_account(account: dict, period_from: date, period_to: date) -> dict:
    """토스 계정 하나를 수집합니다. 돌려주는 값: {fetched, new, updated, closed, skipped}"""
    orders = _fetch_toss(account, period_from, period_to)
    market = market_repository.PLATFORM_TOSS
    existing_map = order_repository.find_orders_map(market, [o["market_order_id"] for o in orders])
    rank = {ws: i for i, ws in enumerate(models.WORK_STATUS_LIST)}
    new = updated = closed = skipped = 0
    unknown = set()
    for order in orders:
        status = order["market_status"]
        key = (str(order["market_order_id"]), str(order["shipment_box_id"]))
        existing = existing_map.get(key)

        if status in TOSS_CLOSED_STATUSES:
            # 이미 앱에 있는 주문만 주문종료로 옮깁니다(없는 취소 주문은 굳이 저장하지 않음).
            if existing and existing.get("work_status") != models.WORK_STATUS_CLOSED:
                order_repository.update_work_status(existing["id"], models.WORK_STATUS_CLOSED,
                                                    changed_by="auto-toss-claim")
                closed += 1
            continue

        target = TOSS_STAGE_BY_STATUS.get(status)
        if target is None:
            if status not in TOSS_IGNORED_STATUSES:
                skipped += 1  # 정말 모르는 상태만 센다
                unknown.add(status)
            continue
        # 원본이 그대로고 이미 이 단계(이상)면 쓸 게 없음(생략)
        if existing and (existing.get("raw_response_json") or "") == json.dumps(order, ensure_ascii=False) \
                and rank.get(existing.get("work_status"), -1) >= rank.get(target, -1):
            continue
        result = sync_service._save_one_order(order, target, account["id"], market_name=market)
        if result == "new":
            new += 1
        else:
            updated += 1
    return {"fetched": len(orders), "new": new, "updated": updated, "closed": closed, "skipped": skipped,
            "unknown": sorted(unknown)}


def sync_other_markets(work_status: str, period_from=None, period_to=None) -> dict:
    """토스·테무 계정을 수집합니다(쿠팡 수집 뒤에 호출). 한 계정이 실패해도 쿠팡 수집에는 영향이 없습니다.
    돌려주는 값: {new, updated, errors:[메시지], notes:[안내 메시지]}"""
    out = {"new": 0, "updated": 0, "errors": [], "notes": []}
    today = date.today()
    pf = period_from or (today - timedelta(days=7))
    pt = period_to or today

    for account in market_repository.list_market_accounts(platform=market_repository.PLATFORM_TOSS):
        if account.get("connection_type") != "api" or not account.get("api_access_key"):
            continue
        try:
            r = _sync_toss_account(account, pf, pt)
            out["new"] += r["new"]
            out["updated"] += r["updated"]
            if r["skipped"]:
                out["notes"].append(
                    f"[토스 {account['market_name']}] 모르는 주문 상태 {', '.join(r['unknown'])} — {r['skipped']}건은 건너뜀")
        except toss_client.TossError as error:
            out["errors"].append(f"[토스 {account['market_name']}] {error}")
        except Exception as error:  # noqa: BLE001 (토스 문제로 쿠팡 수집이 멈추면 안 됨)
            out["errors"].append(f"[토스 {account['market_name']}] 수집 중 오류: {error}")

    for account in market_repository.list_market_accounts(platform=market_repository.PLATFORM_TEMU):
        if account.get("connection_type") != "api" or not account.get("api_access_key"):
            continue
        try:
            count = temu_client.count_orders(account["api_access_key"], account["api_secret_key"] or "",
                                             account.get("api_access_token") or "")
            if count:
                out["notes"].append(
                    f"[테무 {account['market_name']}] 주문 {count}건이 있지만 주문 해석 규칙이 아직 없어 가져오지 않았습니다 "
                    "(테무 주문 구조 확인 후 연동 예정)")
        except temu_client.TemuError as error:
            out["errors"].append(f"[테무 {account['market_name']}] {error}")
        except Exception as error:  # noqa: BLE001
            out["errors"].append(f"[테무 {account['market_name']}] 확인 중 오류: {error}")
    # 국내 위탁상품은 통관검증 대상이 아님 → 상태를 '해당없음(국내)'로 맞춰 '발송 가능'으로 표시되게 함(멱등)
    try:
        order_repository.mark_validation_not_required()
    except Exception as error:  # noqa: BLE001
        out["errors"].append(f"[토스·테무] 통관검증 표시 중 오류: {error}")
    return out

# ==========================================================
# 쿠팡 주문 수집 업무 로직 (services/sync_service.py)
# ----------------------------------------------------------
# "수집하기" 버튼을 눌렀을 때 실제로 일어나는 일을 담당합니다.
#   1. 등록된 마켓 계정(상점)마다 CoupangClient로 (그 화면 단계에 해당하는
#      상태의) 주문 목록을 가져온다
#   2. 이미 저장된 주문이면 -> 최신 정보로 갱신 + 단계가 더 진행됐으면 우리
#      작업상태도 같이 앞으로 이동시킨다 (뒤로는 되돌리지 않음)
#   3. 처음 보는 주문이면 -> 그 단계 상태로, 어느 계정 것인지 표시해서 저장한다
#   4. 이번 수집 결과를 이력(api_sync_history)에 남긴다
#
# 화면(신규주문/발송대기/배송중/배송완료)마다 "수집하기"를 누르면, 그 화면에
# 해당하는 쿠팡 원본 상태를 직접 조회합니다. 그래서 사용자님이 쿠팡 Wing에서
# 직접 처리한 주문도(예: 우리 앱을 거치지 않고 쿠팡에서 바로 송장을 등록한 경우)
# 각 화면에서 다시 수집하면 알맞은 단계에 나타납니다.
#
# 상점(쿠팡 계정)을 여러 개 등록해두셨으면, "설정 > 마켓 연동 관리"에 등록된
# 모든 쿠팡 계정을 순서대로 돌면서 다 가져옵니다.
# ==========================================================

import json
import time
from datetime import date, datetime, timedelta

import models
from integrations.coupang_client import CoupangApiError, CoupangClient
from repositories import claims_repository, market_repository, order_repository, settings_repository


def _fetch_statuses_with_retry(client, market_statuses, period_from, period_to, attempts=3):
    """
    한 계정의 여러 상태 주문을 가져옵니다. 쿠팡이 일시적 오류(504 서버오류,
    429 호출한도)를 내면 잠깐 쉬었다가 다시 시도합니다. 이 재시도가 없으면
    504 한 번에 그 계정 주문이 통째로 빠져서, 배송중으로 넘어간 주문이 발송대기에
    그대로 남는 문제가 생깁니다.
    """
    last_error = None
    for attempt in range(attempts):
        try:
            raw_orders = []
            for market_status in market_statuses:
                raw_orders.extend(client.fetch_orders_by_status(market_status, period_from, period_to))
            return raw_orders
        except CoupangApiError as error:
            last_error = error
            if getattr(error, "retryable", False) and attempt < attempts - 1:
                time.sleep(3 * (attempt + 1))  # 3초, 6초로 점점 길게 쉬고 재시도
                continue
            raise
    raise last_error

MARKET_NAME = "coupang"
LAST_SYNC_SETTING_KEY_PREFIX = "last_sync_at"
LAST_FETCHED_COUNT_KEY_PREFIX = "last_fetched_count"

# 각 내부 작업 단계가 쿠팡의 어느 원본 상태에 해당하는지 (2026-07-18 공식 문서로 확인).
# 신규주문=결제완료(ACCEPT), 발송대기=상품준비중(INSTRUCT). '발송대기로 이동'을 누르면
# 쿠팡에 상품준비중 처리를 요청해 ACCEPT→INSTRUCT로 넘어갑니다.
# 배송중은 쿠팡에서 DEPARTURE(배송지시)와 DELIVERING(배송중) 두 상태 다 해당합니다.
# 배송완료는 FINAL_DELIVERY(배송완료)와 NONE_TRACKING(업체직송/직접배송·무추적) 둘 다 해당합니다.
# ※ 업체직송(NONE_TRACKING)은 택배 추적이 없어 쿠팡이 배송완료 스캔을 못 하지만,
#   발송된 '배송완료 상당' 상태입니다. 이걸 배송완료로 봐야 배송중에 갇히지 않습니다.
WORK_STATUS_TO_MARKET_STATUSES = {
    models.WORK_STATUS_NEW: ["ACCEPT"],
    models.WORK_STATUS_READY_TO_SHIP: ["INSTRUCT"],
    models.WORK_STATUS_SHIPPING: ["DEPARTURE", "DELIVERING"],
    models.WORK_STATUS_DELIVERED: ["FINAL_DELIVERY", "NONE_TRACKING"],
}


def _last_sync_key(work_status: str) -> str:
    return f"{LAST_SYNC_SETTING_KEY_PREFIX}:{work_status}"


def _last_fetched_count_key(work_status: str) -> str:
    return f"{LAST_FETCHED_COUNT_KEY_PREFIX}:{work_status}"


def _client_for_account(account: dict) -> CoupangClient:
    return CoupangClient(
        vendor_id=account["api_vendor_id"],
        access_key=account["api_access_key"],
        secret_key=account["api_secret_key"],
        account_name=account["market_name"],
    )


def _is_coupang_order(order: dict) -> bool:
    """이 주문이 쿠팡 주문인지(market_name이 비어 있는 옛 데이터는 쿠팡으로 봄)."""
    return (order.get("market_name") or MARKET_NAME) == MARKET_NAME


def _non_coupang_message(order: dict, action: str) -> str:
    label = {"toss": "토스", "temu": "테무"}.get(order.get("market_name"), order.get("market_name") or "쿠팡 외")
    return (f"{label} 주문은 앱에서 {action}을(를) 아직 지원하지 않습니다. "
            f"{label} 판매자 화면에서 처리해주세요.")


def _client_for_order(order: dict) -> CoupangClient:
    """주문이 어느 마켓 계정 것인지 찾아서, 그 계정 정보로 클라이언트를 만듭니다."""
    account_id = order.get("market_account_id")
    if account_id:
        account = market_repository.get_market_account(account_id)
        if account:
            return _client_for_account(account)
    # 계정 정보가 없으면(예전 데이터, Mock 등) .env 기본 계정을 씁니다.
    return CoupangClient()


def _maybe_advance_work_status(order_id: int, current_status: str, target_status: str) -> None:
    """
    쿠팡에서 다시 가져온 주문이 이미 더 진행된 단계라면, 우리 작업상태도 같이
    앞으로 이동시킵니다. (뒤로는 절대 되돌리지 않습니다 - 순서가 뒤바뀐 응답으로
    실수로 단계가 되돌아가는 일을 막기 위함)
    """
    if current_status == target_status:
        return
    # ★주문종료(취소·반품 등)됐던 주문이 쿠팡 '활성 목록'에 다시 나타나면(예: 반품접수를
    #   고객이 철회) 되살립니다. 쿠팡이 배송지시(DEPARTURE) 등 활성 상태로 돌려준다는 건
    #   그 취소·반품이 되돌려졌다는 뜻이라, 쿠팡 실제 상태대로 그 단계로 복귀시킵니다.
    if current_status == models.WORK_STATUS_CLOSED:
        # ★환불완료(RETURNS_COMPLETED)된 건을 '배송완료/구매확정'으로 되살리지 않습니다.
        #   쿠팡은 환불돼도 배송완료(FINAL_DELIVERY)를 유지해, 수집 때 되살아나 주문종료와
        #   무한 왕복할 수 있기 때문입니다. (발송대기/배송중 등 배송 전 단계로의 복귀는 허용
        #   — 취소 철회로 쿠팡이 다시 활성화한 경우라 되살려야 함. 실측 이주희 건)
        if target_status in (models.WORK_STATUS_DELIVERED, models.WORK_STATUS_PURCHASE_CONFIRMED) \
                and order_repository.order_has_completed_refund(order_id):
            return
        # ★진행중 반품(반품접수)이 있는 주문은 '신규/발송대기/배송중'으로 되살리지 않습니다.
        #   반품신청하면 배송 흐름에서 빠져야 하는데, 쿠팡이 배송중(DEPARTURE)을 유지하는
        #   경우가 있어 수집 때 되살아나 주문종료와 왕복하던 문제. 반품이 철회(→완료 처리)되면
        #   더는 진행중이 아니라 다음 수집에서 정상 복귀합니다(자동 회복). 실측 임동주 건.
        if target_status in (models.WORK_STATUS_NEW, models.WORK_STATUS_READY_TO_SHIP,
                             models.WORK_STATUS_SHIPPING) \
                and order_repository.order_has_active_return(order_id):
            return
        order_repository.update_work_status(order_id, target_status, changed_by="auto-revive")
        return
    try:
        current_index = models.WORK_STATUS_LIST.index(current_status)
        target_index = models.WORK_STATUS_LIST.index(target_status)
    except ValueError:
        return
    if target_index > current_index:
        order_repository.update_work_status(order_id, target_status, changed_by="auto")


def _save_one_order(raw_order: dict, target_work_status: str, market_account_id: int,
                    market_name: str = MARKET_NAME) -> str:
    """
    주문 하나를 저장하거나 갱신합니다.
    새로 저장했으면 "new", 이미 있어서 갱신했으면 "updated"를 돌려줍니다.
    """
    market_order_id = raw_order["market_order_id"]
    shipment_box_id = raw_order["shipment_box_id"]
    raw_json = json.dumps(raw_order, ensure_ascii=False)

    existing = order_repository.find_by_market_order(market_name, market_order_id, shipment_box_id)

    # ★전량취소 박스: 쿠팡이 상품준비중으로 남겨 둬도 품목이 전부 취소(남은 수량 0)면 보낼 게 없으므로
    #   신규주문/발송대기로 살리지 않고 '주문종료'로 둡니다. (부분취소는 남은 수량으로 그대로 진행)
    _items = raw_order.get("items") or []
    fully_canceled = bool(_items) and all(
        int(i.get("canceled_quantity") or 0) > 0 and int(i.get("quantity") or 0) == 0 for i in _items
    )
    if fully_canceled and target_work_status in (models.WORK_STATUS_NEW, models.WORK_STATUS_READY_TO_SHIP):
        target_work_status = models.WORK_STATUS_CLOSED

    if existing:
        order_id = existing["id"]
        order_repository.update_order_from_market(
            order_id,
            raw_order["market_status"],
            raw_json,
            shipping_fee=raw_order.get("shipping_fee"),
            settlement_amount=raw_order.get("settlement_amount"),
            orderer_name=raw_order.get("orderer_name"),
            orderer_phone=raw_order.get("orderer_phone"),
            paid_at=raw_order.get("paid_at"),
            remote_area=raw_order.get("remote_area"),
            market_delivery_company_name=raw_order.get("market_delivery_company_name"),
            market_invoice_number=raw_order.get("market_invoice_number"),
        )
        if target_work_status == models.WORK_STATUS_CLOSED:
            # 전량취소 박스: 신규/발송대기에 있으면 주문종료로(이미 종료면 그대로 — 되살리지 않음).
            if existing["work_status"] in (models.WORK_STATUS_NEW, models.WORK_STATUS_READY_TO_SHIP):
                order_repository.update_work_status(order_id, models.WORK_STATUS_CLOSED,
                                                    changed_by="auto-fully-canceled")
        else:
            _maybe_advance_work_status(order_id, existing["work_status"], target_work_status)
        result = "updated"
    else:
        order_id = order_repository.insert_order(
            market_name=market_name,
            market_order_id=market_order_id,
            shipment_box_id=shipment_box_id,
            ordered_at=raw_order["ordered_at"],
            market_status=raw_order["market_status"],
            raw_response_json=raw_json,
            work_status=target_work_status,
            shipping_fee=raw_order.get("shipping_fee"),
            settlement_amount=raw_order.get("settlement_amount"),
            market_account_id=market_account_id,
            orderer_name=raw_order.get("orderer_name"),
            orderer_phone=raw_order.get("orderer_phone"),
            paid_at=raw_order.get("paid_at"),
            remote_area=raw_order.get("remote_area"),
            market_delivery_company_name=raw_order.get("market_delivery_company_name"),
            market_invoice_number=raw_order.get("market_invoice_number"),
        )
        order_repository.record_status_history(order_id, None, target_work_status, "auto")
        result = "new"

    order_repository.replace_order_items(order_id, raw_order["items"])
    order_repository.upsert_shipping_information(order_id, raw_order)

    return result


def sync_orders_for_stage(work_status: str, period_from=None, period_to=None) -> dict:
    """
    지정한 내부 작업 단계(work_status)에 해당하는 쿠팡 주문을, 등록된 쿠팡
    계정(상점) 전부에서 가져와 저장합니다.
    period_from/period_to(date 객체)를 주면 그 결제일시 범위만 가져옵니다.
    화면에 보여줄 결과 요약(dict)을 돌려줍니다.
    """
    market_statuses = WORK_STATUS_TO_MARKET_STATUSES.get(work_status)
    if not market_statuses:
        raise ValueError(f"'{work_status}' 단계는 쿠팡에서 직접 수집할 수 없습니다.")

    accounts = market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)

    period_from_text = period_from.isoformat() if period_from else None
    period_to_text = period_to.isoformat() if period_to else None

    if not accounts:
        message = "등록된 쿠팡 계정이 없습니다. 설정 화면에서 마켓 계정을 먼저 등록해주세요."
        order_repository.record_sync_history(
            mode="unknown", fetched_count=0, new_count=0, updated_count=0, error_count=1,
            status="fail", error_message=message, period_from=period_from_text, period_to=period_to_text,
        )
        return {
            "status": "fail", "fetched_count": 0, "new_count": 0, "updated_count": 0,
            "error_count": 1, "error_message": message, "retryable": False,
        }

    total_fetched = 0
    total_new = 0
    total_updated = 0
    total_errors = 0
    error_messages = []
    last_mode = "mock"

    # ★계정별 조회는 대부분 쿠팡 API 대기 시간 → 여러 계정을 '동시에' 가져옵니다.
    #   (순차면 계정 조회시간이 합산, 병렬이면 가장 느린 계정 하나로 수렴)
    #   저장(DB 쓰기)은 커넥션 풀 경합을 피하려고 아래에서 순차로 처리합니다.
    def _fetch_one(account):
        client = _client_for_account(account)
        try:
            return account, client, _fetch_statuses_with_retry(
                client, market_statuses, period_from, period_to), None
        except CoupangApiError as error:
            return account, client, None, error

    if len(accounts) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(accounts))) as _ex:
            fetch_results = list(_ex.map(_fetch_one, accounts))
    else:
        fetch_results = [_fetch_one(accounts[0])]

    for account, client, raw_orders, fetch_error in fetch_results:
        last_mode = client.mode
        if fetch_error is not None:
            total_errors += 1
            error_messages.append(f"[{account['market_name']}] {fetch_error}")
            continue

        total_fetched += len(raw_orders)
        # ★기존 주문을 한 번에 조회(주문마다 find 하던 N+1 제거) + '안 바뀐 주문은 쓰기 생략'.
        #   원본 JSON이 그대로고 이미 이 단계(이상)면 update/상품/배송 재기록을 건너뜁니다.
        #   → 재수집 때 대부분 그대로라 클라우드 왕복이 확 줄어듭니다.
        _existing_map = order_repository.find_orders_map(
            MARKET_NAME, [r["market_order_id"] for r in raw_orders])
        _rank = {ws: idx for idx, ws in enumerate(models.WORK_STATUS_LIST)}
        for raw_order in raw_orders:
            try:
                _key = (str(raw_order["market_order_id"]), str(raw_order["shipment_box_id"]))
                _ex = _existing_map.get(_key)
                if _ex and (_ex.get("raw_response_json") or "") == json.dumps(raw_order, ensure_ascii=False) \
                        and _rank.get(_ex.get("work_status"), -1) >= _rank.get(work_status, -1):
                    continue  # 원본 동일 + 이미 이 단계(이상) → 쓸 게 없음(생략)
                result = _save_one_order(raw_order, work_status, account["id"])
                if result == "new":
                    total_new += 1
                else:
                    total_updated += 1
            except Exception as error:  # 저장 중 예상 못한 문제가 생겨도 나머지 주문은 계속 처리합니다.
                total_errors += 1
                error_messages.append(f"[{account['market_name']}] {error}")

    # ★토스·테무 주문도 같은 수집에 합류시킵니다(쿠팡 결과와 별개 — 여기서 실패해도 쿠팡 수집은 그대로).
    _coupang_errors = total_errors  # 쿠팡 쪽 오류 수(토스·테무 오류와 구분: 쿠팡이 정상이면 전체를 '실패'로 보이지 않게)
    try:
        from services import market_sync_service
        _other = market_sync_service.sync_other_markets(work_status, period_from, period_to)
        total_new += _other["new"]
        total_updated += _other["updated"]
        total_errors += len(_other["errors"])
        error_messages.extend(_other["errors"])
        error_messages.extend(_other["notes"])  # 안내(테무 주문 감지 등)는 오류 집계에 안 넣고 메시지로만
    except Exception as error:  # noqa: BLE001
        total_errors += 1
        error_messages.append(f"[토스·테무] 수집 중 오류: {error}")

    if total_errors == 0:
        status = "success"
    elif total_new + total_updated > 0 or _coupang_errors == 0:
        status = "partial"
    else:
        status = "fail"

    error_message = " / ".join(error_messages) if error_messages else None

    order_repository.record_sync_history(
        mode=last_mode,
        fetched_count=total_fetched,
        new_count=total_new,
        updated_count=total_updated,
        error_count=total_errors,
        status=status,
        error_message=error_message,
        period_from=period_from_text,
        period_to=period_to_text,
    )
    settings_repository.set_setting(_last_sync_key(work_status), datetime.now().isoformat(timespec="seconds"))
    # "지금 쿠팡에 실제로 몇 건 있는지"를 저장해둡니다 (우리 DB에 누적된 건수와는
    # 다른 개념 - 이건 방금 쿠팡에 물어봐서 받은 실시간 건수입니다).
    if status != "fail":
        settings_repository.set_setting(_last_fetched_count_key(work_status), str(total_fetched))

    return {
        "status": status,
        "fetched_count": total_fetched,
        "new_count": total_new,
        "updated_count": total_updated,
        "error_count": total_errors,
        "error_message": error_message,
    }


def sync_new_orders(period_from=None, period_to=None) -> dict:
    """신규주문(결제완료) 화면의 '수집하기'용 별칭입니다."""
    return sync_orders_for_stage(models.WORK_STATUS_NEW, period_from, period_to)


# 쿠팡에서 실제로 조회 가능한(수집 가능한) 주문 단계들. 순서대로 둡니다.
# 구매확정은 쿠팡에 판매자용 조회 API가 없어서 제외합니다.
COLLECTABLE_ORDER_STAGES = [
    models.WORK_STATUS_NEW,
    models.WORK_STATUS_READY_TO_SHIP,
    models.WORK_STATUS_SHIPPING,
    models.WORK_STATUS_DELIVERED,
]


def quick_reconcile_ready_to_ship() -> dict:
    """발송대기 '빠른 실시간' 정리 — 발송대기 화면 새로고침용.
    reconcile_active_orders는 계정마다 '모든 상태(배송완료까지) 90일치'를 받아와 느립니다(실측 87초).
    여기서는 ① 쿠팡 '상품준비중(INSTRUCT)' 목록만 받아오고 ② DB엔 발송대기인데 그 목록에 '없는'
    주문만 주문번호로 건별 조회해 판단합니다(보통 몇 건 → 수 초).
      - 쿠팡이 뺐다(취소·반품, 400) → 주문종료
      - 박스의 남은 수량 0(전량취소) → 주문종료
      - 이미 다음 단계(배송지시 등) → 그 단계로 전진
      - 조회 실패·박스 정보 없음 → 건드리지 않음(오판 방지)
    반환: {status, closed_count, advanced_count, checked_count, error_message}"""
    accounts = market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)
    order_rank = {ws: i for i, ws in enumerate(models.WORK_STATUS_LIST)}
    closed = advanced = checked = 0
    errors = []
    for account in accounts or []:
        active = order_repository.list_active_orders_for_account(
            account["id"], [models.WORK_STATUS_READY_TO_SHIP])
        if not active:
            continue
        dates = []
        for o in active:
            try:
                dates.append(date.fromisoformat((o.get("ordered_at") or "")[:10]))
            except (TypeError, ValueError):
                pass
        floor = date.today() - timedelta(days=90)
        fetch_from = max(min(dates) - timedelta(days=2), floor) if dates else floor
        client = _client_for_account(account)
        try:
            live = _fetch_statuses_with_retry(client, ["INSTRUCT"], fetch_from, date.today())
        except CoupangApiError as error:
            errors.append(f"[{account['market_name']}] {error}")
            continue
        live_boxes = {str(o["shipment_box_id"]) for o in live}

        missing = {}
        for o in active:
            if str(o["shipment_box_id"]) not in live_boxes:
                missing.setdefault(str(o["market_order_id"]), []).append(o)
        for moid, orders in missing.items():
            checked += 1
            try:
                kind, boxes = client.probe_order_boxes(moid)
            except Exception as error:  # noqa: BLE001
                errors.append(f"{moid}: {error}")
                continue
            if kind == "removed":
                for o in orders:
                    order_repository.update_work_status(o["id"], models.WORK_STATUS_CLOSED,
                                                        changed_by="auto-rts-refresh")
                    closed += 1
            elif kind == "boxes":
                for o in orders:
                    info = boxes.get(str(o["shipment_box_id"]))
                    if not info:
                        continue  # 박스 정보 없음 → 보류
                    status, remaining, canceled = info
                    if remaining == 0 and canceled > 0:
                        order_repository.update_work_status(o["id"], models.WORK_STATUS_CLOSED,
                                                            changed_by="auto-rts-refresh")
                        closed += 1
                        continue
                    target = models.map_market_status_to_work_status(status, o["work_status"])
                    if order_rank.get(target, -1) > order_rank.get(o["work_status"], -1):
                        order_repository.update_work_status(o["id"], target, changed_by="auto-rts-refresh")
                        advanced += 1
            else:
                errors.append(f"{moid}: {boxes}")
    return {
        "status": "partial" if errors else "success",
        "closed_count": closed,
        "advanced_count": advanced,
        "checked_count": checked,
        "error_message": " / ".join(errors[:5]) if errors else None,
    }


def reconcile_active_orders(period_from=None, period_to=None) -> dict:
    """
    신규주문/발송대기 주문을 쿠팡 '실제 상태'와 맞춥니다.
      - 쿠팡에서 이미 다음 단계로 넘어간 주문(예: 발송돼서 배송지시=DEPARTURE) → 그 단계(배송중 등)로 '전진'
      - 쿠팡 목록에서 아예 사라진 주문(취소·반품 등) → '주문종료'

    ⚠️ 넘겨받은 period_from/to는 무시하고, 실제 활성 주문들의 주문일 범위(최대 90일)로
    조회합니다. 그래야 오래되어 수집 기간 밖에 있는 발송대기 주문도 빠짐없이 정리됩니다.
    (예전엔 '사라진 것만 종료'했고 기간도 좁아서, 이미 발송된 주문이 발송대기에 계속 쌓였음)

    안전장치: 계정 조회가 실패(504 등)하면 그 계정은 건드리지 않습니다. 또 조회 범위
    (최대 90일)보다 오래된 주문은 '사라졌다'로 오판하지 않도록 종료하지 않습니다.
    """
    accounts = market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)
    if not accounts:
        return {"status": "success", "closed_count": 0, "advanced_count": 0, "error_message": None}

    all_statuses = ["ACCEPT", "INSTRUCT", "DEPARTURE", "DELIVERING", "FINAL_DELIVERY"]
    active_stages = [models.WORK_STATUS_NEW, models.WORK_STATUS_READY_TO_SHIP]
    order_rank = {ws: i for i, ws in enumerate(models.WORK_STATUS_LIST)}

    def _order_date(order):
        try:
            return date.fromisoformat((order.get("ordered_at") or "")[:10])
        except (TypeError, ValueError):
            return None

    total_closed = 0
    total_advanced = 0
    errors = []

    for account in accounts:
        active = order_repository.list_active_orders_for_account(account["id"], active_stages)
        if not active:
            continue

        # 조회 기간 = 가장 오래된 활성 주문일 ~ 오늘 (최대 90일 전까지만). 활성 주문은 보통
        # 최근이라 실제 조회량은 작습니다.
        floor = date.today() - timedelta(days=90)
        dates = [d for d in (_order_date(o) for o in active) if d]
        fetch_from = max(min(dates) - timedelta(days=2), floor) if dates else floor
        fetch_to = date.today()

        client = _client_for_account(account)
        try:
            live_orders = _fetch_statuses_with_retry(client, all_statuses, fetch_from, fetch_to)
        except CoupangApiError as error:
            # 이 계정은 조회 실패 → 안전을 위해 건드리지 않습니다.
            errors.append(f"[{account['market_name']}] {error}")
            continue

        status_by_box = {str(o["shipment_box_id"]): o.get("market_status") for o in live_orders}

        for order in active:
            box = str(order["shipment_box_id"])
            current = order["work_status"]
            if box in status_by_box:
                # 쿠팡 실제 상태가 더 진행됐으면 그 단계로 전진(뒤로는 안 감).
                target = models.map_market_status_to_work_status(status_by_box[box], current)
                if order_rank.get(target, -1) > order_rank.get(current, -1):
                    order_repository.update_work_status(order["id"], target, changed_by="auto-reconcile")
                    total_advanced += 1
            else:
                # 쿠팡 목록에 없음: 조회 범위 안이면 취소·사라짐 → 종료.
                # 조회 범위(90일)보다 오래된 주문은 오판 방지를 위해 건드리지 않습니다.
                od = _order_date(order)
                if od is None or od >= fetch_from:
                    order_repository.update_work_status(order["id"], models.WORK_STATUS_CLOSED, changed_by="auto-reconcile")
                    total_closed += 1

    return {
        "status": "partial" if errors else "success",
        "closed_count": total_closed,
        "advanced_count": total_advanced,
        "error_message": " / ".join(errors) if errors else None,
    }


def advance_delivered_orders(progress=None) -> dict:
    """
    배송중(work_status=배송중) 주문을 쿠팡 '실제 상태'와 맞춥니다.
      ① 배송완료(FINAL_DELIVERY)·업체직송(NONE_TRACKING)으로 넘어간 건 → '배송완료' 단계로 전진.
      ② 아직 배송중인 건 → 쿠팡 원본상태(배송지시=DEPARTURE / 배송중=DELIVERING)를
         DB에 최신화. (배송중 화면의 하위탭 '배송지시/배송중'이 쿠팡과 정확히 일치하게 함)

    ⚠️ 배송중 화면의 '수집하기'는 결제일시 기간으로만 조회해서, 오래된 주문은 상태가
    바뀌어도 다시 안 잡혔습니다. 그래서 실제로는 배송중인데 DB엔 배송지시로 남는 문제가
    있었습니다. 이 함수가 배송중 주문들의 주문일 범위(최대 120일)로 라이브 조회해 바로잡습니다.

    - '전진'만 합니다(뒤로 되돌리거나 임의로 종료하지 않음). market_status는 라이브값으로
      덮어써 항상 쿠팡과 일치시킵니다.
    - 계정 조회가 실패(504 등)하면 그 계정은 건드리지 않습니다.

    반환: {status, scanned, advanced_count, substatus_updated, error_message}
    """
    accounts = market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)
    if not accounts:
        return {"status": "success", "scanned": 0, "advanced_count": 0,
                "substatus_updated": 0, "error_message": None}

    order_rank = {ws: i for i, ws in enumerate(models.WORK_STATUS_LIST)}
    delivered_rank = order_rank.get(models.WORK_STATUS_DELIVERED, -1)

    def _order_date(order):
        try:
            return date.fromisoformat((order.get("ordered_at") or "")[:10])
        except (TypeError, ValueError):
            return None

    total_scanned = 0
    total_advanced = 0
    total_substatus = 0
    total_closed = 0
    errors = []

    # 1) 계정별 배송중 주문·조회기간 준비(DB 읽기, 빠름).
    floor = date.today() - timedelta(days=120)
    fetch_to = date.today()
    jobs = []  # (account, shipping, fetch_from)
    for account in accounts:
        shipping = order_repository.list_active_orders_for_account(
            account["id"], [models.WORK_STATUS_SHIPPING]
        )
        if not shipping:
            continue
        total_scanned += len(shipping)
        dates = [d for d in (_order_date(o) for o in shipping) if d]
        fetch_from = max(min(dates) - timedelta(days=2), floor) if dates else floor
        jobs.append((account, shipping, fetch_from))

    # 2) 계정 조회(쿠팡 API 대기)는 '동시에' — 순차 합산 대신 가장 느린 계정으로 수렴.
    #    배송지시·배송중·배송완료·업체직송(무추적)을 함께 조회해 각 주문의 '현재 쿠팡 상태'를 확보.
    #    NONE_TRACKING은 택배 추적이 없어 FINAL_DELIVERY 스캔이 안 와서 배송중에 갇히던 문제 때문.
    # ★속도 핵심: 배송완료(FINAL_DELIVERY) '전체'를 긁지 않습니다(수천 건 → 수백 초).
    #   아직 배송 중인 '배송지시(DEPARTURE)·배송중(DELIVERING)'만 조회(건수 적음)하고,
    #   그 목록에 '없는' 배송중 주문만 건별로 쿠팡에 물어봐(probe) 배송완료/취소를 판정합니다.
    #   (우리 배송중 주문 대부분은 아직 DEPARTURE라 probe 대상은 소수 → 385초 → 수십 초)
    def _fetch_live(job):
        account, _shipping, fetch_from = job
        try:
            live = _fetch_statuses_with_retry(
                _client_for_account(account),
                ["DEPARTURE", "DELIVERING"], fetch_from, fetch_to)
            return job, live, None
        except CoupangApiError as error:
            return job, None, error

    if len(jobs) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as _ex:
            fetched = list(_ex.map(_fetch_live, jobs))
    else:
        fetched = [_fetch_live(j) for j in jobs]

    # 3) 처리(DB 쓰기)는 순차 — 커넥션 풀 경합 방지.
    clients = {}
    for acc_i, (job, live, fetch_error) in enumerate(fetched):
        account, shipping, fetch_from = job
        if fetch_error is not None:
            # 이 계정은 조회 실패 → 안전을 위해 건드리지 않습니다.
            errors.append(f"[{account['market_name']}] {fetch_error}")
            continue

        in_transit = {str(o["shipment_box_id"]): (o.get("market_status") or "").upper()
                      for o in live}
        absent = []  # 배송지시/배송중 목록에 없는 배송중 주문 → 전환됨(배송완료/취소) → 건별 확인
        for order in shipping:
            st = in_transit.get(str(order["shipment_box_id"]))
            if st in ("DEPARTURE", "DELIVERING"):
                # 아직 배송 중: 원본상태를 쿠팡 실제값으로 최신화.
                if order_repository.set_market_status(order["id"], st):
                    total_substatus += 1
            else:
                absent.append(order)

        if not absent:
            continue
        client = clients.get(account["id"])
        if client is None:
            client = clients[account["id"]] = _client_for_account(account)
        for order in absent:
            try:
                kind, detail = client.probe_order_state(order["market_order_id"])
            except Exception:  # noqa: BLE001
                kind, detail = "error", None
            dup = (detail or "").upper()
            if kind == "status" and dup in ("FINAL_DELIVERY", "NONE_TRACKING"):
                # 배송완료(또는 업체직송 무추적) → 배송완료로 전진.
                if delivered_rank > order_rank.get(order["work_status"], -1):
                    order_repository.update_work_status(
                        order["id"], models.WORK_STATUS_DELIVERED, changed_by="auto-advance")
                    total_advanced += 1
            elif kind == "status":
                # 아직 다른 배송상태 → 원본상태 갱신.
                if dup and order_repository.set_market_status(order["id"], dup):
                    total_substatus += 1
            elif kind == "removed":
                # 취소·반품으로 쿠팡이 배송에서 뺀 것 → 조회범위 안이면 주문종료로 정리.
                od = _order_date(order)
                if od is not None and od >= fetch_from:
                    order_repository.update_work_status(
                        order["id"], models.WORK_STATUS_CLOSED, changed_by="auto-reconcile-shipping")
                    total_closed += 1
            # error → 건드리지 않음

        if progress:
            try:
                progress(acc_i + 1, len(fetched))
            except Exception:  # noqa: BLE001
                pass

    return {
        "status": "partial" if errors else "success",
        "scanned": total_scanned,
        "advanced_count": total_advanced,
        "substatus_updated": total_substatus,
        "closed_count": total_closed,
        "error_message": " / ".join(errors) if errors else None,
    }


def advance_settled_orders(recognition_days: int = 45, progress=None) -> dict:
    """쿠팡 '정산(매출인식) 내역'에 뜬 주문 = 배송완료+매출확정된 주문입니다. 그 주문이 앱에서
    아직 활성(발송대기/배송중/배송완료)에 있으면 '구매확정'으로 전진시킵니다.

    ★왜 필요한가: 업체직송(직접배송) 완료 주문 등은 쿠팡 '주문서 조회(ordersheets)'에는 안
      나와서, FINAL_DELIVERY 기반 전진(advance_delivered)으로는 영영 배송중에 갇힙니다.
      하지만 '정산 내역'에는 뜨므로, 그걸 근거로 '쿠팡 데이터대로' 완료 처리합니다(추측 아님).
    - 전진만 합니다(뒤로 안 감). 정산에 없는 주문은 건드리지 않습니다.

    반환: {status, advanced_count, error_message}
    """
    accounts = market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)
    if not accounts:
        return {"status": "success", "advanced_count": 0, "error_message": None}

    order_rank = {ws: i for i, ws in enumerate(models.WORK_STATUS_LIST)}
    confirmed_rank = order_rank.get(models.WORK_STATUS_PURCHASE_CONFIRMED, -1)
    active = [models.WORK_STATUS_READY_TO_SHIP, models.WORK_STATUS_SHIPPING, models.WORK_STATUS_DELIVERED]

    rec_to = date.today() - timedelta(days=1)
    rec_from = date.today() - timedelta(days=recognition_days)

    total_advanced = 0
    errors = []
    for acc_i, account in enumerate(accounts):
        try:
            revenue = _client_for_account(account).fetch_revenue_history(rec_from, rec_to)
        except Exception as error:  # noqa: BLE001
            errors.append(f"[{account['market_name']}] 정산조회 실패: {error}")
            continue
        settled_ids = set(revenue.keys())
        if not settled_ids:
            continue
        active_orders = order_repository.list_active_orders_for_account(account["id"], active)
        # ★반품 진행 중인 주문은 구매확정으로 올리지 않습니다.
        #   쿠팡 정산내역에 떠도(매출인식), 그 주문에 '완료 안 된 반품접수'가 있으면
        #   구매확정은 아직 이릅니다. 반품이 완료되면 close/reconcile가 주문종료로,
        #   철회되면 다음 정산수집 때 구매확정으로 올립니다(자동 회복).
        _return_active = claims_repository.market_ids_with_active_returns(
            [o["market_order_id"] for o in active_orders])
        for order in active_orders:
            _moid = str(order["market_order_id"])
            if _moid in settled_ids and _moid not in _return_active and \
                    confirmed_rank > order_rank.get(order["work_status"], -1):
                order_repository.update_work_status(
                    order["id"], models.WORK_STATUS_PURCHASE_CONFIRMED, changed_by="auto-settled"
                )
                total_advanced += 1
        if progress:
            try:
                progress(acc_i + 1, len(accounts))
            except Exception:  # noqa: BLE001
                pass

    return {
        "status": "partial" if errors else "success",
        "advanced_count": total_advanced,
        "error_message": " / ".join(errors) if errors else None,
    }


def close_returned_active_orders() -> dict:
    """활성(신규주문/발송대기/배송중) 주문 중 '반품·취소 완료'된 건을 주문종료로 정리합니다.
    ★단, 클레임만 보고 바로 닫지 않고 '쿠팡에 건별로 실제 상태를 물어봐서(probe)' 결정합니다:
      - 쿠팡이 뺐다(removed, 400 "취소 또는 반품") → 주문종료.
      - 쿠팡이 아직 활성 상태를 준다(status=INSTRUCT/DEPARTURE 등) → 그대로 둠(살아있음).
      - 조회 실패(error) → 오판 방지로 건드리지 않음.
    (예전엔 완료 반품 표시만 보고 닫아서, 취소 철회로 재활성된 발송대기 주문이 수집마다
     발송대기↔주문종료를 무한 왕복하며 목록에서 사라졌습니다. 실측 2026-10 이주희 건.)
    ※ 배송완료/구매확정은 reconcile_returned_final_orders가 따로 담당합니다.
    반환: {status, closed_count, kept_count, error_message}"""
    try:
        targets = order_repository.list_active_orders_with_completed_claims()
    except Exception as error:  # noqa: BLE001
        return {"status": "fail", "closed_count": 0, "kept_count": 0, "error_message": str(error)}
    if not targets:
        return {"status": "success", "closed_count": 0, "kept_count": 0, "error_message": None}

    clients = {}
    closed = kept = errors = 0
    for o in targets:
        acc_id = o.get("market_account_id")
        client = clients.get(acc_id)
        if client is None:
            account = market_repository.get_market_account(acc_id) if acc_id else None
            if not account:
                errors += 1
                continue
            client = clients[acc_id] = _client_for_account(account)
        try:
            kind, _detail = client.probe_order_state(o["market_order_id"])
        except Exception:  # noqa: BLE001
            errors += 1
            kind = "error"
        if kind == "removed":
            order_repository.update_work_status(
                o["id"], models.WORK_STATUS_CLOSED, changed_by="auto-close-returned"
            )
            closed += 1
        elif kind == "status":
            kept += 1  # 쿠팡이 아직 활성으로 유지 → 그대로 둠
        # error → 건드리지 않음
    return {
        "status": "success",
        "closed_count": closed,
        "kept_count": kept,
        "error_message": (f"{errors}건 조회불가(그대로 둠)" if errors else None),
    }


def close_return_requested_active_orders() -> dict:
    """활성(신규/발송대기/배송중) 주문 중 '진행중 반품(반품접수)'이 있는 건을 주문종료로 정리합니다.
    (반품신청하면 배송 흐름에서 빼고 반품주문에서만 보이게 — 쿠팡이 배송중 유지해도 뺌)
    반환: {status, closed_count, error_message}"""
    try:
        n = order_repository.close_active_orders_with_pending_return()
        return {"status": "success", "closed_count": n, "error_message": None}
    except Exception as error:  # noqa: BLE001
        return {"status": "fail", "closed_count": 0, "error_message": str(error)}


def close_refunded_final_orders() -> dict:
    """배송완료·구매확정 주문 중 '환불완료(RETURNS_COMPLETED)'된 건을 주문종료로 정리합니다.
    (환불 끝난 건은 판매가 아니므로 배송완료·구매확정에서 빼고 반품완료에서만 보이게)
    반환: {status, closed_count, error_message}"""
    try:
        n = order_repository.close_refunded_final_orders()
        return {"status": "success", "closed_count": n, "error_message": None}
    except Exception as error:  # noqa: BLE001
        return {"status": "fail", "closed_count": 0, "error_message": str(error)}


def reconcile_returned_final_orders(progress=None) -> dict:
    """배송완료·구매확정에 있는 '반품/취소 클레임' 주문을 쿠팡과 '같이 움직이게' 맞춥니다.

    ★왜 건별 조회인가: 쿠팡은 반품완료된 주문 대부분을 배송완료에서 빼지만(단건조회 400
      "취소 또는 반품 되었습니다"), 일부는 반품표시가 있어도 배송완료(FINAL_DELIVERY)로
      그대로 유지합니다(실측 2026-09). 그래서 '반품이력'만으로 종료하면 안 되고, 각 주문을
      쿠팡에 실제로 물어봐서 '쿠팡이 실제로 뺀 것만' 주문종료로 정리합니다.
      - 쿠팡이 뺐다(removed) → 주문종료.
      - 쿠팡이 아직 상태를 준다(status) → 그대로 둠(쿠팡이 유지하므로).
      - 조회 실패(error) → 오판 방지로 건드리지 않음.
    반환: {status, closed_count, kept_count, error_message}"""
    try:
        targets = order_repository.list_final_orders_with_claims()
    except Exception as error:  # noqa: BLE001
        return {"status": "fail", "closed_count": 0, "kept_count": 0, "error_message": str(error)}
    if not targets:
        return {"status": "success", "closed_count": 0, "kept_count": 0, "error_message": None}

    clients = {}
    closed = kept = errors = 0
    total = len(targets)
    for i, o in enumerate(targets):
        acc_id = o.get("market_account_id")
        client = clients.get(acc_id)
        if client is None:
            account = market_repository.get_market_account(acc_id)
            if not account:
                errors += 1
                continue
            client = clients[acc_id] = _client_for_account(account)
        try:
            kind, _detail = client.probe_order_state(o["market_order_id"])
        except Exception:  # noqa: BLE001
            errors += 1
            kind = "error"
        if kind == "removed":
            order_repository.update_work_status(
                o["id"], models.WORK_STATUS_CLOSED, changed_by="auto-reconcile-final"
            )
            closed += 1
        elif kind == "status":
            kept += 1  # 쿠팡이 유지 → 그대로 둠
        # error → 건드리지 않음
        if progress:
            try:
                progress(i + 1, total)
            except Exception:  # noqa: BLE001
                pass

    return {
        "status": "success",
        "closed_count": closed,
        "kept_count": kept,
        "error_message": (f"{errors}건 조회불가(그대로 둠)" if errors else None),
    }


def advance_confirmed_orders(min_days_since_order: int = 30, dry_run: bool = False,
                             progress=None) -> dict:
    """
    배송완료(work_status=배송완료) 주문 중, 주문일이 min_days_since_order일보다 오래된
    건을 '구매확정' 단계로 전진시킵니다.

    쿠팡은 배송완료 후 일정 기간이 지나면 구매확정으로 자동 처리됩니다. 다만 쿠팡
    원본에 '배송완료 날짜'가 저장돼 있지 않아(주문일·결제일만 있음), '주문일'을 기준으로
    판단합니다. 쿠팡은 보통 주문→배송완료가 1~2주라, 주문 후 30일이면 배송완료 후
    대략 2주 이상 지난 셈입니다. (기준일은 필요하면 조절 가능)

    - '전진'만 합니다(뒤로 되돌리거나 임의로 종료하지 않음).
    - 쿠팡 API 호출 없이 로컬 DB만으로 즉시 처리됩니다.
    - dry_run=True면 실제로 바꾸지 않고 '넘어갈 건수'만 세어 돌려줍니다(미리보기).

    반환: {status, scanned, would_advance, advanced_count, cutoff, dry_run, error_message}
    """
    order_rank = {ws: i for i, ws in enumerate(models.WORK_STATUS_LIST)}
    confirmed_rank = order_rank.get(models.WORK_STATUS_PURCHASE_CONFIRMED, -1)
    cutoff = (date.today() - timedelta(days=min_days_since_order)).isoformat()

    delivered = [o for o in order_repository.list_orders_by_work_status(models.WORK_STATUS_DELIVERED)
                 if _is_coupang_order(o)]  # 토스는 자체 '구매확정' 상태를 주므로 30일 규칙을 적용하지 않음
    scanned = len(delivered)

    to_advance = [
        o["id"] for o in delivered
        if (od := (o.get("ordered_at") or "")[:10]) and od <= cutoff
        and confirmed_rank > order_rank.get(o["work_status"], -1)
    ]

    if not dry_run:
        for i, order_id in enumerate(to_advance):
            order_repository.update_work_status(
                order_id, models.WORK_STATUS_PURCHASE_CONFIRMED, changed_by="auto-confirm"
            )
            if progress:
                try:
                    progress(i + 1, len(to_advance))
                except Exception:  # noqa: BLE001
                    pass

    return {
        "status": "success",
        "scanned": scanned,
        "would_advance": len(to_advance),
        "advanced_count": 0 if dry_run else len(to_advance),
        "cutoff": cutoff,
        "dry_run": dry_run,
        "error_message": None,
    }


def sync_all_order_stages(period_from=None, period_to=None) -> dict:
    """
    주문 4단계(신규주문/발송대기/배송중/배송완료)를 한 번에 다시 수집합니다.

    각 화면의 '수집하기'가 자기 단계만 가져오면, 이미 다음 단계로 넘어간 주문을
    못 잡아서 예전 단계에 그대로 남습니다(예: 배송중으로 넘어갔는데 발송대기에
    계속 보임). 이 함수는 네 단계를 모두 다시 가져와서, 넘어간 주문이 제자리
    단계로 이동하도록 맞춰줍니다. 그래서 어느 화면에서 수집해도 전체가 최신화됩니다.

    단계별 실시간 건수는 sync_orders_for_stage가 각자 저장하므로, 각 화면의
    "쿠팡 기준 현재 N건" 안내도 함께 갱신됩니다.

    돌려주는 값: 전체 합계 + 단계별 결과(stages).
    """
    per_stage = {}
    total_fetched = total_new = total_updated = total_errors = 0
    error_messages = []

    for stage in COLLECTABLE_ORDER_STAGES:
        result = sync_orders_for_stage(stage, period_from, period_to)
        per_stage[stage] = result
        total_fetched += result["fetched_count"]
        total_new += result["new_count"]
        total_updated += result["updated_count"]
        total_errors += result["error_count"]
        if result["error_message"]:
            error_messages.append(f"[{stage}] {result['error_message']}")

    if not error_messages:
        status = "success"
    elif total_fetched > 0 or total_new + total_updated > 0:
        status = "partial"
    else:
        status = "fail"

    return {
        "status": status,
        "fetched_count": total_fetched,
        "new_count": total_new,
        "updated_count": total_updated,
        "error_count": total_errors,
        "error_message": " / ".join(error_messages) if error_messages else None,
        "stages": per_stage,
    }


# 각 작업단계 ↔ 쿠팡 상태 (순서대로). 계정별 한 번에 수집할 때 씁니다.
_STAGE_MARKET_MAP = [
    (models.WORK_STATUS_NEW, ["ACCEPT"]),
    (models.WORK_STATUS_READY_TO_SHIP, ["INSTRUCT"]),
    (models.WORK_STATUS_SHIPPING, ["DEPARTURE", "DELIVERING"]),
    (models.WORK_STATUS_DELIVERED, ["FINAL_DELIVERY", "NONE_TRACKING"]),
]


def coupang_accounts() -> list:
    """등록된 쿠팡 계정 목록."""
    return market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)


def sync_settlement_amounts(period_from, period_to) -> dict:
    """
    쿠팡 매출내역(정산) 조회로 각 계정의 '주문별 실제 정산금액'을 가져와 DB에 반영합니다.
    매출인식일(구매확정 또는 배송완료 3일 후) 기준이라, 배송완료·구매확정된 주문에만 값이 옵니다.
    반환: {"status", "fetched": 조회된 주문 수, "updated": DB 반영 행 수, "error_message"}
    """
    # 쿠팡 매출내역(정산) 조회는 '한 번에 1개월 미만'만 허용 → 30일 이하로 쪼개서 조회합니다.
    def _chunks(start, end, max_days=30):
        out = []
        cur = start
        while cur <= end:
            ce = min(cur + timedelta(days=max_days - 1), end)
            out.append((cur, ce))
            cur = ce + timedelta(days=1)
        return out

    mapping = {}
    errors = []
    for account in coupang_accounts():
        client = _client_for_account(account)
        for _cf, _ct in _chunks(period_from, period_to):
            try:
                data = client.fetch_revenue_history(_cf, _ct)
            except Exception as error:  # noqa: BLE001
                errors.append(f"[{account.get('market_name')}] {error}")
                continue
            for market_order_id, info in data.items():
                mapping[market_order_id] = info.get("settlement_amount")

    updated = order_repository.bulk_update_settlement_amount(mapping)
    return {
        "status": "fail" if (errors and not mapping) else "success",
        "fetched": len(mapping),
        "updated": updated,
        "error_message": " / ".join(errors[:4]) if errors else None,
    }


def sync_and_reconcile_account(account: dict, period_from=None, period_to=None) -> dict:
    """
    한 계정의 주문 4단계를 '한 번에' 수집하고, 그 계정에서 사라진(취소·반품 등)
    신규/발송대기 주문을 '주문종료'로 정리합니다.

    속도 개선의 핵심: 예전엔 단계별로 4번 가져오고 '사라진 주문 정리'가 또 전체를
    가져와서 중복이 컸는데, 여기서는 계정별로 한 번에 다 가져오면서 정리까지 합니다.

    돌려주는 값: {"per_stage": {단계: 건수}, "new", "updated", "closed", "errors"}
    """
    client = _client_for_account(account)
    per_stage = {}
    seen_boxes = set()
    new_count = updated_count = closed_count = 0
    errors = []
    all_ok = True

    for work_status, market_statuses in _STAGE_MARKET_MAP:
        try:
            raw_orders = _fetch_statuses_with_retry(client, market_statuses, period_from, period_to)
        except CoupangApiError as error:
            errors.append(f"[{account['market_name']}] {work_status}: {error}")
            all_ok = False
            continue
        per_stage[work_status] = len(raw_orders)
        for raw in raw_orders:
            seen_boxes.add(str(raw["shipment_box_id"]))
            try:
                if _save_one_order(raw, work_status, account["id"]) == "new":
                    new_count += 1
                else:
                    updated_count += 1
            except Exception as error:
                errors.append(f"[{account['market_name']}] {error}")

    # 사라진 주문 정리: 모든 단계 조회가 성공한 계정만(오조회로 멀쩡한 주문을 지우는 것 방지)
    if all_ok:
        date_from = (period_from or datetime.now().date()).isoformat()
        date_to = (period_to or datetime.now().date()).isoformat()
        for order in order_repository.list_active_orders_for_reconcile(
            account["id"], [models.WORK_STATUS_NEW, models.WORK_STATUS_READY_TO_SHIP], date_from, date_to
        ):
            if str(order["shipment_box_id"]) not in seen_boxes:
                order_repository.update_work_status(order["id"], models.WORK_STATUS_CLOSED, changed_by="auto-reconcile")
                closed_count += 1

    return {"per_stage": per_stage, "new": new_count, "updated": updated_count,
            "closed": closed_count, "errors": errors}


def record_stage_live_counts(per_stage_counts: dict) -> None:
    """단계별 '쿠팡 실시간 건수'를 저장합니다(각 화면 상단 배너용)."""
    now = datetime.now().isoformat(timespec="seconds")
    for stage, count in per_stage_counts.items():
        settings_repository.set_setting(_last_sync_key(stage), now)
        settings_repository.set_setting(_last_fetched_count_key(stage), str(count))


def get_last_sync_at(work_status: str = models.WORK_STATUS_NEW) -> str:
    """지정한 단계를 마지막으로 수집한 시각을 돌려줍니다. 한 번도 수집한 적이 없으면 None."""
    return settings_repository.get_setting(_last_sync_key(work_status))


def get_last_fetched_count(work_status: str) -> int | None:
    """
    지정한 단계에 대해, 마지막으로 "수집하기"를 눌렀을 때 쿠팡이 실제로
    돌려준 건수를 돌려줍니다 (우리 DB 누적 건수가 아니라, 그 시점 쿠팡의
    실시간 건수입니다). 한 번도 수집한 적이 없으면 None.
    """
    if work_status not in WORK_STATUS_TO_MARKET_STATUSES:
        return None
    value = settings_repository.get_setting(_last_fetched_count_key(work_status))
    return int(value) if value is not None else None


def _recover_already_advanced_orders(client, pending_orders: list) -> tuple:
    """
    acknowledge(결제완료→상품준비중)가 거부된 주문들을 구제합니다.

    ⚠️ 쿠팡은 새 주문을 자동으로 '상품준비중(INSTRUCT)'으로 넘기는 경우가 많은데,
    그러면 우리가 주문확인(acknowledge)을 눌러도 "배송상태를 변경할 수 없습니다"로
    거부됩니다. 이 주문은 이미 목적 상태(상품준비중=발송대기 이상)라 사실상 성공입니다.
    그래서 쿠팡 실제 상태를 확인해, 이미 상품준비중 이상이면 알맞은 단계로 옮기고
    성공으로 셉니다. 여전히 결제완료(또는 조회 안 됨)면 진짜 실패로 남깁니다.

    돌려주는 값: (구제한 건수, 여전히 실패한 주문 목록)
    """
    if not pending_orders:
        return 0, [], 0

    # 조회 기간: 대기 주문들의 결제일 중 가장 이른 날 ~ 오늘 (없으면 최근 14일)
    paid_dates = []
    for o in pending_orders:
        try:
            paid_dates.append(date.fromisoformat((o.get("paid_at") or o.get("ordered_at") or "")[:10]))
        except (TypeError, ValueError):
            pass
    period_from = (min(paid_dates) - timedelta(days=1)) if paid_dates else (date.today() - timedelta(days=14))
    period_to = date.today()

    try:
        live = _fetch_statuses_with_retry(
            client, ["INSTRUCT", "DEPARTURE", "DELIVERING", "FINAL_DELIVERY"], period_from, period_to
        )
        live_by_id = {o["market_order_id"]: o for o in live}
    except CoupangApiError:
        live_by_id = {}

    recovered = 0
    closed = 0
    still_failed = []
    for order in pending_orders:
        found = live_by_id.get(order["market_order_id"])
        if found:
            # 이미 상품준비중 이상 → 실제 상태에 맞는 단계로 갱신(성공 처리).
            target = models.map_market_status_to_work_status(
                found.get("market_status"), models.WORK_STATUS_READY_TO_SHIP
            )
            _save_one_order(found, target, order.get("market_account_id"))
            recovered += 1
        else:
            # 라이브(상품준비중 이상) 목록에 없음 → 쿠팡에 건별로 물어봐서,
            # '취소·반품으로 빠진(removed)' 주문이면 주문종료로 정리합니다.
            # (취소된 주문이 신규주문에 남아 주문확인 때마다 "배송상태를 변경할 수 없습니다"로
            #  계속 실패하던 문제. 실측 2026-10 최병문 건)
            try:
                kind, _detail = client.probe_order_state(order["market_order_id"])
            except Exception:  # noqa: BLE001
                kind = "error"
            if kind == "removed":
                order_repository.update_work_status(
                    order["id"], models.WORK_STATUS_CLOSED, changed_by="auto-close-cancelled"
                )
                closed += 1
            else:
                still_failed.append(order)
    return recovered, still_failed, closed


def move_orders_to_ready_to_ship(orders: list) -> dict:
    """
    선택한 주문들을 발송대기로 넘깁니다. 먼저 쿠팡에 "상품준비중" 처리(acknowledge)를
    요청하고, 성공한 주문을 발송대기로 이동합니다.

    ⚠️ 쿠팡이 새 주문을 이미 자동으로 '상품준비중'으로 넘겨버린 경우 acknowledge가
    "배송상태를 변경할 수 없습니다"로 거부되는데, 이런 주문은 사실 이미 발송대기
    상태이므로 실제 상태를 확인해 조용히 발송대기(이상)로 이동시킵니다. 그래도
    안 되는(진짜 문제) 주문만 실패로 돌려줍니다.

    Mock 모드에서는 실제 쿠팡 요청 없이 전부 성공한 것으로 처리합니다.

    돌려주는 값: {"moved_count": int, "failed": [{"market_order_id": str, "message": str}, ...]}
    """
    orders_by_account_id = {}
    _non_coupang_failed = []
    for order in orders:
        if not _is_coupang_order(order):  # 쿠팡 API로 보내면 안 되는 주문(토스·테무)은 건드리지 않음
            _non_coupang_failed.append({"market_order_id": order.get("market_order_id"),
                                        "message": _non_coupang_message(order, "발송대기 이동")})
            continue
        orders_by_account_id.setdefault(order.get("market_account_id"), []).append(order)

    moved_count = 0
    closed_count = 0  # 쿠팡에서 취소되어 주문종료로 정리한 건
    failed = list(_non_coupang_failed)  # 토스·테무 주문은 여기서 처리하지 않고 안내와 함께 실패로 돌려줌

    for account_orders in orders_by_account_id.values():
        client = _client_for_order(account_orders[0])
        shipment_box_ids = [order["shipment_box_id"] for order in account_orders]

        pending = []          # acknowledge 실패/누락 → 실제 상태 확인 대상
        pending_message = {}  # order id -> 원래 실패 사유(진짜 실패일 때 보여줄 메시지)

        try:
            results = client.acknowledge_orders(shipment_box_ids)
        except CoupangApiError as error:
            # API 호출 자체가 실패 → 전부 실제 상태 확인으로 넘김
            results = None
            for order in account_orders:
                pending.append(order)
                pending_message[order["id"]] = str(error)

        if results is not None:
            result_by_shipment_box = {r["shipment_box_id"]: r for r in results}
            for order in account_orders:
                result = result_by_shipment_box.get(order["shipment_box_id"])
                if result and result["succeeded"]:
                    order_repository.update_work_status(order["id"], models.WORK_STATUS_READY_TO_SHIP, changed_by="manual")
                    moved_count += 1
                else:
                    pending.append(order)
                    pending_message[order["id"]] = (
                        result["message"] if result else "쿠팡 응답에서 이 주문의 처리 결과를 찾을 수 없습니다."
                    )

        # acknowledge 거부/실패 주문 중 '이미 상품준비중 이상'인 것은 구제(성공 처리),
        # '취소·반품으로 빠진' 것은 주문종료로 정리(실패 아님).
        recovered, still_failed, closed = _recover_already_advanced_orders(client, pending)
        moved_count += recovered
        closed_count += closed
        for order in still_failed:
            failed.append({
                "market_order_id": order["market_order_id"],
                "message": pending_message.get(order["id"], "쿠팡 처리에 실패했습니다."),
            })

    return {"moved_count": moved_count, "closed_count": closed_count, "failed": failed}


def register_invoice_and_move_to_shipping(
    order: dict, delivery_company_code: str, invoice_number: str, estimated_shipping_date: str
) -> dict:
    """
    주문 하나에 대해 실제로 쿠팡에 송장(택배사+운송장번호)을 등록하고, 성공하면
    우리 프로그램에서도 배송중으로 이동시킵니다.

    돌려주는 값: {"succeeded": bool, "message": str}
    """
    if not _is_coupang_order(order):
        return {"succeeded": False, "message": _non_coupang_message(order, "송장 등록")}
    client = _client_for_order(order)

    try:
        result = client.register_invoice(order, delivery_company_code, invoice_number, estimated_shipping_date)
    except CoupangApiError as error:
        return {"succeeded": False, "message": str(error)}

    if result["succeeded"]:
        order_repository.update_shipping_invoice(order["id"], delivery_company_code, invoice_number)

    return result


def _is_already_registered_invoice_error(message: str) -> bool:
    """'이미 저장된 송장번호가 있어 등록이 불가능' 류 오류인지 판별.
    (이미 그 송장이 쿠팡에 등록돼 있다는 뜻이라, 사실상 실패가 아니라 '이미 반영됨'입니다.)"""
    text = (message or "")
    return ("이미 저장된 송장" in text) or ("송장번호 등록이 불가능" in text) \
        or ("already" in text.lower() and "invoice" in text.lower())


def update_invoice_for_shipping(order: dict, delivery_company_code: str, invoice_number: str) -> dict:
    """이미 배송중인 주문의 송장(택배사+운송장번호)을 쿠팡에서 수정하고, 성공하면 우리 DB도 갱신합니다.
    돌려주는 값: {"succeeded": bool, "message": str, "already": bool}
    ★'이미 저장된 송장번호' 오류는 이미 등록된 상태라 실패가 아닌 '건너뜀(already)'으로 돌려줍니다."""
    if not _is_coupang_order(order):
        return {"succeeded": False, "already": False, "message": _non_coupang_message(order, "송장 수정")}
    client = _client_for_order(order)
    try:
        result = client.update_invoice(order, delivery_company_code, invoice_number)
    except CoupangApiError as error:
        msg = str(error)
        if _is_already_registered_invoice_error(msg):
            # 이미 그 송장이 등록돼 있음 → 로컬도 그 값으로 맞춰두고 '건너뜀'으로 처리.
            order_repository.update_shipping_invoice(order["id"], delivery_company_code, invoice_number)
            return {"succeeded": False, "already": True,
                    "message": "이미 송장이 등록되어 있어 변경을 건너뜀"}
        return {"succeeded": False, "message": msg}

    if result["succeeded"]:
        order_repository.update_shipping_invoice(order["id"], delivery_company_code, invoice_number)

    return result

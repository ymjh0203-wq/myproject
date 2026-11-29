# ==========================================================
# 취소/반품/교환/문의 수집 업무 로직 (services/claims_sync_service.py)
# ----------------------------------------------------------
# sync_service.py(주문)와 같은 패턴이지만, 다른 데이터 종류(취소/반품/교환/
# 상품문의/콜센터문의)를 다룹니다. 등록된 모든 쿠팡 계정을 순서대로 돌면서
# 가져오고, 이미 있는 건 갱신, 처음 보는 건 새로 저장합니다.
# ==========================================================

import json
from datetime import date, datetime, timedelta

from integrations.coupang_client import CoupangApiError, CoupangClient
from repositories import claims_repository, exchange_repository, inquiry_repository, market_repository, settings_repository

MARKET_NAME = "coupang"


def _client_for_account(account: dict) -> CoupangClient:
    return CoupangClient(
        vendor_id=account["api_vendor_id"],
        access_key=account["api_access_key"],
        secret_key=account["api_secret_key"],
        account_name=account["market_name"],
    )


def _accounts() -> list:
    return market_repository.list_market_accounts(platform=market_repository.PLATFORM_COUPANG)


def _build_result(fetched: int, new: int, updated: int, errors: list) -> dict:
    if not errors:
        status = "success"
    elif new + updated > 0:
        status = "partial"
    else:
        status = "fail"
    return {
        "status": status,
        "fetched_count": fetched,
        "new_count": new,
        "updated_count": updated,
        "error_count": len(errors),
        "error_message": " / ".join(errors) if errors else None,
    }


def _no_account_result() -> dict:
    message = "등록된 쿠팡 계정이 없습니다. 설정 화면에서 마켓 계정을 먼저 등록해주세요."
    return {"status": "fail", "fetched_count": 0, "new_count": 0, "updated_count": 0, "error_count": 1, "error_message": message}


def _mark_synced(key: str, fetched_count: int) -> None:
    settings_repository.set_setting(f"last_sync_at:{key}", datetime.now().isoformat(timespec="seconds"))
    settings_repository.set_setting(f"last_fetched_count:{key}", str(fetched_count))


def get_last_sync_at(key: str) -> str:
    return settings_repository.get_setting(f"last_sync_at:{key}")


def get_last_fetched_count(key: str):
    value = settings_repository.get_setting(f"last_fetched_count:{key}")
    return int(value) if value is not None else None


# ---------------- 취소/반품 (claim_type: 'CANCEL' 또는 'RETURN') ----------------

def sync_claims(claim_type: str, period_from=None, period_to=None) -> dict:
    accounts = _accounts()
    if not accounts:
        return _no_account_result()

    total_fetched = 0
    total_new = 0
    total_updated = 0
    errors = []

    total_reconciled = 0
    for account in accounts:
        client = _client_for_account(account)
        try:
            raw_claims = client.fetch_claims(claim_type, period_from, period_to)
        except CoupangApiError as error:
            errors.append(f"[{account['market_name']}] {error}")
            continue

        total_fetched += len(raw_claims)
        for raw in raw_claims:
            raw_json = json.dumps(raw, ensure_ascii=False)
            existing = claims_repository.find_by_receipt(MARKET_NAME, claim_type, raw["receipt_id"])
            if existing:
                claims_repository.update_claim(
                    existing["id"], raw["receipt_status"], raw["reason_category1"], raw["reason_category2"],
                    raw["reason_detail"], raw["complete_confirm_type"], raw["complete_confirm_date"], raw_json,
                    release_stop_status=raw.get("release_stop_status") or "",
                )
                total_updated += 1
            else:
                claims_repository.insert_claim(
                    MARKET_NAME, claim_type, raw["receipt_id"], raw["market_order_id"], raw["receipt_status"],
                    raw["reason_category1"], raw["reason_category2"], raw["reason_detail"], raw["requested_at"],
                    raw["complete_confirm_type"], raw["complete_confirm_date"], raw_json, account["id"],
                    release_stop_status=raw.get("release_stop_status") or "",
                )
                total_new += 1

        # ★정합성 보정: 이 계정 조회가 '완전히 성공'했을 때만(위에서 continue로 안 빠졌으니 성공),
        #   DB엔 진행 중인데 이번 응답엔 없는(=쿠팡 목록에서 사라진) 접수를 완료로 정리합니다.
        #   기간·계정을 벗어난 건은 건드리지 않습니다.
        if period_from is not None and period_to is not None:
            try:
                total_reconciled += claims_repository.reconcile_absent_pending(
                    claim_type, account["id"], period_from, period_to,
                    seen_receipt_ids=[r["receipt_id"] for r in raw_claims],
                    completed_statuses=("RETURNS_COMPLETED",),
                )
            except Exception:  # noqa: BLE001 (보정 실패해도 수집 자체는 성공 처리)
                pass

    # ★환불완료된 배송완료·구매확정 주문을 바로 '주문종료'로 정리 → 매출에서 자동으로 빠집니다.
    #   (예전엔 홈 '전체 새로고침'을 눌러야만 정리돼, 환불된 건이 며칠씩 매출에 잡혀 있었음.
    #    DB만 보는 가벼운 작업이라 취소/반품 수집(배경 알림 수집 포함) 때마다 같이 돌립니다.)
    refund_closed = 0
    try:
        from repositories import order_repository
        refund_closed = order_repository.close_refunded_final_orders()
    except Exception:  # noqa: BLE001 (정리 실패해도 수집 자체는 성공 처리)
        pass

    _mark_synced(f"claim:{claim_type}", total_fetched)
    result = _build_result(total_fetched, total_new, total_updated, errors)
    result["reconciled_count"] = total_reconciled
    result["refund_closed_count"] = refund_closed
    return result


def complete_release_stop(claim: dict) -> dict:
    """출고중지완료 처리 — 미발송 취소요청을 쿠팡에 '출고중지완료'로 확정합니다.
    (Wing '출고중지완료' 버튼과 같은 동작. PUT .../returnRequests/{receiptId}/stoppedShipment)
    성공하면 로컬 release_stop_status도 '처리(출고중지)'로 갱신합니다.
    돌려주는 값: {"succeeded": bool, "message": str}"""
    from repositories import order_repository

    account = market_repository.get_market_account(claim.get("market_account_id"))
    if not account:
        return {"succeeded": False, "message": "이 접수가 어느 상점 것인지 확인할 수 없습니다."}

    cancel_count = order_repository.total_quantity_for_market_order(claim.get("market_order_id")) or 1
    client = _client_for_account(account)

    # ★사전 확인: 이 접수가 쿠팡에 아직 있는지. 고객이 취소를 철회했다가 다시 접수하면 접수번호가
    #   바뀌는데, 앱엔 옛 번호가 남아 있어 그대로 처리하면 쿠팡이 500(서버 오류)을 냅니다
    #   (실측 2026-11-29: 1974336392 → 1974341612로 재접수). 사라진 번호면 처리하지 않고
    #   옛 건을 정리 + 취소/반품을 다시 수집해 '새 접수 건'이 목록에 나오게 합니다.
    try:
        kind, _detail = client.check_return_request(claim["receipt_id"])
    except Exception:  # noqa: BLE001 (확인 실패 시 기존처럼 바로 처리 시도)
        kind = "error"
    if kind == "missing":
        try:
            claims_repository.update_claim(
                claim["id"], "RETURNS_COMPLETED",
                claim.get("reason_category1"), claim.get("reason_category2"), claim.get("reason_detail"),
                "NOT_IN_COUPANG_LIST", datetime.now().isoformat(timespec="seconds"),
                claim.get("raw_response_json") or "{}",
                release_stop_status="처리(소멸)",
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            req = (claim.get("requested_at") or "")[:10]
            pf = datetime.fromisoformat(req).date() - timedelta(days=1) if req else date.today() - timedelta(days=3)
            sync_claims(claim.get("claim_type") or "RETURN", pf, date.today())
        except Exception:  # noqa: BLE001
            pass
        return {
            "succeeded": False,
            "stale": True,
            "message": (
                "이 접수번호는 쿠팡에서 사라졌습니다(고객이 취소를 다시 접수해 번호가 바뀐 경우). "
                "옛 건은 정리하고 취소/반품을 다시 수집했으니, 목록에 새로 뜬 접수 건으로 다시 처리해주세요."
            ),
        }

    try:
        result = client.stopped_shipment(claim["receipt_id"], cancel_count)
    except CoupangApiError as error:
        return {"succeeded": False, "message": str(error)}

    if result.get("succeeded"):
        # 로컬 상태를 '처리(출고중지)'로 갱신 → '진행 중' 목록에서 빠짐.
        # ★receipt_status도 'RETURNS_COMPLETED'로 확정합니다: 쿠팡은 출고중지완료 처리하면
        #   그 접수를 완료(RETURNS_COMPLETED)로 내려줍니다(이미 처리된 다른 건들도 전부 이 값).
        #   예전엔 옛 receipt_status(예: RELEASE_STOP_UNCHECKED)를 그대로 둬서, 다음 수집 전까지
        #   '출고중지요청'으로 남아 목록에서 안 빠지는(여러 번 눌러야 하는) 문제가 있었습니다.
        try:
            claims_repository.update_claim(
                claim["id"], "RETURNS_COMPLETED",
                claim.get("reason_category1"), claim.get("reason_category2"), claim.get("reason_detail"),
                claim.get("complete_confirm_type") or "", claim.get("complete_confirm_date") or "",
                claim.get("raw_response_json") or "{}",
                release_stop_status="처리(출고중지)",
            )
        except Exception:  # noqa: BLE001 (DB 갱신 실패해도 처리 자체는 성공)
            pass
    return result


def approve_cancel_claim(claim: dict) -> dict:
    """출고중지요청(취소)을 쿠팡에서 승인 처리하고, 성공하면 우리 DB의 그 접수를 완료로 표시합니다.
    돌려주는 값: {"succeeded": bool, "message": str}"""
    from repositories import order_repository

    account = market_repository.get_market_account(claim.get("market_account_id"))
    if not account:
        return {"succeeded": False, "message": "이 접수가 어느 상점 것인지 확인할 수 없습니다."}

    cancel_count = order_repository.total_quantity_for_market_order(claim.get("market_order_id")) or 1
    client = _client_for_account(account)
    try:
        result = client.approve_return_request(claim["receipt_id"], cancel_count)
    except CoupangApiError as error:
        return {"succeeded": False, "message": str(error)}

    if result.get("succeeded"):
        # 로컬 상태를 완료로 표시 → '현재 접수'에서 빠짐(다음 수집 때 실제 상태로 갱신됨).
        # ⚠️ release_stop_status(출고중지)는 여기서 건드리지 않습니다. 이 approval API는
        #   출고중지 처리(미처리→처리)를 못 하기 때문입니다(쿠팡 오픈API에 해당 기능 없음).
        #   억지로 로컬만 '처리'로 바꾸면 Wing과 어긋나 '처리된 척'하게 되므로 그대로 둡니다.
        try:
            claims_repository.update_claim(
                claim["id"], "RETURNS_COMPLETED",
                claim.get("reason_category1"), claim.get("reason_category2"), claim.get("reason_detail"),
                "VENDOR_CONFIRM", datetime.now().isoformat(timespec="seconds"),
                claim.get("raw_response_json") or "{}",
            )
        except Exception:  # noqa: BLE001 (DB 갱신 실패해도 승인 자체는 성공)
            pass
    return result


# ---------------- 교환 ----------------

def sync_exchange_requests(period_from=None, period_to=None) -> dict:
    accounts = _accounts()
    if not accounts:
        return _no_account_result()

    total_fetched = 0
    total_new = 0
    total_updated = 0
    errors = []

    for account in accounts:
        client = _client_for_account(account)
        try:
            raw_exchanges = client.fetch_exchange_requests(period_from, period_to)
        except CoupangApiError as error:
            errors.append(f"[{account['market_name']}] {error}")
            continue

        total_fetched += len(raw_exchanges)
        for raw in raw_exchanges:
            raw_json = json.dumps(raw, ensure_ascii=False)
            existing = exchange_repository.find_by_exchange_id(MARKET_NAME, raw["exchange_id"])
            if existing:
                exchange_repository.update_exchange(existing["id"], raw["status"], raw_json)
                total_updated += 1
            else:
                exchange_repository.insert_exchange(
                    MARKET_NAME, raw["exchange_id"], raw["market_order_id"], raw["status"],
                    raw["requested_at"], raw_json, account["id"],
                )
                total_new += 1

    _mark_synced("exchange", total_fetched)
    return _build_result(total_fetched, total_new, total_updated, errors)


# ---------------- 상품문의 ----------------

def _product_inquiry_changed(existing: dict, raw: dict) -> bool:
    """이미 저장된 문의와 쿠팡 최신값이 '실제로' 다른지 판단합니다(같으면 쓰기 생략).
    update_product_inquiry의 COALESCE/NULLIF 규칙과 동일하게: 빈 값(신규 없음)은 변화로 안 봄."""
    def s(v):
        return "" if v is None else str(v)
    if int(bool(raw.get("answered"))) != int(existing.get("answered") or 0):
        return True
    ac = s(raw.get("answer_content")).strip()
    if ac and ac != s(existing.get("answer_content")):
        return True
    aa = s(raw.get("answered_at")).strip()
    if aa and aa != s(existing.get("answered_at")):
        return True
    for field in ("order_ids", "seller_product_id", "vendor_item_id"):
        rv = raw.get(field)
        if rv is not None and s(rv) != s(existing.get(field)):
            return True
    return False


def sync_product_inquiries(period_from=None, period_to=None) -> dict:
    accounts = _accounts()
    if not accounts:
        return _no_account_result()

    total_fetched = 0
    total_new = 0
    total_updated = 0
    errors = []

    for account in accounts:
        client = _client_for_account(account)
        try:
            raw_inquiries = client.fetch_product_inquiries(period_from, period_to)
        except CoupangApiError as error:
            errors.append(f"[{account['market_name']}] {error}")
            continue

        total_fetched += len(raw_inquiries)
        # ★기존 문의를 한 번에 조회(문의마다 find 하던 N+1 제거 → 클라우드 렉 감소).
        existing_map = inquiry_repository.find_product_inquiries_map(
            MARKET_NAME, [r["inquiry_id"] for r in raw_inquiries]
        )
        for raw in raw_inquiries:
            raw_json = json.dumps(raw, ensure_ascii=False)
            existing = existing_map.get(str(raw["inquiry_id"]))
            if existing:
                # ★실제로 바뀐 문의만 씁니다(대부분 그대로라 쓰기 생략 → 수집 훨씬 빠름).
                if _product_inquiry_changed(existing, raw):
                    inquiry_repository.update_product_inquiry(
                        existing["id"], raw["answered"], raw_json,
                        seller_product_id=raw.get("seller_product_id"),
                        vendor_item_id=raw.get("vendor_item_id"),
                        order_ids=raw.get("order_ids"),
                        answer_content=raw.get("answer_content"),
                        answered_at=raw.get("answered_at"),
                    )
                    total_updated += 1
            else:
                inquiry_repository.insert_product_inquiry(
                    MARKET_NAME, raw["inquiry_id"], raw["market_item_id"], raw["content"],
                    raw["inquiry_at"], raw["answered"], raw_json, account["id"],
                    seller_product_id=raw.get("seller_product_id"),
                    vendor_item_id=raw.get("vendor_item_id"),
                    order_ids=raw.get("order_ids"),
                    answer_content=raw.get("answer_content"),
                    answered_at=raw.get("answered_at"),
                )
                total_new += 1

        # ★정확성 보정: 쿠팡 상품문의 API는 '답변완료'되면 목록에서 빼버립니다(미답변만 남김).
        #   그래서 우리 DB의 '미답변' 문의가 조회기간 안인데 이번 쿠팡 결과엔 없다면, 그건
        #   답변완료돼 목록에서 빠진 것 → '답변완료'로 정리해 '미답변'에 잘못 남지 않게 합니다.
        #   (기간을 명확히 아는 경우에만. 반품 reconcile과 같은 원리)
        if period_from and period_to:
            fetched_ids = {str(r["inquiry_id"]) for r in raw_inquiries}
            try:
                _stale = inquiry_repository.list_unanswered_product_inquiries(
                    account["id"], period_from.isoformat(), period_to.isoformat())
                for _inq in _stale:
                    if str(_inq["inquiry_id"]) not in fetched_ids:
                        inquiry_repository.mark_product_inquiry_resolved(_inq["id"])
                        total_updated += 1
            except Exception:  # noqa: BLE001
                pass

    _mark_synced("product_inquiry", total_fetched)
    return _build_result(total_fetched, total_new, total_updated, errors)


def answer_product_inquiry(inquiry_row_id: int, content: str) -> dict:
    """
    상품문의에 답변을 등록합니다.

    실제로 쿠팡 상품 페이지에 공개 답변이 올라갑니다. 되돌릴 수 없고, 같은
    문의에 두 번 답변하면 쿠팡이 거부합니다. 그래서 이미 답변완료인 문의는
    보내기 전에 여기서 먼저 막습니다.

    성공하면 {"succeeded": True, "message": ...},
    실패하면 {"succeeded": False, "message": 이유} 를 돌려줍니다.
    """
    inquiry = inquiry_repository.get_product_inquiry(inquiry_row_id)
    if not inquiry:
        return {"succeeded": False, "message": "문의를 찾을 수 없습니다."}
    if inquiry["answered"]:
        return {"succeeded": False, "message": "이미 답변이 등록된 문의입니다. 쿠팡은 같은 문의에 두 번 답변할 수 없습니다."}
    if not (content or "").strip():
        return {"succeeded": False, "message": "답변 내용을 입력해주세요."}

    account = market_repository.get_market_account(inquiry["market_account_id"])
    if not account:
        return {"succeeded": False, "message": "이 문의가 어느 상점 것인지 확인할 수 없습니다."}

    # 쿠팡은 답변자 값(replyBy)으로 WING 아이디 "또는" 업체코드(vendorId)를 받아줍니다.
    # 그래서 두 값을 순서대로 시도합니다: 먼저 판매자님이 넣은 WING 아이디, 그게
    # "값이 올바르지 않다"고 거부되면 업체코드로 한 번 더 시도합니다. 업체코드는
    # 주문수집에 이미 쓰고 있어 확실히 맞는 값이라, 정확한 WING 아이디를 못 찾아도
    # 답변이 나갈 수 있습니다.
    wing_id = (account.get("wing_id") or "").strip()
    vendor_id = (account.get("api_vendor_id") or "").strip()

    candidates = []  # (표시이름, 실제 보낼 값)
    if wing_id:
        candidates.append(("WING 아이디", wing_id))
    if vendor_id and vendor_id != wing_id:
        candidates.append(("업체코드", vendor_id))

    if not candidates:
        return {
            "succeeded": False,
            "message": (
                f"'{account['market_name']}' 상점의 WING 아이디가 등록되어 있지 않습니다. "
                "쿠팡이 답변자 아이디를 필수로 요구합니다. "
                "설정 > 마켓 연동 관리에서 입력해주세요."
            ),
        }

    client = _client_for_account(account)
    last_error = None
    for index, (label, value) in enumerate(candidates):
        try:
            result = client.answer_product_inquiry(inquiry["inquiry_id"], content, value)
        except CoupangApiError as error:
            last_error = str(error)
            # "replyBy 값이 올바르지 않다"는 오류일 때만 다음 후보(업체코드)로 넘어갑니다.
            # 이 오류는 답변이 등록되지 않은 상태라, 다른 값으로 다시 보내도 안전합니다.
            if _is_reply_by_error(last_error) and index < len(candidates) - 1:
                continue
            if _is_reply_by_error(last_error):
                return {"succeeded": False, "message": _reply_by_help(account, wing_id)}
            return {"succeeded": False, "message": last_error}

        inquiry_repository.mark_product_inquiry_answered(inquiry_row_id, content)
        note = "" if label == "WING 아이디" else " (WING 아이디가 맞지 않아 업체코드로 등록했습니다)"
        return {"succeeded": True, "message": (result.get("message") or "답변이 등록되었습니다.") + note}

    if _is_reply_by_error(last_error or ""):
        return {"succeeded": False, "message": _reply_by_help(account, wing_id)}
    return {"succeeded": False, "message": last_error or "답변 등록에 실패했습니다."}


def _reply_by_help(account: dict, wing_id: str) -> str:
    """replyBy(WING 아이디) 오류일 때, 어느 상점의 WING 아이디를 고쳐야 하는지 안내 메시지."""
    name = account.get("market_name") or "이 상점"
    if not (wing_id or "").strip():
        return (f"'{name}' 상점의 **WING 아이디가 등록되어 있지 않습니다.** 쿠팡이 답변자(WING ID)를 "
                "필수로 요구합니다(업체코드로는 안 됩니다). 설정 → 쇼핑몰 계정에서 '{name}'의 "
                "WING 아이디(wing.coupang.com 로그인 아이디)를 입력한 뒤 다시 보내주세요.").replace("{name}", name)
    return (f"'{name}' 상점의 **WING 아이디가 맞지 않습니다** (현재: {wing_id}). "
            "설정 → 쇼핑몰 계정에서 wing.coupang.com 로그인 아이디를 정확히 다시 입력해주세요.")


def _is_reply_by_error(message: str) -> bool:
    """쿠팡이 '답변자(replyBy) 값이 올바르지 않다'고 거부한 오류인지 판별합니다."""
    text = (message or "").lower()
    return "replyby" in text or ("wing" in text and "incorrect" in text)


# ---------------- 콜센터문의 ----------------

def sync_call_center_inquiries(period_from=None, period_to=None) -> dict:
    accounts = _accounts()
    if not accounts:
        return _no_account_result()

    total_fetched = 0
    total_new = 0
    total_updated = 0
    errors = []

    for account in accounts:
        client = _client_for_account(account)
        try:
            raw_inquiries = client.fetch_call_center_inquiries(period_from, period_to)
        except CoupangApiError as error:
            errors.append(f"[{account['market_name']}] {error}")
            continue

        total_fetched += len(raw_inquiries)
        for raw in raw_inquiries:
            raw_json = json.dumps(raw, ensure_ascii=False)
            existing = inquiry_repository.find_call_center_inquiry(MARKET_NAME, raw["inquiry_id"])
            if existing:
                inquiry_repository.update_call_center_inquiry(
                    existing["id"], raw["inquiry_status"], raw["partner_counseling_status"], raw_json,
                )
                total_updated += 1
            else:
                inquiry_repository.insert_call_center_inquiry(
                    MARKET_NAME, raw["inquiry_id"], raw["market_order_id"], raw["inquiry_status"],
                    raw["partner_counseling_status"], raw["content"], raw["buyer_phone"],
                    raw["inquiry_at"], raw_json, account["id"],
                )
                total_new += 1

    _mark_synced("call_center_inquiry", total_fetched)
    return _build_result(total_fetched, total_new, total_updated, errors)

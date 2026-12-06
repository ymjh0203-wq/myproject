# ==========================================================
# 토스쇼핑(셀러) API 연동 (integrations/toss_client.py)
# ----------------------------------------------------------
# 근거: 토스쇼핑 개발자 문서(shopping-docs.toss.im) + 상품등록 프로젝트(market-workbench)에서
#       이미 검증된 토큰 발급 방식.
#   - 토큰: POST https://oauth2.cert.toss.im/token  (client_credentials, scope=toss-shopping-fep:write)
#           실측(2026-12): 발급 토큰 유효기간은 약 1시간(expires_in=3599)입니다(문서 예시의 1년과 다름).
#           토스가 과도한 재발급을 제한할 수 있어, 만료 직전까지 메모리에 보관해 재사용합니다.
#   - 주문: GET  https://shopping-fep.toss.im/api/v3/shopping-fep/orders/v2?startDate&endDate
#   - ★토스는 키를 발급할 때 등록한 '공인 IP'에서만 호출됩니다(여러 PC면 PC마다 IP 등록 필요).
#   - 응답은 성공/실패와 관계없이 HTTP 200일 수 있어, 본문 resultType(SUCCESS/FAIL)을 봅니다.
#
# 지금(1단계)은 '연결 테스트'만 있습니다. 주문 수집·발송처리는 실주문으로 흐름을 확인한 뒤 붙입니다.
# ==========================================================

import time
from datetime import date, timedelta

import requests

TOKEN_URL = "https://oauth2.cert.toss.im/token"
API_URL = "https://shopping-fep.toss.im/api/v3/shopping-fep"
TIMEOUT = (8, 18)
SCOPE = "toss-shopping-fep:write"


class TossError(Exception):
    """토스 API 호출이 실패했을 때 쓰는 오류(메시지는 화면에 그대로 보여줘도 됩니다)."""


# (access_key, secret_key) → (토큰, 만료 시각). 같은 키는 토큰을 재발급하지 않습니다.
_token_cache: dict = {}


def request_token(access_key: str, secret_key: str, force: bool = False) -> dict:
    """토큰을 발급(또는 보관분 재사용)합니다. 돌려주는 값: {"access_token", "expires_in"}"""
    access_key, secret_key = (access_key or "").strip(), (secret_key or "").strip()
    if not access_key or not secret_key:
        raise TossError("Access Key와 Secret Key를 모두 입력하세요.")
    cached = _token_cache.get((access_key, secret_key))
    if cached and not force and cached[1] - time.time() > 120:  # 만료 2분 전까지 재사용
        return {"access_token": cached[0], "expires_in": int(cached[1] - time.time())}
    try:
        response = requests.post(
            TOKEN_URL,
            data={"grant_type": "client_credentials", "client_id": access_key,
                  "client_secret": secret_key, "scope": SCOPE},
            headers={"Accept": "application/json"}, timeout=TIMEOUT, allow_redirects=False,
        )
    except requests.RequestException:
        raise TossError("토스 인증 서버에 연결하지 못했습니다. 인터넷 연결을 확인하세요.") from None
    if not 200 <= response.status_code < 300:
        hint = " Access Key·Secret Key와 토스에 등록한 공인 IP를 확인하세요." if response.status_code in (400, 401, 403) else ""
        raise TossError(f"토스 인증 실패 (HTTP {response.status_code}).{hint}")
    try:
        data = response.json()
    except ValueError:
        raise TossError("토스 인증 응답을 읽을 수 없습니다.") from None
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token.strip() or "\n" in token or "\r" in token:
        raise TossError("토스 응답에 인증 토큰이 없습니다. 키와 등록 IP를 확인하세요.")
    expires_in = int(data.get("expires_in") or 0)
    _token_cache[(access_key, secret_key)] = (token, time.time() + expires_in)
    return {"access_token": token, "expires_in": expires_in}


def _get(token: str, path: str, params: dict = None) -> dict:
    """토스 GET 호출. 본문 resultType이 SUCCESS가 아니면 TossError."""
    try:
        response = requests.get(
            API_URL + path, params=params, timeout=TIMEOUT, allow_redirects=False,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
    except requests.RequestException:
        raise TossError("토스쇼핑 서버에 연결하지 못했습니다.") from None
    if response.status_code == 401:
        raise TossError("토스 토큰이 만료됐거나 올바르지 않습니다(HTTP 401). 다시 시도하세요.")
    try:
        data = response.json()
    except ValueError:
        raise TossError(f"토스쇼핑 응답을 읽을 수 없습니다 (HTTP {response.status_code}).") from None
    if not isinstance(data, dict):
        raise TossError("토스쇼핑 응답 형식이 예상과 다릅니다.")
    if data.get("resultType") != "SUCCESS":
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        code = error.get("errorCode") or error.get("code") or ""
        reason = error.get("reason") or error.get("message") or ""
        raise TossError(f"토스쇼핑 요청 실패 {code} {reason}".strip() + " — 연동 권한과 등록 IP를 확인하세요.")
    return data


def check_connection(access_key: str, secret_key: str) -> dict:
    """키가 맞는지 확인합니다(읽기 전용: 토큰 발급 + 오늘자 주문 1건 조회, 아무것도 바꾸지 않음).
    돌려주는 값: {"expires_in": 토큰 남은 초, "orders_ok": True}"""
    info = request_token(access_key, secret_key)
    today = date.today().isoformat()
    _get(info["access_token"], "/orders/v2", {"startDate": today, "endDate": today, "limit": 1})
    return {"expires_in": info["expires_in"], "orders_ok": True}


# ------------------------------------------------------
# 주문 조회·변환 (읽기 전용)
# ------------------------------------------------------
# 근거: 토스쇼핑 개발자 문서 주문 API + 실주문 1건으로 확인한 응답 필드.
#   GET /orders/v2?startDate&endDate(yyyy-MM-dd, 최대 31일)&limit(최대 50)&nextCursor
#   응답: success.results[](주문상품 단위) + success.nextCursor(없으면 마지막)
#   주문상품(orderProductId) 하나가 앱의 '배송박스' 한 건에 해당합니다.


def _get_authed(access_key: str, secret_key: str, path: str, params: dict) -> dict:
    """토큰이 만료돼 401이면 새로 발급받아 한 번만 다시 시도합니다."""
    for attempt in range(2):
        token = request_token(access_key, secret_key, force=(attempt == 1))["access_token"]
        try:
            return _get(token, path, params)
        except TossError as error:
            if "HTTP 401" in str(error) and attempt == 0:
                continue
            raise
    raise TossError("토스 토큰을 갱신하지 못했습니다.")


def fetch_orders(access_key: str, secret_key: str, start: date, end: date) -> list:
    """기간(start~end, 날짜 포함) 안의 주문상품을 전부 가져옵니다. 31일씩 나눠 조회하고 커서를 끝까지 따라갑니다."""
    results, chunk_start = [], start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=30), end)
        cursor = None
        for _ in range(400):  # 안전 상한(50건 × 400페이지)
            params = {"startDate": chunk_start.isoformat(), "endDate": chunk_end.isoformat(), "limit": 50}
            if cursor:
                params["nextCursor"] = cursor
            success = (_get_authed(access_key, secret_key, "/orders/v2", params).get("success")) or {}
            results.extend(success.get("results") or [])
            cursor = success.get("nextCursor")
            if not cursor:
                break
        chunk_start = chunk_end + timedelta(days=1)
    return results


def to_internal_order(raw: dict) -> dict:
    """토스 주문상품 1건을 앱 내부 주문 형식(쿠팡 변환 결과와 같은 모양)으로 바꿉니다.
    market_order_id=orderId, shipment_box_id=orderProductId(상품 단위 고유값)."""
    def s(value):
        return "" if value is None else str(value)

    items = [{
        "market_item_id": s(raw.get("productItemId") or raw.get("productId")),
        "product_name": raw.get("productName") or "",
        "option_name": raw.get("optionName") or "",
        "quantity": int(raw.get("quantity") or 0),
        "canceled_quantity": 0,
        "sales_amount": int(raw.get("price") or 0),  # price = 판매가 × 수량
        "seller_product_code": s(raw.get("productManagementCode")),
        "seller_option_code": s(raw.get("productItemManagementCode")),
        "delivery_charge_type_name": "",
        "estimated_shipping_date": s(raw.get("shippingDeadlineAt")),
    }]
    return {
        "market_order_id": s(raw.get("orderId")),
        "shipment_box_id": s(raw.get("orderProductId")),
        "ordered_at": s(raw.get("orderedAt")),
        "market_status": s(raw.get("orderProductStatus")),
        "items": items,
        "shipping_fee": int(raw.get("deliveryFee") or 0),
        "settlement_amount": None,
        "receiver_name": raw.get("receiverName") or "",
        # 토스는 안심번호(receiverPhone)와 실번호(receiverRealPhone)를 따로 줍니다 → 통관·연락은 실번호.
        "receiver_phone_raw": raw.get("receiverPhone") or raw.get("receiverRealPhone") or "",
        "customs_phone": raw.get("receiverRealPhone") or None,
        "pccc": "",  # ★토스 주문 응답에는 개인통관고유부호가 없습니다(별도로 받아야 함).
        "zip_code": s(raw.get("zipCode")),
        "address_basic": raw.get("address") or "",
        "address_detail": raw.get("detailAddress") or "",
        "orderer_name": raw.get("ordererName") or "",
        "orderer_phone": raw.get("ordererRealPhone") or raw.get("ordererPhone") or "",
        "paid_at": s(raw.get("orderedAt")),
        "remote_area": (raw.get("deliveryLocationType") or "") in ("JEJU", "MOUNTAIN"),
        "market_delivery_company_name": s(raw.get("deliveryCompanyCode")),
        "market_invoice_number": s(raw.get("shippingTrackingNumber")),
    }

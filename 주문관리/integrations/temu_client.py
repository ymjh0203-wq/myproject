# ==========================================================
# 테무(Temu) 판매자 Open API 연동 (integrations/temu_client.py)
# ----------------------------------------------------------
# 근거: 상품등록 프로젝트(market-workbench/src/temu_connection.py)에서 이미 검증된 호출 방식.
#   - 엔드포인트: POST https://openapi-b-global.temu.com/openapi/router  (JSON 본문)
#   - 서명: MD5(app_secret + 정렬된 (키+값) 문자열 + app_secret) 대문자
#   - 필요한 값 3종: App Key / App Secret / Access Token
#
# 지금(1단계)은 '연결 테스트'만 있습니다. 테무 공식 문서에서 주문 조회·발송 메서드 이름을 아직
# 확인하지 못해, 이 토큰에 열려 있는 API 목록(apiScopeList)에서 주문 관련 항목을 찾아 보여줍니다.
# 그 목록으로 주문 수집 메서드를 확정한 뒤 2단계를 만듭니다.
# ==========================================================

import hashlib
import json
import time

import requests

ROUTER = "https://openapi-b-global.temu.com/openapi/router"
TOKEN_INFO = "bg.open.accesstoken.info.get"
TIMEOUT = (8, 18)


class TemuError(Exception):
    """테무 API 호출이 실패했을 때 쓰는 오류(메시지는 화면에 그대로 보여줘도 됩니다)."""


def _sig_value(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def signed_params(method: str, app_key: str, app_secret: str, access_token: str,
                  extra: dict = None, timestamp: int = None) -> dict:
    """테무 공통 요청 파라미터를 만들고 서명을 붙입니다."""
    params = {
        "type": method,
        "app_key": app_key,
        "access_token": access_token,
        "timestamp": int(time.time()) if timestamp is None else timestamp,
        "data_type": "JSON",
    }
    params.update(extra or {})
    ordered = "".join(key + _sig_value(params[key]) for key in sorted(params))
    params["sign"] = hashlib.md5((app_secret + ordered + app_secret).encode("utf-8")).hexdigest().upper()
    return params


def call(method: str, app_key: str, app_secret: str, access_token: str, extra: dict = None) -> dict:
    """테무 API를 호출해 result를 돌려줍니다. 실패하면 TemuError."""
    params = signed_params(method, app_key, app_secret, access_token, extra)
    try:
        response = requests.post(ROUTER, json=params, timeout=TIMEOUT, allow_redirects=False)
    except requests.RequestException:
        raise TemuError("테무 API에 연결하지 못했습니다. 인터넷 연결을 확인하세요.") from None
    try:
        data = response.json()
    except ValueError:
        raise TemuError(f"테무 API 응답을 읽을 수 없습니다 (HTTP {response.status_code}).") from None
    if not isinstance(data, dict) or response.status_code != 200 or data.get("success") is not True:
        code = data.get("errorCode") if isinstance(data, dict) else None
        msg = data.get("errorMsg") if isinstance(data, dict) else None
        suffix = f" (오류 코드 {code})" if code is not None else ""
        detail = f" {msg}" if isinstance(msg, str) and msg else ""
        raise TemuError("테무가 요청을 승인하지 않았습니다" + suffix + detail + ". App Key·Secret·Access Token과 판매자 연동 상태를 확인하세요.")
    return data.get("result") if isinstance(data.get("result"), dict) else {}


def check_connection(app_key: str, app_secret: str, access_token: str) -> dict:
    """키가 맞는지 확인합니다(읽기 전용: 이 토큰의 권한 목록만 조회).
    돌려주는 값: {"scope_count", "order_scopes": [주문 관련 API 이름...], "all_scopes": [...]}"""
    app_key, app_secret, access_token = (app_key or "").strip(), (app_secret or "").strip(), (access_token or "").strip()
    if not (app_key and app_secret and access_token):
        raise TemuError("App Key, App Secret, Access Token을 모두 입력하세요.")
    result = call(TOKEN_INFO, app_key, app_secret, access_token)
    scopes = result.get("apiScopeList")
    if not isinstance(scopes, list):
        raise TemuError("테무 응답에서 이 계정의 권한 목록을 확인하지 못했습니다.")
    names = sorted(s for s in scopes if isinstance(s, str))
    order = [s for s in names if "order" in s.lower() or "parent" in s.lower() or "ship" in s.lower()]
    return {"scope_count": len(names), "order_scopes": order, "all_scopes": names}


def count_orders(app_key: str, app_secret: str, access_token: str) -> int:
    """테무 주문 총 건수를 조회합니다(읽기 전용, bg.order.list.v2.get — v1 bg.order.list.get은 폐기됨 오류 3000037).
    ★2026-12 현재 테무에 주문이 0건이라 주문 필드 구조를 확인하지 못해, 주문 '변환·저장'은 아직 없습니다.
      주문이 생기면 이 건수로 감지해 화면에 알려주고, 구조를 확인한 뒤 변환을 붙입니다."""
    result = call("bg.order.list.v2.get", (app_key or "").strip(), (app_secret or "").strip(),
                  (access_token or "").strip(), {"pageNumber": 1, "pageSize": 1})
    try:
        return int(result.get("totalItemNum") or 0)
    except (TypeError, ValueError):
        return 0

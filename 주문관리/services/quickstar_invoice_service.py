# ==========================================================
# 퀵스타 배대지 운송장(송장번호) 자동 조회·매칭 (services/quickstar_invoice_service.py)
# ----------------------------------------------------------
# 발송대기 주문의 퀵스타 GR신청번호(quickstar_order_no)로 배대지 조회 API
# (quickstar_client.fetch_application)를 호출해서, 배대지에서 발급된 국내 택배
# 운송장번호(+택배사)를 가져와 주문에 매칭합니다.
#
#   - 송장번호 = data.invoice (배대지 접수 시점에 바로 발급되는 CJ 가송장번호)
#                ★실측 확인: 국내출고(outday) 전이라도 접수(inday) 즉시 채워져 있음.
#                아주 드물게 아직 안 나온 경우만 비어 있음 → 그 주문은 '가송장 아직 없음'으로 건너뜀
#   - 택배사   = data.invoiceNo(퀵스타 내부 택배사코드) → 쿠팡 택배사코드로 매핑
#                실측 데이터상 퀵스타 국내배송은 전부 '28' = CJ대한통운(CJGLS)
#   - 대형화물(별도 송장)은 data.largeInvoice 에 들어옴 → 송장은 채우되 택배사는
#     기본(CJ)로 두고 사용자가 표에서 확인/수정하게 함
#
# ★ 이 조회는 Playwright 자동화 브라우저가 아니라 HTTP API(인증키)로 동작하므로
#   퀵스타 로그인/데몬 없이 언제든 실행됩니다.
# ★ 여기서는 '조회 + 표에 채우기'까지만 합니다. 실제 쿠팡 송장 등록(발송처리)은
#   판매자가 표를 확인한 뒤 '발송처리' 버튼으로 실행합니다(되돌리기 어려운 작업이라).
# ==========================================================

import re

from integrations import quickstar_client
from repositories import order_repository


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))

# 퀵스타 invoiceNo(내부 택배사 코드) → 쿠팡 택배사코드(delivery_company_code)
# 실측(등록완료 주문 40건 교차확인): 27·28 모두 CJ대한통운(CJGLS). 쿠팡 등록명 "CJ 대한통운".
QS_COURIER_TO_COUPANG = {
    "27": "CJGLS",  # CJ대한통운
    "28": "CJGLS",  # CJ대한통운 (퀵스타 국내배송 기본)
}
# 매핑에 없는 값이 오면 이 기본값을 씁니다(실측상 퀵스타 국내배송은 전부 CJ대한통운).
# 혹시 다른 택배사가 나오면 판매자가 표의 '택배사' 드롭다운에서 바꾼 뒤 발송처리하면 됩니다.
DEFAULT_COUPANG_COURIER = "CJGLS"


def _extract_tracking(data: dict):
    """배대지 조회 응답의 data에서 (쿠팡택배사코드, 송장번호)을 뽑습니다.
    아직 송장이 발급되지 않았으면 (None, None)."""
    invoice = str(data.get("invoice") or "").strip()
    inv_no = str(data.get("invoiceNo") or "").strip()
    if invoice:
        code = QS_COURIER_TO_COUPANG.get(inv_no, DEFAULT_COUPANG_COURIER)
        return code, invoice
    # 대형화물은 별도 송장(largeInvoice)에 들어올 수 있음
    large = str(data.get("largeInvoice") or "").strip()
    if large:
        return DEFAULT_COUPANG_COURIER, large
    return None, None


# 경동택배(대형화물) 쿠팡 택배사코드. models.COURIER_CODES 기준 "KDEXP" = 경동택배.
KDEXP_COURIER = "KDEXP"


def _pick_kdexp_invoice(data: dict):
    """
    배대지 응답에서 '경동택배(대형화물)' 송장을 뽑습니다.
    실측(GR2608197295661): 경동택배 송장은 data.largeInvoice 에 콤마로 여러 건 들어옵니다.
      예) largeInvoice = "6826090003210,6826090005810"  (boxCnt 중 대형박스들)
    있으면 (KDEXP, 첫 송장번호)를, 없으면 (None, None)을 돌려줍니다.
      ※ 사용자 규칙: 배송중 송장 '변경'은 무조건 경동택배 → CJ가 있어도 경동을 우선합니다.
      ※ 여러 건이면 대표로 '첫 번째' 번호를 씁니다(한 주문=한 송장. 필요 시 표에서 수정 가능).
    """
    large = str(data.get("largeInvoice") or "").strip()
    if large:
        first = large.split(",")[0].strip()
        if first:
            return KDEXP_COURIER, first
    return None, None


def _progress(progress, i, orders):
    if progress:
        try:
            progress(i + 1, len(orders))
        except Exception:
            pass


def fetch_tracking_for_orders(orders: list, progress=None) -> dict:
    """orders(각 dict에 order_id, market_order_id, gr 포함)를 돌며 배대지 운송장을 조회합니다.

    반환:
      matched: {market_order_id(str): (택배사코드, 송장번호)}  # 표에 채울 대상
      scanned/with_gr/no_gr/filled/not_ready/errors/error_samples: 통계
    """
    import time

    matched = {}
    scanned = with_gr = filled = no_gr = not_ready = errors = 0
    error_samples = []

    def _apply_success(o, code, inv):
        """조회 성공 처리: 송장이 있으면 표에 채우고 DB에도 저장. inv 없으면 '아직 없음'."""
        nonlocal filled, not_ready
        if inv:
            matched[str(o.get("market_order_id"))] = (code, inv)
            filled += 1
            try:
                order_repository.set_quickstar_invoice(o["order_id"], inv)
            except Exception:
                pass
        else:
            not_ready += 1

    def _result():
        return {
            "ok": True, "matched": matched, "scanned": scanned, "with_gr": with_gr,
            "no_gr": no_gr, "filled": filled, "not_ready": not_ready,
            "errors": errors, "error_samples": error_samples,
        }

    # ---- 빠른 길: 퀵스타 '웹 신청내역'을 한 번에 읽어 GR→운송장으로 채웁니다 ----
    #   ★배대지 조회 API는 '분당 10회' 제한이라 GR마다 하나씩이면 느립니다. GR 채움과 똑같이
    #     웹 신청내역(최근 3일)을 한 번에 읽어 GR→운송장(가송장)으로 매칭하면 훨씬 빠릅니다.
    #     (가송장은 CJ대한통운 → 택배사 CJGLS. 웹 로그인이 안 돼 있거나 실패하면 아래 API 방식으로.)
    if any(str(o.get("gr") or "").strip() for o in orders):
        web_map = None
        try:
            from integrations import quickstar_automation
            quickstar_automation.ensure_ready()  # 데몬이 꺼져 있으면 자동으로 켜서 빠른 웹 조회 유지
            listing = quickstar_automation.fetch_all_applications(days_back=3)
            if listing.get("ok"):
                web_map = {}
                for a in (listing.get("rows") or []):
                    g = str(a.get("gr") or "").strip()
                    inv = str(a.get("invoice") or "").strip()
                    if g and inv and g not in web_map:
                        web_map[g] = inv
        except Exception:  # noqa: BLE001
            web_map = None
        if web_map is not None:
            for i, o in enumerate(orders):
                scanned += 1
                gr = str(o.get("gr") or "").strip()
                if not gr:
                    no_gr += 1
                else:
                    with_gr += 1
                    _apply_success(o, DEFAULT_COUPANG_COURIER, web_map.get(gr))
                _progress(progress, i, orders)
            return _result()

    # ---- (폴백) 웹이 안 되면 기존 API 방식(분당 10회, GR마다 조회) ----
    errored = []  # 이번에 오류난 주문(잠시 뒤 1회 재시도)
    for i, o in enumerate(orders):
        scanned += 1
        gr = str(o.get("gr") or "").strip()
        if not gr:
            no_gr += 1
            _progress(progress, i, orders)
            continue

        with_gr += 1
        try:
            resp = quickstar_client.fetch_application(gr)
            data = (resp or {}).get("data") or {}
            code, inv = _extract_tracking(data)
        except Exception as e:  # noqa: BLE001
            errored.append((o, e))
            _progress(progress, i, orders)
            continue
        _apply_success(o, code, inv)
        _progress(progress, i, orders)

    # ---- 2차(재발방지): 오류난 것만 잠깐 뒤 1회 재조회 ----
    #   ★원인: GR을 막 접수한 직후엔 퀵스타가 그 GR 조회에 일시적으로 실패(code!=1·레이트리밋)를
    #     주기도 합니다. 접수 몇 초 뒤면 정상 조회되므로, 오류난 건만 짧게 쉬었다 한 번 더 봅니다.
    if errored:
        if progress:
            try:
                progress(len(orders), len(orders))  # 진행바 유지
            except Exception:
                pass
        time.sleep(2.5)
        for o, first_err in errored:
            gr = str(o.get("gr") or "").strip()
            try:
                data = (quickstar_client.fetch_application(gr) or {}).get("data") or {}
                code, inv = _extract_tracking(data)
            except Exception as e:  # noqa: BLE001
                errors += 1
                if len(error_samples) < 6:
                    error_samples.append(f"{o.get('market_order_id') or gr}: {e}")
                continue
            _apply_success(o, code, inv)

    return {
        "ok": True,
        "matched": matched,
        "scanned": scanned,
        "with_gr": with_gr,
        "no_gr": no_gr,
        "filled": filled,
        "not_ready": not_ready,
        "errors": errors,
        "error_samples": error_samples,
    }


def _window_days_for(orders: list, margin: int = 6, floor: int = 10, cap: int = 200) -> int:
    """배송중 주문들 중 '가장 오래된 주문일(ordered_at)'을 덮는 조회기간(일수)을 구합니다.
    퀵스타 신청일(GR 접수)은 주문일보다 뒤이므로, 주문일까지 거슬러 가면 모든 GR이 목록에 포함됩니다.
    여유(margin)를 더하고, 최소 floor·최대 cap으로 묶습니다. 날짜가 없으면 floor를 돌려줍니다."""
    from datetime import date
    oldest = None
    for o in orders:
        s = str(o.get("ordered_at") or "")[:10]
        if len(s) == 10 and s[4] == "-" and (oldest is None or s < oldest):
            oldest = s
    if not oldest:
        return max(floor, 45)
    try:
        y, m, d = (int(x) for x in oldest.split("-"))
        days = (date.today() - date(y, m, d)).days + margin
        return max(floor, min(days, cap))
    except Exception:  # noqa: BLE001
        return max(floor, 45)


def scan_invoice_changes(orders: list, progress=None) -> dict:
    """배송중 주문들의 GR로 배대지의 '현재 경동(대형화물) 송장'을 조회해, 쿠팡에 등록된 송장과
    다른 것을 찾습니다. (배대지가 경동 송장으로 바꿨는데 쿠팡엔 옛 송장이 남아있는 주문 = 변경 대상)

    ★속도: 배대지 조회 API는 '분당 10회' 제한이라 GR마다 하나씩이면 수백 건에 수십 분이 걸립니다.
      그래서 퀵스타 '웹 신청내역'을 **한 번에** 읽어 GR→경동송장으로 매칭합니다(GR채움·송장입력과 동일
      방식). 웹 목록 한 행에 "CJ대한통운 … 복사 경동택배 6826… 복사"로 경동 송장이 함께 찍혀 있어,
      여기서 경동(대형화물) 송장을 바로 뽑습니다. 웹에서 못 찾은 GR(기간 밖 등)만 기존 API로 보충합니다.

    반환: {ok, changes:[{order_id, market_order_id, receiver, courier_code, old, new}],
           scanned, with_gr, no_gr, no_invoice, errors, skipped_direct, error_samples}"""
    changes = []
    scanned = with_gr = no_gr = no_invoice = errors = skipped_direct = 0
    error_samples = []

    def _consider(o, new_inv):
        """경동 새송장(new_inv)이 쿠팡 현재 송장과 다르면 '변경 대상'으로 담습니다. 없으면 건너뜀."""
        nonlocal no_invoice
        if not new_inv:
            no_invoice += 1
            return
        cur_inv = str(o.get("invoice_number") or o.get("market_invoice_number") or "").strip()
        if _digits(new_inv) != _digits(cur_inv):
            changes.append({
                "order_id": o["id"],
                "market_order_id": o["market_order_id"],
                "receiver": ((o.get("shipping") or {}).get("receiver_name")) or o.get("receiver_name") or "",
                "courier_code": KDEXP_COURIER,  # 변경은 무조건 경동택배
                "old": cur_inv,
                "new": new_inv,
            })

    # ---- 조회 대상 선별(업체직송·무GR 제외) ----
    todo = []  # (orig_index, order, gr)
    for i, o in enumerate(orders):
        scanned += 1
        # ★업체직송(DIRECT)은 실제 택배 운송장이 없습니다(송장칸에 발송일 등). 변경 대상에서 제외.
        if str(o.get("delivery_company_code") or "").upper() == "DIRECT":
            skipped_direct += 1
            _progress(progress, i, orders)
            continue
        gr = str(o.get("quickstar_order_no") or "").strip()
        if not gr:
            no_gr += 1
            _progress(progress, i, orders)
            continue
        with_gr += 1
        todo.append((i, o, gr))

    # ---- 빠른 길: 퀵스타 '웹 신청내역'을 한 번에 읽어 GR→경동송장으로 매칭 ----
    web_large = None  # {gr: 경동송장(없으면 '')}
    if todo:
        try:
            from integrations import quickstar_automation
            days = _window_days_for(orders)  # 배송중 최고령 주문까지 덮는 기간
            # ★자동화 데몬이 꺼져 있으면 저장된 로그인으로 자동으로 켭니다(안 그러면 조용히 느린 API로 떨어짐).
            quickstar_automation.ensure_ready()
            listing = quickstar_automation.fetch_all_applications(days_back=days)
            if listing.get("ok"):
                web_large = {}
                for a in (listing.get("rows") or []):
                    g = str(a.get("gr") or "").strip()
                    if g and g not in web_large:
                        web_large[g] = str(a.get("large") or "").strip()
        except Exception:  # noqa: BLE001
            web_large = None

    # ---- 웹에서 커버된 GR은 웹값으로 판정, 못 찾은 GR만 API 폴백 모음 ----
    api_fallback = []
    for (i, o, gr) in todo:
        if web_large is not None and gr in web_large:
            _consider(o, web_large[gr])
            _progress(progress, i, orders)
        else:
            api_fallback.append((i, o, gr))

    # ---- (폴백) 웹에 없던 GR만 기존 API(분당 10회)로 보충. 보통 0~소수 ----
    for (i, o, gr) in api_fallback:
        try:
            data = (quickstar_client.fetch_application(gr) or {}).get("data") or {}
            # 변경 대상은 '경동택배(대형화물, largeInvoice) 송장'만. CJ 가송장 변경분은 잡지 않습니다.
            _code, new_inv = _pick_kdexp_invoice(data)
        except Exception as e:  # noqa: BLE001
            errors += 1
            if len(error_samples) < 6:
                error_samples.append(f"{o.get('market_order_id') or gr}: {e}")
            _progress(progress, i, orders)
            continue
        _consider(o, new_inv)
        _progress(progress, i, orders)

    return {
        "ok": True,
        "changes": changes,
        "scanned": scanned,
        "with_gr": with_gr,
        "no_gr": no_gr,
        "no_invoice": no_invoice,
        "errors": errors,
        "skipped_direct": skipped_direct,
        "error_samples": error_samples,
        # 어느 경로로 조회했는지(화면에 표시): 웹 한 번 읽기 성공 여부 / API로 보충한 건수
        "web_ok": web_large is not None,
        "api_fallback": len(api_fallback),
    }

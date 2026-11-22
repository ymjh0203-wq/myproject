# ==========================================================
# 환불/취소 알림 (ui/refund_alerts.py)
# ----------------------------------------------------------
# 쿠팡은 5만원 이하 취소/반품을 '자동환불'로 바로 승인해버려, 판매자가 모르고
# 지나치기 쉽습니다. 특히 이미 **배송지시(발송대기)~배송중~배송완료~구매확정**까지
# 진행한 주문에 환불이 들어오면 이미 상품을 사서 보낸 뒤라 손실로 이어집니다.
#
# 이 화면은 그런 '진행 단계 주문 + 취소/반품 접수' 건을 **접수일 최신순**으로 모아 보여주고,
# 이미 발송/구매한 건(배송중 이후)은 ⚠️로 강조합니다. 확인한 건은 '확인 처리'로 목록에서 뺍니다.
# (데이터는 이미 수집된 claims 표를 쓰므로, 홈/전체 새로고침으로 취소·반품을 수집하면 최신화됩니다)
# ==========================================================

from datetime import date, timedelta

import pandas as pd
import streamlit as st

import models
from repositories import claims_repository

# 경보 대상 단계: 발송대기(배송지시 직전)부터 구매확정까지. 신규주문·주문종료는 제외.
ALERT_STAGES = [
    models.WORK_STATUS_READY_TO_SHIP,
    models.WORK_STATUS_SHIPPING,
    models.WORK_STATUS_DELIVERED,
    models.WORK_STATUS_PURCHASE_CONFIRMED,
]
# 이미 '발송'된(= 상품이 이미 나간 → 돈 나간 손실 위험) 단계.
SHIPPED_STAGES = {
    models.WORK_STATUS_SHIPPING,
    models.WORK_STATUS_DELIVERED,
    models.WORK_STATUS_PURCHASE_CONFIRMED,
}

_TYPE_KO = {"RETURN": "반품", "CANCEL": "취소"}
_STATUS_KO = {
    "RETURNS_UNCHECKED": "접수(미처리)",
    "RELEASE_STOP_UNCHECKED": "출고중지요청",
    "RETURNS_COMPLETED": "완료(환불됨)",
    "RETURNS_CONFIRMED": "반품확인",
    "VENDOR_WAREHOUSE_CONFIRM": "입고확인",
}


def _status_ko(code: str) -> str:
    return _STATUS_KO.get((code or "").strip(), code or "")


def _reason(row: dict) -> str:
    bits = [row.get("reason_category1"), row.get("reason_category2"), row.get("reason_detail")]
    seen, out = set(), []
    for b in bits:
        b = (b or "").strip()
        if b and b not in seen:
            seen.add(b)
            out.append(b)
    return " / ".join(out)


def _won(n):
    try:
        return f"{int(n):,}원"
    except (TypeError, ValueError):
        return "-"


def render() -> None:
    st.header("환불/취소 알림")
    st.caption(
        "**발송대기~구매확정** 단계의 주문에 **취소/반품 접수**가 들어온 건을 접수일 최신순으로 모아 보여줍니다. "
        "쿠팡은 5만원 이하를 자동환불로 바로 승인해 놓치기 쉬운데, 특히 "
        "**이미 발송/구매한 건(배송중 이후, ⚠️)**은 손실로 이어지니 먼저 확인하세요. "
        "확인한 건은 '확인 처리'로 목록에서 빠집니다."
    )

    top = st.columns([2, 2, 3])
    with top[0]:
        days = st.selectbox(
            "조회 기간(접수일)", [7, 14, 30, 60, 90, 0], index=2,
            format_func=lambda d: "전체" if d == 0 else f"최근 {d}일", key="ra_days",
        )
    with top[1]:
        show_checked = st.checkbox("확인한 것도 보기", value=False, key="ra_show_checked")
    since = None if days == 0 else (date.today() - timedelta(days=days)).isoformat()

    msg = st.session_state.pop("ra_msg", None)
    if msg:
        st.success(msg)

    rows = claims_repository.list_refund_alerts(ALERT_STAGES, since_date=since, include_checked=show_checked)

    if not rows:
        st.success("표시할 환불/취소 알림이 없습니다. 👍  (기간을 늘리거나 '확인한 것도 보기'를 켜보세요)")
        return

    shipped_n = sum(
        1 for r in rows
        if r["work_status"] in SHIPPED_STAGES and not r.get("refund_alert_checked_at")
    )
    if shipped_n:
        st.warning(f"⚠️ **이미 발송/구매한 주문에 환불·반품이 들어온 건 {shipped_n}건** 포함되어 있습니다 (총 {len(rows)}건).")
    else:
        st.info(f"총 {len(rows)}건 (아직 발송 전 단계).")

    view = pd.DataFrame([{
        "확인": bool(r.get("refund_alert_checked_at")),
        "발송후": "⚠️" if r["work_status"] in SHIPPED_STAGES else "",
        "접수일": (r.get("requested_at") or "")[:16].replace("T", " "),
        "종류": _TYPE_KO.get(r["claim_type"], r["claim_type"]),
        "상태": _status_ko(r.get("receipt_status")),
        "현재단계": r.get("work_status") or "",
        "상점": r.get("market_account_name") or r.get("market_name") or "",
        "주문번호": str(r.get("market_order_id") or ""),
        "상품": (r.get("product_name") or "")[:40],
        "금액": _won(r.get("sales_amount")),
        "사유": _reason(r),
        "_claim_id": int(r["claim_id"]),
    } for r in rows])

    edited = st.data_editor(
        view,
        hide_index=True,
        width="stretch",
        key="ra_editor",
        column_config={
            "_claim_id": None,
            "확인": st.column_config.CheckboxColumn("확인", help="체크 후 아래 '확인 처리'를 누르면 목록에서 빠집니다.", width="small"),
            "발송후": st.column_config.TextColumn("발송후", width="small"),
            "주문번호": st.column_config.TextColumn("주문번호", width="medium"),
        },
        disabled=["발송후", "접수일", "종류", "상태", "현재단계", "상점", "주문번호", "상품", "금액", "사유"],
    )

    act = st.columns([2, 2, 5])
    with act[0]:
        if st.button("✅ 체크한 항목 확인 처리", type="primary", width="stretch"):
            to_check, to_uncheck = [], []
            for i in range(len(view)):
                cid = int(view.iloc[i]["_claim_id"])
                before = bool(view.iloc[i]["확인"])
                after = bool(edited.iloc[i]["확인"])
                if after and not before:
                    to_check.append(cid)
                elif before and not after:
                    to_uncheck.append(cid)
            n1 = claims_repository.mark_refund_alerts_checked(to_check, True) if to_check else 0
            n2 = claims_repository.mark_refund_alerts_checked(to_uncheck, False) if to_uncheck else 0
            if n1 or n2:
                st.session_state["ra_msg"] = f"확인 처리 {n1}건" + (f" · 확인 해제 {n2}건" if n2 else "")
                st.rerun()
            else:
                st.toast("바뀐 체크가 없습니다. 먼저 '확인' 칸을 체크해주세요.")
    with act[1]:
        if not show_checked and st.button("전체 확인 처리", width="stretch",
                                          help="지금 보이는 알림을 모두 확인 처리해 목록에서 뺍니다."):
            ids = [int(r["claim_id"]) for r in rows]
            n = claims_repository.mark_refund_alerts_checked(ids, True)
            st.session_state["ra_msg"] = f"{n}건 모두 확인 처리했습니다."
            st.rerun()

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
from integrations import quickstar_automation, quickstar_client
from repositories import claims_repository
from ui import common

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


_STATE_CACHE_KEY = "ra_agency_states"   # {GR: {"label","can_stop","advice"}} — 이 세션에서 조회한 배대지 단계


def _who(row: dict) -> str:
    """환불을 누가 확정했는지(쿠팡 자동환불인지 내가 승인했는지)."""
    if (row.get("receipt_status") or "") != "RETURNS_COMPLETED":
        return "진행 중"
    kind = (row.get("complete_confirm_type") or "").strip()
    return {"CS_CONFIRM": "쿠팡 자동", "VENDOR_CONFIRM": "내가 승인"}.get(kind, kind or "완료")


_HOLD_PLAN_KEY = "ra_hold_plan"      # 출고 전인 환불 건 후보 [{gr, order, state, when, who}]
_HOLD_RESULT_KEY = "ra_hold_result"  # 방금 보류를 건 결과 [{gr, order, action, msg}]
_HELD_KEY = "ra_held"                # 이 화면에서 보류를 건 GR(해제 버튼용)


def _render_hold_block(rows: list, states: dict) -> None:
    """환불된 주문이 아직 배대지 '출고 전'이면 퀵스타의 '출고보류'를 걸어줍니다(확인 후 실행)."""
    st.markdown("**⏸ 배대지 출고보류**")
    st.caption(
        "환불 완료된 주문이 아직 **배대지에서 출고 전**(입고대기·입고완료 등)이면 퀵스타 '출고보류'를 걸어 "
        "출고를 막습니다. 보류해도 입고 뒤 포장은 진행되고 **출고만 멈추며**, 아래 '해제' 버튼이나 퀵스타에서 풀 수 있습니다. "
        "(먼저 '출고 전인 건 찾기'로 목록을 확인한 뒤 직접 확정합니다)"
    )

    result = st.session_state.pop(_HOLD_RESULT_KEY, None)
    if result:
        for item in result:
            icon = {"held": "✅", "already": "✅", "released": "↩️"}.get(item["action"], "⚠️")
            st.markdown(f"{icon} `{item['gr']}` · {item['order']} — {item['msg']}")

    if st.button("🔎 출고 전인 건 찾기", key="ra_hold_find", width="stretch",
                 help="퀵스타 신청 목록(최근 40일)을 한 번에 읽어, 환불 완료된 주문 중 출고 전인 건을 찾습니다(약 30~40초, 읽기 전용)."):
        with common.suppress_bg_rerun():
            with st.spinner("퀵스타 신청 목록을 읽는 중입니다 (약 30~40초)..."):
                listing = quickstar_automation.fetch_all_applications(days_back=40)
        if not listing.get("ok"):
            st.error(listing.get("msg") or "퀵스타 신청 목록을 읽지 못했습니다. 자동화 창 로그인을 확인해주세요.")
            return
        state_by_gr = {a["gr"]: (a.get("state") or "") for a in (listing.get("rows") or [])}
        targets = []
        # 후보는 화면 필터(내가 승인한 환불 숨김 등)와 무관하게, 최근 40일의 '아직 확인 안 한 완료 환불' 전체에서 찾습니다
        # (내가 승인한 환불도 배대지 출고 전이면 막아야 하므로 포함).
        _cand = claims_repository.list_agency_refunds(
            (date.today() - timedelta(days=40)).isoformat(), include_checked=False, include_vendor=True)
        for r in _cand:
            gr = r.get("quickstar_order_no")
            if not gr or (r.get("receipt_status") or "") != "RETURNS_COMPLETED":
                continue
            state = state_by_gr.get(gr)
            if state is None:
                states.setdefault(gr, {"label": "목록 밖(40일 이전 신청)", "can_stop": False,
                                       "advice": "오래된 신청이라 대개 이미 출고됐습니다. 필요하면 '배대지 단계 조회'로 확인하세요."})
                continue
            pre = state in quickstar_automation.PRE_SHIP_STATES
            states[gr] = {"label": state or "?", "can_stop": pre,
                          "advice": "출고 전입니다. 출고보류를 걸 수 있습니다." if pre else "이미 출고(또는 폐기)돼 보류할 수 없습니다."}
            if pre and gr not in [t["gr"] for t in targets]:
                targets.append({"gr": gr, "order": r.get("market_order_id"), "state": state,
                                "when": (r.get("requested_at") or "")[:10], "who": _who(r)})
        st.session_state[_HOLD_PLAN_KEY] = targets
        st.rerun()

    plan = st.session_state.get(_HOLD_PLAN_KEY)
    if plan is not None:
        if not plan:
            st.success("출고 전인 환불 건이 없습니다(모두 출고 완료이거나 확인 처리됨). 👍")
        else:
            st.warning(f"출고 전인 환불 건 **{len(plan)}건**입니다. 출고보류를 걸까요?")
            for t in plan:
                st.markdown(f"🟢 `{t['gr']}` · 주문 {t['order']} · **{t['state']}** · 환불 접수 {t['when']} · {t['who']}")
            if st.button(f"⏸ 위 {len(plan)}건에 출고보류 걸기", key="ra_hold_go", type="primary", width="stretch"):
                results = []
                with common.suppress_bg_rerun():
                    with st.spinner(f"퀵스타에 출고보류 {len(plan)}건 거는 중..."):
                        for t in plan:
                            res = quickstar_automation.set_output_hold(t["gr"], True)
                            results.append({"gr": t["gr"], "order": t["order"], "action": res.get("action"), "msg": res.get("msg")})
                held = set(st.session_state.get(_HELD_KEY, []))
                held |= {x["gr"] for x in results if x["action"] in ("held", "already")}
                st.session_state[_HELD_KEY] = sorted(held)
                st.session_state[_HOLD_RESULT_KEY] = results
                st.session_state[_HOLD_PLAN_KEY] = None
                st.rerun()

    held_now = st.session_state.get(_HELD_KEY) or []
    if held_now:
        st.caption("이 화면에서 출고보류를 건 GR — 잘못 걸었거나 다시 보내야 하면 해제하세요.")
        for gr in held_now:
            if st.button(f"↩ {gr} 출고보류 해제", key=f"ra_unhold_{gr}"):
                with common.suppress_bg_rerun():
                    res = quickstar_automation.set_output_hold(gr, False)
                if res.get("action") in ("released", "already"):
                    st.session_state[_HELD_KEY] = [g for g in held_now if g != gr]
                st.session_state[_HOLD_RESULT_KEY] = [{"gr": gr, "order": "", "action": res.get("action"), "msg": res.get("msg")}]
                st.rerun()


def _render_agency_section() -> None:
    """배대지(퀵스타)에 접수한 주문의 환불을, 주문이 이미 '주문종료'로 넘어갔어도 모아서 보여줍니다."""
    st.subheader("💸 배대지에 접수한 주문의 환불")
    st.caption(
        "쿠팡은 **5만원 이하는 반품접수 없이 바로 환불완료**로 처리하고, 앱은 그런 주문을 곧바로 '주문종료'로 "
        "정리합니다. 그래서 따로 모아 보여드립니다. **배대지 단계가 '출고 전'이면 퀵스타에서 되돌릴 수 있습니다** — "
        "'배대지 단계 조회'로 확인하세요. 새 건이 생기면 화면 맨 위에 알림(소리·윈도우 알림)도 뜹니다."
    )
    c = st.columns([2, 2, 2])
    with c[0]:
        days = st.selectbox("조회 기간(접수일)", [3, 7, 14, 30, 60], index=2,
                            format_func=lambda d: f"최근 {d}일", key="ra_agency_days")
    with c[1]:
        show_checked = st.checkbox("확인한 것도 보기", value=False, key="ra_agency_checked")
    with c[2]:
        include_vendor = st.checkbox("내가 승인한 환불도 보기", value=False, key="ra_agency_vendor")
    since = (date.today() - timedelta(days=days)).isoformat()

    rows = claims_repository.list_agency_refunds(since, include_checked=show_checked, include_vendor=include_vendor)
    states = st.session_state.setdefault(_STATE_CACHE_KEY, {})
    if not rows:
        st.success("확인할 배대지 환불이 없습니다. 👍")
        st.divider()
        _render_hold_block(rows, states)  # 출고보류는 이 목록과 별개로(승인한 환불 포함) 후보를 찾으므로 항상 보여줍니다
        return

    pending_n = sum(1 for r in rows if not r.get("refund_alert_checked_at"))
    if pending_n:
        st.warning(f"⚠️ 배대지에 접수된 주문의 환불 **{pending_n}건**을 확인하세요.")

    # 전체 선택: 체크하면 표의 '확인' 칸이 모두 체크된 상태로 시작합니다(그 뒤 일부만 해제 가능).
    select_all = st.checkbox("☑ 전체 선택 / 해제", value=False, key="ra_agency_select_all",
                             help="표의 '확인' 칸을 한 번에 모두 체크합니다. 일부는 직접 해제한 뒤 '체크한 항목 확인 처리'를 누르세요.")
    already_checked = [bool(r.get("refund_alert_checked_at")) for r in rows]  # DB에 이미 확인 처리된 건

    view = pd.DataFrame([{
        "확인": bool(r.get("refund_alert_checked_at")) or select_all,
        "접수일": (r.get("requested_at") or "")[:16].replace("T", " "),
        "종류": _TYPE_KO.get(r["claim_type"], r["claim_type"]),
        "처리": _who(r),
        "상점": r.get("market_account_name") or "",
        "주문번호": str(r.get("market_order_id") or ""),
        "GR신청번호": r.get("quickstar_order_no") or "",
        "배대지 단계": (states.get(r.get("quickstar_order_no")) or {}).get("label", "(조회 전)"),
        "상품": (r.get("product_name") or "")[:36],
        "금액": _won(r.get("sales_amount")),
        "사유": _reason(r),
        "_claim_id": int(r["claim_id"]),
    } for r in rows])

    edited = st.data_editor(
        view, hide_index=True, width="stretch",
        key=f"ra_agency_editor_{len(states)}_{show_checked}_{include_vendor}_{days}_{select_all}",
        column_config={
            "_claim_id": None,
            "확인": st.column_config.CheckboxColumn("확인", width="small"),
        },
        disabled=["접수일", "종류", "처리", "상점", "주문번호", "GR신청번호", "배대지 단계", "상품", "금액", "사유"],
    )

    b = st.columns([3, 2, 2, 3])
    with b[0]:
        if st.button("🔎 배대지 단계 조회 (표의 앞 10건)", key="ra_agency_query", width="stretch",
                     help="퀵스타에 GR 신청번호로 조회합니다(읽기 전용, 분당 10회 제한이라 10건까지). 출고 전이면 되돌릴 수 있습니다."):
            grs = []
            for r in rows:
                gr = r.get("quickstar_order_no")
                if gr and gr not in grs:
                    grs.append(gr)
            with st.spinner(f"퀵스타에서 {min(len(grs), 10)}건 조회 중..."):
                for gr in grs[:10]:
                    try:
                        data = (quickstar_client.fetch_application(gr) or {}).get("data") or {}
                        states[gr] = quickstar_client.describe_application_state(data)
                    except Exception as error:  # noqa: BLE001
                        states[gr] = {"label": f"조회 실패({str(error)[:30]})", "can_stop": False, "advice": str(error)}
            st.rerun()
    with b[1]:
        if st.button("✅ 체크한 항목 확인 처리", key="ra_agency_ack", type="primary", width="stretch"):
            ids = [int(view.iloc[i]["_claim_id"]) for i in range(len(view))
                   if bool(edited.iloc[i]["확인"]) and not already_checked[i]]
            if ids:
                n = claims_repository.mark_refund_alerts_checked(ids, True)
                st.session_state["ra_msg"] = f"배대지 환불 {n}건 확인 처리했습니다."
                st.rerun()
            else:
                st.toast("먼저 '확인' 칸을 체크해주세요.")
    with b[2]:
        if not show_checked and st.button("전체 확인 처리", key="ra_agency_ack_all", width="stretch"):
            n = claims_repository.mark_refund_alerts_checked([int(r["claim_id"]) for r in rows], True)
            st.session_state["ra_msg"] = f"{n}건 모두 확인 처리했습니다."
            st.rerun()

    # 조회한 건은 '되돌릴 수 있는지'와 안내를 풀어서 보여줍니다.
    shown = [(r, states.get(r.get("quickstar_order_no"))) for r in rows if states.get(r.get("quickstar_order_no"))]
    if shown:
        st.markdown("**배대지 단계 조회 결과**")
        for r, stt in shown[:12]:
            icon = "🟢" if stt.get("can_stop") else "🔴"
            st.markdown(
                f"{icon} `{r.get('quickstar_order_no')}` · {r.get('market_order_id')} · "
                f"**{stt.get('label')}** — {stt.get('advice')}"
            )
    st.divider()
    _render_hold_block(rows, states)
    st.divider()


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

    _render_agency_section()
    st.subheader("진행 중인 주문의 환불·취소 (발송대기~구매확정)")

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

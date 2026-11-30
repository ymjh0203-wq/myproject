# ==========================================================
# 순수익 정리 (ui/profit_records.py)
# ----------------------------------------------------------
# 매출정리를 마친 뒤, 사장님이 사업자(상점)별로 그 달의 '총매출·순수익'을 직접 적어두는 화면.
# 앱은 입력값을 그대로 저장하고 순수익률·월 합계·월별/사업자별 누적만 계산해 보여줍니다.
# ==========================================================

from datetime import date

import pandas as pd
import streamlit as st

from repositories import market_repository, profit_repository


def _won(n) -> str:
    try:
        return f"{int(n):,}원"
    except (TypeError, ValueError):
        return "-"


def _rate(profit, sales) -> str:
    try:
        if sales:
            return f"{profit / sales * 100:.1f}%"
    except (TypeError, ZeroDivisionError):
        pass
    return "-"


def _month_options() -> list:
    """이번 달부터 거꾸로 24개월 + 이미 기록된 더 예전 월."""
    today = date.today()
    y, m = today.year, today.month
    months = []
    for _ in range(24):
        months.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    recorded = {r["month"] for r in profit_repository.list_all()}
    return sorted(set(months) | recorded, reverse=True)


def _business_names() -> list:
    """등록된 상점 이름 + 예전에 직접 추가해 기록한 사업자 이름(중복 제거, 순서 유지)."""
    names = []
    try:
        for a in market_repository.list_market_accounts():
            n = (a.get("market_name") or "").strip()
            if n and n not in names:
                names.append(n)
    except Exception:  # noqa: BLE001
        pass
    for n in profit_repository.list_business_names():
        if n not in names:
            names.append(n)
    return names


def _to_int(v):
    try:
        if v is None or (isinstance(v, float) and v != v):
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


def render() -> None:
    st.header("순수익 정리")
    st.caption(
        "매출정리를 마친 뒤 **사업자(상점)별 총매출·순수익**을 직접 입력하고 저장하세요. "
        "순수익률과 **전체 합계**는 자동으로 계산됩니다. 빈 줄은 저장되지 않으며, "
        "표 맨 아래 빈 줄에 이름을 적으면 사업자를 직접 추가할 수 있습니다."
    )

    msg = st.session_state.pop("pr_msg", None)
    if msg:
        st.success(msg)

    month = st.selectbox("월", _month_options(), key="pr_month")

    saved = {r["business_name"]: r for r in profit_repository.list_month(month)}
    names = _business_names()
    for n in saved:  # 이 달에만 있는 이름도 포함
        if n not in names:
            names.append(n)
    base = pd.DataFrame([{
        "사업자": n,
        "총매출": _to_int((saved.get(n) or {}).get("total_sales")),
        "순수익": _to_int((saved.get(n) or {}).get("net_profit")),
        "메모": (saved.get(n) or {}).get("memo") or "",
    } for n in names], columns=["사업자", "총매출", "순수익", "메모"])

    edited = st.data_editor(
        base,
        key=f"pr_editor_{month}",
        hide_index=True,
        width="stretch",
        num_rows="dynamic",
        column_config={
            "사업자": st.column_config.TextColumn("사업자", required=True),
            "총매출": st.column_config.NumberColumn("총매출(원)", min_value=0, step=1, format="localized"),
            "순수익": st.column_config.NumberColumn("순수익(원)", step=1, format="localized",
                                                 help="손실이면 음수(-)로 입력하세요."),
            "메모": st.column_config.TextColumn("메모"),
        },
    )

    # ---- 이 달 합계(입력 중인 값 기준으로 바로 계산) ----
    rows = []
    for _, r in edited.iterrows():
        name = str(r.get("사업자") or "").strip()
        if not name:
            continue
        rows.append({
            "business_name": name,
            "total_sales": _to_int(r.get("총매출")),
            "net_profit": _to_int(r.get("순수익")),
            "memo": str(r.get("메모") or ""),
        })
    filled = [r for r in rows if r["total_sales"] is not None or r["net_profit"] is not None]
    tot_sales = sum(r["total_sales"] or 0 for r in filled)
    tot_profit = sum(r["net_profit"] or 0 for r in filled)

    st.subheader(f"{month} 합계")
    m = st.columns(3)
    m[0].metric("총매출 합계", _won(tot_sales))
    m[1].metric("순수익 합계", _won(tot_profit))
    m[2].metric("순수익률", _rate(tot_profit, tot_sales))

    if filled:
        detail = pd.DataFrame([{
            "사업자": r["business_name"],
            "총매출": _won(r["total_sales"]) if r["total_sales"] is not None else "-",
            "순수익": _won(r["net_profit"]) if r["net_profit"] is not None else "-",
            "순수익률": _rate(r["net_profit"] or 0, r["total_sales"]),
        } for r in filled])
        st.dataframe(detail, hide_index=True, width="stretch")

    if st.button("💾 저장", type="primary", key="pr_save"):
        dup = {r["business_name"] for r in rows if [x["business_name"] for x in rows].count(r["business_name"]) > 1}
        if dup:
            st.error(f"같은 사업자 이름이 두 줄 있습니다: {', '.join(sorted(dup))} — 하나로 합쳐주세요.")
        else:
            # 표에서 지운 줄도 이 달 기록에서 지워지도록, 예전에 저장돼 있던 이름은 빈 값으로 보냅니다.
            current = {r["business_name"] for r in rows}
            removed = [{"business_name": n} for n in saved if n not in current]
            n = profit_repository.save_month(month, rows + removed)
            st.session_state["pr_msg"] = f"{month} 기록 {n}건 저장했습니다."
            st.rerun()

    # ---- 월별 합계 / 사업자별 누적 ----
    all_rows = profit_repository.list_all()
    if not all_rows:
        return
    st.divider()
    df = pd.DataFrame(all_rows)
    df["total_sales"] = pd.to_numeric(df["total_sales"], errors="coerce").fillna(0)
    df["net_profit"] = pd.to_numeric(df["net_profit"], errors="coerce").fillna(0)

    st.subheader("월별 합계")
    by_month = df.groupby("month", as_index=False)[["total_sales", "net_profit"]].sum().sort_values("month", ascending=False)
    st.dataframe(pd.DataFrame([{
        "월": r["month"], "총매출": _won(r["total_sales"]), "순수익": _won(r["net_profit"]),
        "순수익률": _rate(r["net_profit"], r["total_sales"]),
    } for _, r in by_month.iterrows()]), hide_index=True, width="stretch")

    years = sorted({m[:4] for m in df["month"]}, reverse=True)
    yc = st.columns([1, 4])
    with yc[0]:
        year = st.selectbox("연도", years, key="pr_year")
    ydf = df[df["month"].str.startswith(year)]
    st.subheader(f"{year}년 사업자별 누적")
    by_biz = ydf.groupby("business_name", as_index=False)[["total_sales", "net_profit"]].sum().sort_values("net_profit", ascending=False)
    ys, yp = by_biz["total_sales"].sum(), by_biz["net_profit"].sum()
    ym = st.columns(3)
    ym[0].metric(f"{year}년 총매출", _won(ys))
    ym[1].metric(f"{year}년 순수익", _won(yp))
    ym[2].metric("순수익률", _rate(yp, ys))
    st.dataframe(pd.DataFrame([{
        "사업자": r["business_name"], "총매출": _won(r["total_sales"]), "순수익": _won(r["net_profit"]),
        "순수익률": _rate(r["net_profit"], r["total_sales"]),
    } for _, r in by_biz.iterrows()]), hide_index=True, width="stretch")

# ==========================================================
# 취소/반품 저장소 (repositories/claims_repository.py)
# ----------------------------------------------------------
# claims 표(claim_type='CANCEL' 또는 'RETURN') 관련 SQL을 모아두는 곳입니다.
# ==========================================================

from datetime import datetime

from database import get_connection


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def find_by_receipt(market_name: str, claim_type: str, receipt_id: str):
    connection = get_connection()
    try:
        return connection.execute(
            "SELECT * FROM claims WHERE market_name = ? AND claim_type = ? AND receipt_id = ?",
            (market_name, claim_type, receipt_id),
        ).fetchone()
    finally:
        connection.close()


def insert_claim(
    market_name: str,
    claim_type: str,
    receipt_id: str,
    market_order_id: str,
    receipt_status: str,
    reason_category1: str,
    reason_category2: str,
    reason_detail: str,
    requested_at: str,
    complete_confirm_type: str,
    complete_confirm_date: str,
    raw_response_json: str,
    market_account_id: int = None,
    release_stop_status: str = "",
) -> int:
    now = _now()
    connection = get_connection()
    try:
        cursor = connection.execute(
            """
            INSERT INTO claims (
                market_name, market_account_id, claim_type, receipt_id, market_order_id,
                receipt_status, release_stop_status, reason_category1, reason_category2, reason_detail,
                requested_at, complete_confirm_type, complete_confirm_date,
                raw_response_json, first_collected_at, last_updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                market_name, market_account_id, claim_type, receipt_id, market_order_id,
                receipt_status, release_stop_status, reason_category1, reason_category2, reason_detail,
                requested_at, complete_confirm_type, complete_confirm_date,
                raw_response_json, now, now,
            ),
        )
        new_id = cursor.fetchone()["id"]
        connection.commit()
        return new_id
    finally:
        connection.close()


def update_claim(
    claim_id: int,
    receipt_status: str,
    reason_category1: str,
    reason_category2: str,
    reason_detail: str,
    complete_confirm_type: str,
    complete_confirm_date: str,
    raw_response_json: str,
    release_stop_status: str = None,
) -> None:
    connection = get_connection()
    try:
        connection.execute(
            """
            UPDATE claims
            SET receipt_status = ?, reason_category1 = ?, reason_category2 = ?, reason_detail = ?,
                complete_confirm_type = ?, complete_confirm_date = ?, raw_response_json = ?,
                release_stop_status = COALESCE(?, release_stop_status),
                last_updated_at = ?
            WHERE id = ?
            """,
            (
                receipt_status, reason_category1, reason_category2, reason_detail,
                complete_confirm_type, complete_confirm_date, raw_response_json,
                release_stop_status,
                _now(), claim_id,
            ),
        )
        connection.commit()
    finally:
        connection.close()


# 쿠팡 반품/취소 목록에서 사라진(=더 이상 활성 아님) 건을 정리할 때 쓰는 상태.
# 화면의 CLAIM_COMPLETED_STATUSES(완료)와 같은 값이라, 정리되면 '현재 접수(진행 중)'에서 빠집니다.
_RESOLVED_STATUS = "RETURNS_COMPLETED"


def market_ids_with_active_returns(market_order_ids: list) -> set:
    """주어진 주문번호들 중, '진행 중(완료 아님) 반품(RETURN) 접수'가 있는 주문번호 집합을
    한 번에 돌려줍니다. (완료=RETURNS_COMPLETED 만 완료로 봄 — 앱 전체 기준과 동일)
    ★쓰임: 정산 자동전진(구매확정)이 '반품 진행 중'인 주문을 구매확정으로 덮지 않게 거르는 용도."""
    ids = [str(x) for x in dict.fromkeys(market_order_ids) if x]
    if not ids:
        return set()
    connection = get_connection()
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = connection.execute(
            f"""
            SELECT DISTINCT market_order_id
            FROM claims
            WHERE claim_type = 'RETURN'
              AND receipt_status <> ?
              AND market_order_id IN ({placeholders})
            """,
            (_RESOLVED_STATUS, *ids),
        ).fetchall()
        return {str(r["market_order_id"]) for r in rows}
    finally:
        connection.close()


def reconcile_absent_pending(
    claim_type: str, market_account_id, period_from, period_to, seen_receipt_ids, completed_statuses,
) -> int:
    """★정합성 보정: 특정 계정+종류에서 'DB엔 진행 중인데 이번 쿠팡 조회 결과엔 없는' 접수를
    완료(목록에서 사라짐)로 정리하고, 정리한 건수를 돌려줍니다.

    쿠팡 반품/취소 목록 조회는 완료건까지 함께 내려주므로, '완전히 성공한' 조회 결과에
    어떤 접수가 없다면 그건 더 이상 활성 반품/취소가 아니라는 뜻입니다(고객 철회 등).
    수집은 '쿠팡이 돌려준 건'만 갱신하기 때문에, 이렇게 사라진 건은 이 보정이 없으면
    영원히 '진행 중'으로 남아 실제(쿠팡)와 집계가 안 맞습니다.

    ★안전장치: 반드시 '조회가 완전히 성공한(오류 없는) 계정'에만 호출해야 합니다.
      (조회가 일부 실패하면 활성 건을 잘못 완료처리할 수 있으므로) 또한 접수일이 조회
      기간 안인 건만 대상으로 합니다.
    """
    seen = {str(x) for x in (seen_receipt_ids or [])}
    pf = period_from.isoformat() if hasattr(period_from, "isoformat") else str(period_from)
    pt = period_to.isoformat() if hasattr(period_to, "isoformat") else str(period_to)
    completed = tuple(completed_statuses) or (_RESOLVED_STATUS,)

    connection = get_connection()
    try:
        placeholders = ",".join("?" for _ in completed)
        rows = connection.execute(
            f"""
            SELECT id, receipt_id, requested_at, complete_confirm_type
            FROM claims
            WHERE claim_type = ? AND market_account_id = ?
              AND receipt_status NOT IN ({placeholders})
            """,
            (claim_type, market_account_id, *completed),
        ).fetchall()

        to_fix = []
        for row in rows:
            rid = str(row["receipt_id"])
            if rid in seen:
                continue  # 이번 조회에 나온 건(활성) → 건드리지 않음
            req_date = (row["requested_at"] or "")[:10]
            if not (pf <= req_date <= pt):
                continue  # 조회 기간 밖의 건은 대상 아님(안전)
            to_fix.append(row["id"])

        for claim_id in to_fix:
            connection.execute(
                """
                UPDATE claims
                SET receipt_status = ?, complete_confirm_type = ?, complete_confirm_date = ?,
                    last_updated_at = ?
                WHERE id = ?
                """,
                (_RESOLVED_STATUS, "NOT_IN_COUPANG_LIST", _now(), _now(), claim_id),
            )

        # ★출고중지 유령 건 정리: release_stop_status='미처리'인데 이번 쿠팡 조회에 없는(사라진)
        #   접수는, 쿠팡에서 이미 처리/소멸된 것이므로 '처리(소멸)'로 바꿔 '진행 중'에서 뺍니다.
        #   (이게 없으면 쿠팡엔 없는데 앱에만 미처리로 남아 '출고중지완료 처리'가 500 나던 유령 건)
        rs_rows = connection.execute(
            """
            SELECT id, receipt_id, requested_at
            FROM claims
            WHERE claim_type = ? AND market_account_id = ? AND release_stop_status = '미처리'
            """,
            (claim_type, market_account_id),
        ).fetchall()
        rs_fix = []
        for row in rs_rows:
            if str(row["receipt_id"]) in seen:
                continue  # 이번 조회에 나온 활성 건 → 건드리지 않음
            req_date = (row["requested_at"] or "")[:10]
            if not (pf <= req_date <= pt):
                continue  # 조회 기간 밖은 안전상 제외
            rs_fix.append(row["id"])
        for claim_id in rs_fix:
            connection.execute(
                "UPDATE claims SET release_stop_status = ?, last_updated_at = ? WHERE id = ?",
                ("처리(소멸)", _now(), claim_id),
            )

        connection.commit()
        return len(to_fix) + len(rs_fix)
    finally:
        connection.close()


# ---------------- 환불/취소 알림 (이미 진행한 주문에 환불이 들어온 건 모아보기) ----------------
# 쿠팡은 5만원 이하 취소/반품을 '자동환불'로 바로 승인해버려, 판매자가 모르고 지나치기 쉽습니다.
# (특히 이미 배송지시/발송/구매확정한 주문이면 돈이 나간 손실 위험) 그래서 '발송대기~구매확정'
# 단계의 주문에 취소/반품 접수가 있는 건을 한데 모아, 접수일과 함께 알림으로 보여줍니다.
# '확인함'(refund_alert_checked_at)을 체크하면 목록에서 빠집니다.

def _refund_alert_rows(stages: list, since_date, include_checked: bool) -> list:
    stages = [s for s in (stages or []) if s]
    if not stages:
        return []
    place = ",".join("?" for _ in stages)
    # 쿠팡 목록에서 사라진 접수(NOT_IN_COUPANG_LIST)는 고객 철회라 환불이 아님 → 알림에서 제외.
    where = [f"o.work_status IN ({place})",
             "COALESCE(c.complete_confirm_type, '') <> 'NOT_IN_COUPANG_LIST'"]
    params = list(stages)
    if not include_checked:
        where.append("c.refund_alert_checked_at IS NULL")
    if since_date:
        where.append("c.requested_at >= ?")
        params.append(str(since_date))
    sql = f"""
        SELECT c.id AS claim_id, c.claim_type, c.receipt_status, c.release_stop_status,
               c.reason_category1, c.reason_category2, c.reason_detail,
               c.requested_at, c.complete_confirm_date, c.refund_alert_checked_at,
               c.market_order_id,
               o.id AS order_id, o.work_status, o.market_name, o.settlement_amount, o.ordered_at,
               ma.market_name AS market_account_name,
               (SELECT oi.product_name FROM order_items oi
                 WHERE oi.order_id = o.id ORDER BY oi.id LIMIT 1) AS product_name,
               (SELECT SUM(oi.sales_amount) FROM order_items oi WHERE oi.order_id = o.id) AS sales_amount
        FROM claims c
        JOIN orders o ON o.market_order_id = c.market_order_id
        LEFT JOIN market_accounts ma ON ma.id = c.market_account_id
        WHERE {' AND '.join(where)}
        ORDER BY c.requested_at DESC
    """
    connection = get_connection()
    try:
        rows = connection.execute(sql, tuple(params)).fetchall()
    finally:
        connection.close()
    # 한 주문번호에 주문서가 둘 이상이면 클레임이 중복으로 조인됩니다 → claim_id 기준 1건만 유지.
    out, seen = [], set()
    for row in rows:
        cid = row["claim_id"]
        if cid in seen:
            continue
        seen.add(cid)
        out.append(dict(row))
    return out


def list_agency_refunds(since_date=None, include_checked: bool = False, include_vendor: bool = False) -> list:
    """★배대지(퀵스타)에 접수(GR 있음)한 쿠팡 주문에 걸린 취소·반품을 접수일 최신순으로 돌려줍니다.
    주문이 이미 '주문종료'로 넘어갔어도 포함합니다(5만원 이하 자동환불은 완료와 동시에 주문종료로 정리돼
    진행 단계 기준 목록에는 안 보이기 때문). 철회(NOT_IN_COUPANG_LIST)는 환불이 아니라 제외.
    include_vendor=False면 판매자가 직접 승인한 환불(VENDOR_CONFIRM)은 뺍니다(이미 알고 있음).
    각 줄에: claim_id, claim_type, receipt_status, complete_confirm_type, requested_at, reason_*,
            market_order_id, work_status, quickstar_order_no, quickstar_invoice, product_name, sales_amount,
            market_account_name, refund_alert_checked_at"""
    where = [
        "COALESCE(c.complete_confirm_type, '') <> 'NOT_IN_COUPANG_LIST'",
        "COALESCE(o.market_name, 'coupang') = 'coupang'",
        "COALESCE(o.quickstar_order_no, '') <> ''",
    ]
    params = []
    if not include_vendor:
        where.append("COALESCE(c.complete_confirm_type, '') <> 'VENDOR_CONFIRM'")
    if not include_checked:
        where.append("c.refund_alert_checked_at IS NULL")
    if since_date:
        where.append("c.requested_at >= ?")
        params.append(str(since_date))
    sql = f"""
        SELECT c.id AS claim_id, c.claim_type, c.receipt_status, c.complete_confirm_type, c.requested_at,
               c.reason_category1, c.reason_category2, c.reason_detail, c.refund_alert_checked_at,
               c.market_order_id,
               o.work_status, o.quickstar_order_no, o.quickstar_invoice, o.invoice_number,
               ma.market_name AS market_account_name,
               (SELECT oi.product_name FROM order_items oi WHERE oi.order_id = o.id ORDER BY oi.id LIMIT 1) AS product_name,
               (SELECT SUM(oi.sales_amount) FROM order_items oi WHERE oi.order_id = o.id) AS sales_amount
        FROM claims c
        JOIN orders o ON o.market_order_id = c.market_order_id
        LEFT JOIN market_accounts ma ON ma.id = c.market_account_id
        WHERE {' AND '.join(where)}
        ORDER BY c.requested_at DESC
    """
    connection = get_connection()
    try:
        rows = connection.execute(sql, tuple(params)).fetchall()
    finally:
        connection.close()
    out, seen = [], set()
    for row in rows:  # 한 주문번호에 박스가 여럿이면 같은 클레임이 중복 조인 → claim_id당 1건
        if row["claim_id"] in seen:
            continue
        seen.add(row["claim_id"])
        out.append(dict(row))
    return out


def list_refund_alerts(stages: list, since_date=None, include_checked: bool = False) -> list:
    """진행 단계(stages)에 있는 주문 중 취소/반품 접수가 있는 건을 접수일 최신순으로 돌려줍니다.
    include_checked=False면 '확인함' 체크된 건은 뺍니다. since_date(YYYY-MM-DD)면 그 이후 접수만."""
    return _refund_alert_rows(stages, since_date, include_checked)


def count_refund_alerts(stages: list, since_date=None) -> int:
    """아직 '확인'하지 않은 환불/취소 알림 건수(진행 단계 주문 대상)를 돌려줍니다."""
    return len(_refund_alert_rows(stages, since_date, include_checked=False))


def mark_refund_alerts_checked(claim_ids: list, checked: bool = True) -> int:
    """알림을 '확인함/해제'로 표시합니다. checked=True면 지금 시각 기록(목록에서 빠짐),
    False면 비워 다시 보이게 합니다. 처리한 건수를 돌려줍니다."""
    ids = [int(x) for x in (claim_ids or []) if x is not None]
    if not ids:
        return 0
    value = _now() if checked else None
    place = ",".join("?" for _ in ids)
    connection = get_connection()
    try:
        connection.execute(
            f"UPDATE claims SET refund_alert_checked_at = ?, last_updated_at = ? WHERE id IN ({place})",
            (value, _now(), *ids),
        )
        connection.commit()
        return len(ids)
    finally:
        connection.close()


def list_claims(claim_type: str) -> list:
    """지정한 종류(CANCEL/RETURN)의 취소·반품 목록을 상점 이름과 함께 돌려줍니다."""
    connection = get_connection()
    try:
        rows = connection.execute(
            """
            SELECT claims.*, market_accounts.market_name AS market_account_name,
                   (SELECT o.ordered_at FROM orders o
                    WHERE o.market_order_id = claims.market_order_id
                    ORDER BY o.ordered_at LIMIT 1) AS ordered_at
            FROM claims
            LEFT JOIN market_accounts ON market_accounts.id = claims.market_account_id
            WHERE claims.claim_type = ?
            ORDER BY claims.requested_at DESC
            """,
            (claim_type,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()

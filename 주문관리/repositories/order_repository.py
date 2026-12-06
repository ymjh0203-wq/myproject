# ==========================================================
# 주문 데이터 저장소 (repositories/order_repository.py)
# ----------------------------------------------------------
# 주문(orders, order_items, shipping_information 등) 관련 SQL을 모아두는
# 곳입니다. 화면(ui/*.py)이나 업무로직(services/*.py)에서는 SQL을 직접
# 쓰지 않고, 이 파일의 함수를 호출합니다.
# ==========================================================

from datetime import date, datetime, timedelta

import models
from database import get_connection


def _now() -> str:
    """현재 시각을 텍스트로 돌려줍니다. (DB에는 텍스트로 시간을 저장합니다)"""
    return datetime.now().isoformat(timespec="seconds")


def count_by_work_status() -> dict:
    """
    내부 작업 상태(work_status)별 주문 개수를 딕셔너리로 돌려줍니다.
    예: {"신규주문": 12, "발송대기": 8, "배송중": 0, "배송완료": 0, "구매확정": 0}
    """
    counts = {status: 0 for status in models.WORK_STATUS_LIST}

    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT work_status, COUNT(*) AS cnt FROM orders GROUP BY work_status"
        ).fetchall()
        for row in rows:
            if row["work_status"] in counts:
                counts[row["work_status"]] = row["cnt"]
    finally:
        connection.close()

    return counts


def count_by_work_status_since(cutoff_date: str = None) -> dict:
    """
    count_by_work_status()와 같지만, ordered_at(주문일시)이 cutoff_date 이후인
    주문만 셉니다. cutoff_date가 None이면 전체 기간을 셉니다. (홈 화면의
    "최근 N일" 조회 기간 선택에 씁니다)
    """
    counts = {status: 0 for status in models.WORK_STATUS_LIST}

    connection = get_connection()
    try:
        if cutoff_date:
            rows = connection.execute(
                "SELECT work_status, COUNT(*) AS cnt FROM orders WHERE ordered_at >= ? GROUP BY work_status",
                (cutoff_date,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT work_status, COUNT(*) AS cnt FROM orders GROUP BY work_status"
            ).fetchall()
        for row in rows:
            if row["work_status"] in counts:
                counts[row["work_status"]] = row["cnt"]
    finally:
        connection.close()

    return counts


def count_by_work_status_per_market_account() -> list:
    """
    등록된 마켓 계정(상점)마다, 내부 작업 상태(work_status)별 주문 개수를 셉니다.
    홈 화면 맨 아래 "상점별 현황" 표에 씁니다.
    돌려주는 값: [{"market_account_id": int, "market_name": str, "platform": str,
                   "market_id_display": str, "counts": {work_status: int, ...}}, ...]
    """
    connection = get_connection()
    try:
        accounts = connection.execute(
            "SELECT * FROM market_accounts WHERE is_active = 1 ORDER BY id"
        ).fetchall()

        rows = connection.execute(
            """
            SELECT market_account_id, work_status, COUNT(*) AS cnt
            FROM orders
            WHERE market_account_id IS NOT NULL
            GROUP BY market_account_id, work_status
            """
        ).fetchall()
    finally:
        connection.close()

    counts_by_account = {}
    for row in rows:
        counts_by_account.setdefault(row["market_account_id"], {})[row["work_status"]] = row["cnt"]

    results = []
    for account in accounts:
        account = dict(account)
        counts = {status: 0 for status in models.WORK_STATUS_LIST}
        counts.update(counts_by_account.get(account["id"], {}))
        results.append(
            {
                "market_account_id": account["id"],
                "market_name": account["market_name"],
                "platform": account["platform"],
                # "쇼핑몰ID"에 해당하는 정보가 없어서, 연동방식에 따라 가장 가까운
                # 실제 식별값(Vendor ID 또는 로그인 아이디)을 대신 보여줍니다.
                "market_id_display": account["api_vendor_id"] or account["login_id"] or "-",
                "counts": counts,
            }
        )
    return results


def find_by_market_order(market_name: str, market_order_id: str, shipment_box_id: str):
    """
    이미 저장된 같은 주문이 있는지 찾습니다. (중복 저장 방지에 사용)
    같은 주문인지는 "마켓명 + 마켓 주문번호 + 배송번호" 세 가지로 판단합니다.
    없으면 None을 돌려줍니다.
    """
    connection = get_connection()
    try:
        return connection.execute(
            """
            SELECT * FROM orders
            WHERE market_name = ? AND market_order_id = ? AND shipment_box_id = ?
            """,
            (market_name, market_order_id, shipment_box_id),
        ).fetchone()
    finally:
        connection.close()


def insert_order(
    market_name: str,
    market_order_id: str,
    shipment_box_id: str,
    ordered_at: str,
    market_status: str,
    raw_response_json: str,
    work_status: str = models.WORK_STATUS_NEW,
    shipping_fee: int = None,
    settlement_amount: int = None,
    market_account_id: int = None,
    orderer_name: str = None,
    orderer_phone: str = None,
    paid_at: str = None,
    remote_area: bool = None,
    market_delivery_company_name: str = None,
    market_invoice_number: str = None,
) -> int:
    """새 주문을 저장합니다. work_status를 안 주면 '신규주문'으로 시작합니다."""
    now = _now()
    connection = get_connection()
    try:
        cursor = connection.execute(
            """
            INSERT INTO orders (
                market_name, market_order_id, shipment_box_id, ordered_at,
                market_status, work_status, first_collected_at, last_updated_at,
                raw_response_json, shipping_fee, settlement_amount, market_account_id,
                orderer_name, orderer_phone, paid_at, remote_area,
                market_delivery_company_name, market_invoice_number
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                market_name,
                market_order_id,
                shipment_box_id,
                ordered_at,
                market_status,
                work_status,
                now,
                now,
                raw_response_json,
                shipping_fee,
                settlement_amount,
                market_account_id,
                orderer_name,
                orderer_phone,
                paid_at,
                int(remote_area) if remote_area is not None else None,
                market_delivery_company_name,
                market_invoice_number,
            ),
        )
        new_id = cursor.fetchone()["id"]
        connection.commit()
        return new_id
    finally:
        connection.close()


def update_order_from_market(
    order_id: int,
    market_status: str,
    raw_response_json: str,
    shipping_fee: int = None,
    settlement_amount: int = None,
    orderer_name: str = None,
    orderer_phone: str = None,
    paid_at: str = None,
    remote_area: bool = None,
    market_delivery_company_name: str = None,
    market_invoice_number: str = None,
) -> None:
    """
    쿠팡에서 다시 가져온 정보로 기존 주문을 갱신합니다.
    내부 작업 상태(work_status)는 여기서 건드리지 않습니다 (우리 프로그램이 따로 관리).
    """
    connection = get_connection()
    try:
        connection.execute(
            """
            UPDATE orders
            SET market_status = ?, raw_response_json = ?, last_updated_at = ?,
                shipping_fee = ?, settlement_amount = ?,
                orderer_name = COALESCE(NULLIF(?, ''), orderer_name),
                orderer_phone = COALESCE(NULLIF(?, ''), orderer_phone),
                paid_at = ?, remote_area = ?,
                market_delivery_company_name = ?, market_invoice_number = ?
            WHERE id = ?
            """,
            (
                market_status, raw_response_json, _now(), shipping_fee, settlement_amount,
                orderer_name, orderer_phone, paid_at,
                int(remote_area) if remote_area is not None else None,
                market_delivery_company_name, market_invoice_number,
                order_id,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def replace_order_items(order_id: int, items: list) -> None:
    """상품 목록을 통째로 지우고 다시 저장합니다. (수정된 상품 정보 반영용)"""
    connection = get_connection()
    try:
        connection.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        for item in items:
            connection.execute(
                """
                INSERT INTO order_items (
                    order_id, market_item_id, product_name, option_name, quantity, sales_amount,
                    seller_product_code, seller_option_code, delivery_charge_type_name, estimated_shipping_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    item.get("market_item_id"),
                    item.get("product_name"),
                    item.get("option_name"),
                    item.get("quantity"),
                    item.get("sales_amount"),
                    item.get("seller_product_code"),
                    item.get("seller_option_code"),
                    item.get("delivery_charge_type_name"),
                    item.get("estimated_shipping_date"),
                ),
            )
        connection.commit()
    finally:
        connection.close()


def upsert_shipping_information(order_id: int, info: dict) -> None:
    """수취인/통관정보를 저장합니다. 이미 있으면 값만 갱신합니다."""
    connection = get_connection()
    try:
        existing = connection.execute(
            "SELECT id FROM shipping_information WHERE order_id = ?", (order_id,)
        ).fetchone()

        fields = (
            info.get("receiver_name"),
            info.get("receiver_phone_raw"),
            info.get("customs_phone"),
            info.get("pccc"),
            info.get("zip_code"),
            info.get("address_basic"),
            info.get("address_detail"),
        )

        if existing:
            # ★비어있는 값으로는 기존 값을 덮어쓰지 않습니다(기존 값 유지).
            #   쿠팡이 개인정보(수취인명·전화·통관부호)를 '잠깐만' 주고 이후 null로 주는데,
            #   재수집 때 그 null로 덮으면 먼저 받아둔 PII가 지워지던 문제. (실측 2026-11)
            #   COALESCE(NULLIF(새값,''), 기존값): 새값이 비면 기존값 그대로 둠.
            connection.execute(
                """
                UPDATE shipping_information
                SET receiver_name    = COALESCE(NULLIF(?, ''), receiver_name),
                    receiver_phone_raw = COALESCE(NULLIF(?, ''), receiver_phone_raw),
                    customs_phone    = COALESCE(NULLIF(?, ''), customs_phone),
                    pccc             = COALESCE(NULLIF(?, ''), pccc),
                    zip_code         = COALESCE(NULLIF(?, ''), zip_code),
                    address_basic    = COALESCE(NULLIF(?, ''), address_basic),
                    address_detail   = COALESCE(NULLIF(?, ''), address_detail)
                WHERE order_id = ?
                """,
                fields + (order_id,),
            )
        else:
            connection.execute(
                """
                INSERT INTO shipping_information (
                    order_id, receiver_name, receiver_phone_raw, customs_phone,
                    pccc, zip_code, address_basic, address_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id,) + fields,
            )
        connection.commit()
    finally:
        connection.close()


def record_status_history(order_id: int, old_status: str, new_status: str, changed_by: str) -> None:
    """주문 상태가 바뀐 기록을 이력 테이블에 남깁니다."""
    connection = get_connection()
    try:
        connection.execute(
            """
            INSERT INTO order_status_history (order_id, changed_at, old_status, new_status, changed_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (order_id, _now(), old_status, new_status, changed_by),
        )
        connection.commit()
    finally:
        connection.close()


def record_sync_history(
    mode: str,
    fetched_count: int,
    new_count: int,
    updated_count: int,
    error_count: int,
    status: str,
    error_message: str = None,
    period_from: str = None,
    period_to: str = None,
) -> None:
    """쿠팡 주문 수집을 한 번 실행한 결과를 이력 테이블에 남깁니다."""
    connection = get_connection()
    try:
        connection.execute(
            """
            INSERT INTO api_sync_history (
                synced_at, mode, period_from, period_to, fetched_count, new_count,
                updated_count, error_count, status, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_now(), mode, period_from, period_to, fetched_count, new_count, updated_count,
             error_count, status, error_message),
        )
        connection.commit()
    finally:
        connection.close()


def set_cs_memo_done(order_id: int, done: bool) -> None:
    """CS메모 '처리완료' 표시를 켜고 끕니다. (완료=1 → CS메모관리 목록에서 초록색)"""
    connection = get_connection()
    try:
        connection.execute(
            "UPDATE orders SET cs_memo_done = ?, last_updated_at = ? WHERE id = ?",
            (1 if done else 0, _now(), order_id),
        )
        connection.commit()
    finally:
        connection.close()


def get_cs_memo_map() -> dict:
    """CS메모가 적힌 주문의 {market_order_id: cs_memo} 맵을 가볍게 돌려줍니다.
    (취소/반품/교환 등 클레임 목록에서 '원주문에 CS메모 있으면 붉게' 표시할 때 씀)"""
    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT market_order_id, cs_memo FROM orders "
            "WHERE cs_memo IS NOT NULL AND TRIM(cs_memo) != ''"
        ).fetchall()
        return {str(r["market_order_id"]): r["cs_memo"] for r in rows}
    finally:
        connection.close()


def update_cs_memo(order_id: int, memo: str) -> None:
    """사용자가 직접 적은 CS메모(고객 특이사항)를 저장합니다. 메모 저장 시각(cs_memo_updated_at)도
    함께 기록해, CS메모관리 화면에서 '메모 작성일'로 보여주고 기간으로 걸러볼 수 있게 합니다.
    (메모를 지우면 작성일도 비웁니다.)
    ★메모를 저장하면 '처리완료'(초록)를 해제해 다시 '미처리'(빨강)로 돌립니다 —
      메모를 다시 적었다는 건 또 손봐야 한다는 뜻이라, 완료 표시를 초기화합니다."""
    now = _now()
    memo_at = now if (memo or "").strip() else None
    connection = get_connection()
    try:
        connection.execute(
            "UPDATE orders SET cs_memo = ?, cs_memo_updated_at = ?, cs_memo_done = ?, "
            "last_updated_at = ? WHERE id = ?",
            (memo, memo_at, 0, now, order_id),
        )
        connection.commit()
    finally:
        connection.close()


def update_quickstar_result(order_id: int, order_no: str, invoice: str) -> None:
    """퀵스타 배대지에 접수한 결과(신청번호/운송장번호)를 주문에 저장합니다."""
    connection = get_connection()
    try:
        connection.execute(
            """
            UPDATE orders
            SET quickstar_order_no = ?, quickstar_invoice = ?, quickstar_submitted_at = ?,
                last_updated_at = ?
            WHERE id = ?
            """,
            (order_no, invoice, _now(), _now(), order_id),
        )
        connection.commit()
    finally:
        connection.close()


def clear_quickstar_gr(order_id: int) -> None:
    """잘못 넣은 GR신청번호를 지웁니다: quickstar_order_no와 그 GR로 조회했던 가송장
    (quickstar_invoice)까지 함께 비웁니다. (접수시각 등은 건드리지 않음)"""
    connection = get_connection()
    try:
        connection.execute(
            "UPDATE orders SET quickstar_order_no = NULL, quickstar_invoice = NULL, "
            "quickstar_cost_unit = NULL, quickstar_cost_ship = NULL, "
            "quickstar_cost_recv_name = NULL, quickstar_cost_recv_phone = NULL, "
            "quickstar_cost_kinds = NULL, quickstar_cost_tcnt = NULL, quickstar_cost_at = NULL, "
            "last_updated_at = ? WHERE id = ?",
            (_now(), order_id),
        )
        connection.commit()
    finally:
        connection.close()


def set_quickstar_invoice(order_id: int, invoice: str) -> None:
    """배대지 조회로 확인한 운송장번호를 주문의 quickstar_invoice 에만 저장합니다.
    (GR신청번호/접수시각 등 다른 값은 건드리지 않습니다.)"""
    connection = get_connection()
    try:
        connection.execute(
            "UPDATE orders SET quickstar_invoice = ?, last_updated_at = ? WHERE id = ?",
            (invoice, _now(), order_id),
        )
        connection.commit()
    finally:
        connection.close()


def get_cached_quickstar_cost(gr: str) -> dict:
    """그 GR의 배대지 매입가·배송비 캐시가 있으면 돌려줍니다(완전한 것만 저장돼 있음).
    매출정리에서 퀵스타 재조회(분당 10회 제한) 없이 바로 채우기 위함입니다.
    반환: {unit, ship, recv_name, recv_phone, kinds, tcnt} 또는 None."""
    gr = (gr or "").strip()
    if not gr:
        return None
    connection = get_connection()
    try:
        row = connection.execute(
            """
            SELECT quickstar_cost_unit, quickstar_cost_ship,
                   quickstar_cost_recv_name, quickstar_cost_recv_phone,
                   quickstar_cost_kinds, quickstar_cost_tcnt
            FROM orders
            WHERE quickstar_order_no = ? AND quickstar_cost_at IS NOT NULL
                  AND quickstar_cost_ship IS NOT NULL
            LIMIT 1
            """,
            (gr,),
        ).fetchone()
        if not row:
            return None
        return {
            "unit": row["quickstar_cost_unit"],
            "ship": row["quickstar_cost_ship"],
            "recv_name": row["quickstar_cost_recv_name"] or "",
            "recv_phone": row["quickstar_cost_recv_phone"] or "",
            "kinds": row["quickstar_cost_kinds"],
            "tcnt": row["quickstar_cost_tcnt"],
        }
    finally:
        connection.close()


def list_grs_needing_cost(limit: int = 30) -> list:
    """원가·배송비 캐시가 아직 없는 '출고된' 주문들의 GR을 (최근 주문 먼저) 돌려줍니다.
    백그라운드로 미리 배대지 원가를 채워두기 위한 대상입니다.
    (발송대기=출고 전은 배송비가 아직 없어 제외. 배송중/배송완료/구매확정만.)"""
    connection = get_connection()
    try:
        rows = connection.execute(
            """
            SELECT o.quickstar_order_no AS gr
            FROM orders o
            WHERE o.quickstar_order_no LIKE 'GR%' AND o.quickstar_cost_at IS NULL
                  AND o.work_status IN ('배송중', '배송완료', '구매확정')
            GROUP BY o.quickstar_order_no
            ORDER BY MAX(o.ordered_at) DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [r["gr"] for r in rows]
    finally:
        connection.close()


def save_quickstar_cost(gr: str, unit, ship, recv_name: str, recv_phone: str,
                        kinds: int, tcnt: int) -> None:
    """그 GR의 배대지 매입가·배송비 등을 캐시에 저장합니다(같은 GR인 주문 행 모두에).
    ★완전할 때(단가+배송비 둘 다)만 부르세요 — 불완전하면 다음에 다시 조회해야 하므로."""
    gr = (gr or "").strip()
    if not gr:
        return
    connection = get_connection()
    try:
        connection.execute(
            """
            UPDATE orders
            SET quickstar_cost_unit = ?, quickstar_cost_ship = ?,
                quickstar_cost_recv_name = ?, quickstar_cost_recv_phone = ?,
                quickstar_cost_kinds = ?, quickstar_cost_tcnt = ?, quickstar_cost_at = ?
            WHERE quickstar_order_no = ?
            """,
            (unit, ship, recv_name or "", recv_phone or "", kinds, tcnt, _now(), gr),
        )
        connection.commit()
    finally:
        connection.close()


def mark_validation_not_required() -> None:
    """국내 위탁상품(토스·테무) 주문의 통관검증 상태를 '해당없음(국내)'로 맞춥니다(이미 그 값이면 건드리지 않음).
    통관고유부호가 없는 주문이라 관세청 검증 대상이 아니고, 이 값이어야 '발송 가능'으로 표시됩니다."""
    names = sorted(models.DOMESTIC_MARKETS)
    placeholders = ",".join("?" for _ in names)
    connection = get_connection()
    try:
        connection.execute(
            f"""
            UPDATE shipping_information
            SET validation_status = ?, validation_message = ?, last_validated_at = ?
            WHERE COALESCE(validation_status, '') <> ?
              AND order_id IN (SELECT id FROM orders WHERE market_name IN ({placeholders}))
            """,
            (models.VALIDATION_STATUS_NOT_REQUIRED, "국내 위탁상품 — 통관검증 불필요", _now(),
             models.VALIDATION_STATUS_NOT_REQUIRED, *names),
        )
        connection.commit()
    finally:
        connection.close()


def list_orders_missing_gr() -> list:
    """GR신청번호(quickstar_order_no)가 없지만 운송장은 있는 주문들을, 매칭에 필요한
    운송장·수취인명과 함께 돌려줍니다. (퀵스타 신청내역으로 GR번호를 백필할 대상)"""
    connection = get_connection()
    try:
        rows = connection.execute(
            """
            SELECT o.id, o.market_order_id, o.invoice_number, o.market_invoice_number,
                   s.receiver_name AS receiver_name
            FROM orders o
            LEFT JOIN shipping_information s ON s.order_id = o.id
            WHERE (o.quickstar_order_no IS NULL OR o.quickstar_order_no = '')
              AND COALESCE(o.market_name, 'coupang') NOT IN ('toss', 'temu')  -- 국내 위탁은 배대지 신청서가 없음
              AND ((o.invoice_number IS NOT NULL AND o.invoice_number <> '')
                OR (o.market_invoice_number IS NOT NULL AND o.market_invoice_number <> ''))
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def get_used_gr_set() -> set:
    """이미 어떤 주문엔가 배정된 GR신청번호(quickstar_order_no) 전체를 집합으로 돌려줍니다.
    (GR 매칭 시 이미 쓴 GR을 후보에서 빼서 중복 배정을 막는 용도)"""
    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT DISTINCT quickstar_order_no FROM orders "
            "WHERE quickstar_order_no IS NOT NULL AND quickstar_order_no <> ''"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        connection.close()


def list_ready_to_ship_missing_gr() -> list:
    """발송대기 주문 중 GR신청번호(quickstar_order_no)가 없는 것을, 매칭에 필요한
    수령자명·수령자전화·구매자명·구매자전화와 함께 돌려줍니다. (배대지 접수는 했지만 앱에
    GR이 안 잡힌 발송대기 주문을 이름+전화로 퀵스타 신청내역과 매칭해 백필할 대상.)"""
    connection = get_connection()
    try:
        rows = connection.execute(
            """
            SELECT o.id, o.market_order_id,
                   o.orderer_name AS orderer_name, o.orderer_phone AS orderer_phone,
                   s.receiver_name AS receiver_name, s.receiver_phone_raw AS receiver_phone,
                   s.customs_phone AS customs_phone, s.pccc AS pccc,
                   s.zip_code AS zip_code, s.address_basic AS address_basic
            FROM orders o
            LEFT JOIN shipping_information s ON s.order_id = o.id
            WHERE (o.quickstar_order_no IS NULL OR o.quickstar_order_no = '')
              AND COALESCE(o.market_name, 'coupang') NOT IN ('toss', 'temu')  -- 국내 위탁은 배대지 신청서가 없음
              AND o.work_status = ?
            """,
            (models.WORK_STATUS_READY_TO_SHIP,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def backfill_quickstar_order_no(order_id: int, order_no: str, invoice: str = None) -> None:
    """퀵스타 신청내역에서 찾은 GR신청번호를 주문에 채웁니다(백필).
    접수를 지금 한 게 아니므로 quickstar_submitted_at 은 건드리지 않고, quickstar_invoice 는
    비어 있을 때만 채웁니다."""
    connection = get_connection()
    try:
        connection.execute(
            """
            UPDATE orders
            SET quickstar_order_no = ?,
                quickstar_invoice = COALESCE(NULLIF(quickstar_invoice, ''), ?),
                last_updated_at = ?
            WHERE id = ?
            """,
            (order_no, invoice, _now(), order_id),
        )
        connection.commit()
    finally:
        connection.close()


def record_sms_send(
    order_id: int,
    market_order_id: str,
    phone: str,
    template_key: str,
    kind: str,
    success: bool,
    error_message: str = None,
) -> None:
    """문자 발송 이력을 남깁니다(자동/수동, 성공/실패 모두). 눈으로 확인할 수 있는 흔적용."""
    connection = get_connection()
    try:
        connection.execute(
            """
            INSERT INTO sms_send_log
                (order_id, market_order_id, phone, template_key, kind, success, error_message, sent_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id, market_order_id, phone, template_key, kind,
                1 if success else 0, error_message,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def list_sms_sends(order_id: int) -> list:
    """이 주문의 문자 발송 이력을 최신순으로 돌려줍니다(주문 상세에서 보여주기용)."""
    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT * FROM sms_send_log WHERE order_id = ? ORDER BY sent_at DESC, id DESC",
            (order_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def list_recent_sms_sends(limit: int = 100) -> list:
    """전체 문자 발송 이력을 최신순으로 돌려줍니다(발송 이력 화면용)."""
    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT * FROM sms_send_log ORDER BY sent_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def get_customs_error_sms_sent(order_id: int) -> str:
    """이 주문에 통관/우편 오류문구를 마지막으로 자동발송했을 때의 스냅샷 해시를 돌려줍니다."""
    connection = get_connection()
    try:
        row = connection.execute(
            "SELECT customs_error_sms_sent FROM shipping_information WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        return row["customs_error_sms_sent"] if row and row["customs_error_sms_sent"] else None
    finally:
        connection.close()


def mark_customs_error_sms_sent(order_id: int, snapshot_hash: str) -> None:
    """통관/우편 오류문구를 자동발송한 뒤, 그때의 스냅샷 해시를 기록합니다(중복발송 방지)."""
    connection = get_connection()
    try:
        connection.execute(
            "UPDATE shipping_information SET customs_error_sms_sent = ? WHERE order_id = ?",
            (snapshot_hash, order_id),
        )
        connection.commit()
    finally:
        connection.close()


def get_customs_tax_sms_sent(order_id: int) -> str:
    """이 주문에 관부가세 통보(8번) 문구를 마지막으로 자동발송했을 때의 결재통보 시각을 돌려줍니다."""
    connection = get_connection()
    try:
        row = connection.execute(
            "SELECT customs_tax_sms_sent FROM shipping_information WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        return row["customs_tax_sms_sent"] if row and row["customs_tax_sms_sent"] else None
    finally:
        connection.close()


def mark_customs_tax_sms_sent(order_id: int, paid_notice_time: str) -> None:
    """관부가세 통보(8번) 문구를 자동발송한 뒤, 그때의 결재통보 처리일시를 기록합니다(중복발송 방지)."""
    connection = get_connection()
    try:
        connection.execute(
            "UPDATE shipping_information SET customs_tax_sms_sent = ? WHERE order_id = ?",
            (paid_notice_time, order_id),
        )
        connection.commit()
    finally:
        connection.close()


def bulk_update_settlement_amount(mapping: dict) -> int:
    """{market_order_id: 실제 정산금액} 을 받아 해당 주문들의 settlement_amount를 갱신합니다.
    (쿠팡 매출내역 조회로 가져온 실제 정산금액을 저장할 때 씁니다.) 갱신된 행 수를 돌려줍니다."""
    if not mapping:
        return 0
    connection = get_connection()
    try:
        updated = 0
        for market_order_id, amount in mapping.items():
            if amount is None:
                continue
            cur = connection.execute(
                "UPDATE orders SET settlement_amount = ? WHERE market_order_id = ?",
                (int(amount), str(market_order_id)),
            )
            updated += cur.rowcount
        connection.commit()
        return updated
    finally:
        connection.close()


def _attach_items_and_shipping(connection, orders: list) -> list:
    """여러 주문에 상품(items)·수취인/통관(shipping)을 '한 번에' 붙입니다.
    ★N+1 방지: 예전엔 주문마다 items·shipping을 따로 조회해서, 클라우드(Postgres)에선
      256건이면 512회 왕복 → 수십 초 걸렸습니다. 이걸 IN 절 2회 조회로 줄입니다.
    orders: dict 목록(각 'id' 필요). 제자리에서 order['items']·order['shipping']를 채웁니다."""
    if not orders:
        return orders
    ids = [o["id"] for o in orders]
    placeholders = ", ".join(["?"] * len(ids))
    items_by_order = {}
    for row in connection.execute(
        f"SELECT * FROM order_items WHERE order_id IN ({placeholders})", tuple(ids)
    ).fetchall():
        items_by_order.setdefault(row["order_id"], []).append(dict(row))
    shipping_by_order = {}
    for row in connection.execute(
        f"SELECT * FROM shipping_information WHERE order_id IN ({placeholders})", tuple(ids)
    ).fetchall():
        shipping_by_order[row["order_id"]] = dict(row)
    for order in orders:
        order["items"] = items_by_order.get(order["id"], [])
        order["shipping"] = shipping_by_order.get(order["id"])
    return orders


def list_orders_by_work_status(work_status: str) -> list:
    """
    특정 내부 작업 상태에 해당하는 주문 목록을 돌려줍니다.
    각 주문에는 상품 목록(items), 수취인/통관정보(shipping), 마켓 계정 이름
    (market_account_name)이 함께 담겨 있습니다.
    """
    connection = get_connection()
    try:
        order_rows = connection.execute(
            """
            SELECT orders.*, market_accounts.market_name AS market_account_name
            FROM orders
            LEFT JOIN market_accounts ON market_accounts.id = orders.market_account_id
            WHERE orders.work_status = ?
            ORDER BY orders.ordered_at DESC
            """,
            (work_status,),
        ).fetchall()

        orders = [dict(order_row) for order_row in order_rows]
        return _attach_items_and_shipping(connection, orders)
    finally:
        connection.close()


def get_receiver_by_market_order_ids(market_order_ids: list) -> dict:
    """매출정리 수취인 대조용: 마켓주문번호 → {name(수취인명), phones[통관전화·수취인전화]}.
    배대지 신청서의 수취인명/전화와 맞는지 확인할 때 '주문쪽 수취인' 값으로 씁니다."""
    ids = [str(x) for x in dict.fromkeys(market_order_ids) if x]
    if not ids:
        return {}
    connection = get_connection()
    try:
        placeholders = ", ".join(["?"] * len(ids))
        rows = connection.execute(
            f"""
            SELECT o.market_order_id,
                   s.receiver_name AS name,
                   s.customs_phone AS phone1,
                   s.receiver_phone_raw AS phone2,
                   o.orderer_name AS orderer_name,
                   o.orderer_phone AS orderer_phone
            FROM orders o
            LEFT JOIN shipping_information s ON s.order_id = o.id
            WHERE o.market_order_id IN ({placeholders})
            """,
            tuple(ids),
        ).fetchall()
        out = {}
        for r in rows:
            moid = str(r["market_order_id"])
            name = (r["name"] or r["orderer_name"] or "").strip()
            phones = [p for p in (r["phone1"], r["phone2"], r["orderer_phone"]) if p]
            # 같은 주문번호가 여럿이면, 수취인명이 있는 첫 건을 우선 채택.
            if moid not in out or (name and not out[moid].get("name")):
                out[moid] = {"name": name, "phones": phones}
        return out
    finally:
        connection.close()


def search_orders(keyword: str, limit: int = 300) -> list:
    """전역 주문 검색: work_status(단계)와 상관없이 전체 주문에서 키워드로 찾습니다.
    검색 대상 — 주문번호/구매자명/구매자전화/수령자명/수령자전화/통관부호/
    송장(입력·마켓)/배대지(GR·운송장)/상품명. (부분일치, 대소문자 무시)
    각 주문에 items·shipping·market_account_name을 붙여 돌려줍니다(최신 주문일 순, 최대 limit건).
    쓰임: '전역 주문 검색' 화면 — 어느 단계에 있든 한 번에 찾기."""
    kw = (keyword or "").strip()
    if not kw:
        return []
    like = f"%{kw.lower()}%"
    connection = get_connection()
    try:
        order_rows = connection.execute(
            """
            SELECT orders.*, market_accounts.market_name AS market_account_name
            FROM orders
            LEFT JOIN market_accounts ON market_accounts.id = orders.market_account_id
            LEFT JOIN shipping_information s ON s.order_id = orders.id
            WHERE LOWER(orders.market_order_id) LIKE ?
               OR LOWER(COALESCE(orders.orderer_name, '')) LIKE ?
               OR LOWER(COALESCE(orders.orderer_phone, '')) LIKE ?
               OR LOWER(COALESCE(orders.invoice_number, '')) LIKE ?
               OR LOWER(COALESCE(orders.market_invoice_number, '')) LIKE ?
               OR LOWER(COALESCE(orders.quickstar_order_no, '')) LIKE ?
               OR LOWER(COALESCE(orders.quickstar_invoice, '')) LIKE ?
               OR LOWER(COALESCE(s.receiver_name, '')) LIKE ?
               OR LOWER(COALESCE(s.receiver_phone_raw, '')) LIKE ?
               OR LOWER(COALESCE(s.pccc, '')) LIKE ?
               OR orders.id IN (
                    SELECT order_id FROM order_items WHERE LOWER(COALESCE(product_name, '')) LIKE ?
               )
            ORDER BY orders.ordered_at DESC
            LIMIT ?
            """,
            (like, like, like, like, like, like, like, like, like, like, like, limit),
        ).fetchall()

        orders = [dict(order_row) for order_row in order_rows]
        return _attach_items_and_shipping(connection, orders)
    finally:
        connection.close()


def list_orders_with_cs_memo() -> list:
    """
    CS메모(고객 특이사항)가 적혀 있는 주문들을 최신순으로 돌려줍니다.
    CS메모관리 화면에서 "내가 적은 메모" 목록을 보여주는 데 씁니다.
    각 주문에는 list_orders_by_work_status와 동일하게 items/shipping/
    market_account_name이 함께 담깁니다.
    """
    connection = get_connection()
    try:
        order_rows = connection.execute(
            """
            SELECT orders.*, market_accounts.market_name AS market_account_name
            FROM orders
            LEFT JOIN market_accounts ON market_accounts.id = orders.market_account_id
            WHERE orders.cs_memo IS NOT NULL AND TRIM(orders.cs_memo) != ''
            ORDER BY COALESCE(orders.cs_memo_updated_at, orders.last_updated_at) DESC, orders.ordered_at DESC
            """,
        ).fetchall()

        orders = [dict(order_row) for order_row in order_rows]
        return _attach_items_and_shipping(connection, orders)
    finally:
        connection.close()


def list_active_orders_for_reconcile(market_account_id: int, work_statuses: list, date_from: str, date_to: str) -> list:
    """
    "쿠팡 목록에서 사라졌는지" 확인할 대상 주문을 돌려줍니다.
    지정한 계정의, 지정한 작업상태(신규주문/발송대기 등)이고, 주문일이 [date_from,
    date_to] 범위 안인 주문들입니다. (id, market_order_id, shipment_box_id만)
    date_from/date_to는 'YYYY-MM-DD' 형식입니다. 주문일 앞 10자리와 비교합니다.
    """
    if not work_statuses:
        return []
    placeholders = ",".join("?" for _ in work_statuses)
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT id, market_order_id, shipment_box_id
            FROM orders
            WHERE market_account_id = ?
              AND work_status IN ({placeholders})
              AND substr(ordered_at, 1, 10) BETWEEN ? AND ?
            """,
            (market_account_id, *work_statuses, date_from, date_to),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def get_full_order_by_market_id(market_order_id: str):
    """마켓 주문번호로 풀 주문(items·shipping 포함)을 하나 돌려줍니다. 없으면 None.
    (취소/반품/교환 클레임 상세에서 원주문 상세내역을 보여줄 때 사용)"""
    connection = get_connection()
    try:
        order_row = connection.execute(
            """
            SELECT orders.*, market_accounts.market_name AS market_account_name
            FROM orders
            LEFT JOIN market_accounts ON market_accounts.id = orders.market_account_id
            WHERE orders.market_order_id = ?
            ORDER BY orders.ordered_at DESC LIMIT 1
            """,
            (str(market_order_id),),
        ).fetchone()
        if not order_row:
            return None
        order = dict(order_row)
        item_rows = connection.execute(
            "SELECT * FROM order_items WHERE order_id = ?", (order["id"],)
        ).fetchall()
        order["items"] = [dict(row) for row in item_rows]
        shipping_row = connection.execute(
            "SELECT * FROM shipping_information WHERE order_id = ?", (order["id"],)
        ).fetchone()
        order["shipping"] = dict(shipping_row) if shipping_row else None
        return order
    finally:
        connection.close()


def find_orders_map(market_name: str, market_order_ids: list) -> dict:
    """수집용: 여러 주문을 '한 번에' 조회 → {(market_order_id, shipment_box_id): order_row}.
    (수집 때 주문마다 find_by_market_order로 DB를 치던 N+1을 IN절 1회로 줄임)
    변화 없는 주문을 건너뛸지 판단하려고 raw_response_json·id·work_status를 포함해 돌려줍니다."""
    ids = [str(x) for x in dict.fromkeys(market_order_ids) if x]
    if not ids:
        return {}
    connection = get_connection()
    try:
        placeholders = ", ".join(["?"] * len(ids))
        rows = connection.execute(
            f"SELECT id, market_order_id, shipment_box_id, work_status, raw_response_json "
            f"FROM orders WHERE market_name = ? AND market_order_id IN ({placeholders})",
            (market_name, *ids),
        ).fetchall()
        return {(str(r["market_order_id"]), str(r["shipment_box_id"])): dict(r) for r in rows}
    finally:
        connection.close()


def get_full_orders_by_market_ids(market_order_ids: list) -> dict:
    """여러 마켓 주문번호로 풀 주문(items·shipping·상점명 포함)을 '한 번에' 조회합니다.
    돌려주는 값: {market_order_id: order}. 같은 번호가 여럿이면 가장 최근 1개.
    (반품/취소/환불완료 표에 원주문 컬럼을 붙일 때 주문마다 따로 조회하는 N+1을 막습니다.)"""
    ids = [str(x) for x in dict.fromkeys(market_order_ids) if x]
    if not ids:
        return {}
    connection = get_connection()
    try:
        placeholders = ", ".join(["?"] * len(ids))
        rows = connection.execute(
            f"""
            SELECT orders.*, market_accounts.market_name AS market_account_name
            FROM orders
            LEFT JOIN market_accounts ON market_accounts.id = orders.market_account_id
            WHERE orders.market_order_id IN ({placeholders})
            ORDER BY orders.ordered_at DESC
            """,
            tuple(ids),
        ).fetchall()
        orders = []
        seen = set()
        for r in rows:
            order = dict(r)
            moid = str(order["market_order_id"])
            if moid in seen:
                continue
            seen.add(moid)
            orders.append(order)
        _attach_items_and_shipping(connection, orders)
        return {str(o["market_order_id"]): o for o in orders}
    finally:
        connection.close()


def total_quantity_for_market_order(market_order_id: str) -> int:
    """마켓 주문번호의 총 주문수량(취소 승인 시 cancelCountSum 계산용). 없으면 0."""
    connection = get_connection()
    try:
        row = connection.execute(
            """
            SELECT COALESCE(SUM(oi.quantity), 0)
            FROM order_items oi JOIN orders o ON o.id = oi.order_id
            WHERE o.market_order_id = ?
            """,
            (str(market_order_id),),
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        connection.close()


def order_info_for_market_ids(market_order_ids: list) -> dict:
    """
    주문번호(market_order_id) 목록으로 주문자명/전화번호/상품명을 한 번에 조회합니다.
    돌려주는 값: {market_order_id: {"name": 주문자명, "phone": 전화번호, "products": "상품명 / 상품명…"}}
    (반품 보상관리에서 클레임에 없는 고객·상품 정보를 붙이는 데 씁니다)
    """
    ids = [str(x) for x in {m for m in market_order_ids if m}]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT o.market_order_id AS moid, o.orderer_name AS name, o.orderer_phone AS phone,
                   GROUP_CONCAT(oi.product_name, ' / ') AS products
            FROM orders o
            LEFT JOIN order_items oi ON oi.order_id = o.id
            WHERE o.market_order_id IN ({placeholders})
            GROUP BY o.id
            """,
            ids,
        ).fetchall()
        out = {}
        for r in rows:
            # 같은 주문번호가 묶음배송으로 여러 행일 수 있으니, 먼저 나온 것을 씁니다.
            if r["moid"] not in out:
                out[r["moid"]] = {"name": r["name"], "phone": r["phone"], "products": r["products"]}
        return out
    finally:
        connection.close()


def list_orders_for_ledger(account_id: int, date_from: str, date_to: str, exclude_closed: bool = True) -> list:
    """
    매출정리용: 한 상점(account_id)의 결제일 [date_from~date_to] 주문을 주문별로 돌려줍니다.
    돌려주는 값: [{order_id, market_order_id, ordered_at, paid_at, customer, product, option, qty, sales, settlement}]
      - sales(총판매금액), settlement(정산금: 실정산 있으면 실값, 없으면 판매−12% 추정)
    date_from/date_to는 'YYYY-MM-DD'. paid_at 앞 10자리와 비교합니다.
    """
    where = "o.market_account_id = ? AND o.paid_at IS NOT NULL AND o.paid_at != '' AND substr(o.paid_at,1,10) BETWEEN ? AND ?"
    params = [account_id, date_from, date_to]
    if exclude_closed:
        where += " AND o.work_status != '주문종료(취소·반품 등)'"
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT o.id AS order_id, o.market_order_id, o.ordered_at, o.paid_at,
                   o.quickstar_order_no AS gr,
                   o.cs_memo AS cs_memo,
                   COALESCE(NULLIF(o.invoice_number, ''), o.market_invoice_number) AS invoice,
                   COALESCE(o.orderer_phone, '') AS phone,
                   s.pccc AS pccc, s.zip_code AS zip_code,
                   s.address_basic AS addr1, s.address_detail AS addr2,
                   COALESCE(o.orderer_name, '') AS customer,
                   (SELECT GROUP_CONCAT(product_name, ' / ') FROM order_items WHERE order_id = o.id) AS product,
                   (SELECT GROUP_CONCAT(option_name, ' / ') FROM order_items WHERE order_id = o.id) AS "option",
                   (SELECT COALESCE(SUM(quantity), 0) FROM order_items WHERE order_id = o.id) AS qty,
                   (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) AS sales,
                   CASE WHEN o.settlement_amount IS NOT NULL THEN o.settlement_amount
                        ELSE (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id)
                             - CAST(ROUND((SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) * 0.12) AS INTEGER)
                   END AS settlement
            FROM orders o
            LEFT JOIN shipping_information s ON s.order_id = o.id
            WHERE {where}
            ORDER BY o.paid_at
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def monthly_sales_detailed(exclude_closed: bool = True) -> list:
    """
    결제일(paid_at) 기준으로 '월 × 상점(마켓 계정)'별 매출을 집계합니다.
    돌려주는 값: [{"월","상점","건수","판매금액","수수료","정산금액","배송비"}, ...] (최신월 먼저)
    (전체/마켓별 그래프를 화면에서 나눠 그리기 위한 상세 집계)
    """
    where = "o.paid_at IS NOT NULL AND o.paid_at != ''"
    if exclude_closed:
        where += " AND o.work_status != '주문종료(취소·반품 등)'"
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT ym AS 월,
                   COALESCE(mname, '(미지정)') AS 상점,
                   COUNT(*) AS 건수,
                   SUM(sales) AS 판매금액,
                   SUM(fee) AS 수수료,
                   SUM(sales) - SUM(fee) AS 정산금액,
                   SUM(ship) AS 배송비
            FROM (
                SELECT substr(o.paid_at, 1, 7) AS ym,
                       ma.market_name AS mname,
                       (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) AS sales,
                       CASE WHEN o.settlement_amount IS NOT NULL
                            THEN (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) - o.settlement_amount
                            ELSE CAST(ROUND((SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) * 0.12) AS INTEGER)
                       END AS fee,
                       COALESCE(o.shipping_fee, 0) AS ship
                FROM orders o
                LEFT JOIN market_accounts ma ON ma.id = o.market_account_id
                WHERE {where}
            )
            GROUP BY ym, 상점
            ORDER BY ym DESC, 상점
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def monthly_top_products(month: str, market: str = None, exclude_closed: bool = True,
                         sort_by: str = "qty", limit: int = 100) -> list:
    """결제일(paid_at) 기준 그 달(month='YYYY-MM')에 '잘 팔린 상품'을 집계합니다.
    상품명으로 묶어 판매수량·매출·주문건수를 돌려줍니다(기본: 수량 많은 순).
      - market: 특정 상점만. None/'전체'면 전체.
      - exclude_closed: 취소·반품(주문종료) 제외(기본).
      - sort_by: 'qty'(수량) 또는 'sales'(매출).
    반환: [{"상품명","수량","매출","건수","평균단가"}, ...]"""
    order_col = "매출" if sort_by == "sales" else "수량"
    where = ["substr(o.paid_at, 1, 7) = ?", "o.paid_at IS NOT NULL", "o.paid_at != ''"]
    params = [month]
    if exclude_closed:
        where.append("o.work_status != '주문종료(취소·반품 등)'")
    if market and market != "전체":
        where.append("ma.market_name = ?")
        params.append(market)
    params.append(int(limit))
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT oi.product_name AS 상품명,
                   SUM(oi.quantity) AS 수량,
                   SUM(oi.sales_amount) AS 매출,
                   COUNT(DISTINCT o.id) AS 건수
            FROM order_items oi
            JOIN orders o ON o.id = oi.order_id
            LEFT JOIN market_accounts ma ON ma.id = o.market_account_id
            WHERE {' AND '.join(where)}
            GROUP BY oi.product_name
            ORDER BY {order_col} DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            qty = d.get("수량") or 0
            d["평균단가"] = int(round((d.get("매출") or 0) / qty)) if qty else 0
            out.append(d)
        return out
    finally:
        connection.close()


def daily_sales_detailed(month: str, exclude_closed: bool = True) -> list:
    """
    결제일(paid_at) 기준으로 '일자 × 상점(마켓 계정)'별 매출을 집계합니다.
    month='YYYY-MM'(예: '2026-10')이면 그 달의 날짜들만 집계합니다.
    돌려주는 값: [{"일자"(YYYY-MM-DD),"상점","건수","판매금액","수수료","정산금액","배송비"}, ...] (최신일 먼저)
    (월별 화면에서 특정 월을 고르면 그 달의 하루하루 매출을 보여주기 위한 집계)
    """
    where = "o.paid_at IS NOT NULL AND o.paid_at != '' AND substr(o.paid_at, 1, 7) = ?"
    params = [month]
    if exclude_closed:
        where += " AND o.work_status != '주문종료(취소·반품 등)'"
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT ymd AS 일자,
                   COALESCE(mname, '(미지정)') AS 상점,
                   COUNT(*) AS 건수,
                   SUM(sales) AS 판매금액,
                   SUM(fee) AS 수수료,
                   SUM(sales) - SUM(fee) AS 정산금액,
                   SUM(ship) AS 배송비
            FROM (
                SELECT substr(o.paid_at, 1, 10) AS ymd,
                       ma.market_name AS mname,
                       (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) AS sales,
                       CASE WHEN o.settlement_amount IS NOT NULL
                            THEN (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) - o.settlement_amount
                            ELSE CAST(ROUND((SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) * 0.12) AS INTEGER)
                       END AS fee,
                       COALESCE(o.shipping_fee, 0) AS ship
                FROM orders o
                LEFT JOIN market_accounts ma ON ma.id = o.market_account_id
                WHERE {where}
            )
            GROUP BY ymd, 상점
            ORDER BY ymd DESC, 상점
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def monthly_sales(exclude_closed: bool = True) -> list:
    """
    결제일(paid_at) 기준으로 월별 매출을 집계합니다.
    돌려주는 값: [{"월","건수","판매금액","수수료","정산금액","배송비"}, ...] (최신월 먼저)
      - 판매금액 = 그 달 주문들의 상품 판매금액(order_items.sales_amount) 합
      - 수수료   = 실제 정산분은 (판매−정산), 미정산분은 판매의 12% 추정
      - 정산금액 = 판매금액 − 수수료
    exclude_closed=True면 '주문종료(취소·반품 등)'는 매출에서 제외합니다.
    """
    where = "o.paid_at IS NOT NULL AND o.paid_at != ''"
    if exclude_closed:
        where += " AND o.work_status != '주문종료(취소·반품 등)'"
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT ym AS 월,
                   COUNT(*) AS 건수,
                   SUM(sales) AS 판매금액,
                   SUM(fee) AS 수수료,
                   SUM(sales) - SUM(fee) AS 정산금액,
                   SUM(ship) AS 배송비
            FROM (
                SELECT substr(o.paid_at, 1, 7) AS ym,
                       (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) AS sales,
                       CASE WHEN o.settlement_amount IS NOT NULL
                            THEN (SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) - o.settlement_amount
                            ELSE CAST(ROUND((SELECT COALESCE(SUM(sales_amount), 0) FROM order_items WHERE order_id = o.id) * 0.12) AS INTEGER)
                       END AS fee,
                       COALESCE(o.shipping_fee, 0) AS ship
                FROM orders o
                WHERE {where}
            )
            GROUP BY ym
            ORDER BY ym DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def list_active_orders_for_account(market_account_id: int, work_statuses: list) -> list:
    """
    지정 계정의 활성(신규주문/발송대기) 주문 '전체'를 돌려줍니다(기간 제한 없음).
    reconcile에서 쿠팡 실제 상태와 맞춰 '전진(배송중 등)/종료'를 판단하는 데 씁니다.
    돌려주는 값: [{id, market_order_id, shipment_box_id, work_status, ordered_at}, ...]
    """
    if not work_statuses:
        return []
    placeholders = ",".join("?" for _ in work_statuses)
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT id, market_order_id, shipment_box_id, work_status, ordered_at
            FROM orders
            WHERE market_account_id = ? AND work_status IN ({placeholders})
            """,
            (market_account_id, *work_statuses),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def orders_stuck_in_status(work_status: str, days: int) -> list:
    """지금 work_status 단계에 머문 지 days일 이상 된(=그동안 안 움직인) 주문을 돌려줍니다.
    '머문 시작 시각'은 상태이력(order_status_history)에서 '이 단계로 바뀐 가장 최근 시각'을 쓰고,
    이력이 없으면 주문일(ordered_at)로 대체합니다.
    돌려주는 값(경과일 긴 순): [{id, market_order_id, orderer_name, orderer_phone, ordered_at,
      market_status, quickstar_order_no, since(YYYY-MM-DD...), days_elapsed}]
    쓰임: 점검판 — '배송중인데 한 달째 안 움직이는 주문' 등 막힌 주문 찾기."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    connection = get_connection()
    try:
        rows = connection.execute(
            """
            SELECT o.id, o.market_order_id, o.orderer_name, o.orderer_phone, o.ordered_at,
                   o.market_status, o.quickstar_order_no,
                   COALESCE(h.since, o.ordered_at) AS since
            FROM orders o
            LEFT JOIN (
                SELECT order_id, MAX(changed_at) AS since
                FROM order_status_history
                WHERE new_status = ?
                GROUP BY order_id
            ) h ON h.order_id = o.id
            WHERE o.work_status = ?
              AND substr(COALESCE(h.since, o.ordered_at), 1, 10) <= ?
            ORDER BY since ASC
            """,
            (work_status, work_status, cutoff),
        ).fetchall()
        out = []
        today = date.today()
        for r in rows:
            d = dict(r)
            try:
                since_date = date.fromisoformat((d.get("since") or "")[:10])
                d["days_elapsed"] = (today - since_date).days
            except (TypeError, ValueError):
                d["days_elapsed"] = None
            out.append(d)
        return out
    finally:
        connection.close()


def close_active_orders_with_completed_claims() -> int:
    """활성(신규주문/발송대기/배송중) 주문 중 '완료된 반품/취소(RETURNS_COMPLETED)' 클레임이
    있는 건을 '주문종료'로 정리합니다. (반품·취소가 완료됐는데 앱엔 아직 배송중 등으로 남아
    실제 쿠팡과 안 맞던 데이터 불일치를 없앱니다.) 정리한 건수를 돌려줍니다.

    ※ 배송완료 이후 단계는 건드리지 않습니다(배달 후 반품은 정상 이력이라 종료 아님).
    """
    active = (
        models.WORK_STATUS_NEW,
        models.WORK_STATUS_READY_TO_SHIP,
        models.WORK_STATUS_SHIPPING,
    )
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT DISTINCT orders.id
            FROM orders
            JOIN claims ON claims.market_order_id = orders.market_order_id
            WHERE orders.work_status IN ({",".join("?" for _ in active)})
              AND claims.claim_type IN ('RETURN', 'CANCEL')
              AND claims.receipt_status = 'RETURNS_COMPLETED'
            """,
            active,
        ).fetchall()
        order_ids = [r["id"] for r in rows]
    finally:
        connection.close()

    for order_id in order_ids:
        update_work_status(order_id, models.WORK_STATUS_CLOSED, changed_by="auto-close-returned")
    return len(order_ids)


def list_active_orders_with_completed_claims() -> list:
    """활성(신규주문/발송대기/배송중) 주문 중 '완료된 반품/취소(RETURNS_COMPLETED)' 클레임이
    있는 주문을 돌려줍니다(종료하지 않고 '목록만'). 쿠팡에 건별로 실제 상태를 물어봐서
    '쿠팡이 실제로 뺀 것만' 주문종료로 정리하기 위한 대상입니다.
    ★왜 건별 확인이 필요한가: 완료 반품 표시가 남아 있어도 쿠팡은 그 주문을 아직 활성
      (예: 취소 철회로 발송대기 INSTRUCT 재활성)으로 유지하는 경우가 있습니다. 그때는 닫으면
      안 됩니다(안 그러면 수집마다 발송대기↔주문종료를 무한 왕복). 실측(2026-10 이주희 건)."""
    active = (
        models.WORK_STATUS_NEW,
        models.WORK_STATUS_READY_TO_SHIP,
        models.WORK_STATUS_SHIPPING,
    )
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT DISTINCT orders.id, orders.market_order_id, orders.market_account_id,
                   orders.work_status, orders.ordered_at
            FROM orders
            JOIN claims ON claims.market_order_id = orders.market_order_id
            WHERE orders.work_status IN ({",".join("?" for _ in active)})
              AND claims.claim_type IN ('RETURN', 'CANCEL')
              AND claims.receipt_status = 'RETURNS_COMPLETED'
            """,
            active,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def list_final_orders_with_claims() -> list:
    """배송완료·구매확정 주문 중 반품/취소 클레임이 있는 주문을 돌려줍니다(종료하지 않고 '목록만').
    쿠팡에 건별로 실제 상태를 물어봐서, 쿠팡이 실제로 뺀 것만 주문종료로 정리하기 위한 대상입니다.
    (반품표시가 있어도 쿠팡이 배송완료로 유지하는 건도 있어, 클레임만으로 종료하면 안 됩니다.)"""
    targets = (models.WORK_STATUS_DELIVERED, models.WORK_STATUS_PURCHASE_CONFIRMED)
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT DISTINCT orders.id, orders.market_order_id, orders.market_account_id,
                   orders.work_status, orders.ordered_at
            FROM orders
            JOIN claims ON claims.market_order_id = orders.market_order_id
            WHERE orders.work_status IN ({",".join("?" for _ in targets)})
              AND claims.claim_type IN ('RETURN', 'CANCEL')
            """,
            targets,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def order_has_active_return(order_id: int) -> bool:
    """이 주문(id)에 '진행중 반품'(RETURN 클레임이 아직 완료 아님 = 반품접수)이 있는지.
    → 반품신청(접수)된 배송중/발송대기 주문을 수집 때 다시 배송 흐름으로 되살리지 않게 할 때 씁니다."""
    connection = get_connection()
    try:
        row = connection.execute(
            """
            SELECT 1 FROM claims
            WHERE claim_type = 'RETURN' AND receipt_status <> 'RETURNS_COMPLETED'
              AND market_order_id = (SELECT market_order_id FROM orders WHERE id = ?)
            LIMIT 1
            """,
            (order_id,),
        ).fetchone()
        return bool(row)
    finally:
        connection.close()


def close_active_orders_with_pending_return() -> int:
    """활성(신규주문/발송대기/배송중) 주문 중 '진행중 반품(반품접수, RETURNS_UNCHECKED 등)'이
    있는 건을 '주문종료'로 정리합니다. 반품신청이 들어오면 배송 흐름(신규/발송대기/배송중)에서
    빼고 반품주문에서만 보이게 합니다. (쿠팡이 배송중을 유지해도 반품신청이면 뺍니다 — 사용자 요청)
    ★완료된 반품(RETURNS_COMPLETED)은 여기서 다루지 않습니다(그건 다른 정리가 담당).
    정리한 건수를 돌려줍니다."""
    active = (
        models.WORK_STATUS_NEW,
        models.WORK_STATUS_READY_TO_SHIP,
        models.WORK_STATUS_SHIPPING,
    )
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT DISTINCT orders.id
            FROM orders
            JOIN claims ON claims.market_order_id = orders.market_order_id
            WHERE orders.work_status IN ({",".join("?" for _ in active)})
              AND claims.claim_type = 'RETURN'
              AND claims.receipt_status <> 'RETURNS_COMPLETED'
            """,
            active,
        ).fetchall()
        order_ids = [r["id"] for r in rows]
    finally:
        connection.close()

    for order_id in order_ids:
        update_work_status(order_id, models.WORK_STATUS_CLOSED, changed_by="auto-close-return-requested")
    return len(order_ids)


def order_has_completed_refund(order_id: int) -> bool:
    """이 주문(id)에 '환불완료(RETURNS_COMPLETED)' 반품 클레임이 있는지. (되살림 가드용)
    → 환불완료된 배송완료/구매확정 건을 수집 때 다시 배송완료로 되살리지 않게 할 때 씁니다."""
    connection = get_connection()
    try:
        row = connection.execute(
            """
            SELECT 1 FROM claims
            WHERE claims.receipt_status = 'RETURNS_COMPLETED'
              AND COALESCE(claims.complete_confirm_type, '') <> 'NOT_IN_COUPANG_LIST'
              AND claims.market_order_id = (SELECT market_order_id FROM orders WHERE id = ?)
            LIMIT 1
            """,
            (order_id,),
        ).fetchone()
        return bool(row)
    finally:
        connection.close()


def close_refunded_final_orders() -> int:
    """배송완료·구매확정 주문 중 '환불완료(RETURNS_COMPLETED)'된 건을 '주문종료'로 정리합니다.
    환불완료 = 돈이 이미 환불된 '끝난' 건이라 판매가 아니므로, 배송완료·구매확정(판매) 목록에서
    빼고 반품완료에서만 보이게 합니다. (반품접수 '진행중'은 아직 끝난 게 아니라 건드리지 않음)
    정리한 건수를 돌려줍니다."""
    targets = (models.WORK_STATUS_DELIVERED, models.WORK_STATUS_PURCHASE_CONFIRMED)
    connection = get_connection()
    try:
        rows = connection.execute(
            f"""
            SELECT DISTINCT orders.id
            FROM orders
            JOIN claims ON claims.market_order_id = orders.market_order_id
            WHERE orders.work_status IN ({",".join("?" for _ in targets)})
              AND claims.claim_type IN ('RETURN', 'CANCEL')
              AND claims.receipt_status = 'RETURNS_COMPLETED'
              -- 쿠팡 목록에서 사라져 앱이 '완료'로 표시한 건(NOT_IN_COUPANG_LIST)은 고객 철회라
              -- 환불이 아님(정상 판매) → 빼지 않습니다. (실측 2026-11: 주문서가 배송완료로 살아있음)
              AND COALESCE(claims.complete_confirm_type, '') <> 'NOT_IN_COUPANG_LIST'
            """,
            targets,
        ).fetchall()
        order_ids = [r["id"] for r in rows]
    finally:
        connection.close()

    for order_id in order_ids:
        update_work_status(order_id, models.WORK_STATUS_CLOSED, changed_by="auto-close-refunded")
    return len(order_ids)


def update_work_status(order_id: int, new_status: str, changed_by: str = "manual") -> None:
    """주문의 내부 작업 상태를 바꾸고, 변경 이력을 함께 남깁니다."""
    connection = get_connection()
    try:
        old_row = connection.execute(
            "SELECT work_status FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        old_status = old_row["work_status"] if old_row else None

        connection.execute(
            "UPDATE orders SET work_status = ?, last_updated_at = ? WHERE id = ?",
            (new_status, _now(), order_id),
        )
        connection.commit()
    finally:
        connection.close()

    record_status_history(order_id, old_status, new_status, changed_by)


def set_market_status(order_id: int, market_status: str) -> bool:
    """
    쿠팡 원본상태(market_status)만 최신값으로 갱신합니다. (work_status·이력은 안 건드림)
    배송중 단계의 배송지시(DEPARTURE)/배송중(DELIVERING) 구분을 쿠팡 실제 상태와
    맞추기 위해, 라이브 조회로 확인한 값을 그대로 저장할 때 씁니다.
    실제로 값이 바뀌었으면 True를 돌려줍니다.
    """
    if not market_status:
        return False
    connection = get_connection()
    try:
        row = connection.execute(
            "SELECT market_status FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if row is None or row["market_status"] == market_status:
            return False
        connection.execute(
            "UPDATE orders SET market_status = ?, last_updated_at = ? WHERE id = ?",
            (market_status, _now(), order_id),
        )
        connection.commit()
        return True
    finally:
        connection.close()


def update_shipping_invoice(order_id: int, delivery_company_code: str, invoice_number: str) -> None:
    """송장(택배사+운송장번호)을 저장하고, 작업 상태를 배송중으로 바꿉니다."""
    now = _now()
    connection = get_connection()
    try:
        old_row = connection.execute(
            "SELECT work_status FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        old_status = old_row["work_status"] if old_row else None

        connection.execute(
            """
            UPDATE orders
            SET delivery_company_code = ?, invoice_number = ?, shipped_at = ?,
                work_status = ?, last_updated_at = ?,
                -- 송장 등록/수정 성공 = 쿠팡이 배송지시(DEPARTURE)로 넘어감. 상태값도 같이
                -- 올려, '배송중인데 market_status=INSTRUCT(상품준비중)' 잔상을 원천 차단.
                -- (이미 배송중/배송완료면 뒤로 안 내림)
                market_status = CASE WHEN market_status IN ('ACCEPT', 'INSTRUCT')
                                     THEN 'DEPARTURE' ELSE market_status END
            WHERE id = ?
            """,
            (delivery_company_code, invoice_number, now, models.WORK_STATUS_SHIPPING, now, order_id),
        )
        connection.commit()
    finally:
        connection.close()

    record_status_history(order_id, old_status, models.WORK_STATUS_SHIPPING, "manual")


def update_validation_status(
    order_id: int,
    status: str,
    message: str,
    validated_at: str,
    snapshot_hash: str = None,
    customs_phone: str = None,
    name_message: str = None,
    phone_message: str = None,
    pccc_message: str = None,
    zip_message: str = None,
) -> None:
    """검증 결과(통관검증 상태/메시지/일시 + 항목별 메시지)를 shipping_information 표에 저장합니다."""
    connection = get_connection()
    try:
        if customs_phone:
            connection.execute(
                """
                UPDATE shipping_information
                SET validation_status = ?, validation_message = ?, last_validated_at = ?,
                    validation_snapshot_hash = ?, customs_phone = ?,
                    name_check_message = ?, phone_check_message = ?,
                    pccc_check_message = ?, zip_check_message = ?
                WHERE order_id = ?
                """,
                (status, message, validated_at, snapshot_hash, customs_phone,
                 name_message, phone_message, pccc_message, zip_message, order_id),
            )
        else:
            connection.execute(
                """
                UPDATE shipping_information
                SET validation_status = ?, validation_message = ?, last_validated_at = ?,
                    validation_snapshot_hash = ?,
                    name_check_message = ?, phone_check_message = ?,
                    pccc_check_message = ?, zip_check_message = ?
                WHERE order_id = ?
                """,
                (status, message, validated_at, snapshot_hash,
                 name_message, phone_message, pccc_message, zip_message, order_id),
            )
        connection.commit()
    finally:
        connection.close()


def record_customs_validation(
    order_id: int,
    validator_type: str,
    is_success: bool,
    status_code: str,
    message: str,
    retryable: bool,
) -> None:
    """검증을 한 번 시도한 기록을 customs_validations 이력 표에 남깁니다."""
    connection = get_connection()
    try:
        connection.execute(
            """
            INSERT INTO customs_validations (
                order_id, validated_at, validator_type, is_success, status_code, message, retryable
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, _now(), validator_type, int(is_success), status_code, message, int(retryable)),
        )
        connection.commit()
    finally:
        connection.close()

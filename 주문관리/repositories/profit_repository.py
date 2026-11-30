# ==========================================================
# 사업자별 월 순수익 기록 저장소 (repositories/profit_repository.py)
# ----------------------------------------------------------
# profit_records 표: (월, 사업자) 한 줄에 총매출·순수익·메모를 저장합니다.
# 값은 사장님이 직접 입력한 그대로이고, 합계·순수익률은 화면에서 계산합니다.
# ==========================================================

from datetime import datetime

from database import get_connection


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def list_month(month: str) -> list:
    """해당 월('YYYY-MM')에 저장된 사업자별 기록을 돌려줍니다."""
    connection = get_connection()
    try:
        rows = connection.execute(
            """
            SELECT business_name, total_sales, net_profit, memo, updated_at
            FROM profit_records WHERE month = ? ORDER BY business_name
            """,
            (month,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def list_all() -> list:
    """저장된 모든 기록(월·사업자별)을 돌려줍니다. 월별·사업자별 누적 계산용."""
    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT month, business_name, total_sales, net_profit FROM profit_records ORDER BY month"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        connection.close()


def list_business_names() -> list:
    """한 번이라도 기록된 사업자 이름 목록(직접 추가한 사업자도 다음 달에 자동으로 보이게)."""
    connection = get_connection()
    try:
        rows = connection.execute(
            "SELECT DISTINCT business_name FROM profit_records ORDER BY business_name"
        ).fetchall()
        return [r["business_name"] for r in rows]
    finally:
        connection.close()


def save_month(month: str, rows: list) -> int:
    """해당 월의 기록을 한 번에 저장합니다. rows: [{business_name, total_sales, net_profit, memo}]
    총매출·순수익·메모가 모두 비어 있는 줄은 그 월 기록에서 지웁니다(빈 줄 정리).
    저장(추가·수정)한 줄 수를 돌려줍니다."""
    saved = 0
    connection = get_connection()
    try:
        for r in rows:
            name = (r.get("business_name") or "").strip()
            if not name:
                continue
            sales, profit = r.get("total_sales"), r.get("net_profit")
            memo = (r.get("memo") or "").strip() or None
            if sales is None and profit is None and not memo:
                connection.execute(
                    "DELETE FROM profit_records WHERE month = ? AND business_name = ?", (month, name)
                )
                continue
            connection.execute(
                """
                INSERT INTO profit_records (month, business_name, total_sales, net_profit, memo, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (month, business_name) DO UPDATE SET
                    total_sales = excluded.total_sales,
                    net_profit = excluded.net_profit,
                    memo = excluded.memo,
                    updated_at = excluded.updated_at
                """,
                (month, name, sales, profit, memo, _now()),
            )
            saved += 1
        connection.commit()
        return saved
    finally:
        connection.close()

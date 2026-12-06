# ==========================================================
# 데이터베이스 연결 및 초기화 (database.py)
# ----------------------------------------------------------
# SQLite는 별도 설치 없이 파이썬에 기본 포함된 "파일 하나짜리" 데이터베이스입니다.
# config.DB_PATH 에 지정된 파일(기본값: order_management.db)에 모든 데이터가 저장됩니다.
#
# 이 파일은 "연결을 얻는 함수"와 "테이블을 만드는 함수"만 담당합니다.
# 실제로 데이터를 넣고 빼는 코드는 repositories/ 폴더에서 담당합니다.
# ==========================================================

import re
import sqlite3
from datetime import datetime

import config


# ==========================================================
# PostgreSQL(Supabase) 호환 래퍼
# ----------------------------------------------------------
# 이 앱의 repositories/ 코드는 원래 SQLite에 맞춰 쓰여 있습니다
# (자리표시자로 물음표 '?' 사용, connection.execute(...) 바로 호출 등).
# PostgreSQL(psycopg2)은 자리표시자가 '%s'라서 문법이 조금 다릅니다.
# 그래서 아래 얇은 래퍼가 그 차이만 몰래 메꿔서, repositories 코드를
# 거의 그대로 두고도 PostgreSQL에서 똑같이 동작하게 해줍니다.
#   - '?'  -> '%s' 로 자동 변환
#   - '%'  -> '%%' 로 감싸서 psycopg2가 오해하지 않게 함 (LIKE 등 대비)
#   - connection.execute(sql, params) 를 sqlite와 똑같이 쓸 수 있게 함
# ==========================================================


def _to_pg_sql(sql: str) -> str:
    """SQLite식 SQL을 psycopg2가 이해하는 형태로 살짝 바꿔줍니다."""
    # SQLite 전용 함수 GROUP_CONCAT(x, 구분자) → PostgreSQL STRING_AGG(x, 구분자).
    #   (문자열을 구분자로 이어붙이는 집계함수. SQLite는 GROUP_CONCAT, PG는 STRING_AGG를 씀)
    #   이 변환은 PG 경로에서만 일어나므로 로컬 SQLite는 GROUP_CONCAT 그대로 동작합니다.
    sql = re.sub(r"\bGROUP_CONCAT\s*\(", "STRING_AGG(", sql, flags=re.IGNORECASE)
    # 먼저 진짜 '%' 문자를 '%%'로 감쌉니다(psycopg2는 %를 특수문자로 봅니다).
    # 그 다음 자리표시자 '?'를 psycopg2식 '%s'로 바꿉니다.
    return sql.replace("%", "%%").replace("?", "%s")


class _PostgresConnection:
    """psycopg2 연결을 sqlite3.Connection 처럼 쓸 수 있게 감싼 객체입니다."""

    def __init__(self, raw_connection, pool=None):
        self._conn = raw_connection
        self._pool = pool  # 커넥션 풀에서 빌려온 것이면, close 때 실제로 안 닫고 풀에 반납

    def execute(self, sql: str, params=()):
        """sqlite의 connection.execute 와 똑같이, 실행 후 커서를 돌려줍니다."""
        cursor = self._conn.cursor()
        # params를 항상 넘겨야 psycopg2가 '%%' 를 다시 '%' 로 되돌려줍니다.
        cursor.execute(_to_pg_sql(sql), params if params is not None else ())
        return cursor

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        # ★커넥션 풀에서 빌려온 연결이면 '실제로 닫지 않고' 풀에 되돌립니다(재사용).
        #   그래야 조회마다 클라우드에 새로 연결(핸드셰이크 ~0.5초)하는 렉이 없어집니다.
        if self._pool is not None:
            broken = bool(getattr(self._conn, "closed", 0))
            if not broken:
                try:
                    self._conn.rollback()  # 커밋 안 한 조회 트랜잭션 정리 후 반납
                except Exception:
                    broken = True
            try:
                self._pool.putconn(self._conn, close=broken)
                return
            except Exception:
                pass  # 반납 실패 시 아래에서 그냥 닫음
        try:
            self._conn.rollback()
        except Exception:
            pass
        self._conn.close()


_HYBRID_CURSOR = None


def _get_hybrid_cursor():
    """조회 결과 행을 sqlite3.Row 처럼 쓸 수 있는 psycopg2 커서를 만듭니다.
    ★중요: 앱 코드 곳곳이 row["컬럼명"](딕셔너리 방식)과 row[0](위치 방식)를 '둘 다' 씁니다.
      RealDictCursor는 딕셔너리 방식만 돼서 row[0]에서 KeyError가 났습니다(알람 계산 등).
      그래서 RealDictRow를 상속해 '정수 인덱스(row[0])'도 되게 확장합니다.
      (dict(row)·row["col"]·.keys()/.values() 등 기존 동작은 그대로 유지)"""
    global _HYBRID_CURSOR
    if _HYBRID_CURSOR is not None:
        return _HYBRID_CURSOR
    import psycopg2.extras

    class _HybridDictRow(psycopg2.extras.RealDictRow):
        def __getitem__(self, key):
            if isinstance(key, int):
                return list(self.values())[key]
            return psycopg2.extras.RealDictRow.__getitem__(self, key)

    class _HybridDictCursor(psycopg2.extras.RealDictCursor):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.row_factory = _HybridDictRow

    _HYBRID_CURSOR = _HybridDictCursor
    return _HYBRID_CURSOR


_PG_POOL = None
_PG_POOL_LOCK = None


def _get_pg_pool():
    """Supabase 연결을 '재사용'하는 커넥션 풀. 조회마다 새로 연결(핸드셰이크 ~0.5초)하지 않고
    이미 열린 연결을 빌려 써서 클라우드 렉을 크게 줄입니다. 수집·알람 등 여러 스레드가 동시에
    써도 안전하도록 ThreadedConnectionPool을 씁니다. TCP keepalive로 유휴 연결이 끊겨도
    빨리 감지·정리합니다."""
    global _PG_POOL, _PG_POOL_LOCK
    if _PG_POOL is not None:
        return _PG_POOL
    import threading
    if _PG_POOL_LOCK is None:
        _PG_POOL_LOCK = threading.Lock()
    with _PG_POOL_LOCK:
        if _PG_POOL is None:
            import psycopg2.pool
            # maxconn은 작게(무료 플랜 연결 수 한도). 1인 데스크톱 앱은 메인 + 수집/알람 스레드
            # 정도라 6이면 충분. 초과 요청 시 잠깐 기다렸다 재사용됩니다.
            # ★.env의 DATABASE_URL이 '트랜잭션 풀러(포트 6543)'면 동시연결 여유가 커서(수백)
            #   maxconn을 넉넉히 둡니다. '세션 풀러(5432)'면 한도가 작아(EMAXCONNSESSION)
            #   순간 초과 시 _pg_connect가 기다렸다 재시도합니다. 6543 권장.
            _PG_POOL = psycopg2.pool.ThreadedConnectionPool(
                1, 10,
                dsn=config.DATABASE_URL,
                cursor_factory=_get_hybrid_cursor(),
                connect_timeout=15,
                keepalives=1, keepalives_idle=30,
                keepalives_interval=10, keepalives_count=5,
            )
    return _PG_POOL


def _pg_connect() -> "_PostgresConnection":
    """Supabase PostgreSQL에 접속합니다(커넥션 풀에서 재사용).
    결과 행은 컬럼명(row["col"])·위치(row[0]) 둘 다 됩니다. close()하면 풀로 반납됩니다.
    ★풀이 순간적으로 가득 차면(동시 작업 많을 때) 바로 에러 내지 않고, 잠깐 기다렸다
      재시도합니다(다른 스레드가 연결을 반납할 시간을 줌). 그래도 안 되면 그때 에러."""
    import time
    import psycopg2
    import psycopg2.pool
    pool = _get_pg_pool()
    last_error = None
    for _attempt in range(25):  # 최대 약 6초 대기
        try:
            raw = pool.getconn()
            return _PostgresConnection(raw, pool=pool)
        except psycopg2.pool.PoolError as error:
            # 풀이 가득 참(동시 작업 많음) → 다른 스레드가 반납할 시간을 주고 재시도.
            last_error = error
            time.sleep(0.25)
        except psycopg2.OperationalError as error:
            # 일시적 연결 오류는 재시도합니다: 세션 한도 초과(EMAXCONNSESSION), 서버가 연결을
            # 끊음(무료 플랜이 쉬다 깨어나는 중 등), 타임아웃/일시 네트워크 등.
            # 단, 인증·DB 없음 같은 '영구 오류'는 재시도해도 소용없어 바로 올립니다.
            msg = str(error).lower()
            permanent = any(k in msg for k in ("authentication", "password", "does not exist"))
            if permanent:
                raise
            last_error = error
            time.sleep(0.4)
    raise last_error


def get_connection():
    """데이터베이스에 연결합니다.

    - .env에 DATABASE_URL이 있으면 Supabase PostgreSQL에 접속합니다.
    - 없으면 예전처럼 로컬 SQLite 파일(order_management.db)에 접속합니다.
    """
    if config.use_postgres():
        return _pg_connect()

    # timeout: 여러 수집 작업을 동시에(병렬로) 돌릴 때, 한 작업이 DB에 쓰는 동안
    # 다른 작업이 잠깐 기다렸다가 이어서 쓰도록 합니다 (안 그러면 "database is
    # locked" 오류가 납니다). 홈 화면의 "전체 한번에 새로고침"이 병렬로 돌기 때문에 필요합니다.
    connection = sqlite3.connect(config.DB_PATH, timeout=30)
    # 외래키(FK) 제약을 지키도록 설정합니다 (예: 존재하지 않는 order_id 참조 방지).
    connection.execute("PRAGMA foreign_keys = ON")
    # 조회 결과를 딕셔너리처럼 컬럼명으로 접근할 수 있게 해줍니다.
    connection.row_factory = sqlite3.Row
    return connection


# ----------------------------------------------------------
# 테이블 생성 SQL 모음
# ----------------------------------------------------------
CREATE_TABLE_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        market_name TEXT NOT NULL,           -- 마켓명 (예: 'coupang')
        market_order_id TEXT NOT NULL,       -- 마켓의 주문번호
        shipment_box_id TEXT,                -- 배송번호(묶음배송 단위 식별값)
        ordered_at TEXT,                     -- 주문일시
        market_status TEXT,                  -- 마켓 원본 상태
        work_status TEXT NOT NULL,           -- 내부 작업 상태 (models.py 참고)
        first_collected_at TEXT NOT NULL,    -- 최초 수집일시
        last_updated_at TEXT NOT NULL,       -- 마지막 갱신일시
        raw_response_json TEXT,              -- 원본 API 응답 중 필요한 최소 데이터
        shipping_fee INTEGER,                -- 배송비
        settlement_amount INTEGER,           -- 정산금 (실제 정산받는 금액)
        delivery_company_code TEXT,          -- 택배사 코드 (models.COURIER_CODES 참고, 우리가 등록한 값)
        invoice_number TEXT,                 -- 송장번호 (우리가 등록한 값)
        shipped_at TEXT,                     -- 송장 등록(발송 처리)한 일시
        market_account_id INTEGER REFERENCES market_accounts(id),  -- 어느 상점/계정의 주문인지
        orderer_name TEXT,                   -- 구매자 이름 (쿠팡 orderer.name)
        orderer_phone TEXT,                  -- 구매자 전화번호 (쿠팡 orderer.safeNumber)
        paid_at TEXT,                        -- 결제일시 (쿠팡 paidAt)
        remote_area INTEGER,                 -- 도서산간 여부 (쿠팡 remoteArea, 0 또는 1)
        market_delivery_company_name TEXT,   -- 쿠팡이 알려주는 택배사명 (우리가 등록 안 해도 쿠팡 Wing에서 직접 처리된 경우 참고용)
        market_invoice_number TEXT,          -- 쿠팡이 알려주는 송장번호 (위와 같은 이유)
        quickstar_order_no TEXT,             -- 퀵스타 배대지 신청번호 (접수 성공 시 받은 그룹번호)
        quickstar_invoice TEXT,              -- 퀵스타가 알려준 운송장번호
        quickstar_submitted_at TEXT,         -- 퀵스타에 접수한 일시
        cs_memo TEXT,                        -- 사용자가 직접 적는 고객 특이사항 메모
        UNIQUE (market_name, market_order_id, shipment_box_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        market_item_id TEXT,                 -- 상품주문 단위 식별값
        product_name TEXT,
        option_name TEXT,
        quantity INTEGER,
        sales_amount INTEGER,
        seller_product_code TEXT,            -- 판매자상품코드 (쿠팡 orderItems[].sellerProductId)
        seller_option_code TEXT,             -- 판매자옵션코드 (쿠팡 orderItems[].externalVendorSkuCode)
        delivery_charge_type_name TEXT,      -- 배송구분 (쿠팡 orderItems[].deliveryChargeTypeName)
        estimated_shipping_date TEXT         -- 발송예정일 (쿠팡 orderItems[].estimatedShippingDate)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shipping_information (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id) ON DELETE CASCADE,
        receiver_name TEXT,
        receiver_phone_raw TEXT,             -- 마켓이 준 원본 전화번호(안심번호일 수 있음)
        customs_phone TEXT,                  -- 실제 통관 검증에 사용한 전화번호
        pccc TEXT,                            -- 개인통관고유부호
        zip_code TEXT,
        address_basic TEXT,
        address_detail TEXT,
        validation_status TEXT,              -- models.py의 VALIDATION_STATUS_* 값
        last_validated_at TEXT,
        validation_message TEXT,
        validation_snapshot_hash TEXT,       -- 검증 당시 4개 값의 지문값 (재검증 필요 감지용)
        name_check_message TEXT,             -- 이름 항목만의 검사 결과 메시지 (문제 없으면 NULL)
        phone_check_message TEXT,            -- 전화번호 항목만의 검사 결과 메시지
        pccc_check_message TEXT,             -- 개인통관고유부호 항목만의 검사 결과 메시지
        zip_check_message TEXT               -- 우편번호 항목만의 검사 결과 메시지
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS customs_validations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        validated_at TEXT NOT NULL,
        validator_type TEXT NOT NULL,        -- LocalFormatValidator / MockCustomsValidator / UnipassCustomsValidator
        is_success INTEGER NOT NULL,         -- 0 또는 1
        status_code TEXT,
        message TEXT,
        retryable INTEGER                    -- 0 또는 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_status_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        changed_at TEXT NOT NULL,
        old_status TEXT,
        new_status TEXT NOT NULL,
        changed_by TEXT                      -- 'manual' 또는 'auto' 등
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS api_sync_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        synced_at TEXT NOT NULL,
        mode TEXT NOT NULL,                  -- 'mock' 또는 'real'
        period_from TEXT,
        period_to TEXT,
        fetched_count INTEGER DEFAULT 0,
        new_count INTEGER DEFAULT 0,
        updated_count INTEGER DEFAULT 0,
        error_count INTEGER DEFAULT 0,
        status TEXT,                         -- 'success' / 'partial' / 'fail'
        error_message TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    -- 사용자 정의 엑셀 양식 (샵마인 '엑셀양식설정'과 같은 방식). 컬럼 순서·제목·매핑값을
    -- 사용자가 직접 정하고, 그 양식으로 다운로드하면 그 형식대로 엑셀이 나옵니다.
    CREATE TABLE IF NOT EXISTS excel_templates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        columns_json TEXT NOT NULL,   -- [{"header": 컬럼제목, "value": 매핑값}, ...]
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    -- 상품 페이지 링크 캐시.
    -- 쿠팡 주문 데이터에는 상품 페이지 주소(productId)가 없고 vendorItemId만
    -- 있습니다. 올바른 상품 URL을 만들려면 productId/itemId가 필요해서, 상품조회
    -- API로 한 번 알아낸 값을 여기에 저장해 둡니다. (주문상품 표는 재수집 때마다
    -- 지워지므로, 여기 따로 보관해야 재수집 후에도 링크가 유지됩니다)
    CREATE TABLE IF NOT EXISTS product_link_cache (
        vendor_item_id TEXT PRIMARY KEY,     -- 주문상품 식별값 (order_items.market_item_id)
        product_id TEXT,                     -- 쿠팡 노출상품ID (URL 경로에 들어감)
        item_id TEXT,                        -- 쿠팡 아이템ID (URL 파라미터)
        resolved_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS market_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        market_name TEXT NOT NULL,            -- 사용자가 정한 상점/계정 이름 (예: '굿디얼')
        platform TEXT NOT NULL DEFAULT 'coupang',  -- 어느 플랫폼인지 ('coupang'/'naver'/'other')
        connection_type TEXT NOT NULL,       -- 'api' 또는 'login'
        -- connection_type='api' 일 때 쓰는 항목
        api_vendor_id TEXT,
        api_access_key TEXT,
        api_secret_key TEXT,
        -- connection_type='login' 일 때 쓰는 항목 (브라우저 자동화용)
        login_id TEXT,
        login_password TEXT,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        -- ★이름은 '플랫폼별로' 고유합니다. 같은 이름이라도 플랫폼이 다르면 등록 가능
        --   (예: 쿠팡 '굿디얼' + 네이버 '굿디얼'). 화면에 플랫폼이 같이 표시돼 구분됩니다.
        UNIQUE (platform, market_name)
    )
    """,
    """
    -- 취소요청/반품요청 (쿠팡 공식 API: returnRequests, cancelType=CANCEL/RETURN
    -- 둘 다 같은 API라서 표 하나에 claim_type으로 구분해서 저장합니다)
    CREATE TABLE IF NOT EXISTS claims (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        market_name TEXT NOT NULL,
        market_account_id INTEGER REFERENCES market_accounts(id),
        claim_type TEXT NOT NULL,            -- 'CANCEL' 또는 'RETURN'
        receipt_id TEXT NOT NULL,            -- 쿠팡 접수번호(receiptId)
        market_order_id TEXT,                -- 쿠팡 주문번호(orderId)
        receipt_status TEXT,                 -- 처리 상태 (쿠팡 receiptStatus)
        release_stop_status TEXT,            -- 출고중지 처리상태 (쿠팡 releaseStopStatus: 미처리/처리(출고중지)/비대상)
        reason_category1 TEXT,
        reason_category2 TEXT,
        reason_detail TEXT,
        requested_at TEXT,                   -- 접수일시 (쿠팡 createdAt)
        complete_confirm_type TEXT,
        complete_confirm_date TEXT,
        raw_response_json TEXT,
        first_collected_at TEXT NOT NULL,
        last_updated_at TEXT NOT NULL,
        UNIQUE (market_name, claim_type, receipt_id)
    )
    """,
    """
    -- 교환요청 (쿠팡 공식 API: exchangeRequests)
    CREATE TABLE IF NOT EXISTS exchange_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        market_name TEXT NOT NULL,
        market_account_id INTEGER REFERENCES market_accounts(id),
        exchange_id TEXT NOT NULL,           -- 쿠팡 교환접수번호
        market_order_id TEXT,
        status TEXT,
        requested_at TEXT,
        raw_response_json TEXT,
        first_collected_at TEXT NOT NULL,
        last_updated_at TEXT NOT NULL,
        UNIQUE (market_name, exchange_id)
    )
    """,
    """
    -- 상품문의 (쿠팡 공식 API: onlineInquiries - 구매자가 상품 페이지에서 남긴 질문)
    CREATE TABLE IF NOT EXISTS product_inquiries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        market_name TEXT NOT NULL,
        market_account_id INTEGER REFERENCES market_accounts(id),
        inquiry_id TEXT NOT NULL,
        market_item_id TEXT,                 -- 상품 ID (쿠팡 productId)
        content TEXT,
        inquiry_at TEXT,
        answered INTEGER,                    -- 0 또는 1 (답변 완료 여부)
        raw_response_json TEXT,
        first_collected_at TEXT NOT NULL,
        last_updated_at TEXT NOT NULL,
        UNIQUE (market_name, inquiry_id)
    )
    """,
    """
    -- 콜센터문의 (쿠팡 공식 API: callCenterInquiries - 고객센터로 들어온 문의)
    CREATE TABLE IF NOT EXISTS call_center_inquiries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        market_name TEXT NOT NULL,
        market_account_id INTEGER REFERENCES market_accounts(id),
        inquiry_id TEXT NOT NULL,
        market_order_id TEXT,
        inquiry_status TEXT,
        partner_counseling_status TEXT,
        content TEXT,
        buyer_phone TEXT,
        inquiry_at TEXT,
        raw_response_json TEXT,
        first_collected_at TEXT NOT NULL,
        last_updated_at TEXT NOT NULL,
        UNIQUE (market_name, inquiry_id)
    )
    """,
    """
    -- 문자 발송 이력(자동/수동). 자동 오류문구·관부가세 통보가 언제·어느 번호로·성공/실패했는지
    -- 눈으로 확인할 수 있게 남깁니다. (dedup 해시만으로는 이력을 알 수 없어서 별도 로그)
    CREATE TABLE IF NOT EXISTS sms_send_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER REFERENCES orders(id),
        market_order_id TEXT,
        phone TEXT,
        template_key TEXT,     -- customs_error / zipcode_error / customs_tax_notice / (수동)
        kind TEXT,             -- 'auto' 또는 'manual'
        success INTEGER,       -- 1 성공 / 0 실패
        error_message TEXT,    -- 실패 시 사유
        sent_at TEXT NOT NULL  -- 발송 시각(로컬)
    )
    """,
    """
    -- 반품 파손 '보상 신청' 상태 추적(로컬). 실제 신청은 쿠팡/CS에서 하고, 여기서는
    -- 어느 반품 건을 보상 신청했는지/완료했는지 체크리스트로 관리합니다.
    -- 반품 클레임(claims)의 receipt_id를 키로 씁니다. (쿠팡 재수집이 이 값을 건드리지 않게 별도 표)
    CREATE TABLE IF NOT EXISTS return_compensation (
        receipt_id TEXT PRIMARY KEY,   -- 반품 클레임 receipt_id
        market_order_id TEXT,
        status TEXT,                   -- '미신청' / '신청함' / '완료' / '해당없음'
        amount INTEGER,                -- 보상 요청/받은 금액(선택)
        memo TEXT,
        updated_at TEXT
    )
    """,
    """
    -- 매출정리용 원가·배송비(배대지에서 가져오는 두 값). 주문(order_id)별로 저장합니다.
    -- unit_price_cny = 배대지 신청서의 '단가(위안)'(=원가), shipping_cost = 배송비(원).
    -- 매입가(한화)·구매비용·순매출·마진율은 이 값 + 환율로 화면/엑셀에서 자동 계산합니다.
    CREATE TABLE IF NOT EXISTS order_cost (
        order_id INTEGER PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE,
        unit_price_cny REAL,           -- 단가(위안) = 원가
        shipping_cost INTEGER,         -- 배송비(원)
        updated_at TEXT
    )
    """,
    """
    -- 상품(판매자상품코드)별 타오바오 구매 링크. 한 상품에 여러 개(2~3개) 저장할 수 있습니다.
    -- 저장하면 그 상품의 모든 주문에서 바로 타오바오로 갈 수 있습니다.
    CREATE TABLE IF NOT EXISTS taobao_link (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        seller_product_code TEXT NOT NULL,     -- 판매자상품코드(같은 코드에 링크 여러 개 가능)
        product_name TEXT,                     -- 참고용 상품명(마지막 저장 시점)
        url TEXT NOT NULL,                     -- 타오바오/티몰 상품 URL
        label TEXT,                            -- 링크 구분용 이름(예: 1번, 저렴이, 예비) 선택
        memo TEXT,
        updated_at TEXT
    )
    """,
    """
    -- 사업자(상점)별 월 순수익 기록. 사장님이 매출정리 후 직접 입력합니다.
    -- 앱은 순수익률·월 합계·월별 누적만 계산합니다(값 자체는 입력값 그대로).
    CREATE TABLE IF NOT EXISTS profit_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT NOT NULL,                   -- 'YYYY-MM'
        business_name TEXT NOT NULL,           -- 사업자(상점) 이름
        total_sales INTEGER,                   -- 총매출(원)
        net_profit INTEGER,                    -- 순수익(원)
        memo TEXT,
        updated_at TEXT,
        UNIQUE (month, business_name)
    )
    """,
]



# ----------------------------------------------------------
# 나중에 새로 추가된 컬럼 목록 (기존에 만들어둔 데이터베이스 파일에도
# 자동으로 추가해주기 위한 목록입니다. 표에 처음부터 있던 컬럼은 여기에
# 넣지 않습니다 - CREATE TABLE 문에 이미 있으니까요)
# ----------------------------------------------------------
ADDITIONAL_COLUMNS = {
    "orders": [
        ("shipping_fee", "INTEGER"),
        ("settlement_amount", "INTEGER"),
        ("delivery_company_code", "TEXT"),
        ("invoice_number", "TEXT"),
        ("shipped_at", "TEXT"),
        ("market_account_id", "INTEGER"),
        ("orderer_name", "TEXT"),
        ("orderer_phone", "TEXT"),
        ("paid_at", "TEXT"),
        ("remote_area", "INTEGER"),
        ("market_delivery_company_name", "TEXT"),
        ("market_invoice_number", "TEXT"),
        ("quickstar_order_no", "TEXT"),
        ("quickstar_invoice", "TEXT"),
        ("quickstar_submitted_at", "TEXT"),
        ("cs_memo", "TEXT"),
        ("cs_memo_updated_at", "TEXT"),  # CS메모를 마지막으로 저장한 시각(메모 전용 날짜)
        ("cs_memo_done", "INTEGER"),     # CS메모 처리완료 여부(1=완료 → 목록에서 초록색)
        # 매출정리용 '배대지 매입가·배송비 캐시' — 한 번 조회한 GR의 값을 여기에 적어두면
        # 다음 매출정리 때 재조회(퀵스타 분당 10회 제한) 없이 바로 채웁니다. GR이 완전할 때
        # (단가+배송비 둘 다)만 저장합니다. (행이 안 늘어나고, 이미 있는 주문에 숫자만 더함)
        ("quickstar_cost_unit", "REAL"),        # 단가(CNY)
        ("quickstar_cost_ship", "INTEGER"),     # 배송비(원)
        ("quickstar_cost_recv_name", "TEXT"),   # 배대지 수취인명(대조 재확인용)
        ("quickstar_cost_recv_phone", "TEXT"),  # 배대지 수취인 전화(대조 재확인용)
        ("quickstar_cost_kinds", "INTEGER"),    # GR 상품 종류 수(의심 표시용)
        ("quickstar_cost_tcnt", "INTEGER"),     # 배대지 총수량(수량 불일치 의심용)
        ("quickstar_cost_at", "TEXT"),          # 이 캐시를 저장한 시각
    ],
    "order_items": [
        ("seller_product_code", "TEXT"),
        ("seller_option_code", "TEXT"),
        ("delivery_charge_type_name", "TEXT"),
        ("estimated_shipping_date", "TEXT"),
    ],
    "shipping_information": [
        ("name_check_message", "TEXT"),
        ("phone_check_message", "TEXT"),
        ("pccc_check_message", "TEXT"),
        ("zip_check_message", "TEXT"),
        # 통관번호/우편번호 오류 시 자동으로 오류문구(1·2번)를 보낸 뒤, 같은 정보(스냅샷
        # 해시)로 또 보내지 않도록 마지막으로 자동발송한 스냅샷 해시를 기록합니다.
        ("customs_error_sms_sent", "TEXT"),
        # 관부가세 결재통보가 감지돼 8번(관부가세 통보) 문구를 자동발송한 뒤, 같은 결재통보
        # (결재통보 처리일시)로 또 보내지 않도록 마지막으로 발송한 결재통보 시각을 기록합니다.
        ("customs_tax_sms_sent", "TEXT"),
    ],
    "market_accounts": [
        ("platform", "TEXT"),
        # 상품문의 답변을 등록할 때 쿠팡이 "누가 답변했는지"(replyBy)를 요구합니다.
        # 그 값이 판매자 WING 아이디입니다.
        ("wing_id", "TEXT"),
        # 테무 연동용 Access Token(App Key=api_access_key, App Secret=api_secret_key와 함께 3종 세트).
        ("api_access_token", "TEXT"),
    ],
    "product_inquiries": [
        # 문의가 어떤 상품/옵션에 대한 것인지 알아내기 위한 값들입니다.
        # (쿠팡 문의 응답에는 상품명이 없고 ID만 들어있어서, 이 ID로 우리
        #  주문 데이터에서 상품명/옵션을 찾아옵니다)
        ("seller_product_id", "TEXT"),      # 쿠팡 sellerProductId (판매자 상품 단위)
        ("vendor_item_id", "TEXT"),         # 쿠팡 vendorItemId (옵션 단위)
        ("order_ids", "TEXT"),              # 관련 주문번호들, 쉼표로 이어붙임
        # 답변 내용 (쿠팡에 이미 등록된 답변이거나, 우리가 등록한 답변)
        ("answer_content", "TEXT"),
        ("answered_at", "TEXT"),
    ],
    "product_link_cache": [
        # 상품문의 등에서 주문 없이도 상품명/옵션명을 보여주기 위해 캐시합니다.
        ("product_name", "TEXT"),
        ("item_name", "TEXT"),
    ],
    "claims": [
        # 쿠팡 출고중지 처리상태(releaseStopStatus). '미처리'면 아직 출고중지 요청이
        # 진행 중(판매자 액션 필요)입니다. receiptStatus가 이미 '완료'여도 이 값이
        # '미처리'면 Wing 출고중지관리에는 요청으로 남아 있습니다.
        ("release_stop_status", "TEXT"),
        # '환불/취소 알림'에서 판매자가 '확인함'으로 체크한 시각. 값이 있으면 알림 목록에서
        # 빠집니다(이미 발송/구매한 주문에 환불이 들어온 건을 놓치지 않도록 모아 보여주는 용도).
        ("refund_alert_checked_at", "TEXT"),
    ],
}


def _postgres_ddl_statements() -> list:
    """SQLite용 CREATE 문을 PostgreSQL용으로 살짝 바꾸고, 참조 순서를 정리합니다.

    - 'INTEGER PRIMARY KEY AUTOINCREMENT' 는 PostgreSQL에서 'SERIAL PRIMARY KEY'.
    - PostgreSQL은 외래키(FK)가 가리키는 표가 '먼저' 만들어져 있어야 하므로,
      다른 표들이 참조하는 market_accounts 와 orders 를 앞으로 당깁니다.
    """
    statements = [
        s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
        for s in CREATE_TABLE_STATEMENTS
    ]

    def order_key(statement: str) -> int:
        if "CREATE TABLE IF NOT EXISTS market_accounts" in statement:
            return 0  # 여러 표가 참조하므로 가장 먼저
        if "CREATE TABLE IF NOT EXISTS orders (" in statement:
            return 1  # order_items 등이 참조하므로 그 다음
        return 2

    # 파이썬 정렬은 안정 정렬이라, 나머지 표들은 원래 순서를 그대로 유지합니다.
    return sorted(statements, key=order_key)


def _existing_columns(connection, table_name: str) -> set:
    """해당 표에 이미 있는 컬럼 이름들을 돌려줍니다 (SQLite/PostgreSQL 공통)."""
    if config.use_postgres():
        rows = connection.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = ?
            """,
            (table_name,),
        ).fetchall()
        return {row["column_name"] for row in rows}
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table_name})")}


def _add_missing_columns(connection) -> None:
    """이미 만들어져 있던 표에, 나중에 새로 생긴 컬럼이 빠져있으면 추가해줍니다."""
    for table_name, columns in ADDITIONAL_COLUMNS.items():
        existing_columns = _existing_columns(connection, table_name)
        for column_name, column_type in columns:
            if column_name not in existing_columns:
                connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")


def _migrate_fix_instruct_back_to_ready(connection) -> None:
    """
    (2026-08 1회성 교정) 신규주문=결제완료(ACCEPT), 발송대기=상품준비중(INSTRUCT)이
    올바른 매핑입니다. 앞선 잘못된 시도로 '상품준비중(INSTRUCT)' 주문이 '신규주문'에
    잘못 들어간 것을, 원래 자리인 '발송대기'로 되돌립니다. 한 번만 수행합니다.

    (실제 결제완료 ACCEPT 주문과 다른 단계 주문은 건드리지 않습니다. 이후
    '수집하기'를 누르면 현재 ACCEPT 주문이 신규주문으로 다시 채워집니다.)
    """
    flag_key = "migrated_fix_instruct_ready_v3"
    row = connection.execute(
        "SELECT value FROM app_settings WHERE key = ?", (flag_key,)
    ).fetchone()
    if row is not None:
        return  # 이미 수행함

    connection.execute(
        "UPDATE orders SET work_status = ? WHERE work_status = ? AND market_status = ?",
        ("발송대기", "신규주문", "INSTRUCT"),
    )
    connection.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?)",
        (flag_key, datetime.now().isoformat(timespec="seconds")),
    )


def _migrate_taobao_link_multi(connection) -> None:
    """
    (2026-08 1회성) taobao_link을 '상품당 링크 1개'(seller_product_code PK) → '여러 개 가능'
    (id PK) 스키마로 바꿉니다. 옛 스키마(=id 컬럼 없음)면 기존 데이터를 새 표로 옮기고 교체합니다.
    """
    # PostgreSQL은 애초에 새 스키마(id PK)로 표를 만들므로 이 SQLite용 이관이 필요 없습니다.
    # (아래 PRAGMA/AUTOINCREMENT는 SQLite 전용 문법이라 Postgres에선 오류가 납니다.)
    if config.use_postgres():
        return
    cols = _existing_columns(connection, "taobao_link")
    if not cols or "id" in cols:
        return  # 테이블 없음(이미 새 스키마로 생성됨) 또는 이미 새 스키마

    # 옛 스키마 → 새 스키마로 데이터 이관 후 교체
    connection.execute("DROP TABLE IF EXISTS taobao_link_new")
    connection.execute(
        """
        CREATE TABLE taobao_link_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seller_product_code TEXT NOT NULL,
            product_name TEXT,
            url TEXT NOT NULL,
            label TEXT,
            memo TEXT,
            updated_at TEXT
        )
        """
    )
    connection.execute(
        """
        INSERT INTO taobao_link_new (seller_product_code, product_name, url, memo, updated_at)
        SELECT seller_product_code, product_name, url, memo, updated_at
        FROM taobao_link WHERE url IS NOT NULL AND url != ''
        """
    )
    connection.execute("DROP TABLE taobao_link")
    connection.execute("ALTER TABLE taobao_link_new RENAME TO taobao_link")


def _migrate_market_name_unique_per_platform(connection) -> None:
    """
    (2026-11) market_accounts.market_name 의 '전체 고유' 제약을 '(platform, market_name) 조합 고유'로
    바꿉니다. 같은 이름이라도 플랫폼이 다르면 등록 가능하게(예: 쿠팡 '굿디얼' + 네이버 '굿디얼').
    여러 번 실행해도 안전(idempotent)합니다.
    """
    if config.use_postgres():
        # 옛 '단일컬럼 UNIQUE'가 있을 때만 → 조합 UNIQUE로 교체합니다.
        #   (신규설치/이미 이관된 DB는 이 제약이 없어 그냥 넘어갑니다. 데이터가 호환되므로
        #    교체는 안전하게 성공합니다 - 예전엔 이름이 전체 고유였으니 (platform,이름)도 고유.)
        old = connection.execute(
            "SELECT 1 FROM pg_constraint WHERE conname = 'market_accounts_market_name_key'"
        ).fetchone()
        if old:
            connection.execute("ALTER TABLE market_accounts DROP CONSTRAINT market_accounts_market_name_key")
            connection.execute(
                "ALTER TABLE market_accounts ADD CONSTRAINT market_accounts_platform_name_key "
                "UNIQUE (platform, market_name)"
            )
        return

    # SQLite: 컬럼 단위 UNIQUE는 ALTER로 못 지우므로, 옛 제약이 있으면 표를 재생성해 옮깁니다.
    idx = connection.execute("PRAGMA index_list(market_accounts)").fetchall()
    has_name_unique = False
    for ix in idx:
        # ix: (seq, name, unique, origin, partial) - origin 'u'면 컬럼 UNIQUE에서 자동생성된 것
        name = ix[1] if not isinstance(ix, dict) else ix.get("name")
        info = connection.execute(f"PRAGMA index_info({name})").fetchall()
        colnames = [(r[2] if not isinstance(r, dict) else r.get("name")) for r in info]
        is_unique = (ix[2] if not isinstance(ix, dict) else ix.get("unique"))
        if is_unique and colnames == ["market_name"]:
            has_name_unique = True
    if not has_name_unique:
        return  # 이미 새 스키마이거나 표 없음
    connection.execute("DROP TABLE IF EXISTS market_accounts_new")
    connection.execute(
        """
        CREATE TABLE market_accounts_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            market_name TEXT NOT NULL,
            platform TEXT NOT NULL DEFAULT 'coupang',
            connection_type TEXT NOT NULL,
            api_vendor_id TEXT, api_access_key TEXT, api_secret_key TEXT,
            login_id TEXT, login_password TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            wing_id TEXT,
            UNIQUE (platform, market_name)
        )
        """
    )
    old_cols = _existing_columns(connection, "market_accounts")
    shared = [c for c in ["id", "market_name", "platform", "connection_type", "api_vendor_id",
                          "api_access_key", "api_secret_key", "login_id", "login_password",
                          "is_active", "created_at", "wing_id"] if c in old_cols]
    cols_csv = ", ".join(shared)
    connection.execute(f"INSERT INTO market_accounts_new ({cols_csv}) SELECT {cols_csv} FROM market_accounts")
    connection.execute("DROP TABLE market_accounts")
    connection.execute("ALTER TABLE market_accounts_new RENAME TO market_accounts")


def init_db() -> None:
    """필요한 테이블이 없으면 만듭니다. 이미 있으면 빠진 컬럼만 추가합니다."""
    statements = _postgres_ddl_statements() if config.use_postgres() else CREATE_TABLE_STATEMENTS
    connection = get_connection()
    try:
        for statement in statements:
            connection.execute(statement)
        _add_missing_columns(connection)
        _migrate_fix_instruct_back_to_ready(connection)
        _migrate_taobao_link_multi(connection)
        _migrate_market_name_unique_per_platform(connection)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_taobao_link_code ON taobao_link(seller_product_code)")
        # GR번호로 조회/캐시(매출정리 배대지 캐시, GR백필 등)가 전체 훑기 안 되게 색인.
        connection.execute("CREATE INDEX IF NOT EXISTS idx_orders_quickstar_order_no ON orders(quickstar_order_no)")
        connection.commit()
    finally:
        connection.close()


if __name__ == "__main__":
    # 이 파일을 직접 실행하면(예: python database.py) 테이블만 만들고 끝냅니다.
    init_db()
    print(f"데이터베이스 초기화 완료: {config.DB_PATH}")

# ==========================================================
# 설정 화면 (ui/settings.py)
# ----------------------------------------------------------
# .env의 기본 쿠팡 계정은 프로그램이 처음 켜질 때 자동으로 "마켓 연동 관리"
# 목록에도 등록됩니다 (market_repository.ensure_default_coupang_account).
# 그래서 상점을 여러 개 쓰시는 경우, 여기서 추가로 등록하시면 됩니다.
#
# 마켓마다 연동 방식이 다를 수 있어서 두 가지를 지원합니다.
#   - 공식 API : 쿠팡처럼 Access Key/Secret Key 같은 정식 API 키가 있는 경우
#   - 로그인(자동화) : 공식 API가 없어서 로그인 아이디/비밀번호로 판매자
#                      화면에 자동 로그인해서 데이터를 가져와야 하는 경우.
#                      (계정 정지 위험이 있고, 실제 자동화 코드는 마켓별로
#                       별도로 만들어야 합니다. 여기서는 등록만 합니다.)
#
# "플랫폼"은 실제로 어떤 연동 코드를 쓸지 구분하는 값입니다. 지금은 "쿠팡"만
# 실제로 동작합니다 - 다른 플랫폼은 등록은 되지만 수집 기능은 아직 없습니다.
#
# API 키/비밀번호는 기본적으로 가려서 보여주고, "API 키 전체 보기" 체크박스를
# 눌러야 실제 값이 보입니다 (전화번호/개인통관고유부호와 같은 방식).
# ==========================================================

import pandas as pd
import streamlit as st

import config
import models
from repositories import market_repository, settings_repository

DEFAULT_COURIER_SETTING_KEY = "default_courier_code"
DEFAULT_COURIER_FALLBACK = "CJGLS"  # CJ대한통운

# 콜센터문의(callCenterInquiries=고객센터문의) 수집 사용 여부.
# ★2026-09 실호출로 원인 확인·해결: 예전 500 오류는 쿠팡 서버 문제가 아니라 호출 조건
#   때문이었음. (① partnerCounselingStatus는 NONE·ANSWER·NO_ANSWER·TRANSFER만 유효—"ALL"은 거부,
#   ② 조회기간 최대 6일—넘으면 500) → coupang_client에서 상태별·6일단위로 조회하도록 고쳐 정상 동작.
#   그래서 기본값을 "켜짐"으로 둡니다.
CALL_CENTER_SYNC_SETTING_KEY = "collect_call_center_inquiries"
CALL_CENTER_SYNC_DEFAULT = "on"

# 주기 자동수집: 앱이 열려있는 동안 N분마다 '신규주문'을 백그라운드로 다시 수집합니다.
# ★왜 필요한가: 쿠팡은 수취인명·실전화·개인통관부호 같은 개인정보를 '주문 직후 잠깐'만
#   API로 주고(실측상 창이 하루 안팎) 그 뒤엔 빈 값으로 줍니다. 앱을 오래 꺼두면 그 창을
#   놓쳐서 새 주문의 PII가 처음부터 비게 됩니다. 자주 수집하면 창이 열려있을 때 잡아둡니다.
#   (한 번 받아둔 값은 order_repository의 COALESCE 가드로 이후 재수집에도 안 지워집니다.)
AUTO_COLLECT_ENABLED_KEY = "auto_collect_enabled"        # "on"/"off", 기본 on
AUTO_COLLECT_INTERVAL_KEY = "auto_collect_interval_min"   # 분
AUTO_COLLECT_INTERVAL_DEFAULT = 60                        # 1시간 (창이 하루 안팎이라 넉넉)
AUTO_COLLECT_INTERVAL_MIN = 10
AUTO_COLLECT_INTERVAL_MAX = 360


def get_default_courier_code() -> str:
    """송장 등록 화면에서 기본으로 선택해둘 택배사 코드를 돌려줍니다."""
    saved = settings_repository.get_setting(DEFAULT_COURIER_SETTING_KEY, DEFAULT_COURIER_FALLBACK)
    return saved if saved in models.COURIER_CODES else DEFAULT_COURIER_FALLBACK


def is_call_center_sync_enabled() -> bool:
    """콜센터문의를 수집할지 여부를 돌려줍니다. (기본: 수집 안 함)"""
    saved = settings_repository.get_setting(CALL_CENTER_SYNC_SETTING_KEY, CALL_CENTER_SYNC_DEFAULT)
    return saved == "on"


def is_auto_collect_enabled() -> bool:
    """앱이 열려있는 동안 주기적으로 신규주문을 자동수집할지 여부. (기본: 켜짐)"""
    saved = settings_repository.get_setting(AUTO_COLLECT_ENABLED_KEY, "on")
    return (saved or "on") != "off"


def get_auto_collect_interval_min() -> int:
    """자동수집 간격(분). 10~360분으로 보정. (기본 60분)"""
    try:
        v = int(settings_repository.get_setting(
            AUTO_COLLECT_INTERVAL_KEY, str(AUTO_COLLECT_INTERVAL_DEFAULT)))
    except (TypeError, ValueError):
        v = AUTO_COLLECT_INTERVAL_DEFAULT
    return max(AUTO_COLLECT_INTERVAL_MIN, min(AUTO_COLLECT_INTERVAL_MAX, v))


def _mask_secret(value: str) -> str:
    if not value:
        return "-"
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


def _secret_display(value: str, reveal: bool) -> str:
    if not value:
        return "미설정"
    return value if reveal else _mask_secret(value)


PLATFORM_LABELS = {
    market_repository.PLATFORM_COUPANG: "쿠팡",
    market_repository.PLATFORM_NAVER: "스스",
    market_repository.PLATFORM_TOSS: "토스",
    market_repository.PLATFORM_TEMU: "테무",
    market_repository.PLATFORM_OTHER: "기타(연동 코드 준비 중)",
}

# 라벨 → platform 코드 (등록 폼에서 선택한 라벨을 코드로 되돌릴 때)
PLATFORM_BY_LABEL = {label: code for code, label in PLATFORM_LABELS.items()}


def _render_market_detail(account: dict, reveal: bool) -> None:
    """
    표에서 상점/마켓 행을 하나 선택했을 때 보여줄 상세정보입니다.
    Access Key/Secret Key/로그인 비밀번호는 기본적으로 가려서 보여주고,
    "API 키 전체 보기" 체크박스를 눌러야 실제 값이 보입니다.
    """
    rows = [
        ("상점/마켓명", account["market_name"]),
        ("플랫폼", PLATFORM_LABELS.get(account["platform"], account["platform"])),
        ("연동방식", "공식 API" if account["connection_type"] == "api" else "로그인(자동화)"),
        ("등록일", account["created_at"]),
        ("사용 여부", "사용 중" if account["is_active"] else "사용 안 함"),
        ("WING 아이디", account.get("wing_id") or "-"),
    ]

    if account["connection_type"] == "api":
        if account["platform"] == market_repository.PLATFORM_NAVER:
            rows += [
                ("애플리케이션 ID (client_id)", account["api_access_key"] or "-"),
                ("애플리케이션 시크릿", _secret_display(account["api_secret_key"], reveal)),
            ]
        elif account["platform"] == market_repository.PLATFORM_TOSS:
            rows += [
                ("Access Key", _secret_display(account["api_access_key"], reveal)),
                ("Secret Key", _secret_display(account["api_secret_key"], reveal)),
            ]
        elif account["platform"] == market_repository.PLATFORM_TEMU:
            rows += [
                ("App Key", _secret_display(account["api_access_key"], reveal)),
                ("App Secret", _secret_display(account["api_secret_key"], reveal)),
                ("Access Token", _secret_display(account.get("api_access_token"), reveal)),
            ]
        else:
            rows += [
                ("업체코드 / Vendor ID", account["api_vendor_id"] or "-"),
                ("Access Key", _secret_display(account["api_access_key"], reveal)),
                ("Secret Key", _secret_display(account["api_secret_key"], reveal)),
            ]
    else:
        rows += [
            ("로그인 아이디", account["login_id"] or "-"),
            ("로그인 비밀번호", _secret_display(account["login_password"], reveal)),
        ]

    st.markdown("**상점/마켓 상세정보**")
    detail_df = pd.DataFrame(rows, columns=["항목", "값"]).set_index("항목")
    st.table(detail_df)

    # 상품문의에 답변을 등록하려면 쿠팡이 답변자 WING 아이디(replyBy)를 필수로
    # 요구합니다. 비밀번호가 아니라 아이디만 필요합니다.
    if account["platform"] == market_repository.PLATFORM_COUPANG:
        wing_id = st.text_input(
            "WING 아이디",
            value=account.get("wing_id") or "",
            key=f"wing_id_{account['id']}",
            help=(
                "쿠팡 판매자센터(WING) 로그인 아이디입니다. 상품문의에 답변을 등록할 때 "
                "쿠팡이 '누가 답변했는지'를 필수로 요구해서 필요합니다. 비밀번호는 필요 없습니다.\n\n"
                "정확한 아이디를 모르시면 비워두셔도 됩니다. 그 경우 위 업체코드로 답변이 "
                "등록됩니다(쿠팡이 업체코드도 답변자 값으로 받아줍니다)."
            ),
        )
        if st.button("WING 아이디 저장", key=f"save_wing_id_{account['id']}"):
            market_repository.set_wing_id(account["id"], wing_id)
            st.success(f"'{account['market_name']}' 상점의 WING 아이디를 저장했습니다.")
            st.rerun()

    # 네이버 스마트스토어(커머스API): 키가 맞는지 '연결 테스트'로 토큰만 받아봅니다.
    if account["platform"] == market_repository.PLATFORM_NAVER:
        st.caption(
            "아래 '연결 테스트'는 저장된 애플리케이션 ID·시크릿으로 토큰만 발급받아 "
            "연결이 되는지만 확인합니다(주문을 바꾸지 않습니다)."
        )
        if st.button("네이버 연결 테스트", key=f"naver_test_{account['id']}"):
            from integrations import naver_client

            try:
                info = naver_client.check_connection(
                    account.get("api_access_key") or "", account.get("api_secret_key") or ""
                )
                st.success(
                    f"✅ 연결 성공! '{account['market_name']}' 커머스API 정상입니다. "
                    f"(토큰 유효 약 {info['expires_in'] // 60}분)"
                )
            except naver_client.NaverCommerceError as error:
                st.error(f"연결 실패: {error}")
            except Exception as error:  # noqa: BLE001
                st.error(f"연결 테스트 중 오류: {error}")

    # 토스쇼핑: 토큰 발급 + 오늘자 주문 1건 조회로 키·등록 IP를 확인합니다(읽기 전용).
    if account["platform"] == market_repository.PLATFORM_TOSS:
        st.caption(
            "아래 '연결 테스트'는 토큰을 받고 오늘자 주문 조회를 한 번 해서 키와 **등록 IP**가 맞는지만 "
            "확인합니다(주문을 바꾸지 않습니다). 토스는 키 발급 때 등록한 공인 IP에서만 호출됩니다 — "
            "여러 PC에서 쓰면 PC마다 IP를 등록해야 합니다."
        )
        _tc = st.columns(2)
        with _tc[0]:
            if st.button("토스 연결 테스트", key=f"toss_test_{account['id']}", width="stretch"):
                from integrations import toss_client

                try:
                    info = toss_client.check_connection(
                        account.get("api_access_key") or "", account.get("api_secret_key") or ""
                    )
                    st.success(
                        f"✅ 연결 성공! '{account['market_name']}' 토스쇼핑 API와 주문 조회가 정상입니다. "
                        f"(토큰 유효 약 {max(info['expires_in'] // 60, 1)}분 — 만료 전까지 재사용됩니다)"
                    )
                except toss_client.TossError as error:
                    st.error(f"연결 실패: {error}")
                except Exception as error:  # noqa: BLE001
                    st.error(f"연결 테스트 중 오류: {error}")
        with _tc[1]:
            if st.button("이 PC 공인 IP 확인", key=f"toss_ip_{account['id']}", width="stretch",
                         help="토스 파트너스에 등록할 IP를 확인합니다(IP 확인 사이트 api.ipify.org에 접속)."):
                try:
                    import requests

                    _ip = requests.get("https://api.ipify.org", timeout=6).text.strip()
                    st.info(f"이 PC의 공인 IP: **{_ip}** — 토스쇼핑 파트너스 키 설정의 허용 IP에 등록돼 있어야 합니다.")
                except Exception as error:  # noqa: BLE001
                    st.error(f"IP를 확인하지 못했습니다: {error}")

    # 테무: 이 토큰의 권한 목록을 조회해 연결과 주문 관련 API 이름을 확인합니다(읽기 전용).
    if account["platform"] == market_repository.PLATFORM_TEMU:
        st.caption(
            "아래 '연결 테스트'는 이 토큰에 열려 있는 API 권한 목록만 조회합니다(아무것도 바꾸지 않습니다). "
            "그중 주문 관련 항목을 보여드립니다."
        )
        if st.button("테무 연결 테스트", key=f"temu_test_{account['id']}"):
            from integrations import temu_client

            try:
                info = temu_client.check_connection(
                    account.get("api_access_key") or "", account.get("api_secret_key") or "",
                    account.get("api_access_token") or "",
                )
                st.success(f"✅ 연결 성공! '{account['market_name']}' 테무 API 정상입니다. (권한 {info['scope_count']}개)")
                if info["order_scopes"]:
                    st.markdown("**주문·배송 관련 권한**")
                    st.code("\n".join(info["order_scopes"]))
                else:
                    st.warning("주문·배송 관련 권한이 이 토큰에 보이지 않습니다. 테무 셀러센터에서 앱 권한을 확인하세요.")
                with st.expander(f"전체 권한 목록 ({info['scope_count']}개)"):
                    st.code("\n".join(info["all_scopes"]))
            except temu_client.TemuError as error:
                st.error(f"연결 실패: {error}")
            except Exception as error:  # noqa: BLE001
                st.error(f"연결 테스트 중 오류: {error}")

    _render_credentials_editor(account)


# 플랫폼별 수정 가능한 칸: (DB 컬럼, 화면 라벨, 비밀값 여부)
_EDITABLE_FIELDS = {
    market_repository.PLATFORM_TOSS: [
        ("api_access_key", "Access Key", False), ("api_secret_key", "Secret Key", True)],
    market_repository.PLATFORM_TEMU: [
        ("api_access_key", "App Key", False), ("api_secret_key", "App Secret", True),
        ("api_access_token", "Access Token", True)],
    market_repository.PLATFORM_NAVER: [
        ("api_access_key", "애플리케이션 ID (client_id)", False),
        ("api_secret_key", "애플리케이션 시크릿 (secret)", True)],
    market_repository.PLATFORM_COUPANG: [
        ("api_vendor_id", "업체코드 / Vendor ID", False), ("api_access_key", "Access Key", False),
        ("api_secret_key", "Secret Key", True)],
}


def _render_credentials_editor(account: dict) -> None:
    """선택한 계정의 연동 정보(키·토큰)를 수정합니다. 비운 칸은 기존 값을 그대로 유지합니다.
    (예: Secret Key 칸에 Access Key를 잘못 붙여넣었을 때 삭제·재등록 없이 값만 교체)"""
    if account["connection_type"] == "api":
        fields = _EDITABLE_FIELDS.get(account["platform"]) or [
            ("api_vendor_id", "업체코드 / Vendor ID", False), ("api_access_key", "Access Key", False),
            ("api_secret_key", "Secret Key", True)]
    else:
        fields = [("login_id", "로그인 아이디", False), ("login_password", "로그인 비밀번호", True)]

    with st.expander("✏️ 연동 정보 수정 (비워 둔 칸은 그대로 유지)"):
        st.caption(
            "바꿀 값만 입력하세요. 비워 둔 칸은 지금 저장된 값이 유지됩니다. "
            "키는 **복사 버튼으로 복사해서 붙여넣기** 하는 것을 권합니다."
        )
        with st.form(f"edit_cred_form_{account['id']}", clear_on_submit=True):
            new_values = {}
            for column, label, secret in fields:
                new_values[column] = st.text_input(
                    label, type="password" if secret else "default",
                    key=f"edit_cred_{account['id']}_{column}",
                )
            if st.form_submit_button("수정 저장"):
                access = new_values.get("api_access_key", "").strip() or (account.get("api_access_key") or "")
                secret = new_values.get("api_secret_key", "").strip() or (account.get("api_secret_key") or "")
                if account["connection_type"] == "api" and access and secret and access == secret:
                    st.error(
                        "Access Key(또는 ID)와 Secret Key가 같은 값입니다. 둘 중 하나를 잘못 붙여넣은 것 같아 "
                        "저장하지 않았습니다. 각 칸에 맞는 값을 확인해 주세요."
                    )
                else:
                    changed = market_repository.update_market_credentials(account["id"], **new_values)
                    if changed:
                        st.success(f"'{account['market_name']}' 연동 정보 {changed}건을 수정했습니다. 연결 테스트를 눌러 확인하세요.")
                        st.rerun()
                    else:
                        st.info("바뀐 값이 없습니다. 수정할 칸에 값을 입력해 주세요.")


def _render_market_management() -> None:
    st.subheader("마켓 연동 관리")
    st.caption(
        "여러 상점(쿠팡 계정)이나 다른 마켓을 등록할 수 있습니다. "
        ".env의 기본 쿠팡 계정도 자동으로 이 목록에 포함되어 있습니다."
    )

    accounts = market_repository.list_market_accounts()

    if accounts:
        rows = [
            {
                "상점/마켓명": acc["market_name"],
                "플랫폼": PLATFORM_LABELS.get(acc["platform"], acc["platform"]),
                "연동방식": "공식 API" if acc["connection_type"] == "api" else "로그인(자동화)",
                "등록일": acc["created_at"],
            }
            for acc in accounts
        ]
        st.caption("행을 클릭하면 아래에 해당 상점/마켓의 연동 정보가 나타납니다.")
        event = st.dataframe(
            pd.DataFrame(rows),
            hide_index=True,
            width="stretch",
            on_select="rerun",
            selection_mode="single-row",
            key="market_accounts_table",
        )

        selected_rows = event.selection.rows
        if selected_rows:
            reveal = st.checkbox("API 키 전체 보기", key="market_detail_reveal")
            _render_market_detail(accounts[selected_rows[0]], reveal)

        delete_target = st.selectbox(
            "삭제할 상점/마켓",
            options=[None] + [acc["id"] for acc in accounts],
            format_func=lambda x: "선택 안 함" if x is None else next(
                acc["market_name"] for acc in accounts if acc["id"] == x
            ),
        )
        if delete_target is not None and st.button("선택한 상점/마켓 삭제"):
            market_repository.deactivate_market_account(delete_target)
            st.success("삭제했습니다.")
            st.rerun()
    else:
        st.caption("등록된 상점/마켓이 없습니다.")

    st.markdown("**새 상점/마켓 추가**")
    # ★플랫폼·연동방식 선택은 폼 '밖'에 둡니다: st.form 안의 위젯은 값을 바꿔도 '추가'를 누르기
    #   전까지 화면이 다시 안 그려져서, 플랫폼을 바꿔도 입력칸이 안 바뀌는 문제가 있습니다.
    #   밖에 두면 선택 즉시 맞는 입력칸(네이버=애플리케이션 ID/시크릿)이 나타납니다.
    platform_label = st.selectbox(
        "플랫폼", options=list(PLATFORM_LABELS.values()), key="add_market_platform"
    )
    platform = PLATFORM_BY_LABEL.get(platform_label, market_repository.PLATFORM_OTHER)
    is_naver = platform == market_repository.PLATFORM_NAVER
    is_toss = platform == market_repository.PLATFORM_TOSS
    is_temu = platform == market_repository.PLATFORM_TEMU

    # 네이버·토스·테무는 공식 API만 지원 → 연동 방식 선택을 숨기고 공식 API로 고정
    if is_naver or is_toss or is_temu:
        connection_type_label = "공식 API"
    else:
        connection_type_label = st.radio(
            "연동 방식", ["공식 API", "로그인(자동화)"], horizontal=True, key="add_market_conn"
        )

    with st.form("add_market_form", clear_on_submit=True):
        market_name = st.text_input("상점/마켓명", placeholder="예: 굿디얼2호점")

        vendor_id = access_key = secret_key = access_token = None
        login_id = login_password = None

        if is_toss:
            st.caption(
                "토스쇼핑 파트너스 > 가맹점·계정 관리 > 자체 개발 > '키 발급'에서 받은 **Access Key**와 "
                "**Secret Key**를 넣어주세요. 키 발급 때 이 PC의 **공인 IP**를 등록해야 호출됩니다."
            )
            access_key = st.text_input("Access Key")
            secret_key = st.text_input("Secret Key", type="password")
        elif is_temu:
            st.caption("테무 셀러센터에서 받은 **App Key / App Secret / Access Token** 3가지를 넣어주세요.")
            access_key = st.text_input("App Key")
            secret_key = st.text_input("App Secret", type="password")
            access_token = st.text_input("Access Token", type="password")
        elif is_naver:
            # 네이버 커머스API: 애플리케이션 ID(client_id) + 시크릿(secret)
            #   저장은 쿠팡과 같은 칸 재사용: access_key=client_id, secret_key=secret
            st.caption(
                "커머스API센터(apicenter.commerce.naver.com)에서 애플리케이션 등록 후 받은 "
                "**애플리케이션 ID**와 **시크릿**을 넣어주세요. 시크릿은 저장만 되고 화면엔 가려집니다."
            )
            access_key = st.text_input("애플리케이션 ID (client_id)")
            secret_key = st.text_input("애플리케이션 시크릿 (secret)", type="password",
                                       help="$2a$ / $2b$ 로 시작하는 값입니다. 처음부터 끝까지 그대로 복사하세요.")
        elif connection_type_label == "공식 API":
            vendor_id = st.text_input("업체코드 / Vendor ID")
            access_key = st.text_input("Access Key")
            secret_key = st.text_input("Secret Key", type="password")
            if platform != market_repository.PLATFORM_COUPANG:
                st.info("쿠팡이 아닌 플랫폼은 공식 API 방식이라도 아직 실제 연동 코드가 없습니다. 등록만 됩니다.")
        else:
            st.warning(
                "로그인 자동화 방식은 계정 정지·약관 위반 위험이 있고, "
                "실제 자동화 코드는 아직 만들지 않았습니다. 지금은 정보만 등록해두고, "
                "해당 마켓의 로그인 화면·주문목록 화면 구조를 확인한 뒤 연동 코드를 따로 붙일 예정입니다."
            )
            login_id = st.text_input("로그인 아이디")
            login_password = st.text_input("로그인 비밀번호", type="password")

        submitted = st.form_submit_button("추가")
        if submitted:
            if not market_name.strip():
                st.error("상점/마켓명을 입력해주세요.")
            elif (connection_type_label == "공식 API" and access_key and secret_key
                  and access_key.strip() == secret_key.strip()):
                st.error(
                    "Access Key(또는 ID)와 Secret Key가 같은 값입니다. 둘 중 하나를 잘못 붙여넣은 것 같아 "
                    "추가하지 않았습니다. 각 칸에 맞는 값을 확인해 주세요."
                )
            else:
                try:
                    market_repository.create_market_account(
                        market_name=market_name.strip(),
                        connection_type="api" if connection_type_label == "공식 API" else "login",
                        platform=platform,
                        api_vendor_id=vendor_id or None,
                        api_access_key=access_key or None,
                        api_secret_key=secret_key or None,
                        login_id=login_id or None,
                        login_password=login_password or None,
                        api_access_token=access_token or None,
                    )
                except market_repository.DuplicateMarketNameError as error:
                    st.error(str(error))
                else:
                    st.success(f"'{market_name}'이(가) 추가되었습니다.")
                    st.rerun()


def _render_shipping_settings() -> None:
    st.subheader("발송 설정")

    current_default = get_default_courier_code()
    courier_options = list(models.COURIER_CODES.keys())

    selected = st.selectbox(
        "기본 택배사",
        options=courier_options,
        index=courier_options.index(current_default),
        format_func=lambda code: f"{models.COURIER_CODES[code]} ({code})",
        key="settings_default_courier",
        help="발송대기 화면에서 송장 등록 폼을 열면 이 택배사가 기본으로 선택되어 있습니다.",
    )

    if st.button("기본 택배사로 저장", key="settings_save_default_courier"):
        settings_repository.set_setting(DEFAULT_COURIER_SETTING_KEY, selected)
        st.success(f"기본 택배사를 '{models.COURIER_CODES[selected]}'(으)로 저장했습니다.")
        st.rerun()


def _render_collection_settings() -> None:
    st.subheader("수집 설정")

    enabled = st.checkbox(
        "고객센터문의(콜센터문의)도 함께 수집하기",
        value=is_call_center_sync_enabled(),
        key="settings_call_center_sync",
        help=(
            "쿠팡 고객센터문의(콜센터문의)를 CS문의 목록에 함께 수집합니다. "
            "예전 500 오류는 호출 조건 문제였고(상태값·조회기간), 지금은 고쳐져 정상 동작합니다. "
            "기본값은 켜짐입니다."
        ),
    )

    if not enabled:
        st.caption(
            "지금은 고객센터문의를 건너뜁니다. 상품문의는 정상 수집됩니다. "
            "고객센터문의도 받으려면 위 체크 후 저장하세요."
        )

    if st.button("수집 설정 저장", key="settings_save_collection"):
        settings_repository.set_setting(
            CALL_CENTER_SYNC_SETTING_KEY, "on" if enabled else "off"
        )
        st.success("수집 설정을 저장했습니다." if enabled else "콜센터문의 수집을 껐습니다.")
        st.rerun()

    st.markdown("---")
    st.markdown("**신규주문 자동수집 (개인정보 보존용)**")
    st.caption(
        "쿠팡은 수취인명·실전화·개인통관부호 같은 개인정보를 **주문 직후 잠깐(하루 안팎)만** 주고 "
        "이후엔 빈 값으로 줍니다. 앱을 켜둔 동안 자주 수집하면 그 창이 열려있을 때 받아둡니다. "
        "(한 번 받아둔 값은 이후 재수집에도 안 지워집니다.)"
    )
    auto_on = st.checkbox(
        "앱을 켜둔 동안 신규주문 자동수집",
        value=is_auto_collect_enabled(),
        key="settings_auto_collect_on",
    )
    auto_min = st.number_input(
        "수집 간격(분)",
        min_value=AUTO_COLLECT_INTERVAL_MIN,
        max_value=AUTO_COLLECT_INTERVAL_MAX,
        value=get_auto_collect_interval_min(),
        step=10,
        key="settings_auto_collect_min",
        help="기본 60분(1시간). 쿠팡 개인정보 창이 하루 안팎이라 1시간이면 넉넉합니다.",
        disabled=not auto_on,
    )
    if st.button("자동수집 설정 저장", key="settings_save_autocollect"):
        settings_repository.set_setting(AUTO_COLLECT_ENABLED_KEY, "on" if auto_on else "off")
        settings_repository.set_setting(AUTO_COLLECT_INTERVAL_KEY, str(int(auto_min)))
        if auto_on:
            st.success(f"{int(auto_min)}분마다 신규주문을 자동수집합니다. (앱을 켜두세요)")
        else:
            st.success("자동수집을 껐습니다.")
        st.rerun()


def _render_alarm_settings() -> None:
    from services import alarm_service

    st.subheader("알람 설정")
    st.caption(
        "새 신규주문·취소요청·반품요청·CS문의가 들어오면 화면 맨 위에 배너와 알림음으로 "
        "알려줍니다. 프로그램(서버)이 켜져 있는 동안 아래 주기마다 쿠팡을 자동으로 확인합니다."
    )

    enabled = st.checkbox("알람 사용", value=alarm_service.is_enabled(), key="alarm_enabled_cb")
    sound = st.checkbox(
        "알림음 켜기 (앱 화면)", value=alarm_service.is_sound_enabled(), key="alarm_sound_cb",
        help="브라우저 정책상 앱을 한 번 클릭한 뒤부터 소리가 납니다.",
    )
    win_toast = st.checkbox(
        "윈도우 데스크톱 알림 (오른쪽 아래 팝업, 샵마인처럼)",
        value=alarm_service.is_win_toast_enabled(), key="alarm_win_toast_cb",
        help="주문관리 창을 최소화하거나 다른 창을 보고 있어도, 새 건이 들어오면 화면 "
             "오른쪽 아래에 윈도우 알림이 뜹니다. (프로그램이 켜져 있어야 합니다)",
    )
    if st.button("🔔 테스트 알림 보내기", key="alarm_test_toast"):
        alarm_service.notify_windows_toast("주문관리 알림 테스트", "이 알림이 오른쪽 아래에 뜨면 정상입니다")
        st.info("윈도우 오른쪽 아래를 확인해보세요. (안 뜨면 윈도우 '집중 지원/알림' 설정이 꺼져 있는지 확인)")
    interval_min = st.number_input(
        "자동 확인 주기(분)", min_value=1, max_value=60,
        value=max(1, alarm_service.get_poll_interval() // 60), step=1, key="alarm_interval_cb",
        help="너무 짧게 하면 쿠팡 API 호출이 잦아집니다. 기본 5분 권장.",
    )

    last_poll = alarm_service.get_last_poll_at()
    if last_poll:
        st.caption(f"마지막 자동 확인: {last_poll}")

    if st.button("알람 설정 저장", key="alarm_settings_save"):
        alarm_service.set_enabled(enabled)
        alarm_service.set_sound_enabled(sound)
        alarm_service.set_win_toast_enabled(win_toast)
        alarm_service.set_poll_interval(int(interval_min) * 60)
        st.success("알람 설정을 저장했습니다.")
        st.rerun()


def render_general() -> None:
    """설정 · 일반 (실행 모드 / 기본 계정 키 / 발송·수집 설정 / 알람 / DB)."""
    st.header("설정 · 일반")

    st.subheader("실행 모드")
    st.write(f"현재 모드: **{config.APP_MODE}** ({'가상 데이터' if config.is_mock_mode() else '실제 쿠팡 API'})")

    env_reveal = st.checkbox("API 키 전체 보기", key="env_detail_reveal")

    st.subheader("쿠팡 기본 계정 (.env)")
    st.write(f"판매자(Vendor) ID: {config.COUPANG_VENDOR_ID or '미설정'}")
    st.write(f"Access Key: {_secret_display(config.COUPANG_ACCESS_KEY, env_reveal)}")
    st.write(f"Secret Key: {_secret_display(config.COUPANG_SECRET_KEY, env_reveal)}")

    st.subheader("관세청 유니패스 연동 정보")
    st.write(f"인증키: {_secret_display(config.UNIPASS_API_KEY, env_reveal)}")

    st.caption("위 값들을 바꾸려면 .env 파일을 수정한 뒤 프로그램을 다시 실행하세요.")

    st.divider()
    _render_shipping_settings()

    st.divider()
    _render_collection_settings()

    st.divider()
    _render_alarm_settings()

    st.divider()
    st.subheader("데이터베이스")
    if config.use_postgres():
        st.write("연결: **클라우드(Supabase/PostgreSQL)** — 여러 PC 공용")
    else:
        st.write(f"연결: 로컬 SQLite 파일 — {config.DB_PATH}")

    _render_backup_settings()


def _render_backup_settings() -> None:
    """자동/수동 DB 백업 UI. 클라우드 전체를 로컬 SQLite 파일로 저장합니다."""
    from services import backup_service

    st.subheader("데이터 백업")
    last = backup_service.last_backup_date()
    st.caption(
        "하루 한 번(앱 첫 실행 시) 전체 데이터를 로컬 SQLite 파일로 자동 백업합니다. "
        f"저장 위치: `{backup_service.backups_dir()}` · 최근 14개 보관. "
        f"마지막 백업일: **{last or '아직 없음'}**"
    )
    if st.button("💾 지금 백업하기", key="backup_now", type="primary",
                 help="클라우드 전체를 지금 즉시 로컬 파일로 저장합니다(수초 소요)."):
        with st.spinner("백업 중… (전체 데이터를 로컬로 복사합니다)"):
            try:
                path = backup_service.run_backup_now()
                st.success(f"✅ 백업 완료: {path}")
            except Exception as error:  # noqa: BLE001
                st.error(f"백업 실패: {error}")

    items = backup_service.list_backups()
    if items:
        import pandas as pd

        df = pd.DataFrame([{
            "파일": it["name"],
            "크기(MB)": round(it["size"] / 1024 / 1024, 1),
            "만든 시각": it["mtime"].strftime("%Y-%m-%d %H:%M"),
        } for it in items])
        st.dataframe(df, width="stretch", hide_index=True)


def render_shop_accounts() -> None:
    """설정 · 쇼핑몰 계정 연동 (마켓 계정 등록/관리)."""
    st.header("설정 · 쇼핑몰 계정 연동")
    _render_market_management()


def render() -> None:
    """예전 호환용 - '설정'을 통째로 부르면 일반 설정을 보여줍니다."""
    render_general()

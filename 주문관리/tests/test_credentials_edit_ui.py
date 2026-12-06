# 계정 연동 정보 수정 화면 점검(임시 SQLite·가짜 값만 사용, 운영 DB 미사용)
# 실행:  .venvScriptspython.exe tests	est_credentials_edit_ui.py
import os, sys, tempfile
tmp = tempfile.NamedTemporaryFile(prefix="edit_test_", suffix=".db", delete=False); tmp.close()
os.environ["DATABASE_URL"] = ""; os.environ["DB_PATH"] = tmp.name
ROOT = r"C:\Users\User\Desktop\해외구매대행\주문관리"
sys.path.insert(0, ROOT); os.chdir(ROOT)
import config
config.DATABASE_URL = ""; config.DB_PATH = tmp.name
assert not config.use_postgres()
import database; database.init_db()
from repositories import market_repository as mr
from streamlit.testing.v1 import AppTest

# 사고 재현: Secret 칸에 Access Key와 같은 값이 들어간 토스 계정
aid = mr.create_market_account("구헤드", "api", platform="toss", api_access_key="ACCESSKEY0001", api_secret_key="ACCESSKEY0001")
tid = mr.create_market_account("테무", "api", platform="temu", api_access_key="AK", api_secret_key="SK", api_access_token="TOK")

def run_detail(account_id):
    code = f'''
import os, sys
os.environ["DATABASE_URL"] = ""; os.environ["DB_PATH"] = r"{tmp.name}"
sys.path.insert(0, r"{ROOT}"); os.chdir(r"{ROOT}")
import config
config.DATABASE_URL = ""; config.DB_PATH = r"{tmp.name}"
from repositories import market_repository
from ui import settings
settings._render_market_detail(market_repository.get_market_account({account_id}), False)
'''
    at = AppTest.from_string(code, default_timeout=60); at.run(); return at

def inputs(at): return {t.label: t for t in at.text_input}
def submit(at): [b for b in at.button if b.label == "수정 저장"][0].click(); at.run()
ok = True
def check(n, c, d=""):
    global ok; print(("  [OK]   " if c else "  [FAIL] ") + n + (" " + d if d else "")); ok = ok and bool(c)

at = run_detail(aid)
check("화면 오류 없음", not at.exception, str([e.value for e in at.exception]))
check("토스 수정 칸", [l for l in inputs(at) if l in ("Access Key", "Secret Key")] == ["Access Key", "Secret Key"], str(list(inputs(at))))

# 1) 비워서 저장 → 변경 없음
submit(at); check("잘못된 계정(같은 값)은 빈 저장도 경고", any("같은 값" in e.value for e in at.error))
at = run_detail(tid); submit(at); check("정상 계정 빈 저장 → 변경 없음 안내", any("바뀐 값이 없습니다" in i.value for i in at.info))
# 2) Secret에 Access와 같은 값 → 차단
at = run_detail(aid); inputs(at)["Secret Key"].set_value("ACCESSKEY0001"); submit(at)
check("같은 값 → 저장 차단", any("같은 값" in e.value for e in at.error) and mr.get_market_account(aid)["api_secret_key"] == "ACCESSKEY0001")
# 3) Secret만 올바른 값으로 → 수정, Access Key는 유지
at = run_detail(aid); inputs(at)["Secret Key"].set_value("SECRETKEY-REAL-VALUE-0002"); submit(at)
a = mr.get_market_account(aid)
check("Secret만 수정, Access 유지", a["api_secret_key"] == "SECRETKEY-REAL-VALUE-0002" and a["api_access_key"] == "ACCESSKEY0001")
# 4) 테무: Access Token만 교체
at = run_detail(tid); check("테무 수정 칸", [l for l in inputs(at) if l in ("App Key", "App Secret", "Access Token")] == ["App Key", "App Secret", "Access Token"])
inputs(at)["Access Token"].set_value("NEWTOKEN"); submit(at)
t = mr.get_market_account(tid)
check("테무 토큰만 교체", t["api_access_token"] == "NEWTOKEN" and t["api_access_key"] == "AK" and t["api_secret_key"] == "SK")
print("\n결과:", "모두 통과" if ok else "실패 있음"); sys.exit(0 if ok else 1)

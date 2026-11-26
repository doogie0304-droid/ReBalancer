# -*- coding: utf-8 -*-
"""나무증권 거래내역 가져오기 테스트 (네트워크·운영 DB 불필요)

실행: python -m unittest test_trade_import -v
"""

import re
import unittest
from datetime import date

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import nh_trade_import as nti

HEADER = "실거래일자,거래유형,상세내용,종목명,수량,단가,거래금액,정산금액,잔고,예수금잔액,수수료,세금,거래일자"
NAMES = {"KODEX 미국나스닥100": "379810", "ACE 미국배당다우존스": "402970", "TIGER KRX금현물": "0072R0"}


def csv_bytes(lines, encoding="utf-8-sig"):
    return ("\n".join([HEADER] + lines) + "\n").encode(encoding)


# 최신순 (나무증권 내보내기와 같은 순서)
LINES = [
    '2026.07.10,매수,코스피매수,ACE 미국배당다우존스,931,"15,940","14,840,140","14,841,620",931,"15,410","1,480",0,2026.07.10',
    '2026.07.08,매도,코스피매도,KODEX 미국나스닥100,100,"31,000","3,100,000","3,099,000",500,"14,857,030","1,000",0,2026.07.08',
    '2026.07.06,매수,코스피매수,KODEX 미국나스닥100,300,"30,000","9,000,000","9,001,000",600,"11,000,000","1,000",0,2026.07.06',
    '2026.07.06,매수,코스피매수,KODEX 미국나스닥100,300,"29,000","8,700,000","8,700,000",300,"20,000,000",0,0,2026.07.06',
    '2026.07.02,입금,ETF분배금입금,ACE 미국30년국채액티브(H),0,0,"35,100","35,100",0,"28,700,000",0,0,2026.07.02',
    '2026.06.01,매수,코스피매수,SOL 미국AI전력인프라,10,"10,000","100,000","100,000",10,"28,664,900",0,0,2026.06.01',
    '2026.05.01,매도,코스피매도,TIGER KRX금현물,50,"13,000","650,000","650,000",0,"28,764,900",0,0,2026.05.01',
    '2026.04.01,매수,코스피매수,TIGER KRX금현물,50,"12,000","600,000","600,000",50,"28,114,900",0,0,2026.04.01',
]


class ParserTest(unittest.TestCase):
    def by_name(self, result):
        return {h.name: h for h in result.holdings}

    def test_moving_average_and_balances(self):
        r = nti.compute(csv_bytes(LINES), NAMES)
        h = self.by_name(r)
        nasdaq = h["KODEX 미국나스닥100"]
        self.assertEqual(nasdaq.status, "ok")
        self.assertEqual(nasdaq.quantity, 500)
        self.assertAlmostEqual(nasdaq.avg_price, 29500.0)   # 매도해도 평단 유지, 수수료 제외
        self.assertEqual(h["ACE 미국배당다우존스"].avg_price, 15940.0)
        self.assertEqual(r.cash, 15410.0)
        self.assertEqual(r.trade_count, 7)
        self.assertEqual((r.period_start, r.period_end), (date(2026, 4, 1), date(2026, 7, 10)))

    def test_fully_sold_is_zero(self):
        gold = self.by_name(nti.compute(csv_bytes(LINES), NAMES))["TIGER KRX금현물"]
        self.assertEqual((gold.quantity, gold.status, gold.ticker), (0, "ok", "0072R0"))

    def test_unknown_name_flagged(self):
        sol = self.by_name(nti.compute(csv_bytes(LINES), NAMES))["SOL 미국AI전력인프라"]
        self.assertEqual((sol.ticker, sol.status), (None, "unknown_name"))

    def test_name_match_ignores_spaces(self):
        r = nti.compute(csv_bytes(LINES), {"KODEX미국나스닥100": "379810"})
        self.assertEqual(self.by_name(r)["KODEX 미국나스닥100"].ticker, "379810")

    def test_opening_position_flagged(self):
        # 파일이 첫 300주 매수 이후부터 시작 → 시작 전 보유분 존재
        r = nti.compute(csv_bytes(LINES[:3]), NAMES)
        nasdaq = self.by_name(r)["KODEX 미국나스닥100"]
        self.assertEqual(nasdaq.status, "opening_position")

    def test_cp949_csv(self):
        r = nti.compute(csv_bytes(LINES, encoding="cp949"), NAMES)
        self.assertEqual(self.by_name(r)["KODEX 미국나스닥100"].quantity, 500)

    def test_html_xls(self):
        cells = lambda row: "".join(f"<td>{c}</td>" for c in row)
        import csv, io
        rows = list(csv.reader(io.StringIO("\n".join([HEADER] + LINES))))
        html = ('<html><head><meta http-equiv="Content-Type" content="text/html; charset=EUC-KR"></head>'
                "<body><table>" + "".join(f"<tr>{cells(r)}</tr>" for r in rows) + "</table></body></html>")
        r = nti.compute(html.encode("cp949"), NAMES)
        self.assertEqual(self.by_name(r)["KODEX 미국나스닥100"].quantity, 500)
        self.assertEqual(r.cash, 15410.0)

    def test_not_a_statement(self):
        with self.assertRaises(nti.ImportFormatError):
            nti.compute("a,b,c\n1,2,3\n".encode(), NAMES)


class WebFlowTest(unittest.TestCase):
    """업로드 → 미리보기 → 반영 전체 흐름"""

    @classmethod
    def setUpClass(cls):
        try:
            from fastapi.testclient import TestClient
        except Exception as e:  # httpx 미설치 등
            raise unittest.SkipTest(f"TestClient 사용 불가: {e}")
        import momentum_view_server as mvs
        from database import Base, get_db, UserPortfolio
        cls.mvs, cls.UserPortfolio = mvs, UserPortfolio
        mvs.PORTFOLIO_SESSION_SECRET = "test-secret"
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        cls.Session = sessionmaker(bind=engine)

        def override():
            db = cls.Session()
            try:
                yield db
            finally:
                db.close()
        mvs.app.dependency_overrides[get_db] = override
        cls.client = TestClient(mvs.app)
        cls.client.cookies.set(mvs.SESSION_COOKIE_NAME, mvs._make_session_token())

    def setUp(self):
        db = self.Session()
        db.query(self.UserPortfolio).delete()
        # 기존 값: 나스닥 잘못된 수량, 금현물 보유 중(파일에서는 전량 매도), 단기채(파일에 없음)
        for t, q, a in [("379810", 10, 1.0), ("0072R0", 50, 12000.0), ("214980", 5, 100000.0), ("CASH", 1, 1)]:
            db.add(self.UserPortfolio(ticker=t, quantity=q, avg_buy_price=a, account_type="연금저축", is_active=True))
        db.commit()
        db.close()

    def holdings(self):
        db = self.Session()
        out = {h.ticker: (h.quantity, h.avg_buy_price) for h in
               db.query(self.UserPortfolio).filter_by(account_type="연금저축", is_active=True)}
        db.close()
        return out

    def preview(self):
        r = self.client.post("/portfolio/import/preview", data={"account_type": "연금저축"},
                             files={"file": ("x.csv", csv_bytes(LINES), "text/csv")})
        self.assertEqual(r.status_code, 200)
        return r.text

    def test_preview_does_not_write(self):
        before = self.holdings()
        html = self.preview()
        self.assertIn("반영", html)
        self.assertIn("SOL 미국AI전력인프라", html)
        self.assertEqual(self.holdings(), before)

    def test_apply(self):
        html = self.preview()
        payload = re.search(r'name="payload" value="([^"]+)"', html).group(1)
        sig = re.search(r'name="sig" value="([^"]+)"', html).group(1)
        r = self.client.post("/portfolio/import/apply", data={"payload": payload, "sig": sig},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("msg=imported", r.headers["location"])
        h = self.holdings()
        self.assertEqual(h["379810"], (500, 29500.0))
        self.assertEqual(h["402970"], (931, 15940.0))
        self.assertNotIn("0072R0", h)              # 전량 매도 → 비활성화
        self.assertEqual(h["214980"], (5, 100000.0))  # 파일에 없음 → 유지
        self.assertEqual(h["CASH"], (15410, 1))

    def test_tampered_payload_rejected(self):
        html = self.preview()
        sig = re.search(r'name="sig" value="([^"]+)"', html).group(1)
        r = self.client.post("/portfolio/import/apply", data={"payload": "eyJhIjoiSVJQIn0=", "sig": sig},
                             follow_redirects=False)
        self.assertIn("msg=expired", r.headers["location"])
        self.assertEqual(self.holdings()["379810"], (10, 1.0))

    def test_requires_login(self):
        from fastapi.testclient import TestClient
        anon = TestClient(self.mvs.app)
        r = anon.post("/portfolio/import/preview", data={"account_type": "연금저축"},
                      files={"file": ("x.csv", csv_bytes(LINES), "text/csv")}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/portfolio/login", r.headers["location"])


if __name__ == "__main__":
    unittest.main()

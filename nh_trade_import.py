# -*- coding: utf-8 -*-
"""나무증권(NH투자증권) 종합거래내역 파일 -> 계좌 보유 수량/평단가/예수금 계산.

지원 형식
- 웹에서 받은 .xls (실제로는 EUC-KR HTML 표)
- .csv (UTF-8 BOM 또는 CP949)

계산 규칙
- 매수/매도 줄만 보유에 반영한다. 입금(분배금, 연금입금 등)은 무시한다.
- 평단가는 이동평균(매수 시 거래금액 합 / 수량, 수수료 제외, 매도 시 평단 유지).
- 파일 안의 '잔고' 열(거래 직후 보유수량)로 계산 결과를 대조한다.
- 파일 첫 거래 전에 이미 보유하던 종목은 평단을 알 수 없으므로 '확인 필요'로 표시하고 반영하지 않는다.
- 예수금은 가장 최근 줄의 '예수금잔액'.
"""

import csv
import html
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional

HEADER = ["실거래일자", "거래유형", "상세내용", "종목명", "수량", "단가", "거래금액",
          "정산금액", "잔고", "예수금잔액", "수수료", "세금", "거래일자"]


class ImportFormatError(ValueError):
    """파일을 거래내역으로 읽을 수 없을 때"""


@dataclass
class Trade:
    seq: int              # 파일 내 순서(0=가장 최근)
    trade_date: date
    side: str             # "BUY" / "SELL"
    name: str
    quantity: float
    price: float
    amount: float         # 거래금액(수수료 제외)
    balance_after: float  # 거래 직후 보유수량 (파일의 '잔고')


@dataclass
class HoldingResult:
    ticker: Optional[str]
    name: str
    quantity: float
    avg_price: float
    last_trade_date: date
    trade_count: int
    status: str = "ok"     # ok / unknown_name / opening_position / mismatch
    note: str = ""


@dataclass
class ImportResult:
    period_start: Optional[date]
    period_end: Optional[date]
    trade_count: int
    cash: Optional[float]
    holdings: List[HoldingResult] = field(default_factory=list)


def _num(s: str) -> float:
    s = (s or "").replace(",", "").strip()
    if s in ("", "-"):
        return 0.0
    return float(s)


def _date(s: str) -> date:
    return datetime.strptime(s.strip(), "%Y.%m.%d").date()


def _decode(raw: bytes, prefer: Optional[str] = None) -> str:
    encodings = [prefer] if prefer else []
    encodings += ["utf-8-sig", "cp949"]
    for enc in encodings:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError, TypeError):
            continue
    raise ImportFormatError("파일 인코딩을 읽을 수 없습니다")


def _rows_from_html(raw: bytes) -> List[List[str]]:
    m = re.search(rb'charset=["\']?([\w-]+)', raw[:4000], re.I)
    prefer = m.group(1).decode("ascii") if m else "cp949"
    if prefer.lower() in ("euc-kr", "ks_c_5601-1987"):
        prefer = "cp949"
    text = _decode(raw, prefer)
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S | re.I):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
        rows.append([html.unescape(re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip() for c in cells])
    return rows


def _rows_from_csv(raw: bytes) -> List[List[str]]:
    text = _decode(raw)
    return [r for r in csv.reader(io.StringIO(text))]


def read_rows(raw: bytes) -> List[Dict[str, str]]:
    """파일 바이트 -> 헤더 기준 dict 목록 (파일 순서 유지)"""
    head = raw[:2000].lstrip().lower()
    rows = _rows_from_html(raw) if (head.startswith(b"<") or b"<table" in raw[:20000].lower()) else _rows_from_csv(raw)

    header_idx = None
    for i, r in enumerate(rows):
        cleaned = [c.strip().lstrip("﻿") for c in r]
        if "거래유형" in cleaned and "종목명" in cleaned and "잔고" in cleaned:
            header_idx = i
            header = cleaned
            break
    if header_idx is None:
        raise ImportFormatError("나무증권 종합거래내역 형식이 아닙니다 (거래유형/종목명/잔고 열을 찾지 못함)")

    out = []
    for r in rows[header_idx + 1:]:
        if len(r) < len(header) or not r[0].strip():
            continue
        out.append({h: r[j].strip() for j, h in enumerate(header)})
    return out


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", name or "").upper()


def parse_trades(rows: List[Dict[str, str]]) -> List[Trade]:
    trades = []
    for seq, r in enumerate(rows):
        kind = r.get("거래유형", "")
        if kind not in ("매수", "매도"):
            continue
        d = r.get("거래일자") or r.get("실거래일자")
        trades.append(Trade(
            seq=seq,
            trade_date=_date(d),
            side="BUY" if kind == "매수" else "SELL",
            name=r.get("종목명", ""),
            quantity=_num(r.get("수량")),
            price=_num(r.get("단가")),
            amount=_num(r.get("거래금액")),
            balance_after=_num(r.get("잔고")),
        ))
    return trades


def compute(raw: bytes, name_to_ticker: Dict[str, str]) -> ImportResult:
    """name_to_ticker: 종목명 -> 티커 (등록된 ETF만)"""
    rows = read_rows(raw)
    if not rows:
        raise ImportFormatError("거래 내역 줄이 없습니다")

    norm_map = {_norm(n): t for n, t in name_to_ticker.items()}
    trades = parse_trades(rows)

    dates = [_date(r.get("거래일자") or r.get("실거래일자")) for r in rows]
    cash = _num(rows[0].get("예수금잔액")) if rows[0].get("예수금잔액") is not None else None

    # 파일은 최신순. 같은 날 여러 줄도 위가 최신이므로 역순으로 재생한다.
    by_name: Dict[str, List[Trade]] = {}
    for t in sorted(trades, key=lambda t: (t.trade_date, -t.seq)):
        by_name.setdefault(t.name, []).append(t)

    holdings = []
    for name, ts in by_name.items():
        ticker = norm_map.get(_norm(name))
        first = ts[0]
        opening = first.balance_after - first.quantity if first.side == "BUY" else first.balance_after + first.quantity
        qty, cost = 0.0, 0.0
        status, note = "ok", ""
        if abs(opening) > 1e-9:
            status = "opening_position"
            note = f"파일 시작 전 {opening:g}주를 이미 보유 → 평단 계산 불가. 더 이른 날짜부터 받아 주세요"
        for t in ts:
            if t.side == "BUY":
                qty += t.quantity
                cost += t.amount
            else:
                avg = cost / qty if qty else 0.0
                qty -= t.quantity
                cost = avg * qty if qty > 1e-9 else 0.0
                if qty <= 1e-9:
                    qty, cost = 0.0, 0.0
            if status == "ok" and abs(qty - t.balance_after) > 1e-6:
                status = "mismatch"
                note = f"{t.trade_date} 계산 수량 {qty:g} ≠ 파일 잔고 {t.balance_after:g}"
        last = ts[-1]
        final_qty = last.balance_after  # 파일이 말하는 최종 보유수량
        if status == "ok" and ticker is None and final_qty > 0:
            status = "unknown_name"
            note = "ReBalancer에 등록되지 않은 종목 (반영 안 함)"
        holdings.append(HoldingResult(
            ticker=ticker,
            name=name,
            quantity=final_qty,
            avg_price=round(cost / qty, 2) if qty > 1e-9 else 0.0,
            last_trade_date=last.trade_date,
            trade_count=len(ts),
            status=status,
            note=note,
        ))

    holdings.sort(key=lambda h: (h.quantity == 0, h.name))
    return ImportResult(
        period_start=min(dates),
        period_end=max(dates),
        trade_count=len(trades),
        cash=cash,
        holdings=holdings,
    )

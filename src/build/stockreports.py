#!/usr/bin/env python3
"""
종목 분석 HTML 리포트 생성기 (LAB￦ONS) — 사이트 빌드·배포용

`DEPLOY LABWONS`(.github/workflows/deploy.yml) 의 배포 전 단계에서 실행되어
`docs/index.html` STATUS 섹션에 등장하는 모든 종목의 `docs/stocks/{ticker}/index.html`
리포트를 생성·갱신하고, STATUS 항목을 `/stocks/{ticker}/` 로 연결한다.

사용 예)
    python -m src.build.stockreports                        # docs/index.html 기준 전체 생성
    python -m src.build.stockreports --only 000660,082270   # 일부 종목만
    python -m src.build.stockreports --no-linkify           # STATUS 링크 삽입 생략
    python -m src.build.stockreports 000660                 # 단일 종목(종목명도 가능)
    python -m src.build.stockreports 000660 --out /tmp/x.html --data-json /tmp/x.json

데이터
    · 일별 시세/거래량 : KRX 정규장(15:30) 마감가 — 야후 파이낸스 → KRX 정보데이터시스템
      → 네이버 순서로 받고, 시장지도(`prices.parquet`) 종가로 최근 두 거래일을 맞추며
      장중·시간외(NXT) 행은 잘라낸다. (`fetch_ohlcv`)
    · 기업 스냅샷/재무/컨센서스 : pylabwons.FnGuide (FnGuide wcomp)

네트워크/데이터 오류는 종목 단위로 처리해 경고만 남기고 다음 종목으로 넘어간다.
(일시적 KRX·FnGuide 장애가 사이트 전체 배포를 실패시키지 않도록)

`/workspace/scripts/stock_report.py` 는 같은 생성 로직의 대화형 CLI 판본이다.
"""

from __future__ import annotations

import argparse
import html
import io
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from html import unescape as _unescape
from xml.sax.saxutils import escape as xml_escape
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DOCS = REPO_ROOT / "docs"

MARKET_KO = {"STK": "KOSPI", "KSQ": "KOSDAQ", "KNX": "KONEX"}
DASH = "–"


# --------------------------------------------------------------------------- #
# 종목 코드 해석
# --------------------------------------------------------------------------- #
@dataclass
class TickerInfo:
    ticker: str
    name: str
    market: str


_listing_cache: pd.DataFrame | None = None


def _listing() -> pd.DataFrame:
    """전 상장종목 목록 (index=티커, columns=종목/ISIN/시장). 실패 시 빈 DataFrame."""
    global _listing_cache
    if _listing_cache is not None:
        return _listing_cache
    df = pd.DataFrame()
    try:
        from pykrx.website.krx.market.ticker import StockTicker

        df = StockTicker().listed.copy()
        df = df[~df.index.duplicated(keep="first")]
    except Exception:  # pragma: no cover - 네트워크/스키마 변경 대비
        df = pd.DataFrame()
    _listing_cache = df
    return df


def _as_name(value: Any) -> str | None:
    """상장 목록·pykrx 조회가 DataFrame/Series 를 돌려줘도 종목명 문자열만 꺼낸다.

    `pykrx.stock.get_market_ticker_name` 이 조회 실패 시 빈 DataFrame 을 돌려주는 경우가 있어
    `if not name:` 에서 `ValueError: The truth value of a DataFrame is ambiguous` 가 났다
    (2026-12-12 `BUILD STOCKS` 에서 STATUS 외 기존 종목 61개가 이 오유로 실패).
    빈 값이면 None 을 돌려준다.
    """
    if value is None:
        return None
    if isinstance(value, pd.DataFrame):
        if value.empty:
            return None
        value = value.iloc[0, 0]
    elif isinstance(value, pd.Series):
        if value.empty:
            return None
        value = value.iloc[0]
    text = str(value).strip()
    return text or None


def resolve_ticker(query: str) -> TickerInfo:
    q = str(query).strip()
    if not q:
        raise ValueError("종목 코드나 종목명을 입력하세요.")

    listing = _listing()

    if re.fullmatch(r"[0-9]{6}", q):
        ticker = q
        name, market = None, None
        if not listing.empty and ticker in listing.index:
            name = _as_name(listing.loc[ticker, "종목"])
            market = MARKET_KO.get(str(listing.loc[ticker, "시장"]), str(listing.loc[ticker, "시장"]))
        if name is None:
            from pykrx import stock

            try:
                name = _as_name(stock.get_market_ticker_name(ticker))
            except Exception:
                name = None
            if not listing.empty:
                hits = listing[listing.index == ticker]
                if not hits.empty:
                    market = MARKET_KO.get(str(hits.iloc[0]["시장"]))
        if not name:
            raise ValueError(f"'{q}' 종목을 찾을 수 없습니다. 6자리 종목코드로 다시 시도해 주세요.")
        return TickerInfo(ticker=ticker, name=name, market=market or "KOSPI")

    # 종목명 → 티커 (정확 일치 → 공백/대소문자 무시 일치 → 부분 일치)
    if listing.empty:
        raise ValueError(
            "종목명 조회에 필요한 상장종목 목록을 가져오지 못했습니다. "
            "6자리 종목코드(예: 000660)로 다시 실행해 주세요."
        )

    names = listing["종목"].astype(str)
    key = q.replace(" ", "").upper()
    norm = names.str.replace(" ", "", regex=False).str.upper()

    for mask in (names == q, norm == key):
        hit = listing[mask]
        if not hit.empty:
            row = hit.iloc[0]
            return TickerInfo(
                ticker=str(hit.index[0]),
                name=str(row["종목"]),
                market=MARKET_KO.get(str(row["시장"]), str(row["시장"])),
            )

    hit = listing[norm.str.contains(re.escape(key), regex=True)]
    if len(hit) == 1:
        row = hit.iloc[0]
        return TickerInfo(
            ticker=str(hit.index[0]),
            name=str(row["종목"]),
            market=MARKET_KO.get(str(row["시장"]), str(row["시장"])),
        )
    if len(hit) > 1:
        preview = ", ".join(f"{r['종목']}({i})" for i, r in hit.head(8).iterrows())
        raise ValueError(f"'{q}' 에 해당하는 종목이 여러 개입니다: {preview} … 정확한 종목명이나 코드를 입력하세요.")
    raise ValueError(f"'{q}' 종목을 찾을 수 없습니다.")


# --------------------------------------------------------------------------- #
# 업종 / 섹터
# --------------------------------------------------------------------------- #
SECTOR_PARQUETS = (
    REPO_ROOT / "src/fetch/market/parquet/sectorcomposition.parquet",
    REPO_ROOT / "src/fetch/market/parquet/sector.parquet",
)

_sector_cache: dict[str, tuple[str, str]] | None = None


def _sector_path() -> Path | None:
    """업종/섹터 parquet 경로. LABWONS_SECTOR_PARQUET 환경변수 → 저장소 기본 경로 순."""
    env = os.environ.get("LABWONS_SECTOR_PARQUET")
    if env and Path(env).is_file():
        return Path(env)
    for path in SECTOR_PARQUETS:
        if path.is_file():
            return path
    return None


def load_sector_map() -> dict[str, tuple[str, str]]:
    """티커 → (업종, 섹터). 파일이 없거나 읽지 못하면 빈 dict(전 종목 폴백)."""
    global _sector_cache
    if _sector_cache is not None:
        return _sector_cache

    out: dict[str, tuple[str, str]] = {}
    path = _sector_path()
    if path is None:
        print("[warn] 업종/섹터 parquet 이 없습니다 (sector.parquet)", file=sys.stderr)
        _sector_cache = out
        return out

    try:
        df = pd.read_parquet(path)
        if "ticker" in df.columns:
            df = df.set_index("ticker")
        if not {"industryName", "sectorName"} & set(df.columns):
            raise KeyError("industryName/sectorName 컬럼 없음")
        # 스냅샷 날짜 컬럼이 있으면 최신 것만 남긴다
        for stamp in ("date", "wicsDate"):
            if stamp in df.columns:
                df = df.sort_values(stamp)
                df = df[~df.index.duplicated(keep="last")]
                break
        df = df[~df.index.duplicated(keep="last")]
        for ticker, row in df.iterrows():
            industry = str(row.get("industryName") or "").strip()
            sector = str(row.get("sectorName") or "").strip()
            if industry in ("nan", "None"):
                industry = ""
            if sector in ("nan", "None"):
                sector = ""
            if industry or sector:
                out[str(ticker).zfill(6)] = (industry, sector)
    except Exception as e:  # pragma: no cover - 파일 형식 변경/손상 대비
        print(f"[warn] 업종/섹터 조회 실패 ({path.name}): {type(e).__name__}: {e}", file=sys.stderr)

    _sector_cache = out
    return out


def sector_text(ticker: str) -> str:
    """헤더 칩용 업종/섹터 표기. 데이터가 없으면 '업종 미분류'."""
    industry, sector = load_sector_map().get(str(ticker).zfill(6), ("", ""))
    if industry and sector and industry != sector:
        return f"{industry} · {sector}"
    return industry or sector or "업종 미분류"


def _date_ymd(value: Any) -> str:
    """20261201 / 2026.12.01 / 2026-12-01 → 2026-12-01."""
    d = str(value or "").strip()
    if not d:
        return ""
    if re.fullmatch(r"\d{8}", d):
        return f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    if re.fullmatch(r"\d{4}[.-]\d{2}[.-]\d{2}", d):
        return f"{d[:4]}-{d[5:7]}-{d[8:10]}"
    return d


# --------------------------------------------------------------------------- #
# 지표 계산
# --------------------------------------------------------------------------- #
def _num(x: Any) -> float | None:
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return v


def wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = pd.Series(index=close.index, dtype="float64")
    avg_loss = pd.Series(index=close.index, dtype="float64")
    if len(close) <= period:
        return pd.Series(index=close.index, dtype="float64")
    avg_gain.iloc[period] = gain.iloc[1 : period + 1].mean()
    avg_loss.iloc[period] = loss.iloc[1 : period + 1].mean()
    for i in range(period + 1, len(close)):
        avg_gain.iloc[i] = (avg_gain.iloc[i - 1] * (period - 1) + gain.iloc[i]) / period
        avg_loss.iloc[i] = (avg_loss.iloc[i - 1] * (period - 1) + loss.iloc[i]) / period
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(avg_loss != 0, 100.0)
    rsi = rsi.where(~((avg_gain == 0) & (avg_loss == 0)), 50.0)
    return rsi


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9):
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    line = ema_fast - ema_slow
    sig = line.ewm(span=signal, adjust=False).mean()
    hist = line - sig
    return line, sig, hist


def bollinger(close: pd.Series, period: int = 20, k: float = 2.0):
    ma = close.rolling(period).mean()
    sd = close.rolling(period).std(ddof=0)
    return ma + k * sd, ma, ma - k * sd


def compute_indicators(df: pd.DataFrame) -> dict[str, Any]:
    close = df["종가"].astype("float64")
    high = df["고가"].astype("float64")
    low = df["저가"].astype("float64")
    volume = df["거래량"].astype("float64")

    out: dict[str, Any] = {}
    for n in (5, 20, 60, 120):
        out[f"ma{n}"] = close.rolling(n).mean()

    out["bbu"], out["bbm"], out["bbl"] = bollinger(close)
    out["rsi"] = wilder_rsi(close, 14)
    out["macd"], out["signal"], out["hist"] = macd(close)

    out["vol20"] = volume.rolling(20).mean()

    tr = pd.concat(
        [(high - low).abs(), (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1
    ).max(axis=1)
    out["atr14"] = tr.rolling(14).mean()

    out["close"] = close
    out["volume"] = volume
    return out


def pct_change_from(close: pd.Series, periods: int) -> float | None:
    if len(close) <= periods:
        return None
    base = close.iloc[-1 - periods]
    if not math.isfinite(base) or base == 0:
        return None
    return (close.iloc[-1] / base - 1.0) * 100.0


def _cross_state(macd_line: pd.Series, sig: pd.Series) -> tuple[str, int | None]:
    """가장 최근 크로스 상태와 경과일 반환."""
    diff = (macd_line - sig).dropna()
    if len(diff) < 2:
        return ("unknown", None)
    sign = np.sign(diff)
    changes = sign[sign != sign.shift()]
    changes = changes[changes != 0]
    if changes.empty:
        return ("none", None)
    last_idx = changes.index[-1]
    direction = "golden" if changes.iloc[-1] > 0 else "dead"
    days = int(len(diff) - 1 - diff.index.get_loc(last_idx))
    return (direction, days)


def summarize_technicals(df: pd.DataFrame, ind: dict[str, Any]) -> dict[str, Any]:
    close = ind["close"]
    last = float(close.iloc[-1])
    prev = float(close.iloc[-2]) if len(close) > 1 else last

    def ma_val(key: str) -> float | None:
        s = ind[key].dropna()
        return float(s.iloc[-1]) if len(s) else None

    ma5, ma20, ma60, ma120 = (ma_val("ma5"), ma_val("ma20"), ma_val("ma60"), ma_val("ma120"))

    # 이동평균 배열 상태
    mas = [(n, v) for n, v in (("5", ma5), ("20", ma20), ("60", ma60), ("120", ma120)) if v is not None]
    above = [n for n, v in mas if last >= v]
    if all(last >= v for _, v in mas):
        align = "완전 정배열"
        trend = "상승"
    elif all(last < v for _, v in mas):
        align = "완전 역배열"
        trend = "하락"
    else:
        align = "혼조"
        trend = "중립"
    # 단기 > 장기 배열 여부
    ordered = None
    if None not in (ma5, ma20, ma60, ma120):
        ordered = "정배열" if ma5 > ma20 > ma60 > ma120 else ("역배열" if ma5 < ma20 < ma60 < ma120 else "혼조")

    rsi_series = ind["rsi"].dropna()
    rsi_last = float(rsi_series.iloc[-1]) if len(rsi_series) else None
    if rsi_last is None:
        rsi_state = "산출 불가"
    elif rsi_last >= 70:
        rsi_state = "과매수"
    elif rsi_last >= 60:
        rsi_state = "강세"
    elif rsi_last <= 30:
        rsi_state = "과매도"
    elif rsi_last <= 40:
        rsi_state = "약세"
    else:
        rsi_state = "중립"

    macd_series = ind["macd"].dropna()
    sig_series = ind["signal"].dropna()
    hist_series = ind["hist"].dropna()
    macd_last = float(macd_series.iloc[-1]) if len(macd_series) else None
    sig_last = float(sig_series.iloc[-1]) if len(sig_series) else None
    hist_last = float(hist_series.iloc[-1]) if len(hist_series) else None
    cross_dir, cross_days = _cross_state(ind["macd"], ind["signal"])

    u = ind["bbu"].dropna()
    l = ind["bbl"].dropna()
    bb_upper = float(u.iloc[-1]) if len(u) else None
    bb_lower = float(l.iloc[-1]) if len(l) else None
    bb_pctb = None
    bb_width = None
    if bb_upper is not None and bb_lower is not None and bb_upper != bb_lower:
        bb_pctb = (last - bb_lower) / (bb_upper - bb_lower) * 100.0
        bb_width = (bb_upper - bb_lower) / float(ind["bbm"].dropna().iloc[-1]) * 100.0
    if bb_pctb is None:
        bb_state = "산출 불가"
    elif bb_pctb >= 100:
        bb_state = "상단 돌파"
    elif bb_pctb >= 80:
        bb_state = "상단 근접"
    elif bb_pctb <= 0:
        bb_state = "하단 이탈"
    elif bb_pctb <= 20:
        bb_state = "하단 근접"
    else:
        bb_state = "중심권"

    window = df.tail(252)
    high52 = float(window["고가"].max())
    low52 = float(window["저가"].min())
    pos52 = (last - low52) / (high52 - low52) * 100.0 if high52 > low52 else None

    vol_series = ind["volume"]
    avg20 = ind["vol20"].dropna()
    vol_avg20 = float(avg20.iloc[-1]) if len(avg20) else None
    vol_last = float(vol_series.iloc[-1])
    vol_ratio = vol_last / vol_avg20 if vol_avg20 else None

    atr = ind["atr14"].dropna()
    atr_pct = float(atr.iloc[-1]) / last * 100.0 if len(atr) and last else None

    # 20일 연환산 변동성
    ret = np.log(close / close.shift())
    vol20a = float(ret.tail(20).std(ddof=0) * math.sqrt(252) * 100.0)

    return {
        "last": last,
        "prev": prev,
        "change": last - prev,
        "change_pct": (last / prev - 1.0) * 100.0 if prev else None,
        "ma": {"5": ma5, "20": ma20, "60": ma60, "120": ma120},
        "above": above,
        "alignment": align,
        "ordered": ordered,
        "trend": trend,
        "rsi": rsi_last,
        "rsi_state": rsi_state,
        "macd": macd_last,
        "signal": sig_last,
        "hist": hist_last,
        "cross": cross_dir,
        "cross_days": cross_days,
        "bb_upper": bb_upper,
        "bb_lower": bb_lower,
        "bb_pctb": bb_pctb,
        "bb_width": bb_width,
        "bb_state": bb_state,
        "high52": high52,
        "low52": low52,
        "pos52": pos52,
        "vol_last": vol_last,
        "vol_avg20": vol_avg20,
        "vol_ratio": vol_ratio,
        "atr_pct": atr_pct,
        "vol20a": vol20a,
        "returns": {
            "1W": pct_change_from(close, 5),
            "1M": pct_change_from(close, 21),
            "3M": pct_change_from(close, 63),
            "6M": pct_change_from(close, 126),
            "1Y": pct_change_from(close, 252),
        },
    }


# --------------------------------------------------------------------------- #
# FnGuide 기본적 분석
# --------------------------------------------------------------------------- #
def _s(v: Any) -> Any:
    """pandas/numpy 값을 JSON 친화적 파이썬 값으로."""
    if v is None:
        return None
    if isinstance(v, (np.floating, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    if isinstance(v, (np.integer, int)):
        return int(v)
    if isinstance(v, (np.bool_, bool)):
        return bool(v)
    if isinstance(v, str):
        return v
    return v


def fetch_fundamentals(ticker: str) -> dict[str, Any] | None:
    try:
        from pylabwons import FnGuide
    except Exception as e:  # pragma: no cover
        print(f"[warn] pylabwons import 실패: {e}", file=sys.stderr)
        return None

    try:
        fg = FnGuide(ticker)
        numbers = fg.numbers
        data: dict[str, Any] = {
            "date": _s(getattr(fg, "date", None)),
            "gb": "연결" if fg.gb == "D" else "별도",
            "numbers": {k: _s(v) for k, v in numbers.items()},
        }
        try:
            data["annual"] = _statement_payload(fg.annual_statement)
        except Exception as e:
            print(f"[warn] 연간 재무 조회 실패: {e}", file=sys.stderr)
            data["annual"] = None
        try:
            ann_conf = fg.annual_statement_confirmed
            last_row = ann_conf.iloc[-1]
            data["latest_fy"] = {
                "period": str(ann_conf.index[-1]),
                "eps": _s(last_row.get("EPS")),
                "bps": _s(last_row.get("BPS")),
                "equity": _s(last_row.get("자본총계")),
                "debt_ratio": _s(last_row.get("부채비율")),
            }
        except Exception as e:
            print(f"[warn] 최근 결산 요약 실패: {e}", file=sys.stderr)
            data["latest_fy"] = None
        try:
            data["quarter"] = _statement_payload(fg.quarter_statement)
        except Exception as e:
            print(f"[warn] 분기 재무 조회 실패: {e}", file=sys.stderr)
            data["quarter"] = None
        return data
    except Exception as e:
        print(f"[warn] FnGuide 데이터 조회 실패: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def _statement_payload(st: pd.DataFrame, annual: bool = True) -> dict[str, Any]:
    periods = []
    for idx in st.index:
        label = str(idx)
        flag = ""
        if label.endswith("(E)"):
            flag, label = "E", label[:-3].strip()
        elif label.endswith("(P)"):
            flag, label = "P", label[:-3].strip()
        periods.append({"label": label, "flag": flag})

    rows = []
    spec = [
        ("매출액", "매출액", "억원"),
        ("영업이익", "영업이익", "억원"),
        ("당기순이익", "당기순이익", "억원"),
        ("영업이익률", "영업이익률", "%"),
        ("순이익률", "순이익률(지배)", "%"),
        ("ROE", "ROE", "%"),
        ("ROA", "ROA", "%"),
        ("EPS", "EPS", "원"),
        ("BPS", "BPS", "원"),
        ("DPS", "DPS", "원"),
        ("부채비율", "부채비율", "%"),
        ("유보율", "유보율", "%"),
        ("배당수익률", "배당수익률", "%"),
        ("PER", "PER", "배"),
        ("PBR", "PBR", "배"),
    ]
    for label, col, unit in spec:
        if col not in st.columns:
            continue
        rows.append(
            {
                "label": label,
                "unit": unit,
                "values": [_s(v) for v in st[col].tolist()],
            }
        )
    return {"periods": periods, "rows": rows}


# --------------------------------------------------------------------------- #
# 포매팅
# --------------------------------------------------------------------------- #
def fmt_int(v: float | None) -> str:
    if v is None:
        return DASH
    return f"{v:,.0f}"


def fmt_num(v: float | None, digits: int = 0) -> str:
    if v is None:
        return DASH
    return f"{v:,.{digits}f}"


def fmt_pct(v: float | None, digits: int = 2, sign: bool = False) -> str:
    if v is None:
        return DASH
    if sign:
        return f"{v:+,.{digits}f}%"
    return f"{v:,.{digits}f}%"


def fmt_price(v: float | None) -> str:
    if v is None:
        return DASH
    return f"{v:,.0f}"


def fmt_price_won(v: float | None) -> str:
    """가격 + '원' 단위."""
    if v is None:
        return DASH
    return f"{v:,.0f}원"


def _fmt_jo_eok(eok: float, unit: str = "원") -> str:
    """억 단위 수 → 'n조 n억원' (comma 없음). 값이 0인 단위는 생략."""
    neg = eok < 0
    eok_i = round(abs(eok))
    jo, rest = divmod(eok_i, 10000)
    parts = []
    if jo:
        parts.append(f"{jo}조")
    if rest or not jo:
        parts.append(f"{rest if jo else eok_i}억")
    return ("-" if neg else "") + " ".join(parts) + unit


def fmt_cap(v: float | None) -> str:
    """시가총액(원) → 'n조 n억원' 표기 (comma 없음)."""
    if not v:
        return DASH
    return _fmt_jo_eok(v / 1e8)


def fmt_eok(v: float | None) -> str:
    """억원 단위 금액 → 'n조 n억원' 표기 (comma 없음)."""
    if v is None:
        return DASH
    return _fmt_jo_eok(v)


def fmt_shares(v: Any) -> str:
    """주식수 → 'n.n백만주' 표기 (1백만주 = 1,000,000주)."""
    if v is None or pd.isna(v):
        return DASH
    try:
        f = float(v)
    except (ValueError, TypeError):
        return str(v)
    mil = f / 1e6
    return f"{mil:.1f}백만주"


# 회전율 척도 기준 (사용자 지정): 부진 <1% ≤ 적정 <5% ≤ 활발 <10% ≤ 집중 <30% ≤ 과도
TURNOVER_SCALES = ((30.0, "과도"), (10.0, "집중"), (5.0, "활발"), (1.0, "적정"))


def turnover_ratio(volume: Any, floating_shares: Any) -> float | None:
    """회전율(%) = 최근 거래량 / 유동주식수 * 100 (반올림 전 raw 주수 기준).

    유동주식수가 0이거나 결측이면 None.
    """
    try:
        vol = float(volume)  # type: ignore[arg-type]
        flt = float(floating_shares)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(vol) or not math.isfinite(flt) or flt <= 0:
        return None
    return vol / flt * 100.0


def turnover_scale(ratio: float) -> str:
    for threshold, label in TURNOVER_SCALES:
        if ratio >= threshold:
            return label
    return "부진"


def fmt_turnover(ratio: float | None) -> str:
    """'회전율 n.nn% (척도)' — 표기값 반올림이 척도 경계를 넘지 않도록 소수점을 늘린다."""
    if ratio is None:
        return ""
    scale = turnover_scale(ratio)
    text = f"{ratio:,.2f}"
    for digits in (2, 3, 4):  # 경계(1/5/10/30%)에서 반올림이 척도를 바꾸면 자릿수를 늘린다
        text = f"{ratio:,.{digits}f}"
        if turnover_scale(float(text.replace(",", ""))) == scale:
            break
    return f"회전율 {text}% ({scale})"


def tone(v: float | None) -> str:
    if v is None or v == 0:
        return "flat"
    return "up" if v > 0 else "down"


def esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


# --------------------------------------------------------------------------- #
# HTML 생성
# --------------------------------------------------------------------------- #
CSS = r"""
.report{
  font-family:var(--font-family);color:var(--default-color);
  font-variant-numeric:tabular-nums;line-height:1.5;
  min-width:0;max-width:100%;
}
/* 사이트 기본값(flex:1 0 auto)은 표의 min-content 폭까지 벌어져 잘리므로 줄어들 수 있게 한다 */
.container-service > .content-main{flex:1 1 auto;min-width:0;width:100%}
.report a{color:var(--nav-color)}
body{font-family:var(--font-family);color:var(--default-color);background:#fff}

/* hero */
.r-hero{
  display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:16px;
  background:#fff;border-radius:6px;box-shadow:0 0 30px rgba(0,0,0,.1);
  padding:26px 28px 22px;margin-top:12px;
}
.r-hero-main{min-width:0}
.r-hero h1{margin:6px 0 0;font-size:32px;line-height:1.2;font-weight:800;letter-spacing:-.6px;color:var(--nav-color)}
.r-hero h1 .code{font-size:.5em;font-weight:700;letter-spacing:0;color:#888;vertical-align:baseline;margin-left:8px}
.r-hero .ids{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.chip{
  display:inline-flex;align-items:center;padding:2px 10px;border-radius:999px;
  font-size:11.5px;font-weight:700;background:#f3f5f9;color:var(--default-color);
  border:1px solid #e3e8f0;
}
.chip.mkt{background:#eef2fa;color:var(--nav-color);border-color:#d8e0f0}
.r-price{text-align:right;min-width:230px;margin-left:auto}
.r-price .price-row{display:flex;justify-content:flex-end;align-items:baseline;gap:10px}
.r-price .asof{font-size:12.5px;font-weight:600;color:lightgrey;white-space:nowrap;margin-top:4px}
.r-price .price{font-size:34px;font-weight:800;letter-spacing:-.8px;line-height:1.1;color:var(--nav-color)}
.r-price .price span{font-size:17px;font-weight:700;margin-left:2px;color:var(--default-color)}
.r-price .chg{font-size:14.5px;font-weight:700}
.r-price .chg small{font-size:11.5px;font-weight:600;color:#888;margin-left:2px}
.up{color:#C92A2A}.down{color:#1861A8}.flat{color:#888}

.badges{display:flex;flex-wrap:wrap;gap:8px;margin-top:18px;width:100%}
.badge{
  display:inline-flex;align-items:center;gap:7px;padding:6px 12px;border-radius:4px;
  background:#f7f8fb;border:1px solid #e6eaf2;font-size:12.5px;color:var(--default-color);
}
.badge b{color:var(--nav-color);font-weight:700}
.badge .k{font-size:11.5px;color:#888;font-weight:600}
.badge.accent{background:#eef2fa;border-color:#d8e0f0}

.tiles{
  display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;width:100%;
  margin-top:10px;border-top:1px solid #eef1f5;padding-top:9px;
}
.tile{padding:2px 0;min-width:0}
.tile .k{font-size:11.5px;color:#888;font-weight:600;letter-spacing:.2px}
.tile .v{font-size:15.5px;font-weight:700;color:var(--nav-color);margin-top:3px}
.tile .s{font-size:11.5px;color:#888;margin-top:2px}

/* section */
.r-sec{margin-top:34px}
.r-h{display:flex;flex-wrap:wrap;align-items:baseline;gap:10px;margin:0 0 12px}
.r-h h2{
  font-size:17px;margin:0;line-height:1.25;color:var(--nav-color);font-weight:800;
  border-left:4px solid var(--nav-color);padding-left:10px;
}
.r-h .hint{font-size:12px;color:#888}
.r-card{background:#fff;border-radius:6px;box-shadow:0 0 30px rgba(0,0,0,.1)}

/* chart */
.r-chart{padding:16px 16px 6px}
.r-legend{display:flex;flex-wrap:wrap;gap:14px;font-size:11.5px;color:#888;padding:2px 2px 8px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;vertical-align:1px}
#chart{width:100%;height:60dvh}
.chart-fallback{display:none;padding:40px;text-align:center;color:#888;font-size:13px}

/* tech cards */
.r-tech{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}
.r-tcard{padding:18px 18px 16px}
.r-tcard .head{display:flex;align-items:center;justify-content:space-between;gap:8px}
.r-tcard .name{font-size:12.5px;font-weight:700;color:#888}
.r-tcard .state{font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;background:#f3f5f9;color:var(--default-color);white-space:nowrap}
.r-tcard .state.up{background:#fbeeee;color:#C92A2A}
.r-tcard .state.down{background:#eaeff5;color:#1861A8}
.r-tcard .value{font-size:23px;font-weight:800;color:var(--nav-color);margin:10px 0 2px;letter-spacing:-.4px}
.r-tcard .desc{font-size:12.5px;color:var(--default-color);line-height:1.6}
.r-tcard .desc em{font-style:normal;font-weight:700;color:var(--nav-color)}
.r-tcard .desc em.pos{color:#C92A2A}
.r-tcard .desc em.neg{color:#1861A8}
.bar{height:6px;border-radius:999px;background:#eef0f5;position:relative;margin:12px 0 6px;overflow:hidden}
.bar i{position:absolute;top:0;bottom:0;left:0;border-radius:999px;background:linear-gradient(90deg,#8ba0c9,var(--nav-color))}
.bar b{position:absolute;top:-3px;width:2px;height:12px;background:#c3cad6}
.rangerow{display:flex;justify-content:space-between;font-size:11px;color:#aaa;margin:0 0 6px}

/* 기술적 분석 요약: 수익률 섹션과 같은 톤의 6카드 압축 + 상세 팝오버 */
.r-tech6{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}
/* 와이드 화면에서는 수익률 섹션처럼 6개를 한 줄로 */
@media (min-width:1600px){.r-tech6{grid-template-columns:repeat(6,minmax(0,1fr));gap:14px}}
.r-tc{
  position:relative;display:flex;flex-direction:column;min-width:0;text-align:left;
  background:#fff;border:1px solid #eef1f5;border-radius:6px;box-shadow:0 0 30px rgba(0,0,0,.1);
  padding:14px 16px 13px;cursor:pointer;
  -webkit-tap-highlight-color:transparent;-webkit-touch-callout:none;
  user-select:none;touch-action:manipulation;
  transition:border-color .15s ease,box-shadow .15s ease;
}
.r-tc:hover,.r-tc:focus-visible,.r-tc[aria-expanded="true"]{
  border-color:#cdd8ec;box-shadow:0 6px 22px rgba(1,41,112,.14);
}
.r-tc:focus-visible{outline:2px solid #4154f1;outline-offset:2px}
.r-tc-top{display:flex;align-items:center;justify-content:space-between;gap:8px;min-width:0}
.r-tc-k{font-size:11.5px;color:#888;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.r-tc-tag{
  flex:0 0 auto;font-size:10.5px;font-weight:700;padding:2px 7px;border-radius:999px;
  background:#f3f5f9;color:#5b6474;white-space:nowrap;font-style:normal;
}
.r-tc-tag.up{background:#fbeeee;color:#C92A2A}
.r-tc-tag.down{background:#eaeff5;color:#1861A8}
.r-tc-v{
  font-size:20px;font-weight:800;color:var(--nav-color);letter-spacing:-.3px;
  line-height:1.2;margin-top:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
}
.r-tc-s{font-size:11.5px;color:#8a93a6;margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.r-tc-bar{position:relative;height:5px;border-radius:999px;background:#eef0f5;margin-top:9px;overflow:hidden}
.r-tc-bar i{position:absolute;top:0;bottom:0;left:0;border-radius:999px;background:linear-gradient(90deg,#8ba0c9,var(--nav-color))}
.r-tc-bar b{position:absolute;top:-2px;width:1.5px;height:9px;background:#c9d1e0}
/* 공용 팝오버 (body 끝에 하나만 둔다) */
.r-tip{
  position:fixed;left:0;top:0;z-index:1200;
  width:min(320px,calc(100vw - 20px));box-sizing:border-box;
  background:#0e1e3d;color:#fff;border-radius:8px;padding:12px 14px 13px;
  box-shadow:0 14px 34px rgba(6,16,35,.34);
  font-family:var(--font-family);font-size:12.5px;line-height:1.6;font-weight:400;
  opacity:0;visibility:hidden;transform:translateY(-3px);pointer-events:none;
  transition:opacity .13s ease,transform .13s ease,visibility .13s;
}
.r-tip.on{opacity:1;visibility:visible;transform:none}
.r-tip::after{
  content:"";position:absolute;width:9px;height:9px;background:#0e1e3d;
  transform:rotate(45deg);left:var(--ax,24px);margin-left:-4.5px;bottom:-4px;
}
.r-tip.above::after{bottom:auto;top:-4px}
.r-tip-h{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:7px}
.r-tip-h b{font-size:12.5px;font-weight:800;color:#fff;letter-spacing:-.1px}
.r-tip .r-tc-tag{background:rgba(255,255,255,.14);color:#dbe4f5}
.r-tip .r-tc-tag.up{background:rgba(255,120,120,.22);color:#ffb9b9}
.r-tip .r-tc-tag.down{background:rgba(90,160,255,.22);color:#a3c8ff}
.r-tip-rows{display:grid;grid-template-columns:auto minmax(0,1fr);gap:2px 12px}
.r-tip-rows span{color:#9fb0cf;font-size:11.5px;white-space:nowrap}
.r-tip-rows b{color:#fff;font-size:12px;text-align:right;font-variant-numeric:tabular-nums}
.r-tip-note{margin:8px 0 0;padding-top:7px;border-top:1px solid rgba(255,255,255,.12);color:#c7d3e8;font-size:11.5px;line-height:1.6}
.r-tip-note em{font-style:normal;font-weight:700;color:#fff}
.hint-pc{display:inline}

/* returns */
.r-rets{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px}
.r-ret{background:#fff;border-radius:6px;box-shadow:0 0 30px rgba(0,0,0,.1);padding:14px 16px}
.r-ret .k{font-size:11.5px;color:#888;font-weight:600}
.r-ret .v{font-size:17px;font-weight:800;margin-top:4px}

/* tables */
.tablewrap{width:100%;max-width:100%;overflow-x:auto;overflow-y:hidden;background:#fff;border-radius:6px;
  box-shadow:0 0 30px rgba(0,0,0,.1);-webkit-overflow-scrolling:touch;touch-action:pan-x pan-y;
  overscroll-behavior-x:contain}
.tablewrap table{width:100%;min-width:max-content;border-collapse:collapse;font-family:var(--font-family);font-size:12.5px;background:#fff}
.tablewrap thead th{
  position:static;background:var(--nav-color);color:#fff;font-weight:600;font-size:12px;
  padding:10px 12px;text-align:right;white-space:nowrap;border:1px solid #0b2c63;cursor:default;
}
.tablewrap thead th:first-child{text-align:left}
.tablewrap tbody th{
  text-align:left;font-weight:700;color:var(--nav-color);background:#e9ebef;
  white-space:nowrap;padding:9px 12px;border:1px solid #ddd;
}
.tablewrap tbody td{
  padding:9px 12px;text-align:right;white-space:nowrap;border:1px solid #ddd;color:var(--default-color);
}
.tablewrap tbody tr:hover td{background:#f7f9fc}
.tablewrap tbody tr:hover th{background:#e3e6ec}
.tablewrap thead th.est{background:#173b83;color:#fff}
.tablewrap tbody td.est{background:#f4f6fa;color:#666}
.tablewrap td.neg{color:#1861A8}
.flag{font-size:9.5px;font-weight:800;color:#4154f1;margin-left:2px;vertical-align:super}
.unit{font-size:10.5px;color:#999;font-weight:600;margin-left:4px}
.r-note{font-size:11.5px;color:#888;margin:10px 2px 0;line-height:1.7}
.r-note b,.r-note strong{color:var(--default-color)}

/* valuation */
.r-val{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));background:#fff;border-radius:6px;box-shadow:0 0 30px rgba(0,0,0,.1);overflow:hidden}
.r-val .cell{padding:16px;border-right:1px solid #eef1f5;border-bottom:1px solid #eef1f5;min-width:0}
.r-val .cell:nth-child(4n){border-right:0}
.r-val .cell .k{font-size:11.5px;color:#888;font-weight:600}
.r-val .cell .v{font-size:18px;font-weight:800;color:var(--nav-color);margin-top:4px;letter-spacing:-.3px}
.r-val .cell .s{font-size:11px;color:#999;margin-top:2px}
.r-two{display:grid;grid-template-columns:minmax(0,1fr);gap:24px}
/* 그리드/플렉스 아이템의 기본 min-width:auto 는 표의 min-content 폭까지 벌어져
   .tablewrap 이 스크롤할 여지를 없애고 부모(.container overflow:hidden)에서 잘린다 */
.r-two>div{min-width:0}
.r-subhead{display:flex;align-items:baseline;justify-content:space-between;margin:0 2px 8px}
.r-subhead h3{font-size:14px;margin:0;color:var(--nav-color);font-weight:800}
.r-subhead span{font-size:11.5px;color:#888}

/* notice */
.r-notice{
  margin-top:32px;font-family:var(--font-family);font-size:12px;line-height:1.8;color:var(--default-color);
  background:#f7f8fb;border:1px solid #e6eaf2;border-radius:6px;padding:14px 16px;
}
.r-notice b{color:var(--nav-color)}

/* 모바일 차트: TradingView Lightweight Charts */
#chart{position:relative;min-width:0}
.lwc-root{display:flex;flex-direction:column;gap:6px;height:100%;min-height:0}
.lwc-read{border:1px solid #eef1f5;background:#fafbfd;border-radius:6px;padding:7px 9px 8px}
.lwc-read-top{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:5px}
.lwc-date{font-size:11.5px;font-weight:700;color:#777;letter-spacing:.2px}
.lwc-mark{display:flex;align-items:baseline;gap:6px}
.lwc-close{font-size:15px;font-weight:800;color:var(--nav-color);letter-spacing:-.3px}
.lwc-pct{font-size:11.5px;font-weight:700;font-style:normal}
.lwc-pct.up{color:#C92A2A}.lwc-pct.down{color:#1861A8}.lwc-pct.flat{color:#888}
.lwc-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:3px 6px}
.lwc-grid span{display:flex;flex-direction:column;min-width:0}
.lwc-grid .k{font-size:9.5px;color:#aab;font-weight:600;line-height:1.2}
.lwc-grid .v{font-size:11.5px;font-weight:700;color:var(--default-color);line-height:1.3;
  font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lwc-ranges{display:flex;gap:5px}
.lwc-ranges button{flex:1 1 0;height:30px;padding:0 2px;border-radius:5px;cursor:pointer;
  border:1px solid #e2e8f2;background:#f4f6fb;color:var(--default-color);
  font-family:var(--font-family);font-size:11.5px;font-weight:700}
.lwc-ranges button[aria-pressed="true"]{background:var(--nav-color);border-color:var(--nav-color);color:#fff}
.lwc-chart{flex:1 1 auto;min-height:0;position:relative;overflow:hidden}
/* 사이트 CSS 의 td 기본 line-height/인라인 기준선 때문에 차트 캔버스가 아래로 밀려
   하단 시간축이 잘리므로, 캔버스를 블록으로 두고 줄 높이를 없앤다 */
.lwc-chart canvas{display:block;max-width:none;vertical-align:top}
/* 사이트 공통 style.min.css 의 table/th/td 규칙(테두리·패딩)이 라이트차트 내부 표 레이아웃을
   밀어내 하단 시간축이 잘리므로, 차트 영역 안에서만 원래대로 되돌린다 */
.lwc-chart table{width:auto;min-width:0;border-collapse:separate;border-spacing:0;table-layout:auto}
.lwc-chart thead th{position:static;background:none;z-index:auto;cursor:default}
.lwc-chart th,.lwc-chart td{border:0;padding:0;background:none;text-align:left;position:static;
  font-family:var(--font-family);font-size:0;line-height:0;color:inherit;white-space:nowrap}
.lwc-tag{position:absolute;left:5px;top:2px;z-index:2;pointer-events:none;
  font-family:var(--font-family);font-size:9.5px;font-weight:700;color:#8f9aae;letter-spacing:.1px;
  background:rgba(255,255,255,.78);padding:0 3px;border-radius:3px}
.hint-touch{display:none;font-size:11px;color:#9aa3b5}

@media (max-width:1023px){
  .tiles{grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
  .r-tech{grid-template-columns:repeat(2,minmax(0,1fr))}
  .r-tech6{grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
  .r-val{grid-template-columns:repeat(2,minmax(0,1fr))}
  .r-val .cell:nth-child(4n){border-right:1px solid #eef1f5}
  .r-val .cell:nth-child(2n){border-right:0}
  #chart{height:60dvh}
}
@media (max-width:767px){
  .r-hero{padding:20px 18px}
  .r-hero h1{font-size:24px}
  .r-price{text-align:left;min-width:0;margin-left:0;width:100%}
  .r-price .price-row{justify-content:flex-start}
  .r-price .price{font-size:28px}
  .r-tech{grid-template-columns:1fr}
  .r-tech6{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
  .r-tc{padding:12px 12px 11px}
  .r-tc-v{font-size:18px;margin-top:5px}
  .r-tc-s{font-size:11px}
  .r-tc-tag{font-size:10px;padding:2px 6px}
  .hint-pc{display:none}
  .r-rets{grid-template-columns:repeat(3,minmax(0,1fr))}
  .r-val{grid-template-columns:repeat(2,minmax(0,1fr))}
  .r-val .cell:nth-child(2n){border-right:0}
  .tablewrap table{font-size:11.5px}
  .tablewrap thead th,.tablewrap tbody th,.tablewrap tbody td{padding:8px 9px}
  /* 가로로 밀어도 항목 이름(첫 열)은 붙어 있게 (collapse 경계에서는 sticky 가 어긋나므로 separate) */
  .tablewrap table{border-collapse:separate;border-spacing:0}
  .tablewrap tbody td,.tablewrap tbody th{border-width:0 1px 1px 0}
  .tablewrap thead th{border-width:0 1px 0 0}
  .tablewrap thead th:first-child,.tablewrap tbody th{position:sticky;left:0;z-index:2}
  .tablewrap thead th:first-child{z-index:3}
  .tablewrap tbody th{box-shadow:1px 0 0 #d7dbe3}
  .r-chart{padding:12px 10px 4px}
  .hint-touch{display:inline}
  #chart{height:60dvh}
}
"""

PLOTLY_LOCAL = "/src/js/plotly-2.35.2-r0.1.min.js"
PLOTLY_CDN = "https://cdn.plot.ly/plotly-2.35.2.min.js"
# 모바일(<768px) 차트: TradingView Lightweight Charts v5 (Apache-2.0, 무료)
LWC_LOCAL = "/src/js/lightweight-charts-5.3.0.standalone.production.js"
LWC_CDN = "https://unpkg.com/lightweight-charts@5.3.0/dist/lightweight-charts.standalone.production.js"
LWC_CDN2 = "https://cdn.jsdelivr.net/npm/lightweight-charts@5.3.0/dist/lightweight-charts.standalone.production.js"
SITE_URL = "https://labwons.com"
CHART_FONT = '"NanumGothic","Nanum Gothic","Open Sans",sans-serif'

HEADER_HTML = """  <header id="header" class="header">
    <div class="container container-header">
      <a href="/" class="logo d-flex align-items-center me-auto">
        <img src="/src/img/logo-text.png" alt="LAB￦ONS">
      </a>
      <nav id="navmenu" class="navmenu">
        <ul>
          <li><a href="/">시장 지도</a></li>
          <li><a href="/bubble">종목 분포</a></li>
        </ul>
        <i class="mobile-nav-toggle bi bi-list"></i>
      </nav>
    </div>
  </header>"""

FOOTER_HTML = """  <footer id="footer" class="footer">
    <div class="footer-basis container" style="background: white url(/src/img/footer-bg.png) no-repeat right top;">
      <div class="footer-container">
        <div class="footer-info">
          <a href="/" class="logo">
            <img src="/src/img/logo-footer.png" alt="LAB￦ONS">
          </a>
          <p>본 홈페이지는 <b>개인 블로그</b>이며 여기서 취득한 어떤 정보도 법적인 효력을 갖지 못합니다. 모든 투자의 책임은 당사자에게 있습니다. 참고한 정보의 출처는 신뢰할 만하나, 열람 시점이나 제공처의 사정 따라 정보의 정확성이 달라질 수 있습니다.</p>
        </div>

        <div class="footer-links">
          <div class="footer-link">
            <h4>주요 정보 출처</h4>
            <ul>
              <li><i class="bi bi-chevron-right"></i> <a href="http://data.krx.co.kr/contents/MDC/MAIN/main/index.cmd">한국거래소</a></li>
              <li><i class="bi bi-chevron-right"></i> <a href="https://dart.fss.or.kr/">전자공시시스템</a></li>
              <li><i class="bi bi-chevron-right"></i> <a href="https://finance.naver.com/">네이버증권</a></li>
              <li><i class="bi bi-chevron-right"></i> <a href="https://comp.fnguide.com/SVO2/ASP/SVD_main.asp?pGB=1&gicode=A005930&cID=&MenuYn=Y&ReportGB=&NewMenuID=11&stkGb=&strResearchYN=">에프앤가이드</a></li>
              <li><i class="bi bi-chevron-right"></i> <a href="https://news.einfomax.co.kr/">연합인포맥스</a></li>
            </ul>
          </div>

          <div class="footer-link">
            <h4>서비스 바로가기</h4>
            <ul>
              <li><i class="bi bi-chevron-right"></i><a href="/">시장 지도</a></li>
              <li><i class="bi bi-chevron-right"></i><a href="/bubble">종목 분포</a></li>
            </ul>
          </div>
        </div>

        <div class="footer-contact">
          <h4>연락처</h4>
          <p><strong><i class="bi bi-envelope-fill"></i></strong> snob.labwons@gmail.com </p>
        </div>

      </div>
    </div>

    <div class="footer-bottom">
      <div class="copyright">
        &copy; Copyright LAB<strong>￦</strong>ONS. All Rights Reserved
      </div>
      <div class="credits">Designed By. LAB￦ONS</div>
    </div>
  </footer>

  <a href="#" id="scroll-top" class="scroll-top"><i class="bi bi-arrow-up-short"></i></a>"""

AD_LEADERBOARD = """    <section class="section">
      <div class="container container-leaderboard">
        <div class="ad ad-leaderboard">
          <div class="ad-in-leaderboard">
            <ins class="adsbygoogle"
                 style="display:inline-block;width:728px;height:90px"
                 data-ad-client="ca-pub-7507574593260609"
                 data-ad-slot="4759923926">
            </ins>
            <script>
              (adsbygoogle = window.adsbygoogle || []).push({});
            </script>
          </div>
        </div>
      </div>
    </section>"""

AD_SIDEBAR = """        <div class="ad ad-responsive">
          <div class="ad-in-skyscraper">

            <ins class="adsbygoogle"
                 style="display:inline-block;width:160px;height:600px"
                 data-ad-client="ca-pub-7507574593260609"
                 data-ad-slot="8415406752">
            </ins>
            <script>
              (adsbygoogle = window.adsbygoogle || []).push({});
            </script>

          </div>
          <div class="ad-in-display-mobile">

            <ins class="adsbygoogle"
                 style="display:block"
                 data-ad-client="ca-pub-7507574593260609"
                 data-ad-slot="9007042504"
                 data-ad-format="auto"
                 data-full-width-responsive="true">
            </ins>
            <script>
              (adsbygoogle = window.adsbygoogle || []).push({});
            </script>

          </div>
        </div>"""

AD_CONTENT = """    <section class="section section-flow">
      <div class="container container-service margin-bottom-60px">
        <div class="ad ad-content">
          <div class="ad-in-display">

            <ins class="adsbygoogle"
                 style="display:block"
                 data-ad-client="ca-pub-7507574593260609"
                 data-ad-slot="9705057757"
                 data-ad-format="auto"
                 data-full-width-responsive="true">
            </ins>
            <script>
              (adsbygoogle = window.adsbygoogle || []).push({});
            </script>

          </div>
        </div>
      </div>
    </section>"""


def _tile(k: str, v: str, s: str = "") -> str:
    sub = f'<div class="s">{esc(s)}</div>' if s else ""
    return (
        f'<div class="tile"><div class="k">{esc(k)}</div>'
        f'<div class="v">{esc(v)}</div>{sub}</div>'
    )


def _tiles(info: TickerInfo, tech: dict[str, Any], fund: dict[str, Any] | None) -> str:
    nums = (fund or {}).get("numbers") or {}
    close = tech["last"]
    shares = nums.get("sharesOutstanding")
    floating_shares = nums.get("sharesFloating")
    floating_rate = nums.get("sharesFloatingRate")
    cap = close * shares if shares else None
    volume = tech.get("vol_last")
    ratio = turnover_ratio(volume, floating_shares)
    # 2컬럼 × 3행: [시가총액|52주] → [발행주식수(유동주식비율)|거래량(회전율)] → [외국인|배당]
    items = [
        ("시가총액", fmt_cap(cap), ""),
        (
            "52주 최고 / 최저",
            f"{fmt_price_won(tech['high52'])} / {fmt_price_won(tech['low52'])}",
            "",
        ),
        (
            "발행주식수",
            fmt_shares(shares),
            f"유동주식비율 {fmt_pct(floating_rate, 1)}" if floating_rate is not None else "",
        ),
        ("거래량", fmt_shares(volume), fmt_turnover(ratio)),
        ("외국인 지분율", fmt_pct(nums.get("foreignRate"), 2), ""),
        ("배당수익률", fmt_pct(nums.get("fiscalDividendYield"), 2), f"DPS {fmt_price(nums.get('fiscalDps'))}원"),
    ]
    return "".join(
        '<div class="tile tile-empty" aria-hidden="true"></div>' if item is None else _tile(*item)
        for item in items
    )


def _hero(info: TickerInfo, tech: dict[str, Any], fund: dict[str, Any] | None) -> str:
    chg, chg_pct = tech["change"], tech["change_pct"]
    asof_date = tech.get("asof_date")
    asof_text = f"{_date_ymd(asof_date)} 15:30 기준" if asof_date else ""

    return f"""
      <div class="r-hero">
        <div class="r-hero-main">
          <div class="ids">
            <span class="chip mkt">{esc(info.market)}</span>
            <span class="chip">{esc(sector_text(info.ticker))}</span>
          </div>
          <h1>{esc(info.name)}<span class="code">{esc(info.ticker)}</span></h1>
        </div>
        <div class="r-price">
          <div class="price-row">
            <div class="price">{fmt_price(tech['last'])}<span>원</span></div>
            <div class="chg {tone(chg)}">{chg:+,.0f}원 ({fmt_pct(chg_pct, 2, sign=True)})</div>
          </div>
          <div class="asof">{esc(asof_text)}</div>
        </div>
        <div class="tiles">{_tiles(info, tech, fund)}</div>
      </div>"""


def _bar(value: float, scale: bool = False) -> str:
    cls = "bar" if not scale else "bar scale"
    ticks = '<b style="left:30%"></b><b style="left:70%"></b>' if scale else ""
    out = f'<div class="{cls}"><i style="width:{max(0.0, min(100.0, value)):.1f}%"></i>{ticks}</div>'
    if scale:
        out += '<div class="rangerow"><span>0</span><span>50</span><span>100</span></div>'
    return out


def _tech_cards_deprecated(tech: dict[str, Any]) -> str:
    """(구) 기술적 분석 카드 — 상세 설명이 카드 표면에 항상 노출되던 3열 카드.

    2026-12-07 수익률 섹션과 같은 6카드 압축 + 툴팁 방식(`_tech_cards`)으로 교체하며
    사용자 규칙에 따라 원본을 `_deprecated` 로 보존한다. 호출되지 않는다.
    """
    cards = []

    ma = tech["ma"]
    ma_rows = " · ".join(f"MA{k} {fmt_price(v)}" for k, v in ma.items() if v is not None)
    above_txt = "·".join(f"MA{n}" for n in tech["above"]) if tech["above"] else "없음"
    ma20_diff = (tech["last"] / ma["20"] - 1.0) * 100.0 if ma.get("20") else None
    below = [f"MA{n}" for n in ("5", "20", "60", "120") if ma.get(n) is not None and tech["last"] < ma[n]]
    pos_txt = f"종가가 <em>{esc(above_txt)}</em> 위" if tech["above"] else "종가가 모든 이평선 아래"
    if below:
        pos_txt += f", <em>{esc('·'.join(below))}</em> 아래"
    cards.append(
        {
            "name": "이동평균 추세",
            "state": tech["alignment"],
            "state_tone": "up" if tech["trend"] == "상승" else ("down" if tech["trend"] == "하락" else ""),
            "value": f"MA20 대비 {fmt_pct(ma20_diff, 1, sign=True)}" if ma20_diff is not None else DASH,
            "desc": f"{pos_txt}에 있습니다. 단기·장기 배열은 <em>{esc(tech['ordered'] or '판단 불가')}</em>.<br>"
                    f"<span style='color:#999'>{esc(ma_rows)}</span>",
        }
    )

    rsi = tech["rsi"]
    rsi_pos = max(0.0, min(100.0, rsi or 0))
    tone_rsi = "down" if (rsi or 50) >= 70 else ("up" if (rsi or 50) <= 30 else "")
    cards.append(
        {
            "name": "RSI(14)",
            "state": tech["rsi_state"],
            "state_tone": tone_rsi,
            "value": fmt_num(rsi, 1),
            "bar": rsi_pos,
            "scale": True,
            "desc": "70 이상은 과매수, 30 이하는 과매도 구간입니다. "
                    f"현재 <em>{esc(tech['rsi_state'])}</em> 구간입니다.",
        }
    )

    cross = tech["cross"]
    if cross == "golden":
        cross_txt, cross_tone = f"골든크로스 후 {tech['cross_days']}거래일", "up"
    elif cross == "dead":
        cross_txt, cross_tone = f"데드크로스 후 {tech['cross_days']}거래일", "down"
    else:
        cross_txt, cross_tone = "크로스 없음", ""
    hist_cls = "pos" if (tech["hist"] or 0) > 0 else ("neg" if (tech["hist"] or 0) < 0 else "")
    cards.append(
        {
            "name": "MACD(12, 26, 9)",
            "state": cross_txt,
            "state_tone": cross_tone,
            "value": fmt_num(tech["macd"], 0),
            "desc": f"MACD <em>{fmt_num(tech['macd'], 0)}</em> / Signal <em>{fmt_num(tech['signal'], 0)}</em> / "
                    f"Histogram <em class='{hist_cls}'>{fmt_num(tech['hist'], 0)}</em>.",
        }
    )

    pctb = tech["bb_pctb"]
    cards.append(
        {
            "name": "볼린저밴드(20, 2σ)",
            "state": tech["bb_state"],
            "state_tone": "up" if (pctb or 50) >= 80 else ("down" if (pctb or 50) <= 20 else ""),
            "value": fmt_pct(pctb, 0) if pctb is not None else DASH,
            "bar": max(0.0, min(100.0, pctb or 0)),
            "scale": True,
            "desc": f"밴드 내 위치(%B) <em>{fmt_pct(pctb, 1)}</em>, 밴드 폭 <em>{fmt_pct(tech['bb_width'], 1)}</em>. "
                    f"상단 {fmt_price(tech['bb_upper'])} / 하단 {fmt_price(tech['bb_lower'])}원.",
        }
    )

    pos52 = tech["pos52"]
    from_high = (tech["last"] / tech["high52"] - 1.0) * 100.0 if tech["high52"] else None
    cards.append(
        {
            "name": "52주 범위",
            "state": f"고점 대비 {fmt_pct(from_high, 1, sign=True)}",
            "state_tone": "down" if (from_high or 0) < -20 else "",
            "value": fmt_pct(pos52, 0) if pos52 is not None else DASH,
            "bar": max(0.0, min(100.0, pos52 or 0)),
            "scale": True,
            "desc": f"최저 <em>{fmt_price(tech['low52'])}</em> ↔ 최고 <em>{fmt_price(tech['high52'])}</em>원 범위에서의 위치입니다. "
                    f"고점 대비 낙폭 <em>{fmt_pct(from_high, 1, sign=True)}</em>.",
        }
    )

    ratio = tech["vol_ratio"]
    cards.append(
        {
            "name": "거래량",
            "state": "급증" if (ratio or 0) >= 2 else ("증가" if (ratio or 0) >= 1.3 else ("감소" if (ratio or 0) <= 0.7 else "평균권")),
            "state_tone": "",
            "value": f"{ratio:.2f}배" if ratio else DASH,
            "desc": f"당일 <em>{fmt_int(tech['vol_last'])}주</em> / 20일 평균 <em>{fmt_int(tech['vol_avg20'])}주</em>.<br>"
                    f"<span style='color:#999'>20일 연환산 변동성 {fmt_pct(tech['vol20a'], 1)} · ATR(14) {fmt_pct(tech['atr_pct'], 2)}</span>",
        }
    )

    out = []
    for c in cards:
        bar = _bar(c["bar"], bool(c.get("scale"))) if "bar" in c else ""
        out.append(
            f"""<div class="r-card r-tcard">
        <div class="head"><span class="name">{esc(c['name'])}</span>
        <span class="state {c['state_tone']}">{esc(c['state'])}</span></div>
        <div class="value">{esc(c['value'])}</div>
        {bar}
        <div class="desc">{c['desc']}</div>
      </div>"""
        )
    return "\n".join(out)


def _tech_tip(
    name: str,
    tag: str,
    tag_tone: str,
    rows: list[tuple[str, str]],
    note: str,
) -> str:
    """카드 상세 팝오버 내용(제목 + 지표 표 + 해설). note 는 호출부에서 만든 신뢰된 HTML."""
    tone_cls = f" {tag_tone}" if tag_tone else ""
    cells = "".join(f"<span>{esc(k)}</span><b>{esc(v)}</b>" for k, v in rows)
    return (
        f'<div class="r-tip-h"><b>{esc(name)}</b>'
        f'<i class="r-tc-tag{tone_cls}">{esc(tag)}</i></div>'
        f'<div class="r-tip-rows">{cells}</div>'
        f'<p class="r-tip-note">{note}</p>'
    )


def _tech_card(
    label: str,
    tag: str,
    tag_tone: str,
    value: str,
    sub: str,
    tip: str,
    bar: float | None = None,
    ticks: tuple[float, ...] = (),
) -> str:
    """압축 카드 한 장. 상세(tip)는 `.r-tc-tp` 에 숨겨 두고 JS 가 팝오버로 옮겨 그린다."""
    tone_cls = f" {tag_tone}" if tag_tone else ""
    bar_html = ""
    if bar is not None:
        marks = "".join(f'<b style="left:{t}%"></b>' for t in ticks)
        width = max(0.0, min(100.0, bar))
        bar_html = f'<div class="r-tc-bar"><i style="width:{width:.1f}%"></i>{marks}</div>'
    sub_html = f'<div class="r-tc-s">{esc(sub)}</div>' if sub else ""
    return (
        '<div class="r-tc" role="button" tabindex="0" aria-expanded="false" aria-haspopup="true">'
        f'<div class="r-tc-top"><span class="r-tc-k">{esc(label)}</span>'
        f'<span class="r-tc-tag{tone_cls}">{esc(tag)}</span></div>'
        f'<div class="r-tc-v">{esc(value)}</div>{sub_html}{bar_html}'
        f'<div class="r-tc-tp" hidden>{tip}</div>'
        "</div>"
    )


def _tech_cards(tech: dict[str, Any]) -> str:
    """기술적 분석 요약 — 수익률 섹션과 같은 톤의 6개 압축 카드.

    카드 표면에는 라벨·상태·핵심 수치만 두고, 자세한 해설과 세부 수치는 `.r-tc-tp` 에
    숨겨 마우스 hover / 키보드 focus / 모바일 탭·꾹 누르기 때 공용 팝오버(#techTip)로 띄운다.
    6개 지표: 이동평균, RSI(14), MACD(12,26,9), 볼린저밴드(20,2σ), 52주 범위, 거래량.
    """
    cards: list[str] = []

    # 1) 이동평균 추세
    ma = tech["ma"]
    ma20 = ma.get("20")
    ma20_diff = (tech["last"] / ma20 - 1.0) * 100.0 if ma20 else None
    above = tech["above"] or []
    if len(above) == 4:
        pos_short = "이평선 전체 위"
    elif not above:
        pos_short = "이평선 전체 아래"
    else:
        pos_short = "·".join(f"MA{n}" for n in above) + " 위"
    align = tech["alignment"]
    tone_ma = "up" if tech["trend"] == "상승" else ("down" if tech["trend"] == "하락" else "")
    ma_rows = [(f"MA{n}", fmt_price_won(ma.get(n))) for n in ("5", "20", "60", "120")]
    ma_rows.append(("현재가", fmt_price_won(tech["last"])))
    ma_rows.append(("배열", tech["ordered"] or "판단 불가"))
    cards.append(
        _tech_card(
            "이동평균", align, tone_ma,
            f"MA20 {fmt_pct(ma20_diff, 1, sign=True)}" if ma20_diff is not None else DASH,
            pos_short,
            _tech_tip(
                "이동평균 추세", align, tone_ma, ma_rows,
                f"{esc(pos_short)}에 있습니다. 단기·장기 배열은 <em>{esc(tech['ordered'] or '판단 불가')}</em>입니다. "
                "MA20 대비 이격은 단기 과열·과매도의 참고 지표입니다.",
            ),
        )
    )

    # 2) RSI(14)
    rsi = tech["rsi"]
    tone_rsi = "down" if (rsi or 50) >= 70 else ("up" if (rsi or 50) <= 30 else "")
    cards.append(
        _tech_card(
            "RSI(14)", tech["rsi_state"], tone_rsi, fmt_num(rsi, 1), "30 / 70 기준",
            _tech_tip(
                "RSI(14)", tech["rsi_state"], tone_rsi,
                [("RSI", fmt_num(rsi, 1)), ("판단", tech["rsi_state"]), ("기준", "과매수 70 · 과매도 30")],
                "70 이상은 과매수, 30 이하는 과매도 구간입니다. "
                f"현재 <em>{esc(tech['rsi_state'])}</em> 구간입니다.",
            ),
            bar=rsi, ticks=(30, 70),
        )
    )

    # 3) MACD(12, 26, 9)
    cross = tech["cross"]
    if cross == "golden":
        cross_txt, cross_tone = "골든크로스", "up"
        cross_full = f"골든크로스 후 {tech['cross_days']}거래일"
    elif cross == "dead":
        cross_txt, cross_tone = "데드크로스", "down"
        cross_full = f"데드크로스 후 {tech['cross_days']}거래일"
    else:
        cross_txt, cross_tone = "크로스 없음", ""
        cross_full = "크로스 없음"
    hist = tech["hist"]
    cards.append(
        _tech_card(
            "MACD", cross_txt, cross_tone, fmt_num(tech["macd"], 0),
            f"Hist {fmt_num(hist, 0)}",
            _tech_tip(
                "MACD(12, 26, 9)", cross_txt, cross_tone,
                [("MACD", fmt_num(tech["macd"], 0)), ("Signal", fmt_num(tech["signal"], 0)),
                 ("Histogram", fmt_num(hist, 0)), ("크로스", cross_full)],
                "MACD 가 Signal 을 위로 넘으면 골든크로스, 아래로 넘으면 데드크로스입니다. "
                "Histogram 이 양수면 상승 모멘텀이 커지는 구간입니다.",
            ),
        )
    )

    # 4) 볼린저밴드(20, 2σ)
    pctb = tech["bb_pctb"]
    tone_bb = "up" if (pctb or 50) >= 80 else ("down" if (pctb or 50) <= 20 else "")
    cards.append(
        _tech_card(
            "볼린저밴드", tech["bb_state"], tone_bb,
            f"%B {fmt_pct(pctb, 0)}" if pctb is not None else DASH,
            f"밴드 폭 {fmt_pct(tech['bb_width'], 1)}",
            _tech_tip(
                "볼린저밴드(20, 2σ)", tech["bb_state"], tone_bb,
                [("%B (밴드 내 위치)", fmt_pct(pctb, 1)), ("밴드 폭", fmt_pct(tech["bb_width"], 1)),
                 ("상단", fmt_price_won(tech["bb_upper"])), ("하단", fmt_price_won(tech["bb_lower"]))],
                "%B 는 하단 0%, 상단 100% 기준의 위치입니다. 80% 이상은 상단 근접, 20% 이하는 하단 근접으로 봅니다.",
            ),
            bar=pctb, ticks=(20, 80),
        )
    )

    # 5) 52주 범위
    pos52 = tech["pos52"]
    from_high = (tech["last"] / tech["high52"] - 1.0) * 100.0 if tech["high52"] else None
    if (pos52 or 0) >= 80:
        pos_tag, pos_tone = "고점권", "up"
    elif (pos52 or 100) <= 20:
        pos_tag, pos_tone = "저점권", "down"
    else:
        pos_tag, pos_tone = "중간권", ""
    cards.append(
        _tech_card(
            "52주 범위", pos_tag, pos_tone,
            fmt_pct(pos52, 0) if pos52 is not None else DASH,
            f"고점 대비 {fmt_pct(from_high, 1, sign=True)}",
            _tech_tip(
                "52주 범위", pos_tag, pos_tone,
                [("최고", fmt_price_won(tech["high52"])), ("최저", fmt_price_won(tech["low52"])),
                 ("현재가", fmt_price_won(tech["last"])), ("범위 내 위치", fmt_pct(pos52, 1)),
                 ("고점 대비", fmt_pct(from_high, 1, sign=True))],
                "최근 1년 최저가 0%, 최고가 100% 기준으로 현재가의 위치를 나타냅니다. "
                "고점 대비 낙폭이 -20% 를 넘으면 조정 국면으로 봅니다.",
            ),
            bar=pos52,
        )
    )

    # 6) 거래량
    ratio = tech["vol_ratio"]
    if (ratio or 0) >= 2:
        vol_tag = "급증"
    elif (ratio or 0) >= 1.3:
        vol_tag = "증가"
    elif (ratio or 0) <= 0.7:
        vol_tag = "감소"
    else:
        vol_tag = "평균권"
    cards.append(
        _tech_card(
            "거래량", vol_tag, "",
            f"{ratio:.2f}배" if ratio else DASH,
            f"20일 평균 {fmt_shares(tech['vol_avg20'])}",
            _tech_tip(
                "거래량", vol_tag, "",
                [("당일", f"{fmt_int(tech['vol_last'])}주"),
                 ("20일 평균", f"{fmt_int(tech['vol_avg20'])}주"),
                 ("평균 대비", f"{ratio:.2f}배" if ratio else DASH),
                 ("20일 변동성", fmt_pct(tech["vol20a"], 1)),
                 ("ATR(14)", fmt_pct(tech["atr_pct"], 2))],
                "당일 거래량을 20일 평균과 비교한 배율입니다. 2배 이상은 급증, 0.7배 이하는 감소로 봅니다. "
                f"20일 연환산 변동성 <em>{esc(fmt_pct(tech['vol20a'], 1))}</em>.",
            ),
        )
    )

    return "\n".join(cards)


def _returns_strip(tech: dict[str, Any]) -> str:
    cells = []
    for k, v in tech["returns"].items():
        cells.append(
            f'<div class="r-ret"><div class="k">{esc(k)} 수익률</div>'
            f'<div class="v {tone(v)}">{fmt_pct(v, 2, sign=True)}</div></div>'
        )
    return "".join(cells)


def _statement_table(st: dict[str, Any] | None, max_cols: int) -> str:
    if not st:
        return '<div class="r-note">재무제표 데이터를 가져오지 못했습니다.</div>'
    periods = st["periods"][-max_cols:]
    rows = st["rows"]
    if not periods:
        return '<div class="r-note">재무제표 데이터가 없습니다.</div>'

    head_cells = ["<th>항목</th>"]
    for p in periods:
        flag = f'<span class="flag">({p["flag"]})</span>' if p["flag"] else ""
        cls = ' class="est"' if p["flag"] else ""
        head_cells.append(f'<th{cls}>{esc(p["label"])}{flag}</th>')
    head = "".join(head_cells)

    body = []
    offset = len(st["periods"]) - len(periods)
    for r in rows:
        unit = f'<span class="unit">{esc(r["unit"])}</span>'
        tds = []
        for i, v in enumerate(r["values"][offset:]):
            est = bool(periods[i]["flag"])
            cls = "est" if est else ""
            if v is None:
                txt = DASH
            elif r["unit"] in ("%", "배"):
                txt = f"{v:,.2f}" if abs(v) < 1000 else f"{v:,.1f}"
            else:
                txt = f"{v:,.0f}"
            if v is not None and v < 0 and r["unit"] in ("억원", "%"):
                cls = (cls + " neg").strip()
            attr = f' class="{cls}"' if cls else ""
            tds.append(f"<td{attr}>{txt}</td>")
        body.append(f"<tr><th>{esc(r['label'])}{unit}</th>{''.join(tds)}</tr>")

    return (
        '<div class="tablewrap"><table><thead><tr>' + head + "</tr></thead><tbody>"
        + "".join(body) + "</tbody></table></div>"
    )


def _valuation_grid(fund: dict[str, Any] | None, tech: dict[str, Any]) -> str:
    if not fund:
        return '<div class="r-note">기본적 분석 데이터를 가져오지 못했습니다. (FnGuide 응답 없음)</div>'
    n = fund["numbers"]
    fy = fund.get("latest_fy") or {}
    close = tech["last"]
    shares = n.get("sharesOutstanding")
    cap = close * shares if shares else None
    fy_label = f"{fy.get('period', '')[:4]} 결산" if fy.get("period") else "최근 결산"

    def cell(k: str, v: str, s: str = "") -> str:
        return (
            f'<div class="cell"><div class="k">{esc(k)}</div>'
            f'<div class="v">{esc(v)}</div><div class="s">{esc(s)}</div></div>'
        )

    cells = [
        cell("PER", fmt_num(n.get("fiscalPe"), 2), fy_label + " EPS 기준"),
        cell("Fwd PER", fmt_num(n.get("forwardPe"), 2), "추정 12개월 EPS 기준"),
        cell("업종 PER", fmt_num(n.get("industryPe"), 2), "동종 업종 평균"),
        cell("PBR", fmt_num(n.get("fiscalPriceToBook"), 2), f"BPS {fmt_price(fy.get('bps') or n.get('BPS'))}원"),
        cell("ROE", fmt_pct(n.get("returnOnEquity"), 2), f"ROA {fmt_pct(n.get('returnOnAsset'), 2)}"),
        cell("배당수익률", fmt_pct(n.get("fiscalDividendYield"), 2),
             f"DPS {fmt_price(n.get('fiscalDps'))}원 · 성향 {fmt_pct(n.get('fiscalPayoutRatio'), 1)}"),
        cell("목표주가", f"{fmt_price(n.get('targetPrice'))}원",
             f"현재가 대비 {fmt_pct((n['targetPrice'] / close - 1) * 100, 1, sign=True) if n.get('targetPrice') else DASH}"),
        cell("투자의견 / 추정기관", f"{fmt_num(n.get('estimation'), 1)} / {fmt_int(n.get('nOfEstimations'))}곳", "5점 척도 · 컨센서스"),
        cell("시가총액", fmt_cap(cap), f"종가 {fmt_price(close)}원 기준"),
        cell("발행주식수", fmt_shares(shares), f"유동주식비율 {fmt_pct(n.get('sharesFloatingRate'), 1)}"),
        cell("외국인 지분율", fmt_pct(n.get("foreignRate"), 2), f"52주 베타 {fmt_num(n.get('beta'), 2)}"),
        cell("부채비율", fmt_pct(fy.get("debt_ratio") or n.get("fiscalDebtRatio"), 2),
             f"자본총계 {fmt_eok(fy.get('equity') or n.get('fiscalCapital'))}"),
        cell("EPS", fmt_price(fy.get("eps") or n.get("fiscalEps")), fy_label),
        cell("BPS", fmt_price(fy.get("bps")), fy_label),
        cell("추정 EPS", fmt_price(n.get("estimatedEps")), f"추정 PER {fmt_num(n.get('estimatedPe'), 2)}"),
        cell("최근 12M 매출", fmt_eok(n.get("trailingRevenue")), f"영업이익률 {fmt_pct(n.get('trailingProfitRate'), 1)} (TTM)"),
    ]
    return '<div class="r-val">' + "".join(cells) + "</div>"


def _payload(info: TickerInfo, df: pd.DataFrame, ind: dict[str, Any], tech: dict[str, Any]) -> dict[str, Any]:
    def arr(series: pd.Series, digits: int = 2) -> list[float | None]:
        out = []
        for v in series.tolist():
            f = _num(v)
            out.append(None if f is None else round(f, digits))
        return out

    dates = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in df.index]
    return {
        "dates": dates,
        "open": arr(df["시가"].astype(float), 0),
        "high": arr(df["고가"].astype(float), 0),
        "low": arr(df["저가"].astype(float), 0),
        "close": arr(df["종가"].astype(float), 0),
        "volume": arr(df["거래량"].astype(float), 0),
        "ma5": arr(ind["ma5"], 0),
        "ma20": arr(ind["ma20"], 0),
        "ma60": arr(ind["ma60"], 0),
        "ma120": arr(ind["ma120"], 0),
        "bbu": arr(ind["bbu"], 0),
        "bbm": arr(ind["bbm"], 0),
        "bbl": arr(ind["bbl"], 0),
        "rsi": arr(ind["rsi"], 2),
        "macd": arr(ind["macd"], 1),
        "signal": arr(ind["signal"], 1),
        "hist": arr(ind["hist"], 1),
        "vol20": arr(ind["vol20"], 0),
        "name": info.name,
        "ticker": info.ticker,
    }


CHART_JS = r"""
<script>
(function(){
  var D = __DATA__;
  var CFG = {
    plotlyLocal: '__PLOTLY_LOCAL__',
    plotlyCdn: '__PLOTLY_CDN__',
    lwcLocal: '__LWC_LOCAL__',
    lwcCdns: ['__LWC_CDN__', '__LWC_CDN2__'],
    font: '__CHART_FONT__'
  };
  var el = document.getElementById('chart');
  var fb = document.getElementById('chartFallback');
  if (!el) { return; }

  var UP = '#C92A2A', DOWN = '#1861A8';
  var MA1 = '#012970', MA2 = '#4154f1', MA3 = '#20c997';
  var BB = '#c9d1e0', GRID = '#eef1f5', GRID2 = '#f5f7fb', AXIS = '#e6eaf2';
  var N = (D.dates || []).length;

  var mode = '';            // '' | 'plotly' | 'lwc'
  var bootToken = 0;
  var figLWC = null;
  var figRO = null;
  var resizeLWC = null;
  var plotlyDrawn = false;
  var retryTimer = null;

  function isMobile(){ return window.matchMedia('(max-width: 767px)').matches; }

  function showFallback(msg){
    if (fb){ fb.style.display = 'block'; if (msg) { fb.textContent = msg; } }
    el.style.display = 'none';
  }

  function reset(){
    bootToken++;
    if (figRO){ try { figRO.disconnect(); } catch(e){} }
    figRO = null;
    if (figLWC){ try { figLWC.remove(); } catch(e){} }
    figLWC = null;
    resizeLWC = null;
    if (plotlyDrawn && window.Plotly){ try { Plotly.purge(el); } catch(e){} }
    plotlyDrawn = false;
    el.innerHTML = '';
    el.style.display = '';
    if (fb) { fb.style.display = 'none'; }
  }

  function loadScript(urls, ok, fail){
    var i = 0;
    function next(){
      if (i >= urls.length){ fail(); return; }
      var s = document.createElement('script');
      s.src = urls[i++];
      s.async = true;
      s.onload = function(){ ok(); };
      s.onerror = function(){
        if (s.parentNode) { s.parentNode.removeChild(s); }
        next();
      };
      document.head.appendChild(s);
    }
    next();
  }

  /* ---------------- 값 포맷 ---------------- */
  function nf(v, d){
    if (v === null || v === undefined || !isFinite(v)) { return '–'; }
    var f = d || 0;
    return Number(v).toLocaleString('ko-KR', {minimumFractionDigits: f, maximumFractionDigits: f});
  }
  function pct(v){
    if (v === null || v === undefined || !isFinite(v)) { return '–'; }
    return (v > 0 ? '+' : '') + Number(v).toFixed(2) + '%';
  }
  function tone(v){
    if (v === null || v === undefined || !isFinite(v) || v === 0) { return 'flat'; }
    return v > 0 ? 'up' : 'down';
  }
  function isNum(v){ return v !== null && v !== undefined && isFinite(v); }

  /* ======================================================================
     데스크톱(>= 768px): Plotly
     ====================================================================== */
  function drawPlotly(){
    if (typeof Plotly === 'undefined') { render('lwc', 1); return; }
    try {
      plotlyDrawn = true;
      var volMan = D.volume.map(function(v){ return v === null ? null : v / 10000; });
      var volAvgMan = D.vol20.map(function(v){ return v === null ? null : v / 10000; });
      var barColor = D.close.map(function(c, i){
        var o = D.open[i];
        if (c === null || o === null) { return '#c9cedb'; }
        return c >= o ? UP : DOWN;
      });
      var histColor = D.hist.map(function(v){
        if (v === null) { return '#c9cedb'; }
        return v >= 0 ? UP : DOWN;
      });

      var traces = [
        {type:'candlestick', x:D.dates, open:D.open, high:D.high, low:D.low, close:D.close,
          name:'주가', xaxis:'x', yaxis:'y',
          increasing:{line:{color:UP,width:1}, fillcolor:UP},
          decreasing:{line:{color:DOWN,width:1}, fillcolor:DOWN},
          hoverlabel:{namelength:0}},
        {type:'scatter', mode:'lines', x:D.dates, y:D.bbu, name:'BB 상단', xaxis:'x', yaxis:'y',
          line:{color:'#c9d1e0', width:1, dash:'dot'}, hoverinfo:'skip'},
        {type:'scatter', mode:'lines', x:D.dates, y:D.bbl, name:'BB 하단', xaxis:'x', yaxis:'y',
          line:{color:'#c9d1e0', width:1, dash:'dot'}, fill:'tonexty',
          fillcolor:'rgba(1,41,112,0.05)', hoverinfo:'skip'},
        {type:'scatter', mode:'lines', x:D.dates, y:D.ma20, name:'MA20', xaxis:'x', yaxis:'y',
          line:{color:MA1, width:1.4}},
        {type:'scatter', mode:'lines', x:D.dates, y:D.ma60, name:'MA60', xaxis:'x', yaxis:'y',
          line:{color:MA2, width:1.4}},
        {type:'scatter', mode:'lines', x:D.dates, y:D.ma120, name:'MA120', xaxis:'x', yaxis:'y',
          line:{color:MA3, width:1.4}},
        {type:'bar', x:D.dates, y:volMan, name:'거래량', xaxis:'x2', yaxis:'y2',
          marker:{color:barColor}, hovertemplate:'%{x|%Y-%m-%d}<br>%{y:,.0f}만주<extra></extra>'},
        {type:'scatter', mode:'lines', x:D.dates, y:volAvgMan, name:'20일 평균', xaxis:'x2', yaxis:'y2',
          line:{color:'#8a90a6', width:1, dash:'dot'}, hovertemplate:'20일 평균 %{y:,.0f}만주<extra></extra>'},
        {type:'scatter', mode:'lines', x:D.dates, y:D.rsi, name:'RSI(14)', xaxis:'x3', yaxis:'y3',
          line:{color:'#7c4dff', width:1.4}},
        {type:'bar', x:D.dates, y:D.hist, name:'MACD Hist', xaxis:'x4', yaxis:'y4',
          marker:{color:histColor}, opacity:0.55, hoverinfo:'skip'},
        {type:'scatter', mode:'lines', x:D.dates, y:D.macd, name:'MACD', xaxis:'x4', yaxis:'y4',
          line:{color:MA1, width:1.4}},
        {type:'scatter', mode:'lines', x:D.dates, y:D.signal, name:'Signal', xaxis:'x4', yaxis:'y4',
          line:{color:'#eb6b34', width:1.4}}
      ];

      var isNarrow = window.innerWidth < 768;
      var n = D.dates.length;
      var from = isNarrow ? Math.max(0, n - 90) : Math.max(0, n - 140);
      var xr = [D.dates[from], D.dates[n - 1]];
      // #chart 의 CSS 높이(60dvh)를 그대로 쓴다. 높이가 0으로 읽히면 60dvh 로 계산.
      var chartH = el.clientHeight || Math.round(window.innerHeight * 0.6);

      var baseX = {type:'date', gridcolor:GRID, zeroline:false, showspikes:true,
                    spikecolor:'#98a3b8', spikethickness:1, spikedash:'dot', spikemode:'across'};

      var layout = {
        height: chartH,
        margin: {l: isNarrow ? 58 : 29, r:isNarrow ? 50 : 64, t:44, b:36},
        paper_bgcolor:'#fff', plot_bgcolor:'#fff',
        font:{family:CFG.font, size:11, color:'#444444'},
        showlegend:false,
        dragmode: isNarrow ? false : 'pan',
        hovermode:'x',
        hoverlabel:{bgcolor:'#fff', bordercolor:'#d9dde8', font:{size:11, color:'#222222'}},
        xaxis: Object.assign({}, baseX, {domain:[0,1], anchor:'y', showticklabels:false,
          range:xr, rangeslider:{visible:false},
          rangeselector:{x:0, y:1.06, xanchor:'left', yanchor:'top', font:{size:10},
            bgcolor:'#f4f6fb', activecolor:'#e3e9f6', bordercolor:'#e2e8f2',
            buttons:[{count:1,label:'1M',step:'month',stepmode:'backward'},
                     {count:3,label:'3M',step:'month',stepmode:'backward'},
                     {count:6,label:'6M',step:'month',stepmode:'backward'},
                     {count:1,label:'1Y',step:'year',stepmode:'backward'},
                     {step:'all',label:'전체'}]}}),
        yaxis: {domain:[0.517,1], anchor:'x',
          gridcolor:GRID, zeroline:false, tickformat:',.0f', side:'right', tickfont:{size:10}},
        xaxis2: Object.assign({}, baseX, {domain:[0,1], anchor:'y2', matches:'x', showticklabels:false, range:xr}),
        yaxis2: {domain:[0.3965,0.477], anchor:'x2',
          gridcolor:GRID, zeroline:false, tickformat:',.0f', side:'right', tickfont:{size:10}},
        xaxis3: Object.assign({}, baseX, {domain:[0,1], anchor:'y3', matches:'x', showticklabels:false, range:xr}),
        yaxis3: {domain:[0.23575,0.3565], anchor:'x3',
          gridcolor:GRID, zeroline:false, range:[0,100], tickvals:[0,30,50,70,100],
          side:'right', tickfont:{size:10}},
        xaxis4: Object.assign({}, baseX, {domain:[0,1], anchor:'y4', matches:'x', range:xr,
          tickformat:'%y.%m', tickfont:{size:10}}),
        yaxis4: {domain:[0.075,0.19575], anchor:'x4',
          gridcolor:GRID, zeroline:false, side:'right', tickfont:{size:10}},
        annotations: [
          {xref:'paper', yref:'paper', x:0, y:1.004, xanchor:'left', yanchor:'bottom', text:'주가(원) · 일봉',
            showarrow:false, font:{size:10.5, color:'#888888'}},
          {xref:'paper', yref:'paper', x:0, y:0.481, xanchor:'left', yanchor:'bottom', text:'거래량(만주)',
            showarrow:false, font:{size:10.5, color:'#888888'}},
          {xref:'paper', yref:'paper', x:0, y:0.3605, xanchor:'left', yanchor:'bottom', text:'RSI(14)',
            showarrow:false, font:{size:10.5, color:'#888888'}},
          {xref:'paper', yref:'paper', x:0, y:0.19975, xanchor:'left', yanchor:'bottom', text:'MACD(12, 26, 9)',
            showarrow:false, font:{size:10.5, color:'#888888'}}
        ],
        shapes: [
          {type:'line', xref:'paper', x0:0, x1:1, yref:'y3', y0:70, y1:70,
            line:{color:'#f0b8b5', width:1, dash:'dot'}},
          {type:'line', xref:'paper', x0:0, x1:1, yref:'y3', y0:30, y1:30,
            line:{color:'#b9d0f7', width:1, dash:'dot'}},
          {type:'line', xref:'paper', x0:0, x1:1, yref:'y4', y0:0, y1:0,
            line:{color:'#dfe3ec', width:1}}
        ]
      };

      Plotly.newPlot(el, traces, layout,
        {responsive:true, displaylogo:false, scrollZoom: !isNarrow,
          modeBarButtonsToRemove:['select2d','lasso2d','autoScale2d','toggleSpikelines']});
    } catch (e) {
      console.error(e);
      render('lwc', 1);
    }
  }

  /* ======================================================================
     모바일(< 768px): TradingView Lightweight Charts (Apache-2.0)
     ====================================================================== */
  var READOUT_HTML =
    '<div class="lwc-read">' +
      '<div class="lwc-read-top"><span class="lwc-date" data-k="date">–</span>' +
        '<span class="lwc-mark"><b class="lwc-close" data-k="close">–</b>' +
        '<i class="lwc-pct flat" data-k="pct">–</i></span></div>' +
      '<div class="lwc-grid">' +
        '<span><i class="k">시가</i><b class="v" data-k="open">–</b></span>' +
        '<span><i class="k">고가</i><b class="v" data-k="high">–</b></span>' +
        '<span><i class="k">저가</i><b class="v" data-k="low">–</b></span>' +
        '<span><i class="k">거래량</i><b class="v" data-k="volume">–</b></span>' +
        '<span><i class="k">MA20</i><b class="v" data-k="ma20">–</b></span>' +
        '<span><i class="k">RSI14</i><b class="v" data-k="rsi">–</b></span>' +
        '<span><i class="k">MACD</i><b class="v" data-k="macd">–</b></span>' +
        '<span><i class="k">Signal</i><b class="v" data-k="signal">–</b></span>' +
      '</div>' +
    '</div>';

  function drawLWC(){
    var LWC = window.LightweightCharts;
    if (!LWC) { render('plotly', 1); return; }

    var root = document.createElement('div');
    root.className = 'lwc-root';
    root.innerHTML = READOUT_HTML;
    var ranges = document.createElement('div');
    ranges.className = 'lwc-ranges';
    var host = document.createElement('div');
    host.className = 'lwc-chart';
    root.appendChild(ranges);
    root.appendChild(host);
    el.appendChild(root);

    var nodes = {};
    Array.prototype.forEach.call(root.querySelectorAll('[data-k]'), function(n){
      nodes[n.getAttribute('data-k')] = n;
    });

    try {
      figLWC = LWC.createChart(host, {
        width: 320,
        height: 400,
        layout: {
          background: {type:'solid', color:'#ffffff'},
          textColor: '#666666',
          fontSize: 10,
          fontFamily: CFG.font,
          attributionLogo: false,
          panes: {separatorColor:'#e8ecf4', separatorHoverColor:'#cfd8e8', enableResize:false}
        },
        grid: {vertLines:{color:GRID2}, horzLines:{color:GRID}},
        crosshair: {
          mode: 1,
          vertLine: {color:'#98a3b8', width:1, style:2, labelBackgroundColor:'#5b6b86'},
          horzLine: {color:'#98a3b8', width:1, style:2, labelBackgroundColor:'#5b6b86'}
        },
        rightPriceScale: {borderColor:AXIS, scaleMargins:{top:0.12, bottom:0.08}, entireTextOnly:true},
        timeScale: {borderColor:AXIS, rightOffset:2, barSpacing:5, minBarSpacing:0.8,
                    fixLeftEdge:true, lockVisibleTimeRangeOnResize:true},
        handleScroll: {mouseWheel:true, pressedMouseMove:true, horzTouchDrag:true, vertTouchDrag:true},
        handleScale: {axisPressedMouseMove:{time:true, price:false}, mouseWheel:true, pinch:true},
        kineticScroll: {touch:true, mouse:true},
        localization: {
          locale: 'ko-KR',
          priceFormatter: function(p){
            return Number(p).toFixed(0).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
          }
        }
      });
    } catch (e) {
      console.error(e);
      render('plotly', 1);
      return;
    }

    var chart = figLWC;
    var total = D.dates.length;

    /* ---- 데이터 준비 ---- */
    var ohlc = [], volData = [], ma20d = [], ma60d = [], ma120d = [],
        bbUd = [], bbLd = [], rsiD = [], macdD = [], sigD = [], histD = [];
    var i;
    for (i = 0; i < total; i++) {
      var t = D.dates[i];
      var o = D.open[i], h = D.high[i], l = D.low[i], c = D.close[i];
      if (isNum(o) && isNum(h) && isNum(l) && isNum(c)) {
        ohlc.push({time:t, open:o, high:h, low:l, close:c});
      }
      if (isNum(D.volume[i])) {
        volData.push({time:t, value: D.volume[i] / 10000,
          color: (isNum(o) && isNum(c) && c < o) ? 'rgba(24,97,168,0.55)' : 'rgba(201,42,42,0.55)'});
      }
      if (isNum(D.ma20[i]))  { ma20d.push({time:t, value:D.ma20[i]}); }
      if (isNum(D.ma60[i]))  { ma60d.push({time:t, value:D.ma60[i]}); }
      if (isNum(D.ma120[i])) { ma120d.push({time:t, value:D.ma120[i]}); }
      if (isNum(D.bbu[i]))   { bbUd.push({time:t, value:D.bbu[i]}); }
      if (isNum(D.bbl[i]))   { bbLd.push({time:t, value:D.bbl[i]}); }
      if (isNum(D.rsi[i]))   { rsiD.push({time:t, value:D.rsi[i]}); }
      if (isNum(D.macd[i]))  { macdD.push({time:t, value:D.macd[i]}); }
      if (isNum(D.signal[i])){ sigD.push({time:t, value:D.signal[i]}); }
      if (isNum(D.hist[i]))  {
        histD.push({time:t, value:D.hist[i],
          color: D.hist[i] >= 0 ? 'rgba(201,42,42,0.45)' : 'rgba(24,97,168,0.45)'});
      }
    }

    var IDX = {};
    for (i = 0; i < total; i++) { IDX[D.dates[i]] = i; }

    /* ---- 0: 캔들 + 이평 + 볼린저 ---- */
    var sCandle = chart.addSeries(LWC.CandlestickSeries, {
      upColor: UP, downColor: DOWN, borderUpColor: UP, borderDownColor: DOWN,
      wickUpColor: UP, wickDownColor: DOWN,
      priceLineVisible: false, lastValueVisible: true
    }, 0);
    sCandle.setData(ohlc);

    function line(seriesDef, data, color, width, style, title){
      var s = chart.addSeries(seriesDef, {
        color: color, lineWidth: width, lineStyle: style || 0,
        priceLineVisible: false, lastValueVisible: false,
        crosshairMarkerVisible: false, title: title || ''
      }, 0);
      s.setData(data);
      return s;
    }
    line(LWC.LineSeries, bbUd, BB, 1, 1, '');
    line(LWC.LineSeries, bbLd, BB, 1, 1, '');
    line(LWC.LineSeries, ma20d, MA1, 2, 0, '');
    line(LWC.LineSeries, ma60d, MA2, 2, 0, '');
    line(LWC.LineSeries, ma120d, MA3, 2, 0, '');

    /* ---- 1: 거래량 ---- */
    var sVol = chart.addSeries(LWC.HistogramSeries, {
      priceFormat: {type:'custom', formatter: function(v){ return nf(v, 0); }, minMove: 0.01},
      priceLineVisible: false, lastValueVisible: false, base: 0
    }, 1);
    sVol.setData(volData);

    /* ---- 2: RSI(14) ---- */
    var sRsi = chart.addSeries(LWC.LineSeries, {
      color: '#7c4dff', lineWidth: 2,
      priceFormat: {type:'price', precision:1, minMove:0.1},
      priceLineVisible: false, lastValueVisible: true,
      crosshairMarkerRadius: 3,
      autoscaleInfoProvider: function(){ return {priceRange: {minValue: 0, maxValue: 100}}; }
    }, 2);
    sRsi.setData(rsiD);
    sRsi.createPriceLine({price:70, color:'#f0b8b5', lineWidth:1, lineStyle:1,
      axisLabelVisible:false, title:''});
    sRsi.createPriceLine({price:30, color:'#b9d0f7', lineWidth:1, lineStyle:1,
      axisLabelVisible:false, title:''});

    /* ---- 3: MACD ---- */
    var macdFmt = {type:'price', precision:0, minMove:1};
    var sHist = chart.addSeries(LWC.HistogramSeries, {
      priceFormat: macdFmt, priceLineVisible: false, lastValueVisible: false, base: 0
    }, 3);
    sHist.setData(histD);
    var sMacd = chart.addSeries(LWC.LineSeries, {
      color: MA1, lineWidth: 2, priceFormat: macdFmt,
      priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false
    }, 3);
    sMacd.setData(macdD);
    var sSig = chart.addSeries(LWC.LineSeries, {
      color: '#eb6b34', lineWidth: 2, priceFormat: macdFmt,
      priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false
    }, 3);
    sSig.setData(sigD);

    /* ---- 패널 제목 (커서 오버레이) ---- */
    function tagPane(idx, label){
      try {
        var p = chart.panes()[idx];
        if (!p || !p.getHTMLElement) { return; }
        var pe = p.getHTMLElement();
        if (!pe || pe.querySelector('.lwc-tag')) { return; }
        if (getComputedStyle(pe).position === 'static') { pe.style.position = 'relative'; }
        var tg = document.createElement('span');
        tg.className = 'lwc-tag';
        tg.textContent = label;
        pe.appendChild(tg);
      } catch (e) { /* noop */ }
    }
    function tagPanes(){
      tagPane(1, '거래량(만주)');
      tagPane(2, 'RSI(14)');
      tagPane(3, 'MACD(12, 26, 9)');
    }
    tagPanes();

    /* ---- 패널 비율 ---- */
    try {
      var panes = chart.panes();
      var stretch = [3.05, 0.75, 0.78, 0.95];
      for (i = 0; i < panes.length && i < stretch.length; i++) {
        if (panes[i].setStretchFactor) { panes[i].setStretchFactor(stretch[i]); }
      }
    } catch (e) { /* 구버전 무시 */ }

    /* ---- 값 표시 바 ---- */
    function paint(idx){
      if (!total) { return; }
      if (idx === null || idx === undefined || idx < 0 || idx >= total) { idx = total - 1; }
      var c = D.close[idx], o = D.open[idx], h = D.high[idx], l = D.low[idx];
      var prev = idx > 0 ? D.close[idx - 1] : null;
      var ch = (isNum(prev) && isNum(c) && prev !== 0) ? (c - prev) / prev * 100 : null;
      nodes.date.textContent = D.dates[idx].replace(/-/g, '.');
      nodes.close.textContent = isNum(c) ? nf(c) + '원' : '–';
      nodes.pct.textContent = pct(ch);
      nodes.pct.className = 'lwc-pct ' + tone(ch);
      nodes.open.textContent = nf(o);
      nodes.high.textContent = nf(h);
      nodes.low.textContent = nf(l);
      nodes.volume.textContent = isNum(D.volume[idx]) ? nf(D.volume[idx] / 10000, 0) + '만' : '–';
      nodes.ma20.textContent = nf(D.ma20[idx]);
      nodes.rsi.textContent = isNum(D.rsi[idx]) ? nf(D.rsi[idx], 1) : '–';
      nodes.macd.textContent = nf(D.macd[idx]);
      nodes.signal.textContent = nf(D.signal[idx]);
    }

    function timeKey(t){
      if (t === null || t === undefined) { return null; }
      if (typeof t === 'string') { return t; }
      if (typeof t === 'number') { return new Date(t * 1000).toISOString().slice(0, 10); }
      if (t && t.year) {
        var mm = t.month < 10 ? '0' + t.month : '' + t.month;
        var dd = t.day < 10 ? '0' + t.day : '' + t.day;
        return t.year + '-' + mm + '-' + dd;
      }
      return null;
    }

    chart.subscribeCrosshairMove(function(param){
      var idx = null;
      if (param && param.time) {
        var k = timeKey(param.time);
        if (k !== null && IDX[k] !== undefined) { idx = IDX[k]; }
      }
      paint(idx === null ? total - 1 : idx);
    });

    /* ---- 기간 버튼 ---- */
    function cutoff(months){
      if (!months || !total) { return 0; }
      var last = D.dates[total - 1].split('-');
      var d = new Date(+last[0], +last[1] - 1, +last[2]);
      d.setMonth(d.getMonth() - months);
      for (var k = 0; k < total; k++) {
        var p = D.dates[k].split('-');
        if (new Date(+p[0], +p[1] - 1, +p[2]) >= d) { return k; }
      }
      return 0;
    }

    var RANGES = [['1M', 1, '최근 1개월'], ['3M', 3, '최근 3개월'], ['6M', 6, '최근 6개월'],
                  ['1Y', 12, '최근 1년'], ['전체', 0, '전체 기간']];
    function setRange(months, btn){
      try {
        if (!months) {
          chart.timeScale().fitContent();
        } else {
          var i0 = cutoff(months);
          chart.timeScale().setVisibleLogicalRange({from: i0 - 0.5, to: total - 0.5 + 2});
        }
      } catch (e) { console.error(e); }
      Array.prototype.forEach.call(ranges.children, function(b){
        b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
      });
      paint(total - 1);
    }

    RANGES.forEach(function(r){
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = r[0];
      b.setAttribute('aria-pressed', 'false');
      if (r[2]) { b.setAttribute('aria-label', r[2]); }
      b.addEventListener('click', function(){ setRange(r[1], b); });
      ranges.appendChild(b);
    });

    /* 컨테이너 크기 추적: 라이트차트는 패널 구분선 높이까지 더해 배치하므로
       (패널수-1)px 만큼 여유를 두고 맞춘다. 폰트 로딩·회전에도 시간축이 잘리지 않는다. */
    var fitRaf = null;
    function fit(){
      var w = Math.max(220, host.clientWidth || el.clientWidth || 320);
      var h = Math.max(220, (host.clientHeight || 480) - 1);
      try { chart.applyOptions({width: w, height: h}); } catch (e) {}
    }
    function scheduleFit(){
      if (fitRaf) { return; }
      fitRaf = window.requestAnimationFrame(function(){ fitRaf = null; fit(); tagPanes(); });
    }
    resizeLWC = function(){ fit(); tagPanes(); };
    try {
      figRO = new ResizeObserver(scheduleFit);
      figRO.observe(host);
    } catch (e) {
      window.addEventListener('resize', scheduleFit);
    }
    fit();

    var firstBtn = ranges.children[1] || ranges.children[0];
    setRange(3, firstBtn);

    /* 크로스헤어 기본 위치: 최근 봉 */
    setTimeout(function(){
      try { chart.timeScale().scrollToRealTime(); } catch (e) {}
    }, 30);
  }

  /* ======================================================================
     모드 선택 / 반응형
     ====================================================================== */
  function render(kind, depth){
    depth = depth || 0;
    if (depth > 1) {
      showFallback('차트를 표시할 수 없습니다. (차트 라이브러리를 불러오지 못했습니다)');
      return;
    }
    reset();
    mode = kind;
    var token = bootToken;

    if (kind === 'plotly') {
      if (window.Plotly) { drawPlotly(); return; }
      loadScript([CFG.plotlyLocal, CFG.plotlyCdn], function(){
        if (token !== bootToken) { return; }
        if (window.Plotly) { drawPlotly(); } else { render('lwc', depth + 1); }
      }, function(){
        if (token === bootToken) { render('lwc', depth + 1); }
      });
      return;
    }

    if (window.LightweightCharts) { drawLWC(); return; }
    loadScript([CFG.lwcLocal].concat(CFG.lwcCdns), function(){
      if (token !== bootToken) { return; }
      if (window.LightweightCharts) { drawLWC(); } else { render('plotly', depth + 1); }
    }, function(){
      if (token === bootToken) { render('plotly', depth + 1); }
    });
  }

  function currentMode(){ return mode; }

  function onBreakpointChange(){
    var want = isMobile() ? 'lwc' : 'plotly';
    if (want !== currentMode()) { render(want); }
  }

  var mq = window.matchMedia('(max-width: 767px)');
  if (mq.addEventListener) { mq.addEventListener('change', onBreakpointChange); }
  else if (mq.addListener) { mq.addListener(onBreakpointChange); }

  window.addEventListener('resize', function(){
    clearTimeout(retryTimer);
    retryTimer = setTimeout(function(){
      if (isMobile() !== (mode === 'lwc')) { onBreakpointChange(); return; }
      if (mode === 'lwc' && resizeLWC) { resizeLWC(); }
      else if (mode === 'plotly' && window.Plotly) { try { Plotly.Plots.resize(el); } catch (e) {} }
    }, 180);
  });

  render(isMobile() ? 'lwc' : 'plotly');
})();
</script>
"""

# 기술적 분석 6카드 상세 팝오버 — PC hover/focus, 모바일 탭·꾹 누르기 공용
TECH_TIP_HTML = '<div class="r-tip" id="techTip" role="tooltip" aria-hidden="true"></div>'

TECH_TIP_JS = r"""
<script>
(function(){
  var root = document.querySelector('.r-tech6');
  var tip = document.getElementById('techTip');
  if (!root || !tip) return;

  var cards = Array.prototype.slice.call(root.querySelectorAll('.r-tc'));
  var active = null, pinned = false, pressTimer = 0, swallowClick = false;
  var M = 8, GAP = 10;  // 화면 가장자리 여백 / 카드와 팝오버 사이 간격

  function place(card){
    tip.style.left = '0px';
    tip.style.top = '0px';
    var r = card.getBoundingClientRect();
    var tw = tip.offsetWidth, th = tip.offsetHeight;
    var vw = window.innerWidth, vh = window.innerHeight;
    var cx = r.left + r.width / 2;
    var left = Math.max(M, Math.min(cx - tw / 2, vw - tw - M));
    var top = r.bottom + GAP, above = false;
    if (top + th > vh - M){
      var up = r.top - GAP - th;
      if (up >= M){ top = up; above = true; }
      else { top = Math.max(M, vh - th - M); }
    }
    tip.style.left = left + 'px';
    tip.style.top = top + 'px';
    tip.style.setProperty('--ax', Math.max(14, Math.min(tw - 14, cx - left)) + 'px');
    tip.classList.toggle('above', above);
  }

  function show(card, pin){
    var src = card.querySelector('.r-tc-tp');
    if (!src) return;
    if (active && active !== card) active.setAttribute('aria-expanded', 'false');
    tip.innerHTML = src.innerHTML;
    tip.classList.add('on');
    tip.setAttribute('aria-hidden', 'false');
    card.setAttribute('aria-expanded', 'true');
    active = card;
    pinned = !!pin;
    place(card);
  }

  function hide(){
    if (pressTimer){ clearTimeout(pressTimer); pressTimer = 0; }
    if (!active) return;
    active.setAttribute('aria-expanded', 'false');
    active = null;
    pinned = false;
    swallowClick = false;
    tip.classList.remove('on');
    tip.setAttribute('aria-hidden', 'true');
  }

  cards.forEach(function(card){
    card.addEventListener('pointerenter', function(e){
      if (e.pointerType === 'mouse') show(card, false);
    });
    card.addEventListener('pointerleave', function(e){
      if (pressTimer){ clearTimeout(pressTimer); pressTimer = 0; }
      if (e.pointerType === 'mouse' && !pinned) hide();
    });
    card.addEventListener('focus', function(){
      if (active !== card) show(card, pinned);
    });
    card.addEventListener('blur', function(){
      if (!pinned) hide();
    });
    // 모바일: 꾹 누르기(380ms) 만으로도 열린다. 짧은 탭은 아래 click 이 토글한다.
    card.addEventListener('pointerdown', function(e){
      if (e.pointerType === 'mouse') return;
      if (pressTimer) clearTimeout(pressTimer);
      pressTimer = setTimeout(function(){
        pressTimer = 0;
        show(card, true);
        swallowClick = true;  // 꾹 누르기 뒤에 오는 click 이 곧바로 닫지 않게
        setTimeout(function(){ swallowClick = false; }, 800);
        if (navigator.vibrate){ try { navigator.vibrate(8); } catch (err) {} }
      }, 380);
    });
    card.addEventListener('pointerup', function(){
      if (pressTimer){ clearTimeout(pressTimer); pressTimer = 0; }
    });
    card.addEventListener('pointercancel', function(){
      if (pressTimer){ clearTimeout(pressTimer); pressTimer = 0; }
    });
    card.addEventListener('contextmenu', function(e){ e.preventDefault(); });
    card.addEventListener('click', function(){
      if (swallowClick){ swallowClick = false; return; }
      if (active === card && pinned) hide(); else show(card, true);
    });
    card.addEventListener('keydown', function(e){
      if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar'){
        e.preventDefault();
        if (active === card && pinned) hide(); else show(card, true);
      } else if (e.key === 'Escape'){
        hide();
      }
    });
  });

  // 바깥을 누르면 닫기 (카드 안 클릭은 카드 핸들러가 처리)
  document.addEventListener('click', function(e){
    if (!active) return;
    var el = e.target;
    if (el && el.closest && el.closest('.r-tc')) return;
    if (el === tip) return;
    hide();
  }, true);
  document.addEventListener('keydown', function(e){
    if (e.key === 'Escape') hide();
  });

  function reposition(){ if (active) place(active); }
  window.addEventListener('scroll', reposition, { passive: true });
  window.addEventListener('resize', reposition);
  window.addEventListener('orientationchange', function(){ setTimeout(reposition, 220); });
})();
</script>
"""


def _page_head(info: TickerInfo, desc: str, headline: str) -> str:
    ticker = esc(info.ticker)
    canonical = f"{SITE_URL}/stocks/{ticker}/"
    title = f"LAB￦ONS: {esc(info.name)}({ticker}) 종목 분석"
    return f"""<!DOCTYPE html>
<html lang="ko">

<head>
  <meta charset="utf-8">
  <meta content="width=device-width, initial-scale=1.0" name="viewport">

  <meta name="description" content="{esc(desc)}">
  <meta property="og:title" content="LAB￦ONS: {esc(info.name)} 종목 분석">
  <meta property="og:image" content="/src/img/thumbnail-stock_1200x630.jpg">
  <meta property="og:description" content="{esc(headline)}">
  <meta property="og:type" content="article">
  <meta property="og:url" content="{canonical}">
  <link rel="canonical" href="{canonical}">

  <meta name="google-site-verification" content="bacQQ5KRvmfMs3AgsuRVh2Imw23ahtlIVVMZZhdBI7A" />
  <meta name="google-adsense-account" content="ca-pub-7507574593260609">

  <title>{title}</title>

  <!-- Favicons -->
  <link href="/src/img/favicon.ico" rel="icon">

  <!-- Dependencies -->
  <script src="/src/js/jquery-3.6.1.min.js"></script>
  <!-- 차트 라이브러리는 차트 스크립트가 화면 폭에 맞춰 동적으로 불러온다
       (데스크톱: Plotly / 모바일: Lightweight Charts) -->
  <script src="/src/js/labwons-1.0.0.min.js" defer></script>

  <script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client=ca-pub-7507574593260609" crossorigin="anonymous"></script>
  <!-- Google tag (gtag.js) -->
  <script async src="https://www.googletagmanager.com/gtag/js?id=G-M7CRJE72D4"></script>
  <script>
    window.dataLayer = window.dataLayer || [];
    function gtag(){{dataLayer.push(arguments);}}
    gtag('js', new Date());
    gtag('config', 'G-M7CRJE72D4');
  </script>

  <!-- Google Tag Manager -->
  <script>(function(w,d,s,l,i){{w[l]=w[l]||[];w[l].push({{'gtm.start':
  new Date().getTime(),event:'gtm.js'}});var f=d.getElementsByTagName(s)[0],
  j=d.createElement(s),dl=l!='dataLayer'?'&l='+l:'';j.async=true;j.src=
  'https://www.googletagmanager.com/gtm.js?id='+i+dl;f.parentNode.insertBefore(j,f);
  }})(window,document,'script','dataLayer','GTM-KJFQ72Z8');</script>
  <!-- End Google Tag Manager -->

  <!-- CSS Files -->
  <link href="/src/css/icon.min.css" rel="stylesheet">
  <link href="/src/css/adsense.min.css" rel="stylesheet">
  <link href="/src/css/style.min.css" rel="stylesheet">

  <!-- Style Sheet -->
  <style>{CSS}</style>
</head>
"""


def build_html(info: TickerInfo, df: pd.DataFrame, tech: dict[str, Any], fund: dict[str, Any] | None) -> str:
    ind = tech["_ind"]
    payload = _payload(info, df, ind, tech)
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    close = tech["last"]
    ret1y = tech["returns"]["1Y"]
    headline = f"{info.name}({info.ticker}) {fmt_price(close)}원, 1년 {fmt_pct(ret1y, 1, sign=True)}"
    desc = (
        f"{info.name}({info.ticker})의 주가·거래량·기술적 지표와 FnGuide 재무·컨센서스 데이터를 "
        "한 화면에 정리한 종목 분석 리포트입니다."
    )
    gb = (fund or {}).get("gb", "")
    fp_date = ""
    if fund and fund.get("date"):
        d = str(fund["date"])
        if len(d) == 8:
            fp_date = f"{d[:4]}-{d[4:6]}-{d[6:8]}"

    summary = _summary_sentence(info, tech, fund)

    chart_js = (
        CHART_JS.replace("__PLOTLY_LOCAL__", PLOTLY_LOCAL)
        .replace("__PLOTLY_CDN__", PLOTLY_CDN)
        .replace("__LWC_LOCAL__", LWC_LOCAL)
        .replace("__LWC_CDN2__", LWC_CDN2)
        .replace("__LWC_CDN__", LWC_CDN)
        .replace("__CHART_FONT__", CHART_FONT.replace("'", "\\'"))
        .replace("__DATA__", data_json)
    )

    return (
        _page_head(info, desc, headline)
        + """
<body>
"""
        + HEADER_HTML
        + """

  <main id="main">
"""
        + AD_LEADERBOARD
        + """

    <section class="section">
      <div class="container container-service">
"""
        + AD_SIDEBAR
        + """
        <div class="content-main">
          <div class="report">
"""
        + _hero(info, tech, fund)
        + f"""

            <div class="r-sec">
              <div class="r-h"><h2>주가</h2></div>
              <div class="r-card r-chart">
                <div class="r-legend">
                  <span><i class="dot" style="background:#C92A2A"></i>상승</span>
                  <span><i class="dot" style="background:#1861A8"></i>하락</span>
                  <span><i class="dot" style="background:#012970"></i>MA20</span>
                  <span><i class="dot" style="background:#4154f1"></i>MA60</span>
                  <span><i class="dot" style="background:#20c997"></i>MA120</span>
                  <span><i class="dot" style="background:#c9d1e0"></i>볼린저밴드(20, 2σ)</span>
                  <span class="hint-touch">차트를 좌우로 밀어 이동 · 두 손가락으로 확대</span>
                </div>
                <div id="chart"></div>
                <div class="chart-fallback" id="chartFallback">차트를 표시할 수 없습니다. (Plotly 로드 실패)</div>
              </div>
            </div>

            <div class="r-sec">
              <div class="r-h"><h2>수익률</h2><span class="hint">종가 기준 · 거래일수 5 / 21 / 63 / 126 / 252일</span></div>
              <div class="r-rets">{_returns_strip(tech)}</div>
            </div>

            <div class="r-sec">
              <div class="r-h"><h2>기술적 분석 요약</h2><span class="hint">{esc(summary)}</span>
                <span class="hint hint-pc">카드에 마우스를 올리면 상세</span>
                <span class="hint hint-touch">카드를 누르면 상세</span></div>
              <div class="r-tech6">
{_tech_cards(tech)}
              </div>
            </div>

            <div class="r-sec">
              <div class="r-h"><h2>기본적 분석 · 컨센서스</h2>
                <span class="hint">FnGuide 스냅샷 {esc(fp_date)} · {esc(gb)} 기준</span></div>
              {_valuation_grid(fund, tech)}
              <div class="r-note">목표주가·투자의견은 증권사 컨센서스이며, PER/PBR/ROE 등은 최근 결산 실적 기준입니다.</div>
            </div>

            <div class="r-sec">
              <div class="r-two">
                <div>
                  <div class="r-subhead"><h3>연간 실적</h3><span>최근 5개년</span></div>
                  {_statement_table((fund or {}).get("annual"), 5)}
                </div>
                <div>
                  <div class="r-subhead"><h3>분기 실적</h3><span>최근 6개 분기</span></div>
                  {_statement_table((fund or {}).get("quarter"), 6)}
                </div>
              </div>
              <div class="r-note">
                금액 단위 <b>억원</b>, 비율 <b>%</b>, EPS/BPS/DPS <b>원</b>, PER/PBR <b>배</b>.
                <span class="flag">(E)</span> 추정치(컨센서스) · <span class="flag">(P)</span> 잠정실적.
                <span class="hint-touch">표를 좌우로 밀면 지난 기간까지 볼 수 있습니다.</span>
              </div>
            </div>

            <div class="r-notice">
              <b>데이터 출처</b> · 일별 시세: KRX · 기업 개요/재무/컨센서스: FnGuide<br>
              <b>기준</b> · 시세 {esc(tech['asof_date'])} / 재무 {esc(fp_date or '-')} · 페이지 생성일 {esc(tech['generated_at'])}<br>
              본 리포트는 공개 데이터를 정리한 참고 자료이며, 투자 권유나 매매 판단의 근거가 아닙니다. 모든 투자의 책임은 당사자에게 있습니다. 데이터의 정확성·완전성을 보장하지 않습니다.
            </div>
          </div>
        </div>
      </div>
    </section>
"""
        + AD_CONTENT
        + """
  </main>

"""
        + FOOTER_HTML
        + "\n\n"
        + TECH_TIP_HTML
        + "\n\n</body>\n<!-- Google Tag Manager (noscript) -->\n<noscript><iframe src=\"https://www.googletagmanager.com/ns.html?id=GTM-KJFQ72Z8\"\nheight=\"0\" width=\"0\" style=\"display:none;visibility:hidden\"></iframe></noscript>\n<!-- End Google Tag Manager (noscript) -->\n\n"
        + chart_js
        + "\n"
        + TECH_TIP_JS
        + "\n</html>\n"
    )


def _summary_sentence(info: TickerInfo, tech: dict[str, Any], fund: dict[str, Any] | None) -> str:
    bits = []
    bits.append(f"{info.name} 종가 {fmt_price(tech['last'])}원({fmt_pct(tech['change_pct'], 2, sign=True)})")
    bits.append(f"{tech['alignment']}·{tech['rsi_state']}")
    if fund:
        n = fund["numbers"]
        if n.get("targetPrice"):
            bits.append(f"컨센서스 목표가 {fmt_price(n['targetPrice'])}원")
    return " · ".join(bits)


# --------------------------------------------------------------------------- #
# 사이트맵 · RSS 반영
# --------------------------------------------------------------------------- #
KST = timezone(timedelta(hours=9))
_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _iso_now() -> str:
    return datetime.now(KST).strftime("%Y-%m-%dT%H:%M:%S+09:00")


def _rfc_now() -> str:
    now = datetime.now(KST)
    return (
        f"{_WEEKDAYS[now.weekday()]}, {now.day:02d} {_MONTHS[now.month - 1]} {now.year} "
        f"{now.strftime('%H:%M:%S')} +0900"
    )


def _generated_at_deprecated() -> str:
    """기존 구현 (보존용).

    타임존을 지정하지 않은 `datetime.now()` 라서 GitHub Actions(UTC) 빌드에서
    "페이지 생성일" 이 UTC 시각으로 찍혔다. 호출하지 않는다.
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _generated_at() -> str:
    """"페이지 생성일" 에 표시할 KST(Asia/Seoul) 시각. (기존 구현은 `_generated_at_deprecated`)"""
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M")


def _url_key(url: str | None) -> str:
    """비교용 URL 정규화: 앞뒤 공백, 끝 슬래시, index.html 제거."""
    u = (url or "").strip()
    if u.endswith("index.html"):
        u = u[: -len("index.html")]
    return u[:-1] if u.endswith("/") else u


def _xml_escape(value: str) -> str:
    return xml_escape(str(value))


def _validate_xml(text: str) -> None:
    ET.fromstring(text.encode("utf-8"))


def upsert_sitemap(path: Path, url: str, changefreq: str = "daily", priority: str = "0.8") -> str:
    """sitemap.xml 에 URL 을 추가하거나 lastmod 를 갱신. 반환: 'added' | 'updated'."""
    if path.exists():
        text = path.read_text(encoding="utf-8")
    else:
        text = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n</urlset>\n'
        )

    target = _url_key(url)
    action = ""
    for match in re.finditer(r"[ \t]*<url>.*?</url>[ \t]*\n?", text, re.S):
        block = match.group(0)
        loc = re.search(r"<loc>(.*?)</loc>", block, re.S)
        if not loc or _url_key(_unescape(loc.group(1))) != target:
            continue
        stamp = _iso_now()
        if "<lastmod>" in block:
            new_block = re.sub(r"<lastmod>.*?</lastmod>", f"<lastmod>{stamp}</lastmod>", block, count=1, flags=re.S)
        else:
            new_block = re.sub(
                r"(<loc>.*?</loc>)", lambda m: f"{m.group(1)}\n    <lastmod>{stamp}</lastmod>", block, count=1, flags=re.S
            )
        text = text[: match.start()] + new_block + text[match.end():]
        action = "updated"
        break

    if not action:
        entry = (
            "  <url>\n"
            f"    <loc>{_xml_escape(url)}</loc>\n"
            f"    <lastmod>{_iso_now()}</lastmod>\n"
            f"    <changefreq>{_xml_escape(changefreq)}</changefreq>\n"
            f"    <priority>{_xml_escape(priority)}</priority>\n"
            "  </url>\n"
        )
        index = text.rindex("</urlset>")
        text = text[:index] + entry + text[index:]
        action = "added"

    _validate_xml(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return action


def upsert_feed(path: Path, url: str, title: str, description: str) -> str:
    """feed.xml 에 항목을 추가하거나 pubDate 를 갱신. 반환: 'added' | 'updated'."""
    if path.exists():
        text = path.read_text(encoding="utf-8")
    else:
        text = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0">\n  <channel>\n'
            "    <title>LAB￦ONS</title>\n"
            f"    <link>{SITE_URL}</link>\n"
            "    <description>SNO￦BALL YOUR ASSET</description>\n"
            "    <generator>Custom Python Script 1.0</generator>\n"
            "  </channel>\n</rss>\n"
        )

    target = _url_key(url)
    now_rfc = _rfc_now()
    action = ""
    for match in re.finditer(r"[ \t]*<item>.*?</item>[ \t]*\n?", text, re.S):
        block = match.group(0)
        link = re.search(r"<link>(.*?)</link>", block, re.S)
        if not link or _url_key(_unescape(link.group(1))) != target:
            continue
        new_block = block
        new_block = re.sub(r"<title>.*?</title>", f"<title>{_xml_escape(title)}</title>", new_block, count=1, flags=re.S)
        new_block = re.sub(
            r"<description>.*?</description>", f"<description>{_xml_escape(description)}</description>",
            new_block, count=1, flags=re.S,
        )
        if "<pubDate>" in new_block:
            new_block = re.sub(r"<pubDate>.*?</pubDate>", f"<pubDate>{now_rfc}</pubDate>", new_block, count=1, flags=re.S)
        else:
            new_block = re.sub(
                r"(<description>.*?</description>)",
                lambda m: f"{m.group(1)}\n      <pubDate>{now_rfc}</pubDate>",
                new_block, count=1, flags=re.S,
            )
        text = text[: match.start()] + new_block + text[match.end():]
        action = "updated"
        break

    if not action:
        entry = (
            "    <item>\n"
            f"      <title>{_xml_escape(title)}</title>\n"
            "      <author>snob.labwons@gmail.com</author>\n"
            f"      <link>{_xml_escape(url)}</link>\n"
            f"      <description>{_xml_escape(description)}</description>\n"
            f"      <pubDate>{now_rfc}</pubDate>\n"
            "    </item>\n"
        )
        index = text.rindex("\n", 0, text.rindex("</channel>")) + 1
        text = text[:index] + entry + text[index:]
        action = "added"

    if "<lastBuildDate>" in text:
        text = re.sub(r"<lastBuildDate>.*?</lastBuildDate>", f"<lastBuildDate>{now_rfc}</lastBuildDate>",
                      text, count=1, flags=re.S)
    else:
        text = re.sub(r"(<generator>.*?</generator>)",
                      lambda m: f"{m.group(1)}\n    <lastBuildDate>{now_rfc}</lastBuildDate>",
                      text, count=1, flags=re.S)

    _validate_xml(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return action


def publish_feeds(docs: Path, info: TickerInfo, headline: str) -> list[str]:
    """docs/sitemap.xml · docs/feed.xml 에 리포트 URL 을 반영하고 결과 메시지를 돌려준다."""
    url = f"{SITE_URL}/stocks/{info.ticker}/"
    log: list[str] = []
    try:
        action = upsert_sitemap(docs / "sitemap.xml", url, priority="0.8")
        log.append(f"sitemap.xml {action}: {url}")
    except Exception as e:  # pragma: no cover
        log.append(f"sitemap.xml 실패: {type(e).__name__}: {e}")
    try:
        action = upsert_feed(
            docs / "feed.xml",
            url,
            f"{info.name}({info.ticker}) 종목 분석",
            headline,
        )
        log.append(f"feed.xml {action}: {url}")
    except Exception as e:  # pragma: no cover
        log.append(f"feed.xml 실패: {type(e).__name__}: {e}")
    return log


# --------------------------------------------------------------------------- #
# 시세 조회 — KRX 정규장(15:30) 마감가 단일화
# --------------------------------------------------------------------------- #
# 시장지도(`https://labwons.com/`)가 쓰는 정규장 종가 표.
# 원본은 `labwons/labwons-manager`(private)의 `data/src/prices.parquet` 이고, `BUILD LABWONS` 가
# 같은 파일을 이 저장소의 `data/src/prices.parquet` 로 복사해 함께 푸시한다(2026-12-12).
# manager 가 private 이라 무인증 raw 요청은 404 이므로(기존 `MARKET_PRICES_URL`),
# 아래 경로는 토큰이 있을 때만 쓰는 마지막 수단으로 남겨 둔다.
MARKET_PRICES_REPO_URL = (
    "https://raw.githubusercontent.com/labwons/labwons-manager/main/data/src/prices.parquet"
)
MARKET_PRICES_URL = MARKET_PRICES_REPO_URL  # 기존 이름 (호환용)
MARKET_PRICES_API_URL = "https://api.github.com/repos/labwons/labwons-manager/contents/data/src/prices.parquet"
MARKET_PRICES_ENV = "LABWONS_PRICES_PARQUET"
MARKET_PRICES_TOKEN_ENVS = ("LABWONS_GITHUB_TOKEN", "PAT_LABWONS")
OHLCV_COLUMNS = ["시가", "고가", "저가", "종가", "거래량", "거래대금"]

_market_prices_cache: pd.DataFrame | None = None
_market_prices_loaded = False
_ohlcv_source_stats: dict[str, int] = {}


def fetch_ohlcv_deprecated(ticker: str, days: int = 800) -> pd.DataFrame:
    """기존 구현 (보존용).

    `pykrx` 의 기본값(`adjusted=True`)은 KRX 가 아니라 네이버 금융 일별 시세를 긁어오는데,
    그 종가는 정규장 마감가가 아니라 NXT(넥스트레이드)·시간외 단일가까지 반영된 마지막
    체결가다(2026-12-07 삼성전자 186,100원 vs KRX 정규장 185,500원). 그래서 시장지도
    (`prices.parquet`)와 1원도 맞지 않았다. 새 `fetch_ohlcv` 는 정규장 원천(야후·KRX)이
    모두 실패한 종목에서만 마지막 수단으로 이 함수를 부른다.
    """
    from pykrx import stock

    end = date.today()
    start = end - timedelta(days=days)
    for _ in range(3):
        try:
            df = stock.get_market_ohlcv_by_date(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), ticker)
        except Exception as e:
            print(f"[warn] 시세 조회 실패: {e}", file=sys.stderr)
            df = pd.DataFrame()
        if not df.empty:
            return df
        # 휴장/지연 대비 하루 앞당겨 재시도
        end = end - timedelta(days=1)
    raise RuntimeError(f"{ticker} 일별 시세를 가져오지 못했습니다.")


def market_prices_deprecated() -> pd.DataFrame:
    """기존 구현 (보존용). 호출하지 않는다.

    읽는 순서가 ① `LABWONS_PRICES_PARQUET` 환경 변수 경로 ② 같은 워크스페이스의
    `labwons-manager/data/src/prices.parquet` ③ 원격 `MARKET_PRICES_URL` 이었다.
    ③은 `labwons-manager` 가 공개 저장소이던 시절의 전제라서, private 으로 바뀐 뒤로는
    `BUILD STOCKS`·`BUILD LABWONS` 러너 모두 404 로 실패했다. ②도 러너 레이아웃
    (`<workspace>/repo`)에서는 `<workspace>/labwons-manager/...` 가 없어 늘 건너뛰었다.
    그래서 새 `market_prices` 가 이 저장소에 함께 커밋되는 사본을 먼저 읽는다.
    """
    global _market_prices_cache, _market_prices_loaded
    if _market_prices_loaded:
        return _market_prices_cache if _market_prices_cache is not None else pd.DataFrame()
    _market_prices_loaded = True

    sources: list[str] = []
    env_path = os.environ.get(MARKET_PRICES_ENV)
    if env_path:
        sources.append(env_path)
    sources.append(str(REPO_ROOT.parent / "labwons-manager" / "data" / "src" / "prices.parquet"))
    sources.append(MARKET_PRICES_URL)

    for src in sources:
        try:
            if src.startswith("http"):
                import requests

                resp = requests.get(src, timeout=30)
                resp.raise_for_status()
                table = pd.read_parquet(io.BytesIO(resp.content))
            else:
                if not Path(src).is_file():
                    continue
                table = pd.read_parquet(src)
            if table.empty:
                continue
            _market_prices_cache = table
            print(f"[info] 시장지도 종가 표: {src}")
            return table
        except Exception as e:  # noqa: BLE001 - 원천이 하나 더 있으므로 계속 시도
            print(f"[warn] prices.parquet 읽기 실패({src}): {type(e).__name__}: {e}", file=sys.stderr)
    _market_prices_cache = None
    return pd.DataFrame()


def _github_token() -> str | None:
    """`labwons-manager`(private)를 읽을 수 있는 토큰. 없으면 None.

    `BUILD STOCKS` 러너에는 시크릿이 연결돼 있지 않아 보통 None 이고, 그때는 토큰이 필요한
    원천을 건너뛴다. 나중에 `build-stocks.yml` 실행 스텝에
    `env: LABWONS_GITHUB_TOKEN: ${{ secrets.PAT_LABWONS }}` 한 줄을 넣으면 자동으로 쓰인다.
    """
    for name in MARKET_PRICES_TOKEN_ENVS:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def _read_parquet_url(url: str, token: str | None = None, api: bool = False) -> pd.DataFrame:
    """URL 에서 parquet 을 읽는다. `api=True` 면 GitHub contents API(raw) 응답으로 읽는다."""
    import requests

    headers = {"Accept": "application/vnd.github.raw"} if api else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    return pd.read_parquet(io.BytesIO(resp.content))


def market_prices() -> pd.DataFrame:
    """시장지도 종가 표(`prices.parquet`). 한 번만 읽고 실패하면 빈 DataFrame.
    (기존 구현은 `market_prices_deprecated`)

    읽는 순서: ① `LABWONS_PRICES_PARQUET` 환경 변수 경로
    ② 이 저장소의 `data/src/prices.parquet` — `BUILD LABWONS` 가 manager 원본을 복사해 함께
      커밋한다. `BUILD STOCKS` 는 이 사본을 로컬에서 읽으므로 네트워크·인증이 필요 없다.
    ③ 같은 워크스페이스의 `labwons-manager/data/src/prices.parquet` (로컬 개발용)
    ④ 토큰이 있을 때만 GitHub contents API 로 manager 원본
    ⑤ (마지막 수단) 무인증 raw `MARKET_PRICES_URL` — manager 가 private 이면 404.

    `labwons-manager` 가 private 으로 바뀐 뒤 ⑤만 남아 404 경고가 났고, 그 때문에
    `_overlay_market_close`·`_append_market_rows` 가 통째로 건너뛰어졌다. ②가 그 자리를 맡는다.
    """
    global _market_prices_cache, _market_prices_loaded
    if _market_prices_loaded:
        return _market_prices_cache if _market_prices_cache is not None else pd.DataFrame()
    _market_prices_loaded = True

    env_path = (os.environ.get(MARKET_PRICES_ENV) or "").strip()
    local_paths: list[str] = []
    if env_path and not env_path.startswith("http"):
        local_paths.append(env_path)
    local_paths.append(str(REPO_ROOT / "data" / "src" / "prices.parquet"))
    local_paths.append(str(REPO_ROOT.parent / "labwons-manager" / "data" / "src" / "prices.parquet"))

    for src in local_paths:
        if not Path(src).is_file():
            continue
        try:
            table = pd.read_parquet(src)
        except Exception as e:  # noqa: BLE001 - 원격 원천도 있으므로 계속 시도
            print(f"[warn] prices.parquet 읽기 실패({src}): {type(e).__name__}: {e}", file=sys.stderr)
            continue
        if table.empty:
            continue
        _market_prices_cache = table
        print(f"[info] 시장지도 종가 표: {src}")
        return table

    token = _github_token()
    remote: list[tuple[str, str | None, bool]] = []
    if env_path.startswith("http"):
        remote.append((env_path, None, False))
    if token:
        remote.append((MARKET_PRICES_API_URL, token, True))
    remote.append((MARKET_PRICES_URL, None, False))

    for url, url_token, api in remote:
        try:
            table = _read_parquet_url(url, url_token, api=api)
        except Exception as e:  # noqa: BLE001 - 원천이 하나 더 있으므로 계속 시도
            print(f"[warn] prices.parquet 읽기 실패({url}): {type(e).__name__}: {e}", file=sys.stderr)
            continue
        if table.empty:
            continue
        _market_prices_cache = table
        print(f"[info] 시장지도 종가 표: {url}")
        return table

    _market_prices_cache = None
    return pd.DataFrame()


def market_dates(table: pd.DataFrame) -> list[str]:
    """`prices.parquet` 의 거래일 컬럼(YYYYMMDD)을 오름차순으로."""
    if table.empty:
        return []
    try:
        return sorted(str(d) for d in table.columns.levels[0])
    except AttributeError:  # MultiIndex 가 아닌 예외 형태
        return []


def _market_block(ticker: str, ymd: str) -> dict[str, Any]:
    """`prices.parquet` 에서 (티커, 거래일) 블록을 dict 로. 없으면 빈 dict."""
    table = market_prices()
    if table.empty or ticker not in table.index or (ymd, "close") not in table.columns:
        return {}
    try:
        block = table.loc[ticker, ymd]
    except Exception:  # noqa: BLE001 - 중복 인덱스 등
        return {}
    if isinstance(block, pd.DataFrame):
        block = block.iloc[0]
    return {str(k): v for k, v in block.items()}


def _source(kind: str) -> None:
    _ohlcv_source_stats[kind] = _ohlcv_source_stats.get(kind, 0) + 1


def _print_source_stats() -> None:
    """시세 원천 사용 내역. 네이버(naver) 건수가 있으면 NXT 가 섞일 수 있는 종목이 있다는 뜻이다."""
    if not _ohlcv_source_stats:
        return
    parts = [f"{k}={v}" for k, v in sorted(_ohlcv_source_stats.items())]
    print("[stockreports] 시세 원천: " + ", ".join(parts))


def _yahoo_symbols(ticker: str, market: str | None) -> list[str]:
    """야후 종목 심볼 후보. 시장구분이 있으면 그 접미사를 먼저 시도한다."""
    suffix = {"KOSPI": ".KS", "KOSDAQ": ".KQ", "KONEX": ".KX"}.get((market or "").upper())
    order = [suffix] if suffix else []
    for cand in (".KS", ".KQ"):
        if cand not in order:
            order.append(cand)
    return [f"{ticker}{s}" for s in order]


def _fetch_ohlcv_yahoo(ticker: str, days: int = 800, market: str | None = None) -> pd.DataFrame:
    """야후 파이낸스 일별 OHLCV(정규장). 실패하면 빈 DataFrame.

    야후의 Close 는 KRX 정규장 종가(분할 반영, 배당 미반영)라서 시장지도 종가와 일치한다.
    `auto_adjust=False` 를 반드시 준다(기본값 True 는 배당까지 조정해 가격 수준이 달라진다).
    """
    import yfinance as yf

    end = date.today() + timedelta(days=1)
    start = date.today() - timedelta(days=days)
    for symbol in _yahoo_symbols(ticker, market):
        hist = None
        for attempt in range(2):
            try:
                hist = yf.Ticker(symbol).history(
                    start=start.isoformat(), end=end.isoformat(), interval="1d", auto_adjust=False
                )
                if hist is not None and not hist.empty:
                    break
            except Exception as e:  # noqa: BLE001 - 같은 심볼을 한 번 더, 그다음 다음 후보
                print(f"[warn] 야후 시세 실패({symbol}, {attempt + 1}회): {type(e).__name__}: {e}", file=sys.stderr)
                hist = None
            # yfinance 는 쿠키 캐시 sqlite 를 쓰는데, `--jobs` 병렬 실행에서 드물게
            # 'database is locked' 가 난다. 한 번 더 시도해 다른 원천으로 넘어가지 않게 한다.
            if attempt == 0:
                time.sleep(1.0)
        if hist is None or hist.empty:
            continue
        if not {"Open", "High", "Low", "Close"}.issubset(set(hist.columns)):
            continue
        index = pd.to_datetime(hist.index)
        if getattr(index, "tz", None) is not None:
            index = index.tz_convert("Asia/Seoul").tz_localize(None)
        df = pd.DataFrame(
            {
                "시가": pd.to_numeric(hist["Open"], errors="coerce"),
                "고가": pd.to_numeric(hist["High"], errors="coerce"),
                "저가": pd.to_numeric(hist["Low"], errors="coerce"),
                "종가": pd.to_numeric(hist["Close"], errors="coerce"),
                "거래량": pd.to_numeric(
                    hist["Volume"] if "Volume" in hist.columns else 0, errors="coerce"
                ).fillna(0),
            }
        )
        df.index = index.normalize()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        # 거래대금은 야후가 주지 않으므로 종가×거래량으로 근사한다(표시·지표에 쓰지 않음).
        df["거래대금"] = df["종가"].fillna(0) * df["거래량"]
        df = df[df["종가"].notna() & (df["종가"] > 0)]
        if len(df):
            return df
    return pd.DataFrame()


def _fetch_ohlcv_krx(ticker: str, days: int = 800) -> pd.DataFrame:
    """KRX 정보데이터시스템 일별 OHLCV(`adjusted=False`, 정규장). 실패하면 빈 DataFrame.

    data.krx.co.kr 은 현재 로그인(KRX_ID/KRX_PW)이 있어야 응답하므로, 러너에 자격증명이
    없으면 빈 DataFrame 이 되어 야후 다음 후보로 넘어간다.
    """
    from pykrx import stock

    end = date.today()
    start = end - timedelta(days=days)
    try:
        raw = stock.get_market_ohlcv_by_date(
            start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), ticker, adjusted=False
        )
    except Exception as e:  # noqa: BLE001
        print(f"[warn] KRX 시세 실패({ticker}): {type(e).__name__}: {e}", file=sys.stderr)
        return pd.DataFrame()
    if raw is None or raw.empty or "종가" not in raw.columns:
        return pd.DataFrame()
    df = raw.copy()
    if "거래대금" not in df.columns:
        df["거래대금"] = df["종가"] * df["거래량"]
    df = df[[c for c in OHLCV_COLUMNS if c in df.columns]]
    df = df[df["종가"] > 0]
    return df


def _overlay_market_close(df: pd.DataFrame, ticker: str, dates: list[str]) -> pd.DataFrame:
    """최근 두 거래일 종가를 시장지도(`prices.parquet`) 값으로 고정한다.

    시장지도 종가는 `round(시가총액 / 상장주식수)` 로 보정돼 원천 종가와 1원 차이가 날 수
    있고, 장중·시간외에 만들어진 값이 섞이면 안 된다. 표시 가격·전일 대비·등락률이
    시장지도와 정확히 같아지도록 마지막 두 종가를 덮어쓴다(고가·저가는 필요하면 늘린다).
    """
    if df.empty or not dates:
        return df
    for ymd in dates[-2:]:
        ts = pd.Timestamp(ymd)
        if ts not in df.index:
            continue
        block = _market_block(ticker, ymd)
        close = _num(block.get("close"))
        if not close or close <= 0:
            continue
        df.loc[ts, "종가"] = close
        low, high = _num(df.loc[ts, "저가"]), _num(df.loc[ts, "고가"])
        if low is not None and close < low:
            df.loc[ts, "저가"] = close
        if high is not None and close > high:
            df.loc[ts, "고가"] = close
    return df


def _append_market_rows(df: pd.DataFrame, ticker: str, dates: list[str]) -> pd.DataFrame:
    """원천 지연으로 빠진 최근 거래일 행을 시장지도 종가로 보강한다.

    직전 종가와 비교해 등락률이 시장지도와 같아지도록 하는 최소 보강이며, 다음 조건에서만
    한다: 시장지도 거래일이 마지막 행보다 뒤, 간격 7일 이내, 그날 거래량 > 0(정지 종목 제외).
    """
    if df.empty or not dates:
        return df
    last = df.index[-1]
    for ymd in dates:
        ts = pd.Timestamp(ymd)
        if ts <= last:
            continue
        block = _market_block(ticker, ymd)
        close = _num(block.get("close"))
        volume = _num(block.get("volume")) or 0.0
        if not close or close <= 0 or volume <= 0:
            continue
        if (ts - last).days > 7:
            continue
        amount = _num(block.get("amount")) or close * volume
        extra = pd.DataFrame(
            [{"시가": close, "고가": close, "저가": close, "종가": close,
              "거래량": volume, "거래대금": amount}],
            index=pd.DatetimeIndex([ts]),
        )
        df = pd.concat([df, extra])
        print(f"[warn] {ticker} {ymd} 행이 원천에 없어 시장지도 종가로 보강", file=sys.stderr)
        last = ts
    return df.sort_index()


def fetch_ohlcv(
    ticker: str, days: int = 800, market: str | None = None, name: str | None = None
) -> pd.DataFrame:
    """일별 OHLCV를 **KRX 정규장(15:30) 마감가** 기준으로 돌려준다. (기존 구현은 `fetch_ohlcv_deprecated`)

    ① 야후 파이낸스(KRX 정규장 종가, 분할 반영) → ② KRX 정보데이터시스템(`adjusted=False`)
    → ③ (마지막 수단) 네이버 금융 — 순서로 원천을 고르고, 어느 원천이든
    ④ 시장지도(`prices.parquet`)의 최신 거래일까지만 남겨 장중·프리마켓·시간외(NXT) 행을
    잘라낸 뒤 ⑤ 최근 두 거래일 종가를 시장지도 값으로 고정한다.

    그래서 현재가·전일 대비·등락률·최근 종가가 `https://labwons.com/` 시장지도와 1원도
    어긋나지 않고, NXT 등 비정규장 가격이 섞이지 않는다.
    """
    table = market_prices()
    dates = market_dates(table)
    limit = pd.Timestamp(dates[-1]) if dates else None

    df = _fetch_ohlcv_yahoo(ticker, days=days, market=market)
    source = "yahoo"
    if df.empty:
        df = _fetch_ohlcv_krx(ticker, days=days)
        source = "krx"
    if df.empty:
        print(f"[warn] {ticker} 정규장 원천(야후·KRX) 실패 — 네이버 금융으로 대체(NXT 포함 가능)", file=sys.stderr)
        df = fetch_ohlcv_deprecated(ticker, days=days)
        source = "naver"
    if df.empty:
        raise RuntimeError(f"{ticker} 일별 시세를 가져오지 못했습니다.")

    if limit is not None:
        df = df[df.index <= limit]
    df = _overlay_market_close(df, ticker, dates)
    df = _append_market_rows(df, ticker, dates)
    if df.empty:
        raise RuntimeError(f"{ticker} 일별 시세가 비어 있습니다.")
    df = df.sort_index()
    _source(source)
    missing = [c for c in OHLCV_COLUMNS if c not in df.columns]
    if missing:
        raise RuntimeError(f"{ticker} 시세 컬럼 누락: {', '.join(missing)}")
    return df[OHLCV_COLUMNS].copy()



# --------------------------------------------------------------------------- #
# STATUS 섹션 연동 · 배치 생성
# --------------------------------------------------------------------------- #
STATUS_RE = re.compile(r'<div class="service-status-value" data-ticker="(\d{6})">(.*?)</div>', re.S)
STATUS_LINKED_RE = re.compile(r'<a class="service-status-value" data-ticker="(\d{6})"[^>]*>(.*?)</a>', re.S)
STATUS_NAME_RE = re.compile(r"<span>(.*?)</span>", re.S)
TICKER_DIR_RE = re.compile(r"\d{6}")
REPORT_TITLE_RE = re.compile(r"<title>(.*?)\((\d{6})\)", re.S)


def status_items(html_text: str) -> list[tuple[str, str]]:
    """index.html STATUS 섹션의 (티커, 종목명) 목록. 등장 순서 유지·중복 제거.

    링크 삽입 전(<div>)과 후(<a>)를 모두 읽고, `data-ticker="None"`(복수 종목) 항목은 제외한다.
    """
    found: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    for pattern in (STATUS_RE, STATUS_LINKED_RE):
        for match in pattern.finditer(html_text):
            ticker = match.group(1)
            if ticker in seen:
                continue
            seen.add(ticker)
            label = STATUS_NAME_RE.search(match.group(2))
            name = _unescape(label.group(1)).strip().rstrip("*").strip() if label else ""
            found.append((match.start(), ticker, name))
    found.sort(key=lambda item: item[0])
    return [(ticker, name) for _pos, ticker, name in found]


def existing_stock_items(docs: Path) -> list[tuple[str, str]]:
    """`docs/stocks/` 에 이미 생성된 종목 (티커, "") 목록. 티커 오름차순.

    STATUS 섹션에서 빠진 종목도 매 배치마다 최신 시세·최신 UI 로 갱신하기 위해 쓴다.
    6자리 숫자 디렉터리 가운데 `index.html` 이 있는 것만 대상으로 하며, 종목명은 비워
    두어 `resolve_or_fallback(ticker, "")` 이 상장 목록/`pykrx` 에서 해석하게 한다.
    """
    stocks = docs / "stocks"
    if not stocks.is_dir():
        return []
    return [
        (child.name, "")
        for child in sorted(stocks.iterdir(), key=lambda p: p.name)
        if child.is_dir() and TICKER_DIR_RE.fullmatch(child.name) and (child / "index.html").is_file()
    ]


def _report_name(path: Path) -> str:
    """이밌 생성된 종목 리포트의 `<title>` 에서 종목명만 꿈어낸다. 없으면 빈 문자열."""
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:4000]
    except OSError:
        return ""
    match = REPORT_TITLE_RE.search(head)
    if not match:
        return ""
    name = re.sub(r"^\s*LAB[^:]*:\s*", "", match.group(1))
    return _unescape(name).strip()


def existing_stock_items_with_names(docs: Path) -> list[tuple[str, str]]:
    """`docs/stocks/` 에 이미 생성된 종목 (티커, 종목명). 이름은 기존 리포트에서 읽는다.

    `existing_stock_items` 는 이름을 비워 두고 상장 목록·`pykrx` 해석에 맡기는데, 그 조회가
    실패하면 `resolve_or_fallback` 이 예외를 던져 리포트를 갱신하지 못한다(2026-12-12
    `BUILD STOCKS` 에서 STATUS 외 기존 종목 61개가 실패). 기존 리포트의 `<title>` 에
    종목명이 있으므로 네트워크 없이 그값을 쓴다.
    """
    stocks = docs / "stocks"
    return [(ticker, _report_name(stocks / ticker / "index.html"))
            for ticker, _ in existing_stock_items(docs)]


def linkify_status(index: Path) -> int:
    """STATUS 섹션 항목을 `<a href="/stocks/{ticker}/">` 로 감싼다. 변경 건수 반환.

    이미 링크된 상태라면 아무것도 하지 않으므로 여러 번 실행해도 안전하다.
    레이아웃/색은 기존 `.service-status-value` 스타일을 그대로 물려받는다.
    """
    text = index.read_text(encoding="utf-8")

    def repl(match: "re.Match[str]") -> str:
        ticker, inner = match.group(1), match.group(2)
        return (
            f'<a class="service-status-value" data-ticker="{ticker}" '
            f'href="/stocks/{ticker}/" target="_blank" rel="noopener" '
            f'style="text-decoration:none;color:inherit;">{inner}</a>'
        )

    new_text, count = STATUS_RE.subn(repl, text)
    if count:
        index.write_text(new_text, encoding="utf-8")
    return count


def resolve_or_fallback(ticker: str, name: str = "") -> TickerInfo:
    """상장 목록 조회가 실패해도 index.html 의 종목명으로 최소 정보를 구성한다."""
    try:
        return resolve_ticker(ticker)
    except Exception:
        if not name:
            raise
        return TickerInfo(ticker=ticker, name=name, market="KOSPI")


def generate_report(info: TickerInfo, docs: Path, days: int = 800) -> tuple[Path, dict[str, Any], dict[str, Any] | None]:
    """한 종목의 리포트를 `docs/stocks/{ticker}/index.html` 로 생성한다."""
    raw = fetch_ohlcv(info.ticker, days=days, market=info.market, name=info.name)
    raw = raw[raw["종가"] > 0]
    if len(raw) < 30:
        raise RuntimeError(f"시세 데이터가 부족합니다 ({len(raw)}행).")

    ind = compute_indicators(raw)
    tech = summarize_technicals(raw, ind)
    tech["_ind"] = ind
    tech["asof_date"] = f"{raw.index[-1]:%Y-%m-%d}"
    first, lastd = raw.index[0], raw.index[-1]
    tech["range"] = f"{first:%Y.%m.%d} ~ {lastd:%Y.%m.%d}"
    tech["generated_at"] = _generated_at()

    fund = fetch_fundamentals(info.ticker)
    doc = build_html(info, raw, tech, fund)

    out = docs / "stocks" / info.ticker / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    return out, tech, fund


def _headline(info: TickerInfo, tech: dict[str, Any]) -> str:
    return (
        f"{info.name}({info.ticker}) {fmt_price(tech['last'])}원, "
        f"1년 {fmt_pct(tech['returns']['1Y'], 1, sign=True)}"
    )


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="종목 분석 HTML 리포트 배치 생성기 (labwons.com)")
    ap.add_argument("query", nargs="?", help="종목코드(000660) 또는 종목명(SK하이닉스). 생략하면 STATUS 섹션 + 기존 종목 전체")
    ap.add_argument("--docs", default=str(DEFAULT_DOCS), help="docs 디렉터리 (기본: 저장소의 docs)")
    ap.add_argument("--only", help="쉼표로 구분한 종목코드 목록 (STATUS 섹션 중 일부만 생성)")
    ap.add_argument("--days", type=int, default=800, help="시세 조회 기간(일). 기본 800")
    ap.add_argument("--out", help="단일 종목 모드의 출력 경로")
    ap.add_argument("--data-json", help="계산된 데이터를 JSON 으로 저장 (검증용)")
    ap.add_argument("--no-linkify", action="store_true", help="STATUS 섹션 링크 삽입 생략")
    ap.add_argument("--no-feeds", action="store_true", help="sitemap.xml / feed.xml 반영 생략")
    ap.add_argument("--jobs", type=int, default=3, help="동시 생성 종목 수. 기본 3")
    args = ap.parse_args(list(argv) if argv is not None else None)

    docs = Path(args.docs).resolve()
    started = time.time()

    # ------------------------------------------------------------------ 단일 종목
    if args.query:
        info = resolve_ticker(args.query)
        print(f"[info] {info.name} ({info.ticker}) · {info.market}")
        if args.out:
            raw = fetch_ohlcv(info.ticker, days=args.days, market=info.market, name=info.name)
            raw = raw[raw["종가"] > 0]
            if len(raw) < 30:
                raise RuntimeError(f"시세 데이터가 부족합니다 ({len(raw)}행).")
            ind = compute_indicators(raw)
            tech = summarize_technicals(raw, ind)
            tech["_ind"] = ind
            tech["asof_date"] = f"{raw.index[-1]:%Y-%m-%d}"
            first, lastd = raw.index[0], raw.index[-1]
            tech["range"] = f"{first:%Y.%m.%d} ~ {lastd:%Y.%m.%d}"
            tech["generated_at"] = _generated_at()
            fund = fetch_fundamentals(info.ticker)
            doc = build_html(info, raw, tech, fund)
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(doc, encoding="utf-8")
        else:
            out, tech, fund = generate_report(info, docs, days=args.days)
        if args.data_json:
            payload = Path(args.data_json)
            payload.parent.mkdir(parents=True, exist_ok=True)
            payload.write_text(
                json.dumps(
                    {
                        "info": info.__dict__,
                        "tech": {k: v for k, v in tech.items() if not k.startswith("_")},
                        "fund": fund,
                    },
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                ),
                encoding="utf-8",
            )
            print(f"[ok] 데이터 JSON: {payload}")
        print(f"[ok] {out}  ({out.stat().st_size/1024:.1f} KB)")
        print(f"[url] {SITE_URL}/stocks/{info.ticker}/")
        if not args.no_feeds:
            for line in publish_feeds(docs, info, _headline(info, tech)):
                print(f"[feed] {line}")
        _print_source_stats()
        return 0

    # ------------------------------------------------------------------ STATUS 전체
    index = docs / "index.html"
    if not index.is_file():
        print(f"[error] {index} 가 없습니다.", file=sys.stderr)
        return 1

    items = status_items(index.read_text(encoding="utf-8"))

    if not args.no_linkify:
        linked = linkify_status(index)
        print(f"[status] STATUS 섹션 링크 {linked}건 삽입 (이미 링크된 항목 제외)")
    if args.only:
        wanted = {t.strip() for t in args.only.split(",") if t.strip()}
        items = [item for item in items if item[0] in wanted]
    else:
        # STATUS 에서 빠진 기존 종목(docs/stocks/{ticker}/)도 함께 갱신한다.
        # 중복은 STATUS 항목을 우선하고(종목명 유지), 새 종목은 티커 순으로 뒤에 붙인다.
        known = {ticker for ticker, _name in items}
        added = [item for item in existing_stock_items_with_names(docs) if item[0] not in known]
        if added:
            print(f"[status] STATUS 외 기존 종목 {len(added)}개 추가: " + ", ".join(t for t, _ in added))
        items = items + added
    if not items:
        print("[status] 생성할 종목을 찾지 못했습니다.")
        return 0

    print(f"[status] 대상 종목 {len(items)}개: " + ", ".join(f"{t}({n})" if n else t for t, n in items))

    def process(item: tuple[str, str]) -> tuple[str, str, str, Any]:
        """한 종목 생성. (티커, 'ok'|'failed', 메시지, 피드 반영 정보) 반환.

        sitemap.xml / feed.xml 은 공유 파일이라 여기서 쓰지 않고, 생성이 모두 끝난 뒤
        메인 스레드에서 순서대로 반영한다. 예외는 밖으로 던지지 않는다.
        """
        ticker, name = item
        tick_started = time.time()
        try:
            info = resolve_or_fallback(ticker, name)
            out, tech, _fund = generate_report(info, docs, days=args.days)
            elapsed = time.time() - tick_started
            detail = (f"{info.name}({ticker}) · {info.market} · {tech['asof_date']} 기준 "
                      f"→ docs/stocks/{ticker}/index.html ({out.stat().st_size/1024:.1f} KB, {elapsed:.1f}s)")
            return ticker, "ok", detail, (info, _headline(info, tech))
        except Exception as error:  # 종목 단위 실패는 배포를 막지 않는다
            return ticker, "failed", f"{name} {type(error).__name__}: {error}", None

    ok: list[str] = []
    failed: list[tuple[str, str, str]] = []
    jobs = max(1, args.jobs)
    if jobs == 1:
        results = [process(item) for item in items]
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(process, items))

    for ticker, state, detail, feed_payload in results:
        if state == "ok":
            ok.append(ticker)
            print(f"[ok] {detail}")
            if feed_payload is not None and not args.no_feeds:
                info, headline = feed_payload
                for line in publish_feeds(docs, info, headline):
                    print(f"[feed] {ticker} {line}")
        else:
            name = next((n for t, n in items if t == ticker), "")
            failed.append((ticker, name, detail))
            print(f"[warn] {ticker} 리포트 생성 실패: {detail}", file=sys.stderr)
            print(f"::warning title=stock report {ticker}::리포트 생성 실패 — {detail}")

    total = time.time() - started
    print(f"[stockreports] {len(ok)}/{len(items)} 성공 · {total:.1f}s")
    if failed:
        print("[stockreports] 실패: " + ", ".join(f"{t}({n})" for t, n, _ in failed))
    _print_source_stats()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

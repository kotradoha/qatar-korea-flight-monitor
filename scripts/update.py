#!/usr/bin/env python3
"""
카타르항공 도하<->서울 운항 모니터 - 데이터 수집 스크립트
GitHub Actions에서 매시간 실행되어 docs/data.json 을 갱신한다.

설계 원칙:
  - 정합성 우선: 확인되지 않은 상태를 '정상'으로 단정하지 않는다.
    조회 실패(네트워크/차단)와 '해당일 미운항'을 구분한다.
  - 견고성: HTTP 요청은 재시도한다. 개별 편/부가 소스 실패가 전체를 무너뜨리지 않는다.
  - 열화(degraded) 표시: 실시간 확인이 하나도 안 되면 data.json에 degraded=True를
    기록해 프론트가 '스케줄 기준·확인 중'으로 정직하게 표시하도록 한다.

데이터 출처(화면에 실제로 표시되는 것):
  - FlightStats(Cirium) 비공식 JSON 엔드포인트 — 운항 상태·시각(공항 게이트 기준)
  - SafeAirspace — 카타르 영공 폐쇄·권고
  - 카타르항공 발행 스케줄(코드 내 하드코딩) — '예매 가능' 향후편

status kind (프론트에서 한/영 라벨로 변환):
  sched / inflight / landed / cancelled / diverted / delayed
  plan(정기 스케줄 예정) / no_service(스케줄상 미운항) / checking(확인 실패·대기)
"""
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, date, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "docs" / "data.json"

TZ_DOHA = ZoneInfo("Asia/Qatar")
TZ_SEOUL = ZoneInfo("Asia/Seoul")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# 감시 대상 핵심 편. arr_tz를 명시해 문자열 파싱 의존을 제거한다.
FLIGHTS = {
    "QR858": {
        "route": "도하 (DOH) → 인천 (ICN)", "route_en": "Doha (DOH) → Incheon (ICN)",
        "origin_tz": "doha", "arr_tz": "seoul",
        # 하마드공항 전광판 기준 정기 스케줄(도하 03:30 출발 / 서울 18:30 도착).
        # 02:20→02:05→04:05→(03:30)→03:45 로 여러 차례 변경됨. 근접편은 FlightStats 실측으로 자동 반영되고,
        # 이 하드코딩 기준값은 향후편 폴백 및 스케줄 변경 감지(schedule_review)의 비교 기준이다.
        "sched_dep": "03:30", "sched_arr": "18:30",
        "labels": {"dep": "출발 (도하)", "arr": "도착 (인천)"},
        "labels_en": {"dep": "Departure (Doha)", "arr": "Arrival (Incheon)"},
        "daily": True,
        "note": "매일 운항", "note_en": "Daily",
    },
    "QR859": {
        "route": "인천 (ICN) → 도하 (DOH)", "route_en": "Incheon (ICN) → Doha (DOH)",
        "origin_tz": "seoul", "arr_tz": "doha",
        "sched_dep": "01:20", "sched_arr": "05:20",
        "labels": {"dep": "출발 (인천)", "arr": "도착 (도하)"},
        "labels_en": {"dep": "Departure (Incheon)", "arr": "Arrival (Doha)"},
        "daily": True,
        "note": "매일 운항", "note_en": "Daily",
    },
    "QR862": {
        "route": "도하 (DOH) → 인천 (ICN)", "route_en": "Doha (DOH) → Incheon (ICN)",
        "origin_tz": "doha", "arr_tz": "seoul",
        "sched_dep": "20:25", "sched_arr": "익일 11:25",   # 2026-08 기준 현재 시간표(종전 19:45/10:30에서 변경)
        "labels": {"dep": "출발 (도하)", "arr": "도착 (인천)"},
        "labels_en": {"dep": "Departure (Doha)", "arr": "Arrival (Incheon)"},
        "daily": False, "dow": 3,   # 목요일(Mon=0)
        "note": "매주 목요일 운항",
        "note_en": "Weekly on Thursdays",
    },
    "QR863": {
        "route": "인천 (ICN) → 도하 (DOH)", "route_en": "Incheon (ICN) → Doha (DOH)",
        "origin_tz": "seoul", "arr_tz": "doha",
        "sched_dep": "18:30", "sched_arr": "22:30",
        "labels": {"dep": "출발 (인천)", "arr": "도착 (도하)"},
        "labels_en": {"dep": "Departure (Incheon)", "arr": "Arrival (Doha)"},
        "daily": False, "dow": 4,   # 금요일
        "note": "매주 금요일 운항",
        "note_en": "Weekly on Fridays",
    },
}

# 핵심편 외 도하<->서울 임시·추가편 스캔 후보. 실제 편성 확인 시 자동 추가된다.
# 짝수(DOH→ICN)·홀수(ICN→DOH) 양방향을 모두 포함해 향후 신규편을 어느 방향이든 감지한다.
EXTRA_CANDIDATES = ["860", "861", "864", "865", "866", "867",
                    "868", "869", "870", "871", "872", "873", "888", "889"]
ROUTE_APS = {"DOH", "ICN"}

DOW_KR = ["월", "화", "수", "목", "금", "토", "일"]
DOW_EN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DELAY_ALERT_MIN = 20  # 분


class FetchError(Exception):
    """네트워크/HTTP 실패 (조회 자체가 안 됨). '해당일 미운항'과 구분하기 위함."""


def tz_of(key):
    return TZ_DOHA if key == "doha" else TZ_SEOUL


def http_get(url, timeout=25, retries=3):
    """지수적 백오프로 재시도. 최종 실패 시 FetchError."""
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            if i < retries - 1:
                time.sleep(1.5 * (i + 1))
    raise FetchError(str(last))


# FlightStats(비공식) 회로차단기 — 죽었을 때 실행이 수십 분 걸려 갱신이 멈추는 것을 방지.
_FS_BREAKER = {"fails": 0, "off": False, "limit": 5}


def fetch_flight(number, d):
    """FlightStats JSON 조회.
    반환: 편 dict(성공) / None(HTTP는 됐으나 해당일 편 데이터 없음).
    네트워크·HTTP 실패 시 FetchError 발생(호출부에서 '확인 실패'로 처리)."""
    if _FS_BREAKER["off"]:                       # 이번 실행에서 이미 죽음 판정 → 즉시 실패(빠른 종료)
        raise FetchError("flightstats unavailable (circuit open)")
    url = (f"https://www.flightstats.com/v2/api-next/flight-tracker/"
           f"QR/{number}/{d.year}/{d.month}/{d.day}")
    try:
        body = http_get(url, timeout=10, retries=1)   # 죽어있을 때 실행이 길어지지 않게 짧게
        raw = json.loads(body)
    except (FetchError, ValueError) as e:        # 네트워크 실패·비-JSON 모두 실패로 집계
        _FS_BREAKER["fails"] += 1
        if _FS_BREAKER["fails"] >= _FS_BREAKER["limit"] and not _FS_BREAKER["off"]:
            _FS_BREAKER["off"] = True
            print("[warn] FlightStats 연속 실패 — 회로 차단(이후 조회 건너뜀, 전광판·스케줄 대체)", file=sys.stderr)
        raise e if isinstance(e, FetchError) else FetchError(f"non-JSON response: {e}")
    _FS_BREAKER["fails"] = 0                      # 성공하면 연속 실패 카운터 초기화
    data = raw.get("data") or {}
    if not data or not data.get("status"):
        return None
    sched = data.get("schedule") or {}
    status = data.get("status") or {}
    note = data.get("flightNote") or {}
    delay = status.get("delay") or {}

    def mins(side):
        try:
            return int(((delay.get(side) or {}).get("minutes")) or 0)
        except (TypeError, ValueError):
            return 0

    code = (status.get("statusCode") or "U").upper()
    if note.get("canceled"):
        code = "C"
    return {
        "code": code,
        "dep_ap": ((data.get("departureAirport") or {}).get("fs") or "").upper(),
        "arr_ap": ((data.get("arrivalAirport") or {}).get("fs") or "").upper(),
        "dep_sched_utc": sched.get("scheduledDepartureUTC"),
        "arr_sched_utc": sched.get("scheduledArrivalUTC"),
        "dep_est_utc": sched.get("estimatedActualDepartureUTC"),
        "arr_est_utc": sched.get("estimatedActualArrivalUTC"),
        "delay_dep": mins("departure"),
        "delay_arr": mins("arrival"),
    }


def to_local(utc_str, tz):
    if not utc_str:
        return None
    try:
        dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
        return dt.astimezone(tz).strftime("%H:%M")
    except ValueError:
        return None


def to_local_dt(utc_str, tz):
    """UTC ISO 문자열 → 해당 tz의 aware datetime. 실패 시 None."""
    if not utc_str:
        return None
    try:
        return datetime.fromisoformat(utc_str.replace("Z", "+00:00")).astimezone(tz)
    except ValueError:
        return None


def fmt_rel(dt, base_date):
    """시각을 'HH:MM'로, 도착이 출발일보다 뒤면 '익일 HH:MM'(+N일)로 표기.
    야간편(예: QR862 도하 19:45 출발 → 서울 익일 10:30 도착)의 날짜 넘김을 잃지 않는다."""
    if dt is None:
        return None
    hm = dt.strftime("%H:%M")
    delta = (dt.date() - base_date).days
    if delta <= 0:
        return hm
    if delta == 1:
        return "익일 " + hm
    return f"+{delta}일 " + hm


def classify(fs, entry, fno, offset, d, alerts):
    """편 dict를 받아 entry 상태를 채우고, 배지 반영용 badge kind를 반환."""
    code = fs["code"]
    worst = max(fs["delay_dep"], fs["delay_arr"])
    entry["confirmed"] = True
    entry["delay"] = worst
    if code == "C":
        entry["kind"], entry["cls"] = "cancelled", "crit"
        alerts.append({"flight": fno, "date": d.isoformat(), "type": "cancelled"})
        return "cancelled" if offset >= 0 else None
    if code in ("D", "R"):
        entry["kind"], entry["cls"] = "diverted", "crit"
        alerts.append({"flight": fno, "date": d.isoformat(), "type": "diverted"})
        return "diverted"
    delayed_now = fs["delay_dep"] >= DELAY_ALERT_MIN or fs["delay_arr"] >= DELAY_ALERT_MIN
    if delayed_now and code == "S":            # 아직 출발 전 → '지연' 상태
        entry["kind"], entry["cls"] = "delayed", "warn"
        entry["delay_dep"], entry["delay_arr"] = fs["delay_dep"], fs["delay_arr"]  # 출발·도착 각각
        alerts.append({"flight": fno, "date": d.isoformat(), "type": "delay",
                       "minutes": worst, "dep": fs["delay_dep"], "arr": fs["delay_arr"]})
        return ("delayed", worst) if offset >= 0 else None
    # 비행 중(A)·도착 완료(L): 기본 상태는 유지하되, 지연이 크면 함께 표기
    _k = {"S": "sched", "A": "inflight", "L": "landed"}.get(code)
    if _k is None:                             # 미지 상태코드 → '정상'으로 단정하지 않고 '확인 중'
        entry["kind"], entry["cls"] = "checking", "plan"
        return None
    entry["kind"] = _k
    entry["cls"] = "good"
    if delayed_now and code in ("A", "L"):
        entry["delay_dep"], entry["delay_arr"] = fs["delay_dep"], fs["delay_arr"]  # 상태색은 녹색 유지
        if code == "A":
            alerts.append({"flight": fno, "date": d.isoformat(), "type": "delay",
                           "minutes": worst, "dep": fs["delay_dep"], "arr": fs["delay_arr"]})
            return ("delayed", worst)
    return None


def _mark_suspended(fdict, note, note_en, until, source, url=None):
    """정기편을 '임시 미운영'으로 표시한다. 카드(표)는 그대로 두고, 미확정(plan)·확인중 예정일을
    'suspended'로 바꾼다. 확정 결항/지연 등 실데이터가 있는 날은 건드리지 않는다."""
    fdict["suspended"] = True
    fdict["suspended_source"] = source          # "operator"(운영자 지정) | "auto"(자동 감지)
    if note:
        fdict["suspended_note"] = note
        fdict["suspended_note_en"] = note_en or note
    if until:
        fdict["suspended_until"] = until
    if url and str(url).startswith(("http://", "https://")):
        fdict["suspended_url"] = url            # 공식 운휴/변경 공지 링크(있으면 배너에 표시)
    for day in fdict.get("days", []):
        if not day.get("confirmed") and day.get("kind") in ("plan", "checking"):
            day["kind"], day["cls"] = "suspended", "susp"


def _eff_sched(cfg, d, ov_list, obs=None):
    """날짜 d(date)에 유효한 (sched_dep, sched_arr) 반환. 우선순위: 하드코딩 < FlightStats 관측 < 운영자 지정.
    - obs=(관측 dep HHMM, 관측 arr HHMM): FlightStats가 준 '현재 발행 스케줄'(근접일에서 관측).
      항공사가 정기 스케줄을 바꾸면 조회창(±1일)에 들어오는 순간부터 향후편에 자동 반영된다.
    - ov_list(schedule_overrides): 운영자 지정(효력일 'from' 기준). 관측값보다 우선(최종 확정).
      형식(편별): {"from":"2026-08-01","dep":"02:05","arr":"16:50"} 또는 그 리스트."""
    dep = cfg.get("sched_dep")
    arr = cfg.get("sched_arr")
    if obs:                       # FlightStats 관측 발행 스케줄(자동 반영)
        od, oa = obs
        if od:
            dep = od
        if oa:
            arr = ("익일 " + oa) if str(cfg.get("sched_arr", "")).strip().startswith("익일") else oa
    items = ov_list if isinstance(ov_list, list) else ([ov_list] if isinstance(ov_list, dict) else [])
    applicable = []
    for ov in items:
        if not isinstance(ov, dict):
            continue
        frm = str(ov.get("from") or "").strip()[:10]
        try:
            if frm and date.fromisoformat(frm) <= d:
                applicable.append((frm, ov))
        except ValueError:
            pass
    for _frm, ov in sorted(applicable, key=lambda x: x[0]):
        if ov.get("dep"):
            dep = str(ov["dep"]).strip()
        if ov.get("arr"):
            arr = str(ov["arr"]).strip()
    return dep, arr


def build_core_flight(fno, cfg, now_utc, alerts, health, sched_ovs=None):
    num = fno[2:]
    tz = tz_of(cfg["origin_tz"])
    arr_tz = tz_of(cfg["arr_tz"])
    today_local = now_utc.astimezone(tz).date()
    days = []
    badge = None                # 확정 상태가 있으면 여기에 설정
    confirmed_any = False
    net_error = False
    sched_checked = 0           # 근접(±3일) 예정일 중 조회 '성공' 건수
    sched_absent = 0            # 그 중 해당 편이 아예 없던(None) 건수 → 운휴 신호
    sched_obs = {}              # FlightStats '예정(scheduled)' 출발시각 관측(정기 스케줄 변경 감지용)

    # 표시 정책:
    #  - '도착일이 오늘 이후'인 편만 표시한다(도착 당일까지 유지 → 오늘 도착 완료편도 남는다).
    #    · 야간편(예: QR862 목 출발 → 금 도착)은 어제 출발했어도 오늘 도착했으면 오늘 하루는 남긴다.
    #  - 오늘 ±3일 안은 FlightStats로 실시간 상태(비행중/도착완료/지연/결항)를 확인,
    #    ±3일 밖은 발행 스케줄(운항 예정)로 채워 카타르항공 검색 결과와 동일 범위로 맞춘다.
    horizon = 7 if cfg["daily"] else 14   # 매일편 1주, 비정기편은 향후 2주 내 운항 요일
    overnight = 1 if str(cfg.get("sched_arr", "")).strip().startswith("익일") else 0  # 도착이 익일인 야간편
    _ov_list = (sched_ovs or {}).get(fno)   # 이 편의 정기 스케줄 변경(효력일 기준)
    _obs_dep = _obs_arr = None              # FlightStats로 관측한 '현재 발행 스케줄'(향후편 자동 반영용)
    for offset in range(-1, horizon + 1):   # -1: 어제 출발해 오늘 도착한 야간편을 놓치지 않도록
        d = today_local + timedelta(days=offset)
        if not cfg["daily"] and d.weekday() != cfg.get("dow", 3):   # 비정기편은 지정 운항 요일만
            continue
        # 이 날짜에 유효한 스케줄: 하드코딩 < FlightStats 관측(자동 반영) < 운영자 지정. 향후편에 적용.
        _eff_dep, _eff_arr = _eff_sched(cfg, d, _ov_list, (_obs_dep, _obs_arr))
        # 도착일이 이미 지난 편은 제외 — 단 '도착일'은 출발지 날짜뿐 아니라 도착지 시간대로도 판단한다.
        #   (인천→도하 저녁편 등: 서울이 자정을 넘겨도 도하 도착 당일이면 계속 보여야 함)
        origin_keep = not ((d + timedelta(days=overnight)) < today_local)
        arr_keep = True
        try:
            _dh, _dm = map(int, str(cfg["sched_dep"]).split(":"))
            _sa = str(cfg["sched_arr"]).replace("익일", "").strip()
            _ah, _am = map(int, _sa.split(":"))
            _dep_dt = datetime(d.year, d.month, d.day, _dh, _dm, tzinfo=tz)
            _base = _dep_dt.astimezone(arr_tz).date()
            for _off in (0, 1):
                _cd = _base + timedelta(days=_off)
                _cand = datetime(_cd.year, _cd.month, _cd.day, _ah, _am, tzinfo=arr_tz)
                if timedelta(hours=1) <= (_cand - _dep_dt) <= timedelta(hours=15):
                    arr_keep = not (_cand.date() < now_utc.astimezone(arr_tz).date())
                    break
        except (ValueError, KeyError):
            arr_keep = True   # 계산 실패 시 유지 판단은 출발지 기준(origin_keep)에 맡김
        if not (origin_keep or arr_keep):
            continue
        entry = {
            "date": d.isoformat(),
            "label": f"{d.month}/{d.day} ({DOW_KR[d.weekday()]})",
            "label_en": f"{DOW_EN[d.weekday()]} {d.month}/{d.day}",
            # 시각은 카타르항공 스케줄 기준(효력일 반영). 근접(±3일)은 아래 FlightStats 실측으로 대체됨.
            "dep": _eff_dep, "arr": _eff_arr,
            # 현재 발행 스케줄(HHMM)을 따로 보관 — 전광판 지연 계산이 낡은 예정시각에 속지 않도록 대조에 사용.
            "sched_dep_eff": _hhmm_norm(_eff_dep),
            "sched_arr_eff": _hhmm_norm(str(_eff_arr or "").replace("익일", "").strip()),
            "kind": "plan", "cls": "plan", "delay": 0, "confirmed": False,
        }
        near = offset <= 3   # 운휴 감지·확인 실패 판정은 근접일만(먼 미래는 데이터 없어도 '미운항' 아님)
        # FlightStats flight-tracker는 실측상 '어제~내일(±1일)'만 데이터를 제공한다(그 밖은 None).
        # 조회를 더 늘려도 실효 없이 오류(레이트리밋)만 늘어 ±3일까지만 조회(±1 실측+여유).
        # 그 밖 향후편은 항공사 발행 스케줄(schedule_overrides/하드코딩)로 채운다.
        if offset <= 3:
            try:
                fs = fetch_flight(num, d)
                health["ok"] += 1
            except FetchError:
                fs = None
                health["err"] += 1
                if near:             # 근접일 조회 실패만 '확인 중'(먼 미래 실패는 예매 가능 유지)
                    net_error = True
                    entry["kind"], entry["cls"] = "checking", "plan"
            else:
                if near:
                    sched_checked += 1   # 조회 자체는 성공(네트워크 정상)
                if fs:
                    code = fs["code"]
                    confirmed_any = True
                    entry["confirmed"] = True   # 이 날짜 상태가 실데이터로 확인됨(영공 폐쇄 판정의 근거가 됨)
                    # 현재 '발행 스케줄' 관측: 조회창 안 가장 미래(내일)까지의 발행 시각을 기억해 향후편(플랜)에
                    #   자동 반영한다. 항공사가 일정을 바꾸면 그 날짜가 조회창에 들어오는 순간부터 전파된다.
                    #   (발행 스케줄 dep_sched/arr_sched는 지연·예상이 아닌 확정 시각이라 신뢰 가능)
                    _osd = to_local(fs.get("dep_sched_utc"), tz)
                    _osa = to_local(fs.get("arr_sched_utc"), arr_tz)
                    if _osd:
                        _obs_dep = _osd
                    if _osa:
                        _obs_arr = _osa
                    # 정기 스케줄 변경 감지(운영자 안내용 보조 신호): 유효 스케줄과 다른 발행 시각을 기록.
                    _sd = to_local(fs.get("dep_sched_utc"), tz)
                    if _sd and _sd != _eff_dep:
                        _rec = sched_obs.setdefault(_sd, {"count": 0, "from": d.isoformat()})
                        _rec["count"] += 1
                        if d.isoformat() < _rec["from"]:
                            _rec["from"] = d.isoformat()
                    worst = max(fs["delay_dep"], fs["delay_arr"])
                    entry["delay"] = worst
                    # ±3일 이내: 실제(예상→예정) 시각을 반영 → 스케줄 변경/지연(예: 17:05→17:15)까지 표시.
                    #  날짜 넘김(야간편)은 출발일 기준으로 '익일' 표기를 유지한다.
                    dep_dt = to_local_dt(fs["dep_est_utc"], tz) or to_local_dt(fs["dep_sched_utc"], tz)
                    arr_dt = to_local_dt(fs["arr_est_utc"], arr_tz) or to_local_dt(fs["arr_sched_utc"], arr_tz)
                    dep_t = fmt_rel(dep_dt, d)
                    arr_t = fmt_rel(arr_dt, d)
                    if dep_t:
                        entry["dep"] = dep_t
                    if arr_t:
                        entry["arr"] = arr_t
                    if code == "C":
                        entry["kind"], entry["cls"] = "cancelled", "crit"
                        alerts.append({"flight": fno, "date": d.isoformat(), "type": "cancelled"})
                        badge = {"state": "crit", "kind": "cancelled"}
                    elif code in ("D", "R"):
                        entry["kind"], entry["cls"] = "diverted", "crit"
                        alerts.append({"flight": fno, "date": d.isoformat(), "type": "diverted"})
                        badge = {"state": "crit", "kind": "diverted"}
                    elif code == "A":          # 현재 비행 중 — 상태는 녹색 유지, 지연이 크면 지연만 별도 표기
                        entry["kind"], entry["cls"] = "inflight", "good"
                        if fs["delay_dep"] >= DELAY_ALERT_MIN or fs["delay_arr"] >= DELAY_ALERT_MIN:
                            entry["delay_dep"], entry["delay_arr"] = fs["delay_dep"], fs["delay_arr"]
                            alerts.append({"flight": fno, "date": d.isoformat(), "type": "delay",
                                           "minutes": worst, "dep": fs["delay_dep"], "arr": fs["delay_arr"]})
                            if badge is None or badge.get("state") == "good":
                                badge = {"state": "warn", "kind": "delayed", "delay": worst}
                    elif code == "L":          # 도착 완료 — 당일 편은 숨기지 않고 '착륙'으로 표시(지연 도착이면 함께)
                        entry["kind"], entry["cls"] = "landed", "good"
                        if fs["delay_dep"] >= DELAY_ALERT_MIN or fs["delay_arr"] >= DELAY_ALERT_MIN:
                            entry["delay_dep"], entry["delay_arr"] = fs["delay_dep"], fs["delay_arr"]
                    elif (fs["delay_dep"] >= DELAY_ALERT_MIN or fs["delay_arr"] >= DELAY_ALERT_MIN) and code == "S":
                        entry["kind"], entry["cls"] = "delayed", "warn"
                        entry["delay_dep"], entry["delay_arr"] = fs["delay_dep"], fs["delay_arr"]  # 출발·도착 각각
                        alerts.append({"flight": fno, "date": d.isoformat(), "type": "delay",
                                       "minutes": worst, "dep": fs["delay_dep"], "arr": fs["delay_arr"]})
                        if badge is None or badge.get("state") == "good":
                            badge = {"state": "warn", "kind": "delayed", "delay": worst}
                    elif code == "S":          # 정시 예정(확인됨)
                        entry["kind"], entry["cls"] = "sched", "good"
                    else:                      # 알 수 없는/새 상태 코드 → '정상'으로 오인하지 않고 '확인 중'
                        entry["kind"], entry["cls"] = "checking", "plan"
                else:
                    if near:
                        sched_absent += 1      # 근접일 조회는 됐으나 편 없음(운휴 후보). 먼 미래 없음은 무시.
                # fs None → '예매 가능'(plan, 유효 스케줄) 유지
        days.append(entry)

    # 배지 결정: 확정 이상상태 > 확정 정상 > 확인 실패(check) > 정상(추정)
    if badge is None:
        if confirmed_any:
            badge = {"state": "good", "kind": "normal"}
        elif net_error:
            badge = {"state": "check", "kind": "checking"}   # 확인 실패
        else:
            badge = {"state": "good", "kind": "normal"}

    # 임시 운휴(미운영) 자동 신호: 근접 예정일을 2일 이상 조회 성공했는데 '모두' 편이 없으면
    #   해당 정기편이 그 기간 운항하지 않는 것으로 본다(단발 데이터 누락 오탐 방지 위해 2건 이상 요구).
    #   최종 확정은 main()에서 파이프라인이 열화(degraded)가 아닐 때만 반영한다.
    susp_auto = (sched_checked >= 2 and sched_absent == sched_checked)

    # 정기 스케줄 변경 감지: 유효 스케줄과 다른 '예정' 출발시각이 2일 이상 일관 관측되면 신호(효력일 포함).
    #   (단발 이상치·지연은 걸러진다. 지연은 '예정'이 아닌 '예상' 시각이라 여기 영향 없음.)
    sched_change = None
    if sched_obs:
        val, rec = max(sched_obs.items(), key=lambda kv: kv[1]["count"])
        if rec["count"] >= 2:
            sched_change = {"dep": val, "from": rec["from"]}

    # 실시간 위치(adsb.lol)는 화면에 표시하지 않으므로 수집하지 않는다(불필요한 외부요청 제거).
    out_cfg = {k: v for k, v in cfg.items() if k not in ("origin_tz", "arr_tz")}
    return {**out_cfg, "badge": badge, "days": days, "position": None,
            "_susp_auto": susp_auto, "_sched_change": sched_change}, confirmed_any


def discover_extra_flights(now_utc, alerts, health):
    """핵심편 외 도하<->서울 QR 임시·추가편을 스캔. 실패해도 전체에 영향 없음."""
    core = {f[2:] for f in FLIGHTS}
    doha_today = now_utc.astimezone(TZ_DOHA).date()
    found = {}
    for num in EXTRA_CANDIDATES:
        if num in core:
            continue
        try:
            days, direction, badge = [], None, {"state": "good", "kind": "normal"}
            for offset in range(-1, 4):   # -1: 어제 출발해 오늘 도착한 편도 당일까진 유지
                d = doha_today + timedelta(days=offset)
                try:
                    fs = fetch_flight(num, d)
                    health["ok"] += 1
                except FetchError:
                    health["err"] += 1
                    continue
                if not fs or fs["dep_ap"] not in ROUTE_APS or fs["arr_ap"] not in ROUTE_APS \
                        or fs["dep_ap"] == fs["arr_ap"]:
                    continue
                dep_tz = TZ_SEOUL if fs["dep_ap"] == "ICN" else TZ_DOHA
                arr_tz = TZ_SEOUL if fs["arr_ap"] == "ICN" else TZ_DOHA
                # 도착일이 이미 지난 편은 제외(도착 당일까지만 유지). 도착시각 확인되면 그 날짜로 판정.
                _arr_dt = to_local_dt(fs["arr_est_utc"], arr_tz) or to_local_dt(fs["arr_sched_utc"], arr_tz)
                if _arr_dt is not None and _arr_dt.date() < now_utc.astimezone(arr_tz).date():
                    continue
                if direction is None:
                    direction = (fs["dep_ap"], fs["arr_ap"])
                entry = {
                    "date": d.isoformat(),
                    "label": f"{d.month}/{d.day} ({DOW_KR[d.weekday()]})",
                    "label_en": f"{DOW_EN[d.weekday()]} {d.month}/{d.day}",
                    "dep": to_local(fs["dep_est_utc"], dep_tz) or to_local(fs["dep_sched_utc"], dep_tz) or "—",
                    "arr": to_local(fs["arr_est_utc"], arr_tz) or to_local(fs["arr_sched_utc"], arr_tz) or "—",
                    "kind": "sched", "cls": "good", "delay": 0, "confirmed": True,
                }
                res = classify(fs, entry, "QR" + num, offset, d, alerts)
                if res is not None:
                    if isinstance(res, tuple):
                        badge = {"state": "warn", "kind": "delayed", "delay": res[1]}
                    elif res == "cancelled":
                        badge = {"state": "crit", "kind": "cancelled"}
                    elif res == "diverted":
                        badge = {"state": "crit", "kind": "diverted"}
                days.append(entry)

            if not days or direction is None:
                continue
            arr_ap = direction[1]
            if arr_ap == "ICN":
                route, route_en = "도하 (DOH) → 인천 (ICN)", "Doha (DOH) → Incheon (ICN)"
                labels = {"dep": "출발 (도하)", "arr": "도착 (인천)"}
                labels_en = {"dep": "Departure (Doha)", "arr": "Arrival (Incheon)"}
            else:
                route, route_en = "인천 (ICN) → 도하 (DOH)", "Incheon (ICN) → Doha (DOH)"
                labels = {"dep": "출발 (인천)", "arr": "도착 (도하)"}
                labels_en = {"dep": "Departure (Incheon)", "arr": "Arrival (Doha)"}
            found["QR" + num] = {
                "route": route, "route_en": route_en, "labels": labels, "labels_en": labels_en,
                "daily": False, "temp": True,
                "note": "임시·추가 편성 (자동 감지)", "note_en": "Temporary / extra service (auto-detected)",
                "badge": badge, "days": days, "position": None,
            }
        except Exception as e:  # noqa: BLE001
            print(f"[warn] extra scan QR{num}: {e}", file=sys.stderr)
            continue
    return found


def _find_valid_until(text, start, end):
    """코드 매치 주변(뒤 380자·앞 160자)에서 유효기간 문구를 찾는다. 다양한 날짜 형식 지원."""
    win = text[end:end + 380] + "  " + text[max(0, start - 160):start]
    m = re.search(
        r"valid\s+(?:through|until|till|to)\s+"
        r"([A-Za-z]{3,}\.?\s+\d{1,2},?\s*\d{4}|\d{1,2}\s+[A-Za-z]{3,}\.?\s+\d{4}|"
        r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})",
        win, re.IGNORECASE)
    return m.group(1).strip(" .,") if m else None


def parse_advisories(text):
    """SafeAirspace 본문에서 권고 코드(CZIB/NOTAM)와 유효기간을 추출.
    서술문 오매칭을 막기 위해 접두 기관명은 단일 대문자 단어로 제한한다."""
    advisories = []
    seen = set()
    # EASA CZIB (예: "EASA CZIB 2026-07")
    for m in re.finditer(r"EASA\s+CZIB\s*([0-9]{4}-[0-9]{1,3}|[0-9]{2,}[0-9\-/]*)", text, re.IGNORECASE):
        code = re.sub(r"\s+", " ", m.group(0)).strip(" .,")
        key = code.lower()
        if key in seen:
            continue
        seen.add(key)
        advisories.append({"code": code, "valid_until": _find_valid_until(text, m.start(), m.end())})
    # NOTAM: (선택) 기관명 + NOTAM + 식별자. 예: "France NOTAM LFFF F1553/26", "NOTAM A1234/26"
    for m in re.finditer(
            r"(?:([A-Z][A-Za-z]{1,15})\s+)?NOTAM\s+((?:[A-Z]{1,4}\s+)?[A-Z]?[0-9]{2,4}/[0-9]{2})", text):
        num = re.sub(r"\s+", " ", m.group(2)).strip()
        key = "notam:" + num.lower()
        if key in seen:
            continue
        seen.add(key)
        auth = (m.group(1) + " ") if m.group(1) else ""
        advisories.append({"code": (auth + "NOTAM " + num).strip(),
                           "valid_until": _find_valid_until(text, m.start(), m.end())})
        if len(advisories) >= 8:
            break
    return advisories[:8]


def _airspace_open_stated(low):
    """현재 '영공이 열림/정상' 진술 감지. 공항(Hamad)만 열려 있다는 서술이 영공 폐쇄를 덮지 않도록
    'open'은 영공(airspace/FIR/OTDF/overflight) 문맥으로 한정한다."""
    return bool(
        re.search(r"(?:airspace|fir|otdf|overflight)[a-z /()]{0,40}\b(?:remains?|is|are|currently|now|still)\s+open", low)
        or re.search(r"(?:airspace|fir|otdf|overflight)[a-z /()]{0,40}\boperating\s+(?:largely\s+|mostly\s+)?normally", low)
    )


def _airspace_closure_stated(low):
    """'현재형' 영공 폐쇄 진술 감지(다양한 실제 표현 포함). 과거형('FIR closed and reopened')·
    명사형('airspace closures')은 배제하되, 실제 폐쇄 문구는 폭넓게 잡는다. (열림 진술이 있으면 main에서 무효화)"""
    pats = [
        r"(?:airspace|fir|otdf)[a-z /()]{0,40}\b(?:is|are|remains?|currently|now|has\s+been|been)\b[a-z /]{0,15}clos",
        r"clos(?:ed|ure|es|ing)\s+(?:of\s+)?(?:its\s+|the\s+|all\s+)?(?:airspace|fir|otdf|overflight)",  # "closed its airspace"
        r"airspace\s+closure[a-z /]{0,20}(?:in\s+effect|until|effective|remains)",
        r"clos(?:ed|ure)[a-z /]{0,15}until\s+\d",                     # closed until <일자>
        r"(?:all\s+)?(?:flights?|operations?|traffic)\s+(?:are\s+)?(?:currently\s+|been\s+)?suspend",
        r"suspend\w*\s+(?:all\s+)?(?:flights?|operations?|overflight|traffic)",
        r"complete(?:ly)?\s+clos",
        r"closed\s+to\s+all\s+(?:traffic|flights?|operations?)",
        r"no[- ]fly\s+zone",
    ]
    return any(re.search(p, low) for p in pats)


def _airspace_warning_stated(low):
    """항공당국의 '현재 회피/위험' 강한 권고 문구. 권고 코드 파싱이 실패하더라도 최소 '주의(caution)'를
    유지해 '거짓 정상(green)'을 방지하는 안전망."""
    return bool(re.search(
        r"do not operate|not to operate|not operate (?:within|in|at|there)|"
        r"should not (?:enter|operate|fly|use)|advis\w* (?:operators?\s+)?(?:to\s+)?(?:not|against)|"
        r"avoid(?:ing)?\s+(?:the\s+|all\s+|overflying\s+)?(?:airspace|overflight|region|country|qatar)|"
        r"high[- ]risk|extreme(?:ly)?\s+(?:high\s+)?risk|unsafe|dangerous",
        low))


def _risk_elevated(risk_desc, risk_level):
    """SafeAirspace 위험등급이 '주의' 이상인지. (등급 줄 텍스트에만 적용 — 본문 서술 오탐 방지)"""
    txt = f"{risk_desc or ''} {risk_level or ''}".lower()
    if re.search(r"caution|danger|do not|high|avoid|warning|no\s*fly", txt):
        return True
    if re.search(r"\b(two|three|four|five|2|3|4|5)\b", txt):  # 등급 숫자 상승
        return True
    return False


def _airspace_unavailable():
    """영공 상태를 확인하지 못했을 때의 값. ok=False → main에서 'unknown'(회색)으로 처리.
    '정상(green)'으로 절대 떨어지지 않게 하고, 이전 값을 되살리지도 않는다(끈적임 방지)."""
    return {
        "risk_level": None, "risk_desc": None,
        "keyword_closed": False, "open_stated": False, "closure_stated": False,
        "warning_stated": False, "advisories": [],
        "parse_degraded": True,            # 아예 못 읽은 경우도 '판독 열화'로 명시(스키마 일관성)
        "source": "https://safeairspace.net/qatar/",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": False,
    }


def fetch_airspace(prev):
    """SafeAirspace 카타르 페이지에서 위험 등급·(현재형)폐쇄 진술·권고 유효기간 추출.

    폐쇄(red) 판정은 '결항 정황'이 아니라 공역 당국 집계(SafeAirspace)의 **현재형 폐쇄 진술**에만
    근거한다(자동 감지). 과거/재개 서술 오탐을 막기 위해 현재 '열림' 진술이 있으면 폐쇄로 보지 않는다.
    ★ 200이라도 실제 카타르 영공 페이지가 아니면(차단·JS쉘·오류 페이지) ok=False로 처리해
      '거짓 정상(green)'을 방지한다. 실패/미검증 시 이전 값을 되살리지 않고 unknown으로 둔다."""
    try:
        html = http_get("https://safeairspace.net/qatar/")
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        low = text.lower()
        # 콘텐츠 검증(sentinel): 실제 카타르 영공 페이지인지 확인. 아니면 신뢰 불가 → unknown.
        if not ("qatar" in low and ("airspace" in low or "otdf" in low or " fir" in low
                                    or "risk" in low or "notam" in low or "easa" in low)):
            print("[warn] airspace: page content unrecognized (sentinel missing)", file=sys.stderr)
            return _airspace_unavailable()
        m = re.search(r"(?:Risk\s*)?Level[:\s]*([A-Za-z]+)(?:\s*[-–—:]\s*([A-Za-z][A-Za-z ]{0,20}))?", text)
        risk_level = m.group(1).strip() if m else None
        risk_desc = (m.group(2).strip() if (m and m.group(2)) else None)
        open_stated = _airspace_open_stated(low)
        closure_stated = _airspace_closure_stated(low)
        warning_stated = _airspace_warning_stated(low)
        closed = closure_stated and not open_stated   # 현재 폐쇄 진술 + 열림 진술 없음일 때만
        advisories = parse_advisories(text)
        # ★ 판독 열화 감지(2027-01-02 추가). SafeAirspace 가 회원제(OPSGROUP)로 바뀐 뒤
        #   페이지에는 'qatar/airspace/risk' 같은 단어가 남아 sentinel 은 통과하지만, 정작
        #   위험등급 줄이 사라져 risk_level 이 None 으로 내려온다. 그 상태에서도 ok=True 라
        #   '영공을 확인했다'처럼 보이는 것이 오늘 드러난 문제였다(실제로는 판독이 멈춰 있었다).
        #   등급도 권고도 하나도 못 읽었으면 '판독 열화'로 표시하고, 아래 등급 산출에서
        #   절대 '정상(open/초록)'으로 떨어지지 않게 한다.
        parse_degraded = (risk_level is None and not advisories)
        if parse_degraded:
            print("[warn] airspace: risk level unreadable (page likely members-only) "
                  "→ parse_degraded, never green", file=sys.stderr)
        return {
            "risk_level": risk_level,
            "risk_desc": risk_desc,            # 등급 서술(예: "Caution")
            "keyword_closed": closed,          # 현재형 폐쇄 진술 확인(자동 감지)
            "open_stated": open_stated,        # 현재 '정상/열림' 명시 여부(투명성용)
            "closure_stated": closure_stated,  # 현재형 폐쇄 문구 매칭 여부(투명성용)
            "warning_stated": warning_stated,  # 회피/고위험 강한 권고 문구(거짓 정상 방지)
            "advisories": advisories,
            "parse_degraded": parse_degraded,  # 등급·권고를 하나도 못 읽음(= 자동추적 사실상 정지)
            "source": "https://safeairspace.net/qatar/",
            "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "ok": True,
        }
    except Exception as e:  # noqa: BLE001
        print(f"[warn] airspace fetch failed: {e}", file=sys.stderr)
        return _airspace_unavailable()


# 인천공항 공식 '여객편 운항 현황 상세 조회' API(공공데이터포털 B551177).
# 예전 실시간판(StatusOfPassengerFlightsOdp)은 '오늘(서울)'만 제공해, 이미 착륙해 전광판에서
# ── EASA 공역 권고(CZIB) — 영공 자동추적의 '공식' 소스 ────────────────────────────────────────
#   SafeAirspace 가 회원제(OPSGROUP)로 전환(2026-11-19)된 뒤 영공 자동판독이 사실상 멈췄다.
#   EASA(유럽항공안전청)는 같은 성격의 공역 위험 권고를 '기관 공식'으로, 기계판독 가능한 RSS 로
#   발행한다(항목: 제목·링크·발행일). 상세 페이지에 대상 FIR·상태·유효기간·권고문이 모두 들어 있어
#   '도하 FIR(OTDF) 이 대상에 포함되는가'를 근거를 갖고 판정할 수 있다.
#   ※ 주의(표기 원칙): EASA CZIB 은 'EU 항공사 대상 권고'이지 카타르 당국의 영공 폐쇄 고시가 아니다.
#     따라서 이 신호로 level 을 'closed'(빨강)로 올리지 않는다 — 카타르항공은 EASA 운항자가 아니며
#     실제로 운항 중인데 폐쇄로 표기하면 교민에게 과장된 신호가 간다. '정상(초록) 금지 + 권고 표기'까지만 한다.
EASA_CZIB_FEED = "https://www.easa.europa.eu/en/domains/air-operations/czibs/feed.xml"
# 상세 조회 대상을 고르는 제목 필터(호출량 관리). 도하 FIR 이 걸릴 수 있는 권역만 본다.
_EASA_TITLE_SCOPE = re.compile(
    r"middle\s+east|persian\s+gulf|gulf\s+of\s+oman|arabian|qatar|doha|"
    r"bahrain|kuwait|saudi|emirates|\buae\b|\boman\b|\biran\b|\biraq\b",
    re.IGNORECASE)


def _easa_parse_detail(text, url):
    """CZIB 상세 페이지(태그 제거된 본문)에서 판정에 필요한 항목만 뽑는다.
    반환: dict / 형식이 아니면 None. (파서는 본문 텍스트만 받으므로 단위 테스트가 가능하다.)"""
    flat = re.sub(r"\s+", " ", text or "")
    low = flat.lower()
    if "czib" not in low:
        return None
    m = re.search(r"CZIB[-\s]?(\d{4})[-\s]?(\d{1,3})\s*(-?\s*R\s*\d+)?", flat, re.IGNORECASE)
    czib = ("CZIB-{}-{}{}".format(m.group(1), m.group(2),
                                  ("-" + re.sub(r"\s+", "", m.group(3)).lstrip("-"))
                                  if m.group(3) else "")) if m else ""
    # 상태: 명시된 것만 신뢰한다. withdrawn/suspended 가 보이면 현행 아님, active 면 현행, 그 외는 모름(None).
    if re.search(r"status\s*:?\s*(withdrawn|suspended)", low):
        active = False
    elif re.search(r"status\s*:?\s*active", low):
        active = True
    else:
        active = None
    mv = re.search(r"valid\s*until\s*:?\s*(\d{1,2}/\d{1,2}/\d{4})", flat, re.IGNORECASE)
    valid_until = mv.group(1) if mv else ""
    # 도하 FIR 이 '대상 공역'에 들어 있는가. OTDF 는 도하 FIR 의 ICAO 코드라 가장 확실한 근거다.
    qatar_in_scope = bool(re.search(r"\botdf\b|doha\s*fir|qatar\s*\(", low)
                          or re.search(r"airspace\s+of:.{0,400}?\bqatar\b", low))
    no_fly = bool(re.search(r"not\s+operate\s+within\s+the\s+affected\s+airspace", low))
    return {"czib": czib, "title": "", "url": url, "active": active,
            "valid_until": valid_until, "qatar_in_scope": qatar_in_scope,
            "no_fly_recommended": no_fly}


def _easa_expired(valid_until, today):
    """'DD/MM/YYYY' 유효기간이 오늘(date)보다 과거면 True. 빈 값·형식 불명은 False(만료로 단정하지 않음)."""
    try:
        dd, mm, yy = [int(x) for x in str(valid_until).split("/")]
        return date(yy, mm, dd) < today
    except (ValueError, TypeError):
        return False


def fetch_easa_czib(now_utc, max_detail=3, timeout=20):
    """EASA 공역 권고(CZIB) 중 '도하 FIR 에 해당하는 현행 건'을 찾아 돌려준다.
    반환: {"ok":bool, "checked_at_utc":..., "items":[...], "qatar_no_fly":bool, "source":...}
      ok=False 면 '확인 못 함'이며 '권고 없음'이 아니다(공지 수집과 같은 원칙)."""
    out = {"ok": False, "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "items": [], "qatar_no_fly": False, "source": EASA_CZIB_FEED}
    try:
        xml = http_get(EASA_CZIB_FEED, timeout=timeout, retries=3)
    except FetchError as e:
        print(f"[warn] EASA CZIB feed failed: {e}", file=sys.stderr)
        return out
    if "<item" not in xml.lower():
        print("[warn] EASA CZIB feed: not an RSS feed (sentinel missing)", file=sys.stderr)
        return out
    out["ok"] = True
    today = now_utc.astimezone(TZ_DOHA).date()
    items = re.findall(r"<item>(.*?)</item>", xml, re.IGNORECASE | re.DOTALL)
    checked = 0
    for raw in items:
        if checked >= max_detail:
            break
        t = re.search(r"<title>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
        l = re.search(r"<link>(.*?)</link>", raw, re.IGNORECASE | re.DOTALL)
        title = re.sub(r"<[^>]+>", "", t.group(1)).strip() if t else ""
        link = (l.group(1) or "").strip() if l else ""
        if not link or not _EASA_TITLE_SCOPE.search(title):
            continue
        # 피드의 link 는 로캘 접두(/en)가 빠져 나오는 경우가 있다 — 보정해 리다이렉트 의존을 줄인다.
        if "/en/" not in link:
            link = link.replace("europa.eu/domains/", "europa.eu/en/domains/")
        checked += 1
        try:
            html = http_get(link, timeout=timeout, retries=2)
        except FetchError as e:
            print(f"[warn] EASA CZIB detail failed ({link}): {e}", file=sys.stderr)
            continue
        rec = _easa_parse_detail(re.sub(r"<[^>]+>", " ", html), link)
        if not rec:
            continue
        rec["title"] = title
        rec["expired"] = _easa_expired(rec.get("valid_until"), today)
        rec["current"] = (rec.get("active") is not False) and not rec["expired"]
        out["items"].append(rec)
        if rec["current"] and rec["qatar_in_scope"] and rec["no_fly_recommended"]:
            out["qatar_no_fly"] = True
    return out


# 빠진 편(어제 운항분)을 맞출 수 없었다. 상세판은 searchday(YYYYMMDD)로 과거·미래 날짜를 조회할 수
# 있어(D-3~D+6), 오늘+어제(서울) 2일을 조회해 '과거 운항 현황'까지 전광판 기준으로 일치시킨다.
ICN_BASE = "https://apis.data.go.kr/B551177/StatusOfPassengerFlightsDeOdp"


def _icn_hhmm(v):
    """상세판의 'YYYYMMDDHHMM'(12자리) → 'HHMM'. 이미 HHMM/HH:MM이면 그대로 정규화용으로 넘긴다."""
    s = re.sub(r"\D", "", str(v or ""))
    if len(s) >= 12:      # YYYYMMDDHHMM → 뒤 4자리(HHMM)
        return s[8:12]
    return s              # 이미 HHMM 형태면 그대로(_hhmm_norm이 최종 처리)


def _fetch_icn_day(key, op, searchday, timeout, keep):
    """상세판 한 날짜(searchday=YYYYMMDD)에서 keep(관심 편번호 집합) 편만 뽑아 '편명@서울날짜' 레코드로 반환.
    airline 필터가 무시돼 전 항공사(약 1100편)가 내려오므로, numOfRows를 크게 잡아 한 페이지로 받고
    편명으로 걸러낸다(과다 편수로 페이지가 넘칠 때만 경고—현재 편수로는 발생하지 않음)."""
    qs = urllib.parse.urlencode({
        "serviceKey": key, "type": "json", "searchday": searchday,
        "numOfRows": "5000", "pageNo": "1", "lang": "E",
    })
    url = f"{ICN_BASE}/{op}?{qs}"
    try:
        body = http_get(url, timeout=timeout, retries=1)   # 파이프라인 지연 방지: 짧게, 재시도 최소
    except FetchError as e:
        print(f"[warn] ICN board fetch ({op} {searchday}) failed: {e}", file=sys.stderr)
        return {}
    try:
        raw = json.loads(body)
    except ValueError as e:
        print(f"[warn] ICN board ({op} {searchday}) non-JSON: {e}", file=sys.stderr)
        return {}
    resp = raw.get("response") or {}
    hdr = resp.get("header") or {}
    if str(hdr.get("resultCode") or "").strip() not in ("", "00", "0"):
        print(f"[warn] ICN board ({op} {searchday}) resultCode={hdr.get('resultCode')} "
              f"msg={hdr.get('resultMsg')}", file=sys.stderr)
        return {}
    out = {}
    try:
        body_obj = resp.get("body") or {}
        items = body_obj.get("items") or []
        item = items.get("item") if isinstance(items, dict) else items   # 배열/단일 모두 대응
        if isinstance(item, dict):
            item = [item]
        total = body_obj.get("totalCount") or body_obj.get("total_count")
        try:
            if total is not None and int(total) > len(item or []):
                print(f"[warn] ICN board ({op} {searchday}) truncated: total={total} "
                      f"got={len(item or [])} (한 편이 누락될 수 있어 FlightStats로 대체됨)",
                      file=sys.stderr)
        except (TypeError, ValueError):
            pass
        for it in (item or []):
            if not isinstance(it, dict):
                continue
            fid = str(it.get("flightId") or "").replace(" ", "").upper()
            if fid not in keep:               # 관심 편(핵심 4편+임시편)만 기록(QR8370 등 타편 제외)
                continue
            sched = str(it.get("scheduleDateTime") or "").strip()
            dg = re.sub(r"\D", "", sched)
            # 서울 운항일 = scheduleDateTime 앞 8자리(YYYYMMDD). 없으면 searchday로 대체.
            op_date = (f"{dg[0:4]}-{dg[4:6]}-{dg[6:8]}" if len(dg) >= 8
                       else f"{searchday[0:4]}-{searchday[4:6]}-{searchday[6:8]}")
            out[f"{fid}@{op_date}"] = {
                "status": str(it.get("remark") or "").strip(),
                "sched": _icn_hhmm(sched),
                "est": _icn_hhmm(it.get("estimatedDateTime")),
                "airport": str(it.get("airportCode") or it.get("airport") or "").strip(),
            }
    except Exception as e:  # noqa: BLE001
        print(f"[warn] ICN board ({op} {searchday}) parse: {e}", file=sys.stderr)
    return out


def fetch_icn_board(key, now_utc, arrivals=True, timeout=12, keep=None):
    """인천공항 공식 '여객편 운항 현황 상세 조회' API에서 카타르항공(QR) 편 상태를 가져온다(한국 쪽 전광판).
    arrivals=True: 인천 '도착'(QR858·QR862 확인), False: 인천 '출발'(QR859·QR863 확인).
    오늘+어제(서울) 2일을 조회해, 비행 중인 편은 물론 이미 착륙해 실시간판에서 빠진 '과거 운항분'까지
    각 편에 서울 운항일 날짜를 키로 붙여 정확히 매칭한다.
    반환: {"편명@서울날짜(YYYY-MM-DD)": {status(remark), sched, est, airport}} / 실패·미검증 시 {}.
    ※ 키가 없거나 접속 실패/한도초과여도 조용히 빈 dict — 대시보드 표시는 절대 깨지지 않는다.
    ※ 호출량: 방향당 2일 = 2콜, (도착+출발) 총 4콜/실행 → 15분 주기 96실행 = 384콜/일(개발 한도 500/일 이내)."""
    if not key:
        return {}
    keep = keep or KOREA_FLIGHTS
    op = "getPassengerArrivalsDeOdp" if arrivals else "getPassengerDeparturesDeOdp"
    seoul_today = now_utc.astimezone(TZ_SEOUL).date()
    out = {}
    for off in (0, 1):    # 오늘 + 어제(서울) — 과거 운항분 포함
        searchday = (seoul_today - timedelta(days=off)).strftime("%Y%m%d")
        out.update(_fetch_icn_day(key, op, searchday, timeout, keep))
    return out


HIA_BASE = "https://dohahamadairport.com/webservices/fids"


def _hhmm_tz(ts, tz):
    """유닉스초 → 해당 tz의 'HH:MM'. 실패 시 빈 문자열."""
    try:
        return datetime.fromtimestamp(int(ts), tz).strftime("%H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def fetch_hamad_board(now_utc, arrivals=False, timeout=25, keep=None, retries=4):
    """하마드공항(도하) 공식 전광판 FIDS API에서 QR 편 상태를 가져온다(도하 쪽 전광판, 키 불필요).
    arrivals=False: 도하 '출발'(QR858·QR862), True: 도하 '도착'(QR859·QR863).
    조회창을 '어제~내일(도하)'로 넓혀, 비행 중이라 도착이 내일 새벽인 편·이미 지나 빠진 편도 포함한다.
    keep: 보관할 편번호 집합(핵심 4편+임시편). 기본은 핵심 4편.
    반환: {"편명@도하날짜(YYYY-MM-DD)": {status, statusCode, sched, est, other}} / 실패·미검증 시 {}.

    ★★ 편별 조회로 바꾼다(2027-01-02 수정 — 도하 전광판 장기 실명의 진짜 원인).
      종전에는 '-3일~+1일, 전 항공사'를 한 번에 받아 관심 4편만 걸러냈다. 그 응답이
      **약 10MB·7,200편**이다(2027-01-02 실측). 4편 쓰자고 10MB를 받아오던 셈이고,
      실패 로그의 'Connection reset by peer'·'SSL handshake timed out'은 이 거대 전송이
      중간에 끊긴 흔적이었다(엔드포인트 자체는 정상 — 같은 시각 브라우저 조회는 성공).
      FIDS 는 `flightNumber` 파라미터를 지원하며, **같은 4일 창으로 편당 약 6KB**로 줄어든다
      (QR858 4행 5,959B / QR859 5행 6,284B 실측 = 약 1/1,700). 편별로 나눠 호출한다.
      실패한 편이 있어도 받은 편은 그대로 쓴다(전부 아니면 전무를 피한다)."""
    keep = keep or KOREA_FLIGHTS
    dnow = now_utc.astimezone(TZ_DOHA)
    # 조회창을 과거로 더 넓힌다(-3일). 주간편(QR862 목요일 출발)의 '직전 도착편' 출발시각을
    # 며칠 지나서도 전광판 기준으로 잡기 위함. 미래는 +1일(내일 새벽 도착편 포함).
    start = (dnow - timedelta(days=3)).strftime("%d-%m-%Y")
    end = (dnow + timedelta(days=1)).strftime("%d-%m-%Y")
    typ = "arrivals" if arrivals else "departures"
    flights = []
    ok_any = False
    for fno in sorted(keep):
        qs = urllib.parse.urlencode({"type": typ, "flightNumber": fno,
                                     "startTime": f"{start} 00:00:00",
                                     "endTime": f"{end} 23:59:59"})
        try:
            part = json.loads(http_get(f"{HIA_BASE}?{qs}", timeout=timeout, retries=retries))
        except (FetchError, ValueError) as e:
            print(f"[warn] HIA board ({typ} {fno}) failed: {e}", file=sys.stderr)
            continue
        ok_any = True
        got = part.get("flights")
        if isinstance(got, list):
            flights.extend(got)
    if not ok_any:
        print(f"[warn] HIA board ({typ}): all per-flight queries failed", file=sys.stderr)
        return {}
    raw = {"flights": flights}
    out = {}
    try:
        for it in (raw.get("flights") or []):
            if not isinstance(it, dict):
                continue
            fid = str(it.get("flightNumber") or "").replace(" ", "").upper()
            if fid not in keep:               # 관심 편(핵심 4편+임시편)만 기록(데이터 경량화)
                continue
            sched_ts = it.get("scheduledTime")
            try:                                   # 예정 시각(유닉스초)으로 도하 현지 운항 날짜를 키에 붙임
                op_date = datetime.fromtimestamp(int(sched_ts), TZ_DOHA).date().isoformat()
            except (TypeError, ValueError, OSError, OverflowError):
                continue
            en = (it.get("lang") or {}).get("en") or {}
            out[f"{fid}@{op_date}"] = {
                "status": str(en.get("flightStatus") or "").strip(),
                "statusCode": str(it.get("statusCode") or "").strip(),
                "sched": _hhmm_tz(sched_ts, TZ_DOHA),
                "est": _hhmm_tz(it.get("estimateTime") or it.get("actualTimeOfDep")
                                or it.get("latestTime"), TZ_DOHA),
                "other": str((it.get("originCode") if arrivals else it.get("destinationCode")) or "").strip(),
            }
    except Exception as e:  # noqa: BLE001
        print(f"[warn] HIA board ({typ}) parse: {e}", file=sys.stderr)
    return out


_TOPIC_STOP = {"qatar", "airways", "passenger", "passengers", "flight", "flights", "service",
               "services", "temporary", "temporarily", "suspended", "suspension", "update",
               "updates", "travel", "alert", "alerts", "until", "from", "with", "this", "that",
               "have", "between", "operations", "operation", "route", "routes", "notice"}


def _topic_words(s):
    """제목에서 '주제어'(지명 등 4자+ 단어, 흔한 운항 용어 제외) 집합을 뽑는다. 공지 중복 판정용."""
    return {w for w in re.findall(r"[a-z]{4,}", (s or "").lower()) if w not in _TOPIC_STOP}


QR_ALERT_PAGES = [
    "https://www.qatarairways.com/en/travel-alerts.html",              # 공식 영문 Travel Updates(글로벌)
    "https://www.qatarairways.com/en-sa/travel-alerts.html",           # 지역(걸프) 마켓 — 걸프 운항중단 등 지역공지 게재
    "https://www.qatarairways.com/tradeportal/ko-kr/airline_news.html",  # 공식 한국어 트레이드포털 뉴스
    # ↓ 2027-01-02 추가. 로캘마다 캐시 시점이 달라 한 로캘이 옛 저장본을 주는 동안 다른 로캘엔
    #   최신 공지가 떠 있는 경우가 잦다(1/2 중동 정세 operational update 가 그랬다).
    #   도하 현지·한국 마켓을 함께 본다.
    "https://www.qatarairways.com/en-qa/travel-alerts.html",           # 카타르 현지 마켓
    "https://www.qatarairways.com/en-kr/travel-alerts.html",            # 한국 마켓(한국 노선 공지 1순위)
]


def _scan_qr_official_page(url):
    """카타르항공 공식 페이지(영문 Travel Updates / 한국어 트레이드포털)의 헤드라인에서 '운항 관련' 공지만 감지.
    일반 안내(마일리지·수하물·라운지·요금·비자 등)는 제외.

    반환: (공지목록, 상태) — 상태는 "ok"(페이지를 정상 판독) / "unreadable"(접속 실패·차단·페이지 아님).
    ★ 종전에는 '공지 없음'과 '페이지를 못 읽음'을 둘 다 빈 목록으로 돌려줘 구분이 불가능했다.
      그 탓에 2027-01-02 중동 정세 공지가 공식 사이트에 떠 있는데도 수집 0건이 되었고,
      '공지 0건 = 공식과 정합'이라는 판정이 그대로 오판으로 이어졌다. 그래서 상태를 함께 돌려준다."""
    OP = re.compile(
        r"suspen|cancel|resum|disrupt|diver(?:t|sion)|\bhalt|ground|not\s+operat|will\s+not\s+fly|"
        r"temporar\w{0,3}\s+(?:stop|hold|suspen)|airspace|no[- ]fly|"
        r"delay|delayed|delays|"        # ← 2027-01-02 추가. 한국어 '지연'만 있고 영어 delay 가 빠져 있어
                                        #    "delays across its flights from Doha" 공지가 안 걸렸다.
        r"중단|중지|재개|결항|회항|지연|운항.{0,6}(?:변경|중단|재개|정상)|감편|증편|정상화|비정상|영공",
        re.IGNORECASE)
    GEN = re.compile(
        r"power\s*bank|visa|baggage|check[- ]?in|network|expansion|expand|loyalty|privilege|"
        r"wi-?fi|lounge|meal|menu|entertainment|fare|installment|card|pricing|stopover|"
        r"마일리지|수하물|라운지|프로모션|카드|할부|비자|기내식|와이파이|요금|운임|좌석|스톱오버|명의|판매",
        re.IGNORECASE)
    OP_STRONG = re.compile(                          # 명백한 '운항' 신호 — 일반단어가 섞여 있어도 이건 버리지 않는다
        r"suspen|cancel|resum|diver(?:t|sion)|\bhalt|ground|not\s+operat|will\s+not\s+fly|"
        r"airspace|no[- ]fly|중단|중지|결항|회항|영공|감편|정상화",
        re.IGNORECASE)
    try:
        html = http_get(url)
    except FetchError as e:
        print(f"[warn] qr page unreachable ({url}): {e}", file=sys.stderr)
        return [], "unreadable"
    low = html.lower()
    # 콘텐츠 검증(sentinel) 강화(2027-01-02). 종전엔 'qatar' 한 단어만 있으면 통과해, 차단/오류 페이지도
    # '정상 판독·공지 0건'으로 처리됐다. ① 차단·봇검사 페이지 ② 본문이 거의 없는 껍데기(JS 셸)
    # ③ 공지 페이지 같지 않은 문서 는 모두 '판독 실패'로 돌려 '공지 없음'과 구분한다.
    if re.search(r"access\s+denied|request\s+blocked|forbidden|are\s+you\s+a\s+human|"
                 r"captcha|unusual\s+traffic|rate\s*limit|temporarily\s+unavailable", low):
        print(f"[warn] qr page blocked ({url})", file=sys.stderr)
        return [], "unreadable"
    if "qatar" not in low or len(re.sub(r"<[^>]+>", " ", html).strip()) < 800:
        print(f"[warn] qr page content unrecognized ({url})", file=sys.stderr)
        return [], "unreadable"
    if not re.search(r"travel\s*(?:alert|update)|news|공지|안내|update", low):
        print(f"[warn] qr page not a notice page ({url})", file=sys.stderr)
        return [], "unreadable"
    out, seen = [], set()

    def _add(txt):
        txt = re.sub(r"\s+", " ", txt).strip(" -–—·|:")
        if not txt or len(txt) > 150 or not OP.search(txt):
            return
        if GEN.search(txt) and not OP_STRONG.search(txt):   # 일반 안내만 제외; 강한 운항신호가 있으면 유지
            return
        key = re.sub(r"\W+", "", txt.lower())[:80]
        if not key or key in seen:
            return
        seen.add(key)
        out.append({"title": txt, "title_en": txt, "title_ar": txt,
                    "date": "", "until": "", "url": url, "source": "auto"})

    # (1) heading 태그(<h1>~<h4>)
    for m in re.finditer(r"<h[1-4][^>]*>(.*?)</h[1-4]>", html, re.IGNORECASE | re.DOTALL):
        _add(re.sub(r"<[^>]+>", " ", m.group(1)))
        if len(out) >= 6:
            return out, "ok"
    # (2) 아코디언/버튼 등 heading 외 마크업 대비 — 카타르항공 공지 제목은 'DD Month YYYY: 제목' 형식이 많다.
    #     본문 텍스트를 날짜-접두 마커로 쪼개 각 조각의 앞부분(제목)을 검사한다(마켓 페이지의 걸프 운항중단 등 포착).
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    parts = re.split(r"(\d{1,2}\s+[A-Za-z]{3,9}\s+20\d\d\s*:)", text)
    for i in range(1, len(parts) - 1, 2):
        body = parts[i + 1]
        seg = re.split(r"(?<=[)\w])\.\s|\s{2,}|·|\|", body)[0][:130]  # 제목만(첫 문장/구분자까지)
        _add(seg)
        if len(out) >= 8:
            break
    return out, "ok"


def fetch_qr_alerts():
    """카타르항공 공식 페이지들(영문 Travel Updates + 지역 마켓 + 한국어 트레이드포털)에서
    '운항 관련' 공지 자동 감지(보조).
    반환: (공지목록, 수집상태) — 수집상태 = {"pages_total":n, "pages_ok":m, "unreadable":[url...]}.
    ※ 신뢰 채널은 운영자 지정(manual_notice.json 의 qr_notices)이며, 이 자동 감지는 보조 수단이다.
    ★ pages_ok 를 함께 돌려주는 이유(2027-01-02): 공지 0건이 '정말 공지가 없음'인지
      '한 페이지도 못 읽음'인지 구분할 수 있어야, 공지 0건을 근거로 '공식과 정합'이라고
      단정하는 오판을 막을 수 있다. pages_ok==0 이면 공지 0건은 '모름'이지 '없음'이 아니다."""
    out, seen = [], set()
    health = {"pages_total": len(QR_ALERT_PAGES), "pages_ok": 0, "unreadable": []}
    for url in QR_ALERT_PAGES:
        try:
            items, status = _scan_qr_official_page(url)
            if status == "ok":
                health["pages_ok"] += 1
            else:
                health["unreadable"].append(url)
            for a in items:
                k = re.sub(r"\W+", "", (a.get("title") or "").lower())
                if not k or k in seen:
                    continue
                seen.add(k)
                out.append(a)
        except Exception as e:  # noqa: BLE001
            health["unreadable"].append(url)
            print(f"[warn] qr official scan ({url}): {e}", file=sys.stderr)
    return out, health


# 제3자 뉴스에서 제외할 상시성(가이드·정보성)·동호인·홍보 콘텐츠 패턴(잡음). 이월분 재검증에도 공유한다.
#   ★ 오탐 제외: 실제 운항 중단 주체가 카타르항공이 아니라 타 항공사(에미레이트·에티하드 등)이고,
#     'Qatar Airways'는 '운항 재개(resume)' 맥락으로만 등장하는 경쟁사 비교 기사
#     (예: "Emirates flights ... remain suspended as ... Qatar Airways resume operations")는 노선과 무관하므로 제외.
_NEWS_EXCL = re.compile(r"what\s+to\s+do|how\s+to|\bguide\b|explained|everything\s+you|\btips\b|\breview\b|"
                        r"ranked|\bbest\b|\bworst\b|rare\s+appearance|spotting|makes\s+\w+\s+appearance|"
                        r"\bphotos?\b|compensation|\brefund\b|\bclaim\b|\bdeal\b|\bsale\b|promo|"
                        r"everything\s+to\s+know|need\s+to\s+know|\bhack\b|\btricks?\b|"
                        r"\bC[EOF]O\b|chief\s+(?:executive|operating|financial|commercial)\s+officer|\binterview\b|"
                        r"crisis\s+planning|\bsafeguard|\bresilience\b|\bindexbox\b|news\s+and\s+statistics|"
                        r"market\s+(?:report|size|analysis|share)|\bappointed?\b|\bawards?\b|"
                        r"(?=.*\b(?:emirates|etihad|flydubai|saudia)\b)(?=.*qatar\s+airways?\s+resum)", re.IGNORECASE)

# 한국 노선과 무관한 목적지·지역 한정 뉴스(예: 자카르타 화산, 영국 관제)를 제외하기 위한 '관련성' 필터.
#   채택하려면 아래 중 하나라도 걸려야 한다: (a) 한국 노선 직접 언급, 또는 (b) 도하 허브 전체에
#   영향을 주는 '영공/중동 정세' 사건(카타르 영공 폐쇄·이란/이스라엘 등) — 이는 도하 경유 한국편에
#   직접 영향을 주므로 유지한다. 특정 타 목적지(자카르타·영국 등) 한정 차질은 여기에 걸리지 않아 제외된다.
#   ※ 'doha'·'gulf' 단독은 넣지 않는다("Doha–UK 편 차질" 같은 타 목적지 기사가 허브사건으로 오인되지 않도록).
_NEWS_KOREA_REL = re.compile(
    r"korea|korean|seoul|incheon|\bICN\b|gimpo|qr\s?8(?:5[89]|6[23])|"          # 한국 노선
    r"airspace|no[- ]fly|closed?\s+airspace|"                                    # 영공(허브 전체 영향)
    r"missile|airstrike|air\s+strike|\bwar\b|warfare|sanction|evacuat|"          # 무력·정세
    r"\biran\b|israel|hormuz|strait\s+of\s+hormuz|regional\s+conflict",          # 중동 정세 주체
    re.IGNORECASE)


def fetch_thirdparty_news(now_utc, news_since, max_items=3, days=10):
    """공신력 뉴스 집계(구글 뉴스 RSS)에서 카타르항공 '운항 결항·중단·영공/정세' 관련 고신호 항목만 감지.
    RSS(구조화 XML)라 파싱이 안정적이며, 각 항목에 발행처(출처)와 원문 링크가 붙는다.
    보수적 필터: 제목에 (결항/중단/영공/공습 등 고신호) + 'qatar' + (운항/노선/도하/서울 등 맥락) + 운항 직접표현이
    모두 있어야 채택하고, 상시성·동호인·홍보 콘텐츠는 제외한다.
    ★ news_since(활성화 시점) '이후 발행'된 기사만 채택한다(옛 기사 백필 방지). pubDate 없으면 제외.
    실패/미검증 시 빈 목록. 오탐 방지를 위해 '자동감지·미확인' 성격으로 취급하고 출처를 반드시 함께 표기한다."""
    q = ('"Qatar Airways" (cancelled OR canceled OR suspended OR suspends OR grounded OR '
         '"not operating" OR disruption OR airspace OR Doha)')
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    try:
        xml = http_get(url, timeout=15, retries=2)
    except FetchError:
        return []
    if "<rss" not in xml.lower() and "<item" not in xml.lower():
        return []
    HI = re.compile(r"cancel|suspen|ground|\bhalt|not\s+operat|disrupt|diver(?:t|sion)|airspace|no[- ]fly|"
                    r"closed?\s+(?:its\s+)?airspace|strike|missile|attack|airstrike|war\b|sanction|evacuat",
                    re.IGNORECASE)
    # 고신호가 '항공편/노선/운항'에 실제로 걸릴 때만(예: suspends flights, cancel ... service). 단발 단어 오탐 억제.
    #  동사형(suspends)뿐 아니라 명사형(suspension of/to flights)·전치형(flight suspension)도 잡는다.
    OPS = re.compile(r"(?:cancel|suspen|ground|halt|resum|diver(?:t|sion)|disrupt|axe|drop|cut|reduc)\w*\s+"
                     r"(?:\w+\s+){0,3}(?:flight|service|route|operation|destination|frequenc)|"
                     r"(?:flight|service|route|operation)s?\s+(?:\w+\s+){0,2}(?:cancel|suspen|ground|halt|disrupt)|"
                     r"airspace|no[- ]fly|missile|airstrike|air\s+strike|evacuat|war\b|sanction", re.IGNORECASE)
    CTX = re.compile(r"flight|operat|route|service|schedul|airspace|passenger|"
                     r"doha|hamad|seoul|incheon|korea|gulf", re.IGNORECASE)
    EXCL = _NEWS_EXCL                               # 상시성·동호인·홍보 콘텐츠 제외(모듈 레벨, 이월분 재검증과 공유)
    def _clean(s):
        s = re.sub(r"<[^>]+>", "", s)
        for a, b in (("&amp;", "&"), ("&#39;", "'"), ("&quot;", '"'), ("&apos;", "'"), ("&lt;", "<"), ("&gt;", ">")):
            s = s.replace(a, b)
        return re.sub(r"\s+", " ", s).strip()
    out, seen = [], set()
    for m in re.finditer(r"<item>(.*?)</item>", xml, re.IGNORECASE | re.DOTALL):
        block = m.group(1)
        tm = re.search(r"<title>(.*?)</title>", block, re.IGNORECASE | re.DOTALL)
        if not tm:
            continue
        title = _clean(tm.group(1))
        if not title or len(title) > 180:
            continue
        # 채택 조건: 'qatar' + 고신호 + 운항맥락 + (운항에 직접 걸린 표현 OR 정세) + 잡음 제외 + 한국노선 관련성
        if not (re.search(r"qatar", title, re.IGNORECASE) and HI.search(title)
                and CTX.search(title) and OPS.search(title) and _NEWS_KOREA_REL.search(title)) \
                or EXCL.search(title):
            continue
        pm = re.search(r"<pubDate>(.*?)</pubDate>", block, re.IGNORECASE | re.DOTALL)
        pub = None
        if pm:
            try:
                pub = parsedate_to_datetime(_clean(pm.group(1)))
            except (TypeError, ValueError, OverflowError):
                pub = None
        if pub is not None and pub.tzinfo is None:      # naive → UTC 로 간주(비교 안전)
            pub = pub.replace(tzinfo=timezone.utc)
        # 활성화 시점(news_since) '이후 발행'된 최근(days일 이내) 항목만. pubDate 없으면 제외(옛 기사 백필 방지).
        if pub is None or pub < news_since or (now_utc - pub).days > days:
            continue
        lm = re.search(r"<link>(.*?)</link>", block, re.IGNORECASE | re.DOTALL)
        sm = re.search(r"<source[^>]*>(.*?)</source>", block, re.IGNORECASE | re.DOTALL)
        link = _clean(lm.group(1)) if lm else url
        src = _clean(sm.group(1)) if sm else ""
        key = re.sub(r"\W+", "", title.lower())[:70]
        if not key or key in seen:
            continue
        seen.add(key)
        disp = title if not src else f"{title} ({src})"
        out.append({
            "title": disp, "title_en": disp, "title_ar": disp,
            "date": now_utc.astimezone(TZ_DOHA).date().isoformat(),
            "until": (now_utc.astimezone(TZ_DOHA).date() + timedelta(days=7)).isoformat(),
            "pub": pub.isoformat(), "url": link, "source": "auto-news",
        })
        if len(out) >= max_items:
            break
    return out


KOREA_FLIGHTS = ("QR858", "QR859", "QR862", "QR863")


def compute_integrity(out, prev, today_iso, tom_iso):
    """빅시그널(영공 폐쇄·한국 노선 결항) 표시의 신뢰도 자가감사.
    기존 판정 로직·값은 전혀 바꾸지 않고, '조치 필요(material)' 여부와 근거만 별도 기록한다.
    시간 몇 분 어긋남 같은 사소한 건 다루지 않는다 — 크게 잘못 표시될 수 있는 신호만 잡는다.
    스케줄 모니터(시간별)가 이 값을 힌트로 읽어 즉시 알림 여부를 판단한다. 실패해도 파이프라인 무영향."""
    flags = []
    try:
        air = out.get("airspace") or {}
        level = air.get("level")
        flights = out.get("flights") or {}

        def cancels(d):
            s = set()
            fl = (d or {}).get("flights") or {}
            for fno in KOREA_FLIGHTS:
                for day in (fl.get(fno) or {}).get("days", []):
                    if day.get("confirmed") and day.get("kind") in ("cancelled", "diverted") \
                            and day.get("date") in (today_iso, tom_iso):
                        s.add(fno + "@" + str(day.get("date")))
            return s

        # 1) 영공 레벨 변화(이전 대비): closed 진입/이탈은 high, 그 외 전이는 info
        prev_level = ((prev or {}).get("airspace") or {}).get("level")
        if prev_level and prev_level != level:
            sev = "high" if (level == "closed" or prev_level == "closed") else "info"
            flags.append({"code": "airspace_level_change", "severity": sev,
                          "detail": f"{prev_level} → {level}"})

        # 2) 한국 노선 신규 결항/회항(오늘·내일) — 이전 대비 새로 생긴 것만
        new_c = cancels(out) - cancels(prev)
        if new_c:
            flags.append({"code": "new_cancellation", "severity": "high",
                          "detail": ", ".join(sorted(new_c))})

        # 3) 거짓 정상(false green) 위험: 영공이 open인데 회피/폐쇄 경보 신호가 잡힘
        if level == "open" and (air.get("warning_stated") or air.get("keyword_closed")):
            flags.append({"code": "false_green_risk", "severity": "high",
                          "detail": "영공 open 표시 중 회피/폐쇄 경보 신호 감지 — 확인 필요"})

        # 4) 빅시그널 신뢰 저하(열화): 실시간 확인된 편이 하나도 없음
        if out.get("degraded"):
            flags.append({"code": "degraded", "severity": "warn",
                          "detail": "실시간 확인된 편이 없어 표시가 스케줄 기준일 수 있음"})

        # 5) 표시 시각 타당성: 도착이 출발보다 빠르거나 소요시간이 비정상(FlightStats 이상치 가능)
        for fno in KOREA_FLIGHTS:
            for day in (flights.get(fno) or {}).get("days", []):
                if not day.get("confirmed"):
                    continue
                dep, arr = str(day.get("dep") or ""), str(day.get("arr") or "")
                mdep, marr = re.search(r"(\d{1,2}):(\d{2})", dep), re.search(r"(\d{1,2}):(\d{2})", arr)
                if not (mdep and marr):
                    continue
                dmin = int(mdep.group(1)) * 60 + int(mdep.group(2))
                amin = int(marr.group(1)) * 60 + int(marr.group(2))
                if "익일" in arr or "+" in arr:
                    amin += 24 * 60
                dur = amin - dmin
                # 도하-서울 편도는 대략 8~11시간(입국 방향 시차 포함). 크게 벗어나면 이상치.
                if dur <= 0 or dur > 20 * 60:
                    flags.append({"code": "time_sanity", "severity": "warn",
                                  "detail": f"{fno} {day.get('date')} 출/도착 시각 비정상({dep}→{arr})"})
                    break

        material = any(f["severity"] == "high" for f in flags)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:160], "flags": [], "material": False}
    return {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "flags": flags,
        "material": material,
    }


def _map_board_status(status):
    """전광판 상태 문구(영어·한국어) → 내부 kind. 알 수 없으면 None(덮어쓰지 않음).
    인천 API가 현재는 영어 remark를 주지만, 한국어('결항'·'지연' 등)가 와도 놓치지 않도록 함께 매칭한다."""
    s = (status or "").strip().lower()
    if not s:
        return "sched"                       # 빈칸 = 아직 예정(운항 예정)
    if "cancel" in s or "결항" in s or "취소" in s:
        return "cancelled"
    if "divert" in s or "return to" in s or "회항" in s:
        return "diverted"
    if any(w in s for w in ("arriv", "landed", "bag", "delivered")) or "도착" in s or "수취" in s:
        return "landed"
    if any(w in s for w in ("depart", "airborne", "en route", "en-route", "take off", "takeoff")) \
            or "출발" in s or "이륙" in s:
        return "inflight"
    if "delay" in s or "지연" in s:          # 지연은 별도 상태(주의색)로 — 초록으로 묻히지 않게
        return "delayed"
    if any(w in s for w in ("board", "gate", "on time", "schedul", "estimat",
                            "final", "check", "open", "close", "confirm", "wait")) \
            or any(k in s for k in ("예정", "탑승", "수속")):
        return "sched"
    return None


def _hhmm_norm(t):
    """'HH:MM' 또는 'HHMM' → 'HH:MM'. 형식이 아니면 ''."""
    m = re.match(r"^(\d{1,2}):?(\d{2})$", str(t or "").strip())
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""


def _hhmm_to_min(t):
    """'HH:MM'/'HHMM' → 자정 이후 분(0~1439). 형식이 아니면 None."""
    s = _hhmm_norm(t)
    if not s:
        return None
    h, m = map(int, s.split(":"))
    return h * 60 + m


def _delay_min(sched, est):
    """전광판 sched·est(HHMM)로 지연(분)을 계산. 늦으면 양수, 정시·이르면 0.
    자정을 넘겨 est가 더 작아지는 경우(예: 23:50→00:15)는 +1일로 보정한다.
    한쪽이라도 형식이 아니면 None(→ 기존 값 유지)."""
    s = _hhmm_norm(sched)
    e = _hhmm_norm(est)
    if not s or not e:
        return None
    sh, sm = map(int, s.split(":"))
    eh, em = map(int, e.split(":"))
    diff = (eh * 60 + em) - (sh * 60 + sm)
    if diff < -720:      # 자정 넘김 보정(정시 근처에서만; 큰 음수는 익일 도착)
        diff += 1440
    return diff if diff > 0 else 0


def _op_dates(d, cfg):
    """day 엔트리(출발일 d) 기준으로 출발공항·도착공항 현지 운항 날짜를 계산.
    반환: (dep_date_iso, arr_date_iso). dep는 출발공항 현지(=출발일 d), arr는 도착공항 현지 날짜.
    전광판 레코드를 '편명@날짜'로 정확히 매칭하기 위한 것. 계산 실패 시 arr는 None."""
    origin_tz = tz_of(cfg["origin_tz"])
    arr_tz = tz_of(cfg["arr_tz"])
    try:
        dh, dm = map(int, str(cfg["sched_dep"]).split(":"))
        sa = str(cfg["sched_arr"]).replace("익일", "").strip()
        ah, am = map(int, sa.split(":"))
    except (ValueError, KeyError):
        return d.isoformat(), None
    dep_dt = datetime(d.year, d.month, d.day, dh, dm, tzinfo=origin_tz)
    base = dep_dt.astimezone(arr_tz).date()
    arr_iso = None
    for off in (0, 1):
        cd = base + timedelta(days=off)
        cand = datetime(cd.year, cd.month, cd.day, ah, am, tzinfo=arr_tz)
        if timedelta(hours=1) <= (cand - dep_dt) <= timedelta(hours=15):
            arr_iso = cand.date().isoformat()
            break
    return d.isoformat(), arr_iso


def _board_delay(b, eff_sched):
    """전광판(b)의 예정(sched)·실제(est)로 지연(분)을 계산한다.
    단, 전광판의 '예정' 시각이 그 편의 현재 발행 스케줄(eff_sched, HHMM)과 20분 이상 벌어져 있으면 —
    항공사가 시간표를 바꿨는데 한쪽 공항 전광판이 아직 옛 예정시각을 물고 있는 경우 — 발행 스케줄을
    기준으로 실제(est)의 지연을 재계산해 '유령 지연'을 막는다. 발행 스케줄 대비 진짜 늦음은 그대로 잡힌다.
    eff_sched가 없거나 형식이 아니면 전광판 예정 기준을 그대로 사용한다(기존 동작)."""
    b = b or {}
    base = _delay_min(b.get("sched"), b.get("est"))
    e = _hhmm_to_min(eff_sched)
    s = _hhmm_to_min(b.get("sched"))
    if e is not None and s is not None:
        gap = abs(e - s)
        gap = min(gap, 1440 - gap)          # 자정 넘김을 고려한 최소 시차
        if gap >= 20:                        # 전광판 예정값과 발행 스케줄이 크게 다름(스케줄 변경 국면 — 어느 쪽이 낡았는지 불확실)
            alt = _delay_min(eff_sched, b.get("est"))
            # 실제(est)가 두 후보 스케줄 중 하나에라도 근접하면 정시로 본다 → 전광판이든 발행값이든 낡은 쪽에 의한 유령지연 차단
            if base is not None and alt is not None:
                return min(base, alt)
            return alt if alt is not None else base
    return base


def apply_board_display(flights_out):
    """전광판 우선 표시: 각 편의 각 날짜 행에 '날짜별로 정확히 매칭돼 붙은' 전광판(day['board'])이 있으면
    상태·시각을 그 값으로 표시한다. 전광판 레코드가 없으면(연결 실패 또는 조회창 밖) FlightStats 기본값을 그대로 둔다.
    안전장치: 임시 미운영 편 제외, 상태 다운그레이드 방지, 결항·회항은 전광판 확정, 알 수 없는 문구 무시."""
    RANK = {"plan": -1, "checking": -1, "sched": 0, "delayed": 1, "inflight": 1,
            "landed": 2, "diverted": 3, "cancelled": 3}
    CLS = {"sched": "good", "inflight": "good", "landed": "good", "delayed": "warn",
           "cancelled": "crit", "diverted": "crit"}

    def _bt(b):
        return _hhmm_norm((b or {}).get("est") or (b or {}).get("sched"))

    for fno in KOREA_FLIGHTS:
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        cfg = FLIGHTS.get(fno) or {}
        origin = cfg.get("origin_tz")
        overnight = 1 if str(cfg.get("sched_arr", "")).strip().startswith("익일") else 0
        for day in f.get("days", []):
            if day.get("kind") == "suspended":
                continue
            board = day.get("board") or {}
            doha_b, korea_b = board.get("doha"), board.get("korea")
            # 도하 출발편은 도하=출발·인천=도착, 인천 출발편은 그 반대
            dep_b, arr_b = (doha_b, korea_b) if origin == "doha" else (korea_b, doha_b)
            if not (dep_b or arr_b):
                continue
            touched = False
            if dep_b and _bt(dep_b):
                day["dep"] = _bt(dep_b); touched = True
                dm = _board_delay(dep_b, day.get("sched_dep_eff"))   # 낡은 예정시각에 의한 유령 지연 방지
                if dm is not None:                      # 지연 배지도 전광판 시각과 일치시킴
                    day["delay_dep"] = dm
            if arr_b and _bt(arr_b):
                v = _bt(arr_b); day["arr"] = ("익일 " + v) if overnight else v; touched = True
                am = _board_delay(arr_b, day.get("sched_arr_eff"))   # 낡은 예정시각에 의한 유령 지연 방지
                if am is not None:
                    day["delay_arr"] = am
            bkinds = []
            if dep_b:
                k = _map_board_status(dep_b.get("status"))
                if k:
                    bkinds.append(k)
            if arr_b:
                k = _map_board_status(arr_b.get("status"))
                if k:
                    bkinds.append(k)
            final = None
            if "cancelled" in bkinds:
                final = "cancelled"
            elif "diverted" in bkinds:
                final = "diverted"
            elif bkinds:
                cur = day.get("kind")
                final = max(bkinds + ([cur] if cur in RANK else []), key=lambda k: RANK.get(k, 0))
            if final:
                day["kind"] = final
                day["cls"] = CLS.get(final, "good")
                day["confirmed"] = True
                touched = True
            if touched:
                day["board_ok"] = True
                day["delay"] = max(int(day.get("delay_dep") or 0), int(day.get("delay_arr") or 0))


def apply_board_to_extra(flights_out, extra_keys, ham_dep, ham_arr, icn_arr, icn_dep):
    """임시·추가편(QR8xxx)에도 공항 전광판 값을 반영한다(핵심 4편과 동일 취지).
    임시편은 고정 스케줄이 없어 편명·감지된 출발일로 전광판을 직접 매칭한다.
    도착 board 날짜는 당일·익일 둘 다 시도(야간편 대비). 전광판이 없으면 FlightStats 값을 그대로 둔다.
    실패해도 화면이 깨지지 않도록 예외는 상위 try에서 흡수한다."""
    RANK = {"plan": -1, "checking": -1, "sched": 0, "delayed": 1, "inflight": 1,
            "landed": 2, "diverted": 3, "cancelled": 3}
    CLS = {"sched": "good", "inflight": "good", "landed": "good", "delayed": "warn",
           "cancelled": "crit", "diverted": "crit"}

    def _bt(b):
        return _hhmm_norm((b or {}).get("est") or (b or {}).get("sched"))

    def _next(iso):
        try:
            return (date.fromisoformat(iso) + timedelta(days=1)).isoformat()
        except (ValueError, TypeError):
            return iso

    for fno in extra_keys:
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        route = f.get("route", "")
        origin_doha = route.startswith("도하") or "(DOH) →" in route
        for day in f.get("days", []):
            d = day.get("date")
            if not d or day.get("kind") == "suspended":
                continue
            dep_b = (ham_dep if origin_doha else icn_dep).get(f"{fno}@{d}")
            arr_src = icn_arr if origin_doha else ham_arr
            arr_b, arr_next = None, False
            for ad in (d, _next(d)):
                arr_b = arr_src.get(f"{fno}@{ad}")
                if arr_b:
                    arr_next = (ad != d)
                    break
            if not (dep_b or arr_b):
                continue
            touched = False
            if dep_b and _bt(dep_b):
                day["dep"] = _bt(dep_b); touched = True
                dm = _delay_min(dep_b.get("sched"), dep_b.get("est"))
                if dm is not None:
                    day["delay_dep"] = dm
            if arr_b and _bt(arr_b):
                v = _bt(arr_b)
                day["arr"] = ("익일 " + v) if arr_next else v
                touched = True
                am = _delay_min(arr_b.get("sched"), arr_b.get("est"))
                if am is not None:
                    day["delay_arr"] = am
            bkinds = []
            for bb in (dep_b, arr_b):
                if bb:
                    k = _map_board_status(bb.get("status"))
                    if k:
                        bkinds.append(k)
            final = None
            if "cancelled" in bkinds:
                final = "cancelled"
            elif "diverted" in bkinds:
                final = "diverted"
            elif bkinds:
                cur = day.get("kind")
                final = max(bkinds + ([cur] if cur in RANK else []), key=lambda k: RANK.get(k, 0))
            if final:
                day["kind"] = final
                day["cls"] = CLS.get(final, "good")
                day["confirmed"] = True
                touched = True
            if touched:
                day["board_ok"] = True
                day["delay"] = max(int(day.get("delay_dep") or 0), int(day.get("delay_arr") or 0))


_LAST_DONE_KEYS = ("date", "label", "label_en", "dep", "arr", "kind", "cls",
                   "delay", "delay_dep", "delay_arr", "confirmed")


def _slim_done(entry):
    """표시/이월용으로 도착 완료 편의 필요한 필드만 추린 사본."""
    return {k: entry.get(k) for k in _LAST_DONE_KEYS if entry.get(k) is not None}


def _recent_landed_from_boards(fno, cfg, now_utc, ham_dep, ham_arr, icn_arr, icn_dep, sched_ovs=None):
    """이미 받아 둔 공항 전광판(어제까지 포함)에서 '가장 최근 과거 도착 완료' 편 1개를 복원한다.
    도착 쪽 전광판이 '도착(landed)'으로 확인된 편만 인정하고, 없으면 None.
    (라이브 조회창 밖의 더 오래된 편은 직전 data.json의 last_done 이월로 처리한다.)"""
    origin = cfg.get("origin_tz")
    tz = tz_of(origin)
    today_o = now_utc.astimezone(tz).date()
    overnight = 1 if str(cfg.get("sched_arr", "")).strip().startswith("익일") else 0
    for back in range(1, 9):                     # 어제(1)부터 최대 8일 전까지, 최신순
        dd = today_o - timedelta(days=back)
        if not cfg["daily"] and dd.weekday() != cfg.get("dow", 3):
            continue                             # 비정기편은 지정 운항 요일만
        dep_iso, arr_iso = _op_dates(dd, cfg)
        if origin == "doha":
            dep_b = ham_dep.get(f"{fno}@{dep_iso}")
            arr_b = icn_arr.get(f"{fno}@{arr_iso}") if arr_iso else None
        else:
            dep_b = icn_dep.get(f"{fno}@{dep_iso}")
            arr_b = ham_arr.get(f"{fno}@{arr_iso}") if arr_iso else None
        if not arr_b or _map_board_status(arr_b.get("status")) != "landed":
            continue                             # 도착 확인된 편만
        dep_bv = _hhmm_norm((dep_b or {}).get("est") or (dep_b or {}).get("sched"))
        dep_t = dep_bv or cfg["sched_dep"]       # 전광판 출발값 없으면 스케줄(추정)
        arr_v = _hhmm_norm(arr_b.get("est") or arr_b.get("sched"))
        arr_t = (("익일 " + arr_v) if overnight else arr_v) if arr_v else cfg["sched_arr"]
        # 지연은 전광판의 '예정' 값이 아니라 그 날짜의 현재 발행 스케줄(운영자 override 반영) 기준으로 계산 —
        #   인천/FlightStats가 낡은 예정시각을 줘도 유령지연이 생기지 않게(apply_board_display와 동일 원리).
        _eff_dep, _eff_arr = _eff_sched(cfg, dd, (sched_ovs or {}).get(fno))
        dm = _board_delay(dep_b, _hhmm_norm(_eff_dep))
        am = _board_delay(arr_b, _hhmm_norm(str(_eff_arr or "").replace("익일", "").strip()))
        entry = {
            "date": dd.isoformat(),
            "label": f"{dd.month}/{dd.day} ({DOW_KR[dd.weekday()]})",
            "label_en": f"{DOW_EN[dd.weekday()]} {dd.month}/{dd.day}",
            "dep": dep_t, "arr": arr_t,
            "kind": "landed", "cls": "good", "confirmed": True,
            "delay_dep": dm or 0, "delay_arr": am or 0,
            "delay": max(dm or 0, am or 0),
            # 출발/도착 시각이 실제 전광판에서 왔는지(이월 병합 시 스케줄 추정값이 전광판값을 덮어쓰지 않게)
            "_dep_board": bool(dep_b and dep_bv),
            "_arr_board": bool(arr_v),
        }
        return entry
    return None


def _merge_done(rec, prev_done):
    """직전 도착편 후보(rec: 이번 전광판 복원, prev_done: 이전 저장값)를 합쳐 '가장 정확한' 한 편을 만든다.
    - 날짜가 다르면 더 최신 날짜를 그대로 채택(새 운항편 등장).
    - 같은 날짜면 병합하되, 출발/도착 시각은 '전광판에서 온 값'만 덮어쓴다.
      → 조회창을 벗어나 스케줄값으로 재구성된 rec가, 신선할 때 잡아둔 prev_done의 전광판값을 덮어쓰는 저하를 방지."""
    cands = [c for c in (rec, prev_done) if c and c.get("date")]
    if not cands:
        return None
    newest = max(c["date"] for c in cands)
    r = rec if (rec and rec.get("date") == newest) else None
    p = prev_done if (prev_done and prev_done.get("date") == newest) else None
    if not (r and p):                             # 같은 날짜 후보가 하나뿐 → 그것 사용
        return r or p
    base = dict(p)                                # 이전 저장값을 바탕으로(과거 전광판값 보존)
    if r.get("_dep_board"):                       # rec의 '전광판' 출발만 반영
        base["dep"] = r.get("dep"); base["delay_dep"] = r.get("delay_dep", 0)
    if r.get("_arr_board"):
        base["arr"] = r.get("arr"); base["delay_arr"] = r.get("delay_arr", 0)
    for k in ("label", "label_en", "kind", "cls", "confirmed"):
        if r.get(k) is not None:
            base[k] = r[k]
    base["delay"] = max(int(base.get("delay_dep") or 0), int(base.get("delay_arr") or 0))
    return base


def ensure_recent_landed(flights_out, prev, now_utc, ham_dep, ham_arr, icn_arr, icn_dep, sched_ovs=None):
    """각 편이 '가장 최신 도착 완료(landed)' 편을 최소 1개는 계속 보이도록 유지한다.
    - 표에 이미 도착 완료 편이 있으면 그 최신값을 last_done으로 저장하고 끝.
    - 없으면(오늘 편이 아직 예정·비행 중이거나 주간편 비운항일 등) 공항 전광판으로 직전 도착편을
      복원해 붙이고, 라이브 창을 벗어난 경우엔 직전 data.json의 last_done을 이월한다.
    - 다음 도착 완료 편이 생기면 자연히 그 값으로 교체된다(그 전까지 직전 편 유지).
    - 너무 오래된(8일 초과) 편은 붙이지 않는다(장기 운휴 오인 방지)."""
    WINDOW = 8
    prev_fl = (prev or {}).get("flights") or {}
    for fno in KOREA_FLIGHTS:
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        cfg = FLIGHTS.get(fno) or {}
        days = f.get("days") or []
        vis_landed = [d for d in days if d.get("kind") == "landed" and d.get("date")]
        if vis_landed:                            # 이미 도착 완료 편 표시 중 → 최신값만 저장
            f["last_done"] = _slim_done(max(vis_landed, key=lambda d: d["date"]))
            continue
        rec = _recent_landed_from_boards(fno, cfg, now_utc, ham_dep, ham_arr, icn_arr, icn_dep, sched_ovs)
        prev_done = (prev_fl.get(fno) or {}).get("last_done")
        # 같은 날짜면 전광판값을 우선 보존해 병합(스케줄 추정값의 덮어쓰기 방지), 다른 날짜면 최신 채택
        best = _merge_done(rec, prev_done)
        if not best:
            continue
        f["last_done"] = _slim_done(best)
        present = {d.get("date") for d in days}
        if best["date"] in present:               # 이미 표에 있음
            continue
        try:
            dd = date.fromisoformat(best["date"])
        except (ValueError, TypeError):
            continue
        arr_tz = tz_of(cfg["arr_tz"])
        if (now_utc.astimezone(arr_tz).date() - dd).days > WINDOW:
            continue                              # 너무 오래됨 → 붙이지 않음
        f["days"] = sorted([_slim_done(best)] + days, key=lambda d: d.get("date") or "")


def apply_time_overrides(flights_out, overrides):
    """운영자 수동 시각 보정(manual_notice.json 의 time_overrides).
    공항 전광판 API 조회범위(예: 인천 상세 API는 D-3까지)를 벗어나 자동 복구가 불가능한
    '과거 완료편'의 출발/도착 시각을 '편명@날짜(YYYY-MM-DD)' 기준으로 강제 지정한다.
    형식: {"QR863@2026-07-24": {"dep":"18:25","arr":"22:02"}}. 값이 있으면 표시 행과 last_done 모두에 반영.
    평상시에는 {} 로 비워 둔다(자동 로직에 맡김)."""
    if not isinstance(overrides, dict) or not overrides:
        return
    for fno in KOREA_FLIGHTS:
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        cfg = FLIGHTS.get(fno) or {}
        overnight = 1 if str(cfg.get("sched_arr", "")).strip().startswith("익일") else 0
        sched_arr = str(cfg.get("sched_arr", "")).replace("익일", "").strip()

        def _apply(row):
            ov = overrides.get(f"{fno}@{row.get('date')}")
            if not isinstance(ov, dict):
                return
            dv = _hhmm_norm(ov.get("dep"))
            av = _hhmm_norm(ov.get("arr"))
            if dv:
                row["dep"] = dv
                row["delay_dep"] = _delay_min(cfg.get("sched_dep"), dv) or 0
            if av:
                row["arr"] = ("익일 " + av) if overnight else av
                row["delay_arr"] = _delay_min(sched_arr, av) or 0
            if dv or av:
                row["delay"] = max(int(row.get("delay_dep") or 0), int(row.get("delay_arr") or 0))

        for day in f.get("days", []):
            if day.get("date"):
                _apply(day)
        ld = f.get("last_done")
        if isinstance(ld, dict) and ld.get("date"):
            _apply(ld)


def fetch_icn_future(key, now_utc, days=6, timeout=12):
    """인천 상세 API로 향후 D+1~D+days(서울)의 '발행 스케줄'(인천쪽 시각)을 조회한다.
    QR858·QR862는 인천 '도착' 시각, QR859·QR863은 인천 '출발' 시각(각 편의 인천쪽 다리).
    반환: {편명: {'YYYY-MM-DD': 'HH:MM'}} / 실패·키없음 시 {}.
    ※ 호출량이 크므로(방향×일수=최대 12콜) main에서 하루 몇 번만 호출하고 결과를 이월한다(개발 한도 500/일 관리)."""
    if not key:
        return {}
    seoul_today = now_utc.astimezone(TZ_SEOUL).date()
    out = {}
    plans = (("getPassengerArrivalsDeOdp", ("QR858", "QR862")),
             ("getPassengerDeparturesDeOdp", ("QR859", "QR863")))
    for op, fns in plans:
        keep = frozenset(fns)
        for off in range(1, days + 1):
            sd = (seoul_today + timedelta(days=off)).strftime("%Y%m%d")
            try:
                recs = _fetch_icn_day(key, op, sd, timeout, keep)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] icn_future ({op} {sd}): {e}", file=sys.stderr)
                continue
            for k, v in recs.items():
                fno, _, date_iso = k.partition("@")
                hh = _hhmm_norm(v.get("sched"))
                if fno in fns and date_iso and hh:
                    out.setdefault(fno, {})[date_iso] = hh
    return out


def apply_force_operating(flights_out, force_map, alerts):
    """공항 전광판/데이터가 '결항(cancelled)'·'회항(diverted)'으로 잘못 표기한 특정 편@날짜를
    '정상 운항'으로 되돌린다 — 카타르항공 예매가 정상 확인된 '가짜 결항' 정정용(스케줄 변경 잔재 등).
    형식: {"QR858": ["2026-08-31", ...]} 또는 {"QR858": "2026-08-31"}.
    해당 결항/회항 alert 도 함께 제거하고, 그 사유로 걸린 배지도 정상으로 되돌린다.
    ★ 반드시 예매 사이트에서 실제 운항이 확인된 편에만 사용한다(진짜 결항을 숨기지 않도록)."""
    if not force_map:
        return
    for fno, dates in force_map.items():
        ds = dates if isinstance(dates, list) else [dates]
        want = {str(x)[:10] for x in ds if x}
        f = flights_out.get(fno)
        if not want or not isinstance(f, dict):
            continue
        cleared = set()
        for day in f.get("days", []):
            if day.get("date") in want and day.get("kind") in ("cancelled", "diverted"):
                # 시각은 이미 발행 스케줄(dep/arr)로 채워져 있으므로 상태만 '운항 예정'으로.
                day["kind"], day["cls"] = "sched", "good"
                day["delay"] = 0
                day.pop("delay_dep", None)
                day.pop("delay_arr", None)
                b = day.get("board") or {}
                for leg in ("doha", "korea"):
                    if isinstance(b.get(leg), dict) and str(b[leg].get("status", "")).lower().startswith("cancel"):
                        b[leg]["status"] = "Scheduled"
                        b[leg].pop("statusCode", None)
                cleared.add(day.get("date"))
        if not cleared:
            continue
        alerts[:] = [a for a in alerts
                     if not (a.get("flight") == fno and a.get("date") in cleared
                             and a.get("type") in ("cancelled", "diverted"))]
        bad = f.get("badge") or {}
        if bad.get("kind") in ("cancelled", "diverted") and \
                not any(d.get("kind") in ("cancelled", "diverted") for d in f.get("days", [])):
            f["badge"] = {"state": "good", "kind": "normal"}


def normalize_stale_delays(flights_out, alerts):
    """'지연(0분)' 같은 모순 정정: 전광판이 정시로 재확인해 유효 지연이 경보 임계(DELAY_ALERT_MIN) 미만이
    됐는데도 kind가 'delayed'로 남은 행을, 출발·도착 최댓값 기준으로 다시 판정한다.
    (FlightStats가 예측한 지연으로 'delayed'가 붙은 뒤, 더 최신 공항 전광판이 정시를 확인해 지연이 0으로
     재계산됐지만 '상태 강등 금지' 규칙 때문에 'delayed' 라벨만 남는 경우.)
    임계 미만이면 '운항 예정'으로 되돌리고, 남아 있던 지연 alert 도 제거한다. 임계 이상 실지연은 그대로 둔다."""
    for fno, f in flights_out.items():
        if not isinstance(f, dict):
            continue
        fixed = set()
        for day in f.get("days", []):
            if day.get("kind") != "delayed":
                continue
            worst = max(int(day.get("delay_dep") or 0), int(day.get("delay_arr") or 0), int(day.get("delay") or 0))
            if worst < DELAY_ALERT_MIN:
                confirmed = bool(day.get("confirmed"))
                day["kind"] = "sched" if confirmed else "plan"
                day["cls"] = "good" if confirmed else "plan"
                day["delay"] = 0
                fixed.add(day.get("date"))
        if not fixed:
            continue
        alerts[:] = [a for a in alerts
                     if not (a.get("flight") == fno and a.get("date") in fixed and a.get("type") == "delay")]
        bad = f.get("badge") or {}
        if bad.get("kind") == "delayed" and not any(d.get("kind") == "delayed" for d in f.get("days", [])):
            f["badge"] = {"state": "good", "kind": "normal"}


def sync_display_to_board(flights_out):
    """[0순위] 표시 시각을 '공항 게시판에 떠서 사람들에게 보이는 숫자'와 무조건 일치시킨다
    (출발·도착 모두, 인천·도하 모두). 각 다리(출발=출발공항 전광판, 도착=도착공항 전광판)에 대해:
      - 아직 일어나지 않은 다리(출발 전 출발, 도착 전 도착): 전광판의 '예정(sched)' 시각을 표시한다.
        공항 게시판은 정시·조기·지연 예정편을 '예정시각 + 상태'로 보여주므로, 조기/지연 '추정치'가 아니라
        게시판에 뜬 예정시각을 보여준다. 지연 여부는 지연 배지로 별도 표기되어 숨겨지지 않는다.
      - 이미 일어난 다리(출발 완료/도착 완료): 실제시각(est)을 표시한다(게시판도 실제시각을 보여줌).
    전광판 데이터가 없는 행(먼 향후편 등)은 건드리지 않는다(이미 발행 스케줄로 채워져 있음).
    결항·회항·임시미운영 행은 손대지 않는다."""
    for fno in KOREA_FLIGHTS:
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        cfg = FLIGHTS.get(fno) or {}
        origin_doha = cfg.get("origin_tz") == "doha"
        overnight = str(cfg.get("sched_arr", "")).strip().startswith("익일")
        for day in f.get("days", []):
            if day.get("kind") in ("suspended", "cancelled", "diverted"):
                continue
            board = day.get("board") or {}
            doha_b, korea_b = board.get("doha"), board.get("korea")
            dep_b, arr_b = (doha_b, korea_b) if origin_doha else (korea_b, doha_b)
            # 출발 다리: 전광판 있고 아직 출발 안 했으면(출발완료/비행중 아님) 게시판 예정시각으로.
            if isinstance(dep_b, dict) and _map_board_status(dep_b.get("status")) not in ("inflight", "landed"):
                sd = _hhmm_norm(dep_b.get("sched"))
                if sd:
                    day["dep"] = sd
            # 도착 다리: 전광판 있고 아직 도착 안 했으면(도착완료 아님) 게시판 예정시각으로(야간편은 '익일' 유지).
            if isinstance(arr_b, dict) and _map_board_status(arr_b.get("status")) != "landed":
                sa = _hhmm_norm(arr_b.get("sched"))
                if sa:
                    day["arr"] = ("익일 " + sa) if overnight else sa


def apply_icn_future(flights_out, icn_future, sched_ovs):
    """향후 예정편(아직 근접 실측/전광판이 없는 plan/sched)의 '인천쪽 시각'을 인천 발행 스케줄로 설정한다.
    QR858·QR862 → 도착(인천), QR859·QR863 → 출발(인천). 운영자 override가 그 다리를 지정했으면 그게 최우선.
    confirmed(근접 실측·전광판)편은 그쪽이 더 정확하므로 건드리지 않는다."""
    if not icn_future:
        return
    for fno in KOREA_FLIGHTS:
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        cfg = FLIGHTS.get(fno) or {}
        origin_doha = cfg.get("origin_tz") == "doha"
        overnight = str(cfg.get("sched_arr", "")).strip().startswith("익일")
        side = "arr" if origin_doha else "dep"     # 인천쪽 다리
        ov_list = (sched_ovs or {}).get(fno)
        ov_items = ov_list if isinstance(ov_list, list) else ([ov_list] if isinstance(ov_list, dict) else [])
        fut = icn_future.get(fno) or {}
        for day in f.get("days", []):
            if day.get("confirmed") or day.get("kind") == "suspended":
                continue                            # 실측/전광판 확정편·미운영편은 유지
            d = day.get("date")
            try:
                dd = date.fromisoformat(d)
            except (ValueError, TypeError):
                continue
            # icn_future 키는 '인천쪽 다리'의 서울 현지 날짜다. 출발편(QR859·863)은 서울 출발일(=행 날짜),
            # 도하발 도착편(QR858·862)은 서울 도착일 — 야간편(QR862)은 출발일 다음 날이므로 +1일로 조회한다.
            #   (행 날짜 d 는 출발지=도하 기준이라, 그대로 조회하면 야간편이 하루 어긋나 미반영된다.)
            icn_date = (dd + timedelta(days=1)).isoformat() if (side == "arr" and overnight) else d
            hh = _hhmm_norm(fut.get(icn_date))
            if not hh:
                continue
            # 이 날짜에 운영자 override가 '인천쪽 다리'를 지정했으면 override 우선(덮지 않음)
            manual_side = False
            for ov in ov_items:
                if not isinstance(ov, dict):
                    continue
                frm = str(ov.get("from") or "").strip()[:10]
                try:
                    if frm and date.fromisoformat(frm) <= dd and ov.get(side):
                        manual_side = True
                        break
                except ValueError:
                    pass
            if manual_side:
                continue
            if side == "arr":
                day["arr"] = ("익일 " + hh) if overnight else hh
            else:
                day["dep"] = hh


def detect_icn_schedule_changes(icn_future, sched_ovs):
    """인천 발행 스케줄(향후 6일)의 '인천쪽 다리' 시각을 하드코딩 기준과 비교해, 일관되게 다른 값을
    '정기 스케줄 변경 의심'으로 감지한다(운영자 안내용). 화면엔 이미 apply_icn_future가 반영하지만,
    '기준과 달라졌다'는 신호를 maintenance.schedule_review에 남겨 매일 점검·알림에 쓰이도록 한다.
      - 오탐 방지: 같은 관측 시각이 2일 이상 일관될 때만 신호(단발 제외).
      - 운영자 override가 그 다리를 이미 지정한 날짜는 제외(확정된 값이므로).
    반환: [{flight, field('dep'|'arr'), expected, observed, from, source:'ICN'}]."""
    out = []
    for fno in KOREA_FLIGHTS:
        cfg = FLIGHTS.get(fno) or {}
        origin_doha = cfg.get("origin_tz") == "doha"
        field = "arr" if origin_doha else "dep"                      # 인천쪽 다리
        base_raw = cfg.get("sched_arr") if origin_doha else cfg.get("sched_dep")
        base = _hhmm_norm(str(base_raw or "").replace("익일", "").strip())
        if not base:
            continue
        fut = (icn_future or {}).get(fno) or {}
        ov_list = (sched_ovs or {}).get(fno)
        ov_items = ov_list if isinstance(ov_list, list) else ([ov_list] if isinstance(ov_list, dict) else [])
        obs = {}
        for date_iso, hh in fut.items():
            hhn = _hhmm_norm(hh)
            if not hhn or hhn == base:
                continue
            try:
                dd = date.fromisoformat(date_iso)
            except (ValueError, TypeError):
                continue
            skip = False                                            # 운영자 override가 그 다리를 지정했으면 제외
            for ov in ov_items:
                if not isinstance(ov, dict):
                    continue
                frm = str(ov.get("from") or "").strip()[:10]
                try:
                    if frm and date.fromisoformat(frm) <= dd and ov.get(field):
                        skip = True
                        break
                except ValueError:
                    pass
            if skip:
                continue
            rec = obs.setdefault(hhn, {"count": 0, "from": date_iso})
            rec["count"] += 1
            if date_iso < rec["from"]:
                rec["from"] = date_iso
        for val, rec in obs.items():
            if rec["count"] >= 2:                                   # 2일 이상 일관 관측만 신호
                out.append({"flight": fno, "field": field, "expected": base_raw,
                            "observed": val, "from": rec["from"], "source": "ICN"})
    return out


def _alert_arr_dt(day, arr_tz):
    """day 엔트리의 표시 도착시각(arr 문자열)+운항일(date)로 도착 aware datetime을 추정한다.
    '익일'/'+N일' 접두를 반영해 야간편 날짜 넘김을 잃지 않는다. 파싱 실패 시 None(만료 판정은 보류)."""
    arr = str(day.get("arr") or "")
    m = re.search(r"(\d{1,2}):(\d{2})", arr)
    if not m:
        return None
    shift = 1 if "익일" in arr else 0
    mm = re.search(r"\+\s*(\d+)\s*일", arr)
    if mm:
        try:
            shift = int(mm.group(1))
        except ValueError:
            pass
    try:
        d0 = date.fromisoformat(str(day.get("date")))
    except (ValueError, TypeError):
        return None
    ad = d0 + timedelta(days=shift)
    try:
        return datetime(ad.year, ad.month, ad.day, int(m.group(1)), int(m.group(2)), tzinfo=arr_tz)
    except ValueError:
        return None


def _alert_arr_tz(fno, flight):
    """편의 '도착 시간대'를 반환. 핵심편은 설정값, 임시편은 노선 문자열(도하 출발이면 도착=서울)로 판정."""
    cfg = FLIGHTS.get(fno)
    if cfg:
        return tz_of(cfg["arr_tz"])
    return TZ_SEOUL if str(flight.get("route") or "").startswith("도하") else TZ_DOHA


def rebuild_alerts(flights_out, order, now_utc):
    """사이드바 '항공 운항 특기사항'을 최종 표시 상태에서 다시 만든다(전광판·보정 반영 후).
    설계 이유:
      - 표와 동일한 지연 분(day의 delay_dep/delay_arr)을 그대로 써서 '사이드바 숫자 ≠ 표 숫자' 불일치를 없앤다.
        (기존엔 파이프라인 도중 FlightStats 값으로 알림을 만들어, 이후 전광판으로 표가 바뀌면 서로 달라졌다.)
      - 비행 중/출발 전 지연은 state='expected'(도착 '지연 예상'), 도착 완료는 state='actual'(확정)로 구분.
      - 단발 지연은 도착 2시간 뒤 자동으로 사라지고, 결항·회항이나 '다수 편 동시 지연'은 더 오래 유지한다."""
    raw = []
    for fno in (order or list(flights_out.keys())):
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        arr_tz = _alert_arr_tz(fno, f)
        for day in f.get("days", []):
            if not day.get("confirmed") or not day.get("date"):
                continue
            kind = day.get("kind")
            arr_dt = _alert_arr_dt(day, arr_tz)
            if kind in ("cancelled", "diverted"):
                raw.append({"flight": fno, "date": day["date"], "type": kind, "_arr": arr_dt})
            elif kind in ("inflight", "landed", "delayed"):
                dd = int(day.get("delay_dep") or 0)
                ad = int(day.get("delay_arr") or 0)
                if dd >= DELAY_ALERT_MIN or ad >= DELAY_ALERT_MIN:
                    raw.append({"flight": fno, "date": day["date"], "type": "delay",
                                "dep": dd, "arr": ad, "minutes": max(dd, ad),
                                "state": ("actual" if kind == "landed" else "expected"),
                                "_arr": arr_dt, "_landed": (kind == "landed")})
    # 비정상 상황(결항·회항 존재 또는 '최근 6h 내' 지연이 2개 편 이상)이면 지연 알림을 더 오래 유지한다.
    #   단발은 도착 2h 뒤 사라지되, 여러 편이 몰려 지연되는 '특이 상황'은 착륙 후에도 함께 유지한다.
    def _recent(a):
        if a["type"] != "delay":
            return True
        if not a.get("_landed"):
            return True                       # 비행 중/출발 전 → 최근
        return a.get("_arr") is None or (now_utc - a["_arr"]) <= timedelta(hours=6)

    has_crit = any(a["type"] in ("cancelled", "diverted") for a in raw)
    recent_delayed = {a["flight"] for a in raw if a["type"] == "delay" and _recent(a)}
    abnormal = has_crit or len(recent_delayed) >= 2
    keep_landed = timedelta(hours=12) if abnormal else timedelta(hours=2)

    out = []
    for a in raw:
        arr = a.get("_arr")
        if a["type"] in ("cancelled", "diverted"):
            if arr is None or (now_utc - arr) <= timedelta(hours=24):   # 결항·회항: 예정 도착 후 24h까지 유지
                out.append(a)
        elif not a.get("_landed"):
            out.append(a)                     # 비행 중/출발 전 지연은 항상 유지(예상)
        elif arr is None or (now_utc - arr) <= keep_landed:            # 도착 완료 지연: 단발 2h·비정상 12h
            out.append(a)
    for a in out:
        a.pop("_arr", None)
        a.pop("_landed", None)
    return out


def main():
    prev = None
    if DATA_PATH.exists():
        try:
            prev = json.loads(DATA_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            prev = None

    now_utc = datetime.now(timezone.utc)
    _FS_BREAKER["fails"] = 0                      # 실행마다 회로차단기 초기화
    _FS_BREAKER["off"] = False
    alerts = []
    health = {"ok": 0, "err": 0}
    flights_out = {}
    confirmed_total = 0

    # 정기 스케줄 변경(효력일 기준) 운영자 보정: 향후편(±3일 밖)이 옛 시각으로 뜨는 것을 방지.
    sched_ovs = {}
    _mn0 = ROOT / "docs" / "manual_notice.json"
    if _mn0.exists():
        try:
            sched_ovs = (json.loads(_mn0.read_text(encoding="utf-8")).get("schedule_overrides")) or {}
        except Exception as e:  # noqa: BLE001
            print(f"[warn] schedule_overrides parse: {e}", file=sys.stderr)

    for fno, cfg in FLIGHTS.items():
        try:
            entry, confirmed_any = build_core_flight(fno, cfg, now_utc, alerts, health, sched_ovs)
            flights_out[fno] = entry
            confirmed_total += 1 if confirmed_any else 0
        except Exception as e:  # noqa: BLE001
            print(f"[warn] build {fno} failed: {e}", file=sys.stderr)
            # 개별 편 실패 시 이전 데이터 유지(있으면)
            if prev and (prev.get("flights") or {}).get(fno):
                flights_out[fno] = prev["flights"][fno]

    core_order = list(FLIGHTS.keys())
    try:
        extra = discover_extra_flights(now_utc, alerts, health)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] discover_extra_flights failed: {e}", file=sys.stderr)
        extra = {}
    flights_out.update(extra)
    order = core_order + sorted(extra.keys())

    # ── 임시 운휴(미운영) 반영 ─────────────────────────────────────────────
    # 정기편이 한동안 사라져도 표(카드)를 지우지 않고 '임시 미운영'으로 보여준다.
    #   (1) 운영자 지정: manual_notice.json 의 suspended_flights (주간편·원거리 등 확실할 때).
    #   (2) 자동 감지: 근접 예정일이 모두 '편 없음'(_susp_auto) 이고 파이프라인이 정상일 때만.
    #       (전체 조회 실패로 인한 착시를 막기 위해 degraded 상태에서는 자동 반영하지 않는다.)
    susp_manual = {}
    _mn_path = ROOT / "docs" / "manual_notice.json"
    if _mn_path.exists():
        try:
            _sf = (json.loads(_mn_path.read_text(encoding="utf-8")).get("suspended_flights")) or {}
            if isinstance(_sf, list):
                _sf = {k: True for k in _sf}
            if isinstance(_sf, dict):
                for k, v in _sf.items():
                    susp_manual[str(k).upper()] = v
        except Exception as e:  # noqa: BLE001
            print(f"[warn] suspended_flights parse: {e}", file=sys.stderr)

    pipeline_ok = (confirmed_total > 0)
    for fno in core_order:
        fdict = flights_out.get(fno)
        if not fdict:
            continue
        auto = bool(fdict.pop("_susp_auto", False))
        mv = susp_manual.get(fno)
        if isinstance(mv, dict) and mv.get("until"):    # 만료된 임시 운휴 지정은 무시 — 재개된 편을 '미운영'으로 오표시 방지
            try:
                if date.fromisoformat(str(mv["until"])[:10]) < now_utc.astimezone(TZ_DOHA).date():
                    mv = None
            except ValueError:
                pass
        if mv not in (None, False):
            note = note_en = until = url = None
            if isinstance(mv, dict):
                note = mv.get("note") or None
                note_en = mv.get("note_en") or note
                until = mv.get("until") or None
                url = mv.get("url") or None
            _mark_suspended(fdict, note, note_en, until, "operator", url)
        elif auto and pipeline_ok:
            _mark_suspended(fdict, None, None, None, "auto")
    # 유지보수 신호 수집: 정기 스케줄 변경 의심 + 임시·추가편 감지(운영자 안내용).
    maintenance = {"extra_flights": sorted(extra.keys()), "schedule_review": []}
    for fno in core_order:
        fdict = flights_out.get(fno)
        ch = fdict.pop("_sched_change", None) if isinstance(fdict, dict) else None
        if isinstance(ch, dict) and ch.get("dep"):
            maintenance["schedule_review"].append(
                {"flight": fno, "field": "dep",
                 "expected": FLIGHTS[fno]["sched_dep"], "observed": ch["dep"],
                 "from": ch.get("from")})
    for fdict in flights_out.values():   # 예외 경로 대비 임시키 정리
        if isinstance(fdict, dict):
            fdict.pop("_susp_auto", None)
            fdict.pop("_sched_change", None)

    airspace = fetch_airspace(prev)

    # ── EASA 공역 권고(CZIB) 병합 — SafeAirspace 판독 정지의 공식 대체 근거(2027-01-02 추가) ──────
    #   도하 FIR(OTDF)이 현행 CZIB 의 대상 공역에 포함되면 권고 코드를 advisories 에 넣는다.
    #   advisories 가 차면 아래 concern 이 참이 되어 '정상(초록)'으로는 내려가지 않는다.
    #   단 level 을 'closed'(빨강)로 올리지는 않는다 — EU 항공사 대상 권고이지 카타르의 폐쇄 고시가 아니며,
    #   실제 운항(카타르항공·하마드)은 계속되기 때문이다. 과장 표기를 막는 것이 이 루틴의 원칙이다.
    try:
        easa = fetch_easa_czib(now_utc)
        airspace["easa"] = easa
        if easa.get("ok"):
            _adv = list(airspace.get("advisories") or [])
            _seen_adv = {str(a.get("code", "")).lower() for a in _adv if isinstance(a, dict)}
            for _it in easa.get("items", []):
                if not (_it.get("current") and _it.get("qatar_in_scope")):
                    continue
                _code = f"EASA {_it.get('czib') or 'CZIB'}"
                if _code.lower() in _seen_adv:
                    continue
                _seen_adv.add(_code.lower())
                _adv.append({"code": _code, "valid_until": _it.get("valid_until") or "",
                             "url": _it.get("url") or "",
                             "no_fly": bool(_it.get("no_fly_recommended"))})
            airspace["advisories"] = _adv[:8]
            # 도하 FIR 에 '전 고도 운항 금지' 권고가 현행이면 별도 플래그로 드러낸다(화면·알림 판정용).
            airspace["easa_qatar_no_fly"] = bool(easa.get("qatar_no_fly"))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] EASA CZIB stage: {e}", file=sys.stderr)

    # 영공·공항 폐쇄 레벨 판정: open(정상·초록) / caution(회피권고·주황) / closed(폐쇄 확정·빨강)
    #
    # ★ 핵심 원칙: 폐쇄(빨강)는 '결항·지연 정황'으로 추정하지 않는다. 오직
    #    (1) 운영자 공식확인(manual_notice.json 의 airport_status="closed"), 또는
    #    (2) 공역 당국 집계(SafeAirspace)의 '현재형' 폐쇄 진술(자동 감지)
    #    에만 근거한다. 결항·지연은 폐쇄와 분리해 '항공 운항 특기사항'(alerts)으로 별도 표기.
    override = None
    override_source = None
    mn_path = ROOT / "docs" / "manual_notice.json"
    if mn_path.exists():
        try:
            _mn = json.loads(mn_path.read_text(encoding="utf-8"))
            _ov = str(_mn.get("airspace_status") or "").strip().lower()
            if _ov in ("closed", "open"):
                override = _ov
                override_source = _mn.get("airspace_status_source") or None
        except Exception as e:  # noqa: BLE001
            print(f"[warn] manual airspace_status parse: {e}", file=sys.stderr)

    # 실제 운항 데이터 교차검증: 오늘·내일 한국 노선의 확정 결항/회항 수.
    #   운영자 상시 개입이 어려운 현황판이므로, 영공 소스가 애매해도 '실제 다수 결항'을 자동 반영한다.
    doha_today = now_utc.astimezone(TZ_DOHA).date()
    today_iso = doha_today.isoformat()
    tom_iso = (doha_today + timedelta(days=1)).isoformat()
    cancel_flights = set()
    for fno in FLIGHTS:
        for day in (flights_out.get(fno) or {}).get("days", []):
            if day.get("confirmed") and day.get("kind") in ("cancelled", "diverted") \
                    and day.get("date") in (today_iso, tom_iso):
                cancel_flights.add(fno)
    # 서로 다른 편 수로 센다(한 편의 이틀 연속 결항을 2로 오인해 '폐쇄'로 격상하지 않도록).
    cancel_recent = len(cancel_flights)

    # 영공 경보 신호(폐쇄 진술·회피/고위험 문구·권고 코드·상승 위험등급) 존재 여부
    concern = bool(airspace.get("keyword_closed") or airspace.get("warning_stated")
                   or airspace.get("advisories")
                   or _risk_elevated(airspace.get("risk_desc"), airspace.get("risk_level")))

    if override in ("closed", "open"):
        level = override                     # 운영자 공식확인(최우선)
    elif airspace.get("keyword_closed"):     # SafeAirspace 현재형 폐쇄 진술(자동 감지)
        level = "closed"
    elif cancel_recent >= 2 and concern:
        level = "closed"                     # 교차검증: 영공 경보 발효 중 한국 노선 다수 결항 → 사실상 폐쇄
    elif not airspace.get("ok"):
        level = "caution" if cancel_recent >= 2 else "unknown"
    elif concern or cancel_recent >= 2:
        # 권고/회피·고위험 문구/상승등급, 또는 다수 결항 → '주의'(거짓 정상 방지)
        level = "caution"
    elif airspace.get("parse_degraded"):
        # 등급·권고를 하나도 못 읽은 상태(회원제 전환 등)에서는 '정상(초록)'으로 내리지 않는다.
        #   카타르 영공 기준선이 'Level 3 Caution'(2026-09-04 이후 불변)이므로 주의로 둔다.
        #   운영자가 확실히 확인했으면 manual_notice.json 의 airspace_status 로 덮어쓸 수 있다.
        level = "caution"
    else:
        level = "open"                       # 특이 신호 없음 → 정상
    airspace["level"] = level
    airspace["cancel_recent"] = cancel_recent   # 교차검증 근거(투명성)
    airspace["closed"] = (level == "closed")
    airspace["status"] = level
    airspace["override"] = override          # 자동/운영자 구분 투명성
    if override_source:
        airspace["override_source"] = override_source

    # 열화 판정: 실시간으로 '확인된 편'이 하나도 없으면 degraded.
    #   네트워크 오류(err>0)뿐 아니라, FlightStats가 200이지만 빈/변경된 응답을 주는 경우
    #   (endpoint 스키마 변경 등)도 confirmed_total==0 으로 잡아 '정상'으로 오인하지 않는다.
    degraded = (confirmed_total == 0)

    # 긴급 Travel Update: 운영자가 docs/manual_notice.json 을 편집하면 표 위에 즉시 표시된다.
    # (카타르항공/하마드공항 공식 공지를 붙여넣는 용도. 자동 스크랩은 JS 렌더 페이지라 신뢰도가 낮아
    #  공식 링크는 프론트에서 항상 제공하고, 구체 문구는 이 파일로 운영자가 관리한다.)
    travel_updates = []
    qr_notices = []
    route_notes = []          # 한-카타르 노선 '특기사항'(운영자 지정): 스케줄 임시변경 등 노선 직접 관련 안내
    time_overrides = {}
    force_operating = {}      # 운영자 지정 '가짜 결항' 정정(편명→날짜 목록)
    _qn_seen = set()
    today_doha_date = now_utc.astimezone(TZ_DOHA).date()
    mn = ROOT / "docs" / "manual_notice.json"
    if mn.exists():
        try:
            md = json.loads(mn.read_text(encoding="utf-8"))
            time_overrides = md.get("time_overrides") or {}   # 운영자 수동 시각 보정(과거 완료편)
            force_operating = md.get("force_operating") or {}  # 가짜 결항 정정(예매 정상 확인된 편@날짜)
            # 한-카타르 노선 특기사항(운영자 지정): 사이드바 '특기사항' 박스에 노선 직접 관련 안내로 표시.
            #   until(안내 종료일)이 지나면 자동 제외. Travel Updates(전체 공지)와 분리해 노선 특이사항만 담는다.
            for it in (md.get("route_notes") or []):
                title = (it.get("title") or it.get("title_en") or "").strip()
                if not title:
                    continue
                until = str(it.get("until") or "").strip()
                if until:
                    try:
                        if datetime.strptime(until[:10], "%Y-%m-%d").date() < today_doha_date:
                            continue
                    except ValueError:
                        pass
                route_notes.append({
                    "title": it.get("title", ""), "title_en": it.get("title_en", ""),
                    "title_ar": it.get("title_ar", ""), "date": str(it.get("date") or ""),
                    "until": until, "url": it.get("url") or "",
                })
            for it in (md.get("items") or []):
                if it.get("title") or it.get("title_en") or it.get("title_ar"):
                    travel_updates.append({
                        "title": it.get("title", ""),
                        "title_en": it.get("title_en", ""),
                        "title_ar": it.get("title_ar", ""),
                        "url": it.get("url", "https://www.qatarairways.com/en/travel-alerts.html"),
                    })
            # 카타르항공 Travel Updates 공지(운항 관련) — 운영자 지정분(신뢰 채널).
            #   until(안내 종료일)이 지난 항목은 자동으로 제외한다(안내된 시점까지만 표시).
            for it in (md.get("qr_notices") or []):
                title = (it.get("title") or it.get("title_en") or "").strip()
                if not title:
                    continue
                until = str(it.get("until") or "").strip()
                if until:
                    try:
                        if datetime.strptime(until[:10], "%Y-%m-%d").date() < today_doha_date:
                            continue   # 안내 종료일이 지남 → 표시하지 않음
                    except ValueError:
                        pass           # 형식 오류 시 만료 처리하지 않고 그대로 표시
                qr_notices.append({
                    "title": it.get("title", ""), "title_en": it.get("title_en", ""),
                    "title_ar": it.get("title_ar", ""), "date": str(it.get("date") or ""),
                    "until": until,
                    "url": it.get("url") or "https://www.qatarairways.com/en/travel-alerts.html",
                    "source": "operator",
                })
                _qn_seen.add(re.sub(r"\s+", "", (it.get("title_en") or title)).lower())
        except Exception as e:  # noqa: BLE001
            print(f"[warn] manual_notice parse: {e}", file=sys.stderr)

    # 자동 감지(보조): 카타르항공 공식 페이지(글로벌+지역 마켓+한국어)에서 '운항 관련' 공지 추가.
    #   운영자 지정분과 중복이면 건너뛴다 — 문자열 유사 + '주제어(지명 등) 2개 이상 겹침'도 중복으로 본다
    #   (예: 운영자가 '바레인·쿠웨이트·에르빌 중단'을 넣었으면 자동 감지된 같은 공지는 생략). 실패해도 조용히 넘어간다.
    _op_topics = [_topic_words((n.get("title_en") or "") + " " + (n.get("title") or "")) for n in qr_notices]
    qr_scan = {"pages_total": len(QR_ALERT_PAGES), "pages_ok": 0, "unreadable": []}
    try:
        _qr_auto, qr_scan = fetch_qr_alerts()
        for a in _qr_auto:
            k = re.sub(r"\s+", "", a.get("title_en") or "").lower()
            if not k or any(k in s or s in k for s in _qn_seen):
                continue
            atw = _topic_words(a.get("title_en") or "")
            if atw and any(len(atw & ot) >= 2 for ot in _op_topics if ot):   # 주제어 2개+ 겹치면 중복
                continue
            _qn_seen.add(k)
            _op_topics.append(atw)
            qr_notices.append(a)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] qr_alerts scan: {e}", file=sys.stderr)

    # 제3자 공신력 뉴스(구글 뉴스 RSS 집계) 자동 감지 — 카타르항공 결항·중단·영공/정세 고신호 항목만, 출처 포함.
    #   별도 'news_notices'로 담아 프론트에서 '📰 관련 뉴스(자동 감지)'로 공식 공지와 구분해 표기한다.
    #   호출량 관리: 하루 4회(UTC 1·7·13·19시)만 새로 조회하고, 그 외에는 직전 값을 이월(만료분 제거)한다.
    news_notices = []
    news_scanned_utc = (prev or {}).get("news_scanned_utc")
    # 활성화 시점(news_since): 최초 1회 '지금'으로 고정. 이후 이 시점 '이후 발행'된 기사만 노출(옛 기사 백필 방지).
    news_since_utc = (prev or {}).get("news_since_utc") or now_utc.isoformat(timespec="seconds")
    try:
        _since = datetime.fromisoformat(news_since_utc)
        if _since.tzinfo is None:
            _since = _since.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        _since = now_utc
    try:
        _prev_news = (prev or {}).get("news_notices") or []
        # 시간대(UTC 1·7·13·19시)에만 재조회. 최초(스캔 이력 없음)엔 1회 부트스트랩.
        #   결과가 비어도 '스캔 이력'을 남겨, 매 실행 재조회로 뉴스 사이트를 두드리는 일이 없게 한다.
        _rescan = (now_utc.hour in (1, 7, 13, 19) and now_utc.minute < 8) or not news_scanned_utc
        _fresh = []
        if _rescan:
            _fresh = fetch_thirdparty_news(now_utc, _since)
            news_scanned_utc = now_utc.isoformat(timespec="seconds")
        # 이월 + 신규 병합, until 만료분 제거, 제목 유사 중복 제거(공식 qr_notices 와도 중복 배제)
        #   ★ 공식 공지(qr_notices)와 '동일 주제'(지명 2개+ 겹침)인 뉴스는 제외 — 공식 공지가 이미 있으면 관련뉴스는 불필요.
        _nseen = set(_qn_seen)
        _qr_topics = [_topic_words((n.get("title_en") or "") + " " + (n.get("title") or "")) for n in qr_notices]
        for a in (_fresh + _prev_news):
            title = (a.get("title") or "")
            if _NEWS_EXCL.search(title):        # 이월분도 잡음 제외 재검증(필터 강화 시 기존 캐시 즉시 정리)
                continue
            if not _NEWS_KOREA_REL.search(title):   # 한국 노선 무관(타 목적지 한정) 뉴스 제외 — 이월분도 즉시 정리
                continue
            _ntw = _topic_words(title)          # 공식 공지와 동일 주제면 제외(이월분도 즉시 정리)
            if _ntw and any(len(_ntw & qt) >= 2 for qt in _qr_topics if qt):
                continue
            _pub = a.get("pub")                 # '지금 이후 발행'분만 — pub 없거나 기준 이전이면 제외(옛 캐시 정리)
            try:
                if not _pub:
                    continue
                _pd = datetime.fromisoformat(_pub)
                if _pd.tzinfo is None:
                    _pd = _pd.replace(tzinfo=timezone.utc)
                if _pd < _since:
                    continue
            except (ValueError, TypeError):
                continue
            k = re.sub(r"\W+", "", title.lower())[:70]
            if not k or k in _nseen:
                continue
            until = str(a.get("until") or "").strip()
            if until:
                try:
                    if datetime.strptime(until[:10], "%Y-%m-%d").date() < today_doha_date:
                        continue
                except ValueError:
                    pass
            _nseen.add(k)
            a.setdefault("source", "auto-news")
            news_notices.append(a)
        news_notices = news_notices[:6]
    except Exception as e:  # noqa: BLE001
        print(f"[warn] thirdparty news scan: {e}", file=sys.stderr)


    # ── 공식 전광판 대조 데이터: 도하(하마드)+한국(인천) 양쪽, 편·날짜별로 정확히 매칭해 부착 ──────
    #   조회창을 어제~내일(하마드)로 넓혀, 비행 중이라 도착이 내일 새벽인 편·이미 지나 빠진 편까지 포함한다.
    #   각 편의 '날짜 행'마다 실제 출발/도착 날짜를 계산해 '편명@날짜'로 정확히 매칭한다.
    #   어느 쪽이든 접속·키 실패 시 조용히 건너뛰며 화면은 전혀 영향받지 않는다(그 편은 FlightStats 유지).
    boards = {"checked_at_utc": now_utc.isoformat(timespec="seconds"),
              "hamad": {"ok": False}, "icn": {"ok": False}}
    ham_dep = ham_arr = icn_arr = icn_dep = {}
    # 전광판 대조 대상: 핵심 4편 + 이번에 감지된 임시·추가편(QR8xxx). 임시편도 전광판값을 쓰도록.
    board_keep = frozenset(KOREA_FLIGHTS) | frozenset(extra.keys())
    try:
        ham_dep = fetch_hamad_board(now_utc, arrivals=False, keep=board_keep)   # 도하 출발
        ham_arr = fetch_hamad_board(now_utc, arrivals=True, keep=board_keep)    # 도하 도착
        if ham_dep or ham_arr:
            boards["hamad"] = {"ok": True, "departures": ham_dep, "arrivals": ham_arr}
    except Exception as e:  # noqa: BLE001
        print(f"[warn] HIA board stage: {e}", file=sys.stderr)
    # ── 하마드 전광판을 못 받은 실행: 직전 실행의 행을 그대로 이월한다(2027-01-02 추가) ─────────
    #   도하 쪽은 출발 실측(전광판 sched↔est)의 유일한 근거라, 통째로 비면 '출발이 몇 분 늦었는지'를
    #   아예 계산할 수 없다. 간헐 장애(TLS 리셋)로 한두 실행을 놓쳐도 판정이 끊기지 않도록 이월한다.
    #   ★ 이번 실행에서 받은 값이 아니므로 ok=False 를 유지하고 stale=True·stale_since 를 남긴다.
    #     (ok=True 로 올리면 보는 쪽이 '지금 전광판을 확인했다'고 오인하므로 절대 올리지 않는다.)
    #   과거·완주편 행은 시간이 지나도 값이 바뀌지 않아 이월해도 안전하고, 당일 진행 중인 편은
    #   stale_since 로 언제 기준인지 드러난다.
    if not (ham_dep or ham_arr):
        _pboards = (prev or {}).get("boards") or {}
        _ph = _pboards.get("hamad") or {}
        _pdep = _ph.get("departures") or {}
        _parr = _ph.get("arrivals") or {}
        if _pdep or _parr:
            ham_dep, ham_arr = _pdep, _parr
            boards["hamad"] = {
                "ok": False, "stale": True,
                "stale_since": (_ph.get("stale_since") or _pboards.get("checked_at_utc")
                                or (prev or {}).get("generated_at_utc")
                                or now_utc.isoformat(timespec="seconds")),
                "departures": _pdep, "arrivals": _parr,
            }
            print(f"[warn] HIA board: carried over previous rows "
                  f"(stale_since={boards['hamad']['stale_since']})", file=sys.stderr)
    icn_key = (os.environ.get("ICN_API_KEY") or "").strip()
    if icn_key:
        try:
            icn_arr = fetch_icn_board(icn_key, now_utc, arrivals=True, keep=board_keep)    # 인천 도착
            icn_dep = fetch_icn_board(icn_key, now_utc, arrivals=False, keep=board_keep)   # 인천 출발
            if icn_arr or icn_dep:
                boards["icn"] = {"ok": True, "arrivals": icn_arr, "departures": icn_dep}
        except Exception as e:  # noqa: BLE001
            print(f"[warn] ICN board stage: {e}", file=sys.stderr)

    # 인천 향후 발행 스케줄(D+1~D+6, 인천쪽 시각): 향후편 시각을 미리 정확히 반영·감지한다.
    #   호출량 관리를 위해 하루 몇 번(정시대 03·11·19시 UTC)만 갱신하고 나머지 실행은 직전 값을 이월한다.
    icn_future = (prev or {}).get("icn_future") or {}
    # 최초(이월값 없음)엔 바로 조회해 부트스트랩, 이후엔 정시대(UTC 3·11·19시)에만 갱신(호출량 관리).
    if icn_key and (not icn_future or (now_utc.hour in (3, 11, 19) and now_utc.minute < 15)):
        try:
            _nf = fetch_icn_future(icn_key, now_utc)
            if _nf:
                icn_future = _nf
        except Exception as e:  # noqa: BLE001
            print(f"[warn] icn_future stage: {e}", file=sys.stderr)
    # 지난 날짜는 정리(향후만 유지)
    _seoul_today_iso = now_utc.astimezone(TZ_SEOUL).date().isoformat()
    icn_future = {fn: {dt: hh for dt, hh in (dates or {}).items() if dt >= _seoul_today_iso}
                  for fn, dates in (icn_future or {}).items()}
    icn_future = {fn: dts for fn, dts in icn_future.items() if dts}

    # 편·날짜별 부착: 각 날짜 행의 실제 출발/도착 날짜를 계산해 '편명@날짜' 레코드를 찾아 day['board']에 붙인다.
    for fno in KOREA_FLIGHTS:
        f = flights_out.get(fno)
        if not isinstance(f, dict):
            continue
        cfg = FLIGHTS.get(fno) or {}
        origin = cfg.get("origin_tz")
        today_o = now_utc.astimezone(tz_of(origin)).date()
        nearest = None
        for day in f.get("days", []):
            try:
                dd = date.fromisoformat(day["date"])
            except (ValueError, KeyError):
                continue
            dep_iso, arr_iso = _op_dates(dd, cfg)
            if origin == "doha":   # QR858·862: 출발=하마드(출발일), 도착=인천(도착일)
                doha_rec = ham_dep.get(f"{fno}@{dep_iso}")
                korea_rec = icn_arr.get(f"{fno}@{arr_iso}") if arr_iso else None
            else:                  # QR859·863: 출발=인천(출발일), 도착=하마드(도착일)
                korea_rec = icn_dep.get(f"{fno}@{dep_iso}")
                doha_rec = ham_arr.get(f"{fno}@{arr_iso}") if arr_iso else None
            bd = {}
            if doha_rec:
                bd["doha"] = {**doha_rec, "source": "HIA"}
            if korea_rec:
                bd["korea"] = {**korea_rec, "source": "ICN"}
            if bd:
                day["board"] = bd
                if nearest is None or abs((dd - today_o).days) < nearest[0]:
                    nearest = (abs((dd - today_o).days), bd)
        if nearest:
            f["board"] = nearest[1]   # 모니터 호환용: 가장 가까운 인스턴스의 전광판

    # 전광판 우선 표시: 붙은 전광판 값으로 상태·시각을 표시(없으면 FlightStats 유지). 실패해도 표시 안 깨지게 try.
    try:
        apply_board_display(flights_out)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] apply_board_display: {e}", file=sys.stderr)

    # 임시·추가편(QR8xxx)에도 전광판 값 반영(핵심 4편과 동일). 실패해도 표시 안 깨지게 try.
    try:
        if extra:
            apply_board_to_extra(flights_out, list(extra.keys()), ham_dep, ham_arr, icn_arr, icn_dep)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] apply_board_to_extra: {e}", file=sys.stderr)

    # 각 편의 '가장 최신 도착 완료편' 유지: 다음 도착편이 생기기 전까지 직전 도착편을 계속 보여준다.
    #   (오늘 편이 아직 예정·비행 중이거나, 주간편 비운항일이라 표가 향후편만 남는 경우 대비)
    try:
        ensure_recent_landed(flights_out, prev, now_utc, ham_dep, ham_arr, icn_arr, icn_dep, sched_ovs)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] ensure_recent_landed: {e}", file=sys.stderr)

    # 운영자 수동 시각 보정: 전광판 API 범위를 벗어나 자동 복구 불가한 과거 완료편의 시각을 강제 지정.
    try:
        apply_time_overrides(flights_out, time_overrides)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] apply_time_overrides: {e}", file=sys.stderr)

    # 향후 예정편의 '인천쪽 시각'을 인천 발행 스케줄(D+1~D+6)로 반영 — 스케줄 변경을 최대 6일 전 자동 감지.
    try:
        apply_icn_future(flights_out, icn_future, sched_ovs)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] apply_icn_future: {e}", file=sys.stderr)

    # 운영자 지정 '가짜 결항' 정정: 공항 전광판이 결항으로 잘못 표기했지만 카타르항공 예매가
    #   정상인 편@날짜를 '운항 예정'으로 되돌린다(스케줄 변경 잔재 등). 아래 영공 재교차검증보다
    #   먼저 적용해, 지워진 가짜 결항이 영공 폐쇄 집계에 섞이지 않도록 한다.
    try:
        apply_force_operating(flights_out, force_operating, alerts)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] apply_force_operating: {e}", file=sys.stderr)

    # '지연(0분)' 모순 정정: 전광판이 정시로 재확인해 유효 지연이 임계 미만이 됐는데도 남은 'delayed' 라벨 정리.
    try:
        normalize_stale_delays(flights_out, alerts)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] normalize_stale_delays: {e}", file=sys.stderr)

    # [0순위] 표시 시각을 공항 게시판 숫자와 일치: 아직 안 일어난 다리는 게시판 예정시각, 완료된 다리는 실제시각.
    try:
        sync_display_to_board(flights_out)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] sync_display_to_board: {e}", file=sys.stderr)

    # 인천 발행 스케줄(6일)이 기준 시각과 다르면 '스케줄 변경 의심'으로 기록(매일 점검·알림용).
    #   화면엔 이미 반영되지만, '달라졌다'는 신호를 남겨야 담당자가 하드코딩 기준·override를 갱신할 수 있다.
    try:
        _seen_sr = {(r.get("flight"), r.get("field"), r.get("observed")) for r in maintenance["schedule_review"]}
        for r in detect_icn_schedule_changes(icn_future, sched_ovs):
            if (r["flight"], r["field"], r["observed"]) not in _seen_sr:
                maintenance["schedule_review"].append(r)
                _seen_sr.add((r["flight"], r["field"], r["observed"]))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] detect_icn_schedule_changes: {e}", file=sys.stderr)

    # 실시간 소스(FlightStats) 일시 장애 대응 — 공항 전광판/발행 스케줄이 살아 있으면 과도한 '확인 중'을 피한다.
    #   (1) FlightStats 조회가 모두 실패해도 공항 전광판이 편을 확인해 줬으면 'degraded(스케줄 기준)'로 보지 않는다.
    #   (2) '확인 중'이 된 근접일이라도 전광판/인천/스케줄로 시각이 확보돼 있으면 '운항 예정(예매 가능)'으로 표시.
    #       — 전역 열화 배너가 실시간 지연을 이미 알리므로, 시각이 있는데도 '확인 중'을 남발하지 않는다.
    try:
        board_confirmed = any(
            day.get("board_ok") or (day.get("confirmed") and day.get("kind") in ("landed", "inflight", "delayed"))
            for fno in KOREA_FLIGHTS
            for day in (flights_out.get(fno) or {}).get("days", []))
        if board_confirmed:
            degraded = False
        for fno in KOREA_FLIGHTS:
            f = flights_out.get(fno)
            if not isinstance(f, dict):
                continue
            for day in f.get("days", []):
                if day.get("kind") == "checking" and not day.get("confirmed"):
                    dep, arr = str(day.get("dep") or ""), str(day.get("arr") or "")
                    if (dep and dep != "—") or (arr and arr != "—"):   # 발행 시각이 있으면 '운항 예정'으로
                        day["kind"], day["cls"] = "plan", "plan"
    except Exception as e:  # noqa: BLE001
        print(f"[warn] checking-fallback: {e}", file=sys.stderr)

    # 전광판 반영 후 영공 재교차검증: 공항 전광판이 확정한 결항까지 포함해 다시 센다.
    #   (FlightStats가 죽어 있어도 전광판이 잡은 결항이 영공 판정에 반영되도록.)
    #   ★ '주의→폐쇄' 등 '격상'만 하고 절대 강등하지 않는다(거짓 정상 방지). 운영자 override가 있으면 건드리지 않는다.
    try:
        if override not in ("closed", "open"):
            _cf2 = set()
            for _fno in FLIGHTS:
                for _day in (flights_out.get(_fno) or {}).get("days", []):
                    if _day.get("confirmed") and _day.get("kind") in ("cancelled", "diverted") \
                            and _day.get("date") in (today_iso, tom_iso):
                        _cf2.add(_fno)
            if len(_cf2) > cancel_recent:
                cancel_recent = len(_cf2)
                airspace["cancel_recent"] = cancel_recent
            if cancel_recent >= 2 and airspace.get("level") != "closed":
                if concern:
                    airspace["level"] = airspace["status"] = "closed"
                    airspace["closed"] = True
                elif airspace.get("level") in ("open", "unknown"):
                    airspace["level"] = airspace["status"] = "caution"
    except Exception as e:  # noqa: BLE001
        print(f"[warn] airspace re-cross-check(board): {e}", file=sys.stderr)

    # 사이드바 '특기사항' 알림을 최종 표시 상태에서 재구성 — 표와 숫자를 일치시키고,
    #   비행 중=지연 예상/도착=확정 구분, 단발 지연은 도착 2h 뒤 자동 소멸(결항·다수편은 유지).
    try:
        alerts = rebuild_alerts(flights_out, order, now_utc)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] rebuild_alerts: {e}", file=sys.stderr)

    out = {
        "generated_at_utc": now_utc.isoformat(timespec="seconds"),
        "generated_at_doha": now_utc.astimezone(TZ_DOHA).strftime("%Y-%m-%d %H:%M"),
        "generated_at_seoul": now_utc.astimezone(TZ_SEOUL).strftime("%Y-%m-%d %H:%M"),
        "degraded": degraded,
        "fetch_health": health,
        "airspace": airspace,
        "alerts": alerts,
        "travel_updates": travel_updates,
        "qr_notices": qr_notices,
        # 공식 공지 페이지 수집 상태(2027-01-02 추가). pages_ok==0 이면 'qr_notices 0건'은
        # '공지 없음'이 아니라 '확인 못 함'이다 — 정합 판정의 근거로 쓰면 안 된다.
        "qr_scan": qr_scan,
        "news_notices": news_notices,
        "news_scanned_utc": news_scanned_utc,
        "news_since_utc": news_since_utc,
        "route_notes": route_notes,
        "order": order,
        "flights": flights_out,
        "maintenance": maintenance,
        "boards": boards,
        "icn_future": icn_future,   # 인천 향후 발행 스케줄(D+1~D+6, 이월용)
    }
    # 빅시그널 자가감사(영공 폐쇄·한국 노선 결항 표시의 신뢰도). 기존 값은 안 바꾸고 별도 기록만 한다.
    out["integrity"] = compute_integrity(out, prev, today_iso, tom_iso)
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {DATA_PATH} — confirmed_flights={confirmed_total} "
          f"alerts={len(alerts)} fetch_ok={health['ok']} fetch_err={health['err']} "
          f"degraded={degraded}")


if __name__ == "__main__":
    main()

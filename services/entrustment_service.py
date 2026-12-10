"""
위탁 등록 및 년도별/신청인별 통계 비즈니스 로직.
[지침 변경 포인트] 상태 자동계산 규칙, 위탁기간 계산 방식이 바뀌면 이 파일만 수정한다.
규칙: 이 파일은 db.repository만 호출하고, ui 모듈을 import하지 않는다.

[통합 시 변경사항] 원래 horse_service.py였으나, "말 개체"는 A의 horses 테이블이
전담하고 이 파일은 "위탁 계약 정보"(entrustment 테이블)만 다루는 것으로 역할이
명확해져 entrustment_service.py로 이름을 바꿈. 대상 테이블도 horse -> entrustment.

[A/B 정합성 수정] register_horse/delete_horse가 A의 horses 테이블과 정합성을
유지하도록 변경: 위수탁마는 위탁 계약을 통해서만 A에 존재하게 되므로,
등록 시 없으면 생성하고 삭제 시(마종=위수탁마인 경우) 함께 삭제한다.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Optional
import io

import pandas as pd
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from pydantic import ValidationError

from config.constants import (
    HORSE_STATUS_OPTIONS,
    STATUS_ENTRUSTED,
    STATUS_ENDED,
)
from db import repository
from models.schemas import Horse
from models.horse import Horse as AHorse, STATUS_NORMAL
from repository.horse_repository import _get_connection as _a_get_connection, HorseRepository
from shared.applicant_name import normalize_applicant_name
from shared.horse_number import normalize_horse_number

_a_horse_repo = HorseRepository()


def a_horse_exists(horse_id: str) -> bool:
    """A의 horses 테이블(전체 말 관리)에 해당 마번이 존재하는지 확인."""
    horse_id = normalize_horse_number(horse_id)
    with _a_get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM horses WHERE 마번 = %s", (horse_id,))
            return cur.fetchone() is not None


def entrustment_exists(horse_id: str) -> bool:
    """entrustment 테이블(위탁 계약)에 해당 마번이 존재하는지 확인."""
    horse_id = normalize_horse_number(horse_id)
    return repository.horse_exists(horse_id)

RECHECK_INTERVAL_DAYS = 7  # 위탁종료된 말은 이 기간마다 경주기록을 다시 확인한다


class EntrustmentServiceError(Exception):
    """서비스 레이어에서 발생하는 검증/비즈니스 오류를 UI에 전달하기 위한 예외."""


# ── 상태/파생값 계산 ─────────────────────────────────────────────────


def compute_status(farm_out_date: Optional[date]) -> str:
    """
    위탁 상태 자동 계산 규칙 (등록/이관 시점 기준):
    - 퇴사일이 없으면 '위탁중'
    - 퇴사일이 있으면 '위탁종료'
    """
    if farm_out_date is None:
        return STATUS_ENTRUSTED
    return STATUS_ENDED


def compute_entrustment_period(
    farm_in_date: Optional[date], farm_out_date: Optional[date]
) -> Optional[str]:
    """입사일~퇴사일 기준 위탁기간(개월 수)을 계산한다. 둘 중 하나라도 없으면 None."""
    if not farm_in_date or not farm_out_date:
        return None
    months = (farm_out_date.year - farm_in_date.year) * 12 + (
        farm_out_date.month - farm_in_date.month
    )
    if farm_out_date.day < farm_in_date.day:
        months -= 1
    months = max(months, 0)
    return f"{months}개월"


def _coerce_date(value: Any) -> Optional[date]:
    """date/datetime/'YYYY-MM-DD' 문자열을 date로 변환한다. 변환할 수 없으면 None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def is_pending_entry(status: Optional[str], farm_in_date: Any, as_of: Optional[date] = None) -> bool:
    """
    입사예정 판정: 상태가 '위탁중'이지만 입사일이 기준일(기본 오늘)보다 뒤인 계약.
    보유현황(holding_status_service.is_held_as_of)과 같은 기준 — 입사 당일부터 보유로 본다.
    """
    if status != STATUS_ENTRUSTED:
        return False
    in_d = _coerce_date(farm_in_date)
    return in_d is not None and in_d > (as_of or date.today())


def is_in_care(status: Optional[str], farm_in_date: Any, as_of: Optional[date] = None) -> bool:
    """
    실제 사육 중(보유) 판정: 상태가 '위탁중'이고 입사일이 기준일 이전·당일이거나 비어 있는 계약.
    입사일이 비어 있는 기존 계약은 보유로 센다.
    """
    return status == STATUS_ENTRUSTED and not is_pending_entry(status, farm_in_date, as_of)


def format_entrustment_span(farm_in_date: Any, farm_out_date: Any) -> str:
    """
    명단 조회/엑셀용 위탁기간 표시 문구.
    - 입사일·퇴사일 모두 있음: "2024-03-01 ~ 2025-02-28 (11개월)"
    - 퇴사일 없음(위탁중):     "2024-03-01 ~ 현재 (8개월)"  (오늘 기준)
    - 입사일 없음:             퇴사일만 있으면 "~ 2025-02-28", 둘 다 없으면 ""
    """
    in_d = _coerce_date(farm_in_date)
    out_d = _coerce_date(farm_out_date)
    if in_d is None:
        return f"~ {out_d.isoformat()}" if out_d else ""
    end_label = out_d.isoformat() if out_d else "현재"
    months = compute_entrustment_period(in_d, out_d or date.today())
    return f"{in_d.isoformat()} ~ {end_label} ({months})"

_A_STATUS_ENTRUSTMENT_ENDED = "위수탁종료"


def _sync_a_horse_status(horse_id: str, entrustment_status: str, farm_out_date) -> None:
    a_horse = _a_horse_repo.get_by_마번(horse_id)
    if a_horse is None or a_horse.마종 != "위수탁마":
        return

    if entrustment_status == STATUS_ENTRUSTED:
        _a_horse_repo.update_status_bulk([a_horse.id], STATUS_NORMAL, None)
    else:
        if hasattr(farm_out_date, "isoformat"):
            status_date = farm_out_date.isoformat()
        else:
            status_date = farm_out_date or date.today().isoformat()
        _a_horse_repo.update_status_bulk(
            [a_horse.id], _A_STATUS_ENTRUSTMENT_ENDED, status_date
        )

# ── 등록/수정 ────────────────────────────────────────────────────────


def _validate_birth_date(birth_value: Any, farm_in_value: Any) -> None:
    """출생일은 오늘 이후이거나 입사일보다 늦을 수 없다. 값이 없으면 검사하지 않는다."""
    birth = _coerce_date(birth_value)
    if birth is None:
        return
    if birth > date.today():
        raise EntrustmentServiceError("출생일은 오늘 이후 날짜일 수 없습니다.")
    farm_in = _coerce_date(farm_in_value)
    if farm_in and birth > farm_in:
        raise EntrustmentServiceError("출생일은 입사일보다 늦을 수 없습니다.")


def register_horse(raw: dict[str, Any], overwrite: bool = False) -> Horse:
    """
    신규 위탁 계약 등록. raw는 UI 폼에서 넘어온 dict.
    status/entrustment_period는 값이 없으면 자동 계산해서 채운다.
    [A/B 정합성 수정] horse_id가 A의 horses 테이블에 없으면, 위수탁마로 새로 생성한다.
    이 경우 raw에 "horse_name"이 반드시 있어야 한다(신규 위수탁마의 마명).
    이 horse_name은 A의 horses.마명으로 쓰이는 동시에, entrustment 쪽 Horse 모델이
    요구하는 필수 필드인 "name"에도 채워 넣는다 (entrustment 테이블 자체엔 저장되지
    않지만 pydantic 검증 통과를 위해 필요).
    이미 A에 존재하는 마번(A 자체 소유마 포함)이면 그대로 위탁 계약만 등록한다.
    """
    raw = dict(raw)  # 원본 훼손 방지

    horse_id = raw.get("horse_id")
    if not horse_id:
        raise EntrustmentServiceError("마번은 필수입니다.")
    horse_id = normalize_horse_number(horse_id)
    raw["horse_id"] = horse_id
    _validate_birth_date(raw.get("birth_date"), raw.get("farm_in_date"))

    horse_name = raw.pop("horse_name", None)  # entrustment 테이블 필드가 아니므로 미리 분리

    a_horse = _a_horse_repo.get_by_마번(horse_id)
    if a_horse is None:
        if not horse_name:
            raise EntrustmentServiceError(
                f"마번 {horse_id}는 전체 말 관리(A)에 등록되어 있지 않습니다. "
                "신규 위수탁마 등록을 위해 마명을 입력하세요."
            )
        _a_horse_repo.insert(AHorse(
            마번=horse_id,
            마명=horse_name,
            마종="위수탁마",
        ))

    if not raw.get("name") and horse_name:
        raw["name"] = horse_name

    if not raw.get("current_name"):
        raw["current_name"] = raw.get("name")

    if not raw.get("entrustment_period"):
        raw["entrustment_period"] = compute_entrustment_period(
            _coerce_date(raw.get("farm_in_date")), _coerce_date(raw.get("farm_out_date"))
        )

    if not raw.get("status"):
        raw["status"] = compute_status(raw.get("farm_out_date"))

    try:
        horse = Horse(**raw)
    except ValidationError as e:
        raise EntrustmentServiceError(_format_validation_error(e)) from e

    horse_dict = _horse_to_db_dict(horse)

    if repository.horse_exists(horse.horse_id):
        if not overwrite:
            raise EntrustmentServiceError(
                f"마번 {horse.horse_id}는 이미 위탁 계약이 등록되어 있습니다. "
                "덮어쓰려면 overwrite=True로 다시 시도하세요."
            )
        repository.update_horse(horse.horse_id, horse_dict)
    else:
        repository.insert_horse(horse_dict)

        # [신규] 개별 등록은 excel_adapter를 거치지 않아 auction_record가 생기지 않으므로,
        # 엑셀 경로(_build_auction_events)와 결과를 맞추기 위해 경매기록이 전혀 없는 말에는
        # "미상장" 1건을 명시적으로 생성한다.
    if not repository.list_auction_records(horse.horse_id):
        repository.insert_auction_record({
            "horse_id": horse.horse_id,
            "auction_date": None,
            "auction_name": "미상장",
            "hammer_price": None,
            "buyer_name": None,
            "is_final": False,
        })

    _sync_a_horse_status(horse.horse_id, horse.status, horse.farm_out_date)
    return horse


def update_horse_fields(horse_id: str, fields: dict[str, Any]) -> None:
    horse_id = normalize_horse_number(horse_id)
    if not repository.horse_exists(horse_id):
        raise EntrustmentServiceError(f"마번 {horse_id}에 해당하는 위탁 계약을 찾을 수 없습니다.")

    fields = dict(fields)  # 원본 훼손 방지
    # 입사일/퇴사일이 바뀌면 저장된 위탁기간(개월 수)도 함께 다시 계산한다.
    if "farm_in_date" in fields or "farm_out_date" in fields:
        current = repository.get_horse(horse_id) or {}
        in_d = _coerce_date(fields.get("farm_in_date", current.get("farm_in_date")))
        out_d = _coerce_date(fields.get("farm_out_date", current.get("farm_out_date")))
        if in_d and out_d and out_d < in_d:
            raise EntrustmentServiceError("퇴사일은 입사일보다 빠를 수 없습니다.")
        fields["entrustment_period"] = compute_entrustment_period(in_d, out_d)

    # 출생일 또는 입사일이 바뀌면 출생일이 오늘·입사일보다 늦지 않은지 확인한다.
    if "birth_date" in fields or "farm_in_date" in fields:
        current = repository.get_horse(horse_id) or {}
        _validate_birth_date(
            fields.get("birth_date", current.get("birth_date")),
            fields.get("farm_in_date", current.get("farm_in_date")),
        )

    repository.update_horse(horse_id, fields)

    updated = repository.get_horse(horse_id)
    if updated:
        _sync_a_horse_status(horse_id, updated.get("status"), updated.get("farm_out_date"))


def set_status(horse_id: str, new_status: str) -> None:
    horse_id = normalize_horse_number(horse_id)
    if new_status not in HORSE_STATUS_OPTIONS:
        raise EntrustmentServiceError(f"status는 {HORSE_STATUS_OPTIONS} 중 하나여야 합니다.")
    update_horse_fields(horse_id, {"status": new_status})

def delete_horse(horse_id: str) -> None:
    horse_id = normalize_horse_number(horse_id)
    if not repository.horse_exists(horse_id):
        raise EntrustmentServiceError(f"마번 {horse_id}에 해당하는 위탁 계약을 찾을 수 없습니다.")

    for record in repository.list_auction_records(horse_id):
        repository.delete_auction_record(record["id"])
    repository.delete_race_records_by_horse(horse_id)
    repository.delete_career_summary(horse_id)
    repository.delete_horse(horse_id)

    a_horse = _a_horse_repo.get_by_마번(horse_id)
    if a_horse and a_horse.마종 == "위수탁마":
        _a_horse_repo.delete_by_마번(horse_id)


def get_horse(horse_id: str) -> Optional[Horse]:
    horse_id = normalize_horse_number(horse_id)
    row = repository.get_horse(horse_id)
    return Horse(**row) if row else None


def list_horses(
    status: Optional[str] = None,
    applicant_name: Optional[str] = None,
    application_year: Optional[int] = None,
) -> list[Horse]:
    rows = repository.list_horses(status, applicant_name, application_year)
    return [Horse(**r) for r in rows]


def search_horses(
    application_year: Optional[int] = None,
    status: Optional[str] = None,
    applicant_name: Optional[str] = None,
    keyword: Optional[str] = None,
) -> list[Horse]:
    """
    복합 조건으로 위수탁마를 조회한다. (연도별 명단 / 내보내기용)
    - application_year / status / applicant_name: list_horses와 동일 (빈 값은 미적용)
    - keyword: 마번 또는 마명 부분일치 (대소문자 무시)
    - 조건은 모두 AND, 마명순 정렬
    """
    horses = list_horses(
        status=status or None,
        applicant_name=applicant_name or None,
        application_year=application_year,
    )
    kw = (keyword or "").strip().lower()
    if kw:
        horses = [
            h
            for h in horses
            if (h.horse_id and kw in str(h.horse_id).lower())
            or (h.name and kw in h.name.lower())
        ]
    return sorted(horses, key=lambda h: h.name or "")


def list_unverified_ended_horses() -> list[str]:
    """
    위탁종료 상태이면서 아래 조건을 만족하는 마번 목록:
    - 경주기록을 한 번도 확인하지 않은 경우
    - 마지막 확인 후 RECHECK_INTERVAL_DAYS일이 지난 경우 (재확인 주기)

    [성능 개선] 말 한 마리당 개별 조회하던 N+1 쿼리를 제거하고,
    전체 통산요약을 한 번에 가져와 메모리에서 매칭하도록 변경.
    """
    horses = list_horses()
    ended = [h for h in horses if h.status == STATUS_ENDED]
    if not ended:
        return []

    all_summaries = repository.list_all_career_summaries_with_horse()
    summary_map = {s["horse_id"]: s for s in all_summaries}

    cutoff = datetime.now() - timedelta(days=RECHECK_INTERVAL_DAYS)

    unverified = []
    for h in ended:
        summary = summary_map.get(h.horse_id)
        if summary is None or summary.get("last_scraped_at") is None:
            unverified.append(h.horse_id)
            continue

        last_scraped = _coerce_datetime(summary["last_scraped_at"])
        if last_scraped is None or last_scraped < cutoff:
            unverified.append(h.horse_id)

    return unverified


# ── 통계 (년도별 / 신청인별) ────────────────────────────────────────


def _is_unverified_race(horse_id: str, status: str, summary_map: dict) -> bool:
    """위탁종료 상태이면서 경주기록 확인이 안 됐거나 재확인 주기가 지난 경우 True"""
    if status != STATUS_ENDED:
        return False
    summary = summary_map.get(horse_id)
    if summary is None or summary.get("last_scraped_at") is None:
        return True

    last_scraped = _coerce_datetime(summary["last_scraped_at"])
    if last_scraped is None:
        return True

    cutoff = datetime.now() - timedelta(days=RECHECK_INTERVAL_DAYS)
    return last_scraped < cutoff


def get_statistics_by_year() -> pd.DataFrame:
    """
    년도별 위탁 통계: 신청 두수, 위탁중/위탁종료/경주기록확인필요 두수, 평균 위탁비.
    """
    rows = repository.fetch_all_horses_df_rows()
    if not rows:
        return pd.DataFrame(
            columns=[
                "사업연도",
                "신청두수",
                "위탁중",
                "위탁종료",
                "경주기록확인필요",
                "평균위탁비",
            ]
        )

    df = pd.DataFrame(rows)
    all_summaries = repository.list_all_career_summaries_with_horse()
    summary_map = {s["horse_id"]: s for s in all_summaries}
    df["_unverified_race"] = df.apply(
        lambda r: _is_unverified_race(r["horse_id"], r["status"], summary_map), axis=1
    )

    grouped = (
        df.groupby("application_year")
        .agg(
            신청두수=("horse_id", "count"),
            위탁중=("status", lambda s: (s == STATUS_ENTRUSTED).sum()),
            위탁종료=("status", lambda s: (s == STATUS_ENDED).sum()),
            경주기록확인필요=("_unverified_race", "sum"),
            평균위탁비=("entrustment_fee", "mean"),
        )
        .reset_index()
        .rename(columns={"application_year": "사업연도"})
        .sort_values("사업연도", ascending=False)
    )
    grouped["평균위탁비"] = grouped["평균위탁비"].round(0)
    return grouped


def get_statistics_by_applicant() -> pd.DataFrame:
    """
    신청인별 위탁 통계: 신청 두수, 상태별 두수, 최초/최근 신청연도.
    """
    rows = repository.fetch_all_horses_df_rows()
    if not rows:
        return pd.DataFrame(
            columns=[
                "신청인",
                "신청두수",
                "위탁중",
                "위탁종료",
                "경주기록확인필요",
                "최초신청연도",
                "최근신청연도",
            ]
        )

    df = pd.DataFrame(rows)
    df["applicant_name"] = df["applicant_name"].map(
        lambda v: normalize_applicant_name(None if pd.isna(v) else v)
    )
    all_summaries = repository.list_all_career_summaries_with_horse()
    summary_map = {s["horse_id"]: s for s in all_summaries}
    df["_unverified_race"] = df.apply(
        lambda r: _is_unverified_race(r["horse_id"], r["status"], summary_map), axis=1
    )

    grouped = (
        df.groupby("applicant_name")
        .agg(
            신청두수=("horse_id", "count"),
            위탁중=("status", lambda s: (s == STATUS_ENTRUSTED).sum()),
            위탁종료=("status", lambda s: (s == STATUS_ENDED).sum()),
            경주기록확인필요=("_unverified_race", "sum"),
            최초신청연도=("application_year", "min"),
            최근신청연도=("application_year", "max"),
        )
        .reset_index()
        .rename(columns={"applicant_name": "신청인"})
        .sort_values("신청두수", ascending=False)
    )
    return grouped


_YEAR_LIST_EXPORT_COLUMNS = [
    ("마번", "horse_id"),
    ("마명", "name"),
    ("부마명", "sire_name"),
    ("성별", "sex"),
    ("출생일", "birth_date"),
    ("신청인", "applicant_name"),
    ("목장명", "farm_name"),
    ("입사일", "farm_in_date"),
    ("퇴사일", "farm_out_date"),
    ("위탁기간", "_entrustment_span"),  # 저장 컬럼이 아닌 계산 열 (format_entrustment_span)
    ("위탁비", "entrustment_fee"),
]


def _format_export_date(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def export_horse_list(horses: list[Horse], sheet_title: str = "위수탁마") -> bytes:
    """
    위수탁마 목록을 엑셀 바이트로 생성한다.
    조회 전용 출력물이며, 엑셀 일괄 등록 템플릿과는 무관하다.
    """
    # 엑셀 시트명 제한(31자) 및 금지 문자 방어
    safe_title = (
        str(sheet_title)
        .replace("/", "-")
        .replace("\\", "-")
        .replace("?", "")
        .replace("*", "")
        .replace("[", "")
        .replace("]", "")
        .replace(":", "-")
    )[:31] or "위수탁마"

    wb = Workbook()
    ws = wb.active
    ws.title = safe_title

    headers = [label for label, _ in _YEAR_LIST_EXPORT_COLUMNS]
    ws.append(headers)

    date_keys = {"birth_date", "farm_in_date", "farm_out_date"}
    for h in horses:
        data = h.model_dump()
        data["_entrustment_span"] = format_entrustment_span(
            data.get("farm_in_date"), data.get("farm_out_date")
        )
        row = []
        for _, key in _YEAR_LIST_EXPORT_COLUMNS:
            value = data.get(key)
            if key in date_keys:
                value = _format_export_date(value)
            row.append(value if value is not None else "")
        ws.append(row)

    for i, (_, key) in enumerate(_YEAR_LIST_EXPORT_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = (
            32 if key == "_entrustment_span" else 14
        )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_list_by_year(application_year: int) -> bytes:
    """사업연도별 명단 엑셀. export_horse_list의 연도 전용 래퍼."""
    horses = search_horses(application_year=application_year)
    return export_horse_list(horses, sheet_title=f"{application_year}년 위수탁마")


def export_filtered_list(
    application_year: Optional[int] = None,
    status: Optional[str] = None,
    applicant_name: Optional[str] = None,
    keyword: Optional[str] = None,
    sheet_title: str = "위수탁마_검색결과",
) -> bytes:
    """
    search_horses와 동일한 복합 조건으로 조회한 뒤 엑셀로 만든다.
    화면 조회 결과와 내보내기를 맞출 때 사용한다.
    """
    horses = search_horses(
        application_year=application_year,
        status=status,
        applicant_name=applicant_name,
        keyword=keyword,
    )
    return export_horse_list(horses, sheet_title=sheet_title)


# ── 내부 헬퍼 ────────────────────────────────────────────────────────


_ENTRUSTMENT_FIELDS = {
    "horse_id",
    "application_year",
    "applicant_name",
    "farm_name",
    "farm_in_date",
    "farm_out_date",
    "entrustment_period",
    "entrustment_fee",
    "status",
    "first_listed_date",
    "first_result",
    "final_listed_date",
    "final_result",
    "sire_name",
    "sex",
    "birth_date",
}


def _horse_to_db_dict(horse: Horse) -> dict[str, Any]:
    """
    Pydantic 모델 -> entrustment 테이블 저장용 dict.
    [통합 시 변경] Horse 모델에는 말 자체 속성(name 등)도 섞여 있지만,
    entrustment 테이블은 위탁 계약 필드만 가지므로 걸러서 반환한다.
    PostgreSQL은 date 네이티브 타입을 지원하므로 .isoformat() 변환은 하지 않는다.
    """
    full = horse.model_dump()
    return {k: v for k, v in full.items() if k in _ENTRUSTMENT_FIELDS}


def _coerce_datetime(value: Any) -> Optional[datetime]:
    """
    [통합 시 추가] last_scraped_at이 PostgreSQL TIMESTAMP 컬럼이라 psycopg가 이미
    datetime 객체로 반환하는 경우와, 혹시 문자열로 넘어오는 경우를 모두 방어적으로 처리.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _format_validation_error(e: ValidationError) -> str:
    messages = [f"{err['loc'][0]}: {err['msg']}" for err in e.errors()]
    return "입력값 오류 - " + "; ".join(messages)
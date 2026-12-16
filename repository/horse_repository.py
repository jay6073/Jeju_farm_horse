"""
horses 테이블에 대한 PostgreSQL(Supabase) 접근 계층.
"""
from __future__ import annotations

import io
import os
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Iterator, Optional

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from config.constants import HORSE_DUTY_PARTS
from models.horse import (
    Horse,
    STATUS_NORMAL,
    HORSE_SPECIES,
    TRANSFERABLE_SPECIES,
    TRANSFER_TARGET_SPECIES,
    normalize_entry_date,
    normalize_status,
    validate_entry_date,
)

DATABASE_URL = os.environ["DATABASE_URL"]
POOL_MIN_SIZE = int(os.environ.get("DATABASE_POOL_MIN", "1"))
POOL_MAX_SIZE = int(os.environ.get("DATABASE_POOL_MAX", "4"))
POOL_TIMEOUT = int(os.environ.get("DATABASE_POOL_TIMEOUT", "10"))

pool = ConnectionPool(
    conninfo=DATABASE_URL,
    min_size=POOL_MIN_SIZE,
    max_size=POOL_MAX_SIZE,
    timeout=POOL_TIMEOUT,
    open=False,
)

# 상태값은 앱에서 검증한다. 사유 직접 입력을 허용하므로 CHECK 목록 제약은 두지 않는다.
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS horses (
    id             BIGSERIAL PRIMARY KEY,
    마번           TEXT,
    마명           TEXT NOT NULL,
    마종           TEXT NOT NULL,
    품종코드       TEXT,
    상태           TEXT NOT NULL DEFAULT '{STATUS_NORMAL}',
    상태발생일자   DATE,
    출생일         DATE,
    성별           TEXT,
    부마명         TEXT,
    모마명         TEXT,
    profile_scraped_at TIMESTAMPTZ
);
"""
# (위쪽) 상수
LINKED_TABLE_LABELS = {
    "auction_record": "경매기록",
    "race_record": "경주성적",
    "career_summary": "통산성적",
    "entrustment": "위탁",
}

def _escape_copy_value(value: Any) -> str:
    """COPY TEXT FORMAT 스펙에 맞춘 NULL 및 특수문자 이스케이프."""
    if value is None:
        return r"\N"

    s = str(value)
    s = s.replace("\\", "\\\\")
    if s.upper() == "N":
        return r"\N"

    s = s.replace("\t", r"\t")
    s = s.replace("\n", r"\n")
    s = s.replace("\r", r"\r")
    return s


def _validate_horse(horse: Horse) -> None:
    """단건 및 대량 등록 시 데이터 정합성을 보장하기 위한 공통 검증 함수."""
    if not horse.마명:
        raise ValueError("마명은 필수입니다.")
    if not horse.마종:
        raise ValueError("마종은 필수입니다.")
    normalize_status(horse.상태)
    validate_entry_date(horse.입사일)


def init_db() -> None:
    """테이블 생성, 레거시 인덱스 제거, 마번 고유 인덱스를 보장한다. (idempotent)"""
    if pool.closed:
        pool.open()

    with pool.connection() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(_SCHEMA)
                # 기존 DB의 고정 목록 CHECK를 제거해 사유 직접 입력을 허용한다.
                cur.execute(
                    "ALTER TABLE horses DROP CONSTRAINT IF EXISTS chk_horses_status;"
                )
                cur.execute("DROP INDEX IF EXISTS uq_horses_mamyeong;")
                cur.execute("DROP INDEX IF EXISTS uq_horses_identity;")
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_horses_mabeon "
                    "ON horses(마번) WHERE 마번 IS NOT NULL;"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_horses_majong_sangtae "
                    "ON horses(마종, 상태);"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_horses_status_name "
                    "ON horses(상태, 마명);"
                )
                # 명단출력용 프로필 캐시 (없으면 추가). scripts/ddl_horses_profile_fields.sql 과 동일.
                cur.execute(
                    "ALTER TABLE horses ADD COLUMN IF NOT EXISTS 출생일 DATE;"
                )
                cur.execute(
                    "ALTER TABLE horses ADD COLUMN IF NOT EXISTS 성별 TEXT;"
                )
                cur.execute(
                    "ALTER TABLE horses ADD COLUMN IF NOT EXISTS 부마명 TEXT;"
                )
                cur.execute(
                    "ALTER TABLE horses ADD COLUMN IF NOT EXISTS 모마명 TEXT;"
                )
                cur.execute(
                    "ALTER TABLE horses "
                    "ADD COLUMN IF NOT EXISTS profile_scraped_at TIMESTAMPTZ;"
                )
                cur.execute(
                    "ALTER TABLE horses ADD COLUMN IF NOT EXISTS 관리파트 TEXT;"
                )
                # 목장 입사일 (보유현황 판정용). scripts/ddl_horses_entry_date.sql 과 동일.
                cur.execute(
                    "ALTER TABLE horses ADD COLUMN IF NOT EXISTS 입사일 DATE;"
                )
                duty_parts_sql = ", ".join(f"'{p}'" for p in HORSE_DUTY_PARTS)
                cur.execute(
                    "ALTER TABLE horses DROP CONSTRAINT IF EXISTS chk_horses_duty_part;"
                )
                cur.execute(
                    "ALTER TABLE horses ADD CONSTRAINT chk_horses_duty_part "
                    f"CHECK (관리파트 IS NULL OR 관리파트 IN ({duty_parts_sql}));"
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def close_pool() -> None:
    """애플리케이션 종료 시 커넥션 pool을 안전하게 닫는다."""
    if not pool.closed:
        pool.close()


@contextmanager
def _get_connection() -> Iterator:
    with pool.connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _row_to_horse(row: dict) -> Horse:
    db_date = row["상태발생일자"]
    str_date = db_date.strftime("%Y-%m-%d") if db_date else None

    birth = row.get("출생일")
    scraped_at = row.get("profile_scraped_at")

    return Horse(
        id=row["id"],
        마번=row["마번"],
        마명=row["마명"],
        마종=row["마종"],
        품종코드=row["품종코드"],
        상태=row["상태"],
        상태발생일자=str_date,
        출생일=birth if isinstance(birth, date) else None,
        성별=row.get("성별"),
        부마명=row.get("부마명"),
        모마명=row.get("모마명"),
        profile_scraped_at=scraped_at if isinstance(scraped_at, datetime) else None,
        도입가=row.get("도입가"),
        보험가입금액=row.get("보험가입금액"),
        보험료=row.get("보험료"),
        관리파트=row.get("관리파트"),  # 추가
        입사일=row.get("입사일"),
    )


class HorseRepository:
    """horses 테이블 CRUD 계층."""

    def __init__(self):
        # SQLite 버전과 동일하게, 인스턴스 생성 시 스키마가 항상 준비되도록 보장한다.
        # init_db()는 CREATE TABLE IF NOT EXISTS 등 전부 idempotent라 여러 번 불러도 안전하다.
        init_db()

    # ---------- 생성 ----------

    def insert(self, horse: Horse) -> int:
        _validate_horse(horse)

        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    INSERT INTO horses (마번, 마명, 마종, 품종코드, 상태, 상태발생일자, 입사일)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        horse.마번, horse.마명, horse.마종, horse.품종코드,
                        horse.상태, horse.상태발생일자, horse.입사일,
                    ),
                )
                return cur.fetchone()["id"]

    def insert_many(self, horses: list[Horse]) -> int:
        """사전 유효성 검증 + COPY 기반 고성능 일괄 삽입."""
        if not horses:
            return 0

        seen_mabeon = set()
        for idx, h in enumerate(horses):
            try:
                _validate_horse(h)
            except ValueError as e:
                raise ValueError(f"Batch index {idx}: {e}") from e

            if h.마번:
                if h.마번 in seen_mabeon:
                    raise ValueError(
                        f"Batch 내부에 중복된 마번({h.마번!r})이 포함되어 일괄 처리가 불가능합니다."
                    )
                seen_mabeon.add(h.마번)

        buffer = io.StringIO()
        for h in horses:
            v_mabeon = _escape_copy_value(h.마번)
            v_mamyeong = _escape_copy_value(h.마명)
            v_majong = _escape_copy_value(h.마종)
            v_pumjong = _escape_copy_value(h.품종코드)
            v_sangtae = _escape_copy_value(h.상태)
            v_ilja = _escape_copy_value(h.상태발생일자)
            v_ipsa = _escape_copy_value(h.입사일.isoformat() if h.입사일 else None)

            buffer.write(
                f"{v_mabeon}\t{v_mamyeong}\t{v_majong}\t{v_pumjong}\t{v_sangtae}\t{v_ilja}\t{v_ipsa}\n"
            )

        buffer.seek(0)

        with _get_connection() as conn:
            with conn.cursor() as cur:
                try:
                    with cur.copy(
                        "COPY horses (마번, 마명, 마종, 품종코드, 상태, 상태발생일자, 입사일) FROM STDIN"
                    ) as copy_op:
                        copy_op.write(buffer.getvalue())
                except Exception as db_err:
                    raise RuntimeError(
                        "데이터베이스 벌크 복사(COPY) 처리 중 제약조건 충돌 또는 연동 오류가 "
                        f"발생했습니다. 원인: {db_err}"
                    ) from db_err

        return len(horses)

    # ---------- 조회 ----------

    def get_by_id(self, horse_id: int) -> Optional[Horse]:
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM horses WHERE id = %s", (horse_id,))
                row = cur.fetchone()
                return _row_to_horse(row) if row else None

    def get_by_마번(self, 마번: str) -> Optional[Horse]:
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM horses WHERE 마번 = %s", (마번,))
                row = cur.fetchone()
                return _row_to_horse(row) if row else None

    def get_active_names_by_species(self, species: str) -> list[Horse]:
        if species not in HORSE_SPECIES:
            raise ValueError(f"유효하지 않은 마종입니다: {species!r}")
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT * FROM horses WHERE 마종 = %s AND 상태 = %s ORDER BY 마명",
                    (species, STATUS_NORMAL),
                )
                rows = cur.fetchall()
                return [_row_to_horse(r) for r in rows]

    def get_all_by_species(self, species: str) -> list[Horse]:
        if species not in HORSE_SPECIES:
            raise ValueError(f"유효하지 않은 마종입니다: {species!r}")
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM horses WHERE 마종 = %s ORDER BY 마명", (species,))
                rows = cur.fetchall()
                return [_row_to_horse(r) for r in rows]

    def get_all(self) -> list[Horse]:
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM horses ORDER BY 마종, 마명")
                rows = cur.fetchall()
                return [_row_to_horse(r) for r in rows]

    def get_all_with_entrustment_dates(self) -> list[tuple[Horse, date | None]]:
        """전체 말과 위수탁 계약 입사일을 함께 조회한다."""
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT h.*, e.farm_in_date
                    FROM horses AS h
                    LEFT JOIN entrustment AS e
                      ON e.horse_id = h.마번
                    ORDER BY h.마종, h.마명
                    """
                )
                rows = cur.fetchall()

        return [
            (_row_to_horse(row), row["farm_in_date"])
            for row in rows
        ]

    def count_active_by_species(self) -> dict[str, int]:
        counts = {species: 0 for species in HORSE_SPECIES}
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT 마종, COUNT(*) AS cnt FROM horses WHERE 상태 = %s GROUP BY 마종",
                    (STATUS_NORMAL,),
                )
                rows = cur.fetchall()
                for r in rows:
                    counts[r["마종"]] = r["cnt"]
        return counts

    def exists_by_마명_or_마번(self, 마명: str, 마번: Optional[str]) -> bool:
        """
        동명이마(같은 마명)를 허용하지 않는다 — 마명이 이미 있으면 무조건 중복으로 본다.
        추가로 마번이 주어졌다면, 마번이 일치하는 경우도 중복으로 잡는다
        (서로 다른 마명이지만 등록번호가 같은, 데이터 오류에 가까운 케이스 방지).
        """
        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                if 마번:
                    cur.execute(
                        "SELECT 1 FROM horses WHERE 마명 = %s OR 마번 = %s LIMIT 1",
                        (마명, 마번),
                    )
                else:
                    cur.execute(
                        "SELECT 1 FROM horses WHERE 마명 = %s LIMIT 1",
                        (마명,),
                    )
                return cur.fetchone() is not None

    # ---------- 갱신 ----------

    def update_status_bulk(
        self, horse_ids: list[int], 상태: str, 상태발생일자: Optional[str]
    ) -> int:
        if not horse_ids:
            return 0
        상태 = normalize_status(상태)
        if 상태 == STATUS_NORMAL:
            상태발생일자 = None
        elif not 상태발생일자:
            raise ValueError("정상이 아닌 상태는 상태발생일자가 반드시 필요합니다.")
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE horses
                    SET 상태 = %s, 상태발생일자 = %s
                    WHERE id = ANY(%s)
                    """,
                    (상태, 상태발생일자, horse_ids),
                )
                return cur.rowcount

    def update_price_info(
        self,
        horse_id: int,
        도입가: int | None,
        보험가입금액: int | None,
        보험료: int | None,
    ) -> None:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE horses SET 도입가 = %s, 보험가입금액 = %s, 보험료 = %s "
                "WHERE id = %s",
                (도입가, 보험가입금액, 보험료, horse_id),
            )

    def update_entry_date_bulk(self, horse_ids: list[int], 입사일) -> int:
        """
        선택한 말들의 입사일을 일괄 수정한다.
        None/빈 값이면 비운다(기준일과 무관하게 보유로 판정).
        위수탁마는 위탁 계약의 입사일을 쓰므로 대상에서 제외한다.
        """
        if not horse_ids:
            return 0
        value = normalize_entry_date(입사일)
        validate_entry_date(value)
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE horses
                    SET 입사일 = %s
                    WHERE id = ANY(%s) AND 마종 <> '위수탁마'
                    """,
                    (value, horse_ids),
                )
                return cur.rowcount

    def update_species_bulk(self, horse_ids: list[int], 마종: str) -> int:
        """
        선택한 말들의 마종(용도)을 일괄 변경한다.

        규칙:
        - 도착 마종은 TRANSFER_TARGET_SPECIES만 허용 (위수탁마로 변경 불가)
        - 출발 마종은 TRANSFERABLE_SPECIES만 허용 (위수탁마는 변경 대상에서 제외)
        - 씨수말 ↔ 다른 마종 복귀·전환 모두 허용
        """
        if not horse_ids:
            return 0
        if 마종 not in TRANSFER_TARGET_SPECIES:
            raise ValueError(
                f"용도변경할 수 없는 마종입니다: {마종!r} "
                f"(허용: {', '.join(TRANSFER_TARGET_SPECIES)})"
            )

        with _get_connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT id, 마종 FROM horses WHERE id = ANY(%s)",
                    (horse_ids,),
                )
                rows = cur.fetchall()
                if len(rows) != len(set(horse_ids)):
                    raise ValueError("존재하지 않는 보유마가 포함되어 있습니다.")

                for row in rows:
                    current = row["마종"]
                    if current not in TRANSFERABLE_SPECIES:
                        raise ValueError(
                            f"마종 '{current}'인 말은 용도변경할 수 없습니다."
                        )
                    if current == 마종:
                        raise ValueError(
                            f"이미 '{마종}'인 말이 포함되어 있습니다."
                        )

                cur.execute(
                    """
                    UPDATE horses
                    SET 마종 = %s
                    WHERE id = ANY(%s)
                    """,
                    (마종, horse_ids),
                )
                return cur.rowcount

    def update_duty_part_bulk(self, horse_ids: list[int], 관리파트: str) -> int:
        if not horse_ids:
            return 0
        if 관리파트 not in HORSE_DUTY_PARTS:
            raise ValueError(
                f"유효하지 않은 관리파트입니다: {관리파트!r} "
                f"(허용: {', '.join(HORSE_DUTY_PARTS)})"
            )
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE horses SET 관리파트 = %s WHERE id = ANY(%s)",
                    (관리파트, horse_ids),
                )
                return cur.rowcount

    def update_breed_code(self, horse_id: int, 품종코드: str) -> int:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE horses SET 품종코드 = %s WHERE id = %s",
                    (품종코드, horse_id),
                )
                return cur.rowcount

    def update_profile(
        self,
        horse_id: int,
        *,
        출생일: Optional[date] = None,
        성별: Optional[str] = None,
        부마명: Optional[str] = None,
        모마명: Optional[str] = None,
        scraped_at: Optional[datetime] = None,
    ) -> int:
        """명단출력용 개체 프로필을 캐시한다. profile_scraped_at을 갱신한다."""
        when = scraped_at or datetime.now().astimezone()
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE horses
                    SET 출생일 = %s,
                        성별 = %s,
                        부마명 = %s,
                        모마명 = %s,
                        profile_scraped_at = %s
                    WHERE id = %s
                    """,
                    (출생일, 성별, 부마명, 모마명, when, horse_id),
                )
                return cur.rowcount

    # ---------- 삭제 ----------

    def delete_by_마번(self, 마번: str) -> int:
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM horses WHERE 마번 = %s", (마번,))
                return cur.rowcount

    def count_linked_records(self, horse_ids: list[int]) -> dict[str, int]:
        result = {table: 0 for table in LINKED_TABLE_LABELS}
        if not horse_ids:
            return result
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 마번 FROM horses WHERE id = ANY(%s) AND 마번 IS NOT NULL",
                    (horse_ids,),
                )
                mabeons = [r[0] for r in cur.fetchall()]
                if not mabeons:
                    return result
                for table in LINKED_TABLE_LABELS:
                    cur.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE horse_id = ANY(%s)",
                        (mabeons,),
                    )
                    result[table] = cur.fetchone()[0]
        return result

    def delete_bulk(self, horse_ids: list[int]) -> int:
        if not horse_ids:
            return 0
        linked = self.count_linked_records(horse_ids)
        if any(linked.values()):
            detail = ", ".join(
                f"{LINKED_TABLE_LABELS[t]} {n}건" for t, n in linked.items() if n
            )
            raise ValueError(f"연관 기록이 있어 삭제할 수 없습니다: {detail}")
        with _get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM horses WHERE id = ANY(%s)", (horse_ids,))
                return cur.rowcount
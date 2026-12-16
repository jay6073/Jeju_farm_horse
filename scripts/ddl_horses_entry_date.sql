-- horses 목장 입사일(보유 시작일) 컬럼 추가.
-- 위수탁마를 제외한 모든 마종의 보유현황 판정에 쓴다:
--   기준일 < 입사일 이면 기준일 시점엔 아직 보유하지 않은 것으로 본다 (입사 당일부터 보유).
-- 위수탁마는 entrustment.farm_in_date를 기준으로 한다.
-- NULL이면 기준일과 무관하게 보유로 본다 (기존 데이터 호환).
-- 앱 시작 시 repository.horse_repository.init_db()가 같은 문을 실행하므로 수동 적용은 선택이다.
ALTER TABLE horses
    ADD COLUMN IF NOT EXISTS 입사일 DATE;

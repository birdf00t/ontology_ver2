"""커넥터 공통 헬퍼: 접속 정보 검증 + 쿼리 결과 포맷팅 (oracle.py가 씀)."""
import os


def require_env(name: str) -> str:
    """환경변수가 없거나 빈 문자열이면 바로 에러를 내고 멈춘다 (.env에 값을 채워야 통과)."""
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"환경변수 {name}가 비어 있습니다. .env에 값을 채워주세요.")
    return value


def format_result(cols, rows) -> str:
    """쿼리 결과(컬럼명, 행 목록)를 탭으로 구분된 문자열로 만든다."""
    return "\t".join(cols) + "\n" + "\n".join("\t".join(map(str, r)) for r in rows)

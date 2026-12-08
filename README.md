uv sync

data 폴더 : Db 변환, 데이터 정제

src/ontlogy_ver2/connector : DB 커넥터, LLM 객체 생성 
src/ontlogy_ver2/gen ontology : 온톨로지 생성 저장 파이프라인

오라클 12 이상 사용

Oracle 스키마 조회는 기본적으로 접속 계정의 테이블을 대상으로 합니다. 생성 설정의
`oracle_owner`와 `tables`로 조회 범위를 지정할 수 있습니다. SQLite에서 이관한 DB의
원본 테이블 목록을 사용하려면 `sqlite`에 파일 경로를 지정합니다.

조회 계정은 `.env`의 `ORACLE_USER` 및 `ORACLE_PASSWORD`로 설정합니다. RDF 등록에
다른 계정을 사용하려면 `ORACLE_RDF_USER` 및 `ORACLE_RDF_PASSWORD`를 지정합니다.
RDF View 등록 계정에는 R2RML이 참조하는 원본 테이블의 조회 권한이 필요합니다.

`r2rml: all`을 쓰려면 `uv sync --extra r2rml-validation`을 실행합니다. 매핑 보고서와
검증 보고서는 R2RML 파일 옆에 저장됩니다.

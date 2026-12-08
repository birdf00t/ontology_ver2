# Oracle 통합 수정 내역

| 수정 위치 | 문제점 | 수정 내용 |
|---|---|---|
| [`connector/oracle.py`](src/ontology_ver2/connector/oracle.py) · 연결 설정 | import 시 `ORACLE_*` 미설정으로 오류 발생. 조회와 RDF 등록에 같은 자격증명 사용. | 접속 시점에 공통 설정 로딩. RDF 등록용 계정은 `ORACLE_RDF_USER`·`ORACLE_RDF_PASSWORD`로 별도 지정 가능. |
| [`connector/oracle.py`](src/ontology_ver2/connector/oracle.py) · `build_schema()` | SQLite 원본 파일 필수. `USER_*` 뷰 사용으로 로그인 계정의 스키마에 한정됨. 범위 밖 FK에서 `SystemExit` 발생. | `ALL_*` 뷰와 소유자·테이블 필터 사용. SQLite 파일은 선택 입력으로 전환. Oracle RDF 내부 테이블 제외. 범위 밖 FK는 경고 처리하고, 잘못된 입력은 일반 예외로 반환. |
| [`connector/oracle.py`](src/ontology_ver2/connector/oracle.py) · 읽기 전용 트랜잭션 | 기존 설계 설명의 ‘한 문장씩 실행’ 근거가 부정확함. 커서에 타임아웃을 설정함. | 여러 스키마 쿼리를 중간 커밋·롤백 없이 동일한 읽기 전용 트랜잭션에서 실행한다는 점 명시. `Connection.call_timeout` 적용. |
| [`connector/oracle.py`](src/ontology_ver2/connector/oracle.py) · `NUMBER` / FK | 스케일 미지정 `NUMBER`를 정수로 판정해 소수 값이 있는 컬럼의 타입이 어긋남. 부모·자식 판정 불일치로 복합 FK 매핑 누락 가능. | `scale <= 0`은 `INTEGER`, 양수는 `DECIMAL` 적용. 미지정 컬럼은 첫 소수 값 발견 시 검사 종료. 소수 값이 없으면 정수로 판정하되 참조 키 타입 반영. 타입 충돌 시 경고. 소수 값이 없는 컬럼은 전체 스캔 가능. |
| [`connector/oracle.py`](src/ontology_ver2/connector/oracle.py) · [`app.py`](src/ontology_ver2/gen%20ontology/app.py) · [`r2rml.py`](src/ontology_ver2/gen%20ontology/r2rml.py) · 타입 및 값 변환 | Oracle `DATE`의 시각 정보 누락. 시간대 포함 `TIMESTAMP` 처리 부족. 컬럼명에 따른 날짜 오판 및 `TINYINT` 불리언 매핑. | Oracle 날짜·시각은 `xsd:dateTime`으로 매핑하고 별도 TriplesMap에서 `TO_CHAR` 적용. `LOCAL TIME ZONE` 출력은 UTC로 고정. 이관된 텍스트 날짜는 값 검사 경로 유지 (외래 키만 제외하고 기본 키도 값 검사: 이력 테이블의 시작일 PK 등). 이름 기반 날짜 추정 제거. `TINYINT`는 `xsd:integer` 적용. `INTERVAL`·`LONG`·`XMLTYPE`·`ROWID`는 문자열 계열로 명시. |
| [`r2rml.py`](src/ontology_ver2/gen%20ontology/r2rml.py) · FK 및 SQL 생성 | 단일 FK가 부모 PK를 참조한다고 가정해 `UNIQUE` 컬럼 참조 등에서 잘못된 객체 IRI 생성 가능. SQL에서 원본 소유자 누락. | 부모 전체 PK와 일치하는 FK에 현재 IRI 템플릿 적용. 미지원 FK의 사유를 보고서에 기록. 매핑 SQL과 행 수 검증 SQL에 원본 소유자 반영. |
| [`check_ontology.py`](src/ontology_ver2/gen%20ontology/check_ontology.py) · [`r2rml.py`](src/ontology_ver2/gen%20ontology/r2rml.py) · [`app.py`](src/ontology_ver2/gen%20ontology/app.py) · 검증 | `BLOB`·`TIME` 등 일부 타입의 범위 점검 누락. 생성과 점검의 조회 범위 불일치 가능. 실행 검증에서 오류 출력 후 RDF 등록이 이어질 수 있음. | 타입 허용표 보완 및 기준 없는 타입 표시. 정적 검증에 생성 시 읽은 스키마 재사용. 매핑·실행 검증 보고서 보존. `r2rml: all`에서 행 수 불일치, 타입 오류 등을 발견하면 RDF 등록 중단. |
| [`rdf.py`](src/ontology_ver2/rdf.py) · [`connector/db.py`](src/ontology_ver2/connector/db.py) · OWL 읽기 | 스크립트마다 OWL 형식 판정이 다름. 커넥터의 상대 경로가 실제 생성 위치와 다름. | RDF/XML·Turtle 공통 로더 추가. 커넥터는 생성 폴더를 먼저 조회하고 기존 `data/` 경로도 지원. |
| [`save RDF oracle.py`](src/ontology_ver2/gen%20ontology/save%20RDF%20oracle.py) · 그래프 교체 | 기존 그래프를 먼저 삭제해 새 그래프 적재 실패 시 데이터 손실 가능. | 임시 그래프에 적재·조회 검증 후 교체. RDF View는 임시 뷰끼리 이름 교환을 먼저 점검. 교환 미지원 시 기존 그래프 보존. |
| [`save RDF oracle.py`](src/ontology_ver2/gen%20ontology/save%20RDF%20oracle.py) · 긴 리터럴 | 직렬화된 리터럴이 4,000바이트를 넘으면 기존 INSERT 경로에서 적재 실패 가능. | 4,000 UTF-8 바이트 초과 리터럴은 PL/SQL `CLOB` 변수와 `SDO_RDF_TRIPLE_S` 생성자로 적재. |
| [`pyproject.toml`](pyproject.toml) · [`uv.lock`](uv.lock) · 의존성 | `PyYAML` 직접 의존성 누락. `r2rml: all`에 필요한 `morph-kgc`·`SQLAlchemy` 누락. | `PyYAML` 직접 선언. `morph-kgc`·`SQLAlchemy`를 `r2rml-validation` 선택 의존성으로 추가. 잠금 파일 갱신. |
| [`.env.example`](.env.example) · [`works_cycles.yaml`](src/ontology_ver2/gen%20ontology/config/works_cycles.yaml) · [`README.md`](README.md) · 설정 예시 | 조회 범위, RDF 등록 계정, 선택 의존성 사용법 부족. | 소유자·테이블·SQLite 옵션, RDF 등록 계정, 실행 검증 설치 방법 추가. |

## 검증 상태

- 확인 완료 — Python 문법 및 `uv.lock` 일치 검사, Oracle 23ai 날짜·시간대 변환 SQL 실행, OWL 파싱 및 R2RML 생성 검사.
- 모의 검증 — 빈 자식 테이블의 FK 타입 판정, 긴 리터럴의 CLOB 경로, RDF View 이름 교환 실패 시 기존 그래프 보존.
- 실증 필요 — Oracle 23ai에서 실제 RDF View 교체 및 morph-kgc를 포함한 `r2rml: all` 전체 실행.

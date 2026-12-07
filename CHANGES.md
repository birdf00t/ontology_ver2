# RIGOR_edit 변경 사항: 복합 외래키 지원, 파서 교체, 버그 수정

수정한 파일: `app.py`, `r2rml.py`, `check_ontology.py`, `config/db_to_schema.py` 
코드 안의 수정 위치에는 `[CHANGED composite FK]`, `[CHANGED FK name collision]`, `[CHANGED parser]`, `[CHANGED]` 주석 추가

---

## 1. 복합 외래키 지원

기본 원칙: 기존 단일 FK 처리 경로를 건드리지 않고, 복합 FK는 별도 경로로 추가
-> 복합 FK가 없는 DB(movie_3, synthea)의 결과는 수정 전과 바이트 단위로 같음

| 파일 | 내용 |
|---|---|
| `config/db_to_schema.py` | PG 카탈로그에서 여러 컬럼으로 된 FK를 별도 키 `composite_foreign_keys`에 기록함(컬럼, 참조 테이블과 컬럼, on_update/on_delete). `--skip-composite-fk` 옵션 사용 시 기존처럼 건너뜀. 복합 FK 구성 컬럼은 값 기반 날짜 타입 추론 대상에서 제외함 |
| `app.py` 데이터 모델 | `CompositeForeignKey` 데이터클래스 신설, `Table.composite_foreign_keys`(기본값 빈 리스트) 추가 |
| `app.py` Direct Mapping | 복합 FK 1개당 ObjectProperty 1개 생성. 구성 컬럼은 기존 규칙(데이터 속성 또는 단일 FK)을 그대로 따름. provenance는 `.../provenance/<table>/__fk__c1+c2` 형식. 구성 컬럼이 모두 NOT NULL일 때만 존재 제약(`some`) 부여 |
| `app.py` 프롬프트와 순회 | FK 설명에 복합 FK 문장과 "구성 컬럼 하나만으로 ObjectProperty 생성 금지" 규칙 추가. 테이블 순회 순서, 검색 질의, 정리된 스키마 JSON, `tables` 부분집합 검사에 복합 FK 부모 테이블 포함 |
| `app.py` 검증 | 복합 FK의 ObjectProperty 누락 시 오류 처리. LLM이 구성 컬럼 하나로 ObjectProperty를 만들면 경고 |
| `r2rml.py` | 복합 FK 객체 IRI에 부모 테이블의 subject 템플릿 사용, 자식 컬럼은 부모 PK 순서로 재정렬. 부모 테이블 없음, 참조 컬럼과 부모 PK 불일치, 타입 불일치 시 매핑하지 않고 리포트 `composite_fk_not_mapped`에 사유 기록 |
| `check_ontology.py` | FK를 제약 조건 단위로 읽도록 변경. 복합 FK ObjectProperty 존재 여부 검사(A), 트리플 수를 구성 컬럼이 모두 NOT NULL인 행 수와 비교(B) |

## 2. 복합 외래키 관련 버그 수정

- **이름 충돌:** 복합 FK 속성 이름이 단일 FK 속성 이름, 데이터 속성 이름과 겹치지 않도록 처리함. 겹치면 `_by_<cols>`, 그래도 겹치면 숫자 접미사 부여. 같은 제약이 중복 선언된 경우 한 번만 처리함
- **설명 문장 오류:** 자동 설명에 "The member columns remain data properties"가 항상 들어갔음. TPC-H `lineitem(l_partkey, l_suppkey)`처럼 구성 컬럼이 각각 단일 FK인 경우 사실과 다름. 구성 컬럼의 단일 FK 여부에 따라 문장을 달리 쓰도록 수정함(`composite_fk_comment`)

## 3. 그 외 코드 버그 수정

| 항목 | 문제 | 수정 |
|---|---|---|
| FK 속성 이름 충돌 (`fk_property_names`) | 한 테이블에서 같은 부모를 가리키는 FK가 둘 이상이면 이름이 같아져 속성이 합쳐짐. 예: works_cycles `CurrencyRate`의 From/ToCurrencyCode | 이름이 겹칠 때만 `_by_<col>`, 그래도 겹치면 `_to_<parent>` 부여. 겹치지 않으면 기존 이름 유지 |
| Manchester 파서 | `exactly 1`, `max 1` 같은 개수 제약과 여러 줄 항목을 잘못 읽어 가짜 클래스 생성. 예: `Unnamed`, `film_actor_hasActor_exactly_1_Actor`. 기존 OWL에서 movie_3 26개, synthea 8개 확인 | OntoLens `manchester.py`로 교체. 읽지 못한 부분은 지어내지 않고 버린 뒤 경고. `parse_llm_ontology()`는 래퍼로 유지해 기존 호출 코드 그대로 동작 |
| 병합 전 검사 (`inspect_delta`, 신규) | LLM이 선언하지 않은 클래스나 속성을 참조해도 그대로 병합됨 | 병합 전 검사 도입. 미선언 클래스 참조, 미선언 속성에 건 restriction, 미선언 InverseOf 대상, 항목 0개를 오류로 보고 correction_hint로 재시도. provenance 누락 시 자동 부여 후 경고 |
| 모르는 xsd 타입 | 전부 `xsd:string`으로 바뀌어 틀린 타입이 조용히 들어감 | 버리고 경고함. Range가 0개가 되어 구조 검사 오류 발생, LLM 재요청으로 이어짐 |
| ETL 컬럼 필터 | `s_`로 시작하는 컬럼을 모두 제거함. University `advisor.s_id`(PK이자 FK)와 TPC-H `supplier`의 `s_*` 컬럼 7개 전부 누락 | Access 복제 시스템 컬럼 4개(`s_ColLineage`, `s_Generation`, `s_GUID`, `s_Lineage`)만 제외. 프롬프트 규칙 3번도 같은 내용으로 수정 |
| `skos:altLabel` | 새 파서가 지원하지 않아 LLM이 붙인 동의어 유실 | 지원 annotation에 추가 |
| `r2rml.py` `--db` 선택지 | movie_3, synthea만 허용 | `university`, `tpch` 추가 |

**회귀 확인:** movie_3, synthea에서 스키마 JSON, Direct Mapping 그래프, Manchester 출력, 프롬프트 입력, 테이블 순회 순서, R2RML과 리포트 모두 수정 전과 동일함. 단, 프롬프트 규칙 3번 문장은 변경됨

## 4. 추가로 쓴 데이터와 실행 결과

데이터는 모두 로컬 PostgreSQL에 있음. 설정 파일은 `config/<db>/`에 있으며, 스키마 JSON은 `.gitignore`의 `*.json` 규칙으로 git 추적 대상이 아님. 재생성 시 `db_to_schema.py <db>` 실행 필요

| DB | 출처 | 규모 | 복합 FK |
|---|---|---|---|
| `works_cycles` | BIRD train (SQLite → PG) | 65 테이블, 719,435 행 | 있음 |
| `university` | Silberschatz *Database System Concepts* 예제 DB (largeRelations) | 11 테이블 | 3개: section→classroom, teaches/takes→section |
| `tpch` | TPC-H SF 0.01, DuckDB `tpch` 확장으로 생성. FK는 직접 추가 | 8 테이블, 86,805 행 | 1개: lineitem(l_partkey, l_suppkey)→partsupp. 구성 컬럼이 각각 단일 FK이기도 함 |

**works_cycles** (Direct Mapping만, LLM 미실행)
- 복합 FK 트리플 121,317개, 끊긴 링크 0건
- FK 이름 충돌 수정 속성의 개수가 DB와 일치함. 예: `CurrencyRate_hasCurrency_by_From/ToCurrencyCode` 각 13,532개

**university** (LLM 포함, `claude-opus-5-5`)
- `r2rml validate`: 트리플 259,490개. 행 수와 인스턴스 수 일치, 끊긴 링크·타입 오류·도메인 위반 0건
- 속성 49개 모두 트리플 수가 DB 값 개수와 일치
- `check_ontology` A: 누락 없음
- 결과 파일: `data/university.owl`, `data/university.r2rml`. ETL 필터 수정 후, altLabel 지원 이전에 생성한 버전

**tpch** (LLM 포함, `claude-opus-5-5`)
- `r2rml validate`: 트리플 1,315,595개. 행 수와 인스턴스 수 일치, 끊긴 링크·타입 오류·도메인 위반 0건
- 속성 62개 모두 트리플 수가 DB 값 개수와 일치
- `check_ontology` A: 누락 없음
- 복합 FK 속성과 단일 FK 속성 2개가 이름 충돌 없이 각각 생성됨. 설명 문장도 정상 출력
- LLM이 작성한 코드값 설명(returnflag, linestatus, orderstatus)이 실제 DB 값과 일치
- 결과 파일: `data/tpch.owl`, `data/tpch.r2rml`

두 DB 모두 전 테이블 첫 시도 통과, 재시도 없음

## 5. 미해결

- **중복 restriction:** University 185개 중 80개, TPC-H 252개 중 122개가 중복. 병합 시 중복 제거를 하지 않아 발생함. OntoLens의 dedup은 이식하지 않음. 중첩 BNode를 비교하지 않아 서로 다른 restriction을 같은 것으로 판단할 위험이 있기 때문
- **label 2개:** 대부분의 엔티티에 Direct Mapping label과 LLM label이 함께 남음
- **SubClassOf 없음:** LLM이 하위 클래스 관계를 하나도 추가하지 않음
- **`course_hasPrerequisite` 매핑 없음:** LLM이 테이블 단위 provenance로 만든 속성이라 R2RML 매핑이 없고, 질의 시 데이터가 나오지 않음(University)
- **altLabel 실제 결과 미확인:** 단위 테스트만 수행함. 재생성한 TPC-H에서는 LLM이 altLabel을 쓰지 않음
- **Ontop 개수 검증 미실행:** `tools/ontop-cli-5.5.0`과 JDBC jar가 없어 `check_ontology` B 실행 불가. morph-kgc 결과로 개수 비교를 대신함
- **OntoLens 개선 중 미이식 항목:** Judge 응답의 "- none"을 문제로 세는 버그, 토큰 사용량 기록과 스트리밍, AuthenticationError 재시도, 테이블마다 core 전체를 다시 임베딩하는 문제
- **기존 OWL의 가짜 클래스:** `data/movie_3.owl`, `data/synthea.owl`은 예전 파서로 생성되어 가짜 클래스가 그대로 남아 있음. LLM 재생성 필요
- **스키마 JSON 미추적:** 설정 폴더의 스키마 JSON이 git에 없어 다른 환경에서는 `db_to_schema.py` 선행 실행 필요

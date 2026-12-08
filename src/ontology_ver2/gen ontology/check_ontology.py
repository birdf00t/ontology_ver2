"""RIGOR 결과 점검: DB 의 모든 테이블·컬럼·FK 가 OWL 에 들어갔는지, R2RML 에 OWL 의 모든 요소가 매핑돼 있는지 본다.

  uv run python "src/ontology_ver2/gen ontology/check_ontology.py" --db works_cycles
  (기본으로 이 폴더의 <db>.owl / <db>.r2rml 을 읽는다. --owl / --r2rml 로 다른 파일 지정 가능)
  또는 app.py 의 yaml 설정에 check: true 를 주면 app.py 가 R2RML 생성 뒤에 main(db, owl, r2rml) 로 부른다.

A. OWL 포함 여부 (Oracle 에 직접 붙어 읽은 스키마가 기준 - connector.oracle.build_schema(), JSON 파일 없음)
   - 테이블마다 클래스가 있는가 (prov:wasDerivedFrom = .../provenance/<테이블>)
   - FK 가 아닌 컬럼마다 데이터 속성, FK 컬럼마다 객체 속성이 있는가 (prov = .../<테이블>/<컬럼>)
   - 속성의 도메인이 그 테이블의 클래스인가, 범위 자료형이 DB 컬럼 타입과 어긋나지 않는가
B. R2RML 정적 점검 (DB에 붙지 않음)
   - OWL 의 클래스·속성이 매핑에 모두 있는가
   [CHANGED composite FK] 복합 FK 의 컬럼은 데이터 속성으로 남고, 복합 FK 하나가 객체 속성 하나가 된다.

"클래스 인스턴스 수 == 테이블 행 수" 같은 실제 트리플 개수 비교는 하지 않는다 (정적 점검만). 매핑이 실제 테이블에서
도는지는 "save RDF oracle.py" 가 Oracle 에 가상 그래프로 등록할 때 Oracle 이 직접 확인한다.
"""
import argparse
import sys
from pathlib import Path
from urllib.parse import quote, unquote

from rdflib import Graph, OWL, RDF, RDFS, URIRef
from rdflib.namespace import PROV

from ontology_ver2.connector.oracle import build_schema
from ontology_ver2.rdf import load_graph

HERE = Path(__file__).resolve().parent
RR = "http://www.w3.org/ns/r2rml#"
OK_XSD = {   # RIGOR 스키마 타입(connector.oracle.build_schema 가 쓰는 이름) → 허용하는 xsd 범위
    "INTEGER": {"integer", "int", "long", "short", "decimal"}, "BIGINT": {"integer", "int", "long", "decimal"},
    "SMALLINT": {"integer", "int", "short", "decimal"},
    "DECIMAL": {"decimal", "double", "float"}, "FLOAT": {"float", "double", "decimal"},
    "DOUBLE": {"double", "float", "decimal"},
    "TEXT": {"string", "date", "dateTime"}, "VARCHAR": {"string", "date", "dateTime"},
    "CHAR": {"string"}, "DATE": {"date"}, "BOOLEAN": {"boolean"},
    "TIMESTAMP": {"dateTime"}, "ORACLE_DATE": {"dateTime"},
    "TIMESTAMP WITH TIME ZONE": {"dateTime"}, "TIMESTAMP WITH LOCAL TIME ZONE": {"dateTime"},
    "TIME": {"time"}, "BLOB": {"base64Binary"},
}


def db_meta(raw: dict):
    """Oracle 에 직접 붙어 컬럼 타입·FK·복합 FK 를 읽는다 (connector.oracle.build_schema, JSON 파일 없음)."""
    cols, fks, cfks = {}, [], []
    for t, tb in raw.items():
        cols[t] = {c: v["type"] for c, v in tb["columns"].items()}
        for fk in tb.get("foreign_keys", []):
            fks.append((t, fk["column"], fk["references_table"]))
        for cfk in tb.get("composite_foreign_keys", []):
            cfks.append((t, tuple(cfk["columns"]), cfk["references_table"]))
    return cols, fks, cfks


def cfk_key(fcols):
    """prov_of() 가 돌려주는 복합 FK provenance 조각 (app.composite_fk_provenance 와 같은 규칙)"""
    return unquote("__fk__" + "+".join(quote(c, safe="") for c in fcols))


def prov_of(g, e):
    out = []
    for o in g.objects(e, PROV.wasDerivedFrom):
        if "/provenance/" in str(o):
            out.append(tuple(unquote(x) for x in str(o).split("/provenance/", 1)[1].split("/")))
    return out


def main(db: str, owl: Path | None = None, r2rml: Path | None = None, *, raw: dict | None = None) -> list[str]:
    """점검하고 발견한 문제 목록을 돌려준다 (app.py가 'check: true' 설정일 때 이 함수를 직접 불러 쓴다).
    owl / r2rml 을 안 주면 이 폴더의 <db>.owl / <db>.r2rml."""
    owl = Path(owl) if owl else HERE / f"{db}.owl"
    r2rml_path = Path(r2rml) if r2rml else HERE / f"{db}.r2rml"
    cols, fks, cfks = db_meta(raw if raw is not None else build_schema(db))
    g = load_graph(owl)
    fk_cols = {(t, c) for t, c, _ in fks}
    problems, notes = [], []
    iri = lambda e: str(e).split("#")[-1]

    classes = {e: prov_of(g, e) for e in g.subjects(RDF.type, OWL.Class) if str(e).startswith("http")}
    dprops = {e: prov_of(g, e) for e in g.subjects(RDF.type, OWL.DatatypeProperty)}
    oprops = {e: prov_of(g, e) for e in g.subjects(RDF.type, OWL.ObjectProperty)}
    table_class = {p[0][0]: e for e, p in classes.items() if len(p) == 1 and len(p[0]) == 1 and p[0][0] in cols}

    # ---------------- A. OWL 포함 여부
    n_cols = sum(len(c) for c in cols.values())
    miss_t = [t for t in cols if t not in table_class]
    miss_c = []
    for t, cs in cols.items():
        for c, dt in cs.items():
            kind = oprops if (t, c) in fk_cols else dprops
            hit = [e for e, p in kind.items() if (t, c) in {x[:2] for x in p if len(x) == 2}]
            if not hit:
                miss_c.append(f"{t}.{c} ({'FK→객체 속성' if (t, c) in fk_cols else '데이터 속성'})")
                continue
            if (t, c) not in fk_cols:       # 도메인·범위 점검
                for e in hit:
                    dom = [d for d in g.objects(e, RDFS.domain)]
                    if table_class.get(t) not in dom:
                        problems.append(f"도메인 불일치: {iri(e)} 의 도메인이 {t} 클래스가 아님 {[iri(d) for d in dom]}")
                    rng = {iri(r) for r in g.objects(e, RDFS.range)}
                    allowed = OK_XSD.get(dt)
                    if allowed is None:
                        notes.append(f"검사 기준 없음: {t}.{c} DB 타입 {dt}")
                    elif not rng or not rng <= allowed:
                        problems.append(f"범위 불일치: {t}.{c} DB 타입 {dt} ↔ 온톨로지 {sorted(rng)}")
    # [CHANGED composite FK] 복합 FK 마다 객체 속성 하나 (prov = (<테이블>, __fk__<컬럼>+<컬럼>))
    cfk_prov = {(t, cfk_key(fc)): (t, fc, rt) for t, fc, rt in cfks}
    for (t, k), (_, fc, rt) in cfk_prov.items():
        if not [e for e, p in oprops.items() if (t, k) in {x[:2] for x in p if len(x) == 2}]:
            miss_c.append(f"{t}{list(fc)} (복합 FK→객체 속성)")
    print(f"[A] OWL 포함 여부 ({db}): 테이블 {len(cols)}개, 컬럼 {n_cols}개, FK {len(fks)}개"
          + (f", 복합 FK {len(cfks)}개" if cfks else ""))
    print(f"    클래스 {len(classes)}개, 데이터 속성 {len(dprops)}개, 객체 속성 {len(oprops)}개")
    print(f"    테이블→클래스 빠짐: {miss_t or '없음'}")
    print(f"    컬럼→속성 빠짐: {miss_c or '없음'}")
    problems += [f"OWL 에 테이블 없음: {t}" for t in miss_t] + [f"OWL 에 컬럼 없음: {c}" for c in miss_c]
    extra = [iri(e) for e, p in {**dprops, **oprops}.items()
             if not any(len(x) == 2 and ((x[0], x[1]) in {(t, c) for t, cs in cols.items() for c in cs} or (x[0], x[1]) in cfk_prov)
                        for x in p)]
    print(f"    DB 컬럼에서 직접 나오지 않은 속성(LLM 이 추가): {extra or '없음'}")
    extra_cls = [iri(e) for e in classes if e not in table_class.values()]
    print(f"    테이블이 아닌 클래스(LLM 이 추가): {extra_cls or '없음'}")
    for n in notes[:10]:
        print("    참고:", n)

    # ---------------- B. R2RML 정적 점검 (매핑에 있는지만 - 실제 트리플 개수는 비교하지 않음, 위 docstring 참고)
    if not r2rml_path.exists():
        print(f"\n[B] R2RML 없음 ({r2rml_path}): 건너뜀")
    else:
        m = Graph()
        m.parse(r2rml_path, format="turtle")
        mapped = {o for o in m.objects(None, URIRef(RR + "predicate"))} | {o for o in m.objects(None, URIRef(RR + "class"))}
        unmapped = [iri(e) for e in list(classes) + list(dprops) + list(oprops) if e not in mapped]
        print(f"\n[B] R2RML ({r2rml_path.name}): TriplesMap {len(list(m.subjects(RDF.type, URIRef(RR + 'TriplesMap'))))}개")
        print(f"    매핑에 없는 OWL 요소: {unmapped or '없음'}")
        problems += [f"R2RML 에 없음: {u}" for u in unmapped]

    print("\n" + ("문제 없음" if not problems else f"문제 {len(problems)}건"))
    return problems


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="RIGOR 결과(OWL / R2RML) 커버리지 점검")
    ap.add_argument("--db", required=True, help="예: works_cycles")
    ap.add_argument("--owl", type=Path, help="기본: 이 폴더의 <db>.owl")
    ap.add_argument("--r2rml", type=Path, help="기본: 이 폴더의 <db>.r2rml")
    ap.add_argument("--service")
    ap.add_argument("--owner")
    ap.add_argument("--tables", nargs="+")
    ap.add_argument("--sqlite")
    a = ap.parse_args()
    raw = build_schema(a.db, service=a.service, owner=a.owner, tables=a.tables, sqlite_path=a.sqlite)
    sys.exit(1 if main(a.db, a.owl, a.r2rml, raw=raw) else 0)

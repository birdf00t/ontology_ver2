"""
<db>.owl (TBox) 와 <db>.r2rml (R2RML 매핑) 을 오라클 네이티브 RDF 그래프로 적재한다.

app.py 가 파이프라인 마지막(OWL·R2RML 생성 → check_ontology 점검 다음)에 load() 를 부른다. 단독으로도 실행 가능:
    uv run python "save RDF oracle.py" --db works_cycles

하는 일 (3단계):
  1. RDF 네트워크가 없으면 생성                  - SEM_APIS.CREATE_RDF_NETWORK
  2. <db>.owl 을 파싱해서 진짜 트리플로 저장     - SEM_APIS.CREATE_RDF_GRAPH + INSERT (SDO_RDF_TRIPLE_S)
     그래프 이름: <db>_onto  (TBox 라서 몇 천 ~ 몇 만 트리플 수준)
  3. <db>.r2rml 을 가상 그래프(RDF View)로 등록  - SEM_APIS.CREATE_RDFVIEW_GRAPH
     그래프 이름: <db>_graph (원본 테이블을 그대로 SPARQL 로 조회 - 데이터 복제 없음, 테이블이 바뀌면 바로 반영)

다시 실행하면: 두 그래프가 이미 있으면 지우고 새로 적재한다 (OWL 의 blank node 는 파싱할 때마다 새 이름이라, 이어서
INSERT 하면 같은 구조가 중복된다). 3단계가 실패하면 반쯤 만들어진 가상 그래프를 지운다 (남겨 두면 다음 실행에서
"이미 있음" 으로 보여 조회만 깨진다).

주의:
  - connector.oracle.connect() 는 읽기 전용이라 여기서는 쓰지 않고, 같은 .env 의 ORACLE_* 로 쓰기 가능한 커넥션을 연다.
  - Oracle 23ai / 26ai 의 API 이름(CREATE_RDF_GRAPH 등)을 쓴다. 19c / 21c 는 CREATE_SEM_MODEL 등 옛 이름이라 안 된다.
  - RDF 기능(MDSYS)이 있는 이미지가 필요하다: gvenzl/oracle-free:23-full (-slim 에는 없음).

조회 예시 (SQL 안에서 SPARQL):
    SELECT * FROM TABLE(SEM_MATCH('SELECT ?p ?o WHERE { ?s ?p ?o } LIMIT 10',
        SEM_MODELS('works_cycles_graph'), NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'SYSTEM', 'RDFNET'));
"""
import argparse
import sys
from pathlib import Path

import oracledb
from rdflib import BNode, Graph, Literal, URIRef

from ontology_ver2.connector.oracle import (
    ORACLE_HOST, ORACLE_PASSWORD, ORACLE_PORT, ORACLE_SERVICE, ORACLE_USER,
)

HERE = Path(__file__).resolve().parent
DEFAULT_NETWORK = "RDFNET"
DEFAULT_TABLESPACE = "USERS"


def connect_rw(service: str | None = None):
    """connector.oracle.connect() 는 읽기 전용이라, 같은 자격증명으로 쓰기 가능한 커넥션을 새로 연다."""
    dsn = oracledb.makedsn(ORACLE_HOST, ORACLE_PORT, service_name=service or ORACLE_SERVICE)
    return oracledb.connect(user=ORACLE_USER, password=ORACLE_PASSWORD, dsn=dsn)


def term_to_text(term) -> str:
    """rdflib term -> SDO_RDF_TRIPLE_S 가 기대하는 텍스트 표현 (<uri>, _:bnode, "literal")."""
    if isinstance(term, URIRef):
        return f"<{term}>"
    if isinstance(term, BNode):
        return f"_:{term}"
    if isinstance(term, Literal):
        value = (str(term).replace("\\", "\\\\").replace('"', '\\"')
                 .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
        if term.datatype:
            return f'"{value}"^^<{term.datatype}>'
        if term.language:
            return f'"{value}"@{term.language}'
        return f'"{value}"'
    raise TypeError(f"알 수 없는 RDF term: {term!r}")


# ---------------------------------------------------------------- 존재 확인 (오류 메시지 대신 사전으로 확인)

def network_exists(cur, owner: str, net: str) -> bool:
    cur.execute("SELECT COUNT(*) FROM all_tables WHERE owner = :o AND table_name = :t",
                o=owner, t=f"{net}#RDF_MODEL$_TBL")
    return cur.fetchone()[0] > 0


def graph_exists(cur, owner: str, net: str, graph: str) -> bool:
    """그래프마다 <NET>#RDFM_<GRAPH> 뷰가 생긴다 (일반 그래프, 가상 그래프 모두)."""
    cur.execute("SELECT COUNT(*) FROM all_views WHERE owner = :o AND view_name = :v",
                o=owner, v=f"{net}#RDFM_{graph.upper()}")
    return cur.fetchone()[0] > 0


def is_rdfview(cur, owner: str, net: str, graph: str) -> bool:
    """가상 그래프(RDF View)는 <NET>#SEMM_<GRAPH> 뷰가 따로 있다."""
    cur.execute("SELECT COUNT(*) FROM all_views WHERE owner = :o AND view_name = :v",
                o=owner, v=f"{net}#SEMM_{graph.upper()}")
    return cur.fetchone()[0] > 0


def drop_graph(cur, owner: str, net: str, graph: str) -> None:
    proc = "DROP_RDFVIEW_GRAPH" if is_rdfview(cur, owner, net, graph) else "DROP_RDF_GRAPH"
    cur.execute(f"BEGIN SEM_APIS.{proc}(rdf_graph_name => :g, network_owner => :o, network_name => :n); END;",
                g=graph, o=owner, n=net)


# ---------------------------------------------------------------- 3단계

def ensure_network(cur, tablespace: str, owner: str, net: str) -> None:
    print(f"\n1. RDF 네트워크 ({owner}.{net})...")
    if network_exists(cur, owner, net):
        print("   이미 있음 (그대로 사용)")
        return
    cur.execute("BEGIN SEM_APIS.CREATE_RDF_NETWORK(tablespace_name => :ts, network_owner => :o, network_name => :n); END;",
                ts=tablespace, o=owner, n=net)
    print("   생성 완료")


def load_owl_as_triples(cur, owl_path: Path, graph: str, owner: str, net: str) -> int:
    print(f"\n2. TBox 적재: {owl_path.name} -> 그래프 '{graph}'...")
    g = Graph()
    g.parse(str(owl_path), format="xml")
    print(f"   {len(g)} triples 파싱됨")

    if graph_exists(cur, owner, net, graph):
        drop_graph(cur, owner, net, graph)
        print("   기존 그래프 삭제 (새로 적재)")
    cur.execute("BEGIN SEM_APIS.CREATE_RDF_GRAPH(rdf_graph_name => :g, table_name => NULL, column_name => NULL, "
                "network_owner => :o, network_name => :n); END;", g=graph, o=owner, n=net)

    rows = [{"g": graph, "s": term_to_text(s), "p": term_to_text(p), "o": term_to_text(o), "owner": owner, "net": net}
            for s, p, o in g]
    cur.executemany(f'INSERT INTO "{owner}"."{net}#RDFT_{graph.upper()}" VALUES '
                    "(SDO_RDF_TRIPLE_S(:g, :s, :p, :o, :owner, :net))", rows)
    print(f"   {len(rows)}개 트리플 INSERT 완료")
    return len(rows)


def create_rdf_view(cur, r2rml_path: Path, graph: str, owner: str, net: str) -> None:
    print(f"\n3. ABox 가상 그래프 등록: {r2rml_path.name} -> 그래프 '{graph}'...")
    if graph_exists(cur, owner, net, graph):
        drop_graph(cur, owner, net, graph)
        print("   기존 가상 그래프 삭제 (새로 등록)")
    cur.setinputsizes(r2rml=oracledb.DB_TYPE_CLOB)   # 매핑이 32KB 를 넘으면 VARCHAR2 바인딩으로는 안 들어간다
    try:
        cur.execute("BEGIN SEM_APIS.CREATE_RDFVIEW_GRAPH(rdf_graph_name => :g, tables => NULL, r2rml_string => :r2rml, "
                    "r2rml_string_fmt => 'TURTLE', network_owner => :o, network_name => :n); END;",
                    g=graph, r2rml=r2rml_path.read_text(encoding="utf-8"), o=owner, n=net)
    except oracledb.DatabaseError:
        if graph_exists(cur, owner, net, graph):   # 실패해도 이름만 등록된 껍데기가 남는다 - 지워 둔다
            try:
                drop_graph(cur, owner, net, graph)
                print(f"   실패 - 반쯤 만들어진 가상 그래프 '{graph}' 삭제함")
            except oracledb.DatabaseError as e2:
                print(f"   실패 - 반쯤 만들어진 가상 그래프 '{graph}' 삭제도 실패: {str(e2).splitlines()[0]}")
        raise
    print(f"   가상 그래프 '{graph}' 생성 완료 (원본 테이블을 그대로 조회, 데이터 복제 없음)")


def load(db: str, owl_path: Path, r2rml_path: Path, *, service: str | None = None,
         network_owner: str | None = None, network_name: str = DEFAULT_NETWORK,
         tablespace: str = DEFAULT_TABLESPACE) -> None:
    """app.py 가 부르는 진입점. 그래프 이름은 <db>_onto (OWL), <db>_graph (R2RML 가상 그래프)."""
    owner = (network_owner or ORACLE_USER).upper()
    net = network_name.upper()
    for p in (owl_path, r2rml_path):
        if not Path(p).exists():
            raise FileNotFoundError(f"{p} 가 없습니다. 먼저 app.py 로 생성하세요.")
    onto_graph, view_graph = f"{db}_onto", f"{db}_graph"

    con = connect_rw(service)
    try:
        with con.cursor() as cur:
            ensure_network(cur, tablespace, owner, net)
            con.commit()
            load_owl_as_triples(cur, Path(owl_path), onto_graph, owner, net)
            con.commit()
            create_rdf_view(cur, Path(r2rml_path), view_graph, owner, net)
            con.commit()
    finally:
        con.close()

    print(f"\nOracle RDF 적재 완료: {owner}.{net} / '{onto_graph}' (OWL), '{view_graph}' (R2RML 가상 그래프)")
    print(f"조회 예시: SELECT * FROM TABLE(SEM_MATCH('SELECT ?s ?p ?o WHERE {{ ?s ?p ?o }} LIMIT 10', "
          f"SEM_MODELS('{view_graph}'), NULL, NULL, NULL, NULL, NULL, NULL, NULL, '{owner}', '{net}'));")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="예: works_cycles (이 폴더의 <db>.owl / <db>.r2rml 을 읽음)")
    ap.add_argument("--service", default=None, help="오라클 서비스명 (기본: .env 의 ORACLE_SERVICE)")
    ap.add_argument("--tablespace", default=DEFAULT_TABLESPACE, help=f"RDF 네트워크용 테이블스페이스 (기본: {DEFAULT_TABLESPACE})")
    ap.add_argument("--network-owner", default=None, help="기본: .env 의 ORACLE_USER")
    ap.add_argument("--network-name", default=DEFAULT_NETWORK)
    a = ap.parse_args(argv)
    try:
        load(a.db, HERE / f"{a.db}.owl", HERE / f"{a.db}.r2rml", service=a.service,
             network_owner=a.network_owner, network_name=a.network_name, tablespace=a.tablespace)
    except FileNotFoundError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()

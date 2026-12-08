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

다시 실행할 때는 임시 그래프를 적재하고 검증한 뒤 이름을 교체한다.
RDF View 이름 교환은 임시 뷰끼리 먼저 확인하며, 실패 시 기존 그래프를 보존한다.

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
import warnings
from pathlib import Path
from uuid import uuid4

import oracledb
from rdflib import BNode, Literal, URIRef

from ontology_ver2.connector.oracle import connect, connection_settings, quote_identifier
from ontology_ver2.rdf import load_graph

HERE = Path(__file__).resolve().parent
DEFAULT_NETWORK = "RDFNET"
DEFAULT_TABLESPACE = "USERS"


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


def drop_graph(cur, owner: str, net: str, graph: str, *, view: bool) -> None:
    proc = "DROP_RDFVIEW_GRAPH" if view else "DROP_RDF_GRAPH"
    cur.execute(f"BEGIN SEM_APIS.{proc}(rdf_graph_name => :g, network_owner => :o, network_name => :n); END;",
                g=graph, o=owner, n=net)


def swap_graphs(cur, owner, net, first, second):
    cur.execute("BEGIN SEM_APIS.SWAP_NAMES(:first, :second, :owner, :net); END;",
                first=first, second=second, owner=owner, net=net)


def rename_graph(cur, owner, net, old, new):
    cur.execute("BEGIN SEM_APIS.RENAME_RDF_GRAPH(:old, :new, :owner, :net); END;",
                old=old, new=new, owner=owner, net=net)


def query_graph(cur, owner, net, graph, sparql):
    cur.execute(
        "SELECT COUNT(*) FROM TABLE(SEM_MATCH(:sparql, SEM_MODELS(:graph), "
        "NULL, NULL, NULL, NULL, NULL, NULL, NULL, :owner, :net))",
        sparql=sparql, graph=graph, owner=owner, net=net,
    )
    return cur.fetchone()[0]


def ensure_network(cur, tablespace: str, owner: str, net: str) -> None:
    print(f"\n1. RDF 네트워크 ({owner}.{net})...")
    if network_exists(cur, owner, net):
        print("   이미 있음 (그대로 사용)")
        return
    cur.execute("BEGIN SEM_APIS.CREATE_RDF_NETWORK(tablespace_name => :ts, network_owner => :o, network_name => :n); END;",
                ts=tablespace, o=owner, n=net)
    print("   생성 완료")


def load_owl_as_triples(cur, ontology, graph, owner, net):
    cur.execute("BEGIN SEM_APIS.CREATE_RDF_GRAPH(rdf_graph_name => :g, table_name => NULL, column_name => NULL, "
                "network_owner => :o, network_name => :n); END;", g=graph, o=owner, n=net)
    table = f'{quote_identifier(owner)}.{quote_identifier(f"{net}#RDFT_{graph.upper()}")}'
    short, long = [], []
    for s, p, o in ontology:
        row = {"g": graph, "s": term_to_text(s), "p": term_to_text(p), "o": term_to_text(o),
               "owner": owner, "net": net}
        (long if isinstance(o, Literal) and len(row["o"].encode("utf-8")) > 4000 else short).append(row)
    if short:
        cur.executemany(f"INSERT INTO {table} VALUES (SDO_RDF_TRIPLE_S(:g, :s, :p, :o, :owner, :net))", short)
    if long:
        with cur.connection.cursor() as clob_cursor:
            clob_cursor.setinputsizes(o=oracledb.DB_TYPE_CLOB)
            clob_cursor.executemany(
                f"DECLARE value_clob CLOB := :o; BEGIN INSERT INTO {table} VALUES "
                "(SDO_RDF_TRIPLE_S(:g, :s, :p, value_clob, :owner, :net)); END;",
                long,
            )


def create_rdf_view(cur, mapping, graph, owner, net):
    with cur.connection.cursor() as mapping_cursor:
        mapping_cursor.setinputsizes(r2rml=oracledb.DB_TYPE_CLOB)
        mapping_cursor.execute(
            "BEGIN SEM_APIS.CREATE_RDFVIEW_GRAPH(rdf_graph_name => :g, tables => NULL, r2rml_string => :r2rml, "
            "r2rml_string_fmt => 'TURTLE', network_owner => :o, network_name => :n); END;",
            g=graph, r2rml=mapping, o=owner, n=net,
        )


def load(db: str, owl_path: Path, r2rml_path: Path, *, service: str | None = None,
         network_owner: str | None = None, network_name: str = DEFAULT_NETWORK,
         tablespace: str = DEFAULT_TABLESPACE) -> None:
    owner = network_owner or connection_settings(service, write=True)["user"].upper()
    net = network_name.upper()
    ontology = load_graph(owl_path)
    mapping = Path(r2rml_path).read_text(encoding="utf-8")
    onto_graph, view_graph = f"{db}_onto", f"{db}_graph"
    staged_onto, staged_view, probe_view = (prefix + uuid4().hex[:20] for prefix in ("onto_", "view_", "probe_"))
    sample = "SELECT ?s ?p ?o WHERE { ?s ?p ?o } LIMIT 1"

    with connect(service, write=True) as con, con.cursor() as cur:
        ensure_network(cur, tablespace, owner, net)
        con.commit()
        had_onto = graph_exists(cur, owner, net, onto_graph)
        had_view = graph_exists(cur, owner, net, view_graph)
        cleanup = {staged_onto: False, staged_view: True}
        view_installed = onto_installed = False
        try:
            load_owl_as_triples(cur, ontology, staged_onto, owner, net)
            con.commit()
            count = query_graph(cur, owner, net, staged_onto, "SELECT ?s ?p ?o WHERE { ?s ?p ?o }")
            if count != len(ontology):
                raise ValueError(f"OWL 적재 검증 실패: {len(ontology)}개 중 {count}개를 조회했습니다.")

            create_rdf_view(cur, mapping, staged_view, owner, net)
            query_graph(cur, owner, net, staged_view, sample)
            if had_view:
                cleanup[probe_view] = True
                create_rdf_view(cur, mapping, probe_view, owner, net)
                try:
                    swap_graphs(cur, owner, net, staged_view, probe_view)
                    query_graph(cur, owner, net, staged_view, sample)
                    query_graph(cur, owner, net, probe_view, sample)
                except oracledb.DatabaseError as exc:
                    raise RuntimeError("이 Oracle에서 RDF View 이름 교환을 확인하지 못했습니다. 기존 그래프를 보존했습니다.") from exc
                # The staged name can contain the original RDF View after this call.
                # Keep it available for recovery if the call or compensation fails.
                cleanup.pop(staged_view)
                swap_graphs(cur, owner, net, staged_view, view_graph)
            else:
                cleanup[view_graph] = True
                create_rdf_view(cur, mapping, view_graph, owner, net)
            view_installed = True
            query_graph(cur, owner, net, view_graph, sample)

            if had_onto:
                cleanup.pop(staged_onto)
                swap_graphs(cur, owner, net, staged_onto, onto_graph)
            else:
                rename_graph(cur, owner, net, staged_onto, onto_graph)
            onto_installed = True
            con.commit()
        except Exception:
            con.rollback()
            for installed, existed, staged, final, view in (
                (onto_installed, had_onto, staged_onto, onto_graph, False),
                (view_installed, had_view, staged_view, view_graph, True),
            ):
                if not installed:
                    continue
                if not existed:
                    cleanup[final] = view
                    continue
                try:
                    swap_graphs(cur, owner, net, staged, final)
                except oracledb.DatabaseError as exc:
                    warnings.warn(f"{final} 복구 실패. 복구용 그래프: {staged}: {exc}", stacklevel=2)
                else:
                    cleanup[staged] = view
            raise
        else:
            cleanup.pop(view_graph, None)
            cleanup[staged_view] = True
            cleanup[staged_onto] = False
        finally:
            for name, view in cleanup.items():
                try:
                    if graph_exists(cur, owner, net, name):
                        drop_graph(cur, owner, net, name, view=view)
                except oracledb.DatabaseError as exc:
                    warnings.warn(f"임시 그래프 정리 실패: {name}: {exc}", stacklevel=2)

    print(f"Oracle RDF 적재 완료: {owner}.{net} / '{onto_graph}' (OWL), '{view_graph}' (R2RML)")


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

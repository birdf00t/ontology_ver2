import os
from pathlib import Path

from dotenv import load_dotenv
from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import OWL, PROV, RDF, RDFS, XSD

from ontology_ver2.connector.oracle import DATA_DIR, run_sql as oracle_run_sql
from ontology_ver2.rdf import load_graph

load_dotenv()  # .env 의 DB_NAME (없으면 아래 기본값)

DB_NAME = os.getenv("DB_NAME", "works_cycles")  # 평가할 DB 이름 (Oracle 스키마의 테이블 묶음, 예: works_cycles)

ONTOLOGY_DIR = Path(__file__).resolve().parents[1] / "gen ontology"
MAX_ROWS = 50
TIMEOUT_SEC = 120

# RIGOR 온톨로지의 기본 주소. 에이전트가 ont:Film 처럼 짧게 쓸 수 있게 접두어로 등록한다.
ONT_NS = "http://example.org/ontology#"
PREFIXES = {"ont": ONT_NS, "prov": str(PROV), "owl": str(OWL), "rdfs": str(RDFS),
            "rdf": str(RDF), "xsd": str(XSD)}


# ---------------------------------------------------------------- SQL (Oracle)

def run_sql(query: str) -> str:
    return oracle_run_sql(query, max_rows=MAX_ROWS, timeout_sec=TIMEOUT_SEC)


# ---------------------------------------------------------------- 온톨로지 (OWL, rdflib)

def ontology_file() -> Path:
    """Prefer the generated ontology, then fall back to legacy data paths."""
    for folder in (ONTOLOGY_DIR, DATA_DIR, DATA_DIR / DB_NAME):
        for ext in (".owl", ".ttl"):
            p = folder / f"{DB_NAME}{ext}"
            if p.exists():
                return p
    return ONTOLOGY_DIR / f"{DB_NAME}.owl"


_graph = None


def load_ontology() -> Graph:
    """OWL 을 한 번만 읽어 둔다 (파일 형식은 확장자로 판단: .ttl 이면 turtle, 아니면 RDF/XML)."""
    global _graph
    if _graph is None:
        path = ontology_file()
        _graph = load_graph(path)
    return _graph


def short(term) -> str:
    """에이전트에게 줄 때 주소를 짧게 줄인다 (토큰 절약).

    ont:Film → 'Film', prov 값(.../provenance/film/title) → 'film/title'
    """
    if isinstance(term, URIRef):
        s = str(term)
        if "/provenance/" in s:
            return s.split("/provenance/", 1)[1]
        if s.startswith(ONT_NS):
            return s[len(ONT_NS):]
        return s
    if isinstance(term, BNode):
        return "_:blank"
    if isinstance(term, Literal):
        return str(term)
    return "" if term is None else str(term)


# RIGOR 출력에는 제약(exactly/max/min)이 이름 있는 가짜 클래스로 들어 있는 경우가 있다.
# 스키마 탐색에 방해가 되므로 결과에서 뺀다.
NOISE = ("_exactly_", "_max_", "_min_", "Unnamed")


def run_ontology_sparql(query: str) -> str:
    """OWL 을 SPARQL SELECT 로 검색한다. 접두어 ont:, prov:, owl:, rdfs:, rdf:, xsd: 는 미리 선언돼 있다."""
    try:
        g = load_ontology()
    except Exception as e:
        return f"ERROR: 온톨로지를 읽지 못했습니다 ({ontology_file()}): {e}"
    try:
        res = g.query(query, initNs=PREFIXES)
        if res.type != "SELECT":
            return "ERROR: SELECT 쿼리만 사용하세요."
        cols = [str(v) for v in res.vars]
        lines = []
        for row in res:
            cells = [short(c) for c in row]
            if any(n in c for c in cells for n in NOISE):
                continue
            lines.append("\t".join(cells))
            if len(lines) >= MAX_ROWS:
                break
        if not lines:
            return "(no results)"
        return "\t".join(cols) + "\n" + "\n".join(lines)
    except Exception as e:
        return f"ERROR: {e}"

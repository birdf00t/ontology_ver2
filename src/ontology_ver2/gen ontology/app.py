"""
RIGOR Pipeline
=================================================

This implementation is designed to match the RIGOR algorithm as described in the paper:

1. FK-guided traversal with parent/reference tables processed before children.
2. Deterministic Direct Mapping is always merged first, guaranteeing schema coverage.
3. Context is retrieved per iteration from the current growing core ontology, documents, and external ontologies.
4. Gen-LLM produces semantic enrichment deltas, not schema coverage from scratch.
5. Judge-LLM validates/corrects deltas before merge.
6. Parsed graph is validated deterministically after parsing so the final OWL matches the checked artifact.
7. Required RIGOR constructs are represented/preserved where practical in RDFLib.

실행 : 
"""

from __future__ import annotations
import os
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"
os.environ["PYTORCH_ENABLE_MPS_FALLBACK"] = "1"
import json

import re
import sys  # [CHANGED] used by the new main() entry point
import time
import warnings
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote  # [CHANGED] percent-encode column names in provenance IRIs

import chardet
#import faiss
import numpy as np
import anthropic  # [CHANGED] Anthropic SDK instead of the OpenAI client / OpenRouter
from rdflib import BNode, Graph, Literal, Namespace, RDF, RDFS, OWL, XSD, URIRef
try:   # [CHANGED] import errors are reported when the model is first used, with the install command
    from sentence_transformers import SentenceTransformer
except ImportError:
    SentenceTransformer = None

warnings.filterwarnings("ignore")

# =========================================================
# CONFIGURATION
# =========================================================

BASE_PATH = Path("YOUR_BASE_PATH")

DOCS_PATH = "/documents_chinook"
ONTOLOGY_PATH = "/external_ontologies_chinook"
CORE_OWL_PATH = BASE_PATH / "core_ontology" / "core.owl"
OUTPUT_PATH = "output/claude/enriched_ontology.owl"
DIRECT_MAPPINGS_DIR = "output/direct_mappings"

ONTOLOGY_IRI = "http://example.org/ontology"
BASE = Namespace(f"{ONTOLOGY_IRI}#")
PROV = Namespace("http://www.w3.org/ns/prov#")
SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")

MAX_JUDGE_RETRIES = 2
EMBED_MODEL_NAME = "all-MiniLM-L6-v2"
SENT_MODEL = None

# [CHANGED] OpenRouter settings and the unused MODELS table removed; models are Anthropic API model IDs.
DEFAULT_MODEL = "claude-opus-5-5"
EFFORT: Optional[str] = None   # [CHANGED] optional output_config.effort (low|medium|high|xhigh|max), set from the YAML config

# [CHANGED] only the four Access (Jet) replication system columns; the old "s_" prefix rule also dropped real columns
# such as university.advisor.s_id (PK + FK to student)
ETL_EXACT = {"s_ColLineage", "s_Generation", "s_GUID", "s_Lineage"}

SQL_TO_XSD = {
    "INTEGER": XSD.integer,
    "INT": XSD.integer,
    "SMALLINT": XSD.integer,
    "BIGINT": XSD.integer,
    "TINYINT": XSD.boolean,
    "BOOLEAN": XSD.boolean,
    "BOOL": XSD.boolean,
    "FLOAT": XSD.float,
    "DOUBLE": XSD.double,
    "DECIMAL": XSD.decimal,
    "NUMERIC": XSD.decimal,
    "TEXT": XSD.string,
    "VARCHAR": XSD.string,
    "CHAR": XSD.string,
    "CLOB": XSD.string,
    "TIMESTAMP": XSD.dateTime,
    "DATETIME": XSD.dateTime,
    "DATE": XSD.date,
    "TIME": XSD.time,
    "BLOB": XSD.base64Binary,
}

XSD_NAME_TO_URI = {
    "string": XSD.string,
    "integer": XSD.integer,
    "int": XSD.integer,
    "float": XSD.float,
    "boolean": XSD.boolean,
    "bool": XSD.boolean,
    "datetime": XSD.dateTime,
    "dateTime": XSD.dateTime,
    "date": XSD.date,
    "time": XSD.time,
    "decimal": XSD.decimal,
    "double": XSD.double,
    "base64Binary": XSD.base64Binary,
}

# =========================================================
# DATA MODEL
# =========================================================

@dataclass(frozen=True)
class ForeignKey:
    column: str
    references_table: str
    references_column: str

@dataclass(frozen=True)
class CompositeForeignKey:
    """[CHANGED composite FK] Multi-column FK. Kept apart from ForeignKey so every single-column code path is unchanged.
    columns[i] references references_columns[i]."""
    columns: Tuple[str, ...]
    references_table: str
    references_columns: Tuple[str, ...]

@dataclass
class Column:
    name: str
    raw_type: Any
    xsd_type: URIRef
    nullable: Optional[bool] = None
    unique: bool = False
    primary_key: bool = False
    source: Dict[str, Any] = field(default_factory=dict)

@dataclass
class Table:
    name: str
    columns: Dict[str, Column]
    foreign_keys: List[ForeignKey]
    composite_foreign_keys: List[CompositeForeignKey] = field(default_factory=list)   # [CHANGED composite FK]

Schema = Dict[str, Table]

# =========================================================
# GENERAL HELPERS
# =========================================================

def ensure_namespaces(g: Graph) -> None:
    g.bind("", BASE)
    g.bind("owl", OWL)
    g.bind("xsd", XSD)
    g.bind("rdfs", RDFS)
    g.bind("prov", PROV)
    g.bind("skos", SKOS)


def uri(local_name: str) -> URIRef:
    return BASE[safe_local_name(local_name)]


def safe_local_name(name: str) -> str:
    """Make a string safe enough for use as a local IRI name."""
    s = str(name).strip()
    s = re.sub(r"[^A-Za-z0-9_\-]", "_", s)
    s = re.sub(r"_+", "_", s)
    return s or "Unnamed"


def to_class_name(name: str) -> str:
    parts = re.split(r"[_\s\-]+", str(name).strip())
    return "".join(p[:1].upper() + p[1:] for p in parts if p) or "UnnamedClass"


def humanize_identifier(name: str) -> str:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name))
    s = s.replace("_", " ").replace("-", " ")
    return re.sub(r"\s+", " ", s).strip()


def is_etl_column(col_name: str) -> bool:
    return col_name in ETL_EXACT


def sql_type_base(sql_type: Any) -> str:
    if isinstance(sql_type, dict):
        value = sql_type.get("type") or sql_type.get("datatype") or sql_type.get("data_type") or sql_type.get("sql_type") or "TEXT"
    else:
        value = sql_type
    return str(value).upper().split("(")[0].strip()


def get_xsd_type(sql_type: Any) -> URIRef:
    return SQL_TO_XSD.get(sql_type_base(sql_type), XSD.string)


def fix_date_type(col_name: str, xsd_type: URIRef) -> URIRef:
    lower = col_name.lower()
    if xsd_type in {XSD.float, XSD.double, XSD.decimal, XSD.string}:
        if any(tok in lower for tok in ["datetime", "timestamp", "created_at", "updated_at"]):
            return XSD.dateTime
        if "date" in lower:
            return XSD.date
        if lower.endswith("time") or "_time" in lower:
            return XSD.time
    return xsd_type


def xsd_prefixed(x: URIRef) -> str:
    for name, u in XSD_NAME_TO_URI.items():
        if u == x:
            return f"xsd:{name}"
    return "xsd:string"


def parse_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in {"true", "yes", "1", "not null", "non-null"}
    return bool(value)


def normalize_column(col_name: str, col_value: Any) -> Column:
    meta = col_value if isinstance(col_value, dict) else {}
    xsd = fix_date_type(col_name, get_xsd_type(col_value))
    primary = bool(meta.get("primary_key") or meta.get("pk") or meta.get("is_primary_key"))
    unique = bool(meta.get("unique") or meta.get("is_unique"))
    nullable = parse_bool(meta.get("nullable"))
    if meta.get("not_null") is True or meta.get("required") is True:
        nullable = False
    return Column(
        name=col_name,
        raw_type=col_value,
        xsd_type=xsd,
        nullable=nullable,
        unique=unique,
        primary_key=primary,
        source=dict(meta),
    )


def schema_from_raw(raw: dict) -> Schema:
    """raw: connector.oracle.build_schema() 가 돌려주는 dict (테이블 -> columns/foreign_keys/composite_foreign_keys)."""
    schema: Schema = {}
    for table_name, table_value in raw.items():
        if isinstance(table_value, dict) and "columns" in table_value:
            raw_columns = table_value.get("columns", {})
            raw_fks = table_value.get("foreign_keys", [])
            raw_cfks = table_value.get("composite_foreign_keys", [])   # [CHANGED composite FK]
        else:
            raw_columns = table_value
            raw_fks = []
            raw_cfks = []

        columns: Dict[str, Column] = {}
        for col_name, col_value in raw_columns.items():
            if is_etl_column(col_name):
                continue
            columns[col_name] = normalize_column(col_name, col_value)

        foreign_keys: List[ForeignKey] = []
        for fk in raw_fks:
            col = fk.get("column")
            ref_table = fk.get("references_table")
            ref_col = fk.get("references_column")
            if col and ref_table and ref_col and not is_etl_column(col):
                foreign_keys.append(ForeignKey(col, ref_table, ref_col))

        # [CHANGED composite FK] multi-column FKs; skipped (like single FKs) if malformed or touching an ETL column
        composite_fks: List[CompositeForeignKey] = []
        for cfk in raw_cfks:
            cols, ref_table, ref_cols = cfk.get("columns") or [], cfk.get("references_table"), cfk.get("references_columns") or []
            if len(cols) > 1 and len(cols) == len(ref_cols) and ref_table and not any(is_etl_column(c) for c in cols):
                composite_fks.append(CompositeForeignKey(tuple(cols), ref_table, tuple(ref_cols)))

        schema[table_name] = Table(table_name, columns, foreign_keys, composite_fks)
    #Enable FK inference to enrich schema when FK metadata is missing, which is common in practice. Disable if you prefer to rely strictly on provided metadata.
    #infer_missing_primary_keys(schema) 
    #infer_missing_foreign_keys(schema)
    return schema


def load_schema_from_db(dbname: str, service: Optional[str] = None) -> Schema:
    """Oracle 에 직접 붙어 스키마를 읽는다 (JSON 파일을 거치지 않음) - connector.oracle.build_schema()."""
    from ontology_ver2.connector.oracle import build_schema
    return schema_from_raw(build_schema(dbname, service=service))


def infer_missing_primary_keys(schema: Schema) -> None:
    for table in schema.values():
        if any(c.primary_key for c in table.columns.values()):
            continue
        candidates = ["id", f"{table.name}_id", f"{table.name.rstrip('s')}_id"]
        for cand in candidates:
            if cand in table.columns:
                table.columns[cand].primary_key = True
                table.columns[cand].nullable = False
                break


def table_primary_key(table: Table) -> Optional[str]:
    for c in table.columns.values():
        if c.primary_key:
            return c.name
    return None


def infer_missing_foreign_keys(schema: Schema) -> None:
    table_names = set(schema)
    pk_index = {t: table_primary_key(tbl) or "id" for t, tbl in schema.items()}
    for table in schema.values():
        existing_fk_cols = {fk.column for fk in table.foreign_keys}
        for col in table.columns.values():
            if col.name in existing_fk_cols or col.primary_key:
                continue
            if col.xsd_type != XSD.integer:
                continue
            parent = None
            if col.name.endswith("_id"):
                base = col.name[:-3]
                if base in table_names and base != table.name:
                    parent = base
            if parent is None and col.name.endswith("id") and not col.name.endswith("_id"):
                base = col.name[:-2]
                if base in table_names and base != table.name:
                    parent = base
            if parent is None and col.name in table_names and col.name != table.name:
                parent = col.name
            if parent:
                table.foreign_keys.append(ForeignKey(col.name, parent, pk_index[parent]))


def cleaned_schema_json_for_table(table_name: str, schema: Schema) -> str:
    table = schema[table_name]
    relevant = {table_name} | {t for t in referenced_tables(table) if t in schema}   # [CHANGED composite FK] + composite parents
    data: Dict[str, Any] = {}
    for t in relevant:
        tbl = schema[t]
        data[t] = {
            "columns": {
                c.name: {
                    "xsd_type": xsd_prefixed(c.xsd_type),
                    "nullable": c.nullable,
                    "unique": c.unique,
                    "primary_key": c.primary_key,
                }
                for c in tbl.columns.values()
            },
            "foreign_keys": [fk.__dict__ for fk in tbl.foreign_keys],
        }
        if tbl.composite_foreign_keys:   # [CHANGED composite FK] key only present when there are any
            data[t]["composite_foreign_keys"] = [
                {"columns": list(c.columns), "references_table": c.references_table,
                 "references_columns": list(c.references_columns)} for c in tbl.composite_foreign_keys]
    return json.dumps(data, indent=2)


def format_foreign_keys(table_name: str, schema: Schema) -> str:
    fks = schema[table_name].foreign_keys
    cfk_names = composite_fk_property_names(table_name, schema)   # [CHANGED composite FK]
    if not fks and not cfk_names:
        return "None"
    lines = [
        f"  - Column '{fk.column}' references {fk.references_table}.{fk.references_column}"
        for fk in fks
    ]
    for cfk, prop in cfk_names.items():
        lines.append(
            f"  - Columns ({', '.join(repr(c) for c in cfk.columns)}) together reference "
            f"{cfk.references_table}({', '.join(cfk.references_columns)}) [composite foreign key]. "
            f"This relationship is already the ObjectProperty {prop}; member columns that are not single-column "
            f"foreign keys themselves stay data properties. "
            f"Do not add an ObjectProperty derived from only one of these columns."
        )
    return "\n".join(lines)

# =========================================================
# FK-GUIDED TRAVERSAL
# =========================================================

def traverse_schema_fk_order(schema: Schema) -> List[str]:
    """
    Parent/reference tables before child/dependent tables.

    Edge direction: referenced parent -> referencing child.
    Roots are tables with no outgoing FKs, i.e., tables that do not depend on any parent.
    This matches RIGOR's rationale: classes for parent tables exist before child tables refer to them.
    """
    children: Dict[str, Set[str]] = defaultdict(set)
    indegree: Dict[str, int] = {t: 0 for t in schema}

    for child_name, table in schema.items():
        for parent in referenced_tables(table):   # [CHANGED composite FK] was: fk.references_table for single FKs only
            if parent in schema and parent != child_name:
                if child_name not in children[parent]:
                    children[parent].add(child_name)
                    indegree[child_name] += 1

    roots = sorted([t for t, deg in indegree.items() if deg == 0])
    queue = deque(roots if roots else sorted(schema.keys()))
    seen: Set[str] = set()
    order: List[str] = []

    while queue:
        t = queue.popleft()
        if t in seen:
            continue
        seen.add(t)
        order.append(t)
        for child in sorted(children[t]):
            indegree[child] -= 1
            if indegree[child] <= 0:
                queue.append(child)

    # Cycles or unresolved components are appended deterministically.
    for t in sorted(schema.keys()):
        if t not in seen:
            order.append(t)

    return order

# =========================================================
# DETERMINISTIC DIRECT MAPPING
# =========================================================



def data_property_name(table_name: str, col_name: str) -> str:
    """
    Table-scoped data property names prevent domain collisions for repeated
    column names such as Name, Title, Email, Address, City, Country, etc.
    """
    return safe_local_name(f"{table_name}_{col_name}")

def object_property_name_for_fk(fk: ForeignKey, source_table: Optional[str] = None) -> str:
    """
    Generate source-table-scoped object property names to avoid domain collisions.

    Examples:
      Album.ArtistId          -> Album_hasArtist
      Track.AlbumId           -> Track_hasAlbum
      PlaylistTrack.TrackId   -> PlaylistTrack_hasTrack
      InvoiceLine.TrackId     -> InvoiceLine_hasTrack
      Employee.ReportsTo      -> Employee_ReportsTo
    """
    if source_table and fk.references_table == source_table:
        return safe_local_name(f"{source_table}_{fk.column}")

    if fk.column.lower().endswith("id"):
        base = fk.column[:-2]
        if base:
            return safe_local_name(f"{source_table}_has{to_class_name(base)}")

    return safe_local_name(f"{source_table}_has{to_class_name(fk.references_table)}")


def fk_property_names(table_name: str, schema: Schema) -> Dict[ForeignKey, str]:
    """[CHANGED FK name collision] ObjectProperty name for every single-column FK of the table.

    object_property_name_for_fk() alone can give two FKs of one table the same name (works_cycles:
    CurrencyRate.FromCurrencyCode / ToCurrencyCode -> both CurrencyRate_hasCurrency), which merged two different
    relationships into one property. Names that are unique stay exactly as before; only colliding FKs get
    '_by_<column>' (and '_to_<parent>' if that still collides). Use this instead of calling
    object_property_name_for_fk() per FK."""
    table = schema[table_name]
    base = {fk: object_property_name_for_fk(fk, table_name) for fk in table.foreign_keys}
    seen = defaultdict(int)
    for n in base.values():
        seen[n] += 1
    names = {fk: (safe_local_name(f"{n}_by_{fk.column}") if seen[n] > 1 else n) for fk, n in base.items()}
    seen2 = defaultdict(int)
    for n in names.values():
        seen2[n] += 1
    return {fk: (safe_local_name(f"{n}_to_{fk.references_table}") if seen2[n] > 1 else n) for fk, n in names.items()}


# ---------------------------------------------------------------- [CHANGED composite FK] helpers
# A composite FK becomes ONE extra ObjectProperty. Its member columns stay DatatypeProperties (as they were when
# composite FKs were skipped), so value filters on them keep working and no single-column rule changes.

def referenced_tables(table: Table) -> List[str]:
    """Parent tables of single-column and composite FKs, in schema order (duplicates kept, as before)."""
    return [fk.references_table for fk in table.foreign_keys] + [c.references_table for c in table.composite_foreign_keys]


def composite_fk_property_names(table_name: str, schema: Schema) -> Dict[CompositeForeignKey, str]:
    """Deterministic names: <Table>_has<ParentClass>; '_by_<col>_<col>' is appended when that name is already taken
    by a single-FK ObjectProperty, a DatatypeProperty of this table, or another composite FK of this table."""
    table = schema[table_name]
    taken = set(fk_property_names(table_name, schema).values())
    # also the un-disambiguated single-FK names: a name dropped for being ambiguous must not be reused here
    taken |= {object_property_name_for_fk(fk, table_name) for fk in table.foreign_keys}
    taken |= {data_property_name(table_name, c) for c in table.columns}
    names: Dict[CompositeForeignKey, str] = {}
    for cfk in table.composite_foreign_keys:
        if cfk in names:   # the same constraint declared twice -> one property
            continue
        name = safe_local_name(f"{table_name}_has{to_class_name(cfk.references_table)}")
        if name in taken:
            name = safe_local_name(f"{name}_by_{'_'.join(cfk.columns)}")
        n = 2
        while name in taken:   # still taken (e.g. a column called <table>_has<Parent>_by_...)
            name = safe_local_name(f"{name}_{n}"); n += 1
        taken.add(name)
        names[cfk] = name
    return names


def composite_fk_provenance(table_name: str, cfk: CompositeForeignKey) -> str:
    """One path segment after the table (…/provenance/<table>/__fk__<c1>+<c2>), so r2rml.py's
    '/provenance/<table>/<column>' index sees a non-column and ignores it."""
    return f"{ONTOLOGY_IRI}/provenance/{table_name}/__fk__" + "+".join(quote(c, safe="") for c in cfk.columns)


def composite_fk_comment(table_name: str, cfk: CompositeForeignKey, table: Table) -> str:
    # [CHANGED] a member column that is itself a single-column FK is an ObjectProperty, not a data property (e.g. TPC-H
    # lineitem.l_partkey / l_suppkey); the sentence used to say "remain data properties" unconditionally
    single = {fk.column for fk in table.foreign_keys}
    fk_members = [c for c in cfk.columns if c in single]
    data_members = [c for c in cfk.columns if c not in single]
    text = (f"Composite foreign-key relationship: columns ({', '.join(cfk.columns)}) of {table_name} together reference "
            f"{cfk.references_table}({', '.join(cfk.references_columns)}).")
    if not fk_members:
        text += " The member columns remain data properties."
    elif not data_members:
        text += " Each member column is also a single-column foreign key with its own object property."
    else:
        fk_part = (f"Member column {fk_members[0]} is also a single-column foreign key with its own object property"
                   if len(fk_members) == 1 else
                   f"Member columns {', '.join(fk_members)} are also single-column foreign keys with their own object properties")
        data_part = (f"{data_members[0]} remains a data property" if len(data_members) == 1
                     else f"{', '.join(data_members)} remain data properties")
        text += f" {fk_part}; {data_part}."
    if cfk.references_table == table_name:
        text += " This is an explicit recursive self-referential relationship."
    return text


def add_annotation(g: Graph, subject: URIRef, label: str, comment: str, source_iri: str) -> None:
    g.add((subject, RDFS.label, Literal(label, lang="en")))
    g.add((subject, RDFS.comment, Literal(comment, lang="en")))
    g.add((subject, PROV.wasDerivedFrom, URIRef(source_iri)))


def add_existential_restriction(g: Graph, class_uri: URIRef, prop_uri: URIRef, filler: URIRef) -> None:
    """Represent C SubClassOf: p some filler."""
    restriction = BNode()
    g.add((restriction, RDF.type, OWL.Restriction))
    g.add((restriction, OWL.onProperty, prop_uri))
    g.add((restriction, OWL.someValuesFrom, filler))
    g.add((class_uri, RDFS.subClassOf, restriction))


def add_universal_restriction(g: Graph, class_uri: URIRef, prop_uri: URIRef, filler: URIRef) -> None:
    """Represent C SubClassOf: p only filler."""
    restriction = BNode()
    g.add((restriction, RDF.type, OWL.Restriction))
    g.add((restriction, OWL.onProperty, prop_uri))
    g.add((restriction, OWL.allValuesFrom, filler))
    g.add((class_uri, RDFS.subClassOf, restriction))


def add_haskey(g: Graph, class_uri: URIRef, prop_uris: Sequence[URIRef]) -> None:
    if not prop_uris:
        return
    # RDF list for owl:hasKey.
    collection = BNode()
    g.add((class_uri, OWL.hasKey, collection))
    current = collection
    for i, p in enumerate(prop_uris):
        g.add((current, RDF.first, p))
        if i == len(prop_uris) - 1:
            g.add((current, RDF.rest, RDF.nil))
        else:
            nxt = BNode()
            g.add((current, RDF.rest, nxt))
            current = nxt


def direct_mapping_graph_for_table(table_name: str, schema: Schema) -> Graph:
    """
    Deterministic RIGOR DirectMap(clean(r)).

    Guarantees:
    - table -> owl:Class
    - non-FK columns -> owl:DatatypeProperty
    - FK columns -> owl:ObjectProperty
    - ETL columns are absent because schema was cleaned at load time
    - date/time corrections are applied before this function
    - universal restrictions are added for every mapped property
    - existential restrictions are added for primary-key, unique, or not-null columns
    """
    g = Graph()
    ensure_namespaces(g)
    table = schema[table_name]
    class_name = to_class_name(table_name)
    class_uri = uri(class_name)

    g.add((class_uri, RDF.type, OWL.Class))
    add_annotation(
        g,
        class_uri,
        humanize_identifier(class_name),
        f"Class generated from source table '{table_name}'.",
        f"{ONTOLOGY_IRI}/provenance/{table_name}",
    )

    fk_by_col = {fk.column: fk for fk in table.foreign_keys}
    fk_names = fk_property_names(table_name, schema)   # [CHANGED FK name collision]
    key_props: List[URIRef] = []

    for col in table.columns.values():
        if col.name in fk_by_col:
            fk = fk_by_col[col.name]
            if fk.references_table not in schema:
                continue
            prop_name = fk_names[fk]   # [CHANGED FK name collision] was object_property_name_for_fk(fk, table_name)
            prop_uri = uri(prop_name)
            range_uri = uri(to_class_name(fk.references_table))
            g.add((range_uri, RDF.type, OWL.Class))
            g.add((prop_uri, RDF.type, OWL.ObjectProperty))
            g.add((prop_uri, RDFS.domain, class_uri))
            g.add((prop_uri, RDFS.range, range_uri))
            relationship_comment = (
                f"Object property generated from foreign key '{table_name}.{col.name}' "
                f"referencing '{fk.references_table}.{fk.references_column}'."
            )

            if fk.references_table == table_name:
                relationship_comment += (
                    " This is an explicit recursive self-referential relationship within "
                    f"the {to_class_name(table_name)} class."
                )

            add_annotation(
                g,
                prop_uri,
                humanize_identifier(prop_name),
                relationship_comment,
                # [CHANGED] quote(col.name): percent-encode characters not allowed in IRIs (e.g. space -> %20); was {col.name}
                f"{ONTOLOGY_IRI}/provenance/{table_name}/{quote(col.name)}",
            )
            add_universal_restriction(g, class_uri, prop_uri, range_uri)
            if col.primary_key or col.unique or col.nullable is False:
                add_existential_restriction(g, class_uri, prop_uri, range_uri)
            if col.primary_key:
                key_props.append(prop_uri)
        else:
            prop_name = data_property_name(table_name, col.name)
            prop_uri = uri(prop_name)
            g.add((prop_uri, RDF.type, OWL.DatatypeProperty))
            g.add((prop_uri, RDFS.domain, class_uri))
            g.add((prop_uri, RDFS.range, col.xsd_type))
            unit_or_encoding_note = ""
            if col.xsd_type == XSD.integer and re.search(r"(stage|score|status|grade|class|category|type)$", col.name, re.I):
                unit_or_encoding_note = " This integer-valued property may encode a categorical or ordinal concept; consult source documentation for value meanings."
            add_annotation(
                g,
                prop_uri,
                humanize_identifier(col.name),
                f"Data property generated from source column '{table_name}.{col.name}' with range {xsd_prefixed(col.xsd_type)}.{unit_or_encoding_note}",
                # [CHANGED] quote(col.name): percent-encode characters not allowed in IRIs (e.g. space -> %20); was {col.name}
                f"{ONTOLOGY_IRI}/provenance/{table_name}/{quote(col.name)}",
            )
            add_universal_restriction(g, class_uri, prop_uri, col.xsd_type)
            if col.primary_key or col.unique or col.nullable is False:
                add_existential_restriction(g, class_uri, prop_uri, col.xsd_type)
            if col.primary_key:
                key_props.append(prop_uri)

    # [CHANGED composite FK] one ObjectProperty per composite FK (not part of HasKey: the member columns already are)
    for cfk, prop_name in composite_fk_property_names(table_name, schema).items():
        if cfk.references_table not in schema or not all(c in table.columns for c in cfk.columns):
            continue
        prop_uri = uri(prop_name)
        range_uri = uri(to_class_name(cfk.references_table))
        g.add((range_uri, RDF.type, OWL.Class))
        g.add((prop_uri, RDF.type, OWL.ObjectProperty))
        g.add((prop_uri, RDFS.domain, class_uri))
        g.add((prop_uri, RDFS.range, range_uri))
        add_annotation(g, prop_uri, humanize_identifier(prop_name), composite_fk_comment(table_name, cfk, table),
                       composite_fk_provenance(table_name, cfk))
        add_universal_restriction(g, class_uri, prop_uri, range_uri)
        if all(table.columns[c].nullable is False for c in cfk.columns):   # a NULL member -> no FK check, no triple
            add_existential_restriction(g, class_uri, prop_uri, range_uri)

    add_haskey(g, class_uri, key_props)
    return g


def render_direct_mapping_manchester(table_name: str, schema: Schema) -> str:
    table = schema[table_name]
    class_name = to_class_name(table_name)
    lines = [
        f"Prefix: : <{ONTOLOGY_IRI}#>",
        "Prefix: xsd: <http://www.w3.org/2001/XMLSchema#>",
        "Prefix: rdfs: <http://www.w3.org/2000/01/rdf-schema#>",
        "Prefix: owl: <http://www.w3.org/2002/07/owl#>",
        "Prefix: prov: <http://www.w3.org/ns/prov#>",
        "",
        f"Ontology: <{ONTOLOGY_IRI}>",
        "",
        f"Class: {class_name}",
        "  Annotations:",
        f"    rdfs:label \"{humanize_identifier(class_name)}\"@en,",
        f"    rdfs:comment \"Class generated from source table '{table_name}'.\"@en,",
        f"    prov:wasDerivedFrom <{ONTOLOGY_IRI}/provenance/{table_name}>",
    ]

    fk_by_col = {fk.column: fk for fk in table.foreign_keys}
    fk_names = fk_property_names(table_name, schema)   # [CHANGED FK name collision]
    pk_props = []
    subclass_restrictions = []

    for col in table.columns.values():
        if col.name in fk_by_col:
            fk = fk_by_col[col.name]
            prop = fk_names[fk]   # [CHANGED FK name collision] was object_property_name_for_fk(fk, table_name)
            rng = to_class_name(fk.references_table)

            comment = (
                f"Foreign-key relationship from {table_name}.{col.name} "
                f"to {fk.references_table}.{fk.references_column}."
            )
            if fk.references_table == table_name:
                comment += (
                    f" This is an explicit recursive self-referential relationship "
                    f"within {to_class_name(table_name)}."
                )

            lines += [
                "",
                f"ObjectProperty: {prop}",
                "  Annotations:",
                f"    rdfs:label \"{humanize_identifier(prop)}\"@en,",
                f"    rdfs:comment \"{comment}\"@en,",
                # [CHANGED] quote(col.name): percent-encode characters not allowed in IRIs (e.g. space -> %20); was {col.name}
                f"    prov:wasDerivedFrom <{ONTOLOGY_IRI}/provenance/{table_name}/{quote(col.name)}>",
                f"  Domain: {class_name}",
                f"  Range: {rng}",
            ]

            subclass_restrictions.append(f"{prop} only {rng}")
            if col.primary_key or col.unique or col.nullable is False:
                subclass_restrictions.append(f"{prop} some {rng}")
            if col.primary_key:
                pk_props.append(prop)

        else:
            prop = data_property_name(table_name, col.name)
            rng = xsd_prefixed(col.xsd_type)

            comment = f"Column {table_name}.{col.name}; datatype {rng}."
            if col.xsd_type == XSD.integer and re.search(
                r"(stage|score|status|grade|class|category|type)$",
                col.name,
                re.I,
            ):
                comment += (
                    " This integer-valued property may encode a categorical "
                    "or ordinal concept; consult source documentation for value meanings."
                )

            lines += [
                "",
                f"DataProperty: {prop}",
                "  Annotations:",
                f"    rdfs:label \"{humanize_identifier(prop)}\"@en,",
                f"    rdfs:comment \"{comment}\"@en,",
                # [CHANGED] quote(col.name): percent-encode characters not allowed in IRIs (e.g. space -> %20); was {col.name}
                f"    prov:wasDerivedFrom <{ONTOLOGY_IRI}/provenance/{table_name}/{quote(col.name)}>",
                f"  Domain: {class_name}",
                f"  Range: {rng}",
            ]

            subclass_restrictions.append(f"{prop} only {rng}")
            if col.primary_key or col.unique or col.nullable is False:
                subclass_restrictions.append(f"{prop} some {rng}")
            if col.primary_key:
                pk_props.append(prop)

    # [CHANGED composite FK] same ObjectProperty as direct_mapping_graph_for_table
    for cfk, prop in composite_fk_property_names(table_name, schema).items():
        if cfk.references_table not in schema or not all(c in table.columns for c in cfk.columns):
            continue
        rng = to_class_name(cfk.references_table)
        lines += [
            "",
            f"ObjectProperty: {prop}",
            "  Annotations:",
            f"    rdfs:label \"{humanize_identifier(prop)}\"@en,",
            f"    rdfs:comment \"{composite_fk_comment(table_name, cfk, table)}\"@en,",
            f"    prov:wasDerivedFrom <{composite_fk_provenance(table_name, cfk)}>",
            f"  Domain: {class_name}",
            f"  Range: {rng}",
        ]
        subclass_restrictions.append(f"{prop} only {rng}")
        if all(table.columns[c].nullable is False for c in cfk.columns):
            subclass_restrictions.append(f"{prop} some {rng}")

    if pk_props or subclass_restrictions:
        lines += ["", f"Class: {class_name}"]
        if pk_props:
            lines.append(f"  HasKey: {' '.join(pk_props)}")
        for r in subclass_restrictions:
            lines.append(f"  SubClassOf: {r}")

    return "\n".join(lines)
# =========================================================
# DOCUMENT AND ONTOLOGY RETRIEVAL
# =========================================================

def load_text_documents(doc_folder: Path | str) -> Dict[str, str]:
    folder = Path(doc_folder)
    docs: Dict[str, str] = {}
    if not folder.exists():
        print(f"  Warning: docs folder not found: {folder}")
        return docs

    for path in folder.rglob("*"):
        if not path.is_file():
            continue
        rel_name = str(path.relative_to(folder))
        try:
            suffix = path.suffix.lower()
            if suffix in {".txt", ".md", ".csv", ".json", ".sql"}:
                raw = path.read_bytes()
                enc = chardet.detect(raw).get("encoding") or "utf-8"
                docs[rel_name] = path.read_text(encoding=enc, errors="replace")
            elif suffix == ".docx":
                try:
                    import docx
                    docs[rel_name] = "\n".join(p.text for p in docx.Document(str(path)).paragraphs)
                except ImportError:
                    print(f"  Skipping {rel_name} because python-docx is not installed")
            elif suffix == ".pdf":
                try:
                    import PyPDF2
                    with open(path, "rb") as f:
                        reader = PyPDF2.PdfReader(f)
                        docs[rel_name] = "\n".join(page.extract_text() or "" for page in reader.pages)
                except ImportError:
                    print(f"  Skipping {rel_name} because PyPDF2 is not installed")
        except Exception as e:
            print(f"  Skipping {rel_name}: {e}")

    print(f"  Loaded {len(docs)} documents")
    return docs


def chunk_text(text: str, max_chars: int = 1200, overlap: int = 150) -> List[str]:
    if not text:
        return []
    chunks: List[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + max_chars, n)
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def embed_texts(texts: List[str], model_name: str = EMBED_MODEL_NAME) -> np.ndarray:
    global SENT_MODEL

    if not texts:
        return np.empty((0, 384), dtype=np.float32)

    if SENT_MODEL is None:
        print("   Loading SentenceTransformer on CPU...")
        if SentenceTransformer is None:
            raise RuntimeError("RIGOR retrieves context with sentence embeddings: pip install sentence-transformers faiss-cpu")
        SENT_MODEL = SentenceTransformer(model_name, device="cpu")

    vectors = SENT_MODEL.encode(
        texts,
        normalize_embeddings=True,
        show_progress_bar=False,
        convert_to_numpy=True,
        device="cpu",
        batch_size=16,
    )

    return np.asarray(vectors, dtype=np.float32)

def build_faiss_index_from_embeddings(embeddings: np.ndarray):
    if embeddings.size == 0:
        return None

    import faiss  # lazy import avoids macOS OpenMP conflict with torch/sentence-transformers

    dim = embeddings.shape[1]
    index = faiss.IndexFlatIP(dim)
    index.add(embeddings.astype(np.float32))
    return index


def retrieve_top_k(query: str, index: Any, texts: Sequence[str], k: int = 3) -> List[str]:
    if index is None or not texts:
        return []
    q_emb = embed_texts([query]).astype(np.float32)
    _, indices = index.search(q_emb, min(k, len(texts)))
    return [texts[i] for i in indices[0] if 0 <= i < len(texts)]


def load_external_ontologies(onto_folder: str) -> List[str]:
    """
    Load external ontologies and extract class/property text chunks
    for semantic retrieval via FAISS.
    Supports .owl, .rdf, .ttl, .nt, and .n3.
    """
    chunks = []

    if not os.path.exists(onto_folder):
        print(f"  Warning: ontology folder not found: {onto_folder}")
        return chunks

    for root, _, files in os.walk(onto_folder):
        for filename in files:
            if not filename.endswith((".owl", ".rdf", ".ttl", ".nt", ".n3")):
                continue

            path = os.path.join(root, filename)
            before = len(chunks)

            try:
                g = Graph()
                parsed = False
                last_error = None

                suffix = os.path.splitext(filename)[1].lower()

                if suffix == ".ttl":
                    formats = ("turtle", "n3", "xml", "application/rdf+xml", "nt")
                elif suffix == ".nt":
                    formats = ("nt", "turtle", "xml", "application/rdf+xml", "n3")
                elif suffix == ".n3":
                    formats = ("n3", "turtle", "xml", "application/rdf+xml", "nt")
                else:
                    formats = ("xml", "application/rdf+xml", "pretty-xml", "turtle", "n3", "nt")

                for fmt in formats:
                    try:
                        g.parse(path, format=fmt)
                        parsed = True
                        print(f"  Parsed {filename} as {fmt}")
                        break
                    except Exception as e:
                        last_error = e

                if not parsed:
                    raise ValueError(
                        f"Could not parse ontology with supported RDF formats. "
                        f"Last error: {last_error}"
                    )

                for cls in g.subjects(RDF.type, OWL.Class):
                    name = str(cls).split("#")[-1].split("/")[-1]
                    lbl = next(g.objects(cls, RDFS.label), None)
                    cmt = next(g.objects(cls, RDFS.comment), None)

                    if name:
                        text = f"[{filename}] Class: {name} IRI: {cls}"
                        if lbl:
                            text += f" — label: {lbl}"
                        if cmt:
                            text += f" — comment: {str(cmt)[:200]}"
                        chunks.append(text)

                props = (
                    list(g.subjects(RDF.type, OWL.ObjectProperty))
                    + list(g.subjects(RDF.type, OWL.DatatypeProperty))
                    + list(g.subjects(RDF.type, RDF.Property))
                )

                for prop in props:
                    name = str(prop).split("#")[-1].split("/")[-1]
                    lbl = next(g.objects(prop, RDFS.label), None)
                    cmt = next(g.objects(prop, RDFS.comment), None)

                    if name:
                        text = f"[{filename}] Property: {name} IRI: {prop}"
                        if lbl:
                            text += f" — label: {lbl}"
                        if cmt:
                            text += f" — comment: {str(cmt)[:200]}"
                        chunks.append(text)

                added = len(chunks) - before
                print(f"  {filename}: added {added} chunks")

            except Exception as e:
                print(f"  Skipped {filename}: {e}")

    print(f"  Loaded {len(chunks)} external ontology chunks")
    return chunks


def build_core_ontology_chunks(core: Graph) -> List[str]:
    chunks: List[str] = []
    for cls in core.subjects(RDF.type, OWL.Class):
        if isinstance(cls, BNode):
            continue
        name = str(cls).split("#")[-1].split("/")[-1]
        labels = list(core.objects(cls, RDFS.label))[:2]
        comments = list(core.objects(cls, RDFS.comment))[:1]
        text = f"Class: {name} IRI: {cls}"
        if labels:
            text += " Label: " + "; ".join(map(str, labels))
        if comments:
            text += " Comment: " + str(comments[0])[:200]
        chunks.append(text)

    for prop in list(core.subjects(RDF.type, OWL.DatatypeProperty)) + list(core.subjects(RDF.type, OWL.ObjectProperty)):
        if isinstance(prop, BNode):
            continue
        name = str(prop).split("#")[-1].split("/")[-1]
        labels = list(core.objects(prop, RDFS.label))[:2]
        ranges = list(core.objects(prop, RDFS.range))[:1]
        text = f"Property: {name} IRI: {prop}"
        if labels:
            text += " Label: " + "; ".join(map(str, labels))
        if ranges:
            text += f" Range: {ranges[0]}"
        chunks.append(text)
    return chunks


def build_retrieval_query(table_name: str, schema: Schema) -> str:
    table = schema[table_name]
    col_names = " ".join(table.columns.keys())
    fk_targets = " ".join(referenced_tables(table))   # [CHANGED composite FK] + composite parents
    return f"{table_name} {to_class_name(table_name)} {col_names} {fk_targets}".strip()

# =========================================================
# CLAUDE CLIENT   [CHANGED] replaces OpenRouterLLM (OpenAI client -> OpenRouter) with the Anthropic API
# =========================================================

class ClaudeLLM:
    def __init__(self, api_key: str, model: str = DEFAULT_MODEL):
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY is not set")
        self.model = model
        self.client = anthropic.Anthropic(api_key=api_key)

    def generate(self, prompt: str, temperature: float = 0.2, max_tokens: int = 10000, retries: int = 3) -> str:
        # [CHANGED] `temperature` is kept in the signature (callers pass it) but is NOT sent: the current Claude models
        # reject sampling parameters. `max_tokens` is raised to at least 16000 because adaptive thinking tokens count
        # toward it, so a smaller cap could cut the Manchester Syntax answer off.
        extra: Dict[str, Any] = {"output_config": {"effort": EFFORT}} if EFFORT else {}
        last_error: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            try:
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=max(max_tokens, 16000),
                    system=(
                        "You generate OWL 2 ontology fragments in Manchester Syntax. "
                        "Return only valid Manchester Syntax and no explanation."
                    ),
                    messages=[{"role": "user", "content": prompt}],
                    **extra,
                )
                if response.stop_reason == "refusal":
                    print(f"  WARNING: the model declined this request ({response.stop_details})")
                    return ""
                if response.stop_reason == "max_tokens":
                    print("  WARNING: response was cut off at max_tokens")
                return "".join(b.text for b in response.content if b.type == "text").strip()
            except Exception as e:
                last_error = e
                if attempt < retries:
                    sleep_seconds = 2 ** (attempt - 1)
                    print(f"  Retry {attempt}/{retries} after error: {e}")
                    time.sleep(sleep_seconds)
                else:
                    print(f"  ERROR: {last_error}")
        return ""

class OntologyLLM:
    def __init__(self, client: ClaudeLLM):
        self.client = client

    def generate(
        self,
        table_name: str,
        direct_mapping: str,
        schema_str: str,
        foreign_keys_str: str,
        documents: str,
        core_context: str,
        external_context: str,
        correction_hint: str = "",
    ) -> str:
        prompt = self._build_prompt(
            table_name,
            direct_mapping,
            schema_str,
            foreign_keys_str,
            documents,
            core_context,
            external_context,
            correction_hint,
        )
        return self.client.generate(prompt, temperature=0.2, max_tokens=10000)

    def _build_prompt(
        self,
        table_name: str,
        direct_mapping: str,
        schema_str: str,
        foreign_keys_str: str,
        documents: str,
        core_context: str,
        external_context: str,
        correction_hint: str,
    ) -> str:
        documents = documents[:5000] + "..." if len(documents) > 5000 else documents
        return f"""You are receiving a deterministic OWL direct mapping for database table '{table_name}'.
Your role is semantic enrichment, not schema reconstruction.
The direct mapping is already merged into the core ontology before your delta is applied.
Therefore, your output should refine, annotate, align, or add justified axioms while preserving coverage.
Do not invent source columns.
Do not remove deterministic mappings unless the reason is explicit and valid.

[DIRECT MAPPING FOR THIS TABLE]
{direct_mapping}

[CLEANED DATABASE SCHEMA: CURRENT TABLE + FK TARGETS]
{schema_str}

[FOREIGN KEY CONSTRAINTS FOR '{table_name}']
{foreign_keys_str}

[RETRIEVED DOCUMENTATION]
{documents or 'None'}

[RETRIEVED CURRENT CORE ONTOLOGY CONTEXT]
{core_context or 'None'}

[RETRIEVED EXTERNAL ONTOLOGY HINTS]
{external_context or 'None'}

[CORRECTION INSTRUCTIONS FROM PREVIOUS JUDGE PASS]
{correction_hint or 'None'}

[MANDATORY TASKS]
1. Add or improve rdfs:label and rdfs:comment for every class and property in the direct mapping.
2. Preserve FK modeling as owl:ObjectProperty. Do not output a DataProperty for an FK column.
3. Do not output properties for the replication system columns s_ColLineage, s_Generation, s_GUID, s_Lineage.
4. Add SubClassOf axioms where natural specialization exists.
5. Add comments documenting categorical or ordinal integer encodings when applicable.
6. Add DisjointWith axioms between sibling classes only when logically safe.
7. Add or preserve existential restrictions for not-null, unique, and primary-key properties.
8. Add external alignment using owl:equivalentClass, rdfs:subClassOf, or skos:exactMatch only when supported by retrieved external ontology hints.
9. Add prov:wasDerivedFrom annotations for every newly introduced or modified class/property.

[STRICT CONSTRAINTS]
- A URI must not be both owl:ObjectProperty and owl:DatatypeProperty.
- Every property must have exactly one rdfs:domain and exactly one rdfs:range.
- DataProperty ranges must be XSD datatypes.
- ObjectProperty ranges must be classes.
- Do not create self-referential ObjectProperties unless explicitly meaningful.
- Do not rename deterministic properties unless you also preserve the original property as equivalent or subproperty with provenance.
- Output only Manchester Syntax.

[OUTPUT]
"""

class JudgeLLM:
    def __init__(self, client: ClaudeLLM):
        self.client = client

    def judge(
        self,
        table_name: str,
        direct_mapping: str,
        delta_ontology: str,
        schema_context: str,
        foreign_keys_str: str,
        core_context: str,
    ) -> Dict[str, Any]:
        prompt = self._build_prompt(table_name, direct_mapping, delta_ontology, schema_context, foreign_keys_str, core_context)
        response = self.client.generate(prompt, temperature=0.1, max_tokens=8000)
        return self._parse_response(response)

    def _build_prompt(self, table_name: str, direct_mapping: str, delta_ontology: str, schema_context: str, foreign_keys_str: str, core_context: str) -> str:
        return f"""You are an ontology validation expert. Evaluate the delta ontology fragment generated for table '{table_name}'.
The deterministic Direct Mapping has already been merged into the core before this delta is applied.
Your task is to ensure the delta does not break RIGOR's guarantees and adds valid semantic enrichment.

[DIRECT MAPPING]
{direct_mapping}

[DELTA ONTOLOGY]
{delta_ontology}

[CLEANED SCHEMA]
{schema_context}

[FOREIGN KEY CONSTRAINTS]
{foreign_keys_str}

[CURRENT CORE CONTEXT]
{core_context}

[VALIDATION CRITERIA]
Critical:
1. No FK column may appear as a DataProperty if it is modeled as an ObjectProperty.
2. No URI may be both owl:ObjectProperty and owl:DatatypeProperty.
3. Every property must have exactly one domain and one range.
4. DataProperty ranges must be valid XSD datatypes; date/time properties must not be xsd:string or xsd:float.
5. ObjectProperty domain and range must not be identical unless documented as a meaningful recursive relationship.
6. The delta must not remove or contradict deterministic direct mapping coverage.
7. Required primary-key/not-null/unique existential restrictions must be preserved or strengthened.

Important:
8. All class/property labels and comments should be present and in English.
9. Encoded categorical integers should have encoding comments or modeled enumerations.
10. Junction tables should be treated as relationships when appropriate.
11. Core concepts should be reused, subclassed, or aligned rather than duplicated.
12. Disjointness should be used only when logically safe.

Minor:
13. External alignments should be added where supported by retrieved context.
14. Provenance should be present for every new or modified element.

[OUTPUT FORMAT]
Return exactly this structure and no extra text:
Decision: APPROVED | REJECTED | APPROVED_WITH_CORRECTIONS
Critical issues (must fix before merging): [list each issue on a new line, or "none"]
Important issues (should fix before merging): [list each issue on a new line, or "none"]
Minor issues (can fix in a later pass): [list each issue on a new line, or "none"]
Corrected fragment: [full corrected Manchester Syntax if Decision is not APPROVED, otherwise "N/A"]
"""

    def _parse_response(self, response: str) -> Dict[str, Any]:
        result = {"decision": "REJECTED", "critical": [], "important": [], "minor": [], "corrected": None}
        if not response:
            result["critical"] = ["Judge-LLM returned empty response"]
            return result

        m = re.search(r"Decision:\s*(APPROVED_WITH_CORRECTIONS|APPROVED|REJECTED)", response, re.I)
        if m:
            result["decision"] = m.group(1).upper()

        def section(title: str, next_titles: str) -> List[str]:
            pat = rf"{title}.*?:\s*(.*?)(?=\n(?:{next_titles})|\Z)"
            sm = re.search(pat, response, re.I | re.S)
            if not sm:
                return []
            text = sm.group(1).strip()
            if text.lower() in {"none", "n/a", ""}:
                return []
            return [ln.strip("- *\t ") for ln in text.splitlines() if ln.strip() and ln.strip().lower() != "none"]

        result["critical"] = section("Critical issues", "Important issues|Minor issues|Corrected fragment")
        result["important"] = section("Important issues", "Minor issues|Corrected fragment")
        result["minor"] = section("Minor issues", "Corrected fragment")

        m2 = re.search(r"Corrected fragment:\s*(.*)\Z", response, re.I | re.S)
        if m2:
            corrected = m2.group(1).strip()
            if corrected.lower() not in {"n/a", "none", ""}:
                result["corrected"] = corrected
        return result

# =========================================================
# MANCHESTER DELTA PARSER
# =========================================================
# [CHANGED parser] Replaces RIGOR's parse_llm_ontology(). Ported from the OntoLens project
# (Visualization-of-Automatically-Generated-Ontologies, backend/ontology/manchester.py), which fixed these defects
# of the original parser (all seen in data/movie_3.owl and data/synthea.owl):
#   - `p exactly 1 X` / `p max 1 xsd:string` were read as a CLASS NAME (e.g. film_actor_hasActor_exactly_1_Actor)
#     -> now read as cardinality restrictions
#   - several items in one `SubClassOf:` ("A some B, C") or items on the following lines were glued into one name or
#     became the class `Unnamed` -> the section is collected over lines and split on top-level commas
#   - annotations on the `Annotations:` line itself, several annotations on one line, and escaped quotes were lost
#   - a comment line starting with "Class:" opened a fake frame -> not while a quote is open
#   - `InverseOf:` and `DisjointClasses:` were ignored
# Anything that cannot be read is dropped and reported in ParseResult.warnings (never turned into a made-up name).

MAN_XSD_NAMES = {
    "string": XSD.string, "integer": XSD.integer, "int": XSD.integer, "long": XSD.integer, "float": XSD.float,
    "boolean": XSD.boolean, "bool": XSD.boolean, "datetime": XSD.dateTime, "date": XSD.date, "time": XSD.time,
    "decimal": XSD.decimal, "double": XSD.double, "base64binary": XSD.base64Binary, "anyuri": XSD.anyURI,
    "gyear": XSD.gYear, "nonnegativeinteger": XSD.nonNegativeInteger, "positiveinteger": XSD.positiveInteger,
}
FRAME_KINDS = {"Class": OWL.Class, "DataProperty": OWL.DatatypeProperty, "ObjectProperty": OWL.ObjectProperty}
SKIPPED_FRAMES = ("Prefix", "Ontology", "Import", "AnnotationProperty", "Individual", "Datatype")
TOP_LEVEL_AXIOMS = ("DisjointClasses", "EquivalentClasses", "DisjointProperties", "EquivalentProperties")
MAN_SECTIONS = (
    "Annotations", "SubClassOf", "EquivalentTo", "DisjointWith", "DisjointUnionOf", "HasKey",
    "Domain", "Range", "SubPropertyOf", "InverseOf", "Characteristics", "SubPropertyChain",
)
CHARACTERISTICS = {
    "functional": OWL.FunctionalProperty, "inversefunctional": OWL.InverseFunctionalProperty,
    "transitive": OWL.TransitiveProperty, "symmetric": OWL.SymmetricProperty, "asymmetric": OWL.AsymmetricProperty,
    "reflexive": OWL.ReflexiveProperty, "irreflexive": OWL.IrreflexiveProperty,
}
_MAN_NAME = r"[A-Za-z_][A-Za-z0-9_\-]*"
_MAN_HEADER = re.compile(rf"^({'|'.join(list(FRAME_KINDS) + list(SKIPPED_FRAMES) + list(TOP_LEVEL_AXIOMS))})\s*:\s*(.*)$")
_MAN_SECTION = re.compile(rf"^({'|'.join(MAN_SECTIONS)})\s*:\s*(.*)$")


@dataclass
class ParseResult:
    graph: Graph
    warnings: List[str] = field(default_factory=list)
    declared: Set[URIRef] = field(default_factory=set)            # names declared with Class:/DataProperty:/ObjectProperty:
    referenced_classes: Set[URIRef] = field(default_factory=set)  # classes only mentioned (superclass, domain, range, filler)


def local_name(iri: Any) -> str:
    s = str(iri)
    return s.rsplit("#", 1)[-1] if "#" in s else s.rsplit("/", 1)[-1]


def strip_fences(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.splitlines() if not line.strip().startswith("```"))


def split_top_level(text: str) -> List[str]:
    """Split on commas that are not inside quotes, brackets or <IRI>."""
    items, cur, depth, in_quote, in_angle, i = [], [], 0, False, False, 0
    while i < len(text):
        ch = text[i]
        if in_quote:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_quote = False
        elif in_angle:
            cur.append(ch)
            in_angle = ch != ">"
        elif ch == '"':
            in_quote = True
            cur.append(ch)
        elif ch == "<" and re.match(r"<[A-Za-z][A-Za-z0-9+.\-]*:[^\s<>]*>", text[i:]):
            in_angle = True
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    items.append("".join(cur).strip())
    return [x for x in items if x]


def _man_entity(token: str) -> Optional[URIRef]:
    """One class/property name -> IRI; None if the token is not a single name (an expression is never a name)."""
    t = token.strip()
    if t.startswith("<") and t.endswith(">"):
        return URIRef(t[1:-1])
    if t in ("owl:Thing", "Thing"):
        return OWL.Thing
    if t.startswith(":"):
        t = t[1:]
    elif t.startswith("ont:"):
        t = t[4:]
    return BASE[t] if re.fullmatch(_MAN_NAME, t) else None


def _man_datatype(token: str) -> Optional[URIRef]:
    t = token.strip()
    if t.startswith("<") and t.endswith(">") and t[1:-1].startswith(str(XSD)):
        return URIRef(t[1:-1])
    if t.lower().startswith("xsd:"):
        return MAN_XSD_NAMES.get(t[4:].lower())
    return None


def _man_literal(text: str) -> Optional[Literal]:
    m = re.fullmatch(r'"((?:[^"\\]|\\.)*)"(?:@([A-Za-z\-]+)|\^\^(\S+))?', text.strip(), re.S)
    if not m:
        return None
    value = re.sub(r"\\(.)", r"\1", m.group(1))
    if m.group(3):
        return Literal(value, datatype=_man_datatype(m.group(3)) or XSD.string)
    return Literal(value, lang=m.group(2) or "en")


class _ManchesterParser:
    def __init__(self) -> None:
        g = Graph()
        ensure_namespaces(g)
        self.r = ParseResult(g)
        self.g = g

    def warn(self, msg: str) -> None:
        self.r.warnings.append(msg)

    def cls(self, token: str) -> Optional[URIRef]:
        c = _man_entity(token)
        if c is not None and c != OWL.Thing:
            self.r.referenced_classes.add(c)
        return c

    def class_expression(self, expr: str, subject_name: str):
        e = expr.strip()
        while e.startswith("(") and e.endswith(")"):
            e = e[1:-1].strip()
        m = re.fullmatch(rf"(:?{_MAN_NAME})\s+(some|only)\s+(\S+)", e)
        if m:
            filler = _man_datatype(m.group(3)) or self.cls(m.group(3))
            if filler is None:
                return self.warn(f"{subject_name}: dropped restriction, cannot read filler '{m.group(3)}': {e}")
            b = BNode()
            self.g.add((b, RDF.type, OWL.Restriction))
            self.g.add((b, OWL.onProperty, _man_entity(m.group(1))))
            self.g.add((b, OWL.someValuesFrom if m.group(2) == "some" else OWL.allValuesFrom, filler))
            return b
        m = re.fullmatch(rf"(:?{_MAN_NAME})\s+(exactly|min|max)\s+(\d+)(?:\s+(\S+))?", e)
        if m:   # cardinality; the original parser turned this into a class name
            n = Literal(int(m.group(3)), datatype=XSD.nonNegativeInteger)
            b = BNode()
            self.g.add((b, RDF.type, OWL.Restriction))
            self.g.add((b, OWL.onProperty, _man_entity(m.group(1))))
            word, on = m.group(2), m.group(4)
            if on and on not in ("owl:Thing", "Thing", "rdfs:Literal"):
                dt = _man_datatype(on)
                target = dt or self.cls(on)
                if target is None:
                    return self.warn(f"{subject_name}: dropped cardinality restriction, cannot read '{on}': {e}")
                pred = {"exactly": OWL.qualifiedCardinality, "min": OWL.minQualifiedCardinality, "max": OWL.maxQualifiedCardinality}[word]
                self.g.add((b, OWL.onDataRange if dt else OWL.onClass, target))
            else:
                pred = {"exactly": OWL.cardinality, "min": OWL.minCardinality, "max": OWL.maxCardinality}[word]
            self.g.add((b, pred, n))
            return b
        named = self.cls(e)
        if named is not None:
            return named
        self.warn(f"{subject_name}: dropped unreadable expression: {e[:120]}")
        return None

    def annotations(self, subject: URIRef, body: str, name: str) -> None:
        for item in split_top_level(body):
            m = re.match(r"(\S+)\s+(.+)$", item, re.S)
            if not m:
                self.warn(f"{name}: unreadable annotation: {item[:80]}")
                continue
            key, value = m.group(1).lower(), m.group(2).strip()
            if key in ("rdfs:label", "rdfs:comment", "skos:definition", "skos:preflabel", "skos:altlabel"):   # [CHANGED] + altLabel (synonyms)
                lit = _man_literal(value)
                if lit is None:
                    self.warn(f"{name}: dropped {m.group(1)}, value is not a string literal: {value[:80]}")
                    continue
                pred = {"rdfs:label": RDFS.label, "rdfs:comment": RDFS.comment,
                        "skos:definition": SKOS.definition, "skos:preflabel": SKOS.prefLabel,
                        "skos:altlabel": SKOS.altLabel}[key]
                self.g.add((subject, pred, lit))
            elif key in ("prov:wasderivedfrom", "skos:exactmatch", "skos:closematch", "rdfs:seealso"):
                if not (value.startswith("<") and value.endswith(">")):
                    self.warn(f"{name}: dropped {m.group(1)}, value is not an <IRI>: {value[:80]}")
                    continue
                pred = {"prov:wasderivedfrom": PROV.wasDerivedFrom, "skos:exactmatch": SKOS.exactMatch,
                        "skos:closematch": SKOS.closeMatch, "rdfs:seealso": RDFS.seeAlso}[key]
                self.g.add((subject, pred, URIRef(value[1:-1])))
            else:
                self.warn(f"{name}: unsupported annotation property {m.group(1)}")

    def frame(self, kind: str, name: str, sections: List[Tuple[str, str]]) -> None:
        subject = _man_entity(name)
        if subject is None or subject == OWL.Thing:
            return self.warn(f"dropped {kind} frame with an invalid name: {name[:80]}")
        self.g.add((subject, RDF.type, FRAME_KINDS[kind]))
        self.r.declared.add(subject)
        is_class, is_data = kind == "Class", kind == "DataProperty"
        for section, body in sections:
            items = split_top_level(body)
            if section == "Annotations":
                self.annotations(subject, body, name)
            elif is_class and section in ("SubClassOf", "EquivalentTo"):
                pred = RDFS.subClassOf if section == "SubClassOf" else OWL.equivalentClass
                for item in items:
                    node = self.class_expression(item, name)
                    if node is not None and node != subject:
                        self.g.add((subject, pred, node))
            elif is_class and section == "DisjointWith":
                for item in items:
                    other = self.cls(item)
                    if other is None:
                        self.warn(f"{name}: dropped DisjointWith item that is not a class name: {item[:80]}")
                    elif other != subject:
                        self.g.add((subject, OWL.disjointWith, other))
            elif is_class and section == "HasKey":
                props = [_man_entity(t) for t in re.split(r"[\s,]+", body.strip()) if t]
                if props and all(p is not None for p in props):
                    add_haskey(self.g, subject, props)
                else:
                    self.warn(f"{name}: dropped unreadable HasKey: {body[:80]}")
            elif not is_class and section == "Domain":
                for item in items:
                    d = self.cls(item)
                    if d is None:
                        self.warn(f"{name}: dropped Domain that is not a class name: {item[:80]}")
                    else:
                        self.g.add((subject, RDFS.domain, d))
            elif not is_class and section == "Range":
                for item in items:
                    rng = _man_datatype(item) if is_data else self.cls(item)
                    if rng is None:
                        what = "an XSD datatype" if is_data else "a class name"
                        self.warn(f"{name}: dropped Range that is not {what}: {item[:80]}")
                    else:
                        self.g.add((subject, RDFS.range, rng))
            elif not is_class and section in ("SubPropertyOf", "EquivalentTo", "InverseOf"):
                if section == "InverseOf" and is_data:
                    self.warn(f"{name}: dropped InverseOf on a data property")
                    continue
                pred = {"SubPropertyOf": RDFS.subPropertyOf, "EquivalentTo": OWL.equivalentProperty, "InverseOf": OWL.inverseOf}[section]
                for item in items:
                    other = _man_entity(item)
                    if other is None:
                        self.warn(f"{name}: dropped {section} item that is not a property name: {item[:80]}")
                    elif other != subject:
                        self.g.add((subject, pred, other))
            elif not is_class and section == "Characteristics":
                for item in items:
                    c = CHARACTERISTICS.get(item.strip().lower())
                    if c is None:
                        self.warn(f"{name}: unknown characteristic '{item[:40]}'")
                    else:
                        self.g.add((subject, RDF.type, c))
            elif body.strip():
                self.warn(f"{name}: dropped section {section}, not supported in a {kind} frame")

    def top_level_axiom(self, kind: str, body: str) -> None:
        if kind != "DisjointClasses":
            return self.warn(f"dropped unsupported top-level axiom {kind}")
        classes = [self.cls(t) for t in split_top_level(body)]
        if len(classes) < 2 or any(c is None for c in classes):
            return self.warn(f"dropped unreadable DisjointClasses: {body[:80]}")
        for i, a in enumerate(classes):
            for b in classes[i + 1:]:
                self.g.add((a, OWL.disjointWith, b))


def parse_manchester(text: str) -> ParseResult:
    p = _ManchesterParser()
    frame: Optional[Tuple[str, str]] = None
    sections: List[List[str]] = []
    skipping = False

    def flush() -> None:
        if frame and frame[0] in FRAME_KINDS:
            p.frame(frame[0], frame[1], [(s, b) for s, b in sections])
        elif frame and frame[0] in TOP_LEVEL_AXIOMS:
            p.top_level_axiom(frame[0], frame[1] + " " + " ".join(b for _, b in sections))

    for raw in strip_fences(text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        h = _MAN_HEADER.match(line)
        # a quote still open means this line continues an annotation value, even if it looks like "Class: ..."
        open_quote = bool(sections) and sections[-1][1].replace('\\"', "").count('"') % 2 == 1
        if h and not open_quote:
            flush()
            kind, rest = h.group(1), h.group(2).strip()
            skipping = kind in SKIPPED_FRAMES
            frame, sections = (kind, rest), []
            if kind in TOP_LEVEL_AXIOMS:
                frame, sections = (kind, ""), [["", rest]]
            continue
        if skipping or frame is None:
            if frame is None:
                p.warn(f"dropped line outside any frame: {line[:80]}")
            continue
        s = None if open_quote else _MAN_SECTION.match(line)
        if s:
            sections.append([s.group(1), s.group(2)])
        elif sections:
            sections[-1][1] += " " + line
        else:
            p.warn(f"{frame[1]}: dropped line before any section: {line[:80]}")
    flush()
    return p.r


def parse_llm_ontology(llm_output: str) -> Graph:
    """Kept for callers of the original name: the parsed delta graph only (warnings are dropped)."""
    return parse_manchester(llm_output).graph


def inspect_delta(parsed: ParseResult, core: Graph, table_name: str) -> "ValidationReport":
    """[CHANGED parser] Check the parsed fragment itself before it is merged (not in the original RIGOR).
    Ported from OntoLens rigor.inspect_delta. Errors go back to the Gen-LLM as a correction hint, like graph errors."""
    report = ValidationReport(ok=True, warnings=list(parsed.warnings))
    g = parsed.graph
    if not parsed.declared or len(g) == 0:
        report.add_error("The fragment contained no parsable Class / DataProperty / ObjectProperty frames.")
        return report
    named = lambda graph, t: {s for s in graph.subjects(RDF.type, t) if isinstance(s, URIRef)}
    # a class that is only mentioned (not declared here or in the core) is a typo or an expression used as a name
    known = named(core, OWL.Class) | {c for c in parsed.declared if (c, RDF.type, OWL.Class) in g}
    for c in sorted(parsed.referenced_classes - known):
        report.add_error(f"Class {local_name(c)} is referenced but never declared with a 'Class:' frame "
                         "(and is not in the core ontology)")
    props = (named(core, OWL.ObjectProperty) | named(core, OWL.DatatypeProperty)
             | named(g, OWL.ObjectProperty) | named(g, OWL.DatatypeProperty))
    for p in sorted({o for o in g.objects(None, OWL.onProperty) if isinstance(o, URIRef)} - props):
        report.add_error(f"Restriction uses undeclared property {local_name(p)}")
    for s, o in g.subject_objects(OWL.inverseOf):
        if o not in props:
            report.add_error(f"InverseOf target {local_name(o)} of {local_name(s)} is not a declared property")
    # every element needs provenance: a new element without one is attributed to the table being processed
    for e in sorted(parsed.declared):
        if not list(core.objects(e, PROV.wasDerivedFrom)) and not list(g.objects(e, PROV.wasDerivedFrom)):
            g.add((e, PROV.wasDerivedFrom, URIRef(f"{ONTOLOGY_IRI}/provenance/{table_name}")))
            report.add_warning(f"{local_name(e)}: no provenance, recorded table '{table_name}' as its source")
    return report

# =========================================================
# DETERMINISTIC VALIDATION
# =========================================================

@dataclass
class ValidationReport:
    ok: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def add_error(self, msg: str) -> None:
        self.ok = False
        self.errors.append(msg)

    def add_warning(self, msg: str) -> None:
        self.warnings.append(msg)


def validate_graph_against_rigor(g: Graph, schema: Schema) -> ValidationReport:
    report = ValidationReport(ok=True)

    # Type consistency: no property URI may be both object and datatype property.
    obj_props = set(g.subjects(RDF.type, OWL.ObjectProperty))
    data_props = set(g.subjects(RDF.type, OWL.DatatypeProperty))
    for p in sorted(obj_props & data_props, key=str):
        report.add_error(f"Property {p} is both owl:ObjectProperty and owl:DatatypeProperty")

    # Exactly one domain/range per named property.
    for p in sorted(obj_props | data_props, key=str):
        domains = list(g.objects(p, RDFS.domain))
        ranges = list(g.objects(p, RDFS.range))
        if len(domains) != 1:
            report.add_error(f"Property {p} has {len(domains)} domains, expected exactly 1")
        if len(ranges) != 1:
            report.add_error(f"Property {p} has {len(ranges)} ranges, expected exactly 1")
        if p in data_props and ranges and not str(ranges[0]).startswith(str(XSD)):
            report.add_error(f"Datatype property {p} has non-XSD range {ranges[0]}")
        if p in obj_props and domains and ranges and domains[0] == ranges[0]:
            comments = " ".join(str(c).lower() for c in g.objects(p, RDFS.comment))
            if "recursive" not in comments and "self" not in comments:
                report.add_error(f"Object property {p} is self-referential without explicit recursive justification")

    # Schema coverage and FK correctness from deterministic mapping.
    for table_name, table in schema.items():
        class_uri = uri(to_class_name(table_name))
        if (class_uri, RDF.type, OWL.Class) not in g:
            report.add_error(f"Missing class for table {table_name}")

        fk_cols = {fk.column: fk for fk in table.foreign_keys}
        fk_names = fk_property_names(table_name, schema)   # [CHANGED FK name collision]
        for col in table.columns.values():
            if is_etl_column(col.name):
                continue
            if col.name in fk_cols:
                fk = fk_cols[col.name]
                op = uri(fk_names[fk])   # [CHANGED FK name collision] was object_property_name_for_fk(fk, table_name)
                if (op, RDF.type, OWL.ObjectProperty) not in g:
                    report.add_error(f"Missing ObjectProperty for FK {table_name}.{col.name} -> {fk.references_table}.{fk.references_column}")
                dp = uri(data_property_name(table_name, col.name))
                if (dp, RDF.type, OWL.DatatypeProperty) in g:
                    report.add_error(f"FK column {table_name}.{col.name} also appears as DatatypeProperty {dp}")
            else:
                dp = uri(data_property_name(table_name, col.name))
                if (dp, RDF.type, OWL.DatatypeProperty) not in g:
                    report.add_error(f"Missing DatatypeProperty for non-FK column {table_name}.{col.name}")

        # [CHANGED composite FK] the composite ObjectProperty must exist; an ObjectProperty derived from ONE member
        # column (not itself a single FK) has no R2RML mapping and would stay empty -> warning
        # The parent is NOT required to be in `schema`: this is also called with one table or a partial schema,
        # and the Direct Mapping (built from the full schema) always creates the property. Only a composite FK whose
        # member columns are missing from the table is skipped, exactly as the Direct Mapping skips it.
        for cfk, prop in composite_fk_property_names(table_name, schema).items():
            if not all(c in table.columns for c in cfk.columns):
                continue
            if (uri(prop), RDF.type, OWL.ObjectProperty) not in g:
                report.add_error(f"Missing ObjectProperty {prop} for composite FK {table_name}{list(cfk.columns)} -> "
                                 f"{cfk.references_table}{list(cfk.references_columns)}")
            for c in cfk.columns:
                if c in fk_cols:
                    continue
                src = URIRef(f"{ONTOLOGY_IRI}/provenance/{table_name}/{quote(c)}")
                for op in obj_props:
                    if (op, PROV.wasDerivedFrom, src) in g:
                        report.add_warning(f"ObjectProperty {op} is derived from {table_name}.{c}, one column of a composite FK; "
                                           f"it has no mapping (use {prop})")

    # Annotation/provenance completeness warnings for named classes/properties.
    for elem in set(g.subjects(RDF.type, OWL.Class)) | obj_props | data_props:
        if isinstance(elem, BNode):
            continue
        if not list(g.objects(elem, RDFS.label)):
            report.add_warning(f"Missing rdfs:label for {elem}")
        if not list(g.objects(elem, RDFS.comment)):
            report.add_warning(f"Missing rdfs:comment for {elem}")
        if not list(g.objects(elem, PROV.wasDerivedFrom)):
            report.add_warning(f"Missing prov:wasDerivedFrom for {elem}")

    return report


def merge_graph_strict(core: Graph, delta: Graph) -> None:
    """Merge delta, replacing duplicate labels/comments from same subject only by union semantics."""
    core += delta

# =========================================================
# MAIN PIPELINE
# =========================================================

def run_semantic_enrichment(
    schema: Schema,
    docs_path: Path | str = DOCS_PATH,
    ontology_path: Path | str = ONTOLOGY_PATH,
    core_owl_path: Path | str = CORE_OWL_PATH,
    output_path: Path | str = OUTPUT_PATH,
    direct_mappings_dir: Path | str = DIRECT_MAPPINGS_DIR,
    model: str = DEFAULT_MODEL,
    use_llm: bool = True,
) -> None:
    print("=" * 70)
    print("RIGOR")
    print("=" * 70)

    output_path = Path(output_path)
    direct_mappings_dir = Path(direct_mappings_dir)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    direct_mappings_dir.mkdir(parents=True, exist_ok=True)

    print("\n1. Loading and cleaning schema...")
    print(f"   {len(schema)} tables after schema load")

    print("\n2. Initialising local embedding model...")
    _ = embed_texts(["warmup"])
    print(f"   Model: {EMBED_MODEL_NAME}")

    print("\n3. Building document FAISS index...")
    docs = load_text_documents(docs_path)
    doc_chunks: List[str] = []
    for filename, content in docs.items():
        for chunk in chunk_text(content):
            doc_chunks.append(f"[{filename}]\n{chunk}")
    doc_index = build_faiss_index_from_embeddings(embed_texts(doc_chunks)) if doc_chunks else None
    print(f"   Indexed {len(doc_chunks)} document chunks")

    print("\n4. Building external ontology FAISS index...")
    onto_chunks = load_external_ontologies(ontology_path)
    onto_index = build_faiss_index_from_embeddings(embed_texts(onto_chunks)) if onto_chunks else None
    print(f"   Indexed {len(onto_chunks)} ontology chunks")

    print("\n5. Loading seed core ontology...")
    core = Graph()
    ensure_namespaces(core)
    core_owl_path = Path(core_owl_path)
    if core_owl_path.exists():
        try:
            core.parse(str(core_owl_path), format="xml")
            ensure_namespaces(core)
            print(f"   Loaded {len(core)} seed triples from {core_owl_path}")
        except Exception as e:
            print(f"   Warning: failed to load seed core ontology: {e}")
    else:
        print("   No seed core ontology found; starting with an empty core")

    gen_llm: Optional[OntologyLLM] = None
    judge_llm: Optional[JudgeLLM] = None
    if use_llm:
        print("\n6. Initialising LLM clients...")
        api_key = os.getenv("ANTHROPIC_API_KEY")   # [CHANGED] was OPENROUTER_API_KEY
        if not api_key:
            print("   ANTHROPIC_API_KEY is not set; continuing in deterministic Direct Mapping only mode")
            use_llm = False
        else:
            llm_client = ClaudeLLM(api_key, model=model)
            gen_llm = OntologyLLM(llm_client)
            judge_llm = JudgeLLM(llm_client)
            print(f"   Model: {model}")

    print("\n7. Computing FK-guided traversal order...")
    traversal_order = traverse_schema_fk_order(schema)
    for i, t in enumerate(traversal_order, 1):
        print(f"   {i}. {t}")

    print("\n8. Processing tables...")
    for idx, table_name in enumerate(traversal_order, start=1):
        print(f"\n{'=' * 60}")
        print(f"[{idx}/{len(traversal_order)}] {table_name}")
        print(f"{'=' * 60}")

        try:
            retrieval_query = build_retrieval_query(table_name, schema)
            print(f"   Retrieval query: {retrieval_query}")

            # A. Deterministic Direct Mapping: merged first to guarantee coverage.
            dm_graph = direct_mapping_graph_for_table(table_name, schema)
            merge_graph_strict(core, dm_graph)
            dm_text = render_direct_mapping_manchester(table_name, schema)
            dm_file = direct_mappings_dir / f"{table_name}_direct.owl"
            dm_file.write_text(dm_text, encoding="utf-8")
            print(f"   Direct mapping merged and saved: {dm_file}")

            # B. Retrieve context from current O_t, docs, and external ontologies.
            core_chunks = build_core_ontology_chunks(core)
            core_index = build_faiss_index_from_embeddings(embed_texts(core_chunks)) if core_chunks else None
            core_ctx = retrieve_top_k(retrieval_query, core_index, core_chunks, k=3) if core_index is not None else []
            docs_ctx = retrieve_top_k(retrieval_query, doc_index, doc_chunks, k=3) if doc_index is not None else []
            onto_ctx = retrieve_top_k(retrieval_query, onto_index, onto_chunks, k=3) if onto_index is not None else []
            print(f"   Retrieved {len(core_ctx)} core chunks, {len(docs_ctx)} doc chunks, {len(onto_ctx)} external chunks")

            schema_str = cleaned_schema_json_for_table(table_name, schema)
            fk_str = format_foreign_keys(table_name, schema)
            core_text = "\n\n".join(core_ctx) if core_ctx else "None"
            doc_text = "\n\n".join(docs_ctx) if docs_ctx else "None"
            ext_text = "\n\n".join(onto_ctx) if onto_ctx else "None"

            
            # C. Optional LLM enrichment, Judge validation, deterministic validation, and retry.
            if use_llm and gen_llm and judge_llm:
                correction_hint = ""
                accepted_delta_graph = None

                for attempt in range(1, MAX_JUDGE_RETRIES + 2):
                    print(f"   Gen-LLM enrichment attempt {attempt}...")

                    delta_raw = gen_llm.generate(
                        table_name=table_name,
                        direct_mapping=dm_text,
                        schema_str=schema_str,
                        foreign_keys_str=fk_str,
                        documents=doc_text,
                        core_context=core_text,
                        external_context=ext_text,
                        correction_hint=correction_hint,
                    )

                    if not delta_raw:
                        correction_hint = (
                            "The previous Gen-LLM response was empty. "
                            "Return a valid Manchester Syntax delta ontology."
                        )
                        continue

                    print(f"   Judge-LLM validation attempt {attempt}...")
                    verdict = judge_llm.judge(
                        table_name=table_name,
                        direct_mapping=dm_text,
                        delta_ontology=delta_raw,
                        schema_context=schema_str,
                        foreign_keys_str=fk_str,
                        core_context=core_text,
                    )

                    print(f"   Decision: {verdict['decision']}")

                    if verdict["critical"]:
                        for issue in verdict["critical"]:
                            print(f"     Critical: {issue}")

                    # Judge rejected: send Judge critical issues back to Gen-LLM.
                    if verdict["decision"] == "REJECTED":
                        correction_hint = (
                            "The previous attempt was rejected by the Judge-LLM. "
                            "Fix ALL of these critical issues:\n"
                            + "\n".join(f"- {x}" for x in verdict["critical"])
                        )
                        continue

                    # Judge approved or corrected: choose the fragment to parse.
                    accepted_text = (
                        verdict["corrected"]
                        if verdict["decision"] == "APPROVED_WITH_CORRECTIONS" and verdict["corrected"]
                        else delta_raw
                    )

                    # Parse and run deterministic graph validation before merge.
                    # [CHANGED parser] new parser + inspect_delta(): the fragment itself is checked first (nothing
                    # parsable, undeclared classes/properties); its errors go back to the Gen-LLM like graph errors.
                    parsed = parse_manchester(accepted_text)
                    delta_graph = parsed.graph
                    report = inspect_delta(parsed, core, table_name)
                    if report.warnings:
                        print(f"   Parser/inspection warnings: {len(report.warnings)}")
                        for w in report.warnings[:10]:
                            print(f"     ~ {w}")

                    if report.ok:
                        candidate = Graph()
                        ensure_namespaces(candidate)
                        candidate += core
                        candidate += delta_graph

                        # Important: validate only tables processed so far, not future tables.
                        processed_schema = {
                            t: schema[t]
                            for t in traversal_order[:idx]
                        }

                        structural = validate_graph_against_rigor(candidate, processed_schema)
                        for err in structural.errors:
                            report.add_error(err)

                    if report.ok:
                        accepted_delta_graph = delta_graph
                        print(f"   Deterministic graph validation passed")
                        break

                    # Deterministic validation failed: send those errors back to Gen-LLM.
                    print("   Deterministic graph validation failed:")
                    for err in report.errors[:20]:
                        print(f"     - {err}")

                    correction_hint = (
                        "The previous fragment passed or was corrected by the Judge-LLM, "
                        "but failed deterministic RDF graph validation after parsing. "
                        "Fix ALL of these structural errors:\n"
                        + "\n".join(f"- {x}" for x in report.errors[:20])
                        + "\nReturn only corrected Manchester Syntax."
                    )

                if accepted_delta_graph is not None:
                    merge_graph_strict(core, accepted_delta_graph)
                    print(f"   Delta merged: {len(accepted_delta_graph)} triples")
                else:
                    print("   No valid semantic delta after retries; deterministic mapping retained")
            table_report = validate_graph_against_rigor(core, {table_name: schema[table_name]})
            if not table_report.ok:
                raise RuntimeError("Post-table validation failed:\n" + "\n".join(table_report.errors))
            if table_report.warnings:
                print(f"   Warnings: {len(table_report.warnings)} annotation/provenance warnings")

            n_cls = len(set(core.subjects(RDF.type, OWL.Class)))
            n_dp = len(set(core.subjects(RDF.type, OWL.DatatypeProperty)))
            n_op = len(set(core.subjects(RDF.type, OWL.ObjectProperty)))
            print(f"   Core now has {n_cls} classes, {n_dp} data properties, {n_op} object properties")

        except Exception as e:
            print(f"   ERROR processing {table_name}: {e}")
            raise

    print("\n9. Final deterministic RIGOR validation...")
    final_report = validate_graph_against_rigor(core, schema)
    if not final_report.ok:
        print("   Final validation failed:")
        for err in final_report.errors:
            print(f"     - {err}")
        raise RuntimeError("Final ontology failed deterministic RIGOR validation")
    if final_report.warnings:
        print(f"   Final validation passed with {len(final_report.warnings)} warnings")
        for warn in final_report.warnings[:20]:
            print(f"     Warning: {warn}")
        if len(final_report.warnings) > 20:
            print(f"     ... {len(final_report.warnings) - 20} more warnings")
    else:
        print("   Final validation passed with no warnings")

    print("\n10. Saving final ontology...")
    ensure_namespaces(core)
    core.add((URIRef(ONTOLOGY_IRI), RDF.type, OWL.Ontology))
    core.add((URIRef(ONTOLOGY_IRI), PROV.generatedAtTime, Literal(datetime.now(timezone.utc).isoformat(), datatype=XSD.dateTime)))
    core.serialize(str(output_path), format="xml")
    print(f"\nDone -> {output_path} ({len(core)} triples)")
    print("=" * 70)

# =========================================================
# ENTRY POINT
# =========================================================

# [CHANGED] The entry point below is new: it reads a YAML config (see config/<db>/<db>.yaml) instead of the module-level
# path constants above, and passes everything to run_semantic_enrichment(), whose code is unchanged.
# No logging is added: only the print() output app.py already has.
def main(argv: Optional[Sequence[str]] = None) -> None:
    import argparse
    import shutil
    import sys
    import tempfile
    import yaml

    ap = argparse.ArgumentParser(description="RIGOR: SQL schema -> enriched OWL ontology (settings come from a YAML file)")
    ap.add_argument("--config", required=True, help="YAML config, e.g. config/synthea/synthea.yaml")
    a = ap.parse_args(argv)
    cfg = yaml.safe_load(Path(a.config).read_text(encoding="utf-8")) or {}

    here = Path(__file__).resolve().parent
    db = cfg.get("db")
    if not db:
        sys.exit("config: 'db' is required (e.g. works_cycles)")
    log_path = here.parent.parent.parent / "log" / db / "rigor.log"   # [CHANGED] everything printed is also written to <project>/log/<db>/rigor.log (overwritten each run)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "w", encoding="utf-8")

    class Tee:
        def __init__(self, stream):
            self.stream = stream

        def write(self, text):
            self.stream.write(text)
            log_file.write(text)
            log_file.flush()

        def flush(self):
            self.stream.flush()

        def isatty(self):
            return False

    sys.stdout, sys.stderr = Tee(sys.stdout), Tee(sys.stderr)
    data_dir = here   # [CHANGED] results go straight into the "gen ontology" folder (no run folder)
    owl_out, ttl_out = data_dir / f"{db}.owl", data_dir / f"{db}.r2rml"
    model = cfg.get("model", DEFAULT_MODEL)
    r2rml_mode = cfg.get("r2rml") or "generate"   # [CHANGED] R2RML is always generated (no 'off'); 'all' also validates it
    if r2rml_mode not in ("generate", "all"):
        sys.exit("config: 'r2rml' must be generate | all")
    try:   # [CHANGED] take ANTHROPIC_API_KEY from the project's .env (<project>/.env = two folders above this file); a real env var wins
        from dotenv import load_dotenv
        load_dotenv(here.parent.parent.parent / ".env")
    except ImportError:
        pass
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set - nothing was created (put ANTHROPIC_API_KEY=... in the project's .env or export it)")
    for f in (owl_out, ttl_out):
        if f.exists():
            sys.exit(f"{f} already exists - delete or rename it first (results are never overwritten)")
    out = Path(tempfile.mkdtemp(prefix=f"rigor_{db}_"))   # intermediate files only (direct_mappings/, no_seed.owl); removed at the end

    print(f"\nReading schema for '{db}' from Oracle...")
    from ontology_ver2.connector.oracle import build_schema as oracle_build_schema
    raw = oracle_build_schema(db, service=cfg.get("oracle_service"))

    if cfg.get("tables"):   # optional FK-closed subset of tables
        sub = {t: raw[t] for t in cfg["tables"]}
        missing = {fk["references_table"] for t in sub.values()
                   for fk in t.get("foreign_keys", []) + t.get("composite_foreign_keys", [])} - set(sub)   # [CHANGED composite FK]
        if missing:
            sys.exit(f"'tables' is not FK-closed, add: {sorted(missing)}")
        raw = sub
    schema = schema_from_raw(raw)

    global MAX_JUDGE_RETRIES, EFFORT
    MAX_JUDGE_RETRIES = int(cfg.get("max_judge_retries", MAX_JUDGE_RETRIES))
    EFFORT = cfg.get("effort") or None

    # docs / ontologies: null -> empty folders (no RAG documents, no external ontologies)
    empty = Path(tempfile.mkdtemp(prefix="rigor_empty_"))
    docs_path, onto_path = cfg.get("docs") or empty, cfg.get("ontologies") or empty

    try:
        run_semantic_enrichment(
            schema=schema, docs_path=docs_path, ontology_path=str(onto_path),
            core_owl_path=out / "no_seed.owl", output_path=owl_out,
            direct_mappings_dir=out / "direct_mappings", model=model, use_llm=True)
    finally:
        shutil.rmtree(empty, ignore_errors=True)

    try:
        import r2rml   # after RIGOR finished, so the OWL is kept even if this step fails
        r2rml.generate(db, owl_out, ttl_out, schema, raw)
        if r2rml_mode == "all":
            r2rml.validate(owl_out, ttl_out, out / "data.nt", raw, cfg.get("db_url") or r2rml.default_db_url(db))
    finally:
        (ttl_out.with_suffix(".report.json")).unlink(missing_ok=True)   # r2rml.generate also writes a report json; not kept
        shutil.rmtree(out, ignore_errors=True)
    print(f"\nOWL -> {owl_out}\nR2RML -> {ttl_out}")

    if cfg.get("check"):   # [CHANGED] optional: check_ontology.py 를 바로 이어서 돌린다
        print(f"\nChecking OWL/R2RML coverage for '{db}'...")
        import check_ontology
        problems = check_ontology.main(db, owl_out, ttl_out)
        print(f"\ncheck_ontology: {len(problems)}건 문제" if problems else "\ncheck_ontology: 문제 없음")

    # [CHANGED] last step: load the OWL (real triples) and the R2RML (RDF view) into Oracle's RDF graph.
    # "save RDF oracle.py" has spaces in its name, so it is loaded by path. Existing graphs are dropped and reloaded.
    print(f"\nLoading into Oracle RDF graph for '{db}'...")
    import importlib.util
    spec = importlib.util.spec_from_file_location("save_rdf_oracle", here / "save RDF oracle.py")
    save_rdf_oracle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(save_rdf_oracle)
    save_rdf_oracle.load(db, owl_out, ttl_out, service=cfg.get("oracle_service"),
                         network_name=cfg.get("rdf_network") or save_rdf_oracle.DEFAULT_NETWORK,
                         tablespace=cfg.get("rdf_tablespace") or save_rdf_oracle.DEFAULT_TABLESPACE)


if __name__ == "__main__":
    sys.modules.setdefault("app", sys.modules[__name__])  # [CHANGED] helpers that `import app` get this running module
    main()

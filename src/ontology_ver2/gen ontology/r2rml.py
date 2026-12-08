"""
RIGOR ontology + live Oracle schema -> W3C R2RML mapping (Turtle), and execution / validation of that mapping.
RIGOR itself has no R2RML export; this is new code. The schema is read directly from Oracle via
ontology_ver2.connector.oracle.build_schema() - no schema JSON file involved.

    python r2rml.py generate --db works_cycles ONTOLOGY_OWL OUT_TTL [--service NAME]
    python r2rml.py validate --db works_cycles ONTOLOGY_OWL MAPPING_TTL OUT_NT [--service NAME] [--db-url URL]
    python r2rml.py all      --db works_cycles ONTOLOGY_OWL OUT_TTL OUT_NT      (generate, then validate that mapping)

--service defaults to .env's ORACLE_SERVICE. --db-url (validate/all; morph-kgc + row counts) is a SQLAlchemy URL and
defaults to the same Oracle database (oracle+oracledb, .env's ORACLE_* credentials).

The mapping is written for Oracle (loaded by "save RDF oracle.py" as an Oracle RDF view):
  - every table / column name is double-quoted. Oracle folds unquoted names to UPPER case, and the tables here
    have mixed-case names ("ProductVendor", "rowguid"), so an unquoted name is not found (ORA-00942 / ORA-13199).
  - SQL inside rr:sqlQuery is Oracle SQL (STANDARD_HASH, TO_CHAR, t.*).

generate - Rules
  1. One rr:TriplesMap per table: rr:tableName, subject IRI template <BASE><table>/{pk1}/{pk2}..., rr:class = the
     table's class. Class / property names come from app.py's own naming functions (to_class_name,
     data_property_name, fk_property_names), i.e. the Direct Mapping IRIs that the current app.py merges
     into the core ontology before any LLM step - so they exist in the ontology (checked; missing ones are reported).
  2. Non-FK column -> rr:predicate <DM data property>, rr:column, rr:datatype = the ontology's rdfs:range
     (taken from the ontology as published, even when it does not fit the stored values - see the validate step below).
  3. FK column -> rr:predicate <DM object property>, object = IRI template of the referenced table's row
     (every FK in this schema references the parent's primary key; a NULL FK produces no triple).
  5. Text column whose ontology range is xsd:dateTime (set by connector.oracle.build_schema value typing): mapped by its OWN TriplesMap
     whose rr:sqlQuery selects only the key columns and replace(col, ' ', 'T') AS col__iso WHERE col IS NOT NULL,
     so "2005-05-24 22:53:30.0" becomes a valid xsd:dateTime lexical form; the subject template is the table's,
     so the triples attach to the same instances. The table's main TriplesMap keeps rr:tableName: morph-kgc turns
     NULLs into "None" and NULL-able integers into "9450.0" for rr:sqlQuery sources, so the query is kept minimal.
     The database is not modified. With the unmodified RIGOR ontology no column qualifies (identical to rule 2).
  4. Properties added by the LLM whose prov:wasDerivedFrom points to a column <BASE>/provenance/<table>/<column>:
       DatatypeProperty                         -> extra predicate on the same column (alias)
       ObjectProperty, same direction as the FK  -> extra predicate on the same FK (alias)
       ObjectProperty, reversed (domain = parent) -> separate TriplesMap: subject = parent row, object = child row
     anything else is listed as "not mapped".

validate - executes the mapping with morph-kgc and checks the result
Checks
  rows      instances per class == rows per table (composite keys included)
  vocab     every predicate / class used is declared in the ontology
  links     every object IRI produced by an FK points to an existing subject (referential integrity in RDF)
  datatype  literals that are ill-typed for their rr:datatype (rdflib Literal.ill_typed), per predicate + example
  domain    subjects of a DM property are instances of the property's rdfs:domain
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote  # [CHANGED] decode percent-encoded column names in provenance IRIs

from rdflib import Graph, Literal, Namespace, OWL, RDF, RDFS, URIRef, XSD

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from ontology_ver2.connector.oracle import connection_settings, qualified_table, quote_identifier
from ontology_ver2.rdf import load_graph

import app  # noqa: E402  (naming functions only, unmodified)

PROV = Namespace("http://www.w3.org/ns/prov#")
ONT = app.ONTOLOGY_IRI + "#"
RES = "http://example.org/{db}/resource/"
MAP = "http://example.org/{db}/mapping#"


def default_db_url(service=None) -> str:
    from urllib.parse import quote_plus
    cfg = connection_settings(service)
    return (
        f"oracle+oracledb://{quote_plus(cfg['user'])}:{quote_plus(cfg['password'])}"
        f"@{cfg['host']}:{cfg['port']}/?service_name={quote_plus(cfg['service_name'])}"
    )


# ---------------------------------------------------------------------------------------------------- generate

def esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


# Every table / column name is double-quoted in rr:tableName, rr:column and {templates}: Oracle folds unquoted names
# to UPPER case, so an unquoted "rowguid" would be looked up as ROWGUID. A quoted name is matched exactly.
# Tables without a primary key get a row id = md5 of all values, served through an rr:sqlQuery (see rowid_expr).
def q(name: str) -> str:
    return quote_identifier(name)


def rowid_expr(cols) -> str:
    # md5 of all values as hex + counter. STANDARD_HASH gives RAW -> RAWTOHEX; in Oracle NULL || 'x' = 'x'
    h = "STANDARD_HASH(" + " || '|' || ".join(f"TO_CHAR({q(c)})" for c in cols) + ", 'MD5')"
    return f"RAWTOHEX({h}) || '_' || TO_CHAR(ROW_NUMBER() OVER (PARTITION BY {h} ORDER BY NULL))"   # identical rows stay separate


def build(schema: dict, raw: dict, onto_path: Path, db: str) -> tuple[str, dict]:
    res, mapns = RES.format(db=db), MAP.format(db=db)
    sch = schema
    g = load_graph(onto_path)
    props = {str(p) for p in g.subjects(RDF.type, OWL.DatatypeProperty)} | {str(p) for p in g.subjects(RDF.type, OWL.ObjectProperty)}
    classes = {str(c) for c in g.subjects(RDF.type, OWL.Class)}
    rng = lambda p: next((str(o) for o in g.objects(URIRef(p), RDFS.range)), None)
    pk = {t: [c.name for c in tb.columns.values() if c.primary_key] for t, tb in sch.items()}
    keyless = {t for t in sch if not pk[t]}                       # no PK -> row id column "_rowid"
    keys = lambda t: pk[t] or ["_rowid"]
    tmpl = lambda t, cols=None: res + t + "/" + "/".join("{%s}" % q(c) for c in (cols or keys(t)))

    def source(t):
        return qualified_table(t, raw[t])

    def logical(t: str) -> str:
        if t not in keyless:
            return f'[ rr:tableName "{esc(source(t))}" ]'
        return f'[ rr:sqlQuery "{esc(row_source(t))}" ]'

    def row_source(t):
        return f'SELECT t.*, {rowid_expr(sch[t].columns)} AS {q("_rowid")} FROM {source(t)} t'

    def date_expression(t, c, dt):
        column = q(c)
        meta = raw[t]["columns"][c]
        native = meta.get("oracle_type")
        if dt == str(XSD.dateTime):
            if native == "DATE":
                return f"""TO_CHAR({column}, 'YYYY-MM-DD"T"HH24:MI:SS')"""
            if native == "TIMESTAMP":
                return f"""TO_CHAR({column}, 'YYYY-MM-DD"T"HH24:MI:SS.FF')"""
            if native == "TIMESTAMP WITH TIME ZONE":
                return f"""TO_CHAR({column}, 'YYYY-MM-DD"T"HH24:MI:SS.FFTZH:TZM')"""
            if native == "TIMESTAMP WITH LOCAL TIME ZONE":
                return f"""TO_CHAR(({column} AT TIME ZONE '+00:00'), 'YYYY-MM-DD"T"HH24:MI:SS.FFTZH:TZM')"""
            if meta.get("type_inferred"):
                return f"REPLACE({column}, ' ', 'T')"
        if native in {"INTERVAL YEAR TO MONTH", "INTERVAL DAY TO SECOND"}:
            return f"TO_CHAR({column})"
        if native == "XMLTYPE":
            return f"XMLSERIALIZE(CONTENT {column} AS CLOB)"
        return None

    def matches_parent_key(fk):
        return pk.get(fk.references_table) == [fk.references_column]

    report = {"triples_maps": 0, "dm_predicates": 0, "missing_in_ontology": [], "llm_alias": [], "llm_inverse": [],
              "llm_not_mapped": [], "fk_not_mapped": [], "datatypes": {}, "iso_datetime_columns": []}
    # [CHANGED composite FK] "composite_fk" / "composite_fk_not_mapped" are added only when used, so the report of a
    # database without composite FKs is unchanged
    out = ["@prefix rr: <http://www.w3.org/ns/r2rml#> .", "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .",
           f"@prefix : <{ONT}> .", f"@prefix map: <{mapns}> .", ""]

    # provenance index: column -> LLM-added properties derived from it
    prov_cols: dict = {}
    for p in props:
        for o in g.objects(URIRef(p), PROV.wasDerivedFrom):
            m = re.search(r"/provenance/([^/#]+)/([^/#]+)$", str(o))
            # [CHANGED] app.py now percent-encodes the column in provenance IRIs (space -> %20): decode it back
            col_name = unquote(m.group(2)) if m else None
            if m and m.group(1) in sch and col_name in sch[m.group(1)].columns:
                prov_cols.setdefault((m.group(1), col_name), set()).add(p)

    for t, tb in sch.items():
        cls = str(app.uri(app.to_class_name(t)))
        if cls not in classes:
            report["missing_in_ontology"].append(cls)
        fks = {fk.column: fk for fk in tb.foreign_keys}
        fk_names = app.fk_property_names(t, sch)   # [CHANGED FK name collision] same names as app.py's Direct Mapping
        poms, extra_maps, iso = [], [], []
        for col in tb.columns.values():
            c = col.name
            if c in fks:
                fk = fks[c]
                dm = str(app.uri(fk_names[fk]))
                if not matches_parent_key(fk):
                    report["fk_not_mapped"].append(
                        f"{t}.{c} -> {fk.references_table}.{fk.references_column}: "
                        "parent's entire primary key is required by the IRI template"
                    )
                    continue
                obj = f'[ rr:template "{esc(tmpl(fk.references_table, [c]))}" ; rr:termType rr:IRI ]'
            else:
                dm = str(app.uri(app.data_property_name(t, c)))
                dt = rng(dm) or str(col.xsd_type)
                report["datatypes"][f"{t}.{c}"] = dt.split("#")[-1]
                expression = date_expression(t, c, dt)
                if expression:
                    iso.append((c, dm, dt, expression))
                    if dt == str(XSD.dateTime):
                        report["iso_datetime_columns"].append(f"{t}.{c}")
                    for p in sorted(prov_cols.get((t, c), set()) - {dm}):
                        if (URIRef(p), RDF.type, OWL.DatatypeProperty) in g:
                            alias_dt = rng(p) or dt
                            alias_expr = date_expression(t, c, alias_dt)
                            if alias_expr:
                                iso.append((c, p, alias_dt, alias_expr))
                                report["llm_alias"].append(f"{t}.{c} -> {p.split('#')[-1]}")
                            else:
                                report["llm_not_mapped"].append(f"{t}.{c} -> {p.split('#')[-1]} (incompatible type)")
                        else:
                            report["llm_not_mapped"].append(f"{t}.{c} -> {p.split('#')[-1]} (ObjectProperty on non-FK)")
                    if dm not in props:
                        report["missing_in_ontology"].append(dm)
                    report["dm_predicates"] += 1
                    continue
                obj = f'[ rr:column "{esc(q(c))}" ; rr:datatype <{dt}> ]'
            if dm not in props:
                report["missing_in_ontology"].append(dm)
            poms.append(f"    rr:predicateObjectMap [ rr:predicate <{dm}> ; rr:objectMap {obj} ]")
            report["dm_predicates"] += 1
            for p in sorted(prov_cols.get((t, c), set()) - {dm}):
                kind_op = (URIRef(p), RDF.type, OWL.ObjectProperty) in g
                dom = {str(x) for x in g.objects(URIRef(p), RDFS.domain)}
                rgs = {str(x) for x in g.objects(URIRef(p), RDFS.range)}
                if not kind_op and c not in fks:
                    dt = rng(p) or str(col.xsd_type)
                    poms.append(f'    rr:predicateObjectMap [ rr:predicate <{p}> ; rr:objectMap [ rr:column "{esc(q(c))}" ; rr:datatype <{dt}> ] ]')
                    report["llm_alias"].append(f"{t}.{c} -> {p.split('#')[-1]}")
                elif kind_op and c in fks:
                    parent_cls = str(app.uri(app.to_class_name(fks[c].references_table)))
                    if dom <= {cls} and rgs <= {parent_cls}:
                        poms.append(f"    rr:predicateObjectMap [ rr:predicate <{p}> ; rr:objectMap {obj} ]")
                        report["llm_alias"].append(f"{t}.{c} -> {p.split('#')[-1]}")
                    elif dom <= {parent_cls} and rgs <= {cls}:
                        name = f"map:TM_{t}__inv__{p.split('#')[-1]}"
                        extra_maps.append(
                            f"{name} a rr:TriplesMap ;\n"
                            f"    rr:logicalTable {logical(t)} ;\n"
                            f"    rr:subjectMap [ rr:template \"{esc(tmpl(fks[c].references_table, [c]))}\" ] ;\n"
                            f"    rr:predicateObjectMap [ rr:predicate <{p}> ; rr:objectMap [ rr:template \"{esc(tmpl(t))}\" ; rr:termType rr:IRI ] ] .\n")
                        report["llm_inverse"].append(f"{t}.{c} -> {p.split('#')[-1]} (parent -> child)")
                    else:
                        report["llm_not_mapped"].append(f"{t}.{c} -> {p.split('#')[-1]} (domain/range do not fit the FK)")
                else:
                    report["llm_not_mapped"].append(f"{t}.{c} -> {p.split('#')[-1]} ({'ObjectProperty on non-FK' if kind_op else 'DatatypeProperty on FK'})")
        # [CHANGED composite FK] one ObjectProperty per composite FK. The object IRI is the PARENT's subject template
        # filled with the child's columns, so the child columns are put in the parent's PK order. Only FKs whose
        # referenced columns are exactly the parent's PK (same types) can be built this way; others are reported.
        for cfk, name in app.composite_fk_property_names(t, sch).items():
            parent = cfk.references_table
            dm = str(app.uri(name))
            label = f"{t}{list(cfk.columns)} -> {parent}{list(cfk.references_columns)}"
            if parent not in sch:
                report.setdefault("composite_fk_not_mapped", []).append(f"{label} (parent table not in the schema)")
                continue
            if set(cfk.references_columns) != set(pk[parent]) or len(cfk.references_columns) != len(pk[parent]):
                report.setdefault("composite_fk_not_mapped", []).append(f"{label} (referenced columns are not the parent's PK)")
                continue
            child_of = dict(zip(cfk.references_columns, cfk.columns))
            if any(tb.columns[child_of[k]].xsd_type != sch[parent].columns[k].xsd_type for k in pk[parent]):
                report.setdefault("composite_fk_not_mapped", []).append(f"{label} (child/parent column types differ: IRIs would not match)")
                continue
            if dm not in props:
                report["missing_in_ontology"].append(dm)
            obj = f'[ rr:template "{esc(tmpl(parent, [child_of[k] for k in pk[parent]]))}" ; rr:termType rr:IRI ]'
            poms.append(f"    rr:predicateObjectMap [ rr:predicate <{dm}> ; rr:objectMap {obj} ]")
            report.setdefault("composite_fk", []).append(f"{label} as {name}")
            src = URIRef(app.composite_fk_provenance(t, cfk))   # LLM properties derived from this FK: not mapped yet
            for p in sorted(p for p in props if p != dm and (URIRef(p), PROV.wasDerivedFrom, src) in g):
                report["llm_not_mapped"].append(f"{t}{list(cfk.columns)} -> {p.split('#')[-1]} (derived from a composite FK)")
            report["dm_predicates"] += 1
        for c, predicate, dt, expression in iso:
            keys_sql = ", ".join(q(k) for k in keys(t))
            table_sql = source(t) if t not in keyless else f"({row_source(t)})"
            alias = q("_value_" if "_value" in keys(t) else "_value")
            sql = f"SELECT {keys_sql}, {expression} AS {alias} FROM {table_sql} WHERE {q(c)} IS NOT NULL"
            local = app.safe_local_name(predicate.rsplit("#", 1)[-1])
            extra_maps.append(
                f'map:TM_{t}__value__{local} a rr:TriplesMap ;\n'
                f'    rr:logicalTable [ rr:sqlQuery "{esc(sql)}" ] ;\n'
                f'    rr:subjectMap [ rr:template "{esc(tmpl(t))}" ] ;\n'
                f'    rr:predicateObjectMap [ rr:predicate <{predicate}> ; '
                f'rr:objectMap [ rr:column "{esc(alias)}" ; rr:datatype <{dt}> ] ] .\n'
            )
        logical_t = logical(t)
        out.append(f"map:TM_{t} a rr:TriplesMap ;\n    rr:logicalTable {logical_t} ;\n"
                   f"    rr:subjectMap [ rr:template \"{esc(tmpl(t))}\" ; rr:class <{cls}> ]"
                   + (" ;\n" + " ;\n".join(poms) if poms else "") + " .\n")
        out += extra_maps
        report["triples_maps"] += 1 + len(extra_maps)

    # LLM object property whose provenance is a whole table (e.g. film -> category via film_category):
    # the table is a link table with one FK to the domain's table and one to the range's table -> one TriplesMap from that table.
    cls_table = {str(app.uri(app.to_class_name(t))): t for t in sch}
    for p in sorted(p for p in props if (URIRef(p), RDF.type, OWL.ObjectProperty) in g):
        pv = [m.group(1) for o in g.objects(URIRef(p), PROV.wasDerivedFrom)
              for m in [re.search(r"/provenance/([^/#]+)$", str(o))] if m]
        dom = next((cls_table.get(str(x)) for x in g.objects(URIRef(p), RDFS.domain)), None)
        rgs = next((cls_table.get(str(x)) for x in g.objects(URIRef(p), RDFS.range)), None)
        if len(pv) != 1 or pv[0] not in sch or not dom or not rgs:
            continue
        t = pv[0]
        to_dom = [fk.column for fk in sch[t].foreign_keys if fk.references_table == dom and matches_parent_key(fk)]
        to_rng = [fk.column for fk in sch[t].foreign_keys if fk.references_table == rgs and matches_parent_key(fk)]
        name = p.split("#")[-1]
        if dom != rgs and len(to_dom) == 1 and len(to_rng) == 1:
            out.append(f"map:TM_{t}__link__{name} a rr:TriplesMap ;\n"
                       f"    rr:logicalTable {logical(t)} ;\n"
                       f"    rr:subjectMap [ rr:template \"{esc(tmpl(dom, [to_dom[0]]))}\" ] ;\n"
                       f"    rr:predicateObjectMap [ rr:predicate <{p}> ; rr:objectMap [ rr:template \"{esc(tmpl(rgs, [to_rng[0]]))}\" ; rr:termType rr:IRI ] ] .\n")
            report["llm_link_table"] = report.get("llm_link_table", []) + [f"{t} -> {name}"]
            report["triples_maps"] += 1
        else:
            report["llm_not_mapped"].append(f"{t} -> {name} (link table: cannot pick one FK per side)")
    return "\n".join(out), report


def generate(db: str, onto_path: Path, out_p: Path, schema: dict, raw: dict) -> None:
    ttl, rep = build(schema, raw, onto_path, db)
    Graph().parse(data=ttl, format="turtle")  # syntax check
    out_p.write_text(ttl, encoding="utf-8")
    (out_p.with_suffix(".report.json")).write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(f"-> {out_p}: {rep['triples_maps']} TriplesMaps, {rep['dm_predicates']} DM predicate maps, "
          f"{len(rep['llm_alias'])} LLM aliases, {len(rep['llm_inverse'])} LLM inverse maps, {len(rep.get('llm_link_table', []))} LLM link-table maps, "
          f"{len(rep['llm_not_mapped'])} LLM properties not mapped, {len(rep['missing_in_ontology'])} DM IRIs missing in ontology"
          + (f", {len(rep.get('composite_fk', []))} composite FK maps" if "composite_fk" in rep or "composite_fk_not_mapped" in rep else "")
          + (f", {len(rep['composite_fk_not_mapped'])} composite FKs NOT mapped: {rep['composite_fk_not_mapped']}" if "composite_fk_not_mapped" in rep else ""))


# ---------------------------------------------------------------------------------------------------- validate

def validate(onto_path: Path, mapping: Path, out_nt: Path, raw: dict, db_url: str, *, validation_report: Path | None = None) -> None:
    import morph_kgc  # imported here so that `generate` works without morph-kgc / SQLAlchemy (morph-kgc needs Python >= 3.10)
    import sqlalchemy
    cfg = f"[CONFIGURATION]\nnumber_of_processes=1\n\n[DataSource1]\nmappings={mapping}\ndb_url={db_url}\n"
    data = morph_kgc.materialize(cfg)
    data.serialize(out_nt, format="nt")

    onto = load_graph(onto_path)
    o_props = set(onto.subjects(RDF.type, OWL.DatatypeProperty)) | set(onto.subjects(RDF.type, OWL.ObjectProperty))
    o_cls = set(onto.subjects(RDF.type, OWL.Class))
    schema = raw

    engine = sqlalchemy.create_engine(db_url)
    with engine.connect() as conn:
        rows = {t: conn.execute(sqlalchemy.text(f'SELECT COUNT(*) FROM {qualified_table(t, schema[t])}')).scalar() for t in schema}
    engine.dispose()

    inst = Counter(o for o in data.objects(None, RDF.type))
    subjects = set(data.subjects(RDF.type, None))
    rep = {"triples": len(data), "rows_vs_instances": {}, "unknown_predicates": [], "unknown_classes": [],
           "dangling_links": {}, "ill_typed": {}, "domain_violations": {}}
    for t in schema:
        cls = app.uri(app.to_class_name(t))
        rep["rows_vs_instances"][t] = {"rows": rows[t], "instances": inst.get(cls, 0), "ok": rows[t] == inst.get(cls, 0)}
    preds = set(data.predicates()) - {RDF.type}
    rep["unknown_predicates"] = sorted(str(p) for p in preds if p not in o_props)
    rep["unknown_classes"] = sorted(str(c) for c in inst if c not in o_cls)

    dangling, ill, ill_ex, dom_bad = Counter(), Counter(), {}, Counter()
    domain_of = {p: set(onto.objects(p, RDFS.domain)) for p in o_props}
    types = defaultdict(set)
    for s, _, c in data.triples((None, RDF.type, None)):
        types[s].add(c)
    for s, p, o in data:
        if p == RDF.type:
            continue
        if isinstance(o, URIRef) and o not in subjects:
            dangling[str(p)] += 1
        if isinstance(o, Literal) and o.datatype is not None and o.ill_typed:
            ill[str(p)] += 1
            ill_ex.setdefault(str(p), f'"{o}"^^{o.datatype.split("#")[-1]}')
        dom = domain_of.get(p)
        if dom and not (types[s] & dom):
            dom_bad[str(p)] += 1
    rep["dangling_links"] = dict(dangling)
    rep["ill_typed"] = {p.split("#")[-1]: {"count": n, "example": ill_ex[p]} for p, n in ill.most_common()}
    rep["domain_violations"] = {p.split("#")[-1]: n for p, n in dom_bad.most_common()}
    report_path = validation_report or Path(out_nt).with_suffix(".validation.json")
    report_path.write_text(json.dumps(rep, indent=2), encoding="utf-8")

    ok_rows = all(v["ok"] for v in rep["rows_vs_instances"].values())
    print(f"triples {rep['triples']} -> {out_nt}")
    print(f"rows == instances for all tables: {ok_rows}  "
          + ("" if ok_rows else str({t: v for t, v in rep['rows_vs_instances'].items() if not v['ok']})))
    print(f"unknown predicates {len(rep['unknown_predicates'])}, unknown classes {len(rep['unknown_classes'])}")
    print(f"dangling object IRIs {sum(dangling.values())} {dict(dangling) if dangling else ''}")
    print(f"ill-typed literals {sum(ill.values())} in {len(ill)} predicates")
    for p, v in list(rep["ill_typed"].items())[:12]:
        print(f"   {p:28} {v['count']:6}  e.g. {v['example']}")
    print(f"domain violations {sum(dom_bad.values())} {rep['domain_violations'] if dom_bad else ''}")
    if not ok_rows or rep["unknown_predicates"] or rep["unknown_classes"] or dangling or ill or dom_bad:
        raise ValueError(f"R2RML validation failed. See {report_path}.")


# ---------------------------------------------------------------------------------------------------- CLI

def main() -> None:
    ap = argparse.ArgumentParser(description="RIGOR ontology -> R2RML mapping (Oracle), and validation of the mapping")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--db", required=True, help="which database to use (reads it live from Oracle, no schema JSON)")
        p.add_argument("--service", help="Oracle service name (default: .env ORACLE_SERVICE)")
        p.add_argument("--owner", help="Oracle source table owner")
        p.add_argument("--tables", nargs="+", help="Oracle table names to include")
        p.add_argument("--sqlite", help="Optional SQLite file supplying the table names")

    g = sub.add_parser("generate", help="ontology + live DB schema -> R2RML mapping (.ttl)")
    common(g); g.add_argument("ontology", type=Path); g.add_argument("out_ttl", type=Path)
    v = sub.add_parser("validate", help="run a mapping with morph-kgc on Oracle and check the result")
    common(v); v.add_argument("ontology", type=Path); v.add_argument("mapping", type=Path); v.add_argument("out_nt", type=Path)
    v.add_argument("--db-url", help="SQLAlchemy URL (default: the .env Oracle database)")
    al = sub.add_parser("all", help="generate, then validate that mapping")
    common(al); al.add_argument("ontology", type=Path); al.add_argument("out_ttl", type=Path); al.add_argument("out_nt", type=Path)
    al.add_argument("--db-url", help="SQLAlchemy URL (default: the .env Oracle database)")
    a = ap.parse_args()

    from ontology_ver2.connector.oracle import build_schema
    raw = build_schema(a.db, service=a.service, owner=a.owner, tables=a.tables, sqlite_path=a.sqlite)
    schema = app.schema_from_raw(raw)
    if a.cmd in ("generate", "all"):
        generate(a.db, a.ontology, a.out_ttl, schema, raw)
    if a.cmd in ("validate", "all"):
        validate(a.ontology, a.mapping if a.cmd == "validate" else a.out_ttl, a.out_nt, raw,
                 a.db_url or default_db_url(a.service))


if __name__ == "__main__":
    main()

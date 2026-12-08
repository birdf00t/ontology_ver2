"""
`uv add oracledb`
"""
import os
import re
import sqlite3
import warnings
from pathlib import Path

import oracledb
from dotenv import load_dotenv

from ontology_ver2.connector.utils import format_result, require_env

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"


def connection_settings(service_name=None, *, write=False):
    load_dotenv(ROOT / ".env")
    prefix = "ORACLE_RDF_" if write and (os.getenv("ORACLE_RDF_USER") or os.getenv("ORACLE_RDF_PASSWORD")) else "ORACLE_"
    return {
        "host": require_env("ORACLE_HOST"),
        "port": int(require_env("ORACLE_PORT")),
        "user": require_env(prefix + "USER"),
        "password": require_env(prefix + "PASSWORD"),
        "service_name": service_name or require_env("ORACLE_SERVICE"),
    }


def connect(service_name: str | None = None, *, write=False, timeout_sec=120):
    settings = connection_settings(service_name, write=write)
    dsn = oracledb.makedsn(settings["host"], settings["port"], service_name=settings["service_name"])
    con = oracledb.connect(user=settings["user"], password=settings["password"], dsn=dsn)
    try:
        con.call_timeout = timeout_sec * 1000
        if not write:
            # All schema queries share this transaction until the connection closes.
            with con.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
    except Exception:
        con.close()
        raise
    return con


def quote_identifier(name):
    return '"' + name.replace('"', '""') + '"'


def qualified_table(name, table):
    actual = table.get("oracle_name", name)
    owner = table.get("oracle_owner")
    return ".".join(quote_identifier(part) for part in (owner, actual) if part is not None)


def run_sql(query: str, *, service_name: str | None = None, max_rows: int = 50, timeout_sec: int = 120) -> str:
    try:
        con = connect(service_name, timeout_sec=timeout_sec)
        try:
            with con.cursor() as cur:
                cur.execute(query)
                if cur.description is None:
                    return "ERROR: 결과 행이 없는 문장입니다. SELECT 문만 사용하세요."
                cols = [d[0] for d in cur.description]
                rows = cur.fetchmany(max_rows)
                return format_result(cols, rows)
        finally:
            con.close()
    except Exception as e:
        return f"ERROR: {e}"


TEXT_TYPES = {"TEXT", "VARCHAR", "CHAR"}
DATE_RULES = [  # (RIGOR type, value pattern); first rule whose pattern matches every value wins
    ("TIMESTAMP", r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?$"),
    ("DATE", r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
]
ORA_TO_RIGOR = {
    "VARCHAR2": "VARCHAR", "NVARCHAR2": "VARCHAR", "CHAR": "CHAR", "NCHAR": "CHAR",
    "CLOB": "TEXT", "NCLOB": "TEXT",
    "FLOAT": "FLOAT", "BINARY_FLOAT": "FLOAT", "BINARY_DOUBLE": "DOUBLE",
    "BLOB": "BLOB", "RAW": "BLOB", "LONG RAW": "BLOB", "BFILE": "BLOB",
    "DATE": "ORACLE_DATE", "TIMESTAMP": "TIMESTAMP",
    "TIMESTAMP WITH TIME ZONE": "TIMESTAMP WITH TIME ZONE",
    "TIMESTAMP WITH LOCAL TIME ZONE": "TIMESTAMP WITH LOCAL TIME ZONE",
    "INTERVAL YEAR TO MONTH": "TEXT",
    "INTERVAL DAY TO SECOND": "TEXT",
    "LONG": "TEXT", "XMLTYPE": "TEXT", "ROWID": "VARCHAR", "UROWID": "VARCHAR",
}


def sqlite_table_names(path: Path) -> list[str]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    finally:
        con.close()


def resolve_table_map(cur, owner, names):
    existing = {r[0] for r in cur.execute(
        "SELECT table_name FROM all_tables WHERE owner = :owner AND nested = 'NO'", owner=owner
    ) if not re.search(r"#(?:RDF|SEM)_", r[0], re.IGNORECASE)}
    if names is None:
        return {name: name for name in sorted(existing)}
    mapping = {}
    for name in names:
        actual = name if name in existing else name.upper()
        if actual not in existing:
            raise ValueError(f"Oracle 테이블을 찾을 수 없습니다: {owner}.{name}")
        mapping[name] = actual
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("둘 이상의 테이블 이름이 같은 Oracle 테이블을 가리킵니다.")
    return mapping


def extract(cur, tmap: dict, owner: str) -> dict:
    schema = {
        name: {"columns": {}, "foreign_keys": [], "oracle_owner": owner, "oracle_name": actual}
        for name, actual in tmap.items()
    }
    oname_to_sname = {v: k for k, v in tmap.items()}
    rows = cur.execute(
        "SELECT table_name, column_name, data_type, data_precision, data_scale, nullable, column_id "
        "FROM all_tab_columns WHERE owner = :owner ORDER BY table_name, column_id", owner=owner
    ).fetchall()
    for otab, col, dtype, prec, scale, nullable, _cid in rows:
        if otab not in oname_to_sname:
            continue
        table = oname_to_sname[otab]
        base = re.sub(r"\(\d+\)", "", dtype).strip().upper()
        if base == "NUMBER":
            rigor_type = "DECIMAL" if (scale is not None and scale > 0) else "INTEGER"
        else:
            rigor_type = ORA_TO_RIGOR.get(base, base)
        schema[table]["columns"][col] = {
            "type": rigor_type, "raw_type": dtype.upper(), "oracle_type": base,
            "data_scale": scale, "nullable": nullable == "Y", "primary_key": False,
            "unique": False, "default": None,
        }

    cons = [row for row in cur.execute(
        "SELECT table_name, constraint_type, constraint_name, r_owner, r_constraint_name, delete_rule, validated "
        "FROM all_constraints WHERE owner = :owner AND constraint_type IN ('P','U','R') AND status = 'ENABLED'",
        owner=owner,
    ) if row[0] in oname_to_sname]
    cons_table = {row[2]: row[0] for row in cons}
    cc = {}
    for name, column in cur.execute(
        "SELECT constraint_name, column_name FROM all_cons_columns WHERE owner = :owner "
        "ORDER BY constraint_name, position", owner=owner,
    ):
        if name in cons_table:
            cc.setdefault(name, []).append(column)

    for otab, kind, cname, r_owner, r_cname, delete_rule, validated in cons:
        table = oname_to_sname[otab]
        cols = cc.get(cname, [])
        if kind in ("P", "U"):
            for c in cols:
                if kind == "P" or len(cols) == 1:
                    schema[table]["columns"][c]["primary_key" if kind == "P" else "unique"] = True
                if kind == "P":
                    schema[table]["columns"][c]["nullable"] = False
        else:  # FK
            if r_owner != owner or r_cname not in cons_table:
                warnings.warn(f"{owner}.{table}: 선택 범위 밖의 FK {cname} ({r_owner}.{r_cname})", stacklevel=2)
                continue
            ref_otab = cons_table[r_cname]
            ref_table = oname_to_sname[ref_otab]
            ref_cols = cc.get(r_cname, [])
            if not cols or len(cols) != len(ref_cols):
                warnings.warn(f"{owner}.{table}: FK {cname}의 컬럼 정보를 확인할 수 없습니다.", stacklevel=2)
                continue
            if len(cols) != 1:
                # [CHANGED composite FK] app.py/r2rml.py 가 "composite_foreign_keys" 를 읽어 객체 속성 하나로 매핑한다.
                schema[table].setdefault("composite_foreign_keys", []).append(
                    {"columns": cols, "references_table": ref_table, "references_columns": ref_cols,
                     "not_valid": validated != "VALIDATED"})
                continue
            fk = {"column": cols[0], "references_table": ref_table, "references_column": ref_cols[0],
                  "on_update": "NO ACTION", "on_delete": delete_rule or "NO ACTION"}  # Oracle은 FK에 ON UPDATE가 없음
            if validated != "VALIDATED":
                fk["not_valid"] = True
            schema[table]["foreign_keys"].append(fk)
    return schema


def foreign_key_columns(table):
    for fk in table["foreign_keys"]:
        yield fk["column"], fk["references_table"], fk["references_column"]
    for fk in table.get("composite_foreign_keys", []):
        for child, parent in zip(fk["columns"], fk["references_columns"]):
            yield child, fk["references_table"], parent


def infer_number_types(cur, schema):
    targets = {}
    for name, table in schema.items():
        for child, parent, target in foreign_key_columns(table):
            targets.setdefault((name, child), set()).add((parent, target))

    pending = set()
    for name, table in schema.items():
        for column, meta in table["columns"].items():
            if meta["oracle_type"] == "NUMBER" and meta["data_scale"] is None:
                sql_column = quote_identifier(column)
                cur.execute(
                    f"SELECT 1 FROM {qualified_table(name, table)} "
                    f"WHERE {sql_column} <> TRUNC({sql_column}) AND ROWNUM = 1"
                )
                if cur.fetchone():
                    meta["type"] = "DECIMAL"
                else:
                    pending.add((name, column))

    for name, column in sorted(pending):
        seen = {(name, column)}
        parents = set(targets.get((name, column), ()))
        types = set()
        while parents:
            parent = parents.pop()
            if parent in seen:
                continue
            seen.add(parent)
            meta = schema[parent[0]]["columns"][parent[1]]
            if parent in pending and targets.get(parent):
                parents.update(targets[parent] - seen)
            else:
                types.add(meta["type"])
        if types == {"DECIMAL"}:
            schema[name]["columns"][column]["type"] = "DECIMAL"

    for (name, column), parents in sorted(targets.items()):
        column_meta = schema[name]["columns"][column]
        if column_meta["oracle_type"] != "NUMBER":
            continue
        for parent, target in sorted(parents):
            ref_meta = schema[parent]["columns"][target]
            if column_meta["type"] != ref_meta["type"]:
                warnings.warn(
                    f"{name}.{column} ({column_meta['type']})와 참조 키 "
                    f"{parent}.{target} ({ref_meta['type']})의 타입이 다릅니다.", stacklevel=2,
                )


def infer_date_types(cur, schema):
    """Infer text date types from non-NULL values, excluding all FK members.

    Primary keys are value-checked too: history tables often key on a start date
    (e.g. EmployeePayHistory.RateChangeDate), which should still be typed as a date.
    """
    for name, table in schema.items():
        fk_cols = {column for column, _, _ in foreign_key_columns(table)}
        for column, meta in table["columns"].items():
            if (meta["type"] not in TEXT_TYPES or meta["oracle_type"] in {"LONG", "XMLTYPE"}
                    or column in fk_cols):
                continue
            sql_column = quote_identifier(column)
            source = qualified_table(name, table)
            cur.execute(f"SELECT 1 FROM {source} WHERE {sql_column} IS NOT NULL AND ROWNUM = 1")
            if cur.fetchone() is None:
                continue
            for new_type, pattern in DATE_RULES:
                cur.execute(
                    f"SELECT 1 FROM {source} WHERE {sql_column} IS NOT NULL "
                    f"AND NOT REGEXP_LIKE({sql_column}, :pattern) AND ROWNUM = 1",
                    pattern=pattern,
                )
                if cur.fetchone() is None:
                    meta["type"] = new_type
                    meta["type_inferred"] = True
                    break


def build_schema(dbname: str, service: str | None = None, sqlite_path: str | None = None,
                 *, owner: str | None = None, tables=None, timeout_sec: int = 120) -> dict:
    """Read live Oracle metadata. An explicit SQLite file can supply the table selection."""
    names = list(tables) if tables else None
    if sqlite_path:
        sqlite_file = Path(sqlite_path).resolve()
        if not sqlite_file.is_file():
            raise FileNotFoundError(f"SQLite 파일이 없습니다: {sqlite_file}")
        if names is None:
            names = sqlite_table_names(sqlite_file)
    con = connect(service_name=service, timeout_sec=timeout_sec)
    try:
        with con.cursor() as cur:
            if owner is None:
                cur.execute("SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM dual")
                owner = cur.fetchone()[0]
            tmap = resolve_table_map(cur, owner, names)
            if not tmap:
                raise ValueError(f"{dbname}: {owner} 스키마에 선택할 Oracle 테이블이 없습니다.")
            schema = extract(cur, tmap, owner)
            infer_number_types(cur, schema)
            infer_date_types(cur, schema)
    finally:
        con.close()
    return schema

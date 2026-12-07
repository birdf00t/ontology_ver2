"""
`uv add oracledb`
"""
import os
import re
import sqlite3
from pathlib import Path

import oracledb
from dotenv import load_dotenv

from ontology_ver2.connector.utils import format_result, require_env

ROOT = Path(__file__).resolve().parents[3]   # 프로젝트 루트 (src/ontology_ver2/connector/oracle.py 기준)
DATA_DIR = ROOT / "data"
load_dotenv(ROOT / ".env")   # 이 모듈을 누가 먼저 import 하든 ORACLE_* 가 채워져 있게

ORACLE_HOST = require_env("ORACLE_HOST")
ORACLE_PORT = int(require_env("ORACLE_PORT"))
ORACLE_USER = require_env("ORACLE_USER")
ORACLE_PASSWORD = require_env("ORACLE_PASSWORD")
ORACLE_SERVICE = require_env("ORACLE_SERVICE")


def connect(service_name: str | None = None):
    dsn = oracledb.makedsn(ORACLE_HOST, ORACLE_PORT, service_name=service_name or ORACLE_SERVICE)
    con = oracledb.connect(user=ORACLE_USER, password=ORACLE_PASSWORD, dsn=dsn)
    with con.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
    return con


def run_sql(query: str, *, service_name: str | None = None, max_rows: int = 50, timeout_sec: int = 120) -> str:
    try:
        con = connect(service_name)
        try:
            with con.cursor() as cur:
                cur.callTimeout = timeout_sec * 1000  # ms 단위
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


# ======================================================================================
# 스키마 읽기: Oracle 데이터 딕셔너리 -> RIGOR 스키마 dict
#
# RIGOR(gen ontology/app.py, r2rml.py)는 이 build_schema() 를 직접 불러써서 매번 Oracle 에서 스키마를 읽는다.
# 파일로 캐싱하지 않는다. system 처럼 여러 DB 가 한 계정에 섞여 있을 수 있어, Oracle 의 모든 테이블이 아니라
# <DB>.sqlite (sqlite_to_oracle.py 가 옮긴 원본)에 있는 테이블 이름만 골라서 읽는다.
# ======================================================================================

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
    "DATE": "DATE", "TIMESTAMP": "TIMESTAMP",
}


def resolve_sqlite(dbname: str, given: str | None) -> Path:
    if given:
        p = Path(given)
        if not p.is_file():
            raise SystemExit(f"--sqlite로 준 파일이 없습니다: {p}")
        return p
    for cand in (DATA_DIR / dbname / f"{dbname}.sqlite", DATA_DIR / "sqlite to translate" / f"{dbname}.sqlite",
                 DATA_DIR / f"{dbname}.sqlite"):
        if cand.is_file():
            return cand
    raise SystemExit(f"{dbname}.sqlite 를 찾지 못했습니다 (--sqlite로 경로를 직접 주세요). 찾아본 위치: "
                     f"{DATA_DIR / dbname / (dbname + '.sqlite')}, {DATA_DIR / 'sqlite to translate' / (dbname + '.sqlite')}")


def sqlite_table_names(path: Path) -> list[str]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    finally:
        con.close()


def resolve_table_map(cur, names: list[str]) -> dict:
    """SQLite 테이블 이름 -> Oracle에 실제로 있는 이름 (원래 대소문자 그대로, 안 되면 대문자로 옮겼다고 보고 재시도)."""
    existing = {r[0] for r in cur.execute("SELECT table_name FROM user_tables")}
    tmap = {}
    missing = []
    for n in names:
        if n in existing:
            tmap[n] = n
        elif n.upper() in existing:
            tmap[n] = n.upper()
        else:
            missing.append(n)
    if missing:
        raise SystemExit(f"Oracle에 없는 테이블이 있습니다 (sqlite_to_oracle.py로 먼저 옮겨야 함): {missing}")
    return tmap


def cols_of(cur, cnames: list) -> dict:
    if not cnames:
        return {}
    cnames = sorted(set(cnames))
    placeholders = ", ".join(f":{i + 1}" for i in range(len(cnames)))
    rows = cur.execute(
        f"SELECT constraint_name, column_name FROM user_cons_columns "
        f"WHERE constraint_name IN ({placeholders}) ORDER BY constraint_name, position", cnames).fetchall()
    out = {}
    for cname, col in rows:
        out.setdefault(cname, []).append(col)
    return out


def extract(cur, tmap: dict) -> dict:
    oranames = list(tmap.values())
    placeholders = ", ".join(f":{i + 1}" for i in range(len(oranames)))
    schema = {}
    oname_to_sname = {v: k for k, v in tmap.items()}

    rows = cur.execute(
        f"SELECT table_name, column_name, data_type, data_precision, data_scale, nullable, column_id "
        f"FROM user_tab_columns WHERE table_name IN ({placeholders}) ORDER BY table_name, column_id", oranames).fetchall()
    for otab, col, dtype, prec, scale, nullable, _cid in rows:
        table = oname_to_sname[otab]
        base = re.sub(r"\(.*\)", "", dtype).strip().upper()
        if base == "NUMBER":
            rigor_type = "DECIMAL" if (scale is not None and scale > 0) else "INTEGER"
        else:
            rigor_type = ORA_TO_RIGOR.get(base, base)
        schema.setdefault(table, {"columns": {}, "foreign_keys": []})["columns"][col] = {
            "type": rigor_type, "raw_type": dtype.upper(),
            "nullable": nullable == "Y", "primary_key": False, "unique": False, "default": None}

    cons = cur.execute(
        f"SELECT table_name, constraint_type, constraint_name, r_constraint_name, delete_rule, validated "
        f"FROM user_constraints WHERE table_name IN ({placeholders}) AND constraint_type IN ('P','U','R')",
        oranames).fetchall()
    cnames = [r[2] for r in cons] + [r[3] for r in cons if r[3]]
    cc = cols_of(cur, cnames)
    cons_table = {r[2]: r[0] for r in cons}  # constraint_name -> owning Oracle table_name (부모 PK/UNIQUE도 전부 이 안에 있음)

    for otab, kind, cname, r_cname, delete_rule, validated in cons:
        table = oname_to_sname[otab]
        cols = cc.get(cname, [])
        if kind in ("P", "U"):
            for c in cols:
                if kind == "P" or len(cols) == 1:
                    schema[table]["columns"][c]["primary_key" if kind == "P" else "unique"] = True
                if kind == "P":
                    schema[table]["columns"][c]["nullable"] = False
        else:  # FK
            if r_cname not in cons_table:
                raise SystemExit(f"{table}: FK {cname}이 이 DB 밖의 테이블을 참조합니다 (sqlite_to_oracle.py로 "
                                 "옮긴 테이블만 지원). --sqlite로 정확한 원본을 지정했는지 확인하세요.")
            ref_otab = cons_table[r_cname]
            ref_table = oname_to_sname[ref_otab]
            ref_cols = cc.get(r_cname, [])
            if len(cols) != 1:
                # [CHANGED composite FK] app.py/r2rml.py 가 "composite_foreign_keys" 를 읽어 객체 속성 하나로 매핑한다.
                schema[table].setdefault("composite_foreign_keys", []).append(
                    {"columns": cols, "references_table": ref_table, "references_columns": ref_cols})
                continue
            fk = {"column": cols[0], "references_table": ref_table, "references_column": ref_cols[0],
                  "on_update": "NO ACTION", "on_delete": delete_rule or "NO ACTION"}  # Oracle은 FK에 ON UPDATE가 없음
            if validated != "VALIDATED":
                fk["not_valid"] = True
            schema[table]["foreign_keys"].append(fk)
    return schema


def infer_date_types(cur, schema: dict) -> list:
    """값으로 날짜 타입 추론: sqlite_to_oracle.py 가 날짜/시각 컬럼을 텍스트(VARCHAR2)로 그대로 옮겨서, Oracle
    타입만 보면 전부 VARCHAR -> xsd:string 이 된다. PK/FK 가 아닌 TEXT 계열 컬럼 중 NULL 이 아닌 값이 전부 한
    패턴에 맞으면 TIMESTAMP/DATE 로 바꾸고 "type_inferred" 를 남긴다."""
    done = []
    for t, tb in schema.items():
        fk_cols = {fk["column"] for fk in tb["foreign_keys"]}
        for c, col in tb["columns"].items():
            if col["type"] not in TEXT_TYPES or col["primary_key"] or c in fk_cols:
                continue
            for new, pattern in DATE_RULES:
                # COUNT(lob_column)은 Oracle이 막아놔서(ORA-22849) SUM(CASE...)로 센다
                cur.execute(
                    f'SELECT SUM(CASE WHEN "{c}" IS NOT NULL AND NOT REGEXP_LIKE("{c}", :1) THEN 1 ELSE 0 END), '
                    f'SUM(CASE WHEN "{c}" IS NOT NULL THEN 1 ELSE 0 END) FROM "{t}"', [pattern])
                bad, n = cur.fetchone()
                bad, n = bad or 0, n or 0
                if n and not bad:
                    col["type"], col["type_inferred"] = new, f"{n} values"
                    done.append(f"{t}.{c}: {col['raw_type']} -> {new} ({n} values)")
                    break
    return done


def build_schema(dbname: str, service: str | None = None, sqlite_path: str | None = None) -> dict:
    """Oracle 에 붙어 RIGOR 스키마 dict 를 만들어 돌려준다 (파일을 쓰지 않음). app.py/r2rml.py/check_ontology.py 가 쓴다."""
    sqlite_file = resolve_sqlite(dbname, sqlite_path)
    names = sqlite_table_names(sqlite_file)
    con = connect(service_name=service)
    try:
        cur = con.cursor()
        tmap = resolve_table_map(cur, names)
        schema = extract(cur, tmap)
        infer_date_types(cur, schema)
    finally:
        con.close()
    return schema

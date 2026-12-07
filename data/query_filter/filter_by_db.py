"""
실행: uv run "data/query_filter/filter_by_db.py" works_cycles
      uv run "data/query_filter/filter_by_db.py" works_cycles movie_3   # 여러 개도 가능
결과: data/<db_id>_questions.json (DB 마다 하나씩)
"""
import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent       
SRC = HERE / "train.json"                     # filter.py 가 쓰는 것과 같은 파일 (69개 DB 전체)


def filter_db(db_id: str, questions: list) -> Path:
    kept = [q for q in questions if q["db_id"] == db_id]
    if not kept:
        raise SystemExit(f"{SRC} 에 db_id={db_id} 질문이 없습니다.")
    dst = HERE / f"{db_id}_questions.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(kept, f, ensure_ascii=False, indent=4)
    return dst, len(kept)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db_id", nargs="+", help="걸러낼 DB 이름 (train.json 의 db_id), 여러 개 가능")
    a = ap.parse_args()

    with open(SRC, encoding="utf-8") as f:
        questions = json.load(f)

    for db in a.db_id:
        dst, n = filter_db(db, questions)
        print(f"{len(questions)}개 중 {n}개 ({db}) → {dst}")


if __name__ == "__main__":
    main()

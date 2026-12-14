"""Read-only local report diagnostic. Never print serials or crypto tails."""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from marking_bm.codes import parse


def inspect(db, gtins):
    marks = ",".join("?" for _ in gtins)
    for doc, number, status in db.execute(
        f"SELECT DISTINCT d.id,d.number,d.status FROM documents d JOIN lines l ON l.doc_id=d.id "
        f"WHERE l.gtin IN ({marks}) ORDER BY d.created DESC",
        gtins,
    ):
        op = db.execute(
            "SELECT state,payload FROM operations WHERE doc_id=? AND kind='report' ORDER BY rowid DESC LIMIT 1",
            (doc,),
        ).fetchone()
        print(number, status, "Последний отчёт:", op[0] if op else "нет")
        for row in db.execute(
            f"SELECT gtin,quantity,sum(labels) FROM lines WHERE doc_id=? AND gtin IN ({marks}) GROUP BY gtin,quantity",
            (doc, *gtins),
        ):
            print("  GTIN, шт./этикетку, этикеток:", *row)
        for row in db.execute(
            f"SELECT gtin,external_status,count(*) FROM codes WHERE doc_id=? AND gtin IN ({marks}) GROUP BY gtin,external_status",
            (doc, *gtins),
        ):
            print("  GTIN, локальный статус, КМ:", *row)
        if op:
            counts = Counter()
            for raw in json.loads(op[1])["sntins"]:
                code = parse(raw)
                if code.gtin in gtins:
                    counts[code.gtin, code.quantity] += 1
            for (gtin, qty), count in counts.items():
                print("  В отчёте:", gtin, "AI 30:", qty or "нет", "КМ:", count)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("gtins", nargs="+")
    args = parser.parse_args()
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        inspect(db, args.gtins)

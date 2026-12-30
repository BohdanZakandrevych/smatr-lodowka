import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import func, select

from database import Offer, initialize_database, persist_scrape_result, session_scope


def main() -> None:
    parser = argparse.ArgumentParser(description="Import an existing offers JSON export into PostgreSQL once.")
    parser.add_argument("path", type=Path, help="Path to the old offers_output.json file.")
    parser.add_argument(
        "--only-if-empty",
        action="store_true",
        help="Skip importing if PostgreSQL already contains any offers.",
    )
    args = parser.parse_args()
    data = json.loads(args.path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("stores"), dict):
        raise ValueError("Expected the old export format with a 'stores' object.")
    initialize_database()
    if args.only_if_empty:
        with session_scope() as session:
            offer_count = session.scalar(select(func.count()).select_from(Offer)) or 0
        if offer_count:
            print("PostgreSQL already contains offers; skipped legacy import.")
            return
    saved = persist_scrape_result(data)
    print(f"Imported {saved} offers from {args.path}.")


if __name__ == "__main__":
    main()

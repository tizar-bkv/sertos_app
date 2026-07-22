"""
Разовый перенос данных из старого maintest.py (targets.csv,
processed_announcements.json, sent_lots.json) в новую БД под конкретную
организацию.

Запуск (внутри контейнера или локально, где установлены зависимости):

    python import_legacy.py \
        --org-name "ЮВРЦОВД" \
        --org-bin 130940015918 \
        --tg-token "ВАШ_ТОКЕН" \
        --tg-chat-id "-100xxxxxxxxxx" \
        --targets-csv targets.csv \
        --processed-json processed_announcements.json \
        --sent-json sent_lots.json

Если организация с таким именем уже есть — данные добавятся к ней.
"""
import argparse
import csv
import json
import sys

from app.database import Base, engine, SessionLocal
from app.models import Organization, Target, ProcessedAnnouncement, SentLot


def normalize_amount_str(s: str) -> str:
    s = (s or "").replace("\xa0", " ").strip()
    s = s.replace(" ", "").replace(",", ".")
    if not s:
        return ""
    if "." not in s:
        s += ".00"
    try:
        return f"{float(s):.2f}"
    except Exception:
        return ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--org-name", required=True)
    parser.add_argument("--org-bin", required=True)
    parser.add_argument("--tg-token", default="")
    parser.add_argument("--tg-chat-id", default="")
    parser.add_argument("--targets-csv", default=None)
    parser.add_argument("--processed-json", default=None)
    parser.add_argument("--sent-json", default=None)
    args = parser.parse_args()

    Base.metadata.create_all(bind=engine)
    db = SessionLocal()

    org = db.query(Organization).filter(Organization.name == args.org_name).first()
    if not org:
        org = Organization(name=args.org_name, bin=args.org_bin, tg_token=args.tg_token, tg_chat_id=args.tg_chat_id)
        db.add(org)
        db.commit()
        db.refresh(org)
        print(f"Создана организация: {org.name} (id={org.id})")
    else:
        print(f"Использую существующую организацию: {org.name} (id={org.id})")

    if args.targets_csv:
        with open(args.targets_csv, newline="", encoding="utf-8") as f:
            first_line = f.readline()
            f.seek(0)
            delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
            reader = csv.DictReader(f, delimiter=delimiter)
            fields = [c.strip().lower() for c in reader.fieldnames or []]
            if "amount" not in fields or "tru" not in fields:
                print("ВНИМАНИЕ: targets.csv не содержит колонок amount/tru — пропускаю", file=sys.stderr)
            else:
                amount_col = reader.fieldnames[fields.index("amount")]
                tru_col = reader.fieldnames[fields.index("tru")]
                count = 0
                for row in reader:
                    amount = normalize_amount_str((row.get(amount_col) or "").strip())
                    tru = (row.get(tru_col) or "").strip()
                    if not amount or not tru:
                        continue
                    exists = db.query(Target).filter(
                        Target.organization_id == org.id, Target.amount == amount, Target.tru == tru
                    ).first()
                    if not exists:
                        db.add(Target(organization_id=org.id, amount=amount, tru=tru))
                        count += 1
                db.commit()
                print(f"Импортировано правил: {count}")

    if args.processed_json:
        with open(args.processed_json, encoding="utf-8") as f:
            data = json.load(f)
        count = 0
        for number in data:
            exists = db.query(ProcessedAnnouncement).filter(
                ProcessedAnnouncement.organization_id == org.id, ProcessedAnnouncement.number == number
            ).first()
            if not exists:
                db.add(ProcessedAnnouncement(organization_id=org.id, number=number))
                count += 1
        db.commit()
        print(f"Импортировано обработанных объявлений: {count}")

    if args.sent_json:
        with open(args.sent_json, encoding="utf-8") as f:
            data = json.load(f)
        count = 0
        for line in data:
            parts = line.split("|")
            if len(parts) != 4:
                continue
            url, lot_no, amount, tru = parts
            lot_key = line
            exists = db.query(SentLot).filter(
                SentLot.organization_id == org.id, SentLot.lot_key == lot_key
            ).first()
            if not exists:
                # достаём номер объявления из URL .../announce/index/16191134
                announcement_number = url.rstrip("/").split("/")[-1]
                db.add(SentLot(
                    organization_id=org.id, lot_key=lot_key, announcement_number=announcement_number,
                    lot_no=lot_no, amount=amount, tru=tru, url=url,
                ))
                count += 1
        db.commit()
        print(f"Импортировано отправленных лотов: {count}")

    db.close()
    print("Готово.")


if __name__ == "__main__":
    main()

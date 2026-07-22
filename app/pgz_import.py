"""Импорт Плана государственных закупок (ПГЗ) из xlsx.

Формат — как в выгружаемых заказчиком файлах (два отдельных файла в год:
один по закупкам филиала, другой по ЦА). Колонки определяются по названию
заголовка в первой строке листа, а не по фиксированному номеру — так импорт
переживает небольшие правки в структуре файла между годами.

Какой организации принадлежит файл — администратор указывает сам в форме
загрузки (колонка "Центральный аппарат / Филиал" в самом файле не
используется для этого — она только сохраняется как информационное поле).
"""
import re
import uuid
from datetime import datetime
from io import BytesIO

import openpyxl
from sqlalchemy.orm import Session

from .models import PlannedPurchase
from .utils import normalize_amount_str

# заголовок в файле -> внутреннее имя поля
COLUMN_MAP = {
    "№": "item_no",
    "Вид предмета закупок": "purchase_type",
    "Код товара, работы, услуги": "tru",
    "Наименование закупаемых товаров, работ, услуг": "name",
    "Краткая характеристика (описание) товаров, работ, услуг": "short_description",
    "Дополнительная характеристика (на русском языке)": "additional_description",
    "Единица измерения": "unit",
    "Количество, объём": "quantity",
    "Цена за единицу, тенге": "unit_price",
    "Общая сумма, утвержденная для закупки, тенге": "amount_raw",
    "Планируемый срок объявления закупки (месяц)": "planned_month_raw",
    "Срок поставки товара, выполнения работ, оказания услуг (на русском языке)": "delivery_term",
    "КАТО": "kato",
    "Размер авансового платежа, %": "advance_percent",
    "Заказчик": "customer",
    "Место поставки товара, выполнения работ, оказания услуг": "delivery_place",
    "Центральный аппарат / Филиал": "org_unit_label",
}

VALID_TYPES = {"Товар", "Услуга", "Работа"}
MONTH_NAME_TO_NUM = {
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4, "май": 5, "июнь": 6,
    "июль": 7, "август": 8, "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}


def _norm_header(h) -> str:
    return re.sub(r"\s+", " ", str(h or "")).strip()


def parse_month(raw) -> int | None:
    """"01 Январь" -> 1. Тоже понимает голое число месяца или само название."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    m = re.match(r"^(\d{1,2})", s)
    if m:
        num = int(m.group(1))
        if 1 <= num <= 12:
            return num
    low = s.lower()
    for name, num in MONTH_NAME_TO_NUM.items():
        if name in low:
            return num
    return None


def parse_pgz_excel(content: bytes) -> tuple[list[dict], list[str]]:
    """Разбирает xlsx ПГЗ. Возвращает (строки, предупреждения).
    Строки, не похожие на настоящую позицию плана (нет корректного номера,
    вида закупки или кода ТРУ — как бывает со служебными строками файла),
    пропускаются и попадают в предупреждения, а не в результат."""

    wb = openpyxl.load_workbook(BytesIO(content), data_only=True)
    ws = wb.worksheets[0]

    header_row = None
    idx_by_field = {}
    for row in ws.iter_rows(min_row=1, max_row=5):
        candidate = {}
        for cell in row:
            key = _norm_header(cell.value)
            if key in COLUMN_MAP:
                candidate[COLUMN_MAP[key]] = cell.column - 1
        # заголовок считаем найденным, если распознали хотя бы номер и ТРУ
        if "item_no" in candidate and "tru" in candidate:
            header_row = row[0].row
            idx_by_field = candidate
            break

    if header_row is None:
        raise ValueError(
            "Не удалось найти строку заголовков в файле — проверьте, что "
            "выгрузка ПГЗ не изменила названия колонок."
        )

    rows = []
    warnings = []

    def get(r, field, default=""):
        idx = idx_by_field.get(field)
        if idx is None:
            return default
        val = r[idx].value
        return val if val is not None else default

    for r in ws.iter_rows(min_row=header_row + 1):
        if all(c.value is None for c in r):
            continue

        item_no_raw = get(r, "item_no", None)
        purchase_type = _norm_header(get(r, "purchase_type"))
        tru = _norm_header(get(r, "tru"))

        # отсекаем служебные/мусорные строки (напр. строка с номерами колонок)
        if purchase_type not in VALID_TYPES or "." not in tru:
            if item_no_raw not in (None, ""):
                warnings.append(f"Строка {r[0].row}: пропущена (не похожа на позицию плана)")
            continue

        try:
            item_no = str(int(float(item_no_raw))).strip()
        except (TypeError, ValueError):
            warnings.append(f"Строка {r[0].row}: пропущена (нет корректного №)")
            continue

        month = parse_month(get(r, "planned_month_raw"))
        if month is None:
            warnings.append(f"Строка {r[0].row} (№{item_no}): не распознан плановый месяц — строка пропущена")
            continue

        amount = normalize_amount_str(str(get(r, "amount_raw", "")))
        if not amount:
            warnings.append(f"Строка {r[0].row} (№{item_no}): не распознана сумма — строка пропущена")
            continue

        rows.append({
            "item_no": item_no,
            "purchase_type": purchase_type,
            "tru": tru,
            "name": _norm_header(get(r, "name")),
            "short_description": _norm_header(get(r, "short_description")),
            "additional_description": _norm_header(get(r, "additional_description")),
            "unit": _norm_header(get(r, "unit")),
            "quantity": _norm_header(get(r, "quantity")),
            "unit_price": _norm_header(get(r, "unit_price")),
            "amount": amount,
            "planned_month": month,
            "delivery_term": _norm_header(get(r, "delivery_term")),
            "kato": _norm_header(get(r, "kato")),
            "advance_percent": _norm_header(get(r, "advance_percent")),
            "customer": _norm_header(get(r, "customer")),
            "delivery_place": _norm_header(get(r, "delivery_place")),
            "org_unit_label": _norm_header(get(r, "org_unit_label")),
        })

    return rows, warnings


def import_rows(db: Session, organization_id: int, plan_year: int, rows: list[dict]) -> dict:
    """Upsert по (organization_id, plan_year, item_no). Существующие позиции
    обновляются данными из файла, но статус/привязка к найденному лоту
    (matched_lot_id, lot_status_text, final_state) не трогаются — так
    повторная загрузка уточнённого плана не сбрасывает прогресс мониторинга."""

    batch_id = uuid.uuid4().hex[:12]
    existing = {
        (p.plan_year, p.item_no): p
        for p in db.query(PlannedPurchase).filter(
            PlannedPurchase.organization_id == organization_id,
            PlannedPurchase.plan_year == plan_year,
        ).all()
    }

    created, updated = 0, 0

    for data in rows:
        key = (plan_year, data["item_no"])
        pp = existing.get(key)
        if pp is None:
            pp = PlannedPurchase(
                organization_id=organization_id,
                plan_year=plan_year,
                item_no=data["item_no"],
            )
            db.add(pp)
            created += 1
        else:
            updated += 1

        for field in (
            "purchase_type", "tru", "name", "short_description", "additional_description",
            "unit", "quantity", "unit_price", "amount", "planned_month", "delivery_term",
            "kato", "advance_percent", "customer", "delivery_place", "org_unit_label",
        ):
            setattr(pp, field, data[field])
        pp.import_batch_id = batch_id
        pp.updated_at = datetime.utcnow()

    db.commit()
    return {
        "created": created,
        "updated": updated,
        "total_in_file": len(rows),
        "batch_id": batch_id,
    }

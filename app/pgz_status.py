"""Статусы позиций Плана государственных закупок (ПГЗ) и их сопоставление
с уже найденными на портале лотами (SentLot).

Логика статуса (4 состояния, которые видит пользователь в разделе
«План закупок»):

1. planned  — «Запланирована»            (нейтральный, ещё далеко до месяца)
2. soon     — «Скоро объявление»          (до планового месяца остался порог)
3. announced— «Объявлена на портале»       (нашли совпадающий лот, победитель
                                             ещё не определён)
4. completed— «Завершена»                  (в тексте статуса лота — победитель
                                             определён / договор заключён)
5. reannounce — «Требуется повторное объявление» (закупка признана
                                             несостоявшейся)

"planned" в интерфейсе не входит в исходные 4 пункта ТЗ — это просто
базовое состояние «ещё рано», из которого позиция переходит в «Скоро
объявление», когда до начала планового месяца остаётся PGZ_SOON_THRESHOLD_DAYS
дней. Порог сейчас = 1 день (так попросил заказчик) — если понадобится
другое поведение, достаточно поменять константу ниже, менять код в других
местах не нужно.
"""
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from .models import PlannedPurchase, SentLot

# ---------------------------------------------------------------- настройки

# За сколько дней до 1-го числа планового месяца показывать "Скоро объявление".
PGZ_SOON_THRESHOLD_DAYS = 1

# Допуск при сопоставлении суммы позиции плана с суммой найденного лота
# (goszakup иногда округляет копейки/НДС чуть иначе). 1% — разумный запас.
AMOUNT_MATCH_TOLERANCE_PCT = 0.01

# Официальный справочник статусов объявлений/лотов goszakup.gov.kz (это же
# список значений фильтра "Статус" на странице поиска объявлений —
# https://goszakup.gov.kz/ru/search/announce). У статуса лота на вкладке
# "Лоты" те же формулировки, только согласованные с родом слова "лот"
# ("Опубликован" вместо "Опубликовано" и т.п.), поэтому сопоставляем по
# началу слова (стем), а не по точной строке — это переживает такие
# грамматические варианты.
#
# Всего 26 официальных статусов:
#   Завершено, Заполнение условных скидок, Изменена документация,
#   На обжаловании, Ожидание камерального контроля,
#   Ожидание проведения контроля качества, Опубликовано,
#   Опубликовано (дополнение заявок), Опубликовано (ожидание проведения аукциона),
#   Опубликовано (прием заявок), Опубликовано (прием ценовых предложений),
#   Опубликовано (проверка заявок), Отказ от закупки, Отменено,
#   Отправлено на контроль качества, Пересмотр итогов,
#   Принятие решение о пересмотре итогов, Принятие решение об исполнении уведомления,
#   Приостановлено, Пройдено контроль качества, Рассмотрение дополнений заявок,
#   Рассмотрение заявок, Формирование протокола допуска, Формирование протокола итогов,
#   Формирование протокола преддопуска, Формирование протокола промежуточных итогов
#
# Всё, что не попало в один из явных стемов ниже, считается обычным "в
# процессе" статусом и остаётся в категории "announced" — это осознанный
# выбор: лучше показать позицию как "в процессе", чем угадать неверную
# финальную категорию по незнакомой формулировке.
#
# ВАЖНО: реальный текст статуса КОНКРЕТНОГО ЛОТА (колонка "Статус лота" на
# вкладке «Лоты») отличается от статуса объявления из справочника выше —
# это отдельная, более простая формулировка исхода закупки: "Закупка
# состоялась" / "Закупка не состоялась". Проверено на реальных данных
# пользователя. Порядок здесь важен: "не состоялась" должна проверяться
# РАНЬШЕ "состоялась" — иначе положительный стем сработает первым, т.к.
# отрицательная формулировка содержит его как подстроку.
STATUS_STEMS = {
    # reannounce — закупка не будет исполнена в текущем виде, нужно заново
    "не состоялась": "reannounce",
    "несостоя": "reannounce",           # "признана несостоявшейся" и т.п.
    "отменен": "reannounce",
    "отменён": "reannounce",
    "отказ от закупк": "reannounce",
    # completed — закупка доведена до конца, победитель/поставщик определён
    "состоялась": "completed",
    "заверш": "completed",
    # attention — исключительные состояния, требуют внимания человека
    "обжаловани": "attention",
    "приостановлен": "attention",
    "пересмотр итог": "attention",
    "принятие решение о пересмотре итог": "attention",
    "принятие решение об исполнении уведомлени": "attention",
}


def classify_status_text(status_text: str) -> str | None:
    """По тексту статуса лота/объявления определяет одну из особых
    категорий: "completed", "reannounce", "attention". Возвращает None,
    если статус — один из обычных "в процессе" (Опубликовано*,
    Рассмотрение*, Формирование протокола* и т.п.) — такие остаются
    в категории "announced". Порядок проверки стемов важен (см. комментарий
    у STATUS_STEMS) — берём первое совпадение по порядку, а не по длине."""
    if not status_text:
        return None
    t = status_text.lower().strip()
    for stem, category in STATUS_STEMS.items():
        if stem in t:
            return category
    return None


def _amounts_match(a: str, b: str) -> bool:
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if fa == 0 and fb == 0:
        return True
    tolerance = max(fa, fb) * AMOUNT_MATCH_TOLERANCE_PCT
    return abs(fa - fb) <= tolerance


def _lot_rank(lot: SentLot):
    """Для выбора между несколькими лотами с одинаковой суммой+ТРУ (это
    нормально для позиции, которую объявляли повторно): успешно
    завершённый лот всегда предпочтительнее любого другого, а среди
    равных по этому признаку — более свежий (по дате, когда мы его
    нашли) важнее, он точнее отражает текущее положение дел."""
    state = classify_status_text(lot.status or "")
    is_completed = 1 if state == "completed" else 0
    return (is_completed, lot.sent_at or datetime.min, lot.id)


def _best_matching_lot(pp: PlannedPurchase, lots_by_tru: dict):
    candidates = lots_by_tru.get(pp.tru, [])
    matching = [lot for lot in candidates if _amounts_match(pp.amount, lot.amount)]
    if not matching:
        return None
    return max(matching, key=_lot_rank)


def relink_planned_purchases(db: Session, org_id: int) -> int:
    """Три вещи разом, всё по уже накопленным в БД данным (без
    Playwright/сети — дёшево вызывать хоть на каждом открытии страницы):

    1) сопоставляет позиции плана, у которых ещё нет привязки к лоту,
       с уже найденными SentLot по Коду ТРУ + сумме (с допуском);
    2) для позиций со статусом «требует повторного объявления» —
       пересматривает выбор: если по той же сумме+ТРУ нашёлся лот лучше
       (успешный вместо неудачного, либо просто более свежая попытка) —
       переключается на него. Раньше однажды выбранный лот не
       пересматривался никогда, из-за чего повторно объявленная и уже
       состоявшаяся закупка так и висела как «требует повторного
       объявления», хотя нужный лот уже был в базе;
    3) доклассифицирует позиции, которые привязаны к лоту, но чей
       сохранённый текст статуса (lot_status_text) ещё не удалось разобрать
       в final_state — например, потому что справочник статусов в коде
       пополнился позже, чем эти позиции были привязаны.

    Возвращает количество новых привязок (не считая переключений и
    доклассификаций)."""

    lots = db.query(SentLot).filter(SentLot.organization_id == org_id).all()
    # группируем лоты по Коду ТРУ — сумму сравниваем с допуском внутри группы
    lots_by_tru = {}
    for lot in lots:
        lots_by_tru.setdefault(lot.tru, []).append(lot)

    pending = (
        db.query(PlannedPurchase)
        .filter(PlannedPurchase.organization_id == org_id)
        .filter(PlannedPurchase.matched_lot_id.is_(None))
        .all()
    )

    matched = 0
    dirty = False
    for pp in pending:
        best = _best_matching_lot(pp, lots_by_tru)
        if best is not None:
            pp.matched_lot_id = best.id
            pp.lot_status_text = best.status or ""
            pp.final_state = classify_status_text(best.status or "")
            pp.updated_at = datetime.utcnow()
            matched += 1
            dirty = True

    reopened = (
        db.query(PlannedPurchase)
        .filter(PlannedPurchase.organization_id == org_id)
        .filter(PlannedPurchase.final_state == "reannounce")
        .filter(PlannedPurchase.matched_lot_id.isnot(None))
        .all()
    )
    for pp in reopened:
        best = _best_matching_lot(pp, lots_by_tru)
        if best is not None and best.id != pp.matched_lot_id:
            pp.matched_lot_id = best.id
            pp.lot_status_text = best.status or ""
            pp.final_state = classify_status_text(best.status or "")
            pp.updated_at = datetime.utcnow()
            dirty = True

    unresolved = (
        db.query(PlannedPurchase)
        .filter(PlannedPurchase.organization_id == org_id)
        .filter(PlannedPurchase.matched_lot_id.isnot(None))
        .filter(PlannedPurchase.final_state.is_(None))
        .filter(PlannedPurchase.lot_status_text != "")
        .all()
    )
    for pp in unresolved:
        state = classify_status_text(pp.lot_status_text)
        if state:
            pp.final_state = state
            pp.updated_at = datetime.utcnow()
            dirty = True

    if dirty:
        db.commit()
    return matched


def compute_status(pp: PlannedPurchase, today: date | None = None) -> str:
    """Возвращает один из: planned / soon / announced / attention / completed / reannounce."""
    if pp.final_state in ("completed", "reannounce", "attention"):
        return pp.final_state
    if pp.matched_lot_id:
        return "announced"

    today = today or date.today()
    try:
        planned_first = date(pp.plan_year, pp.planned_month, 1)
    except (TypeError, ValueError):
        return "planned"

    soon_from = planned_first - timedelta(days=PGZ_SOON_THRESHOLD_DAYS)
    if today >= soon_from:
        return "soon"
    return "planned"


STATUS_META = {
    "planned":    {"label": "Запланирована",                    "badge": "bg-slate-100 text-slate-600",   "row": ""},
    "soon":       {"label": "Скоро объявление",                  "badge": "bg-amber-100 text-amber-700",   "row": "bg-amber-50"},
    "announced":  {"label": "Объявлена на портале",               "badge": "bg-blue-100 text-blue-700",     "row": "bg-blue-50"},
    "attention":  {"label": "Требует внимания",                   "badge": "bg-orange-100 text-orange-700", "row": "bg-orange-50"},
    "completed":  {"label": "Завершена",                          "badge": "bg-emerald-100 text-emerald-700", "row": "bg-emerald-50"},
    "reannounce": {"label": "Требуется повторное объявление",     "badge": "bg-red-100 text-red-700",       "row": "bg-red-50"},
}

# Порядок срочности для сортировки таблицы «План закупок» — самое
# требующее внимания сверху.
PRIORITY_ORDER = {
    "reannounce": 0,
    "attention": 1,
    "soon": 2,
    "announced": 3,
    "planned": 4,
    "completed": 5,
}

MONTH_NAMES_RU = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель", 5: "Май", 6: "Июнь",
    7: "Июль", 8: "Август", 9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь",
}


def status_meta_for(pp: PlannedPurchase, today: date | None = None) -> dict:
    key = compute_status(pp, today)
    meta = dict(STATUS_META[key])
    meta["key"] = key
    return meta

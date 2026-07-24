"""Синхронизация правил поиска (Target: сумма + Код ТРУ) с последним
импортированным планом закупок — чтобы не вводить 50-100 позиций руками
каждый год.

Синхронизация выполняется по конкретному (organization_id, plan_year) —
только за тот год, который только что загрузили. Так при импорте плана
на следующий год старые авто-правила заменяются новыми, а не копятся
годами. Правила, добавленные администратором вручную (from_pgz=False),
никогда не трогаются."""
from sqlalchemy.orm import Session

from .models import PlannedPurchase, ProcessedAnnouncement, Target


def sync_targets_from_plan(db: Session, organization_id: int, plan_year: int) -> int:
    # убираем предыдущие авто-правила этой организации (за любой год —
    # актуальным должен остаться только последний загруженный план)
    db.query(Target).filter(
        Target.organization_id == organization_id,
        Target.from_pgz.is_(True),
    ).delete(synchronize_session=False)

    pairs = {
        (pp.tru, pp.amount)
        for pp in db.query(PlannedPurchase).filter(
            PlannedPurchase.organization_id == organization_id,
            PlannedPurchase.plan_year == plan_year,
        ).all()
        if pp.tru and pp.amount
    }

    # не дублируем правило, если такое же (сумма+ТРУ) уже добавлено вручную
    manual_pairs = {
        (t.tru, t.amount)
        for t in db.query(Target).filter(
            Target.organization_id == organization_id,
            Target.from_pgz.is_(False),
        ).all()
    }

    created = 0
    for tru, amount in pairs:
        if (tru, amount) in manual_pairs:
            continue
        db.add(Target(organization_id=organization_id, amount=amount, tru=tru, from_pgz=True))
        created += 1

    db.commit()
    return created


def delete_plan(db: Session, organization_id: int, plan_year: int) -> dict:
    """Полностью удаляет позиции плана закупок организации за указанный год —
    на случай ошибочной загрузки не того файла (напр. весь ПГЗ компании
    вместо откорректированного файла филиала). Обычная повторная загрузка
    (import_rows) — это upsert по "№", она обновляет/добавляет позиции из
    нового файла, но НИКОГДА не удаляет лишние, оставшиеся от предыдущей
    ошибочной загрузки — поэтому для отката нужна отдельная функция.

    Заодно вычищает авто-правила поиска (Target.from_pgz=True), у которых
    после удаления не осталось ни одной позиции плана организации с такой
    же парой (сумма, Код ТРУ) — иначе эти правила остаются в поиске
    навсегда и продолжают дёргать вкладку "Лоты" для чужих объявлений.
    Правила, добавленные вручную (from_pgz=False), не трогает никогда."""
    deleted_purchases = db.query(PlannedPurchase).filter(
        PlannedPurchase.organization_id == organization_id,
        PlannedPurchase.plan_year == plan_year,
    ).delete(synchronize_session=False)
    db.commit()

    remaining_pairs = {
        (pp.tru, pp.amount)
        for pp in db.query(PlannedPurchase).filter(
            PlannedPurchase.organization_id == organization_id,
        ).all()
        if pp.tru and pp.amount
    }

    deleted_targets = 0
    for t in db.query(Target).filter(
        Target.organization_id == organization_id,
        Target.from_pgz.is_(True),
    ).all():
        if (t.tru, t.amount) not in remaining_pairs:
            db.delete(t)
            deleted_targets += 1
    db.commit()

    return {"deleted_purchases": deleted_purchases, "deleted_targets": deleted_targets}


def reset_processed_announcements(db: Session, organization_id: int) -> int:
    """Сбрасывает историю "уже просмотренных" объявлений организации.

    ProcessedAnnouncement — это "не проверять это объявление снова", но
    решение когда-то принималось по ТОГДАШНЕМУ набору правил поиска. Если
    правила поменялись (новый/уточнённый импорт плана), старые объявления,
    которые раньше не дали совпадений, могли бы совпасть с новыми
    правилами — но без сброса программа их больше никогда не откроет.
    Дублей уведомлений это не создаёт: отправленные лоты (SentLot)
    отдельно защищены от повторной отправки по своему ключу."""
    count = db.query(ProcessedAnnouncement).filter(
        ProcessedAnnouncement.organization_id == organization_id
    ).delete(synchronize_session=False)
    db.commit()
    return count

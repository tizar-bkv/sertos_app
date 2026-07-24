from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Boolean, DateTime, ForeignKey, Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from .database import Base


class Organization(Base):
    """Организация-заказчик, которую мы мониторим (ЦА, ЮВРЦОВД и т.д.)"""
    __tablename__ = "organizations"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)          # человекочитаемое имя, напр. "ЮВРЦОВД"
    bin = Column(String, nullable=False)            # БИН заказчика для фильтра на goszakup
    tg_token = Column(String, default="")            # свой телеграм-бот токен
    tg_chat_id = Column(String, default="")          # своя телеграм-группа
    notify_email = Column(String, default="")        # email доменной группы — дублирует уведомления из Telegram
    schedule_minutes = Column(Integer, default=60)   # интервал автозапуска, мин
    work_hours_start = Column(Integer, default=8)
    work_hours_end = Column(Integer, default=18)
    weekdays_only = Column(Boolean, default=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    title_keywords = Column(String, default="")       # алиасы через запятую, напр. "ЮВ РЦ ОВД, Юго-Восточный" —
                                                        # по ним отсеиваем в заголовке объявления чужие филиалы,
                                                        # т.к. БИН общий на всю компанию и разные филиалы не различает
    search_start_date = Column(String, nullable=True)  # "дд.мм.гггг" — с какой даты искать объявления на
                                                        # goszakup. Если пусто — по умолчанию берём скользящее
                                                        # окно "сегодня минус 30 дней" (см. resolve_search_start_date
                                                        # в monitor.py). Задать вручную, например, "01.01.2026",
                                                        # чтобы разово пересканировать более широкий период.

    targets = relationship("Target", back_populates="organization", cascade="all, delete-orphan")


class Target(Base):
    """Правило поиска: сумма + Код ТРУ для конкретной организации"""
    __tablename__ = "targets"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    amount = Column(String, nullable=False)   # нормализованная сумма "1380600.00"
    tru = Column(String, nullable=False)
    from_pgz = Column(Boolean, default=False)  # True = сгенерировано автоматически из импорта плана

    organization = relationship("Organization", back_populates="targets")


class ProcessedAnnouncement(Base):
    """Уже просмотренные объявления (защита от повторной обработки)"""
    __tablename__ = "processed_announcements"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    number = Column(String, nullable=False)   # напр. "16191134-1"
    processed_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("organization_id", "number", name="uq_org_announcement"),
    )


class SentLot(Base):
    """Уже отправленные в Telegram лоты (защита от дублей)"""
    __tablename__ = "sent_lots"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    lot_key = Column(String, nullable=False)   # url|lot_no|amount|tru
    announcement_number = Column(String)
    lot_no = Column(String)
    name = Column(Text)
    extra = Column(Text)
    amount = Column(String)
    tru = Column(String)
    status = Column(String)
    url = Column(String)
    sent_at = Column(DateTime, default=datetime.utcnow)
    application_deadline = Column(DateTime, nullable=True)  # окончание приёма заявок (UTC),
                                                             # распарсено из счётчика #asNeeded в
                                                             # модалке лота; используется только для
                                                             # статуса "Требует внимания" (< 24ч)

    __table_args__ = (
        UniqueConstraint("organization_id", "lot_key", name="uq_org_lot"),
    )


class RunHistory(Base):
    """История запусков мониторинга (для раздела «Мониторинг»)"""
    __tablename__ = "run_history"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    started_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)
    status = Column(String, default="running")   # running / success / error
    found_count = Column(Integer, default=0)
    error_message = Column(Text, default="")
    log_text = Column(Text, default="")


class PlannedPurchase(Base):
    """Позиция Плана государственных закупок (ПГЗ), загруженная из xlsx.

    Импортируется отдельным файлом на организацию (ЦА или филиал — это
    решает администратор в форме загрузки, а не колонка файла). Каждая
    позиция затем сопоставляется по Коду ТРУ + сумме с уже найденными
    лотами (SentLot), что даёт статус «Объявлена на портале», а повторная
    проверка статуса лота в мониторинге — «Завершена» / «Требуется
    повторное объявление». Пока совпадения нет — статус вычисляется по
    плановому месяцу объявления («Скоро объявление» / плановая)."""
    __tablename__ = "planned_purchases"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)

    plan_year = Column(Integer, nullable=False)
    item_no = Column(String, nullable=False)             # № позиции в ПГЗ

    purchase_type = Column(String, default="")            # Товар / Услуга / Работа
    tru = Column(String, nullable=False)                   # Код ТРУ
    name = Column(Text, default="")                         # Наименование
    short_description = Column(Text, default="")
    additional_description = Column(Text, default="")
    unit = Column(String, default="")
    quantity = Column(String, default="")
    unit_price = Column(String, default="")
    amount = Column(String, nullable=False)                 # нормализованная сумма "1380600.00"
    planned_month = Column(Integer, nullable=False)          # 1-12
    delivery_term = Column(Text, default="")
    kato = Column(String, default="")
    advance_percent = Column(String, default="")
    customer = Column(String, default="")                    # Заказчик (текст из файла)
    delivery_place = Column(Text, default="")
    org_unit_label = Column(String, default="")              # "ЦА" / "Филиал ..." — informativно

    matched_lot_id = Column(Integer, ForeignKey("sent_lots.id"), nullable=True)
    lot_status_text = Column(String, default="")             # последний увиденный статус лота
    final_state = Column(String, nullable=True)               # None / "completed" / "reannounce"

    import_batch_id = Column(String, default="")             # для отслеживания, из какой загрузки
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    organization = relationship("Organization")
    matched_lot = relationship("SentLot")

    __table_args__ = (
        UniqueConstraint("organization_id", "plan_year", "item_no", name="uq_org_year_item"),
    )


class User(Base):
    """Пользователь веб-интерфейса"""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False)
    password_hash = Column(String, default="")   # у LDAP-пользователей пусто — пароль проверяет AD, не мы
    role = Column(String, default="viewer")   # admin / viewer
    auth_source = Column(String, default="local")   # "local" (пароль в этой БД) / "ldap" (проверяется в AD)
    created_at = Column(DateTime, default=datetime.utcnow)

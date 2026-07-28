"""
Логика мониторинга goszakup.gov.kz по организации.
Это переработанный maintest.py: вместо CSV/JSON-файлов состояние (правила,
обработанные объявления, отправленные лоты) хранится в БД, привязано к
конкретной Organization, и каждый прогон пишет запись в RunHistory —
это то, что видит раздел «Мониторинг» в интерфейсе.
"""
import os
import re
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import Organization, Target, ProcessedAnnouncement, SentLot, RunHistory
from .telegram_utils import tg_send
from .email_utils import send_email
from .utils import normalize_amount_str  # реэкспорт: main.py импортирует отсюда
from .pgz_status import relink_planned_purchases, classify_status_text

# Тот же часовой пояс, что и в scheduler.py (там своя копия константы —
# импортировать оттуда сюда нельзя, scheduler.py сам импортирует этот модуль,
# получился бы циклический импорт). Нужен только для меток времени в
# текстовом логе прогона (run.log_text) — сами даты в БД хранятся в UTC
# (datetime.utcnow()) и конвертируются в APP_TZ при показе в шаблоне.
APP_TZ = ZoneInfo(os.getenv("APP_TZ", "Asia/Almaty"))

NAV_TIMEOUT = 60000
HEADLESS = True

# Максимум объявлений на страницу поиска — задаём напрямую в URL, а не
# кликом по выпадающему списку (тот вариант падал с "Execution context was
# destroyed", т.к. смена значения триггерит навигацию страницы). 2000 —
# максимум, который поддерживает портал; на июль 2026 у одного БИН было
# ~1200 объявлений за год, так что запас есть, но не бесконечный —
# см. collect_all_announcements для догрузки следующих страниц, если
# объявлений в итоге окажется больше.
PAGE_SIZE = 2000
MAX_PAGES = 15

# Таблица лотов ВНУТРИ одного объявления тоже постранична (?tab=lots&page=2),
# если лотов в объявлении много — это отдельная пагинация от списка
# объявлений выше. MAX_LOT_PAGES — с большим запасом, т.к. у одного
# объявления лотов обычно немного, но встречаются исключения на десятки штук.
MAX_LOT_PAGES = 10

# Простой реестр "организация сейчас мониторится" — чтобы не запускать
# два прогона по одной организации одновременно (кнопка + расписание).
_running_lock = threading.Lock()
_running_orgs = set()


def build_search_url(org_bin: str, start_date: str = None) -> str:
    if not start_date:
        # с начала текущего года — раньше было захардкожено "01.01.2026",
        # что перестало бы работать сразу с 2027 года
        start_date = f"01.01.{datetime.now().year}"
    return (
        "https://goszakup.gov.kz/ru/search/announce?"
        f"filter%5Bcustomer%5D={org_bin}&"
        f"filter%5Bstart_date_from%5D={start_date}&"
        f"count_record={PAGE_SIZE}"
    )


# Минимальная глубина поиска — та же, что заказчик просил для UI-поля
# "с какой даты искать": уже отправленные лоты защищены от дублей через
# SentLot/ProcessedAnnouncement, так что сокращать окно ниже этого порога
# рискованно (можно упустить объявление, опубликованное на границе окна).
MIN_SEARCH_WINDOW_DAYS = 30


def resolve_search_start_date(org) -> str:
    """Дата "с" для build_search_url на основе настройки организации:
    - Organization.search_start_date задана вручную (напр. "01.01.2026" для
      разового широкого пересканирования) — используем её как есть;
    - не задана — скользящее окно по умолчанию: сегодня минус
      MIN_SEARCH_WINDOW_DAYS дней. Это и есть основной рычаг скорости —
      обычный прогон ищет только среди объявлений последнего месяца, а не
      по всему году, как было раньше."""
    manual = (getattr(org, "search_start_date", None) or "").strip()
    if manual:
        return manual
    since = datetime.now() - timedelta(days=MIN_SEARCH_WINDOW_DAYS)
    return since.strftime("%d.%m.%Y")


# Форма счётчика "Оставшееся время" в модалке лота (id="asNeeded" на
# goszakup, библиотека countdown.js): "1 День, 2 Часа, 21 Минута, 15 Секунд".
# Совпадение по первым буквам основы слова — переживает разные окончания
# (Часа/Часов, Минута/Минуты/Минут и т.п.), см. пояснение ниже по каждой
# группе.
_DEADLINE_DAYS_RE = re.compile(r"(\d+)\s*Д", re.IGNORECASE)
_DEADLINE_HOURS_RE = re.compile(r"(\d+)\s*Час", re.IGNORECASE)
_DEADLINE_MINUTES_RE = re.compile(r"(\d+)\s*Минут", re.IGNORECASE)
_DEADLINE_SECONDS_RE = re.compile(r"(\d+)\s*Секунд", re.IGNORECASE)


def parse_deadline_countdown(text: str, now: datetime = None) -> "datetime | None":
    """Парсит текст счётчика "Оставшееся время" в абсолютный дедлайн (UTC-
    naive, той же шкалы, что и datetime.utcnow() в остальной БД). Возвращает
    None, если в тексте нет ни одного распознанного числа — например, приём
    заявок уже закрыт и виджет показывает другой текст, или виджета вообще
    нет на странице. now передаётся явно только в тестах."""
    if not text:
        return None
    d = _DEADLINE_DAYS_RE.search(text)
    h = _DEADLINE_HOURS_RE.search(text)
    m = _DEADLINE_MINUTES_RE.search(text)
    s = _DEADLINE_SECONDS_RE.search(text)
    if not any((d, h, m, s)):
        return None
    delta = timedelta(
        days=int(d.group(1)) if d else 0,
        hours=int(h.group(1)) if h else 0,
        minutes=int(m.group(1)) if m else 0,
        seconds=int(s.group(1)) if s else 0,
    )
    base = now or datetime.utcnow()
    return base + delta


def extract_announcements_from_search(page, log):
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(800)
    rows = page.locator("table tbody tr")
    rows.first.wait_for(state="attached", timeout=30000)
    count = rows.count()

    result = []
    for i in range(count):
        row = rows.nth(i)
        strong = row.locator("strong")
        if strong.count() == 0:
            continue
        number = strong.first.inner_text().strip()
        link = row.locator("a[href*='/ru/announce/index/']")
        if link.count() == 0:
            continue
        href = link.first.get_attribute("href")
        if not href:
            continue
        url = href if href.startswith("http") else ("https://goszakup.gov.kz" + href)
        title = link.first.inner_text().strip()
        result.append({"number": number, "url": url, "title": title})

    return result


def parse_total_count(page) -> int:
    """Читает "Показано c 1 по 500 из 1211 записей" над таблицей результатов
    поиска. Возвращает None, если не удалось найти/распознать текст —
    вызывающий код должен считать это "не знаю", а не "записей нет"."""
    try:
        text = page.locator("text=/Показано c/i").first.inner_text(timeout=5000)
    except Exception:
        return None
    m = re.search(r"из\s+([\d\s\xa0]+)\s+запис", text)
    if not m:
        return None
    try:
        return int(re.sub(r"[\s\xa0]", "", m.group(1)))
    except ValueError:
        return None


def collect_all_announcements(page, log, base_url: str):
    """Загружает список объявлений постранично, пока не соберёт все (по
    данным "из N записей"), не достигнет MAX_PAGES или страница не
    перестанет отдавать новые номера. Это подстраховка на случай, если
    объявлений за год окажется больше PAGE_SIZE."""
    all_results = []
    seen_numbers = set()
    page_num = 1

    while True:
        url = base_url if page_num == 1 else f"{base_url}&page={page_num}"
        log(f"[ПЕРЕХОД] Открываю поиск (страница {page_num}): {url}")
        page.goto(url, timeout=NAV_TIMEOUT)

        results = extract_announcements_from_search(page, log)
        new_results = [r for r in results if r["number"] not in seen_numbers]
        for r in new_results:
            seen_numbers.add(r["number"])
        all_results.extend(new_results)

        total = parse_total_count(page)
        total_str = f" из {total}" if total is not None else ""
        log(f"[СПИСОК] Страница {page_num}: {len(results)} строк ({len(new_results)} новых), всего собрано {len(all_results)}{total_str}")

        if not results:
            break
        if total is not None and len(all_results) >= total:
            break
        if not new_results:
            # страница вернула то же самое, что и предыдущая — не зацикливаемся
            break
        if page_num >= MAX_PAGES:
            log(f"[СПИСОК] ⚠️ Достигнут предел в {MAX_PAGES} страниц ({MAX_PAGES * PAGE_SIZE} объявлений) — возможно, часть объявлений не собрана")
            break
        page_num += 1

    log(f"[СПИСОК] Итого собрано объявлений: {len(all_results)}")
    return all_results


def has_next_page(page, current_page_num: int) -> bool:
    """Есть ли ссылка на следующую страницу (и в списке объявлений, и в
    таблице лотов внутри объявления используется одна и та же схема
    пагинации через ?...&page=N)."""
    try:
        return page.locator(f"a[href*='page={current_page_num + 1}']").count() > 0
    except Exception:
        return False


def get_lot_details(page, lot_link_locator):
    try:
        lot_link_locator.scroll_into_view_if_needed()
        lot_link_locator.click(timeout=10000)
        modal = page.locator(".modal.in, .modal.show").first
        modal.wait_for(state="visible", timeout=15000)
        tru_td = modal.locator("tr:has(th:text-is('Код ТРУ')) td").first
        tru_td.wait_for(state="visible", timeout=15000)

        for _ in range(30):
            tru_val = tru_td.inner_text().strip() if tru_td.count() else ""
            if tru_val:
                break
            page.wait_for_timeout(100)
        else:
            tru_val = ""

        rows = modal.locator("tr:has(th):has(td)")
        data = {}
        for i in range(rows.count()):
            r = rows.nth(i)
            key = r.locator("th").first.inner_text().strip()
            val = r.locator("td").first.inner_text().strip()
            if key:
                data[key] = val

        if tru_val and not data.get("Код ТРУ", "").strip():
            data["Код ТРУ"] = tru_val

        # "Оставшееся время" до конца приёма заявок — не таблица th/td, а
        # виджет-счётчик (#asNeeded, countdown.js), поэтому читаем отдельно.
        # Используется только для статуса "Требует внимания" (< 24ч).
        try:
            countdown = modal.locator("#asNeeded").first
            if countdown.count():
                data["_deadline_dt"] = parse_deadline_countdown(countdown.inner_text().strip())
        except Exception:
            pass

        close_btn = modal.locator("button.close[data-dismiss='modal']").first
        if close_btn.count():
            close_btn.click(timeout=3000)
        else:
            page.keyboard.press("Escape")
        page.wait_for_timeout(150)
        return data
    except Exception:
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
        except Exception:
            pass
        return {}


def is_org_running(org_id: int) -> bool:
    with _running_lock:
        return org_id in _running_orgs


def _parse_keywords(raw: str) -> list:
    return [kw.strip().lower() for kw in (raw or "").split(",") if kw.strip()]


def load_org_keywords(db: Session) -> dict:
    """Ключевые слова в заголовках объявлений по каждой организации
    (Organization.title_keywords). Нужны, чтобы отличать «наш» филиал от
    чужого: БИН на портале общий на всю компанию («РГП «Казаэронавигация»
    целиком»), поэтому единственный надёжный признак принадлежности —
    упоминание филиала прямо в заголовке объявления."""
    return {
        org.id: _parse_keywords(org.title_keywords)
        for org in db.query(Organization).all()
    }


def title_belongs_to_other_org(title: str, org_id: int, org_keywords: dict) -> bool:
    """True, если заголовок явно называет ДРУГУЮ сконфигурированную
    организацию и не называет свою — такое объявление безопасно пропустить,
    не открывая вкладку «Лоты». Если заголовок никого конкретно не называет
    (общая закупка на всю компанию, обычно это ЦА) — не пропускаем: дальше
    разберётся сопоставление по сумме + Коду ТРУ."""
    own_kws = org_keywords.get(org_id) or []
    title_low = title.lower()
    if any(kw in title_low for kw in own_kws):
        return False
    for other_id, kws in org_keywords.items():
        if other_id == org_id:
            continue
        if any(kw in title_low for kw in kws):
            return True
    return False


def recheck_plan_statuses_for_org(db: Session, org: Organization, page, log):
    """Обновляет статусы позиций плана закупок (ПГЗ) этой организации:
    1) сопоставляет ещё не привязанные позиции с уже найденными лотами
       (Код ТРУ + сумма);
    2) для позиций, у которых лот уже найден, но победитель ещё не
       определён, повторно открывает страницу лотов объявления и читает
       актуальный текст статуса — так со временем ловим «Завершена» /
       «Требуется повторное объявление» без участия пользователя.
    Ничего не делает и не падает, если у организации нет загруженного
    плана — тогда просто нечего проверять."""
    from .models import PlannedPurchase

    new_matches = relink_planned_purchases(db, org.id)
    if new_matches:
        log(f"[ПЛАН] Сопоставлено с планом закупок новых позиций: {new_matches}")

    pending = (
        db.query(PlannedPurchase)
        .filter(PlannedPurchase.organization_id == org.id)
        .filter(PlannedPurchase.matched_lot_id.isnot(None))
        .filter(PlannedPurchase.final_state.is_(None))
        .all()
    )
    if not pending:
        return

    # группируем по странице объявления (matched_lot.url), чтобы не грузить
    # одну и ту же страницу лотов повторно ради разных позиций плана
    by_url = {}
    for pp in pending:
        lot = pp.matched_lot
        if not lot or not lot.url:
            continue
        by_url.setdefault(lot.url, []).append(pp)

    log(f"[ПЛАН] Проверяю актуальный статус для {len(by_url)} объявлени(й) по плану…")

    for lots_url, items in by_url.items():
        try:
            status_by_lot_no = {}
            any_rows_seen = False
            lot_page_num = 1

            while True:
                page_url = lots_url if lot_page_num == 1 else f"{lots_url}&page={lot_page_num}"
                page.goto(page_url, timeout=NAV_TIMEOUT)
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(400)

                table = page.locator("table:has-text('Плановая сумма')")
                if table.count() == 0:
                    table = page.locator("table").first
                lot_rows = table.locator("tr").filter(has=page.locator("td"))
                try:
                    lot_rows.first.wait_for(state="attached", timeout=15000)
                except PWTimeoutError:
                    break

                any_rows_seen = True
                rc = lot_rows.count()
                for i in range(rc):
                    tds = lot_rows.nth(i).locator("td")
                    if tds.count() < 13:
                        continue
                    lot_no = tds.nth(1).inner_text().strip()
                    status_by_lot_no[lot_no] = tds.nth(12).inner_text().strip()

                if not has_next_page(page, lot_page_num):
                    break
                lot_page_num += 1
                if lot_page_num > MAX_LOT_PAGES:
                    break

            if not any_rows_seen:
                log(f"[ПЛАН] ⚠️ Не удалось открыть {lots_url} для повторной проверки статуса")
                continue

            for pp in items:
                new_status = status_by_lot_no.get(pp.matched_lot.lot_no)
                if new_status is None:
                    continue
                pp.lot_status_text = new_status
                pp.matched_lot.status = new_status
                state = classify_status_text(new_status)
                if state:
                    pp.final_state = state
                    log(f"[ПЛАН] №{pp.item_no} «{pp.name[:40]}»: статус лота → {state} ({new_status})")
            db.commit()

        except Exception as e:
            log(f"[ПЛАН] ⚠️ Ошибка при проверке статуса {lots_url}: {e}")


def run_monitor_for_org(org_id: int):
    """Полный прогон мониторинга для одной организации. Пишет RunHistory,
    ProcessedAnnouncement, SentLot в БД и шлёт уведомления в Telegram этой
    организации. Безопасно вызывать из планировщика или из ручной кнопки —
    повторный запуск по той же организации, пока предыдущий не завершён,
    игнорируется."""

    with _running_lock:
        if org_id in _running_orgs:
            return
        _running_orgs.add(org_id)

    db: Session = SessionLocal()
    log_lines = []

    def log(msg: str):
        ts = datetime.now(APP_TZ).strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line)
        log_lines.append(line)
        # пишем в БД по ходу, чтобы интерфейс видел live-лог
        run.log_text = "\n".join(log_lines[-500:])
        db.add(run)
        db.commit()

    run = RunHistory(organization_id=org_id, status="running")
    db.add(run)
    db.commit()
    db.refresh(run)

    try:
        org = db.query(Organization).filter(Organization.id == org_id).first()
        if not org:
            raise RuntimeError("Организация не найдена")

        log(f"[СТАРТ] Мониторинг организации «{org.name}» (БИН {org.bin})")

        targets_by_amount = {}
        for t in db.query(Target).filter(Target.organization_id == org_id).all():
            targets_by_amount.setdefault(t.amount, set()).add(t.tru)
        log(f"[НАСТРОЙКИ] Загружено правил: {len(targets_by_amount)}")

        org_keywords = load_org_keywords(db)
        own_kws = org_keywords.get(org_id) or []
        log(f"[НАСТРОЙКИ] Ключевые слова филиала: {own_kws or '(не заданы — БИН общий на всю компанию, отсечения по заголовку не будет)'}")

        processed_numbers = {
            p.number for p in db.query(ProcessedAnnouncement).filter(
                ProcessedAnnouncement.organization_id == org_id
            ).all()
        }
        sent_keys = {
            s.lot_key for s in db.query(SentLot).filter(
                SentLot.organization_id == org_id
            ).all()
        }
        log(f"[СОСТОЯНИЕ] Уже обработано объявлений: {len(processed_numbers)}, отправлено лотов: {len(sent_keys)}")

        start_date = resolve_search_start_date(org)
        search_url = build_search_url((org.bin or "").strip(), start_date=start_date)
        log(f"[НАСТРОЙКИ] Ищу объявления с {start_date}"
            + (" (задано вручную)" if (org.search_start_date or "").strip() else f" (по умолчанию, последние {MIN_SEARCH_WINDOW_DAYS} дней)"))
        total_found = 0
        skipped_other_org = 0

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=HEADLESS)
            context = browser.new_context(viewport={"width": 1400, "height": 900}, locale="ru-RU")
            page = context.new_page()

            announcements = collect_all_announcements(page, log, search_url)

            for a in announcements:
                num = a["number"]
                url = a["url"]
                title = a.get("title", "")

                if num in processed_numbers:
                    continue

                # БИН на портале общий на всю компанию — если заголовок явно
                # называет ДРУГОЙ настроенный филиал (и не называет наш),
                # даже не открываем вкладку «Лоты». Не помечаем обработанным:
                # это дёшево перепроверить и в следующий раз (объявление могло
                # ещё не иметь заголовка при первом просмотре).
                if title_belongs_to_other_org(title, org_id, org_keywords):
                    skipped_other_org += 1
                    continue

                log(f"[ОБЪЯВЛЕНИЕ] ===== {num} =====")
                lots_url = url + "?tab=lots"

                found_in_announce = 0
                any_lot_rows_seen = False
                lot_page_num = 1

                # таблица лотов ВНУТРИ объявления тоже постранична — если
                # остановиться на первой странице, часть позиций (обычно
                # в объявлениях с десятками лотов) никогда не проверится
                while True:
                    page_url = lots_url if lot_page_num == 1 else f"{lots_url}&page={lot_page_num}"
                    page.goto(page_url, timeout=NAV_TIMEOUT)
                    page.wait_for_load_state("domcontentloaded")
                    page.wait_for_timeout(600)

                    table = page.locator("table:has-text('Плановая сумма')")
                    if table.count() == 0:
                        table = page.locator("table").first

                    lot_rows = table.locator("tr").filter(has=page.locator("td"))
                    try:
                        lot_rows.first.wait_for(state="attached", timeout=20000)
                    except PWTimeoutError:
                        break

                    any_lot_rows_seen = True
                    rc = lot_rows.count()
                    if lot_page_num > 1:
                        log(f"[ЛОТЫ] Страница {lot_page_num}: ещё {rc} строк(и)")

                    for i in range(rc):
                        tr = lot_rows.nth(i)
                        tds = tr.locator("td")
                        if tds.count() < 13:
                            continue

                        lot_click = tr.locator("a.btn-select-lot")
                        if lot_click.count() == 0:
                            continue

                        lot_no = tds.nth(1).inner_text().strip()
                        name = tds.nth(3).inner_text().strip()
                        extra = tds.nth(4).inner_text().strip()
                        plan_raw = tds.nth(8).inner_text().strip()
                        status_txt = tds.nth(12).inner_text().strip()

                        plan_norm = normalize_amount_str(plan_raw)
                        if not plan_norm or plan_norm not in targets_by_amount:
                            continue

                        details = get_lot_details(page, lot_click.first)
                        tru = (details.get("Код ТРУ") or "").strip()

                        expected_trus = targets_by_amount.get(plan_norm, set())
                        if tru not in expected_trus:
                            log(f"[ЛОТ {lot_no}] ❌ Сумма совпала, но Код ТРУ не наш. Ожидался: {sorted(expected_trus)}, получен: {tru}")
                            continue

                        lot_key = f"{url}|{lot_no}|{plan_norm}|{tru}"
                        if lot_key in sent_keys:
                            continue

                        sent_keys.add(lot_key)
                        db.add(SentLot(
                            organization_id=org_id,
                            lot_key=lot_key,
                            announcement_number=num,
                            lot_no=lot_no,
                            name=name,
                            extra=extra,
                            amount=plan_norm,
                            tru=tru,
                            status=status_txt,
                            url=lots_url,
                            application_deadline=details.get("_deadline_dt"),
                        ))
                        db.commit()

                        msg = (
                            f"🟢 [{org.name}] Объявление №{num}\n"
                            f"Лот: {lot_no}\n\n"
                            f"📦 {name}\n"
                            f"📝 {extra}\n"
                            f"💰 {plan_norm.replace('.', ',')} ₸\n"
                            f"📄 {status_txt}\n\n"
                            f"🔗 {lots_url}"
                        )
                        tg_send(org.tg_token, org.tg_chat_id, msg, log=log)
                        if org.notify_email:
                            send_email(org.notify_email, f"СЭРТОС: новый лот по объявлению №{num}", msg, log=log)
                        log(f"[ЛОТ {lot_no}] ✅ Совпадение найдено и отправлено")
                        found_in_announce += 1
                        total_found += 1

                    if not has_next_page(page, lot_page_num):
                        break
                    lot_page_num += 1
                    if lot_page_num > MAX_LOT_PAGES:
                        log(f"[ЛОТЫ] ⚠️ Достигнут предел в {MAX_LOT_PAGES} страниц лотов для объявления {num}")
                        break

                if not any_lot_rows_seen:
                    log("[ЛОТЫ] ⚠️ Строк лотов не найдено, объявление НЕ помечаю обработанным")
                    continue

                log(f"[ОБЪЯВЛЕНИЕ] Совпадений в объявлении: {found_in_announce}")
                processed_numbers.add(num)
                db.add(ProcessedAnnouncement(organization_id=org_id, number=num))
                db.commit()

            recheck_plan_statuses_for_org(db, org, page, log)

            context.close()
            browser.close()

        log(f"[ИТОГ] Всего найдено за прогон: {total_found}. Пропущено чужих филиалов по заголовку: {skipped_other_org}")
        run.status = "success"
        run.found_count = total_found

    except Exception as e:
        log(f"[ОШИБКА] {e}")
        run.status = "error"
        run.error_message = str(e)

    finally:
        run.finished_at = datetime.now()
        run.log_text = "\n".join(log_lines[-1000:])
        db.add(run)
        db.commit()
        db.close()
        with _running_lock:
            _running_orgs.discard(org_id)

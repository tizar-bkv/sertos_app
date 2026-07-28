import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request, Depends, Form, HTTPException, UploadFile, File
from fastapi.responses import RedirectResponse, HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.orm import Session

from .database import Base, engine, get_db, ensure_column
from .models import Organization, Target, ProcessedAnnouncement, SentLot, RunHistory, User, PlannedPurchase
from .auth import hash_password, verify_password, get_current_user, require_login, require_admin
from .ldap_auth import ldap_authenticate
from .monitor import run_monitor_for_org, is_org_running
from .scheduler import start_scheduler, reload_jobs, APP_TZ
from .pgz_import import parse_pgz_excel, import_rows
from .pgz_status import relink_planned_purchases, status_meta_for, MONTH_NAMES_RU, STATUS_META, PRIORITY_ORDER
from .pgz_targets import sync_targets_from_plan, reset_processed_announcements
from .backup import backup_now, list_backups, BACKUP_DIR

Base.metadata.create_all(bind=engine)
ensure_column("targets", "from_pgz", "BOOLEAN DEFAULT 0")
ensure_column("organizations", "title_keywords", "TEXT DEFAULT ''")
ensure_column("organizations", "notify_email", "TEXT DEFAULT ''")
ensure_column("organizations", "search_start_date", "TEXT")
ensure_column("users", "auth_source", "TEXT DEFAULT 'local'")
ensure_column("sent_lots", "application_deadline", "DATETIME")

app = FastAPI(title="СЭРТОС • Мониторинг госзакупок")
app.add_middleware(SessionMiddleware, secret_key=os.getenv("SECRET_KEY", "dev-secret-change-me"))
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")


def _localtime(dt, fmt="%d.%m.%Y %H:%M"):
    """Jinja-фильтр: даты в БД (RunHistory.started_at, SentLot.sent_at и т.п.)
    хранятся как datetime.utcnow() — наивные, без tzinfo, но фактически UTC.
    Раньше шаблоны выводили их через .strftime() напрямую, из-за чего в
    интерфейсе время показывалось в UTC, а не в APP_TZ (Asia/Almaty по
    умолчанию) — путало на несколько часов. Помечаем как UTC и конвертируем
    в APP_TZ перед форматированием."""
    if dt is None:
        return "—"
    aware = dt.replace(tzinfo=timezone.utc).astimezone(APP_TZ)
    return aware.strftime(fmt)


templates.env.filters["localtime"] = _localtime


@app.on_event("startup")
def on_startup():
    db = get_db().__next__()
    # создаём первого администратора, если пользователей ещё нет
    if db.query(User).count() == 0:
        admin_user = os.getenv("ADMIN_USERNAME", "admin")
        admin_pass = os.getenv("ADMIN_PASSWORD", "admin")
        db.add(User(username=admin_user, password_hash=hash_password(admin_pass), role="admin"))
        db.commit()
        print(f"[INIT] Создан администратор по умолчанию: {admin_user} (смените пароль!)")
    db.close()
    start_scheduler()


# ---------------------------------------------------------------- авторизация

@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if get_current_user(request, next(get_db())):
        return RedirectResponse("/monitoring", status_code=303)
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@app.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == username).first()

    # Сначала всегда проверяем локальный пароль (если для этого логина он
    # задан) — так локальный администратор входит даже если LDAP/AD
    # недоступны или неправильно настроены. Только если локальный вход не
    # подошёл, пробуем LDAP (если он включён в .env).
    if user and user.auth_source == "local" and user.password_hash and verify_password(password, user.password_hash):
        request.session["user_id"] = user.id
        return RedirectResponse("/monitoring", status_code=303)

    ldap_result = ldap_authenticate(username, password)
    if ldap_result:
        if user is None:
            user = User(username=ldap_result["username"], password_hash="", role=ldap_result["role"], auth_source="ldap")
            db.add(user)
        else:
            user.role = ldap_result["role"]
            user.auth_source = "ldap"
        db.commit()
        request.session["user_id"] = user.id
        return RedirectResponse("/monitoring", status_code=303)

    return templates.TemplateResponse("login.html", {"request": request, "error": "Неверный логин или пароль"})


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ---------------------------------------------------------------- мониторинг

@app.get("/", response_class=HTMLResponse)
def root(request: Request):
    return RedirectResponse("/monitoring", status_code=303)


@app.get("/monitoring", response_class=HTMLResponse)
def monitoring_page(request: Request, org_id: int = 0, db: Session = Depends(get_db)):
    user = require_login(request, db)
    orgs = db.query(Organization).order_by(Organization.name).all()

    q_runs = db.query(RunHistory)
    q_lots = db.query(SentLot)
    if org_id:
        q_runs = q_runs.filter(RunHistory.organization_id == org_id)
        q_lots = q_lots.filter(SentLot.organization_id == org_id)

    runs = q_runs.order_by(RunHistory.started_at.desc()).limit(20).all()
    lots = q_lots.order_by(SentLot.sent_at.desc()).limit(100).all()

    org_by_id = {o.id: o for o in orgs}
    statuses = []
    for o in orgs:
        last_run = (
            db.query(RunHistory)
            .filter(RunHistory.organization_id == o.id)
            .order_by(RunHistory.started_at.desc())
            .first()
        )
        statuses.append({
            "org": o,
            "running": is_org_running(o.id),
            "last_run": last_run,
        })

    return templates.TemplateResponse("monitoring.html", {
        "request": request, "user": user, "orgs": orgs, "org_id": org_id,
        "runs": runs, "lots": lots, "org_by_id": org_by_id, "statuses": statuses,
    })


@app.post("/api/run/{org_id}")
def api_run(org_id: int, request: Request, db: Session = Depends(get_db)):
    require_login(request, db)  # и viewer, и admin могут запустить проверку вручную
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(404, "Организация не найдена")
    if is_org_running(org_id):
        return {"ok": False, "message": "Уже выполняется"}
    threading.Thread(target=run_monitor_for_org, args=(org_id,), daemon=True).start()
    return {"ok": True}


@app.get("/api/status")
def api_status(request: Request, db: Session = Depends(get_db)):
    require_login(request, db)
    orgs = db.query(Organization).all()
    result = []
    for o in orgs:
        last_run = (
            db.query(RunHistory)
            .filter(RunHistory.organization_id == o.id)
            .order_by(RunHistory.started_at.desc())
            .first()
        )
        result.append({
            "org_id": o.id,
            "org_name": o.name,
            "running": is_org_running(o.id),
            "last_status": last_run.status if last_run else None,
            "last_started": last_run.started_at.isoformat() if last_run else None,
            "last_finished": last_run.finished_at.isoformat() if last_run and last_run.finished_at else None,
            "found_count": last_run.found_count if last_run else 0,
        })
    return result


@app.get("/api/run/{run_id}/log", response_class=HTMLResponse)
def api_run_log(run_id: int, request: Request, db: Session = Depends(get_db)):
    require_login(request, db)
    run = db.query(RunHistory).filter(RunHistory.id == run_id).first()
    if not run:
        raise HTTPException(404)
    return f"<pre class='text-xs whitespace-pre-wrap'>{run.log_text or '(пока пусто)'}</pre>"


# ---------------------------------------------------------------- настройки (только admin)

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, reset_ok: int = None, db: Session = Depends(get_db)):
    user = require_admin(request, db)
    orgs = db.query(Organization).order_by(Organization.name).all()
    users = db.query(User).order_by(User.username).all()
    targets_by_org = {o.id: db.query(Target).filter(Target.organization_id == o.id).all() for o in orgs}
    return templates.TemplateResponse("settings.html", {
        "request": request, "user": user, "orgs": orgs, "users": users, "targets_by_org": targets_by_org,
        "reset_ok": reset_ok, "now_year": datetime.now().year, "backups": list_backups(),
    })


def _validate_search_start_date(raw: str) -> str:
    """Пустая строка — ок (значит "по умолчанию, последние 30 дней", см.
    resolve_search_start_date в monitor.py). Если дата задана вручную —
    проверяем формат дд.мм.гггг и что окно поиска не короче 30 дней (нельзя
    случайно сузить период сильнее минимума, который сам заказчик просил)."""
    from .monitor import MIN_SEARCH_WINDOW_DAYS
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        parsed = datetime.strptime(raw, "%d.%m.%Y").date()
    except ValueError:
        raise HTTPException(400, "Дата должна быть в формате дд.мм.гггг")
    min_start = (datetime.now() - timedelta(days=MIN_SEARCH_WINDOW_DAYS)).date()
    if parsed > min_start:
        raise HTTPException(400, f"Минимальный период поиска — {MIN_SEARCH_WINDOW_DAYS} дней, укажите дату не позднее {min_start.strftime('%d.%m.%Y')}")
    return raw


@app.post("/settings/organizations")
def create_org(
    request: Request,
    name: str = Form(...),
    bin: str = Form(...),
    tg_token: str = Form(""),
    tg_chat_id: str = Form(""),
    notify_email: str = Form(""),
    schedule_minutes: int = Form(60),
    title_keywords: str = Form(""),
    search_start_date: str = Form(""),
    work_hours_start: int = Form(8),
    work_hours_end: int = Form(18),
    weekdays_only: bool = Form(False),
    db: Session = Depends(get_db),
):
    require_admin(request, db)
    db.add(Organization(
        name=name, bin=bin.strip(), tg_token=tg_token, tg_chat_id=tg_chat_id,
        notify_email=notify_email.strip(),
        schedule_minutes=schedule_minutes, title_keywords=title_keywords.strip(),
        search_start_date=_validate_search_start_date(search_start_date),
        work_hours_start=work_hours_start, work_hours_end=work_hours_end,
        weekdays_only=weekdays_only,
    ))
    db.commit()
    reload_jobs()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/organizations/{org_id}/update")
def update_org(
    org_id: int,
    request: Request,
    name: str = Form(...),
    bin: str = Form(...),
    tg_token: str = Form(""),
    tg_chat_id: str = Form(""),
    notify_email: str = Form(""),
    schedule_minutes: int = Form(60),
    is_active: bool = Form(False),
    title_keywords: str = Form(""),
    search_start_date: str = Form(""),
    work_hours_start: int = Form(8),
    work_hours_end: int = Form(18),
    weekdays_only: bool = Form(False),
    db: Session = Depends(get_db),
):
    require_admin(request, db)
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(404)
    if work_hours_start < 0 or work_hours_start > 23 or work_hours_end < 1 or work_hours_end > 24 or work_hours_start >= work_hours_end:
        raise HTTPException(400, "Некорректный диапазон рабочих часов")
    org.name, org.bin = name, bin.strip()
    org.tg_token, org.tg_chat_id = tg_token, tg_chat_id
    org.notify_email = notify_email.strip()
    org.schedule_minutes = schedule_minutes
    org.is_active = is_active
    org.title_keywords = title_keywords.strip()
    org.search_start_date = _validate_search_start_date(search_start_date)
    org.work_hours_start = work_hours_start
    org.work_hours_end = work_hours_end
    org.weekdays_only = weekdays_only
    db.commit()
    reload_jobs()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/organizations/{org_id}/reset-processed")
def reset_processed(org_id: int, request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(404)
    count = reset_processed_announcements(db, org_id)
    return RedirectResponse(f"/settings?reset_ok={count}", status_code=303)


@app.post("/settings/organizations/{org_id}/delete")
def delete_org(org_id: int, request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if org:
        db.delete(org)
        db.commit()
        reload_jobs()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/organizations/{org_id}/targets")
def add_target(org_id: int, request: Request, amount: str = Form(...), tru: str = Form(...), db: Session = Depends(get_db)):
    require_admin(request, db)
    from .monitor import normalize_amount_str
    norm = normalize_amount_str(amount)
    if not norm:
        raise HTTPException(400, "Некорректная сумма")
    db.add(Target(organization_id=org_id, amount=norm, tru=tru.strip()))
    db.commit()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/targets/{target_id}/delete")
def delete_target(target_id: int, request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    t = db.query(Target).filter(Target.id == target_id).first()
    if t:
        db.delete(t)
        db.commit()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/users")
def create_user(request: Request, username: str = Form(...), password: str = Form(...), role: str = Form("viewer"), db: Session = Depends(get_db)):
    require_admin(request, db)
    if db.query(User).filter(User.username == username).first():
        raise HTTPException(400, "Такой пользователь уже существует")
    db.add(User(username=username, password_hash=hash_password(password), role=role))
    db.commit()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/users/{user_id}/delete")
def delete_user(user_id: int, request: Request, db: Session = Depends(get_db)):
    admin = require_admin(request, db)
    if admin.id == user_id:
        raise HTTPException(400, "Нельзя удалить самого себя")
    u = db.query(User).filter(User.id == user_id).first()
    if u:
        db.delete(u)
        db.commit()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/backup/create")
def create_backup(request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    backup_now()
    return RedirectResponse("/settings", status_code=303)


@app.get("/settings/backup/download/{filename}")
def download_backup(filename: str, request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    # список сверяем с list_backups(), а не с filesystem напрямую — так
    # запрос вида "../../etc/passwd" просто не найдёт совпадения по имени
    if filename not in {b["name"] for b in list_backups()}:
        raise HTTPException(404)
    return FileResponse(os.path.join(BACKUP_DIR, filename), filename=filename, media_type="application/octet-stream")


# ---------------------------------------------------------------- план закупок (ПГЗ)

@app.get("/plan", response_class=HTMLResponse)
def plan_page(
    request: Request,
    org_id: int = 0,
    year: int = 0,
    status: str = "",
    created: int = 0,
    updated: int = 0,
    skipped: int = 0,
    targets: int = 0,
    plan_deleted: int = 0,
    targets_deleted: int = 0,
    db: Session = Depends(get_db),
):
    user = require_login(request, db)
    orgs = db.query(Organization).order_by(Organization.name).all()
    org_by_id = {o.id: o for o in orgs}

    # дёшево (без сети) — подтягивает новые привязки к лотам и доразбирает
    # статусы, если справочник статусов в коде обновился позже, чем данные
    for o in ([org_by_id[org_id]] if org_id and org_id in org_by_id else orgs):
        relink_planned_purchases(db, o.id)

    years = sorted(
        {y for (y,) in db.query(PlannedPurchase.plan_year).distinct().all()},
        reverse=True,
    )

    q = db.query(PlannedPurchase)
    if org_id:
        q = q.filter(PlannedPurchase.organization_id == org_id)
    if year:
        q = q.filter(PlannedPurchase.plan_year == year)

    items = q.order_by(PlannedPurchase.planned_month, PlannedPurchase.item_no).all()

    rows = []
    status_counts = {}
    for pp in items:
        meta = status_meta_for(pp)
        status_counts[meta["key"]] = status_counts.get(meta["key"], 0) + 1
        if status and meta["key"] != status:
            continue
        rows.append({"pp": pp, "meta": meta, "org": org_by_id.get(pp.organization_id)})

    # срочные статусы — наверх; внутри одного статуса — как в файле плана (месяц, №)
    def _item_no_num(v: str) -> int:
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    rows.sort(key=lambda r: (PRIORITY_ORDER.get(r["meta"]["key"], 99), r["pp"].planned_month, _item_no_num(r["pp"].item_no)))

    return templates.TemplateResponse("plan.html", {
        "request": request, "user": user, "orgs": orgs, "org_by_id": org_by_id, "org_id": org_id,
        "years": years, "year": year, "status": status, "rows": rows,
        "status_counts": status_counts, "month_names": MONTH_NAMES_RU, "status_meta": STATUS_META,
        "import_result": {"created": created, "updated": updated, "skipped": skipped, "targets": targets} if (created or updated or skipped) else None,
        "delete_result": {"plan_deleted": plan_deleted, "targets_deleted": targets_deleted} if plan_deleted else None,
        "now_year": datetime.now().year,
    })


@app.post("/plan/import")
async def plan_import(
    request: Request,
    organization_id: int = Form(...),
    plan_year: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    require_admin(request, db)
    org = db.query(Organization).filter(Organization.id == organization_id).first()
    if not org:
        raise HTTPException(404, "Организация не найдена")

    content = await file.read()
    try:
        rows, warnings = parse_pgz_excel(content)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not rows:
        detail = "В файле не найдено ни одной корректной позиции плана."
        if warnings:
            detail += " " + warnings[0]
        raise HTTPException(400, detail)

    stats = import_rows(db, organization_id, plan_year, rows)
    relink_planned_purchases(db, organization_id)
    targets_created = sync_targets_from_plan(db, organization_id, plan_year)

    # правила поиска поменялись — старые "обработанные" объявления могли
    # не совпасть по прошлым правилам, но совпасть по новым; без сброса
    # они бы больше никогда не перепроверились
    reset_processed_announcements(db, organization_id)

    # сразу запускаем мониторинг по этой организации, не дожидаясь расписания —
    # чтобы свежесозданные правила поиска (сумма+ТРУ) сработали немедленно
    if not is_org_running(organization_id):
        threading.Thread(target=run_monitor_for_org, args=(organization_id,), daemon=True).start()

    return RedirectResponse(
        f"/plan?org_id={organization_id}&year={plan_year}"
        f"&created={stats['created']}&updated={stats['updated']}&skipped={len(warnings)}"
        f"&targets={targets_created}",
        status_code=303,
    )


@app.post("/plan/rematch/{org_id}")
def plan_rematch(org_id: int, request: Request, db: Session = Depends(get_db)):
    require_login(request, db)
    matched = relink_planned_purchases(db, org_id)
    return {"ok": True, "matched": matched}


@app.post("/plan/{org_id}/{year}/delete")
def plan_delete(org_id: int, year: int, request: Request, db: Session = Depends(get_db)):
    """Полностью удаляет позиции плана организации за год — например, если
    случайно загрузили не тот файл (весь ПГЗ компании вместо файла филиала).
    Обычная повторная загрузка (upsert по "№") лишнее не удаляет, поэтому
    для отката нужен отдельный явный шаг."""
    require_admin(request, db)
    from .pgz_targets import delete_plan
    result = delete_plan(db, org_id, year)
    return RedirectResponse(
        f"/plan?org_id={org_id}&year=0"
        f"&plan_deleted={result['deleted_purchases']}&targets_deleted={result['deleted_targets']}",
        status_code=303,
    )

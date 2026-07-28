import os
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger

from .database import SessionLocal
from .models import Organization
from .monitor import run_monitor_for_org
from .backup import backup_now

# Часовой пояс задаём явно через встроенный zoneinfo (не через переменную TZ
# и не через автоопределение tzlocal — оно в контейнерах нестабильно и не
# знает устаревших имён зон вроде Asia/Astana). По умолчанию — Алматы.
APP_TZ = ZoneInfo(os.getenv("APP_TZ", "Asia/Almaty"))

scheduler = BackgroundScheduler(timezone=APP_TZ)


def _job_wrapper(org_id: int):
    """Уважает рабочие часы/будни организации перед запуском."""
    from datetime import datetime
    db = SessionLocal()
    org = db.query(Organization).filter(Organization.id == org_id).first()
    db.close()
    if not org or not org.is_active:
        return

    now = datetime.now(APP_TZ)
    if org.weekdays_only and now.weekday() >= 5:
        return
    if not (org.work_hours_start <= now.hour < org.work_hours_end):
        return

    run_monitor_for_org(org_id)


def reload_jobs():
    """Пересобирает задания планировщика по текущему состоянию БД.
    Вызывать после любого изменения организаций (создание/удаление/интервал)."""
    for job in scheduler.get_jobs():
        if job.id.startswith("org_"):
            job.remove()

    db = SessionLocal()
    orgs = db.query(Organization).filter(Organization.is_active == True).all()  # noqa: E712
    db.close()

    for org in orgs:
        scheduler.add_job(
            _job_wrapper,
            trigger=IntervalTrigger(minutes=max(org.schedule_minutes, 5)),
            args=[org.id],
            id=f"org_{org.id}",
            replace_existing=True,
            max_instances=1,
        )


def start_scheduler():
    if not scheduler.running:
        scheduler.start()
    reload_jobs()
    scheduler.add_job(
        backup_now,
        trigger=CronTrigger(hour=3, minute=0),
        id="daily_backup",
        replace_existing=True,
        max_instances=1,
    )

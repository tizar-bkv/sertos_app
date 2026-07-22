"""Отправка email-уведомлений (дублирование уведомлений о лотах в
доменную группу, помимо Telegram). Настройки — через SMTP_* в .env."""
import os
import smtplib
from email.mime.text import MIMEText


def send_email(to_addr: str, subject: str, body: str, log=print) -> bool:
    """Отправляет письмо через SMTP. Возвращает True/False. Никогда не
    бросает исключение наружу — по аналогии с tg_send(), чтобы сбой email
    не мешал остальной части прогона мониторинга (Telegram и т.д.)."""
    if not to_addr:
        return False

    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        log("[EMAIL] SMTP_HOST не задан в .env — пропуск отправки email")
        return False

    port = int(os.getenv("SMTP_PORT", "587") or 587)
    use_tls = os.getenv("SMTP_USE_TLS", "true").strip().lower() == "true"
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    from_addr = os.getenv("SMTP_FROM", "").strip() or (username or "sertos@localhost")

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr

    try:
        with smtplib.SMTP(host, port, timeout=30) as server:
            if use_tls:
                server.starttls()
            if username:
                server.login(username, password)
            server.sendmail(from_addr, [to_addr], msg.as_string())
        return True
    except Exception as e:
        log(f"[EMAIL] Ошибка отправки: {e}")
        return False

import requests


def tg_send(token: str, chat_id: str, text: str, log=print) -> bool:
    """Отправляет сообщение в Telegram-группу организации. Возвращает True/False."""
    if not token or not chat_id:
        log("[TG] Токен или chat_id не заданы для организации — пропуск отправки")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": False,
    }
    try:
        r = requests.post(url, json=payload, timeout=30, proxies={"http": None, "https": None})
        if r.status_code != 200:
            log(f"[TG] Ошибка отправки: {r.status_code} {r.text}")
            return False
        return True
    except Exception as e:
        log(f"[TG] Ошибка соединения: {e}")
        return False

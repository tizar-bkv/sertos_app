"""Небольшие общие функции, которые нужны и мониторингу, и импорту ПГЗ."""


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

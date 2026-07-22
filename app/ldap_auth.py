"""Аутентификация через LDAP / Active Directory.

Используется схема "поиск + повторный bind" (search+rebind) — стандартный
безопасный способ проверять пароль пользователя в AD, не завязываясь на
конкретный формат DN, который пользователь вводит в форме логина:

1. Подключаемся под служебной учётной записью (LDAP_BIND_DN/LDAP_BIND_PASSWORD)
   и ищем пользователя по логину (sAMAccountName) в LDAP_BASE_DN.
2. Если нашли — пробуем ПОВТОРНО подключиться, но уже под найденным DN
   пользователя и введённым им паролем. Успех этого второго bind и есть
   подтверждение, что пароль верный (сам LDAP всё проверяет, нам не нужно
   ничего сравнивать/хэшировать самостоятельно).
3. Роль в СЭРТОС (admin/viewer) определяется членством пользователя в
   группе LDAP_ADMIN_GROUP_DN — проверяем ВКЛЮЧАЯ вложенные группы через
   специальное расширение AD (LDAP_MATCHING_RULE_IN_CHAIN), а не только
   прямое членство, иначе группы-в-группе не сработают.

Если LDAP_ENABLED не включён, либо любая часть этой цепочки не удалась
(сеть недоступна, контроллер домена не отвечает, служебная учётка
неверна, пользователь не найден, пароль неверный) — функция просто
возвращает None. Тогда main.py остаётся на локальной проверке пароля,
поэтому неполадки с AD никогда не блокируют вход локального
администратора."""
import os

from ldap3 import Server, Connection, ALL, SUBTREE, BASE

# OID расширения Active Directory "LDAP_MATCHING_RULE_IN_CHAIN" — позволяет
# найти группу с учётом вложенных групп одним запросом, без ручного обхода
# дерева членства.
_MATCHING_RULE_IN_CHAIN = "1.2.840.113556.1.4.1941"


def _get_conf():
    return {
        "enabled": os.getenv("LDAP_ENABLED", "false").strip().lower() == "true",
        "server": os.getenv("LDAP_SERVER", ""),
        "use_ssl": os.getenv("LDAP_USE_SSL", "false").strip().lower() == "true",
        "bind_dn": os.getenv("LDAP_BIND_DN", ""),
        "bind_password": os.getenv("LDAP_BIND_PASSWORD", ""),
        "base_dn": os.getenv("LDAP_BASE_DN", ""),
        "search_filter": os.getenv("LDAP_USER_SEARCH_FILTER", "(sAMAccountName={username})"),
        "admin_group_dn": os.getenv("LDAP_ADMIN_GROUP_DN", "").strip(),
    }


def _escape_filter_value(value: str) -> str:
    """Экранируем спецсимволы LDAP-фильтра вручную (без лишней зависимости
    от ldap3.utils.conv, которая в некоторых версиях лежит в другом месте)."""
    replacements = {
        "\\": "\\5c",
        "*": "\\2a",
        "(": "\\28",
        ")": "\\29",
        "\x00": "\\00",
    }
    return "".join(replacements.get(ch, ch) for ch in value)


def _is_member_of(conn: Connection, user_dn: str, group_dn: str) -> bool:
    """Проверка членства пользователя в группе, включая вложенные группы,
    через AD-расширение LDAP_MATCHING_RULE_IN_CHAIN."""
    try:
        conn.search(
            search_base=group_dn,
            search_filter=f"(member:{_MATCHING_RULE_IN_CHAIN}:={user_dn})",
            search_scope=BASE,
            attributes=["cn"],
        )
        return len(conn.entries) > 0
    except Exception:
        return False


def ldap_authenticate(username: str, password: str, log=print) -> dict | None:
    """Возвращает {"username": ..., "role": "admin"|"viewer"} при успехе,
    иначе None. Само по себе никогда не бросает исключение наружу — любая
    ошибка молча трактуется как "LDAP недоступен/не подошёл", чтобы вызывающий
    код мог спокойно остаться на локальной аутентификации."""
    conf = _get_conf()
    if not conf["enabled"]:
        return None
    if not username or not password:
        return None
    if not conf["server"] or not conf["base_dn"] or not conf["bind_dn"]:
        log("[LDAP] Не заданы LDAP_SERVER/LDAP_BASE_DN/LDAP_BIND_DN — пропуск LDAP-проверки")
        return None

    try:
        server = Server(conf["server"], use_ssl=conf["use_ssl"], get_info=ALL)

        # шаг 1: под служебной учёткой ищем DN пользователя по логину
        search_conn = Connection(server, user=conf["bind_dn"], password=conf["bind_password"], auto_bind=True)
        safe_username = _escape_filter_value(username)
        search_filter = conf["search_filter"].format(username=safe_username)
        search_conn.search(
            search_base=conf["base_dn"],
            search_filter=search_filter,
            search_scope=SUBTREE,
            attributes=["distinguishedName"],
        )
        if not search_conn.entries:
            log(f"[LDAP] Пользователь '{username}' не найден в каталоге")
            search_conn.unbind()
            return None
        user_dn = search_conn.entries[0].entry_dn
        search_conn.unbind()

        # шаг 2: пробуем зайти под самим пользователем — так проверяется пароль
        user_conn = Connection(server, user=user_dn, password=password)
        if not user_conn.bind():
            log(f"[LDAP] Неверный пароль для '{username}'")
            return None

        role = "viewer"
        if conf["admin_group_dn"]:
            # членство проверяем отдельным поиском под служебной учёткой —
            # у самого пользователя может не быть прав читать группы каталога
            admin_check_conn = Connection(server, user=conf["bind_dn"], password=conf["bind_password"], auto_bind=True)
            if _is_member_of(admin_check_conn, user_dn, conf["admin_group_dn"]):
                role = "admin"
            admin_check_conn.unbind()

        user_conn.unbind()
        log(f"[LDAP] '{username}' успешно прошёл LDAP-аутентификацию, роль: {role}")
        return {"username": username, "role": role}

    except Exception as e:
        log(f"[LDAP] Ошибка LDAP-аутентификации: {e}")
        return None

import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SITE = os.environ.get("SITE_URL", "https://sdu-library-booking.onrender.com").rstrip("/")
STUDENT = os.environ.get("STUDENT_EMAIL", "250107078@sdu.edu.kz").lower()
LIBRARIAN = os.environ.get("LIBRARIAN_EMAIL", "librarian@sdu.edu.kz").lower()
DATABASE = os.environ.get("DATABASE_URL")
TODAY = datetime.now(ZoneInfo("Asia/Almaty")).date()
AUTO = "--auto" in sys.argv

BOLD, GREEN, RED, DIM, END = "\033[1m", "\033[32m", "\033[31m", "\033[2m", "\033[0m"


def step(title):
    if not AUTO:
        input(f"\n{DIM}[Enter → {title}]{END}")
    print(f"\n{BOLD}== {title} =={END}")


def call(path, method="GET", data=None, token=None, show=True):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(SITE + path, body, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            status, result = response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        status, result = error.code, json.loads(error.read() or b"null")
    except urllib.error.URLError as error:
        sys.exit(f"Нет связи с {SITE}: {error.reason}")
    if show:
        color = GREEN if status < 400 else RED
        detail = result.get("detail") if isinstance(result, dict) and status >= 400 else ""
        print(f"  {method} {path} → {color}{status}{END} {detail if isinstance(detail, str) else ''}")
    return status, result


def login(email):
    password = os.environ.get("STUDENT_PASSWORD" if email == STUDENT else "LIBRARIAN_PASSWORD") \
        or getpass.getpass(f"  Пароль {email}: ")
    status, result = call("/auth/login", "POST", {"username": email, "password": password})
    if status != 200:
        sys.exit(f"  Не удалось войти как {email}")
    me = call("/auth/me", token=result["access_token"], show=False)[1]
    print(f"  {email} · {'библиотекарь (coordinator)' if me['coordinator'] else 'студент'}")
    return result["access_token"]


def bookings_table(token):
    for b in call("/bookings/me", token=token)[1][:5]:
        state = "cancelled" if b["cancelled"] else "checked in" if b["checked_in_at"] else "active"
        print(f"    #{b['id']:<4} {b['room_name'][:32]:<32} {b['day']} {b['starts_at'][:5]}  {b['participants']:>2} чел.  {state}")


def free_slot(room, days):
    for day in days:
        for slot in call(f"/rooms/{room['id']}/slots?day={day.isoformat()}", show=False)[1]:
            if slot["available"]:
                return day.isoformat(), slot["starts_at"]
    sys.exit("  Нет свободных слотов на неделю вперёд")


def sql():
    if not DATABASE:
        print(f"  {DIM}DATABASE_URL не задан — запрос к базе пропущен{END}")
        return
    import psycopg
    query = """SELECT b.id, r.name, b.day, b.starts_at, b.participants, b.cancelled, b.checked_in_at
               FROM bookings b JOIN rooms r ON r.id = b.room_id ORDER BY b.id DESC LIMIT 6"""
    print(f"  {DIM}{' '.join(query.split())};{END}")
    with psycopg.connect(DATABASE) as db:
        for row in db.execute(query):
            checked = row[6].strftime("%H:%M") if row[6] else "—"
            print(f"    #{row[0]:<4} {row[1][:32]:<32} {row[2]} {str(row[3])[:5]}  {row[4]:>2}  cancelled={row[5]!s:<5}  checked_in={checked}")


def main():
    print(f"{BOLD}SDU Library Booking · демо через API{END}\nСайт: {SITE}")
    call("/rooms", show=False)

    step("Login: студент и библиотекарь")
    student, librarian = login(STUDENT), login(LIBRARIAN)

    rooms = {room["map_position"]: room for room in call("/rooms", show=False)[1]}
    g1, c1 = rooms["small1"], rooms["hall1"]
    week = [TODAY + timedelta(days=n) for n in range(0, 8)]

    step("CREATE: студент бронирует G1 на 4 человек")
    day, start = free_slot(g1, week)
    status, booking = call("/bookings", "POST", {"room_id": g1["id"], "day": day, "starts_at": start, "participants": 4}, student)
    if status != 201:
        sys.exit("  Бронь не создалась")

    step("READ: My bookings студента")
    bookings_table(student)

    step("UPDATE: библиотекарь переименовывает C1 и возвращает название")
    original = {"name": c1["name"], "kind": c1["kind"], "floor": c1["floor"]}
    renamed = call(f"/rooms/{c1['id']}", "PUT", {**original, "name": "Conference hall (demo)"}, librarian)[1]
    print(f"    новое название: {renamed['name']}")
    call(f"/rooms/{c1['id']}", "PUT", original, librarian)

    step("REJECTED: неверные и запрещённые действия")
    call("/bookings", "POST", {"room_id": g1["id"], "day": day, "starts_at": start, "participants": 10}, student)
    call("/bookings", "POST", {"room_id": g1["id"], "day": day, "starts_at": start, "participants": 4}, librarian)
    call("/rooms", "POST", {"name": "Hack room", "kind": "group"}, student)
    call(f"/bookings/check-in/{booking['code']}", "POST", token=student)
    call("/bookings/me")
    print(f"  {DIM}422 — 10 человек в G1 · 409 — слот уже занят · 403 — студент не библиотекарь · 401 — без входа{END}")

    step("QR CHECK-IN: библиотекарь подтверждает приход")
    status, _ = call(f"/bookings/check-in/{booking['code']}", "POST", token=librarian)
    if status == 422:
        print(f"  {DIM}бронь не на сегодня — подтверждение возможно только в день брони{END}")
    else:
        call(f"/bookings/check-in/{booking['code']}", "POST", token=librarian)

    step("DELETE: студент отменяет бронь C1 на 8 человек")
    day2, start2 = free_slot(c1, week[1:])
    extra = call("/bookings", "POST", {"room_id": c1["id"], "day": day2, "starts_at": start2, "participants": 8}, student)[1]
    call(f"/bookings/{extra['id']}/cancel", "POST", token=student)

    step("PERSISTENCE: новый вход — данные на месте")
    bookings_table(login(STUDENT))

    step("POSTGRESQL: те же записи прямо в базе")
    sql()
    print(f"\n{GREEN}Готово.{END}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()

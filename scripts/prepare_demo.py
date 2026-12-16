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
TODAY = datetime.now(ZoneInfo("Asia/Almaty")).date()


def call(path, method="GET", data=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(SITE + path, body, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")
    except urllib.error.URLError as error:
        sys.exit(f"Нет связи с {SITE}: {error.reason}")


def check(label, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + label + (f" ({detail})" if detail and not ok else ""))
    return ok


def account(email):
    password = os.environ.get("STUDENT_PASSWORD" if email == STUDENT else "LIBRARIAN_PASSWORD") \
        or getpass.getpass(f"Пароль для {email}: ")
    credentials = {"username": email, "password": password}
    registered, body = call("/auth/register", "POST", credentials)
    if registered not in (201, 409):
        sys.exit(f"{email}: регистрация не удалась: {body}")
    status, body = call("/auth/login", "POST", credentials)
    if status != 200:
        sys.exit(f"{email}: неверный пароль для уже существующего аккаунта")
    check(f"{email}: {'создан' if registered == 201 else 'уже был'}, вход работает", True)
    return body["access_token"]


def book(token, room, people, days):
    for day in days:
        status, slots = call(f"/rooms/{room['id']}/slots?day={day.isoformat()}")
        for slot in slots if status == 200 else []:
            if not slot["available"]:
                continue
            data = {"room_id": room["id"], "day": day.isoformat(), "starts_at": slot["starts_at"], "participants": people}
            status, booking = call("/bookings", "POST", data, token)
            if status == 201:
                return booking
    return None


def main():
    database = os.environ.get("DATABASE_URL")
    print(f"Сайт: {SITE} (первый запрос может идти до минуты, пока Render просыпается)")
    status, _ = call("/rooms")
    if status != 200:
        sys.exit(f"Сайт не отвечает: {status}")

    print("\n1. Аккаунты")
    student, librarian = account(STUDENT), account(LIBRARIAN)

    print("\n2. Роль библиотекаря")
    if database:
        import psycopg
        with psycopg.connect(database) as db:
            db.execute("UPDATE users SET coordinator=true WHERE username=%s", (LIBRARIAN,))
    check(f"{LIBRARIAN} — координатор", call("/auth/me", token=librarian)[1]["coordinator"])
    check(f"{STUDENT} — обычный студент", not call("/auth/me", token=student)[1]["coordinator"])

    print("\n3. Демо-данные")
    rooms = {room["map_position"]: room for room in call("/rooms")[1]}
    week = [TODAY + timedelta(days=n) for n in range(1, 8)]
    today = book(student, rooms["small1"], 4, [TODAY])
    if check("бронь G1 на сегодня для QR-подтверждения", today is not None, "свободных слотов сегодня нет — запустите утром"):
        status, _ = call(f"/bookings/check-in/{today['code']}", "POST", token=librarian)
        check("библиотекарь подтвердил приход по QR", status == 200, status)
    check("бронь C1 на 8 человек", book(student, rooms["hall1"], 8, week) is not None)
    check("бронь C2 на 20 человек", book(student, rooms["hall2"], 20, week) is not None)
    cancelled = book(student, rooms["small2"], 5, week)
    if check("бронь G2 на 5 человек", cancelled is not None):
        status, _ = call(f"/bookings/{cancelled['id']}/cancel", "POST", token=student)
        check("бронь G2 отменена (история сохранилась)", status == 200, status)

    print("\n4. Запреты, которые покажем комиссии")
    status, _ = call("/bookings", "POST", {"room_id": rooms["small1"]["id"], "day": week[0].isoformat(),
                                            "starts_at": "10:30:00", "participants": 10}, student)
    check("10 человек в G1 → 422", status == 422, status)
    status, _ = call("/rooms", "POST", {"name": "Test", "kind": "group"}, student)
    check("студент создаёт комнату → 403", status == 403, status)
    if today:
        status, _ = call(f"/bookings/check-in/{today['code']}", token=student)
        check("студент сканирует QR → 403", status == 403, status)
        status, _ = call(f"/bookings/check-in/{today['code']}", "POST", token=librarian)
        check("повторное подтверждение → 409", status == 409, status)
    status, _ = call("/bookings/me")
    check("без входа → 401", status == 401, status)

    if not database:
        print(f"\nГотово. Студент: {STUDENT}, библиотекарь: {LIBRARIAN}.")
        return
    print("\n5. Данные в PostgreSQL (этот же SELECT покажите на демо)")
    import psycopg
    with psycopg.connect(database) as db:
        rows = db.execute("""SELECT b.id, r.name, b.day, b.starts_at, b.participants, b.cancelled, b.checked_in_at
                             FROM bookings b JOIN rooms r ON r.id=b.room_id ORDER BY b.id DESC LIMIT 6""").fetchall()
    for row in rows:
        print("  ", " | ".join(str(value) for value in row))
    print(f"\nГотово. Студент: {STUDENT}, библиотекарь: {LIBRARIAN}. Откройте {SITE} и войдите.")


if __name__ == "__main__":
    main()

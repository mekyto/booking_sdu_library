import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.catalog import timetable
from app.main import app


@pytest.fixture(scope="module")
def client():
    url = os.environ["TEST_DATABASE_URL"]
    with psycopg.connect(url) as db:
        assert db.info.dbname.endswith("_test"), "Используйте отдельную БД с суффиксом _test"
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", url)
        env.setenv("JWT_SECRET", secrets.token_hex(32))
        with TestClient(app) as api:
            yield api


def account(client, coordinator=False):
    data = dict(username=uuid4().hex + "@sdu.edu.kz", password=secrets.token_hex(12))
    response = client.post("/auth/register", json=data)
    assert response.status_code == 201
    if coordinator:
        with psycopg.connect(os.environ["DATABASE_URL"]) as db:
            db.execute("UPDATE users SET coordinator=true WHERE id=%s", (response.json()["id"],))
    response = client.post("/auth/login", json=data)
    assert response.status_code == 200
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def test_auth(client):
    assert client.get("/bookings/me").status_code == 401
    assert client.get("/auth/me", headers={"Authorization": "Bearer invalid"}).status_code == 401
    data = dict(username=uuid4().hex + "@sdu.edu.kz", password="example-password")
    assert client.post("/auth/register", json={**data, "coordinator": True}).status_code == 422
    assert client.post("/auth/register", json=data).status_code == 201
    assert client.post("/auth/register", json=data).status_code == 409
    assert client.post("/auth/login", json={**data, "password": "incorrect"}).status_code == 401


@pytest.mark.parametrize("kind,count", [("group", 3), ("conference", 20)])
def test_booking_lifecycle(client, kind, count):
    admin, first, second = account(client, True), account(client), account(client)
    room = dict(name="Тестовая комната", kind=kind)
    assert client.post("/rooms", headers=first, json=room).status_code == 403
    response = client.post("/rooms", headers=admin, json=room)
    assert response.status_code == 201
    rid = response.json()["id"]
    path = f"/rooms/{rid}"
    assert client.put(path, headers=admin, json={**room, "name": "Тест 2"}).json()["name"] == "Тест 2"
    day = (date.today() + timedelta(days=2)).isoformat()
    slot_url = f"{path}/slots?day={day}"
    start = client.get(slot_url).json()[0]["starts_at"]
    data = dict(room_id=rid, day=day, starts_at=start, participants=count)
    for invalid in (dict(participants=7 if kind == "group" else 6), dict(starts_at="03:00"), dict(day="2001-01-01")):
        assert client.post("/bookings", headers=first, json={**data, **invalid}).status_code == 422
    barrier = Barrier(2)

    def submit(headers):
        barrier.wait()
        return client.post("/bookings", headers=headers, json=data)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, (first, second)))
    assert sorted(r.status_code for r in results) == [201, 409]
    winner = next(i for i, r in enumerate(results) if r.status_code == 201)
    owner, other = (first, second) if winner == 0 else (second, first)
    bid = results[winner].json()["id"]
    assert client.get(slot_url).json()[0]["available"] is False
    assert client.delete(path, headers=admin).status_code == 409
    assert client.get("/bookings/me", headers=other).json() == []
    assert client.get("/bookings/me", headers=owner).json()[0]["id"] == bid
    cancel = f"/bookings/{bid}/cancel"
    assert client.post(cancel, headers=other).status_code == 404
    assert client.post(cancel, headers=owner).json()["cancelled"]
    assert client.get(slot_url).json()[0]["available"]
    again = client.post("/bookings", headers=other, json=data)
    assert again.status_code == 201
    client.post(f"/bookings/{again.json()['id']}/cancel", headers=other)
    assert client.delete(path, headers=admin).status_code == 204
    assert client.get(path).status_code == 404
    assert client.get("/bookings/me", headers=owner).json()[0]["cancelled"]


@pytest.mark.parametrize("day,count,close", [(14, 12, "20:30"), (19, 9, "17:30"), (20, 5, "13:30")])
def test_hours(day, count, close):
    slots = list(timetable(date(2026, 12, day)))
    assert len(slots) == count
    assert slots[-1][1].strftime("%H:%M") == close


def test_restart_preserves_account_and_room(client):
    admin = account(client, True)
    room = dict(name="Сохранённая комната", kind="conference")
    rid = client.post("/rooms", headers=admin, json=room).json()["id"]
    with TestClient(app) as restarted:
        assert restarted.get("/auth/me", headers=admin).json()["coordinator"]
        assert restarted.get(f"/rooms/{rid}").json()["name"] == room["name"]


def test_frontend_and_floors(client):
    assert client.get("/").status_code == 200
    assert "/app.js" in client.get("/").text
    assert client.get("/app.js").status_code == 200
    rooms = client.get("/rooms").json()
    assert len([r for r in rooms if r["floor"] == 1 and r["kind"] == "group"]) >= 2
    hall = next(r for r in rooms if r["floor"] == 2 and r["kind"] == "conference")
    assert hall["min_participants"] == 20 and hall["max_participants"] is None
    headers = account(client)
    day = (date.today() + timedelta(days=4)).isoformat()
    start = client.get(f"/rooms/{hall['id']}/slots", params={"day": day}).json()[0]["starts_at"]
    data = dict(room_id=hall["id"], day=day, starts_at=start, participants=19)
    assert client.post("/bookings", json=data, headers=headers).status_code == 422
    res = client.post("/bookings", json={**data, "participants": 25}, headers=headers)
    assert res.status_code == 201
    assert client.post(f"/bookings/{res.json()['id']}/cancel", headers=headers).status_code == 200

@pytest.mark.parametrize("username", [
    "reader", "reader@example.com", "reader@sub.sdu.edu.kz", "reader@sdu.edu.kz.example",
    "reader@@sdu.edu.kz", "@sdu.edu.kz", "a..b@sdu.edu.kz", "reader@sdu.edu.kz\n",
])
def test_restricted_email_domain(client, username):
    for path in ("/auth/register", "/auth/login"):
        assert client.post(path, json={"username": username, "password": "example-password"}).status_code == 422


def test_email_case(client):
    username = uuid4().hex + "@SDU.EDU.KZ"
    data = {"username": username, "password": "example-password"}
    assert client.post("/auth/register", json=data).json()["username"] == username.lower()
    assert client.post("/auth/login", json={**data, "username": username.lower()}).status_code == 200


def test_qr_check_in(client):
    admin, owner, other = account(client, True), account(client), account(client)
    rid = client.get("/rooms").json()[0]["id"]
    days = [date.today() + timedelta(days=n) for n in range(3)]
    free = {d: [s["starts_at"] for s in client.get(f"/rooms/{rid}/slots", params={"day": d.isoformat()}).json()
                if s["available"]] for d in days}
    today = bool(free[days[0]])
    day = next(d for d in days if free[d])
    start = free[day][0]
    uid = client.get("/auth/me", headers=owner).json()["id"]
    with psycopg.connect(os.environ["DATABASE_URL"]) as db:
        bid = db.execute("""INSERT INTO bookings (user_id, room_id, day, starts_at, participants)
                            VALUES (%s,%s,%s,%s,10) RETURNING id""", (uid, rid, day, start)).fetchone()[0]
    booking = client.get("/bookings/me", headers=owner).json()[0]
    assert booking["id"] == bid and booking["checked_in_at"] is None
    assert client.get(f"/bookings/{bid}/qr", headers=other).status_code == 404
    qr = client.get(f"/bookings/{bid}/qr", headers=owner).json()
    code = booking["code"]
    assert qr["url"].endswith("?checkin=" + code) and qr["svg"].startswith("<svg")
    assert client.post(f"/bookings/check-in/{code}", headers=owner).status_code == 403
    assert client.get(f"/bookings/check-in/{code}", headers=admin).json()["room_name"]
    first = client.post(f"/bookings/check-in/{code}", headers=admin)
    if today:
        assert first.status_code == 200 and first.json()["checked_in_at"]
        assert client.post(f"/bookings/check-in/{code}", headers=admin).status_code == 409
    else:
        assert first.status_code == 422
    assert client.get(f"/bookings/check-in/{uuid4()}", headers=admin).status_code == 404


def test_coordinator_from_environment(client, monkeypatch):
    username = uuid4().hex + "@sdu.edu.kz"
    data = dict(username=username, password=secrets.token_hex(12))
    assert client.post("/auth/register", json=data).status_code == 201
    headers = {"Authorization": "Bearer " + client.post("/auth/login", json=data).json()["access_token"]}
    assert client.get("/auth/me", headers=headers).json()["coordinator"] is False
    monkeypatch.setenv("COORDINATOR_EMAILS", "other@sdu.edu.kz, " + username.upper())
    assert client.get("/auth/me", headers=headers).json()["coordinator"] is True

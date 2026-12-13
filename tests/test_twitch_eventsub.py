"""Abgleich der Webhook-Abos bei Twitch (systems/twitch_eventsub.py) und Auslösen nach einer revocation
(integrations/webhook.py). Echte Datenbank; nachgebaut ist nur die EventSub-API von Twitch."""
import asyncio
import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime

import pytest
from aiohttp.test_utils import TestClient, TestServer

import config
from database import db_stream_alerts
from integrations.webhook import WebhookServer
from systems import twitch_api, twitch_eventsub
from tests.conftest import query, query_one, run

OURS = twitch_api.CALLBACK_URL
TYPES = ("stream.online", "stream.offline", "channel.update")


class FakeEventSub:
    """Die Abos dieser App bei Twitch: id → {id, type, status, condition, transport}."""

    def __init__(self):
        self.subs: dict[str, dict] = {}
        self.created: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        self.fail_for: set[str] = set()   # Streamer, für die Twitch das Anlegen ablehnt (z. B. Konto gelöscht)
        self.conflict_once: set[tuple[str, str]] = set()   # (Typ, Streamer): gibt es schon, nur nicht in der Liste
        self._next = 0

    def add(self, sub_type: str, broadcaster: str, status: str = "enabled", callback: str = OURS) -> str:
        self._next += 1
        sub_id = f"sub-{self._next}"
        self.subs[sub_id] = {"id": sub_id, "type": sub_type, "status": status,
                             "condition": {"broadcaster_user_id": broadcaster},
                             "transport": {"method": "webhook", "callback": callback}}
        return sub_id

    def ids(self, broadcaster: str, status: str = "enabled") -> dict[str, str]:
        return {s["type"]: s["id"] for s in self.subs.values()
                if s["condition"]["broadcaster_user_id"] == broadcaster and s["status"] == status}

    async def list(self, user_id=None):
        return [dict(s) for s in self.subs.values()
                if user_id is None or s["condition"]["broadcaster_user_id"] == user_id]

    async def create(self, sub_type, broadcaster, callback, secret, version="1"):
        await asyncio.sleep(0)
        if broadcaster in self.fail_for:
            raise twitch_api.TwitchApiError(400, {"message": "invalid condition"})
        if (sub_type, broadcaster) in self.conflict_once:
            self.conflict_once.discard((sub_type, broadcaster))
            self.add(sub_type, broadcaster)   # wurde zwischendurch woanders angelegt
            raise twitch_api.TwitchApiError(409, {"message": "subscription already exists"})
        self.created.append((sub_type, broadcaster))
        return self.add(sub_type, broadcaster)

    async def delete(self, sub_id):
        self.deleted.append(sub_id)
        self.subs.pop(sub_id, None)


@pytest.fixture
def eventsub(monkeypatch):
    fake = FakeEventSub()
    monkeypatch.setattr(twitch_api, "list_eventsub_subscriptions", fake.list)
    monkeypatch.setattr(twitch_api, "create_eventsub_subscription", fake.create)
    monkeypatch.setattr(twitch_api, "delete_eventsub_subscription", fake.delete)
    monkeypatch.setattr(twitch_eventsub, "_scheduled", False)
    return fake


async def streamer(eventsub: FakeEventSub, broadcaster: str, name: str | None = None, *, subscribed: bool = True) -> dict:
    """Überwachter Twitch-Streamer; subscribed: mit seinen drei aktiven Abos (wie nach add_alert)."""
    monitored = await db_stream_alerts.get_or_create_monitored_channel("twitch", broadcaster, name or broadcaster)
    if subscribed:
        ids = [eventsub.add(sub_type, broadcaster) for sub_type in TYPES]
        await db_stream_alerts.set_eventsub_ids(monitored["id"], *ids)
    return monitored


async def stored_ids(monitored: dict) -> dict:
    row = await query_one("SELECT eventsub_online_id AS online, eventsub_offline_id AS offline, "
                          "eventsub_update_id AS upd FROM monitored_channels WHERE id = %s", monitored["id"])
    return {"stream.online": row["online"], "stream.offline": row["offline"], "channel.update": row["upd"]}


async def test_alles_in_ordnung_aendert_nichts(eventsub):
    await streamer(eventsub, "111")
    stats = await twitch_eventsub.reconcile(pause_seconds=0)
    assert stats == {"ok": 1, "created": 0, "removed": 0, "fixed": 0, "failed": 0}
    assert eventsub.created == [] and eventsub.deleted == []


async def test_widerrufenes_abo_wird_geloescht_und_neu_angelegt(eventsub):
    monitored = await streamer(eventsub, "111")
    dead = eventsub.ids("111")["stream.online"]
    eventsub.subs[dead]["status"] = "notification_failures_exceeded"

    stats = await twitch_eventsub.reconcile(pause_seconds=0)

    assert eventsub.deleted == [dead]
    assert eventsub.created == [("stream.online", "111")]
    assert stats["created"] == 1 and stats["removed"] == 1
    assert await stored_ids(monitored) == eventsub.ids("111")   # neue ID steht in der Datenbank


async def test_bei_twitch_verschwundene_abos_werden_neu_angelegt(eventsub):
    monitored = await streamer(eventsub, "111")
    eventsub.subs.clear()
    await twitch_eventsub.reconcile(pause_seconds=0)
    assert sorted(eventsub.created) == sorted((t, "111") for t in TYPES)
    assert await stored_ids(monitored) == eventsub.ids("111")


async def test_falsche_id_in_der_datenbank_wird_korrigiert(eventsub):
    monitored = await streamer(eventsub, "111")
    await db_stream_alerts.set_eventsub_columns(monitored["id"], {"eventsub_offline_id": "alt"})
    stats = await twitch_eventsub.reconcile(pause_seconds=0)
    assert stats["fixed"] == 1 and eventsub.created == []
    assert await stored_ids(monitored) == eventsub.ids("111")


async def test_fremde_abos_bleiben_unberuehrt(eventsub):
    """Andere Callback-Adresse (z. B. ein Testbot mit derselben App): weder löschen noch als vorhanden zählen."""
    await streamer(eventsub, "111", subscribed=False)
    foreign_dead = eventsub.add("stream.online", "111", status="notification_failures_exceeded",
                                callback="https://test.example/webhooks/twitch")
    eventsub.add("stream.offline", "111", callback="https://test.example/webhooks/twitch")
    await twitch_eventsub.reconcile(pause_seconds=0)
    assert foreign_dead not in eventsub.deleted
    assert sorted(eventsub.created) == sorted((t, "111") for t in TYPES)


async def test_abo_fuer_nicht_mehr_ueberwachten_streamer_wird_nicht_angelegt(eventsub):
    await streamer(eventsub, "111", subscribed=False)
    await query("DELETE FROM monitored_channels WHERE platform_channel_id = '111'")
    await twitch_eventsub.reconcile(pause_seconds=0)
    assert eventsub.created == []


async def test_scheitern_bei_einem_streamer_haelt_die_anderen_nicht_auf(eventsub, caplog):
    await streamer(eventsub, "111", "Weg", subscribed=False)
    other = await streamer(eventsub, "222", subscribed=False)
    eventsub.fail_for.add("111")
    with caplog.at_level(logging.WARNING, logger="systems.twitch_eventsub"):
        stats = await twitch_eventsub.reconcile(pause_seconds=0)
    assert stats["failed"] == 1
    assert "Weg" in caplog.text
    assert await stored_ids(other) == eventsub.ids("222")


async def test_409_uebernimmt_das_vorhandene_abo(eventsub):
    """Zwischen Liste und Anlegen hat jemand das Abo angelegt: Twitch sagt 409 — dann dessen ID übernehmen."""
    monitored = await streamer(eventsub, "111", subscribed=False)
    eventsub.conflict_once.add(("stream.online", "111"))
    stats = await twitch_eventsub.reconcile(pause_seconds=0)
    assert stats["failed"] == 0
    assert await stored_ids(monitored) == eventsub.ids("111")


async def test_kein_zweiter_abgleich_gleichzeitig(eventsub):
    await streamer(eventsub, "111", subscribed=False)
    await asyncio.gather(twitch_eventsub.reconcile(pause_seconds=0), twitch_eventsub.reconcile(pause_seconds=0))
    assert sorted(eventsub.created) == sorted((t, "111") for t in TYPES)   # nicht doppelt


# ── revocation über den Webhook ─────────────────────────────────────────────────────────────────

def revocation(status: str) -> tuple[bytes, dict]:
    secret = config.settings().twitch_webhook_secret
    body = json.dumps({"subscription": {"id": "sub-x", "type": "stream.online", "status": status,
                                        "condition": {"broadcaster_user_id": "111"}}}).encode()
    message_id = f"msg-{status}"
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    signature = "sha256=" + hmac.new(secret.encode(), message_id.encode() + timestamp.encode() + body,
                                     hashlib.sha256).hexdigest()
    return body, {"Twitch-Eventsub-Message-Type": "revocation", "Twitch-Eventsub-Message-Id": message_id,
                  "Twitch-Eventsub-Message-Timestamp": timestamp, "Twitch-Eventsub-Message-Signature": signature}


@pytest.fixture
def client(bot):
    async def start():
        c = TestClient(TestServer(WebhookServer(bot).app))
        await c.start_server()
        return c
    c = run(start())
    yield c
    run(c.close())


@pytest.fixture
def no_delay(monkeypatch):
    monkeypatch.setattr(twitch_eventsub, "REVOCATION_DELAY_SECONDS", 0)


async def settle():
    """Den ausgelösten Abgleich (Hintergrund-Task) zu Ende laufen lassen."""
    await asyncio.sleep(0)
    if twitch_eventsub._tasks:
        await asyncio.gather(*list(twitch_eventsub._tasks))


async def test_revocation_loest_den_abgleich_aus(client, eventsub, no_delay):
    await streamer(eventsub, "111", subscribed=False)
    body, headers = revocation("notification_failures_exceeded")
    response = await client.post("/webhooks/twitch", data=body, headers=headers)
    assert response.status == 200
    await settle()
    assert sorted(eventsub.created) == sorted((t, "111") for t in TYPES)


async def test_mehrere_revocations_ein_abgleich(client, eventsub, monkeypatch):
    runs = []

    async def fake_reconcile(pause_seconds=0.5):
        runs.append(1)
        return {"ok": 0, "created": 0, "removed": 0, "fixed": 0, "failed": 0}

    monkeypatch.setattr(twitch_eventsub, "reconcile", fake_reconcile)
    monkeypatch.setattr(twitch_eventsub, "REVOCATION_DELAY_SECONDS", 0.05)
    for status in ("notification_failures_exceeded", "webhook_callback_verification_failed"):
        body, headers = revocation(status)
        assert (await client.post("/webhooks/twitch", data=body, headers=headers)).status == 200
    await asyncio.sleep(0.1)
    assert runs == [1]


async def test_geloeschtes_konto_loest_keinen_sofortigen_abgleich_aus(client, eventsub, no_delay):
    await streamer(eventsub, "111", subscribed=False)
    body, headers = revocation("user_removed")
    assert (await client.post("/webhooks/twitch", data=body, headers=headers)).status == 200
    await settle()
    assert eventsub.created == []

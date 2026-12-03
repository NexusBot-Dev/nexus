"""top.gg-Votes über /webhooks/topgg (integrations/webhook.py, database/db_votes.py).

Signatur wie in docs.top.gg/webhooks: HMAC-SHA256 über "{t}.{body}" mit dem Webhook-Secret,
Header "x-topgg-signature: t={unix},v1={hex}". Gespeichert wird nur Discord-ID + Ablauf."""
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

import config
from database import db_votes
from integrations.webhook import WebhookServer
from tests.conftest import TOPGG_WEBHOOK_SECRET, query, run

VOTER = "160105994217586689"


@pytest.fixture
def server(bot):
    return WebhookServer(bot)


@pytest.fixture
def client(server):
    async def start():
        c = TestClient(TestServer(server.app))
        await c.start_server()
        return c
    c = run(start())
    yield c
    run(c.close())


def in_stunden(hours: float) -> datetime:
    return datetime.now(UTC) + timedelta(hours=hours)


def iso_mit_7_stellen(moment: datetime) -> str:
    """Wie top.gg: 7 Nachkommastellen, z. B. 2026-02-09T12:47:14.2510149+00:00."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f") + "9+00:00"


def utc_naiv(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(tzinfo=None)


def vote(type_="vote.create", *, user=VOTER, project=None, expires_at=None):
    data = {
        "project": {"id": "803190510032756736", "type": "bot", "platform": "discord",
                    "platform_id": str(config.APPLICATION_ID) if project is None else project},
        "user": {"id": "topgg-id", "platform_id": user, "name": "voter", "avatar_url": "https://example.com/a.png"},
    }
    if type_ == "vote.create":
        data.update({"id": "808499215864008704", "weight": 1, "created_at": iso_mit_7_stellen(in_stunden(0)),
                     "expires_at": iso_mit_7_stellen(in_stunden(12)) if expires_at is None else expires_at, "query": {}})
    return {"type": type_, "data": data}


def signed(payload, *, secret=TOPGG_WEBHOOK_SECRET, timestamp=None) -> tuple[bytes, dict]:
    body = json.dumps(payload).encode()
    ts = str(int(time.time()) if timestamp is None else timestamp)
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"x-topgg-signature": f"t={ts},v1={sig}", "Content-Type": "application/json"}


async def post(client, body, headers) -> int:
    response = await client.post("/webhooks/topgg", data=body, headers=headers)
    return response.status


async def votes() -> list:
    return [(row["user_id"], row["expires_at"]) for row in await query("SELECT user_id, expires_at FROM topgg_votes")]


async def test_vote_wird_mit_ablauf_gespeichert(client):
    ablauf = in_stunden(12)
    assert await post(client, *signed(vote(expires_at=iso_mit_7_stellen(ablauf)))) == 200
    [(user_id, expires_at)] = await votes()
    assert user_id == int(VOTER) and expires_at == utc_naiv(ablauf).replace(microsecond=0)


async def test_ablauf_mit_zeitzone_wird_in_utc_gespeichert(client):
    in_einer_stunde = (datetime.now(UTC) + timedelta(hours=1)).astimezone(timezone(timedelta(hours=2))).isoformat()
    await post(client, *signed(vote(expires_at=in_einer_stunde)))
    [(_, expires_at)] = await votes()
    soll = (datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None)
    assert abs((expires_at - soll).total_seconds()) < 5


async def test_ablauf_weit_in_der_zukunft_wird_begrenzt(client):
    await post(client, *signed(vote(expires_at="2099-01-01T12:00:00+00:00")))
    [(_, expires_at)] = await votes()
    assert abs((expires_at - utc_naiv(in_stunden(24))).total_seconds()) < 5


async def test_testereignis_zaehlt_wie_ein_vote_fuer_12_stunden(client):
    assert await post(client, *signed(vote("webhook.test"))) == 200
    [(user_id, expires_at)] = await votes()
    soll = (datetime.now(UTC) + timedelta(hours=12)).replace(tzinfo=None)
    assert user_id == int(VOTER) and abs((expires_at - soll).total_seconds()) < 5


async def test_erneuter_vote_ersetzt_den_alten_und_raeumt_abgelaufene_auf(client):
    await query("INSERT INTO topgg_votes (user_id, expires_at) VALUES (%s, %s)", 42, datetime(2000, 1, 1))
    await post(client, *signed(vote(expires_at=iso_mit_7_stellen(in_stunden(1)))))
    await post(client, *signed(vote(expires_at=iso_mit_7_stellen(in_stunden(12)))))
    [(user_id, expires_at)] = await votes()   # der abgelaufene von 42 ist weg, VOTER nur einmal
    assert user_id == int(VOTER) and abs((expires_at - utc_naiv(in_stunden(12))).total_seconds()) < 5


@pytest.mark.parametrize("headers", [
    {},
    {"x-topgg-signature": "kaputt"},
    {"x-topgg-signature": "t=123"},
])
async def test_ohne_gueltige_signatur_abgelehnt(client, headers):
    body, _ = signed(vote())
    assert await post(client, body, headers) == 403
    assert await votes() == []


async def test_falsches_secret_oder_veraendert_abgelehnt(client):
    assert await post(client, *signed(vote(), secret="whs_falsch")) == 403
    body, headers = signed(vote())
    assert await post(client, body.replace(VOTER.encode(), b"1" * 18), headers) == 403
    assert await votes() == []


async def test_zu_alter_zeitstempel_abgelehnt(client):
    assert await post(client, *signed(vote(), timestamp=int(time.time()) - 301)) == 403
    assert await post(client, *signed(vote(), timestamp=int(time.time()) - 290)) == 200


async def test_ohne_secret_alles_abgelehnt(client, server):
    server.topgg_secret = ""
    assert await post(client, *signed(vote(), secret="")) == 403
    assert await votes() == []


@pytest.mark.parametrize("payload", [
    vote(project="999"),                          # Vote für einen anderen Bot
    vote(user="kein-snowflake"),
    vote(expires_at="kein-datum"),
    {"type": "irgendwas", "data": {}},
    {"type": "vote.create"},
])
async def test_nicht_verwertbar_wird_ignoriert(client, payload):
    assert await post(client, *signed(payload)) == 200   # kein Retry durch top.gg
    assert await votes() == []


async def test_kaputtes_json(client):
    body = b"{kaputt"
    ts = str(int(time.time()))
    sig = hmac.new(TOPGG_WEBHOOK_SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert await post(client, body, {"x-topgg-signature": f"t={ts},v1={sig}"}) == 400


async def test_datenbankfehler_fuehrt_zu_500_damit_top_gg_erneut_zustellt(client, monkeypatch):
    async def kaputt(*args):
        raise RuntimeError("DB weg")
    monkeypatch.setattr(db_votes, "record_vote", kaputt)
    assert await post(client, *signed(vote())) == 500


def test_fehlende_secret_datei_stoppt_den_bot_nicht(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXUS_TEST_SECRET_FILE", str(tmp_path / "gibt-es-nicht"))
    assert config._read_optional_secret("NEXUS_TEST_SECRET_FILE", "/nirgends") == ""
    with pytest.raises(RuntimeError):
        config._read_secret("NEXUS_TEST_SECRET_FILE", "/nirgends")

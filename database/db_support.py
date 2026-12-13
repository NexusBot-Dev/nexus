import secrets
import string
import aiomysql

from database.query import connection, execute, fetch_one

PIN_LENGTH = 8
PIN_VALID_MINUTES = 15
# So lange gilt ein Support-Zugriff nach /verify-pin. Normal endet er früher: beim Löschen des Ticket-Channels
# (cogs/tickets.py) oder mit /revoke-access. Die Frist greift, wenn das ausbleibt — z. B. PIN in einem Channel
# eingelöst, der kein Ticket ist, oder der Bot war beim Löschen offline.
ACCESS_VALID_DAYS = 7

def _generate_pin() -> str:
    return "".join(secrets.choice(string.digits) for _ in range(PIN_LENGTH))

async def create_pin(guild_id: int) -> str:
    async with connection() as conn:
        await conn.execute("DELETE FROM support_pins WHERE expires_at < NOW()")
        await conn.execute("DELETE FROM support_access WHERE verified_at < NOW() - INTERVAL %s DAY", (ACCESS_VALID_DAYS,))

        for _ in range(5):
            pin = _generate_pin()
            try:
                await conn.execute(
                    "INSERT INTO support_pins (guild_id, pin, expires_at) "
                    "VALUES (%s, %s, DATE_ADD(NOW(), INTERVAL %s MINUTE))",
                    (guild_id, pin, PIN_VALID_MINUTES),
                )
                return pin
            except aiomysql.IntegrityError:
                continue
        raise RuntimeError("Konnte keinen eindeutigen Support-PIN generieren.")

async def verify_pin(pin: str, channel_id: int, verified_by: int) -> int | None:
    """Prüft den PIN, bindet ihn bei Erfolg an den Channel und löscht ihn aus support_pins.
    Gibt die guild_id zurück, oder None wenn ungültig/abgelaufen."""
    async with connection() as conn:
        row = await conn.fetch_one(
            "SELECT guild_id FROM support_pins WHERE pin = %s AND expires_at > NOW()",
            (pin,),
        )
        if row is None:
            return None

        guild_id = row["guild_id"]
        # Löschen = Einlösen: Bei zwei gleichzeitigen Versuchen gewinnt nur einer
        deleted = await conn.execute("DELETE FROM support_pins WHERE pin = %s AND expires_at > NOW()", (pin,))
        if deleted.rowcount == 0:
            return None
        await conn.execute(
            "INSERT INTO support_access (guild_id, channel_id, verified_by) VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE guild_id = VALUES(guild_id), verified_by = VALUES(verified_by), verified_at = NOW()",
            (guild_id, channel_id, verified_by),
        )
        return guild_id

async def get_access(channel_id: int) -> dict | None:
    """Prüft, ob der aktuelle Channel Support-Zugriff auf eine Gilde hat (höchstens ACCESS_VALID_DAYS alt)."""
    return await fetch_one(
        """SELECT guild_id, verified_by, verified_at FROM support_access
           WHERE channel_id = %s AND verified_at >= NOW() - INTERVAL %s DAY""",
        (channel_id, ACCESS_VALID_DAYS),
    )

async def revoke_access(channel_id: int):
    """Wird aufgerufen, wenn der Ticket-Channel final gelöscht wird."""
    await execute("DELETE FROM support_access WHERE channel_id = %s", (channel_id,))
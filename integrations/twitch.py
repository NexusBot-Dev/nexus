import asyncio
import logging
from database.db_stream_alerts import get_monitored_channel, get_subscriptions_for_channel
from database import db_stream_alerts
from discord.ext import commands, tasks
from systems.alert_dispatch import dispatch_alerts, stream_came_back, stream_went_offline
from systems import live_embed, live_updates, twitch_eventsub
from systems.twitch_api import get_stream_by_user_id

log = logging.getLogger(__name__)

EVENTSUB_SYNC_HOURS = 1
# Erster Abgleich nach dem Start erst nach dieser Pause: Bis dahin hat StreamAlerts fehlende Titel-Abos nachgerüstet
EVENTSUB_FIRST_SYNC_DELAY_SECONDS = 300

class Twitch(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.eventsub_sync_loop.start()

    async def cog_unload(self):
        self.eventsub_sync_loop.cancel()

    @tasks.loop(hours=EVENTSUB_SYNC_HOURS)
    async def eventsub_sync_loop(self):
        """Abos bei Twitch mit den überwachten Streamern abgleichen (systems/twitch_eventsub.py)."""
        try:
            twitch_eventsub.log_stats(await twitch_eventsub.reconcile())
        except Exception:
            log.exception("Abgleich der Twitch-EventSub-Abos fehlgeschlagen.")

    @eventsub_sync_loop.before_loop
    async def _before_eventsub_sync(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(EVENTSUB_FIRST_SYNC_DELAY_SECONDS)

    async def twitch_process_notification(self, data: dict):
        event_type         = data["subscription"]["type"]
        broadcaster_id     = data["event"]["broadcaster_user_id"]
        broadcaster_login  = data["event"]["broadcaster_user_login"]
        broadcaster_name   = data["event"]["broadcaster_user_name"]

        channel = await get_monitored_channel("twitch", broadcaster_id)
        if channel is None:
            log.warning(
                "Notification für unbekannten Twitch-Kanal %s (%s) erhalten.",
                broadcaster_name, broadcaster_id,
            )
            return

        if event_type == "channel.update":
            event = data["event"]
            await live_updates.metadata_changed(
                self.bot, "twitch", channel["id"], broadcaster_name,
                title=event.get("title"),
                category_id=event.get("category_id") or None,     # ohne Kategorie: leerer Text
                category_name=event.get("category_name") or None,
            )
            return
        if event_type == "stream.offline":
            await stream_went_offline(channel["id"])
            return
        if event_type != "stream.online":
            log.warning("Twitch: unbekanntes Event %s für %s ignoriert.", event_type, broadcaster_name)
            return
        if await stream_came_back(channel["id"]):
            log.info("Twitch: %s ist innerhalb der Schonfrist wieder live — kein neuer Alert.", broadcaster_name)
            return
        await db_stream_alerts.set_live_status(channel["id"], True)

        stream_details = None
        try:
            stream_details = await get_stream_by_user_id(broadcaster_id)
        except Exception:
            log.exception("Stream-Details-Abruf für %s fehlgeschlagen — Alert ohne Zusatzinfos.", broadcaster_name)

        stream = stream_state(broadcaster_login, stream_details)
        await live_embed.remember(channel["id"], stream)

        subs = await get_subscriptions_for_channel(channel["id"])
        await dispatch_alerts(
            self.bot,
            platform="twitch",
            subs=subs,
            is_live=True,
            streamer_name=broadcaster_name,
            build_live_embed=lambda lang: live_embed.build_live_embed(lang, "twitch", broadcaster_name, stream),
            stream_url=stream["url"],
        )


def stream_state(login: str, details: dict | None) -> dict:
    """Stand für live_streams aus Twitchs Stream-Daten (helix/streams). Ohne Daten: nur der Link."""
    details = details or {}
    thumb = details.get("thumbnail_url") or ""
    return {
        "url": f"https://twitch.tv/{login}",
        "title": details.get("title"),
        "category_id": details.get("game_id"),
        "category_name": details.get("game_name"),
        "image_url": thumb.replace("{width}", "1280").replace("{height}", "720") or None,
    }


async def setup(bot):
    await bot.add_cog(Twitch(bot))
import logging
import aiomysql
from config import settings

log = logging.getLogger(__name__)

pool: aiomysql.Pool | None = None

async def init_pool():
    global pool
    s = settings()
    pool = await aiomysql.create_pool(
        host=s.db_host,
        port=s.db_port,
        db=s.db_name,
        user=s.db_user,
        password=s.db_password,
        autocommit=True,
        minsize=5,
        maxsize=50,
        charset="utf8mb4",
    )
    log.info("Datenbankverbindung hergestellt.")

async def close_pool():
    if pool:
        pool.close()
        await pool.wait_closed()
        log.info("Datenbankverbindung geschlossen.")

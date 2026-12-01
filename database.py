import os
from contextlib import contextmanager
from dotenv import load_dotenv
from upstash_redis import Redis
import psycopg

# Carga las variables del archivo .env en memoria
load_dotenv()


def get_redis_client() -> Redis:
    """
    Inicializa y retorna el cliente oficial de Upstash Redis usando
    credenciales cargadas desde variables de entorno.
    """
    url = os.getenv("UPSTASH_REDIS_REST_URL")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN")

    if not url or not token:
        raise RuntimeError(
            "Faltan credenciales en el archivo .env (UPSTASH_REDIS_REST_URL o UPSTASH_REDIS_REST_TOKEN)."
        )

    client = Redis.from_env()
    client.ping()
    return client


def get_pg_connection(
    user: str | None = None,
    password: str | None = None,
    autocommit: bool = False,
):
    """
    Abre una conexión remota o local hacia PostgreSQL usando variables de entorno.
    Permite sobrescribir usuario y contraseña para probar roles/permisos.
    """
    host = os.getenv("PGHOST", "localhost")
    port = os.getenv("PGPORT", "5432")
    dbname = os.getenv("PGDATABASE", "refaccionaria_sql")
    db_user = user or os.getenv("PGUSER")
    db_password = password or os.getenv("PGPASSWORD")
    sslmode = os.getenv("PGSSLMODE", "prefer")

    if not db_user or not db_password:
        raise RuntimeError(
            "Faltan credenciales de PostgreSQL en .env (PGUSER o PGPASSWORD)."
        )

    return psycopg.connect(
        host=host,
        port=port,
        dbname=dbname,
        user=db_user,
        password=db_password,
        sslmode=sslmode,
        autocommit=autocommit,
    )


@contextmanager
def pg_transaction(
    user: str | None = None,
    password: str | None = None,
    isolation_level: psycopg.IsolationLevel | None = None,
):
    """
    Context manager para transacciones ACID en PostgreSQL.
    Hace COMMIT al salir sin error y ROLLBACK ante cualquier excepción.
    """
    conn = get_pg_connection(user=user, password=password, autocommit=False)
    try:
        if isolation_level is not None:
            conn.isolation_level = isolation_level
        with conn.cursor() as cur:
            yield conn, cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
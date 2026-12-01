from datetime import datetime
from database import get_redis_client, pg_transaction


def poblar_base_datos():
    redis = get_redis_client()
    print("Conectado a Upstash Redis y Neon PostgreSQL. Poblando inventario inicial...\n")

    catalogo_inicial = [
        {
            "codigo": "BAL-001",
            "nombre": "Balatas Delanteras Cerámicas",
            "marca": "Brembo",
            "vehiculo": "Chevrolet Aveo 2018-2023",
            "categoria": "Frenos",
            "precio": "680.00",
            "stock": "14",
        },
        {
            "codigo": "FIL-002",
            "nombre": "Filtro de Aceite Sintético",
            "marca": "Gonher",
            "vehiculo": "Nissan Versa / March",
            "categoria": "Filtros",
            "precio": "145.00",
            "stock": "30",
        },
        {
            "codigo": "AMO-003",
            "nombre": "Amortiguador Delantero Gas",
            "marca": "KYB",
            "vehiculo": "VW Vento / Polo",
            "categoria": "Suspensión",
            "precio": "1350.00",
            "stock": "8",
        },
        {
            "codigo": "BUJ-004",
            "nombre": "Juego de 4 Bujías Iridium",
            "marca": "NGK",
            "vehiculo": "Chevrolet Aveo / Spark",
            "categoria": "Encendido",
            "precio": "520.00",
            "stock": "20",
        },
        {
            "codigo": "BAT-005",
            "nombre": "Acumulador 12V 550 CCA",
            "marca": "LTH",
            "vehiculo": "Universal Compacto",
            "categoria": "Baterías",
            "precio": "2190.00",
            "stock": "6",
        },
    ]

    with pg_transaction() as (_, cur):
        for item in catalogo_inicial:
            cur.execute(
                """
                INSERT INTO productos (sku, nombre, categoria, precio_unitario, stock_actual, activo)
                VALUES (%s, %s, %s, %s, %s, TRUE)
                ON CONFLICT (sku) DO UPDATE SET
                    nombre = EXCLUDED.nombre,
                    categoria = EXCLUDED.categoria,
                    precio_unitario = EXCLUDED.precio_unitario,
                    stock_actual = EXCLUDED.stock_actual,
                    activo = TRUE,
                    actualizado_en = NOW();
                """,
                (
                    item["codigo"],
                    item["nombre"],
                    item["categoria"],
                    float(item["precio"]),
                    int(item["stock"]),
                ),
            )

    for item in catalogo_inicial:
        clave = f"refaccion:{item['codigo']}"
        datos_redis = {k: v for k, v in item.items() if k != "categoria"}
        redis.hset(clave, values=datos_redis)
        redis.sadd("catalogo:codigos", item["codigo"])

    redis.zadd(
        "ranking:refacciones_top",
        {
            "BAL-001": 15,
            "FIL-002": 22,
            "AMO-003": 7,
            "BUJ-004": 12,
            "BAT-005": 4,
        },
    )

    clave_cot = "cotizacion:taller_peninsula"
    redis.hset(
        clave_cot,
        values={
            "cliente": "Taller Península",
            "codigo_refaccion": "BAL-001",
            "cantidad": "2",
            "total": "1360.00",
        },
    )
    redis.expire(clave_cot, 120)

    hora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    redis.delete("historial:movimientos")
    redis.lpush(
        "historial:movimientos",
        f"[{hora}] SEED: Carga inicial de 5 refacciones en Neon PG y Upstash Redis",
    )

    print("¡Listo! Se cargaron 5 refacciones en PostgreSQL y Redis, ranking y cotización (TTL 120s).")


if __name__ == "__main__":
    poblar_base_datos()
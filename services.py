from __future__ import annotations

import json
import time
import uuid
from datetime import datetime
from typing import Any

from database import get_pg_connection


class RefaccionariaError(Exception):
    """Error de dominio o validación en operaciones de la refaccionaria."""


def _normalizar_cliente(cliente: str) -> str:
    return " ".join(cliente.strip().lower().split())


def _clave_cotizacion(cliente: str) -> str:
    return f"cotizacion:{_normalizar_cliente(cliente)}"


def _clave_hash_refaccion(codigo: str) -> str:
    return f"refaccion:{codigo.strip().upper()}"


def _hset_dict(redis_client: Any, clave: str, datos: dict[str, Any]) -> None:
    try:
        redis_client.hset(clave, mapping=datos)
        return
    except TypeError:
        pass

    try:
        for campo, valor in datos.items():
            redis_client.hset(clave, campo, valor)
    except TypeError:
        if hasattr(redis_client, "hmset"):
            redis_client.hmset(clave, datos)
        else:
            raise


def _hset_campo(redis_client: Any, clave: str, campo: str, valor: Any) -> None:
    try:
        redis_client.hset(clave, campo, valor)
    except TypeError:
        _hset_dict(redis_client, clave, {campo: valor})


CLAVE_CATALOGO_SET = "catalogo:refacciones"
CLAVE_TOP_COTIZADAS = "ranking:cotizadas"
CLAVE_BITACORA = "bitacora:movimientos"


class RefaccionariaService:
    def __init__(self, redis_client: Any) -> None:
        self.redis = redis_client
        self._cols_productos: dict[str, str] | None = None

    def _resolver_columnas_productos(self, cur: Any) -> dict[str, str]:
        if self._cols_productos is not None:
            return self._cols_productos

        cur.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'productos';
            """
        )
        disponibles = {r[0].lower() for r in cur.fetchall()}

        col_codigo = "sku" if "sku" in disponibles else "codigo"
        col_nombre = "nombre" if "nombre" in disponibles else "descripcion"
        col_cat = "categoria" if "categoria" in disponibles else None

        precio_candidatos = ["precio_unitario", "precio", "precio_venta", "valor"]
        col_precio = next((c for c in precio_candidatos if c in disponibles), None)
        if not col_precio:
            raise RefaccionariaError(
                f"No se encontró columna de precio en 'productos'. Columnas disponibles: {sorted(disponibles)}"
            )

        stock_candidatos = ["stock_actual", "stock", "existencia", "existencias", "cantidad"]
        col_stock = next((c for c in stock_candidatos if c in disponibles), None)
        if not col_stock:
            raise RefaccionariaError(
                f"No se encontró columna de stock en 'productos'. Columnas disponibles: {sorted(disponibles)}"
            )

        col_ver = "version" if "version" in disponibles else None

        self._cols_productos = {
            "codigo": col_codigo,
            "nombre": col_nombre,
            "categoria": col_cat or "",
            "precio": col_precio,
            "stock": col_stock,
            "version": col_ver or "",
        }
        return self._cols_productos

    def _registrar_evento(self, texto: str) -> None:
        marca = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entrada = f"[{marca}] {texto}"
        try:
            self.redis.lpush(CLAVE_BITACORA, entrada)
            self.redis.ltrim(CLAVE_BITACORA, 0, 49)
        except Exception:
            pass

    def _sincronizar_hash_refaccion(
        self,
        codigo: str,
        nombre: str,
        marca: str,
        vehiculo: str,
        precio: float,
        stock: int,
        categoria: str = "General",
    ) -> None:
        sku = codigo.strip().upper()
        payload = {
            "codigo": sku,
            "nombre": str(nombre),
            "marca": str(marca),
            "vehiculo": str(vehiculo),
            "categoria": str(categoria),
            "precio": f"{float(precio):.2f}",
            "stock": str(int(stock)),
        }
        _hset_dict(self.redis, _clave_hash_refaccion(sku), payload)
        self.redis.sadd(CLAVE_CATALOGO_SET, sku)

    def listar_refacciones(self) -> list[dict[str, Any]]:
        codigos = sorted(self.redis.smembers(CLAVE_CATALOGO_SET) or [])
        items: list[dict[str, Any]] = []

        if codigos:
            for cod in codigos:
                data = self.redis.hgetall(_clave_hash_refaccion(cod))
                if data:
                    items.append(
                        {
                            "codigo": data.get("codigo", cod),
                            "nombre": data.get("nombre", ""),
                            "marca": data.get("marca", ""),
                            "vehiculo": data.get("vehiculo", ""),
                            "categoria": data.get("categoria", "General"),
                            "precio": float(data.get("precio", 0)),
                            "stock": int(float(data.get("stock", 0))),
                        }
                    )

        if not items:
            filas = self.consultar_inventario_sql(None)
            for sku, nombre, cat, precio, stock, _ver in filas:
                self._sincronizar_hash_refaccion(
                    sku, nombre, "Genérica", "Universal", float(precio), int(stock), cat
                )
                items.append(
                    {
                        "codigo": sku,
                        "nombre": nombre,
                        "marca": "Genérica",
                        "vehiculo": "Universal",
                        "categoria": cat,
                        "precio": float(precio),
                        "stock": int(stock),
                    }
                )
            items.sort(key=lambda x: x["codigo"])

        return items

    def crear_refaccion(
        self,
        codigo: str,
        nombre: str,
        marca: str,
        vehiculo: str,
        precio: float,
        stock: int,
        categoria: str = "General",
    ) -> dict[str, Any]:
        sku = codigo.strip().upper()
        if not sku or not nombre.strip():
            raise RefaccionariaError("El código y el nombre son obligatorios.")
        if precio <= 0 or stock < 0:
            raise RefaccionariaError("El precio debe ser mayor a 0 y el stock no puede ser negativo.")

        conn = get_pg_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cols = self._resolver_columnas_productos(cur)
                    c_cod = cols["codigo"]
                    c_nom = cols["nombre"]
                    c_pre = cols["precio"]
                    c_stk = cols["stock"]
                    c_cat = cols["categoria"]
                    c_ver = cols["version"]

                    insert_cols = [c_cod, c_nom, c_pre, c_stk]
                    insert_vals: list[Any] = [sku, nombre.strip(), float(precio), int(stock)]
                    updates = [
                        f"{c_nom} = EXCLUDED.{c_nom}",
                        f"{c_pre} = EXCLUDED.{c_pre}",
                        f"{c_stk} = EXCLUDED.{c_stk}",
                    ]

                    if c_cat:
                        insert_cols.append(c_cat)
                        insert_vals.append(categoria.strip() or "General")
                        updates.append(f"{c_cat} = EXCLUDED.{c_cat}")

                    if c_ver:
                        insert_cols.append(c_ver)
                        insert_vals.append(1)
                        updates.append(f"{c_ver} = COALESCE(productos.{c_ver}, 1) + 1")

                    placeholders = ", ".join(["%s"] * len(insert_vals))
                    ret_cat = c_cat if c_cat else "'General'"
                    ret_ver = c_ver if c_ver else "1"

                    cur.execute(
                        f"""
                        INSERT INTO productos ({", ".join(insert_cols)})
                        VALUES ({placeholders})
                        ON CONFLICT ({c_cod}) DO UPDATE
                        SET {", ".join(updates)}
                        RETURNING {c_cod}, {c_nom}, {ret_cat}, {c_pre}, {c_stk}, {ret_ver};
                        """,
                        tuple(insert_vals),
                    )
                    row = cur.fetchone()
        finally:
            conn.close()

        sku_db, nombre_db, cat_db, precio_db, stock_db, ver_db = row
        self._sincronizar_hash_refaccion(
            sku_db, nombre_db, marca.strip(), vehiculo.strip(), float(precio_db), int(stock_db), cat_db
        )
        self._registrar_evento(f"ALTA/ACTUALIZACIÓN {sku_db}: stock={stock_db}, precio=${float(precio_db):.2f}")

        return {
            "codigo": sku_db,
            "nombre": nombre_db,
            "categoria": cat_db,
            "precio": float(precio_db),
            "stock": int(stock_db),
            "version": int(ver_db or 1),
        }

    def actualizar_stock_producto(self, codigo: str, nuevo_stock: int) -> dict[str, Any]:
        if nuevo_stock < 0:
            raise RefaccionariaError("El stock no puede ser negativo.")

        sku = codigo.strip().upper()
        if not sku:
            raise RefaccionariaError("Indica el código de la refacción.")

        conn = get_pg_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cols = self._resolver_columnas_productos(cur)
                    c_cod = cols["codigo"]
                    c_nom = cols["nombre"]
                    c_pre = cols["precio"]
                    c_stk = cols["stock"]
                    c_cat = cols["categoria"]
                    c_ver = cols["version"]

                    ret_cat = c_cat if c_cat else "'General'"
                    ret_ver = c_ver if c_ver else "1"
                    set_ver = f", {c_ver} = COALESCE({c_ver}, 1) + 1" if c_ver else ""

                    cur.execute(
                        f"""
                        UPDATE productos
                        SET {c_stk} = %s{set_ver}
                        WHERE {c_cod} = %s
                        RETURNING {c_cod}, {c_nom}, {ret_cat}, {c_pre}, {c_stk}, {ret_ver};
                        """,
                        (int(nuevo_stock), sku),
                    )
                    row = cur.fetchone()
                    if not row:
                        raise RefaccionariaError(f"No existe la refacción {sku} en PostgreSQL.")
        finally:
            conn.close()

        sku_db, nombre_db, cat_db, precio_db, stock_db, ver_db = row
        try:
            clave_hash = _clave_hash_refaccion(sku_db)
            if self.redis.exists(clave_hash):
                _hset_campo(self.redis, clave_hash, "stock", str(int(stock_db)))
            else:
                self._sincronizar_hash_refaccion(
                    sku_db, nombre_db, "Genérica", "Universal", float(precio_db), int(stock_db), cat_db
                )
        except Exception:
            pass

        self._registrar_evento(f"AJUSTE STOCK {sku_db}: nuevo stock={int(stock_db)} (v{int(ver_db or 1)})")

        return {
            "codigo": sku_db,
            "nombre": nombre_db,
            "categoria": cat_db,
            "precio": float(precio_db),
            "stock": int(stock_db),
            "version": int(ver_db or 1),
        }

    def crear_cotizacion_temporal(
        self,
        cliente: str,
        codigo: str,
        cantidad: int,
        ttl_segundos: int = 60,
    ) -> dict[str, Any]:
        nombre_cliente = cliente.strip()
        sku = codigo.strip().upper()
        if not nombre_cliente:
            raise RefaccionariaError("Debes indicar el nombre del cliente o taller.")
        if cantidad <= 0:
            raise RefaccionariaError("La cantidad debe ser mayor a cero.")
        if ttl_segundos <= 0:
            raise RefaccionariaError("El TTL debe ser mayor a cero.")

        data_ref = self.redis.hgetall(_clave_hash_refaccion(sku))
        if not data_ref:
            raise RefaccionariaError(f"La refacción {sku} no existe en el catálogo.")

        stock_actual = int(float(data_ref.get("stock", 0)))
        if stock_actual < cantidad:
            raise RefaccionariaError(f"Stock insuficiente para {sku} (disponible: {stock_actual}, solicitado: {cantidad}).")

        precio_unit = float(data_ref.get("precio", 0))
        total = round(precio_unit * cantidad, 2)

        cotizacion = {
            "cliente": nombre_cliente,
            "codigo_refaccion": sku,
            "nombre_refaccion": data_ref.get("nombre", sku),
            "cantidad": int(cantidad),
            "precio_unitario": precio_unit,
            "total": total,
            "creada_en": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        clave = _clave_cotizacion(nombre_cliente)
        self.redis.set(clave, json.dumps(cotizacion, ensure_ascii=False), ex=int(ttl_segundos))
        self.redis.zincrby(CLAVE_TOP_COTIZADAS, float(cantidad), sku)
        self._registrar_evento(
            f"COTIZACIÓN (TTL {int(ttl_segundos)}s): {nombre_cliente} cotizó {cantidad}x {sku} (${total:.2f})"
        )
        return cotizacion

    def consultar_cotizacion(self, cliente: str) -> tuple[dict[str, Any], int]:
        if not cliente or not cliente.strip():
            raise RefaccionariaError("Escribe un cliente para consultar su cotización.")

        clave = _clave_cotizacion(cliente)
        raw = self.redis.get(clave)
        if not raw:
            raise RefaccionariaError(f"No hay cotización activa para '{cliente.strip()}' (no existe o ya expiró su TTL).")

        ttl_restante = int(self.redis.ttl(clave) or 0)
        if ttl_restante <= 0:
            raise RefaccionariaError(f"La cotización de '{cliente.strip()}' ya expiró.")

        cotizacion = json.loads(raw) if isinstance(raw, str) else raw
        return cotizacion, ttl_restante

    def confirmar_venta_cotizacion(self, cliente: str, pausar_segundos: float = 0.0) -> dict[str, Any]:
        cotizacion, _ttl = self.consultar_cotizacion(cliente)

        sku = cotizacion["codigo_refaccion"].strip().upper()
        cantidad = int(cotizacion["cantidad"])
        cliente_limpio = cotizacion["cliente"]

        if pausar_segundos and pausar_segundos > 0:
            time.sleep(min(float(pausar_segundos), 30.0))

        conn = get_pg_connection()
        try:
            with conn:
                with conn.cursor() as cur:
                    cols = self._resolver_columnas_productos(cur)
                    c_cod = cols["codigo"]
                    c_nom = cols["nombre"]
                    c_pre = cols["precio"]
                    c_stk = cols["stock"]
                    c_ver = cols["version"]

                    ret_ver = c_ver if c_ver else "1"

                    cur.execute(
                        f"""
                        SELECT id_producto, {c_cod}, {c_nom}, {c_pre}, {c_stk}, {ret_ver}
                        FROM productos
                        WHERE {c_cod} = %s
                        FOR UPDATE;
                        """,
                        (sku,),
                    )
                    prod = cur.fetchone()
                    if not prod:
                        raise RefaccionariaError(f"El producto {sku} no existe en PostgreSQL.")

                    id_producto, sku_db, nombre_db, precio_db, stock_db, ver_db = prod
                    stock_actual = int(stock_db)
                    if stock_actual < cantidad:
                        raise RefaccionariaError(
                            f"Stock insuficiente en transacción para {sku_db}: disponible {stock_actual}, requerido {cantidad}."
                        )

                    nuevo_stock = stock_actual - cantidad
                    nueva_version = int(ver_db or 1) + 1
                    precio_unit = float(precio_db)
                    subtotal = round(precio_unit * cantidad, 2)
                    folio = f"VTA-{uuid.uuid4().hex[:10].upper()}"

                    if c_ver:
                        cur.execute(
                            f"""
                            UPDATE productos
                            SET {c_stk} = %s,
                                {c_ver} = %s
                            WHERE id_producto = %s;
                            """,
                            (nuevo_stock, nueva_version, id_producto),
                        )
                    else:
                        cur.execute(
                            f"""
                            UPDATE productos
                            SET {c_stk} = %s
                            WHERE id_producto = %s;
                            """,
                            (nuevo_stock, id_producto),
                        )

                    cur.execute(
                        """
                        INSERT INTO ventas (folio, total, estado, usuario_bd)
                        VALUES (%s, %s, %s, CURRENT_USER)
                        RETURNING id_venta;
                        """,
                        (folio, subtotal, "COMPLETADA"),
                    )
                    id_venta = cur.fetchone()[0]

                    cur.execute(
                        """
                        INSERT INTO detalle_venta (id_venta, id_producto, cantidad, precio_unitario, subtotal)
                        VALUES (%s, %s, %s, %s, %s);
                        """,
                        (id_venta, id_producto, cantidad, precio_unit, subtotal),
                    )
        finally:
            conn.close()

        self.redis.delete(_clave_cotizacion(cliente_limpio))
        try:
            clave_hash = _clave_hash_refaccion(sku)
            if self.redis.exists(clave_hash):
                _hset_campo(self.redis, clave_hash, "stock", str(nuevo_stock))
        except Exception:
            pass

        self._registrar_evento(
            f"VENTA CONFIRMADA [{folio}]: {cliente_limpio} compró {cantidad}x {sku} (${subtotal:.2f})"
        )

        return {
            "id_venta": id_venta,
            "folio": folio,
            "cliente": cliente_limpio,
            "codigo": sku,
            "cantidad": cantidad,
            "total": subtotal,
            "stock_restante": nuevo_stock,
            "version": nueva_version,
        }

    def obtener_top_refacciones(self, limite: int = 5) -> list[tuple[str, float]]:
        try:
            resultados = self.redis.zrevrange(CLAVE_TOP_COTIZADAS, 0, max(0, limite - 1), withscores=True)
            return [(str(cod), float(score)) for cod, score in (resultados or [])]
        except Exception:
            return []

    def obtener_historial(self, limite: int = 15) -> list[str]:
        try:
            eventos = self.redis.lrange(CLAVE_BITACORA, 0, max(0, limite - 1))
            return [str(ev) for ev in (eventos or [])]
        except Exception:
            return []

    def consultar_inventario_sql(self, categoria: str | None = None) -> list[tuple[Any, ...]]:
        conn = get_pg_connection()
        try:
            with conn.cursor() as cur:
                cols = self._resolver_columnas_productos(cur)
                c_cod = cols["codigo"]
                c_nom = cols["nombre"]
                c_pre = cols["precio"]
                c_stk = cols["stock"]
                c_cat = cols["categoria"]
                c_ver = cols["version"]

                sel_cat = c_cat if c_cat else "'General'"
                sel_ver = c_ver if c_ver else "1"

                if categoria and categoria.strip() and c_cat:
                    cur.execute(
                        f"""
                        SELECT {c_cod}, {c_nom}, {sel_cat}, {c_pre}, {c_stk}, {sel_ver}
                        FROM productos
                        WHERE LOWER({c_cat}) LIKE LOWER(%s)
                        ORDER BY {c_cod} ASC;
                        """,
                        (f"%{categoria.strip()}%",),
                    )
                else:
                    cur.execute(
                        f"""
                        SELECT {c_cod}, {c_nom}, {sel_cat}, {c_pre}, {c_stk}, {sel_ver}
                        FROM productos
                        ORDER BY {c_cod} ASC;
                        """
                    )
                return cur.fetchall()
        finally:
            conn.close()
import glob
import json
import os
import subprocess
from datetime import datetime
from functools import wraps
from flask import Flask, request, redirect, url_for, session, render_template_string
from database import get_redis_client, get_pg_connection
from services import RefaccionariaService, RefaccionariaError

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dmrefaccionaria-secret-2026")

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123")

TTL_RESERVA_DEFAULT = 600  # 10 minutos predeterminados para pagar

redis_client = get_redis_client()
service = RefaccionariaService(redis_client)


def _clave_carrito_multi(cliente: str) -> str:
    return f"dmref:carrito_multi:{cliente.strip().lower()}"


def _leer_carrito_multi(cliente: str) -> tuple[list[dict], int]:
    clave = _clave_carrito_multi(cliente)
    raw = redis_client.get(clave)
    ttl = int(redis_client.ttl(clave) or 0)
    if not raw or ttl <= 0:
        return [], 0
    try:
        items = json.loads(raw)
        if not isinstance(items, list):
            return [], 0
        return items, ttl
    except Exception:
        return [], 0


def _guardar_carrito_multi(cliente: str, items: list[dict], ttl_segundos: int = TTL_RESERVA_DEFAULT) -> int:
    clave = _clave_carrito_multi(cliente)
    if not items:
        redis_client.delete(clave)
        return 0
    redis_client.setex(clave, ttl_segundos, json.dumps(items, ensure_ascii=False))
    return ttl_segundos


def _agregar_item_carrito_multi(cliente: str, codigo: str, cantidad: int) -> tuple[dict, int]:
    catalogo = service.listar_refacciones()
    prod = next((r for r in catalogo if str(r.get("codigo", "")).upper() == codigo.upper()), None)
    if not prod:
        raise RefaccionariaError(f"La refacción {codigo} no existe.")

    stock_disp = int(prod.get("stock", 0))
    precio_unit = float(prod.get("precio", 0))
    nombre_prod = str(prod.get("nombre", codigo))
    sku_limpio = str(prod.get("codigo", codigo))

    items, _ = _leer_carrito_multi(cliente)
    cantidad_previa = 0
    for it in items:
        if str(it.get("codigo", "")).upper() == sku_limpio.upper():
            cantidad_previa = int(it.get("cantidad", 0))
            break

    cantidad_total_sku = cantidad_previa + cantidad
    if stock_disp <= 0 or cantidad_total_sku > stock_disp:
        raise RefaccionariaError(
            f"Stock insuficiente para {sku_limpio} ({nombre_prod}). Disponible: {stock_disp}, en carrito: {cantidad_previa}."
        )

    actualizado = False
    item_resumen = None
    for it in items:
        if str(it.get("codigo", "")).upper() == sku_limpio.upper():
            it["cantidad"] = cantidad_total_sku
            it["precio_unitario"] = precio_unit
            it["nombre"] = nombre_prod
            it["subtotal"] = round(precio_unit * cantidad_total_sku, 2)
            item_resumen = it
            actualizado = True
            break

    if not actualizado:
        item_resumen = {
            "codigo": sku_limpio,
            "nombre": nombre_prod,
            "cantidad": cantidad,
            "precio_unitario": precio_unit,
            "subtotal": round(precio_unit * cantidad, 2),
        }
        items.append(item_resumen)

    ttl = _guardar_carrito_multi(cliente, items, TTL_RESERVA_DEFAULT)
    return item_resumen, ttl


def _confirmar_carrito_multi(cliente: str) -> dict:
    items, ttl = _leer_carrito_multi(cliente)
    if not items or ttl <= 0:
        raise RefaccionariaError("Tu carrito está vacío o el tiempo de reserva venció.")

    folios = []
    total_general = 0.0
    unidades_totales = 0

    for it in items:
        codigo = str(it.get("codigo", "")).strip()
        cantidad = int(it.get("cantidad", 0))
        if not codigo or cantidad <= 0:
            continue
        service.crear_cotizacion_temporal(cliente, codigo, cantidad, TTL_RESERVA_DEFAULT)
        venta = service.confirmar_venta_cotizacion(cliente, pausar_segundos=0)
        folios.append(str(venta.get("folio", "")))
        total_general += float(venta.get("total", it.get("subtotal", 0)))
        unidades_totales += cantidad

    redis_client.delete(_clave_carrito_multi(cliente))
    return {
        "folios": [f for f in folios if f],
        "total": round(total_general, 2),
        "unidades": unidades_totales,
        "lineas": len(items),
    }


def admin_requerido(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("es_admin"):
            return redirect(url_for("login_admin", next=request.path, msg="Inicia sesión como administrador.", err="1"))
        return fn(*args, **kwargs)
    return wrapper


def estado_conexiones() -> bool:
    try:
        if not redis_client.ping():
            return False
        conn = get_pg_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                cur.fetchone()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def obtener_datos_sql_y_stats(categoria: str | None = None):
    conn = get_pg_connection()
    try:
        with conn.cursor() as cur:
            filas_sql = service.consultar_inventario_sql(categoria)

            cur.execute(
                """
                SELECT id_venta, folio, total, estado, creada_en
                FROM ventas
                ORDER BY id_venta DESC
                LIMIT 15;
                """
            )
            ventas = cur.fetchall()

            cur.execute(
                """
                SELECT dv.id_venta, p.sku, p.nombre, dv.cantidad, dv.precio_unitario, dv.subtotal
                FROM detalle_venta dv
                JOIN productos p ON p.id_producto = dv.id_producto
                ORDER BY dv.id_detalle DESC
                LIMIT 30;
                """
            )
            detalles = cur.fetchall()

            cur.execute(
                """
                SELECT COALESCE(SUM(total), 0), COUNT(*)
                FROM ventas;
                """
            )
            total_vendido, num_ventas = cur.fetchone()

            cur.execute(
                """
                SELECT p.sku, p.nombre, COALESCE(SUM(dv.cantidad), 0) AS unidades, COALESCE(SUM(dv.subtotal), 0) AS monto
                FROM detalle_venta dv
                JOIN productos p ON p.id_producto = dv.id_producto
                GROUP BY p.sku, p.nombre
                ORDER BY unidades DESC, monto DESC
                LIMIT 5;
                """
            )
            top_vendidos = cur.fetchall()

        stats = {
            "total_vendido": float(total_vendido or 0),
            "num_ventas": int(num_ventas or 0),
            "ticket_promedio": (float(total_vendido or 0) / int(num_ventas)) if num_ventas else 0.0,
        }
        return filas_sql, ventas, detalles, stats, top_vendidos
    except Exception:
        return [], [], [], {"total_vendido": 0.0, "num_ventas": 0, "ticket_promedio": 0.0}, []
    finally:
        conn.close()


def _resolver_pg_dump() -> str:
    env_path = os.getenv("PGDUMP_PATH", "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path

    for exe_name in ("pg_dump.exe", "pg_dump"):
        for base in os.getenv("PATH", "").split(os.pathsep):
            base = base.strip().strip('"')
            if not base:
                continue
            candidato = os.path.join(base, exe_name)
            if os.path.isfile(candidato):
                return candidato

    patrones = [
        r"C:\Program Files\PostgreSQL\*\bin\pg_dump.exe",
        r"C:\Program Files (x86)\PostgreSQL\*\bin\pg_dump.exe",
    ]
    encontrados: list[str] = []
    for patron in patrones:
        encontrados.extend(glob.glob(patron))

    if encontrados:
        encontrados.sort(reverse=True)
        return encontrados[0]

    raise FileNotFoundError(
        "No se encontró pg_dump.exe. Instala PostgreSQL client tools o define PGDUMP_PATH con la ruta completa a pg_dump.exe."
    )


def ejecutar_respaldo_pg() -> str:
    pg_dump_exe = _resolver_pg_dump()
    host = os.getenv("PGHOST", "127.0.0.1")
    port = os.getenv("PGPORT", "5432")
    dbname = os.getenv("PGDATABASE", "refaccionaria_sql")
    user = os.getenv("PGUSER", "rol_app_refaccionaria")
    password = os.getenv("PGPASSWORD", "")

    os.makedirs("backups", exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    archivo = os.path.join("backups", f"{dbname}_{stamp}.sql")

    env = os.environ.copy()
    if password:
        env["PGPASSWORD"] = password

    cmd = [
        pg_dump_exe,
        "-h",
        host,
        "-p",
        str(port),
        "-U",
        user,
        "-F",
        "p",
        "-f",
        archivo,
        dbname,
    ]
    subprocess.run(cmd, env=env, check=True)
    return archivo


BASE_CSS = """
  <style>
    :root {
      --bg: #eef2f6;
      --card: #ffffff;
      --soft: #f8fafc;
      --line: #e2e8f0;
      --ink: #0f172a;
      --muted: #64748b;
      --primary: #2563eb;
      --primary-h: #1d4ed8;
      --ok-bg: #ecfdf5;
      --ok-bd: #a7f3d0;
      --ok-tx: #065f46;
      --warn-bg: #fffbeb;
      --warn-bd: #fde68a;
      --warn-tx: #92400e;
      --err-bg: #fef2f2;
      --err-bd: #fecaca;
      --err-tx: #991b1b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", system-ui, -apple-system, Arial, sans-serif;
      background: var(--bg);
      color: var(--ink);
    }
    .topbar {
      background: #ffffff;
      border-bottom: 1px solid var(--line);
      padding: 14px 32px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      flex-wrap: wrap;
      position: sticky;
      top: 0;
      z-index: 20;
    }
    .brand-area {
      display: flex;
      align-items: center;
      gap: 20px;
      flex-wrap: wrap;
    }
    .brand-badge {
      display: inline-flex;
      align-items: center;
      gap: 10px;
    }
    .brand-mark {
      width: 34px;
      height: 34px;
      border-radius: 10px;
      background: linear-gradient(135deg, #2563eb 0%, #06b6d4 100%);
      color: #fff;
      font-size: 13px;
      font-weight: 800;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 4px 10px rgba(37, 99, 235, 0.25);
    }
    .brand-area h1 {
      margin: 0;
      font-size: 18px;
      font-weight: 800;
      letter-spacing: -0.2px;
    }
    .nav-links {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .nav-a {
      text-decoration: none;
      padding: 7px 14px;
      border-radius: 9px;
      font-size: 13px;
      font-weight: 600;
      color: var(--muted);
      background: var(--soft);
      border: 1px solid var(--line);
      transition: all 0.15s ease;
    }
    .nav-a.active, .nav-a:hover {
      color: var(--primary);
      border-color: #bfdbfe;
      background: #eff6ff;
    }
    .right-area {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .status {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      background: var(--ok-bg);
      color: var(--ok-tx);
      border: 1px solid var(--ok-bd);
    }
    .status.off {
      background: var(--err-bg);
      color: var(--err-tx);
      border-color: var(--err-bd);
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #10b981;
    }
    .status.off .dot { background: #ef4444; }
    .wrap {
      max-width: 1240px;
      margin: 0 auto;
      padding: 24px 32px 56px;
    }
    .hero-banner {
      background: linear-gradient(125deg, #0f172a 0%, #172554 55%, #1d4ed8 100%);
      color: #ffffff;
      border-radius: 16px;
      padding: 24px 28px;
      margin-bottom: 22px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 20px;
      flex-wrap: wrap;
      box-shadow: 0 12px 24px rgba(15, 23, 42, 0.12);
    }
    .hero-banner h2 {
      margin: 0 0 6px;
      font-size: 22px;
      font-weight: 800;
      letter-spacing: -0.3px;
    }
    .hero-banner p {
      margin: 0;
      font-size: 13.5px;
      color: #cbd5e1;
    }
    .hero-stats {
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
    }
    .hero-pill {
      background: rgba(255, 255, 255, 0.11);
      backdrop-filter: blur(6px);
      border: 1px solid rgba(255, 255, 255, 0.18);
      border-radius: 12px;
      padding: 10px 15px;
      min-width: 112px;
    }
    .hero-pill span {
      display: block;
      font-size: 10px;
      text-transform: uppercase;
      letter-spacing: 0.6px;
      color: #cbd5e1;
      margin-bottom: 2px;
    }
    .hero-pill strong {
      font-size: 17px;
      font-weight: 800;
      color: #ffffff;
    }
    .toast {
      padding: 12px 16px;
      border-radius: 10px;
      margin-bottom: 20px;
      font-size: 13px;
      font-weight: 600;
      background: var(--ok-bg);
      color: var(--ok-tx);
      border: 1px solid var(--ok-bd);
    }
    .toast.err {
      background: var(--err-bg);
      color: var(--err-tx);
      border-color: var(--err-bd);
    }
    .store-layout {
      display: grid;
      grid-template-columns: 1.55fr 0.95fr;
      gap: 22px;
      align-items: start;
    }
    @media (max-width: 980px) {
      .store-layout { grid-template-columns: 1fr; }
    }
    .toolbar-row {
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 16px;
    }
    .search-box {
      display: flex;
      gap: 8px;
      flex: 1;
      min-width: 240px;
      max-width: 420px;
    }
    .filter-chips {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }
    .chip-btn {
      padding: 6px 12px;
      border-radius: 999px;
      border: 1px solid var(--line);
      background: var(--soft);
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }
    .chip-btn.active, .chip-btn:hover {
      background: #eff6ff;
      color: var(--primary);
      border-color: #bfdbfe;
    }
    .parts-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(235px, 1fr));
      gap: 14px;
    }
    .part-card {
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 15px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 12px;
      transition: transform 0.14s ease, box-shadow 0.14s ease, border-color 0.14s ease;
    }
    .part-card:hover {
      transform: translateY(-2px);
      box-shadow: 0 8px 18px rgba(15, 23, 42, 0.06);
      border-color: #cbd5e1;
    }
    .part-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .sku-tag {
      display: inline-block;
      padding: 3px 8px;
      border-radius: 7px;
      background: #eff6ff;
      color: #1d4ed8;
      font-size: 11px;
      font-weight: 800;
      border: 1px solid #dbeafe;
    }
    .part-title {
      margin: 8px 0 4px;
      font-size: 14.5px;
      font-weight: 700;
      color: var(--ink);
      line-height: 1.3;
    }
    .part-bottom {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding-top: 8px;
      border-top: 1px solid var(--line);
    }
    .price-val {
      font-size: 16px;
      font-weight: 800;
      color: var(--ink);
    }
    .sticky-cart {
      position: sticky;
      top: 78px;
    }
    .kpis {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 16px;
      margin-bottom: 22px;
    }
    .kpi {
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 15px 18px;
    }
    .kpi span {
      display: block;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.4px;
      color: var(--muted);
      margin-bottom: 5px;
    }
    .kpi strong {
      font-size: 21px;
      font-weight: 700;
    }
    .stack {
      display: flex;
      flex-direction: column;
      gap: 20px;
    }
    .grid-2 {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
      gap: 20px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 20px 22px;
      box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04);
    }
    .card h2 {
      margin: 0 0 14px;
      font-size: 15.5px;
      font-weight: 700;
    }
    .field { margin-bottom: 12px; }
    .field label {
      display: block;
      font-size: 12px;
      font-weight: 600;
      color: var(--muted);
      margin-bottom: 5px;
    }
    input, select {
      width: 100%;
      padding: 9px 11px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      background: var(--card);
      color: var(--ink);
      font-size: 13px;
    }
    input.mini-num {
      width: 78px;
      padding: 6px 8px;
      text-align: center;
    }
    input:focus, select:focus {
      outline: none;
      border-color: var(--primary);
      box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12);
    }
    .row-2 {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    .btn {
      padding: 9px 15px;
      border-radius: 8px;
      border: none;
      background: var(--primary);
      color: #ffffff;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      display: inline-block;
      transition: background 0.15s ease;
    }
    .btn:hover { background: var(--primary-h); }
    .btn-sm {
      padding: 6px 11px;
      font-size: 12px;
    }
    .btn-sec {
      background: var(--soft);
      color: var(--ink);
      border: 1px solid #cbd5e1;
    }
    .btn-sec:hover { background: #e2e8f0; }
    table {
      width: 100%;
      border-collapse: collapse;
      margin-top: 8px;
      font-size: 13px;
    }
    th, td {
      padding: 10px 11px;
      border-bottom: 1px solid var(--line);
      text-align: left;
      vertical-align: middle;
    }
    th {
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.4px;
      color: var(--muted);
      background: var(--soft);
    }
    .badge-ok {
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      background: var(--ok-bg);
      color: var(--ok-tx);
      border: 1px solid var(--ok-bd);
    }
    .badge-out {
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      background: var(--err-bg);
      color: var(--err-tx);
      border: 1px solid var(--err-bd);
    }
    .badge-low {
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      background: var(--warn-bg);
      color: var(--warn-tx);
      border: 1px solid var(--warn-bd);
    }
    .inline-form {
      display: flex;
      gap: 8px;
      margin-bottom: 12px;
      align-items: center;
    }
    .cart-box {
      background: var(--soft);
      border: 1px solid #cbd5e1;
      border-radius: 10px;
      padding: 15px;
      margin-top: 14px;
    }
    .cart-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 10px;
    }
    .cart-item-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 8px 0;
      border-bottom: 1px solid var(--line);
      font-size: 13px;
    }
    .cart-item-row:last-of-type {
      border-bottom: none;
    }
    .cart-total-line {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      margin: 10px 0 6px;
      padding-top: 10px;
      border-top: 1px solid #cbd5e1;
      font-size: 15px;
    }
    .timer-pill {
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      background: var(--warn-bg);
      color: var(--warn-tx);
      border: 1px solid var(--warn-bd);
      font-variant-numeric: tabular-nums;
    }
    .timer-pill.expired {
      background: var(--err-bg);
      color: var(--err-tx);
      border-color: var(--err-bd);
    }
    .cart-note {
      font-size: 12px;
      color: var(--muted);
      margin-bottom: 12px;
    }
    .cart-actions {
      display: flex;
      gap: 8px;
      align-items: center;
    }
    .login-box {
      max-width: 400px;
      margin: 40px auto;
    }
  </style>
"""

TIENDA_TEMPLATE = """
<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DMRefaccionaria — Tienda</title>
  """ + BASE_CSS + """
</head>
<body>
  <header class="topbar">
    <div class="brand-area">
      <div class="brand-badge">
        <span class="brand-mark">DM</span>
        <h1>DMRefaccionaria</h1>
      </div>
      <div class="nav-links">
        <a class="nav-a active" href="{{ url_for('index') }}">Tienda</a>
        {% if es_admin %}
          <a class="nav-a" href="{{ url_for('admin_panel') }}">Panel Admin</a>
          <a class="nav-a" href="{{ url_for('logout_admin') }}">Cerrar sesión</a>
        {% else %}
          <a class="nav-a" href="{{ url_for('login_admin') }}">Admin</a>
        {% endif %}
      </div>
    </div>
    <div class="right-area">
      <div class="status {% if not conectado %}off{% endif %}">
        <span class="dot"></span>
        {% if conectado %}Conectado{% else %}Sin conexión{% endif %}
      </div>
    </div>
  </header>

  <main class="wrap">
    <section class="hero-banner">
      <div>
        <h2>Refacciones y autopartes</h2>
        <p>Agrega varias refacciones a tu carrito, apártalas por 10 minutos y confirma tu compra.</p>
      </div>
      <div class="hero-stats">
        <div class="hero-pill">
          <span>Refacciones</span>
          <strong>{{ catalogo|length }}</strong>
        </div>
        <div class="hero-pill">
          <span>Disponibles</span>
          <strong>{{ disponibles_count }}</strong>
        </div>
        <div class="hero-pill">
          <span>Reserva</span>
          <strong>10 min</strong>
        </div>
      </div>
    </section>

    {% if mensaje %}
      <div class="toast {% if es_error %}err{% endif %}">{{ mensaje }}</div>
    {% endif %}

    <div class="store-layout">
      <div class="card">
        <h2>Catálogo</h2>
        <div class="toolbar-row">
          <form method="get" action="{{ url_for('index') }}" class="search-box">
            <input name="buscar" type="text" value="{{ buscar }}" placeholder="Buscar por código o nombre...">
            {% if cliente_activo %}
              <input type="hidden" name="cliente" value="{{ cliente_activo }}">
            {% endif %}
            <button type="submit" class="btn btn-sec">Buscar</button>
          </form>

          <div class="filter-chips">
            <button type="button" class="chip-btn active" onclick="filtrarStock('todos', this)">Todos</button>
            <button type="button" class="chip-btn" onclick="filtrarStock('disp', this)">Disponibles</button>
            <button type="button" class="chip-btn" onclick="filtrarStock('agot', this)">Agotados</button>
          </div>
        </div>

        <div class="parts-grid">
          {% for r in catalogo_filtrado %}
            {% set st = r.stock|int %}
            <div class="part-card" data-stock="{{ st }}">
              <div>
                <div class="part-top">
                  <span class="sku-tag">{{ r.codigo }}</span>
                  {% if st <= 0 %}
                    <span class="badge-out">Agotado</span>
                  {% elif st <= 5 %}
                    <span class="badge-low">{{ st }} uds</span>
                  {% else %}
                    <span class="badge-ok">{{ st }} disp.</span>
                  {% endif %}
                </div>
                <div class="part-title">{{ r.nombre }}</div>
              </div>
              <div class="part-bottom">
                <span class="price-val">${{ "%.2f"|format(r.precio|float) }}</span>
                <button
                  type="button"
                  class="btn btn-sm {% if st <= 0 %}btn-sec{% endif %}"
                  onclick="seleccionarRefaccion('{{ r.codigo }}')"
                  {% if st <= 0 %}disabled{% endif %}
                >
                  {% if st <= 0 %}Sin stock{% else %}Elegir{% endif %}
                </button>
              </div>
            </div>
          {% else %}
            <p style="color:var(--muted); font-size:13px;">No se encontraron refacciones.</p>
          {% endfor %}
        </div>
      </div>

      <div class="card sticky-cart">
        <h2>Carrito de Compra</h2>
        <form method="post" action="{{ url_for('agregar_carrito') }}">
          <div class="field">
            <label>Cliente o taller</label>
            <input name="cliente" type="text" value="{{ cliente_activo }}" placeholder="Ej. Taller Maya" required>
          </div>
          <div class="row-2">
            <div class="field">
              <label>Refacción</label>
              <select id="select-refaccion" name="codigo">
                {% for r in catalogo %}
                  <option value="{{ r.codigo }}" {% if (r.stock|int) <= 0 %}disabled{% endif %}>
                    {{ r.codigo }} — {{ r.nombre }} (${{ "%.2f"|format(r.precio|float) }})
                  </option>
                {% endfor %}
              </select>
            </div>
            <div class="field">
              <label>Cantidad</label>
              <input name="cantidad" type="number" min="1" value="1" required>
            </div>
          </div>
          <button type="submit" class="btn" style="width:100%;">Agregar al carrito</button>
        </form>

        {% if carrito_items %}
          <div class="cart-box" id="carrito-box" data-ttl="{{ ttl_restante }}">
            <div class="cart-head">
              <strong>{{ cliente_activo }} ({{ carrito_items|length }} {{ "producto" if carrito_items|length == 1 else "productos" }})</strong>
              <span class="timer-pill" id="carrito-timer">{{ ttl_restante }}s</span>
            </div>

            <div>
              {% for it in carrito_items %}
                <div class="cart-item-row">
                  <div>
                    <strong>{{ it.cantidad }} × {{ it.nombre }}</strong>
                    <div style="font-size:11.5px; color:var(--muted);">{{ it.codigo }} · ${{ "%.2f"|format(it.precio_unitario|float) }} c/u</div>
                  </div>
                  <div style="display:flex; align-items:center; gap:8px;">
                    <strong>${{ "%.2f"|format(it.subtotal|float) }}</strong>
                    <form method="post" action="{{ url_for('quitar_item_carrito') }}" style="margin:0;">
                      <input type="hidden" name="cliente" value="{{ cliente_activo }}">
                      <input type="hidden" name="codigo" value="{{ it.codigo }}">
                      <button type="submit" class="btn btn-sm btn-sec" title="Quitar">✕</button>
                    </form>
                  </div>
                </div>
              {% endfor %}
            </div>

            <div class="cart-total-line">
              <span>Total</span>
              <strong>${{ "%.2f"|format(carrito_total|float) }}</strong>
            </div>
            <div class="cart-note" id="carrito-nota">
              Apartado por 10 min predeterminados; si vence el tiempo, se deja de reservar.
            </div>
            <div class="cart-actions">
              <form method="post" action="{{ url_for('confirmar_venta') }}" style="flex:1; margin:0;">
                <input type="hidden" name="cliente" value="{{ cliente_activo }}">
                <button type="submit" class="btn" id="btn-pagar" style="width:100%;">Confirmar compra</button>
              </form>
              <form method="post" action="{{ url_for('vaciar_carrito') }}" style="margin:0;">
                <input type="hidden" name="cliente" value="{{ cliente_activo }}">
                <button type="submit" class="btn btn-sec">Vaciar</button>
              </form>
            </div>
          </div>
        {% else %}
          <div class="cart-box">
            <strong>Carrito vacío</strong>
            <div class="cart-note" style="margin-top:6px; margin-bottom:0;">
              Agrega una o más refacciones para apartarlas por 10 minutos predeterminados antes de confirmar.
            </div>
          </div>
        {% endif %}
      </div>
    </div>
  </main>

  <script>
    function seleccionarRefaccion(codigo) {
      var sel = document.getElementById("select-refaccion");
      if (!sel) return;
      sel.value = codigo;
      sel.focus();
    }

    function filtrarStock(modo, btn) {
      document.querySelectorAll(".chip-btn").forEach(function (b) {
        b.classList.remove("active");
      });
      if (btn) btn.classList.add("active");

      document.querySelectorAll(".part-card").forEach(function (card) {
        var st = parseInt(card.getAttribute("data-stock") || "0", 10);
        if (modo === "todos") {
          card.style.display = "";
        } else if (modo === "disp") {
          card.style.display = st > 0 ? "" : "none";
        } else if (modo === "agot") {
          card.style.display = st <= 0 ? "" : "none";
        }
      });
    }

    (function () {
      var box = document.getElementById("carrito-box");
      if (!box) return;
      var rem = parseInt(box.getAttribute("data-ttl") || "0", 10);
      var timerEl = document.getElementById("carrito-timer");
      var notaEl = document.getElementById("carrito-nota");
      var btnEl = document.getElementById("btn-pagar");

      function fmt(sec) {
        var m = Math.floor(sec / 60);
        var s = sec % 60;
        return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
      }

      function tick() {
        if (rem <= 0) {
          timerEl.textContent = "Reserva vencida";
          timerEl.className = "timer-pill expired";
          notaEl.textContent = "El tiempo de reserva terminó y ya no está apartado.";
          if (btnEl) {
            btnEl.disabled = true;
            btnEl.style.opacity = "0.55";
            btnEl.textContent = "Reserva expirada";
          }
          return;
        }
        timerEl.textContent = fmt(rem) + " para pagar";
        rem -= 1;
        setTimeout(tick, 1000);
      }
      tick();
    })();
  </script>
</body>
</html>
"""

LOGIN_TEMPLATE = """
<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DMRefaccionaria — Admin</title>
  """ + BASE_CSS + """
</head>
<body>
  <header class="topbar">
    <div class="brand-area">
      <div class="brand-badge">
        <span class="brand-mark">DM</span>
        <h1>DMRefaccionaria</h1>
      </div>
      <div class="nav-links">
        <a class="nav-a" href="{{ url_for('index') }}">Tienda</a>
      </div>
    </div>
    <div class="right-area">
      <div class="status {% if not conectado %}off{% endif %}">
        <span class="dot"></span>
        {% if conectado %}Conectado{% else %}Sin conexión{% endif %}
      </div>
    </div>
  </header>

  <main class="wrap">
    {% if mensaje %}
      <div class="toast {% if es_error %}err{% endif %}">{{ mensaje }}</div>
    {% endif %}

    <div class="card login-box">
      <h2>Acceso Administrador</h2>
      <form method="post" action="{{ url_for('login_admin') }}">
        <input type="hidden" name="next" value="{{ next_url }}">
        <div class="field">
          <label>Usuario</label>
          <input name="usuario" type="text" placeholder="admin" required>
        </div>
        <div class="field">
          <label>Contraseña</label>
          <input name="password" type="password" placeholder="••••••••" required>
        </div>
        <button type="submit" class="btn" style="width:100%;">Iniciar sesión</button>
      </form>
    </div>
  </main>
</body>
</html>
"""

ADMIN_TEMPLATE = """
<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DMRefaccionaria — Panel Admin</title>
  """ + BASE_CSS + """
</head>
<body>
  <header class="topbar">
    <div class="brand-area">
      <div class="brand-badge">
        <span class="brand-mark">DM</span>
        <h1>DMRefaccionaria</h1>
      </div>
      <div class="nav-links">
        <a class="nav-a" href="{{ url_for('index') }}">Tienda</a>
        <a class="nav-a active" href="{{ url_for('admin_panel') }}">Panel Admin</a>
        <a class="nav-a" href="{{ url_for('logout_admin') }}">Cerrar sesión</a>
      </div>
    </div>
    <div class="right-area">
      <div class="status {% if not conectado %}off{% endif %}">
        <span class="dot"></span>
        {% if conectado %}Conectado{% else %}Sin conexión{% endif %}
      </div>
    </div>
  </header>

  <main class="wrap">
    {% if mensaje %}
      <div class="toast {% if es_error %}err{% endif %}">{{ mensaje }}</div>
    {% endif %}

    <div class="kpis">
      <div class="kpi">
        <span>Ventas</span>
        <strong>{{ stats.num_ventas }}</strong>
      </div>
      <div class="kpi">
        <span>Total vendido</span>
        <strong>${{ "%.2f"|format(stats.total_vendido) }}</strong>
      </div>
      <div class="kpi">
        <span>Ticket promedio</span>
        <strong>${{ "%.2f"|format(stats.ticket_promedio) }}</strong>
      </div>
      <div class="kpi">
        <span>Agotados</span>
        <strong>{{ agotados|length }}</strong>
      </div>
    </div>

    <div class="stack">
      <div class="grid-2">
        <div class="card">
          <h2>Más Vendidos (SQL)</h2>
          <table>
            <thead>
              <tr><th>SKU</th><th>Refacción</th><th>Uds.</th><th>Monto</th></tr>
            </thead>
            <tbody>
              {% for sku, nombre, uds, monto in top_vendidos %}
                <tr>
                  <td><span class="sku-tag">{{ sku }}</span></td>
                  <td>{{ nombre }}</td>
                  <td>{{ uds|int }}</td>
                  <td>${{ monto }}</td>
                </tr>
              {% else %}
                <tr><td colspan="4">Sin ventas.</td></tr>
              {% endfor %}
            </tbody>
          </table>
        </div>

        <div class="card">
          <h2>Más Cotizados (Redis)</h2>
          <table>
            <thead>
              <tr><th>Código</th><th>Unidades Cotizadas</th></tr>
            </thead>
            <tbody>
              {% for codigo, pts in top_cotizados %}
                <tr>
                  <td><span class="sku-tag">{{ codigo }}</span></td>
                  <td>{{ pts|int }}</td>
                </tr>
              {% else %}
                <tr><td colspan="2">Sin cotizaciones.</td></tr>
              {% endfor %}
            </tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <h2>Inventario SQL — Ajuste Rápido (productos)</h2>
        <form method="get" action="{{ url_for('admin_panel') }}" class="inline-form" style="max-width:340px;">
          <input name="categoria" type="text" value="{{ categoria_filtro }}" placeholder="Filtrar categoría">
          <button type="submit" class="btn btn-sec">Filtrar</button>
        </form>

        <table>
          <thead>
            <tr>
              <th>SKU</th>
              <th>Nombre</th>
              <th>Categoría</th>
              <th>Precio</th>
              <th>Estado</th>
              <th>Ver</th>
              <th>Actualizar Stock</th>
            </tr>
          </thead>
          <tbody>
            {% for sku, nombre, cat, precio, stock, ver in filas_sql %}
              <tr>
                <td><span class="sku-tag">{{ sku }}</span></td>
                <td>{{ nombre }}</td>
                <td>{{ cat }}</td>
                <td>${{ precio }}</td>
                <td>
                  {% if stock <= 0 %}
                    <span class="badge-out">Agotado (0)</span>
                  {% elif stock <= 5 %}
                    <span class="badge-low">Bajo ({{ stock }})</span>
                  {% else %}
                    <span class="badge-ok">Disponible ({{ stock }})</span>
                  {% endif %}
                </td>
                <td>v{{ ver }}</td>
                <td>
                  <form method="post" action="{{ url_for('ajustar_stock') }}" class="inline-form" style="margin:0;">
                    <input type="hidden" name="codigo" value="{{ sku }}">
                    <input class="mini-num" name="nuevo_stock" type="number" min="0" value="{{ stock }}" required>
                    <button type="submit" class="btn btn-sm">Guardar</button>
                  </form>
                </td>
              </tr>
            {% endfor %}
          </tbody>
        </table>
      </div>

      <div class="grid-2">
        <div class="card">
          <h2>Ventas (ventas)</h2>
          <table>
            <thead>
              <tr><th>ID</th><th>Folio</th><th>Total</th><th>Estado</th><th>Fecha</th></tr>
            </thead>
            <tbody>
              {% for id_v, folio, total, estado, fecha in ventas_sql %}
                <tr>
                  <td>{{ id_v }}</td>
                  <td><strong>{{ folio }}</strong></td>
                  <td>${{ total }}</td>
                  <td>{{ estado }}</td>
                  <td>{{ fecha }}</td>
                </tr>
              {% else %}
                <tr><td colspan="5">Sin ventas.</td></tr>
              {% endfor %}
            </tbody>
          </table>
        </div>

        <div class="card">
          <h2>Detalle de Venta (detalle_venta)</h2>
          <table>
            <thead>
              <tr><th>Venta</th><th>SKU</th><th>Refacción</th><th>Cant.</th><th>Subtotal</th></tr>
            </thead>
            <tbody>
              {% for id_v, sku, nombre, cant, precio_u, subtotal in detalles_sql %}
                <tr>
                  <td>#{{ id_v }}</td>
                  <td>{{ sku }}</td>
                  <td>{{ nombre }}</td>
                  <td>{{ cant }}</td>
                  <td>${{ subtotal }}</td>
                </tr>
              {% else %}
                <tr><td colspan="5">Sin detalle.</td></tr>
              {% endfor %}
            </tbody>
          </table>
        </div>
      </div>

      <div class="grid-2">
        <div class="card">
          <h2>Nueva Refacción</h2>
          <form method="post" action="{{ url_for('alta_refaccion') }}">
            <div class="row-2">
              <div class="field">
                <label>Código SKU</label>
                <input name="codigo" type="text" placeholder="Ej. ACE-006" required>
              </div>
              <div class="field">
                <label>Categoría</label>
                <input name="categoria" type="text" value="General" required>
              </div>
            </div>
            <div class="field">
              <label>Nombre</label>
              <input name="nombre" type="text" placeholder="Nombre de la refacción" required>
            </div>
            <div class="row-2">
              <div class="field">
                <label>Marca</label>
                <input name="marca" type="text" placeholder="Marca" required>
              </div>
              <div class="field">
                <label>Vehículo</label>
                <input name="vehiculo" type="text" placeholder="Vehículo compatible" required>
              </div>
            </div>
            <div class="row-2">
              <div class="field">
                <label>Precio ($)</label>
                <input name="precio" type="number" step="0.01" min="0.01" required>
              </div>
              <div class="field">
                <label>Stock inicial</label>
                <input name="stock" type="number" min="0" value="10" required>
              </div>
            </div>
            <button type="submit" class="btn">Registrar refacción</button>
          </form>
        </div>

        <div class="card">
          <h2>Respaldo SQL</h2>
          <form method="post" action="{{ url_for('respaldar_pg') }}">
            <button type="submit" class="btn btn-sec">Generar respaldo .sql</button>
          </form>
        </div>
      </div>
    </div>
  </main>
</body>
</html>
"""


@app.route("/", methods=["GET"])
def index():
    mensaje = request.args.get("msg")
    es_error = request.args.get("err") == "1"
    buscar = request.args.get("buscar", "").strip()
    cliente_activo = request.args.get("cliente", "").strip()

    conectado = estado_conexiones()
    catalogo = service.listar_refacciones()
    disponibles_count = sum(1 for r in catalogo if int(r.get("stock", 0)) > 0)

    if buscar:
        q = buscar.lower()
        catalogo_filtrado = [
            r for r in catalogo
            if q in str(r.get("codigo", "")).lower() or q in str(r.get("nombre", "")).lower()
        ]
    else:
        catalogo_filtrado = catalogo

    carrito_items = []
    ttl_restante = 0
    if cliente_activo:
        carrito_items, ttl_restante = _leer_carrito_multi(cliente_activo)

    carrito_total = round(sum(float(it.get("subtotal", 0)) for it in carrito_items), 2)

    return render_template_string(
        TIENDA_TEMPLATE,
        conectado=conectado,
        es_admin=bool(session.get("es_admin")),
        catalogo=catalogo,
        catalogo_filtrado=catalogo_filtrado,
        disponibles_count=disponibles_count,
        buscar=buscar,
        cliente_activo=cliente_activo,
        carrito_items=carrito_items,
        carrito_total=carrito_total,
        ttl_restante=ttl_restante,
        mensaje=mensaje,
        es_error=es_error,
    )


@app.post("/carrito/agregar")
def agregar_carrito():
    cliente = request.form.get("cliente", "").strip()
    codigo = request.form.get("codigo", "").strip()
    if not cliente or not codigo:
        return redirect(url_for("index", msg="Completa tu nombre/taller y la refacción.", err="1"))

    try:
        cantidad = int(request.form.get("cantidad", "0"))
        if cantidad <= 0:
            raise ValueError()
    except ValueError:
        return redirect(url_for("index", cliente=cliente, msg="La cantidad debe ser mayor a 0.", err="1"))

    try:
        item, _ = _agregar_item_carrito_multi(cliente, codigo, cantidad)
        return redirect(
            url_for(
                "index",
                cliente=cliente,
                msg=f"Agregado al carrito: {item['cantidad']} × {item['codigo']} (${item['subtotal']:.2f}). Tienes 10 min para confirmar.",
            )
        )
    except Exception as exc:
        return redirect(url_for("index", cliente=cliente, msg=str(exc), err="1"))


@app.post("/carrito/quitar")
def quitar_item_carrito():
    cliente = request.form.get("cliente", "").strip()
    codigo = request.form.get("codigo", "").strip()
    if not cliente or not codigo:
        return redirect(url_for("index", msg="Faltan datos para quitar el artículo.", err="1"))

    items, ttl = _leer_carrito_multi(cliente)
    nuevos = [it for it in items if str(it.get("codigo", "")).upper() != codigo.upper()]
    _guardar_carrito_multi(cliente, nuevos, ttl if ttl > 0 else TTL_RESERVA_DEFAULT)
    return redirect(url_for("index", cliente=cliente, msg=f"Se quitó {codigo} del carrito."))


@app.post("/carrito/vaciar")
def vaciar_carrito():
    cliente = request.form.get("cliente", "").strip()
    if cliente:
        redis_client.delete(_clave_carrito_multi(cliente))
    return redirect(url_for("index", cliente=cliente, msg="Carrito vaciado."))


@app.post("/vender")
def confirmar_venta():
    cliente = request.form.get("cliente", "").strip()
    if not cliente:
        return redirect(url_for("index", msg="Indica el cliente para confirmar la compra.", err="1"))

    try:
        res = _confirmar_carrito_multi(cliente)
        folios_txt = ", ".join(res["folios"]) if res["folios"] else "OK"
        return redirect(
            url_for(
                "index",
                msg=f"Compra confirmada ({res['unidades']} uds en {res['lineas']} refacciones) · Folio(s): {folios_txt} · Total: ${res['total']:.2f}.",
            )
        )
    except Exception as exc:
        return redirect(url_for("index", cliente=cliente, msg=str(exc), err="1"))


@app.route("/admin/login", methods=["GET", "POST"])
def login_admin():
    conectado = estado_conexiones()
    if request.method == "POST":
        usuario = request.form.get("usuario", "").strip()
        password = request.form.get("password", "").strip()
        next_url = request.form.get("next") or url_for("admin_panel")

        if usuario == ADMIN_USER and password == ADMIN_PASS:
            session["es_admin"] = True
            session["admin_usuario"] = usuario
            return redirect(next_url)

        return render_template_string(
            LOGIN_TEMPLATE,
            conectado=conectado,
            next_url=next_url,
            mensaje="Credenciales de administrador inválidas.",
            es_error=True,
        )

    return render_template_string(
        LOGIN_TEMPLATE,
        conectado=conectado,
        next_url=request.args.get("next") or url_for("admin_panel"),
        mensaje=request.args.get("msg"),
        es_error=request.args.get("err") == "1",
    )


@app.route("/admin/logout")
def logout_admin():
    session.pop("es_admin", None)
    session.pop("admin_usuario", None)
    return redirect(url_for("index", msg="Sesión cerrada."))


@app.route("/admin", methods=["GET"])
@admin_requerido
def admin_panel():
    mensaje = request.args.get("msg")
    es_error = request.args.get("err") == "1"
    categoria_filtro = request.args.get("categoria", "").strip()
    categoria_param = categoria_filtro or None

    conectado = estado_conexiones()
    catalogo = service.listar_refacciones()
    agotados = [r for r in catalogo if int(r.get("stock", 0)) <= 0]
    top_cotizados = service.obtener_top_refacciones(5)
    filas_sql, ventas_sql, detalles_sql, stats, top_vendidos = obtener_datos_sql_y_stats(categoria_param)

    return render_template_string(
        ADMIN_TEMPLATE,
        conectado=conectado,
        categoria_filtro=categoria_filtro,
        agotados=agotados,
        top_cotizados=top_cotizados,
        filas_sql=filas_sql,
        ventas_sql=ventas_sql,
        detalles_sql=detalles_sql,
        stats=stats,
        top_vendidos=top_vendidos,
        mensaje=mensaje,
        es_error=es_error,
    )


@app.post("/admin/stock")
@admin_requerido
def ajustar_stock():
    codigo = request.form.get("codigo", "").strip()
    try:
        nuevo_stock = int(request.form.get("nuevo_stock", "0"))
        if nuevo_stock < 0:
            raise ValueError()
    except ValueError:
        return redirect(url_for("admin_panel", msg="Stock inválido.", err="1"))

    try:
        res = service.actualizar_stock_producto(codigo, nuevo_stock)
        return redirect(
            url_for("admin_panel", msg=f"{res['codigo']} actualizado a {res['stock']} uds (v{res['version']}).")
        )
    except Exception as exc:
        return redirect(url_for("admin_panel", msg=str(exc), err="1"))


@app.post("/admin/refacciones")
@admin_requerido
def alta_refaccion():
    codigo = request.form.get("codigo", "").strip()
    nombre = request.form.get("nombre", "").strip()
    marca = request.form.get("marca", "").strip()
    vehiculo = request.form.get("vehiculo", "").strip()
    categoria = (request.form.get("categoria") or "General").strip() or "General"

    if not all([codigo, nombre, marca, vehiculo]):
        return redirect(url_for("admin_panel", msg="Completa todos los campos.", err="1"))

    try:
        precio = float(request.form.get("precio", "0"))
        stock = int(request.form.get("stock", "0"))
        if precio <= 0 or stock < 0:
            raise ValueError()
    except ValueError:
        return redirect(url_for("admin_panel", msg="Precio o stock inválido.", err="1"))

    try:
        creado = service.crear_refaccion(codigo, nombre, marca, vehiculo, precio, stock, categoria)
        return redirect(url_for("admin_panel", msg=f"Refacción {creado['codigo']} registrada."))
    except Exception as exc:
        return redirect(url_for("admin_panel", msg=str(exc), err="1"))


@app.post("/admin/respaldo")
@admin_requerido
def respaldar_pg():
    try:
        ruta = ejecutar_respaldo_pg()
        return redirect(url_for("admin_panel", msg=f"Respaldo generado en {ruta}"))
    except Exception as exc:
        return redirect(url_for("admin_panel", msg=str(exc), err="1"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
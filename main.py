import os
import subprocess
from datetime import datetime
from database import get_redis_client, get_pg_connection
from services import RefaccionariaService, RefaccionariaError


def mostrar_menu():
    print("\n" + "=" * 60)
    print("   DMREFACCIONARIA — SISTEMA HÍBRIDO (REDIS + POSTGRESQL)")
    print("=" * 60)
    print("1. Listar catálogo de refacciones (Redis - Hashes)")
    print("2. Buscar refacción por código (Redis - HGETALL)")
    print("3. Registrar nueva refacción (PostgreSQL + Redis)")
    print("4. Actualizar precio o stock (PostgreSQL + Redis)")
    print("5. Eliminar refacción / baja lógica (PostgreSQL + Redis)")
    print("6. Crear cotización temporal con TTL (Redis - EXPIRE)")
    print("7. Consultar cotización activa y segundos TTL")
    print("8. Confirmar venta transaccional (PostgreSQL FOR UPDATE + Redis)")
    print("9. Ver Top Refacciones más cotizadas (Redis - Sorted Set)")
    print("10. Ver bitácora de últimos movimientos (Redis - List)")
    print("11. Consultar inventario en PostgreSQL por categoría (Índice SQL)")
    print("12. Probar modelo de seguridad / rol restringido en PostgreSQL")
    print("13. Ejecutar respaldo de PostgreSQL (pg_dump)")
    print("0. Salir")


def ejecutar_respaldo_pg() -> str:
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
        "pg_dump",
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


def main():
    try:
        redis = get_redis_client()
        pg_conn = get_pg_connection()
        pg_version = pg_conn.info.server_version
        pg_conn.close()
        service = RefaccionariaService(redis)
        print(f"[OK] Conectado a Upstash Redis y PostgreSQL (ver. {pg_version}).")
    except Exception as e:
        print(f"[ERROR DE CONEXIÓN] {e}")
        return

    while True:
        mostrar_menu()
        opcion = input("Seleccione una opción (0-13): ").strip()

        try:
            if opcion == "1":
                items = service.listar_refacciones()
                if not items:
                    print("El catálogo está vacío.")
                else:
                    print(f"\n{'CÓDIGO':<10} | {'NOMBRE':<30} | {'MARCA':<10} | {'PRECIO':<10} | {'STOCK'}")
                    print("-" * 78)
                    for r in items:
                        print(f"{r['codigo']:<10} | {r['nombre']:<30} | {r['marca']:<10} | ${r['precio']:<9} | {r['stock']}")

            elif opcion == "2":
                cod = input("Código de la refacción (ej. BAL-001): ")
                r = service.obtener_refaccion(cod)
                print(f"\n[ENCONTRADO] {r['codigo']} — {r['nombre']}")
                print(f"  Marca: {r['marca']} | Vehículo: {r['vehiculo']}")
                print(f"  Precio: ${r['precio']} | Stock disponible: {r['stock']} uds.")

            elif opcion == "3":
                cod = input("Código (ej. ACE-006): ")
                nombre = input("Nombre de la pieza: ")
                marca = input("Marca: ")
                vehiculo = input("Vehículo compatible: ")
                categoria = input("Categoría (ej. Frenos, Motor, Aceites): ").strip() or "General"
                precio = float(input("Precio ($): "))
                stock = int(input("Stock inicial: "))
                creado = service.crear_refaccion(cod, nombre, marca, vehiculo, precio, stock, categoria)
                print(f"[ÉXITO] Refacción '{creado['codigo']}' guardada en PostgreSQL y Redis.")

            elif opcion == "4":
                cod = input("Código de la refacción a actualizar: ")
                p_txt = input("Nuevo precio (dejar vacío para no cambiar): ").strip()
                s_txt = input("Nuevo stock (dejar vacío para no cambiar): ").strip()
                nuevo_precio = float(p_txt) if p_txt else None
                nuevo_stock = int(s_txt) if s_txt else None
                act = service.actualizar_refaccion(cod, nuevo_precio, nuevo_stock)
                print(f"[ÉXITO] {act['codigo']} actualizado -> Precio: ${act['precio']} | Stock: {act['stock']}")

            elif opcion == "5":
                cod = input("Código de la refacción a eliminar: ")
                service.eliminar_refaccion(cod)
                print(f"[ÉXITO] Refacción '{cod.upper()}' dada de baja en PostgreSQL y eliminada en Redis.")

            elif opcion == "6":
                cliente = input("Nombre del cliente o taller (ej. Taller Maya): ")
                cod = input("Código de refacción a cotizar: ")
                cant = int(input("Cantidad de piezas: "))
                ttl = int(input("Tiempo de vigencia TTL en segundos (ej. 45): "))
                cot = service.crear_cotizacion_temporal(cliente, cod, cant, ttl)
                print(f"[ÉXITO] Cotización creada para '{cot['cliente']}' por ${cot['total']} (Expira en {ttl}s).")

            elif opcion == "7":
                cliente = input("Nombre del cliente o taller a consultar: ")
                cot, ttl_restante = service.consultar_cotizacion(cliente)
                print(f"\n[COTIZACIÓN ACTIVA] Cliente: {cot['cliente']}")
                print(f"  Pieza: {cot['cantidad']}x {cot['nombre_refaccion']} ({cot['codigo_refaccion']})")
                print(f"  Total: ${cot['total']} | Tiempo restante antes de expirar: {ttl_restante} segundos")

            elif opcion == "8":
                cliente = input("Nombre del cliente o taller que confirma compra: ")
                pausa_txt = input("Segundos de pausa para prueba de concurrencia (ej. 0 o 5): ").strip()
                pausa = float(pausa_txt) if pausa_txt else 0.0
                venta = service.confirmar_venta_cotizacion(cliente, pausar_segundos=pausa)
                print(f"[ÉXITO] Venta {venta['folio']} confirmada para '{venta['cliente']}' por ${venta['total']}. Stock restante: {venta['stock_restante']} uds.")

            elif opcion == "9":
                top = service.obtener_top_refacciones(5)
                print("\n--- TOP REFACCIONES MÁS COTIZADAS (Sorted Set) ---")
                for pos, (cod, puntos) in enumerate(top, start=1):
                    print(f"  #{pos} {cod} — {int(puntos)} unidades cotizadas")

            elif opcion == "10":
                eventos = service.obtener_historial()
                print("\n--- BITÁCORA DE MOVIMIENTOS RECIENTES (List) ---")
                for ev in eventos:
                    print(f"  • {ev}")

            elif opcion == "11":
                cat = input("Categoría a filtrar (dejar vacío para ver todo): ").strip() or None
                filas = service.consultar_inventario_sql(cat)
                print(f"\n{'SKU':<10} | {'NOMBRE':<28} | {'CATEGORÍA':<12} | {'PRECIO':<9} | {'STOCK':<5} | {'VER'}")
                print("-" * 86)
                for sku, nombre, categoria, precio, stock, version in filas:
                    print(f"{sku:<10} | {nombre:<28} | {categoria:<12} | ${str(precio):<8} | {stock:<5} | {version}")

            elif opcion == "12":
                usr = input("Usuario SQL a probar (ej. rol_auditor_lectura): ").strip()
                pwd = input("Contraseña del usuario: ").strip()
                resultado = service.probar_permiso_denegado_sql(usr, pwd)
                print(f"[SEGURIDAD] {resultado}")

            elif opcion == "13":
                ruta = ejecutar_respaldo_pg()
                print(f"[RESPALDO OK] Archivo generado en: {ruta}")

            elif opcion == "0":
                print("Cerrando sesión de DMRefaccionaria. ¡Hasta luego!")
                break

            else:
                print("[AVISO] Opción no válida. Elija del 0 al 13.")

        except ValueError:
            print("[ERROR DE FORMATO] Ingrese valores numéricos válidos para precio, stock, cantidad, pausa o TTL.")
        except RefaccionariaError as e:
            print(f"[REGLA DE NEGOCIO] {e}")
        except subprocess.CalledProcessError as e:
            print(f"[ERROR DE RESPALDO] pg_dump falló (código {e.returncode}). Verifique que PostgreSQL client tools esté en PATH.")
        except Exception as e:
            print(f"[ERROR INESPERADO] {e}")


if __name__ == "__main__":
    main()
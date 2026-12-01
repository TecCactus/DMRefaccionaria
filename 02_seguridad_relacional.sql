-- 02_seguridad_relacional.sql
-- Roles y usuarios con privilegios mínimos necesarios

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rol_app_refaccionaria') THEN
        CREATE ROLE rol_app_refaccionaria LOGIN PASSWORD 'CambiaEstePasswordApp_2026!';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rol_auditor_lectura') THEN
        CREATE ROLE rol_auditor_lectura LOGIN PASSWORD 'CambiaEstePasswordAudit_2026!';
    END IF;
END
$$;

-- Permisos de conexión y esquema
GRANT CONNECT ON DATABASE CURRENT_DATABASE() TO rol_app_refaccionaria, rol_auditor_lectura;
GRANT USAGE ON SCHEMA public TO rol_app_refaccionaria, rol_auditor_lectura;

-- Rol de aplicación: puede consultar y operar inventario/ventas, sin borrar tablas
GRANT SELECT, INSERT, UPDATE ON productos, ventas, detalle_venta TO rol_app_refaccionaria;
GRANT USAGE, SELECT ON SEQUENCE productos_id_producto_seq, ventas_id_venta_seq, detalle_venta_id_detalle_seq TO rol_app_refaccionaria;

-- Rol de auditoría: solo lectura
GRANT SELECT ON productos, ventas, detalle_venta TO rol_auditor_lectura;
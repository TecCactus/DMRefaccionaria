-- 01_creacion_relacional.sql
-- Base de datos relacional para dmrefaccionaria_cloud (PostgreSQL)

CREATE TABLE IF NOT EXISTS productos (
    id_producto     SERIAL PRIMARY KEY,
    sku             VARCHAR(35) NOT NULL UNIQUE,
    nombre          VARCHAR(130) NOT NULL,
    categoria       VARCHAR(50) NOT NULL,
    precio_unitario NUMERIC(10, 2) NOT NULL CHECK (precio_unitario >= 0),
    stock_actual    INT NOT NULL CHECK (stock_actual >= 0),
    version         INT NOT NULL DEFAULT 1 CHECK (version >= 1),
    activo          BOOLEAN NOT NULL DEFAULT TRUE,
    actualizado_en  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ventas (
    id_venta    SERIAL PRIMARY KEY,
    folio       VARCHAR(30) NOT NULL UNIQUE,
    fecha_venta TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    total       NUMERIC(12, 2) NOT NULL CHECK (total >= 0),
    estado      VARCHAR(20) NOT NULL DEFAULT 'COMPLETADA'
                CHECK (estado IN ('COMPLETADA', 'CANCELADA')),
    usuario_bd  VARCHAR(60) NOT NULL
);

CREATE TABLE IF NOT EXISTS detalle_venta (
    id_detalle      SERIAL PRIMARY KEY,
    id_venta        INT NOT NULL REFERENCES ventas(id_venta) ON DELETE CASCADE,
    id_producto     INT NOT NULL REFERENCES productos(id_producto),
    cantidad        INT NOT NULL CHECK (cantidad > 0),
    precio_unitario NUMERIC(10, 2) NOT NULL CHECK (precio_unitario >= 0),
    subtotal        NUMERIC(12, 2) NOT NULL CHECK (subtotal >= 0)
);

-- Índices para búsquedas y reportes eficientes
CREATE INDEX IF NOT EXISTS idx_productos_categoria ON productos(categoria) WHERE activo = TRUE;
CREATE INDEX IF NOT EXISTS idx_productos_nombre ON productos(nombre);
CREATE INDEX IF NOT EXISTS idx_ventas_fecha ON ventas(fecha_venta DESC);
CREATE INDEX IF NOT EXISTS idx_detalle_venta_id ON detalle_venta(id_venta);

-- Datos semilla de prueba
INSERT INTO productos (sku, nombre, categoria, precio_unitario, stock_actual)
VALUES
    ('REF-BAL-001', 'Balatas delanteras cerámicas', 'Frenos', 680.00, 12),
    ('REF-FIL-002', 'Filtro de aceite sintético', 'Motor', 210.00, 25),
    ('REF-BUJ-003', 'Bujía iridium (pieza)', 'Encendido', 165.00, 40),
    ('REF-BOM-004', 'Bomba de agua reforzada', 'Enfriamiento', 1150.00, 5)
ON CONFLICT (sku) DO NOTHING;
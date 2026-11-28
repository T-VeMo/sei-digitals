-- WARNING: This schema is for context only and is not meant to be run.
-- Table order and constraints may not be valid for execution.

CREATE TABLE public.usuario (
  id_usuario integer NOT NULL DEFAULT nextval('usuario_id_usuario_seq'::regclass),
  nombre character varying NOT NULL,
  correo character varying NOT NULL UNIQUE,
  password_hash character varying,
  rol character varying NOT NULL DEFAULT 'tecnico'::character varying,
  activo boolean NOT NULL DEFAULT false,
  CONSTRAINT usuario_pkey PRIMARY KEY (id_usuario)
);
CREATE TABLE public.sesion (
  token_hash character varying NOT NULL,
  id_usuario integer NOT NULL,
  expira timestamp with time zone NOT NULL,
  CONSTRAINT sesion_pkey PRIMARY KEY (token_hash),
  CONSTRAINT sesion_id_usuario_fkey FOREIGN KEY (id_usuario) REFERENCES public.usuario(id_usuario)
);
CREATE TABLE public.cliente (
  rut character varying NOT NULL,
  razon_social character varying NOT NULL,
  rubro character varying,
  correo character varying,
  telefono character varying,
  CONSTRAINT cliente_pkey PRIMARY KEY (rut)
);
CREATE TABLE public.proveedor (
  rut character varying NOT NULL,
  razon_social character varying NOT NULL,
  rubro character varying,
  correo character varying,
  telefono character varying,
  CONSTRAINT proveedor_pkey PRIMARY KEY (rut)
);
CREATE TABLE public.proyecto (
  id_proyecto integer GENERATED ALWAYS AS IDENTITY NOT NULL,
  rut_cliente character varying NOT NULL,
  costo_total numeric NOT NULL,
  fecha_inicio date,
  fecha_termino date,
  nombre character varying NOT NULL,
  descripcion text NOT NULL,
  CONSTRAINT proyecto_pkey PRIMARY KEY (id_proyecto),
  CONSTRAINT fk_proyecto_cliente FOREIGN KEY (rut_cliente) REFERENCES public.cliente(rut)
);
CREATE TABLE public.presupuesto (
  id_presupuesto integer GENERATED ALWAYS AS IDENTITY NOT NULL,
  id_proyecto integer NOT NULL,
  total_mo numeric NOT NULL,
  total_materiales numeric NOT NULL,
  subtotal numeric NOT NULL,
  gastos_generales numeric NOT NULL,
  utilidades numeric NOT NULL,
  subtotal_neto numeric NOT NULL,
  iva numeric NOT NULL,
  total numeric NOT NULL,
  CONSTRAINT presupuesto_pkey PRIMARY KEY (id_presupuesto),
  CONSTRAINT fk_presupuesto_proyecto FOREIGN KEY (id_proyecto) REFERENCES public.proyecto(id_proyecto)
);
CREATE TABLE public.factura_venta (
  nro_documento integer NOT NULL,
  fecha_emision date NOT NULL,
  total_neto numeric NOT NULL,
  iva numeric NOT NULL,
  total numeric NOT NULL,
  estado_pago character varying NOT NULL DEFAULT 'Pendiente'::character varying,
  id_proyecto integer NOT NULL UNIQUE,
  CONSTRAINT factura_venta_pkey PRIMARY KEY (nro_documento),
  CONSTRAINT fk_factura_venta_proyecto FOREIGN KEY (id_proyecto) REFERENCES public.proyecto(id_proyecto)
);
CREATE TABLE public.factura_compra (
  nro_documento integer NOT NULL,
  proveedor character varying,
  rut_proveedor character varying NOT NULL,
  fecha_compra date NOT NULL,
  total_neto numeric NOT NULL,
  iva numeric NOT NULL,
  total numeric NOT NULL,
  id_presupuesto integer,
  estado_pago character varying NOT NULL DEFAULT 'Pendiente'::character varying,
  CONSTRAINT factura_compra_pkey PRIMARY KEY (nro_documento),
  CONSTRAINT fk_factura_compra_proveedor FOREIGN KEY (rut_proveedor) REFERENCES public.proveedor(rut),
  CONSTRAINT fk_factura_compra_presupuesto FOREIGN KEY (id_presupuesto) REFERENCES public.presupuesto(id_presupuesto)
);
CREATE TABLE public.rendicion_gastos (
  id_rendicion integer GENERATED ALWAYS AS IDENTITY NOT NULL,
  mes integer NOT NULL CHECK (mes >= 1 AND mes <= 12),
  anio integer NOT NULL CHECK (anio >= 2000),
  monto_total numeric NOT NULL CHECK (monto_total > 0::numeric),
  CONSTRAINT rendicion_gastos_pkey PRIMARY KEY (id_rendicion)
);
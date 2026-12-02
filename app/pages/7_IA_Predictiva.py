import os
import json
import re
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from prophet import Prophet
from sqlalchemy import create_engine, text
from dotenv import load_dotenv
from openai import OpenAI
from datetime import date
import streamlit as st
import time

load_dotenv()

HORIZONTE_DIAS = 30
MODELOS = [
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemma-4-31b-it:free",
]
MAX_FILAS = 500

SYSTEM_BASE = """Eres el asistente de negocio de SEI Digitals, plataforma de FL Servicios Eléctricos Integrales SpA.
Respondes en español chileno, claro y breve. Los montos son en pesos chilenos (CLP).
Para preguntas del pronóstico usa la sección DATOS: los totales ya vienen calculados, NO sumes tú.
En DATOS puede venir un RESULTADO DE LA CONSULTA con las filas reales de la base que pidió el usuario: muéstralas todas, ordenadas, con el nombre de la tabla, número de documento, fecha y monto cuando corresponda, sin inventar nada. Si el resultado trae 0 filas, di que no hay registros que coincidan. Si el resultado indica que hay más filas de las mostradas, avísalo.
Si lo que piden no está en los datos, dilo tal cual.
Cuando pidan información de un cliente, incluye siempre: sus datos, todos sus proyectos y todas las facturas de venta asociadas a esos proyectos (número de documento, fecha, neto, IVA, total y estado).
Si la pregunta no tiene que ver con el negocio, responde en una frase y vuelve al tema.
Siempre entregar todo ordenado si es posible en una tabla necesariamente para mostrar datos o correos, numeros de teléfono, etc. No inventes datos, solo muestra lo que está en la base de datos.
Cuando pregunten por la carga de trabajo o por el gráfico de proyectos por mes, usa la sección CARGA DE TRABAJO. Explica solo lo que muestran esos números; no inventes horas-hombre, cuadrillas, hitos ni recomendaciones operativas que no estén en los datos.
No des recomendaciones de acciones ni relaciones entre datos que no estén explícitas en la información. Si piden interpretar, explica solo qué muestran los números y sus limitaciones."""


@st.cache_resource
def get_engine():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("No se encontró la variable DATABASE_URL en el entorno.")
    return create_engine(database_url, pool_pre_ping=True)

@st.cache_resource
def get_client():
    return OpenAI(base_url="https://openrouter.ai/api/v1",
                api_key=os.getenv("OPENROUTER_API_KEY"), timeout=30, max_retries=0)


def llamar_modelo(mensajes, max_tokens):
    """Prueba los modelos en orden; si uno falla (429, 5xx, timeout) pasa al siguiente."""
    ultimo = None
    for m in MODELOS:
        try:
            return get_client().chat.completions.create(
                model=m,
                messages=mensajes,
                max_tokens=max_tokens,
                temperature=0,
                extra_body={"reasoning": {"enabled": False}},
            )
        except Exception as e:
            ultimo = e
    raise ultimo

def cargar_historial():
    query = text("""
        SELECT fecha_emision AS ds, total AS y
        FROM factura_venta
        ORDER BY fecha_emision ASC;
    """)
    with get_engine().connect() as connection:
        df = pd.read_sql_query(query, con=connection)

    if df.empty:
        raise ValueError("La tabla 'factura_venta' no contiene registros para entrenar el modelo.")

    df["ds"] = pd.to_datetime(df["ds"], errors="coerce")
    df["y"] = pd.to_numeric(df["y"], errors="coerce")
    df = df.dropna(subset=["ds", "y"])

    if len(df) < 5:
        raise ValueError(f"Se necesitan al menos 5 registros válidos para Prophet. Solo se encontraron {len(df)}.")

    df["ds"] = df["ds"].dt.normalize()
    df = df.groupby("ds", as_index=False)["y"].sum()
    dias = pd.date_range(df["ds"].min(), df["ds"].max(), freq="D")
    df = df.set_index("ds").reindex(dias, fill_value=0).rename_axis("ds").reset_index()

    return df

def cargar_proyectos_mensual():
    query = text("""
        SELECT fecha_inicio AS ds
        FROM proyecto
        WHERE fecha_inicio IS NOT NULL;
    """)
    with get_engine().connect() as connection:
        df = pd.read_sql_query(query, con=connection)

    df["ds"] = pd.to_datetime(df["ds"], errors="coerce")
    df = df.dropna(subset=["ds"])

    if len(df) < 5:
        raise ValueError(f"Se necesitan al menos 5 proyectos con fecha de inicio. Solo se encontraron {len(df)}.")

    return df.set_index("ds").resample("MS").size().reset_index(name="y")


def entrenar_prophet(df):
    dias = (df["ds"].max() - df["ds"].min()).days
    model = Prophet(
        growth="flat" if dias < 60 else "linear",
        yearly_seasonality=False,
        weekly_seasonality=False,
        daily_seasonality=False,
        changepoint_prior_scale=0.01,
        interval_width=0.95,
    )
    model.fit(df)

    future = model.make_future_dataframe(periods=HORIZONTE_DIAS)
    forecast = model.predict(future)

    for c in ("yhat", "yhat_lower", "yhat_upper"):
        forecast[c] = forecast[c].clip(lower=0)

    ultima_fecha_real = df["ds"].max()
    forecast_futuro = forecast[forecast["ds"] > ultima_fecha_real].copy()

    return model, forecast, forecast_futuro

def entrenar_prophet_proyectos(df):
    # df: columnas ds (mes) e y (cantidad de proyectos que empezaron ese mes)
    model = Prophet(
        growth="flat",
        yearly_seasonality=False,
        weekly_seasonality=False,
        daily_seasonality=False,
        interval_width=0.80,
    )
    model.fit(df)

    future = model.make_future_dataframe(periods=3, freq="MS")
    forecast = model.predict(future)

    # una cantidad de proyectos no puede ser negativa
    for c in ("yhat", "yhat_lower", "yhat_upper"):
        forecast[c] = forecast[c].clip(lower=0)

    futuro = forecast[forecast["ds"] > df["ds"].max()].copy()
    return model, forecast, futuro

TABLAS_IA = ["cliente", "proveedor", "proyecto", "presupuesto", "factura_venta", "factura_compra","rendicion_gastos"]


@st.cache_data(ttl=600)
def obtener_esquema():
    q = text("""SELECT table_name, column_name, data_type FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = ANY(:t)
                ORDER BY table_name, ordinal_position""")
    with get_engine().connect() as conn:
        df = pd.read_sql_query(q, conn, params={"t": TABLAS_IA})
    lineas = []
    for tabla, g in df.groupby("table_name"):
        cols = ", ".join(f"{a} {b}" for a, b in zip(g["column_name"], g["data_type"]))
        lineas.append(f"{tabla}({cols})")
    return "\n".join(lineas)


def validar_sql(sql):
    s = sql.strip().rstrip(";").strip()
    if ";" in s or not re.match(r"(?is)^(select|with)\b", s):
        raise ValueError("Solo se permite una consulta de lectura (SELECT).")
    if re.search(r"(?i)\b(insert|update|delete|drop|alter|create|truncate|grant|usuario|sesion)\b", s):
        raise ValueError("La consulta usa palabras no permitidas.")
    return s


def ejecutar_sql(sql):
    s = validar_sql(sql)
    with get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        return pd.read_sql_query(text(f"SELECT * FROM ({s}) q LIMIT {MAX_FILAS + 1}"), conn)


def extraer_sql(texto):
    # toma desde "WITH x AS (" o desde "SELECT", sin cortar las consultas con CTE
    m = re.search(r"(?is)\b(?:with\s+\w+\s+as\s*\(|select\b).*", texto)
    return (m.group(0) if m else texto).replace("```", "").strip()


def generar_sql(prompt, historial, sql_fallido=None, error=None):
    sistema = f"""Eres un generador de SQL para PostgreSQL. Hoy es {date.today():%Y-%m-%d}. Esquema:
{obtener_esquema()}

Reglas:
- Responde SOLO con una consulta de lectura (SELECT o WITH ... SELECT), sin explicación ni ```.
- Une las tablas por sus llaves: proyecto.rut_cliente -> cliente, presupuesto.id_proyecto -> proyecto,
factura_venta.id_proyecto -> proyecto, factura_compra.id_presupuesto -> presupuesto.
- Para buscar por nombre usa ILIKE '%texto%'.
- Fechas: factura_compra.fecha_compra, factura_venta.fecha_emision, proyecto.fecha_inicio.
Para rendicion_gastos revisa el esquema y usa la columna de fecha que corresponda (fecha_*).
- Si el usuario nombra un mes sin año, filtra por EXTRACT(MONTH FROM la_columna_fecha) y deja la fecha completa en el SELECT.
- Para 'pendiente' usa ILIKE '%pend%', para 'pagado' usa ILIKE '%pag%'.
- Para información de un cliente, usa LEFT JOIN entre cliente, proyecto y factura_venta.
- AGRUPACIONES: usa SIEMPRE GROUP BY por posición (GROUP BY 1, 2, 3), nunca por nombre.
Todas las columnas del SELECT que no estén dentro de SUM/COUNT/AVG/MIN/MAX deben ir en el GROUP BY.
- Para resumen de un año o período: UNA sola consulta con UNION ALL entre las tablas,
con las MISMAS columnas en cada parte (origen, mes, cantidad, total) y cada parte con su GROUP BY 1, 2.
NO USES CTEs (WITH) para esto, el UNION ALL directo funciona mejor.
- Nunca uses las tablas usuario ni sesion.
- Si la pregunta es sobre el pronóstico, proyecciones, carga de trabajo, gráfico, o no necesita datos
de la base, responde exactamente: NO_SQL"""

    mensajes = [{"role": "system", "content": sistema}] + historial + [{"role": "user", "content": prompt}]
    if sql_fallido:
        mensajes.append({"role": "assistant", "content": sql_fallido})
        mensajes.append({"role": "user", "content": (
            f"Esa consulta falló con este error de PostgreSQL: {str(error)[:400]}\n"
            "Corrígela y responde solo con el SELECT corregido."
        )})
    resp = llamar_modelo(mensajes, 600)
    return (resp.choices[0].message.content or "").strip()


def construir_contexto(futuro, historial):
    total = futuro["yhat"].sum()
    promedio = futuro["yhat"].mean()
    fila_max = futuro.loc[futuro["yhat"].idxmax()]
    fila_min = futuro.loc[futuro["yhat"].idxmin()]

    diario = "\n".join(
        f"{r.ds:%Y-%m-%d}: ${r.yhat:,.0f} (rango ${r.yhat_lower:,.0f} a ${r.yhat_upper:,.0f})"
        for r in futuro.itertuples()
    )
    mensual = historial.set_index("ds")["y"].resample("MS").sum().tail(6)
    hist = "\n".join(f"{f:%Y-%m}: ${v:,.0f}" for f, v in mensual.items())

    return f"""Pronóstico Prophet para los próximos {HORIZONTE_DIAS} días:
- Total proyectado: ${total:,.0f}
- Promedio diario: ${promedio:,.0f}
- Día más alto: {fila_max.ds:%Y-%m-%d} con ${fila_max.yhat:,.0f}
- Día más bajo: {fila_min.ds:%Y-%m-%d} con ${fila_min.yhat:,.0f}

Detalle día a día:
{diario}

Facturación real de los últimos meses:
{hist}"""

def construir_contexto_proyectos(hist, forecast):
    ultimo = hist["ds"].max()
    futuro = forecast[forecast["ds"] > ultimo]
    prom = hist["y"].mean()
    ult3 = hist["y"].tail(3).mean()
    meses_ult3 = hist["ds"].tail(3)
    rango_ult3 = f"{meses_ult3.iloc[0]:%Y-%m} a {meses_ult3.iloc[-1]:%Y-%m}"

    reales = "\n".join(f"{r.ds:%Y-%m}: {int(r.y)} proyectos" for r in hist.itertuples())
    estimados = "\n".join(
        f"{r.ds:%Y-%m}: aprox. {r.yhat:.1f} proyectos (rango {r.yhat_lower:.1f} a {r.yhat_upper:.1f})"
        for r in futuro.itertuples()
    )
    return f"""CARGA DE TRABAJO (gráfico 'Carga de trabajo estimada': proyectos que empiezan por mes, según fecha de inicio):
- Promedio histórico: {prom:.1f} proyectos por mes
- Promedio de los últimos 3 meses ({rango_ult3}): {ult3:.1f} proyectos por mes

Proyectos reales por mes:
{reales}

Estimado de los próximos 3 meses (tendencia plana, igual al promedio histórico):
{estimados}"""


PALABRAS_PRONOSTICO = ("pronóstico", "pronostico", "proyección", "proyeccion",
                    "predicción", "prediccion", "próximos", "proximos",
                    "carga de trabajo", "gráfico", "grafico")
PALABRAS_BD = ("factura", "cliente", "proveedor", "proyecto", "presupuesto",
            "rendición", "rendicion", "rut", "pendiente", "correo", "teléfono")

def necesita_sql(prompt):
    p = prompt.lower()
    return not (any(k in p for k in PALABRAS_PRONOSTICO) and not any(k in p for k in PALABRAS_BD))


def responder_con_sql(prompt, contexto, historial):
    inicio = time.perf_counter()
    datos = ""
    st.session_state.ultimas_filas = None
    st.session_state.ultima_sql = None
    st.session_state.ultimo_error = None

    try:
        texto = generar_sql(prompt, historial[-4:]) if necesita_sql(prompt) else "NO_SQL"
        if "NO_SQL" in texto[:200].upper():
            datos = ""
        else:
            sql = extraer_sql(texto)
            st.session_state.ultima_sql = sql
            df = None
            ultimo_error = None
            for intento in range(2):
                try:
                    df = ejecutar_sql(sql)
                    break
                except Exception as e:
                    ultimo_error = e
                    if intento < 1:
                        try:
                            texto = generar_sql(prompt, historial[-4:], sql, e)
                            sql = extraer_sql(texto)
                            st.session_state.ultima_sql = sql
                        except Exception:
                            break

            if df is not None:
                hay_mas = len(df) > MAX_FILAS
                df = df.head(MAX_FILAS)
                st.session_state.ultimas_filas = len(df)
                datos = f"RESULTADO DE LA CONSULTA ({len(df)} filas):\n{df.to_csv(index=False)}"
                if hay_mas:
                    datos += f"\n(Hay más filas que las mostradas.)"
            else:
                st.session_state.ultimo_error = str(ultimo_error)
                datos = (
                    f"ERROR DE POSTGRESQL: {ultimo_error}\n"
                    f"SQL INTENTADO:\n{sql}\n\n"
                    "Explica al usuario el error EXACTO y sugiere reformular la pregunta."
                )
    except Exception as e:
        st.session_state.ultimo_error = str(e)
        datos = f"Error generando SQL: {e}"

    # ⬇️ datos PRIMERO (evita truncamiento del final del system prompt)
    contexto_final = (datos + "\n\n" + contexto) if datos else contexto
    respuesta = responder_con_openrouter(prompt, contexto_final, historial)
    st.session_state.ultimo_tiempo = round(time.perf_counter() - inicio, 2)
    return respuesta


def responder_con_openrouter(prompt, contexto, historial):
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        return "Falta OPENROUTER_API_KEY en el .env."


    mensajes = [{"role": "system", "content": f"{SYSTEM_BASE}\n\nDATOS:\n{contexto}"}]
    mensajes += historial                                  # ← sin el prompt actual
    mensajes.append({"role": "user", "content": prompt})   # ← prompt UNA sola vez

    try:
        inicio = time.perf_counter()
        resp = llamar_modelo(mensajes, 2500)
        seg = time.perf_counter() - inicio
        st.session_state.ultimo_tiempo = round(seg, 2)
        eleccion = resp.choices[0]
        if not eleccion.message.content:
            return (
                "El modelo no devolvió texto "
                f"(motivo: {eleccion.finish_reason}). "
                "Intenta con una pregunta más corta o vuelve a intentarlo."
            )
        return eleccion.message.content
    except Exception as e:
        return f"No pude consultar al modelo: {e}"


def responder_con_ia(prompt):
    st.session_state.ultimo_tiempo = None
    futuro = st.session_state.forecast_futuro
    hay_pronostico = (futuro is not None and not futuro.empty and st.session_state.df_hist is not None)

    if not hay_pronostico:
        contexto = ("Aun no se ha generado el pronostico. Si preguntan por proyecciones o ventas "
                    "futuras, pídeles que presionen el botón de Generar Predicción con IA")
    else:
        contexto = construir_contexto(futuro, st.session_state.df_hist)

    if st.session_state.proy_forecast is not None:
        contexto += "\n\n" + construir_contexto_proyectos(
            st.session_state.proy_hist, st.session_state.proy_forecast
        )
    else:
        contexto += "\n\nAún no se ha estimado la carga de trabajo (hay que presionar 'Estimar carga de trabajo')."

    # ⬇️ NUEVO: rescatar el error del turno anterior si el usuario pregunta por él
    err = st.session_state.get("ultimo_error")
    sql_err = st.session_state.get("ultima_sql")
    if err and sql_err:
        contexto += (
            f"\n\nÚLTIMO ERROR DE POSTGRESQL (turno anterior, aún vigente si no se ha resuelto):\n"
            f"{err}\n"
            f"SQL que falló:\n{sql_err}"
        )

    historial_previo = st.session_state.messages[:-1]
    historial = [
        {"role": m["role"], "content": m["content"]}
        for m in historial_previo[-10:]
        if m["role"] in ("user", "assistant")
    ]
    return responder_con_sql(prompt, contexto, historial)


def texto_seguro(texto):
    return (texto or "").replace("$", "\\$")


def graficar_pronostico(model, forecast_completo, df_hist):
    ultima = df_hist["ds"].max()
    fin = forecast_completo["ds"].max()

    fig = model.plot(forecast_completo)
    ax = fig.axes[0]

    ax.axvspan(ultima, fin, color="#FFF4D6", alpha=0.6, zorder=0)
    ax.axvline(ultima, color="#555555", linestyle="--", linewidth=1)
    top = ax.get_ylim()[1]
    ax.set_ylim(bottom=0, top=top)
    ax.text(ultima, top * 0.98, "Último dato real  ", fontsize=9, color="#555", va="top", ha="right")
    ax.text(ultima, top * 0.98, "  Predicción →", fontsize=9, color="#555", va="top", ha="left")

    ax.set_title("Ventas reales y predicción a 30 días", fontsize=14, loc="left")
    ax.set_xlabel("Fecha")
    ax.set_ylabel("Ventas (CLP)")
    return fig

MESES_ES = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]


def graficar_proyectos(hist, forecast):
    ultimo = hist["ds"].max()
    futuro = forecast[forecast["ds"] > ultimo]
    promedio = hist["y"].mean()

    fig, ax = plt.subplots(figsize=(11, 4.8))
    ax.bar(hist["ds"], hist["y"], width=22, color="#1A1D23", label="Proyectos reales")
    ax.bar(futuro["ds"], futuro["yhat"], width=22, color="#E4541C", alpha=0.85,
           hatch="//", edgecolor="white", label="Estimado")
    ax.axhline(promedio, color="#888888", linestyle="--", linewidth=1,
               label=f"Promedio histórico ({promedio:.1f})")

    for f, v in zip(hist["ds"], hist["y"]):
        ax.text(f, v + 0.08, f"{int(v)}", ha="center", fontsize=10, fontweight="bold")
    for f, v in zip(futuro["ds"], futuro["yhat"]):
        etiqueta = f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{int(v)}–{int(v) + 1}"
        ax.text(f, v + 0.08, etiqueta, ha="center", fontsize=10, fontweight="bold", color="#E4541C")

    meses = list(hist["ds"]) + list(futuro["ds"])
    ax.set_xticks(meses)
    ax.set_xticklabels([f"{MESES_ES[d.month - 1]}\n{d.year}" for d in meses], fontsize=9)
    ax.axvline(ultimo + pd.Timedelta(days=15), color="#555555", linestyle=":", linewidth=1)

    ax.set_ylim(0, max(hist["y"].max(), futuro["yhat"].max()) + 1)
    ax.set_title("Proyectos que empiezan por mes", fontsize=14, loc="left")
    ax.set_ylabel("Cantidad de proyectos")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend(loc="upper left")
    return fig

@st.cache_data(ttl=300)
def cargar_carga_proyectos():
    query = text("""
        SELECT DATE_TRUNC('month', fecha_inicio) AS mes, COUNT(*) AS proyectos
        FROM proyecto
        GROUP BY 1
        ORDER BY 1;
    """)
    with get_engine().connect() as conn:
        df = pd.read_sql_query(query, con=conn)
    df["mes"] = pd.to_datetime(df["mes"], utc=True).dt.tz_localize(None)
    return df


def nivel_carga(promedio):
    if promedio <= 3:
        return "Carga baja"
    if promedio <= 6:
        return "Carga moderada"
    return "Carga alta"

# --- INTERFAZ ---
st.title("Módulo de IA Predictiva")
st.markdown("Genera proyecciones financieras basadas en el historial de facturación de Supabase utilizando **Prophet**.")
st.divider()

if "forecast_futuro" not in st.session_state:
    st.session_state.forecast_futuro = None
if "model" not in st.session_state:
    st.session_state.model = None
if "forecast_completo" not in st.session_state:
    st.session_state.forecast_completo = None
if "messages" not in st.session_state:
    st.session_state.messages = []
if "proy_hist" not in st.session_state:
    st.session_state.proy_hist = None
if "proy_forecast" not in st.session_state:
    st.session_state.proy_forecast = None

if st.button("Generar Predicción con IA", type="primary"):
    with st.spinner("Entrenando modelo Prophet y calculando proyección..."):
        try:
            df = cargar_historial()
            model, forecast, forecast_futuro = entrenar_prophet(df)

            st.session_state.df_hist = df
            st.session_state.model = model
            st.session_state.forecast_completo = forecast
            st.session_state.forecast_futuro = forecast_futuro

            st.success("¡Modelo entrenado y proyección generada con éxito!")
        except Exception as e:
            st.error(f"Ocurrió un error al procesar el modelo: {e}")

if st.session_state.forecast_completo is not None:
    fig = graficar_pronostico(
        st.session_state.model,
        st.session_state.forecast_completo,
        st.session_state.df_hist,
    )
    st.pyplot(fig)
    plt.close(fig)
    ultima = st.session_state.df_hist["ds"].max()
    st.caption(f"Datos reales hasta: {ultima:%Y-%m-%d}")
    if (pd.Timestamp.today() - ultima).days > 60:
        st.warning("Los datos reales terminan hace más de 60 días: el pronóstico parte desde esa fecha, no desde hoy.")


# --- NUEVO: carga de trabajo (proyectos por mes) ---
st.divider()
st.subheader("Carga de trabajo estimada")
st.markdown("Estima cuántos proyectos empezarán en los próximos 3 meses, según la cantidad de proyectos de cada mes.")

if st.button("Estimar carga de trabajo", type="primary"):
    with st.spinner("Calculando proyectos por mes..."):
        try:
            df_proy = cargar_proyectos_mensual()
            _, fc_proy, _ = entrenar_prophet_proyectos(df_proy)
            st.session_state.proy_hist = df_proy
            st.session_state.proy_forecast = fc_proy
        except Exception as e:
            st.error(f"Ocurrió un error al estimar la carga de trabajo: {e}")

if st.session_state.proy_forecast is not None:
    fig_proy = graficar_proyectos(st.session_state.proy_hist, st.session_state.proy_forecast)
    st.pyplot(fig_proy)
    plt.close(fig_proy)

    h = st.session_state.proy_hist
    fc = st.session_state.proy_forecast
    prom = h["y"].mean()
    ult3 = h["y"].tail(3).mean()
    est = fc[fc["ds"] > h["ds"].max()]["yhat"].mean()

    c1, c2, c3 = st.columns(3)
    c1.metric("Promedio histórico", f"{prom:.1f} / mes")
    c2.metric("Últimos 3 meses", f"{ult3:.1f} / mes", delta=f"{ult3 - prom:+.1f} vs promedio")
    c3.metric("Estimado próximos 3 meses", f"{est:.1f} / mes")

    # niveles de carga según la historia mensual (divide los meses en tres grupos)
    limite_bajo = h["y"].quantile(1 / 3)
    limite_alto = h["y"].quantile(2 / 3)

    def nivel_carga(valor):
        if valor <= limite_bajo:
            return "Baja"
        if valor <= limite_alto:
            return "Moderada"
        return "Alta"

    st.info(f"Carga de trabajo estimada: **{nivel_carga(est)}**")

st.divider()
st.subheader("Asistente IA - Consultas sobre el Pronostico")

for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(texto_seguro(message["content"]))
        if message["role"] == "assistant":
            with st.expander("🛠 Ver SQL ejecutada y error"):
                st.code(message.get("sql") or "(no se generó SQL en este turno)", language="sql")
                if message.get("error"):
                    st.error(message["error"])
                else:
                    st.success("Sin error en este turno.")

if prompt := st.chat_input("Ej: ¿Cómo se ve el flujo de ventas en los próximos 5 días?"):
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Pensando..."):
            respuesta = responder_con_ia(prompt)
        st.markdown(texto_seguro(respuesta))
        t = st.session_state.get("ultimo_tiempo")
        if t is not None:
            filas = st.session_state.get("ultimas_filas")
            extra = f" · Filas consultadas: {filas}" if filas is not None else ""
            st.caption(f"Tiempo de respuesta: {t} seg{extra}")

    st.session_state.messages.append({
        "role": "assistant",
        "content": respuesta,
        "sql": st.session_state.get("ultima_sql"),
        "error": st.session_state.get("ultimo_error"),
    })
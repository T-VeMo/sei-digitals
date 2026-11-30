import os
import json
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

SYSTEM_BASE = """Eres el asistente de negocio de SEI Digitals, plataforma de FL Servicios Eléctricos Integrales SpA.
Respondes en español chileno, claro y breve. Los montos son en pesos chilenos (CLP).
Para preguntas del pronóstico usa la sección DATOS: los totales ya vienen calculados, NO sumes tú.
# AQUÍ VA (NUEVO): la siguiente línea
En DATOS está el contenido de las tablas tal cual. Cuando pidan facturas u otros registros, muéstralos con el nombre de la tabla, número de documento, fecha y monto, sin inventar nada.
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


@st.cache_data(ttl=60)
def leer_tablas(limite=100):
    bloques = []
    with get_engine().connect() as conn:
        for tabla in TABLAS_IA:
            try:
                df = pd.read_sql_query(text(f"SELECT * FROM {tabla} LIMIT :n"), con=conn, params={"n": limite})
                bloques.append(f"TABLA {tabla} ({len(df)} filas):\n" + df.to_csv(index=False))
            except Exception as e:
                bloques.append(f"TABLA {tabla}: no se pudo leer ({e})")
    return "\n".join(bloques)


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

def responder_con_openrouter(prompt, contexto, historial):
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        return "Falta OPENROUTER_API_KEY en el .env."

    client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=api_key)

    mensajes = [{"role": "system", "content": f"{SYSTEM_BASE}\n\nDATOS:\n{contexto}"}]
    mensajes += historial
    mensajes.append({"role": "user", "content": prompt})

    try:
        inicio = time.perf_counter()
        resp = client.chat.completions.create(
            model="nvidia/nemotron-3-ultra-550b-a55b:free",
            messages=mensajes,
            max_tokens=5000,
            temperature=0,
        )
        seg = time.perf_counter() - inicio
        st.session_state.ultimo_tiempo = round(seg, 2)
        eleccion = resp.choices[0]
        if not eleccion.message.content:
            return (
                "El modelo no delvolvió texto "
                f"(Motivo: {eleccion.finish_reason}). "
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
        contexto = (
            "Aun no se ha generado el pronostico. Si preguntan por proyecciones o ventas "
            "futuras, pídeles que presionen el botón de Generar Predicción con IA"
        )
    else:
        contexto = construir_contexto(futuro, st.session_state.df_hist)

    if st.session_state.proy_forecast is not None:
        contexto += "\n\n" + construir_contexto_proyectos(st.session_state.proy_hist, st.session_state.proy_forecast)
    else:
        contexto += "\n\nAún no se ha estimado la carga de trabajo (hay que presionar el botón 'Estimar carga de trabajo')."

    contexto += "\n\nCONTENIDO DE LA BASE DE DATOS (tal cual):\n" + leer_tablas()

    historial = [
        {"role": m["role"], "content": m["content"]}
        for m in st.session_state.messages[-10:]
        if m["role"] in ("user", "assistant")
    ]
    return responder_con_openrouter(prompt, contexto, historial)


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

if st.button("🚀 Generar Predicción con IA", type="primary"):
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

if st.button("Estimar carga de trabajo"):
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

    if ult3 > prom * 1.15:
        st.success("Los últimos meses tuvieron más proyectos que el promedio: hay harta pega.")
    elif ult3 < prom * 0.85:
        st.warning("Los últimos meses tuvieron menos proyectos que el promedio: la carga está baja.")
    else:
        st.info("La carga de trabajo se mantiene en torno al promedio.")

st.divider()
st.subheader("Asistente IA - Consultas sobre el Pronostico")

for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(texto_seguro(message["content"]))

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
            st.caption(f"Tiempo de respuesta: {t} seg")

    st.session_state.messages.append({"role": "assistant", "content": respuesta})
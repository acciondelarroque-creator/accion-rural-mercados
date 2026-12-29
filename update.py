import json
import os
import re
import unicodedata
from datetime import datetime, timezone
import time
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

LOCAL_URL = "https://www.bcr.com.ar/es/mercados/mercado-de-granos/cotizaciones/cotizaciones-locales-0"
CHICAGO_URL = "https://www.bcr.com.ar/es/mercados/mercado-de-granos/cotizaciones/cotizaciones-internacionales-1"
STATE_FILE = "previous.json"
OUTPUT_FILE = "data.json"


def normalizar(texto):
    texto = unicodedata.normalize("NFD", texto)
    return "".join(c for c in texto if unicodedata.category(c) != "Mn").lower().strip()


def limpiar_numero(valor):
    if not valor:
        return None
    valor = valor.strip()
    if "S/C" in valor.upper():
        return None
    valor = valor.replace("US$", "").replace("$", "").replace(" ", "")
    valor = valor.replace(".", "").replace(",", ".")
    try:
        return float(valor)
    except ValueError:
        return None


def url_sin_cache(url):
    separador = "&" if "?" in url else "?"
    return f"{url}{separador}accionrural_cache={int(time.time())}"


def obtener_con_reintentos(url, headers, intentos=3):
    ultimo = None
    for intento in range(1, intentos + 1):
        try:
            respuesta = requests.get(url_sin_cache(url), headers=headers, timeout=30)
            respuesta.raise_for_status()
            return respuesta
        except requests.RequestException as exc:
            ultimo = exc
            if intento < intentos:
                time.sleep(4)
    raise ultimo


def cargar_json(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as archivo:
            return json.load(archivo)
    except (OSError, json.JSONDecodeError):
        return {}


def calcular_variaciones(actual, anterior):
    resultado = {}
    for clave, valor in actual.items():
        previo = anterior.get(clave)
        if valor is None or previo is None or previo == 0:
            resultado[clave] = None
        else:
            resultado[clave] = round((valor - previo) / previo * 100, 2)
    return resultado


def obtener_precios(soup):
    # La página de BCR contiene una tabla histórica con varias fechas.
    # Identificamos la columna más reciente en vez de asumir una posición fija.
    tabla = None
    fechas = []
    for table in soup.find_all("table"):
        texto = normalizar(table.get_text(" ", strip=True))
        if "soja" in texto and "trigo" in texto and "maiz" in texto:
            candidatos = re.findall(r"\d{2}/\d{2}/\d{4}", table.get_text(" ", strip=True))
            if candidatos:
                tabla = table
                fechas = sorted(set(candidatos), key=lambda f: datetime.strptime(f, "%d/%m/%Y"), reverse=True)
                break
    if tabla is None or not fechas:
        raise RuntimeError("No se encontró en BCR la tabla histórica de precios de pizarra")
    fecha = fechas[0]
    fila_fechas = None
    indice_fecha = None
    for fila in tabla.find_all("tr"):
        textos = [c.get_text(" ", strip=True) for c in fila.find_all(["th", "td"])]
        for i, texto in enumerate(textos):
            if re.fullmatch(r"\d{2}/\d{2}/\d{4}", texto) and texto == fecha:
                fila_fechas, indice_fecha = textos, i
                break
        if indice_fecha is not None:
            break
    if indice_fecha is None:
        raise RuntimeError("No se pudo identificar la columna de la fecha más reciente de BCR")
    nombres = {"soja":"soja", "sorgo":"sorgo", "girasol":"girasol", "trigo":"trigo", "maiz":"maiz"}
    valores = {}
    for fila in tabla.find_all("tr"):
        textos = [c.get_text(" ", strip=True) for c in fila.find_all(["th", "td"])]
        if len(textos) <= indice_fecha:
            continue
        producto = normalizar(textos[0])
        clave = next((v for k, v in nombres.items() if producto == k or producto.startswith(k + " ")), None)
        if clave:
            valores[clave] = limpiar_numero(textos[indice_fecha])
    requeridos = ["soja", "maiz", "trigo", "girasol", "sorgo"]
    if not any(valores.get(k) is not None for k in requeridos):
        raise RuntimeError("La BCR no devolvió precios reconocibles para la fecha " + fecha)
    return fecha, {k: valores.get(k) for k in requeridos}

def obtener_chicago(soup):
    tabla = None
    for table in soup.find_all("table"):
        texto = normalizar(table.get_text(" ", strip=True))
        if "trigo chicago" in texto and "maiz chicago" in texto and "soja chicago" in texto:
            tabla = table
            break
    if tabla is None:
        raise RuntimeError("No se encontró la tabla Chicago/Kansas de la BCR")

    texto_tabla = tabla.get_text(" ", strip=True)
    fechas = re.findall(r"\d{2}/\d{2}/\d{4}", soup.get_text(" ", strip=True))
    fecha = max(fechas, key=lambda f: datetime.strptime(f, "%d/%m/%Y")) if fechas else None

    # Posiciones de referencia acordadas para la marquesina.
    referencias_fijas = {
        "soja": "Ene-27",
        "maiz": "Mar-27",
        "trigo": "Mar-27",
    }

    filas = {}
    for fila in tabla.find_all("tr"):
        celdas = fila.find_all(["th", "td"])
        textos = [c.get_text(" ", strip=True) for c in celdas]
        if not textos:
            continue
        posicion = textos[0]
        if not re.match(r"^[A-Z][a-z]{2}-\d{2}$", posicion):
            continue
        numeros = [limpiar_numero(t) for t in textos[1:]]
        numeros = [n for n in numeros if n is not None]
        filas[posicion] = numeros

    referencias = {}
    for producto, etiqueta in referencias_fijas.items():
        numeros = filas.get(etiqueta, [])
        precio = None
        variacion = None

        if etiqueta == "Ene-27" and producto == "soja":
            # Nov-26: solo aparece la cotización de Soja.
            if len(numeros) >= 2:
                precio, variacion = numeros[0], numeros[1]

        elif etiqueta == "Dic-26":
            # En Dic-26, BCR presenta en este orden:
            # Trigo Chicago/1: 274,48 / 4,87
            # Trigo Chicago/2: 300,94 / 6,43
            # Maíz Chicago/3: 210,03 / -1,57
            # Para la marquesina usamos Trigo Chicago/2 y Maíz Chicago/3.
            if len(numeros) >= 6:
                pares = {
                    "trigo": (numeros[2], numeros[3]),
                    "maiz": (numeros[4], numeros[5]),
                }
                precio, variacion = pares[producto]

        elif etiqueta == "Mar-27":
            # En Mar-27, BCR presenta: Trigo Chicago/1, Trigo Chicago/2,
            # Maíz Chicago/3, Soja Chicago/4 y sus variaciones.
            # La marquesina usa Trigo Chicago/2 y Maíz Chicago/3.
            if len(numeros) >= 6:
                pares = {
                    "trigo": (numeros[2], numeros[3]),
                    "maiz": (numeros[4], numeros[5]),
                }
                precio, variacion = pares[producto]

        referencias[producto] = {"contract": etiqueta, "value": precio, "change": variacion}

    faltantes = [k for k, v in referencias.items() if v["value"] is None]
    if faltantes:
        raise RuntimeError("No se pudieron obtener las posiciones Chicago de referencia: " + ", ".join(faltantes))

    return fecha, referencias


def main():
    headers = {"User-Agent": "Mozilla/5.0 (compatible; AccionRuralBot/1.0)"}

    local_response = obtener_con_reintentos(LOCAL_URL, headers)
    local_response.raise_for_status()
    fecha_local, valores = obtener_precios(BeautifulSoup(local_response.text, "html.parser"))

    # Chicago se procesa de forma independiente: un fallo en la tabla internacional
    # no debe impedir guardar una pizarra local nueva y verificada.
    chicago_error = None
    try:
        chicago_response = obtener_con_reintentos(CHICAGO_URL, headers)
        chicago_response.raise_for_status()
        fecha_chicago, chicago = obtener_chicago(BeautifulSoup(chicago_response.text, "html.parser"))
    except Exception as exc:
        chicago_error = str(exc)
        fecha_chicago, chicago = None, None
        print(f"Advertencia: no se actualiza Chicago en esta ejecución: {chicago_error}")

    ahora_ar = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))

    # Cargar el estado guardado antes de validar fechas. Si BCR todavía no
    # publicó una pizarra nueva, el workflow no debe fallar ni retroceder
    # los precios locales; Chicago puede actualizarse de forma independiente.
    anterior_estado = cargar_json(STATE_FILE)
    anterior = anterior_estado.get("values", {})
    fecha_anterior = anterior_estado.get("date")
    datos = cargar_json(OUTPUT_FILE)
    fecha_guardada = datos.get("date")
    fecha_local_dt = datetime.strptime(fecha_local, "%d/%m/%Y").date()

    if fecha_guardada:
        fecha_guardada_dt = datetime.strptime(fecha_guardada, "%d/%m/%Y").date()
        if fecha_local_dt < fecha_guardada_dt:
            print(
                f"BCR devuelve una pizarra anterior ({fecha_local}); "
                f"se conserva la última fecha guardada ({fecha_guardada})."
            )
            fecha_local = fecha_guardada
            valores = datos.get("values", anterior)
            fecha_local_dt = fecha_guardada_dt

    hoy = ahora_ar.date()
    if hoy.weekday() < 5 and ahora_ar.hour >= 11:
        fecha_minima = hoy.replace(day=hoy.day - 1)
        while fecha_minima.weekday() >= 5:
            fecha_minima = fecha_minima.replace(day=fecha_minima.day - 1)
        if fecha_local_dt < fecha_minima:
            print(
                f"BCR todavía no publica una pizarra para {fecha_minima.strftime('%d/%m/%Y')}; "
                f"se conserva la última disponible ({fecha_local}) y continúa la actualización internacional."
            )

    if not datos:
        datos = {}
    if not datos.get("date") or fecha_local_dt >= datetime.strptime(datos["date"], "%d/%m/%Y").date():
        if fecha_local != fecha_anterior:
            cambios_locales = calcular_variaciones(valores, anterior)
        else:
            cambios_locales = datos.get("changes", calcular_variaciones(valores, anterior))
        datos.update({
            "source": "Bolsa de Comercio de Rosario - Cámara Arbitral de Cereales",
            "url": LOCAL_URL,
            "date": fecha_local,
            "values": valores,
            "changes": cambios_locales
        })

    if chicago is not None:
        datos["chicago"] = {
            "source": "BCR - Chicago/Kansas (CME Group)",
            "url": CHICAGO_URL,
            "date": fecha_chicago,
            "values": {k: v["value"] for k, v in chicago.items()},
            "changes": {k: v["change"] for k, v in chicago.items()},
            "contracts": {k: v["contract"] for k, v in chicago.items()}
        }


    anterior_salida = cargar_json(OUTPUT_FILE)
    datos_sin_fecha_actualizacion = dict(datos)
    anterior_sin_fecha_actualizacion = dict(anterior_salida)
    anterior_sin_fecha_actualizacion.pop("updated", None)
    if datos_sin_fecha_actualizacion == anterior_sin_fecha_actualizacion:
        datos["updated"] = anterior_salida.get("updated", datetime.now(timezone.utc).isoformat())
        print("Sin cambios en los datos BCR; no se fuerza un commit.")
        return
    datos["updated"] = datetime.now(timezone.utc).isoformat()

    with open(OUTPUT_FILE, "w", encoding="utf-8") as archivo:
        json.dump(datos, archivo, ensure_ascii=False, indent=2)

    if fecha_local != fecha_anterior:
        with open(STATE_FILE, "w", encoding="utf-8") as archivo:
            json.dump({"values": valores, "date": fecha_local}, archivo, ensure_ascii=False, indent=2)

    print(json.dumps(datos, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

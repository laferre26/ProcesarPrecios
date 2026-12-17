import argparse
import configparser
import csv
import html
import io
import logging
import re
import sys
import time
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import NamedTuple

CONFIG = Path.home() / ".config" / "pricelabs-sftp" / "config.ini"
ALERTA = CONFIG.with_name("alerta_enviada")  


class Tipo(NamedTuple):
    nombre: str      
    prefijo: str     
    salida: str     
    referencia: str  
    asunto: str      

    @property
    def patron(self):
        return re.compile(rf"^{re.escape(self.prefijo)}.*\.csv$")


TIPOS = (
    Tipo("Recomendador", "Recomendador_La Ferre", "LFActualiza", "Pricelabs",
         "Lista de Precios Actualizada"),
    Tipo("Herramienta", "Herramienta_La Ferre", "LFHerramienta", "Pricelabs Herramienta",
         "Lista de Precios Actualizada - Herramienta"),
)

VARIACION_MAXIMA = 60  
VENTANA_HORAS = 48

EMPRESA = "FERRE"
USUARIO_INTELISIS = "PLABS000" 

log = logging.getLogger("pricelabs")


def nombre_salida(nombre, tipo=TIPOS[0]):
    return nombre.replace(tipo.prefijo, tipo.salida, 1)


def leer_remoto(sftp, ruta):
    try:
        with sftp.open(ruta, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def decodificar(contenido):
    for codificacion in ("utf-8-sig", "cp1252"):
        try:
            return contenido.decode(codificacion)
        except UnicodeDecodeError:
            pass
    return contenido.decode("latin-1")


def sql_texto(valor):
    return "'" + valor.strip().replace("'", "''") + "'"


MILES = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$")


def leer_precio(texto):
    texto = texto.strip()
    if MILES.match(texto):
        texto = texto.replace(",", "")
    return Decimal(texto)


def leer_filas(texto_csv):
    filas = {}
    for num, fila in enumerate(csv.DictReader(io.StringIO(texto_csv)), start=2):
        try:
            codigo = fila["Cod_articulo"].strip()
            lista = fila["Lista_base"].strip()
            precio = leer_precio(fila["Precio"])
        except (KeyError, AttributeError, InvalidOperation):
            log.warning("Fila %d inválida, se omite: %s", num, fila)
            continue
        filas[(codigo, lista)] = (codigo, precio, lista)
    return list(filas.values())


def generar_inserts(filas):
    lineas = [
        f"INSERT into LFActualiza Select {sql_texto(codigo)},{precio},{sql_texto(lista)}"
        for codigo, precio, lista in filas
    ]
    return "\n".join(lineas) + "\n"


def armar_lote(filas, archivo, guardar=True, referencia="Pricelabs"):
    valores = [f"({sql_texto(codigo)},{precio},{sql_texto(lista)})" for codigo, precio, lista in filas]
    inserts = "\n".join(
        "INSERT INTO @nuevos (SKU, precio, list) VALUES\n" + ",\n".join(valores[i:i + 1000]) + ";"
        for i in range(0, len(valores), 1000)
    )
    return f"""SET XACT_ABORT ON;
SET NOCOUNT ON;
BEGIN TRAN;
DECLARE @nuevos TABLE (SKU varchar(20), precio float, list varchar(50));
{inserts}
DELETE a FROM LaFerre.dbo.LFActualiza a JOIN @nuevos n ON a.SKU = n.SKU AND a.list = n.list;
INSERT INTO LaFerre.dbo.LFActualiza (SKU, precio, list) SELECT SKU, precio, list FROM @nuevos;

DECLARE @res TABLE (SKU varchar(20), list varchar(50), ListaId int, Lista varchar(20),
                    anterior money, nuevo money, estado varchar(20));
INSERT INTO @res
SELECT f.SKU, f.list, lp.ID, lp.Lista, ld.Precio, CAST(f.precio AS money),
       CASE WHEN lp.Lista IS NULL THEN 'Lista no existe'
            WHEN a.Articulo IS NULL THEN 'Artículo no existe'
            WHEN a.Estatus <> 'Alta' THEN 'Artículo no activo'
            WHEN ld.Articulo IS NULL THEN 'Nuevo'
            WHEN ROUND(ld.Precio, 2) = ROUND(CAST(f.precio AS money), 2) THEN 'Sin cambio'
            WHEN ISNULL(ld.Precio, 0) = 0
                 OR ABS(f.precio - ld.Precio) * 100.0 / ld.Precio > {VARIACION_MAXIMA} THEN 'Fuera de rango'
            ELSE 'Actualizado' END
FROM LaFerre.dbo.LFActualiza f
JOIN @nuevos n ON n.SKU = f.SKU AND n.list = f.list
LEFT JOIN LaFerre.dbo.ListaPrecios lp ON lp.Lista = f.list AND lp.Moneda = 'Pesos'
LEFT JOIN LaFerre.dbo.Art a ON a.Articulo = f.SKU
LEFT JOIN LaFerre.dbo.ListaPreciosD ld ON ld.Lista = lp.Lista AND ld.Moneda = 'Pesos' AND ld.Articulo = f.SKU;

DECLARE @fecha datetime = GETDATE();
-- Las altas se hacen aquí; el movimiento de Intelisis las registra y aplica el mismo precio
INSERT INTO LaFerre.dbo.ListaPreciosD (Lista, Moneda, Articulo, Precio, PrecioMinimo)
SELECT Lista, 'Pesos', SKU, nuevo, nuevo * 0.96 FROM @res WHERE estado = 'Nuevo';

-- Movimiento "Precios" en PC/PCD con todas las listas; al afectarlo Intelisis aplica los precios
-- en ListaPreciosD (PrecioMinimo no lo toca) y queda CONCLUIDO con su folio, como los manuales
DECLARE @ID int, @Ok int, @OkRef varchar(255), @MovID varchar(20), @msg nvarchar(2048);
IF EXISTS (SELECT 1 FROM @res WHERE estado IN ('Actualizado', 'Nuevo'))
BEGIN
    INSERT INTO LaFerre.dbo.PC (Empresa, Mov, FechaEmision, Moneda, TipoCambio, Estatus, Observaciones, Referencia,
                                ListaModificar, Usuario, UltimoCambio, Sucursal, SucursalOrigen, Parcial)
    VALUES ('{EMPRESA}', 'Precios', CONVERT(date, @fecha), 'Pesos', 1, 'SINAFECTAR', LEFT({sql_texto("Pricelabs: " + archivo)}, 100),
            LEFT({sql_texto(referencia)}, 50), '(Precio Lista)', '{USUARIO_INTELISIS}', @fecha, 0, 0, 1);
    SET @ID = SCOPE_IDENTITY();
    INSERT INTO LaFerre.dbo.PCD (ID, Renglon, Articulo, Nuevo, Anterior, Sucursal, SucursalOrigen, ListaModificar)
    SELECT @ID, 2048.0 * ROW_NUMBER() OVER (ORDER BY Lista, SKU), SKU, nuevo, anterior, 0, 0, Lista
    FROM @res WHERE estado IN ('Actualizado', 'Nuevo');

    EXEC LaFerre.dbo.spAfectar 'PC', @ID, 'AFECTAR', 'Todo', NULL, '{USUARIO_INTELISIS}',
         @EnSilencio = 1, @Ok = @Ok OUTPUT, @OkRef = @OkRef OUTPUT;
    SELECT @MovID = MovID FROM LaFerre.dbo.PC WHERE ID = @ID AND Estatus = 'CONCLUIDO';
    IF @Ok IS NOT NULL OR @MovID IS NULL
    BEGIN
        SET @msg = CONCAT('Intelisis no concluyó el movimiento Precios. Ok=', @Ok, ' ',
                          (SELECT TOP 1 Descripcion FROM LaFerre.dbo.MensajeLista WHERE Mensaje = @Ok), ' ', @OkRef);
        THROW 50001, @msg, 1;  -- con XACT_ABORT se deshace todo el lote
    END
END

-- Los que no se aplicaron por variación quedan en otro movimiento "Precios" SIN AFECTAR,
-- para que el equipo de Precios los revise y los afecte desde Intelisis si están bien
DECLARE @IDPendiente int;
IF EXISTS (SELECT 1 FROM @res WHERE estado = 'Fuera de rango')
BEGIN
    INSERT INTO LaFerre.dbo.PC (Empresa, Mov, FechaEmision, Moneda, TipoCambio, Estatus, Observaciones, Referencia,
                                ListaModificar, Usuario, UltimoCambio, Sucursal, SucursalOrigen, Parcial)
    VALUES ('{EMPRESA}', 'Precios', CONVERT(date, @fecha), 'Pesos', 1, 'SINAFECTAR',
            LEFT({sql_texto("Pricelabs por revisar: " + archivo)}, 100),
            LEFT({sql_texto(referencia + " por revisar")}, 50), '(Precio Lista)', '{USUARIO_INTELISIS}', @fecha, 0, 0, 1);
    SET @IDPendiente = SCOPE_IDENTITY();
    INSERT INTO LaFerre.dbo.PCD (ID, Renglon, Articulo, Nuevo, Anterior, Sucursal, SucursalOrigen, ListaModificar)
    SELECT @IDPendiente, 2048.0 * ROW_NUMBER() OVER (ORDER BY Lista, SKU), SKU, nuevo, anterior, 0, 0, Lista
    FROM @res WHERE estado = 'Fuera de rango';
END

INSERT INTO LaFerre.dbo.ArtPrecioHist (Articulo, Numero, Fecha, PrecioAnterior, PrecioActual)
SELECT SKU, ListaId, @fecha, ISNULL(anterior, 0), nuevo FROM @res WHERE estado IN ('Actualizado', 'Nuevo')
UNION ALL
SELECT SKU, 9000 + ListaId, @fecha, 0, nuevo * 0.96 FROM @res WHERE estado = 'Nuevo';
{"COMMIT" if guardar else "ROLLBACK"};

SELECT SKU, list, anterior, nuevo, estado, @MovID movid, @IDPendiente pendiente FROM @res ORDER BY estado, SKU, list;
"""


def aplicar_en_bd(cfg, filas, archivo, guardar=True, referencia="Pricelabs"):
    import json
    import urllib.request

    peticion = urllib.request.Request(
        cfg["url"].rstrip("/") + "/execute",
        data=json.dumps({"query": armar_lote(filas, archivo, guardar, referencia)}).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-bridge-token": cfg["token"]},
        method="POST",
    )
    try:
        with urllib.request.urlopen(peticion, timeout=600) as r:
            respuesta = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"bridge-api respondió {e.code}: {e.read().decode(errors='replace')}")
    resultado = respuesta["recordset"]
    if len(resultado) != len(filas):
        raise RuntimeError(f"Se esperaban {len(filas)} renglones y el bridge devolvió {len(resultado)}")
    return resultado


def folio(resultado):
    return next((r["movid"] for r in resultado if r.get("movid")), None)


def pendiente(resultado):
    return next((r["pendiente"] for r in resultado if r.get("pendiente")), None)


def resumen(resultado):
    return ", ".join(f"{estado}: {n}" for estado, n in sorted(Counter(r["estado"] for r in resultado).items()))


def armar_correo(archivo, resultado, titulo="Lista de Precios Actualizada"):
    conteo = Counter(r["estado"] for r in resultado)
    aplicados = [r for r in resultado if r["estado"] in ("Actualizado", "Nuevo")]
    revisar = [r for r in resultado if r["estado"] not in ("Actualizado", "Nuevo", "Sin cambio")]

    def precio(valor):
        return "" if valor is None else f"${valor:,.2f}"

    def tabla(renglones):
        cuerpo = "".join(
            f"<tr><td>{html.escape(r['SKU'])}</td><td>{html.escape(r['list'])}</td>"
            f"<td align='right'>{precio(r['anterior'])}</td><td align='right'>{precio(r['nuevo'])}</td>"
            f"<td>{html.escape(r['estado'])}</td></tr>"
            for r in renglones
        )
        return ("<table border='1' cellpadding='4' cellspacing='0' style='border-collapse:collapse'>"
                "<tr style='background:#f3f4f6'><th>Artículo</th><th>Lista</th><th>Precio anterior</th>"
                f"<th>Precio nuevo</th><th>Estado</th></tr>{cuerpo}</table>")

    partes = [
        "<html><body style='font-family:Arial,sans-serif;color:#333'>",
        f"<h2>{html.escape(titulo)}</h2>",
        f"<p>Se aplicó el archivo <strong>{html.escape(archivo)}</strong> de Pricelabs.</p>",
        (f"<p>Movimiento en Intelisis: <strong>Precios {html.escape(folio(resultado))}</strong> "
         f"({USUARIO_INTELISIS}).</p>" if folio(resultado) else ""),
        "<ul>",
        f"<li>Precios actualizados: <strong>{conteo['Actualizado']}</strong></li>",
        f"<li>Altas en lista: <strong>{conteo['Nuevo']}</strong></li>",
        f"<li>Sin cambio: {conteo['Sin cambio']}</li>",
        f"<li>No aplicados (revisar): <strong>{len(revisar)}</strong></li>",
        "</ul>",
    ]
    if revisar:
        partes += [f"<h3>No aplicados</h3><p>Variación mayor a ±{VARIACION_MAXIMA}% o lista/artículo inexistente.</p>"]
        if pendiente(resultado):
            partes.append(
                f"<p>Los <strong>{conteo['Fuera de rango']}</strong> fuera de rango quedaron en un movimiento "
                f"<strong>Precios sin afectar</strong> (ID {pendiente(resultado)}, usuario {USUARIO_INTELISIS}) "
                "para que Precios los revise en Intelisis y lo afecte si están correctos. "
                "Los de lista o artículo inexistente no se pueden afectar.</p>")
        partes.append(tabla(revisar))
    if aplicados:
        partes += ["<h3>Precios aplicados</h3>", tabla(aplicados)]
    partes.append("</body></html>")
    return "".join(partes)


def enviar_correo(cfg, asunto, cuerpo_html, para=None):
    import smtplib
    from email.message import EmailMessage

    para = [d.strip() for d in (para or cfg["para"]).split(",") if d.strip()]
    mensaje = EmailMessage()
    mensaje["Subject"] = asunto
    mensaje["From"] = cfg.get("remitente") or cfg["user"]
    mensaje["To"] = ", ".join(para)
    mensaje.set_content(f"{asunto}. Abre este correo en un cliente que muestre HTML.")
    mensaje.add_alternative(cuerpo_html, subtype="html")

    with smtplib.SMTP(cfg.get("host", "smtp.office365.com"), cfg.getint("port", 587), timeout=60) as smtp:
        smtp.starttls()
        # Se aceptan comillas alrededor, como vienen en el .env de la intranet
        smtp.login(cfg["user"].strip("\"'"), cfg["password"].strip("\"'"))
        smtp.send_message(mensaje)


def cargar_config():
    cfg = configparser.ConfigParser(interpolation=None)
    if not cfg.read(CONFIG):
        sys.exit(f"Falta el archivo de configuración: {CONFIG}")
    for seccion in ("sftp", "bridge", "correo"):
        if not cfg.has_section(seccion):
            sys.exit(f"Falta la sección [{seccion}] en {CONFIG}")
    return cfg


def conectar(cfg):
    import paramiko

    host, port, user = cfg["host"], cfg.getint("port", 22), cfg["user"]
    password = cfg.get("password") or None
    key_file = cfg.get("key_file") or None

    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())

    if key_file:
        client.connect(host, port=port, username=user,
                       key_filename=str(Path(key_file).expanduser()), timeout=30)
        return client
    import socket

    sock = socket.create_connection((host, port), timeout=30)
    transport = paramiko.Transport(sock)
    transport.start_client(timeout=30)
    remota = transport.get_remote_server_key()
    conocida = paramiko.HostKeys(str(Path.home() / ".ssh" / "known_hosts")).lookup(host)
    if not conocida or conocida.get(remota.get_name()) != remota:
        transport.close()
        raise paramiko.SSHException(f"Llave del servidor {host} desconocida o distinta")
    transport.auth_interactive(user, lambda titulo, instr, preguntas: [password] * len(preguntas))
    client._transport = transport
    return client


def pendientes(sftp, config, tipo, archivos, forzar=False):
    """Archivos del tipo de las últimas VENTANA_HORAS, del más viejo al más nuevo; con --forzar solo el más reciente."""
    candidatos = sorted((a for a in archivos if tipo.patron.match(a.filename)), key=lambda a: a.st_mtime)
    if forzar:
        return [a.filename for a in candidatos[-1:]]
    limite = time.time() - VENTANA_HORAS * 3600
    return [a.filename for a in candidatos if a.st_mtime >= limite]


def procesar_archivo(sftp, config, tipo, archivo, forzar=False, simular=False, vistos=None):
    origen = config["sftp"]["origen"].rstrip("/")
    destino = config["sftp"]["destino"].rstrip("/")
    salida = f"{destino}/{nombre_salida(archivo, tipo)}"

    filas = leer_filas(decodificar(leer_remoto(sftp, f"{origen}/{archivo}")))
    resultado_inserts = generar_inserts(filas)

    if vistos is None:
        vistos = {}
    if not forzar and resultado_inserts in vistos:
        log.info("[%s] %s es igual a %s, se omite", tipo.nombre, archivo, vistos[resultado_inserts])
        return None
    if not forzar and leer_remoto(sftp, salida) == resultado_inserts.encode("utf-8"):
        log.info("[%s] %s ya fue procesado (%s es igual), nada que hacer", tipo.nombre, archivo, salida)
        vistos[resultado_inserts] = archivo
        return None

    if simular:
        resultado = aplicar_en_bd(config["bridge"], filas, archivo, guardar=False, referencia=tipo.referencia)
        log.info("[%s] SIMULACIÓN de %s (no se guardó nada): %s; movimiento: %s; por revisar: %s",
                 tipo.nombre, archivo, resumen(resultado), folio(resultado) or "ninguno",
                 pendiente(resultado) or "ninguno")
        for r in resultado:
            if r["estado"] != "Sin cambio":
                print(f"{r['estado']:<20} {r['SKU']:<20} {r['list']:<22} {r['anterior']} -> {r['nuevo']}")
        return None

    resultado = aplicar_en_bd(config["bridge"], filas, archivo, referencia=tipo.referencia)
    vistos[resultado_inserts] = archivo
    log.info("[%s] BD actualizada con %s: %s; movimiento: %s; por revisar: %s",
             tipo.nombre, archivo, resumen(resultado), folio(resultado) or "ninguno",
             pendiente(resultado) or "ninguno")

    temporal = salida + ".tmp"
    sftp.putfo(io.BytesIO(resultado_inserts.encode("utf-8")), temporal)
    sftp.posix_rename(temporal, salida)
    log.info("[%s] Procesado %s -> %s (%d inserts)", tipo.nombre, archivo, salida, resultado_inserts.count("\n"))
    return archivo, resultado


def ejecutar_sftp(forzar=False, simular=False, tipos=TIPOS):
    config = cargar_config()
    errores, aplicados = [], []

    client = conectar(config["sftp"])
    try:
        sftp = client.open_sftp()
        origen = config["sftp"]["origen"].rstrip("/")
        archivos = sftp.listdir_attr(origen)
        for tipo in tipos:
            lista = pendientes(sftp, config, tipo, archivos, forzar)
            if not lista:
                log.info("[%s] No hay archivos %s de las últimas %d horas en %s",
                         tipo.nombre, tipo.prefijo, VENTANA_HORAS, origen)
            vistos = {}
            for archivo in lista:
                try:
                    hecho = procesar_archivo(sftp, config, tipo, archivo, forzar, simular, vistos)
                    if hecho:
                        aplicados.append((tipo, *hecho))
                except Exception as e:
                    log.exception("[%s] Falló %s", tipo.nombre, archivo)
                    errores.append(f"{tipo.nombre} ({archivo}): {type(e).__name__}: {e}")
    finally:
        client.close()

    for tipo, archivo, resultado in aplicados:
        try:
            enviar_correo(config["correo"], tipo.asunto, armar_correo(archivo, resultado, tipo.asunto))
            log.info("[%s] Correo enviado a %s", tipo.nombre, config["correo"]["para"])
        except Exception as e:
            log.exception("[%s] No se pudo enviar el correo", tipo.nombre)
            errores.append(f"{tipo.nombre} (correo de {archivo}, los precios sí se aplicaron): "
                           f"{type(e).__name__}: {e}")

    if errores:
        raise RuntimeError(" | ".join(errores))


def avisar(asunto, cuerpo_html):
    correo = cargar_config()["correo"]
    enviar_correo(correo, asunto, cuerpo_html, correo["alertas"])


def marca_alerta(tipos):
    if len(tipos) == len(TIPOS):
        return ALERTA
    return ALERTA.with_name(ALERTA.name + "_" + "_".join(t.nombre.lower() for t in tipos))


def ejecutar_con_alerta(tipos=TIPOS):
    import socket

    equipo = socket.gethostname()
    marca = marca_alerta(tipos)
    cuales = ", ".join(t.nombre for t in tipos)
    try:
        ejecutar_sftp(tipos=tipos)
    except Exception as e:
        log.exception("Falló el proceso")
        if not marca.exists():
            detalle = html.escape(f"{type(e).__name__}: {e}"[:2000])
            try:
                avisar(
                    f"ALERTA: falló la actualización de precios de Pricelabs ({cuales})",
                    "<html><body style='font-family:Arial,sans-serif;color:#333'>"
                    f"<h2>Falló la actualización de precios ({html.escape(cuales)})</h2>"
                    f"<p>Equipo: <strong>{html.escape(equipo)}</strong></p><pre>{detalle}</pre>"
                    "<p>El proceso lo vuelve a intentar en su siguiente corrida. Revisa si los precios "
                    "ya se aplicaron antes de reprocesar. Detalle en el servidor:</p>"
                    "<pre>journalctl -u 'pricelabs-*' -n 50 --no-pager</pre>"
                    "</body></html>",
                )
                marca.touch()
            except Exception:
                log.exception("No se pudo enviar la alerta")
        sys.exit(1)

    if marca.exists():
        avisar(
            f"Resuelto: la actualización de precios de Pricelabs ({cuales}) volvió a funcionar",
            "<html><body style='font-family:Arial,sans-serif;color:#333'>"
            f"<p>El proceso de {html.escape(cuales)} en <strong>{html.escape(equipo)}</strong> "
            "volvió a correr sin errores.</p></body></html>",
        )
        marca.unlink()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", type=Path, help="procesar un CSV local e imprimir el resultado")
    parser.add_argument("--forzar", action="store_true",
                        help="reprocesar el más reciente aunque ya se haya procesado")
    parser.add_argument("--simular", action="store_true",
                        help="mostrar qué cambiaría en la BD sin guardar nada ni enviar correo")
    parser.add_argument("--tipo", choices=[t.nombre.lower() for t in TIPOS],
                        help="solo ese tipo de archivo (por defecto todos); cada timer usa el suyo")
    args = parser.parse_args()
    tipos = tuple(t for t in TIPOS if not args.tipo or t.nombre.lower() == args.tipo)

    if args.local:
        sys.stdout.write(generar_inserts(leer_filas(decodificar(args.local.read_bytes()))))
    elif args.forzar or args.simular:
        ejecutar_sftp(args.forzar, args.simular, tipos)
    else:
        ejecutar_con_alerta(tipos)


if __name__ == "__main__":
    main()

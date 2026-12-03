"""API REST de EcoRuta conectada exclusivamente a MySQL 'ecoruta' en Aiven."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import json
import urllib.error
import urllib.request
from urllib.parse import urljoin
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, EmailStr, Field, field_validator
from mysql.connector import Error, IntegrityError
from fastapi.staticfiles import StaticFiles

from conexion import obtener_conexion, probar_conexion
from seguridad import (
    crear_token,
    exigir_admin,
    hash_password,
    usuario_actual,
    verificar_password,
)

APP_ROOT = Path(__file__).resolve().parent
IMAGES_DIR = APP_ROOT / "imagenes"

PUBLIC_API_URL = os.getenv(
    "PUBLIC_API_URL",
    "https://ecoruta-api-antonio.onrender.com"
).strip().rstrip("/")
ESTADOS = ("Pendiente", "En revisión", "En proceso de atención", "Atendido", "Rechazado")
MAX_IMAGEN_BYTES = 5 * 1024 * 1024


app = FastAPI(
    title="EcoRuta API",
    version="3.0.0",
    description="API de EcoRuta. Los datos operativos se consultan y modifican en MySQL Aiven: ecoruta.",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in os.getenv("CORS_ORIGINS", "*").split(",") if x.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)
if IMAGES_DIR.is_dir():
    app.mount("/imagenes", StaticFiles(directory=str(IMAGES_DIR)), name="imagenes")

class LoginSchema(BaseModel):
    email: EmailStr
    contrasena: str = Field(min_length=1, max_length=128)


class RegistroSchema(BaseModel):
    nombre: str = Field(min_length=2, max_length=120)
    email: EmailStr
    contrasena: str = Field(min_length=8, max_length=128)


class CorreoVerificacionSchema(BaseModel):
    email: EmailStr


class CodigoVerificacionSchema(BaseModel):
    email: EmailStr
    codigo: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class PerfilSchema(BaseModel):
    nombre: str = Field(min_length=2, max_length=120)
    email: EmailStr
    nueva_contrasena: Optional[str] = Field(default=None, min_length=8, max_length=128)


class ReporteSchema(BaseModel):
    imagen: str = Field(min_length=1)
    latitud: float = Field(ge=-90, le=90)
    longitud: float = Field(ge=-180, le=180)
    categoria_id: int = Field(gt=0)
    descripcion: str = Field(min_length=5, max_length=5000)
    ubicacion_referencia: Optional[str] = Field(default=None, max_length=255)

    @field_validator("imagen")
    @classmethod
    def validar_imagen(cls, valor: str) -> str:
        coincidencia = re.fullmatch(r"data:image/(jpeg|png);base64,([A-Za-z0-9+/=]+)", valor or "")
        if not coincidencia:
            raise ValueError("La fotografía debe ser JPEG o PNG codificada en Base64.")
        try:
            contenido = base64.b64decode(coincidencia.group(2), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("La fotografía tiene una codificación inválida.")
        if not contenido or len(contenido) > MAX_IMAGEN_BYTES:
            raise ValueError("La fotografía debe pesar como máximo 5 MB.")
        mime = coincidencia.group(1)
        if mime == "jpeg" and not contenido.startswith(b"\xff\xd8\xff"):
            raise ValueError("El contenido no corresponde a una imagen JPEG.")
        if mime == "png" and not contenido.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("El contenido no corresponde a una imagen PNG.")
        return valor


class EstadoSchema(BaseModel):
    estado: str
    justificacion: Optional[str] = Field(default=None, max_length=2000)


class MensajeSchema(BaseModel):
    contenido: str = Field(default="", max_length=2000)
    reporte_id: Optional[int] = Field(default=None, gt=0)


class AsignacionSchema(BaseModel):
    area_id: int = Field(gt=0)
    observaciones: Optional[str] = Field(default=None, max_length=2000)


def _abrir_cursor(dictionary: bool = True):
    conexion = obtener_conexion()
    cursor = conexion.cursor(dictionary=dictionary)
    return conexion, cursor


def _cerrar(conexion, cursor):
    try:
        if cursor is not None:
            cursor.close()
    finally:
        if conexion is not None:
            conexion.close()


def _usuario_publico(fila: dict) -> dict:
    return {
        "id": int(fila["id_usuario"]),
        "id_usuario": int(fila["id_usuario"]),
        "nombre": fila["nombre"],
        "email": fila["email"],
        "rol": fila["rol"],
        "activo": bool(fila.get("activo", True)),
    }


def _fecha_texto(valor) -> str:
    if isinstance(valor, (datetime, date)):
        return valor.isoformat(sep=" ") if isinstance(valor, datetime) else valor.isoformat()
    return str(valor or "")

def _decodificar_imagen(data_url: str) -> tuple[bytes, str]:
    coincidencia = re.fullmatch(
        r"data:image/(jpeg|png);base64,([A-Za-z0-9+/=]+)",
        data_url or ""
    )

    if not coincidencia:
        raise HTTPException(
            status_code=422,
            detail="Formato de imagen no admitido."
        )

    formato, contenido_b64 = coincidencia.groups()

    try:
        contenido = base64.b64decode(contenido_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(
            status_code=422,
            detail="La imagen Base64 no es válida."
        )

    if not contenido or len(contenido) > MAX_IMAGEN_BYTES:
        raise HTTPException(
            status_code=422,
            detail="La fotografía debe pesar como máximo 5 MB."
        )

    mime_type = "image/jpeg" if formato == "jpeg" else "image/png"

    if formato == "jpeg" and not contenido.startswith(b"\xff\xd8\xff"):
        raise HTTPException(status_code=422, detail="La imagen JPEG no es válida.")

    if formato == "png" and not contenido.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=422, detail="La imagen PNG no es válida.")

    return contenido, mime_type


def _reporte_publico(fila: dict, request: Request) -> dict:
    imagen = None

    if fila.get("tiene_imagen"):
        ruta_imagen = fila.get("imagen_url")
        if ruta_imagen and str(ruta_imagen).startswith("/imagenes-reportes/"):
            imagen = PUBLIC_API_URL + str(ruta_imagen)

    if not imagen:
        imagen = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p7sAAAAASUVORK5CYII="

    return {
        "id": int(fila["id_reporte"]),
        "id_reporte": int(fila["id_reporte"]),
        "usuario_id": int(fila["id_usuario"]),
        "id_usuario": int(fila["id_usuario"]),
        "categoria_id": int(fila["id_categoria"]),
        "categoria": fila.get("categoria_nombre") or "Sin categoría",
        "area_id": fila.get("id_area"),
        "area_responsable_id": fila.get("id_area"),
        "area_responsable": fila.get("area_nombre"),
        "imagen": imagen,
        "imagen_url": imagen,
        "latitud": float(fila["latitud"]) if fila.get("latitud") is not None else None,
        "longitud": float(fila["longitud"]) if fila.get("longitud") is not None else None,
        "ubicacion_referencia": fila.get("ubicacion"),
        "ubicacion": fila.get("ubicacion"),
        "descripcion": fila.get("descripcion") or "",
        "fecha_hora": _fecha_texto(fila.get("fecha_hora")),
        "estado": fila.get("estado"),
        "usuario_nombre": fila.get("usuario_nombre") or "Usuario",
        "usuario_email": fila.get("usuario_email") or "",
    }


def _consultar_reporte(cursor, reporte_id: int):
    cursor.execute(
        """SELECT r.id_reporte, r.id_usuario, r.id_categoria, r.id_area,
                  r.imagen_url, (r.imagen_binario IS NOT NULL) AS tiene_imagen,
                    r.latitud, r.longitud, r.ubicacion, r.descripcion,
                  r.fecha_hora, r.estado, c.nombre AS categoria_nombre,
                  a.nombre AS area_nombre, u.nombre AS usuario_nombre, u.email AS usuario_email
           FROM reportes r
           JOIN usuarios u ON u.id_usuario = r.id_usuario
           LEFT JOIN categorias_residuos c ON c.id_categoria = r.id_categoria
           LEFT JOIN areas_responsables a ON a.id_area = r.id_area
           WHERE r.id_reporte = %s""",
        (reporte_id,),
    )
    return cursor.fetchone()





@app.get("/")
def inicio():
    return {"api": "EcoRuta", "estado": "operativa", "base_datos": "ecoruta"}


@app.get("/health")
def health():
    try:
        datos = probar_conexion()
        return {"ok": True, "api": "operativa", **datos}
    except Exception as error:
        # No se devuelven credenciales ni detalles internos de conexión.
        raise HTTPException(
            status_code=503,
            detail=f"FastAPI está activo, pero no pudo conectarse a MySQL ecoruta ({type(error).__name__}). Revisa MYSQL_PASSWORD, CA de Aiven y reglas de red.",
        )


def _crear_tabla_verificaciones(cursor):
    cursor.execute(
        """CREATE TABLE IF NOT EXISTS email_verificaciones (
            email VARCHAR(255) NOT NULL PRIMARY KEY,
            codigo_hash CHAR(64) NOT NULL,
            expira_en DATETIME NOT NULL,
            intentos INT NOT NULL DEFAULT 0,
            ultimo_envio DATETIME NOT NULL,
            verificado_hasta DATETIME NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
    )


def _enviar_correo_verificacion(destinatario: str, codigo: str):
    url = os.getenv("GOOGLE_APPS_SCRIPT_URL", "").strip()
    secreto = os.getenv("GOOGLE_APPS_SCRIPT_SECRET", "").strip()

    faltantes = []

    if not url:
        faltantes.append("GOOGLE_APPS_SCRIPT_URL")

    if not secreto:
        faltantes.append("GOOGLE_APPS_SCRIPT_SECRET")

    if faltantes:
        raise RuntimeError(
            "Faltan variables en Render: " + ", ".join(faltantes)
        )

    datos = {
        "secret": secreto,
        "to": destinatario,
        "code": codigo,
    }

    contenido = json.dumps(datos).encode("utf-8")

    solicitud = urllib.request.Request(
        url,
        data=contenido,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    # Google Apps Script devuelve una redirección después de
    # procesar ContentService. Evitamos reenviar el POST
    # automáticamente y consultamos la respuesta mediante GET.
    class NoSeguirRedireccion(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(NoSeguirRedireccion())

    try:
        try:
            with opener.open(solicitud, timeout=30) as respuesta:
                texto = respuesta.read().decode(
                    "utf-8", errors="replace"
                )

        except urllib.error.HTTPError as error:
            if error.code not in (301, 302, 303, 307, 308):
                detalle = error.read().decode(
                    "utf-8", errors="replace"
                )
                raise RuntimeError(
                    f"Google Apps Script respondió HTTP {error.code}: "
                    f"{detalle[:200]}"
                )

            ubicacion = error.headers.get("Location")

            if not ubicacion:
                raise RuntimeError(
                    "Google Apps Script no proporcionó la dirección de respuesta."
                )

            url_respuesta = urljoin(url, ubicacion)

            solicitud_respuesta = urllib.request.Request(
                url_respuesta,
                headers={"Accept": "application/json"},
                method="GET",
            )

            with urllib.request.urlopen(
                solicitud_respuesta, timeout=30
            ) as respuesta:
                texto = respuesta.read().decode(
                    "utf-8", errors="replace"
                )

    except urllib.error.HTTPError as error:
        raise RuntimeError(
            f"Error HTTP al consultar la respuesta de Google: {error.code}"
        )

    except urllib.error.URLError as error:
        raise RuntimeError(
            "No se pudo conectar con Google Apps Script: "
            + str(error.reason)
        )

    try:
        resultado = json.loads(texto)
    except json.JSONDecodeError:
        raise RuntimeError(
            "Google Apps Script devolvió una respuesta que no es JSON."
        )

    if not isinstance(resultado, dict) or resultado.get("ok") is not True:
        mensaje = (
            resultado.get("error", "Google no confirmó el envío.")
            if isinstance(resultado, dict)
            else "Respuesta no válida del servicio de correo."
        )
        raise RuntimeError(str(mensaje))

    return True


def _hash_codigo(codigo: str) -> str:
    return hashlib.sha256(codigo.encode("utf-8")).hexdigest()


@app.post("/auth/solicitar-codigo")
def solicitar_codigo_verificacion(data: CorreoVerificacionSchema):
    conexion = cursor = None
    correo = str(data.email).strip().lower()
    ahora = datetime.utcnow()
    codigo = f"{secrets.randbelow(1000000):06d}"

    try:
        conexion, cursor = _abrir_cursor()
        _crear_tabla_verificaciones(cursor)

        cursor.execute("SELECT id_usuario FROM usuarios WHERE email = %s", (correo,))
        if cursor.fetchone():
            raise HTTPException(status_code=409, detail="El correo ya está registrado.")

        cursor.execute(
            "SELECT ultimo_envio FROM email_verificaciones WHERE email = %s",
            (correo,),
        )
        anterior = cursor.fetchone()

        if anterior and anterior.get("ultimo_envio"):
            transcurrido = (ahora - anterior["ultimo_envio"]).total_seconds()
            if transcurrido < 60:
                espera = max(1, 60 - int(transcurrido))
                raise HTTPException(
                    status_code=429,
                    detail=f"Espera {espera} segundos antes de solicitar otro código.",
                )

        cursor.execute(
            """INSERT INTO email_verificaciones
               (email, codigo_hash, expira_en, intentos, ultimo_envio, verificado_hasta)
               VALUES (%s, %s, %s, 0, %s, NULL)
               ON DUPLICATE KEY UPDATE
                   codigo_hash = VALUES(codigo_hash),
                   expira_en = VALUES(expira_en),
                   intentos = 0,
                   ultimo_envio = VALUES(ultimo_envio),
                   verificado_hasta = NULL""",
            (correo, _hash_codigo(codigo), ahora + timedelta(minutes=10), ahora),
        )
        conexion.commit()

        try:
            _enviar_correo_verificacion(correo, codigo)

        except Exception as error:

            print(
                "ERROR SMTP ECORUTA:",
                type(error).__name__,
                str(error),
                flush=True
            )

            cursor.execute(
                "DELETE FROM email_verificaciones WHERE email = %s",
                (correo,)
            )
            conexion.commit()

            raise HTTPException(
                status_code=503,
                detail="No se pudo enviar el correo. Revisa los registros del servidor para identificar el problema.",
            )

        return {"ok": True, "mensaje": "Te enviamos un código de 6 dígitos. Revisa tu bandeja de entrada y spam."}

    except HTTPException:
        if conexion:
            conexion.rollback()
        raise
    except Error:
        if conexion:
            conexion.rollback()
        raise HTTPException(status_code=500, detail="No se pudo preparar la verificación en MySQL.")
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.post("/auth/verificar-codigo")
def verificar_codigo_verificacion(data: CodigoVerificacionSchema):
    conexion = cursor = None
    correo = str(data.email).strip().lower()
    ahora = datetime.utcnow()

    try:
        conexion, cursor = _abrir_cursor()
        _crear_tabla_verificaciones(cursor)
        cursor.execute(
            """SELECT codigo_hash, expira_en, intentos
               FROM email_verificaciones WHERE email = %s""",
            (correo,),
        )
        fila = cursor.fetchone()

        if not fila:
            raise HTTPException(status_code=404, detail="Primero solicita un código de verificación.")

        if int(fila.get("intentos") or 0) >= 5:
            raise HTTPException(status_code=429, detail="Superaste los intentos permitidos. Solicita un código nuevo.")

        if fila["expira_en"] < ahora:
            raise HTTPException(status_code=400, detail="El código venció. Solicita uno nuevo.")

        if not hmac.compare_digest(str(fila["codigo_hash"]), _hash_codigo(data.codigo)):
            cursor.execute(
                "UPDATE email_verificaciones SET intentos = intentos + 1 WHERE email = %s",
                (correo,),
            )
            conexion.commit()
            raise HTTPException(status_code=400, detail="El código no es correcto.")

        cursor.execute(
            """UPDATE email_verificaciones
               SET verificado_hasta = %s WHERE email = %s""",
            (ahora + timedelta(minutes=30), correo),
        )
        conexion.commit()
        return {"ok": True, "mensaje": "Correo verificado correctamente. Ya puedes crear tu cuenta."}

    except HTTPException:
        if conexion and conexion.in_transaction:
            conexion.rollback()
        raise
    except Error:
        if conexion:
            conexion.rollback()
        raise HTTPException(status_code=500, detail="No se pudo verificar el código en MySQL.")
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.post("/auth/registro", status_code=201)
def registrar(data: RegistroSchema):
    conexion = cursor = None
    correo = str(data.email).strip().lower()
    ahora = datetime.utcnow()

    try:
        conexion, cursor = _abrir_cursor()
        _crear_tabla_verificaciones(cursor)

        cursor.execute("SELECT id_usuario FROM usuarios WHERE email = %s", (correo,))
        if cursor.fetchone():
            raise HTTPException(status_code=409, detail="El correo ya está registrado.")

        cursor.execute(
            """SELECT verificado_hasta FROM email_verificaciones
               WHERE email = %s""",
            (correo,),
        )
        verificacion = cursor.fetchone()

        if (
            not verificacion
            or not verificacion.get("verificado_hasta")
            or verificacion["verificado_hasta"] < ahora
        ):
            raise HTTPException(
                status_code=403,
                detail="Debes verificar tu correo antes de crear la cuenta.",
            )

        cursor.execute(
            """INSERT INTO usuarios (nombre, email, password_hash, rol, activo)
               VALUES (%s, %s, %s, 'usuario', TRUE)""",
            (data.nombre.strip(), correo, hash_password(data.contrasena)),
        )

        cursor.execute("DELETE FROM email_verificaciones WHERE email = %s", (correo,))
        conexion.commit()
        return {"ok": True, "mensaje": "Cuenta creada correctamente."}

    except HTTPException:
        if conexion:
            conexion.rollback()
        raise
    except IntegrityError:
        if conexion:
            conexion.rollback()
        raise HTTPException(status_code=409, detail="El correo ya está registrado.")
    except Error:
        if conexion:
            conexion.rollback()
        raise HTTPException(status_code=500, detail="No se pudo registrar la cuenta en MySQL.")
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.post("/auth/login")
def login(data: LoginSchema):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            "SELECT id_usuario, nombre, email, password_hash, rol, activo FROM usuarios WHERE email = %s",
            (str(data.email).lower(),),
        )
        fila = cursor.fetchone()
        if not fila or not bool(fila.get("activo")):
            raise HTTPException(status_code=401, detail="Correo o contraseña incorrectos, o cuenta inactiva.")
        valida, migrar = verificar_password(data.contrasena, fila.get("password_hash"))
        if not valida:
            raise HTTPException(status_code=401, detail="Correo o contraseña incorrectos.")
        if migrar:
            cursor.execute(
                "UPDATE usuarios SET password_hash = %s WHERE id_usuario = %s",
                (hash_password(data.contrasena), fila["id_usuario"]),
            )
            conexion.commit()
        public = _usuario_publico(fila)
        token = crear_token(public)
        return {"access_token": token, "token_type": "bearer", "usuario": public, **public}
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/auth/me")
def mi_sesion(auth=Depends(usuario_actual)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            "SELECT id_usuario, nombre, email, rol, activo FROM usuarios WHERE id_usuario = %s",
            (auth["id"],),
        )
        fila = cursor.fetchone()
        if not fila or not fila.get("activo"):
            raise HTTPException(status_code=401, detail="La cuenta ya no está activa.")
        return _usuario_publico(fila)
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/usuarios")
def listar_usuarios(auth=Depends(exigir_admin)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            """SELECT u.id_usuario, u.nombre, u.email, u.rol, u.activo,
                      COUNT(r.id_reporte) AS total_reportes
               FROM usuarios u LEFT JOIN reportes r ON r.id_usuario = u.id_usuario
               GROUP BY u.id_usuario, u.nombre, u.email, u.rol, u.activo
               ORDER BY u.nombre"""
        )
        return [
            {**_usuario_publico(fila), "total_reportes": int(fila.get("total_reportes") or 0)}
            for fila in cursor.fetchall()
        ]
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.put("/usuarios/{usuario_id}")
def actualizar_perfil(usuario_id: int, data: PerfilSchema, auth=Depends(usuario_actual)):
    if auth["id"] != usuario_id and auth["rol"] != "admin":
        raise HTTPException(status_code=403, detail="No puedes modificar otro perfil.")
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute("SELECT id_usuario FROM usuarios WHERE id_usuario = %s", (usuario_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Usuario no encontrado.")
        correo = str(data.email).lower()
        cursor.execute("SELECT id_usuario FROM usuarios WHERE email = %s AND id_usuario <> %s", (correo, usuario_id))
        if cursor.fetchone():
            raise HTTPException(status_code=409, detail="Ese correo ya está registrado.")
        if data.nueva_contrasena:
            cursor.execute(
                "UPDATE usuarios SET nombre = %s, email = %s, password_hash = %s WHERE id_usuario = %s",
                (data.nombre.strip(), correo, hash_password(data.nueva_contrasena), usuario_id),
            )
        else:
            cursor.execute(
                "UPDATE usuarios SET nombre = %s, email = %s WHERE id_usuario = %s",
                (data.nombre.strip(), correo, usuario_id),
            )
        conexion.commit()
        cursor.execute(
            "SELECT id_usuario, nombre, email, rol, activo FROM usuarios WHERE id_usuario = %s",
            (usuario_id,),
        )
        return {"ok": True, "usuario": _usuario_publico(cursor.fetchone())}
    except HTTPException:
        if conexion:
            conexion.rollback()
        raise
    except IntegrityError:
        if conexion:
            conexion.rollback()
        raise HTTPException(status_code=409, detail="El correo ya está registrado.")
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/catalogos/categorias")
def listar_categorias(auth=Depends(usuario_actual)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            "SELECT id_categoria AS id, nombre, descripcion FROM categorias_residuos WHERE activo = TRUE ORDER BY nombre"
        )
        return cursor.fetchall()
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/catalogos/areas")
def listar_areas(auth=Depends(usuario_actual)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            "SELECT id_area AS id, nombre, institucion, nivel_gobierno, competencia FROM areas_responsables WHERE activo = TRUE ORDER BY nombre"
        )
        return cursor.fetchall()
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/reportes")
def listar_reportes(
    request: Request,
    limite: int = Query(100, ge=1, le=500),
    usuario_id: Optional[int] = Query(default=None, gt=0),
    auth=Depends(usuario_actual),
):
    if auth["rol"] != "admin" and usuario_id is not None and usuario_id != auth["id"]:
        raise HTTPException(status_code=403, detail="No puedes consultar los reportes privados de otra persona.")
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        sql = """SELECT r.id_reporte, r.id_usuario, r.id_categoria, r.id_area,
                        r.imagen_url, (r.imagen_binario IS NOT NULL) AS tiene_imagen,
                        r.latitud, r.longitud, r.ubicacion, r.descripcion,
                        r.fecha_hora, r.estado, c.nombre AS categoria_nombre,
                        a.nombre AS area_nombre, u.nombre AS usuario_nombre, u.email AS usuario_email
                 FROM reportes r
                 JOIN usuarios u ON u.id_usuario = r.id_usuario
                 LEFT JOIN categorias_residuos c ON c.id_categoria = r.id_categoria
                 LEFT JOIN areas_responsables a ON a.id_area = r.id_area"""
        parametros = []
        if usuario_id is not None:
            sql += " WHERE r.id_usuario = %s"
            parametros.append(usuario_id)
        sql += " ORDER BY r.fecha_hora DESC, r.id_reporte DESC LIMIT %s"
        parametros.append(limite)
        cursor.execute(sql, tuple(parametros))
        return [_reporte_publico(fila, request) for fila in cursor.fetchall()]
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/reportes/mis-reportes")
def listar_mis_reportes(
    request: Request,
    limite: int = Query(200, ge=1, le=500),
    auth=Depends(usuario_actual),
):
    """Devuelve exclusivamente los reportes del propietario identificado por el JWT."""
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            """SELECT r.id_reporte, r.id_usuario, r.id_categoria, r.id_area,
                      r.imagen_url, (r.imagen_binario IS NOT NULL) AS tiene_imagen,
                        r.latitud, r.longitud, r.ubicacion, r.descripcion,
                      r.fecha_hora, r.estado, c.nombre AS categoria_nombre,
                      a.nombre AS area_nombre, u.nombre AS usuario_nombre,
                      u.email AS usuario_email
               FROM reportes r
               JOIN usuarios u ON u.id_usuario = r.id_usuario
               LEFT JOIN categorias_residuos c ON c.id_categoria = r.id_categoria
               LEFT JOIN areas_responsables a ON a.id_area = r.id_area
               WHERE r.id_usuario = %s
               ORDER BY r.fecha_hora DESC, r.id_reporte DESC
               LIMIT %s""",
            (auth["id"], limite),
        )
        return [_reporte_publico(fila, request) for fila in cursor.fetchall()]
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/reportes/{reporte_id:int}")
def obtener_reporte(reporte_id: int, request: Request, auth=Depends(usuario_actual)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        fila = _consultar_reporte(cursor, reporte_id)
        if not fila:
            raise HTTPException(status_code=404, detail="Reporte no encontrado.")
        return _reporte_publico(fila, request)
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.post("/reportes", status_code=201)
def crear_reporte(data: ReporteSchema, request: Request, auth=Depends(usuario_actual)):
    conexion = cursor = None

    try:
        conexion, cursor = _abrir_cursor(dictionary=False)

        cursor.execute(
            "SELECT id_categoria FROM categorias_residuos WHERE id_categoria = %s AND activo = TRUE",
            (data.categoria_id,)
        )

        if not cursor.fetchone():
            raise HTTPException(
                status_code=422,
                detail="Selecciona una categoría existente y activa."
            )

        contenido_imagen, mime_type = _decodificar_imagen(data.imagen)

        token_imagen = secrets.token_urlsafe(32)
        imagen_url = f"/imagenes-reportes/{token_imagen}"

        cursor.execute(
            """INSERT INTO reportes
               (id_usuario, id_categoria, id_area, imagen_url,
                imagen_binario, imagen_mime, latitud, longitud,
                ubicacion, descripcion, estado)
               VALUES (%s, %s, NULL, %s, %s, %s, %s, %s, %s, %s, 'Pendiente')""",
            (
                auth["id"],
                data.categoria_id,
                imagen_url,
                contenido_imagen,
                mime_type,
                data.latitud,
                data.longitud,
                (data.ubicacion_referencia or "").strip() or None,
                data.descripcion.strip()
            )
        )

        reporte_id = int(cursor.lastrowid)

        cursor.execute(
            """INSERT INTO seguimiento_reportes
               (id_reporte, id_usuario, estado_anterior, estado_nuevo, observaciones)
               VALUES (%s, %s, NULL, 'Pendiente', %s)""",
            (reporte_id, auth["id"], "Reporte recibido por EcoRuta.")
        )

        conexion.commit()

        return {
            "id": reporte_id,
            "id_reporte": reporte_id,
            "mensaje": "Reporte creado correctamente."
        }

    except HTTPException:
        if conexion:
            conexion.rollback()
        raise

    except Error:
        if conexion:
            conexion.rollback()

        raise HTTPException(
            status_code=500,
            detail="No se pudo guardar el reporte o su fotografía en MySQL. Verifica las columnas imagen_binario e imagen_mime."
        )

    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.delete("/reportes/{reporte_id:int}")
def eliminar_reporte(reporte_id: int, auth=Depends(usuario_actual)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor(dictionary=False)
        cursor.execute("SELECT id_usuario FROM reportes WHERE id_reporte = %s", (reporte_id,))
        fila = cursor.fetchone()
        if not fila:
            raise HTTPException(status_code=404, detail="Reporte no encontrado.")
        propietario_id = fila[0]
        if auth["rol"] != "admin" and int(propietario_id) != auth["id"]:
            raise HTTPException(status_code=403, detail="Solo puedes eliminar tus propios reportes.")
        cursor.execute("DELETE FROM reportes WHERE id_reporte = %s", (reporte_id,))
        conexion.commit()
        return {"ok": True, "mensaje": "Reporte eliminado correctamente."}
    except HTTPException:
        if conexion:
            conexion.rollback()
        raise
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.put("/reportes/{reporte_id:int}/estado")
def cambiar_estado(
    reporte_id: int,
    data: EstadoSchema,
    auth=Depends(exigir_admin)
):
    if data.estado not in ESTADOS:
        raise HTTPException(
            status_code=422,
            detail="Estado de reporte no permitido."
        )

    if data.estado == "Rechazado" and not (data.justificacion or "").strip():
        raise HTTPException(
            status_code=422,
            detail="Debes escribir una justificación para rechazar el reporte."
        )

    conexion = cursor = None

    try:
        conexion, cursor = _abrir_cursor(dictionary=False)

        cursor.execute(
            """
            SELECT id_usuario, estado
            FROM reportes
            WHERE id_reporte = %s
            """,
            (reporte_id,)
        )

        reporte = cursor.fetchone()

        if not reporte:
            raise HTTPException(
                status_code=404,
                detail="Reporte no encontrado."
            )

        propietario_id, estado_anterior = reporte

        # Actualizar el estado actual.
        cursor.execute(
            """
            UPDATE reportes
            SET estado = %s
            WHERE id_reporte = %s
            """,
            (data.estado, reporte_id)
        )

        # Evitar guardar observaciones vacías.
        observaciones = (
            (data.justificacion or "").strip()
            or f"El administrador cambió el estado a: {data.estado}."
        )

        # Guardar el seguimiento.
        cursor.execute(
            """
            INSERT INTO seguimiento_reportes
            (
                id_reporte,
                id_usuario,
                estado_anterior,
                estado_nuevo,
                observaciones,
                fecha_hora
            )
            VALUES (%s, %s, %s, %s, %s, NOW())
            """,
            (
                reporte_id,
                auth["id"],
                estado_anterior,
                data.estado,
                observaciones
            )
        )

        # Registrar notificación.
        cursor.execute(
            """
            INSERT INTO notificaciones
            (
                id_usuario,
                id_reporte,
                titulo,
                contenido,
                leida,
                fecha_hora
            )
            VALUES (%s, %s, %s, %s, FALSE, NOW())
            """,
            (
                propietario_id,
                reporte_id,
                "Actualización de tu reporte",
                observaciones
            )
        )

        conexion.commit()

        return {
            "ok": True,
            "mensaje": "Estado actualizado y registrado correctamente."
        }

    except HTTPException:
        if conexion:
            conexion.rollback()
        raise

    except Error as error:
        if conexion:
            conexion.rollback()

        print("ERROR AL CAMBIAR ESTADO:", error)

        raise HTTPException(
            status_code=500,
            detail="No se pudo registrar el cambio de estado."
        )

    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/reportes/{reporte_id:int}/seguimiento")
def consultar_seguimiento(reporte_id: int, auth=Depends(usuario_actual)):

    conexion = cursor = None

    try:
        conexion, cursor = _abrir_cursor()

        cursor.execute(
            """
            SELECT id_usuario
            FROM reportes
            WHERE id_reporte = %s
            """,
            (reporte_id,)
        )

        reporte = cursor.fetchone()

        if not reporte:
            raise HTTPException(
                status_code=404,
                detail="Reporte no encontrado."
            )

        if auth["rol"] != "admin" and int(reporte["id_usuario"]) != auth["id"]:
            raise HTTPException(
                status_code=403,
                detail="No tienes permiso para consultar este reporte."
            )

        # Historial de cambios de estado.
        cursor.execute(
            """
            SELECT
                s.id_seguimiento AS id,
                s.id_reporte AS reporte_id,
                s.estado_anterior,
                s.estado_nuevo AS estado,
                s.observaciones AS observacion,
                s.fecha_hora,
                u.nombre AS usuario_nombre,
                'estado' AS tipo_evento,
                NULL AS area_id,
                NULL AS area_nombre,
                NULL AS institucion

            FROM seguimiento_reportes s

            LEFT JOIN usuarios u
                ON u.id_usuario = s.id_usuario

            WHERE s.id_reporte = %s
            """,
            (reporte_id,)
        )

        historial_estados = cursor.fetchall()

        # Historial de asignaciones de áreas.
        cursor.execute(
            """
            SELECT
                a.id_asignacion AS id,
                a.id_reporte AS reporte_id,
                'Área responsable asignada' AS estado,
                a.observaciones AS observacion,
                a.fecha_asignacion AS fecha_hora,
                u.nombre AS usuario_nombre,
                'asignacion' AS tipo_evento,
                a.id_area AS area_id,
                ar.nombre AS area_nombre,
                ar.institucion AS institucion

            FROM asignaciones_reportes a

            INNER JOIN areas_responsables ar
                ON ar.id_area = a.id_area

            LEFT JOIN usuarios u
                ON u.id_usuario = a.id_usuario_asignador

            WHERE a.id_reporte = %s
            """,
            (reporte_id,)
        )

        historial_areas = cursor.fetchall()

        # Combinar los dos historiales.
        historial = historial_estados + historial_areas

        # Convertir fechas a texto.
        for evento in historial:
            evento["fecha_hora"] = _fecha_texto(
                evento.get("fecha_hora")
            )

        # Orden cronológico.
        historial.sort(
            key=lambda x: (
                x.get("fecha_hora") or "",
                int(x.get("id") or 0)
            )
        )

        print(
            f"HISTORIAL REPORTE {reporte_id}:",
            historial
        )

        return historial

    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.post("/reportes/{reporte_id:int}/asignacion")
def asignar_area(reporte_id: int, data: AsignacionSchema, auth=Depends(exigir_admin)):
    conexion = cursor = None

    try:
        conexion, cursor = _abrir_cursor(dictionary=False)

        cursor.execute(
            """
            SELECT id_usuario
            FROM reportes
            WHERE id_reporte = %s
            """,
            (reporte_id,)
        )

        reporte = cursor.fetchone()

        if not reporte:
            raise HTTPException(status_code=404, detail="Reporte no encontrado.")

        cursor.execute(
            """
            SELECT nombre, institucion
            FROM areas_responsables
            WHERE id_area = %s AND activo = TRUE
            """,
            (data.area_id,)
        )

        area = cursor.fetchone()

        if not area:
            raise HTTPException(status_code=404, detail="Área no encontrada.")

        propietario_id = reporte[0]
        nombre_area = area[0]
        institucion = area[1]

        observaciones = (
            (data.observaciones or "").strip()
            or f"El administrador asignó el reporte al área {nombre_area}."
        )

        cursor.execute(
            """
            UPDATE reportes
            SET id_area = %s
            WHERE id_reporte = %s
            """,
            (data.area_id, reporte_id)
        )

        # Guardar la asignación histórica.
        cursor.execute(
            """
            INSERT INTO asignaciones_reportes
            (
                id_reporte,
                id_area,
                id_usuario_asignador,
                fecha_asignacion,
                observaciones
            )
            VALUES (%s, %s, %s, NOW(), %s)
            """,
            (
                reporte_id,
                data.area_id,
                auth["id"],
                observaciones
            )
        )

        # Notificar al propietario.
        cursor.execute(
            """
            INSERT INTO notificaciones
            (
                id_usuario,
                id_reporte,
                titulo,
                contenido,
                leida,
                fecha_hora
            )
            VALUES (%s, %s, %s, %s, FALSE, NOW())
            """,
            (
                propietario_id,
                reporte_id,
                "Área responsable asignada",
                f"Tu reporte fue asignado a {nombre_area}, {institucion}."
            )
        )

        conexion.commit()

        return {
            "ok": True,
            "mensaje": "Área responsable asignada correctamente."
        }

    except HTTPException:
        if conexion:
            conexion.rollback()
        raise

    except Error as error:
        if conexion:
            conexion.rollback()

        print("ERROR AL ASIGNAR ÁREA:", error)

        raise HTTPException(
            status_code=500,
            detail=f"Error al guardar la asignación: {error}"
        )

    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/mensajes")
def listar_mensajes(auth=Depends(usuario_actual), limite: int = Query(100, ge=1, le=300)):
    conexion = cursor = None

    try:
        conexion, cursor = _abrir_cursor()

        cursor.execute(
            """SELECT
                      m.id_mensaje AS id,
                      m.id_usuario AS usuario_id,
                      m.id_reporte AS reporte_id,
                      m.contenido,
                      m.fecha_hora,
                      u.nombre AS usuario_nombre
               FROM mensajes m
               JOIN usuarios u ON u.id_usuario = m.id_usuario
               WHERE m.id_usuario = %s
               ORDER BY m.fecha_hora DESC, m.id_mensaje DESC
               LIMIT %s""",
            (auth["id"], limite),
        )

        filas = cursor.fetchall()
        filas.reverse()

        for fila in filas:
            fila["fecha_hora"] = _fecha_texto(fila.get("fecha_hora"))

        return filas

    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.post("/mensajes", status_code=201)
def enviar_mensaje(data: MensajeSchema, auth=Depends(usuario_actual)):
    contenido = data.contenido.strip() or ("Reporte compartido" if data.reporte_id else "")
    if not contenido:
        raise HTTPException(status_code=422, detail="El mensaje no puede estar vacío.")
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor(dictionary=False)
        if data.reporte_id:
            cursor.execute("SELECT id_reporte FROM reportes WHERE id_reporte = %s", (data.reporte_id,))
            if not cursor.fetchone():
                raise HTTPException(status_code=404, detail="El reporte adjunto no existe.")
        cursor.execute(
            "INSERT INTO mensajes (id_usuario, id_reporte, contenido) VALUES (%s, %s, %s)",
            (auth["id"], data.reporte_id, contenido),
        )
        mensaje_id = cursor.lastrowid
        conexion.commit()
        return {"id": mensaje_id, "mensaje": "Mensaje enviado correctamente."}
    except HTTPException:
        if conexion:
            conexion.rollback()
        raise
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/estadisticas")
def estadisticas(usuario_id: Optional[int] = None, auth=Depends(usuario_actual)):
    if auth["rol"] != "admin" and usuario_id is not None and usuario_id != auth["id"]:
        raise HTTPException(status_code=403, detail="No puedes consultar las estadísticas de otro usuario.")
    objetivo = usuario_id if usuario_id is not None else (auth["id"] if auth["rol"] != "admin" else None)
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor(dictionary=False)
        filtro = " WHERE id_usuario = %s" if objetivo is not None else ""
        params = (objetivo,) if objetivo is not None else ()
        cursor.execute(f"SELECT COUNT(*) FROM reportes{filtro}", params)
        total = int(cursor.fetchone()[0] or 0)
        cursor.execute(
            f"SELECT COUNT(*) FROM reportes{filtro}{' AND' if filtro else ' WHERE'} estado = %s",
            params + ("Pendiente",),
        )
        pendientes = int(cursor.fetchone()[0] or 0)
        cursor.execute(
            f"SELECT COUNT(*) FROM reportes{filtro}{' AND' if filtro else ' WHERE'} estado = %s",
            params + ("Atendido",),
        )
        atendidos = int(cursor.fetchone()[0] or 0)
        cursor.execute(
            "SELECT COUNT(*) FROM mensajes WHERE id_usuario = %s" if objetivo is not None else "SELECT COUNT(*) FROM mensajes",
            (objetivo,) if objetivo is not None else (),
        )
        mensajes = int(cursor.fetchone()[0] or 0)
        return {"reportes": total, "pendientes": pendientes, "atendidos": atendidos, "mensajes": mensajes}
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/admin/estadisticas")
def estadisticas_admin(auth=Depends(exigir_admin)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor(dictionary=False)
        cursor.execute("SELECT COUNT(*) FROM usuarios")
        usuarios = int(cursor.fetchone()[0] or 0)
        cursor.execute(
            """SELECT COUNT(*),
                      SUM(estado = 'Pendiente'),
                      SUM(estado = 'Atendido')
               FROM reportes"""
        )
        total, pendientes, atendidos = cursor.fetchone()
        return {
            "total_usuarios": usuarios,
            "total_reportes": int(total or 0),
            "pendientes": int(pendientes or 0),
            "atendidos": int(atendidos or 0),
        }
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/admin/estadisticas/categorias")
def estadisticas_categorias(auth=Depends(exigir_admin)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            """SELECT c.id_categoria AS id, c.nombre, COUNT(r.id_reporte) AS total
               FROM categorias_residuos c LEFT JOIN reportes r ON r.id_categoria = c.id_categoria
               GROUP BY c.id_categoria, c.nombre ORDER BY total DESC, c.nombre"""
        )
        return cursor.fetchall()
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/admin/estadisticas/areas")
def estadisticas_areas(auth=Depends(exigir_admin)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            """SELECT a.id_area AS id, a.nombre, COUNT(r.id_reporte) AS total
               FROM areas_responsables a LEFT JOIN reportes r ON r.id_area = a.id_area
               GROUP BY a.id_area, a.nombre ORDER BY total DESC, a.nombre"""
        )
        return cursor.fetchall()
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/admin/estadisticas/zonas")
def estadisticas_zonas(auth=Depends(exigir_admin), limite: int = Query(10, ge=1, le=100)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            """SELECT COALESCE(NULLIF(ubicacion, ''), 'Sin ubicación') AS zona,
                      COUNT(*) AS total
               FROM reportes GROUP BY zona ORDER BY total DESC LIMIT %s""",
            (limite,),
        )
        return cursor.fetchall()
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/admin/estadisticas/periodo")
def estadisticas_periodo(
    desde: date,
    hasta: date,
    auth=Depends(exigir_admin),
):
    if hasta < desde:
        raise HTTPException(status_code=422, detail="La fecha final debe ser posterior a la inicial.")
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            """SELECT DATE_FORMAT(fecha_hora, '%Y-%m') AS periodo, COUNT(*) AS total
               FROM reportes WHERE fecha_hora >= %s AND fecha_hora < DATE_ADD(%s, INTERVAL 1 DAY)
               GROUP BY DATE_FORMAT(fecha_hora, '%Y-%m') ORDER BY periodo""",
            (desde, hasta),
        )
        return cursor.fetchall()
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.get("/notificaciones")
def listar_notificaciones(auth=Depends(usuario_actual)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor()
        cursor.execute(
            """SELECT id_notificacion AS id, id_reporte AS reporte_id, titulo,
                      contenido, leida, fecha_hora
               FROM notificaciones WHERE id_usuario = %s
               ORDER BY fecha_hora DESC, id_notificacion DESC LIMIT 100""",
            (auth["id"],),
        )
        return cursor.fetchall()
    finally:
        if conexion:
            _cerrar(conexion, cursor)


@app.put("/notificaciones/{notificacion_id}/leida")
def marcar_notificacion(notificacion_id: int, auth=Depends(usuario_actual)):
    conexion = cursor = None
    try:
        conexion, cursor = _abrir_cursor(dictionary=False)
        cursor.execute(
            "UPDATE notificaciones SET leida = TRUE WHERE id_notificacion = %s AND id_usuario = %s",
            (notificacion_id, auth["id"]),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Notificación no encontrada.")
        conexion.commit()
        return {"ok": True}
    finally:
        if conexion:
            _cerrar(conexion, cursor)
            
@app.get("/imagenes-reportes/{token}")
def obtener_imagen_reporte(token: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", token or ""):
        raise HTTPException(status_code=404, detail="Imagen no encontrada.")

    conexion = cursor = None

    try:
        conexion, cursor = _abrir_cursor(dictionary=False)

        cursor.execute(
            """SELECT imagen_mime, imagen_binario
               FROM reportes
               WHERE imagen_url = %s
               LIMIT 1""",
            (f"/imagenes-reportes/{token}",),
        )

        fila = cursor.fetchone()

        if not fila:
            raise HTTPException(status_code=404, detail="Imagen no encontrada.")

        mime_type, contenido = fila

        if mime_type not in ("image/jpeg", "image/png"):
            raise HTTPException(status_code=415, detail="Tipo de imagen no admitido.")

        return Response(
            content=contenido,
            media_type=mime_type,
            headers={
                "Cache-Control": "public, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )

    finally:
        if conexion:
            _cerrar(conexion, cursor)


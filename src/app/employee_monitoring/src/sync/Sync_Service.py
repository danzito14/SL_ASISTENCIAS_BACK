# employee_monitoring/sync/Sync_Service.py
"""
Orquestador de la sincronización nómina SYS21 → PostgreSQL.

Por cada origen (nómina):
  1. resetea visto=False y carga el estado previo (hashes/foto) y el mapa id_trabajador.
  2. lee la nómina (streaming) → mapea → calcula hash_datos → detecta nuevos/modificados.
  3. upsert bulk de trabajadores (ON CONFLICT id_emp,origen) + upsert de sync_estado.
  4. fase de fotos (salvo solo_datos): por SFTP detecta foto nueva/cambiada, valida
     localmente, extrae embedding vía recognition (en paralelo) y crea/reemplaza el
     embedding. Lo que no pasa va a fotos_pendientes con su motivo (no aborta el lote).
     En las corridas de madrugada (SYNC_RECUPERAR_ROSTROS_HORAS) también reprocesa la
     foto SIN cambio de quien quedó 'ok' pero ya no tiene embedding (re-insertado tras
     un borrado en cascada, o rostro borrado en el panel).
  5. baja lógica de desaparecidos (visto=False).

Tolerante a fallos: una foto que falla solo va a fotos_pendientes; un origen caído se
marca como fallido pero no impide procesar el otro. Commit por lote (idempotente).
"""
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from src.core.config import settings
from src.models.AreaTrabajo_Trabajador_Model import Trabajador
from src.models.Embedding_Model import Embedding
from src.models.FotoPendiente_Model import MOTIVOS_MAPEO, FotoPendiente
from src.models.SyncEstado_Model import SyncEstado
from src.services.Bulk_Service import bulk_service
from src.services.Cloudinary_Service import cloudinary_service
from src.services.Embedding_Service import embedding_service
from src.services.Recognition_Service import recognition_service
from src.sources import sys21_reader
from src.sources.foto_sftp_client import FotoSFTPClient
from src.sync import hashing, mapping
from src.sync.clasificador_areas import ClasificacionAreas
from src.sync.foto_validacion import validar_foto_local
from src.schemas.Sync_Schema import SyncOrigenResultado, SyncRunResponse

logger = logging.getLogger(__name__)


@dataclass
class _Pendiente:
    """Una foto a re-tomar lista para procesar por recognition."""
    mapeado: "mapping.TrabajadorMapeado"
    id_trabajador: int
    foto_bytes: bytes
    hash_foto: str
    mtime: int | None
    size: int | None
    # URL en Cloudinary de ESTA misma foto si ya se copió antes (rostro recuperado):
    # no se vuelve a subir, solo se enlaza al trabajador.
    foto_url_previa: str | None = None


@dataclass
class _FotoCandidato:
    """Trabajador YA registrado, para el endpoint dedicado de fotos (/sync/fotos).
    Lo consume _procesar_fotos, que solo necesita id_emp e id_empresa."""
    id_emp: str
    id_empresa: int | None


class SyncService:

    def ejecutar_sync(
        self,
        db: Session,
        disparado_por: str = "manual",
        origenes: list[str] | None = None,
        solo_datos: bool = False,
    ) -> SyncRunResponse:
        inicio = datetime.now(timezone.utc)
        objetivos = origenes or list(settings.sys21_urls.keys())
        resumen = SyncRunResponse(disparado_por=disparado_por, solo_datos=solo_datos, inicio=inicio)
        # Historial de auditoría: los cambios del sync quedan firmados por él (si quien
        # lo lanzó a mano no se indicó ya en la sesión).
        db.info.setdefault("auditoria", {"usuario": f"sync SYS21 ({disparado_por})"})
        recuperar = self._toca_recuperar_rostros()

        for origen in objetivos:
            r = SyncOrigenResultado(origen=origen)
            try:
                # Una clasificación POR origen: puede crear áreas y, si el origen
                # falla (rollback), su índice no debe arrastrar áreas que ya no existen.
                clasificacion = ClasificacionAreas.construir(db)
                self._sincronizar_origen(db, origen, clasificacion, r, solo_datos, recuperar)
                r.areas_creadas = clasificacion.areas_creadas
            except Exception as exc:  # noqa: BLE001 — un origen no debe tumbar al otro
                db.rollback()
                r.ok = False
                r.detalle_error = str(exc)
                logger.exception("Sync[%s] falló: %s", origen, exc)
            resumen.por_origen.append(r)
            self._acumular(resumen, r)

        fin = datetime.now(timezone.utc)
        resumen.fin = fin
        resumen.duracion_seg = round((fin - inicio).total_seconds(), 2)
        resumen.mensaje = "Sincronización completada."
        logger.info(
            "Sync (%s) listo en %.1fs: %d leídos, %d nuevos, %d actualizados, "
            "%d omitidos, %d fotos ok, %d pendientes, %d desaparecidos, %d errores.",
            disparado_por, resumen.duracion_seg, resumen.leidos, resumen.nuevos,
            resumen.actualizados, resumen.omitidos, resumen.fotos_ok, resumen.fotos_pendientes,
            resumen.desaparecidos, resumen.errores,
        )
        return resumen

    # ── Endpoint dedicado: SOLO fotos de trabajadores ya registrados ──────────
    def ejecutar_fotos(
        self,
        db: Session,
        origenes: list[str] | None = None,
        limite: int | None = None,
        forzar: bool = False,
    ) -> SyncRunResponse:
        """
        Procesa SOLO las fotos de los trabajadores YA registrados (no re-lee SYS21).

        Args:
            origenes: orígenes a procesar (None = todos los configurados).
            limite:   procesar a lo más N por origen (útil para pruebas).
            forzar:   ignora el estado previo de la foto (reprocesa aunque no haya
                      cambiado mtime/size); útil para recalibrar umbrales.
        """
        inicio = datetime.now(timezone.utc)
        objetivos = origenes or list(settings.sys21_urls.keys())
        resumen = SyncRunResponse(disparado_por="fotos", solo_datos=False, inicio=inicio)
        recuperar = self._toca_recuperar_rostros()

        for origen in objetivos:
            r = SyncOrigenResultado(origen=origen)
            try:
                registrados = bulk_service.cargar_registrados(db, origen, limite=limite)
                candidatos = [_FotoCandidato(id_emp=row.id_emp, id_empresa=row.id_empresa) for row in registrados]
                id_trab_map = {(row.id_emp, origen): row.id_trabajador for row in registrados}
                estado_prev = {} if forzar else bulk_service.cargar_estado(db, origen)
                r.leidos = len(candidatos)
                self._procesar_fotos(db, origen, candidatos, id_trab_map, estado_prev, r, recuperar)
            except Exception as exc:  # noqa: BLE001 — un origen no debe tumbar al otro
                db.rollback()
                r.ok = False
                r.detalle_error = str(exc)
                logger.exception("Fotos[%s] falló: %s", origen, exc)
            resumen.por_origen.append(r)
            self._acumular(resumen, r)

        fin = datetime.now(timezone.utc)
        resumen.fin = fin
        resumen.duracion_seg = round((fin - inicio).total_seconds(), 2)
        resumen.mensaje = "Procesamiento de fotos completado."
        logger.info(
            "Fotos listo en %.1fs: %d candidatos, %d fotos ok, %d pendientes, %d errores.",
            resumen.duracion_seg, resumen.leidos, resumen.fotos_ok, resumen.fotos_pendientes, resumen.errores,
        )
        return resumen

    # ── Por origen ────────────────────────────────────────────────────────────
    def _sincronizar_origen(
        self,
        db: Session,
        origen: str,
        clasificacion: ClasificacionAreas,
        r: SyncOrigenResultado,
        solo_datos: bool,
        recuperar_rostros: bool = False,
    ) -> None:
        bulk_service.resetear_visto(db, origen)
        estado_prev = bulk_service.cargar_estado(db, origen)
        # Trabajadores que YA existen (id_emp poblado). Si un empleado está en
        # sync_estado pero su trabajador ya no existe (p.ej. borrado en cascada al
        # eliminar un área), hay que re-insertarlo aunque su hash no haya cambiado.
        ya_registrados = bulk_service.cargar_id_trabajadores(db, origen)
        ahora = datetime.now(timezone.utc)

        # 1) Leer y mapear TODA la nómina (los inválidos van a pendientes).
        crudos: list[mapping.TrabajadorMapeado] = []
        no_mapeados: set[str] = set()
        for fila in sys21_reader.leer_empleados(origen):
            r.leidos += 1
            mapeado, motivo = mapping.mapear_fila(fila, clasificacion)
            if mapeado is None:
                r.errores += 1
                no_mapeados.add(str(fila.get("id_emp")))
                self._registrar_pendiente(
                    db, str(fila.get("id_emp")), origen, None, None, motivo,
                    detalle=f"empresa={fila.get('empresa_origen')} "
                            f"area_codigo={fila.get('area_codigo')} area_nombre={fila.get('area_nombre')}",
                )
                continue
            crudos.append(mapeado)

        # Los rechazos de mapeo de corridas anteriores que YA no fallan (se agregó su
        # regla/área, o ya no están en la nómina) se cierran: así /emp_sync/reglas/sin-regla
        # solo muestra lo que sigue pendiente.
        self._resolver_pendientes_mapeo(db, origen, no_mapeados)

        # 2) Omitir homónimos para NO recrear duplicados: los que ya están en una
        #    nómina de mayor prioridad (comercial > agrícola) y los 'II/III...' cuyo
        #    nombre base ya se conserva en este mismo origen.
        mapeados = self._omitir_homonimos(db, origen, crudos, r)

        # 3) Decidir nuevos/modificados y armar los lotes de upsert.
        filas_trab: list[dict] = []      # trabajadores nuevos/modificados → upsert
        filas_sync: list[dict] = []      # sync_estado de los CONSERVADOS → upsert
        for mapeado in mapeados:
            clave = (mapeado.id_emp, origen)
            h = hashing.hash_datos(mapeado.as_trabajador_dict())
            prev = estado_prev.get(clave)
            if prev is None or clave not in ya_registrados:
                # Nuevo, o huérfano (en sync_estado pero sin trabajador) → re-insertar.
                r.nuevos += 1
                filas_trab.append(mapeado.as_trabajador_dict())
            elif prev["hash_datos"] != h:
                r.actualizados += 1
                filas_trab.append(mapeado.as_trabajador_dict())
            else:
                r.sin_cambio += 1

            filas_sync.append({
                "id_emp": mapeado.id_emp,
                "origen_nomina": origen,
                "id_empresa": mapeado.id_empresa,
                "hash_datos": h,
                "visto_en_ultima_corrida": True,
                "ultima_sync": ahora,
            })

        # Persistir datos (bulk) y el estado de sync de todos los vistos.
        bulk_service.upsert_trabajadores(db, filas_trab, settings.SYNC_BATCH_SIZE)
        bulk_service.upsert_sync_estado(
            db, filas_sync,
            columnas_update=("id_empresa", "hash_datos", "visto_en_ultima_corrida", "ultima_sync"),
            batch_size=settings.SYNC_BATCH_SIZE,
        )
        db.commit()

        # Fase de fotos (necesita el id_trabajador de TODOS los vistos).
        if not solo_datos:
            id_trab_map = bulk_service.cargar_id_trabajadores(db, origen)
            self._procesar_fotos(db, origen, mapeados, id_trab_map, estado_prev, r, recuperar_rostros)

        # Desaparecidos → baja lógica.
        r.desaparecidos = bulk_service.soft_delete_no_vistos(db, origen)
        db.commit()

    # ── Omitir homónimos (para no recrear duplicados) ─────────────────────────
    def _omitir_homonimos(
        self,
        db: Session,
        origen: str,
        crudos: list[mapping.TrabajadorMapeado],
        r: SyncOrigenResultado,
    ) -> list[mapping.TrabajadorMapeado]:
        """
        Filtra homónimos para que el sync NO recree los duplicados que se limpiaron:

          - CRUZANDO orígenes: si el nombre ya existe ACTIVO en una nómina de mayor
            prioridad (comercial > agrícola), se omite (gana la de mayor prioridad).
          - MISMO origen: los que traen sufijo romano (II, III...) cuyo nombre base ya
            se conserva en esta corrida se omiten (son la re-alta de la misma persona).

        Dos homónimos SIN numeral en el mismo origen se conservan ambos (podrían ser
        personas distintas). Los omitidos no entran al upsert ni a sync_estado, así que
        si ya existían, la fase de 'desaparecidos' los deja inactivos.
        """
        # Nombres activos de las nóminas que mandan (la comercial cuando corre agrícola).
        prioritarios = {
            mapping.clave_nombre(nombre, apellido)
            for (nombre, apellido) in bulk_service.cargar_nombres_activos(
                db, mapping.origenes_de_mayor_prioridad(origen)
            )
        }
        prioritarios.discard("")

        # Procesar primero los SIN numeral: así el nombre base se conserva y el 'II' se omite.
        ordenados = sorted(
            crudos,
            key=lambda m: (1 if mapping.tiene_sufijo_romano(m.nombre, m.apellido) else 0, m.id_emp),
        )

        conservados: list[mapping.TrabajadorMapeado] = []
        vistos: set[str] = set()
        for m in ordenados:
            clave = mapping.clave_nombre(m.nombre, m.apellido)
            if not clave:
                conservados.append(m)                      # sin nombre → no se deduplica
                continue
            if clave in prioritarios:                       # ya está en la nómina que manda
                r.omitidos += 1
                logger.info("Sync[%s]: omitido id_emp=%s '%s %s' (ya está en nómina de mayor prioridad).",
                            origen, m.id_emp, m.nombre, m.apellido)
                continue
            if clave in vistos and mapping.tiene_sufijo_romano(m.nombre, m.apellido):
                r.omitidos += 1                             # es el 'II/III...' y el base ya se conserva
                logger.info("Sync[%s]: omitido id_emp=%s '%s %s' (duplicado con sufijo romano).",
                            origen, m.id_emp, m.nombre, m.apellido)
                continue
            vistos.add(clave)
            conservados.append(m)
        return conservados

    # ── Fase de fotos ─────────────────────────────────────────────────────────
    def _procesar_fotos(
        self,
        db: Session,
        origen: str,
        mapeados: list[mapping.TrabajadorMapeado],
        id_trab_map: dict[tuple[str, str], int],
        estado_prev: dict[tuple[str, str], dict],
        r: SyncOrigenResultado,
        recuperar_rostros: bool = False,
    ) -> None:
        try:
            sftp = FotoSFTPClient()
            sftp.conectar()
        except Exception as exc:  # noqa: BLE001 — sin SFTP no hay fotos, pero los datos ya están
            logger.error("Sync[%s]: no se pudo abrir SFTP, se omiten fotos: %s", origen, exc)
            return

        try:
            for lote in _chunks(mapeados, settings.SYNC_BATCH_SIZE):
                a_reconocer: list[_Pendiente] = []
                a_subir: list[tuple[str, bytes]] = []   # (id_emp, foto) aceptadas → Cloudinary
                a_enlazar: dict[str, str] = {}          # id_emp → URL ya en Cloudinary (misma foto)

                # Quiénes del lote tienen hoy embedding (1 consulta por lote, sin N+1).
                # Solo hace falta en las corridas que recuperan rostros (madrugada).
                con_embedding = self._ids_con_embedding(
                    db, [i for i in (id_trab_map.get((m.id_emp, origen)) for m in lote) if i is not None]
                ) if recuperar_rostros else set()
                recuperar = 0

                # A) stat + descarga + validación local (serial: SFTP no es thread-safe)
                for m in lote:
                    id_trab = id_trab_map.get((m.id_emp, origen))
                    if id_trab is None:
                        continue  # debería existir tras el upsert; defensivo
                    prev = estado_prev.get((m.id_emp, origen))
                    existe, mtime, size = sftp.stat_por_id_emp(m.id_emp)

                    if not existe:
                        self._actualizar_estado_foto(db, m.id_emp, origen, "sin_foto", None, None, None)
                        self._registrar_pendiente(db, m.id_emp, origen, m.id_empresa, id_trab, "sin_foto")
                        r.fotos_pendientes += 1
                        continue

                    # Sin cambio de foto (mismo mtime/size) → no reprocesar. Si ya estaba
                    # aceptada pero aún no tiene copia en Cloudinary, solo se sube.
                    # EXCEPCIÓN (solo de madrugada): 'ok' pero SIN embedding → se perdió el
                    # rostro (el trabajador se borró en cascada y se re-insertó con otro id,
                    # o se borró en el panel). Se reprocesa para volver a registrarlo solo.
                    sin_cambio = bool(prev) and prev["foto_mtime"] == mtime \
                        and prev["foto_size"] == size and prev["estado_foto"] in ("ok", "pendiente")
                    perdio_rostro = recuperar_rostros and sin_cambio \
                        and prev["estado_foto"] == "ok" and id_trab not in con_embedding
                    if sin_cambio and not perdio_rostro:
                        if prev["estado_foto"] == "ok" and not prev.get("foto_url") \
                                and cloudinary_service.activo:
                            data = sftp.descargar_por_id_emp(m.id_emp)
                            if data:
                                a_subir.append((m.id_emp, data))
                        continue

                    data = sftp.descargar_por_id_emp(m.id_emp)
                    ok, motivo = validar_foto_local(data)
                    if not ok:
                        h = hashing.hash_foto(data) if data else None
                        self._actualizar_estado_foto(db, m.id_emp, origen, "pendiente", h, mtime, size)
                        self._registrar_pendiente(db, m.id_emp, origen, m.id_empresa, id_trab, motivo)
                        r.fotos_pendientes += 1
                        continue

                    h = hashing.hash_foto(data)
                    url_previa = None
                    if perdio_rostro:
                        recuperar += 1
                        if prev.get("foto_url") and prev.get("hash_foto") == h:
                            url_previa = prev["foto_url"]
                    a_reconocer.append(_Pendiente(
                        mapeado=m, id_trabajador=id_trab, foto_bytes=data,
                        hash_foto=h, mtime=mtime, size=size, foto_url_previa=url_previa,
                    ))

                if recuperar:
                    logger.info("Sync[%s]: %d trabajadores con foto 'ok' pero sin rostro → se reprocesan.",
                                origen, recuperar)

                # B) recognition en paralelo (I/O HTTP)
                resultados: dict[int, dict | None] = {}
                if a_reconocer:
                    with ThreadPoolExecutor(max_workers=settings.SYNC_RECOG_CONCURRENCY) as ex:
                        futuros = {
                            ex.submit(recognition_service.extraer, p.foto_bytes): i
                            for i, p in enumerate(a_reconocer)
                        }
                        for fut in as_completed(futuros):
                            i = futuros[fut]
                            try:
                                resultados[i] = fut.result()
                            except Exception:  # noqa: BLE001
                                resultados[i] = None

                # C) aplicar resultados (serial: escritura a BD)
                for i, p in enumerate(a_reconocer):
                    res = resultados.get(i)
                    motivo = self._evaluar_recognition(res, db, p.id_trabajador, p.mapeado.id_empresa)

                    if motivo == "recognition_no_disponible":
                        # Transitorio: NO guardamos hash → se reintenta en la próxima corrida.
                        self._registrar_pendiente(db, p.mapeado.id_emp, origen, p.mapeado.id_empresa,
                                                  p.id_trabajador, motivo)
                        r.fotos_pendientes += 1
                        continue

                    if motivo is not None:
                        # Foto mala persistente: guardamos su hash para no reprocesarla igual.
                        self._actualizar_estado_foto(db, p.mapeado.id_emp, origen, "pendiente",
                                                     p.hash_foto, p.mtime, p.size)
                        self._registrar_pendiente(db, p.mapeado.id_emp, origen, p.mapeado.id_empresa,
                                                  p.id_trabajador, motivo, detalle=self._metricas_detalle(res))
                        r.fotos_pendientes += 1
                        continue

                    cara = {"embedding": res["embedding"], "det_score": res["det_score"]}
                    self._crear_o_reemplazar_embedding(db, p.id_trabajador, cara)
                    self._resolver_pendientes(db, p.mapeado.id_emp, origen)
                    self._actualizar_estado_foto(db, p.mapeado.id_emp, origen, "ok",
                                                 p.hash_foto, p.mtime, p.size, marca_ok=True)
                    r.fotos_ok += 1
                    if p.foto_url_previa:
                        a_enlazar[p.mapeado.id_emp] = p.foto_url_previa  # misma foto: no se re-sube
                    else:
                        a_subir.append((p.mapeado.id_emp, p.foto_bytes))

                db.commit()

                # D) copia en Cloudinary de las aceptadas (I/O en paralelo; si falla, la URL
                #    queda NULL y se reintenta en la próxima corrida).
                self._enlazar_fotos_previas(db, origen, a_enlazar)
                self._subir_a_cloudinary(db, origen, a_subir, r)
        finally:
            sftp.cerrar()

    @staticmethod
    def _toca_recuperar_rostros() -> bool:
        """¿La corrida que arranca AHORA cae en la ventana de recuperación (hora local)?
        Se decide una vez al inicio: una corrida de las 3:00 que se alarga sigue recuperando."""
        hora = datetime.now(ZoneInfo(settings.SYNC_TZ)).hour
        toca = hora in settings.recuperar_rostros_horas
        if toca:
            logger.info("Sync: corrida de las %02d h → incluye recuperación de rostros perdidos.", hora)
        return toca

    @staticmethod
    def _ids_con_embedding(db: Session, ids: list[int]) -> set[int]:
        """De esos id_trabajador, cuáles tienen embedding (lo mismo que 'Rostro registrado')."""
        if not ids:
            return set()
        return set(db.scalars(
            select(Embedding.id_trabajador).where(Embedding.id_trabajador.in_(ids))
        ).all())

    @staticmethod
    def _enlazar_fotos_previas(db: Session, origen: str, urls: dict[str, str]) -> None:
        """Rostro recuperado con la MISMA foto que ya está en Cloudinary: no se re-sube, solo
        se deja su URL en el trabajador si no la tiene (el re-insertado nace sin foto_url)."""
        if not urls:
            return
        ahora = datetime.now(timezone.utc)
        for id_emp, url in urls.items():
            db.execute(
                update(Trabajador)
                .where(Trabajador.id_emp == id_emp, Trabajador.origen_nomina == origen,
                       Trabajador.foto_url.is_(None))
                .values(foto_url=url, foto_subida_en=ahora)
            )
        db.commit()

    def _subir_a_cloudinary(self, db: Session, origen: str, fotos: list[tuple[str, bytes]],
                            r: SyncOrigenResultado) -> None:
        if not fotos or not cloudinary_service.activo:
            return
        urls: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=settings.CLODINARY_CONCURRENCIA) as ex:
            futuros = {ex.submit(cloudinary_service.subir_foto_trabajador, data, origen, id_emp): id_emp
                       for id_emp, data in fotos}
            for fut in as_completed(futuros):
                try:
                    url = fut.result()
                except Exception:  # noqa: BLE001
                    url = None
                if url:
                    urls[futuros[fut]] = url
        ahora = datetime.now(timezone.utc)
        for id_emp, url in urls.items():
            db.execute(
                update(SyncEstado)
                .where(SyncEstado.id_emp == id_emp, SyncEstado.origen_nomina == origen)
                .values(foto_url=url, foto_subida_en=ahora)
            )
            # La foto que consulta el sistema (la misma que actualiza el panel de workers).
            db.execute(
                update(Trabajador)
                .where(Trabajador.id_emp == id_emp, Trabajador.origen_nomina == origen)
                .values(foto_url=url, foto_subida_en=ahora)
            )
        db.commit()
        r.fotos_subidas += len(urls)
        if len(urls) < len(fotos):
            logger.warning("Sync[%s]: %d de %d fotos no se pudieron subir a Cloudinary (se reintentan).",
                           origen, len(fotos) - len(urls), len(fotos))

    # ── Helpers ───────────────────────────────────────────────────────────────
    def _evaluar_recognition(self, res: dict | None, db: Session, id_trab: int,
                             id_empresa: int | None) -> str | None:
        """Aplica la cadena de validación de recognition. Devuelve motivo o None si pasa."""
        if res is None:
            return "recognition_no_disponible"
        if res.get("estado") == "no_rostro":
            return "no_rostro"
        # Una sola cara (si hay 2+, recognition tomó la más grande → ambiguo).
        if settings.FOTO_EXIGIR_UNA_CARA and (res.get("num_caras") or 1) > 1:
            return "multiples_caras"
        # Cara bien detectada.
        if (res.get("det_score") or 0) < settings.FOTO_DET_SCORE_MIN:
            return "det_score_bajo"
        # Cara suficientemente grande (no lejana).
        if (res.get("face_ratio") or 0) < settings.FOTO_MIN_FACE_RATIO:
            return "cara_pequena"
        # Pose frontal. pose = [pitch, yaw, roll] (InsightFace); si no viene, se omite.
        pose = res.get("pose")
        if pose and len(pose) >= 2:
            if abs(pose[0]) > settings.FOTO_MAX_PITCH or abs(pose[1]) > settings.FOTO_MAX_YAW:
                return "pose_no_frontal"
        # Nitidez (varianza del Laplaciano).
        if (res.get("blur") or 0) < settings.FOTO_BLUR_MIN:
            return "borrosa"
        # Anti-spoofing (hoy NO exigido; activar FOTO_EXIGIR_ANTISPOOF cuando esté listo).
        if settings.FOTO_EXIGIR_ANTISPOOF:
            if not res.get("es_real"):
                return "spoofing"
            anti = res.get("antispoof")
            if anti is not None and not anti.get("es_real"):
                return "spoofing"
        # Anti-duplicado por empresa (excluye al propio trabajador para recapturas).
        dup = embedding_service.buscar_duplicado(
            res["embedding"], db, excluir_id_trabajador=id_trab, id_empresa=id_empresa
        )
        if dup is not None:
            return "duplicado"
        return None

    def _crear_o_reemplazar_embedding(self, db: Session, id_trabajador: int, cara: dict) -> None:
        """Crea el embedding del trabajador o reemplaza el vector si ya tenía uno (1:1)."""
        existente = db.query(Embedding).filter(Embedding.id_trabajador == id_trabajador).first()
        if existente is None:
            existente = Embedding(id_trabajador=id_trabajador)
            db.add(existente)
        embedding_service._aplicar_cara(existente, cara, db)

    def _actualizar_estado_foto(self, db: Session, id_emp: str, origen: str, estado_foto: str,
                                hash_foto: str | None, mtime: int | None, size: int | None,
                                marca_ok: bool = False) -> None:
        valores = {
            "estado_foto": estado_foto, "hash_foto": hash_foto,
            "foto_mtime": mtime, "foto_size": size,
        }
        if marca_ok:
            valores["ultima_sync_ok"] = datetime.now(timezone.utc)
        db.execute(
            update(SyncEstado)
            .where(SyncEstado.id_emp == id_emp, SyncEstado.origen_nomina == origen)
            .values(**valores)
        )

    @staticmethod
    def _metricas_detalle(res: dict | None) -> str | None:
        """Resumen de las señales medidas (para calibrar umbrales desde fotos_pendientes)."""
        if not res:
            return None
        return (
            f"det_score={res.get('det_score')} num_caras={res.get('num_caras')} "
            f"face_ratio={res.get('face_ratio')} blur={res.get('blur')} pose={res.get('pose')}"
        )

    def _registrar_pendiente(self, db: Session, id_emp: str, origen: str, id_empresa: int | None,
                             id_trabajador: int | None, motivo: str, detalle: str | None = None) -> None:
        """Registra/actualiza la foto pendiente abierta de un empleado (sin duplicar)."""
        abierta = (
            db.query(FotoPendiente)
            .filter(
                FotoPendiente.id_emp == id_emp,
                FotoPendiente.origen_nomina == origen,
                FotoPendiente.estado == "pendiente",
            )
            .first()
        )
        if abierta is not None:
            abierta.motivo = motivo
            abierta.detalle = detalle
            abierta.id_trabajador = id_trabajador
            abierta.id_empresa = id_empresa
            abierta.fecha = datetime.now(timezone.utc)
        else:
            db.add(FotoPendiente(
                id_emp=id_emp, origen_nomina=origen, id_trabajador=id_trabajador,
                id_empresa=id_empresa, motivo=motivo, detalle=detalle, estado="pendiente",
            ))

    def _resolver_pendientes(self, db: Session, id_emp: str, origen: str) -> None:
        """Cierra (resuelto) las fotos pendientes abiertas cuando la foto ya pasó."""
        db.execute(
            update(FotoPendiente)
            .where(
                FotoPendiente.id_emp == id_emp,
                FotoPendiente.origen_nomina == origen,
                FotoPendiente.estado == "pendiente",
            )
            .values(estado="resuelto")
        )

    def _resolver_pendientes_mapeo(self, db: Session, origen: str, siguen_fallando: set[str]) -> None:
        """Cierra (resuelto) los rechazos de mapeo abiertos de quien ya no falla."""
        stmt = (
            update(FotoPendiente)
            .where(
                FotoPendiente.origen_nomina == origen,
                FotoPendiente.estado == "pendiente",
                FotoPendiente.motivo.in_(MOTIVOS_MAPEO),
            )
            .values(estado="resuelto")
        )
        if siguen_fallando:
            stmt = stmt.where(FotoPendiente.id_emp.notin_(siguen_fallando))
        db.execute(stmt)

    @staticmethod
    def _acumular(resumen: SyncRunResponse, r: SyncOrigenResultado) -> None:
        resumen.leidos += r.leidos
        resumen.nuevos += r.nuevos
        resumen.actualizados += r.actualizados
        resumen.sin_cambio += r.sin_cambio
        resumen.omitidos += r.omitidos
        resumen.fotos_ok += r.fotos_ok
        resumen.fotos_pendientes += r.fotos_pendientes
        resumen.fotos_subidas += r.fotos_subidas
        resumen.desaparecidos += r.desaparecidos
        resumen.errores += r.errores


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


sync_service = SyncService()

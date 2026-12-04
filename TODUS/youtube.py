"""Selección de calidad y descarga de YouTube mediante yt-dlp."""
import asyncio
import base64
import os
import threading
import time
import uuid

import yt_dlp

from config import TEMP_DIR, YOUTUBE_HEADERS
from keyboards import get_cancel_keyboard, get_youtube_quality_keyboard
from state import (
    DOWNLOAD_PENDING,
    YOUTUBE_SELECTIONS,
    _can_enqueue_download,
    _download_register,
    _download_unregister,
    _get_download_sem_for,
    _limpiar_cancelacion,
    _registrar_cancelacion,
    _download_position,
)
from transfer import _watch_position
from upload import process_and_upload
from utils import (
    _eliminar_archivo_seguro,
    _run_blocking,
    encode_filename,
    format_eta,
    format_size,
    format_speed,
    make_progress_bar,
)


_SELECTION_TTL_SECONDS = 30 * 60
_COOKIE_LOCK = threading.Lock()
_COOKIE_FILE = None


def _youtube_cookie_options():
    """Prepara cookies desde Secrets y devuelve las opciones para yt-dlp.

    Secrets compatibles:
      - YOUTUBE_COOKIES_B64: contenido Netscape codificado en Base64.
      - YOUTUBE_COOKIES: contenido Netscape en texto con saltos de línea.

    También acepta YOUTUBE_COOKIES_FILE para una ruta local ya existente.
    """
    global _COOKIE_FILE

    existing_file = os.environ.get("YOUTUBE_COOKIES_FILE", "").strip()
    if existing_file:
        if not os.path.isfile(existing_file):
            raise FileNotFoundError(
                "YOUTUBE_COOKIES_FILE está configurada, pero el archivo no existe."
            )
        return {"cookiefile": existing_file}

    cookies_b64 = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()
    cookies_text = os.environ.get("YOUTUBE_COOKIES", "")

    if cookies_b64:
        try:
            cookies_data = base64.b64decode(
                cookies_b64,
                validate=True,
            )
        except Exception as error:
            raise ValueError(
                "YOUTUBE_COOKIES_B64 no contiene Base64 válido."
            ) from error
    elif cookies_text.strip():
        cookies_data = cookies_text.encode("utf-8")
    else:
        return {}

    with _COOKIE_LOCK:
        # El archivo se crea una sola vez por proceso. No se imprime ni se
        # incluye el contenido de las cookies en mensajes de error.
        if _COOKIE_FILE and os.path.isfile(_COOKIE_FILE):
            return {"cookiefile": _COOKIE_FILE}

        cookie_dir = os.path.join(TEMP_DIR, "private")
        os.makedirs(cookie_dir, mode=0o700, exist_ok=True)

        cookie_file = os.path.join(cookie_dir, "youtube-cookies.txt")

        # Añade la cabecera esperada si el secreto no la incluye.
        first_line = cookies_data.splitlines()[:1]
        has_header = bool(
            first_line
            and first_line[0].lstrip().startswith(
                (b"# Netscape HTTP Cookie File", b"# HTTP Cookie File")
            )
        )
        if not has_header:
            cookies_data = b"# Netscape HTTP Cookie File\n" + cookies_data

        try:
            with open(cookie_file, "wb") as file:
                file.write(cookies_data)
            os.chmod(cookie_file, 0o600)
        except OSError as error:
            raise RuntimeError(
                "No se pudo crear el archivo temporal de cookies de YouTube."
            ) from error

        _COOKIE_FILE = cookie_file
        return {"cookiefile": cookie_file}


def _estimate_format_size(fmt, duration, audio_bitrate=0):
    """Estima el tamaño del formato, sumando audio si el formato no lo incluye."""
    size = fmt.get("filesize") or fmt.get("filesize_approx")

    if not size:
        bitrate = fmt.get("tbr") or 0
        if duration and bitrate:
            size = int(duration * bitrate * 1000 / 8)

    if fmt.get("acodec") in (None, "none") and audio_bitrate and duration:
        size = (size or 0) + int(duration * audio_bitrate * 1000 / 8)

    return int(size or 0)


def _build_quality_options(info):
    """Devuelve una opción representativa por resolución."""
    formats = info.get("formats") or []
    duration = info.get("duration") or 0

    audio_formats = [
        fmt for fmt in formats
        if fmt.get("acodec") not in (None, "none")
        and fmt.get("vcodec") in (None, "none")
    ]
    best_audio = max(
        audio_formats,
        key=lambda fmt: fmt.get("abr") or fmt.get("tbr") or 0,
        default={},
    )
    audio_bitrate = (
        best_audio.get("abr")
        or best_audio.get("tbr")
        or 0
    )

    by_height = {}
    for fmt in formats:
        if fmt.get("vcodec") in (None, "none"):
            continue

        height = fmt.get("height")
        format_id = fmt.get("format_id")
        if not height or not format_id:
            continue

        current = by_height.get(height)
        current_score = (
            (current.get("tbr") or 0),
            current.get("acodec") not in (None, "none"),
        ) if current else (-1, False)
        score = (
            (fmt.get("tbr") or 0),
            fmt.get("acodec") not in (None, "none"),
        )

        if current is None or score > current_score:
            by_height[height] = fmt

    options = []
    for height in sorted(by_height, reverse=True)[:12]:
        fmt = by_height[height]
        format_id = fmt["format_id"]
        has_audio = fmt.get("acodec") not in (None, "none")

        if has_audio:
            selector = format_id
        else:
            # Combina el formato de video seleccionado con audio.
            selector = f"{format_id}+bestaudio"

        size = _estimate_format_size(
            fmt,
            duration,
            audio_bitrate=audio_bitrate,
        )
        size_text = f"~{format_size(size)}" if size else "tamaño n/d"

        options.append({
            "selector": selector,
            "label": f"{height}p · {size_text}",
        })

    if not options:
        options.append({
            "selector": "bestvideo+bestaudio/best",
            "label": "Mejor disponible · tamaño n/d",
        })

    return options


def _purge_expired_selections():
    now = time.time()
    expired = [
        token
        for token, selection in YOUTUBE_SELECTIONS.items()
        if now - selection["created_at"] > _SELECTION_TTL_SECONDS
    ]
    for token in expired:
        YOUTUBE_SELECTIONS.pop(token, None)


def _extract_url(text):
    """Acepta tanto una URL como el formato /yt URL."""
    value = (text or "").strip()
    parts = value.split(maxsplit=1)

    if parts and parts[0].split("@", 1)[0].lower() == "/yt":
        return parts[1].strip() if len(parts) > 1 else ""

    return value


async def begin_youtube_selection(client, message, text):
    """Analiza el video y muestra el teclado de calidades."""
    url = _extract_url(text)
    if not url:
        await message.reply_text("❌ Uso: `/yt <URL de YouTube>`")
        return

    status_msg = await message.reply_text(
        "🔎 **Consultando calidades de YouTube...**"
    )

    try:
        def _extract_info():
            options = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
                "http_headers": YOUTUBE_HEADERS,
                **_youtube_cookie_options(),
            }
            with yt_dlp.YoutubeDL(options) as ydl:
                return ydl.extract_info(url, download=False)

        info = await _run_blocking(_extract_info)
        title = (info.get("title") or "").strip() or "Video de YouTube"
        options = _build_quality_options(info)

        _purge_expired_selections()
        token = uuid.uuid4().hex[:12]
        YOUTUBE_SELECTIONS[token] = {
            "user_id": message.from_user.id,
            "url": url,
            "title": title,
            "chat_id": message.chat.id,
            "message_id": message.id,
            "options": options,
            "created_at": time.time(),
        }

        await status_msg.edit_text(
            f"🎬 **Elige la calidad**\n"
            f"📄 `{title[:150]}`\n\n"
            "El tamaño indicado es aproximado.",
            reply_markup=get_youtube_quality_keyboard(token, options),
        )

    except Exception as error:
        try:
            await status_msg.edit_text(
                f"❌ Error al consultar YouTube: {error}"
            )
        except Exception:
            pass


async def handle_youtube_callback(client, callback):
    """Procesa los botones de calidad/cancelación y realiza la descarga."""
    data = callback.data or ""
    user_id = callback.from_user.id

    if data.startswith("ytcancel:"):
        token = data.split(":", 1)[1]
        selection = YOUTUBE_SELECTIONS.get(token)

        if not selection:
            await callback.answer("Esta selección expiró.", show_alert=True)
            return

        if selection["user_id"] != user_id:
            await callback.answer(
                "Esta selección pertenece a otro usuario.",
                show_alert=True,
            )
            return

        YOUTUBE_SELECTIONS.pop(token, None)
        await callback.answer("Selección cancelada.")
        try:
            await callback.message.edit_text("🛑 **Selección cancelada.**")
        except Exception:
            pass
        return

    try:
        _, token, index_text = data.split(":", 2)
        option_index = int(index_text)
    except (ValueError, TypeError):
        await callback.answer("Selección inválida.", show_alert=True)
        return

    selection = YOUTUBE_SELECTIONS.get(token)
    if not selection:
        await callback.answer("Esta selección expiró.", show_alert=True)
        return

    if selection["user_id"] != user_id:
        await callback.answer(
            "Esta selección pertenece a otro usuario.",
            show_alert=True,
        )
        return

    options = selection["options"]
    if option_index < 0 or option_index >= len(options):
        await callback.answer("Calidad inválida.", show_alert=True)
        return

    if not _can_enqueue_download(user_id):
        await callback.answer(
            "Ya alcanzaste el límite de descargas en cola.",
            show_alert=True,
        )
        return

    # Consume la selección para impedir que el mismo botón cree dos descargas.
    YOUTUBE_SELECTIONS.pop(token, None)
    selected = options[option_index]
    title = selection["title"]
    url = selection["url"]

    await callback.answer(f"Descargando {selected['label']}…")

    try:
        source_message = await client.get_messages(
            selection["chat_id"],
            selection["message_id"],
        )
    except Exception:
        source_message = None

    if not source_message:
        await callback.message.edit_text(
            "❌ No pude recuperar el mensaje original. Envía el enlace otra vez."
        )
        return

    cancel_id = uuid.uuid4().hex[:8]
    cancel_event = _registrar_cancelacion(cancel_id)
    safe_title = encode_filename(f"{title}.mp4")
    tmp_path = os.path.join(
        TEMP_DIR,
        f"u{user_id}",
        safe_title,
    )
    os.makedirs(os.path.dirname(tmp_path), exist_ok=True)

    status_msg = callback.message
    dl_job = None
    watcher_task = None

    try:
        await status_msg.edit_text(
            f"🎬 **Preparando descarga de YouTube...**\n"
            f"📄 `{safe_title}`\n"
            f"🎚️ Calidad: **{selected['label']}**",
            reply_markup=get_cancel_keyboard(cancel_id),
        )

        from downloads import _ensure_ffmpeg
        ffmpeg_dir = await _run_blocking(_ensure_ffmpeg)

        sem = _get_download_sem_for(user_id)
        dl_job = _download_register(user_id, safe_title)
        if dl_job in DOWNLOAD_PENDING:
            DOWNLOAD_PENDING[dl_job]["status"] = "pending"

        def _build_pending(pos):
            return (
                "🕒 **En cola de descarga...**\n"
                f"📄 `{safe_title}`\n"
                f"🎚️ Calidad: **{selected['label']}**\n"
                f"🔢 Posición: **{pos}**"
            )

        def _build_next():
            return (
                "⏳ **Eres el siguiente en descargar...**\n"
                f"📄 `{safe_title}`\n"
                f"🎚️ Calidad: **{selected['label']}**"
            )

        watcher_task = asyncio.create_task(_watch_position(
            job_id=dl_job,
            status_msg=status_msg,
            cancel_event=cancel_event,
            cancel_id=cancel_id,
            build_text_pending=_build_pending,
            build_text_next=_build_next,
            pos_fn=_download_position,
            job_status_fn=lambda jid: (
                DOWNLOAD_PENDING.get(jid, {}).get("status")
            ),
            get_status_trigger="downloading",
        ))

        loop = asyncio.get_running_loop()
        last_update = [0.0]
        last_ffmpeg_update = [0.0]

        async def _show_progress(downloaded, total, speed, eta):
            percent = downloaded * 100 / total if total else 0
            total_text = format_size(total) if total else "desconocido"

            try:
                await status_msg.edit_text(
                    "🎬 **Descargando YouTube...**\n"
                    f"📄 `{safe_title}`\n"
                    f"🎚️ Calidad: **{selected['label']}**\n"
                    f"`{make_progress_bar(percent)}` {percent:.1f}%\n"
                    f"📦 {format_size(downloaded)} / {total_text}\n"
                    f"🚀 {format_speed(speed)}\n"
                    f"⏳ ETA: {format_eta(eta)}",
                    reply_markup=get_cancel_keyboard(cancel_id),
                )
            except Exception:
                pass

        def _progress_hook(data):
            if cancel_event.is_set():
                raise yt_dlp.utils.DownloadError("Descarga cancelada")

            if data.get("status") != "downloading":
                return

            now = time.time()
            if now - last_update[0] < 1.2:
                return
            last_update[0] = now

            downloaded = data.get("downloaded_bytes") or 0
            total = (
                data.get("total_bytes")
                or data.get("total_bytes_estimate")
                or 0
            )
            speed = data.get("speed") or 0
            eta = data.get("eta") or 0

            loop.call_soon_threadsafe(
                lambda: asyncio.create_task(
                    _show_progress(downloaded, total, speed, eta)
                )
            )

        async def _show_ffmpeg_stage(stage):
            try:
                if stage == "started":
                    text = (
                        "🛠️ **FFmpeg: uniendo audio y video...**\n"
                        f"📄 `{safe_title}`\n"
                        f"🎚️ Calidad: **{selected['label']}**\n"
                        "⏳ Esta fase puede tardar un poco."
                    )
                elif stage == "processing":
                    text = (
                        "🛠️ **FFmpeg: procesando el video...**\n"
                        f"📄 `{safe_title}`\n"
                        f"🎚️ Calidad: **{selected['label']}**"
                    )
                else:
                    text = (
                        "✅ **FFmpeg terminó el procesamiento.**\n"
                        f"📄 `{safe_title}`\n"
                        "📤 Preparando la subida..."
                    )

                await status_msg.edit_text(
                    text,
                    reply_markup=get_cancel_keyboard(cancel_id),
                )
            except Exception:
                pass

        def _postprocessor_hook(data):
            # Los hooks de yt-dlp se ejecutan en el hilo de descarga.
            now = time.time()
            if now - last_ffmpeg_update[0] < 1.0:
                return
            last_ffmpeg_update[0] = now

            status = data.get("status")
            if status not in ("started", "processing", "finished"):
                return

            loop.call_soon_threadsafe(
                lambda current_status=status: asyncio.create_task(
                    _show_ffmpeg_stage(current_status)
                )
            )

        def _download_video():
            download_options = {
                "format": selected["selector"],
                "outtmpl": {"default": tmp_path},
                "merge_output_format": "mp4",
                "ffmpeg_location": ffmpeg_dir,
                "noplaylist": True,
                "overwrites": True,
                "continuedl": False,
                "quiet": True,
                "no_warnings": True,
                "http_headers": YOUTUBE_HEADERS,
                "progress_hooks": [_progress_hook],
                "postprocessor_hooks": [_postprocessor_hook],
                **_youtube_cookie_options(),
            }

            with yt_dlp.YoutubeDL(download_options) as ydl:
                ydl.download([url])

        async with sem:
            if cancel_event.is_set():
                raise asyncio.CancelledError()

            if dl_job in DOWNLOAD_PENDING:
                DOWNLOAD_PENDING[dl_job]["status"] = "downloading"

            if watcher_task:
                watcher_task.cancel()

            try:
                await _run_blocking(_download_video)
            except Exception:
                if cancel_event.is_set():
                    raise asyncio.CancelledError()
                raise

        if cancel_event.is_set():
            raise asyncio.CancelledError()

        if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) == 0:
            raise IOError("yt-dlp no generó un archivo válido")

        await status_msg.delete()
        await process_and_upload(
            client,
            source_message,
            tmp_path,
            safe_title,
            "youtube",
        )

    except asyncio.CancelledError:
        _eliminar_archivo_seguro(tmp_path)
        try:
            await status_msg.edit_text("🛑 **Descarga cancelada.**")
        except Exception:
            pass

    except Exception as error:
        _eliminar_archivo_seguro(tmp_path)
        try:
            await status_msg.edit_text(f"❌ Error YouTube: {error}")
        except Exception:
            pass

    finally:
        if watcher_task:
            watcher_task.cancel()
        if dl_job:
            _download_unregister(dl_job)
        _limpiar_cancelacion(cancel_id)

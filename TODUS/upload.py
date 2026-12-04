"""
upload.py — Subida a ToDus con cola, semáforo y watcher de posición.

Usa todus.default_host para decidir el endpoint (stickers o stream).
El comando /host cambia ese valor en caliente.
"""
import asyncio
import os
import threading
import time
import uuid

from pyrogram.types import LinkPreviewOptions

from config import ADMIN_ID, todus, is_admin
from db import (
    add_user_usage,
    add_history,
    get_user_quota,
    get_effective_quota,
    get_user_plan,
    get_user_file_count,
    add_resupload_history,
    get_history_resupload_count,
)
from keyboards import get_cancel_keyboard, get_file_keyboard
from state import (
    ACTIVE_TASKS,
    UPLOAD_PENDING,
    UPLOAD_JOB_COUNTER,
    USER_CHUNK_SIZES,
    _can_enqueue_upload,
    _get_upload_sem_for,
    _queue_position,
    _registrar_cancelacion,
    _limpiar_cancelacion,
    MAX_USER_UPLOAD_JOBS,
)
from utils import (
    format_size,
    _run_blocking,
    _eliminar_archivo_seguro,
    encode_filename,
    format_speed,
    make_progress_bar,
    format_eta,
)


class _EditableStatus:
    def __init__(self, client, chat_id, message):
        self.client = client
        self.chat_id = chat_id
        self.message = message

    async def edit_text(self, text, **kwargs):
        try:
            return await self.message.edit_text(text, **kwargs)
        except Exception as error:
            reason = str(error).lower()
            missing_message_markers = (
                "message to edit not found",
                "message_id_invalid",
                "messageidinvalid",
                "message to be edited not found",
                "message was deleted",
            )

            if not any(
                marker in reason
                for marker in missing_message_markers
            ):
                raise

            self.message = await self.client.send_message(
                self.chat_id,
                text,
                **kwargs,
            )
            return self.message


async def process_and_upload(
    client,
    message,
    local_path,
    original_name,
    plugin,
    status_message=None,
    history_id=None,
    host_override=None,
):
    global UPLOAD_JOB_COUNTER
    user_id = message.from_user.id
    is_resupload = plugin in ("resubir", "auto-recovery")

    if not os.path.exists(local_path):
        try:
            await message.reply("❌ Archivo local inexistente; no se sube.")
        except Exception:
            pass
        return

    file_size = os.path.getsize(local_path)

    if file_size == 0:
        try:
            await message.reply("❌ Archivo vacío (0 bytes); no se sube.")
        except Exception:
            pass
        _eliminar_archivo_seguro(local_path)
        return

    has_pending_normal_upload = any(
        info.get("user_id") == user_id and not info.get("is_resupload")
        for info in UPLOAD_PENDING.values()
    )

    if (
        not is_admin(user_id)
        and not is_resupload
        and (
            get_user_file_count(user_id) >= 1
            or has_pending_normal_upload
        )
    ):
        try:
            await message.reply(
                "❌ Ya tienes un archivo subido o en proceso. "
                "Elimínalo antes de subir otro."
            )
        except Exception:
            pass
        _eliminar_archivo_seguro(local_path)
        return

    if not _can_enqueue_upload(user_id):
        try:
            await message.reply(
                f"❌ Límite de cola alcanzado.\n"
                f"Ya tienes {MAX_USER_UPLOAD_JOBS} subidas activas."
            )
        except Exception:
            pass
        _eliminar_archivo_seguro(local_path)
        return

    if not is_admin(user_id) and not is_resupload:
        used, _ = get_user_quota(user_id)
        effective = get_effective_quota(user_id)

        if effective > 0 and used + file_size > effective:
            plan = get_user_plan(user_id)
            tipo = f"plan ({plan['label']})" if plan else "gratis"

            try:
                await message.reply(
                    f"❌ Cuota excedida ({tipo}).\n"
                    f"• Usado: {format_size(used)} / "
                    f"{format_size(effective)}"
                )
            except Exception:
                pass

            _eliminar_archivo_seguro(local_path)
            return

    safe_name = encode_filename(original_name)
    unique_name = safe_name

    UPLOAD_JOB_COUNTER += 1
    job_id = f"job{UPLOAD_JOB_COUNTER}_{uuid.uuid4().hex[:6]}"
    cancel_id = uuid.uuid4().hex[:8]
    cancel_event = _registrar_cancelacion(cancel_id)

    UPLOAD_PENDING[job_id] = {
        "user_id": user_id,
        "filename": original_name,
        "size": file_size,
        "status": "pending",
        "cancel_event": cancel_event,
        "created_at": time.time(),
        "is_resupload": is_resupload,
    }

    status_msg = status_message or await message.reply(
        f"🕒 En cola de subida...\n"
        f"📄 `{original_name}`\n"
        f"📦 {format_size(file_size)}\n"
        f"🔢 Posición: {_queue_position(job_id)}",
        reply_markup=get_cancel_keyboard(cancel_id),
    )
    status_msg = _EditableStatus(
        client,
        message.chat.id,
        status_msg,
    )

    try:
        sem = _get_upload_sem_for(user_id)

        async with sem:
            if cancel_event.is_set():
                raise asyncio.CancelledError()

            UPLOAD_PENDING[job_id]["status"] = "uploading"
            ACTIVE_TASKS.setdefault(user_id, []).append(original_name)

            active_host = host_override or todus.default_host

            try:
                await status_msg.edit_text(
                    f"⬆️ Subiendo a ToDus...\n"
                    f"📄 `{original_name}`\n"
                    f"📦 {format_size(file_size)}\n"
                    f"🌐 Host: `{active_host}`\n"
                    f"📁 Ruta: `{todus.bot_prefix}`",
                    reply_markup=get_cancel_keyboard(cancel_id),
                )
            except Exception:
                pass

            user_chunk = USER_CHUNK_SIZES.get(
                user_id,
                4 * 1024 * 1024,
            )

            state = {
                "uploaded": 0,
                "total": file_size,
                "percent": 0.0,
                "speed": 0.0,
            }
            state_lock = threading.Lock()

            def on_progress(uploaded, total):
                with state_lock:
                    state["uploaded"] = uploaded
                    state["total"] = total
                    state["percent"] = (
                        uploaded * 100 / total
                        if total
                        else 0.0
                    )

            upload_task = asyncio.create_task(
                _run_blocking(
                    todus.upload_to_user,
                    owner_id=ADMIN_ID,
                    uploader_id=user_id,
                    local_path=local_path,
                    path="",
                    original_name=unique_name,
                    host=active_host,
                    chunk_bytes=user_chunk,
                    progress_callback=on_progress,
                    cancel_event=cancel_event,
                )
            )

            start_time = time.time()
            last_uploaded = 0
            last_time = start_time
            cancel_requested = False

            while not upload_task.done():
                if cancel_event.is_set() and not cancel_requested:
                    cancel_requested = True

                    try:
                        await status_msg.edit_text(
                            "🛑 Cancelando subida...\n"
                            "_Esperando a que el servidor corte la conexión._",
                            reply_markup=get_cancel_keyboard(cancel_id),
                        )
                    except Exception:
                        pass

                    break

                with state_lock:
                    uploaded = state["uploaded"]
                    total = state["total"] or file_size
                    percent = state["percent"]

                now = time.time()

                if now - last_time >= 1.0:
                    state["speed"] = (
                        uploaded - last_uploaded
                    ) / (now - last_time)
                    last_uploaded = uploaded
                    last_time = now

                speed = state["speed"]

                eta_text = "—"
                if speed > 1024:
                    eta_text = format_eta(
                        max(0, total - uploaded) / speed
                    )

                try:
                    await status_msg.edit_text(
                        f"⬆️ Subiendo a ToDus...\n"
                        f"📄 `{original_name}`\n"
                        f"`{make_progress_bar(percent)}` "
                        f"{percent:.1f}%\n"
                        f"📦 {format_size(uploaded)} / "
                        f"{format_size(file_size)}\n"
                        f"🚀 {format_speed(speed)}\n"
                        f"⏳ ETA: {eta_text}\n"
                        f"🌐 Host: `{active_host}`",
                        reply_markup=get_cancel_keyboard(cancel_id),
                    )
                except Exception:
                    pass

                await asyncio.sleep(2)

            result = await upload_task

            if cancel_event.is_set():
                try:
                    await status_msg.edit_text(
                        "🛑 Subida cancelada.",
                        reply_markup=None,
                    )
                except Exception:
                    pass
                return

            retry = 0

            while (
                not result.success
                and retry < 2
                and any(
                    word in (result.error or "").lower()
                    for word in (
                        "tamaño remoto",
                        "más pequeño",
                        "menor que",
                        "incompleta",
                    )
                )
            ):
                retry += 1

                try:
                    await status_msg.edit_text(
                        f"⚠️ La subida quedó más pequeña que el original.\n"
                        f"🔄 Reintentando ({retry}/2)...\n"
                        f"📄 `{original_name}`",
                        reply_markup=get_cancel_keyboard(cancel_id),
                    )
                except Exception:
                    pass

                result = await _run_blocking(
                    todus.upload_to_user,
                    owner_id=ADMIN_ID,
                    uploader_id=user_id,
                    local_path=local_path,
                    path="",
                    original_name=unique_name,
                    host=active_host,
                    chunk_bytes=user_chunk,
                    progress_callback=on_progress,
                    cancel_event=cancel_event,
                )

                if cancel_event.is_set():
                    try:
                        await status_msg.edit_text(
                            "🛑 Subida cancelada.",
                            reply_markup=None,
                        )
                    except Exception:
                        pass
                    return

            if result.success:
                share = await _run_blocking(
                    todus.share_user_file,
                    ADMIN_ID,
                    result.key,
                    active_host,
                )

                real_size = file_size

                if is_resupload:
                    add_resupload_history(
                        user_id,
                        original_name,
                        real_size,
                        share.url,
                        s3_filename=unique_name,
                        history_id=history_id,
                    )
                else:
                    add_user_usage(user_id, real_size)
                    add_history(
                        user_id,
                        original_name,
                        real_size,
                        share.url,
                        s3_filename=unique_name,
                    )

                new_used, admin_flag = get_user_quota(user_id)
                effective = get_effective_quota(user_id)
                plan = get_user_plan(user_id)

                if admin_flag:
                    quota_text = "∞ (Ilimitada)"
                elif plan:
                    quota_text = (
                        f"{format_size(new_used)} / "
                        f"{format_size(effective)} "
                        f"({plan['label']})"
                    )
                else:
                    quota_text = (
                        f"{format_size(new_used)} / "
                        f"{format_size(effective)} (gratis)"
                    )

                resupload_count = (
                    get_history_resupload_count(user_id, unique_name)
                    if is_resupload
                    else 0
                )

                resupload_line = (
                    f"🔄 Resubidas: {resupload_count}\n"
                    if is_resupload
                    else ""
                )

                caption = (
                    f"✅ "
                    f"{'RESUBIDA' if is_resupload else 'SUBIDA'} "
                    f"COMPLETADA\n\n"
                    f"📄 Archivo:\n`{original_name}`\n"
                    f"📦 Tamaño: {format_size(real_size)}\n"
                    f"🌐 Host: `{active_host}`\n"
                    f"📁 Ruta: "
                    f"`{todus.bot_prefix}/tg_{user_id}/`\n"
                    f"📊 Cuota hoy: {quota_text}\n"
                    f"{resupload_line}\n"
                    f"🔗 Enlace:\n{share.url}\n\n"
                    f"_Copia local guardada — usa 🔄 Resubir "
                    f"si el archivo desaparece._"
                )

                await status_msg.edit_text(
                    caption,
                    reply_markup=get_file_keyboard(
                        share.url,
                        result.key,
                    ),
                    link_preview_options=LinkPreviewOptions(
                        is_disabled=True
                    ),
                )
            else:
                await status_msg.edit_text(
                    f"❌ Error al subir a ToDus: "
                    f"{result.error}",
                    reply_markup=None,
                )

    except asyncio.CancelledError:
        try:
            await status_msg.edit_text(
                "🛑 Subida cancelada.",
                reply_markup=None,
            )
        except Exception:
            pass

    except Exception as error:
        try:
            await status_msg.edit_text(
                f"❌ Error: {str(error)}",
                reply_markup=None,
            )
        except Exception:
            pass

    finally:
        if (
            user_id in ACTIVE_TASKS
            and original_name in ACTIVE_TASKS[user_id]
        ):
            ACTIVE_TASKS[user_id].remove(original_name)

        _limpiar_cancelacion(cancel_id)
        UPLOAD_PENDING.pop(job_id, None)

        if os.path.exists(local_path):
            try:
                os.remove(local_path)
            except Exception:
                pass
"""
Skins routes — /skins, /skins/select, /skins/{name}/config,
                /skins/{name}/files, /skins/{name}/preview/{filename}

Requirements: 11.1-11.10
"""
import logging
import tempfile
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from distr.core.appearance_defaults import DEFAULT_ORACLE_SIZE_PX
from distr.core.skin_config import MAX_SKIN_SIZE_SCALE, MIN_SKIN_SIZE_SCALE

from ._shared import route_handler, SkinSelectRequest


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


class SkinSizeUpdateRequest(BaseModel):
    sphere_size: int = Field(ge=MIN_SKIN_SIZE_SCALE, le=MAX_SKIN_SIZE_SCALE)


class OracleBackgroundRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)


class VisualizerPromptRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    current_visualization: dict | None = None


_SKIN_THUMB_CACHE: dict[tuple[str, int, int, int], bytes] = {}


def _render_skin_thumbnail(file_path: Path, max_px: int = 128) -> bytes | None:
    """Return a compact PNG thumbnail for a skin animation/image, cached by file stat."""
    import io
    from PIL import Image

    try:
        st = file_path.stat()
    except OSError:
        return None
    cache_key = (str(file_path), st.st_mtime_ns, st.st_size, max_px)
    cached = _SKIN_THUMB_CACHE.get(cache_key)
    if cached is not None:
        return cached

    img = None
    suffix = file_path.suffix.lower()
    if suffix in (".webm", ".mp4"):
        try:
            import av

            with av.open(str(file_path)) as container:
                stream = next((s for s in container.streams if s.type == "video"), None)
                if stream is not None:
                    for idx, frame in enumerate(container.decode(stream)):
                        img = frame.to_image()
                        if idx >= 2:
                            break
        except Exception:
            img = None
    else:
        try:
            with Image.open(file_path) as opened:
                img = opened.convert("RGBA")
        except Exception:
            img = None

    if img is None:
        return None

    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")
    img.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    if len(_SKIN_THUMB_CACHE) > 256:
        _SKIN_THUMB_CACHE.clear()
    _SKIN_THUMB_CACHE[cache_key] = data
    return data


def _skin_media_version(skin_dir: Path, idle_file, preview_file):
    """Return (version, still_is_current) for a skin folder's media files."""
    import hashlib

    digest = hashlib.sha1()
    try:
        entries = sorted(skin_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        entries = []
    mtimes = {}
    for entry in entries:
        try:
            info = entry.stat()
        except OSError:
            continue
        if not entry.is_file():
            continue
        mtimes[entry.name] = info.st_mtime_ns
        digest.update(f"{entry.name}:{info.st_size}:{info.st_mtime_ns};".encode("utf-8"))
    idle_name = Path(idle_file).name if idle_file else None
    if idle_name:
        digest.update(f"idle:{idle_name};".encode("utf-8"))
    still_current = bool(preview_file) and (
        idle_name not in mtimes or mtimes.get(preview_file, 0) >= mtimes[idle_name]
    )
    return digest.hexdigest()[:12], still_current


def register_routes(router, templates):

    @router.get("/skins")
    @route_handler("list skins")
    async def list_skins():
        """List all valid skins discovered under AVATARS_DIR."""
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_discovery import discover_skins
        from distr.core.settings import load_settings_from_db
        from distr.core.services.settings_service import active_oracle_background

        selected_oracle_background = active_oracle_background()
        results = discover_skins(AVATARS_DIR)
        skins = []
        for folder_name, config in results:
            idle_anim = config.events.get("idle")
            idle_file = idle_anim.animation if idle_anim else None
            if (
                folder_name == "oracle"
                and selected_oracle_background
                and Path(selected_oracle_background).name == selected_oracle_background
                and (Path(AVATARS_DIR) / folder_name / selected_oracle_background).is_file()
            ):
                idle_file = selected_oracle_background
            preview_file = Path(idle_file).with_suffix(".webp").name if idle_file else None
            if preview_file and not (Path(AVATARS_DIR) / folder_name / preview_file).is_file():
                preview_file = None
            media_version, preview_current = _skin_media_version(Path(AVATARS_DIR) / folder_name, idle_file, preview_file)
            vis_dict = None
            if config.visualization is not None:
                from dataclasses import asdict
                vis_dict = asdict(config.visualization)
                vis_dict["idle_palette"] = list(vis_dict["idle_palette"])
                vis_dict["tts_palette"] = list(vis_dict["tts_palette"])
            skins.append({
                "folder_name": folder_name,
                "name": config.name,
                "type": config.type,
                "idle_animation": idle_file,
                "preview_image": preview_file,
                # Remote clients key cached clips by media_version, so a regenerated
                # skin shows up; a still older than the idle clip shows a superseded look.
                "media_version": media_version,
                "preview_image_current": preview_current,
                "idle_playback": idle_anim.playback if idle_anim else "loop",
                "shape": config.rendering.shape,
                "image_scale": config.rendering.image_scale,
                "image_offset_x": config.rendering.image_offset_x,
                "image_offset_y": config.rendering.image_offset_y,
                "chroma_key": list(config.rendering.chroma_key) if config.rendering.chroma_key else None,
                "chroma_threshold": config.rendering.chroma_threshold,
                "visualization": vis_dict,
                "model_3d": config.model_3d,
            })

        settings = load_settings_from_db()
        selected = settings.get("selected_oracle", "oracle") or "oracle"
        sphere_size = settings.get("sphere_size", DEFAULT_ORACLE_SIZE_PX)

        return JSONResponse({
            "skins": skins,
            "selected_skin": selected,
            "selected_oracle_background": selected_oracle_background,
            "sphere_size": sphere_size,
        })

    @router.get("/skins/oracle/background")
    async def get_oracle_background():
        from distr.core.services.settings_service import active_oracle_background

        return {"filename": active_oracle_background()}

    @router.put("/skins/oracle/background")
    async def set_oracle_background(data: OracleBackgroundRequest):
        from distr.core.services.settings_service import update_oracle_background

        try:
            update_oracle_background(data.filename)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"filename": data.filename}

    @router.post("/skins/select")
    @route_handler("select skin")
    async def select_skin(data: SkinSelectRequest):
        """Persist skin selection and emit direct_oracle_change signal."""
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_discovery import get_skin_by_name
        from distr.core.skin_migration import migrate_selected_oracle

        selected = migrate_selected_oracle(data.skin_name) if data.skin_name else data.skin_name
        result = get_skin_by_name(AVATARS_DIR, selected)
        if result is None:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid skin: '{data.skin_name}' not found or has invalid config",
            )

        from distr.core.services.settings_service import update_oracle_skin
        update_oracle_skin(selected)
        return JSONResponse({"success": True, "selected_skin": selected})

    @router.post("/skins/import", status_code=201)
    async def import_skin_archive(request: Request):
        from distr.core.paths import AVATARS_DIR
        from distr.core.services.settings_service import update_oracle_skin
        from distr.core.skin_archive import MAX_UPLOAD, import_skin

        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/zip":
            raise HTTPException(415, "Upload a skin ZIP file.")
        with tempfile.TemporaryFile() as upload:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > MAX_UPLOAD:
                    raise HTTPException(413, "The skin ZIP must be 128 MB or smaller.")
                if chunk:
                    await run_in_threadpool(upload.write, chunk)
            upload.seek(0)
            try:
                folder, name = await run_in_threadpool(import_skin, upload, AVATARS_DIR)
            except FileExistsError as exc:
                raise HTTPException(409, "A skin with this name is already imported.") from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        update_oracle_skin(folder)
        try:
            from distr.core.signals import signal_manager
            signal_manager.skin_config_updated.emit(folder)
        except Exception:
            logging.debug("Skin import menu refresh signal skipped", exc_info=True)
        return {"folder_name": folder, "name": name}

    @router.get("/skins/{name}/export")
    async def export_skin_archive(name: str):
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_archive import export_skin
        from distr.core.skin_discovery import get_skin_by_name

        if name in (".", "..") or "\\" in name or "/" in name:
            raise HTTPException(404, "Skin not found.")
        skin = get_skin_by_name(AVATARS_DIR, name)
        if skin is None:
            raise HTTPException(404, "Skin not found.")
        source = Path(AVATARS_DIR) / name
        if source.is_symlink():
            raise HTTPException(422, "Export requires a skin folder stored in DecisionsAI.")
        output = tempfile.TemporaryFile()
        try:
            await run_in_threadpool(export_skin, source, skin[1], output)
            size = output.tell()
            output.seek(0)
        except ValueError as exc:
            output.close()
            raise HTTPException(422, str(exc)) from exc
        except BaseException:
            output.close()
            raise
        filename = quote(f"{name}.zip", safe="")
        return StreamingResponse(
            iter(lambda: output.read(64 * 1024), b""), media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}", "Content-Length": str(size)},
            background=BackgroundTask(output.close),
        )

    @router.get("/skins/{name}/config")
    @route_handler("get skin config")
    async def get_skin_config(name: str):
        """Return the full SkinConfig as JSON for a specific skin."""
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_discovery import get_skin_by_name
        from distr.core.skin_config import to_json
        import json

        result = get_skin_by_name(AVATARS_DIR, name)
        if result is None:
            raise HTTPException(
                status_code=404,
                detail=f"Skin '{name}' not found or has invalid config",
            )

        _folder, config = result
        # Return the config as a parsed JSON object (not a string)
        return JSONResponse(json.loads(to_json(config)))

    @router.get("/skins/{name}/size")
    @route_handler("get skin size")
    async def get_skin_size_route(name: str):
        """Return the saved per-skin size as scale and pixels."""
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_discovery import get_skin_by_name
        from distr.core.db.skin_sizes import get_skin_size

        result = get_skin_by_name(AVATARS_DIR, name)
        if result is None:
            raise HTTPException(
                status_code=404,
                detail=f"Skin '{name}' not found or has invalid config",
            )

        size_px = get_skin_size(name, result[1].rendering.default_size_px)
        scale = max(MIN_SKIN_SIZE_SCALE, min(MAX_SKIN_SIZE_SCALE, round(size_px / 20)))
        return JSONResponse({"skin_name": name, "sphere_size": scale, "pixels": size_px})

    @router.post("/skins/{name}/size")
    @route_handler("update skin size")
    async def update_skin_size_route(name: str, data: SkinSizeUpdateRequest):
        """Persist per-skin size without forcing a live skin switch."""
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_discovery import get_skin_by_name
        from distr.core.db.skin_sizes import set_skin_size

        result = get_skin_by_name(AVATARS_DIR, name)
        if result is None:
            raise HTTPException(
                status_code=404,
                detail=f"Skin '{name}' not found or has invalid config",
            )

        size_px = int(data.sphere_size) * 20
        set_skin_size(name, size_px)
        return JSONResponse({"success": True, "skin_name": name, "sphere_size": data.sphere_size, "pixels": size_px})

    @router.put("/skins/{name}/config")
    @route_handler("update skin config")
    async def update_skin_config(name: str, body: dict):
        """Validate and write updated SkinConfig to disk."""
        from distr.core.paths import AVATARS_DIR
        from distr.core.skin_config import parse, validate, to_json
        import json

        skin_dir = Path(AVATARS_DIR) / name
        skin_json_path = skin_dir / "skin.json"

        if not skin_dir.is_dir():
            raise HTTPException(
                status_code=404,
                detail=f"Skin folder '{name}' does not exist",
            )

        # Preserve existing lip_sync if the client omitted the field (e.g. voice-player toggle or hooks save)
        if "lip_sync" not in body and skin_json_path.is_file():
            try:
                existing_raw = json.loads(skin_json_path.read_text(encoding="utf-8"))
                if isinstance(existing_raw, dict) and existing_raw.get("lip_sync") is not None:
                    body = {**body, "lip_sync": existing_raw["lip_sync"]}
            except Exception:
                pass

        # Parse the incoming JSON to validate structure
        try:
            config = parse(json.dumps(body))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        errors = validate(config)
        if errors:
            raise HTTPException(
                status_code=400,
                detail=f"Validation errors: {'; '.join(errors)}",
            )

        # Write validated config to disk
        skin_json_path.write_text(to_json(config), encoding="utf-8")

        # Let the running avatar pick the edit up immediately (bypasses a full
        # skin switch, which would re-render and resize the window).
        try:
            from distr.core.signals import signal_manager
            signal_manager.skin_config_updated.emit(name)
        except Exception:
            logging.debug("Skin config update signal skipped", exc_info=True)

        return JSONResponse({"success": True, "message": f"Skin '{name}' config updated"})

    @router.post("/skins/{name}/prompt-config")
    @route_handler("prompt visualizer skin config")
    async def prompt_skin_config(name: str, data: VisualizerPromptRequest):
        """Translate a natural-language prompt into a validated VisualizationConfig update."""
        from dataclasses import asdict
        from distr.core.paths import AVATARS_DIR
        from distr.core.settings import load_settings_from_db
        from distr.core.skin_discovery import get_skin_by_name
        from distr.core.visualizer_prompt import apply_visualizer_prompt

        result = get_skin_by_name(AVATARS_DIR, name)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Skin '{name}' not found")
        _folder, config = result
        if config.type != "visualizer":
            raise HTTPException(status_code=400, detail=f"Skin '{name}' is not a visualizer skin")

        current_vis = data.current_visualization
        if current_vis is None and config.visualization is not None:
            current_vis = asdict(config.visualization)
            current_vis["idle_palette"] = list(current_vis["idle_palette"])
            current_vis["tts_palette"] = list(current_vis["tts_palette"])

        settings = load_settings_from_db()
        updated, summary, source = await run_in_threadpool(
            apply_visualizer_prompt, data.prompt, current_vis, settings
        )
        return JSONResponse({
            "visualization": updated,
            "summary": summary,
            "source": source,
        })

    @router.get("/skins/voice-player/prefs")
    @route_handler("get voice player prefs")
    async def get_voice_player_prefs():
        """Current player-size controls plus the pill width they imply."""
        from distr.core.appearance import player_prefs

        prefs = player_prefs()
        del prefs["step_px"]
        return JSONResponse(prefs)

    @router.post("/skins/voice-player/prefs")
    @route_handler("update voice player prefs")
    async def update_voice_player_prefs(data: dict):
        """Save the player-size controls and re-scale the live pill."""
        from distr.core.appearance import player_prefs
        from distr.core.settings import load_settings_from_db, save_settings_to_db
        from distr.core.signals import signal_manager

        settings = load_settings_from_db()
        if "proportion" in data:
            try:
                settings["voice_player_proportion"] = max(0.4, min(10.0, float(data["proportion"])))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="proportion must be a number")
        if "px" in data:
            try:
                settings["voice_player_px"] = max(0, int(data["px"]))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="px must be an integer")
        if "locked" in data:
            settings["voice_player_locked"] = bool(data["locked"])

        save_settings_to_db(settings)

        prefs = player_prefs(settings)
        signal_manager.voice_player_scale_changed.emit({
            "proportion": prefs["proportion"],
            "px": prefs["px"],
            "locked": prefs["locked"],
        })
        del prefs["step_px"]
        return JSONResponse(prefs)

    @router.get("/skins/{name}/files")
    @route_handler("list skin files")
    async def list_skin_files(name: str):
        """List .webm and .gif animation files in the skin folder."""
        from distr.core.paths import AVATARS_DIR

        skin_dir = Path(AVATARS_DIR) / name
        if not skin_dir.is_dir():
            raise HTTPException(
                status_code=404,
                detail=f"Skin folder '{name}' does not exist",
            )

        files = sorted(
            f.name
            for f in skin_dir.iterdir()
            if f.is_file() and f.suffix.lower() in (".webm", ".gif", ".webp", ".png", ".jpg", ".jpeg")
        )
        return JSONResponse({"files": files})

    @router.get("/skins/hub")
    @route_handler("list avatar hub packs")
    async def list_avatar_hub_packs():
        """List downloadable avatar packs from the central DecisionsAI Avatar Pack Hub."""
        from distr.core.packaged_avatars import list_avatar_packs
        from distr.core.paths import AVATARS_DIR

        try:
            packs = await run_in_threadpool(list_avatar_packs, avatars_dir=AVATARS_DIR)
        except Exception as exc:
            return JSONResponse({"packs": [], "available": False, "error": str(exc)})
        return JSONResponse({"packs": packs, "available": True})

    @router.post("/skins/hub/{slug}/install")
    @route_handler("install avatar hub pack")
    async def install_avatar_hub_pack(slug: str):
        """Download, verify SHA-256, and install an avatar pack from the central hub."""
        from distr.core.packaged_avatars import download_avatar_pack
        from distr.core.paths import AVATARS_DIR

        try:
            installed_path = await run_in_threadpool(
                download_avatar_pack, slug, avatars_dir=AVATARS_DIR
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            from distr.core.signals import signal_manager
            signal_manager.skin_config_updated.emit(slug)
        except Exception:
            logging.debug("Skin install menu refresh signal skipped", exc_info=True)
        return JSONResponse({"ok": True, "slug": slug, "path": str(installed_path)})

    @router.delete("/skins/hub/{slug}")
    @route_handler("remove avatar hub pack")
    async def delete_avatar_hub_pack(slug: str):
        """Uninstall a downloaded non-Oracle avatar pack."""
        from distr.core.packaged_avatars import remove_avatar_pack
        from distr.core.paths import AVATARS_DIR

        try:
            removed = await run_in_threadpool(remove_avatar_pack, slug, avatars_dir=AVATARS_DIR)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            from distr.core.signals import signal_manager
            signal_manager.skin_config_updated.emit(slug)
        except Exception:
            logging.debug("Skin remove menu refresh signal skipped", exc_info=True)
        return JSONResponse({"ok": True, "slug": slug, "removed": removed})

    @router.get("/skins/{name}/preview/{filename}")
    @route_handler("serve skin preview file")
    async def preview_skin_file(name: str, filename: str, thumb: bool = False):
        """Serve an animation file (WebM or GIF) or compact PNG thumbnail (?thumb=1)."""
        from distr.core.paths import AVATARS_DIR

        skin_dir = Path(AVATARS_DIR) / name
        file_path = skin_dir / filename

        # Security: ensure the resolved path stays inside the skin dir
        try:
            file_path = file_path.resolve()
            skin_dir_resolved = skin_dir.resolve()
            if not str(file_path).startswith(str(skin_dir_resolved)):
                raise HTTPException(status_code=400, detail="Invalid filename")
        except (OSError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid filename")

        if not file_path.is_file():
            raise HTTPException(
                status_code=404,
                detail=f"File '{filename}' not found in skin '{name}'",
            )

        suffix = file_path.suffix.lower()
        media_types = {
            ".webm": "video/webm",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".glb": "model/gltf-binary",
            ".gltf": "model/gltf+json",
        }
        if suffix not in media_types:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type: '{suffix}'",
            )

        if thumb:
            thumb_bytes = await run_in_threadpool(_render_skin_thumbnail, file_path)
            if thumb_bytes:
                return Response(
                    content=thumb_bytes,
                    media_type="image/png",
                    headers={"Cache-Control": "private, max-age=3600"},
                )

        media_type = media_types[suffix]
        return FileResponse(str(file_path), media_type=media_type)

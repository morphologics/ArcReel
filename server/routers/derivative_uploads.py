"""Upload-replace route for character derivative sheets (see ``docs/adr/0072``).

The uploaded image is a finished image: it lands at the derivative's canonical path
``characters/derivatives/{character}/{derivative}.png``, enters version history as a selected manual-upload version,
and the manifest registers it by image bytes (``docs/adr/0062``); neither the base-look sheet nor the change
description takes part. The upload only replaces the sheet and is not used as the base image for re-edit generation;
the change description stays unchanged.

Separate from base-look sheet upload (``UPLOAD_SPECS`` in ``files.py``): a derivative's coordinate has two parts,
"base/derivative", the on-disk extension is fixed to ``.png``, and the commit goes through the official activation
callback shared by derivative sheet generation and image edit.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, File, HTTPException, UploadFile

from lib.generation.asset_admission import AssetTarget, idle_asset_write
from lib.infra.api_errors import ApiError
from lib.infra.async_thread import run_sync_transaction
from lib.infra.image_utils import normalize_storyboard_upload
from lib.project.project_change_hints import project_change_source
from lib.project.project_manager import get_project_manager
from server.i18n import Translator
from server.services.currency.upload_finalize import (
    UploadTooLargeError,
    UploadValidationError,
    install_manual_derivative_upload,
    resolve_derivative_upload_target,
    validate_upload,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/projects/{project_name}/characters/{char_name}/derivatives/{derivative_name}/upload")
async def upload_derivative_sheet(
    project_name: str,
    char_name: str,
    derivative_name: str,
    _t: Translator,
    file: UploadFile = File(...),
):
    """上传一张图替换角色衍生的资产图，成为该衍生的当前版本。

    不要求本体已有资产图：上传的图是成品，不以本体资产图为输入。
    """
    try:
        max_bytes = validate_upload(file.filename, file.size, kind="image")
        target = AssetTarget("character", char_name, "derivative_image", derivative_name)
        async with idle_asset_write(project_name, target):
            upload = await run_sync_transaction(
                resolve_derivative_upload_target, get_project_manager(), project_name, char_name, derivative_name
            )

            content = await file.read(max_bytes + 1)
            if len(content) > max_bytes:
                raise UploadTooLargeError(max_bytes)
            try:
                png_bytes = await asyncio.to_thread(normalize_storyboard_upload, content)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=_t("invalid_image_file")) from exc

            with project_change_source("webui"):
                installed = await install_manual_derivative_upload(
                    project_name=project_name,
                    upload=upload,
                    png_bytes=png_bytes,
                    original_filename=file.filename,
                )

        return {
            "success": True,
            "path": upload.target.sheet_path,
            "version": installed.version,
            "asset_fingerprints": installed.asset_fingerprints,
        }

    except UploadValidationError as e:
        raise HTTPException(status_code=e.status_code, detail=_t(e.key, **e.params)) from e
    except (HTTPException, ApiError):
        raise
    except Exception as e:
        # Do not return str(e): the message of an unexpected exception may contain internal details such as server
        # paths; the stack trace goes to the log
        logger.exception("request handling failed")
        raise HTTPException(status_code=500, detail=_t("internal_server_error")) from e

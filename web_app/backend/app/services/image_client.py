from __future__ import annotations

import base64
from contextlib import ExitStack
import io
import json
import os
import random
import re
import time
import uuid
import threading
import sys
from contextvars import ContextVar
from urllib.parse import urlparse

import requests
from PIL import Image, ImageOps

import config
import utils
from core import api_client as desktop_api_client
from core import apiyi_banana21
from ..web_config import PROVIDER_ENV_VARS, normalize_ratio
from .gpt_image import build_size as build_gpt_image_size


_IMAGE_SLOTS = threading.BoundedSemaphore(2)
_UPSTREAM_TOTAL_SECONDS = 600
_REQUEST_CONTEXT = ContextVar("web_image_request_context", default=("", ""))
_IMAGE_JOB_ID = ContextVar("web_image_job_id", default="")
_IMAGE_JOB_STAGE = ContextVar("web_image_job_stage", default=None)
_UPSTREAM_REQUEST_ID_HEADERS = ("x-request-id", "request-id", "x-oneapi-request-id")


def _log(message, level="INFO"):
    config.log_to_file(message, level)
    sys.stdout.flush()


def _post(url, *, total_timeout=None, **kwargs):
    model, key = _REQUEST_CONTEXT.get()
    started = time.monotonic()
    host = urlparse(url).hostname or "unknown"
    task = _IMAGE_JOB_ID.get() or "synchronous"
    receive_limit = _UPSTREAM_TOTAL_SECONDS if total_timeout is None else total_timeout
    timeout_message = f"接收上游响应超过 {receive_limit:g} 秒，任务已停止；请先检查历史记录再重试。"
    _log(f"Web upstream started: task={task}, model={model}, host={host}")
    try:
        kwargs["stream"] = True
        response = requests.post(url, **kwargs)
        chunks = []
        try:
            # read1 returns available data rather than waiting for a full 64 KiB block.
            raw = response.raw
            connection = getattr(raw, "_connection", None)
            sock = getattr(connection, "sock", None)
            if sock is None:
                try:
                    sock = raw._fp.fp.raw._sock
                except AttributeError:
                    sock = None
            configured_timeout = kwargs.get("timeout", 360)
            read_timeout = configured_timeout[1] if isinstance(configured_timeout, tuple) else configured_timeout
            while True:
                remaining = receive_limit - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError(timeout_message)
                if sock is not None:
                    try:
                        sock.settimeout(min(float(read_timeout or 360), remaining))
                    except OSError:
                        # A response may already be buffered after the peer closed its socket.
                        sock = None
                chunk = raw.read1(64 * 1024, decode_content=True)
                if time.monotonic() - started > receive_limit:
                    raise TimeoutError(timeout_message)
                if not chunk:
                    break
                if chunk:
                    chunks.append(chunk)
            response._content = b"".join(chunks)
        finally:
            response.close()
        elapsed = time.monotonic() - started
        if response.status_code >= 400:
            message = _extract_error_message(response, fallback="Upstream returned no error message.")
            if key:
                message = message.replace(key, "[REDACTED]")
            metadata = json.dumps(_extract_error_metadata(response, key), ensure_ascii=False)
            _log(f"Web upstream failed: task={task}, model={model}, host={host}, status={response.status_code}, elapsed={elapsed:.2f}s, error={message[:500]}, metadata={metadata}", "ERROR")
        else:
            _log(f"Web upstream completed: task={task}, model={model}, host={host}, status={response.status_code}, elapsed={elapsed:.2f}s")
        return response
    except Exception as exc:
        message = str(exc).replace(key, "[REDACTED]") if key else str(exc)
        _log(f"Web upstream failed: task={task}, model={model}, host={host}, elapsed={time.monotonic()-started:.2f}s, error={type(exc).__name__}: {message[:500]}", "ERROR")
        raise


def _get_mime_type(image_path: str) -> str:
    lower = str(image_path).lower()
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".webp"):
        return "image/webp"
    return "image/jpeg"


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    if image.mode in ("RGBA", "LA"):
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image.convert("RGBA"), mask=image.convert("RGBA").getchannel("A"))
        return background
    if image.mode == "P":
        return _flatten_to_rgb(image.convert("RGBA"))
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _encode_image_for_api(image_path: str) -> tuple[str, str]:
    max_side = int(getattr(config, "API_UPLOAD_MAX_SIDE", 1600))
    max_bytes = int(getattr(config, "API_UPLOAD_MAX_BYTES", 1024 * 1024))
    try:
        resample = Image.Resampling.LANCZOS
    except AttributeError:
        resample = Image.LANCZOS

    try:
        with Image.open(image_path) as pil_img:
            image = ImageOps.exif_transpose(pil_img)
            image.load()
        width, height = image.size
        if max(width, height) > max_side:
            image.thumbnail((max_side, max_side), resample)
        image = _flatten_to_rgb(image)
        for quality in (92, 88, 84, 80, 76, 72, 68, 64, 60):
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=quality, optimize=True)
            data = buffer.getvalue()
            if len(data) <= max_bytes or quality == 60:
                return base64.b64encode(data).decode("utf-8"), "image/jpeg"
    except Exception:
        pass

    with open(image_path, "rb") as file_obj:
        return base64.b64encode(file_obj.read()).decode("utf-8"), _get_mime_type(image_path)


def _save_base64_image(image_payload: str, save_directory: str, file_prefix: str, compress_enabled: bool, compress_target: float) -> str:
    os.makedirs(save_directory, exist_ok=True)
    payload = (image_payload or "").strip()
    if payload.startswith("data:") and "," in payload:
        payload = payload.split(",", 1)[1]
    output_file = os.path.join(save_directory, f"{file_prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.png")
    with open(output_file, "wb") as file_obj:
        file_obj.write(base64.b64decode(payload))
    if compress_enabled:
        utils.compress_image_smart(output_file, compress_target, output_file)
    return output_file


def _save_url_image(image_url: str, save_directory: str, file_prefix: str, compress_enabled: bool, compress_target: float, key: str = "") -> str:
    os.makedirs(save_directory, exist_ok=True)
    headers = {"Authorization": f"Bearer {key}"} if key else None
    response = requests.get(image_url, headers=headers, timeout=120)
    response.raise_for_status()
    output_file = os.path.join(save_directory, f"{file_prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.png")
    with open(output_file, "wb") as file_obj:
        file_obj.write(response.content)
    if compress_enabled:
        utils.compress_image_smart(output_file, compress_target, output_file)
    return output_file


def _extract_text_image_payload(text: str) -> tuple[str, str]:
    if not isinstance(text, str):
        return "", ""

    markdown_match = re.search(r"!\[.*?\]\((https?://[^)]+)\)", text)
    if markdown_match:
        return "url", markdown_match.group(1)

    stripped = text.strip()
    if stripped.startswith(("http://", "https://")):
        return "url", stripped

    data_url_match = re.search(r"data:image/[^;\s)]+;base64,([A-Za-z0-9+/=\r\n]+)", text)
    if data_url_match:
        return "base64", data_url_match.group(0)

    payload = "".join(text.split())
    if (
        len(payload) >= 64
        and payload.startswith(("iVBOR", "/9j/", "UklGR", "R0lGOD"))
        and re.fullmatch(r"[A-Za-z0-9+/=]+", payload)
    ):
        return "base64", payload
    return "", ""


def _extract_error_message(response: requests.Response, fallback: str | None = None) -> str:
    try:
        payload = response.json()
    except Exception:
        return response.text if fallback is None else fallback
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if payload.get("message"):
            return str(payload["message"])
    return response.text if fallback is None else fallback


def _extract_error_metadata(response: requests.Response, key: str = "") -> dict[str, str]:
    values = {name: response.headers.get(name) for name in _UPSTREAM_REQUEST_ID_HEADERS}
    try:
        payload = response.json()
    except Exception:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        values.update({f"error.{name}": error.get(name) for name in ("type", "code", "param")})
    metadata = {}
    for name, value in values.items():
        if not isinstance(value, (str, int, float, bool)):
            continue
        text = str(value).replace(key, "[REDACTED]") if key else str(value)
        text = " ".join(text.split())
        if text:
            metadata[name] = text[:200]
    return metadata


def _normalize_paths(source_img_path) -> list[str]:
    if isinstance(source_img_path, list):
        return [str(item) for item in source_img_path if item]
    if source_img_path:
        return [str(source_img_path)]
    return []


def _build_data_url_from_path(image_path: str) -> str:
    img_b64, mime = _encode_image_for_api(image_path)
    return f"data:{mime};base64,{img_b64}"


def _ratio_to_size_alias(ratio: str, image_size: str) -> str:
    clean_ratio = str(ratio or "1:1").replace(":", "x")
    clean_size = str(image_size or "1K").lower()
    return f"{clean_ratio}-{clean_size}"


def _extract_result_image_url(payload: dict) -> str:
    for key in ("url", "download_url", "result_url", "image_url", "detail_url"):
        value = payload.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value

    data = payload.get("data")
    if isinstance(data, list) and data:
        first_item = data[0]
        if isinstance(first_item, dict):
            for key in ("url", "download_url", "result_url", "image_url"):
                value = first_item.get(key)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    return value
    if isinstance(data, dict):
        for key in ("url", "download_url", "result_url", "image_url"):
            value = data.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
        image_urls = data.get("image_urls")
        if isinstance(image_urls, list) and image_urls and isinstance(image_urls[0], str):
            return image_urls[0]

    result = payload.get("result")
    if isinstance(result, dict):
        for key in ("url", "download_url", "result_url", "image_url"):
            value = result.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
        image_urls = result.get("image_urls")
        if isinstance(image_urls, list) and image_urls and isinstance(image_urls[0], str):
            return image_urls[0]

    return ""


def _run_mingyu_async_image(
    prompt: str,
    key: str,
    ratio: str,
    source_paths: list[str],
    save_directory: str,
    file_prefix: str,
    compress_enabled: bool,
    compress_target: float,
    image_size: str,
    model_config: dict,
) -> str:
    max_input_images = model_config.get("max_input_images")
    if max_input_images and len(source_paths) > int(max_input_images):
        raise Exception(f"\u5f53\u524d\u6a21\u578b\u6700\u591a\u652f\u6301 {max_input_images} \u5f20\u53c2\u8003\u56fe\uff0c\u5f53\u524d\u8bf7\u6c42\u5305\u542b {len(source_paths)} \u5f20\u3002")

    allowed_ratios = model_config.get("allowed_ratios")
    effective_ratio = ratio if not allowed_ratios or ratio in allowed_ratios else allowed_ratios[0]
    allowed_resolutions = model_config.get("allowed_resolutions")
    normalized_size = str(image_size or "").upper()
    effective_size = normalized_size if not allowed_resolutions or normalized_size in allowed_resolutions else allowed_resolutions[0]
    effective_key = (model_config.get("key_override") or key or "").strip()
    if not effective_key:
        raise Exception("低成本 Nano Banana 渠道缺少 API Key，请在服务器环境变量 MINGYU_NANO_BANANA_KEY 中配置。")

    payload = {
        "model": model_config.get("model", "nano-banana-2"),
        "prompt": prompt,
        "mode": "image_to_image" if source_paths else "text_to_image",
        "size": _ratio_to_size_alias(effective_ratio, effective_size),
        "quality": effective_size,
        "response_format": "url",
    }
    if source_paths:
        payload["images"] = [_build_data_url_from_path(path) for path in source_paths]

    headers = {
        "Authorization": f"Bearer {effective_key}",
        "Content-Type": "application/json",
    }
    timeout = int(getattr(config, "IMAGE_GEN_TIMEOUT", 300))
    max_retries = 1
    retry_base_delay = float(getattr(config, "IMG_API_RETRY_BASE_DELAY", 2.0))
    create_url = model_config["url"]

    result = None
    for attempt in range(1, max_retries + 1):
        if attempt == 1:
            config.log_to_file(
                "Web Mingyu async image request: "
                f"model={payload['model']}, url={create_url}, size={payload['size']}, refs={len(source_paths)}"
            )
        response = _post(create_url, headers=headers, json=payload, timeout=timeout)
        if 200 <= response.status_code < 300:
            result = response.json()
            break
        retriable = response.status_code in (408, 409, 425, 429, 500, 502, 503, 504)
        if retriable and attempt < max_retries:
            time.sleep(retry_base_delay * (2 ** (attempt - 1)) + random.uniform(0, 0.5))
            continue
        raise Exception(f"API \u54cd\u5e94\u9519\u8bef ({response.status_code}): {_extract_error_message(response)}")

    if result is None:
        raise Exception("低成本 Nano Banana 接口未返回有效结果。")

    immediate_url = _extract_result_image_url(result)
    if immediate_url:
        return _save_url_image(immediate_url, save_directory, file_prefix, compress_enabled, compress_target, effective_key)

    task_id = result.get("id") or result.get("task_id") or result.get("taskId")
    if not task_id:
        raise Exception(f"低成本 Nano Banana 任务提交成功但未返回任务 ID: {result}")

    poll_url = f"{create_url.rstrip('/')}/{task_id}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        response = requests.get(poll_url, headers={"Authorization": f"Bearer {effective_key}"}, timeout=min(60, timeout))
        if response.status_code < 200 or response.status_code >= 300:
            raise Exception(f"任务查询失败 ({response.status_code}): {_extract_error_message(response)}")

        task_result = response.json()
        status = str(task_result.get("status") or task_result.get("state") or "").strip().lower()
        if status in {"completed", "succeeded", "success", "done"}:
            result_url = _extract_result_image_url(task_result)
            if not result_url:
                raise Exception(f"任务已完成但未返回图片地址: {task_result}")
            return _save_url_image(result_url, save_directory, file_prefix, compress_enabled, compress_target, effective_key)
        if status in {"failed", "error", "cancelled", "canceled"}:
            raise Exception(task_result.get("error") or task_result.get("message") or f"低成本 Nano Banana 任务失败: {task_result}")
        time.sleep(3)

    raise Exception(f"低成本 Nano Banana 任务超时未完成，任务 ID: {task_id}")


def _run_gpt_image(prompt, key, ratio, source_paths, save_directory, file_prefix,
                   compress_enabled, compress_target, image_size, model_config):
    if not str(key or '').strip():
        env_name = PROVIDER_ENV_VARS.get(model_config.get('key_provider'), 'image provider key')
        raise ValueError(f'Server {env_name} is not configured.')
    max_input_images = int(model_config.get('max_input_images', 16))
    if len(source_paths) > max_input_images:
        raise ValueError(f'GPT Image supports at most {max_input_images} reference images.')
    ratio = normalize_ratio(ratio, model_config)
    if ratio is None or image_size.upper() not in model_config['allowed_resolutions']:
        raise ValueError('Unsupported GPT Image ratio or resolution.')
    parameter_mode = model_config.get('gpt_parameter_mode', 'standard')
    payload = {
        'model': model_config['model'], 'prompt': prompt,
        'size': build_gpt_image_size(ratio, image_size, parameter_mode),
        'quality': model_config.get('quality', 'high'),
        'output_format': model_config.get('output_format', 'png'),
        'response_format': model_config.get('response_format', 'b64_json'),
    }
    headers = {'Authorization': f'Bearer {key}'}
    timeout = int(model_config.get('request_timeout', 600))
    with ExitStack() as stack:
        if source_paths:
            files = [('image[]', (os.path.basename(path), stack.enter_context(open(path, 'rb')), _get_mime_type(path)))
                     for path in source_paths]
            response = _post(model_config['url'], headers=headers, data=payload, files=files, timeout=timeout)
        else:
            response = _post(model_config['text_url'], headers=headers, json=payload, timeout=timeout)
    if not 200 <= response.status_code < 300:
        message = _extract_error_message(response, fallback="Upstream returned no error message.")
        metadata = _extract_error_metadata(response, key)
        request_id = next((metadata[name] for name in _UPSTREAM_REQUEST_ID_HEADERS if name in metadata), "")
        if request_id:
            message += f" [request_id: {request_id}]"
        message = message.replace(key, "[REDACTED]") if key else message
        raise RuntimeError(f'API response error ({response.status_code}): {message}')
    result = response.json()
    images = result.get('data') or []
    first = images[0] if images and isinstance(images[0], dict) else {}
    if first.get('b64_json'):
        output = _save_base64_image(first['b64_json'], save_directory, file_prefix, False, compress_target)
    elif first.get('url'):
        output = _save_url_image(first['url'], save_directory, file_prefix, False, compress_target)
    else:
        raise RuntimeError('GPT Image returned no image result.')
    if parameter_mode == 'apiyi_26':
        try:
            with Image.open(output) as image:
                actual_size = f'{image.width}x{image.height}'
            reported_size = first.get('size') or result.get('size')
            if actual_size != payload['size'] or (reported_size and reported_size != payload['size']):
                raise RuntimeError(f"API易 gpt-image-2.6-all 返回尺寸不符：请求 {payload['size']}，实际 {actual_size}，响应 {reported_size or '未提供'}。")
        except Exception:
            os.remove(output)
            raise
    if compress_enabled:
        utils.compress_image_smart(output, compress_target, output)
    return output


def _generate_image(
    prompt: str,
    key: str,
    ratio: str,
    source_img_path,
    save_directory: str,
    file_prefix: str = "img",
    compress_enabled: bool = False,
    compress_target: float = 2.0,
    image_size: str = "1K",
    model_config: dict | None = None,
) -> str:
    model_config = model_config or {}
    source_paths = _normalize_paths(source_img_path)
    protocol = model_config.get("protocol")
    if protocol in {"apiyi_banana21", "gemini_banana3"}:
        banana3 = protocol == "gemini_banana3"
        banana_model = model_config if banana3 else apiyi_banana21.MODEL

        def post(url, headers, payload, timeout):
            response = _post(url, headers=headers, json=payload, timeout=timeout,
                             total_timeout=timeout if banana3 else None)
            try:
                result = response.json()
            except ValueError:
                result = {"error": {"message": response.text[:500]}}
            return response, result
        output = apiyi_banana21.generate(
            prompt, key, ratio, source_paths, save_directory, file_prefix, image_size, post,
            model=banana_model, allow_apiyi_env=not banana3,
        )
        if compress_enabled:
            utils.compress_image_smart(output, compress_target, output)
        return output
    if model_config.get('api_type') == 'gpt_image':
        return _run_gpt_image(prompt, key, ratio, source_paths, save_directory, file_prefix,
                              compress_enabled, compress_target, image_size, model_config)
    if model_config.get("api_type") == "mingyu_async_image":
        return _run_mingyu_async_image(
            prompt=prompt,
            key=key,
            ratio=ratio,
            source_paths=source_paths,
            save_directory=save_directory,
            file_prefix=file_prefix,
            compress_enabled=compress_enabled,
            compress_target=compress_target,
            image_size=image_size,
            model_config=model_config,
        )

    if model_config.get("api_type") != "gemini_native_image":
        return desktop_api_client.api_generate_image(
            prompt,
            key,
            ratio,
            source_img_path,
            save_directory,
            file_prefix,
            compress_enabled,
            compress_target,
            image_size,
            model_config,
        )

    max_input_images = model_config.get("max_input_images")
    if max_input_images and len(source_paths) > int(max_input_images):
        raise Exception(f"\u5f53\u524d\u6a21\u578b\u6700\u591a\u652f\u6301 {max_input_images} \u5f20\u53c2\u8003\u56fe\uff0c\u5f53\u524d\u8bf7\u6c42\u5305\u542b {len(source_paths)} \u5f20\u3002")

    allowed_ratios = model_config.get("allowed_ratios")
    effective_ratio = normalize_ratio(ratio, model_config) if allowed_ratios else ratio
    if effective_ratio is None:
        raise ValueError("当前模型不支持这个画面比例。")
    allowed_resolutions = model_config.get("allowed_resolutions")
    normalized_size = str(image_size or "").upper()
    effective_size = normalized_size if not allowed_resolutions or normalized_size in allowed_resolutions else allowed_resolutions[0]
    effective_key = model_config.get("key_override") or key
    if not effective_key:
        raise ValueError("Server API key for the selected image provider is not configured.")

    parts = [{"text": prompt}]
    for path in source_paths:
        img_b64, mime = _encode_image_for_api(path)
        parts.append({"inlineData": {"mimeType": mime, "data": img_b64}})

    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseModalities": model_config.get("response_modalities", ["IMAGE"]),
            "imageConfig": {
                "imageSize": effective_size,
                "aspectRatio": effective_ratio,
            },
        },
    }
    headers = {"Content-Type": "application/json"}
    auth_mode = str(model_config.get("auth_mode", "x-goog-api-key")).strip().lower()
    if auth_mode == "bearer":
        headers["Authorization"] = f"Bearer {effective_key}"
    else:
        headers["x-goog-api-key"] = effective_key

    timeout = int(model_config.get("request_timeout", getattr(config, "IMAGE_GEN_TIMEOUT", 300)))
    max_retries = 1
    retry_base_delay = float(getattr(config, "IMG_API_RETRY_BASE_DELAY", 2.0))
    result = None
    for attempt in range(1, max_retries + 1):
        if attempt == 1:
            config.log_to_file(
                "Web Gemini native request: "
                f"model={model_config.get('model')}, url={model_config.get('url')}, "
                f"ratio={effective_ratio}, size={effective_size}, refs={len(source_paths)}"
            )
        response = _post(model_config["url"], headers=headers, json=payload, timeout=timeout)
        if 200 <= response.status_code < 300:
            result = response.json()
            break
        retriable = response.status_code in (408, 409, 425, 429, 500, 502, 503, 504)
        if retriable and attempt < max_retries:
            time.sleep(retry_base_delay * (2 ** (attempt - 1)) + random.uniform(0, 0.5))
            continue
        raise Exception(f"API \u54cd\u5e94\u9519\u8bef ({response.status_code}): {_extract_error_message(response)}")

    if result is None:
        raise Exception("Gemini \u539f\u751f\u751f\u56fe\u63a5\u53e3\u672a\u8fd4\u56de\u6709\u6548\u7ed3\u679c\u3002")

    candidates = result.get("candidates", []) if isinstance(result, dict) else []
    response_parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
    for item in response_parts:
        inline_data = item.get("inlineData") or item.get("inline_data")
        if inline_data and inline_data.get("data"):
            return _save_base64_image(inline_data["data"], save_directory, file_prefix, compress_enabled, compress_target)
        file_data = item.get("fileData") or item.get("file_data")
        if isinstance(file_data, dict):
            file_url = file_data.get("fileUri") or file_data.get("file_uri")
            if file_url:
                return _save_url_image(file_url, save_directory, file_prefix, compress_enabled, compress_target, effective_key)

        payload_type, payload_value = _extract_text_image_payload(item.get("text", ""))
        if payload_type == "base64":
            return _save_base64_image(payload_value, save_directory, file_prefix, compress_enabled, compress_target)
        if payload_type == "url":
            return _save_url_image(payload_value, save_directory, file_prefix, compress_enabled, compress_target, effective_key)

    raise Exception(f"Gemini \u539f\u751f\u54cd\u5e94\u4e2d\u6ca1\u6709\u89e3\u6790\u5230\u56fe\u7247: {result}")


def generate_image(prompt, key, ratio, source_img_path, save_directory, file_prefix="img", compress_enabled=False, compress_target=2.0, image_size="1K", model_config=None):
    if not _IMAGE_SLOTS.acquire(blocking=False):
        callback = _IMAGE_JOB_STAGE.get()
        if not callback:
            raise RuntimeError("当前生图任务较多，请稍后再试。")
        callback("queued")
        if not _IMAGE_SLOTS.acquire(timeout=180):
            raise RuntimeError("等待生图名额超过 3 分钟，任务未提交到上游。")
    callback = _IMAGE_JOB_STAGE.get()
    if callback:
        callback("running")
    model = str((model_config or {}).get("model") or "unknown")
    token = _REQUEST_CONTEXT.set((model, str(key or "")))
    started = time.monotonic()
    try:
        result = _generate_image(prompt, key, ratio, source_img_path, save_directory, file_prefix, compress_enabled, compress_target, image_size, model_config)
        _log(f"Web image completed: model={model}, total={time.monotonic()-started:.2f}s")
        return result
    except Exception as exc:
        error = str(exc).replace(str(key), "[REDACTED]") if key else str(exc)
        _log(f"Web image failed: model={model}, total={time.monotonic()-started:.2f}s, error={type(exc).__name__}: {error[:500]}", "ERROR")
        raise
    finally:
        _REQUEST_CONTEXT.reset(token)
        _IMAGE_SLOTS.release()

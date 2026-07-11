#!/usr/bin/env python3
"""把带本地图片的 Markdown 文档同步到 Notion 页面。

主要功能：
1. 支持 YAML / JSON 配置文件；
2. 支持命令行参数、环境变量和配置文件三级覆盖；
3. 正文使用 Notion Markdown Content API 写入
4. 本地图片使用 File Upload API 上传到 Notion
5. 按 Markdown 原始顺序交替写入正文和图片；
6. 首次运行创建页面，后续通过状态文件覆盖更新同一页面。

配置优先级：
命令行参数 > 环境变量 > YAML/JSON 配置 > 默认值

Notion API version: 2026-03-11
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import mimetypes
import os
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal, Mapping, Sequence, TypeVar
from urllib.parse import unquote, urlparse

import requests

API_BASE = "https://api.notion.com"
DEFAULT_API_VERSION = "2026-03-11"
DEFAULT_EXTERNAL_IMAGE_MODE = "import"
DEFAULT_MAX_RETRIES = 6
SINGLE_PART_LIMIT = 20 * 1024 * 1024
MULTI_PART_SIZE = 10 * 1024 * 1024
MAX_MULTI_PART_COUNT = 10_000
MAX_RICH_TEXT_LENGTH = 2000
MAX_FILENAME_BYTES = 900
IMAGE_FIRST_PLACEHOLDER = "\u200b"

IMAGE_LINE_RE = re.compile(r"^\s*!\[(?P<alt>[^\]]*)\]\((?P<target>.+?)\)\s*$")
H1_RE = re.compile(r"^#\s+(.+?)\s*$")
ITALIC_CAPTION_RE = re.compile(r"^\s*(?:\*([^*\n]+)\*|_([^_\n]+)_)\s*$")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

T = TypeVar("T")


class SyncError(RuntimeError):
    """同步过程中的可读错误。"""


@dataclass(frozen=True)
class TextPart:
    kind: Literal["text"]
    content: str


@dataclass(frozen=True)
class ImagePart:
    kind: Literal["image"]
    source: str
    alt: str
    caption: str
    line_number: int


Part = TextPart | ImagePart


@dataclass
class SyncState:
    page_id: str
    page_url: str | None
    parent_page_id: str | None
    source_file: str
    source_sha256: str
    synced_at: str
    api_version: str


@dataclass(frozen=True)
class LoadedConfig:
    data: dict[str, Any]
    path: Path | None

    @property
    def base_dir(self) -> Path:
        return self.path.parent if self.path else Path.cwd()


@dataclass(frozen=True)
class RuntimeOptions:
    markdown: Path
    config_path: Path | None
    token: str | None
    parent_page_id: str | None
    page_id: str | None
    title: str | None
    api_version: str
    state_file: Path | None
    new_page: bool
    no_state: bool
    external_image_mode: Literal["import", "link"]
    allow_delete_child_content: bool
    dry_run: bool
    max_retries: int


class NotionClient:
    def __init__(
        self,
        token: str,
        api_version: str = DEFAULT_API_VERSION,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self.api_version = api_version
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Notion-Version": api_version,
                "Accept": "application/json",
                "User-Agent": "markdown-notion-sync/2.0",
            }
        )

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        json_body: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        data: dict[str, str] | None = None,
        timeout: tuple[int, int] = (15, 180),
    ) -> dict[str, Any]:
        url = (
            path_or_url
            if path_or_url.startswith(("http://", "https://"))
            else f"{API_BASE}{path_or_url}"
        )

        for attempt in range(self.max_retries + 1):
            headers: dict[str, str] = {}
            if files is None:
                headers["Content-Type"] = "application/json"

            try:
                response = self.session.request(
                    method,
                    url,
                    json=json_body if files is None else None,
                    files=files,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    raise SyncError(f"请求 Notion API 失败：{exc}") from exc
                time.sleep(min(2**attempt, 20))
                continue

            if 200 <= response.status_code < 300:
                if not response.content:
                    return {}
                try:
                    return response.json()
                except ValueError as exc:
                    raise SyncError(
                        f"Notion API 返回了非 JSON 内容：HTTP {response.status_code}"
                    ) from exc

            retryable = response.status_code == 429 or 500 <= response.status_code < 600
            if retryable and attempt < self.max_retries:
                retry_after = response.headers.get("Retry-After")
                try:
                    wait_seconds = (
                        float(retry_after) if retry_after else min(2**attempt, 20)
                    )
                except ValueError:
                    wait_seconds = min(2**attempt, 20)
                time.sleep(max(wait_seconds, 0.5))
                continue

            try:
                payload = response.json()
            except ValueError:
                payload = {"message": response.text.strip()}

            code = payload.get("code", "unknown_error")
            message = payload.get("message", response.reason)
            request_id = payload.get("request_id") or response.headers.get("x-request-id")
            detail = f"HTTP {response.status_code}, {code}: {message}"
            if request_id:
                detail += f"（request_id={request_id}）"
            raise SyncError(detail)

        raise SyncError("Notion API 请求失败，且已达到最大重试次数。")

    def create_page(
        self,
        parent_page_id: str,
        title: str,
        markdown: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "parent": {"page_id": parent_page_id},
            "properties": {"title": {"title": rich_text(title)}},
        }
        if markdown and markdown.strip():
            payload["markdown"] = markdown
        return self.request("POST", "/v1/pages", json_body=payload)

    def update_page_title(self, page_id: str, title: str) -> dict[str, Any]:
        return self.request(
            "PATCH",
            f"/v1/pages/{page_id}",
            json_body={"properties": {"title": {"title": rich_text(title)}}},
        )

    def replace_markdown(
        self,
        page_id: str,
        markdown: str,
        *,
        allow_deleting_content: bool = False,
    ) -> dict[str, Any]:
        command: dict[str, Any] = {"new_str": markdown}
        if allow_deleting_content:
            command["allow_deleting_content"] = True
        return self.request(
            "PATCH",
            f"/v1/pages/{page_id}/markdown",
            json_body={"type": "replace_content", "replace_content": command},
        )

    def append_markdown(self, page_id: str, markdown: str) -> dict[str, Any]:
        return self.request(
            "PATCH",
            f"/v1/pages/{page_id}/markdown",
            json_body={
                "type": "insert_content",
                "insert_content": {
                    "content": markdown,
                    "position": {"type": "end"},
                },
            },
        )

    def append_uploaded_image(
        self,
        page_id: str,
        file_upload_id: str,
        caption: str,
    ) -> dict[str, Any]:
        image: dict[str, Any] = {
            "type": "file_upload",
            "file_upload": {"id": file_upload_id},
        }
        if caption:
            image["caption"] = rich_text(caption)

        return self.request(
            "PATCH",
            f"/v1/blocks/{page_id}/children",
            json_body={
                "children": [
                    {
                        "object": "block",
                        "type": "image",
                        "image": image,
                    }
                ]
            },
        )

    def append_external_image(
        self,
        page_id: str,
        url: str,
        caption: str,
    ) -> dict[str, Any]:
        image: dict[str, Any] = {"type": "external", "external": {"url": url}}
        if caption:
            image["caption"] = rich_text(caption)
        return self.request(
            "PATCH",
            f"/v1/blocks/{page_id}/children",
            json_body={
                "children": [
                    {
                        "object": "block",
                        "type": "image",
                        "image": image,
                    }
                ]
            },
        )

    def upload_local_file(self, path: Path) -> str:
        size = path.stat().st_size
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if not content_type.startswith("image/"):
            raise SyncError(
                f"Markdown 图片不是 Notion image 块支持的图片 MIME 类型："
                f"{path}（{content_type}）"
            )

        filename = safe_filename(path.name)
        if size <= SINGLE_PART_LIMIT:
            return self._upload_single_part(path, filename, content_type)
        return self._upload_multi_part(path, filename, content_type, size)

    def _upload_single_part(
        self,
        path: Path,
        filename: str,
        content_type: str,
    ) -> str:
        created = self.request(
            "POST",
            "/v1/file_uploads",
            json_body={
                "mode": "single_part",
                "filename": filename,
                "content_type": content_type,
            },
        )
        upload_id = require_string(created, "id", "创建 File Upload")
        upload_url = created.get("upload_url") or f"/v1/file_uploads/{upload_id}/send"

        with path.open("rb") as file_obj:
            sent = self.request(
                "POST",
                upload_url,
                files={"file": (filename, file_obj, content_type)},
            )
        status = sent.get("status")
        if status not in (None, "uploaded"):
            raise SyncError(f"图片上传后状态异常：{status}")
        return upload_id

    def _upload_multi_part(
        self,
        path: Path,
        filename: str,
        content_type: str,
        size: int,
    ) -> str:
        number_of_parts = math.ceil(size / MULTI_PART_SIZE)
        if number_of_parts > MAX_MULTI_PART_COUNT:
            raise SyncError(
                f"文件过大，需要 {number_of_parts} 个分片，"
                f"超过 Notion 的 {MAX_MULTI_PART_COUNT} 片限制。"
            )

        created = self.request(
            "POST",
            "/v1/file_uploads",
            json_body={
                "mode": "multi_part",
                "number_of_parts": number_of_parts,
                "filename": filename,
                "content_type": content_type,
            },
        )
        upload_id = require_string(created, "id", "创建分片 File Upload")
        upload_url = created.get("upload_url") or f"/v1/file_uploads/{upload_id}/send"

        with path.open("rb") as file_obj:
            for part_number in range(1, number_of_parts + 1):
                chunk = file_obj.read(MULTI_PART_SIZE)
                if not chunk:
                    raise SyncError(f"读取分片失败：第 {part_number} 片为空。")
                self.request(
                    "POST",
                    upload_url,
                    files={"file": (filename, chunk, content_type)},
                    data={"part_number": str(part_number)},
                )

        completed = self.request(
            "POST",
            f"/v1/file_uploads/{upload_id}/complete",
            json_body={},
        )
        if completed.get("status") != "uploaded":
            raise SyncError(f"分片上传完成后状态异常：{completed.get('status')}")
        return upload_id

    def import_external_file(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme.lower() != "https":
            raise SyncError(
                "Notion external_url 导入要求公开可访问的 HTTPS 地址：" f"{url}"
            )

        filename = filename_from_url(url)
        created = self.request(
            "POST",
            "/v1/file_uploads",
            json_body={
                "mode": "external_url",
                "external_url": url,
                "filename": filename,
            },
        )
        upload_id = require_string(created, "id", "导入外部图片")
        status = created.get("status")
        if status == "uploaded":
            return upload_id
        if status == "failed":
            raise SyncError(f"Notion 导入外部图片失败：{url}")

        delays = [2, 3, 5, 8, 13, 20, 30, 30]
        for delay in delays:
            time.sleep(delay)
            current = self.request("GET", f"/v1/file_uploads/{upload_id}")
            status = current.get("status")
            if status == "uploaded":
                return upload_id
            if status in ("failed", "expired"):
                result = current.get("file_import_result")
                raise SyncError(f"Notion 导入外部图片失败：{url}；详情：{result}")

        raise SyncError(f"等待外部图片导入超时：{url}")


def rich_text(text: str) -> list[dict[str, Any]]:
    """按 Notion rich_text 单段长度限制切分纯文本。"""
    if not text:
        return []
    result: list[dict[str, Any]] = []
    for index in range(0, len(text), MAX_RICH_TEXT_LENGTH):
        result.append(
            {
                "type": "text",
                "text": {"content": text[index : index + MAX_RICH_TEXT_LENGTH]},
            }
        )
    return result


def require_string(payload: Mapping[str, Any], key: str, action: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise SyncError(f"{action}成功，但响应中缺少字段 {key!r}。")
    return value


def safe_filename(filename: str) -> str:
    """按 Notion 900 字节文件名上限安全截断，并保留扩展名。"""
    encoded = filename.encode("utf-8")
    if len(encoded) <= MAX_FILENAME_BYTES:
        return filename

    path = Path(filename)
    suffix = path.suffix
    stem = path.stem
    while len((stem + suffix).encode("utf-8")) > MAX_FILENAME_BYTES and stem:
        stem = stem[:-1]
    return (stem or "file") + suffix


def filename_from_url(url: str) -> str:
    path_name = Path(unquote(urlparse(url).path)).name
    return safe_filename(path_name or "image")


def normalize_notion_id(value: str) -> str:
    """接受 UUID、无连字符 ID 或 Notion 页面 URL。"""
    compact_matches = re.findall(r"(?i)(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])", value)
    if compact_matches:
        return str(uuid.UUID(compact_matches[-1]))

    dashed_matches = re.findall(
        r"(?i)([0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
        r"[89ab][0-9a-f]{3}-[0-9a-f]{12})",
        value,
    )
    if dashed_matches:
        return str(uuid.UUID(dashed_matches[-1]))

    try:
        return str(uuid.UUID(value.strip()))
    except ValueError as exc:
        raise SyncError(f"无法识别 Notion 页面 ID 或 URL：{value}") from exc


def extract_image_target(raw_target: str) -> str:
    target = raw_target.strip()
    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")]

    title_match = re.match(r'^(.*?)(?:\s+["\'].*["\'])$', target)
    if title_match:
        target = title_match.group(1).strip()
    return target


def split_markdown(markdown: str) -> tuple[str, list[Part]]:
    """提取首个 H1 为页面标题，并按独立图片行切分文档。"""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    title: str | None = None
    title_line_index: int | None = None
    in_fence = False
    fence_marker = ""

    for index, line in enumerate(lines):
        fence = FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker[0]
            elif marker[0] == fence_marker:
                in_fence = False
            continue
        if not in_fence:
            heading = H1_RE.match(line)
            if heading:
                title = strip_inline_markdown(heading.group(1))
                title_line_index = index
                break

    if title_line_index is not None:
        del lines[title_line_index]
    if not title:
        title = "Untitled"

    parts: list[Part] = []
    text_buffer: list[str] = []
    in_fence = False
    fence_marker = ""
    index = 0

    def flush_text() -> None:
        content = "\n".join(text_buffer).strip("\n")
        text_buffer.clear()
        if content.strip():
            parts.append(TextPart(kind="text", content=content))

    while index < len(lines):
        line = lines[index]
        fence = FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker[0]
            elif marker[0] == fence_marker:
                in_fence = False
            text_buffer.append(line)
            index += 1
            continue

        image_match = None if in_fence else IMAGE_LINE_RE.match(line)
        if image_match:
            flush_text()
            alt = image_match.group("alt").strip()
            source = extract_image_target(image_match.group("target"))
            caption = alt

            consume_until = index + 1
            probe = index + 1
            blank_count = 0
            while probe < len(lines) and not lines[probe].strip() and blank_count < 2:
                blank_count += 1
                probe += 1
            if probe < len(lines):
                caption_match = ITALIC_CAPTION_RE.match(lines[probe])
                if caption_match:
                    caption = (
                        caption_match.group(1)
                        or caption_match.group(2)
                        or alt
                    ).strip()
                    consume_until = probe + 1

            parts.append(
                ImagePart(
                    kind="image",
                    source=source,
                    alt=alt,
                    caption=caption,
                    line_number=index + 1,
                )
            )
            index = consume_until
            continue

        text_buffer.append(line)
        index += 1

    flush_text()
    return title, parts


def strip_inline_markdown(value: str) -> str:
    value = re.sub(r"\[(.*?)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"[*_~`]", "", value)
    return value.strip()


def resolve_image_source(
    md_path: Path,
    source: str,
) -> tuple[Literal["local", "remote"], Path | str]:
    parsed = urlparse(source)
    if parsed.scheme in ("http", "https"):
        return "remote", source
    if parsed.scheme == "file":
        local_path = Path(unquote(parsed.path))
    elif parsed.scheme:
        raise SyncError(f"不支持的图片 URI：{source}")
    else:
        local_path = (md_path.parent / unquote(source)).resolve()

    if not local_path.is_file():
        raise SyncError(f"找不到本地图片：{source}（解析为 {local_path}）")
    return "local", local_path


def source_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def default_state_path(md_path: Path) -> Path:
    return md_path.with_suffix(md_path.suffix + ".notion-sync.json")


def load_state(path: Path) -> SyncState | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return SyncState(**payload)
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise SyncError(f"无法读取状态文件 {path}：{exc}") from exc


def save_state(path: Path, state: SyncState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(asdict(state), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def validate_parts(md_path: Path, parts: Iterable[Part]) -> tuple[int, int, int]:
    text_count = 0
    image_count = 0
    local_bytes = 0
    for part in parts:
        if isinstance(part, TextPart):
            text_count += 1
            continue
        image_count += 1
        kind, resolved = resolve_image_source(md_path, part.source)
        if kind == "local":
            assert isinstance(resolved, Path)
            content_type = mimetypes.guess_type(resolved.name)[0] or ""
            if not content_type.startswith("image/"):
                raise SyncError(
                    f"第 {part.line_number} 行引用的文件不是可识别图片：{resolved}"
                )
            local_bytes += resolved.stat().st_size
    return text_count, image_count, local_bytes


def load_config(config_value: str | None) -> LoadedConfig:
    """读取 YAML 或 JSON 配置文件。未传入时返回空配置。"""
    if not config_value:
        return LoadedConfig(data={}, path=None)

    path = Path(config_value).expanduser().resolve()
    if not path.is_file():
        raise SyncError(f"配置文件不存在：{path}")

    suffix = path.suffix.lower()
    try:
        with path.open("r", encoding="utf-8") as file_obj:
            if suffix == ".json":
                data = json.load(file_obj)
            elif suffix in {".yaml", ".yml"}:
                try:
                    import yaml  # type: ignore[import-untyped]
                except ImportError as exc:
                    raise SyncError(
                        "读取 YAML 需要 PyYAML，请运行：pip install PyYAML"
                    ) from exc
                data = yaml.safe_load(file_obj)
            else:
                raise SyncError("配置文件只支持 .json、.yaml 或 .yml")
    except json.JSONDecodeError as exc:
        raise SyncError(
            f"JSON 配置格式错误：{path}:{exc.lineno}:{exc.colno}，{exc.msg}"
        ) from exc
    except OSError as exc:
        raise SyncError(f"无法读取配置文件 {path}：{exc}") from exc
    except Exception as exc:
        if exc.__class__.__module__.startswith("yaml"):
            raise SyncError(f"YAML 配置格式错误：{path}：{exc}") from exc
        raise

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise SyncError("配置文件最外层必须是对象/字典。")

    return LoadedConfig(data=data, path=path)


def config_section(config: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = config.get(name, {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SyncError(f"配置项 {name!r} 必须是对象/字典。")
    return value


def first_value(values: Sequence[T | None], default: T | None = None) -> T | None:
    for value in values:
        if value is not None:
            return value
    return default


def optional_string(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SyncError(f"配置项 {field_name} 必须是字符串。")
    stripped = value.strip()
    return stripped or None


def optional_bool(value: Any, field_name: str) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise SyncError(f"配置项 {field_name} 必须是 true 或 false。")


def optional_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SyncError(f"配置项 {field_name} 必须是整数。")
    return value


def env_bool(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise SyncError(
        f"环境变量 {name} 必须是 true/false、1/0、yes/no 或 on/off。"
    )


def resolve_path(value: str, base_dir: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def build_runtime_options(
    cli: argparse.Namespace,
    loaded: LoadedConfig,
) -> RuntimeOptions:
    notion = config_section(loaded.data, "notion")
    document = config_section(loaded.data, "document")
    sync = config_section(loaded.data, "sync")

    config_markdown = optional_string(document.get("markdown"), "document.markdown")
    markdown_value = first_value(
        [
            cli.markdown,
            os.getenv("NOTION_MARKDOWN_FILE"),
            config_markdown,
        ]
    )
    if not markdown_value:
        raise SyncError(
            "缺少 Markdown 路径。请传入位置参数，或在配置中设置 document.markdown。"
        )
    markdown_path = resolve_path(str(markdown_value), loaded.base_dir)

    token = first_value(
        [
            cli.token,
            os.getenv("NOTION_TOKEN"),
            os.getenv("NOTION_API_KEY"),
            optional_string(notion.get("token"), "notion.token"),
        ]
    )

    parent_page_id = first_value(
        [
            cli.parent_page_id,
            os.getenv("NOTION_PARENT_PAGE_ID"),
            optional_string(notion.get("parent_page_id"), "notion.parent_page_id"),
        ]
    )

    page_id = first_value(
        [
            cli.page_id,
            os.getenv("NOTION_PAGE_ID"),
            optional_string(notion.get("page_id"), "notion.page_id"),
        ]
    )

    title = first_value(
        [
            cli.title,
            os.getenv("NOTION_PAGE_TITLE"),
            optional_string(document.get("title"), "document.title"),
        ]
    )

    api_version = first_value(
        [
            cli.api_version,
            os.getenv("NOTION_API_VERSION"),
            optional_string(notion.get("api_version"), "notion.api_version"),
        ],
        DEFAULT_API_VERSION,
    )
    assert api_version is not None

    config_state_file = optional_string(sync.get("state_file"), "sync.state_file")
    state_file_value = first_value([cli.state_file, config_state_file])
    state_file = (
        resolve_path(str(state_file_value), loaded.base_dir)
        if state_file_value
        else None
    )

    new_page = bool(
        first_value(
            [
                cli.new_page,
                env_bool("NOTION_NEW_PAGE"),
                optional_bool(sync.get("new_page"), "sync.new_page"),
            ],
            False,
        )
    )
    no_state = bool(
        first_value(
            [
                cli.no_state,
                env_bool("NOTION_NO_STATE"),
                optional_bool(sync.get("no_state"), "sync.no_state"),
            ],
            False,
        )
    )
    allow_delete = bool(
        first_value(
            [
                cli.allow_delete_child_content,
                env_bool("NOTION_ALLOW_DELETE_CHILD_CONTENT"),
                optional_bool(
                    sync.get("allow_delete_child_content"),
                    "sync.allow_delete_child_content",
                ),
            ],
            False,
        )
    )
    dry_run = bool(
        first_value(
            [
                cli.dry_run,
                env_bool("NOTION_DRY_RUN"),
                optional_bool(sync.get("dry_run"), "sync.dry_run"),
            ],
            False,
        )
    )

    external_mode_value = first_value(
        [
            cli.external_image_mode,
            os.getenv("NOTION_EXTERNAL_IMAGE_MODE"),
            optional_string(
                sync.get("external_image_mode"),
                "sync.external_image_mode",
            ),
        ],
        DEFAULT_EXTERNAL_IMAGE_MODE,
    )
    if external_mode_value not in {"import", "link"}:
        raise SyncError("external_image_mode 只能是 import 或 link。")
    external_image_mode: Literal["import", "link"] = external_mode_value  # type: ignore[assignment]

    max_retries_value = first_value(
        [
            cli.max_retries,
            optional_int(sync.get("max_retries"), "sync.max_retries"),
        ],
        DEFAULT_MAX_RETRIES,
    )
    assert max_retries_value is not None
    if max_retries_value < 0 or max_retries_value > 20:
        raise SyncError("max_retries 必须在 0 到 20 之间。")

    return RuntimeOptions(
        markdown=markdown_path,
        config_path=loaded.path,
        token=str(token) if token else None,
        parent_page_id=str(parent_page_id) if parent_page_id else None,
        page_id=str(page_id) if page_id else None,
        title=str(title) if title else None,
        api_version=str(api_version),
        state_file=state_file,
        new_page=new_page,
        no_state=no_state,
        external_image_mode=external_image_mode,
        allow_delete_child_content=allow_delete,
        dry_run=dry_run,
        max_retries=max_retries_value,
    )


def sync_document(options: RuntimeOptions) -> int:
    md_path = options.markdown
    if not md_path.is_file():
        raise SyncError(f"Markdown 文件不存在：{md_path}")

    markdown = md_path.read_text(encoding="utf-8")
    detected_title, parts = split_markdown(markdown)
    title = options.title or detected_title
    text_count, image_count, local_bytes = validate_parts(md_path, parts)

    if options.config_path:
        print(f"配置：{options.config_path}")
    print(f"文档：{md_path}")
    print(f"页面标题：{title}")
    print(f"内容片段：{text_count} 个文本片段，{image_count} 张图片")
    print(f"本地图片总大小：{local_bytes / 1024 / 1024:.2f} MiB")
    print(f"Notion API 版本：{options.api_version}")

    if options.dry_run:
        for number, part in enumerate(parts, start=1):
            if isinstance(part, TextPart):
                preview = re.sub(r"\s+", " ", part.content)[:80]
                print(f"[{number:02d}] 文本：{preview}")
            else:
                kind, resolved = resolve_image_source(md_path, part.source)
                print(
                    f"[{number:02d}] 图片（{kind}）：{resolved}；"
                    f"图注：{part.caption}"
                )
        print("Dry run 完成：未调用 Notion API。")
        return 0

    if not options.token:
        raise SyncError(
            "缺少 Notion Token。请在配置中设置 notion.token，"
            "或使用 NOTION_TOKEN / --token。"
        )

    state_path = options.state_file or default_state_path(md_path)
    existing_state = (
        None
        if options.new_page or options.no_state
        else load_state(state_path)
    )

    page_id: str | None = None
    page_url: str | None = None
    parent_page_id: str | None = None

    if options.page_id:
        page_id = normalize_notion_id(options.page_id)
    elif existing_state:
        page_id = normalize_notion_id(existing_state.page_id)
        page_url = existing_state.page_url
        parent_page_id = existing_state.parent_page_id

    if options.parent_page_id:
        parent_page_id = normalize_notion_id(options.parent_page_id)

    if page_id is None and parent_page_id is None:
        raise SyncError(
            "首次同步需要 notion.parent_page_id、--parent-page-id 或 "
            "NOTION_PARENT_PAGE_ID；也可以用 notion.page_id / --page-id "
            "直接覆盖已有页面。"
        )

    client = NotionClient(
        token=options.token,
        api_version=options.api_version,
        max_retries=options.max_retries,
    )

    initial_text_index: int | None = (
        0 if parts and isinstance(parts[0], TextPart) else None
    )
    initial_markdown = (
        parts[0].content
        if initial_text_index == 0 and isinstance(parts[0], TextPart)
        else IMAGE_FIRST_PLACEHOLDER
    )

    if page_id is None:
        assert parent_page_id is not None
        print("正在创建 Notion 页面……")
        page = client.create_page(parent_page_id, title, initial_markdown)
        page_id = require_string(page, "id", "创建页面")
        page_url = page.get("url") if isinstance(page.get("url"), str) else None
        print(f"已创建页面：{page_url or page_id}")
    else:
        print(f"正在覆盖同步已有页面：{page_id}")
        client.update_page_title(page_id, title)
        client.replace_markdown(
            page_id,
            initial_markdown,
            allow_deleting_content=options.allow_delete_child_content,
        )

    for number, part in enumerate(parts, start=1):
        if number - 1 == initial_text_index:
            continue

        if isinstance(part, TextPart):
            if part.content.strip():
                print(f"[{number}/{len(parts)}] 写入 Markdown 文本……")
                client.append_markdown(page_id, part.content)
            continue

        kind, resolved = resolve_image_source(md_path, part.source)
        print(f"[{number}/{len(parts)}] 同步图片：{part.source}")
        if kind == "local":
            assert isinstance(resolved, Path)
            upload_id = client.upload_local_file(resolved)
            client.append_uploaded_image(page_id, upload_id, part.caption)
        else:
            assert isinstance(resolved, str)
            if options.external_image_mode == "link":
                client.append_external_image(page_id, resolved, part.caption)
            else:
                upload_id = client.import_external_file(resolved)
                client.append_uploaded_image(page_id, upload_id, part.caption)

    if not options.no_state:
        state = SyncState(
            page_id=page_id,
            page_url=page_url,
            parent_page_id=parent_page_id,
            source_file=str(md_path),
            source_sha256=source_sha256(md_path),
            synced_at=datetime.now(timezone.utc).isoformat(),
            api_version=options.api_version,
        )
        save_state(state_path, state)
        print(f"状态文件已保存：{state_path}")

    print("同步完成。")
    if page_url:
        print(f"Notion 页面：{page_url}")
    else:
        print(f"Notion page_id：{page_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "通过 Notion API 同步 Markdown，并把本地图片上传到 Notion。"
            "支持 YAML/JSON 配置。"
        )
    )
    parser.add_argument(
        "markdown",
        nargs="?",
        default=None,
        help="Markdown 文件路径；也可写在配置的 document.markdown 中",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="YAML 或 JSON 配置文件路径",
    )
    parser.add_argument(
        "--parent-page-id",
        default=None,
        help="首次创建页面时使用的父页面 ID 或 URL",
    )
    parser.add_argument(
        "--page-id",
        default=None,
        help="覆盖同步到已有页面 ID 或 URL；优先于状态文件",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="覆盖从首个 H1 提取的页面标题",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Notion Token；不建议在共享终端历史中使用",
    )
    parser.add_argument(
        "--api-version",
        default=None,
        help=f"Notion-Version 请求头；默认 {DEFAULT_API_VERSION}",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="自定义状态文件路径",
    )
    page_mode_group = parser.add_mutually_exclusive_group()
    page_mode_group.add_argument(
        "--new-page",
        dest="new_page",
        action="store_true",
        help="忽略已有状态文件并重新创建页面",
    )
    page_mode_group.add_argument(
        "--reuse-page",
        dest="new_page",
        action="store_false",
        help="允许读取状态文件并复用已有页面",
    )
    parser.set_defaults(new_page=None)

    state_group = parser.add_mutually_exclusive_group()
    state_group.add_argument(
        "--no-state",
        dest="no_state",
        action="store_true",
        help="不读取或写入状态文件",
    )
    state_group.add_argument(
        "--use-state",
        dest="no_state",
        action="store_false",
        help="读取并写入状态文件",
    )
    parser.set_defaults(no_state=None)
    parser.add_argument(
        "--external-image-mode",
        choices=("import", "link"),
        default=None,
        help="远程图片处理方式：import 导入 Notion；link 保留外链",
    )
    delete_group = parser.add_mutually_exclusive_group()
    delete_group.add_argument(
        "--allow-delete-child-content",
        dest="allow_delete_child_content",
        action="store_true",
        help="覆盖时允许删除页面内已有子页面或子数据库",
    )
    delete_group.add_argument(
        "--protect-child-content",
        dest="allow_delete_child_content",
        action="store_false",
        help="保护已有子页面和子数据库，禁止覆盖删除",
    )
    parser.set_defaults(allow_delete_child_content=None)

    run_mode_group = parser.add_mutually_exclusive_group()
    run_mode_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="只解析和检查 Markdown、图片路径，不调用 API",
    )
    run_mode_group.add_argument(
        "--execute",
        dest="dry_run",
        action="store_false",
        help="执行真实同步，可覆盖配置文件中的 dry_run=true",
    )
    parser.set_defaults(dry_run=None)
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help=f"API 可重试错误的最大重试次数；默认 {DEFAULT_MAX_RETRIES}",
    )
    return parser


def main() -> int:
    parser = build_parser()
    cli = parser.parse_args()
    try:
        loaded = load_config(cli.config)
        options = build_runtime_options(cli, loaded)
        return sync_document(options)
    except (SyncError, UnicodeDecodeError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

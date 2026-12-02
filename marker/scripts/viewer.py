"""Interactive web viewer for Marker (modelled on indra-ocr-viewer).

Run standalone or via `marker_gui` / `marker_server`:
    marker_gui --port 8000
    marker_server --port 8000
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

import pypdfium2
from PIL import Image

from marker.builders.document import DocumentBuilder
from marker.builders.line import LineBuilder
from marker.builders.ocr import OcrBuilder
from marker.builders.structure import StructureBuilder
from marker.config.parser import ConfigParser
from marker.converters.pdf import PdfConverter
from marker.logger import get_logger
from marker.models import create_model_dict
from marker.output import make_image_paths_relative
from marker.providers.registry import provider_from_filepath
from marker.renderers.chunk import ChunkRenderer, json_to_chunks
from marker.renderers.json import JSONRenderer
from marker.renderers.markdown import MarkdownRenderer, cleanup_text
from marker.schema import BlockTypes
from marker.scripts.common import sanitize_html_for_display
from marker.settings import settings

logger = get_logger()

try:
    from indra_ocr.viewer import LOGO
except Exception:
    LOGO = ""

MARKER_VERSION = "2.2.1"
MAX_SIDE = 1600
MODES = ("auto", "no_ocr", "fast", "indra", "balanced", "vllm", "surya", "accurate")
TIMING_KEYS = ("layout_ms", "ocr_ms", "postprocess_ms", "render_ms", "total_ms")

ALLOWED_EXTENSIONS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".tiff",
    ".tif",
    ".bmp",
    ".pptx",
    ".docx",
    ".xlsx",
    ".html",
    ".htm",
    ".epub",
}

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".tiff",
    ".tif",
    ".bmp",
}

GROUP_CONTAINER_TYPES = {
    BlockTypes.ListGroup,
    BlockTypes.FigureGroup,
    BlockTypes.PictureGroup,
    BlockTypes.TableGroup,
}


def _default_device_mode() -> str:
    return "balanced" if settings.TORCH_DEVICE_MODEL == "cuda" else "fast"


def _parse_page_range_spec(spec: str, total_pages: int, max_pages: int) -> List[int]:
    """Parse a comma-separated page range string like '0,2-5' (0-indexed)."""
    spec = (spec or "").strip()
    if not spec:
        return list(range(min(total_pages, max(1, max_pages))))
    pages: List[int] = []
    seen = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_str, b_str = part.split("-", 1)
            a = max(0, int(a_str.strip()))
            b = min(total_pages - 1, int(b_str.strip()))
            for p in range(a, b + 1):
                if 0 <= p < total_pages and p not in seen:
                    seen.add(p)
                    pages.append(p)
        else:
            p = int(part)
            if 0 <= p < total_pages and p not in seen:
                seen.add(p)
                pages.append(p)
    return pages[: max(1, max_pages)]


def _inline_images_in_html(html_str: str, encoded_images: Dict[str, str]) -> str:
    """Replace relative image src attributes with base64 data URLs for preview."""
    if not html_str or not encoded_images:
        return html_str

    def _repl(match: re.Match) -> str:
        quote = match.group(1)
        src = match.group(2)
        if src in encoded_images:
            return f"src={quote}{encoded_images[src]}{quote}"
        return match.group(0)

    return re.sub(r"""src=(['"])([^'"]+)\1""", _repl, html_str)


def _extract_body_html(full_html: str) -> str:
    """Extract inner content of <body>...</body> from HTMLRenderer output."""
    m = re.search(r"<body[^>]*>(.*)</body>", full_html or "", flags=re.S | re.I)
    return m.group(1).strip() if m else (full_html or "").strip()


class ViewerEngine:
    """Holds uploaded documents and converts one page per request with the
    selected pipeline options so the browser displays each page as it finishes."""

    def __init__(
        self,
        model_supplier: Optional[Callable[[], Dict[str, Any]]] = None,
        defaults: Optional[Dict[str, Any]] = None,
        max_upload_bytes: int = 100 * 1024 * 1024,
        output_root: Optional[str] = None,
    ):
        self._model_supplier = model_supplier
        self._models: Optional[Dict[str, Any]] = None
        self.max_upload_bytes = max_upload_bytes
        self.output_root = os.path.abspath(output_root or settings.OUTPUT_DIR)
        self.defaults = defaults or {
            "mode": "auto",
            "force_ocr": False,
            "use_llm": False,
            "strip_existing_ocr": False,
            "keep_headers_footers": False,
            "dpi": 300,
            "max_pages": 1000,
        }
        self.tmp = tempfile.TemporaryDirectory(prefix="marker_viewer_")
        self.docs_lock = threading.Lock()
        self.model_lock = threading.Lock()
        self.docs: Dict[str, Dict[str, Any]] = {}

    def get_models(self) -> Dict[str, Any]:
        if self._model_supplier is not None:
            models = self._model_supplier()
            if models is not None:
                return models
        if self._models is None:
            with self.model_lock:
                if self._models is None:
                    self._models = create_model_dict()
        return self._models

    def info(self, has_api_docs: bool = True) -> Dict[str, Any]:
        return {
            "version": MARKER_VERSION,
            "device": str(settings.TORCH_DEVICE_MODEL),
            "default_device_mode": _default_device_mode(),
            "modes": ["auto", "no_ocr", "fast", "balanced", "vllm"],
            "defaults": self.defaults,
            "api_docs": has_api_docs,
        }

    def upload(self, data: bytes, filename: str = "document.pdf") -> Dict[str, Any]:
        if not data:
            raise ValueError("上传文件为空。")
        if len(data) > self.max_upload_bytes:
            raise ValueError("上传文件超过大小限制。")

        raw_name = os.path.basename(filename or "document.pdf")
        ext = os.path.splitext(raw_name)[1].lower()
        if not ext:
            if data[:5] == b"%PDF-":
                ext = ".pdf"
            else:
                ext = ".png"
        if ext not in ALLOWED_EXTENSIONS:
            raise ValueError(f"不支持的文件类型：{ext}")

        did = uuid.uuid4().hex[:12]
        filepath = os.path.join(self.tmp.name, f"{did}{ext}")
        with open(filepath, "wb") as f:
            f.write(data)

        try:
            if ext == ".pdf" or data[:5] == b"%PDF-":
                pdf_doc = pypdfium2.PdfDocument(filepath)
                try:
                    num_pages = len(pdf_doc)
                finally:
                    pdf_doc.close()
            elif ext in IMAGE_EXTENSIONS:
                with Image.open(filepath) as im:
                    num_pages = max(1, int(getattr(im, "n_frames", 1)))
            else:
                provider_cls = provider_from_filepath(filepath)
                with provider_cls(filepath) as provider:
                    num_pages = len(provider)
        except Exception as exc:
            try:
                os.remove(filepath)
            except OSError:
                pass
            raise ValueError(f"无法读取文档：{exc}") from exc

        stem = os.path.splitext(raw_name)[0]
        if not stem or stem in (".", ".."):
            stem = "document"
        out_folder = os.path.join(self.output_root, stem)
        with self.docs_lock:
            self.docs[did] = {
                "id": did,
                "path": filepath,
                "filename": raw_name,
                "ext": ext,
                "pages": max(1, num_pages),
                "stem": stem,
                "out_folder": out_folder,
                "images_folder": os.path.join(out_folder, "images"),
                "page_order": [],
                "saved_pages": {},
            }
            while len(self.docs) > 24:
                old_id = next(iter(self.docs))
                old_info = self.docs.pop(old_id, None)
                if old_info and os.path.exists(old_info["path"]):
                    try:
                        os.remove(old_info["path"])
                    except OSError:
                        pass

        return {
            "id": did,
            "pages": max(1, num_pages),
            "filename": raw_name,
        }

    def prepare(self, did: str, page_indices: List[int]) -> Dict[str, Any]:
        with self.docs_lock:
            doc_info = self.docs.get(did)
        if doc_info is None:
            raise ValueError("文档不存在，请重新上传。")

        out_folder = doc_info["out_folder"]
        if os.path.isdir(out_folder):
            shutil.rmtree(out_folder, ignore_errors=True)
        os.makedirs(doc_info["images_folder"], exist_ok=True)

        with self.docs_lock:
            doc_info["page_order"] = [int(p) for p in page_indices]
            doc_info["saved_pages"] = {}
        return {"id": did, "output_dir": out_folder}

    def page(self, did: str, n: int, opts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        opts = opts or {}
        with self.docs_lock:
            doc_info = self.docs.get(did)
        if doc_info is None:
            raise ValueError("文档不存在，请重新上传或选择文件。")
        result = self.convert_page(
            filepath=doc_info["path"],
            total_pages=doc_info["pages"],
            n=n,
            opts=opts,
            images_folder=doc_info["images_folder"],
        )
        with self.docs_lock:
            doc_info["saved_pages"][n] = result["markdown"]
            page_order = doc_info["page_order"] or sorted(
                doc_info["saved_pages"]
            )
            combined_markdown = "\n\n---\n\n".join(
                doc_info["saved_pages"][p]
                for p in page_order
                if p in doc_info["saved_pages"]
            )
            os.makedirs(doc_info["out_folder"], exist_ok=True)
            markdown_path = os.path.join(
                doc_info["out_folder"], f"{doc_info['stem']}.md"
            )
            with open(
                markdown_path, "w", encoding=settings.OUTPUT_ENCODING
            ) as markdown_file:
                markdown_file.write(combined_markdown)
        return result

    def convert_page(
        self,
        filepath: str,
        total_pages: int,
        n: int,
        opts: Optional[Dict[str, Any]] = None,
        images_folder: Optional[str] = None,
        display_image_path: Optional[str] = None,
        display_image_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        opts = opts or {}
        if n < 0 or n >= total_pages:
            raise ValueError(f"页码超出范围（0..{total_pages - 1}）。")
        if not images_folder:
            raise ValueError("images_folder is required")

        mode = str(opts.get("mode") or "auto").lower()
        if mode not in MODES:
            raise ValueError(f"模式必须是以下之一：{MODES}")

        force_ocr = bool(opts.get("force_ocr", False))
        use_llm = bool(opts.get("use_llm", False))
        strip_existing_ocr = bool(opts.get("strip_existing_ocr", False))
        keep_headers_footers = bool(
            opts.get("keep_headers_footers", opts.get("furniture", False))
        )
        dpi = int(max(72, min(300, float(opts.get("dpi") or 300))))

        cli_options = {
            "page_range": str(n),
            "force_ocr": force_ocr,
            "disable_ocr": mode == "no_ocr",
            "use_llm": use_llm,
            "strip_existing_ocr": strip_existing_ocr,
            "keep_pageheader_in_output": keep_headers_footers,
            "keep_pagefooter_in_output": keep_headers_footers,
            "mode": None if mode == "auto" else mode,
        }
        config_parser = ConfigParser(cli_options)
        config_dict = config_parser.generate_config_dict()
        config_dict["pdftext_workers"] = 1
        config_dict["disable_tqdm"] = True

        if True:
            t_start = time.perf_counter()
            models = self.get_models()
            converter = PdfConverter(
                config=config_dict,
                artifact_dict=models,
                processor_list=config_parser.get_processors(),
                renderer=None,
                llm_service=config_parser.get_llm_service(),
            )
            resolved_mode = converter.mode

            provider_cls = provider_from_filepath(filepath)
            layout_builder = converter.resolve_dependencies(
                converter.layout_builder_class
            )
            line_builder = converter.resolve_dependencies(LineBuilder)
            ocr_builder = converter.resolve_dependencies(OcrBuilder)
            doc_builder = DocumentBuilder(converter.config)

            with provider_cls(filepath, converter.config) as provider:
                t_l0 = time.perf_counter()
                document = doc_builder.build_document(provider)
                if not doc_builder.disable_ocr and ocr_builder.can_convert_pdf_with_indra(
                    provider, layout_builder
                ):
                    layout_ms = (time.perf_counter() - t_l0) * 1000.0
                    t_ocr0 = time.perf_counter()
                    ocr_builder.convert_pdf_with_indra(document, provider)
                    ocr_ms = (time.perf_counter() - t_ocr0) * 1000.0
                else:
                    layout_builder(document, provider)
                    line_builder(document, provider)
                    doc_builder.render_highres(document, provider)
                    layout_ms = (time.perf_counter() - t_l0) * 1000.0
                    t_ocr0 = time.perf_counter()
                    if not doc_builder.disable_ocr:
                        ocr_builder(document, provider)
                    ocr_ms = (time.perf_counter() - t_ocr0) * 1000.0

                provider_lines = list(
                    (getattr(provider, "page_lines", {}) or {}).get(n, [])
                )
                display_img = provider.get_images([n], dpi)[0].convert("RGB")

            t_pp0 = time.perf_counter()
            structure_builder_cls = converter.resolve_dependencies(StructureBuilder)
            structure_builder_cls(document)
            for processor in converter.processor_list:
                processor(document)
            postprocess_ms = (time.perf_counter() - t_pp0) * 1000.0

            t_r0 = time.perf_counter()
            md_renderer = converter.resolve_dependencies(MarkdownRenderer)
            json_renderer = converter.resolve_dependencies(JSONRenderer)
            chunk_renderer = converter.resolve_dependencies(ChunkRenderer)

            doc_output = document.render(md_renderer.block_config)
            full_html, extracted_images = md_renderer.extract_html(document, doc_output)
            markdown_str = cleanup_text(md_renderer.md_cls.convert(full_html))
            markdown_str = make_image_paths_relative(
                markdown_str, (extracted_images or {}).keys(), "md"
            )

            os.makedirs(images_folder, exist_ok=True)
            for img_name, pil_im in (extracted_images or {}).items():
                pil_im.convert("RGB").save(
                    os.path.join(images_folder, img_name),
                    format=settings.OUTPUT_IMAGE_FORMAT,
                )

            img_fmt = settings.OUTPUT_IMAGE_FORMAT.lower()
            encoded_images: Dict[str, str] = {}
            for img_name, pil_im in (extracted_images or {}).items():
                buf = io.BytesIO()
                pil_im.convert("RGB").save(buf, format=settings.OUTPUT_IMAGE_FORMAT)
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                encoded_images[img_name] = f"data:image/{img_fmt};base64,{b64}"

            preview_html = sanitize_html_for_display(
                _inline_images_in_html(_extract_body_html(full_html), encoded_images)
            )
            clean_full_html = sanitize_html_for_display(full_html)

            page_json_dict: Dict[str, Any] = {}
            page_chunks_list: List[Dict[str, Any]] = []
            if doc_output.children:
                page_json_model = json_renderer.extract_json(
                    document, doc_output.children[0]
                )
                page_json_dict = page_json_model.model_dump(mode="json")
                raw_chunks = json_to_chunks(
                    page_json_model,
                    set(str(b) for b in chunk_renderer.image_blocks),
                )
                if isinstance(raw_chunks, list):
                    page_chunks_list = [c.model_dump(mode="json") for c in raw_chunks]
                elif raw_chunks is not None:
                    page_chunks_list = [raw_chunks.model_dump(mode="json")]

            # Prepare display image (downscaled to MAX_SIDE if needed)
            orig_w, orig_h = display_img.size
            scale = min(1.0, MAX_SIDE / max(orig_w, orig_h, 1))
            if scale < 1.0:
                disp_w = max(1, int(round(orig_w * scale)))
                disp_h = max(1, int(round(orig_h * scale)))
                display_img = display_img.resize(
                    (disp_w, disp_h), Image.Resampling.LANCZOS
                )
            else:
                disp_w, disp_h = orig_w, orig_h

            jpg_buf = io.BytesIO()
            display_img.save(jpg_buf, format="JPEG", quality=84)
            if display_image_path:
                os.makedirs(os.path.dirname(display_image_path), exist_ok=True)
                with open(display_image_path, "wb") as image_file:
                    image_file.write(jpg_buf.getvalue())
            img_value = display_image_url or (
                "data:image/jpeg;base64,"
                + base64.b64encode(jpg_buf.getvalue()).decode("ascii")
            )

            page_obj = document.pages[0]
            page_size = (
                max(1.0, float(page_obj.polygon.width)),
                max(1.0, float(page_obj.polygon.height)),
            )

            def _scale_bbox(poly) -> List[float]:
                rescaled = poly.rescale(page_size, (disp_w, disp_h)).bbox
                return [round(float(v), 1) for v in rescaled[:4]]

            # Collect layout blocks in reading order
            ordered_blocks = []
            seen_block_ids = set()

            def _visit_block(blk):
                if blk is None or blk.removed or blk.id in seen_block_ids:
                    return
                if blk.block_type in GROUP_CONTAINER_TYPES and blk.structure:
                    for child_id in blk.structure:
                        _visit_block(page_obj.get_block(child_id))
                    return
                if blk.block_type in (BlockTypes.Line, BlockTypes.Span, BlockTypes.Char):
                    return
                seen_block_ids.add(blk.id)
                ordered_blocks.append(blk)

            for bid in page_obj.structure or []:
                _visit_block(page_obj.get_block(bid))

            blocks_out = []
            block_methods = set()
            for blk in ordered_blocks:
                btype = (
                    blk.block_type.name
                    if hasattr(blk.block_type, "name")
                    else str(blk.block_type)
                )
                b_method = (
                    blk.text_extraction_method
                    or page_obj.text_extraction_method
                    or "pdftext"
                )
                block_methods.add(b_method)
                b_text = (blk.raw_text(document) or "").strip()
                b_html = sanitize_html_for_display(getattr(blk, "html", "") or "")
                blocks_out.append(
                    {
                        "id": str(blk.id),
                        "label": btype,
                        "box": _scale_bbox(blk.polygon),
                        "text": b_text,
                        "html": b_html,
                        "source": b_method,
                        "ignored": bool(blk.ignore_for_output),
                    }
                )

            # Collect text lines on the page
            lines_out = []
            doc_lines = page_obj.contained_blocks(document, (BlockTypes.Line,))
            if doc_lines:
                for ln in doc_lines:
                    if ln.removed:
                        continue
                    l_txt = (ln.raw_text(document) or "").strip()
                    if not l_txt:
                        continue
                    lines_out.append(
                        {
                            "box": _scale_bbox(ln.polygon),
                            "text": l_txt,
                        }
                    )
            elif provider_lines:
                for po in provider_lines:
                    l_txt = (po.raw_text or "").strip()
                    if not l_txt:
                        continue
                    lines_out.append(
                        {
                            "box": _scale_bbox(po.line.polygon),
                            "text": l_txt,
                        }
                    )

            # Determine page extraction source chip
            page_method = page_obj.text_extraction_method or "pdftext"
            if resolved_mode == "no_ocr":
                source_chip = "no_ocr"
            elif resolved_mode in ("vllm", "surya", "accurate"):
                source_chip = "surya"
            elif resolved_mode in ("fast", "indra"):
                if page_method == "surya":
                    source_chip = "indra"
                elif "surya" in block_methods:
                    source_chip = "hybrid"
                else:
                    source_chip = "text"
            else:
                if page_method == "surya":
                    source_chip = "surya"
                elif "surya" in block_methods:
                    source_chip = "hybrid"
                else:
                    source_chip = "text"

            render_ms = (time.perf_counter() - t_r0) * 1000.0
            total_ms = (time.perf_counter() - t_start) * 1000.0

            timings = {
                "layout_ms": round(layout_ms, 1),
                "ocr_ms": round(ocr_ms, 1),
                "postprocess_ms": round(postprocess_ms, 1),
                "render_ms": round(render_ms, 1),
                "total_ms": round(total_ms, 1),
            }

            return {
                "page": n + 1,
                "page_index": n,
                "w": disp_w,
                "h": disp_h,
                "img": img_value,
                "source": source_chip,
                "mode_used": resolved_mode,
                "blocks": blocks_out,
                "lines": lines_out,
                "markdown": markdown_str,
                "preview_html": preview_html,
                "html": clean_full_html,
                "chunks": page_chunks_list,
                "json": page_json_dict,
                "images_count": len(encoded_images),
                "timings": timings,
            }

    def download_zip(self, did: str) -> tuple[bytes, str]:
        with self.docs_lock:
            doc_info = self.docs.get(did)
        if doc_info is None:
            raise ValueError("文档不存在，请重新上传。")

        out_folder = doc_info["out_folder"]
        stem = doc_info["stem"]
        markdown_path = os.path.join(out_folder, f"{stem}.md")
        if not os.path.isfile(markdown_path):
            raise ValueError("暂无可下载的转换结果。")

        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(markdown_path, arcname=f"{stem}.md")
            images_folder = doc_info["images_folder"]
            image_names = []
            if os.path.isdir(images_folder):
                image_names = sorted(
                    name
                    for name in os.listdir(images_folder)
                    if os.path.isfile(os.path.join(images_folder, name))
                )
            for img_name in image_names:
                zf.write(
                    os.path.join(images_folder, img_name),
                    arcname=f"images/{img_name}",
                )
            if not image_names:
                zf.writestr("images/", b"")
        return archive.getvalue(), f"{stem}.zip"


def render_viewer_html() -> str:
    return PAGE.replace("__LOGO__", LOGO)


def make_handler(engine: ViewerEngine):
    """Standard library HTTP handler for running the viewer without FastAPI/uvicorn."""

    manager_ref: Dict[str, Any] = {}

    def get_task_manager():
        if "manager" not in manager_ref:
            from marker.scripts.web_tasks import TaskManager

            manager_ref["manager"] = TaskManager(engine)
            manager_ref["manager"].start()
        return manager_ref["manager"]

    def query_bool(params, name: str) -> bool:
        return str(params.get(name, "")).lower() in {"1", "true", "yes", "on"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for key, value in getattr(self, "_response_headers", {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send(
                    200,
                    render_viewer_html().encode("utf-8"),
                    "text/html; charset=utf-8",
                )
            elif parsed.path == "/info":
                self._send(200, json.dumps(engine.info(has_api_docs=False)).encode("utf-8"))
            elif parsed.path == "/api/tasks":
                self._send(
                    200,
                    json.dumps(
                        get_task_manager().list_tasks(), ensure_ascii=False
                    ).encode("utf-8"),
                )
            elif match := re.fullmatch(
                r"/api/tasks/([^/]+)/pages", parsed.path
            ):
                query = urllib.parse.parse_qs(parsed.query)
                page = int(query.get("page", ["1"])[0])
                page_size = int(query.get("page_size", ["10"])[0])
                try:
                    result = get_task_manager().page_window(
                        match.group(1), page, page_size
                    )
                    self._send(
                        200,
                        json.dumps(result, ensure_ascii=False).encode("utf-8"),
                    )
                except ValueError as exc:
                    self._send(
                        404,
                        json.dumps(
                            {"error": str(exc)}, ensure_ascii=False
                        ).encode("utf-8"),
                    )
            elif match := re.fullmatch(
                r"/api/tasks/([^/]+)/pages/(\d+)/image", parsed.path
            ):
                image_path = get_task_manager().page_image_path(
                    match.group(1), int(match.group(2))
                )
                if not os.path.isfile(image_path):
                    return self._send(
                        404,
                        json.dumps(
                            {"error": "页面图片不存在。"},
                            ensure_ascii=False,
                        ).encode("utf-8"),
                    )
                with open(image_path, "rb") as f:
                    self._send(200, f.read(), "image/jpeg")
            elif match := re.fullmatch(
                r"/api/tasks/([^/]+)/pages/(\d+)", parsed.path
            ):
                try:
                    result = get_task_manager().page_result(
                        match.group(1), int(match.group(2))
                    )
                    self._send(
                        200,
                        json.dumps(result, ensure_ascii=False).encode("utf-8"),
                    )
                except ValueError as exc:
                    self._send(
                        404,
                        json.dumps(
                            {"error": str(exc)}, ensure_ascii=False
                        ).encode("utf-8"),
                    )
            elif match := re.fullmatch(
                r"/api/tasks/([^/]+)/download", parsed.path
            ):
                try:
                    data, filename = get_task_manager().download_zip(
                        match.group(1)
                    )
                except ValueError as exc:
                    return self._send(
                        404,
                        json.dumps(
                            {"error": str(exc)}, ensure_ascii=False
                        ).encode("utf-8"),
                    )
                self._response_headers = {
                    "Content-Disposition": (
                        "attachment; filename*=UTF-8''"
                        + urllib.parse.quote(filename)
                    )
                }
                self._send(200, data, "application/zip")
                self._response_headers = {}
            elif match := re.fullmatch(r"/api/tasks/([^/]+)", parsed.path):
                try:
                    result = get_task_manager().get_task(match.group(1))
                    self._send(
                        200,
                        json.dumps(result, ensure_ascii=False).encode("utf-8"),
                    )
                except ValueError as exc:
                    self._send(
                        404,
                        json.dumps(
                            {"error": str(exc)}, ensure_ascii=False
                        ).encode("utf-8"),
                    )
            elif parsed.path == "/download":
                did = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
                try:
                    data, filename = engine.download_zip(did)
                except ValueError as exc:
                    return self._send(
                        400, json.dumps({"error": str(exc)}).encode("utf-8")
                    )
                self._response_headers = {
                    "Content-Disposition": (
                        "attachment; filename*=UTF-8''"
                        + urllib.parse.quote(filename)
                    )
                }
                self._send(200, data, "application/zip")
                self._response_headers = {}
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/api/tasks/reorder":
                    q = json.loads(body or b"{}")
                    res = get_task_manager().reorder_queued(
                        q.get("task_ids", [])
                    )
                elif match := re.fullmatch(
                    r"/api/tasks/([^/]+)/cancel", parsed.path
                ):
                    res = get_task_manager().cancel_task(match.group(1))
                elif parsed.path == "/api/tasks":
                    filename = urllib.parse.unquote(
                        self.headers.get("X-Filename", "document.pdf")
                    )
                    if len(body) > engine.max_upload_bytes:
                        return self._send(
                            413,
                            json.dumps(
                                {"error": "上传文件超过大小限制。"},
                                ensure_ascii=False,
                            ).encode("utf-8"),
                        )
                    query = urllib.parse.parse_qs(parsed.query)
                    options = {
                        "mode": query.get("mode", ["auto"])[0],
                        "dpi": int(query.get("dpi", ["300"])[0]),
                        "max_pages": int(query.get("max_pages", ["1000"])[0]),
                        "page_range": query.get("page_range", [""])[0],
                        "force_ocr": query_bool(query, "force_ocr"),
                        "use_llm": query_bool(query, "use_llm"),
                        "strip_existing_ocr": query_bool(
                            query, "strip_existing_ocr"
                        ),
                        "keep_headers_footers": query_bool(
                            query, "keep_headers_footers"
                        ),
                    }
                    res = get_task_manager().create_task(
                        body, filename, options
                    )
                elif match := re.fullmatch(
                    r"/api/tasks/([^/]+)/retry", parsed.path
                ):
                    res = get_task_manager().retry_task(match.group(1))
                elif self.path == "/upload":
                    fname = urllib.parse.unquote(
                        self.headers.get("X-Filename", "document.pdf")
                    )
                    res = engine.upload(body, filename=fname)
                elif self.path == "/page":
                    q = json.loads(body)
                    res = engine.page(q["id"], int(q["n"]), q.get("opts", {}))
                elif self.path == "/prepare":
                    q = json.loads(body)
                    res = engine.prepare(q["id"], q.get("pages", []))
                else:
                    return self._send(404, b"not found", "text/plain")
                self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:
                logger.warning(f"Viewer request error: {exc}")
                self._send(
                    400,
                    json.dumps(
                        {"error": str(exc)}, ensure_ascii=False
                    ).encode("utf-8"),
                )

        def do_DELETE(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/tasks":
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                try:
                    params = json.loads(body or b"{}")
                    result = get_task_manager().delete_tasks(
                        params.get("task_ids", [])
                    )
                    self._send(
                        200,
                        json.dumps(result, ensure_ascii=False).encode("utf-8"),
                    )
                except Exception as exc:
                    self._send(
                        409,
                        json.dumps(
                            {"error": str(exc)}, ensure_ascii=False
                        ).encode("utf-8"),
                    )
                return
            match = re.fullmatch(r"/api/tasks/([^/]+)", parsed.path)
            if not match:
                return self._send(404, b"not found", "text/plain")
            try:
                get_task_manager().delete_task(match.group(1))
                self._send(
                    200,
                    json.dumps(
                        {"success": True}, ensure_ascii=False
                    ).encode("utf-8"),
                )
            except Exception as exc:
                self._send(
                    409,
                    json.dumps(
                        {"error": str(exc)}, ensure_ascii=False
                    ).encode("utf-8"),
                )

        def do_PATCH(self):
            parsed = urllib.parse.urlparse(self.path)
            match = re.fullmatch(r"/api/tasks/([^/]+)", parsed.path)
            if not match:
                return self._send(404, b"not found", "text/plain")
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                options = json.loads(body or b"{}")
                result = get_task_manager().update_task_options(
                    match.group(1), options
                )
                self._send(
                    200,
                    json.dumps(result, ensure_ascii=False).encode("utf-8"),
                )
            except Exception as exc:
                self._send(
                    409,
                    json.dumps(
                        {"error": str(exc)}, ensure_ascii=False
                    ).encode("utf-8"),
                )

    return Handler


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Marker 文档转换器 · Datalab</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&family=Geist+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{
 --font-body:"Geist",ui-sans-serif,system-ui,sans-serif;--font-mono:"Geist Mono",ui-monospace,"SF Mono",Menlo,monospace;
 --page:oklch(98.5% .004 263);--surface:oklch(96.5% .006 263);--surface-2:oklch(94% .007 263);
 --rule:oklch(86% .008 263);--rule-strong:oklch(78% .01 263);
 --ink:oklch(18% .012 263);--ink-2:oklch(36% .012 263);--ink-3:oklch(48% .014 263);--ink-4:oklch(70% .014 263);
 --accent:oklch(38% .24 263);--accent-soft:oklch(96% .04 263);--accent-strong:oklch(30% .26 263);--accent-ink:oklch(99% 0 0);
 --ok:oklch(58% .15 145);--warn:oklch(72% .16 75);--err:oklch(56% .2 25);--focus:oklch(38% .24 263 / .35);
 --hairline:1px;--ease:cubic-bezier(.25,1,.5,1)}
@media (min-resolution:2dppx){:root{--hairline:.5px}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:14px/1.5 var(--font-body);-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.mono{font-family:var(--font-mono)}
.label{font:500 10.5px/1 var(--font-mono);letter-spacing:.08em;text-transform:uppercase;color:var(--ink-3)}
/* top bar */
.top{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:14px;height:56px;padding:0 24px;background:color-mix(in oklch,var(--page) 88%,transparent);backdrop-filter:blur(8px);border-bottom:var(--hairline) solid var(--rule)}
.brand{display:flex;align-items:center;gap:10px;font-weight:600;letter-spacing:-.01em}
.mark{width:30px;height:30px;margin:0 -4px}
.brand .sep{color:var(--ink-4);font-weight:400}.brand .prod{font-weight:500}
.ver{font:11px var(--font-mono);color:var(--ink-3);border:var(--hairline) solid var(--rule);border-radius:999px;padding:2px 8px}
.top .sp{flex:1}.top nav{display:flex;align-items:center;gap:18px;font-size:13px}.top nav a{color:var(--ink-2)}
.cta{background:var(--accent);color:var(--accent-ink)!important;padding:7px 12px;border-radius:6px;font-weight:500}.cta:hover{background:var(--accent-strong);text-decoration:none}
/* layout */
.wrap{display:grid;grid-template-columns:316px minmax(0,1fr);min-height:calc(100vh - 56px)}
aside{border-right:var(--hairline) solid var(--rule);padding:20px;display:flex;flex-direction:column;gap:20px;position:sticky;top:56px;height:calc(100vh - 56px);overflow:auto;background:var(--page)}
main{padding:24px;display:flex;flex-direction:column;gap:24px;min-width:0}
@media(max-width:920px){.wrap{grid-template-columns:1fr}aside{position:static;height:auto;border-right:0;border-bottom:var(--hairline) solid var(--rule)}}
/* drop zone */
#drop{border:1px dashed var(--rule-strong);border-radius:10px;padding:18px 14px;text-align:center;cursor:pointer;background:var(--surface);transition:border-color var(--ease) .12s,background .12s}
#drop:hover,#drop.over{border-color:var(--accent);background:var(--accent-soft)}
#drop.busy{opacity:.65;cursor:wait}
#drop b{display:block;font-weight:500;margin-bottom:2px}#drop span{color:var(--ink-3);font-size:12px}
#fname{margin-top:8px;font:12px var(--font-mono);color:var(--ink-2);word-break:break-all}
#batch-status{margin-top:4px;font-size:11.5px;color:var(--ink-3);line-height:1.4;word-break:break-word}
#batch-status.err{color:var(--err)}
#batch-status:empty{display:none}
/* controls */
.group{display:flex;flex-direction:column;gap:10px}
.seg{display:grid;grid-template-columns:repeat(5,1fr);border:var(--hairline) solid var(--rule-strong);border-radius:7px;overflow:hidden}
.seg button{border:0;background:transparent;padding:7px 2px;font:500 11.5px var(--font-body);color:var(--ink-2);cursor:pointer;white-space:nowrap}
.seg button+button{border-left:var(--hairline) solid var(--rule)}.seg button.on{background:var(--ink);color:var(--page)}
.hint{font-size:12px;color:var(--ink-3);line-height:1.4}
.sw{display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:13px;color:var(--ink-2);cursor:pointer;user-select:none}
.sw input{appearance:none;width:30px;height:18px;border-radius:999px;background:var(--rule-strong);position:relative;cursor:pointer;transition:background .15s;flex:none}
.sw input::after{content:"";position:absolute;top:2px;left:2px;width:14px;height:14px;border-radius:50%;background:#fff;transition:transform .15s var(--ease)}
.sw input:checked{background:var(--accent)}.sw input:checked::after{transform:translateX(12px)}
.sw input:focus-visible{outline:3px solid var(--focus)}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.field{display:flex;flex-direction:column;gap:5px}.field select,.field input{font:13px var(--font-body);padding:6px 8px;border:var(--hairline) solid var(--rule-strong);border-radius:6px;background:#fff;color:var(--ink);width:100%}
.btn{border:0;background:var(--accent);color:var(--accent-ink);font:500 13px var(--font-body);padding:9px 12px;border-radius:7px;cursor:pointer;text-align:center}
.btn:hover{background:var(--accent-strong)}.btn:disabled{background:var(--rule-strong);cursor:default}
.btn-sec{border:var(--hairline) solid var(--rule-strong);background:#fff;color:var(--ink-2);font:500 12px var(--font-body);padding:6px 10px;border-radius:6px;cursor:pointer}
.btn-sec:hover{background:var(--surface)}.btn-sec:disabled{opacity:.45;cursor:default}
.dot{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:0}
#stats{font:12px/1.7 var(--font-mono);color:var(--ink-2)}#stats b{color:var(--ink);font-weight:500}
#status{font:500 12px var(--font-mono);color:var(--ink-2);min-height:18px;font-variant-numeric:tabular-nums}
/* progress banner */
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes shimmer{0%{background-position:200% 0}100%{background-position:-200% 0}}
.pbanner{position:sticky;top:68px;z-index:4;background:#fff;border:1.5px solid var(--accent);border-radius:12px;padding:14px 18px;box-shadow:0 6px 20px oklch(18% .012 263 / .10);display:flex;flex-direction:column;gap:10px;transition:border-color .2s,background .2s}
.pbanner[hidden]{display:none!important}
.pbanner.done{border-color:var(--ok);background:oklch(98.5% .015 145)}
.pbanner.err{border-color:var(--err);background:oklch(98% .02 25)}
.prow{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.spin{width:18px;height:18px;border:2.5px solid var(--accent-soft);border-top-color:var(--accent);border-radius:50%;animation:spin .85s linear infinite;flex:none;will-change:transform}
.pbanner.done .spin,.pbanner.err .spin{display:none}
.pbadge{display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:50%;font:700 12px var(--font-mono);color:#fff;flex:none}
.pbanner.done .pbadge{background:var(--ok)}
.pbanner.err .pbadge{background:var(--err)}
.ptitle{font:600 14px var(--font-body);color:var(--ink)}
.pbanner.err .ptitle{color:var(--err)}
.psub{font:500 12.5px var(--font-mono);color:var(--ink-2);margin-left:auto;font-variant-numeric:tabular-nums}
.ptrack{height:8px;border-radius:999px;background:var(--surface-2);overflow:hidden;position:relative}
.pfill{height:100%;border-radius:999px;background:var(--accent);transition:width .25s var(--ease)}
.pfill.indet{width:100%!important;background:linear-gradient(90deg,var(--accent-soft) 0%,var(--accent) 50%,var(--accent-soft) 100%);background-size:200% 100%;animation:shimmer 1.4s ease-in-out infinite}
.pbanner.done .pfill{background:var(--ok)}
.pbanner.err .pfill{background:var(--err)}
.inflight{border:1.5px dashed var(--accent);border-radius:12px;padding:36px 24px;text-align:center;background:color-mix(in oklch,var(--accent-soft) 45%,#fff);color:var(--ink-2);display:flex;flex-direction:column;align-items:center;gap:10px}
.inflight b{font-size:15px;color:var(--ink)}
.callout{border:var(--hairline) solid var(--rule);border-radius:10px;padding:12px;background:var(--surface);font-size:12.5px;color:var(--ink-2)}
/* empty state */
.empty{border:1px dashed var(--rule-strong);border-radius:14px;padding:64px 24px;text-align:center;color:var(--ink-3)}
.empty h2{font-weight:500;color:var(--ink);letter-spacing:-.015em;margin:0 0 6px;font-size:22px}
/* page card */
.card{background:#fff;border:var(--hairline) solid var(--rule);border-radius:12px;overflow:hidden}
.ch{display:flex;align-items:center;flex-wrap:wrap;gap:10px 14px;padding:12px 16px;border-bottom:var(--hairline) solid var(--rule)}
.ch h3{margin:0;font-size:15px;font-weight:600;letter-spacing:-.01em}
.chip{font:500 10.5px/1 var(--font-mono);letter-spacing:.06em;text-transform:uppercase;padding:5px 7px;border-radius:5px;background:var(--surface-2);color:var(--ink-2)}
.chip.text,.chip.no_ocr{background:oklch(95% .04 145);color:oklch(38% .12 145)}
.chip.indra{background:oklch(95% .04 200);color:oklch(38% .12 200)}
.chip.surya{background:var(--accent-soft);color:var(--accent)}
.chip.hybrid{background:oklch(95% .05 75);color:oklch(42% .12 75)}
.chip.error{background:oklch(95% .05 25);color:var(--err)}
.meta{font:12px var(--font-mono);color:var(--ink-3)}.ch .sp{flex:1}
.tbar{display:flex;height:6px;border-radius:3px;overflow:hidden;background:var(--surface-2);width:170px}.tbar i{display:block;height:100%}
.body{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr);min-height:440px;align-items:start}
@media(max-width:1200px){.body{grid-template-columns:1fr}.pane{flex:1 1 auto;max-height:70vh}}
.pageview{padding:16px;background:var(--surface);border-right:var(--hairline) solid var(--rule)}
svg.pg{width:100%;height:auto;display:block;background:#fff;box-shadow:0 1px 2px oklch(18% .012 263 / .08),0 0 0 var(--hairline) var(--rule)}
.right{display:flex;flex-direction:column;min-width:0;min-height:0;overflow:hidden}
.tabs{display:flex;align-items:center;gap:2px;padding:8px 12px 0;border-bottom:var(--hairline) solid var(--rule);overflow-x:auto}
.tabs button{border:0;background:transparent;padding:8px 10px;font:500 12.5px var(--font-body);color:var(--ink-3);cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px;white-space:nowrap}
.tabs button.on{color:var(--ink);border-bottom-color:var(--accent)}
.tabs .sp{flex:1}
.tabs .copy-btn{font:500 11px var(--font-mono);padding:4px 8px;margin-bottom:4px;border:var(--hairline) solid var(--rule);border-radius:5px;background:var(--surface);color:var(--ink-2)}
.tabs .copy-btn:hover{background:var(--surface-2)}
.pane{flex:1 1 0;min-height:0;overflow:auto;padding:14px 16px}
.pane.src{white-space:pre-wrap;font:12.5px/1.6 var(--font-mono);color:var(--ink-2)}
.preview{font-size:14px;line-height:1.6}
.preview h1,.preview h2,.preview h3,.preview h4{letter-spacing:-.015em;line-height:1.25;margin:1em 0 .4em}
.preview h1{font-size:20px}.preview h2{font-size:17px}.preview h3{font-size:15px}
.preview p{margin:.5em 0}.preview ul,.preview ol{padding-left:1.4em}
.preview table{border-collapse:collapse;margin:10px 0;font-size:12.5px;width:auto;max-width:100%}
.preview td,.preview th{border:var(--hairline) solid var(--rule-strong);padding:4px 7px;vertical-align:top}.preview th{background:var(--surface)}
.preview math{font:12.5px var(--font-mono);background:var(--accent-soft);color:var(--accent-strong);padding:1px 5px;border-radius:4px}
.preview math[display="block"]{display:block;padding:8px 10px;margin:8px 0;overflow-x:auto}
.preview pre{background:var(--surface);padding:10px 12px;border-radius:6px;overflow-x:auto;font:12px/1.5 var(--font-mono)}
.preview code{font:12px var(--font-mono);background:var(--surface);padding:1px 4px;border-radius:4px}
.preview img{max-width:100%;height:auto;border-radius:6px;border:var(--hairline) solid var(--rule);margin:6px 0}
.ln-row,.bk-row{display:flex;align-items:baseline;gap:10px;padding:4px 6px;border-radius:5px;font-size:13px;cursor:default}
.ln-row:hover,.ln-row.on,.bk-row:hover,.bk-row.on{background:var(--accent-soft)}
.ln-row .k,.bk-row .k{font:11px var(--font-mono);color:var(--ink-4);min-width:26px;text-align:right}
.ln-row .t,.bk-row .t{flex:1;min-width:0;word-break:break-word}
.bk-row .btag{font:500 10.5px var(--font-mono);padding:2px 6px;border-radius:4px;background:var(--surface-2);color:var(--ink-2);white-space:nowrap}
.bk-row.ignored{opacity:.55}
/* overlays */
rect.ln{fill:transparent;stroke:oklch(55% .15 263);stroke-width:1;vector-effect:non-scaling-stroke;opacity:.5}
rect.ln.on{fill:oklch(55% .2 263 / .18);stroke-width:2.5;opacity:1}
rect.bk{fill:transparent;stroke-width:2;vector-effect:non-scaling-stroke;cursor:pointer}
rect.bk.on{fill:oklch(55% .2 263 / .12);stroke-width:3.5}
text.bl{font-family:var(--font-mono);font-weight:600;paint-order:stroke;stroke:#fff;pointer-events:none}
path.ord{fill:none;stroke:oklch(60% .2 30);stroke-width:1.5;vector-effect:non-scaling-stroke;opacity:.82;pointer-events:none}
circle.on-n{fill:oklch(60% .2 30);pointer-events:none}
text.n{font-family:var(--font-mono);font-weight:600;fill:#fff;text-anchor:middle;dominant-baseline:central;pointer-events:none}
.hide-lines rect.ln,.hide-blocks rect.bk,.hide-blocks text.bl,.hide-labels text.bl,.hide-order .ord,.hide-order circle.on-n,.hide-order text.n{display:none}
footer{padding:18px 24px;border-top:var(--hairline) solid var(--rule);display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px;font-size:12px;color:var(--ink-3)}
.history{display:flex;flex-direction:column;gap:6px;max-height:240px;overflow:auto}
.hist-item{border:var(--hairline) solid var(--rule);background:#fff;border-radius:7px;padding:8px 9px;text-align:left;cursor:pointer;font:12px var(--font-body);color:var(--ink-2);display:flex;align-items:flex-start;gap:8px}
.hist-item:hover{background:var(--surface)}
.hist-item.active{border-color:var(--accent);background:var(--accent-soft)}
.hist-item.selected{box-shadow:inset 2px 0 0 var(--accent)}
.hist-item[draggable="true"]{cursor:grab}
.hist-item.dragging{opacity:.4}
.hist-item.drop-target{border-color:var(--accent);background:var(--accent-soft)}
.hist-check{width:14px;height:14px;margin:2px 0 0;accent-color:var(--accent);flex:none;cursor:pointer}
.hist-check:disabled{cursor:not-allowed;opacity:.35}
.hist-main{border:0;background:transparent;padding:0;font:inherit;color:inherit;text-align:left;cursor:pointer;flex:1;min-width:0}
.history-tools{display:flex;align-items:center;justify-content:space-between;gap:8px}
.hist-all{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--ink-2);cursor:pointer;user-select:none}
.hist-all input{width:14px;height:14px;margin:0;accent-color:var(--accent)}
#delete-selected{padding:5px 9px}
.hist-name{display:block;font-weight:600;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hist-meta{display:block;margin-top:3px;font:11px var(--font-mono);color:var(--ink-3)}
.pager{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.pager .sp{flex:1}
.task-actions{display:flex;gap:8px;flex-wrap:wrap}
.btn-sec.danger{color:var(--err);border-color:var(--err)}
</style></head><body>
<div class="top">
 <div class="brand"><img class="mark" src="data:image/png;base64,__LOGO__" alt="Datalab">Datalab<span class="sep">/</span><span class="prod">Marker</span></div>
 <span class="ver" id="ver"></span><span class="ver" id="dev" hidden></span>
 <div class="sp"></div>
 <nav><a href="/docs" id="apidocs" target="_blank" rel="noopener" hidden>API 文档</a><a href="https://github.com/datalab-to/marker" target="_blank" rel="noopener">GitHub</a><a href="https://documentation.datalab.to" target="_blank" rel="noopener">文档</a><a class="cta" href="https://www.datalab.to/?utm_source=marker-viewer" target="_blank" rel="noopener">试用 Datalab Chandra</a></nav>
</div>
<div class="wrap">
<aside>
 <div>
  <div id="drop"><b>拖放 PDF、图片或文档</b><span>支持批量添加 · PDF、PNG、JPG、DOCX、PPTX、XLSX、HTML、EPUB</span><input id="file" type="file" accept=".pdf,.png,.jpg,.jpeg,.gif,.webp,.tiff,.tif,.bmp,.pptx,.docx,.xlsx,.html,.htm,.epub" multiple hidden></div>
  <div id="fname"></div>
  <div id="batch-status" role="status"></div>
 </div>
 <div class="group"><div class="label">历史记录</div>
  <div class="history-tools">
   <label class="hist-all"><input type="checkbox" id="select-all-tasks">全选</label>
   <button class="btn-sec danger" id="delete-selected" disabled>批量删除</button>
  </div>
  <div class="hint">排队中的任务可拖动调整顺序；转换中的任务完成或手动终止后才可勾选</div>
  <div id="history" class="history"><div class="hint">暂无转换记录</div></div>
 </div>
 <div class="group"><div class="label">转换模式</div>
  <div class="seg" id="mode">
   <button data-v="auto">自动</button>
   <button data-v="no_ocr">无 OCR</button>
   <button data-v="fast">快速</button>
   <button data-v="balanced">均衡</button>
   <button data-v="vllm">vLLM</button>
  </div>
  <div class="hint" id="modehint"></div>
 </div>
 <div class="group"><div class="label">处理选项</div>
  <label class="sw">强制 OCR<input type="checkbox" id="force_ocr"></label>
  <label class="sw">使用 LLM（混合）<input type="checkbox" id="use_llm"></label>
  <label class="sw">清除已有 OCR<input type="checkbox" id="strip_ocr"></label>
  <label class="sw">保留页眉页脚<input type="checkbox" id="furniture"></label>
  <div class="row2">
   <div class="field"><span class="label">DPI</span><select id="dpi"><option>150</option><option>200</option><option selected>300</option></select></div>
   <div class="field"><span class="label">最大页数</span><input id="maxp" type="number" min="1" value="1000"></div>
  </div>
  <div class="field"><span class="label">页码范围（从 0 开始）</span><input id="prange" type="text" placeholder="全部（或例如 0,2-5）"></div>
  <div class="hint">上传后按当前设置加入队列；排队中的任务可修改后保存。</div>
  <button class="btn" id="save-options" hidden>保存任务参数</button>
  <button class="btn" id="rerun" hidden>重试当前任务</button>
 </div>
 <div class="group"><div class="label">显示</div>
  <label class="sw">版面区块<input type="checkbox" class="disp" data-c="blocks" checked></label>
  <label class="sw">区块标签<input type="checkbox" class="disp" data-c="labels" checked></label>
  <label class="sw">阅读顺序<input type="checkbox" class="disp" data-c="order" checked></label>
  <label class="sw">文本行<input type="checkbox" class="disp" data-c="lines"></label>
  <div id="legend" class="hint"></div>
 </div>
 <div class="group"><div class="label">状态</div>
  <div id="status"></div>
  <div id="stats"></div>
  <div class="task-actions">
   <button class="btn-sec danger" id="delete-task" hidden>删除任务</button>
  </div>
  <button class="btn-sec" id="dl-md" hidden>下载 Markdown（.zip）</button>
 </div>
 <div class="callout">需要更高精度的手写、复杂表单和 VLM 解析？可使用 <a href="https://www.datalab.to/?utm_source=marker-viewer" target="_blank" rel="noopener">Datalab Chandra</a>。</div>
</aside>
<main>
 <div class="pbanner" id="pbanner" hidden>
  <div class="prow">
   <div class="spin" id="pspin"></div>
   <div class="pbadge" id="pbadge" hidden>✓</div>
   <div class="ptitle" id="ptitle">正在转换文档…</div>
   <div class="psub" id="psub">0 / 0 页</div>
   <button class="btn-sec danger" id="banner-cancel" hidden>终止任务</button>
   <button class="btn-sec" id="pbanner-dl" hidden>下载 .zip</button>
  </div>
  <div class="ptrack"><div class="pfill indet" id="pfill" style="width:0%"></div></div>
 </div>
 <div class="pager" id="pager" hidden>
  <button class="btn-sec" id="prev-page">上一页</button>
  <span id="page-info" class="mono"></span>
  <button class="btn-sec" id="next-page">下一页</button>
  <span class="sp"></span>
  <span id="page-summary" class="hint"></span>
 </div>
 <div id="out" style="display:flex;flex-direction:column;gap:24px"><div class="empty"><h2>转换文档</h2>拖放 PDF、图片或 Office 文档。转换结果会按页分页展示，历史任务可随时恢复。</div></div>
</main>
</div>
<footer><span>Marker · <a href="https://www.datalab.to" target="_blank" rel="noopener">Datalab</a> 高速文档转换</span><span class="mono">本地运行：文件不会离开这台机器。</span></footer>
<script>
const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'})[c]);
const BLOCK={
 "Text":"oklch(55% .02 263)",
 "TextInlineMath":"oklch(48% .16 250)",
 "SectionHeader":"oklch(45% .22 263)",
 "ListItem":"oklch(58% .15 145)",
 "Table":"oklch(55% .18 320)",
 "Form":"oklch(50% .16 25)",
 "TableOfContents":"oklch(55% .12 180)",
 "Equation":"oklch(52% .22 300)",
 "Picture":"oklch(60% .15 160)",
 "Figure":"oklch(60% .15 160)",
 "Diagram":"oklch(60% .15 160)",
 "Caption":"oklch(62% .14 200)",
 "Footnote":"oklch(60% .12 60)",
 "Code":"oklch(48% .18 230)",
 "Blockquote":"oklch(55% .1 230)",
 "PageHeader":"oklch(68% .03 263)",
 "PageFooter":"oklch(68% .03 263)"
};
const BLOCK_NAMES={
 "Text":"文本","TextInlineMath":"行内公式文本","SectionHeader":"章节标题",
 "ListItem":"列表项","Table":"表格","Form":"表单","TableOfContents":"目录",
 "Equation":"公式","Picture":"图片","Figure":"插图","Diagram":"图表",
 "Caption":"图注","Footnote":"脚注","Code":"代码","Blockquote":"引用",
 "PageHeader":"页眉","PageFooter":"页脚"
};
const blockName=label=>BLOCK_NAMES[label]||label;
const MODE_NAMES={auto:"自动",no_ocr:"无 OCR",fast:"快速",balanced:"均衡",vllm:"vLLM",surya:"Surya",accurate:"高精度",indra:"Indra"};
const SOURCE_NAMES={pdftext:"文本层",surya:"Surya VLM",indra:"Indra"};
const LEGEND_ITEMS=[
 ["文本","oklch(55% .02 263)"],
 ["章节标题","oklch(45% .22 263)"],
 ["列表项","oklch(58% .15 145)"],
 ["表格","oklch(55% .18 320)"],
 ["公式","oklch(52% .22 300)"],
 ["图片/插图","oklch(60% .15 160)"],
 ["图注/脚注","oklch(62% .14 200)"],
 ["页眉/页脚","oklch(68% .03 263)"]
];
const STAGES=[
 ["layout_ms","版面","oklch(45% .22 263)"],
 ["ocr_ms","OCR","oklch(58% .15 145)"],
 ["postprocess_ms","后处理","oklch(68% .15 75)"],
 ["render_ms","渲染","oklch(55% .18 320)"]
];
const HINT={
 auto:"按设备自动选择：CUDA GPU 使用均衡模式，CPU / Apple Silicon 使用快速模式。",
 no_ocr:"仅使用 PDF 文本层和 CPU 上的 Indra ONNX 版面分析，不调用 OCR。",
 fast:"在 CPU 上运行 Indra ONNX 版面分析、阅读顺序和 OCR，速度较快。",
 balanced:"混合模式：干净文本页由 CPU 处理，表格、公式、中文和扫描页交给 Surya VLM。",
 vllm:"每页都执行完整的 Surya 2.5 VLM OCR，准确率优先。"
};
let mode="auto",activeTask=null,historyTasks=[],stats=[],pollTimer=null,pollSeq=0;
let currentPage=1,pageSize=10,windowSeq=0;
let currentWindowIndices=[],renderedCompleted=new Set();
let draggingTaskId=null,isDragging=false,justDragged=false;
let selectedTaskIds=new Set(),uploading=false;
function syncRightHeight(card){
 const page=card.querySelector('.pageview'),right=card.querySelector('.right');
 if(!page||!right)return;
 if(window.matchMedia('(max-width:1200px)').matches){right.style.height='';return}
 right.style.height=Math.round(page.getBoundingClientRect().height)+'px';
}
const cardSizeObserver=('ResizeObserver' in window)?new ResizeObserver(entries=>{
 for(const entry of entries){const card=entry.target.closest('.card');if(card)syncRightHeight(card)}
}):null;
function observeCardSize(card){
 const page=card.querySelector('.pageview');
 if(!page)return;
 if(cardSizeObserver)cardSizeObserver.observe(page);
 syncRightHeight(card);
 requestAnimationFrame(()=>syncRightHeight(card));
}
window.addEventListener('resize',()=>$$('.card').forEach(syncRightHeight));
function setMode(v){mode=v;$$('#mode button').forEach(b=>b.classList.toggle('on',b.dataset.v===v));$('#modehint').textContent=HINT[v]||''}
$$('#mode button').forEach(b=>b.onclick=()=>setMode(b.dataset.v));
$('#legend').innerHTML=LEGEND_ITEMS.map(([k,c])=>`<span style="white-space:nowrap;margin-right:8px"><span class="dot" style="background:${c}"></span>${k}</span>`).join(' ');
function applyDisplay(){const o=$('#out');$$('.disp').forEach(i=>o.classList.toggle('hide-'+i.dataset.c,!i.checked))}
$$('.disp').forEach(i=>i.onchange=applyDisplay);applyDisplay();

const drop=$('#drop'),file=$('#file');
drop.onclick=()=>{if(!uploading)file.click()};
file.onchange=()=>{const files=[...file.files];file.value='';if(files.length)startFiles(files)};
drop.ondragover=e=>{e.preventDefault();drop.classList.add('over')};drop.ondragleave=()=>drop.classList.remove('over');
drop.ondrop=e=>{
 e.preventDefault();drop.classList.remove('over');
 const files=[...(e.dataTransfer&&e.dataTransfer.files||[])];
 if(files.length)startFiles(files);
};
$('#rerun').onclick=retryActiveTask;
function dlMarkdown(){
 if(!activeTask)return;
 const a=document.createElement('a');
 a.href='/api/tasks/'+encodeURIComponent(activeTask.id)+'/download';
 a.download=(activeTask.task_name||'document')+'.zip';
 document.body.appendChild(a);a.click();a.remove();
}
$('#dl-md').onclick=dlMarkdown;
$('#pbanner-dl').onclick=dlMarkdown;

function setBanner(state,title,sub,pct,indet){
 const b=$('#pbanner'),f=$('#pfill'),bd=$('#pbadge');
 b.hidden=false;
 b.classList.toggle('done',state==='done');
 b.classList.toggle('err',state==='err');
 bd.hidden=state==='run';
 bd.textContent=state==='err'?'!':'✓';
 $('#ptitle').textContent=title;
 $('#psub').textContent=sub||'';
 f.classList.toggle('indet',!!indet);
 f.style.width=Math.max(0,Math.min(100,pct||0))+'%';
 $('#pbanner-dl').hidden=!(activeTask&&activeTask.completed_count>0);
 $('#status').textContent=title+(sub?' ('+sub+')':'');
}

fetch('/info').then(r=>r.json()).then(i=>{
 $('#ver').textContent='v'+(i.version||'2.1.0');
 if(i.device){$('#dev').textContent=String(i.device).toUpperCase();$('#dev').hidden=false;}
 if(i.api_docs)$('#apidocs').hidden=false;
 const d=i.defaults||{};
 setMode(d.mode||'auto');
 $('#force_ocr').checked=!!d.force_ocr;
 $('#use_llm').checked=!!d.use_llm;
 $('#strip_ocr').checked=!!d.strip_existing_ocr;
 $('#furniture').checked=!!d.keep_headers_footers;
 if(d.dpi)$('#dpi').value=String(Math.round(d.dpi));
 if(d.max_pages)$('#maxp').value=d.max_pages;
}).catch(()=>setMode('auto')).finally(()=>loadHistory(true));
setMode('auto');

function setBatchStatus(text,isError=false){
 const el=$('#batch-status');
 el.textContent=text||'';
 el.classList.toggle('err',!!isError);
}
function errorMessage(err){
 return err&&err.message?err.message:String(err);
}
async function startFiles(files){
 if(uploading)return;
 const batch=[...files];
 if(!batch.length)return;
 uploading=true;drop.classList.add('busy');file.disabled=true;
 setBatchStatus(`正在添加 ${batch.length} 个文件…`);
 const o=opts();
 const q=new URLSearchParams({
  mode:o.mode,
  dpi:String(o.dpi),
  max_pages:String(Math.max(1,+$('#maxp').value||1000)),
  page_range:$('#prange').value||'',
  force_ocr:String(o.force_ocr),
  use_llm:String(o.use_llm),
  strip_existing_ocr:String(o.strip_existing_ocr),
  keep_headers_footers:String(o.keep_headers_footers)
 });
 const totalBytes=Math.max(1,batch.reduce((sum,f)=>sum+(f.size||0),0));
 let uploadedBytes=0;
 const added=[],failed=[];
 try{
  for(let i=0;i<batch.length;i++){
   const f=batch[i],pct=Math.round(uploadedBytes*100/totalBytes);
   $('#fname').textContent=batch.length>1?`${i+1} / ${batch.length} · ${f.name}`:`${f.name} · ${(f.size/1024).toFixed(0)} KB`;
   setBanner('run',batch.length>1?`正在上传 ${i+1} / ${batch.length}：${f.name}`:`正在上传 ${f.name}…`,`${(f.size/1024).toFixed(0)} KB`,pct,batch.length===1);
   try{
    const r=await fetch('/api/tasks?'+q.toString(),{method:'POST',headers:{'X-Filename':encodeURIComponent(f.name)},body:await f.arrayBuffer()});
    const u=await r.json();
    if(!r.ok||u.error||u.detail)throw new Error(u.error||u.detail||r.statusText);
    added.push(u);
   }catch(err){
    failed.push({name:f.name,error:errorMessage(err)});
   }
   uploadedBytes+=f.size||0;
  }
  if(added.length){
   await loadHistory();
   await selectTask(added[0].id,1);
   if(batch.length>1)$('#fname').textContent=`已添加 ${added.length} 个任务 · ${added[0].task_name}`;
  }else if(activeTask){
   updateTaskBanner(activeTask);
  }
  if(failed.length){
   const details=failed.slice(0,3).map(item=>`${item.name}（${item.error}）`).join('；');
   setBatchStatus(`成功 ${added.length} 个，失败 ${failed.length} 个：${details}${failed.length>3?'；…':''}`,true);
   if(!added.length&&!activeTask)setBanner('err','文件添加失败',details,0,false);
  }else if(batch.length>1){
   setBatchStatus(`已添加 ${added.length} 个任务`);
  }else{
   setBatchStatus('');
  }
 }finally{
  uploading=false;drop.classList.remove('busy');file.disabled=false;
 }
}

function opts(){
 return{
  mode,
  force_ocr:$('#force_ocr').checked,
  use_llm:$('#use_llm').checked,
  strip_existing_ocr:$('#strip_ocr').checked,
  keep_headers_footers:$('#furniture').checked,
  dpi:+$('#dpi').value
 };
}

function stopPolling(){pollSeq++;if(pollTimer){clearInterval(pollTimer);pollTimer=null;}}
function statusLabel(task){
 if(task.status==='running')return '转换中';
 if(task.status==='queued')return task.queue_position?`排队中（第 ${task.queue_position} 位）`:'排队中';
 if(task.status==='cancelling')return '正在终止';
 if(task.status==='cancelled')return '已取消';
 if(task.status==='completed')return '已完成';
 if(task.status==='failed')return '失败';
 return task.status||'未知';
}
function isTaskSelectable(task){
 return !['running','cancelling'].includes(task.status);
}
function fmtDuration(seconds){
 if(seconds==null||!Number.isFinite(seconds)||seconds<0)return '—';
 if(seconds<60)return `${seconds.toFixed(1)} 秒`;
 if(seconds>=3600){
  const hours=Math.floor(seconds/3600),minutes=Math.round((seconds%3600)/60);
  return `${hours} 小时 ${minutes} 分`;
 }
 const minutes=Math.floor(seconds/60),rest=Math.round(seconds%60);
 return `${minutes} 分 ${rest} 秒`;
}
function elapsedLabel(task){
 return task.started_at?fmtDuration(task.elapsed_seconds):'—';
}
function etaLabel(task){
 if(task.status!=='running'||!task.completed_count||!task.elapsed_seconds)return null;
 const remaining=Math.max(0,(task.total_selected||0)-task.completed_count);
 if(remaining===0)return '0.0 秒';
 return fmtDuration(task.elapsed_seconds/task.completed_count*remaining);
}
async function apiJson(url,options){
 const r=await fetch(url,options);
 const d=await r.json().catch(()=>({}));
 if(!r.ok||d.error||d.detail)throw new Error(d.error||d.detail||r.statusText);
 return d;
}
function updateTaskBanner(task){
 const total=Math.max(1,task.total_selected||0),done=task.completed_count||0;
 const pct=Math.round(done*100/total);
 const elapsed=elapsedLabel(task);
 const eta=etaLabel(task);
 if(task.status==='completed')setBanner('done',`已完成：${task.task_name}`,`${done} / ${total} 页 · 总耗时 ${elapsed}`,100,false);
 else if(task.status==='failed')setBanner('err',`转换失败：${task.task_name}`,`${done} / ${total} 页 · 耗时 ${elapsed}`,pct,false);
 else if(task.status==='cancelled')setBanner('err',`已取消：${task.task_name}`,`${done} / ${total} 页 · 耗时 ${elapsed}`,pct,false);
 else if(task.status==='cancelling')setBanner('run',`正在终止：${task.task_name}`,`${done} / ${total} 页 · 已用 ${elapsed}`,pct,false);
 else if(task.status==='queued')setBanner('run',`排队中：${task.task_name}`,`${statusLabel(task)} · ${done} / ${total} 页`,pct,true);
 else setBanner('run',`正在转换：${task.task_name}`,`${done} / ${total} 页 · 已用 ${elapsed} · 预计还需 ${eta||'估算中'}`,pct,false);
 $('#rerun').hidden=!['failed','cancelled'].includes(task.status);
 $('#save-options').hidden=!(task.status==='queued'&&done===0);
 $('#banner-cancel').hidden=!['queued','running','cancelling'].includes(task.status);
 $('#banner-cancel').disabled=task.status==='cancelling';
 $('#banner-cancel').textContent=task.status==='cancelling'?'正在终止…':'终止任务';
 $('#delete-task').hidden=['running','cancelling'].includes(task.status);
 $('#dl-md').hidden=done<=0;
}
async function loadHistory(autoSelect=false){
 try{
  historyTasks=await apiJson('/api/tasks');
  renderHistory();
  if(autoSelect&&!activeTask){
   const stored=localStorage.getItem('marker_active_task');
   const target=historyTasks.find(t=>t.id===stored)
    ||historyTasks.find(t=>t.status==='running'||t.status==='queued')
    ||historyTasks[0];
   if(target)await selectTask(target.id,1);
  }
 }catch(err){
  if(!historyTasks.length)$('#history').innerHTML='<div class="hint">历史记录加载失败</div>';
 }
}
function renderHistory(){
 const el=$('#history');
 if(!historyTasks.length){
  selectedTaskIds.clear();
  el.innerHTML='<div class="hint">暂无转换记录</div>';
  updateSelectionUI();
  return;
 }
 const scrollTop=el.scrollTop;
 el.innerHTML=historyTasks.map(t=>{
  const selected=selectedTaskIds.has(t.id),selectable=isTaskSelectable(t);
  return `<div class="hist-item ${activeTask&&activeTask.id===t.id?'active':''} ${selected?'selected':''}" data-id="${esc(t.id)}" data-status="${esc(t.status)}" draggable="${t.status==='queued'?'true':'false'}">
   <input class="hist-check" type="checkbox" data-id="${esc(t.id)}" aria-label="选择 ${esc(t.task_name)}" ${selected?'checked':''} ${selectable?'':'disabled'}>
   <button type="button" class="hist-main"><span class="hist-name">${esc(t.task_name)}</span><span class="hist-meta">${esc(statusLabel(t))} · ${t.completed_count||0}/${t.total_selected||0} 页 · 耗时 ${elapsedLabel(t)}</span></button>
  </div>`;
 }).join('');
 el.scrollTop=scrollTop;
 el.querySelectorAll('.hist-main').forEach(btn=>{
  btn.onclick=()=>{if(!justDragged)selectTask(btn.closest('.hist-item').dataset.id,1)};
 });
 el.querySelectorAll('.hist-check').forEach(cb=>{
  cb.onclick=e=>e.stopPropagation();
  cb.onchange=()=>{
   if(cb.checked)selectedTaskIds.add(cb.dataset.id);
   else selectedTaskIds.delete(cb.dataset.id);
   updateSelectionUI();
  };
 });
 el.querySelectorAll('.hist-item').forEach(item=>{
  if(item.dataset.status!=='queued')return;
  item.ondragstart=e=>{
   draggingTaskId=item.dataset.id;isDragging=true;
   e.dataTransfer.effectAllowed='move';
   e.dataTransfer.setData('text/plain',draggingTaskId);
   item.classList.add('dragging');
  };
  item.ondragend=()=>{
   isDragging=false;draggingTaskId=null;justDragged=true;
   setTimeout(()=>justDragged=false,150);
   renderHistory();
  };
  item.ondragover=e=>{
   if(!draggingTaskId||draggingTaskId===item.dataset.id)return;
   e.preventDefault();item.classList.add('drop-target');
  };
  item.ondragleave=()=>item.classList.remove('drop-target');
  item.ondrop=async e=>{
   e.preventDefault();
   const targetId=item.dataset.id;
   if(!draggingTaskId||draggingTaskId===targetId)return;
   const before=e.clientY<item.getBoundingClientRect().top+item.offsetHeight/2;
   await reorderQueuedTasks(draggingTaskId,targetId,before);
  };
 });
 updateSelectionUI();
}
function updateSelectionUI(){
 const tasksById=new Map(historyTasks.map(t=>[t.id,t]));
 for(const id of [...selectedTaskIds]){
  const task=tasksById.get(id);
  if(!task||!isTaskSelectable(task))selectedTaskIds.delete(id);
 }
 $$('.hist-check').forEach(cb=>{
  const task=tasksById.get(cb.dataset.id);
  const selectable=!!task&&isTaskSelectable(task);
  cb.disabled=!selectable;
  cb.checked=selectedTaskIds.has(cb.dataset.id);
  const item=cb.closest('.hist-item');
  if(item)item.classList.toggle('selected',cb.checked);
 });
 const eligible=historyTasks.filter(isTaskSelectable);
 const selected=eligible.filter(t=>selectedTaskIds.has(t.id)).length;
 const selectAll=$('#select-all-tasks');
 selectAll.disabled=eligible.length===0;
 selectAll.checked=eligible.length>0&&selected===eligible.length;
 selectAll.indeterminate=selected>0&&selected<eligible.length;
 const deleteBtn=$('#delete-selected');
 deleteBtn.disabled=selected===0;
 deleteBtn.textContent=selected?`批量删除 (${selected})`:'批量删除';
}
async function reorderQueuedTasks(dragId,targetId,before){
 const queued=historyTasks.filter(t=>t.status==='queued').map(t=>t.id);
 const from=queued.indexOf(dragId);
 if(from<0)return;
 queued.splice(from,1);
 let to=queued.indexOf(targetId);
 if(to<0)return;
 if(!before)to+=1;
 queued.splice(to,0,dragId);
 isDragging=false;draggingTaskId=null;justDragged=true;
 setTimeout(()=>justDragged=false,150);
 try{
  historyTasks=await apiJson('/api/tasks/reorder',{
   method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({task_ids:queued})
  });
  renderHistory();
 }catch(err){
  setBanner('err','调整队列顺序失败：'+err.message,'',0,false);
  await loadHistory();
 }
}
function applyTaskOptions(o){
 if(o.mode)setMode(o.mode);
 if(o.dpi)$('#dpi').value=String(o.dpi);
 if(o.max_pages)$('#maxp').value=o.max_pages;
 if(o.page_range!=null)$('#prange').value=o.page_range||'';
 $('#force_ocr').checked=!!o.force_ocr;
 $('#use_llm').checked=!!o.use_llm;
 $('#strip_ocr').checked=!!o.strip_existing_ocr;
 $('#furniture').checked=!!o.keep_headers_footers;
}
async function selectTask(id,page=1){
 stopPolling();
 try{
  activeTask=await apiJson('/api/tasks/'+encodeURIComponent(id));
 }catch(err){
  setBanner('err','加载任务失败：'+err.message,'',0,false);
  return;
 }
 localStorage.setItem('marker_active_task',id);
 $('#fname').textContent=activeTask.task_name||'';
 applyTaskOptions(activeTask.options||{});
 renderHistory();
 updateTaskBanner(activeTask);
 $('#pager').hidden=false;
 const storedPage=parseInt(localStorage.getItem('marker_page_'+id)||'',10);
 if(page===1&&storedPage>0)page=storedPage;
 await loadPageWindow(id,page);
 pollActiveTask();
}
async function loadPageWindow(id,page){
 const seq=++windowSeq;
 let data;
 try{
  data=await apiJson(`/api/tasks/${encodeURIComponent(id)}/pages?page=${page}&page_size=${pageSize}`);
 }catch(err){
  if(seq===windowSeq)setBanner('err','加载页面结果失败：'+err.message,'',0,false);
  return;
 }
 if(seq!==windowSeq)return;
 activeTask=data.task;currentPage=data.page;
 localStorage.setItem('marker_page_'+id,String(currentPage));
 $('#pager').hidden=false;
 $('#page-info').textContent=`第 ${data.page} / ${data.total_pages} 页`;
 $('#page-summary').textContent=`已完成 ${data.completed_count} / ${data.total_selected} 页 · 本页显示 ${data.page_size} 条`;
 $('#prev-page').disabled=data.page<=1;
 $('#next-page').disabled=data.page>=data.total_pages;
 $('#out').innerHTML='';stats=[];
 if(cardSizeObserver)cardSizeObserver.disconnect();
 const completed=data.items.filter(item=>item.completed&&item.result);
 currentWindowIndices=data.items.map(item=>item.page_index);
 renderedCompleted=new Set(completed.map(item=>item.page_index));
 if(!completed.length){
  $('#out').innerHTML='<div class="empty"><h2>当前分页尚未完成</h2>转换会在后台继续，完成后自动显示。</div>';
 }else{
  completed.forEach(item=>{render(item.result);stats.push(item.result.timings||{});});
 }
 if(!uploading)updateTaskBanner(activeTask);
 summary();
}
function pollActiveTask(){
 const id=activeTask&&activeTask.id;
 if(!id)return;
 const seq=++pollSeq;
 pollTimer=setInterval(async()=>{
  if(seq!==pollSeq||!activeTask||activeTask.id!==id)return;
  try{
   const [task,tasks]=await Promise.all([
    apiJson('/api/tasks/'+encodeURIComponent(id)),
    apiJson('/api/tasks')
   ]);
   activeTask=task;historyTasks=tasks;
   if(!uploading)updateTaskBanner(task);
   if(!isDragging)renderHistory();
   const hasNewPage=(task.completed_pages||[]).some(
    page=>currentWindowIndices.includes(page)&&!renderedCompleted.has(page)
   );
   if(hasNewPage){
    await loadPageWindow(id,currentPage);
   }
   if(['completed','failed','cancelled'].includes(task.status)){
    const hasActive=historyTasks.some(t=>['running','queued','cancelling'].includes(t.status));
    if(!hasActive)stopPolling();
   }
  }catch(_){}
 },1000);
}
async function retryActiveTask(){
 if(!activeTask)return;
 try{
  await apiJson('/api/tasks/'+encodeURIComponent(activeTask.id)+'/retry',{method:'POST'});
  await selectTask(activeTask.id,1);
 }catch(err){
  setBanner('err','重试失败：'+err.message,'',0,false);
 }
}
async function saveQueuedOptions(){
 if(!activeTask)return;
 const btn=$('#save-options');
 const o=opts();
 const payload={
  ...o,
  max_pages:Math.max(1,+$('#maxp').value||1000),
  page_range:$('#prange').value||''
 };
 btn.disabled=true;
 try{
  const task=await apiJson('/api/tasks/'+encodeURIComponent(activeTask.id),{
   method:'PATCH',headers:{'Content-Type':'application/json'},
   body:JSON.stringify(payload)
  });
  activeTask=task;updateTaskBanner(task);await loadHistory();
  await loadPageWindow(task.id,1);
  btn.textContent='已保存';
  setTimeout(()=>{btn.textContent='保存任务参数';btn.disabled=false},1200);
 }catch(err){
  btn.disabled=false;
  setBanner('err','保存参数失败：'+err.message,'',0,false);
 }
}
async function cancelActiveTask(){
 if(!activeTask)return;
 try{
  const task=await apiJson('/api/tasks/'+encodeURIComponent(activeTask.id)+'/cancel',{method:'POST'});
  activeTask=task;updateTaskBanner(task);renderHistory();
  await selectTask(task.id,currentPage);
 }catch(err){
  setBanner('err','终止任务失败：'+err.message,'',0,false);
 }
}
function clearActiveTaskView(){
 stopPolling();windowSeq++;
 if(activeTask)localStorage.removeItem('marker_page_'+activeTask.id);
 localStorage.removeItem('marker_active_task');
 activeTask=null;currentWindowIndices=[];renderedCompleted=new Set();
 $('#out').innerHTML='<div class="empty"><h2>转换文档</h2>拖放 PDF、图片或 Office 文档。转换结果会按页分页展示，历史任务可随时恢复。</div>';
 $('#pager').hidden=true;$('#pbanner').hidden=true;
 $('#status').textContent='';$('#stats').innerHTML='';$('#fname').textContent='';
 $('#page-info').textContent='';$('#page-summary').textContent='';
 $('#delete-task').hidden=true;
 $('#rerun').hidden=true;$('#save-options').hidden=true;
 $('#banner-cancel').hidden=true;$('#dl-md').hidden=true;
}
async function deleteActiveTask(){
 if(!activeTask)return;
 const id=activeTask.id,name=activeTask.task_name;
 if(!confirm(`确定删除任务“${name}”？\n将删除输入文件、转换结果和历史记录。`))return;
 try{
  await apiJson('/api/tasks/'+encodeURIComponent(id),{method:'DELETE'});
  clearActiveTaskView();
  await loadHistory(true);
 }catch(err){
  setBanner('err','删除任务失败：'+err.message,'',0,false);
 }
}
async function deleteSelectedTasks(){
 const ids=[...selectedTaskIds];
 if(!ids.length)return;
 if(!confirm(`确定删除已选的 ${ids.length} 个任务？\n将删除输入文件、转换结果和历史记录。`))return;
 const activeDeleted=!!(activeTask&&ids.includes(activeTask.id));
 const button=$('#delete-selected');
 button.disabled=true;button.textContent='正在删除…';
 try{
  const result=await apiJson('/api/tasks',{
   method:'DELETE',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({task_ids:ids})
  });
  ids.forEach(id=>localStorage.removeItem('marker_page_'+id));
  selectedTaskIds.clear();
  if(activeDeleted){
   clearActiveTaskView();
   await loadHistory(true);
  }else{
   await loadHistory();
  }
  setBatchStatus(`已删除 ${(result.deleted_ids||ids).length} 个任务`);
 }catch(err){
  setBatchStatus('批量删除失败：'+err.message,true);
  setBanner('err','批量删除失败：'+err.message,'',0,false);
  await loadHistory();
 }finally{
  updateSelectionUI();
 }
}
$('#prev-page').onclick=()=>activeTask&&loadPageWindow(activeTask.id,currentPage-1);
$('#next-page').onclick=()=>activeTask&&loadPageWindow(activeTask.id,currentPage+1);
$('#banner-cancel').onclick=cancelActiveTask;
$('#save-options').onclick=saveQueuedOptions;
$('#delete-task').onclick=deleteActiveTask;
$('#select-all-tasks').onchange=e=>{
 if(e.target.checked)historyTasks.filter(isTaskSelectable).forEach(t=>selectedTaskIds.add(t.id));
 else selectedTaskIds.clear();
 updateSelectionUI();
};
$('#delete-selected').onclick=deleteSelectedTasks;

function summary(){
 const el=$('#stats');if(!stats.length){el.innerHTML='';return}
 const n=stats.length,s=k=>stats.reduce((a,t)=>a+(t[k]||0),0),tot=Math.max(1,s('total_ms'));
 el.innerHTML=`<b>${(tot/n).toFixed(0)} 毫秒</b>/页 · <b>${(1000*n/tot).toFixed(1)}</b> 页/秒<br>`+
  STAGES.filter(([k])=>s(k)>0).map(([k,l])=>`${l} ${(s(k)/n).toFixed(0)} 毫秒`).join(' · ');
}

function render(p){
 const c=document.createElement('div');c.className='card';const t=p.timings||{},tot=t.total_ms||1;
 const u=Math.max(1,p.w/640);
 const srcMap={text:'文本层 + Indra',no_ocr:'文本层（无 OCR）',indra:'Indra ONNX OCR',hybrid:'混合（文本 + VLM）',surya:'Surya VLM',error:'错误'};
 const src=srcMap[p.source]||p.source;
 const bar=STAGES.map(([k,l,col])=>`<i style="width:${100*(t[k]||0)/tot}%;background:${col}" title="${l}: ${t[k]||0} 毫秒"></i>`).join('');
 const extra=(p.images_count?` · ${p.images_count} 张图片`:'')+(p.mode_used?` · ${MODE_NAMES[p.mode_used]||p.mode_used}`:'');
 const blocks=p.blocks.map((b,k)=>{
  const col=BLOCK[b.label]||'oklch(55% .02 263)',[x0,y0,x1,y1]=b.box;
  return `<rect class="bk" data-b="${k}" x="${x0-2}" y="${y0-2}" width="${Math.max(2,x1-x0+4)}" height="${Math.max(2,y1-y0+4)}" stroke="${col}"/><text class="bl" data-b="${k}" x="${x0}" y="${Math.max(11*u,y0-4*u)}" fill="${col}" font-size="${10.5*u}" stroke-width="${3*u}">${esc(blockName(b.label))}</text>`;
 }).join('');
 const lines=p.lines.map((l,k)=>`<rect class="ln" data-k="${k}" x="${l.box[0]}" y="${l.box[1]}" width="${Math.max(1,l.box[2]-l.box[0])}" height="${Math.max(1,l.box[3]-l.box[1])}"/>`).join('');
 const activeBlocks=p.blocks.filter(b=>!b.ignored);
 const ordItems=activeBlocks.length?activeBlocks:p.lines;
 const cen=ordItems.map(it=>[(it.box[0]+it.box[2])/2,(it.box[1]+it.box[3])/2]);
 const ord=cen.length>1?`<path class="ord" d="M${cen.map(pt=>pt.map(v=>v.toFixed(1)).join(',')).join(' L')}"/>`:'';
 const nums=cen.map((pt,k)=>`<circle class="on-n" cx="${pt[0]}" cy="${pt[1]}" r="${7.5*u}"/><text class="n" x="${pt[0]}" y="${pt[1]}" font-size="${8.5*u}">${k+1}</text>`).join('');
 const blockRows=p.blocks.map((b,k)=>{
  const col=BLOCK[b.label]||'oklch(55% .02 263)';
  const snippet=(b.text||'').slice(0,220)||'（图片/非文本区块）';
  return `<div class="bk-row ${b.ignored?'ignored':''}" data-b="${k}"><span class="k">${k+1}</span><span class="btag" style="border-left:3px solid ${col}">${esc(blockName(b.label))}</span><span class="t">${esc(snippet)}</span><span class="meta">${esc(SOURCE_NAMES[b.source]||b.source||'')}</span></div>`;
 }).join('');
 const lineRows=p.lines.map((l,k)=>`<div class="ln-row" data-k="${k}"><span class="k">${k+1}</span><span class="t">${esc(l.text)||'<span style="color:var(--ink-4)">（无文本）</span>'}</span></div>`).join('');
 const tabs=['预览','Markdown','区块','文本行','HTML','分块','JSON'];
 c.innerHTML=`<div class="ch"><h3>第 ${p.page} 页</h3><span class="chip ${p.source}">${esc(src)}</span><span class="meta">${p.blocks.length} 个区块 · ${p.lines.length} 行${esc(extra)}</span><span class="sp"></span><div class="tbar">${bar}</div><span class="meta">${t.total_ms} 毫秒</span></div>
 <div class="body">
  <div class="pageview"><svg class="pg" viewBox="0 0 ${p.w} ${p.h}"><image href="${p.img}" width="${p.w}" height="${p.h}"/>${blocks}${lines}${ord}${nums}</svg></div>
  <div class="right">
   <div class="tabs">${tabs.map((n,i)=>`<button data-tab="${n}" class="${i?'':'on'}">${n}</button>`).join('')}<span class="sp"></span><button class="copy-btn" data-copy="1">复制 Markdown</button></div>
   <div class="pane preview" data-pane="预览">${p.preview_html||'<span class="meta">（空页面）</span>'}</div>
   <div class="pane src" data-pane="Markdown" hidden>${esc(p.markdown||'')}</div>
   <div class="pane" data-pane="区块" hidden>${blockRows||'<span class="meta">未检测到区块。</span>'}</div>
   <div class="pane" data-pane="文本行" hidden>${lineRows||'<span class="meta">无文本行（整页 VLM 区块）。</span>'}</div>
   <div class="pane src" data-pane="HTML" hidden>${esc(p.html||'')}</div>
   <div class="pane src" data-pane="分块" hidden>${esc(JSON.stringify(p.chunks||[],null,2))}</div>
   <div class="pane src" data-pane="JSON" hidden>${esc(JSON.stringify(p.json||{},null,2))}</div>
  </div>
 </div>`;
 c.querySelectorAll('.tabs button[data-tab]').forEach(b=>b.onclick=()=>{
  c.querySelectorAll('.tabs button[data-tab]').forEach(x=>x.classList.toggle('on',x===b));
  c.querySelectorAll('.pane').forEach(x=>x.hidden=x.dataset.pane!==b.dataset.tab);
 });
 const copyBtn=c.querySelector('.copy-btn');
 if(copyBtn)copyBtn.onclick=()=>{navigator.clipboard.writeText(p.markdown||'');copyBtn.textContent='已复制';setTimeout(()=>copyBtn.textContent='复制 Markdown',1200);};
 const hlLine=k=>c.querySelectorAll('[data-k]').forEach(el=>el.classList.toggle('on',el.dataset.k==k));
 const hlBlock=b=>c.querySelectorAll('[data-b]').forEach(el=>el.classList.toggle('on',el.dataset.b==b));
 c.querySelectorAll('.ln-row').forEach(el=>{el.onmouseenter=()=>hlLine(el.dataset.k);el.onmouseleave=()=>hlLine(-1)});
 c.querySelectorAll('rect.ln').forEach(el=>{el.onmouseenter=()=>{hlLine(el.dataset.k);const r=c.querySelector(`.ln-row[data-k="${el.dataset.k}"]`);r&&r.scrollIntoView({block:'nearest'})};el.onmouseleave=()=>hlLine(-1)});
 c.querySelectorAll('.bk-row').forEach(el=>{el.onmouseenter=()=>hlBlock(el.dataset.b);el.onmouseleave=()=>hlBlock(-1)});
 c.querySelectorAll('rect.bk').forEach(el=>{
  el.onmouseenter=()=>{hlBlock(el.dataset.b);const r=c.querySelector(`.bk-row[data-b="${el.dataset.b}"]`);r&&r.scrollIntoView({block:'nearest'})};
  el.onmouseleave=()=>hlBlock(-1);
 });
 $('#out').appendChild(c);
 observeCardSize(c);
}
</script></body></html>"""


def viewer_cli(port: int | None = None, host: str | None = None):
    import argparse
    import sys

    if port is not None or host is not None:
        resolved_port = port if port is not None else 8000
        resolved_host = host if host is not None else "127.0.0.1"
        engine = ViewerEngine()
        srv = ThreadingHTTPServer((resolved_host, resolved_port), make_handler(engine))
        print(f"Marker Viewer running on http://{resolved_host}:{resolved_port}", flush=True)
        srv.serve_forever()
        return

    ap = argparse.ArgumentParser(
        description="Launch the Marker interactive web viewer."
    )
    ap.add_argument("--port", type=int, default=8000, help="Port to run the viewer on")
    ap.add_argument(
        "--host", type=str, default="127.0.0.1", help="Host to bind the viewer to"
    )
    ap.add_argument(
        "--dpi", type=int, default=300, help="Initial render resolution (DPI)"
    )
    ap.add_argument(
        "--max-pages", type=int, default=1000, help="Initial page limit per document"
    )
    ap.add_argument(
        "--mode",
        choices=["auto", "no_ocr", "fast", "balanced", "vllm"],
        default="auto",
        help="Initial conversion mode",
    )
    ap.add_argument(
        "--version",
        action="version",
        version="marker-pdf, version 2.2.1",
    )
    args, _ = ap.parse_known_args(sys.argv[1:])

    try:
        import uvicorn
        from marker.scripts.server import app, viewer_engine

        if app is None:
            raise ImportError("FastAPI is not installed")

        viewer_engine.defaults.update(
            {
                "mode": args.mode,
                "dpi": args.dpi,
                "max_pages": args.max_pages,
            }
        )
        print(
            f"Marker Viewer & API Server running on http://{args.host}:{args.port}",
            flush=True,
        )
        uvicorn.run(app, host=args.host, port=args.port)
    except ImportError:
        engine = ViewerEngine(
            defaults={
                "mode": args.mode,
                "force_ocr": False,
                "use_llm": False,
                "strip_existing_ocr": False,
                "keep_headers_footers": False,
                "dpi": args.dpi,
                "max_pages": args.max_pages,
            }
        )
        srv = ThreadingHTTPServer((args.host, args.port), make_handler(engine))
        print(
            f"Marker Viewer running on http://{args.host}:{args.port}",
            flush=True,
        )
        srv.serve_forever()


if __name__ == "__main__":
    viewer_cli()

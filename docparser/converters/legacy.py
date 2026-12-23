"""旧版 Office / ODF / RTF → LibreOffice（macOS 可用 textutil 兜底）转现代 Office → 官方 doc2md。"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from ..output.markdown import MarkdownResult
from .office import convert_office

logger = logging.getLogger(__name__)

_TOC_ENTRY_RE = re.compile(
    r"HYPERLINK\s+\\l\s+\S+\s+(?P<title>.*?)\t\s*"
    r"PAGEREF\s+\S+\s+\\h\s+(?P<page>\d+)"
)
_PAGE_FIELD_RE = re.compile(
    r"^\s*PAGE(?:\s+\\?\*\s*MERGEFORMAT)?(?:\s+\d+)?\s*$",
    re.IGNORECASE,
)
_INLINE_HYPERLINK_RE = re.compile(
    r'HYPERLINK\s+"(?P<url>[^"]+)"(?:\s+\\+t\s+"[^"]*")?'
)
_INTERNAL_HYPERLINK_RE = re.compile(r"HYPERLINK\s+\\l\s+\S+\s+")

TARGET_FORMATS = {
    "doc": "docx",
    "xls": "xlsx",
    "ppt": "pptx",
    "rtf": "docx",
    "odt": "docx",
    "ods": "xlsx",
    "odp": "pptx",
}

_COMMAND_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SYSTEMROOT",
    "WINDIR",
)


def _command_env() -> dict[str, str]:
    """只给外部转换器最小环境，避免把 API Key 等进程秘密传出去。"""
    return {name: os.environ[name] for name in _COMMAND_ENV_ALLOWLIST if name in os.environ}


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        with contextlib.suppress(OSError):
            process.kill()


def _run_convert_command(cmd: list[str], timeout: int = 180) -> str | None:
    """执行外部转换命令；成功返回 None，失败/超时返回错误描述。"""
    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_command_env(),
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("外部转换命令失败: %s", exc)
        return f"{type(exc).__name__}: {exc}"
    try:
        _, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(process)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            process.communicate(timeout=5)
        return f"TimeoutExpired: 外部转换超过 {timeout} 秒"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("外部转换命令通信失败: %s", exc)
        return f"{type(exc).__name__}: {exc}"
    if process.returncode == 0:
        return None
    stderr = stderr or b""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    tail = str(stderr).strip()[-300:]
    return f"退出码 {process.returncode}: {tail}" if tail else f"退出码 {process.returncode}"


def _read_if_nonempty(path: Path) -> bytes | None:
    """读取产物文件，不存在或为空返回 None。"""
    if path.exists() and path.stat().st_size > 0:
        return path.read_bytes()
    return None


def _convert_with_libreoffice(src: Path, target: str, outdir: Path) -> tuple[bytes | None, str]:
    """用 LibreOffice（soffice/libreoffice）把 src 转成 target 格式；返回 (数据, 错误描述)。"""
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        return None, ""
    cmd = [exe, "--headless", "--convert-to", target, "--outdir", str(outdir), str(src)]
    error = _run_convert_command(cmd)
    if error:
        return None, error
    data = _read_if_nonempty(outdir / f"{src.stem}.{target}")
    if data is None:
        return None, "未生成输出文件"
    return data, ""


def _convert_with_textutil(src: Path, outdir: Path) -> tuple[bytes | None, str]:
    """macOS 兜底：用 textutil 把 src 转成 docx；返回 (数据, 错误描述)。"""
    exe = shutil.which("textutil")
    if not exe:
        return None, ""
    out = outdir / f"{src.stem}.docx"
    cmd = [exe, "-convert", "docx", "-output", str(out), str(src)]
    error = _run_convert_command(cmd)
    if error:
        return None, error
    data = _read_if_nonempty(out)
    if data is None:
        return None, "未生成输出文件"
    return data, ""


def _clean_textutil_markdown(markdown: str) -> str:
    """清理 macOS textutil 展开成普通文本的 Word 域代码。

    没有 LibreOffice 时 legacy 路径会调用 textutil；textutil 不理解
    TOC/HYPERLINK/PAGEREF/PAGE 域，可能把域指令写进正文。这里只处理
    textutil 产物中的已知域格式，不改变正常 Word 转换结果。
    """
    lines: list[str] = []
    for line in markdown.splitlines():
        if _PAGE_FIELD_RE.match(line):
            continue
        toc = _TOC_ENTRY_RE.search(line)
        if toc:
            lines.append(f"{toc.group('title').strip()}  {toc.group('page')}")
            continue

        def replace_hyperlink(match: re.Match[str]) -> str:
            url = match.group("url")
            if url.lower().startswith("mailto:"):
                target = url[7:].strip()
                if target and (" " in target or any(ord(char) > 127 for char in target)):
                    return target
            return ""

        line = _INLINE_HYPERLINK_RE.sub(replace_hyperlink, line)
        line = _INTERNAL_HYPERLINK_RE.sub("", line)
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def convert_legacy(data: bytes, *, suffix: str) -> MarkdownResult:
    """旧版/其他办公格式 bytes → 现代 Office → 官方 doc2md → MarkdownResult。"""
    target = TARGET_FORMATS.get(suffix)
    if target is None:
        raise ValueError(f"不支持的格式: .{suffix}")
    with tempfile.TemporaryDirectory(prefix="vl2doc_legacy_") as td:
        workdir = Path(td)
        src = workdir / f"input.{suffix}"
        src.write_bytes(data)
        outdir = workdir / "out"
        outdir.mkdir()
        converted, libreoffice_error = _convert_with_libreoffice(src, target, outdir)
        errors = [f"LibreOffice: {libreoffice_error}"] if libreoffice_error else []
        used_textutil = False
        if converted is None and suffix in ("doc", "rtf", "odt"):
            converted, textutil_error = _convert_with_textutil(src, outdir)
            if textutil_error:
                errors.append(f"textutil: {textutil_error}")
            else:
                used_textutil = converted is not None
    if converted is None:
        if errors:
            raise ValueError(f"转换 .{suffix} 文件失败：{'; '.join(errors)}")
        raise ValueError(
            f"无法转换 .{suffix} 文件：需要 LibreOffice（doc/rtf/odt 也可用 macOS textutil）"
        )
    logger.info("已通过外部工具将 .%s 转为 .%s", suffix, target)
    result = convert_office(converted, fmt=target)
    if used_textutil and target == "docx":
        result.markdown = _clean_textutil_markdown(result.markdown)
    return result

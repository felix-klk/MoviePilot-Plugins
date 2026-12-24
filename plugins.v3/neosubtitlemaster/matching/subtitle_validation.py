"""Validation at the extracted online-file boundary, before preview/cache/write."""
import re
from pathlib import Path
from xml.etree.ElementTree import ParseError

from .subtitle_encoding import decode_subtitle_bytes
from .subtitle_formats import is_text_subtitle, pysubs2_format
from .tongwen import load_sami_subtitles, load_ttml_subtitles


def validate_online_subtitle_files(files, *, allow_partial=False, logger_warning=None):
    import pysubs2

    valid = []
    first_error = None
    for item in files:
        path = Path(item["stored_path"])
        raw = path.read_bytes()
        try:
            if is_text_subtitle(path, raw):
                _validate_text_subtitle(pysubs2, path, raw)
        except (ValueError, ParseError, NotImplementedError, pysubs2.exceptions.Pysubs2Error) as exc:
            name = item.get("archive_member") or item.get("source_name") or path.name
            error = ValueError(f"{exc}（{name}）")
            if not allow_partial:
                raise error from exc
            if first_error is None:
                first_error = error
            if logger_warning:
                logger_warning("[NeoSubtitleMaster] 在线字幕包成员校验失败，已跳过 %s", error)
            continue
        valid.append(item)
    if first_error is not None and not valid:
        raise first_error
    return valid


def _validate_text_subtitle(pysubs2, path, raw):
    text, _ = decode_subtitle_bytes(raw)
    if _is_html_document(text):
        raise ValueError("在线字幕实际为错误网页")
    if path.suffix.lower() in {".smi", ".sami"}:
        subtitles = load_sami_subtitles(pysubs2, raw)
    elif path.suffix.lower() in {".ttml", ".dfxp"}:
        subtitles = load_ttml_subtitles(pysubs2, raw)
    else:
        subtitles = pysubs2.SSAFile.from_string(text, format_=pysubs2_format(path))
    if not any(event.end > event.start >= 0 and event.plaintext.strip() for event in subtitles):
        raise ValueError("在线字幕没有有效时间轴和正文")


def _is_html_document(text):
    return re.match(r"(?is)^\s*(?:<!doctype\s+html\b|<html\b)", text.lstrip("\ufeff")) is not None

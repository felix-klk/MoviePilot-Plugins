from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.log import logger

from ..config.config_schema import normalize_auto_multi_subtitle_mode, safe_int
from ..matching.subtitle_language import (
    auto_language_bucket,
    auto_subtitle_sort_key,
    is_chinese_language_suffix,
    language_matches_preferences,
    required_auto_languages,
    target_satisfies_auto_subtitle_policy,
)
from ..matching.subtitle_formats import is_bitmap_subtitle
from ..catalog.target_resolver import (
    auto_fill_missing_targets as fill_missing_target_ids,
    suggest_target as suggest_target_id,
)

_SEASON_SPECIAL = re.compile(
    r"(?i)(?<![a-z0-9])(?:s00[ ._-]*e\d{1,3}\b|"
    r"(?:s\d{1,2}|season[ ._-]+\d{1,2})[ ._-]+(?:specials?\b|特别篇|特別篇|番外))"
)

@dataclass(frozen=True)
class AutoTransferWriteCollaborators:
    target_from_entry: Callable[[Dict[str, Any]], Dict[str, Any]]
    detect_language_profile: Callable[[str, bytes], Dict[str, Any]]
    write_operations_to_disk: Callable[..., Tuple[List[Dict[str, Any]], int, int]]
    prepare_online_ai_subtitle_overrides: Callable[..., Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]]
    submit_autosub_for_entries: Callable[..., Dict[str, Any]]
    select_subtitle_items: Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], List[Dict[str, Any]]]
    subtitle_preference_sort_key: Optional[Callable[[Dict[str, Any]], Tuple[int, int, int, str]]] = None


class AutoTransferWriteStrategy:
    def __init__(self, owner: Any, *, collaborators: AutoTransferWriteCollaborators) -> None:
        self._owner = owner
        self._collaborators = collaborators

    def subtitle_preference_sort_key(self, item: Dict[str, Any]) -> Tuple[int, int, int, str]:
        callback = self._collaborators.subtitle_preference_sort_key
        if callback:
            return callback(item)
        owner = self._owner
        return auto_subtitle_sort_key(
            item,
            language_priority=list(getattr(owner, "_auto_subtitle_language_priority", None) or owner._default_auto_language_priority),
            format_priority=list(getattr(owner, "_auto_subtitle_format_priority", None) or owner._default_auto_format_priority),
        )

    def prepared_items_for_targets(
        self,
        prepared_uploads: List[Dict[str, Any]],
        targets: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        owner = self._owner
        items: List[Dict[str, Any]] = []
        regular_episodes = bool(targets) and all(
            safe_int(target.get("season")) > 0 and safe_int(target.get("episode")) > 0 for target in targets
        )
        for prepared in prepared_uploads:
            if regular_episodes and _SEASON_SPECIAL.search(prepared.get("source_name") or ""):
                continue
            try:
                raw_bytes = Path(prepared["stored_path"]).read_bytes()
            except Exception:
                raw_bytes = b""
            if not raw_bytes:
                continue
            language_profile = self._collaborators.detect_language_profile(prepared.get("source_name", ""), raw_bytes)
            items.append(
                {
                    "upload_id": prepared["upload_id"],
                    "source_name": prepared.get("source_name", ""),
                    "archive_name": prepared.get("archive_name", ""),
                    "ext": prepared.get("ext") or Path(prepared.get("source_name", "")).suffix.lower() or ".srt",
                    "target_id": suggest_target_id(prepared, targets, extract_episode_hint=owner._extract_episode_hint),
                    "detected_label": language_profile["label"],
                    "language_suffix": language_profile["suffix"],
                    "online_source": prepared.get("online_source", ""),
                    "translation_source": prepared.get("translation_source", "unknown"),
                }
            )
        fill_missing_target_ids(items, targets, extract_episode_hint=owner._extract_episode_hint)
        return items

    def select_subtitle_items(
        self,
        prepared_uploads: List[Dict[str, Any]],
        targets: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        owner = self._owner
        items = self.prepared_items_for_targets(prepared_uploads, targets)
        if not items:
            return []

        mode = normalize_auto_multi_subtitle_mode(getattr(owner, "_auto_multi_subtitle_mode", "best"))
        required = required_auto_languages(
            getattr(owner, "_auto_subtitle_language_priority", None),
            strict=bool(getattr(owner, "_auto_subtitle_language_strict", False)),
        )
        target_lookup = {item.get("id"): item for item in targets if item.get("id")}
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for item in items:
            if auto_language_bucket(item.get("language_suffix")) == "und":
                continue
            if required is not None and not language_matches_preferences(item.get("language_suffix"), required):
                continue
            target_id = owner._normalize_text(item.get("target_id"))
            if not target_id:
                continue
            grouped.setdefault(target_id, []).append(item)

        selected: List[Dict[str, Any]] = []
        for target_id, group in grouped.items():
            sorted_group = sorted(group, key=self.subtitle_preference_sort_key)
            chinese_group = [item for item in sorted_group if is_chinese_language_suffix(item.get("language_suffix"))]
            foreign_group = [item for item in sorted_group if not is_chinese_language_suffix(item.get("language_suffix"))]
            if mode == "all":
                chosen = [*chinese_group, *foreign_group]
            elif mode == "chinese_all":
                chosen = chinese_group or sorted_group[:1]
            else:
                chosen = sorted_group[:1]

            seen_destinations = set()
            target = target_lookup.get(target_id)
            for item in chosen:
                if target:
                    destination_key = owner._subtitle_writer().build_destination_name(target, item)
                else:
                    destination_key = f"{target_id}|{item.get('source_name')}"
                if destination_key in seen_destinations:
                    continue
                seen_destinations.add(destination_key)
                selected.append(item)
        return selected

    def write_prepared_uploads_for_entries(
        self,
        *,
        target_entries: List[Dict[str, Any]],
        prepared_uploads: List[Dict[str, Any]],
        session_dir: Path,
        selected_result: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        owner = self._owner
        targets = [self._collaborators.target_from_entry(entry) for entry in target_entries]
        target_entry_map = {owner._normalize_text(entry.get("id")): entry for entry in target_entries}
        force_low_confidence = any(bool(entry.get("_force_timeline_write")) for entry in target_entries)
        upload_map = {item["upload_id"]: item for item in prepared_uploads if item.get("upload_id")}
        chosen_items = [
            item
            for item in self._collaborators.select_subtitle_items(prepared_uploads, targets)
            if owner._normalize_text(item.get("target_id")) in target_entry_map
        ]
        if not chosen_items:
            return {
                "status": "skipped",
                "reason": "下载包中没有符合语言要求且匹配目标的字幕",
                "written_by_target": {},
                "prepared_count": len(prepared_uploads),
            }

        direct_items = []
        foreign_items = []
        for item in chosen_items:
            source_path = upload_map[item["upload_id"]]["stored_path"]
            if getattr(owner, "_auto_subtitle_language_strict", False) or is_chinese_language_suffix(item.get("language_suffix")) or is_bitmap_subtitle(source_path):
                direct_items.append(item)
            elif not target_entry_map[owner._normalize_text(item.get("target_id"))].get("_directory_auto_search"):
                foreign_items.append(item)

        fix_timeline = target_entries[0].get(
            "_auto_transfer_fix_timeline", getattr(owner, "_auto_transfer_fix_timeline", True),
        )
        if not fix_timeline and (direct_items or foreign_items):
            logger.info(
                "[NeoSubtitleMaster] 自动入库已按设置跳过智能调轴 target=%s targets=%s",
                targets[0].get("label"), len(targets),
            )

        written: List[Dict[str, Any]] = []
        write_conflicts: Dict[str, str] = {}
        simplified_count = 0
        operations: List[Dict[str, Any]] = []
        if direct_items:
            operations = owner._subtitle_writer().build_write_operations(direct_items, upload_map, target_entry_map)
            written, _, simplified_count = self._collaborators.write_operations_to_disk(
                session_dir=session_dir,
                operations=operations,
                fix_timeline=fix_timeline,
                force_low_confidence=force_low_confidence,
                write_conflicts=write_conflicts,
            )

        skipped_by_target: Dict[str, str] = {}
        conflicts_by_target: Dict[str, str] = {}
        if write_conflicts:
            inventory = owner.services.subtitle_inventory()
            for directory in {Path(target_entry_map[target_id]["path"]).parent for target_id in write_conflicts}:
                inventory.invalidate_directory(directory)
            required = required_auto_languages(
                getattr(owner, "_auto_subtitle_language_priority", None),
                strict=bool(getattr(owner, "_auto_subtitle_language_strict", False)),
            )
            for target_id, name in write_conflicts.items():
                target = self._collaborators.target_from_entry(target_entry_map[target_id])
                if target_satisfies_auto_subtitle_policy(target, required):
                    skipped_by_target[target_id] = "目标已有符合语言要求的字幕"
                else:
                    conflicts_by_target[target_id] = f"字幕写入冲突：{name}，请在写入预览中确认"

        ai_submit_result: Optional[Dict[str, Any]] = None
        fixed_subtitles: List[Dict[str, Any]] = []
        ai_sources: List[Dict[str, Any]] = []
        foreign_items = [
            item for item in foreign_items if owner._normalize_text(item.get("target_id")) not in write_conflicts
        ]
        if foreign_items:
            foreign_target_ids = {owner._normalize_text(item.get("target_id")) for item in foreign_items}
            foreign_entries = [entry for target_id, entry in target_entry_map.items() if target_id in foreign_target_ids]
            foreign_upload_ids = {item.get("upload_id") for item in foreign_items}
            foreign_uploads = [item for item in prepared_uploads if item.get("upload_id") in foreign_upload_ids]
            subtitle_overrides, fixed_subtitles = self._collaborators.prepare_online_ai_subtitle_overrides(
                session_dir=session_dir,
                target_entries=foreign_entries,
                prepared_uploads=foreign_uploads,
                force_low_confidence=force_low_confidence,
                fix_timeline=fix_timeline,
            )
            if fix_timeline:
                ai_sources = fixed_subtitles
            else:
                for entry in foreign_entries:
                    source = subtitle_overrides.get(owner._normalize_text(entry.get("path")))
                    if source:
                        ai_sources.append({"target_id": entry["id"], **source})
            ai_submit_result = self._collaborators.submit_autosub_for_entries(
                foreign_entries,
                subtitle_overrides=subtitle_overrides,
                trigger="subtitle_fallback",
                source_policy="matched_external",
                overwrite_policy="new_variant",
            )

        written_by_target: Dict[str, Dict[str, Any]] = {}
        written_operations = [
            operation for operation in operations
            if owner._normalize_text(operation["target_entry"].get("id")) not in write_conflicts
        ]
        for operation, written_item in zip(written_operations, written):
            target_id = owner._normalize_text(operation["target_entry"].get("id"))
            written_by_target[target_id] = written_item
        ai_by_target: Dict[str, Dict[str, Any]] = {}
        if ai_submit_result:
            path_to_target_id = {
                owner._normalize_text(entry.get("path")): target_id
                for target_id, entry in target_entry_map.items()
                if owner._normalize_text(entry.get("path"))
            }
            added_target_ids = {
                path_to_target_id.get(owner._normalize_text(item.get("path")))
                for item in ai_submit_result.get("added") or []
                if isinstance(item, dict)
            }
            added_target_ids.discard(None)
            for source in ai_sources:
                target_id = owner._normalize_text(source.get("target_id"))
                if target_id and target_id in added_target_ids:
                    ai_by_target[target_id] = source

        covered_targets = written_by_target.keys() | ai_by_target.keys() | skipped_by_target.keys()
        total_completed = len(covered_targets)
        missing_target_ids = [target_id for target_id in target_entry_map if target_id not in covered_targets]
        coverage_complete = not missing_target_ids
        ai_failed_count = len((ai_submit_result or {}).get("failed") or [])
        ai_skipped_count = len((ai_submit_result or {}).get("skipped") or [])
        reason = "" if coverage_complete else f"整季包覆盖 {total_completed}/{len(target_entry_map)} 集"
        if not ai_by_target and (ai_failed_count or ai_skipped_count):
            reason = f"AI 字幕任务未新增，跳过 {ai_skipped_count} 个，失败 {ai_failed_count} 个"
        return {
            "status": "written" if written_by_target or ai_by_target else "skipped",
            "reason": reason,
            "result": (selected_result or {}).get("title"),
            "provider": (selected_result or {}).get("provider"),
            "written": written,
            "written_by_target": written_by_target,
            "ai_by_target": ai_by_target,
            "skipped_by_target": skipped_by_target,
            "conflicts_by_target": conflicts_by_target,
            "ai_translate": ai_submit_result,
            "fixed_subtitles": fixed_subtitles,
            "written_count": len(written),
            "ai_count": len(ai_by_target),
            "completed_count": total_completed,
            "prepared_count": len(prepared_uploads),
            "simplified_count": simplified_count,
            "missing_target_ids": missing_target_ids,
            "coverage_complete": coverage_complete,
        }

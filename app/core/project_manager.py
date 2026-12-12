"""Manage story project files and Preview-to-Edit exports."""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from app.config import PROJECTS_DIR
from app.models import ContentItem, StoryProject, VoiceConfig


_STORY_ID_PATTERN = re.compile(r"^story_(\d+)$")
TRASH_RETENTION_DAYS = 7


class ProjectManager:
    def __init__(self, projects_dir: Path = PROJECTS_DIR):
        self.projects_dir = Path(projects_dir)

    def next_story_id(self) -> str:
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        ids = [
            int(match.group(1))
            for child in self.projects_dir.iterdir()
            if child.is_dir() and (match := _STORY_ID_PATTERN.fullmatch(child.name))
        ]
        trash_dir = self.projects_dir / ".trash"
        if trash_dir.is_dir():
            ids.extend(
                int(match.group(1))
                for child in trash_dir.iterdir()
                if child.is_dir()
                and (match := re.fullmatch(r"story_(\d+)__\d{8}_\d{6}_\d+", child.name))
            )
        return f"story_{max(ids, default=0) + 1:03d}"

    def get_story_paths(self, story_id: str) -> dict[str, Path]:
        root = self.projects_dir / story_id
        source_dir = root / "source"
        preview_dir = root / "preview"
        edit_dir = root / "edit"
        return {
            "root": root,
            "source_dir": source_dir,
            "preview_dir": preview_dir,
            "temp_dir": preview_dir / "temporary_files",
            "edit_dir": edit_dir,
            "project_json": root / "project.json",
            "original_text_txt": source_dir / "original_text.txt",
            "processed_text_txt": preview_dir / "processed_text.txt",
        }

    def create_story(
        self,
        default_voice: VoiceConfig | None = None,
        story_id: str | None = None,
    ) -> StoryProject:
        story_id = story_id or self.next_story_id()
        paths = self.get_story_paths(story_id)
        for directory in (paths["source_dir"], paths["temp_dir"], paths["edit_dir"]):
            directory.mkdir(parents=True, exist_ok=True)
        project = StoryProject.create_default(story_id, default_voice)
        self.save_project(project)
        return project

    def save_project(self, project: StoryProject) -> None:
        project.updated_at = datetime.now().isoformat(timespec="seconds")
        paths = self.get_story_paths(project.story_id)
        for directory in (paths["source_dir"], paths["temp_dir"], paths["edit_dir"]):
            directory.mkdir(parents=True, exist_ok=True)
        with paths["project_json"].open("w", encoding="utf-8", newline="\n") as project_file:
            json.dump(project.to_dict(), project_file, ensure_ascii=False, indent=2)
            project_file.write("\n")
        paths["original_text_txt"].write_text(
            self._format_text(project, "original_text"), encoding="utf-8", newline="\n"
        )
        paths["processed_text_txt"].write_text(
            self._format_text(project, "normalized_text"), encoding="utf-8", newline="\n"
        )

    @staticmethod
    def _format_text(project: StoryProject, field_name: str) -> str:
        sections = []
        for index, item in enumerate(project.items):
            title = "[Post]" if index == 0 else f"[Comment {index:02d}]"
            sections.append(f"{title}\n{getattr(item, field_name)}")
        return "\n\n".join(sections) + ("\n" if sections else "")

    def load_project(self, story_id: str) -> StoryProject:
        path = self.get_story_paths(story_id)["project_json"]
        with path.open("r", encoding="utf-8") as project_file:
            return StoryProject.from_dict(json.load(project_file))

    def list_stories(self) -> list[str]:
        if not self.projects_dir.exists():
            return []
        return sorted(
            (child.name for child in self.projects_dir.iterdir()
             if child.is_dir() and (child / "project.json").is_file()),
            key=lambda name: (int(match.group(1)), name)
            if (match := _STORY_ID_PATTERN.fullmatch(name))
            else (float("inf"), name),
        )

    def trash_story(self, story_id: str) -> str:
        """Move a valid story into Projects/.trash and return its trash key."""
        if not _STORY_ID_PATTERN.fullmatch(story_id):
            raise ValueError(f"Invalid story ID: {story_id!r}")
        projects_root = self.projects_dir.resolve()
        story_root = (self.projects_dir / story_id).resolve()
        if story_root.parent != projects_root:
            raise ValueError("Story directory must be directly inside Projects.")
        if not story_root.is_dir() or not (story_root / "project.json").is_file():
            raise FileNotFoundError(f"Story not found: {story_id}")
        trash_dir = self.projects_dir / ".trash"
        trash_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        trash_key = f"{story_id}__{timestamp}"
        shutil.move(str(story_root), str(trash_dir / trash_key))
        return trash_key

    def list_trashed_stories(self) -> list[tuple[str, str]]:
        """Return (story_id, trash_key) pairs, newest deletions first."""
        self.purge_expired_trash()
        trash_dir = self.projects_dir / ".trash"
        if not trash_dir.is_dir():
            return []
        entries: list[tuple[str, str]] = []
        for child in trash_dir.iterdir():
            match = re.fullmatch(r"(story_\d+)__(\d{8}_\d{6}_\d+)", child.name)
            if child.is_dir() and match and (child / "project.json").is_file():
                entries.append((match.group(1), child.name))
        return sorted(entries, key=lambda entry: entry[1], reverse=True)

    def purge_expired_trash(self, now: datetime | None = None) -> list[str]:
        """Permanently remove trash entries at least seven days old."""
        trash_dir = self.projects_dir / ".trash"
        if not trash_dir.is_dir():
            return []
        cutoff = (now or datetime.now()) - timedelta(days=TRASH_RETENTION_DAYS)
        purged: list[str] = []
        pattern = re.compile(r"story_\d+__(\d{8}_\d{6}_\d+)$")
        for child in trash_dir.iterdir():
            match = pattern.fullmatch(child.name)
            if not child.is_dir() or not match:
                continue
            try:
                deleted_at = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S_%f")
            except ValueError:
                continue
            resolved = child.resolve()
            if resolved.parent != trash_dir.resolve():
                continue
            if deleted_at <= cutoff:
                shutil.rmtree(resolved)
                purged.append(child.name)
        return purged

    def restore_story(self, trash_key: str) -> None:
        """Restore a trashed story if its original ID is not currently in use."""
        match = re.fullmatch(r"(story_\d+)__\d{8}_\d{6}_\d+", trash_key)
        if not match or Path(trash_key).name != trash_key:
            raise ValueError(f"Invalid trash key: {trash_key!r}")
        story_id = match.group(1)
        trash_root = (self.projects_dir / ".trash" / trash_key).resolve()
        expected_trash_dir = (self.projects_dir / ".trash").resolve()
        if trash_root.parent != expected_trash_dir:
            raise ValueError("Trash entry must be directly inside Projects/.trash.")
        if not trash_root.is_dir() or not (trash_root / "project.json").is_file():
            raise FileNotFoundError(f"Trashed story not found: {trash_key}")
        destination = self.projects_dir / story_id
        if destination.exists():
            raise FileExistsError(f"A story with ID {story_id} already exists.")
        shutil.move(str(trash_root), str(destination))

    def preview_image_path(self, story_id: str, item: ContentItem) -> Path:
        return self.get_story_paths(story_id)["preview_dir"] / item.image_filename

    def preview_audio_path(self, story_id: str, item: ContentItem) -> Path:
        return self.get_story_paths(story_id)["preview_dir"] / item.audio_filename

    def check_export_readiness(
        self, project: StoryProject, target_edit_dir: Path | None = None
    ) -> dict:
        paths = self.get_story_paths(project.story_id)
        target_dir = Path(target_edit_dir) if target_edit_dir is not None else paths["edit_dir"]
        missing_images: list[str] = []
        missing_audios: list[str] = []
        conflicts: list[str] = []
        for item in project.items:
            for filename, missing_list in (
                (item.image_filename, missing_images),
                (item.audio_filename, missing_audios),
            ):
                if not (paths["preview_dir"] / filename).is_file():
                    missing_list.append(filename)
                elif (target_dir / filename).exists():
                    conflicts.append(filename)
        return {
            "missing_images": missing_images,
            "missing_audios": missing_audios,
            "ready": not missing_images and not missing_audios,
            "target_dir": target_dir,
            "existing_conflicts": conflicts,
        }

    def export_to_edit(
        self,
        project: StoryProject,
        target_edit_dir: Path | None = None,
        overwrite: bool = True,
    ) -> list[Path]:
        readiness = self.check_export_readiness(project, target_edit_dir)
        if not readiness["ready"]:
            missing = readiness["missing_images"] + readiness["missing_audios"]
            raise FileNotFoundError("Missing preview files: " + ", ".join(missing))
        if not overwrite and readiness["existing_conflicts"]:
            raise FileExistsError(
                "Files already exist in target directory: "
                + ", ".join(readiness["existing_conflicts"])
            )
        target_dir = readiness["target_dir"]
        target_dir.mkdir(parents=True, exist_ok=True)
        preview_dir = self.get_story_paths(project.story_id)["preview_dir"]
        exported: list[Path] = []
        for item in project.items:
            for filename in (item.image_filename, item.audio_filename):
                destination = target_dir / filename
                shutil.copy2(preview_dir / filename, destination)
                exported.append(destination)
        return exported

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path


@dataclass
class ProjectConfig:
    game_3ds: str = ""
    work_root: str = ""
    mod_game_root: str = ""
    title_id: str = ""
    main_app: str = ""

    @property
    def work_dir(self) -> Path:
        base = Path(self.work_root) if self.work_root else Path()
        return base if base.name.lower() == "3ds_work" else base / "3DS_WORK"

    @property
    def romfs_dir(self) -> Path:
        return self.work_dir / "main" / "romfs"

    @property
    def exefs_dir(self) -> Path:
        return self.work_dir / "main" / "exefs"

    @property
    def mod_romfs_dir(self) -> Path:
        return Path(self.mod_game_root) / "romfs"

    @property
    def mod_exefs_dir(self) -> Path:
        return Path(self.mod_game_root) / "exefs"

    @property
    def config_path(self) -> Path:
        return self.work_dir / "island_days_project.json"

    def save(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "ProjectConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(**{key: data.get(key, "") for key in cls.__dataclass_fields__})

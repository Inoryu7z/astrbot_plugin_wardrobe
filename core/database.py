import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import aiosqlite
from contextlib import asynccontextmanager

from astrbot.api import logger

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS images (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    style TEXT DEFAULT '[]',
    clothing_type TEXT DEFAULT '',
    exposure_level TEXT DEFAULT '',
    scene TEXT DEFAULT '[]',
    atmosphere TEXT DEFAULT '[]',
    pose_type TEXT DEFAULT '',
    body_orientation TEXT DEFAULT '',
    dynamic_level TEXT DEFAULT '',
    action_style TEXT DEFAULT '[]',
    shot_size TEXT DEFAULT '',
    camera_angle TEXT DEFAULT '',
    expression TEXT DEFAULT '',
    color_tone TEXT DEFAULT '',
    composition TEXT DEFAULT '',
    background TEXT DEFAULT '',
    description TEXT DEFAULT '',
    user_tags TEXT DEFAULT '',
    exposure_features TEXT DEFAULT '[]',
    key_features TEXT DEFAULT '[]',
    prop_objects TEXT DEFAULT '[]',
    allure_features TEXT DEFAULT '[]',
    body_focus TEXT DEFAULT '[]',
    image_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    persona TEXT DEFAULT '',
    created_by TEXT DEFAULT '',
    favorite TEXT DEFAULT 'none',
    perfect INTEGER DEFAULT 0,
    use_count INTEGER DEFAULT 0,
    ref_use_count INTEGER DEFAULT 0,
    file_hash TEXT DEFAULT '',
    ref_strength TEXT DEFAULT 'style',
    ref_strength_reason TEXT DEFAULT '',
    last_used_at TEXT DEFAULT '',
    ai_prompt TEXT DEFAULT '',
    analyzed INTEGER DEFAULT 1
);
"""

_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_category ON images(category);
CREATE INDEX IF NOT EXISTS idx_exposure_level ON images(exposure_level);
CREATE INDEX IF NOT EXISTS idx_style ON images(style);
CREATE INDEX IF NOT EXISTS idx_scene ON images(scene);
CREATE INDEX IF NOT EXISTS idx_favorite ON images(favorite);
CREATE INDEX IF NOT EXISTS idx_perfect ON images(perfect);
CREATE INDEX IF NOT EXISTS idx_file_hash ON images(file_hash);
"""

_CREATE_IMAGE_USAGE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS image_usage (
    image_id TEXT NOT NULL,
    persona TEXT NOT NULL,
    use_count INTEGER DEFAULT 0,
    last_used_at TEXT DEFAULT '',
    PRIMARY KEY (image_id, persona)
);
CREATE INDEX IF NOT EXISTS idx_image_usage_persona ON image_usage(persona);
CREATE INDEX IF NOT EXISTS idx_image_usage_image ON image_usage(image_id);
"""

_CREATE_SCHEMA_VERSION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    name TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
"""

_CREATE_VIDEOS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    source_image_id TEXT NOT NULL,
    video_path TEXT NOT NULL,
    provider_id TEXT DEFAULT '',
    tier TEXT DEFAULT 'normal',
    user_thoughts TEXT DEFAULT '',
    generated_prompt TEXT DEFAULT '',
    persona TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    error_message TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (source_image_id) REFERENCES images(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_videos_source ON videos(source_image_id);
CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);
CREATE INDEX IF NOT EXISTS idx_videos_persona ON videos(persona);
"""

_CREATE_ASSETS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY,
    short_tag TEXT DEFAULT '',
    description TEXT DEFAULT '',
    user_note TEXT DEFAULT '',
    image_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_UPDATABLE_VIDEO_FIELDS = frozenset({
    "video_path", "video_url", "provider_id", "tier", "user_thoughts",
    "generated_prompt", "persona", "status", "error_message",
})

_UPDATABLE_FIELDS = frozenset({
    "category", "style", "clothing_type", "exposure_level", "persona",
    "scene", "atmosphere", "pose_type", "body_orientation",
    "dynamic_level", "action_style", "shot_size", "camera_angle",
    "expression", "color_tone", "composition", "background",
    "description", "user_tags", "exposure_features", "key_features", "prop_objects", "allure_features", "body_focus",
    "image_path", "updated_at", "favorite", "perfect", "file_hash",
    "ref_strength",
    "ref_strength_reason",
    "daily_selfie_use_count",
    "ai_prompt",
    "ai_comment",
    "analyzed",
})

# 「覆盖导入」允许被备份改写的字段：全部是分析产物（重分析后要同步到别的库的就是这些）。
# 刻意**不含** favorite / use_count / daily_selfie_use_count / image_path / persona /
# created_at / created_by —— 收藏与热度是本地状态、图片路径与人格是本地组织方式，
# 不该被另一个库的备份改掉。
_OVERWRITE_FIELDS = (
    "category", "style", "clothing_type", "exposure_level", "scene", "atmosphere",
    "pose_type", "body_orientation", "dynamic_level", "action_style", "shot_size",
    "camera_angle", "expression", "color_tone", "composition", "background",
    "description", "user_tags", "exposure_features", "key_features", "prop_objects",
    "allure_features", "body_focus", "ref_strength", "ref_strength_reason",
    "ai_prompt", "ai_comment", "updated_at",
)
_JSON_LIST_FIELDS = frozenset({
    "style", "scene", "atmosphere", "action_style",
    "exposure_features", "key_features", "prop_objects", "allure_features", "body_focus",
})


def overwrite_values(rec: dict[str, Any]) -> tuple:
    """按 _OVERWRITE_FIELDS 取值并做与插入一致的 JSON 归一化。"""
    vals: list[Any] = []
    for f in _OVERWRITE_FIELDS:
        v = rec.get(f)
        if f in _JSON_LIST_FIELDS:
            v = v if isinstance(v, str) else json.dumps(v or [], ensure_ascii=False)
        elif v is None:
            v = ""
        vals.append(v)
    return tuple(vals)


class WardrobeDatabase:
    def __init__(self, data_dir: Path):
        self.db_path = data_dir / "wardrobe.db"
        self._lock = asyncio.Lock()

    @staticmethod
    def _wb_charlen(value) -> int:
        """SQL 自定义函数：按 Unicode 字符数计算长度（SQLite 内置 length() 只算字节）。"""
        return len(value) if isinstance(value, str) else 0

    @asynccontextmanager
    async def _connect(self):
        """建立连接并注册 wb_charlen() 自定义函数（用于按字符数过滤 description）。"""
        db = await aiosqlite.connect(self.db_path)
        try:
            await db.create_function("wb_charlen", 1, WardrobeDatabase._wb_charlen)
            yield db
        finally:
            await db.close()

    async def init(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.executescript(_CREATE_TABLE_SQL)
                for col, default in [
                    ("persona", "TEXT DEFAULT ''"),
                    ("created_by", "TEXT DEFAULT ''"),
                    ("user_tags", "TEXT DEFAULT ''"),
                    ("exposure_features", "TEXT DEFAULT '[]'"),
                    ("key_features", "TEXT DEFAULT '[]'"),
                    ("prop_objects", "TEXT DEFAULT '[]'"),
                    ("allure_features", "TEXT DEFAULT '[]'"),
                    ("body_focus", "TEXT DEFAULT '[]'"),
                    ("favorite", "TEXT DEFAULT 'none'"),
                    ("use_count", "INTEGER DEFAULT 0"),
                    ("ref_use_count", "INTEGER DEFAULT 0"),
                    ("file_hash", "TEXT DEFAULT ''"),
                    ("ref_strength", "TEXT DEFAULT 'style'"),
                    ("ref_strength_reason", "TEXT DEFAULT ''"),
                    ("last_used_at", "TEXT DEFAULT ''"),
                    ("daily_selfie_use_count", "INTEGER DEFAULT 0"),
                    ("ai_prompt", "TEXT DEFAULT ''"),
                    ("ai_comment", "TEXT DEFAULT ''"),
                    ("analyzed", "INTEGER DEFAULT 1"),
                    ("perfect", "INTEGER DEFAULT 0"),
                ]:
                    try:
                        await db.execute(f"ALTER TABLE images ADD COLUMN {col} {default}")
                    except Exception:
                        pass
                await db.executescript(_CREATE_INDEX_SQL)
                await db.executescript(_CREATE_IMAGE_USAGE_TABLE_SQL)
                await db.executescript(_CREATE_SCHEMA_VERSION_TABLE_SQL)
                await db.executescript(_CREATE_VIDEOS_TABLE_SQL)
                await db.executescript(_CREATE_ASSETS_TABLE_SQL)
                for col, default in [
                    ("video_url", "TEXT DEFAULT ''"),
                ]:
                    try:
                        await db.execute(f"ALTER TABLE videos ADD COLUMN {col} {default}")
                    except Exception:
                        pass

                # v2.9.3 迁移：按人格独立热度，旧 use_count 全部归零（仅执行一次）
                await self._run_migration(db, "v2_9_3_use_count_reset", [
                    "UPDATE images SET use_count = 0 WHERE COALESCE(use_count, 0) != 0",
                ])

                # v2.9.4 迁移：images.use_count / last_used_at 与 image_usage 表重新同步
                # 解决 v2.9.3 引入的 WebUI 显示/排序失效问题（按人格递增时同步更新 images 表）
                await self._run_migration(db, "v2_9_4_use_count_resync", [
                    "UPDATE images SET use_count = COALESCE((SELECT SUM(use_count) FROM image_usage WHERE image_usage.image_id = images.id), 0)",
                    "UPDATE images SET last_used_at = COALESCE((SELECT MAX(last_used_at) FROM image_usage WHERE image_usage.image_id = images.id), '')",
                ])

                # v3.2.3 迁移：停用「无感」标记，存量 meh 一律置为无标记
                await self._run_migration(db, "v3_2_3_drop_meh", [
                    "UPDATE images SET favorite = 'none' WHERE COALESCE(favorite, 'none') = 'meh'",
                ])

                await db.commit()
        logger.info("[Wardrobe] 数据库初始化完成")

    @staticmethod
    async def _run_migration(db, name: str, statements: list[str]) -> None:
        """幂等迁移：仅在 schema_version 表中无该 name 记录时执行。"""
        cursor = await db.execute(
            "SELECT 1 FROM schema_version WHERE name = ?", (name,)
        )
        if await cursor.fetchone():
            return
        try:
            for stmt in statements:
                await db.execute(stmt)
            await db.execute(
                "INSERT INTO schema_version (name, applied_at) VALUES (?, ?)",
                (name, datetime.now(timezone.utc).isoformat()),
            )
            logger.info("[Wardrobe] 迁移已执行: %s", name)
        except Exception as exc:
            logger.warning("[Wardrobe] 迁移 %s 失败: %s", name, exc)

    async def add_image(
        self,
        *,
        category: str,
        style: list[str],
        clothing_type: str,
        exposure_level: str,
        scene: list[str],
        atmosphere: list[str],
        pose_type: str,
        body_orientation: str,
        dynamic_level: str,
        action_style: list[str],
        shot_size: str,
        camera_angle: str,
        expression: str,
        color_tone: str,
        composition: str,
        background: str,
        description: str,
        user_tags: str = "",
        exposure_features: list[str] | None = None,
        key_features: list[str] | None = None,
        prop_objects: list[str] | None = None,
        allure_features: list[str] | None = None,
        body_focus: list[str] | None = None,
        persona: str = "",
        image_path: str,
        created_by: str = "",
        file_hash: str = "",
        ref_strength: str = "style",
        ref_strength_reason: str = "",
        ai_prompt: str = "",
        ai_comment: str = "",
        analyzed: int = 1,
    ) -> str:
        now = datetime.now(timezone.utc).isoformat()
        image_id = str(uuid.uuid4())
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """INSERT INTO images (
                        id, category, style, clothing_type, exposure_level,
                        scene, atmosphere, pose_type, body_orientation,
                        dynamic_level, action_style, shot_size, camera_angle,
                        expression, color_tone, composition, background,
                        description, user_tags, exposure_features, key_features, prop_objects, allure_features, body_focus,
                        persona, image_path, created_at, updated_at, created_by, favorite, use_count, file_hash, ref_strength, ref_strength_reason, ai_prompt, ai_comment, analyzed
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        image_id,
                        category,
                        json.dumps(style, ensure_ascii=False),
                        clothing_type,
                        exposure_level,
                        json.dumps(scene, ensure_ascii=False),
                        json.dumps(atmosphere, ensure_ascii=False),
                        pose_type,
                        body_orientation,
                        dynamic_level,
                        json.dumps(action_style, ensure_ascii=False),
                        shot_size,
                        camera_angle,
                        expression,
                        color_tone,
                        composition,
                        background,
                        description,
                        user_tags,
                        json.dumps(exposure_features or [], ensure_ascii=False),
                        json.dumps(key_features or [], ensure_ascii=False),
                        json.dumps(prop_objects or [], ensure_ascii=False),
                        json.dumps(allure_features or [], ensure_ascii=False),
                        json.dumps(body_focus or [], ensure_ascii=False),
                        persona,
                        image_path,
                        now,
                        now,
                        created_by,
                        "none",
                        0,
                        file_hash,
                        ref_strength,
                        ref_strength_reason,
                        ai_prompt,
                        ai_comment,
                        int(analyzed),
                    ),
                )
                await db.commit()
        return image_id

    async def get_image(self, image_id: str) -> Optional[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM images WHERE id = ?", (image_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return None
                return self._row_to_dict(row)

    async def get_image_by_hash(self, file_hash: str) -> Optional[dict[str, Any]]:
        if not file_hash:
            return None
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM images WHERE file_hash = ? LIMIT 1", (file_hash,)
            ) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return None
                return self._row_to_dict(row)

    async def get_perfect_ids(self) -> set[str]:
        """打了「完美」标记的图片 id 集合（取图加权时用）。"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id FROM images WHERE COALESCE(perfect, 0) = 1"
            ) as cursor:
                return {row[0] async for row in cursor}

    async def update_image(self, image_id: str, **kwargs) -> bool:
        if not kwargs:
            return False
        # 完美标签联动：完美只建立在收藏之上（先收藏才能打完美）。
        # 打完美自动补收藏；收藏被降级或取消时，完美跟着清掉——前提没了，标记不成立。
        if kwargs.get("perfect"):
            kwargs["favorite"] = "favorite"
        elif "favorite" in kwargs and kwargs["favorite"] != "favorite":
            kwargs["perfect"] = 0
        kwargs["updated_at"] = datetime.now(timezone.utc).isoformat()
        sets = []
        values = []
        for key, val in kwargs.items():
            if key not in _UPDATABLE_FIELDS:
                continue
            if isinstance(val, list):
                val = json.dumps(val, ensure_ascii=False)
            sets.append(f"{key} = ?")
            values.append(val)
        if not sets:
            return False
        values.append(image_id)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    f"UPDATE images SET {', '.join(sets)} WHERE id = ?",
                    values,
                )
                await db.commit()
        return True

    async def delete_image(self, image_id: str) -> bool:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cursor = await db.execute(
                    "DELETE FROM images WHERE id = ?", (image_id,)
                )
                # 同步清理按人格热度记录，避免孤儿数据
                await db.execute(
                    "DELETE FROM image_usage WHERE image_id = ?", (image_id,)
                )
                await db.commit()
                return cursor.rowcount > 0

    async def mark_used(self, image_id: str) -> None:
        """只记「最近被取过」，不动热度、不写按人格记录。

        冷却账本要用 last_used_at，而 increment_use_count_by_persona 在人格为空时
        直接 return（空人格不记热度），空人格取图后 last_used_at 不会更新、冷却失效。
        ref_use_count 是参考图专用计数：不依赖人格、不参与 WebUI 热度展示，
        只给拍照取图的长期使用惩罚做账本，空人格也照常累加。
        """
        now = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    UPDATE images
                    SET last_used_at = ?,
                        ref_use_count = COALESCE(ref_use_count, 0) + 1
                    WHERE id = ?
                    """,
                    (now, image_id),
                )
                await db.commit()

    async def increment_use_count_by_persona(
        self, image_id: str, persona: str
    ) -> None:
        """按人格独立记录热度。persona 为空时不记录（空人格不记热度）。

        同时同步更新 images.use_count / images.last_used_at，
        以保证 WebUI 显示与排序（热度优先 / 最近调用）可用。
        images.use_count 是跨人格的总热度（image_usage SUM 的镜像）。
        """
        if not persona or not persona.strip():
            return
        persona = persona.strip()
        now = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    INSERT INTO image_usage (image_id, persona, use_count, last_used_at)
                    VALUES (?, ?, 1, ?)
                    ON CONFLICT(image_id, persona) DO UPDATE SET
                        use_count = COALESCE(image_usage.use_count, 0) + 1,
                        last_used_at = ?
                    """,
                    (image_id, persona, now, now),
                )
                # 同步镜像到 images 表，保持 WebUI 显示/排序可用
                await db.execute(
                    """
                    UPDATE images
                    SET use_count = COALESCE(
                            (SELECT SUM(use_count) FROM image_usage WHERE image_usage.image_id = images.id),
                            0
                        ),
                        last_used_at = ?
                    WHERE id = ?
                    """,
                    (now, image_id),
                )
                await db.commit()

    async def get_use_counts_by_persona(
        self, image_ids: list[str], persona: str
    ) -> dict[str, int]:
        """批量查某人格下多个图片的 use_count。persona 为空时返回空 dict。"""
        if not persona or not persona.strip() or not image_ids:
            return {}
        persona = persona.strip()
        placeholders = ",".join("?" for _ in image_ids)
        params = [persona] + image_ids
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cursor = await db.execute(
                    f"SELECT image_id, use_count FROM image_usage WHERE persona = ? AND image_id IN ({placeholders})",
                    params,
                )
                rows = await cursor.fetchall()
        return {row[0]: int(row[1] or 0) for row in rows}

    async def batch_clear_use_counts(self, image_ids: list[str]) -> int:
        """批量清除指定图片的热度（所有人格）。返回实际清除热度的图片数量。"""
        if not image_ids:
            return 0
        placeholders = ",".join("?" for _ in image_ids)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    f"DELETE FROM image_usage WHERE image_id IN ({placeholders})",
                    image_ids,
                )
                cursor = await db.execute(
                    f"UPDATE images SET use_count = 0, ref_use_count = 0, last_used_at = '' WHERE id IN ({placeholders}) AND (COALESCE(use_count, 0) != 0 OR COALESCE(ref_use_count, 0) != 0)",
                    image_ids,
                )
                await db.commit()
                return cursor.rowcount

    async def increment_daily_selfie_use_count(self, image_id: str) -> None:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "UPDATE images SET daily_selfie_use_count = COALESCE(daily_selfie_use_count, 0) + 1 WHERE id = ?",
                    (image_id,),
                )
                await db.commit()

    async def decay_daily_selfie_use_counts(self, amount: int = 1) -> int:
        if amount <= 0:
            return 0
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cursor = await db.execute(
                    "UPDATE images SET daily_selfie_use_count = MAX(0, COALESCE(daily_selfie_use_count, 0) - ?) WHERE COALESCE(daily_selfie_use_count, 0) > 0",
                    (amount,),
                )
                await db.commit()
                return cursor.rowcount

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _build_search_conditions(
        *,
        category: Optional[str] = None,
        exposure_level: Optional[str] = None,
        style: Optional[list[str]] = None,
        scene: Optional[list[str]] = None,
        atmosphere: Optional[list[str]] = None,
        pose_type: Optional[str] = None,
        body_focus: Optional[list[str]] = None,
        persona: str = "",
        exclude_persona: str = "",
        shot_size: Optional[str] = None,
        keywords: Optional[list[str]] = None,
        favorite: Optional[str] = None,
        ref_strength: Optional[str] = None,
        desc_max_len: Optional[int] = None,
        unanalyzed: Optional[bool] = None,
        perfect: Optional[bool] = None,
    ) -> tuple[list[str], list[Any]]:
        conditions = []
        params: list[Any] = []

        # 【暂时停用 2026-10-02】描述长度筛选：功能保留但不再启用，前端入口已注释（index.html「描述长度」）。
        # 恢复时取消下面注释，并恢复 index.html / app.js 中的 descLenFilter 相关代码。
        # if desc_max_len is not None:
        #     conditions.append("wb_charlen(COALESCE(description, '')) < ?")
        #     params.append(int(desc_max_len))

        if unanalyzed:
            # 仅看未分析的图（批量存图时勾选了「跳过模型分析」，analyzed=0）
            conditions.append("COALESCE(analyzed, 1) = 0")

        if category:
            conditions.append("category = ?")
            params.append(category)

        if exposure_level:
            conditions.append("exposure_level = ?")
            params.append(exposure_level)

        if pose_type:
            conditions.append("pose_type LIKE ? ESCAPE '\\'")
            params.append(f'%{WardrobeDatabase._escape_like(pose_type)}%')

        if persona is not None:
            if persona == "":
                conditions.append("(persona = '' OR persona IS NULL)")
            else:
                conditions.append("persona = ?")
                params.append(persona)

        if exclude_persona:
            conditions.append("persona != ?")
            params.append(exclude_persona)

        if shot_size:
            conditions.append("shot_size = ?")
            params.append(shot_size)

        for field, values in (("style", style), ("scene", scene), ("atmosphere", atmosphere)):
            if values:
                field_conds = []
                for v in values:
                    field_conds.append(f"{field} LIKE ? ESCAPE '\\'")
                    params.append(f'%{WardrobeDatabase._escape_like(v)}%')
                conditions.append(f"({' OR '.join(field_conds)})")

        if body_focus:
            bf_conds = []
            for v in body_focus:
                bf_conds.append("body_focus LIKE ? ESCAPE '\\'")
                params.append(f'%{WardrobeDatabase._escape_like(v)}%')
            conditions.append(f"({' OR '.join(bf_conds)})")

        if favorite and favorite in ("favorite", "like"):
            conditions.append("favorite = ?")
            params.append(favorite)

        if perfect:
            conditions.append("COALESCE(perfect, 0) = 1")

        if ref_strength:
            conditions.append("ref_strength = ?")
            params.append(ref_strength)

        if keywords:
            kw_conds = []
            for kw in keywords:
                escaped = WardrobeDatabase._escape_like(kw)
                kw_conds.append(
                    "(description LIKE ? ESCAPE '\\' OR user_tags LIKE ? ESCAPE '\\' "
                    "OR exposure_features LIKE ? ESCAPE '\\' OR key_features LIKE ? ESCAPE '\\' "
                    "OR prop_objects LIKE ? ESCAPE '\\' OR allure_features LIKE ? ESCAPE '\\' "
                    "OR body_focus LIKE ? ESCAPE '\\')"
                )
                params.append(f'%{escaped}%')
                params.append(f'%{escaped}%')
                params.append(f'%{escaped}%')
                params.append(f'%{escaped}%')
                params.append(f'%{escaped}%')
                params.append(f'%{escaped}%')
                params.append(f'%{escaped}%')
            conditions.append(f"({' AND '.join(kw_conds)})")

        return conditions, params

    async def search_images(
        self,
        *,
        category: Optional[str] = None,
        exposure_level: Optional[str] = None,
        style: Optional[list[str]] = None,
        scene: Optional[list[str]] = None,
        atmosphere: Optional[list[str]] = None,
        pose_type: Optional[str] = None,
        body_focus: Optional[list[str]] = None,
        persona: Optional[str] = None,
        exclude_persona: str = "",
        shot_size: Optional[str] = None,
        favorite: Optional[str] = None,
        perfect: Optional[bool] = None,
        ref_strength: Optional[str] = None,
        desc_max_len: Optional[int] = None,
        unanalyzed: Optional[bool] = None,
        sort_by: str = "created_at",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        conditions, params = self._build_search_conditions(
            category=category, exposure_level=exposure_level,
            style=style, scene=scene, atmosphere=atmosphere,
            pose_type=pose_type, body_focus=body_focus,
            persona=persona, exclude_persona=exclude_persona,
            shot_size=shot_size, favorite=favorite,
            ref_strength=ref_strength, desc_max_len=desc_max_len,
            unanalyzed=unanalyzed, perfect=perfect,
        )

        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)

        params.append(limit)
        params.append(offset)

        if sort_by == "use_count":
            order_clause = "use_count DESC, created_at DESC, id DESC"
        elif sort_by == "favorite":
            order_clause = "CASE favorite WHEN 'favorite' THEN 1 WHEN 'like' THEN 2 ELSE 3 END, created_at DESC, id DESC"
        elif sort_by == "last_used_at":
            order_clause = "COALESCE(last_used_at, '') DESC, created_at DESC, id DESC"
        elif sort_by == "random":
            order_clause = "RANDOM()"
        else:
            order_clause = "created_at DESC, id DESC"

        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT * FROM images {where_clause} ORDER BY {order_clause} LIMIT ? OFFSET ?"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_dict(row) for row in rows]

    async def search_count(
        self,
        *,
        category: Optional[str] = None,
        exposure_level: Optional[str] = None,
        style: Optional[list[str]] = None,
        scene: Optional[list[str]] = None,
        atmosphere: Optional[list[str]] = None,
        pose_type: Optional[str] = None,
        body_focus: Optional[list[str]] = None,
        persona: Optional[str] = None,
        exclude_persona: str = "",
        shot_size: Optional[str] = None,
        favorite: Optional[str] = None,
        perfect: Optional[bool] = None,
        ref_strength: Optional[str] = None,
        desc_max_len: Optional[int] = None,
        unanalyzed: Optional[bool] = None,
    ) -> int:
        conditions, params = self._build_search_conditions(
            category=category, exposure_level=exposure_level,
            style=style, scene=scene, atmosphere=atmosphere,
            pose_type=pose_type, body_focus=body_focus,
            persona=persona, exclude_persona=exclude_persona,
            shot_size=shot_size, favorite=favorite,
            ref_strength=ref_strength, desc_max_len=desc_max_len,
            unanalyzed=unanalyzed, perfect=perfect,
        )

        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)

        async with self._connect() as db:
            async with db.execute(f"SELECT COUNT(*) FROM images {where_clause}", params) as cursor:
                return (await cursor.fetchone())[0]

    async def search_by_description(
        self,
        *,
        keywords: list[str],
        category: Optional[str] = None,
        persona: Optional[str] = None,
        exclude_persona: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        conditions, params = self._build_search_conditions(
            category=category, persona=persona,
            exclude_persona=exclude_persona, keywords=keywords,
        )

        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)

        params.append(limit)
        params.append(offset)

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT * FROM images {where_clause} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                results = [self._row_to_dict(row) for row in rows]

        if results:
            return results

        bigram_groups = self._bigram_decompose_grouped(keywords)
        if bigram_groups:
            results = await self._search_with_grouped_keywords(
                bigram_groups, category=category, persona=persona,
                exclude_persona=exclude_persona, limit=limit, offset=offset,
            )
            if results:
                return results

        truncate_groups = self._progressive_truncate_grouped(keywords)
        if truncate_groups:
            results = await self._search_with_grouped_keywords(
                truncate_groups, category=category, persona=persona,
                exclude_persona=exclude_persona, limit=limit, offset=offset,
            )
            if results:
                return results

        char_groups = self._char_and_grouped(keywords)
        if char_groups:
            results = await self._search_with_grouped_keywords(
                char_groups, category=category, persona=persona,
                exclude_persona=exclude_persona, limit=limit, offset=offset,
            )
            if results:
                return results

        return []

    async def _search_with_grouped_keywords(
        self,
        groups: list[list[str]],
        *,
        category: Optional[str] = None,
        persona: Optional[str] = None,
        exclude_persona: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        base_conditions, base_params = self._build_search_conditions(
            category=category, persona=persona,
            exclude_persona=exclude_persona, keywords=None,
        )

        for group in groups:
            group_conds = []
            for variant in group:
                escaped = WardrobeDatabase._escape_like(variant)
                group_conds.append(
                    "(description LIKE ? ESCAPE '\\' OR user_tags LIKE ? ESCAPE '\\' "
                    "OR exposure_features LIKE ? ESCAPE '\\' OR key_features LIKE ? ESCAPE '\\' "
                    "OR prop_objects LIKE ? ESCAPE '\\' OR allure_features LIKE ? ESCAPE '\\' "
                    "OR body_focus LIKE ? ESCAPE '\\')"
                )
                for _ in range(7):
                    base_params.append(f'%{escaped}%')
            base_conditions.append(f"({' OR '.join(group_conds)})")

        where_clause = ""
        if base_conditions:
            where_clause = "WHERE " + " AND ".join(base_conditions)
        base_params.append(limit)
        base_params.append(offset)

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT * FROM images {where_clause} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
            async with db.execute(sql, base_params) as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_dict(row) for row in rows]

    @staticmethod
    def _bigram_decompose_grouped(keywords: list[str]) -> list[list[str]]:
        groups: list[list[str]] = []
        for kw in keywords:
            if len(kw) <= 1:
                continue
            elif len(kw) == 2:
                groups.append([kw])
            else:
                bigrams = [kw[i:i + 2] for i in range(len(kw) - 1)]
                groups.append(bigrams)
        return groups

    @staticmethod
    def _progressive_truncate_grouped(keywords: list[str]) -> list[list[str]]:
        groups: list[list[str]] = []
        for kw in keywords:
            if len(kw) <= 2:
                continue
            variants = []
            for i in range(len(kw) - 1, 0, -1):
                truncated = kw[:i]
                if truncated:
                    variants.append(truncated)
            if variants:
                groups.append(variants)
        return groups

    @staticmethod
    def _char_and_grouped(keywords: list[str]) -> list[list[str]]:
        groups: list[list[str]] = []
        for kw in keywords:
            if len(kw) <= 1:
                continue
            chars = list(kw)
            groups.append(chars)
        return groups

    async def get_tag_distribution(
        self,
        *,
        category: Optional[str] = None,
        persona: Optional[str] = None,
        favorite: Optional[str] = None,
    ) -> dict[str, Any]:
        conditions = []
        params: list[Any] = []
        if category:
            conditions.append("category = ?")
            params.append(category)
        if persona:
            conditions.append("persona = ?")
            params.append(persona)
        if favorite and favorite in ("favorite", "like"):
            conditions.append("favorite = ?")
            params.append(favorite)
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)

        style_counts: dict[str, int] = {}
        scene_counts: dict[str, int] = {}
        atmosphere_counts: dict[str, int] = {}
        shot_size_counts: dict[str, int] = {}
        total = 0

        async with aiosqlite.connect(self.db_path) as db:
            sql = f"SELECT style, scene, atmosphere, shot_size FROM images {where_clause}"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
            total = len(rows)
            for row in rows:
                style_raw, scene_raw, atmo_raw, shot_raw = row
                for field_raw, counter in [
                    (style_raw, style_counts),
                    (scene_raw, scene_counts),
                    (atmo_raw, atmosphere_counts),
                ]:
                    if not field_raw:
                        continue
                    try:
                        tags = json.loads(field_raw) if isinstance(field_raw, str) else field_raw
                    except (json.JSONDecodeError, TypeError):
                        tags = [field_raw] if field_raw else []
                    if isinstance(tags, str):
                        tags = [tags]
                    for t in tags:
                        t = str(t).strip()
                        if t:
                            counter[t] = counter.get(t, 0) + 1
                if shot_raw:
                    s = str(shot_raw).strip()
                    if s:
                        shot_size_counts[s] = shot_size_counts.get(s, 0) + 1

        return {
            "total": total,
            "style": style_counts,
            "scene": scene_counts,
            "atmosphere": atmosphere_counts,
            "shot_size": shot_size_counts,
        }

    async def get_timeline(
        self,
        *,
        category: Optional[str] = None,
        persona: Optional[str] = None,
        favorite: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        conditions = []
        params: list[Any] = []
        if category:
            conditions.append("category = ?")
            params.append(category)
        if persona:
            conditions.append("persona = ?")
            params.append(persona)
        if favorite and favorite in ("favorite", "like"):
            conditions.append("favorite = ?")
            params.append(favorite)
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)

        async with aiosqlite.connect(self.db_path) as db:
            sql = f"SELECT DATE(created_at) AS day, COUNT(*) AS cnt FROM images {where_clause} GROUP BY day ORDER BY day"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()

        return [{"date": r[0], "count": r[1]} for r in rows if r[0]]

    async def get_stats(self) -> dict[str, Any]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT COUNT(*) FROM images") as cursor:
                total = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT category, COUNT(*) FROM images GROUP BY category"
            ) as cursor:
                category_counts = dict(await cursor.fetchall())
            async with db.execute(
                "SELECT exposure_level, COUNT(*) FROM images GROUP BY exposure_level"
            ) as cursor:
                exposure_counts = dict(await cursor.fetchall())
            async with db.execute("SELECT COUNT(*) FROM videos") as cursor:
                video_count = (await cursor.fetchone())[0]
        return {
            "total": total,
            "by_category": category_counts,
            "by_exposure": exposure_counts,
            "video_count": video_count,
        }

    async def list_images(
        self,
        *,
        category: Optional[str] = None,
        shot_size: Optional[str] = None,
        persona: Optional[str] = None,
        favorite: Optional[str] = None,
        perfect: Optional[bool] = None,
        ref_strength: Optional[str] = None,
        desc_max_len: Optional[int] = None,
        unanalyzed: Optional[bool] = None,
        sort_by: str = "created_at",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        conditions = []
        params: list[Any] = []
        # 【暂时停用 2026-10-02】描述长度筛选：保留参数与代码，条件不再生效（同 _build_search_conditions）。
        # if desc_max_len is not None:
        #     conditions.append("wb_charlen(COALESCE(description, '')) < ?")
        #     params.append(int(desc_max_len))
        if unanalyzed:
            # 仅看未分析的图（analyzed=0）
            conditions.append("COALESCE(analyzed, 1) = 0")
        if category:
            conditions.append("category = ?")
            params.append(category)
        if shot_size:
            conditions.append("shot_size = ?")
            params.append(shot_size)
        if persona is not None:
            if persona == "":
                conditions.append("(persona = '' OR persona IS NULL)")
            else:
                conditions.append("persona = ?")
                params.append(persona)
        if favorite and favorite in ("favorite", "like"):
            conditions.append("favorite = ?")
            params.append(favorite)
        if perfect:
            conditions.append("COALESCE(perfect, 0) = 1")
        if ref_strength:
            conditions.append("ref_strength = ?")
            params.append(ref_strength)
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
        params.extend([limit, offset])
        if sort_by == "use_count":
            order_clause = "use_count DESC, created_at DESC, id DESC"
        elif sort_by == "favorite":
            order_clause = "CASE favorite WHEN 'favorite' THEN 1 WHEN 'like' THEN 2 ELSE 3 END, created_at DESC, id DESC"
        elif sort_by == "last_used_at":
            order_clause = "COALESCE(last_used_at, '') DESC, created_at DESC, id DESC"
        elif sort_by == "random":
            order_clause = "RANDOM()"
        else:
            order_clause = "created_at DESC, id DESC"
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT * FROM images {where_clause} ORDER BY {order_clause} LIMIT ? OFFSET ?"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_dict(row) for row in rows]

    async def list_images_lightweight(
        self,
        *,
        category: Optional[str] = None,
        shot_size: Optional[str] = None,
        persona: Optional[str] = None,
        exclude_persona: str = "",
        favorite: Optional[str] = None,
        perfect: Optional[bool] = None,
        ref_strength: Optional[str] = None,
        desc_max_len: Optional[int] = None,
        unanalyzed: Optional[bool] = None,
        sort_by: str = "created_at",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        conditions = []
        params: list[Any] = []
        # 【暂时停用 2026-10-02】描述长度筛选：保留参数与代码，条件不再生效（同 _build_search_conditions）。
        # if desc_max_len is not None:
        #     conditions.append("wb_charlen(COALESCE(description, '')) < ?")
        #     params.append(int(desc_max_len))
        if unanalyzed:
            # 仅看未分析的图（analyzed=0）
            conditions.append("COALESCE(analyzed, 1) = 0")
        if category:
            conditions.append("category = ?")
            params.append(category)
        if shot_size:
            conditions.append("shot_size = ?")
            params.append(shot_size)
        if persona is not None:
            if persona == "":
                conditions.append("(persona = '' OR persona IS NULL)")
            else:
                conditions.append("persona = ?")
                params.append(persona)
        if exclude_persona:
            conditions.append("persona != ?")
            params.append(exclude_persona)
        if favorite and favorite in ("favorite", "like"):
            conditions.append("favorite = ?")
            params.append(favorite)
        if perfect:
            conditions.append("COALESCE(perfect, 0) = 1")
        if ref_strength:
            conditions.append("ref_strength = ?")
            params.append(ref_strength)
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
        params.extend([limit, offset])
        if sort_by == "use_count":
            order_clause = "use_count DESC, created_at DESC, id DESC"
        elif sort_by == "favorite":
            order_clause = "CASE favorite WHEN 'favorite' THEN 1 WHEN 'like' THEN 2 ELSE 3 END, created_at DESC, id DESC"
        elif sort_by == "last_used_at":
            order_clause = "COALESCE(last_used_at, '') DESC, created_at DESC, id DESC"
        elif sort_by == "random":
            order_clause = "RANDOM()"
        else:
            order_clause = "created_at DESC, id DESC"
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT id, category, style, persona, image_path, created_at, favorite, perfect, use_count, ref_strength, last_used_at FROM images {where_clause} ORDER BY {order_clause} LIMIT ? OFFSET ?"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                results = []
                for row in rows:
                    d = dict(row)
                    style_val = d.get("style")
                    if isinstance(style_val, str):
                        try:
                            d["style"] = json.loads(style_val)
                        except (json.JSONDecodeError, TypeError):
                            d["style"] = []
                    results.append(d)
                return results

    async def get_all_records(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM images") as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_dict(row) for row in rows]

    async def get_records_since(self, since_ts: str) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM images WHERE created_at > ?", (since_ts,)) as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_dict(row) for row in rows]

    async def get_failed_image_ids(self) -> list[str]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id FROM images WHERE description = '模型分析失败，无描述'"
            ) as cursor:
                rows = await cursor.fetchall()
                return [row[0] for row in rows]

    async def get_ids_by_filter(
        self,
        *,
        category: Optional[str] = None,
        persona: Optional[str] = None,
        style: Optional[list[str]] = None,
        exposure_level: Optional[str] = None,
        scene: Optional[list[str]] = None,
        atmosphere: Optional[list[str]] = None,
        shot_size: Optional[str] = None,
        favorite: Optional[str] = None,
        ref_strength: Optional[str] = None,
        desc_max_len: Optional[int] = None,
        unanalyzed: Optional[bool] = None,
        exclude_persona: str = "",
    ) -> list[str]:
        conditions, params = self._build_search_conditions(
            category=category, style=style, exposure_level=exposure_level,
            scene=scene, atmosphere=atmosphere,
            persona=persona or "", shot_size=shot_size, favorite=favorite, ref_strength=ref_strength,
            desc_max_len=desc_max_len, unanalyzed=unanalyzed,
            exclude_persona=exclude_persona,
        )
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
        async with self._connect() as db:
            sql = f"SELECT id FROM images {where_clause}"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                return [row[0] for row in rows]

    async def get_records_by_ids(self, image_ids: list[str]) -> list[dict[str, Any]]:
        if not image_ids:
            return []
        placeholders = ",".join("?" * len(image_ids))
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT * FROM images WHERE id IN ({placeholders})"
            async with db.execute(sql, image_ids) as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_dict(row) for row in rows]

    async def import_records(
        self,
        records: list[dict[str, Any]],
        skip_existing: bool = True,
        overwrite: bool = False,
    ) -> tuple[int, list[str]]:
        """导入备份里的图片记录。

        - 默认（skip_existing=True、overwrite=False）：已存在的 id **直接跳过**，字段一个都不动。
        - overwrite=True：已存在的 id 用备份里的**分析结果**覆盖更新（见 `_OVERWRITE_FIELDS`），
          收藏 / 热度 / 图片路径 / 人格 / 创建信息保留本地。

        返回 (新增条数, 被覆盖的 id 列表)。调用方拿到列表后要把这些 id 从向量索引里摘掉重建，
        否则检索用的还是旧描述（`index_existing_images()` 只补"不在映射里"的 id）。
        """
        existing_ids = set()
        if skip_existing or overwrite:
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute("SELECT id FROM images") as cursor:
                    async for row in cursor:
                        existing_ids.add(row[0])

        imported = 0
        overwritten: list[str] = []
        update_sql = "UPDATE images SET " + ", ".join(f"{f} = ?" for f in _OVERWRITE_FIELDS) + " WHERE id = ?"
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                for rec in records:
                    rid = rec.get("id")
                    if overwrite and rid in existing_ids:
                        try:
                            await db.execute(update_sql, overwrite_values(rec) + (rid,))
                            overwritten.append(rid)
                        except Exception as e:
                            logger.debug("[Wardrobe] 覆盖记录失败: id=%s error=%s", rid, e)
                        continue
                    if skip_existing and rid in existing_ids:
                        continue
                    try:
                        await db.execute(
                            """INSERT INTO images (
                                id, category, style, clothing_type, exposure_level,
                                scene, atmosphere, pose_type, body_orientation,
                                dynamic_level, action_style, shot_size, camera_angle,
                                expression, color_tone, composition, background,
                                description, user_tags, exposure_features, key_features, prop_objects, allure_features, body_focus,
                                persona, image_path, created_at, updated_at, created_by, favorite, perfect, use_count, file_hash, ref_strength, ref_strength_reason, daily_selfie_use_count, ai_prompt, ai_comment
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                rec.get("id", str(uuid.uuid4())),
                                rec.get("category", "人物"),
                                rec.get("style", "[]") if isinstance(rec.get("style"), str) else json.dumps(rec.get("style", []), ensure_ascii=False),
                                rec.get("clothing_type", ""),
                                rec.get("exposure_level", ""),
                                rec.get("scene", "[]") if isinstance(rec.get("scene"), str) else json.dumps(rec.get("scene", []), ensure_ascii=False),
                                rec.get("atmosphere", "[]") if isinstance(rec.get("atmosphere"), str) else json.dumps(rec.get("atmosphere", []), ensure_ascii=False),
                                rec.get("pose_type", ""),
                                rec.get("body_orientation", ""),
                                rec.get("dynamic_level", ""),
                                rec.get("action_style", "[]") if isinstance(rec.get("action_style"), str) else json.dumps(rec.get("action_style", []), ensure_ascii=False),
                                rec.get("shot_size", ""),
                                rec.get("camera_angle", ""),
                                rec.get("expression", ""),
                                rec.get("color_tone", ""),
                                rec.get("composition", ""),
                                rec.get("background", ""),
                                rec.get("description", ""),
                                rec.get("user_tags", ""),
                                rec.get("exposure_features", "[]") if isinstance(rec.get("exposure_features"), str) else json.dumps(rec.get("exposure_features", []), ensure_ascii=False),
                                rec.get("key_features", "[]") if isinstance(rec.get("key_features"), str) else json.dumps(rec.get("key_features", []), ensure_ascii=False),
                                rec.get("prop_objects", "[]") if isinstance(rec.get("prop_objects"), str) else json.dumps(rec.get("prop_objects", []), ensure_ascii=False),
                                rec.get("allure_features", "[]") if isinstance(rec.get("allure_features"), str) else json.dumps(rec.get("allure_features", []), ensure_ascii=False),
                                rec.get("body_focus", "[]") if isinstance(rec.get("body_focus"), str) else json.dumps(rec.get("body_focus", []), ensure_ascii=False),
                                rec.get("persona", ""),
                                rec.get("image_path", ""),
                                rec.get("created_at", datetime.now(timezone.utc).isoformat()),
                                rec.get("updated_at", datetime.now(timezone.utc).isoformat()),
                                rec.get("created_by", ""),
                                rec.get("favorite", "none"),
                                int(rec.get("perfect", 0) or 0),
                                rec.get("use_count", 0),
                                rec.get("file_hash", ""),
                                rec.get("ref_strength", "style"),
                                rec.get("ref_strength_reason", ""),
                                rec.get("daily_selfie_use_count", 0),
                                rec.get("ai_prompt", ""),
                                rec.get("ai_comment", ""),
                            ),
                        )
                        imported += 1
                    except Exception as e:
                        logger.debug("[Wardrobe] 导入记录跳过: id=%s error=%s", rec.get("id"), e)
                await db.commit()
        if overwritten:
            logger.info("[Wardrobe] 覆盖导入: 更新%d条记录（收藏与热度保留本地）", len(overwritten))
        return imported, overwritten

    @staticmethod
    def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
        d = dict(row)
        for key in ("style", "scene", "atmosphere", "action_style", "exposure_features", "key_features", "prop_objects", "allure_features", "body_focus"):
            val = d.get(key)
            if isinstance(val, str):
                try:
                    d[key] = json.loads(val)
                except (json.JSONDecodeError, TypeError):
                    d[key] = []
        return d

    async def add_video(
        self,
        *,
        source_image_id: str,
        video_path: str,
        provider_id: str = "",
        tier: str = "normal",
        user_thoughts: str = "",
        generated_prompt: str = "",
        persona: str = "",
        status: str = "pending",
        video_url: str = "",
    ) -> str:
        now = datetime.now(timezone.utc).isoformat()
        video_id = str(uuid.uuid4())
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """INSERT INTO videos (
                        id, source_image_id, video_path, provider_id, tier,
                        user_thoughts, generated_prompt, persona, status, video_url, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (video_id, source_image_id, video_path, provider_id, tier,
                     user_thoughts, generated_prompt, persona, status, video_url, now),
                )
                await db.commit()
        return video_id

    async def get_video(self, video_id: str) -> Optional[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM videos WHERE id = ?", (video_id,)) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return None
                return dict(row)

    async def list_videos(
        self,
        *,
        persona: Optional[str] = None,
        tier: Optional[str] = None,
        status: Optional[str] = None,
        source_image_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        conditions = []
        params: list[Any] = []
        if persona is not None:
            if persona == "":
                conditions.append("(persona = '' OR persona IS NULL)")
            else:
                conditions.append("persona = ?")
                params.append(persona)
        if tier:
            conditions.append("tier = ?")
            params.append(tier)
        if status:
            conditions.append("status = ?")
            params.append(status)
        if source_image_id is not None:
            conditions.append("source_image_id = ?")
            params.append(source_image_id)
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
        params.extend([limit, offset])
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT * FROM videos {where_clause} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def get_videos_by_image_id(self, image_id: str) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM videos WHERE source_image_id = ? ORDER BY created_at DESC, id DESC",
                (image_id,),
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def list_videos_lightweight(
        self,
        *,
        persona: Optional[str] = None,
        tier: Optional[str] = None,
        status: Optional[str] = None,
        source_image_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        conditions = []
        params: list[Any] = []
        if persona is not None:
            if persona == "":
                conditions.append("(persona = '' OR persona IS NULL)")
            else:
                conditions.append("persona = ?")
                params.append(persona)
        if tier:
            conditions.append("tier = ?")
            params.append(tier)
        if status:
            conditions.append("status = ?")
            params.append(status)
        if source_image_id is not None:
            conditions.append("source_image_id = ?")
            params.append(source_image_id)
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
        params.extend([limit, offset])
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            sql = f"SELECT id, source_image_id, video_path, provider_id, tier, user_thoughts, generated_prompt, persona, status, error_message, created_at FROM videos {where_clause} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def count_videos(
        self,
        *,
        persona: Optional[str] = None,
        tier: Optional[str] = None,
        status: Optional[str] = None,
        source_image_id: Optional[str] = None,
    ) -> int:
        conditions = []
        params: list[Any] = []
        if persona is not None:
            if persona == "":
                conditions.append("(persona = '' OR persona IS NULL)")
            else:
                conditions.append("persona = ?")
                params.append(persona)
        if tier:
            conditions.append("tier = ?")
            params.append(tier)
        if status:
            conditions.append("status = ?")
            params.append(status)
        if source_image_id is not None:
            conditions.append("source_image_id = ?")
            params.append(source_image_id)
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(f"SELECT COUNT(*) FROM videos {where_clause}", params) as cursor:
                return (await cursor.fetchone())[0]

    async def delete_video(self, video_id: str) -> bool:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cursor = await db.execute("DELETE FROM videos WHERE id = ?", (video_id,))
                await db.commit()
                return cursor.rowcount > 0

    async def delete_videos_by_image_id(self, image_id: str) -> int:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cursor = await db.execute("DELETE FROM videos WHERE source_image_id = ?", (image_id,))
                await db.commit()
                return cursor.rowcount

    async def update_video(self, video_id: str, **kwargs) -> bool:
        if not kwargs:
            return False
        sets = []
        values: list[Any] = []
        for key, val in kwargs.items():
            if key not in _UPDATABLE_VIDEO_FIELDS:
                continue
            sets.append(f"{key} = ?")
            values.append(val)
        if not sets:
            return False
        values.append(video_id)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    f"UPDATE videos SET {', '.join(sets)} WHERE id = ?", values
                )
                await db.commit()
        return True

    async def get_all_video_records(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM videos") as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def get_all_image_usage_records(self) -> list[dict[str, Any]]:
        """获取全部按人格热度记录（备份用）。"""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT image_id, persona, use_count, last_used_at FROM image_usage"
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def get_image_usage_by_ids(self, image_ids: list[str]) -> list[dict[str, Any]]:
        """按 image_id 列表查询按人格热度记录（选择备份用）。"""
        if not image_ids:
            return []
        placeholders = ",".join("?" for _ in image_ids)
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT image_id, persona, use_count, last_used_at FROM image_usage WHERE image_id IN ({placeholders})",
                image_ids,
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def import_image_usage_records(
        self, records: list[dict[str, Any]], skip_existing: bool = True
    ) -> int:
        """导入按人格热度记录（恢复用）。

        skip_existing=True 时，已存在的 (image_id, persona) 记录不会被覆盖，
        避免恢复备份时把使用期间新产生的热度数据覆盖掉。
        """
        existing_keys = set()
        if skip_existing:
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    "SELECT image_id, persona FROM image_usage"
                ) as cursor:
                    async for row in cursor:
                        existing_keys.add((row[0], row[1]))

        imported = 0
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                for rec in records:
                    image_id = rec.get("image_id", "")
                    persona = rec.get("persona", "")
                    if not image_id or not persona:
                        continue
                    if skip_existing and (image_id, persona) in existing_keys:
                        continue
                    try:
                        await db.execute(
                            """INSERT OR REPLACE INTO image_usage
                               (image_id, persona, use_count, last_used_at)
                               VALUES (?, ?, ?, ?)""",
                            (
                                image_id,
                                persona,
                                int(rec.get("use_count", 0) or 0),
                                rec.get("last_used_at", "") or "",
                            ),
                        )
                        imported += 1
                    except Exception as e:
                        logger.debug(
                            "[Wardrobe] 导入热度记录跳过: image_id=%s persona=%s error=%s",
                            image_id, persona, e,
                        )
                # 同步镜像到 images 表，保证恢复后 WebUI 显示/排序可用
                await db.execute(
                    """
                    UPDATE images
                    SET use_count = COALESCE(
                            (SELECT SUM(use_count) FROM image_usage WHERE image_usage.image_id = images.id),
                            0
                        ),
                        last_used_at = COALESCE(
                            (SELECT MAX(last_used_at) FROM image_usage WHERE image_usage.image_id = images.id),
                            ''
                        )
                    """
                )
                await db.commit()
        return imported

    async def get_video_records_since(self, since_ts: str) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM videos WHERE created_at > ?", (since_ts,)) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def get_expired_auto_save_videos(self, max_age_days: int) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM videos WHERE provider_id = ? AND created_at < ?",
                ("auto_save", cutoff),
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def import_video_records(self, records: list[dict[str, Any]], skip_existing: bool = True) -> int:
        existing_ids = set()
        if skip_existing:
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute("SELECT id FROM videos") as cursor:
                    async for row in cursor:
                        existing_ids.add(row[0])

        imported = 0
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                for rec in records:
                    if skip_existing and rec.get("id") in existing_ids:
                        continue
                    try:
                        await db.execute(
                            """INSERT INTO videos (
                                id, source_image_id, video_path, provider_id, tier,
                                user_thoughts, generated_prompt, persona, status, error_message, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                rec.get("id", str(uuid.uuid4())),
                                rec.get("source_image_id", ""),
                                rec.get("video_path", ""),
                                rec.get("provider_id", ""),
                                rec.get("tier", "normal"),
                                rec.get("user_thoughts", ""),
                                rec.get("generated_prompt", ""),
                                rec.get("persona", ""),
                                rec.get("status", "pending"),
                                rec.get("error_message", ""),
                                rec.get("created_at", datetime.now(timezone.utc).isoformat()),
                            ),
                        )
                        imported += 1
                    except Exception as e:
                        logger.debug("[Wardrobe] 导入视频记录跳过: id=%s error=%s", rec.get("id"), e)
                await db.commit()
        return imported

    # ============ 素材库（部位素材 assets）============

    async def add_asset(
        self,
        *,
        short_tag: str = "",
        description: str = "",
        user_note: str = "",
        image_path: str,
    ) -> str:
        now = datetime.now(timezone.utc).isoformat()
        asset_id = str(uuid.uuid4())
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """INSERT INTO assets (
                        id, short_tag, description, user_note, image_path, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (asset_id, short_tag, description, user_note, image_path, now, now),
                )
                await db.commit()
        return asset_id

    async def get_asset(self, asset_id: str) -> Optional[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return None
                return dict(row)

    async def list_assets(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM assets ORDER BY created_at ASC, id ASC"
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def update_asset(self, asset_id: str, **kwargs) -> bool:
        if not kwargs:
            return False
        kwargs["updated_at"] = datetime.now(timezone.utc).isoformat()
        sets = []
        values: list[Any] = []
        for key, val in kwargs.items():
            if key not in ("short_tag", "description", "user_note", "image_path", "updated_at"):
                continue
            sets.append(f"{key} = ?")
            values.append(val)
        if not sets:
            return False
        values.append(asset_id)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    f"UPDATE assets SET {', '.join(sets)} WHERE id = ?", values
                )
                await db.commit()
        return True

    async def delete_asset(self, asset_id: str) -> bool:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cursor = await db.execute("DELETE FROM assets WHERE id = ?", (asset_id,))
                await db.commit()
                return cursor.rowcount > 0

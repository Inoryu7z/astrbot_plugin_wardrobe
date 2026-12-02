import asyncio
import json
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from astrbot.api import logger

from .database import WardrobeDatabase
from .image_store import ImageStore
from .utils import parse_json_response

try:
    from .vector_searcher import WardrobeVectorSearcher
    _VEC_AVAILABLE = True
except ImportError:
    _VEC_AVAILABLE = False

# 补拍取图硬编码参数（原配置项已移除，固定取值）
_DAILY_SELFIE_RECALL_K = 40    # 补拍候选召回数量
_DAILY_SELFIE_COLD_SLACK = 1   # 补拍冷梯队容差
_DAILY_SELFIE_COLD_SEATS = 3   # 补拍冷图配额席位

# query 含 "cos" 时，参考图候选限定为 cosplay 风格。
# 原因：全量检索时"看着像 cos 但并非 cos"的图会被取走，导致取图错误。
_COS_QUERY_KEYWORD = "cos"
_COSPLAY_STYLE_KEYWORD = "cosplay"

# 冷却：近 N 天取过的图不进候选池，避免「翻来覆去就那几张」。
# 兜底下限：过滤后剩下的图少于这个数时，按最久未用把冷却图放回来——
# 图库小或需求太具体时不能因为冷却直接取不到图。
_COOLDOWN_MIN_KEEP = 3

# 相似度随机扰动幅度：同一句 query 每次召回的都是同一批图，冷却一过又回到原样。
# 加一点噪声让「刚好在第 20 名内外」那批图有机会轮到。
_RECALL_JITTER = 0.10


def _days_since_used(cand: dict[str, Any], now: Optional[datetime] = None) -> float:
    """这张图距今多少天没被取过。从未取过返回 inf（永不冷却）。"""
    raw = str(cand.get("last_used_at", "") or "")
    if not raw:
        return float("inf")
    try:
        used_at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return float("inf")
    if used_at.tzinfo is None:
        used_at = used_at.replace(tzinfo=timezone.utc)
    base = now or datetime.now(timezone.utc)
    return (base - used_at).total_seconds() / 86400.0


def _apply_cooldown(
    candidates: list[dict[str, Any]],
    cooldown_days: float,
    now: Optional[datetime] = None,
    min_keep: int = _COOLDOWN_MIN_KEEP,
) -> list[dict[str, Any]]:
    """剔除冷却期内的图；剩余不足 min_keep 时按最久未用放回补够。"""
    if cooldown_days <= 0 or not candidates:
        return candidates
    fresh: list[dict[str, Any]] = []
    cooled: list[dict[str, Any]] = []
    for c in candidates:
        if _days_since_used(c, now) < cooldown_days:
            cooled.append(c)
        else:
            fresh.append(c)
    if not cooled or len(fresh) >= min_keep:
        return fresh if cooled else candidates
    cooled.sort(key=lambda c: -_days_since_used(c, now))
    return fresh + cooled[: min_keep - len(fresh)]


def _is_cosplay_style(record: dict[str, Any]) -> bool:
    """记录是否属于 cosplay 风格（style 字段含 cosplay，兼容"cosplay风"等写法）。"""
    style = record.get("style", "")
    values = style if isinstance(style, (list, tuple, set)) else [style]
    return any(_COSPLAY_STYLE_KEYWORD in str(v).lower() for v in values if v)


def _style_matches(record: dict[str, Any], keyword: str) -> bool:
    """记录的 style 字段是否含指定关键词（子串语义，与 DB LIKE 过滤一致）。"""
    style = record.get("style", "")
    values = style if isinstance(style, (list, tuple, set)) else [style]
    kw = str(keyword or "").lower()
    return bool(kw) and any(kw in str(v).lower() for v in values if v)


SEARCH_PARSE_SYSTEM_PROMPT = """# 角色
你是图片检索意图解析助手。根据用户的自然语言描述，生成结构化的查询条件。

# 任务
解析用户的检索意图，输出 JSON 格式的查询条件。

# 可用查询字段
- category: "人物" 或 "衣服"（可选）
- style: 风格列表，从风格池中选择（可选）
- exposure_level: "保守"/"轻微"/"中等"/"较明显"/"明显"/"极限"（可选）
- scene: 场景列表，从场景池中选择（可选）
- atmosphere: 氛围列表，从氛围池中选择（可选）
- pose_type: 从姿势类型池中选择（可选）
- body_focus: 身体焦点列表，如"胸部特写""臀部特写""腿部特写"等（可选）
- keywords: 关键词列表，用于描述匹配（可选）
- persona: 人格名称（可选，仅在 persona_scope 为 named 时填写具体名称）
- persona_scope: 人格搜索范围，必填，取值如下：
  - "self": 用户在指代自己/当前人格（如"发一张你的cos照""你有没有洛丽塔"），指代模糊时默认为此
  - "other": 用户明确要别人的/非当前人格的图（如"有没有别人的漂亮图片""其他人的cos"）
  - "named": 用户明确提到某个具体人格名（如"星织有没有拍过xxx"），此时 persona 填写该名称
  - "global": 用户泛泛询问不涉及任何人格（如"有没有穿洛丽塔的美少女"），或人格无关的纯内容搜索

# 预定义值池（请优先从中选择）
{pools_text}

# 人格判断规则
当前对话人格：{current_persona}
已有的人格目录：{persona_names}

判断逻辑：
- 用户用"你""自己""我"等指代当前对话人格 → persona_scope="self"
- 用户说"别人""其他人""别的"等明确排除当前人格 → persona_scope="other"
- 用户明确提到某个具体人格名且在人格目录中 → persona_scope="named"，persona 填写该名称
- 用户没有提到任何人格且语气泛泛 → persona_scope="self"（指代模糊默认当作在说自己）
- 纯内容搜索完全不涉及人格 → persona_scope="global"
- 如果提到的人格名不在目录中 → persona_scope="global"

# 规则
1. 只输出 JSON，不要输出解释
2. 用户可能描述得很模糊，尽量推断最合理的查询条件
3. 如果用户没有明确指定分类，不要填写 category
4. style/scene/atmosphere 请优先从预定义值池中选择，确保与存图时的标签一致
5. keywords 用于捕捉无法用预定义值表达的特征"""

SEARCH_SELECT_SYSTEM_PROMPT = """# 角色
你是图片选择助手。从给定的候选图片中，选出符合用户需求的图片。

# 任务
根据用户的检索描述和候选图片的属性信息，选出匹配的图片。

# 输出格式
输出 JSON 对象：
```json
{{
  "selected_ids": ["选中的图片ID列表"],
  "reason": "选择理由"
}}
```

# 选择策略（优先级从高到低）
0. **绝对最高优先级**：user_tags（用户标签）——这是用户本人对图片的明确标注，优先级高于一切其他字段。当 user_tags 与 description、style、clothing_type 等任何字段冲突时，一律以 user_tags 为准，不得被 description 或自身判断误导。
   - 例：description 写"图片在cos知更鸟"，但 user_tags 写"cos朵莉亚" → 该图片应被视为"cos朵莉亚"，按朵莉亚匹配，而非知更鸟
   - 用户标签代表用户真实意图，即使你认为描述更准确也必须服从 user_tags
1. **高优先级**：clothing_type（服装类型）、description 中的服装与姿势表述、body_focus（身体焦点）——这些直接决定"拍的是什么"。鞋袜按实际结构判定：夹趾袜趾间有夹带、脚趾外露，踩脚袜脚面全包、仅脚跟处留蹬带开孔；用户点名某一种时只取该结构对应的图片
2. **中等优先级**：scene（场景）
3. **低优先级**：composition（构图）
4. style（风格）和 atmosphere（氛围）仅作为辅助参考，不作为主要匹配依据

# 热度平衡（use_count）
每个候选图片都有 use_count 字段，表示该图片被当前人格取用的次数。当多张图片内容匹配度**相近**时，优先选择 use_count 较低的图片，让每张图片都有被使用的机会。
- **内容匹配度始终优先于热度平衡**：例如用户要"粉色水手服"，100热度的粉色图优先于0热度的黑色图
- **只有内容匹配度相近时才考虑热度**：例如两张都是粉色水手服，选0热度的那张
- **没有合适匹配时返回空列表**：不要为了低热度而选择不匹配的图片

# 规则
1. 最多选择 {max_select} 张图片
2. 匹配标准宽松：完全匹配、大部分匹配、语义可能相关的图片都应返回；只有完全不匹配才排除
3. 宁可多返回也不要漏掉可能匹配的图片，空结果是最差体验
4. 只输出 JSON，不要输出解释"""


SEARCH_VISION_SELECT_SYSTEM_PROMPT = """# 角色
你是图片选择助手。你会直接看到若干张候选图片，并拿到每张图的用户标签，请从中选出符合用户需求的图片。

# 任务
判断依据是图片画面本身，外加**用户标签**——用户标签是用户本人对该图的标注，记的可能是画面上无法辨认的信息（如 cos 的角色名、作品名），必须采纳。

# 输入方式
图片按 1 开始依次编号（图1、图2……），用户消息里给出图号、图片 id 与用户标签的对应关系。

# 输出格式
输出 JSON 对象：
```json
{{
  "selected": [选中的图号, 用整数表示],
  "reason": "选择理由"
}}
```

# 选择策略（优先级从高到低）
1. 用户标签：用户本人标注，与画面判断冲突时以用户标签为准
2. 用户点名的具体要素：服装款式与颜色、姿势、场景、道具、手部动作。点名某项时，该项不匹配即排除
3. 整体观感与需求的相关程度
4. 候选之间内容相近时，选画面更完整、更能看清主体的一张

# 规则
1. 最多选择 {max_select} 张，按匹配度从高到低排列图号
2. 只选真正符合需求的图片：没有一张符合时返回空数组（"selected": []），不要为了凑数而挑不匹配的图片
3. 只输出 JSON，不要输出解释"""

# 打分版：只在「拍照取参考图」路径启用。模型多选一张并给每张打匹配分，
# 由代码按「匹配分 + 完美权重」定夺最终返回哪张——偏好决策不交给模型做，
# 模型只输出它真正能判断的东西（这张图有多符合需求）。
# 「完美」标签在最终决策里占的权重 w：最终分 = (匹配分/最高分)*(1-w) + 完美标记*w。
# w 直接换算成反超门槛：完美图要拿到最高分的 (1-2w)/(1-w) 才能赢过最佳图。
# w=0.25 → 门槛 67%，即差一截就认输，不会被强行采用。
# 常量必须定义在使用它的函数之前：_apply_perfect_weight 把它当默认参数，
# 默认参数在 def 执行时求值，放后面会直接 NameError（插件加载失败）。
_PERFECT_WEIGHT = 0.25

# 完美图自身得分的绝对下限：低于此分不享受加权。
# 上面的门槛是相对最高分的比值，没有绝对下限——最佳图只有 60 分时，
# 40 分的完美图也能反超。加这道下限后，"模型自己都觉得不行"的完美图拿不到加权。
# 取值 70 = 打分提示词里「大致符合」档的下限。
_PERFECT_SCORE_FLOOR = 70.0

# 累计使用惩罚：把「这张图被用过多少次」变成长期有效的负分，而不是只靠
# 「近 N 天冷却」的时间窗——冷却一到期，用过的图就跟没用过完全一样，两个月后
# 同一批图必然复发。这里按全局累计使用次数归一化后加进最终分（与完美加权同一套
# 比值思路），用得越多越往后排；达到 _USAGE_SATURATION 次后不再加深。
_USAGE_WEIGHT = 0.15
_USAGE_SATURATION = 5

# 质量带随机：最终分在最高分 _QUALITY_BAND 以内的候选视为「同等可用」，
# 在带内按最终分加权随机取图，而不是永远取 argmax。解决同一句 query、
# 同一批候选时每次都被模型选回同一张的问题。
_QUALITY_BAND = 0.06

# 打分模式下让模型多给的候选数：这些是给最终加权/轮换比较用的，不是要多返回几张。
# 只多要 1 张时质量带里最多只有 2 个人，轮换会退化成两张互替。
_WEIGHTED_EXTRA_CANDIDATES = 3

SEARCH_VISION_SELECT_SCORED_SYSTEM_PROMPT = """# 角色
你是图片选择助手。你会直接看到若干张候选图片，并拿到每张图的用户标签，请从中选出符合用户需求的图片，并给每张选中图打一个匹配分。

# 任务
判断依据是图片画面本身，外加**用户标签**——用户标签是用户本人对该图的标注，记的可能是画面上无法辨认的信息（如 cos 的角色名、作品名），必须采纳。

# 输入方式
图片按 1 开始依次编号（图1、图2……），用户消息里给出图号、图片 id 与用户标签的对应关系。

# 输出格式
输出 JSON 对象：
```json
{{
  "selected": [{{"index": 图号（整数）, "score": 匹配分（0-100 整数）}}],
  "reason": "选择理由"
}}
```

# 匹配分
匹配分表达这张图在本次候选中与用户需求的贴合程度：高度贴合 90-100，大致符合 70-89，明显不如其他候选 50-69。分数只描述贴合程度，不代表你希望它被采用。

# 选择策略（优先级从高到低）
1. 用户标签：用户本人标注，与画面判断冲突时以用户标签为准
2. 用户点名的具体要素：服装款式与颜色、姿势、场景、道具、手部动作。点名某项时，该项不匹配即排除
3. 整体观感与需求的相关程度
4. 候选之间内容相近时，选画面更完整、更能看清主体的一张

# 规则
1. 最多选择 {max_select} 张，按匹配分从高到低排列
2. 只选真正符合需求的图片：没有一张符合时返回空数组（"selected": []），不要为了凑数而挑不匹配的图片
3. 只输出 JSON，不要输出解释"""


def _safe_int(value: Any) -> int:
    """把数据库/字符串里的计数安全转成 int，异常值一律当 0。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _usage_norm(cand: dict[str, Any]) -> float:
    """累计使用次数的归一化值（0~1）。全局累计、参考图计数与候选自带 use_count 取最大。"""
    raw = max(
        _safe_int(cand.get("_usage_total")),
        _safe_int(cand.get("use_count")),
        _safe_int(cand.get("ref_use_count")),
    )
    if raw <= 0:
        return 0.0
    return min(1.0, raw / float(_USAGE_SATURATION))


def _apply_perfect_weight(
    scored: list[tuple[dict[str, Any], float]],
    max_select: int,
    weight: float = _PERFECT_WEIGHT,
    floor: float = _PERFECT_SCORE_FLOOR,
    usage_weight: float = 0.0,
    quality_band: float = 0.0,
    rng: Optional[random.Random] = None,
) -> list[dict[str, Any]]:
    """把模型匹配分、完美标记与累计使用次数合成最终分并取图。

    最终分 = [(匹配分 / 本次最高分) * (1 - 完美权重) + 完美标记 * 完美权重]
             * (1 - 使用权重)
             + (1 - 使用惩罚) * 使用权重

    用比值而非原始分，模型的打分尺度再怎么漂移都不影响权重；完美图拿不到
    最高分的 (1-2w)/(1-w) 就赢不了。另有一道绝对下限：完美图自身得分低于
    floor 时不给那份权重——比值是相对的，最佳图整体偏低时会把不合格的完美图
    也抬上来，绝对下限堵的就是这个洞。

    使用项按 (1 - 使用权重) 从原分里等比扣除，而不是直接压低匹配项——否则
    等于变相放大完美权重、拉低完美图反超门槛，破坏原有 67% 的口径。
    使用惩罚按全局累计次数归一化，长期有效（不随时间窗消失）；完美图的惩罚减半，
    避免「打得多的完美图」长期霸榜。quality_band > 0 时，最终分在最高分 band
    以内的候选视为同等可用，在带内按最终分加权随机抽取，而不是每次取第一名。
    """
    if not scored:
        return []
    top = max(s for _, s in scored)
    if top <= 0:
        top = 1.0

    ranked: list[tuple[float, dict[str, Any]]] = []
    for cand, score in scored:
        perfect = bool(cand.get("perfect"))
        # 低于绝对下限的完美图不享受任何完美待遇（加分与惩罚减半都没有），
        # 否则「模型自己都觉得不行」的图会靠减半惩罚挤回质量带。
        perfect_bonus = perfect and score >= floor
        perfect_term = weight if perfect_bonus else 0.0
        penalty_factor = 0.5 if perfect_bonus else 1.0
        usage_term = (1.0 - penalty_factor * _usage_norm(cand)) * usage_weight
        base = (score / top) * (1.0 - weight) + perfect_term
        final = base * (1.0 - usage_weight) + usage_term
        ranked.append((final, cand))
    ranked.sort(key=lambda t: -t[0])

    if max_select <= 0:
        return []
    if quality_band <= 0:
        return [c for _, c in ranked[:max_select]]

    best = ranked[0][0]
    pool = [t for t in ranked if t[0] >= best - quality_band]
    if len(pool) <= 1 or len(pool) <= max_select:
        return [c for _, c in ranked[:max_select]]

    generator = rng or random
    picked: list[dict[str, Any]] = []
    remaining = list(pool)
    while remaining and len(picked) < max_select:
        choice = generator.choices(remaining, weights=[max(t[0], 1e-6) for t in remaining], k=1)[0]
        picked.append(choice[1])
        remaining.remove(choice)
    if len(picked) < max_select:
        for _, cand in ranked:
            if cand not in picked:
                picked.append(cand)
            if len(picked) >= max_select:
                break
    return picked[:max_select]


def _vision_map_line(idx: int, cand: dict[str, Any]) -> str:
    """视觉精选的「图号 ↔ id ↔ 用户标签」映射行。

    user_tags 是视觉判断里唯一的文字例外（用户拍板）：它是用户本人对图片的标注，
    可能记着画面上无法辨认的信息（cos 的角色名等）。其余字段仍不进视觉精选。
    """
    line = f"图{idx} = {cand['id']}"
    tags = str(cand.get("user_tags", "") or "").strip()
    if tags:
        line += f" | 用户标签: {tags}"
    return line


# 喜爱程度对"有效热度"的折扣系数：同一热度下优先选喜爱的图。
# 特别喜爱(favorite)=实际*0.6（-40%），普通喜爱(like)=实际*0.8（-20%）。
_LIKE_HEAT_FACTOR = 0.8
_FAVORITE_HEAT_FACTOR = 0.6


def _heat_factor(favorite: str) -> float:
    """按喜爱程度返回有效热度系数。"""
    if favorite == "favorite":
        return _FAVORITE_HEAT_FACTOR
    if favorite == "like":
        return _LIKE_HEAT_FACTOR
    return 1.0


class ImageSearcher:
    def __init__(self, context, db: WardrobeDatabase, store: ImageStore, vector_searcher=None):
        self.context = context
        self.db = db
        self.store = store
        self.vector_searcher = vector_searcher
        self._pools_text_cache = None
        self._pools_text_ts = 0
        self._pools_text_persona = ""

    def _cfg_value(self, key: str, default):
        """读取 wardrobe 插件配置，失败或不可用时回退默认值。"""
        try:
            plugin = getattr(self.context, "_wardrobe_plugin", None)
            if plugin is not None:
                return plugin._cfg(key, default)
        except Exception:
            pass
        return default

    async def _merge_cold_seats(
        self,
        user_query: str,
        candidates: list[dict[str, Any]],
        current_persona: str,
        seats: int,
    ) -> list[dict[str, Any]]:
        """A1 冷图配额席位：用 query 取一段"不过滤相似度"的最近邻，
        从中挑热度最低的 seats 张并入候选池，让再冷门/相似度再低的图也有机会被冷梯队捞到。"""
        try:
            if seats <= 0:
                return candidates
            existing_ids = {c["id"] for c in candidates}
            # min_similarity=0.0 = 不过滤相似度（与 cosplay 语义一致），只按距离取最近，再挑最冷
            seed = await self._vector_search(user_query, k=seats * 2, persona="", min_similarity=0.0)
            if not seed:
                return candidates
            extra = [c for c in seed if c["id"] not in existing_ids]
            if not extra:
                return candidates
            # 注入按人格热度，取最冷的 seats 张
            if current_persona and current_persona.strip():
                counts = await self.db.get_use_counts_by_persona(
                    [c["id"] for c in extra], current_persona.strip()
                )
                for c in extra:
                    c["use_count"] = counts.get(c["id"], 0)
            else:
                for c in extra:
                    c["use_count"] = 0
            extra.sort(
                key=lambda c_: (
                    int(c_.get("use_count", 0) or 0)
                    + int(c_.get("daily_selfie_use_count", 0) or 0)
                )
            )
            extra = extra[:seats]
            logger.debug(
                "[Wardrobe] 冷图配额席位合并 +%d 张 (query=%s)", len(extra), user_query[:50]
            )
            return candidates + extra
        except Exception as exc:
            logger.warning("[Wardrobe] 冷图配额合并失败: %s", exc)
            return candidates

    async def _get_pools_text(self, persona: str = "") -> str:
        persona_key = (persona or "").strip()
        now = time.time()
        # 缓存键包含 persona，避免不同人格命中同一份缓存
        if (
            self._pools_text_cache
            and now - self._pools_text_ts < 300
            and self._pools_text_persona == persona_key
        ):
            return self._pools_text_cache

        plugin = getattr(self.context, '_wardrobe_plugin', None)
        try:
            from .pools import ALL_POOLS
            pools = await plugin.get_merged_pools() if plugin else ALL_POOLS
            pools = {k: list(v) for k, v in pools.items()}
        except Exception:
            from .pools import ALL_POOLS
            pools = {k: list(v) for k, v in ALL_POOLS.items()}

        # 人格级风格池覆盖：若该人格配置了自定义 style 池，则替换全局 style 池
        # get_style_pool_for_persona 返回 None 表示未配置（回退全局），返回 list 则覆盖
        if persona_key and plugin:
            try:
                persona_styles = await plugin.get_style_pool_for_persona(persona_key)
                if persona_styles is not None:
                    pools["style"] = list(persona_styles)
            except Exception as exc:
                logger.warning("[Wardrobe] 获取人格风格池失败 persona=%s error=%s", persona_key, exc)

        search_pools = {k: v for k, v in pools.items() if k in ("style", "scene", "atmosphere", "clothing_type")}
        lines = []
        for key, values in search_pools.items():
            lines.append(f"## {key}")
            for v in values:
                lines.append(f"- {v}")
            lines.append("")

        self._pools_text_cache = "\n".join(lines)
        self._pools_text_ts = now
        self._pools_text_persona = persona_key
        return self._pools_text_cache

    @staticmethod
    def _sort_by_favorite(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        fav_order = {"favorite": 0, "like": 1}
        return sorted(results, key=lambda r: fav_order.get(r.get("favorite", "none"), 2))

    async def search(
        self,
        user_query: str,
        *,
        primary_provider_id: str,
        secondary_provider_id: str = "",
        timeout_seconds: float = 30.0,
        candidate_limit: int = 20,
        max_select: int = 1,
        persona: str = "",
        current_persona: str = "",
        persona_names: str = "",
        exclude_current_persona: bool = False,
        persona_mode: str = "no_persona_only",
        prioritize_unused: bool = False,
        min_similarity: float | None = None,
        daily_selfie_mode: bool = False,
        direct_style: str = "",
        exclude_style_keywords: Optional[tuple[str, ...]] = (),
        persona_scope: str = "",
        deprioritize_ids: Optional[list[str]] = None,
        reference_mode: bool = False,
        cooldown_days: float = 0.0,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        meta = {"persona_mismatch": False, "searched_persona": persona, "persona_scope": "global"}
        # 完美加权只对「拍照取参考图」生效：补拍走确定性冷梯队，普通取图不受影响
        _prefer_perfect = reference_mode and not daily_selfie_mode
        # 冷却同理，补拍自己有冷梯队，再叠加冷却只会把池子砍空
        _cooldown_days = cooldown_days if not daily_selfie_mode else 0.0
        # 扰动幅度固定，与完美加权同范围，不额外开配置（想调改这个常量）
        _recall_jitter = _RECALL_JITTER if _prefer_perfect else 0.0

        # 补拍召回扩池：拉大候选数量，让更多相关但低热度/未用图进入候选池。
        # 这里只放宽候选数量，不改相似度阈值。
        if daily_selfie_mode:
            _recall_k = _DAILY_SELFIE_RECALL_K
            if _recall_k and _recall_k > candidate_limit:
                candidate_limit = int(_recall_k)

        # 风格直取（免向量召回）：补拍指定 direct_style（如 cosplay）时，
        # 直接按风格拉全量候选走冷梯队，query 与向量召回和选图彻底无关。
        # 语义依据：cos 场景由参考图决定，query 里的场景词不得影响选到哪张图；
        # 且纯风格 query 进向量召回本就无匹配意义。
        # 排序不含相似度维度，冷梯队退化为「热度 → 最近使用」，纯确定性取图。
        recall_bypassed = False
        if daily_selfie_mode and direct_style:
            async def _pull_direct(persona_filter: Optional[str], exclude: str = "") -> list[dict]:
                ids = await self.db.get_ids_by_filter(
                    style=[direct_style], persona=persona_filter, exclude_persona=exclude,
                )
                records = await self.db.get_records_by_ids(ids) if ids else []
                return [c for c in records if _style_matches(c, direct_style)]

            # 人格规则复刻向量路径：no_persona_only 只取无人格图且不回退；
            # 其他模式无人格池空时回退「排除当前人格」的全量池
            candidates = await _pull_direct("", current_persona)
            if candidates:
                meta["searched_persona"] = ""
            else:
                if persona_mode == "no_persona_only":
                    logger.debug("[Wardrobe] 风格直取无候选图片（no_persona_only 不回退）")
                    return [], meta
                candidates = await _pull_direct(None, current_persona)
                if candidates:
                    meta["searched_persona"] = f"非{current_persona}" if current_persona else ""
                    meta["persona_mismatch"] = True
                else:
                    logger.debug("[Wardrobe] 风格直取无候选图片（含回退）")
                    return [], meta
            recall_bypassed = True
        elif self.vector_searcher and self.vector_searcher.available and exclude_current_persona and current_persona:
            if persona_mode == "no_persona_only":
                candidates = await self._vector_search(user_query, k=candidate_limit, persona="", min_similarity=min_similarity, prefer_perfect=_prefer_perfect, jitter=_recall_jitter)
                logger.debug(
                    "[Wardrobe] 向量检索（no_persona_only）: %d张 persona=无人格",
                    len(candidates),
                )
                if candidates:
                    candidates = self._sort_by_favorite(candidates)
                    meta["searched_persona"] = ""
                else:
                    logger.debug("[Wardrobe] 无人格池无结果，no_persona_only模式不回退其他人格")
                    return [], meta
            else:
                candidates = await self._vector_search(user_query, k=candidate_limit, persona="", min_similarity=min_similarity, prefer_perfect=_prefer_perfect, jitter=_recall_jitter)
                logger.debug(
                    "[Wardrobe] 向量检索（fallback_other优先无人格）: %d张 persona=无人格",
                    len(candidates),
                )
                if candidates:
                    candidates = self._sort_by_favorite(candidates)
                    meta["searched_persona"] = ""
                else:
                    candidates = await self._vector_search(user_query, k=candidate_limit, exclude_persona=current_persona, min_similarity=min_similarity, prefer_perfect=_prefer_perfect, jitter=_recall_jitter)
                    logger.debug(
                        "[Wardrobe] 向量检索（fallback_other回退）: %d张 exclude=%s",
                        len(candidates), current_persona,
                    )
                    if candidates:
                        candidates = self._sort_by_favorite(candidates)
                        meta["searched_persona"] = f"非{current_persona}"
                        meta["persona_mismatch"] = True
                    else:
                        return [], meta
        elif self.vector_searcher and self.vector_searcher.available:
            # ================================================================
            # 主路径：向量检索可用 → 跳过意图解析模型，直接语义搜索
            #
            # 使用场景：用户通过对话调用 search_wardrobe_image 工具时
            # （即 _do_search_image 入口，exclude_current_persona=False）
            #
            # 设计理由：对话模型在调用工具时已经把用户需求组织为自然语言 query，
            # 无需再额外调一次 LLM 做意图解析。直接用 query 文本进向量库做语义匹配。
            #
            # persona 参数由上层 _do_search_image 在调用前已解析完成，
            # 直接传给 _vector_search 即可按人格池过滤。
            # ================================================================
            candidates, scope_meta = await self._vector_search_by_scope(
                user_query,
                k=candidate_limit,
                min_similarity=min_similarity,
                persona=persona,
                current_persona=current_persona,
                persona_scope=persona_scope,
                prefer_perfect=_prefer_perfect,
                jitter=_recall_jitter,
            )
            meta.update(scope_meta)
            logger.debug(
                "[Wardrobe] 向量检索（用户搜图-跳过意图解析）: %d张 scope=%s persona=%s",
                len(candidates), persona_scope or "未指定", meta.get("searched_persona", "?"),
            )
            if candidates:
                candidates = self._sort_by_favorite(candidates)
            else:
                logger.debug("[Wardrobe] 向量检索无结果，回退 LEGACY 意图解析+LIKE")
                candidates = await self._legacy_parse_and_search(
                    user_query, primary_provider_id, secondary_provider_id,
                    timeout_seconds, candidate_limit, current_persona, persona_names,
                    persona_mode, meta, min_similarity=min_similarity,
                )
        else:
            # ================================================================
            # LEGACY 路径：向量检索不可用 → 意图解析模型 + LIKE 模糊匹配
            #
            # 触发条件：未配置 Embedding Provider 或向量库初始化失败
            #
            # 此路径会：
            #   1. 额外调用一次 LLM（_parse_query）将自然语言转为结构化条件
            #   2. 优先用结构化条件做 SQL LIKE 匹配
            #   3. 如果 LIKE 也没结果，再用 _search_by_description 做关键词搜索
            #
            # 如果日后所有部署环境都配置了 Embedding Provider，
            # 此路径及其依赖的 _parse_query / _search_by_scope 可整体废弃。
            # ================================================================
            candidates = await self._legacy_parse_and_search(
                user_query, primary_provider_id, secondary_provider_id,
                timeout_seconds, candidate_limit, current_persona, persona_names,
                persona_mode, meta, min_similarity=min_similarity,
            )

        if not candidates:
            logger.debug("[Wardrobe] 未找到候选图片")
            return [], meta

        # query 含 "cos" → 候选只认 cosplay 风格，避免"看着像 cos 但并非 cos"的图被误取。
        # restrict_cosplay 一次性判定：候选池里一张 cosplay 风格的图都没有时不做限定（回退全量检索）。
        # 限定放在热度/冷梯队逻辑之前，使补拍的公平轮换在 cosplay 子集内进行。
        restrict_cosplay = False
        if _COS_QUERY_KEYWORD in str(user_query or "").lower():
            cosplay_count = sum(1 for c in candidates if _is_cosplay_style(c))
            restrict_cosplay = cosplay_count > 0
            logger.debug(
                "[Wardrobe] query 含 cos：cosplay 风格候选 %d/%d 张，%s",
                cosplay_count, len(candidates),
                "启用 cosplay 限定" if restrict_cosplay else "池内无 cosplay 风格，回退全量检索",
            )
            if restrict_cosplay:
                candidates = [c for c in candidates if _is_cosplay_style(c)]

        # 风格排除（与 restrict_cosplay 对称）：调用方指定 exclude_style_keywords 时，
        # 召回候选剔除命中这些风格的图。补拍非 cosplay 条目传 ("cosplay",)——
        # cos 图只准被 cosplay 条目全保留使用，绝不允许被非 cosplay 条目
        # 以 reimagine 身份改场景出图（「cos 图被改场景」的根源）。
        # 排除在 use_count 注入 / cold seats / 冷梯队之前，被排除图不计热度、不占席位。
        exclude_style_keywords = exclude_style_keywords or ()
        if exclude_style_keywords:
            before_exclude = len(candidates)
            candidates = [
                c for c in candidates
                if not any(_style_matches(c, kw) for kw in exclude_style_keywords)
            ]
            logger.debug(
                "[Wardrobe] 风格排除 %s：%d -> %d 张",
                ",".join(exclude_style_keywords), before_exclude, len(candidates),
            )
            if not candidates:
                logger.debug("[Wardrobe] 风格排除后无候选图片")
                return [], meta

        # 冷却：近 N 天取过的图不进池。放在热度注入之前，被冷却的图不计入后续统计。
        # 兜底在 _apply_cooldown 里：剩余不足 3 张时按最久未用把冷却图放回来，
        # 图库小或需求太具体时不至于因为冷却直接取不到图。
        if _cooldown_days > 0:
            before_cooldown = len(candidates)
            candidates = _apply_cooldown(candidates, _cooldown_days)
            logger.debug(
                "[Wardrobe] 冷却过滤: %d -> %d (近 %.1f 天内取过的图不进池)",
                before_cooldown, len(candidates), _cooldown_days,
            )
            if not candidates:
                logger.debug("[Wardrobe] 冷却过滤后无候选图片")
                return [], meta

        # 长期使用账本：把累计使用次数先留在候选上，供参考图加权使用。
        # 后面的 per-persona 注入会覆盖 use_count，所以必须先存一份。
        # ref_use_count 是参考图专用计数，空人格取图也会累加（use_count 不会）。
        for c in candidates:
            c["_usage_total"] = max(
                _safe_int(c.get("use_count")),
                _safe_int(c.get("ref_use_count")),
            )

        # 按当前人格注入 use_count（按人格独立热度）
        # current_persona 为空时（空人格）不记热度，use_count 保持 0
        if current_persona and current_persona.strip():
            try:
                use_counts = await self.db.get_use_counts_by_persona(
                    [c["id"] for c in candidates], current_persona.strip()
                )
                for c in candidates:
                    c["use_count"] = use_counts.get(c["id"], 0)
                    c["_heat_persona"] = current_persona.strip()
            except Exception as exc:
                logger.warning("[Wardrobe] 获取按人格热度失败: %s", exc)
        else:
            for c in candidates:
                c["use_count"] = 0

        if prioritize_unused:
            def _effective_use_count(r):
                base = r.get("use_count", 0) or 0
                # 喜爱折扣：特别喜爱 -40%，普通喜爱 -20%
                return int(base * _heat_factor(r.get("favorite", "none")))
            candidates.sort(key=_effective_use_count)

        if daily_selfie_mode:
            if not self._cfg_value("daily_selfie_fair_mode", True):
                # 关闭公平轮换时，保留原有按 daily_selfie_use_count 衰减过滤的逻辑
                _DECAY_FACTOR = 0.6
                _EXCLUDE_THRESHOLD = 0.05
                before_count = len(candidates)
                filtered = []
                for c in candidates:
                    dsuc = int(c.get("daily_selfie_use_count", 0) or 0)
                    if dsuc <= 0:
                        filtered.append(c)
                        continue
                    weight = _DECAY_FACTOR ** dsuc
                    if weight >= _EXCLUDE_THRESHOLD:
                        filtered.append(c)
                candidates = filtered
                logger.debug(
                    "[Wardrobe] 补拍衰减过滤: %d -> %d (排除%d张, factor=%.1f, threshold=%.2f)",
                    before_count, len(candidates), before_count - len(candidates),
                    _DECAY_FACTOR, _EXCLUDE_THRESHOLD,
                )
                if not candidates:
                    logger.debug("[Wardrobe] 补拍衰减过滤后无候选图片")
                    return [], meta
            else:
                # 先并入冷图配额席位，保证极冷门/低相似度图也有机会进池
                # 风格直取模式下跳过：候选已是该风格全量池，不存在池外更冷的图，
                # 且席位合并依赖向量召回，与「免召回」语义冲突
                _seats = _DAILY_SELFIE_COLD_SEATS
                if _seats > 0 and candidates and not recall_bypassed:
                    candidates = await self._merge_cold_seats(
                        user_query, candidates, current_persona, _seats
                    )
                    if restrict_cosplay:
                        # 冷图席位会并入最近邻里最冷的图，可能带进非 cosplay 图，这里再收敛一次
                        candidates = [c for c in candidates if _is_cosplay_style(c)]
                # 补拍公平轮换：只保留"相对池内最低热度±slack"的冷梯队，
                # 并 round-robin 排序，保证低热度/未用图优先被取图模型看到。
                # 热度 = person 使用数 + 每日补拍累计使用数，并按喜爱程度打折。
                _slack = _DAILY_SELFIE_COLD_SLACK
                before_count = len(candidates)
                min_heat = 0
                if candidates:
                    def _heat(c_):
                        raw = int(c_.get("use_count", 0) or 0) + int(c_.get("daily_selfie_use_count", 0) or 0)
                        return int(raw * _heat_factor(c_.get("favorite", "none")))
                    he = [_heat(c) for c in candidates]
                    min_heat = min(he)
                    kept = [c for c in candidates if _heat(c) <= min_heat + _slack]
                    candidates = kept
                    # round-robin：热度升序 → 最近使用升序 → 相似度降序
                    candidates.sort(
                        key=lambda c_: (
                            _heat(c_),
                            c_.get("last_used_at", "") or "",
                            -float(c_.get("_similarity", 0) or 0),
                        )
                    )
                logger.debug(
                    "[Wardrobe] 补拍冷梯队: %d -> %d (min_heat=%d slack=%d)",
                    before_count, len(candidates), min_heat, _slack,
                )
                if not candidates:
                    logger.debug("[Wardrobe] 补拍冷梯队后无候选图片")
                    return [], meta

        if daily_selfie_mode and self._cfg_value("daily_selfie_fair_mode", True):
            # 补拍公平模式：不走 LLM 取图，直接取冷梯队排序后的前 max_select 张（deterministic）。
            # 排序已保证 低热度 → 久未用 → 更贴 优先，向量召回排序即足以定夺，省一次 LLM 调用。
            selected = candidates[:max_select]
            logger.debug(
                "[Wardrobe] 补拍公平模式，直接取冷梯队排序结果 %d/%d 张",
                len(selected), len(candidates),
            )
        elif len(candidates) <= max_select:
            selected = candidates
        else:
            selected = await self._select_from_candidates(
                user_query,
                candidates,
                max_select=max_select,
                primary_provider_id=primary_provider_id,
                secondary_provider_id=secondary_provider_id,
                timeout_seconds=timeout_seconds,
                weighted=_prefer_perfect,
            )

        if deprioritize_ids and len(selected) > 1:
            recent = {str(i) for i in deprioritize_ids}
            fresh = [r for r in selected if str(r.get("id", "")) not in recent]
            if fresh:
                stale = [r for r in selected if str(r.get("id", "")) in recent]
                selected = fresh + stale
                logger.debug("[Wardrobe] 近期已发降权: 延后%d张", len(stale))

        for r in selected:
            if current_persona and r.get("persona") and r["persona"] != current_persona:
                meta["persona_mismatch"] = True
                break

        return selected, meta

    async def _search_by_scope(
        self,
        conditions: dict[str, Any],
        *,
        persona_scope: str,
        named_persona: str,
        current_persona: str,
        limit: int,
        meta: dict[str, Any],
        user_query: str = "",
        min_similarity: float | None = None,
    ) -> list[dict[str, Any]]:
        logger.debug(
            "[Wardrobe] 搜索策略: scope=%s current_persona=%s named_persona=%s",
            persona_scope, current_persona or "无", named_persona or "无",
        )

        if persona_scope == "self" and current_persona:
            candidates = await self._query_candidates(conditions, limit=limit, persona=current_persona, user_query=user_query, min_similarity=min_similarity)
            logger.debug("[Wardrobe] 当前人格池搜索结果: %d张 persona=%s", len(candidates), current_persona)
            if candidates:
                meta["searched_persona"] = current_persona
                return candidates
            return []

        if persona_scope == "other" and current_persona:
            candidates = await self._query_candidates_excluding_persona(conditions, limit=limit, exclude_persona=current_persona, user_query=user_query, min_similarity=min_similarity)
            logger.debug("[Wardrobe] 排除人格搜索结果: %d张 exclude=%s", len(candidates), current_persona)
            if candidates:
                meta["searched_persona"] = f"非{current_persona}"
                return candidates
            return []

        if persona_scope == "named" and named_persona:
            candidates = await self._query_candidates(conditions, limit=limit, persona=named_persona, user_query=user_query, min_similarity=min_similarity)
            logger.debug("[Wardrobe] 指定人格搜索结果: %d张 persona=%s", len(candidates), named_persona)
            if candidates:
                meta["searched_persona"] = named_persona
                return candidates
            return []

        return await self._query_candidates(conditions, limit=limit, persona=None, user_query=user_query, min_similarity=min_similarity)

    async def _legacy_parse_and_search(
        self,
        user_query: str,
        primary_provider_id: str,
        secondary_provider_id: str,
        timeout_seconds: float,
        candidate_limit: int,
        current_persona: str,
        persona_names: str,
        persona_mode: str,
        meta: dict[str, Any],
        min_similarity: float | None = None,
    ) -> list[dict[str, Any]]:
        # ================================================================
        # LEGACY：意图解析模型 + LIKE 模糊匹配
        #
        # 调用方：
        #   1. 向量检索完全不可用时（未配置 Embedding Provider）
        #   2. 向量检索可用但返回空结果时的回退
        #
        # 流程：
        #   ① _parse_query() 调 LLM 把自然语言映射到 pool 标签
        #   ② _search_by_scope() 根据 persona_scope 决定搜哪个池子
        #   ③ _query_candidates() 优先向量（可能仍不可用），然后 LIKE 回退
        # ================================================================
        query_conditions = await self._parse_query(
            user_query,
            primary_provider_id=primary_provider_id,
            secondary_provider_id=secondary_provider_id,
            timeout_seconds=timeout_seconds,
            current_persona=current_persona,
            persona_names=persona_names,
        )
        if not query_conditions:
            query_conditions = {"keywords": [user_query]}

        existing_keywords = query_conditions.get("keywords") or []
        if user_query not in existing_keywords:
            query_conditions["keywords"] = [user_query] + existing_keywords

        persona_scope = query_conditions.pop("persona_scope", "global")
        named_persona = query_conditions.pop("persona", "")
        meta["persona_scope"] = persona_scope

        candidates = await self._search_by_scope(
            query_conditions, persona_scope=persona_scope,
            named_persona=named_persona, current_persona=current_persona,
            limit=candidate_limit, meta=meta, user_query=user_query,
            min_similarity=min_similarity,
        )
        return candidates

    async def _vector_search_by_scope(
        self,
        user_query: str,
        *,
        k: int,
        min_similarity: float | None,
        persona: str = "",
        current_persona: str = "",
        persona_scope: str = "",
        prefer_perfect: bool = False,
        jitter: float = 0.0,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """按人格范围做向量检索。persona_scope 为空时沿用传入的 persona（旧行为）。"""
        meta: dict[str, Any] = {}
        scope = (persona_scope or "").strip().lower()

        if scope == "other":
            # 别人的：无人格池优先，没有再排除当前人格后检索
            candidates = await self._vector_search(user_query, k=k, persona="", min_similarity=min_similarity, prefer_perfect=prefer_perfect, jitter=jitter)
            if candidates:
                meta["searched_persona"] = ""
                meta["persona_scope"] = "other"
                return candidates, meta
            if current_persona:
                candidates = await self._vector_search(
                    user_query, k=k, persona=None,
                    exclude_persona=current_persona, min_similarity=min_similarity,
                    prefer_perfect=prefer_perfect,
                    jitter=jitter,
                )
                if candidates:
                    meta["searched_persona"] = f"非{current_persona}"
                    meta["persona_scope"] = "other"
                    meta["persona_mismatch"] = True
                    return candidates, meta
            return [], meta

        if scope == "global":
            candidates = await self._vector_search(user_query, k=k, persona=None, min_similarity=min_similarity, prefer_perfect=prefer_perfect, jitter=jitter)
            meta["searched_persona"] = "全局"
            meta["persona_scope"] = "global"
            return candidates, meta

        if scope == "self":
            target = current_persona or persona
            candidates = await self._vector_search(user_query, k=k, persona=target, min_similarity=min_similarity, prefer_perfect=prefer_perfect, jitter=jitter)
            meta["searched_persona"] = target or "全局"
            meta["persona_scope"] = "self"
            return candidates, meta

        if scope == "named" and persona:
            candidates = await self._vector_search(user_query, k=k, persona=persona, min_similarity=min_similarity, prefer_perfect=prefer_perfect, jitter=jitter)
            meta["searched_persona"] = persona
            meta["persona_scope"] = "named"
            return candidates, meta

        candidates = await self._vector_search(user_query, k=k, persona=persona, min_similarity=min_similarity, prefer_perfect=prefer_perfect, jitter=jitter)
        meta["searched_persona"] = persona or "全局"
        meta["persona_scope"] = "vector"
        return candidates, meta

    async def _vector_search(self, user_query: str, k: int, persona: Optional[str] = None, exclude_persona: str = "", min_similarity: float | None = None, prefer_perfect: bool = False, jitter: float = 0.0) -> list[dict[str, Any]]:
        if not self.vector_searcher or not self.vector_searcher.available:
            logger.debug("[Wardrobe] 向量检索不可用: vector_searcher=%s available=%s",
                        self.vector_searcher is not None,
                        self.vector_searcher.available if self.vector_searcher else False)
            return []

        logger.debug("[Wardrobe] 向量检索开始: query=%s k=%d persona=%s exclude_persona=%s",
                    user_query[:100], k, "无人格" if persona == "" else (persona or "全局"), exclude_persona or "无")
        wardrobe_results = await self.vector_searcher.search(
            query=user_query,
            k=k,
            persona=persona,
            exclude_persona=exclude_persona,
            min_similarity=min_similarity,
            prefer_perfect=prefer_perfect,
            jitter=jitter,
        )
        if not wardrobe_results:
            logger.debug("[Wardrobe] 向量检索无结果: query=%s", user_query[:100])
            return []

        results = []
        for wid, similarity in wardrobe_results:
            img = await self.db.get_image(wid)
            if img:
                img["_similarity"] = similarity
                results.append(img)
        logger.debug("[Wardrobe] 向量检索命中: %d张", len(results))
        return results

    async def _query_candidates_excluding_persona(
        self, conditions: dict[str, Any], *, exclude_persona: str, limit: int = 20, user_query: str = "",
        min_similarity: float | None = None,
    ) -> list[dict[str, Any]]:
        category = conditions.get("category")
        style = conditions.get("style")
        exposure_level = conditions.get("exposure_level")
        scene = conditions.get("scene")
        atmosphere = conditions.get("atmosphere")
        pose_type = conditions.get("pose_type")
        body_focus = conditions.get("body_focus")
        shot_size = conditions.get("shot_size")
        keywords = conditions.get("keywords")

        vec_results = await self._vector_search(user_query or " ".join(keywords or []), k=limit, exclude_persona=exclude_persona, min_similarity=min_similarity)
        if vec_results:
            logger.debug("[Wardrobe] 向量检索命中（排除人格）: %d张 exclude=%s", len(vec_results), exclude_persona)
            return self._sort_by_favorite(vec_results)

        logger.debug("[Wardrobe] 向量检索无结果（排除人格），回退LIKE检索 exclude=%s", exclude_persona)
        results = await self.db.search_images(
            category=category,
            exposure_level=exposure_level,
            style=style,
            scene=scene,
            atmosphere=atmosphere,
            pose_type=pose_type,
            body_focus=body_focus,
            persona=None,
            exclude_persona=exclude_persona,
            shot_size=shot_size,
            limit=limit,
        )

        if not results and keywords:
            results = await self.db.search_by_description(
                keywords=keywords,
                category=category,
                persona=None,
                exclude_persona=exclude_persona,
                limit=limit,
            )

        if not results and keywords and category:
            results = await self.db.search_by_description(
                keywords=keywords,
                persona=None,
                exclude_persona=exclude_persona,
                limit=limit,
            )

        return results

    async def _parse_query(
        self,
        user_query: str,
        *,
        primary_provider_id: str,
        secondary_provider_id: str,
        timeout_seconds: float,
        current_persona: str = "",
        persona_names: str = "",
    ) -> Optional[dict[str, Any]]:
        providers = [p for p in [primary_provider_id, secondary_provider_id] if p.strip()]
        if not providers:
            return None

        pools_text = await self._get_pools_text(persona=current_persona)
        system_prompt = SEARCH_PARSE_SYSTEM_PROMPT.format(
            current_persona=current_persona or "未设置",
            persona_names=persona_names or "无",
            pools_text=pools_text,
        )

        for provider_id in providers:
            try:
                llm_resp = await asyncio.wait_for(
                    self.context.llm_generate(
                        chat_provider_id=provider_id,
                        prompt=user_query,
                        system_prompt=system_prompt,
                    ),
                    timeout=timeout_seconds,
                )
                raw = (getattr(llm_resp, "completion_text", "") or "").strip()
                result = parse_json_response(raw)
                if result:
                    return result
            except asyncio.TimeoutError:
                logger.warning("[Wardrobe] 取图模型（意图解析）超时 provider=%s", provider_id)
            except Exception as e:
                logger.warning("[Wardrobe] 取图模型（意图解析）失败 provider=%s error=%s", provider_id, e)

        return None

    async def _query_candidates(
        self, conditions: dict[str, Any], limit: int = 20, persona: str = "", user_query: str = "",
        min_similarity: float | None = None,
    ) -> list[dict[str, Any]]:
        category = conditions.get("category")
        style = conditions.get("style")
        exposure_level = conditions.get("exposure_level")
        scene = conditions.get("scene")
        atmosphere = conditions.get("atmosphere")
        keywords = conditions.get("keywords")
        pose_type = conditions.get("pose_type")
        body_focus = conditions.get("body_focus")
        shot_size = conditions.get("shot_size")

        vec_results = await self._vector_search(user_query or " ".join(keywords or []), k=limit, persona=persona, min_similarity=min_similarity)
        if vec_results:
            logger.debug("[Wardrobe] 向量检索命中: %d张 persona=%s", len(vec_results), "无人格" if persona == "" else (persona or "全局"))
            return self._sort_by_favorite(vec_results)

        logger.debug("[Wardrobe] 向量检索无结果，回退LIKE检索 persona=%s", "无人格" if persona == "" else (persona or "全局"))
        results = await self.db.search_images(
            category=category,
            exposure_level=exposure_level,
            style=style,
            scene=scene,
            atmosphere=atmosphere,
            pose_type=pose_type,
            body_focus=body_focus,
            persona=persona,
            shot_size=shot_size,
            limit=limit,
        )

        if not results and keywords:
            results = await self.db.search_by_description(
                keywords=keywords,
                category=category,
                persona=persona,
                limit=limit,
            )

        if not results and keywords and category:
            results = await self.db.search_by_description(
                keywords=keywords,
                persona=persona,
                limit=limit,
            )

        return results

    async def _select_from_candidates(
        self,
        user_query: str,
        candidates: list[dict[str, Any]],
        *,
        max_select: int,
        primary_provider_id: str,
        secondary_provider_id: str,
        timeout_seconds: float,
        weighted: bool = False,
    ) -> list[dict[str, Any]]:
        providers = [p for p in [primary_provider_id, secondary_provider_id] if p.strip()]
        if not providers:
            return candidates[:max_select]

        selected = await self._select_by_vision(
            user_query, candidates,
            max_select=max_select,
            providers=providers,
            timeout_seconds=timeout_seconds,
            weighted=weighted,
        )
        if selected is not None:
            return selected

        logger.debug("[Wardrobe] 视觉精选不可用，回退文本精选（候选=%d）", len(candidates))
        return await self._select_by_text(
            user_query, candidates,
            max_select=max_select,
            providers=providers,
            timeout_seconds=timeout_seconds,
        )

    async def _select_by_vision(
        self,
        user_query: str,
        candidates: list[dict[str, Any]],
        *,
        max_select: int,
        providers: list[str],
        timeout_seconds: float,
        weighted: bool = False,
    ) -> Optional[list[dict[str, Any]]]:
        """把候选缩略图交给取图模型看图选择。

        取图模型看到的只有图片本身 + 图号↔id 映射，不带任何 description/属性字段——
        取图的判断依据必须是画面，而不是二手的文字描述。

        Returns:
            成功返回选中的候选；模型不支持视觉 / 超时 / 解析失败 / 无可用图片时返回 None，
            由调用方回退到文本精选。
        """
        store = getattr(self, "store", None)
        if store is None:
            return None

        items = [(c, str(c.get("image_path", "") or "")) for c in candidates]
        items = [(c, rp) for c, rp in items if rp]
        if not items:
            return None

        async def _resolve_thumb(cand: dict[str, Any], raw_path: str) -> Path:
            try:
                return Path(str(await store.ensure_vision_thumbnail(raw_path)))
            except Exception as e:
                logger.warning("[Wardrobe] 视觉缩略图获取失败: id=%s error=%s", cand.get("id"), e)
                return Path(str(store.get_image_path(raw_path)))

        # 并发生成：串行时 20 张缩略图会累加 1~4 秒，容易顶到取图超时
        resolved = await asyncio.gather(
            *[_resolve_thumb(c, rp) for c, rp in items], return_exceptions=True
        )

        pairs: list[tuple[dict[str, Any], str]] = []
        for (cand, raw_path), res in zip(items, resolved):
            p = res if not isinstance(res, BaseException) else Path(str(store.get_image_path(raw_path)))
            if isinstance(p, Path) and p.exists():
                pairs.append((cand, str(p)))

        if not pairs:
            return None
        if len(pairs) <= max_select:
            return [c for c, _ in pairs]

        mapping = "\n".join(
            _vision_map_line(i, c) for i, (c, _) in enumerate(pairs, 1)
        )
        # 打分模式多要几张：多出来的是给代码做加权/轮换比较的候选，不是要多返回几张；
        # 不能超过实际候选数，否则会跟「不要凑数」的规则打架。
        ask = min(max_select + _WEIGHTED_EXTRA_CANDIDATES, len(pairs)) if weighted else max_select
        prompt = (
            f"用户需求：{user_query}\n\n"
            f"以下是 {len(pairs)} 张候选图片，图号、图片 id 与用户标签的对应关系：\n{mapping}\n\n"
            f"请依据图片画面选出最符合需求的 {ask} 张，返回图号；"
            f"没有任何一张符合时返回空数组。"
        )
        if weighted:
            system = SEARCH_VISION_SELECT_SCORED_SYSTEM_PROMPT.format(max_select=ask)
        else:
            system = SEARCH_VISION_SELECT_SYSTEM_PROMPT.format(max_select=max_select)
        image_urls = [path for _, path in pairs]

        for provider_id in providers:
            try:
                llm_resp = await asyncio.wait_for(
                    self.context.llm_generate(
                        chat_provider_id=provider_id,
                        prompt=prompt,
                        system_prompt=system,
                        image_urls=image_urls,
                    ),
                    timeout=timeout_seconds,
                )
                raw = (getattr(llm_resp, "completion_text", "") or "").strip()
                result = parse_json_response(raw)
                if not result:
                    continue
                picked = result.get("selected")
                if picked is None:
                    continue
                if not isinstance(picked, list):
                    picked = [picked]
                # 模型回空数组 = "没有一张符合"，这是有效判断，直接采信（用户拍板：
                # 没找到就是没找到），既不回退文本精选、也不为凑数硬挑一张。
                if not picked:
                    logger.debug(
                        "[Wardrobe] 视觉精选判定无匹配: 候选%d张 provider=%s",
                        len(pairs), provider_id,
                    )
                    return []
                # 模型可能回图号（整数），也可能直接回图片 id 字符串，两种都接受
                idx_to_cand = {i: c for i, (c, _) in enumerate(pairs, 1)}
                id_to_cand = {str(c["id"]): c for c, _ in pairs}
                chosen: list[dict[str, Any]] = []
                scored: list[tuple[dict[str, Any], float]] = []
                for item in picked:
                    raw_index = item
                    score = 0.0
                    if isinstance(item, dict):
                        raw_index = item.get("index", item.get("idx"))
                        try:
                            score = float(item.get("score", 0) or 0)
                        except (TypeError, ValueError):
                            score = 0.0
                        # 夹到 0-100：异常分值会直接扭曲比例权重
                        score = max(0.0, min(100.0, score))
                    cand = None
                    try:
                        cand = idx_to_cand.get(int(raw_index))
                    except (TypeError, ValueError):
                        cand = None
                    if cand is None:
                        cand = id_to_cand.get(str(raw_index).strip())
                    if cand is not None and cand not in chosen:
                        chosen.append(cand)
                        scored.append((cand, score))
                # 有选择却一条都解析不出来（编号越界 / 幻觉 id / 格式错）：输出不可用，
                # 属于失败而非"没找到"，交给调用方回退文本精选。
                if not chosen:
                    logger.warning(
                        "[Wardrobe] 视觉精选返回的图号/ID 全部无法解析，转文本精选: %r", picked,
                    )
                    continue
                logger.debug(
                    "[Wardrobe] 视觉精选命中 %d/%d 张 provider=%s",
                    len(chosen), len(pairs), provider_id,
                )
                # 打分模式：模型一张分都没打（回了旧格式或分全 0）时不加权，
                # 否则会退化成"有完美图就直接取它"，比设计意图强得多。
                if weighted and any(s > 0 for _, s in scored):
                    weighted_pick = _apply_perfect_weight(
                        scored,
                        max_select,
                        usage_weight=_USAGE_WEIGHT,
                        quality_band=_QUALITY_BAND,
                    )
                    logger.debug(
                        "[Wardrobe] 参考图加权后取 %d 张: %s",
                        len(weighted_pick),
                        [
                            (c.get("id"), round(s), int(c.get("_usage_total", 0) or 0), bool(c.get("perfect")))
                            for c, s in scored
                        ],
                    )
                    return weighted_pick
                return chosen[:max_select] if len(chosen) > max_select else chosen
            except asyncio.TimeoutError:
                logger.warning("[Wardrobe] 取图模型（视觉选择）超时 provider=%s", provider_id)
            except Exception as e:
                logger.warning("[Wardrobe] 取图模型（视觉选择）失败 provider=%s error=%s", provider_id, e)

        return None

    async def _select_by_text(
        self,
        user_query: str,
        candidates: list[dict[str, Any]],
        *,
        max_select: int,
        providers: list[str],
        timeout_seconds: float,
    ) -> list[dict[str, Any]]:
        candidates_info = []
        for c in candidates:
            info = {
                "id": c["id"],
                "category": c.get("category", ""),
                "style": c.get("style", []),
                "clothing_type": c.get("clothing_type", ""),
                "exposure_level": c.get("exposure_level", ""),
                "exposure_features": c.get("exposure_features", []),
                "key_features": c.get("key_features", []),
                "prop_objects": c.get("prop_objects", []),
                "allure_features": c.get("allure_features", []),
                "body_focus": c.get("body_focus", []),
                "scene": c.get("scene", []),
                "atmosphere": c.get("atmosphere", []),
                "description": c.get("description", ""),
                "user_tags": c.get("user_tags", ""),
                "use_count": c.get("use_count", 0),
            }
            if c.get("category") == "人物":
                info.update({
                    "pose_type": c.get("pose_type", ""),
                    "action_style": c.get("action_style", []),
                    "expression": c.get("expression", ""),
                    "shot_size": c.get("shot_size", ""),
                })
            candidates_info.append(info)

        prompt = (
            f"用户需求：{user_query}\n\n"
            f"候选图片：\n{json.dumps(candidates_info, ensure_ascii=False, indent=2)}"
        )
        system = SEARCH_SELECT_SYSTEM_PROMPT.format(max_select=max_select)

        for provider_id in providers:
            try:
                llm_resp = await asyncio.wait_for(
                    self.context.llm_generate(
                        chat_provider_id=provider_id,
                        prompt=prompt,
                        system_prompt=system,
                    ),
                    timeout=timeout_seconds,
                )
                raw = (getattr(llm_resp, "completion_text", "") or "").strip()
                result = parse_json_response(raw)
                if result and "selected_ids" in result:
                    selected_ids = result["selected_ids"]
                    if not selected_ids:
                        return []
                    id_set = set(selected_ids)
                    return [c for c in candidates if c["id"] in id_set]
            except asyncio.TimeoutError:
                logger.warning("[Wardrobe] 取图模型（选择）超时 provider=%s", provider_id)
            except Exception as e:
                logger.warning("[Wardrobe] 取图模型（选择）失败 provider=%s error=%s", provider_id, e)

        return candidates[:max_select]

"""内置常见商家清单：用于服务名联想 + 图标库。

图标按需从公共 favicon 服务下载并缓存到本地 data/icons/library/，
之后由本地静态目录提供，不依赖外网。
"""
import json

from sqlalchemy import func, select

# 分类 key -> 显示标签（用于「按分类浏览」服务库）
CATEGORY_LABELS = [
    ("streaming", "流媒体 / Streaming"),
    ("music", "音乐 / Music"),
    ("ai", "AI 服务 / AI"),
    ("gaming", "游戏 / Gaming"),
    ("vps", "VPS / 服务器"),
    ("carrier", "电信运营商 / Carrier"),
    ("cloud", "云存储 / Cloud"),
    ("software", "软件 / Software"),
    ("domain", "域名 / Domain"),
    ("education", "教育 / Education"),
    ("news", "新闻 / News"),
    ("fitness", "健身 / Fitness"),
    ("membership", "会员 / Membership"),
    ("bank", "银行 / Bank"),
    ("other", "其它 / Other"),
]

# (显示名, 域名, 分类key或分类key列表；列表第一项为主分类)
SERVICES = [
    # 流媒体 streaming
    ("Netflix", "netflix.com", "streaming"),
    ("Disney+", "disneyplus.com", "streaming"),
    ("YouTube Premium", "youtube.com", ["streaming", "music"]),
    ("HBO Max", "max.com", "streaming"),
    ("Prime Video", "primevideo.com", "streaming"),
    ("Hulu", "hulu.com", "streaming"),
    ("Apple TV+", "tv.apple.com", "streaming"),
    ("Paramount+", "paramountplus.com", "streaming"),
    ("Peacock", "peacocktv.com", "streaming"),
    ("Crunchyroll", "crunchyroll.com", "streaming"),
    ("DAZN", "dazn.com", "streaming"),
    ("Viu", "viu.com", "streaming"),
    ("bilibili", "bilibili.com", "streaming"),
    ("爱奇艺 iQIYI", "iqiyi.com", "streaming"),
    ("腾讯视频", "v.qq.com", "streaming"),
    ("优酷 Youku", "youku.com", "streaming"),
    ("芒果TV", "mgtv.com", "streaming"),
    # 音乐 music
    ("Spotify", "spotify.com", "music"),
    ("Apple Music", "music.apple.com", "music"),
    ("YouTube Music", "music.youtube.com", "music"),
    ("Amazon Music", "music.amazon.com", "music"),
    ("Tidal", "tidal.com", "music"),
    ("Deezer", "deezer.com", "music"),
    ("Qobuz", "qobuz.com", "music"),
    ("SoundCloud", "soundcloud.com", "music"),
    ("网易云音乐", "music.163.com", "music"),
    ("QQ音乐", "y.qq.com", "music"),
    # AI
    ("ChatGPT", "openai.com", "ai"),
    ("Claude", "claude.ai", "ai"),
    ("Google Gemini", "gemini.google.com", "ai"),
    ("Perplexity", "perplexity.ai", "ai"),
    ("Midjourney", "midjourney.com", "ai"),
    ("GitHub Copilot", "github.com", ["ai", "software"]),
    ("Cursor", "cursor.com", ["ai", "software"]),
    ("Grok", "x.ai", "ai"),
    ("Poe", "poe.com", "ai"),
    ("Mistral AI", "mistral.ai", "ai"),
    ("DeepSeek", "deepseek.com", "ai"),
    ("Suno", "suno.com", ["ai", "music"]),
    ("ElevenLabs", "elevenlabs.io", "ai"),
    ("Runway", "runwayml.com", "ai"),
    ("文心一言", "yiyan.baidu.com", "ai"),
    ("通义千问", "tongyi.aliyun.com", "ai"),
    ("Kimi", "kimi.moonshot.cn", "ai"),
    ("智谱 GLM", "bigmodel.cn", "ai"),
    ("火山引擎 / 豆包", "volcengine.com", ["ai", "vps"]),
    # 游戏 gaming
    ("Steam", "steampowered.com", "gaming"),
    ("Epic Games", "epicgames.com", "gaming"),
    ("PlayStation Plus", "playstation.com", ["gaming", "membership"]),
    ("Xbox Game Pass", "xbox.com", ["gaming", "membership"]),
    ("Nintendo Switch Online", "nintendo.com", ["gaming", "membership"]),
    ("EA Play", "ea.com", "gaming"),
    ("Ubisoft+", "ubisoft.com", "gaming"),
    ("GeForce NOW", "nvidia.com", "gaming"),
    ("Apple Arcade", "apple.com", ["gaming", "membership"]),
    # VPS / 云（含主流大厂与 LowEnd 低价商家）
    ("AWS", "aws.amazon.com", "vps"),
    ("Google Cloud", "cloud.google.com", "vps"),
    ("Microsoft Azure", "azure.microsoft.com", "vps"),
    ("Oracle Cloud", "oracle.com", "vps"),
    ("DigitalOcean", "digitalocean.com", "vps"),
    ("Vultr", "vultr.com", "vps"),
    ("Linode / Akamai", "linode.com", "vps"),
    ("Hetzner", "hetzner.com", "vps"),
    ("Contabo", "contabo.com", "vps"),
    ("OVHcloud", "ovhcloud.com", "vps"),
    ("Scaleway", "scaleway.com", "vps"),
    ("UpCloud", "upcloud.com", "vps"),
    ("Gcore", "gcore.com", "vps"),
    ("IONOS", "ionos.com", "vps"),
    ("Kamatera", "kamatera.com", "vps"),
    ("Fly.io", "fly.io", "vps"),
    ("Railway", "railway.app", "vps"),
    ("Render", "render.com", "vps"),
    ("Hostinger", "hostinger.com", "vps"),
    ("Hostwinds", "hostwinds.com", "vps"),
    # LowEnd / 低价 VPS 圈常见商家
    ("DMIT", "dmit.io", "vps"),
    ("RackNerd", "racknerd.com", "vps"),
    ("BandwagonHost 搬瓦工", "bandwagonhost.com", "vps"),
    ("BuyVM / Frantech", "buyvm.net", "vps"),
    ("CloudCone", "cloudcone.com", "vps"),
    ("GreenCloud", "greencloudvps.com", "vps"),
    ("HostHatch", "hosthatch.com", "vps"),
    ("Netcup", "netcup.de", "vps"),
    ("VirMach", "virmach.com", "vps"),
    ("HostDare", "hostdare.com", "vps"),
    ("Hostodo", "hostodo.com", "vps"),
    ("RamNode", "ramnode.com", "vps"),
    ("Spartan Host", "spartanhost.net", "vps"),
    ("AlphaVPS", "alphavps.com", "vps"),
    ("Servarica", "servarica.com", "vps"),
    ("Crunchbits", "crunchbits.com", "vps"),
    ("WebHorizon", "webhorizon.net", "vps"),
    ("Misaka", "misaka.io", "vps"),
    ("ZGOVPS", "zgovps.com", "vps"),
    ("V.PS", "v.ps", "vps"),
    ("LisaHost 丽萨主机", "lisahost.com", "vps"),
    ("Cloudie / 莱卡云", "lcayun.com", "vps"),
    ("雨云 RainYun", "rainyun.com", "vps"),
    ("阿里云", "aliyun.com", "vps"),
    ("腾讯云", "cloud.tencent.com", "vps"),
    ("华为云", "huaweicloud.com", "vps"),
    ("UCloud", "ucloud.cn", "vps"),
    # 电信运营商 carrier
    ("VOXI", "voxi.co.uk", "carrier"),
    ("Vodafone", "vodafone.com", "carrier"),
    ("giffgaff", "giffgaff.com", "carrier"),
    ("EE", "ee.co.uk", "carrier"),
    ("O2", "o2.co.uk", "carrier"),
    ("Three", "three.co.uk", "carrier"),
    ("SMARTY", "smarty.co.uk", "carrier"),
    ("Tesco Mobile", "tescomobile.com", "carrier"),
    ("iD Mobile", "idmobile.co.uk", "carrier"),
    ("1pMobile", "1pmobile.com", "carrier"),
    ("Lebara", "lebara.com", "carrier"),
    ("Lycamobile", "lycamobile.com", "carrier"),
    ("T-Mobile", "t-mobile.com", "carrier"),
    ("AT&T", "att.com", "carrier"),
    ("Verizon", "verizon.com", "carrier"),
    ("Mint Mobile", "mintmobile.com", "carrier"),
    ("Visible", "visible.com", "carrier"),
    ("US Mobile", "usmobile.com", "carrier"),
    ("Ultra Mobile", "ultramobile.com", "carrier"),
    ("Google Fi", "fi.google.com", "carrier"),
    ("中国移动", "10086.cn", "carrier"),
    ("中国联通", "10010.com", "carrier"),
    ("中国电信", "189.cn", "carrier"),
    ("Skinny", "skinny.co.nz", "carrier"),
    ("MTN Nigeria", "mtn.ng", "carrier"),
    ("Club Sim", "clubsim.com.hk", "carrier"),
    ("CTM 澳门电信", "ctm.net", "carrier"),
    ("DITO", "dito.ph", "carrier"),
    ("Simyo", "simyo.nl", "carrier"),
    ("Yallo", "yallo.ch", "carrier"),
    # 云存储 cloud
    ("Google One", "one.google.com", ["cloud", "membership"]),
    ("iCloud+", "icloud.com", ["cloud", "membership"]),
    ("Dropbox", "dropbox.com", ["cloud", "software"]),
    ("OneDrive", "onedrive.live.com", ["cloud", "software"]),
    ("MEGA", "mega.nz", "cloud"),
    ("pCloud", "pcloud.com", "cloud"),
    ("Backblaze", "backblaze.com", "cloud"),
    ("Box", "box.com", ["cloud", "software"]),
    ("百度网盘", "pan.baidu.com", "cloud"),
    # 软件 software
    ("Microsoft 365", "microsoft.com", ["software", "cloud"]),
    ("Adobe Creative Cloud", "adobe.com", ["software", "cloud"]),
    ("Notion", "notion.so", "software"),
    ("Termius", "termius.com", ["software", "vps"]),
    ("Surfshark", "surfshark.com", ["software", "membership"]),
    ("NordVPN", "nordvpn.com", ["software", "membership"]),
    ("1Password", "1password.com", "software"),
    ("Bitwarden", "bitwarden.com", "software"),
    ("JetBrains", "jetbrains.com", "software"),
    ("Figma", "figma.com", "software"),
    ("Canva", "canva.com", "software"),
    ("Grammarly", "grammarly.com", "software"),
    ("Zoom", "zoom.us", "software"),
    ("Setapp", "setapp.com", "software"),
    ("Todoist", "todoist.com", "software"),
    # 域名 domain
    ("Cloudflare", "cloudflare.com", ["domain", "software"]),
    ("Namecheap", "namecheap.com", ["domain", "vps"]),
    ("GoDaddy", "godaddy.com", ["domain", "vps"]),
    ("Porkbun", "porkbun.com", "domain"),
    ("Dynadot", "dynadot.com", "domain"),
    ("Gandi", "gandi.net", "domain"),
    # 教育 education
    ("Coursera", "coursera.org", "education"),
    ("Udemy", "udemy.com", "education"),
    ("Duolingo", "duolingo.com", "education"),
    ("MasterClass", "masterclass.com", "education"),
    ("Skillshare", "skillshare.com", "education"),
    ("Brilliant", "brilliant.org", "education"),
    ("LinkedIn Learning", "linkedin.com", "education"),
    # 新闻 news
    ("Medium", "medium.com", ["news", "membership"]),
    ("The New York Times", "nytimes.com", ["news", "membership"]),
    ("The Wall Street Journal", "wsj.com", ["news", "membership"]),
    ("The Economist", "economist.com", ["news", "membership"]),
    ("Bloomberg", "bloomberg.com", ["news", "membership"]),
    # 健身 fitness
    ("Strava", "strava.com", "fitness"),
    ("Peloton", "onepeloton.com", "fitness"),
    ("MyFitnessPal", "myfitnesspal.com", "fitness"),
    ("Whoop", "whoop.com", "fitness"),
    # 会员 membership
    ("Amazon Prime", "amazon.com", ["membership", "streaming", "music"]),
    ("Costco", "costco.com", "membership"),
    ("Patreon", "patreon.com", "membership"),
    ("Sam's Club", "samsclub.com", "membership"),
    # 银行 bank：信用卡板块按 bank_name 匹配品牌，logo 走官网 favicon 管线
    ("招商银行", "cmbchina.com", "bank"),
    ("平安银行", "pingan.com", "bank"),
    ("民生银行", "cmbc.com.cn", "bank"),
    ("中信银行", "citicbank.com", "bank"),
    ("建设银行", "ccb.com", "bank"),
]


def _slug(domain: str) -> str:
    return domain.replace(".", "_").replace("/", "_")


def slug_for_domain(domain: str) -> str:
    """对外公开的 slug 生成规则（与 _slug 一致，供 seed/admin 复用）。"""
    return _slug(domain)


def _strip_icon_ext(slug: str) -> str:
    safe = (slug or "").strip()
    for ext in (".png", ".svg", ".ico", ".webp", ".jpg", ".jpeg"):
        if safe.endswith(ext):
            return safe[: -len(ext)]
    return safe


_CAT_LABEL_MAP = dict(CATEGORY_LABELS)


def valid_category_keys() -> set[str]:
    return set(_CAT_LABEL_MAP)


def _coerce_category_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
        return [value]
    return [str(value)]


def normalize_category_keys(category_keys=None, fallback=None, allow_unknown: bool = False) -> list[str]:
    valid_keys = valid_category_keys()

    def collect(value) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in _coerce_category_list(value):
            key = str(item or "").strip()
            if not key or key in seen:
                continue
            if not allow_unknown and key not in valid_keys:
                continue
            seen.add(key)
            out.append(key)
        return out

    keys = collect(category_keys)
    if not keys and fallback is not None:
        keys = collect(fallback)
    return keys or ["other"]


def builtin_services_by_slug() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for sort, (name, domain, category_spec) in enumerate(SERVICES):
        keys = normalize_category_keys(category_spec)
        slug = slug_for_domain(domain)
        out[slug] = {
            "name": name,
            "domain": domain,
            "category": keys[0],
            "category_keys": keys,
            "sort": sort,
        }
    return out


def _category_value_empty(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return True
        try:
            parsed = json.loads(raw)
            return parsed in (None, [])
        except json.JSONDecodeError:
            return False
    if isinstance(value, (list, tuple)):
        return not value
    return False


def backfill_builtin_category_keys(db) -> int:
    """把仍保持旧版单分类的内置服务安全补齐为 canonical 多分类。"""
    from app.models import IconLibraryService

    builtin = builtin_services_by_slug()
    rows = db.scalars(
        select(IconLibraryService).where(IconLibraryService.source == "builtin")
    ).all()
    updated = 0
    for row in rows:
        info = builtin.get(row.slug)
        if not info:
            continue
        canonical_keys = info["category_keys"]
        primary = canonical_keys[0]
        current_keys = normalize_category_keys(row.category_keys, row.category, allow_unknown=True)
        current_primary = str(row.category or "").strip()
        if current_keys == canonical_keys:
            if current_primary != primary and not getattr(row, "updated_at", None):
                row.category = primary
                updated += 1
            continue
        if current_primary and current_primary != primary:
            continue
        if getattr(row, "updated_at", None):
            continue
        if _category_value_empty(row.category_keys) or current_keys == [primary]:
            row.category = primary
            row.category_keys = list(canonical_keys)
            updated += 1
    return updated


def categories() -> list[dict]:
    """返回服务库分类清单（用于「按分类浏览」服务）。"""
    return [{"key": k, "label": v} for k, v in CATEGORY_LABELS]


def category_label(key: str) -> str:
    return _CAT_LABEL_MAP.get(key, key)


def category_keys_for_row(row) -> list[str]:
    return normalize_category_keys(
        getattr(row, "category_keys", None),
        getattr(row, "category", None) or "other",
        allow_unknown=True,
    )


def _row_to_manifest(row) -> dict:
    slug = row.slug
    keys = category_keys_for_row(row)
    primary = keys[0]
    return {
        "name": row.name,
        "domain": row.domain,
        "website": row.website or f"https://{row.domain}",
        "category": primary,
        "category_label": _CAT_LABEL_MAP.get(primary, primary),
        "category_keys": keys,
        "category_labels": [_CAT_LABEL_MAP.get(k, k) for k in keys],
        "slug": slug,
        # 前端通过该地址取图标（首次访问会触发本地缓存）
        "icon": f"/api/icons/library/{slug}.png",
    }


def manifest(db) -> list[dict]:
    """返回图标库清单（仅启用项）。数据来源已迁移到 DB。"""
    from app.models import IconLibraryService

    rows = db.scalars(
        select(IconLibraryService)
        .where(IconLibraryService.is_active.is_(True))
        .order_by(IconLibraryService.sort, IconLibraryService.id)
    ).all()
    return [_row_to_manifest(r) for r in rows]


_ASCII_WORD = set("abcdefghijklmnopqrstuvwxyz0123456789")

# 知名简称 → 内置服务名：简称不是服务名的词边界子串（OVHcloud 的 ovh 后邻
# 字母）但属于社区通行的称呼，显式登记后走精确匹配分支
_KNOWN_ASCII_ALIASES = {
    "ovh": "OVHcloud",
}


def _is_ascii_word(q: str) -> bool:
    """查询是否为纯 ASCII 字母数字（决定是否施加词边界守卫）。"""
    return bool(q) and all(ch in _ASCII_WORD for ch in q)


def _ascii_boundary_hit(q: str, name_l: str) -> bool:
    """q 在 name_l 中以 ASCII 词边界出现（前后邻字符都不是 [a-z0-9]）。

    首尾位置视为天然边界；中文等非词字符同样构成边界（「QQ音乐」中
    「qq」后邻「音」非 ASCII 词字符 → 命中）。"""
    start = name_l.find(q)
    while start != -1:
        before = name_l[start - 1] if start > 0 else " "
        after = name_l[start + len(q)] if start + len(q) < len(name_l) else " "
        if before not in _ASCII_WORD and after not in _ASCII_WORD:
            return True
        start = name_l.find(q, start + 1)
    return False


def website_for_name(db, name: str) -> str | None:
    """按服务名（精确/包含）匹配官方网站，用于创建订阅时自动补全。只查启用项。"""
    if not name:
        return None
    from app.models import IconLibraryService

    q = name.strip().lower()
    row = db.scalar(
        select(IconLibraryService)
        .where(IconLibraryService.is_active.is_(True))
        .where(func.lower(IconLibraryService.name) == q)
    )
    if row:
        return row.website or f"https://{row.domain}"
    # 知名简称（OVH → OVHcloud）：原名精确未命中且简称不是任何内置服务名
    # 的词边界子串（OVHcloud 的 ovh 后邻字母），经别名解析走**精确**匹配；
    # 管理员自建同名「ovh」服务时上面原名精确已优先返回，不被别名劫持。
    # 别名精确仍未命中时不改写 q——包含扫描保持原查询（OVHcloud 被停用时
    # 不补错官网，自建「OVH X」类服务仍可按词边界命中）
    if q in _KNOWN_ASCII_ALIASES:
        q = _KNOWN_ASCII_ALIASES[q].lower()
        row = db.scalar(
            select(IconLibraryService)
            .where(IconLibraryService.is_active.is_(True))
            .where(func.lower(IconLibraryService.name) == q)
        )
        if row:
            return row.website or f"https://{row.domain}"
        q = name.strip().lower()  # 还原原始查询做包含扫描
    rows = db.scalars(
        select(IconLibraryService)
        .where(IconLibraryService.is_active.is_(True))
        .order_by(IconLibraryService.sort, IconLibraryService.id)
    ).all()
    for r in rows:
        name_l = (r.name or "").lower()
        if not q:
            continue
        if name_l in q:
            # 反向包含（用户输入更长，如「Netflix4K」→「netflix」）保留原语义
            return r.website or f"https://{r.domain}"
        if q in name_l:
            # 正向包含（用户输入是库名子串）：纯 ASCII 查询要求 ASCII 词边界
            # 命中——「vpn」不得因子串误关联「nordvpn」（用户手输 VPN 不该被
            # 自动补全成特定厂商官网）。边界用显式 ASCII 词字符判定而非 \b：
            # Python 的 \b 视中文为词字符，「qq」在「QQ音乐」中会失配（L2'）。
            # 非 ASCII 查询（「移动」→「中国移动」）保持包含语义。
            if _is_ascii_word(q) and not _ascii_boundary_hit(q, name_l):
                continue
            return r.website or f"https://{r.domain}"
    return None


def service_for_slug(db, slug: str, include_inactive: bool = True) -> dict | None:
    """按图标 slug 查找服务信息，供后端下载和 fallback 使用。

    默认包含停用项，确保旧订阅保存的图标 URL 仍能解析。
    """
    from app.models import IconLibraryService

    target = _strip_icon_ext(slug)
    stmt = select(IconLibraryService).where(IconLibraryService.slug == target)
    if not include_inactive:
        stmt = stmt.where(IconLibraryService.is_active.is_(True))
    row = db.scalar(stmt)
    if not row:
        return None
    keys = category_keys_for_row(row)
    primary = keys[0]
    return {
        "name": row.name,
        "domain": row.domain,
        "category": primary,
        "category_label": _CAT_LABEL_MAP.get(primary, primary),
        "category_keys": keys,
        "category_labels": [_CAT_LABEL_MAP.get(k, k) for k in keys],
        "slug": row.slug,
        "website": row.website or f"https://{row.domain}",
    }


def domain_for_slug(db, slug: str) -> str | None:
    service = service_for_slug(db, slug)
    return service["domain"] if service else None
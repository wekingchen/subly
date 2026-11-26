from app import icon_library


def test_slug_for_domain_replaces_dots_and_slashes():
    assert icon_library.slug_for_domain("netflix.com") == "netflix_com"
    assert icon_library.slug_for_domain("music.youtube.com") == "music_youtube_com"
    assert icon_library.slug_for_domain("a.b/c") == "a_b_c"


def test_services_have_unique_slugs():
    """内置服务的 slug 必须唯一，否则 seed 幂等导入会漏掉同 slug 条目。"""
    slugs = [icon_library.slug_for_domain(domain) for _, domain, _ in icon_library.SERVICES]
    assert len(slugs) == len(set(slugs))


def test_software_services_include_vpn_providers():
    """VPN 服务商必须在内置 software 列表里（用户订阅常用）——域名与归一化
    分类逐项锁定（域名错改会被 slug 唯一性漏掉，次分类错改会被丢未知键）。"""
    by_name = {name: (domain, cat) for name, domain, cat in icon_library.SERVICES}
    for name, domain in [("Surfshark", "surfshark.com"), ("NordVPN", "nordvpn.com")]:
        assert name in by_name, f"缺少内置 VPN 服务：{name}"
        assert by_name[name][0] == domain, f"{name} 域名应为 {domain}"
        assert icon_library.normalize_category_keys(by_name[name][1]) == [
            "software", "membership"
        ], f"{name} 归一化分类应为 [software, membership]"


def test_website_for_name_ascii_word_boundary():
    """自动补全的包含匹配对纯 ASCII 短查询要求词边界：「vpn」不得因子串
    误关联到 NordVPN 官网（审核 Low）；中文服务名保持包含语义。"""
    from unittest.mock import MagicMock, patch

    class FakeList:
        def __init__(self, items): self._items = items
        def all(self): return self._items

    class FakeRow:
        def __init__(self, name, domain):
            self.name = name
            self.website = None
            self.domain = domain

    rows = [
        FakeRow("Netflix", "netflix.com"),
        FakeRow("NordVPN", "nordvpn.com"),
        FakeRow("QQ音乐", "y.qq.com"),
        FakeRow("中国移动", "10086.cn"),
        FakeRow("YouTube Premium", "youtube.com"),
        FakeRow("YouTube Music", "music.youtube.com"),
    ]
    with patch("app.icon_library.select"), patch("app.models.IconLibraryService"):
        fake_db = MagicMock()
        fake_db.scalar.return_value = None
        fake_db.scalars.return_value = FakeList(rows)
        assert icon_library.website_for_name(fake_db, "vpn") is None          # 子串不得误关联
        assert icon_library.website_for_name(fake_db, "nord") is None
        assert icon_library.website_for_name(fake_db, "nordvpn") == "https://nordvpn.com"
        assert icon_library.website_for_name(fake_db, "移动") == "https://10086.cn"  # 中文包含保持
        assert icon_library.website_for_name(fake_db, "Netflix4K") == "https://netflix.com"  # 反向包含保留
        assert icon_library.website_for_name(fake_db, "QQ") == "https://y.qq.com"    # 中英混排 ASCII 边界
        assert icon_library.website_for_name(fake_db, "youtube") == "https://youtube.com"  # 合法子串+首个命中（sort 序在前者）
        # 扫描跳过首个不满足边界的命中位置（vvvpn 中的 vpn 左邻是词字符）
        rows_vv = [FakeRow("vvvpn", "vvvpn.example")]
        fake_db.scalars.return_value = FakeList(rows_vv)
        assert icon_library.website_for_name(fake_db, "vpn") is None

    # 真实 SQLite：精确优先于包含（官网不同的冲突项）、多命中扫描、ORDER BY 排序
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.database import Base
    from app.models import IconLibraryService

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    S = sessionmaker(bind=engine, expire_on_commit=False)
    db = S()
    # 插入顺序与 sort 相反：验证 ORDER BY sort 决定首个命中（而非插入序）
    db.add(IconLibraryService(
        name="YouTube Music", domain="music.youtube.com", slug="music_youtube_com",
        category="music", is_active=True, sort=2))
    db.add(IconLibraryService(
        name="YouTube Premium", domain="youtube.com", slug="youtube_com",
        category="music", is_active=True, sort=1))
    db.add(IconLibraryService(name="vvvpn", domain="vvvpn.example", slug="vvvpn_example",
                              category="software", is_active=True, sort=3))
    db.commit()
    assert icon_library.website_for_name(db, "youtube") == "https://youtube.com"  # sort 序首个命中
    assert icon_library.website_for_name(db, "vpn") is None  # vvvpn 的 vpn 首个位置不满足边界
    # 加「vvvpn VPN」（末尾 VPN 合法）：扫描须跳过 vvvpn 的不合格位置、
    # 继续扫到后续行——防实现退化为只查第一次 find
    db.add(IconLibraryService(name="vvvpn VPN", domain="vpn.example", slug="vvvpn_vpn",
                              category="software", is_active=True, sort=4))
    db.commit()
    assert icon_library.website_for_name(db, "vpn") == "https://vpn.example"
    # 精确项与包含项冲突：精确 wins（官网不同才暴露口径）
    db.add(IconLibraryService(name="YouTube", domain="exact.example", slug="youtube_exact",
                              category="software", is_active=True, sort=9))
    db.commit()
    assert icon_library.website_for_name(db, "YouTube") == "https://exact.example"
    db.close()
    engine.dispose()

    # 别名回退（L1 六审）：OVHcloud 启用 → 别名精确返回其官网；停用 →
    # 查询还原为原始「ovh」做包含扫描，词边界命中自建「OVH X」
    engine2 = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine2)
    S2 = sessionmaker(bind=engine2, expire_on_commit=False)
    db2 = S2()
    db2.add(IconLibraryService(name="OVHcloud", domain="ovhcloud.com", slug="ovhcloud_com",
                               category="vps", is_active=True, sort=10))
    db2.add(IconLibraryService(name="OVH X", domain="ovhx.example", slug="ovh_x_example",
                               category="vps", is_active=True, sort=11))
    db2.commit()
    assert icon_library.website_for_name(db2, "OVH") == "https://ovhcloud.com"
    row_ovhcloud = db2.query(IconLibraryService).filter_by(slug="ovhcloud_com").one()
    row_ovhcloud.is_active = False
    db2.commit()
    assert icon_library.website_for_name(db2, "OVH") == "https://ovhx.example"
    db2.close()
    engine2.dispose()


def test_carrier_services_include_added_regional_carriers():
    """新增的区域电信运营商必须在内置 carrier 列表里。"""
    carriers = {name for name, _, cat in icon_library.SERVICES if cat == "carrier"}
    for name in ["Skinny", "MTN Nigeria", "Club Sim", "CTM 澳门电信", "Simyo", "Yallo", "DITO"]:
        assert name in carriers, f"缺少内置运营商：{name}"


def test_valid_category_keys_contains_other():
    keys = icon_library.valid_category_keys()
    assert "other" in keys
    # 几个常见主分类应存在
    for k in ("streaming", "vps", "ai"):
        assert k in keys


def test_categories_items_have_key_and_label():
    items = icon_library.categories()
    assert items, "categories 不应为空"
    for item in items:
        assert "key" in item
        assert "label" in item


def test_normalize_category_keys_none_without_fallback_returns_other():
    assert icon_library.normalize_category_keys(None) == ["other"]


def test_normalize_category_keys_single_valid_string():
    assert icon_library.normalize_category_keys("streaming") == ["streaming"]


def test_normalize_category_keys_list_dedup_and_keep_order():
    # 去重、保留顺序、过滤空值
    assert icon_library.normalize_category_keys(["streaming", "streaming", "", "music"]) == ["streaming", "music"]


def test_normalize_category_keys_json_string_list():
    assert icon_library.normalize_category_keys('["streaming", "music"]') == ["streaming", "music"]


def test_normalize_category_keys_non_json_string_treated_as_single():
    assert icon_library.normalize_category_keys("streaming") == ["streaming"]


def test_normalize_category_keys_drops_unknown_by_default():
    # 未知 key 默认被丢弃，最终回 other
    assert icon_library.normalize_category_keys(["streaming", "nope"]) == ["streaming"]
    assert icon_library.normalize_category_keys(["totally-unknown"]) == ["other"]


def test_normalize_category_keys_allow_unknown_keeps_them():
    assert icon_library.normalize_category_keys(["streaming", "custom-x"], allow_unknown=True) == ["streaming", "custom-x"]


def test_normalize_category_keys_fallback_used_when_main_empty():
    # 主输入全无效时，fallback 生效
    assert icon_library.normalize_category_keys(None, fallback="vps") == ["vps"]
    assert icon_library.normalize_category_keys(["totally-unknown"], fallback="vps") == ["vps"]


def test_normalize_category_keys_all_invalid_returns_other():
    assert icon_library.normalize_category_keys("", fallback=None) == ["other"]


def test_bank_services_seeded_with_official_domains():
    """信用卡徽标依赖的 5 家银行必须在内置服务库且用官方域名，缺失会让徽标回退字标。"""
    expected = {
        "招商银行": "cmbchina.com",
        "平安银行": "pingan.com",
        "民生银行": "cmbc.com.cn",
        "中信银行": "citicbank.com",
        "建设银行": "ccb.com",
    }
    by_name = {name: domain for name, domain, _ in icon_library.SERVICES}
    for name, domain in expected.items():
        assert by_name.get(name) == domain, f"缺少内置银行服务或域名不符：{name}"

    assert dict(icon_library.CATEGORY_LABELS)["bank"] == "银行 / Bank"

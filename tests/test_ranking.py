"""排序相关的纯计算：连拍分组、截图减分、每组只取一张的翻页、时间与范围筛选。不需要模型。"""
import torch

from backend.calibration import (
    BG_CACHE_META_KEY,
    SCREENSHOT_PENALTY,
    background_embeddings,
    penalize_screenshots,
    text_bias,
)
from backend.common import open_db
from backend.grouping import find_groups, regroup


def unit(*rows):
    t = torch.tensor(rows, dtype=torch.float32)
    return t / t.norm(dim=1, keepdim=True)


def test_groups_bursts_and_copies():
    near = [1.0, 0.1, 0.0]  # 和 [1, 0, 0] 的相似度约 0.995
    mat = unit([1, 0, 0], near, [0, 1, 0], near, [0, 0, 1])
    t0 = 1_700_000_000.0
    times = [t0, t0 + 60, t0 + 120, t0 + 86400 * 30, None]
    roots = find_groups(mat, times)
    assert roots[0] == roots[1]  # 1 分钟内的连拍
    assert roots[3] == roots[0]  # 相似度 ≥ 0.98：不限时间也算同一张图的拷贝
    assert roots[2] != roots[0] and roots[4] != roots[0]


def test_burst_needs_time_window():
    mat = unit([1, 0, 0], [1, 0.3, 0])  # 相似度约 0.958：够连拍、不够拷贝
    t0 = 1_700_000_000.0
    assert find_groups(mat, [t0, t0 + 60])[1] == 0  # 拍摄时间接近：同组
    assert find_groups(mat, [t0, t0 + 3600])[1] == 1  # 隔了一小时：不同组
    assert find_groups(mat, [t0, None])[1] == 1  # 时间未知：不按连拍合并


def test_screenshot_penalty_only_when_not_leading():
    is_shot = torch.tensor([True] * 5 + [False] * 5)
    close = torch.tensor([0.30] * 5 + [0.31] * 5)  # 截图和照片差不多：画面类查询，给截图减分
    assert torch.allclose(penalize_screenshots(close, is_shot)[:5], close[:5] - SCREENSHOT_PENALTY)
    leading = torch.tensor([0.40] * 5 + [0.30] * 5)  # 截图明显领先：在找截图或文字，不减
    assert torch.equal(penalize_screenshots(leading, is_shot), leading)


def test_in_range():
    from backend.server import in_range

    assert in_range(None, None, None)  # 没有时间筛选：时间未知的也显示
    assert not in_range(None, 0, None)  # 有筛选：时间未知的不显示
    assert in_range(100, 100, 200) and not in_range(200, 100, 200)  # 左闭右开


def test_page_folds_groups_and_filters():
    from backend.server import Snapshot, page_by_score

    ids = [10, 11, 12, 13]
    meta = {i: {"path": f"/p/{i}.jpg", "name": f"{i}.jpg", "width": 1, "height": 1, "taken_at": None,
                "kind": "screenshot" if i == 13 else "photo"} for i in ids}
    snap = Snapshot(ids=ids, meta=meta, pos={i: n for n, i in enumerate(ids)},
                    group_of={10: 10, 11: 10, 12: 12, 13: 13}, members={10: [10, 11], 12: [12], 13: [13]})
    snap.is_shot = torch.tensor([False, False, False, True])
    snap.times = torch.tensor([100.0, 101.0, 200.0, float("nan")], dtype=torch.float64)
    scores = torch.tensor([0.9, 0.95, 0.5, 0.8])

    hits, more = page_by_score(snap, scores.clone(), 0, 10, "all")
    assert [h["id"] for h in hits] == [11, 13, 12]  # 10 和 11 同组，只留分高的 11
    assert hits[0]["count"] == 2 and not more

    hits, _ = page_by_score(snap, scores.clone(), 0, 10, "photo")
    assert [h["id"] for h in hits] == [11, 12]

    hits, _ = page_by_score(snap, scores.clone(), 0, 10, "all", start=150, end=300)
    assert [h["id"] for h in hits] == [12]  # 时间未知的截图在有时间筛选时不出现

    hits, more = page_by_score(snap, scores.clone(), 0, 1, "all")
    assert [h["id"] for h in hits] == [11] and more

    hits, _ = page_by_score(snap, scores.clone(), 0, 10, "all", exclude=10)
    assert [h["id"] for h in hits] == [13, 12]  # 找相似时，原图所在的整组都不出现


def test_tied_scores_do_not_repeat_or_skip_groups_across_pages():
    from backend.server import Snapshot, page_by_score

    ids = list(range(2000))
    group_of = {i: i - i % 2 for i in ids}
    snap = Snapshot(ids=ids, meta=dict.fromkeys(ids, {}), group_of=group_of,
                    members={i: [i, i + 1] for i in ids[::2]})
    scores = torch.tensor([(i // 2) % 10 for i in ids], dtype=torch.float32)
    expected = sorted(ids[::2], key=lambda i: -(i // 2 % 10))
    actual = []
    while True:
        hits, more = page_by_score(snap, scores, len(actual), 120, "all")
        actual.extend(h["id"] for h in hits)
        if not more:
            break
        assert hits and len(actual) < len(expected)
    assert actual == expected


def test_text_bias_matches_full_matmul():
    gen = torch.Generator().manual_seed(7)
    bg = torch.randn((94, 32), generator=gen)
    bg = bg / bg.norm(dim=1, keepdim=True)
    mat = torch.randn((40, 32), generator=gen)
    mat = mat / mat.norm(dim=1, keepdim=True)

    ref = (bg @ mat.T).float().mean(0)
    assert torch.allclose(text_bias(bg, mat), ref, atol=1e-6)
    ref16 = (bg.half() @ mat.half().T).float().mean(0)
    assert torch.allclose(text_bias(bg, mat.half()), ref16, atol=5e-4)


def test_find_groups_across_step_chunks(monkeypatch):
    from backend import grouping

    t0 = 1_700_000_000.0
    # 0 与 1 为 1 分钟内连拍；3 与 0 相似度 >= 0.98（跨天拷贝）；4 与 0/3 仅达连拍阈值但超时间窗
    mat = unit([1, 0, 0], [1, 0.3, 0], [0, 1, 0], [1, 0.05, 0], [1, -0.3, 0], [0, 0, 1])
    times = [t0, t0 + 60, t0 + 120, t0 + 86400, t0 + 7200, None]
    expected = find_groups(mat, times)
    monkeypatch.setattr(grouping, "STEP", 2)
    roots = find_groups(mat, times)
    assert roots == expected == [0, 0, 2, 0, 4, 5]


def test_regroup_only_updates_changed_rows(tmp_path):
    con = open_db(tmp_path)
    try:
        for i in (1, 2, 3):
            con.execute("INSERT INTO photos(id, path, size, mtime_ns, embedding) VALUES (?,?,?,?,?)",
                        (i, f"/p/{i}.jpg", 100, 1, b"\x00\x00"))
        con.commit()
        mat = unit([1, 0, 0], [1, 0.05, 0], [0, 1, 0])
        times = [100.0, 110.0, 200.0]

        before = con.total_changes
        assert regroup(con, [1, 2, 3], mat, times) == 1
        assert con.total_changes - before == 3

        before = con.total_changes
        assert regroup(con, [1, 2, 3], mat, times) == 1
        assert con.total_changes - before == 0  # 分组未变，不重写任何行

        con.execute("INSERT INTO photos(id, path, size, mtime_ns, embedding) VALUES (4, '/p/4.jpg', 100, 1, ?)",
                    (b"\x00\x00",))
        con.commit()
        mat4 = unit([1, 0, 0], [1, 0.05, 0], [0, 1, 0], [0, 0, 1])
        before = con.total_changes
        assert regroup(con, [1, 2, 3, 4], mat4, times + [300.0]) == 1
        assert con.total_changes - before == 1  # 只写新增的那 1 行
    finally:
        con.close()


def test_page_by_score_handles_nan_and_inf():
    from backend.server import Snapshot, page_by_score

    ids = [1, 2, 3]
    meta = {i: {"path": f"/p/{i}.jpg", "name": f"{i}.jpg", "width": 1, "height": 1, "taken_at": None, "kind": "photo"}
            for i in ids}
    snap = Snapshot(ids=ids, meta=meta, pos={1: 0, 2: 1, 3: 2}, group_of={1: 1, 2: 2, 3: 3},
                    members={1: [1], 2: [2], 3: [3]})
    snap.is_shot = torch.tensor([False, False, False])
    snap.times = torch.tensor([100.0, 100.0, 100.0], dtype=torch.float64)

    hits, more = page_by_score(snap, torch.tensor([float("nan"), 0.7, float("inf")]), 0, 10, "all")
    assert [h["id"] for h in hits] == [2] and hits[0]["score"] == 0.7 and not more

    empty, more = page_by_score(snap, torch.tensor([float("nan"), float("nan"), float("nan")]), 0, 10, "all")
    assert empty == [] and not more


def test_background_embeddings_db_cache_hit_and_invalidation(tmp_path, monkeypatch):
    """background_embeddings 按模型名与词表哈希缓存到 meta 表；命中跳过编码，变更或损坏时自动失效重算。"""
    from backend import calibration

    class CountingTextModel:
        device = torch.device("cpu")

        def __init__(self, scale=1.0):
            self.scale = scale
            self.calls = 0

        def encode(self, items, **kw):
            self.calls += 1
            gen = torch.Generator().manual_seed(11)
            vecs = torch.randn((len(items), 16), generator=gen) * self.scale
            return vecs / vecs.norm(dim=1, keepdim=True)

    con = open_db(tmp_path)
    try:
        model = CountingTextModel()
        # 既有单参数签名保持兼容，返回全量 (N, D) 向量
        raw_bg = background_embeddings(model)
        assert raw_bg.shape == (len(calibration.BACKGROUND_QUERIES), 16) and model.calls == 1

        # 首次带 DB 缓存：未命中，编码 1 次并落盘；text_bias 与全量矩阵数学等价
        cached1 = background_embeddings(model, con=con, model_id="model/a")
        assert model.calls == 2
        mat = unit([1] + [0] * 15, [0, 1] + [0] * 14)
        assert torch.allclose(text_bias(cached1, mat), text_bias(raw_bg, mat), atol=1e-6)
        assert torch.allclose(text_bias(cached1.squeeze(0), mat), text_bias(raw_bg, mat), atol=1e-6)

        # 再次启动同模型：直接命中缓存，不调用 model.encode
        cached2 = background_embeddings(model, con=con, model_id="model/a")
        assert model.calls == 2
        assert torch.allclose(cached2, cached1, atol=1e-6)

        # 更换模型名：缓存失效并重新编码
        background_embeddings(model, con=con, model_id="model/b")
        assert model.calls == 3

        # 词表内容变更：缓存失效并重新编码
        monkeypatch.setattr(calibration, "BACKGROUND_QUERIES", calibration.BACKGROUND_QUERIES[:10])
        background_embeddings(model, con=con, model_id="model/b")
        assert model.calls == 4

        # meta 表中缓存损坏时安全回退重编并覆盖修复
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (BG_CACHE_META_KEY, "{broken json"))
        con.commit()
        repaired = background_embeddings(model, con=con, model_id="model/b")
        assert model.calls == 5 and repaired.shape == (1, 16)
        # 修复后再次读取应命中缓存
        background_embeddings(model, con=con, model_id="model/b")
        assert model.calls == 5
    finally:
        con.close()

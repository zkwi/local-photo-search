"""重复照片整理：哪些算完全相同、哪些算几乎相同、建议保留哪张、按组翻页。不需要模型。"""
import math

import numpy as np
import torch

from backend.duplicates import find_duplicates, mark_same, page_duplicates

H = 0x0F0F_3C3C_5A5A_6969  # 随便一个 dHash


def vec(axis, sim=1.0):
    """单位向量：和第 axis 维的基向量相似度为 sim。各组用不同的维度（隔一维），组与组之间互不相似。"""
    v = [0.0] * 10
    v[axis], v[axis + 1] = sim, math.sqrt(1 - sim**2)
    return v


def snapshot(rows):
    """rows: (id, 向量, dHash, 字节数, (宽, 高), 拍摄时间, 是否截图, 所属连拍组)"""
    from backend.server import Snapshot

    ids = [r[0] for r in rows]
    members = {}
    for r in rows:
        members.setdefault(r[7], []).append(r[0])
    snap = Snapshot(
        ids=ids, pos={pid: n for n, pid in enumerate(ids)}, group_of={r[0]: r[7] for r in rows}, members=members,
        meta={r[0]: {"path": f"/p/{r[0]}.jpg", "name": f"{r[0]}.jpg", "bytes": r[3], "width": r[4][0],
                     "height": r[4][1], "taken_at": r[5], "kind": "screenshot" if r[6] else "photo"} for r in rows},
        hashes=np.array([r[2] or 0 for r in rows], dtype=np.int64).view(np.uint64),
        hashed=np.array([r[2] is not None for r in rows]))
    snap.mat = torch.tensor([r[1] for r in rows], dtype=torch.float32)
    snap.is_shot = torch.tensor([r[6] for r in rows])
    snap.counts["screenshot"] = int(snap.is_shot.sum())
    return snap


BIG, SMALL = (4000, 3000), (1080, 810)
LIBRARY = [
    # 备份时多拷了一份：同一组，大小、尺寸、画面都一样
    (1, vec(0), H, 5_000_000, BIG, "2025-05-01 10:00:00", False, 1),
    (2, vec(0), H, 5_000_000, BIG, "2025-05-01 10:00:00", False, 1),
    # 原图和聊天软件压缩过的副本：相似度只有 0.9，不在同一组，dHash 只差 1 位
    (3, vec(2), H ^ 1, 4_000_000, BIG, "2025-04-01 09:00:00", False, 3),
    (4, vec(2, 0.9), H, 300_000, SMALL, "2025-04-20 20:00:00", False, 4),
    # 同一个 App 界面隔了几个月的两张截图：dHash 一样也不算副本
    (5, vec(4), H, 900_000, (1260, 2800), "2025-01-01 08:00:00", True, 5),
    (6, vec(4, 0.95), H, 900_000, (1260, 2800), "2025-06-01 08:00:00", True, 6),
    # 连拍：同一组，画面有变化（dHash 差 20 位）
    (7, vec(6), 0x00FF_00FF_00FF_00FF, 3_000_000, BIG, "2025-03-01 12:00:02", False, 7),
    (8, vec(6, 0.95), 0x00FF_00FF_00FF_00FF ^ 0xFFFFF, 3_100_000, BIG, "2025-03-01 12:00:01", False, 7),
    # 两张纯黑的误拍：dHash 都是 0，相似度也高，但不是同一张
    (9, vec(8), 0, 100_000, BIG, "2025-02-01 00:00:00", False, 9),
    (10, vec(8, 0.9), 0, 100_000, BIG, "2025-02-02 00:00:00", False, 10),
]


def library_with_copies(tmp_path):
    snap = snapshot(LIBRARY)
    for pid in (1, 2, 3, 4):
        path = tmp_path / f"{pid}.jpg"
        with path.open("wb") as f:
            f.truncate(snap.meta[pid]["bytes"])
        snap.meta[pid]["path"] = str(path)
        snap.meta[pid]["mtime_ns"] = path.stat().st_mtime_ns
    return snap


def test_find_duplicates_classifies_groups(tmp_path):
    groups = find_duplicates(library_with_copies(tmp_path))
    assert [g["cat"] for g in groups] == ["identical", "near", "similar"]  # 完全相同的排最前

    same, copies, burst = groups
    assert same["roles"] == {1: "keep", 2: "identical"} and same["extra"] == 5_000_000

    assert copies["ids"] == [3, 4]  # 建议保留的（分辨率高）排第一
    assert copies["roles"] == {3: "keep", 4: "near"} and copies["extra"] == 300_000
    assert copies["taken"] == "2025-04-01 09:00:00"

    assert burst["ids"] == [8, 7]  # 只有连拍时按拍摄先后，不给建议
    assert set(burst["roles"].values()) == {"similar"} and burst["extra"] == 0


def test_same_visual_scores_are_not_file_identity(tmp_path):
    """大小、dHash 和向量相同，只差最后一个字节的两份截图也不能被一键勾选。"""
    snap = library_with_copies(tmp_path)
    snap.is_shot[:2] = True
    different = tmp_path / "2.jpg"
    with different.open("r+b") as f:
        f.seek(-1, 2)
        f.write(b"x")
    snap.meta[2]["mtime_ns"] = different.stat().st_mtime_ns
    for offline in (False, True):
        if offline:
            different.unlink()
        group = next(g for g in find_duplicates(snap) if 1 in g["ids"])
        assert group["roles"] == {1: "similar", 2: "similar"} and group["extra"] == 0


def test_mixed_group_keeps_one_of_each_distinct_file(tmp_path):
    rows = [(pid, vec(0), H, 3, BIG, None, False, 1) for pid in range(1, 6)]
    snap = snapshot(rows)
    for pid, data in enumerate((b"aaa", b"bbb", b"aaa", b"bbb", b"ccc"), 1):
        path = tmp_path / f"{pid}.jpg"
        path.write_bytes(data)
        snap.meta[pid]["path"] = str(path)
    (group,) = find_duplicates(snap)
    assert group["roles"] == {1: "keep", 2: "near", 3: "identical", 4: "identical", 5: "near"}
    page = page_duplicates([group], lambda _: True, "identical", 0, 120)
    assert page["extra"] == page["groups"][0]["extra"] == 6
    assert page_duplicates([group], lambda _: True, "all", 0, 120)["extra"] == 6
    assert page_duplicates([group], lambda _: True, "near", 0, 120)["extra"] == 12
    assert group["extra"] == 12


def test_unavailable_photos_cannot_be_keepers_or_extra_copies(tmp_path):
    snap = snapshot([(pid, vec(0), H, 3, BIG, None, False, 1) for pid in range(1, 4)])
    for pid in snap.ids:
        path = tmp_path / f"{pid}.jpg"
        snap.meta[pid]["path"] = str(path)
        if pid != 1:
            path.write_bytes(b"abc")
    (group,) = find_duplicates(snap)
    assert group["ids"][0] == 2 and group["roles"] == {1: "similar", 2: "keep", 3: "identical"}
    assert group["extra"] == 3
    (tmp_path / "2.jpg").write_bytes(b"changed")
    (group,) = find_duplicates(snap)
    assert group["extra"] == 0 and set(group["roles"].values()) == {"similar"}
    snap = library_with_copies(tmp_path)
    (tmp_path / "3.jpg").unlink()  # 唯一尺寸的高清原图不可读，也不能建议只保留它
    group = next(g for g in find_duplicates(snap) if 4 in g["ids"])
    assert group["extra"] == 0 and group["cat"] == "similar"


def test_page_keeps_groups_whole_and_counts_categories(tmp_path):
    groups = find_duplicates(library_with_copies(tmp_path))
    every = lambda pid: True  # noqa: E731
    page = page_duplicates(groups, every, "all", 0, 1)
    assert [g["cat"] for g in page["groups"]] == ["identical"] and page["has_more"]  # 不够一组也给整组
    assert page["counts"] == {"all": 3, "identical": 1, "near": 1, "similar": 1}
    assert page["photos"] == 6 and page["extra"] == 5_300_000

    page = page_duplicates(groups, every, "all", 2, 120)  # 第二页从第三张（第二组）开始
    assert [g["cat"] for g in page["groups"]] == ["near", "similar"] and not page["has_more"]

    page = page_duplicates(groups, every, "near", 0, 120)
    assert [g["cat"] for g in page["groups"]] == ["near"] and page["count"] == 1

    page = page_duplicates(groups, lambda pid: pid == 4, "all", 0, 120)  # 组里有一张符合筛选就显示整组
    assert [g["ids"] for g in page["groups"]] == [[3, 4]]


def test_mark_same_only_when_dhash_agrees():
    """以图搜图时只标出真像同一张的：相似度高但 dHash 对不上的（同一场景另一天拍的）不标；截图要相似度很高。"""
    snap = snapshot(LIBRARY)
    hits = lambda: [{"id": 3, "score": 0.86}, {"id": 5, "score": 0.95}, {"id": 7, "score": 0.97}]  # noqa: E731
    marked = mark_same(snap, hits(), H)
    assert [h.get("same", False) for h in marked] == [True, False, False]  # 3：照片、只差 1 位；5：截图；7：画面不同
    assert not any(h.get("same") for h in mark_same(snap, hits(), 0))  # 纯黑图的 dHash 没有区分度
    assert not any(h.get("same") for h in mark_same(snap, hits(), None))


def test_screenshots_are_never_near_duplicates():
    """同一个界面隔半个月的两张截图（余额不同）：相似度 0.985、dHash 只差 2 位，也不能建议删掉其中一张。"""
    shots = [(1, vec(0), H, 469_000, (1260, 2800), "2026-09-16 06:58:31", True, 1),
             (2, vec(0, 0.985), H ^ 3, 465_000, (1260, 2800), "2026-09-01 06:03:27", True, 1)]
    (group,) = find_duplicates(snapshot(shots))
    assert group["cat"] == "similar" and set(group["roles"].values()) == {"similar"} and group["extra"] == 0


def test_describe_ignores_flat_black_and_white_dhash_in_same_group():
    """同一连拍组内的纯黑/纯白图（dHash 为 0 或全 1）：describe 不能据此标成 identical 或 near。"""
    rows = [
        (1, vec(0), 0, 100_000, BIG, "2025-02-01 00:00:00", False, 1),
        (2, vec(0, 0.999), 0, 100_000, BIG, "2025-02-01 00:00:01", False, 1),
        (3, vec(2), -1, 200_000, BIG, "2025-02-02 00:00:00", False, 3),  # int64(-1) == uint64(2**64 - 1)
        (4, vec(2, 0.999), -1, 150_000, BIG, "2025-02-02 00:00:01", False, 3),
    ]
    groups = find_duplicates(snapshot(rows))
    assert len(groups) == 2
    for g in groups:
        assert g["cat"] == "similar" and set(g["roles"].values()) == {"similar"} and g["extra"] == 0


def test_near_pairs_across_step_chunks(monkeypatch, tmp_path):
    from backend import duplicates

    monkeypatch.setattr(duplicates, "STEP", 2)
    groups = find_duplicates(library_with_copies(tmp_path))
    assert [g["cat"] for g in groups] == ["identical", "near", "similar"]
    assert [g["ids"] for g in groups] == [[1, 2], [3, 4], [8, 7]]

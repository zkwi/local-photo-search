"""后端接口里不依赖真模型的行为。"""
import asyncio
import errno
import io
import json
import os
import threading
import time
from collections import OrderedDict

import httpx
import numpy as np
import pytest
import torch
from conftest import make_photo
from fastapi import HTTPException
from PIL import Image


def call_raw(method, path, **kw):
    """不经网络直接调用接口，返回 httpx.Response。"""
    from backend import server

    async def go():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.request(method, path, **kw)

    return asyncio.run(go())


def call(method, path, **kw):
    """不经网络直接调用接口，返回 (状态码, JSON)。"""
    res = call_raw(method, path, **kw)
    return res.status_code, res.json()


class StubModel:
    """代替真模型：任何文本或图片都编码成同一个向量。"""
    device = torch.device("cpu")

    def encode(self, items, **kw):
        if isinstance(items, str):
            return torch.tensor([1.0, 0.0])
        return torch.tensor([[1.0, 0.0]] * len(items))


@pytest.fixture
def ready(monkeypatch):
    """模型已就绪、库里有两张照片的后端。"""
    from backend import server

    meta = {i: {"path": f"/p/{i}.jpg", "name": f"{i}.jpg", "bytes": 1, "width": 1, "height": 1, "taken_at": None,
                "kind": "photo"} for i in (1, 2)}
    snap = server.Snapshot(ids=[1, 2], meta=meta, pos={1: 0, 2: 1}, group_of={1: 1, 2: 2}, members={1: [1], 2: [2]})
    snap.mat = torch.tensor([[0.6, 0.8], [1.0, 0.0]])
    snap.is_shot = torch.tensor([False, False])
    monkeypatch.setattr(server.S, "phase", "ready")
    monkeypatch.setattr(server.S, "snap", snap)
    monkeypatch.setattr(server.S, "model", StubModel())
    monkeypatch.setattr(server.S, "queries", OrderedDict())
    return server


def png():
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (90, 140, 200)).save(buf, "PNG")
    return buf.getvalue()


def test_search_by_image(ready, tmp_path, monkeypatch):
    status, q = call("POST", "/api/image-query", content=png(), headers={"Content-Type": "image/png"})
    assert status == 200 and q["preview"].startswith("data:image/jpeg;base64,")
    assert (q["width"], q["height"]) == (32, 24)
    status, page = call("GET", f"/api/image-search/{q['qid']}")
    assert [r["id"] for r in page["results"]] == [2, 1] and page["results"][0]["score"] == 1.0  # 最像的在前

    (tmp_path / "q.png").write_bytes(png())
    status, again = call("POST", "/api/image-query", json={"path": str(tmp_path / "q.png")})  # 拖进窗口的文件按路径读
    assert status == 200 and again["qid"] == q["qid"]  # 同一张图编号相同
    missing = str(tmp_path / "nope.png")
    assert call("POST", "/api/image-query", json={"path": missing}) == (404, {"detail": {"code": "file_not_found",
                                                                                         "path": missing}})
    bad = call("POST", "/api/image-query", content=b"not an image", headers={"Content-Type": "image/png"})
    assert bad == (400, {"detail": {"code": "image_unreadable"}})
    # 表单、纯文本跨域发送时不用预检，任何网页都能直接发：一律不收
    assert call("POST", "/api/image-query", content=png(), headers={"Content-Type": "text/plain"})[0] == 415
    assert call("GET", "/api/image-search/0123456789abcdef")[1]["detail"]["code"] == "query_expired"

    monkeypatch.setattr(ready, "QUERY_MAX_MB", 0)
    big = call("POST", "/api/image-query", content=png(), headers={"Content-Type": "image/png"})
    assert big == (413, {"detail": {"code": "image_too_large", "mb": 0}})
    monkeypatch.setattr(ready.S, "phase", "loading")  # 模型还没就绪
    assert call("POST", "/api/image-query", json={"path": missing})[1]["detail"]["code"] == "model_loading"


def test_image_search_marks_the_same_photo(ready):
    """以图搜图的结果里，dHash 也对得上的标“同一张”；只是相似（dHash 差得多）的不标。"""
    from backend.indexer import THUMB_SIDE, dhash, open_image

    noise = (np.random.default_rng(3).random((24, 32, 3)) * 255).astype("uint8")  # 有明暗变化，dHash 才有区分度
    buf = io.BytesIO()
    Image.fromarray(noise).save(buf, "PNG")
    thumb = open_image(io.BytesIO(buf.getvalue()))[0]
    thumb.thumbnail((THUMB_SIDE, THUMB_SIDE))
    h = dhash(thumb) & (2**64 - 1)
    ready.S.snap.hashes = np.array([h ^ 0xFFFF, h], dtype=np.uint64)  # 第 1 张差 16 位，第 2 张一样
    ready.S.snap.hashed = np.array([True, True])
    q = call("POST", "/api/image-query", content=buf.getvalue(), headers={"Content-Type": "image/png"})[1]
    page = call("GET", f"/api/image-search/{q['qid']}")[1]
    assert [(r["id"], r.get("same", False)) for r in page["results"]] == [(2, True), (1, False)]


def test_folders_tells_dropped_folders_from_files(tmp_path):
    """拖进窗口的东西里只有文件夹会被问要不要加进图库。"""
    (tmp_path / "photos").mkdir()
    (tmp_path / "a.pdf").write_bytes(b"x")
    paths = [str(tmp_path / "photos"), str(tmp_path / "a.pdf"), "relative\\dir", str(tmp_path / "missing")]
    assert call("POST", "/api/folders", json={"paths": paths}) == (200, {"folders": [str(tmp_path / "photos")]})


def test_missing_ignores_offline_folders(ready, tmp_path, monkeypatch):
    """整理重复照片时删掉的要标出来；整个文件夹访问不到（NAS 断开）时不能当成删除。"""
    online, offline = tmp_path / "photos", tmp_path / "nas"
    online.mkdir()
    (online / "kept.jpg").write_bytes(b"x")
    meta = {1: {"path": str(online / "kept.jpg")}, 2: {"path": str(online / "deleted.jpg")},
            3: {"path": str(offline / "far.jpg")}}
    monkeypatch.setattr(ready.S, "snap", ready.Snapshot(ids=[1, 2, 3], meta=meta))
    monkeypatch.setitem(ready.CFG, "photo_dirs", [str(online), str(offline)])
    assert call("POST", "/api/missing", json={"ids": [1, 2, 3, 99]}) == (200, {"missing": [2]})
    real_stat = os.stat

    def deny(path, *args, **kwargs):
        if path == meta[1]["path"]:
            raise PermissionError("temporarily unavailable")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", deny)
    assert ready.missing(ready.IdList(ids=[1, 2, 3])) == {"missing": [2]}


def test_duplicates_endpoint(ready, monkeypatch, tmp_path):
    """按组返回，每组第一张带组标题；一组不拆到两页。"""
    from test_duplicates import library_with_copies

    snap = library_with_copies(tmp_path)
    snap.time_of = dict.fromkeys(snap.ids)
    monkeypatch.setattr(ready.S, "snap", snap)
    status, page = call("GET", "/api/duplicates", params={"limit": 1})
    assert status == 200 and page["has_more"] and (page["groups"], page["total"]) == (3, 6)
    scan_id = page["scan_id"]
    assert scan_id == ready.status()["scan_id"]
    assert [(r["id"], r["dup"]["role"]) for r in page["results"]] == [(1, "keep"), (2, "identical")]
    assert page["results"][0]["dup"]["head"] == {"cat": "identical", "cats": ["identical"], "n": 2,
                                                 "extra": 5_000_000, "taken": "2025-05-01 10:00:00"}
    assert "head" not in page["results"][1]["dup"]
    _, page = call("GET", "/api/duplicates", params={"cat": "similar"})
    assert [r["id"] for r in page["results"]] == [8, 7] and page["counts"]["similar"] == 1
    # 原图离线再重扫，不能继续沿用上一轮的内容验证结果。
    (tmp_path / "1.jpg").unlink()
    monkeypatch.setattr(ready.S, "scan_id", ready.S.scan_id + 1)
    _, page = call("GET", "/api/duplicates", params={"cat": "identical"})
    assert page["scan_id"] != scan_id
    assert page["counts"]["identical"] == 0 and not page["results"]


def test_verify_duplicates_rechecks_originals_and_scan_state(ready, tmp_path, monkeypatch):
    from test_duplicates import BIG, H, snapshot, vec

    snap = snapshot([(i, vec(0), H, 3, BIG, None, False, 1) for i in (1, 2, 3)])
    snap.time_of = dict.fromkeys(snap.ids)
    monkeypatch.setattr(ready.S, "snap", snap)
    for pid, data in enumerate((b"abc", b"abc", b"def"), 1):
        path = tmp_path / f"{pid}.jpg"
        path.write_bytes(data)
        snap.meta[pid].update(path=str(path), mtime_ns=path.stat().st_mtime_ns)
    _, page = call("GET", "/api/duplicates")
    assert page["extra"] == 3 and "mtime_ns" not in page["results"][0]

    def verify(cat="all", scan_id=page["scan_id"]):
        status, result = call("POST", "/api/duplicates/verify", json={"ids": [1]},
                              params={"scan_id": scan_id, "cat": cat})
        assert status == 200
        return result

    assert verify() == verify("identical") == {"valid": True, "ids": [2]}
    assert verify("near") == {"valid": True, "ids": [2, 3]}
    assert not verify(scan_id=page["scan_id"] - 1)["valid"]
    with monkeypatch.context() as state:
        state.setattr(ready.S, "task", {"stage": "scan"})
        assert not verify()["valid"]
        state.setattr(ready.S, "task", None)
        state.setattr(ready.S, "warning", {"code": "scan_failed"})
        assert not verify()["valid"]
    # 大小、时间都不变的替换也不能沿用旧的 SHA-256。
    original = tmp_path / "1.jpg"
    mtime = original.stat().st_mtime_ns
    original.write_bytes(b"xyz")
    os.utime(original, ns=(mtime, mtime))
    assert not verify()["valid"]
    assert call("GET", "/api/duplicates", params={"cat": "identical"})[1]["results"] == []


def test_add_folder_while_model_loads(library, monkeypatch):
    """首次下载模型要好几分钟，这期间加文件夹：先保存，启动流程结束后再扫描（不能直接扫，模型还没有）。"""
    from backend import common, server

    photos, cfg = library
    monkeypatch.setattr(server, "CFG", {**cfg, "photo_dirs": []})
    monkeypatch.setattr(server.S, "phase", "loading")
    monkeypatch.setattr(server.S, "rescan_again", False)
    out = server.update_library(server.LibraryUpdate(photo_dirs=[str(photos)]))
    assert out["rescan"] == "after_load"
    assert server.S.rescan_again
    assert json.loads(common.CONFIG_PATH.read_text(encoding="utf-8"))["photo_dirs"] == out["photo_dirs"]

    monkeypatch.setattr(server.S, "phase", "error")
    monkeypatch.setattr(server.S, "error", {"code": "startup_failed", "detail": "x"})
    with pytest.raises(HTTPException):
        server.update_library(server.LibraryUpdate(photo_dirs=[]))


def test_config_with_bom_or_broken_json(tmp_path, monkeypatch):
    """手改 config.json 的两种常见情况：记事本存成带 BOM 的 UTF-8 要能读；JSON 写坏了要说清是哪个文件。"""
    from backend import common

    cfg = tmp_path / "config.json"
    monkeypatch.setattr(common, "CONFIG_PATH", cfg)
    cfg.write_bytes(b"\xef\xbb\xbf" + json.dumps({"photo_dirs": [], "index_dir": str(tmp_path / "idx")}).encode())
    assert common.load_config()["photo_dirs"] == []
    cfg.write_text('{"photo_dirs": ["D:\\Photos"]}', encoding="utf-8")  # 路径里的 \ 没写成 \\
    with pytest.raises(ValueError, match="config.json is not valid JSON"):
        common.load_config()


def test_only_local_host_headers():
    """防 DNS 重绑定：Host 不是本机地址的请求一律拒绝；接口文档页也不提供。"""
    from backend import server

    async def get(path, **kw):
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return (await client.get(path, **kw)).status_code

    assert asyncio.run(get("/api/status")) == 200
    assert asyncio.run(get("/api/status", headers={"Host": "photos.attacker.example"})) == 400
    assert asyncio.run(get("/docs")) == 404


def test_search_endpoint_whitespace_debias_nan_and_filters(ready, monkeypatch):
    """纯空格查询返回 400 invalid_request；支持去偏、NaN 向量容错、时间/类型筛选，且 kind!=all 跳过截图减分。"""
    from backend import calibration

    ready.query_vector.cache_clear()
    meta = {
        1: {"path": "/p/1.jpg", "name": "1.jpg", "bytes": 1, "width": 10, "height": 10,
            "taken_at": "2024-06-01 10:00:00", "kind": "photo"},
        2: {"path": "/p/2.jpg", "name": "2.jpg", "bytes": 1, "width": 10, "height": 10,
            "taken_at": "2025-06-01 10:00:00", "kind": "photo"},
        3: {"path": "/p/Screenshot_1.png", "name": "Screenshot_1.png", "bytes": 1, "width": 10, "height": 10,
            "taken_at": "2025-06-02 10:00:00", "kind": "screenshot"},
        4: {"path": "/p/bad.jpg", "name": "bad.jpg", "bytes": 1, "width": 10, "height": 10,
            "taken_at": "2025-06-03 10:00:00", "kind": "photo"},
    }
    snap = ready.Snapshot(
        ids=[1, 2, 3, 4], meta=meta, pos={1: 0, 2: 1, 3: 2, 4: 3},
        group_of={1: 1, 2: 2, 3: 3, 4: 4}, members={1: [1], 2: [2], 3: [3], 4: [4]},
    )
    snap.mat = torch.tensor([[0.9, 0.0], [0.8, 0.0], [0.95, 0.0], [float("nan"), 0.0]])
    snap.bias = torch.tensor([0.3, 0.05, 0.1, 0.0])  # 去偏后 2(0.75) > 1(0.60)
    snap.is_shot = torch.tensor([False, False, True, False])
    snap.times = torch.tensor([1_717_207_200.0, 1_748_743_200.0, 1_748_829_600.0, 1_748_916_000.0], dtype=torch.float64)
    monkeypatch.setattr(ready.S, "snap", snap)

    assert call("GET", "/api/search", params={"q": "   "}) == (400, {"detail": {"code": "invalid_request"}})

    status, data = call("GET", "/api/search", params={"q": "cat"})
    assert status == 200
    assert [r["id"] for r in data["results"]] == [3, 2, 1]  # NaN 行（id=4）被过滤且不触发 500

    # kind != "all" 时跳过 penalize_screenshots
    called = []
    real_penalize = calibration.penalize_screenshots

    def spy_penalize(scores, is_shot):
        called.append(True)
        return real_penalize(scores, is_shot)

    monkeypatch.setattr(calibration, "penalize_screenshots", spy_penalize)
    status, data = call("GET", "/api/search", params={"q": "cat", "kind": "photo", "start": 1_700_000_000,
                                                      "end": 1_730_000_000})
    assert status == 200 and [r["id"] for r in data["results"]] == [1]
    assert called == []

    status, data = call("GET", "/api/search", params={"q": "cat", "kind": "screenshot"})
    assert status == 200 and [r["id"] for r in data["results"]] == [3]
    assert called == []
    ready.query_vector.cache_clear()


def test_recent_time_filter_folds_after_filtering(ready, monkeypatch):
    """跨时间同组照片：按早年筛选时应先筛时间再折叠组，计数与列表一致，不能返回空列表。"""
    from backend.indexer import timestamp

    meta = {
        10: {"path": "/p/old.jpg", "name": "old.jpg", "bytes": 100, "width": 10, "height": 10,
             "taken_at": "2024-06-01 10:00:00", "kind": "photo"},
        11: {"path": "/p/copy.jpg", "name": "copy.jpg", "bytes": 100, "width": 10, "height": 10,
             "taken_at": "2025-06-01 10:00:00", "kind": "photo"},
        12: {"path": "/p/Screenshot_2024.png", "name": "Screenshot_2024.png", "bytes": 50, "width": 10, "height": 10,
             "taken_at": "2024-07-01 10:00:00", "kind": "screenshot"},
    }
    time_of = {i: timestamp(m["taken_at"]) for i, m in meta.items()}
    snap = ready.Snapshot(
        ids=[10, 11, 12], meta=meta, pos={10: 0, 11: 1, 12: 2},
        group_of={10: 10, 11: 10, 12: 12}, members={10: [10, 11], 12: [12]},
        recent=[11, 12, 10],
        folded={"all": [11, 12], "photo": [11], "screenshot": [12]},
        counts={"all": 3, "photo": 2, "screenshot": 1},
        time_of=time_of,
    )
    monkeypatch.setattr(ready.S, "snap", snap)

    status, all_res = call("GET", "/api/recent")
    assert status == 200 and [r["id"] for r in all_res["results"]] == [11, 12] and all_res["photos"] == 3

    start_2024, end_2024 = timestamp("2024-01-01 00:00:00"), timestamp("2025-01-01 00:00:00")
    status, y2024 = call("GET", "/api/recent", params={"kind": "photo", "start": start_2024, "end": end_2024})
    assert status == 200
    assert [r["id"] for r in y2024["results"]] == [10]
    assert y2024["total"] == 1 and y2024["photos"] == 1

    status, y2024_all = call("GET", "/api/recent", params={"kind": "all", "start": start_2024, "end": end_2024})
    assert status == 200 and [r["id"] for r in y2024_all["results"]] == [12, 10] and y2024_all["photos"] == 2


def test_export_endpoint_validation_groups_and_conflicts(library, ready, tmp_path, monkeypatch):
    """导出接口：校验目标目录、禁止导出进图库/索引目录、支持整组导出、同名同大小跳过、同名异内容改名。"""
    photos, cfg = library
    sub_a, sub_b = photos / "a", photos / "b"
    sub_a.mkdir()
    sub_b.mkdir()
    p1 = make_photo(sub_a / "dup.jpg", color=(200, 10, 10), size=(64, 48))
    p2 = make_photo(sub_b / "dup.jpg", color=(10, 200, 10), size=(96, 64))
    p3 = make_photo(sub_a / "burst.jpg", color=(10, 10, 200), size=(64, 48))
    dest = tmp_path / "export_out"
    dest.mkdir()

    meta = {
        1: {"path": str(p1), "name": p1.name},
        2: {"path": str(p2), "name": p2.name},
        3: {"path": str(p3), "name": p3.name},
    }
    snap = ready.Snapshot(
        ids=[1, 2, 3], meta=meta, pos={1: 0, 2: 1, 3: 2},
        group_of={1: 1, 2: 2, 3: 1}, members={1: [1, 3], 2: [2]},
    )
    monkeypatch.setattr(ready, "CFG", cfg)
    monkeypatch.setattr(ready.S, "snap", snap)

    assert call("POST", "/api/export", json={"ids": [1], "dest": "relative/path"})[1]["detail"]["code"] == (
        "export_dir_not_found"
    )
    assert call("POST", "/api/export", json={"ids": [1], "dest": str(photos)})[1]["detail"]["code"] == (
        "export_dir_in_library"
    )
    assert call("POST", "/api/export", json={"ids": [1], "dest": cfg["index_dir"]})[1]["detail"]["code"] == (
        "export_dir_in_library"
    )

    # 整组导出：选 1 会把同组的 3 一并导出
    status, res = call("POST", "/api/export", json={"ids": [1], "dest": str(dest), "include_groups": True})
    assert status == 200 and res["copied"] == 2 and res["skipped"] == 0 and res["failed"] == []
    assert (dest / "dup.jpg").is_file() and (dest / "burst.jpg").is_file()

    # 再次导出同一张：同名同大小跳过；导出同名不同内容的 2：自动改名 dup_1.jpg
    status, res2 = call("POST", "/api/export", json={"ids": [1, 2], "dest": str(dest), "include_groups": False})
    assert status == 200 and res2["skipped"] == 1 and res2["copied"] == 1 and res2["failed"] == []
    assert (dest / "dup_1.jpg").is_file()


def test_library_get_without_db_and_put_cancels_scan(library, ready, tmp_path, monkeypatch):
    """index.db 未创建时 GET /api/library 不 500；含 WAL 统计；PUT 校验嵌套索引目录、保留离线目录并触发取消。"""
    from backend.common import open_db

    photos, cfg = library
    extra = tmp_path / "extra_photos"
    extra.mkdir()
    offline_dir = str(tmp_path / "offline_nas")
    cfg = {**cfg, "photo_dirs": [str(photos), offline_dir]}
    monkeypatch.setattr(ready, "CFG", cfg)
    monkeypatch.setattr(ready.S, "snap", ready.Snapshot(ids=[], meta={}, counts={"screenshot": 0}, members={}))

    # index.db 尚未创建
    status, info = call("GET", "/api/library")
    assert status == 200 and info["index_bytes"] == 0
    assert {d["path"]: d["online"] for d in info["dirs"]} == {str(photos): True, offline_dir: False}
    for key in ("dirs", "index_dir", "model", "device", "count", "screenshots", "groups", "index_bytes",
                "last_scan", "busy"):
        assert key in info

    # 创建 WAL 数据库并写入未 checkpoint 数据 + 缩略图，验证 index_bytes 统计正确
    con = open_db(cfg["index_dir"])
    try:
        con.execute("INSERT INTO photos(path, size, mtime_ns) VALUES ('/x.jpg', 10, 1)")
        con.commit()
        thumbs = tmp_path / "index" / "thumbs"
        thumbs.mkdir(exist_ok=True)
        (thumbs / "1.jpg").write_bytes(b"1234567890")
        expected = sum(
            (tmp_path / "index" / n).stat().st_size
            for n in ("index.db", "index.db-wal", "index.db-shm")
            if (tmp_path / "index" / n).exists()
        ) + 10
        status, info2 = call("GET", "/api/library")
        assert status == 200 and info2["index_bytes"] == expected
    finally:
        con.close()

    # PUT 校验不存在目录与嵌套索引目录
    assert call("PUT", "/api/library", json={"photo_dirs": [str(tmp_path / "missing")]})[1]["detail"]["code"] == (
        "folder_not_found"
    )
    assert call("PUT", "/api/library", json={"photo_dirs": [str(tmp_path)]})[1]["detail"]["code"] == (
        "folder_contains_index"
    )

    # 模拟扫描正在进行：修改目录时应保留既有离线目录，并置位 cancel_scan 尽快中止旧任务
    fake_lock = threading.Lock()
    fake_lock.acquire()
    cancel_ev = threading.Event()
    monkeypatch.setattr(ready.S, "scan_lock", fake_lock)
    monkeypatch.setattr(ready.S, "cancel_scan", cancel_ev)
    monkeypatch.setattr(ready.S, "rescan_again", False)
    status, updated = call("PUT", "/api/library", json={"photo_dirs": [offline_dir, str(extra)]})
    assert status == 200 and updated["rescan"] == "queued"
    assert updated["photo_dirs"] == [offline_dir, str(extra)]
    assert cancel_ev.is_set() and ready.S.rescan_again


def test_photo_endpoint_fast_path_rotation_alpha_and_errors(ready, tmp_path, monkeypatch):
    """/photo/{pid}：正常小 JPEG 直出原字节；EXIF 旋转转正；透明 PNG 保 RGBA/转 JPEG 浅色底；坏图 404。"""
    normal_jpg = make_photo(tmp_path / "normal.jpg", color=(120, 180, 60), size=(64, 48), orientation=1)
    rotated_jpg = make_photo(tmp_path / "rot.jpg", color=(200, 50, 50), size=(160, 80), orientation=6)
    alpha_png = tmp_path / "alpha.png"
    rgba = Image.new("RGBA", (64, 48), (0, 0, 0, 0))
    for x in range(20, 44):
        for y in range(12, 36):
            rgba.putpixel((x, y), (30, 40, 50, 255))
    rgba.save(alpha_png, "PNG")
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not an image")

    meta = {
        1: {"path": str(normal_jpg)},
        2: {"path": str(rotated_jpg)},
        3: {"path": str(alpha_png)},
        4: {"path": str(broken)},
        5: {"path": str(tmp_path / "missing.jpg")},
    }
    monkeypatch.setattr(ready.S, "snap", ready.Snapshot(ids=[1, 2, 3, 4, 5], meta=meta))

    # 快路径：与磁盘原文件逐字节一致
    res = call_raw("GET", "/photo/1")
    assert res.status_code == 200 and res.headers["content-type"].startswith("image/jpeg")
    assert res.content == normal_jpg.read_bytes()

    # 旋转图：走解码转正路径，宽高互换
    res_rot = call_raw("GET", "/photo/2")
    assert res_rot.status_code == 200
    assert Image.open(io.BytesIO(res_rot.content)).size == (80, 160)

    # 透明 PNG：fmt=png 保留透明通道；fmt=jpeg 合成浅色底而非纯黑
    res_png = call_raw("GET", "/photo/3", params={"fmt": "png"})
    assert res_png.status_code == 200
    out_png = Image.open(io.BytesIO(res_png.content))
    assert out_png.mode == "RGBA" and out_png.getpixel((0, 0))[3] == 0

    res_jpg = call_raw("GET", "/photo/3", params={"fmt": "jpeg"})
    assert res_jpg.status_code == 200
    out_jpg = Image.open(io.BytesIO(res_jpg.content))
    assert out_jpg.mode == "RGB" and all(c > 240 for c in out_jpg.getpixel((0, 0)))

    # 坏图与离线原图返回 404 original_unavailable
    assert call("GET", "/photo/4") == (404, {"detail": {"code": "original_unavailable"}})
    assert call("GET", "/photo/5") == (404, {"detail": {"code": "original_unavailable"}})

    # DecompressionBombError 也应返回 404 而非 500
    def raise_bomb(*a, **kw):
        raise Image.DecompressionBombError("too big")

    monkeypatch.setattr(Image, "open", raise_bomb)
    assert call("GET", "/photo/1") == (404, {"detail": {"code": "original_unavailable"}})


def test_info_endpoint_online_offline_and_error_fallback(ready, tmp_path, monkeypatch):
    """/api/info/{pid}：在线读实时大小和相机；原图离线或损坏时回退索引里的 bytes，不 500。"""
    src = tmp_path / "cam.jpg"
    exif = Image.Exif()
    exif[271] = "Fujifilm"
    exif[272] = "X-T5"
    Image.new("RGB", (32, 24), (10, 20, 30)).save(src, "JPEG", exif=exif.tobytes())
    broken = tmp_path / "bad.jpg"
    broken.write_bytes(b"corrupt")

    meta = {
        1: {"path": str(src), "bytes": 999},
        2: {"path": str(tmp_path / "offline.jpg"), "bytes": 4_321_000},
        3: {"path": str(broken), "bytes": 777},
    }
    monkeypatch.setattr(ready.S, "snap", ready.Snapshot(ids=[1, 2, 3], meta=meta))

    assert call("GET", "/api/info/1") == (200, {"bytes": src.stat().st_size, "camera": "Fujifilm X-T5"})
    assert call("GET", "/api/info/2") == (200, {"bytes": 4_321_000, "camera": None})
    assert call("GET", "/api/info/3") == (200, {"bytes": broken.stat().st_size, "camera": None})
    assert call("GET", "/api/info/999") == (404, {"detail": {"code": "photo_not_found"}})


def test_save_photo_dirs_atomic_write_and_cleanup(tmp_path, monkeypatch):
    """save_photo_dirs 原子替换 config.json：保留其他字段、不留临时文件、替换失败时不破坏原文件。"""
    from backend import common

    cfg_path = tmp_path / "config.json"
    original = {"photo_dirs": [str(tmp_path / "old")], "index_dir": "index", "model": "google/embeddinggemma-2"}
    cfg_path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(common, "CONFIG_PATH", cfg_path)

    new_dirs = [str(tmp_path / "new")]
    common.save_photo_dirs(new_dirs)
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved == {**original, "photo_dirs": new_dirs}
    assert list(tmp_path.iterdir()) == [cfg_path]  # 无残留临时文件

    # 模拟 os.replace 失败：原文件完好且临时文件被清理
    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        common.save_photo_dirs([str(tmp_path / "broken")])
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == saved
    assert list(tmp_path.iterdir()) == [cfg_path]


def test_build_snapshot_tolerates_invalid_years(library, monkeypatch):
    """taken_at 含异常年份字符串时，build_snapshot 不应因 int() 崩溃，仅统计合法 4 位年份。"""
    from backend import server
    from backend.common import open_db

    _, cfg = library
    con = open_db(cfg["index_dir"])
    try:
        emb = np.array([1.0, 0.0], dtype=np.float16).tobytes()
        rows = [
            (1, "/p/ok.jpg", "2025-05-01 10:00:00"),
            (2, "/p/bad1.jpg", "bad-date"),
            (3, "/p/bad2.jpg", "20a4-01-01 00:00:00"),
            (4, "/p/bad3.jpg", "0000-00-00 00:00:00"),
            (5, "/p/bad4.jpg", "²³⁴⁵-01-01 00:00:00"),
            (6, "/p/short.jpg", "20"),
            (7, "/p/none.jpg", None),
        ]
        for pid, path, taken in rows:
            con.execute(
                "INSERT INTO photos(id, path, size, mtime_ns, width, height, taken_at, embedding) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (pid, path, 100, 1, 10, 10, taken, emb),
            )
        con.commit()
    finally:
        con.close()

    monkeypatch.setattr(server, "CFG", cfg)
    snap = server.build_snapshot(with_vectors=False)
    assert len(snap.ids) == 7
    assert snap.years == [[2025, 1]]


def test_index_new_avoids_duplicate_full_snapshots_and_reuses_timestamps(library, monkeypatch):
    """index_new 编码并分组后只做一次完整 build_snapshot(with_vectors=True)，分组后复用已有向量与时间戳。"""
    from backend import server
    from backend.common import open_db
    from backend.indexer import sync_files

    photos, cfg = library
    make_photo(photos / "a.jpg", color=(100, 120, 140), taken="2025:05:01 10:00:00")
    make_photo(photos / "b.jpg", color=(100, 120, 140), taken="2025:05:01 10:00:10")
    con = open_db(cfg["index_dir"])
    try:
        sync = sync_files(con, cfg)
        assert sync["pending"] == 2

        class SameVecModel:
            device = torch.device("cpu")

            def encode(self, items, **kw):
                return np.tile(np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32), (len(items), 1))

        monkeypatch.setattr(server, "CFG", cfg)
        monkeypatch.setattr(server.S, "model", SameVecModel())
        monkeypatch.setattr(server.S, "bg", torch.tensor([[0.0, 1.0, 0.0, 0.0]]))
        monkeypatch.setattr(server.S, "cancel_scan", threading.Event())
        monkeypatch.setattr(server.S, "snap", server.build_snapshot(with_vectors=True))

        snap_calls = []
        real_build = server.build_snapshot

        def spy_build(with_vectors):
            snap_calls.append(with_vectors)
            return real_build(with_vectors)

        ts_calls = []
        real_ts = server.timestamp

        def spy_ts(val):
            ts_calls.append(val)
            return real_ts(val)

        monkeypatch.setattr(server, "build_snapshot", spy_build)
        monkeypatch.setattr(server, "timestamp", spy_ts)

        server.index_new(con, sync)
        assert snap_calls == [True]  # 编码后仅建 1 次完整快照；分组后不再背靠背重读全量向量
        assert len(ts_calls) == 2  # 仅在唯一的 build_snapshot 中解析 2 张照片的时间戳，分组不重复解析
        assert len(server.S.snap.ids) == 2
        assert len(server.S.snap.members) == 1  # 两张相似连拍已并入同一组
        assert len(server.S.snap.folded["all"]) == 1
        assert server.S.snap.dups is None
    finally:
        con.close()


def test_failed_replacement_and_manual_retry(library, monkeypatch):
    """替换后整批读取失败时旧照片退出浏览；用不改变时间和大小的修复模拟临时读取失败。"""
    from test_indexer import CountingModel

    from backend import server
    from backend.common import open_db

    photos, cfg = library
    photo = make_photo(photos / "a.jpg")
    state = server.State()
    state.phase = "ready"
    state.model = CountingModel()
    state.model.device = torch.device("cpu")
    state.bg = torch.zeros(1, 4)
    state.scan_lock = threading.Lock()
    state.cancel_scan = threading.Event()
    monkeypatch.setattr(server, "CFG", cfg)
    monkeypatch.setattr(server, "S", state)
    con = open_db(cfg["index_dir"])
    try:
        server.index_new(con, server.scan(con))
        assert server.status()["count"] == 1
        thumb = f"/thumb/{server.S.snap.ids[0]}"
        assert call_raw("GET", thumb).status_code == 200
        raw = photo.read_bytes() + b"padding"
        photo.write_bytes(b"?" * len(raw))
        mtime = photo.stat().st_mtime_ns
        sync = server.scan(con)
        assert sync["changed"] == 1 and server.status()["count"] == 0  # 编码中断也不会继续返回旧照片
        server.index_new(con, sync)
        assert server.status()["count"] == 0 and server.status()["skipped"] == 1
        assert call_raw("GET", thumb).status_code == 404
        assert "skipped_paths" not in server.status()
        assert server.library()["skipped_paths"] == [str(photo)]
        assert not server.status()["searchable"]  # 还在建库，搜索先排队
        photo.write_bytes(raw)
        os.utime(photo, ns=(mtime, mtime))
        assert server.scan(con)["pending"] == 0
        scan_id = server.status()["scan_id"]
        assert call("POST", "/api/rescan?retry_failed=true") == (200, {"rescan": "started"})
        assert state.scan_lock.acquire(timeout=5)
        state.scan_lock.release()
        assert server.status()["scan_id"] == scan_id + 1
        assert server.status()["count"] == 1 and server.status()["searchable"]
        assert server.library()["skipped_paths"] == []
    finally:
        con.close()


def test_boot_clears_task_before_loader_join_and_start_rescan_error_state(library, monkeypatch):
    """boot 在 loader.join 前清掉 S.task；rescan 先设 task 再启线程；start_rescan 在 error 状态返回 500。"""
    from backend import server

    _, cfg = library
    monkeypatch.setattr(server, "CFG", cfg)

    # 1) POST /api/rescan 在 error 状态返回 500 + S.error；loading 状态返回 503 model_loading
    monkeypatch.setattr(server.S, "phase", "error")
    monkeypatch.setattr(server.S, "error", {"code": "startup_failed", "detail": "boom"})
    assert call("POST", "/api/rescan") == (500, {"detail": {"code": "startup_failed", "detail": "boom"}})

    monkeypatch.setattr(server.S, "phase", "loading")
    assert call("POST", "/api/rescan") == (503, {"detail": {"code": "model_loading"}})

    # 2) rescan() 拿到锁后在启动后台线程前就设好 S.task = {"stage": "scan"}
    observed_before_thread = {}
    lock = threading.Lock()
    monkeypatch.setattr(server.S, "scan_lock", lock)
    monkeypatch.setattr(server.S, "scan_state_lock", threading.Lock())
    monkeypatch.setattr(server.S, "cancel_scan", threading.Event())
    monkeypatch.setattr(server.S, "rescan_again", False)
    monkeypatch.setattr(server.S, "task", None)

    def fake_start_thread():
        observed_before_thread["task"] = server.S.task
        observed_before_thread["locked"] = server.S.scan_lock.locked()
        server.scan_finished()

    monkeypatch.setattr(server, "_start_rescan_thread", fake_start_thread)
    assert server.rescan() == "started"
    assert observed_before_thread == {"task": {"stage": "scan"}, "locked": True}
    assert server.S.task is None and not lock.locked()

    # 3) boot() 在 scan/hash_missing 结束后、loader.join() 返回前清空 S.task
    allow_load = threading.Event()
    load_started = threading.Event()
    hash_done = threading.Event()
    seen_task = {}
    monkeypatch.setattr(server.S, "phase", "starting")
    monkeypatch.setattr(server.S, "stage", "reading_index")
    monkeypatch.setattr(server.S, "error", None)
    monkeypatch.setattr(server.S, "task", None)
    monkeypatch.setattr(server.S, "model", None)
    monkeypatch.setattr(server.S, "bg", None)
    monkeypatch.setattr(server.S, "snap", None)
    monkeypatch.setattr(server, "model_cached", lambda _m: True)

    real_hash_missing = server.hash_missing

    def spy_hash_missing(con):
        seen_task["after_scan"] = server.S.task
        real_hash_missing(con)
        hash_done.set()

    def slow_load(_model_id):
        load_started.set()
        allow_load.wait(timeout=5)
        return StubModel()

    monkeypatch.setattr(server, "hash_missing", spy_hash_missing)
    monkeypatch.setattr(server, "load_model", slow_load)
    t = threading.Thread(target=server.boot, daemon=True)
    t.start()
    assert load_started.wait(timeout=5)
    assert hash_done.wait(timeout=5)
    # 等待 boot 在 loader.join() 之前清掉 S.task（此时 load_model 仍阻塞在 allow_load.wait）
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and server.S.task is not None:
        time.sleep(0.01)
    assert seen_task["after_scan"] == {"stage": "scan"}
    assert server.S.phase == "loading" and server.S.task is None
    allow_load.set()
    t.join(timeout=5)
    assert not t.is_alive() and server.S.phase == "ready" and server.S.task is None


def test_rescan_cancel_handoff_is_atomic(ready, monkeypatch):
    """扫描结束交接与并发 rescan(cancel_current=True) 原子化：取消信号绝不会误杀新扫描且漏掉重扫。"""
    lock = threading.Lock()
    state_lock = threading.Lock()
    cancel_ev = threading.Event()
    monkeypatch.setattr(ready.S, "scan_lock", lock)
    monkeypatch.setattr(ready.S, "scan_state_lock", state_lock)
    monkeypatch.setattr(ready.S, "cancel_scan", cancel_ev)
    monkeypatch.setattr(ready.S, "rescan_again", False)
    monkeypatch.setattr(ready.S, "task", None)

    # 1) 单次交接断言：scan_finished 保持 scan_lock 锁定并清掉 cancel_scan/rescan_again 后再启动新线程
    lock.acquire()
    assert ready.rescan(cancel_current=True) == "queued"
    assert ready.S.rescan_again and cancel_ev.is_set()

    handoff = {}

    def capture_handoff():
        handoff["locked"] = ready.S.scan_lock.locked()
        handoff["rescan_again"] = ready.S.rescan_again
        handoff["cancel_set"] = ready.S.cancel_scan.is_set()
        handoff["task"] = ready.S.task
        ready.scan_finished()

    monkeypatch.setattr(ready, "_start_rescan_thread", capture_handoff)
    ready.scan_finished()
    assert handoff == {"locked": True, "rescan_again": False, "cancel_set": False, "task": {"stage": "scan"}}
    assert not lock.locked() and not ready.S.rescan_again and ready.S.task is None

    # 2) 高频并发交接压测：取消与 scan_finished 并发竞争，最终必有一轮未被取消的完整扫描落地且锁归还
    runs = []
    runs_lock = threading.Lock()
    active_threads = []

    def simulated_thread():
        def worker():
            try:
                time.sleep(0.001)
                cancelled = ready.S.cancel_scan.is_set()
                with runs_lock:
                    runs.append(cancelled)
            finally:
                ready.scan_finished()

        th = threading.Thread(target=worker, daemon=True)
        with runs_lock:
            active_threads.append(th)
        th.start()

    monkeypatch.setattr(ready, "_start_rescan_thread", simulated_thread)

    def caller():
        for _ in range(25):
            ready.rescan(cancel_current=True)
            time.sleep(0.0005)

    callers = [threading.Thread(target=caller) for _ in range(4)]
    for c in callers:
        c.start()
    for c in callers:
        c.join(timeout=10)

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and (lock.locked() or ready.S.rescan_again):
        time.sleep(0.005)
    for th in list(active_threads):
        th.join(timeout=5)

    assert len(runs) >= 1
    assert runs[-1] is False  # 最后一轮扫描一定未被误取消
    assert not lock.locked() and not ready.S.rescan_again and ready.S.task is None


def test_group_and_similar_endpoints(ready, monkeypatch):
    """/api/group/{pid} 返回同组按时间排序成员；/api/similar/{pid} 排除同组、按相似度排序、支持筛选与标 same。"""
    from backend.indexer import timestamp

    h = 0x0F0F_3C3C_5A5A_6969
    meta = {
        1: {"path": "/p/1.jpg", "name": "1.jpg", "bytes": 100, "width": 10, "height": 10,
            "taken_at": "2025-05-01 10:00:00", "kind": "photo"},
        2: {"path": "/p/2.jpg", "name": "2.jpg", "bytes": 100, "width": 10, "height": 10,
            "taken_at": "2025-05-01 10:00:05", "kind": "photo"},
        3: {"path": "/p/3.jpg", "name": "3.jpg", "bytes": 100, "width": 10, "height": 10,
            "taken_at": "2025-05-02 10:00:00", "kind": "photo"},
        4: {"path": "/p/Screenshot_4.png", "name": "Screenshot_4.png", "bytes": 100, "width": 10, "height": 10,
            "taken_at": "2024-05-01 10:00:00", "kind": "screenshot"},
    }
    snap = ready.Snapshot(
        ids=[1, 2, 3, 4], meta=meta, pos={1: 0, 2: 1, 3: 2, 4: 3},
        group_of={1: 1, 2: 1, 3: 3, 4: 4}, members={1: [1, 2], 3: [3], 4: [4]},
        hashes=np.array([h, h, h ^ 1, h], dtype=np.uint64),
        hashed=np.array([True, True, True, True]),
    )
    snap.mat = torch.tensor([[1.0, 0.0], [0.99, 0.14], [0.9, 0.435], [0.6, 0.8]], dtype=torch.float32)
    snap.is_shot = torch.tensor([False, False, False, True])
    snap.times = torch.tensor([timestamp(meta[i]["taken_at"]) for i in (1, 2, 3, 4)], dtype=torch.float64)
    monkeypatch.setattr(ready.S, "snap", snap)

    # /api/group/{pid}
    status, grp = call("GET", "/api/group/2")
    assert status == 200 and [r["id"] for r in grp["results"]] == [1, 2] and grp["results"][0]["count"] == 2
    assert call("GET", "/api/group/999") == (404, {"detail": {"code": "photo_not_found"}})

    # /api/similar/{pid}：排除同组 [1, 2]，3 排第一且因 dHash 只差 1 位标 same=True，4 排第二
    status, sim = call("GET", "/api/similar/1")
    assert status == 200
    assert [(r["id"], r.get("same", False)) for r in sim["results"]] == [(3, True), (4, False)]

    # kind 筛选与时间筛选
    status, shots = call("GET", "/api/similar/1", params={"kind": "screenshot"})
    assert status == 200 and [r["id"] for r in shots["results"]] == [4]

    start_2025 = timestamp("2025-01-01 00:00:00")
    status, y2025 = call("GET", "/api/similar/1", params={"start": start_2025})
    assert status == 200 and [r["id"] for r in y2025["results"]] == [3]

    assert call("GET", "/api/similar/999") == (404, {"detail": {"code": "photo_not_found"}})


def test_thumb_and_photo_etag_304_and_no_cache(library, ready, tmp_path, monkeypatch):
    """/thumb/{pid} 与 /photo/{pid} 返回 Cache-Control: no-cache 与 ETag，支持 304 并在文件改动后立即刷新。"""
    _, cfg = library
    monkeypatch.setattr(ready, "CFG", cfg)
    thumbs = tmp_path / "index" / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    t1 = make_photo(thumbs / "1.jpg", color=(50, 100, 150), size=(48, 36))

    # 1) /thumb/{pid}：200 → If-None-Match 304（含弱 ETag / 多值）→ 修改文件后回 200 新 ETag
    r1 = call_raw("GET", "/thumb/1")
    assert r1.status_code == 200 and r1.headers["cache-control"] == "no-cache"
    etag1 = r1.headers["etag"]
    assert etag1.startswith('"') and etag1.endswith('"')
    assert r1.content == t1.read_bytes()

    r304 = call_raw("GET", "/thumb/1", headers={"If-None-Match": etag1})
    assert r304.status_code == 304 and r304.content == b"" and r304.headers["etag"] == etag1
    assert r304.headers["cache-control"] == "no-cache"

    assert call_raw("GET", "/thumb/1", headers={"If-None-Match": f"W/{etag1}"}).status_code == 304
    assert call_raw("GET", "/thumb/1", headers={"If-None-Match": f'"other", {etag1}'}).status_code == 304

    make_photo(t1, color=(220, 30, 30), size=(64, 48))
    os.utime(t1, ns=(1_700_000_005_000_000_000, 1_700_000_005_000_000_000))
    r_fresh = call_raw("GET", "/thumb/1", headers={"If-None-Match": etag1})
    assert r_fresh.status_code == 200 and r_fresh.headers["etag"] != etag1 and r_fresh.content == t1.read_bytes()
    assert call_raw("GET", "/thumb/999").status_code == 404

    # 2) /photo/{pid}：直出快路径与转码路径均带 no-cache + ETag，304 短路不解码，原地修改后立即刷新
    src = make_photo(tmp_path / "orig.jpg", color=(80, 160, 200), size=(64, 48), orientation=1)
    monkeypatch.setattr(ready.S, "snap", ready.Snapshot(ids=[1], meta={1: {"path": str(src)}}))

    p1 = call_raw("GET", "/photo/1")
    assert p1.status_code == 200 and p1.headers["cache-control"] == "no-cache"
    p_etag = p1.headers["etag"]
    assert p1.content == src.read_bytes()

    # 命中 304 时不应调用 Image.open
    real_open = Image.open
    monkeypatch.setattr(Image, "open", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not decode")))
    p304 = call_raw("GET", "/photo/1", headers={"If-None-Match": p_etag})
    assert p304.status_code == 304 and p304.content == b"" and p304.headers["etag"] == p_etag
    monkeypatch.setattr(Image, "open", real_open)

    # 不同 fmt/max_side 的 ETag 互不冲突
    p_png = call_raw("GET", "/photo/1", params={"fmt": "png"}, headers={"If-None-Match": p_etag})
    assert p_png.status_code == 200 and p_png.headers["cache-control"] == "no-cache"
    assert p_png.headers["etag"] != p_etag
    assert call_raw("GET", "/photo/1", params={"fmt": "png"},
                    headers={"If-None-Match": p_png.headers["etag"]}).status_code == 304

    # 原图原地修改后旧 ETag 失效返回新内容
    make_photo(src, color=(10, 20, 240), size=(96, 72), orientation=1)
    os.utime(src, ns=(1_700_000_009_000_000_000, 1_700_000_009_000_000_000))
    p_fresh = call_raw("GET", "/photo/1", headers={"If-None-Match": p_etag})
    assert p_fresh.status_code == 200 and p_fresh.headers["etag"] != p_etag and p_fresh.content == src.read_bytes()


def test_export_dedup_numbered_copies_and_max_length(library, ready, tmp_path, monkeypatch):
    """同名异内容（含同大小异内容）产生 _1/_2 后，重复导出相同批次应比对已有序号文件并跳过；ids 超 5000 拒收。"""
    photos, cfg = library
    sub_a, sub_b, sub_c = photos / "a", photos / "b", photos / "c"
    for d in (sub_a, sub_b, sub_c):
        d.mkdir()
    # a 与 b 字节长度相同但内容不同；c 长度也不同
    p1 = sub_a / "dup.jpg"
    p2 = sub_b / "dup.jpg"
    p3 = sub_c / "dup.jpg"
    p1.write_bytes(b"AAAA" * 64)
    p2.write_bytes(b"BBBB" * 64)
    p3.write_bytes(b"CCCC" * 96)
    dest = tmp_path / "out"
    dest.mkdir()

    meta = {1: {"path": str(p1), "name": "dup.jpg"}, 2: {"path": str(p2), "name": "dup.jpg"},
            3: {"path": str(p3), "name": "dup.jpg"}}
    snap = ready.Snapshot(ids=[1, 2, 3], meta=meta, pos={1: 0, 2: 1, 3: 2},
                          group_of={1: 1, 2: 2, 3: 3}, members={1: [1], 2: [2], 3: [3]})
    monkeypatch.setattr(ready, "CFG", cfg)
    monkeypatch.setattr(ready.S, "snap", snap)

    # 首次导出：3 张同名不同内容分别落盘为 dup.jpg / dup_1.jpg / dup_2.jpg
    st, r1 = call("POST", "/api/export", json={"ids": [1, 2, 3], "dest": str(dest)})
    assert st == 200 and r1["copied"] == 3 and r1["skipped"] == 0
    assert (dest / "dup.jpg").read_bytes() == p1.read_bytes()
    assert (dest / "dup_1.jpg").read_bytes() == p2.read_bytes()
    assert (dest / "dup_2.jpg").read_bytes() == p3.read_bytes()

    # 重复导出同一批次（任意顺序）：分别命中 dup.jpg / dup_1.jpg / dup_2.jpg，全部跳过且不产生 dup_3.jpg
    st, r2 = call("POST", "/api/export", json={"ids": [3, 2, 1], "dest": str(dest)})
    assert st == 200 and r2["copied"] == 0 and r2["skipped"] == 3 and r2["failed"] == []
    assert not (dest / "dup_3.jpg").exists()

    # ids 超过 max_length=5000 被拒绝（422）
    res_over = call_raw("POST", "/api/export", json={"ids": list(range(5001)), "dest": str(dest)})
    assert res_over.status_code == 422


def test_boot_index_new_error_keeps_ready_and_triggers_queued_rescan(library, monkeypatch):
    """boot() 进入 ready 后若 index_new() 抛异常：保持 ready 与 scan_failed 警告，并正常触发已排队的重扫。"""
    from backend import server

    _, cfg = library
    lock = threading.Lock()
    monkeypatch.setattr(server, "CFG", cfg)
    monkeypatch.setattr(server.S, "phase", "starting")
    monkeypatch.setattr(server.S, "stage", "reading_index")
    monkeypatch.setattr(server.S, "error", None)
    monkeypatch.setattr(server.S, "warning", None)
    monkeypatch.setattr(server.S, "task", None)
    monkeypatch.setattr(server.S, "model", None)
    monkeypatch.setattr(server.S, "bg", None)
    monkeypatch.setattr(server.S, "snap", None)
    monkeypatch.setattr(server.S, "scan_lock", lock)
    monkeypatch.setattr(server.S, "scan_state_lock", threading.Lock())
    monkeypatch.setattr(server.S, "cancel_scan", threading.Event())
    monkeypatch.setattr(server.S, "rescan_again", False)
    monkeypatch.setattr(server, "model_cached", lambda _m: True)
    monkeypatch.setattr(server, "load_model", lambda _m: StubModel())

    # 1) 无排队重扫时：异常降级为 scan_failed 警告，服务保持 ready 且接口正常可用
    def fail_index_new(_con, _sync):
        assert server.S.phase == "ready"
        server.S.task = {"stage": "embed", "done": 1, "total": 10}
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(server, "index_new", fail_index_new)
    server.boot()
    assert server.S.phase == "ready" and server.S.stage is None and server.S.error is None
    assert server.S.warning == {"code": "scan_failed", "detail": "RuntimeError: CUDA out of memory"}
    assert server.S.task is None and not lock.locked()

    st, body = call("GET", "/api/status")
    assert st == 200 and body["phase"] == "ready" and body["searchable"] is True
    assert body["error"] is None and body["warning"]["code"] == "scan_failed"
    assert call("GET", "/api/recent")[0] == 200

    # 2) index_new() 失败前已有重扫排队：scan_finished() 见 S.phase == "ready" 正常交接触发重扫而不丢弃
    rescan_started = []

    def fail_after_queuing(_con, _sync):
        assert server.S.phase == "ready"
        assert server.rescan() == "queued"
        raise RuntimeError("disk full")

    def fake_start_rescan_thread():
        rescan_started.append({
            "phase": server.S.phase,
            "warning": server.S.warning,
            "locked": server.S.scan_lock.locked(),
            "rescan_again": server.S.rescan_again,
            "task": server.S.task,
        })
        server.scan_finished()

    monkeypatch.setattr(server, "index_new", fail_after_queuing)
    monkeypatch.setattr(server, "_start_rescan_thread", fake_start_rescan_thread)
    server.boot()
    assert len(rescan_started) == 1
    assert rescan_started[0] == {
        "phase": "ready",
        "warning": {"code": "scan_failed", "detail": "RuntimeError: disk full"},
        "locked": True,
        "rescan_again": False,
        "task": {"stage": "scan"},
    }
    assert server.S.phase == "ready" and server.S.error is None
    assert server.S.warning == {"code": "scan_failed", "detail": "RuntimeError: disk full"}
    assert server.S.task is None and not lock.locked()


def test_legacy_dirty_taken_at_db_recovers_in_snapshot_and_boot(library, monkeypatch):
    """Issue #2：含 v0.4.0 遗留脏 taken_at 的旧库，build_snapshot 与 boot 均正常恢复且不入 snap.years。"""
    from backend import server
    from backend.common import open_db

    _, cfg = library
    con = open_db(cfg["index_dir"])
    try:
        emb = np.array([1.0, 0.0], dtype=np.float16).tobytes()
        rows = [
            (1, "/p/ok.jpg", "2025-05-01 10:00:00"),
            (2, "/p/epoch_local.jpg", "1970-01-01 08:00:00"),
            (3, "/p/epoch_utc.jpg", "1970-01-01 00:00:00"),
            (4, "/p/y1900.jpg", "1900-01-01 00:00:00"),
            (5, "/p/y0001.jpg", "0001-01-01 00:00:00"),
            (6, "/p/y9999.jpg", "9999-12-31 23:59:59"),
            (7, "/p/bad_cal.jpg", "2024-99-99 00:00:00"),
        ]
        for pid, path, taken in rows:
            con.execute(
                "INSERT INTO photos(id, path, size, mtime_ns, width, height, taken_at, embedding) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (pid, path, 100, 1, 10, 10, taken, emb),
            )
        con.commit()
    finally:
        con.close()

    monkeypatch.setattr(server, "CFG", cfg)
    snap = server.build_snapshot(with_vectors=False)
    assert len(snap.ids) == 7
    assert snap.time_of[7] is None
    assert 2024 not in {y for y, _ in snap.years}
    if os.name == "nt":
        for bad_pid in (2, 3, 4, 5, 6):
            assert snap.time_of[bad_pid] is None
        assert snap.years == [[2025, 1]]

    # 模拟真实启动 boot() 打开该旧库：不会因 Errno 22 卡死在 Startup failed
    lock = threading.Lock()
    monkeypatch.setattr(server.S, "phase", "starting")
    monkeypatch.setattr(server.S, "stage", "reading_index")
    monkeypatch.setattr(server.S, "error", None)
    monkeypatch.setattr(server.S, "warning", None)
    monkeypatch.setattr(server.S, "task", None)
    monkeypatch.setattr(server.S, "model", None)
    monkeypatch.setattr(server.S, "bg", None)
    monkeypatch.setattr(server.S, "snap", None)
    monkeypatch.setattr(server.S, "scan_lock", lock)
    monkeypatch.setattr(server.S, "scan_state_lock", threading.Lock())
    monkeypatch.setattr(server.S, "cancel_scan", threading.Event())
    monkeypatch.setattr(server.S, "rescan_again", False)
    monkeypatch.setattr(server, "model_cached", lambda _m: True)
    monkeypatch.setattr(server, "load_model", lambda _m: StubModel())
    # 跳过 sync_files 对虚拟路径 /p/*.jpg 的清理，保留旧库全部 7 条记录进入 ready
    monkeypatch.setattr(server, "scan", lambda _con: {"removed": 0, "offline": [], "pending": 0})
    monkeypatch.setattr(server, "hash_missing", lambda _con: None)
    monkeypatch.setattr(server, "index_new", lambda _con, _sync: None)

    server.boot()
    assert server.S.phase == "ready" and server.S.error is None
    assert len(server.S.snap.ids) == 7
    if os.name == "nt":
        assert server.S.snap.years == [[2025, 1]]
    st, status_body = call("GET", "/api/status")
    assert st == 200 and status_body["phase"] == "ready" and status_body["years"] == server.S.snap.years
    assert call("GET", "/api/recent")[0] == 200


def test_photo_and_thumb_tolerate_negative_mtime_and_pillow_type_error(library, ready, tmp_path, monkeypatch):
    """Issue #2：负 st_mtime（Windows FileResponse Errno 22）返回 200；Pillow TypeError 优雅降级不 500。"""
    _, cfg = library
    monkeypatch.setattr(ready, "CFG", cfg)

    src = make_photo(tmp_path / "pre1970.jpg", color=(90, 120, 150), size=(64, 48), orientation=1)
    os.utime(src, (-86400 * 2, -86400 * 2))

    thumbs = tmp_path / "index" / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    th = make_photo(thumbs / "1.jpg", color=(40, 80, 120), size=(48, 36), orientation=1)
    os.utime(th, (-86400 * 2, -86400 * 2))

    monkeypatch.setattr(
        ready.S, "snap", ready.Snapshot(ids=[1], meta={1: {"path": str(src), "bytes": src.stat().st_size}})
    )

    # 1) 真实负 mtime：/photo/{pid} 与 /thumb/{pid} 均返回 200 原字节，不抛 Errno 22 500
    r_photo = call_raw("GET", "/photo/1")
    assert r_photo.status_code == 200 and r_photo.headers["content-type"].startswith("image/jpeg")
    assert r_photo.content == src.read_bytes()
    assert r_photo.headers["cache-control"] == "no-cache" and r_photo.headers["etag"]
    assert call_raw("GET", "/photo/1", headers={"If-None-Match": r_photo.headers["etag"]}).status_code == 304

    r_thumb = call_raw("GET", "/thumb/1")
    assert r_thumb.status_code == 200 and r_thumb.content == th.read_bytes()

    # 2) 回退路径中若文件读取本身失败（OSError），返回 404（跨平台覆盖 _file_response 异常处理）
    def raise_einval(*a, **kw):
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(ready, "FileResponse", raise_einval)
    with pytest.raises(HTTPException) as exc_info:
        ready._file_response(
            tmp_path / "vanished.jpg", os.stat(src), "image/jpeg", {"Cache-Control": "no-cache"},
            detail={"code": "original_unavailable"},
        )
    assert exc_info.value.status_code == 404 and exc_info.value.detail == {"code": "original_unavailable"}

    # 3) Pillow TypeError：/photo/{pid} 返回 404 original_unavailable，/api/info/{pid} 返回 200 且 camera=None
    def raise_type_error(*a, **kw):
        raise TypeError("required argument is not an integer")

    monkeypatch.setattr(Image, "open", raise_type_error)
    assert call("GET", "/photo/1") == (404, {"detail": {"code": "original_unavailable"}})
    assert call("GET", "/api/info/1") == (200, {"bytes": src.stat().st_size, "camera": None})


def test_jxl_photo_info_and_image_query_endpoints(ready, tmp_path, monkeypatch):
    """JXL 端到端接口：/photo 转正与透明处理、/api/info 读相机、/api/image-query 多输入方式、损坏 JXL 无 500。"""
    # 1) 旋转 + EXIF 相机的 JXL
    rot_img = Image.new("RGB", (160, 80), (15, 25, 35))
    for x in range(30):
        for y in range(30):
            rot_img.putpixel((x, y), (250, 20, 20))
    exif = Image.Exif()
    exif[271] = "Sony"
    exif[272] = "ILCE-7M4"
    exif[274] = 6
    rot_jxl = tmp_path / "rot.jxl"
    rot_img.save(rot_jxl, "JXL", exif=exif.tobytes(), lossless=True)

    # 2) RGBA 透明 JXL
    rgba = Image.new("RGBA", (64, 48), (0, 0, 0, 0))
    for x in range(20, 44):
        for y in range(12, 36):
            rgba.putpixel((x, y), (30, 40, 50, 255))
    alpha_jxl = tmp_path / "alpha.jxl"
    rgba.save(alpha_jxl, "JXL", lossless=True)

    # 3) 损坏 JXL（裸流与容器头均触发 pillow-jxl-plugin RuntimeError）
    bad_bare = tmp_path / "bad_bare.jxl"
    bad_bare.write_bytes(b"\xff\x0a\x00\x01\x02")
    bad_box = tmp_path / "bad_box.jxl"
    bad_box.write_bytes(b"\x00\x00\x00\x0cJXL \r\n\x87\n\x00\x01")

    meta = {
        1: {"path": str(rot_jxl), "name": "rot.jxl", "bytes": 111, "width": 80, "height": 160,
            "taken_at": None, "kind": "photo"},
        2: {"path": str(alpha_jxl), "name": "alpha.jxl", "bytes": 222, "width": 64, "height": 48,
            "taken_at": None, "kind": "photo"},
        3: {"path": str(bad_bare), "name": "bad_bare.jxl", "bytes": 333, "width": 10, "height": 10,
            "taken_at": None, "kind": "photo"},
        4: {"path": str(bad_box), "name": "bad_box.jxl", "bytes": 444, "width": 10, "height": 10,
            "taken_at": None, "kind": "photo"},
    }
    snap = ready.Snapshot(
        ids=[1, 2, 3, 4], meta=meta, pos={1: 0, 2: 1, 3: 2, 4: 3},
        group_of={1: 1, 2: 2, 3: 3, 4: 4}, members={1: [1], 2: [2], 3: [3], 4: [4]},
    )
    snap.mat = torch.tensor([[0.6, 0.8], [1.0, 0.0], [0.0, 1.0], [0.0, 1.0]])
    snap.is_shot = torch.tensor([False, False, False, False])
    monkeypatch.setattr(ready.S, "snap", snap)

    # /photo/{pid}：旋转 JXL 转正、RGBA JXL 分别保留 alpha / 合成浅色底、损坏 JXL 404 不 500
    r_rot = call_raw("GET", "/photo/1")
    assert r_rot.status_code == 200 and r_rot.headers["content-type"].startswith("image/jpeg")
    out_rot = Image.open(io.BytesIO(r_rot.content))
    assert out_rot.size == (80, 160)
    rr, rg, rb = out_rot.getpixel((70, 10))
    assert rr > 210 and rg < 50 and rb < 50

    r_png = call_raw("GET", "/photo/2", params={"fmt": "png"})
    assert r_png.status_code == 200
    out_png = Image.open(io.BytesIO(r_png.content))
    assert out_png.mode == "RGBA" and out_png.getpixel((0, 0))[3] == 0

    r_jpg = call_raw("GET", "/photo/2", params={"fmt": "jpeg"})
    assert r_jpg.status_code == 200
    out_jpg = Image.open(io.BytesIO(r_jpg.content))
    assert out_jpg.mode == "RGB" and all(c > 240 for c in out_jpg.getpixel((0, 0)))

    assert call("GET", "/photo/3") == (404, {"detail": {"code": "original_unavailable"}})
    assert call("GET", "/photo/4") == (404, {"detail": {"code": "original_unavailable"}})

    # /api/info/{pid}：读取 JXL 相机型号；损坏 JXL 200 回退 camera=None 不 500
    assert call("GET", "/api/info/1") == (200, {"bytes": rot_jxl.stat().st_size, "camera": "Sony ILCE-7M4"})
    assert call("GET", "/api/info/3") == (200, {"bytes": bad_bare.stat().st_size, "camera": None})
    assert call("GET", "/api/info/4") == (200, {"bytes": bad_box.stat().st_size, "camera": None})

    # /api/image-query + /api/image-search/{qid}：image/jxl、octet-stream、JSON path 与损坏 JXL
    jxl_bytes = rot_jxl.read_bytes()
    st1, q1 = call("POST", "/api/image-query", content=jxl_bytes, headers={"Content-Type": "image/jxl"})
    assert st1 == 200 and q1["preview"].startswith("data:image/jpeg;base64,")
    assert (q1["width"], q1["height"]) == (80, 160)

    st2, q2 = call(
        "POST", "/api/image-query", content=jxl_bytes, headers={"Content-Type": "application/octet-stream"}
    )
    assert st2 == 200 and q2["qid"] == q1["qid"]

    st3, q3 = call("POST", "/api/image-query", json={"path": str(rot_jxl)})
    assert st3 == 200 and q3["qid"] == q1["qid"]

    st_s, page = call("GET", f"/api/image-search/{q1['qid']}")
    assert st_s == 200 and page["results"][0]["id"] == 2 and page["results"][0]["score"] == 1.0

    # 损坏 JXL 均返回 400 image_unreadable，不 500
    for bad_file in (bad_bare, bad_box):
        raw = bad_file.read_bytes()
        assert call("POST", "/api/image-query", content=raw, headers={"Content-Type": "image/jxl"}) == (
            400, {"detail": {"code": "image_unreadable"}}
        )
        assert call("POST", "/api/image-query", content=raw, headers={"Content-Type": "application/octet-stream"}) == (
            400, {"detail": {"code": "image_unreadable"}}
        )
        assert call("POST", "/api/image-query", json={"path": str(bad_file)}) == (
            400, {"detail": {"code": "image_unreadable"}}
        )

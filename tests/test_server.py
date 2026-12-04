"""后端接口里不依赖真模型的行为。"""
import asyncio
import io
import json
import threading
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


def test_duplicates_endpoint(ready, monkeypatch):
    """按组返回，每组第一张带组标题；一组不拆到两页。"""
    from test_duplicates import LIBRARY, snapshot

    snap = snapshot(LIBRARY)
    snap.time_of = {r[0]: None for r in LIBRARY}
    monkeypatch.setattr(ready.S, "snap", snap)
    status, page = call("GET", "/api/duplicates", params={"limit": 1})
    assert status == 200 and page["has_more"] and (page["groups"], page["total"]) == (3, 6)
    assert [(r["id"], r["dup"]["role"]) for r in page["results"]] == [(1, "keep"), (2, "identical")]
    assert page["results"][0]["dup"]["head"] == {"cat": "identical", "cats": ["identical"], "n": 2,
                                                 "extra": 5_000_000, "taken": "2025-05-01 10:00:00"}
    assert "head" not in page["results"][1]["dup"]
    _, page = call("GET", "/api/duplicates", params={"cat": "similar"})
    assert [r["id"] for r in page["results"]] == [8, 7] and page["counts"]["similar"] == 1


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

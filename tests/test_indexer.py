import errno
import io
import os
import sys
import threading

import numpy as np
import torch
from conftest import make_photo
from PIL import Image

from backend.common import open_db, register_jxl
from backend.indexer import (
    EXTS,
    dhash,
    embed_pending,
    exif_time,
    hash_pending,
    is_under,
    load_index,
    needs_regroup,
    open_image,
    photo_kind,
    prepare,
    sync_files,
    timestamp,
)


def smooth_image(seed, size=(800, 600)):
    """平滑的随机图（小网格放大），像照片一样有大块明暗变化。"""
    grid = (np.random.default_rng(seed).random((6, 8, 3)) * 255).astype("uint8")
    return Image.fromarray(grid).resize(size, Image.BICUBIC)


def bits_apart(a, b):
    return bin((a ^ b) & (2**64 - 1)).count("1")


def test_sync_adds_changes_and_removes(library):
    photos, cfg = library
    a = make_photo(photos / "a.jpg")
    (photos / "sub").mkdir()
    make_photo(photos / "sub" / "b.jpg")  # 子文件夹也要扫到
    con = open_db(cfg["index_dir"])
    assert sync_files(con, cfg) == {"removed": 0, "changed": 0, "offline": [], "pending": 2}

    a.unlink()
    assert sync_files(con, cfg)["removed"] == 1
    assert con.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1


def test_offline_folder_keeps_index(library):
    """NAS 断开（目录无法访问）时，不能把里面的照片当作已删除。"""
    photos, cfg = library
    make_photo(photos / "a.jpg")
    con = open_db(cfg["index_dir"])
    sync_files(con, cfg)
    photos.rename(photos.with_name("photos_offline"))  # 模拟目录暂时访问不到
    result = sync_files(con, cfg)
    assert result["removed"] == 0
    assert result["offline"] == cfg["photo_dirs"]
    assert result["pending"] == 0
    assert embed_pending(con, CountingModel(), cfg)["failed"] == 0
    assert con.execute("SELECT error FROM photos").fetchall() == [(None,)]
    photos.with_name("photos_offline").rename(photos)
    assert sync_files(con, cfg)["pending"] == 1  # 恢复后自动续建，无需手动重试
    assert embed_pending(con, CountingModel(), cfg)["embedded"] == 1


def test_removed_folder_drops_its_photos(library):
    """从配置里移除的文件夹，它下面的照片应从索引中去掉。"""
    photos, cfg = library
    make_photo(photos / "a.jpg")
    con = open_db(cfg["index_dir"])
    sync_files(con, cfg)
    assert sync_files(con, {**cfg, "photo_dirs": []})["removed"] == 1


def test_photo_kind_and_is_under():
    assert photo_kind(r"D:\x\Screenshot_20250101_120000.jpg") == "screenshot"
    assert photo_kind("/x/截屏2025-01-01.png") == "screenshot"
    assert photo_kind("/x/Screen Shot 2019-05-01 at 10.00.00.png") == "screenshot"  # 旧版 macOS
    assert photo_kind("/x/スクリーンショット 2025-01-01 10.00.00.png") == "screenshot"
    assert photo_kind("/x/Bildschirmfoto 2025-01-01 um 10.00.00.png") == "screenshot"
    assert photo_kind(r"D:\x\IMG_20250101_120000.jpg") == "photo"
    assert is_under(r"D:\Photos\2025\a.jpg", r"D:\photos")
    assert not is_under(r"D:\Photos2\a.jpg", r"D:\Photos")


def test_prepare_reads_exif_and_rotation(tmp_path):
    src = make_photo(tmp_path / "r.jpg", size=(80, 40), taken="2024:05:01 10:20:30", orientation=6)
    im, w, h, taken, dh = prepare(src, tmp_path / "t.jpg", 0)
    assert (w, h) == (40, 80)  # 方向 6 表示需要旋转 90°，宽高互换
    assert im.size == (40, 80)
    assert taken == "2024-05-01 10:20:30"
    assert (tmp_path / "t.jpg").exists()
    assert -2**63 <= dh < 2**63  # 能直接存进 SQLite 的 INTEGER


def test_dhash_tells_copies_from_other_photos():
    """压缩、缩小过的副本 dHash 只差几位；另一张照片差得多。"""
    photo = smooth_image(0)
    buf = io.BytesIO()
    photo.resize((400, 300)).save(buf, "JPEG", quality=60)
    copy = Image.open(buf)
    assert bits_apart(dhash(photo), dhash(copy)) <= 4
    assert bits_apart(dhash(photo), dhash(smooth_image(1))) >= 16


class CountingModel:
    """代替真模型：记下每次编码几张，返回固定向量。"""
    def __init__(self):
        self.calls = []

    def encode(self, items, **kw):
        self.calls.append(len(items))
        return np.ones((len(items), 4), dtype=np.float32) / 2


def test_embed_reports_progress_every_few_photos(library):
    """每编完 8 张就写库、报进度（没有显卡时一批 64 张要两分钟）；坏图记下错误，不影响其他照片。"""
    photos, cfg = library
    for k in range(20):
        make_photo(photos / f"p{k:02}.jpg", color=(k * 10, 80, 40))
    (photos / "broken.jpg").write_bytes(b"not a jpeg")
    con = open_db(cfg["index_dir"])
    sync_files(con, cfg)
    model, seen = CountingModel(), []
    stats = embed_pending(con, model, cfg, progress=lambda done, total: seen.append((done, total)))
    assert model.calls == [8, 8, 4]
    assert seen[0] == (0, 21) and seen[-1] == (21, 21) and len(seen) >= 4
    assert stats["embedded"] == 20 and stats["failed"] == 1
    done = con.execute("SELECT COUNT(*) FROM photos WHERE embedding IS NOT NULL AND dhash IS NOT NULL").fetchone()[0]
    assert done == 20


def test_changed_file_and_old_index_get_new_dhash(library):
    """改过的照片 dHash 清空、重新算；0.1.0 建的旧索引从缩略图补算，缩略图丢了就跳过。"""
    photos, cfg = library
    a = make_photo(photos / "a.jpg")
    make_photo(photos / "b.jpg")
    con = open_db(cfg["index_dir"])
    sync_files(con, cfg)
    con.execute("UPDATE photos SET embedding=x'00', dhash=NULL")  # 模拟旧索引：已编码、没有 dHash
    aid = con.execute("SELECT id FROM photos WHERE path=?", (str(a),)).fetchone()[0]
    smooth_image(0).save(f"{cfg['index_dir']}/thumbs/{aid}.jpg")  # 只有 a 的缩略图还在
    assert hash_pending(con, cfg) == 2
    rows = dict(con.execute("SELECT path, dhash FROM photos").fetchall())
    assert rows[str(a)] is not None and rows[str(photos / "b.jpg")] is None

    make_photo(a, color=(10, 20, 30), size=(70, 50))  # 照片被改过
    sync_files(con, cfg)
    assert con.execute("SELECT dhash FROM photos WHERE path=?", (str(a),)).fetchone()[0] is None


def test_open_db_enables_wal_and_busy_timeout(tmp_path):
    con = open_db(tmp_path)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 15000
    finally:
        con.close()


def test_scan_isolates_subdir_permission_error_and_skips_system_dirs(library, monkeypatch):
    """单个子目录无权限时只跳过该子目录，不能把整个根目录标成 offline；系统/NAS 缩略图目录一律跳过。"""
    photos, cfg = library
    make_photo(photos / "root.jpg")
    (photos / "ok").mkdir()
    make_photo(photos / "ok" / "good.jpg")
    restricted = photos / "restricted"
    restricted.mkdir()
    make_photo(restricted / "secret.jpg")
    for name in ("@eaDir", "$RECYCLE.BIN", "System Volume Information", "#recycle", "__MACOSX", ".Trash-1000"):
        d = photos / name
        d.mkdir()
        make_photo(d / "ignored.jpg")

    real_scandir = os.scandir

    def fake_scandir(path):
        if os.path.normcase(str(path)) == os.path.normcase(str(restricted)):
            raise PermissionError("access denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)
    con = open_db(cfg["index_dir"])
    try:
        result = sync_files(con, cfg)
        assert result == {"removed": 0, "changed": 0, "offline": [], "pending": 2}
        paths = {r[0] for r in con.execute("SELECT path FROM photos")}
        assert paths == {str(photos / "root.jpg"), str(photos / "ok" / "good.jpg")}
    finally:
        con.close()


def test_scan_protects_disconnected_subdir_index(library, monkeypatch):
    """子目录遇到非权限类断连（如 EIO）时跳过但保护其已有索引，避免误删。"""
    photos, cfg = library
    make_photo(photos / "root.jpg")
    sub = photos / "mount"
    sub.mkdir()
    make_photo(sub / "keep.jpg")
    con = open_db(cfg["index_dir"])
    try:
        assert sync_files(con, cfg)["pending"] == 2
        real_scandir = os.scandir

        def fake_scandir(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(sub)):
                raise OSError(errno.EIO, "network disconnected")
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", fake_scandir)
        res = sync_files(con, cfg)
        assert res["offline"] == [] and res["removed"] == 0
        assert res["pending"] == 1
        assert embed_pending(con, CountingModel(), cfg)["embedded"] == 1
        assert con.execute("SELECT path, error FROM photos WHERE embedding IS NULL").fetchall() == [
            (str(sub / "keep.jpg"), None)]
    finally:
        con.close()


def test_permission_loss_keeps_previous_index_until_real_deletion(library, monkeypatch):
    photos, cfg = library
    sub = photos / "restricted"
    sub.mkdir()
    path = make_photo(sub / "kept.jpg")
    con = open_db(cfg["index_dir"])
    try:
        sync_files(con, cfg)
        embed_pending(con, CountingModel(), cfg)
        pid = con.execute("SELECT id FROM photos").fetchone()[0]
        thumb = photos.parent / "index" / "thumbs" / f"{pid}.jpg"
        real_scandir = os.scandir

        def deny(folder):
            if str(folder) == str(sub):
                raise PermissionError("temporarily unavailable")
            return real_scandir(folder)

        with monkeypatch.context() as m:
            m.setattr(os, "scandir", deny)
            assert sync_files(con, cfg) == {"removed": 0, "changed": 0, "offline": [], "pending": 0}
            assert thumb.is_file()
        assert sync_files(con, cfg)["pending"] == 0
        path.unlink()
        assert sync_files(con, cfg)["removed"] == 1
        assert not thumb.exists()
    finally:
        con.close()


def test_retry_only_visible_failed_files(library):
    photos, cfg = library
    broken = photos / "bad.jpg"
    broken.write_bytes(b"broken")
    make_photo(photos / "good.jpg")
    con = open_db(cfg["index_dir"])
    try:
        sync_files(con, cfg)
        assert embed_pending(con, CountingModel(), cfg)["failed"] == 1
        assert sync_files(con, cfg)["pending"] == 0  # 启动时不重试
        offline = photos.with_name("offline")
        photos.rename(offline)
        assert sync_files(con, cfg, retry_failed=True)["pending"] == 0
        offline.rename(photos)
        assert sync_files(con, cfg, retry_failed=True)["pending"] == 1
        assert con.execute("SELECT path FROM photos WHERE embedding IS NULL").fetchall() == [(str(broken),)]
    finally:
        con.close()


def test_exif_time_fallback_and_suffixes():
    exif = Image.Exif()
    exif.get_ifd(0x8769)[36867] = "0000:00:00 00:00:00"
    exif.get_ifd(0x8769)[36868] = "2024:06:15 08:09:10.456+08:00"
    assert exif_time(exif) == "2024-06-15 08:09:10"

    exif2 = Image.Exif()
    exif2[306] = "2023:12:31 23:59:59Z"
    assert exif_time(exif2) == "2023-12-31 23:59:59"

    exif3 = Image.Exif()
    exif3.get_ifd(0x8769)[36867] = "0000:00:00 00:00:00"
    assert exif_time(exif3) is None


def test_prepare_handles_extreme_mtime_and_transparent_png(tmp_path):
    """异常 mtime_ns（负数或超范围）回退 taken=None 而非抛错；透明 PNG 合成浅色底而非纯黑。"""
    src = tmp_path / "alpha.png"
    rgba = Image.new("RGBA", (64, 48), (0, 0, 0, 0))
    for x in range(20, 44):
        for y in range(12, 36):
            rgba.putpixel((x, y), (20, 30, 40, 255))
    rgba.save(src, "PNG")

    im, w, h, taken, _ = prepare(src, tmp_path / "t1.jpg", -10**18)
    assert (w, h) == (64, 48) and taken is None
    assert im.getpixel((0, 0)) == (255, 255, 255)  # 透明背景合成浅色底
    assert im.getpixel((32, 24)) == (20, 30, 40)

    _, _, _, taken_huge, _ = prepare(src, tmp_path / "t2.jpg", 10**22)
    assert taken_huge is None


def test_open_image_thumbnail_before_transpose_preserves_rotation(tmp_path):
    """大图先 thumbnail 再 exif_transpose：方向 6 旋转后宽高与像素位置均正确。"""
    img = Image.new("RGB", (1600, 800), (10, 10, 10))
    for x in range(200):
        for y in range(200):
            img.putpixel((x, y), (250, 20, 20))  # 原始左上角红色
    exif = Image.Exif()
    exif[274] = 6  # 顺时针旋转 90°：原始左上角应落到旋转后的右上角
    path = tmp_path / "big.png"
    img.save(path, "PNG", exif=exif.tobytes())

    out, w, h, _ = open_image(path)
    assert (w, h) == (800, 1600)
    assert out.size == (512, 1024)
    r, g, b = out.getpixel((500, 10))  # 旋转后的右上角应为红色
    assert r > 220 and g < 40 and b < 40


def test_signature_change_clears_group_id(library):
    photos, cfg = library
    make_photo(photos / "a.jpg")
    con = open_db(cfg["index_dir"])
    try:
        sync_files(con, cfg)
        con.execute("UPDATE photos SET embedding=x'0000', group_id=1")
        con.commit()
        assert not needs_regroup(con)
        sync_files(con, {**cfg, "model": "other/model"})
        emb, gid = con.execute("SELECT embedding, group_id FROM photos").fetchone()
        assert emb is None and gid is None
    finally:
        con.close()


def test_embed_cpu_batch_size_and_cancel(library):
    photos, cfg = library
    for k in range(8):
        make_photo(photos / f"p{k:02}.jpg", color=(k * 20, 60, 40))
    con = open_db(cfg["index_dir"])
    try:
        sync_files(con, cfg)
        cancel = threading.Event()

        class CpuCancellingModel(CountingModel):
            device = torch.device("cpu")

            def encode(self, items, **kw):
                out = super().encode(items, **kw)
                cancel.set()  # 编完第一批（2 张）后触发取消
                return out

        model = CpuCancellingModel()
        stats = embed_pending(con, model, cfg, cancel=cancel)
        assert model.calls == [2]
        assert stats["cancelled"] is True and stats["embedded"] == 2
        embedded_count = con.execute("SELECT COUNT(*) FROM photos WHERE embedding IS NOT NULL").fetchone()[0]
        assert embedded_count == 2
    finally:
        con.close()


def test_hash_pending_respects_cancel(library):
    photos, cfg = library
    a = make_photo(photos / "a.jpg")
    con = open_db(cfg["index_dir"])
    try:
        sync_files(con, cfg)
        con.execute("UPDATE photos SET embedding=x'00', dhash=NULL")
        aid = con.execute("SELECT id FROM photos WHERE path=?", (str(a),)).fetchone()[0]
        smooth_image(0).save(f"{cfg['index_dir']}/thumbs/{aid}.jpg")
        cancel = threading.Event()
        cancel.set()
        assert hash_pending(con, cfg, cancel=cancel) == 0
        assert con.execute("SELECT dhash FROM photos WHERE id=?", (aid,)).fetchone()[0] is None
    finally:
        con.close()


def test_timestamp_fromisoformat_valid_and_invalid():
    from datetime import datetime

    expected = datetime(2024, 5, 1, 10, 20, 30).timestamp()
    assert timestamp("2024-05-01 10:20:30") == expected
    assert timestamp(None) is None
    assert timestamp("") is None
    assert timestamp("not-a-date") is None
    assert timestamp("0000-00-00 00:00:00") is None
    assert timestamp(12345) is None


def test_load_index_returns_writable_matrix_and_basename_meta(tmp_path):
    con = open_db(tmp_path)
    try:
        v1 = np.array([0.5, -0.5, 0.25, 0.75], dtype=np.float16)
        v2 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float16)
        con.execute(
            "INSERT INTO photos(id, path, size, mtime_ns, width, height, taken_at, embedding, group_id, dhash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (1, r"D:\Album\2025\IMG_001.jpg", 1234, 10, 800, 600, "2025-05-01 10:00:00", v1.tobytes(), None, 42),
        )
        con.execute(
            "INSERT INTO photos(id, path, size, mtime_ns, width, height, taken_at, embedding, group_id, dhash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (2, "/shots/Screenshot_2025.png", 567, 20, 400, 800, "bad-year", v2.tobytes(), 1, None),
        )
        con.commit()
    finally:
        con.close()

    ids, mat, meta, groups, hashes = load_index(tmp_path)
    assert ids == [1, 2]
    assert mat.dtype == np.float16 and mat.shape == (2, 4) and mat.flags.writeable
    assert np.array_equal(mat[0], v1) and np.array_equal(mat[1], v2)
    assert meta[1]["name"] == "IMG_001.jpg" and meta[1]["kind"] == "photo"
    assert meta[2]["name"] == "Screenshot_2025.png" and meta[2]["kind"] == "screenshot"
    assert groups == [1, 1]
    assert hashes == [42, None]


def test_timestamp_windows_errno22_boundaries_never_raise():
    """Issue #2：1970 前、epoch 0 本地时间、3001 后等边界 ISO 日期不得抛 OSError(Errno 22)。"""
    boundary_dates = (
        "0001-01-01 00:00:00",
        "1900-01-01 00:00:00",
        "1969-12-31 23:59:59",
        "1970-01-01 00:00:00",
        "1970-01-01 08:00:00",
        "3002-01-01 00:00:00",
        "9999-12-31 23:59:59",
    )
    for raw in boundary_dates:
        res = timestamp(raw)
        if os.name == "nt":
            assert res is None, f"expected None on Windows for {raw}, got {res!r}"
        else:
            assert res is None or isinstance(res, float)


def test_prepare_mtime_zero_returns_none_and_exif_skips_placeholder_years(tmp_path):
    """mtime_ns<=0 不写入 epoch 0 拍摄时间；exif_time 跳过 0001/9999 等占位年份并回退下一标签。"""
    src = make_photo(tmp_path / "no_exif.jpg", size=(64, 48))
    _, _, _, taken_zero, _ = prepare(src, tmp_path / "t0.jpg", 0)
    assert taken_zero is None
    _, _, _, taken_neg, _ = prepare(src, tmp_path / "tneg.jpg", -1)
    assert taken_neg is None

    exif = Image.Exif()
    exif.get_ifd(0x8769)[36867] = "0001:01:01 00:00:00"
    exif.get_ifd(0x8769)[36868] = "9999:12:31 23:59:59"
    exif[306] = "2024:05:06 07:08:09"
    assert exif_time(exif) == "2024-05-06 07:08:09"

    exif_only_placeholder = Image.Exif()
    exif_only_placeholder.get_ifd(0x8769)[36867] = "0001:01:01 00:00:00"
    exif_only_placeholder.get_ifd(0x8769)[36868] = "2101:01:01 00:00:00"
    exif_only_placeholder[306] = "1899:12:31 23:59:59"
    assert exif_time(exif_only_placeholder) is None


def test_register_jxl_normal_thread_cap_and_import_error(monkeypatch):
    """register_jxl 正常注册并限制默认解码线程上限；缺依赖触发 ImportError 时返回 False。"""
    import pillow_jxl

    assert ".jxl" in EXTS
    assert register_jxl() is True
    assert pillow_jxl.JpegXLImagePlugin.DECODE_THREADS == 2

    monkeypatch.setattr(pillow_jxl.JpegXLImagePlugin, "DECODE_THREADS", -1)
    assert register_jxl() is True
    assert pillow_jxl.JpegXLImagePlugin.DECODE_THREADS == 2

    monkeypatch.setitem(sys.modules, "pillow_jxl", None)
    assert register_jxl() is False


def test_jxl_scan_exif_rotation_alpha_and_corrupt_graceful(library, tmp_path):
    """JXL 端到端索引：大小写后缀扫描、EXIF 时间与旋转转正、RGBA 浅色底合成、损坏裸流/容器头优雅记录错误。"""
    photos, cfg = library

    # 1) 带 EXIF DateTimeOriginal + Orientation=6 的 JXL（左上角红色，顺时针旋转 90° 后落到右上角）
    rot_img = Image.new("RGB", (160, 80), (10, 10, 10))
    for x in range(30):
        for y in range(30):
            rot_img.putpixel((x, y), (250, 20, 20))
    exif = Image.Exif()
    exif[274] = 6
    exif.get_ifd(0x8769)[36867] = "2024:05:01 10:20:30"
    rot_path = photos / "rot.jxl"
    rot_img.save(rot_path, "JXL", exif=exif.tobytes(), lossless=True)

    # 2) 大写 .JXL 后缀 + RGBA 透明图
    rgba = Image.new("RGBA", (64, 48), (0, 0, 0, 0))
    for x in range(20, 44):
        for y in range(12, 36):
            rgba.putpixel((x, y), (20, 30, 40, 255))
    alpha_path = photos / "ALPHA.JXL"
    rgba.save(alpha_path, "JXL", lossless=True)

    # 3) 验证 open_image 与 prepare 对旋转和透明的处理
    im_rot, w, h, taken, dh = prepare(rot_path, tmp_path / "rot_thumb.jpg", 0)
    assert (w, h) == (80, 160)
    assert im_rot.size == (80, 160)
    assert taken == "2024-05-01 10:20:30"
    assert (tmp_path / "rot_thumb.jpg").is_file()
    assert -2**63 <= dh < 2**63
    r, g, b = im_rot.getpixel((70, 10))
    assert r > 220 and g < 40 and b < 40

    im_alpha, aw, ah, _ = open_image(alpha_path)
    assert (aw, ah) == (64, 48) and im_alpha.mode == "RGB"
    assert im_alpha.getpixel((0, 0)) == (255, 255, 255)
    assert im_alpha.getpixel((32, 24)) == (20, 30, 40)

    # 4) 损坏 .jxl（裸流 \xff\x0a 与容器头签名）在 embed_pending 中优雅记录错误且不中断正常照片
    bad_bare = photos / "bad_bare.jxl"
    bad_bare.write_bytes(b"\xff\x0a\x00\x01\x02")
    bad_box = photos / "bad_container.jxl"
    bad_box.write_bytes(b"\x00\x00\x00\x0cJXL \r\n\x87\n\x00\x01")

    con = open_db(cfg["index_dir"])
    try:
        sync = sync_files(con, cfg)
        assert sync == {"removed": 0, "changed": 0, "offline": [], "pending": 4}
        stats = embed_pending(con, CountingModel(), cfg)
        assert stats["embedded"] == 2 and stats["failed"] == 2
        rows = {
            os.path.basename(p): (emb is not None, err, dh_val, t_at)
            for p, emb, err, dh_val, t_at in con.execute(
                "SELECT path, embedding, error, dhash, taken_at FROM photos"
            )
        }
        assert rows["rot.jxl"][0] is True and rows["rot.jxl"][1] is None
        assert rows["rot.jxl"][2] is not None and rows["rot.jxl"][3] == "2024-05-01 10:20:30"
        assert rows["ALPHA.JXL"][0] is True and rows["ALPHA.JXL"][1] is None
        for bad_name in ("bad_bare.jxl", "bad_container.jxl"):
            has_emb, err, _, _ = rows[bad_name]
            assert has_emb is False and err is not None and "RuntimeError" in err
    finally:
        con.close()

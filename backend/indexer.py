"""增量建索引：扫描照片目录 → 生成缩略图 → EmbeddingGemma 2 编码 → 写入 SQLite。

只读取照片目录；缩略图和索引都写在 index 目录。新增、修改、删除的照片按路径+大小+修改时间识别，
中途中断后再次运行会接着处理未完成的部分。无法访问的目录（如 NAS 断开）保留原有索引，不当作删除。

用法：python -m backend.indexer
"""
import logging
import os
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from .common import IMAGE_TOKENS, load_config, load_model, open_db, register_heif, register_jxl

log = logging.getLogger("indexer")
EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
if register_heif():
    EXTS |= {".heic", ".heif"}
if register_jxl():
    EXTS.add(".jxl")
EMBED_SIDE = 1024  # 先缩到这个尺寸再送模型，模型内部还会按 token 预算缩放
THUMB_SIDE = 480
# 编码批大小：GPU 用 8（显存可控且速度快），CPU 用 2（单批持锁从十余秒降到数秒，降低边建索引边搜索的等待）
ENCODE_BATCH = 8
ENCODE_BATCH_CPU = 2
PREFETCH_BATCHES = 3  # 流式预取深度（批数），控制内存峰值与首批延迟
SKIP_DIRS = {
    "$recycle.bin",
    "system volume information",
    "@eadir",
    "#recycle",
    "__macosx",
    ".spotlight-v100",
    ".fseventsd",
}
_EXIF_DT_RE = re.compile(
    r"^(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:\s?(?:[Zz]|[+-]\d{2}:?\d{2}))?$"
)


def _skip_dir(name):
    low = name.lower()
    return low in SKIP_DIRS or low.startswith(".trash")


def walk_images(root, *, failed_subdirs=None):
    """用 os.scandir 遍历：Windows 上目录项自带大小和修改时间，在 NAS 上比逐个 stat 快得多。
    仅根目录本身不可访问时抛出 OSError；子目录/单文件出错时记录 warning 后跳过。"""
    stack = [(root, True)]
    while stack:
        cur, is_root = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError as err:
            if is_root:
                raise
            log.warning("跳过无法访问的子目录 %s：%s", cur, err)
            if failed_subdirs is not None and not isinstance(err, FileNotFoundError):
                failed_subdirs.append(cur)
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if not _skip_dir(e.name):
                        stack.append((e.path, False))
                elif os.path.splitext(e.name)[1].lower() in EXTS and e.is_file():
                    st = e.stat()
                    yield e.path, st.st_size, st.st_mtime_ns
            except OSError as err:
                log.warning("跳过无法读取的条目 %s：%s", e.path, err)
                if failed_subdirs is not None and not isinstance(err, FileNotFoundError):
                    failed_subdirs.append(e.path)


def _scan(photo_dirs):
    """返回 (照片列表, 无法访问的根目录, 需保护已有索引的目录或文件)。"""
    files, offline, failed_subdirs = [], [], []
    for d in photo_dirs:
        sub_err = []
        try:
            files.extend(walk_images(d, failed_subdirs=sub_err))
        except OSError as e:
            log.warning("照片目录无法访问 %s：%s", d, e)
            offline.append(d)
        else:
            failed_subdirs.extend(sub_err)
    return files, offline, offline + failed_subdirs


def scan(photo_dirs):
    """返回 (照片列表, 无法访问的目录)；仅根目录本身无法访问时记为 offline。"""
    files, offline, _ = _scan(photo_dirs)
    return files, offline


def is_under(path, folder):
    return os.path.normcase(path).startswith(os.path.normcase(folder).rstrip("\\/") + os.sep)


# 各语言系统截图的默认文件名（小写比较）：安卓、Windows、英文 macOS 多为 Screenshot / Screen Shot，
# 部分国产机型和中文 macOS 用“截屏”，其余是常见系统语言的写法
SCREENSHOT_NAMES = (
    "screenshot", "screen shot", "截屏", "截图", "螢幕截圖", "螢幕快照", "スクリーンショット", "스크린샷",
    "bildschirmfoto", "capture d’écran", "capture d'écran", "captura de pantalla", "schermata", "снимок экрана",
)


def _kind_from_name(name):
    low = name.lower()
    return "screenshot" if any(s in low for s in SCREENSHOT_NAMES) else "photo"


def photo_kind(path):
    """按文件名区分截图和照片。"""
    return _kind_from_name(os.path.basename(path))


def exif_time(exif):
    sub = exif.get_ifd(0x8769)
    for raw in (sub.get(36867), sub.get(36868), exif.get(306)):  # DateTimeOriginal → DateTimeDigitized → DateTime
        if not raw:
            continue
        if isinstance(raw, bytes):
            raw = raw.decode("ascii", errors="ignore")
        m = _EXIF_DT_RE.match(str(raw).strip("\x00 "))
        if not m:
            continue
        try:
            dt = datetime(*map(int, m.groups()))
        except ValueError:
            continue  # 跳过 0000:00:00 00:00:00 等无效值并回退到下一个字段
        if not (1900 <= dt.year <= 2100):
            continue  # 跳过 0001/9999 等占位年份并回退到下一个字段
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return None


def has_alpha(im):
    """图片是否带透明通道（含调色板透明）。"""
    return im.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in im.info


def to_rgb(im, bg=(255, 255, 255)):
    """转为 RGB；带透明通道的 PNG/WebP 先合成到浅色底，避免透明像素变纯黑。"""
    if has_alpha(im):
        rgba = im.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, bg)
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return im if im.mode == "RGB" else im.convert("RGB")


def open_image(fp):
    """解码照片（路径或文件对象），按 EXIF 方向转正并缩到模型输入尺寸。返回 (图, 原始宽, 原始高, 拍摄时间或 None)。"""
    with Image.open(fp) as im:
        exif = im.getexif()
        w, h = im.size
        if exif.get(274) in (5, 6, 7, 8):  # EXIF 方向为旋转 90° 时宽高互换
            w, h = h, w
        taken = exif_time(exif)
        im.draft("RGB", (EMBED_SIDE, EMBED_SIDE))  # JPEG 按 1/2~1/8 直接解码，大图快很多
        im.thumbnail((EMBED_SIDE, EMBED_SIDE))  # 先缩放再转正，大图（HEIC/PNG 等）避免分配整张原图副本
        im = ImageOps.exif_transpose(im)
        im = to_rgb(im)
    return im, w, h, taken


def dhash(im):
    """64 位差值哈希（9×8 灰度图里相邻格子比明暗），按有符号 64 位整数返回，正好存进 SQLite。
    同一张照片的压缩、缩小、调色副本相差 0~4 位，连拍的相邻几张、不同照片一般相差 20 位以上；裁剪过的认不出。"""
    g = np.asarray(im.convert("L").resize((9, 8), Image.LANCZOS), dtype=np.int16)
    return int.from_bytes(np.packbits(g[:, 1:] > g[:, :-1]).tobytes(), "big", signed=True)


def prepare(path, thumb_path, mtime_ns):
    """解码一张照片并写缩略图，返回 (模型输入图, 宽, 高, 拍摄时间, 缩略图的 dHash)。"""
    im, w, h, taken = open_image(path)
    thumb = im.copy()
    thumb.thumbnail((THUMB_SIDE, THUMB_SIDE))
    thumb.save(thumb_path, "JPEG", quality=82)
    if taken is None and mtime_ns > 0:
        try:
            taken = datetime.fromtimestamp(mtime_ns / 1e9).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            taken = None
    return im, w, h, taken, dhash(thumb)


def encode_batch_size(model):
    dev = getattr(model, "device", None)
    if dev is not None and getattr(dev, "type", str(dev)) == "cpu":
        return ENCODE_BATCH_CPU
    return ENCODE_BATCH


def _prefetch(todo, pool, thumbs, batch_size=ENCODE_BATCH, cancel=None):
    """流式滑动预取：最多保持 PREFETCH_BATCHES 批解码任务在途，凑够一个编码批的正常图立即产出。"""
    it = iter(todo)
    window = max(batch_size * PREFETCH_BATCHES, batch_size)
    in_flight = deque()

    def refill():
        while len(in_flight) < window:
            if cancel is not None and cancel.is_set():
                break
            nxt = next(it, None)
            if nxt is None:
                break
            i, p, m = nxt
            in_flight.append((i, pool.submit(prepare, p, thumbs / f"{i}.jpg", m)))

    def cancel_remaining():
        while in_flight:
            _, fut = in_flight.popleft()
            fut.cancel()

    refill()
    ok, bad = [], []
    try:
        while in_flight:
            if cancel is not None and cancel.is_set():
                ok.clear()
                bad.clear()
                return
            i, fut = in_flight.popleft()
            refill()
            try:
                res = fut.result()
            except Exception as e:  # 坏图只记录，不中断整批
                log.warning("跳过 id=%s：%s", i, e)
                bad.append((i, e))
            else:
                ok.append((i, res))
            if len(ok) == batch_size:
                yield ok, bad
                ok, bad = [], []
            elif len(bad) >= batch_size:
                yield [], bad
                bad = []
        if (ok or bad) and not (cancel is not None and cancel.is_set()):
            yield ok, bad
    finally:
        cancel_remaining()


def thumbs_dir(cfg):
    path = Path(cfg["index_dir"]) / "thumbs"
    path.mkdir(exist_ok=True)
    return path


_PENDING = "embedding IS NULL AND error IS NULL AND id NOT IN (SELECT id FROM temp.deferred)"


def sync_files(con, cfg, *, retry_failed=False):
    """把磁盘上的增删改同步到 photos 表，需要重新编码的行把 embedding 置空。

    返回删除数、变更数、无法访问的目录和本轮可编码的文件数。
    """
    sig = f"{cfg['model']}|image_tokens={IMAGE_TOKENS}"
    row = con.execute("SELECT value FROM meta WHERE key='signature'").fetchone()
    if row and row[0] != sig:  # 换了模型或参数，旧向量和旧分组都不能混用
        con.execute("UPDATE photos SET embedding=NULL, error=NULL, group_id=NULL")
    con.execute("INSERT OR REPLACE INTO meta VALUES ('signature', ?)", (sig,))

    files, offline, protected = _scan(cfg["photo_dirs"])
    known = {p: (i, s, m, err) for i, p, s, m, err in con.execute(
        "SELECT id, path, size, mtime_ns, error IS NOT NULL FROM photos")}
    seen, changed = set(), []
    for path, size, mtime in files:
        if path in seen:  # 文件夹互相嵌套时同一张会被扫到两次
            continue
        seen.add(path)
        old = known.get(path)
        if old is None:
            con.execute("INSERT INTO photos(path, size, mtime_ns) VALUES (?,?,?)", (path, size, mtime))
        elif old[1:3] != (size, mtime):
            changed.append(old[0])
            con.execute("UPDATE photos SET size=?, mtime_ns=?, embedding=NULL, error=NULL, group_id=NULL, dhash=NULL "
                        "WHERE id=?", (size, mtime, old[0]))
        elif retry_failed and old[3]:  # 手动重扫只重试本轮能看到的文件，启动时不反复解码坏图
            con.execute("UPDATE photos SET error=NULL WHERE id=?", (old[0],))
    # 暂时无权访问或断连的文件和子目录不算删除，保留已有向量和缩略图
    gone = [row[0] for p, row in known.items() if p not in seen
            and not any(p == d or is_under(p, d) for d in protected)]
    con.executemany("DELETE FROM photos WHERE id=?", [(i,) for i in gone])
    # 上次建库中途退出后，未编码的照片也可能在离线盘上。只在当前连接暂缓，避免误记为坏图。
    con.execute("DELETE FROM temp.deferred")
    if protected:
        rows = con.execute("SELECT id, path FROM photos WHERE embedding IS NULL AND error IS NULL")
        con.executemany("INSERT INTO temp.deferred VALUES (?)", ((i,) for i, p in rows if p not in seen))
    con.commit()
    thumbs = thumbs_dir(cfg)
    for i in gone + changed:  # 被替换的图片若解码失败，也不能留下旧缩略图
        (thumbs / f"{i}.jpg").unlink(missing_ok=True)
    pending = con.execute(f"SELECT COUNT(*) FROM photos WHERE {_PENDING}").fetchone()[0]
    return {"removed": len(gone), "changed": len(changed), "offline": offline, "pending": pending}


def embed_pending(con, model, cfg, progress=None, lock=None, cancel=None):
    """编码所有还没有向量的照片。lock 用于和搜索请求共用模型时串行化；cancel 置位时尽快中止。"""
    thumbs = thumbs_dir(cfg)
    todo = con.execute(f"SELECT id, path, mtime_ns FROM photos WHERE {_PENDING}").fetchall()
    total, done, embedded, failed, t0 = len(todo), 0, 0, 0, time.perf_counter()
    cancelled = cancel is not None and cancel.is_set()
    if cancelled:
        return {"embedded": 0, "failed": 0, "cancelled": True, "seconds": 0.0}
    if progress:
        progress(0, total)
    batch_size = encode_batch_size(model)
    workers = min(8, max(2, batch_size * PREFETCH_BATCHES))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for ok, bad in _prefetch(todo, pool, thumbs, batch_size=batch_size, cancel=cancel):
            if bad:
                con.executemany("UPDATE photos SET error=? WHERE id=?", [(repr(e)[:300], i) for i, e in bad])
                con.commit()
                done, failed = done + len(bad), failed + len(bad)
                bad.clear()
            if cancel is not None and cancel.is_set():
                ok.clear()
                cancelled = True
                break
            if ok:
                images = [{"image": r[0]} for _, r in ok]
                with lock or nullcontext():
                    emb = model.encode(images, batch_size=batch_size,
                                       normalize_embeddings=True, show_progress_bar=False,
                                       processing_kwargs={"image": {"max_soft_tokens": IMAGE_TOKENS}})
                del images
                con.executemany(
                    "UPDATE photos SET width=?, height=?, taken_at=?, dhash=?, embedding=? WHERE id=?",
                    [(r[1], r[2], r[3], r[4], e.astype(np.float16).tobytes(), i)
                     for (i, r), e in zip(ok, emb, strict=True)])
                con.commit()
                n_ok = len(ok)
                ok.clear()  # 立即释放图像对象引用，避免内存堆积
                done += n_ok
                embedded += n_ok
                if progress:
                    progress(done, total)
            elif progress:  # 整批都是坏图时也报一下
                progress(done, total)
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
    if cancel is not None and cancel.is_set():
        cancelled = True
    return {"embedded": embedded, "failed": failed, "cancelled": cancelled,
            "seconds": round(time.perf_counter() - t0, 1)}


def hash_pending(con, cfg, progress=None, cancel=None):
    """给 0.1.0 建的旧索引补算 dHash：只读缩略图、不读原图，上万张也只要十几秒。返回处理的张数。"""
    thumbs = thumbs_dir(cfg)
    todo = [r[0] for r in con.execute("SELECT id FROM photos WHERE embedding IS NOT NULL AND dhash IS NULL")]
    if not todo or (cancel is not None and cancel.is_set()):
        return 0

    def one(i):
        if cancel is not None and cancel.is_set():
            return i, None
        try:
            with Image.open(thumbs / f"{i}.jpg") as im:
                return i, dhash(im)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):  # 缩略图丢了或损坏
            return i, None

    done = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for start in range(0, len(todo), 500):
            if cancel is not None and cancel.is_set():
                break
            chunk = todo[start:start + 500]
            con.executemany("UPDATE photos SET dhash=? WHERE id=?",
                            [(h, i) for i, h in pool.map(one, chunk) if h is not None])
            con.commit()
            done += len(chunk)
            if progress:
                progress(done, len(todo))
    return done


def needs_regroup(con):
    return con.execute("SELECT COUNT(*) FROM photos WHERE embedding IS NOT NULL AND group_id IS NULL").fetchone()[0] > 0


def timestamp(taken_at):
    if not taken_at:
        return None
    try:
        return datetime.fromisoformat(taken_at).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def update_index(model, cfg, progress=None):
    import torch

    from .grouping import regroup

    con = open_db(cfg["index_dir"])
    stats = sync_files(con, cfg)
    stats["hashed"] = hash_pending(con, cfg)
    stats.update(embed_pending(con, model, cfg, progress))
    if needs_regroup(con):
        ids, mat, meta, _, _ = load_index(cfg["index_dir"])
        vecs = torch.from_numpy(mat.astype(np.float32)).to(model.device)
        stats["groups"] = regroup(con, ids, vecs, [timestamp(meta[i]["taken_at"]) for i in ids])
    stats["indexed"] = con.execute("SELECT COUNT(*) FROM photos WHERE embedding IS NOT NULL").fetchone()[0]
    con.close()
    log.info("索引完成：%s", stats)
    return stats


def load_index(index_dir):
    """读出全部向量，返回 (id 列表, 向量矩阵, 每张照片的元信息, 每张所属组的 id, 每张的 dHash（没算过为 None）)。"""
    con = open_db(index_dir)
    try:
        rows = con.execute("SELECT id, path, size, width, height, taken_at, embedding, group_id, dhash, mtime_ns "
                           "FROM photos WHERE embedding IS NOT NULL ORDER BY id").fetchall()
    finally:
        con.close()
    ids = [r[0] for r in rows]
    if rows:
        dim = len(rows[0][6]) // 2  # float16 每维 2 字节
        mat = np.empty((len(rows), dim), dtype=np.float16)
        for idx, r in enumerate(rows):
            mat[idx] = np.frombuffer(r[6], dtype=np.float16)
    else:
        mat = None
    meta = {}
    for r in rows:
        name = os.path.basename(r[1])
        meta[r[0]] = {"path": r[1], "name": name, "bytes": r[2], "width": r[3], "height": r[4],
                      "taken_at": r[5], "kind": _kind_from_name(name), "mtime_ns": r[9]}
    groups = [r[7] or r[0] for r in rows]  # 还没分组的照片自成一组
    return ids, mat, meta, groups, [r[8] for r in rows]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    t0 = time.perf_counter()
    model = load_model(cfg["model"])
    log.info("模型加载 %.1fs，设备 %s", time.perf_counter() - t0, model.device)
    last = [0.0]

    def progress(done, total):
        if time.perf_counter() - last[0] > 5 or done == total:
            last[0] = time.perf_counter()
            log.info("进度 %d/%d", done, total)

    print(update_index(model, cfg, progress))


if __name__ == "__main__":
    main()

"""照片搜索后端：FastAPI 服务，供 Tauri 界面调用，也可直接用浏览器打开调试。

启动：python -m backend.server [--port 0] [--parent-pid PID]
端口默认由系统分配（避开 Windows 动态保留端口段），监听后在 stdout 打印 "READY <地址>"。

启动顺序为了让界面尽快可用：先读 SQLite（约 1 秒，可浏览照片）→ 扫描新照片与加载模型并行
→ 模型就绪即可搜索 → 新照片在后台编码，每完成约 1000 张刷新一次。torch 等重依赖延后导入。
"""
import argparse
import base64
import hashlib
import io
import logging
import os
import socket
import stat
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from pathlib import Path

import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from .common import (
    IMAGE_TOKENS,
    ROOT,
    AppError,
    load_config,
    load_model,
    model_cached,
    open_db,
    register_heif,
    register_jxl,
    save_photo_dirs,
)
from .indexer import (
    THUMB_SIDE,
    dhash,
    embed_pending,
    has_alpha,
    hash_pending,
    is_under,
    load_index,
    needs_regroup,
    open_image,
    sync_files,
    timestamp,
    to_rgb,
)

register_heif()
register_jxl()
CFG = load_config()
log = logging.getLogger("server")
PAGE_MAX = 500
REFRESH_EVERY = 1000  # 建索引时每新增这么多张刷新一次快照，边建边可搜
REFRESH_SECONDS = 20  # 张数不够时也至少隔这么久刷新一次（刷新要重读索引库，2000 张实测约 30 毫秒）

# 不提供 /docs 等接口文档页：用不上，打开时还会从外部 CDN 加载脚本
app = FastAPI(title="Local Photo Search", docs_url=None, redoc_url=None, openapi_url=None)
# 只放行 Tauri 窗口的来源，避免普通网页跨域读取本机照片信息；写操作只收 JSON 或图片字节，跨域时必须先过预检
app.add_middleware(CORSMiddleware, allow_origins=["http://tauri.localhost", "https://tauri.localhost", "tauri://localhost"],
                   allow_methods=["GET", "POST", "PUT"], allow_headers=["*"])
# 只认发给本机地址的请求：防 DNS 重绑定（恶意网页把自己的域名解析到 127.0.0.1，再以“同源”身份读照片）
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@dataclass
class Snapshot:
    """某一时刻的索引；整体替换，请求开头取一次后只用这一份，不会读到更新一半的数据。"""
    ids: list
    meta: dict
    pos: dict = field(default_factory=dict)  # id → 行号
    group_of: dict = field(default_factory=dict)  # id → 组 id（连拍/重复照片）
    members: dict = field(default_factory=dict)  # 组 id → 组内照片 id（按拍摄时间）
    recent: list = field(default_factory=list)  # 按拍摄时间倒序的全部照片 id
    folded: dict = field(default_factory=dict)  # 范围 → 按拍摄时间倒序、每组一张的 id 列表
    counts: dict = field(default_factory=dict)  # 范围 → 照片张数（不合并）
    time_of: dict = field(default_factory=dict)  # id → 拍摄时间戳（未知为 None）
    years: list = field(default_factory=list)  # [[年份, 张数], ...]，新的在前
    hashes: object = None  # 每行的 dHash（numpy uint64），没算过的为 0、hashed 为 False
    hashed: object = None
    mat: object = None  # 以下为 torch 张量，模型加载后才有
    bias: object = None  # 每张图对通用文本的基线分，文本搜索时扣掉
    is_shot: object = None
    times: object = None  # 拍摄时间戳，未知为 NaN
    dups: tuple | None = None  # (扫描序号, 重复照片组)，每轮扫描后第一次打开时才核对原文件


class State:
    # 交给界面的状态都用代码（stage、error.code、warning.code），界面按当前语言显示对应文字
    phase = "starting"  # starting → loading → ready / error
    stage = "reading_index"  # 启动阶段：reading_index / loading_model / downloading_model
    download = None  # 首次下载模型时已下载的字节数，界面据此显示进度
    error = None  # 启动失败时为 {"code", "detail"}
    task = None  # 后台整理索引时为 {"stage": scan/hash/embed/group, "done": n, "total": m}
    warning = None  # 例如照片目录无法访问：{"code": "dirs_offline", "dirs": [...]}
    last_scan = None
    scan_id = 0  # 同一秒内完成多次扫描、照片总数不变时也能通知界面
    skipped_paths = ()  # 最近一次扫描未能加入索引的文件，仅在设置里返回路径
    model = None
    bg = None  # 通用描述的文本向量（去偏用）
    snap: Snapshot | None = None
    lock = threading.Lock()  # 模型编码串行执行
    scan_lock = threading.Lock()  # 同一时间只跑一次扫描/编码
    scan_state_lock = threading.Lock()  # 原子保护 rescan_again / cancel_scan 与扫描锁交接
    dup_lock = threading.Lock()  # 同一份快照的重复照片组只算一次
    cancel_scan = threading.Event()  # 目录变更需要尽快重扫时，中止当前 hash/embed 任务
    rescan_again = False  # 扫描进行中又改了文件夹：结束后再扫一次
    retry_failed = False  # 手动重扫请求随下一次扫描一起消费
    queries = OrderedDict()  # 以图搜图：查询编号 → 图片向量，只留最近几个，翻页时用
    query_lock = threading.Lock()


S = State()


def error_info(e, code):
    """异常 → 交给界面的 {code, detail}：code 决定显示哪句提示，detail 是原始错误，方便排查。"""
    return {"code": e.code if isinstance(e, AppError) else code, "detail": f"{type(e).__name__}: {e}"}


def watch_download(model_id):
    """首次下载模型（约 1.5 GB）时每秒统计一次缓存目录里已有的字节数。下载由 huggingface_hub 完成，它不报进度给我们。"""
    from huggingface_hub import constants

    folder = Path(constants.HF_HUB_CACHE) / f"models--{model_id.replace('/', '--')}"
    while S.phase == "loading" and S.stage == "downloading_model":
        total = 0
        try:
            for f in folder.rglob("*"):
                if f.is_file() and not f.is_symlink():  # 能建符号链接的系统上 snapshots 里是链接，别重复计
                    total += f.stat().st_size
        except OSError:
            pass  # 下载中的文件随时会被改名或移走，下一秒再算
        S.download = total
        time.sleep(1)


def _group_views(ids, meta, recent, group_of):
    taken = lambda i: meta[i]["taken_at"] or ""  # noqa: E731
    members = {}
    for pid in sorted(ids, key=taken):
        members.setdefault(group_of[pid], []).append(pid)
    folded, counts = {}, {}
    for kind in ("all", "photo", "screenshot"):
        allowed = [i for i in recent if kind == "all" or meta[i]["kind"] == kind]
        seen, folded[kind] = set(), []
        for i in allowed:  # 每组只留最新的一张
            if group_of[i] not in seen:
                seen.add(group_of[i])
                folded[kind].append(i)
        counts[kind] = len(allowed)
    return members, folded, counts


def _snapshot_with_groups(snap, con):
    """仅刷新分组字段（members / folded / group_of）并清空 dups，复用已有向量、偏置与时间戳。"""
    rows = dict(con.execute("SELECT id, group_id FROM photos WHERE embedding IS NOT NULL").fetchall())
    group_of = {pid: (rows.get(pid) or pid) for pid in snap.ids}
    members, folded, counts = _group_views(snap.ids, snap.meta, snap.recent, group_of)
    return Snapshot(
        ids=snap.ids, meta=snap.meta, pos=snap.pos, group_of=group_of, members=members, recent=snap.recent,
        folded=folded, counts=counts, time_of=snap.time_of, years=snap.years, hashes=snap.hashes,
        hashed=snap.hashed, mat=snap.mat, bias=snap.bias, is_shot=snap.is_shot, times=snap.times, dups=None,
    )


def build_snapshot(with_vectors):
    ids, mat, meta, groups, hashes = load_index(CFG["index_dir"])
    taken = lambda i: meta[i]["taken_at"] or ""  # noqa: E731
    group_of = dict(zip(ids, groups, strict=True))
    recent = sorted(ids, key=taken, reverse=True)
    members, folded, counts = _group_views(ids, meta, recent, group_of)
    time_of = {i: timestamp(meta[i]["taken_at"]) for i in ids}
    years = {}
    for i in ids:
        taken_at = meta[i]["taken_at"]
        if taken_at and time_of[i] is not None:
            y = taken_at[:4]
            if len(y) == 4 and y.isascii() and y.isdigit() and y != "0000":
                years[y] = years.get(y, 0) + 1
    snap = Snapshot(ids=ids, meta=meta, pos={pid: i for i, pid in enumerate(ids)}, group_of=group_of,
                    members=members, recent=recent, folded=folded, counts=counts, time_of=time_of,
                    years=[[int(y), n] for y, n in sorted(years.items(), reverse=True)],
                    hashes=np.array([h or 0 for h in hashes], dtype=np.int64).view(np.uint64),
                    hashed=np.array([h is not None for h in hashes], dtype=bool))
    if with_vectors and mat is not None:
        import torch

        from .calibration import text_bias

        dev = S.model.device
        src_mat = mat if mat.flags.writeable else mat.copy()
        snap.mat = torch.from_numpy(src_mat).to(dev, torch.float16 if dev.type == "cuda" else torch.float32)
        snap.bias = text_bias(S.bg, snap.mat)
        snap.is_shot = torch.tensor([meta[i]["kind"] == "screenshot" for i in ids], device=dev)
        snap.times = torch.tensor([float("nan") if time_of[i] is None else time_of[i] for i in ids],
                                  dtype=torch.float64, device=dev)
    return snap


def in_range(t, start, end):
    """拍摄时间是否落在 [start, end)；没有时间筛选时都算，时间未知的照片在有筛选时不算。"""
    if start is None and end is None:
        return True
    return t is not None and (start is None or t >= start) and (end is None or t < end)


def scan(con):
    """扫描照片文件夹，把增删改同步到索引库；删掉的照片立刻从浏览里去掉。"""
    S.task = {"stage": "scan"}
    with S.scan_state_lock:
        retry_failed, S.retry_failed = S.retry_failed, False
    sync = sync_files(con, CFG, retry_failed=retry_failed)
    log.info("扫描完成：%s", sync)
    S.warning = {"code": "dirs_offline", "dirs": sync["offline"]} if sync["offline"] else None
    # 文件已被替换，旧向量即刻失效。不能等新文件编码成功，模型可能中途报错。
    if sync["removed"] or sync["changed"]:
        S.snap = build_snapshot(with_vectors=S.snap is not None and S.snap.mat is not None)
    return sync


def hash_missing(con):
    """给 0.1.0 建的旧索引补算 dHash（“重复照片”靠它认出同一张照片的副本）。只读缩略图，不需要模型。"""
    def progress(done, total):
        S.task = {"stage": "hash", "done": done, "total": total}

    n = hash_pending(con, CFG, progress, cancel=S.cancel_scan)
    if n and not S.cancel_scan.is_set():
        log.info("补算 dHash：%d 张", n)
        if S.snap is not None and S.snap.mat is not None:
            S.snap = build_snapshot(with_vectors=True)


def index_new(con, sync):
    """编码新照片（边建边可搜：每完成约 1000 张、或每过 20 秒刷新一次），再重新分组。需要模型已加载。"""
    if S.cancel_scan.is_set():
        return
    if sync["pending"]:
        last = [0, time.monotonic()]  # 上次刷新时的张数、时间

        def progress(done, total):
            S.task = {"stage": "embed", "done": done, "total": total}
            if S.cancel_scan.is_set():
                return
            # 只按张数刷新的话，没有显卡时第一次建索引要等半小时才看得到照片
            if done - last[0] >= REFRESH_EVERY or (done > last[0] and time.monotonic() - last[1] >= REFRESH_SECONDS):
                last[:] = [done, time.monotonic()]
                S.snap = build_snapshot(with_vectors=True)

        stats = embed_pending(con, S.model, CFG, progress, lock=S.lock, cancel=S.cancel_scan)
        # 整批解码都失败时也要发布空快照，让首页能显示未入库的文件。
        if last[0] < stats["embedded"] + stats["failed"]:
            S.snap = build_snapshot(with_vectors=True)
        log.info("新照片编码完成：%s", stats)
        if stats["cancelled"] or S.cancel_scan.is_set():
            return
    if needs_regroup(con) and not S.cancel_scan.is_set():  # 有新照片或旧索引还没分过组
        from .grouping import regroup

        S.task = {"stage": "group"}
        snap = S.snap
        if snap is None or snap.mat is None:
            snap = build_snapshot(with_vectors=True)
            S.snap = snap
        if snap.ids and snap.mat is not None:
            n = regroup(con, snap.ids, snap.mat, [snap.time_of[i] for i in snap.ids])
            S.snap = _snapshot_with_groups(snap, con)
            log.info("连拍/重复照片分组完成：%d 组", n)
    S.skipped_paths = [p for (p,) in con.execute("SELECT path FROM photos WHERE error IS NOT NULL")]
    S.last_scan = time.strftime("%Y-%m-%d %H:%M:%S")
    S.scan_id += 1


def boot():
    S.scan_lock.acquire()
    with S.scan_state_lock:
        S.cancel_scan.clear()
    con = None
    try:
        S.snap = build_snapshot(with_vectors=False)
        S.phase = "loading"
        S.stage = "loading_model" if model_cached(CFG["model"]) else "downloading_model"
        if S.stage == "downloading_model":
            threading.Thread(target=watch_download, args=(CFG["model"],), daemon=True).start()
        loaded = {}

        def load():
            try:
                t0 = time.perf_counter()
                loaded["model"] = load_model(CFG["model"])
                log.info("模型加载 %.1fs，设备 %s", time.perf_counter() - t0, loaded["model"].device)
            except Exception as e:
                loaded["error"] = e

        loader = threading.Thread(target=load, daemon=True)
        loader.start()
        con = open_db(CFG["index_dir"])
        sync = scan(con)  # 扫描磁盘、补算 dHash 与加载模型同时进行
        hash_missing(con)
        S.task = None
        loader.join()
        if "error" in loaded:
            raise loaded["error"]
        from .calibration import background_embeddings

        S.model = loaded["model"]
        S.bg = background_embeddings(S.model, con=con, model_id=CFG["model"])  # 命中缓存可跳过重编 94 条通用文本
        S.snap = build_snapshot(with_vectors=True)
        with S.scan_state_lock:
            if not S.snap.ids and (sync["pending"] or S.rescan_again):
                S.task = {"stage": "scan"}  # 首批入库前不让排队的搜索误查空库
            S.phase, S.stage = "ready", None
        log.info("就绪：%d 张照片", len(S.snap.ids))
        try:
            index_new(con, sync)
        except Exception as e:
            log.exception("扫描失败")
            S.warning = error_info(e, "scan_failed")
    except Exception as e:
        log.exception("启动失败")
        with S.scan_state_lock:
            S.phase, S.error = "error", error_info(e, "startup_failed")
    finally:
        if con is not None:
            con.close()
        scan_finished()


def _start_rescan_thread():
    """调用方必须已持有 S.scan_lock；启动后台扫描线程。"""
    def run():
        con = None
        try:
            con = open_db(CFG["index_dir"])
            sync = scan(con)
            hash_missing(con)
            index_new(con, sync)
        except Exception as e:
            log.exception("扫描失败")
            S.warning = error_info(e, "scan_failed")
        finally:
            if con is not None:
                con.close()
            scan_finished()

    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        with S.scan_state_lock:
            S.task = None
            S.scan_lock.release()
        raise


def scan_finished():
    restart = False
    with S.scan_state_lock:
        if S.rescan_again and S.phase == "ready":
            # 在状态锁内直接交接 S.scan_lock 给新一轮扫描，防止释放后的竞态窗口被旧 cancel 误杀且漏扫
            S.rescan_again = False
            S.cancel_scan.clear()
            S.task = {"stage": "scan"}
            restart = True
        else:
            S.task = None
            S.scan_lock.release()
    if restart:
        _start_rescan_thread()


def rescan(cancel_current=False, *, retry_failed=False):
    """后台重新扫描一次。已有扫描在跑时记下来，等它结束后再扫；返回 "started" 或 "queued"。"""
    with S.scan_state_lock:
        S.retry_failed |= retry_failed
        if not S.scan_lock.acquire(blocking=False):
            S.rescan_again = True
            if cancel_current:
                S.cancel_scan.set()
            return "queued"
        S.rescan_again = False
        S.cancel_scan.clear()
        S.task = {"stage": "scan"}
    _start_rescan_thread()
    return "started"


def get_snap(need_vectors):
    snap = S.snap
    if S.phase == "error":
        raise HTTPException(500, S.error)
    if snap is None:
        raise HTTPException(503, {"code": "starting"})
    if need_vectors:
        if not snap.ids:
            raise HTTPException(404, {"code": "no_photos"})
        if snap.mat is None:
            raise HTTPException(503, {"code": "model_loading"})
    return snap


def item(snap, pid, score=None):
    out = {"id": pid, **snap.meta[pid], "count": len(snap.members[snap.group_of[pid]])}
    out.pop("mtime_ns", None)  # 纳秒时间戳只在后端核对原文件
    if score is not None:
        out["score"] = round(score, 4)
    return out


def page_by_score(snap, scores, offset, limit, kind, exclude=None, start=None, end=None):
    """按分数排序后每组只取得分最高的一张，返回 (这一页, 后面是否还有)。exclude 所在的整组不出现。"""
    import torch

    scores = torch.nan_to_num(scores, nan=float("-inf"), posinf=float("-inf"), neginf=float("-inf"))
    if kind != "all":
        scores = scores.masked_fill(snap.is_shot if kind == "photo" else ~snap.is_shot, float("-inf"))
    if start is not None or end is not None:
        ok = ~torch.isnan(snap.times)  # 有时间筛选时，拍摄时间未知的照片不算
        if start is not None:
            ok &= snap.times >= start
        if end is not None:
            ok &= snap.times < end
        scores = scores.masked_fill(~ok, float("-inf"))
    if exclude is not None:
        scores[[snap.pos[m] for m in snap.members[snap.group_of[exclude]]]] = float("-inf")
    valid = int(torch.isfinite(scores).sum())
    need = offset + limit + 1  # 多取一组，用来判断后面还有没有
    k = min(valid, need * 3 + 64)
    while True:
        picked, seen = [], set()
        if k > 0:
            # topk 在不同页取的 k 不同，同分项可能换序甚至落在截断线两侧。
            # 只用它确定分数线，保留线上的全部同分项，再按快照行号稳定打破平局。
            cutoff = torch.topk(scores, k, sorted=False).values.min()
            rows = torch.nonzero(scores >= cutoff).flatten()
            vals, order = torch.sort(scores[rows], descending=True, stable=True)
            for v, i in zip(vals[:k].tolist(), rows[order[:k]].tolist(), strict=True):
                pid = snap.ids[i]
                if snap.group_of[pid] not in seen:
                    seen.add(snap.group_of[pid])
                    picked.append((pid, v))
                    if len(picked) == need:
                        break
        if len(picked) == need or k >= valid:
            break
        k = min(valid, k * 4)  # 同组照片太多、凑不满一页时多取一些
    return [item(snap, pid, v) for pid, v in picked[offset:offset + limit]], len(picked) > offset + limit


@lru_cache(maxsize=64)
def query_vector(q):
    """翻页时同一查询不必重复编码。"""
    with S.lock:
        return S.model.encode(q, prompt_name="SearchQuery", normalize_embeddings=True,
                              convert_to_tensor=True, show_progress_bar=False)


KIND = Query("all", pattern="^(all|photo|screenshot)$")
OFFSET = Query(0, ge=0)
LIMIT = Query(120, ge=1, le=PAGE_MAX)


@app.get("/api/status")
def status():
    snap = S.snap
    # 首次建库且还没有可搜索的照片时，让前端保留待执行的搜索，直到首批入库或扫描结束。
    searchable = S.phase == "ready" and snap is not None and (bool(snap.ids) or S.task is None)
    return {"phase": S.phase, "stage": S.stage, "download": S.download, "error": S.error, "task": S.task,
            "warning": S.warning, "skipped": len(S.skipped_paths), "scan_id": S.scan_id,
            "browsable": snap is not None, "searchable": searchable,
            "count": len(snap.ids) if snap else 0, "screenshots": snap.counts["screenshot"] if snap else 0,
            "years": snap.years if snap else [], "device": str(S.model.device) if S.model else None}


@app.get("/api/recent")
def recent(offset: int = OFFSET, limit: int = LIMIT, kind: str = KIND, start: float | None = None,
           end: float | None = None):
    snap = get_snap(need_vectors=False)
    ids = snap.folded[kind]
    photos = snap.counts[kind]
    if start is not None or end is not None:
        # 先按范围与时间筛选，再按组折叠：与 photos 计数及 /api/search 口径一致
        order = snap.recent or sorted(snap.ids, key=lambda i: snap.meta[i]["taken_at"] or "", reverse=True)
        allowed = [i for i in order if (kind == "all" or snap.meta[i]["kind"] == kind)
                   and in_range(snap.time_of[i], start, end)]
        photos = len(allowed)
        seen, ids = set(), []
        for i in allowed:
            g = snap.group_of[i]
            if g not in seen:
                seen.add(g)
                ids.append(i)
    return {"results": [item(snap, i) for i in ids[offset:offset + limit]], "has_more": offset + limit < len(ids),
            "total": len(ids), "photos": photos}


@app.get("/api/group/{pid}")
def group(pid: int):
    """一组连拍/重复照片的全部成员，按拍摄时间。"""
    snap = get_snap(need_vectors=False)
    if pid not in snap.group_of:
        raise HTTPException(404, {"code": "photo_not_found"})
    return {"results": [item(snap, i) for i in snap.members[snap.group_of[pid]]]}


@app.get("/api/search")
def search(q: str = Query(..., min_length=1, max_length=200), offset: int = OFFSET, limit: int = LIMIT,
           kind: str = KIND, start: float | None = None, end: float | None = None):
    text = q.strip()
    if not text:
        raise HTTPException(400, {"code": "invalid_request"})
    snap = get_snap(need_vectors=True)
    t0 = time.perf_counter()
    vec = query_vector(text)
    scores = (snap.mat @ vec.to(snap.mat.device, snap.mat.dtype)).float() - snap.bias
    if kind == "all":
        from .calibration import penalize_screenshots

        scores = penalize_screenshots(scores, snap.is_shot)
    hits, more = page_by_score(snap, scores, offset, limit, kind, start=start, end=end)
    return {"results": hits, "has_more": more, "took_ms": round((time.perf_counter() - t0) * 1000)}


@app.get("/api/similar/{pid}")
def similar(pid: int, offset: int = OFFSET, limit: int = LIMIT, kind: str = KIND, start: float | None = None,
            end: float | None = None):
    snap = get_snap(need_vectors=True)
    if pid not in snap.pos:
        raise HTTPException(404, {"code": "photo_not_found"})
    from .duplicates import mark_same

    t0 = time.perf_counter()
    row = snap.pos[pid]
    scores = (snap.mat @ snap.mat[row]).float()
    hits, more = page_by_score(snap, scores, offset, limit, kind, exclude=pid, start=start, end=end)
    mark_same(snap, hits, snap.hashes[row] if snap.hashed is not None and snap.hashed[row] else None)
    return {"results": hits, "has_more": more, "took_ms": round((time.perf_counter() - t0) * 1000)}


QUERY_MAX_MB = 50  # 查询图片的大小上限：手机照片一般不到 20 MB
QUERY_CACHE = 32  # 记住最近这么多张查询图片的向量


def too_large():
    return HTTPException(413, {"code": "image_too_large", "mb": QUERY_MAX_MB})


async def read_body(request):
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > QUERY_MAX_MB * 2**20:
        raise too_large()
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > QUERY_MAX_MB * 2**20:
            raise too_large()
    return bytes(data)


def read_query_file(raw):
    """拖进窗口或在对话框里选的图片按路径读：界面里的脚本读不了任意本机文件。"""
    path = Path(raw)
    try:
        if not raw or not path.is_absolute() or not path.is_file():
            raise FileNotFoundError(raw)
        if path.stat().st_size > QUERY_MAX_MB * 2**20:
            raise too_large()
        return path.read_bytes()
    except OSError as e:
        raise HTTPException(404, {"code": "file_not_found", "path": raw}) from e


def encode_query(data):
    """解码查询图片并编码，返回 (查询编号, {向量, 预览小图, 宽, 高})。字节相同的图编号相同，不重复编码。"""
    qid = hashlib.sha1(data).hexdigest()[:16]
    with S.query_lock:
        if qid in S.queries:
            S.queries.move_to_end(qid)
            return qid, S.queries[qid]
    try:
        im, w, h, _ = open_image(io.BytesIO(data))
    except Exception as e:  # 不是图片、文件损坏、像素多得离谱（Pillow 的解压炸弹保护）等
        raise HTTPException(400, {"code": "image_unreadable"}) from e
    with S.lock:
        vec = S.model.encode([{"image": im}], normalize_embeddings=True, convert_to_tensor=True,
                             show_progress_bar=False, processing_kwargs={"image": {"max_soft_tokens": IMAGE_TOKENS}})[0]
    thumb = im.copy()
    thumb.thumbnail((THUMB_SIDE, THUMB_SIDE))  # 和图库缩略图同样大小再算 dHash，结果才可比
    small = thumb.copy()
    small.thumbnail((160, 160))
    buf = io.BytesIO()
    small.save(buf, "JPEG", quality=80)
    entry = {"vec": vec, "width": w, "height": h, "hash": dhash(thumb) & (2**64 - 1),
             "preview": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()}
    with S.query_lock:
        S.queries[qid] = entry
        while len(S.queries) > QUERY_CACHE:
            S.queries.popitem(last=False)
    return qid, entry


@app.post("/api/image-query")
async def image_query(request: Request):
    """以图搜图第一步：收下图片并编码，返回查询编号（翻页时用）和预览小图。
    图片可以是请求体里的原始字节（Content-Type 为 image/* 或 application/octet-stream：粘贴的、浏览器里选的），
    也可以是 JSON {"path": 本机路径}（拖进窗口、在对话框里选的）。不收表单和纯文本：
    那几种类型跨域发送时不用预检，任何网页都能直接发过来。"""
    if S.phase == "error":
        raise HTTPException(500, S.error)
    if S.phase != "ready":  # 模型对象有了但还在预热时也不接，免得和启动流程同时用模型
        raise HTTPException(503, {"code": "model_loading"})
    t0 = time.perf_counter()
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            raw = (await request.json()).get("path")
        except (ValueError, AttributeError) as e:
            raise HTTPException(400, {"code": "invalid_request"}) from e
        data = await run_in_threadpool(read_query_file, str(raw or "").strip())
    elif ctype.startswith("image/") or ctype == "application/octet-stream":
        data = await read_body(request)
    else:
        raise HTTPException(415, {"code": "invalid_request"})
    qid, q = await run_in_threadpool(encode_query, data)
    return {"qid": qid, "preview": q["preview"], "width": q["width"], "height": q["height"],
            "took_ms": round((time.perf_counter() - t0) * 1000)}


@app.get("/api/image-search/{qid}")
def image_search(qid: str, offset: int = OFFSET, limit: int = LIMIT, kind: str = KIND, start: float | None = None,
                 end: float | None = None):
    """以图搜图第二步：按和查询图片的相似度排序。库里有这张图（或它的副本）时会排在最前面。"""
    snap = get_snap(need_vectors=True)
    with S.query_lock:
        q = S.queries.get(qid)
    if q is None:  # 后台服务重启过，或之后又搜过很多张图：界面会重新上传
        raise HTTPException(404, {"code": "query_expired"})
    from .duplicates import mark_same

    t0 = time.perf_counter()
    scores = (snap.mat @ q["vec"].to(snap.mat.device, snap.mat.dtype)).float()
    hits, more = page_by_score(snap, scores, offset, limit, kind, start=start, end=end)
    mark_same(snap, hits, q["hash"])
    return {"results": hits, "has_more": more, "took_ms": round((time.perf_counter() - t0) * 1000)}


DUP_CAT = Query("all", pattern="^(all|identical|near|similar)$")


@app.get("/api/duplicates")
def duplicates(offset: int = OFFSET, limit: int = LIMIT, kind: str = KIND, cat: str = DUP_CAT,
               start: float | None = None, end: float | None = None):
    """重复照片，按组列出（一组不拆到两页），每张标上建议保留 / 完全相同 / 几乎相同 / 相似。只读，不删任何照片。"""
    from .duplicates import CATEGORIES, find_duplicates, page_duplicates

    t0 = time.perf_counter()
    with S.dup_lock:
        # 等待上一轮核验期间可能已完成重扫，拿到锁后再取快照。
        scan_id = S.scan_id
        snap = get_snap(need_vectors=True)
        if snap.dups is None or snap.dups[0] != scan_id:
            snap.dups = (scan_id, find_duplicates(snap))
            log.info("重复照片：%d 组，用时 %.1fs", len(snap.dups[1]), time.perf_counter() - t0)
        groups = snap.dups[1]

    def match(pid):
        return (kind == "all" or snap.meta[pid]["kind"] == kind) and in_range(snap.time_of[pid], start, end)

    page = page_duplicates(groups, match, cat, offset, limit)
    results = []
    for g in page["groups"]:
        head = {"cat": g["cat"], "cats": [c for c in CATEGORIES if c in g["cats"]], "n": len(g["ids"]),
                "extra": g["extra"], "taken": g["taken"]}
        for k, pid in enumerate(g["ids"]):
            r = item(snap, pid)
            r["dup"] = {"g": g["ids"][0], "role": g["roles"][pid], **({"head": head} if k == 0 else {})}
            results.append(r)
    return {"results": results, "has_more": page["has_more"], "total": page["photos"], "groups": page["count"],
            "scan_id": scan_id,
            "extra": page["extra"], "counts": page["counts"], "took_ms": round((time.perf_counter() - t0) * 1000)}


@app.get("/api/library")
def library():
    """图库设置面板：照片文件夹、各自张数与是否可访问、索引统计。"""
    snap = S.snap
    paths = [m["path"] for m in snap.meta.values()] if snap else []
    dirs = [{"path": d, "photos": sum(is_under(p, d) for p in paths), "online": os.path.isdir(d)}
            for d in CFG["photo_dirs"]]
    index_dir = Path(CFG["index_dir"])
    db_bytes = 0
    for name in ("index.db", "index.db-wal", "index.db-shm"):
        try:
            db_bytes += (index_dir / name).stat().st_size
        except OSError:
            pass
    thumbs_bytes = 0
    try:
        with os.scandir(index_dir / "thumbs") as it:
            for e in it:
                try:
                    if e.is_file():
                        thumbs_bytes += e.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return {"dirs": dirs, "index_dir": str(index_dir), "model": CFG["model"],
            "device": str(S.model.device) if S.model else None,
            "count": len(paths), "screenshots": snap.counts.get("screenshot", 0) if snap else 0,
            "groups": sum(len(g) > 1 for g in snap.members.values()) if snap else 0,
            "index_bytes": db_bytes + thumbs_bytes,
            "last_scan": S.last_scan, "skipped_paths": S.skipped_paths, "busy": S.scan_lock.locked()}


class LibraryUpdate(BaseModel):
    photo_dirs: list[str]


@app.put("/api/library")
def update_library(body: LibraryUpdate):
    """修改照片文件夹并重新扫描。新加的文件夹必须存在；已有的即使暂时无法访问也保留。
    首次下载模型要好几分钟，这期间也可以先加文件夹：启动流程结束后自动扫描。"""
    if S.phase == "error":
        raise HTTPException(500, S.error)
    index_dir = Path(CFG["index_dir"])
    dirs = []
    for raw in body.photo_dirs:
        raw = raw.strip()
        if raw in CFG["photo_dirs"]:
            path = raw
        else:
            p = Path(raw)
            if not p.is_absolute() or not p.is_dir():
                raise HTTPException(400, {"code": "folder_not_found", "path": raw})
            p = p.resolve()
            if p == index_dir or index_dir.is_relative_to(p) or p.is_relative_to(index_dir):
                raise HTTPException(400, {"code": "folder_contains_index"})
            path = str(p)
        if path not in dirs:
            dirs.append(path)
    changed = set(dirs) != set(CFG["photo_dirs"])
    save_photo_dirs(dirs)
    CFG["photo_dirs"] = dirs
    log.info("照片文件夹改为：%s", dirs)
    with S.scan_state_lock:
        if S.phase == "error":
            raise HTTPException(500, S.error)
        if S.phase != "ready":
            # 启动流程（含模型加载）持有扫描锁，结束时会看到这个标记并重新扫描；这里不能直接扫，模型还没有
            S.rescan_again = True
            if changed:
                S.cancel_scan.set()
            return {"photo_dirs": dirs, "rescan": "after_load"}
    return {"photo_dirs": dirs, "rescan": rescan(cancel_current=changed)}


class PathList(BaseModel):
    paths: list[str] = Field(max_length=200)


@app.post("/api/folders")
def folders(body: PathList):
    """拖进窗口的东西里哪些是文件夹：界面据此询问要不要加进图库（真正添加时 PUT /api/library 还会再检查）。"""
    return {"folders": [p for p in body.paths if Path(p).is_absolute() and Path(p).is_dir()]}


class IdList(BaseModel):
    ids: list[int] = Field(max_length=5000)


@app.post("/api/duplicates/verify")
def verify_duplicates(body: IdList, scan_id: int, cat: str = DUP_CAT):
    """勾选前只复核指定组。用户可能在两次扫描之间移走或替换了保留的原图。"""
    from .duplicates import check_originals

    snap = S.snap

    def current():
        return (snap is not None and S.snap is snap and S.task is None and S.scan_id == scan_id
                and (S.warning or {}).get("code") != "scan_failed")

    with S.dup_lock:
        if not current() or not snap.dups or snap.dups[0] != scan_id:
            return {"valid": False}
        wanted = set(body.ids)
        selected = []
        for g in snap.dups[1]:
            head = g["ids"][0]
            if head not in wanted:
                continue
            wanted.remove(head)
            if check_originals(snap.meta, g["ids"]) != g["checked"]:
                snap.dups = None  # 下次刷新重新计算建议
                return {"valid": False}
            include_near = cat == "near" or (cat != "identical" and g["cat"] == "near")
            selected.extend(i for i, role in g["roles"].items()
                            if role == "identical" or (include_near and role == "near"))
        if wanted or not current():  # 读取 NAS 原图期间可能已切换快照
            return {"valid": False}
        return {"valid": True, "ids": selected}


@app.post("/api/missing")
def missing(body: IdList):
    """这些照片里哪些已经被删掉了（用户整理重复照片时在资源管理器里删的），界面据此标出“已删除”。
    所在的照片文件夹整个访问不到（NAS 断开等）时不算删除。"""
    snap = get_snap(need_vectors=False)
    online = [d for d in CFG["photo_dirs"] if os.path.isdir(d)]
    gone = []
    for pid in body.ids:
        path = snap.meta[pid]["path"] if pid in snap.meta else None
        if not path or not any(is_under(path, d) for d in online):
            continue
        try:
            os.stat(path)
        except FileNotFoundError:
            gone.append(pid)
        except OSError:
            pass  # 权限不足或临时 I/O 故障不能证明照片已删除
    return {"missing": gone}


class ExportRequest(BaseModel):
    ids: list[int] = Field(max_length=5000)
    dest: str
    include_groups: bool = False


def _same_file_content(src, target, src_size):
    """判断两个常规文件字节内容是否完全一致（先比大小，不等即跳过读盘）。"""
    if not target.is_file() or target.stat().st_size != src_size:
        return False
    with open(src, "rb") as f1, open(target, "rb") as f2:
        while True:
            b1 = f1.read(65536)
            b2 = f2.read(65536)
            if b1 != b2:
                return False
            if not b1:
                return True


@app.post("/api/export")
def export(body: ExportRequest):
    """把选中的照片复制到指定文件夹（只读原图）。同名（含序号后缀）且内容相同的视为已导出过，跳过；不同内容的改名保存。"""
    import shutil

    snap = get_snap(need_vectors=False)
    dest = Path(body.dest.strip())
    if not dest.is_absolute() or not dest.is_dir():
        raise HTTPException(400, {"code": "export_dir_not_found", "path": body.dest})
    dest = dest.resolve()
    for d in CFG["photo_dirs"] + [CFG["index_dir"]]:
        if dest == Path(d) or dest.is_relative_to(Path(d)):
            raise HTTPException(400, {"code": "export_dir_in_library"})
    picked, seen = [], set()
    for pid in body.ids:
        if pid not in snap.meta:
            continue
        for m in snap.members[snap.group_of[pid]] if body.include_groups else [pid]:
            if m not in seen:
                seen.add(m)
                picked.append(m)
    copied, skipped, failed = 0, 0, []
    for pid in picked:
        src = Path(snap.meta[pid]["path"])
        try:
            src_size = src.stat().st_size
            target = dest / src.name
            matched = False
            n = 1
            while target.exists():
                if _same_file_content(src, target, src_size):
                    matched = True
                    break
                target = dest / f"{src.stem}_{n}{src.suffix}"
                n += 1
            if matched:
                skipped += 1
                continue
            shutil.copy2(src, target)
            copied += 1
        except OSError as e:
            log.warning("导出失败 %s：%s", src, e)
            failed.append(src.name)
    log.info("导出 %d 张到 %s（跳过 %d，失败 %d）", copied, dest, skipped, len(failed))
    return {"copied": copied, "skipped": skipped, "failed": failed, "dest": str(dest)}


@app.post("/api/rescan")
def start_rescan(retry_failed: bool = False):
    if S.phase == "error":
        raise HTTPException(500, S.error)
    if S.phase != "ready":
        raise HTTPException(503, {"code": "model_loading"})
    return {"rescan": rescan(retry_failed=retry_failed)}


def _etag_matches(if_none_match, etag):
    if not if_none_match:
        return False
    target = etag[2:] if etag.startswith("W/") else etag
    for raw in if_none_match.split(","):
        token = raw.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:]
        if token == target:
            return True
    return False


def _file_response(path, st, media_type, headers, detail=None):
    """返回文件响应；Windows 下 FileResponse 对早于 1970 或晚于 3001 的 st_mtime 调 formatdate 会抛 Errno 22，
    此时回退直接返回字节流，避免 500。"""
    try:
        return FileResponse(path, media_type=media_type, stat_result=st, headers=headers)
    except (OSError, OverflowError, ValueError):
        try:
            data = Path(path).read_bytes()
        except OSError as e:
            raise HTTPException(404, detail) from e
        return Response(data, media_type=media_type, headers=headers)


@app.get("/thumb/{pid}")
def thumb(pid: int, request: Request):
    path = Path(CFG["index_dir"]) / "thumbs" / f"{pid}.jpg"
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
    except OSError:
        raise HTTPException(404) from None
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return _file_response(path, st, "image/jpeg", headers)


@app.get("/photo/{pid}")
def photo(pid: int, request: Request, max_side: int = Query(2048, ge=256, le=8192),
          fmt: str = Query("jpeg", pattern="^(jpeg|png)$")):
    """预览或复制用：按方向转正并缩小后返回；原图只读不改。"""
    info = S.snap.meta.get(pid) if S.snap else None
    if not info:
        raise HTTPException(404, {"code": "photo_not_found"})
    path = info["path"]
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
    except OSError as e:
        raise HTTPException(404, {"code": "original_unavailable"}) from e
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}-{max_side}-{fmt}"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    passthrough = False
    try:
        with Image.open(path) as im:
            orient = im.getexif().get(274)
            # 方向正常且不超过预览尺寸的 JPEG 直接返回原文件，避免重复解码与二次有损压缩
            if (fmt == "jpeg" and im.format == "JPEG" and im.mode in ("RGB", "L")
                    and orient in (None, 1) and max(im.size) <= max_side):
                passthrough = True
            else:
                im.draft("RGB", (max_side, max_side))
                im.thumbnail((max_side, max_side))  # 先缩再转正，大图节省内存峰值
                im = ImageOps.exif_transpose(im)
                if fmt == "png":
                    im = im.convert("RGBA") if has_alpha(im) else (im if im.mode == "RGB" else im.convert("RGB"))
                else:
                    im = to_rgb(im)
    except (OSError, ValueError, SyntaxError, TypeError, RuntimeError, Image.DecompressionBombError) as e:
        raise HTTPException(404, {"code": "original_unavailable"}) from e
    if passthrough:
        return _file_response(path, st, "image/jpeg", headers, detail={"code": "original_unavailable"})
    buf = io.BytesIO()
    if fmt == "png":  # 剪贴板只接受 PNG
        im.save(buf, "PNG", compress_level=1)
    else:
        im.save(buf, "JPEG", quality=88)
    return Response(buf.getvalue(), media_type=f"image/{fmt}", headers=headers)


@app.get("/api/info/{pid}")
def info(pid: int):
    """预览面板用的补充信息：文件大小、相机型号。按需读取，不存进索引。"""
    meta = S.snap.meta.get(pid) if S.snap else None
    if not meta:
        raise HTTPException(404, {"code": "photo_not_found"})
    out = {"bytes": meta.get("bytes"), "camera": None}
    try:
        out["bytes"] = os.path.getsize(meta["path"])
        with Image.open(meta["path"]) as im:
            exif = im.getexif()
        make, model = str(exif.get(271) or "").strip("\x00 "), str(exif.get(272) or "").strip("\x00 ")
        out["camera"] = (model if make.lower() in model.lower() else f"{make} {model}".strip()) or None
    except (OSError, ValueError, SyntaxError, TypeError, RuntimeError, Image.DecompressionBombError):
        pass  # 原图不可访问或损坏时回退索引里的文件大小，界面照常显示其他信息
    return out


# 界面静态文件：Tauri 用编进 exe 的那份，这里挂出来是为了能直接用浏览器调试；发布包里没有 app/src，就不挂
UI_DIR = ROOT / "app" / "src"
if UI_DIR.is_dir():
    app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")


def exit_with_parent(pid):
    """界面进程退出（包括崩溃）后后端跟着退出，避免残留在后台占显存。

    不用“读 stdin 到 EOF”的办法：Windows 上有线程阻塞读管道 stdin 时，导入 transformers 会卡死。
    """
    if os.name != "nt":  # 其他系统：每 2 秒看一次界面进程还在不在
        def poll():
            while True:
                time.sleep(2)
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    log.info("界面进程已退出，后端随之退出")
                    os._exit(0)
                except PermissionError:
                    pass  # 进程还在，只是没有权限发信号

        threading.Thread(target=poll, daemon=True).start()
        return

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        log.warning("打不开界面进程 %s，后端不会随界面退出", pid)
        return

    def wait():
        kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        log.info("界面进程已退出，后端随之退出")
        os._exit(0)

    threading.Thread(target=wait, daemon=True).start()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--parent-pid", type=int, help="界面进程 PID；它退出后后端随之退出")
    args = ap.parse_args()

    handlers = [
        RotatingFileHandler(
            Path(CFG["index_dir"]) / "backend.log", maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8",
        ),
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", handlers=handlers)

    if args.parent_pid:
        exit_with_parent(args.parent_pid)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", args.port))
    sock.listen(64)
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    threading.Thread(target=boot, daemon=True).start()
    log.info("监听 %s", url)
    # 缩略图目录交给界面外壳，用 asset 协议直接读文件，不经过本进程
    thumbs = Path(CFG["index_dir"]) / "thumbs"
    thumbs.mkdir(exist_ok=True)
    print(f"THUMBS {thumbs}", flush=True)
    print(f"READY {url}", flush=True)
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])


if __name__ == "__main__":
    main()

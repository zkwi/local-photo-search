"""从一个大的照片目录随机抽样，复制一小份出来做测试（先在小样本上试效果，再索引全部照片）。

只读取源目录，不写入、不移动、不改名；复制用 copy2 保留修改时间，并输出抽样清单便于追溯。

用法：
    python scripts/sample_photos.py --src "D:\\Photos" --dst data/photos --n 2000
"""
import argparse
import csv
import random
import shutil
from pathlib import Path

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif", ".jxl"}


def unique_flat_name(rel: Path, used: set[str]) -> str:
    """把相对路径平铺为单层文件名，并解决不同目录平铺后重名（含 Windows 大小写不敏感冲突）。"""
    base = "_".join(rel.parts)
    if base.casefold() not in used:
        used.add(base.casefold())
        return base
    stem = Path(base).stem
    suffix = Path(base).suffix
    seq = 2
    while True:
        cand = f"{stem}_{seq}{suffix}"
        if cand.casefold() not in used:
            used.add(cand.casefold())
            return cand
        seq += 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=20261008)
    ap.add_argument("--manifest", help="抽样清单 CSV 路径（默认写到目标目录下的 sample_manifest.csv）")
    args = ap.parse_args()

    if args.n <= 0:
        raise SystemExit("--n 必须是大于 0 的整数")

    src, dst = Path(args.src).resolve(), Path(args.dst).resolve()
    if not src.is_dir():
        raise SystemExit(f"源目录不存在或不是文件夹：{src}")
    if dst == src or src in dst.parents:
        raise SystemExit("目标目录不能在源目录里面")

    manifest = Path(args.manifest).resolve() if args.manifest else dst / "sample_manifest.csv"
    if manifest == src or src in manifest.parents:
        raise SystemExit("抽样清单不能写在源目录里面")

    files = sorted(p for p in src.rglob("*") if p.is_file() and p.suffix.lower() in EXTS)
    picked = sorted(random.Random(args.seed).sample(files, min(args.n, len(files))))
    dst.mkdir(parents=True, exist_ok=True)

    rows = []
    used: set[str] = set()
    for i, p in enumerate(picked, 1):
        rel = p.relative_to(src)
        # 平铺成 2025_10_IMG_xxx.jpg：避免不同子目录同名冲突，也保留来源子目录；若平铺后仍重名则追加序号
        name = unique_flat_name(rel, used)
        out = dst / name
        size = p.stat().st_size
        if not out.exists() or out.stat().st_size != size:
            shutil.copy2(p, out)
        rows.append((str(rel), name, size))
        if i % 200 == 0:
            print(f"已复制 {i}/{len(picked)}", flush=True)

    manifest.parent.mkdir(parents=True, exist_ok=True)
    with open(manifest, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["source_relpath", "dest_name", "bytes"])
        w.writerows(rows)
    print(f"候选 {len(files)} 张，复制 {len(picked)} 张到 {dst}，共 {sum(r[2] for r in rows) / 1024**3:.2f} GB")


if __name__ == "__main__":
    main()

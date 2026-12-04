"""发版前的一致性检查：版本号写在 4 个文件里，3 个锁文件也各记着一份，发布脚本按 tauri.conf.json 的版本给安装包命名。"""
import json
import tomllib

from conftest import ROOT


def test_versions_match():
    def read(path):
        return (ROOT / path).read_text(encoding="utf-8")

    def locked(path):
        return next(p["version"] for p in tomllib.loads(read(path))["package"] if p["name"] == "local-photo-search")

    npm_lock = json.loads(read("app/package-lock.json"))
    versions = {
        "pyproject.toml": tomllib.loads(read("pyproject.toml"))["project"]["version"],
        "Cargo.toml": tomllib.loads(read("app/src-tauri/Cargo.toml"))["package"]["version"],
        "tauri.conf.json": json.loads(read("app/src-tauri/tauri.conf.json"))["version"],
        "package.json": json.loads(read("app/package.json"))["version"],
        # 下面三个锁文件忘了改的话：CI 的 uv sync --locked、发布时的 cargo build --locked 会失败
        "uv.lock": locked("uv.lock"),
        "Cargo.lock": locked("app/src-tauri/Cargo.lock"),
        "package-lock.json": npm_lock["version"],
        "package-lock.json packages": npm_lock["packages"][""]["version"],
    }
    assert len(set(versions.values())) == 1, versions


def test_china_mirror_script_is_ascii():
    """cmd.exe 会把批处理里的中文切碎后当命令执行，所以只能用 ASCII。"""
    (ROOT / "scripts/start-with-china-mirrors.cmd").read_bytes().decode("ascii")


def test_china_mirror_script_matches_product_name():
    """国内镜像启动脚本启动的可执行文件名应与 tauri.conf.json 的 productName 一致。"""
    product_name = json.loads((ROOT / "app/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))["productName"]
    script = (ROOT / "scripts/start-with-china-mirrors.cmd").read_text(encoding="ascii")
    assert f"%~dp0{product_name}.exe" in script


def test_config_example_keys_match_defaults(tmp_path, monkeypatch):
    """config.example.json 的键集合应与 backend.common.load_config 默认键一致。"""
    from backend import common

    monkeypatch.setattr(common, "ROOT", tmp_path)
    monkeypatch.setattr(common, "CONFIG_PATH", tmp_path / "config.json")
    example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    defaults = common.load_config()
    assert set(example) == set(defaults)

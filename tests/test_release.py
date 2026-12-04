"""发版前的一致性检查：版本号写在 4 个文件里，3 个锁文件也各记着一份，发布脚本按 tauri.conf.json 的版本给安装包命名。"""
import json
import re
import tomllib

import pytest
from conftest import ROOT

_PRERELEASE_MAP = {
    "a": "a",
    "alpha": "a",
    "b": "b",
    "beta": "b",
    "c": "rc",
    "rc": "rc",
    "pre": "rc",
    "preview": "rc",
    "dev": ".dev",
}
_VERSION_RE = re.compile(
    r"^(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-._]?(?P<pre>alpha|beta|preview|pre|rc|dev|a|b|c)[-._]?(?P<num>\d+))?$",
    re.IGNORECASE,
)


def normalize_pep440(version: str) -> str:
    """把 SemVer / PEP 440 版本号归一化为 PEP 440 规范形式，便于跨生态等价比对。"""
    s = version.strip()
    m = _VERSION_RE.fullmatch(s)
    if not m:
        return s
    release = m.group("release")
    pre = m.group("pre")
    if pre is None:
        return release
    return f"{release}{_PRERELEASE_MAP[pre.lower()]}{int(m.group('num'))}"


def _assert_versions_match(semver_versions: dict[str, str], py_versions: dict[str, str]) -> None:
    """SemVer 文件内部须完全一致；pyproject.toml / uv.lock 与对应 PEP 440 规范形式等价。"""
    all_versions = {**semver_versions, **py_versions}
    assert len(set(semver_versions.values())) == 1, all_versions
    expected_py = normalize_pep440(next(iter(semver_versions.values())))
    assert normalize_pep440(py_versions["pyproject.toml"]) == expected_py, all_versions
    assert py_versions["uv.lock"] == expected_py, all_versions


def test_versions_match():
    def read(path):
        return (ROOT / path).read_text(encoding="utf-8")

    def locked(path):
        return next(p["version"] for p in tomllib.loads(read(path))["package"] if p["name"] == "local-photo-search")

    npm_lock = json.loads(read("app/package-lock.json"))
    semver_versions = {
        "Cargo.toml": tomllib.loads(read("app/src-tauri/Cargo.toml"))["package"]["version"],
        "tauri.conf.json": json.loads(read("app/src-tauri/tauri.conf.json"))["version"],
        "package.json": json.loads(read("app/package.json"))["version"],
        # 下面锁文件忘了改的话：发布时的 cargo build --locked 会失败
        "Cargo.lock": locked("app/src-tauri/Cargo.lock"),
        "package-lock.json": npm_lock["version"],
        "package-lock.json packages": npm_lock["packages"][""]["version"],
    }
    py_versions = {
        "pyproject.toml": tomllib.loads(read("pyproject.toml"))["project"]["version"],
        # uv lock 会按 PEP 440 规范化预发布号（如 0.5.0-rc.1 -> 0.5.0rc1）；忘了更新会导致 CI 的 uv sync --locked 失败
        "uv.lock": locked("uv.lock"),
    }
    _assert_versions_match(semver_versions, py_versions)


@pytest.mark.parametrize(
    ("semver", "pep440"),
    [
        ("0.4.0", "0.4.0"),
        ("1.2.3", "1.2.3"),
        ("0.5.0-alpha.1", "0.5.0a1"),
        ("0.5.0-alpha.0", "0.5.0a0"),
        ("0.5.0-beta.2", "0.5.0b2"),
        ("0.5.0-rc.1", "0.5.0rc1"),
        ("0.5.0-rc.10", "0.5.0rc10"),
        ("0.5.0-dev.1", "0.5.0.dev1"),
    ],
)
def test_normalize_pep440_matches(semver, pep440):
    assert normalize_pep440(semver) == pep440
    assert normalize_pep440(pep440) == pep440


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("0.5.0-rc.1", "0.5.0-rc.2"),
        ("0.5.0-rc.1", "0.5.0rc2"),
        ("0.5.0-alpha.1", "0.5.0b1"),
        ("0.5.0-beta.2", "0.5.0rc2"),
        ("0.5.0-rc.1", "0.5.0"),
        ("0.5.0-rc", "0.5.0rc0"),
        ("0.5.0-nightly.1", "0.5.0"),
    ],
)
def test_normalize_pep440_rejects_mismatches(left, right):
    assert normalize_pep440(left) != normalize_pep440(right)


def test_assert_versions_match_prerelease_rules():
    def semver_set(v):
        return {
            "Cargo.toml": v,
            "tauri.conf.json": v,
            "package.json": v,
            "Cargo.lock": v,
            "package-lock.json": v,
            "package-lock.json packages": v,
        }

    # 正式版与各类预发布版（pyproject.toml 写 SemVer 或 PEP 440 均可，uv.lock 为 PEP 440）
    _assert_versions_match(semver_set("0.4.0"), {"pyproject.toml": "0.4.0", "uv.lock": "0.4.0"})
    _assert_versions_match(semver_set("0.5.0-alpha.1"), {"pyproject.toml": "0.5.0-alpha.1", "uv.lock": "0.5.0a1"})
    _assert_versions_match(semver_set("0.5.0-beta.2"), {"pyproject.toml": "0.5.0-beta.2", "uv.lock": "0.5.0b2"})
    _assert_versions_match(semver_set("0.5.0-rc.1"), {"pyproject.toml": "0.5.0-rc.1", "uv.lock": "0.5.0rc1"})
    _assert_versions_match(semver_set("0.5.0-rc.1"), {"pyproject.toml": "0.5.0rc1", "uv.lock": "0.5.0rc1"})

    # 不同预发布号、阶段不匹配、正式版与预发布混用、SemVer 生态内部不一致、未规范化 uv.lock 均应报错
    bad_cases = [
        (semver_set("0.5.0-rc.1"), {"pyproject.toml": "0.5.0-rc.1", "uv.lock": "0.5.0rc2"}),
        (semver_set("0.5.0-beta.2"), {"pyproject.toml": "0.5.0-beta.1", "uv.lock": "0.5.0b2"}),
        (semver_set("0.5.0-alpha.1"), {"pyproject.toml": "0.5.0-alpha.1", "uv.lock": "0.5.0b1"}),
        (semver_set("0.5.0-rc.1"), {"pyproject.toml": "0.5.0-rc.1", "uv.lock": "0.5.0"}),
        (semver_set("0.5.0-rc.1"), {"pyproject.toml": "0.5.0-rc.1", "uv.lock": "0.5.0-rc.1"}),
        (
            {**semver_set("0.5.0-rc.1"), "tauri.conf.json": "0.5.0rc1"},
            {"pyproject.toml": "0.5.0-rc.1", "uv.lock": "0.5.0rc1"},
        ),
    ]
    for semver_versions, py_versions in bad_cases:
        with pytest.raises(AssertionError):
            _assert_versions_match(semver_versions, py_versions)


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

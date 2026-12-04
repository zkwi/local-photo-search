"""选 GPU 还是 CPU：锁定的 PyTorch（CUDA 13 版）只支持 Turing（GTX 16 / RTX 20）及更新的显卡，老显卡要自动改用 CPU。
用假的 torch 模拟各种显卡，不需要真的显卡。"""
import sys
import types

import httpx
import pytest

from backend import common
from backend.common import ModelDownloadError, pick_device


class FakeTensor:
    def add_(self, _):
        return self

    def item(self):
        return 1.0


class FakeTorch:
    def __init__(self, available=True, capability=(8, 9), kernels_work=True):
        self.cuda = self
        self._available, self._capability, self._works = available, capability, kernels_work

    def is_available(self):
        return self._available

    def get_device_capability(self):
        return self._capability

    def zeros(self, *_, device=None):
        if not self._works:
            raise RuntimeError("CUDA error: no kernel image is available for execution on the device")
        return FakeTensor()


def test_pick_device():
    assert pick_device(FakeTorch(available=False)) == "cpu"
    assert pick_device(FakeTorch(capability=(8, 9))) == "cuda"  # RTX 40 系
    assert pick_device(FakeTorch(capability=(7, 5))) == "cuda"  # GTX 16 / RTX 20 系
    assert pick_device(FakeTorch(capability=(6, 1))) == "cpu"  # GTX 10 系：没有对应的内核
    assert pick_device(FakeTorch(capability=(8, 6), kernels_work=False)) == "cpu"  # 试算失败（驱动等问题）


def test_load_model_only_wraps_download_errors(monkeypatch):
    """二次加载遇到 CUDA OOM / RuntimeError 等非下载错误时原样抛出，不再误包成 ModelDownloadError。"""
    fake_torch = types.SimpleNamespace(
        bfloat16="bf16",
        float32="fp32",
        cuda=types.SimpleNamespace(is_available=lambda: False, is_bf16_supported=lambda: False),
    )
    monkeypatch.setattr(common, "import_torch", lambda: fake_torch)
    monkeypatch.setattr(common, "pick_device", lambda _t: "cpu")

    def install_fake_st(second_error):
        calls = []

        def fake_st(model_id, **kwargs):
            calls.append(kwargs.get("local_files_only", False))
            if kwargs.get("local_files_only"):
                raise OSError("not cached locally")
            raise second_error

        monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(SentenceTransformer=fake_st))
        return calls

    # 1) CUDA OOM / 通用 RuntimeError：不应变成 ModelDownloadError
    calls = install_fake_st(RuntimeError("CUDA out of memory"))
    with pytest.raises(RuntimeError, match="CUDA out of memory") as exc_info:
        common.load_model("google/embeddinggemma-2")
    assert not isinstance(exc_info.value, ModelDownloadError)
    assert calls == [True, False]

    # 2) 网络连接失败：应归类为 ModelDownloadError
    install_fake_st(ConnectionError("network unreachable"))
    with pytest.raises(ModelDownloadError, match="ConnectionError"):
        common.load_model("google/embeddinggemma-2")

    # 3) httpx 超时：应归类为 ModelDownloadError
    install_fake_st(httpx.ConnectTimeout("timed out"))
    with pytest.raises(ModelDownloadError, match="ConnectTimeout"):
        common.load_model("google/embeddinggemma-2")

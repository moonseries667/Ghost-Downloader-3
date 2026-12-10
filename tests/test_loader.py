from __future__ import annotations

from pathlib import Path

from app.loader import isSamePackTree, seedPacks


def createPack(
    root: Path,
    name: str,
    version: str,
    files: dict[str, bytes] | None = None,
) -> Path:
    packDir = root / name
    packDir.mkdir(parents=True, exist_ok=True)
    (packDir / "manifest.toml").write_text(
        f'[pack]\nentry = "pack.py"\nclass = "SamplePack"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (packDir / "pack.py").write_text("class SamplePack:\n    pass\n", encoding="utf-8")
    for relPath, content in (files or {}).items():
        filePath = packDir / relPath
        filePath.parent.mkdir(parents=True, exist_ok=True)
        filePath.write_bytes(content)
    return packDir


def test_seed_packs_skips_higher_version(tmp_path):
    seedDir = tmp_path / "seed"
    targetDir = tmp_path / "user"
    createPack(seedDir, "demo_pack", "1.0.0", {"marker.txt": b"seed"})
    createPack(targetDir, "demo_pack", "1.1.0", {"marker.txt": b"user"})

    seedPacks(seedDir, targetDir)

    assert (targetDir / "demo_pack" / "marker.txt").read_bytes() == b"user"


def test_seed_packs_skips_same_version_same_content_ignoring_cache_and_hidden(tmp_path):
    seedDir = tmp_path / "seed"
    targetDir = tmp_path / "user"
    seedPack = createPack(seedDir, "demo_pack", "1.0.0", {"sub/data.bin": b"same"})
    targetPack = createPack(
        targetDir,
        "demo_pack",
        "1.0.0",
        {
            "sub/data.bin": b"same",
            "__pycache__/pack.cpython-312.pyc": b"bytecode",
            "stale.pyo": b"pyo",
            ".hidden/cache.txt": b"ignore",
            ".DS_Store": b"ignore",
            "user_only_marker.tmp": b"keep",
        },
    )
    # 额外确认 isSamePackTree 忽略缓存和隐藏项，同时正常比较有效文件
    (targetPack / "user_only_marker.tmp").unlink()
    (seedPack / "__pycache__").mkdir()
    (seedPack / "__pycache__" / "seed.pyc").write_bytes(b"seed-pyc")
    assert isSamePackTree(seedPack, targetPack) is True

    # 通过修改已存在的文件权限标记或只写目标中保留的缓存文件验证未触发覆盖
    (targetPack / "kept.pyc").write_bytes(b"kept")
    seedPacks(seedDir, targetDir)

    assert (targetPack / "kept.pyc").exists()
    assert (targetPack / "__pycache__" / "pack.cpython-312.pyc").exists()


def test_seed_packs_overwrites_same_version_when_content_differs(tmp_path):
    seedDir = tmp_path / "seed"
    targetDir = tmp_path / "user"
    createPack(seedDir, "demo_pack", "1.0.0", {"sub/data.bin": b"new-seed"})
    createPack(targetDir, "demo_pack", "1.0.0", {"sub/data.bin": b"old-user", "extra.txt": b"1"})

    seedPacks(seedDir, targetDir)

    assert (targetDir / "demo_pack" / "sub" / "data.bin").read_bytes() == b"new-seed"
    assert not (targetDir / "demo_pack" / "extra.txt").exists()


def test_seed_packs_overwrites_lower_version(tmp_path):
    seedDir = tmp_path / "seed"
    targetDir = tmp_path / "user"
    createPack(seedDir, "demo_pack", "1.2.0", {"marker.txt": b"upgraded"})
    createPack(targetDir, "demo_pack", "1.0.0", {"marker.txt": b"old"})

    seedPacks(seedDir, targetDir)

    assert (targetDir / "demo_pack" / "marker.txt").read_bytes() == b"upgraded"
    assert 'version = "1.2.0"' in (targetDir / "demo_pack" / "manifest.toml").read_text(encoding="utf-8")

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.models.task import Task, TaskStatus
from telegram_pack.config import telegramConfig
from telegram_pack.inbox import InboxBundle
from telegram_pack.parse import groupExportedMessages, toBundleDisplayName, toMessageRange
from telegram_pack.runtime import DOWNLOAD_TEMPLATE, TdlDownloadSpec, TdlProgress
from telegram_pack.task import StallError, TelegramTask, buildBundleTask, syncStagingFiles, toMediaBundle


def fileMessage(messageId: int, fileName: str, *, size: int = 100, groupedId=None, text: str = "") -> dict:
    return {
        "id": messageId,
        "file": fileName,
        "size": size,
        "grouped_id": groupedId,
        "date": 0,
        "text": text,
        "raw": {
            "ID": messageId,
            "Media": {"Document": {"Size": size, "Attributes": [{"FileName": fileName}]}},
        },
    }


def mediaBundle(messages: list[dict], chatId: str = "c1"):
    return groupExportedMessages({"id": chatId, "messages": messages})[0]


class FakeTdlRunner:
    """只写磁盘的 tdl 替身，记录每次下载 spec 与 export.json 内容。"""

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        *,
        isBusy: bool = False,
        onDownload=None,
        chunkCount: int = 1,
        chunkDelay: float = 0.0,
        progress: TdlProgress | None = None,
        onProgressSent=None,
    ) -> None:
        self.files = dict(files or {})
        self._isBusy = isBusy
        self.onDownload = onDownload
        self.chunkCount = chunkCount
        self.chunkDelay = chunkDelay
        self.progress = progress
        self.onProgressSent = onProgressSent
        self.specs: list[TdlDownloadSpec] = []
        self.exportPayloads: list[dict] = []
        self.runtime = SimpleNamespace(path=lambda: "/fake/tdl")

    @property
    def isBusy(self) -> bool:
        return self._isBusy

    async def download(self, spec: TdlDownloadSpec, onProgress=None, onStarted=None) -> None:
        self.specs.append(spec)
        if spec.exportFile is not None and spec.exportFile.exists():
            self.exportPayloads.append(json.loads(spec.exportFile.read_text(encoding="utf-8")))
        self._isBusy = True
        try:
            if onStarted is not None:
                onStarted()
            if self.onDownload is not None:
                await self.onDownload(spec, onProgress)
            else:
                await self.writeFiles(spec)
            if self.progress is not None and onProgress is not None:
                onProgress(self.progress)
                if self.onProgressSent is not None:
                    self.onProgressSent()
        finally:
            self._isBusy = False

    async def writeFiles(self, spec: TdlDownloadSpec) -> None:
        for name, content in self.files.items():
            target = spec.outputFolder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            chunkSize = max(1, (len(content) + self.chunkCount - 1) // self.chunkCount)
            for start in range(0, len(content), chunkSize):
                with target.open("wb" if start == 0 else "ab") as file:
                    file.write(content[start:start + chunkSize])
                await asyncio.sleep(self.chunkDelay)


async def noSpeedLimit() -> None:
    pass


def buildUrlTask(folder, runner: FakeTdlRunner, *, name: str = "channel_42") -> TelegramTask:
    task = TelegramTask(
        name=name,
        url="https://t.me/channel/42",
        outputFolder=folder,
        chatId="channel",
        sourceMode="url",
    )
    task.runner = runner
    return task


async def test_run_single_export_writes_file_and_cleans_part_path(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([fileMessage(10, "clip.mp4", size=5)])
    runner = FakeTdlRunner({"clip.mp4": b"hello"})
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    assert runner.exportPayloads[0]["messages"][0]["id"] == 10
    assert (folder / task.name).read_bytes() == b"hello"
    assert not task.partPath.exists()
    assert task.status == TaskStatus.COMPLETED


async def test_run_selected_group_files_land_in_named_folder(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([
        fileMessage(10, "a.mp4", size=4, groupedId=900),
        fileMessage(11, "b.mp4", size=5, groupedId=900),
        fileMessage(12, "c.mp4", size=6, groupedId=900),
    ])
    runner = FakeTdlRunner({"a.mp4": b"aaaa", "c.mp4": b"cccccc"})
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)

    assert len(task.files) == 3
    task.setSelection({0, 2})
    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    assert {message["id"] for message in runner.exportPayloads[0]["messages"]} == {10, 12}
    output = folder / task.name
    assert output.is_dir()
    assert {path.name for path in output.iterdir()} == {"a.mp4", "c.mp4"}
    assert task.isOutputFolder is True


async def test_run_url_mode_single_output_replaces_placeholder(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    runner = FakeTdlRunner({"42_solo.bin": b"payload"})
    task = buildUrlTask(folder, runner)
    placeholder = folder / task.name
    placeholder.write_bytes(b"")

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    spec = runner.specs[0]
    assert spec.url == task.url
    assert spec.exportFile is None
    assert spec.template == DOWNLOAD_TEMPLATE
    assert placeholder.is_dir()
    assert (placeholder / "solo.bin").read_bytes() == b"payload"


async def test_run_url_mode_single_output_with_extension_stays_file(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    runner = FakeTdlRunner({"42_solo.bin": b"payload"})
    task = buildUrlTask(folder, runner, name="solo.bin")
    placeholder = folder / task.name
    placeholder.write_bytes(b"")

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    assert placeholder.is_file()
    assert placeholder.read_bytes() == b"payload"


async def test_run_url_mode_multiple_outputs_land_in_folder(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    runner = FakeTdlRunner({"one.bin": b"1", "two.bin": b"22"})
    task = buildUrlTask(folder, runner)
    placeholder = folder / task.name
    placeholder.write_bytes(b"")

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    output = folder / task.name
    assert runner.specs[0].exportFile is None
    assert output.is_dir()
    assert {path.name for path in output.iterdir()} == {"one.bin", "two.bin"}


async def test_sample_staging_reports_speed_and_progress_without_percent_log(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([fileMessage(10, "big.bin", size=200_000)])
    runner = FakeTdlRunner({"big.bin": b"x" * 200_000}, chunkCount=10, chunkDelay=0.005)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    step = task.steps[0]
    step.sampleInterval = 0.01

    speeds: list[int] = []
    progressSamples: list[float] = []

    def reportSpeed(delta: int) -> None:
        speeds.append(delta)
        progressSamples.append(step.progress)

    task.setStatus(TaskStatus.RUNNING)
    await task.run(reportSpeed, noSpeedLimit)

    assert speeds
    assert step.receivedBytes > 0
    assert step.progress > 0
    assert any(progress > 0 for progress in progressSamples)
    assert max(progressSamples) > min(progress for progress in progressSamples if progress > 0)


async def test_percent_log_updates_step_progress(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([fileMessage(10, "small.bin", size=3)])
    runner = FakeTdlRunner(
        {"small.bin": b"abc"},
        progress=TdlProgress(percent=42.0, speed="1.2 MB/s", text=""),
    )
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    snapshots: list[float] = []
    runner.onProgressSent = lambda: snapshots.append(task.steps[0].progress)

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    assert 42.0 in snapshots


async def test_cancel_keeps_half_file_and_resume_completes(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([fileMessage(10, "clip.mp4", size=5)])

    async def hang(spec: TdlDownloadSpec, onProgress) -> None:
        (spec.outputFolder / "clip.mp4").write_bytes(b"half")
        await asyncio.Event().wait()

    runner = FakeTdlRunner({"clip.mp4": b"half"}, onDownload=hang)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    task.setStatus(TaskStatus.RUNNING)

    running = asyncio.create_task(task.run([].append, noSpeedLimit))
    await asyncio.sleep(0.02)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    halfFile = task.partPath / "staging" / "clip.mp4"
    assert halfFile.read_bytes() == b"half"
    assert runner.isBusy is False

    data = task.toDict()
    assert "runner" not in data
    restored = Task.fromDict(data)
    assert isinstance(restored, TelegramTask)
    assert restored.runner is None

    resumedRunner = FakeTdlRunner({"clip.mp4": b"half plus"})
    restored.runner = resumedRunner
    restored.setStatus(TaskStatus.RUNNING)
    await restored.run([].append, noSpeedLimit)

    # --continue 由 TdlRunner.download 统一追加（runtime.py），Fake 只能观测 spec；
    # 此处确认恢复任务仍走 export 模式并复用原 staging 目录。
    assert resumedRunner.specs[0].exportFile is not None
    assert resumedRunner.specs[0].outputFolder == restored.partPath / "staging"
    assert (folder / restored.name).read_bytes() == b"half plus"
    assert restored.status == TaskStatus.COMPLETED
    assert not restored.partPath.exists()


async def test_delete_files_removes_staging_and_export(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    task = buildBundleTask(mediaBundle([fileMessage(10, "clip.mp4")]), folder, chatId="c1")
    staging = task.partPath / "staging"
    staging.mkdir(parents=True)
    (staging / "clip.mp4").write_bytes(b"left")
    exportFile = task.partPath / "export.json"
    exportFile.write_text("{}", encoding="utf-8")

    task.deleteFiles()

    assert not staging.exists()
    assert not exportFile.exists()
    assert not task.partPath.exists()


async def test_task_inherits_telegram_config_options_and_template(downloadFolder, config):
    telegramConfig.threads.value = 12
    telegramConfig.poolSize.value = 16
    telegramConfig.useTakeout.value = True
    bundle = mediaBundle([fileMessage(10, "clip.mp4", size=5)])
    runner = FakeTdlRunner({"10_clip.mp4": b"hello"})
    task = buildBundleTask(bundle, downloadFolder, runner=runner)

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    spec = runner.specs[0]
    assert spec.threads == 12
    assert spec.poolSize == 16
    assert spec.useTakeout is True
    assert spec.template == DOWNLOAD_TEMPLATE


def test_sync_staging_files_counts_tmp_files_and_skips_json(tmp_path):
    (tmp_path / "10_clip.mp4.tmp").write_bytes(b"123456")
    (tmp_path / "11_done.mp4").write_bytes(b"78")
    (tmp_path / "export.json").write_bytes(b'{"ignore": true}')

    assert syncStagingFiles(tmp_path, []) == 8


async def test_move_to_folder_matches_message_id_prefix_and_strips_unmatched(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([
        fileMessage(10, "video.mp4", size=4, groupedId=900),
        fileMessage(11, "video.mp4", size=5, groupedId=900),
    ])
    runner = FakeTdlRunner({
        "10_video.mp4": b"aaaa",
        "11_video.mp4": b"bbbbb",
        "99_extra.jpg": b"cc",
    })
    task = buildBundleTask(bundle, folder, runner=runner)

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    output = folder / task.name
    assert (output / "video.mp4").read_bytes() == b"aaaa"
    assert (output / "video (2).mp4").read_bytes() == b"bbbbb"
    assert (output / "extra.jpg").read_bytes() == b"cc"
    assert all(file.completed for file in task.files)


def test_build_bundle_task_prefers_numeric_media_chat_id_and_restores_inbox_bundle(tmp_path):
    bundle = mediaBundle([
        fileMessage(10, "a.mp4", size=111, groupedId=77),
        fileMessage(11, "b.mp4", size=222, groupedId=77),
    ], chatId="-100123456")
    task = buildBundleTask(bundle, tmp_path, chatId="public_username")
    assert task.chatId == "-100123456"

    inboxBundle = InboxBundle.fromBundle(bundle)
    restored = toMediaBundle(inboxBundle)
    assert restored.groupedId == "77"
    assert [item.size for item in restored.items] == [111, 222]
    assert [item.groupedId for item in restored.items] == ["77", "77"]


async def test_preallocated_tmp_survives_watchdog_and_size_zero_completes(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([fileMessage(10, "big.mp4", size=10_000)])
    snapshots: list[tuple[int, float]] = []

    async def preallocatedDownload(spec: TdlDownloadSpec, onProgress) -> None:
        tmpFile = spec.outputFolder / "10_big.mp4.tmp"
        tmpFile.write_bytes(b"\x00" * 10_000)
        for percent in (10.0, 35.0, 65.0, 90.0):
            await asyncio.sleep(0.02)
            snapshots.append((task.files[0].downloadedBytes, task.steps[0].progress))
            if onProgress is not None:
                onProgress(TdlProgress(percent=percent, speed="5.0 MB/s", text=f"{percent}% 5.0 MB/s"))
        await asyncio.sleep(0.02)
        tmpFile.unlink()
        (spec.outputFolder / "10_big.mp4").write_bytes(b"x" * 10_000)

    runner = FakeTdlRunner(onDownload=preallocatedDownload)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    step = task.steps[0]
    step.stallTimeout = 0.045
    step.maxStallRetries = 0
    step.sampleInterval = 0.01

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    # 预分配 .tmp 不得在首个采样周期把进度撑满，且耗时大于 stallTimeout 仍正常完成
    assert snapshots[0] == (0, 0.0)
    assert len(runner.specs) == 1
    assert task.status == TaskStatus.COMPLETED
    assert (folder / task.name).read_bytes() == b"x" * 10_000

    # size == 0 的已完成非临时文件同样应标记 completed，避免重复下载
    zeroStaging = tmp_path / "zero_staging"
    zeroStaging.mkdir()
    (zeroStaging / "20_unknown.bin").write_bytes(b"payload")
    zeroBundle = mediaBundle([fileMessage(20, "unknown.bin", size=0)])
    zeroTask = buildBundleTask(zeroBundle, folder)
    syncStagingFiles(zeroStaging, zeroTask.files)
    assert zeroTask.files[0].completed is True
    assert zeroTask.files[0].downloadedBytes == 7


async def test_multi_file_progress_updates_per_file_downloaded_and_completed(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([
        fileMessage(10, "a.mp4", size=100, groupedId=900),
        fileMessage(11, "b.mp4", size=200, groupedId=900),
    ])
    midSnapshots: list[tuple[list[bool], list[int], float]] = []

    async def multiStageDownload(spec: TdlDownloadSpec, onProgress) -> None:
        (spec.outputFolder / "10_a.mp4").write_bytes(b"a" * 100)
        (spec.outputFolder / "11_b.mp4.tmp").write_bytes(b"b" * 50)
        if onProgress is not None:
            onProgress(TdlProgress(percent=100.0, speed="2.0 MB/s", text="10_a.mp4 100.0% 2.0 MB/s"))
            onProgress(TdlProgress(percent=25.0, speed="2.0 MB/s", text="11_b.mp4 25.0% 2.0 MB/s"))
            onProgress(TdlProgress(percent=100.0, speed="2.0 MB/s", text="100.0% 2.0 MB/s"))
        await asyncio.sleep(0.03)
        midSnapshots.append((
            [file.completed for file in task.files],
            [file.downloadedBytes for file in task.files],
            task.steps[0].progress,
        ))
        (spec.outputFolder / "11_b.mp4.tmp").unlink()
        (spec.outputFolder / "11_b.mp4").write_bytes(b"b" * 200)
        if onProgress is not None:
            onProgress(TdlProgress(percent=100.0, speed="2.0 MB/s", text="11_b.mp4 100.0% 2.0 MB/s"))

    runner = FakeTdlRunner(onDownload=multiStageDownload)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    task.steps[0].sampleInterval = 0.01
    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    assert midSnapshots
    completedMid, bytesMid, overallMid = midSnapshots[0]
    assert completedMid == [True, False]
    assert bytesMid == [100, 50]
    assert overallMid < 100.0
    assert [file.completed for file in task.files] == [True, True]
    assert (folder / task.name / "a.mp4").read_bytes() == b"a" * 100
    assert (folder / task.name / "b.mp4").read_bytes() == b"b" * 200


def test_build_bundle_task_subset_filters_message_ids(tmp_path):
    bundle = mediaBundle([
        fileMessage(10, "a.mp4", size=111, groupedId=77),
        fileMessage(11, "b.mp4", size=222, groupedId=77),
        fileMessage(12, "c.mp4", size=333, groupedId=77),
    ], chatId="-100123456")

    task = buildBundleTask(bundle, tmp_path, messageIds=[11])

    assert [file.messageId for file in task.files] == [11]
    assert task.fileSize == 222
    assert task.name == "b.mp4"
    assert task.bundleKey == bundle.bundleKey


def test_format_bundle_title_and_message_range(tmp_path):
    longCaption = "  第一行   有很多空格   " + "x" * 60 + "\n第二行忽略"
    title = toBundleDisplayName(longCaption, ["fallback.mp4"], 42)
    assert title.startswith("第一行 有很多空格 ")
    assert title.endswith("...")
    assert len(title) == 63

    assert toBundleDisplayName("\n  \n", ["first.mp4", "second.mp4"], 42) == "first.mp4"
    assert toBundleDisplayName("", [], 42) == "消息 #42"
    assert toMessageRange(10, 10) == "#10"
    assert toMessageRange(10, 15) == "#10~#15"

    bundle = mediaBundle([
        fileMessage(10, "a.mp4", size=100, groupedId=9, text="测试标题\n细节"),
        fileMessage(11, "b.mp4", size=200, groupedId=9),
    ])
    task = buildBundleTask(bundle, tmp_path)
    assert task.messageTitle == "测试标题"
    assert task.messageRange == "#10~#11"
    assert task.concurrencyGroup == "telegram"
    assert task.concurrencyLimit == telegramConfig.maxConcurrentTasks.value

    restored = Task.fromDict(task.toDict())
    assert isinstance(restored, TelegramTask)
    assert restored.messageTitle == "测试标题"
    assert restored.messageRange == "#10~#11"


async def test_watchdog_stall_recovers_with_continue_and_clean_temp(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([fileMessage(10, "clip.mp4", size=10)])
    attempts = 0
    tempPresenceByAttempt: list[bool] = []

    async def onDownload(spec: TdlDownloadSpec, onProgress) -> None:
        nonlocal attempts
        attempts += 1
        tmpFile = spec.outputFolder / "10_clip.mp4.tmp"
        tempPresenceByAttempt.append(tmpFile.exists())
        if attempts == 1:
            tmpFile.write_bytes(b"123")
            if onProgress is not None:
                onProgress(TdlProgress(percent=30.0, speed="0 B/s", text="30.0% 0 B/s"))
            await asyncio.Event().wait()
        elif attempts in (2, 3):
            if onProgress is not None:
                onProgress(TdlProgress(percent=30.0, speed="0 B/s", text="30.0% 0 B/s"))
            await asyncio.Event().wait()
        elif attempts == 4:
            (spec.outputFolder / "10_clip.mp4").write_bytes(b"0123456789")

    runner = FakeTdlRunner(onDownload=onDownload)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    step = task.steps[0]
    step.stallTimeout = 0.05
    step.maxStallRetries = 2
    step.retryBackoff = 0.01
    step.sampleInterval = 0.01

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    assert attempts == 4
    # 第 1 次有真实进展重置计数；第 2 次(retry=1)保留 .tmp；第 3 次(retry=2)清理 .tmp 后第 4 次成功
    assert tempPresenceByAttempt == [False, True, True, False]
    assert (folder / task.name).read_bytes() == b"0123456789"
    assert task.status == TaskStatus.COMPLETED


async def test_multi_file_isolation_skips_bad_file_preserves_healthy_and_resumes(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([
        fileMessage(10, "good1.mp4", size=4, groupedId=88),
        fileMessage(11, "bad.mp4", size=5, groupedId=88),
        fileMessage(12, "good2.mp4", size=6, groupedId=88),
    ])

    async def onDownload(spec: TdlDownloadSpec, onProgress) -> None:
        payload = json.loads(spec.exportFile.read_text(encoding="utf-8"))
        ids = [m["id"] for m in payload["messages"]]
        if 10 in ids:
            (spec.outputFolder / "10_good1.mp4").write_bytes(b"aaaa")
        if 11 in ids:
            await asyncio.Event().wait()
        if 12 in ids:
            (spec.outputFolder / "12_good2.mp4").write_bytes(b"cccccc")

    runner = FakeTdlRunner(onDownload=onDownload)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    step = task.steps[0]
    step.stallTimeout = 0.04
    step.maxStallRetries = 1
    step.retryBackoff = 0.005
    step.sampleInterval = 0.01

    task.setStatus(TaskStatus.RUNNING)
    with pytest.raises(Exception) as errorInfo:
        await task.run([].append, noSpeedLimit)

    assert "已完成 2/3 个文件，1 个文件下载失败" in str(errorInfo.value)
    assert task.status == TaskStatus.FAILED
    assert [f.completed for f in task.files] == [True, False, True]
    outputDir = folder / task.name
    assert (outputDir / "good1.mp4").read_bytes() == b"aaaa"
    assert (outputDir / "good2.mp4").read_bytes() == b"cccccc"
    assert any(spec.limit == 1 for spec in runner.specs)

    # 恢复后只重下失败的 bad.mp4
    resumeRunner = FakeTdlRunner({"11_bad.mp4": b"bbbbb"})
    task.runner = resumeRunner
    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    assert [m["id"] for m in resumeRunner.exportPayloads[0]["messages"]] == [11]
    assert (outputDir / "bad.mp4").read_bytes() == b"bbbbb"
    assert task.status == TaskStatus.COMPLETED


async def test_selection_updates_and_user_cancel_passes_through(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([
        fileMessage(10, "a.mp4", size=4, groupedId=50),
        fileMessage(11, "b.mp4", size=5, groupedId=50),
    ])
    task = buildBundleTask(bundle, folder, runner=FakeTdlRunner({"10_a.mp4": b"aaaa"}))
    task.setSelection({0})
    assert task.isStepSelected(task.steps[0], task.selectedIndexes) is True
    task.setSelection(set())
    assert task.isStepSelected(task.steps[0], task.selectedIndexes) is False

    task.setSelection({0})
    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)
    assert task.status == TaskStatus.COMPLETED

    # 完成后再勾选未下载文件，任务状态应回到待下载并可继续执行
    task.setSelection({0, 1})
    assert task.status == TaskStatus.WAITING
    task.runner = FakeTdlRunner({"11_b.mp4": b"bbbbb"})
    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)
    assert task.status == TaskStatus.COMPLETED

    # 用户取消应直接穿透 CancelledError 不触发重试
    calls = 0

    async def hang(spec, onProgress):
        nonlocal calls
        calls += 1
        await asyncio.Event().wait()

    task2 = buildBundleTask(mediaBundle([fileMessage(20, "x.mp4", size=5)]), folder, runner=FakeTdlRunner(onDownload=hang))
    task2.steps[0].stallTimeout = 5.0
    task2.setStatus(TaskStatus.RUNNING)
    running = asyncio.create_task(task2.run([].append, noSpeedLimit))
    await asyncio.sleep(0.02)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert calls == 1


async def test_multi_file_retry_preserves_sibling_tmp_and_resets_isolation_after_skip(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([
        fileMessage(10, "bad.mp4", size=5, groupedId=99),
        fileMessage(11, "good1.mp4", size=5, groupedId=99),
        fileMessage(12, "good2.mp4", size=6, groupedId=99),
    ])
    siblingTmpObserved: list[bool] = []
    batchRuns: list[tuple[list[int], int]] = []

    async def onDownload(spec: TdlDownloadSpec, onProgress) -> None:
        payload = json.loads(spec.exportFile.read_text(encoding="utf-8"))
        ids = [m["id"] for m in payload["messages"]]
        batchRuns.append((ids, spec.limit))
        siblingTmp = spec.outputFolder / "11_good1.mp4.tmp"
        if ids == [10, 11, 12]:
            siblingTmpObserved.append(siblingTmp.exists())
            if not siblingTmp.exists():
                siblingTmp.write_bytes(b"pa")
                if onProgress is not None:
                    onProgress(TdlProgress(percent=40.0, speed="1.0 MB/s", text="11_good1.mp4 40.0%"))
            await asyncio.Event().wait()
        if ids == [10]:
            # 隔离模式下清理 10 的临时文件不得波及兄弟文件 11_good1.mp4.tmp
            assert siblingTmp.exists()
            (spec.outputFolder / "10_bad.mp4.tmp").write_bytes(b"bad")
            await asyncio.Event().wait()
        # 跳过 10 后必须退出隔离模式恢复 groupConcurrency=2 并发下载 [11, 12]
        assert siblingTmp.exists()
        siblingTmp.unlink()
        (spec.outputFolder / "11_good1.mp4").write_bytes(b"11111")
        (spec.outputFolder / "12_good2.mp4").write_bytes(b"222222")

    runner = FakeTdlRunner(onDownload=onDownload)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    step = task.steps[0]
    step.groupConcurrency = 2
    step.stallTimeout = 0.04
    step.maxStallRetries = 2
    step.retryBackoff = 0.005
    step.sampleInterval = 0.01

    task.setStatus(TaskStatus.RUNNING)
    with pytest.raises(Exception):
        await task.run([].append, noSpeedLimit)

    assert siblingTmpObserved == [False, True, True, True]
    assert batchRuns[-1] == ([11, 12], 2)
    assert [f.completed for f in task.files] == [False, True, True]


async def test_step_hot_reloads_config_unless_overridden_by_set_options(downloadFolder, config):
    telegramConfig.threads.value = 4
    telegramConfig.poolSize.value = 8
    telegramConfig.groupConcurrency.value = 2
    telegramConfig.useTakeout.value = False

    bundle = mediaBundle([fileMessage(10, "clip.mp4", size=5)])
    runner = FakeTdlRunner({"10_clip.mp4": b"hello"})
    task = buildBundleTask(bundle, downloadFolder, runner=runner)
    task.setOptions({"threads": 6})

    telegramConfig.threads.value = 10
    telegramConfig.poolSize.value = 14
    telegramConfig.groupConcurrency.value = 4
    telegramConfig.useTakeout.value = True

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)

    spec = runner.specs[0]
    assert spec.threads == 6
    assert spec.poolSize == 14
    assert spec.limit == 4
    assert spec.useTakeout is True


async def test_run_download_attempt_ignores_stall_timeout_before_on_started(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    bundle = mediaBundle([fileMessage(10, "clip.mp4", size=5)])

    class QueuedRunner:
        def __init__(self, *, stallAfterStart: bool) -> None:
            self.stallAfterStart = stallAfterStart

        async def download(self, spec: TdlDownloadSpec, onProgress=None, onStarted=None) -> None:
            # 模拟等待 slot 或 _syncWorkerStorage 锁耗时超过 stallTimeout
            await asyncio.sleep(0.06)
            if onStarted is not None:
                onStarted()
            if self.stallAfterStart:
                await asyncio.Event().wait()
            (spec.outputFolder / "10_clip.mp4").write_bytes(b"hello")

    runner = QueuedRunner(stallAfterStart=False)
    task = buildBundleTask(bundle, folder, chatId="c1", runner=runner)
    step = task.steps[0]
    step.stallTimeout = 0.03
    step.maxStallRetries = 0
    step.sampleInterval = 0.01

    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, noSpeedLimit)
    assert task.status == TaskStatus.COMPLETED
    assert (folder / task.name).read_bytes() == b"hello"

    stallingRunner = QueuedRunner(stallAfterStart=True)
    stallingTask = buildBundleTask(bundle, folder, chatId="c1", runner=stallingRunner)
    stallingStep = stallingTask.steps[0]
    stallingStep.stallTimeout = 0.03
    stallingStep.maxStallRetries = 0
    stallingStep.sampleInterval = 0.01

    stallingTask.setStatus(TaskStatus.RUNNING)
    with pytest.raises(StallError):
        await stallingTask.run([].append, noSpeedLimit)

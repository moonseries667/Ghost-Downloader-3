from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from app.format import BYTE_SCALE, toBytes
from app.models.task import Task, TaskError, TaskFile, TaskStatus, TaskStep
from app.platform.filesystem import deletePath, splitStemExt, toSafeFilename
from .config import telegramConfig
from .inbox import InboxBundle
from .parse import (
    ExportedMediaItem,
    MediaBundle,
    buildBundleName,
    buildExportPayload,
    toBundleDisplayName,
    toMessageRange,
)
from .runtime import DOWNLOAD_TEMPLATE, TdlDownloadSpec, TdlProgress, TdlRunner

STAGING_FOLDER = "staging"
EXPORT_FILE = "export.json"
SAMPLE_SUFFIXES = {".json"}
OUTPUT_SUFFIXES = {".tmp", ".part", ".json"}
TEMP_SUFFIXES = {".tmp", ".part"}
SPEED_VALUE_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGT]?i?B)/s", re.IGNORECASE)
MESSAGE_PREFIX_PATTERN = re.compile(r"^(\d+)_(.+)$")
TEXT_MESSAGE_PREFIX_PATTERN = re.compile(r"(?:^|[\s/\\])(\d+)_")


class StallError(TaskError):
    pass


@dataclass
class WatchdogState:
    lastActivityAt: float
    hasStdoutProgress: bool = False
    overallPercent: float = 0.0
    filePercents: dict[int, float] = field(default_factory=dict)
    completedCount: int = 0
    finalDiskBytes: int = 0
    stagingDiskBytes: int = 0
    attemptAdvanced: bool = False


@dataclass
class RetryState:
    skippedIndexes: set[int] = field(default_factory=set)
    processedIndexes: set[int] = field(default_factory=set)
    failedErrors: list[TaskError] = field(default_factory=list)
    isolated: bool = False
    retry: int = 0


@dataclass(kw_only=True)
class TelegramFile(TaskFile):
    messageId: int = 0
    groupedId: str = ""
    rawMessage: dict = field(default_factory=dict)


@dataclass(kw_only=True)
class TelegramStep(TaskStep):
    canPause: ClassVar[bool] = True

    sourceMode: str = "export"
    threads: int = 4
    poolSize: int = 8
    useTakeout: bool = False
    groupConcurrency: int = 2
    stallTimeout: float = 45.0
    maxStallRetries: int = 2
    retryBackoff: float = 2.0
    sampleInterval: float = field(default=0.5, repr=False)
    customOptions: list[str] = field(default_factory=list)
    speedText: str = field(default="", repr=False, init=False)
    _task: TelegramTask = field(repr=False, init=False)

    @property
    def task(self) -> TelegramTask:
        return self._task

    @property
    def outputPath(self) -> str:
        return ""

    def setOptions(self, options: dict) -> None:
        if "sourceMode" in options:
            self.sourceMode = str(options["sourceMode"])
        for key, cast in (
            ("threads", int),
            ("poolSize", int),
            ("groupConcurrency", int),
            ("useTakeout", bool),
        ):
            if key in options:
                setattr(self, key, cast(options[key]))
                if key not in self.customOptions:
                    self.customOptions.append(key)

    def refreshConfigOptions(self) -> None:
        if "threads" not in self.customOptions:
            self.threads = telegramConfig.threads.value
        if "poolSize" not in self.customOptions:
            self.poolSize = telegramConfig.poolSize.value
        if "groupConcurrency" not in self.customOptions:
            self.groupConcurrency = telegramConfig.groupConcurrency.value
        if "useTakeout" not in self.customOptions:
            self.useTakeout = telegramConfig.useTakeout.value

    async def run(
        self,
        reportSpeed: Callable[[int], None],
        waitForSpeedLimit: Callable[[], Awaitable[None]],
    ) -> None:
        task = self.task
        runner = task.runner
        if runner is None:
            raise TaskError("tdl 未就绪")
        self.refreshConfigOptions()
        stagingDir = task.partPath / STAGING_FOLDER
        stagingDir.mkdir(parents=True, exist_ok=True)
        if self.sourceMode != "url" and not any(file.selected for file in task.files):
            raise TaskError("没有可下载的选中文件")

        loop = asyncio.get_running_loop()
        watchdog = WatchdogState(lastActivityAt=loop.time())
        retryState = RetryState()
        sampler = asyncio.create_task(
            sampleStagingLoop(self, stagingDir, reportSpeed, waitForSpeedLimit, watchdog)
        )
        try:
            while True:
                if self.sourceMode == "url":
                    targetFiles: list[TelegramFile] = []
                    spec = self.buildSpec(stagingDir)
                    beforePendingCount = 0
                else:
                    pending = pendingTaskFiles(task.files, retryState)
                    if not pending:
                        break
                    targetFiles = [pending[0]] if retryState.isolated else pending
                    limit = 1 if retryState.isolated else self.groupConcurrency
                    spec = self.buildSpec(stagingDir, targetFiles=targetFiles, limit=limit)
                    beforePendingCount = len(pending)

                selected = [file for file in task.files if file.selected]
                _, beforeFinalBytes = scanStagingFiles(stagingDir, selected)
                try:
                    await runDownloadAttempt(runner, spec, self, targetFiles, watchdog)
                except (StallError, TaskError) as error:
                    backoff = recordAttemptFailure(
                        self, stagingDir, selected, targetFiles,
                        beforeFinalBytes, beforePendingCount, watchdog, retryState, error,
                    )
                    if backoff > 0:
                        await asyncio.sleep(backoff)
                    continue

                scanStagingFiles(stagingDir, selected)
                if self.sourceMode == "url":
                    break
                for file in targetFiles:
                    retryState.processedIndexes.add(file.index)
                retryState.isolated = False
                retryState.retry = 0
                if not pendingTaskFiles(task.files, retryState):
                    break

            hasOutputs = any(
                path.is_file() and path.suffix.lower() not in OUTPUT_SUFFIXES
                for path in stagingDir.rglob("*")
            )
            if hasOutputs or not retryState.failedErrors:
                self.finalizeOutputs(stagingDir)

            if retryState.failedErrors:
                selected = [file for file in task.files if file.selected]
                if len(selected) > 1:
                    doneCount = sum(1 for file in selected if file.completed)
                    raise TaskError(
                        "已完成 {done}/{total} 个文件，{failed} 个文件下载失败",
                        done=doneCount, total=len(selected), failed=len(retryState.failedErrors),
                    )
                raise retryState.failedErrors[0]

            self.progress = 100
        finally:
            sampler.cancel()
            with suppress(asyncio.CancelledError):
                await sampler

    def buildSpec(
        self,
        stagingDir: Path,
        *,
        targetFiles: list[TelegramFile] | None = None,
        limit: int | None = None,
    ) -> TdlDownloadSpec:
        task = self.task
        effectiveLimit = self.groupConcurrency if limit is None else limit
        if self.sourceMode == "url":
            return TdlDownloadSpec(
                outputFolder=stagingDir,
                url=task.url,
                threads=self.threads,
                poolSize=self.poolSize,
                useTakeout=self.useTakeout,
                template=DOWNLOAD_TEMPLATE,
                limit=effectiveLimit,
            )
        if targetFiles is not None:
            files = targetFiles
        else:
            files = [file for file in task.files if file.selected and not file.completed]
            if not files:
                files = [file for file in task.files if file.selected]
        if not files:
            raise TaskError("没有可下载的选中文件")
        exportPath = task.partPath / EXPORT_FILE
        exportPath.parent.mkdir(parents=True, exist_ok=True)
        payload = buildExportPayload(task.chatId, [toExportItem(file) for file in files])
        exportPath.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return TdlDownloadSpec(
            outputFolder=stagingDir,
            exportFile=exportPath,
            threads=self.threads,
            poolSize=self.poolSize,
            useTakeout=self.useTakeout,
            template=DOWNLOAD_TEMPLATE,
            limit=effectiveLimit,
        )

    def finalizeOutputs(self, stagingDir: Path) -> None:
        task = self.task
        outputs = [
            path
            for path in stagingDir.rglob("*")
            if path.is_file() and path.suffix.lower() not in OUTPUT_SUFFIXES
        ]
        if not outputs:
            raise TaskError("tdl 下载完成，但未找到输出文件")
        outputBytes = sum(path.stat().st_size for path in outputs)
        if task.isOutputFolder or len(outputs) > 1:
            self.moveToFolder(outputs)
        else:
            self.moveToFile(outputs[0])
        self.receivedBytes = max(self.receivedBytes, outputBytes)
        deletePath(task.partPath / EXPORT_FILE)
        try:
            stagingDir.rmdir()
        except OSError:
            pass

    def moveToFolder(self, outputs: list[Path]) -> None:
        task = self.task
        targetDir = Path(task.outputPath)
        if targetDir.is_file() and targetDir.stat().st_size == 0:
            targetDir.unlink()
        targetDir.mkdir(parents=True, exist_ok=True)
        pending = [file for file in task.files if not file.completed]
        pending.extend(file for file in task.files if file.completed)
        for output in outputs:
            messageId, strippedName = splitMessagePrefix(output.name)
            file = popMatchedFile(pending, messageId, strippedName, output.name)
            name = Path(file.relativePath).name if file is not None else strippedName
            target = toUniquePath(targetDir, toSafeFilename(name, fallback=output.name))
            moveFile(output, target)
            if file is not None:
                markFileCompleted(file, target)

    def moveToFile(self, output: Path) -> None:
        task = self.task
        target = Path(task.outputPath)
        if task.sourceMode == "url" and target.suffix == "" and output.suffix != "":
            # URL 降级任务默认无扩展名，转为同名文件夹落盘以保留真实文件名且兼容 TaskStore 监听
            if target.is_file() and target.stat().st_size == 0:
                target.unlink()
            target.mkdir(parents=True, exist_ok=True)
            _, strippedName = splitMessagePrefix(output.name)
            destination = toUniquePath(target, toSafeFilename(strippedName, fallback=output.name))
            moveFile(output, destination)
            if len(task.files) == 1:
                markFileCompleted(task.files[0], destination)
            return
        if target.is_dir():
            if any(target.iterdir()):
                raise TaskError("输出路径已存在同名文件夹：{path}", path=target)
            target.rmdir()
        elif target.is_file() and target.stat().st_size == 0:
            target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        moveFile(output, target)
        if len(task.files) == 1:
            markFileCompleted(task.files[0], target)


def pendingTaskFiles(files: list[TelegramFile], state: RetryState) -> list[TelegramFile]:
    return [
        file for file in files
        if file.selected
        and not file.completed
        and file.index not in state.skippedIndexes
        and file.index not in state.processedIndexes
    ]


def updateProgressFromLine(
    step: TelegramStep,
    targetFiles: list[TelegramFile],
    progress: TdlProgress,
    state: WatchdogState,
    now: float,
) -> None:
    task = step.task
    selected = [file for file in task.files if file.selected]
    totalSize = sum(file.size for file in selected)
    percent = min(100.0, max(0.0, progress.percent))
    matched = matchProgressFile(progress.text, selected)
    if matched is None and len(selected) > 1 and len(targetFiles) == 1:
        matched = targetFiles[0]

    state.hasStdoutProgress = True
    percentAdvanced = False

    if matched is not None:
        if percent > state.filePercents.get(matched.index, 0.0):
            state.filePercents[matched.index] = percent
            percentAdvanced = True
        if matched.size > 0:
            matched.downloadedBytes = max(
                matched.downloadedBytes,
                int(matched.size * percent / 100),
            )
        if percent >= 100.0:
            matched.completed = True
            if matched.size > 0:
                matched.downloadedBytes = max(matched.downloadedBytes, matched.size)
        sumDownloaded = sum(file.downloadedBytes for file in selected)
        step.receivedBytes = max(step.receivedBytes, sumDownloaded)
        if totalSize > 0:
            step.progress = min(100.0, max(step.progress, sumDownloaded / totalSize * 100))
        elif selected:
            doneCount = sum(1 for file in selected if file.completed)
            step.progress = min(100.0, max(step.progress, doneCount / len(selected) * 100))
    elif len(selected) <= 1:
        if percent > state.overallPercent:
            state.overallPercent = percent
            percentAdvanced = True
        if len(selected) == 1:
            target = selected[0]
            if percent > state.filePercents.get(target.index, 0.0):
                state.filePercents[target.index] = percent
                percentAdvanced = True
            if target.size > 0:
                target.downloadedBytes = max(
                    target.downloadedBytes,
                    int(target.size * percent / 100),
                )
            if percent >= 100.0:
                target.completed = True
                if target.size > 0:
                    target.downloadedBytes = max(target.downloadedBytes, target.size)
        step.progress = max(step.progress, percent)
        if task.fileSize > 0:
            step.receivedBytes = max(step.receivedBytes, int(task.fileSize * step.progress / 100))
    elif percent > state.overallPercent:
        state.overallPercent = percent
        percentAdvanced = True

    completedCount = sum(1 for file in selected if file.completed)
    completedAdvanced = completedCount > state.completedCount
    if completedAdvanced:
        state.completedCount = completedCount

    if percentAdvanced or completedAdvanced:
        state.lastActivityAt = now
        state.attemptAdvanced = True
    step.speed = parseSpeed(progress.speed)
    step.speedText = progress.speed


async def runDownloadAttempt(
    runner: TdlRunner,
    spec: TdlDownloadSpec,
    step: TelegramStep,
    targetFiles: list[TelegramFile],
    state: WatchdogState,
) -> None:
    loop = asyncio.get_running_loop()
    state.lastActivityAt = loop.time()
    state.hasStdoutProgress = False
    state.attemptAdvanced = False
    started = False

    def markStarted() -> None:
        nonlocal started
        started = True
        state.lastActivityAt = loop.time()

    downloadTask = asyncio.create_task(
        runner.download(
            spec,
            onProgress=lambda progress: updateProgressFromLine(
                step, targetFiles, progress, state, loop.time(),
            ),
            onStarted=markStarted,
        )
    )
    checkInterval = min(0.2, max(0.01, step.stallTimeout / 4)) if step.stallTimeout > 0 else 0.2
    try:
        while not downloadTask.done():
            await asyncio.wait({downloadTask}, timeout=checkInterval)
            if (
                not downloadTask.done()
                and started
                and step.stallTimeout > 0
                and (loop.time() - state.lastActivityAt) >= step.stallTimeout
            ):
                downloadTask.cancel()
                with suppress(asyncio.CancelledError):
                    await downloadTask
                raise StallError("下载停滞超时（0 速无进度）")
        await downloadTask
    except asyncio.CancelledError:
        if not downloadTask.done():
            downloadTask.cancel()
            with suppress(asyncio.CancelledError):
                await downloadTask
        raise


async def sampleStagingLoop(
    step: TelegramStep,
    stagingDir: Path,
    reportSpeed: Callable[[int], None],
    waitForSpeedLimit: Callable[[], Awaitable[None]],
    state: WatchdogState,
) -> None:
    loop = asyncio.get_running_loop()
    selectedFiles = [file for file in step.task.files if file.selected]
    lastTotal, lastFinal = scanStagingFiles(stagingDir, selectedFiles)
    state.stagingDiskBytes = max(state.stagingDiskBytes, lastTotal)
    state.finalDiskBytes = max(state.finalDiskBytes, lastFinal)
    state.completedCount = max(
        state.completedCount,
        sum(1 for file in selectedFiles if file.completed),
    )
    interval = (
        min(step.sampleInterval, max(0.01, step.stallTimeout / 4))
        if step.stallTimeout > 0
        else step.sampleInterval
    )
    while True:
        await asyncio.sleep(interval)
        selectedFiles = [file for file in step.task.files if file.selected]
        totalSize = sum(file.size for file in selectedFiles)
        total, finalTotal = scanStagingFiles(stagingDir, selectedFiles)
        stagingDelta = max(0, total - lastTotal)
        finalDelta = max(0, finalTotal - lastFinal)
        lastTotal = total
        lastFinal = finalTotal

        completedCount = sum(1 for file in selectedFiles if file.completed)
        if finalTotal > state.finalDiskBytes:
            state.finalDiskBytes = finalTotal
            state.lastActivityAt = loop.time()
            state.attemptAdvanced = True
        if completedCount > state.completedCount:
            state.completedCount = completedCount
            state.lastActivityAt = loop.time()
            state.attemptAdvanced = True
        if not state.hasStdoutProgress and total > state.stagingDiskBytes:
            state.stagingDiskBytes = total
            state.lastActivityAt = loop.time()

        if not state.hasStdoutProgress and stagingDelta > 0:
            reportSpeed(stagingDelta)
        elif finalDelta > 0:
            reportSpeed(finalDelta)

        sumDownloaded = sum(file.downloadedBytes for file in selectedFiles) if selectedFiles else 0
        received = max(step.receivedBytes, finalTotal, sumDownloaded)
        step.receivedBytes = received
        if totalSize > 0:
            step.progress = max(step.progress, min(99.0, received / totalSize * 100))
        elif selectedFiles:
            step.progress = max(step.progress, min(99.0, completedCount / len(selectedFiles) * 100))
        elif step.task.fileSize > 0:
            step.progress = max(step.progress, min(99.0, received / step.task.fileSize * 100))
        await waitForSpeedLimit()


def recordAttemptFailure(
    step: TelegramStep,
    stagingDir: Path,
    selected: list[TelegramFile],
    targetFiles: list[TelegramFile],
    beforeFinalBytes: int,
    beforePendingCount: int,
    watchdog: WatchdogState,
    retryState: RetryState,
    error: TaskError,
) -> float:
    task = step.task
    _, afterFinalBytes = scanStagingFiles(stagingDir, selected)
    afterPendingCount = len(pendingTaskFiles(task.files, retryState)) if step.sourceMode != "url" else 0
    hasProgress = (
        watchdog.attemptAdvanced
        or afterFinalBytes > beforeFinalBytes
        or afterPendingCount < beforePendingCount
    )
    if hasProgress:
        retryState.retry = 0
        return 0.0

    retryState.retry += 1
    if retryState.retry <= step.maxStallRetries:
        stillRemaining = pendingTaskFiles(task.files, retryState) if step.sourceMode != "url" else []
        if retryState.retry >= 2 and (step.sourceMode == "url" or retryState.isolated or len(stillRemaining) == 1):
            cleanTargets = targetFiles if (retryState.isolated or step.sourceMode == "url") else stillRemaining
            cleanTempFiles(stagingDir, cleanTargets)
        return max(0.0, step.retryBackoff)

    if step.sourceMode == "url":
        raise error
    stillRemaining = pendingTaskFiles(task.files, retryState)
    if not retryState.isolated and len(stillRemaining) > 1:
        retryState.isolated = True
        retryState.retry = 0
        return 0.0

    failedFile = (stillRemaining or targetFiles)[0]
    retryState.skippedIndexes.add(failedFile.index)
    retryState.failedErrors.append(error)
    retryState.isolated = False
    retryState.retry = 0
    return 0.0

@dataclass(kw_only=True, eq=False)
class TelegramTask(Task):
    packId: str = "telegram"
    canEdit: ClassVar[bool] = True
    fileType: ClassVar[type[TaskFile]] = TelegramFile

    chatId: str = ""
    groupedId: str = ""
    bundleKey: str = ""
    sourceMode: str = "export"
    messageTitle: str = ""
    messageRange: str = ""
    files: list[TelegramFile] = field(default_factory=list)
    runner: TdlRunner | None = field(default=None, init=False, repr=False)

    @property
    def concurrencyGroup(self) -> str:
        return "telegram"

    @property
    def concurrencyLimit(self) -> int:
        return telegramConfig.maxConcurrentTasks.value

    def isStepSelected(self, step: TaskStep, selectedIndexes: set[int]) -> bool:
        if self.files and step.fileIndex is None:
            return bool(selectedIndexes)
        return super().isStepSelected(step, selectedIndexes)

    def setSelection(self, selectedIndexes: Iterable[int]) -> None:
        super().setSelection(selectedIndexes)
        if not self.files:
            return
        hasPending = any(file.selected and not file.completed for file in self.files)
        if hasPending:
            for step in self.steps:
                if step.status == TaskStatus.COMPLETED:
                    step.status = TaskStatus.WAITING
                    step.error = None
        elif self.selectedIndexes:
            for step in self.steps:
                if step.status in (TaskStatus.FAILED, TaskStatus.WAITING, TaskStatus.PAUSED):
                    step.status = TaskStatus.COMPLETED
                    step.progress = 100
                    step.error = None
        self.updateStatus()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.steps:
            self.addStep(TelegramStep(
                stepIndex=0,
                sourceMode=self.sourceMode,
                threads=telegramConfig.threads.value,
                poolSize=telegramConfig.poolSize.value,
                useTakeout=telegramConfig.useTakeout.value,
                groupConcurrency=telegramConfig.groupConcurrency.value,
            ))

    def setOptions(self, options: dict) -> None:
        if "sourceMode" in options:
            self.sourceMode = str(options["sourceMode"])
        super().setOptions(options)
        for step in self.steps:
            if isinstance(step, TelegramStep):
                step.sourceMode = self.sourceMode

    def reset(self) -> TaskStatus:
        for file in self.files:
            file.completed = False
            file.downloadedBytes = 0
        return super().reset()

    def deleteFiles(self) -> None:
        super().deleteFiles()
        deletePath(self.partPath / STAGING_FOLDER)
        deletePath(self.partPath / EXPORT_FILE)
        deletePath(self.partPath)

    async def run(
        self,
        reportSpeed: Callable[[int], None],
        waitForSpeedLimit: Callable[[], Awaitable[None]],
    ) -> None:
        if self.runner is None:
            # 恢复的任务没有 pack 注入的 runner，复用全局单例以共用同一把 BoltDB 锁
            from .runtime import tdlRunner
            self.runner = tdlRunner
        await super().run(reportSpeed, waitForSpeedLimit)


def buildBundleTask(
    bundle: MediaBundle | InboxBundle,
    outputFolder: Path,
    *,
    chatId: str = "",
    url: str = "",
    runner: TdlRunner | None = None,
    messageIds: Iterable[int] | None = None,
) -> TelegramTask:
    media = toMediaBundle(bundle, messageIds=messageIds)
    files: list[TelegramFile] = []
    for item in media.items:
        files.append(TelegramFile(
            index=len(files),
            relativePath=toSafeFilename(item.fileName, fallback=str(item.messageId)),
            size=item.size,
            messageId=item.messageId,
            groupedId=item.groupedId,
            rawMessage=dict(item.rawMessage),
        ))
    fileNames = [item.fileName for item in media.items]
    task = TelegramTask(
        name=buildBundleName(media),
        url=url,
        outputFolder=Path(outputFolder),
        chatId=media.chatId or chatId,
        groupedId=media.groupedId,
        bundleKey=media.bundleKey,
        sourceMode="url" if url and not media.items else "export",
        messageTitle=toBundleDisplayName(media.caption, fileNames, media.firstMessageId),
        messageRange=toMessageRange(media.firstMessageId, media.lastMessageId),
        files=files,
        fileSize=sum(file.size for file in files) or media.totalSize,
    )
    task.runner = runner
    return task


def toMediaBundle(
    bundle: MediaBundle | InboxBundle,
    messageIds: Iterable[int] | None = None,
) -> MediaBundle:
    selectedSet = set(messageIds) if messageIds is not None else None
    if isinstance(bundle, MediaBundle):
        if selectedSet is None:
            return bundle
        items = tuple(item for item in bundle.items if item.messageId in selectedSet)
        return MediaBundle(
            bundleKey=bundle.bundleKey,
            chatId=bundle.chatId,
            groupedId=bundle.groupedId,
            firstMessageId=items[0].messageId if items else bundle.firstMessageId,
            lastMessageId=items[-1].messageId if items else bundle.lastMessageId,
            date=bundle.date,
            caption=bundle.caption,
            items=items,
            totalSize=sum(item.size for item in items),
        )
    items = []
    for file in bundle.files:
        if selectedSet is not None and file.messageId not in selectedSet:
            continue
        items.append(ExportedMediaItem(
            messageId=file.messageId,
            fileName=file.fileName,
            size=file.size,
            groupedId=bundle.groupedId,
            date=bundle.date,
            text=bundle.caption,
            rawMessage=dict(file.rawMessage),
        ))
    totalSize = sum(item.size for item in items) if selectedSet is not None else (
        sum(item.size for item in items) or bundle.totalSize
    )
    return MediaBundle(
        bundleKey=bundle.bundleKey,
        chatId=bundle.chatId,
        groupedId=bundle.groupedId,
        firstMessageId=items[0].messageId if items else bundle.firstMessageId,
        lastMessageId=items[-1].messageId if items else bundle.lastMessageId,
        date=bundle.date,
        caption=bundle.caption,
        items=tuple(items),
        totalSize=totalSize,
    )


def splitMessagePrefix(name: str) -> tuple[int | None, str]:
    match = MESSAGE_PREFIX_PATTERN.match(name)
    if match is None:
        return None, name
    return int(match.group(1)), match.group(2)


def popMatchedFile(
    pending: list[TelegramFile],
    messageId: int | None,
    strippedName: str,
    rawName: str,
) -> TelegramFile | None:
    matched = matchFile(pending, messageId, strippedName, rawName)
    if matched is not None:
        pending.remove(matched)
    return matched


def toExportItem(file: TelegramFile) -> ExportedMediaItem:
    return ExportedMediaItem(
        messageId=file.messageId,
        fileName=file.relativePath,
        size=file.size,
        groupedId=file.groupedId,
        date=0,
        text="",
        rawMessage=dict(file.rawMessage),
    )


def markFileCompleted(file: TelegramFile, target: Path) -> None:
    size = target.stat().st_size
    file.completed = True
    file.downloadedBytes = size
    if file.size <= 0:
        file.size = size


def toUniquePath(folder: Path, name: str) -> Path:
    target = folder / name
    if not target.exists():
        return target
    stem, suffix = splitStemExt(name)
    index = 2
    while True:
        candidate = folder / toSafeFilename(f"{stem} ({index}){suffix}", fallback=name)
        if not candidate.exists():
            return candidate
        index += 1


def matchFile(
    files: list[TelegramFile],
    messageId: int | None,
    strippedName: str,
    rawName: str,
) -> TelegramFile | None:
    if messageId is not None:
        for file in files:
            if file.messageId == messageId:
                return file
    for candidate in (strippedName.casefold(), rawName.casefold()):
        for file in files:
            if Path(file.relativePath).name.casefold() == candidate:
                return file
    return None


def matchProgressFile(text: str, files: list[TelegramFile]) -> TelegramFile | None:
    if not text or len(files) <= 1:
        return None
    match = TEXT_MESSAGE_PREFIX_PATTERN.search(text)
    if match is not None:
        messageId = int(match.group(1))
        for file in files:
            if file.messageId == messageId:
                return file
    lowered = text.casefold()
    byName = sorted(files, key=lambda file: len(Path(file.relativePath).name), reverse=True)
    for file in byName:
        name = Path(file.relativePath).name.casefold()
        if name and name in lowered:
            return file
    return None


def scanStagingFiles(folder: Path, files: list[TelegramFile]) -> tuple[int, int]:
    total = 0
    finalTotal = 0
    finalFileBytes: dict[int, int] = {}
    hasTemp: dict[int, bool] = {}
    for path in folder.rglob("*"):
        if not path.is_file() or path.suffix.lower() in SAMPLE_SUFFIXES:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            # tdl 续传时可能在扫描间隙重命名或删除临时文件
            continue
        total += size
        isTemp = path.suffix.lower() in TEMP_SUFFIXES
        if not isTemp:
            finalTotal += size
        if not files:
            continue
        baseName = path.stem if isTemp else path.name
        messageId, strippedName = splitMessagePrefix(baseName)
        file = matchFile(files, messageId, strippedName, baseName)
        if file is None:
            continue
        hasTemp[file.index] = hasTemp.get(file.index, False) or isTemp
        if not isTemp:
            finalFileBytes[file.index] = finalFileBytes.get(file.index, 0) + size
    for file in files:
        bytesOnDisk = finalFileBytes.get(file.index, 0)
        if bytesOnDisk <= 0:
            continue
        file.downloadedBytes = max(file.downloadedBytes, bytesOnDisk)
        if not hasTemp.get(file.index, False) and (file.size <= 0 or bytesOnDisk >= file.size):
            file.completed = True
    return total, finalTotal


def syncStagingFiles(folder: Path, files: list[TelegramFile]) -> int:
    total, _ = scanStagingFiles(folder, files)
    return total


def cleanTempFiles(stagingDir: Path, targetFiles: list[TelegramFile]) -> None:
    for path in list(stagingDir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in TEMP_SUFFIXES:
            continue
        if not targetFiles:
            deletePath(path)
            continue
        baseName = path.stem
        messageId, strippedName = splitMessagePrefix(baseName)
        if matchFile(targetFiles, messageId, strippedName, baseName) is not None:
            deletePath(path)


def moveFile(source: Path, target: Path) -> None:
    try:
        os.replace(source, target)
    except OSError:
        shutil.move(str(source), str(target))


def parseSpeed(text: str) -> int:
    match = SPEED_VALUE_PATTERN.search(text or "")
    if match is None:
        return 0
    unit = match.group(2).upper().replace("I", "")
    if unit not in BYTE_SCALE:
        return 0
    return toBytes(match.group(1), unit)

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, time
from typing import Any, ClassVar

from loguru import logger

from app.models.task import Task, TaskError, TaskFile, TaskStatus, TaskStep, toTaskError
from app.platform.filesystem import deletePath
from http_pack.task import HttpTaskStep
from .client import (
    DOWNLOAD_URL_BATCH_SIZE, NON_RETRYABLE_SAVE_KINDS, QUARK_PC_UA,
    DownloadLink, DriveEntry, QuarkClient, ShareEntry, readConfigCookie, toShareTempFolderName,
)
from .config import quarkConfig
from .transfer import LINK_RETRY_LIMIT, LINK_TTL, buildDownloadClient, runStepTransfer

PAN_REFERER = "https://pan.quark.cn/"
PAN_ORIGIN = "https://pan.quark.cn"


def toPathParts(relativePath: str) -> list[str]:
    return [part for part in str(relativePath or "").replace("\\", "/").split("/") if part]


def commonFolderPrefix(paths: list[str], *, maxDepth: int | None = None) -> list[str]:
    if not paths or (maxDepth is not None and maxDepth <= 0):
        return []
    foldersList = [toPathParts(path)[:-1] for path in paths]
    limit = min(len(folders) for folders in foldersList)
    if maxDepth is not None:
        limit = min(limit, maxDepth)
    prefix: list[str] = []
    for index in range(limit):
        segment = foldersList[0][index]
        if all(folders[index] == segment for folders in foldersList[1:]):
            prefix.append(segment)
        else:
            break
    return prefix


def stripPathPrefix(relativePath: str, depth: int) -> str:
    parts = toPathParts(relativePath)
    if depth <= 0:
        return "/".join(parts)
    if depth >= len(parts):
        return parts[-1] if parts else ""
    return "/".join(parts[depth:])


@dataclass(kw_only=True)
class QuarkFile(TaskFile):
    fid: str = ""
    pdirFid: str = "0"
    shareFidToken: str = ""
    savedFid: str = ""


def shareEntryFromFile(file: QuarkFile) -> ShareEntry:
    return ShareEntry(
        fid=file.fid,
        name=Path(file.relativePath).name,
        size=file.size,
        isDir=False,
        shareFidToken=file.shareFidToken,
        relativePath=file.relativePath,
        pdirFid=file.pdirFid or "0",
    )


def buildDriveTask(
    entries: list[DriveEntry] | list[tuple[DriveEntry, str]], outputFolder: Path, name: str = "",
) -> QuarkTask:
    files: list[QuarkFile] = []
    for item in entries:
        entry, relativePath = item if isinstance(item, tuple) else (item, item.name)
        if entry.isDir:
            continue
        files.append(QuarkFile(
            index=len(files),
            relativePath=relativePath,
            size=int(entry.size or 0),
            fid=str(entry.fid),
        ))
    if not files:
        raise TaskError("没有可下载的文件")
    taskName = Path(files[0].relativePath).name if len(files) == 1 else (name or "我的网盘")
    return QuarkTask(
        name=taskName,
        url="https://pan.quark.cn/list",
        outputFolder=outputFolder,
        fileSize=sum(item.size for item in files),
        sourceKind="drive",
        files=files,
    )


@dataclass(kw_only=True)
class QuarkStep(HttpTaskStep):
    _task: QuarkTask = field(repr=False, init=False)
    _linkVersion: int = field(default=0, init=False, repr=False)
    _consecutiveLinkFailures: int = field(default=0, init=False, repr=False)
    _linkLock: asyncio.Lock | None = field(default=None, init=False, repr=False)

    def linkLock(self) -> asyncio.Lock:
        if self._linkLock is None:
            self._linkLock = asyncio.Lock()
        return self._linkLock

    @property
    def task(self) -> QuarkTask:
        return self._task

    @property
    def outputPath(self) -> str:
        return str(self.task.toFilePath(self.fileIndex))

    @property
    def file(self) -> QuarkFile:
        for item in self.task.files:
            if item.index == self.fileIndex:
                return item
        raise TaskError("找不到对应的文件")

    def targetFid(self) -> str:
        if self.task.sourceKind == "drive":
            return self.file.fid
        return self.file.savedFid

    async def refreshLink(self, force: bool = False) -> None:
        fid = self.targetFid()
        if not fid:
            raise TaskError("文件尚未转存，无法获取下载链接")
        client = self.task.client or QuarkClient()
        link = await self.task.fetchDownloadLink(client, fid, force=force)
        self.url = link.url
        self.subworkerCount = quarkConfig.subworkerCount.value
        self.userAgent = QUARK_PC_UA
        headers = {"referer": PAN_REFERER, "origin": PAN_ORIGIN}
        cookie = client.currentCookie()
        if cookie:
            headers["cookie"] = cookie
        self.headers = headers
        self._linkVersion += 1

    async def run(
        self,
        reportSpeed: Callable[[int], None],
        waitForSpeedLimit: Callable[[], Awaitable[None]],
    ) -> None:
        downloadClient = self.task._downloadClient if hasattr(self, "_task") else None
        connectionSemaphore = self.task._connectionSemaphore if hasattr(self, "_task") else None
        try:
            await runStepTransfer(
                self,
                reportSpeed,
                waitForSpeedLimit,
                downloadClient=downloadClient,
                connectionSemaphore=connectionSemaphore,
            )
        finally:
            self.headers.pop("cookie", None)
            self.headers.pop("Cookie", None)

    @classmethod
    def fromFile(cls, file: TaskFile, task: Task) -> QuarkStep:
        quarkFile: QuarkFile = file  # type: ignore[assignment]
        return cls(
            stepIndex=file.index + 1,
            url="",
            fileSize=quarkFile.size,
            subworkerCount=quarkConfig.subworkerCount.value,
            canUseRangeRequests=quarkFile.size > 0,
            fileIndex=file.index,
        )


@dataclass(kw_only=True, eq=False)
class QuarkTask(Task):
    packId: str = "quark"
    canEdit = True
    fileType = QuarkFile
    activeTempFolderNames: ClassVar[set[str]] = set()
    _activeTempFolderCounts: ClassVar[dict[str, int]] = {}
    sourceKind: str = "share"
    pwdId: str = ""
    passcode: str = ""
    stoken: str = ""
    tempFolderFid: str = ""
    files: list[QuarkFile] = field(default_factory=list)
    client: QuarkClient | None = field(default=None, init=False, repr=False)
    _downloadClient: Any = field(default=None, init=False, repr=False)
    _connectionSemaphore: asyncio.Semaphore | None = field(default=None, init=False, repr=False)
    _downloadLinks: dict[str, tuple[DownloadLink, float]] = field(default_factory=dict, init=False, repr=False)
    _linkCacheLock: asyncio.Lock | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.files:
            existing = {step.fileIndex for step in self.steps}
            for file in self.files:
                if file.index not in existing:
                    self.addStep(QuarkStep.fromFile(file, self))

    @classmethod
    def acquireTempFolder(cls, name: str) -> None:
        if not name:
            return
        cls._activeTempFolderCounts[name] = cls._activeTempFolderCounts.get(name, 0) + 1
        cls.activeTempFolderNames.add(name)

    @classmethod
    def releaseTempFolder(cls, name: str) -> None:
        if not name:
            return
        count = cls._activeTempFolderCounts.get(name, 0) - 1
        if count > 0:
            cls._activeTempFolderCounts[name] = count
        else:
            cls._activeTempFolderCounts.pop(name, None)
            cls.activeTempFolderNames.discard(name)

    @property
    def tempFolderName(self) -> str:
        return toShareTempFolderName(self.pwdId, self.taskId)

    def reset(self) -> TaskStatus:
        self._downloadLinks.clear()
        if self.sourceKind == "share":
            self.tempFolderFid = ""
            for file in self.files:
                file.savedFid = ""
        return super().reset()

    def linkCacheLock(self) -> asyncio.Lock:
        if self._linkCacheLock is None:
            self._linkCacheLock = asyncio.Lock()
        return self._linkCacheLock

    def cachedLink(self, fid: str, now: float | None = None) -> DownloadLink | None:
        entry = self._downloadLinks.get(fid)
        if entry is None:
            return None
        current = monotonic() if now is None else now
        if current - entry[1] >= LINK_TTL:
            return None
        return entry[0]

    def pendingTargetFids(self) -> list[str]:
        fids: list[str] = []
        for step in self.pendingSteps():
            if isinstance(step, QuarkStep) and step.fileSize > 0:
                fid = step.targetFid()
                if fid:
                    fids.append(fid)
        return fids

    async def prefetchDownloadLinks(self, client: QuarkClient, fids: list[str]) -> None:
        now = monotonic()
        missing = [
            fid for fid in dict.fromkeys(fids)
            if fid and self.cachedLink(fid, now) is None
        ][:DOWNLOAD_URL_BATCH_SIZE]
        if not missing:
            return
        async with self.linkCacheLock():
            now = monotonic()
            missing = [
                fid for fid in dict.fromkeys(fids)
                if fid and self.cachedLink(fid, now) is None
            ][:DOWNLOAD_URL_BATCH_SIZE]
            if not missing:
                return
            links = await client.fetchDownloadUrls(missing)
            fetchedAt = monotonic()
            for fetchedFid, link in links.items():
                self._downloadLinks[fetchedFid] = (link, fetchedAt)

    async def fetchDownloadLink(
        self, client: QuarkClient, fid: str, *, force: bool = False,
    ) -> DownloadLink:
        if not force:
            cached = self.cachedLink(fid)
            if cached is not None:
                return cached
        async with self.linkCacheLock():
            if not force:
                cached = self.cachedLink(fid)
                if cached is not None:
                    return cached
            now = monotonic()
            batch = [fid]
            for candidate in self.pendingTargetFids():
                if candidate != fid and self.cachedLink(candidate, now) is None:
                    batch.append(candidate)
                    if len(batch) >= DOWNLOAD_URL_BATCH_SIZE:
                        break
            links = await client.fetchDownloadUrls(batch[:DOWNLOAD_URL_BATCH_SIZE])
            fetchedAt = monotonic()
            for fetchedFid, link in links.items():
                self._downloadLinks[fetchedFid] = (link, fetchedAt)
            link = links.get(fid)
            if link is None:
                raise TaskError("未能获取下载链接")
            return link

    def compactSelection(self, *, preserveName: bool = False) -> bool:
        selected = [file for file in self.files if file.selected]
        if not selected or len(selected) == len(self.files):
            return False
        if len(selected) == 1:
            only = selected[0]
            parts = toPathParts(only.relativePath)
            if parts:
                only.relativePath = parts[-1]
            self.files = [only]
            self.steps = [step for step in self.steps if step.fileIndex == only.index]
            if not preserveName:
                self.setName(only.relativePath)
            self.fileSize = only.size
            self.updateStatus()
            return True
        prefix = commonFolderPrefix([file.relativePath for file in selected])
        if not prefix:
            return False
        depth = len(prefix)
        for file in selected:
            file.relativePath = stripPathPrefix(file.relativePath, depth)
        keptIndexes = {file.index for file in selected}
        self.files = selected
        self.steps = [step for step in self.steps if step.fileIndex in keptIndexes]
        if not preserveName:
            self.setName(prefix[-1])
        self.fileSize = sum(file.size for file in selected)
        self.updateStatus()
        return True

    async def _runStepQueue(
        self,
        queue: deque[TaskStep],
        reportSpeed: Callable[[int], None],
        waitForSpeedLimit: Callable[[], Awaitable[None]],
    ) -> None:
        while queue:
            if self.status != TaskStatus.RUNNING:
                return
            step = queue.popleft()
            try:
                if step.outputPath:
                    Path(step.outputPath).parent.mkdir(parents=True, exist_ok=True)
                await step.run(reportSpeed, waitForSpeedLimit)
                step.setStatus(TaskStatus.COMPLETED)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                step.setError(toTaskError(error))
                raise
            finally:
                step.speed = 0

    async def run(
        self,
        reportSpeed: Callable[[int], None],
        waitForSpeedLimit: Callable[[], Awaitable[None]],
    ) -> None:
        createdClient = self.client is None
        if createdClient:
            # 恢复的历史任务没有 pack 注入的 client，本次运行内复用同一实例以合并响应 Set-Cookie
            self.client = QuarkClient()
        client = self.client
        isShare = self.sourceKind == "share"
        tempFolderName = self.tempFolderName if isShare else ""
        if isShare:
            self.acquireTempFolder(tempFolderName)
        downloadClient: Any = None
        try:
            if isShare:
                try:
                    await self.savePending(client)
                except asyncio.CancelledError:
                    self.setStatus(TaskStatus.PAUSED)
                    raise
                except Exception as error:
                    step = next((
                        item for item in self.steps
                        if self.isStepSelected(item, self.selectedIndexes)
                        and item.status != TaskStatus.COMPLETED
                    ), None)
                    if step is not None:
                        step.setError(toTaskError(error))
                    raise

            steps = list(self.pendingSteps())
            if steps:
                totalConnections = max(1, int(quarkConfig.subworkerCount.value))
                maxConcurrentFiles = max(1, int(quarkConfig.concurrentFiles.value))
                downloadClient = buildDownloadClient(totalConnections)
                self._downloadClient = downloadClient
                self._connectionSemaphore = asyncio.Semaphore(totalConnections)

                prefetchFids = [
                    step.targetFid()
                    for step in steps
                    if isinstance(step, QuarkStep) and step.fileSize > 0 and step.targetFid()
                ]
                if prefetchFids:
                    try:
                        await self.prefetchDownloadLinks(client, prefetchFids[:DOWNLOAD_URL_BATCH_SIZE])
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        steps[0].setError(toTaskError(error))
                        raise

                queue = deque(steps)
                workerCount = min(maxConcurrentFiles, len(steps), totalConnections)
                try:
                    async with asyncio.TaskGroup() as tg:
                        for _ in range(workerCount):
                            tg.create_task(self._runStepQueue(queue, reportSpeed, waitForSpeedLimit))
                except ExceptionGroup as eg:
                    taskError = next((e for e in eg.exceptions if isinstance(e, TaskError)), None)
                    cause = taskError if taskError is not None else eg.exceptions[0]
                    logger.opt(exception=cause).error("{} failed", self.name)
                    raise cause from eg

            if self.status == TaskStatus.COMPLETED:
                deletePath(self.partPath)
            await self.cleanTemp(client)
        except asyncio.CancelledError:
            for step in self.steps:
                if self.isStepSelected(step, self.selectedIndexes) and step.status == TaskStatus.RUNNING:
                    step.setStatus(TaskStatus.PAUSED)
                else:
                    step.speed = 0
            logger.info("{} stopped", self.name)
            raise
        finally:
            self._downloadClient = None
            self._connectionSemaphore = None
            if downloadClient is not None:
                downloadClient.close()
            if createdClient:
                client.close()
            if isShare:
                self.releaseTempFolder(tempFolderName)

    async def savePending(self, client: QuarkClient) -> None:
        pending = [file for file in self.files if file.selected and not file.completed and not file.savedFid]
        if not pending:
            return
        if not readConfigCookie():
            raise TaskError("请先在设置中登录夸克账号", kind="auth")
        hadTempFolder = bool(self.tempFolderFid)
        byFid = {file.fid: file for file in pending}

        def onFolderReady(folderFid: str) -> None:
            self.tempFolderFid = folderFid

        def onBatchSaved(mapped: dict[str, str]) -> None:
            for sourceFid, savedFid in mapped.items():
                file = byFid.get(sourceFid)
                if file is not None and savedFid:
                    file.savedFid = savedFid

        async def runSave() -> None:
            remaining = [file for file in pending if not file.savedFid]
            if not remaining:
                return
            result = await client.saveShareFiles(
                self.pwdId,
                self.stoken,
                [shareEntryFromFile(file) for file in remaining],
                self.tempFolderName,
                folderFid=self.tempFolderFid,
                onFolderReady=onFolderReady,
                onBatchSaved=onBatchSaved,
                usedFids={file.savedFid for file in self.files if file.savedFid},
                reuseExisting=True,
            )
            self.tempFolderFid = result.folderFid
            for file in remaining:
                savedFid = result.savedFidBySource.get(file.fid, "")
                if not savedFid:
                    raise TaskError("转存完成，但未能对应文件 {name}", name=file.relativePath)
                file.savedFid = savedFid

        try:
            try:
                await runSave()
            except TaskError as error:
                if error.params.get("kind") in NON_RETRYABLE_SAVE_KINDS:
                    raise
                await self.refreshShare(client)
                await runSave()
        except Exception:
            if not hadTempFolder and self.tempFolderFid and not any(file.savedFid for file in self.files):
                await self._cleanEmptyTemp(client)
            raise

    async def _cleanEmptyTemp(self, client: QuarkClient) -> None:
        folderFid = self.tempFolderFid
        self.tempFolderFid = ""
        if not folderFid or self._activeTempFolderCounts.get(self.tempFolderName, 0) > 1:
            return
        mode = str(quarkConfig.tempCleanMode.value or "purge")
        try:
            if await client.fetchDriveFiles(folderFid):
                return
            await client.cleanRemoteTemp([folderFid], mode)
        except Exception as error:
            logger.warning("清理空夸克临时目录失败 {}", type(error).__name__)

    async def refreshShare(self, client: QuarkClient) -> None:
        tree = await client.fetchShareTree(self.pwdId, self.passcode)
        self.stoken = tree.stoken
        byFid = {entry.fid: entry for entry in tree.files}
        for file in self.files:
            entry = byFid.get(file.fid)
            if entry is not None:
                file.shareFidToken = entry.shareFidToken

    async def cleanTemp(self, client: QuarkClient) -> None:
        if self.status != TaskStatus.COMPLETED or self.sourceKind != "share":
            return
        mode = str(quarkConfig.tempCleanMode.value or "purge")
        if mode == "keep":
            return
        retentionHours = int(quarkConfig.tempRetentionHours.value)
        if retentionHours <= 0:
            if not self.tempFolderFid or self._activeTempFolderCounts.get(self.tempFolderName, 0) > 1:
                return
            folderFid = self.tempFolderFid
            try:
                await client.cleanRemoteTemp([folderFid], mode)
            except Exception as error:
                logger.warning("清理夸克临时目录失败 {}", type(error).__name__)
                return
            self.tempFolderFid = ""
            for file in self.files:
                file.savedFid = ""
            return
        await cleanExpiredTempFolders(client, mode=mode, retentionHours=retentionHours)


async def cleanExpiredTempFolders(
    client: QuarkClient,
    *,
    mode: str | None = None,
    retentionHours: int | None = None,
    now: float | None = None,
) -> list[str]:
    activeMode = str(quarkConfig.tempCleanMode.value if mode is None else mode)
    hours = int(quarkConfig.tempRetentionHours.value if retentionHours is None else retentionHours)
    if activeMode == "keep" or hours <= 0:
        return []
    currentTime = time() if now is None else float(now)
    cutoff = hours * 3600
    try:
        folders = await client.fetchTempFolders()
        expiredFids = [
            entry.fid for entry in folders
            if entry.fid and entry.fid != "0"
            and entry.name not in QuarkTask.activeTempFolderNames
            and entry.updatedAt > 0
            and currentTime - entry.updatedAt >= cutoff
        ]
        if not expiredFids:
            return []
        await client.cleanRemoteTemp(expiredFids, activeMode)
        return expiredFids
    except Exception as error:
        logger.warning("清理过期夸克临时目录失败 {}", type(error).__name__)
        return []

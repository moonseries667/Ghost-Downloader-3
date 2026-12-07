from __future__ import annotations

import asyncio
import os
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from struct import pack, unpack
from typing import TYPE_CHECKING, Any

import certifi
from loguru import logger
from wreq import Client, Emulation, HeaderMap, Proxy
from wreq.dns import DnsOptions
from wreq.redirect import Policy

from app.client import toEmulation
from app.config.cfg import cfg, proxy
from app.models.task import TaskError, TaskStatus
from app.platform.sysio import ftruncate, pwrite
from http_pack.task import (
    FATAL_IO_ERRNO, HTML_RESPONSE_ERROR, isUnexpectedHtml, matchRange,
)
from .client import QUARK_PC_UA

if TYPE_CHECKING:
    from wreq import ClientConfig

    from .task import QuarkStep

CHUNK_SIZE = 8 * 1024 * 1024
WRITE_BUFFER_SIZE = 1024 * 1024
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 12
POOL_IDLE_TIMEOUT = 60
STREAM_CHUNK_TIMEOUT = 10
PROGRESS_SAMPLE_INTERVAL = 0.5
SPEED_WINDOW_SECONDS = 1.0
LINK_TTL = 600
LINK_RETRY_LIMIT = 2
PERMANENT_STATUS = frozenset({400, 404, 405, 410, 451})
NETWORK_BACKOFF_DELAYS = (0.3, 0.8, 1.5, 3.0)
RATE_LIMIT_BACKOFF_DELAYS = (1.5, 3.0, 5.0)
RECORD_ENTRY_SIZE = 24


class RangeNotSupportedError(Exception):
    pass


class FatalIoError(Exception):
    def __init__(self, error: OSError):
        super().__init__(str(error))
        self.error = error


@dataclass
class ChunkSpan:
    start: int
    end: int
    position: int


def buildQuarkHttpClient(
    *,
    emulation: Emulation | None = ...,
    headers: dict | None = None,
    userAgent: str | None = None,
    sourceUserAgent: str = "",
    timeout: int | float | None = None,
    connectTimeout: int | float | None = None,
    readTimeout: int | float | None = None,
    shouldVerifySsl: bool | None = None,
    http1Only: bool = False,
    poolMaxIdlePerHost: int | None = None,
    poolIdleTimeout: int | float | None = None,
) -> Client:
    resolved = toEmulation("") if emulation is ... else emulation
    if shouldVerifySsl is None:
        shouldVerifySsl = cfg.shouldVerifySsl.value
    config: ClientConfig = {
        "tls_verify": Path(certifi.where()) if shouldVerifySsl else False,
        "redirect": Policy.limited(10),
    }
    if cfg.shouldUseSystemDns.value:
        config["dns_options"] = DnsOptions(system_dns=True)

    url = proxy()
    if url:
        config["proxies"] = [Proxy.all(url)]
    else:
        config["no_proxy"] = True

    if resolved is not None:
        config["emulation"] = resolved

    if headers:
        if resolved is not None:
            if sourceUserAgent and not userAgent:
                config["headers"] = dict(headers)
            else:
                filtered = {
                    k: v for k, v in headers.items()
                    if k.lower() != "user-agent" and not k.lower().startswith("sec-ch-ua")
                }
                if userAgent:
                    filtered["user-agent"] = userAgent
                config["headers"] = filtered
        else:
            if userAgent:
                headers = {**headers, "user-agent": userAgent}
            config["headers"] = headers
    elif userAgent:
        config["headers"] = {"user-agent": userAgent}

    if timeout is not None:
        config["timeout"] = timedelta(seconds=timeout)
    if connectTimeout is not None:
        config["connect_timeout"] = timedelta(seconds=connectTimeout)
    if readTimeout is not None:
        config["read_timeout"] = timedelta(seconds=readTimeout)
    if http1Only:
        config["http1_only"] = True
    if poolMaxIdlePerHost is not None:
        config["pool_max_idle_per_host"] = poolMaxIdlePerHost
    if poolIdleTimeout is not None:
        config["pool_idle_timeout"] = timedelta(seconds=poolIdleTimeout)
    return Client(**config)


def buildDownloadClient(maxConnections: int) -> Client:
    return buildQuarkHttpClient(
        emulation=toEmulation("auto", QUARK_PC_UA),
        userAgent=QUARK_PC_UA,
        http1Only=True,
        connectTimeout=CONNECT_TIMEOUT,
        readTimeout=READ_TIMEOUT,
        poolMaxIdlePerHost=max(maxConnections * 2, 16),
        poolIdleTimeout=POOL_IDLE_TIMEOUT,
    )


def sliceChunks(start: int, end: int, chunkSize: int = CHUNK_SIZE) -> list[ChunkSpan]:
    spans: list[ChunkSpan] = []
    cursor = start
    while cursor <= end:
        chunkEnd = min(cursor + chunkSize - 1, end)
        spans.append(ChunkSpan(start=cursor, end=chunkEnd, position=cursor))
        cursor = chunkEnd + 1
    return spans


def compactSpans(spans: list[ChunkSpan]) -> list[tuple[int, int, int]]:
    if not spans:
        return []
    compacted: list[tuple[int, int, int]] = []
    curStart = spans[0].start
    curPos = spans[0].position
    curEnd = spans[0].end
    for span in spans[1:]:
        if curEnd + 1 == span.start and curPos == curEnd + 1:
            curPos = span.position
            curEnd = span.end
        elif curEnd + 1 == span.start and span.position == span.start:
            curEnd = span.end
        else:
            compacted.append((curStart, curPos, curEnd))
            curStart = span.start
            curPos = span.position
            curEnd = span.end
    compacted.append((curStart, curPos, curEnd))
    return compacted


def packRecord(spans: list[ChunkSpan]) -> bytes:
    compacted = compactSpans(spans)
    values = [item for span in compacted for item in span]
    return pack("<" + "Q" * len(values), *values)


def writeRecord(recordPath: Path, data: bytes) -> None:
    with open(recordPath, "wb") as f:
        f.write(data)


def deleteRecord(recordPath: Path) -> None:
    try:
        if recordPath.is_file() or recordPath.is_symlink():
            recordPath.unlink()
    except Exception as exc:
        logger.opt(exception=exc).error("删除进度文件失败 {}", recordPath)


def loadRecord(recordPath: Path, fileSize: int) -> tuple[list[ChunkSpan], deque[ChunkSpan]] | None:
    if fileSize <= 0 or not recordPath.exists():
        return None
    try:
        raw = recordPath.read_bytes()
    except Exception as exc:
        logger.opt(exception=exc).error("读取进度文件失败 {}", recordPath)
        return None
    if not raw or len(raw) % RECORD_ENTRY_SIZE != 0:
        return None
    entries: list[tuple[int, int, int]] = []
    for offset in range(0, len(raw), RECORD_ENTRY_SIZE):
        start, position, end = unpack("<QQQ", raw[offset:offset + RECORD_ENTRY_SIZE])
        if start > end or end >= fileSize or position < start or position > end + 1:
            return None
        entries.append((start, position, end))
    entries.sort(key=lambda item: item[0])
    expectedStart = 0
    for start, _position, end in entries:
        if start != expectedStart:
            return None
        expectedStart = end + 1
    if expectedStart != fileSize:
        return None

    allSpans: list[ChunkSpan] = []
    queue: deque[ChunkSpan] = deque()
    for start, position, end in entries:
        if position > end:
            allSpans.append(ChunkSpan(start=start, end=end, position=position))
            continue
        if position > start:
            allSpans.append(ChunkSpan(start=start, end=position - 1, position=position))
        for chunk in sliceChunks(position, end):
            allSpans.append(chunk)
            queue.append(chunk)
    return allSpans, queue


async def closeResponse(response: Any) -> None:
    close = response.close()
    if asyncio.iscoroutine(close):
        await close


def backoffDelay(delays: tuple[float, ...], attempt: int) -> float:
    return delays[min(attempt, len(delays) - 1)]


def buildRequestHeaders(step: QuarkStep, rangeHeader: str | None = None) -> dict[str, str]:
    headers = dict(step.headers)
    if step.userAgent and not any(k.lower() == "user-agent" for k in headers):
        headers["user-agent"] = step.userAgent
    headers["accept-encoding"] = "identity"
    if rangeHeader is not None:
        headers["range"] = rangeHeader
    return headers


def preserveLastModified(step: QuarkStep) -> None:
    if cfg.shouldPreserveLastModified.value and step.lastModified:
        try:
            from email.utils import parsedate_to_datetime
            mtime = parsedate_to_datetime(step.lastModified).timestamp()
            os.utime(step.outputPath, (mtime, mtime))
        except Exception as exc:
            logger.opt(exception=exc).warning("设置文件修改时间失败 {}", step.outputPath)


async def refreshOnAuthFailure(step: QuarkStep, usedVersion: int, status: int) -> None:
    async with step.linkLock():
        if step._linkVersion != usedVersion:
            return
        if step._consecutiveLinkFailures >= LINK_RETRY_LIMIT:
            raise TaskError("下载链接已失效，刷新后仍无法下载（{status}）", status=status)
        step._consecutiveLinkFailures += 1
        await step.refreshLink(force=True)


async def runStepTransfer(
    step: QuarkStep,
    reportSpeed: Callable[[int], None],
    waitForSpeedLimit: Callable[[], Awaitable[None]],
    *,
    downloadClient: Any = None,
    connectionSemaphore: asyncio.Semaphore | None = None,
) -> None:
    Path(step.outputPath).parent.mkdir(parents=True, exist_ok=True)
    recordPath = step.recordPath

    if step.fileSize == 0:
        fd = os.open(step.outputPath, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o666)
        os.close(fd)
        deleteRecord(recordPath)
        step.receivedBytes = 0
        step.progress = 100
        step.speed = 0
        preserveLastModified(step)
        return

    step._consecutiveLinkFailures = 0
    await step.refreshLink()

    ownsClient = downloadClient is None
    maxWorkers = max(1, int(step.subworkerCount or 1))
    client = downloadClient or buildDownloadClient(maxWorkers)
    semaphore = connectionSemaphore or asyncio.Semaphore(maxWorkers)
    loop = asyncio.get_running_loop()

    loaded = loadRecord(recordPath, step.fileSize) if step.canUseRangeRequests and step.fileSize > 0 else None
    isResuming = loaded is not None
    if loaded is not None:
        allSpans, queue = loaded
    elif step.canUseRangeRequests and step.fileSize > 0:
        deleteRecord(recordPath)
        allSpans = sliceChunks(0, step.fileSize - 1)
        queue = deque(allSpans)
    else:
        deleteRecord(recordPath)
        allSpans = []
        queue = deque()

    openMode = os.O_RDWR | os.O_CREAT
    if not step.canUseRangeRequests:
        openMode |= os.O_TRUNC
    fd = os.open(step.outputPath, openMode, 0o666)

    ioLock = threading.Lock()
    isClosed = False
    fileLock = asyncio.Lock()
    shouldDeleteRecord = False
    flushedBytes = sum(span.position - span.start for span in allSpans)
    networkBytes = 0
    dirtyVersion = 0
    flushedVersion = -1

    step.receivedBytes = flushedBytes
    step.progress = (flushedBytes / step.fileSize) * 100 if step.fileSize > 0 else 0

    def markFlushed(byteCount: int) -> None:
        nonlocal flushedBytes, dirtyVersion
        flushedBytes += byteCount
        dirtyVersion += 1
        step.receivedBytes = flushedBytes
        if step.fileSize > 0:
            step.progress = min(100.0, (flushedBytes / step.fileSize) * 100)

    def safePwrite(data: bytes, offset: int) -> None:
        with ioLock:
            if isClosed:
                return
            pwrite(fd, data, offset)

    def safeFtruncate(size: int) -> None:
        with ioLock:
            if isClosed:
                return
            ftruncate(fd, size)

    async def writePwrite(data: bytes, offset: int) -> None:
        try:
            async with fileLock:
                await asyncio.to_thread(safePwrite, data, offset)
        except OSError as exc:
            if exc.errno in FATAL_IO_ERRNO:
                raise FatalIoError(exc) from exc
            raise

    async def supervise() -> None:
        nonlocal flushedVersion
        samples: deque[tuple[float, int]] = deque([(loop.time(), 0)])
        try:
            while True:
                if step.canUseRangeRequests and allSpans and dirtyVersion != flushedVersion:
                    version = dirtyVersion
                    packed = packRecord(allSpans)
                    await asyncio.to_thread(writeRecord, recordPath, packed)
                    flushedVersion = version
                await asyncio.sleep(PROGRESS_SAMPLE_INTERVAL)
                now = loop.time()
                samples.append((now, networkBytes))
                while len(samples) > 1 and now - samples[1][0] >= SPEED_WINDOW_SECONDS:
                    samples.popleft()
                oldestTime, oldestBytes = samples[0]
                elapsed = now - oldestTime
                step.speed = int((networkBytes - oldestBytes) / elapsed) if elapsed > 0 else 0
        except asyncio.CancelledError:
            pass

    async def rangeWorker() -> None:
        nonlocal networkBytes
        while queue:
            chunk = queue.popleft()
            networkAttempt = 0
            rateLimitAttempt = 0
            while chunk.position <= chunk.end:
                if step.isFinishing:
                    return
                usedVersion = step._linkVersion
                url = step.url
                httpPos = step.httpByteOffset + chunk.position
                httpEnd = step.httpByteOffset + chunk.end
                headers = buildRequestHeaders(step, f"bytes={httpPos}-{httpEnd}")
                receivedInAttempt = 0
                writeOffset = chunk.position
                buffer = bytearray()
                retryDelay = 0.0
                authStatus = 0
                shouldFlushOnExit = False

                async with semaphore:
                    response = None
                    try:
                        response = await client.get(url, headers=headers)
                        status = response.status.as_int()
                        if status in {401, 403}:
                            authStatus = status
                        elif status in PERMANENT_STATUS or response.headers.contains_key("cf-mitigated"):
                            raise TaskError("服务器返回了错误（{status}）", status=status)
                        elif status in {200, 206} and isUnexpectedHtml(response, step.outputPath):
                            raise TaskError(HTML_RESPONSE_ERROR)
                        elif status == 200:
                            raise RangeNotSupportedError()
                        elif status in {429, 503}:
                            retryDelay = backoffDelay(RATE_LIMIT_BACKOFF_DELAYS, rateLimitAttempt)
                            rateLimitAttempt += 1
                        elif status != 206:
                            raise RuntimeError(f"服务器拒绝了范围请求，状态码：{status}")
                        else:
                            contentRange = bytes(response.headers.get("content-range") or b"")
                            if contentRange and not matchRange(contentRange, httpPos, httpEnd, step.fileSize):
                                raise RangeNotSupportedError()

                            shouldFlushOnExit = True
                            streamer = response.stream()
                            while writeOffset + len(buffer) <= chunk.end:
                                try:
                                    async with asyncio.timeout(STREAM_CHUNK_TIMEOUT):
                                        part = await anext(streamer)
                                except StopAsyncIteration:
                                    break
                                if isinstance(part, HeaderMap) or not part:
                                    continue
                                remaining = chunk.end - (writeOffset + len(buffer)) + 1
                                if remaining <= 0:
                                    break
                                if len(part) > remaining:
                                    part = part[:remaining]
                                receivedInAttempt += len(part)
                                networkAttempt = 0
                                rateLimitAttempt = 0
                                step._consecutiveLinkFailures = 0
                                buffer.extend(part)
                                networkBytes += len(part)
                                reportSpeed(len(part))
                                await waitForSpeedLimit()
                                if len(buffer) >= WRITE_BUFFER_SIZE:
                                    data = bytes(buffer)
                                    buffer.clear()
                                    await writePwrite(data, writeOffset)
                                    writeOffset += len(data)
                                    chunk.position = writeOffset
                                    markFlushed(len(data))
                            if buffer:
                                data = bytes(buffer)
                                buffer.clear()
                                await writePwrite(data, writeOffset)
                                writeOffset += len(data)
                                chunk.position = writeOffset
                                markFlushed(len(data))
                            shouldFlushOnExit = False
                    except asyncio.CancelledError:
                        raise
                    except (TaskError, RangeNotSupportedError, FatalIoError):
                        raise
                    except Exception as exc:
                        if shouldFlushOnExit and buffer:
                            data = bytes(buffer)
                            buffer.clear()
                            await writePwrite(data, writeOffset)
                            writeOffset += len(data)
                            chunk.position = writeOffset
                            markFlushed(len(data))
                        if receivedInAttempt > 0:
                            retryDelay = 0.0
                        else:
                            retryDelay = backoffDelay(NETWORK_BACKOFF_DELAYS, networkAttempt)
                            networkAttempt += 1
                            logger.opt(exception=exc).warning("夸克分片下载失败，{}s 后重试 {}", retryDelay, step.outputPath)
                    finally:
                        if response is not None:
                            await closeResponse(response)

                if authStatus:
                    await refreshOnAuthFailure(step, usedVersion, authStatus)
                    continue
                if chunk.position <= chunk.end:
                    if retryDelay > 0:
                        await asyncio.sleep(retryDelay)
                    elif receivedInAttempt == 0:
                        delay = backoffDelay(NETWORK_BACKOFF_DELAYS, networkAttempt)
                        networkAttempt += 1
                        await asyncio.sleep(delay)

    async def streamFullFile() -> None:
        nonlocal networkBytes
        networkAttempt = 0
        rateLimitAttempt = 0
        while True:
            if step.isFinishing:
                return
            usedVersion = step._linkVersion
            url = step.url
            headers = buildRequestHeaders(step)
            receivedInAttempt = 0
            writeOffset = 0
            expectedLength: int | None = None
            retryDelay = 0.0
            authStatus = 0
            isFinished = False

            try:
                await asyncio.to_thread(safeFtruncate, 0)
            except OSError as exc:
                if exc.errno in FATAL_IO_ERRNO:
                    raise FatalIoError(exc) from exc
                raise

            step.receivedBytes = 0
            step.progress = 0

            async with semaphore:
                response = None
                try:
                    response = await client.get(url, headers=headers)
                    status = response.status.as_int()
                    if status in {401, 403}:
                        authStatus = status
                    elif status in PERMANENT_STATUS or response.headers.contains_key("cf-mitigated"):
                        raise TaskError("服务器返回了错误（{status}）", status=status)
                    elif status in {200, 206} and isUnexpectedHtml(response, step.outputPath):
                        raise TaskError(HTML_RESPONSE_ERROR)
                    elif status in {429, 503}:
                        retryDelay = backoffDelay(RATE_LIMIT_BACKOFF_DELAYS, rateLimitAttempt)
                        rateLimitAttempt += 1
                    elif status != 200:
                        raise RuntimeError(f"服务器返回了异常状态码：{status}")
                    else:
                        lengthBytes = bytes(response.headers.get("content-length") or b"").strip()
                        if lengthBytes.isdigit():
                            expectedLength = int(lengthBytes)
                            step.fileSize = expectedLength

                        buffer = bytearray()
                        streamer = response.stream()
                        while True:
                            try:
                                async with asyncio.timeout(STREAM_CHUNK_TIMEOUT):
                                    part = await anext(streamer)
                            except StopAsyncIteration:
                                break
                            if isinstance(part, HeaderMap) or not part:
                                continue
                            receivedInAttempt += len(part)
                            networkAttempt = 0
                            rateLimitAttempt = 0
                            step._consecutiveLinkFailures = 0
                            buffer.extend(part)
                            networkBytes += len(part)
                            reportSpeed(len(part))
                            await waitForSpeedLimit()
                            if len(buffer) >= WRITE_BUFFER_SIZE:
                                data = bytes(buffer)
                                buffer.clear()
                                await writePwrite(data, writeOffset)
                                writeOffset += len(data)
                                step.receivedBytes = writeOffset
                                if step.fileSize > 0:
                                    step.progress = min(100.0, (writeOffset / step.fileSize) * 100)
                        if buffer:
                            data = bytes(buffer)
                            buffer.clear()
                            await writePwrite(data, writeOffset)
                            writeOffset += len(data)
                            step.receivedBytes = writeOffset
                        if expectedLength is not None and writeOffset != expectedLength:
                            raise RuntimeError("服务器返回的数据不完整")
                        await asyncio.to_thread(safeFtruncate, writeOffset)
                        step.receivedBytes = writeOffset
                        step.progress = 100
                        isFinished = True
                except asyncio.CancelledError:
                    raise
                except (TaskError, FatalIoError):
                    raise
                except Exception as exc:
                    retryDelay = 0.0 if receivedInAttempt > 0 else backoffDelay(NETWORK_BACKOFF_DELAYS, networkAttempt)
                    if retryDelay > 0:
                        networkAttempt += 1
                        logger.opt(exception=exc).warning("夸克单流下载失败，{}s 后重试 {}", retryDelay, step.outputPath)
                finally:
                    if response is not None:
                        await closeResponse(response)

            if isFinished:
                return
            if authStatus:
                await refreshOnAuthFailure(step, usedVersion, authStatus)
                continue
            if retryDelay > 0:
                await asyncio.sleep(retryDelay)
            elif receivedInAttempt == 0:
                delay = backoffDelay(NETWORK_BACKOFF_DELAYS, networkAttempt)
                networkAttempt += 1
                await asyncio.sleep(delay)

    try:
        if not isResuming and step.fileSize > 0 and step.canUseRangeRequests:
            try:
                await asyncio.to_thread(safeFtruncate, step.fileSize)
            except OSError as exc:
                if exc.errno in FATAL_IO_ERRNO:
                    raise TaskError("磁盘空间不足") from exc
                logger.opt(exception=exc).error("{} 预分配文件大小失败", step.outputPath)

        while True:
            if step.canUseRangeRequests and not queue:
                step.receivedBytes = step.fileSize
                step.progress = 100
                shouldDeleteRecord = True
                break

            supervisor = asyncio.create_task(supervise())
            try:
                if step.canUseRangeRequests:
                    workerCount = min(len(queue), maxWorkers)
                    async with asyncio.TaskGroup() as tg:
                        for _ in range(workerCount):
                            tg.create_task(rangeWorker())
                else:
                    await streamFullFile()
                shouldDeleteRecord = True
                break
            except asyncio.CancelledError:
                step.setStatus(TaskStatus.PAUSED)
                raise
            except ExceptionGroup as eg:
                taskError = next((e for e in eg.exceptions if isinstance(e, TaskError)), None)
                if taskError is not None:
                    raise taskError from eg
                if any(isinstance(e, RangeNotSupportedError) for e in eg.exceptions):
                    logger.warning("服务器不支持范围请求，降级为单流下载 {}", step.outputPath)
                    step.canUseRangeRequests = False
                    allSpans = []
                    queue.clear()
                    deleteRecord(recordPath)
                    flushedBytes = 0
                    dirtyVersion = 0
                    flushedVersion = -1
                    continue
                if any(isinstance(e, FatalIoError) for e in eg.exceptions):
                    raise TaskError("磁盘空间不足") from eg
                raise eg.exceptions[0] from eg
            except FatalIoError as exc:
                raise TaskError("磁盘空间不足") from exc
            finally:
                if not supervisor.done():
                    supervisor.cancel()
                    with suppress(asyncio.CancelledError):
                        await supervisor
    finally:
        with ioLock:
            isClosed = True
            os.close(fd)
        if not shouldDeleteRecord and step.canUseRangeRequests and allSpans and (
            dirtyVersion != flushedVersion or not recordPath.exists()
        ):
            try:
                writeRecord(recordPath, packRecord(allSpans))
            except OSError:
                pass
        step.speed = 0
        if shouldDeleteRecord:
            deleteRecord(recordPath)
            preserveLastModified(step)
        if ownsClient:
            client.close()

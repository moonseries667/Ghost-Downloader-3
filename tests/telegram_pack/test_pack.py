from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web

from app.config.cfg import cfg
from app.models.pack import PackServices
from app.models.task import RemoteFile, TaskError, TaskOptions, TaskStatus
from app.signal import Signal
from bili_pack.pack import BilibiliParser
from ffmpeg_pack.pack import MergeParser
from http_pack.pack import HttpParser
from http_pack.task import HttpTask
from quark_pack.pack import QuarkPack, QuarkParser
from quark_pack.task import QuarkTask
from telegram_pack import pack as packModule
from telegram_pack.config import telegramConfig
from telegram_pack.pack import TelegramPack, TelegramParser
from telegram_pack.task import TelegramTask
from tests.quark_pack.conftest import QuarkOrigin, buildQuarkClient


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


class StubTaskService:
    taskAdded = Signal(object)
    taskStarted = Signal(object)
    taskWaiting = Signal(object)
    taskCompleted = Signal(object)
    taskFailed = Signal(object)
    taskRemoved = Signal(str)

    def __init__(self) -> None:
        self.tasks: list = []
        self.rebalanceCalls: list[int] = []

    def rebalance(self) -> None:
        self.rebalanceCalls.append(1)


class FakeTdlRunner:
    """只响应探查的 tdl 替身，绝不启动真实进程。"""

    def __init__(self, payload: dict | None = None, *, isBusy: bool = False, error=None) -> None:
        self.payload = payload if payload is not None else {"id": "c1", "messages": []}
        self._isBusy = isBusy
        self.error = error
        self.calls: list[tuple[str, dict]] = []
        self.runtime = SimpleNamespace(path=lambda: "/fake/tdl")

    @property
    def isBusy(self) -> bool:
        return self._isBusy

    async def exportMessages(self, chatId: str, **kwargs) -> dict:
        self.calls.append((chatId, kwargs))
        if self.error is not None:
            raise self.error
        return self.payload

    async def download(self, spec, onProgress=None, onStarted=None) -> None:
        if onStarted is not None:
            onStarted()
        return None


def buildTelegramParser(payload: dict, **kwargs) -> TelegramParser:
    pack = TelegramPack(SimpleNamespace())
    pack.runner = FakeTdlRunner(payload, **kwargs)
    return TelegramParser(pack)


@pytest.fixture
async def quarkOrigin():
    origin = QuarkOrigin()
    app = web.Application()
    app.router.add_get("/{path:.*}", origin.handle)
    app.router.add_post("/{path:.*}", origin.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    base = f"http://127.0.0.1:{port}"
    origin.driveBase = f"{base}/drive"
    origin.panBase = f"{base}/pan"
    origin.authBase = f"{base}/uop"
    try:
        yield origin
    finally:
        await runner.cleanup()


def test_parser_priority_orders_between_bili_and_quark():
    priority = TelegramParser.priority

    assert priority == 55
    assert BilibiliParser.priority < priority < MergeParser.priority < QuarkParser.priority < HttpParser.priority


def test_match_accepts_telegram_links_and_rejects_others():
    parser = TelegramParser()

    assert parser.match(TaskOptions(url="https://t.me/example_channel/123"))
    assert parser.match(TaskOptions(url="https://t.me/c/123456789/42"))
    assert parser.match(TaskOptions(url="https://t.me/example_channel/45/678"))
    assert not parser.match(TaskOptions(url="https://pan.quark.cn/s/shareid01"))
    assert not parser.match(TaskOptions(url="https://example.com/file.zip"))


def test_match_passive_uses_same_telegram_links():
    parser = TelegramParser()

    assert parser.matchPassive(TaskOptions(url="https://t.me/example_channel/123"))
    assert parser.matchPassive(TaskOptions(url="t.me/c/123456789/42?single"))
    assert not parser.matchPassive(TaskOptions(url="https://pan.quark.cn/s/shareid01"))
    assert not parser.matchPassive(TaskOptions(url="https://example.com/file.zip"))


async def test_parse_exports_group_files_for_matched_message(downloadFolder):
    payload = {
        "id": "c1",
        "messages": [
            fileMessage(10, "a.mp4", groupedId=900),
            fileMessage(11, "b.mp4", groupedId=900),
            fileMessage(12, "c.mp4", groupedId=900),
        ],
    }
    parser = buildTelegramParser(payload)

    task = await parser.parse(TaskOptions(url="https://t.me/example_channel/11", outputFolder=downloadFolder))

    assert isinstance(task, TelegramTask)
    assert task.sourceMode == "export"
    assert task.chatId == "c1"
    assert [file.messageId for file in task.files] == [10, 11, 12]
    assert parser.pack.runner.calls == [("example_channel", {"idRange": (1, 21)})]


async def test_parse_preserves_numeric_chat_id_and_falls_back_to_link_chat(downloadFolder):
    numericParser = buildTelegramParser({
        "id": 1234567890,
        "messages": [fileMessage(11, "clip.mp4")],
    })
    numericTask = await numericParser.parse(
        TaskOptions(url="https://t.me/example_channel/11", outputFolder=downloadFolder)
    )
    assert numericTask.chatId == "1234567890"

    emptyIdParser = buildTelegramParser({
        "messages": [fileMessage(11, "clip.mp4")],
    })
    fallbackTask = await emptyIdParser.parse(
        TaskOptions(url="https://t.me/example_channel/11", outputFolder=downloadFolder)
    )
    assert fallbackTask.chatId == "example_channel"


async def test_parse_single_query_keeps_only_the_linked_message(downloadFolder):
    payload = {
        "id": "c1",
        "messages": [
            fileMessage(10, "a.mp4", groupedId=900),
            fileMessage(11, "b.mp4", groupedId=900),
            fileMessage(12, "c.mp4", groupedId=900),
        ],
    }
    parser = buildTelegramParser(payload)

    task = await parser.parse(
        TaskOptions(url="https://t.me/example_channel/11?single", outputFolder=downloadFolder)
    )

    assert task.sourceMode == "export"
    assert [file.messageId for file in task.files] == [11]


async def test_parse_waits_and_exports_when_runner_is_busy(downloadFolder):
    payload = {
        "id": "c1",
        "messages": [
            fileMessage(10, "a.mp4", groupedId=900),
            fileMessage(11, "b.mp4", groupedId=900),
        ],
    }
    gate = asyncio.Event()

    class QueuedRunner(FakeTdlRunner):
        async def exportMessages(self, chatId: str, **kwargs) -> dict:
            await gate.wait()
            self._isBusy = False
            return await super().exportMessages(chatId, **kwargs)

    pack = TelegramPack(SimpleNamespace())
    pack.runner = QueuedRunner(payload, isBusy=True)
    parser = TelegramParser(pack)

    parseTask = asyncio.create_task(
        parser.parse(TaskOptions(url="https://t.me/example_channel/11", outputFolder=downloadFolder))
    )
    await asyncio.sleep(0.01)
    assert not parseTask.done()
    gate.set()
    task = await parseTask

    assert task.sourceMode == "export"
    assert [file.messageId for file in task.files] == [10, 11]
    assert pack.runner.calls == [("example_channel", {"idRange": (1, 21)})]


async def test_parse_raises_when_export_fails_or_tdl_missing(downloadFolder):
    parser = buildTelegramParser({"id": "c1", "messages": []}, error=TaskError("锁忙"))

    with pytest.raises(TaskError, match="锁忙"):
        await parser.parse(TaskOptions(url="https://t.me/example_channel/11", outputFolder=downloadFolder))
    assert parser.pack.runner.calls

    noTdlParser = buildTelegramParser({"id": "c1", "messages": []})
    noTdlParser.pack.runner.runtime = SimpleNamespace(path=lambda: "")
    with pytest.raises(TaskError, match="tdl"):
        await noTdlParser.parse(TaskOptions(url="https://t.me/example_channel/11", outputFolder=downloadFolder))


async def test_feature_service_dispatches_telegram_quark_and_http(
    engine, httpPack, quarkOrigin, downloadFolder,
):
    payload = {
        "id": "c1",
        "messages": [
            fileMessage(10, "a.mp4", groupedId=900),
            fileMessage(11, "b.mp4", groupedId=900),
            fileMessage(12, "c.mp4", groupedId=900),
        ],
    }
    telegramPack = TelegramPack(PackServices(engine.coroutineRunner, engine.speedMeter))
    telegramPack.runner = FakeTdlRunner(payload)
    quarkPack = QuarkPack(PackServices(engine.coroutineRunner, engine.speedMeter))
    quarkPack.client = buildQuarkClient(quarkOrigin)
    engine.featureService.register(telegramPack)
    engine.featureService.register(quarkPack)

    telegramTask = await engine.featureService.parse(TaskOptions(
        url="https://t.me/example_channel/11",
        outputFolder=downloadFolder,
    ))
    quarkTask = await engine.featureService.parse(TaskOptions(
        url="https://pan.quark.cn/s/pwd00001?pwd=ab12",
        outputFolder=downloadFolder,
    ))
    httpTask = await engine.featureService.parse(TaskOptions(
        url="https://example.com/file.zip",
        outputFolder=downloadFolder,
        file=RemoteFile(name="file.zip", fileSize=3, canUseRangeRequests=True),
    ))

    assert isinstance(telegramTask, TelegramTask)
    assert telegramTask.sourceMode == "export"
    assert isinstance(quarkTask, QuarkTask)
    assert quarkTask.pwdId == "pwd00001"
    assert isinstance(httpTask, HttpTask)
    assert httpTask.packId == "http"
    assert (
        telegramPack.parsers[0].priority
        < quarkPack.parsers[0].priority
        < httpPack.parsers[0].priority
    )


async def test_pack_inbox_workflow_and_completion_hook(config, downloadFolder, monkeypatch):
    posted: list[tuple] = []

    class FakeCoroutineRunner:
        def post(self, callback, *args, **kwargs) -> None:
            posted.append((callback, args, kwargs))
            callback(*args, **kwargs)

        def submit(self, work, done=None, failed=None, *args, owner=None, **kwargs) -> str:
            return "w1"

        def cancel(self, workId: str, finished=None) -> bool:
            return False

    services = SimpleNamespace(coroutineRunner=FakeCoroutineRunner())
    pack = TelegramPack(services)
    taskService = StubTaskService()
    pack.bindTaskService(taskService)
    assert telegramConfig._account is pack.account

    payload = {
        "id": -1001,
        "messages": [
            fileMessage(10, "a.mp4", size=100, groupedId=900),
            fileMessage(11, "b.mp4", size=200, groupedId=900),
        ],
    }
    pack.runner = FakeTdlRunner(payload)
    addedTasks: list[TelegramTask] = []
    pack.addTask = lambda task: addedTasks.append(task) or True
    changes: list[int] = []
    pack.inboxChanged.connect(lambda: changes.append(len(pack.inbox.bundles)))

    pack.bindInboxChannel("-1001", "监听频道")
    assert telegramConfig.inboxChatId.value == "-1001"
    assert telegramConfig.inboxChatTitle.value == "监听频道"

    bundles, rangeStart = await pack.fetchInboxSync("-1001", limit=20)
    assert rangeStart == 0
    assert len(bundles) == 1
    assert pack.runner.calls == [("-1001", {"limit": 20})]

    added = pack.applyInboxSync(bundles, rangeStart).addedBundles
    assert len(added) == 1
    key = added[0].bundleKey
    assert pack.inbox.bundleByKey(key).fileSizes == [100, 200]

    task = pack.enqueueInboxBundle(key, downloadFolder)
    assert task is not None
    assert len(addedTasks) == 1
    assert task.chatId == "-1001"
    assert task.groupedId == "900"
    assert [file.size for file in task.files] == [100, 200]
    assert pack.inbox.bundleByKey(key).status == "queued"

    # 模拟下载完成触发钩子回写收件箱状态
    async def fakeDownload(spec, onProgress=None, onStarted=None):
        if onStarted is not None:
            onStarted()
        (spec.outputFolder / "10_a.mp4").write_bytes(b"a" * 100)
        (spec.outputFolder / "11_b.mp4").write_bytes(b"b" * 200)

    task.runner = SimpleNamespace(download=fakeDownload)
    task.setStatus(TaskStatus.RUNNING)
    await task.run([].append, lambda: asyncio.sleep(0))
    taskService.taskCompleted.emit(task)

    assert task.status == TaskStatus.COMPLETED
    assert pack.inbox.bundleByKey(key).status == "completed"
    # 跳过整组不覆盖已完成文件
    assert pack.setInboxBundleStatus(key, "skipped") is False
    assert pack.inbox.bundleByKey(key).status == "completed"
    assert pack.setInboxBundleStatus(key, "new", [10]) is True
    assert pack.setInboxBundleStatus(key, "skipped") is True
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["skipped", "completed"]
    assert pack.inbox.bundleByKey(key).status == "skipped"
    assert pack.setInboxBundleStatus(key, "new") is True
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["new", "completed"]
    assert pack.setInboxBundleStatus(key, "new", [10, 11]) is True
    assert pack.setInboxBundleStatus(key, "skipped") is True
    assert pack.inbox.bundleByKey(key).status == "skipped"
    assert pack.enqueueInboxBundle("missing", downloadFolder) is None

    # 重建 pack 时自动从磁盘与配置恢复频道与列表
    reloaded = TelegramPack(SimpleNamespace())
    assert reloaded.inbox.chatId == "-1001"
    assert reloaded.inbox.title == "监听频道"
    assert reloaded.inbox.bundleByKey(key).status == "skipped"

    # activate 仅在 tdl 已安装时触发 refreshAuth
    refreshed: list[bool] = []
    monkeypatch.setattr(pack.account, "refreshAuth", lambda: refreshed.append(True))
    monkeypatch.setattr(packModule.tdlRuntime, "path", lambda: "")
    await pack.activate()
    assert refreshed == []

    monkeypatch.setattr(packModule.tdlRuntime, "path", lambda: "/fake/tdl")
    await pack.activate()
    assert refreshed == [True]
    await pack.deactivate()


async def test_pack_sync_reconcile_older_probe_and_subset_writeback(config, downloadFolder):
    class FakeCoroutineRunner:
        def post(self, callback, *args, **kwargs) -> None:
            callback(*args, **kwargs)

    class ScriptedRunner(FakeTdlRunner):
        def __init__(self, handler) -> None:
            super().__init__()
            self.handler = handler

        async def exportMessages(self, chatId: str, **kwargs) -> dict:
            self.calls.append((chatId, kwargs))
            return self.handler(chatId, **kwargs)

    syncResponses = [
        {
            "id": -1001,
            "messages": [
                fileMessage(100, "a.mp4", size=100, groupedId=900),
                fileMessage(101, "b.mp4", size=200, groupedId=900),
                fileMessage(105, "gone.mp4", size=50),
            ],
        },
        {
            "id": -1001,
            "messages": [
                fileMessage(100, "a.mp4", size=100, groupedId=900),
                fileMessage(101, "b.mp4", size=200, groupedId=900),
                fileMessage(102, "c.mp4", size=300, groupedId=900),
                fileMessage(110, "new.mp4", size=400),
            ],
        },
    ]

    def handleExport(chatId: str, **kwargs) -> dict:
        if "minMsgId" in kwargs and "maxMsgId" in kwargs and kwargs["maxMsgId"] > 0:
            minId = kwargs["minMsgId"]
            maxId = kwargs["maxMsgId"]
            if minId <= 15 <= maxId:
                return {"id": -1001, "messages": [fileMessage(15, "old.mp4", size=80)]}
            return {"id": -1001, "messages": []}
        return syncResponses.pop(0)

    pack = TelegramPack(SimpleNamespace(coroutineRunner=FakeCoroutineRunner()))
    taskService = StubTaskService()
    pack.bindTaskService(taskService)
    pack.runner = ScriptedRunner(handleExport)
    addedTasks: list[TelegramTask] = []
    pack.addTask = lambda task: addedTasks.append(task) or True
    emits: list[int] = []
    pack.inboxChanged.connect(lambda: emits.append(1))

    pack.bindInboxChannel("-1001", "频道")
    bundles, rangeStart = await pack.fetchInboxSync("-1001", limit=30)
    assert rangeStart == 0
    firstResult = pack.applyInboxSync(bundles, rangeStart)
    assert firstResult.addedCount == 2

    # 子集下载 [100] -> 仅 100 标为 queued，完成后仅 100 标为 completed
    key = "-1001:g:900"
    subTask = pack.enqueueInboxBundle(key, downloadFolder, messageIds=[100])
    assert subTask is not None
    assert [file.messageId for file in subTask.files] == [100]
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["queued", "new"]

    async def fakeDownloadOne(spec, onProgress=None, onStarted=None):
        if onStarted is not None:
            onStarted()
        (spec.outputFolder / "100_a.mp4").write_bytes(b"a" * 100)

    subTask.runner = SimpleNamespace(download=fakeDownloadOne)
    subTask.setStatus(TaskStatus.RUNNING)
    await subTask.run([].append, lambda: asyncio.sleep(0))
    taskService.taskCompleted.emit(subTask)
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["completed", "new"]
    assert pack.inbox.bundleByKey(key).isPartialCompleted is True

    # 再次全量同步对账：rangeStart == oldestMsgId == 100，移除 105，追加 102 与 110
    bundles2, rangeStart2 = await pack.fetchInboxSync("-1001", limit=30)
    assert rangeStart2 == 100
    assert pack.runner.calls[-1] == ("-1001", {"minMsgId": 100, "maxMsgId": 0})
    reconcile = pack.applyInboxSync(bundles2, rangeStart2)
    assert reconcile.addedCount == 1
    assert reconcile.removedCount == 1
    assert reconcile.updatedCount == 1
    assert pack.inbox.bundleByKey("-1001:m:105") is None
    assert [file.messageId for file in pack.inbox.bundleByKey(key).files] == [100, 101, 102]

    # 默认整组入队只选未删 new ([101, 102])
    restTask = pack.enqueueInboxBundle(key, downloadFolder)
    assert restTask is not None
    assert [file.messageId for file in restTask.files] == [101, 102]

    # 探测加载更早消息（跳过 [50,99] 空洞，命中 [1,49] 中的 15）
    older = await pack.fetchOlderInbox("-1001", beforeMsgId=100, batchSize=50)
    assert [bundle.firstMessageId for bundle in older] == [15]
    appliedOlder = pack.applyOlderInbox(older)
    assert len(appliedOlder) == 1
    assert pack.inbox.oldestMsgId == 15

    # 单条删除与一键清理
    assert pack.removeInboxBundle("-1001:m:15") is True
    assert pack.markBundleCompleted(key, [101, 102]) is True
    assert pack.clearFinishedInboxBundles() == 1
    assert [bundle.bundleKey for bundle in pack.inbox.bundles] == ["-1001:m:110"]

    # 清空全部记录后，lastMsgId 仍保留；下次同步仅传 sinceMsgId 拉新消息，不重拉历史
    assert pack.removeInboxBundle("-1001:m:110") is True
    assert pack.inbox.bundles == []
    assert pack.inbox.lastMsgId == 110
    syncResponses.append({"id": -1001, "messages": []})
    emptyBundles, emptyRangeStart = await pack.fetchInboxSync("-1001", limit=30)
    assert emptyRangeStart == 0
    assert emptyBundles == []
    assert pack.runner.calls[-1] == ("-1001", {"sinceMsgId": 110})

    assert emits
    await pack.deactivate()


async def test_pack_partial_failure_writeback_and_preserves_completed_or_skipped(config, downloadFolder):
    class FakeCoroutineRunner:
        def post(self, callback, *args, **kwargs) -> None:
            callback(*args, **kwargs)

    pack = TelegramPack(SimpleNamespace(coroutineRunner=FakeCoroutineRunner()))
    taskService = StubTaskService()
    pack.bindTaskService(taskService)
    payload = {
        "id": -1001,
        "messages": [
            fileMessage(10, "a.mp4", size=100, groupedId=900),
            fileMessage(11, "b.mp4", size=200, groupedId=900),
            fileMessage(12, "c.mp4", size=300, groupedId=900),
        ],
    }
    pack.runner = FakeTdlRunner(payload)
    addedTasks: list[TelegramTask] = []
    pack.addTask = lambda task: addedTasks.append(task) or True
    emits: list[int] = []
    pack.inboxChanged.connect(lambda: emits.append(1))

    pack.bindInboxChannel("-1001", "频道")
    bundles, rangeStart = await pack.fetchInboxSync("-1001", limit=20)
    pack.applyInboxSync(bundles, rangeStart)
    key = "-1001:g:900"
    assert pack.setInboxBundleStatus(key, "skipped", [12]) is True

    task = pack.enqueueInboxBundle(key, downloadFolder, messageIds=[10, 11])
    assert task is not None
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["queued", "queued", "skipped"]

    # 模拟 10 完成、11 失败（且同时验证不覆盖 skipped 项）
    async def partialDownload(spec, onProgress=None, onStarted=None):
        if onStarted is not None:
            onStarted()
        if len(spec.exportFile.read_text(encoding="utf-8")) > 0 and not (spec.outputFolder / "10_a.mp4").exists():
            (spec.outputFolder / "10_a.mp4").write_bytes(b"a" * 100)
        raise TaskError("模拟部分文件失败")

    task.runner = SimpleNamespace(download=partialDownload)
    task.setStatus(TaskStatus.RUNNING)
    emits.clear()
    with pytest.raises(TaskError):
        await task.run([].append, lambda: asyncio.sleep(0))
    taskService.taskFailed.emit(task)

    assert task.status == TaskStatus.FAILED
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["completed", "new", "skipped"]
    assert len(emits) == 1
    await pack.deactivate()


async def test_pack_task_removed_recovery_and_concurrency_rebalance(
    config, engine, downloadFolder, monkeypatch,
):
    payload = {
        "id": -1001,
        "messages": [
            fileMessage(20, "x.mp4", size=100, groupedId=910),
            fileMessage(21, "y.mp4", size=200, groupedId=910),
            fileMessage(22, "z.mp4", size=300),
        ],
    }
    pack = TelegramPack(PackServices(engine.coroutineRunner, engine.speedMeter))
    pack.runner = FakeTdlRunner(payload)
    pack.bindInboxChannel("-1001", "频道")
    pack.applyInboxSync(packModule.groupExportedMessages(payload), 0)

    # 先模拟重启恢复场景：taskService 中已有未完成的 TelegramTask
    restoredTask = pack.enqueueInboxBundle("-1001:g:910", downloadFolder, messageIds=[20])
    assert restoredTask is not None
    assert pack.inbox.bundleByKey("-1001:g:910").files[0].status == "queued"

    # 重建 pack 并通过 FeatureService.register 注入 taskService（含已有任务与后续任务）
    await pack.deactivate()
    reloadedPack = TelegramPack(PackServices(engine.coroutineRunner, engine.speedMeter))
    reloadedPack.runner = FakeTdlRunner(payload)
    reloadedPack.bindInboxChannel("-1001", "频道")
    reloadedPack.inbox.load()
    assert engine.taskService.add(restoredTask, autoStart=False) is True

    engine.featureService.register(reloadedPack)
    await reloadedPack.activate()

    emits: list[int] = []
    reloadedPack.inboxChanged.connect(lambda: emits.append(1))

    # 删除已恢复的未完成任务 -> 收件箱对应 queued 文件回退为 new
    engine.taskService.delete(restoredTask, shouldDeleteFiles=False)
    assert reloadedPack.inbox.bundleByKey("-1001:g:910").files[0].status == "new"
    assert len(emits) == 1

    # 新入队任务完成后移除映射，后续再删除任务不会把 completed 回退
    soloTask = reloadedPack.enqueueInboxBundle("-1001:m:22", downloadFolder)
    assert soloTask is not None
    assert reloadedPack.inbox.bundleByKey("-1001:m:22").status == "queued"

    soloTask.files[0].completed = True
    soloTask.setStatus(TaskStatus.COMPLETED)
    engine.taskService.taskCompleted.emit(soloTask)
    assert reloadedPack.inbox.bundleByKey("-1001:m:22").status == "completed"
    assert soloTask.taskId not in reloadedPack._activeTaskBundles
    engine.taskService.delete(soloTask, shouldDeleteFiles=False)
    assert reloadedPack.inbox.bundleByKey("-1001:m:22").status == "completed"

    # maxConcurrentTasks 变更触发 taskService.rebalance()，deactivate 后自动断开
    rebalanced: list[int] = []
    monkeypatch.setattr(engine.taskService, "rebalance", lambda: rebalanced.append(1))
    previousValue = telegramConfig.maxConcurrentTasks.value
    try:
        newValue = 2 if previousValue != 2 else 3
        cfg.set(telegramConfig.maxConcurrentTasks, newValue)
        assert len(rebalanced) == 1

        await reloadedPack.deactivate()
        cfg.set(telegramConfig.maxConcurrentTasks, previousValue)
        assert len(rebalanced) == 1
    finally:
        cfg.set(telegramConfig.maxConcurrentTasks, previousValue)


async def test_pack_retry_deselection_and_concurrent_task_guard(config, downloadFolder):
    pack = TelegramPack(SimpleNamespace())
    taskService = StubTaskService()
    pack.bindTaskService(taskService)
    payload = {
        "id": -1001,
        "messages": [
            fileMessage(10, "a.mp4", size=100, groupedId=900),
            fileMessage(11, "b.mp4", size=200, groupedId=900),
            fileMessage(12, "c.mp4", size=300, groupedId=900),
        ],
    }
    pack.runner = FakeTdlRunner(payload)
    pack.addTask = lambda task: True
    pack.bindInboxChannel("-1001", "频道")
    pack.applyInboxSync(packModule.groupExportedMessages(payload), 0)
    key = "-1001:g:900"

    # 1. 失败重试进入 taskWaiting / taskStarted 时，selected 且未完成文件重新标回 queued 并重新登记
    taskA = pack.enqueueInboxBundle(key, downloadFolder, messageIds=[10, 11])
    assert taskA is not None
    taskA.files[0].completed = True
    taskA.setStatus(TaskStatus.FAILED)
    taskService.taskFailed.emit(taskA)
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["completed", "new", "new"]
    assert taskA.taskId not in pack._activeTaskBundles

    taskA.setStatus(TaskStatus.WAITING)
    taskService.taskWaiting.emit(taskA)
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["completed", "queued", "new"]
    assert pack._activeTaskBundles[taskA.taskId] == (key, [11])

    # 2. 完成时将被 updateSelection 取消勾选的未完成文件从 queued 回退为 new
    taskB = pack.enqueueInboxBundle(key, downloadFolder, messageIds=[11, 12])
    assert taskB is not None
    taskA.setStatus(TaskStatus.FAILED)
    taskService.taskFailed.emit(taskA)
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["completed", "queued", "queued"]

    taskB.setSelection({0})
    pack.inbox.markFilesStatus(key, [12], "queued")
    taskB.files[0].completed = True
    taskB.setStatus(TaskStatus.COMPLETED)
    taskService.taskCompleted.emit(taskB)
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["completed", "completed", "new"]

    # 3. 删旧任务不得误伤仍在下载同一 (bundleKey, messageId) 的新任务
    pack.setInboxBundleStatus(key, "new", [10, 11, 12])
    oldTask = pack.enqueueInboxBundle(key, downloadFolder, messageIds=[10, 11])
    newTask = pack.enqueueInboxBundle(key, downloadFolder, messageIds=[10])
    assert oldTask is not None and newTask is not None
    taskService.taskRemoved.emit(oldTask.taskId)
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["queued", "new", "new"]
    assert newTask.taskId in pack._activeTaskBundles

    taskService.taskRemoved.emit(newTask.taskId)
    assert [file.status for file in pack.inbox.bundleByKey(key).files] == ["new", "new", "new"]
    await pack.deactivate()

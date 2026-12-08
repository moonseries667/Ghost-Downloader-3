from __future__ import annotations

import weakref
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from app.config.cfg import cfg
from app.i18n import N
from app.models.pack import BinaryRuntime, FeaturePack, PackPage, PackServices, TaskParser
from app.models.task import Task, TaskError, TaskOptions, TaskStatus
from app.signal import Signal
from .account import TelegramAccount
from .config import telegramConfig
from .inbox import InboxBundle, ReconcileResult, TelegramInbox
from .parse import MediaBundle, groupExportedMessages, parseTelegramUrl
from .runtime import tdlRunner, tdlRuntime
from .task import TelegramTask, buildBundleTask

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget
    from app.view.cards.draft_cards import DraftCard
    from app.view.cards.task_cards import TaskCard
    from app.view.components.option_cards import OptionCard


class TelegramParser(TaskParser):
    pack: TelegramPack
    priority = 55

    def match(self, options: TaskOptions) -> bool:
        return parseTelegramUrl(options.url) is not None

    def matchPassive(self, options: TaskOptions) -> bool:
        return parseTelegramUrl(options.url) is not None

    async def parse(self, options: TaskOptions) -> Task:
        link = parseTelegramUrl(options.url)
        if link is None:
            raise TaskError("无法解析 Telegram 消息链接")
        outputFolder = options.outputFolder
        runner = self.pack.runner
        if not runner.runtime.path():
            raise TaskError("未找到 tdl，请先在设置中安装 Telegram 下载器")
        payload = await runner.exportMessages(
            link.chat,
            idRange=(max(1, link.messageId - 10), link.messageId + 10),
        )
        bundles = groupExportedMessages(payload)
        bundle = next(
            (
                bundle for bundle in bundles
                if any(item.messageId == link.messageId for item in bundle.items)
            ),
            None,
        )
        if bundle is None:
            raise TaskError("未找到目标消息 #{messageId} 的可下载媒体文件", messageId=link.messageId)
        if link.isSingle:
            item = next(
                item for item in bundle.items if item.messageId == link.messageId
            )
            bundle = replace(
                bundle,
                bundleKey=f"{bundle.chatId}:m:{item.messageId}",
                items=(item,),
                groupedId=item.groupedId,
                firstMessageId=item.messageId,
                lastMessageId=item.messageId,
                date=item.date,
                totalSize=item.size,
            )
        return buildBundleTask(
            bundle, outputFolder, chatId=bundle.chatId or link.chat, url=link.url, runner=runner,
        )


class TelegramPack(FeaturePack):
    packId = "telegram"
    capturedLinks = N("TelegramPack", "Telegram 消息链接")
    config = telegramConfig
    parsers = [TelegramParser]
    inboxChanged = Signal()

    def __init__(self, services: PackServices) -> None:
        super().__init__(services)
        coroutineRunner = getattr(services, "coroutineRunner", None)
        self.runner = tdlRunner
        self.account = TelegramAccount(coroutineRunner, self.runner)
        self.inbox = TelegramInbox()
        self.inbox.load()
        configChatId = str(telegramConfig.inboxChatId.value or "").strip()
        configChatTitle = str(telegramConfig.inboxChatTitle.value or "").strip()
        if configChatId:
            title = configChatTitle or (self.inbox.title if configChatId == self.inbox.chatId else "")
            self.inbox.setChannel(configChatId, title)
        if self.config is not None:
            self.config._account = self.account
        self._taskService = None
        self._activeTaskBundles: dict[str, tuple[str, list[int] | None]] = {}
        self._concurrencyCallback = None
        taskService = getattr(services, "taskService", None)
        if taskService is not None:
            self.bindTaskService(taskService)

    def pages(self) -> list[type[PackPage]]:
        from .page import TelegramPage
        return [TelegramPage]

    def runtimes(self) -> list[BinaryRuntime]:
        return [tdlRuntime]

    def taskCardClass(self, task: Task) -> type[TaskCard] | None:
        from .cards import TelegramTaskCard
        return TelegramTaskCard

    def draftCardClass(self, task: Task) -> type[DraftCard] | None:
        from .cards import TelegramDraftCard
        return TelegramDraftCard

    def optionCards(self, task: Task, parent: QWidget | None = None) -> list[OptionCard]:
        from app.view.components.option_cards import OutputFolderCard
        return [OutputFolderCard(parent, initial=task.outputFolder)]

    def bindTaskService(self, taskService) -> None:
        if self._taskService is taskService:
            self._syncActiveTasks()
            return
        self._unbindTaskService()
        self._taskService = taskService
        if taskService is None:
            return
        taskService.taskAdded.connect(self._onTaskAdded)
        taskService.taskStarted.connect(self._onTaskQueuedOrStarted)
        taskService.taskWaiting.connect(self._onTaskQueuedOrStarted)
        taskService.taskCompleted.connect(self._onTaskCompleted)
        taskService.taskFailed.connect(self._onTaskFailed)
        taskService.taskRemoved.connect(self._onTaskRemoved)
        packRef = weakref.ref(self)

        def onConcurrencyChanged(*_args) -> None:
            pack = packRef()
            if pack is not None:
                pack._onConcurrencyChanged()

        self._concurrencyCallback = onConcurrencyChanged
        telegramConfig.maxConcurrentTasks.valueChanged.connect(onConcurrencyChanged)
        self._syncActiveTasks()

    def _unbindTaskService(self) -> None:
        if self._concurrencyCallback is not None:
            with suppress(RuntimeError, TypeError):
                telegramConfig.maxConcurrentTasks.valueChanged.disconnect(self._concurrencyCallback)
            self._concurrencyCallback = None
        if self._taskService is not None:
            for signal, slot in (
                (self._taskService.taskAdded, self._onTaskAdded),
                (self._taskService.taskStarted, self._onTaskQueuedOrStarted),
                (self._taskService.taskWaiting, self._onTaskQueuedOrStarted),
                (self._taskService.taskCompleted, self._onTaskCompleted),
                (self._taskService.taskFailed, self._onTaskFailed),
                (self._taskService.taskRemoved, self._onTaskRemoved),
            ):
                with suppress(RuntimeError, TypeError):
                    signal.disconnect(slot)
            self._taskService = None

    async def activate(self) -> None:
        self._syncActiveTasks()
        coroutineRunner = getattr(self._services, "coroutineRunner", None)
        if tdlRuntime.path() and coroutineRunner is not None:
            coroutineRunner.post(self.account.refreshAuth)

    async def deactivate(self) -> None:
        self._unbindTaskService()

    def bindInboxChannel(self, chatId: str, title: str) -> None:
        chatId = str(chatId or "").strip()
        title = str(title or "").strip()
        self.inbox.setChannel(chatId, title)
        self.inbox.save()
        cfg.set(telegramConfig.inboxChatId, chatId)
        cfg.set(telegramConfig.inboxChatTitle, title)
        self.inboxChanged.emit()

    async def fetchInboxSync(
        self,
        chatId: str,
        limit: int = 50,
    ) -> tuple[list[MediaBundle], int]:
        targetChat = str(chatId or "").strip()
        if not targetChat:
            raise TaskError("请先绑定监听频道")
        rangeStart = self.inbox.oldestMsgId
        if rangeStart > 0:
            payload = await self.runner.exportMessages(targetChat, minMsgId=rangeStart, maxMsgId=0)
        elif self.inbox.lastMsgId > 0:
            payload = await self.runner.exportMessages(targetChat, sinceMsgId=self.inbox.lastMsgId)
        else:
            payload = await self.runner.exportMessages(targetChat, limit=limit)
        return groupExportedMessages(payload), rangeStart

    def applyInboxSync(self, bundles: list[MediaBundle], rangeStart: int) -> ReconcileResult:
        if rangeStart > 0:
            result = self.inbox.reconcileBundles(bundles, rangeStart)
        else:
            added = self.inbox.mergeBundles(bundles)
            result = ReconcileResult(addedCount=len(added), addedBundles=added)
        self.inbox.save()
        self.inboxChanged.emit()
        return result

    async def fetchOlderInbox(
        self,
        chatId: str,
        beforeMsgId: int,
        batchSize: int = 100,
    ) -> list[MediaBundle]:
        targetChat = str(chatId or "").strip()
        if not targetChat:
            raise TaskError("请先绑定监听频道")
        cursor = int(beforeMsgId) - 1
        step = max(1, int(batchSize))
        while cursor >= 1:
            windowStart = max(1, cursor - step + 1)
            payload = await self.runner.exportMessages(
                targetChat,
                minMsgId=windowStart,
                maxMsgId=cursor,
            )
            bundles = groupExportedMessages(payload)
            if bundles:
                return bundles
            cursor = windowStart - 1
        return []

    def applyOlderInbox(self, bundles: list[MediaBundle]) -> list[InboxBundle]:
        added = self.inbox.mergeBundles(bundles)
        self.inbox.save()
        self.inboxChanged.emit()
        return added

    def enqueueInboxBundle(
        self,
        bundleKey: str,
        outputFolder: Path,
        messageIds: list[int] | None = None,
    ) -> TelegramTask | None:
        bundle = self.inbox.bundleByKey(bundleKey)
        if bundle is None:
            return None
        activeFiles = bundle.activeFiles
        if not activeFiles:
            return None
        if messageIds is not None:
            wanted = set(messageIds)
            chosenFiles = [file for file in activeFiles if file.messageId in wanted]
            if not chosenFiles:
                return None
        else:
            chosenFiles = [file for file in activeFiles if file.status == "new"] or activeFiles
        chosenIds = [file.messageId for file in chosenFiles]
        keyChatId = bundleKey.partition(":")[0]
        chatId = bundle.chatId or keyChatId or self.inbox.chatId
        task = buildBundleTask(
            bundle,
            Path(outputFolder),
            chatId=chatId,
            runner=self.runner,
            messageIds=chosenIds,
        )
        if hasattr(self, "addTask") and self.addTask(task) is False:
            return None
        if self._markQueuedFiles(bundleKey, chosenIds):
            self.inbox.save()
            self.inboxChanged.emit()
        self._trackTask(task)
        return task

    def _trackTask(self, task: Task) -> list[int] | None:
        if not isinstance(task, TelegramTask) or not task.bundleKey:
            return None
        if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            self._activeTaskBundles.pop(task.taskId, None)
            return None
        hasMessageFiles = any(file.messageId > 0 for file in task.files)
        messageIds = (
            [file.messageId for file in task.files if file.selected and not file.completed and file.messageId > 0]
            if hasMessageFiles
            else None
        )
        self._activeTaskBundles[task.taskId] = (task.bundleKey, messageIds)
        return messageIds

    def _syncActiveTasks(self) -> None:
        if self._taskService is None:
            return
        for task in self._taskService.tasks:
            self._trackTask(task)

    def _onTaskAdded(self, task: Task) -> None:
        self._trackTask(task)

    def _onTaskQueuedOrStarted(self, task: Task) -> None:
        if not isinstance(task, TelegramTask) or not task.bundleKey:
            return
        messageIds = self._trackTask(task)
        if self._markQueuedFiles(task.bundleKey, messageIds):
            self.inbox.save()
            self.inboxChanged.emit()

    def _onTaskRemoved(self, taskId: str) -> None:
        entry = self._activeTaskBundles.pop(taskId, None)
        if entry is None:
            return
        bundleKey, messageIds = entry
        if self._revertQueuedFiles(bundleKey, messageIds):
            self.inbox.save()
            self.inboxChanged.emit()

    def _onConcurrencyChanged(self) -> None:
        if self._taskService is not None:
            self._taskService.rebalance()

    def _isMessageActiveInOtherTask(self, bundleKey: str, messageId: int) -> bool:
        for otherKey, otherIds in self._activeTaskBundles.values():
            if otherKey != bundleKey:
                continue
            if otherIds is None or messageId in otherIds:
                return True
        return False

    def _markQueuedFiles(self, bundleKey: str, messageIds: list[int] | None) -> bool:
        bundle = self.inbox.bundleByKey(bundleKey)
        if bundle is None:
            return False
        targetIds = set(messageIds) if messageIds is not None else None
        changed = False
        for file in bundle.files:
            if file.isDeleted or file.status == "completed":
                continue
            if targetIds is not None and file.messageId not in targetIds:
                continue
            if file.status != "queued":
                file.status = "queued"
                changed = True
        return changed

    def _revertQueuedFiles(self, bundleKey: str, messageIds: list[int] | None) -> bool:
        bundle = self.inbox.bundleByKey(bundleKey)
        if bundle is None:
            return False
        targetIds = set(messageIds) if messageIds is not None else None
        changed = False
        for file in bundle.files:
            if file.isDeleted or file.status != "queued":
                continue
            if targetIds is not None and file.messageId not in targetIds:
                continue
            if self._isMessageActiveInOtherTask(bundleKey, file.messageId):
                continue
            file.status = "new"
            changed = True
        return changed

    def _onTaskCompleted(self, task: Task) -> None:
        if not isinstance(task, TelegramTask) or not task.bundleKey:
            return
        self._activeTaskBundles.pop(task.taskId, None)
        bundle = self.inbox.bundleByKey(task.bundleKey)
        if bundle is None:
            return
        hasMessageFiles = any(file.messageId > 0 for file in task.files)
        if not hasMessageFiles:
            self.markBundleCompleted(task.bundleKey)
            return

        completedIds = {file.messageId for file in task.files if file.completed and file.messageId > 0}
        if not completedIds:
            completedIds = {file.messageId for file in task.files if file.selected and file.messageId > 0}
        deselectedIds = {
            file.messageId for file in task.files if not file.selected and not file.completed and file.messageId > 0
        }
        changed = False
        for file in bundle.files:
            if file.isDeleted:
                continue
            if file.messageId in completedIds and file.status != "completed":
                file.status = "completed"
                changed = True
            elif (
                file.messageId in deselectedIds
                and file.status == "queued"
                and not self._isMessageActiveInOtherTask(task.bundleKey, file.messageId)
            ):
                file.status = "new"
                changed = True
        if changed:
            self.inbox.save()
            self.inboxChanged.emit()

    def _onTaskFailed(self, task: Task) -> None:
        if not isinstance(task, TelegramTask) or not task.bundleKey:
            return
        tracked = self._activeTaskBundles.pop(task.taskId, None)
        bundle = self.inbox.bundleByKey(task.bundleKey)
        if bundle is None:
            return
        hasMessageFiles = any(file.messageId > 0 for file in task.files)
        completedIds = {file.messageId for file in task.files if file.completed and file.messageId > 0}
        pendingIds = [
            file.messageId for file in task.files if not file.completed and file.messageId > 0
        ]
        changed = False
        if completedIds:
            for file in bundle.files:
                if not file.isDeleted and file.messageId in completedIds and file.status != "completed":
                    file.status = "completed"
                    changed = True
        revertIds = pendingIds if hasMessageFiles else (tracked[1] if tracked is not None else None)
        if self._revertQueuedFiles(task.bundleKey, revertIds):
            changed = True
        if changed:
            self.inbox.save()
            self.inboxChanged.emit()

    def setInboxBundleStatus(
        self,
        bundleKey: str,
        status: str,
        messageIds: list[int] | None = None,
    ) -> bool:
        if not self.inbox.markFilesStatus(bundleKey, messageIds, status):
            return False
        self.inbox.save()
        self.inboxChanged.emit()
        return True

    def markBundleCompleted(
        self,
        bundleKey: str,
        messageIds: list[int] | None = None,
    ) -> bool:
        return self.setInboxBundleStatus(bundleKey, "completed", messageIds)

    def removeInboxBundle(self, bundleKey: str) -> bool:
        if not self.inbox.removeBundle(bundleKey):
            return False
        self.inbox.save()
        self.inboxChanged.emit()
        return True

    def clearFinishedInboxBundles(self) -> int:
        removed = self.inbox.clearFinishedBundles()
        if removed > 0:
            self.inbox.save()
            self.inboxChanged.emit()
        return removed

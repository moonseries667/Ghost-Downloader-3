from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from loguru import logger

from app.config.paths import APP_DATA_DIR
from .parse import ExportedMediaItem, MediaBundle

INBOX_STATUSES = ("new", "queued", "completed", "skipped")
PROTECTED_STATUSES = ("queued", "completed")


@dataclass
class InboxFile:
    messageId: int
    fileName: str
    size: int = 0
    status: str = "new"
    isDeleted: bool = False
    rawMessage: dict = field(default_factory=dict)

    @classmethod
    def fromItem(cls, item: ExportedMediaItem) -> InboxFile:
        return cls(
            messageId=item.messageId,
            fileName=item.fileName,
            size=item.size,
            status="new",
            isDeleted=False,
            rawMessage=dict(item.rawMessage),
        )

    @classmethod
    def fromDict(cls, data: dict) -> InboxFile:
        status = str(data.get("status", "new"))
        if status not in INBOX_STATUSES:
            raise ValueError(f"未知收件箱文件状态: {status}")
        return cls(
            messageId=int(data["messageId"]),
            fileName=str(data["fileName"]),
            size=int(data.get("size", 0)),
            status=status,
            isDeleted=bool(data.get("isDeleted", False)),
            rawMessage=dict(data.get("rawMessage") or {}),
        )

    def toDict(self) -> dict:
        return {
            "messageId": self.messageId,
            "fileName": self.fileName,
            "size": self.size,
            "status": self.status,
            "isDeleted": self.isDeleted,
            "rawMessage": self.rawMessage,
        }


@dataclass
class InboxBundle:
    bundleKey: str
    firstMessageId: int
    lastMessageId: int
    date: int
    caption: str
    chatId: str = ""
    groupedId: str = ""
    files: list[InboxFile] = field(default_factory=list)
    _legacyTotalSize: int = field(default=0, repr=False)

    @property
    def fileNames(self) -> list[str]:
        return [file.fileName for file in self.files]

    @property
    def fileSizes(self) -> list[int]:
        return [file.size for file in self.files]

    @property
    def messageIds(self) -> list[int]:
        return [file.messageId for file in self.files]

    @property
    def rawMessages(self) -> list[dict]:
        return [file.rawMessage for file in self.files]

    @property
    def totalSize(self) -> int:
        size = sum(file.size for file in self.files)
        return size if size > 0 else self._legacyTotalSize

    @property
    def activeTotalSize(self) -> int:
        size = sum(file.size for file in self.files if not file.isDeleted)
        if size > 0:
            return size
        return 0 if self.isSourceDeleted else self._legacyTotalSize

    @property
    def status(self) -> str:
        if any(not file.isDeleted and file.status == "queued" for file in self.files):
            return "queued"
        if any(not file.isDeleted and file.status == "new" for file in self.files):
            return "new"
        if any(not file.isDeleted and file.status == "skipped" for file in self.files):
            return "skipped"
        if any(file.status == "completed" for file in self.files):
            return "completed"
        return "new"

    @property
    def isSourceDeleted(self) -> bool:
        return bool(self.files) and all(file.isDeleted for file in self.files)

    @property
    def hasDeletedFiles(self) -> bool:
        return any(file.isDeleted for file in self.files)

    @property
    def activeFiles(self) -> list[InboxFile]:
        return [file for file in self.files if not file.isDeleted]

    @property
    def pendingFiles(self) -> list[InboxFile]:
        return [file for file in self.files if not file.isDeleted and file.status == "new"]

    @property
    def completedCount(self) -> int:
        return sum(1 for file in self.files if file.status == "completed")

    @property
    def queuedCount(self) -> int:
        return sum(1 for file in self.files if not file.isDeleted and file.status == "queued")

    @property
    def totalFileCount(self) -> int:
        return len(self.files)

    @property
    def isPartialCompleted(self) -> bool:
        return self.completedCount > 0 and any(
            not file.isDeleted and file.status == "new" for file in self.files
        )

    @property
    def isPartialQueued(self) -> bool:
        return self.queuedCount > 0 and any(
            not file.isDeleted and file.status == "new" for file in self.files
        )

    @classmethod
    def fromBundle(cls, bundle: MediaBundle) -> InboxBundle:
        return cls(
            bundleKey=bundle.bundleKey,
            firstMessageId=bundle.firstMessageId,
            lastMessageId=bundle.lastMessageId,
            date=bundle.date,
            caption=bundle.caption,
            chatId=bundle.chatId,
            groupedId=bundle.groupedId,
            files=[InboxFile.fromItem(item) for item in bundle.items],
        )

    @classmethod
    def fromDict(cls, data: dict) -> InboxBundle:
        bundleKey = str(data["bundleKey"])
        chatId = str(data.get("chatId") or bundleKey.partition(":")[0])
        firstMessageId = int(data["firstMessageId"])
        lastMessageId = int(data["lastMessageId"])
        if "files" in data:
            files = [InboxFile.fromDict(item) for item in data.get("files") or []]
            legacyTotalSize = 0
        else:
            files, legacyTotalSize = parseLegacyFiles(data, firstMessageId)
        return cls(
            bundleKey=bundleKey,
            firstMessageId=firstMessageId,
            lastMessageId=lastMessageId,
            date=int(data["date"]),
            caption=str(data["caption"]),
            chatId=chatId,
            groupedId=str(data.get("groupedId") or ""),
            files=files,
            _legacyTotalSize=legacyTotalSize,
        )

    def toDict(self) -> dict:
        return {
            "bundleKey": self.bundleKey,
            "firstMessageId": self.firstMessageId,
            "lastMessageId": self.lastMessageId,
            "date": self.date,
            "caption": self.caption,
            "chatId": self.chatId,
            "groupedId": self.groupedId,
            "files": [file.toDict() for file in self.files],
        }


@dataclass
class ReconcileResult:
    addedCount: int = 0
    updatedCount: int = 0
    removedCount: int = 0
    markedDeletedCount: int = 0
    removedFileCount: int = 0
    addedBundles: list[InboxBundle] = field(default_factory=list)


def parseLegacyFiles(data: dict, firstMessageId: int) -> tuple[list[InboxFile], int]:
    status = str(data["status"])
    if status not in INBOX_STATUSES:
        raise ValueError(f"未知收件箱状态: {status}")
    fileNames = [str(name) for name in data.get("fileNames") or []]
    fileSizes = [int(size) for size in data.get("fileSizes") or []]
    messageIds = [int(messageId) for messageId in data.get("messageIds") or []]
    rawMessages = [dict(message) for message in data.get("rawMessages") or []]
    rawTotalSize = int(data.get("totalSize", 0))
    count = max(len(fileNames), len(messageIds), len(rawMessages), len(fileSizes))
    files: list[InboxFile] = []
    for index in range(count):
        rawMessage = rawMessages[index] if index < len(rawMessages) else {}
        if index < len(messageIds):
            messageId = messageIds[index]
        else:
            messageId = int(rawMessage.get("id", rawMessage.get("ID", firstMessageId + index)))
        fileName = fileNames[index] if index < len(fileNames) else str(messageId)
        if index < len(fileSizes):
            size = fileSizes[index]
        else:
            size = rawTotalSize if count == 1 else 0
        files.append(InboxFile(
            messageId=messageId,
            fileName=fileName,
            size=size,
            status=status,
            isDeleted=False,
            rawMessage=rawMessage,
        ))
    legacyTotalSize = rawTotalSize if (not fileSizes and count != 1 and rawTotalSize > 0) else 0
    return files, legacyTotalSize


def isMessageInRange(messageId: int, rangeStart: int, rangeEnd: int | None) -> bool:
    if messageId < rangeStart:
        return False
    return rangeEnd is None or messageId <= rangeEnd


def updateBundleBounds(bundle: InboxBundle) -> None:
    bundle.files.sort(key=lambda file: file.messageId)
    if bundle.files:
        bundle.firstMessageId = bundle.files[0].messageId
        bundle.lastMessageId = bundle.files[-1].messageId


def reconcileMissingFile(
    file: InboxFile,
    rangeStart: int,
    rangeEnd: int | None,
    result: ReconcileResult,
) -> tuple[InboxFile | None, bool]:
    if not isMessageInRange(file.messageId, rangeStart, rangeEnd):
        return file, False
    if file.status not in PROTECTED_STATUSES:
        result.removedFileCount += 1
        return None, True
    changed = not file.isDeleted
    if changed:
        result.markedDeletedCount += 1
    return InboxFile(
        messageId=file.messageId,
        fileName=file.fileName,
        size=file.size,
        status=file.status,
        isDeleted=True,
        rawMessage=dict(file.rawMessage),
    ), changed


class TelegramInbox:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else Path(APP_DATA_DIR) / "telegram_inbox.json"
        self._chatId = ""
        self._title = ""
        self._lastMsgId = 0
        self._bundles: list[InboxBundle] = []
        self._dismissedMessageIds: set[int] = set()

    @property
    def chatId(self) -> str:
        return self._chatId

    @property
    def title(self) -> str:
        return self._title

    @property
    def lastMsgId(self) -> int:
        return self._lastMsgId

    @property
    def oldestMsgId(self) -> int:
        if not self._bundles:
            return 0
        return min(bundle.firstMessageId for bundle in self._bundles)

    @property
    def bundles(self) -> list[InboxBundle]:
        return list(self._bundles)

    @property
    def dismissedMessageIds(self) -> set[int]:
        return set(self._dismissedMessageIds)

    def toDict(self) -> dict:
        return {
            "chatId": self._chatId,
            "title": self._title,
            "lastMsgId": self._lastMsgId,
            "dismissedMessageIds": sorted(self._dismissedMessageIds),
            "bundles": [bundle.toDict() for bundle in self._bundles],
        }

    def load(self) -> None:
        if not self.path.exists():
            self._clearState()
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("收件箱 JSON 顶层不是对象")
            bundles = [InboxBundle.fromDict(item) for item in data.get("bundles") or []]
            chatId = str(data.get("chatId", ""))
            title = str(data.get("title", ""))
            lastMsgId = int(data.get("lastMsgId", 0))
            dismissedMessageIds = {int(mid) for mid in data.get("dismissedMessageIds") or []}
        except (OSError, ValueError, TypeError, KeyError) as error:
            logger.warning("读取 Telegram 收件箱失败, 已清空为空状态: {}", error)
            self._clearState()
            return
        self._chatId = chatId
        self._title = title
        self._lastMsgId = lastMsgId
        self._bundles = bundles
        self._dismissedMessageIds = dismissedMessageIds

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            temporary.write_text(
                json.dumps(self.toDict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise

    def setChannel(self, chatId: str, title: str) -> None:
        chatId = str(chatId)
        if chatId != self._chatId:
            self._chatId = chatId
            self._title = str(title)
            self._lastMsgId = 0
            self._bundles = []
            self._dismissedMessageIds = set()
            return
        self._title = str(title)

    def _filterDismissed(self, bundles: list[MediaBundle]) -> list[MediaBundle]:
        if not self._dismissedMessageIds:
            return bundles
        filtered: list[MediaBundle] = []
        for bundle in bundles:
            keptItems = tuple(
                item for item in bundle.items if item.messageId not in self._dismissedMessageIds
            )
            if not keptItems:
                continue
            if len(keptItems) == len(bundle.items):
                filtered.append(bundle)
            else:
                filtered.append(replace(
                    bundle,
                    items=keptItems,
                    firstMessageId=keptItems[0].messageId,
                    lastMessageId=keptItems[-1].messageId,
                    totalSize=sum(item.size for item in keptItems),
                ))
        return filtered

    def mergeBundles(self, bundles: list[MediaBundle]) -> list[InboxBundle]:
        byKey = {bundle.bundleKey: bundle for bundle in self._bundles}
        added: list[InboxBundle] = []
        highest = max([self._lastMsgId, *(bundle.lastMessageId for bundle in bundles)])
        for bundle in self._filterDismissed(bundles):
            existing = byKey.get(bundle.bundleKey)
            if existing is None:
                inboxBundle = InboxBundle.fromBundle(bundle)
                byKey[bundle.bundleKey] = inboxBundle
                self._bundles.append(inboxBundle)
                added.append(inboxBundle)
                continue
            existingIds = {file.messageId for file in existing.files}
            changed = False
            for item in bundle.items:
                if item.messageId in existingIds:
                    continue
                existing.files.append(InboxFile.fromItem(item))
                existingIds.add(item.messageId)
                changed = True
            if changed:
                updateBundleBounds(existing)
                if not existing.caption and bundle.caption:
                    existing.caption = bundle.caption
                if not existing.date and bundle.date:
                    existing.date = bundle.date
                existing._legacyTotalSize = 0
        self._lastMsgId = highest
        self._bundles.sort(key=lambda bundle: bundle.firstMessageId)
        return added

    def reconcileBundles(
        self,
        bundles: list[MediaBundle],
        rangeStart: int,
        rangeEnd: int | None = None,
    ) -> ReconcileResult:
        highest = max([self._lastMsgId, *(bundle.lastMessageId for bundle in bundles)])
        filteredBundles = self._filterDismissed(bundles)
        incomingByKey = {bundle.bundleKey: bundle for bundle in filteredBundles}
        nextBundles: list[InboxBundle] = []
        seenKeys: set[str] = set()
        result = ReconcileResult()

        for existing in self._bundles:
            overlaps = (
                existing.lastMessageId >= rangeStart
                and (rangeEnd is None or existing.firstMessageId <= rangeEnd)
            )
            incoming = incomingByKey.get(existing.bundleKey)
            if not overlaps and incoming is None:
                nextBundles.append(existing)
                seenKeys.add(existing.bundleKey)
                continue

            seenKeys.add(existing.bundleKey)
            if incoming is not None:
                changed = self._reconcilePresentBundle(existing, incoming, rangeStart, rangeEnd, result)
            else:
                changed = self._reconcileMissingBundle(existing, rangeStart, rangeEnd, result)

            if not existing.files:
                result.removedCount += 1
                continue
            nextBundles.append(existing)
            if changed:
                result.updatedCount += 1

        for bundle in filteredBundles:
            if bundle.bundleKey in seenKeys:
                continue
            seenKeys.add(bundle.bundleKey)
            inboxBundle = InboxBundle.fromBundle(bundle)
            nextBundles.append(inboxBundle)
            result.addedBundles.append(inboxBundle)
            result.addedCount += 1

        self._lastMsgId = highest
        nextBundles.sort(key=lambda bundle: bundle.firstMessageId)
        self._bundles = nextBundles
        return result

    def _reconcilePresentBundle(
        self,
        existing: InboxBundle,
        incoming: MediaBundle,
        rangeStart: int,
        rangeEnd: int | None,
        result: ReconcileResult,
    ) -> bool:
        changed = existing.caption != incoming.caption or existing.date != incoming.date
        incomingItems = {item.messageId: item for item in incoming.items}
        updatedFiles: list[InboxFile] = []

        for file in existing.files:
            item = incomingItems.pop(file.messageId, None)
            if item is not None:
                rawMessage = dict(item.rawMessage)
                if (
                    file.fileName != item.fileName
                    or file.size != item.size
                    or file.rawMessage != rawMessage
                    or file.isDeleted
                ):
                    changed = True
                updatedFiles.append(InboxFile(
                    messageId=file.messageId,
                    fileName=item.fileName,
                    size=item.size,
                    status=file.status,
                    isDeleted=False,
                    rawMessage=rawMessage,
                ))
            else:
                kept, fileChanged = reconcileMissingFile(file, rangeStart, rangeEnd, result)
                if kept is not None:
                    updatedFiles.append(kept)
                if fileChanged:
                    changed = True

        for item in incoming.items:
            if item.messageId in incomingItems:
                updatedFiles.append(InboxFile.fromItem(item))
                changed = True

        existing.caption = incoming.caption
        existing.date = incoming.date
        existing.chatId = incoming.chatId or existing.chatId
        existing.groupedId = incoming.groupedId or existing.groupedId
        existing.files = updatedFiles
        existing._legacyTotalSize = 0
        updateBundleBounds(existing)
        return changed

    def _reconcileMissingBundle(
        self,
        existing: InboxBundle,
        rangeStart: int,
        rangeEnd: int | None,
        result: ReconcileResult,
    ) -> bool:
        changed = False
        keptFiles: list[InboxFile] = []
        for file in existing.files:
            kept, fileChanged = reconcileMissingFile(file, rangeStart, rangeEnd, result)
            if kept is not None:
                keptFiles.append(kept)
            if fileChanged:
                changed = True
        existing.files = keptFiles
        updateBundleBounds(existing)
        return changed

    def markFilesStatus(
        self,
        bundleKey: str,
        messageIds: list[int] | None,
        status: str,
    ) -> bool:
        if status not in INBOX_STATUSES:
            return False
        bundle = self.bundleByKey(bundleKey)
        if bundle is None:
            return False
        matched = False
        if messageIds is not None:
            targetIds = set(messageIds)
            for file in bundle.files:
                if not file.isDeleted and file.messageId in targetIds:
                    file.status = status
                    matched = True
            return matched

        if status == "skipped":
            for file in bundle.files:
                if not file.isDeleted and file.status == "new":
                    file.status = "skipped"
                    matched = True
            return matched
        if status == "new":
            for file in bundle.files:
                if not file.isDeleted and file.status == "skipped":
                    file.status = "new"
                    matched = True
            return matched

        for file in bundle.files:
            if not file.isDeleted:
                file.status = status
                matched = True
        return matched

    def removeBundle(self, bundleKey: str) -> bool:
        for index, bundle in enumerate(self._bundles):
            if bundle.bundleKey == bundleKey:
                removed = self._bundles.pop(index)
                self._dismissedMessageIds.update(removed.messageIds)
                return True
        return False

    def clearFinishedBundles(self) -> int:
        kept: list[InboxBundle] = []
        removed = 0
        for bundle in self._bundles:
            hasPendingOrSkipped = any(
                not file.isDeleted and file.status in ("new", "skipped", "queued")
                for file in bundle.files
            )
            isCompleted = bundle.status == "completed" and not hasPendingOrSkipped
            if bundle.isSourceDeleted or isCompleted:
                self._dismissedMessageIds.update(bundle.messageIds)
                removed += 1
            else:
                kept.append(bundle)
        self._bundles = kept
        return removed

    def pendingBundles(self) -> list[InboxBundle]:
        return [bundle for bundle in self._bundles if bundle.pendingFiles]

    def bundleByKey(self, key: str) -> InboxBundle | None:
        for bundle in self._bundles:
            if bundle.bundleKey == key:
                return bundle
        return None

    def _clearState(self) -> None:
        self._chatId = ""
        self._title = ""
        self._lastMsgId = 0
        self._bundles = []
        self._dismissedMessageIds = set()

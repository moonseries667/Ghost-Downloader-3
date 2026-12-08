from __future__ import annotations

import json
from pathlib import Path

import pytest

from telegram_pack.inbox import InboxBundle, InboxFile, TelegramInbox
from telegram_pack.parse import ExportedMediaItem, MediaBundle


def buildItem(messageId: int, fileName: str = "video.mp4", size: int = 1024) -> ExportedMediaItem:
    return ExportedMediaItem(
        messageId=messageId,
        fileName=fileName,
        size=size,
        groupedId="",
        date=1_700_000_000 + messageId,
        text="",
        rawMessage={
            "id": messageId,
            "message": "",
            "media": {"document": {"attributes": [{"file_name": fileName}]}},
        },
    )


def buildBundle(
    firstMessageId: int,
    lastMessageId: int,
    fileName: str = "video.mp4",
    *,
    groupedId: str = "",
) -> MediaBundle:
    items = tuple(
        buildItem(messageId, fileName, size=1000 + messageId)
        for messageId in range(firstMessageId, lastMessageId + 1)
    )
    key = f"100:g:{groupedId}" if groupedId else f"100:m:{firstMessageId}"
    return MediaBundle(
        bundleKey=key,
        chatId="100",
        groupedId=groupedId,
        firstMessageId=firstMessageId,
        lastMessageId=lastMessageId,
        date=1_700_000_000 + firstMessageId,
        caption="",
        items=items,
        totalSize=sum(item.size for item in items),
    )


def test_save_then_load_keeps_state_and_raw_messages(tmp_path: Path):
    path = tmp_path / "telegram_inbox.json"
    inbox = TelegramInbox(path)
    inbox.setChannel("-1001", "私密频道")
    inbox.mergeBundles([buildBundle(10, 12, groupedId="900"), buildBundle(13, 15)])
    inbox.markFilesStatus("100:g:900", None, "queued")
    inbox.save()

    assert sorted(item.name for item in tmp_path.iterdir()) == ["telegram_inbox.json"]

    loaded = TelegramInbox(path)
    loaded.load()

    assert loaded.chatId == "-1001"
    assert loaded.title == "私密频道"
    assert loaded.lastMsgId == 15
    assert [bundle.bundleKey for bundle in loaded.bundles] == ["100:g:900", "100:m:13"]
    assert [bundle.status for bundle in loaded.bundles] == ["queued", "new"]
    first = loaded.bundleByKey("100:g:900")
    assert first.messageIds == [10, 11, 12]
    assert first.fileSizes == [1010, 1011, 1012]
    assert first.groupedId == "900"
    assert first.rawMessages[0]["id"] == 10


def test_load_legacy_json_without_file_sizes_and_grouped_id(tmp_path: Path):
    path = tmp_path / "telegram_inbox.json"
    path.write_text(json.dumps({
        "chatId": "-1001",
        "title": "旧版频道",
        "lastMsgId": 10,
        "bundles": [{
            "bundleKey": "100:m:10",
            "firstMessageId": 10,
            "lastMessageId": 10,
            "date": 1_700_000_010,
            "caption": "旧数据",
            "fileNames": ["clip.mp4"],
            "totalSize": 4096,
            "status": "new",
            "messageIds": [10],
            "rawMessages": [{"id": 10}],
        }],
    }), encoding="utf-8")

    inbox = TelegramInbox(path)
    inbox.load()

    bundle = inbox.bundleByKey("100:m:10")
    assert bundle is not None
    assert bundle.fileSizes == [4096]
    assert bundle.groupedId == ""
    assert bundle.totalSize == 4096


def test_load_legacy_multi_file_json_without_file_sizes(tmp_path: Path):
    path = tmp_path / "telegram_inbox.json"
    path.write_text(json.dumps({
        "chatId": "-1001",
        "title": "旧版频道",
        "lastMsgId": 11,
        "bundles": [{
            "bundleKey": "100:g:55",
            "firstMessageId": 10,
            "lastMessageId": 11,
            "date": 1_700_000_010,
            "caption": "旧相册",
            "fileNames": ["a.mp4", "b.mp4"],
            "totalSize": 8192,
            "status": "completed",
            "messageIds": [10, 11],
            "rawMessages": [{"id": 10}, {"id": 11}],
        }],
    }), encoding="utf-8")

    inbox = TelegramInbox(path)
    inbox.load()

    bundle = inbox.bundleByKey("100:g:55")
    assert bundle is not None
    assert bundle.fileSizes == [0, 0]
    assert bundle.totalSize == 8192
    assert bundle.status == "completed"


@pytest.mark.parametrize(
    "content",
    ["{not json", json.dumps({"bundles": 3}), json.dumps([1, 2])],
)
def test_load_broken_json_clears_state(tmp_path: Path, content: str):
    path = tmp_path / "telegram_inbox.json"
    path.write_text(content, encoding="utf-8")
    inbox = TelegramInbox(path)
    inbox.setChannel("-1001", "旧频道")

    inbox.load()

    assert inbox.chatId == ""
    assert inbox.lastMsgId == 0
    assert inbox.bundles == []


def test_merge_sets_high_watermark(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")

    added = inbox.mergeBundles([buildBundle(10, 20)])

    assert inbox.lastMsgId == 20
    assert [bundle.bundleKey for bundle in added] == ["100:m:10"]
    assert [bundle.status for bundle in added] == ["new"]
    assert inbox.pendingBundles() == added


def test_merge_keeps_marked_status_and_adds_new(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.mergeBundles([buildBundle(10, 14), buildBundle(15, 20)])
    inbox.markFilesStatus("100:m:10", None, "queued")
    inbox.markFilesStatus("100:m:15", None, "completed")

    added = inbox.mergeBundles([buildBundle(15, 20), buildBundle(21, 25), buildBundle(10, 14)])

    assert inbox.lastMsgId == 25
    assert [bundle.bundleKey for bundle in added] == ["100:m:21"]
    assert inbox.bundleByKey("100:m:10").status == "queued"
    assert inbox.bundleByKey("100:m:15").status == "completed"
    assert [bundle.bundleKey for bundle in inbox.pendingBundles()] == ["100:m:21"]


def test_merge_lower_watermark_keeps_last_msg_id(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.mergeBundles([buildBundle(20, 30)])

    added = inbox.mergeBundles([buildBundle(10, 15)])

    assert inbox.lastMsgId == 30
    assert [bundle.bundleKey for bundle in added] == ["100:m:10"]
    assert [bundle.bundleKey for bundle in inbox.bundles] == ["100:m:10", "100:m:20"]


def test_set_channel_resets_state_on_channel_change(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.setChannel("-1001", "旧频道")
    inbox.mergeBundles([buildBundle(10, 20)])

    inbox.setChannel("-1002", "新频道")

    assert inbox.chatId == "-1002"
    assert inbox.title == "新频道"
    assert inbox.lastMsgId == 0
    assert inbox.bundles == []


def test_set_channel_keeps_state_on_same_channel(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.setChannel("-1001", "旧标题")
    inbox.mergeBundles([buildBundle(10, 20)])

    inbox.setChannel("-1001", "新标题")

    assert inbox.title == "新标题"
    assert inbox.lastMsgId == 20
    assert [bundle.bundleKey for bundle in inbox.bundles] == ["100:m:10"]


def test_mark_status_rejects_unknown_key_or_status(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.mergeBundles([buildBundle(10, 12)])

    assert inbox.markFilesStatus("100:m:10", None, "unknown") is False
    assert inbox.markFilesStatus("missing", None, "new") is False
    assert inbox.bundleByKey("100:m:10").status == "new"


def test_bundle_derived_properties_and_status_priority():
    bundle = InboxBundle(
        bundleKey="100:g:1",
        firstMessageId=10,
        lastMessageId=13,
        date=100,
        caption="album",
        files=[
            InboxFile(10, "a.mp4", 100, status="completed", isDeleted=False),
            InboxFile(11, "b.mp4", 200, status="queued", isDeleted=False),
            InboxFile(12, "c.mp4", 300, status="new", isDeleted=False),
            InboxFile(13, "d.mp4", 400, status="skipped", isDeleted=True),
        ],
    )
    assert bundle.status == "queued"
    assert bundle.totalSize == 1000
    assert bundle.activeTotalSize == 600
    assert bundle.totalFileCount == 4
    assert len(bundle.activeFiles) == 3
    assert [file.messageId for file in bundle.pendingFiles] == [12]
    assert bundle.completedCount == 1
    assert bundle.queuedCount == 1
    assert bundle.isPartialCompleted is True
    assert bundle.isPartialQueued is True
    assert bundle.hasDeletedFiles is True
    assert bundle.isSourceDeleted is False

    bundle.files[1].status = "completed"
    assert bundle.status == "new"
    bundle.files[2].status = "skipped"
    assert bundle.status == "skipped"
    bundle.files[2].isDeleted = True
    assert bundle.status == "completed"
    bundle.files[0].isDeleted = True
    bundle.files[1].isDeleted = True
    assert bundle.isSourceDeleted is True
    assert bundle.status == "completed"
    assert bundle.activeTotalSize == 0

    skippedOnly = InboxBundle(
        bundleKey="100:m:20",
        firstMessageId=20,
        lastMessageId=20,
        date=100,
        caption="",
        files=[InboxFile(20, "x.mp4", 50, status="skipped")],
    )
    assert skippedOnly.status == "skipped"


def test_reconcile_bundles_handles_present_missing_partial_and_added(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    assert inbox.oldestMsgId == 0
    inbox.mergeBundles([
        buildBundle(5, 5, fileName="older.mp4"),
        buildBundle(10, 13, groupedId="900"),
        buildBundle(20, 21, groupedId="901"),
        buildBundle(30, 30, fileName="gone_new.mp4"),
    ])
    assert inbox.oldestMsgId == 5

    # 10: completed (missing -> isDeleted=True); 11: new (missing -> removed); 12: queued (still exists -> refreshed)
    inbox.markFilesStatus("100:g:900", [10], "completed")
    inbox.markFilesStatus("100:g:900", [12], "queued")
    inbox.markFilesStatus("100:g:901", [20], "completed")

    updatedAlbum = MediaBundle(
        bundleKey="100:g:900",
        chatId="100",
        groupedId="900",
        firstMessageId=12,
        lastMessageId=14,
        date=1_700_000_999,
        caption="新标题",
        items=(
            buildItem(12, "renamed.mp4", size=2222),
            buildItem(13, "video.mp4", size=1013),
            buildItem(14, "added.mp4", size=1014),
        ),
        totalSize=4249,
    )
    brandNew = buildBundle(40, 40, fileName="fresh.mp4")

    result = inbox.reconcileBundles([updatedAlbum, brandNew], rangeStart=10)

    assert result.addedCount == 1
    assert [b.bundleKey for b in result.addedBundles] == ["100:m:40"]
    assert result.updatedCount == 2
    assert result.removedCount == 1
    assert result.markedDeletedCount == 2
    assert result.removedFileCount == 3
    assert inbox.lastMsgId == 40
    assert inbox.bundleByKey("100:m:5") is not None
    assert inbox.bundleByKey("100:m:30") is None

    album = inbox.bundleByKey("100:g:900")
    assert album is not None
    assert album.caption == "新标题"
    assert album.messageIds == [10, 12, 13, 14]
    assert album.firstMessageId == 10
    assert album.lastMessageId == 14
    byId = {file.messageId: file for file in album.files}
    assert byId[10].isDeleted is True and byId[10].status == "completed"
    assert byId[12].fileName == "renamed.mp4" and byId[12].size == 2222 and byId[12].status == "queued"
    assert byId[14].status == "new"

    partialGone = inbox.bundleByKey("100:g:901")
    assert partialGone is not None
    assert partialGone.messageIds == [20]
    assert partialGone.isSourceDeleted is True


def test_merge_fills_missing_items_into_existing_bundle_and_skips_safely(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.mergeBundles([buildBundle(11, 12, groupedId="77")])
    inbox.markFilesStatus("100:g:77", [11], "completed")
    inbox.markFilesStatus("100:g:77", [12], "queued")

    added = inbox.mergeBundles([buildBundle(10, 12, groupedId="77")])

    assert added == []
    bundle = inbox.bundleByKey("100:g:77")
    assert bundle.messageIds == [10, 11, 12]
    assert bundle.firstMessageId == 10
    assert [file.status for file in bundle.files] == ["new", "completed", "queued"]
    assert [b.bundleKey for b in inbox.pendingBundles()] == ["100:g:77"]

    # 整组跳过仅跳过未删 new，不覆盖 completed/queued；恢复待下载仅恢复 skipped
    assert inbox.markFilesStatus("100:g:77", None, "skipped") is True
    assert [file.status for file in bundle.files] == ["skipped", "completed", "queued"]
    assert inbox.markFilesStatus("100:g:77", None, "new") is True
    assert [file.status for file in bundle.files] == ["new", "completed", "queued"]


def test_remove_and_clear_finished_bundles(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.mergeBundles([
        buildBundle(10, 10, fileName="done.mp4"),
        buildBundle(11, 11, fileName="active.mp4"),
        buildBundle(12, 12, fileName="deleted.mp4"),
        buildBundle(13, 13, fileName="extra.mp4"),
    ])
    inbox.markFilesStatus("100:m:10", [10], "completed")
    inbox.markFilesStatus("100:m:12", [12], "queued")
    inbox.bundleByKey("100:m:12").files[0].isDeleted = True

    assert inbox.removeBundle("100:m:13") is True
    assert inbox.removeBundle("100:m:13") is False
    assert inbox.clearFinishedBundles() == 2
    assert [bundle.bundleKey for bundle in inbox.bundles] == ["100:m:11"]
    assert inbox.lastMsgId == 13
    assert inbox.dismissedMessageIds == {10, 12, 13}

    # 持久化 dismissedMessageIds，重新加载并同步时不再复活已移出/已清理消息
    inbox.save()
    reloaded = TelegramInbox(tmp_path / "telegram_inbox.json")
    reloaded.load()
    assert reloaded.dismissedMessageIds == {10, 12, 13}
    assert reloaded.mergeBundles([buildBundle(10, 10), buildBundle(13, 13), buildBundle(14, 14)]) == [
        reloaded.bundleByKey("100:m:14")
    ]
    reconcile = reloaded.reconcileBundles(
        [buildBundle(10, 10), buildBundle(11, 11), buildBundle(12, 12), buildBundle(14, 14)],
        rangeStart=10,
    )
    assert reconcile.addedCount == 0
    assert [bundle.bundleKey for bundle in reloaded.bundles] == ["100:m:11", "100:m:14"]

    # 切换频道重置 dismissedMessageIds
    reloaded.setChannel("-1002", "其他频道")
    assert reloaded.dismissedMessageIds == set()


def test_partial_completed_skipped_bundle_not_cleared_and_recovers(tmp_path: Path):
    inbox = TelegramInbox(tmp_path / "telegram_inbox.json")
    inbox.mergeBundles([buildBundle(10, 11, groupedId="500")])
    inbox.markFilesStatus("100:g:500", [10], "completed")
    inbox.markFilesStatus("100:g:500", None, "skipped")

    bundle = inbox.bundleByKey("100:g:500")
    assert bundle.status == "skipped"
    assert inbox.clearFinishedBundles() == 0
    assert inbox.bundleByKey("100:g:500") is not None

    assert inbox.markFilesStatus("100:g:500", None, "new") is True
    assert [file.status for file in bundle.files] == ["completed", "new"]
    assert bundle.status == "new"

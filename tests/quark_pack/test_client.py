from __future__ import annotations

import asyncio

import pytest
from loguru import logger

from app.config.cfg import cfg
from app.models.task import TaskError
from quark_pack.client import (
    QUARK_PC_UA, SCAN_CONCURRENCY, QuarkClient, RecycleEntry, ShareEntry,
    isTempFolderName, mergeCookies, toDriveEntry, toDriveError, toEpochSeconds,
    toRecycleEntry, toShareTempFolderName,
)
from quark_pack.config import quarkConfig
from tests.quark_pack.conftest import buildQuarkClient, buildQuarkTestClient

RAW_COOKIE = "__pus=fake-pus-value-DO-NOT-LEAK; __puus=fake-puus-value"


async def test_fetch_account_reads_profile_and_masks_cookie(quarkOrigin):
    cfg.set(quarkConfig.cookie, RAW_COOKIE)
    client = QuarkClient(
        clientFactory=buildQuarkTestClient,
        driveBase=quarkOrigin.driveBase,
        panBase=quarkOrigin.panBase,
        authBase=quarkOrigin.authBase,
    )
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    try:
        profile = await client.fetchAccount()
    finally:
        logger.remove(sink)

    assert profile.isLoggedIn is True
    assert profile.nickname == "测试用户"
    assert profile.accountId == "uid-1"
    assert profile.vipLabel == "超级会员"
    assert profile.vipExpireAt == "1893456000000"
    call = quarkOrigin.calls[0]
    assert call["path"].endswith("/account/info")
    assert call["referer"] == "https://pan.quark.cn/"
    assert call["origin"] == "https://pan.quark.cn"
    assert "fake-pus-value-DO-NOT-LEAK" in call["cookie"]
    blob = "\n".join(lines)
    assert "fake-pus-value-DO-NOT-LEAK" not in blob
    assert "****" in blob


async def test_fetch_account_reports_logged_out(quarkOrigin):
    quarkOrigin.forceLoggedOut = True
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)
    profile = await client.fetchAccount()
    assert profile.isLoggedIn is False
    assert profile.nickname == ""
    assert profile.vipLabel == ""


async def test_fetch_share_tree_expands_nested_pages(quarkOrigin):
    client = buildQuarkClient(quarkOrigin, pageSize=1, readCookie=lambda: RAW_COOKIE)
    tree = await client.fetchShareTree("pwd1", "ab12")

    assert tree.stoken == "stoken-1"
    assert tree.title == "分享标题"
    assert tree.pwdId == "pwd1"
    assert [(item.relativePath, item.fid, item.pdirFid) for item in tree.files] == [
        ("目录甲/a.txt", "file-a", "dir-1"),
        ("b.txt", "file-b", "0"),
    ]
    assert all(not item.isDir for item in tree.files)
    tokenCall = quarkOrigin.calls[0]
    assert tokenCall["body"] == {"pwd_id": "pwd1", "passcode": "ab12"}
    assert tokenCall["query"]["pr"] == "ucpro"
    assert tokenCall["query"]["fr"] == "pc"
    assert tokenCall["referer"] == "https://pan.quark.cn/"
    assert "fake-pus-value-DO-NOT-LEAK" in tokenCall["cookie"]
    rootPages = [
        call["query"].get("_page")
        for call in quarkOrigin.calls
        if call["path"].endswith("/share/sharepage/detail") and call["query"].get("pdir_fid") == "0"
    ]
    assert rootPages == ["1", "2"]
    detail = next(call for call in quarkOrigin.calls if call["path"].endswith("/share/sharepage/detail"))
    assert detail["query"]["_fetch_share"] == "1"


async def test_fetch_share_tree_rejects_bad_passcode(quarkOrigin):
    quarkOrigin.tokenError = {"code": 41008, "status": 200, "message": "提取码错误", "data": None}
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)
    with pytest.raises(TaskError, match="提取码") as caught:
        await client.fetchShareTree("pwd1", "bad1")
    assert "fake-pus-value-DO-NOT-LEAK" not in str(caught.value)


async def test_fetch_share_tree_rejects_expired_share(quarkOrigin):
    quarkOrigin.tokenError = {"code": 41011, "status": 200, "message": "分享已失效", "data": None}
    client = buildQuarkClient(quarkOrigin)
    with pytest.raises(TaskError, match="失效"):
        await client.fetchShareTree("pwd1", "")


async def test_ensure_temp_folder_creates_missing_root(quarkOrigin):
    client = buildQuarkClient(quarkOrigin)
    fid = await client.ensureTempFolder("task-9")
    assert fid == "fid-task-9"
    created = [call["body"]["file_name"] for call in quarkOrigin.calls if call["method"] == "POST"]
    assert created == ["_ghd_tmp", "task-9"]
    assert quarkOrigin.calls[0]["query"]["_sort"] == "file_type:asc,file_name:asc"


async def test_ensure_temp_folder_reuses_existing(quarkOrigin):
    quarkOrigin.drive["0"] = [{
        "fid": "tmp-root", "file_name": "_ghd_tmp", "size": 0, "dir": True,
    }]
    quarkOrigin.drive["tmp-root"] = [{
        "fid": "already", "file_name": "task-7", "size": 0, "dir": True,
    }]
    client = buildQuarkClient(quarkOrigin)
    assert await client.ensureTempFolder("task-7") == "already"
    assert [call for call in quarkOrigin.calls if call["method"] == "POST"] == []


async def test_fetch_temp_folders_lists_children(quarkOrigin):
    quarkOrigin.drive["0"] = [{
        "fid": "tmp-root", "file_name": "_ghd_tmp", "size": 0, "dir": True,
    }]
    quarkOrigin.drive["tmp-root"] = [
        {"fid": "c1", "file_name": "task-1", "size": 0, "dir": True},
        {"fid": "c2", "file_name": "task-2", "size": 0, "dir": True},
        {"fid": "f1", "file_name": "note.txt", "size": 4, "dir": False},
    ]
    folders = await buildQuarkClient(quarkOrigin).fetchTempFolders()
    assert [item.name for item in folders] == ["task-1", "task-2"]
    assert all(item.isDir for item in folders)


async def test_save_share_files_polls_until_fids_return(quarkOrigin):
    files = [
        ShareEntry("file-b", "b.txt", 12, False, "tok-b", "b.txt"),
        ShareEntry("file-a", "a.txt", 3, False, "tok-a", "目录甲/a.txt"),
    ]
    result = await buildQuarkClient(quarkOrigin).saveShareFiles("pwd1", "stoken-1", files, "task-42")

    assert result.taskId == "task-remote-1"
    assert result.folderFid == "fid-task-42"
    assert result.savedFids == ["saved-b", "saved-a"]
    assert result.savedFidBySource == {"file-b": "saved-b", "file-a": "saved-a"}
    assert quarkOrigin.taskHits == 2
    assert [item["retry_index"] for item in quarkOrigin.taskQueries] == ["0", "1"]
    assert quarkOrigin.saveBody == {
        "fid_list": ["file-b", "file-a"],
        "fid_token_list": ["tok-b", "tok-a"],
        "to_pdir_fid": "fid-task-42",
        "pwd_id": "pwd1",
        "stoken": "stoken-1",
        "pdir_fid": "0",
        "scene": "link",
    }


async def test_fetch_download_urls_maps_fids(quarkOrigin):
    links = await buildQuarkClient(quarkOrigin).fetchDownloadUrls(["f1", "f2"])
    assert links["f1"].url == "https://download.example/f1"
    assert links["f2"].fid == "f2"
    body = next(call["body"] for call in quarkOrigin.calls if call["path"].endswith("/file/download"))
    assert body == {"fids": ["f1", "f2"]}


async def test_delete_remote_skips_empty_list(quarkOrigin):
    created: list[bool] = []

    def factory(*, headers=None, **_kwargs):
        created.append(True)
        return buildQuarkTestClient(headers=headers)

    client = QuarkClient(
        clientFactory=factory,
        readCookie=lambda: RAW_COOKIE,
        driveBase=quarkOrigin.driveBase,
        panBase=quarkOrigin.panBase,
        authBase=quarkOrigin.authBase,
    )
    await client.deleteRemote([])
    assert created == []
    assert quarkOrigin.calls == []


async def test_delete_remote_rejects_root(quarkOrigin):
    created: list[bool] = []

    def factory(*, headers=None, **_kwargs):
        created.append(True)
        return buildQuarkTestClient(headers=headers)

    client = QuarkClient(
        clientFactory=factory,
        readCookie=lambda: RAW_COOKIE,
        driveBase=quarkOrigin.driveBase,
        panBase=quarkOrigin.panBase,
        authBase=quarkOrigin.authBase,
    )
    with pytest.raises(TaskError, match="根目录"):
        await client.deleteRemote(["0"])
    assert created == []
    assert quarkOrigin.calls == []


async def test_delete_remote_sends_body(quarkOrigin):
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)
    await client.deleteRemote(["fid-1", "fid-2"])
    assert quarkOrigin.deleteBodies == [{
        "action_type": 2,
        "filelist": ["fid-1", "fid-2"],
        "exclude_fids": [],
    }]
    call = next(item for item in quarkOrigin.calls if item["path"].endswith("/file/delete"))
    assert call["referer"] == "https://pan.quark.cn/"
    assert call["cookie"] == RAW_COOKIE


async def test_drive_requests_send_pc_user_agent_and_param(quarkOrigin):
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)
    await client.fetchDriveFiles()
    await client.fetchDownloadUrls(["f1"])

    assert len(quarkOrigin.calls) == 2
    for call in quarkOrigin.calls:
        assert call["userAgent"] == QUARK_PC_UA
        assert call["query"]["uc_param_str"] == ""
        assert call["query"]["pr"] == "ucpro"
        assert call["query"]["fr"] == "pc"


async def test_fetch_download_urls_reports_http_400_detail(quarkOrigin):
    quarkOrigin.downloadError = (400, {"code": 23018, "message": "需要桌面客户端"})
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    try:
        with pytest.raises(TaskError) as caught:
            await client.fetchDownloadUrls(["f1"])
    finally:
        logger.remove(sink)

    message = str(caught.value)
    assert "400" in message
    assert "23018" in message
    assert "需要桌面客户端" in message
    assert caught.value.params["status"] == 400
    assert RAW_COOKIE not in message
    assert "fake-puus-value" not in "\n".join(lines)
    assert "23018" in "\n".join(lines)


def test_merge_cookies_overrides_same_name_and_appends():
    assert mergeCookies("__pus=a; __puus=old", "__puus=new; extra=1") == "__pus=a; __puus=new; extra=1"
    assert mergeCookies("", "__pus=a") == "__pus=a"
    assert mergeCookies("__pus=a", "") == "__pus=a"
    assert mergeCookies("__pus=a;; =blank; __puus=", "__puus=new; __pus=a2") == "__pus=a2; __puus=new"
    assert mergeCookies("__pus=a", "__pus=b; __pus=c") == "__pus=c"


async def test_response_cookie_refreshes_current_cookie_and_callback(quarkOrigin):
    quarkOrigin.responseCookies = {"__puus": "refreshed-val"}
    updates: list[str] = []
    client = buildQuarkClient(
        quarkOrigin,
        readCookie=lambda: "__pus=alpha-value; __puus=old",
        onCookieUpdated=updates.append,
    )

    await client.fetchDriveFiles()

    assert len(updates) == 1
    assert "__puus=refreshed-val" in updates[0]
    assert "__pus=alpha-value" in updates[0]
    assert client.currentCookie() == updates[0]
    assert "refreshed-val" not in quarkOrigin.calls[0]["cookie"]

    await client.fetchDriveFiles()

    assert len(updates) == 1
    assert "__puus=refreshed-val" in quarkOrigin.calls[1]["cookie"]


async def test_qr_requests_do_not_merge_response_cookie(quarkOrigin):
    quarkOrigin.responseCookies = {"__puus": "qr-refreshed-val"}
    updates: list[str] = []
    client = buildQuarkClient(
        quarkOrigin, readCookie=lambda: "__pus=alpha-value", onCookieUpdated=updates.append,
    )
    before = client.currentCookie()

    token = await client.fetchQrToken()
    await client.pollQr(token)

    assert updates == []
    assert client.currentCookie() == before
    assert all(call["cookie"] == "" for call in quarkOrigin.calls)


async def test_switching_read_cookie_drops_merged_cookie(quarkOrigin):
    quarkOrigin.responseCookies = {"__puus": "refreshed-val"}
    configured = {"value": "__pus=alpha-value"}
    client = buildQuarkClient(
        quarkOrigin, readCookie=lambda: configured["value"], onCookieUpdated=lambda _v: None,
    )

    await client.fetchDriveFiles()
    assert "__puus=refreshed-val" in client.currentCookie()

    configured["value"] = "__pus=beta-value"
    assert client.currentCookie() == "__pus=beta-value"

    configured["value"] = "__pus=alpha-value"
    client.clearCookie()
    assert client.currentCookie() == "__pus=alpha-value"


async def test_save_share_files_maps_capacity_limit_to_friendly_error(quarkOrigin):
    quarkOrigin.saveError = (400, {"code": 32003, "message": "capacity limit[{0}]"})
    files = [ShareEntry("file-b", "b.txt", 12, False, "tok-b", "b.txt")]
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)

    with pytest.raises(TaskError) as caught:
        await client.saveShareFiles("pwd1", "stoken-1", files, "task-cap")

    text = str(caught.value)
    assert "空间不足" in text
    assert "回收站" in text
    assert "capacity limit" not in text.lower()
    assert caught.value.params["kind"] == "capacity"


async def test_poll_save_task_reports_real_error_instead_of_task_title(quarkOrigin):
    files = [ShareEntry("file-b", "b.txt", 12, False, "tok-b", "b.txt")]
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)

    quarkOrigin.taskFailure = {
        "code": 0,
        "status": 200,
        "message": "ok",
        "data": {"status": 3, "task_title": "分享-转存", "message": "capacity limit[{0}]"},
    }
    with pytest.raises(TaskError) as capCaught:
        await client.saveShareFiles("pwd1", "stoken-1", files, "task-poll-cap")
    assert "空间不足" in str(capCaught.value)
    assert capCaught.value.params["kind"] == "capacity"

    quarkOrigin.taskFailure = {
        "code": 0,
        "status": 200,
        "message": "ok",
        "data": {"status": 3, "task_title": "分享-转存", "err_msg": "文件包含违规内容"},
    }
    with pytest.raises(TaskError) as detailCaught:
        await client.saveShareFiles("pwd1", "stoken-1", files, "task-poll-detail")
    assert "文件包含违规内容" in str(detailCaught.value)
    assert "分享-转存" not in str(detailCaught.value)


def test_to_drive_error_maps_save_limit_and_rate_limit():
    saveLimit = toDriveError({"code": 41016, "message": "file count limit"}, 400)
    assert saveLimit is not None
    assert "单次转存文件数量限制" in str(saveLimit)
    assert saveLimit.params["kind"] == "save_limit"

    rateLimit = toDriveError({"code": 32004, "message": "too many requests"}, 429)
    assert rateLimit is not None
    assert "请求过于频繁" in str(rateLimit)
    assert rateLimit.params["kind"] == "rate_limit"


async def test_fetch_share_tree_continues_when_metadata_total_is_zero(quarkOrigin):
    quarkOrigin.omitMetadataTotal = True
    quarkOrigin.shareLists = {
        "0": [
            {"fid": "f1", "file_name": "a.txt", "size": 10, "dir": False, "share_fid_token": "t1"},
            {"fid": "f2", "file_name": "b.txt", "size": 20, "dir": False, "share_fid_token": "t2"},
        ],
    }
    client = buildQuarkClient(quarkOrigin, pageSize=1, readCookie=lambda: RAW_COOKIE)

    tree = await client.fetchShareTree("pwd1", "")

    assert [item.fid for item in tree.files] == ["f1", "f2"]
    detailCalls = [call for call in quarkOrigin.calls if call["path"].endswith("/share/sharepage/detail")]
    assert [call["query"]["_page"] for call in detailCalls] == ["1", "2", "3"]
    assert all(call["query"].get("_fetch_total") == "1" for call in detailCalls)


async def test_save_share_files_chunks_large_folder_into_batches(quarkOrigin):
    quarkOrigin.taskDoneAfter = 1
    quarkOrigin.mapSavedFids = True
    files = [
        ShareEntry(f"file-{i}", f"f{i}.txt", 10 + i, False, f"tok-{i}", f"f{i}.txt", pdirFid="0")
        for i in range(5)
    ]
    client = buildQuarkClient(quarkOrigin, saveBatchSize=2, readCookie=lambda: RAW_COOKIE)

    result = await client.saveShareFiles("pwd1", "stoken-1", files, "task-batch")

    assert [len(body["fid_list"]) for body in quarkOrigin.saveBodies] == [2, 2, 1]
    assert result.savedFids == [f"saved-file-{i}" for i in range(5)]


async def test_ensure_temp_folder_serializes_concurrent_root_creation(quarkOrigin):
    quarkOrigin.createFolderDelay = 0.05
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)

    first, second = await asyncio.gather(
        client.ensureTempFolder("task-1"),
        client.ensureTempFolder("task-2"),
    )

    assert first == "fid-task-1"
    assert second == "fid-task-2"
    createdRoots = [
        call["body"]["file_name"]
        for call in quarkOrigin.calls
        if call["method"] == "POST" and call["path"].endswith("/file") and call["body"]["pdir_fid"] == "0"
    ]
    assert createdRoots == ["_ghd_tmp"]


async def test_fetch_download_urls_batches_by_50_and_dedupes(quarkOrigin):
    fids = [f"f-{i}" for i in range(60)] + ["f-0", "f-1"] + [f"f-{i}" for i in range(60, 120)]
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)

    links = await client.fetchDownloadUrls(fids)

    calls = [call["body"]["fids"] for call in quarkOrigin.calls if call["path"].endswith("/file/download")]
    assert [len(batch) for batch in calls] == [50, 50, 20]
    assert len(links) == 120
    assert links["f-119"].url == "https://download.example/f-119"


async def test_concurrent_directory_scan_preserves_dfs_order_and_bounds_concurrency(quarkOrigin, monkeypatch):
    quarkOrigin.shareLists = {
        "0": [
            {"fid": "dir-1", "file_name": "目录一", "size": 0, "dir": True, "share_fid_token": "t-d1"},
            {"fid": "file-mid", "file_name": "mid.txt", "size": 5, "dir": False, "share_fid_token": "t-m"},
            {"fid": "dir-2", "file_name": "目录二", "size": 0, "dir": True, "share_fid_token": "t-d2"},
        ],
        "dir-1": [
            {"fid": "dir-1-sub", "file_name": "子目录", "size": 0, "dir": True, "share_fid_token": "t-d1s"},
            {"fid": "file-1b", "file_name": "1b.txt", "size": 6, "dir": False, "share_fid_token": "t-1b"},
        ],
        "dir-1-sub": [
            {"fid": "file-1a", "file_name": "1a.txt", "size": 4, "dir": False, "share_fid_token": "t-1a"},
        ],
        "dir-2": [
            {"fid": "file-2a", "file_name": "2a.txt", "size": 7, "dir": False, "share_fid_token": "t-2a"},
        ],
    }
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)
    originalFetchPaged = client.fetchPaged
    active = 0
    maxActive = 0

    async def timedFetchPaged(url: str, query: dict) -> list[dict]:
        nonlocal active, maxActive
        active += 1
        maxActive = max(maxActive, active)
        try:
            pdir = str(query.get("pdir_fid") or "0")
            if pdir == "dir-1":
                await asyncio.sleep(0.06)
            elif pdir == "dir-2":
                await asyncio.sleep(0.01)
            return await originalFetchPaged(url, query)
        finally:
            active -= 1

    monkeypatch.setattr(client, "fetchPaged", timedFetchPaged)
    tree = await client.fetchShareTree("pwd1", "")

    assert maxActive == 2
    assert [item.relativePath for item in tree.files] == [
        "目录一/子目录/1a.txt",
        "目录一/1b.txt",
        "mid.txt",
        "目录二/2a.txt",
    ]


async def test_cached_wreq_client_reuses_connection_and_isolates_qr_cookie(quarkOrigin):
    client = QuarkClient(
        readCookie=lambda: RAW_COOKIE,
        driveBase=quarkOrigin.driveBase,
        panBase=quarkOrigin.panBase,
        authBase=quarkOrigin.authBase,
    )
    try:
        await client.fetchDriveFiles()
        cached = client._cachedClient
        assert cached is not None
        await client.fetchQrToken()
        assert client._cachedClient is cached
        await client.fetchDriveFiles()
        assert client._cachedClient is cached
    finally:
        client.close()

    assert client._cachedClient is None
    assert "fake-pus-value-DO-NOT-LEAK" in quarkOrigin.calls[0]["cookie"]
    assert quarkOrigin.calls[1]["cookie"] == ""
    assert "fake-pus-value-DO-NOT-LEAK" in quarkOrigin.calls[2]["cookie"]


async def test_deep_nested_share_and_drive_scan_avoids_deadlock_and_preserves_dfs(quarkOrigin, monkeypatch):
    def shareItem(fid: str, name: str, isDir: bool) -> dict:
        return {
            "fid": fid,
            "file_name": name,
            "size": 0 if isDir else 10,
            "dir": isDir,
            "share_fid_token": f"tok-{fid}",
        }

    def driveItem(fid: str, name: str, isDir: bool) -> dict:
        return {
            "fid": fid,
            "file_name": name,
            "size": 0 if isDir else 10,
            "dir": isDir,
        }

    quarkOrigin.shareLists = {
        "0": [
            shareItem("s-d1", "L1", True),
            shareItem("s-root", "root.txt", False),
            shareItem("s-sib", "sib", True),
        ],
        "s-d1": [shareItem("s-d2", "L2", True), shareItem("s-f1", "f1.txt", False)],
        "s-d2": [shareItem("s-d3", "L3", True)],
        "s-d3": [shareItem("s-d4", "L4", True)],
        "s-d4": [shareItem("s-d5", "L5", True)],
        "s-d5": [shareItem("s-d6", "L6", True)],
        "s-d6": [shareItem("s-f6", "f6.txt", False)],
        "s-sib": [shareItem("s-fsib", "sib.txt", False)],
    }
    quarkOrigin.drive = {
        "0": [
            driveItem("d-d1", "L1", True),
            driveItem("d-root", "root.txt", False),
            driveItem("d-sib", "sib", True),
        ],
        "d-d1": [driveItem("d-d2", "L2", True), driveItem("d-f1", "f1.txt", False)],
        "d-d2": [driveItem("d-d3", "L3", True)],
        "d-d3": [driveItem("d-d4", "L4", True)],
        "d-d4": [driveItem("d-d5", "L5", True)],
        "d-d5": [driveItem("d-d6", "L6", True)],
        "d-d6": [driveItem("d-f6", "f6.txt", False)],
        "d-sib": [driveItem("d-fsib", "sib.txt", False)],
    }

    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)
    originalFetchPaged = client.fetchPaged
    active = 0
    maxActive = 0

    async def timedFetchPaged(url: str, query: dict) -> list[dict]:
        nonlocal active, maxActive
        active += 1
        maxActive = max(maxActive, active)
        try:
            pdir = str(query.get("pdir_fid") or "0")
            if pdir in {"s-d1", "s-d6", "d-d1", "d-d6"}:
                await asyncio.sleep(0.02)
            return await originalFetchPaged(url, query)
        finally:
            active -= 1

    monkeypatch.setattr(client, "fetchPaged", timedFetchPaged)

    expected = [
        "L1/L2/L3/L4/L5/L6/f6.txt",
        "L1/f1.txt",
        "root.txt",
        "sib/sib.txt",
    ]

    shareTree = await asyncio.wait_for(client.fetchShareTree("pwd1", ""), timeout=5)
    assert [entry.relativePath for entry in shareTree.files] == expected
    assert maxActive <= SCAN_CONCURRENCY

    maxActive = 0
    rootEntries = await client.fetchDriveFiles("0")
    driveTree = await asyncio.wait_for(client.fetchDriveTree(rootEntries), timeout=5)
    assert [relativePath for _entry, relativePath in driveTree] == expected
    assert maxActive <= SCAN_CONCURRENCY


def test_temp_helpers_and_model_conversions():
    assert toEpochSeconds(1700000000123) == 1700000000
    assert toEpochSeconds(1700000000) == 1700000000
    assert toEpochSeconds(0) == 0
    assert toShareTempFolderName("abc12345", "fallback") == "s_abc12345"
    assert toShareTempFolderName("", "fallback") == "fallback"
    assert isTempFolderName("_ghd_tmp") is True
    assert isTempFolderName("s_abc12345") is True
    assert isTempFolderName("tsk_" + "a" * 32) is True
    assert isTempFolderName("个人目录") is False

    entry = toDriveEntry({
        "fid": "f1", "file_name": "s_abc12345", "size": 0, "dir": True,
        "l_updated_at": 1700000005000, "created_at": 1700000001,
    })
    assert entry.updatedAt == 1700000005

    recDir = toRecycleEntry({"record_id": "r1", "fid": "f1", "file_name": "s_abc12345", "file_type": 0})
    recFile = toRecycleEntry({"record_id": "r2", "fid": "f2", "file_name": "a.txt", "file_type": 1, "size": 99})
    assert recDir == RecycleEntry("r1", "f1", "s_abc12345", True, 0)
    assert recFile == RecycleEntry("r2", "f2", "a.txt", False, 99)


async def test_purge_remote_deletes_only_matching_fids_with_early_stop_and_retry(quarkOrigin, monkeypatch):
    monkeypatch.setattr("quark_pack.client.RECYCLE_POLL_DELAYS", (0.01, 0.02))
    quarkOrigin.drive["0"] = [
        {"fid": "tmp-1", "file_name": "s_share01", "size": 0, "dir": True},
    ]
    quarkOrigin.recycleEntries = [
        {"record_id": "rec-user-1", "fid": "user-fid-1", "file_name": "个人照片", "dir": True, "size": 0},
        {"record_id": "rec-user-2", "fid": "user-fid-2", "file_name": "个人文档.pdf", "dir": False, "size": 100},
        {"record_id": "rec-user-3", "fid": "user-fid-3", "file_name": "s_not_target", "dir": True, "size": 0},
    ]
    quarkOrigin.recycleAppearAfter = 1
    client = buildQuarkClient(quarkOrigin, pageSize=2, readCookie=lambda: RAW_COOKIE)

    await client.purgeRemote(["tmp-1"])

    assert quarkOrigin.deleteBodies == [{"action_type": 2, "filelist": ["tmp-1"], "exclude_fids": []}]
    assert quarkOrigin.recycleRemoveBodies == [{"select_mode": 2, "record_list": ["rec-tmp-1"]}]
    remainingFids = [item["fid"] for item in quarkOrigin.recycleEntries]
    assert remainingFids == ["user-fid-1", "user-fid-2", "user-fid-3"]

    quarkOrigin.calls.clear()
    quarkOrigin.recycleEntries.insert(0, {"record_id": "rec-tmp-2", "fid": "tmp-2", "file_name": "s_share02", "dir": True})
    quarkOrigin.drive["0"] = [{"fid": "tmp-2", "file_name": "s_share02", "size": 0, "dir": True}]
    quarkOrigin.recycleAppearAfter = 0
    await client.purgeRemote(["tmp-2"])
    recycleListCalls = [c for c in quarkOrigin.calls if c["path"].endswith("/file/recycle/list")]
    assert len(recycleListCalls) == 1


async def test_clean_remote_temp_modes_and_fetch_temp_recycle_residues(quarkOrigin):
    quarkOrigin.drive["0"] = [
        {"fid": "f-recycle", "file_name": "s_rec001", "size": 0, "dir": True},
        {"fid": "f-keep", "file_name": "s_keep01", "size": 0, "dir": True},
    ]
    quarkOrigin.recycleEntries = [
        {"record_id": "r-temp", "fid": "f-temp", "file_name": "s_abc12345", "dir": True},
        {"record_id": "r-user", "fid": "f-user", "file_name": "个人目录", "dir": True},
        {"record_id": "r-file", "fid": "f-file", "file_name": "_ghd_tmp", "dir": False},
    ]
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)

    residues = await client.fetchTempRecycleResidues()
    assert [r.recordId for r in residues] == ["r-temp"]

    await client.cleanRemoteTemp(["f-keep"], "keep")
    assert quarkOrigin.deleteBodies == []

    await client.cleanRemoteTemp(["f-recycle"], "recycle")
    assert quarkOrigin.deleteBodies == [{"action_type": 2, "filelist": ["f-recycle"], "exclude_fids": []}]
    assert quarkOrigin.recycleRemoveBodies == []


async def test_save_share_files_reuses_unique_matches_and_skips_ambiguous_names(quarkOrigin):
    quarkOrigin.drive["0"] = [{"fid": "tmp-root", "file_name": "_ghd_tmp", "size": 0, "dir": True}]
    quarkOrigin.drive["tmp-root"] = [{"fid": "folder-1", "file_name": "s_pwd001", "size": 0, "dir": True}]
    quarkOrigin.drive["folder-1"] = [
        {"fid": "old-a", "file_name": "a.txt", "size": 10, "dir": False},
        {"fid": "old-b", "file_name": "b.txt", "size": 20, "dir": False},
        {"fid": "old-dup-1", "file_name": "dup.txt", "size": 5, "dir": False},
        {"fid": "old-dup-2", "file_name": "dup.txt", "size": 6, "dir": False},
        {"fid": "old-diff-size", "file_name": "c.txt", "size": 999, "dir": False},
    ]
    quarkOrigin.mapSavedFids = True
    client = buildQuarkClient(quarkOrigin, readCookie=lambda: RAW_COOKIE)

    # 1) 全命中唯一 (name, size) -> 0 次转存
    allMatch = [
        ShareEntry("src-a", "a.txt", 10, False, "tok-a", "a.txt"),
        ShareEntry("src-b", "b.txt", 20, False, "tok-b", "b.txt"),
    ]
    batches: list[dict[str, str]] = []
    res1 = await client.saveShareFiles(
        "pwd001", "stoken-1", allMatch, "s_pwd001",
        onBatchSaved=batches.append, reuseExisting=True,
    )
    assert quarkOrigin.saveBodies == []
    assert res1.savedFidBySource == {"src-a": "old-a", "src-b": "old-b"}
    assert batches == [{"src-a": "old-a", "src-b": "old-b"}]

    # 2) 同名多文件 / 远端重名 / 大小不匹配 -> 不误复用，仅转存未命中项
    mixed = [
        ShareEntry("src-a", "a.txt", 10, False, "tok-a", "a.txt"),
        ShareEntry("src-dup", "dup.txt", 5, False, "tok-dup", "dup.txt"),
        ShareEntry("src-c", "c.txt", 30, False, "tok-c", "c.txt"),
        ShareEntry("src-same-1", "same.txt", 7, False, "tok-s1", "d1/same.txt", pdirFid="d1"),
        ShareEntry("src-same-2", "same.txt", 7, False, "tok-s2", "d2/same.txt", pdirFid="d2"),
    ]
    res2 = await client.saveShareFiles("pwd001", "stoken-1", mixed, "s_pwd001", reuseExisting=True)
    savedFids = [fid for body in quarkOrigin.saveBodies for fid in body["fid_list"]]
    assert savedFids == ["src-dup", "src-c", "src-same-1", "src-same-2"]
    assert res2.savedFidBySource["src-a"] == "old-a"
    assert res2.savedFidBySource["src-dup"] == "saved-src-dup"
    assert res2.savedFidBySource["src-c"] == "saved-src-c"

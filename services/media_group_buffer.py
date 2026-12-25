import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Optional

from telegram import ReplyParameters, Update
from telegram.ext import ContextTypes

from config import config


logger = logging.getLogger(__name__)

_BUFFER_KEY = "message_relay_media_groups"
_SEMAPHORE_KEY = "message_relay_worker_semaphore"
_PENDING_TIMESTAMPS_KEY = "pending_updates_timestamps"
_MAX_PENDING_USERS = 500
_pending_user_buffers: OrderedDict[int, dict] = OrderedDict()
_SETTLE_SECONDS = 1.0
_MAX_ENTRIES_PER_CONVERSATION = max(20, config.MAX_MESSAGES_PER_MINUTE * 2)
_MAX_GLOBAL_ENTRIES = max(100, config.MAX_WORKERS * config.MAX_MESSAGES_PER_MINUTE * 4)


def _get_queue(context, conversation_id: int):
    queues = context.bot_data.setdefault(_BUFFER_KEY, {})
    queue = queues.get(conversation_id)
    if queue is None:
        queue = {
            "entries": [],
            "groups": {},
            "task": None,
        }
        queues[conversation_id] = queue
    return queues, queue


def _start_worker(context, queues, conversation_id: int, queue) -> None:
    task = queue.get("task")
    if task is not None and not task.done():
        return

    queue["task"] = context.application.create_task(
        _drain_queue(queues, conversation_id, queue),
        name=f"message-relay-{conversation_id}",
    )


def _worker_semaphore(context):
    semaphore = context.bot_data.get(_SEMAPHORE_KEY)
    if semaphore is None:
        semaphore = asyncio.Semaphore(max(1, config.MAX_WORKERS))
        context.bot_data[_SEMAPHORE_KEY] = semaphore
    return semaphore


def _queue_has_capacity(queues, queue) -> bool:
    global_entries = sum(
        len(existing_queue["entries"])
        for existing_queue in queues.values()
    )
    return (
        len(queue["entries"]) < _MAX_ENTRIES_PER_CONVERSATION
        and global_entries < _MAX_GLOBAL_ENTRIES
    )


def has_active_queue(
    context: ContextTypes.DEFAULT_TYPE,
    conversation_id: int,
) -> bool:
    queue = getattr(context, "bot_data", {}).get(_BUFFER_KEY, {}).get(conversation_id)
    return bool(queue and queue["entries"])


async def enqueue_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    scope: str,
    callback: Callable[
        [list[Update], ContextTypes.DEFAULT_TYPE],
        Awaitable[None],
    ],
    conversation_id: Optional[int] = None,
) -> bool:
    message = update.effective_message
    if not message:
        raise ValueError("enqueue_message 只能接收消息更新")

    conversation_id = conversation_id if conversation_id is not None else message.chat_id
    queues, queue = _get_queue(context, conversation_id)

    is_media_group = bool(update.message and message.media_group_id)
    group_key = None
    entry = None
    if is_media_group:
        group_key = (scope, message.chat_id, message.media_group_id)
        entry = queue["groups"].get(group_key)
        if entry is not None and entry["processing"]:
            entry = None

    if entry is None:
        if not _queue_has_capacity(queues, queue):
            if not queue["entries"] and queues.get(conversation_id) is queue:
                queues.pop(conversation_id, None)
            return False

        entry = {
            "updates": {},
            "generation": 0,
            "is_media_group": is_media_group,
            "group_key": group_key,
            "callback": callback,
            "context": context,
            "processing": False,
            "future": None,
            "is_job": False,
        }
        queue["entries"].append(entry)
        if group_key is not None:
            queue["groups"][group_key] = entry

    entry["updates"][message.message_id] = update
    entry["generation"] += 1
    entry["context"] = context
    _start_worker(context, queues, conversation_id, queue)
    return True


def _prune_user_data_batches(user_data: dict, now: float) -> list[list[Update]]:
    pending = user_data.get("pending_updates")
    if not pending:
        user_data.pop("pending_updates", None)
        user_data.pop(_PENDING_TIMESTAMPS_KEY, None)
        return []
    if isinstance(pending[0], (list, tuple)):
        batches = [list(batch) for batch in pending]
    else:
        batches = [list(pending)]

    timestamps = user_data.get(_PENDING_TIMESTAMPS_KEY)
    if isinstance(timestamps, list) and len(timestamps) == len(batches):
        timeout = max(1, config.VERIFICATION_TIMEOUT)
        kept = [
            (batch, ts)
            for batch, ts in zip(batches, timestamps)
            if now - ts <= timeout
        ]
        if not kept:
            user_data.pop("pending_updates", None)
            user_data.pop(_PENDING_TIMESTAMPS_KEY, None)
            return []
        batches = [batch for batch, _ in kept]
        user_data[_PENDING_TIMESTAMPS_KEY] = [ts for _, ts in kept]

    user_data["pending_updates"] = batches
    return batches


def prune_expired_pending_users(now: Optional[float] = None) -> None:
    current = time.monotonic() if now is None else now
    for uid, user_data in list(_pending_user_buffers.items()):
        if not _prune_user_data_batches(user_data, current):
            _pending_user_buffers.pop(uid, None)
    while len(_pending_user_buffers) > _MAX_PENDING_USERS:
        _, oldest_data = _pending_user_buffers.popitem(last=False)
        oldest_data.pop("pending_updates", None)
        oldest_data.pop(_PENDING_TIMESTAMPS_KEY, None)


def clear_pending_batches(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: Optional[int] = None,
) -> None:
    user_data = getattr(context, "user_data", None)
    if isinstance(user_data, dict):
        user_data.pop("pending_updates", None)
        user_data.pop(_PENDING_TIMESTAMPS_KEY, None)
    if user_id is not None:
        _pending_user_buffers.pop(user_id, None)
    elif isinstance(user_data, dict):
        for uid, tracked in list(_pending_user_buffers.items()):
            if tracked is user_data:
                _pending_user_buffers.pop(uid, None)


def get_pending_batches(context: ContextTypes.DEFAULT_TYPE) -> list[list[Update]]:
    user_data = getattr(context, "user_data", None)
    if not isinstance(user_data, dict):
        return []
    batches = _prune_user_data_batches(user_data, time.monotonic())
    if not batches:
        for uid, tracked in list(_pending_user_buffers.items()):
            if tracked is user_data:
                _pending_user_buffers.pop(uid, None)
    return batches


def append_pending_batch(
    context: ContextTypes.DEFAULT_TYPE,
    updates,
    *,
    user_id: Optional[int] = None,
) -> int:
    now = time.monotonic()
    prune_expired_pending_users(now)

    batches = get_pending_batches(context)
    existing_timestamps = context.user_data.get(_PENDING_TIMESTAMPS_KEY)
    if isinstance(existing_timestamps, list) and len(existing_timestamps) == len(batches):
        timestamps = list(existing_timestamps)
    else:
        timestamps = [now] * len(batches)

    batch = sorted(updates, key=lambda item: item.effective_message.message_id)
    batches.append(batch)
    timestamps.append(now)

    max_batches = max(1, config.MAX_PENDING_BATCHES)
    dropped = max(0, len(batches) - max_batches)
    if dropped > 0:
        batches = batches[-max_batches:]
        timestamps = timestamps[-max_batches:]

    context.user_data["pending_updates"] = batches
    context.user_data[_PENDING_TIMESTAMPS_KEY] = timestamps

    if user_id is not None:
        _pending_user_buffers[user_id] = context.user_data
        _pending_user_buffers.move_to_end(user_id)
        prune_expired_pending_users(now)

    return dropped


async def forward_pending_batches(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    forward_fn: Callable[..., Awaitable[object]],
) -> bool:
    batches = get_pending_batches(context)
    if not batches:
        return False

    existing_timestamps = context.user_data.get(_PENDING_TIMESTAMPS_KEY)
    has_timestamps = (
        isinstance(existing_timestamps, list)
        and len(existing_timestamps) == len(batches)
    )
    timestamps = list(existing_timestamps) if has_timestamps else None

    context.user_data["pending_updates"] = batches
    while batches:
        active_batches = batches
        outcome = await forward_fn(batches[0], context, user_id)
        if outcome is False:
            if context.user_data.get("pending_updates") is not active_batches:
                replacement = get_pending_batches(context)
                rep_ts = context.user_data.get(_PENDING_TIMESTAMPS_KEY)
                context.user_data["pending_updates"] = replacement + batches[1:]
                if timestamps is not None:
                    if isinstance(rep_ts, list) and len(rep_ts) == len(replacement):
                        merged_ts = list(rep_ts) + timestamps[1:]
                    else:
                        now = time.monotonic()
                        merged_ts = [now] * len(replacement) + timestamps[1:]
                    context.user_data[_PENDING_TIMESTAMPS_KEY] = merged_ts
            return False
        batches = batches[1:]
        if timestamps is not None:
            timestamps = timestamps[1:]
        if batches:
            context.user_data["pending_updates"] = batches
            if timestamps is not None:
                context.user_data[_PENDING_TIMESTAMPS_KEY] = timestamps
        else:
            clear_pending_batches(context, user_id)
    return True


def replace_buffered_update(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    scope: str,
    conversation_id: Optional[int] = None,
) -> bool:
    message = update.effective_message
    if not message:
        return False

    conversation_id = conversation_id if conversation_id is not None else message.chat_id
    queues = context.bot_data.get(_BUFFER_KEY, {})
    queue = queues.get(conversation_id)
    if not queue:
        return False

    for entry in queue["entries"]:
        if entry["processing"]:
            continue
        for buffered_update in entry["updates"].values():
            buffered_message = buffered_update.effective_message
            if (
                buffered_message
                and buffered_message.chat_id == message.chat_id
                and buffered_message.message_id == message.message_id
            ):
                entry["updates"][message.message_id] = update
                if entry["is_media_group"]:
                    entry["generation"] += 1
                return True
    return False


def enqueue_serialized(
    context: ContextTypes.DEFAULT_TYPE,
    conversation_id: int,
    callback: Callable[[], Awaitable[object]],
    *,
    wait: bool = False,
):
    queues, queue = _get_queue(context, conversation_id)
    if not _queue_has_capacity(queues, queue):
        if not queue["entries"] and queues.get(conversation_id) is queue:
            queues.pop(conversation_id, None)
        if wait:
            raise RuntimeError("消息队列已满")
        return False

    future = asyncio.get_running_loop().create_future() if wait else None
    queue["entries"].append({
        "updates": {},
        "generation": 0,
        "is_media_group": False,
        "group_key": None,
        "callback": callback,
        "context": context,
        "processing": False,
        "future": future,
        "is_job": True,
    })
    _start_worker(context, queues, conversation_id, queue)
    return future if wait else True


async def _wait_for_album(entry) -> None:
    while True:
        generation = entry["generation"]
        await asyncio.sleep(_SETTLE_SECONDS)
        if generation == entry["generation"]:
            return


async def _notify_message_failure(entry, error: Exception) -> None:
    if not entry["updates"]:
        return
    first_update = entry["updates"][min(entry["updates"])]
    message = first_update.effective_message
    if not message:
        return
    try:
        await entry["context"].bot.send_message(
            chat_id=message.chat_id,
            message_thread_id=(
                message.message_thread_id if message.is_topic_message else None
            ),
            text="这条消息未能完成传递，请稍后重新发送。",
            reply_parameters=ReplyParameters(
                message_id=message.message_id,
                allow_sending_without_reply=True,
            ),
        )
    except Exception as notification_error:
        logger.warning(
            "消息处理失败后无法通知发送方 (%s): %s",
            error,
            notification_error,
        )


async def _drain_queue(queues, conversation_id: int, queue) -> None:
    try:
        while queue["entries"]:
            entry = queue["entries"][0]
            if entry["is_media_group"]:
                await _wait_for_album(entry)

            entry["processing"] = True
            future = entry["future"]
            try:
                async with _worker_semaphore(entry["context"]):
                    if entry["is_job"]:
                        result = await entry["callback"]()
                    else:
                        updates = [
                            entry["updates"][message_id]
                            for message_id in sorted(entry["updates"])
                        ]
                        result = await entry["callback"](
                            updates,
                            entry["context"],
                        )
                if future is not None and not future.done():
                    future.set_result(result)
            except asyncio.CancelledError:
                if future is not None and not future.done():
                    future.cancel()
                raise
            except Exception as error:
                if future is not None and not future.done():
                    future.set_exception(error)
                else:
                    logger.exception("串行处理消息失败: %s", conversation_id)
                    await _notify_message_failure(entry, error)
            finally:
                queue["entries"].pop(0)
                group_key = entry["group_key"]
                if group_key is not None and queue["groups"].get(group_key) is entry:
                    queue["groups"].pop(group_key, None)
    finally:
        for pending_entry in queue["entries"]:
            future = pending_entry["future"]
            if future is not None and not future.done():
                future.cancel()
        if queues.get(conversation_id) is queue:
            queues.pop(conversation_id, None)

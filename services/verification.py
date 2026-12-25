import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from database import models as db
from database import moderation_store as store
from config import config
from services.ai_service import ai_service

pending_verifications = {}
verification_cooldowns = {}
VERIFICATION_COOLDOWN_SECONDS = 600


def get_verification_cooldown_remaining(user_id: int) -> int:
    until = verification_cooldowns.get(user_id)
    if until is None:
        return 0
    remaining = int(until - time.time())
    if remaining <= 0:
        verification_cooldowns.pop(user_id, None)
        return 0
    return remaining


def _build_verification(challenge, attempts: int = 0):
    options = list(challenge.get('options') or [])
    correct_answer = challenge.get('correct_answer')
    if not options or correct_answer not in options:
        raise ValueError("Verification challenge has no selectable correct answer")

    return {
        'source': challenge.get('source', 'unknown'),
        'provider': challenge.get('provider'),
        'model': challenge.get('model'),
        'fallback_reason': challenge.get('fallback_reason'),
        'challenge_id': secrets.token_urlsafe(6),
        'answer': correct_answer,
        'question': challenge['question'],
        'options': options,
        'attempts': attempts,
        'created_at': time.time(),
    }


def _build_keyboard(verification):
    challenge_id = verification['challenge_id']
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                option,
                callback_data=f"verify:{challenge_id}:{index}",
            )
            for index, option in enumerate(verification['options'])
        ]
    ])

def _prune_expired_verifications(now: float | None = None) -> None:
    current = time.time() if now is None else now
    timeout = config.VERIFICATION_TIMEOUT
    for uid in [
        user_id
        for user_id, item in pending_verifications.items()
        if current - item['created_at'] > timeout
    ]:
        pending_verifications.pop(uid, None)
    for uid in [
        user_id
        for user_id, until in verification_cooldowns.items()
        if until <= current
    ]:
        verification_cooldowns.pop(uid, None)


async def create_verification(user_id: int):
    _prune_expired_verifications()
    challenge = await ai_service.generate_verification_challenge()
    existing_attempts = pending_verifications.get(user_id, {}).get('attempts', 0)
    verification = _build_verification(challenge, existing_attempts)
    await store.record_verification(user_id, verification, "issued")
    pending_verifications[user_id] = verification

    return (
        f"请完成人机验证: \n\n{verification['question']}",
        _build_keyboard(verification),
    )

async def verify_answer(user_id: int, challenge_id: str, option_index: int):
    if user_id not in pending_verifications:
        return False, "验证已过期或不存在。", False, None, True
    
    verification = pending_verifications[user_id]
    
    if time.time() - verification['created_at'] > config.VERIFICATION_TIMEOUT:
        del pending_verifications[user_id]
        return False, "验证超时，请重新发送消息。", False, None, False

    if challenge_id != verification['challenge_id']:
        return False, "该验证题已失效。", False, None, True

    options = verification['options']
    if option_index < 0 or option_index >= len(options):
        return False, "无效的验证选项。", False, None, True

    answer = options[option_index]
    verification['attempts'] += 1
    
    if answer == verification['answer']:
        del pending_verifications[user_id]
        verification_cooldowns.pop(user_id, None)
        method = {'ai': 'challenge_ai', 'local': 'challenge_local'}.get(verification['source'], 'challenge_unknown')
        await db.update_user_verification(user_id, is_verified=True, method=method)
        await store.record_verification(user_id, verification, 'passed')
        return True, "验证成功！", False, None, False
    
    if verification['attempts'] >= config.MAX_VERIFICATION_ATTEMPTS:
        del pending_verifications[user_id]
        verification_cooldowns[user_id] = time.time() + VERIFICATION_COOLDOWN_SECONDS
        await store.record_verification(user_id, verification, 'cooldown')
        minutes = max(1, (VERIFICATION_COOLDOWN_SECONDS + 59) // 60)
        message = (
            f"验证失败次数过多，请等待 {minutes} 分钟后重新发送消息再试。"
        )
        return False, message, True, None, False
    
    challenge = await ai_service.generate_verification_challenge()
    next_verification = _build_verification(challenge, verification['attempts'])
    await store.record_verification(user_id, next_verification, 'issued')
    pending_verifications[user_id] = next_verification

    new_question_text = f"请完成人机验证: \n\n{next_verification['question']}"
    return (
        False,
        f"答案错误，还有 {config.MAX_VERIFICATION_ATTEMPTS - verification['attempts']} 次机会。",
        False,
        (new_question_text, _build_keyboard(next_verification)),
        False,
    )

def is_verification_pending(user_id: int) -> tuple[bool, bool]:
    if user_id not in pending_verifications:
        return False, True
    
    verification = pending_verifications[user_id]
    is_expired = time.time() - verification['created_at'] > config.VERIFICATION_TIMEOUT
    
    if is_expired:
        del pending_verifications[user_id]
        return False, True
    
    return True, False

def get_pending_verification_message(user_id: int):
    if user_id not in pending_verifications:
        return None
    
    verification = pending_verifications[user_id]
    
    if time.time() - verification['created_at'] > config.VERIFICATION_TIMEOUT:
        del pending_verifications[user_id]
        return None
    
    return verification['question'], _build_keyboard(verification)

"""Stable policy scopes; a window title or model-generated topic is not an identity."""
from hashlib import sha256
import re

from proactive.triggers import Trigger, TriggerType

TOPIC_LABELS = {
    TriggerType.LONG_WORK: '休息提醒', TriggerType.SLACKING: '娱乐使用提醒',
    TriggerType.BLACKLIST: '黑名单提醒', TriggerType.IDLE: '离开与返回',
    TriggerType.EMOTION_SHIFT: '情绪关怀', TriggerType.EMOTION_RECOVERY: '情绪恢复',
    TriggerType.LATE_NIGHT: '深夜关怀', TriggerType.MORNING_GREET: '早间问候',
    TriggerType.EVENING_GREET: '晚间问候', TriggerType.TASK_FOLLOW_UP: '任务跟进',
    TriggerType.PERIODIC_CHAT: '主动闲聊',
}


def policy_scope(trigger: Trigger) -> str:
    if trigger.type in {TriggerType.BLACKLIST, TriggerType.SLACKING}:
        identity = str(trigger.context.get('app', '')).strip().casefold()
    elif trigger.type == TriggerType.TASK_FOLLOW_UP:
        identity = str(trigger.context.get('task_id', '')).strip()
    else:
        return trigger.type
    return f'{trigger.type}:{sha256(identity.encode()).hexdigest()[:16]}' if identity else trigger.type


def preference_command(text: str) -> tuple[str, bool] | None:
    normalized = re.sub(r'[\s，。！？,.!?]+', '', text)
    for topic, label in TOPIC_LABELS.items():
        names = {label}
        if topic == TriggerType.LONG_WORK:
            names |= {'休息', '提醒休息', '休息提醒'}
        if topic == TriggerType.PERIODIC_CHAT:
            names |= {'主动闲聊', '主动聊天'}
        if any(normalized == phrase for name in names for phrase in (
            f'以后不要{name}', f'以后别{name}', f'关闭{name}', f'不要再{name}了',
            f'以后不要提醒{name}', f'别再提醒我{name}了',
            f'以后别提醒我{name}了', f'以后不要提醒我{name}了',
        )):
            return topic, False
        if any(normalized == phrase for name in names for phrase in (
            f'恢复{name}', f'开启{name}', f'重新开启{name}', f'恢复{name}提醒',
        )):
            return topic, True
    return None

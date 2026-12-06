"""One validated parameter map for startup, live configuration and replay reports."""
from pydantic import BaseModel, ConfigDict, Field, model_validator

from proactive import constants as C

FIELDS = {
    'patrol_interval_sec': 'PATROL_INTERVAL_SEC',
    'long_work_threshold_min': 'LONG_WORK_THRESHOLD_MIN',
    'slacking_threshold_min': 'SLACKING_THRESHOLD_MIN',
    'idle_threshold_min': 'IDLE_THRESHOLD_MIN',
    'periodic_chat_threshold_hours': 'PERIODIC_CHAT_THRESHOLD_HOURS',
    'gate_min_interval_min': 'GATE_MIN_INTERVAL_MIN',
    'gate_max_daily_proactive': 'GATE_MAX_DAILY_PROACTIVE',
    'gate_quiet_hours_start': 'GATE_QUIET_HOURS_START',
    'gate_quiet_hours_end': 'GATE_QUIET_HOURS_END',
    'gate_base_threshold': 'GATE_BASE_THRESHOLD',
    'feedback_ignore_timeout_sec': 'FEEDBACK_IGNORE_TIMEOUT_SEC',
    'silent_mode_default_hours': 'SILENT_MODE_DEFAULT_HOURS',
    'feedback_accept_delta': 'FEEDBACK_ACCEPT_DELTA',
    'feedback_reject_delta': 'FEEDBACK_REJECT_DELTA',
    'feedback_skip_delta': 'FEEDBACK_IGNORE_DELTA',
    'feedback_timeout_delta': 'FEEDBACK_TIMEOUT_DELTA',
    'feedback_offset_half_life_sec': 'FEEDBACK_OFFSET_HALF_LIFE_SEC',
    'feedback_ignore_streak_reset_sec': 'FEEDBACK_IGNORE_STREAK_RESET_SEC',
    'feedback_accept_pause_sec': 'FEEDBACK_ACCEPT_TOPIC_PAUSE_SEC',
    'feedback_reject_pause_sec': 'FEEDBACK_REJECT_TOPIC_PAUSE_SEC',
    'feedback_ignore_pause_sec': 'FEEDBACK_IGNORE_PAUSE_SEC',
    'feedback_ignore_pause_step_sec': 'FEEDBACK_IGNORE_PAUSE_STEP_SEC',
    'feedback_ignore_pause_max_sec': 'FEEDBACK_IGNORE_PAUSE_MAX_SEC',
    'proactive_tts_enabled': 'PROACTIVE_TTS_ENABLED',
    'proactive_wechat_enabled': 'PROACTIVE_WECHAT_ENABLED',
    'max_decisions_per_hour': 'PROACTIVE_MAX_DECISIONS_PER_HOUR',
    'min_helpfulness': 'OPPORTUNITY_MIN_HELPFULNESS',
}


class ProactiveSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, strict=True)
    patrol_interval_sec: int = Field(ge=15, le=3600, strict=True)
    long_work_threshold_min: int = Field(ge=1, le=1440, strict=True)
    slacking_threshold_min: int = Field(ge=1, le=1440, strict=True)
    idle_threshold_min: int = Field(ge=1, le=1440, strict=True)
    periodic_chat_threshold_hours: int = Field(ge=1, le=168, strict=True)
    gate_min_interval_min: int = Field(ge=0, le=1440, strict=True)
    gate_max_daily_proactive: int = Field(ge=0, le=100, strict=True)
    gate_quiet_hours_start: int = Field(ge=0, le=23, strict=True)
    gate_quiet_hours_end: int = Field(ge=0, le=23, strict=True)
    gate_base_threshold: float = Field(ge=.1, le=.9)
    feedback_ignore_timeout_sec: int = Field(ge=60, le=1800, strict=True)
    silent_mode_default_hours: float = Field(gt=0, le=24)
    feedback_accept_delta: float = Field(ge=-.3, le=0)
    feedback_reject_delta: float = Field(ge=0, le=.3)
    feedback_skip_delta: float = Field(ge=0, le=.3)
    feedback_timeout_delta: float = Field(ge=0, le=.3)
    feedback_offset_half_life_sec: int = Field(ge=3600, le=366 * 86400, strict=True)
    feedback_ignore_streak_reset_sec: int = Field(ge=3600, le=30 * 86400, strict=True)
    feedback_accept_pause_sec: int = Field(ge=60, le=86400, strict=True)
    feedback_reject_pause_sec: int = Field(ge=60, le=86400, strict=True)
    feedback_ignore_pause_sec: int = Field(ge=60, le=86400, strict=True)
    feedback_ignore_pause_step_sec: int = Field(ge=0, le=86400, strict=True)
    feedback_ignore_pause_max_sec: int = Field(ge=60, le=86400, strict=True)
    proactive_tts_enabled: bool
    proactive_wechat_enabled: bool
    max_decisions_per_hour: int = Field(ge=1, le=60, strict=True)
    min_helpfulness: float = Field(ge=0, le=1)

    @model_validator(mode='after')
    def evidence_and_bounds(self):
        if not self.feedback_timeout_delta <= self.feedback_skip_delta <= self.feedback_reject_delta:
            raise ValueError('超时信号的权重不能高于明确跳过，跳过的权重不能高于明确拒绝')
        if self.feedback_ignore_pause_max_sec < self.feedback_ignore_pause_sec:
            raise ValueError('退避上限不能低于首次间隔')
        return self


def current_settings() -> dict:
    return {name: getattr(C, constant) for name, constant in FIELDS.items()}


def validated_settings(patch: dict) -> dict:
    return ProactiveSettings.model_validate({**current_settings(), **patch}).model_dump()


def apply_settings(values: dict, engine=None):
    for name, value in values.items():
        setattr(C, FIELDS[name], value)
    if engine:
        engine.patrol_interval = values['patrol_interval_sec']
        gate = engine.gate
        gate.min_interval_minutes = values['gate_min_interval_min']
        gate.max_daily_proactive = values['gate_max_daily_proactive']
        gate.quiet_hours = (values['gate_quiet_hours_start'], values['gate_quiet_hours_end'])
        gate.base_threshold = values['gate_base_threshold']
        # A change in waiting time or policy invalidates any in-flight generated message.
        engine._policy_revision += 1

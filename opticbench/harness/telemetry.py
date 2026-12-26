"""Host-side accounting. Times are cumulative milliseconds, ratios token-weighted."""
from dataclasses import asdict, dataclass, fields

# Illustrative USD per million uncached / cached / output tokens, not billing data.
RATES = {"deepseek-chat": (0.27, 0.07, 1.10), "gpt-4o": (2.5, 1.25, 10.0),
         "gpt-4o-mini": (0.15, 0.075, 0.60)}


def extract_usage_metrics(usage_dict):
    usage = usage_dict or {}
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens")
                 or usage.get("cache_read_input_tokens") or 0)
    prompt = usage.get("prompt_tokens")
    if prompt is None:  # Native Anthropic input excludes both cache buckets.
        prompt = (usage.get("input_tokens") or 0) + cached + (usage.get("cache_creation_input_tokens") or 0)
    prompt = int(prompt)
    cached = max(0, min(cached, prompt))
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    return dict(prompt_tokens=prompt, cached_tokens=cached, uncached_prompt_tokens=prompt - cached,
                completion_tokens=completion, total_tokens=int(usage.get("total_tokens") or prompt + completion))


@dataclass
class StepTelemetry:
    prompt_tokens: int = 0
    cached_tokens: int = 0
    uncached_prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    ttft_ms: float = 0
    latency_ms: float = 0
    http_attempts: int = 0
    schema_tokens: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    schema_errors: int = 0
    doom_loop_triggers: int = 0
    claims_verified: int = 0
    estimated_cost_usd: float | None = None

    @property
    def cache_hit_ratio(self):
        return self.cached_tokens / self.prompt_tokens if self.prompt_tokens else 0.0

    def to_dict(self):
        return dict(asdict(self), cache_hit_ratio=self.cache_hit_ratio)

    @classmethod
    def from_response(cls, data, model, schema_tokens, elapsed_ms):
        timing = data.get("_telemetry") or {}
        latency = timing.get("latency_ms", elapsed_ms)
        step = cls(**extract_usage_metrics(data.get("usage")), schema_tokens=schema_tokens,
                   latency_ms=latency, ttft_ms=timing.get("ttft_ms", latency),
                   http_attempts=timing.get("http_attempts", 1))
        rates = RATES.get(data.get("model") or model)
        if rates and data.get("usage"):
            step.estimated_cost_usd = (step.uncached_prompt_tokens * rates[0] + step.cached_tokens * rates[1]
                                       + step.completion_tokens * rates[2]) / 1_000_000
        return step


@dataclass
class RunTelemetry(StepTelemetry):
    steps: int = 0

    def add(self, step):
        if not self.steps:
            self.estimated_cost_usd = 0.0
        for field in fields(StepTelemetry):
            a, b = getattr(self, field.name), getattr(step, field.name)
            setattr(self, field.name, None if a is None or b is None else a + b)
        self.steps += 1

"""
Token counting for the LLM calls of one run.

Every number here is what OpenAI reports in `response.usage` for a call that was answered (prompt_tokens,
completion_tokens, and the part of the prompt that was served from the prompt cache). Nothing is estimated.

A TokenTracker belongs to one job. Each call is recorded under
  - the screen it was made for (None = shared by the whole run: dimension brief, entity pools, connected universe ...)
  - the step ("stage") it belongs to (Row generation, Entity pools, Option planner ...)

A call that failed before OpenAI answered (timeout, rate limit, network) has no usage; it is counted in `failed_calls`
so retries stay visible, but it adds no tokens.
"""

SHARED = "(shared by the whole run)"


def _zero() -> dict:
    return {"calls": 0, "failed_calls": 0, "input": 0, "cached": 0, "output": 0}


def _add(bucket: dict, input_tokens: int, cached_tokens: int, output_tokens: int) -> None:
    bucket["calls"] += 1
    bucket["input"] += input_tokens
    bucket["cached"] += cached_tokens
    bucket["output"] += output_tokens


def _out(bucket: dict) -> dict:
    return {**bucket, "total": bucket["input"] + bucket["output"]}


def fmt(n: int) -> str:
    return f"{int(n):,}"


def line(bucket: dict) -> str:
    """'38,420 in (21,500 cached) / 6,110 out = 44,530 tokens, 6 call(s)'"""
    total = bucket["input"] + bucket["output"]
    cached = f" ({fmt(bucket['cached'])} cached)" if bucket["cached"] else ""
    failed = f", {bucket['failed_calls']} failed call(s) not counted" if bucket["failed_calls"] else ""
    return f"{fmt(bucket['input'])} in{cached} / {fmt(bucket['output'])} out = {fmt(total)} tokens, {bucket['calls']} call(s){failed}"


class TokenTracker:
    def __init__(self) -> None:
        self.total = _zero()
        self.by_stage: dict[str, dict] = {}
        self.by_screen: dict[str, dict] = {}
        self.by_screen_stage: dict[str, dict[str, dict]] = {}

    def _buckets(self, screen: str | None, stage: str):
        name = screen or SHARED
        return (
            self.total,
            self.by_stage.setdefault(stage, _zero()),
            self.by_screen.setdefault(name, _zero()),
            self.by_screen_stage.setdefault(name, {}).setdefault(stage, _zero()),
        )

    def record(self, screen: str | None, stage: str, input_tokens: int, cached_tokens: int, output_tokens: int) -> None:
        for b in self._buckets(screen, stage):
            _add(b, int(input_tokens or 0), int(cached_tokens or 0), int(output_tokens or 0))

    def record_failure(self, screen: str | None, stage: str) -> None:
        for b in self._buckets(screen, stage):
            b["failed_calls"] += 1

    # ---- reading ---------------------------------------------------------------------------------------------

    def screen_bucket(self, screen: str | None) -> dict | None:
        return self.by_screen.get(screen or SHARED)

    def screen_line(self, screen: str | None) -> str | None:
        b = self.screen_bucket(screen)
        return line(b) if b and (b["calls"] or b["failed_calls"]) else None

    def total_line(self) -> str | None:
        return line(self.total) if (self.total["calls"] or self.total["failed_calls"]) else None

    def stage_line(self) -> str:
        """'Row generation 61,200 · Entity pools 3,900 · ...' (input + output tokens, biggest first)"""
        items = sorted(self.by_stage.items(), key=lambda kv: kv[1]["input"] + kv[1]["output"], reverse=True)
        return " · ".join(f"{name} {fmt(b['input'] + b['output'])}" for name, b in items if b["calls"])

    def snapshot(self) -> dict:
        stages = [{"stage": k, **_out(v)} for k, v in sorted(self.by_stage.items(), key=lambda kv: -(kv[1]["input"] + kv[1]["output"]))]
        screens = []
        for name, b in self.by_screen.items():
            per_stage = [{"stage": k, **_out(v)} for k, v in sorted(self.by_screen_stage.get(name, {}).items(), key=lambda kv: -(kv[1]["input"] + kv[1]["output"]))]
            screens.append({"screen": name, "shared": name == SHARED, **_out(b), "stages": per_stage})
        return {"total": _out(self.total), "stages": stages, "screens": screens}
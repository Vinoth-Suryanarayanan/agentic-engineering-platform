"""
Agentic Engineering Platform — Core Patterns
Demonstrates: pre-hook interceptors, composable skills, evaluation loops

This is a simplified version of patterns used in a production agentic
engineering platform built at Salesforce — powering AgentForce and Agent Voice
features within Field Service Lightning.

Author: Vinoth Suryanarayanan
"""

from __future__ import annotations

import time
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from enum import Enum
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# Core Types
# ─────────────────────────────────────────────

class AgentPhase(Enum):
    PLAN = "plan"
    DESIGN = "design"
    CODE = "code"
    TEST = "test"
    EVALUATE = "evaluate"
    REMEDIATE = "remediate"


@dataclass
class AgentContext:
    """Shared context passed through the agent execution pipeline."""
    task_id: str
    phase: AgentPhase
    payload: dict[str, Any]
    metadata: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    halted: bool = False

    def halt(self, reason: str) -> None:
        """Signal the pipeline to stop execution."""
        self.halted = True
        self.errors.append(reason)
        logger.warning(f"[{self.task_id}] Pipeline halted: {reason}")


@dataclass
class EvaluationResult:
    passed: bool
    score: float          # 0.0 – 1.0
    feedback: str
    should_remediate: bool = False


# ─────────────────────────────────────────────
# Pre-hook Interceptor System
# ─────────────────────────────────────────────

class PreHookInterceptor(ABC):
    """
    Intercepts agent execution before a phase runs.
    Hooks can inspect, enrich, or halt the context.
    Composable — multiple hooks chain in registration order.
    """

    @abstractmethod
    def intercept(self, ctx: AgentContext) -> None: ...

    @property
    def name(self) -> str:
        return self.__class__.__name__


class IPRiskGuard(PreHookInterceptor):
    """Blocks execution if payload contains sensitive IP patterns."""

    BLOCKED_PATTERNS = {"internal_api_key", "customer_pii", "salesforce_secret"}

    def intercept(self, ctx: AgentContext) -> None:
        payload_str = str(ctx.payload).lower()
        for pattern in self.BLOCKED_PATTERNS:
            if pattern in payload_str:
                ctx.halt(f"IPRiskGuard: blocked pattern '{pattern}' detected")
                return
        logger.debug(f"[{ctx.task_id}] IPRiskGuard: passed")


class ContextEnricher(PreHookInterceptor):
    """Injects runtime metadata before execution."""

    def intercept(self, ctx: AgentContext) -> None:
        ctx.metadata["intercepted_at"] = time.time()
        ctx.metadata["phase"] = ctx.phase.value
        logger.debug(f"[{ctx.task_id}] ContextEnricher: metadata injected")


class RateLimiter(PreHookInterceptor):
    """Simple token-bucket rate limiter per task."""

    def __init__(self, max_calls_per_minute: int = 20):
        self._max = max_calls_per_minute
        self._calls: dict[str, list[float]] = {}

    def intercept(self, ctx: AgentContext) -> None:
        now = time.time()
        window = self._calls.setdefault(ctx.task_id, [])
        # Keep only calls within the last 60 seconds
        self._calls[ctx.task_id] = [t for t in window if now - t < 60]
        if len(self._calls[ctx.task_id]) >= self._max:
            ctx.halt(f"RateLimiter: exceeded {self._max} calls/min for task {ctx.task_id}")
            return
        self._calls[ctx.task_id].append(now)


# ─────────────────────────────────────────────
# Composable Skill Interface
# ─────────────────────────────────────────────

class Skill(ABC):
    """
    A discrete, composable unit of agent capability.
    Skills are stateless — all state lives in AgentContext.
    """

    @abstractmethod
    def execute(self, ctx: AgentContext) -> AgentContext: ...

    @property
    def name(self) -> str:
        return self.__class__.__name__


class CodeSynthesisSkill(Skill):
    """Generates code from a design spec in the context payload."""

    def execute(self, ctx: AgentContext) -> AgentContext:
        spec = ctx.payload.get("design_spec", "")
        if not spec:
            ctx.errors.append("CodeSynthesisSkill: no design_spec found")
            return ctx
        # In production: call Claude API here with the spec
        ctx.payload["generated_code"] = f"# Generated from spec:\n# {spec}\ndef solve(): pass"
        logger.info(f"[{ctx.task_id}] CodeSynthesisSkill: code generated")
        return ctx


class TestRunnerSkill(Skill):
    """Runs tests against generated code and records results."""

    def execute(self, ctx: AgentContext) -> AgentContext:
        code = ctx.payload.get("generated_code", "")
        if not code:
            ctx.errors.append("TestRunnerSkill: no generated_code to test")
            return ctx
        # In production: execute in sandboxed environment
        ctx.payload["test_results"] = {"passed": 3, "failed": 0, "coverage": 0.91}
        logger.info(f"[{ctx.task_id}] TestRunnerSkill: tests complete")
        return ctx


# ─────────────────────────────────────────────
# Evaluation Loop
# ─────────────────────────────────────────────

class EvaluationLoop:
    """
    Closed-loop quality gate. Evaluates output and decides:
    - Pass → continue to next phase
    - Remediate → retry with feedback (up to max_retries)
    - Fail → halt pipeline

    This is the core of what makes the system self-healing.
    """

    def __init__(
        self,
        evaluator: Callable[[AgentContext], EvaluationResult],
        remediation_skill: Optional[Skill] = None,
        max_retries: int = 2,
        pass_threshold: float = 0.8,
    ):
        self._evaluate = evaluator
        self._remediate = remediation_skill
        self._max_retries = max_retries
        self._threshold = pass_threshold

    def run(self, ctx: AgentContext) -> AgentContext:
        for attempt in range(self._max_retries + 1):
            result = self._evaluate(ctx)
            logger.info(
                f"[{ctx.task_id}] Evaluation attempt {attempt + 1}: "
                f"score={result.score:.2f} passed={result.passed}"
            )

            if result.passed and result.score >= self._threshold:
                ctx.metadata["evaluation"] = {"score": result.score, "attempts": attempt + 1}
                return ctx

            if result.should_remediate and self._remediate and attempt < self._max_retries:
                ctx.payload["remediation_feedback"] = result.feedback
                ctx = self._remediate.execute(ctx)
                continue

            # Out of retries or no remediation path
            ctx.halt(f"EvaluationLoop: failed after {attempt + 1} attempts. {result.feedback}")
            return ctx

        return ctx


# ─────────────────────────────────────────────
# Pipeline Orchestrator
# ─────────────────────────────────────────────

class AgentPipeline:
    """
    Orchestrates the full SDLC loop:
    hooks → skills → evaluation → (remediation →) next phase

    Design principles:
    - Fail fast: halt propagates immediately
    - Observable: every step is logged with task_id
    - Composable: hooks and skills are registered, not hardcoded
    """

    def __init__(self):
        self._hooks: list[PreHookInterceptor] = []
        self._skills: list[Skill] = []
        self._evaluation_loop: Optional[EvaluationLoop] = None

    def register_hook(self, hook: PreHookInterceptor) -> "AgentPipeline":
        self._hooks.append(hook)
        return self  # fluent API

    def register_skill(self, skill: Skill) -> "AgentPipeline":
        self._skills.append(skill)
        return self

    def set_evaluation_loop(self, loop: EvaluationLoop) -> "AgentPipeline":
        self._evaluation_loop = loop
        return self

    def run(self, ctx: AgentContext) -> AgentContext:
        # Phase 1: Pre-hook interception
        for hook in self._hooks:
            hook.intercept(ctx)
            if ctx.halted:
                logger.warning(f"[{ctx.task_id}] Halted by hook: {hook.name}")
                return ctx

        # Phase 2: Skill execution chain
        for skill in self._skills:
            ctx = skill.execute(ctx)
            if ctx.halted:
                logger.warning(f"[{ctx.task_id}] Halted by skill: {skill.name}")
                return ctx

        # Phase 3: Evaluation loop (optional)
        if self._evaluation_loop:
            ctx = self._evaluation_loop.run(ctx)

        return ctx


# ─────────────────────────────────────────────
# Example Usage
# ─────────────────────────────────────────────

def example_evaluator(ctx: AgentContext) -> EvaluationResult:
    """Simple evaluator: passes if tests ran and coverage is high enough."""
    results = ctx.payload.get("test_results", {})
    if not results:
        return EvaluationResult(passed=False, score=0.0, feedback="No test results found", should_remediate=True)
    coverage = results.get("coverage", 0.0)
    passed = results.get("failed", 1) == 0 and coverage >= 0.85
    return EvaluationResult(
        passed=passed,
        score=coverage,
        feedback=f"Coverage: {coverage:.0%}" if passed else f"Coverage too low: {coverage:.0%}",
        should_remediate=not passed,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    # Build the pipeline
    pipeline = (
        AgentPipeline()
        .register_hook(IPRiskGuard())
        .register_hook(ContextEnricher())
        .register_hook(RateLimiter(max_calls_per_minute=10))
        .register_skill(CodeSynthesisSkill())
        .register_skill(TestRunnerSkill())
        .set_evaluation_loop(
            EvaluationLoop(
                evaluator=example_evaluator,
                max_retries=2,
                pass_threshold=0.85,
            )
        )
    )

    # Run a task through the pipeline
    ctx = AgentContext(
        task_id="task-001",
        phase=AgentPhase.CODE,
        payload={"design_spec": "Implement a retry decorator with exponential backoff"},
    )

    result = pipeline.run(ctx)

    print(f"\n{'=' * 50}")
    print(f"Task: {result.task_id}")
    print(f"Halted: {result.halted}")
    print(f"Errors: {result.errors or 'none'}")
    print(f"Evaluation: {result.metadata.get('evaluation', 'n/a')}")
    print(f"{'=' * 50}")

"""Team 建单状态机：按抓包时序推进，可断点续跑。

抓包（成功）的时序：

    create(5 席) → read → update_email → elements(5 席总价)
    → update(目标席位) → elements(目标金额) → consumers ×2
    → taxes → update_tax_id → ctoken → confirm → intent

`create_checkout` 目前是同步一把梭，无法在中途插入 Elements 与改席位，
因此这里把每一步拆成独立阶段，状态全部落在可序列化的 checkpoint 里。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

#: 与抓包一致的阶段顺序；`elements_after_update` 之前的所有阶段都必须先完成。
PHASES: List[str] = [
    "create",
    # Elements must follow the checkout immediately: the customer session expires
    # in seconds, and the order pipeline can otherwise spend 30s before it runs.
    "elements_before_update",
    "read",
    "update_email",
    "update_seats",
    "elements_after_update",
    "consumers",
    "taxes",
    "update_tax_id",
    "ready",
]


class TeamFlowError(RuntimeError):
    def __init__(self, phase: str, message: str, detail: Optional[Dict[str, Any]] = None):
        self.phase = phase
        self.detail = detail or {}
        super().__init__(f"{phase}: {message}")


@dataclass
class TeamFlow:
    """一次 Team 建单的推进器。

    `handlers` 按阶段名注册具体调用；每步成功后写回 checkpoint，
    再次启动时从 `next_phase` 继续，不会重复建单。
    """

    handlers: Dict[str, Callable[["TeamFlow"], Any]]
    checkpoint: Dict[str, Any] = field(default_factory=dict)

    @property
    def next_phase(self) -> str:
        done = self.checkpoint.get("completed") or []
        for phase in PHASES:
            if phase not in done:
                return phase
        return "ready"

    def _finish(self, phase: str, value: Any) -> None:
        self.checkpoint.setdefault("completed", []).append(phase)
        if isinstance(value, dict):
            self.checkpoint.update(value)
        else:
            self.checkpoint[phase] = value

    def run(self, *, until: str = "ready") -> Dict[str, Any]:
        """推进到 `until`（不含）为止；遇到未知阶段或处理失败立即抛出。"""
        while True:
            phase = self.next_phase
            if phase == until or phase == "ready":
                return self.checkpoint
            handler = self.handlers.get(phase)
            if handler is None:
                raise TeamFlowError(phase, "缺少阶段处理器")
            try:
                self._finish(phase, handler(self))
            except TeamFlowError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise TeamFlowError(phase, str(exc)[:200]) from exc

    def reset_after(self, phase: str) -> None:
        """回退：丢弃 `phase` 及其之后的所有进度，用于重报价。"""
        index = PHASES.index(phase)
        keep = set(PHASES[:index])
        done = [p for p in self.checkpoint.get("completed", []) if p in keep]
        self.checkpoint["completed"] = done


class TeamDriver:
    """The operations the flow needs; the real client and tests both implement it."""

    def create(self, seats: int) -> Dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError

    def read(self) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def update_email(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def elements(self) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def update_seats(self, seats: int) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def consumers(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def taxes(self) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def update_tax_id(self) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError


def build_handlers(driver: TeamDriver, *, initial_seats: int = 5,
                   target_seats: int = 1) -> Dict[str, Callable[[TeamFlow], Any]]:
    """Wire the capture order onto a driver.

    The checkout is always created with `initial_seats` (the platform floor the
    capture used) and only then updated to `target_seats`.
    """

    def create(flow: TeamFlow):
        return driver.create(initial_seats)

    def read(flow: TeamFlow):
        return driver.read()

    def update_email(flow: TeamFlow):
        driver.update_email()
        return {"email_sent": True}

    def elements_before(flow: TeamFlow):
        if hasattr(driver, "elements_amount"):
            driver.elements_amount = int(flow.checkpoint.get("create_total_minor") or 0)
        return driver.elements()

    def update_seats(flow: TeamFlow):
        return driver.update_seats(target_seats)

    def elements_after(flow: TeamFlow):
        if hasattr(driver, "elements_amount"):
            driver.elements_amount = int(flow.checkpoint.get("update_total_minor") or 0)
        return driver.elements()

    def consumers(flow: TeamFlow):
        driver.consumers()
        return {"consumers_done": True}

    def taxes(flow: TeamFlow):
        return driver.taxes()

    def update_tax_id(flow: TeamFlow):
        return driver.update_tax_id()

    return {
        "create": create,
        "read": read,
        "update_email": update_email,
        "elements_before_update": elements_before,
        "update_seats": update_seats,
        "elements_after_update": elements_after,
        "consumers": consumers,
        "taxes": taxes,
        "update_tax_id": update_tax_id,
    }

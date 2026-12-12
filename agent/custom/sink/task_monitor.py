# -*- coding: utf-8 -*-
"""
通用任务监控、死循环/超时看门狗与自动运行报告探针

适用范围：
  - 同时服务于 简体中文（base/win32）与 繁体中文（resource_tw），不依赖任何单一语系规则。
  - 在任务运行期间自动记录每个任务的耗时、有效动作数、失败/卡点节点与错误截图；
  - 发现节点原地死循环或单任务超时卡死时主动呼叫 tasker.post_stop() 止损，避免刷出上 GB 死循环日志；
  - 每次任务结束后实时刷新一份人类可直接双击查看的体检报告：debug/last_run_report.txt。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import datetime
import os
from pathlib import Path
import threading
import time
from typing import Any

from maa.agent.agent_server import AgentServer
from maa.event_sink import NotificationType
from maa.tasker import Tasker, TaskerEventSink

from ..utils.Logger import Logger

logger = Logger("TaskMonitor")


# ============================================================================
# 可调阈值配置区（全部使用直观数值与中文说明，方便日后直接微调）
# ============================================================================

# 普通日常/周常/商店任务允许的最长 wall-clock 运行时间（秒），超过即判为卡死并强制止损
DEFAULT_TASK_TIMEOUT_SEC = 240

# 战斗/肉鸽/剧情类长任务允许的最长时间上限（秒），防止正常长战斗被误杀
LONG_TASK_TIMEOUT_SEC = 1800

# 普通任务中同一个节点连续命中多少次后，在 debug/agent.log 记录一次预警
NODE_LOOP_WARN_LIMIT = 25

# 普通任务中同一个节点累计命中多少次后，判定为死循环并强制止损（post_stop）
NODE_LOOP_STOP_LIMIT = 80

# 长任务（肉鸽/超弦/战斗等）允许的更高节点循环上限
LONG_NODE_LOOP_STOP_LIMIT = 400

# 同一个节点在 NextList 阶段连续未匹配多少轮，打印一次「疑似卡住等待中」提示（不终止任务）
NEXT_LIST_STUCK_POLLS = 10

# 前后两个任务间隔超过多少秒后，视为全新一轮执行（清空内存历史并重新生成新报告）
SESSION_GAP_SECONDS = 120

# 任务入口名包含以下关键字时，自动套用长任务阈值
LONG_TASK_KEYWORDS = (
    "乐土",
    "超弦",
    "洗词缀",
    "过剧情",
    "自动战斗",
    "万象虚境",
    "记忆战场",
    "拓境",
    "攻略",
)

# 框架内部辅助/通知型虚拟任务，不纳入用户视角的任务统计与看门狗计时
IGNORED_ENTRIES = (
    "MaaTaskerPostStop",
    "自定义信息_为了防止重复所以名字长一点",
    "custom通知",
)

# 返回/统计类收尾节点：尽量不让它们掩盖真正有意义的最后一个业务节点名
TRIVIAL_END_NODES = (
    "识别水晶",
    "成功进入游戏主菜单",
    "点击返回主菜单",
)


# ============================================================================
# 辅助数据结构与 Context 事件桥接
# ============================================================================

@dataclass
class _TaskRunState:
    """记录单个顶层任务从开始到结束的完整体检状态。"""

    task_id: int
    entry: str
    is_long_task: bool
    start_epoch: float
    start_str: str
    end_epoch: float | None = None
    end_str: str = ""
    status: str = "running"          # running / succeeded / failed
    real_actions: int = 0            # 真实有效动作次数（排除 None 与 DoNothing）
    last_node: str = ""              # 最后一个非收尾型节点名称
    failed_node: str = ""            # 识别或动作失败的具体节点
    node_hits: dict[str, int] = field(default_factory=dict)
    warned_loop_nodes: set[str] = field(default_factory=set)
    stuck_node: str = ""
    stuck_polls: int = 0
    stuck_warned: bool = False
    watchdog_reason: str = ""        # "" / "timeout" / "loop"
    watchdog_detail: str = ""
    error_shots: list[str] = field(default_factory=list)
    verdict: str = ""


def _format_clock(epoch: float) -> str:
    """把时间戳格式化为本地 HH:MM:SS 字符串，方便日志和报告对齐展示。"""
    return datetime.datetime.fromtimestamp(epoch).strftime("%H:%M:%S")


def _format_datetime(epoch: float) -> str:
    """把时间戳格式化为本地 YYYY-MM-DD HH:MM:SS。"""
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _extract_node_name(detail: Any) -> str:
    """兼容不同版本的 detail 结构，尽量提取可读节点名称。"""
    if detail is None:
        return ""
    name = getattr(detail, "name", "") or ""
    if not name and hasattr(detail, "node_details"):
        name = getattr(detail.node_details, "name", "") or ""
    if not name and hasattr(detail, "entry"):
        name = getattr(detail, "entry", "") or ""
    return str(name)


def _extract_action_type(detail: Any) -> str | None:
    """从动作事件详情中提取动作类型（如 Click / LongPress / DoNothing）。"""
    if detail is None:
        return None
    action = getattr(detail, "action", None)
    if action is None and hasattr(detail, "action_details"):
        action = getattr(detail.action_details, "action", None)
    return action


def _create_context_sink(monitor: "TaskMonitorSink"):
    """防御性地构建节点级 ContextEventSink。

    为什么不直接使用 @AgentServer.context_sink() 装饰器：
      不同版本的 MFW 嵌入式转换器未必像 tasker_sink 那样自动注册模块级 context_sink；
      改为由 TaskMonitorSink 在任务启动时通过 tasker.add_context_sink() 主动挂载，
      同时在缺乏 ContextEventSink 时安全降级，确保绝不阻塞整个 Agent 启动。
    """
    try:
        from maa.context import ContextEventSink
    except ImportError:
        logger.debug("当前 MaaFramework 绑定未提供 ContextEventSink，将退回仅使用 Tasker 级监控")
        return None

    class _NodeWatchdogSink(ContextEventSink):
        """转发节点与 NextList 细粒度事件给 TaskMonitorSink 的轻量适配器。"""

        def on_node_pipeline_node(self, context, noti_type, detail):
            try:
                monitor._on_node_pipeline(context, noti_type, detail)
            except Exception as exc:
                logger.debug(f"节点生命周期回调异常已隔离: {exc}")

        def on_node_action(self, context, noti_type, detail):
            try:
                monitor._on_node_action(context, noti_type, detail)
            except Exception as exc:
                logger.debug(f"节点动作回调异常已隔离: {exc}")

        def on_node_next_list(self, context, noti_type, detail):
            try:
                monitor._on_node_next_list(context, noti_type, detail)
            except Exception as exc:
                logger.debug(f"NextList 轮询回调异常已隔离: {exc}")

    return _NodeWatchdogSink()


# ============================================================================
# 核心监控器：由 MFW 嵌入式加载器自动扫描并注册
# ============================================================================

@AgentServer.tasker_sink()
class TaskMonitorSink(TaskerEventSink):
    """通用任务运行监控、卡死看门狗与体检报告生成器。"""

    def __init__(self, app_root: Path | None = None):
        super().__init__()
        self._lock = threading.Lock()
        self._current: _TaskRunState | None = None
        self._history: list[_TaskRunState] = []
        self._timer: threading.Timer | None = None
        self._attached_taskers: set[int] = set()
        # 持有已挂载的 context sink 引用，防止底层仅保存弱引用导致被 Python GC 回收
        self._context_sinks: dict[int, Any] = {}
        self._active_tasker: Tasker | None = None
        self._session_start_str: str = ""
        self._last_end_epoch: float = 0.0
        self._claimed_shots: set[str] = set()
        # __file__ 位于 <app_root>/agent/custom/sink/task_monitor.py，上溯 3 层即运行根目录
        self._app_root = (
            Path(app_root)
            if app_root is not None
            else Path(__file__).resolve().parents[3]
        )

    # ------------------------------------------------------------------
    # Tasker 任务级事件入口（严禁在回调内再发起 post_task / run_task 以防重入死锁）
    # ------------------------------------------------------------------

    def on_tasker_task(
        self,
        tasker: Tasker,
        noti_type: NotificationType,
        detail: TaskerEventSink.TaskerTaskDetail,
    ):
        """监听任务开始、成功与失败，统一记录状态并驱动看门狗与报告输出。"""
        try:
            entry = getattr(detail, "entry", "") or ""
            if not entry or entry in IGNORED_ENTRIES:
                return

            if noti_type == NotificationType.Starting:
                self._handle_task_starting(tasker, detail, entry)
            elif noti_type in (NotificationType.Succeeded, NotificationType.Failed):
                self._handle_task_finished(tasker, noti_type, detail, entry)
        except Exception as exc:
            # 监控探针自身任何异常都必须吞掉并记日志，绝不影响主流程执行
            logger.warning(f"TaskMonitor 处理任务事件异常: {exc}")

    def _handle_task_starting(self, tasker: Tasker, detail: Any, entry: str):
        """初始化当前任务体检状态，挂载节点监听并启动超时看门狗定时器。"""
        now = time.time()
        task_id = int(getattr(detail, "task_id", 0) or 0)
        is_long = any(kw in entry for kw in LONG_TASK_KEYWORDS)
        timeout_sec = LONG_TASK_TIMEOUT_SEC if is_long else DEFAULT_TASK_TIMEOUT_SEC

        # 在锁外延迟创建 context sink（仅首次遇见该 tasker 实例时挂载一次）
        tid_obj = id(tasker)
        if tid_obj not in self._attached_taskers:
            self._attached_taskers.add(tid_obj)
            self._attach_context_sink(tasker, tid_obj)

        with self._lock:
            self._cancel_timer_locked()
            self._active_tasker = tasker

            # 如果距离上个任务结束已超过会话间隔，说明玩家开启了新一轮日常，清空旧报告历史
            if self._last_end_epoch > 0 and (now - self._last_end_epoch) > SESSION_GAP_SECONDS:
                self._history.clear()
                self._claimed_shots.clear()
                self._session_start_str = _format_datetime(now)
            elif not self._session_start_str:
                self._session_start_str = _format_datetime(now)

            self._current = _TaskRunState(
                task_id=task_id,
                entry=entry,
                is_long_task=is_long,
                start_epoch=now,
                start_str=_format_clock(now),
            )

            timer = threading.Timer(
                timeout_sec,
                self._on_watchdog_timeout,
                args=(tasker, task_id, entry, timeout_sec),
            )
            timer.daemon = True
            timer.start()
            self._timer = timer

        kind_tag = "长任务" if is_long else "常规"
        logger.info(f"[任务开始] {entry} (task_id={task_id}, 模式={kind_tag}, 看门狗={timeout_sec}s)")

    def _handle_task_finished(
        self,
        tasker: Tasker,
        noti_type: NotificationType,
        detail: Any,
        entry: str,
    ):
        """收敛任务结果，补充兜底明细与错误截图，写入日志并刷新体检报告文件。"""
        now = time.time()
        task_id = int(getattr(detail, "task_id", 0) or 0)
        failed = noti_type == NotificationType.Failed

        with self._lock:
            self._cancel_timer_locked()
            state = self._current
            # 防御性兜底：若中间丢失了 Starting 事件，仍能补建记录
            if state is None or state.task_id != task_id:
                state = _TaskRunState(
                    task_id=task_id,
                    entry=entry,
                    is_long_task=any(kw in entry for kw in LONG_TASK_KEYWORDS),
                    start_epoch=now,
                    start_str=_format_clock(now),
                )
            state.end_epoch = now
            state.end_str = _format_clock(now)
            state.status = "failed" if failed else "succeeded"
            self._current = None
            self._last_end_epoch = now

        # 当精简回调没拿到节点/动作数据时（例如底层无 ContextEventSink），从 Tasker 详情接口兜底补齐
        if state.real_actions == 0 and not state.last_node:
            self._populate_from_task_detail(tasker, state)

        # 关联本次任务时间窗内新生成的 on_error 错误截图
        state.error_shots = self._collect_recent_error_shots(state.start_epoch, now)

        # 统一判定清晰可读的任务结论
        if state.watchdog_reason == "loop":
            state.verdict = "🔁 死循环看门狗止损"
        elif state.watchdog_reason == "timeout":
            state.verdict = "⏱ 超时看门狗止损"
        elif state.status == "failed":
            state.verdict = "❌ 执行失败"
        elif state.real_actions == 0:
            state.verdict = "⚠ 可疑：0动作"
        else:
            state.verdict = "✅ 正常完成"

        dur = max(0.0, now - state.start_epoch)
        last_txt = state.last_node or "无命中节点"
        summary_line = (
            f"[{state.verdict}] {state.entry} | 耗时 {dur:.1f}s | "
            f"有效动作 {state.real_actions} 次 | 最后节点: {last_txt}"
        )

        # 根据结论分级写入 debug/agent.log，便于一眼定位异常
        if state.watchdog_reason or state.status == "failed":
            logger.error(summary_line)
            if state.failed_node:
                logger.error(f"  ↳ 失败/卡点节点: {state.failed_node}")
            if state.watchdog_detail:
                logger.error(f"  ↳ 看门狗详情: {state.watchdog_detail}")
            if state.error_shots:
                logger.error(f"  ↳ 错误截图: {', '.join(state.error_shots)}")
        elif state.real_actions == 0:
            logger.warning(summary_line)
        else:
            logger.info(summary_line)

        with self._lock:
            self._history.append(state)
            snapshot = list(self._history)
            session_start = self._session_start_str or _format_datetime(now)

        self._write_report(snapshot, session_start)

    # ------------------------------------------------------------------
    # Context 节点级监控与双看门狗（死循环 + 卡住轮询）
    # ------------------------------------------------------------------

    def _attach_context_sink(self, tasker: Tasker, tid_obj: int):
        """向 Tasker 挂载节点级监听；若接口不可用则安静退回基础模式。"""
        add_fn = getattr(tasker, "add_context_sink", None)
        if not callable(add_fn):
            return
        ctx_sink = _create_context_sink(self)
        if ctx_sink is None:
            return
        try:
            add_fn(ctx_sink)
            self._context_sinks[tid_obj] = ctx_sink
            logger.debug("已为 Tasker 挂载节点级看门狗 (ContextEventSink)")
        except Exception as exc:
            logger.debug(f"挂载 ContextEventSink 失败，退回 Tasker 级兜底: {exc}")

    def _on_node_pipeline(self, context: Any, noti_type: NotificationType, detail: Any):
        """统计单任务内节点重复次数，识别死循环并实时触发止损。"""
        name = _extract_node_name(detail)
        if not name or name in IGNORED_ENTRIES:
            return

        stop_tasker: Tasker | None = None
        stop_msg = ""
        warn_msg = ""

        with self._lock:
            state = self._current
            if state is None or state.status != "running":
                return

            if noti_type == NotificationType.Failed:
                state.failed_node = name
                return

            if noti_type == NotificationType.Succeeded and name not in TRIVIAL_END_NODES:
                state.last_node = name
                # 节点一旦成功推进，说明刚才的 NextList 等待已经解开，重置卡住计数器
                state.stuck_polls = 0
                state.stuck_warned = False

            # 仅在 Starting 时递增命中次数（若绑定未发出 Starting 则在 Succeeded 兜底计数），
            # 防止同一个节点执行一次被 Starting + Succeeded 重复算作 2 次。
            if noti_type == NotificationType.Starting:
                hits = state.node_hits.get(name, 0) + 1
                state.node_hits[name] = hits
            elif noti_type == NotificationType.Succeeded and state.node_hits.get(name, 0) == 0:
                hits = 1
                state.node_hits[name] = 1
            else:
                return

            if hits == NODE_LOOP_WARN_LIMIT and name not in state.warned_loop_nodes:
                state.warned_loop_nodes.add(name)
                warn_msg = f"[⚠ 高频循环预警] 任务 {state.entry} 中节点「{name}」已连续命中 {hits} 次"

            stop_limit = LONG_NODE_LOOP_STOP_LIMIT if state.is_long_task else NODE_LOOP_STOP_LIMIT
            loop_snapshot = None
            session_start = ""
            if hits >= stop_limit and not state.watchdog_reason:
                state.watchdog_reason = "loop"
                state.verdict = "🔁 死循环看门狗止损"
                state.watchdog_detail = f"节点「{name}」单任务重复执行达 {hits} 次（上限 {stop_limit}），触发死循环看门狗止损"
                state.failed_node = name
                stop_msg = state.watchdog_detail
                stop_tasker = getattr(context, "tasker", None) or self._active_tasker
                loop_snapshot = list(self._history) + [state]
                session_start = self._session_start_str or _format_datetime(state.start_epoch)

        if warn_msg:
            logger.warning(warn_msg)
        if stop_msg and stop_tasker is not None:
            logger.error(f"[🔁 死循环看门狗止损] {stop_msg}")
            if loop_snapshot:
                self._write_report(loop_snapshot, session_start)
            try:
                stop_tasker.post_stop()
            except Exception as exc:
                logger.error(f"死循环看门狗调用 post_stop 失败: {exc}")

    def _on_node_action(self, context: Any, noti_type: NotificationType, detail: Any):
        """统计真实点击/滑动等动作次数，识别「什么都没做就结束」的可疑任务。"""
        with self._lock:
            state = self._current
            if state is None or state.status != "running":
                return

            if noti_type == NotificationType.Failed:
                name = _extract_node_name(detail)
                if name:
                    state.failed_node = name
                return

            if noti_type == NotificationType.Succeeded:
                act = _extract_action_type(detail)
                if act not in (None, "DoNothing", ""):
                    state.real_actions += 1

    def _on_node_next_list(self, context: Any, noti_type: NotificationType, detail: Any):
        """监测 NextList 连续空转次数，连续 10 次未匹配时提前告警「疑似卡住等待中」。"""
        name = _extract_node_name(detail) or "未知节点"
        warn_msg = ""

        with self._lock:
            state = self._current
            if state is None or state.status != "running":
                return

            if noti_type == NotificationType.Succeeded:
                state.stuck_polls = 0
                state.stuck_node = ""
                state.stuck_warned = False
                return

            if noti_type != NotificationType.Failed:
                return

            if state.stuck_node == name:
                state.stuck_polls += 1
            else:
                state.stuck_node = name
                state.stuck_polls = 1
                state.stuck_warned = False

            if state.stuck_polls == NEXT_LIST_STUCK_POLLS and not state.stuck_warned:
                state.stuck_warned = True
                warn_msg = f"[⏳ 疑似卡住等待中] 停在节点「{name}」已连续未匹配 {state.stuck_polls} 次"

        if warn_msg:
            logger.warning(warn_msg)

    def _on_watchdog_timeout(self, tasker: Tasker, task_id: int, entry: str, limit_sec: int):
        """wall-clock 超时看门狗回调：严格核对 task_id，避免误杀后续已经切换的新任务。"""
        with self._lock:
            state = self._current
            if state is None or state.task_id != task_id or state.status != "running":
                return

            elapsed = time.time() - state.start_epoch
            state.watchdog_reason = "timeout"
            state.verdict = "⏱ 超时看门狗止损"
            state.watchdog_detail = (
                f"任务「{entry}」运行已达 {elapsed:.1f}s（超过上限 {limit_sec}s），"
                f"最后节点={state.last_node or '无'}，触发超时看门狗止损"
            )
            detail_msg = state.watchdog_detail
            snapshot = list(self._history) + [state]
            session_start = self._session_start_str or _format_datetime(state.start_epoch)

        logger.error(f"[⏱ 超时看门狗止损] {detail_msg}")
        self._write_report(snapshot, session_start)
        try:
            tasker.post_stop()
        except Exception as exc:
            logger.error(f"超时看门狗调用 post_stop 失败: {exc}")

    # ------------------------------------------------------------------
    # 兜底明细采集与原子写入体检报告
    # ------------------------------------------------------------------

    def _cancel_timer_locked(self):
        """在持锁状态下安全取消上一个看门狗定时器。"""
        if self._timer is not None:
            try:
                self._timer.cancel()
            except Exception:
                pass
            self._timer = None

    def _populate_from_task_detail(self, tasker: Tasker, state: _TaskRunState):
        """若无 ContextEventSink 数据，退回通过 Tasker.get_task_detail() 补齐节点与动作数。"""
        get_task = getattr(tasker, "get_task_detail", None)
        get_node = getattr(tasker, "get_node_detail", None)
        if not callable(get_task) or not callable(get_node):
            return
        try:
            td = get_task(state.task_id)
            if td is None:
                return
            node_ids = getattr(td, "node_id_list", None) or getattr(td, "nodes", None) or []
            for nid in node_ids:
                nd = get_node(nid)
                if nd is None:
                    continue
                nm = getattr(nd, "name", "") or ""
                if nm and nm not in TRIVIAL_END_NODES:
                    state.last_node = nm
                act = _extract_action_type(nd)
                if act not in (None, "DoNothing", ""):
                    state.real_actions += 1
        except Exception as exc:
            logger.debug(f"get_task_detail 兜底采集异常已忽略: {exc}")

    def _collect_recent_error_shots(self, start_epoch: float, end_epoch: float) -> list[str]:
        """收集本次任务时间窗口内在 debug/on_error/ 下新产生的错误截图。"""
        shot_dir = self._app_root / "debug" / "on_error"
        if not shot_dir.is_dir():
            return []
        found: list[str] = []
        try:
            # 按修改时间倒序，只捡出当前任务窗口内未被前序任务认领的截图
            candidates = sorted(
                shot_dir.glob("*.png"),
                key=lambda p: p.stat().st_mtime,
            )
            for img in candidates:
                rel = f"debug/on_error/{img.name}"
                if rel in self._claimed_shots:
                    continue
                mtime = img.stat().st_mtime
                if (start_epoch - 1.0) <= mtime <= (end_epoch + 3.0):
                    found.append(rel)
                    self._claimed_shots.add(rel)
        except Exception:
            pass
        return found

    def _write_report(self, history: list[_TaskRunState], session_start: str):
        """以原子替换方式写出 debug/last_run_report.txt，确保随时打开都是完整可读报告。"""
        if not history:
            return
        debug_dir = self._app_root / "debug"
        try:
            debug_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            return

        now_str = _format_datetime(time.time())
        lines = [
            "================================================================",
            "  MAA_bbb 任务运行自动体检报告 (TaskMonitor)",
            f"  本轮开始: {session_start} | 最后更新: {now_str}",
            "================================================================",
            "",
        ]

        total_dur = 0.0
        for idx, item in enumerate(history, 1):
            end_t = item.end_epoch if item.end_epoch is not None else time.time()
            dur = max(0.0, end_t - item.start_epoch)
            total_dur += dur
            last_txt = item.last_node or "无命中节点"
            lines.append(
                f"[{idx}] {item.start_str} | {item.verdict:<14s} | {item.entry} | "
                f"耗时 {dur:.1f}s | 动作 {item.real_actions} 次 | 最后节点: {last_txt}"
            )

            if item.failed_node:
                lines.append(f"    ↳ 失败/卡点节点: {item.failed_node}")
            if item.watchdog_detail:
                lines.append(f"    ↳ 看门狗详情: {item.watchdog_detail}")
            high_loops = [
                (k, v)
                for k, v in sorted(item.node_hits.items(), key=lambda kv: -kv[1])
                if v >= NODE_LOOP_WARN_LIMIT
            ]
            if high_loops:
                loop_txt = "、".join(f"{k} x{v}" for k, v in high_loops[:5])
                lines.append(f"    ↳ 高频重复节点: {loop_txt}")
            if item.error_shots:
                lines.append(f"    ↳ 错误截图: {', '.join(item.error_shots)}")

        cnt = Counter(item.verdict for item in history)
        lines.extend([
            "",
            "---------------------------- 汇总 ----------------------------",
            f"共 {len(history)} 个任务，累计耗时 {total_dur:.1f}s",
        ])
        for verdict_name, count in cnt.most_common():
            lines.append(f"  {verdict_name}: {count} 个")
        lines.append("================================================================")

        target = debug_dir / "last_run_report.txt"
        tmp = debug_dir / "last_run_report.txt.tmp"
        try:
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, target)
        except Exception as exc:
            logger.debug(f"写入体检报告失败: {exc}")

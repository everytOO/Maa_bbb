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
import subprocess
import sys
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

# 普通任务中同一个节点累计命中多少次后，判定为死循环并强制止损（优先注入单任务 StopTask，不中断队列）
NODE_LOOP_STOP_LIMIT = 80

# 软止损（单任务 StopTask）触发后，若仍连续再命中多少次（极端异常未退出），才退回全局 post_stop()
LOOP_HARD_FALLBACK_EXTRA = 5

# 超时看门狗触发软止损后，宽限多少秒等待当前节点自行落入 StopTask；仍卡死再退回 post_stop()
HARD_STOP_GRACE_SEC = 5.0

# 动态注入的单任务软止损节点名（只终止当前任务，绝不拉起全局 stopping_ 导致后续任务被跳过）
WATCHDOG_STOP_NODE = "_TaskMonitor_WatchdogStop"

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
    WATCHDOG_STOP_NODE,
    "自定义信息_为了防止重复所以名字长一点",
    "custom通知",
)

# 返回/统计类收尾节点：尽量不让它们掩盖真正有意义的最后一个业务节点名
TRIVIAL_END_NODES = (
    "识别水晶",
    "成功进入游戏主菜单",
    "点击返回主菜单",
)

# 业务结局如实分级关键字（用于即使框架返回 Succeeded，也能诚实区分：真实做成 / 正常跳过 / 缺资源 / 未确认）
# 注意：探测型/点击型节点（例如「有可提取的溢出体力」「凭证检查-有可领取奖励」）仅代表发起了动作，
#       必须由后继的确认节点或跳过节点决定最终结论，严禁一点就标为 ✅ 正常完成。
UNCONFIRMED_NODE_KEYWORDS = (
    "领取未确认",
    "购买未确认",
    "提取结果未确认",
    "选画未响应",
    "未检测到减负异常提示",
    "尝试多次未找到已完成标志",
)
RESOURCE_NODE_KEYWORDS = (
    "金币不足",
    "关闭获取小提示",
    "休假券不足",
    "挑战书不足",
    "挑战书是否为0",
    "资源不足",
    "体力不足",
    "体力已达上限无法提取",
    "无体力药",
    "次数不足",
    "无法派遣的S+任务",
)
# 只列「已确认落袋/动作完成」的节点关键字（避免将单纯的探测/点击节点误计为成功）
ACTION_DONE_NODE_KEYWORDS = (
    "奖励领取成功弹窗",
    "确认奖励",
    "确认远征奖励领取",
    "远征派遣结束",
    "溢出体力提取成功",
    "提取后体力槽已空",
    "点一下领取金币",
    "家园打工-可以打工",
    "打工-领奖励-有可领取奖励",
    "购买后弹窗处理",
    "购买成功提示",
    "购满售罄返回",
    "收工返回",
    "已购成功",
    "已购确认",
    "确认购买",
    "减负已确认",
    "确认减负奖励",
    "减负后领取奖励",
    "减负完成返回",
    "点击分享",
    "奖励获得弹窗-结束任务",
    "有可领取邮件",
    "舰团活跃奖励-奖励可领取",
)
SKIP_NODE_KEYWORDS = (
    "无可领取",
    "不可领取",
    "已购空",
    "已售空",
    "已买满",
    "数量已满",
    "今日已买过",
    "静默结束",
    "打不了工",
    "无秘宝可领取",
    "今日无需再减负",
    "未开启",
    "已领取完毕",
    "点击领取后领取失败",
    "奖励未满但已无可领取",
    "可提取体力为0",
    "无可减负条件",
    "无模拟作战室可点击",
    "已发布需求",
    "没货",
    "已远征",
    "已在远征中",
    "本周已限购跳过",
    "本周已售罄跳过",
    "未找到可购通行证",
    "未找到分享任务",
)

# 常见可能拦截跨进程模拟点击/键盘输入的安全防护进程（仅做只读进程名提示，绝不做任何绕过操作）
KNOWN_INPUT_BLOCK_PROCESSES = {
    "zhudongfangyu.exe": "360主动防御核心（ZhuDongFangYu.exe）",
    "360tray.exe": "360安全卫士（360tray.exe）",
    "hipsdaemon.exe": "火绒安全（HipsDaemon.exe）",
    "qqpcrtp.exe": "腾讯电脑管家（QQPCRTP.exe）",
}

# 涉及返回舰桥/通用输入失效诊断的节点名称
_RETURN_FAILURE_NODES = (
    "启动并进入游戏",
    "启动并进入游戏-未识别界面等待",
    "点击返回主菜单",
    "通用-按键Home返回主菜单",
    "通用-按键ESC返回",
)


def _classify_succeeded_outcome(hit_nodes: list[str], real_actions: int) -> str:
    """根据任务实际命中的业务节点与真实动作数，给出诚实不粉饰的最终结论。"""
    if real_actions == 0:
        return "⚠ 可疑：0动作"
    has_unconfirmed = any(any(k in n for k in UNCONFIRMED_NODE_KEYWORDS) for n in hit_nodes)
    if has_unconfirmed:
        return "⚠ 未确认/疑似未生效"
    has_action_done = any(any(k in n for k in ACTION_DONE_NODE_KEYWORDS) for n in hit_nodes)
    has_resource = any(any(k in n for k in RESOURCE_NODE_KEYWORDS) for n in hit_nodes)
    if has_resource and not has_action_done:
        return "⚠ 资源/条件不足"
    has_skip = any(any(k in n for k in SKIP_NODE_KEYWORDS) for n in hit_nodes)
    if has_skip and not has_action_done:
        return "⏭ 正常跳过"
    return "✅ 正常完成"


def _detect_security_processes() -> list[str]:
    """仅只读查询当前是否运行已知 HIPS/安全防护进程，用于输入失效时给出直观排错提示。"""
    if sys.platform != "win32":
        return []
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            creationflags=flags,
        )
    except Exception:
        return []

    running_lower = {
        line.split(",", 1)[0].strip('"').lower()
        for line in out.splitlines()
        if line.strip()
    }
    return [
        label
        for exe, label in KNOWN_INPUT_BLOCK_PROCESSES.items()
        if exe in running_lower
    ]


def _build_input_block_hint(state: _TaskRunState) -> str:
    """当返回舰桥失败或高频动作无效时，生成面向用户的可读排错建议。"""
    if not (state.watchdog_reason or state.status == "failed"):
        return ""
    is_return_stuck = (
        state.failed_node in _RETURN_FAILURE_NODES
        or state.last_node in _RETURN_FAILURE_NODES
        or (state.watchdog_reason == "loop" and state.real_actions >= 10)
    )
    if not is_return_stuck:
        return ""

    sec_procs = _detect_security_processes()
    if sec_procs:
        return (
            f"疑似模拟输入被安全软件拦截（检测到 {'、'.join(sec_procs)} 运行中；"
            "仅关闭托盘不会停止核心拦截）。请将本程序整个目录加入信任区/白名单，"
            "并以管理员身份运行；若仍无效请重启游戏后再试。"
        )
    return (
        "多次点击主菜单/返回与按键均未生效，请检查：① 是否以管理员身份运行；"
        "② 游戏窗口是否卡住或被防护软件拦截；③ 可尝试在控制器切换「桌面端（前台稳定）」。"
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
    soft_stop_requested: bool = False
    soft_stop_nodes: set[str] = field(default_factory=set)
    hard_stop_used: bool = False
    error_shots: list[str] = field(default_factory=list)
    verdict: str = ""
    diagnostic_hint: str = ""
    # 按底层 ID 去重同一任务内已统计过的节点/动作，彻底杜绝重复计数
    seen_node_start_ids: set[int] = field(default_factory=set)
    seen_node_done_ids: set[int] = field(default_factory=set)
    seen_action_ids: set[int] = field(default_factory=set)
    # 按执行顺序记录本次任务命中的节点（去重保留首次顺序），供最终结论如实分级
    hit_nodes: list[str] = field(default_factory=list)


def _format_clock(epoch: float) -> str:
    """把时间戳格式化为本地 HH:MM:SS 字符串，方便日志和报告对齐展示。"""
    return datetime.datetime.fromtimestamp(epoch).strftime("%H:%M:%S")


def _format_datetime(epoch: float) -> str:
    """把时间戳格式化为本地 YYYY-MM-DD HH:MM:SS。"""
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    """兼容属性访问与字典访问的统一取字段助手。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _tasker_handle_key(tasker: Any) -> int:
    """提取底层 C++ Tasker 句柄地址作为唯一键。

    为什么要提取 _handle：
      MaaFramework Python 绑定每次触发 TaskerEventSink 回调时都会新建一个 Python Tasker 包装对象，
      导致 id(tasker) 在不同任务间不断变化。若直接用 id(tasker) 去重，每个任务都会重新调用
      tasker.add_context_sink()，使后续任务同时挂载 N 份监听，命中计数呈 N 倍虚高并误触看门狗。
      用底层 _handle 地址去重（拿不到时退化为全局常量 0，只挂 1 次）即可根治此问题。
    """
    handle = getattr(tasker, "_handle", None)
    if handle is None:
        return 0
    val = getattr(handle, "value", None)
    if val is not None:
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0
    try:
        return int(handle)
    except (TypeError, ValueError):
        return 0


def _extract_node_name(detail: Any) -> str:
    """兼容不同版本的 detail 结构，尽量提取可读节点名称。"""
    if detail is None:
        return ""
    name = _get_field(detail, "name", "") or ""
    if not name:
        name = _get_field(_get_field(detail, "node_details"), "name", "") or ""
    if not name:
        raw = _get_field(detail, "raw_detail")
        if isinstance(raw, dict):
            name = raw.get("name") or _get_field(raw.get("node_details"), "name", "") or ""
    if not name:
        name = _get_field(detail, "entry", "") or ""
    return str(name)


def _extract_int_id(detail: Any, key: str) -> int:
    """从回调对象、子结构或 raw_detail 字典中安全提取整型事件 ID（如 node_id / action_id）。"""
    if detail is None:
        return 0
    cand = _get_field(detail, key)
    if not cand:
        raw = _get_field(detail, "raw_detail")
        if isinstance(raw, dict):
            cand = raw.get(key)
    try:
        return int(cand or 0)
    except (TypeError, ValueError):
        return 0


def _extract_action_type(detail: Any) -> str | None:
    """从动作事件、节点事件或节点详情中提取动作类型（如 Click / LongPress / DoNothing）。

    兼容 MaaFramework v5 绑定的三种常见载荷形态：
      1) detail.action（字符串或对象）
      2) detail.action_details（可能是对象，也可能是 JSON 解析后的 dict）
      3) detail.raw_detail["action_details"]["action"]
    """
    if detail is None:
        return None
    for container in (detail, _get_field(detail, "raw_detail")):
        if container is None:
            continue
        act = _get_field(container, "action")
        if isinstance(act, str) and act:
            return act
        if act is not None and not isinstance(act, (dict, int, float, bool)):
            sub = _get_field(act, "action") or _get_field(act, "type") or _get_field(act, "name")
            if isinstance(sub, str) and sub:
                return sub
        ad = _get_field(container, "action_details")
        if ad is not None:
            sub = _get_field(ad, "action")
            if isinstance(sub, str) and sub:
                return sub
    return None


def _extract_action_id(detail: Any) -> int:
    """提取动作唯一 ID，用于在 Node.Action 与 Node.PipelineNode 双路径兜底之间去重。"""
    aid = _extract_int_id(detail, "action_id")
    if aid:
        return aid
    for container in (detail, _get_field(detail, "raw_detail")):
        ad = _get_field(container, "action_details")
        if ad is not None:
            sub = _get_field(ad, "action_id")
            try:
                if sub:
                    return int(sub)
            except (TypeError, ValueError):
                pass
    return 0


def _create_context_sink(monitor: "TaskMonitorSink"):
    """防御性地构建节点级 ContextEventSink。

    为什么不直接使用 @AgentServer.context_sink() 装饰器，也不用字面量 class 语句：
      1) 不同版本的 MFW 嵌入式转换器未必像 tasker_sink 那样自动注册模块级 context_sink，
         改为由 TaskMonitorSink 在任务启动时通过 tasker.add_context_sink() 主动挂载；
      2) MFW 静态扫描器会扫描模块内所有继承 ContextEventSink 的 `class` 定义并发出
         「内置 agent sink 类不存在」警告，改用 type() 动态构造适配器可彻底消除该误报。
    """
    try:
        from maa.context import ContextEventSink
    except ImportError:
        logger.debug("当前 MaaFramework 绑定未提供 ContextEventSink，将退回仅使用 Tasker 级监控")
        return None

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

    adapter_cls = type(
        "_WatchdogAdapter",
        (ContextEventSink,),
        {
            "on_node_pipeline_node": on_node_pipeline_node,
            "on_node_action": on_node_action,
            "on_node_next_list": on_node_next_list,
        },
    )
    return adapter_cls()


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
        self._hard_stop_timer: threading.Timer | None = None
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

        # 仅在首次遇见底层 Tasker 句柄时挂载一次 context sink（严禁用 id(tasker)，防止包装对象不同导致重复挂载）
        handle_key = _tasker_handle_key(tasker)
        if handle_key not in self._attached_taskers:
            self._attached_taskers.add(handle_key)
            self._attach_context_sink(tasker, handle_key)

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

        # 当回调未统计到有效动作时，无条件通过 Tasker 详情接口兜底补齐（不以 last_node 为前提）
        if state.real_actions == 0:
            self._populate_from_task_detail(tasker, state)

        # 关联本次任务时间窗内新生成的 on_error 错误截图
        state.error_shots = self._collect_recent_error_shots(state.start_epoch, now)

        # 统一判定清晰可读且如实的任务结论（区分：正常做成 / 正常跳过 / 缺资源 / 未确认 / 失败止损）
        if state.watchdog_reason == "loop":
            state.verdict = "🔁 死循环看门狗止损"
        elif state.watchdog_reason == "timeout":
            state.verdict = "⏱ 超时看门狗止损"
        elif state.status == "failed":
            state.verdict = "❌ 执行失败"
        else:
            state.verdict = _classify_succeeded_outcome(state.hit_nodes, state.real_actions)

        state.diagnostic_hint = _build_input_block_hint(state)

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
            if state.diagnostic_hint:
                logger.warning(f"  ↳ 排错建议: {state.diagnostic_hint}")
        elif state.verdict.startswith("⚠"):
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

    def _try_inject_stop_task(self, context: Any, node_name: str) -> bool:
        """向当前节点动态注入一次性 StopTask 收尾节点，仅中止当前这一项任务。

        为什么不直接调 tasker.post_stop()：
          MaaFramework 的 tasker.post_stop() 会把底层 Tasker 的 stopping_ 旗标拉起。
          GUI（MFW）紧接着往队列派发下一项任务时，若还在 stopping_ 窗口内会被直接拒收
          （`stopping, ignore new post`），导致后续所有本来没问题的任务被整批跳过。
          通过 context.override_pipeline 把当前卡住节点的 next 改写成 DirectHit -> StopTask，
          实测可以干净退出当前任务，且完全不影响后续队列任务正常启动。
        """
        if context is None or not node_name or node_name in IGNORED_ENTRIES:
            return False
        override_fn = getattr(context, "override_pipeline", None)
        if not callable(override_fn):
            return False
        try:
            res = override_fn({
                WATCHDOG_STOP_NODE: {
                    "recognition": "DirectHit",
                    "action": "StopTask",
                    "next": [],
                },
                node_name: {
                    "next": [WATCHDOG_STOP_NODE],
                },
            })
            return res is not False
        except Exception as exc:
            logger.warning(f"注入单任务软止损节点失败（节点={node_name}）: {exc}")
            return False

    def _on_node_pipeline(self, context: Any, noti_type: NotificationType, detail: Any):
        """统计单任务内节点重复次数，识别死循环并实时触发止损。"""
        name = _extract_node_name(detail)
        if not name or name in IGNORED_ENTRIES:
            return

        stop_tasker: Tasker | None = None
        stop_msg = ""
        warn_msg = ""
        soft_inject_node = ""
        hard_fallback_msg = ""
        fallback_post_stop = False
        node_id = _extract_int_id(detail, "node_id")

        with self._lock:
            state = self._current
            if state is None or state.status != "running":
                return

            # 若看门狗已发出软止损（如超时定时器或前序 JumpBack 节点），拦截当前节点尽快导向 StopTask
            if state.soft_stop_requested and name not in state.soft_stop_nodes:
                state.soft_stop_nodes.add(name)
                soft_inject_node = name

            if noti_type == NotificationType.Failed:
                state.failed_node = name
                if soft_inject_node:
                    pass  # 释放锁后再注入，避免持锁重入回调
                return

            if noti_type == NotificationType.Succeeded:
                if node_id > 0:
                    if node_id in state.seen_node_done_ids:
                        return
                    state.seen_node_done_ids.add(node_id)
                if name not in state.hit_nodes:
                    state.hit_nodes.append(name)
                if name not in TRIVIAL_END_NODES:
                    state.last_node = name
                    # 节点一旦成功推进，说明刚才的 NextList 等待已经解开，重置卡住计数器
                    state.stuck_polls = 0
                    state.stuck_warned = False
                # 兜底：若底层绑定没有发出 on_node_action，但节点完成细节里带着有效动作，顺手补记
                act = _extract_action_type(detail)
                if act not in (None, "DoNothing", ""):
                    aid = _extract_action_id(detail)
                    if aid <= 0 or aid not in state.seen_action_ids:
                        if aid > 0:
                            state.seen_action_ids.add(aid)
                        state.real_actions += 1

            # 仅在 Starting 时递增命中次数（若绑定未发出 Starting 则在 Succeeded 兜底计数），
            # 用 node_id 去重并防止同一个节点被 Starting + Succeeded 算作 2 次。
            if noti_type == NotificationType.Starting:
                if node_id > 0:
                    if node_id in state.seen_node_start_ids:
                        return
                    state.seen_node_start_ids.add(node_id)
                hits = state.node_hits.get(name, 0) + 1
                state.node_hits[name] = hits
            elif noti_type == NotificationType.Succeeded and state.node_hits.get(name, 0) == 0:
                hits = 1
                state.node_hits[name] = 1
            else:
                hits = 0

            if hits > 0:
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
                    state.soft_stop_requested = True
                    state.soft_stop_nodes.add(name)
                    soft_inject_node = name
                    stop_msg = state.watchdog_detail
                    stop_tasker = getattr(context, "tasker", None) or self._active_tasker
                    loop_snapshot = list(self._history) + [state]
                    session_start = self._session_start_str or _format_datetime(state.start_epoch)
                elif (
                    state.watchdog_reason == "loop"
                    and hits >= stop_limit + LOOP_HARD_FALLBACK_EXTRA
                    and not state.hard_stop_used
                ):
                    state.hard_stop_used = True
                    stop_tasker = getattr(context, "tasker", None) or self._active_tasker
                    hard_fallback_msg = (
                        f"节点「{name}」软止损后仍继续命中至 {hits} 次，退回强制 post_stop()"
                    )
                    fallback_post_stop = True
            else:
                loop_snapshot = None
                session_start = ""

        if warn_msg:
            logger.warning(warn_msg)
        if stop_msg:
            logger.error(f"[🔁 死循环看门狗止损] {stop_msg}")
            if loop_snapshot:
                self._write_report(loop_snapshot, session_start)

        # 优先在当前回调上下文注入 StopTask（不拉起全局 stopping_，保障后续队列任务继续执行）
        if soft_inject_node and context is not None:
            injected = self._try_inject_stop_task(context, soft_inject_node)
            if not injected and stop_msg and stop_tasker is not None:
                with self._lock:
                    cur = self._current
                    if cur is not None and not cur.hard_stop_used:
                        cur.hard_stop_used = True
                        fallback_post_stop = True
                        hard_fallback_msg = "无法注入单任务 StopTask，退回调用 post_stop()"
        elif stop_msg and context is None and stop_tasker is not None:
            with self._lock:
                cur = self._current
                if cur is not None and not cur.hard_stop_used:
                    cur.hard_stop_used = True
                    fallback_post_stop = True
                    hard_fallback_msg = "回调缺少 Context 对象，退回调用 post_stop()"

        if fallback_post_stop and stop_tasker is not None:
            logger.warning(hard_fallback_msg)
            try:
                stop_tasker.post_stop()
            except Exception as exc:
                logger.error(f"死循环看门狗调用 post_stop 失败: {exc}")

    def _on_node_action(self, context: Any, noti_type: NotificationType, detail: Any):
        """统计真实点击/滑动等动作次数，识别「什么都没做就结束」的可疑任务。"""
        act_name = _extract_node_name(detail)
        if act_name in IGNORED_ENTRIES:
            return
        soft_inject_node = ""

        with self._lock:
            state = self._current
            if state is None or state.status != "running":
                return

            if (
                state.soft_stop_requested
                and act_name
                and act_name not in IGNORED_ENTRIES
                and act_name not in state.soft_stop_nodes
            ):
                state.soft_stop_nodes.add(act_name)
                soft_inject_node = act_name

            if noti_type == NotificationType.Failed:
                if act_name:
                    state.failed_node = act_name
            elif noti_type == NotificationType.Succeeded:
                act = _extract_action_type(detail)
                if act not in (None, "DoNothing", ""):
                    aid = _extract_action_id(detail)
                    if aid > 0:
                        if aid in state.seen_action_ids:
                            aid = -1
                        else:
                            state.seen_action_ids.add(aid)
                    if aid != -1:
                        state.real_actions += 1

        if soft_inject_node and context is not None:
            self._try_inject_stop_task(context, soft_inject_node)

    def _on_node_next_list(self, context: Any, noti_type: NotificationType, detail: Any):
        """监测 NextList 连续空转次数，连续 10 次未匹配时提前告警「疑似卡住等待中」。"""
        name = _extract_node_name(detail) or "未知节点"
        warn_msg = ""
        soft_inject_node = ""

        with self._lock:
            state = self._current
            if state is None or state.status != "running":
                return

            # 超时或死循环软止损触发后，只要当前节点还在 NextList 轮询中，就立即将其改写为 StopTask
            if (
                state.soft_stop_requested
                and name != "未知节点"
                and name not in IGNORED_ENTRIES
                and name not in state.soft_stop_nodes
            ):
                state.soft_stop_nodes.add(name)
                soft_inject_node = name

            if noti_type == NotificationType.Succeeded:
                state.stuck_polls = 0
                state.stuck_node = ""
                state.stuck_warned = False
            elif noti_type == NotificationType.Failed:
                if state.stuck_node == name:
                    state.stuck_polls += 1
                else:
                    state.stuck_node = name
                    state.stuck_polls = 1
                    state.stuck_warned = False

                if state.stuck_polls == NEXT_LIST_STUCK_POLLS and not state.stuck_warned:
                    state.stuck_warned = True
                    warn_msg = f"[⏳ 疑似卡住等待中] 停在节点「{name}」已连续未匹配 {state.stuck_polls} 次"

        if soft_inject_node and context is not None:
            self._try_inject_stop_task(context, soft_inject_node)
        if warn_msg:
            logger.warning(warn_msg)

    def _on_watchdog_timeout(self, tasker: Tasker, task_id: int, entry: str, limit_sec: int):
        """wall-clock 超时看门狗回调：先标记软止损并在宽限期内让当前任务自行 StopTask，避免连坐后续任务。"""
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
            state.soft_stop_requested = True
            detail_msg = state.watchdog_detail
            snapshot = list(self._history) + [state]
            session_start = self._session_start_str or _format_datetime(state.start_epoch)

            hard_timer = threading.Timer(
                HARD_STOP_GRACE_SEC,
                self._on_hard_stop_fallback,
                args=(tasker, task_id, entry),
            )
            hard_timer.daemon = True
            hard_timer.start()
            self._hard_stop_timer = hard_timer

        logger.error(f"[⏱ 超时看门狗止损] {detail_msg}")
        self._write_report(snapshot, session_start)

    def _on_hard_stop_fallback(self, tasker: Tasker, task_id: int, entry: str):
        """超时软止损宽限期兜底：仅当游戏/自订动作完全僵死无回调时，才退回全局 post_stop()。"""
        with self._lock:
            state = self._current
            if (
                state is None
                or state.task_id != task_id
                or state.status != "running"
                or state.hard_stop_used
            ):
                return
            state.hard_stop_used = True

        logger.warning(
            f"任务「{entry}」在 {HARD_STOP_GRACE_SEC:.0f}s 软止损宽限期内未退出（可能卡在长动作/自定义脚本），退回调用 post_stop()"
        )
        try:
            tasker.post_stop()
        except Exception as exc:
            logger.error(f"超时兜底调用 post_stop 失败: {exc}")

    # ------------------------------------------------------------------
    # 兜底明细采集与原子写入体检报告
    # ------------------------------------------------------------------

    def _cancel_timer_locked(self):
        """在持锁状态下安全取消看门狗主定时器与超时软止损宽限兜底定时器。"""
        for attr in ("_timer", "_hard_stop_timer"):
            t = getattr(self, attr, None)
            if t is not None:
                try:
                    t.cancel()
                except Exception:
                    pass
                setattr(self, attr, None)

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
            node_ids = _get_field(td, "node_id_list") or _get_field(td, "nodes") or []
            for nid in node_ids:
                nd = get_node(nid)
                if nd is None:
                    continue
                nm = _get_field(nd, "name", "") or ""
                if nm:
                    nm_s = str(nm)
                    if nm_s in IGNORED_ENTRIES:
                        continue
                    if nm_s not in state.hit_nodes:
                        state.hit_nodes.append(nm_s)
                    if nm_s not in TRIVIAL_END_NODES:
                        state.last_node = nm_s
                act = _extract_action_type(nd)
                if act not in (None, "DoNothing", ""):
                    aid = _extract_action_id(nd)
                    if aid <= 0 or aid not in state.seen_action_ids:
                        if aid > 0:
                            state.seen_action_ids.add(aid)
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
            if item.diagnostic_hint:
                lines.append(f"    ↳ 排错建议: {item.diagnostic_hint}")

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

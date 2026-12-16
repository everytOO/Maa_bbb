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
import json
import math
import os
from pathlib import Path
import queue
import re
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

# 每步带标注高清截图模式：
#   "auto"（推荐默认）：仅当用户在设置中主动开启「保存截图 / save_draw」时自动启用，普通玩家零开销；
#   "always"：始终启用；"off"：始终关闭。
STEP_SHOTS_MODE = "auto"

# 在启用调试截图时，新一轮开跑自动清理上一轮的调试过程图，防止占满硬盘；
# 仅清理 debug/step_shots 与 debug/vision，绝不自动删用户的 debug/on_error 报错截图。
AUTO_CLEAN_DEBUG_SHOTS_ON_NEW_RUN = True

# 每步标注截图的 JPEG 质量（1~100；95 清晰度高、中文小字锐利且单张仅约 150KB）
STEP_SHOT_JPEG_QUALITY = 95

# 单轮运行最多保存的步骤截图张数上限，防止超长战斗任务无限刷盘
STEP_SHOT_MAX_PER_RUN = 800

# 截图顶部信息栏高度（像素，外挂在游戏画面上方，绝不遮挡任何游戏 UI）
STEP_SHOT_BANNER_HEIGHT = 86

# 自动清理调试过程图时仅允许触碰 debug/ 下的以下两个子目录与常见图片格式（不动 on_error）
_SCREENSHOT_CLEAN_SUBDIRS = ("step_shots", "vision")
_SCREENSHOT_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")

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


# ============================================================================
# 每步清晰标注截图引擎（非阻塞后台写盘 + 顶部 Information 栏 + 识别框/点击准星）
# ============================================================================

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_FONT_CACHE: dict[int, Any] = {}


def _strip_html(text: Any) -> str:
    """去掉 focus 文本中的 HTML 标签（如 <font color=...>），保留纯可读文字。"""
    if not text:
        return ""
    return _HTML_TAG_RE.sub("", str(text)).strip()


def _is_debug_screenshot_enabled(app_root: Path) -> bool:
    """根据配置判定本轮是否启用每步标注截图。

    在默认的 "auto" 模式下，完全跟随 MFW 原生的调试截图开关（config/maa_option.json 的 save_draw
    或 config/config.json 的 Compatibility.save_screenshot），保证普通挂机玩家零磁盘写入与零额外开销。
    """
    mode = str(STEP_SHOTS_MODE or "auto").strip().lower()
    if mode == "off":
        return False
    if mode == "always":
        return True

    # 读取 config/maa_option.json -> save_draw
    opt_path = app_root / "config" / "maa_option.json"
    try:
        if opt_path.is_file():
            data = json.loads(opt_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("save_draw") is True:
                return True
    except Exception:
        pass

    # 读取 config/config.json -> Compatibility.save_screenshot
    cfg_path = app_root / "config" / "config.json"
    try:
        if cfg_path.is_file():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            compat = data.get("Compatibility") if isinstance(data, dict) else None
            if isinstance(compat, dict) and compat.get("save_screenshot") is True:
                return True
    except Exception:
        pass

    return False


def _extract_focus_text(detail: Any, event_key: str) -> str:
    """从回调 detail.focus（兼容 dict 或 str）中提取对应事件在 Information 面板显示的文字。"""
    if detail is None:
        return ""
    for container in (detail, _get_field(detail, "raw_detail")):
        if container is None:
            continue
        focus = _get_field(container, "focus")
        if not focus:
            continue
        if isinstance(focus, str):
            return _strip_html(focus)
        if isinstance(focus, dict):
            val = focus.get(event_key)
            if val:
                return _strip_html(val)
    return ""


def _extract_step_details(detail: Any, parent_name: str) -> dict[str, Any]:
    """从 Node.PipelineNode 回调载荷中统一抽取步骤节点名、识别框、OCR文字、动作类型与坐标。"""
    raw = _get_field(detail, "raw_detail")
    raw_dict = raw if isinstance(raw, dict) else {}

    nd = _get_field(detail, "node_details") or raw_dict.get("node_details")
    rd = _get_field(detail, "reco_details") or raw_dict.get("reco_details")
    ad = _get_field(detail, "action_details") or raw_dict.get("action_details")

    step_name = (
        _get_field(nd, "name")
        or _get_field(ad, "name")
        or _get_field(rd, "name")
        or parent_name
        or ""
    )
    reco_id = _extract_int_id(nd, "reco_id") or _extract_int_id(rd, "reco_id") or _extract_int_id(detail, "reco_id")
    action_id = _extract_int_id(nd, "action_id") or _extract_int_id(ad, "action_id") or _extract_action_id(detail)

    # 识别信息（算法 / 识别框 / 最佳命中文字与置信度）
    reco_algo = str(_get_field(rd, "algorithm", "") or "")
    reco_box = _get_field(rd, "box")
    if isinstance(reco_box, (list, tuple)) and len(reco_box) == 4:
        reco_box = [int(round(float(x))) for x in reco_box]
    else:
        reco_box = None

    reco_text = ""
    reco_score = None
    rd_inner = _get_field(rd, "detail")
    best = _get_field(rd_inner, "best") if rd_inner is not None else None
    if best is not None:
        t = _get_field(best, "text")
        if t:
            reco_text = str(t)
        sc = _get_field(best, "score")
        if isinstance(sc, (int, float)):
            reco_score = float(sc)

    # 动作信息（动作类型 / 点击点 / 滑屏起终点 / 持续时间 / 按键码）
    action_type = str(_get_field(ad, "action") or _extract_action_type(detail) or "DoNothing")
    ad_inner = _get_field(ad, "detail")
    click_point = None
    swipe_begin = None
    swipe_end = None
    action_duration = None
    action_key = None

    if ad_inner is not None:
        pt = _get_field(ad_inner, "point")
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            click_point = (int(round(float(pt[0]))), int(round(float(pt[1]))))
        bg = _get_field(ad_inner, "begin")
        if isinstance(bg, (list, tuple)) and len(bg) >= 2:
            swipe_begin = (int(round(float(bg[0]))), int(round(float(bg[1]))))
        ed = _get_field(ad_inner, "end")
        if isinstance(ed, (list, tuple)) and ed:
            # MaaFramework v5 Swipe 的 end 可能是 [[x, y]] 或 [x, y]
            last_pt = ed[-1] if isinstance(ed[-1], (list, tuple)) else ed
            if isinstance(last_pt, (list, tuple)) and len(last_pt) >= 2:
                swipe_end = (int(round(float(last_pt[0]))), int(round(float(last_pt[1]))))
        dur = _get_field(ad_inner, "duration")
        if isinstance(dur, (list, tuple)) and dur:
            action_duration = int(round(float(dur[0])))
        elif isinstance(dur, (int, float)):
            action_duration = int(round(float(dur)))
        key = _get_field(ad_inner, "key")
        if key is not None:
            action_key = key

    return {
        "step_name": str(step_name),
        "parent_name": str(parent_name or ""),
        "reco_id": reco_id,
        "action_id": action_id,
        "reco_algo": reco_algo,
        "reco_box": reco_box,
        "reco_text": reco_text,
        "reco_score": reco_score,
        "action_type": action_type,
        "click_point": click_point,
        "swipe_begin": swipe_begin,
        "swipe_end": swipe_end,
        "action_duration": action_duration,
        "action_key": action_key,
    }


def _safe_filename_part(text: str, max_len: int = 28) -> str:
    """将任务名/节点名清理为 Windows 安全短文件名片段。"""
    cleaned = _UNSAFE_FILENAME_RE.sub("_", (text or "").strip()).strip("._ ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("._ ")
    return cleaned or "step"


def _load_cn_font(size: int, bold: bool = False):
    """按优先级加载 Windows 清晰中文字体（微软雅黑/黑体），不可用时优雅退回默认字体。"""
    cache_key = size * 2 + (1 if bold else 0)
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]
    from PIL import ImageFont

    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = (
        ["msyhbd.ttc", "msyh.ttc", "simhei.ttf", "simsun.ttc"]
        if bold
        else ["msyh.ttc", "simhei.ttf", "simsun.ttc", "msyhbd.ttc"]
    )
    font = None
    for fname in candidates:
        fp = win_fonts / fname
        if fp.is_file():
            try:
                font = ImageFont.truetype(str(fp), size=size)
                break
            except Exception:
                continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[cache_key] = font
    return font


_BANNER_EMOJI_MAP = (
    ("✅", "[完成]"),
    ("❌", "[失败]"),
    ("⚠️", "[注意]"),
    ("⚠", "[注意]"),
    ("⏭️", "[跳过]"),
    ("⏭", "[跳过]"),
    ("🔁", "[循环]"),
    ("⏱️", "[超时]"),
    ("⏱", "[超时]"),
    ("⏳", "[等待]"),
)


def _sanitize_banner_text(text: str) -> str:
    """将中文字体无法渲染的彩色 Emoji 转为清晰可读的中文状态标记，杜绝出现方框 □。"""
    out = text or ""
    for src, dst in _BANNER_EMOJI_MAP:
        if src in out:
            out = out.replace(src, dst)
    return out


def _truncate_text(text: str, max_chars: int) -> str:
    """超长文本截断加省略号，防止超出标题栏宽度。"""
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1] + "…"


def _format_action_summary(meta: dict[str, Any]) -> str:
    """把动作类型与精确坐标格式化为人类一眼看懂的短句。"""
    act = meta.get("action_type") or "DoNothing"
    pt = meta.get("click_point")
    dur = meta.get("action_duration")
    if act in ("Click", "LongPress"):
        parts = [act]
        if dur:
            parts.append(f"{dur}ms")
        if pt:
            parts.append(f"({pt[0]}, {pt[1]})")
        return " ".join(parts)
    if act == "Swipe":
        bg, ed = meta.get("swipe_begin"), meta.get("swipe_end")
        dur_txt = f" {dur}ms" if dur else ""
        if bg and ed:
            return f"Swipe ({bg[0]},{bg[1]})→({ed[0]},{ed[1]}){dur_txt}"
        return f"Swipe{dur_txt}"
    if act == "ClickKey" and meta.get("action_key") is not None:
        return f"ClickKey({meta['action_key']})"
    return act


def _format_reco_summary(meta: dict[str, Any]) -> str:
    """把识别算法、命中文字、置信度与框坐标格式化为单行摘要。"""
    algo = meta.get("reco_algo") or "DirectHit"
    txt = meta.get("reco_text") or ""
    sc = meta.get("reco_score")
    box = meta.get("reco_box")
    parts = [algo]
    if txt:
        parts.append(f"「{_truncate_text(txt, 20)}」")
    if isinstance(sc, float):
        parts.append(f"score={sc:.3f}")
    if box and any(box):
        parts.append(f"box={box}")
    return " ".join(parts)


def _render_step_shot(frame_bgr: Any, meta: dict[str, Any], out_path: Path) -> bool:
    """将单步游戏帧与顶部信息栏、识别绿框、点击红准星/滑屏橘箭头合成为清晰 JPEG。

    设计原则：
      - 顶部信息栏外挂在游戏画面上方（画布高度 = 游戏高度 + STEP_SHOT_BANNER_HEIGHT），
        绝不遮挡任何游戏 UI 文字或按钮；
      - 统一以短边 720 规范尺寸（16:9 下为 1280x720）保存，与 MaaFramework 坐标系 1:1 严格对齐，
        画面清晰、文字锐利、体积小巧（约 150KB/张）。
    """
    from PIL import Image, ImageDraw

    if frame_bgr is None or not hasattr(frame_bgr, "shape") or len(frame_bgr.shape) < 3:
        return False

    # OpenCV / MaaFramework cached_image 为 BGR，转为 RGB 交给 Pillow
    rgb = frame_bgr[:, :, ::-1]
    base_img = Image.fromarray(rgb)
    orig_w, orig_h = base_img.size
    if orig_w <= 0 or orig_h <= 0:
        return False

    # 规范到短边 720（16:9 即 1280x720），与 MaaFramework 的 720p 标准坐标严格对齐
    if min(orig_w, orig_h) != 720:
        scale_resize = 720.0 / float(min(orig_w, orig_h))
        out_w = max(1, int(round(orig_w * scale_resize)))
        out_h = max(1, int(round(orig_h * scale_resize)))
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        base_img = base_img.resize((out_w, out_h), resampling)
    else:
        out_w, out_h = orig_w, orig_h

    banner_h = STEP_SHOT_BANNER_HEIGHT
    canvas = Image.new("RGB", (out_w, out_h + banner_h), (24, 28, 36))
    canvas.paste(base_img, (0, banner_h))
    draw = ImageDraw.Draw(canvas)

    info_text = meta.get("info_text") or ""
    failed = bool(meta.get("failed"))
    # 按步骤语义选择左侧色条与 Information 文字颜色
    if failed or "❌" in info_text:
        accent_color = (239, 83, 80)      # 红色：失败/报错
        info_color = (255, 138, 128)
    elif "⚠" in info_text:
        accent_color = (255, 167, 38)     # 琥珀色：警告/缺资源/未确认
        info_color = (255, 213, 79)
    elif "⏭" in info_text:
        accent_color = (66, 165, 245)     # 天蓝色：正常跳过
        info_color = (144, 202, 249)
    elif "✅" in info_text:
        accent_color = (76, 175, 80)      # 翠绿色：确认完成
        info_color = (165, 214, 167)
    else:
        accent_color = (38, 198, 218)     # 青色：常规推进动作
        info_color = (255, 224, 130)

    # 顶部信息栏背景、左侧状态色条与底部分割线
    draw.rectangle([0, 0, 8, banner_h - 1], fill=accent_color)
    draw.line([(0, banner_h - 1), (out_w, banner_h - 1)], fill=accent_color, width=2)

    font_title = _load_cn_font(18, bold=True)
    font_info = _load_cn_font(16, bold=False)
    font_sub = _load_cn_font(15, bold=False)

    seq = int(meta.get("seq", 0))
    clock_str = meta.get("clock_str") or ""
    task_entry = meta.get("task_entry") or ""
    step_name = meta.get("step_name") or ""
    status_tag = "失败" if failed else "执行"

    line1 = _truncate_text(
        _sanitize_banner_text(
            f"[#{seq:03d} | {clock_str} | {status_tag}] 任务: {task_entry}   |   节点: {step_name}"
        ),
        86,
    )
    line2_body = _sanitize_banner_text(info_text) if info_text else "（此节点无 Information 提示）"
    line2 = _truncate_text(f"Information: {line2_body}", 88)
    line3 = _truncate_text(
        _sanitize_banner_text(
            f"动作: {_format_action_summary(meta)}   |   识别: {_format_reco_summary(meta)}"
        ),
        92,
    )

    draw.text((18, 6), line1, fill=(255, 255, 255), font=font_title)
    draw.text(
        (18, 33),
        line2,
        fill=info_color if info_text else (158, 167, 179),
        font=font_info,
    )
    draw.text((18, 59), line3, fill=(178, 235, 242), font=font_sub)

    # 1) 绘制绿色识别框（跳过全屏框 [0,0,1280,720] 以免干扰视线）
    reco_box = meta.get("reco_box")
    if reco_box and len(reco_box) == 4:
        bx, by, bw, bh = reco_box
        is_fullscreen = bx <= 2 and by <= 2 and bw >= out_w - 4 and bh >= out_h - 4
        if bw > 0 and bh > 0 and not is_fullscreen:
            x1, y1 = max(0, bx), max(0, by) + banner_h
            x2, y2 = min(out_w - 1, bx + bw), min(out_h - 1, by + bh) + banner_h
            # 外黑内绿双线，白底黑底都能看清
            draw.rectangle([x1 - 1, y1 - 1, x2 + 1, y2 + 1], outline=(0, 0, 0), width=5)
            draw.rectangle([x1, y1, x2, y2], outline=(0, 230, 118), width=3)
            tag_parts = [meta.get("reco_algo") or "Reco"]
            if meta.get("reco_text"):
                tag_parts.append(_truncate_text(meta["reco_text"], 14))
            elif isinstance(meta.get("reco_score"), float):
                tag_parts.append(f"{meta['reco_score']:.2f}")
            tag_txt = " ".join(tag_parts)
            # 贴顶按钮（y1 空间不足）时把识别标签放在框下方，避免与点击坐标标签重叠
            tag_y = (y1 - 22) if (y1 - 22 >= banner_h + 2) else min(out_h + banner_h - 22, y2 + 4)
            tb = draw.textbbox((x1, tag_y), tag_txt, font=font_sub)
            draw.rectangle([tb[0] - 3, tb[1] - 1, tb[2] + 4, tb[3] + 2], fill=(0, 130, 64))
            draw.text((x1, tag_y), tag_txt, fill=(255, 255, 255), font=font_sub)

    # 2) 绘制红色点击准星（Click / LongPress）
    pt = meta.get("click_point")
    if pt:
        px = max(0, min(out_w - 1, pt[0]))
        py = max(0, min(out_h - 1, pt[1])) + banner_h
        r_outer, arm = 14, 22
        # 白底描边 + 鲜红准星，保证在任意亮暗画面都极度醒目
        draw.ellipse([px - r_outer - 1, py - r_outer - 1, px + r_outer + 1, py + r_outer + 1], outline=(255, 255, 255), width=5)
        draw.ellipse([px - r_outer, py - r_outer, px + r_outer, py + r_outer], outline=(255, 23, 68), width=3)
        draw.line([(px - arm, py), (px + arm, py)], fill=(255, 255, 255), width=4)
        draw.line([(px, py - arm), (px, py + arm)], fill=(255, 255, 255), width=4)
        draw.line([(px - arm, py), (px + arm, py)], fill=(255, 23, 68), width=2)
        draw.line([(px, py - arm), (px, py + arm)], fill=(255, 23, 68), width=2)
        draw.ellipse([px - 4, py - 4, px + 4, py + 4], fill=(255, 23, 68), outline=(255, 255, 255), width=1)

        act_label = f"{meta.get('action_type', 'Click')} ({pt[0]},{pt[1]})"
        lx = min(out_w - 180, px + 18) if px < out_w - 200 else max(6, px - 185)
        ly = max(banner_h + 4, min(out_h + banner_h - 24, py - 10))
        tb = draw.textbbox((lx, ly), act_label, font=font_sub)
        draw.rectangle([tb[0] - 4, tb[1] - 2, tb[2] + 4, tb[3] + 2], fill=(213, 0, 45))
        draw.text((lx, ly), act_label, fill=(255, 255, 255), font=font_sub)

    # 3) 绘制橘色滑屏箭头（Swipe）
    bg, ed = meta.get("swipe_begin"), meta.get("swipe_end")
    if bg and ed:
        x1, y1 = max(0, min(out_w - 1, bg[0])), max(0, min(out_h - 1, bg[1])) + banner_h
        x2, y2 = max(0, min(out_w - 1, ed[0])), max(0, min(out_h - 1, ed[1])) + banner_h
        draw.line([(x1, y1), (x2, y2)], fill=(255, 255, 255), width=7)
        draw.line([(x1, y1), (x2, y2)], fill=(255, 145, 0), width=4)
        draw.ellipse([x1 - 7, y1 - 7, x1 + 7, y1 + 7], fill=(255, 145, 0), outline=(255, 255, 255), width=2)
        # 箭头三角形
        angle = math.atan2(y2 - y1, x2 - x1)
        head_len = 16
        p_left = (x2 - head_len * math.cos(angle - 0.45), y2 - head_len * math.sin(angle - 0.45))
        p_right = (x2 - head_len * math.cos(angle + 0.45), y2 - head_len * math.sin(angle + 0.45))
        draw.polygon([(x2, y2), p_left, p_right], fill=(255, 145, 0), outline=(255, 255, 255))
        sw_label = _format_action_summary(meta)
        lx = max(8, min(out_w - 240, (x1 + x2) // 2 + 12))
        ly = max(banner_h + 6, min(out_h + banner_h - 26, (y1 + y2) // 2 - 10))
        tb = draw.textbbox((lx, ly), sw_label, font=font_sub)
        draw.rectangle([tb[0] - 4, tb[1] - 2, tb[2] + 4, tb[3] + 2], fill=(230, 81, 0))
        draw.text((lx, ly), sw_label, fill=(255, 255, 255), font=font_sub)

    # 4) 失败画面四周加醒目红框
    if failed:
        draw.rectangle([2, banner_h + 2, out_w - 3, out_h + banner_h - 3], outline=(239, 83, 80), width=5)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(str(out_path), format="JPEG", quality=STEP_SHOT_JPEG_QUALITY, subsampling=0)
    return True


class _StepShotWriter:
    """后台单线程图片渲染与落盘队列，确保每步截图零阻塞主流程点击。"""

    def __init__(self, app_root: Path):
        self._app_root = app_root
        self._queue: queue.Queue = queue.Queue(maxsize=64)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._inflight = 0
        self._pil_warned = False

    def _ensure_started(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(target=self._worker_loop, name="TaskMonitorStepShot", daemon=True)
            t.start()
            self._thread = t

    def enqueue(self, frame_bgr: Any, meta: dict[str, Any]):
        """异步投递一帧待渲染截图；队列满时安全丢弃绝不阻塞主流程。"""
        self._ensure_started()
        with self._lock:
            self._inflight += 1
        try:
            self._queue.put_nowait((frame_bgr, meta))
        except queue.Full:
            with self._lock:
                self._inflight = max(0, self._inflight - 1)

    def flush(self, timeout: float = 1.5):
        """等待当前队列及正在写盘的截图全部落盘完成（新一轮开跑清目录前调用，防竞态）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                busy = self._inflight > 0
            if not busy and self._queue.empty():
                return
            time.sleep(0.02)

    def _worker_loop(self):
        while True:
            item = self._queue.get()
            try:
                frame_bgr, meta = item
                shot_dir = self._app_root / "debug" / "step_shots"
                seq = int(meta.get("seq", 0))
                hms_compact = (meta.get("clock_str") or "000000").replace(":", "")
                task_part = _safe_filename_part(meta.get("task_entry", ""), max_len=18)
                node_part = _safe_filename_part(meta.get("step_name", ""), max_len=32)
                suffix = "_FAILED" if meta.get("failed") else ""
                fname = f"{seq:03d}_{hms_compact}_{task_part}_{node_part}{suffix}.jpg"
                out_path = shot_dir / fname

                ok = _render_step_shot(frame_bgr, meta, out_path)
                if ok:
                    idx_line = (
                        f"#{seq:03d} | {meta.get('clock_str', '')} | {'FAIL' if meta.get('failed') else 'OK  '} | "
                        f"{fname} | 动作={_format_action_summary(meta)} | "
                        f"识别={_format_reco_summary(meta)} | "
                        f"Info={meta.get('info_text') or '(无)'}\n"
                    )
                    with open(shot_dir / "index.txt", "a", encoding="utf-8") as f:
                        f.write(idx_line)
            except ImportError:
                if not self._pil_warned:
                    self._pil_warned = True
                    logger.debug("当前环境缺少 Pillow (PIL)，跳过每步标注截图生成")
            except Exception as exc:
                logger.debug(f"保存每步标注截图失败（已忽略，不影响任务）: {exc}")
            finally:
                with self._lock:
                    self._inflight = max(0, self._inflight - 1)
                self._queue.task_done()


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

    def on_node_recognition(self, context, noti_type, detail):
        try:
            monitor._on_node_recognition(context, noti_type, detail)
        except Exception as exc:
            logger.debug(f"节点识别回调异常已隔离: {exc}")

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
            "on_node_recognition": on_node_recognition,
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
        self._last_task_id: int = 0
        self._claimed_shots: set[str] = set()
        # 缓存最近命中的 Recognition / Action Information 提示语，供每步截图顶部栏精准还原
        self._reco_focus_cache: dict[int, str] = {}
        self._action_focus_cache: dict[int, str] = {}
        self._step_seq: int = 0
        # __file__ 位于 <app_root>/agent/custom/sink/task_monitor.py，上溯 3 层即运行根目录
        self._app_root = (
            Path(app_root)
            if app_root is not None
            else Path(__file__).resolve().parents[3]
        )
        self._step_shots_enabled: bool = _is_debug_screenshot_enabled(self._app_root)
        self._shot_writer = _StepShotWriter(self._app_root)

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

        is_new_session = False
        with self._lock:
            self._cancel_timer_locked()
            self._active_tasker = tasker

            # 以下任一条件满足即视为全新一轮运行：
            #   1) 进程刚启动后的首个任务；
            #   2) 距上一个任务结束已超过会话间隔；
            #   3) task_id 回绕/小于等于上一任务（MFW 重建 Tasker 再次点「开始运行」）。
            if (
                not self._session_start_str
                or (self._last_end_epoch > 0 and (now - self._last_end_epoch) > SESSION_GAP_SECONDS)
                or (self._last_task_id > 0 and task_id > 0 and task_id <= self._last_task_id)
            ):
                is_new_session = True
                self._history.clear()
                self._claimed_shots.clear()
                self._reco_focus_cache.clear()
                self._action_focus_cache.clear()
                self._step_seq = 0
                self._session_start_str = _format_datetime(now)
                self._last_task_id = task_id
            else:
                if task_id > self._last_task_id:
                    self._last_task_id = task_id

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

        # 新一轮开始时重新检查调试截图开关；仅在用户开启调试截图时才清理上一轮过程图
        if is_new_session:
            enabled_now = _is_debug_screenshot_enabled(self._app_root)
            with self._lock:
                self._step_shots_enabled = enabled_now
            if enabled_now and AUTO_CLEAN_DEBUG_SHOTS_ON_NEW_RUN:
                self._cleanup_previous_run_screenshots(now)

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

    def _cleanup_previous_run_screenshots(self, now_epoch: float) -> dict[str, int]:
        """新一轮运行开始前，自动清空上一轮的旧截图目录（只删图片与索引，绝不动日志）。"""
        self._shot_writer.flush(timeout=1.5)
        debug_dir = self._app_root / "debug"
        counts: dict[str, int] = {sub: 0 for sub in _SCREENSHOT_CLEAN_SUBDIRS}
        if not debug_dir.is_dir():
            return counts

        # 仅清理早于本轮启动前 2 秒的旧图，避免误删刚刚生成的首帧
        cutoff = now_epoch - 2.0
        for sub in _SCREENSHOT_CLEAN_SUBDIRS:
            folder = debug_dir / sub
            if not folder.is_dir():
                continue
            try:
                for p in folder.iterdir():
                    if not p.is_file():
                        continue
                    is_img = p.suffix.lower() in _SCREENSHOT_EXTS
                    is_index = sub == "step_shots" and p.name == "index.txt"
                    if not (is_img or is_index):
                        continue
                    try:
                        # step_shots 由本监控器独占且仅在新一轮首个任务启动前清理，无需等待 2 秒；
                        # vision / on_error 由框架底层写入，保留 2 秒安全保护窗防止误删本轮首帧。
                        should_delete = (
                            sub == "step_shots"
                            or is_index
                            or p.stat().st_mtime < cutoff
                        )
                        if should_delete:
                            p.unlink()
                            if is_img:
                                counts[sub] += 1
                    except Exception:
                        pass
            except Exception:
                pass

        total = sum(counts.values())
        if total > 0:
            logger.info(
                f"[清理旧截图] 新一轮调试运行开始，已删除上一轮过程截图 {total} 张 "
                f"(step_shots={counts.get('step_shots', 0)}, vision={counts.get('vision', 0)})"
            )
        return counts

    def _on_node_recognition(self, context: Any, noti_type: NotificationType, detail: Any):
        """缓存识别成功时在 Information 面板输出的 focus 文案，供每步截图完整展示。"""
        if noti_type != NotificationType.Succeeded or not self._step_shots_enabled:
            return
        reco_id = _extract_int_id(detail, "reco_id")
        if reco_id <= 0:
            return
        txt = _extract_focus_text(detail, "Node.Recognition.Succeeded")
        if not txt:
            return
        with self._lock:
            self._reco_focus_cache[reco_id] = txt
            if len(self._reco_focus_cache) > 200:
                oldest = next(iter(self._reco_focus_cache))
                self._reco_focus_cache.pop(oldest, None)

    def _capture_step_shot(
        self,
        context: Any,
        detail: Any,
        parent_name: str,
        task_entry: str,
        failed: bool,
    ):
        """在节点完成/失败时抓取当前缓存画面并投递后台渲染，记录清晰的每步截图。"""
        if not self._step_shots_enabled:
            return
        info = _extract_step_details(detail, parent_name)
        step_name = info["step_name"]
        if not step_name or step_name in IGNORED_ENTRIES:
            return

        # 组装该步骤在 MFW Information 面板实际显示的提示文字
        info_parts: list[str] = []
        with self._lock:
            r_txt = self._reco_focus_cache.get(info["reco_id"], "") if info["reco_id"] > 0 else ""
            a_txt = self._action_focus_cache.get(info["action_id"], "") if info["action_id"] > 0 else ""
        if failed:
            f_txt = _extract_focus_text(detail, "Node.PipelineNode.Failed")
            if f_txt:
                info_parts.append(f_txt)
            else:
                info_parts.append("节点超时或推进失败（未能在当前画面匹配到下一步）")
        else:
            if r_txt:
                info_parts.append(r_txt)
            if a_txt and a_txt not in info_parts:
                info_parts.append(a_txt)
            # 仅当当前就是节点本身（非 JumpBack 子节点）且缓存未命中时，回退读取 detail.focus
            if not info_parts and step_name == parent_name:
                for ev_key in ("Node.Recognition.Succeeded", "Node.Action.Succeeded"):
                    t = _extract_focus_text(detail, ev_key)
                    if t and t not in info_parts:
                        info_parts.append(t)
        info_text = "  |  ".join(info_parts)

        # 过滤纯空壳跳板节点（DirectHit + DoNothing + 无 Information 提示），避免重复无意义帧
        is_empty_wrapper = (
            not failed
            and not info_text
            and info["action_type"] in ("", "DoNothing")
            and info["reco_algo"] in ("", "DirectHit")
        )
        if is_empty_wrapper:
            return

        tasker = getattr(context, "tasker", None) or self._active_tasker
        controller = getattr(tasker, "controller", None) if tasker is not None else None
        if controller is None:
            return
        try:
            cached = controller.cached_image
            if cached is None:
                return
            frame_copy = cached.copy()
        except Exception:
            return

        with self._lock:
            if self._step_seq >= STEP_SHOT_MAX_PER_RUN:
                return
            self._step_seq += 1
            seq = self._step_seq

        info["seq"] = seq
        info["clock_str"] = _format_clock(time.time())
        info["task_entry"] = task_entry
        info["info_text"] = info_text
        info["failed"] = failed
        self._shot_writer.enqueue(frame_copy, info)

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
        should_capture_shot = False
        shot_task_entry = ""

        with self._lock:
            state = self._current
            if state is None or state.status != "running":
                return
            shot_task_entry = state.entry

            # 若看门狗已发出软止损（如超时定时器或前序 JumpBack 节点），拦截当前节点尽快导向 StopTask
            if state.soft_stop_requested and name not in state.soft_stop_nodes:
                state.soft_stop_nodes.add(name)
                soft_inject_node = name

            if noti_type == NotificationType.Failed:
                state.failed_node = name
                should_capture_shot = True
            elif noti_type == NotificationType.Succeeded:
                if node_id > 0:
                    if node_id in state.seen_node_done_ids:
                        return
                    state.seen_node_done_ids.add(node_id)
                should_capture_shot = True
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

        if should_capture_shot:
            self._capture_step_shot(
                context=context,
                detail=detail,
                parent_name=name,
                task_entry=shot_task_entry,
                failed=(noti_type == NotificationType.Failed),
            )
        if noti_type == NotificationType.Failed:
            if soft_inject_node and context is not None:
                self._try_inject_stop_task(context, soft_inject_node)
            return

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
                aid = _extract_action_id(detail)
                if self._step_shots_enabled and aid > 0:
                    act_focus = _extract_focus_text(detail, "Node.Action.Succeeded")
                    if act_focus:
                        self._action_focus_cache[aid] = act_focus
                        if len(self._action_focus_cache) > 200:
                            oldest = next(iter(self._action_focus_cache))
                            self._action_focus_cache.pop(oldest, None)
                if act not in (None, "DoNothing", ""):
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
        if self._step_shots_enabled:
            with self._lock:
                shot_cnt = self._step_seq
            if shot_cnt > 0:
                lines.append(f"  每步清晰标注截图: debug/step_shots/（共 {shot_cnt} 张，索引 index.txt）")
        lines.append("================================================================")

        target = debug_dir / "last_run_report.txt"
        tmp = debug_dir / "last_run_report.txt.tmp"
        try:
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, target)
        except Exception as exc:
            logger.debug(f"写入体检报告失败: {exc}")

"""自动训练：读屏 → 认页面 → 按规则选最优动作 → 点。

设计原则（来自实际踩坑）：
1. 每步都重新读屏判断，不写死点击序列 —— 训练过程有随机性，序列一定会错位。
2. 认不出页面就停（或按配置兜底），绝不盲点。
3. 每个决策都打日志，事后能复盘为什么选了它。

页面判定顺序很重要：越特殊、字数越独特的规则越靠前。
历史上翻车两次都是「通用兜底」抢在「具体页面」前面。
"""
import json
import os
import re
import time

import numpy as np

from ok import Icon
import cv2

from src.core.cards import card_glow, find_cards
from src.tasks.MyBaseTask import MyBaseTask
from ok.feature.Box import Box, find_box_by_name, find_boxes_by_name
from ok.util.color import find_color_rectangles

# 主按钮候选，按优先级排列（越靠前越优先）
CONFIRM = ["开始训练", "确认编队", "确定", "决定", "确认", "启程", "下一步", "继续", "开始", "进入"]
SKIP = ["跳过", "点击屏幕继续"]
STOP_WORDS = ["关闭", "取消", "返回"]

# 按钮配色（框架 ok.util.color.find_color_rectangles 用 BGR 三通道区间）
BTN_YELLOW = {"b": (0, 150), "g": (120, 255), "r": (170, 255)}
BTN_BLUE = {"b": (120, 255), "g": (55, 210), "r": (0, 145)}
# 通用推进器绝不点的「花钱」字样
DANGER_TEXT = ("购买", "充值", "支付", "￥", "¥", "钻石", "礼包", "首充", "月卡")

WEEKDAYS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}

# ── 显式阶段机（2026-11-23 玩家要求：别再靠「见过什么页」隐式推断局内/局外）──
# 三个阶段表达「一轮训练」的生命周期，替代原来 saw_training + in_training 两个布尔：
#   HALL     = 在大厅，还没开训（或刚跑完一轮回到大厅）
#   TRAINING = 已进局，正在局内页面流转（每日页/训练/选人/事件/比赛…）
#   SETTLING = 已看到收尾页（训练结束/结果/评分），正往大厅走；回到大厅才算一轮完成
# 只有 TRAINING/SETTLING 阶段回到大厅才 +1 轮；停在 HALL 的公告/弹窗不算。
PHASE_HALL = "HALL"
PHASE_TRAINING = "TRAINING"
PHASE_SETTLING = "SETTLING"

# 页面 → 阶段。用于每步校正阶段，不依赖「见过非大厅页」这种宽泛判断。
# 大厅/未知/纯遮挡浮层不改阶段；其余页面按此表进入 TRAINING 或 SETTLING。
PAGE_PHASE = {
    # 明确的收尾页 → SETTLING
    "训练结束": PHASE_SETTLING, "训练评分": PHASE_SETTLING,
    "恭喜获得": PHASE_SETTLING, "道具详情": PHASE_SETTLING, "获得奖励": PHASE_SETTLING,
    "比赛MVP": PHASE_SETTLING,
    "结算": PHASE_SETTLING, "目标达成": PHASE_SETTLING,
    "行程结果": PHASE_SETTLING, "点击继续": PHASE_SETTLING,
    # 局内主流程 → TRAINING
    "每日页": PHASE_TRAINING, "训练项页": PHASE_TRAINING,
    "选择队友": PHASE_TRAINING, "笔记选择": PHASE_TRAINING,
    "器材选择": PHASE_TRAINING, "确认编队": PHASE_TRAINING,
    "开始训练确认": PHASE_TRAINING, "训练结果": PHASE_TRAINING,
    "训练确认": PHASE_TRAINING, "行为卡": PHASE_TRAINING,
    "笔记学习": PHASE_TRAINING,
    "训练提议": PHASE_TRAINING, "扭蛋选择": PHASE_TRAINING,
    "扭蛋机": PHASE_TRAINING, "出行": PHASE_TRAINING,
    "公园子页": PHASE_TRAINING, "赛前准备": PHASE_TRAINING,
    "选项": PHASE_TRAINING, "剧情事件": PHASE_TRAINING,
    "训练事件过场": PHASE_TRAINING, "自动训练": PHASE_TRAINING,
    "比赛中": PHASE_TRAINING,
    "炒股小游戏": PHASE_TRAINING, "小游戏": PHASE_TRAINING,
    "商店": PHASE_TRAINING, "专注恢复": PHASE_TRAINING,
    "体力恢复": PHASE_TRAINING, "本周总结": PHASE_SETTLING,
    "训练计划预览": PHASE_SETTLING,
}

# 页面级状态转移软约束（2026-11-23 玩家要求）——「上页→当前页」明显不可能时记警告+截图，
# 但**不改判页、不拦动作**，只收集数据。跑几轮看误报率再决定要不要收紧成硬约束。
# 只列「明确不可能」的转移，宁可漏报也别误报刷屏。设计依据玩家举的两个例子：
#   ① 还在选人环节 → 不可能出现每日页的「训练」入口（那是选完回大厅才有的）
#   ② 还没到周日 → 不可能出现「本周总结」这类周收尾页
PAGE_FORBIDDEN = {
    # 选人三连 + 编队确认：只能往训练深处走，不该退回每日页/大厅训练入口
    "选择队友":   ("每日页", "大厅", "商店"),
    "笔记选择":   ("每日页", "大厅", "商店"),
    "器材选择":   ("每日页", "大厅", "商店"),
    "确认编队":   ("每日页", "大厅", "商店"),
    "开始训练确认": ("每日页", "大厅", "商店"),
    "训练项页":   ("大厅", "商店"),   # 训练项页不该直接跳大厅/商店
    "行为卡":     ("每日页", "大厅", "商店"),
}

# 「心·技·体」属性面板 —— OCR 极不稳定：实测读出过「心·支·体」「心·枝·体」，
# 甚至整行只剩「属性加成」「颜外队友」。
# 2026-11-23 14:59 实跑又抓到一种：过渡帧只读到「心·技」（末字「体」被吞），
# 于是识别正则和指纹表都漏掉，判成真未知→按 fallback=pause 收工（那轮 0/1 提前停）。
# 末字「体」改成可选；但「心·技」这种残缺必须同时看到多个属性词才算属性面板，
# 否则单看两个字有极小概率误伤，故这里放宽、最终判页在 _classify 里还要数属性词。
XIN_JI_TI = re.compile(r"心\s*[·・.．]?\s*[技枝伎支]\s*[·・.．]?\s*体?")
ATTR_WORDS = ("投射", "弹跳", "运控", "体能", "防守", "意识")
# 2026-11-23 21:34 实跑：事件二选一的收益说明不只给六项属性，还会给资源
# 「精力+30」「体力+30」「金币+…」。7.6b 原来只认 ATTR_WORDS，于是
# 「精力+30 / 体能+30」这页只数到 1 条收益（≥2 才判选项），被 7.6 抢成
# 「行程结果」→ _do_next 找不到主按钮就点屏幕中间，空转 15 步收工。
# 单独扩一张收益词表，不要污染 ATTR_WORDS —— 那是六项属性，训练结果/
# 属性面板的「属性词计数」规则靠它，混进资源词会把正常页判成训练结果。
GAIN_WORDS = ATTR_WORDS + ("精力", "体力", "专注", "金钱", "金币", "资金")


def is_attr_panel(text):
    """是不是「心·技·体」属性加成面板（含 OCR 读花的变体）。"""
    if XIN_JI_TI.search(text):
        return True
    if any(w in text for w in ("属性加成", "额外队友", "顏外队友", "颜外队友", "倍率加成")):
        return True
    return False


def _game_visible():
    import win32gui
    h = win32gui.FindWindow(None, "篮球少女：飞跃巅峰")
    if not h:
        return False
    if not win32gui.IsWindowVisible(h) or win32gui.IsIconic(h):
        return False
    l, t, r, b = win32gui.GetWindowRect(h)
    return r - l > 200 and b - t > 200 and l > -10000


def _num(text):
    m = re.search(r"(\d+)", text or "")
    return int(m.group(1)) if m else None


class StepStopRequested(Exception):
    """步进模式下操作者选择「停止」时抛出，用于干净地退出本轮并保留断点。"""


class AutoTask(MyBaseTask):

    # 底部出现「成排黄卡片」时，允许把误判纠正成事件页的页面集合。
    # 抽成常量便于回归测试断言（21:34 二选一事件页被判「行程结果」卡死）。
    # 2026-11-24 09:01 实跑：把「训练结束」从这个白名单里拿掉 —— 收尾页底部本来就有
    # 一排球员缩略卡（黄底），被 _event_cards 当成事件卡 → 判成剧情事件 →
    # 点中「6181」那张球员卡，弹出「注册球员」属性面板（无前进按钮），
    # 之后连点 12 步不动，第 1 轮就断在这里（训练评分 8521 已经拿到）。
    EVENT_CORRECT_PAGES = ("未知", "每日页", "剧情事件", "选项", "行程结果")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动训练 / Auto"
        self.description = "自动跑一轮完整训练：训练 → 事件 → 比赛 → 训练结束 → 回大厅"
        self.icon = Icon.SYNC
        self.default_config.update({
            "最大步数": 1500,
            "等待秒数": 1.3,
            "扭蛋目标关键词": "笔记,继承",   # 步行街扭蛋三选一里「笔记 / 继承」都算
            "扭蛋最高价": 120,
            # 训练项读数失败（点开训练项后「训练项详情」没弹出来 / 0 帧有效）怎么办。
            # 玩家 2026-11-26 原话：「为什么读数 0 帧这么多还继续？应该停下来」——
            # 蒙着按默认项继续 = 白扔一次训练，而且事后看不出来。默认：停。
            "读数失败即暂停": True,
            "商店自动购买": True,
            # ↑ 打开不等于乱买：只买 0 元红包 + 精力低于阈值时的精力药，
            #   具体见 _do_shop 与 strategy.yaml 的 tuning.shop。
            "未知页面兜底": "点右下角",
            # 2026-12-25 玩家：林中小屋 = 自动训练（花金币自动打一局拼图小游戏），不要主动去；
            #   周日应进 湖边步道 子页（中间雾湖泛舟 属性+ / 右边 雪见便当 精力++）。仍留在
            #   TRIP_NAMES / _trip_only 里只用于识别出行页，选地点时会被排除。
            "排除地点": "游戏厅,林中小屋",
            "小游戏处理": "放弃",
            # 局内「精力」（顶栏 ⚡ a/130）：训练消耗它，低于这个值就不练了。
            # 只有两条恢复路径 —— 局内事件「精力+X」、周末出行「公园」(+30/+70)。
            # 药水对它无效，别搞混。
            "训练精力下限": 40,
            # 局外「专注」（弹窗 a/150，账号级体力）：只决定「能不能开一次训练」。
            # 不足时弹「专注恢复」，这里用药水补；**永远不点钻石**。
            "专注恢复": "用道具",        # 用道具 / 关闭
            "每轮最多补专注次数": 4,
            "跑完一轮就停": True,
            "保存截图": False,
        })
        # 运行期状态统一在这里初始化：CheckTask / StepTask 这类子类不走 run()，
        # 否则会 AttributeError（体检任务第一次跑就踩到了）。
        self.notes_done = False
        # 视觉层（2026-11-24）：页面指纹库懒加载；通用推进器失败计数；
        # 上一步页面（马尔可夫硬约束要用）
        self._anchor_cache = None
        self._anchor_hits = {}
        self._last_page_hint = None
        self._advance_fails = 0
        # 局内精力（每日页 a/b，上限约 130）：训练/休息决策的唯一依据
        self.stamina = None
        self.stamina_max = None
        # 局外「专注」（顶栏 a/b，上限 150）：只决定「够不够开一次训练」，
        # 不参与训练/休息决策。2026-11-23 玩家明确：这是局外账号资源。
        self.out_focus = None
        self.out_focus_max = None
        self.weekday = None
        self.item_checked = False
        self.read_fail_stop = False    # 训练项读数失败 → 主循环停机（玩家 2026-11-26）
        self._item_interrupt = None      # 读数被经理增益/剧情/遮罩打断时的页面名
        self.trip_picked = False
        # 「出行先探笔记，笔记 > 训练」（玩家 2026-11-23）：
        #   每日页同时有「训练」和「出行」时，先进出行页看地点标签里有没有笔记。
        #   有 → 直接出行；没有 → 退回每日页走训练。
        #   用「第N周-星期X」记今天已经探过，避免同一天反复进出。
        self.trip_probe = False          # 本次进出行页是「探笔记」，不是真要出行
        self.trip_probe_done = None      # **真的进过**出行页的那天，例如 "6-7"
        # 2026-11-24 第七周周六漏探笔记的根因：旧代码在**点击之前**就写 done，
        # 点「出行」被 FLUTTERVIEW 挡住时页面还在每日页，却被记成「今天探过了」，
        # 下一帧直接走训练分支。现在 done 只在真正进入出行页时才写，
        # 这里单独记「试了几次还没进去」，最多重试 3 次。
        self.trip_probe_retry = 0        # 当天点了出行但没进页面的次数
        self.trip_probe_retry_day = None # 上面那个计数属于哪一天
        self.trip_probe_disabled = False # 兼容旧状态；现在不再置 True（退回失败只放弃当天）
        self.trip_back_tries = 0         # 本次退出出行页试了几次
        # 探笔记的「两级右上角返回」还剩几层：2=扭蛋三选一页, 1=出行页, 0=无
        self.trip_probe_back = 0
        # 商店：以前 _do_shop 写好了却**从来没被调用过**（每日页没接入口），
        # 整轮跑下来一次店都没进、精力药也没买过（2026-11-23 查 run_1100/1105 日志确认）。
        # 现在每日页在「精力 < 阈值」时进店看一眼，按天记账，一天最多进一次。
        self.shop_day = None
        self.shop_week = None          # 上次看货是第几周（只用来给「找不到商店按钮」的日志去重）
        # 点了「商店」但还没确认真的进了店：(day, 已点次数)。进店前不写 shop_day（2026-12-24 修）
        self.shop_enter_pending = None
        self.unknown_count = 0
        self.known_overlay_hits = {}     # 已知浮层命中计数 {名称: 次数}，收工摘要用
        self.unknown_texts = []          # 真·未知页的文字（最多留 20 条），收工摘要/排复用
        self.minigame_tries = 0
        self.stock_idx = 0
        self.stock_tries = 0
        self.stock_picked = False
        self.slots_autofill = 0
        self.slots_empty = 0
        self.slots_checked_page = None   # 已经确认过「没有空槽」的那一页（只用来打一次日志）
        self.confirm_gray = 0            # 选人页「下一步」连续灰着几次了（配队没满就暂停）
        # 上一场训练在场上看到的器材数（商店买「器材暴击」要先确认器材上有人）
        self.last_equip_count = 0
        # 商店有没有精力道具卖：None=本期还没进过店 / True=有 / False=没有。
        # 「失败率全部>30 且无精力药 → 改练意识」这条规则要用它，没进店就不敢乱判。
        self.shop_has_stamina = None
        self.shop_bought = 0
        self.shop_bought_trip = 0        # 本次进店买了几件（每次进店清零）
        # 本次进店已经买过的类别。精力药/牛奶只买第一件：买完顶栏精力不一定立刻刷新，
        # 旧值会让下一轮又判成「精力见底」重复买（2026-11-28 周六 7→47 还接着买第二瓶）。
        self.shop_bought_cats = set()
        # 本次进店每个商品名试过几次。点开详情面板对不上名字时记为失败，试满 2 次就跳过 ——
        # 防止「白神的馈赠」这种 OCR 定位歪了的情况反复点同一张卡（2026-11-28 实测连点 4 次）。
        self.shop_tried_names = {}
        self.shop_frozen_names = set()   # 整轮冻结/不可购买商品（防死循环）
        self.shop_drag_off = False   # 新的一次进店：重新允许拖拽翻货架
        # 进店只扫一次货架、排一张购买名单（2026-11-29 玩家：别每买一件就重扫）。
        self.shop_scan_done = False
        self.shop_plan_queue = []
        self.shop_plan_pages = 0
        # 进店当天是星期几（1~7）：周六不囤精力药，商店页本身读不到星期X
        self.shop_weekday = None
        # 本轮主训人员（每局会换，由 _main_char_of_round 从画面上认，不写死名字）
        self.main_char_round = None
        # 已知主角名池：只用于剔除 OCR 粘连词（「百希雅」= 百目鬼 + 希雅），
        # 不作为「谁是主训」的判断依据。每轮认出新主训就补进来。
        self.known_main_chars = ["希雅", "闪堂"]
        self.route = {}
        self.in_training = False
        self.saw_training = False
        self.phase = PHASE_HALL
        self.choice_idx = 0
        self.choice_nochange = 0      # 选项页点了没反应的连续次数（到 6 停机报人工）
        self.stamina_refills = 0
        self.stamina_misses = 0

    # ---------- 基础 ----------

    def _force_visible(self):
        """把游戏窗口强制恢复并抢回前台。

        2026-11-23 06:27 踩坑：**Windows 输入体验（TextInputHost.exe）** 把前台抢走了，
        ok-script 的 `visible` 字段其实是 is_foreground()，于是它认定窗口不可见 →
        截图整条链路卡死（next_frame 不返回）。SetForegroundWindow 会被前台锁拒绝，
        必须用 AttachThreadInput 把输入队列粘上去才行；粘上还不行就把那个抢前台的
        TextInputHost 结束掉（系统会自动重启它，不影响使用）。
        """
        try:
            import win32gui
            import win32process
            import ctypes
            h = win32gui.FindWindow(None, "篮球少女：飞跃巅峰")
            if not h:
                return False
            u = ctypes.windll.user32
            u.ShowWindow(h, 9)                      # SW_RESTORE
            fg = win32gui.GetForegroundWindow()
            if fg == h:
                return True
            try:
                tid_fg = win32process.GetWindowThreadProcessId(fg)[0]
                tid_me = win32process.GetWindowThreadProcessId(h)[0]
                u.AttachThreadInput(tid_fg, tid_me, True)
                u.BringWindowToTop(h)
                u.SetForegroundWindow(h)
                u.AttachThreadInput(tid_fg, tid_me, False)
            except Exception:
                pass
            if win32gui.GetForegroundWindow() == h:
                self.log_info("已用 AttachThreadInput 抢回前台")
                return True
            # 最后手段：把抢前台的 TextInputHost 杀掉（它只是输入法候选窗宿主，会自动重启）
            try:
                _, pid = win32process.GetWindowThreadProcessId(fg)
                import win32api
                proc = win32api.OpenProcess(0x0400 | 0x0010, False, pid)
                exe = win32process.GetModuleFileNameEx(proc, 0)
                if "TextInputHost.exe" in exe:
                    self.log_warning(f"前台被 {exe} 占用，结束它 pid={pid}")
                    import subprocess
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                   capture_output=True, timeout=5)
                    time.sleep(0.8)
                    u.SetForegroundWindow(h)
                    if win32gui.GetForegroundWindow() == h:
                        self.log_info("抢回前台成功")
                        return True
            except Exception as e:
                self.log_warning(f"清理抢前台的进程失败: {e}")
            self.log_warning(f"窗口仍未回到前台（当前前台：{win32gui.GetWindowText(win32gui.GetForegroundWindow())!r}）")
            return False
        except Exception as e:
            self.log_warning(f"强制恢复窗口失败: {e}")
            return False

    def _ensure_foreground(self):
        """点击前确认游戏在前台。

        为什么必须做（2026-11-23 查框架源码确认）：
          * 截图走 BitBlt_RenderFull(PrintWindow) → **后台也能抓**，被别的窗口挡住无所谓；
          * 点击走 Pynput 的真实鼠标事件，框架的 `clickable()` = 窗口 is_foreground()，
            **窗口不在前台时点击直接被丢弃**（只打一行 info，不报错）。
          表现就是「日志一直在走、游戏一动不动」，很像卡死。
        2026-11-23 17:00 根治焦点问题（玩家用向日葵远程看画面，焦点被切走）：
          原来这里 3 秒节流，节流窗口内焦点被抢走就完全不检查、不重抢，
          于是 Pynput 点击连丢十几步 → 页面卡住不动。现在拆成两段：
            · 廉价检查（每次都做，微秒级）：FindWindow + GetForegroundWindow，
              在前台就立刻返回，不做任何重量操作；
            · 重量抢回（仅不在前台时）：AttachThreadInput + SetForegroundWindow。
          主循环每步、每次 click/send_key 前都调它，保证点击那一刻游戏一定在前台。
        """
        try:
            import win32gui
            h = win32gui.FindWindow(None, "篮球少女：飞跃巅峰")
            if not h or win32gui.GetForegroundWindow() == h:
                return True
        except Exception:
            return False
        # 不在前台：日志做节流（避免向日葵反复切时刷屏），但抢前台动作每次都做
        now = time.time()
        if now - getattr(self, "_last_fg_log", 0.0) >= 3.0:
            self._last_fg_log = now
            try:
                fg_title = win32gui.GetWindowText(win32gui.GetForegroundWindow())
            except Exception:
                fg_title = "?"
            self.log_warning(f"游戏窗口不在前台（当前：{fg_title!r}）→ 点击会被丢弃，抢回中")
        # 抢前台本身也可能失败（AttachThreadInput 被拒等）；吞掉异常让点击继续走
        # ——就算这次点击被框架丢弃，也好过整个任务抛异常崩掉。
        try:
            return self._force_visible()
        except Exception as e:
            self.log_warning(f"抢回前台失败：{e}")
            return False

    def _start_watchdog(self):
        """看门狗：跑的过程中窗口被隐藏/最小化，next_frame() 会**永久阻塞**，
        主循环连一条日志都打不出来（2026-11-23 06:27 实测卡了 2 分钟）。
        单独起个线程盯「多久没走一步」，超时就强制把窗口拉回来。"""
        import threading
        self._last_step_at = time.time()
        self._watchdog_stop = False

        def loop():
            while not self._watchdog_stop:
                time.sleep(3.0)
                gap = time.time() - self._last_step_at
                if gap < 20:
                    continue
                self.log_warning(f"{gap:.0f}s 没有进展（游戏窗口可能被隐藏/最小化），强制恢复窗口")
                self._force_visible()

        threading.Thread(target=loop, daemon=True, name="bsg-watchdog").start()

    def _frame(self, timeout=5.0):
        """取一帧新画面。

        注意：nullable_frame() 只是返回缓存，不会触发采集 —— 用它会导致一直拿到同一帧。
        真正的取帧入口是 next_frame()，它在窗口不可见时会**一直阻塞**，所以先判窗口。

        踩坑（2026-11-23 06:30）：试过把 next_frame() 丢进子线程加超时，结果超时后
        那个线程还卡在采集里，继续持有取帧锁 → 后面每一次截图都超时，整个采集死掉。
        **不能靠线程超时兜底**。正确做法是保证窗口一直是可见/非最小化（看门狗负责）。
        """
        if not _game_visible():
            self._force_visible()
            return None
        try:
            frame = self.next_frame()
        except Exception as e:
            msg = str(e)
            if "pause" in msg.lower():
                self.log_warning(f"执行器处于暂停状态，恢复后重试：{msg}")
                try:
                    self.executor.paused = False
                    self.executor.reset_scene(check_enabled=False)
                except Exception:
                    pass
            else:
                self.log_warning(f"取帧失败：{msg}")
            return None
        # 全黑帧 = 显示器断电/场景切换/采集掉线，不能拿去判页面（会把黑屏当未知页乱点）
        if frame is not None and float(frame.mean()) < 8:
            self.log_warning(f"画面接近全黑（均值 {float(frame.mean()):.1f}），可能显示器断电或切换场景")
            return None
        return frame

    def _foreground(self):
        """把游戏窗口拉回前台；点击用真实鼠标事件，不在前台会点到别处。"""
        try:
            import win32con
            import win32gui
            h = win32gui.FindWindow(None, "篮球少女：飞跃巅峰")
            if h and win32gui.GetForegroundWindow() != h:
                win32gui.ShowWindow(h, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(h)
                self.log_info("已把游戏窗口拉回前台")
        except Exception as e:
            self.log_warning(f"前置窗口失败: {e}")

    SHOT_TAGS = {"选择队友": "pick", "笔记选择": "note", "器材选择": "equip",
                 "训练项页": "core", "每日页": "day", "商店": "shop"}

    def _shot(self, frame, tag):
        try:
            import cv2
            os.makedirs("screenshots/auto", exist_ok=True)
            tag = str(tag)
            for k, v in self.SHOT_TAGS.items():
                tag = tag.replace(k, v)
            # cv2.imwrite 不吃非 ASCII 文件名（实测写出来是 "鍣ㄦ潗閫夋嫨" 这种乱码）
            tag = "".join(c if (c.isascii() and (c.isalnum() or c in "-_")) else "_"
                          for c in tag)
            p = f"screenshots/auto/{time.strftime('%H%M%S')}_{tag}.png"
            cv2.imwrite(p, frame)
            return p
        except Exception:
            return None

    def _audit_path(self, week, day, tag):
        """读数证据目录：logs/audit/<run_id>/W<周>D<星期>/<时刻>_<tag>.png。

        玩家 2026-11-23 16:47 要求「重跑一周，把每天读数的截图和判定结果都保留，
        人工检查」。所以每次训练项页逐项读数都落一份：截图 + 那帧的 OCR 原文 +
        识别出的队友/器材/失败率/等级 + 打分，按「周 / 星期」分目录，绝不覆盖。
        """
        try:
            import cv2
            run = getattr(self, "run_id", None) or "norun"
            w = week if week is not None else 0
            d = day if day is not None else 0
            d = os.path.join("logs", "audit", str(run), f"W{w}D{d}")
            os.makedirs(d, exist_ok=True)
            # 训练项名是中文，cv2/文件名不吃非 ASCII → 先转英文缩写，
            # 否则 core1_投射 变成 core1___，人工分不清是哪个训练项。
            zh2en = {"投射": "Shoot", "弹跳": "Jump", "防守": "Def",
                     "体能": "Phys", "运控": "Dribble", "意识": "IQ"}
            tag = str(tag)
            for zh, en in zh2en.items():
                tag = tag.replace(zh, en)
            tag = "".join(c if (c.isascii() and (c.isalnum() or c in "-_")) else "_"
                          for c in tag)
            return os.path.join(d, f"{time.strftime('%H%M%S')}_{tag}")
        except Exception:
            return None

    def _audit_save(self, week, day, tag, frame, text):
        """存一帧读数证据：同名 .png + .txt（OCR 原文 + 判定）。失败不影响主流程。"""
        audit_cfg = self._tuning().get("audit") or {}
        if audit_cfg.get("enabled") is False:
            return None
        base = self._audit_path(week, day, tag)
        if not base:
            return None
        try:
            import cv2
            if frame is not None:
                cv2.imwrite(base + ".png", frame)
            with open(base + ".txt", "w", encoding="utf-8") as f:
                f.write(text if isinstance(text, str) else str(text))
            return base
        except Exception:
            return None

    def _frame_retry(self, tries=3, wait=0.6):
        """取帧并重试。切场景/白闪的那一两帧会取不到，连拍时不能因为一次失败就少一帧。"""
        for _ in range(tries):
            f = self._frame()
            if f is not None:
                return f
            self.sleep(wait)
        return None

    def _texts(self, frame):
        """框架 OCR 结果 → 轻量文本视图。

        框架 `self.ocr()` 返回的就是 `Box` 列表（name = 识别出的文字），这里只做一层
        「下标 + 中心点」投影，让 100 多处 `it["t"] / it["cx"]` 不用同时改。
        **匹配与点击已经全部走框架**（find_box_by_name / find_boxes_by_name / click_box），
        这一层不再包含任何自己的算法 —— 2026-11-24 去重。
        """
        boxes = self.ocr(frame=frame) or []
        return [{"b": b, "t": (b.name or "").strip(),
                 "cx": (b.x + b.width / 2), "cy": (b.y + b.height / 2)} for b in boxes]

    def _find(self, items, words, exact=False):
        """按词找第一个命中的文字框（框架 find_box_by_name）。

        exact=True  → 整串相等；
        exact=False → 子串（转成正则交给框架，不再自己遍历）。
        与老实现的一个差别：**词的先后顺序现在有优先级**（框架语义）——
        `["取消", "关闭"]` 会优先返回「取消」，而不是屏幕上先出现的那个。
        """
        if not items:
            return None
        if isinstance(words, str):
            words = [words]
        boxes = [it["b"] for it in items if it.get("b") is not None]
        if not boxes:      # 测试里手工构造的裸 dict（只有 t/cx/cy）
            for w in words:
                for it in items:
                    if (it["t"] == w) if exact else (w in it["t"]):
                        return it
            return None
        pats = list(words) if exact else [re.compile(re.escape(w)) for w in words]
        hit = find_box_by_name(boxes, pats)
        if hit is None:
            return None
        return next((it for it in items if it.get("b") is hit), None)

    def _all(self, items, pat):
        """按正则找全部命中的文字框（框架 find_boxes_by_name）。"""
        if not items:
            return []
        boxes = [it["b"] for it in items if it.get("b") is not None]
        if not boxes:
            rx = re.compile(pat)
            return [it for it in items if rx.search(it["t"])]
        hits = set(id(b) for b in find_boxes_by_name(boxes, [re.compile(pat)]))
        return [it for it in items if id(it.get("b")) in hits]

    def _yellow_btn_center(self, frame, it):
        """在文字框周围找**真实的黄色按钮矩形**，返回其中心（找不到返回 None）。

        2026-11-23 实测（行为卡页「请选择1个技能」）：OCR 给「确定」的框中心是 (1567,978)，
        而按钮实体在 y 980~1052、中心 (1583,1016) —— 照着 OCR 坐标点会落在按钮上方空白处。
        这一页连点 15 次都没反应，最后靠「连续 15 步无变化」停机。
        所以凡是"黄底大字"的主按钮（确定/决定/开始训练…），一律以黄色矩形为准。

        2026-11-24 去重：原来自己写 HSV 掩膜 + 闭运算 + 轮廓筛选，
        改成框架 find_color_rectangles（同样的活，带填充率阈值），少一份重复实现。
        """
        if frame is None:
            return None
        h, w = frame.shape[:2]
        x1 = max(int(it["cx"] - 0.30 * w), 0)
        x2 = min(int(it["cx"] + 0.30 * w), w)
        y1 = max(int(it["cy"] - 0.06 * h), 0)
        y2 = min(int(it["cy"] + 0.14 * h), h)
        if x2 - x1 < 20 or y2 - y1 < 16:
            return None
        try:
            rects = find_color_rectangles(
                frame, BTN_YELLOW,
                min_width=int(0.08 * w), min_height=int(0.025 * h),
                threshold=0.50, box=Box(x1, y1, x2 - x1, y2 - y1))
        except Exception:
            rects = []
        if not rects:
            return None
        r = max(rects, key=lambda b: b.width * b.height)
        return r.x + r.width / 2.0, r.y + r.height / 2.0

    # ---------- 焦点根治：所有点击/按键前强制确认游戏前台 ----------

    # ---------- 步进调试模式（玩家 2026-12-24）----------
    # 开关：`.state/step/ON` 文件存在即开启（AI / 人可随时增删，运行中立即生效）。
    # 每次点击前把「第几步、什么页面、打算点哪个文字/坐标、整屏 OCR 列表、截图」写进
    # `.state/step/request.json`，然后阻塞等待 `.state/step/response.json`（seq 要对上）：
    #   {"seq":N,"action":"approve"}            照原计划点
    #   {"seq":N,"action":"pick","index":i}     改点 OCR 列表第 i 项
    #   {"seq":N,"action":"pick","text":"xxx"}  改点第一个包含 xxx 的 OCR 项
    #   {"seq":N,"action":"xy","x":..,"y":..}   改点指定坐标
    #   {"seq":N,"action":"skip"}               这一步不点
    #   {"seq":N,"action":"stop"}               停止本轮（保留断点）
    def _step_dir(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(root, ".state", "step")

    def _step_on(self):
        try:
            return os.path.exists(os.path.join(self._step_dir(), "ON"))
        except Exception:
            return False

    def _step_gate(self, x, y):
        """步进闸门：写请求 → 等确认 → 返回 (x, y) 或 None(跳过)；stop 抛 StepStopRequested。"""
        import json
        d = self._step_dir()
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            return (x, y)
        ctx = getattr(self, "_step_ctx", None) or {}
        items = ctx.get("items") or []
        frame = ctx.get("frame")
        seq = int(getattr(self, "_step_seq", 0)) + 1
        self._step_seq = seq
        lst, near_i, best_d = [], None, 1e18
        for i, it in enumerate(items):
            cx, cy = float(it.get("cx", 0)), float(it.get("cy", 0))
            dd = abs(cx - x) + abs(cy - y)
            lst.append({"i": i, "t": str(it.get("t") or ""), "cx": int(cx), "cy": int(cy)})
            if dd < best_d:
                best_d, near_i = dd, i
        shot = os.path.join(d, f"frame_{seq:04d}.jpg")
        try:
            if frame is not None:
                cv2.imencode(".jpg", frame)[1].tofile(shot)   # 非 ASCII 路径安全写法
            else:
                shot = ""
        except Exception:
            shot = ""
        resp_p = os.path.join(d, "response.json")
        req = {
            "seq": seq, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "step": ctx.get("step"), "page": ctx.get("page"),
            "x": int(x), "y": int(y),
            "target": lst[near_i] if near_i is not None else None,
            "dist": int(best_d) if near_i is not None else None,
            "shot": shot, "items": lst,
        }
        try:
            if os.path.exists(resp_p):
                os.remove(resp_p)
            tmp = os.path.join(d, "request.json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(req, f, ensure_ascii=False, indent=1)
            os.replace(tmp, os.path.join(d, "request.json"))
        except Exception as e:
            self.log_warning(f"[步进] 写 request.json 失败（{e}）→ 直接放行点击")
            return (x, y)
        tgt = (req["target"] or {}).get("t", "?")
        self.log_info(f"[步进] 待确认 #{seq}｜第{ctx.get('step')}步 页面「{ctx.get('page')}」"
                      f"｜计划点 ({int(x)},{int(y)})≈「{tgt}」(距{req['dist']}px)"
                      f"｜写 response.json: approve/pick/skip/stop")
        while True:
            self._last_step_at = time.time()      # 别让看门狗把「等确认」当成卡住
            if not self._step_on():
                self.log_info("[步进] 开关已关闭 → 本次放行")
                return (x, y)
            r = None
            try:
                with open(resp_p, encoding="utf-8") as f:
                    r = json.load(f)
            except Exception:
                r = None
            if r and int(r.get("seq") or 0) == seq:
                act = str(r.get("action") or "approve").lower()
                if act in ("skip", "no"):
                    self.log_info(f"[步进] #{seq} 操作者选择跳过本次点击")
                    return None
                if act == "stop":
                    self.log_info(f"[步进] #{seq} 操作者选择停止本轮")
                    raise StepStopRequested()
                if act == "xy" and "x" in r and "y" in r:
                    nx, ny = float(r["x"]), float(r["y"])
                elif act == "pick":
                    idx = r.get("index")
                    txt = r.get("text")
                    it = None
                    try:
                        if idx is not None:
                            it = items[int(idx)]
                        elif txt:
                            it = next((z for z in items if str(txt) in str(z.get("t") or "")), None)
                    except Exception:
                        it = None
                    if it is None:
                        self.log_warning(f"[步进] #{seq} pick 找不到目标（{r.get('index')!r}/{r.get('text')!r}）→ 按原计划点")
                        return (x, y)
                    try:
                        nx, ny = self._item_landing(it)
                    except Exception:
                        nx, ny = float(it.get("cx", 0)), float(it.get("cy", 0))
                    self.log_info(f"[步进] #{seq} 操作者改点「{it.get('t')}」@{int(nx)},{int(ny)}")
                else:
                    self.log_info(f"[步进] #{seq} 操作者确认 → 按原计划点击")
                    return (x, y)
                return (float(nx), float(ny))
            time.sleep(0.2)

    def click(self, *args, **kwargs):
        """覆盖框架 click：点击那一刻必须保证游戏在前台。

        框架 PynputInteraction.click() 开头就 `if not clickable(): return`——
        窗口不在前台时点击被静默丢弃（只打日志、不报错），表现就是「点了一直没反应」。
        click_relative / click_box 内部最终都调到 self.click，覆盖这里一处即可全覆盖。
        向日葵远程、切窗口看资料、输入法候选框都会抢焦点，所以必须每次点击前确认。
        """
        x = args[0] if len(args) > 0 else kwargs.get("x")
        y = args[1] if len(args) > 1 else kwargs.get("y")
        # 步进模式：所有点击（含 click_relative 透传下来的）都先过闸门
        woke = 0.0
        if (self._step_on() and isinstance(x, (int, float)) and isinstance(y, (int, float))
                and not isinstance(x, bool) and not isinstance(y, bool)):
            _t0 = time.time()
            got = self._step_gate(float(x), float(y))
            woke = time.time() - _t0
            if got is None:
                return
            x, y = got
            if len(args) > 0:
                args = (x, y) + tuple(args[2:])
            else:
                kwargs["x"], kwargs["y"] = x, y
            if "x" in kwargs and len(args) > 0:
                kwargs.pop("x", None)
                kwargs.pop("y", None)
        self._ensure_foreground()
        if woke >= 1.0:
            # 2026-12-24 实跑：步进阻塞 9s 后放行的点击「点了等于没点」（卡片没被选中，
            # 点击前后两帧字节完全相同）。长时间等待后先重申前台、给窗口一点时间
            # 重新接收输入，再发点击。
            self.log_info(f"[步进] 阻塞 {woke:.1f}s 后放行 → 重申前台并等 0.15s 再点")
            self._ensure_foreground()
            time.sleep(0.15)
        if (isinstance(x, (int, float)) and isinstance(y, (int, float))
                and not isinstance(x, bool) and self._blocked_at(x, y)):
            # 2026-11-24 10:00 实跑踩坑：日志一直点右上角 ↩，画面 15 步零变化。
            # 真相不是「弹窗退不出去」，而是 WorkBuddy 自己的覆盖窗口压住了游戏右上角，
            # 鼠标事件被它截走（WindowFromPoint 打出来是 FLUTTERVIEW）。
            # 判断「窗口在前台」骗过了所有人：前台确实是游戏，但坐标处最顶层的不是它。
            self._click_topmost(x, y)
            return
        return super().click(*args, **kwargs)

    def _game_hwnd(self):
        try:
            import win32gui
            return win32gui.FindWindow(None, "篮球少女：飞跃巅峰") or 0
        except Exception:
            return 0

    def _blocked_at(self, cx, cy):
        """目标点最顶层的窗口是不是游戏自己。False=没被挡，True=被别人盖住了。"""
        h = self._game_hwnd()
        if not h:
            return False
        try:
            import win32gui
            sx, sy = win32gui.ClientToScreen(h, (int(cx), int(cy)))
            top = win32gui.WindowFromPoint((sx, sy))
            if not top:
                return False
            root = top
            while True:
                parent = win32gui.GetParent(root)
                if not parent:
                    break
                root = parent
            return root != h
        except Exception:
            return False

    def _click_topmost(self, cx, cy):
        """被别的窗口盖住时的点击：临时把游戏置顶 → 原生鼠标事件 → 恢复。

        只在这一种情况下动手（正常路径不走这里），避免每次点击都折腾窗口层级。
        """
        h = self._game_hwnd()
        now = time.time()
        if now - getattr(self, "_blocked_log_ts", 0.0) >= 3.0:
            self._blocked_log_ts = now
            try:
                import win32gui
                sx, sy = win32gui.ClientToScreen(h, (int(cx), int(cy)))
                cover = win32gui.GetWindowText(win32gui.WindowFromPoint((sx, sy)))
            except Exception:
                cover = "?"
            self.log_warning(f"目标点 ({int(cx)},{int(cy)}) 被「{cover}」挡住 → 临时置顶游戏再点")
        try:
            import win32api
            import win32con
            import win32gui
            win32gui.SetWindowPos(h, win32con.HWND_TOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002)
            time.sleep(0.12)
            sx, sy = win32gui.ClientToScreen(h, (int(cx), int(cy)))
            win32api.SetCursorPos((sx, sy))
            time.sleep(0.05)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            time.sleep(0.05)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            time.sleep(0.12)
            win32gui.SetWindowPos(h, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002)
        except Exception as e:
            self.log_warning(f"置顶点击失败，退回普通点击：{e}")
            try:
                super().click(cx, cy)
            except Exception:
                pass

    def send_key(self, *args, **kwargs):
        """键盘同理：PynputInteraction.send_key() 也检查 clickable()。"""
        self._ensure_foreground()
        return super().send_key(*args, **kwargs)

    def _wheel(self, rx, ry, notches):
        """在窗口相对位置滚轮。notches > 0 = 往下翻（看下面还没露出来的商品）。

        2026-11-27 录制确认：商店货架、选人/选笔记/选器材的卡片列表都是 ScrollRect，
        滚轮和拖拽都能滚。滚轮每次固定一格、没有惯性残余，比拖拽好控制 ——
        拖拽松手后还会惯性滑一段，落点会差半行，滚轮不会。

        2026-11-29 修正：**商店货架不吃滚轮**。实拍复核：连发 3 格，画面只挪 1.6px
        （相位相关 0.997，等于没动）。所以 `_scroll_shelf` 里滚轮只是第一下试探，
        拉不动就转拖拽 —— 别的列表（选人/笔记/器材）仍然靠滚轮，那里是好用的。
        """
        h = self._game_hwnd()
        if not h:
            return False
        self._ensure_foreground()
        try:
            import win32api
            import win32con
            import win32gui
            _, _, cw, ch = win32gui.GetClientRect(h)
            sx, sy = win32gui.ClientToScreen(h, (int(cw * rx), int(ch * ry)))
            win32api.SetCursorPos((sx, sy))
            time.sleep(0.12)
            win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, -120 * int(notches), 0)
            time.sleep(0.35)
            return True
        except Exception as e:
            self.log_warning(f"滚轮失败：{e}")
            return False

    def _drag_rel(self, rx0, ry0, rx1, ry1, steps=10, gap=0.02):
        """在窗口里从 (rx0,ry0) 按住拖到 (rx1,ry1)（相对坐标）。

        2026-11-29 玩家反馈「商店滚轮只有几个像素」+ 实拍复核（同一家店连翻 4 屏，
        画面只位移 1.6px，相关度 0.997）→ 这家店的 ScrollRect **不吃合成滚轮事件**，
        只能拖。拖动分段发 SetCursorPos（不是一次跳到终点），否则游戏当成一次点击。
        """
        h = self._game_hwnd()
        if not h:
            return False
        self._ensure_foreground()
        try:
            import win32api
            import win32con
            import win32gui
            _, _, cw, ch = win32gui.GetClientRect(h)
            x0, y0 = win32gui.ClientToScreen(h, (int(cw * rx0), int(ch * ry0)))
            x1, y1 = win32gui.ClientToScreen(h, (int(cw * rx1), int(ch * ry1)))
            win32api.SetCursorPos((x0, y0))
            time.sleep(0.1)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            # Unity 的 ScrollRect 有拖动阈值（约 5~10px）。先挪一小段并停一下，
            # 让游戏先认定「这是拖拽、不是点卡片」，再走完剩下的 —— 否则会滑出商品详情。
            win32api.SetCursorPos((int(x0 + (x1 - x0) * 0.08),
                                   int(y0 + (y1 - y0) * 0.08)))
            time.sleep(0.06)
            for i in range(1, int(steps) + 1):
                t = 0.08 + 0.92 * (i / float(steps))
                win32api.SetCursorPos((int(x0 + (x1 - x0) * t),
                                       int(y0 + (y1 - y0) * t)))
                time.sleep(gap)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            time.sleep(0.45)
            return True
        except Exception as e:
            self.log_warning(f"拖拽失败：{e}")
            return False

    def _item_landing(self, it):
        """算一个文字框的**真实落点**（= box 中心），供日志和点击共用。

        2026-12-09 玩家要求根治「日志写的和真正点的不是一回事」：
        以前日志打 it['cx'],it['cy']（OCR 文字框中心），点击却走
        click_box(b, 0.5, 0.5)（box 中心 + 随机抖动），两条路径各算各的，
        日志不可信。现在统一从这里出落点，日志和点击用同一个值。
        """
        b = it.get("b")
        if b is not None:
            return b.x + b.width * 0.5, b.y + b.height * 0.5
        return it["cx"], it["cy"]

    def _click_item(self, it, why="", spot=None):
        """点一个文字框：日志与点击用同一落点（spot 或 box 中心）。

        after_sleep=0：节奏由调用方的 sleep 显式控制（和改造前一致）。
        """
        x, y = spot if spot is not None else self._item_landing(it)
        note = ""
        if abs(x - it["cx"]) + abs(y - it["cy"]) > 6:
            note = f" [文字框中心({int(it['cx'])},{int(it['cy'])})]"
        self.log_info(f"点击「{it['t']}」@({int(x)},{int(y)}) {why}{note}")
        self.click(x, y)

    def _btn_center(self, frame, it, reach=0.28):
        """在文字附近找**按钮实体矩形**，返回它的中心；找不到返回 None。

        为什么要这一步（2026-11-23 两次踩坑）：
          · 行为卡「确定」OCR 框中心比按钮实体高 38px，连点 15 次全点在按钮上方空白；
          · 赛前准备「前往比赛」OCR 给 (1706,929)，按钮实体中心 (1653,978)，
            偏 53/49px，同样点空，15 步后停机。
          OCR 框只框住**字**，字在按钮里通常偏上（有的还偏右），所以主按钮一律按
          「色块矩形」定位，而不是按文字框中心。

        认三类按钮底色：金黄 / 浅灰（不可点的主按钮）/ 蓝（次要按钮）。
        """
        if frame is None:
            return None
        h, w = frame.shape[:2]
        x1 = max(int(it["cx"] - reach * w), 0)
        x2 = min(int(it["cx"] + reach * w), w)
        y1 = max(int(it["cy"] - 0.10 * h), 0)
        y2 = min(int(it["cy"] + 0.10 * h), h)
        patch = frame[y1:y2, x1:x2]
        if patch.size == 0:
            return None
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        H, S, V = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        # 按「可信度」分三档逐档尝试：金黄最可信（就是主按钮），其次蓝色，最后浅灰。
        tiers = [
            ((H >= 16) & (H <= 42) & (S >= 110) & (V >= 160)),      # 金黄主按钮
            ((H >= 85) & (H <= 115) & (S >= 70) & (V >= 110)),      # 蓝
            ((S <= 45) & (V >= 165)),                               # 浅灰按钮
        ]
        for mask in tiers:
            m = mask.astype(np.uint8) * 255
            m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((13, 13), np.uint8))
            cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            best = None
            for c in cnts:
                bx, by, bw, bh = cv2.boundingRect(c)
                if bw < 0.05 * w or bh < 0.022 * h or bw > 0.40 * w:
                    continue
                if not (2.2 <= bw / float(bh) <= 16):
                    continue
                # 必须是「一整块」的实心矩形：按钮底色是纯色，背景/渐变会被这条挡掉
                if cv2.contourArea(c) / float(bw * bh) < 0.60:
                    continue
                cx_, cy_ = bx + x1 + bw / 2.0, by + y1 + bh / 2.0
                dist = abs(cx_ - it["cx"]) + abs(cy_ - it["cy"])
                if dist > 0.14 * w:
                    continue
                key = (bw * bh) - dist * 2.0
                if best is None or key > best[0]:
                    best = (key, cx_, cy_)
            if best:
                return (best[1], best[2])
        return None

    def _click_btn(self, it, why="", frame=None):
        """点主按钮：先按色块矩形定位，定位不到才退回文字框中心。"""
        spot = self._btn_center(frame, it)
        if spot:
            off = abs(spot[0] - it["cx"]) + abs(spot[1] - it["cy"])
            if off > 6:
                self.log_info(f"点击「{it['t']}」@({int(spot[0])},{int(spot[1])}) {why} "
                              f"[按按钮矩形定位，文字框偏了 {int(off)}px]")
                self.click(spot[0], spot[1])
                return
        self._click_item(it, why)

    def _yellow_ratio(self, frame, box, pad=28):
        """框外扩一圈后统计黄色像素占比 —— 按钮是黄底，但文字框本身是黑的，
        直接取平均色会判成「不是黄按钮」，所以看占比更准。"""
        h, w = frame.shape[:2]
        x1 = max(int(box.x) - pad, 0)
        y1 = max(int(box.y) - pad, 0)
        x2 = min(int(box.x + box.width) + pad, w)
        y2 = min(int(box.y + box.height) + pad, h)
        if x2 <= x1 or y2 <= y1:
            return 0.0
        patch = frame[y1:y2, x1:x2]
        b = patch[:, :, 0].astype(int)
        g = patch[:, :, 1].astype(int)
        r = patch[:, :, 2].astype(int)
        mask = (r > 185) & (g > 125) & (b < 150) & ((r - b) > 55)
        return float(mask.mean())

    def _is_yellow_btn(self, frame, it):
        return (self.is_yellow(self.mean_bgr(it["b"], frame))
                or self._yellow_ratio(frame, it["b"]) > 0.45)

    def _click_confirm(self, items, frame):
        """点当前页的主按钮；只有黄色才点，灰的不动。"""
        for w in CONFIRM:
            it = self._find(items, [w], exact=True)
            if not it:
                continue
            bgr = self.mean_bgr(it["b"], frame)
            ratio = self._yellow_ratio(frame, it["b"])
            if self.is_yellow(bgr) or ratio > 0.45:
                self._click_item(it, f"[主按钮 {w} 黄色 占比{ratio:.2f}]")
                return True
            self.log_info(f"「{w}」不是黄色 BGR={bgr}，跳过")
        return False

    # ---------- 空槽位（未选满）检查 ----------

    def _find_empty_slots(self, frame, cfg=None, debug=False):
        """找「还没选东西」的槽位，返回相对坐标列表。

        长这样：**金色粗边框 + 近白底色 + 中间一个黄色十字**（器材页第 5 格实测），
        跟已选中的卡片（整块金黄、饱和度很高）区分明显。

        只统计有金色描边的方形、内部足够白、且内部还留着黄色十字的框，
        三个条件同时成立才认，避免把金色徽章/图标误判成空槽。
        """
        cfg = cfg or (self._tuning().get("pick_slots") or {})
        h, w = frame.shape[:2]
        box = cfg.get("region") or [0.02, 0.42, 0.68, 0.78]
        x0, y0, x1, y1 = (int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h))
        x0, y0 = max(x0, 0), max(y0, 0)
        x1, y1 = min(x1, w), min(y1, h)
        if x1 - x0 < 40 or y1 - y0 < 40:
            return []
        roi = frame[y0:y1, x0:x1]
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)

        gold = cv2.inRange(hsv, (15, 80, 120), (40, 255, 255))
        gold = cv2.morphologyEx(gold, cv2.MORPH_CLOSE,
                                cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
        cnts, _ = cv2.findContours(gold, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        min_h = float(cfg.get("min_height") or 0.09) * h
        max_h = float(cfg.get("max_height") or 0.24) * h
        min_white = float(cfg.get("min_white") or 0.55)

        out = []
        rejects = []
        for c in cnts:
            x, y, bw, bh = cv2.boundingRect(c)
            if not (min_h <= bh <= max_h):
                rejects.append(f"{bw}x{bh} 高度不在 {min_h:.0f}~{max_h:.0f}")
                continue
            if not (0.72 < bw / bh < 1.35):
                rejects.append(f"{bw}x{bh} 不是方的({bw / max(bh, 1):.2f})")
                continue
            if cv2.contourArea(c) / float(bw * bh) < 0.35:
                rejects.append(f"{bw}x{bh} 空心(填充率低)")
                continue
            # 内部中间 46%：必须是近白
            ix, iy = x + int(bw * 0.27), y + int(bh * 0.27)
            ip = hsv[iy:iy + int(bh * 0.46), ix:ix + int(bw * 0.46)]
            if ip.size == 0:
                continue
            white = float(((ip[:, :, 1] < 45) & (ip[:, :, 2] > 215)).mean())
            if white < min_white:
                rejects.append(f"{bw}x{bh} 不够白 {white:.2f}<{min_white}")
                continue
            # 内部还得留着黄色十字
            cx, cy = x + int(bw * 0.35), y + int(bh * 0.35)
            cp = hsv[cy:cy + int(bh * 0.30), cx:cx + int(bw * 0.30)]
            if cp.size == 0:
                continue
            cross = float((cv2.inRange(cp, (15, 80, 120), (40, 255, 255)) > 0).mean())
            if cross < 0.08:
                rejects.append(f"{bw}x{bh} 白但没黄十字 {cross:.2f}")
                continue
            out.append(dict(cx=(x + x0 + bw / 2.0) / w, cy=(y + y0 + bh / 2.0) / h,
                            w=bw / float(w), h=bh / float(h),
                            white=round(white, 2), cross=round(cross, 2)))
        if debug:
            self.log_info(f"加号检测：金框候选 {len(cnts)} 个 → 命中 {len(out)} 个"
                          f"｜ROI({x0},{y0})-({x1},{y1}) 高度门槛 {min_h:.0f}~{max_h:.0f}px"
                          f"｜被拒：{rejects[:8]}")
        out.sort(key=lambda d: d["cx"])
        return out

    def _slots_ready(self, page, items, frame):
        """开训前选人页的「选满了没」闸门。

        有空槽（金色框 + 白底 + 黄加号）= 还有东西没选。

        玩家 2026-11-23 12:47 明确：
          「如果有空的，你不要自己点自动选择，而且停止并且弹出提示」
        所以现在**绝不代为选择**：发现空槽 → 截图 → 桌面置顶弹窗 → 暂停，
        等玩家自己把编队配好再继续。想恢复「先点一次自动选择」，
        把 config/strategy.yaml 里 pick_slots.auto_fill_first 改成 true。
        返回 "ok" / "wait"（刚点完自动选择，下一帧再看）/ "pause"（停下等人工）。
        """
        cfg = self._tuning().get("pick_slots") or {}
        if cfg.get("check") is False:
            return "ok"
        pages = cfg.get("pages") or ["选择队友", "笔记选择", "器材选择"]
        if page not in pages:
            return "ok"

        first_time = self.slots_checked_page != page
        slots = self._find_empty_slots(frame, cfg, debug=first_time)
        if first_time and cfg.get("snapshot", True):
            # 每页第一次进来留一张原图，方便事后离线校准「加号检测」
            # （以前只有检测到空槽才存图，结果没报空槽时根本分不清是没空槽还是没检出）
            self._shot(frame, f"slots_{page}")
        self.slots_empty = len(slots)
        if not slots:
            # 每一页第一次通过时打一条，用来确认「加号检测」真的跑了
            # （以前只有空槽才打日志，没日志时根本分不清是「没空槽」还是「检测没跑」）
            if self.slots_checked_page != page:
                self.slots_checked_page = page
                self.log_info(f"{page}：已检查加号槽位，没有空位")
            return "ok"

        pos = ", ".join(f"({s['cx']:.2f},{s['cy']:.2f})" for s in slots)
        self.log_warning(f"{page}：发现 {len(slots)} 个空槽（还没选）@ {pos}")
        self._shot(frame, f"empty_slots_{page}")

        # 自动补空槽：两个开关，默认都不开（玩家的原话是「有空槽就停下弹窗，不许代选」）。
        #   auto_fill_first  = 三页通用（老开关）
        #   auto_fill_equip  = 只对「器材选择」页（2026-11-24 新增）
        #     器材是训练项页中场那 1~3 张支援卡，空一个槽 = 白扔一份加成（彩光 1.5 / 金光 1.0），
        #     也是评分卡在 8000+ 上不去 9000 的原因之一。要冲分就把这个开关打开。
        auto_ok = bool(cfg.get("auto_fill_first", False)) or (
            page == "器材选择" and bool(cfg.get("auto_fill_equip", False)))
        if auto_ok and self.slots_autofill < int(cfg.get("max_auto_fill") or 1):
            auto = self._find(items, ["自动选择", "自动填充"], exact=True)
            if auto:
                self.slots_autofill += 1
                self.log_info(f"{page}：还有空槽，先点「自动选择」补满（第 {self.slots_autofill} 次）")
                self._click_item(auto, "[自动选择-补空槽]")
                self.sleep(1.6)
                return "wait"  # 下一帧重新判断

        if cfg.get("on_empty", "暂停提示") == "暂停提示":
            self._shot(frame, f"pause_empty_{page}")
            hint = ("\n\n（想让脚本自己补满器材槽：strategy.yaml → pick_slots.auto_fill_equip: true）"
                    if page == "器材选择" else "")
            self._alert_popup(
                "篮球少女：编队有空位，已暂停",
                f"「{page}」还有 {len(slots)} 个空位（带黄色「+」的格子）没选。\n\n"
                f"脚本不会替你自动选择，已停在这里等你配好队伍。\n"
                f"配好后重新运行即可继续。\n\n"
                f"截图：screenshots/auto/pause_empty_{page}_*.png" + hint)
            self.log_error(f"{page} 还有 {len(slots)} 个空槽没选 —— 按你的要求不自动补，"
                           f"已暂停并在桌面弹出提示", notify=True)
            return "pause"
        self.log_warning(f"{page} 有空槽，但配置是继续，按原规则点下一步")
        return "ok"

    def _alert_popup(self, title, msg):
        """弹一个置顶的 Windows 提示框（后台线程，不阻塞脚本）。

        玩家要求「停止并且弹出提示」—— 光写日志看不见，脚本停了他也不知道为什么。
        用 daemon 线程弹 MessageBox：主线程照常走暂停逻辑，弹窗一直挂在那儿等人点。
        想关掉桌面弹窗，配置 alerts.popup: false。
        """
        cfg = self._tuning().get("alerts") or {}
        if cfg.get("popup", True) is False:
            return
        msg = str(msg)
        title = str(title)
        try:
            import ctypes
            import threading

            def _run():
                try:
                    MB_OK = 0x0
                    MB_ICONWARNING = 0x30
                    MB_SETFOREGROUND = 0x10000
                    MB_TOPMOST = 0x40000
                    ctypes.windll.user32.MessageBoxW(
                        0, msg, title,
                        MB_OK | MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST)
                except Exception:
                    pass

            threading.Thread(target=_run, daemon=True).start()
            self.log_info(f"已弹出桌面提示窗：{title}")
        except Exception as e:
            self.log_warning(f"桌面弹窗失败（{e}），请看日志")

    # ---------- 页面识别 ----------

    def _train_fail_event(self, items, frame):
        """训练失败剧情页（2026-12-24 大更新新页：「阻止她 / 随她去」）。

        玩家明确：出现「阻止她」就代表前一轮训练失败；但它只是提示事件，
        剧情照常按「竖排最上」自动选（旧规则，即「阻止她」）继续训练，
        不停机等人工。本函数只用于在判页/选完后打一条告警日志。

        判据：屏上出现「阻止」或「随她」短词 + 至少两个居中短文本 + 无行动/推进按钮。
        """
        if frame is None or not items:
            return False
        h, w = frame.shape[:2]
        ts = [(it.get("t") or "").strip() for it in items]
        joined = " ".join(ts)
        if any(k in joined for k in ("训练", "商店", "比赛", "出行", "决定", "跳过",
                                     "下一步", "确定", "继续", "购买")):
            return False
        hit = sum(1 for t in ts if ("阻止" in t or "随她" in t or "随她去" in t))
        if hit == 0:
            return False
        centre = [it for it in items
                  if abs(it["cx"] - w / 2) < 0.12 * w
                  and 0.20 < it["cy"] / h < 0.85
                  and 2 <= len((it.get("t") or "").strip()) <= 8
                  and re.search(r"[\u4e00-\u9fff]", it.get("t") or "")]
        return len(centre) >= 2

    def _story_pills(self, items, frame):
        """无「跳过」的纯剧情二选一胶囊（2026-12-24 大更新新页：「阻止她 / 随她去」）。

        这页只有顶栏 + 角色立绘 + 屏幕中央竖排两个白底圆角胶囊（粉/绿描边），
        没有标题、没有收益说明、没有「跳过」，也没有每日页的行动按钮。
        玩家 2026-12-24 明确：出现「阻止她」只是前一轮训练失败的提示，
        剧情照常自动选（旧规则：无收益选项按竖排最上，即「阻止她」），
        不能因此停机等人工。

        判据从严，避免误伤每日页/商店/结果页：
          · 无行动按钮词、无跳过/继续/决定等推进词
          · 2~3 个居中竖排的中文短文本（宽 0.25~0.75w、高 0.05~0.12h）
          · 宽度接近、x 中心都在中线附近、y 间距均匀
          · 胶囊底色偏白（高亮低饱和）
        """
        if frame is None or not items:
            return []
        h, w = frame.shape[:2]
        joined = " ".join(it["t"] for it in items)
        # 2026-12-25 实跑：选项文字本身可能带「训练/休息/出行」字样（如「安慰她 / 照常训练」
        # 「阻止她 / 随她去」），旧版按子串一律拒绝 → 这类二选一页被判未知页，通用推进器
        # 去点角落的数字。改成用「右下角真有行动按钮」把每日页排掉，而不是禁选项里的词。
        if any(k in joined for k in ("跳过", "决定", "下一步", "确定", "确认", "继续",
                                     "购买", "注册球员", "无法开始")):
            return []
        if self._action_btn(items, frame):
            return []
        if not re.search(r"第\s*\d+\s*周", joined):
            return []
        out = []
        for it in items:
            t = (it["t"] or "").strip()
            if not (2 <= len(t) <= 12) or not re.search(r"[\u4e00-\u9fff]", t):
                continue
            if re.match(r"^[\x00-\x7F]+$", t):
                continue
            if not (0.20 < it["cy"] / h < 0.85):
                continue
            if abs(it["cx"] - w / 2) > w * 0.08:
                continue
            bw = it["b"].width
            bh = it["b"].height
            # 注意：OCR 框只包住「文字」而非整颗胶囊（实拍「阻止她」文字框 136×52，
            # 胶囊本身 864×78），所以这里按文字框尺寸卡，胶囊底色另用视觉采样判。
            if not (0.04 * w <= bw <= 0.30 * w and 0.03 * h <= bh <= 0.10 * h):
                continue
            # 胶囊底色：偏离文字中心到胶囊左右空白区采样（中心是黑字，不能采）。
            # 半透明胶囊会透出背景（床/窗/立绘），单侧采样可能撞上深色背景 → 两侧都采，
            # 任一侧够亮够淡就算过。
            lit = False
            try:
                for dx in (0.20 * w, -0.20 * w, 0.15 * w, -0.15 * w):
                    sx = int(it["cx"] + dx)
                    sy = int(it["cy"])
                    if not (0 <= sx < w):
                        continue
                    px = frame[max(0, sy - 8):sy + 8, max(0, sx - 10):sx + 10]
                    if px.size == 0:
                        continue
                    hsv = cv2.cvtColor(px, cv2.COLOR_BGR2HSV)
                    if float(hsv[:, :, 1].mean()) <= 95 and float(hsv[:, :, 2].mean()) >= 160:
                        lit = True
                        break
            except Exception:
                lit = True
            if not lit:
                continue
            out.append(it)
        if not (2 <= len(out) <= 4):
            return []
        widths = [x["b"].width for x in out]
        if max(widths) > min(widths) * 2.0:
            return []
        out.sort(key=lambda x: x["cy"])
        gaps = [out[i + 1]["cy"] - out[i]["cy"] for i in range(len(out) - 1)]
        if any(not (0.05 * h <= g <= 0.30 * h) for g in gaps):
            return []
        return out

    def _pills(self, items, frame):
        """屏幕中间竖排的胶囊选项（集训事件送礼物这类）。

        实测（22:19）：希雅集训事件给三选一 --「DJKING音乐节票 / 清水家玻璃旋转餐厅 /
        就要小香肠」，三个白底圆角胶囊居中竖排，右上角「跳过」在这页点了没反应，
        必须选中一项才能继续。

        注意：这个判定很宽松、容易误伤，所以只在「剧情页连续点跳过 3 次没变化」时才用。
        2026-12-24：没有「跳过」的纯剧情二选一也走这里（见 `_story_pills`），
        按竖排最上自动选，继续训练不停机。
        """
        h, w = frame.shape[:2]
        if not any("跳过" in it["t"] for it in items):
            return self._story_pills(items, frame)
        if any(it["t"] in ("训练", "休息", "商店", "比赛", "出行") for it in items):
            return []
        out = []
        for it in items:
            if not (0.10 < it["cy"] / h < 0.88):
                continue
            if abs(it["cx"] - w / 2) > w * 0.10:
                continue
            if not (2 <= len(it["t"]) <= 16):
                continue
            if re.match(r"^[\d/\.\+%★]+$", it["t"]):
                continue
            # 2026-11-23 08:18：背景装饰字（画面上的「See you」水印）也居中，
            # 混进来当第 4 个选项，宽度比 372/108=3.44 直接把整组选项判废，
            # 于是三选一页永远点「跳过」、连续 15 步不动 —— 只留含中文的。
            if re.match(r"^[\x00-\x7F]+$", it["t"].strip()):
                continue
            out.append(it)
        if not (2 <= len(out) <= 4):
            return []
        widths = [x["b"].width for x in out]
        # 2026-11-23：宽度差原来卡在 2.0，把「模拟软件而已…(764px) / 不许她们乱来(320px)」
        # 这种一长一短的剧情二选一全排除了 —— 连续 15 步点「跳过」无效，整轮退出。
        # 剧情选项本来就是长短句，胶囊选项（集训事件）才宽度接近，所以放宽到 3.0。
        # 2026-12-05 实测再放宽到 5.0：集训事件「一整套测绘工具(305px) /
        # 带保暖功能的特攻服(400px) / 金钱(100px)」，比值 4.0 仍被 3.0 判废，
        # 于是连续 15 步点右上角「跳过」（这页点了没反应）整轮退出（截图
        # screenshots/auto/075645_stuck_147.png）。水印「See you」已由上面的
        # 纯英文过滤挡掉，不再靠宽度比，放宽不会把它收进来。
        if max(widths) > min(widths) * 5.0:
            return []
        out.sort(key=lambda x: x["cy"])
        return out

    def _right_card_count(self, frame):
        """右侧 2/3 区域里「带黄色等级牌的成员卡」数量 —— 纯图像，不看 OCR。

        选人页（选择队友 / 额外队友）特征是右侧竖排 4 张卡，每张卡顶部有
        一小块黄色「LV110」等级牌；训练项页右侧是训练项条目（不是卡 + 等级牌），
        训练结果页右侧基本空白。用这个把「选人页」和「属性面板/结果页」分开，
        补 OCR 只靠「额外队友」四字容易误判的短板（2026-11-23 14:20 实测）。

        返回 ≥2 说明像选人页。
        """
        if frame is None:
            return 0
        h, w = frame.shape[:2]
        x1, x2 = int(w * 0.70), int(w * 0.99)
        y1, y2 = int(h * 0.08), int(h * 0.70)
        sub = frame[y1:y2, x1:x2]
        if sub.size == 0:
            return 0
        try:
            import cv2
            hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
            m = cv2.inRange(hsv, np.array([18, 110, 170]), np.array([40, 255, 255]))
            m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 7), np.uint8))
            cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            # 等级牌：小而扁的黄块（宽 30~180、高 14~60），按 y 聚成不同行
            ys = []
            for c in cnts:
                bx, by, bw, bh = cv2.boundingRect(c)
                if not (20 <= bw <= 200 and 10 <= bh <= 70):
                    continue
                if cv2.contourArea(c) < bw * bh * 0.45:
                    continue
                ys.append(by)
            # 不同 y（相隔 > 40px）算不同卡
            ys.sort()
            rows = 0
            last = -999
            for y in ys:
                if y - last > 40:
                    rows += 1
                    last = y
            return rows
        except Exception:
            return 0

    def _is_bonus_celebration(self, frame):
        """是否「球星卡/器材初始加成!!」「战胜XX学园」这类**初始加成庆祝过场**。

        2026-12-18 误暂停根因：这类过场右侧竖排一堆带 A/S 等级牌的卡 + 半透明
        人物立绘，被 12.2 的 `_right_card_count>=2` 兜底认成「选择队友」，找不到
        黄色「下一步」→ confirm_gray 累计 3 次 → 弹窗「配队没满，已暂停」。每轮
        新周目开头都会出现，所以连续两轮都卡在同一处。它其实是点一下就过的过场。

        硬指纹：**画面中上部有一条橙黄描边的大标题横幅**（白字 + 橙黄立体描边），
        真选人页那块区域是浅蓝/白背景，没有这种横幅。实测 1600x900 下：
          真选人页 y3%~17% x25%~75% 橙黄高饱和占比 ≈ 0.003；
          球星卡/器材初始加成过场 ≈ 0.16；战胜XX学园过场 ≈ 0.42。
        取 0.08 为阈值，稳稳分开（2026-12-18 用 17 张存档截图验证）。
        """
        if frame is None:
            return False
        try:
            h, w = frame.shape[:2]
            hsv = cv2.cvtColor(frame[int(h * 0.03):int(h * 0.17),
                                     int(w * 0.25):int(w * 0.75)], cv2.COLOR_BGR2HSV)
            m = cv2.inRange(hsv, np.array([5, 150, 150]), np.array([35, 255, 255]))
            return m.mean() / 255 >= 0.08
        except Exception:
            return False

    def _has_dialog_arrow(self, frame):
        """右下角白色倒三角▼ —— 剧情对话「点一下继续」的标记。

        实测 2026-11-23 15:23：对话页只有一句台词「喂！不要一言不发就跑掉啊！」，
        没有「跳过」按钮，OCR 读不到任何页面关键词 → 判未知停机；其实底部有
        白色小三角（1920x1080 下约 29x26px，在右下角 x>0.9w,y>0.88h），点一下就过。
        """
        if frame is None:
            return False
        h, w = frame.shape[:2]
        sub = frame[int(h * 0.88):h, int(w * 0.90):w]
        if sub.size == 0:
            return False
        try:
            gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
            m = cv2.inRange(gray, 232, 255)
            n, lab, stats, cen = cv2.connectedComponentsWithStats(m)
            for i in range(1, n):
                x, y, bw, bh, area = stats[i]
                # 白色小三角：宽高 15~45px、面积够、位置靠右下角
                if 15 <= bw <= 45 and 15 <= bh <= 45 and area >= 100:
                    return True
            return False
        except Exception:
            return False

    def _is_buy_popup(self, page, items):
        """局外体力不足 / 购买提示浮层（绝不点「购买」，直接取消）。

        2026-11-23 22:08 实跑踩坑：步行街扭蛋三选一里有张卡就叫「精力补充」，
        正文又全是「精力」，旧条件 `(购买|补充)+(体力|精力)` 把整个扭蛋选择页
        误判成弹窗 → 找不到「取消」就点左上角，连点 600+ 步空转。
        历史上这兜底只在「未知 / 每日页」的购买浮层上生效（12:08、15:29
        实跑，文字 6~9 段），所以：排除有独立处理分支的功能页，且必须真的
        出现「购买」二字，「补充」不再单独触发。
        """
        if page in ("专注恢复", "体力恢复", "扭蛋选择", "扭蛋机", "商店"):
            return False
        texts = [it["t"].strip() for it in items]
        joined = " ".join(texts)
        if "购买" not in joined or not ("体力" in joined or "精力" in joined):
            return False
        # 2026-11-24 修死循环：原来只看「购买 + 体力/精力」词共现。
        # 商店买精力药水后弹的「购买并使用 精力药水」浮层（8~9 段字、没有取消键）
        # 被判成体力不足弹窗 → 找不到「取消」就点左上角 → 连点 600+ 步空转。
        # 真弹窗一定带「取消/暂不/以后再说/关闭/放弃」之一；没有就不是弹窗，
        # 交给浮层表或通用推进器处理。
        if any(("购买并" in t) or ("并使用" in t) for t in texts):
            return False
        return any(t in ("取消", "暂不", "以后再说", "关闭", "放弃", "算了")
                   or ("取消" in t and len(t) <= 4) for t in texts)

    def _is_event_reply(self, items, frame):
        """8.2 事件二选一之后的「回应对话」页（2026-11-23 21:59 实跑）。

        点完黄卡片后画面只剩顶栏 + 对话框里一句台词，右下角是角色头像而不是
        白色▼，8.1 的箭头规则接不住 → 判未知页、按兜底 pause 直接收工。
        特征：第N周 + 中部一句 ≥10 字中文长句 + 无行动按钮/跳过/继续。
        要求长句，避免把「商店购买浮层」那种顶栏 + 几个短词的页面抢走。
        """
        if frame is None:
            return False
        joined = " ".join(it["t"] for it in items)
        if not re.search(r"第\s*\d+\s*周", joined):
            return False
        if self._action_btn(items, frame):
            return False
        if any(w in joined for w in ("跳过", "点击屏幕继续", "下一步", "确定")):
            return False
        h = frame.shape[0]
        body = [it for it in items if 0.20 < it["cy"] / h < 0.80]
        # 剧情对话页正文只有一两句台词；真每日页/训练项页中部还有一堆按钮、
        # 属性条、训练项标签，段数远多于此。离线扫 222 张验证过这个区分。
        if not (1 <= len(body) <= 2):
            return False
        return any(len(re.sub(r"[^\u4e00-\u9fff]", "", it["t"])) >= 10
                   for it in body)

    # ---------------- 页面判定：OCR 关键词 + 框架锚点 融合 ----------------

    def _log_quiet(self, msg, warn=False):
        """日志失败不影响流程（离线测试里 __new__ 出来的对象没有 logger）。"""
        try:
            (self.log_warning if warn else self.log_info)(msg)
        except Exception:
            pass

    def _anchor_meta(self):
        """读 assets/anchors.json（tools/build_anchors.py 生成）。

        结构：{"pages": {页面: {anchors: [锚点名], need: 命中几个算这页}},
               "anchors": {锚点名: {region: [rx,ry,rw,rh], proto: 原型文件}}}
        region 是匹配范围（相对坐标）—— 限制在小块区域里找，又快又不会满屏乱配。
        """
        if getattr(self, "_anchor_cache", None) is not None:
            return self._anchor_cache
        cfg = self._tuning().get("anchors") or {}
        self._anchor_enabled = bool(cfg.get("enabled", True))
        self._anchor_thr = float(cfg.get("threshold", 0.8))
        meta = {"pages": {}, "anchors": {}}
        if self._anchor_enabled:
            try:
                root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                path = cfg.get("file") or "assets/anchors.json"
                if not os.path.isabs(path):
                    path = os.path.join(root, path)
                with open(path, encoding="utf-8") as f:
                    meta = json.load(f) or meta
                self._log_quiet(f"[锚点] 载入 {len(meta.get('pages', {}))} 页 / "
                                f"{len(meta.get('anchors', {}))} 个锚点")
            except Exception as e:
                self._log_quiet(f"[锚点] 载入失败，本次只用 OCR 判页：{e}", warn=True)
        self._anchor_cache = meta
        return meta

    def _anchor_page(self, frame, only=None):
        """用框架的模板匹配认页 —— 全程不读文字。

        这是「不全靠 OCR」的落点：锚点是像素级裁片（按钮/标题的原始像素），
        OCR 读花、读漏、读到繁体都不影响；命中即认定这一页。

        only="训练项页" 时只匹配这一页的锚点（读数热路径用，省掉 8 页 × N 锚点的遍历）。
        """
        if frame is None:          # 没画面就没什么可匹配的（离线测试也走这条）
            return None
        meta = self._anchor_meta()
        if not getattr(self, "_anchor_enabled", False):
            return None
        pages = meta.get("pages") or {}
        if only:
            pages = {k: v for k, v in pages.items() if k == only}
        anchors = meta.get("anchors") or {}
        thr = getattr(self, "_anchor_thr", 0.8)
        for page, d in pages.items():
            hit = 0
            for name in d.get("anchors", []):
                r = (anchors.get(name) or {}).get("region") or [0.0, 0.0, 1.0, 1.0]
                try:
                    boxes = self.find_feature(name, threshold=thr, x=r[0], y=r[1],
                                              width=r[2], height=r[3], frame=frame)
                except Exception as e:
                    # 别再静默吞异常：2026-11-24 实跑就是这里把
                    # 「assets/templates 里有不合规文件名 → 框架每次抛
                    # TemplateFormatError」藏了 3 分钟，锚点 0 命中还以为匹配不准。
                    # 同一类错误只报一次，避免刷屏。
                    boxes = []
                    if getattr(self, "_anchor_err_type", None) != type(e).__name__:
                        self._anchor_err_type = type(e).__name__
                        self._log_quiet(f"[锚点] {name} 匹配异常（本类错误只报一次）："
                                        f"{type(e).__name__}: {e}", warn=True)
                if boxes:
                    hit += 1
                    self._anchor_hits[name] = self._anchor_hits.get(name, 0) + 1
            if hit >= int(d.get("need") or 1):
                return page
        return None

    def _anchor_find(self, page, frame, names=None):
        """在指定页的锚点里找一个命中的框，返回 (锚点名, Box) —— 用来定位按钮。

        和 `_anchor_page` 的分工：
          · `_anchor_page` 只回答「这是不是这页」（认页）；
          · 这里要**具体位置**（点哪儿）。
        训练项页的「决定」按钮按训练项换版式（4 套锚点，位置差近 200px），
        OCR 读不到时用它比经验坐标可靠得多 —— 这是「能用框架就用框架」的落点。
        """
        if frame is None:
            return None, None
        meta = self._anchor_meta()
        if not getattr(self, "_anchor_enabled", False):
            return None, None
        d = (meta.get("pages") or {}).get(page) or {}
        anchors = meta.get("anchors") or {}
        thr = getattr(self, "_anchor_thr", 0.8)
        for name in (names or d.get("anchors") or []):
            r = (anchors.get(name) or {}).get("region") or [0.0, 0.0, 1.0, 1.0]
            try:
                boxes = self.find_feature(name, threshold=thr, x=r[0], y=r[1],
                                          width=r[2], height=r[3], frame=frame)
            except Exception:
                boxes = []
            if boxes:
                return name, boxes[0]
        return None, None

    def _vis_bump(self, key):
        """视觉层计数（摘要里用）：命中 / 补位（OCR 未知时接管）/ 冲突改判 / 硬否决。"""
        st = getattr(self, "_vis_stats", None)
        if st is None:
            self._vis_stats = st = {"hit": 0, "fill": 0, "conflict": 0, "veto": 0}
        st[key] = st.get(key, 0) + 1

    def _transition_veto(self, prev, page):
        """马尔可夫硬约束：上一步是 A 时判成 B，直接否决成「未知」。

        2026-11-24 玩家追问「不是说做了马尔可夫链吗」，查下来的真相是：
        只实现了 _check_transition 的**警告**，从不否决，等于没生效。
        这里才是真正的约束 —— 训练项页不可能一步跳到大厅/商店，
        局内也不可能冒出局外弹窗，判出来就直接否决，交给锚点/推进器重判。
        """
        if not prev or not page or page in ("未知",) or prev in ("未知",) or page == prev:
            return False
        return page in (PAGE_FORBIDDEN.get(prev) or ())

    def _classify(self, items, frame=None):
        """最终页面判定 = OCR 关键词 + 框架锚点，再套一层转移硬约束。

        三层（2026-11-24 重构，玩家：别再一个一个打补丁）：
          1) _classify_ocr —— 原来那套关键词规则，保留不动，负责「说出这是什么页」
          2) 框架锚点     —— FeatureSet 模板匹配（assets/anchors.json），像素级认页
          3) 转移硬约束   —— 上一步到这一步不可能出现的页，直接否决成未知
        """
        ocr_page = self._classify_ocr(items, frame)
        prev = getattr(self, "_last_page_hint", None)

        if self._transition_veto(prev, ocr_page):
            self.log_warning(f"[硬约束] {prev} → {ocr_page} 不可能出现，判定作废")
            self._vis_bump("veto")
            ocr_page = "未知"

        anchor_page = self._anchor_page(frame) if frame is not None else None
        if anchor_page and self._transition_veto(prev, anchor_page):
            self.log_info(f"[硬约束] 锚点认出 {anchor_page}，但从 {prev} 过来不可能，忽略")
            anchor_page = None

        if anchor_page:
            self._vis_bump("hit")
        why = ""
        if anchor_page and ocr_page == "未知":
            page = anchor_page
            self._vis_bump("fill")
            why = f"OCR 没认出来，锚点认出「{anchor_page}」"
        elif anchor_page and ocr_page and anchor_page != ocr_page:
            # 锚点是像素证据、关键词只是共现，冲突时信锚点
            page = anchor_page
            self._vis_bump("conflict")
            why = f"OCR 说「{ocr_page}」，锚点认出「{anchor_page}」→ 采用锚点"
        else:
            page = ocr_page or anchor_page or "未知"

        if why:
            key = (prev, page, ocr_page)
            if getattr(self, "_classify_why_key", None) != key:
                self._classify_why_key = key
                self.log_info(f"[判页] {why}")
        else:
            self._classify_why_key = None
        return page

    def _classify_ocr(self, items, frame=None):
        """判定当前页面。顺序 = 优先级，别随意调换。"""
        texts = [it["t"] for it in items]
        joined = " ".join(texts)
        has = lambda *ws: any(w in joined for w in ws)
        exact = lambda *ws: any(t in ws for t in texts)

        # 0. 局外体力不足弹窗「专注恢复」会盖在任何页面上，必须最先拦
        #    （2026-11-23 05:37：专注 9/150 点训练，弹出这个窗，脚本把它当成
        #     「器材选择」页找不到黄按钮，空转 15 步停下）
        #    注意：这里的「专注」是**局外体力**（上限 150），跟局内精力(130) 不是一回事。
        if has("专注恢复", "当前专注", "下次恢复"):
            return "专注恢复"
        # 1. 游戏内公告页（点错活动图标/进大厅自动弹）：必须先退出去，
        #    否则会一直被当成「未知页」，点中间推进 11 次后停机（08:12 实测）。
        if has("停服更新公告", "防沉迷系统公告", "公平运营公告", "内测返利说明") \
                or ("公告" in joined and "置顶" in joined):
            return "公告页"
        # 1.05 训练确认弹窗：上一次训练非正常退出，这里会出现「继续训练」，
        #      点它就能恢复中断，而不是重新开一轮。
        if "训练确认" in joined or "继续训练" in joined:
            return "训练确认"
        # 1.1 小游戏：没有主按钮，必须最先拦下来
        if has("拼图碎片", "收回碎片", "点击旋转拼图碎片"):
            return "小游戏"
        # 1.1 炒股小游戏（剧情支线，主线跑流程时就会撞上）
        #     它跟拼图不同 —— 没有「放弃」，必须玩到结束才放人，
        #     所以不能落到上面的「小游戏」分支（那个分支专门找放弃/ESC 退出）。
        #     关键词取「炒股」「买入+卖出+持仓」这种只有这一页才同时出现的组合。
        if "炒股" in joined or "请选择你要投资的股票" in joined \
                or "股票走势" in joined or has("涨跌幅", "最新价") \
                or (has("稳健型", "激进型", "平衡型") and has("确定", "放弃")):
            return "炒股小游戏"
        # 1.5 公园子页：底部也挂着六项训练项面板（投射/弹跳/…），
        #     不先拦就会在下面被「右侧竖排训练项 ≥4」认成训练项页 →
        #     于是对着公园页猛点「决定」坐标，卡死 15 步（2026-11-23 06:11 实测）。
        if "在公园干点什么好呢" in joined:
            return "公园子页"
        # 2026-12-25 实跑（第2周周日）：湖边步道子页标题「在湖边步道干点什么好呢?」+ 三张地点卡
        # （后山鹿道/雾湖泛舟/雪见便当）。OCR 偶尔只认出 1 个地点名 → 9.0 的「地点名 ≥2」
        # 落空，页面落到 7.6 被判成「行程结果」→ 点屏幕中间没反应、停在子页上不动。
        # 标题里的「干点什么好呢」是这类地点子页的独占指纹，比数地点名可靠。
        if "干点什么好呢" in joined:
            return "出行"
        # 1.55 确认编队页（2026-11-23 10:37 实测）
        #      打开训练后先弹这一页：左侧「训练队伍」五人、右侧「训练笔记 / 器材」，
        #      底部「将消耗 89/30 开始训练，确定要继续吗？」+ 黄色大按钮「开始训练」。
        #      之前没有这条规则，每次都卡在这儿得人工点（玩家：我配好了，你直接点开始训练）。
        if "确认编队" in joined or ("开始训练" in joined and "将消耗" in joined)                 or ("训练队伍" in joined and "开始训练" in joined):
            return "确认编队"
        # 1.6 剧情提议「加练」对话（2026-11-23 10:28 实测）
        #     画面是训练馆 + 一段正文 + 两个黄按钮「稍等一下 / 那就开始吧」，
        #     底部还挂着队伍属性面板（投射/弹跳/… 六项），于是被下面
        #     「右侧训练项 ≥4」当成训练项页 → 对着不存在的训练项条目猛点，
        #     读数 0/5 帧、整轮作废。必须在训练项页之前拦下来。
        if ("那就开始吧" in joined and "稍等一下" in joined) or "提议再" in joined                 or ("加练" in joined and ("那就开始吧" in joined or "稍等一下" in joined)):
            return "训练提议"
        # 2. 比赛整条链
        # 2026-12-25 实跑（第7周 周日 决赛）：赛前「跳过比赛」不可用 → 被推进到战斗画面。
        #   OCR 只有两队名/比分/倒计时(mm:ss)/球员名/技能词（「指导」「力竭」「二分」…），
        #   没有任何按钮文字 → 以前判「未知」，通用推进器乱点 15 步停机。
        #   正常比赛日不会进这里（赛前准备就跳过了）；只在跳不过去时出现。
        _live_words = sum(1 for w in ("指导", "力竭", "二分", "三分", "罚球", "抢断", "盖帽",
                                      "助攻", "得分高手", "助攻精英", "瞬步潜行", "快攻", "篮板")
                          if has(w))
        if (re.search(r"\d{1,2}\s*[:：]\s*\d{2}", joined) or _live_words >= 2) \
                and not has("失败", "胜利", "MVP", "好的", "跳过", "下一步", "确定",
                            "放弃", "评分", "总评", "赛前准备") \
                and not self._action_btn(items, frame):
            return "比赛中"
        if has("赛前准备", "跳过比赛", "前往比赛"):
            return "赛前准备"
        # 2.1 加时赛（第 7 周赢了之后追加的那三场）的赛前宣传页：只有
        #     「EXTRA MISSION · VS XX学园」+「1天战胜XX」这类标题，没有任何按钮文字，
        #     以前判成未知页，靠兜底连点中间 2~3 步才过去。
        # 2026-12-24 15:31 实跑（第7周周三 每日页 顶栏活动横幅「战胜雪山选拔队」+「VS雪山」）：
        #   被这条按「VS + 战胜」抢成赛前准备 → 去点屏幕中央，真正的行动按钮理都不理。
        #   真正的 EXTRA MISSION 宣传页没有任何行动按钮；每日页右下角一定有
        #   「训练/休息/出行/比赛/迎战」之一。有行动按钮就不算赛前准备。
        _h = frame.shape[0] if frame is not None else 900
        _w = frame.shape[1] if frame is not None else 1600
        _act = any(it["t"] in ("训练", "休息", "出行", "比赛", "迎战")
                   and it["cx"] > _w * 0.60 and it["cy"] > _h * 0.45 for it in items)
        if "EXTRA MISSION" in joined or (not _act and "VS" in joined
                                        and has("战胜", "全国", "学园", "公学")):
            return "赛前准备"
        if exact("MVP") or "MVP" in joined:
            return "比赛MVP"
        if has("目标达成", "日标达成"):
            return "目标达成"
        if exact("结算") or "结算" in joined and has("胜利", "获得"):
            return "结算"
        # 3.5 训练收尾 / 注册球员详情页（「注册球员」这四个字最独特，优先级要高于「行为卡」标签）
        # 注意：必须 exact —— 事件对话正文里常出现「训练结束后，…」这种句子，
        # 用子串匹配会把事件页认成训练结束页（23:10 卡过一次）。
        if has("注册球员", "记录笔记") or exact("训练结束"):
            return "训练结束"
        # 4. 得分行为卡（含选卡后的能力详情页）
        if has("得分行为卡", "行为卡", "请选择1个技能", "看破概率提升", "看破擅长", "无惧重围"):
            return "行为卡"
        # 4. 一段训练收尾
        if "训练评分" in joined:
            return "训练评分"
        # 2026-12-25 15:04/15:29 实跑（第2、3轮结算）：
        #   「恭喜获得」页正中正好是奖励条目（冰岚结晶 1250pt）→ 点正中弹「道具详情」；
        #   「获得奖励」弹层（顶部箱子+标题，中间 2 个奖励图标 20/380，底部「点击任意区域关闭」，
        #   背后是「恭喜获得」页；玩家：这是训练结算的限时活动页）点奖励图标也会弹「道具详情」，
        #   关掉后弹层还在 → 再点图标 → 死循环 60+ 步。
        #   两者都写着「点击任意区域关闭」：识别到就点角落（左下 0.06,0.88），绝不点中间/图标。
        if "道具详情" in joined and has("点击任意区域", "关闭"):
            return "道具详情"
        if "获得奖励" in joined and has("点击任意区域", "下一奖励", "剩余", "关闭"):
            return "获得奖励"
        if "点击任意区域关闭" in joined:
            return "获得奖励"
        if "恭喜获得" in joined:
            return "恭喜获得"
        # 5. 训练中的功能页
        #    注意：「契合度」同时出现在「笔记选择」(开训前选笔记) 和「笔记学习」(训练中) 两页，
        #    不能见「契合度」就判笔记学习 —— 那会把开训前的选笔记页判错，走去找「学习」按钮，
        #    结果卡在选人三连之外（2026-11-23 真实截图 OCR 测出）。先让选笔记页的独占词过关。
        if has("选择笔记", "选择队友", "选择器材"):
            if "选择队友" in joined:
                return "选择队友"
            if "选择器材" in joined:
                return "器材选择"
            return "笔记选择"
        if "契合度" in joined:
            return "笔记学习"
        if "请选择1个扭蛋" in joined:
            return "扭蛋选择"
        # 2026-12-25 15:01/15:05 实拍（步行街雪原版扭蛋三选一，W6D6 150117_NOTE_EGG.png）：
        #   顶部横幅「带来额外的扭蛋收益」**是升级结算给的奖励名，不是页面标题** ——
        #   奖励/结算提示里也可能出现这句，不能拿它当扭蛋页标志（玩家 15:17 纠正）。
        #   按页内结构认：3 张属性选项卡（y≈0.39h，标题带「增加/专注/提升」）+ 3 个价格
        #   （y≈0.66h 纯数字 60/60/100）+ 底部「确定」+ 左下「能力详情」。
        #   以前没认出来时落到「行程结果」→ 对「确定」连点 15 步不动停机。
        _egg_cards = sum(1 for it in items
                         if 0.28 * _h < it["cy"] < 0.50 * _h
                         and any(w in it["t"] for w in ("增加", "专注", "提升")))
        _egg_prices = sum(1 for it in items
                          if 0.58 * _h < it["cy"] < 0.75 * _h
                          and re.fullmatch(r"\d{1,4}", it["t"]))
        if (exact("确定") and has("能力详情") and _egg_cards >= 2 and _egg_prices >= 2
                and not has("奖励", "技能", "看破", "无惧重围", "行为卡")):
            return "扭蛋选择"
        # 「带来额外的小游戏收益」同样是奖励横幅名，不能单独当标志；
        # 「自动训练」只看 3 张带「自动」的卡 + 确定 + 奖励。
        if joined.count("自动") >= 2 and exact("确定") and has("奖励"):
            return "自动训练"
        if has("超级扭蛋机", "转动扭蛋"):
            return "扭蛋机"
        if "上新时间" in joined:
            return "商店"
        # 5.9 开训前的选人三连已统一提到第 5 条之前（契合度冲突）；此处只留确认编队。
        if "确认编队" in joined or "活动加成总计" in joined:
            return "确认编队"
        if "开始训练" in joined:
            return "开始训练确认"
        # 6. 训练结果（有独特词，先判；否则会被下面的「训练项页」按训练项名抢走）
        if has("属性提升了", "精力降低", "触发训练后事件", "器材+", "新境界"):
            return "训练结果"
        # 6.9 独占词快车道：这些页面底部也挂着六项训练项（投射/弹跳/…），
        #     若掉到下面 7.2「右侧训练项 ≥4」就会被误判成训练项页，对着不存在的
        #     训练项条目猛点空转。它们的标题词是唯一的，必须先拦。
        #     素材来自 logs/ok-script.log 真实「未知页面」记录（1104 次里的大头）。
        if has("本周总结", "球队评分"):
            return "本周总结"
        # 2026-12-24 15:17 实跑：周结算后的「白神的训练计划」下周行程预告页（表格式，
        # 列头 星期一…星期日，格子里写着雪见便当/防守训练…）。表里「雪见便当」出现
        # ≥2 次 → 被下面的出行页规则（地点名 ≥2）抢走，当成出行页对着预告表格里的文字
        # 乱点。它其实是无交互的过场，点屏幕中央推进即可。
        if "的训练计划" in joined and has("星期一", "星期二", "星期三"):
            return "训练计划预览"
        if "点击屏幕继续" in joined:
            return "点击继续"
        # 6.95 训练事件 / 球星卡事件（2026-12-25 实跑）：
        #   左上角粉牌「训练事件 + 标题」，有两种长相：
        #     ① 真带选项的（底部黄卡片 / 居中胶囊 / 图形卡框 ≥2 个）→ 按「选项」走 _do_choice；
        #     ② 只是过场动画（「严冬的邀请函」满屏 +17 属性标记、底部一条 ▼；
        #        「演绎时间到」纯场景图）——没有选项，点一下/等它播完就过。
        #   旧规则一律判「选项」→ _rank_options 把「+16」之流当选项点，或 _do_pick_by_boxes
        #   把黄色六边形属性标当卡框乱点。这里先看有没有真的选项，没有就归过场页。
        if "训练事件" in joined and not exact("跳过"):
            has_opts = frame is not None and (
                len(self._pills(items, frame)) >= 2
                or len(self._event_cards(frame, items) or []) >= 2
                or len(self._find_card_boxes(frame) or []) >= 2)
            return "选项" if has_opts else "训练事件过场"
        # 属性成长面板：is_attr_panel 命中就判训练结果，不再要求 ≥3 个属性词 ——
        # 实测有整页只剩「倍率加成 心·技·体 へ」这种（OCR 把属性行全吞了），
        # 严格计数会掉到未知页连点中间。它是点一下就过的非交互页，判训练结果最安全。
        # 【关键排除】开训前的「额外队友/选择队友」选人页顶部也写着「额外队友」，
        # 而「额外队友」正是 is_attr_panel 的词表之一 —— 不排除就会把它判成训练结果，
        # 结果页分支找不到「点击屏幕继续」只能点屏幕中央，15 步卡死（14:20 实测）。
        # 选人页有「筛选」开关或右侧 ≥2 张等级牌卡，属性面板两者都没有。
        pick_page = (("筛选" in joined and has("下一步", "编队", "玩家阵容", "额外队友"))
                     or (frame is not None and self._right_card_count(frame) >= 2
                         and has("下一步", "编队", "额外队友")))
        if is_attr_panel(joined) and not pick_page:
            return "训练结果"
        # 7. 训练项页：**右侧竖排**训练项条目 ≥4 个才算。
        #    不能依赖「决定」二字 —— 它是黄底白字，OCR 时有时无。
        #    也不能只看「屏幕上出现 ≥4 个训练项名」—— 公园/出行页底部挂着一整块
        #    队伍属性面板（投射 B 447/1784 …），会把它误判成训练项页，
        #    然后对着公园页猛点「决定」坐标空转到卡死（2026-11-23 06:11 实测）。
        w = frame.shape[1] if frame is not None else 1920
        right_skills = {it["t"].replace(" ", "") for it in items
                        if it["cx"] > w * 0.72 and it["t"].replace(" ", "") in self.SKILLS}
        if len(right_skills) >= 4 or (exact("决定") and has("失败率")):
            return "训练项页"
        # 7.35 开训动画（只有「训练开始」一行字）
        if "训练开始" in joined:
            return "训练结果"
        # 7.3 开训前的「额外队友 / 选择队友」选人页：右侧 4 张队友卡 + 底部六属性，
        #     顶部也写着「额外队友」，会被下面 7.4 的 is_attr_panel 当成训练后属性面板
        #     误判成「训练结果」→ 结果页分支只找「点击屏幕继续」，找不到就点屏幕中央
        #     空白，15 步后卡死（2026-11-23 14:20 实测一步没动就停）。
        #     独特区别：这页右上角有「筛选」开关，训练后的属性面板没有。
        pick_visual = frame is not None and self._right_card_count(frame) >= 2
        if (("筛选" in joined and has("下一步", "编队", "玩家阵容"))
                or (pick_visual and has("下一步", "编队", "额外队友"))):
            return "选择队友"
        # 7.4 训练后的属性成长面板（心·技·体 + 六个属性条 + 倍率加成）
        #     它不是可交互页，点一下/下一步就过；判成「未知」会走兜底连点中间，
        #     一轮下来能占十几步（实测未知页 23% 里一大半是它）。
        if is_attr_panel(joined) and sum(1 for w in ATTR_WORDS if w in joined) >= 3:
            return "训练结果"
        # 7.4b 训练类过场动画（2026-11-23 15:25 / 15:27 实跑）通用识别：
        #     开训动画（球场+底部属性条）、训练后成长动画（+13/+6 飘字、S 1011/+26）
        #     都读不到「心·技·体」，但都有**多个属性名 + 没有任何可点按钮**，
        #     而且游戏自己会播完。与其逐帧补关键词，用这个结构特征一次覆盖。
        #     排除所有主按钮词：每日页(训练/商店)、选人页(筛选/下一步)、
        #     经理增益(确定)、剧情(跳过/继续) —— 它们属性名再多也不会误判。
        if (sum(1 for w in ATTR_WORDS if w in joined) >= 3
                and not any(b in joined for b in (
                    "跳过", "决定", "下一步", "确定", "确认", "训练", "比赛",
                    "商店", "筛选", "自动选择", "选择", "继续", "休息", "出行",
                    "前往", "野餐", "精力+"))):
            return "训练结果"
        # 7.4c 训练结果计数动画的残缺帧（2026-11-24 08:49 实跑第2周）：底栏属性条
        #     只被 OCR 读到两项「投射 B 475」「运控 S 1,194」，凑不够 7.4b 的 ≥3 项，
        #     于是判未知页 → pause 收工（本轮到这就断了）。结构特征很硬：
        #     **属性名 + 单字母等级 + 3~4 位大数字（可带千分位）+ 屏幕上没有任何操作按钮**。
        #     训练项页底部也有同款属性条，但它一定有「决定」按钮 → 被下面的排除表挡住。
        if (sum(1 for w in ATTR_WORDS if w in joined) >= 2
                and re.search(r"(?<![A-Za-z])[SABCD][+]?(?![A-Za-z])", joined)
                and re.search(r"\d{1,3}(?:,\d{3})+|\d{3,4}", joined)
                and not any(b in joined for b in (
                    "跳过", "决定", "下一步", "确定", "确认", "训练", "比赛",
                    "商店", "筛选", "自动选择", "选择", "继续", "休息", "出行",
                    "前往", "野餐", "精力+"))):
            return "训练结果"
        # 7.5 出行/工资之类的结果屏：成功！+ 获得 + 下一步（顶栏也有第N周，会误判成每日页）
        if has("成功！", "成功!") and has("获得", "工资") and exact("下一步"):
            return "行程结果"
        # 7.6 出行结果剧情页（2026-11-23 15:21 实跑）：顶栏第N周 + 属性涨幅飘字
        #     「弹跳+20，防守+20」+ 剧情立绘，底部▼/点继续推进，没有行动按钮。
        #     周切换瞬间「星期-」还没刷新，OCR 读残就落到未知页停了。用「属性+数字」
        #     这种通用模式匹配，不写死具体数值/地点名。要求无行动按钮，避免抢每日页。
        # 7.6b 事件二选一（2026-11-23 16:06 实跑「记者突击采访：老实回答/黑红也是红」）：
        #     每个选项下方各挂一条收益说明「体能+10」「50%概率体能+40」，位于画面下部
        #     (cy>0.78h) 且横向分开。这两条也含「属性+数字」，会被 7.6 抢成行程结果
        #     → 找不到继续按钮、点中间空转 15 步。所以先于 7.6 判成选项页。
        #     出行结果页的涨幅在正文区(cy≈0.5h)，不会命中，区分可靠。
        # 21:34 补充：收益也可能是资源词（「算了，先放过她 精力+30」/
        #     「让她挑战一下极限 体能+30」），OCR 还会带个爱心前缀读成「❤体能+30」。
        #     用 GAIN_WORDS 覆盖属性 + 资源，正则用 search 天然容忍前缀符号。
        if frame is not None:
            gain_items = [it for it in items
                          if it["cy"] > 0.78 * frame.shape[0]
                          and re.search(r"(?:%s)\s*[+＋]\s*\d+|\d+%%\s*概率.*(?:%s)\s*[+＋]\s*\d+"
                                        % ("|".join(GAIN_WORDS), "|".join(GAIN_WORDS)), it["t"])]
            if len(gain_items) >= 2:
                return "选项"
        gain = re.search(r"(?:%s)\s*[+＋-]\s*\d+" % "|".join(ATTR_WORDS), joined)
        if (gain and re.search(r"第\s*\d+\s*周", joined)
                and not self._action_btn(items, frame)):
            return "行程结果"
        # 7.85 新地图出行页（林中小屋/湖边步道/渔港食堂/商业街）：四张地点卡下面的
        #      「属性+ / 精力+ / 零用钱+ / 随机增益+」会被 7.9 的 _pills 当成胶囊选项 →
        #      判「选项」→ 挑属性+的「林中小屋」→ 弹自动训练花金币；金币不够就在
        #      「选项 ↔ 自动训练」之间死循环（2026-12-25 实跑 第6周 星期日 14:18）。
        #      地点名 ≥2 就先认出行页，必须排在 7.9 之前。
        _trip_only = ("林中小屋", "湖边步道", "渔港食堂", "商业街",
                      "后山鹿道", "雾湖泛舟", "雪见便当")
        if len([it for it in items if it["t"] in _trip_only]) >= 2:
            return "出行"
        # 7.9 居中竖排胶囊选项（集训事件三选一这类）：先认出来再选，
        #     不必先白白点 3 次「跳过」等 same_count 攒够（每次约 5 秒）。
        # 2026-12-24：无「跳过」的「阻止她/随她去」训练失败提示页也走这里，
        #     记录一条告警但照常按竖排最上自动选，继续训练不停机。
        if frame is not None and len(self._pills(items, frame)) >= 2:
            if self._train_fail_event(items, frame):
                self.log_warning("识别到训练失败剧情页（阻止她/随她去）→ 前一轮训练失败；"
                                 "按竖排最上自动选，继续训练")
            return "选项"
        # 9.0 新地图出行页（2026-12-24 实拍 123127.png：林中小屋/湖边步道/渔港食堂/商业街
        #     四张地点卡）。右下角返回箭头会被 8.1 的「白色▼」误判成剧情对话页，
        #     所以有 ≥2 个地点名就直接判出行（在 8.1 之前）。
        if len([it for it in items if it["t"] in self.TRIP_NAMES]) >= 2:
            return "出行"
        # 8. 剧情 / 事件（有「跳过」的大多是对话页；事件页另有黄卡片兜底）
        if exact("跳过") or "跳过" in joined:
            return "剧情事件"
        # 8.1 无「跳过」的纯对话页：右下角白色▼ 就是「点一下继续」的唯一标记。
        #     2026-11-23 15:23「喂！不要一言不发就跑掉啊！」；15:32 剧本事件对话
        #     「是！那就请您继续指导球队训练吧！」——后者还读出「剧本事件/角色名」
        #     等标签，文字多达 11 段，所以**不按文字段数限制**，只靠▼视觉+无行动按钮。
        if (frame is not None and self._has_dialog_arrow(frame)
                and not self._action_btn(items, frame)):
            return "剧情事件"
        # 8.2 事件选择后的「回应对话」页（2026-11-23 21:59 实跑）：
        #     点完二选一黄卡片，画面只剩顶栏 + 对话框里一句台词，右下角是**角色头像**
        #     而不是白色▼，8.1 的箭头规则接不住 → 判未知页、按兜底 pause 直接收工。
        #     特征：有第N周、中部一句 ≥10 字的中文长句、没有行动按钮/跳过/继续。
        #     判剧情事件后 _do_story 会点对话框推进。要长句是为了不误伤
        #     「商店购买浮层」那种顶栏 + 几个短词的页面。
        #     抽成方法，离线扫描时可 monkeypatch 关掉来对比新旧分类、验证零误伤。
        if self._is_event_reply(items, frame):
            return "剧情事件"
        # 8.5 训练事件 / 球星卡事件 已在 6.95 提前判过（带选项→选项，纯过场→训练事件过场），
        #     这里不再兜底成选项，免得没有选项的过场页被 _rank_options 乱点。
        # 9. 出行三连。
        #    不能用「正文里出现公园/餐厅」判定 —— 事件正文写「篮球社集体在公园打街球」，
        #    结果整页被当成出行页，找不到地点就一直警告空转（2026-11-23 06:17 卡死 14 步）。
        #    出行页一定至少有 2 个「地点名」文本框。
        trip_hits = [it for it in items if it["t"] in self.TRIP_NAMES]
        if "在公园干点什么好呢" in joined:
            return "公园子页"
        if exact("步行街") or len(trip_hits) >= 2:
            return "出行"
        if any(t.startswith("前往") for t in texts):
            return "前往"
        # 周四训练后的抽奖第一步：**选店铺**。
        # 2026-11-28 09:22 实跑抓到的原文：标题「请选择要前往的店铺」，
        # 三家店「风格过时的杂货铺 / 设计时尚的百货商场 / 装修奢华的玩偶店」，
        # 顶栏又带着「第2周 星期四 精力 69/130」→ 被 12.1 的三件套判成每日页，
        # 在页面中心连点 15 步（每点一次都算"没有按钮"），整次抽奖白扔。
        # 这页没有任何行动按钮，靠店名/标题才认得出，必须排在每日页之前。
        if "请选择要前往的店铺" in joined:
            return "选店铺"
        if "幸运大抽奖" in joined:
            return "抽奖"
        # 抽奖幸运转盘（玩家 2026-11-28）。实拍：标题「抽奖啦！」，中间一个大转盘，
        # 四个扇区是「一等奖/二等奖/三等奖/特等奖」，指针在正上方。
        # 以前落到未知页兜底；现在按转盘页处理：点「转一转」，没有就点转盘中心。
        if "抽奖啦" in joined:
            return "抽奖转盘"
        # 10. 训练剧本（这页也有 图鉴/成就 图标，会被大厅抢走）
        if has("训练剧本") or (has("启程") and has("托管")) or has("大师模式"):
            return "训练剧本"
        # 10.5 全屏遮罩弹窗（「新目标」「距离比赛还有N天」这类）
        #      正文下方固定带「点击屏幕继续」，但**被遮住的每日页按钮仍会被 OCR 读到**，
        #      于是判成每日页 → 在遮罩上猛点「训练」，15 步毫无变化后停机
        #      （2026-11-23 10:52 实测：第 5 周星期 2，精力 130/130，连点 15 次）。
        #      只要有这一行提示，就是「点一下继续」，不是功能页。
        if "点击屏幕继续" in joined:
            return "点击继续"
        # 11. 大厅：一定有一个「训练」按钮（exact），再配协会/好友/图鉴这些入口。
        #     必须排在「每日页」之前：大厅也可能带「第N周」，右下角也有「训练」按钮，
        #     否则回大厅会被当成每日页，收工判定就永远等不到（saw_training 白攒）。
        if exact("训练") and has("协会", "好友", "图鉴", "成就", "招募"):
            return "大厅"
        # 【2026-11-23 12:05 实跑兜底】OCR 偶尔读不到「训练」两个字，整个大厅就被判成
        # 未知页，连点 11 次屏幕中间后停机（那一轮 0 步有效）。大厅有一批**独占词**，
        # 凑够 3 个且没有「星期X」（每日页才有的）就认大厅。
        hall_hits = sum(1 for w in ("助教", "商城", "飞跃计划", "协会赛", "表演赛",
                                    "招募", "卡册", "图鉴", "成就", "协会")
                        if has(w))
        if hall_hits >= 3 and not re.search(r"星期[一二三四五六日天]", joined):
            return "大厅"
        # 12.0 雪原合训「自动训练」选择弹窗（2026-12-25 实跑 第6周 星期六 14:05）：
        #   顶栏仍是「第6周 星期六 48/130 66」，正文是 3 张「自动」卡（体能/弹跳/意识，
        #   各带 简单/普通、奖励、价格）+ 顶部横幅「带来额外的小游戏收益！」+ 底部白色「确定」。
        #   横幅那句是升级结算给的奖励名，不是页面标题（玩家 15:17 纠正），别拿它当标志；
        #   只认 3 张「自动」卡 + 确定 + 奖励。
        #   以前 12.1 把它当每日页 → 找不到 训练/比赛/休息 → 点屏幕中间空转 400+ 步（10 分钟）。
        #   必须排在 12/12.1 每日页之前。
        if joined.count("自动") >= 2 and exact("确定") and has("奖励"):
            return "自动训练"
        # 2026-12-25 17:16 实跑（第3周 周日 林中小屋）：同一张弹窗换个日子 OCR 只剩
        #   ['第3周','星期日','3 130/130','458','请选择一个小游戏','自动','弹跳','意识','弹跳','简单','困难']
        #   —— 横幅/奖励/价格/「确定」全没读出来，旧判据（自动≥2 + 确定 + 奖励）落空 →
        #   被 12.1 当每日页 → 找不到行动按钮连点中间 15 步 → 通用推进器乱点进拼图小游戏。
        #   改按卡面结构认：中上部（0.25~0.50h）≥2 个属性名 + 简单/普通/困难档位 +
        #   「自动」或「请选择一个小游戏」，并排除训练项页（决定/失败率）。
        _auto_attrs = sum(1 for it in items
                          if it["t"] in ("投射", "弹跳", "运控", "体能", "防守", "意识")
                          and 0.25 * _h <= it["cy"] <= 0.50 * _h)
        if (_auto_attrs >= 2 and has("简单", "普通", "困难")
                and has("自动", "请选择一个小游戏")
                and not has("决定", "失败率", "训练项", "开始训练")):
            return "自动训练"
        # 12. 每日行动页（枢纽）：带「第N周」+ 右下角真的有行动按钮。
        #     只认「第N周」不行 —— 行程结果、野餐中、粉丝对话这些页顶栏也带第N周，
        #     被当成每日页后找不到按钮，就会一直警告空转（2026-11-23 06:13 实测）。
        if re.search(r"第\s*\d+\s*周", joined) and self._action_btn(items, frame):
            return "每日页"
        # 12.05 每日页→行程结果的转场帧（2026-12-24 15:43 实跑，第1周周五）：
        #   OCR = ['第1周','星期五','3 40/130','168','4天','提升温度至-20°以上，迎接暴风雪',
        #          '球场Lv.3','-14℃','10/25','餐车Lv.2','14/20']
        #   行动按钮已经消失，但 12.1 只看「第N周 + 星期X + 精力 a/b」还是判成每日页，
        #   _do_daily 找不到按钮告警后点屏幕中间——虽然碰巧推进了，但那是错判。
        #   特征：没有任何行动按钮 + 底部有球场/餐车/温度这类建设信息 → 按无按钮过场页走
        #   （行程结果就是点中间推进）。建筑升级浮层/点击屏幕继续有自己规则，排除掉。
        _transit = (not self._action_btn(items, frame)
                    and re.search(r"第\s*\d+\s*周", joined)
                    and "星期" in joined
                    and re.search(r"\d{1,3}\s*/\s*\d{1,3}", joined)
                    and has("球场", "餐车", "℃", "提升温度")
                    and not has("建筑等级提升", "等级增加至", "点击屏幕继续"))
        if _transit:
            return "行程结果"
        # 12.1 按钮文字被读花/被提示条挤掉的每日页（2026-11-23 13:0x 实跑：
        #      ['第1周','星期二','3 113/130','60','6','数早三','购买并使用防守秘籍']
        #      被当未知页，白点好几步）。「第N周 + 星期X + 精力 a/b」这三件套
        #      是这游戏里每日页独有的，凑齐就认；再用其他页的硬特征排掉。
        #      2026-11-23 16:18：商店购买后弹「购买并使用XX」浮层，OCR 只读到
        #      顶栏+「购买并」6 段字、没有行动按钮，以前会被这条当每日页 →
        #      _do_daily 找不到按钮就点屏幕中间 → 点回商品重复买。
        #      所以：带「购买并」且没有行动按钮时不认每日页，交给 overlay 等待消失。
        buy_toast = ("购买并" in joined or "购买并使用" in joined) \
            and not self._action_btn(items, frame)
        if (re.search(r"第\s*\d+\s*周", joined)
                and re.search(r"星期[一二三四五六日天]", joined)
                and re.search(r"\d{1,3}\s*/\s*\d{1,3}", joined)
                and not buy_toast
                and not has("MVP", "赛前准备", "目标达成", "点击屏幕继续", "心·", "·体")):
            return "每日页"
        # 12.15 「附加赛目标」弹窗盖住的每日页（2026-11-23 17:30 实跑）：
        #      OCR 只读 ['附加赛目标','商店','休息','训练']——顶栏第N周/星期X/精力
        #      被半透明弹窗遮住读不出，12/12.1 都不认；但底部训练按钮是黄色可点的。
        #      这类弹窗只是提示，不影响行动；有训练/休息/商店中≥2个按钮就按每日页点。
        if has("附加赛目标") and sum(1 for w in ("训练", "休息", "商店") if has(w)) >= 2:
            return "每日页"
        # 12.19 初始加成庆祝过场（2026-12-18 误暂停根因）：右侧一堆带等级牌的卡
        #      + 半透明立绘，会被下面的 12.2 当成选人页 → 找不到黄色下一步 → 连续
        #      3 次 confirm_gray → 误弹「配队没满，已暂停」。它其实是点一下就过的
        #      过场，顶部有橙黄描边大横幅（球星卡/器材初始加成、战胜XX学园）。
        #      必须在 12.2 之前拦掉，归到「点击继续」类。
        if self._is_bonus_celebration(frame):
            return "点击继续"
        # 12.19b 建筑等级提升浮层（2026-12-24 实拍 120252_confirm_gray_pick_45.png）：
        #      「建筑等级提升！」+「营舍的等级增加至4」，没有按钮。
        #      旧流程被右侧等级卡误判成选人页 → 配队没满暂停。点一下底部提示框即可过。
        if any(k in joined for k in ("建筑等级提升", "等级增加至", "等级提升")):
            return "点击继续"
        # 12.2 视觉兜底：OCR 一个字都没认全，但右侧有 ≥2 张带等级牌的成员卡
        #      → 这是选人页（选择队友/额外队友）。纯靠 OCR 时这类页常被漏读成未知，
        #      白点中间空转；用画面硬特征补上（2026-11-23 玩家要求 OCR 之外加视觉信号）。
        if frame is not None and self._right_card_count(frame) >= 2 \
                and not has("MVP", "结算", "赛前准备"):
            return "选择队友"
        # 兜底：只剩「第N周」不代表就是每日页（很多结果页也带顶栏），
        # 交给未知页兜底（点屏幕中间推进）比硬当成每日页安全。
        return "未知"

    def _read_week(self, items):
        joined = " ".join(it["t"] for it in items)
        m = re.search(r"第\s*(\d+)\s*周", joined)
        week = int(m.group(1)) if m else None
        day = None
        m2 = re.search(r"星期([一二三四五六日天])", joined)
        if m2:
            day = WEEKDAYS.get(m2.group(1))
        if day is None:
            # 2026-12-24 15:41 实跑：新赛季回每日页后连续 8 步 星期None（日志里顶栏只剩
            # 「星期」两个字）—— OCR 把「星期六」拆成「星期」+「六」两个框，或把日字读丢。
            # 把「星期」框同一行右侧紧邻（<200px）的单字日名合并回来。
            for it in items:
                t = (it["t"] or "").strip()
                if "星期" not in t or re.search(r"星期[一二三四五六日天]", t):
                    continue
                for it2 in items:
                    if it2 is it:
                        continue
                    t2 = (it2["t"] or "").strip()
                    if t2 in WEEKDAYS and abs(it2["cy"] - it["cy"]) < 50 \
                            and -20 < (it2["cx"] - it["cx"]) < 200:
                        day = WEEKDAYS[t2]
                        break
                if day is not None:
                    break
        return week, day

    # ---------- 各页面处理 ----------

    ACTION_BTNS = ("训练", "休息", "出行", "比赛", "迎战")

    def _action_btn(self, items, frame):
        """右下角那排行动按钮（训练/休息/出行/比赛）。

        这是「每日行动页」最硬的特征：文字可以读丢、第N周到处都有，
        但按钮一定在那个区域。先精确匹配，读花了再退回子串匹配。
        """
        if frame is None:
            return None
        it = self._btn_in_area(items, self.ACTION_BTNS, frame)
        if it:
            return it
        # 子串兜底会误伤：「备战比赛」含「比赛」→ 被当成行动按钮
        # （2026-12-24 15:53 实跑：第4周周二转场帧 '备战比赛 球场 Lv.6 …' 没有行动按钮，
        #   却被 12 条判成每日页 → _do_daily 告警没有按钮 → 点中间）。
        # 兜底匹配前先把这类长句滤掉。
        bad = ("备战", "赛前", "战胜", "前往", "跳过", "开始", "目标", "点击")
        rest = [it for it in items if not any(b in (it.get("t") or "") for b in bad)]
        return self._btn_in_area(rest, self.ACTION_BTNS, frame, exact=False)

    def _shop_button(self, items, frame):
        """每日页的「商店」入口。

        2026-11-23 12:10 实跑：整轮一次都没进店。原因是这里原来用 `_btn_in_area`，
        而它只在**右下角**（x>0.6w, y>0.45h）找按钮 —— 每日页的「商店」不在那个区域
        （掉线弹窗的 OCR 里能看到「商店」二字，说明这页确实有）。
        改成全屏找，右下角优先，并排除顶部状态栏里的同名小图标。
        """
        h, w = frame.shape[:2]
        cands = [it for it in items if it["t"].strip() == "商店"
                 and it["cy"] > h * 0.15 and it["cx"] > w * 0.05]
        if not cands:
            # OCR 会把「商店」拆成「商」「店」两个框（2026-11-23 12:21 实测：
            # 每日页文字是 ['...','商','店','休息',...]），精确匹配永远落空。
            # 把同一行、左右相邻的「商」「店」合起来当按钮。
            shang = [it for it in items if it["t"].strip() == "商"]
            dian = [it for it in items if it["t"].strip() == "店"]
            for a in shang:
                for b in dian:
                    if abs(a["cy"] - b["cy"]) < 45 and 0 < b["cx"] - a["cx"] < 130:
                        cands.append({"t": "商店",
                                      "cx": (a["cx"] + b["cx"]) / 2,
                                      "cy": (a["cy"] + b["cy"]) / 2,
                                      "b": a["b"]})
        if not cands:
            # 只读到一个字（2026-11-27 13:53 实测：文字表里只有 '商'，没有 '店'）。
            # 商店图标固定在右上角 (≈0.92w, 0.21h)，所以只认那一块里的单字，
            # 别的一律不当商店 —— 否则整轮都进不了店。
            for it in items:
                if it["t"].strip() in ("商", "店") \
                        and it["cx"] > w * 0.75 and h * 0.08 < it["cy"] < h * 0.35:
                    cands.append({"t": "商店", "cx": it["cx"], "cy": it["cy"], "b": it["b"]})
                    if getattr(self, "_shop_partial_at", 0) + 60 < time.time():
                        self._shop_partial_at = time.time()
                        self.log_info(f"商店按钮只读到「{it['t'].strip()}」一个字"
                                      f"@({int(it['cx'])},{int(it['cy'])})，按图标位置认作商店")
        if not cands:
            return None
        cands.sort(key=lambda x: (x["cx"] > w * 0.60 and x["cy"] > h * 0.45,
                                  x["cx"] + x["cy"]), reverse=True)
        it = cands[0]
        # 这个函数每帧都会被 _do_daily / _want_shop 各调一次，坐标稳定 → 只在变了的时候打，
        # 否则一天能刷上百行同样的日志（2026-11-27 实测单轮 181 行）。
        key = (int(it["cx"]), int(it["cy"]))
        if getattr(self, "_shop_btn_key", None) != key:
            self._shop_btn_key = key
            self.log_info(f"商店按钮 @({key[0]},{key[1]}) "
                          f"相对({it['cx']/w:.2f},{it['cy']/h:.2f})")
        return it

    def _btn_in_area(self, items, words, frame, exact=True):
        """只在「右下角按钮区」找按钮。

        踩坑（22:38）：每日页左上角有一处「休息」标签 @(398,169)，
        按文字找第一个就点到了它，于是「休息」点了 9 次都没反应。
        行动按钮都在屏幕右下：x > 0.60w、y > 0.45h。
        """
        h, w = frame.shape[:2]
        cands = []
        for it in items:
            if it["cx"] < w * 0.60 or it["cy"] < h * 0.45:
                continue
            for word in words:
                if (it["t"] == word) if exact else (word in it["t"]):
                    cands.append(it)
                    break
        if not cands:
            return None
        return max(cands, key=lambda x: x["cx"])

    def _do_daily(self, items, frame):
        """每日行动页：比赛 > 训练（精力够）> 出行（周末补精力）> 休息。

        资源口径（2026-11-23 玩家纠正）：
          这里比的是**局内精力**（⚡ a/130），不是顶栏那个局外专注(150)。
          精力只有两个来源：局内事件「精力+X」、周末出行「公园」。
          「休息」只推进一天、**不补精力**，所以精力不够且当天能出行时，
          应该先出行去公园，而不是直接休息。
        """
        # 已经回到每日页 → 探笔记流程结束，清掉「还剩几层要退」的状态
        self.trip_probe_back = 0

        # 刚进每日页那一帧常常还没淡入完，「第N周 / 星期X」读不全。
        # 星期几只影响「周日不进店」「周六不囤药」和按天记账的精度（不是进店的闸门，
        # 见 `_shop_day_key`），但读全了判断更准，所以还是补抓两帧。
        _w, _d = self._read_week(items)
        if _w and _d:
            self._daily_reocr = 0
            self._daily_nodate_warned = False
        elif getattr(self, "_daily_reocr", 0) < 3:
            self._daily_reocr = getattr(self, "_daily_reocr", 0) + 1
            self.sleep(0.5)
            f2 = self._frame()
            if f2 is not None:
                items2 = self._texts(f2)
                w2, d2 = self._read_week(items2)
                if w2 and d2:
                    frame, items = f2, items2
                    self._daily_reocr = 0
                    self.log_info("每日页首帧没读全周次 → 重抓一帧补上")
        elif not getattr(self, "_daily_nodate_warned", False):
            # 3 次都读不全别静默：存图，事后能复盘是不是 HUD 被动画盖住了
            self._daily_nodate_warned = True
            self.log_warning(f"每日页连续 3 次没读到完整「第N周 星期X」"
                             f"（读到 week={_w} day={_d}）→ 商店按降级键记账，照常判断")
            if frame is not None:
                self._shot(frame, "daily_nodate")

        # 二次确认弹窗（休息/训练前会弹「…是否要休息？」+ 取消/确认）
        ok = self._find(items, ["确认"], exact=True)
        cancel = self._find(items, ["取消"], exact=True)
        if ok and cancel:
            self._click_item(ok, "[确认弹窗]")
            return True

        # 商店必须排在「比赛」之前：比赛日点完就进赛前准备了，永远轮不到商店。
        # 玩家 2026-11-28：「第 7 周第 3 天商店上新，你没进去」—— 那天正是比赛日。
        shop = self._shop_button(items, frame)
        # 商店（玩家 2026-11-23：只买 0 元 + 精力 <50 买精力药）
        #   以前这里没接入口，整轮一次店都没进过 → 精力药从来没买过。
        #   放在训练前：先把能补的精力补上，再决定练什么。
        if shop and self._want_shop(items, frame, shop):
            day = self._shop_day_key(items)
            self.shop_week = (day or "").split("-")[0] or None
            # 2026-12-24：新版顶栏的商店入口用 _btn_center 会误定位到左边 150px 的
            # 别的色块（日志「点击@(1299,213) 偏了148px」），点了没进店还白记一天。
            # 这里直接点 OCR 框中心（商店图标文字本身）。
            #
            # 2026-12-24 16:16 / 16:18 实跑：点了「商店」页面却没切过去（每日页刚淡入
            # 时这一下被吞了），旧代码在点之前就写 shop_day → 下一步看到 shop_day==day
            # 直接判「今天已经处理过」→ 一整天不进店。改成：**真进了商店页才记账**
            # （_do_shop 开头写入），没进去就下次再点，连点 3 次仍没进去才放弃今天。
            pend = getattr(self, "shop_enter_pending", None)
            n = (int(pend[1]) if pend and pend[0] == day else 0) + 1
            self._click_item(shop, f"[进商店 精力{self.stamina} 看货架 第{n}次]")
            if n >= 3:
                self.shop_enter_pending = None
                self.shop_day = day
                self.log_warning(f"[商店] 连点 {n} 次「商店」都没进去 → 今天放弃进店")
            else:
                self.shop_enter_pending = (day, n)
            return True
        if not shop:
            day = self._day_key(items) or ""
            if self.shop_week != day.split("-")[0]:
                self.log_info(f"每日页没找到「商店」按钮（本周期还没看过货架）"
                              f"｜文字 {[it['t'] for it in items][:12]}")

        # 2026-12-24 大更新：比赛日右下按钮从「比赛」改叫「迎战」
        match = self._btn_in_area(items, ["比赛", "迎战"], frame)
        if match:
            self._click_btn(match, "[比赛日-进赛前准备]", frame)
            return True

        stamina_min = int(self.config.get("训练精力下限") or 12)
        goal = self._goal_cfg()
        train_days = [int(x) for x in (goal.get("train_days") or [1, 2, 3, 4, 5, 6])]
        rest_days = [int(x) for x in (goal.get("rest_days") or [7])]
        hard_min = int(goal.get("stamina_hard_min") or 0)
        week_no, wd = self._read_week(items)
        must_train = wd in train_days
        rest_only = wd in rest_days
        # 训练日：门槛降到 stamina_hard_min（默认 1）—— 玩家的目标是「周一到周六都练」，
        #   历史日志证明 12 点精力也能练完一次（旧门槛 40 曾把整个周六挡成出行）。
        # 非训练日：保持原门槛，只在精力够的时候才练（避免周日乱练）。
        need = min(stamina_min, hard_min) if must_train else stamina_min
        st = self.stamina if self.stamina is not None else 999
        enough = st >= need
        train = self._btn_in_area(items, ["训练"], frame)
        rest = self._btn_in_area(items, ["休息"], frame)
        if rest is None:
            # 2026-12-24 12:40 第6周周日：精确「休息」没认出来 → 走了出行。
            # 先放宽到子串（「休息一天」/「休整」/「便当」），还找不到就存图诊断。
            rest = self._btn_in_area(items, ["休息", "休整", "便当"], frame, exact=False)
        go = self._btn_in_area(items, ["出行"], frame)

        # 探笔记：2026-11-23 22:14 玩家反馈「周日没有检查笔记，直接去公园了」。
        #   旧逻辑把探笔记塞在「有训练且精力够」分支里，周日没有训练（休息日），
        #   直接走下面的「精力不足 → 出行去公园」，整周最后一天从不检查笔记。
        #   现在统一提到所有行动分支之前：每天只要有出行入口，先探一次步行街扭蛋
        #   看有没有【笔记 / 继承】；没有就两级右上角退回，再按原规则训练/去公园。
        #   每天仍只探一次（trip_probe_done 记账），退回失败只放弃当天。
        day_key = self._day_key(items)
        # 重试计数按天清零：昨天试了 3 次失败，不该让今天也直接放弃。
        # getattr 兜底是为了让离线测试桩（绕过 __init__ 构造）也能跑。
        if getattr(self, "trip_probe_retry_day", None) != day_key:
            self.trip_probe_retry_day = day_key
            self.trip_probe_retry = 0
        if go and self._can_probe_trip(day_key):
            self.trip_probe = True
            # **不在这里写 trip_probe_done**：只有真的进了出行页才算探过
            #（见 _do_trip 开头）。否则点击被覆盖窗口挡住时会误判成「探完了、没笔记」。
            self.trip_probe_retry = getattr(self, "trip_probe_retry", 0) + 1
            self.trip_back_tries = 0
            self._click_btn(go, f"[探出行-看有没有笔记 试{self.trip_probe_retry}/3 "
                                f"精力{self.stamina}/{self.stamina_max}]", frame)
            return True

        if train and enough and not rest_only:
            probed = (self.trip_probe_done == day_key)
            if probed:
                self.log_info(f"[探笔记] 已回到每日页 → 当天照常训练（精力 {self.stamina}/{self.stamina_max}）")
            tag = "[探笔记后-训练" if probed else "[训练"
            self._click_btn(train, f"{tag} 精力{self.stamina}/{self.stamina_max} 星期{wd}"
                                   f"{'（目标：周一到周六全练）' if must_train else ''}]", frame)
            return True

        # 2026-12-24 大更新：周日不再去公园（地图没公园了），玩家口径「周日休息吃便当 +90 精力」。
        #   有「休息」按钮就点它（休息 → 便当）；没有才退回出行。
        if rest_only:
            if rest:
                self._click_btn(rest, f"[星期{wd} 休息日-休息吃便当 精力{st}/{self.stamina_max}]", frame)
                return True
            # 2026-12-24 实拍 131951_restday_w1d7.png：周日每日页根本没有「休息」按钮，只有「出行」。
            #   吃便当的路径是 出行 → 湖边步道（精力+）→ 子页右侧「雪见便当」+90 精力（见 _do_trip）。
            if go:
                self.log_info(f"[休息日] 星期{wd} 每日页只有「出行」→ 进出行页选 湖边步道 → 雪见便当（吃便当回精力）")
                self._click_btn(go, f"[星期{wd} 休息日-出行吃便当 精力{st}/{self.stamina_max}]", frame)
                return True

        # 精力不足：先看能不能去公园（唯一能明显回精力的地方）
        if go and not enough:
            if self.trip_probe_done == day_key:
                self.log_info("[探笔记] 已回到每日页 → 今天没有训练，按原规则去公园补精力")
            self._click_btn(go, f"[精力{self.stamina}<{need}-出行去公园补精力]", frame)
            return True

        if rest:
            self._click_btn(rest, f"[休息 精力{self.stamina}<{need}，休息不补精力只推一天]", frame)
            return True

        if train and not rest_only:  # 没别的路，先点训练（不足会弹专注恢复，那边有兜底）
            self._click_btn(train, "[训练-精力可能不足]", frame)
            return True

        # 周末（六/日）：每日页只有「出行」一个行动按钮，不走就走不动这一天
        if go:
            self._click_btn(go, "[周末-出行]", frame)
            return True

        # 兜底 0：这屏其实是个结果展示页（成功！/工资），点「下一步」就走
        nxt = self._find(items, ["下一步"], exact=True)
        if nxt:
            self._click_item(nxt, "[结果页-下一步]")
            return True
        # 兜底：这一屏可能其实是「事件/对话」盖在每日页上（顶部栏带第N周，容易误判）
        if self._event_cards(frame, items):
            self.log_info("每日页上没有行动按钮，但底部有成排黄卡片 → 按事件处理")
            return self._do_event(items, frame)
        if self._find(items, ["跳过"], exact=True):
            self._click_item(self._find(items, ["跳过"], exact=True), "[跳过对话]")
            return True

        self.log_warning(f"每日页没有 比赛/训练/休息 按钮，文字: {[i['t'] for i in items][:12]}")
        it = self._find(items, ["关闭"], exact=True)
        if it:
            self._click_item(it, "[关闭弹窗]")
            return True
        self.click_relative(0.5, 0.5)
        return True

    def _do_auto_train(self, items, frame):
        """雪原合训「自动训练」选择弹窗（2026-12-25 实跑 第6周 周六 14:05）。

        画面：顶栏 第N周/星期/精力/金币，正文 3 张「自动」卡（体能/弹跳/意识，各带
        简单/普通、奖励「体能10~60 +51」、价格 60/80/80），顶部横幅
        「带来额外的小游戏收益！」，底部白色「确定」。
        规则：在买得起的卡里挑奖励上限+加值最高的一张（并列取便宜的），点卡片选中，
        再点「确定」；都买不起就按默认选中的直接确定（让页面自己走，别死循环）。
        """
        h = frame.shape[0] if frame is not None else 0
        w = frame.shape[1] if frame is not None else 0
        gold = self._read_gold(items, frame)
        if gold is None:
            gold = getattr(self, "gold", None)

        attrs = ("投射", "弹跳", "运控", "体能", "防守", "意识")
        cards = []
        if h and w:
            for it in items:
                t = (it.get("t") or "").strip()
                if t not in attrs or not (0.25 <= it["cy"] / h <= 0.45):
                    continue
                cx = it["cx"]
                price, best_dx = None, 0.08 * w
                gain, bonus, tier = 0, 0, None
                for it2 in items:
                    t2 = (it2.get("t") or "").strip()
                    if abs(it2["cx"] - cx) > 0.13 * w:
                        continue
                    ry = it2["cy"] / h
                    if t2 in ("简单", "普通", "困难") and 0.38 <= ry <= 0.44:
                        tier = t2
                    elif 0.58 <= ry <= 0.76 and re.fullmatch(r"\d{1,4}", t2):
                        dx = abs(it2["cx"] - cx)
                        if dx < best_dx:
                            price, best_dx = int(t2), dx
                    elif 0.45 <= ry <= 0.57:
                        # 奖励「体能10~60 +51」→ 期望值 (10+60)/2 + 51 = 86
                        m = re.search(r"(\d+)\s*[~～\-—]\s*(\d+)", t2)
                        if m:
                            gain = max(gain, (int(m.group(1)) + int(m.group(2))) / 2.0)
                        m2 = re.search(r"\+\s*(\d+)", t2)
                        if m2:
                            bonus = max(bonus, int(m2.group(1)))
                cards.append({"skill": t, "it": it, "price": price,
                              "tier": tier, "gain": gain + bonus})

        # 价格 OCR 偶尔读不到（实拍漏过「简单·体能」的 60）：拿同屏已读到的价格按档位估
        # （普通=最高价 80，简单≈×0.75=60），免得把读不到价的卡当成「免费/一定买得起」。
        known = [c["price"] for c in cards if c["price"] is not None]
        if known:
            base = float(max(known))
            for c in cards:
                if c["price"] is None:
                    if c.get("tier") == "简单":
                        c["price"] = int(round(base * 0.75))
                    elif c.get("tier") in ("普通", "困难"):
                        c["price"] = int(base)

        ok = self._find(items, ["确定"], exact=True)
        pick = None
        afford = []
        if cards:
            afford = [c for c in cards
                      if c["price"] is None or gold is None or c["price"] <= gold]
            if afford:
                pick = max(afford, key=lambda c: (c["gain"], -(c["price"] or 0)))
            else:
                self.log_warning(
                    f"[自动训练] 金币 {gold} 买不起任何一张卡"
                    f"（{[(c['skill'], c['price']) for c in cards]}）→ 不改选，直接确定")
            if pick is not None and pick["it"] is not None:
                self._click_item(
                    pick["it"],
                    f"[自动训练-选{pick['skill']} 奖励+{pick['gain']} "
                    f"价格{pick['price']} 金币{gold}]")
                self.sleep(0.6)
                f2 = self._frame()
                if f2 is not None:
                    ok2 = self._find(self._texts(f2), ["确定"], exact=True)
                    if ok2 is not None:
                        ok = ok2

        # 连续 2 次还没走掉（点了确定但画面没变，通常是钱不够买默认那张卡）→ 点右上角
        # 返回箭头退出（2026-12-25 实跑验证：点 (0.962,0.048) 能回到出行/每日页）
        self._auto_train_n = getattr(self, "_auto_train_n", 0) + 1
        if self._auto_train_n >= 3 or (cards and not afford):
            self.log_warning(f"[自动训练] 金币 {gold} 买不起（或点了确定没走掉）→ 点右上角返回箭头退出")
            self._auto_train_n = 0
            self.click_relative(0.962, 0.048)
            self.sleep(1.2)
            return True

        if ok is not None:
            tag = f"[自动训练-确定 选{pick['skill'] if pick else '默认'}]"
            self._click_item(ok, tag)
        else:
            self.log_info("[自动训练] 没读到「确定」→ 按固定位置点底部 0.5/0.906")
            self.click_relative(0.5, 0.906)
        self.sleep(1.0)
        return True

    def _do_match_live(self, items, frame):
        """比赛进行中（战斗画面）：一直点左下角「快进跳过」按钮，直到比赛打完。

        实拍（2026-12-25 第7周 周日 决赛，玩家标注）：战斗画面底部左侧三个按钮
        依次是 ⏩ 快进 / 2x / 自动；快进按钮在 1600x900 画面里相对位置约
        (0.052, 0.932)（由玩家 1156x2510 截图的客户端边界换算：内容 67..1156 / 740..1833）。
        玩家要求：一直点快进跳过，不要被卡住。
        """
        n = getattr(self, "_match_live_n", 0) + 1
        self._match_live_n = n
        if n == 1 or n % 20 == 0:
            self.log_info(f"[比赛中] 战斗画面 → 点左下角快进跳过（第 {n} 次）")
        self.click_relative(0.052, 0.932)
        self.sleep(0.7)
        return True

    def _do_mvp(self, items, frame):
        """比赛 MVP 页：正常是点「继续」推进；偶尔会抽到「庆祝方式」二选一 ——
        左「精美的小蛋糕 精力+10」、右「夸张的横幅 获得运控上限」。

        2026-12-02 11:16 实测：这页没有主按钮，旧逻辑点屏幕中间 → 正好点在
        对话框空白上，连点 15 步画面不动，整轮停机（截图
        screenshots/auto/111631_stuck_273.png：两个黄横幅并排、文字在横幅下半部）。

        选哪个**不另开一套顺序**：一律走 `event.priority`
        （笔记 > 技能 > 精力 > 属性 > 零用钱），只有精力已经满了才跳过精力档
        —— 跟 `_rank_options` 同一份规则。
        """
        h = frame.shape[0] if frame is not None else 0
        w = frame.shape[1] if frame is not None else 0
        if h and w:
            low = [it for it in items
                   if it["cy"] / h > 0.72 and "/" not in (it.get("t") or "")]
            if len(low) >= 2:
                # 并排两个横幅：按画面中线分左右两列，一列的文字拼成一串再判档
                cols = {0: [], 1: []}
                for it in low:
                    cols[0 if it["cx"] < w / 2 else 1].append(it)
                pills = []
                for g in cols.values():
                    if not g:
                        continue
                    g.sort(key=lambda x: x["cy"])
                    pills.append({"t": " ".join(x["t"] for x in g),
                                  "cx": sum(x["cx"] for x in g) / len(g),
                                  "cy": sum(x["cy"] for x in g) / len(g),
                                  "b": g[-1]["b"]})
                if len(pills) >= 2:
                    cfg = self._event_cfg()
                    prio = [str(x) for x in (cfg.get("priority") or
                                             ["笔记", "技能", "精力", "属性", "零用钱"])]
                    gap = self._gap()
                    for name in prio:
                        if name == "精力" and gap <= 0:
                            continue          # 精力已满：+10 也是溢出，往下看
                        kws = self._keywords(name)
                        for p in pills:
                            if any(k in p["t"] for k in kws):
                                self._click_item(
                                    p, f"[比赛MVP-庆祝方式 {name}优先]「{p['t']}」")
                                return True
                    p = max(pills, key=lambda x: x["cx"])   # 认不出 → 最右
                    self._click_item(p, f"[比赛MVP-庆祝方式 认不出→最右]「{p['t']}」")
                    return True
        return self._do_next("比赛MVP")(items, frame)

    def _do_choice(self, items, frame):
        """居中竖排选项页：**按内容优先级选第一名**，不往下降级。

        玩家 2026-11-28：「三选一就按优先级选，不是默认第一个」——先排序再点。
        玩家 2026-12-09：① 日志里的坐标要和真正点的位置一致（见 `_item_landing`）；
          ② 关掉 `choice_idx` 自动降级 —— 点了第一名没反应就停下报人工，
             不再偷偷往下点第二名，免得"日志说选第一项、实际走了第二项"。
        点后抓帧验证画面确实变了；没变累计 `choice_nochange`，到阈值停机。

        （旧 `choice_idx` 轮替字段保留兼容其它页的重置调用，这里不再用它。）
        """
        self._shot(frame, "choice") if frame is not None else None
        pills = self._pills(items, frame)
        if not pills:
            # 文字一个都没读出来（随机事件/随机角色的选项）→ 退回图形找框
            if self._do_pick_by_boxes(frame, tag="选项"):
                return True
            return self._do_story(items, frame)
        ranked = self._rank_options(pills, frame)
        it, why = ranked[0]                      # 永远点排名第一，不降级
        base = frame.copy() if frame is not None else None
        self._click_item(it, f"[选项 1/{len(ranked)} {why}]「{it['t']}」")
        # 点后验结果：确认这一页真的过去了，而不是"日志记了、游戏没动"
        self.sleep(0.7)
        f2 = self._frame()
        if base is not None and f2 is not None:
            d = self._frame_diff(base, f2)
            if d >= 1.2:
                self.choice_nochange = 0
                self.log_info(f"[选项] 点「{it['t']}」→ 画面变化 {d:.1f}%，已过去")
            else:
                self.choice_nochange = getattr(self, "choice_nochange", 0) + 1
                self.log_warning(f"[选项] 点「{it['t']}」画面没变({d:.1f}%) "
                                 f"{self.choice_nochange}/6，不降级、仍点第一名")
                if self.choice_nochange >= 6:
                    p = self._shot(f2, f"choice_stuck_{self.choice_nochange}")
                    self.log_error(f"[选项] 连续 {self.choice_nochange} 次点第一名都推不动，"
                                   f"暂停等人工。截图: {p}", notify=True)
                    self.choice_nochange = 0
        return True

    def _rank_options(self, pills, frame=None):
        """把一页选项按收益从高到低排好，每项附一句人话理由。

        只有一份优先级：`event.priority`（笔记 > 技能 > 精力 > 属性 > 零用钱）。
        以前这里另开了一张「无数值 = 属性 > 精力 > 金钱」的表，跟上面这份自相矛盾，
        而且找不到依据 —— 玩家 2026-11-28 直接否掉：「为什么属性大于精力？没道理」。
        现在统一成一份，唯一的特例是**精力已经满了**（补了也白补）时跳过精力这档。

        带数值的选项还要按缺口截断：只差 21 时 +70 和 +30 都只吃 21，
        这时带属性的 +30 更值（`_reward_key` 里做的）。
        """
        cfg = self._event_cfg()
        prio = [str(x) for x in (cfg.get("priority") or
                                 ["笔记", "技能", "精力", "属性", "零用钱"])]
        keys = {id(p): self._reward_key(p["t"]) for p in pills}
        if any(k != (0, 0, 0, 0) for k in keys.values()) \
                and any(re.search(r"\d", p["t"] or "") for p in pills):
            def label(p):
                t = p["t"] or ""
                name = next((n for n in prio
                             if any(k in t for k in self._keywords(n))), "其他")
                eff, at, _ = keys[id(p)][1:]
                if eff:
                    return f"{name}+{eff}"
                if at:
                    return f"{name}+{at}"
                return name

            return [(p, label(p)) for p in
                    sorted(pills, key=lambda x: -self._key_value(keys[id(x)]))]

        gap = self._gap()

        def rank(p):
            t = p["t"] or ""
            for i, name in enumerate(prio):
                if not any(k in t for k in self._keywords(name)):
                    continue
                if name == "精力" and gap <= 0:
                    continue          # 精力已满：补了也是溢出，往下看
                return i
            return len(prio)          # 认不出的排最后

        ranked = sorted(pills, key=rank)
        if rank(ranked[0]) < len(prio):
            return [(p, f"{prio[rank(p)]}优先" if rank(p) < len(prio) else "认不出")
                    for p in ranked]

        # ② 什么都认不出 → 位置（竖排最上 / 横排最右）
        #    2026-12-09 玩家定：这种「都认不出档位」的页统一按位置，竖排选最上。
        #    曾短暂加过「非白底优先」颜色判据，实跑确认按位置选最上就已稳定选中
        #    蓝底「陪她一起去潜水体验馆看看」，颜色判据多余且复杂，已撤销。
        h = max(p["cy"] for p in pills) - min(p["cy"] for p in pills)
        w = max(p["cx"] for p in pills) - min(p["cx"] for p in pills)
        horiz = w > h * 2
        seq = sorted(pills, key=lambda p: -p["cx"]) if horiz \
            else sorted(pills, key=lambda p: p["cy"])
        return [(p, "横排最右" if horiz else "竖排最上") for p in seq]

    def _do_shop_pick(self, items, frame):
        """周四抽奖第一步「请选择要前往的店铺」：三家店横排 + 底部「确定」。

        玩家 2026-11-28：「抽奖啦的前一页有三个选项，根据你选的不同它的转盘会不一样」。
        规则跟其它不明选项页一致：**横排选最右、竖排选最上**，不看店名内容。

        实拍（092611_shop_choice.png）：
          · 三张卡横排：风格过时的杂货铺 / 设计时尚的百货商场 / 装修奢华的玩偶店
          · 卡片下方标价 0 / 5 / 10，选中的那张亮黄角标
          · 底部一个黄色「确定」——**点完店不会自动走，必须再点确定**

        降级链（玩家 2026-11-28）：「这种左中右排列的，如果点了右边点不了确定、
        或者点右边点确定之后没反应，再试一下点中间点确定，然后点左边点确定」。
        所以做成三步状态机：
            pick（按 cx 从右往左取第 N 家）→ confirm（点确定）→
            若下一步还停在选店铺页 = 这家没生效 → N+1 换下一家，最多试完三家。
        """
        if frame is not None:
            self._shot(frame, "shop_choice")
        step = getattr(self, "_shop_step", "pick")
        tries = getattr(self, "_shop_try", 0)

        # 上一步点过「确定」，这一帧还停在选店铺页 → 那家没生效，退到下一家
        if step == "verify":
            self._shop_try = tries + 1
            self._shop_step = "pick"
            self.log_warning(f"[选店铺] 第 {tries + 1} 家点「确定」没反应 → "
                             f"降级换第 {tries + 2} 家重试")
            step = "pick"
            tries += 1

        if step == "confirm":
            it = self._find(items, ["确定", "出发", "前往"], exact=True)
            self._shop_step = "verify"
            if it:
                self._click_item(it, "[选店铺-确定]")
            else:
                self.log_warning("选完店没读到「确定」→ 点底部中间按钮位置")
                self.click_relative(0.5, 0.895)
            return True

        # 店名比其他文字稳（标题/描述都在，但只有店名带「铺/商场/店」）
        shop_words = ("杂货铺", "百货", "商场", "玩偶店", "超市", "小店",
                      "杂货店", "商店", "道具屋", "专卖店", "铺子")
        names = [it for it in items
                 if any(w in it["t"] for w in shop_words) and 2 <= len(it["t"]) <= 14]
        if names:
            names.sort(key=lambda i: -i["cx"])       # 从右往左排
            if tries >= len(names):
                # 右→中→左 全试过还是走不了，别再死磕，点右下角退出这页
                self.log_warning(f"[选店铺] {len(names)} 家全试过都没生效 → 点右下角退出")
                self._shop_step = "pick"
                self._shop_try = 0
                self._click_corner()
                return True
            best = names[tries]
            self._shop_step = "confirm"
            self.log_info(f"[选店铺] 共 {len(names)} 家，按「右→中→左」取第 {tries + 1} 家"
                          f"「{best['t']}」@({best['cx']:.0f},{best['cy']:.0f}) → 下一步点确定")
            self._click_item(best, f"[选店铺-第{tries + 1}家]")
            return True
        # 认不出店名 → 图形兜底（横排最右 / 竖排最上）
        if self._do_pick_by_boxes(frame, tag="选店铺"):
            self._shop_step = "confirm"
            return True
        self.log_warning("选店铺页没认出店名也没框 → 点右下角推进（不点中心，别乱选）")
        self._click_corner()
        return True

    def _do_wheel(self, items, frame):
        """抽奖 / 转盘类页面：**结果是注定的，唯一目标是让画面往后走**。

        玩家 2026-11-28 两次澄清：
          · 周四训练后的抽奖（抓娃娃那种）和技能转盘是两码事，但逻辑一样；
          · 「你点什么和转盘结果无关，可能要点一下进入下一页就是」。
        也就是说这页既不用选、也不用瞄准转盘圆心，只需要：
            1. 有明确按钮（转一转 / 抽一次 / 领取 / 确定 / 继续）→ 点它；
            2. 在播动画（读不到按钮）→ **只等不点**；
            3. 等久了还没走 → 点右下角轻推一下，也不碰转盘中心。
        以前「读不到按钮就点圆心」，等于每抽一次乱点三四下，纯属污染。
        """
        limit = int((self._tuning().get("wheel") or {}).get("wait_rounds") or 8)
        # 1) 明确按钮：开抽 / 关结果 / 进下一页
        btn = (self._find(items, ["转一转", "转一次", "抽一次", "抽一发", "开始抽奖"], exact=True)
               or self._find(items, ["领取奖励", "领取", "确定", "继续", "下一步"], exact=True))
        if btn:
            self.wheel_spun = True
            self.wheel_waits = 0
            self._click_item(btn, f"[抽奖-{btn['t']}]")
            return True
        # 2) 没有按钮 = 动画中，等
        n = getattr(self, "wheel_waits", 0) + 1
        self.wheel_waits = n
        if frame is not None and n == 1:
            self._shot(frame, "wheel")
        if n <= limit:
            self.log_info(f"[抽奖] 动画中，只等不点（{n}/{limit}）")
            self.sleep(1.2)
            return True
        # 3) 等太久：右下角轻推，绝不点转盘中心
        self.log_warning(f"[抽奖] 等了 {n} 步仍无按钮 → 点右下角轻推")
        self._click_corner()
        return True

    def _do_lottery_pick(self, items, frame):
        """抽奖的三选一：看不清是什么内容，按**位置**选（玩家 2026-11-28）。

            左中右（横排）→ 选最右边那一个
            上中下（竖排）→ 选最上面那一个

        以前这页没人认识，落到未知页兜底乱点，等于每次都白抽。
        """
        self._shot(frame, "lottery_pick") if frame is not None else None
        # 先靠图形找框（不读文字），找不到再用文字框的位置兜底
        if self._do_pick_by_boxes(frame, tag="抽奖"):
            return True
        idx = self._pick_by_pos(items, frame)
        if idx is None:
            self.log_warning("抽奖三选一没认出三个卡片 → 按最右兜底点一下")
            h, w = (frame.shape[0], frame.shape[1]) if frame is not None else (1080, 1920)
            self.click(int(w * 0.80), int(h * 0.55))
            return True
        it, why = idx
        self.log_info(f"[抽奖三选一] 按位置选（{why}）：「{it['t']}」"
                      f"@({it['cx']},{it['cy']})")
        self._click_item(it, f"[抽奖-{why}]")
        return True

    def _pick_by_pos(self, items, frame):
        """在一堆不明所以的文字里挑出「三选一」并给出要点的那个。

        返回 (item, 说明) 或 None。规则：
          · 横排（三张卡左右并排）→ 取 cx 最大的那一组
          · 竖排（三张卡上下叠着）→ 取 cy 最小的那一组
        判断依据是**分组后的排布**，不依赖卡片上的文字内容。
        """
        if frame is None or not items:
            return None
        h = float(frame.shape[0])
        skip = ("抽奖啦", "抽奖", "确定", "领取", "继续", "跳过", "关闭",
                "比赛", "商店", "能力详情", "点击屏幕继续")
        cand = []
        for it in items:
            t = (it["t"] or "").strip()
            if len(t) < 2 or any(k in t for k in skip):
                continue
            if re.fullmatch(r"[\d\s\.\+\-%×xX〇一二三四五六七八九十]+", t):
                continue                      # 纯数字/符号，是价格或数量
            cand.append(it)
        if len(cand) < 2:
            return None

        # 按 y 聚行：同行的框 cy 差不超过 6% 屏高
        cand.sort(key=lambda it: it["cy"])
        rows, cur = [], [cand[0]]
        for it in cand[1:]:
            if it["cy"] - cur[-1]["cy"] <= 0.06 * h:
                cur.append(it)
            else:
                rows.append(cur)
                cur = [it]
        rows.append(cur)

        wide = max(r["cx"] for r in cand) - min(r["cx"] for r in cand)
        tall = max(r["cy"] for r in cand) - min(r["cy"] for r in cand)

        # 横排：同一行里有 ≥3 个、且左右跨度明显大于上下
        if len(rows) <= 2 and wide > tall * 0.8:
            flat = max(rows, key=len)
            if len(flat) >= 2:
                best = max(flat, key=lambda i: i["cx"])
                return best, "横排→选最右"
        # 竖排：≥3 行、每行 1~2 个框，且上下跨度更大
        if len(rows) >= 3 and tall >= wide * 0.8:
            top = min(rows, key=lambda g: min(i["cy"] for i in g))
            best = max(top, key=lambda i: i["cx"])
            return best, "竖排→选最上"
        # 兜底：按跨度决定方向
        if wide > tall:
            return max(cand, key=lambda i: i["cx"]), "跨度偏宽→选最右"
        top = min(rows, key=lambda g: min(i["cy"] for i in g))
        return max(top, key=lambda i: i["cx"]), "跨度偏高→选最上"

    # ---------- 纯图形：找「几个选项卡」 ----------
    CARD_ROI = (0.10, 0.18, 0.90, 0.82)   # 找卡片的范围：去掉顶栏 HUD、右上角图标、底部按钮

    def _find_card_boxes(self, frame):
        """不看文字，只看画面里能框出几个**大小相近、等距排开**的矩形。

        玩家 2026-11-28：「未知的选项页必须靠图形识别知道有几个框、每个框在哪，
        不能靠文字，因为每次随机事件不同角色，选项都不同」。

        做法：ROI 内 Canny 边缘 → 闭运算把断边接成整框 → 找外轮廓 →
        只留「够大、够方、轮廓填满度高」的 → 按面积取中间那撮（同尺寸）→
        要求**成行或成列、间距相近**（选项列表一定等距，背景花纹/零散按钮不会）。
        """
        import cv2
        import numpy as np
        if frame is None:
            return []
        h, w = frame.shape[:2]
        x1, y1 = int(self.CARD_ROI[0] * w), int(self.CARD_ROI[1] * h)
        x2, y2 = int(self.CARD_ROI[2] * w), int(self.CARD_ROI[3] * h)
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            return []
        g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        g = cv2.GaussianBlur(g, (5, 5), 0)
        e = cv2.Canny(g, 40, 120)
        e = cv2.morphologyEx(
            e, cv2.MORPH_CLOSE,
            cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)), iterations=2)
        cnts, _ = cv2.findContours(e, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        rh, rw = g.shape
        roi_area = float(rw * rh)
        raw = []
        for c in cnts:
            bx, by, bw, bh = cv2.boundingRect(c)
            a = float(bw * bh)
            if not (roi_area * 0.012 <= a <= roi_area * 0.92):
                continue
            # Canny 出来的是「边线」，轮廓面积没有意义（空心框 fill 接近 0）。
            # 改判「四条边上真的有边」，这才是矩形卡片该有的样子。
            if self._frame_edge_score(e, (bx, by, bw, bh)) < 0.45:
                continue
            # 一排卡片常被边缘线连成一个大长条 → 按内部缝隙切开再看
            for part in self._split_by_gaps(g, (bx, by, bw, bh)):
                px, py, pw, ph = part
                pa = float(pw * ph)
                if not (roi_area * 0.012 <= pa <= roi_area * 0.50):
                    continue
                if not (0.32 <= pw / max(ph, 1) <= 6.0):
                    continue
                raw.append((px + x1, py + y1, pw, ph, pa))
        if len(raw) < 2:
            return []
        med = float(np.median([r[4] for r in raw]))
        same = sorted([r for r in raw if abs(r[4] - med) / med <= 0.35],
                      key=lambda r: -r[4])[:4]
        if len(same) < 2:
            return []

        def centers(bs, horiz):
            # 横排按 x 排、竖排按 y 排，返回主轴中心与另一轴中心
            if horiz:
                return sorted([b[0] + b[2] / 2.0 for b in bs]), [b[1] + b[3] / 2.0 for b in bs]
            return sorted([b[1] + b[3] / 2.0 for b in bs]), [b[0] + b[2] / 2.0 for b in bs]

        def evenly(bs):
            """同组框必须等距、等宽：max间距/min间距 < 2.2，宽度差 < 30%。"""
            if len(bs) < 2:
                return False
            ws = [b[2] for b in bs]
            if (max(ws) - min(ws)) / max(max(ws), 1) > 0.30:
                return False
            if len(bs) < 3:
                return True
            for horiz in (True, False):
                main, _ = centers(bs, horiz)
                gaps = [main[i + 1] - main[i] for i in range(len(main) - 1)]
                if min(gaps) > 0 and max(gaps) / min(gaps) < 2.2:
                    return True
            return False

        for horiz in (True, False):
            main, cross = centers(same, horiz)
            span_main, span_cross = main[-1] - main[0], max(cross) - min(cross)
            if horiz:
                ok_shape = span_cross < 0.14 * (y2 - y1) and span_main > 0.12 * (x2 - x1)
            else:
                ok_shape = span_cross < 0.14 * (x2 - x1) and span_main > 0.12 * (y2 - y1)
            if ok_shape and evenly(same):
                out = []
                for b in same:
                    out.append({"cx": b[0] + b[2] / 2.0, "cy": b[1] + b[3] / 2.0,
                                "w": b[2], "h": b[3], "area": b[4], "horiz": horiz})
                return out
        return []

    @staticmethod
    def _frame_edge_score(edge_img, box, band=3):
        """这个框的四条边上到底有没有线。返回四条边中最差那条的覆盖率（0~1）。

        Canny 图里一张实心卡片只剩边线，所以不能看「轮廓面积」，
        要看「上/下/左/右四条边是不是真的画着线」。
        贴着 ROI 边界的边不算（卡片被截掉时那条边本来就没有线）。
        """
        x, y, w, h = box
        if w < 8 or h < 8:
            return 0.0
        hh, ww = edge_img.shape[:2]
        band = max(2, min(band, h // 4, w // 4))
        sides = []
        if y > 1:
            sides.append(edge_img[y:y + band, x:x + w])
        if y + h < hh - 1:
            sides.append(edge_img[y + h - band:y + h, x:x + w])
        if x > 1:
            sides.append(edge_img[y:y + h, x:x + band])
        if x + w < ww - 1:
            sides.append(edge_img[y:y + h, x + w - band:x + w])
        if not sides:
            return 0.0
        return min(float((s > 0).mean()) for s in sides)

    @staticmethod
    def _split_by_gaps(gray, box, min_frac=0.15):
        """把一个「长条」候选按内部暗缝切成几块。

        相邻卡片之间的背景缝在灰度投影上是一个低谷；被边缘线连成一排的三张卡，
        外接矩形是一个宽条，切完就变回三张。返回 [(x, y, w, h)]（ROI 内坐标）。
        """
        import numpy as np
        x, y, w, h = box
        if w <= 2 or h <= 2:
            return [box]
        sub = gray[y:y + h, x:x + w]
        if sub.size == 0:
            return [box]
        wide = w >= h
        prof = sub.mean(axis=0 if wide else 1).astype(float)
        n = len(prof)
        if n < 12:
            return [box]
        lo, hi = float(prof.min()), float(prof.max())
        if hi - lo < 8:                       # 没起伏 → 就是一块，别切
            return [box]
        thr = lo + (hi - lo) * 0.45
        # 找连续「暗缝」段（比阈值低）
        segs, start = [], None
        for i, v in enumerate(prof):
            if v <= thr and start is None:
                start = i
            elif v > thr and start is not None:
                segs.append((start, i))
                start = None
        if start is not None:
            segs.append((start, n))
        # 只留「不在两端、且有点宽度」的缝
        cuts = [(a, b) for a, b in segs if a > 0 and b < n and (b - a) >= max(3, int(n * 0.01))]
        if not cuts:
            return [box]
        bounds, prev = [], 0
        for a, b in cuts:
            if a - prev > n * min_frac:
                bounds.append((prev, a))
            prev = b
        if n - prev > n * min_frac:
            bounds.append((prev, n))
        if len(bounds) < 2:
            return [box]
        out = []
        for a, b in bounds:
            if wide:
                out.append((x + a, y, b - a, h))
            else:
                out.append((x, y + a, w, b - a))
        return out

    def _pick_box_by_pos(self, boxes):
        """图形框的位置规则：横排选最右、竖排选最上（玩家 2026-11-28）。"""
        if boxes[0]["horiz"]:
            return max(boxes, key=lambda b: b["cx"]), "横排→最右"
        return min(boxes, key=lambda b: b["cy"]), "竖排→最上"

    def _do_pick_by_boxes(self, frame, tag="选项"):
        """认不出内容的三选一：靠图形找框，按位置点。返回 True=点了。"""
        boxes = self._find_card_boxes(frame)
        if len(boxes) < 2:
            return False
        box, why = self._pick_box_by_pos(boxes)
        self._shot(frame, f"{tag}_box")
        self.log_info(f"[图形{tag}] 认出 {len(boxes)} 个框"
                      f"（{'横排' if boxes[0]['horiz'] else '竖排'}）→ {why}"
                      f" @({box['cx']:.0f},{box['cy']:.0f})")
        self.click(box["cx"], box["cy"])
        return True

    def _do_pretrain(self, items, frame):
        """赛前准备：先翻过新版「雪原环境影响」教程弹窗，再一律跳过比赛。"""
        # 2026-12-24 大更新：赛前准备会弹 3 页「雪原环境影响」教程，
        # 教程期间「跳过比赛」是灰的，底部只有「下一页」可点。
        it = self._find(items, ["下一页"])
        if it:
            self._pretrain_n = 0
            self._click_btn(it, "[赛前教程-下一页]", frame)
            return True
        # 2026-12-25 实跑（第7周 周日 决赛）：「跳过比赛」被 OCR 读成「跳过北赛」，
        #   而且这一场根本不让跳（连点 15 步画面不动）→ 点两次没反应就改点「前往比赛」，
        #   进入战斗画面后由 _do_match_live 狂点左下角快进。
        go = self._find(items, ["前往比赛"])
        skip = self._find(items, ["跳过比赛"]) or self._find(items, ["跳过"])
        n = getattr(self, "_pretrain_n", 0)
        if skip and not (go and n >= 2):
            self._pretrain_n = n + 1
            self._click_btn(skip, "[跳过比赛]", frame)
            return True
        if go:
            self._pretrain_n = 0
            self._click_btn(go, "[前往比赛-跳过无效改打]" if skip else "[前往比赛-兜底]", frame)
            return True
        if skip:
            self._pretrain_n = n + 1
            self._click_btn(skip, "[跳过]", frame)
            return True
        self.log_warning("赛前准备页没找到「下一页/跳过比赛」，点屏幕中间")
        self.click_relative(0.5, 0.5)
        return True

    def _do_next(self, page):
        """通用「点下一步推进」：优先主按钮，其次点屏幕中间。"""

        def handler(items, frame):
            if self._click_confirm(items, frame):
                return True
            self.log_info(f"{page}：没有可点的主按钮，点屏幕中间推进")
            self.click_relative(0.5, 0.5)
            return True

        return handler

    def _do_gain_continue(self, items, frame):
        """「恭喜获得」奖励汇总页：没读到「下一步」时点右下角继续位，不要点正中。

        2026-12-25 15:04 实跑（第 2 轮结算）：屏幕正中正好落在奖励条目上
        （冰岚结晶 剩余 1250pt）→ 弹「道具详情」→ 关掉又回来 → 再点正中又弹，
        来回 8 次空转约 30 秒。这里读得到按钮就点按钮，读不到就点「下一步」
        该在的位置（右下角 0.885,0.925），绝不碰中间奖励条目。
        """
        if self._click_confirm(items, frame):
            return True
        self.log_info("恭喜获得：没读到按钮 → 点右下角继续位（避开正中奖励条目）")
        self.click_relative(0.885, 0.925)
        return True

    def _do_click_anywhere_close(self, items, frame, name="弹层"):
        """「点击任意区域关闭」类弹层（获得奖励 / 道具详情）：只点左下角落。

        玩家 2026-12-25 15:30：「识别到点击任意区域关闭，就去点角落，点中间容易进入查看
        道具的页面」。实拍 logs/ocr_now/152934.png：「获得奖励」弹层中间摆着 2 个奖励图标
        （20/380）+ 底部「点击任意区域关闭」，点图标会弹「道具详情」，关掉后弹层还在 →
        再点图标 → 死循环。固定点左下空白角 (0.06,0.88)：远离奖励图标/道具条目/右下角
        （右下角还常有向日葵远程控制浮窗，不能点）。
        """
        self.log_info(f"[{name}] 点击任意区域关闭 → 点左下角落 (0.06,0.88)")
        self.click_relative(0.06, 0.88)
        return True

    def _card_gold_ratio(self, frame, cx):
        """候选卡卡面上半部的金黄色占比。

        玩家 2026-12-12：「比赛后三选一技能，先选金色技能」。
        金色卡整块卡面上半部是橙黄渐变，普通卡是蓝白。实测（1936x1119 截图，
        见 logs/survey_cardtry.png 全金 / survey_cardsel.png 全蓝）：
          金色卡 cx 条带(y 0.22~0.40h, x±0.09w) 金色占比 ≈0.86
          普通卡 同区域 ≈0.02
        HSV 阈值 (10,80,100)~(45,255,255)，与器材页金色判据一致。
        """
        h, w = frame.shape[:2]
        x0 = max(int(cx - 0.09 * w), 0)
        x1 = min(int(cx + 0.09 * w), w)
        y0, y1 = int(0.22 * h), int(0.40 * h)
        if x1 <= x0 or y1 <= y0:
            return 0.0
        roi = frame[y0:y1, x0:x1]
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (10, 80, 100), (45, 255, 255))
        return float(mask.mean()) / 255.0

    def _do_action_card(self, items, frame):
        """得分行为卡：**必须先选卡**，没选卡时「确定」是灰的，点了没反应。

        实测（22:13 卡住那一屏）：三张卡 耐力恢复/扎稳打/无惧重围，右下角「确定」灰色。
        之前不判颜色直接点「确定」，于是在这页空转 8 次停下。
        """
        h, w = frame.shape[:2]
        joined_all = " ".join(it["t"] for it in items)
        # 2026-11-23 15:40 实跑：行为卡页顶部「请选择1个技能」**选完卡也不消失**，
        # 右下「确定」按钮一直黄。所以既不能只看颜色点确定（没选卡点了没用），
        # 也不能只看标题一直选卡（选完卡还选 → 连 15 步不变）。
        # 用 card_pick_pending 在两个动作间交替：选一次卡 → 下一轮点一次确定。
        pick_pending = getattr(self, "card_pick_pending", False)
        ok = self._find(items, ["确定", "确认"], exact=True)
        if ok and pick_pending:
            self.card_pick_pending = False
            spot = self._yellow_btn_center(frame, ok)
            if spot:
                self.log_info(f"点击「确定」@({int(spot[0])},{int(spot[1])}) [选卡后确定]")
                self.click(spot[0], spot[1])
            else:
                self._click_item(ok, "[确定行为卡]")
            return True
        # 有些屏（注册球员详情）没有「确定」，只有「下一步」
        nxt = self._find(items, ["下一步"], exact=True)
        if nxt and not ok:
            self._click_item(nxt, "[行为卡-下一步]")
            return True

        skip = ("OFF", "详细", "通用", "得分手", "防守者", "中锋", "大前", "小前", "控卫", "分卫",
                "能力详情", "行为卡")
        # 2026-11-23 16:00 实跑：顶部 y≈0.25h 有「已装备行为卡」展示（如「无惧重围★★」），
        # 和候选卡同名。旧筛选 0.12~0.80 把它当候选，next() 取第一个 → 点卡面算到屏幕顶。
        # 真正的候选卡名标签在 y≈0.44h（实测 cy≈496/1119），收紧到 0.38~0.62 排除顶部展示。
        cards = [it for it in items
                 if 0.38 < it["cy"] / h < 0.62
                 and 2 <= len(it["t"]) <= 8
                 and it["t"] not in skip
                 and not re.match(r"^[\d/\.\+%★]+$", it["t"])]
        if not cards:
            self.log_warning(f"行为卡页没找到可选项，文字: {[i['t'] for i in items][:14]}")
            self.click_relative(0.5, 0.5)
            return True
        # 行为卡偏好读 strategy.yaml → behavior_card.prefer（P2 前写死在这里）
        bc = self._tuning().get("behavior_card") or {}
        prefer = [str(x) for x in (
            bc.get("prefer") or ["无惧重围", "看破擅长", "看破", "得分手"])]
        gold_th = float(bc.get("gold_threshold") or 0.5)
        # 玩家 2026-12-12：比赛后三选一技能，**先选金色卡面**。
        # 判据：卡面上半部金黄色占比（金色≈0.86 / 普通≈0.02，阈值 0.5）。
        # 金色卡之间再按 prefer 关键词排；一张金色都没有才退回纯 prefer。
        gold_cards, plain_cards = [], []
        for c in cards:
            ratio = self._card_gold_ratio(frame, c["cx"])
            self.log_info(f"行为卡候选「{c['t']}」@cx={int(c['cx'])} 金色占比 {ratio:.2f}")
            (gold_cards if ratio >= gold_th else plain_cards).append(c)
        pool = gold_cards or plain_cards

        # 2026-12-15 玩家：金色卡之间「优先不要加威力的」（进攻技卡威力提升 / 防守速卡威力提升）。
        # 只在金色池里过滤：池里有非威力卡时把威力卡踢掉；全是威力卡就别踢（否则空池）。
        # 非金色池不过滤，保持老行为。
        avoid = [str(x) for x in (bc.get("avoid_keywords") or [])]
        if gold_cards and avoid:
            non_avoid = [c for c in gold_cards if not any(k in c["t"] for k in avoid)]
            if non_avoid:
                self.log_info(f"金色卡里有非威力项，排除威力提升卡："
                              f"{[c['t'] for c in gold_cards if c not in non_avoid]}")
                pool = non_avoid

        def _prefer_rank(c):
            # 2026-12-24 实跑：配置写「掌落无声+」（带加号），卡面 OCR 读出来是「掌落无声」
            # （没有加号）→ 旧的 `p in c["t"]` 永远不命中，偏好榜首形同虚设，
            # 只能靠 min() 取列表第一个凑巧选中。比较时两边都去掉 +/＋ 再匹配。
            ct = (c["t"] or "").replace("+", "").replace("＋", "")
            for i, p in enumerate(prefer):
                pt = str(p).replace("+", "").replace("＋", "")
                if pt and pt in ct:
                    return i
            return len(prefer)

        best = min(pool, key=_prefer_rank)
        self.log_info(f"行为卡选择：金色 {len(gold_cards)} 张 / 普通 {len(plain_cards)} 张 → "
                      f"选「{best['t']}」")
        # 注意：OCR 读到的是卡片上的「名称标签」（约在卡面图下方，y≈0.46h），标签本身点不动。
        # 2026-11-23 15:41 实跑修正：旧代码往下偏移(y+0.2h≈0.66h)点到了卡片下方空白，
        # 连点 15 次没反应；真正的卡面图在标签**上方**（y≈0.25h），往上偏移才选中。
        x = best["cx"]
        # 卡名标签 cy≈0.44h，卡面图中心约在其上方 0.16h（实测 496-180≈316）。
        # 旧值 h*0.22 偏移过大再被下限压到 0.12h，点到屏幕顶。
        y = max(best["cy"] - h * 0.16, h * 0.20)
        self.log_info(f"选行为卡「{best['t']}」→ 点卡面 @({int(x)},{int(y)})")
        self.click(x, y)
        self.card_pick_pending = True    # 下一轮直接点确定，别再重复选卡
        self.sleep(0.8)
        return True

    def _do_egg_select(self, items, frame):
        """扭蛋三选一：只买目标关键词（笔记继承），且价格不超上限。"""
        kw = str(self.config.get("扭蛋目标关键词") or "笔记,继承").split(",")
        kw = [k.strip() for k in kw if k.strip()]
        cap = int(self.config.get("扭蛋最高价") or 120)

        # ===== 探笔记（玩家 2026-11-23 21:01 确认）=====
        # 步行街扭蛋三选一里出现【笔记 / 继承】才算有笔记：
        #   有 → 选它（笔记 > 训练）；
        #   没有 → 两级右上角返回回每日页，当天照常训练（探笔记不消耗行动）。
        if self.trip_probe_back >= 2:
            joined = " ".join(i["t"] for i in items)
            hits = [k for k in ("笔记", "继承") if k in joined]
            week, day = self._read_week(items)
            self._audit_save(week, day, "NOTE_EGG", frame,
                             f"[探笔记] 步行街扭蛋三选一\n"
                             f"OCR：{[i['t'] for i in items]}\n"
                             f"命中【笔记/继承】：{hits or '无'}\n")
            # 2026-11-26 修：以前这里写 `if not hits or self.notes_done:`，两种情况共用
            # 同一句「没有笔记」的日志。而主循环曾经只要画面上出现「笔记继承」四个字就把
            # notes_done 置 True（那四个字本来就印在扭蛋选项上），于是一出现笔记就被判成
            # 「本轮已拿过」而退回 —— 11-24 11:20:59、11-25 14:36:42 两次机会全放掉了，
            # 日志还骗人写「没有「笔记/继承」」。现在拆成两条，日志各说各的实话。
            if not hits:
                opts = [i["t"] for i in items if 0.2 < i["cy"] / frame.shape[0] < 0.55][:6]
                self.log_info(f"[探笔记] 扭蛋三选一没有「笔记/继承」→ 两级右上角退回，回每日页走训练"
                              f"｜选项 {opts}")
                self.trip_probe_back = 1
                return self._leave_top_right(items, frame, "[退第1层 扭蛋页→出行页]")
            if self.notes_done:
                self.log_warning(f"[探笔记] 扭蛋里有 {hits}，但本轮已经拿过笔记 → 不买，退回走训练")
                self.trip_probe_back = 1
                return self._leave_top_right(items, frame, "[本轮已拿过笔记]")
            # 计数改到「真正买成功」那一刻（末尾 notes_done=True 处），
            # 否则摘要里的「拿到笔记 N 次」其实是「命中 N 次」，会虚高。
            self.log_info(f"[探笔记] 命中 {hits} → 准备选笔记扭蛋")
            self.trip_probe_back = 0   # 走正常购买流程，不用退回

        if self.notes_done:
            self.log_info("本轮已经拿过笔记继承，这次不买")
            return self._leave_top_right(items, frame, "[已拿过笔记]")

        cands = [it for it in items if any(k in it["t"] for k in kw)]
        cands = [c for c in cands if 0.2 < c["cy"] / frame.shape[0] < 0.55]
        if not cands:
            self.log_info(f"三个扭蛋里没有「{kw}」，跳过不买")
            # 2026-11-24 10:10 复盘：这里曾经被我改成「退不出去就强制买最便宜」——
            # 是错的。真实原因是**点击被上层窗口截走**（WorkBuddy 覆盖层压住游戏右上角），
            # 不是弹窗退不出去。玩家指出「右上角可以退出，昨天教过」并实测确认：
            # 置顶游戏后点 ↩ 画面变化 26%，弹窗正常关闭。所以这里只负责退，不负责买。
            if not self._leave_top_right(items, frame, "[无目标扭蛋]"):
                self.log_warning("[扭蛋] 这次没退出去（多半是点击被挡），下一步重试；不买")
            return True

        best = cands[0]
        price = None
        for it in items:
            if abs(it["cx"] - best["cx"]) < frame.shape[1] * 0.12 and it["cy"] > best["cy"]:
                n = _num(it["t"])
                if n and 0 <= n <= 999 and ("/" not in it["t"]):
                    price = n
                    break
        self.log_info(f"选中扭蛋「{best['t']}」，价格 {price}，上限 {cap}")
        if price is not None and price > cap:
            self.log_warning(f"价格 {price} 超过上限 {cap}，放弃")
            return self._leave_top_right(items, frame, "[超上限]")

        self._click_item(best, "[扭蛋目标]")
        self.sleep(self.config.get("等待秒数"))
        f2 = self._frame()
        if f2 is None:
            return True
        self._click_confirm(self._texts(f2), f2)
        self.notes_done = True
        self.stat["note"] += 1
        self.log_info(f"[探笔记] 已买下「{best['t']}」（本轮第 {self.stat['note']} 次拿到笔记）")
        return True

    def _do_egg_machine(self, items, frame):
        """超级扭蛋机：点机器上的黄色投币按钮，否则退出。

        2026-12-25 实跑（frame_0083）：旧版点的是标题文字「超级扭蛋机」@(789,144)——
        标题根本不在按钮热区里，只是侥幸点中了机器本体。改点机器右下那颗黄色大按钮
        （截图里约在 (0.57, 0.78)），找不到黄块再退回标题文字。
        """
        if frame is not None:
            try:
                h, w = frame.shape[:2]
                x1, y1 = int(w * 0.42), int(h * 0.55)
                x2, y2 = int(w * 0.75), int(h * 0.95)
                sub = frame[y1:y2, x1:x2]
                if sub.size:
                    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
                    m = cv2.inRange(hsv, np.array([18, 110, 170]), np.array([38, 255, 255]))
                    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
                    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                    if cnts:
                        c = max(cnts, key=cv2.contourArea)
                        if cv2.contourArea(c) >= 1500 and cv2.moments(c)["m00"] > 0:
                            M = cv2.moments(c)
                            bx = x1 + M["m10"] / M["m00"]
                            by = y1 + M["m01"] / M["m00"]
                            self.log_info(f"点击「超级扭蛋机」黄色按钮 @({int(bx)},{int(by)}) [进入扭蛋选择]")
                            self.click_relative(bx / w, by / h)
                            return True
            except Exception:
                pass
        it = self._find(items, ["扭蛋"])
        if it:
            self._click_item(it, "[进入扭蛋选择-退回标题文字]")
            return True
        return self._leave_top_right(items, frame, "[扭蛋机无可抓]")

    TRIP_NAMES = ["散步", "划船", "野餐", "公园", "游戏厅", "餐厅", "步行街", "休息", "发呆",
                  # 2026-12-24 大更新新地图（实拍 123127.png）：四张地点卡
                  # + 湖边步道子页（后山鹿道/雾湖泛舟/雪见便当，玩家 12-24 口述：周日点
                  #   湖边步道 → 右侧「雪见便当」= 吃便当 +90 精力）
                  "林中小屋", "湖边步道", "渔港食堂", "商业街", "后山鹿道", "雾湖泛舟", "雪见便当"]
    TRIP_FALLBACK = ["商业街", "步行街", "湖边步道", "公园", "散步", "野餐", "划船", "餐厅", "雪见便当"]
    # 公园子页的兜底顺序。玩家 2026-11-23：「周日的休息指的就是去公园」——
    # 休息日的唯一目的就是把精力补回来，所以标签读不到数值时也要先挑野餐（大量恢复），
    # 而不是按地点顺序挑散步。原表是 公园>散步>野餐>划船，进子页后会把散步排到野餐前。
    PARK_FALLBACK = ["野餐", "划船", "散步"]
    GAIN_KEYS = ("精力", "属性", "零用钱", "金钱", "笔记")

    # OCR 吞掉数字时（只留「精力++」/「精力+」），按加号个数还原档位。
    # 单加＝小档，双加＝大档。数值是实测出来的常见档位，不是拍脑袋的权重。
    # 内置兜底值；正常从 strategy.yaml → event.keywords / symbol_gain 读。
    SYMBOL_GAIN = {"精力": (30, 70), "属性": (20, 40)}

    def _event_cfg(self):
        """event 段配置（代码只读这里，改 yaml 就能换优先级）。"""
        return (self._tuning().get("event") or {}) if hasattr(self, "_tuning") else {}

    def _keywords(self, tier_name):
        """某一档的关键词；没配就用内置兜底（保证老配置不会因为缺键而崩）。"""
        cfg = self._event_cfg()
        kw = (cfg.get("keywords") or {}).get(tier_name)
        if kw:
            return [str(k) for k in kw]
        fallback = {"笔记": ("笔记",), "技能": ("技能", "专属", "绝技"),
                    "精力": ("精力",),
                    "属性": ("属性", "体能", "运控", "意识", "弹跳", "防守", "投射"),
                    "零用钱": ("零用钱", "金钱", "金币", "资金", "现金")}
        return list(fallback.get(tier_name, ()))

    def _tier_index(self, name):
        """档位名在 event.priority 里的序号（越靠前越高）。没配的档排最后。"""
        priority = [str(x) for x in (self._event_cfg().get("priority") or
                                     ["笔记", "技能", "精力", "属性", "零用钱"])]
        return priority.index(name) if name in priority else len(priority)

    def _gain(self, text, key):
        """从「精力+70」「精力++」「属性+30」里取增益数值。

        玩家 2026-11-23 强调：局内精力只能靠事件和公园补，
        所以 +70 那档 > +30 那档，必须按数值选，不能只看有没有「精力」二字。

        2026-11-23 06:43 补：OCR 经常把数字吃掉，只剩「精力++」/「精力+」。
        原来这里一律返回 1 —— 于是 +70 档和 +30 档打平，打分靠坐标决胜负，
        玩家看到的就是「差 21 点却挑了 +70」。现在按加号个数还原成 30/70。
        """
        t = (text or "").replace("＋", "+").replace(" ", "")
        m = re.search(rf"{key}\s*\+\s*(\d+)", t)
        if m:
            return int(m.group(1))
        m2 = re.search(rf"{key}(\++)", t)
        if m2:
            pair = (self._event_cfg().get("symbol_gain") or {}).get(key)
            small, big = (int(pair[0]), int(pair[1])) if pair and len(pair) >= 2 \
                else self.SYMBOL_GAIN.get(key, (1, 2))
            return big if len(m2.group(1)) >= 2 else small
        return 0

    def _gap(self):
        """局内精力还差多少到顶。读不到时按 999 处理（当作缺口很大）。"""
        if self.stamina is None:
            return 999
        return max(0, (self.stamina_max or 130) - self.stamina)

    SKILL_WORDS = ("技能", "专属", "绝技")
    ATTR_WORDS = ("体能", "运控", "意识", "弹跳", "防守", "投射", "属性")

    def _reward_key(self, text):
        """统一的奖励优先级，顺序读 strategy.yaml → event.priority。

        返回 (tier, eff, at, money)：
          tier = N - priority.index(档位名)  （排在 priority 第一项的最高）
          eff  = 实际能吃进精力条的点数（**超出上限的部分不算**）
          at   = 属性点数

        「未溢出」是玩家 2026-11-23 06:43 专门点出来的：精力只差 21 时，
        +70 和 +30 都只能吃进 21，多出来的 49 白扔 —— 这时该选顺带加属性的 +30。
        以前直接拿标签原始数值当收益（+70 永远赢），所以才会挑错。

        P2 前这里写死 5 档、yaml 只写 3 档，两边对不上；现在代码只读配置。
        """
        t = (text or "").replace("＋", "+").replace(" ", "")
        cfg = self._event_cfg()
        priority = [str(x) for x in (cfg.get("priority") or
                                     ["笔记", "技能", "精力", "属性", "零用钱"])]
        # tier = 排在它后面的档数：默认 5 档时 笔记4/技能3/精力2/属性1/零钱0，
        # 与 P2 之前的编号完全一致（出行页有 key[0] < 3 这类判断依赖它）。
        highest = len(priority)

        if re.search(r"\d+\s*%", t) and bool(cfg.get("reject_probability", True)):
            return (0, 0, 0, 0)      # 概率型奖励一律不要

        # 按配置顺序逐档匹配：越靠前 tier 越高
        for name in priority:
            if any(k in t for k in self._keywords(name)):
                tier = highest - 1 - priority.index(name)
                if name == "精力":
                    gap = self._gap()
                    st = self._gain(t, "精力")
                    if st <= 0:
                        # 2026-12-24 实跑：同页有「随机属性上限+100」「恢复精力」「获得零用钱」
                        # —— 带数字的选项触发数值打分，而「恢复精力」没写数字，旧逻辑算成 0，
                        # 直接输给属性档。按 symbol_gain 的小档（默认 30）兜底估值，
                        # 让 精力 > 属性 的配置优先级仍然生效；精力已满时下面 eff<=0 照样跳过。
                        pair = (cfg.get("symbol_gain") or {}).get("精力")
                        try:
                            st = int(pair[0]) if pair and len(pair) >= 2 \
                                else int(self.SYMBOL_GAIN.get("精力", (30, 70))[0])
                        except (TypeError, ValueError):
                            st = 30
                    at = self._gain(t, "属性")
                    if not at and any(k in t for k in self._keywords("属性")):
                        at = 1
                    eff = min(st, gap) if gap > 0 else 0
                    if eff <= 0:     # 精力已满 → 这档没意义，继续看后面的档
                        continue
                    return (tier, eff, at, 0)
                if name == "属性":
                    at = self._gain(t, "属性")
                    return (tier, 0, max(1, at), 0)
                return (tier, 0, 0, 0)

        # 没匹配到任何档：至少把「零用钱」认出来（它可能不在 priority 里）
        if any(k in t for k in self._keywords("零用钱")):
            return (0, 0, 0, 1)
        return (0, 0, 0, 0)

    def _key_value(self, key):
        """把 _reward_key 的元组压成一个数值，方便沿用旧的「取最大值」写法。

        档间分差读 event.score_step（默认 10000），保证高 tier 永不被低 tier 的数值翻盘。
        """
        tier, eff, at, money = key
        step = int(self._event_cfg().get("score_step") or 10000)
        return tier * step + eff * 10 + at + money * 0.1

    def _near_text(self, items, anchor, frame, keys=GAIN_KEYS):
        """取某个按钮/卡片附近的收益文字（同一张卡里，上下 10% 屏高、左右 20% 屏宽）。"""
        h, w = frame.shape[:2]
        out = []
        for it in items:
            if it is anchor:
                continue
            if abs(it["cx"] - anchor["cx"]) > w * 0.20:
                continue
            if abs(it["cy"] - anchor["cy"]) > h * 0.10:
                continue
            if any(k in it["t"] for k in keys):
                out.append(it["t"])
        return " ".join(out)

    def _excluded_place(self, text):
        """规则里明确不去的出行地点。

        默认排除：游戏厅（进去就是拼图小游戏）；林中小屋（2026-12-25 玩家：它是「自动训练」，
        花 60/80 金币自动打一局拼图碎片，周日该走 湖边步道 → 中间雾湖泛舟/右边雪见便当）。
        """
        raw = str(self.config.get("排除地点") or "")
        words = [x.strip() for x in re.split(r"[,，、\s]+", raw) if x.strip()]
        return any(x in text for x in words)

    def _day_key(self, items):
        """今天是谁：'第N周-星期X'，读不到就 None（读不到就不探路，免得不记账反复进出）。"""
        w, d = self._read_week(items)
        return f"{w}-{d}" if (w and d) else None

    def _shop_day_key(self, items):
        """商店的记账键：'第N周-星期X'；星期几读不到就退成 '第N周-?'，周次也读不到才用 '?'。

        玩家 2026-11-28：「他不是根据上新这个字判断要不要进的吗？关星期几什么事啊？」

        对 —— 进店只看两件事「精力 <50」「图标挂新品上市」，跟星期几无关。
        星期几只做两件事：按天记账（一天最多进一次）、判「周日不进店」。
        以前把 `_day_key()` 的结果当成了第一道闸门（None 就直接判不进店），
        结果第 4 周星期一那帧只读到「第4周」、星期几丢了，整天的上新被这条闸门挡掉，
        `_shop_new_badge()` 压根没机会执行。记账字段不该有否决权。
        """
        w, d = self._read_week(items)
        if w and d:
            return f"{w}-{d}"
        if w:
            return f"{w}-?"
        return "?"

    def _shop_day_same(self, stored, now):
        """「今天进过店」的比对：星期几读不到时（转场帧）按同周-?- 算同一天。

        2026-12-25 实跑：周结算后第一帧每日页顶栏 `第6周 星期None`（实际已是第7周周一），
        进店出来下一帧读 `第7周 星期None` —— 两个键一个 `6-?` 一个 `7-?` 对不上，
        同一天进了两次店。规则：当前帧星期几读不到（`N-?`）时，同周就算同一天。
        反过来（账上记的是 `7-?`、当前读到明确的 `7-3`）不能算同一天：那多半是
        转场帧进的店，到了收尾期第 3 天还要再进一次。
        """
        if not stored or not now:
            return False
        if stored == now:
            return True
        sw = stored.split("-", 1)[0]
        nw, nd = now.split("-", 1)
        return sw == nw and nd == "?"

    def _goal_cfg(self):
        """玩家三条终局目标的配置（strategy.yaml → tuning.goal）。"""
        return self._tuning().get("goal") or {}

    def _can_probe_trip(self, day_key):
        """今天还能不能为「看笔记」去点出行。"""
        if self.trip_probe_disabled or not day_key:
            return False
        trip = self._tuning().get("trip") or {}
        # 工作台上的开关：关掉就回到「训练优先」的老顺序（有训练先训练，出行只在精力不够时）
        if not bool(trip.get("probe_notes_first", True)):
            return False
        # 只有指定的星期才探（默认 6/7 = 周六周日）。
        #   目标 ①「每个周六周日都检查有没有笔记」；目标 ②「周一到周六都训练」——
        #   工作日去探笔记要多走 3~5 步，还有「退不回每日页就耽误一天」的风险，
        #   等于拿训练日去换一次探路，不划算。
        days = trip.get("probe_days")
        if days:
            try:
                allow = [int(x) for x in days]
            except Exception:
                allow = None
            if allow is not None and self.weekday is not None and self.weekday not in allow:
                if self.trip_probe_done != day_key:
                    self.trip_probe_done = day_key      # 记成今天不探，免得每帧重复判断
                    self.log_info(f"星期{self.weekday} 不探笔记（只在 {allow} 探）→ 直接训练")
                return False
        if self.trip_probe_done == day_key:
            return False
        # 点了「出行」但还停在每日页 = 点击没生效（最常见是被 FLUTTERVIEW 盖住）。
        # 不能当成探完，最多再试 3 次；3 次都不行才放弃今天（宁可少探，也别空转）。
        if getattr(self, "trip_probe_retry", 0) >= 3:
            if getattr(self, "_trip_giveup_logged", None) != day_key:
                self._trip_giveup_logged = day_key
                self.log_warning(f"[探笔记] 连续 {getattr(self, 'trip_probe_retry', 0)} 次"
                                 f"点「出行」都没进页面 → 今天放弃探笔记，按原规则训练")
            return False
        return True

    def _shop_new_badge(self, items, frame=None, shop=None):
        """商店图标右上角挂着「新品上市」橙色标签 = 这家店上新了。

        玩家 2026-11-27 给的真图：标签是橙色圆角底 + 白字「新品上市」，
        OCR 整段读得出来（score 1.00），位置在商店图标右上、商店文字框上方约 2.8 个字高。
        以前按英文字母 NEW 去找，所以一整轮 20+ 个游戏日一次都没命中。

        判据：文字落在商店文字框上方 1.2~4.2 个字高、左右 3.0 个字宽内，
        且含「新品」/「上市」/「上新」（OCR 偶尔读成「上币」）→ 算上新。
        """
        if shop is None and frame is not None:
            shop = self._shop_button(items, frame)
        if not shop:
            return None
        hh = max(float(shop["b"].height), 8.0)
        near = []
        for it in items:
            t = re.sub(r"\s+", "", it["t"] or "")
            if not t:
                continue
            dy = it["cy"] - shop["cy"]
            if not (-4.2 * hh < dy < -1.2 * hh):
                continue
            if abs(it["cx"] - shop["cx"]) > 3.0 * hh:
                continue
            near.append(f"{it['t']}@({int(it['cx'])},{int(it['cy'])})")
            if any(k in t for k in ("新品", "上新", "上市", "上币")):
                self.log_info(f"商店图标挂着「{it['t']}」@({int(it['cx'])},{int(it['cy'])})"
                              f"｜商店@({int(shop['cx'])},{int(shop['cy'])}) → 上新")
                return "ocr"
        # 没判成也要留候选，方便日后 OCR 漏字时补判据（120 秒最多一打）。
        if near and getattr(self, "_shop_new_near_at", 0) + 120 < time.time():
            self._shop_new_near_at = time.time()
            self.log_info(f"商店上方候选（未判成新品上市）：{near}"
                          f"｜商店@({int(shop['cx'])},{int(shop['cy'])})")
        return None

    def _want_shop(self, items, frame=None, shop=None):
        """今天要不要进商店看一眼。

        商店现在不只买精力药了 —— 摇摆饮料 / 器材手册 / 0 元馈赠都值得买。
        但每天都绕一趟要白烧 2~3 步，所以只在两种时候进：
          1) 精力 < 50：缺精力，进去把牛奶 / 饮料按规矩补上；
          2) 商店图标挂着「新品上市」标签 = 上新（见 _shop_new_badge）。
        按天记账，一天最多进一次，避免每日页 ↔ 商店来回打转。
        买过几件不影响进店 —— `max_buy_per_run` 是**一次进店**的上限（见 _do_shop）。

        **周日一律不进**（玩家 2026-11-23）：周日去公园就能把精力回满，
        这时候再买精力药纯属溢出浪费钱。配置 shop.skip_weekdays: [7] 可改。
        **周六进店但不囤精力药**（玩家 2026-11-27）：除非精力 <10，次日公园就能补。
        """
        shop_cfg = self._tuning().get("shop") or {}
        if not self.config.get("商店自动购买", True):
            return self._shop_verdict(items, False, "配置里关了「商店自动购买」")
        # 记账键：星期几读不到只影响「一天最多进一次」的精度，**不影响要不要进**
        # （玩家 2026-11-28：「关星期几什么事啊」，见 _shop_day_key 注释）
        day = self._shop_day_key(items)
        _, wd_read = self._read_week(items)
        if self.shop_day is not None and self._shop_day_same(self.shop_day, day):
            return self._shop_verdict(items, False, "今天已经处理过（进过店，或按规则跳过）")

        # 玩家 2026-11-23 12:47：「周日就不要去商店了，周日能逛公园回复，
        # 再去商店买精力药不就溢出了」→ 周日（7）默认不进店。
        # 注意 self.weekday 每步都被当前帧覆盖（见主循环），所以这里读不到就是真读不到，
        # 不存在「上一帧的值」可借；不知道星期几就当不知道，**不拿它拦进店**。
        if wd_read is not None:
            self.shop_weekday = wd_read   # 商店页顶栏不一定有「星期X」，先记下来
        skip_days = shop_cfg.get("skip_weekdays", [7])
        if wd_read is not None and wd_read in [int(x) for x in skip_days]:
            self.shop_day = day            # 记成今天已看过，免得每帧重复打日志
            return self._shop_verdict(items, False,
                                      f"星期{wd_read} 不进店：这天靠公园回精力，买精力药会溢出")

        # 玩家 2026-11-28：第 7 周起是收尾期 —— 钱留着也没用了，属性道具能买就买。
        # 「第 7 周第 1 天进一次，第 7 周第 3 天再进一次」，把能加属性的全买光。
        end_week = int(shop_cfg.get("endgame_week", 7))
        wk, _ = self._read_week(items)
        if wk is not None and wk >= end_week:
            force_days = [int(x) for x in (shop_cfg.get("endgame_days") or [1, 3])]
            # 星期几读不到（周结算后的转场帧）时也进一次：这一帧的周次可能是上一周，
            # 记录键先按降级键落账，进店后 `_do_shop` 会用商店页顶栏的周次校正，
            # 配合 `_shop_day_same` 保证同一天不会进第二次（2026-12-25 实跑）。
            if wd_read is None or wd_read in force_days:
                self._shop_enter_reset()     # 新的一次进店：件数/名单/拖拽全部清零
                return self._shop_verdict(
                    items, True,
                    f"第 {wk} 周收尾期（第{wd_read}天）→ 固定进店，把钱花在属性上")

        # 进店只有两条路（玩家 2026-11-27）：精力低（缺精力要补）、图标挂「新品上市」（上新了）。
        st = self.stamina
        if st is None:
            # 每日页刚渲染完那一帧顶栏常读不到精力（实测第 11 步 None、第 12 步才读到 28），
            # 直接拿 999 兜底会把「精力 28 该买药」判成「精力满不买」→ 整天漏进店。
            # 重抓一帧再读一次，仍然读不到才退回 999（宁可少买，不瞎买）。
            self.sleep(0.35)
            f2 = self._frame()
            if f2 is not None:
                items2 = self._texts(f2)
                self._read_stamina(items2, f2, page="每日页")
                if self.stamina is not None:
                    self.log_info(f"[商店] 每日页首帧没读到精力 → 重抓一帧补上："
                                  f"{self.stamina}/{self.stamina_max}")
            st = self.stamina if self.stamina is not None else 999
        below = int(((shop_cfg.get("rules") or {}).get("stamina") or {}).get("when_below", 50))
        if st < below:
            self._shop_enter_reset()     # 新的一次进店：件数/名单/拖拽全部清零
            return self._shop_verdict(items, True, f"精力 {st} < {below}")
        badge = self._shop_new_badge(items, frame, shop)
        if badge:
            self._shop_enter_reset()
            return self._shop_verdict(items, True, "商店图标挂着「新品上市」")
        return self._shop_verdict(items, False, f"精力 {st} ≥ {below}、图标没有「新品上市」")

    def _shop_enter_reset(self):
        """一次新进店：件数、已买类别、试过次数、拖拽开关、**货架名单**全部清零。

        名单（shop_plan_queue）必须清 —— 不清的话下一次进店会照上次的名单点，
        而货架已经换过一批货了（2026-11-29）。
        """
        self.shop_bought_trip = 0
        self.shop_bought_cats = set()
        self.shop_tried_names = {}
        self.shop_drag_off = False       # 新的一次进店：重新允许拖拽翻货架
        self.shop_scan_done = False      # 还没扫这一次的货架
        self.shop_plan_queue = []
        self.shop_plan_pages = 0

    def _shop_verdict(self, items, ok, why):
        """统一的「今天进不进店」出口：结论一变就打一行，同一天同结论只打一次。

        以前每个分支各自 return，不进店时**什么都不打** —— 日志里看不出
        「为什么没进店」，只能靠猜（2026-11-27 玩家要求先做好埋点）。
        """
        day = self._shop_day_key(items)
        st = self.stamina
        key = (day, ok, why)
        if getattr(self, "_shop_verdict_key", None) != key:
            self._shop_verdict_key = key
            self.log_info(f"[商店] {day}｜精力 {st}｜星期{getattr(self, 'shop_weekday', None)}"
                          f"｜{'进店' if ok else '不进店'}：{why}")
        return ok

    def _place_tag(self, n, items, frame):
        """取某个出行地点名附近的全部收益标签（精力+/属性+/笔记 …），按从上到下用空格拼起来。

        2026-12-24 玩家：湖边步道子页「中间是少量精力和属性，右边是大量精力」——
        一张卡上有两行标签（如「精力+30」「属性+20」）。旧版只返回第一行，属性被丢，
        没法按缺口算「中间 vs 右边哪个划算」。现在把周围所有含收益关键字的行都收起来，
        交给 _reward_key 一起解析（它本来就读「精力」+「属性」两个数值）。
        """
        h, w = frame.shape[:2]
        hits = []
        for it in items:
            if it is n or abs(it["cx"] - n["cx"]) >= w * 0.14:
                continue
            if not (0 < it["cy"] - n["cy"] < h * 0.22):
                continue
            t = it["t"].replace("＋", "+")
            if any(k in t for k in self.GAIN_KEYS):
                hits.append((it["cy"], it["cx"], t))
        hits.sort()
        return " ".join(t for _, _, t in hits)

    def _do_trip(self, items, frame):
        """周末出行：笔记 > 训练项 > 未溢出的精力 > 属性 > 零用钱，游戏厅排除。

        精力来源只有事件和公园（玩家 2026-11-23 明确），所以：
          * 精力没满 → 公园里挑能真正吃进精力条的档位；
          * 精力已满 → 补精力不值钱，改挑「属性+」。

        2026-11-23 06:43 玩家实测纠错：精力只差 21 时，脚本挑了「精力+70」，
        而同时存在「精力+30 且属性+」的选项 —— 那 49 点溢出是白扔的。
        现在统一走 `_reward_key`：先把精力按缺口截断，打平再看属性。
        """
        # 断点续跑直接落在出行页（没有经过每日页的「出行」点击）：周六且今天还没探过
        #   → 也按探笔记处理（进商业街看扭蛋），否则会被当成普通出行乱选地点。
        _wk, _wd, _dk = 0, 0, None
        try:
            _wk, _wd = self._read_week(items)
            _dk = self._day_key(items)
            # 2026-12-24 13:10 玩家纠正：周日吃便当的路径是
            #   每日页「出行」→ 出行页点「湖边步道」(精力+) → 子页右侧「雪见便当」(吃便当回精力)；
            #   13:19 实测子页里还有「后山鹿道(零用钱+)」「雾湖泛舟(属性+)」，旧逻辑按标签打分
            #   挑了左边的雾湖泛舟，便当完全没吃到。现在周日对「雪见便当/湖边步道」直接按
            #   满额精力档打分；同时把周日出行页每一屏的文字都存图记下来，便于核对子页文案。
            if _wd == 7:
                sig = tuple(sorted(i["t"] for i in items if i["t"] in self.TRIP_NAMES)) + (len(items),)
                seen = getattr(self, "_sunday_trip_sigs", None)
                if seen is None:
                    seen = self._sunday_trip_sigs = set()
                if _dk and sig not in seen:
                    seen.add(sig)
                    p = self._shot(frame, f"sunday_trip_w{_wk}d{_wd}")
                    self.log_info(f"[周日出行页] 存图 {p}｜文字 "
                                  + str([(i["t"], int(i["cx"]), int(i["cy"])) for i in items]))
            _pdays = [int(x) for x in ((self._tuning().get("trip") or {}).get("probe_days") or [6])]
            if (not self.trip_probe and _dk and self.trip_probe_done != _dk
                    and _wd in _pdays and getattr(self, "trip_probe_retry", 0) < 3):
                self.trip_probe = True
                self.log_info(f"[探笔记] 当前已在出行页（{_dk}）→ 直接按探笔记处理")
        except Exception:
            pass

        # 真的进到出行页 → 本次探笔记才算数（这才是「探过」的定义，见 _do_daily）。
        if self.trip_probe:
            dk = self._day_key(items)
            if dk and self.trip_probe_done != dk:
                self.trip_probe_done = dk
                self.trip_probe_retry = 0
                self.log_info(f"[探笔记] 已进入出行页（{dk}）→ 本次探笔记计为有效")

        # 探笔记的退回流程：从扭蛋三选一退回出行页后，还要再点一次右上角才回每日页。
        if self.trip_probe_back > 0:
            self.trip_probe_back -= 1
            return self._leave_top_right(items, frame, "[退第2层 出行页→每日页]")

        go = self._find(items, ["前往"])
        if go and self._yellow_ratio(frame, go["b"]) > 0.35:
            self._click_item(go, "[出发确认]")
            return True

        if self.trip_picked and self._click_confirm(items, frame):
            self.trip_picked = False
            return True

        h, w = frame.shape[:2]
        gap = self._gap()

        names = [it for it in items if it["t"] in self.TRIP_NAMES]
        banned = [n for n in names if self._excluded_place(n["t"])]
        names = [n for n in names if not self._excluded_place(n["t"])]
        if banned:
            self.log_info(f"排除地点（规则里不去）：{[b['t'] for b in banned]}")
        if not names:
            self.log_warning(f"出行页没有可用地点（可能误判了页面）：{[i['t'] for i in items][:10]}")
            return self._do_unknown(items, frame)

        # ===== 探路：玩家 2026-11-23「出行看有没有笔记，大于训练」=====
        # 这次是每日页为「看笔记」点进来的：扫一遍地点标签
        #   有笔记 → 不退回，走下面的正常打分（笔记 tier 最高，必然排第一）；
        #   没笔记 → 立刻退出回每日页，改走训练。
        if self.trip_probe:
            self.trip_probe = False
            walk = next((n for n in names if n["t"] in ("步行街", "商业街")), None)
            if walk:
                # 玩家 2026-11-23 21:01 确认：笔记不在出行页的地点标签上，而在
                # 「步行街 → 扭蛋三选一」里出现【笔记 / 继承】。步行街标签原文是
                # 「随机增益+」，_place_tag 的 GAIN_KEYS 没收录 → 一直读成空、误判
                # 「没有笔记」，所以旧逻辑从没真的点进过步行街。
                week, day = self._read_week(items)
                self.stat["note_probe"] = self.stat.get("note_probe", 0) + 1
                self.log_info(f"[探笔记] 出行页 → 点进「步行街」看扭蛋三选一（第{week}周 星期{day}）")
                near = [i["t"] for i in items
                        if abs(i["cx"] - walk["cx"]) < 270 and 0 < i["cy"] - walk["cy"] < 240]
                self._audit_save(week, day, "NOTE_WALK", frame,
                                 f"[探笔记] 出行页 → 点进步行街\n"
                                 f"OCR：{[i['t'] for i in items]}\n"
                                 f"步行街附近文字：{near}\n")
                self.trip_probe_back = 2
                self._click_item(walk, "[探笔记-进步行街]")
                return True
            self.log_warning("[探笔记] 出行页没找到「步行街」→ 右上角退回每日页走训练")
            self.trip_probe_back = 1
            return self._leave_top_right(items, frame, "[无步行街-退回]")
        elif self.trip_back_tries > 0 and self._day_key(items) == self.trip_probe_done:
            # 退回失败只放弃今天，不再永久禁用：以前 trip_probe_disabled=True
            # 会让之后所有天（甚至断点恢复后的整局）都不再探笔记。
            self.trip_back_tries = 0
            self.trip_probe_back = 0
            self.log_warning("[探笔记] 退回没成功 → 今天放弃探笔记，按原规则出行")

        best, best_val, best_key = None, -1, None
        for n in names:
            tag = self._place_tag(n, items, frame)
            text = n["t"] + " " + tag
            key = self._reward_key(text)
            # 公园是唯一能大额回精力的入口，精力还有缺口时把它的位次抬到
            # 「任何具体精力档之上、技能之下」—— 进去子页再按同一套规则挑档。
            if n["t"] == "公园" and gap > 10 and key[0] < 3:
                key = (2, max(gap, 999), 0, 0)
            # 2026-12-25 玩家：周日满精力时也要先进「湖边步道」子页（子页中间「雾湖泛舟」= 属性+20）。
            #   顶层「湖边步道」卡只写「精力+」，满精力时被 _reward_key 截成 0 档 → 被顶层
            #   别的卡（如林中小屋「属性+」）压过、进不了子页。顶层的精力只是入口，被截断时
            #   给一个属性档兜底分，进去后子页再按同一套规则挑 中间雾湖泛舟 / 右边雪见便当。
            if n["t"] == "湖边步道" and key[0] == 0:
                key = (1, 0, 1, 0)
            # 2026-12-24 玩家纠正：湖边步道子页和以前的公园子页一样，**不要强制偏好**——
            #   中间「雾湖泛舟」= 少量精力+属性，右边「雪见便当」= 大量精力，按实际精力缺口
            #   交给 _reward_key 统一规划（精力溢出部分不算，打平看属性）。所以这里不写特判。
            val = self._key_value(key)
            self.log_info(f"出行地点「{n['t']}」标签「{tag}」档位{key} → {val:.1f}"
                          f"（精力缺口 {gap}）")
            if val > best_val:
                best, best_val, best_key = n, val, key

        if best is None or best_key is None or best_key[0] == 0:
            # 公园子页（散步/划船/野餐）用单独的顺序：休息日只求把精力补回来
            in_park = all(n["t"] in ("散步", "划船", "野餐", "发呆") for n in names)
            tcfg = self._tuning().get("trip") or {}
            order = ([str(x) for x in (tcfg.get("park_fallback") or self.PARK_FALLBACK)]
                     if in_park else
                     [str(x) for x in (tcfg.get("fallback_order") or self.TRIP_FALLBACK)])
            cand = sorted(names, key=lambda x: order.index(x["t"]) if x["t"] in order else 99)
            best = cand[0]
            self.log_info(f"地点都没读到收益标签，按兜底顺序选「{best['t']}」")
        self._click_item(best, f"[出行-档位{best_key}]")
        self.trip_picked = True
        return True

    def _do_go(self, items, frame):
        """「前往XX」列表：每行旁边标着 精力+X / 属性+X，按同一套优先级挑。

        踩坑：以前这里的处理是「点第一个前往」，于是经常进 +20 精力那档，
        明明右边有 +70 的。公园是主要回精力途径，必须按数值选；
        但数值还要按缺口截断（见 `_reward_key`），否则精力快满时会白扔。
        """
        gos = [it for it in items if it["t"].startswith("前往")]
        if not gos:
            self.click_relative(0.5, 0.5)
            return True
        if len(gos) == 1:
            self._click_item(gos[0], "[前往-唯一]")
            return True

        gap = self._gap()
        best, best_val, best_key = None, -1, None
        for g in gos:
            text = g["t"] + " " + self._near_text(items, g, frame)
            key = self._reward_key(text)
            if "公园" in g["t"] and gap > 10 and key[0] < 3:
                key = (2, max(gap, 999), 0, 0)
            val = self._key_value(key)
            self.log_info(f"「{g['t']}」附近「{text[len(g['t']):].strip()}」"
                          f"档位{key} → {val:.1f}（精力缺口 {gap}）")
            if val > best_val:
                best, best_val, best_key = g, val, key
        self._click_item(best or gos[0], f"[前往-档位{best_key}]")
        return True

    # ---------- 商店 ----------
    # 商品分类：名称关键词 → 类别。类别口径来自 wiki（篮球少女：飞跃巅峰 · 训练流）
    #   值得买：精力饮料 / 特训牛奶（降训练精力消耗）/ 器材暴击（有负面，且只有器材上
    #          站人才买）/ 金色教科书 / 金色属性秘籍 / 表情提升护符 / 老板的馈赠（0 元）
    #   不买：紫色白色杂项、效率等级书（性价比极低）、超过 50 元的回精力道具
    SHOP_CATS = (
        ("free",    ("馈赠", "红包", "免费")),
        # 2026-12-25 玩家：三明治 / 补给箱（买东西中途随机刷出）都可以买，不分周次
        ("random",  ("三明治", "三明冶", "三明志", "补给箱")),
        ("milk",    ("牛奶", "特训")),
        # 「摇摆专属饮料」名字里带「饮料」，必须排在 stamina 之前，否则被当成回精力药
        ("sway",    ("摇摆",)),
        ("manual",  ("器材手册", "器材熟练")),
        ("stamina", ("饮料", "精力", "能量饮")),
        ("crit",    ("暴击",)),
        ("book",    ("教科书", "教材", "等级书")),
        ("stat",    ("秘籍", "属性书", "指南")),
        ("charm",   ("护符", "表情")),
    )
    # 不是商品名的词：数量、上新、按钮、tab、价格单位
    SHOP_NON_ITEM = ("剩余", "上新", "天后", "购买", "关闭", "使用", "比赛",
                     "商店", "能力详情", "元", "零用钱",
                     # 2026-12-24 15:28/15:37 实跑：左侧常驻 NPC 促销气泡的文字被当成
                     # 0 元商品混进计划（「还差9余：」「品就能领免费赠品啦！」），
                     # 点了必然等不到匹配的详情面板，白耗步数。
                     # 注意：别把「补给箱」整个拦掉 —— 「神秘补给箱」本身可能是 0 元的
                     # 赠送商品（玩家 2026-12-24 确认），该按 0 元买下；
                     # 气泡碎片用 _shop_name_bad（标点/口语句首）过滤。
                     "就能领", "免费赠品", "还差", "小礼物", "今天想挑", "光顾",
                     "偷偷告诉你", "再买", "常客")

    def _shop_kind(self, name):
        """商品名 → 类别。认不出来返回 other（=不买）。"""
        n = (name or "").replace("＋", "+").strip()
        if "精力上限" in n:          # 「精力上限+」是上限书，不是回精力，别当药买
            return "stat"
        for cat, words in self.SHOP_CATS:
            if any(w in n for w in words):
                return cat
        return "other"

    def _shop_price(self, items, item):
        """商品卡上的价格。

        【2026-11-23 12:12 实机 1920x1080 截图逐字量的坐标】
            道具名 y=298 → 「剩余：1」y=474 → 价格 y=517（下一行分别是 584/763/805）
        也就是说价格在「剩余」下面 **约 43px**，名字下面 219px（≈5.5 个字高）。
        之前按「名字下方 3.2h」找，所以真价格一律超范围 → 全部 None，
        价格上限形同虚设；偶尔还会把库存那个「1」当价格。
        现在改成以「剩余」这一行作锚点，价格必须在它下面 5~95px；
        没有锚点才退回按名字的高度比例找。
        """
        h = item["b"].height
        stocks = [it["cy"] for it in items
                  if ("剩余" in (it["t"] or "") or "剩余" in (it["t"] or "").replace("：", ":"))
                  and abs(it["cx"] - item["cx"]) < 90]
        # 必须取**名字下方**最近的那条「剩余」：第二行卡片的正上方 110px 也有第一行的
        # 「剩余」，按绝对距离取会取到上一行，于是把上一行的价格算到这一行头上
        # （实测「特调专属饮料+」100 被读成上面那件的 130）。
        # 2026-12-25 实跑（第7周周一 frame_0642）：第一行「精力饮料++」的「剩余」被左侧
        # NPC 气泡打断没认出来，锚点一路落到**下一行**「老板的馈赠」的「剩余：1」上，
        # 又把那件 0 元的价格当成它的 → 70 元的饮料被读成 0 元 free，满精力还买下。
        # 名字→本卡「剩余」≈4.5~5.5 个字高；超过 7 个字高一定是下一行卡片的。
        below = [sy for sy in stocks
                 if item["cy"] + 0.5 * h < sy < item["cy"] + 7.0 * h]
        anchor = min(below) if below else None
        best, best_d = None, 1e9
        for it in items:
            t = (it["t"] or "").replace(" ", "")
            m = re.search(r"(\d{1,4})\s*元", t)
            if m:
                val = int(m.group(1))
            else:
                # 价格前面常带一个硬币图标，OCR 会读成「?50」「¥50」这种前缀
                m2 = re.fullmatch(r"\D{0,2}(\d{1,4})", t)
                if not m2 or "剩余" in t:
                    continue
                val = int(m2.group(1))
            if abs(it["cx"] - item["cx"]) > 90:
                continue
            if anchor is not None:
                dy_stock = it["cy"] - anchor
                if not (5 < dy_stock < 95):
                    continue
            else:
                dy = it["cy"] - item["cy"]
                if dy < -0.8 * h or dy > 6.5 * h:
                    continue
                # 没有「剩余」锚点时，货架上的库存数字（剩余：1/2 被 OCR 拆成孤零零的
                # 「1」）会落在名字下方 ~4.5 个字高处：库存只会是 1~3，真价格没有 1~3 元
                # 的（0 元馈赠算 0，仍放行）→ 跳过 1~3 的裸数字（2026-12-25 frame_0569）。
                if "元" not in t and 1 <= val <= 3:
                    continue
            d = abs(it["cy"] - item["cy"]) + abs(it["cx"] - item["cx"]) * 0.5
            if d < best_d:
                best, best_d = val, d
        return best

    def _shop_on_shelf(self, it, frame_h):
        """OCR 框是不是在货架卡片区（x 17%~60%）。

        左 ~17% 是 NPC 立绘/促销气泡（「还差9件」「今天想挑点什么？」），
        右 60% 之后是商品详情面板（标题、效果「精力+45」、黄色价格按钮 50）。
        2026-12-25 实跑：没排除右侧面板时，「精力+45」「精力饮料+」被当成货架商品
        混进计划，还按面板按钮价算了钱。frame_h 未知时不做过滤。
        """
        if not frame_h:
            return True
        fx = it["cx"] / (float(frame_h) * 16.0 / 9.0)
        return 0.17 <= fx <= 0.60

    def _shop_sold_out(self, items, item, frame_h=None):
        """该商品卡是不是已经卖光（「已售罄」/「剩余：0」）。

        2026-12-25 实跑（第6周周五 frame_0569）：货架第二行「神秘补给箱」「老板的馈赠+」
        已卖光 —— 名字下方写着「剩余：0」+ 黑色「已售罄」。旧版照旧排进购买名单，
        点开详情面板却停在上一件（精力饮料+）→ 标题对不上 → 补点/重试 → 白耗十几步。
        判据：同列（|Δx|<0.09 帧高）、名字下方 0.10~0.26 帧高内出现「售罄/售完」，
        或那一行是「剩余：0」。
        """
        fh = float(frame_h or item["b"].height * 27 or 900)
        for it in items:
            t = (it.get("t") or "").replace(" ", "")
            if not t:
                continue
            if abs(it["cx"] - item["cx"]) > 0.09 * fh:
                continue
            dy = it["cy"] - item["cy"]
            if not (0.10 * fh < dy < 0.26 * fh):
                continue
            if "售罄" in t or "售完" in t:
                return True
            if "剩余" in t or "剩佘" in t:
                if re.search(r"[：:]\s*0\s*$", t):
                    return True
        return False

    def _shop_offers(self, items, frame):
        """把商店货架 OCR 聚合成 [{name, kind, price, item}]。

        页面事实（wiki 截图 OCR 校对）：
          每行 3 张卡，卡内是「道具名（可带 + / ++ 强化后缀）→ 价格数字 → 剩余:N」，
          卡旁是效果说明（「零用钱+80」「两个推荐属性随机+25~35」），
          顶部「上新时间 7天后」，右上角 X，底部 tab「比赛 / 商店 / 能力详情」。
        """
        offers = []
        _sh = getattr(frame, "shape", None)
        fh = _sh[0] if _sh is not None else None
        for it in items:
            t = (it["t"] or "").strip()
            if not t or len(t) < 2:
                continue
            if any(k in t for k in self.SHOP_NON_ITEM):
                continue
            if self._shop_name_bad(t):
                continue
            if re.fullmatch(r"[\d\s\.\+\-%]+", t):   # 纯数字 = 价格，不是商品
                continue
            if not self._shop_on_shelf(it, fh):
                continue
            kind = self._shop_kind(t)
            price = self._shop_price(items, it)
            if self._shop_sold_out(items, it, fh):
                continue          # 已售罄 / 剩余：0 → 点开也不会切详情，别排进名单
            if price == 0:
                # 玩家 2026-11-28：「第四周第一天进了商店，但是 0 元的东西没有买」。
                # 0 元是本次训练专属的馈赠，白送就必须拿 —— 名字往往叫
                # 「白神的笔记」这种分类器认不出的，不能因为 kind=other 就整个丢掉。
                # 但价格本身也会被读成「①0」这种文本：名字必须含 ≥2 个汉字才算商品。
                if len(re.findall(r"[\u4e00-\u9fa5]", t)) < 2:
                    continue
                kind = "free"
            elif kind == "other":
                continue
            offers.append({"name": t, "kind": kind, "price": price, "item": it})
        # 同一个商品名 OCR 可能重复给出（卡片名 + 效果区），按 (名字, 价格) 去重
        seen, uniq = set(), []
        for o in offers:
            k = (o["name"], o["price"])
            if k in seen:
                continue
            seen.add(k)
            uniq.append(o)
        return uniq

    def _shop_zero_names(self, items):
        """货架上标价 0 的商品名 —— 玩家说的「每次上新都有的、本次训练专属」那件。

        两个用途：① 验证滚动扫到没扫到底（0 元那件常在最后一行）；
        ② 它本身**是要买的**（白送），`_shop_offers` 里价格 0 会强制归成 `free`，
           不依赖分类器认得出名字（实测叫「白神的笔记 / 白神的训练手册」，
           `_shop_kind` 返回 other，以前就因此整件被丢掉 —— 玩家 2026-11-28 抓到）。
        （2026-11-28：实测它卡在货架最下面一行，OCR 会认成「自神」。）
        """
        out = []
        for it in items:
            t = (it.get("t") or "").strip()
            if len(t) < 3 or any(k in t for k in self.SHOP_NON_ITEM):
                continue
            if self._shop_name_bad(t):
                continue
            if re.fullmatch(r"[\d\s\.\+\-%①-⑳]+", t):
                continue
            if self._shop_sold_out(items, it):
                continue
            if self._shop_price(items, it) == 0:
                out.append(t)
        return out

    # 货架区域（相对坐标）：滚动前后只比这一块，顶栏金币/精力在闪，会污染位移估计。
    # 2026-12-24 大更新：新版商店左侧常驻角色立绘 + 黑色「常客回馈」提示条 +
    # 左下「上新时间」按钮，旧 ROI (0.10,0.14,0.66,0.93) 里不动的元素占比太大，
    # phaseCorrelate 相关度掉到 0.2 以下 → 明明滚了却报 0px、误判「到底了」。
    # 收窄到中间两列卡片区，避开立绘/提示条/上新时间/右页详情面板。
    SHELF_BOX = (0.30, 0.24, 0.58, 0.82)

    def _shelf_shift(self, f0, f1):
        """两帧之间货架区的垂直位移（像素，正数=内容往上走了，即看到了下面的商品）。

        2026-11-29：玩家说「滚轮只滚了几个像素，根本没看到全部商品」，查日志发现
        连翻 4 屏读到的是同一批货（「0 元锚点」在第 1 屏和第 2 屏各出现一次）。
        光看「有没有新商品」分不清「滚了但都是重名」和「压根没滚」，所以这里直接
        用相位相关量位移。读不出来返回 0（调用方按「没动」处理）。
        """
        try:
            import cv2
            import numpy as np
            if f0 is None or f1 is None or f0.shape != f1.shape:
                return 0.0
            h, w = f0.shape[:2]
            x0, y0, x1, y1 = self.SHELF_BOX
            a = f0[int(h * y0):int(h * y1), int(w * x0):int(w * x1)]
            b = f1[int(h * y0):int(h * y1), int(w * x0):int(w * x1)]
            ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY).astype(np.float32)
            gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY).astype(np.float32)
            ga = cv2.resize(ga, (0, 0), fx=0.5, fy=0.5)
            gb = cv2.resize(gb, (0, 0), fx=0.5, fy=0.5)
            (_, dy), resp = cv2.phaseCorrelate(ga, gb)
            if resp < 0.2:          # 相关度太低 = 根本不是同一块货架，别瞎报位移
                return 0.0
            return -dy * 2.0        # 缩过一半；phaseCorrelate 的 dy 是「b 相对 a」的位移
        except Exception:
            return 0.0

    def _shop_detail_open(self, frame):
        """当前这帧是不是「商品详情」浮层。

        判据：右下角有一条**又宽又扁**的黄色大按钮。按钮上写的是价格数字（不是「购买」），
        OCR 拿不到词，只能靠色块；但货架页本身也有黄色价格胶囊、顶栏金币框，
        所以必须卡尺寸：实测购买按钮宽 ≈ 0.24w、高 ≈ 0.08h、宽高比 ≈ 5，
        而货架上的小黄块都又窄又小。
        """
        if frame is None:
            return False
        if any("购买" in (it.get("t") or "") for it in self._texts(frame)):
            return True
        h, w = frame.shape[:2]
        y1, y2 = int(h * 0.60), int(h * 0.95)
        x1, x2 = int(w * 0.60), int(w * 0.96)
        sub = frame[y1:y2, x1:x2]
        if sub.size == 0:
            return False
        hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
        m = cv2.inRange(hsv, np.array([18, 110, 170]), np.array([38, 255, 255]))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
        for c in cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
            bx, by, bw, bh = cv2.boundingRect(c)
            # 2026-12-24 大更新：新版详情面板的黄色购买按钮变窄变高，
            # 实测 240x81（0.15w × 0.09h，宽高比 2.96）——旧判据
            # bw>=0.20w 且 4.0<ratio<8.0 全部拦掉，导致每件商品都判
            # 「没等到匹配的详情面板」、0 件购买。放宽尺寸/比例下限。
            if bw < 0.12 * w or bh < 0.045 * h:
                continue
            if 2.0 < bw / max(bh, 1) < 8.0 and cv2.contourArea(c) >= bw * bh * 0.55:
                return True
        return False

    def _scroll_shelf(self, frame, direction=1, min_shift=8.0, allow_drag=True):
        """把货架滚动一屏，返回 (实际位移px, 新帧)。direction>0 = 看下面的商品。

        先试滚轮，位移不够就改拖拽 —— 这家店的 ScrollRect 不响应合成滚轮
        （2026-11-29 实测 3 格只有 1.6px），拖拽才动得动。

        拖拽的副作用：起点落在商品卡上时会被游戏当成「点击卡片」，右侧滑出详情面板，
        这时位移量不出来（画面被面板盖住）。处理办法是点 X 关掉再量一遍 ——
        拖拽其实往往已经滚动了，不必重拖。同一次进店连续失败 3 次就彻底关掉拖拽
        （2026-11-29 实跑：一个店连弹 9 次详情，光在开关面板）。

        allow_drag=False：只滚轮。**「滚回顶部」必须这么调** —— 已经在顶部时拖拽只会
        把第一张卡当点击弹详情，白折腾两轮还误把拖拽禁用掉（2026-11-29 第 1 周第 1 天）。
        """
        cfg = self._tuning().get("shop") or {}
        notches = max(1, int(cfg.get("wheel_notches", 6)))
        before = frame
        self._wheel(0.35, 0.38, direction * notches)
        time.sleep(0.4)
        f = self._frame()
        shift = self._shelf_shift(before, f)
        if abs(shift) >= min_shift:
            return shift, f
        if not allow_drag or getattr(self, "shop_drag_off", False):
            return 0.0, f

        # 拖拽起点必须落在**卡片之间的缝隙**里。实拍 1600x900（101007_shop_top.png）量的：
        #   三列卡片 x ≈ 0.167~0.352 / 0.370~0.556 / 0.574~0.759
        #   → 列缝中心 0.361、0.565；两行之间的行缝中心 y ≈ 0.73。
        # 起点压在卡片上时，游戏会把它当成「点开这张卡」，右页换成该商品、货架一动不动
        # → 位移量出来是 0（2026-11-29 实跑反复出现）。
        # 一旦 ScrollRect 接管了拖拽，途中经过卡片没有关系，所以终点可以随便给。
        anchors = [(float(x), float(y)) for x, y in
                   (cfg.get("drag_anchors") or [(0.361, 0.73), (0.565, 0.73)])]
        for ax, ay in anchors:
            if direction > 0:
                self._drag_rel(ax, ay, ax, max(0.12, ay - 0.30))
            else:
                self._drag_rel(ax, ay, ax, min(0.90, ay + 0.20))
            time.sleep(0.2)
            f2 = self._frame()
            shift2 = self._shelf_shift(before, f2)
            if abs(shift2) >= min_shift:
                self.log_info(f"[商店] 滚轮没拉动货架 → 改用拖拽，位移 {shift2:+.0f}px")
                return shift2, f2
            self.log_info(f"[商店] 从 ({ax:.2f},{ay:.2f}) 拖拽没滚动货架，换起手点再试")
        self.log_info("[商店] 拖拽两次都没滚出货架 → 这一屏就当到底")
        return 0.0, self._frame()

    def _shop_scan(self, items, frame):
        """货架从头滚到底逐屏读，别只读第一屏。

        玩家 2026-11-27：「商店也是一样可以滚轮上下拉的」。一次上新往往一屏放不下，
        只读第一屏会把下半截的精力药整排漏掉。每次上新还有一件 0 元的本次训练
        专属商品，它不一定在第一屏 —— 所以这里滚到底再滚回顶部，
        并拿「0 元商品有没有读出来」来验证这一次上下滑是不是真的滚到底了。

        2026-11-29 补：**每翻一屏都要量位移**。之前只看「文字指纹变没变」，
        OCR 抖一个标点就算「货架动了」，于是 4 屏读的是同一批货还打「翻了 3 屏」。
        """
        cfg = self._tuning().get("shop") or {}
        if not cfg.get("scroll_scan", True):
            return self._shop_offers(items, frame)
        pages = max(1, int(cfg.get("scan_pages", 8)))
        min_shift = float(cfg.get("min_shift", 8))

        # ⓪ 不要「进店先点 X 关详情」——那 X 关的是**整个商店窗口**，不是详情面板。
        #    商店页本身就是「左页货架 + 右页详情」一体的：右页永远挂着上次点过的商品
        #    （或提示文字）。2026-11-29 实拍 101007_shop_top.png 证实：
        #    点右上角 X 会直接退出商店 → 之后每帧扫描 0 件、来回横跳。

        # ① 先滚回顶部。进店时货架**不一定是停在最上面**的（上次点进商品详情、
        #    或者上一次进来时滚过），如果直接往下滚，屏幕上方那半屏永远读不到
        #    （2026-11-28 玩家：「白神的笔记应该在屏幕上面，没买到」）。
        for _ in range(6):
            # 只滚轮：已经在顶部时拖拽只会弹商品详情，白费两轮还会误禁用拖拽
            up, f = self._scroll_shelf(frame, -1, min_shift, allow_drag=False)
            if f is None:
                break
            frame = f                       # ⚠️ 不能用 `f or frame`：ndarray 没有布尔值
            if abs(up) < min_shift:
                break
        time.sleep(0.2)
        f0 = self._frame()
        if f0 is None:
            f0 = frame
        items, frame = self._texts(f0), f0
        self._shot(f0, "shop_top")

        got = list(self._shop_offers(items, frame))
        seen = {(o["name"], o["price"]) for o in got}
        first = len(got)
        pages_seen = 1
        total_shift = 0.0
        empty_pages = 0
        zero_at = {1: self._shop_zero_names(items)}
        for i in range(pages - 1):
            shift, f = self._scroll_shelf(frame, 1, min_shift)
            if f is None:
                break
            # 每一屏存张图：滚轮到底有没有让货架动，光看「有没有新商品」分不清
            # 「滚了但本来就这些」和「压根没滚」（2026-11-28 要复盘这个）。
            self._shot(f, f"shoppage{i + 2}")
            if shift < min_shift:
                self.log_info(f"[商店] 翻到第 {i + 2} 屏时货架不动了（位移 {shift:.0f}px）"
                              f"→ 到底了，共翻 {pages_seen - 1} 屏 / 累计 {total_shift:.0f}px")
                break
            frame = f
            pages_seen = i + 2
            total_shift += shift
            p_items = self._texts(f)
            zero_at[pages_seen] = self._shop_zero_names(p_items)
            new = [o for o in self._shop_offers(p_items, f)
                   if (o["name"], o["price"]) not in seen]
            if not new:
                empty_pages += 1
                self.log_info(f"[商店] 第 {pages_seen} 屏（位移 {shift:.0f}px）没有新商品"
                              f"（同类商品重名）")
                if empty_pages >= 2:
                    self.log_info("[商店] 连续两屏没有新商品 → 剩下的都一样，不翻了")
                    break
                continue
            empty_pages = 0
            for o in new:
                seen.add((o["name"], o["price"]))
            got.extend(new)
            self.log_info(f"[商店] 第 {pages_seen} 屏（位移 {shift:.0f}px）+{len(new)} 件："
                          + "；".join(f"{o['name']}={o['price']}" for o in new))
        # 滚回顶部，后面按第一屏坐标点
        for _ in range(pages + 2):
            up, f = self._scroll_shelf(frame, -1, min_shift)
            if f is None or abs(up) < min_shift:
                break
            frame = f
        time.sleep(0.2)
        hits = [(p, n) for p, names in sorted(zero_at.items()) if names for n in names]
        self.log_info(f"[商店] 滚动扫描 {len(got)} 件（首屏 {first}，翻了 {pages_seen - 1} 屏，"
                      f"累计位移 {total_shift:.0f}px）｜"
                      + ("0 元锚点 " + "、".join(f"「{n}」在第 {p} 屏" for p, n in hits)
                         if hits else "没读到 0 元锚点 → 这次可能没滚到底"))
        return got

    def _shop_sig(self, items):
        """货架区的文本指纹：用来判断滚轮到底有没有让列表动。

        只取货架可能出现的文字（排除顶栏/底部 tab），按内容排序拼串；
        两屏指纹相同 = 画面没变 = 已经滚到头了。
        """
        skip = ("商店", "能力详情", "比赛", "上新时间", "购买", "关闭")
        ts = sorted((it["t"] or "").strip() for it in items
                    if (it["t"] or "").strip() and it["t"] not in skip)
        return "|".join(ts)

    def _shop_plan(self, offers, cfg, taken=None, sim=None):
        """按白名单挑一件要买的，返回 (offer, 原因) 或 (None, 不买的原因)。

        优先级 order：0 元馈赠 > 特训牛奶 > 精力饮料 > 摇摆饮料 > 器材手册 > 器材暴击 > …
        每条规则都能单独关（on: false）、单独设价格上限（max_price）、
        牛奶和精力饮料都要求「精力 < when_below」，器材暴击还要求「上一场器材上有人」。

        `taken` / `sim`：给 `_shop_plan_all` 排整份名单用（玩家 2026-11-29：
        「进店扫一遍 → 规划好买哪些 → 直接点」，不要再买一件扫一遍）。
        - taken：已经排进名单的 (名字, 价格)，从货架上先摘掉；
        - sim：{"gold": 模拟剩余金币, "cats": 模拟已买类别}，让第二件起仍按「买完还剩多少」算。
        """
        rules = cfg.get("rules") or {}
        taken = taken or set()
        sim = sim or {}
        if taken:
            offers = [o for o in offers if (o["name"], o["price"]) not in taken]
        # 收尾期（第 7 周起，玩家 2026-11-28）：钱留着没用了 → 属性道具优先、买光、不留底。
        # 周次从 self.shop_week 取（进店那天记下的「第N周」），读不到就不算收尾期。
        try:
            wk = int(str(getattr(self, "shop_week", "") or "").split("-")[0])
        except (TypeError, ValueError):
            wk = None
        endgame = wk is not None and wk >= int(cfg.get("endgame_week", 7))
        # 2026-12-25 玩家：属性道具（属性秘籍）和教科书都从第 6 周起可以买，
        # 且第 6 周起「不限价、不留底」（之前的 80/120 上限全部取消）。
        attr_week = int(cfg.get("attr_from_week", 6))
        attr_open = wk is not None and wk >= attr_week
        if endgame:
            # 收尾期只买加属性的 + 第 6 周放开的教科书 + 随机刷出的三明治/补给箱；
            # 器材暴击 / 护符一律不买（玩家 2026-12-25）。
            order = cfg.get("endgame_order") or ["free", "random", "stat", "book", "sway"]
        else:
            # 第 6 周前：属性秘籍/教科书不买（玩家 2026-11-28：第一周第一天买了个
            # 100 元的弹跳秘籍，只剩 90 块）；器材暴击、护符永远不买。
            order = cfg.get("order") or ["free", "random", "milk", "stamina",
                                         "sway", "manual", "book", "stat"]
        st = self.stamina
        eq = getattr(self, "last_equip_count", 0) or 0

        # 玩家 2026-11-23 16:25：优先留 120 块给笔记继承扭蛋（egg.max_price=120），
        # 否则笔记刷出来买不起。看的是**购买后的金币**：买完剩的钱仍要 ≥ keep。
        # 0 元馈赠不花钱，永远放行；读不到金币时不敢乱花，跳过付费项。
        # 本轮已经拿到笔记 → 不用再为笔记留底（玩家 2026-11-27）。
        # 收尾期（第 7 周起）钱花完就花完，不再留底（玩家 2026-11-28）。
        # 第 6 周起（attr_open）不再留底 —— 玩家 2026-12-25：「120 是啥？第六周后都不要限制」。
        keep = 0 if (endgame or attr_open or getattr(self, "notes_done", False)) else int(
            cfg.get("keep_gold", self.GOLD_KEEP))
        gold = sim["gold"] if "gold" in sim else getattr(self, "gold", None)

        def payable(o):
            """买完之后金币仍要 ≥ keep（玩家 2026-11-27 的口径：不是买之前够，是买完还够）。"""
            if o["kind"] in ("free", "random"):
                return True        # 0 元馈赠 / 随机刷出的三明治、补给箱：看到就买
            price = o["price"]
            if price is None and endgame:
                # 收尾期钱要花光：价格没读到也敢点，买贵了也不过是把剩下的钱花掉
                self.log_info(f"「{o['name']}」价格没读到，但收尾期钱要花光 → 照买")
                return True
            if price is None:
                self.log_warning(f"「{o['name']}」价格没读到 → 不知道买完还剩多少"
                                 f"（要留 {keep}）→ 不买")
                return False
            if price <= 0:
                return True
            if gold is None:
                if endgame:
                    self.log_info(f"「{o['name']}」金币读不到，但收尾期钱要花光 → 照买")
                    return True
                self.log_warning(f"「{o['name']}」要 {price} 元，但顶栏金币读不到 "
                                 f"→ 不敢花（要留 {keep}）")
                return False
            if gold - price < keep:
                why = "笔记继承" if keep else "留底"
                self.log_warning(f"「{o['name']}」{price} 元：金币 {gold}-{price}="
                                 f"{gold - price} < {why} {keep} → 不买")
                return False
            return True

        # 精力类（牛奶 / 精力饮料）的购买时机（玩家 2026-11-27）：
        #   ① 都是**精力低了再买**，不低不买；
        #   ② 周六例外：周日去公园就能把精力补回来，所以周六除非精力见底
        #      （< saturday_stamina_min，默认 10）否则不花金币买精力道具。
        sat_min = int(cfg.get("saturday_stamina_min", 10))
        # 星期几用「进店当天」记下的那个：商店页顶栏不一定有「星期X」，
        # 直接读 self.weekday 可能已被刷成 None，周六规则就失效了。
        wd = getattr(self, "shop_weekday", None)
        if wd is None:
            wd = getattr(self, "weekday", None)
        sat_skip = (wd == 6) and (st is None or st >= sat_min)

        # 紧急档：精力见底时先买饮料保命（否则今天直接练不动）。
        # 精力还宽裕时才按 order 走，牛奶（永久降低训练精力消耗）排在饮料前面。
        # 已经买过一件精力类 → 不再重复买（顶栏精力不一定马上刷新，旧值会让人以为还缺）。
        bought_cats = set(getattr(self, "shop_bought_cats", None) or ()) | set(
            sim.get("cats") or ())
        urgent_rule = rules.get("stamina") or {}
        urgent = int(urgent_rule.get("urgent_below", 35))
        if st is not None and st < urgent:
            if "stamina" in bought_cats:
                self.log_info(f"本次进店已经买过精力药（顶栏还显示 {st}，可能没刷新）→ 不再重复买")
            elif sat_skip:
                self.log_info(f"精力 {st} 偏低，但今天是周六且 ≥ {sat_min}："
                              f"明天公园就能补 → 不买精力药")
            else:
                pool = [o for o in offers if o["kind"] == "stamina"]
                cap = urgent_rule.get("max_price")
                pool = [o for o in pool
                        if cap is None or o["price"] is None or o["price"] <= float(cap)]
                pool = [o for o in pool if payable(o)]
                if pool:
                    pool.sort(key=lambda o: (o["price"] is None, o["price"] or 0))
                    self.log_info(f"精力 {st} < {urgent}（见底）→ 优先买精力饮料")
                    return pool[0], "stamina-urgent"

        for cat in order:
            rule = rules.get(cat) or {}
            # ⚠️ YAML 1.1 把裸键 `on` 解析成布尔 True（`on: false` 变成 {True: False}），
            # `rule.get("on")` 永远读不到 → 之前的 on:false 全是摆设。改用 enabled，
            # 同时兼容历史文件里被解析成 True 键的写法。
            enabled = rule.get("enabled", rule.get(True, rule.get("on", True)))
            if cat in ("crit", "charm"):
                # 玩家 2026-12-25：器材暴击和护符（表情一致）不买了，任何周次都不碰
                continue
            # 属性秘籍 / 教科书：第 6 周起可以买（且不限价、不留底）。
            attr_ready = cat in ("stat", "book") and attr_open
            if cat in ("stat", "book") and not (endgame or attr_open):
                # 玩家 2026-11-28：第一周第一天就花 100 买「弹跳秘籍」，只剩 90 块 ——
                # 第 6 周前不许碰属性道具和教科书，钱要留给笔记继承和精力药。
                if any(o["kind"] == cat for o in offers):
                    self.log_info(f"货架上有「{cat}」（{'属性秘籍' if cat == 'stat' else '教科书'}），"
                                  f"但现在是第 {wk} 周（第 {attr_week} 周起才买）→ 不买，钱留着")
                continue
            if cat == "random":
                # 三明治 / 补给箱：买东西中途随机刷出，看到就买（不分周次）
                enabled = True
            if (endgame and cat in ("stat", "sway", "book")) or attr_ready:
                # 收尾期 / 第 6 周起：属性秘籍、教科书、摇摆专属饮料（推荐属性 +25~35）。
                # 规则 enabled=false 只是默认关，这里显式放开；第 6 周起不限价、不留底。
                enabled = True
            if enabled is False:
                continue
            pool = [o for o in offers if o["kind"] == cat]
            if cat == "stat":
                # 「精力上限+」被归进 stat 只是为了不当成精力药买，它加的是精力条不是属性
                pool = [o for o in pool if "精力上限" not in o["name"]]
            # 同一次进店里同一个名字试满 2 次（点开对不上 / 买失败）就别再点它；
            # 冻结/无法购买的商品整轮记住，绝不重复规划（2026-12-24）
            tried = getattr(self, "shop_tried_names", None) or {}
            frozen = getattr(self, "shop_frozen_names", None) or set()
            pool = [o for o in pool if (tried.get(o["name"]) or 0) < 2
                    and o["name"] not in frozen]
            if not pool:
                continue
            # 便宜的优先；读不到价格的排最后（不敢乱花）
            pool.sort(key=lambda o: (o["price"] is None, o["price"] or 0))

            if cat in ("milk", "stamina"):
                if cat in bought_cats:
                    self.log_info(f"本次进店已买过{'精力饮料' if cat == 'stamina' else '特训牛奶'}"
                                  f"（顶栏精力 {st} 可能还没刷新）→ 不重复买")
                    continue
                if sat_skip:
                    self.log_info(f"周六 精力 {st} ≥ {sat_min}：「{pool[0]['name']}」先不买，"
                                  f"明天去公园就能补")
                    continue
                below = int(rule.get("when_below", 50))
                if st is None or st >= below:
                    self.log_info(f"商店有「{pool[0]['name']}」，但精力 {st} ≥ {below} → 先不买")
                    continue
            if cat == "crit" and rule.get("need_equip", True) and not eq:
                self.log_info("商店有器材暴击道具，但上一场训练没采到器材 "
                              "（wiki：只有器材上站人才买）→ 跳过")
                continue

            o = pool[0]
            cap = rule.get("max_price")
            if endgame or attr_ready or cat == "random":
                cap = None        # 收尾期/第 6 周起不限价；随机刷出的三明治/补给箱也不限价
            if cap is not None and o["price"] is not None and o["price"] > float(cap):
                self.log_warning(f"「{o['name']}」{o['price']} 元 > 上限 {cap} 元 → 不买")
                continue
            # 买完金币仍要 ≥ keep（0 元白拿放行）。
            if not payable(o):
                continue
            return o, cat
        return None, "没有符合白名单的商品"

    def _do_shop(self, items, frame):
        """商店：严格按 wiki 白名单买，其余一律不碰。

        玩家 2026-11-23：「商店具体的效果你去 wiki 看看，决定可以买哪些、长什么样」。
        查证（篮球少女：飞跃巅峰·训练流攻略，多篇一致）：
          ✅ 精力饮料（回精力，**只买 50 元以下**，精力 <50 才买）
          ✅ 特训牛奶（减少训练精力消耗；同样精力 <50 才买，周六不囤）
          ✅ 器材暴击道具（带负面效果，且**只有当天器材上有站人时才买**）
          ✅ 摇摆专属饮料（两个推荐属性随机 +25~35，40 / 130 两档）
          ✅ 器材手册（全部器材熟练度 +10，100 元）
          ✅ 金色教科书 / 金色属性秘籍（属性；单项 >1200 后收益减半，不买）
          ✅ 表情提升 5% 护符
          ✅ 老板的馈赠 / 馈赠+（标价 0，零用钱 +80，白拿）
          ❌ 紫色/白色杂项、效率等级书（性价比极低）、高价回精力道具
        """
        # 真站到商店页了 → 把「今天进过店」记到账上（见 _do_daily 进店那段：进店前
        # 不记账，免得点了没进去也把当天算成处理过）。用点击时记下的日键，不用商店页
        # 自己的 _shop_day_key —— 商店页顶栏读不到星期X，会变成「第N周-?」对不上。
        pend = getattr(self, "shop_enter_pending", None)
        if pend:
            self.shop_day = pend[0]
            self.shop_enter_pending = None
        # 2026-12-25 实跑：周结算后第一帧每日页顶栏还挂着「第6周 星期None」，点进商店
        # 商店页顶栏已是「第7周」—— 商店页的周次更新、更准，用它校正记账键和 shop_week
        # （否则 endgame/attr_from_week 都拿旧周次算，出门后还按「7-?」对不上再进一次）。
        w_shop, d_shop = self._read_week(items)
        if w_shop is not None:
            self.shop_week = str(w_shop)
            self.shop_day = f"{w_shop}-{d_shop}" if d_shop else f"{w_shop}-?"
        if d_shop is not None:
            self.shop_weekday = d_shop
        cfg = self._tuning().get("shop") or {}
        # 断点续跑时 JSON 恢复回来的是 list，统一成 set 才能 add
        if not isinstance(getattr(self, "shop_bought_cats", None), set):
            self.shop_bought_cats = set(getattr(self, "shop_bought_cats", None) or ())
        # 进店第一次进来才扫货架；之后这个 step 只按名单买，不再扫（玩家 2026-11-29）。
        first_scan = not getattr(self, "shop_scan_done", False)
        offers = self._shop_scan(items, frame) if first_scan else []
        # 一件都没读出来 = 这页没解析成功，不能据此断言「店里没有精力道具」
        # （否则会把「高风险改练意识」那条规则带偏），保持 None。
        if offers:
            self.shop_has_stamina = any(o["kind"] == "stamina" for o in offers)
        # 埋点：把货架的「名字/分类/价格」和当前金币、留底一起打出来 ——
        # 买不买是这些数字算出来的，日志里缺一个就没法复盘（2026-11-27）。
        keep = 0 if getattr(self, "notes_done", False) else int(cfg.get("keep_gold", self.GOLD_KEEP))
        try:
            _wk = int(str(getattr(self, "shop_week", "") or "").split("-")[0])
        except (TypeError, ValueError):
            _wk = None
        endgame = _wk is not None and _wk >= int(cfg.get("endgame_week", 7))
        attr_open = _wk is not None and _wk >= int(cfg.get("attr_from_week", 6))
        if endgame or attr_open:
            keep = 0      # 第 6 周起不留底（玩家 2026-12-25）；第 7 周起收尾期清钱（2026-11-28）
        if first_scan:
            self.log_info("商店货架 " + "；".join(
                f"{o['name']}[{o['kind']}]={o['price']}" for o in offers)
                + f"｜精力 {self.stamina}｜金币 {getattr(self, 'gold', None)}"
                  f"（留底 {keep}{'，第%d周起清钱' % int(cfg.get('attr_from_week', 6)) if keep == 0 and (endgame or attr_open) else ('，笔记已到手' if not keep else '')}）"
                  f"｜星期{getattr(self, 'shop_weekday', None)}")
            if cfg.get("snapshot", True):
                self._shot(frame, "shop")

        if not self.config.get("商店自动购买", True):
            return self._leave_shop(items, frame)

        # 「一次进店最多买几件」——数的是这次进店，不是整轮。整轮买了多少只进统计
        # （self.shop_bought），不拿它拦下次上新。
        max_buy = int(cfg.get("max_buy_per_run", 4))
        if endgame:
            max_buy = int(cfg.get("max_buy_endgame", 99))   # 收尾期：手上有多少买多少
        left = max_buy - self.shop_bought_trip
        if left <= 0:
            self.log_info(f"本次进店已买 {self.shop_bought_trip} 件（上限 {max_buy}），先出去")
            return self._leave_shop(items, frame)

        # 2026-11-29 玩家：「进店就扫一遍货架 → 规划好买哪些 → 规划完直接点，
        # 别每买一件就重扫一遍」。名单一次排好，买的过程只重读**当前这一屏**。
        # queue 存在 self 上：一个 step 买一件，买完/被浮层打断都还能接着排下一件。
        if not getattr(self, "shop_scan_done", False):
            plan = self._shop_plan_all(offers, cfg, left)
            self.shop_scan_done = True
            self.shop_plan_queue = [{"name": o["name"], "price": o["price"],
                                     "kind": o["kind"], "why": why} for o, why in plan]
            self.shop_plan_pages = 0
            if not self.shop_plan_queue:
                return self._leave_shop(items, frame)
            self.log_info("[商店] 本次计划 " + "；".join(
                f"{o['name']}({o['price']}元/{why})" for o, why in plan))
        if not self.shop_plan_queue:
            self.log_info(f"[商店] 名单买完（本次进店 {self.shop_bought_trip} 件）→ 出去")
            return self._leave_shop(items, frame)
        self._shop_buy_step()
        return True

    def _shop_plan_all(self, offers, cfg, max_buy):
        """把整次进店要买的东西**一次排完**：反复调 `_shop_plan`，把选走的从货架上摘掉，
        金币和「已买类别」按模拟值往下算（买完剩多少仍要 ≥ keep，精力药只买一件）。

        返回 [(offer, 原因)]，顺序就是购买顺序。
        """
        plan, taken = [], set()
        sim = {"gold": getattr(self, "gold", None), "cats": set()}
        for _ in range(max(0, int(max_buy))):
            o, why = self._shop_plan(offers, cfg, taken=taken, sim=sim)
            if o is None:
                if not plan:
                    self.log_info(f"商店：{why}")
                break
            plan.append((o, why))
            taken.add((o["name"], o["price"]))
            sim["cats"].add(o["kind"])
            if o["price"] and sim["gold"] is not None:
                sim["gold"] = int(sim["gold"]) - int(o["price"])
        return plan

    def _shop_screen(self):
        """只读当前这一帧的货架（不滚、不重扫），返回 (offers, frame)。"""
        f = self._frame()
        if f is None:
            return [], None
        return self._shop_offers(self._texts(f), f), f

    # OCR 常把商品名读成繁体/近形字（2026-12-24 实跑：货架「器材手册」↔ 面板「器材手冊」；
    # 货架「自神的训练手册」↔ 面板「白神的训练手册」）。比对前统一成简体/正字。
    SHOP_OCR_FIX = str.maketrans("冊饋贈練習書記錄筆補", "册馈赠练习书记录笔补")

    @classmethod
    def _shop_core(cls, name):
        """商品名的比对用「去掉 ±/奇妙/空白 的核心字」，OCR 常把前后缀读丢或读错。"""
        t = re.sub(r"[+\-＋－\s]", "", name or "")
        t = t.translate(cls.SHOP_OCR_FIX).replace("奇妙", "").replace("自神", "白神")
        return t

    SHOP_BAD_PUNCT = re.compile(r"[：:，,。\.！!？?；;、…]")

    def _shop_name_bad(self, t):
        """显然不是货架商品名的文字：NPC 促销气泡被 OCR 切出来的碎片。

        2026-12-24 16:04 实跑：气泡「偷偷告诉你，再买1件我就送你一个神秘补给箱啦！」
        被切成「一个神秘补余：」并被读成 0 元商品排进计划 → 点它的文字坐标，
        实际点中了下面的「全能饮料」卡片 → 详情对不上 → 白耗七八步。
        """
        t = (t or "").strip()
        if not t:
            return True
        if self.SHOP_BAD_PUNCT.search(t):
            return True
        if t.startswith(("一个", "一件", "偷偷", "再买", "还差", "我就要", "送你")):
            return True
        if any(k in t for k in ("送你", "就送", "领免费", "赠品", "偷偷")):
            return True
        return False

    def _shop_match(self, offers, name):
        """在当前这一屏里找计划中的那件（名字模糊匹配，返回 offer 或 None）。

        三级优先：原名全等 → 去掉 ±/奇妙 后全等 → 互相包含（取最长的）。
        「精力饮料」和「精力饮料+」只差一个加号，所以不能一上来就按核心字模糊匹配。
        """
        core = self._shop_core(name)
        if len(core) < 2:
            return None
        for o in offers:
            if o["name"] == name:
                return o
        for o in offers:
            if self._shop_core(o["name"]) == core:
                return o
        best = None
        for o in offers:
            c = self._shop_core(o["name"])
            if len(c) >= 2 and (c in core or core in c):
                if best is None or len(c) > len(self._shop_core(best["name"])):
                    best = o
        return best

    def _shop_free_name_offer(self, items, name, frame_h=None):
        """0 元馈赠兜底：在当前这一帧的 OCR 文本里**只按名字**找那张卡。

        玩家 2026-12-14 抽查：第 6 周 0 元「白神的笔记」进了购买名单却没买。
        根因是这类白送商品名字不在 SHOP_CATS 里，全靠 `_shop_price()==0` 才归成 free；
        购买阶段重新抓帧时价格 OCR 常读成 None → `_shop_offers` 把它当 other 丢掉
        → `_shop_match` 找不到 → 跳过它买了下一件 → 漏买（本批 47 次进店漏 5 次）。
        这里对名单里 kind=free 的商品，价格读丢也按名字把它定位回来。
        """
        # OCR 常把「白神」读成「自神」（实跑出现过「自神的训练手册」），统一一下
        core = self._shop_core(name).replace("自神", "白神")
        if len(core) < 2:
            return None
        for it in items or []:
            t = (it.get("t") or "").strip()
            if not t or len(t) < 2 or any(k in t for k in self.SHOP_NON_ITEM):
                continue
            if self._shop_name_bad(t):
                continue
            if not self._shop_on_shelf(it, frame_h):
                continue      # 右侧详情面板的标题/效果文字不算货架卡
            if self._shop_sold_out(items, it, frame_h):
                continue      # 已售罄（剩余：0）的不算——点开详情不会切过来
            tc = self._shop_core(t).replace("自神", "白神")
            if tc == core or (len(tc) >= 2 and len(core) >= 2 and (tc in core or core in tc)):
                return {"name": name, "kind": "free", "price": 0, "item": it}
        return None

    def _shop_buy_step(self):
        """按名单买**一件**（一个 step 只买一件，浮层/动画期间不硬买）。

        只在当前这一屏重新 OCR 定位（卡片买掉会消失、后面的整体上移，坐标不能用旧的），
        本屏找不到名单里的东西才往下翻一屏。翻不动/翻够 3 屏就清空名单收工。
        """
        todo = self.shop_plan_queue
        offers_now, frame = self._shop_screen()
        if frame is None:
            return False
        # 2026-12-25 玩家：三明治 / 补给箱会在买东西中途随机刷出 —— 开逛前扫的那一遍
        # 没有它们，买着买着刷出来就要能顺手买。每步都看一眼本屏，有新的 random/free
        # 就插到名单最前面（已买过/试满/冻结的跳过；买成会把 tried 记到 99 防重复）。
        tried0 = getattr(self, "shop_tried_names", None) or {}
        frozen0 = getattr(self, "shop_frozen_names", None) or set()
        planned = {o.get("name") for o in todo}
        extra = []
        for o in offers_now:
            n = o.get("name")
            if o.get("kind") not in ("free", "random") or n in planned:
                continue
            if n in frozen0 or (tried0.get(n) or 0) >= 2:
                continue
            extra.append({"name": n, "price": o.get("price"), "kind": o.get("kind"),
                          "why": "随机刷出"})
            planned.add(n)
        if extra:
            self.log_info("[商店] 中途刷出可买商品 → 加进名单最前："
                          + "；".join(f"{x['name']}({x['price']}元/{x['kind']})" for x in extra))
            todo[0:0] = extra
        # 0 元馈赠价格 OCR 常读丢 → offers 里没有它；按名字在当前帧文本里兜底找一次
        free_items = self._texts(frame) if any(
            (o.get("kind") in ("free", "random")
             and self._shop_match(offers_now, o["name"]) is None)
            for o in todo) else None
        for i, o in enumerate(todo):
            hit = self._shop_match(offers_now, o["name"])
            if hit is None and o.get("kind") == "free" and free_items is not None:
                hit = self._shop_free_name_offer(free_items, o["name"],
                                                 (getattr(frame, "shape", None) or (None,))[0])
                if hit is not None:
                    self.log_info(f"[商店] 0 元「{o['name']}」本帧价格读丢，按名字定位救回")
            if hit is not None:
                # 2026-12-24 15:52 实跑：点「器材手册」弹出的详情却是「神秘补给箱」。
                # 玩家指出：买掉一件后货架会重排、商品位置会变。OCR 定位用的帧和真正
                # 点击之间隔着一次 OCR（~0.5s），若这时正赶上重排/回弹，坐标就落到别件上。
                # 所以点之前再抓一帧确认目标还在原处，用最新帧的坐标点；不在了下一步重扫。
                offers2, frame2 = self._shop_screen()
                hit2 = None
                if frame2 is not None:
                    hit2 = self._shop_match(offers2, o["name"])
                    if hit2 is None and o.get("kind") == "free":
                        hit2 = self._shop_free_name_offer(
                            self._texts(frame2), o["name"],
                            (getattr(frame2, "shape", None) or (None,))[0])
                if hit2 is None:
                    self.log_warning(f"[商店] 「{o['name']}」刚定位到又不见了（货架在重排）→ 下一步重扫")
                    return False
                dx = abs(hit2["item"]["cx"] - hit["item"]["cx"])
                dy = abs(hit2["item"]["cy"] - hit["item"]["cy"])
                if dx > 4 or dy > 4:
                    self.log_info(f"[商店] 「{o['name']}」位置刚变了 "
                                  f"({int(hit['item']['cx'])},{int(hit['item']['cy'])})→"
                                  f"({int(hit2['item']['cx'])},{int(hit2['item']['cy'])})，用新坐标点")
                hit = hit2
                ok = self._shop_try_buy(o, o.get("why") or "list", hit)
                tried = getattr(self, "shop_tried_names", None) or {}
                n_tried = tried.get(o["name"], 1)
                if ok or n_tried >= 99 or n_tried >= 2:
                    todo.pop(i)
                else:
                    # 没买成（详情没切过来等）→ 留在名单里，下一步重新 OCR 定位再试一次；
                    # 不再像旧版那样一次失配就永久放弃这件。
                    self.log_warning(f"[商店] 「{o['name']}」没买成（第 {n_tried} 次）→ "
                                     f"留在名单里，下一步重新定位再试")
                return ok
        if int(getattr(self, "shop_plan_pages", 0) or 0) >= 3:
            self.log_info("[商店] 名单里剩下的翻了 3 屏都没见到 → 收工")
            todo.clear()
            return False
        shift, f = self._scroll_shelf(frame, 1)
        self.shop_plan_pages = int(getattr(self, "shop_plan_pages", 0) or 0) + 1
        if f is None or shift < 8:
            self.log_info("[商店] 再往下翻不动了 → 名单里剩下的这屏没有，收工")
            todo.clear()
            return False
        self.log_info(f"[商店] 这一屏没有名单里的商品 → 往下翻一屏"
                      f"（第 {self.shop_plan_pages} 屏，位移 {shift:+.0f}px）")
        return False

    def _shop_try_buy(self, o, why, hit):
        """点开一件、等详情面板画出来、核对标题、按黄色按钮买下。买成功返回 True。"""
        tried = getattr(self, "shop_tried_names", None)
        if not isinstance(tried, dict):
            tried = self.shop_tried_names = {}
        tried[o["name"]] = (tried.get(o["name"]) or 0) + 1
        self._click_item(hit["item"], f"[商店-{why} 「{o['name']}」{o['price']}元]")
        # 面板是滑出来的，固定 0.9s 常常还没画完（2026-11-29 实跑 10:51：点「白神特制饮料」，
        # 0.9s 后读到的还是上一件「奇妙防守秘籍+」→ 判成点错，白瞎一次）。
        f2, opened = self._shop_wait_detail(o["name"])
        if not opened:
            # 2026-12-24 实跑：步进阻塞 9s 后放行的那次点击「点了等于没点」，
            # 卡片没被选中、详情面板还停在上一件。补点一次卡片（左侧卡面没被面板遮住）
            # 再等一轮；还不行就不买，绝不按旧面板的购买按钮。
            #
            # 2026-12-24 16:13 实跑：翻屏后点「白神的笔记」@(570,529)，坐标没错
            # （截图里鼠标悬停卡片已亮），详情面板却一直停在上一件「器材手册++」，
            # 同一个位置连点 3 次都没切过来。OCR 框中心落在卡片的名字文字上，可能
            # 不是卡片热区 —— 补点改点卡片中部（名字下方约 0.06 屏高的图标位置），
            # 换一个落点再等一轮。
            it = hit["item"]
            cx, cy = it.get("cx"), it.get("cy")
            if cx is not None and cy is not None:
                h = f2.shape[0] if f2 is not None else 900
                spot = (cx, min(cy + 0.06 * h, h * 0.97))
                self.log_warning(f"点开「{o['name']}」后详情没切过来（可能点击没生效）→ "
                                 f"补点卡片中部 @({int(spot[0])},{int(spot[1])})")
                self._click_item(it, f"[商店-补点 「{o['name']}」]", spot=spot)
            else:
                self.log_warning(f"点开「{o['name']}」后详情没切过来（可能点击没生效）→ 补点一次卡片")
                self._click_item(it, f"[商店-补点 「{o['name']}」]")
            f2, opened = self._shop_wait_detail(o["name"])
        if not opened:
            # 审计留图：新 UI 详情面板判据一旦失配，靠这张图离线核，不靠日志猜
            try:
                import cv2 as _cv2
                _d = os.path.join(os.path.dirname(os.path.dirname(
                    os.path.dirname(os.path.abspath(__file__)))), "logs", "shop_audit")
                os.makedirs(_d, exist_ok=True)
                _p = os.path.join(_d, time.strftime("%H%M%S") + "_detail_miss.png")
                _ok, _buf = _cv2.imencode(".png", f2)
                if _ok:
                    with open(_p, "wb") as _f:
                        _f.write(_buf.tobytes())
            except Exception:
                pass
            # 不点 X：右上角那颗 X 关的是**整个商店**（2026-11-29 实跑证实），
            # 点错卡片时只要不按购买，退出去重扫反而更贵。
            self.log_warning(f"点开「{o['name']}」没等到匹配的详情面板（面板可能还停在上一件）"
                             f"→ 这件不买")
            return False
        # 2026-12-24 新方案：商品可能被冻结、无法购买。
        # 详情面板若出现冻结文案、或没有黄色购买按钮、或点了按钮画面毫无变化，
        # 一律记入整轮冻结名单并跳过，绝不再试（防死循环）。
        # 只看右侧详情面板区域（cx > 0.62w）：货架上「已售罄」的旧商品（比如本周已买过的
        # 白神的笔记）会一直挂在那，整帧扫关键词会把正常商品误判成冻结（2026-12-24 实跑：
        # 怪味饮料详情面板明明正常、能买，却因货架上「已售罄」三字被判冻结跳过）。
        frozen_kws = ("冻结", "无法购买", "售罄", "暂不可买", "未解锁")
        _fw = f2.shape[1] if f2 is not None else 0
        txt = " ".join(it["t"] for it in self._texts(f2) if it["cx"] > _fw * 0.62)
        hit_kw = next((k for k in frozen_kws if k in txt), None)
        if hit_kw:
            self.log_warning(f"「{o['name']}」详情提示「{hit_kw}」→ 冻结不可买，跳过且不重试")
            self._shop_mark_frozen(o["name"])
            return False
        # 点开商品后右侧滑出详情面板，底部是**黄色大按钮**，上面写的是价格数字
        # （不是「购买」两个字），OCR 拿不到关键词，只能按色块定位。
        c = self._yellow_rect_center(f2, (0.55, 0.55, 0.98, 0.95))
        if not c:
            self.log_warning(f"「{o['name']}」没找到右侧的黄色购买按钮（可能冻结/按钮置灰）"
                             f"→ 这件不买，也不重试")
            self._shop_mark_frozen(o["name"])
            return False
        self.log_info(f"点击购买按钮 @({int(c[0])},{int(c[1])})")
        self.click(c[0], c[1])
        self.sleep(0.8)
        f3 = self._frame()
        diff = self._frame_diff(f2, f3)
        if diff < 0.6:
            self.log_warning(f"「{o['name']}」点了购买按钮但画面无变化（diff={diff:.2f}）"
                             f"→ 疑似冻结，不计数、不重试")
            self._shop_mark_frozen(o["name"])
            return False
        self.shop_bought_trip += 1
        self.shop_bought += 1
        self.shop_bought_cats.add(o["kind"])
        tried[o["name"]] = 99      # 已买过：不再被「随机刷出」复查重复加进名单
        self.stat["buy"].append((why, o["name"], o["price"]))
        self.sleep(0.5)      # 买完货架卡片会重排，等它落定再进下一步
        return True

    def _shop_wait_detail(self, name):
        """点开卡片后等详情面板滑出来并核对标题，返回 (最后一帧, 是否核对通过)。"""
        last = None
        for i in range(6):
            self.sleep(0.45 if i else 0.6)
            f = self._frame()
            if f is None:
                continue
            last = f
            if not self._shop_detail_open(f):
                continue
            if self._shop_detail_ok(f, name):
                return f, True
        return last, False

    def _shop_mark_frozen(self, name):
        """整轮记住冻结/无法购买的商品，避免各入口反复把它排进计划。"""
        frozen = getattr(self, "shop_frozen_names", None)
        if not isinstance(frozen, set):
            frozen = self.shop_frozen_names = set()
        frozen.add(name)
        tried = getattr(self, "shop_tried_names", None)
        if isinstance(tried, dict):
            tried[name] = 99

    def _shop_detail_ok(self, frame, name):
        """核对商品详情面板的标题，防止点错卡片买错东西。

        实拍 195626_shop.png：面板标题在右半区上方（「弹跳秘籍+」），是全页最大的字。
        2026-12-24 实跑踩坑：点「白神的训练手册」后详情面板其实还停在上一件
        「投射秘籍+」，但 OCR 没读到标题 → 旧逻辑「读不到就放行」直接去点了
        黄色购买按钮，差点花 100 金币买错东西。
        现在改成：读不到候选标题 → 返回 False（不放行）。调用方会轮询几秒等面板
        画出来，实在读不到就不买（宁可漏买，不可买错）。
        只要读到候选标题、且没有一个片段能和商品名对上，也判为点错。
        """
        # 2026-12-24 15:19 实跑（第6周周一 商店）：点「白神的笔记」前详情面板还开着
        # 「神之庇佑+」（100 金币），点击没生效后仍一路走到「点击购买按钮 @(1273,733)」，
        # 差点花 100 金币买错。旧判据只要标题里任意 2 字片段撞上名字就放行、且不打日志，
        # 无法复盘到底命中了哪个标题。改成：
        #   1) 以整串比对为主（标题去掉 +/空格 后 == 商品名，或互为子串，OCR 常见截断）；
        #   2) 通过/不通过都把候选标题写进日志，事后能查是哪个标题放过的；
        #   3) 纯数字串（价格「-100」「100」）不参与比对。
        h, w = frame.shape[:2]
        core = self._shop_core(name)
        if len(core) < 2:
            return True
        cands = [it for it in self._texts(frame)
                 if it["cx"] > w * 0.62 and it["cy"] < h * 0.40
                 and len((it["t"] or "").strip()) >= 2]
        if not cands:
            self.log_warning(f"详情面板标题区没读到文字（面板可能还停在上一件）→ 不放行「{name}」")
            return False
        for it in cands:
            t = self._shop_core(it["t"] or "")
            if len(t) < 2 or t.isdigit():
                continue
            ok = (t == core or core in t or (len(t) >= 3 and t in core))
            if not ok:
                # 标题被效果数值污染：「弹跳秘籍+」读成「弹跳+40」
                # 仅当公共前缀 ≥2 字、且前缀后剩下的全是数字时才认。
                n = 0
                while n < len(t) and n < len(core) and t[n] == core[n]:
                    n += 1
                if n >= 2 and t[n:].isdigit():
                    ok = True
            if ok:
                self.log_info(f"详情标题核对通过：「{name}」↔ 面板「{it['t']}」")
                return True
        self.log_warning(f"详情面板标题 {[it['t'] for it in cands][:3]} 与「{name}」对不上 → 不放行")
        return False

    def _yellow_rect_center(self, frame, roi=(0.55, 0.55, 0.98, 0.95)):
        """在指定区域里找**面积最大的黄色实心矩形**并返回中心（商店的购买按钮）。"""
        h, w = frame.shape[:2]
        x1, y1 = int(w * roi[0]), int(h * roi[1])
        x2, y2 = int(w * roi[2]), int(h * roi[3])
        sub = frame[y1:y2, x1:x2]
        if sub.size == 0:
            return None
        hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
        m = cv2.inRange(hsv, np.array([18, 110, 170]), np.array([38, 255, 255]))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best = None
        for c in cnts:
            bx, by, bw, bh = cv2.boundingRect(c)
            if bw < 100 or bh < 34:
                continue
            if not (2.0 < bw / max(bh, 1) < 8.0):
                continue
            if cv2.contourArea(c) < bw * bh * 0.55:
                continue
            if best is None or bw * bh > best[0]:
                best = (bw * bh, (x1 + bx + bw / 2, y1 + by + bh / 2))
        return best[1] if best else None


    def _leave_shop(self, items, frame):
        """退出商店。

        实机截图确认：右上角那颗 X 是**图标**，OCR 读不到「关闭」两个字，
        所以 `_leave` 会退化成按 ESC —— 而 ESC 在商店页没用，于是整轮卡在店里
        连点「已买 4 件」（2026-11-23 12:06 实测卡了 10 步）。
        这里改成：先按文字找，找不到就点右上角 X 的比例坐标 (0.843, 0.155)。
        """
        # 出店就把本次进店的名单/扫描状态清掉，下次进店重新扫一遍货架（玩家 2026-11-29）
        self.shop_scan_done = False
        self.shop_plan_queue = []
        self.shop_plan_pages = 0
        it = self._find(items, STOP_WORDS, exact=True)
        if it:
            self._click_item(it, "[关闭商店]")
            return True
        h, w = frame.shape[:2]
        self.log_info("商店没有可识别的关闭按钮 → 点右上角 X")
        self.click(int(w * 0.931), int(h * 0.161))
        return True


    def _price_near(self, items, item, frame):
        """道具卡片上/下的「N 元」价格，读不到返回 None。"""
        best, best_d = None, 1e9
        for it in items:
            m = re.search(r"(\d+)\s*元", it["t"].replace(" ", ""))
            if not m:
                continue
            d = abs(it["cy"] - item["cy"]) + abs(it["cx"] - item["cx"]) * 0.3
            if d < best_d:
                best, best_d = int(m.group(1)), d
        return best if best_d < 400 else None

    def _leave_top_right(self, items, frame, why=""):
        """点顶栏最右侧的「返回」箭头（图形按钮，OCR 读不到文字）。

        2026-11-23 21:04 实机验证：出行页、步行街「请选择1个扭蛋」三选一页，
        右上角都有同一个浅蓝底 ↩ 按钮，客户区比例 ≈ (0.95, 0.046)。
        连点两次：扭蛋三选一 → 出行页 → 每日页，且**不消耗当天行动**
        （第3周星期六精力始终 80/130，回来「训练」「出行」按钮都还在）。
        ESC / STOP_WORDS 在这两页都没用，所以不能走 _leave() 的 ESC 分支。
        """
        h, w = (frame.shape[:2] if frame is not None else (1080, 1920))
        base = frame.copy() if frame is not None else None
        self.log_info(f"[探笔记] 点右上角返回箭头 (0.95,0.046) {why}")
        self.click(int(w * 0.95), int(h * 0.046))
        self.sleep(0.8)
        f2 = self._frame()
        if base is not None and f2 is not None and self._frame_diff(base, f2) >= 1.2:
            return True
        # 备用坐标：HUD 最右那颗浅蓝 ↩ 实测在图内 (0.943, 0.065)，0.046 偏高了十几像素
        self.click(int(w * 0.943), int(h * 0.065))
        self.sleep(0.8)
        f3 = self._frame()
        if base is not None and f3 is not None and self._frame_diff(base, f3) >= 1.2:
            self.log_info("[探笔记] 备用坐标点中返回箭头，退出去了")
            return True
        # 2026-11-24 10:01 实跑：「请选择1个扭蛋」是强制弹窗 —— 无 X、无取消，
        # 右上角 HUD 返回（含备用坐标）点下去画面一点不变。这种页退不出去，得让调用方换策略。
        self.log_warning(f"[探笔记] 右上角返回无效（这一屏退不出去）{why}")
        return False

    def _leave(self, items, frame):
        """退出当前页面：先找关闭/取消，再点右上角 X。"""
        it = self._find(items, STOP_WORDS, exact=True)
        if it:
            self._click_item(it, "[关闭]")
            return True
        self.log_info("没有关闭按钮，按 ESC 退出")
        try:
            self.send_key("esc")
            return True
        except Exception as e:
            self.log_warning(f"ESC 失败: {e}")
        self.click_relative(0.955, 0.055)
        return True

    def _do_minigame(self, items, frame):
        """小游戏（拼图/游戏厅一类）：玩家规则里没有要玩，一律放弃退出。

        2026-12-25 17:16 实跑（第3周 周日：雪原合训「自动训练」选的拼图碎片，自动play）：
          拼图打完会出「游戏结束」结算页（本次得分/历史最高分/星级，画面里没有任何按钮）；
          旧逻辑对结算页按 ESC 5 次画面不动 → 「小游戏连续 5 次没能退出」直接停机。
          实拍验证：结算页单击 (0.5,0.72) 就继续（下一局或回每日页，整段约 1~2 分钟自己走完）。
          结算页不算失败次数，点一下继续。
        """
        joined = " ".join(it["t"] for it in items)
        if "游戏结束" in joined or any(k in joined for k in ("本次得分", "历史最高分")):
            self.log_info("[小游戏] 结算页（游戏结束/本次得分）→ 点 (0.5,0.72) 继续")
            self.minigame_tries = 0
            self.sleep(0.6)
            self.click_relative(0.5, 0.72)
            self.sleep(1.2)
            return True
        self.minigame_tries += 1
        if self.minigame_tries > 5:
            self.log_error("小游戏连续 5 次没能退出，暂停等人工处理", notify=True)
            return None

        it = self._find(items, ["放弃"], exact=True) or self._find(items, ["放弃"])
        if not it:
            for w in ("退出", "结束", "跳过", "关闭", "返回"):
                it = self._find(items, [w], exact=True)
                if it:
                    break
        if not it:
            self.log_warning(f"小游戏页没有放弃按钮，按 ESC。文字: {[i['t'] for i in items][:12]}")
            try:
                self.send_key("esc")
            except Exception as e:
                self.log_warning(f"ESC 失败: {e}")
            self.sleep(1.0)
            return True

        self.log_warning(f"进入小游戏，点「{it['t']}」放弃（规则里不去游戏厅）")
        self._shot(frame, "minigame")
        self._click_item(it, "[放弃小游戏]")
        self.sleep(1.2)

        f2 = self._frame()
        if f2 is not None:
            its2 = self._texts(f2)
            joined = " ".join(i["t"] for i in its2)
            ok = self._find(its2, ["确定", "确认", "是", "放弃"], exact=True)
            if ok:
                self.log_info(f"放弃确认弹窗，点「{ok['t']}」")
                self._click_item(ok, "[确认放弃]")
                self.sleep(1.0)
            if not any(k in joined for k in ("拼图碎片", "收回碎片", "拼图")):
                self.log_info("已退出小游戏")
                self.minigame_tries = 0
        self.stock_idx = 0
        self.stock_tries = 0
        self.stock_picked = False
        self.route = {}
        return True

    def _match_template(self, frame, name, threshold=0.85):
        """在 frame 里找 assets/templates/<name>，返回相对坐标 (rx, ry)。

        2026-11-24 去重：原来自己写 cv2.matchTemplate + 三档缩放循环，
        框架的 find_one(template=...) 已经做了多尺度/灰度/边缘/掩码，直接用它。
        这里保留一个薄壳，只是把「图片路径 → 相对坐标」这层业务约定包住。
        """
        try:
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            tpl = cv2.imread(os.path.join(root, "assets", "misc", name))
            if tpl is None or frame is None:
                return None
            box = self.find_one(template=tpl, threshold=threshold, frame=frame)
            if box is None:
                return None
            h, w = frame.shape[:2]
            self.log_info(f"模板 {name} 命中 score={box.confidence:.2f}")
            return (box.x + box.width / 2.0) / w, (box.y + box.height / 2.0) / h
        except Exception as e:
            self.log_warning(f"模板匹配失败 {name}: {e}")
            return None

    def _do_notice(self, items, frame):
        """游戏内公告页：点右上角 X 退出（模板优先，认不到才用固定右上角）。"""
        it = self._find(items, ["关闭", "返回", "退出"], exact=True)
        if it:
            self.log_info(f"公告页：点「{it['t']}」")
            self._click_item(it, "[公告 关闭]")
            self.sleep(1.0)
            return True
        pos = self._match_template(frame, "x_close.png")
        if pos:
            self.log_info(f"公告页：模板 × @({pos[0]:.3f},{pos[1]:.3f})")
            self.click_relative(pos[0], pos[1])
        else:
            self.log_warning("公告页：没匹配到 ×，点右上角固定位置")
            self.click_relative(0.939, 0.115)
        self.sleep(1.2)
        return True

    def _do_confirm_team(self, items, frame):
        """确认编队页：点「开始训练」真正开训。

        玩家 2026-11-23：「我把人员配好了，你直接点开始训练就行」。
        这页只做确认，不改人、不动笔记/器材（配人是玩家自己的事）。
        """
        it = self._find(items, ["开始训练"], exact=True) or self._find(items, ["开始训练"])
        if it:
            spot = self._yellow_btn_center(frame, it)
            if spot:
                self.log_info(f"点击「开始训练」@({int(spot[0])},{int(spot[1])}) [按黄色按钮定位]")
                self.click(spot[0], spot[1])
            else:
                self._click_item(it, "[确认编队-开始训练]")
            return True
        self.log_warning("确认编队页没读到「开始训练」，点右下角大黄按钮")
        self.click_relative(0.808, 0.848)
        return True

    def _do_train_offer(self, items, frame):
        """剧情里「要不要再练一组」的提议：选「那就开始吧」。

        玩家 2026-11-23 的取向是尽量练（推荐属性 +10 比跳过划算）；
        万一只读到「稍等一下」就点它，别停在这儿。
        """
        for want in ("那就开始吧", "开始吧", "就这样吧"):
            it = self._find(items, [want], exact=True)
            if it:
                self._click_item(it, f"[训练提议-{want}]")
                return True
        it = self._find(items, ["稍等一下", "稍后再说"], exact=True)
        if it:
            self.log_info("提议页没读到「那就开始吧」，选「稍等一下」跳过")
            self._click_item(it, "[训练提议-稍等]")
            return True
        self.log_warning("训练提议页没读到按钮 → 点底部黄色「继续」箭头")
        # 2026-11-28 08:38 实测：这类页面其实是剧情对话（正文 + 底部黄色 V 形箭头），
        # 原先是点 (0.5, 0.62)，落在对话框里没用，连点 6 步不动。箭头在 0.82。
        self.click_relative(0.5, 0.82)
        return False

    def _do_train_confirm(self, items, frame):
        """训练确认弹窗：优先「继续训练」恢复上一次中断的进度。

        「继续训练」= 接着上次没打完的那一轮（周次、局内精力都在）；
        旁边那个才是新开一轮。玩家 2026-11-23 明确：非正常退出后就点这里恢复。
        """
        it = self._find(items, ["继续训练"], exact=True) or self._find(items, ["继续训练"])
        if not it:
            it = self._find(items, ["开始训练", "确认"], exact=True)
        if not it:
            self.log_warning(f"训练确认页没有「继续训练」，按 ESC。文字：{[i['t'] for i in items][:10]}")
            self.send_key("esc")
            self.sleep(0.8)
            return True
        self.in_training = True
        self.log_info(f"训练确认：点「{it['t']}」（恢复中断）")
        self._click_item(it, "[继续训练]")
        self.sleep(1.5)
        return True

    def _do_stock(self, items, frame):
        """炒股小游戏（剧情支线）：三张股票卡 → 选一张 → 点「确定」。

        实测（2026-11-23 08:15）：这一页右上角有「跳过」但点了没反应，
        必须先选卡（选中后出现黄色角标、底部「确定」由灰变黄）才能推进，
        所以不能落到「小游戏」的放弃分支。

        卡片布局：横排三张，上部是类型标签（稳健型 / 平衡型 / 激进型），
        下面是公司名、说明、价格。点标签下方约 12% 屏高处即卡片中心。

        TODO 角色分支 —— 不同主训人员走不同支线，这张表的偏好以后按
        strategy.yaml -> routes.<角色>.stock 覆盖，字段留好：
            mode         随便选 / 按类型
            prefer_type  稳健型 / 平衡型 / 激进型
            max_steps    硬上限
        现在「随便选」= 轮换着点，不看盈亏。
        """
        cfg = self.route.get("stock") if isinstance(self.route.get("stock"), dict) else None
        cfg = cfg or (self._tuning().get("stock") or {})
        mode = str(cfg.get("mode") or "随便选")

        self.stock_tries += 1
        limit = int(cfg.get("max_steps") or 30)
        if self.stock_tries > limit:
            self.log_error(f"炒股小游戏连续 {limit} 步没走完，暂停等人工处理", notify=True)
            self._shot(frame, "stock_stuck")
            return None

        h, w = frame.shape[:2]
        texts = [i["t"] for i in items]
        joined = " ".join(texts)
        self._shot(frame, f"stock_{self.stock_tries:02d}")

        # 1) 走势 / 结算屏（标题「第N周股票走势」，有涨跌幅和最新价）：
        #    主按钮是「卖出」（黄色），点掉就进入下一段或退出小游戏。
        if "股票走势" in joined or any(k in joined for k in ("涨跌幅", "最新价")):
            self.stock_picked = False
            for w_ in ("卖出", "继续", "下一步", "确定", "确认"):
                it = self._find(items, [w_], exact=True)
                if it:
                    self.log_info(f"炒股：走势结算屏，点「{it['t']}」")
                    self._click_item(it, "[炒股 卖出]")
                    self.sleep(1.2)
                    return True
            self.log_warning(f"炒股走势屏没找到主按钮，点底部中间。文字：{texts[:12]}")
            self.click_relative(0.5, 0.86)
            self.sleep(1.2)
            return True

        # 1.5) 排名 / 总结屏（「炒股队收益排名」，只有底部一个「下一步」）：
        #      这页 OCR 只读出 11 段，选股锚点会误抓左边的名次数字「3」，
        #      连点 15 步不动（08:29 实测）。有「下一步」就直接走。
        nx = self._find(items, ["下一步"], exact=True)
        if nx:
            self.stock_picked = False
            self.log_info("炒股：收益排名/总结屏，点「下一步」")
            self._click_item(nx, "[炒股 下一步]")
            self.sleep(1.2)
            return True

        # 2) 已经选过卡：点「确定」交单
        if self.stock_picked:
            ok = self._find(items, ["确定", "确认"], exact=True)
            if ok:
                self.log_info("炒股：点「确定」交单")
                self._click_item(ok, "[炒股 确定]")
                self.stock_picked = False
                self.sleep(1.2)
                return True
            self.stock_picked = False

        # 2) 选卡：优先用类型标签当锚点，退而求其次用价格数字
        anchors = [i for i in items if i["t"].strip() in ("稳健型", "平衡型", "激进型", "保守型")]
        if not anchors:
            # 价格锚点必须成组（≥2 个不同 x 位置）才认 —— 排名页左边的名次
            # 「1/2/3/4」也是一个数字，单个数字会被误当成卡片连点 15 步（08:29）。
            prices = [i for i in items
                      if re.match(r"^\d{1,4}$", i["t"].strip())
                      and 0.55 < i["cy"] / h < 0.85]
            if len(prices) >= 2 and len({round(p["cx"] / w, 2) for p in prices}) >= 2:
                anchors = prices
        if anchors:
            anchors.sort(key=lambda i: i["cx"])
            want = str(cfg.get("prefer_type") or "").strip()
            pool = [a for a in anchors if a["t"].strip() == want] or anchors
            idx = self.stock_idx % len(pool)
            it = pool[idx]
            self.stock_idx += 1
            rx = it["cx"] / w
            ry = it["cy"] / h + (0.12 if it["t"].strip().endswith("型") else 0.04)
            self.log_info(f"炒股：选第 {idx + 1}/{len(pool)} 张「{it['t']}」（{mode}）")
            self.click_relative(rx, ry)
            self.stock_picked = True
            self.sleep(0.9)
            return True

        # 3) 认不出卡片：先点「确定」，再退到放弃，最后 ESC
        for w_ in ("确定", "放弃", "退出"):
            it = self._find(items, [w_], exact=True)
            if it:
                self.log_warning(f"炒股页没认出卡片，点「{it['t']}」脱身")
                self._click_item(it, "[炒股 脱身]")
                self.sleep(1.0)
                return True
        self.log_warning(f"炒股页完全认不出，按 ESC。文字：{texts[:12]}")
        self.send_key("esc")
        self.sleep(0.8)
        return True

    def _do_story(self, items, frame):
        """剧情/对话/事件：有黄卡片就按卡片打分，否则点「跳过」。"""
        cards = self._event_cards(frame, items)
        if cards:
            return self._do_event(items, frame)
        it = self._find(items, ["跳过"], exact=True) or self._find(items, ["点击屏幕继续"])
        if it:
            self._click_item(it, "[跳过剧情]")
            return True
        self.click_relative(0.5, 0.5)
        return True

    # 两种资源的上限指纹 —— **只作兜底**，不再当作分类的唯一依据。
    # 2026-11-23 玩家指出：局内精力上限会被道具提升（商店就有「精力上限+」），
    # 写死 130 一旦上限涨到 140+ 就认不出；局外专注也会溢出显示 202/150。
    # 现在的分类优先看**页面上下文**（hint），只有拿不到上下文时才退回数字指纹。
    CAPS = (150, 130)      # 局外体力 / 局内精力（兜底反推用）
    FOCUS_CAP = 150
    STAMINA_CAP = 130

    # 页面 → 资源类型。这两个页面各自只会出现一种资源，是比数字更硬的判定：
    #   每日页顶栏 ⚡ = 局内精力（上限可能被道具提升）；
    #   专注恢复弹窗 = 局外专注（账号级体力，上限 150、可溢出）。
    PAGE_RESOURCE = {
        "每日页": "stamina",
        "专注恢复": "focus",
        "体力恢复": "focus",
    }

    # 资源槽位（相对坐标 x1,y1,x2,y2）—— 玩家 2026-11-23 明确要求「位置固定就按位置读」。
    # 实测 1936x1119 截图：局内精力在每日页顶栏左 x389-597,y47-101；
    # 局外专注在顶栏右 x1369-1527,y62-97。用比例适配不同窗口尺寸。
    # 之前整屏扫描所有 a/b，底部属性条「1216/2533」被当精力读出 291/253，这是根因。
    RESOURCE_ROI = {
        "stamina": (0.18, 0.02, 0.33, 0.12),
        "focus":   (0.66, 0.02, 0.84, 0.12),
    }
    RESOURCE_B_MAX = 320   # 道具提升+溢出后的硬上限；属性条 b 都是 1600+，一律挡在外面

    # 顶栏金币（零用钱）：实测 1936x1119 截图 rel(0.567, 0.042)，纯数字 15/155/95/35。
    # 玩家 2026-11-23 16:25 要求：优先留 120 块，笔记继承扭蛋刷出来才买得起（egg.max_price=120）。
    GOLD_ROI = (0.52, 0.01, 0.63, 0.10)
    GOLD_KEEP = 120

    def _ab_kind(self, a, b, hint=None):
        """判断 a/b 是哪种资源。

        优先级：
          1. 页面上下文 hint（最硬）—— 调用方知道当前页只会显示哪一种资源；
          2. 数字指纹兜底 —— b 贴着已知上限（±8）才认，避免把 303/164 这种
             随机数字当体力写进 out_focus（2026-11-23 06:51 踩过）。
        上限会变（精力上限+道具 / 专注溢出），所以指纹不再是唯一依据。
        """
        if hint in ("focus", "stamina"):
            return hint
        # 无上下文时先挡 OCR 噪声：当前值远超上限（>1.5 倍）说明这两个数
        # 不是同一个 a/b（如 303/164、218/271 这类页面上别处的数字串一起）。
        # 正常溢出（202/150 = 1.35 倍）不受影响。
        if a > b * 1.5:
            return None
        if 143 <= b <= 158:
            return "focus"
        if 122 <= b <= 138:
            return "stamina"
        # 上限被提升过：b 比已知上限大一段也认（如精力上限涨到 160/170）。
        # 只认「刚好比 cap 大、且差得不离谱」，避免把任意大数当资源。
        if 158 < b <= self.FOCUS_CAP + 60:
            return "focus"
        if 138 < b <= self.STAMINA_CAP + 60:
            return "stamina"
        return None

    def _parse_ab(self, text):
        """把「38/130」解析成 (38, 130)；OCR 常把斜杠吞掉（37/130 → 「371130」）。

        踩坑（2026-11-23 06:12 OCR 探针实测）：顶栏那个数值读出来是「381130」，
        原来的正则要求必须有「/」，于是精力一直读成 None → 状态机拿 999 兜底
        → 精力 38 也照训不误。改为：先按 a/b 匹配，失败再按已知上限反推。

        ⚠️ 2026-11-23 06:49 玩家指出：**体力允许溢出**，顶栏会显示 202/150。
        原来这里（以及 `_read_stamina`）都有 `a <= b` 的校验，溢出值会被整条丢掉
        —— 日志里「局外专注」一直 None/None 就是这么来的。更糟的是 OCR 吞掉斜杠时
        「202150」会退化成 (20,150)，把 202 读成 20，于是又去补药，越补越溢。
        现在放宽到 `a <= cap * 2`（够容纳溢出，又不至于把乱码当数值）。
        """
        s = (text or "").replace(" ", "").replace("＋", "+")
        # 斜杠还在：从每个「/」往前取 1~3 位，取第一个数值合法的组合。
        # 不能用「从头贪婪匹配」——OCR 常把 ⚡ 图标读成杂字粘在前面，
        # 实测顶栏「91/130」读成「3 91/130」，去掉空格后是「391/130」，
        # 贪婪正则给出 a=391，被 `a <= b*2` 拒掉 → 精力这一帧不更新、沿用旧值 130
        # → 「精力已满」误判 → 三选一跳过精力去选属性（玩家 2026-11-28 抓到）。
        # 所以从斜杠往左逐个长度试，先短后长，找到合法的就收。
        for pos in (m.start() for m in re.finditer("/", s)):
            tail = s[pos + 1:]
            mt = re.match(r"(\d{2,3})(?!\d)", tail)
            if not mt:
                continue
            b = int(mt.group(1))
            for ln in (3, 2, 1):          # 先长后短：391/130 先试 391（非法），再试 91（对）
                st = pos - ln
                if st < 0:
                    continue
                head = s[st:pos]
                if not head.isdigit():
                    continue
                a = int(head)
                if 0 <= a <= b * 2:
                    return a, b
        m = re.search(r"(\d{1,3})/(\d{2,3})(?!\d)", s)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if 0 <= a <= b * 2:
                return a, b
        if not re.fullmatch(r"\d{3,6}", s):
            return None
        for cap in self.CAPS:
            cs = str(cap)
            if not s.endswith(cs):
                continue
            pre = s[: -len(cs)]
            for cand in (pre, pre[:-1] if len(pre) > 1 else ""):
                if cand.isdigit() and 1 <= len(cand) <= 3:
                    a = int(cand)
                    if 0 <= a <= cap * 2:
                        return a, cap
        return None

    def _read_stamina(self, items, frame, page=None):
        """分别读两种资源 —— 完全不同的东西，绝不能混用。

        资源对照（2026-11-23 玩家两次当面纠正 + MCP 探针实测）：
          * **局内「精力」上限约 130，会被道具提升**：每日页顶栏 ⚡ 38/130。
            训练消耗它，决定「今天训练还是休息」；**只有局内事件(精力+10)
            和周日公园(+30/+70) 能补，药水补不了它**。
          * **局外「专注」上限 150、可溢出**：账号级体力，不够开不了训练，
            弹「专注恢复」时用道具补（不用钻石）。不参与训练/休息决策。

        分类优先级（2026-11-23 玩家指出上限会变，弃用「只靠数字指纹」）：
          1. **页面上下文**：每日页一定是局内精力、专注弹窗一定是局外专注；
          2. 数字指纹（b 贴着上限）兜底；上限疑似被提升时按相邻区间放宽。
        上限优先用本次 OCR 读到的 b（道具提升后能跟上），只有明显是 OCR 抖动
        （比已知上限差 1~6，如 134/136）时才保留旧上限，避免卡住不更新。
        """
        h = frame.shape[0] if frame is not None else 1080
        w = frame.shape[1] if frame is not None else 1920
        hint = self.PAGE_RESOURCE.get(page) if page else None
        for it in items:
            ab = self._parse_ab(it["t"])
            if not ab:
                continue
            a, b = ab
            # 体力可以溢出（202/150 是实测见到的真实状态），所以不能要求 a <= b
            if not (0 <= a <= b * 2):
                continue
            # 硬上限：资源上限最高也就 150+道具，b>320 必是属性条/金币（如 1216/2533）
            if b > self.RESOURCE_B_MAX:
                continue
            # 位置决定类型（比 hint 更硬）：顶栏左槽=精力、右槽=专注。
            # 专注恢复弹窗没有顶栏、文字在画面中央，这种页退回数字指纹判断。
            kind = None
            if page not in ("专注恢复", "体力恢复"):
                cx, cy = it.get("cx", 0) / w, it.get("cy", 0) / h
                for k, (x1, y1, x2, y2) in self.RESOURCE_ROI.items():
                    if x1 <= cx <= x2 and y1 <= cy <= y2:
                        kind = k
                        break
                if kind is None:
                    continue                      # 不在任何资源槽位 → 别处的数字，丢掉
                # 类型与上限对不上（如左槽读到 b=150）说明 OCR 串行了，也丢掉
                lo, hi = ((110, 220) if kind == "stamina" else (140, 320))
                if not (lo <= b <= hi):
                    continue
            else:
                kind = self._ab_kind(a, b, hint=hint)
            if kind not in ("focus", "stamina"):
                continue
            if kind == "focus":
                self.out_focus = a
                self.out_focus_max = self._settle_cap(b, self.out_focus_max,
                                                      self.FOCUS_CAP)
            elif kind == "stamina":
                self.stamina = a
                self.stamina_max = self._settle_cap(b, self.stamina_max,
                                                    self.STAMINA_CAP)
        # 2026-12-24 新 UI 兜底：整屏 OCR 会把顶栏 ⚡ 读成 3/B 并把「/」吞成 1
        #（实测 '3 71130' 被 _parse_ab 误解析成 37/130、'B 821130' 解析失败 → 精力 None）。
        # 直接裁出数字槽（避开闪电图标）放大 4 倍 OCR，5 张实拍全部读成 '7/130' '82/130' '117/130'。
        if page not in ("专注恢复", "体力恢复") and frame is not None:
            vis = self._read_stamina_visual(frame)
            if vis:
                a, b = vis
                self.stamina = a
                self.stamina_max = self._settle_cap(b, self.stamina_max,
                                                    self.STAMINA_CAP)

    # 顶栏左侧⚡数字槽（已避开闪电图标：图标 x 0.211~0.229）
    STAMINA_NUM_ROI = (0.234, 0.020, 0.335, 0.078)

    def _read_stamina_visual(self, frame):
        """裁剪顶栏精力数字槽放大 OCR，返回 (a, b) 或 None。"""
        if frame is None:
            return None
        try:
            h, w = frame.shape[:2]
            x1, y1, x2, y2 = self.STAMINA_NUM_ROI
            roi = frame[int(y1 * h):int(y2 * h), int(x1 * w):int(x2 * w)]
            if roi.size == 0:
                return None
            big = cv2.resize(roi, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
            res = self._gain_ocr().ocr(big) or []
            txt = " ".join(str(l[1][0]) for l in
                           (res[0] if res and isinstance(res[0], list) else res))
        except Exception:
            return None
        s = txt.replace(" ", "")
        m = re.search(r"(\d{1,3})/(\d{2,3})", s)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
        else:
            # 斜杠丢了：按已知上限反推（裁掉了图标，前面剩下的就是 a）
            s2 = re.sub(r"^[^\d]+", "", s)
            if not re.fullmatch(r"\d{3,7}", s2):
                return None
            a = b = None
            for cap in self.CAPS:
                cs = str(cap)
                if not s2.endswith(cs):
                    continue
                pre = s2[:-len(cs)]
                if pre.isdigit() and 1 <= len(pre) <= 3 and 0 <= int(pre) <= cap * 2:
                    a, b = int(pre), cap
                    break
            if a is None:
                return None
        if not (0 <= a <= b * 2) or not (110 <= b <= 220):
            return None
        return a, b

    def _read_gold(self, items, frame):
        """读顶栏金币（零用钱）—— 固定位置，只认 GOLD_ROI 里的纯数字。

        玩家 2026-11-23 16:25：「优先级改一下，优先保证有 120 块钱，
        要不然笔记刷出来买不了」。笔记继承扭蛋上限 120（strategy.yaml egg.max_price），
        商店若把钱花到 120 以下，笔记刷出来就只能眼看着错过。

        实测金币在顶栏 rel(0.567, 0.042)，是纯数字（15/155/95/35），旁边
        rel 0.649 的「-130」是购买飘字，靠 ROI 右边界 0.63 排除。
        不做「按全局找最大纯数字」这种事——那是之前精力读成鬼值的老毛病。
        """
        if frame is None:
            return None
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = self.GOLD_ROI
        for it in items:
            cx, cy = it.get("cx", 0) / w, it.get("cy", 0) / h
            if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                continue
            t = (it["t"] or "").strip().replace(",", "")
            # 金币是纯数字；带斜杠/中文的是精力或其他槽位，别认
            # 2026-12-25 实跑：买完 60 元卡后金币剩 6，旧规则 \d{2,6} 丢掉 → 沿用旧值 66
            # → 以为还买得起 60 元的卡，在自动训练弹窗空转。改成 1 位也认。
            if re.fullmatch(r"\d{1,6}", t):
                gold = int(t)
                # 金币不会是 3 位数以下的精力上限误读（这里只要位置对就认）
                self.gold = gold
                return gold
        return None

    def _settle_cap(self, read, old, default):
        """决定用哪个上限：优先本次读到的 b，过滤掉 OCR 的小抖动。

        read=134、default=130（差 4）→ 判成抖动，沿用旧值/默认；
        read=160、default=130（差 30）→ 是真提升，采纳 160。
        """
        base = old or default
        if read and abs(read - base) <= 4:
            return base                     # 抖动（±4，覆盖实测的 134/136/127），保留原上限
        if read and read >= base + 5:
            return read                     # 上限真的提升了
        return base

    def _orange_spots(self, frame):
        """右侧训练项列上的黄色小圆标：找橙色像素团的中心。"""
        h, w = frame.shape[:2]
        x1, x2 = int(w * 0.86), int(w * 0.995)
        y1, y2 = int(h * 0.05), int(h * 0.95)
        roi = frame[y1:y2, x1:x2]
        b = roi[:, :, 0].astype(int)
        g = roi[:, :, 1].astype(int)
        r = roi[:, :, 2].astype(int)
        mask = (r > 195) & (g > 90) & (g < 205) & (b < 115)
        ys, xs = np.nonzero(mask)
        if len(ys) == 0:
            return []
        clusters = []
        for y, x in zip(ys.tolist(), xs.tolist()):
            for c in clusters:
                if abs(c["cy"] - y) < 26 and abs(c["cx"] - x) < 40:
                    c["ys"].append(y)
                    c["xs"].append(x)
                    c["cy"] = sum(c["ys"]) / len(c["ys"])
                    c["cx"] = sum(c["xs"]) / len(c["xs"])
                    break
            else:
                clusters.append({"ys": [y], "xs": [x], "cy": y, "cx": x})
        return [(x1 + c["cx"], y1 + c["cy"]) for c in clusters if len(c["ys"]) >= 40]

    def _read_pct(self, items):
        """读「失败率 X%」。

        2026-11-23 离线复检 sweep 截图发现：OCR 有时把「失败率0%」切成
        「失败率0」+「%」两个框，带 % 的正则会漏读 → 先按无 % 的写法兜一层。
        """
        for it in items:
            m = re.search(r"失败率\s*(\d+)", it["t"].replace(" ", ""))
            if m:
                return int(m.group(1))
        for it in items:
            m = re.search(r"^(\d+)\s*%$", it["t"].replace(" ", ""))
            if m:
                return int(m.group(1))
        return None

    def _read_pct_visual(self, frame, items=None):
        """失败率气泡局部放大补读（2026-12-24 新方案）。

        全帧 OCR 偶尔把「失败率 7%」拆成「失败率」「%」并整个丢掉中间数字
        （实测第1周星期五 7% 帧），导致训练项页读数失败停机。
        优先按全帧读到的「失败率」位置动态取 ROI，读不到标签时退回固定区域。
        """
        if frame is None:
            return None
        h, w = frame.shape[:2]
        cx, cy = 0.765 * w, 0.15 * h
        if items:
            hit = next((it for it in items if "失败率" in str(it.get("t") or "")), None)
            if hit:
                cx, cy = float(hit["cx"]), float(hit["cy"])
        x0, x1 = max(0, int(cx - 0.065 * w)), min(w, int(cx + 0.065 * w))
        y0, y1 = max(0, int(cy - 0.045 * h)), min(h, int(cy + 0.045 * h))
        roi = frame[y0:y1, x0:x1]
        roi = cv2.resize(roi, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        ocr = self._gain_ocr()
        res = ocr.ocr(roi) or []
        txt = " ".join(line[1][0] for line in
                       (res[0] if res and isinstance(res[0], list) else res))
        m = re.search(r"失败率\s*(\d+)", txt.replace(" ", ""))
        if m:
            return int(m.group(1))
        # 数字被单独切出来（'7' '失败率' '%'）时，取独立 1~2 位数字
        nums = re.findall(r"(?<!\d)(\d{1,2})(?!\d)", txt)
        if nums:
            return int(nums[0])
        return None

    SKILLS = ["投射", "弹跳", "防守", "体能", "运控", "意识"]
    # 【2026-11-26 玩家定版】进训练项页时游戏默认选中的永远是「投射」，详情已经展开。
    # 以前靠「深蓝高亮」猜，11-26 10:54 那轮猜成了「体能」，于是把投射当普通项去点开 ——
    # 点默认项 = 确认开训，直接撞剧情、这次训练作废。现在写死，不猜。
    DEFAULT_ITEM = "投射"
    # 被训练的「主力」，他自己不算队友（录制 122 张训练项页帧里 119 张都有她）
    # 只用于识别**粘连词**（「百希雅」=百目鬼+希雅，含主力名且超 2 字 → 判为拼接产物）。
    # 2026-11-23 起不再用它从队友里剔人：主训每局会换，靠 _resident_names 自动判。
    MAIN_CHAR = "希雅"
    # 场上角色的口径（玩家 2026-11-23 定稿）：
    #   「经理也是算作队友的」，而且训练项页根本没有「替补 / 解说」这类标签，
    #   所以**场上站着的都算队友**（含经理、含主训本人），不做任何名字级剔除。
    #   恒在场的角色对每个训练项都是 +1，不影响排名；剔掉反而会因为某帧 OCR
    #   漏读而让那个训练项少算一分。只保留通用护栏（训练项名 / 粘连词 / 加成浮层词）。
    # 出现在球场上但明显不是人名的词：加成浮层条目 + 出行地点名
    MATE_STOP_WORDS = ("加成", "队友", "表情", "倍率", "一致", "额外", "组合", "概率",
                       "上限", "游戏厅", "公园", "餐厅", "步行街", "散步", "野餐", "划船")

    def _badge_blobs(self, frame):
        """全图所有橙色小人角标的圆心 [(x, y), ...]。

        【2026-11-24 13:00 玩家质疑＋实测改造】玩家问「不可能会有一整天都没有角标
        的情况，是不是角标识别不准」——对，是识别不准。旧 `_badge_near` 把搜索框
        绑在 OCR 文本框上（`框右边缘 -40px ~ +190px`），有两个失效点：

          1. OCR 框一旦偏了（日志里见过「文字框偏了 99px」），搜索框跟着偏，
             角标就跑到框外；
          2. 角标本身离胶囊右边缘约 83~87px（1600x900 实测），只要框宽多读进去
             一截（比如把「Lv.1」并进框），搜索框起点右移，角标被切成两半，
             面积/宽高比双重不过 → 判「没有」。

        改成先全图扫一遍橙色小圆、再按纵向就近归属（见 `_badge_near`），
        完全不看 OCR 框的横向位置。575 张真实训练项页帧实测：
        **每帧 1~6 个角标，0 张是「全无」**（1个:3 帧 / 2个:55 / 3个:198 /
        4个:259 / 5个:58 / 6个:2，均值 3.5）。
        也就是说「六项全无角标」在真实对局里不存在 —— 出现即坏帧。
        """
        h, w = frame.shape[:2]
        sx, sy = w / 1920.0, h / 1080.0
        # 【2026-11-29 玩家反馈「第四周根本没看训练选项」】第 4 周的训练项胶囊是**橙色**的
        # （浅橙 H≈16 / S≈143），和角标撞色。原来按 BGR 判（r>195, 105<g<195, b<95），
        # 胶囊边缘的 b≈95~110 也过线 → 角标和胶囊连成一大坨 → 轮廓超尺寸被丢掉。
        # 实拍 W4D2：全图只剩 1 个角标能对上 5 个训练项，等于只有一项被评估。
        # 角标本身是**满饱和**橙（S≈255），胶囊是浅橙（S≈143），用饱和度一刀切开：
        # W1/W4 两帧实测 4 个 / 5 个，位置全对。
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        hh = hsv[:, :, 0].astype(int)
        ss = hsv[:, :, 1].astype(int)
        vv = hsv[:, :, 2].astype(int)
        m = ((hh >= 8) & (hh <= 28) & (ss >= 190) & (vv >= 200)).astype(np.uint8)
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for c in cnts:
            bx, by, bw, bh = cv2.boundingRect(c)
            # 尺寸按 1920x1080 折算（玩家改过窗口大小：1600x900 下角标只有 35px）
            # 下限 16→26：橙色商品图标（防守行的橙汁 18x22）会被饱和度掩码扫出来，
            # 用尺寸下限挡掉，比只靠横向阈值稳（角标最小实测 34px / 1600 宽）。
            if not (26 * sx <= bw <= 52 * sx and 26 * sy <= bh <= 52 * sy):
                continue
            if not (0.6 < bw / max(bh, 1) < 1.7):
                continue
            if bw * bh < 260 * sx * sy:
                continue
            out.append((bx + bw / 2.0, by + bh / 2.0))
        return out

    def _badge_near(self, frame, row, blobs=None):
        """训练项行对应的橙色小人角标圆心；没有就返回 None。

        单行便捷接口（证据脚本 / CoreProbe 用）。批量判定请用 `_badges_for_rows`，
        它做了一对一分配，避免两行抢同一个角标。
        """
        return self._badges_for_rows(frame, [row], blobs).get(0)

    def _badges_for_rows(self, frame, rows, blobs=None):
        """给每个训练项行分配角标，**一对一**（一个角标只能用一次）。返回 {行下标: 圆心}。

        匹配方式（2026-11-24 改）：只看纵向，不看 OCR 框的横向位置。
          · 横向只要落在训练项条目列（`x > 0.62w`）即可 —— 角标贴在胶囊右上角外侧；
          · 纵向按 `|角标y - 训练项行cy|` 从小到大贪心分配，每个角标、每一行各用一次。

        为什么要一对一：训练项行间距实测约 108px，半距 54px。若阈值宽于半距，相邻两行
        会同时「认领」同一个角标 → 本来没人的那项被判成有人，白采一轮还拉低排名。
        贪心分配把这类抢用直接消掉。

        阈值依据（1600x900 实测）：角标 y 比对应训练项行中心高 43~45px（=0.048h），
        取 0.055h（≈49.5px）刚好覆盖，又明显小于半距 54px。

        横向阈值：实测角标落在 0.185~0.945w 里的**右段**，但真正能对上的集中在
        0.847~0.966w（40 帧抽样直方图：0.9 桶 136 个、0.8 桶 6 个全是橙色商品图标）。
        取 0.84w 挡掉图标和球场上的橙色球衣（那些都在 0.62w 左边）。
        """
        if blobs is None:
            blobs = self._badge_blobs(frame)
        out = {}
        if not blobs or not rows:
            return out
        h, w = frame.shape[:2]
        dy_max = 0.055 * h
        pairs = []
        for ri, r in enumerate(rows):
            for bi, (bx, by) in enumerate(blobs):
                if bx < 0.84 * w:
                    continue
                dy = abs(by - r["cy"])
                if dy > dy_max:
                    continue
                pairs.append((dy, ri, bi))
        pairs.sort()
        used_r, used_b = set(), set()
        for dy, ri, bi in pairs:
            if ri in used_r or bi in used_b:
                continue
            used_r.add(ri)
            used_b.add(bi)
            out[ri] = blobs[bi]
        return out

    def _skill_rows(self, items, w, min_x=0.70):
        """右侧训练项条目（六项之一），并把被 OCR 切碎的名字拼回来。

        【2026-11-29 玩家报「整个第四周都没看训练选项」】第 4 周的橙色胶囊对比度低，
        「防守」被 OCR 切成「防」+「守」两个框（同 y、x 相差 35px，conf 都在 0.99）。
        旧写法要求整词命中 → 六项只认到五项，防守那一项永远不参与评比，
        相当于每次都少看一个选项。这里按「同一行 + 横向相邻 + 拼起来是训练项名」补回。
        """
        cand = [it for it in items if (it.get("t") or "").strip()
                and it["cx"] / w >= min_x]
        rows, used, seen = [], set(), set()
        for i, it in enumerate(cand):
            t = (it["t"] or "").replace(" ", "")
            if t in self.SKILLS:
                rows.append(it)
                used.add(i)
                seen.add(t)
        for i, a in enumerate(cand):
            if i in used:
                continue
            ba = a.get("b")
            if ba is None:
                continue
            for j, b in enumerate(cand):
                if j == i or j in used:
                    continue
                bb = b.get("b")
                if bb is None:
                    continue
                if abs(ba.y - bb.y) > 16 or abs(ba.height - bb.height) > 16:
                    continue
                if bb.x < ba.x:                  # 只按「左段 + 右段」拼
                    continue
                if bb.x - (ba.x + ba.width) > 60:   # 中间隔着别的字，不是同一个词
                    continue
                merged = ((a["t"] or "") + (b["t"] or "")).replace(" ", "")
                if merged in self.SKILLS and merged not in seen:
                    rows.append({"t": merged,
                                 "cx": (ba.x + bb.x + bb.width) / 2.0,
                                 "cy": (a["cy"] + b["cy"]) / 2.0,
                                 "b": None})
                    seen.add(merged)
                    used.update({i, j})
        rows.sort(key=lambda x: x["cy"])
        return rows

    def _court_names(self, items, frame):
        """球场上站着的角色名（队友 + 主力），名字是 2~5 个字的小标签。

        2026-11-23 实测坐标（1920x1080，训练项页）：球队经理(364,443)、真崎(555,448)、
        百目鬼(684,441)、希雅(888,455)，都落在 y≈0.41 这一行。

        【2026-11-26 玩家纠正】「球队经理也不是每个训练都在的，也是有概率出现的。
        跟普通的人一样，只是他的权重会比较大。」——旧注释写「经理是场边常驻、必须排除」，
        是错的。1124 次读数实盘复核：
          · 经理出现 283 次 = 25.1%，和普通支援（百目鬼 28.5% / 真崎 27.9% /
            佐久间 27.4% / 闪堂 28.6%）同一量级，**不是常驻**；
          · 同一天的多训练项里，235/298（79%）是「有的项有经理、有的没有」；
          · 只有主训本人 希雅 是 100% 出场（每项都在，对排名只是常数偏移）。
        所以经理按「读到名字才算」处理：命中 manager_names 才按 manager_weight 计分，
        没读到就不加分，绝不假定它在场。
        """
        h, w = frame.shape[:2]
        out = []
        for it in items:
            t = it["t"].replace(" ", "")
            if not (0.30 < it["cy"] / h < 0.52 and 0.03 < it["cx"] / w < 0.80):
                continue
            if not self._is_mate_name(t):
                continue
            if t not in out:
                out.append(t)
        return out

    def _is_mate_name(self, t):
        """是不是一个可信的队友名。

        粘连词必须丢掉：OCR 会把相邻两个名字标签合成一个框，实测见过
        「百希雅」（=百目鬼+希雅）、「晞雅鬼」。它们含主力名字希雅又超过 2 个字，
        一律判为拼接产物 —— 否则每帧都能凭空多算一个队友。

        加成浮层也要防：05:29 实测点开训练项时偶尔会弹出左侧那四张加成卡，
        OCR 把「属性加成」「表情一致」当成了站在场上的队友，白送 2 分，
        直接把错的选项顶到第一。所以这类词一律不认。
        """
        if not re.fullmatch(r"[\u4e00-\u9fa5]{2,5}", t):
            return False
        if t in self.SKILLS:
            return False
        if any(w in t for w in self.MATE_STOP_WORDS):
            return False
        # 粘连词：含**任意一个已知主角名**且超过 2 字 → 判为「两个名字粘一起」。
        # 不再只看写死的 MAIN_CHAR：主训每局会换（希雅 / 闪堂 …），
        # 名字池随每轮识别结果自动扩充，见 _remember_main_char。
        if len(t) > 2 and any(n in t for n in self.known_main_chars):
            return False
        return True

    def _decide(self, items, frame):
        """训练项页的「决定」：**不判颜色**，OCR 读不到就用锚点定位按钮。

        实测（22:33，第4周训练项全 MAX）：这时的「决定」是白底按钮
        BGR≈(152,212,211)，被「只有黄色才点」的保护挡掉，结果在训练项页空转 15 步。
        又实测（2026-11-23 05:19）：黄底白字的「决定」OCR 有时整块读不出来，
        exact 匹配失败 → 页面判定和点击一起失灵。

        2026-11-24 11:20 实跑又出现 3 次「没读到决定」，说明这个兜底不是偶发。
        原来兜底是死坐标 (0.926, 0.831)，但「决定」按钮**按训练项换版式、位置不固定**
        （见 anchors.json 里 训练项页_决定_1..4，四套区域的 y 差了近 200px），
        死坐标只能碰运气。现在改成：先问框架「决定按钮的像素在哪」（模板匹配），
        命中就点它自己的中心；锚点也没命中（画面被浮层盖住）才退回死坐标。
        """
        it = self._find(items, ["决定"], exact=True)
        if it:
            self._click_item(it, "[决定-开训]")
            return True
        if self._click_confirm(items, frame):
            return True
        name, box = self._anchor_find("训练项页", frame)
        if box is None:
            # 这一步用的 frame 通常是「点训练项条目之前」那一帧，按钮可能还在动画里
            # （2026-11-24 11:23 实测 3 次读不到「决定」，就是卡在加成飘字的过渡帧）。
            # 等半秒重新取一帧再匹配，比直接退回经验坐标可靠。
            self.sleep(0.5)
            f2 = self._frame()
            if f2 is not None:
                name, box = self._anchor_find("训练项页", f2)
        if box is not None:
            cx, cy = box.x + box.width / 2, box.y + box.height / 2
            self.log_info(f"没读到「决定」文字 → 锚点 {name} 定位 ({int(cx)},{int(cy)})")
            self.click(cx, cy)
            return True
        # 锚点也没命中（画面被浮层挡）：退回经验坐标（1080p：x≈0.926、y≈0.83）
        self.log_warning("没读到「决定」文字、锚点也没命中，按经验坐标点右下角")
        self.click_relative(0.926, 0.831)
        return True

    def _selected_skill(self, frame, rows):
        """从当前帧认出「深蓝高亮」的训练项条目 = 游戏默认选中的那一项。

        实测两帧（2026-11-23 20:37）：
          W1D4 点开弹跳后：选中态整条带 亮度≈124、B-R≈9（深藏青）；
                            其余 亮度≈170~189、B-R≈95~117（浅蓝底）。
          10:13 调试帧：    选中态 亮度≈102、B-R≈24；其余 亮度≈168~179、
                            B-R≈-76~-116（橙底）。
        所以判据用「明显更暗 + B 不远高于 R」，两种皮肤都成立，也不会把黄色
        角标 / 「决定」按钮误当选中态。认不出返回 None，调用方走保守路径。
        """
        try:
            h, w = frame.shape[:2]
            sx, sy = w / 1920.0, h / 1080.0
            best, best_dark = None, None
            for r in rows:
                cx, cy = r["cx"], r["cy"]
                x0, x1 = max(0, int((cx - 180) * sx)), min(w, int((cx + 180) * sx))
                y0, y1 = max(0, int((cy - 30) * sy)), min(h, int((cy + 30) * sy))
                if x1 <= x0 or y1 <= y0:
                    continue
                roi = frame[y0:y1, x0:x1]
                b = float(roi[:, :, 0].mean())
                g = float(roi[:, :, 1].mean())
                rr = float(roi[:, :, 2].mean())
                bright = (b + g + rr) / 3.0
                if bright < 155 and (b - rr) < 60:
                    if best_dark is None or bright < best_dark:
                        best, best_dark = r["t"], bright
            return best
        except Exception:
            return None

    # ===== 2026-12-24 新方案「极寒营地」训练项识别与打分 =====
    # 底部 6 项属性槽位（相对坐标）：name, 行 x0, x1, 行 cy
    # x1 放宽到 0.40/0.70：旧版 -11 的第二个「1」会伸出蓝色六边形右沿，
    # 0.35/0.65 会把末位裁掉，导致 -11 被误读成 -1（2026-12-24 审计发现）。
    GAIN_ROWS = [
        ("投射", 0.20, 0.40, 0.795), ("体能", 0.50, 0.70, 0.795),
        ("弹跳", 0.20, 0.40, 0.868), ("防守", 0.50, 0.70, 0.868),
        ("运控", 0.20, 0.40, 0.939), ("意识", 0.50, 0.70, 0.939),
    ]
    # 2026-12-24：ROI 左缘从 0.13 扩到 0.05，覆盖温度计三行营地卡片
    # （「球场 Lv.4 / 餐车 Lv.1 / 营舍 Lv.3」）；旧 ROI 只框住右侧增量数字，
    # 读不到建筑名与等级，没法做「最低级建筑补偿」。
    THERMO_ROI = (0.05, 0.25, 0.30, 0.65)
    BLD_NAMES = ("球场", "餐车", "营舍")

    def _gain_ocr(self):
        """颜色掩膜小数字专用的 OCR 实例（懒加载，避免每帧初始化）。"""
        if getattr(self, "_gain_ocr_inst", None) is None:
            from onnxocr.onnx_paddleocr import ONNXPaddleOcr
            self._gain_ocr_inst = ONNXPaddleOcr(use_angle_cls=False, use_openvino=True)
        return self._gain_ocr_inst

    def _person_badge_targets(self, frame, rows):
        """右侧训练项右上角「小人头圆标」检测，返回 [(row, (cx,cy)), ...]。

        圆标三色对应左侧温度计三行营地：紫=营舍 / 橙=餐车 / 绿=球场。
        2026-12-24 实拍 134119 帧（第6周周3 训练项页）：圆标是「彩色圆底 + 白色小人头」，
        底色与训练项按钮的橙黄渐变/紫色高光同色，用颜色掩膜找圆会与按钮轮廓粘成一大块
        （旧实现在这帧直接 0 检出 → 坏帧停机）。改以**白色小人头**为种子：
          1) 白色掩膜（S<=70,V>=195）取连通域；
          2) 尺寸 13~30 x 19~36 px（1600 尺度）、宽高比 0.5~0.95、面积 150~560 ——
             实拍 5 个圆标白脸全部 20x27/21x28、面积 360~395；
          3) 白脸外 11~18px 环带必须有高饱和彩色底（占比 >= 0.65）；
             实拍 5 个圆标 0.79~0.83，页面其他白色小块 <= 0.61；
          4) 按行归属：|badge_cy - row_cy| <= 0.06h，每行取环分最高。
        「决定」按钮挡住的当前项圆标由 head_badge_skills 补齐（调用方处理）。
        """
        h, w = frame.shape[:2]
        sx, sy = w / 1600.0, h / 900.0
        if not rows:
            return []
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        H, S, V = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        white = ((S <= 70) & (V >= 195)).astype(np.uint8)
        white = cv2.morphologyEx(white, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
        xa = int(0.72 * w)
        white[:, :xa] = 0
        n, _lab, st, _cent = cv2.connectedComponentsWithStats(white, 8)
        cands = []
        for ci in range(1, n):
            bx, by, bw, bh, area = [int(v) for v in st[ci]]
            if not (int(13 * sx) <= bw <= int(30 * sx)
                    and int(19 * sy) <= bh <= int(36 * sy)):
                continue
            if not (0.50 <= bw / float(max(bh, 1)) <= 0.95):
                continue
            if not (int(150 * sx * sy) <= area <= int(560 * sx * sy)):
                continue
            ccx, ccy = bx + bw / 2.0, by + bh / 2.0
            y0, y1 = max(0, int(ccy - 34 * sy)), min(h, int(ccy + 34 * sy) + 1)
            x0, x1 = max(0, int(ccx - 34 * sx)), min(w, int(ccx + 34 * sx) + 1)
            if y1 <= y0 or x1 <= x0:
                continue
            yy, xx = np.mgrid[y0:y1, x0:x1]
            d = np.sqrt(((xx - ccx) / max(sx, 1e-6)) ** 2
                        + ((yy - ccy) / max(sy, 1e-6)) ** 2)
            ring = (d >= 11) & (d <= 18)
            if not ring.any():
                continue
            colored = ((S[y0:y1, x0:x1] >= 90) & (V[y0:y1, x0:x1] >= 120))[ring]
            frac = float(colored.mean()) if colored.size else 0.0
            if frac < 0.65:
                continue
            cands.append((ccx, ccy, frac))
        if not cands:
            return []
        out = []
        for r in rows:
            cy = float(r["cy"])
            best = None
            for ccx, ccy, frac in cands:
                if abs(ccy - cy) > 0.06 * h:
                    continue
                if best is None or frac > best[0]:
                    best = (frac, (ccx, ccy))
            if best is not None:
                out.append((r, best[1]))
        return out

    def _ocr_mask_digits(self, mask, scale=6):
        """把颜色掩膜转成白底黑字放大图，OCR 出数字文本。"""
        if not np.any(mask):
            return ""
        out = np.full((*mask.shape, 3), 255, np.uint8)
        out[mask > 0] = (0, 0, 0)
        out = cv2.resize(out, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        out = cv2.copyMakeBorder(out, 20, 20, 20, 20, cv2.BORDER_CONSTANT,
                                 value=(255, 255, 255))
        res = self._gain_ocr().ocr(out) or []
        return " ".join(line[1][0] for line in
                        (res[0] if res and isinstance(res[0], list) else res))

    def _read_gain_details(self, frame):
        """读当前展开训练项的预计属性增量（底部）与营地增量（温度计）。

        底部每项旁可能有 +N/-N（一加一减）或 +N/+M（两个加号），全部代数相加。
        温度计三行营地旁的增量同样代数相加，外层再乘 thermo_weight。
        识别方法：蓝色六边形=减号块，橙红数字=加号块；蓝框区域从橙红掩膜中剔除，
        分别二值化放大后 OCR，规避「+10 -5」粘连成「+105」这类 OCR 误读。
        6 张真实帧人工核对：底部 12/12、温度计 6/6 准确（含 -11 特例）。
        """
        h, w = frame.shape[:2]
        sx, sy = w / 1600.0, h / 900.0
        ocr = self._gain_ocr()
        bottom = 0.0
        parts = []
        for name, x0f, x1f, cyf in self.GAIN_ROWS:
            x0, x1 = int(x0f * w), int(x1f * w)
            y0, y1 = int((cyf - 0.035) * h), int((cyf + 0.035) * h)
            crop = frame[y0:y1, x0:x1]
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            H, S, V = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
            bm = ((H >= 92) & (H <= 125) & (S >= 120) & (V >= 150)).astype(np.uint8) * 255
            bm = cv2.morphologyEx(bm, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
            cnts, _ = cv2.findContours(bm, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            hexs = []
            lo, hi = int(22 * sx), int(65 * sx)
            for c in cnts:
                bx, by, bw, bh = cv2.boundingRect(c)
                if lo <= bw <= hi and lo * sy <= bh <= hi * sy:
                    # 同一行同一减号偶尔被轮廓-split/动画残影检出两次，按中心去重
                    if any(abs(bx - ox) < int(20 * sx) and abs(by - oy) < int(20 * sy)
                           for ox, oy, _, _ in hexs):
                        continue
                    hexs.append((bx, by, bw, bh))
            red = ((((H >= 160) | (H <= 28)) & (S >= 100) & (V >= 130)).astype(np.uint8) * 255)
            rm = red.copy()
            for bx, by, bw, bh in hexs:
                rm[max(by - 4, 0):by + bh + 4, max(bx - 10, 0):bx + bw + 36] = 0
            pl = re.findall(r"\d+", self._ocr_mask_digits(rm))
            if pl:
                val = int(pl[-1])
                bottom += val
                parts.append(f"{name}+{val}")
            for bx, by, bw, bh in hexs:
                xa, xb = max(bx - 12, 0), min(bx + bw + 36, crop.shape[1])
                ya, yb = max(by - 4, 0), min(by + bh + 4, crop.shape[0])
                mm = red[ya:yb, xa:xb]
                txt = self._ocr_mask_digits(mm)
                nums = re.findall(r"\d+", txt)
                if not nums:
                    continue
                val = int(nums[-1])
                # 数字个数按红色数字连通域（排除高度<20px 的减号）数：
                # 「-11」两个 1 在 1x 下 OCR 常只认出 1 个，但连通域是 2 个；
                # 「-1」只有 1 个连通域，不能按旧宽度 heuristics 强行判 11。
                cs, _ = cv2.findContours(mm, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                ndig = sum(1 for c in cs
                           if cv2.boundingRect(c)[3] >= int(20 * sy)
                           and cv2.boundingRect(c)[2] >= int(8 * sx))
                if ndig == 2 and len(nums) == 1:
                    val = int(nums[0] * 10 + nums[0]) if nums[0] == "1" else val
                bottom -= val
                parts.append(f"{name}-{val}")
            # 绿色胶囊 = 第二个加号（+1 等）：2026-12-24 新方案实测
            # 「投射 502 +18 +1」「运控 423 +10 +1」两个加号都要算进总和。
            # 绿胶囊 H≈80 S≈238，与橙红数字、蓝六边形色相都分开，不会误伤历史帧。
            gm = cv2.morphologyEx(
                ((H >= 65) & (H <= 95) & (S >= 150) & (V >= 140)).astype(np.uint8) * 255,
                cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            gcnts, _ = cv2.findContours(gm, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for c in gcnts:
                bx, by, bw, bh = cv2.boundingRect(c)
                if (int(50 * sx) <= bw <= int(100 * sx)
                        and int(30 * sy) <= bh <= int(70 * sy)
                        and cv2.contourArea(c) / (bw * bh) >= 0.5):
                    gp = crop[max(by - 3, 0):by + bh + 3, max(bx - 3, 0):bx + bw + 3]
                    gp = cv2.resize(gp, None, fx=5, fy=5, interpolation=cv2.INTER_CUBIC)
                    gres = ocr.ocr(gp) or []
                    gtxt = " ".join(l[1][0] for l in
                                    (gres[0] if gres and isinstance(gres[0], list) else gres))
                    m = re.search(r"\+?\s*(\d+)", gtxt)
                    if m:
                        val = int(m.group(1))
                        bottom += val
                        parts.append(f"{name}+{val}")
        # 温度计整块放大 OCR（球场 Lv.4 / 餐车 Lv.1 / 营舍 Lv.3 三行营地卡片）。
        # 2026-12-24：同时解析「每行建筑等级 + 每行增量」供建筑等级补偿使用：
        #   温度计三行从上到下 = 球场 / 餐车 / 营舍；增量数字与进度数字同行
        #   （如「8/25+14」），按 OCR 框中心 y 归到最近的建筑行。
        #   温度标签（-31℃ / -31C）要排除，否则会被当成某个营地的减益。
        tx0, ty0, tx1, ty1 = self.THERMO_ROI
        tp = frame[int(ty0 * h):int(ty1 * h), int(tx0 * w):int(tx1 * w)]
        tp = cv2.resize(tp, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        res = ocr.ocr(tp) or []
        tlines = res[0] if res and isinstance(res[0], list) else res
        tinfo = []
        for line in tlines:
            try:
                box, (t, sc) = line[0], line[1]
            except Exception:
                continue
            t = str(t or "").strip()
            if not t:
                continue
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            tinfo.append((t,
                          tx0 * w + (min(xs) + max(xs)) / 2.0 / 3.0,
                          ty0 * h + (min(ys) + max(ys)) / 2.0 / 3.0))
        row_y, levels = {}, {}
        for t, cx, cy in tinfo:
            for n in self.BLD_NAMES:
                if n in t:
                    row_y.setdefault(n, cy)
                    m = re.search(r"[Ll][Vv]\.?\s*(\d+)", t)
                    if m:
                        levels[n] = int(m.group(1))
        # OCR 有时把「球场 Lv.4」拆成「球场」+「Lv.4」两个框 → 按 y 就近配对
        for t, cx, cy in tinfo:
            m = re.fullmatch(r"[Ll][Vv]\.?\s*(\d+)", t)
            if not m or not row_y:
                continue
            n = min(row_y, key=lambda k: abs(cy - row_y[k]))
            if n not in levels and abs(cy - row_y[n]) < 0.035 * h:
                levels[n] = int(m.group(1))
        by_bld = {n: 0 for n in self.BLD_NAMES}
        for t, cx, cy in tinfo:
            if re.search(r"℃|°|[A-Za-z]$", t):
                continue          # 温度标签 / LV 框，不是增量
            nums = re.findall(r"([+-])\s*(\d+)", t)
            if not nums or not row_y:
                continue
            n = min(row_y, key=lambda k: abs(cy - row_y[k]))
            if abs(cy - row_y[n]) > 0.08 * h:
                continue
            for sign, num in nums:
                by_bld[n] += int(num) * (1 if sign == "+" else -1)
        thermo = float(sum(by_bld.values()))
        if thermo:
            parts.append(f"温度计{thermo:+.0f}")
            per = " ".join(f"{k}{v:+d}" for k, v in by_bld.items() if v)
            if per:
                parts.append(f"营地[{per}]")
        detail = {"by_bld": by_bld, "levels": levels}
        return bottom, thermo, parts, detail

    def _score_gain(self, gain, thermo, pct, cfg, skill=None,
                    by_bld=None, levels=None):
        """新方案打分：底部增量和 + 温度计增量和 × thermo_weight，按失败率折扣、
        最后乘 skill_weight（接口保留，默认空配置=×1）。

        2026-12-24 新增建筑等级补偿：温度计三行营地（球场/餐车/营舍）等级差
        `gap = 最高级 - 最低级`。某训练项能给最低级营地正向增量时，加
        `gap × building_comp.unit` 分 —— 只靠加权倾斜到最低级建筑，
        2026-12-25 玩家要求去掉「差 4 级强制选」规则，不再强制覆盖排名。
        不传 by_bld/levels 时行为与旧版完全一致。
        """
        tw = float(cfg.get("thermo_weight", 3.0))
        base = float(gain or 0.0) + float(thermo or 0.0) * tw
        if pct:
            keep = max(0.0, 1.0 - float(pct) / 100.0 * float(cfg.get("fail_weight", 1.0)))
            base *= keep
        if skill:
            sw = cfg.get("skill_weight") or {}
            mult = float(sw.get(skill, 1.0))
            if mult != 1.0:
                base *= mult
        bc = cfg.get("building_comp") or {}
        if bc.get("enabled", True) and by_bld and levels:
            try:
                lv = {str(k): int(v) for k, v in levels.items() if v is not None}
                # 三行营地等级必须读全，缺一行时「最高-最低」不可信 → 不补偿
                if len(lv) >= len(self.BLD_NAMES):
                    vmin, vmax = min(lv.values()), max(lv.values())
                    gap = vmax - vmin
                    if gap > 0:
                        low = [k for k, v in lv.items() if v == vmin]
                        inc_low = sum(max(0.0, float(by_bld.get(k, 0) or 0)) for k in low)
                        if inc_low > 0:
                            base += gap * float(bc.get("unit", 3.0))
            except Exception:
                pass
        return base

    def _lowest_building_inc(self, rec, cfg):
        """返回 (gap, 最低级建筑列表, 该项给最低级建筑的正增量)；读不全返回 None。"""
        lv_raw = rec.get("levels") or {}
        try:
            lv = {str(k): int(v) for k, v in lv_raw.items() if v is not None}
        except Exception:
            return None
        if len(lv) < len(self.BLD_NAMES):
            return None
        vmin, vmax = min(lv.values()), max(lv.values())
        gap = vmax - vmin
        low = [k for k, v in lv.items() if v == vmin]
        by = rec.get("by_bld") or {}
        inc = sum(max(0.0, float(by.get(k, 0) or 0)) for k in low)
        return gap, low, inc, vmin

    def _building_comp_text(self, rec, cfg):
        """日志用：建筑补偿说明（无补偿返回空串）。"""
        info = self._lowest_building_inc(rec, cfg)
        if not info:
            return ""
        gap, low, inc, vmin = info
        if gap <= 0 or inc <= 0:
            return ""
        unit = float((cfg.get("building_comp") or {}).get("unit", 3.0))
        return f"营地补偿+{gap * unit:g}({'/'.join(low)}Lv.{vmin})"

    def _audit_gain_frame(self, frame, skill, tag):
        """把每次用于打分的训练项帧裁剪存档，方便中途/事后核对数值识别。"""
        try:
            if (self._tuning().get("gain_audit") or {}).get("enabled", True) is False:
                return
            d = os.path.join("logs", "gain_audit")
            os.makedirs(d, exist_ok=True)
            h, w = frame.shape[:2]
            stamp = time.strftime("%H%M%S")
            # Windows 下 cv2.imwrite 对中文文件名会静默失败，统一 imencode + Python 写文件
            safe_skill = "".join(ch if ch.isascii() and (ch.isalnum() or ch == "_") else "_"
                                 for ch in str(skill))
            base = f"{stamp}_{safe_skill}_{tag}"
            for suffix, crop in (
                ("_bottom.png", cv2.resize(frame[int(0.74 * h):int(0.98 * h), int(0.04 * w):int(0.70 * w)],
                                           None, fx=2, fy=2)),
                ("_thermo.png", cv2.resize(frame[int(0.24 * h):int(0.68 * h), 0:int(0.30 * w)],
                                           None, fx=3, fy=3)),
            ):
                ok, buf = cv2.imencode(".png", crop)
                if ok:
                    with open(os.path.join(d, base + suffix), "wb") as fp:
                        fp.write(buf.tobytes())
        except Exception:
            pass

    def _measure_gain(self, row, how, idx=0):
        """采一个训练项候选的预计增量（点击切换或默认展开帧）。"""
        if how == "click":
            self._click_item(row, "[展开训练项详情]")
            self.sleep(0.45)
        else:
            self.sleep(0.1)
        samples = []
        for k in range(2):
            f = self._frame()
            if f is None:
                break
            items = self._texts(f)
            if self._classify(items, f) != "训练项页":
                self.log_warning(f"「{row['t']}」读数途中页面已切走 → 放弃本次比较")
                return None
            pct = self._read_pct(items)
            if pct is None:
                pct = self._read_pct_visual(f, items)
            gain, thermo, parts, tdet = self._read_gain_details(f)
            samples.append((pct, gain, thermo, parts, f, tdet))
            if k == 0:
                self.sleep(0.25)
        if not samples:
            self.stat["sample_fail"] += 1
            return None
        # 取更稳定的后一帧；若后帧失败率没读到则用前帧
        pct, gain, thermo, parts, f, tdet = samples[-1]
        if pct is None and len(samples) > 1:
            pct = samples[0][0]
        valid = pct is not None
        self._audit_gain_frame(f, row["t"], how)
        return {"row": row, "pct": pct, "gain": gain, "thermo": thermo,
                "parts": parts, "valid": valid, "frame": f, "how": how,
                "by_bld": dict((tdet or {}).get("by_bld") or {}),
                "levels": dict((tdet or {}).get("levels") or {})}

    def _do_training_core_v2(self, items, frame):
        """2026-12-24 新方案训练项页：只评估带小人头圆标的项，
        按底部属性增量 + 温度计增量×3 的代数和打分，失败率折扣后选最优。
        """
        h, w = frame.shape[:2]
        rows = self._skill_rows(items, w)
        if not rows:
            if self._read_fail_stop_now(
                    "训练项页", "训练项页没找到任何训练项条目（认页失败/残帧）", frame=frame,
                    hint="页面上连六项训练项都没读全，不敢替玩家选。"
            ):
                return True
            return self._decide(items, frame)
        if self.item_checked:
            return self._decide(items, frame)
        self.item_checked = True

        cfg = self._tuning().get("core_score", {}) or {}
        tw = float(cfg.get("thermo_weight", 3.0))
        badge_skills = set(cfg.get("head_badge_skills") or [])
        audit_week, audit_day = self._read_week(items)

        def _scan(fr, its):
            rws = self._skill_rows(its, fr.shape[1])
            return rws, self._person_badge_targets(fr, rws)

        rw, targets = _scan(frame, items)
        for attempt in range(1, 4):
            if targets:
                break
            self.log_warning(f"小人头圆标不可用（训练项 {len(rw)} / 圆标 {len(targets)}）"
                             f"→ 疑似坏帧，重取第 {attempt} 次")
            self.sleep(0.5)
            f2 = self._frame()
            if f2 is None:
                continue
            items = self._texts(f2)
            frame, rw, targets = f2, *_scan(f2, items)
        if not targets:
            self.log_warning("连续 3 次仍拿不到小人头圆标 → 按坏帧停机，不蒙着选")
            self._read_fail_stop_now("训练项页", "没识别到任何小人头圆标", frame=frame)
            return True

        # 当前展开项：失败率气泡总在对应行上方约 0.075h（6 帧实测稳定）
        cur_expand = None
        for it in items:
            if "失败率" in it["t"]:
                ty = it["cy"] + 0.075 * h
                cur_expand = min(rw, key=lambda r: abs(r["cy"] - ty))["t"]
                break
        # 同一个训练项可能被多条扫描线各计一次（日志里出现过 ['投射','投射',...] 7 项），
        # 按名字去重，免得同一条目重复点开/重复计分（2026-12-25 实跑第 530 步）。
        cand, _seen_cand = [], set()
        for r, _ in targets:
            if r["t"] in _seen_cand:
                continue
            _seen_cand.add(r["t"])
            cand.append(r)
        # 当前展开项的圆标被「决定」按钮挡住时，按配置的带圆标训练项补齐
        if cur_expand and cur_expand not in _seen_cand and cur_expand in badge_skills:
            row = next((r for r in rw if r["t"] == cur_expand), None)
            if row is not None:
                cand.insert(0, row)
                self.log_info(f"当前展开「{cur_expand}」的圆标被「决定」按钮遮挡 → 按配置补齐为候选")
        self.log_info(f"圆标扫描：训练项 {len(rw)} 项，带小人头候选 "
                      f"{len(cand)} 项 {[r['t'] for r in cand]}，当前展开「{cur_expand}」")

        # 当前展开项最先采且不点击（点击会把默认态变成确认开训）
        ordered = []
        if cur_expand and any(r["t"] == cur_expand for r in cand):
            ordered.append((next(r for r in cand if r["t"] == cur_expand), "default"))
        ordered += [(r, "click") for r in cand
                    if not (cur_expand and r["t"] == cur_expand)]

        scored = []
        for idx, (r, how) in enumerate(ordered):
            rec = self._measure_gain(r, how, idx=idx)
            if rec is None:
                return True
            if not rec["valid"]:
                self.stat["sample_fail"] += 1
                self._read_fail_stop_now(r["t"], "没读到失败率/预计增量", frame=rec["frame"])
                return True
            rec["score"] = self._score_gain(rec["gain"], rec["thermo"], rec["pct"],
                                            cfg, skill=r["t"],
                                            by_bld=rec.get("by_bld"), levels=rec.get("levels"))
            scored.append(rec)
            # 点开谁，画面就展开谁；「决定」永远练当前展开项，必须逐项更新，
            # 否则最终会选中最后点开的那一项而不是排名第一（旧版踩过这个坑）。
            cur_expand = r["t"]
            comp_txt = self._building_comp_text(rec, cfg)
            self.log_info(f"「{r['t']}」失败率={rec['pct']}% 增量={' '.join(rec['parts']) or '无'}"
                          f" → 底部{rec['gain']:+.0f} + 温度计{rec['thermo']:+.0f}×{tw:g}"
                          + (f" + {comp_txt}" if comp_txt else "")
                          + f" → 得分 {rec['score']:.2f}")

        scored = self._apply_fail_limit(scored, cfg)
        self._apply_consciousness_boost(scored, cfg)
        scored.sort(key=lambda d: (-d["score"], d["pct"] if d["pct"] is not None else 999))
        self.log_info("训练项排名：" + " | ".join(
            f"{d['row']['t']} {d['score']:.2f}分(底部{d['gain']:+.0f} "
            f"温度计{d['thermo']:+.0f}×{tw:g}) 失败率{d['pct']}%"
            for d in scored))
        lv0 = scored[0].get("levels") if scored else {}
        if lv0:
            self.log_info(f"建筑等级：{' '.join(f'{k}Lv.{v}' for k, v in lv0.items())}")

        forced = self._force_skill_when_risky(scored, cfg)
        best = forced or scored[0]
        _sk = best["row"]["t"]
        if forced and scored[0] is not forced:
            self.log_info(f"按规则覆盖排名：改练「{_sk}」（原第一「{scored[0]['row']['t']}」）")
        if best.get("pct"):
            self.stat["gamble"].append((_sk, best["pct"]))
            self.log_warning(f"赌一把：「{_sk}」失败率 {best['pct']}%,"
                             f"期望得分仍排第一（{best['score']:.2f}）")
        self.stat["train"][_sk] = self.stat["train"].get(_sk, 0) + 1

        rank_txt = " | ".join(
            f"{d['row']['t']} {d['score']:.2f}分(底部{d['gain']:+.0f} "
            f"温度计{d['thermo']:+.0f}×{tw:g}) 失败率{d['pct']}%"
            for d in scored)
        detail_lines = [
            f"  {d['row']['t']}: 增量={' '.join(d['parts']) or '无'} 底部={d['gain']:+.0f} "
            f"温度计={d['thermo']:+.0f} 失败率={d['pct']}% → 得分={d['score']:.2f}"
            + (f" {self._building_comp_text(d, cfg)}" if self._building_comp_text(d, cfg) else "")
            for d in scored]
        lv_line = " ".join(f"{k}Lv.{v}" for k, v in (scored[0].get("levels") or {}).items()) \
            if scored else ""
        decide_txt = (
            f"第{audit_week}周 星期{audit_day}  判定时刻 {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"精力 {self.stamina}/{self.stamina_max}  金币 {getattr(self, 'gold', None)}\n\n"
            f"【每项原始读数与得分】\n" + "\n".join(detail_lines) + "\n\n"
            f"【建筑等级】{lv_line or '未读到'}\n\n"
            f"【训练项排名】\n{rank_txt}\n\n"
            f"【当前展开】{cur_expand or '未识别'}\n"
            f"【最终选择】{_sk}  得分 {best['score']:.2f}  失败率 {best.get('pct')}%\n"
        )
        self._audit_save(audit_week, audit_day, "DECIDE", None, decide_txt)
        self._runlog_train(_sk, best["score"], best["pct"], 0, [])

        if _sk == cur_expand:
            self.log_info(f"当前展开的就是「{_sk}」→ 直接点「决定」")
        else:
            self.log_info(f"当前展开的是「{cur_expand}」，最优是「{_sk}」→ 先切到「{_sk}」再决定")
            self._click_item(best["row"], f"[最优训练项 {_sk} 得分{best['score']:.1f}]")
            cur_expand = _sk
            self.sleep(0.6)
        f3 = self._frame()
        if f3 is None:
            return True
        self.log_info(f"[决定前] 目标「{_sk}」｜当前画面文字：{[i['t'] for i in self._texts(f3)][:14]}")
        return self._decide(self._texts(f3), f3)

    def _do_training_core(self, items, frame):
        """训练项页：点开带角标（=有人站台）的训练项 → 读队友 / 器材 / 失败率 → 打分 → 决定。

        候选池判定（玩家 2026-11-24 12:55）：「角标代表有人，没角标的一定没有人」
        → 没角标的训练项队友恒为 0，不采；默认选中项若在候选里，则**先采且一次都不点**
        （点了会把游戏的默认态变成手动选中，触发二次确认直接开训）。

        每轮都从画面上重新认「主训人员」（每个训练项都在场的名字），不写死名字。
        """
        h, w = frame.shape[:2]
        rows = self._skill_rows(items, w)
        if not rows:
            # 【2026-11-26】以前这里直接 _decide（= 点「决定」），等于蒙一项开训。
            # 页面上连六项训练项都读不全，就不该替玩家选。
            if self._read_fail_stop_now(
                    "训练项页", "训练项页没找到任何训练项条目（认页失败/残帧）", frame=frame,
                    hint="页面上连六项训练项都没读全，分不清哪一项是默认的「投射」，不敢替玩家选。"
            ):
                return True
            self.log_warning("训练项页没找到训练项条目，直接决定")
            return self._decide(items, frame)

        if self.item_checked:
            return self._decide(items, frame)
        self.item_checked = True

        # ── 角标扫描 + 坏帧重取 ──
        # **扫不到可用的角标 = 坏帧，不是「今天没人」**。依据（2026-11-24 13:00）：
        # 575 张真实训练项页帧，每帧都有 1~6 个角标（1个:3 / 2个:55 / 3个:198 /
        # 4个:259 / 5个:58 / 6个:2，均值 3.5），**0 张是「全无」**。
        # 实跑第 3 轮那 3 次「六项都没角标」，同时伴随「没认出默认选中态」
        # 「只读到 5 个训练项（缺防守）」「所有候选都没读到训练项详情」—— 典型的刚切页、
        # 胶囊和角标还在淡入的残帧。拿这种帧比较必然白扔一次训练。
        # 所以：角标一个都扫不到，或者扫到了却一个都对不上训练项行（OCR 行纵向偏了），
        # 都先重取帧，最多 3 次；仍不行才降级到按默认项决定。
        def _scan(fr, its):
            bl = self._badge_blobs(fr)
            rws = self._skill_rows(its, fr.shape[1])
            asg = self._badges_for_rows(fr, rws, bl)
            return bl, rws, [(rws[i], spot) for i, spot in sorted(asg.items())]

        blobs, rows, targets = _scan(frame, items)
        for attempt in range(1, 4):
            if targets:
                break
            self.log_warning(f"角标不可用（全图 {len(blobs)} 个 / 训练项区 {len(rows)} 项 / 对上 {len(targets)} 项）"
                             f"→ 疑似坏帧，重取第 {attempt} 次")
            self.sleep(0.5)
            f2 = self._frame()
            if f2 is None:
                continue
            items = self._texts(f2)
            b2, r2, t2 = _scan(f2, items)
            frame, blobs, rows, targets = f2, b2, r2, t2
            if not rows:
                self.log_warning("重取后的帧读不到训练项条目 → 直接按默认项决定")
                return self._decide(items, frame)
        if not targets:
            self.log_warning("连续重取 3 次仍拿不到可用角标 → 按坏帧处理，直接按默认项决定")
            return self._decide(items, frame)
        if attempt:
            self.log_info(f"重取第 {attempt} 次后角标可用：全图 {len(blobs)} 个，对上 {len(targets)} 项")
        self.log_info(f"角标扫描：全图 {len(blobs)} 个橙色小人，训练项区 {len(rows)} 项，有角标 {len(targets)} 项")

        # 【2026-11-26 玩家定版 A】默认项 = 「投射」，写死，不再靠颜色猜。
        # 历史：11-23 用两帧截图凑出「深蓝高亮」判据；11-26 10:54 实跑把它猜成了「体能」，
        # 于是「投射」被当成普通项去点开 —— 点默认项 = 确认开训，撞剧情、整次训练作废。
        # 现在：读的是常量，颜色识别只留作对账日志（猜的和写死的不一致就记一笔，方便
        # 以后发现游戏改了默认项），**绝不拿它做决策**。
        selected = self.DEFAULT_ITEM
        guess = self._selected_skill(frame, rows)
        if guess and guess != selected:
            self.log_info(f"颜色识别猜「{guess}」，但按写死的默认项「{selected}」处理（不采信颜色）")
        self.log_info(f"默认选中「{selected}」（写死，不猜）→ 这一项全程不点击，直接采默认帧")

        cfg = self._tuning().get("core_score", {}) or {}
        audit_week, audit_day = self._read_week(items)   # 证据目录按「第N周星期X」分组
        # 候选池 = **带角标的训练项**。
        # 【2026-11-24 12:55 玩家纠错】「角标代表有人，没角标的一定没有人！」
        #   → 角标 = 这一项有支援单位站台（有人 → 有队友分）；
        #     没角标 = 一定没人 → 队友恒为 0，采它只是白烧几帧 OCR，还可能把误读的名字
        #     当成队友抬分、误导排名。
        # 注：11:xx 那版曾按"角标只是当天加成"把六项全采，是理解错了，已回滚。
        hit = {id(r): s for r, s in targets}
        for r in rows:
            spot = hit.get(id(r))
            if spot:
                self.log_info(f"「{r['t']}」右上角有角标 @({int(spot[0])},{int(spot[1])}) → 有人，采")
            else:
                self.log_info(f"「{r['t']}」没有角标 → 没人，跳过")

        # 器材基线：进页面这一帧先读一次。卡片是**淡入淡出**的（实测同一场训练里
        # 4 个训练项帧分别读到 2/1/0/0 张），而同一场带的器材是固定的 ——
        # 所以拿进页面这一帧当基线，某个训练项的读数帧没卡也不至于白丢器材分。
        base_equips = []
        try:
            base_equips = [card_glow(frame, c) for c in find_cards(frame)]
        except Exception as e:
            self.log_info(f"器材基线检测失败（忽略）：{e}")
        if base_equips:
            self.log_info(f"器材基线（进页面帧）：{len(base_equips)} 张 {base_equips}")

        scored = []
        # 【2026-11-26 19:0x 修「投射练了 12 次」】cur_expand = 此刻画面上**展开着详情**的那一项。
        # 进页面时展开的是默认项「投射」；之后每点开一个就换成那个。
        # 「决定」练的是当前展开项，不是排名第一项 —— 这两者只有在「排名第一 = 当前展开」
        # 时才一致。旧代码只判断 `_sk == selected`（写死的「投射」），于是：
        #   排名第一是投射 → 跳过点击 → 但画面展开的是最后点过的「意识」→ 决定 = 练意识，
        #   而统计里记的却是投射。实跑铁证：这一轮 35 次训练，投射被记 12 次，
        #   它的等级从头到尾都是 LV.2（一次都没升），意识却从 LV.1 跳到 LV.3 —— 练的全是意识。
        cur_expand = selected
        # ① 默认选中项**最先采，而且一次都不点**。
        #    玩家 2026-11-24 11:55：「进入的时候默认就是投射的，不用点击直接就能读数，
        #    如果这时候要去点击它，会直接变成选中」。也就是说这页一进来就已经展开着默认项的
        #    编队，点击动作本身会把"游戏默认态"改成"手动选中"（会触发二次确认直接开训），
        #    所以这里连"没读到就补点"都不做，采不到只重新取帧（_measure_item 内部处理）。
        #    为什么必须排在最前面：按胶囊的 cy 从上往下逐个点开的话，一旦前面的技能先被点，
        #    画面就变成那个训练项的编队了，轮到这里再"采当前帧"采到的根本不是默认项
        #    —— W2D4「带经理加成 + 器材」的投射掉出候选池，正是这个顺序问题。
        #    前提：默认项必须在候选里（有角标 = 有人）。没角标说明它没人，採出来是 0 分，
        #    不白花这几帧。
        preset_row = None
        if selected:
            preset_row = next((r for r, _s in targets if r["t"] == selected), None)
        if preset_row is None:
            # 【2026-11-26 玩家定版 A】默认项的两种缺席，处理方式完全不同：
            #   ①「投射」这行还在画面上、只是没角标 → 今天没人站台，队友恒 0，跳过它；
            #      此时点其余项是「切换选择」，不是确认开训，安全。
            #   ② 画面上根本读不到「投射」这一行 → 页面残缺/切页残帧，此时**一个都不点**，
            #      因为分不清哪一项才是当前展开的那项，点下去可能正好点在默认项上。
            #      按玩家要求：判不出来就停下来问，不许蒙。
            in_page = any(r["t"] == selected for r in rows)
            if in_page:
                self.log_info(f"默认项「{selected}」今天没角标（没人站台）→ 不采它，只点其余带角标的项")
            else:
                if self._read_fail_stop_now(
                        selected, "训练项页读不到默认项这一行（坏帧/切页残帧）", frame=frame,
                        hint=f"页面上读不到默认项「{selected}」这一行，"
                             f"怕手一点正好点成「确认开训」。"
                ):
                    return True
                self.log_warning(f"读不到默认项「{selected}」→ 不敢点任何项，交回主循环")
                return True
        if preset_row is not None:
            self.log_info(f"默认选中「{selected}」→ 进页面就展开着它的编队，先采它，全程不点击")
            rec = self._measure_item(preset_row, selected, "default", base_equips,
                                     audit_week, audit_day, idx=0, shot=frame)
            if rec is None:
                return True
            scored.append(rec)

        # ② 其余训练项逐个点开（带角标的才值得花一次点击 + 若干帧 OCR）
        rest = [(r, s) for (r, s) in targets if r is not preset_row]
        if rest:
            self.log_info(f"接下来点开 {len(rest)} 个带角标的训练项：[{', '.join(r['t'] for r, _ in rest)}]")
        for idx, (r, _spot) in enumerate(rest, 1):
            rec = self._measure_item(r, r["t"], "click", base_equips,
                                     audit_week, audit_day, idx=idx)
            if rec is None:
                return True
            scored.append(rec)
            # 【2026-11-26 19:0x】点开谁，画面就展开谁的详情，「决定」永远练**当前展开**的那一项。
            # 必须逐个记下来，否则最后一步会选错（见下方 cur_expand 的注释）。
            cur_expand = r["t"]
        # 读数失败已经请求停机（_read_fail_stop_now 会把 read_fail_stop 置 True）：
        # 不要再排名、不要再点决定，直接把控制权交回主循环去 break。
        if self.read_fail_stop:
            return True

        if not scored:
            # 玩家 2026-11-26：一个都没读到就按「默认项」决定 = 蒙，改成停下。
            if self._read_fail_stop_now("本次全部训练项", "所有候选都没读到训练项详情", frame=frame):
                return True
            self.log_warning("所有候选都没读到训练项详情，按当前默认项决定")
            return self._decide(items, frame)

        # ===== 器材：**按训练项**计分（玩家 2026-11-26 纠正）=====
        # 「器材是开局先选好五个，训练过程中这些器材可能分布在各个不同的训练项里，
        #   也有可能不出现，所以不是固定的。」
        # 所以「这一项场上摆了几张」是**真实差异**，必须按项算 —— 别再像上一版那样
        # 取整场统一值（那会把真实差异抹平）。
        # last_equip_count 只记整场最多张数，供商店「器材暴击只有器材上站人才买」判断。
        seen_eq = max([len(d.get("equips") or []) for d in scored] or [0])
        if seen_eq:
            self.last_equip_count = seen_eq
        eq_txt = " / ".join(f"{d['row']['t']}{len(d.get('equips') or [])}张"
                            for d in scored)
        self.log_info(f"本场器材分布：{eq_txt}（整场最多 {seen_eq} 张）")
        n_color = sum(1 for d in scored for e in (d.get("equips") or []) if e == "彩")
        n_gold = sum(1 for d in scored for e in (d.get("equips") or []) if e == "金")
        n_plain = sum(1 for d in scored for e in (d.get("equips") or []) if e in ("普", "无"))
        # 这行每轮都打，哪怕一张暴击都没有 —— 否则「没识别到」和「本局没暴击」在日志里长一样。
        if seen_eq:
            hits = " ".join(f"{d['row']['t']}:{'+'.join(e for e in (d.get('equips') or []) if e in ('金', '彩'))}"
                            for d in scored
                            if any(e in ("金", "彩") for e in (d.get("equips") or [])))
            self.log_info(f"器材暴击（局内熟练度触发，出现后持续显示）："
                          f"金 {n_gold} 张 / 彩 {n_color} 张 / 未暴击 {n_plain} 张"
                          + (f"　见：{hits}" if hits else "　本帧没拍到暴击")
                          + "→ 按档位计分")


        usable = [d for d in scored if d["valid"]]
        if usable:
            if len(usable) < len(scored):
                # 计数已经在 _measure_item 里按「每个训练项一次读数」加过了，
                # 这里只打日志，别再重复加（2026-11-25 修「读数失败恒为 0」时统一了口径）。
                self.log_warning(f"{len(scored) - len(usable)} 个训练项读数失败，已排除在排名外")
            scored = usable
        else:
            # 全部 0 帧：同样是「蒙」，停下等人看画面（玩家 2026-11-26）。
            if self._read_fail_stop_now("本次全部训练项", "每个训练项都是 0 帧有效", frame=frame):
                return True
            self.log_warning("全部训练项读数都失败，按当前默认项决定")
            return self._decide(items, frame)

        # 主训人员：出现在**每个**训练项里的那个名字（玩家：不能写死名字）。
        #   ・只用来「知道这轮主训是谁」并打进日志，**不从队友里剔除** ——
        #     玩家同时要求「经理也算队友」，而恒在场的名字对每个训练项都是 +1，排名不受影响。
        main_char = self._main_char_of_round(scored, cfg)
        if main_char:
            self.main_char_round = main_char
            self._remember_main_char(main_char)
            self.log_info(f"本轮主训人员：{main_char}（每个训练项都在场，按队友计入）")
        else:
            self.log_warning("没认出主训人员（只采到一个训练项 / OCR 漏读），按场上名字直接算队友")

        # ===== 失败率硬门槛（玩家 2026-11-23：手动打从来不失败）=====
        scored = self._apply_fail_limit(scored, cfg)

        mgr_names = set(cfg.get("manager_names") or [])
        mgr_w = float(cfg.get("manager_weight", cfg.get("teammate", 1.0)))
        for d in scored:
            real = set(d["names"])          # 经理 / 主训 / 队友全算（玩家 2026-11-23）
            d["mates"] = len(real)
            mgr_hit = sorted(real & mgr_names)
            mgr_txt = f" 经理{mgr_hit}×{mgr_w}" if mgr_hit else ""
            d["score"] = self._score_item(sorted(real), d["level"], d["pct"], cfg,
                                          d.get("equips"), skill=d["row"]["t"])
            eq = d.get("equips") or []
            sw = cfg.get("skill_weight") or {}
            sm = float(sw.get(d["row"]["t"], 1.0))
            skill_txt = f" 角色权重×{sm:g}" if sm != 1.0 else ""
            self.log_info(f"「{d['row']['t']}」{d['level'] or '?'} 失败率={d['pct']}% "
                          f"队友{d['mates']}{sorted(real)}{mgr_txt} 器材{len(eq)}{eq}"
                          f"{skill_txt} → 得分 {d['score']:.2f}")

        # ===== 意识加权 = 精力泵（玩家 2026-11-23）=====
        # 意识训练**不消耗精力、反而小幅回精力**，而且是所有训练项里成功率最高的。
        # 所以精力见底时它不是「次优解」，而是唯一能让「周一到周六每天都训练」成立的选择。
        # 精力充足时不加权，避免抢掉正常成长。
        self._apply_consciousness_boost(scored, cfg)

        scored.sort(key=lambda d: (-d["score"],
                                   d["pct"] if d["pct"] is not None else 999))
        self.log_info("训练项排名：" + " | ".join(
            f"{d['row']['t']} {d['score']:.2f}分(队友{d['mates']} 器材{len(d.get('equips') or [])}"
            f"/{d['level'] or '?'}) 失败率{d['pct']}%"
            for d in scored))

        # 玩家规则（2026-11-23）：
        #   能练的训练项失败率**全部**高于阈值时，练下去就是白扔精力；
        #   如果商店又确认买不到精力药（精力补不回来），改练「意识」（成功率最高）。
        #   商店本期没进去看过 = 不知道有没有药，这条规则不生效，按原排名走。
        forced = self._force_skill_when_risky(scored, cfg)
        best = forced or scored[0]
        if forced and scored[0] is not forced:
            self.log_info(f"按规则覆盖排名：改练「{forced['row']['t']}」"
                          f"（原第一「{scored[0]['row']['t']}」）")

        # 全员 0 分 = 队友和器材都没读到，这时候的排名没有意义，别装作在"赌"
        if best.get("score", 0) <= 0:
            self.log_warning(f"所有候选得分都是 0（队友/器材没读到），按「{best['row']['t']}」"
                             f"——读数可能不全，这一手不算决策")
        # 选中项带失败率 → 明确打一条「赌」的日志，事后复盘输赢用
        elif best.get("pct"):
            alt = [d for d in scored if d is not best and not d.get("pct")]
            self.stat["gamble"].append((best["row"]["t"], best["pct"]))
            self.log_warning(f"赌一把：「{best['row']['t']}」失败率 {best['pct']}%,"
                             f"期望得分仍排第一（{best['score']:.2f}）"
                             + (f"；稳的备选 {[(d['row']['t'], round(d['score'], 2)) for d in alt]}"
                                if alt else "；今天没有 0% 的稳选项"))

        _sk = best["row"]["t"]
        self.stat["train"][_sk] = self.stat["train"].get(_sk, 0) + 1

        # 判定汇总证据（玩家 16:47）：这一天六项各自的原始读数 + 打分 + 排名 + 最终选择，
        # 单独落一份 DECIDE.txt，人工一眼能核对「为什么选了它」。
        rank_txt = " | ".join(
            f"{d['row']['t']} {d['score']:.2f}分(队友{d['mates']} 器材{len(d.get('equips') or [])}"
            f"/{d['level'] or '?'}) 失败率{d['pct']}%"
            for d in scored)
        detail_lines = []
        for d in scored:
            real = sorted(set(d["names"]))
            detail_lines.append(
                f"  {d['row']['t']}: 队友={real} 器材={d.get('equips')} "
                f"失败率={d['pct']}% 等级={d['level']} → 得分={d['score']:.2f}")
        decide_txt = (
            f"第{audit_week}周 星期{audit_day}  判定时刻 {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"精力 {self.stamina}/{self.stamina_max}  金币 {getattr(self, 'gold', None)}\n\n"
            f"【每项原始读数与得分】\n" + "\n".join(detail_lines) + "\n\n"
            f"【训练项排名】\n{rank_txt}\n\n"
            f"【默认选中项】{selected or '未识别'}"
            f"（{'先进页面直接采默认帧、全程未点击' if any(d['row']['t'] == selected for d in scored) else '未采到，未参与排名'}）\n"
            f"【规则覆盖】{'改练 ' + forced['row']['t'] + '（原第一 ' + scored[0]['row']['t'] + '）'
                         if forced and scored[0] is not forced else '无'}\n"
            f"【最终选择】{_sk}  得分 {best['score']:.2f}  失败率 {best.get('pct')}%\n"
            f"【读数是否有效】{'有效' if best.get('score', 0) > 0 else '全员0分/读数可能不全'}\n"
        )
        self._audit_save(audit_week, audit_day, "DECIDE", None, decide_txt)

        # 运行记录：记下这次选课的最终得分与当时的体力，工作台按轮次列出来
        self._runlog_train(_sk, best["score"], best["pct"], best["mates"],
                           best.get("equips"))
        if _sk == cur_expand:
            # 画面展开的就是它 → 再点一次会被游戏当成确认开训，跳过直接点「决定」
            self.log_info(f"当前展开的就是「{_sk}」→ 不再点它，直接点「决定」")
        else:
            # 画面展开的是别的项 → 必须先把最优项点开（切换选择是安全的，不会开训），
            # 否则「决定」会练成当前展开的那一项（旧代码就栽在这里）
            self.log_info(f"当前展开的是「{cur_expand}」，最优是「{_sk}」→ 先切到「{_sk}」再决定")
            self._click_item(best["row"], f"[最优训练项 {_sk} 得分{best['score']:.1f}]")
        self.sleep(1.0)
        f3 = self._frame()
        if f3 is None:
            return True
        # 【2026-11-26 取证】点「决定」之前把画面连同文字落一份审计：
        # 训练项页上「展开着详情」的那一项 = 这一课真正会练到的项。
        # 有了它就能直接对照「排名第一」和「实际会练」是否一致 ——
        # 投射 6 次第一、等级却一直是 LV.1，就是靠这份证据定性的。
        _t3 = self._texts(f3)
        self.log_info(f"[决定前] 目标「{_sk}」｜当前画面文字：{[i['t'] for i in _t3][:14]}")
        self._audit_save(audit_week, audit_day, f"before_{_sk}", f3,
                         f"[决定前] 目标={_sk}  当前展开={cur_expand}\n"
                         f"OCR：{[i['t'] for i in _t3]}\n")
        return self._decide(_t3, f3)

    def _remember_main_char(self, name):
        """把认出来的主角名补进粘贴词过滤池（去重，最多留 8 个）。"""
        pool = getattr(self, "known_main_chars", None)
        if pool is None:
            self.known_main_chars = [name]
            return
        if name not in pool:
            pool.append(name)
            del pool[:-8]

    def _read_fail_stop_now(self, name, detail, frame=None, hint=None):
        """训练项读数失败 → **停在这里**，不许按默认项蒙着继续。

        玩家 2026-11-26：「为什么读数 0 帧这么多还继续？应该停下来，你找到原因，再看。
        而不是一股脑流过去。」——所以读数失败不再降级为「排除该项 / 按默认项决定」，
        而是截图 + 桌面弹窗 + 退出主循环，等人看一眼画面再决定。

        hint：弹窗里那句「到底什么地方出问题」，不同调用点说法不同
        （读数失败 vs 认页失败 vs 读不到默认项），不传就用读数失败那句。

        返回 True 表示已经请求停机（调用方应直接返回，不要再排名、不要再点）。
        """
        cfg = self._tuning()
        # 任务配置优先（configs/AutoTask.json），其次 strategy.yaml 的 tuning 段，
        # 都没有就按「停」——玩家要的就是别蒙着继续。
        stop = self.config.get("读数失败即暂停", cfg.get("读数失败即暂停", True))
        if not stop:
            self.log_warning(f"「{name}」读数失败：{detail}（配置要求继续，按默认项走）")
            return False
        if frame is not None:
            self._shot(frame, f"read_fail_{name}")
        self.read_fail_stop = True
        self.log_error(f"「{name}」读数失败：{detail} → 已停下，不按默认项猜", notify=True)
        self._alert_popup(
            "篮球少女：训练项读数失败，已暂停",
            (hint or f"点开「{name}」之后没读到训练项详情（队友 / 器材 / 失败率 / 等级）。") + "\n\n"
            f"原因：{detail}\n\n"
            f"脚本不会按默认项蒙着继续（那等于白扔一次训练）。\n"
            f"请看一眼游戏画面：如果卡在经理增益 / 剧情 / 结算页，点掉它再重跑；\n"
            f"如果是「训练项详情」根本没弹（点空 / 点了没选中），也重跑一次。\n\n"
            f"截图：screenshots/auto/read_fail_{name}_*.png")
        return True

    def _measure_item(self, row, name, how, base_equips, audit_week, audit_day,
                      idx=0, shot=None):
        """采一个训练项候选的编队并落一份证据，返回参与排名的记录。

        how:
          "default" —— 页面进来自带选中态（玩家 2026-11-24 11:55：游戏默认就选中「投射」，
                       编队已经摊开，「不用点击直接就能读数」；「如果这时候要去点击它，
                       会直接变成选中」）→ **一次都不点**，连"没读到就补点"也不做，
                       只重新取帧。点了会把默认态变成手动选中并触发二次确认直接开训。
          "click"   —— 其余训练项：点开胶囊再采；没读到就上移 26px 补点一次。

        返回 None 表示读数途中页面已经切走，调用方应放弃本次训练项比较。
        """
        if how == "click":
            self.log_info(f"—— 点开「{name}」（第 {idx} 项）看训练项详情")
            self._click_item(row, "[展开训练项详情]")
            # 选中态会一直保留，起手等 0.4s 就够（由 _sample_item 的 warmup 控制）
            names, pct, level, equips = self._sample_item(row)
        else:
            # 默认帧就在眼前：起手几乎不用等，直接连拍（_sample_item 内部多帧投票）
            names, pct, level, equips = self._sample_item(row, warmup=0.1)
        # 【2026-11-25】画面在读数途中已经切走（开训 / 剧情 / 结算遮罩）：
        # 这时候**绝对不能补点** —— 补的那一下会落在经理增益卡片或事件选项上，
        # 等于替玩家瞎选一次，还让整次训练项比较作废。直接交回主循环处理那一页。
        if getattr(self, "_item_interrupt", None):
            self.log_warning(f"「{name}」读数被「{self._item_interrupt}」打断 → 不补点、不排名，"
                             f"交给主循环（这一天按画面上的实际情况继续）")
            self._item_interrupt = None
            self.stat["sample_fail"] += 1
            return None

        if not names and pct is None and level is None:
            if how == "click":
                # 2026-11-23 实测：「意识」这一档常点了没反应（选中的还是上一个训练项），
                # 因为它贴在最底下、离属性条太近。往上挪 26px 重点一次再读。
                self.log_warning(f"「{name}」没读到训练项详情（可能点偏了），往上挪 26px 重点一次")
                self.click(row["cx"], row["cy"] - 26)
                names, pct, level, equips = self._sample_item(row)
            else:
                # 默认项不能补点（会开训），只能等画面渲完再重采一次
                self.log_warning(f"「{name}」默认帧没读到训练项详情 → 等一拍重采（仍然不点击）")
                names, pct, level, equips = self._sample_item(row, warmup=0.6)

        # 页面守卫：读数途中页面可能已经变了（实测第 6 周点开「体能」时，
        # 画面已经跳到「器材事件」，后面 3 步全在对着事件页点训练项 + 点决定）。
        # 一旦不是训练项页就立刻交回主循环，别把后续训练项也点一遍。
        f_chk = self._frame()
        if f_chk is not None:
            now_page = self._classify(self._texts(f_chk), f_chk)
            if now_page != "训练项页":
                self.log_warning(f"读数途中页面已变成「{now_page}」→ 放弃本次训练项比较，交给主循环")
                return None

        # 三项全空 = 这次读数整个失败了（取帧全 None / 画面还在渲染），
        # 不能当成「0 队友 0 分」参与排名，否则会把本来最好的选项排到最后。
        valid = not (level is None and pct is None and not names)
        if not valid:
            # 2026-11-25：以前这个计数只在「部分失败」那条分支里加，最惨的
            # 「整次 0 帧有效」反而漏计，摘要里永远写「读数失败 0 项」。
            # 现在按「每个训练项一次读数」在这里统一计。
            self.stat["sample_fail"] += 1
            # 2026-11-26（玩家）：0 帧不许蒙着继续 —— 默认直接停下等人看画面。
            self._read_fail_stop_now(
                name, f"6 帧里 0 帧读到训练项详情（方式：{how}）", frame=self._frame())
            return None
        # 默认选中的那一项，证据就用刚进页面时的原始帧（数据也是从这一帧读的）
        f2 = shot if shot is not None else self._frame()
        if f2 is not None and self.config.get("保存截图"):
            self._shot(f2, f"item_{idx}")
        rec = {"row": row, "pct": pct, "mates": 0, "level": level,
               "valid": valid, "names": set(names), "score": 0.0,
               "equips": equips or list(base_equips), "how": how}
        # 读数证据（玩家 16:47 要人工检查）：每个训练项一帧图 + OCR 原文 +
        # 这次读到的队友/器材/失败率/等级；打分在下面算完后会再补写一份汇总。
        f2_items = self._texts(f2) if f2 is not None else []
        audit_txt = (
            f"第{audit_week}周 星期{audit_day}  读数时刻 {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"训练项：{name}  有效读数：{valid}  "
            f"读数方式：{'默认选中帧(未点击)' if how == 'default' else '点开胶囊后读数'}\n"
            f"队友({len(names)})：{names}\n"
            f"器材({len(equips or base_equips)})：{equips or base_equips}"
            f"{'' if equips else '（本帧没读到，用进页面基线）'}"
            f"（图像识别，按训练项各自计分；品质判据："
            f"普=浅黄细框 edge_sat<185 / 金=浓橙粗框 edge_sat≥185 / "
            f"彩=彩虹光晕 rainbow≥0.30 且 冷暖共存，**不看 MAX 标记**；判据见 docs/04 #73 #74）\n"
            f"失败率：{pct}%   等级：{level}\n"
            f"—— 本帧 OCR 原文 ——\n"
            + "\n".join(f"{it.get('cx'):.0f},{it.get('cy'):.0f}  {it['t']}"
                        for it in (f2_items or []))
        )
        self._audit_save(audit_week, audit_day, f"item{idx}_{name}", f2, audit_txt)
        return rec

    def _main_char_of_round(self, scored, cfg):
        """本轮主训人员是谁 —— 每项都在场的那个名字（实测只有主训本人满足）。

        玩家 2026-11-23 两条要求：
          1.「每轮训练你要知道主训人员是谁，不能写死名字」
             主训每局会换（上一局希雅、这一局闪堂），所以按「每个训练项都在场」自动判。
          2.「经理也是算作队友的」
             所以判出来**只记录、不剔除**；恒在场 = 对每个训练项都 +1，排名不受影响。

        【2026-11-26 玩家纠正】经理**不是常驻**（实测 25.1%，按项概率出现），
        所以「满场」的候选只可能是主训本人；这里不再假设「主训 + 常驻经理」两个候选。
        实测 1124 次读数：希雅 100% 出场、其余名字 25~29%，判据稳定。

        判不出来（只采到一个训练项、或 OCR 漏读）就返回 None，不猜。
        多个候选都满场时取出现帧数最多的那个。
        """
        if len(scored) < 2:
            return None
        # resident_ratio 保持 1.0（必须每个训练项都读到）：判宽了会把 3 字的支援
        # （百目鬼/佐久间）误认成主训，而 _remember_main_char 会把它加进
        # known_main_chars 当成「粘连词前缀」→ 这个名字以后会被永久剔掉。
        # 认不出只是少打一条日志，评不了分，宁可认不出。
        ratio = float(cfg.get("resident_ratio", 1.0) or 1.0)
        cnt = {}
        for d in scored:
            for n in d["names"]:
                cnt[n] = cnt.get(n, 0) + 1
        need = max(2, round(len(scored) * ratio))
        cands = {n: c for n, c in cnt.items() if c >= need}
        if not cands:
            return None
        return max(cands.items(), key=lambda kv: (kv[1], len(kv[0])))[0]

    def _force_skill_when_risky(self, scored, cfg):
        """失败率全高于阈值 + 商店没精力道具 → 改练指定训练项（默认「意识」）。"""
        force = cfg.get("force_when_risky") or {}
        if not force.get("enabled", True):
            return None
        thr = int(force.get("fail_over", 30))
        want = str(force.get("skill", "意识"))
        if any(d["pct"] is None for d in scored):
            # 有训练项没读到失败率 → 不能断定「全部高风险」，那条未读到的可能正是安全项
            self.log_info("有训练项没读到失败率，无法断定全部高风险 → 按原排名")
            return None
        known = [d["pct"] for d in scored if d["pct"] is not None]
        if not known or not all(p > thr for p in known):
            return None
        if self.shop_has_stamina is None:
            self.log_info(f"失败率全部 >{thr}%，但本期没进过商店，不知道有没有精力药 → 按原排名")
            return None
        if self.shop_has_stamina:
            self.log_info(f"失败率全部 >{thr}%，但商店有精力道具在卖 → 按原排名")
            return None
        cand = next((d for d in scored if d["row"]["t"] == want), None)
        if not cand:
            self.log_warning(f"失败率全部 >{thr}% 且商店无精力道具，但「{want}」今天没角标 → 按原排名")
            return None
        self.log_info(f"失败率全部 >{thr}% 且商店无精力道具 → 改练「{want}」（成功率最高）")
        return cand

    # 读数帧「已经不在训练项页」的硬指纹（2026-11-25 实跑归纳）。
    #   · 经理增益：点训练项后直接开训 → 三选一，画面背景还挂着「心·技·体」，
    #     会被 is_attr_panel 当成"加成动画"一直等，是 0 帧有效的最大来源；
    #   · 剧情/剧本事件：右上角一定有「跳过」，训练项页没有这个词；
    #   · 结算遮罩：整屏半透明 + 「点击屏幕继续」。
    # 只在「画面里一个训练项条目都没有（hits==0）」时才敢用，避免把
    # 训练项页上真有「跳过」的浮层（比如合宿）误判。
    ITEM_LEFT_HINTS = (
        ("结算遮罩", ("点击屏幕继续", "点击继续")),
        ("剧情事件", ("剧本事件", "跳过剧情", "跳过")),
    )

    def _left_item_page(self, txt, hits):
        """读数帧是否已经离开训练项页 → 返回页面名，否则 None。见 ITEM_LEFT_HINTS。"""
        if hits:
            return None
        for page, keys in self.ITEM_LEFT_HINTS:
            if any(k in (txt or "") for k in keys):
                return page
        return None

    def _sample_item(self, row, frames=6, gap=0.18, warmup=0.35, max_tries=18,
                     min_frames=4):
        """点开训练项后等 0.4 秒（选中态出来），再连拍几帧投票成稳定值。

        2026-11-23 10:14 CoreSweepTask 逐帧扫查的结论（玩家提示「不用特定时间窗口」）：
            点完训练项后**选中态会一直保留**，不是一闪而过的浮层：
              · 帧00（+0.34s）偶有缺字，帧01（+0.5s）起「失败率 N%」稳定出现；
              · 球场上的队友名（佐久间 / 希雅）和主训（闪堂）、中间器材卡也一直在。
            所以只需 0.4s 起手 + 3~5 帧确认，不需要长窗口，也不需要死等 1.2s
            （那版会拍到别的东西，实测 6 帧全空）。

        为什么要多帧投票：
            过渡期 OCR 会把相邻两个名字标签粘成一个（「百目鬼」+「希雅」→「百希雅」），
            单帧读数会在 0~3 个队友之间乱跳。凑够 2 帧失败率 + 2 帧名字就提前收工。
        """
        self.sleep(warmup)
        pcts, name_sets, levels = [], [], []
        # 器材：训练项页中部会摆 1~3 张卡（玩家：「中间一个器材（鞋子），不是很明显吗」），
        # 卡面是这次训练带的支援单位，外框金/彩光 = 品质。选中态一直保留，所以每帧都能读。
        equips = []
        used = 0
        tries = 0
        bad_streak = 0
        # 2026-11-25：本次读数是否被「画面已经切走」打断（经理增益 / 剧情 / 结算遮罩）。
        # 记在这里，交给 _measure_item 判断「不要补点、不要排名」。
        self._item_interrupt = None
        while used < frames and tries < max_tries:
            tries += 1
            f = self._frame_retry()
            if f is None:
                self.sleep(gap)
                continue
            its = self._texts(f)
            hits = len({it["t"].replace(" ", "") for it in its
                        if it["t"].replace(" ", "") in self.SKILLS})
            # 浮层盖住右列时 hits 会掉到 0~1，所以「还像训练项页」不能只看训练项名：
            # 训练项名 ≥1 / 有「失败率」/ 有 Lv·MAX / 场上 ≥2 个队友名，任一命中就算。
            # 但也不能放太松，否则切场景的中途帧会把别的页面文字当队友
            # （05:29 出现过把出行页的「游戏厅」当队友）。
            names = self._court_names(its, f)
            has_pct = any("失败率" in it["t"] for it in its)
            has_lv = any(re.match(r"^(LV\.?\s*\d+|MAX)", it["t"].replace(" ", "").upper())
                         for it in its)
            # 反例加固（2026-11-23 10:32 实测）：读数中途点了按钮切到「赛前准备」，
            # 那一帧把阵容页的位置名（分卫/大前/控卫）当成队友、把球队大卡当成器材，
            # 结果唯一一项得分 8 分，直接定案选错训练项。只要出现比赛/结算类的字眼就丢帧。
            _txt = " ".join(it["t"] for it in its)
            off_core = is_attr_panel(_txt) or any(w in _txt
                           for w in ("赛前准备", "跳过比赛", "前往比赛", "MVP", "目标达成",
                                     # 2026-11-23 12:10 实跑发现：点训练项后有时先弹「心·技·体」
                                     # 属性/加成大浮层，把训练项详情整个盖住。这类帧以前会被
                                     # 当成训练项页的错误读数，现在明确丢掉（48% 的读数
                                     # 0 帧有效就是栽在这上面）。
                                     "表情升级"))
            looks_core = (not off_core) and (hits >= 1 or has_pct or has_lv or len(names) >= 2)
            if not looks_core and not off_core:
                # 框架锚点补位（2026-11-24）：点训练项后常弹「倍率加成 / 心·技·体」浮层把
                # 右列训练项名和失败率整片盖住，文字判据全灭 → 这一帧白丢。但训练项页
                # 的「决定」按钮在浮层之下仍在，用框架模板匹配（4 套版式，任一命中即算）
                # 做像素级确认，比"靠文字猜"稳。只在这一页的 4 个锚点上匹配，不做全页遍历。
                if self._anchor_page(f, only="训练项页") == "训练项页":
                    looks_core = True
                    self._vis_bump("anchor_rescue")
            if not looks_core:
                # 【2026-11-25 三轮实跑修正】122 次「读数 0 帧有效」的主因：
                # 点开训练项后游戏常常**根本没给你训练项详情**，而是先弹
                #   ①「请选择一种加强训练」三选一（= 这一下已经把训开掉了）
                #   ②「剧情事件 / 剧本事件」（右上角有「跳过」）
                #   ③「点击屏幕继续」结算遮罩
                # 旧逻辑把这些帧当"加成浮层"一直等到 tries 打满（≈5 秒），
                # 等完还按 26px 偏移补点一次 —— 那一击正好落在经理增益卡片 /
                # 事件选项上，等于替玩家瞎选。所以先认「已经离开训练项页」，
                # 命中就立刻停手，一帧不再点。
                left = self._left_item_page(_txt, hits)
                if left:
                    self._item_interrupt = left
                    self.log_warning(f"画面已切到「{left}」→ 立刻停止读数，不补点，交给主循环"
                                     f"（文字 {[it['t'] for it in its][:10]}）")
                    break
                # 【2026-11-23 13:1x 实跑修正】点开训练项后游戏先播一段「加成展示」动画
                # （画面上只剩「倍率加成」「属性加成」「C」这类字，1~3 秒才消失）。
                # 以前把这类帧也算进 bad_streak，4 帧（≈0.7s）就判「页面切走了」收工，
                # 于是 0 帧有效的占比 20%。现在分两种：
                #   · 加成/倍率/属性面板这类**已知过渡动画** → 耐心等，不算失败；
                #   · 真·切走（出现赛前准备/MVP 等）→ 才累加 bad_streak 早退。
                if is_attr_panel(_txt) or ("倍率加成" in _txt) or (len(its) <= 3 and used == 0):
                    self.sleep(0.35)          # 等动画播完（循环开头的 tries 已经计过数）
                    continue
                bad_streak += 1
                if bad_streak >= 4 and used == 0:
                    self.log_warning(f"连续 4 帧都不像训练项页 → 页面已经切走，停止读数"
                                     f"（画面文字 {[it['t'] for it in its][:8]}）")
                    break
                self.sleep(gap)
                continue
            bad_streak = 0
            used += 1
            p = self._read_pct(its)
            if p is not None and p <= 100:      # 210%、230% 这类是 OCR 把两个数字粘了
                pcts.append(p)
            name_sets.append(set(names))
            lv = self._skill_level(its, row)
            if lv:
                levels.append(lv)
            try:
                cs = find_cards(f)
                equips.append(tuple(card_glow(f, c) for c in cs))
                if used == 1:
                    self.log_info(f"读数帧 {f.shape[1]}x{f.shape[0]} 器材 {len(cs)} "
                                  f"{[(int(c['x']), int(c['y']), card_glow(f, c)) for c in cs]}")
            except Exception as e:      # 器材读失败不能拖累训练项读数
                self.log_info(f"器材检测失败（忽略）：{e}")
            # 【2026-11-23 12:05 实跑修正】原来 `>=2 帧就 break`，一局下来 78% 的训练
            # 只采到 2 帧。配合下面「名字要出现 >=2 帧才算」，等于**两帧都得读到**——
            # 漏读一帧就少一个队友，得分直接从 5.0 掉到 3.0，选出来的课自然比手打差。
            # 现在至少 min_frames 帧才允许收工，多拍 2 帧成本 <0.4s，换来名字读全。
            if used >= min_frames and len(pcts) >= 2 and len(name_sets) >= min_frames:
                break
            self.sleep(gap)

        mates = []
        if name_sets:
            cnt = {}
            for s in name_sets:
                for n in s:
                    cnt[n] = cnt.get(n, 0) + 1
            # 出现 2 帧以上就算：名字标签是淡入的，前 1~2 帧读不到很正常；
            # 粘连词/误读已经由 _is_mate_name 过滤，这里不用太严。
            # 【2026-11-23 10:14 扫查修正】这里**不再按 MAIN_CHAR 剔人**：
            # 主训人员每局都可能换（这一局是「闪堂」，上一局是「希雅」），
            # 写死一个名字必然剔错。谁该忽略交给 _do_training_core 用「每个训练项都有」
            # 的常驻名来判。
            # 门槛随帧数走：6 帧要 4 帧命中，4 帧要 2 帧命中。
            # （原来写死 >=2，帧少时等于"必须每帧都读到"，见上面 12:05 那条）
            need = max(2, int(len(name_sets) * 0.6 + 0.5))
            mates = [n for n, c in cnt.items() if c >= need]

        pct = None
        if pcts:
            cnt = {}
            for p in pcts:
                cnt[p] = cnt.get(p, 0) + 1
            pct = max(cnt.items(), key=lambda kv: (kv[1], -kv[0]))[0]

        level = None
        if levels:
            cnt = {}
            for v in levels:
                cnt[v] = cnt.get(v, 0) + 1
            level = max(cnt.items(), key=lambda kv: kv[1])[0]
        equip = ()
        if equips:
            # 【2026-11-23 12:10】器材是**一直画在场上**的，读到 0 张是检测漏了，
            # 不是"没有"。原来看票数取多数 → 3 帧 0 张 + 2 帧 1 张就判成"没器材"，
            # 一场少 0.5~1.5 分。现在只要有非 0 帧就以非 0 帧为准。
            nz = [e for e in equips if e]
            cnt = {}
            for e in (nz or equips):
                cnt[e] = cnt.get(e, 0) + 1
            equip = max(cnt.items(), key=lambda kv: (kv[1], len(kv[0])))[0]
        if used == 0:
            # 一帧都没通过「像训练项页」的判据 —— 把画面文字和截图留下来，
            # 不然只能猜（实跑里 48% 的读数是这种情况）。
            try:
                self.log_warning(f"读数 0 帧有效，画面文字：{[it['t'] for it in its][:14]}")
                self._shot(f, "core_fail")
            except Exception:
                pass
        if used < frames:
            self.log_info(f"训练项读数 {used}/{frames} 帧有效（试了 {tries} 次，废帧已丢弃）")
        return mates, pct, level, list(equip)

    def _skill_level(self, items, row):
        """训练项条目右边那个 Lv.1 / Lv.2 / MAX。"""
        best, best_d = None, 1e9
        for it in items:
            t = it["t"].replace(" ", "").upper()
            if not re.match(r"^(LV\.?\s*\d+|MAX)", t):
                continue
            d = abs(it["cy"] - row["cy"]) + max(0.0, it["cx"] - row["cx"]) * 0.15
            if d < best_d:
                best, best_d = t, d
        return best

    def _apply_fail_limit(self, scored, cfg):
        """失败率上限：>limit 的踢出排名，≤limit 的**允许赌**。

        口径演进（玩家 2026-11-23 三次）：
          ① 早先：只做乘法折扣 → 可能选到 40%/50% 的项；
          ② 后来：`fail_limit: 0` 硬性只选 0% → 太保守，把「收益明显更高、
             失败率 20%」的好课全排掉了；
          ③ 2026-11-23 中午：「失败可以赌一把，收益如果很高，小于 30 都能去」
             → `fail_limit: 30`。30 以内不排除，交给期望收益排序。
          ④ 2026-11-24 曾按「周一到周六都训练而且不失败」改成 `fail_limit: 0`；
          ⑤ **玩家当天撤回：「不失败只是理想状态，不是严格禁止」→ 还原 `fail_limit: 30`**
             （strict_fallback 回到 old）。0% 的课只是期望值更高，不是硬门槛；
             高收益的 20~30% 课照样赌，这才是人工手打的选法。
        全部训练项都 >limit 时退回原排名 —— 否则当天就彻底没得练了。
        读不到失败率（pct=None）仍视为不安全（不能假定它 0%）。
        """
        lim = cfg.get("fail_limit")
        if lim is None or not scored:
            return scored
        safe = [d for d in scored if d["pct"] is not None and float(d["pct"]) <= float(lim)]
        if not safe:
            # fail_limit=0 + strict_fallback=min_fail（2026-11-24 终局目标 ②「不失败」）：
            #   一个 0% 的都没有时，不再「退回原排名随便赌」，改成只留**失败率最低**的那档。
            #   老行为（strict_fallback: old）才退回原排名。
            if float(lim) <= 0 and str(cfg.get("strict_fallback") or "min_fail") == "min_fail":
                known = [d for d in scored if d["pct"] is not None]
                if known:
                    low = min(float(d["pct"]) for d in known)
                    keep = [d for d in known if float(d["pct"]) == low]
                    self.log_warning(
                        f"今天没有 0% 的稳课（最低失败率 {low:g}%）→ 只保留最低风险项 "
                        f"{[(d['row']['t'], d['pct']) for d in keep]}，不碰更高的")
                    return keep
            self.log_warning(f"所有训练项失败率都 >{lim}%，只能按原排名（今天没得选，硬着头皮练）")
            return scored
        if len(safe) < len(scored):
            drop = [(d["row"]["t"], d["pct"]) for d in scored if d not in safe]
            self.log_warning(f"失败率 >{lim}% 不赌，排除 → {drop}")
        willing = [(d["row"]["t"], d["pct"]) for d in safe if d["pct"]]
        if willing and cfg.get("log_gamble", True):
            self.log_info(f"阈值 {lim}% 以内允许赌 → 可下注的项 {willing}"
                          f"（按 收益×(1-失败率) 排，谁期望高选谁）")
        return safe

    def _apply_consciousness_boost(self, scored, cfg):
        """精力低 → 给「意识」加权。

        玩家 2026-11-23：**意识训练不消耗精力，反而会少量增加精力**，成功率也最高。
        所以它是「低精力也能继续训练」的钥匙 —— 周一到周六全训练靠的就是它。
        精力 ≥ stamina_below 时不加权，免得白白占掉成长位。
        """
        cons = cfg.get("consciousness") or {}
        if not cons.get("enabled", True) or not scored:
            return
        st_now = self.stamina if self.stamina is not None else 999
        low = float(cons.get("stamina_below", 30))
        if st_now >= low:
            return
        target = str(cons.get("skill") or "意识")
        hit = [d for d in scored if d["row"]["t"] == target]
        if not hit:
            self.log_info(f"精力 {st_now} < {low}，但「{target}」今天没有角标，按原排名")
            return
        boost = float(cons.get("boost", 2))
        for d in hit:
            d["score"] += boost
        self.log_info(f"精力 {st_now} < {low} → 「{target}」加权 +{boost:g}"
                      f"（不耗精力、小幅回精力、成功率最高）")

    def _score_item(self, mates, level, pct, cfg, equips=None, skill=None):
        """训练项打分 = 出场队友数 + 器材，再按失败率打折，最后乘角色权重。

        2026-11-23 玩家口径（当次确定）：
          - **训练项等级不计分**（Lv.1/Lv.2/MAX 三档全部当 0），只是照旧读出来打在日志里，
            方便人工复核；配置里 level_bonus 三项已置 0。
          - 失败率 = 乘法折扣：分数 ×(1 - 失败率/100 × fail_weight)，fail_weight=1.0
            意味着 30% 失败率直接打七折、50% 打五折 —— 「失败 = 白扔一次精力」按比例扣。
          - 失败率**全部**高于 30% 且商店无精力道具时，不走这套打分，改由
            _force_skill_when_risky() 强制练「意识」。

        【2026-11-23 第二次纠正】「这页没有器材卡」是错的（玩家当场指出
        「中间一个器材（鞋子），不是很明显吗」）。实机 70 帧复核：中场确实摆着
        1~3 张支援卡，选之前就在画面上（选中态一直保留），外框金/彩光可判。
        检测用 src/core/cards.py 的 find_cards + card_glow。

        现在参与计分的信号有四个：
          1. 场上出场队友数（含经理、含主训本人）  ← 每个 +teammate 分
          2. 器材卡：每张按档位计（普 0.5 / 金 1.0 / 彩 1.5）
             器材按训练项分布（开局选 5 件，训练中分布在不同项，也可能不出现），
             档位是局内熟练度提升后的暴击光效 —— 暴击项收益更高，所以按档位计分。
          3. 失败率（失败 = 白扔体力）→ 整包乘法打折
          4. 训练项等级 Lv.1/Lv.2/MAX ← 只记录，**不计分**（玩家口径）

        器材**不走 OCR**（玩家 2026-11-26 点明「器材上面没有文字」）：
        卡面是插画/图标，没有任何可读文字，识别靠 src/core/cards.py 的颜色掩膜 + 轮廓
        + 光晕色，只能得到「几张 + 此刻是否在暴击（普/金/彩）」，读不出「是哪件器材」。
        """
        # 队友计分：普通队友 teammate（默认 1.0），球队经理单独 manager_weight（默认 2.0）。
        # 【2026-11-26 玩家纠正】经理**不是常驻**：实测 1124 次读数里出现 25.1%，
        # 和普通支援同量级；只是它给的加成更值钱，所以权重更高。
        # 因此这里严格按「名字读到才算」—— 没读到的项不加经理分，不假定它在场。
        # 老配置没配经理名时退化为「全员同权」，行为不变。
        teammate_w = float(cfg.get("teammate", 1.0))
        mgr_w = float(cfg.get("manager_weight", teammate_w))
        mgr_names = set(cfg.get("manager_names") or [])
        base = sum(mgr_w if m in mgr_names else teammate_w for m in mates)

        # 器材：训练项页中场摆着的 1~5 张支援卡，按档位计分。
        #   档位 = 熟练度提升后几率的暴击光效（普=未暴击 / 金 / 彩），出现后持续显示。
        #   暴击了这一项的收益更高，所以这里直接按档位加分（配置 equipment_tier）。
        if equips:
            tbl = cfg.get("equipment_tier") or {}
            base_card = float(cfg.get("equipment", 0.5))
            for g in equips:
                base += float(tbl.get(g, base_card))

        lv_table = cfg.get("level_bonus") or {}
        key = "MAX" if (level or "").upper().startswith("MAX") else ""
        if not key and level:
            m = re.search(r"(\d+)", level)
            key = f"Lv.{m.group(1)}" if m else ""
        base += float(lv_table.get(key, 0.0))

        if pct:
            keep = max(0.0, 1.0 - float(pct) / 100.0 * float(cfg.get("fail_weight", 1.0)))
            base *= keep
        # 角色（训练项）额外权重：2026-12-15 玩家换队伍后，弹跳/防守各 ×1.5。
        # 按训练项名匹配，命中才乘；没列出的项或没传 skill 名 = ×1.0（行为不变）。
        if skill:
            sw = cfg.get("skill_weight") or {}
            mult = float(sw.get(skill, 1.0))
            if mult != 1.0:
                base *= mult
        return base

    def _tuning(self):
        """读 config/strategy.yaml 的 tuning 段（只读一次）。"""
        if getattr(self, "_tuning_cache", None) is not None:
            return self._tuning_cache
        try:
            import yaml
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            with open(os.path.join(root, "config", "strategy.yaml"), "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            self._tuning_cache = data.get("tuning", {}) or {}
        except Exception as e:
            self.log_warning(f"读 strategy.yaml 失败，用内置默认值：{e}")
            self._tuning_cache = {}
        return self._tuning_cache

    def _cfg(self, *names, default=None):
        """按顺序取第一个有值的配置项（用于配置项改名后的兼容）。"""
        for n in names:
            try:
                v = self.config.get(n)
            except Exception:
                v = None
            if v is not None and v != "":
                return v
        return default

    def _stamina_state(self):
        """重新取一帧，返回 (局外专注当前值, 上限, 弹窗是否还开着)。"""
        f = self._frame()
        if f is None:
            return None, None, None
        its = self._texts(f)
        focus = cap = None
        for it in its:
            ab = self._parse_ab(it["t"])
            # 这是专注恢复弹窗，上下文必然是局外专注 —— 直接给 hint，
            # 不再靠数字指纹（上限会变/溢出）。
            if ab and self._ab_kind(*ab, hint="focus") == "focus":
                focus, cap = ab[0], (ab[1] or self.FOCUS_CAP)
        opened = any(it["t"].strip() in ("使用", "使用道具", "专注恢复") for it in its)
        return focus, cap, opened

    def _do_focus(self, items, frame):
        """「专注恢复」弹窗 = 补**局外体力**（上限 150，允许溢出显示成 202/150）。

        资源模型（玩家 2026-11-23 当面纠正 + 06:49 补充的背景）：
          * 局外体力（上限 150）：账号级门票，不够就开不了训练；
            唯一补给方式是药水（小瓶 +30 / 大瓶 +60）。**绝不用钻石。**
          * **一次训练固定消耗 30** —— 所以完全不需要补满，够 30 就行。
          * 局内精力（⚡ a/130）：训练消耗它，恢复只靠局内事件「精力+X」
            和周末「公园」(+30/+70)。**药水补不了它**。

        页面事实（06:01 MCP 探针逐帧确认）：
          列表页三行 —— 钻石购买 专注+60（按钮文字是价格「50」，不是「使用」）
                       专注能量饮料 专注+30（拥有 22）
                       专注能量饮料·大瓶装 专注+60（拥有 28）
          点某行「使用」只是打开详情，详情页底部「使用道具」才真正生效。

        安全阀：读不到 150 上限的数字（说明不是体力弹窗）就直接关，不碰药水。

        ⚠️ 溢出问题的来龙去脉（玩家 2026-11-23 06:43 / 06:49 两次指出）：
          旧版不看剩余空间，永远点最下面那行（大瓶 +60），早期还按「点了几次」计数。
          2026-11-23 06:49 玩家看到顶栏体力是 **202/150**（已溢出），
          而日志里体力一直显示 None/None —— 真因是 `_parse_ab` / `_read_stamina`
          里的 `a <= b` 校验把溢出值整个丢掉了，OCR 吞掉斜杠时还会把 202 读成 20，
          于是以为"不够"又去补，越补越溢。

          现在两条铁律：
            1. 体力 ≥ 30（够一次训练）→ 一滴都不补，连弹窗都直接关；
            2. 要补只喝**小瓶 +30**（刚好一次），小瓶没库存才退大瓶。
        """
        mode = str(self._cfg("专注恢复", "体力恢复", default="用道具"))
        s_cfg = self._tuning().get("stamina") or {}
        allow_item = bool(s_cfg.get("use_item", True))     # 玩家要的「是否允许使用体力药水」
        limit = int(s_cfg.get("max_per_round")
                    or self._cfg("每轮最多补专注次数", "每轮最多补体力次数", default=1))
        close_xy = (0.927, 0.135)          # 右上角 X
        use_item = self._find(items, ["使用道具"], exact=True)

        def close(reason):
            self.log_warning(f"专注恢复：{reason}，关闭弹窗")
            self.click_relative(*close_xy)
            self.stamina_refills = 0        # 这次补药结束，下次弹窗重新计瓶数

        # ---- 玩家开关：不允许喝药就直接关弹窗（工作台里就是这颗开关）----
        if not allow_item:
            close("配置 stamina.use_item=false，不允许使用精力药水")
            return True

        # ---- 详情页：按下「使用道具」才算真喝掉 ----
        if use_item and mode != "关闭":
            before, _, _ = self._stamina_state()
            if before is None:
                close("读不到专注数值，疑似不是局外体力弹窗，不喝药")
                return True
            self._click_item(use_item, f"[确认使用道具 当前专注{before}]")
            self.sleep(1.1)
            after, cap2, still_open = self._stamina_state()
            gained = (after is not None and before is not None and after > before)
            # 「弹窗关了」也算成功，但必须真读到过一次数值，否则可能是 OCR 抽风
            if gained or (still_open is False and after is not None):
                self.stamina_refills += 1
                self.stamina_misses = 0
                self.log_info(f"局外专注 {before}→{after}（第 {self.stamina_refills}/{limit} 瓶）")
            else:
                self.stamina_misses += 1
                self.log_warning(f"喝药没生效（专注 {before}→{after}），"
                                 f"连续无效 {self.stamina_misses} 次")
                if self.stamina_misses >= 2:
                    close("连续两次点「使用道具」都没反应")
            return True

        # ---- 列表页 ----
        if mode == "关闭" or self.stamina_refills >= limit:
            close(f"已喝 {self.stamina_refills}/{limit} 瓶，不再补")
            return True

        uses = [it for it in items if it["t"].strip() == "使用"]
        if not uses:
            close("没有「使用」按钮（药水库存空了）")
            return True

        # 先确认这是 150 上限的局外体力弹窗，避免把别的「使用」误当成药水
        cur = cap = None
        for it in items:
            ab = self._parse_ab(it["t"])
            if ab and self._ab_kind(*ab, hint="focus") == "focus":
                cur, cap = ab[0], (ab[1] or self.FOCUS_CAP)
        if cur is None and not any("专注" in it["t"] for it in items):
            close("页面上没有专注(150)数值，判定不是局外体力弹窗，不喝药")
            return True
        if cur is not None:
            gap = max(0, (cap or 150) - cur)
            if gap <= 0:
                close(f"体力 {cur}/{cap} 已满（甚至溢出），不补")
                return True
            # 玩家给的关键背景（2026-11-23 06:49）：**一次训练只消耗 30**。
            # 所以根本不需要补满，够 30 就别动药水 —— 这是最省、也最不可能溢出的做法。
            if cur >= 30:
                close(f"体力 {cur}/{cap} 已够一次训练（消耗 30），不补")
                return True
        else:
            # 数值读不到（OCR 抽风但有「专注」字样）：保守按「不够一次」处理，
            # 只可能喝到最小瓶 +30，绝不会又灌一记 +60 溢出
            gap = 30

        # 把每行「专注+N」按 y 坐标配对到该行的「使用」按钮上
        rows = []
        for u in uses:
            gain, best_dy = 0, 1e9
            for it in items:
                m = re.search(r"专注\+(\d+)", it["t"].replace(" ", "").replace("＋", "+"))
                if not m:
                    continue
                dy = abs(it["cy"] - u["cy"])
                if dy < best_dy:
                    gain, best_dy = int(m.group(1)), dy
            rows.append((gain, u))

        fit = [(g, u) for g, u in rows if g]
        if not fit:
            close("没读到药水加成数值，不喝")
            return True
        # 一次训练 30 → 优先喝小瓶(+30)，刚好够一次，一滴不浪费；
        # 小瓶没库存时才退而喝大瓶(+60)。
        small = [(g, u) for g, u in fit if g <= 30]
        gain, pick = max(small, key=lambda x: x[0]) if small else min(fit, key=lambda x: x[0])

        self._click_item(pick, f"[补体力 {cur}/{cap} 缺口{gap} 选+{gain}]")
        self.sleep(0.9)
        return True

    def _do_confirm_team(self, items, frame):
        """确认编队：记录人数/器材数，然后开打。「活动加速」默认不开，避免多花资源。"""
        h, w = frame.shape[:2]
        mates = [it for it in items if 0.1 < it["cy"] / h < 0.72 and 0.08 < it["cx"] / w < 0.62
                 and re.search(r"^(SSR|SR|UR|R)\b", it["t"])]
        names = {re.sub(r"^(SSR|SR|UR|R)\s*", "", it["t"]) for it in mates}
        equips = [it for it in items if 0.3 < it["cy"] / h < 0.72 and it["cx"] / w > 0.68
                  and _num(it["t"]) and len(it["t"]) <= 4]
        score = len(names) * 1.0 + len(equips) * 0.5
        self.log_info(f"训练项评分：队友 {len(names)} 人（{sorted(names)}），器材 {len(equips)} 个，小计 {score}")
        for it in items:
            if "消耗" in it["t"] or "确定要继续" in it["t"]:
                self.log_warning(f"开打前提示：{it['t']}")
        # 注册球员满的拒训提示由主循环全局检测（每帧、在所有页面逻辑之前）负责报错停机，
        # 这里不再重复判断——那条路径 return None 不会真正停任务，统一走全局 break。
        return self._click_confirm(items, frame)

    @staticmethod
    def _roster_full_hint(items) -> bool:
        """OCR 里有没有「注册球员达到上限 / 无法开始新的训练」这条拒训提示。

        2026-12-19 修正：昨天用的关键词（「球员数量上限」「无法进行新的训练」）
        和游戏真实文案对不上，所以一直读不到。参照 ok-hacking 的实测文案：
        「注册球员达到上限」「无法开始新的训练」。这条提示会盖在确认编队页上，
        一闪即逝，主循环每帧检测一次，读到就明确报错停机。
        不用「注册球员」这种宽词——训练结束页有「注册球员」球员卡，会误伤。
        """
        kws = ("注册球员达到上限", "无法开始新的训练", "注册球员数量上限", "无法进行新的训练")
        for it in items or []:
            t = str(it.get("t") or "")
            if any(k in t for k in kws):
                return True
        return False

    def _stop_roster_full(self, frame=None) -> None:
        """球员注册数满导致开训被拒 → 截图 + 桌面弹窗 + 明确报错 + 停机。"""
        if frame is not None:
            self._shot(frame, "roster_full")
        self.log_error(
            "游戏提示「注册球员数量上限，无法进行新的训练」→ 开训被游戏拒绝，已停下。"
            "需要去游戏里解约/清理注册球员腾出名額再重跑（不是脚本或坐标问题）",
            notify=True)
        self._alert_popup(
            "篮球少女：注册球员已满，无法训练",
            "点「开始训练」时游戏提示「注册球员数量上限，无法进行新的训练」。\n\n"
            "这是游戏本身的人数上限，不是脚本点错——所以按钮怎么点都没反应。\n\n"
            "请手动进游戏解约/清理几名注册球员，腾出名额后重新运行训练。")

    def _yellow_options(self, frame, items):
        """底部一排黄色选项按钮（随机事件的三选一）。必须同水平线 ≥2 个才算。"""
        h = frame.shape[0]
        out = []
        for it in items:
            if it["cy"] / h < 0.70 or len(it["t"]) < 2 or len(it["t"]) > 18:
                continue
            if self._yellow_ratio(frame, it["b"]) > 0.45:
                out.append(it)
        if len(out) < 2:
            return []
        best_row = []
        for it in out:
            row = [o for o in out if abs(o["cy"] - it["cy"]) < h * 0.12]
            if len(row) > len(best_row):
                best_row = row
        return sorted(best_row, key=lambda x: x["cx"]) if len(best_row) >= 2 else []

    def _score_option(self, text):
        """事件选项打分：统一走 `_reward_key`（笔记 > 训练项 > 未溢出精力 > 属性）。

        2026-11-23 06:43 玩家指出优先级问题后，这里不再单独维护一套权重。
        以前是「精力一律 60+数值×0.5」，精力快满时 +70 仍压过「+30 且带属性」，
        和出行页是同一个毛病。现在精力先按缺口截断，打平再比属性。
        """
        return self._key_value(self._reward_key(text))

    def _event_cards(self, frame, items):
        """事件页底部的黄色大卡片：按列聚成组，每张卡取「标题行 + 效果行」。

        为什么不用「训练事件」当页面指纹：真实事件页根本没有这四个字，
        只有一张对话框 + 底部 3 张黄卡片，只能靠「成排黄卡片」这个图像特征。
        """
        h, w = frame.shape[:2]
        cands = []
        for it in items:
            if it["cy"] / h < 0.60 or len(it["t"]) < 2 or len(it["t"]) > 26:
                continue
            # 2026-12-25 实跑（第4周周日 每日页）：右下角「出行」黄按钮 + 旁边「打折!」黄标
            # 各自被当成一张事件卡 → 每日页被改判成「剧情事件」→ 点「打折!」文字，白费一步。
            # 行动按钮文字、促销角标不是事件卡。
            tt = (it["t"] or "").strip()
            if tt in self.ACTION_BTNS or any(k in tt for k in
                                             ("打折", "商店", "新品", "上市", "出行", "比赛")):
                continue
            if self._yellow_ratio(frame, it["b"], pad=18) > 0.30:
                cands.append(it)
        if len(cands) < 2:
            return []
        # 事件卡在同一排（标题基线基本齐平）；不在同一排的散点不算（防按钮+角标拼成一组）
        ys = sorted(c["cy"] for c in cands)
        med_y = ys[len(ys) // 2]
        cands = [c for c in cands if abs(c["cy"] - med_y) <= 0.05 * h]
        if len(cands) < 2:
            return []
        cands.sort(key=lambda x: x["cx"])
        groups = []
        for it in cands:
            if groups and it["cx"] - groups[-1][-1]["cx"] < w * 0.18:
                groups[-1].append(it)
            else:
                groups.append([it])
        cards = []
        for g in groups:
            g.sort(key=lambda x: x["cy"])
            cards.append({
                "title": g[0]["t"],
                "text": " ".join(x["t"] for x in g),
                "cx": g[0]["cx"],
                "cy": g[0]["cy"],
            })
        return cards if len(cards) >= 2 else []

    def _do_event(self, items, frame, options=None):
        """随机事件：训练项 > 精力(未溢出) > 属性 > 金钱；判断不了选第一个。"""
        cards = self._event_cards(frame, items)
        if cards:
            scored = [(self._score_option(c["text"]), c) for c in cards]
            scored.sort(key=lambda x: -x[0])
            self.log_info(f"事件卡片打分: {[(c['title'], round(s, 1)) for s, c in scored]}")
            best = scored[0][1]
            self.log_info(f"选「{best['title']}」卡片：{best['text']}")
            self.click(best["cx"], best["cy"])
            return True

        opts = options if options is not None else self._yellow_options(frame, items)
        if not opts:
            h, w = frame.shape[:2]
            opts = [it for it in items
                    if 0.25 < it["cy"] / h < 0.95 and 0.08 < it["cx"] / w < 0.92
                    and 2 <= len(it["t"]) <= 16 and not re.match(r"^[\d/\.\+%]+$", it["t"])]
            opts = sorted(opts, key=lambda x: -x["cy"])[:3]
        if not opts:
            # 文字全读不出来时，先按图形找 2~4 个整齐的框（横排最右 / 竖排最上），
            # 再不行也只点右下角 —— 中心往往就是选项本身，点一下就替玩家选了。
            if self._do_pick_by_boxes(frame, tag="事件"):
                return True
            self.log_warning("事件页没识别到选项 → 点右下角推进（不点屏幕中心）")
            self._click_corner()
            return True
        scored = [(self._score_option(o["t"]), o) for o in opts]
        scored.sort(key=lambda x: -x[0])
        self.log_info(f"事件选项: {[(o['t'], round(s, 1)) for s, o in scored]}")
        best = scored[0][1]
        self._click_item(best, "[事件优选]")
        return True

    def _match_overlay(self, items):
        """未知页指纹匹配：命中返回 (名称, action)，否则 None。

        指纹表在 strategy.yaml → tuning.unknown.overlays。每项是
        `{name, keys: [...], action: next}`；keys 里任一关键词出现在画面文字里就算命中。
        可选 `exclude: [...]`：出现任一排除词则本条不命中（用来区分长得像的可交互页，
        例如经理增益页也有「心·技·体」，但有「确定」按钮，不该当属性浮层点掉）。
        纯展示页（比赛横幅、周总结、属性加成…）命中后走 `next`（点继续/中间推进），
        不再算「未知」——这样摘要里的未知次数才是真的「没见过」。
        """
        joined = " ".join(i["t"] for i in items)
        cfg = self._tuning().get("unknown") or {}
        for ov in cfg.get("overlays") or []:
            if not isinstance(ov, dict):
                continue
            excludes = ov.get("exclude") or []
            if excludes and any(str(k) in joined for k in excludes):
                continue
            keys = ov.get("keys") or []
            if any(str(k) in joined for k in keys):
                return (str(ov.get("name") or "已知浮层"), str(ov.get("action") or "next"))
        return None

    def _is_loading_frame(self, frame, items=None):
        """过场/加载帧 —— 画面还没渲染完或正在播过场，等一下就好，别判未知。

        实测两类（2026-11-23 15:15 / 15:19）：
        A. 白屏加载：顶部 HUD 在、主体整屏白。body std≈4，hud std≈42。
        B. 纯过场背景：紫色渐变+光斑，连 HUD 都没有，OCR 只从光斑里读出「9」。
           full std≈22、hud std≈16（远低于正常页的 90+），文字 ≤2 段。
        C. LOGO 转场（2026-11-23 17:12 实跑）：训练结果→大厅之间播蓝色剪影+篮球
           LOGO 动画，OCR 只读出「m」1 段就暂停。这帧有对比度(full std≈37)、
           不符合 A/B，但顶部无 HUD(hud std≈1.2)、大片蓝色剪影(占比≈27%)、
           背景米白(mean≈216)。离线扫全部截图只有这类帧命中，零误伤。
        D. 紫色半透明蒙版（2026-11-23 17:26 实跑）：每日页上方盖一层紫色转场
           蒙版（左紫三角+篮球水印+右斜杠），底下真实页面还在、OCR 能读出十几段
           文字（含训练/商店按钮），所以 B 的「文字≤2段」不满足。但这帧整屏偏紫
           (紫色像素占比≈68%)、整屏低对比(std≈18)。等蒙版消失即可，别当未知页。
        E. 训练结果动画（2026-11-23 21:12 实跑）：体育馆场景 + 左上「属性加成」
           横幅 + 四张未翻开的亮白卡片 + 光柱，OCR 只读 1 段，还常把「属性加成」
           读成「病性加成 / 肩性加成」。这帧 full std≈53、hud std≈54，A/B/C/D
           全不符合；但亮白(>225)占比≈8.7%、文字≤2段、顶栏周/天/精力全读不到。
           离线扫 204 张截图只命中 5 张同类动画帧，零误伤正常页。
        正常游戏页 full std 通常 >80、紫色占比极低，五种条件都碰不到，不会误伤。
        """
        if frame is None:
            return False
        try:
            h, w = frame.shape[:2]
            if h < 200 or w < 400:
                return False
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            hud_std = float(gray[0:70, :].std())
            body_std = float(gray[80:h, :].std())
            # A. 白屏加载：主体空白 + 顶部 HUD 还在
            if body_std < 12.0 and hud_std > 20.0:
                return True
            # B. 纯过场背景：整屏低对比 + 几乎没读到文字（HUD 都还没出现）
            #    mean 下限排除全黑/纯黑帧（正常过场是亮紫色，mean≈200）
            if items is not None and gray.std() < 30.0 and hud_std < 25.0 \
                    and 60.0 < float(gray.mean()) < 250.0 and len(items) <= 2:
                return True
            # C. LOGO 转场：蓝色剪影占画面 1/4、顶部无 HUD、米白背景、几乎没文字
            if items is not None and len(items) <= 2 and hud_std < 5.0 \
                    and 180.0 < float(gray.mean()) < 250.0:
                bl, rr = frame[:, :, 0], frame[:, :, 2]
                blue_ratio = float(((bl > 140) & (rr < 130) & (bl - rr > 50)).mean())
                if blue_ratio > 0.15:
                    return True
            # D. 紫色半透明蒙版盖住真实页面：整屏偏紫 + 低对比（文字多，B 不满足）
            if items is not None and gray.std() < 35.0:
                bl, gc, rr = frame[:, :, 0], frame[:, :, 1], frame[:, :, 2]
                purple_ratio = float(((bl > 140) & (rr > 110)
                                      & (bl - rr > 15) & (bl - gc > 10)).mean())
                if purple_ratio > 0.5:
                    return True
            # G. 训练结果「加成飘字」帧（2026-11-24 09:16 实跑）：教室立绘 + 两个「+15 意识」
            #    黄角标 + 底部一句「运控+30，意识+30」，OCR 5 段、无任何按钮，
            #    7.4b（≥3 属性词）/7.4c（要有等级字母）/E（≤4段）三条全接不住 → 判未知页 pause。
            #    特征：文字少（3~8 段）、一句行动按钮词都没有、且含「属性名+数字」增幅。
            #    正常功能页要么带「第N周/星期」，要么带训练/决定/下一步这类按钮词，碰不到这里。
            if items is not None and 3 <= len(items) <= 8:
                joined_g = " ".join(str(i.get("t", "")) for i in items)
                bad = ("第", "星期", "训练", "比赛", "商店", "确定", "下一步",
                       "跳过", "继续", "选择", "决定", "出行", "休息", "前往")
                if not any(k in joined_g for k in bad) and \
                        re.search(r"(?:%s)\s*[+＋]\s*\d+" % "|".join(ATTR_WORDS), joined_g):
                    return True
            # F. 蓝色剪影 LOADING 过场（2026-11-24 09:08 实跑，切剧本/切场景时出现）：
            #    整屏蓝白 + 大字 LOADING，OCR 只读到「-」1 段。实测 std 39.4、mean 203.7、
            #    白占比 0.355、hud_std 24.5、蓝色占比 0.417 —— C（hud_std<5）和
            #    _looks_transient（白占比<0.25）两条都接不住，于是判未知页 pause。
            #    特征很硬：**几乎没有文字 + 大片饱和蓝 + 亮底**，正常游戏页文字都远超 2 段。
            if items is not None and len(items) <= 2 and 150.0 < float(gray.mean()) < 245.0:
                bl, rr = frame[:, :, 0], frame[:, :, 2]
                blue_ratio = float(((bl > 140) & (rr < 130) & (bl - rr > 50)).mean())
                if blue_ratio > 0.30:
                    return True
            # E. 训练结果动画帧：亮白卡片+光柱，OCR 只剩几句被读花的碎片。
            #    实测同一帧读成「病性加成」(1段)、「-」(1段)、
            #    「肩性加成/つ/·体」(3段)，所以上限放宽到 4 段。
            #    离线扫 215 张截图：放宽后命中 7 张，全是这类动画帧，零误伤。
            if items is not None and len(items) <= 4:
                joined = " ".join(str(i.get("t", "")) for i in items)
                has_hud = any(k in joined for k in ("第", "星期", "/130", "/150"))
                over_words = ("加成", "属性", "提升", "成功", "获得", "等级", "结果")
                bright_ratio = float((gray > 225).mean())
                if (not has_hud) and bright_ratio > 0.04 \
                        and any(k in joined for k in over_words):
                    return True
            return False
        except Exception:
            return False

    def _looks_transient(self, items, frame):
        """画面还在播过场/动画的通用特征（不依赖具体画面规则）。

        文字 ≤2 段、顶栏 HUD（第N周/星期X/精力）一个都没读出来、也没有
        任何可点的行动/确认按钮，且画面不是纯黑纯白（那多半是采集失败）。
        2026-11-23 连续踩到白屏、紫渐变、LOGO、紫蒙版、「属性加成」动画，
        21:18 那次光柱把「属性加成」遮成「-」又漏了一条规则。与其一种一种补，
        不如这里做通用兜底：给几步宽限等动画自己过去，超时恢复原未知页处理，
        所以真实页面最多多等几秒，不会被永久跳过。
        """
        if frame is None or items is None or len(items) > 4:
            return False
        joined = " ".join(str(i.get("t", "")) for i in items)
        if any(k in joined for k in ("第", "星期", "/130", "/150")):
            return False
        buttons = ("训练", "休息", "出行", "比赛", "商店",
                   "确定", "下一步", "继续", "跳过", "关闭", "取消")
        if any(k in joined for k in buttons):
            return False
        try:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if not (8.0 < float(gray.std()) and 25.0 < float(gray.mean()) < 245.0):
                return False
            # 选人页 / LOGO 转场也有「≤4段文字、无HUD」，但它们整屏亮白
            # (>225 占比 0.6~0.9)，训练结果动画帧只有 0.06~0.09。上限 0.25
            # 排除前者，避免把真实选人页当过场等过去。
            return float((gray > 225).mean()) < 0.25
        except Exception:
            return False

    # 通用推进器认识的「往前走」字形词。出现这些就点，不需要知道这是哪一页。
    ADVANCE_WORDS = ("点击屏幕继续", "点击继续", "确定", "确认", "继续", "下一步",
                     "好的", "知道了", "返回", "跳过", "开始", "进入",
                     "是", "否", "取消", "关闭", "以后再说")

    def _color_buttons(self, frame, items=None):
        """找「像按钮」的色块 —— 用框架的 find_color_rectangles，不读文字。

        2026-11-24 去重：原来在 vision.py 里自己写 HSV 掩膜 + 轮廓筛选，
        框架 ok.util.color.find_color_rectangles 就是干这个的（还带填充率阈值），
        直接换成它，少维护一份 300 行的重复实现。
        """
        out = []
        if frame is None:
            return out
        h, w = frame.shape[:2]
        for kind, rng, bonus in (("yellow", BTN_YELLOW, 0.2), ("blue", BTN_BLUE, 0.0)):
            try:
                boxes = find_color_rectangles(
                    frame, rng,
                    min_width=int(w * 0.06), min_height=int(h * 0.028),
                    max_width=int(w * 0.60), max_height=int(h * 0.10),
                    threshold=0.62)
            except Exception:
                boxes = []
            for b in boxes:
                cx, cy = b.x + b.width / 2.0, b.y + b.height / 2.0
                if cy < h * 0.10:                       # 顶部 HUD
                    continue
                if cx > w * 0.86 and cy < h * 0.24:     # 右上角充值/礼包
                    continue
                score = (0.6 * b.confidence
                         + 0.3 * min((cy / h) / 0.85, 1.0)
                         + 0.1 * (1.0 - min(abs(cx / w - 0.5) * 1.7, 1.0)))
                out.append({"cx": cx, "cy": cy, "w": b.width, "h": b.height,
                            "kind": kind, "score": round(score + bonus, 3), "text": ""})
        out.sort(key=lambda d: -d["score"])
        kept = []
        for b in out:
            if any(abs(b["cx"] - k["cx"]) < k["w"] * 0.6 and
                   abs(b["cy"] - k["cy"]) < k["h"] * 0.8 for k in kept):
                continue
            kept.append(b)
            if len(kept) >= 6:
                break
        for b in kept:
            if items:
                b["text"] = self._text_on_button(b, items)
        return kept

    @staticmethod
    def _text_on_button(btn, items):
        """这个按钮框里/附近有哪段 OCR 文字（只给日志和危险词判断用）。"""
        for it in items or []:
            if (abs(it["cx"] - btn["cx"]) <= btn["w"] * 0.8
                    and abs(it["cy"] - btn["cy"]) <= btn["h"] * 0.9):
                return it["t"]
        return ""

    def _danger_button(self, btn, items):
        """按钮上/附近的文字是不是「花钱」动作。返回 (bool, 命中文字)。"""
        for it in items or []:
            if (abs(it["cx"] - btn["cx"]) <= btn["w"] * 0.8
                    and abs(it["cy"] - btn["cy"]) <= btn["h"] * 0.9):
                t = it["t"]
                if any(w in t for w in DANGER_TEXT):
                    return True, t
                if "恢复" in t and any(ch.isdigit() for ch in t):
                    return True, t
        return False, ""

    @staticmethod
    def _frame_diff(a, b):
        """两帧差多少（0~100 的「变化率」）。框架没有帧差接口，这里保留 6 行自写。

        缩到 160x90 再比灰度均值差 —— 飘字/粒子这种小面积变化不会被误判成「页面变了」。
        """
        try:
            if a is None or b is None:
                return 0.0
            if a.shape != b.shape:
                b = cv2.resize(b, (a.shape[1], a.shape[0]))
            ga = cv2.resize(cv2.cvtColor(a, cv2.COLOR_BGR2GRAY), (160, 90),
                            interpolation=cv2.INTER_AREA)
            gb = cv2.resize(cv2.cvtColor(b, cv2.COLOR_BGR2GRAY), (160, 90),
                            interpolation=cv2.INTER_AREA)
            return float(np.mean(cv2.absdiff(ga, gb)) / 255.0 * 100.0)
        except Exception:
            return 0.0

    def _advance_generic(self, items, frame, page="未知"):
        """通用推进器：不认识这页，也要自己走出去。

        以前的兜底是 fallback=pause（停下等人工），每冒一个新事件就断一次。
        改成：OCR 认识的安全按钮 → 视觉色块按钮 → ESC → 右上角 X → 右下角，
        每点一次都验证画面到底变没变，没变就换下一个候选。
        连续 give_up_after 次全都推不动才停（有上限，不会无限刷）。

        返回 True=继续跑；None=放弃（真的走不出去，需要人看）。
        """
        cfg = (self._tuning().get("unknown") or {}).get("advance") or {}
        max_clicks = int(cfg.get("max_clicks") or 4)
        wait = float(cfg.get("wait") or 0.8)
        diff_thr = float(cfg.get("diff_thr") or 1.2)
        give_up = int(cfg.get("give_up_after") or 6)
        base = frame.copy() if frame is not None else None

        cands = []
        for it in items:
            t = it["t"].strip()
            if len(t) <= 8 and any(w in t for w in self.ADVANCE_WORDS):
                cands.append({"cx": it["cx"], "cy": it["cy"], "w": 140, "h": 52,
                              "kind": "ocr", "text": t, "score": 9.0})
        # 色块找按钮：框架 ok.util.color.find_color_rectangles（黄色主按钮 / 蓝色次按钮）
        for b in self._color_buttons(frame, items):
            danger, why = self._danger_button(b, items)
            if danger:
                self.log_info(f"[推进] 跳过 {b['kind']}按钮@({int(b['cx'])},{int(b['cy'])})："
                              f"附近文字「{why}」像花钱，不点")
                continue
            cands.append(b)
        # 去重（同一个按钮被 OCR 和视觉各抓一次）
        uniq = []
        for c in cands:
            if any(abs(c["cx"] - u["cx"]) < 45 and abs(c["cy"] - u["cy"]) < 45 for u in uniq):
                continue
            uniq.append(c)
        uniq.sort(key=lambda c: -c.get("score", 0))

        tried = 0
        for c in uniq:
            if tried >= max_clicks:
                break
            tried += 1
            label = c.get("text") or f"{c['kind']}按钮"
            self.click(c["cx"], c["cy"])
            self.sleep(wait)
            f2 = self._frame()
            if f2 is None:
                continue
            d = self._frame_diff(base, f2)
            if d >= diff_thr:
                self.log_info(f"[推进] 点「{label}」→ 画面变化 {d:.1f}%，走出去了")
                self._advance_fails = 0
                return True
            self.log_info(f"[推进] 点「{label}」画面没变（{d:.1f}%），换下一个候选")

        # 逃生链：键盘 → 右上角 X → **右下角**（不再点屏幕中间）。
        # 玩家 2026-11-28：「未知页面改成往角落点，别每次点中心，不小心就把选项点掉了」——
        # 屏幕中心往往是三选一/选项卡/奖池卡片，点一下就替你选了；右下角基本只有
        # 继续/跳过这类推进按钮，或干脆是空白。只等一次，别把每次点击都算进 max_clicks
        escapes = [
            ("ESC", lambda: self.send_key("esc")),
            ("右上角X", lambda: self._click_close_x(frame)),
            ("右下角", lambda: self._click_corner()),
        ]
        for name, act in escapes:
            try:
                act()
            except Exception as e:
                self.log_warning(f"[推进] {name} 失败：{e}")
                continue
            self.sleep(wait)
            f2 = self._frame()
            if f2 is None:
                continue
            d = self._frame_diff(base, f2)
            if d >= diff_thr:
                self.log_info(f"[推进] 逃生链「{name}」→ 画面变化 {d:.1f}%，走出去了")
                self._advance_fails = 0
                return True

        n = getattr(self, "_advance_fails", 0) + 1
        self._advance_fails = n
        if n >= give_up:
            p = self._shot(frame, f"stuck_{n}")
            self.log_error(f"通用推进器连续 {n} 次都没能离开未知页，暂停等人工。"
                           f"文字: {[i['t'] for i in items][:10]}｜截图: {p}", notify=True)
            return None
        self.log_warning(f"[推进] 这一屏所有候选都没推动（{n}/{give_up}），下一步重试")
        return True

    def _click_corner(self):
        """未知页兜底：点右下角，绝不点屏幕中心。

        玩家 2026-11-28：未知页点中心会「不小心把选项点掉」。中心通常是三选一卡片、
        抽奖奖池、选项卡；右下角基本只有「继续 / 跳过」这类推进按钮，或者空白，
        点错了也只是少看一屏，不会替玩家做选择。
        """
        self.click_relative(0.94, 0.93)

    def _click_close_x(self, frame):
        """点右上角的关闭 X：先模板匹配，认不到就用实测比例坐标。"""
        pos = self._match_template(frame, "x_close.png")
        if pos:
            self.click_relative(pos[0], pos[1])
            return
        self.click_relative(0.929, 0.100)

    def _do_unknown(self, items, frame):
        joined = " ".join(i["t"] for i in items)
        texts = [i["t"] for i in items][:16]
        cfg = self._tuning().get("unknown") or {}

        # 0) 过场/加载帧：等它渲染完，绝不当未知页停下（也不点，避免误触）
        if self._is_loading_frame(frame, items):
            wait_s = float(cfg.get("wait_seconds") or 2.0)
            self.log_info(f"白屏加载帧（HUD 在、主体空）→ 等 {wait_s}s 让页面渲染")
            self.sleep(wait_s)
            return True

        # 0.5) 疑似过场/动画帧：多给几步宽限，只等不点（也不记未知页）。
        #      玩家 2026-11-28：「一些未知页先多等一会，其实不用点」——
        #      实测过场动画最长播 6 步（每步 2s），4 步就动手属于抢跑。
        if self._looks_transient(items, frame):
            grace = int(cfg.get("transient_rounds") or 6)
            n = getattr(self, "_transient_frames", 0) + 1
            self._transient_frames = n
            if n <= grace:
                wait_s = float(cfg.get("wait_seconds") or 2.0)
                self.log_info(f"[过场宽限] 疑似动画帧（文字 {len(items)} 段、顶栏 HUD 未出现）"
                              f"→ 等 {wait_s}s 让它自己播完（{n}/{grace}）")
                self.sleep(wait_s)
                return True
            self.log_warning(f"[过场宽限] 连续 {grace} 步仍是疑似动画帧 → 不再等待，按未知页处理")
        else:
            self._transient_frames = 0

        if any(k in joined for k in ("拼图", "碎片", "小游戏")):
            self.log_warning("未知页面但看着像小游戏，按放弃处理")
            return self._do_minigame(items, frame)
        if self._event_cards(frame, items):
            self.log_info("未知页面但是事件卡片样式，按事件处理")
            return self._do_event(items, frame)

        # 1) 先查已知浮层指纹表（命中就不算未知，走 next）
        hit = self._match_overlay(items)
        if hit:
            name, action = hit
            self.known_overlay_hits[name] = self.known_overlay_hits.get(name, 0) + 1
            if action == "pause":
                self.log_warning(f"已知浮层「{name}」按配置暂停，等你处理")
                return None
            # wait：自动消失的过场横幅（如「CD收集心愿开始」），等它自己过去，别点、
            #       也别判未知。实测 2026-11-23 15:11：过场未播完时 OCR 只读到标题，
            #       下一两秒游戏自己就进了每日页；此时点屏幕中间是多余的。
            if action == "wait":
                wait_s = float(cfg.get("wait_seconds") or 2.0)
                self.log_info(f"已知浮层「{name}」→ 等待 {wait_s}s 让过场自己过去")
                self.sleep(wait_s)
                return True
            # next：优先点页面上的「继续/下一步/确定」，实在没有再点中间
            if self._click_confirm(items, frame) or self._click_next_word(items, frame):
                self.log_info(f"已知浮层「{name}」→ 点继续推进")
                return True
            self.click_relative(0.5, 0.5)
            self.log_info(f"已知浮层「{name}」→ 点屏幕中间推进")
            return True

        # 2) 真·未知页：先试通用确认按钮
        if self._click_confirm(items, frame):
            return True

        # 2.5) 图形选项页：认不出文字内容，但画面里有 2~4 个大小相近、排得整齐的框
        #      → 按位置选（横排最右 / 竖排最上），别让通用推进器把选项点掉。
        #      玩家 2026-11-28：未知选项页每次角色/事件随机，文字不可靠，必须靠图形。
        if self._do_pick_by_boxes(frame, tag="未知页"):
            return True

        # 2.7) 静观：未知页先多等一会儿，很多页其实根本不用点。
        #      玩家 2026-11-28：「一些未知页可不可以先试一下，多等一会，其实不用点」。
        #      过场动画 / 抽奖开奖 / 奖励展示这类页面每一帧都在变，点一下就替玩家
        #      把奖励或选项点掉了。做法：跟上一帧未知页比，还在动就只等不动手，
        #      最多等 settle_rounds 步（动画播完页面会自己变）；画面静止了才推进。
        settle = int(cfg.get("settle_rounds") or 3)
        if settle > 0 and frame is not None:
            prev = getattr(self, "_unknown_prev_frame", None)
            waits = getattr(self, "_unknown_waits", 0)
            thr = float(cfg.get("settle_diff") or 5.0)
            if prev is not None and prev.shape == frame.shape:
                d = self._frame_diff(prev, frame)
                if d >= thr and waits < settle:
                    self._unknown_prev_frame = frame.copy()
                    self._unknown_waits = waits + 1
                    wait_s = float(cfg.get("wait_seconds") or 2.0)
                    self.log_info(f"[静观] 未知页画面还在变（{d:.1f}% ≥ {thr:.0f}%）→ "
                                  f"再等 {wait_s}s，先不点（{waits + 1}/{settle}）")
                    self.sleep(wait_s)
                    return True
            self._unknown_prev_frame = frame.copy()

        # 老配置「未知页面兜底」= 暂停 仍优先（兼容）；否则用新配置 fallback
        old = str(self.config.get("未知页面兜底") or "")
        fallback = ("pause" if old == "暂停"
                    else str(cfg.get("fallback") or "auto"))
        self.unknown_count += 1
        self.unknown_texts.append(texts)

        if fallback == "pause":
            p = self._shot(frame, f"unknown_{self.unknown_count}")
            self.log_error(f"没见过的页面（第 {self.unknown_count} 次）按配置暂停。"
                           f"文字: {texts}｜截图: {p}", notify=True)
            return None

        # auto：通用推进器（视觉找按钮 → 点击 → 差分验证 → 逃生链）
        # 2026-11-24 起这是默认行为：新页面不再停机，自己想办法走出去。
        if fallback not in ("center",):
            self.log_warning(f"未知页面（第 {self.unknown_count} 次）→ 通用推进器接管。"
                             f"文字: {texts[:8]}")
            return self._advance_generic(items, frame, page="未知")

        limit = int(cfg.get("max_center_clicks") or 10)
        if self.unknown_count <= limit:
            self.log_warning(f"未知页面（第 {self.unknown_count} 次），点右下角推进。"
                             f"文字: {texts[:8]}")
            self._click_corner()
            return True
        p = self._shot(frame, f"unknown_{self.unknown_count}")
        self.log_error(f"未知页面连续 {self.unknown_count} 次没有可点主按钮，暂停。"
                       f"文字: {texts}｜截图: {p}", notify=True)
        return None

    def _click_next_word(self, items, frame):
        """页面上有「继续/点击屏幕继续/下一步」这类文字就点它，没有返回 False。"""
        it = self._find(items, ["点击屏幕继续", "继续", "下一步", "确定"], exact=False)
        if it:
            self._click_item(it, "[浮层-继续]")
            return True
        return False

    # ---------- MCP 基线契约 ----------
    # ok-script 的 MCP 在每次尝试前调用 reset_to_start() + verify_start_state()，
    # 这样"每一次验证都从同一状态开始"，不会再出现"接着上一轮残局跑"的问题。

    def reset_to_start(self):
        """清掉挡住屏幕的浮层。

        本项目的状态机是**按页面流转**的（不依赖第几周第几天计数），所以任何一屏
        都能接着往下跑，不需要回到大厅重开局。这里只做幂等的事：关掉活动/公告/礼包
        这类纯遮挡浮层，其余一律不动。
        """
        cleared = 0
        for _ in range(3):
            frame = self._frame()
            if frame is None:
                break
            items = self._texts(frame)
            joined = " ".join(i["t"] for i in items)
            if not any(k in joined for k in ("活动", "公告", "礼包", "签到", "限时")):
                break
            closer = self._find(items, ["关闭", "取消"], exact=True)
            if not closer:
                break
            self._click_item(closer, "[reset-关浮层]")
            cleared += 1
            self.sleep(0.7)
        self.log_info(f"reset_to_start 完成（关闭浮层 {cleared} 个）")
        return True

    def verify_start_state(self):
        """确认「能正常看到并识别游戏画面」。

        只在真正没法继续时返回 False（游戏窗口没了 / 截图全黑 / OCR 什么都没认出来）。
        认得出页面但不是"起点"，也放行 —— 因为状态机本来就是接着当前页面往下走。
        """
        frame = self._frame()
        if frame is None:
            self.log_error("verify_start_state: 取不到画面（游戏窗口不可见？）")
            return False
        items = self._texts(frame)
        page = self._classify(items, frame)
        self.log_info(f"verify_start_state: {frame.shape[1]}x{frame.shape[0]}，"
                      f"判定页面「{page}」，文字 {len(items)} 段")
        if len(items) < 3:
            self.log_error(f"verify_start_state: 只认出 {len(items)} 段文字，画面可能全黑")
            return False
        if page == "未知":
            self.log_warning("verify_start_state: 认不出页面，但画面正常，继续（未知页有兜底）")
        return True

    # ---------- 主循环 ----------

    def run(self):
        self.notes_done = False
        self.stamina = None
        self.stamina_max = None
        self.out_focus = None
        self.out_focus_max = None
        self.weekday = None
        self.item_checked = False
        self.read_fail_stop = False    # 训练项读数失败 → 主循环停机（玩家 2026-11-26）
        self._item_interrupt = None      # 读数被经理增益/剧情/遮罩打断时的页面名
        self.trip_picked = False
        # 「出行先探笔记，笔记 > 训练」（玩家 2026-11-23）：
        #   每日页同时有「训练」和「出行」时，先进出行页看地点标签里有没有笔记。
        #   有 → 直接出行；没有 → 退回每日页走训练。
        #   用「第N周-星期X」记今天已经探过，避免同一天反复进出。
        self.trip_probe = False          # 本次进出行页是「探笔记」，不是真要出行
        self.trip_probe_done = None      # **真的进过**出行页的那天，例如 "6-7"
        # 2026-11-24 第七周周六漏探笔记的根因：旧代码在**点击之前**就写 done，
        # 点「出行」被 FLUTTERVIEW 挡住时页面还在每日页，却被记成「今天探过了」，
        # 下一帧直接走训练分支。现在 done 只在真正进入出行页时才写，
        # 这里单独记「试了几次还没进去」，最多重试 3 次。
        self.trip_probe_retry = 0        # 当天点了出行但没进页面的次数
        self.trip_probe_retry_day = None # 上面那个计数属于哪一天
        self.trip_probe_disabled = False # 兼容旧状态；现在不再置 True（退回失败只放弃当天）
        self.trip_back_tries = 0         # 本次退出出行页试了几次
        # 探笔记的「两级右上角返回」还剩几层：2=扭蛋三选一页, 1=出行页, 0=无
        self.trip_probe_back = 0
        # 商店：以前 _do_shop 写好了却**从来没被调用过**（每日页没接入口），
        # 整轮跑下来一次店都没进、精力药也没买过（2026-11-23 查 run_1100/1105 日志确认）。
        # 现在每日页在「精力 < 阈值」时进店看一眼，按天记账，一天最多进一次。
        self.shop_day = None
        self.shop_week = None          # 上次看货是第几周（只用来给「找不到商店按钮」的日志去重）
        # 点了「商店」但还没确认真的进了店：(day, 已点次数)。进店前不写 shop_day（2026-12-24 修）
        self.shop_enter_pending = None
        self.unknown_count = 0
        self.dialog_pokes = 0          # 过场/剧情帧点一下屏幕的次数（只记数，不刷 WARNING）
        self.minigame_tries = 0
        self.stock_idx = 0
        self.stock_tries = 0
        self.stock_picked = False
        self.slots_autofill = 0
        self.slots_empty = 0
        self.slots_checked_page = None   # 已经确认过「没有空槽」的那一页（只用来打一次日志）
        self.confirm_gray = 0            # 选人页「下一步」连续灰着几次了（配队没满就暂停）
        # 上一场训练在场上看到的器材数（商店买「器材暴击」要先确认器材上有人）
        self.last_equip_count = 0
        # 商店有没有精力道具卖：None=本期还没进过店 / True=有 / False=没有。
        # 「失败率全部>30 且无精力药 → 改练意识」这条规则要用它，没进店就不敢乱判。
        self.shop_has_stamina = None
        self.shop_bought = 0
        self.shop_bought_trip = 0        # 本次进店买了几件（每次进店清零）
        # 本次进店已经买过的类别。精力药/牛奶只买第一件：买完顶栏精力不一定立刻刷新，
        # 旧值会让下一轮又判成「精力见底」重复买（2026-11-28 周六 7→47 还接着买第二瓶）。
        self.shop_bought_cats = set()
        # 本次进店每个商品名试过几次。点开详情面板对不上名字时记为失败，试满 2 次就跳过 ——
        # 防止「白神的馈赠」这种 OCR 定位歪了的情况反复点同一张卡（2026-11-28 实测连点 4 次）。
        self.shop_tried_names = {}
        self.shop_frozen_names = set()   # 整轮冻结/不可购买商品（防死循环）
        self.shop_drag_off = False   # 新的一次进店：重新允许拖拽翻货架
        # 进店只扫一次货架、排一张购买名单（2026-11-29 玩家：别每买一件就重扫）。
        self.shop_scan_done = False
        self.shop_plan_queue = []
        self.shop_plan_pages = 0
        # 进店当天是星期几（1~7）：周六不囤精力药，商店页本身读不到星期X
        self.shop_weekday = None
        # 本轮主训人员（每局会换，由 _main_char_of_round 从画面上认，不写死名字）
        self.main_char_round = None
        # 已知主角名池：只用于剔除 OCR 粘连词（「百希雅」= 百目鬼 + 希雅），
        # 不作为「谁是主训」的判断依据。每轮认出新主训就补进来。
        self.known_main_chars = ["希雅", "闪堂"]
        self.route = {}
        self.in_training = False
        self.saw_training = False
        self.phase = PHASE_HALL            # 显式阶段；断点恢复时会被 _load_state 覆盖
        self.choice_idx = 0
        self.choice_nochange = 0
        self.stamina_refills = 0
        self.stamina_misses = 0

        # ---- 收工摘要统计 ----
        #   2026-11-23 16:4x：原来 stat 全局累计、跨轮不清，摘要却叫「本轮运行摘要」，
        #   早期读数失败留下的「投射×5」被每次 stop 反复打印几十次（假数据）。
        #   现在拆两份：stat=本轮，stat_total=本次运行累计；每轮开始把上一轮并入累计
        #   再清零本轮，摘要的「本轮」名副其实，累计另起一行。
        self.stat = self._new_stat()
        self.stat_total = self._new_stat()

        max_steps = int(self.config.get("最大步数") or 1500)
        wait = float(self.config.get("等待秒数") or 1.3)
        # 循环轮数：`tuning.loop.max_rounds`（工作台上的那颗「循环轮数」）
        #   「跑完一轮就停」是老的单轮开关，仍然有最高优先级 —— 它一开就是 1 轮，
        #   这样以前的行为一字不变，不会因为改了轮数把老配置搞出意外。
        loop_cfg = self._tuning().get("loop") or {}
        max_rounds = max(1, int(loop_cfg.get("max_rounds") or 1))
        if bool(self.config.get("跑完一轮就停", True)) and max_rounds > 1:
            self.log_warning(f"配置里循环 {max_rounds} 轮，但「跑完一轮就停」= true → 只跑 1 轮"
                             f"（工作台保存时会把这两项对齐）")
            max_rounds = 1
        self.rounds_done = 0
        self.max_rounds = max_rounds

        self.log_info(f"开始自动训练：最多 {max_steps} 步，共 {max_rounds} 轮")
        self._load_state()
        # 运行记录：写一个 start 事件；断点续跑时会沿用同一个 run_id（见 _runlog_start）
        self._runlog_start()

        # 角色分支：不同主训人员走不同支线（剧情选项、小游戏、事件都不一样）。
        # 结构先接好，规则后填 —— strategy.yaml 的 routes 现在还是空的。
        #   用法：routes.<角色名>.<页面或模块>.<字段>，例如 routes.希雅.stock.mode
        _routes = self._tuning().get("routes") or {}
        _char = (self._tuning().get("core_score") or {}).get("main_char")
        self.route = _routes.get(_char) or {}
        if self.route:
            self.log_info(f"已载入角色分支规则：{_char}（{len(self.route)} 项）")
        else:
            self.log_info(f"角色 {_char} 暂无分支规则，全部走默认")
        self._start_watchdog()
        try:
            return self._run_loop(max_steps, wait, max_rounds)
        except StepStopRequested:
            self._runlog_status = "步进停止"
            self.log_info("步进模式：操作者选择停止 → 本轮中止，保留断点状态（不清进度）")
            return True
        except Exception as e:
            # 异常停机也必须留痕 + 通知：以前只有日志里一行 traceback，
            # 人不在屏幕前根本不知道脚本什么时候、为什么停了。
            import traceback
            tb = traceback.format_exc()
            self._runlog_status = f"异常：{type(e).__name__}"
            self.log_error(f"脚本异常停机：{type(e).__name__}: {e}\n{tb[-800:]}", notify=True)
            raise
        finally:
            self._watchdog_stop = True
            # 正常收工和异常停机都打一份摘要（_run_loop 正常结束已打过，用标志去重）
            if not getattr(self, "_summary_printed", False):
                self._summary_printed = True
                self._print_summary()
            # 运行记录收尾：无论正常/异常都写，工作台的「运行记录」页据此显示本次结果
            self._runlog_end(getattr(self, "_runlog_status", "正常"))

    # ---------- 每轮最终得分留证（玩家 2026-11-24）----------
    # 「训练评分 / 恭喜获得」页会带一个四位数评分（录制样本里是 中锋7108），
    # 这是整轮训练唯一的总得分证据，页面一闪就过。只读不点：存图 + 存 OCR 原文，
    # 供事后人工核对（玩家明确要「只要结果」的每轮得分）。
    # 每次进页都记一条（上限 8 条/轮/页），因为数字可能在后一帧才读全。
    def _capture_score(self, items, frame, page):
        try:
            rnd = int(getattr(self, "rounds_done", 0)) + 1
            key = f"{rnd}_{page}"
            buf = getattr(self, "_score_captured", None)
            if buf is None:
                self._score_captured = buf = {}
            n = buf.get(key, 0)
            if n >= 8:
                return
            buf[key] = n + 1
            texts = [str(it.get("t") or "").strip() for it in items if it.get("t")]
            nums = []
            for t in texts:
                for m in re.findall(r"\d{4,5}", t):
                    try:
                        nums.append(int(m))
                    except Exception:
                        pass
            path = ""
            tag = "rating" if page == "训练评分" else "gain"
            try:
                os.makedirs("logs/scores", exist_ok=True)
                # 文件名带时刻，避免「重启后轮次又从 1 开始」把上一张同名图覆盖掉
                path = (f"logs/scores/round{rnd}_{tag}_"
                        f"{time.strftime('%H%M%S')}_{n + 1}.png")
                if frame is not None:
                    ok = cv2.imwrite(path, frame)
                    if not ok or not os.path.exists(path) or os.path.getsize(path) < 1024:
                        # cv2.imwrite 对非 ASCII 文件名不可靠，PIL 兜底（帧是 BGR）
                        from PIL import Image
                        Image.fromarray(np.asarray(frame)[:, :, ::-1]).save(path)
            except Exception:
                path = ""
            self.log_info(f"★ 第 {rnd} 轮「{page}」页 OCR {len(texts)} 段"
                          f"→ 四位数 {nums or '无'}（存图 {path or '失败'}）")
            # 终局目标 ③：每轮最终评分要和 9000 比一比（日志里直接给差距，事后不用自己算）
            if page == "训练评分" and nums:
                try:
                    target = int(self._goal_cfg().get("target_score") or 0)
                except Exception:
                    target = 0
                got = max(nums)
                self.final_score = got
                if target:
                    gap = got - target
                    msg = (f"本轮最终评分 {got}｜目标 {target} → "
                           + (f"达标 +{gap}" if gap >= 0 else f"差 {abs(gap)} 分"))
                    if gap >= 0:
                        self.log_info("🎯 " + msg)
                    else:
                        self.log_warning("⚠ " + msg)
                    self.stat.setdefault("scores", []).append(got)
            if nums:
                try:
                    import json
                    with open("logs/scores.jsonl", "a", encoding="utf-8") as f:
                        f.write(json.dumps({"round": rnd, "page": page, "nums": nums,
                                            "texts": texts, "png": path,
                                            "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                           ensure_ascii=False) + "\n")
                except Exception:
                    pass
        except Exception:
            pass

    # ---------- 运行记录（给工作台的「运行记录」页看）----------
    # 设计：append-only 的 jsonl，一次运行一个 run_id，事件分 start / train / end。
    #   为什么不在内存里攒一份给工作台：AutoTask 是工作台 spawn 的**独立进程**，
    #   内存不共享；只能通过文件交接。jsonl 追加写的好处是崩了也不丢已写的记录，
    #   工作台读的时候正好看到「有 start 没 end」= 还在跑 / 被强停。
    #   任何一步写失败都吞掉 —— 记录是锦上添花，绝不能因为磁盘满就把训练搞崩。

    def _runlog_path(self):
        cfg = self._tuning().get("runlog") or {}
        if cfg.get("enabled") is False:
            return None
        return str(cfg.get("path") or "logs/runs.jsonl")

    def _runlog_event(self, ev):
        p = self._runlog_path()
        if not p:
            return
        try:
            import json
            if not os.path.isabs(p):
                root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                p = os.path.join(root, p)
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            ev["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _runlog_start(self):
        # 断点续跑：run_id 已从 .state 恢复，就接着记（写一条 resume 便于对账），
        # 不新开一次运行，否则「本次运行几轮」会被拆成两次。
        if getattr(self, "run_id", None):
            self._runlog_event({"event": "resume", "run": self.run_id})
            return
        self.run_id = time.strftime("%Y%m%d_%H%M%S")
        self._runlog_first_stamina = None
        self._runlog_first_focus = None
        self._runlog_status = "正常"
        loop = self._tuning().get("loop") or {}
        self._runlog_event({"event": "start", "run": self.run_id,
                            "rounds": int(loop.get("max_rounds") or 1)})

    def _runlog_train(self, skill, score, pct, mates, equips):
        """一次选课 = 一条训练记录。得分是 _score_item 算出来的编队期望分。"""
        if not getattr(self, "run_id", None):
            return
        st, fo = self.stamina, self.out_focus
        if getattr(self, "_runlog_first_stamina", None) is None and st is not None:
            self._runlog_first_stamina = [st, self.stamina_max]
        if getattr(self, "_runlog_first_focus", None) is None and fo is not None:
            self._runlog_first_focus = [fo, self.out_focus_max]
        self._runlog_event({
            "event": "train", "run": self.run_id,
            "round": int(getattr(self, "rounds_done", 0)) + 1,
            "skill": skill, "score": round(float(score or 0), 2),
            "fail": pct, "mates": mates, "equips": len(equips or []),
            "stamina": st, "stamina_max": self.stamina_max,
            "focus": fo, "focus_max": self.out_focus_max,
        })

    def _runlog_end(self, status="正常"):
        if not getattr(self, "run_id", None):
            return
        st = getattr(self, "stat", {}) or {}
        first_st = getattr(self, "_runlog_first_stamina", None)
        first_fo = getattr(self, "_runlog_first_focus", None)
        self._runlog_event({
            "event": "end", "run": self.run_id, "status": status,
            "rounds_done": int(getattr(self, "rounds_done", 0)),
            "rounds": int(getattr(self, "max_rounds", 0)),
            "trains": int(sum((st.get("train") or {}).values())),
            "stamina_start": first_st[0] if first_st else None,
            "stamina_end": self.stamina,
            "focus_start": first_fo[0] if first_fo else None,
            "focus_end": self.out_focus,
            "drinks": int(getattr(self, "stamina_refills", 0)),
        })
        # 写完就本次运行结束，下次启动要新开 run_id
        self.run_id = None

    # ---------- 断点续跑 ----------
    # 状态机本来就是按页面流转的（任何一屏都能接着跑），所以断点只需记住
    # 「今天探没探笔记 / 进没进过店 / 这是第几轮」这类**记账**，不用记完整画面。
    RESUME_FIELDS = (
        "saw_training", "in_training", "phase", "weekday", "item_checked",
        "trip_picked", "trip_probe_done",
        "trip_probe_retry", "trip_probe_retry_day",
        "trip_back_tries", "shop_day", "shop_week", "shop_bought",
        "shop_has_stamina", "shop_weekday", "shop_bought_trip", "shop_bought_cats",
        "notes_done",
        "minigame_tries", "stock_idx",
        "stock_tries", "stock_picked", "stamina_refills", "stamina_misses",
        "last_equip_count", "rounds_done", "stat",
        "run_id", "_runlog_first_stamina", "_runlog_first_focus",
    )

    def _state_path(self):
        cfg = self._tuning().get("resume") or {}
        if cfg.get("enabled") is False:
            return None
        return str(cfg.get("path") or ".state/last_run.json")

    def _save_state(self, step, page):
        """每步写盘（原子替换）。失败不影响主流程。"""
        p = self._state_path()
        if not p:
            return
        try:
            import json
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            data = {k: getattr(self, k, None) for k in self.RESUME_FIELDS}
            data.update({"step": step, "page": page, "at": time.time()})
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, default=str)
            os.replace(tmp, p)
            self._resume_saved_at = time.time()
        except Exception:
            pass

    def _load_state(self):
        """启动时读盘恢复；没有/损坏/太旧就当新跑。"""
        p = self._state_path()
        if not p or not os.path.exists(p):
            return
        try:
            import json
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            age = time.time() - float(data.get("at") or 0)
            if age > 6 * 3600:      # 超过 6 小时的旧档不算（游戏早关了）
                self.log_info(f"断点文件太旧（{age / 3600:.1f}h），按新跑")
                return
            for k in self.RESUME_FIELDS:
                if k in data and data[k] is not None:
                    setattr(self, k, data[k])
            # 兼容旧断点（没有 phase 字段）：从 saw_training 推导，
            # 免得老档恢复后阶段留在 HALL、回大厅白丢一轮。
            if "phase" not in data or not data.get("phase"):
                if getattr(self, "saw_training", False):
                    self.phase = PHASE_TRAINING
                else:
                    self.phase = PHASE_HALL
            self.log_info(f"★ 断点恢复：从「{data.get('page')}」第 {data.get('step')} 步接上"
                          f"（阶段 {self.phase}，{age / 60:.0f} 分钟前存的）", notify=True)
        except Exception as e:
            self.log_warning(f"断点文件读取失败（{e}），按新跑")

    def _clear_state(self):
        p = self._state_path()
        if p:
            try:
                os.remove(p)
            except OSError:
                pass

    def _print_summary(self):
        """收工摘要：一轮下来到底干了啥，一张表看清（配置 summary.enabled）。"""
        cfg = self._tuning().get("summary") or {}
        if cfg.get("enabled") is False:
            return
        self._summary_printed = True
        st = getattr(self, "stat", {}) or {}
        train = st.get("train") or {}
        gamble = st.get("gamble") or []
        buys = st.get("buy") or []
        total = getattr(self, "stat_total", None) or self._new_stat()
        tt = total.get("train") or {}
        lines = [
            "━━━━━━━━ 本轮运行摘要 ━━━━━━━━",
            f"完成轮数：{self.rounds_done}/{self.max_rounds}",
            f"本轮训练 {sum(train.values())} 次：" + ("、".join(f"{k}×{v}" for k, v in train.items()) or "无"),
            f"累计训练 {sum(tt.values())} 次：" + ("、".join(f"{k}×{v}" for k, v in tt.items()) or "无"),
            f"探步行街笔记 {st.get('note_probe', 0)} 次（拿到笔记 {st.get('note', 0)} 次）"
            f"　训练项读数失败 {st.get('sample_fail', 0)} 项",
            f"商店买 {len(buys)} 件：" + ("、".join(f"{n}({p})" for _, n, p in buys[:8]) or "无"),
            f"赌一把 {len(gamble)} 次：" + ("、".join(f"{k}@{p}%" for k, p in gamble[:8]) or "无"),
        ]
        # 终局目标 ③：最终评分 vs 9000
        scores = st.get("scores") or []
        try:
            target = int(self._goal_cfg().get("target_score") or 0)
        except Exception:
            target = 0
        if scores:
            hit = sum(1 for x in scores if x >= target) if target else 0
            lines.append(f"最终评分 {scores}" + (f"｜目标 {target} → 达标 {hit}/{len(scores)} 轮" if target else ""))
        else:
            lines.append("最终评分：本轮没读到「训练评分」页（可能中途停了）")
        if self.known_overlay_hits:
            lines.append("已知浮层（累计）：" + "、".join(
                f"{k}×{v}" for k, v in self.known_overlay_hits.items()))
        lines.append(f"未知页 {len(self.unknown_texts)} 次"
                     f"　过场帧点一下 {getattr(self, 'dialog_pokes', 0)} 次")
        st = getattr(self, "_vis_stats", None) or {}
        if st:
            lines.append(f"锚点层：命中 {st.get('hit', 0)} 次、补位 {st.get('fill', 0)} 次、"
                         f"冲突改判 {st.get('conflict', 0)} 次、硬约束否决 {st.get('veto', 0)} 次"
                         f"、读数救回 {st.get('anchor_rescue', 0)} 帧")
        trans = getattr(self, "transition_warns", []) or []
        if trans:
            pairs = {}
            for a, b, _ in trans:
                pairs[f"{a}→{b}"] = pairs.get(f"{a}→{b}", 0) + 1
            lines.append("页面跳转存疑（软约束，未拦截）：" + "、".join(
                f"{k}×{v}" for k, v in pairs.items()))
        for ln in lines:
            self.log_info(ln)
        # 顺手写一份到 logs/，方便事后翻（不刷屏控制台）
        try:
            os.makedirs("logs", exist_ok=True)
            p = f"logs/summary_{time.strftime('%m%d_%H%M%S')}.txt"
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self.log_info(f"摘要已存：{p}")
        except Exception:
            pass

    def _check_transition(self, prev, page, frame=None, step=0):
        """页面级转移软约束：不可能的「上页→当前页」记警告+截图，但照常处理。

        只警告不拦，是为了先收集真实误报样本——玩家要的马尔可夫链式限制，
        得先证明转移表在真实运行里不误伤，才能收紧成硬约束。
        过场帧被判成「未知」很常见，出现「未知→任何页」「任何页→未知」都跳过。
        """
        if not prev or page in ("未知",) or prev == "未知" or prev == page:
            return False
        bad = PAGE_FORBIDDEN.get(prev) or ()
        if page not in bad:
            return False
        if not hasattr(self, "transition_warns"):
            self.transition_warns = []
        self.transition_warns.append((prev, page, step))
        shot = self._shot(frame, f"transition_{step}") if frame is not None else ""
        self.log_warning(f"页面跳转存疑：{prev} → {page}（第{step}步，只记录不拦截"
                         + (f"，截图 {shot}" if shot else "") + "）")
        return True

    def _set_phase(self, to, page="", reason=""):
        """显式阶段转换：HALL → TRAINING → SETTLING → (回大厅计一轮) → HALL。

        为什么要有这个方法（2026-11-23 玩家要求）：
          旧版靠 `page not in ("大厅","未知")` 就 `saw_training=True` —— 公告页、
          小游戏、误判页都会把「训练已开跑」点亮，回大厅就白计一轮；而且
          `saw_training`/`in_training` 两个布尔语义含糊，断点恢复后也说不清在哪。
          现在阶段有明确定义和转换日志，非法跳跃只警告不强改，便于从日志追。

        同时兼容旧字段：TRAINING/SETTLING 阶段 `saw_training=True`，
        `in_training` 只在真正点进训练时为 True（保持原有的下游判断不变）。
        """
        old = getattr(self, "phase", PHASE_HALL)
        if old == to:
            return False
        # 允许的转换；回退到 HALL 是新一轮开始或收工，都合法
        allowed = {
            PHASE_HALL: (PHASE_TRAINING,),
            PHASE_TRAINING: (PHASE_SETTLING, PHASE_HALL),
            PHASE_SETTLING: (PHASE_HALL,),
        }
        if to not in allowed.get(old, ()):
            # SETTLING→TRAINING = 没回大厅就接着练下一场（连练），是常态不是异常；
            # 下面那行「阶段 old→to」已经会打，这里不再按 WARNING 刷屏
            # （2026-11-27 一轮 7 次，把真告警挤下去了）。
            if not (old == PHASE_SETTLING and to == PHASE_TRAINING):
                self.log_warning(f"阶段跳跃 {old}→{to}（页面 {page}），按 {to} 处理：{reason}")
        self.phase = to
        self.saw_training = to in (PHASE_TRAINING, PHASE_SETTLING)
        self.log_info(f"阶段 {old}→{to}" + (f"（{page}）" if page else "")
                      + (f" {reason}" if reason else ""))
        return True

    @staticmethod
    def _new_stat():
        return {
            "train": {},        # 训练项 -> 次数
            "gamble": [],       # 每次下注 (训练项, 失败率)
            "buy": [],          # 每次购买 (类别, 名称, 价格)
            "note": 0,          # 出行拿到笔记的次数
            "note_probe": 0,    # 真点进步行街探笔记的次数（含没命中的）
            "sample_fail": 0,   # 训练项读数失败次数（0 帧有效）
            "stamina_drink": 0, # 喝精力药次数
            "scores": [],       # 每轮最终评分（训练评分页那个 8000/9000 的数）
        }

    @staticmethod
    def _merge_stat(dst, src):
        """把 src 累加进 dst（原地改 dst），用于「本轮 → 累计」。"""
        for k, v in (src.get("train") or {}).items():
            dst["train"][k] = dst["train"].get(k, 0) + v
        for k in ("gamble", "buy"):
            dst[k].extend(src.get(k) or [])
        for k in ("note", "note_probe", "sample_fail", "stamina_drink"):
            dst[k] = dst.get(k, 0) + (src.get(k) or 0)
        if src.get("scores"):
            dst.setdefault("scores", []).extend(src["scores"])

    def _rollover_stat(self):
        """一轮结束：本轮 stat 并入累计，再把本轮清零。

        摘要只在此后打印，所以「本轮运行摘要」只含这一轮真实发生的事；
        累计值单列一行，想看全局还有得看。
        """
        self._merge_stat(self.stat_total, self.stat)
        self.stat = self._new_stat()

    def _begin_round(self):
        """开始新的一轮之前，把「按天/按局」的状态清掉。

        不清会怎样：第 2 轮的第一天，`trip_probe_done` 还停在第 1 轮最后那天，
        商店 `shop_day` 也可能撞上，于是「探出行」「看货架」这些一天一次的动作
        整轮都被跳过。全局累计（买了几件、喝了几瓶）**故意不清** —— 那些是
        「每轮最多几次」的口径，跨轮累计才拦得住。
        """
        self.saw_training = False
        self.in_training = False
        self.phase = PHASE_HALL
        self.weekday = None
        self.item_checked = False
        self.read_fail_stop = False    # 训练项读数失败 → 主循环停机（玩家 2026-11-26）
        self._item_interrupt = None      # 读数被经理增益/剧情/遮罩打断时的页面名
        self.trip_picked = False
        self.trip_probe = False
        self.trip_probe_done = None
        self.trip_probe_retry = 0
        self.trip_probe_retry_day = None
        self.trip_back_tries = 0
        self.unknown_count = 0
        self.dialog_pokes = 0          # 过场/剧情帧点一下屏幕的次数（只记数，不刷 WARNING）
        self.minigame_tries = 0
        self.stock_idx = 0
        self.stock_tries = 0
        self.stock_picked = False
        self.slots_autofill = 0
        self.slots_empty = 0
        self.slots_checked_page = None
        self.confirm_gray = 0
        self.main_char_round = None
        self.unknown_texts = []          # 未知页文字按轮清；已知浮层命中数全局累计到收工摘要
        self.transition_warns = []       # 页面转移存疑按轮清，收工摘要里汇总
        self.log_info(f"—— 开始第 {self.rounds_done + 1}/{self.max_rounds} 轮 ——")

    def _run_loop(self, max_steps, wait, max_rounds):
        last_key, repeat = None, 0
        last_page = None
        same_count = 0
        blind = 0
        blank = 0

        for step in range(1, max_steps + 1):
            self._last_step_at = time.time()
            self._ensure_foreground()
            if last_page not in (None, "自动训练"):
                self._auto_train_n = 0
            if last_page != "比赛中":
                self._match_live_n = 0
            if last_page != "赛前准备":
                self._pretrain_n = 0
            _prev_page = last_page
            # 断点：每 3 秒写一次（不是每步，省 IO）；异常停机时也只丢 3 秒内的进度
            if time.time() - getattr(self, "_resume_saved_at", 0) >= 3.0:
                self._save_state(step, last_page or "起点")
            frame = self._frame()
            if frame is None:
                blind += 1
                self.log_warning(f"取不到画面（{blind}/20），2 秒后重试（窗口最小化/显示器断电？）")
                if blind >= 20:
                    self.log_error("连续 20 次取不到画面，停止。请检查游戏窗口是否可见", notify=True)
                    break
                time.sleep(2)
                continue
            blind = 0

            items = self._texts(frame)
            # OCR 一段字都没读出来 = 画面还在切（白闪 / 渲染中）。
            # 这时候按「未知页」点屏幕中间，很可能点到还没画出来的按钮，重取一帧更安全。
            if not items:
                blank += 1
                self.log_info(f"画面还没渲染出文字（{blank}/8），稍后重取")
                if blank >= 8:
                    self.log_warning("连续 8 帧读不到任何文字，按未知页继续")
                    blank = 0
                else:
                    self.sleep(0.5)
                    continue
            else:
                blank = 0
            # 先判页面，再读资源：_read_stamina 要用页面上下文 hint 区分
            # 局内精力/局外专注（上限会变，不能再只靠数字指纹）。
            # _last_page_hint 给马尔可夫硬约束用：上一步是哪页，决定这一步哪些页不可能。
            self._last_page_hint = last_page
            page = self._classify(items, frame)
            self._read_stamina(items, frame, page=page)
            self._read_gold(items, frame)          # 顶栏金币，用于买东西时留 120 给笔记
            self.weekday = self._read_week(items)[1]
            # 页面级转移软约束：明显不可能的跳转记警告+截图，照常处理不拦截
            self._check_transition(last_page, page, frame=frame, step=step)
            # 事件页没有标题字，顶栏又带着「第N周」，很容易被认成每日页。
            # 成排黄卡片是它最硬的图像特征，所以在这里纠正一次。
            # 2026-11-23 21:34：二选一事件页（精力+30/体能+30）被 7.6 判成
            # 「行程结果」也会卡死，而结果类页面原本不在白名单 → 把「行程结果」
            # 加进来。真·行程结果页（涨幅飘字 + 剧情立绘）底部没有成排黄卡片，
            # _event_cards 返回空，不会误纠正。这里是视觉兜底，与 7.6b 的文字
            # 判定互为双保险：任一帧 OCR 读残或黄色比例抖动都能被另一条接住。
            if (page in self.EVENT_CORRECT_PAGES and self._event_cards(frame, items)
                    and not self._action_btn(items, frame)):
                # 右下角有行动按钮（训练/休息/出行/比赛/迎战）= 真每日页，不按事件改判
                self.log_info(f"判定 {page} 但底部有成排黄卡片 → 按事件页处理")
                page = "剧情事件"
            if page != "未知":
                self.unknown_count = 0
            if page != "训练项页":
                self.item_checked = False
            # 离开抽奖/转盘页就复位：否则下一周的抽奖会被当成「这一轮已经开抽过」，
            # 站在台上干等，白等到上限才点右下角。
            if page not in ("抽奖", "抽奖转盘", "抽奖三选一"):
                self.wheel_spun = False
                self.wheel_waits = 0
            if page != "选店铺":
                self.shop_picked = False
                self._shop_step = "pick"
                self._shop_try = 0
            # 未知页的「静观」计数也按页复位：换了页面就该重新观察，不要带着旧帧比。
            if page != "未知":
                self._unknown_prev_frame = None
                self._unknown_waits = 0
            # 离开炒股页就把计数和「已选卡」清掉，否则下一轮进选股页会残留 True，
            # 直点「确定」白费一步（08:26 实测）。
            if page != "炒股小游戏":
                self.stock_tries = 0
                self.stock_picked = False
            if page != "选项":
                self.choice_idx = 0
            # 离开选人三连就把「自动选择补空槽」的计数清掉，下一个页面还能再补一次
            if page not in ("选择队友", "笔记选择", "器材选择"):
                self.slots_autofill = 0
                self.slots_empty = 0
                self.slots_checked_page = None
                self.confirm_gray = 0

            key = (page, len(items))
            repeat = repeat + 1 if key == last_key else 0
            last_key = key
            same_count = same_count + 1 if page == last_page else 0
            if same_count == 0:
                self._stuck_tried = False   # 换页了就重置「卡死救过没」
                self._stuck_rounds = 0      # 2026-12-19：换页也重置累计卡死轮数
            week, day = self._read_week(items)
            where = f"第{week}周 星期{day}" if week else ""
            # 步进调试：把本步上下文挂出来，click() 里的步进闸门用它展示「页面 + 可选项」
            self._step_ctx = {"step": step, "page": page, "items": items, "frame": frame}
            self.log_info(f"--- 第 {step} 步 | 页面：{page} {where} | 精力 {self.stamina}/{self.stamina_max} "
                          f"| 局外专注 {self.out_focus}/{self.out_focus_max} | 文字 {len(items)} 段")

            # 2026-11-26 删掉这里原来的预置位：
            #   `if "笔记继承" in 画面全文: notes_done = True`
            # 「笔记继承」这四个字本来就印在步行街扭蛋的选项上，只要它出现，主循环就先
            # 把「本轮已拿过笔记」置真，等轮到 _do_egg_machine 去买时又看到 notes_done
            # 而退回 —— 等于永远买不到。11-24、11-25 各出现过一次，两次都被这么放掉。
            # 是否真的拿到，只由真正买成功的那一刻决定（见 _do_egg_machine 末尾）。

            joined = " ".join(i["t"] for i in items)
            # 2026-12-19：注册球员满导致开训被拒——游戏弹「注册球员达到上限，
            # 无法开始新的训练」。这条 toast 盖在确认编队页上、一闪即逝，且会把
            # 当前帧判成任意页。所以放在所有页面处理之前，每帧检测一次，读到就
            # 明确截图+弹窗+报错停机，不再盲目点按钮空转（参照 ok-hacking 的
            # handle_register_limit —— 它排在所有 handler 最前面）。
            if self._roster_full_hint(items):
                self._stop_roster_full(frame)
                break
            # 局外体力不足弹窗：绝不点「购买」，直接取消
            if self._is_buy_popup(page, items):
                it = self._find(items, ["取消", "关闭", "稍后"])
                if it:
                    self.log_warning(f"体力不足弹窗，点「{it['t']}」不买")
                    self._click_item(it, "[拒绝购买]")
                else:
                    self.log_warning("体力不足弹窗，找不到取消按钮，点左上角关闭")
                    self.click_relative(0.02, 0.5)
                continue

            # 显式阶段推进：按页面查表，而不是「见过任何非大厅页就算开跑」。
            # 公告页/小游戏/纯浮层不在 PAGE_PHASE 里 → 不改阶段，
            # 这样在大厅弹个公告再关掉，不会被误当成训练已开跑、回大厅白计一轮。
            want_phase = PAGE_PHASE.get(page)
            if want_phase:
                self._set_phase(want_phase, page=page)

            result = True
            if page in ("专注恢复", "体力恢复"):
                self._do_focus(items, frame)
            elif page == "小游戏":
                if str(self.config.get("小游戏处理") or "放弃") == "暂停":
                    self.log_warning("进入小游戏，按配置暂停等你手动处理", notify=True)
                    self._shot(frame, f"minigame_{step}")
                    break
                result = self._do_minigame(items, frame)
            elif page == "公告页":
                result = self._do_notice(items, frame)
            elif page == "训练确认":
                result = self._do_train_confirm(items, frame)
            elif page == "炒股小游戏":
                result = self._do_stock(items, frame)
            elif page == "自动训练":
                self._do_auto_train(items, frame)
            elif page == "比赛中":
                self._do_match_live(items, frame)
            elif page == "每日页":
                self._do_daily(items, frame)
            elif page == "大厅":
                # 只有「阶段确实进过局」才计一轮；停在大厅看公告/弹窗不算。
                if getattr(self, "phase", PHASE_HALL) in (PHASE_TRAINING, PHASE_SETTLING):
                    self.rounds_done += 1
                    self._set_phase(PHASE_HALL, page=page, reason="回大厅，完成一轮")
                    if self.rounds_done >= max_rounds:
                        self.log_info(f"★ 第 {self.rounds_done} 轮训练已跑完（共 {max_rounds} 轮），"
                                      f"回到大厅 —— 收工", notify=True)
                        self._shot(frame, "done_hall")
                        break
                    self.log_info(f"第 {self.rounds_done}/{max_rounds} 轮完成，"
                                  f"游戏不关，接着开下一轮", notify=True)
                    self._shot(frame, f"round{self.rounds_done}_done")
                    self._rollover_stat()   # 本轮并入累计、清零，下一轮从干净 stat 开始
                    self._begin_round()
                # 大厅右下角按钮实际写的是「训练中」（不是「训练」），
                # 且上次异常退出时点它会先弹「训练确认 → 继续训练」。
                it = self._find(items, ["训练中", "训练"], exact=True) or self._find(items, ["训练中"])
                if it:
                    self.in_training = True
                    self._set_phase(PHASE_TRAINING, page=page, reason="点进训练入口")
                    self._click_item(it, "[进入训练]")
                else:
                    # OCR 漏读「训练」两个字也不能就这么收工：大厅入口固定在右下角
                    # （1920x1080 实测 0.764, 0.883），按比例点一下。
                    self.log_info("大厅没读到「训练」文字，按固定坐标点右下角入口")
                    self.in_training = True
                    self._set_phase(PHASE_TRAINING, page=page, reason="按固定坐标点进训练")
                    hh, ww = frame.shape[:2]
                    self.click(int(ww * 0.764), int(hh * 0.883))
                    self.sleep(1.5)
            elif page == "赛前准备":
                self._do_pretrain(items, frame)
            elif page == "行程结果":
                self._do_next("行程结果")(items, frame)
            elif page in ("抽奖", "抽奖转盘"):
                self._do_wheel(items, frame)
            elif page == "选店铺":
                self._do_shop_pick(items, frame)
            elif page == "抽奖三选一":
                self._do_lottery_pick(items, frame)
            elif page == "选项":
                self._do_choice(items, frame)
            elif page == "比赛MVP":
                self._do_mvp(items, frame)
            elif page == "结算":
                self._do_next("结算")(items, frame)
            elif page == "目标达成":
                # 2026-12-24 大更新：「当前目标 / 目标达成奖励」是带右上角 X 的弹窗，
                # 点屏幕中间完全没反应（曾原地空转 160+ 步）。有「当前目标」标题时点 X 关闭。
                joined = " ".join(i["t"] for i in items)
                if "当前目标" in joined or "目标达成奖励" in joined:
                    self.log_info("当前目标弹窗 → 点右上角 X 关闭")
                    self._click_close_x(frame)
                    self.sleep(0.5)
                else:
                    self._do_next("目标达成")(items, frame)
            elif page == "行为卡":
                self._do_action_card(items, frame)
            elif page == "训练评分":
                self._capture_score(items, frame, page)
                self._do_next("训练评分")(items, frame)
            elif page == "恭喜获得":
                self._capture_score(items, frame, page)
                self._do_gain_continue(items, frame)
            elif page == "道具详情":
                self._do_click_anywhere_close(items, frame, "道具详情")
            elif page == "获得奖励":
                self._do_click_anywhere_close(items, frame, "获得奖励")
            elif page == "训练结束":
                # 这一屏有「前往主界面 / 编队 / 记录笔记 / 下一步」四个按钮。
                # 「训练结束」四个字是标题，不是按钮（22:44 连点 15 次标题，原地空转）。
                it = (self._find(items, ["前往主界面"]) or self._find(items, ["前往"])
                      or self._find(items, ["下一步"], exact=True)
                      or self._find(items, ["记录笔记"]))
                if it:
                    self._click_item(it, "[训练结束-回主界面]")
                elif any("注册球员" in str(i.get("t") or "") for i in items):
                    # 2026-11-24 09:01 实跑：这里叠了一张「注册球员」球员卡（闪堂电 分卫
                    # 评分6181），把「前往主界面/下一步/记录笔记」全挡住，点屏幕中间没用。
                    # 实测唯一出口是面板右上角 X。09:07 手动校准：X 在图内 (1513,95)，
                    # 窗口左边框 8px / 标题栏 31px → 客户区 (1505,64) → rel (0.941,0.071)。
                    # （第一次写成 0.929,0.100 差了 26px，点了 16 步没反应，别再调低。）
                    self.log_info("[训练结束] 注册球员卡片挡住按钮 → 点右上角 X 关闭")
                    self.click_relative(0.941, 0.071)
                else:
                    self.log_warning(f"训练结束页没有可点按钮，文字: {[i['t'] for i in items][:10]}")
                    self.click_relative(0.5, 0.5)
            elif page == "笔记学习":
                it = self._find(items, ["学习"], exact=True)
                if it:
                    self._click_item(it, "[学习笔记]")
                else:
                    self._click_confirm(items, frame)
            elif page == "扭蛋选择":
                self._do_egg_select(items, frame)
            elif page == "扭蛋机":
                self._do_egg_machine(items, frame)
            elif page == "出行":
                self._do_trip(items, frame)
            elif page == "公园子页":
                self._do_trip(items, frame)
            elif page == "训练提议":
                self._do_train_offer(items, frame)
            elif page == "确认编队":
                self._do_confirm_team(items, frame)
            elif page == "前往":
                self._do_go(items, frame)
            elif page == "商店":
                self._do_shop(items, frame)
            elif page == "训练项页":
                self._do_training_core_v2(items, frame)
                if self.read_fail_stop:
                    # 读数失败 → 玩家的要求是「停下来，你找到原因，再看」，
                    # 而不是拿默认项蒙着把这一天走完。
                    self.read_fail_stop = False
                    break
            elif page == "训练计划预览":
                # 下周行程预告表（无按钮、点哪都前进）；表格里虽然写着地点名，
                # 但不是出行页，别去点格子里的字。
                self.log_info("[训练计划预览] 下周行程预告 → 点屏幕中央推进")
                self.click_relative(0.5, 0.5)
            elif page == "训练事件过场":
                # 没有选项的「训练事件」页（严冬的邀请函 / 演绎时间到）：点一下继续。
                # 以前归「选项」→ 把画面上的 +16 属性标当选项点 / 图形卡框乱点。
                self.log_info("[训练事件] 没有选项/卡片 → 过场帧，点屏幕中央推进")
                self.click_relative(0.5, 0.5)
            elif page in ("点击继续", "本周总结"):
                # 本周总结是比赛周结算的滚动动画页（球队评分数字一直在变），
                # 没有明确按钮，和「点击屏幕继续」遮罩一样点一下推进即可。
                # 以前判未知页靠点屏幕中间，评分能滚完但白占十几步且不进日志。
                it = self._find(items, ["点击屏幕继续"]) or self._find(items, ["点击继续"])
                if it:
                    self._click_item(it, "[点击屏幕继续]")
                else:
                    self.click_relative(0.5, 0.86)
            elif page == "训练结果":
                it = self._find(items, ["点击屏幕继续"])
                if it:
                    self._click_item(it, "[训练结果-继续]")
                elif not self._click_confirm(items, frame):
                    # 兜底：开训前的「额外队友 / 选择队友」页顶部也写着「额外队友」，
                    # 会被 is_attr_panel 当成属性面板的 OCR 变体词而误判成训练结果。
                    # 这页真正的出口是右下角一个黄色「下一步」，不是屏幕正中央。
                    # 先找黄色主按钮点掉它；确实没有才退回点中间，避免连点空白 15 步卡死。
                    # 实测（2026-11-27 13:39 抓图）：这类帧绝大多数是**剧情过场**
                    # （3D 立绘 + 底部字幕条 + 「达到了新境界」），点一下照样前进，
                    # 每帧打 WARNING 只会把真告警淹掉（一轮 142 条）。改成记数 + 头两次打日志。
                    self.dialog_pokes = getattr(self, "dialog_pokes", 0) + 1
                    if self.dialog_pokes <= 2:
                        self._shot(frame, "dialog_poke")
                        self.log_info(f"过场/剧情帧（没有按钮）→ 点屏幕中央继续"
                                      f"｜本轮第 {self.dialog_pokes} 次，之后只记数不再逐条打")
                    self.click_relative(0.5, 0.5)
            elif page in ("选择队友", "笔记选择", "器材选择"):
                # 先过「选满了没」这道闸门：有空白加号槽就补/停，绝不自己开训
                gate = self._slots_ready(page, items, frame)
                if gate == "pause":
                    break
                if gate == "wait":
                    result = True          # 已经点了自动选择，等下一帧再看
                    self.sleep(wait)
                    continue
                if not self._click_confirm(items, frame):
                    # 主按钮是灰的（BGR≈195,198,200）= 队伍 / 笔记 / 器材没配满。
                    # 玩家 2026-11-23 12:47：「如果有空的，你不要自己点自动选择，
                    # 而且停止并且弹出提示」→ 默认不再代为选择，直接停下弹窗。
                    # 只有配置 pick_slots.auto_fill_first: true 才保留旧行为。
                    slot_cfg = self._tuning().get("pick_slots") or {}
                    if slot_cfg.get("auto_fill_first", False):
                        auto = self._find(items, ["自动选择", "自动填充"], exact=True)
                        if auto:
                            self.log_info("主按钮是灰的（队伍没配满），先点「自动选择」再确认")
                            self._click_item(auto, "[自动选择]")
                            continue
                    self.confirm_gray += 1
                    if self.confirm_gray >= 3:
                        self.confirm_gray = 0
                        self._shot(frame, f"confirm_gray_{page}_{step}")
                        self._alert_popup(
                            "篮球少女：配队没满，已暂停",
                            f"「{page}」的「下一步」一直是灰色的，说明队伍 / 笔记 / 器材\n"
                            f"还没配满。\n\n"
                            f"脚本不会替你自动选择，已停下等你手动配好再运行。")
                        self.log_error(f"{page} 主按钮连续 3 次不是黄色（配队没满）→ "
                                       f"暂停等你手动配置", notify=True)
                        break
                    self.log_warning(f"{page} 主按钮不是黄色（配队没满），等一会儿再看 "
                                     f"（{self.confirm_gray}/3，我不会替你选）")
            elif page == "训练剧本":
                if not self._click_confirm(items, frame):
                    it = self._find(items, ["启程", "托管"])
                    if it:
                        self._click_item(it, "[强行点启程]")
                    else:
                        self.log_warning("训练剧本页找不到启程按钮")
                        self._shot(frame, f"script_{step}")
                        break
            elif page == "开始训练确认":
                self._do_next("开始训练确认")(items, frame)
            elif page == "确认编队":
                self._do_confirm_team(items, frame)
            elif page == "剧情事件":
                # 正常情况点「跳过」；连续 3 次没变化说明这页跳不过去（集训事件三选一之类），
                # 改成从中间的胶囊选项里挑一个。
                if same_count >= 3:
                    self.log_warning(f"「跳过」无效（连续 {same_count} 次同页），改选中间选项")
                    self._do_choice(items, frame)
                else:
                    self._do_story(items, frame)
            else:
                opts = self._yellow_options(frame, items)
                if opts:
                    self._do_event(items, frame, opts)
                    self.sleep(wait)
                    continue
                result = self._do_unknown(items, frame)

            if result is None:
                self._shot(frame, f"unknown_{step}")
                break

            # 注意：不能用 repeat —— 它比的是 (页面, 文字段数)，而文字段数每帧都在抖，
            # 永远累加不到阈值。改用「页面名连续没变」来判卡死。
            # 2026-11-23 15:34 实跑：每日页连点「训练」15 步页面不变，手动点一下就进——
            # 原因是窗口焦点被抢、pynput 点击被丢弃。现在 click() 每次都守前台，
            # 这里保留 4/8/12 步的强制置前作双保险（万一 _force_visible 那几帧没抢成功）。
            if same_count in (4, 8, 12):
                self.log_warning(f"页面「{page}」连续 {same_count} 步没变化，"
                                 f"强制把游戏窗口拉到前台再试（点击可能被丢弃）")
                self._force_visible()
            if same_count >= 15:
                # 2026-12-19 实跑教训：确认编队页开训按钮连点 2394 步、空转 1h13m 才停。
                # 根因有两层：
                #  1) 通用推进器推不动时返回 True（"下一步重试"），主循环就 same_count=0
                #     + continue，于是每 15 步重来一次，永远走不到下面的停机分支；
                #  2) 没有"同一页累计卡了几轮"的硬上限。
                # 现在加累计轮数 _stuck_rounds：同一页每触发一次 15 步就 +1，换页才清零；
                # 到上限（默认 3 轮 ≈ 45~90s）直接停机，不再无限重试。
                rounds = getattr(self, "_stuck_rounds", 0) + 1
                self._stuck_rounds = rounds
                hard_limit = int((self._tuning().get("unknown") or {}).get("stuck_round_limit") or 3)
                # 确认编队页特殊处理：开训按钮点了没反应。
                # 2026-12-19 查明真相：游戏弹「注册球员数量上限，无法进行新的训练」，
                # 这条 toast 半透明、一闪即逝，OCR 读不到，只能靠「点了开训仍不动」这个行为判定。
                # 第一轮：点弹窗右上角 X 退出，重新走选人（兼容偶发的配队/刷新问题）；
                # 重走后第二轮还卡在同一页 = 开训被游戏拒绝 = 注册球员已满 → 明确报错停机。
                if page == "确认编队" and rounds == 1:
                    self.log_warning("确认编队页开训按钮无响应 → 点 X 退出重走选人；"
                                     "若重走后仍卡这里，就判定是「注册球员已满」（游戏拒训）")
                    self._click_close_x(frame)
                    same_count = 0
                    self._stuck_tried = False
                    self.sleep(wait)
                    continue
                if page == "确认编队" and rounds >= 2:
                    self._stop_roster_full(frame)
                    break
                if rounds >= hard_limit:
                    self.log_error(f"页面「{page}」连续卡住 {rounds} 轮（约 {15 * rounds} 步）"
                                   f"仍无变化，停机等人工（不再无限重试）", notify=True)
                    self._shot(frame, f"stuck_{step}")
                    break
                # 中间轮：让通用推进器试一轮（OCR 按钮 → 色块 → ESC/右上X/右下角）。
                if not getattr(self, "_stuck_tried", False):
                    self._stuck_tried = True
                    self.log_warning(f"页面「{page}」连续 {same_count} 步没变化（第 {rounds} 轮）→ "
                                     f"先交给通用推进器试一次")
                    if self._advance_generic(items, frame, page) is not None:
                        # 关键：不再无条件 same_count=0 后无限重来；here 只重置步数，
                        # 但 _stuck_rounds 保留，累计到上限就停机。
                        same_count = 0
                        self.sleep(wait)
                        continue
                self.log_error(f"页面「{page}」连续 {same_count} 步没变化，停下看看", notify=True)
                self._shot(frame, f"stuck_{step}")
                break
            last_page = page
            self.sleep(wait)

        self._print_summary()
        self._clear_state()          # 正常跑完才清断点；异常停机会留着下次接上
        self.log_info("本轮结束")
        return True

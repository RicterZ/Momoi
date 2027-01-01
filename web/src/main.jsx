import { hasModelApiKey } from "./setupGuide.js";
import { Fragment, StrictMode, createContext, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./themes.css";
import "./styles.css";
import { applyAppearance, readAppearance, saveAppearance, schemes } from "./theme.js";
import "./trajectory.css";
import Chat from "./Chat.jsx";
import RequestMetrics from "./RequestMetrics.jsx";
import Loading from "./Loading.jsx";
import MemoryMetadata, { isGatedScope, MemoryTriggerTags } from "./MemoryMetadata.jsx";
import { filterMemories, groupMemories, memoryTagCounts, memoryTagLabel } from "./memoryInventory.js";
import Tools from "./Tools.jsx";
import EmotionContent from "./EmotionContent.jsx";
import TrajectoryMemories, { memoryEntries, memoryEntryKey } from "./TrajectoryMemories.jsx";
import ConfigurationSettings, { ApplyDialog, SaveBar, Icon } from "./ConfigurationSettings.jsx";

const TOKEN_KEY = "momoi-dashboard-token";
const REFLECTION_PAGE = 14;
const ConfirmContext = createContext(null);

const pages = {
  overview: ["今天也元气满满！", "MOMOI // HOME"],
  chat: ["聊天", "MOMOI // CHAT"],
  conversations: ["话题", "MOMOI // CHAT LOG"],
  reflections: ["复盘", "MOMOI // SAVE DATA"],
  memories: ["记忆", "MOMOI // MEMORY"],
  emotions: ["表情", "MOMOI // STICKERS"],
  goals: ["任务", "MOMOI // QUESTS"],
  thinking: ["执行轨迹", "MOMOI // TRAJECTORY"],
  metrics: ["请求监控", "MOMOI // METRICS"],
  tools: ["工具", "MOMOI // TOOLBOX"],
  settings: ["设置", "MOMOI // SETTINGS"],
};

const navItems = [
  ["overview", "01", "主页", "概览"],
  ["chat", "02", "聊天"],
  ["conversations", "03", "话题", "记录"],
  ["thinking", "04", "轨迹"],
  ["reflections", "05", "复盘"],
  ["memories", "06", "记忆"],
  ["emotions", "07", "表情"],
  ["goals", "08", "任务"],
  ["metrics", "09", "监控", "系统"],
  ["tools", "10", "工具"],
  ["settings", "11", "设置"],
];

const navIcons = {
  overview: <><path d="M2.5 7 8 2.5 13.5 7v6a.5.5 0 0 1-.5.5H10V10H6v3.5H3a.5.5 0 0 1-.5-.5Z" /></>,
  chat: <><path d="M2.5 4a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v6.5a1 1 0 0 1-1 1H7l-3 2.5v-2.5h-.5a1 1 0 0 1-1-1Z" /></>,
  conversations: <><path d="M3 4h10M3 8h10M3 12h6" /></>,
  thinking: <><circle cx="4" cy="4" r="1.5" /><circle cx="12" cy="12" r="1.5" /><path d="M5.5 4H10a2 2 0 0 1 0 4H6a2 2 0 0 0 0 4h4.5" /></>,
  reflections: <><path d="M2.5 8a5.5 5.5 0 1 0 1.6-3.9M2.5 2.5v3h3" /><path d="M8 5.5V8l1.8 1.2" /></>,
  memories: <><path d="M4 2.5h8a.5.5 0 0 1 .5.5v10.5L8 11l-4.5 2.5V3a.5.5 0 0 1 .5-.5Z" /></>,
  emotions: <><circle cx="8" cy="8" r="5.5" /><path d="M5.8 9.6a2.8 2.8 0 0 0 4.4 0M6 6.5h.01M10 6.5h.01" /></>,
  goals: <><rect x="2.5" y="2.5" width="11" height="11" rx="2" /><path d="m5.5 8 1.8 1.8L10.8 6.3" /></>,
  metrics: <><path d="M2.5 13.5h11M4.5 11V8M8 11V4.5M11.5 11V6.5" /></>,
  tools: <><path d="M9.8 2.7a3 3 0 0 0 3.5 3.5l-6.6 6.6a1.6 1.6 0 0 1-2.3-2.3l6.6-6.6Z" /></>,
  settings: <><circle cx="8" cy="8" r="2" /><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M3.6 12.4l1.1-1.1M11.3 4.7l1.1-1.1" /></>,
};

const thinkingStageLabels = {
  owner: "CHAT // 行为规划",
  replyer: "REPLY // 发言生成",
  phone_replyer: "CHAT // 语音电话",
  affinity_checker: "AFFINITY // 好感度审批",
  webhook: "EVENT // Webhook",
  heartbeat: "HEARTBEAT // 自主活动",
  reflection: "MEMORY // 每日复盘",
  goal: "GOAL // 执行",
  plan_step: "PLAN // 步骤执行",
  subagent: "WORKER // 后台执行",
  subagent_report: "CHAT // 处理 Worker 汇报",
  memory_maintenance: "MEMORY // 维护整理",
  memory_operation: "MEMORY // 操作",
  episode_anneal: "CHAT // 话题摘要",
  episode_relation: "CHAT // 话题关联",
  topic_selection: "CUES // 话题筛选",
  image_recognition: "VISION // 图片识别",
  episode_cue_admit: "CUES // 线索准入",
  episode_consolidate: "CHAT // 话题归并",
  reply_followup: "CHAT // 回复跟进",
  current_state_maintenance: "MEMORY // 当前状态",
};

function thinkingStageLabel(stage) {
  const key = String(stage || "").trim();
  if (!key) return "未标记";
  return thinkingStageLabels[key] || key;
}

const activationLabels = {
  always: "长期",
  recall: "召回",
  scoped: "领域",
};

const goalStatuses = [
  ["active", "进行中"],
  ["waiting", "等待中"],
  ["blocked", "受阻"],
];

function readToken() {
  return localStorage.getItem(TOKEN_KEY) || "";
}

function writeToken(token) {
  localStorage.setItem(TOKEN_KEY, token);
}

function clearToken() {
  localStorage.removeItem(TOKEN_KEY);
}

async function api(path, { signal, method = "GET", body, token, formData, responseType, headers: extraHeaders } = {}) {
  const headers = { Accept: "application/json", ...extraHeaders };
  if (token) headers.Authorization = `Bearer ${token}`;
  let payload = body;
  if (formData) {
    payload = formData;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const response = await fetch(path, {
    method,
    headers,
    body: payload,
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || `${response.status} ${response.statusText}`);
  }
  if (response.status === 204) return null;
  if (responseType === "text") return response.text();
  const contentType = response.headers.get("content-type") || "";
  if (!contentType.includes("application/json")) return null;
  return response.json();
}

async function login(secret) {
  const data = await api("/api/auth/token", {
    method: "POST",
    body: { token: secret },
  });
  const token = String(data?.token || "").trim();
  if (!token) throw new Error("missing token");
  return token;
}

function formatDate(value, dateOnly = false) {
  if (value === null || value === undefined || value === "") return "—";
  const date =
    typeof value === "number"
      ? new Date(value * 1000)
      : new Date(String(value).replace(" ", "T"));
  if (Number.isNaN(date.valueOf())) return String(value);
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: document.documentElement.dataset.timezone || "UTC",
    year: "numeric",
    month: "short",
    day: "numeric",
    ...(dateOnly
      ? {}
      : { hour: "2-digit", minute: "2-digit", second: "2-digit" }),
  }).format(date);
}

function activityMetaItems(activity, heartbeat) {
  const items = [{ label: "始于", value: formatDate(activity?.since) }];
  if (heartbeat?.running) {
    items.push({
      label: heartbeat.kind === "reply" ? "回复复查" : "心跳",
      value: "进行中",
    });
    return items;
  }
  if (heartbeat?.next_at) {
    items.push({
      label: "下次心跳",
      value: formatDate(heartbeat.next_at),
    });
  }
  if (items.length === 1) {
    items.push({ label: "下次心跳", value: "未排程" });
  }
  return items;
}

function StampMeta({ items }) {
  return (
    <p className="stamp-meta">
      {items.map((item) => (
        <span className="stamp-meta-item" key={item.label}>
          <span className="stamp-meta-label">{item.label}</span>
          <span className="stamp-meta-value">{item.value}</span>
        </span>
      ))}
    </p>
  );
}

function pixelCells(grid) {
  return grid.flatMap((row, y) =>
    [...row].flatMap((cell, x) => (cell === "." ? [] : [{ x, y, cell }])),
  );
}

function PixelSprite({ grid, className }) {
  return (
    <svg
      className={className}
      viewBox={`0 0 ${grid[0].length} ${grid.length}`}
      shapeRendering="crispEdges"
      aria-hidden="true"
    >
      {pixelCells(grid).map(({ x, y, cell }) => (
        <rect
          key={`${x}-${y}`}
          x={x}
          y={y}
          width="1"
          height="1"
          className={
            cell === "#" ? "is-ink" : cell === "*" ? "is-shine" : "is-fill"
          }
        />
      ))}
    </svg>
  );
}

const LED_PIXELS = [
  ".###.",
  "#+*+#",
  "#+++#",
  "#+++#",
  ".###.",
];

function PixelMeter({ value, cells = 8 }) {
  const filled = Math.round(Math.max(0, Math.min(1, Number(value) || 0)) * cells);
  return (
    <span className="pixel-meter" aria-hidden="true">
      {Array.from({ length: cells }, (_, index) => (
        <i key={index} className={index < filled ? "is-on" : undefined} />
      ))}
    </span>
  );
}

function formatTokens(value) {
  const n = Number(value) || 0;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function formatYuan(value) {
  const n = Number(value) || 0;
  if (n === 0) return "¥0.00";
  if (Math.abs(n) < 0.01) return `¥${n.toFixed(4)}`;
  return `¥${n.toFixed(2)}`;
}

function formatRate(value) {
  return `${Number(value || 0).toFixed(1)}%`;
}

function useNarrowScreen() {
  const [narrow, setNarrow] = useState(() =>
    typeof window !== "undefined" && window.matchMedia("(max-width: 760px)").matches,
  );
  useEffect(() => {
    const media = window.matchMedia("(max-width: 760px)");
    const sync = () => setNarrow(media.matches);
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, []);
  return narrow;
}

function memoryKindLabel(kind) {
  return (
    {
      profile: "主人档案",
      preference: "主人偏好",
      relationship: "关系与约定",
      third_party: "其他人物",
      practice: "方法与工具",
      world_knowledge: "外部世界",
      self_insight: "自我洞见",
      cross_event_state: "跨事件状态",
    }[kind] || "记忆"
  );
}

function useHashRoute() {
  const read = () => {
    const raw = window.location.hash.slice(1);
    const [page, ...rest] = raw.split("/");
    return {
      view: pages[page] ? page : "overview",
      param: rest.length ? decodeURIComponent(rest.join("/")) : "",
    };
  };
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const onChange = () => setRoute(read());
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}

function Empty({ text = "Momoi 开始运行后，内容会出现在这里。" }) {
  return (
    <div className="empty">
      <span>—</span>
      <h2>这里还没有记录</h2>
      <p>{text}</p>
    </div>
  );
}

function ErrorState({ error }) {
  return (
    <div className="error">
      <strong>数据暂时无法读取</strong>
      <p>{error.message}</p>
    </div>
  );
}

function useConfirm() {
  const confirm = useContext(ConfirmContext);
  if (!confirm) throw new Error("ConfirmProvider missing");
  return confirm;
}

function ConfirmProvider({ children }) {
  const [request, setRequest] = useState(null);
  const resolver = useRef(null);

  function confirm({
    title = "确认操作",
    message = "",
    confirmLabel = "确定",
    cancelLabel = "取消",
  } = {}) {
    return new Promise((resolve) => {
      resolver.current = resolve;
      setRequest({ title, message, confirmLabel, cancelLabel });
    });
  }

  function settle(value) {
    const resolve = resolver.current;
    resolver.current = null;
    setRequest(null);
    resolve?.(value);
  }

  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      {request && (
        <div
          className="confirm-gate"
          role="dialog"
          aria-modal="true"
          aria-labelledby="confirm-title"
        >
          <div className="confirm-card">
            <p className="eyebrow">MOMOI // CONFIRM</p>
            <h2 id="confirm-title">{request.title}</h2>
            {request.message && <p className="confirm-copy">{request.message}</p>}
            <div className="confirm-actions">
              <button
                className="quiet-button"
                type="button"
                onClick={() => settle(false)}
              >
                {request.cancelLabel}
              </button>
              <button
                className="quiet-button pink"
                type="button"
                autoFocus
                onClick={() => settle(true)}
              >
                {request.confirmLabel}
              </button>
            </div>
          </div>
        </div>
      )}
    </ConfirmContext.Provider>
  );
}

function DataView({ path, refreshKey, token, children }) {
  const [state, setState] = useState({ loading: true });
  useEffect(() => {
    if (!token) {
      setState({ error: new Error("unauthorized") });
      return undefined;
    }
    const controller = new AbortController();
    setState({ loading: true });
    api(path, { signal: controller.signal, token })
      .then((data) => setState({ data }))
      .catch((error) => {
        if (error.name !== "AbortError") setState({ error });
      });
    return () => controller.abort();
  }, [path, refreshKey, token]);
  if (state.loading) return <Loading />;
  if (state.error) return <ErrorState error={state.error} />;
  return children(state.data);
}

function Overview({ refreshKey, token, routeParam }) {
  return (
    <DataView path="/api/overview" refreshKey={refreshKey} token={token}>
      {(data) => <OverviewBody data={data} token={token} routeParam={routeParam} />}
    </DataView>
  );
}

function BudgetMeter({ budget }) {
  const ratio = budget.available && budget.amount > 0 ? budget.spent / budget.amount : 0;
  const period = budget.period === "daily" ? "日" : "月";
  return <>
    <strong>{budget.available ? formatYuan(budget.spent) : "—"}<small> / {formatYuan(budget.amount)}</small></strong>
    <a className={`usage-budget-meter${budget.blocked ? " is-paused" : ""}`} href="#settings/budget" title={budget.reason || `${period}预算 · 点击调整`}>
      <span className="usage-budget-track" role="progressbar" aria-label={`${period}预算已用`} aria-valuemin={0} aria-valuemax={budget.amount} aria-valuenow={Math.min(budget.spent, budget.amount)} aria-valuetext={budget.available ? `${formatYuan(budget.spent)} / ${formatYuan(budget.amount)}` : "费用估算不可用"}><span className="usage-budget-fill" style={{ width: `${Math.min(100, Math.max(0, ratio * 100))}%` }} aria-hidden="true" /></span>
    </a>
  </>;
}

function OverviewBody({ data, token, routeParam }) {
  const narrow = useNarrowScreen();
  const usage = data.usage || {};
  const groups = [
    {
      kind: "archive",
      label: "Life archive",
      title: "生活档案",
      tone: "pink",
      items: [
        ["聊天主题", data.counts.conversations, "#conversations"],
        ["消息", data.counts.messages, "#conversations"],
        ["记忆", data.counts.memories, "#memories"],
        ["每日复盘", data.counts.reflections ?? 0, "#reflections"],
      ],
    },
    {
      kind: "agenda",
      label: "Agenda",
      title: "待办事项",
      tone: "blue",
      items: [["进行中 Goals", data.counts.goals, "#goals"]],
    },
    {
      kind: "stickers",
      label: "Expression",
      title: "表情包",
      tone: "blue",
      items: [["可用素材", data.counts.emotions, "#emotions"]],
    },
  ];
  return (
    <div className="overview-layout">
      <OverviewSection
        region="usage" label="Usage" workbenchLabel="调用与成本"
        note="账户余额与调用统计"
      >
        <UsageChart
          token={token}
          selectedDate={/^\d{4}-\d{2}-\d{2}$/.test(routeParam || "") ? routeParam : ""}
          timezone={usage.timezone}
          rows={usage.daily}
          today={usage.today}
          balance={data.balance}
          budget={data.budget}
          costAvailable={usage.cost_available === true}
          days={narrow ? 7 : 30}
        />
      </OverviewSection>
      <OverviewSection region="now" label="Now" workbenchLabel="当前运行" note="当前状态与活动">
        <CurrentStatePanel state={data.current_state} token={token} />
        <div className="overview-grid">
          <article className="panel">
            <span className="panel-label default-heading">Momoi activity</span><span className="workbench-heading workbench-status-label">活动与心跳</span>
            <h2 className="state-name">{data.activity.name}</h2>
            <p className="state-detail">
              {data.activity.result || "Momoi 正在按自己的节奏生活。"}
            </p>
            <StampMeta items={activityMetaItems(data.activity, data.heartbeat)} />
          </article>
          {data.affinity?.enabled && <article className="panel">
            <span className="panel-label default-heading">Affinity</span><span className="workbench-heading workbench-status-label">好感度</span>
            <div className="affinity-meter">
              <div className="affinity-meter-label"><span>好感度</span><span>{data.affinity.value}<small> / 100</small></span></div>
              <div className="affinity-meter-track" role="progressbar" aria-label="好感度" aria-valuemin={0} aria-valuemax={100} aria-valuenow={data.affinity.value}><span style={{width: `${data.affinity.value}%`}} /></div>
            </div>
          </article>}
        </div>
      </OverviewSection>
      <OverviewSection region="records" label="Records" workbenchLabel="记录与任务" note="生活记录与待办概览">
        <div className="overview-groups">
          {groups.map((group) => (
            <article
              className={`overview-group ${group.tone} ${group.kind}`}
              key={group.title}
            >
              <div className="overview-group-head">
                <span className="panel-label">{group.label}</span>
              </div>
              <h2>{group.title}</h2>
              <div className="overview-stats">
                {group.items.map(([label, value, href]) => (
                  <a href={href} key={label}>
                    <strong>{value}</strong>
                    <span>{label}</span>
                    <i aria-hidden="true">↗</i>
                  </a>
                ))}
              </div>
            </article>
          ))}
        </div>
      </OverviewSection>
    </div>
  );
}

function OverviewSection({ region, label, workbenchLabel, note, children }) {
  return (
    <section className="overview-section" data-region={region}>
      <div className="overview-section-head">
        <span className="panel-label">{label}</span>
        <h2 className="workbench-heading">{workbenchLabel}</h2>
        <p>{note}</p>
      </div>
      {children}
    </section>
  );
}

function CurrentStatePanel({ state, token }) {
  const [current, setCurrent] = useState(state);
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => { setCurrent(state); }, [state]);
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setInterval(() => {
      setNow(Date.now() / 1000);
      api("/api/current-state", { token, signal: controller.signal })
        .then(setCurrent)
        .catch(() => {});
    }, 15000);
    return () => { window.clearInterval(timer); controller.abort(); };
  }, [token]);
  const slots = (current?.slots || []).filter(slot => slot.expires_at > now);
  return (
    <article className="panel current-state-panel" aria-label="Current state">
      <div className="current-state-heading">
        <span className="panel-label default-heading">Current state</span><span className="workbench-heading workbench-status-label">状态记录</span>
        <span className="current-state-count">{slots.length} 条状态</span>
      </div>
      {slots.length ? (
        <ul className="current-state-list">
          {slots.map(slot => {
            const minutes = Math.max(1, Math.ceil((slot.expires_at - now) / 60));
            const remaining = minutes >= 60
              ? `${Math.floor(minutes / 60)} 小时${minutes % 60 ? ` ${minutes % 60} 分钟` : ""}`
              : `${minutes} 分钟`;
            return (
              <li className="current-state-row" key={slot.id}>
                <span className="current-state-dot" aria-hidden="true" />
                <div className="current-state-content">
                  <span className="panel-label">{slot.subject}</span>
                  <p>{slot.value}</p>
                  <span className="current-state-recorded">记录于 {formatDate(slot.created_at)}</span>
                </div>
                <time className="current-state-expiry" dateTime={new Date(slot.expires_at * 1000).toISOString()} title={`有效至 ${formatDate(slot.expires_at)}`}>
                  <span>剩余有效时间</span>
                  <strong>{remaining}</strong>
                </time>
              </li>
            );
          })}
        </ul>
      ) : <p className="current-state-empty">暂无有效的当前状态</p>}
    </article>
  );
}

function shortDate(value) {
  const [, month, day] = String(value).split("-");
  if (!month || !day) return value;
  return `${Number(month)}/${Number(day)}`;
}

function linePath(points) {
  if (!points.length) return "";
  return points
    .map((point, index) => `${index === 0 ? "M" : "L"}${point.x.toFixed(1)} ${point.y.toFixed(1)}`)
    .join(" ");
}

function UsageChart({ rows, today, balance, budget, costAvailable, days = 30, token, selectedDate, timezone }) {
  const [hover, setHover] = useState(null);
  const [detail, setDetail] = useState({});
  const [retry, setRetry] = useState(0);
  const gesture = useRef(null);
  const suppressClick = useRef(false);
  const hourly = Boolean(selectedDate);
  const hourData = detail.date === selectedDate ? detail.data : null;
  const loading = hourly && (!detail.date || detail.date !== selectedDate || detail.loading);
  const error = hourly && detail.date === selectedDate && detail.error;
  useEffect(() => {
    setHover(null);
    if (!selectedDate) return undefined;
    const controller = new AbortController();
    setDetail({ date: selectedDate, loading: true });
    api(`/api/usage?date=${encodeURIComponent(selectedDate)}`, { token, signal: controller.signal })
      .then((data) => setDetail({ date: selectedDate, data }))
      .catch((error) => {
        if (error.name !== "AbortError") setDetail({ date: selectedDate, error });
      });
    return () => controller.abort();
  }, [selectedDate, token, retry]);
  useEffect(() => () => clearTimeout(gesture.current?.timer), []);
  function returnToDays() {
    setHover(null);
    window.location.hash = "overview";
  }
  function openDay(date) {
    setHover(null);
    window.location.hash = `overview/${date}`;
  }
  function cancelGesture() {
    clearTimeout(gesture.current?.timer);
    gesture.current = null;
  }
  function startGesture(event) {
    suppressClick.current = false;
    if (!hourly || event.pointerType === "mouse") return;
    cancelGesture();
    const rect = event.currentTarget.getBoundingClientRect();
    const index = Math.max(0, Math.min(23, Math.floor(
      ((event.clientX - rect.left) / rect.width * width - pad.left) / innerW * 24,
    )));
    gesture.current = {
      x: event.clientX, y: event.clientY,
      timer: setTimeout(() => {
        suppressClick.current = true;
        setHover(index);
      }, 450),
    };
  }
  function moveGesture(event) {
    const start = gesture.current;
    if (start && Math.hypot(event.clientX - start.x, event.clientY - start.y) > 10) {
      suppressClick.current = true;
      cancelGesture();
    }
  }
  const compact = days <= 7;
  const daily = (rows || []).slice(-days);
  const series = hourly
    ? hourData?.hourly || Array.from({ length: 24 }, (_, hour) => ({ hour }))
    : daily;
  const todayStats = hourly ? hourData?.totals || {} : today || daily.at(-1) || {};
  const hasStats = !hourly || Boolean(hourData);
  const showCost = hourly ? hourData?.cost_available ?? costAvailable : costAvailable;
  const label = hourly ? `${selectedDate} · 24 小时` : `近 ${days} 日`;
  const rowLabel = (row) => hourly
    ? `${selectedDate} ${String(row.hour).padStart(2, "0")}:00–${String(row.hour + 1).padStart(2, "0")}:00`
    : row.date;
  const width = compact ? 390 : 720;
  const height = compact ? 220 : 176;
  const pad = compact
    ? { top: 14, right: 14, bottom: 36, left: 14 }
    : { top: 16, right: 18, bottom: 30, left: 18 };
  const innerW = width - pad.left - pad.right;
  const innerH = height - pad.top - pad.bottom;
  const costs = series.map((row) => Number(row.estimated_cost) || 0);
  const requests = series.map((row) => Number(row.requests) || 0);
  const maxCost = Math.max(...costs, 0);
  const maxReq = Math.max(...requests, 0);
  const count = Math.max(series.length, 1);
  const xAt = (index) =>
    pad.left + ((index + 0.5) / count) * innerW;
  const yAt = (value, max, ratio) =>
    pad.top + innerH - (max ? (value / max) * innerH * ratio : 0);
  const costPoints = series.map((row, index) => ({
    x: xAt(index),
    y: yAt(Number(row.estimated_cost) || 0, maxCost, 0.92),
    cost: Number(row.estimated_cost) || 0,
  }));
  const ticks = series
    .map((row, index) => ({ row, index }))
    .filter(({ index }) => {
      if (count <= 8) return true;
      const step = Math.ceil((count - 1) / 6);
      return index === 0 || index === count - 1 || index % step === 0;
    });
  const active = hover == null || loading || error ? null : series[hover];

  return (
    <section className={`usage-chart-card${compact ? " is-compact" : ""}`}>
      <div className="usage-chart-head">
        <div className="usage-chart-caption" aria-live="polite">
          <strong>{label}</strong>
          <span>{hourly ? `点击图表返回近 ${days} 日${compact ? " · 长按查看详情" : ""}` : "点击某一天查看小时分布"}</span>
        </div>
        <div className="usage-legend">
          {showCost && (
            <span className="usage-legend-item pink">估算金额</span>
          )}
          <span className="usage-legend-item blue bar">请求次数</span>
        </div>
      </div>
      <div className={`usage-home-stats${balance?.source === "unsupported" ? " no-balance" : ""}`}>
        {balance?.source !== "unsupported" && <div>
          <span>账户余额</span>
          <strong>{balance?.source === "live" ? formatYuan(balance.total_balance) : "-"}</strong>
        </div>}
        <div>
          <span>{hourly ? "当日请求" : "今日请求"}</span>
          <strong>{hasStats ? todayStats.requests ?? 0 : "—"}</strong>
        </div>
        <div>
          <span>{hourly ? "当日缓存命中" : "今日缓存命中"}</span>
          <strong>{hasStats ? formatRate(todayStats.cache_hit_rate) : "—"}</strong>
          <PixelMeter value={(Number(todayStats.cache_hit_rate) || 0) / 100} />
        </div>
        <div>
          <span>{budget?.enabled ? (budget.period === "monthly" ? "当月估算金额" : "今日估算金额") : hourly ? "当日估算金额" : "今日估算金额"}</span>
          {budget?.enabled ? <BudgetMeter budget={budget} /> : <strong>{hasStats && showCost ? formatYuan(todayStats.estimated_cost) : "-"}</strong>}
        </div>
      </div>
      <div className="usage-chart-status" aria-live="polite">
        {loading ? "正在加载小时分布…" : error ? <>
          加载失败 · <button type="button" onClick={() => setRetry((value) => value + 1)}>重试</button>
        </> : null}
      </div>
      <div className={`usage-chart-frame${hourly ? " is-hourly" : ""}`}>
        <svg
          viewBox={`0 0 ${width} ${height}`}
          role={hourly ? "button" : "group"}
          tabIndex={hourly ? 0 : undefined}
          aria-label={hourly ? `${label}用量图，点击返回近 ${days} 日` : `${label}用量图，选择日期查看小时分布`}
          onPointerDown={startGesture}
          onPointerMove={moveGesture}
          onPointerUp={cancelGesture}
          onPointerCancel={() => { suppressClick.current = true; cancelGesture(); }}
          onContextMenu={(event) => { if (hourly) event.preventDefault(); }}
          onClick={() => {
            if (hourly && !suppressClick.current) returnToDays();
            suppressClick.current = false;
          }}
          onKeyDown={(event) => {
            if (hourly && ["Enter", " ", "Escape"].includes(event.key)) {
              event.preventDefault();
              returnToDays();
            }
          }}
          onMouseLeave={() => {
            if (!compact) setHover(null);
          }}
        >
          {[0.25, 0.5, 0.75, 1].map((step) => (
            <line
              key={step}
              className="usage-gridline"
              x1={pad.left}
              x2={width - pad.right}
              y1={pad.top + innerH * (1 - step)}
              y2={pad.top + innerH * (1 - step)}
            />
          ))}
          {series.map((row, index) => {
            const req = Number(row.requests) || 0;
            if (!req || !maxReq) return null;
            const slot = innerW / count;
            const barW = Math.round(
              compact
                ? Math.min(28, Math.max(slot * 0.62, 3))
                : Math.min(14, Math.max(slot * 0.55, 3)),
            );
            const barH = Math.max(
              2,
              Math.round((req / maxReq) * innerH * (compact ? 0.62 : 0.58)),
            );
            return (
              <rect
                key={`bar-${row.date ?? row.hour}`}
                className="usage-req-bar"
                x={Math.round(xAt(index) - barW / 2)}
                y={Math.round(pad.top + innerH - barH)}
                width={barW}
                height={barH}
                shapeRendering="crispEdges"
              />
            );
          })}
          {showCost && (
            <path className="usage-line pink" d={linePath(costPoints)} />
          )}
          {series.map((row, index) => (
            <g key={row.date ?? row.hour}>
              {showCost && costPoints[index].cost > 0 && (
                <circle
                  className="usage-dot pink"
                  cx={costPoints[index].x}
                  cy={costPoints[index].y}
                  r={hover === index ? (compact ? 7 : 5.5) : compact ? 5.2 : 3.6}
                />
              )}
              <rect
                className="usage-hit"
                role={hourly ? undefined : "button"}
                tabIndex={hourly ? undefined : 0}
                aria-label={hourly ? undefined : `${row.date}，${row.requests || 0} 次请求，查看小时分布`}
                onClick={hourly ? undefined : (event) => { event.stopPropagation(); openDay(row.date); }}
                onKeyDown={hourly ? undefined : (event) => {
                  if (["Enter", " "].includes(event.key)) {
                    event.preventDefault();
                    openDay(row.date);
                  }
                }}
                onFocus={() => setHover(index)}
                x={xAt(index) - innerW / count / 2}
                y={pad.top}
                width={innerW / count}
                height={innerH}
                onMouseEnter={() => setHover(index)}
                onPointerDown={(event) => { if (event.pointerType === "mouse" || !hourly) setHover(index); }}
              />
            </g>
          ))}
          {ticks.map(({ row, index }) => (
            <text
              key={row.date ?? row.hour}
              className="usage-tick"
              x={xAt(index)}
              y={height - (compact ? 14 : 10)}
              textAnchor="middle"
            >
              {hourly ? `${String(row.hour).padStart(2, "0")}:00` : shortDate(row.date)}
            </text>
          ))}
        </svg>
        {active && (
          <div className="usage-tooltip">
            <span className="panel-label">{rowLabel(active)}</span>
            <strong>{showCost ? formatYuan(active.estimated_cost) : "-"}</strong>
            <p>
              {active.requests} 次 · 输入 {formatTokens(active.input_tokens)} · 输出{" "}
              {formatTokens(active.output_tokens)}
            </p>
            <p>缓存 {formatRate(active.cache_hit_rate)}</p>
          </div>
        )}
      </div>
      <p className="usage-timezone">{hourData?.timezone || timezone}</p>
    </section>
  );
}

function Conversations({ refreshKey, token, routeParam }) {
  const [selected, setSelected] = useState(routeParam || null);
  const [detail, setDetail] = useState({ loading: false });
  useEffect(() => {
    setSelected(routeParam || null);
  }, [routeParam]);
  function select(record) {
    setSelected(record);
    window.location.hash = record
      ? `conversations/${record}`
      : "conversations";
  }
  return (
    <DataView path="/api/conversations?limit=100" refreshKey={refreshKey} token={token}>
      {(data) => {
        const items = data.items || [];
        const activeRecord =
          selected ||
          (items[0]
            ? `${items[0].record_type}/${encodeURIComponent(items[0].id)}`
            : "");
        if (!activeRecord) return <Empty />;
        return (
          <ConversationLayout
            items={items}
            activeRecord={activeRecord}
            detail={detail}
            token={token}
            onSelect={select}
            setDetail={setDetail}
          />
        );
      }}
    </DataView>
  );
}

function ConversationLayout({
  items,
  activeRecord,
  detail,
  token,
  onSelect,
  setDetail,
}) {
  useEffect(() => {
    if (!token) {
      setDetail({ error: new Error("unauthorized") });
      return undefined;
    }
    const controller = new AbortController();
    setDetail({ loading: true });
    api(`/api/conversations/${activeRecord}?token_budget=100000`, {
      signal: controller.signal,
      token,
    })
      .then((data) => setDetail({ data }))
      .catch((error) => {
        if (error.name !== "AbortError") setDetail({ error });
      });
    return () => controller.abort();
  }, [activeRecord, setDetail, token]);

  const visibleItems =
    detail.data &&
    `${detail.data.record_type}/${encodeURIComponent(detail.data.id)}` ===
      activeRecord &&
    !items.some(
      (item) =>
        `${item.record_type}/${encodeURIComponent(item.id)}` === activeRecord,
    )
      ? [detail.data, ...items]
      : items;

  return (
    <section className="record-layout">
      <div className="record-list" aria-label="聊天主题">
        {visibleItems.map((item) => {
          const record = `${item.record_type}/${encodeURIComponent(item.id)}`;
          return (
            <button
              className={`record-item ${record === activeRecord ? "active" : ""}`}
              type="button"
              key={`${item.record_type}:${item.id}`}
              onClick={() => onSelect(record)}
            >
              <h3 className="topic-list-title" title={item.title}>{item.title}</h3>
              <p>
                {item.narrative_summary ||
                  item.summary ||
                  item.triggers?.join(" · ") ||
                  "暂无摘要"}
              </p>
              <time>{formatDate(item.updated_at)}</time>
            </button>
          );
        })}
      </div>
      <div className="conversation">
        {detail.loading && <Loading>正在读取聊天…</Loading>}
        {detail.error && <ErrorState error={detail.error} />}
        {detail.data && (
          <ConversationDetail key={activeRecord} item={detail.data} token={token} />
        )}
      </div>
    </section>
  );
}

function messageTime(value) {
  if (value === null || value === undefined || value === "") return 0;
  if (typeof value === "number") return value < 1e12 ? value * 1000 : value;
  const parsed = new Date(String(value).replace(" ", "T")).valueOf();
  return Number.isNaN(parsed) ? 0 : parsed;
}

function compareMessages(left, right, newestFirst) {
  const delta = messageTime(left.created_at) - messageTime(right.created_at);
  if (delta !== 0) return newestFirst ? -delta : delta;
  const idDelta = Number(left.id || 0) - Number(right.id || 0);
  if (Number.isFinite(idDelta) && idDelta !== 0) return newestFirst ? -idDelta : idDelta;
  const ordinalDelta = Number(left.ordinal || 0) - Number(right.ordinal || 0);
  return newestFirst ? -ordinalDelta : ordinalDelta;
}

function SortArrow({ down }) {
  return (
    <svg
      className="sort-toggle-icon"
      viewBox="0 0 16 16"
      width="16"
      height="16"
      aria-hidden="true"
      focusable="false"
    >
      <path
        d={
          down
            ? "M3.2 6.2 L8 11 l4.8-4.8"
            : "M3.2 9.8 L8 5 l4.8 4.8"
        }
        fill="none"
        stroke="currentColor"
        strokeWidth="2.2"
        strokeLinecap="square"
        strokeLinejoin="miter"
      />
    </svg>
  );
}

function EpisodeTriggers({ item, token }) {
  const [triggers, setTriggers] = useState(item.triggers || []);
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState((item.triggers || []).join("\n"));
  const [status, setStatus] = useState("");
  const [saving, setSaving] = useState(false);
  async function save() {
    setSaving(true);
    setStatus("");
    try {
      const result = await api(`/api/conversations/episode/${encodeURIComponent(item.id)}/triggers`, {
        method: "PATCH", token,
        body: { triggers: value.split("\n").map((word) => word.trim()).filter(Boolean) },
      });
      setValue(result.triggers.join("\n"));
      setTriggers(result.triggers);
      setEditing(false);
    } catch (error) {
      setStatus(error.message);
    } finally {
      setSaving(false);
    }
  }
  return (
    <div className="episode-triggers">
      <div className="episode-triggers-row">
        <span className="panel-label">触发词</span>
        {triggers.length ? <div className="tags">{triggers.map((word) => (
          <span className="tag" key={word}>{word}</span>
        ))}</div> : <span className="secondary">未设置</span>}
        {!editing && <button type="button" className="quiet-button" onClick={() => {
          setValue(triggers.join("\n"));
          setStatus("");
          setEditing(true);
        }}>编辑</button>}
      </div>
      {editing && <form className="edit-form compact episode-triggers-form" onSubmit={(event) => {
        event.preventDefault();
        save();
      }}>
        <label className="episode-triggers-field" htmlFor="episode-trigger-input">
          <span className="secondary" id="episode-trigger-help">最多 2 个，可留空</span>
          <textarea id="episode-trigger-input" aria-label="话题触发词" aria-describedby="episode-trigger-help"
            rows={2} placeholder="每行一个" autoFocus disabled={saving}
            value={value} onChange={(event) => setValue(event.target.value)} />
        </label>
        <div className="card-actions">
          <button type="submit" className="quiet-button" disabled={saving}>{saving ? "保存中…" : "保存"}</button>
          <button type="button" className="quiet-button pink" disabled={saving} onClick={() => {
            setEditing(false);
            setStatus("");
          }}>取消</button>
        </div>
        {status && <span role="alert" className="secondary">{status}</span>}
      </form>}
    </div>
  );
}

function ConversationDetail({ item, token }) {
  const [newestFirst, setNewestFirst] = useState(false);
  const messages = [...(item.messages || [])].sort((left, right) =>
    compareMessages(left, right, newestFirst),
  );

  return (
    <>
      <header className="conversation-head">
        <div className="conversation-head-row">
          <span className="panel-label">
            {item.status} {item.record_type === "turn" ? "turn" : "conversation"}
          </span>
          <button
            className={`sort-toggle${newestFirst ? " newest" : " oldest"}`}
            type="button"
            aria-label={newestFirst ? "切换为时间正序" : "切换为时间倒序"}
            title={newestFirst ? "时间倒序 · 点击正序" : "时间正序 · 点击倒序"}
            onClick={() => setNewestFirst((value) => !value)}
          >
            <SortArrow down={newestFirst} />
          </button>
        </div>
        <h2>{item.title}</h2>
        {item.record_type === "episode" && <EpisodeTriggers item={item} token={token} />}
      </header>
      <div className="messages">
        {messages.length ? (
          messages.map((message) => (
            <article className="message" key={message.id}>
              <div className={`message-role ${message.role === "user" ? "owner" : "momoi"}`}>
                {message.role === "user" ? "OWNER" : "MOMOI"}
              </div>
              <div className="message-body">
                <EmotionContent text={message.content} />
                <div className="message-meta">
                  <time>{formatDate(message.created_at)}</time>
                  {message.role === "assistant" && (
                    <span>{message.delivery_state === "cancelled" ? "已取消" : message.delivery_state}</span>
                  )}
                </div>
              </div>
            </article>
          ))
        ) : (
          <Empty text="这个主题还没有可展示的消息。" />
        )}
      </div>
    </>
  );
}

function ReflectionSummary({ item, token, onSaved }) {
  const [draft, setDraft] = useState(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const length = draft === null ? 0 : [...draft.trim()].length;

  async function save(event) {
    event.preventDefault();
    if (saving || length < 1 || length > 6000) return;
    setSaving(true);
    setError("");
    try {
      const { summary } = await api(`/api/reflections/${encodeURIComponent(item.local_date)}`, {
        method: "PATCH",
        body: { summary: draft },
        token,
      });
      onSaved(summary);
      setDraft(null);
    } catch (error) {
      setError(`保存复盘失败：${error.message}`);
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <div className="card-head">
        <div className="reflection-title">
          <h2>{item.local_date}</h2>
          {item.state === "completed" && draft === null && (
            <button type="button" className="reflection-edit" aria-label="编辑复盘" title="编辑复盘"
              onClick={() => setDraft(item.summary || "")}>
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d="M4 20h4L19 9l-4-4L4 16v4Z" />
                <path d="m13.5 6.5 4 4" />
              </svg>
            </button>
          )}
        </div>
        <span className="status">{item.state}</span>
      </div>
      {draft === null ? (
        <p className="summary">
          {item.summary || (item.error ? `等待重试：${item.error}` : "尚未生成复盘。")}
        </p>
      ) : (
        <form className="summary" onSubmit={save}>
          <textarea className="edit-area" aria-label="复盘正文" rows={6} autoFocus
            disabled={saving} value={draft} onChange={(event) => setDraft(event.target.value)} />
          {(error || length > 6000) && (
            <p className="form-error" role="alert">{length > 6000 ? "复盘正文最多 6000 字。" : error}</p>
          )}
          <div className="card-actions">
            <button className="quiet-button" disabled={saving || !length || length > 6000}>
              {saving ? "保存中…" : "保存"}
            </button>
            <button type="button" className="quiet-button pink" disabled={saving} onClick={() => {
              setDraft(null);
              setError("");
            }}>
              取消
            </button>
          </div>
        </form>
      )}
    </>
  );
}

function Reflections({ refreshKey, token, routeParam }) {
  const [items, setItems] = useState([]);
  const [status, setStatus] = useState({ loading: true });
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const cursorRef = useRef(null);
  const busy = useRef(false);
  const moreRef = useRef(null);
  const loadOlderRef = useRef(async () => {});

  useEffect(() => {
    if (!token) {
      setStatus({ error: new Error("unauthorized") });
      return undefined;
    }
    const controller = new AbortController();
    busy.current = false;
    cursorRef.current = null;
    setItems([]);
    setHasMore(false);
    setLoadingMore(false);
    setStatus({ loading: true });
    api(`/api/reflections?${new URLSearchParams({ limit: String(REFLECTION_PAGE), ...(routeParam ? { date: routeParam } : {}) })}`, {
      signal: controller.signal,
      token,
    })
      .then((data) => {
        cursorRef.current = data.next_cursor ?? null;
        setItems(data.items || []);
        setHasMore(data.next_cursor != null);
        setStatus({});
      })
      .catch((error) => {
        if (error.name !== "AbortError") setStatus({ error });
      });
    return () => controller.abort();
  }, [refreshKey, token, routeParam]);

  loadOlderRef.current = async () => {
    if (busy.current || cursorRef.current == null || !token) return;
    busy.current = true;
    setLoadingMore(true);
    try {
      const query = new URLSearchParams({
        limit: String(REFLECTION_PAGE),
        cursor: cursorRef.current,
      });
      const data = await api(`/api/reflections?${query}`, { token });
      const incoming = data.items || [];
      cursorRef.current = data.next_cursor ?? null;
      if (incoming.length) {
        setItems((rows) => {
          const seen = new Set(rows.map((item) => item.id));
          return [...rows, ...incoming.filter((item) => !seen.has(item.id))];
        });
      }
      setHasMore(data.next_cursor != null);
    } catch (error) {
      if (error.name !== "AbortError") setStatus({ error });
    } finally {
      busy.current = false;
      setLoadingMore(false);
    }
  };

  useEffect(() => {
    const target = moreRef.current;
    if (!target || !hasMore || status.loading) return undefined;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          loadOlderRef.current();
        }
      },
      { rootMargin: "240px" },
    );
    observer.observe(target);
    return () => observer.disconnect();
  }, [hasMore, items.length, status.loading]);

  if (status.loading) return <Loading>正在读取复盘…</Loading>;
  if (status.error) return <ErrorState error={status.error} />;
  if (!items.length) return <Empty />;

  return (
    <>
      <section className="section-tools">
        <p>按日期保留 Momoi 对每天经历的整理与学习。</p>
        {routeParam && <a className="quiet-button" href="#reflections">全部复盘</a>}
      </section>
      <section className="card-list">
        {items.map((item) => (
          <article className="reflection-card" key={item.id}>
            <ReflectionSummary item={item} token={token} onSaved={(summary) => {
              setItems((rows) => rows.map((row) => row.id === item.id ? { ...row, summary } : row));
            }} />
          </article>
        ))}
      </section>
      {hasMore || loadingMore ? (
        <button
          className="record-list-more"
          type="button"
          ref={moreRef}
          disabled={loadingMore}
          onClick={() => loadOlderRef.current()}
        >
          {loadingMore ? "正在加载…" : "更早的复盘"}
        </button>
      ) : null}
    </>
  );
}

function Memories({ refreshKey, token, onMutated }) {
  const [activation, setActivation] = useState("always");
  const [query, setQuery] = useState("");
  const candidateMode = activation === "reflection";
  const path = candidateMode ? "/api/reflection-candidates" : "/api/memories?limit=400";
  return (
    <DataView key={candidateMode ? "reflection" : "confirmed"} path={path} refreshKey={refreshKey} token={token}>
      {(data) => <MemoryInventory candidateMode={candidateMode}
        items={data.items.map(item => candidateMode
          ? { ...item, resource: "reflection-candidates", identity: `candidate:${item.id}`,
              activation: item.status === "pending" ? "pending" : "observation" }
          : { ...item, resource: "memories", identity: `memory:${item.id}` })}
        {...{ token, onMutated, activation, setActivation, query, setQuery }} />}
    </DataView>
  );
}

function MemoryInventory({ candidateMode = false, items, token, onMutated, activation, setActivation, query, setQuery }) {
  const confirm = useConfirm();
  const [editingId, setEditingId] = useState(null);
  const [draft, setDraft] = useState("");
  const [triggerDraft, setTriggerDraft] = useState("");
  const [busyId, setBusyId] = useState(null);
  const [error, setError] = useState("");
  const [tagFilter, setTagFilter] = useState([]);
  const [openIds, setOpenIds] = useState(() => new Set());

  async function save(item) {
    setBusyId(item.identity);
    setError("");
    try {
      await api(`/api/${item.resource}/${item.id}`, {
        method: "PATCH",
        token,
        body: { content: draft, ...(candidateMode ? { revision: item.revision } : (item.activation === "recall" || item.activation === "scoped") ? { triggers: triggerDraft.split("\n").map(word => word.trim()).filter(Boolean) } : {}) },
      });
      setEditingId(null);
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  }

  async function remove(item) {
    const ok = await confirm({
      title: "删除这条记忆？",
      message: candidateMode
        ? "删除这条候选，后续复盘不会恢复同一条候选。原始日记保留。"
        : "删掉之后 Momoi 不会再使用它，也找不回来了。",
      confirmLabel: "删除记忆",
      cancelLabel: "先留着",
    });
    if (!ok) return;
    setBusyId(item.identity);
    setError("");
    try {
      await api(`/api/${item.resource}/${item.id}`, { method: "DELETE", token, ...(candidateMode ? { body: { revision: item.revision } } : {}) });
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  }

  async function admit(item) {
    const ok = await confirm({ title: "提交记忆审核？",
      message: "Momoi 会先检查重复和冲突，审核通过后才写入或合并记忆。",
      confirmLabel: "提交审核", cancelLabel: "继续观察" });
    if (!ok) return;
    setBusyId(item.identity);
    setError("");
    try {
      await api(`/api/reflection-candidates/${item.id}/admit`, {
        method: "POST", token, body: { revision: item.revision },
      });
      onMutated();
    } catch (err) { setError(err.message); }
    finally { setBusyId(null); }
  }

  async function toggleActivation(item) {
    const target = item.activation === "always" ? "recall" : "always";
    const demoting = target === "recall";
    const ok = await confirm({
      title: demoting ? "降级为按需召回记忆？" : "升级为长期常驻记忆？",
      message: demoting
        ? "降级后不再每轮常驻注入上下文，仅在相关话题触发或召回时使用。"
        : "升级后将在每轮对话中常驻注入上下文（受常驻记忆 token 预算限制）。",
      confirmLabel: demoting ? "降级" : "升级",
      cancelLabel: "取消",
    });
    if (!ok) return;
    setBusyId(item.identity);
    setError("");
    try {
      await api(`/api/memories/${item.id}`, {
        method: "PATCH",
        token,
        body: { activation: target },
      });
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  }

  const labels = candidateMode ? { observation: "观察记忆", pending: "待准入记忆" } : activationLabels;

  const matched = filterMemories(items, { activation: candidateMode ? "all" : activation, query });
  const tagCounts = candidateMode ? [] : memoryTagCounts(matched);
  const activeTags = tagFilter.filter((tag) => tagCounts.some((entry) => entry.tag === tag));
  const visible = filterMemories(matched, { tags: activeTags });
  const groups = candidateMode
    ? ["pending", "observation"].map((name) => ({ key: name, label: labels[name], items: visible.filter((item) => item.activation === name) }))
      .filter((group) => group.items.length)
    : groupMemories(visible, { by: activation === "scoped" ? "scope" : "tag" });
  const toggleTag = (tag) => setTagFilter((tags) => tags.includes(tag) ? tags.filter((value) => value !== tag) : [...tags, tag]);
  return (
    <>
      <section className="section-tools memory-toolbar">
        <p>{visible.length} / {items.length} 条记忆{candidateMode && " · Worker 执行复盘提炼的方法候选，审核后写入 Worker 领域记忆"}</p>
        <div className="memory-filters">
          <input className="dash-input" type="search" aria-label="搜索记忆" value={query} placeholder="内容、触发词或标签"
            onChange={(event) => setQuery(event.target.value)} />
        </div>
        <div className="dash-tabs" role="tablist" aria-label="记忆筛选">
          {[...Object.entries(activationLabels), ["reflection", "Worker 经验"]].map(
            ([value, label]) => (
              <button
                type="button"
                role="tab"
                key={value}
                aria-selected={activation === value}
                className={activation === value ? "active" : ""}
                onClick={() => setActivation(value)}
              >
                <span>{label}</span>
              </button>
            ),
          )}
        </div>
      </section>
      {!candidateMode && !!tagCounts.length && (
        <div className="memory-facets">
          <div className="memory-facet-list" role="group" aria-label="按主题筛选">
            {tagCounts.map(({ tag, label, count }) => (
              <button type="button" key={tag} aria-pressed={activeTags.includes(tag)}
                className={`memory-facet${activeTags.includes(tag) ? " active" : ""}`} onClick={() => toggleTag(tag)}>
                {label}<span>{count}</span>
              </button>
            ))}
            {!!activeTags.length && <button type="button" className="memory-facet-clear" onClick={() => setTagFilter([])}>清除</button>}
          </div>
        </div>
      )}
      {error && <p className="form-error">{error}</p>}
      {groups.length ? (
        <div className={`memory-groups${!candidateMode && groups.length > 1 ? " has-nav" : ""}`}>
        {!candidateMode && groups.length > 1 && (
          <div role="navigation" className="memory-group-nav" aria-label="记忆分组">
            {groups.map((group) => (
              <a key={group.key} href={`#memory-group-${encodeURIComponent(group.key)}`} onClick={(event) => {
                event.preventDefault();
                document.getElementById(`memory-group-${encodeURIComponent(group.key)}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
              }}>{group.label}<span>{group.items.length}</span></a>
            ))}
          </div>
        )}
        <div className="memory-group-stack">
        {groups.map((group) => (
          <section className="memory-section memory-group" key={group.key} id={`memory-group-${encodeURIComponent(group.key)}`}>
            <div className="section-tools memory-group-head">
              <p>
                {group.label} · {group.items.length}
              </p>
            </div>
            <div className="memory-row-head" aria-hidden="true">
              <span>内容</span><span>主题</span><span>更新于</span><span />
            </div>
            <section className="card-list">
              {group.items.map((item) => (
                <article className={`reflection-card memory-card${openIds.has(item.identity) || editingId === item.identity ? " is-open" : ""}`} key={item.identity}>
                  <div className="card-head">
                    <h2 className="memory-card-title">
                      <span>{memoryKindLabel(item.kind)}</span>
                      <span className="memory-card-id">#{item.id}</span>
                    </h2>
                    <div className="memory-badges">
                      <span className="status">
                        {candidateMode ? `${item.count} 次独立观察${item.status === "blocked" ? " · 存在冲突" : ""}` : labels[item.activation] || item.activation}
                      </span>
                      {!candidateMode && item.activation === "recall" && item.skip_reinforcements?.count > 0 && (
                        <span className="status" title="话题维护中命中已有记忆跳过改写的独立话题计数">
                          命中 {item.skip_reinforcements.count} 话题
                        </span>
                      )}
                      {!candidateMode && item.activation === "scoped" && isGatedScope(item.meta?.scope || item.scope || "") && (
                        <span className="status" title={item.meta?.triggers?.length ? "仅在事件/任务命中闸门词时注入" : "未设闸门词，每次进入该领域常驻注入"}>
                          {item.meta?.triggers?.length ? "闸门词" : "域内常驻"}
                        </span>
                      )}
                      {!candidateMode && !!item.meta?.tags?.length && <>
                        <span className="memory-tag-divider" aria-hidden="true">//</span>
                        <div className="memory-chips" aria-label="主题标签">
                          {item.meta.tags.map(tag => <button type="button" className={`memory-tag${activeTags.includes(tag) ? " active" : ""}`} key={tag} title={`只看「${memoryTagLabel(tag)}」`} onClick={() => toggleTag(tag)}>{memoryTagLabel(tag)}</button>)}
                        </div>
                      </>}
                    </div>
                  </div>
                  {(candidateMode || openIds.has(item.identity) || editingId === item.identity) && <MemoryMetadata item={item} />}
                  {editingId === item.identity ? (
                    <textarea
                      aria-label="记忆内容"
                      maxLength={candidateMode ? 1000 : 2000}
                      className="edit-area"
                      value={draft}
                      onChange={(event) => setDraft(event.target.value)}
                      rows={4}
                    />
                  ) : (
                    <p className="summary" title={openIds.has(item.identity) ? undefined : "点击展开全文"} onClick={() => setOpenIds((ids) => {
                      const next = new Set(ids);
                      if (!next.delete(item.identity)) next.add(item.identity);
                      return next;
                    })}>{item.content}</p>
                  )}
                  {!candidateMode && (item.activation === "recall" || item.activation === "scoped") && editingId === item.identity && (
                    <label className="memory-trigger-editor">{item.activation === "scoped" && isGatedScope(item.meta?.scope || item.scope || "") ? "闸门词" : "触发词"}
                      <textarea className="edit-area" aria-label="记忆触发词" rows={3}
                        value={triggerDraft} onChange={event => setTriggerDraft(event.target.value)}
                        placeholder="每行一个词或正则，如 （$；留空可清除" />
                      <small>{item.activation === "scoped" && isGatedScope(item.meta?.scope || item.scope || "")
                        ? "最多 8 个，每个不超过 40 字；留空表示该领域常驻，填写后仅在事件或任务文本命中时注入。"
                        : item.activation === "scoped"
                          ? "最多 8 个，每个不超过 40 字；当前领域不按输入文本做触发词闸门，触发词仅作保留。"
                          : "最多 8 个，每个不超过 40 字；仅全局召回记忆参与自动触发。"}</small>
                    </label>
                  )}
                  {candidateMode && item.review_state && (
                    <p className="secondary">
                      {({ pending: "等待审核", running: "正在审核", failed: "审核失败，可重新提交", completed: "审核未准入" })[item.review_state]}
                      {item.review_reason && `：${item.review_reason}`}
                    </p>
                  )}
                  <StampMeta
                    items={[
                      {
                        label: "更新于",
                        value: formatDate(item.updated_at),
                      },
                      ...(item.expires_at
                        ? [
                            {
                              label: "有效至",
                              value: formatDate(item.expires_at),
                            },
                          ]
                        : []),
                    ]}
                  />
                  <div className="card-actions">
                    {candidateMode && item.status === "pending" && editingId !== item.identity && (
                      <button type="button" className="quiet-button" disabled={busyId === item.identity || ["pending", "running"].includes(item.review_state)}
                        onClick={() => admit(item)}>提交审核</button>
                    )}
                    {editingId === item.identity ? (
                      <>
                        <button
                          type="button"
                          className="quiet-button"
                          disabled={busyId === item.identity || !draft.trim()}
                          onClick={() => save(item)}
                        >
                          保存
                        </button>
                        <button
                          type="button"
                          className="quiet-button pink"
                          onClick={() => setEditingId(null)}
                        >
                          取消
                        </button>
                      </>
                    ) : (
                      <>
                        {!candidateMode && (item.activation === "always" || item.activation === "recall") && !item.meta?.scope && (
                          <button
                            type="button"
                            className="quiet-button"
                            disabled={busyId === item.identity}
                            onClick={() => toggleActivation(item)}
                          >
                            {item.activation === "always" ? "降级" : "升级"}
                          </button>
                        )}
                        <button
                          type="button"
                          className="quiet-button"
                          disabled={candidateMode && ["pending", "running"].includes(item.review_state)}
                          onClick={() => {
                            setEditingId(item.identity);
                            setDraft(item.content);
                            setTriggerDraft((item.meta?.triggers || []).join("\n"));
                            setError("");
                          }}
                        >
                          编辑
                        </button>
                        <button
                          type="button"
                          className="quiet-button pink"
                          disabled={busyId === item.identity || (candidateMode && ["pending", "running"].includes(item.review_state))}
                          onClick={() => remove(item)}
                        >
                          删除
                        </button>
                      </>
                    )}
                  </div>
                </article>
              ))}
            </section>
          </section>
        ))}
        </div>
        </div>
      ) : (
        <Empty text={query.trim()
          ? "没有找到匹配的记忆，试试其他关键词。"
          : candidateMode
            ? "暂无 Worker 经验候选。"
            : "当前分类还没有记忆。"} />
      )}
    </>
  );
}

function dailyScheduleText(schedule) {
  const times = Array.isArray(schedule?.times) ? schedule.times : [];
  const timeText = times.length ? times.join("、") : "未设置时间";
  return `每天 ${timeText}`;
}

function scheduleText(schedule, nextReview) {
  if (schedule?.kind === "daily") return dailyScheduleText(schedule);
  if (schedule?.kind === "interval") return `每 ${schedule.every_seconds} 秒`;
  return nextReview ? formatDate(nextReview) : "无计划时间";
}

function FilePicker({ id, file, onChange, required = false }) {
  return (
    <label
      className={`file-picker${file ? " has-file" : ""}`}
      htmlFor={id}
      title={file ? file.name : undefined}
    >
      <input
        id={id}
        className="file-picker-input"
        type="file"
        accept="image/*,.gif,.webp"
        required={required}
        onChange={(event) => onChange(event.target.files?.[0] || null)}
      />
      <span className="file-picker-face">
        <span className="file-picker-action">
          {file ? file.name : "选择图片"}
        </span>
      </span>
    </label>
  );
}

function Goals({ refreshKey, token, onMutated }) {
  const confirm = useConfirm();
  const [includeClosed, setIncludeClosed] = useState(false);
  const [editingId, setEditingId] = useState(null);
  const [draft, setDraft] = useState(null);
  const [busyId, setBusyId] = useState(null);
  const [error, setError] = useState("");

  function startEdit(item) {
    setEditingId(item.id);
    setDraft({
      title: item.title || "",
      success_criteria: item.success_criteria || "",
      next_action: item.next_action || "",
      status: item.status,
      waiting_for: item.waiting_for || "",
      blocked_reason: item.blocked_reason || "",
    });
    setError("");
  }

  async function save(item) {
    setBusyId(item.id);
    setError("");
    try {
      await api(`/api/goals/${encodeURIComponent(item.id)}`, {
        method: "PATCH",
        token,
        body: draft,
      });
      setEditingId(null);
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  }

  async function remove(item) {
    const ok = await confirm({
      title: "取消这个任务？",
      message: "任务会标成已取消，之后还能在「含已结束」里看到。",
      confirmLabel: "取消任务",
      cancelLabel: "再想想",
    });
    if (!ok) return;
    setBusyId(item.id);
    setError("");
    try {
      await api(`/api/goals/${encodeURIComponent(item.id)}`, {
        method: "DELETE",
        token,
        body: { reason: "Cancelled from dashboard" },
      });
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  }

  return (
    <DataView path="/api/goals?all=true" refreshKey={refreshKey} token={token}>
      {({ items }) => {
        const visible = includeClosed
          ? items
          : items.filter((item) =>
              ["active", "waiting", "blocked"].includes(item.status),
            );
        return (
          <>
            <section className="section-tools">
              <p>{visible.length} 个目标</p>
              <div className="dash-tabs" role="tablist" aria-label="任务筛选">
                <button
                  type="button"
                  role="tab"
                  aria-selected={!includeClosed}
                  className={includeClosed ? "" : "active"}
                  onClick={() => setIncludeClosed(false)}
                >
                  <span>进行中</span>
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={includeClosed}
                  className={includeClosed ? "active" : ""}
                  onClick={() => setIncludeClosed(true)}
                >
                  <span>全部</span>
                </button>
              </div>
            </section>
            {error && <p className="form-error">{error}</p>}
            {visible.length ? (
              <section className="goal-grid">
                {visible.map((item) => (
                  <article className="goal-card" key={item.id}>
                    {editingId === item.id && draft ? (
                      <div className="edit-form">
                        <label>
                          状态
                          <select
                            value={draft.status}
                            onChange={(event) =>
                              setDraft({ ...draft, status: event.target.value })
                            }
                          >
                            {goalStatuses.map(([value, label]) => (
                              <option value={value} key={value}>
                                {label}
                              </option>
                            ))}
                          </select>
                        </label>
                        <label>
                          标题
                          <input
                            value={draft.title}
                            onChange={(event) =>
                              setDraft({ ...draft, title: event.target.value })
                            }
                          />
                        </label>
                        <label>
                          成功标准
                          <textarea
                            rows={3}
                            value={draft.success_criteria}
                            onChange={(event) =>
                              setDraft({
                                ...draft,
                                success_criteria: event.target.value,
                              })
                            }
                          />
                        </label>
                        <label>
                          下一步
                          <textarea
                            rows={2}
                            value={draft.next_action}
                            onChange={(event) =>
                              setDraft({ ...draft, next_action: event.target.value })
                            }
                          />
                        </label>
                        {draft.status === "waiting" && (
                          <label>
                            等待
                            <input
                              value={draft.waiting_for}
                              onChange={(event) =>
                                setDraft({
                                  ...draft,
                                  waiting_for: event.target.value,
                                })
                              }
                            />
                          </label>
                        )}
                        {draft.status === "blocked" && (
                          <label>
                            受阻原因
                            <input
                              value={draft.blocked_reason}
                              onChange={(event) =>
                                setDraft({
                                  ...draft,
                                  blocked_reason: event.target.value,
                                })
                              }
                            />
                          </label>
                        )}
                        <div className="card-actions">
                          <button
                            type="button"
                            className="quiet-button"
                            disabled={busyId === item.id}
                            onClick={() => save(item)}
                          >
                            保存
                          </button>
                          <button
                            type="button"
                            className="quiet-button pink"
                            onClick={() => setEditingId(null)}
                          >
                            取消
                          </button>
                        </div>
                      </div>
                    ) : (
                      <>
                        <span className="status">{item.status}</span>
                        <h2>{item.title}</h2>
        {item.record_type === "episode" && <EpisodeTriggers item={item} token={token} onSaved={setTriggers} />}
                        <p className="criteria">{item.success_criteria}</p>
                        <div className="goal-details">
                          <div>
                            <span className="meta-label">Next action</span>
                            <p>{item.next_action || "—"}</p>
                          </div>
                          {item.latest_result && (
                            <div>
                              <span className="meta-label">Latest result</span>
                              <p>{item.latest_result}</p>
                            </div>
                          )}
                          <div>
                            <span className="meta-label">Schedule</span>
                            <p>{scheduleText(item.schedule, item.next_review_at)}</p>
                          </div>
                        </div>
                        {["active", "waiting", "blocked"].includes(item.status) && (
                          <div className="card-actions">
                            <button
                              type="button"
                              className="quiet-button"
                              onClick={() => startEdit(item)}
                            >
                              编辑
                            </button>
                            <button
                              type="button"
                              className="quiet-button pink"
                              disabled={busyId === item.id}
                              onClick={() => remove(item)}
                            >
                              取消任务
                            </button>
                          </div>
                        )}
                      </>
                    )}
                  </article>
                ))}
              </section>
            ) : (
              <Empty />
            )}
          </>
        );
      }}
    </DataView>
  );
}

function Emotions({ refreshKey, token, onMutated }) {
  const confirm = useConfirm();
  const [slug, setSlug] = useState("");
  const [description, setDescription] = useState("");
  const [file, setFile] = useState(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [editing, setEditing] = useState(null);
  const [importResult, setImportResult] = useState(null);

  async function importArchive(archive) {
    setBusy("import");
    setError("");
    setImportResult(null);
    try {
      const formData = new FormData();
      formData.set("file", archive);
      const result = await api("/api/emotions/import", {
        method: "POST",
        token,
        formData,
      });
      setImportResult(result);
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy("");
    }
  }

  async function createEmotion(event) {
    event.preventDefault();
    setBusy("create");
    setError("");
    try {
      const formData = new FormData();
      formData.set("slug", slug.trim());
      formData.set("description", description.trim());
      if (file) formData.set("file", file);
      await api("/api/emotions", { method: "POST", token, formData });
      setSlug("");
      setDescription("");
      setFile(null);
      event.target.reset?.();
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy("");
    }
  }

  async function saveEmotion(item) {
    setBusy(item.slug);
    setError("");
    try {
      if (editing.file) {
        const formData = new FormData();
        formData.set("description", editing.description.trim());
        formData.set("file", editing.file);
        await api(`/api/emotions/${encodeURIComponent(item.slug)}`, {
          method: "PATCH",
          token,
          formData,
        });
      } else {
        await api(`/api/emotions/${encodeURIComponent(item.slug)}`, {
          method: "PATCH",
          token,
          body: { description: editing.description.trim() },
        });
      }
      setEditing(null);
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy("");
    }
  }

  async function remove(item) {
    const ok = await confirm({
      title: `删除表情 ${item.slug}？`,
      message: "贴纸会从表情库里拿掉，已经发出去的聊天不会跟着消失。",
      confirmLabel: "删除表情",
      cancelLabel: "先留着",
    });
    if (!ok) return;
    setBusy(item.slug);
    setError("");
    try {
      await api(`/api/emotions/${encodeURIComponent(item.slug)}`, {
        method: "DELETE",
        token,
      });
      onMutated();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy("");
    }
  }

  return (
    <DataView path="/api/emotions" refreshKey={refreshKey} token={token}>
      {({ items }) => (
        <>
          <form className="create-form" onSubmit={createEmotion}>
            <input
              id="emotion-slug"
              value={slug}
              onChange={(event) => setSlug(event.target.value)}
              placeholder="Slug"
              aria-label="Slug"
              required
            />
            <input
              id="emotion-desc"
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              placeholder="描述"
              aria-label="描述"
              required
            />
            <FilePicker
              id="emotion-file"
              file={file}
              required
              onChange={setFile}
            />
            <button
              className="quiet-button pink"
              type="submit"
              disabled={busy === "create"}
            >
              添加表情
            </button>
            <label
              className={`quiet-button emotion-import${busy === "import" ? " is-busy" : ""}`}
              htmlFor="emotion-archive"
              title="上传 zip，文件名按 slug-描述.png 解析，例如 shy-害羞的时候用.png；同名 slug 会被覆盖"
            >
              <input
                id="emotion-archive"
                className="file-picker-input"
                type="file"
                accept=".zip,application/zip"
                disabled={busy === "import"}
                onChange={(event) => {
                  const next = event.target.files?.[0];
                  event.target.value = "";
                  if (next) importArchive(next);
                }}
              />
              {busy === "import" ? "导入中…" : "批量导入"}
            </label>
          </form>
          {importResult && (
            <section className="emotion-import-result">
              <p>
                导入 {importResult.imported.length} 个
                {importResult.imported.some((item) => item.replaced) &&
                  `（覆盖 ${importResult.imported.filter((item) => item.replaced).length} 个）`}
                {importResult.skipped.length > 0 &&
                  `，跳过 ${importResult.skipped.length} 个`}
              </p>
              {importResult.skipped.length > 0 && (
                <ul>
                  {importResult.skipped.map((item) => (
                    <li key={item.name}>
                      <code>{item.name}</code> {item.reason}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}
          {error && <p className="form-error">{error}</p>}
          <section className="section-tools">
            <p>{items.length} 个可用表情</p>
          </section>
          {items.length ? (
            <section className="emotion-grid">
              {items.map((item) => (
                <article className="emotion-card" key={item.id}>
                  <div className="emotion-frame">
                    <img
                      src={item.asset_url}
                      alt={item.description}
                      loading="lazy"
                    />
                  </div>
                  <div className="emotion-copy">
                    {editing?.slug === item.slug ? (
                      <div className="edit-form compact">
                        <input
                          value={editing.description}
                          onChange={(event) =>
                            setEditing({
                              ...editing,
                              description: event.target.value,
                            })
                          }
                        />
                        <FilePicker
                          id={`emotion-edit-${item.slug}`}
                          file={editing.file}
                          onChange={(next) =>
                            setEditing({ ...editing, file: next })
                          }
                        />
                        <div className="card-actions">
                          <button
                            type="button"
                            className="quiet-button"
                            disabled={busy === item.slug}
                            onClick={() => saveEmotion(item)}
                          >
                            保存
                          </button>
                          <button
                            type="button"
                            className="quiet-button pink"
                            onClick={() => setEditing(null)}
                          >
                            取消
                          </button>
                        </div>
                      </div>
                    ) : (
                      <>
                        <h2>{item.slug}</h2>
                        <p>{item.description}</p>
                        <div className="card-actions">
                          <button
                            type="button"
                            className="quiet-button"
                            onClick={() =>
                              setEditing({
                                slug: item.slug,
                                description: item.description,
                                file: null,
                              })
                            }
                          >
                            编辑
                          </button>
                          <button
                            type="button"
                            className="quiet-button pink"
                            disabled={busy === item.slug}
                            onClick={() => remove(item)}
                          >
                            删除
                          </button>
                        </div>
                      </>
                    )}
                  </div>
                </article>
              ))}
            </section>
          ) : (
            <Empty text="还没有表情包，可以用上面的表单添加。" />
          )}
        </>
      )}
    </DataView>
  );
}

function olderMonths(available, month) {
  return (available || []).filter((value) => value < month);
}

function thinkingFlowTitle(item) {
  const stages = (item.stages || [item.stage]).filter((stage) => stage !== undefined);
  const auxiliaryStages = new Set(["topic_selection", "episode_cue_admit", "image_recognition"]);
  // CUES is an internal retrieval phase of its enclosing business Turn, not a
  // second workflow identity. Show it in the timeline, but never promote it
  // into the record or detail title when a primary stage exists.
  const visibleStages = stages.filter((stage) => !auxiliaryStages.has(stage)
    && !(stage === "reply_followup" && stages.includes("owner")));
  const labels = (visibleStages.length ? visibleStages : stages)
    .map((stage) => thinkingStageLabel(stage));
  return labels.length ? labels.join(" → ") : "未标记";
}

function thinkingStageCode(stage) {
  return (
    {
      owner: "MOMOI",
      replyer: "REPLY",
      webhook: "HOOK",
      heartbeat: "BEAT",
      reflection: "NOTE",
      goal: "GOAL",
      memory_maintenance: "TIDY",
      memory_operation: "记忆操作",
      episode_anneal: "MEM",
      episode_relation: "LINK",
      topic_selection: "CUES",
      image_recognition: "VISION",
      episode_cue_admit: "CUES",
      episode_consolidate: "MERGE",
      reply_followup: "FOLLOW",
      current_state_maintenance: "STATE",
    }[String(stage || "").trim()] || "MOMOI"
  );
}

function Thinking({ refreshKey, token, routeParam }) {
  const [items, setItems] = useState([]);
  const [selectedId, setSelectedId] = useState(routeParam || "");
  const [detail, setDetail] = useState({});
  const [status, setStatus] = useState({ loading: true });
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const pager = useRef({ available: [], month: "", cursor: null });
  const busy = useRef(false);
  const allowAuto = useRef(true);

  useEffect(() => {
    setSelectedId(routeParam || "");
  }, [routeParam]);

  useEffect(() => {
    if (!token) {
      setStatus({ error: new Error("unauthorized") });
      return undefined;
    }
    const controller = new AbortController();
    busy.current = false;
    allowAuto.current = true;
    pager.current = { available: [], month: "", cursor: null };
    setItems([]);
    setDetail({});
    setHasMore(false);
    setLoadingMore(false);
    setStatus({ loading: true });

    (async () => {
      try {
        let rows = [];
        let month = "";
        let available = [];
        while (true) {
          const data = await api(
            `/api/thinking?month=${encodeURIComponent(month)}&limit=64`,
            { signal: controller.signal, token },
          );
          available = data.months?.length ? data.months : [data.month || month];
          const incoming = data.items || [];
          rows = mergeThinkingItems(rows, incoming);
          pager.current = {
            available,
            month: data.month || month,
            cursor: data.next_cursor ?? null,
          };
          if (rows.length || !olderMonths(available, pager.current.month).length) {
            break;
          }
          month = olderMonths(available, pager.current.month).at(-1);
        }
        if (controller.signal.aborted) return;
        setItems(rows);
        setHasMore(thinkingHasMore(pager.current));
        setStatus({});
      } catch (error) {
        if (error.name !== "AbortError") setStatus({ error });
      }
    })();

    return () => controller.abort();
  }, [refreshKey, token]);

  async function loadOlder() {
    if (busy.current || !thinkingHasMore(pager.current) || !token) return;
    busy.current = true;
    setLoadingMore(true);
    try {
      let added = 0;
      while (thinkingHasMore(pager.current)) {
        const nextMonth =
          pager.current.cursor != null
            ? pager.current.month
            : olderMonths(pager.current.available, pager.current.month).at(-1);
        if (!nextMonth) break;
        const query = new URLSearchParams({ month: nextMonth, limit: "64" });
        if (pager.current.cursor != null && nextMonth === pager.current.month) {
          query.set("cursor", String(pager.current.cursor));
        }
        const data = await api(`/api/thinking?${query}`, { token });
        const incoming = data.items || [];
        pager.current = {
          available: data.months?.length ? data.months : pager.current.available,
          month: data.month || nextMonth,
          cursor: data.next_cursor ?? null,
        };
        if (incoming.length) {
          added += incoming.length;
          setItems((rows) => mergeThinkingItems(rows, incoming));
          break;
        }
      }
      if (!added && !thinkingHasMore(pager.current)) setHasMore(false);
      else setHasMore(thinkingHasMore(pager.current));
    } catch (error) {
      if (error.name !== "AbortError") setStatus({ error });
    } finally {
      busy.current = false;
      setLoadingMore(false);
    }
  }

  if (status.loading) return <Loading>正在读取轨迹…</Loading>;
  if (status.error) return <ErrorState error={status.error} />;
  if (!items.length) return <Empty text="还没有轨迹记录。" />;
  const active =
    items.find((item) => item.id === selectedId) ||
    (selectedId ? { id: selectedId, turn_id: selectedId, stages: [] } : items[0]);
  function select(id) {
    setSelectedId(id);
    window.location.hash = id ? `thinking/${encodeURIComponent(id)}` : "thinking";
  }
  return (
    <ThinkingLayout
      items={items}
      active={active}
      detail={detail}
      token={token}
      hasMore={hasMore}
      loadingMore={loadingMore}
      allowAuto={allowAuto}
      onLoadOlder={loadOlder}
      onSelect={select}
      setDetail={setDetail}
    />
  );
}

function mergeThinkingItems(rows, incoming) {
  const seen = new Set(rows.map((item) => item.id));
  const next = incoming.filter((item) => item?.id && !seen.has(item.id));
  return next.length ? [...rows, ...next] : rows;
}

function thinkingHasMore(state) {
  return state.cursor != null || olderMonths(state.available, state.month).length > 0;
}

const TRAJECTORY_PAGE_STEPS = 50;

function trajectoryTurnPath(item) {
  const turnId = String(item?.turn_id || "").trim();
  if (turnId) return `/api/thinking/${encodeURIComponent(turnId)}`;
  return `/api/thinking/calls/${encodeURIComponent(String(item?.id || "").replace(/^call:/, ""))}`;
}

// One step per LLM request. A Turn is a group of one or more steps.
function trajectoryGroup(item, data) {
  const calls = [...(data.items || (data.item ? [data.item] : []))].sort((left, right) => {
    const time = (trajectorySeconds(left.created_at) ?? 0) - (trajectorySeconds(right.created_at) ?? 0);
    return time !== 0 ? time : Number(left.round || 0) - Number(right.round || 0);
  });
  const flow = data.flow || {};
  // A call is recorded when its response arrives, so created_at marks the end of the request.
  const steps = calls.map((call, index) => {
    const end = trajectorySeconds(call.created_at);
    const duration = Number(call.request_metrics?.duration_ms || 0);
    return {
      id: call.call_id || `${item.id}-${index}`,
      index,
      call,
      start: end === null ? null : end - duration / 1000,
      end,
      duration,
      deliveries: (flow.deliveries || []).filter((delivery) => (call.actions || []).some((action) => action.id && action.id === delivery.tool_call_id)),
      records: (call.actions || []).map((action, actionIndex) => ({ id: `${call.call_id}-act-${action.id || actionIndex}`, kind: "tool", action })),
    };
  });
  const inputs = [
    ...(flow.inputs || []).map((input) => ({ ...input, interjection: false })),
    ...(flow.interjections || []).map((input) => ({ ...input, interjection: true })),
  ].map((input) => ({ id: `input-${input.id}`, input, time: trajectorySeconds(input.occurred_at) }));
  const starts = [...inputs.map((input) => input.time), ...steps.map((step) => step.start)].filter((value) => value !== null);
  const start = starts.length ? Math.min(...starts) : 0;
  const end = Math.max(start, ...steps.map((step) => step.end ?? start));
  const entries = [
    ...inputs.map((entry) => ({ ...entry, order: entry.input.before_call_id ? steps.find((step) => step.call.call_id === entry.input.before_call_id)?.start ?? entry.time : entry.time })),
    ...steps.map((step) => ({ id: step.id, step, order: step.start })),
  ].sort((left, right) => (left.order ?? Infinity) - (right.order ?? Infinity) || (left.input ? -1 : 0) - (right.input ? -1 : 0))
    .reduce((merged, entry) => {
      const previous = merged[merged.length - 1];
      if (entry.input && previous?.input && trajectoryInputLabel(entry.input) === trajectoryInputLabel(previous.input)) {
        merged[merged.length - 1] = {
          ...previous,
          input: { ...previous.input, content: `${previous.input.content || ""}\n${entry.input.content || ""}` },
        };
      } else {
        merged.push(entry);
      }
      return merged;
    }, []);
  return {
    id: item.id,
    item,
    steps,
    inputs: entries.filter((entry) => entry.input),
    entries,
    running: Boolean(flow.running),
    start,
    span: Math.max(end - start, 1),
  };
}

function trajectoryStepSummary(call) {
  const text = call.assistant_text || call.reasoning || call.excerpt || "";
  if (text) return text.replace(/\s+/g, " ").trim();
  const actions = call.actions || [];
  if (actions.length) return actions.map(trajectoryActionSummary).join(" · ");
  return "（无内容）";
}

function TrajectoryGroupHead({ group }) {
  const [lanesOpen, setLanesOpen] = useState(false);
  const { item, steps } = group;
  const failed = steps.some((step) => (step.call.actions || []).some((action) => action.result?.ok === false));
  const models = [...new Set(steps.map((step) => step.call.model).filter(Boolean))];
  const tokens = steps.reduce((sum, step) => sum + Number(step.call.request_metrics?.input_tokens || 0) + Number(step.call.request_metrics?.output_tokens || 0), 0);
  const toolCalls = steps.reduce((sum, step) => sum + (step.call.actions || []).length, 0);
  return (
    <li className="trajectory-group-head" data-anchor={group.id}>
      <div className="trajectory-group-title">
        <time>{formatDate(item.updated_at || item.created_at)}</time>
        {group.running ? <span className="trajectory-status is-live">执行中</span> : failed ? <span className="trajectory-status is-error">有失败</span> : null}
        <span className="trajectory-group-spacer" />
        <span className="trajectory-group-stats">
          {steps.length} step · {toolCalls} 工具 · {tokens.toLocaleString()} tk · {trajectoryClock(group.span)}{models.length ? ` · ${models.join(" / ")}` : ""}
        </span>
        <button type="button" className="trajectory-lanes-toggle" aria-expanded={lanesOpen} onClick={() => setLanesOpen((value) => !value)}>
          {lanesOpen ? "收起耗时" : "耗时"}
        </button>
      </div>
      {lanesOpen ? <TrajectoryLanes steps={steps.filter((step) => step.end !== null)} start={group.start} span={group.span} /> : null}
    </li>
  );
}

function TrajectoryStepRow({ group, step, active, onSelect }) {
  const call = step.call;
  const failed = (call.actions || []).some((action) => action.result?.ok === false);
  const tools = (call.actions || []).map((action) => action.name);
  return (
    <li data-anchor={`${group.id}/${step.id}`}>
      <button
        type="button"
        className={`trajectory-step is-${trajectoryStageTone(call.stage)}${active ? " is-active" : ""}${failed ? " is-error" : ""}`}
        onClick={onSelect}
      >
        <time>{trajectoryOffset(step.start === null ? null : step.start - group.start)}</time>
        <span className="trajectory-step-stage">{thinkingStageLabel(call.stage)}</span>
        <span className="trajectory-step-summary">{trajectoryStepSummary(call)}</span>
        <span className="trajectory-step-tools">
          {tools.slice(0, 3).map((name, index) => <code key={`${name}-${index}`}>{name}</code>)}
          {tools.length > 3 ? <code>+{tools.length - 3}</code> : null}
        </span>
        <span className="trajectory-step-duration">{trajectoryDuration(step.duration) || "—"}</span>
      </button>
    </li>
  );
}

function trajectoryInputLabel(input) {
  const kind = String(input.kind || "");
  if (input.interjection) return "INPUT // 中途插话";
  if (kind === "webhook") return "INPUT // Webhook";
  if (kind === "subagent_report") return "INPUT // Worker 汇报";
  if (kind.endsWith(".recall")) return "INPUT // 消息撤回";
  if (kind.endsWith(".message")) return "INPUT // 主人消息";
  return `INPUT // ${kind || "输入"}`;
}

function TrajectoryInputRow({ group, entry, active, onSelect }) {
  return (
    <li data-anchor={`${group.id}/${entry.id}`}>
      <button type="button" className={`trajectory-step is-input${active ? " is-active" : ""}`} onClick={onSelect}>
        <time>{trajectoryOffset(entry.time === null ? null : entry.time - group.start)}</time>
        <span className="trajectory-step-stage">{trajectoryInputLabel(entry.input)}</span>
        <span className="trajectory-step-summary">{String(entry.input.content || "（空）").replace(/\s+/g, " ").trim()}</span>
        <span className="trajectory-step-tools" />
        <span className="trajectory-step-duration">—</span>
      </button>
    </li>
  );
}

function TrajectoryInputPanel({ group, entry, onClose }) {
  return (
    <aside className="trajectory-panel" aria-label="输入详情">
      <header className="trajectory-panel-head">
        <strong>{trajectoryInputLabel(entry.input)}</strong>
        <span>
          {trajectoryOffset(entry.time === null ? null : entry.time - group.start)}
          {entry.input.kind ? ` · ${entry.input.kind}` : ""}
        </span>
        <button type="button" aria-label="关闭" onClick={onClose}>×</button>
      </header>
      <div className="trajectory-panel-body">
        <section>
          <h4>内容</h4>
          <pre className="flow-json">{entry.input.content || "（空）"}</pre>
        </section>
      </div>
    </aside>
  );
}

function TrajectoryStepPanel({ group, step, onClose }) {
  const call = step.call;
  const seenMemories = useMemo(() => new Set(group.steps
    .filter((earlier) => earlier.index < step.index && earlier.call.turn_id === call.turn_id)
    .flatMap((earlier) => memoryEntries(earlier.call.trace?.memory_context).filter((entry) => entry.id).map(memoryEntryKey))), [group, step, call]);
  const metrics = call.request_metrics;
  return (
    <aside className="trajectory-panel" aria-label="Step 详情">
      <header className="trajectory-panel-head">
        <strong>{thinkingStageLabel(call.stage)}</strong>
        <span>
          {trajectoryOffset(step.start === null ? null : step.start - group.start)}
          {step.duration ? ` · ${trajectoryDuration(step.duration)}` : ""}
          {` · 第 ${call.round || step.index + 1} 轮`}
        </span>
        <button type="button" aria-label="关闭" onClick={onClose}>×</button>
      </header>
      <div className="trajectory-panel-body">
        {call.reasoning || call.excerpt ? (
          <section>
            <h4>思考</h4>
            <EmotionContent className="message-content trajectory-text" text={call.reasoning || call.excerpt} />
          </section>
        ) : null}
        <TrajectoryMemories snapshot={call.trace?.memory_context} seen={seenMemories} />
        {call.assistant_text ? (
          <section>
            <h4>{call.stage === "replyer" ? "发言" : "正文"}</h4>
            <EmotionContent className="message-content trajectory-text" text={call.assistant_text} />
          </section>
        ) : null}
        {(call.actions || []).map((action, index) => (
          <section key={action.id || index}>
            <h4>工具 · <code>{action.name}</code>{action.result?.ok === false ? " · 失败" : ""}</h4>
            <pre className="flow-json">{JSON.stringify(action.arguments || {}, null, 2)}</pre>
            {action.result ? (
              <>
                <h4>结果</h4>
                <pre className="flow-json">{JSON.stringify(action.result, null, 2)}</pre>
              </>
            ) : null}
          </section>
        ))}
        {step.deliveries.map((delivery, index) => (
          <section key={delivery.id || index}>
            <h4>
              投递 · {trajectoryDeliveryChannel[delivery.target_channel] || delivery.target_channel} · {trajectoryDeliveryKind[delivery.kind] || delivery.kind} · {trajectoryDeliveryState[delivery.state] || delivery.state}
            </h4>
            <EmotionContent className="message-content trajectory-text" text={delivery.text} />
            {delivery.last_error && ["failed", "ambiguous"].includes(delivery.state) ? <pre className="flow-json">{delivery.last_error}</pre> : null}
          </section>
        ))}
        {metrics ? (
          <section>
            <h4>用量</h4>
            <dl className="trajectory-usage">
              <div><dt>模型</dt><dd>{call.model || "未记录"}</dd></div>
              <div><dt>输入 tokens</dt><dd>{Number(metrics.input_tokens || 0).toLocaleString()}</dd></div>
              <div><dt>输出 tokens</dt><dd>{Number(metrics.output_tokens || 0).toLocaleString()}</dd></div>
              <div><dt>调用 ID</dt><dd><code>{call.call_id}</code></dd></div>
            </dl>
          </section>
        ) : null}
      </div>
    </aside>
  );
}

// Step-level log stream: Turns stay as groups, steps inside them are rows, oldest
// at the top. Initial loading and scrolling up each target TRAJECTORY_PAGE_STEPS
// steps, keeping the final Turn group intact even if it exceeds that target.
function ThinkingLayout({ items: olderItems, token, hasMore, loadingMore, onLoadOlder }) {
  const [loaded, setLoaded] = useState(() => new Map());
  const [liveItems, setLiveItems] = useState([]);
  const [target, setTarget] = useState(TRAJECTORY_PAGE_STEPS);
  const [fetching, setFetching] = useState(false);
  const [ready, setReady] = useState(false);
  const [selected, setSelected] = useState(null);
  const scrollRef = useRef(null);
  const anchor = useRef(null);
  const atBottom = useRef(true);
  const loadOlderRef = useRef(onLoadOlder);
  loadOlderRef.current = onLoadOlder;

  const seen = new Set(liveItems.map((item) => item.id));
  const items = [...liveItems, ...olderItems.filter((item) => !seen.has(item.id))];
  const stepCount = [...loaded.values()].reduce((sum, group) => sum + group.steps.length, 0);
  const pending = items.find((item) => !loaded.has(item.id));
  const exhausted = !pending && !hasMore;

  useEffect(() => {
    if (!token || fetching || (stepCount >= target && !liveItems.some((item) => !loaded.has(item.id)))) return;
    if (!pending) {
      if (hasMore && !loadingMore) loadOlderRef.current();
      return;
    }
    setFetching(true);
    api(trajectoryTurnPath(pending), { token })
      .then((data) => setLoaded((current) => new Map(current).set(pending.id, trajectoryGroup(pending, data))))
      .catch(() => setLoaded((current) => new Map(current).set(pending.id, trajectoryGroup(pending, {}))))
      .finally(() => setFetching(false));
  }, [token, fetching, stepCount, target, pending, hasMore, loadingMore, liveItems, loaded]);

  useEffect(() => {
    if (!ready && (stepCount >= target || exhausted)) setReady(true);
  }, [ready, stepCount, target, exhausted]);

  // New Turns and still-running Turns are polled; they land at the bottom.
  const loadedRef = useRef(loaded);
  loadedRef.current = loaded;
  useEffect(() => {
    if (!token || !ready) return undefined;
    const timer = window.setInterval(async () => {
      try {
        const data = await api("/api/thinking?limit=64", { token });
        const known = new Set([...loadedRef.current.keys()]);
        const fresh = (data.items || []).filter((item) => item?.id && !known.has(item.id));
        if (fresh.length) setLiveItems((current) => mergeThinkingItems(fresh, current));
        const running = [...loadedRef.current.values()].filter((group) => group.running);
        for (const group of running) {
          const detail = await api(trajectoryTurnPath(group.item), { token });
          setLoaded((current) => new Map(current).set(group.id, trajectoryGroup(group.item, detail)));
        }
      } catch {
        // Polling failures are retried on the next tick.
      }
    }, 5000);
    return () => window.clearInterval(timer);
  }, [token, ready]);

  const busy = fetching || loadingMore;
  const groups = items
    .filter((item) => loaded.get(item.id)?.steps.length)
    .map((item) => loaded.get(item.id))
    .sort((left, right) => left.start - right.start);

  // Pin the first visible row to its viewport offset across every render, so rows
  // prepended above or appended below never move what the reader is looking at.
  function captureAnchor(root) {
    const top = root.getBoundingClientRect().top;
    for (const row of root.querySelectorAll("[data-anchor]")) {
      const offset = row.getBoundingClientRect().top - top;
      if (offset + row.offsetHeight > 0) {
        anchor.current = { id: row.dataset.anchor, offset };
        return;
      }
    }
    anchor.current = null;
  }

  useLayoutEffect(() => {
    const root = scrollRef.current;
    if (!root || !ready) return;
    if (atBottom.current) {
      root.scrollTop = root.scrollHeight;
    } else if (anchor.current) {
      const row = [...root.querySelectorAll("[data-anchor]")].find((node) => node.dataset.anchor === anchor.current.id);
      if (row) root.scrollTop += row.getBoundingClientRect().top - root.getBoundingClientRect().top - anchor.current.offset;
    }
    captureAnchor(root);
  });

  function onScroll(event) {
    const root = event.currentTarget;
    atBottom.current = root.scrollHeight - root.scrollTop - root.clientHeight < 40;
    captureAnchor(root);
    if (busy || exhausted || stepCount < target || root.scrollTop > 60) return;
    setTarget(stepCount + TRAJECTORY_PAGE_STEPS);
  }

  const active = selected && groups.find((group) => group.id === selected.group)?.steps.find((step) => step.id === selected.step);
  const activeInput = selected && groups.find((group) => group.id === selected.group)?.inputs.find((entry) => entry.id === selected.step);
  const activeGroup = (active || activeInput) && groups.find((group) => group.id === selected.group);

  return (
    <section className={`trajectory-page${active || activeInput ? " has-panel" : ""}`}>
      <div className="trajectory-stream" ref={scrollRef} onScroll={onScroll}>
        {!ready ? <Loading>正在读取轨迹…</Loading> : null}
        {ready ? <p className="trajectory-stream-edge">
          {busy ? "正在加载更早的 step…" : exhausted ? "没有更早的轨迹了" : "上滑加载更早的 step"}
        </p> : null}
        <ol className="trajectory-log" hidden={!ready}>
          {groups.map((group) => (
            <Fragment key={group.id}>
              <TrajectoryGroupHead group={group} />
              {group.entries.map((entry) => entry.input ? (
                <TrajectoryInputRow
                  key={entry.id}
                  group={group}
                  entry={entry}
                  active={activeInput === entry}
                  onSelect={() => setSelected({ group: group.id, step: entry.id })}
                />
              ) : (
                <TrajectoryStepRow
                  key={entry.id}
                  group={group}
                  step={entry.step}
                  active={active === entry.step}
                  onSelect={() => setSelected({ group: group.id, step: entry.id })}
                />
              ))}
            </Fragment>
          ))}
        </ol>
        {ready && !groups.length && !busy ? <Empty text="还没有轨迹记录。" /> : null}
      </div>
      {active ? <TrajectoryStepPanel key={active.id} group={activeGroup} step={active} onClose={() => setSelected(null)} /> : null}
      {activeInput ? <TrajectoryInputPanel key={activeInput.id} group={activeGroup} entry={activeInput} onClose={() => setSelected(null)} /> : null}
    </section>
  );
}

// Keep retired follow-up records readable in historical thinking logs.
const plannerStages = new Set(["owner", "heartbeat", "webhook", "subagent_report", "goal", "reply_followup"]);

function trajectoryActionSummary(action) {
  if (action.name === "reply") return action.arguments?.intent || "派发发言生成";
  if (action.name === "end_turn") return "本轮无需继续，收束流程。";
  const args = action.arguments || {};
  const keys = Object.keys(args);
  if (!keys.length) return "无调用参数";
  return keys.map((key) => `${key}: ${JSON.stringify(args[key])}`).join(" · ");
}

const trajectoryDeliveryChannel = { onebot: "QQ", napcat: "QQ", weixin: "微信", qq_call: "QQ 通话" };
const trajectoryDeliveryKind = { text: "文字", image: "图片", voice: "语音", audio: "音频", file: "文件" };
const trajectoryDeliveryState = { pending: "排队中", sending: "发送中", sent: "已送达", failed: "发送失败", superseded: "已取消", cancelled: "已取消", ambiguous: "结果不确定" };

function trajectoryStageTone(stage) {
  if (stage === "replyer") return "reply";
  if (plannerStages.has(stage)) return "planner";
  if (stage === "subagent") return "worker";
  return "workflow";
}

function trajectorySeconds(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") return value;
  const time = new Date(String(value).replace(" ", "T")).valueOf();
  return Number.isNaN(time) ? null : time / 1000;
}

function trajectoryOffset(seconds) {
  if (seconds === null) return "";
  const total = Math.max(0, Math.round(seconds));
  return `+${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

function trajectoryClock(seconds) {
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total}s`;
  return `${Math.floor(total / 60)}m ${String(total % 60).padStart(2, "0")}s`;
}

function trajectoryDuration(ms) {
  if (!ms) return "";
  return ms < 100 ? "<0.1s" : `${(ms / 1000).toFixed(1)}s`;
}

// Splits a turn into back-to-back segments: each model request, then the tool or wait time until the next request.
function trajectorySegments(steps, start) {
  const segments = [];
  let cursor = start;
  steps.forEach((step, index) => {
    const previous = steps[index - 1];
    const gapKind = !previous ? "wait" : previous.records.length ? "tool" : "wait";
    const gapLabel = gapKind === "tool" ? previous.records.map((record) => record.action?.name).filter(Boolean).join(" / ") || "工具" : index ? "等待" : "排队";
    if (step.duration) {
      const modelStart = Math.max(cursor, step.end - step.duration / 1000);
      if (modelStart > cursor) segments.push({ key: `${step.id}-gap`, kind: gapKind, label: gapLabel, from: cursor, to: modelStart });
      segments.push({ key: step.id, kind: "model", label: thinkingStageLabel(step.call.stage), from: modelStart, to: step.end });
    } else if (step.end > cursor) {
      segments.push({ key: step.id, kind: "unknown", label: `${index ? `${gapLabel} + ` : ""}${thinkingStageLabel(step.call.stage)}（未记录拆分）`, from: cursor, to: step.end });
    }
    cursor = Math.max(cursor, step.end);
  });
  return segments;
}

const trajectorySegmentNames = { model: "模型", tool: "工具", wait: "等待", unknown: "未拆分" };

function TrajectoryLanes({ steps, start, span }) {
  if (!steps.length) return null;
  const tickStep = span > 600 ? 300 : span > 180 ? 60 : span > 60 ? 30 : span > 20 ? 10 : 5;
  const ticks = [];
  for (let value = 0; value <= span; value += tickStep) ticks.push(value);
  const segments = trajectorySegments(steps, start);
  const totals = segments.reduce((sum, segment) => ({ ...sum, [segment.kind]: (sum[segment.kind] || 0) + segment.to - segment.from }), {});
  const left = (seconds) => `${Math.min(100, Math.max(0, (seconds / span) * 100))}%`;
  return (
    <div className="trajectory-lanes" aria-label="耗时概览">
      <div className="trajectory-axis">
        {ticks.map((value) => <span key={value} style={{ left: left(value) }}>{trajectoryClock(value)}</span>)}
      </div>
      <div className="trajectory-lane">
        {segments.map((segment) => {
          const seconds = segment.to - segment.from;
          const width = (seconds / span) * 100;
          return (
            <span
              key={segment.key}
              className={`trajectory-lane-segment is-${segment.kind}`}
              style={{ left: left(segment.from - start), width: `${width}%` }}
              title={`+${trajectoryClock(segment.from - start)} · ${segment.label} · ${seconds.toFixed(1)}s`}
            >
              {width > 6 ? `${seconds.toFixed(seconds < 10 ? 1 : 0)}s` : ""}
            </span>
          );
        })}
      </div>
      <div className="trajectory-lane-legend">
        {Object.keys(trajectorySegmentNames).filter((kind) => totals[kind]).map((kind) => (
          <span key={kind}><i className={`is-${kind}`} />{trajectorySegmentNames[kind]} {trajectoryClock(totals[kind])}</span>
        ))}
      </div>
    </div>
  );
}

const promptDetails = {
  image_recognition: { code: "06 / IMAGE RECOGNITION", title: "图片识别", description: "分离图片识别时，辅助模型如何描述图片并提取文字。" },
  affinity: { code: "05 / AFFINITY", title: "好感度", description: "长期相处中的亲近、信任与关系变化。" },
  system: { code: "08 / SYSTEM", title: "运行规则", description: "所有 Planner 回合共用的运行与核心规则；留空时使用内置版本。" },
  planner: { code: "03 / PLANNER", title: "行为规划", description: "主 agent 如何理解、取证、行动及派发回应。" },
  phone_replyer: { code: "07 / PHONE REPLYER", title: "语音电话", description: "电话 Replyer 如何结合人格与连续对话生成口语回应。" },
  replyer: { code: "04 / REPLYER", title: "发言生成", description: "Replyer 如何结合人格、真实对话及回应意图生成发言。" },
  soul: {
    code: "01 / PERSONA",
    title: "人格设定",
    description: "定义 Momoi 的身份、性格和与你相处的方式。",
  },
  heartbeat: {
    code: "02 / HEARTBEAT",
    title: "心跳",
    description: "设置心跳指引和活动。",
  },
};

function PromptEditor({ item, value, onChange, disabled, children }) {
  const details = promptDetails[item.id];
  return (
    <section className={`prompt-card${children ? " prompt-card-extended" : ""}`}>
      <header className="prompt-card-head">
        <h2>{details.title}</h2>
        <span className="panel-label">{details.code}</span>
      </header>
      <label className="prompt-field">
        {children && <span>通用指引</span>}
        <textarea
          className="dash-input"
          aria-label={children ? `${details.title}通用指引` : details.title}
          value={value}
          rows={item.id === "soul" ? 18 : 10}
          disabled={disabled}
          onChange={event => onChange(event.target.value)}
        />
      </label>
      {children}
    </section>
  );
}

const newActivityId = () => `act-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
const activitiesEqual = (a, b) => JSON.stringify(a) === JSON.stringify(b);

const segmentHue = index => (338 + index * 137.5) % 360;
const percent = value => Number(value) || 0;
const clampPercent = raw => raw === "" ? "" : Math.max(0, Math.min(100, Math.trunc(Number(raw))));
const probabilityTotal = plan => plan.activities.reduce((sum, item) => sum + percent(item.probability), 0);

function allocationState(plan) {
  const total = probabilityTotal(plan);
  if (total === 100) return { total, valid: true, text: "当前合计 100%" };
  if (total === 0) return { total, valid: true, text: "未分配随机概率，所有活动仅能由 Momoi 手动选择触发" };
  return { total, valid: false, text: total > 100 ? `当前合计 ${total}%，超出 ${total - 100}%，请调低部分概率` : `当前合计 ${total}%，尚余 ${100 - total}% 未分配` };
}

function HeartbeatActivities({ value: plan, onChange: onPlanChange, disabled }) {
  const value = plan.activities;
  const onChange = activities => onPlanChange({ ...plan, activities });
  const allocation = allocationState(plan);
  const update = (id, patch) => onChange(value.map(item => item.id === id ? { ...item, ...patch } : item));
  const distributeEvenly = () => {
    const base = Math.floor(100 / value.length);
    onChange(value.map((item, index) => ({ ...item, probability: base + (index < 100 - base * value.length ? 1 : 0) })));
  };
  return (
    <section className="heartbeat-activities" aria-labelledby="heartbeat-activities-title">
      <header className="heartbeat-activities-head">
        <div>
          <h3 id="heartbeat-activities-title">心跳活动</h3>
          <p>各活动的概率相加需达到 100%。概率为 0% 的活动不参与随机抽取，仅能由 Momoi 手动选择触发。</p>
        </div>
        <div className="heartbeat-activities-actions">
          <button type="button" className="quiet-button" disabled={disabled || value.length === 0} onClick={distributeEvenly}>平均分配</button>
          <button type="button" className="quiet-button" disabled={disabled || value.length >= 50}
            onClick={() => onChange([...value, { id: newActivityId(), title: "", detail: "", probability: 0 }])}>添加活动</button>
        </div>
      </header>
      {value.length > 0 && <div className={`heartbeat-allocation${allocation.valid ? "" : " is-invalid"}`}>
        <div className="heartbeat-allocation-bar" role="img" aria-label={value.map(item => `${item.title || "未命名"} ${percent(item.probability)}%`).join("，")}>
          {value.map((item, index) => {
            const share = percent(item.probability);
            return share > 0 && <i key={item.id} style={{ flexGrow: share, "--segment-hue": segmentHue(index) }} title={`${item.title || "未命名"} ${share}%`} />;
          })}
          {allocation.total < 100 && <i className="is-free" style={{ flexGrow: 100 - allocation.total }} />}
        </div>
        <p className="heartbeat-allocation-status" role="status">{allocation.text}</p>
      </div>}
      {value.length === 0 && <p className="heartbeat-activities-empty">暂无活动</p>}
      <ol className="heartbeat-activity-list">
        {value.map((item, index) => (
            <li className="heartbeat-activity" key={item.id} style={{ "--segment-hue": segmentHue(index) }}>
              <div className="heartbeat-activity-head">
                <span className="heartbeat-activity-swatch" aria-hidden="true" />
                <input className="heartbeat-activity-title" aria-label={`活动 ${index + 1} 标题`} placeholder="活动标题" maxLength={60}
                  value={item.title} disabled={disabled} onChange={event => update(item.id, { title: event.target.value })} />
                <button type="button" className="heartbeat-activity-remove" aria-label={`删除活动 ${index + 1}`} title="删除" disabled={disabled}
                  onClick={() => onChange(value.filter(entry => entry.id !== item.id))}>×</button>
              </div>
              <textarea className="heartbeat-activity-detail" rows={3} maxLength={4000} aria-label={`活动 ${index + 1} 详情`}
                placeholder="活动详情" value={item.detail} disabled={disabled}
                onChange={event => update(item.id, { detail: event.target.value })} />
              <div className="heartbeat-activity-foot">
                <label className="heartbeat-activity-probability">
                  <span>随机概率</span>
                  <input type="number" min="0" max="100" step="1" inputMode="numeric"
                    aria-label={`活动 ${index + 1} 随机概率`} value={item.probability} disabled={disabled}
                    onChange={event => update(item.id, { probability: clampPercent(event.target.value) })} />
                  <span>%</span>
                </label>
                {!(Number(item.probability) > 0) && <span className="heartbeat-activity-manual">仅手动触发</span>}
              </div>
            </li>
        ))}
      </ol>
    </section>
  );
}

const emptyHeartbeatPlan = { activities: [] };

function PromptSettings({ items, heartbeatPlan: savedActivities = emptyHeartbeatPlan, token, navigation }) {
  const orderedItems = [...items].sort((a, b) => ["soul", "replyer", "phone_replyer", "planner", "affinity", "image_recognition", "system", "heartbeat"].indexOf(a.id) - ["soul", "replyer", "phone_replyer", "planner", "affinity", "image_recognition", "system", "heartbeat"].indexOf(b.id));
  const [selectedId, setSelectedId] = useState(orderedItems[0]?.id);
  const [mobileDetail, setMobileDetail] = useState(false);
  const selected = orderedItems.find(item => item.id === selectedId) || orderedItems[0];
  const initial = () => Object.fromEntries(items.map(item => [item.id, item.content || ""]));
  const [saved, setSaved] = useState(initial);
  const [drafts, setDrafts] = useState(initial);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState(null);
  const [progress, setProgress] = useState(null);
  const saveLock = useRef(false);
  const [activitiesSaved, setActivitiesSaved] = useState(savedActivities);
  const [activities, setActivities] = useState(savedActivities);
  const activitiesDirty = !activitiesEqual(activities, activitiesSaved);
  const dirtyItems = items.filter(item => drafts[item.id] !== saved[item.id]);
  const isDirty = id => drafts[id] !== saved[id] || (id === "heartbeat" && activitiesDirty);
  async function save(event) {
    event.preventDefault();
    if ((!dirtyItems.length && !activitiesDirty) || saveLock.current) return;
    saveLock.current = true;
    setSaving(true);
    setProgress({ state: "saving", title: "正在保存提示词", message: "正在保存修改…" });
    try {
      const results = await Promise.allSettled(dirtyItems.map(async item => {
        const result = await api(`/api/settings/prompts/${encodeURIComponent(item.id)}`, {
          method: "PUT", token, body: { content: drafts[item.id] }, signal: AbortSignal.timeout(30000),
        });
        return [item.id, result?.content ?? drafts[item.id]];
      }));
      const completed = Object.fromEntries(results.filter(result => result.status === "fulfilled").map(result => result.value));
      setSaved(current => ({ ...current, ...completed }));
      setDrafts(current => ({ ...current, ...completed }));
      const failed = results.flatMap((result, index) => result.status === "rejected" ? [`${promptDetails[dirtyItems[index].id].title}：${result.reason.message}`] : []);
      if (activitiesDirty && !allocationState(activities).valid) {
        failed.push(`心跳活动：${allocationState(activities).text}`);
      } else if (activitiesDirty) {
        try {
          const result = await api("/api/settings/heartbeat-activities", {
            method: "PUT", token, body: { activities: activities.activities.map(item => ({ ...item, probability: percent(item.probability) })) }, signal: AbortSignal.timeout(30000),
          });
          setActivitiesSaved(result);
          setActivities(result);
        } catch (error) {
          failed.push(`心跳活动：${error.message}`);
        }
      }
      setStatus({ text: failed.length ? "部分提示词未保存，请重试" : "提示词已保存", error: failed.length > 0 });
      setProgress({ state: failed.length ? "error" : "success", title: failed.length ? "提示词未全部保存" : "提示词已保存", message: failed.length ? failed.join("；") : "提示词已更新。" });
    } finally {
      saveLock.current = false;
      setSaving(false);
    }
  }
  return (
    <form className="settings-prompts-form" onSubmit={save} data-dirty={dirtyItems.length > 0 || activitiesDirty}>
      {progress && <ApplyDialog progress={progress} onClose={() => setProgress(null)} />}
      <div className="settings-form-body settings-persona">
        <div className={`prompt-workspace${mobileDetail ? " prompt-detail-open" : ""}`}>
          <button type="button" className="quiet-button prompt-back" onClick={() => setMobileDetail(false)}><Icon name="chevron" />返回提示词列表</button>
          <div className="record-list prompt-list" role="navigation" aria-label="提示词文件">
            {orderedItems.map(item => <button type="button" key={item.id}
              className={`record-item${selected?.id === item.id ? " active" : ""}`}
              aria-pressed={selected?.id === item.id} onClick={() => { setSelectedId(item.id); setMobileDetail(true); }}>
              <span className="prompt-list-heading"><strong>{promptDetails[item.id].title}</strong>{isDirty(item.id) && <span className="prompt-unsaved">未保存</span>}</span>
              <p className="prompt-list-description">{promptDetails[item.id].description}</p>
            </button>)}
          </div>
          {selected && <PromptEditor key={selected.id} item={selected} value={drafts[selected.id]} disabled={saving} onChange={value => { setDrafts(current => ({ ...current, [selected.id]: value })); setStatus(null); }}>
            {selected.id === "heartbeat" && <HeartbeatActivities value={activities} disabled={saving} onChange={value => { setActivities(value); setStatus(null); }} />}
          </PromptEditor>}
        </div>
      </div>
      <SaveBar {...navigation} busy={saving || navigation.busy} dirty={dirtyItems.length > 0 || activitiesDirty} status={status} hint="" />
    </form>
  );
}

function Settings({ refreshKey, token, setupMode, onSetupComplete }) {
  return (
    <div className="settings-page">
      <ConfigurationSettings key={refreshKey} token={token} request={api} setupMode={setupMode} onSetupComplete={onSetupComplete} promptContent={navigation => (
        <DataView path="/api/settings" refreshKey={refreshKey} token={token}>
          {data => <PromptSettings items={data.prompts || []} heartbeatPlan={data.heartbeat_plan} token={token} navigation={navigation} />}
        </DataView>
      )} />
    </div>
  );
}

function ToolsPage(props) {
  const confirm = useConfirm();
  return <Tools {...props} request={api} confirm={confirm} />;
}

const viewComponents = {
  overview: Overview,
  chat: props => <Chat {...props} request={api} />,
  conversations: Conversations,
  reflections: Reflections,
  memories: Memories,
  emotions: Emotions,
  goals: Goals,
  thinking: Thinking,
  metrics: (props) => <RequestMetrics {...props} api={api} />,
  tools: ToolsPage,
  settings: Settings,
};

function ThemeToggle({ theme, onChange, tabIndex }) {
  const next = theme === "dark" ? "light" : "dark";
  const label = `切换到${schemes.find(({ id }) => id === next).label}主题`;
  return (
    <button className="theme-toggle" type="button" aria-label={label} title={label} tabIndex={tabIndex} onClick={() => onChange(next)}>
      <svg className="theme-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        {theme === "dark"
          ? <path d="M13 9.6A5.5 5.5 0 0 1 6.4 3 5.5 5.5 0 1 0 13 9.6Z" />
          : <><circle cx="8" cy="8" r="2.8" /><path d="M8 1.5v1.3M8 13.2v1.3M1.5 8h1.3M13.2 8h1.3M3.4 3.4l.9.9M11.7 11.7l.9.9M3.4 12.6l.9-.9M11.7 4.3l.9-.9" /></>}
      </svg>
    </button>
  );
}

function TokenGate({ value, onChange, onUnlock }) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <div className="token-gate" role="dialog" aria-modal="true" aria-labelledby="token-gate-title">
      <form
        className="token-card"
        onSubmit={async (event) => {
          event.preventDefault();
          const next = value.trim();
          if (!next || busy) return;
          setBusy(true);
          setError("");
          try {
            const accessToken = await login(next);
            writeToken(accessToken);
            onUnlock(accessToken);
            onChange("");
          } catch {
            setError("通行证不对，再试一次。");
          } finally {
            setBusy(false);
          }
        }}
      >
        <div className="token-card-brand">
          <span className="brand-mark">M</span>
          <div>
            <p className="eyebrow">MOMOI // ACCESS</p>
            <h2 id="token-gate-title">老师，出示通行证！</h2>
          </div>
        </div>
        <p className="token-card-copy">
          嘿嘿，先把通行证交一下嘛。对上了才能进开发部的后台哦。
        </p>
        <label className="token-card-field">
          <span>通行证</span>
          <input
            type="password"
            autoFocus
            autoComplete="current-password"
            value={value}
            placeholder="输入通行证"
            onChange={(event) => onChange(event.target.value)}
          />
        </label>
        <p className={`token-card-error${error ? " is-visible" : ""}`} aria-live="polite">
          {error || "\u00a0"}
        </p>
        <button
          className="quiet-button token-card-submit"
          type="submit"
          disabled={!value.trim() || busy}
        >
          冲进后台！
        </button>
      </form>
    </div>
  );
}

const initialTheme = readAppearance("scheme");
applyAppearance("scheme", initialTheme);
applyAppearance("style", readAppearance("style"));

function App() {
  const [theme, setTheme] = useState(initialTheme);
  const confirm = useConfirm();
  const { view, param } = useHashRoute();
  const [refreshKey, setRefreshKey] = useState(0);
  const [token, setToken] = useState(readToken);
  const [tokenDraft, setTokenDraft] = useState("");
  const [setupMode, setSetupMode] = useState(null);
  const [setupError, setSetupError] = useState("");
  useEffect(() => {
    if (!token) return;
    const controller = new AbortController();
    api("/api/settings/configuration", { token, signal: controller.signal })
      .then(data => {
        const pending = sessionStorage.getItem("momoi-setup-pending") === "true";
        const needed = pending || !hasModelApiKey(data);
        if (needed) sessionStorage.setItem("momoi-setup-pending", "true");
        setSetupMode(current => current === true ? true : needed);
        setSetupError("");
      })
      .catch(error => { if (error.name !== "AbortError") setSetupError(error.message); });
    return () => controller.abort();
  }, [token, refreshKey]);
  function finishSetup({ webOnly = false } = {}) {
    sessionStorage.removeItem("momoi-setup-pending");
    setSetupMode(false);
    location.hash = webOnly ? "chat" : "overview";
  }
  const [version, setVersion] = useState("");
  const [timezone, setTimezone] = useState("UTC");
  const locked = !token;
  const [pageTitle, eyebrow] = setupMode ? ["首次配置", "WELCOME // MOMOI"] : pages[view];
  const View = setupMode ? Settings : viewComponents[view];
  const isRecord = !setupMode && (view === "chat" || view === "conversations" || view === "thinking");

  async function allowSettingsLeave() {
    if ((!setupMode && !["settings", "tools"].includes(view)) || !document.querySelector('.settings-studio [data-dirty="true"]')) return true;
    return confirm({
      title: "还有修改没有保存",
      message: "离开或刷新页面会丢弃配置与提示词的草稿。",
      confirmLabel: "丢弃修改并继续",
      cancelLabel: "继续编辑",
    });
  }


  useEffect(() => {
    if (!token) return undefined;
    const controller = new AbortController();
    fetch("/api/health", {
      headers: {
        Accept: "application/json",
        Authorization: `Bearer ${token}`,
      },
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (response) => {
        // Only drop a saved JWT when the server rejects it; network blips keep it.
        if (response.status === 401) {
          clearToken();
          setToken("");
          return;
        }
        if (!response.ok) return;
        const payload = await response.json();
        if (typeof payload.timezone === "string" && payload.timezone.trim()) {
          const configured = payload.timezone.trim();
          document.documentElement.dataset.timezone = configured;
          setTimezone(configured);
        }
        if (typeof payload.version === "string" && payload.version.trim()) {
          setVersion(payload.version.trim());
        }
      })
      .catch((error) => {
        if (error.name === "AbortError") return;
      });
    return () => controller.abort();
  }, [token]);

  return (
    <>
      <div
        className={`shell${setupMode !== false ? " is-setup" : ""}${locked ? " is-locked" : ""}${isRecord ? " is-record" : ""}`}
        onClickCapture={async (event) => {
          const link = event.target.closest('a[href^="#"]');
          if (!["settings", "tools"].includes(view) || !link || link.hash === location.hash || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          if (!document.querySelector('.settings-studio [data-dirty="true"]')) return;
          event.preventDefault();
          if (await allowSettingsLeave()) location.hash = link.hash;
        }}
        data-timezone={timezone}
        aria-hidden={locked || undefined}
        inert={locked || undefined}
      >
        {setupMode === false && <aside className="sidebar">
          <a className="brand" href="#overview" aria-label="Momoi 首页">
            <span className="brand-mark">M</span>
            <span>
              <strong>Momoi</strong>
              <small>GAME DEV DEPT.</small>
            </span>
          </a>
          <p className="sidebar-label">NAV // CHANNELS</p>
          <nav aria-label="主导航">
            {navItems.map(([target, index, label, group]) => (
              <Fragment key={target}>
                {group && <p className="nav-group">{group}</p>}
                <a
                  href={`#${target}`}
                  className={target === view ? "active" : ""}
                  tabIndex={locked ? -1 : undefined}
                >
                  <svg className="nav-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{navIcons[target]}</svg>
                  <span>{index}</span>
                  <strong>{label}</strong>
                </a>
              </Fragment>
            ))}
          </nav>
          <div className="sidebar-foot">
            <span className="status-led" aria-hidden="true">
              <PixelSprite className="pixel-led" grid={LED_PIXELS} />
            </span>
            <span>ONLINE</span>
            {version ? <span className="sidebar-version">{version}</span> : null}
            <ThemeToggle
              theme={theme}
              tabIndex={locked ? -1 : undefined}
              onChange={(value) => { saveAppearance("scheme", value); setTheme(value); }}
            />
          </div>
        </aside>}
        <main className={isRecord ? `is-record${view === "chat" ? " is-chat" : ""}` : undefined}>
          <header className="topbar">
            <div>
              <p className="eyebrow">{eyebrow}</p>
              <h1>{view === "overview" && !setupMode ? <>
                <span className="default-heading">{pageTitle}</span>
                <span className="workbench-heading">运行概览</span>
              </> : pageTitle}</h1>
            </div>
            <button
              className="quiet-button"
              type="button"
              tabIndex={locked ? -1 : undefined}
              onClick={async () => { if (await allowSettingsLeave()) setRefreshKey((value) => value + 1); }}
            >
              ↻ 刷新
            </button>
          </header>
          <div id="content">
            {setupError && <div role="status">{setupError}</div>}
            <View
              refreshKey={refreshKey}
              token={token}
              setupMode={setupMode}
              onSetupComplete={finishSetup}
              routeParam={param}
              onMutated={() => setRefreshKey((value) => value + 1)}

            />
          </div>
        </main>
      </div>
      {locked && (
        <TokenGate
          value={tokenDraft}
          onChange={setTokenDraft}
          onUnlock={setToken}
        />
      )}
    </>
  );
}

createRoot(document.getElementById("root")).render(
  <StrictMode>
    <ConfirmProvider>
      <App />
    </ConfirmProvider>
  </StrictMode>,
);

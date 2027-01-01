import { memoryScope, memoryScopeLabel } from "./memoryInventory.js";

export function MemoryTriggerTags({ triggers = [] }) {
  if (!triggers.length) return null;
  return (
    <ul className="memory-chips memory-trigger-list" aria-label="记忆触发词">
      {triggers.map((word) => <li className="memory-trigger" key={word}>{word}</li>)}
    </ul>
  );
}

export function isGatedScope(scope) {
  return scope === "webhook" || scope.startsWith("goal:");
}

export default function MemoryMetadata({ item }) {
  const reflection = item.activation === "reflection" || item.resource === "reflection-candidates";
  const triggers = item.meta?.triggers || item.triggers || [];
  const scope = memoryScope(item);
  if (!reflection && item.activation !== "recall" && !scope) return null;
  const gatedScope = item.activation === "scoped" && isGatedScope(scope);
  const triggerActive = item.activation === "recall" && !scope;
  const showTriggers = reflection || item.activation === "recall" || gatedScope || !!triggers.length;
  let hint = "";
  if (!reflection) {
    if (triggerActive && triggers.length) {
      hint = "用户消息包含这些词时，可自动召回这条记忆。";
    } else if (gatedScope) {
      hint = triggers.length
        ? "闸门模式：仅当事件或任务文本命中这些触发词时才注入这条领域记忆。"
        : "域内常驻：未设置闸门词，每次进入该领域都会自动注入。";
    } else if (item.activation === "scoped" && scope === "heartbeat") {
      hint = "心跳领域常驻注入，不按输入文本做触发词闸门。";
    } else if (item.activation === "scoped" && scope === "worker") {
      hint = "Worker 领域按任务文本相关性匹配注入。";
    } else if (triggers.length) {
      hint = "触发词已保留，仅在全局召回记忆或支持闸门的领域中参与自动触发。";
    }
  }
  return (
    <div className="memory-metadata">
      {scope && <p className="memory-scope">作用于 {memoryScopeLabel(item)}</p>}
      {showTriggers && <>
        <div className="memory-triggers">
          <span>{gatedScope ? "闸门词：" : "触发词："}</span>
          {triggers.length ? (
            <MemoryTriggerTags triggers={triggers} />
          ) : <span className="secondary">{gatedScope ? "未设置（域内常驻）" : "未设置"}</span>}
        </div>
        {hint && <p className="memory-trigger-hint">{hint}</p>}
      </>}
    </div>
  );
}

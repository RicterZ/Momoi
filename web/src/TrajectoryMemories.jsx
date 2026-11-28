import { useMemo } from "react";
import { MemoryTriggerTags } from "./MemoryMetadata.jsx";

const RELATION_LABELS = { context: "背景", follows_up: "后续", followed_by: "后续" };

function episodeEntry(record, titles) {
  const related = (record.relations || []).concat(
    (record.supplements || []).map(child => ({ ...child, relation: "followed_by" })),
  );
  return {
    source: "triggered_episodes", id: record.id, episode: true,
    label: record.source === "reply" ? "回复触发话题" : "触发话题",
    content: record.title,
    notes: Object.entries(RELATION_LABELS).flatMap(([relation, label]) => related
      .filter(pointer => pointer.relation === relation)
      .map(pointer => ({ label, text: pointer.title || titles.get(pointer.id) }))
      .filter(note => note.text)),
    triggers: [],
  };
}

export function memoryEntries(snapshot) {
  const records = Array.isArray(snapshot?.triggered_episodes) ? snapshot.triggered_episodes : [];
  const titles = new Map(records.flatMap(record => [record, ...(record.supplements || [])])
    .map(record => [record.id, record.title]));
  const episodes = records.map(record => episodeEntry(record, titles));
  return [["triggered_memories", "触发词"], ["scoped_memories", "领域"]].flatMap(([source, label]) => {
    const raw = snapshot?.[source]?.trim();
    if (!raw) return [];
    const doc = new DOMParser().parseFromString(`<memories>${raw}</memories>`, "application/xml");
    if (doc.querySelector("parsererror")) return [{ source, label }];
    return Array.from(doc.documentElement.children).filter(node => node.tagName === "memory").map(node => ({
      source, label,
      id: node.getAttribute("id"),
      content: node.querySelector("content")?.textContent ?? Array.from(node.childNodes)
        .filter(child => child.nodeType === Node.TEXT_NODE).map(child => child.textContent).join("").trim(),
      notes: Array.from(node.children).filter(child => !["content", "trigger"].includes(child.tagName))
        .map(child => ({ label: { verification: "验证状态", caution: "注意", basis: "依据", pitfall: "易错点" }[child.tagName] || child.tagName, text: child.textContent })),
      triggers: Array.from(node.querySelectorAll("trigger"), trigger => trigger.textContent),
    }));
  }).concat(episodes);
}

export const memoryEntryKey = (entry) => `${entry.source}:${entry.id}`;

export default function TrajectoryMemories({ snapshot, seen }) {
  const all = useMemo(() => memoryEntries(snapshot), [snapshot]);
  const entries = all.filter(entry => !entry.id || !seen?.has(memoryEntryKey(entry)));
  if (all.length && !entries.length) return null;
  return (
    <section className="trajectory-memories" aria-label="注入记忆">
      <h4>记忆 <span className="trajectory-memory-count">{snapshot ? entries.length : "—"}</span></h4>
      {entries.length ? (
        <ul className="trajectory-memory-list">
          {entries.map((entry, index) => (
            <li className="trajectory-memory" key={`${entry.source}-${entry.id || index}-${index}`}>
              <div className="trajectory-memory-head">
                <span className={`trajectory-memory-source is-${entry.source}`}>{entry.label}</span>
                {!entry.episode && entry.id && <code aria-label={`记忆编号 ${entry.id}`}>#{entry.id}</code>}
              </div>
              {entry.content ? <p className="trajectory-memory-content">{entry.content}</p> : <p>此条内容暂时无法显示。</p>}
              {!!entry.notes?.length && <dl className="trajectory-memory-notes">
                {entry.notes.map((note, noteIndex) => <div key={noteIndex}><dt>{note.label}</dt><dd>{note.text}</dd></div>)}
              </dl>}
              <MemoryTriggerTags triggers={entry.triggers} />
            </li>
          ))}
        </ul>
      ) : <p className="trajectory-memory-empty">{snapshot ? "本次请求未注入触发词、领域记忆或触发话题。" : "此记录未保存注入记忆快照。"}</p>}
    </section>
  );
}

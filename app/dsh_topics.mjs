// 陪玩 AI 的中转选题用：扫 DeepSeek Harness 的会话文件，列出同工作区的话题。
//
// 用法：node dsh_topics.mjs <cwd> [limit]
//   DSH_HOME 指定 ~/.dsh（默认 %USERPROFILE%/.dsh）。
// 输出：{"topics":[{id,title,cwd,last_prompt_at,prompt,response}], "ms": n}
//
// DSH 会话是每行一个 zstd frame 的 jsonl；不依赖 session_projcache（网页建的
// 会话有缓存，ACP 新建的会话不一定有）。
import fs from "node:fs";
import path from "node:path";
import zlib from "node:zlib";
import os from "node:os";

const cwdArg = process.argv[2] || "E:\\code";
const limit = Math.max(1, Number(process.argv[3] || 30));
const home = process.env.DSH_HOME || path.join(os.homedir(), ".dsh");
const root = path.join(home, "sessions");
const magic = Buffer.from([0x28, 0xb5, 0x2f, 0xfd]);

function norm(p) {
  try {
    return path.resolve(String(p)).toLowerCase();
  } catch {
    return "";
  }
}

function frameStarts(buf) {
  const idx = [];
  let i = 0;
  while (true) {
    const s = buf.indexOf(magic, i);
    if (s < 0) break;
    idx.push(s);
    i = s + 4;
  }
  return idx;
}

function textOf(content) {
  if (!Array.isArray(content)) return "";
  return content
    .map((b) => (b && b.type === "text" && typeof b.text === "string" ? b.text : ""))
    .join("");
}

function squash(s, n = 300) {
  s = String(s || "").replace(/\s+/g, " ").trim();
  return s.length > n ? s.slice(0, n) + "…" : s;
}

function isSystemText(t) {
  return (
    t.startsWith("<system-reminder>") ||
    t.startsWith("Current runtime context.") ||
    t.startsWith("Time sampled while preparing")
  );
}

let scans = 0;
let matched = 0;
const t0 = Date.now();
const cwdNorm = norm(cwdArg);
const topics = [];

for (const ws of fs.readdirSync(root, { withFileTypes: true })) {
  if (!ws.isDirectory()) continue;
  const wsDir = path.join(root, ws.name);
  for (const sess of fs.readdirSync(wsDir, { withFileTypes: true })) {
    if (!sess.isDirectory()) continue;
    const sdir = path.join(wsDir, sess.name);
    let files;
    try {
      files = fs.readdirSync(sdir);
    } catch {
      continue;
    }
    const f = files.find((x) => x.endsWith(".zstd"));
    if (!f) continue;
    let buf;
    try {
      buf = fs.readFileSync(path.join(sdir, f));
    } catch {
      continue;
    }
    scans++;
    const starts = frameStarts(buf);
    if (!starts.length) continue;
    let header;
    try {
      header = JSON.parse(
        zlib
          .zstdDecompressSync(buf.subarray(starts[0], starts[1] ?? buf.length))
          .toString("utf8"),
      );
    } catch {
      continue;
    }
    if (
      header.type !== "session" ||
      header.parentSession ||
      norm(header.cwd || "") !== cwdNorm
    ) {
      continue;
    }
    matched++;
    let title = "";
    let lastPrompt = "";
    let lastResponse = "";
    let lastTime = 0;
    let hasTurn = false;
    for (let k = 1; k < starts.length; k++) {
      let txt;
      try {
        txt = zlib
          .zstdDecompressSync(buf.subarray(starts[k], starts[k + 1] ?? buf.length))
          .toString("utf8");
      } catch {
        continue;
      }
      for (const line of txt.split("\n")) {
        if (!line.trim()) continue;
        let ev;
        try {
          ev = JSON.parse(line);
        } catch {
          continue;
        }
        if (ev.type === "session/title" && ev.data?.title) {
          title = String(ev.data.title);
        }
        if (ev.type === "user/message") {
          const kind = ev.data?.source?.kind;
          const t = textOf(ev.data?.content).trim();
          if (
            t &&
            (kind === "user" ||
              (kind === undefined && !isSystemText(t)))
          ) {
            lastPrompt = t;
            hasTurn = true;
            if (typeof ev.time === "number") lastTime = Math.max(lastTime, ev.time);
          }
        }
        if (ev.type === "assistant/message") {
          const t = textOf(ev.data?.message?.content).trim();
          if (t) {
            lastResponse = t;
            hasTurn = true;
          }
        }
      }
    }
    if (!title) title = lastPrompt ? squash(lastPrompt, 30) : "";
    if (!title || !hasTurn) continue;
    topics.push({
      id: header.id || sess.name,
      title,
      cwd: header.cwd,
      last_prompt_at: lastTime || header.createdAt || 0,
      prompt: squash(lastPrompt),
      response: squash(lastResponse),
    });
  }
}

topics.sort((a, b) => b.last_prompt_at - a.last_prompt_at);
console.log(
  JSON.stringify({
    topics: topics.slice(0, limit),
    ms: Date.now() - t0,
    scanned: scans,
    matched,
  }),
);

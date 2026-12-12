import fs from "node:fs/promises";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const projectDir = dirname(dirname(fileURLToPath(import.meta.url)));
const csvPath = `${projectDir}/data/review_queue.csv`;
const pendingCsvPath = `${projectDir}/data/review_queue_pending.csv`;
const xlsxPath = `${projectDir}/data/review_queue.xlsx`;

function parseCsv(text) {
  const rows = [];
  let row = [];
  let cell = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') {
        cell += '"';
        i += 1;
      } else if (ch === '"') {
        quoted = false;
      } else {
        cell += ch;
      }
    } else if (ch === '"') {
      quoted = true;
    } else if (ch === ",") {
      row.push(cell);
      cell = "";
    } else if (ch === "\n") {
      row.push(cell.replace(/\r$/, ""));
      rows.push(row);
      row = [];
      cell = "";
    } else {
      cell += ch;
    }
  }
  if (cell.length || row.length) {
    row.push(cell.replace(/\r$/, ""));
    rows.push(row);
  }
  return rows;
}

function csvCell(value) {
  const text = value == null ? "" : String(value);
  return /[",\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}

const sourceText = await fs.readFile(csvPath, "utf8");
const parsed = parseCsv(sourceText);
if (parsed.length < 1) throw new Error("review_queue.csv 没有表头");
const rawHeader = parsed[0].map((value) => value.replace(/^\uFEFF/, ""));
const index = Object.fromEntries(rawHeader.map((value, i) => [value, i]));
const required = ["candidate_id", "user_decision", "greeting_status", "followup_status"];
for (const key of required) {
  if (index[key] == null) throw new Error(`review_queue.csv 缺少字段: ${key}`);
}

const input = await FileBlob.load(xlsxPath);
const workbook = await SpreadsheetFile.importXlsx(input);
const sheet = workbook.worksheets.getItem("候选人审核");
const values = sheet.getUsedRange().values || [];
if (values.length < 2) {
  console.log("Excel 没有可同步的候选人行。");
  process.exit(0);
}
const excelHeader = values[0].map((value) => String(value ?? "").trim());
const excelIndex = Object.fromEntries(excelHeader.map((value, i) => [value, i]));
const requiredExcel = ["候选人姓名", "用户决定", "打招呼状态", "跟随话术状态"];
for (const key of requiredExcel) {
  if (excelIndex[key] == null) throw new Error(`Excel 缺少列: ${key}`);
}

const decisionMap = { "待确认": "", "确定": "合适", "合适": "合适", "不合适": "不合适" };
const greetingMap = {
  "未处理": "NOT_READY",
  "待人工发送": "MANUAL_APPROVAL_REQUIRED",
  "待人工确认": "MANUAL_APPROVAL_REQUIRED",
  "已发送": "CONFIRMED_SENT",
  "已确认发送": "CONFIRMED_SENT",
  "未发送": "NOT_SENT",
  "待复核": "BLOCKED_REVIEW",
};
const followupMap = {
  "未处理": "NOT_READY",
  "未配置": "NOT_CONFIGURED",
  "待人工发送": "DRAFT_READY",
  "草稿待发送": "DRAFT_READY",
  "已发送": "CONFIRMED_SENT",
  "已确认发送": "CONFIRMED_SENT",
  "未发送": "NOT_SENT",
  "待复核": "BLOCKED_REVIEW",
};
const byName = new Map();
for (let rowIndex = 1; rowIndex < values.length; rowIndex += 1) {
  const row = values[rowIndex];
  const candidateName = String(row[excelIndex["候选人姓名"]] ?? "").trim();
  if (!candidateName) continue;
  byName.set(candidateName, row);
}

let updated = 0;
for (let rowIndex = 1; rowIndex < parsed.length; rowIndex += 1) {
  const row = parsed[rowIndex];
  const candidateName = String(row[index.candidate_name] ?? "").trim();
  const excelRow = byName.get(candidateName);
  if (!excelRow) continue;
  const decision = String(excelRow[excelIndex["用户决定"]] ?? "").trim();
  const greeting = String(excelRow[excelIndex["打招呼状态"]] ?? "").trim();
  const followup = String(excelRow[excelIndex["跟随话术状态"]] ?? "").trim();
  const nextDecision = decisionMap[decision];
  const nextGreeting = greetingMap[greeting];
  const nextFollowup = followupMap[followup];
  let changed = false;
  if (nextDecision !== undefined && row[index.user_decision] !== nextDecision) {
    row[index.user_decision] = nextDecision;
    changed = true;
  }
  if (nextGreeting !== undefined && row[index.greeting_status] !== nextGreeting) {
    row[index.greeting_status] = nextGreeting;
    changed = true;
  }
  if (nextFollowup !== undefined && row[index.followup_status] !== nextFollowup) {
    row[index.followup_status] = nextFollowup;
    changed = true;
  }
  if (changed) updated += 1;
}

let outputPath = csvPath;
if (updated > 0) {
  const csv = [rawHeader, ...parsed.slice(1)].map((row) => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
  try {
    await fs.writeFile(csvPath, "\uFEFF" + csv, "utf8");
  } catch (error) {
    if (!error || !["EBUSY", "EPERM", "EACCES"].includes(error.code)) throw error;
    outputPath = pendingCsvPath;
    await fs.writeFile(pendingCsvPath, "\uFEFF" + csv, "utf8");
  }
}
console.log(`已从 Excel 同步 ${updated} 条候选人记录到 ${outputPath}。`);

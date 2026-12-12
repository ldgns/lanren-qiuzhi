import fs from "node:fs/promises";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { Workbook, SpreadsheetFile } from "@oai/artifact-tool";

const projectDir = dirname(dirname(fileURLToPath(import.meta.url)));
const defaultCsvPath = `${projectDir}/data/review_queue.csv`;
const pendingCsvPath = `${projectDir}/data/review_queue_pending.csv`;
let csvPath = defaultCsvPath;
try {
  const [defaultStat, pendingStat] = await Promise.all([
    fs.stat(defaultCsvPath),
    fs.stat(pendingCsvPath),
  ]);
  if (pendingStat.mtimeMs > defaultStat.mtimeMs) csvPath = pendingCsvPath;
} catch {
  // Use the normal queue when no newer locked-file fallback exists.
}
const outputPath = `${projectDir}/data/review_queue.xlsx`;
const previewPath = `${projectDir}/data/review_queue_preview.png`;

const csvText = await fs.readFile(csvPath, "utf8");
const sourceBook = await Workbook.fromCSV(csvText, { sheetName: "源数据" });
const sourceSheet = sourceBook.worksheets.getItemAt(0);
const sourceValues = sourceSheet.getUsedRange().values;
const sourceHeader = sourceValues[0] || [];
const sourceRows = sourceValues.slice(1);
const sourceIndex = Object.fromEntries(
  sourceHeader.map((value, index) => [String(value).replace(/^\uFEFF/, ""), index])
);

const headers = [
  "记录时间", "候选人姓名", "卡片筛选", "详情判断", "判断依据",
  "匹配证据", "不足", "AI 判定", "AI 依据", "AI 证据", "AI 待确认",
  "参与期望度", "用户决定", "打招呼状态", "跟随话术状态",
];
const aiLabels = { PASS: "AI 通过", REVIEW: "AI 待复核", REJECT: "AI 不匹配" };
const cardLabels = {
  OPEN_DETAIL: "打开详情",
  SKIP_CARD: "卡片跳过",
  SKIP_COLLEAGUE_CONTACT: "同事沟通跳过",
};
const detailLabels = { PASS: "通过初筛", REVIEW: "人工复核", REJECT: "不匹配" };
const greetingLabels = {
  NOT_READY: "未处理",
  MANUAL_APPROVAL_REQUIRED: "待人工发送",
  CONFIRMED_SENT: "已发送",
  NOT_SENT: "未发送",
  BLOCKED_REVIEW: "待复核",
};
const followupLabels = {
  NOT_READY: "未处理",
  NOT_CONFIGURED: "未配置",
  DRAFT_READY: "待人工发送",
  MANUAL_APPROVAL_REQUIRED: "待人工发送",
  CONFIRMED_SENT: "已发送",
  NOT_SENT: "未发送",
  BLOCKED_REVIEW: "待复核",
};

function participationExpectation(detailDecision, evidence) {
  if (detailDecision === "REVIEW") return "待确认";
  if (detailDecision === "REJECT") return "较低";
  if (/明确期望兼职|可兼职|项目合作|远程|灵活/.test(evidence)) return "较高";
  return "中等";
}

function decisionLabel(raw) {
  const value = String(raw ?? "").trim();
  if (["合适", "适合", "通过", "同意", "确定", "yes", "y", "approve", "approved"].includes(value)) {
    return "确定";
  }
  if (["不合适", "不通过", "reject", "no", "n"].includes(value.toLowerCase())) {
    return "不合适";
  }
  return "待确认";
}

const rows = sourceRows.map((row) => {
  const detailDecision = String(row[sourceIndex.detail_decision] ?? "");
  const evidence = String(row[sourceIndex.evidence] ?? "");
  return [
    // CSV timestamps carry the local +08:00 offset. artifact-tool normalizes
    // imported ISO dates to UTC, so shift the display value back to local time.
    row[sourceIndex.timestamp] instanceof Date
      ? new Date(row[sourceIndex.timestamp].getTime() + (8 * 60 * 60 * 1000))
      : typeof row[sourceIndex.timestamp] === "number"
        ? row[sourceIndex.timestamp] + (8 / 24)
        : row[sourceIndex.timestamp] ?? "",
    row[sourceIndex.candidate_name] ?? "",
    cardLabels[row[sourceIndex.card_decision]] || row[sourceIndex.card_decision] || "",
    detailLabels[detailDecision] || detailDecision || "",
    row[sourceIndex.reason] ?? "",
    evidence,
    row[sourceIndex.missing] ?? "",
    aiLabels[row[sourceIndex.ai_decision]] || row[sourceIndex.ai_decision] || "未评估",
    row[sourceIndex.ai_reason] ?? "",
    row[sourceIndex.ai_evidence] ?? "",
    row[sourceIndex.ai_missing] ?? "",
    participationExpectation(detailDecision, evidence),
    decisionLabel(row[sourceIndex.user_decision]),
    greetingLabels[row[sourceIndex.greeting_status]] || row[sourceIndex.greeting_status] || "未处理",
    followupLabels[row[sourceIndex.followup_status]] || row[sourceIndex.followup_status] || "未处理",
  ];
});

const workbook = Workbook.create();
const sheet = workbook.worksheets.add("候选人审核");
sheet.showGridLines = false;
const lastRow = Math.max(1, rows.length + 1);
sheet.getRange(`A1:O${lastRow}`).values = [headers, ...rows];

const used = sheet.getRange(`A1:O${lastRow}`);
const header = sheet.getRange("A1:O1");
const body = rows.length ? sheet.getRange(`A2:O${lastRow}`) : null;
used.format.font = { name: "Arial", size: 10, color: "#1F2937" };
used.format.verticalAlignment = "center";
used.format.wrapText = true;
header.format = {
  fill: "#1F4E78",
  font: { name: "Arial", size: 10, bold: true, color: "#FFFFFF" },
  horizontalAlignment: "center",
  verticalAlignment: "center",
  wrapText: true,
  borders: { preset: "all", style: "thin", color: "#D9E2F3" },
};
if (body) {
  body.format.borders = { preset: "all", style: "thin", color: "#E5E7EB" };
  body.format.verticalAlignment = "center";
  body.format.wrapText = true;
}
header.format.rowHeight = 30;
if (body) body.format.rowHeight = 42;

const widths = {
  A: 20, B: 14, C: 12, D: 12, E: 34, F: 40, G: 34, H: 12,
  I: 34, J: 40, K: 30, L: 16, M: 14, N: 18, O: 18,
};
for (const [column, width] of Object.entries(widths)) {
  sheet.getRange(`${column}1:${column}${lastRow}`).format.columnWidth = width;
}
sheet.getRange(`M2:O${Math.max(2, lastRow)}`).format.horizontalAlignment = "center";
sheet.getRange(`A2:A${Math.max(2, lastRow)}`).format.numberFormat = "yyyy-mm-dd hh:mm";

if (rows.length) {
  sheet.getRange(`M2:M${lastRow}`).dataValidation = {
    rule: { type: "list", values: ["待确认", "确定", "不合适"] },
  };
  sheet.getRange(`N2:N${lastRow}`).dataValidation = {
    rule: { type: "list", values: ["未处理", "待人工发送", "已发送", "未发送", "待复核"] },
  };
  sheet.getRange(`O2:O${lastRow}`).dataValidation = {
    rule: { type: "list", values: ["未处理", "待人工发送", "已发送", "未发送", "未配置", "待复核"] },
  };
  sheet.getRange(`M2:M${lastRow}`).conditionalFormats.add("containsText", { text: "确定", format: { fill: "#DCFCE7", font: { color: "#166534", bold: true } } });
  sheet.getRange(`M2:M${lastRow}`).conditionalFormats.add("containsText", { text: "不合适", format: { fill: "#FEE2E2", font: { color: "#991B1B", bold: true } } });
  sheet.getRange(`M2:M${lastRow}`).conditionalFormats.add("containsText", { text: "待确认", format: { fill: "#FEF3C7", font: { color: "#92400E" } } });
  const table = sheet.tables.add(`A1:O${lastRow}`, true, "ReviewQueue");
  table.style = "TableStyleMedium2";
  table.showFilterButton = true;
  table.showBandedColumns = false;
}
sheet.freezePanes.freezeRows(1);

sheet.getRange("Q1:T1").merge();
sheet.getRange("Q1").values = [["填写说明"]];
sheet.getRange("Q1:T1").format = {
  fill: "#E8F0F8",
  font: { name: "Arial", size: 11, bold: true, color: "#1F4E78" },
  horizontalAlignment: "left",
  verticalAlignment: "center",
};
sheet.getRange("Q2:T6").merge(true);
sheet.getRange("Q2:Q6").values = [
  ["“用户决定”下拉选择：待确认、确定或不合适。"],
  ["只有选择“确定”的候选人才会进入人工复核流程。"],
  ["“不足”记录还需要进一步核对的信息。"],
  ["“参与期望度”根据简历内容推测，候选人的实际意愿需在沟通时确认。"],
  ["“AI 判定”等四列展示复核结论、理由和证据，供你选择后续操作。"],
];
sheet.getRange("Q2:T6").format = {
  fill: "#F8FAFC",
  font: { name: "Arial", size: 10, color: "#475569" },
  wrapText: true,
  verticalAlignment: "center",
  borders: { preset: "outside", style: "thin", color: "#CBD5E1" },
};
for (const column of ["Q", "R", "S", "T"]) {
  sheet.getRange(`${column}1:${column}6`).format.columnWidth = 18;
}
sheet.getRange("Q2:T6").format.rowHeight = 26;

workbook.recalculate();
const inspect = await workbook.inspect({
  kind: "table",
  sheetId: "候选人审核",
  range: `A1:O${Math.min(lastRow, 8)}`,
  include: "values",
  tableMaxRows: 8,
  tableMaxCols: 15,
  maxChars: 10000,
});
const preview = await workbook.render({ sheetName: "候选人审核", range: "A1:T8", scale: 1, format: "png" });
await fs.writeFile(previewPath, new Uint8Array(await preview.arrayBuffer()));
const output = await SpreadsheetFile.exportXlsx(workbook);
await output.save(outputPath);
console.log(JSON.stringify({ outputPath, previewPath, rowCount: rows.length, inspect: inspect.ndjson }));

"use strict";

const copy = {
  en: {
    submitTitle: "Number a PDF", file: "Score PDF", pages: "Pages (optional)",
    pagesHelp: "Separate page numbers with commas. Leave blank for all pages.",
    start: "Start numbering", jobsTitle: "Jobs", empty: "No submitted jobs.",
    uploading: "Uploading PDF…", submitted: "Job submitted", queued: "Queued",
    running: "Processing", succeeded: "Numbered PDF ready · Review available",
    review_required: "Numbered PDF ready · Review required", failed: "Failed",
    interrupted: "Interrupted · Select the PDF again to submit a new job",
    open: "Open numbered PDF", download: "Download", review: "Open correction GUI",
    listError: "Could not load jobs. Reconnecting…",
    requestError: "Could not submit the job", fileError: "Choose a non-empty PDF within 256 MiB",
    pagesError: "Enter positive page numbers separated by commas", busy: "Wait for a job to finish",
    page: "Work page",
    step: "Step", remaining: "Remaining steps", noRemaining: "Final step",
    unknownSteps: "Remaining steps unavailable", overall: "Estimated overall progress",
    noOverall: "Overall progress unavailable", elapsed: "Elapsed",
    stageFinished: "Stage completion received",
    eta: "Estimated time left", etaUnknown: "Time left unavailable",
    lastEvent: "Last engine update", noEvent: "Waiting for the first engine update",
    queuePosition: "Queue position", waiting: "Time in queue",
    startEta: "Estimated time until start", startUnknown: "Start time unavailable",
    imagesReady: "Score images prepared",
    sourcePages: (done, total) =>
      "Page analysis " + done + " of " + total + " done; score detection has further work",
    aboutMinutes: n => "about " + n + " min",
    compile: "The first GPU run may spend additional time compiling kernels.",
    quiet: "Time since an update alone cannot tell whether work is advancing.",
    underMinute: "under 1 min",
    estimateRange: (lo, hi) => lo ? lo + "–" + hi + " min" : "under 1 min to about " + hi + " min",
    warning: "Warning",
    diagnostics: "Diagnostics saved in the results folder:",
    diagnosticsHelp: "See “Investigate a failed job” in the user guide.",
    noDiagnostics: "No diagnostic file was saved for this job. Check the launcher terminal output.",
    stages: {
      job: "Starting job", input_validation: "Checking input", pdf_render: "Rendering PDF",
      score_detection: "Detecting score features", measure_construction: "Building measures",
      measure_number_recognition: "Reading measure counts", correction_application: "Applying corrections",
      numbering: "Assigning measure numbers", artifact_materialization: "Preparing results",
      local_publication: "Publishing results",
    },
    errors: {
      input_pdf_invalid: "The PDF could not be read.",
      input_pdf_encrypted: "Password-protected PDFs are unsupported.",
      request_page_out_of_range: "The selected page is outside the PDF.",
      invalid_saved_result: "The saved result could not be verified.",
      local_job_failed: "No result was published. Check the launcher log.",
      annotated_pdf_partial_pages_unsupported: "Annotated PDFs require all pages in their original order.",
      annotated_pdf_embedded_files_unsupported: "Annotated PDFs with embedded files are unsupported.",
      annotated_pdf_geometry_unsupported: "Annotated PDFs must have zero page rotation and standard page origin.",
      annotated_pdf_links_unsupported: "Annotated PDFs with interactive links are unsupported.",
      annotated_pdf_annotation_type_unsupported: "The PDF contains an unsupported annotation type.",
      annotated_pdf_render_limit_exceeded: "A page or annotation exceeds the annotated PDF size limit.",
      number_placement_blocked: "Could not find safe space to place measure numbers without overlapping annotations or score ink."
    },
  },
  ja: {
    submitTitle: "PDFに小節番号を付ける", file: "楽譜PDF", pages: "対象ページ（任意）",
    pagesHelp: "ページ番号をカンマで区切ります。空欄の場合は全ページを処理します。",
    start: "番号付けを開始", jobsTitle: "ジョブ一覧", empty: "投入済みのジョブはありません。",
    uploading: "PDFを送信中…", submitted: "ジョブを受け付けました", queued: "処理待ち",
    running: "処理中", succeeded: "番号付きPDFを取得できます · 補正可能",
    review_required: "番号付きPDFを取得できます · 要確認", failed: "失敗",
    interrupted: "中断 · PDFを選び直すと新しいジョブを開始できます",
    open: "番号付きPDFを開く", download: "ダウンロード", review: "補正GUIを開く",
    listError: "ジョブ一覧を取得できません。再接続しています…",
    requestError: "ジョブを送信できませんでした", fileError: "256 MiB以下の空でないPDFを選択してください",
    pagesError: "正のページ番号をカンマで区切って入力してください", busy: "実行中のジョブが終わるまでお待ちください",
    page: "工程内ページ",
    step: "工程", remaining: "残りの工程", noRemaining: "最終工程",
    unknownSteps: "残りの工程は不明", overall: "全体進捗の目安",
    noOverall: "全体進捗は算出できません", elapsed: "経過時間",
    stageFinished: "工程の終了通知を受信",
    eta: "推定残り時間", etaUnknown: "残り時間は推定できません",
    lastEvent: "最終エンジン通知から", noEvent: "エンジンの最初の通知を待っています",
    queuePosition: "待機順", waiting: "待機時間",
    startEta: "開始までの目安", startUnknown: "開始時間は推定できません",
    imagesReady: "楽譜画像の準備が完了",
    sourcePages: (done, total) =>
      "ページごとの解析 " + done + " / " + total + "ページ完了（楽譜の認識には後続の処理があります）",
    aboutMinutes: n => "約" + n + "分",
    compile: "GPU の初回実行は、カーネルのコンパイルに時間がかかる場合があります。",
    quiet: "通知の間隔だけでは処理が進んでいるか判断できません。",
    underMinute: "1分未満",
    estimateRange: (lo, hi) => lo ? lo + "〜" + hi + "分" : "1分未満〜約" + hi + "分",
    warning: "警告",
    diagnostics: "診断情報の保存先（結果フォルダー内）：",
    diagnosticsHelp: "確認方法はユーザーガイドの「失敗したジョブを調べる」を参照してください。",
    noDiagnostics: "このジョブの診断ファイルは保存されていません。起動した端末の出力を確認してください。",
    stages: {
      job: "開始処理", input_validation: "入力を検証", pdf_render: "PDFを画像化",
      score_detection: "楽譜を認識", measure_construction: "小節を構成",
      measure_number_recognition: "小節数を読み取り", correction_application: "補正を適用",
      numbering: "小節番号を付与", artifact_materialization: "結果を準備",
      local_publication: "結果を公開",
    },
    errors: {
      input_pdf_invalid: "PDFを読み込めませんでした。",
      input_pdf_encrypted: "パスワード付きPDFには対応していません。",
      request_page_out_of_range: "指定したページがPDFにありません。",
      invalid_saved_result: "保存済みの結果を検証できませんでした。",
      local_job_failed: "結果を公開できませんでした。起動ログを確認してください。",
      annotated_pdf_partial_pages_unsupported: "書き込み入りPDFは、全ページを元の順番どおりに指定する必要があります。",
      annotated_pdf_embedded_files_unsupported: "埋め込みファイルを含む書き込み入りPDFには対応していません。",
      annotated_pdf_geometry_unsupported: "書き込み入りPDFは、ページ回転が0で標準原点である必要があります。",
      annotated_pdf_links_unsupported: "対話型リンクを含む書き込み入りPDFには対応していません。",
      annotated_pdf_annotation_type_unsupported: "書き込み入りPDFに未対応の注釈種類が含まれています。",
      annotated_pdf_render_limit_exceeded: "ページまたは注釈が、書き込み入りPDFの描画サイズ上限を超えています。",
      number_placement_blocked: "書き込みや楽譜の印刷と重ならない安全な小節番号の配置場所が見つかりませんでした。"
    },
  },
};

const byId = id => document.getElementById(id);
let language = localStorage.getItem("pdfscore-job-language") || (navigator.language.startsWith("ja") ? "ja" : "en");
let jobs = [];
let rendered = "";
const timingNodes = new Map();
let submissionStatus = "";
let submissionJobId = "";
let submissionError = "";
const words = () => copy[language] || copy.en;

function duration(seconds) {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const remainder = seconds % 60;
  return [hours, minutes, remainder].map(value => String(value).padStart(2, "0")).join(":");
}

function estimateTime([lower, upper], text) {
  if (upper < 60) return text.underMinute;
  const lo = Math.floor(lower / 60);
  const hi = Math.ceil(upper / 60);
  return lo === hi ? text.aboutMinutes(hi) : text.estimateRange(lo, hi);
}

function updateTiming(text) {
  for (const job of jobs) {
    const node = timingNodes.get(job.id);
    if (!node) continue;
    const activity = job.activity;
    const parts = activity
      ? [
          text.elapsed + " " + duration(activity.elapsed_seconds),
          activity.remaining_seconds == null ? text.etaUnknown : text.eta + " " + estimateTime(activity.remaining_seconds, text),
          activity.last_event_seconds == null ? text.noEvent : text.lastEvent + " " + duration(activity.last_event_seconds),
        ]
      : [
          text.waiting + " " + duration(job.waiting_seconds),
          job.start_remaining_seconds == null ? text.startUnknown : text.startEta + " " + estimateTime(job.start_remaining_seconds, text),
        ];
    if (activity?.last_event_seconds >= 60) parts.push(text.quiet);
    const value = parts.join(" · ");
    if (node.textContent !== value) node.textContent = value;
  }
}

function showActivity(row, job, text) {
  const activity = job.activity;
  if (activity) {
    const remaining = document.createElement("p");
    remaining.className = "job-detail";
    const stages = activity.remaining_stages;
    remaining.textContent = stages == null ? text.unknownSteps : stages.length
      ? text.remaining + " · " + stages.map(stage => text.stages[stage] || stage).join(" → ")
      : text.noRemaining;
    const overall = document.createElement("p");
    overall.className = "job-detail";
    if (activity.overall_fraction == null) {
      overall.textContent = text.noOverall;
    } else {
      const percent = Math.floor(activity.overall_fraction * 100);
      overall.textContent = text.overall + " " + percent + "%";
      const bar = document.createElement("progress");
      bar.setAttribute("aria-label", text.overall);
      bar.max = 100;
      bar.value = percent;
      overall.append(bar);
    }
    row.append(remaining, overall);
    if (activity.stage_id === "score_detection" && !activity.detection_images_ready && activity.overall_fraction == null) {
      const compile = document.createElement("p");
      compile.className = "job-detail";
      compile.textContent = text.compile;
      row.append(compile);
    }
  }
  if (activity || job.queue_position) {
    const timing = document.createElement("p");
    timing.className = "job-detail job-timing";
    row.append(timing);
    timingNodes.set(job.id, timing);
  }
}

function render() {
  const text = words();
  document.documentElement.lang = language;
  document.querySelectorAll("[data-copy]").forEach(node => { node.textContent = text[node.dataset.copy]; });
  byId("language").textContent = language === "ja" ? "English" : "日本語";
  byId("submission-status").textContent = submissionJobId
    ? text.submitted + " · " + submissionJobId : text[submissionStatus] || "";
  byId("submission-error").textContent = text[submissionError] || "";
  // Elapsed times and countdowns change on every poll. Keep controls and focus intact.
  const snapshot = JSON.stringify([language, jobs], (key, value) =>
    key.endsWith("_seconds") ? undefined : value);
  if (snapshot === rendered) {
    updateTiming(text);
    return;
  }
  rendered = snapshot;
  timingNodes.clear();

  const rows = jobs.map(job => {
    const row = document.createElement("li");
    const name = document.createElement("strong");
    name.textContent = job.filename;
    const identity = document.createElement("small");
    identity.textContent = job.id;
    const status = document.createElement("p");
    status.textContent = text[job.status] || job.status;
    if (job.queue_position) status.textContent += " · " + text.queuePosition + " " + job.queue_position;
    if (job.activity) {
      const {stage_id, stage_number, stage_count} = job.activity;
      const step = stage_number == null ? "" : text.step + " " + stage_number + "/" + stage_count + " ";
      status.textContent += " · " + step + (text.stages[stage_id] || stage_id);
      if (job.activity.detection_images_ready) status.textContent += " · " + text.imagesReady;
    }
    if (job.activity?.detection_source_pages && job.progress) {
      status.textContent += " · " + text.sourcePages(job.progress.completed_units, job.progress.total_units);
    } else if (job.progress) {
      const {kind, stage_id, page_number, completed_units, total_units, unit} = job.progress;
      if (kind === "stage_completed" && stage_id !== "artifact_materialization") status.textContent += " · " + text.stageFinished;
      if (page_number) status.textContent += " · " + text.page + " " + page_number;
      if (unit === "page" && total_units) status.textContent += " · " + completed_units + " / " + total_units;
    }
    if (job.error) {
      const {code} = job.error;
      status.textContent += " · " + (text.errors[code] || code);
    }
    row.append(name, identity, status);
    showActivity(row, job, text);
    if (job.status === "failed") {
      const diagnostics = document.createElement("p");
      const saved = (job.diagnostics || []).map(item => job.id + "/" + item);
      diagnostics.textContent = saved.length
        ? text.diagnostics + " " + saved.join(", ") + " — " + text.diagnosticsHelp
        : text.noDiagnostics;
      row.append(diagnostics);
    }
    for (const message of job.warnings || []) {
      const warning = document.createElement("p");
      warning.setAttribute("role", "alert");
      warning.textContent = text.warning + " · " + message;
      row.append(warning);
    }
    if (job.pdf) {
      const open = document.createElement("a");
      open.href = job.pdf;
      open.target = "_blank";
      open.rel = "noopener";
      open.textContent = text.open;
      const download = document.createElement("a");
      download.href = job.pdf;
      download.download = "";
      download.textContent = text.download;
      const review = document.createElement("a");
      review.href = job.review;
      review.textContent = text.review;
      row.append(open, download, review);
    }
    return row;
  });
  byId("jobs").replaceChildren(...rows);
  updateTiming(text);
  byId("no-jobs").hidden = jobs.length !== 0;
}

async function poll() {
  try {
    const response = await fetch("/api/jobs");
    if (!response.ok) throw new Error();
    jobs = (await response.json()).jobs;
    byId("list-error").textContent = "";
    render();
  } catch {
    byId("list-error").textContent = words().listError;
  } finally {
    setTimeout(poll, 1000);
  }
}

byId("language").addEventListener("click", () => {
  language = language === "ja" ? "en" : "ja";
  localStorage.setItem("pdfscore-job-language", language);
  render();
});

byId("submit-job").addEventListener("submit", async event => {
  event.preventDefault();
  const file = byId("pdf").files[0];
  const pages = byId("pages").value.trim();
  submissionStatus = "";
  submissionJobId = "";
  submissionError = !file?.size || file.size > 256 * 1024 * 1024 || !/\.pdf$/i.test(file.name) ? "fileError" : "";
  if (pages && !pages.split(",").every(page => /^[1-9][0-9]{0,8}$/.test(page.trim()))) {
    submissionError = "pagesError";
  }
  render();
  if (submissionError) return;
  submissionStatus = "uploading";
  byId("start").disabled = true;
  render();
  try {
    const response = await fetch("/api/jobs", {
      method: "POST", body: file,
      headers: {"Content-Type": "application/pdf", "X-PDF-Name": encodeURIComponent(file.name), "X-PDF-Pages": pages},
    });
    if (!response.ok) {
      submissionStatus = "";
      submissionError = ({400: "pagesError", 409: "busy", 413: "fileError"})[response.status] || "requestError";
    } else {
      const {id} = await response.json();
      if (!/^job-[0-9a-f]{12,32}$/.test(id)) throw new Error("Unexpected job ID");
      submissionJobId = id;
      submissionStatus = "submitted";
      event.target.reset();
    }
  } catch {
    submissionStatus = "";
    submissionError = "requestError";
  } finally {
    byId("start").disabled = false;
    render();
  }
});

render();
poll();

"use strict";

Object.assign(state, {
  jobId: $("results-page").dataset.jobId, selectedJob: null, submitting: false,
  page: 1, pageSize: 12, frameDrafts: new Map(), expandedFrames: new Set(),
  storyboardView: "list", frameIndex: 0,
  frameReferenceDrafts: new Map(), frameSubmissions: new Map(),
  storyboardSignature: "", storyboardCards: new Map(), planSignature: "", linksSignature: "", videoSignature: "",
  player: null, pollTimer: null, pollFailures: 0, jobRevision: 0,
  resultTab: null, lastVideoOperation: null, segmentPage: 1, segmentPageSize: 6, segmentCards: new Map(),
  segmentDrafts: new Map(), expandedSegments: new Set(), segmentSubmissions: new Map(), segmentRewrites: new Map(), segmentJobId: null,
});

function canGenerateVideo(job) {
  if (!job?.can_continue || !["succeeded", "paused", "stopped"].includes(job.status) || !job.review?.version) return false;
  const frames = job.storyboard || [];
  return job.review.kind === "script" || (frames.length === job.review.total && frames.every((frame) => frame.url));
}

function renderResultActions() {
  const job = state.selectedJob;
  if (!job) return;
  const locked = state.submitting || running(job);
  $("resume-job").disabled = locked || (job.can_resume_video === false && job.recovery_action !== "retrieve_only");
  $("continue-job").disabled = locked || !canGenerateVideo(job);
  $("assemble-job").disabled = locked || !job.can_assemble;
  $("rewrite-missing-prompts").disabled = locked || !job.can_rewrite_prompts || !(job.missing_h3_count > 0);
  $("rewrite-all-prompts").disabled = locked || !job.can_rewrite_prompts || !(job.segments?.length > 0);
  document.querySelectorAll(".regenerate-segment").forEach((button) => {
    button.disabled = locked || button.dataset.enabled !== "true";
  });
  document.querySelectorAll(".segment-control").forEach((control) => { if (control.dataset.composing !== "true") control.disabled = locked || control.dataset.enabled !== "true"; });
  document.querySelectorAll(".regenerate-frame").forEach((button) => {
    button.disabled = locked || button.dataset.enabled !== "true";
  });
  document.querySelectorAll(".unlock-frame").forEach((button) => {
    button.disabled = locked || button.dataset.enabled !== "true";
  });
  document.querySelectorAll(".frame-unlock-confirm").forEach((checkbox) => {
    checkbox.disabled = locked;
  });
  document.querySelectorAll(".frame-reference-action").forEach((control) => {
    control.disabled = locked || control.dataset.enabled !== "true";
  });
  document.querySelectorAll(".frame-prompt").forEach((editor) => { editor.disabled = locked; });
}

function renderStoryboard(job) {
  const frames = job.storyboard || [];
  for (const frame of frames) {
    const submitted = state.frameSubmissions.get(frame.key);
    if (!submitted || job.status !== "succeeded" || frame.version === submitted.version) continue;
    const paths = (frame.references || []).filter((reference) => reference.kind === "character").map((reference) => reference.path);
    if (frame.prompt !== submitted.prompt || JSON.stringify(paths) !== JSON.stringify(submitted.character_reference_paths)) continue;
    if (state.frameDrafts.get(frame.key)?.trim() === submitted.prompt) state.frameDrafts.delete(frame.key);
    if (JSON.stringify(frameCharacterReferences(frame).map((reference) => reference.path)) === JSON.stringify(paths)) state.frameReferenceDrafts.delete(frame.key);
    state.frameSubmissions.delete(frame.key);
  }
  $("storyboard-section").hidden = job.review?.kind !== "frames";
  const pages = Math.max(1, Math.ceil(frames.length / state.pageSize));
  state.page = Math.max(1, Math.min(state.page, pages));
  state.frameIndex = Math.max(0, Math.min(state.frameIndex, frames.length - 1));
  const carousel = state.storyboardView === "carousel";
  const visible = carousel ? frames.slice(state.frameIndex, state.frameIndex + 1)
    : frames.slice((state.page - 1) * state.pageSize, state.page * state.pageSize);
  for (const view of ["list", "carousel"]) {
    $(`storyboard-view-${view}`).setAttribute("aria-pressed", String(state.storyboardView === view));
  }
  $("review-page-hint").textContent = t(carousel ? "reviewCarouselHint" : "reviewPageHint");
  $("storyboard-cards").className = carousel ? "storyboard-carousel" : "storyboard-grid";
  $("page-pagination").hidden = carousel;
  $("page-label").textContent = t("reviewPageLabel", { page: state.page, pages, count: frames.length });
  renderPagination("page", state.page, pages);
  $("frame-navigation").hidden = !carousel || !frames.length;
  $("frame-position").textContent = t("framePosition", { index: frames.length ? state.frameIndex + 1 : 0, count: frames.length });
  $("frame-previous").disabled = state.frameIndex <= 0;
  $("frame-next").disabled = state.frameIndex >= frames.length - 1;
  $("review-empty").hidden = visible.length > 0;
  $("review-empty").textContent = t("framesNotReady");
  const signature = JSON.stringify([visible, job.character_references, job.status, state.language, state.page, state.storyboardView, state.frameIndex]);
  if (state.storyboardSignature === signature) return;
  state.storyboardSignature = signature;
  const container = $("storyboard-cards");
  const nextCards = visible.map((frame) => {
    const cardSignature = JSON.stringify([job.id, frame, job.character_references, Boolean(running(job)), Boolean(job.demo), state.language, carousel]);
    const cached = state.storyboardCards.get(frame.key);
    if (cached && cached.signature === cardSignature) return cached.node;
    const node = createStoryboardCard(frame, job, carousel);
    state.storyboardCards.set(frame.key, { node, signature: cardSignature });
    return node;
  });
  for (const key of [...state.storyboardCards.keys()]) {
    if (!visible.some((frame) => frame.key === key)) state.storyboardCards.delete(key);
  }
  if (typeof container.replaceChild === "function" && container.children.length === nextCards.length) {
    nextCards.forEach((node, idx) => {
      if (container.children[idx] !== node) container.replaceChild(node, container.children[idx]);
    });
  } else {
    container.replaceChildren(...nextCards);
  }
}

function createStoryboardCard(frame, job, carousel) {
  const card = element("article", "storyboard-card");
  const heading = element("div", "label-heading");
  const name = t("frameTitle", { segment: frame.segment, shot: frame.shot });
  heading.append(element("h3", "", name));
  const body = element("div", "storyboard-card-body");
  const media = element("div", "storyboard-media");
  const information = element("div", "storyboard-info");
  body.append(media, information);
  card.append(heading, body);
  if (frame.url) {
    const link = element("a", "storyboard-preview");
    link.href = frame.url;
    link.target = "_blank";
    link.rel = "noopener";
    const image = element("img");
    image.src = frame.url;
    image.loading = carousel ? "eager" : "lazy";
    image.alt = name;
    link.append(image);
    media.append(link);
  } else media.append(element("p", "frame-placeholder hint", t("frameWaiting")));
  if (frame.error || (!running(job) && (frame.submission_unknown || frame.task_pending))) {
    const failureMessage = t(frame.submission_unknown ? "frameSubmissionUnknown" : frame.task_pending ? "frameTaskPending" : frame.moderation_failed ? "frameModerationFailed" : "frameGenerationFailed");
    if (!frame.url) media.replaceChildren(element("p", "frame-placeholder hint", failureMessage));
    information.append(element("p", "hint", failureMessage));
    if (frame.error) information.append(element("p", "hint", t("frameGenerationReason", { reason: frame.error })));
  }
  if (frame.submission_unknown) {
    const recovery = element("div", "notice warning frame-unlock-box");
    const confirmLabel = element("label", "checkbox-field");
    const confirmBox = element("input", "frame-unlock-confirm");
    confirmBox.type = "checkbox";
    confirmBox.checked = false;
    confirmBox.disabled = running(job);
    confirmLabel.append(confirmBox, element("span", "", t("frameUnlockConfirm")));
    const unlockButton = element("button", "button secondary unlock-frame", t("frameUnlockAction"));
    unlockButton.type = "button";
    unlockButton.dataset.enabled = "false";
    unlockButton.disabled = true;
    confirmBox.addEventListener("change", () => {
      const enabled = Boolean(confirmBox.checked) && Boolean(frame.unlock_token) && !running(job);
      unlockButton.dataset.enabled = String(enabled);
      unlockButton.disabled = state.submitting || !enabled;
      renderResultActions();
    });
    unlockButton.addEventListener("click", async () => {
      if (unlockButton.disabled || !confirmBox.checked || !frame.unlock_token) return;
      let unlockedFrame = null;
      const updated = await runJobAction(
        `/api/jobs/${encodeURIComponent(job.id)}/frames/${encodeURIComponent(frame.key)}/unlock`,
        { confirmed_not_accepted: true, unlock_token: frame.unlock_token },
        (accepted) => {
          unlockedFrame = (accepted?.storyboard || []).find((item) => item.key === frame.key) || null;
          if (unlockedFrame?.editable || unlockedFrame?.references_editable) {
            state.expandedFrames.add(frame.key);
          }
        },
      );
      if (updated && typeof showMessage === "function") {
        const noticeKey = (unlockedFrame?.editable || unlockedFrame?.references_editable)
          ? "frameUnlockedNotice"
          : "frameUnlockedStillBlockedNotice";
        showMessage(t(noticeKey, { frame: frame.key }));
      }
    });
    recovery.append(confirmLabel, unlockButton, element("p", "hint", t("frameUnlockHint")));
    information.append(recovery);
  }
  const draftNote = element("p", "hint frame-draft-note", t("frameDraftUnapplied"));
  function updateDraftNote() {
    draftNote.hidden = (!state.frameDrafts.has(frame.key) || state.frameDrafts.get(frame.key).trim() === (frame.prompt || "").trim()) && !frameReferencesChanged(frame);
  }
  updateDraftNote();
  const details = element(carousel ? "section" : "details", "frame-editor");
  if (!carousel) details.append(element("summary", "", t("editFramePrompt")));
  let editor;
  function expandEditor() {
    if (editor) return;
    const label = element("label");
    label.append(element("span", "", t("framePromptLabel")));
    editor = element("textarea", "frame-prompt");
    editor.rows = carousel ? 10 : 6;
    editor.value = state.frameDrafts.get(frame.key) ?? frame.prompt;
    editor.addEventListener("input", () => {
      state.frameDrafts.set(frame.key, editor.value);
      updateReferences();
      renderResultActions();
    });
    label.append(editor);
    details.append(label);
    const regenerate = element("button", "button secondary regenerate-frame", t(job.demo ? "regenerateDemo" : "regenerateLive"));
    regenerate.type = "button";
    function updateReferences() {
      regenerate.dataset.enabled = String(frame.references_editable && !running(job) && frameGenerationReferences(frame).every((reference) => reference.url)
        && (!frame.moderation_failed || editor.value.trim() !== (frame.prompt || "").trim()));
      updateDraftNote();
    }
    details.append(createFrameReferenceEditor(frame, updateReferences));
    updateReferences();
    regenerate.addEventListener("click", async () => {
      if (regenerate.disabled) return;
      if (!editor.value.trim()) { showError(t("framePromptRequired")); return; }
      const payload = { prompt: editor.value.trim(), character_reference_paths: frameCharacterReferences(frame).map((reference) => reference.path) };
      state.frameSubmissions.set(frame.key, { ...payload, version: frame.version });
      await runJobAction(`/api/jobs/${encodeURIComponent(job.id)}/frames/${encodeURIComponent(frame.key)}`, payload);
    });
    details.append(regenerate, element("p", "hint", t(job.demo ? "regenerateDemoHint" : "regenerateLiveHint")));
    renderResultActions();
  }
  if (carousel) expandEditor();
  else {
    details.addEventListener("toggle", () => {
      if (details.open) { state.expandedFrames.add(frame.key); expandEditor(); }
      else state.expandedFrames.delete(frame.key);
    });
    if (state.expandedFrames.has(frame.key)) { details.open = true; expandEditor(); }
  }
  information.append(details, draftNote);
  return card;
}

function renderScriptPlan(job) {
  const review = job.review || {};
  $("script-section").hidden = review.kind !== "script";
  const plan = review.plan;
  const signature = JSON.stringify([plan, review.version, state.language]);
  if (signature === state.planSignature) return;
  state.planSignature = signature;
  $("script-plan").replaceChildren();
  if (!plan) return;
  $("script-plan").append(element("h3", "", plan.title), element("p", "hint", t("scriptPlanSummary", { seconds: plan.seconds, count: plan.segments.length })));
  for (const segment of plan.segments) {
    const details = element("details", "script-segment");
    details.append(element("summary", "", t("scriptSegment", { index: segment.idx + 1, start: segment.start, end: segment.end, seconds: segment.seconds, count: segment.shots.length })));
    let expanded = false;
    details.addEventListener("toggle", () => {
      if (!details.open || expanded) return;
      expanded = true;
      for (const shot of segment.shots) {
        const item = element("div", "script-shot");
        item.append(element("strong", "", t("scriptShotTime", { start: shot.start, end: shot.end })));
        for (const field of ["action", "camera", "line"]) {
          if (shot[field]) item.append(element("p", "", t(`script_${field}`, { value: shot[field] })));
        }
        details.append(item);
      }
    });
    $("script-plan").append(details);
  }
}

function renderArtifacts(job) {
  const artifacts = job.artifacts || [];
  const final = artifacts.find((file) => file.kind === "video" && file.role === "final");
  $("final-video-section").hidden = !final;
  $("final-video-version").textContent = t(job.pending_video || job.pending_assembly ? "videoOlderVersion" : "videoCurrentVersion");
  const download = $("download-final-video");
  download.hidden = !final;
  if (final) {
    const url = new URL(final.url, window.location.href);
    url.searchParams.set("download", "1");
    download.href = url.href;
    download.download = final.name;
    download.textContent = t(job.pending_video || job.pending_assembly ? "downloadPreviousFinalVideo" : "downloadFinalVideo");
  } else download.removeAttribute("href");
  const videoSignature = JSON.stringify([final?.url, state.language]);
  if (state.videoSignature !== videoSignature) {
    state.videoSignature = videoSignature;
    state.player?.destroy();
    state.player = null;
    $("final-video").replaceChildren();
    if (final) {
      const video = element("video");
      video.controls = true;
      video.preload = "metadata";
      video.playsInline = true;
      video.src = final.url;
      $("final-video").append(video);
      state.player = createVideoPlayer(video);
      video.addEventListener("play", () => {
        for (const card of state.segmentCards.values()) card.video?.pause();
      });
    }
  }
  const framePaths = new Set((job.storyboard || []).map((frame) => frame.path));
  const downloads = artifacts.filter((file) => !framePaths.has(file.path));
  $("artifact-section").hidden = !downloads.length;
  const signature = JSON.stringify(downloads);
  if (state.linksSignature === signature) return;
  state.linksSignature = signature;
  $("artifact-links").replaceChildren();
  for (const file of downloads) {
    const link = element("a", "artifact-link", file.name);
    link.href = file.url;
    link.target = "_blank";
    link.rel = "noopener";
    link.title = file.path;
    $("artifact-links").append(link);
  }
}

function formatElapsedClock(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return hours > 0 ? `${hours}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
}

function formatLiveProgressParts(progress, segmentNumber = null) {
  const stage = progress.stage || (progress.queued ? "queued" : "running");
  let label = stage === "queued" && progress.queue_position
    ? t("liveProgressQueuedPos", { pos: progress.queue_position })
    : t(`liveStage_${stage}`);
  if (label === `liveStage_${stage}`) label = t("liveStage_running");
  const hasSteps = Number.isFinite(progress.step) && Number.isFinite(progress.max_steps) && progress.max_steps > 0;
  let pct = null;
  if (hasSteps) {
    pct = Math.max(0, Math.min(100, Math.round((progress.step * 100) / progress.max_steps)));
    label = `${label} ${progress.step}/${progress.max_steps} (${pct}%)`;
  }
  if (segmentNumber) label = t("liveProgressSegment", { number: segmentNumber, label });
  const metaParts = [];
  if (progress.node_label) {
    metaParts.push(t("liveProgressNode", { node: progress.node_label }));
  }
  if (Number.isFinite(progress.vram_used_gb) && Number.isFinite(progress.vram_total_gb) && progress.vram_total_gb > 0) {
    metaParts.push(t("liveProgressVram", { used: progress.vram_used_gb.toFixed(1), total: progress.vram_total_gb.toFixed(1) }));
  }
  if (Number.isFinite(progress.elapsed_s)) {
    metaParts.push(t("liveProgressElapsed", { elapsed: formatElapsedClock(progress.elapsed_s) }));
  }
  return { label, meta: metaParts.join(" · "), pct };
}

function renderLiveProgress(job) {
  const box = $("live-progress");
  if (!box) return;
  let progress = job?.live_progress || null;
  let segmentNumber = progress?.segment || null;
  if (!progress && Array.isArray(job?.segments)) {
    const activeSeg = job.segments.find((s) => s.live_progress);
    if (activeSeg) {
      progress = activeSeg.live_progress;
      segmentNumber = activeSeg.number;
    }
  }
  if (!running(job) || !progress) {
    box.hidden = true;
    return;
  }
  const { label, meta, pct } = formatLiveProgressParts(progress, segmentNumber);
  box.hidden = false;
  $("live-progress-label").textContent = label;
  $("live-progress-meta").textContent = meta;
  const fill = $("live-progress-fill");
  if (pct !== null) {
    fill.classList?.remove?.("indeterminate");
    if (fill.style) fill.style.transform = `scaleX(${pct / 100})`;
  } else {
    if (fill.style) fill.style.transform = "";
    fill.classList?.add?.("indeterminate");
  }
}

function renderJob(job) {
  $("job-loading").hidden = Boolean(job);
  $("job-detail").hidden = !job;
  if (!job) return;
  renderResultTabs(job);
  const review = job.review || {};
  $("job-status").textContent = t(`status_${job.status}`);
  $("job-status").className = `status-badge ${job.status}`;
  $("job-kind").textContent = t(job.kind === "one" ? "oneTitle" : "filmTitle");
  $("job-mode").textContent = t(job.demo ? "demoMode" : "liveMode");
  $("job-operation").textContent = t({ frames: "operationFrames", frame: "operationFrame", segment: "operationSegment", assemble: "operationAssemble", rewrite_segment: "operationRewriteSegment", rewrite_prompts: "operationRewritePrompts" }[job.operation] || "operationPipeline");
  $("job-created").textContent = dateLabel(job.created_at);
  const failed = ["failed", "interrupted"].includes(job.status);
  const resumableStatus = failed || ["paused", "stopped"].includes(job.status);
  const activeStage = { pipeline: "stageGeneratingVideo", segment: "stageRegeneratingSegment", assemble: "stageAssembling", rewrite_segment: "stageRewritingPrompts", rewrite_prompts: "stageRewritingPrompts" }[job.operation] || "stageGeneratingFrames";
  const unfinishedClips = Boolean(job.can_resume_pipeline || (job.kind === "film" && (job.segments || []).length > 0 && (job.segments || []).some((segment) => !segment.url)));
  const stage = failed ? "stageFailed" : job.status === "paused" ? "stagePaused" : job.status === "stopped" ? "stageStopped" : running(job) ? activeStage : job.frame_failures ? "stageFramesIncomplete" : job.review_needed ? "stageReview" : (job.pending_assembly && job.assembly?.ready !== false) ? "stageAwaitingAssembly" : unfinishedClips ? "stagePromptsReady" : "stageFinished";
  $("stage-title").textContent = t(stage);
  $("stage-hint").textContent = t(stage === "stageReview" && review.kind === "script" ? "stageScriptReviewHint" : `${stage}Hint`);
  $("job-error").hidden = !job.error;
  $("job-error").textContent = job.error || "";
  renderLiveProgress(job);
  $("frames-count").textContent = job.progress?.frames ?? 0;
  $("clips-count").textContent = job.progress?.clips ?? 0;
  $("files-count").textContent = job.artifacts?.length ?? 0;
  $("resume-job").hidden = !resumableStatus && !job.can_resume_frames && !job.can_resume_pipeline && job.recovery_action !== "retrieve_only";
  $("resume-job").textContent = t(job.recovery_action === "retrieve_only" ? "resumeRetrieveOnly" : job.can_resume_frames ? "resumeFrames" : "resumeJob");
  $("resume-hint").hidden = !resumableStatus && !job.can_resume_frames && !job.can_resume_pipeline && job.recovery_action !== "retrieve_only";
  const blockedSegment = ["pipeline", "segment", "rewrite_segment", "rewrite_prompts"].includes(job.operation)
    ? (job.segments || []).find((segment) => (!job.segment_number || segment.number === job.segment_number) && (segment.submission_unknown || (segment.terminal_failed && (job.operation !== "rewrite_segment" && job.operation !== "rewrite_prompts" || job.can_resume_pipeline))))
    : null;
  $("resume-hint").textContent = t((job.can_resume_video === false && job.recovery_action !== "retrieve_only") ? (blockedSegment ? (blockedSegment.submission_unknown ? "segmentSubmissionUnknown" : "segmentTerminalFailed") : "resumeBlockedHint") : "resumeHint");
  $("review-section").hidden = job.kind !== "film";
  $("review-progress").textContent = t(review.kind === "script" ? "scriptPlanForReview" : "reviewSummary", { total: review.total || 0 });
  $("review-badge").textContent = t(review.complete ? "reviewComplete" : "reviewPending");
  $("review-badge").className = `status-badge ${review.complete ? "succeeded" : "idle"}`;
  $("video-stale").hidden = !job.pending_video;
  $("continue-section").hidden = !job.review_needed;
  $("continue-job").textContent = t(review.kind === "script" ? (job.demo ? "confirmScriptDemo" : "confirmScriptLive") : (job.demo ? "confirmFramesDemo" : "confirmFramesLive"));
  $("continue-hint").textContent = t(review.kind === "script" ? "scriptBeforeVideo" : "reviewBeforeVideo");
  $("progress-note").textContent = t(running(job) ? "progressRunning" : job.demo && job.status === "succeeded" ? "progressDemo" : "progressDone");
  $("job-output").textContent = job.output_dir;
  const logs = $("job-logs");
  const atBottom = logs.scrollHeight - logs.scrollTop - logs.clientHeight < 35;
  const logText = job.logs === null ? t("logsUnavailable") : (job.logs || t("logsEmpty"));
  if (logs.textContent !== logText) {
    logs.textContent = logText;
    if (atBottom) logs.scrollTop = logs.scrollHeight;
  }
  $("log-live").hidden = !running(job);
  $("report-section").hidden = !job.report;
  $("job-report").textContent = job.report || "";
  renderStoryboard(job);
  renderScriptPlan(job);
  renderArtifacts(job);
  renderVideoSegments(job);
  renderResultActions();
}

async function fetchJobSnapshot(jobId) {
  const baseUrl = `/api/jobs/${encodeURIComponent(jobId)}`;
  try {
    return { job: await request(baseUrl), logError: null };
  } catch (error) {
    if (!(error?.status >= 400) || error.status === 404) throw error;
    try {
      const fallback = await request(`${baseUrl}?include_logs=0`);
      if (fallback && typeof fallback === "object" && fallback.id) {
        return { job: fallback, logError: error };
      }
    } catch {
      // Keep the primary snapshot error when the log-free fallback also fails.
    }
    throw error;
  }
}

function schedulePoll(delayMs = 1400) {
  clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(refreshJob, delayMs);
}

async function refreshJob() {
  if (state.submitting) return;
  const revision = ++state.jobRevision;
  try {
    const { job, logError } = await fetchJobSnapshot(state.jobId);
    if (revision !== state.jobRevision) return;
    state.selectedJob = job;
    renderJob(job);
    if (logError) {
      const msg = t("logsLoadFailed", { error: logError.message });
      const banner = $("global-error");
      if (banner.hidden || state.pollError) {
        if (banner.hidden || banner.textContent !== msg) showError(msg);
        state.pollError = true;
      }
      if (running(job)) {
        const delay = Math.min(1400 * 2 ** state.pollFailures, 30000);
        state.pollFailures = Math.min(state.pollFailures + 1, 6);
        schedulePoll(delay);
      }
    } else {
      state.pollFailures = 0;
      if (state.pollError) clearNotices();
      if (running(job)) schedulePoll();
    }
  } catch (error) {
    if (revision !== state.jobRevision) return;
    showError(t("pollError", { error: error.message }));
    state.pollError = true;
    if (error?.status !== 404) {
      const delay = Math.min(1400 * 2 ** state.pollFailures, 30000);
      state.pollFailures = Math.min(state.pollFailures + 1, 6);
      schedulePoll(delay);
    }
  }
}

async function runJobAction(url, payload, onAccepted = null) {
  if (state.submitting || running(state.selectedJob)) return;
  clearTimeout(state.pollTimer);
  state.jobRevision += 1;
  state.submitting = true;
  clearNotices();
  renderResultActions();
  let failed = false, accepted = null;
  try {
    state.selectedJob = await post(url, payload);
    accepted = state.selectedJob;
    if (typeof onAccepted === "function") onAccepted(accepted);
    renderJob(state.selectedJob);
    if (running(state.selectedJob)) schedulePoll();
  } catch (error) { failed = true; showError(error); }
  finally { state.submitting = false; renderResultActions(); }
  if (failed) await refreshJob();
  return accepted;
}

initializePagination("page", (page) => {
  state.page = page;
  renderStoryboard(state.selectedJob);
  renderResultActions();
  $("storyboard-section").scrollIntoView({ block: "start" });
});
for (const view of ["list", "carousel"]) {
  $(`storyboard-view-${view}`).addEventListener("click", () => {
    if (!state.selectedJob || state.storyboardView === view) return;
    if (view === "list") state.page = Math.floor(state.frameIndex / state.pageSize) + 1;
    else if (Math.floor(state.frameIndex / state.pageSize) + 1 !== state.page) {
      state.frameIndex = (state.page - 1) * state.pageSize;
    }
    state.storyboardView = view;
    renderStoryboard(state.selectedJob);
    renderResultActions();
  });
}
for (const [id, direction] of [["frame-previous", -1], ["frame-next", 1]]) {
  $(id).addEventListener("click", () => {
    if ($(id).disabled || !state.selectedJob) return;
    state.frameIndex += direction;
    renderStoryboard(state.selectedJob);
    renderResultActions();
  });
}
document.addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key) || event.defaultPrevented || event.isComposing
    || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (state.storyboardView !== "carousel" || $("storyboard-panel").hidden || $("storyboard-section").hidden) return;
  if (event.target.isContentEditable || event.target.closest("input, textarea, select")) return;
  const button = $(event.key === "ArrowLeft" ? "frame-previous" : "frame-next");
  if (button.disabled) return;
  event.preventDefault();
  button.click();
});
$("continue-job").addEventListener("click", async () => {
  const job = state.selectedJob;
  if (canGenerateVideo(job)) await runJobAction(`/api/jobs/${encodeURIComponent(job.id)}/continue`, { review_version: job.review.version, approved: true });
});
$("resume-job").addEventListener("click", async () => {
  const job = state.selectedJob;
  if (!job) return;
  const payload = {};
  if (job.operation_id) payload.operation_id = job.operation_id;
  if (job.recovery_action === "retrieve_only") payload.intent = "retrieve_only";
  await runJobAction(`/api/jobs/${encodeURIComponent(state.jobId)}/resume`, payload);
});
renderPage = () => renderJob(state.selectedJob);

async function initializeResults() {
  try {
    const revision = ++state.jobRevision;
    const langPromise = loadLanguage(state.language);
    const bootstrapPromise = typeof request === "function" ? request("/api/bootstrap") : null;
    const jobPromise = typeof request === "function" && state.jobId ? fetchJobSnapshot(state.jobId) : null;
    bootstrapPromise?.catch(() => {});
    jobPromise?.catch(() => {});
    await langPromise;
    if (bootstrapPromise) {
      const bootstrap = await bootstrapPromise;
      state.config = bootstrap.config;
      renderConfig(true);
    }
    if (!jobPromise) return;
    try {
      const { job, logError } = await jobPromise;
      if (revision === state.jobRevision) {
        state.selectedJob = job;
        renderJob(job);
        if (logError) {
          if (typeof showError === "function") showError(t("logsLoadFailed", { error: logError.message }));
          state.pollError = true;
        }
        if (running(job)) schedulePoll();
      }
    } catch (error) {
      if (revision === state.jobRevision) {
        if (typeof showError === "function") showError(t("pollError", { error: error.message }));
        state.pollError = true;
        if (error?.status !== 404) schedulePoll();
      }
    }
  } catch (error) { if (typeof showError === "function") showError(error); }
}
initializeVideoSegments();
initializeResults();

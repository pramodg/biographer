/**
 * Interview Studio UI controller (M6-interview-live).
 */

import {
  createSession,
  getAudioStreamUrl,
  getNextSessionPreview,
  getSessionDetail,
  getSettings,
  getTranscriptLogsExportUrl,
  listSessions,
  listSessionTranscriptLogs,
  pauseSession,
  resumeSession,
  submitTurn,
  updateSettings,
  uploadAudio,
} from "./api.js";
import { createAudioController } from "./audio.js";
import { createLiveSessionClient } from "./live_audio.js";
import {
  PROVENANCE_LABELS,
  formatAffectLabel,
  formatFriendlyError,
  formatLanguageName,
  formatLiveStateLabel,
  formatTimestampUtc,
  formatTranscriptEventLabel,
  getSpeechLangForMode,
  normalizeConversationLang,
  t,
} from "./ui_labels.js";

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined && text !== null) {
    node.textContent = String(text);
  }
  return node;
}

function defaultResumeChips(languageMode, pausedAffect) {
  const mode = normalizeConversationLang(languageMode);
  if (pausedAffect === "grief_loss") {
    if (mode === "hindi") {
      return ["कोई शांत या सुकून देने वाली याद", "उनकी कोई कोमल आदत या सीख"];
    }
    if (mode === "english") {
      return ["A quiet, comforting memory", "A gentle habit or lesson they shared"];
    }
    return ["Koi shant ya sukoon dene wali yaad", "Unki koi komal aadat ya seekh"];
  }
  if (mode === "hindi") {
    return ["बचपन के घर की कोई याद", "परिवार या मित्रों का कोई किस्सा", "स्कूल या कॉलेज के दिन"];
  }
  if (mode === "english") {
    return [
      "A memory from your childhood home",
      "A story about family or close friends",
      "Your school or college days",
    ];
  }
  return ["Bachpan ke ghar ki koi yaad", "Parivar ya doston ka koi kissa", "School ya college ke din"];
}

function sortSessionsDescending(list) {
  const arr = Array.isArray(list) ? [...list] : [];
  arr.sort((a, b) => {
    const numDiff = Number(b?.session_number || 0) - Number(a?.session_number || 0);
    if (numDiff !== 0) {
      return numDiff;
    }
    const dateDiff = String(b?.created_at || "").localeCompare(String(a?.created_at || ""));
    if (dateDiff !== 0) {
      return dateDiff;
    }
    return String(b?.id || "").localeCompare(String(a?.id || ""));
  });
  return arr;
}

function formatSessionDate(createdAt) {
  const raw = String(createdAt || "").trim();
  if (!raw) {
    return "—";
  }
  const parsed = new Date(raw);
  if (!Number.isNaN(parsed.getTime())) {
    return parsed.toISOString().slice(0, 10);
  }
  return raw.slice(0, 10);
}

function formatSessionOptionLabel(session) {
  const num = session?.session_number ?? "";
  const date = formatSessionDate(session?.created_at);
  const title = String(session?.title || "").trim() || String(num);
  const key =
    session?.status === "paused"
      ? "interview.sessionOptionPaused"
      : "interview.sessionOption";
  return t(key, { num, date, title });
}

export function mountInterviewView(container, state) {
  const audioCtrl = createAudioController();
  let sessions = [];
  let activeSessionId = null;
  let activeDetail = null;
  let nextPreview = null;
  let currentSettings = {
    provider: "local",
    interaction_mode: "live_audio",
    live_model: null,
    live_voice: null,
  };
  let pendingAudio = null; // { id, playback_url, caption, hadBrowserCaption }
  let isBusy = false;
  let isPauseResumeBusy = false;
  let isModeToggleBusy = false;
  let liveUiState = "idle";
  let isInitialGreeting = false;
  let audioBlocked = false;
  let isMicMuted = false;
  let micMutedBeforeRecord = false;
  let assistantCaptionAccum = "";
  let lastCaptionMeta = null; // { role: "user" | "assistant", text: string }
  let pendingTextTurnCount = 0;
  let rawLogsEpoch = 0;
  let rawLogsLoadedSessionId = null;
  let rawLogsLoadedInterim = null;

  function notifyKey(key, vars = null, isError = false) {
    if (typeof state.notifyStatusKey === "function") {
      state.notifyStatusKey(key, vars, isError);
    } else {
      state.notifyStatus(t(key, vars), isError);
    }
  }

  container.replaceChildren();

  const studio = el("div", "interview-studio");

  // Slim top controls bar: Session selector + Audio language selector + New Session
  const controlsBar = el("div", "interview-controls-bar");

  const sessionLabel = el("label", "sr-only", t("interview.sessionsLabel"));
  sessionLabel.htmlFor = "session-select";
  const sessionSelect = el("select");
  sessionSelect.id = "session-select";
  sessionSelect.setAttribute("aria-label", t("interview.sessionSelectAria"));
  sessionSelect.setAttribute("data-user-content", "true");
  const initialEmptyOpt = el("option", null, t("interview.noSessionsOption"));
  initialEmptyOpt.value = "";
  initialEmptyOpt.selected = true;
  sessionSelect.appendChild(initialEmptyOpt);

  const langLabel = el("label", "sr-only", t("interview.langLabel"));
  langLabel.htmlFor = "interview-lang-select";
  const langSelect = el("select");
  langSelect.id = "interview-lang-select";
  langSelect.setAttribute("aria-label", t("interview.langSelectAria"));
  for (const [val, labelKey] of [
    ["hinglish", "lang.hinglish"],
    ["hindi", "lang.hindi"],
    ["english", "lang.english"],
  ]) {
    const opt = el("option", null, t(labelKey));
    opt.value = val;
    opt.dataset.langKey = labelKey;
    langSelect.appendChild(opt);
  }
  langSelect.value = normalizeConversationLang("hinglish");

  const newSessionBtn = el("button", "btn-primary btn-sm", t("interview.newSessionBtn"));
  newSessionBtn.id = "new-session-btn";
  newSessionBtn.type = "button";

  controlsBar.appendChild(sessionLabel);
  controlsBar.appendChild(sessionSelect);
  controlsBar.appendChild(langLabel);
  controlsBar.appendChild(langSelect);
  controlsBar.appendChild(newSessionBtn);
  studio.appendChild(controlsBar);

  // Sculptural Live Voice Stage + Minimal Controls
  const liveBar = el("section", "live-studio-bar");
  liveBar.id = "live-studio-bar";
  liveBar.setAttribute("aria-label", t("interview.liveStudioAria"));

  const stageRow = el("div", "live-stage-row");

  const voiceStage = el("div", "voice-stage");
  voiceStage.id = "live-voice-stage";
  voiceStage.dataset.liveState = "idle";

  const orbBtn = el("button", "voice-orb voice-orb-btn");
  orbBtn.id = "live-orb-btn";
  orbBtn.type = "button";
  orbBtn.setAttribute("aria-label", t("interview.orbAriaIdle"));
  orbBtn.appendChild(el("div", "voice-orb-ring"));
  orbBtn.appendChild(el("div", "voice-orb-core"));
  voiceStage.appendChild(orbBtn);

  const stageMeta = el("div", "voice-stage-meta");
  const badgeRow = el("div", "pill-list");
  const liveStateBadge = el("span", "badge live-state-badge", formatLiveStateLabel("idle"));
  liveStateBadge.id = "live-state-badge";
  liveStateBadge.dataset.liveState = "idle";
  badgeRow.appendChild(liveStateBadge);
  stageMeta.appendChild(badgeRow);

  const vuMeter = el("div", "live-vu-meter");
  vuMeter.id = "live-vu-meter";
  vuMeter.setAttribute("aria-label", t("interview.vuAria"));
  const vuFill = el("div", "live-vu-fill");
  vuFill.id = "live-vu-fill";
  vuMeter.appendChild(vuFill);
  stageMeta.appendChild(vuMeter);

  const stageHintEl = el("p", "live-stage-hint muted-text", t("interview.stageHintIdle"));
  stageHintEl.id = "live-stage-hint";
  stageMeta.appendChild(stageHintEl);

  voiceStage.appendChild(stageMeta);
  stageRow.appendChild(voiceStage);

  const liveActions = el("div", "live-controls-row");
  const modeToggleBtn = el("button", "btn-secondary btn-sm", t("interview.modeLive"));
  modeToggleBtn.id = "live-mode-toggle";
  modeToggleBtn.type = "button";

  const enableAudioBtn = el("button", "btn-primary btn-sm hidden", t("interview.enableAudioBtn"));
  enableAudioBtn.id = "live-enable-audio-btn";
  enableAudioBtn.type = "button";

  const muteBtn = el("button", "btn-ghost btn-sm hidden", t("interview.muteBtn"));
  muteBtn.id = "live-mute-btn";
  muteBtn.type = "button";

  const interruptBtn = el("button", "btn-ghost btn-sm hidden", t("interview.interruptBtn"));
  interruptBtn.id = "live-interrupt-btn";
  interruptBtn.type = "button";

  const pauseBtn = el("button", "btn-secondary btn-sm hidden", t("interview.pauseBtn"));
  pauseBtn.id = "live-pause-btn";
  pauseBtn.type = "button";

  liveActions.appendChild(modeToggleBtn);
  liveActions.appendChild(enableAudioBtn);
  liveActions.appendChild(muteBtn);
  liveActions.appendChild(interruptBtn);
  liveActions.appendChild(pauseBtn);
  stageRow.appendChild(liveActions);

  liveBar.appendChild(stageRow);

  const ttsNoticeEl = el(
    "p",
    "live-tts-notice muted-text hidden",
    t("interview.ttsNoticeLocalNoVoices")
  );
  ttsNoticeEl.id = "live-tts-notice";
  liveBar.appendChild(ttsNoticeEl);

  const captionPreview = el("div", "live-caption-preview muted-text", "");
  captionPreview.id = "live-caption-preview";
  captionPreview.setAttribute("data-user-content", "true");
  liveBar.appendChild(captionPreview);

  studio.appendChild(liveBar);

  // Back-in-Flow Pause Recap Card
  const pauseRecapCard = el("section", "pause-recap-card hidden");
  pauseRecapCard.id = "pause-recap-card";
  pauseRecapCard.setAttribute("aria-label", t("interview.pauseRecapAria"));
  pauseRecapCard.setAttribute("data-user-content", "true");

  const recapHeader = el("div", "section-header");
  const recapHeading = el("h3", null, t("interview.pauseRecapTitle"));
  const recapStatusBadge = el("span", "badge badge-paused", t("interview.pausedBadge"));
  recapStatusBadge.id = "pause-recap-badge";
  recapHeader.appendChild(recapHeading);
  recapHeader.appendChild(recapStatusBadge);
  pauseRecapCard.appendChild(recapHeader);

  const recapSummaryEl = el("p", "pause-recap-summary", "");
  recapSummaryEl.id = "pause-recap-summary";
  pauseRecapCard.appendChild(recapSummaryEl);

  const recapMetaEl = el("div", "pause-recap-meta muted-text");
  recapMetaEl.id = "pause-recap-meta";
  pauseRecapCard.appendChild(recapMetaEl);

  const resumeChipsEl = el("div", "resume-chip-list");
  resumeChipsEl.id = "pause-resume-chips";
  pauseRecapCard.appendChild(resumeChipsEl);

  const recapActions = el("div", "form-actions");
  recapActions.style.marginTop = "0.65rem";
  const resumeBtn = el("button", "btn-primary", t("interview.resumeBtn"));
  resumeBtn.id = "live-resume-btn";
  resumeBtn.type = "button";
  recapActions.appendChild(resumeBtn);
  pauseRecapCard.appendChild(recapActions);

  studio.appendChild(pauseRecapCard);

  // Transcript feed (visible above the fold at 1280x800)
  const transcriptEl = el("div", "transcript-feed");
  transcriptEl.id = "transcript-feed";
  transcriptEl.setAttribute("data-user-content", "true");
  studio.appendChild(transcriptEl);

  // Collapsible Type-Instead disclosure wrapping adaptive suggestions + composer
  const typeDetails = el("details", "interview-type-details");
  typeDetails.id = "interview-type-details";
  typeDetails.open = false;
  const typeSummary = el("summary", "interview-type-summary", t("interview.typeInsteadSummary"));
  typeSummary.id = "interview-type-summary";
  typeDetails.appendChild(typeSummary);
  const typeBody = el("div", "interview-type-body");

  // Adaptive suggestion chips
  const suggestionsBox = el("div", "pill-list");
  suggestionsBox.id = "adaptive-suggestions";
  suggestionsBox.setAttribute("data-user-content", "true");
  typeBody.appendChild(suggestionsBox);

  // Composer
  const composer = el("form", "composer-box");
  composer.id = "interview-composer";

  const inputLabel = el("label", "muted-text", t("interview.composerLabel"));
  inputLabel.htmlFor = "interview-input";
  composer.appendChild(inputLabel);

  const textarea = el("textarea");
  textarea.id = "interview-input";
  textarea.rows = 3;
  textarea.placeholder = t("interview.composerPlaceholder");
  composer.appendChild(textarea);

  const pendingAudioBox = el("div", "audio-player-box hidden");
  pendingAudioBox.id = "interview-pending-audio";
  composer.appendChild(pendingAudioBox);

  const controlsRow = el("div", "composer-controls");
  const mediaBtns = el("div", "form-actions");

  const recordBtn = el("button", "btn-secondary", t("interview.recordBtn"));
  recordBtn.id = "interview-record-btn";
  recordBtn.type = "button";
  if (!audioCtrl.isSupported) {
    recordBtn.disabled = true;
    recordBtn.title = t("interview.recordUnsupportedTitle");
  }

  const fileInput = el("input");
  fileInput.id = "interview-audio-file";
  fileInput.type = "file";
  fileInput.accept = "audio/webm,audio/ogg,audio/wav,audio/mp4,audio/mpeg";
  fileInput.className = "hidden";

  const uploadBtn = el("button", "btn-ghost btn-sm", t("interview.uploadAudioBtn"));
  uploadBtn.id = "interview-upload-audio-btn";
  uploadBtn.type = "button";

  mediaBtns.appendChild(recordBtn);
  mediaBtns.appendChild(uploadBtn);
  mediaBtns.appendChild(fileInput);

  const sendBtn = el("button", "btn-primary", t("interview.sendBtn"));
  sendBtn.id = "interview-send-btn";
  sendBtn.type = "submit";

  controlsRow.appendChild(mediaBtns);
  controlsRow.appendChild(sendBtn);
  composer.appendChild(controlsRow);

  typeBody.appendChild(composer);
  typeDetails.appendChild(typeBody);
  studio.appendChild(typeDetails);

  // Compact Session Goal & Opening Hook banner
  const goalBanner = el("div", "goal-banner");
  goalBanner.id = "session-goal-banner";
  goalBanner.setAttribute("data-user-content", "true");
  const goalTitle = el("h3", null, "");
  const goalText = el("div", "muted-text", "");
  goalText.id = "session-goal-text";
  const hookText = el("div", "muted-text", "");
  hookText.id = "session-opening-hook";
  hookText.style.marginTop = "0.25rem";
  hookText.style.fontStyle = "italic";
  goalBanner.appendChild(goalTitle);
  goalBanner.appendChild(goalText);
  goalBanner.appendChild(hookText);
  studio.appendChild(goalBanner);

  // Raw Timestamped Transcript Logs Drawer (collapsed by default; hidden when !activeSessionId)
  const rawLogsDetails = el("details", "provenance-details hidden");
  rawLogsDetails.id = "session-raw-logs-details";
  rawLogsDetails.open = false;
  const rawLogsSummary = el("summary", null, PROVENANCE_LABELS.logs_summary);
  const rawLogsDrawer = el("div", "provenance-drawer");

  const rawLogsToolbar = el("div", "raw-logs-toolbar");
  const rawLogsInterimLabel = el("label", "checkbox-row");
  rawLogsInterimLabel.htmlFor = "session-raw-logs-interim-toggle";
  const rawLogsInterimCheckbox = el("input");
  rawLogsInterimCheckbox.id = "session-raw-logs-interim-toggle";
  rawLogsInterimCheckbox.type = "checkbox";
  rawLogsInterimCheckbox.checked = false;
  const rawLogsInterimSpan = el("span", null, PROVENANCE_LABELS.logs_include_interim);
  rawLogsInterimLabel.appendChild(rawLogsInterimCheckbox);
  rawLogsInterimLabel.appendChild(rawLogsInterimSpan);

  const rawLogsExportActions = el("div", "form-actions");
  const exportJsonlLink = el("a", "btn-ghost", PROVENANCE_LABELS.logs_download_jsonl);
  exportJsonlLink.id = "session-raw-logs-export-jsonl";
  exportJsonlLink.setAttribute("download", "");
  const exportJsonLink = el("a", "btn-ghost", t("interview.logsDownloadJson"));
  exportJsonLink.id = "session-raw-logs-export-json";
  exportJsonLink.setAttribute("download", "");
  rawLogsExportActions.appendChild(exportJsonlLink);
  rawLogsExportActions.appendChild(exportJsonLink);

  rawLogsToolbar.appendChild(rawLogsInterimLabel);
  rawLogsToolbar.appendChild(rawLogsExportActions);
  rawLogsDrawer.appendChild(rawLogsToolbar);

  const rawLogsListEl = el("div", "raw-logs-list");
  rawLogsListEl.id = "session-raw-logs-list";
  rawLogsListEl.setAttribute("data-user-content", "true");
  rawLogsDrawer.appendChild(rawLogsListEl);

  rawLogsDetails.appendChild(rawLogsSummary);
  rawLogsDetails.appendChild(rawLogsDrawer);
  studio.appendChild(rawLogsDetails);

  container.appendChild(studio);

  function updateGoalBannerTexts() {
    if (!activeDetail) {
      if (nextPreview) {
        goalTitle.textContent = t("interview.nextPreviewTitle", {
          num: nextPreview.session_number,
        });
        goalText.textContent = nextPreview.session_goal || "";
        const previewHook = nextPreview.opening_hook || "";
        hookText.textContent = previewHook;
        hookText.classList.toggle("hidden", !previewHook);
      } else {
        goalTitle.textContent = t("interview.welcomeTitle");
        goalText.textContent = t("interview.welcomeBody");
        hookText.textContent = "";
        hookText.classList.add("hidden");
      }
      return;
    }
    const { session } = activeDetail;
    goalTitle.textContent = t("interview.sessionGoalTitle", {
      num: session.session_number,
      lang: formatLanguageName(normalizeConversationLang(session.language_mode)),
    });
    goalText.textContent = session.session_goal || "";
    const hookVal = session.opening_hook
      ? t("interview.openingHook", { hook: session.opening_hook })
      : "";
    hookText.textContent = hookVal;
    hookText.classList.toggle("hidden", !hookVal);
  }

  function updateRawLogsExportLinks() {
    const includeInterim = rawLogsInterimCheckbox.checked;
    if (!activeSessionId || !state.profileId) {
      exportJsonlLink.removeAttribute("href");
      exportJsonLink.removeAttribute("href");
      return;
    }
    exportJsonlLink.href = getTranscriptLogsExportUrl(state.profileId, {
      sessionId: activeSessionId,
      format: "jsonl",
      includeInterim,
    });
    exportJsonLink.href = getTranscriptLogsExportUrl(state.profileId, {
      sessionId: activeSessionId,
      format: "json",
      includeInterim,
    });
  }

  function resetRawLogsDrawer({ close = true } = {}) {
    rawLogsEpoch += 1;
    rawLogsLoadedSessionId = null;
    rawLogsLoadedInterim = null;
    rawLogsListEl.replaceChildren();
    if (close) {
      rawLogsDetails.open = false;
    }
    if (!activeSessionId || !state.profileId) {
      rawLogsDetails.classList.add("hidden");
      rawLogsDetails.open = false;
    } else {
      rawLogsDetails.classList.remove("hidden");
    }
    updateRawLogsExportLinks();
  }

  function formatRawLogSpeaker(speaker) {
    if (speaker === "assistant") {
      return t("interview.speakerAssistant");
    }
    if (speaker === "user") {
      return t("interview.speakerUser");
    }
    return String(speaker || "");
  }

  function renderRawLogsList(logs) {
    rawLogsListEl.replaceChildren();
    const list = Array.isArray(logs) ? logs : [];
    if (list.length === 0) {
      const emptyP = el("p", "muted-text", PROVENANCE_LABELS.logs_empty);
      emptyP.dataset.rawLogsEmpty = "true";
      rawLogsListEl.appendChild(emptyP);
      return;
    }
    for (const log of list) {
      const row = el("div", "raw-log-row");
      const meta = el("div", "raw-log-meta");

      meta.appendChild(el("span", "badge", `#${log.seq}`));
      const speakerBadge = el("span", "badge badge-muted", formatRawLogSpeaker(log.speaker));
      speakerBadge.dataset.rawLogSpeaker = String(log.speaker || "");
      meta.appendChild(speakerBadge);

      const eventBadge = el(
        "span",
        "badge badge-sage",
        formatTranscriptEventLabel(log.event_type)
      );
      eventBadge.dataset.rawLogEvent = String(log.event_type || "");
      meta.appendChild(eventBadge);

      if (!log.is_final) {
        const interimBadge = el("span", "badge badge-muted", t("interview.interimBadge"));
        interimBadge.dataset.rawLogInterim = "true";
        meta.appendChild(interimBadge);
      }
      meta.appendChild(
        el(
          "span",
          "badge badge-muted",
          formatTimestampUtc(log.created_at, log.timestamp_ms)
        )
      );
      if (typeof log.session_offset_ms === "number" && Number.isFinite(log.session_offset_ms)) {
        meta.appendChild(
          el("span", "badge badge-muted", `+${(log.session_offset_ms / 1000).toFixed(1)}s`)
        );
      }
      if (log.source) {
        meta.appendChild(el("span", "badge badge-muted", log.source));
      }
      row.appendChild(meta);

      if (log.raw_text && String(log.raw_text).length > 0) {
        row.appendChild(el("p", "raw-log-text", String(log.raw_text)));
      } else if (log.audio_id) {
        const audioPlaceholder = el("p", "raw-log-text", t("interview.audioClipPlaceholder"));
        audioPlaceholder.dataset.rawLogAudioPlaceholder = "true";
        row.appendChild(audioPlaceholder);
      } else {
        row.appendChild(el("p", "raw-log-text", "—"));
      }

      if (log.audio_id) {
        const audioBox = el("div", "provenance-audio");
        const player = document.createElement("audio");
        player.controls = true;
        player.preload = "metadata";
        player.src = getAudioStreamUrl(log.audio_id);
        audioBox.appendChild(player);
        row.appendChild(audioBox);
      }
      rawLogsListEl.appendChild(row);
    }
  }

  async function loadRawLogsForActiveSession(force = false) {
    if (!activeSessionId || !state.profileId) {
      return;
    }
    const reqSessionId = activeSessionId;
    const reqProfileId = state.profileId;
    const includeInterim = rawLogsInterimCheckbox.checked;
    if (
      !force &&
      rawLogsLoadedSessionId === reqSessionId &&
      rawLogsLoadedInterim === includeInterim
    ) {
      return;
    }
    rawLogsEpoch += 1;
    const opEpoch = rawLogsEpoch;
    updateRawLogsExportLinks();
    const loadingP = el("p", "muted-text", t("interview.loading"));
    loadingP.dataset.rawLogsLoading = "true";
    rawLogsListEl.replaceChildren(loadingP);
    try {
      const res = await listSessionTranscriptLogs(reqSessionId, {
        profileId: reqProfileId,
        includeInterim,
      });
      if (
        opEpoch !== rawLogsEpoch ||
        activeSessionId !== reqSessionId ||
        state.profileId !== reqProfileId
      ) {
        return;
      }
      rawLogsLoadedSessionId = reqSessionId;
      rawLogsLoadedInterim = includeInterim;
      renderRawLogsList(res?.logs || []);
    } catch (err) {
      if (
        opEpoch !== rawLogsEpoch ||
        activeSessionId !== reqSessionId ||
        state.profileId !== reqProfileId
      ) {
        return;
      }
      rawLogsListEl.replaceChildren(
        el("p", "muted-text", formatFriendlyError(err?.code, err?.message))
      );
    }
  }

  function refreshOpenRawLogsIfNeeded() {
    rawLogsLoadedSessionId = null;
    if (rawLogsDetails.open && activeSessionId && state.profileId) {
      void loadRawLogsForActiveSession(true);
    }
  }

  rawLogsDetails.addEventListener("toggle", () => {
    if (rawLogsDetails.open && activeSessionId && state.profileId) {
      void loadRawLogsForActiveSession(false);
    }
  });

  rawLogsInterimCheckbox.addEventListener("change", () => {
    updateRawLogsExportLinks();
    if (rawLogsDetails.open && activeSessionId && state.profileId) {
      void loadRawLogsForActiveSession(true);
    } else {
      rawLogsLoadedSessionId = null;
    }
  });

  function releasePendingComposerLock() {
    if (pendingTextTurnCount > 0) {
      pendingTextTurnCount = 0;
    }
    isBusy = false;
    sendBtn.disabled = false;
  }

  function resetRecordBtnUi() {
    recordBtn.textContent = t("interview.recordBtn");
    recordBtn.classList.remove("btn-recording");
    recordBtn.disabled = !audioCtrl.isSupported;
    if (!audioCtrl.isSupported) {
      recordBtn.title = t("interview.recordUnsupportedTitle");
    } else {
      recordBtn.removeAttribute("title");
    }
  }

  function syncLiveUi() {
    const isTextFallback = currentSettings.interaction_mode === "text_fallback";
    const sessionStatus = activeDetail?.session?.status || null;
    const isActiveSession = Boolean(activeSessionId && sessionStatus === "active");
    const effectiveState =
      sessionStatus === "paused"
        ? "paused"
        : isTextFallback
          ? "text_fallback"
          : liveUiState;

    voiceStage.dataset.liveState = effectiveState;
    liveStateBadge.dataset.liveState = effectiveState;
    liveStateBadge.textContent = formatLiveStateLabel(effectiveState);

    if (effectiveState === "paused") {
      liveStateBadge.className = "badge badge-paused live-state-badge";
    } else if (
      effectiveState === "greeting_and_chatting" ||
      effectiveState === "assistant_speaking"
    ) {
      liveStateBadge.className = "badge badge-live-speaking live-state-badge";
    } else if (effectiveState === "listening" || effectiveState === "user_speaking") {
      liveStateBadge.className = "badge badge-sage live-state-badge";
    } else {
      liveStateBadge.className = "badge badge-muted live-state-badge";
    }

    let orbAriaKey = "interview.orbAriaIdle";
    if (effectiveState === "paused") {
      orbAriaKey = "interview.orbAriaPaused";
    } else if (effectiveState === "text_fallback") {
      orbAriaKey = "interview.orbAriaTextFallback";
    } else if (
      effectiveState === "assistant_speaking" ||
      effectiveState === "greeting_and_chatting"
    ) {
      orbAriaKey = "interview.orbAriaSpeaking";
    } else if (effectiveState === "listening" || effectiveState === "user_speaking") {
      orbAriaKey = isMicMuted ? "interview.orbAriaMuted" : "interview.orbAriaListening";
    }
    orbBtn.setAttribute("aria-label", t(orbAriaKey));

    let stageHintKey = "interview.stageHintIdle";
    if (effectiveState === "connecting") {
      stageHintKey = "interview.stageHintConnecting";
    } else if (effectiveState === "greeting_and_chatting") {
      stageHintKey = "interview.stageHintGreeting";
    } else if (effectiveState === "assistant_speaking") {
      stageHintKey = "interview.stageHintSpeaking";
    } else if (effectiveState === "listening") {
      stageHintKey = "interview.stageHintListening";
    } else if (effectiveState === "user_speaking") {
      stageHintKey = "interview.stageHintUserSpeaking";
    } else if (effectiveState === "paused") {
      stageHintKey = "interview.stageHintPaused";
    } else if (effectiveState === "text_fallback") {
      stageHintKey = "interview.stageHintTextFallback";
    }
    stageHintEl.textContent = t(stageHintKey);

    modeToggleBtn.textContent = isTextFallback
      ? t("interview.modeText")
      : t("interview.modeLive");
    modeToggleBtn.disabled = isModeToggleBusy;

    muteBtn.textContent = isMicMuted ? t("interview.unmuteBtn") : t("interview.muteBtn");
    interruptBtn.textContent = t("interview.interruptBtn");
    pauseBtn.textContent = t("interview.pauseBtn");

    const diag = liveClient.getDiagnostics();
    const wsOpen = diag.wsReadyState === WebSocket.OPEN;

    // Progressive disclosure: hide inactive voice controls on 0-session landing or text_fallback;
    // keep Pause visible whenever a session is active (including text_fallback).
    const showVoiceControls = isActiveSession && !isTextFallback;
    muteBtn.classList.toggle("hidden", !showVoiceControls);
    interruptBtn.classList.toggle("hidden", !showVoiceControls);
    pauseBtn.classList.toggle("hidden", !isActiveSession);

    muteBtn.disabled = !showVoiceControls || !wsOpen;
    interruptBtn.disabled =
      !showVoiceControls ||
      !wsOpen ||
      (effectiveState !== "assistant_speaking" &&
        effectiveState !== "greeting_and_chatting" &&
        diag.activeSources === 0 &&
        !diag.ttsPlaybackActive);
    pauseBtn.disabled = !isActiveSession || isPauseResumeBusy;

    const needsAudioEnable =
      !isTextFallback &&
      isActiveSession &&
      (audioBlocked || (!wsOpen && liveUiState !== "connecting"));
    enableAudioBtn.classList.toggle("hidden", !needsAudioEnable);
    if (needsAudioEnable) {
      enableAudioBtn.textContent = t("interview.enableAudioBtn");
    }

    const showTtsNotice =
      !isTextFallback &&
      (currentSettings.provider || "local") === "local" &&
      isActiveSession &&
      wsOpen &&
      !audioCtrl.hasVoicesReady();
    ttsNoticeEl.textContent = t("interview.ttsNoticeLocalNoVoices");
    ttsNoticeEl.classList.toggle("hidden", !showTtsNotice);

    // Auto-open-only for Type-Instead drawer (never collapse mid-typing)
    const shouldAutoOpenType =
      isTextFallback || Boolean(pendingAudio) || Boolean(textarea.value.trim());
    if (shouldAutoOpenType) {
      typeDetails.open = true;
    }
  }

  const liveClient = createLiveSessionClient({
    audioController: audioCtrl,
    enableSpeechCaption: true,
    languageMode: normalizeConversationLang(langSelect.value),
    speechLang: getSpeechLangForMode(langSelect.value),
    getSpeechLang: () => getSpeechLangForMode(langSelect.value),
    onVoicesReadyChanged: () => {
      syncLiveUi();
    },
    onSessionReady: (msg) => {
      const diag = liveClient.getDiagnostics();
      if (diag.audioContextState === "running") {
        audioBlocked = false;
      }
      if (msg.status === "paused") {
        isInitialGreeting = false;
        liveUiState = "paused";
      } else if (isInitialGreeting) {
        liveUiState = "greeting_and_chatting";
      } else {
        liveUiState = "listening";
      }
      syncLiveUi();
    },
    onStateChange: (msg) => {
      const next = msg?.state || "listening";
      if (isInitialGreeting && (next === "assistant_speaking" || next === "connecting")) {
        liveUiState = "greeting_and_chatting";
      } else {
        if (next === "listening" || next === "user_speaking" || next === "paused" || next === "idle") {
          isInitialGreeting = false;
        }
        liveUiState = next;
      }
      syncLiveUi();
    },
    onVadLevel: ({ rms }) => {
      const pct = Math.min(100, Math.max(0, Math.round(Number(rms || 0) * 350)));
      vuFill.style.width = `${pct}%`;
      voiceStage.style.setProperty("--vu-scale", String(1 + Math.min(0.28, Number(rms || 0) * 1.4)));
    },
    onUserTranscript: (msg) => {
      if (msg && msg.text) {
        lastCaptionMeta = { role: "user", text: msg.text };
        captionPreview.textContent = t("interview.captionYou", { text: msg.text });
      }
    },
    onAssistantSpeak: (msg) => {
      if (msg && msg.text) {
        assistantCaptionAccum = msg.text;
        lastCaptionMeta = { role: "assistant", text: msg.text };
        captionPreview.textContent = t("interview.captionAssistant", { text: msg.text });
      }
    },
    onAssistantTranscript: (msg) => {
      if (!msg || !msg.text) {
        return;
      }
      if (msg.type === "assistant.transcript.delta") {
        assistantCaptionAccum = `${assistantCaptionAccum}${msg.text}`;
      } else {
        assistantCaptionAccum = msg.text;
      }
      lastCaptionMeta = { role: "assistant", text: assistantCaptionAccum };
      captionPreview.textContent = t("interview.captionAssistant", {
        text: assistantCaptionAccum,
      });
    },
    onAssistantInterrupted: () => {
      isInitialGreeting = false;
      assistantCaptionAccum = "";
      liveUiState = "listening";
      syncLiveUi();
      notifyKey("interview.statusInterrupted");
    },
    onTurnCommitted: async (msg) => {
      const committedSessionId = msg?.turn_pair?.session_id || activeSessionId;
      releasePendingComposerLock();
      if (!committedSessionId || committedSessionId !== activeSessionId) {
        return;
      }
      try {
        activeDetail = await getSessionDetail(activeSessionId);
        renderActiveSession();
        renderSessionSelect();
        refreshOpenRawLogsIfNeeded();
        if (typeof state.onDataChanged === "function") {
          state.onDataChanged("interview");
        }
        const affect = msg?.turn_pair?.assistant_turn?.affect_tag || "neutral_detail";
        const memCount = (msg?.turn_pair?.extracted_memories || []).length;
        notifyKey("interview.statusLiveTurnSaved", {
          affect: formatAffectLabel(affect),
          count: memCount,
        });
      } catch (err) {
        state.notifyStatus(
          formatFriendlyError(err?.code, err?.message || t("err.generic")),
          true
        );
      }
    },
    onSessionPaused: async () => {
      isInitialGreeting = false;
      liveUiState = "paused";
      releasePendingComposerLock();
      if (activeSessionId) {
        try {
          const [detailRes, listRes] = await Promise.all([
            getSessionDetail(activeSessionId),
            listSessions(state.profileId),
          ]);
          activeDetail = detailRes;
          sessions = sortSessionsDescending(listRes.sessions || sessions);
          renderSessionSelect();
          renderActiveSession();
          refreshOpenRawLogsIfNeeded();
        } catch {
          syncLiveUi();
        }
      } else {
        syncLiveUi();
      }
    },
    onSessionResumed: async () => {
      liveUiState = "listening";
      if (activeSessionId) {
        try {
          const [detailRes, listRes] = await Promise.all([
            getSessionDetail(activeSessionId),
            listSessions(state.profileId),
          ]);
          activeDetail = detailRes;
          sessions = sortSessionsDescending(listRes.sessions || sessions);
          renderSessionSelect();
          renderActiveSession();
          refreshOpenRawLogsIfNeeded();
        } catch {
          syncLiveUi();
        }
      } else {
        syncLiveUi();
      }
    },
    onAudioBlocked: () => {
      audioBlocked = true;
      syncLiveUi();
    },
    onAudioUnlocked: () => {
      audioBlocked = false;
      syncLiveUi();
    },
    onMicUnavailable: (err) => {
      syncLiveUi();
      const reason = err && err.message ? err.message : "microphone unavailable";
      notifyKey("interview.statusMicUnavailable", { reason });
    },
    onError: (err) => {
      releasePendingComposerLock();
      const code = err?.code || "LIVE_ERROR";
      const message = err?.message || t("err.INTERNAL_LIVE_ERROR");
      state.notifyStatus(formatFriendlyError(code, message), true);
    },
    onClose: () => {
      releasePendingComposerLock();
      isInitialGreeting = false;
      if (activeDetail?.session?.status !== "paused") {
        liveUiState = "idle";
      }
      vuFill.style.width = "0%";
      voiceStage.style.removeProperty("--vu-scale");
      syncLiveUi();
    },
  });

  // Strictly read-only diagnostic hook for automated Chrome verification (never bypasses VAD/AudioWorklet)
  window.__biographerLiveDiag = () => liveClient.getDiagnostics();

  function teardownLive() {
    isInitialGreeting = false;
    assistantCaptionAccum = "";
    isMicMuted = false;
    liveClient.teardown();
    if (typeof audioCtrl.stopAllAudio === "function") {
      audioCtrl.stopAllAudio();
    } else if (typeof audioCtrl.abortRecording === "function") {
      audioCtrl.abortRecording();
    }
    resetRecordBtnUi();
    liveUiState = "idle";
    vuFill.style.width = "0%";
    voiceStage.style.removeProperty("--vu-scale");
    releasePendingComposerLock();
    syncLiveUi();
  }

  async function refreshSettingsState() {
    if (!state.profileId) {
      return currentSettings;
    }
    try {
      currentSettings = await getSettings(state.profileId);
    } catch {
      // Preserve last known settings on transient read failure
    }
    syncLiveUi();
    return currentSettings;
  }

  async function connectLiveForActiveSession({
    action = "greeting",
    speakRecapTurnId = null,
  } = {}) {
    if (!activeSessionId || !state.profileId) {
      return null;
    }
    if (currentSettings.interaction_mode === "text_fallback") {
      syncLiveUi();
      return null;
    }
    isInitialGreeting = action === "greeting";
    assistantCaptionAccum = "";
    liveUiState = action === "greeting" ? "greeting_and_chatting" : "connecting";
    syncLiveUi();

    const activeLang = normalizeConversationLang(langSelect.value);
    const result = await liveClient.connect({
      sessionId: activeSessionId,
      profileId: state.profileId,
      action,
      interactionMode: currentSettings.interaction_mode || "live_audio",
      languageMode: activeLang,
      provider: currentSettings.provider || "local",
      model: currentSettings.live_model || null,
      voice: currentSettings.live_voice || null,
      speakRecapTurnId: speakRecapTurnId || null,
    });

    if (result && result.error && result.error.code && result.error.code !== "WS_ERROR") {
      state.notifyStatus(
        formatFriendlyError(
          result.error.code,
          result.error.message || t("err.WS_ERROR")
        ),
        true
      );
    }
    const diag = liveClient.getDiagnostics();
    audioBlocked = diag.audioContextState === "suspended";
    syncLiveUi();
    return result;
  }

  async function handleResumeFlow(selectedThread = null) {
    if (!activeSessionId || !state.profileId || isPauseResumeBusy) {
      return;
    }
    // Synchronously unlock AudioContext on click gesture BEFORE any await
    const unlockRes = liveClient.unlockAudio();
    audioBlocked = !unlockRes.unlocked;
    isPauseResumeBusy = true;
    syncLiveUi();

    try {
      const resumed = await resumeSession(activeSessionId, {
        profile_id: state.profileId,
        selected_thread: selectedThread || null,
      });
      await refreshSettingsState();
      const [detailRes, listRes] = await Promise.all([
        getSessionDetail(activeSessionId),
        listSessions(state.profileId),
      ]);
      activeDetail = detailRes;
      sessions = sortSessionsDescending(listRes.sessions || sessions);
      renderSessionSelect();
      renderActiveSession();

      let liveRes = null;
      if (currentSettings.interaction_mode !== "text_fallback") {
        liveRes = await connectLiveForActiveSession({
          action: "resume",
          speakRecapTurnId: resumed.resume_turn ? resumed.resume_turn.id : null,
        });
      } else {
        audioCtrl.speakText(resumed.resume_prompt, {
          lang: getSpeechLangForMode(langSelect.value),
        });
      }

      if (typeof state.onDataChanged === "function") {
        state.onDataChanged("interview");
      }
      if (!liveRes || !liveRes.error) {
        notifyKey("interview.statusSessionResumed");
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    } finally {
      isPauseResumeBusy = false;
      syncLiveUi();
    }
  }

  function renderPauseRecapCard() {
    recapMetaEl.replaceChildren();
    resumeChipsEl.replaceChildren();

    if (!activeDetail || activeDetail.session?.status !== "paused") {
      pauseRecapCard.classList.add("hidden");
      return;
    }

    const session = activeDetail.session;
    const snap = session.active_thread_snapshot || {};
    pauseRecapCard.classList.remove("hidden");
    recapHeading.textContent = t("interview.pauseRecapTitle");
    recapStatusBadge.textContent = t("interview.pausedBadge");
    recapSummaryEl.textContent =
      session.pause_summary || t("interview.pausedDefaultSummary");

    const metaEntries = [];
    if (snap.last_topic_label) {
      metaEntries.push({
        key: "interview.recapLastTopic",
        val: snap.last_topic_label,
      });
    }
    if (snap.last_user_snippet) {
      metaEntries.push({
        key: "interview.recapLastMemory",
        val: snap.last_user_snippet,
      });
    }
    if (snap.last_biographer_question) {
      metaEntries.push({
        key: "interview.recapOpenQuestion",
        val: snap.last_biographer_question,
      });
    }
    if (snap.draft_user_text) {
      metaEntries.push({
        key: "interview.recapSavedDraft",
        val: snap.draft_user_text,
      });
      if (!textarea.value.trim()) {
        textarea.value = snap.draft_user_text;
      }
      typeDetails.open = true;
    }
    for (const entry of metaEntries) {
      const line = el("div", "pause-recap-line", t(entry.key, { val: entry.val }));
      line.dataset.recapKey = entry.key;
      line.dataset.recapVal = String(entry.val);
      recapMetaEl.appendChild(line);
    }

    const chips =
      Array.isArray(snap.active_threads) && snap.active_threads.length > 0
        ? snap.active_threads.slice(0, 3)
        : defaultResumeChips(session.language_mode || langSelect.value, snap.paused_affect);

    for (const chipLabel of chips) {
      const chipBtn = el("button", "resume-chip", chipLabel);
      chipBtn.type = "button";
      chipBtn.addEventListener("click", () => {
        void handleResumeFlow(chipLabel);
      });
      resumeChipsEl.appendChild(chipBtn);
    }
  }

  function renderPendingAudio() {
    pendingAudioBox.replaceChildren();
    if (!pendingAudio) {
      pendingAudioBox.classList.add("hidden");
      return;
    }
    typeDetails.open = true;
    pendingAudioBox.classList.remove("hidden");
    const badge = el("span", "badge badge-sage", t("interview.voiceClipReady"));
    badge.dataset.pendingAudioBadge = "true";
    const audioEl = document.createElement("audio");
    audioEl.controls = true;
    audioEl.preload = "metadata";
    audioEl.src = pendingAudio.playback_url;
    const clearBtn = el("button", "btn-ghost btn-sm", t("interview.clearAudioBtn"));
    clearBtn.type = "button";
    clearBtn.dataset.clearAudioBtn = "true";
    clearBtn.addEventListener("click", () => {
      pendingAudio = null;
      renderPendingAudio();
    });
    pendingAudioBox.appendChild(badge);
    pendingAudioBox.appendChild(audioEl);
    pendingAudioBox.appendChild(clearBtn);
  }

  function renderSessionSelect() {
    sessions = sortSessionsDescending(sessions);
    sessionSelect.replaceChildren();
    sessionSelect.disabled = false;
    if (sessions.length === 0) {
      const emptyOpt = el("option", null, t("interview.noSessionsOption"));
      emptyOpt.value = "";
      emptyOpt.selected = true;
      sessionSelect.appendChild(emptyOpt);
      sessionSelect.value = "";
      return;
    }
    for (const s of sessions) {
      const opt = el("option", null, formatSessionOptionLabel(s));
      opt.value = s.id;
      opt.dataset.sessionNumber = String(s.session_number ?? "");
      opt.dataset.sessionStatus = String(s.status || "");
      if (s.id === activeSessionId) {
        opt.selected = true;
      }
      sessionSelect.appendChild(opt);
    }
    if (activeSessionId && sessions.some((s) => s.id === activeSessionId)) {
      sessionSelect.value = activeSessionId;
    } else if (sessions.length > 0) {
      sessionSelect.value = sessions[0].id;
    }
  }

  function renderActiveSession() {
    transcriptEl.replaceChildren();
    suggestionsBox.replaceChildren();

    updateGoalBannerTexts();

    if (!activeDetail) {
      resetRawLogsDrawer({ close: !activeSessionId });
      renderPauseRecapCard();
      syncLiveUi();
      if (nextPreview) {
        for (const s of nextPreview.adaptive_suggestions || []) {
          const chip = el("button", "suggestion-chip", s);
          chip.type = "button";
          chip.addEventListener("click", () => {
            textarea.value = s;
            textarea.focus();
          });
          suggestionsBox.appendChild(chip);
        }
      }
      const emptyHint = el("p", "muted-text", t("interview.emptyFeedHint"));
      emptyHint.dataset.emptyFeedHint = "true";
      transcriptEl.appendChild(emptyHint);
      return;
    }

    const { turns, adaptive_suggestions: suggestions } = activeDetail;

    if (activeSessionId && state.profileId) {
      rawLogsDetails.classList.remove("hidden");
      updateRawLogsExportLinks();
    } else {
      resetRawLogsDrawer({ close: true });
    }
    renderPauseRecapCard();
    syncLiveUi();

    for (const turn of turns) {
      const bubble = el("article", `turn-bubble role-${turn.role}`);
      bubble.dataset.turnId = turn.id;
      bubble.dataset.turnRole = turn.role;

      const meta = el("div", "turn-meta");
      const leftMeta = el("div", "pill-list");
      const speakerEl = el(
        "strong",
        null,
        turn.role === "assistant"
          ? t("interview.speakerAssistant")
          : t("interview.speakerUser")
      );
      speakerEl.dataset.turnSpeaker = "true";
      leftMeta.appendChild(speakerEl);
      leftMeta.appendChild(el("span", "badge", turn.script_mode));

      const affectBadge = el(
        "span",
        turn.affect_tag === "grief_loss" ? "badge badge-grief" : "badge badge-muted"
      );
      affectBadge.dataset.affectTag = turn.affect_tag || "neutral_detail";
      affectBadge.appendChild(document.createTextNode(formatAffectLabel(turn.affect_tag)));
      affectBadge.appendChild(el("span", "sr-only", ` ${turn.affect_tag}`));
      leftMeta.appendChild(affectBadge);

      if (turn.role === "assistant") {
        leftMeta.appendChild(
          el("span", "badge badge-sage", `${turn.engine_used}:${turn.provider}`)
        );
      }

      const rightMeta = el("div", "form-actions");
      if (turn.role === "assistant" && turn.text) {
        const speakBtn = el("button", "btn-ghost btn-sm", t("interview.readAloudBtn"));
        speakBtn.type = "button";
        speakBtn.dataset.readAloudBtn = "true";
        speakBtn.addEventListener("click", () => {
          const spoke = audioCtrl.speakText(turn.text, turn.tts_hints);
          if (!spoke) {
            notifyKey("interview.statusTtsUnavailable");
          }
        });
        rightMeta.appendChild(speakBtn);
      }
      meta.appendChild(leftMeta);
      meta.appendChild(rightMeta);
      bubble.appendChild(meta);

      if (turn.text && turn.text.trim()) {
        bubble.appendChild(el("p", "turn-text", turn.text));
      } else if (turn.audio_id) {
        const audioOnlyNote = el(
          "p",
          "turn-text muted-text",
          t("interview.audioOnlyTurn")
        );
        audioOnlyNote.dataset.audioOnlyTurn = "true";
        bubble.appendChild(audioOnlyNote);
      }

      if (turn.audio_id) {
        const audioWrap = el("div", "audio-player-box");
        const player = document.createElement("audio");
        player.controls = true;
        player.preload = "metadata";
        player.src = getAudioStreamUrl(turn.audio_id);
        audioWrap.appendChild(player);
        const statusBadge = el(
          "span",
          "badge badge-muted",
          t("interview.transcriptStatus", { status: turn.transcript_status })
        );
        statusBadge.dataset.transcriptStatus = String(turn.transcript_status || "");
        audioWrap.appendChild(statusBadge);
        bubble.appendChild(audioWrap);
      }

      transcriptEl.appendChild(bubble);
    }

    for (const suggestion of suggestions || []) {
      const chip = el("button", "suggestion-chip", suggestion);
      chip.type = "button";
      chip.addEventListener("click", () => {
        textarea.value = suggestion;
        textarea.focus();
      });
      suggestionsBox.appendChild(chip);
    }

    transcriptEl.scrollTop = transcriptEl.scrollHeight;
  }

  function applyI18n() {
    sessionLabel.textContent = t("interview.sessionsLabel");
    sessionSelect.setAttribute("aria-label", t("interview.sessionSelectAria"));
    langLabel.textContent = t("interview.langLabel");
    langSelect.setAttribute("aria-label", t("interview.langSelectAria"));
    newSessionBtn.textContent = t("interview.newSessionBtn");

    for (const opt of langSelect.options) {
      if (opt.dataset && opt.dataset.langKey) {
        opt.textContent = t(opt.dataset.langKey);
      }
    }

    if (sessions.length === 0) {
      for (const opt of sessionSelect.options) {
        if (!opt.value) {
          opt.textContent = t("interview.noSessionsOption");
        }
      }
    } else {
      const byId = new Map(sessions.map((s) => [s.id, s]));
      for (const opt of sessionSelect.options) {
        const s = byId.get(opt.value);
        if (s) {
          opt.textContent = formatSessionOptionLabel(s);
        }
      }
    }

    updateGoalBannerTexts();

    liveBar.setAttribute("aria-label", t("interview.liveStudioAria"));
    vuMeter.setAttribute("aria-label", t("interview.vuAria"));
    syncLiveUi();
    if (lastCaptionMeta && captionPreview.textContent) {
      captionPreview.textContent =
        lastCaptionMeta.role === "user"
          ? t("interview.captionYou", { text: lastCaptionMeta.text })
          : t("interview.captionAssistant", { text: lastCaptionMeta.text });
    }

    pauseRecapCard.setAttribute("aria-label", t("interview.pauseRecapAria"));
    recapHeading.textContent = t("interview.pauseRecapTitle");
    recapStatusBadge.textContent = t("interview.pausedBadge");
    resumeBtn.textContent = t("interview.resumeBtn");
    if (activeDetail?.session?.status === "paused") {
      recapSummaryEl.textContent =
        activeDetail.session.pause_summary || t("interview.pausedDefaultSummary");
      for (const line of recapMetaEl.querySelectorAll(".pause-recap-line[data-recap-key]")) {
        line.textContent = t(line.dataset.recapKey, {
          val: line.dataset.recapVal || "",
        });
      }
    }

    // Update transcript feed chrome strictly in place without replaceChildren()
    const emptyHint = transcriptEl.querySelector("[data-empty-feed-hint='true']");
    if (emptyHint) {
      emptyHint.textContent = t("interview.emptyFeedHint");
    }
    for (const bubble of transcriptEl.querySelectorAll(".turn-bubble")) {
      const role = bubble.dataset.turnRole;
      const speakerEl = bubble.querySelector("[data-turn-speaker='true']");
      if (speakerEl) {
        speakerEl.textContent =
          role === "assistant"
            ? t("interview.speakerAssistant")
            : t("interview.speakerUser");
      }
      const readBtn = bubble.querySelector("[data-read-aloud-btn='true']");
      if (readBtn) {
        readBtn.textContent = t("interview.readAloudBtn");
      }
      const affectBadge = bubble.querySelector("[data-affect-tag]");
      if (affectBadge) {
        const labelText = formatAffectLabel(affectBadge.dataset.affectTag);
        if (affectBadge.firstChild && affectBadge.firstChild.nodeType === Node.TEXT_NODE) {
          affectBadge.firstChild.nodeValue = labelText;
        }
      }
      const audioOnlyNode = bubble.querySelector("[data-audio-only-turn='true']");
      if (audioOnlyNode) {
        audioOnlyNode.textContent = t("interview.audioOnlyTurn");
      }
      const statusNode = bubble.querySelector("[data-transcript-status]");
      if (statusNode) {
        statusNode.textContent = t("interview.transcriptStatus", {
          status: statusNode.dataset.transcriptStatus || "",
        });
      }
    }

    typeSummary.textContent = t("interview.typeInsteadSummary");
    inputLabel.textContent = t("interview.composerLabel");
    textarea.placeholder = t("interview.composerPlaceholder");
    recordBtn.textContent = audioCtrl.isRecording()
      ? t("interview.stopRecordBtn")
      : t("interview.recordBtn");
    if (!audioCtrl.isSupported) {
      recordBtn.title = t("interview.recordUnsupportedTitle");
    }
    uploadBtn.textContent = t("interview.uploadAudioBtn");
    sendBtn.textContent = t("interview.sendBtn");

    const pendingBadge = pendingAudioBox.querySelector("[data-pending-audio-badge='true']");
    if (pendingBadge) {
      pendingBadge.textContent = t("interview.voiceClipReady");
    }
    const clearAudioBtn = pendingAudioBox.querySelector("[data-clear-audio-btn='true']");
    if (clearAudioBtn) {
      clearAudioBtn.textContent = t("interview.clearAudioBtn");
    }

    rawLogsSummary.textContent = PROVENANCE_LABELS.logs_summary;
    rawLogsInterimSpan.textContent = PROVENANCE_LABELS.logs_include_interim;
    exportJsonlLink.textContent = PROVENANCE_LABELS.logs_download_jsonl;
    exportJsonLink.textContent = t("interview.logsDownloadJson");

    const rawEmpty = rawLogsListEl.querySelector("[data-raw-logs-empty='true']");
    if (rawEmpty) {
      rawEmpty.textContent = PROVENANCE_LABELS.logs_empty;
    }
    const rawLoading = rawLogsListEl.querySelector("[data-raw-logs-loading='true']");
    if (rawLoading) {
      rawLoading.textContent = t("interview.loading");
    }
    for (const sp of rawLogsListEl.querySelectorAll("[data-raw-log-speaker]")) {
      sp.textContent = formatRawLogSpeaker(sp.dataset.rawLogSpeaker);
    }
    for (const ev of rawLogsListEl.querySelectorAll("[data-raw-log-event]")) {
      ev.textContent = formatTranscriptEventLabel(ev.dataset.rawLogEvent);
    }
    for (const ib of rawLogsListEl.querySelectorAll("[data-raw-log-interim='true']")) {
      ib.textContent = t("interview.interimBadge");
    }
    for (const ap of rawLogsListEl.querySelectorAll("[data-raw-log-audio-placeholder='true']")) {
      ap.textContent = t("interview.audioClipPlaceholder");
    }
  }

  window.addEventListener("biographer:uilang", () => {
    applyI18n();
  });

  langSelect.addEventListener("change", () => {
    const mode = normalizeConversationLang(langSelect.value);
    if (langSelect.value !== mode) {
      langSelect.value = mode;
    }
    if (activeDetail?.session) {
      activeDetail.session.language_mode = mode;
      updateGoalBannerTexts();
    }
    liveClient.setLanguageMode(mode);
    notifyKey("interview.statusLangUpdated", { lang: formatLanguageName(mode) });
  });

  sessionSelect.addEventListener("change", () => {
    const selectedId = sessionSelect.value;
    if (!selectedId || selectedId === activeSessionId) {
      return;
    }
    void loadSession(selectedId);
  });

  async function loadSession(sessionId) {
    const prevSessionId = activeSessionId;
    teardownLive();
    if (!sessionId) {
      activeSessionId = null;
      activeDetail = null;
      resetRawLogsDrawer({ close: true });
      renderSessionSelect();
      typeDetails.open = currentSettings.interaction_mode === "text_fallback";
      renderActiveSession();
      return;
    }
    if (sessionId !== prevSessionId) {
      activeSessionId = sessionId;
      resetRawLogsDrawer({ close: true });
    }
    try {
      activeSessionId = sessionId;
      activeDetail = await getSessionDetail(sessionId);
      if (activeDetail?.session) {
        const normLang = normalizeConversationLang(activeDetail.session.language_mode);
        langSelect.value = normLang;
        liveClient.setLanguageMode(normLang);
      }
      lastCaptionMeta = null;
      captionPreview.textContent = "";
      renderSessionSelect();
      typeDetails.open = currentSettings.interaction_mode === "text_fallback";
      renderActiveSession();
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.SESSION_NOT_FOUND")),
        true
      );
    }
  }

  async function createAndSelectSession(extraPayload = {}) {
    if (!state.profileId) {
      return null;
    }
    const mode = normalizeConversationLang(langSelect.value);
    const created = await createSession(state.profileId, {
      language_mode: mode,
      ...extraPayload,
    });
    const listRes = await listSessions(state.profileId);
    sessions = sortSessionsDescending(listRes.sessions || []);
    await loadSession(created.id);
    if (typeof state.onDataChanged === "function") {
      state.onDataChanged("interview");
    }
    return created;
  }

  async function handleAudioUpload(blobOrFile, filename, durationMs, caption = "") {
    if (!state.profileId) {
      return;
    }
    const asset = await uploadAudio(state.profileId, blobOrFile, filename, durationMs);
    pendingAudio = {
      id: asset.id,
      playback_url: asset.playback_url || getAudioStreamUrl(asset.id),
      caption,
      hadBrowserCaption: Boolean(caption),
    };
    if (caption && !textarea.value.trim()) {
      textarea.value = caption;
    }
    renderPendingAudio();
    notifyKey("interview.statusAudioUploaded", { bytes: asset.size_bytes });
  }

  newSessionBtn.addEventListener("click", async () => {
    if (isBusy || !state.profileId) {
      return;
    }
    // Synchronously teardown any previous live session and unlock AudioContext BEFORE any await
    teardownLive();
    const unlockRes = liveClient.unlockAudio();
    audioBlocked = !unlockRes.unlocked;

    isBusy = true;
    newSessionBtn.disabled = true;
    try {
      await refreshSettingsState();
      const created = await createAndSelectSession();
      if (created) {
        let liveRes = null;
        if (currentSettings.interaction_mode !== "text_fallback") {
          liveRes = await connectLiveForActiveSession({ action: "greeting" });
        }
        if (!liveRes || !liveRes.error) {
          notifyKey("interview.statusSessionStarted", { title: created.title });
        }
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    } finally {
      isBusy = false;
      newSessionBtn.disabled = false;
      syncLiveUi();
    }
  });

  orbBtn.addEventListener("click", async () => {
    if (
      !state.profileId ||
      isBusy ||
      isPauseResumeBusy ||
      isModeToggleBusy ||
      liveUiState === "connecting"
    ) {
      return;
    }
    const unlockRes = liveClient.unlockAudio();
    audioBlocked = !unlockRes.unlocked;

    const sessionStatus = activeDetail?.session?.status || null;
    const isTextFallback = currentSettings.interaction_mode === "text_fallback";
    const diag = liveClient.getDiagnostics();
    const wsOpen = diag.wsReadyState === WebSocket.OPEN;
    const effectiveState =
      sessionStatus === "paused"
        ? "paused"
        : isTextFallback
          ? "text_fallback"
          : liveUiState;

    if (!activeSessionId) {
      isBusy = true;
      newSessionBtn.disabled = true;
      syncLiveUi();
      try {
        await refreshSettingsState();
        const created = await createAndSelectSession();
        if (created) {
          let liveRes = null;
          if (currentSettings.interaction_mode !== "text_fallback") {
            liveRes = await connectLiveForActiveSession({ action: "greeting" });
          }
          if (!liveRes || !liveRes.error) {
            notifyKey("interview.statusSessionStarted", { title: created.title });
          }
        }
      } catch (err) {
        state.notifyStatus(
          formatFriendlyError(err?.code, err?.message || t("err.generic")),
          true
        );
      } finally {
        isBusy = false;
        newSessionBtn.disabled = false;
        syncLiveUi();
      }
      return;
    }

    if (sessionStatus === "paused") {
      await handleResumeFlow(null);
      return;
    }

    if (isTextFallback) {
      isModeToggleBusy = true;
      modeToggleBtn.disabled = true;
      const previousMode = currentSettings.interaction_mode || "text_fallback";
      currentSettings = { ...currentSettings, interaction_mode: "live_audio" };
      if (!textarea.value.trim() && !pendingAudio) {
        typeDetails.open = false;
      }
      syncLiveUi();
      try {
        const updated = await updateSettings(state.profileId, {
          provider: currentSettings.provider || "local",
          interaction_mode: "live_audio",
        });
        currentSettings = updated;
        if (typeof state.onDataChanged === "function") {
          state.onDataChanged("settings");
        }
        syncLiveUi();
        if (activeSessionId && activeDetail?.session?.status === "active") {
          const turns = activeDetail?.turns || [];
          const latestAssistantTurn = [...turns]
            .reverse()
            .find((turn) => turn.role === "assistant" && turn.text);
          if (turns.length <= 1) {
            await connectLiveForActiveSession({ action: "greeting" });
          } else {
            await connectLiveForActiveSession({
              action: "listen",
              speakRecapTurnId: latestAssistantTurn?.id || null,
            });
          }
        }
        notifyKey("interview.statusModeLive");
      } catch (err) {
        currentSettings = { ...currentSettings, interaction_mode: previousMode };
        syncLiveUi();
        state.notifyStatus(
          formatFriendlyError(err?.code, err?.message || t("err.generic")),
          true
        );
      } finally {
        isModeToggleBusy = false;
        modeToggleBtn.disabled = false;
        syncLiveUi();
      }
      return;
    }

    if (
      wsOpen &&
      (effectiveState === "assistant_speaking" ||
        effectiveState === "greeting_and_chatting" ||
        diag.activeSources > 0 ||
        diag.ttsPlaybackActive)
    ) {
      liveClient.interrupt("manual");
      syncLiveUi();
      return;
    }

    if (wsOpen) {
      isMicMuted = liveClient.setMuted(!isMicMuted);
      syncLiveUi();
      return;
    }

    isBusy = true;
    syncLiveUi();
    try {
      const turns = activeDetail?.turns || [];
      const latestAssistantTurn = [...turns]
        .reverse()
        .find((turn) => turn.role === "assistant" && turn.text);
      if (turns.length <= 1) {
        await connectLiveForActiveSession({ action: "greeting" });
      } else {
        await connectLiveForActiveSession({
          action: "listen",
          speakRecapTurnId: latestAssistantTurn?.id || null,
        });
      }
    } finally {
      isBusy = false;
      syncLiveUi();
    }
  });

  modeToggleBtn.addEventListener("click", async () => {
    if (!state.profileId || isModeToggleBusy) {
      return;
    }
    isModeToggleBusy = true;
    modeToggleBtn.disabled = true;
    const previousMode = currentSettings.interaction_mode || "live_audio";
    const nextMode =
      previousMode === "text_fallback" ? "live_audio" : "text_fallback";
    currentSettings = { ...currentSettings, interaction_mode: nextMode };
    if (nextMode === "live_audio") {
      const unlockRes = liveClient.unlockAudio();
      audioBlocked = !unlockRes.unlocked;
      if (!textarea.value.trim() && !pendingAudio) {
        typeDetails.open = false;
      }
    } else {
      teardownLive();
    }
    syncLiveUi();

    try {
      const updated = await updateSettings(state.profileId, {
        provider: currentSettings.provider || "local",
        interaction_mode: nextMode,
      });
      currentSettings = updated;
      if (typeof state.onDataChanged === "function") {
        state.onDataChanged("settings");
      }
      syncLiveUi();
      if (
        nextMode === "live_audio" &&
        activeSessionId &&
        activeDetail?.session?.status === "active"
      ) {
        await connectLiveForActiveSession({ action: "listen" });
      }
      notifyKey(
        nextMode === "live_audio"
          ? "interview.statusModeLive"
          : "interview.statusModeText"
      );
    } catch (err) {
      currentSettings = { ...currentSettings, interaction_mode: previousMode };
      syncLiveUi();
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    } finally {
      isModeToggleBusy = false;
      modeToggleBtn.disabled = false;
      syncLiveUi();
    }
  });

  enableAudioBtn.addEventListener("click", async () => {
    const unlockRes = liveClient.unlockAudio();
    audioBlocked = !unlockRes.unlocked;
    syncLiveUi();
    const diag = liveClient.getDiagnostics();
    if (
      currentSettings.interaction_mode !== "text_fallback" &&
      activeSessionId &&
      activeDetail?.session?.status === "active" &&
      diag.wsReadyState !== WebSocket.OPEN &&
      diag.wsReadyState !== WebSocket.CONNECTING
    ) {
      await connectLiveForActiveSession({ action: "listen" });
    }
  });

  muteBtn.addEventListener("click", () => {
    isMicMuted = liveClient.setMuted(!isMicMuted);
    syncLiveUi();
  });

  interruptBtn.addEventListener("click", () => {
    liveClient.interrupt("manual");
    syncLiveUi();
  });

  pauseBtn.addEventListener("click", async () => {
    if (!activeSessionId || !state.profileId || isPauseResumeBusy) {
      return;
    }
    isPauseResumeBusy = true;
    syncLiveUi();
    const draft = textarea.value.trim();
    try {
      teardownLive();
      await pauseSession(activeSessionId, {
        profile_id: state.profileId,
        draft_user_text: draft || null,
        reason: "user_pause",
      });
      const [detailRes, listRes] = await Promise.all([
        getSessionDetail(activeSessionId),
        listSessions(state.profileId),
      ]);
      activeDetail = detailRes;
      sessions = sortSessionsDescending(listRes.sessions || sessions);
      liveUiState = "paused";
      renderSessionSelect();
      renderActiveSession();
      refreshOpenRawLogsIfNeeded();
      notifyKey("interview.statusSessionPaused");
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    } finally {
      isPauseResumeBusy = false;
      syncLiveUi();
    }
  });

  resumeBtn.addEventListener("click", () => {
    void handleResumeFlow(null);
  });

  recordBtn.addEventListener("click", async () => {
    if (!state.profileId) {
      return;
    }
    try {
      if (!audioCtrl.isRecording()) {
        const diag = liveClient.getDiagnostics();
        micMutedBeforeRecord = diag.muted;
        liveClient.setMuted(true);
        isMicMuted = true;
        if (diag.activeSources > 0 || diag.state === "assistant_speaking") {
          liveClient.interrupt("record_clip");
        }
        syncLiveUi();

        const speechLang = getSpeechLangForMode(langSelect.value);
        recordBtn.disabled = true;
        const recStart = await audioCtrl.startRecording({
          speechLang,
          getSpeechLang: () => getSpeechLangForMode(langSelect.value),
          onCaption: (liveText) => {
            if (liveText) {
              textarea.value = liveText;
            }
          },
        });
        if (!recStart || !recStart.recording || !audioCtrl.isRecording()) {
          resetRecordBtnUi();
          const postDiag = liveClient.getDiagnostics();
          isMicMuted =
            postDiag.wsReadyState === WebSocket.OPEN
              ? liveClient.setMuted(micMutedBeforeRecord)
              : false;
          syncLiveUi();
          return;
        }
        recordBtn.disabled = false;
        recordBtn.textContent = t("interview.stopRecordBtn");
        recordBtn.classList.add("btn-recording");
        notifyKey("interview.statusRecording");
      } else {
        recordBtn.disabled = true;
        const recorded = await audioCtrl.stopRecording();
        resetRecordBtnUi();

        isMicMuted = liveClient.setMuted(micMutedBeforeRecord);
        syncLiveUi();

        if (recorded && recorded.blob && recorded.blob.size > 0) {
          await handleAudioUpload(
            recorded.blob,
            recorded.filename,
            recorded.durationMs,
            recorded.caption
          );
        } else {
          state.notifyStatus(
            formatFriendlyError("EMPTY_AUDIO", t("err.EMPTY_AUDIO")),
            true
          );
        }
      }
    } catch (err) {
      const postDiag = liveClient.getDiagnostics();
      isMicMuted =
        postDiag.wsReadyState === WebSocket.OPEN
          ? liveClient.setMuted(micMutedBeforeRecord)
          : false;
      resetRecordBtnUi();
      syncLiveUi();
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    }
  });

  uploadBtn.addEventListener("click", () => {
    fileInput.click();
  });

  fileInput.addEventListener("change", async () => {
    const file = fileInput.files && fileInput.files[0];
    fileInput.value = "";
    if (!file || !state.profileId) {
      return;
    }
    try {
      await handleAudioUpload(file, file.name, null, "");
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    }
  });

  composer.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    if (isBusy || !state.profileId) {
      return;
    }
    const rawText = textarea.value;
    const trimmedText = rawText.trim();
    if (!trimmedText && !pendingAudio) {
      notifyKey("interview.statusNeedInput", null, true);
      return;
    }

    isBusy = true;
    sendBtn.disabled = true;
    try {
      if (!activeSessionId) {
        liveClient.unlockAudio();
        await createAndSelectSession();
      }

      const activeLang = normalizeConversationLang(langSelect.value);
      const sessionStatus = activeDetail?.session?.status || "active";
      const useLiveWs =
        !pendingAudio &&
        currentSettings.interaction_mode !== "text_fallback" &&
        sessionStatus === "active";

      if (useLiveWs && liveClient.sendText(trimmedText, activeLang)) {
        textarea.value = "";
        pendingTextTurnCount += 1;
        notifyKey("interview.statusSendingLive");
        return;
      }

      // REST fallback when pendingAudio exists, WS is connecting/closed, text_fallback, or paused
      const diag = liveClient.getDiagnostics();
      if (diag.activeSources > 0 || diag.state === "assistant_speaking") {
        liveClient.interrupt("text_input");
      }

      let transcriptStatus = "none";
      if (pendingAudio) {
        if (!trimmedText) {
          transcriptStatus = "none";
        } else if (pendingAudio.hadBrowserCaption && trimmedText === pendingAudio.caption) {
          transcriptStatus = "browser_caption";
        } else {
          transcriptStatus = "user_edited";
        }
      }

      const payload = {
        user_text: trimmedText,
        audio_id: pendingAudio ? pendingAudio.id : null,
        transcript_status: transcriptStatus,
        language_mode: activeLang,
      };
      const turnPair = await submitTurn(activeSessionId, payload);
      textarea.value = "";
      pendingAudio = null;
      renderPendingAudio();
      activeDetail = await getSessionDetail(activeSessionId);
      renderActiveSession();
      refreshOpenRawLogsIfNeeded();
      if (typeof state.onDataChanged === "function") {
        state.onDataChanged("interview");
      }
      const extractedCount = (turnPair.extracted_memories || []).length;
      notifyKey("interview.statusTurnSaved", {
        affect: formatAffectLabel(turnPair.assistant_turn.affect_tag),
        count: extractedCount,
      });
      isBusy = false;
      sendBtn.disabled = false;
    } catch (err) {
      isBusy = false;
      sendBtn.disabled = false;
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    }
  });

  async function refresh() {
    if (!state.profileId) {
      teardownLive();
      sessions = [];
      activeSessionId = null;
      activeDetail = null;
      nextPreview = null;
      resetRawLogsDrawer({ close: true });
      langSelect.value = normalizeConversationLang("hinglish");
      liveClient.setLanguageMode(langSelect.value);
      renderSessionSelect();
      renderActiveSession();
      return;
    }
    try {
      const [listRes, previewRes, settingsRes] = await Promise.all([
        listSessions(state.profileId),
        getNextSessionPreview(state.profileId),
        getSettings(state.profileId),
      ]);
      currentSettings = settingsRes;
      sessions = sortSessionsDescending(listRes.sessions || []);
      nextPreview = previewRes;
      const stillValid = sessions.some((s) => s.id === activeSessionId);
      if (stillValid && activeSessionId) {
        activeDetail = await getSessionDetail(activeSessionId);
        renderSessionSelect();
        renderActiveSession();
        refreshOpenRawLogsIfNeeded();
      } else if (sessions.length > 0) {
        await loadSession(sessions[0].id);
      } else {
        teardownLive();
        activeSessionId = null;
        activeDetail = null;
        resetRawLogsDrawer({ close: true });
        langSelect.value = normalizeConversationLang(settingsRes?.preferred_language);
        liveClient.setLanguageMode(langSelect.value);
        renderSessionSelect();
        typeDetails.open = currentSettings.interaction_mode === "text_fallback";
        renderActiveSession();
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    }
  }

  async function startFocusedSession({ focusChapterId = null, focusAnnotationId = null } = {}) {
    if (!state.profileId) {
      return;
    }
    teardownLive();
    liveClient.unlockAudio();
    try {
      await refreshSettingsState();
      const created = await createAndSelectSession({
        focus_chapter_id: focusChapterId,
        focus_annotation_id: focusAnnotationId,
      });
      if (created) {
        let liveRes = null;
        if (currentSettings.interaction_mode !== "text_fallback") {
          liveRes = await connectLiveForActiveSession({ action: "greeting" });
        }
        if (!liveRes || !liveRes.error) {
          notifyKey("interview.statusSessionStarted", { title: created.title });
        }
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("err.generic")),
        true
      );
    }
  }

  function resetForProfileSwitch() {
    teardownLive();
    pendingAudio = null;
    renderPendingAudio();
    textarea.value = "";
    currentSettings = {
      provider: "local",
      interaction_mode: "live_audio",
      live_model: null,
      live_voice: null,
    };
    typeDetails.open = false;
    lastCaptionMeta = null;
    captionPreview.textContent = "";
    activeSessionId = null;
    activeDetail = null;
    nextPreview = null;
    sessions = [];
    isPauseResumeBusy = false;
    resetRawLogsDrawer({ close: true });
    resetRecordBtnUi();
    langSelect.value = normalizeConversationLang("hinglish");
    liveClient.setLanguageMode(langSelect.value);
    renderPauseRecapCard();
    syncLiveUi();
  }

  return {
    refresh,
    refreshSettings: refreshSettingsState,
    startFocusedSession,
    teardownLive,
    resetForProfileSwitch,
    applyI18n,
  };
}

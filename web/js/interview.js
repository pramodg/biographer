/**
 * Interview Studio UI controller (M7-web).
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
  formatLiveStateLabel,
  formatTimestampUtc,
  formatTranscriptEventLabel,
  syncDocumentLang,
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
  const useHindi = languageMode === "hindi";
  if (pausedAffect === "grief_loss") {
    return useHindi
      ? ["कोई शांत या सुकून देने वाली याद", "उनकी कोई कोमल आदत या सीख"]
      : ["Koi shant ya sukoon dene wali yaad", "Unki koi komal aadat ya seekh"];
  }
  return useHindi
    ? ["बचपन के घर की कोई याद", "परिवार या मित्रों का कोई किस्सा", "स्कूल या कॉलेज के दिन"]
    : ["Bachpan ke ghar ki koi yaad", "Parivar ya doston ka koi kissa", "School ya college ke din"];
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
  let pendingTextTurnCount = 0;
  let rawLogsEpoch = 0;
  let rawLogsLoadedSessionId = null;
  let rawLogsLoadedInterim = null;

  container.replaceChildren();

  const layout = el("div", "studio-layout");

  // Left sidebar: Language + Session List
  const sidebar = el("aside", "sidebar-card");
  const sideHeader = el("div", "section-header");
  sideHeader.appendChild(el("h2", null, "बातचीत · Sessions"));
  const newSessionBtn = el("button", "btn-primary btn-sm", "नया सत्र · + New Session");
  newSessionBtn.id = "new-session-btn";
  newSessionBtn.type = "button";
  sideHeader.appendChild(newSessionBtn);
  sidebar.appendChild(sideHeader);

  const langGroup = el("div", "field-group");
  langGroup.style.marginBottom = "0.8rem";
  const langLabel = el("label", null, "भाषा · Language Mode");
  langLabel.htmlFor = "interview-lang-select";
  const langSelect = el("select");
  langSelect.id = "interview-lang-select";
  for (const [val, label] of [
    ["auto", "Auto (Hindi & Hinglish)"],
    ["hinglish", "Hinglish (Roman)"],
    ["hindi", "Hindi (देवनागरी)"],
  ]) {
    const opt = el("option", null, label);
    opt.value = val;
    langSelect.appendChild(opt);
  }
  syncDocumentLang(langSelect.value);
  langSelect.addEventListener("change", () => {
    syncDocumentLang(langSelect.value);
  });
  langGroup.appendChild(langLabel);
  langGroup.appendChild(langSelect);
  sidebar.appendChild(langGroup);

  const sessionListEl = el("div", "list-stack");
  sessionListEl.id = "session-list";
  sidebar.appendChild(sessionListEl);

  // Main pane
  const mainPane = el("div");

  // Session Goal & Opening Hook banner
  const goalBanner = el("div", "goal-banner");
  goalBanner.id = "session-goal-banner";
  const goalTitle = el("h3", null, "Session Goal");
  const goalText = el("div", "muted-text");
  goalText.id = "session-goal-text";
  const hookText = el("div", null, "");
  hookText.id = "session-opening-hook";
  hookText.style.marginTop = "0.35rem";
  hookText.style.fontStyle = "italic";
  goalBanner.appendChild(goalTitle);
  goalBanner.appendChild(goalText);
  goalBanner.appendChild(hookText);
  mainPane.appendChild(goalBanner);

  // Live Studio Bar + Voice Stage Orb / VU Meter
  const liveBar = el("section", "live-studio-bar");
  liveBar.id = "live-studio-bar";
  liveBar.setAttribute("aria-label", "Live Voice Studio");

  const stageRow = el("div", "live-stage-row");

  const voiceStage = el("div", "voice-stage");
  voiceStage.id = "live-voice-stage";
  voiceStage.dataset.liveState = "idle";

  const voiceOrb = el("div", "voice-orb");
  voiceOrb.setAttribute("aria-hidden", "true");
  voiceOrb.appendChild(el("div", "voice-orb-ring"));
  voiceOrb.appendChild(el("div", "voice-orb-core"));
  voiceStage.appendChild(voiceOrb);

  const stageMeta = el("div", "voice-stage-meta");
  const badgeRow = el("div", "pill-list");
  const liveStateBadge = el("span", "badge live-state-badge", formatLiveStateLabel("idle"));
  liveStateBadge.id = "live-state-badge";
  liveStateBadge.dataset.liveState = "idle";
  badgeRow.appendChild(liveStateBadge);
  stageMeta.appendChild(badgeRow);

  const vuMeter = el("div", "live-vu-meter");
  vuMeter.id = "live-vu-meter";
  vuMeter.setAttribute("aria-label", "Microphone input level");
  const vuFill = el("div", "live-vu-fill");
  vuFill.id = "live-vu-fill";
  vuMeter.appendChild(vuFill);
  stageMeta.appendChild(vuMeter);

  voiceStage.appendChild(stageMeta);
  stageRow.appendChild(voiceStage);

  const liveActions = el("div", "live-controls-row");
  const modeToggleBtn = el("button", "btn-secondary btn-sm", "मोड: सीधी बात · Live Voice");
  modeToggleBtn.id = "live-mode-toggle";
  modeToggleBtn.type = "button";

  const enableAudioBtn = el("button", "btn-primary btn-sm hidden", "आवाज़ चालू करें · Click to Enable Audio");
  enableAudioBtn.id = "live-enable-audio-btn";
  enableAudioBtn.type = "button";

  const muteBtn = el("button", "btn-ghost btn-sm hidden", "माइक बंद · Mute Mic");
  muteBtn.id = "live-mute-btn";
  muteBtn.type = "button";

  const interruptBtn = el("button", "btn-ghost btn-sm hidden", "बीच में बोलें · Interrupt");
  interruptBtn.id = "live-interrupt-btn";
  interruptBtn.type = "button";

  const pauseBtn = el("button", "btn-secondary btn-sm hidden", "रोकें · Pause");
  pauseBtn.id = "live-pause-btn";
  pauseBtn.type = "button";

  liveActions.appendChild(modeToggleBtn);
  liveActions.appendChild(enableAudioBtn);
  liveActions.appendChild(muteBtn);
  liveActions.appendChild(interruptBtn);
  liveActions.appendChild(pauseBtn);
  stageRow.appendChild(liveActions);

  liveBar.appendChild(stageRow);

  const captionPreview = el("div", "live-caption-preview muted-text", "");
  captionPreview.id = "live-caption-preview";
  liveBar.appendChild(captionPreview);

  mainPane.appendChild(liveBar);

  // Back-in-Flow Pause Recap Card
  const pauseRecapCard = el("section", "pause-recap-card hidden");
  pauseRecapCard.id = "pause-recap-card";
  pauseRecapCard.setAttribute("aria-label", "Paused Session Recap");

  const recapHeader = el("div", "section-header");
  recapHeader.appendChild(el("h3", null, "जहाँ से छोड़ा था · Back-in-Flow Recap"));
  const recapStatusBadge = el("span", "badge badge-paused", "रुका हुआ · Paused");
  recapStatusBadge.id = "pause-recap-badge";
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
  const resumeBtn = el("button", "btn-primary", "बातचीत जारी रखें · Resume & Speak");
  resumeBtn.id = "live-resume-btn";
  resumeBtn.type = "button";
  recapActions.appendChild(resumeBtn);
  pauseRecapCard.appendChild(recapActions);

  mainPane.appendChild(pauseRecapCard);

  // Transcript feed
  const transcriptEl = el("div", "transcript-feed");
  transcriptEl.id = "transcript-feed";
  mainPane.appendChild(transcriptEl);

  // Adaptive suggestion chips
  const suggestionsBox = el("div", "pill-list");
  suggestionsBox.id = "adaptive-suggestions";
  suggestionsBox.style.marginBottom = "0.75rem";
  mainPane.appendChild(suggestionsBox);

  // Composer
  const composer = el("form", "composer-box");
  composer.id = "interview-composer";

  const inputLabel = el(
    "label",
    "muted-text",
    "अपनी याद लिखें या बोलकर सुनाएं · Share a memory in Hinglish, Hindi, or voice:"
  );
  inputLabel.htmlFor = "interview-input";
  composer.appendChild(inputLabel);

  const textarea = el("textarea");
  textarea.id = "interview-input";
  textarea.rows = 3;
  textarea.placeholder =
    "Apne bachpan, ghar, ya kisi khaas yaad ke baare mein batayein... (या देवनागरी में लिखें)";
  composer.appendChild(textarea);

  const pendingAudioBox = el("div", "audio-player-box hidden");
  pendingAudioBox.id = "interview-pending-audio";
  composer.appendChild(pendingAudioBox);

  const controlsRow = el("div", "composer-controls");
  const mediaBtns = el("div", "form-actions");

  const recordBtn = el("button", "btn-secondary", "आवाज़ रिकॉर्ड करें · Record Voice");
  recordBtn.id = "interview-record-btn";
  recordBtn.type = "button";
  if (!audioCtrl.isSupported) {
    recordBtn.disabled = true;
    recordBtn.title = "MediaRecorder unavailable in this browser";
  }

  const fileInput = el("input");
  fileInput.id = "interview-audio-file";
  fileInput.type = "file";
  fileInput.accept = "audio/webm,audio/ogg,audio/wav,audio/mp4,audio/mpeg";
  fileInput.className = "hidden";

  const uploadBtn = el("button", "btn-ghost btn-sm", "फ़ाइल चुनें · Upload Audio");
  uploadBtn.id = "interview-upload-audio-btn";
  uploadBtn.type = "button";

  mediaBtns.appendChild(recordBtn);
  mediaBtns.appendChild(uploadBtn);
  mediaBtns.appendChild(fileInput);

  const sendBtn = el("button", "btn-primary", "भेजें · Send Turn");
  sendBtn.id = "interview-send-btn";
  sendBtn.type = "submit";

  controlsRow.appendChild(mediaBtns);
  controlsRow.appendChild(sendBtn);
  composer.appendChild(controlsRow);

  mainPane.appendChild(composer);

  // Raw Timestamped Transcript Logs Drawer (hidden when !activeSessionId)
  const rawLogsDetails = el("details", "provenance-details hidden");
  rawLogsDetails.id = "session-raw-logs-details";
  const rawLogsSummary = el("summary", null, PROVENANCE_LABELS.logs_summary);
  const rawLogsDrawer = el("div", "provenance-drawer");

  const rawLogsToolbar = el("div", "raw-logs-toolbar");
  const rawLogsInterimLabel = el("label", "checkbox-row");
  rawLogsInterimLabel.htmlFor = "session-raw-logs-interim-toggle";
  const rawLogsInterimCheckbox = el("input");
  rawLogsInterimCheckbox.id = "session-raw-logs-interim-toggle";
  rawLogsInterimCheckbox.type = "checkbox";
  rawLogsInterimCheckbox.checked = false;
  rawLogsInterimLabel.appendChild(rawLogsInterimCheckbox);
  rawLogsInterimLabel.appendChild(el("span", null, PROVENANCE_LABELS.logs_include_interim));

  const rawLogsExportActions = el("div", "form-actions");
  const exportJsonlLink = el("a", "btn-ghost", PROVENANCE_LABELS.logs_download_jsonl);
  exportJsonlLink.id = "session-raw-logs-export-jsonl";
  exportJsonlLink.setAttribute("download", "");
  const exportJsonLink = el("a", "btn-ghost", "JSON डाउनलोड करें · Download JSON");
  exportJsonLink.id = "session-raw-logs-export-json";
  exportJsonLink.setAttribute("download", "");
  rawLogsExportActions.appendChild(exportJsonlLink);
  rawLogsExportActions.appendChild(exportJsonLink);

  rawLogsToolbar.appendChild(rawLogsInterimLabel);
  rawLogsToolbar.appendChild(rawLogsExportActions);
  rawLogsDrawer.appendChild(rawLogsToolbar);

  const rawLogsListEl = el("div", "raw-logs-list");
  rawLogsListEl.id = "session-raw-logs-list";
  rawLogsDrawer.appendChild(rawLogsListEl);

  rawLogsDetails.appendChild(rawLogsSummary);
  rawLogsDetails.appendChild(rawLogsDrawer);
  mainPane.appendChild(rawLogsDetails);

  layout.appendChild(sidebar);
  layout.appendChild(mainPane);
  container.appendChild(layout);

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

  function renderRawLogsList(logs) {
    rawLogsListEl.replaceChildren();
    const list = Array.isArray(logs) ? logs : [];
    if (list.length === 0) {
      rawLogsListEl.appendChild(el("p", "muted-text", PROVENANCE_LABELS.logs_empty));
      return;
    }
    for (const log of list) {
      const row = el("div", "raw-log-row");
      const meta = el("div", "raw-log-meta");
      meta.appendChild(el("span", "badge", `#${log.seq} · ${log.speaker}`));
      meta.appendChild(
        el("span", "badge badge-sage", formatTranscriptEventLabel(log.event_type))
      );
      if (!log.is_final) {
        meta.appendChild(el("span", "badge badge-muted", "interim"));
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

      const textVal =
        log.raw_text && String(log.raw_text).length > 0
          ? String(log.raw_text)
          : log.audio_id
            ? "[audio clip]"
            : "—";
      row.appendChild(el("p", "raw-log-text", textVal));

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
    rawLogsListEl.replaceChildren(el("p", "muted-text", "Loading..."));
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
    recordBtn.textContent = "आवाज़ रिकॉर्ड करें · Record Voice";
    recordBtn.classList.remove("btn-recording");
    recordBtn.disabled = !audioCtrl.isSupported;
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

    modeToggleBtn.textContent = isTextFallback
      ? "मोड: लिखें या क्लिप · Text & Clips"
      : "मोड: सीधी बात · Live Voice";
    modeToggleBtn.disabled = isModeToggleBusy;

    muteBtn.textContent = isMicMuted ? "माइक खोलें · Unmute Mic" : "माइक बंद · Mute Mic";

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
        diag.activeSources === 0);
    pauseBtn.disabled = !isActiveSession || isPauseResumeBusy;

    const needsAudioEnable =
      !isTextFallback &&
      isActiveSession &&
      (audioBlocked || (!wsOpen && liveUiState !== "connecting"));
    enableAudioBtn.classList.toggle("hidden", !needsAudioEnable);
    if (needsAudioEnable) {
      enableAudioBtn.textContent = "आवाज़ चालू करें · Click to Enable Audio";
    }
  }

  const liveClient = createLiveSessionClient({
    audioController: audioCtrl,
    enableSpeechCaption: true,
    speechLang: langSelect.value === "hindi" ? "hi-IN" : "en-IN",
    getSpeechLang: () => (langSelect.value === "hindi" ? "hi-IN" : "en-IN"),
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
        captionPreview.textContent = `You: ${msg.text}`;
      }
    },
    onAssistantSpeak: (msg) => {
      if (msg && msg.text) {
        assistantCaptionAccum = msg.text;
        captionPreview.textContent = `Biographer: ${msg.text}`;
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
      captionPreview.textContent = `Biographer: ${assistantCaptionAccum}`;
    },
    onAssistantInterrupted: () => {
      isInitialGreeting = false;
      assistantCaptionAccum = "";
      liveUiState = "listening";
      syncLiveUi();
      state.notifyStatus("Biographer interrupted — listening to you.");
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
        renderSessionList();
        refreshOpenRawLogsIfNeeded();
        if (typeof state.onDataChanged === "function") {
          state.onDataChanged("interview");
        }
        const affect = msg?.turn_pair?.assistant_turn?.affect_tag || "neutral_detail";
        const memCount = (msg?.turn_pair?.extracted_memories || []).length;
        state.notifyStatus(
          `बात सहेजी गई · Live turn saved (${affect}; ${memCount} memory updates).`
        );
      } catch (err) {
        state.notifyStatus(
          formatFriendlyError(err?.code, err?.message || "Could not refresh transcript."),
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
          sessions = listRes.sessions || sessions;
          renderSessionList();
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
          sessions = listRes.sessions || sessions;
          renderSessionList();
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
      state.notifyStatus(
        `माइक उपलब्ध नहीं है — आप लिखकर या रिकॉर्ड करके बात कर सकते हैं। Microphone unavailable (${reason}); continuing with Audio-Out + Text/Clip fallback.`
      );
    },
    onError: (err) => {
      releasePendingComposerLock();
      const code = err?.code || "LIVE_ERROR";
      const message = err?.message || "Live audio error occurred.";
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

    const result = await liveClient.connect({
      sessionId: activeSessionId,
      profileId: state.profileId,
      action,
      interactionMode: currentSettings.interaction_mode || "live_audio",
      languageMode: langSelect.value,
      provider: currentSettings.provider || "local",
      model: currentSettings.live_model || null,
      voice: currentSettings.live_voice || null,
      speakRecapTurnId: speakRecapTurnId || null,
    });

    if (result && result.error && result.error.code && result.error.code !== "WS_ERROR") {
      state.notifyStatus(
        formatFriendlyError(
          result.error.code,
          result.error.message || "Failed to connect live."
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
      sessions = listRes.sessions || sessions;
      renderSessionList();
      renderActiveSession();

      let liveRes = null;
      if (currentSettings.interaction_mode !== "text_fallback") {
        liveRes = await connectLiveForActiveSession({
          action: "resume",
          speakRecapTurnId: resumed.resume_turn ? resumed.resume_turn.id : null,
        });
      } else {
        audioCtrl.speakText(resumed.resume_prompt);
      }

      if (typeof state.onDataChanged === "function") {
        state.onDataChanged("interview");
      }
      if (!liveRes || !liveRes.error) {
        state.notifyStatus("बातचीत फिर शुरू हो गई है · Session resumed — back in flow.");
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Could not resume session."),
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
    recapSummaryEl.textContent =
      session.pause_summary || "Session paused safely. Resume whenever you feel ready.";

    const metaItems = [];
    if (snap.last_topic_label) {
      metaItems.push(`Last topic: ${snap.last_topic_label}`);
    }
    if (snap.last_user_snippet) {
      metaItems.push(`Your last memory: "${snap.last_user_snippet}"`);
    }
    if (snap.last_biographer_question) {
      metaItems.push(`Open question: ${snap.last_biographer_question}`);
    }
    if (snap.draft_user_text) {
      metaItems.push(`Saved draft: "${snap.draft_user_text}"`);
      if (!textarea.value.trim()) {
        textarea.value = snap.draft_user_text;
      }
    }
    for (const line of metaItems) {
      recapMetaEl.appendChild(el("div", "pause-recap-line", line));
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
    pendingAudioBox.classList.remove("hidden");
    const badge = el("span", "badge badge-sage", "रिकॉर्डिंग तैयार · Voice clip ready");
    const audioEl = document.createElement("audio");
    audioEl.controls = true;
    audioEl.preload = "metadata";
    audioEl.src = pendingAudio.playback_url;
    const clearBtn = el("button", "btn-ghost btn-sm", "हटाएं · Clear Audio");
    clearBtn.type = "button";
    clearBtn.addEventListener("click", () => {
      pendingAudio = null;
      renderPendingAudio();
    });
    pendingAudioBox.appendChild(badge);
    pendingAudioBox.appendChild(audioEl);
    pendingAudioBox.appendChild(clearBtn);
  }

  function renderSessionList() {
    sessionListEl.replaceChildren();
    if (sessions.length === 0) {
      sessionListEl.appendChild(
        el(
          "p",
          "muted-text",
          "अभी कोई बातचीत नहीं हुई है — शुरू करने के लिए '+ New Session' दबाएं। No sessions yet."
        )
      );
      return;
    }
    for (const s of sessions) {
      const btn = el("button", "nav-item-btn");
      btn.type = "button";
      btn.dataset.sessionId = s.id;
      if (s.id === activeSessionId) {
        btn.classList.add("active");
      }
      const titleRow = el("strong", null, s.title);
      const subWrap = el("div", "pill-list");
      subWrap.appendChild(
        el("span", "muted-text", `सत्र · Session ${s.session_number} · ${s.language_mode}`)
      );
      if (s.status === "paused") {
        subWrap.appendChild(el("span", "badge badge-paused", "रुका हुआ · Paused"));
      }
      btn.appendChild(titleRow);
      btn.appendChild(subWrap);
      btn.addEventListener("click", () => {
        void loadSession(s.id);
      });
      sessionListEl.appendChild(btn);
    }
  }

  function renderActiveSession() {
    transcriptEl.replaceChildren();
    suggestionsBox.replaceChildren();

    if (!activeDetail) {
      resetRawLogsDrawer({ close: !activeSessionId });
      renderPauseRecapCard();
      syncLiveUi();
      if (nextPreview) {
        goalTitle.textContent = `अगले सत्र की झलक · Next Session Preview (Session ${nextPreview.session_number})`;
        goalText.textContent = nextPreview.session_goal;
        hookText.textContent = nextPreview.opening_hook;
        for (const s of nextPreview.adaptive_suggestions || []) {
          const chip = el("button", "suggestion-chip", s);
          chip.type = "button";
          chip.addEventListener("click", () => {
            textarea.value = s;
            textarea.focus();
          });
          suggestionsBox.appendChild(chip);
        }
      } else {
        goalTitle.textContent = "जीवनीकार में आपका स्वागत है · Welcome to Biographer";
        goalText.textContent =
          "अपनी जीवन कथा शुरू करने के लिए नया सत्र शुरू करें। Start a new session to begin your life story interview.";
        hookText.textContent = "";
      }
      transcriptEl.appendChild(
        el(
          "p",
          "muted-text",
          "शुरू करने के लिए '+ New Session' दबाएं या नीचे अपनी पहली याद लिखें। Click '+ New Session' or write your first memory below to start Session 1."
        )
      );
      return;
    }

    const { session, turns, adaptive_suggestions: suggestions } = activeDetail;
    goalTitle.textContent = `Session ${session.session_number} Goal (${session.language_mode})`;
    goalText.textContent = session.session_goal;
    hookText.textContent = `Opening Hook: ${session.opening_hook}`;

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

      const meta = el("div", "turn-meta");
      const leftMeta = el("div", "pill-list");
      leftMeta.appendChild(
        el("strong", null, turn.role === "assistant" ? "जीवनीकार · Biographer" : "आप · You")
      );
      leftMeta.appendChild(el("span", "badge", turn.script_mode));
      const affectBadge = el(
        "span",
        turn.affect_tag === "grief_loss" ? "badge badge-grief" : "badge badge-muted"
      );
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
        const speakBtn = el("button", "btn-ghost btn-sm", "सुनें · Read Aloud");
        speakBtn.type = "button";
        speakBtn.addEventListener("click", () => {
          const spoke = audioCtrl.speakText(turn.text, turn.tts_hints);
          if (!spoke) {
            state.notifyStatus(
              "इस ब्राउज़र में बोलकर सुनाने वाली आवाज़ उपलब्ध नहीं है। Browser speech synthesis voices are unavailable in this environment."
            );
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
          "ऑडियो संदेश · [Audio-only turn — no transcript fabricated]"
        );
        bubble.appendChild(audioOnlyNote);
      }

      if (turn.audio_id) {
        const audioWrap = el("div", "audio-player-box");
        const player = document.createElement("audio");
        player.controls = true;
        player.preload = "metadata";
        player.src = getAudioStreamUrl(turn.audio_id);
        audioWrap.appendChild(player);
        audioWrap.appendChild(
          el("span", "badge badge-muted", `transcript: ${turn.transcript_status}`)
        );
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

  async function loadSession(sessionId) {
    const prevSessionId = activeSessionId;
    teardownLive();
    if (!sessionId) {
      activeSessionId = null;
      activeDetail = null;
      resetRawLogsDrawer({ close: true });
      syncDocumentLang(langSelect.value);
      renderSessionList();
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
      if (activeDetail?.session?.language_mode) {
        langSelect.value = activeDetail.session.language_mode;
      }
      syncDocumentLang(langSelect.value);
      captionPreview.textContent = "";
      renderSessionList();
      renderActiveSession();
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Failed to load session."),
        true
      );
    }
  }

  async function createAndSelectSession(extraPayload = {}) {
    if (!state.profileId) {
      return null;
    }
    const created = await createSession(state.profileId, {
      language_mode: langSelect.value,
      ...extraPayload,
    });
    const listRes = await listSessions(state.profileId);
    sessions = listRes.sessions || [];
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
    state.notifyStatus(`Audio uploaded (${asset.size_bytes} bytes).`);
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
          state.notifyStatus(`Started ${created.title}.`);
        }
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Could not create session."),
        true
      );
    } finally {
      isBusy = false;
      newSessionBtn.disabled = false;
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
      state.notifyStatus(
        nextMode === "live_audio"
          ? "सीधी बातचीत मोड चालू · Switched to Live Voice mode."
          : "लिखने व रिकॉर्ड क्लिप मोड चालू · Switched to Text & Voice Clips mode."
      );
    } catch (err) {
      currentSettings = { ...currentSettings, interaction_mode: previousMode };
      syncLiveUi();
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Failed to switch mode."),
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
      sessions = listRes.sessions || sessions;
      liveUiState = "paused";
      renderSessionList();
      renderActiveSession();
      refreshOpenRawLogsIfNeeded();
      state.notifyStatus("बातचीत सुरक्षित रोकी गई · Session paused — your thread and draft are saved.");
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Could not pause session."),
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

        const speechLang = langSelect.value === "hindi" ? "hi-IN" : "en-IN";
        recordBtn.disabled = true;
        const recStart = await audioCtrl.startRecording({
          speechLang,
          getSpeechLang: () => (langSelect.value === "hindi" ? "hi-IN" : "en-IN"),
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
        recordBtn.textContent = "रिकॉर्डिंग रोकें · Stop Recording";
        recordBtn.classList.add("btn-recording");
        state.notifyStatus("आवाज़ रिकॉर्ड हो रही है… बोलिए · Recording audio from microphone...");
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
            formatFriendlyError("EMPTY_AUDIO", "Recorded audio was empty."),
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
        formatFriendlyError(err?.code, err?.message || "Audio capture error."),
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
        formatFriendlyError(err?.code, err?.message || "Audio upload error."),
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
      state.notifyStatus(
        "कृपया कुछ लिखें या आवाज़ रिकॉर्ड करें · Please write a response or attach a voice recording.",
        true
      );
      return;
    }

    isBusy = true;
    sendBtn.disabled = true;
    try {
      if (!activeSessionId) {
        liveClient.unlockAudio();
        await createAndSelectSession();
      }

      const sessionStatus = activeDetail?.session?.status || "active";
      const useLiveWs =
        !pendingAudio &&
        currentSettings.interaction_mode !== "text_fallback" &&
        sessionStatus === "active";

      if (useLiveWs && liveClient.sendText(trimmedText, langSelect.value)) {
        textarea.value = "";
        pendingTextTurnCount += 1;
        state.notifyStatus("Sending live turn...");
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
        language_mode: langSelect.value,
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
      state.notifyStatus(
        `Turn saved (${turnPair.assistant_turn.affect_tag}; ${extractedCount} memory updates).`
      );
      isBusy = false;
      sendBtn.disabled = false;
    } catch (err) {
      isBusy = false;
      sendBtn.disabled = false;
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Turn submission failed."),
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
      langSelect.value = "auto";
      syncDocumentLang(langSelect.value);
      renderSessionList();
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
      sessions = listRes.sessions || [];
      nextPreview = previewRes;
      const stillValid = sessions.some((s) => s.id === activeSessionId);
      if (stillValid && activeSessionId) {
        activeDetail = await getSessionDetail(activeSessionId);
        syncDocumentLang(langSelect.value);
        renderSessionList();
        renderActiveSession();
        refreshOpenRawLogsIfNeeded();
      } else if (sessions.length > 0) {
        await loadSession(sessions[sessions.length - 1].id);
      } else {
        teardownLive();
        activeSessionId = null;
        activeDetail = null;
        resetRawLogsDrawer({ close: true });
        langSelect.value = settingsRes?.preferred_language || "auto";
        syncDocumentLang(langSelect.value);
        renderSessionList();
        renderActiveSession();
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Could not load sessions."),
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
          state.notifyStatus(`Focused interview started: ${created.title}`);
        }
      }
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Could not start focused session."),
        true
      );
    }
  }

  function resetForProfileSwitch() {
    teardownLive();
    pendingAudio = null;
    renderPendingAudio();
    textarea.value = "";
    captionPreview.textContent = "";
    activeSessionId = null;
    activeDetail = null;
    nextPreview = null;
    sessions = [];
    isPauseResumeBusy = false;
    resetRawLogsDrawer({ close: true });
    resetRecordBtnUi();
    renderPauseRecapCard();
    syncLiveUi();
  }

  return {
    refresh,
    refreshSettings: refreshSettingsState,
    startFocusedSession,
    teardownLive,
    resetForProfileSwitch,
  };
}

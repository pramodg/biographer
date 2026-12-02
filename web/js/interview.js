/**
 * Interview Studio UI controller (M7-web).
 */

import {
  createSession,
  getAudioStreamUrl,
  getNextSessionPreview,
  getSessionDetail,
  listSessions,
  submitTurn,
  uploadAudio,
} from "./api.js";
import { createAudioController } from "./audio.js";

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

export function mountInterviewView(container, state) {
  const audioCtrl = createAudioController();
  let sessions = [];
  let activeSessionId = null;
  let activeDetail = null;
  let nextPreview = null;
  let pendingAudio = null; // { id, playback_url, caption, hadBrowserCaption }
  let isBusy = false;

  container.replaceChildren();

  const layout = el("div", "studio-layout");

  // Left sidebar: Language + Session List
  const sidebar = el("aside", "sidebar-card");
  const sideHeader = el("div", "section-header");
  sideHeader.appendChild(el("h2", null, "Sessions"));
  const newSessionBtn = el("button", "btn-primary btn-sm", "+ New Session");
  newSessionBtn.id = "new-session-btn";
  newSessionBtn.type = "button";
  sideHeader.appendChild(newSessionBtn);
  sidebar.appendChild(sideHeader);

  const langGroup = el("div", "field-group");
  langGroup.style.marginBottom = "0.8rem";
  const langLabel = el("label", null, "Language / Script Mode");
  langLabel.htmlFor = "interview-lang-select";
  const langSelect = el("select");
  langSelect.id = "interview-lang-select";
  for (const [val, label] of [
    ["auto", "Auto (Code-Mixed)"],
    ["hinglish", "Hinglish (Roman)"],
    ["hindi", "Hindi (देवनागरी)"],
  ]) {
    const opt = el("option", null, label);
    opt.value = val;
    langSelect.appendChild(opt);
  }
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

  const inputLabel = el("label", "muted-text", "Share a memory in Hinglish, Hindi, or voice:");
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

  const recordBtn = el("button", "btn-secondary", "Record Voice");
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

  const uploadBtn = el("button", "btn-ghost btn-sm", "Upload Audio");
  uploadBtn.id = "interview-upload-audio-btn";
  uploadBtn.type = "button";

  mediaBtns.appendChild(recordBtn);
  mediaBtns.appendChild(uploadBtn);
  mediaBtns.appendChild(fileInput);

  const sendBtn = el("button", "btn-primary", "Send Turn");
  sendBtn.id = "interview-send-btn";
  sendBtn.type = "submit";

  controlsRow.appendChild(mediaBtns);
  controlsRow.appendChild(sendBtn);
  composer.appendChild(controlsRow);

  mainPane.appendChild(composer);

  layout.appendChild(sidebar);
  layout.appendChild(mainPane);
  container.appendChild(layout);

  function renderPendingAudio() {
    pendingAudioBox.replaceChildren();
    if (!pendingAudio) {
      pendingAudioBox.classList.add("hidden");
      return;
    }
    pendingAudioBox.classList.remove("hidden");
    const badge = el("span", "badge badge-sage", "Voice clip ready");
    const audioEl = document.createElement("audio");
    audioEl.controls = true;
    audioEl.preload = "metadata";
    audioEl.src = pendingAudio.playback_url;
    const clearBtn = el("button", "btn-ghost btn-sm", "Clear Audio");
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
        el("p", "muted-text", "No sessions yet. Click '+ New Session' to begin.")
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
      const subRow = el(
        "span",
        "muted-text",
        `Session ${s.session_number} · ${s.language_mode}`
      );
      btn.appendChild(titleRow);
      btn.appendChild(subRow);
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
      if (nextPreview) {
        goalTitle.textContent = `Next Session Preview (Session ${nextPreview.session_number})`;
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
        goalTitle.textContent = "Welcome to Biographer";
        goalText.textContent = "Start a new session to begin your life story interview.";
        hookText.textContent = "";
      }
      transcriptEl.appendChild(
        el(
          "p",
          "muted-text",
          "Click '+ New Session' or write your first memory below to start Session 1."
        )
      );
      return;
    }

    const { session, turns, adaptive_suggestions: suggestions } = activeDetail;
    goalTitle.textContent = `Session ${session.session_number} Goal (${session.language_mode})`;
    goalText.textContent = session.session_goal;
    hookText.textContent = `Opening Hook: ${session.opening_hook}`;

    for (const turn of turns) {
      const bubble = el("article", `turn-bubble role-${turn.role}`);
      bubble.dataset.turnId = turn.id;

      const meta = el("div", "turn-meta");
      const leftMeta = el("div", "pill-list");
      leftMeta.appendChild(
        el("strong", null, turn.role === "assistant" ? "Biographer" : "You")
      );
      leftMeta.appendChild(el("span", "badge", turn.script_mode));
      const affectBadge = el(
        "span",
        turn.affect_tag === "grief_loss" ? "badge badge-grief" : "badge badge-muted",
        turn.affect_tag
      );
      leftMeta.appendChild(affectBadge);
      if (turn.role === "assistant") {
        leftMeta.appendChild(
          el("span", "badge badge-sage", `${turn.engine_used}:${turn.provider}`)
        );
      }

      const rightMeta = el("div", "form-actions");
      if (turn.role === "assistant" && turn.text) {
        const speakBtn = el("button", "btn-ghost btn-sm", "Read Aloud");
        speakBtn.type = "button";
        speakBtn.addEventListener("click", () => {
          const spoke = audioCtrl.speakText(turn.text, turn.tts_hints);
          if (!spoke) {
            state.notifyStatus(
              "Browser speech synthesis voices are unavailable in this environment."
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
          "[Audio-only turn — no transcript fabricated]"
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
    if (!sessionId) {
      activeSessionId = null;
      activeDetail = null;
      renderSessionList();
      renderActiveSession();
      return;
    }
    try {
      activeSessionId = sessionId;
      activeDetail = await getSessionDetail(sessionId);
      renderSessionList();
      renderActiveSession();
    } catch (err) {
      state.notifyStatus(`Failed to load session: ${err.message}`, true);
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
    isBusy = true;
    newSessionBtn.disabled = true;
    try {
      const created = await createAndSelectSession();
      if (created) {
        state.notifyStatus(`Started ${created.title}.`);
      }
    } catch (err) {
      state.notifyStatus(`Could not create session: ${err.message}`, true);
    } finally {
      isBusy = false;
      newSessionBtn.disabled = false;
    }
  });

  recordBtn.addEventListener("click", async () => {
    if (!state.profileId) {
      return;
    }
    try {
      if (!audioCtrl.isRecording()) {
        const speechLang = langSelect.value === "hindi" ? "hi-IN" : "en-IN";
        await audioCtrl.startRecording({
          speechLang,
          onCaption: (liveText) => {
            if (liveText) {
              textarea.value = liveText;
            }
          },
        });
        recordBtn.textContent = "Stop Recording";
        recordBtn.classList.add("btn-recording");
        state.notifyStatus("Recording audio from microphone...");
      } else {
        recordBtn.disabled = true;
        const recorded = await audioCtrl.stopRecording();
        recordBtn.textContent = "Record Voice";
        recordBtn.classList.remove("btn-recording");
        recordBtn.disabled = false;
        if (recorded && recorded.blob && recorded.blob.size > 0) {
          await handleAudioUpload(
            recorded.blob,
            recorded.filename,
            recorded.durationMs,
            recorded.caption
          );
        } else {
          state.notifyStatus("Recorded audio was empty.", true);
        }
      }
    } catch (err) {
      recordBtn.textContent = "Record Voice";
      recordBtn.classList.remove("btn-recording");
      recordBtn.disabled = false;
      state.notifyStatus(`Audio capture error: ${err.message}`, true);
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
      state.notifyStatus(`Audio upload error: ${err.message}`, true);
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
      state.notifyStatus("Please write a response or attach a voice recording.", true);
      return;
    }

    isBusy = true;
    sendBtn.disabled = true;
    try {
      if (!activeSessionId) {
        await createAndSelectSession();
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
      if (typeof state.onDataChanged === "function") {
        state.onDataChanged("interview");
      }
      const extractedCount = (turnPair.extracted_memories || []).length;
      state.notifyStatus(
        `Turn saved (${turnPair.assistant_turn.affect_tag}; ${extractedCount} memory updates).`
      );
    } catch (err) {
      state.notifyStatus(`Turn submission failed: ${err.message}`, true);
    } finally {
      isBusy = false;
      sendBtn.disabled = false;
    }
  });

  async function refresh() {
    if (!state.profileId) {
      sessions = [];
      activeSessionId = null;
      activeDetail = null;
      nextPreview = null;
      renderSessionList();
      renderActiveSession();
      return;
    }
    try {
      const [listRes, previewRes] = await Promise.all([
        listSessions(state.profileId),
        getNextSessionPreview(state.profileId),
      ]);
      sessions = listRes.sessions || [];
      nextPreview = previewRes;
      const stillValid = sessions.some((s) => s.id === activeSessionId);
      if (stillValid && activeSessionId) {
        await loadSession(activeSessionId);
      } else if (sessions.length > 0) {
        await loadSession(sessions[sessions.length - 1].id);
      } else {
        activeSessionId = null;
        activeDetail = null;
        renderSessionList();
        renderActiveSession();
      }
    } catch (err) {
      state.notifyStatus(`Could not load sessions: ${err.message}`, true);
    }
  }

  async function startFocusedSession({ focusChapterId = null, focusAnnotationId = null } = {}) {
    if (!state.profileId) {
      return;
    }
    try {
      const created = await createAndSelectSession({
        focus_chapter_id: focusChapterId,
        focus_annotation_id: focusAnnotationId,
      });
      if (created) {
        state.notifyStatus(`Focused interview started: ${created.title}`);
      }
    } catch (err) {
      state.notifyStatus(`Could not start focused session: ${err.message}`, true);
    }
  }

  // [A-TEAM-STUB:M5] Wire Live Audio default bar, greeting_and_chatting start flow, Pause/Resume/Interrupt controls, and #interview-record-btn live-VAD pause coexistence

  return {
    refresh,
    startFocusedSession,
  };
}

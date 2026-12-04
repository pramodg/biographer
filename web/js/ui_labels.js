/**
 * Single-language UI strings (English / Hindi), error guidance, and text-scale helpers (LOCKED).
 */

export const TEXT_SCALE_STORAGE_KEY = "biographer.textScale";
export const UI_LANG_STORAGE_KEY = "biographer_ui_lang";

const VALID_TEXT_SCALES = new Set(["normal", "large", "xlarge"]);
const VALID_UI_LANGS = new Set(["en", "hi"]);

let memoryUiLang = "en";

const EN_STRINGS = Object.freeze({
  // App shell & navigation
  "app.pageTitle": "Biographer — Life Story Studio",
  "app.brandTitle": "Biographer",
  "app.brandMark": "B",
  "app.subtitle": "Life Story Studio",
  "app.textScaleAria": "Text Size",
  "app.textScaleLabel": "Text",
  "app.textScaleNormalAria": "Normal text size (18px)",
  "app.textScaleLargeAria": "Large text size (21px)",
  "app.textScaleXlargeAria": "Extra-large text size (24px)",
  "app.uiLangLabel": "Display",
  "app.uiLangAria": "Display Language",
  "app.storytellerLabel": "Storyteller",
  "app.profileSelectAria": "Active Profile",
  "app.newProfileBtn": "+ New",
  "app.newProfilePanelAria": "Create New Profile",
  "app.newProfileNameLabel": "Display Name",
  "app.newProfileNamePlaceholder": "e.g. Meera Devi",
  "app.newProfileLangLabel": "Conversation Language",
  "app.newProfileBioLabel": "Bio Note (optional)",
  "app.newProfileBioPlaceholder": "Short context about the storyteller",
  "app.createProfileBtn": "Create Profile",
  "app.cancelBtn": "Cancel",
  "app.primaryNavAria": "Primary Views",
  "app.tabInterview": "Interview",
  "app.tabBook": "Book",
  "app.tabMemory": "Memory",
  "app.tabSettings": "Settings",
  "app.statusSwitchedProfile": "Switched to profile: {name}",
  "app.statusCreatedProfile": "Created and selected profile: {name}",
  "app.statusReady": "Backend {status} (v{version}) — Ready",
  "app.errCreateProfile": "Failed to create profile.",
  "app.errStartup": "Startup error.",
  "app.defaultBioNote": "Default storyteller profile",

  // Conversation audio language names
  "lang.hinglish": "Hinglish (Default)",
  "lang.hindi": "Hindi",
  "lang.english": "English",
  "lang.auto": "Hinglish (Auto)",

  // Live voice states
  "liveState.idle": "Ready to Listen",
  "liveState.connecting": "Connecting…",
  "liveState.greeting_and_chatting": "Greeting & Chatting",
  "liveState.assistant_speaking": "Speaking — Talk anytime to interrupt",
  "liveState.listening": "Listening — Speak freely",
  "liveState.user_speaking": "Listening to you…",
  "liveState.paused": "Paused",
  "liveState.text_fallback": "Type or Record Voice",

  // Affect tags
  "affect.nostalgia_warm": "Warm Nostalgia",
  "affect.grief_loss": "Tender Memory",
  "affect.struggle_conflict": "Strength & Struggle",
  "affect.pride_milestone": "Proud Milestone",
  "affect.hesitant_skip": "Gentle Pace",
  "affect.neutral_detail": "Story Detail",

  // Friendly errors
  "err.LLM_AUTH_ERROR":
    "Could not sign in with that API key; please check Settings or switch to Local mode.",
  "err.LLM_UPSTREAM_ERROR":
    "Could not reach the cloud service; you may continue using Local mode.",
  "err.UNSUPPORTED_PROVIDER":
    "Selected provider is not supported; please choose another in Settings.",
  "err.INVALID_BASE_URL":
    "The provider base URL looks invalid; please check Settings.",
  "err.INVALID_PROVIDER_URL":
    "The provider address looks invalid; please check Settings.",
  "err.INVALID_MODEL":
    "That model name looks invalid; please check Settings.",
  "err.INVALID_VOICE":
    "That voice name is not supported; please check Settings.",
  "err.UNSUPPORTED_LIVE_PROVIDER":
    "Live voice is not supported for this provider; please use Text & Voice Clips.",
  "err.UNSUPPORTED_AUDIO_TYPE":
    "Could not read that audio format; please record again.",
  "err.INVALID_AUDIO_SIGNATURE":
    "The audio file could not be verified; please record again.",
  "err.EMPTY_AUDIO":
    "No sound was recorded; please try speaking again.",
  "err.AUDIO_TOO_LARGE":
    "That audio clip is too large; please record a shorter clip.",
  "err.UNSUPPORTED_AUDIO_PROVIDER":
    "This provider requires text rather than audio clips.",
  "err.PROFILE_NOT_FOUND":
    "That storyteller profile could not be found.",
  "err.SESSION_NOT_FOUND":
    "That interview session could not be found.",
  "err.CHAPTER_NOT_FOUND":
    "That chapter could not be found.",
  "err.ANNOTATION_NOT_FOUND":
    "That highlight note could not be found.",
  "err.AUDIO_NOT_FOUND":
    "That audio recording could not be found.",
  "err.MEMORY_NOT_FOUND":
    "That memory item could not be found.",
  "err.REVISION_NOT_FOUND":
    "That chapter revision could not be found.",
  "err.SESSION_PAUSED":
    "This session is paused; tap Resume & Speak to continue.",
  "err.SESSION_COMPLETED":
    "This session is complete; please start a new session.",
  "err.VERSION_CONFLICT":
    "A newer chapter version already exists; please refresh.",
  "err.STALE_REVISION":
    "This note belongs to an older chapter draft; please select the current draft.",
  "err.NOTHING_TO_EXPAND":
    "Add a highlight note or custom instruction before expanding the chapter.",
  "err.TURN_CONFLICT":
    "Previous turn is still saving; please wait a moment and try again.",
  "err.CONNECT_TIMEOUT":
    "Live voice connection timed out; please retry or type your story.",
  "err.WS_ERROR":
    "Live audio connection had an issue; please reconnect or type.",
  "err.WS_QUERY_SECRET_FORBIDDEN":
    "For security, API keys cannot be passed in the connection address.",
  "err.SESSION_START_REQUIRED":
    "Session setup is required before speaking; please reconnect.",
  "err.INTERNAL_LIVE_ERROR":
    "Live voice hit an unexpected problem; please reconnect or type.",
  "err.VALIDATION_ERROR":
    "Please check the entered details and try again.",
  "err.genericWithCode": "Something went wrong ({code})",
  "err.generic": "Something went wrong; please try again.",

  // Memory types & valences
  "memType.person": "Person",
  "memType.place": "Place",
  "memType.era": "Era",
  "memType.theme": "Theme",
  "memType.sensory_cue": "Sensory Cue",
  "memType.open_thread": "Open Thread",
  "memType.style_pref": "Style Preference",
  "memType.fallback": "Memory",

  "memValence.warm": "Warm",
  "memValence.tender_grief": "Tender",
  "memValence.grief_loss": "Tender",
  "memValence.resilient_struggle": "Resilient",
  "memValence.proud": "Proud",
  "memValence.guarded": "Gentle",
  "memValence.neutral": "Neutral",

  // Memory statuses
  "status.active": "Active",
  "status.explored": "Explored",
  "status.resolved": "Resolved",
  "status.deferred": "Deferred",
  "status.archived": "Archived",

  // Life eras
  "era.none": "(none)",
  "era.all": "All Eras",
  "era.bachpan": "Childhood",
  "era.youth": "Youth",
  "era.career": "Career",
  "era.family": "Family",
  "era.milestones": "Milestones",
  "era.reflections": "Reflections",

  // Annotation intents & statuses
  "intent.expand": "Expand",
  "intent.correct_fact": "Correct Fact",
  "intent.change_tone": "Change Tone",
  "intent.add_detail": "Add Detail",
  "intent.praise": "Keep As-Is",
  "intentOption.expand": "Expand (add depth & warmth)",
  "intentOption.correct_fact": "Correct Fact (reconciles Timeline)",
  "intentOption.change_tone": "Change Tone",
  "intentOption.add_detail": "Add Detail",
  "intentOption.praise": "Praise / Keep As-Is",

  "annStatus.pending": "Pending",
  "annStatus.applied": "Applied",
  "annStatus.resolved": "Resolved",
  "annStatus.dismissed": "Dismissed",

  // Provenance & transcript log labels
  "provenance.turn": "Interview Turn",
  "provenance.transcript_log": "Raw Transcript",
  "provenance.annotation": "Book Highlight Note",
  "provenance.audio": "Voice Clip",
  "provenance.story_entry": "Story Entry",
  "provenance.memory_item": "Memory Graph",
  "provenance.chapter_revision": "Chapter Draft",
  "provenance.chapter_paragraph": "Paragraph Source",
  "provenance.summary_toggle": "View Sources & Timestamps",
  "provenance.no_sources": "No source records linked yet.",
  "provenance.logs_summary": "Raw Timestamped Transcript Logs",
  "provenance.logs_include_interim": "Include interim captions",
  "provenance.logs_download_jsonl": "Download JSONL",
  "provenance.logs_empty": "No transcript logs recorded yet.",

  // Transcript log event types
  "event.session.greeting": "Opening Greeting",
  "event.session.pause": "Session Paused",
  "event.session.resume": "Session Resumed",
  "event.turn.user": "Your Turn",
  "event.turn.user_transcribed": "Voice Transcribed",
  "event.turn.assistant": "Biographer Reply",
  "event.ws.user_caption_interim": "Live Caption (Interim)",
  "event.ws.user_caption_final": "Live Caption (Final)",
  "event.ws.input_commit": "Voice Input Committed",
  "event.ws.text_input": "Text Input Sent",
  "event.ws.assistant_speak": "Biographer Spoke",
  "event.ws.assistant_interrupted": "Interrupted (Barge-In)",
  "event.memory.created": "Memory Added",
  "event.memory.updated": "Memory Updated",
  "event.memory.deleted": "Memory Removed",
  "event.book.annotation_created": "Highlight Added",
  "event.book.annotation_updated": "Highlight Updated",
  "event.book.audio_transcribed": "Book Audio Transcribed",
  "event.book.expand": "Chapter Expanded",
  "event.book.restore": "Revision Restored",
  "event.fallback": "Transcript Event",

  // Interview Studio
  "interview.sessionsLabel": "Session",
  "interview.sessionSelectAria": "Select Interview Session",
  "interview.noSessionsOption": "No sessions yet — start a new one",
  "interview.sessionOption": "Session {num} ({date}) — {title}",
  "interview.sessionOptionPaused": "Session {num} ({date}) — {title} (Paused)",
  "interview.newSessionBtn": "+ New Session",
  "interview.langLabel": "Audio Language",
  "interview.langSelectAria": "Conversation Audio Language",
  "interview.liveStudioAria": "Live Voice Studio",
  "interview.vuAria": "Microphone input level",
  "interview.modeLive": "Mode: Live Voice",
  "interview.modeText": "Mode: Text & Clips",
  "interview.enableAudioBtn": "Enable Audio",
  "interview.muteBtn": "Mute Mic",
  "interview.unmuteBtn": "Unmute Mic",
  "interview.interruptBtn": "Interrupt",
  "interview.pauseBtn": "Pause",
  "interview.pauseRecapAria": "Paused Session Recap",
  "interview.pauseRecapTitle": "Back-in-Flow Recap",
  "interview.pausedBadge": "Paused",
  "interview.pausedDefaultSummary": "Session paused safely. Resume whenever you feel ready.",
  "interview.recapLastTopic": "Last topic: {val}",
  "interview.recapLastMemory": "Your last memory: \"{val}\"",
  "interview.recapOpenQuestion": "Open question: {val}",
  "interview.recapSavedDraft": "Saved draft: \"{val}\"",
  "interview.resumeBtn": "Resume & Speak",
  "interview.composerLabel": "Share a memory in Hinglish, Hindi, English, or voice:",
  "interview.composerPlaceholder": "Tell me about your childhood, family, or a favorite memory...",
  "interview.recordBtn": "Record Voice",
  "interview.stopRecordBtn": "Stop Recording",
  "interview.recordUnsupportedTitle": "MediaRecorder unavailable in this browser",
  "interview.uploadAudioBtn": "Upload Audio",
  "interview.sendBtn": "Send",
  "interview.logsDownloadJson": "Download JSON",
  "interview.voiceClipReady": "Voice clip ready",
  "interview.clearAudioBtn": "Clear Audio",
  "interview.welcomeTitle": "Welcome to Biographer",
  "interview.welcomeBody": "Start a new session to begin your life story interview.",
  "interview.emptyFeedHint": "Tap the voice orb above to start Session 1, or open 'Type instead' below.",
  "interview.nextPreviewTitle": "Next Session Preview (Session {num})",
  "interview.sessionGoalTitle": "Session {num} Goal ({lang})",
  "interview.openingHook": "Opening Hook: {hook}",
  "interview.speakerAssistant": "Biographer",
  "interview.speakerUser": "You",
  "interview.readAloudBtn": "Read Aloud",
  "interview.audioOnlyTurn": "[Audio-only turn — no transcript fabricated]",
  "interview.transcriptStatus": "transcript: {status}",
  "interview.captionYou": "You: {text}",
  "interview.captionAssistant": "Biographer: {text}",
  "interview.statusInterrupted": "Biographer interrupted — listening to you.",
  "interview.statusLiveTurnSaved": "Live turn saved ({affect}; {count} memory updates).",
  "interview.statusTurnSaved": "Turn saved ({affect}; {count} memory updates).",
  "interview.statusSendingLive": "Sending live turn...",
  "interview.statusSessionStarted": "Started {title}.",
  "interview.statusSessionResumed": "Session resumed — back in flow.",
  "interview.statusSessionPaused": "Session paused — your thread and draft are saved.",
  "interview.statusModeLive": "Switched to Live Voice mode.",
  "interview.statusModeText": "Switched to Text & Voice Clips mode.",
  "interview.statusMicUnavailable": "Microphone unavailable ({reason}); continuing with Audio-Out + Text/Clip fallback.",
  "interview.statusRecording": "Recording audio from microphone...",
  "interview.statusAudioUploaded": "Audio uploaded ({bytes} bytes).",
  "interview.statusNeedInput": "Please write a response or attach a voice recording.",
  "interview.statusTtsUnavailable": "Browser speech synthesis voices are unavailable in this environment.",
  "interview.loading": "Loading...",
  "interview.interimBadge": "interim",
  "interview.audioClipPlaceholder": "[audio clip]",
  "interview.statusLangUpdated": "Audio language set to {lang}.",
  "interview.statusStoppedTts": "Stopped read-aloud.",
  "interview.orbAriaIdle": "Tap to start speaking",
  "interview.orbAriaListening": "Listening — tap to mute microphone",
  "interview.orbAriaMuted": "Microphone muted — tap to unmute",
  "interview.orbAriaSpeaking": "Biographer speaking — tap to interrupt",
  "interview.orbAriaPaused": "Session paused — tap to resume and speak",
  "interview.orbAriaTextFallback": "Text mode active — tap to switch to live voice",
  "interview.stageHintIdle": "Tap the orb to begin speaking.",
  "interview.stageHintConnecting": "Connecting your voice studio…",
  "interview.stageHintGreeting": "Welcoming you and starting the conversation…",
  "interview.stageHintSpeaking": "Speaking — talk anytime or tap to interrupt.",
  "interview.stageHintListening": "Listening — speak freely, or tap to mute.",
  "interview.stageHintUserSpeaking": "Hearing your story…",
  "interview.stageHintPaused": "Paused safely — tap the orb to resume.",
  "interview.stageHintTextFallback": "Text & clips mode — tap the orb to switch to voice.",
  "interview.typeInsteadSummary": "Type instead",
  "interview.ttsNoticeLocalNoVoices": "No browser speech voices found — add Gemini or OpenAI in Settings for spoken voice.",

  // Book & Timeline
  "book.compileBtn": "Compile Book & Timeline",
  "book.exportMdBtn": "Export Markdown",
  "book.exportJsonBtn": "Export JSON",
  "book.searchAria": "Search stories",
  "book.searchPlaceholder": "Search memories (e.g. Nani, Lucknow)...",
  "book.searchBtn": "Search",
  "book.clearBtn": "Clear",
  "book.subtabChapters": "Chapters",
  "book.subtabTimeline": "Timeline",
  "book.chapterSelectLabel": "Chapter",
  "book.chapterSelectAria": "Select Chapter",
  "book.noChaptersOption": "No chapters compiled yet",
  "book.noChaptersBody": "Select or compile a chapter to read and revise.",
  "book.searchResultsTitle": "Search Results for \"{query}\" ({count})",
  "book.noMatchingStories": "No matching story entries found.",
  "book.openChapterBtn": "Open Chapter",
  "book.exportedTitle": "Exported {format}: {filename}",
  "book.dismissBtn": "Dismiss",
  "book.statusExported": "Exported {filename}.",
  "book.statusCompiled": "Compiled {chapters} chapters and {timeline} timeline entries.",
  "book.currentVersionBadge": "Current v{version}",
  "book.listenBtn": "Listen to Chapter",
  "book.stopListenBtn": "Stop Listening",
  "book.exploreChapterBtn": "Explore Chapter in Interview",
  "book.revisionSelectAria": "Select Chapter Revision",
  "book.diffBtn": "Diff Selected vs Current",
  "book.restoreBtn": "Restore Selected Revision",
  "book.diffHeading": "Diff v{from} -> v{to} (+{added} / -{removed})",
  "book.diffEmpty": "No textual differences.",
  "book.statusRestored": "Restored v{target} as v{current}.",
  "book.paraCommentBtn": "Comment",
  "book.paraCommentAria": "Comment on this paragraph",
  "book.statusListenStopped": "Stopped chapter read-aloud.",
  "book.statusNoText": "Chapter has no text to read.",
  "book.statusListenFinished": "Finished reading chapter aloud.",
  "book.statusTtsUnavailable": "Read-aloud voice is unavailable in this browser.",
  "book.annComposerTitle": "Highlight Passage & Attach Feedback",
  "book.offsetSelected": "Selected [{start}..{end}]",
  "book.offsetPrompt": "Select passage above",
  "book.quotePrompt": "Tap 'Comment' on any paragraph above or select a sentence.",
  "book.intentLabel": "Feedback Intent",
  "book.noteLabel": "Text Note (optional if voice recorded)",
  "book.notePlaceholder": "Describe what to expand, correct, or refine...",
  "book.annAudioReady": "Feedback audio ready",
  "book.removeAudioBtn": "Remove Audio",
  "book.annRecordBtn": "Record Voice Feedback",
  "book.annStopRecordBtn": "Stop Voice Feedback",
  "book.annUploadBtn": "Upload Audio Feedback",
  "book.saveAnnBtn": "Save Highlight",
  "book.statusSelectPassage": "Select a passage first.",
  "book.statusNeedFeedback": "Provide a note or voice feedback.",
  "book.statusAnnSaved": "Highlight & feedback saved.",
  "book.statusAnnAudioUploaded": "Feedback audio uploaded.",
  "book.expandTitle": "Expand & Compile New Revision",
  "book.expandBtn": "Expand Chapter",
  "book.expandInstrLabel": "Optional Custom Instruction",
  "book.expandInstrPlaceholder": "e.g. Add more detail about morning tea and the courtyard...",
  "book.statusExpanded": "Chapter expanded to v{version}.",
  "book.annotationsTitle": "Annotations & Feedback ({count})",
  "book.annotationsEmpty": "No highlights on this chapter yet.",
  "book.exploreFurtherBtn": "Explore This Further",
  "book.resolveBtn": "Resolve",
  "book.statusResolved": "Annotation marked as resolved.",
  "book.audioOnlyFeedback": "[Audio-only feedback]",
  "book.linkedTimelineTitle": "Linked Timeline Entries ({count})",
  "book.timelineUpdatedBadge": "Timeline Updated",
  "book.dp5ReconciledSr": "DP-5 Reconciled",
  "book.viewOnTimelineBtn": "View on Timeline",
  "book.timelineEraLabel": "Filter by Era",
  "book.timelineTopicLabel": "Filter by Topic, Person, or Place",
  "book.timelineTopicPlaceholder": "e.g. Nani or Lucknow",
  "book.applyFilterBtn": "Apply Filter",
  "book.timelineEmpty": "No timeline entries match.",
  "book.factReconciledBadge": "Fact Reconciled",
  "book.peopleTag": "People: {val}",
  "book.placeTag": "Place: {val}",
  "book.revisionsDetails": "Revisions, Sources & Editing ({count})",

  // Memory
  "memory.addDetailsSummary": "+ Add Memory Node / Open Thread",
  "memory.typeLabel": "Type",
  "memory.labelLabel": "Label",
  "memory.labelPlaceholder": "e.g. Nani or Lucknow",
  "memory.eraLabel": "Life Era",
  "memory.valenceLabel": "Emotional Tone",
  "memory.addBtn": "Add Memory",
  "memory.filterTypeLabel": "Filter Type",
  "memory.allTypes": "All types",
  "memory.filterStatusLabel": "Filter Status",
  "memory.allStatuses": "All statuses",
  "memory.nextPlanEmptyTitle": "Next Session Plan",
  "memory.nextPlanEmptyBody": "Select a profile to inspect session goals.",
  "memory.nextPlanTitle": "Next Session Plan — Session {num}",
  "memory.goalLine": "Goal: {goal}",
  "memory.hookLine": "Opening Hook: {hook}",
  "memory.skippedDeferred": "Skipped deferred threads: {count}",
  "memory.emptyList": "No memory items yet — they will appear automatically as you talk.",
  "memory.mentionsBadge": "{count} mentions",
  "memory.editBtn": "Edit",
  "memory.resolveBtn": "Resolve",
  "memory.deferBtn": "Defer",
  "memory.activateBtn": "Activate",
  "memory.deleteBtn": "Delete",
  "memory.confirmDeleteAria": "Confirm delete {label}",
  "memory.confirmDeletePrompt": "Confirm removing \"{label}\"?",
  "memory.confirmDeleteBtn": "Confirm Delete",
  "memory.cancelBtn": "Cancel",
  "memory.relatedNames": "Related names: {names}",
  "memory.saveBtn": "Save",
  "memory.statusDeleted": "Deleted memory \"{label}\".",
  "memory.statusUpdated": "Memory item updated.",
  "memory.statusChanged": "Memory status set to {status}.",
  "memory.statusAdded": "Added memory \"{label}\".",

  // Settings
  "settings.title": "Intelligence & Settings",
  "settings.subtitle":
    "Works offline in Local Mode (No Key), or configure a profile-scoped cloud key (masked at rest).",
  "settings.interactionModeLabel": "Interaction Mode",
  "settings.modeLiveAudio": "Live Voice + Interrupt",
  "settings.modeTextFallback": "Text & Voice Clips",
  "settings.conversationLangLabel": "Conversation Audio Language",
  "settings.providerLabel": "AI Provider",
  "settings.providerLocal": "Local Mode (No Key)",
  "settings.providerGemini": "Google Gemini",
  "settings.providerOpenai": "OpenAI",
  "settings.providerAnthropic": "Anthropic Claude",
  "settings.cloudSummary": "Cloud Model & API Key Settings",
  "settings.modelLabel": "REST / Book Model Name (optional)",
  "settings.liveModelLabel": "Live Audio Model (optional)",
  "settings.liveVoiceLabel": "Live Audio Voice (optional)",
  "settings.apiKeyLabel": "API Key (leave blank to preserve existing key)",
  "settings.apiKeyPlaceholder": "Paste new API key only to set or rotate",
  "settings.clearKeyLabel": "Clear stored API key",
  "settings.saveBtn": "Save Settings",
  "settings.keySaved": "Key saved: {hint}",
  "settings.keyEnv": "Configured via environment",
  "settings.keyLocalInactive": "Local mode (saved cloud key {hint} inactive)",
  "settings.keyNone": "No API key stored",
  "settings.profileTitle": "Storyteller Profile",
  "settings.profileSubtitle":
    "Each profile keeps its own isolated sessions, book, memory graph, and settings.",
  "settings.displayNameLabel": "Display Name",
  "settings.bioLabel": "Bio Note",
  "settings.updateProfileBtn": "Update Profile",
  "settings.statusSaved":
    "Settings saved (provider: {provider}, mode: {mode}, hint: {hint}).",
  "settings.statusProfileUpdated": "Profile details updated.",
  "settings.errSave": "Failed to save settings.",
  "settings.errProfileUpdate": "Profile update failed.",
  "settings.errLoad": "Could not load settings.",
});

const HI_STRINGS = Object.freeze({
  // App shell & navigation
  "app.pageTitle": "जीवनीकार — जीवन कथा स्टूडियो",
  "app.brandTitle": "जीवनीकार",
  "app.brandMark": "अ",
  "app.subtitle": "जीवन कथा स्टूडियो",
  "app.textScaleAria": "अक्षर का आकार",
  "app.textScaleLabel": "अक्षर",
  "app.textScaleNormalAria": "सामान्य अक्षर (18px)",
  "app.textScaleLargeAria": "बड़े अक्षर (21px)",
  "app.textScaleXlargeAria": "सबसे बड़े अक्षर (24px)",
  "app.uiLangLabel": "भाषा",
  "app.uiLangAria": "प्रदर्शन भाषा",
  "app.storytellerLabel": "कहानीकार",
  "app.profileSelectAria": "सक्रिय कहानीकार",
  "app.newProfileBtn": "+ नया",
  "app.newProfilePanelAria": "नई प्रोफ़ाइल बनाएं",
  "app.newProfileNameLabel": "नाम",
  "app.newProfileNamePlaceholder": "जैसे: मीरा देवी",
  "app.newProfileLangLabel": "बातचीत की भाषा",
  "app.newProfileBioLabel": "संक्षिप्त परिचय (वैकल्पिक)",
  "app.newProfileBioPlaceholder": "कहानीकार के बारे में संक्षिप्त जानकारी",
  "app.createProfileBtn": "प्रोफ़ाइल बनाएं",
  "app.cancelBtn": "रद्द करें",
  "app.primaryNavAria": "मुख्य विभाग",
  "app.tabInterview": "बातचीत",
  "app.tabBook": "किताब",
  "app.tabMemory": "यादें",
  "app.tabSettings": "सेटिंग्स",
  "app.statusSwitchedProfile": "कहानीकार प्रोफ़ाइल बदली गई: {name}",
  "app.statusCreatedProfile": "नई प्रोफ़ाइल तैयार व चुनी गई: {name}",
  "app.statusReady": "स्वागत है — सेवा तैयार है (v{version})",
  "app.errCreateProfile": "प्रोफ़ाइल बनाने में समस्या आई।",
  "app.errStartup": "शुरुआत करने में समस्या आई।",
  "app.defaultBioNote": "मुख्य कहानीकार प्रोफ़ाइल",

  // Conversation audio language names
  "lang.hinglish": "हिंग्लिश (डिफ़ॉल्ट)",
  "lang.hindi": "हिंदी",
  "lang.english": "अंग्रेज़ी",
  "lang.auto": "हिंग्लिश (स्वतः)",

  // Live voice states
  "liveState.idle": "बातचीत के लिए तैयार",
  "liveState.connecting": "जुड़ रहे हैं…",
  "liveState.greeting_and_chatting": "नमस्ते! शुरू कर रहे हैं…",
  "liveState.assistant_speaking": "बोल रहे हैं — बीच में बोलकर रोक सकते हैं",
  "liveState.listening": "सुन रहे हैं — बोलिए",
  "liveState.user_speaking": "हम सुन रहे हैं…",
  "liveState.paused": "रुके हुए हैं",
  "liveState.text_fallback": "लिखकर या रिकॉर्ड करके बताएं",

  // Affect tags
  "affect.nostalgia_warm": "मीठी यादें",
  "affect.grief_loss": "कोमल व गहरी याद",
  "affect.struggle_conflict": "हिम्मत और संघर्ष",
  "affect.pride_milestone": "गर्व का पल",
  "affect.hesitant_skip": "आराम से, आगे बढ़ सकते हैं",
  "affect.neutral_detail": "कहानी का हिस्सा",

  // Friendly errors
  "err.LLM_AUTH_ERROR":
    "API कुंजी स्वीकार नहीं हुई या गायब है — कृपया सेटिंग्स में कुंजी जांचें या लोकल विकल्प चुनें।",
  "err.LLM_UPSTREAM_ERROR":
    "बाहरी सेवा से अभी संपर्क नहीं हो पा रहा — आप आराम से लोकल विकल्प पर जारी रख सकते हैं।",
  "err.UNSUPPORTED_PROVIDER":
    "चुनी गई सेवा उपलब्ध नहीं है — कृपया सेटिंग्स में सही विकल्प चुनें।",
  "err.INVALID_BASE_URL":
    "सेवा का URL पता सही नहीं लग रहा है — कृपया सेटिंग्स में जांचें।",
  "err.INVALID_PROVIDER_URL":
    "सेवा का पता सही नहीं लग रहा है — कृपया सेटिंग्स में जांचें।",
  "err.INVALID_MODEL":
    "चुने गए मॉडल का नाम सही नहीं है — कृपया सेटिंग्स में मॉडल का नाम जांचें।",
  "err.INVALID_VOICE":
    "चुनी गई आवाज़ उपलब्ध नहीं है — कृपया सेटिंग्स में कोई दूसरी आवाज़ चुनें।",
  "err.UNSUPPORTED_LIVE_PROVIDER":
    "इस सेवा के लिए सीधी आवाज़ उपलब्ध नहीं है — कृपया लिखकर या रिकॉर्ड करके बताएं।",
  "err.UNSUPPORTED_AUDIO_TYPE":
    "यह ऑडियो फ़ॉर्मेट पढ़ नहीं पाए — कृपया माइक्रोफ़ोन से दोबारा रिकॉर्ड करें।",
  "err.INVALID_AUDIO_SIGNATURE":
    "यह ऑडियो फ़ाइल सही नहीं लग रही है — कृपया दोबारा रिकॉर्ड करके भेजें।",
  "err.EMPTY_AUDIO":
    "कोई आवाज़ रिकॉर्ड नहीं हो पाई — कृपया माइक के पास थोड़ा ज़ोर से बोलकर फिर कोशिश करें।",
  "err.AUDIO_TOO_LARGE":
    "यह ऑडियो क्लिप थोड़ी बड़ी है — कृपया छोटा हिस्सा रिकॉर्ड करें।",
  "err.UNSUPPORTED_AUDIO_PROVIDER":
    "यह सेवा सीधे ऑडियो फ़ाइल नहीं लेती — कृपया अपनी बात लिखकर भेजें।",
  "err.PROFILE_NOT_FOUND":
    "यह प्रोफ़ाइल नहीं मिल सकी — कृपया ऊपर से सही नाम चुनें।",
  "err.SESSION_NOT_FOUND":
    "यह बातचीत सत्र नहीं मिल सका — कृपया नया सत्र शुरू करें।",
  "err.CHAPTER_NOT_FOUND":
    "यह अध्याय नहीं मिल सका — कृपया किताब फिर से तैयार करके देखें।",
  "err.ANNOTATION_NOT_FOUND":
    "यह टिप्पणी नहीं मिल सकी — कृपया पेज रीफ़्रेश करके देखें।",
  "err.AUDIO_NOT_FOUND":
    "यह ऑडियो रिकॉर्डिंग नहीं मिल सकी — कृपया फिर से रिकॉर्ड करें।",
  "err.MEMORY_NOT_FOUND":
    "यह याद सूची में नहीं मिली — कृपया पेज रीफ़्रेश करके देखें।",
  "err.REVISION_NOT_FOUND":
    "किताब का यह पुराना संस्करण नहीं मिल सका।",
  "err.SESSION_PAUSED":
    "यह बातचीत अभी रुकी हुई है — आगे बढ़ने के लिए 'बातचीत जारी रखें' दबाएं।",
  "err.SESSION_COMPLETED":
    "यह बातचीत पूरी हो चुकी है — आगे बात करने के लिए नया सत्र शुरू करें।",
  "err.VERSION_CONFLICT":
    "किताब का नया रूप पहले ही बन चुका है — कृपया पेज रीफ़्रेश करके देखें।",
  "err.STALE_REVISION":
    "यह टिप्पणी पुराने अध्याय पर थी — कृपया नए अध्याय पर फिर से चुनें।",
  "err.NOTHING_TO_EXPAND":
    "अध्याय बढ़ाने के लिए अभी कोई नई टिप्पणी या निर्देश नहीं मिला — कृपया पहले टिप्पणी जोड़ें।",
  "err.TURN_CONFLICT":
    "पिछली बात अभी सहेजी जा रही है — कृपया एक पल रुककर फिर भेजें।",
  "err.CONNECT_TIMEOUT":
    "आवाज़ से जुड़ने में समय लग रहा है — कृपया थोड़ी देर बाद कोशिश करें या लिखकर बताएं।",
  "err.WS_ERROR":
    "सीधी आवाज़ का संपर्क टूट गया — आप फिर से जुड़ सकते हैं या लिखकर बताएं।",
  "err.WS_QUERY_SECRET_FORBIDDEN":
    "सुरक्षा के लिए API कुंजी सीधे लिंक में नहीं भेजी जा सकती।",
  "err.SESSION_START_REQUIRED":
    "बातचीत शुरू करने के लिए सत्र की जानकारी दोबारा भेजी जा रही है।",
  "err.INTERNAL_LIVE_ERROR":
    "सीधी आवाज़ सेवा में कुछ तकनीकी दिक्कत आई — कृपया लिखकर या दोबारा जुड़कर बताएं।",
  "err.VALIDATION_ERROR":
    "कृपया भरी हुई जानकारी एक बार जांच लें।",
  "err.genericWithCode": "कुछ दिक्कत आई है ({code})",
  "err.generic": "कुछ दिक्कत आई है — कृपया आराम से दोबारा कोशिश करें।",

  // Memory types & valences
  "memType.person": "रिश्ते और लोग",
  "memType.place": "जगह",
  "memType.era": "दौर या समय",
  "memType.theme": "विषय",
  "memType.sensory_cue": "खुशबू, स्वाद या एहसास",
  "memType.open_thread": "आगे की बात",
  "memType.style_pref": "पसंद",
  "memType.fallback": "याद",

  "memValence.warm": "मीठी याद",
  "memValence.tender_grief": "कोमल भावना",
  "memValence.grief_loss": "कोमल भावना",
  "memValence.resilient_struggle": "हिम्मत",
  "memValence.proud": "गर्व",
  "memValence.guarded": "सहज और आराम से",
  "memValence.neutral": "सामान्य",

  // Memory statuses
  "status.active": "सक्रिय",
  "status.explored": "बात हो चुकी",
  "status.resolved": "पूरा हुआ",
  "status.deferred": "टाला गया",
  "status.archived": "संग्रहित",

  // Life eras
  "era.none": "(कोई नहीं)",
  "era.all": "सभी दौर",
  "era.bachpan": "बचपन",
  "era.youth": "जवानी",
  "era.career": "कामकाज",
  "era.family": "परिवार",
  "era.milestones": "ख़ास पड़ाव",
  "era.reflections": "सोच और सीख",

  // Annotation intents & statuses
  "intent.expand": "विस्तार करें",
  "intent.correct_fact": "तथ्य सुधारें",
  "intent.change_tone": "अंदाज़ बदलें",
  "intent.add_detail": "जानकारी जोड़ें",
  "intent.praise": "ऐसे ही रखें",
  "intentOption.expand": "और विस्तार करें (गहराई और आत्मीयता जोड़ें)",
  "intentOption.correct_fact": "तथ्य सुधारें (समयरेखा अद्यतन करें)",
  "intentOption.change_tone": "अंदाज़ बदलें",
  "intentOption.add_detail": "और जानकारी जोड़ें",
  "intentOption.praise": "बहुत अच्छा है (ऐसे ही रखें)",

  "annStatus.pending": "बाकी",
  "annStatus.applied": "जुड़ गया",
  "annStatus.resolved": "पूरा हुआ",
  "annStatus.dismissed": "हटाया गया",

  // Provenance & transcript log labels
  "provenance.turn": "बातचीत",
  "provenance.transcript_log": "मूल रिकॉर्ड",
  "provenance.annotation": "किताब की टिप्पणी",
  "provenance.audio": "आवाज़ क्लिप",
  "provenance.story_entry": "जीवन प्रसंग",
  "provenance.memory_item": "याद कड़ी",
  "provenance.chapter_revision": "अध्याय ड्राफ़्ट",
  "provenance.chapter_paragraph": "अनुच्छेद स्रोत",
  "provenance.summary_toggle": "स्रोत और समय देखें",
  "provenance.no_sources": "अभी इस हिस्से के लिए कोई अलग स्रोत दर्ज नहीं है।",
  "provenance.logs_summary": "सत्र के मूल टाइमस्टैम्प लॉग",
  "provenance.logs_include_interim": "अधूरे लाइव बोल भी दिखाएं",
  "provenance.logs_download_jsonl": "JSONL डाउनलोड करें",
  "provenance.logs_empty": "इस सत्र में अभी कोई लॉग दर्ज नहीं हुआ है।",

  // Transcript log event types
  "event.session.greeting": "शुरुआती अभिवादन",
  "event.session.pause": "बातचीत रोकी",
  "event.session.resume": "बातचीत फिर शुरू",
  "event.turn.user": "आपकी बात",
  "event.turn.user_transcribed": "आवाज़ से लिखा गया",
  "event.turn.assistant": "जीवनीकार का उत्तर",
  "event.ws.user_caption_interim": "लाइव बोल (अस्थायी)",
  "event.ws.user_caption_final": "लाइव बोल (पक्का)",
  "event.ws.input_commit": "बोलकर भेजा",
  "event.ws.text_input": "लिखकर भेजा",
  "event.ws.assistant_speak": "जीवनीकार बोले",
  "event.ws.assistant_interrupted": "बीच में रोका गया",
  "event.memory.created": "याद जोड़ी",
  "event.memory.updated": "याद बदली",
  "event.memory.deleted": "याद हटाई",
  "event.book.annotation_created": "टिप्पणी जोड़ी",
  "event.book.annotation_updated": "टिप्पणी बदली",
  "event.book.audio_transcribed": "किताब ऑडियो लिखा गया",
  "event.book.expand": "अध्याय बढ़ाया",
  "event.book.restore": "पुराना ड्राफ़्ट बहाल",
  "event.fallback": "सत्र गतिविधि",

  // Interview Studio
  "interview.sessionsLabel": "सत्र",
  "interview.sessionSelectAria": "बातचीत सत्र चुनें",
  "interview.noSessionsOption": "अभी कोई सत्र नहीं — नया शुरू करें",
  "interview.sessionOption": "सत्र {num} ({date}) — {title}",
  "interview.sessionOptionPaused": "सत्र {num} ({date}) — {title} (रुका हुआ)",
  "interview.newSessionBtn": "+ नया सत्र",
  "interview.langLabel": "बातचीत की भाषा",
  "interview.langSelectAria": "बातचीत की ऑडियो भाषा",
  "interview.liveStudioAria": "लाइव वॉइस स्टूडियो",
  "interview.vuAria": "माइक्रोफ़ोन आवाज़ स्तर",
  "interview.modeLive": "मोड: सीधी बात",
  "interview.modeText": "मोड: लिखें या क्लिप",
  "interview.enableAudioBtn": "आवाज़ चालू करें",
  "interview.muteBtn": "माइक बंद",
  "interview.unmuteBtn": "माइक खोलें",
  "interview.interruptBtn": "बीच में बोलें",
  "interview.pauseBtn": "रोकें",
  "interview.pauseRecapAria": "रुके हुए सत्र का सारांश",
  "interview.pauseRecapTitle": "जहाँ से छोड़ा था",
  "interview.pausedBadge": "रुका हुआ",
  "interview.pausedDefaultSummary": "बातचीत सुरक्षित रोकी गई है। जब चाहें तब फिर शुरू करें।",
  "interview.recapLastTopic": "पिछला विषय: {val}",
  "interview.recapLastMemory": "आपकी पिछली याद: \"{val}\"",
  "interview.recapOpenQuestion": "अधूरा सवाल: {val}",
  "interview.recapSavedDraft": "सहेजा गया ड्राफ़्ट: \"{val}\"",
  "interview.resumeBtn": "बातचीत जारी रखें",
  "interview.composerLabel": "अपनी याद लिखें या बोलकर सुनाएं:",
  "interview.composerPlaceholder": "अपने बचपन, घर, या किसी ख़ास याद के बारे में बताएं...",
  "interview.recordBtn": "आवाज़ रिकॉर्ड करें",
  "interview.stopRecordBtn": "रिकॉर्डिंग रोकें",
  "interview.recordUnsupportedTitle": "इस ब्राउज़र में रिकॉर्डिंग उपलब्ध नहीं है",
  "interview.uploadAudioBtn": "फ़ाइल चुनें",
  "interview.sendBtn": "भेजें",
  "interview.logsDownloadJson": "JSON डाउनलोड करें",
  "interview.voiceClipReady": "रिकॉर्डिंग तैयार",
  "interview.clearAudioBtn": "हटाएं",
  "interview.welcomeTitle": "जीवनीकार में आपका स्वागत है",
  "interview.welcomeBody": "अपनी जीवन कथा शुरू करने के लिए नया सत्र शुरू करें।",
  "interview.emptyFeedHint": "सत्र 1 शुरू करने के लिए ऊपर आवाज़ गोले को दबाएं, या नीचे 'लिखकर जवाब दें' खोलें।",
  "interview.nextPreviewTitle": "अगले सत्र की झलक (सत्र {num})",
  "interview.sessionGoalTitle": "सत्र {num} का लक्ष्य ({lang})",
  "interview.openingHook": "शुरुआती सवाल: {hook}",
  "interview.speakerAssistant": "जीवनीकार",
  "interview.speakerUser": "आप",
  "interview.readAloudBtn": "सुनें",
  "interview.audioOnlyTurn": "[ऑडियो संदेश — बिना लिखित अनुवाद]",
  "interview.transcriptStatus": "अनुलेख: {status}",
  "interview.captionYou": "आप: {text}",
  "interview.captionAssistant": "जीवनीकार: {text}",
  "interview.statusInterrupted": "जीवनीकार को रोका गया — हम आपकी बात सुन रहे हैं।",
  "interview.statusLiveTurnSaved": "बात सहेजी गई ({affect}; {count} यादें अपडेट)।",
  "interview.statusTurnSaved": "बात सहेजी गई ({affect}; {count} यादें अपडेट)।",
  "interview.statusSendingLive": "संदेश भेजा जा रहा है...",
  "interview.statusSessionStarted": "सत्र शुरू हुआ: {title}।",
  "interview.statusSessionResumed": "बातचीत फिर शुरू हो गई है।",
  "interview.statusSessionPaused": "बातचीत सुरक्षित रोकी गई — आपकी बात और ड्राफ़्ट सहेजे गए हैं।",
  "interview.statusModeLive": "सीधी बातचीत मोड चालू।",
  "interview.statusModeText": "लिखने व रिकॉर्ड क्लिप मोड चालू।",
  "interview.statusMicUnavailable": "माइक उपलब्ध नहीं है ({reason}) — आप लिखकर या रिकॉर्ड करके बात कर सकते हैं।",
  "interview.statusRecording": "आवाज़ रिकॉर्ड हो रही है… बोलिए।",
  "interview.statusAudioUploaded": "ऑडियो अपलोड हो गया ({bytes} बाइट्स)।",
  "interview.statusNeedInput": "कृपया कुछ लिखें या आवाज़ रिकॉर्ड करें।",
  "interview.statusTtsUnavailable": "इस ब्राउज़र में बोलकर सुनाने वाली आवाज़ उपलब्ध नहीं है।",
  "interview.loading": "लोड हो रहा है...",
  "interview.interimBadge": "अस्थायी",
  "interview.audioClipPlaceholder": "[ऑडियो क्लिप]",
  "interview.statusLangUpdated": "बातचीत की भाषा बदली गई: {lang}।",
  "interview.statusStoppedTts": "पढ़ना रोका गया।",
  "interview.orbAriaIdle": "बातचीत शुरू करने के लिए दबाएं",
  "interview.orbAriaListening": "सुन रहे हैं — माइक बंद करने के लिए दबाएं",
  "interview.orbAriaMuted": "माइक बंद है — खोलने के लिए दबाएं",
  "interview.orbAriaSpeaking": "जीवनीकार बोल रहे हैं — रोकने के लिए दबाएं",
  "interview.orbAriaPaused": "सत्र रुका है — बातचीत जारी रखने के लिए दबाएं",
  "interview.orbAriaTextFallback": "लिखने का मोड चालू है — सीधी आवाज़ के लिए दबाएं",
  "interview.stageHintIdle": "बातचीत शुरू करने के लिए गोले को दबाएं।",
  "interview.stageHintConnecting": "आवाज़ स्टूडियो जुड़ रहा है…",
  "interview.stageHintGreeting": "आपका स्वागत है, बातचीत शुरू हो रही है…",
  "interview.stageHintSpeaking": "बोल रहे हैं — बीच में बोलकर या दबाकर रोकें।",
  "interview.stageHintListening": "सुन रहे हैं — आराम से बोलें, या माइक बंद करें।",
  "interview.stageHintUserSpeaking": "आपकी कहानी सुन रहे हैं…",
  "interview.stageHintPaused": "सत्र सुरक्षित रुका है — फिर शुरू करने के लिए दबाएं।",
  "interview.stageHintTextFallback": "लिखकर जवाब मोड — बोलने के लिए गोले को दबाएं।",
  "interview.typeInsteadSummary": "लिखकर जवाब दें",
  "interview.ttsNoticeLocalNoVoices": "बोलकर सुनाने की आवाज़ उपलब्ध नहीं है — सुनने के लिए सेटिंग्स में Gemini या OpenAI जोड़ें।",

  // Book & Timeline
  "book.compileBtn": "किताब तैयार करें",
  "book.exportMdBtn": "Markdown निर्यात",
  "book.exportJsonBtn": "JSON निर्यात",
  "book.searchAria": "कहानी खोजें",
  "book.searchPlaceholder": "कहानी खोजें (जैसे नानी, लखनऊ)...",
  "book.searchBtn": "खोजें",
  "book.clearBtn": "साफ़ करें",
  "book.subtabChapters": "अध्याय",
  "book.subtabTimeline": "समयरेखा",
  "book.chapterSelectLabel": "अध्याय",
  "book.chapterSelectAria": "अध्याय चुनें",
  "book.noChaptersOption": "अभी कोई अध्याय तैयार नहीं है",
  "book.noChaptersBody": "पढ़ने और टिप्पणी करने के लिए किताब तैयार करें या अध्याय चुनें।",
  "book.searchResultsTitle": "\"{query}\" के खोज परिणाम ({count})",
  "book.noMatchingStories": "कोई मिलती-जुलती कहानी नहीं मिली।",
  "book.openChapterBtn": "अध्याय खोलें",
  "book.exportedTitle": "निर्यात ({format}): {filename}",
  "book.dismissBtn": "बंद करें",
  "book.statusExported": "फ़ाइल सहेजी गई: {filename}।",
  "book.statusCompiled": "{chapters} अध्याय और {timeline} समयरेखा यादें तैयार हैं।",
  "book.currentVersionBadge": "वर्तमान v{version}",
  "book.listenBtn": "अध्याय सुनें",
  "book.stopListenBtn": "सुनना रोकें",
  "book.exploreChapterBtn": "इस अध्याय पर बात करें",
  "book.revisionSelectAria": "अध्याय का संस्करण चुनें",
  "book.diffBtn": "बदलाव देखें",
  "book.restoreBtn": "पुराना रूप वापस लाएं",
  "book.diffHeading": "अंतर v{from} -> v{to} (+{added} / -{removed})",
  "book.diffEmpty": "इन दोनों संस्करणों में कोई अंतर नहीं है।",
  "book.statusRestored": "संस्करण v{target} को नए रूप v{current} के रूप में सहेजा गया।",
  "book.paraCommentBtn": "टिप्पणी",
  "book.paraCommentAria": "इस पैराग्राफ पर टिप्पणी करें",
  "book.statusListenStopped": "अध्याय सुनना रोका गया।",
  "book.statusNoText": "इस अध्याय में पढ़ने के लिए कोई पाठ नहीं है।",
  "book.statusListenFinished": "अध्याय पढ़ना पूरा हुआ।",
  "book.statusTtsUnavailable": "इस ब्राउज़र में बोलकर सुनाने की आवाज़ उपलब्ध नहीं है।",
  "book.annComposerTitle": "अंश पर टिप्पणी जोड़ें",
  "book.offsetSelected": "चुना गया हिस्सा [{start}..{end}]",
  "book.offsetPrompt": "ऊपर पैराग्राफ चुनें",
  "book.quotePrompt": "ऊपर किसी भी पैराग्राफ पर 'टिप्पणी' दबाएं या माउस से कोई लाइन चुनें।",
  "book.intentLabel": "बदलाव का प्रकार",
  "book.noteLabel": "लिखकर बताएं (ऑडियो हो तो वैकल्पिक)",
  "book.notePlaceholder": "बताएं क्या जोड़ना, सुधारना या बदलना है...",
  "book.annAudioReady": "आवाज़ की टिप्पणी तैयार है",
  "book.removeAudioBtn": "आवाज़ हटाएं",
  "book.annRecordBtn": "आवाज़ में टिप्पणी",
  "book.annStopRecordBtn": "रिकॉर्डिंग रोकें",
  "book.annUploadBtn": "ऑडियो फ़ाइल जोड़ें",
  "book.saveAnnBtn": "टिप्पणी सहेजें",
  "book.statusSelectPassage": "कृपया पहले ऊपर किसी पैराग्राफ को चुनें।",
  "book.statusNeedFeedback": "कृपया कुछ लिखें या आवाज़ में टिप्पणी रिकॉर्ड करें।",
  "book.statusAnnSaved": "आपकी टिप्पणी सहेजी गई है।",
  "book.statusAnnAudioUploaded": "आवाज़ की टिप्पणी सहेजने के लिए तैयार है।",
  "book.expandTitle": "टिप्पणियों से नया रूप तैयार करें",
  "book.expandBtn": "अध्याय संवारें",
  "book.expandInstrLabel": "अतिरिक्त निर्देश (वैकल्पिक)",
  "book.expandInstrPlaceholder": "जैसे: सुबह की चाय और आँगन का माहौल और विस्तार से लिखें...",
  "book.statusExpanded": "अध्याय का नया संस्करण v{version} तैयार हो गया है।",
  "book.annotationsTitle": "सहेजी गई टिप्पणियाँ ({count})",
  "book.annotationsEmpty": "इस अध्याय पर अभी कोई टिप्पणी नहीं है।",
  "book.exploreFurtherBtn": "इस पर और बात करें",
  "book.resolveBtn": "पूरा हुआ",
  "book.statusResolved": "टिप्पणी पूरी हो गई।",
  "book.audioOnlyFeedback": "[केवल आवाज़ में टिप्पणी]",
  "book.linkedTimelineTitle": "जुड़ी हुई समयरेखा यादें ({count})",
  "book.timelineUpdatedBadge": "समयरेखा अद्यतन",
  "book.dp5ReconciledSr": "DP-5 Reconciled",
  "book.viewOnTimelineBtn": "समयरेखा देखें",
  "book.timelineEraLabel": "दौर के अनुसार",
  "book.timelineTopicLabel": "व्यक्ति, जगह या विषय",
  "book.timelineTopicPlaceholder": "जैसे: नानी या लखनऊ",
  "book.applyFilterBtn": "फ़िल्टर लगाएं",
  "book.timelineEmpty": "इस फ़िल्टर में कोई समयरेखा कहानी नहीं मिली।",
  "book.factReconciledBadge": "तथ्य अद्यतन",
  "book.peopleTag": "लोग: {val}",
  "book.placeTag": "जगह: {val}",
  "book.revisionsDetails": "संस्करण, स्रोत और संपादन ({count})",

  // Memory
  "memory.addDetailsSummary": "+ नई याद या विषय जोड़ें",
  "memory.typeLabel": "प्रकार",
  "memory.labelLabel": "याद का नाम",
  "memory.labelPlaceholder": "जैसे: नानी या लखनऊ",
  "memory.eraLabel": "जीवन का दौर",
  "memory.valenceLabel": "भावना",
  "memory.addBtn": "याद जोड़ें",
  "memory.filterTypeLabel": "प्रकार से छांटें",
  "memory.allTypes": "सभी प्रकार",
  "memory.filterStatusLabel": "स्थिति से छांटें",
  "memory.allStatuses": "सभी स्थितियाँ",
  "memory.nextPlanEmptyTitle": "अगली बातचीत की योजना",
  "memory.nextPlanEmptyBody": "योजना देखने के लिए ऊपर प्रोफ़ाइल चुनें।",
  "memory.nextPlanTitle": "अगली बातचीत की योजना — सत्र {num}",
  "memory.goalLine": "लक्ष्य: {goal}",
  "memory.hookLine": "शुरुआती सवाल: {hook}",
  "memory.skippedDeferred": "टाले गए विषय: {count}",
  "memory.emptyList": "अभी कोई याद सूची में नहीं है — बातचीत के दौरान ये अपने आप जुड़ जाएँगी।",
  "memory.mentionsBadge": "{count} बार चर्चा",
  "memory.editBtn": "बदलें",
  "memory.resolveBtn": "पूरा हुआ",
  "memory.deferBtn": "अभी नहीं",
  "memory.activateBtn": "चालू करें",
  "memory.deleteBtn": "हटाएं",
  "memory.confirmDeleteAria": "{label} को हटाने की पुष्टि",
  "memory.confirmDeletePrompt": "क्या आप \"{label}\" को हटाना चाहते हैं?",
  "memory.confirmDeleteBtn": "हटाएं",
  "memory.cancelBtn": "रद्द करें",
  "memory.relatedNames": "अन्य नाम: {names}",
  "memory.saveBtn": "सहेजें",
  "memory.statusDeleted": "याद हटाई गई: \"{label}\"।",
  "memory.statusUpdated": "याद अद्यतन हो गई।",
  "memory.statusChanged": "स्थिति बदली गई: {status}।",
  "memory.statusAdded": "याद जोड़ी गई: \"{label}\"।",

  // Settings
  "settings.title": "सेटिंग्स व भाषा",
  "settings.subtitle":
    "बिना किसी कुंजी के लोकल मोड में ऑफ़लाइन चलती है, या आप अपनी क्लाउड API कुंजी सुरक्षित रूप से जोड़ सकते हैं।",
  "settings.interactionModeLabel": "बातचीत का तरीका",
  "settings.modeLiveAudio": "सीधी आवाज़ + बीच में बात",
  "settings.modeTextFallback": "लिखकर व वॉइस क्लिप",
  "settings.conversationLangLabel": "बातचीत की ऑडियो भाषा",
  "settings.providerLabel": "AI सेवा",
  "settings.providerLocal": "लोकल मोड (बिना कुंजी)",
  "settings.providerGemini": "Google Gemini",
  "settings.providerOpenai": "OpenAI",
  "settings.providerAnthropic": "Anthropic Claude",
  "settings.cloudSummary": "क्लाउड मॉडल व API कुंजी सेटिंग्स",
  "settings.modelLabel": "REST / किताब मॉडल का नाम (वैकल्पिक)",
  "settings.liveModelLabel": "लाइव ऑडियो मॉडल (वैकल्पिक)",
  "settings.liveVoiceLabel": "लाइव ऑडियो आवाज़ (वैकल्पिक)",
  "settings.apiKeyLabel": "API कुंजी (पुरानी कुंजी बनाए रखने के लिए खाली छोड़ें)",
  "settings.apiKeyPlaceholder": "नई कुंजी सेट करने या बदलने के लिए यहाँ पेस्ट करें",
  "settings.clearKeyLabel": "पुरानी API कुंजी हटाएं",
  "settings.saveBtn": "सेटिंग्स सहेजें",
  "settings.keySaved": "कुंजी सहेजी गई: {hint}",
  "settings.keyEnv": "एनवायरनमेंट से सक्रिय",
  "settings.keyLocalInactive": "लोकल मोड (सहेजी गई कुंजी {hint} निष्क्रिय)",
  "settings.keyNone": "कोई API कुंजी सहेजी नहीं है",
  "settings.profileTitle": "कहानीकार प्रोफ़ाइल",
  "settings.profileSubtitle":
    "हर प्रोफ़ाइल के अपने अलग सत्र, किताब, यादें और सेटिंग्स सुरक्षित रहती हैं।",
  "settings.displayNameLabel": "नाम",
  "settings.bioLabel": "संक्षिप्त परिचय",
  "settings.updateProfileBtn": "प्रोफ़ाइल अपडेट करें",
  "settings.statusSaved":
    "सेटिंग्स सहेजी गईं (सेवा: {provider}, मोड: {mode}, कुंजी: {hint})।",
  "settings.statusProfileUpdated": "प्रोफ़ाइल अपडेट हो गई।",
  "settings.errSave": "सेटिंग्स सहेजने में समस्या आई।",
  "settings.errProfileUpdate": "प्रोफ़ाइल अपडेट करने में समस्या आई।",
  "settings.errLoad": "सेटिंग्स लोड नहीं हो सकीं।",
});

export const STRINGS = Object.freeze({
  en: EN_STRINGS,
  hi: HI_STRINGS,
});

export function getUiLang() {
  try {
    if (typeof localStorage !== "undefined") {
      const saved = localStorage.getItem(UI_LANG_STORAGE_KEY);
      if (saved && VALID_UI_LANGS.has(saved)) {
        memoryUiLang = saved;
        return saved;
      }
    }
  } catch {
    // Ignore storage access errors in restricted browser contexts
  }
  return memoryUiLang;
}

export function syncDocumentLang(uiLang = null) {
  const candidate = uiLang === null || uiLang === undefined ? getUiLang() : uiLang;
  const resolved = candidate === "hi" ? "hi" : "en";
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = resolved;
  }
  return resolved;
}

export function t(key, vars = null) {
  const lang = getUiLang();
  const dict = STRINGS[lang] || STRINGS.en;
  let template = Object.prototype.hasOwnProperty.call(dict, key)
    ? dict[key]
    : Object.prototype.hasOwnProperty.call(STRINGS.en, key)
      ? STRINGS.en[key]
      : String(key || "");
  if (vars && typeof vars === "object") {
    template = template.replace(/\{([a-zA-Z0-9_]+)\}/g, (match, varName) => {
      if (Object.prototype.hasOwnProperty.call(vars, varName) && vars[varName] !== undefined && vars[varName] !== null) {
        return String(vars[varName]);
      }
      return match;
    });
  }
  return template;
}

export function applyStaticI18n(root = null) {
  if (typeof document === "undefined") {
    return;
  }
  const scope = root || document;
  if (scope === document) {
    document.title = t("app.pageTitle");
  }
  if (typeof scope.querySelectorAll !== "function") {
    return;
  }
  for (const node of scope.querySelectorAll("[data-i18n]")) {
    const key = node.dataset.i18n;
    if (!key) {
      continue;
    }
    let vars = null;
    if (node.dataset.i18nVars) {
      try {
        vars = JSON.parse(node.dataset.i18nVars);
      } catch {
        vars = null;
      }
    }
    node.textContent = t(key, vars);
  }
  for (const node of scope.querySelectorAll("[data-i18n-placeholder]")) {
    const key = node.dataset.i18nPlaceholder;
    if (key) {
      node.placeholder = t(key);
    }
  }
  for (const node of scope.querySelectorAll("[data-i18n-aria-label]")) {
    const key = node.dataset.i18nAriaLabel;
    if (key) {
      node.setAttribute("aria-label", t(key));
    }
  }
  for (const node of scope.querySelectorAll("[data-i18n-title]")) {
    const key = node.dataset.i18nTitle;
    if (key) {
      node.setAttribute("title", t(key));
    }
  }
}

export function setUiLang(lang) {
  const resolved = lang === "hi" ? "hi" : "en";
  memoryUiLang = resolved;
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem(UI_LANG_STORAGE_KEY, resolved);
    }
  } catch {
    // Ignore storage write errors
  }
  syncDocumentLang(resolved);
  if (typeof document !== "undefined") {
    document.title = t("app.pageTitle");
    const uiLangSelect = document.getElementById("ui-language-select");
    if (uiLangSelect && uiLangSelect.value !== resolved) {
      uiLangSelect.value = resolved;
    }
    applyStaticI18n(document);
  }
  return resolved;
}

export function normalizeConversationLang(mode) {
  const m = String(mode || "").trim().toLowerCase();
  if (m === "hindi" || m === "english" || m === "hinglish") {
    return m;
  }
  return "hinglish";
}

export function getSpeechLangForMode(mode) {
  const norm = normalizeConversationLang(mode);
  if (norm === "hindi") {
    return "hi-IN";
  }
  if (norm === "english") {
    return "en-US";
  }
  return "en-IN";
}

export function resolveSpeechLang(mode) {
  return getSpeechLangForMode(mode);
}

export function getStoredTextScale() {
  try {
    if (typeof localStorage !== "undefined") {
      const saved = localStorage.getItem(TEXT_SCALE_STORAGE_KEY);
      if (saved && VALID_TEXT_SCALES.has(saved)) {
        return saved;
      }
    }
  } catch {
    // Ignore storage access errors in restricted browser contexts
  }
  return "normal";
}

export function applyTextScale(scale) {
  const resolved = VALID_TEXT_SCALES.has(scale) ? scale : "normal";
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.dataset.textScale = resolved;
    const buttons = document.querySelectorAll(".text-scale-btn");
    for (const btn of buttons) {
      const isMatch = btn.dataset && btn.dataset.textScale === resolved;
      btn.setAttribute("aria-pressed", isMatch ? "true" : "false");
      btn.classList.toggle("active", Boolean(isMatch));
    }
  }
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem(TEXT_SCALE_STORAGE_KEY, resolved);
    }
  } catch {
    // Ignore storage write errors
  }
  return resolved;
}

export function initTextScaleControls() {
  const initial = applyTextScale(getStoredTextScale());
  if (typeof document === "undefined") {
    return initial;
  }
  const buttons = document.querySelectorAll(".text-scale-btn");
  for (const btn of buttons) {
    if (btn.dataset && btn.dataset.scaleBound === "1") {
      continue;
    }
    if (btn.dataset) {
      btn.dataset.scaleBound = "1";
    }
    btn.addEventListener("click", () => {
      const nextScale = btn.dataset ? btn.dataset.textScale : "normal";
      applyTextScale(nextScale);
    });
  }
  return initial;
}

function makeDynamicLabelMap(keys, prefix) {
  const map = {};
  for (const k of keys) {
    Object.defineProperty(map, k, {
      enumerable: true,
      configurable: false,
      get() {
        return t(`${prefix}.${k}`);
      },
    });
  }
  return Object.freeze(map);
}

const LIVE_STATE_KEYS = [
  "idle",
  "connecting",
  "greeting_and_chatting",
  "assistant_speaking",
  "listening",
  "user_speaking",
  "paused",
  "text_fallback",
];

export const LIVE_STATE_LABELS = makeDynamicLabelMap(LIVE_STATE_KEYS, "liveState");

export function formatLiveStateLabel(state) {
  const key = String(state || "").trim();
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = `liveState.${key}`;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return t("liveState.idle");
}

export function formatAffectLabel(affectTag) {
  const key = String(affectTag || "").trim();
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = `affect.${key}`;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return t("affect.neutral_detail");
}

export function formatFriendlyError(code, fallbackMessage) {
  const cleanCode = typeof code === "string" ? code.trim() : "";
  const cleanFallback = typeof fallbackMessage === "string" ? fallbackMessage.trim() : "";
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = cleanCode ? `err.${cleanCode}` : "";
  const mapped =
    fullKey && Object.prototype.hasOwnProperty.call(dict, fullKey) ? t(fullKey) : "";

  if (mapped) {
    return `${mapped} (${cleanCode})`;
  }
  if (cleanCode && cleanFallback) {
    if (cleanFallback.includes(cleanCode)) {
      return cleanFallback;
    }
    return `${cleanFallback} (${cleanCode})`;
  }
  if (cleanCode) {
    return t("err.genericWithCode", { code: cleanCode });
  }
  return cleanFallback || t("err.generic");
}

export function formatMemoryTypeLabel(itemType) {
  const key = String(itemType || "").trim();
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = `memType.${key}`;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key || t("memType.fallback");
}

export function formatMemoryValenceLabel(valence) {
  const key = String(valence || "").trim();
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = `memValence.${key}`;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key || t("memValence.neutral");
}

export function formatLanguageName(lang) {
  const key = String(lang || "").trim().toLowerCase();
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = `lang.${key}`;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key || t("lang.hinglish");
}

export function formatEraLabel(era) {
  const key = String(era ?? "").trim();
  const fullKey = key ? `era.${key}` : "era.none";
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key;
}

export function formatStatusLabel(status) {
  const key = String(status || "").trim();
  const fullKey = `status.${key}`;
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key;
}

export function formatIntentLabel(intent) {
  const key = String(intent || "").trim();
  const fullKey = `intent.${key}`;
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key;
}

export function formatAnnotationStatusLabel(status) {
  const key = String(status || "").trim();
  const fullKey = `annStatus.${key}`;
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key;
}

const PROVENANCE_KEYS = [
  "turn",
  "transcript_log",
  "annotation",
  "audio",
  "story_entry",
  "memory_item",
  "chapter_revision",
  "chapter_paragraph",
  "summary_toggle",
  "no_sources",
  "logs_summary",
  "logs_include_interim",
  "logs_download_jsonl",
  "logs_empty",
];

export const PROVENANCE_LABELS = makeDynamicLabelMap(PROVENANCE_KEYS, "provenance");

export function formatProvenanceSourceLabel(sourceKind) {
  const key = String(sourceKind || "").trim();
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = `provenance.${key}`;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key || t("provenance.turn");
}

const EVENT_TYPE_KEYS = [
  "session.greeting",
  "session.pause",
  "session.resume",
  "turn.user",
  "turn.user_transcribed",
  "turn.assistant",
  "ws.user_caption_interim",
  "ws.user_caption_final",
  "ws.input_commit",
  "ws.text_input",
  "ws.assistant_speak",
  "ws.assistant_interrupted",
  "memory.created",
  "memory.updated",
  "memory.deleted",
  "book.annotation_created",
  "book.annotation_updated",
  "book.audio_transcribed",
  "book.expand",
  "book.restore",
];

export const EVENT_TYPE_LABELS = makeDynamicLabelMap(EVENT_TYPE_KEYS, "event");

export function formatTranscriptEventLabel(eventType) {
  const key = String(eventType || "").trim();
  const dict = STRINGS[getUiLang()] || STRINGS.en;
  const fullKey = `event.${key}`;
  if (Object.prototype.hasOwnProperty.call(dict, fullKey)) {
    return t(fullKey);
  }
  return key || t("event.fallback");
}

export function formatTimestampUtc(isoTimestamp, timestampMs = null) {
  const rawIso = typeof isoTimestamp === "string" ? isoTimestamp.trim() : "";
  let dateObj = null;
  if (typeof timestampMs === "number" && Number.isFinite(timestampMs) && timestampMs > 0) {
    dateObj = new Date(timestampMs);
  } else if (rawIso) {
    dateObj = new Date(rawIso);
  }
  if (dateObj && !Number.isNaN(dateObj.getTime())) {
    const iso = dateObj.toISOString();
    return `${iso.slice(0, 10)} ${iso.slice(11, 19)} UTC`;
  }
  return rawIso || "—";
}

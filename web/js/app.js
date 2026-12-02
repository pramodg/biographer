/**
 * Top-level SPA router and state coordinator (M5-web-shell-css).
 */

import { createProfile, fetchHealth, listProfiles } from "./api.js";
import { mountBookView } from "./book.js";
import { mountInterviewView } from "./interview.js";
import { mountMemoryView } from "./memory.js";
import { mountSettingsView } from "./settings.js";
import {
  formatFriendlyError,
  initTextScaleControls,
  syncDocumentLang,
} from "./ui_labels.js";

const STORAGE_KEY = "biographer.activeProfileId";

export function createAppState() {
  return {
    activeTab: "interview",
    profileId: null,
    profiles: [],
    notifyStatus: () => {},
    setActiveTab: () => {},
    reloadProfiles: async () => {},
    openFocusedInterview: async () => {},
    onDataChanged: () => {},
    teardownActiveMedia: () => {},
  };
}

async function bootstrapApp() {
  initTextScaleControls();

  const state = createAppState();
  const banner = document.getElementById("status-banner");
  const profileSelect = document.getElementById("profile-select");
  const newProfileBtn = document.getElementById("new-profile-btn");
  const newProfilePanel = document.getElementById("new-profile-panel");
  const newProfileForm = document.getElementById("new-profile-form");
  const newProfileName = document.getElementById("new-profile-name");
  const newProfileLang = document.getElementById("new-profile-lang");
  const newProfileBio = document.getElementById("new-profile-bio");
  const cancelNewProfileBtn = document.getElementById("cancel-new-profile-btn");

  state.notifyStatus = (message, isError = false) => {
    if (!banner) {
      return;
    }
    banner.textContent = String(message || "");
    banner.classList.toggle("is-error", Boolean(isError));
  };

  function setActiveTab(target) {
    state.activeTab = target;
    const buttons = document.querySelectorAll(".tab-btn");
    const panels = document.querySelectorAll(".tab-panel");
    for (const b of buttons) {
      const isMatch = b.dataset.tab === target;
      b.classList.toggle("active", isMatch);
      if (isMatch) {
        b.setAttribute("aria-current", "page");
      } else {
        b.removeAttribute("aria-current");
      }
    }
    for (const p of panels) {
      p.classList.toggle("active", p.id === `view-${target}`);
    }
  }
  state.setActiveTab = setActiveTab;

  const interviewCtrl = mountInterviewView(document.getElementById("view-interview"), state);
  const bookCtrl = mountBookView(document.getElementById("view-book"), state);
  const memoryCtrl = mountMemoryView(document.getElementById("view-memory"), state);
  const settingsCtrl = mountSettingsView(document.getElementById("view-settings"), state);

  state.teardownActiveMedia = () => {
    if (typeof interviewCtrl.teardownLive === "function") {
      interviewCtrl.teardownLive();
    }
    if (typeof bookCtrl.teardownMedia === "function") {
      bookCtrl.teardownMedia();
    }
  };

  function resetAllForProfileSwitch() {
    state.teardownActiveMedia();
    if (typeof interviewCtrl.resetForProfileSwitch === "function") {
      interviewCtrl.resetForProfileSwitch();
    }
    if (typeof bookCtrl.resetForProfileSwitch === "function") {
      bookCtrl.resetForProfileSwitch();
    }
  }

  const buttons = document.querySelectorAll(".tab-btn");
  for (const btn of buttons) {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      if (!target) {
        return;
      }
      if (target !== state.activeTab) {
        state.teardownActiveMedia();
      }
      setActiveTab(target);
      if (target === "book") {
        void bookCtrl.refresh();
      } else if (target === "memory") {
        void memoryCtrl.refresh();
      } else if (target === "settings") {
        void settingsCtrl.refresh();
      } else if (target === "interview") {
        void interviewCtrl.refresh();
      }
    });
  }

  window.addEventListener("pagehide", () => {
    state.teardownActiveMedia();
  });
  window.addEventListener("beforeunload", () => {
    state.teardownActiveMedia();
  });

  async function refreshAllViews() {
    await Promise.all([
      interviewCtrl.refresh(),
      bookCtrl.refresh(),
      memoryCtrl.refresh(),
      settingsCtrl.refresh(),
    ]);
  }

  state.onDataChanged = (source) => {
    if (source === "interview") {
      void memoryCtrl.refresh();
      void bookCtrl.refresh();
    } else if (source === "settings") {
      if (typeof interviewCtrl.refreshSettings === "function") {
        void interviewCtrl.refreshSettings();
      }
    }
  };

  state.openFocusedInterview = async ({ focusChapterId, focusAnnotationId }) => {
    if (state.activeTab !== "interview") {
      state.teardownActiveMedia();
    }
    setActiveTab("interview");
    await interviewCtrl.startFocusedSession({ focusChapterId, focusAnnotationId });
  };

  function renderProfileSelect() {
    profileSelect.replaceChildren();
    for (const p of state.profiles) {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = `${p.display_name} (${p.preferred_language})`;
      if (p.id === state.profileId) {
        opt.selected = true;
      }
      profileSelect.appendChild(opt);
    }
  }

  async function reloadProfiles(preferredId = null) {
    const res = await listProfiles();
    let profiles = res.profiles || [];
    if (profiles.length === 0) {
      const created = await createProfile({
        display_name: "My Story",
        preferred_language: "auto",
        bio_note: "Default storyteller profile",
      });
      profiles = [created];
    }
    state.profiles = profiles;

    const storedId = localStorage.getItem(STORAGE_KEY);
    const candidateId = preferredId || state.profileId || storedId;
    const match = profiles.find((p) => p.id === candidateId);
    const activeProfile = match || profiles[0];
    state.profileId = activeProfile.id;
    localStorage.setItem(STORAGE_KEY, state.profileId);
    syncDocumentLang(activeProfile.preferred_language);
    renderProfileSelect();
    await refreshAllViews();
  }
  state.reloadProfiles = reloadProfiles;

  profileSelect.addEventListener("change", async () => {
    resetAllForProfileSwitch();
    state.profileId = profileSelect.value;
    localStorage.setItem(STORAGE_KEY, state.profileId);
    const activeProfile = state.profiles.find((p) => p.id === state.profileId);
    if (activeProfile) {
      syncDocumentLang(activeProfile.preferred_language);
    }
    await refreshAllViews();
    if (activeProfile) {
      state.notifyStatus(
        `कहानीकार प्रोफ़ाइल बदली गई · Switched to profile: ${activeProfile.display_name}`
      );
    }
  });

  newProfileBtn.addEventListener("click", () => {
    newProfilePanel.classList.toggle("hidden");
    if (!newProfilePanel.classList.contains("hidden")) {
      newProfileName.focus();
    }
  });

  cancelNewProfileBtn.addEventListener("click", () => {
    newProfilePanel.classList.add("hidden");
  });

  newProfileForm.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    const displayName = newProfileName.value.trim();
    if (!displayName) {
      return;
    }
    try {
      resetAllForProfileSwitch();
      const created = await createProfile({
        display_name: displayName,
        preferred_language: newProfileLang.value,
        bio_note: newProfileBio.value.trim(),
      });
      newProfileName.value = "";
      newProfileBio.value = "";
      newProfilePanel.classList.add("hidden");
      await reloadProfiles(created.id);
      state.notifyStatus(
        `नई प्रोफ़ाइल तैयार व चुनी गई · Created & selected profile: ${created.display_name}`
      );
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || "Failed to create profile."),
        true
      );
    }
  });

  try {
    const health = await fetchHealth();
    await reloadProfiles();
    state.notifyStatus(
      `स्वागत है — सेवा तैयार है · Backend ${health.status} (v${health.version}) — Ready`
    );
  } catch (err) {
    state.notifyStatus(
      formatFriendlyError(err?.code, err?.message || "Startup error."),
      true
    );
  }
}

document.addEventListener("DOMContentLoaded", () => {
  void bootstrapApp();
});

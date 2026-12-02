/**
 * Top-level SPA router and state coordinator (M7-web).
 */

import { fetchHealth } from "./api.js";
import { mountInterviewView } from "./interview.js";
import { mountBookView } from "./book.js";
import { mountMemoryView } from "./memory.js";
import { mountSettingsView } from "./settings.js";

const state = {
  activeTab: "interview",
  profileId: null,
};

function setupTabs() {
  const buttons = document.querySelectorAll(".tab-btn");
  const panels = document.querySelectorAll(".tab-panel");
  for (const btn of buttons) {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      state.activeTab = target;
      for (const b of buttons) {
        b.classList.toggle("active", b.dataset.tab === target);
      }
      for (const p of panels) {
        p.classList.toggle("active", p.id === `view-${target}`);
      }
    });
  }
}

async function bootstrapApp() {
  /* [A-TEAM-STUB:M7-web] */
  setupTabs();
  mountInterviewView(document.getElementById("view-interview"), state);
  mountBookView(document.getElementById("view-book"), state);
  mountMemoryView(document.getElementById("view-memory"), state);
  mountSettingsView(document.getElementById("view-settings"), state);
  const banner = document.getElementById("status-banner");
  try {
    const health = await fetchHealth();
    if (banner) {
      banner.textContent = `Backend ${health.status} (v${health.version})`;
    }
  } catch (err) {
    if (banner) {
      banner.textContent = `Health check error: ${err.message}`;
    }
  }
}

document.addEventListener("DOMContentLoaded", () => {
  void bootstrapApp();
});

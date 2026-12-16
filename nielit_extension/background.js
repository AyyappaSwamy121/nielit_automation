const SESSION_KEY = 'nielit_portal_session';
let reinjectTimers = {};

async function loadState() {
  const obj = await chrome.storage.session.get(SESSION_KEY);
  return (
    obj[SESSION_KEY] || {
      portalWindowId: null,
      portalTabId: null,
      deskTabId: null,
      deskWindowId: null,
      activeRun: null,
    }
  );
}

async function saveState(state) {
  await chrome.storage.session.set({ [SESSION_KEY]: state });
}

function splitBounds(screen) {
  const w = Number(screen?.availWidth) >= 640 ? Number(screen.availWidth) : 1920;
  const h = Number(screen?.availHeight) >= 480 ? Number(screen.availHeight) : 1080;
  const x0 = Number(screen?.availLeft) || 0;
  const y0 = Number(screen?.availTop) || 0;
  const half = Math.floor(w / 2);
  return {
    left: { left: x0, top: y0, width: half, height: h, state: 'normal' },
    right: { left: x0 + half, top: y0, width: w - half, height: h, state: 'normal' },
  };
}

async function tabExists(tabId) {
  if (!tabId) return null;
  try {
    return await chrome.tabs.get(tabId);
  } catch {
    return null;
  }
}

async function ensureRightPortalWindow(state, portalUrl, rightBounds) {
  const existing = await tabExists(state.portalTabId);
  if (existing) {
    try {
      await chrome.windows.update(existing.windowId, { ...rightBounds, focused: true });
    } catch {
      // Ignore window resize restrictions cleanly.
    }
    const curUrl = (existing.url || '').toLowerCase();
    if (!curUrl.includes('nielit.') || curUrl.includes('error') || curUrl.includes('home.aspx')) {
      try {
        await chrome.tabs.update(existing.id, { url: portalUrl });
      } catch {
        // Fallback if tab closed concurrently.
      }
    }
    state.portalWindowId = existing.windowId;
    state.portalTabId = existing.id;
    return await tabExists(existing.id);
  }

  let createdWin;
  try {
    createdWin = await chrome.windows.create({
      url: portalUrl,
      ...rightBounds,
      focused: true,
      type: 'normal',
    });
  } catch {
    createdWin = await chrome.windows.create({
      url: portalUrl,
      focused: true,
      type: 'normal',
    });
  }
  const tab = createdWin.tabs && createdWin.tabs[0];
  state.portalWindowId = createdWin.id;
  state.portalTabId = tab ? tab.id : null;
  return tab;
}

async function injectFiller(tabId) {
  const tab = await tabExists(tabId);
  if (!tab || !tab.url || !tab.url.startsWith('https://')) return;
  try {
    await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      files: ['portal_filler.js'],
    });
  } catch {
    // Frame may still be loading; webNavigation.onCompleted will re-trigger.
  }
}

function scheduleReinject(tabId, delayMs = 150) {
  clearTimeout(reinjectTimers[tabId]);
  reinjectTimers[tabId] = setTimeout(async () => {
    const state = await loadState();
    if (!state.activeRun || state.activeRun.done || state.portalTabId !== tabId) return;
    await injectFiller(tabId);
  }, delayMs);
}

async function notifyDeskTab(deskTabId, payload) {
  if (!deskTabId) return;
  try {
    await chrome.tabs.sendMessage(deskTabId, { source: 'NIELIT_EXT_BG', ...payload });
  } catch {
    // Desk tab might have closed or navigated.
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      const state = await loadState();

      if (msg.type === 'GET_EXT_STATUS') {
        const existing = await tabExists(state.portalTabId);
        sendResponse({
          browserOpen: Boolean(existing),
          currentCandidateId: state.activeRun ? state.activeRun.candidateId : null,
        });
        return;
      }

      if (msg.type === 'LAUNCH_AND_FILL') {
        const bounds = splitBounds(msg.screen);
        if (sender.tab) {
          state.deskTabId = sender.tab.id;
          state.deskWindowId = sender.tab.windowId;
          try {
            await chrome.windows.update(sender.tab.windowId, bounds.left);
          } catch {
            // Ignore if OS denies move.
          }
        }

        const p = msg.payload || {};
        const runId = `${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
        const sameCandidate =
          state.activeRun &&
          Number(state.activeRun.candidateId) === Number(p.candidate_id) &&
          !msg.force;

        const mappingList = Object.entries(p.mapping || {}).map(([field, spec]) => ({
          field,
          spec,
        }));

        state.activeRun = {
          runId,
          candidateId: p.candidate_id,
          payload: p,
          mappingList,
          force: Boolean(msg.force),
          completedFields: sameCandidate ? state.activeRun.completedFields || [] : [],
          uploadedFiles: sameCandidate ? state.activeRun.uploadedFiles || [] : [],
          errorResetCount: 0,
          courseResetDone: false,
          done: false,
          completeUrl: msg.completeUrl || '',
        };

        const tab = await ensureRightPortalWindow(state, p.portal_url, bounds.right);
        await saveState(state);

        if (tab && tab.status === 'complete' && tab.url && tab.url.startsWith('https://')) {
          scheduleReinject(tab.id, 120);
        }
        sendResponse({ ok: true, runId, tabId: tab ? tab.id : null });
        return;
      }

      if (msg.type === 'GET_ACTIVE_RUN') {
        const tabId = sender.tab ? sender.tab.id : null;
        if (!state.activeRun || state.activeRun.done || (tabId && state.portalTabId && tabId !== state.portalTabId)) {
          sendResponse({ activeRun: null });
          return;
        }
        sendResponse({ activeRun: state.activeRun });
        return;
      }

      if (msg.type === 'MARK_PROGRESS') {
        if (state.activeRun && state.activeRun.runId === msg.runId) {
          const comp = new Set(state.activeRun.completedFields || []);
          for (const f of msg.completedFields || []) comp.add(f);
          const upl = new Set(state.activeRun.uploadedFiles || []);
          for (const f of msg.uploadedFiles || []) upl.add(f);
          state.activeRun.completedFields = Array.from(comp);
          state.activeRun.uploadedFiles = Array.from(upl);
          await saveState(state);
        }
        sendResponse({ ok: true });
        return;
      }

      if (msg.type === 'NAVIGATE_PORTAL_BASE') {
        if (state.activeRun && state.activeRun.runId === msg.runId && state.portalTabId) {
          const resets = Number(state.activeRun.errorResetCount || 0);
          if (msg.isErrorRecovery && resets >= 1) {
            state.activeRun.done = true;
            await saveState(state);
            await notifyDeskTab(state.deskTabId, {
              type: 'PORTAL_FILL_FINISHED',
              candidateId: state.activeRun.candidateId,
              ok: false,
              completed: state.activeRun.completedFields || [],
              pending: [],
              error: 'NIELIT portal returned an error page twice; stopped automatically to prevent repeated filling.',
              completeUrl: state.activeRun.completeUrl || '',
            });
            sendResponse({ ok: false, stopped: true });
            return;
          }
          state.activeRun.completedFields = [];
          state.activeRun.uploadedFiles = [];
          state.activeRun.errorResetCount = msg.isErrorRecovery ? resets + 1 : resets;
          if (msg.isCourseReset) state.activeRun.courseResetDone = true;
          state.activeRun.done = false;
          await saveState(state);
          await chrome.tabs.update(state.portalTabId, { url: msg.url });
        }
        sendResponse({ ok: true });
        return;
      }

      if (msg.type === 'COMPLETE_RUN') {
        if (state.activeRun && state.activeRun.runId === msg.runId && !state.activeRun.done) {
          state.activeRun.done = true;
          const comp = new Set(state.activeRun.completedFields || []);
          for (const f of msg.completed || []) comp.add(f);
          state.activeRun.completedFields = Array.from(comp);
          await saveState(state);
          await notifyDeskTab(state.deskTabId, {
            type: 'PORTAL_FILL_FINISHED',
            candidateId: state.activeRun.candidateId,
            ok: Boolean(msg.ok),
            completed: msg.completed || [],
            pending: msg.pending || [],
            error: msg.error || '',
            completeUrl: state.activeRun.completeUrl || '',
          });
        }
        sendResponse({ ok: true });
        return;
      }

      sendResponse({ ok: false });
    } catch (err) {
      sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
    }
  })();
  return true;
});

chrome.webNavigation.onCompleted.addListener((details) => {
  (async () => {
    const state = await loadState();
    if (!state.activeRun || state.activeRun.done) return;
    if (details.tabId !== state.portalTabId) return;
    if (!details.url || !details.url.startsWith('https://')) return;
    if (details.url.includes('ImportantNotification')) return;
    scheduleReinject(details.tabId, 180);
  })();
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  if (changeInfo.status !== 'complete') return;
  (async () => {
    const state = await loadState();
    if (!state.activeRun || state.activeRun.done) return;
    if (tabId !== state.portalTabId) return;
    if (!tab?.url || !tab.url.startsWith('https://')) return;
    scheduleReinject(tabId, 200);
  })();
});

chrome.tabs.onRemoved.addListener((tabId) => {
  (async () => {
    const state = await loadState();
    if (state.portalTabId === tabId) {
      state.portalTabId = null;
      state.portalWindowId = null;
      if (state.activeRun) state.activeRun.done = true;
      await saveState(state);
    }
  })();
});

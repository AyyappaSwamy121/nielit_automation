(async function () {
  if (
    window.location.protocol !== 'https:' ||
    !/^([a-z0-9-]+\.)*nielit\.(gov\.in|in)$/i.test(window.location.hostname)
  ) {
    return;
  }
  if (/ImportantNotification/i.test(window.location.href)) {
    return;
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  let unloading = false;
  const normText = (t) => String(t || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  const normCompact = (t) => String(t || '').toLowerCase().replace(/[^a-z0-9]+/g, '');

  const OPTION_ALIASES = {
    applied_as: { 'through institute': 'nielit center accredited institute' },
    category: {
      obc: 'other backward class',
      sc: 'scheduled caste',
      st: 'scheduled tribe',
      oc: 'general',
    },
    religion: {
      hindu: 'hinduism',
      christian: 'christianity',
      muslim: 'islam',
    },
    district: {
      'ysr kadapa': 'kadapa',
      cuddapah: 'kadapa',
      'spsr nellore': 'sri potti sri ramulu nellore',
      nellore: 'sri potti sri ramulu nellore',
      trichy: 'tiruchirappalli',
      tuticorin: 'thoothukudi',
      tanjore: 'thanjavur',
    },
    course: {
      aida: 'ai development associate',
      'artificial intelligence development associate': 'ai development associate',
      ccc: 'course on computer concepts',
      bcc: 'basic computer course',
      acc: 'awareness in computer concepts',
      ecc: 'ecc',
      cccp: 'ccc plus',
      'o level': 'o level',
      'a level': 'a level',
      'b level': 'b level',
      'c level': 'c level',
    },
  };

  function stripDistrictNoise(t) {
    return String(t || '').replace(/\b(district|distt?)\b/gi, ' ').replace(/\s+/g, ' ').trim();
  }

  function levenshteinSimilarity(a, b) {
    const s = normCompact(a);
    const t = normCompact(b);
    if (!s || !t) return 0;
    if (s === t) return 1;
    const m = s.length;
    const n = t.length;
    const dp = Array.from({ length: n + 1 }, (_, j) => j);
    for (let i = 1; i <= m; i++) {
      let prev = dp[0];
      dp[0] = i;
      for (let j = 1; j <= n; j++) {
        const tmp = dp[j];
        dp[j] = s[i - 1] === t[j - 1] ? prev : 1 + Math.min(prev, dp[j], dp[j - 1]);
        prev = tmp;
      }
    }
    return 1 - dp[n] / Math.max(m, n);
  }

  function extractCourseCodes(raw) {
    const codes = [];
    const re = /\(([^()]{1,32})\)/g;
    let m;
    while ((m = re.exec(String(raw || ''))) !== null) {
      const inner = m[1].trim();
      if (/^[A-Z0-9][A-Z0-9\/_-]*$/i.test(inner)) {
        codes.push(inner.toLowerCase());
      }
    }
    return codes;
  }

  function canonicalCourseName(raw) {
    let s = String(raw || '')
      .replace(/[’‘]/g, "'")
      .replace(/[“”]/g, '"')
      .replace(/&/g, ' and ')
      .replace(/\(([A-Z]{1,5}\/[0-9A-Z\/-]+|VL\d+-\d+|DVP-[A-Z]+|MAT-O|CCCP?|BCC|ACC|ECC|[OABC])\)\s*$/i, '')
      .replace(/\(([A-Z]{1,5}\/[0-9A-Z\/-]+)\)/gi, '');
    let n = normText(s);
    for (const [k, target] of Object.entries(OPTION_ALIASES.course || {})) {
      if (n === k) {
        n = target;
        break;
      }
    }
    return n;
  }

  function getOpenFormCourseName() {
    const txt = document.body?.innerText || '';
    const m = txt.match(/REGISTRATION APPLICATION FORM FOR COURSE\s*[–\-:]\s*([^\r\n]+)/i);
    return m ? m[1].trim() : '';
  }

  function coursesMatch(a, b) {
    const ca = canonicalCourseName(a);
    const cb = canonicalCourseName(b);
    if (!ca || !cb) return false;
    if (ca === cb) return true;
    const compA = normCompact(ca);
    const compB = normCompact(cb);
    if (compA && compB && compA === compB) return true;
    const codesA = extractCourseCodes(a);
    const codesB = extractCourseCodes(b);
    if (codesA.length && codesB.some((c) => codesA.includes(c))) return true;
    if (Math.min(compA.length, compB.length) >= 8 && (compA.includes(compB) || compB.includes(compA))) return true;
    return false;
  }

  function scoreCourseCandidate(linkText, targetCourse) {
    const rawLink = String(linkText || '').trim();
    const rawTarget = String(targetCourse || '').trim();
    if (!rawLink || !rawTarget) return 0;
    if (rawLink.toLowerCase() === rawTarget.toLowerCase()) return 1000;
    const tCodes = extractCourseCodes(rawTarget);
    const lCodes = extractCourseCodes(rawLink);
    if (tCodes.length && lCodes.some((c) => tCodes.includes(c))) return 950;
    const cLink = canonicalCourseName(rawLink);
    const cTarget = canonicalCourseName(rawTarget);
    if (cLink && cTarget && cLink === cTarget) return 900;
    const compLink = normCompact(cLink);
    const compTarget = normCompact(cTarget);
    if (compLink && compTarget && compLink === compTarget) return 850;
    if (cTarget.length >= 6 && cLink) {
      if (cLink.includes(cTarget) || cTarget.includes(cLink)) {
        const lenDiff = Math.abs(compLink.length - compTarget.length);
        return Math.max(600, 800 - lenDiff);
      }
    }
    const stop = new Set(['of', 'in', 'for', 'and', 'the', 'to', 'on', 'with', 'using', 'level', 'course']);
    const tTokens = cTarget.split(' ').filter((w) => w && !stop.has(w));
    const lTokens = cLink.split(' ').filter((w) => w && !stop.has(w));
    if (tTokens.length && lTokens.length) {
      const common = tTokens.filter((w) => lTokens.includes(w)).length;
      const overlap = (2 * common) / (tTokens.length + lTokens.length);
      if (overlap >= 0.78) return Math.round(500 + overlap * 200);
    }
    return 0;
  }

  function findCourseLinkOnPage(targetCourse) {
    const links = Array.from(document.querySelectorAll('a')).filter((a) => {
      if (!isVisible(a)) return false;
      const href = (a.getAttribute('href') || '').toLowerCase();
      const txt = (a.innerText || '').trim();
      if (!txt || txt.toLowerCase() === 'courses') return false;
      return href.includes('aboutcourse') || href.includes('rulesforonlineregistration');
    });
    let best = null;
    let bestScore = 0;
    let runnerUp = 0;
    for (const a of links) {
      const sc = scoreCourseCandidate(a.innerText, targetCourse);
      if (sc > bestScore) {
        runnerUp = bestScore;
        bestScore = sc;
        best = a;
      } else if (sc > runnerUp) {
        runnerUp = sc;
      }
    }
    if (bestScore >= 600 || (bestScore >= 500 && bestScore - runnerUp >= 40)) {
      return best;
    }
    return null;
  }

  function isVisible(el) {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    return Boolean(el.offsetParent !== null || el.getClientRects().length > 0);
  }

  function dispatchFieldEvents(el) {
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
  }

  function formatDateValue(val, fmt) {
    if (!fmt || !val) return String(val || '');
    const m = String(val).trim().match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!m) return String(val);
    if (fmt === '%d-%b-%Y') {
      const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
      const mon = months[parseInt(m[2], 10) - 1];
      if (mon) return `${m[3]}-${mon}-${m[1]}`;
    }
    return String(val);
  }

  function matchSelectOption(selectEl, value, field = '') {
    const raw = String(value || '').trim();
    if (!raw || !selectEl) return null;
    const opts = Array.from(selectEl.options || []).filter((o) => !o.text.trim().startsWith('--') && o.text.trim() !== '');
    const cf = raw.toLowerCase();

    let hit = opts.filter((o) => o.text.trim().toLowerCase() === cf);
    if (hit.length === 1) return hit[0];

    hit = opts.filter((o) => o.text.split('/')[0].trim().toLowerCase() === cf);
    if (hit.length === 1) return hit[0];

    const cleanRaw = field === 'district' ? stripDistrictNoise(raw) : raw;
    let valNorm = normText(cleanRaw);
    if (OPTION_ALIASES[field]) {
      for (const [k, target] of Object.entries(OPTION_ALIASES[field])) {
        if (valNorm === k || (k.length >= 4 && valNorm.startsWith(k + ' '))) {
          valNorm = target;
          break;
        }
      }
    }

    const optNormFirst = (o) => {
      const first = o.text.split('/')[0];
      return field === 'district' ? normText(stripDistrictNoise(first)) : normText(first);
    };
    const optNormFull = (o) => (field === 'district' ? normText(stripDistrictNoise(o.text)) : normText(o.text));

    hit = opts.filter((o) => optNormFirst(o) === valNorm || optNormFull(o) === valNorm);
    if (hit.length === 1) return hit[0];

    const valCompact = normCompact(valNorm);
    if (valCompact) {
      hit = opts.filter((o) => normCompact(optNormFirst(o)) === valCompact || normCompact(optNormFull(o)) === valCompact);
      if (hit.length === 1) return hit[0];
    }

    let bestOpt = null;
    let bestSim = 0;
    let secondSim = 0;
    if ((field === 'district' || field === 'centre' || field === 'state') && valCompact.length >= 4) {
      for (const o of opts) {
        const sim = Math.max(
          levenshteinSimilarity(optNormFirst(o), valNorm),
          levenshteinSimilarity(optNormFull(o), valNorm)
        );
        if (sim > bestSim) {
          secondSim = bestSim;
          bestSim = sim;
          bestOpt = o;
        } else if (sim > secondSim) {
          secondSim = sim;
        }
      }
      if (bestOpt && bestSim >= 0.85 && bestSim - secondSim >= 0.08) {
        return bestOpt;
      }
    }

    if (valNorm.length >= 5) {
      hit = opts.filter((o) => {
        const first = optNormFirst(o);
        return first && (first.startsWith(valNorm) || valNorm.startsWith(first));
      });
      if (hit.length === 1) return hit[0];
      if (valCompact.length >= 5) {
        hit = opts.filter((o) => {
          const oc = normCompact(optNormFull(o));
          return oc && (oc.includes(valCompact) || valCompact.includes(oc));
        });
        if (hit.length === 1) return hit[0];
      }
    }

    if (field === 'centre') {
      const stripCentre = (t) => String(t || '').replace(/^[A-Z0-9]+\/[0-9A-Z\/-]+\s*[–\-]\s*/i, '').trim();
      const cCompact = normCompact(stripCentre(raw));
      if (cCompact.length >= 5) {
        const cHits = opts.filter((o) => {
          const oc = normCompact(stripCentre(o.text));
          return oc && (oc.includes(cCompact) || cCompact.includes(oc));
        });
        if (cHits.length === 1) return cHits[0];
      }
    }

    if ((field === 'district' || field === 'centre' || field === 'state') && valCompact.length >= 4) {
      if (bestOpt && bestSim >= 0.80 && bestSim - secondSim >= 0.08) {
        return bestOpt;
      }
    }
    return null;
  }

  async function waitForDependentSelect(sel, targetVal, timeoutMs = 15000, waitOpts = {}) {
    const { prevEl = null, hadOptions = false, field = '' } = waitOpts;
    const startedAt = Date.now();
    const deadline = startedAt + timeoutMs;
    while (Date.now() < deadline) {
      if (typeof unloading !== 'undefined' && unloading) return false;
      const el = document.querySelector(sel);
      if (el && !el.disabled) {
        const swapped = prevEl ? el !== prevEl : true;
        const settledWait = !hadOptions || swapped || Date.now() - startedAt >= 1200;
        if (settledWait) {
          const opts = Array.from(el.options || []).filter((o) => !o.text.trim().startsWith('--') && o.text.trim() !== '');
          if (opts.length > 0) {
            if (!targetVal || matchSelectOption(el, targetVal, field)) return true;
            const target = normCompact(targetVal);
            const found = opts.some((o) => {
              const n = normCompact(o.text);
              return n === target || n.includes(target) || target.includes(n);
            });
            if (found) return true;
          }
        }
      }
      await sleep(75);
    }
    return false;
  }

  async function dismissAlertModal(timeoutMs = 5000) {
    const closeSelectors = [
      '#CancleBtn',
      '#PopUpPanel input[value="Close"]',
      '#PopUpPanel button',
      'input[type="submit"][value="Close"]',
      'input[type="button"][value="Close"]',
    ];
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      for (const sel of closeSelectors) {
        const btn = document.querySelector(sel);
        if (btn && isVisible(btn) && /close/i.test(btn.value || btn.innerText || '')) {
          // Wait briefly for ASP.NET Sys.Application ModalPopupExtender initialization
          await sleep(200);
          if (!isVisible(btn)) return true;
          btn.click();
          const hideDeadline = Date.now() + 2500;
          while (Date.now() < hideDeadline) {
            if (unloading) return true;
            const panel = document.querySelector('#PopUpPanel');
            if (!isVisible(btn) && (!panel || !isVisible(panel))) return true;
            await sleep(80);
          }
          return true;
        }
      }
      const fallbackBtn = Array.from(document.querySelectorAll('button, [role="button"], input[type="button"], input[type="submit"]'))
        .find((b) => isVisible(b) && (b.innerText || b.value || '').trim().toLowerCase() === 'close');
      if (fallbackBtn) {
        await sleep(200);
        if (!isVisible(fallbackBtn)) return true;
        fallbackBtn.click();
        await sleep(250);
        return true;
      }
      await sleep(80);
    }
    return false;
  }

  function querySelectorSafe(sel) {
    if (!sel || typeof sel !== 'string') return [];
    const htMatch = sel.match(/^([a-zA-Z0-9*._#\[\]='"-]*):has-text\((['"])(.+?)\2\)$/);
    if (htMatch) {
      const baseSel = htMatch[1] || '*';
      const needle = htMatch[3].trim().toLowerCase();
      try {
        return Array.from(document.querySelectorAll(baseSel)).filter((el) => {
          const txt = (el.innerText || el.value || '').trim().toLowerCase();
          return txt.includes(needle);
        });
      } catch {
        return [];
      }
    }
    try {
      return Array.from(document.querySelectorAll(sel));
    } catch {
      return [];
    }
  }

  function findElementBySpec(spec) {
    if (spec.selector) {
      const list = querySelectorSafe(spec.selector);
      const allowHidden = spec.type === 'file';
      const filtered = list.filter((e) => !e.disabled && (allowHidden || isVisible(e)));
      if (filtered.length > 0) return filtered;
    }
    for (const labelText of spec.labels || []) {
      const target = labelText.trim().toLowerCase();
      for (const lbl of document.querySelectorAll('label')) {
        const txt = (lbl.innerText || '').trim().toLowerCase();
        if (txt === target || txt.includes(target)) {
          const id = lbl.getAttribute('for');
          const el = id ? document.getElementById(id) : lbl.querySelector('input,select,textarea');
          if (el && !el.disabled && (spec.type === 'file' || isVisible(el))) return [el];
        }
      }
    }
    return [];
  }

  function isBatchableTextSpec(spec) {
    return (
      Boolean(spec.selector) &&
      !['file', 'checkbox', 'radio'].includes(spec.type) &&
      !spec.date_format &&
      !spec.wait_for_dependent &&
      !spec.dismiss_modal
    );
  }

  function base64ToFile(fileSpec) {
    const raw = atob(fileSpec.base64);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    return new File([bytes], fileSpec.filename, { type: fileSpec.content_type || 'image/jpeg' });
  }

  function findByTextMatch(selectors, regex) {
    for (const sel of selectors || []) {
      for (const el of querySelectorSafe(sel)) {
        if (isVisible(el) && !el.disabled) return el;
      }
    }
    if (regex) {
      for (const el of document.querySelectorAll('a, button, input[type="button"], input[type="submit"], [role="button"]')) {
        const txt = (el.innerText || el.value || '').trim();
        if (isVisible(el) && !el.disabled && regex.test(txt)) return el;
      }
    }
    return null;
  }

  const resp = await chrome.runtime.sendMessage({ type: 'GET_ACTIVE_RUN' });
  const run = resp && resp.activeRun;
  if (!run || run.done) return;

  const bodyLowerNow = (document.body?.innerText || '').toLowerCase();
  const isErrorPage =
    bodyLowerNow.includes('error occured during the execution') ||
    bodyLowerNow.includes('please go to home page and try again') ||
    bodyLowerNow.includes('return to the home page');
  const isDonePage =
    bodyLowerNow.includes('registration successful') ||
    bodyLowerNow.includes('print application');
  if (isErrorPage || isDonePage) {
    await chrome.runtime.sendMessage({
      type: 'NAVIGATE_PORTAL_BASE',
      runId: run.runId,
      url: run.payload.portal_url,
      isErrorRecovery: isErrorPage,
    });
    return;
  }

  const isFormFrame = Boolean(document.querySelector('#DdlAccState'));
  const isTopWindow = window === window.top;
  const prereqs = run.payload.prerequisites || {};
  const targetCourse = String(run.payload?.data?.course || prereqs.course_text || 'AI Development Associate').trim();

  // If the open registration form is for a different course than this candidate's course, reset to base portal URL once.
  if (isFormFrame && targetCourse && !run.courseResetDone) {
    const openCourse = getOpenFormCourseName();
    if (openCourse && !coursesMatch(openCourse, targetCourse)) {
      await chrome.runtime.sendMessage({
        type: 'NAVIGATE_PORTAL_BASE',
        runId: run.runId,
        url: run.payload.portal_url,
        isCourseReset: true,
      });
      return;
    }
  }

  // Hide notification banner in top frame if visible
  if (isTopWindow) {
    const notif = document.getElementById('showimage');
    if (notif && isVisible(notif)) notif.style.display = 'none';
  }

  // Handle landing & static-URL prerequisites in top frame OR child iframes (Home.aspx, allCourses.aspx, RulesForOnlineRegistration.aspx)
  if (!isFormFrame) {
    if (window.__nielitPrereqRunning === run.runId) return;
    window.__nielitPrereqRunning = run.runId;
    try {
      const courseNeedle = targetCourse;
      const courseRegex = new RegExp(courseNeedle.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
      const dynamicSelectors = (prereqs.course_selectors || []).filter((s) => {
        if (!/AI Development Associate/i.test(s)) return true;
        return coursesMatch('AI Development Associate', courseNeedle);
      });
      const doneSteps = new Set();
      const deadline = Date.now() + 20000;
      while (Date.now() < deadline) {
        const curState = await chrome.runtime.sendMessage({ type: 'GET_ACTIVE_RUN' });
        if (!curState?.activeRun || curState.activeRun.done || curState.activeRun.runId !== run.runId) return;
        if (document.querySelector(prereqs.form_anchor_selector || '#DdlAccState')) break;

        if (isTopWindow) {
          const notif = document.getElementById('showimage');
          if (notif && isVisible(notif)) notif.style.display = 'none';
        }

        const bodyLower = (document.body?.innerText || '').toLowerCase();
        if (bodyLower.includes('registration successful') || bodyLower.includes('print application')) {
          await chrome.runtime.sendMessage({ type: 'NAVIGATE_PORTAL_BASE', runId: run.runId, url: run.payload.portal_url });
          return;
        }

        if (!doneSteps.has('declaration')) {
          const chk = findByTextMatch(prereqs.declaration_checkbox_selectors || ['#chk1']);
          const agree = findByTextMatch(prereqs.agree_button_selectors || ['#btnSave'], /i agree/i);
          if (chk && agree) {
            if (!chk.checked) chk.click();
            await sleep(100);
            if (!agree.disabled) {
              doneSteps.add('declaration');
              agree.click();
              await sleep(250);
              continue;
            }
          }
        }

        if (!doneSteps.has('course')) {
          const courseEl = findCourseLinkOnPage(courseNeedle) || findByTextMatch(dynamicSelectors, courseRegex);
          if (courseEl) {
            doneSteps.add('course');
            if (courseEl.tagName.toLowerCase() === 'select') {
              const opt = matchSelectOption(courseEl, courseNeedle, 'course');
              if (opt) {
                courseEl.value = opt.value;
                dispatchFieldEvents(courseEl);
              }
              const proc = findByTextMatch(prereqs.proceed_button_selectors || [], /proceed/i);
              if (proc) proc.click();
            } else {
              courseEl.click();
            }
            await sleep(250);
            continue;
          }
        }

        if (!doneSteps.has('apply_online')) {
          const applyBtn = findByTextMatch(prereqs.apply_online_selectors || ["input[value='Apply Online']"], /^apply online$/i);
          if (applyBtn) {
            doneSteps.add('apply_online');
            applyBtn.click();
            await sleep(250);
            continue;
          }
        }

        // If top window only wraps iframes and holds none of the interactive buttons, exit cleanly;
        // child frame instances handle their own buttons.
        if (isTopWindow && document.querySelector('iframe')) {
          return;
        }

        await sleep(150);
      }
    } finally {
      window.__nielitPrereqRunning = null;
    }
    if (!document.querySelector('#DdlAccState')) return;
  }

  // Inside registration form frame (#DdlAccState present)
  if (window.__nielitFillingRunId === run.runId) return;
  window.__nielitFillingRunId = run.runId;

  const markUnloading = () => {
    unloading = true;
  };
  window.addEventListener('beforeunload', markUnloading, { once: true });
  window.addEventListener('pagehide', markUnloading, { once: true });

  // Dismiss Accreditation Alert modal immediately if VISIBLE after a postback reload
  const popupPanelEl = document.querySelector('#PopUpPanel');
  const cancelBtnEl = document.querySelector('#CancleBtn');
  if ((popupPanelEl && isVisible(popupPanelEl)) || (cancelBtnEl && isVisible(cancelBtnEl))) {
    await dismissAlertModal(4000);
    if (unloading) return;
  }

  async function waitForPageSettled(maxWaitMs = 12000, doneCondition = null, minWaitMs = 0) {
    const startedAt = Date.now();
    const deadline = startedAt + maxWaitMs;
    while (Date.now() < deadline) {
      if (unloading) return 'reloading';
      if (doneCondition && Date.now() - startedAt >= minWaitMs && doneCondition()) return 'ready';
      await sleep(100);
    }
    return unloading ? 'reloading' : 'ready';
  }

  const { mapping = {}, data = {}, files = {} } = run.payload;
  const mappingEntries = Array.isArray(run.mappingList) && run.mappingList.length
    ? run.mappingList.map((item) => [item.field, item.spec])
    : Object.entries(mapping);
  const completedSet = new Set(run.completedFields || []);
  const uploadedSet = new Set(run.uploadedFiles || []);
  const force = Boolean(run.force);

  // If the page holds stale values from a previously submitted candidate, reset cleanly
  const existingName = (document.querySelector('#txtAppName')?.value || '').trim();
  const targetName = String(data.name || '').trim();
  if (!force && completedSet.size === 0 && existingName && targetName && existingName.toLowerCase() !== targetName.toLowerCase()) {
    await chrome.runtime.sendMessage({ type: 'NAVIGATE_PORTAL_BASE', runId: run.runId, url: run.payload.portal_url });
    return;
  }

  const completedNow = [];
  const pending = [];

  async function reportProgress(newCompleted, newUploaded) {
    if (!newCompleted.length && !newUploaded.length) return;
    await chrome.runtime.sendMessage({
      type: 'MARK_PROGRESS',
      runId: run.runId,
      completedFields: newCompleted,
      uploadedFiles: newUploaded,
    });
  }

  async function ensureSalutationFromGender() {
    const genderStr = String(data.gender || '').trim().toLowerCase();
    const salTarget = { male: 'mr.', female: 'ms.', transgender: 'others' }[genderStr];
    const salEl = document.querySelector('#ddlSalutaionName');
    if (salEl && isVisible(salEl) && !salEl.disabled && salTarget) {
      const curSal = salEl.options[salEl.selectedIndex]?.text?.trim() || '';
      if (curSal.startsWith('--')) {
        const mOpt = Array.from(salEl.options).find((o) => o.text.split('/')[0].trim().toLowerCase() === salTarget);
        if (mOpt) {
          const hasSalPostback = (salEl.getAttribute('onchange') || '').includes('__doPostBack');
          salEl.value = mOpt.value;
          dispatchFieldEvents(salEl);
          if (hasSalPostback) {
            const st = await waitForPageSettled(3500, () => !salEl.isConnected, 250);
            if (st === 'reloading') {
              window.__nielitAbortedForReload = true;
            }
          }
        }
      }
    }
  }

  let batchQueue = [];

  async function flushBatch() {
    if (!batchQueue.length) return;
    const toProcess = batchQueue;
    batchQueue = [];
    const filledBatch = [];
    for (const item of toProcess) {
      const matches = findElementBySpec(item.spec);
      if (matches.length !== 1) {
        await fillSingle(item.field, item.spec, item.val);
        continue;
      }
      const el = matches[0];
      const tag = el.tagName.toLowerCase();
      const itype = (el.getAttribute('type') || 'text').toLowerCase();
      if ((tag !== 'input' && tag !== 'textarea') || (tag === 'input' && !['text', 'email', 'tel', 'number', 'search', 'url', ''].includes(itype))) {
        await fillSingle(item.field, item.spec, item.val);
        continue;
      }
      if (el.readOnly || (el.getAttribute('onchange') || '').includes('__doPostBack')) {
        await fillSingle(item.field, item.spec, item.val);
        continue;
      }
      const maxLen = el.getAttribute('maxlength');
      if (maxLen && /^\d+$/.test(maxLen) && String(item.val).length > parseInt(maxLen, 10)) {
        pending.push(`${item.field}: value exceeds control length`);
        continue;
      }
      const cur = el.value || '';
      if (!force && cur && cur.trim() !== String(item.val).trim()) {
        pending.push(`${item.field}: existing value differs; retained`);
        continue;
      }
      if (force || cur.trim() !== String(item.val).trim()) {
        el.value = String(item.val);
        dispatchFieldEvents(el);
      }
      completedSet.add(item.field);
      completedNow.push(item.field);
      filledBatch.push(item.field);
    }
    await reportProgress(filledBatch, []);
  }

  async function fillSingle(field, spec, value) {
    const matches = findElementBySpec(spec);
    if (!matches.length) {
      if (spec.selector) {
        const disabledMatch = querySelectorSafe(spec.selector).find((e) => e.disabled && isVisible(e) && e.tagName.toLowerCase() === 'select');
        if (disabledMatch && matchSelectOption(disabledMatch, value, field)) {
          const curDisabledText = disabledMatch.options[disabledMatch.selectedIndex]?.text?.trim() || '';
          if (curDisabledText && !curDisabledText.startsWith('--')) {
            if (!completedSet.has(field)) {
              completedSet.add(field);
              completedNow.push(field);
              await reportProgress([field], []);
            } else {
              completedNow.push(field);
            }
            return;
          }
        }
      }
      if (field === 'course') {
        const openCourse = getOpenFormCourseName();
        if (openCourse && coursesMatch(openCourse, value)) {
          completedSet.add(field);
          completedNow.push(field);
          await reportProgress([field], []);
          return;
        }
      }
      pending.push(`${field}: not uniquely visible`);
      return;
    }

    if (matches.length > 1 && matches.every((m) => (m.getAttribute('type') || '').toLowerCase() === 'radio')) {
      const target = String(value).trim().toLowerCase();
      const chosen = matches.find((r) => {
        const val = (r.value || '').trim().toLowerCase();
        const rid = r.id || '';
        const lbl = rid ? document.querySelector(`label[for="${rid}"]`) : null;
        const lblText = ((lbl ? lbl.innerText : '') || r.closest('label')?.innerText || r.parentElement?.innerText || '').trim().toLowerCase();
        const eng = lblText.split('/')[0].trim();
        return val === target || lblText === target || eng === target;
      });
      if (!chosen) {
        pending.push(`${field}: select radio option manually`);
        return;
      }
      if (!chosen.checked) {
        chosen.click();
        dispatchFieldEvents(chosen);
      }
      completedSet.add(field);
      completedNow.push(field);
      await reportProgress([field], []);
      return;
    }

    const el = matches[0];
    const tag = el.tagName.toLowerCase();
    const itype = (el.getAttribute('type') || '').toLowerCase();

    if (spec.type === 'file') {
      if (itype !== 'file') {
        pending.push(`${field}: expected file input`);
        return;
      }
      const fileSpec = files[field];
      if (!fileSpec || !fileSpec.base64) {
        pending.push(`${field}: missing file payload`);
        return;
      }
      if (force || !el.files || el.files.length === 0) {
        const dt = new DataTransfer();
        dt.items.add(base64ToFile(fileSpec));
        el.files = dt.files;
        uploadedSet.add(field);
        completedSet.add(field);
        completedNow.push(field);
        await reportProgress([field], [field]);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        // Wait for ASP.NET full-document or UpdatePanel upload postback (#ImgUpload*)
        // so consecutive uploads never collide on server __VIEWSTATE.
        const postState = await waitForPageSettled(8000, () => !el.isConnected, 300);
        if (postState === 'reloading') {
          window.__nielitAbortedForReload = true;
          return;
        }
        return;
      }
      uploadedSet.add(field);
      completedSet.add(field);
      completedNow.push(field);
      await reportProgress([field], [field]);
      return;
    }

    if (tag === 'select') {
      const chosenOpt = matchSelectOption(el, value, field);
      if (!chosenOpt) {
        pending.push(`${field}: option requires manual selection`);
        return;
      }
      const curText = el.options[el.selectedIndex]?.text?.trim() || '';
      const hasPostback = (el.getAttribute('onchange') || '').includes('__doPostBack');
      const isFullReloadSelect = hasPostback && !spec.wait_for_dependent;
      const isAccStatePostback = field === 'centre_state' && hasPostback;
      const depPrevEl = spec.wait_for_dependent ? document.querySelector(spec.wait_for_dependent) : null;
      const depHadOpts = depPrevEl
        ? Array.from(depPrevEl.options || []).filter((o) => !o.text.trim().startsWith('--') && o.text.trim() !== '').length > 0
        : false;
      const needsSelectChange =
        force ||
        curText.toLowerCase() !== chosenOpt.text.trim().toLowerCase() ||
        Boolean(spec.wait_for_dependent && !depHadOpts);
      let dispatchedSelectChange = false;
      if (needsSelectChange) {
        el.value = chosenOpt.value;
        // Record progress BEFORE triggering ASP.NET __doPostBack so full reloads resume cleanly.
        completedSet.add(field);
        completedNow.push(field);
        await reportProgress([field], []);
        dispatchFieldEvents(el);
        dispatchedSelectChange = true;
        if (isAccStatePostback) {
          const postState = await waitForPageSettled(12000, () => {
            const depEl = document.querySelector('#DdlAccCentre');
            if (!depEl || depEl.disabled || !isVisible(depEl)) return false;
            return Boolean(matchSelectOption(depEl, data.centre || 'NIELIT CHENNAI', 'centre'));
          });
          if (postState === 'reloading') {
            window.__nielitAbortedForReload = true;
            return;
          }
        } else if (isFullReloadSelect) {
          // Wait cleanly for either page reload, UpdatePanel replacement, or Alert modal
          const waitBudget = spec.dismiss_modal ? 8000 : 4000;
          const postState = await waitForPageSettled(waitBudget, () => {
            if (spec.dismiss_modal) {
              const cBtn = document.querySelector('#CancleBtn');
              const pPanel = document.querySelector('#PopUpPanel');
              if ((cBtn && isVisible(cBtn)) || (pPanel && isVisible(pPanel))) return true;
            }
            return !el.isConnected;
          }, 300);
          if (postState === 'reloading') {
            window.__nielitAbortedForReload = true;
            return;
          }
        } else if (hasPostback) {
          await sleep(150);
        }
      } else {
        completedSet.add(field);
        completedNow.push(field);
        await reportProgress([field], []);
      }

      if (spec.wait_for_dependent) {
        const depTarget = spec.wait_for_dependent === '#DdlAccCentre' ? (data.centre || '') : (data.district || '');
        const depField = spec.wait_for_dependent === '#DdlAccCentre' ? 'centre' : 'district';
        await waitForDependentSelect(spec.wait_for_dependent, depTarget, 15000, {
          prevEl: dispatchedSelectChange ? depPrevEl : null,
          hadOptions: dispatchedSelectChange && depHadOpts,
          field: depField,
        });
      }
      if (spec.dismiss_modal) {
        await dismissAlertModal(5000);
      }
      return;
    }

    if (itype === 'checkbox') {
      if (spec.type !== 'checkbox') {
        pending.push(`${field}: select manually`);
        return;
      }
      const wantsChecked = typeof value === 'boolean' ? value : ['1', 'true', 'yes', 'on'].includes(String(value).trim().toLowerCase());
      if (!wantsChecked) return;
      if (field === 'same_as_permanent_address' && data.district) {
        const pDist = document.querySelector('#ddlPdistrict');
        if (pDist && (pDist.options[pDist.selectedIndex]?.text?.trim() || '').startsWith('--')) {
          await waitForDependentSelect('#ddlPdistrict', data.district, 5000, { field: 'district' });
          const pDistFresh = document.querySelector('#ddlPdistrict');
          const distOpt = pDistFresh ? matchSelectOption(pDistFresh, data.district, 'district') : null;
          if (pDistFresh && distOpt) {
            pDistFresh.value = distOpt.value;
            dispatchFieldEvents(pDistFresh);
            await sleep(100);
          }
        }
      }
      el.scrollIntoView({ block: 'center' });
      completedSet.add(field);
      completedNow.push(field);
      await reportProgress([field], []);
      if (!el.checked) {
        const hasChkPostback = ((el.getAttribute('onclick') || '') + (el.getAttribute('onchange') || '')).includes('__doPostBack');
        el.click();
        if (!el.checked) el.checked = true;
        if (!hasChkPostback) {
          dispatchFieldEvents(el);
        } else {
          const postState = await waitForPageSettled(12000);
          if (postState === 'reloading') {
            window.__nielitAbortedForReload = true;
            return;
          }
        }
      }
      return;
    }

    if (el.readOnly) {
      pending.push(`${field}: read-only`);
      return;
    }
    const maxLen = el.getAttribute('maxlength');
    if (maxLen && /^\d+$/.test(maxLen) && String(value).length > parseInt(maxLen, 10)) {
      pending.push(`${field}: value exceeds control length`);
      return;
    }
    const cur = el.value || '';
    if (!force && cur && cur.trim() !== String(value).trim()) {
      pending.push(`${field}: existing value differs; retained`);
      return;
    }
    completedSet.add(field);
    completedNow.push(field);
    const hasInputPostback = (el.getAttribute('onchange') || '').includes('__doPostBack');
    if (force || cur.trim() !== String(value).trim()) {
      if (hasInputPostback) {
        await reportProgress([field], []);
      }
      el.value = String(value);
      dispatchFieldEvents(el);
      if (hasInputPostback) {
        const postState = await waitForPageSettled(4000, () => !el.isConnected, 250);
        if (postState === 'reloading') {
          window.__nielitAbortedForReload = true;
          return;
        }
        return;
      }
    }
    await reportProgress([field], []);
  }

  function isAlreadyPopulatedInDom(field, spec, val) {
    if (spec.type === 'file') {
      return uploadedSet.has(field);
    }
    const matches = findElementBySpec(spec);
    if (!matches.length) return false;
    if (matches.length > 1) {
      return completedSet.has(field);
    }
    const el = matches[0];
    const tag = el.tagName.toLowerCase();
    const itype = (el.getAttribute('type') || 'text').toLowerCase();
    if (tag === 'select') {
      const chosen = matchSelectOption(el, val, field);
      const cur = el.options[el.selectedIndex]?.text?.trim() || '';
      return Boolean(chosen && cur.toLowerCase() === chosen.text.trim().toLowerCase());
    }
    if (itype === 'checkbox') {
      return Boolean(el.checked);
    }
    const curVal = (el.value || '').trim();
    return Boolean(curVal && curVal === String(val).trim());
  }

  for (const [field, spec] of mappingEntries) {
    if (window.__nielitAbortedForReload || unloading) return;
    let val = spec.type === 'file' ? files[field] : data[field];
    if ((val === undefined || val === null || val === '') && spec.type === 'checkbox' && spec.default_checked) {
      val = true;
    }
    if (!val) continue;
    if (spec.type !== 'file') {
      val = formatDateValue(val, spec.date_format);
    }
    if (spec.type === 'file' && uploadedSet.has(field)) {
      completedNow.push(field);
      continue;
    }
    if (completedSet.has(field) && isAlreadyPopulatedInDom(field, spec, val)) {
      completedNow.push(field);
      continue;
    }
    if (field === 'name') {
      await ensureSalutationFromGender();
      if (window.__nielitAbortedForReload || unloading) return;
    }
    if (isBatchableTextSpec(spec)) {
      batchQueue.push({ field, spec, val });
      continue;
    }
    await flushBatch();
    if (window.__nielitAbortedForReload || unloading) return;
    await fillSingle(field, spec, val);
    if (window.__nielitAbortedForReload || unloading) return;
  }
  await flushBatch();
  if (window.__nielitAbortedForReload || unloading) return;

  // Auto-scroll and focus CAPTCHA input (#txtcode)
  const captchaSelectors = ['#txtcode', "input[name='txtcode']", "input[id*='captch' i]", "input[name*='captch' i]"];
  for (const sel of captchaSelectors) {
    const cEl = document.querySelector(sel);
    if (cEl && isVisible(cEl) && !cEl.disabled) {
      cEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
      cEl.focus();
      break;
    }
  }

  await chrome.runtime.sendMessage({
    type: 'COMPLETE_RUN',
    runId: run.runId,
    ok: true,
    completed: Array.from(completedSet),
    pending,
  });
})();

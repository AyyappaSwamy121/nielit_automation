(function () {
  const isDesk =
    document.documentElement?.dataset?.nielitDesk === '1' ||
    Boolean(document.querySelector('[data-nielit-desk="1"]'));
  if (!isDesk) return;

  document.documentElement.dataset.nielitExtReady = '1';
  document.documentElement.dataset.nielitExtVersion = '1.0.3';
  window.dispatchEvent(new CustomEvent('nielit-ext-ready', { detail: { version: '1.0.3' } }));
  window.postMessage({ source: 'NIELIT_EXT', type: 'EXT_READY', version: '1.0.3' }, window.location.origin);

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== window.location.origin) return;
    const msg = event.data;
    if (!msg || msg.source !== 'NIELIT_DESK') return;

    if (msg.type === 'LAUNCH_AND_FILL') {
      chrome.runtime.sendMessage(
        {
          type: 'LAUNCH_AND_FILL',
          payload: msg.payload,
          force: Boolean(msg.force),
          screen: msg.screen || {},
          completeUrl: msg.completeUrl || '',
        },
        (resp) => {
          const err = chrome.runtime.lastError ? chrome.runtime.lastError.message : null;
          window.postMessage(
            {
              source: 'NIELIT_EXT',
              type: 'LAUNCH_ACK',
              requestId: msg.requestId,
              ok: !err && Boolean(resp && resp.ok),
              error: err || (resp && resp.error) || '',
              response: resp || {},
            },
            window.location.origin
          );
        }
      );
    } else if (msg.type === 'GET_EXT_STATUS') {
      chrome.runtime.sendMessage({ type: 'GET_EXT_STATUS' }, (resp) => {
        window.postMessage(
          {
            source: 'NIELIT_EXT',
            type: 'EXT_STATUS',
            requestId: msg.requestId,
            ...(resp || { browserOpen: false, currentCandidateId: null }),
          },
          window.location.origin
        );
      });
    }
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || msg.source !== 'NIELIT_EXT_BG') return;
    if (msg.type === 'PORTAL_FILL_FINISHED' || msg.type === 'PORTAL_FILL_PROGRESS') {
      window.postMessage(
        {
          source: 'NIELIT_EXT',
          type: msg.type,
          candidateId: msg.candidateId,
          ok: msg.ok,
          completed: msg.completed || [],
          pending: msg.pending || [],
          error: msg.error || '',
          completeUrl: msg.completeUrl || '',
        },
        window.location.origin
      );
    }
  });
})();

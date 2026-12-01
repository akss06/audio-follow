// Audio Follow Helper
// Reports which browser windows have a tab playing sound, and the title of each such
// window's active tab (the app matches that against window titles on your PC).
// It only ever talks to 127.0.0.1 (your own machine). No URLs, no page content.

const ENDPOINT = "http://127.0.0.1:47321/audible";

function browserName() {
  const brands = (navigator.userAgentData && navigator.userAgentData.brands) || [];
  const named = brands.map(b => b.brand).filter(b => !/not.?a.?brand|chromium/i.test(b));
  return named[0] || (navigator.userAgent.includes("Edg/") ? "Microsoft Edge" : "Chromium");
}

async function report() {
  try {
    const audibleTabs = await chrome.tabs.query({ audible: true });
    const windows = {};
    for (const tab of audibleTabs) {
      if (windows[tab.windowId]) continue;
      const [active] = await chrome.tabs.query({ active: true, windowId: tab.windowId });
      windows[tab.windowId] = {
        windowId: tab.windowId,
        activeTitle: active ? active.title : ""
      };
    }
    await fetch(ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "text/plain" },
      body: JSON.stringify({ browser: browserName(), windows: Object.values(windows) })
    });
  } catch (e) {
    // Audio Follow isn't running - nothing to do.
  }
}

chrome.tabs.onUpdated.addListener((_id, info) => {
  if ("audible" in info || "title" in info) report();
});
chrome.tabs.onActivated.addListener(report);
chrome.tabs.onRemoved.addListener(report);
chrome.tabs.onAttached.addListener(report);
chrome.tabs.onDetached.addListener(report);
chrome.windows.onFocusChanged.addListener(report);
chrome.runtime.onStartup.addListener(report);
chrome.runtime.onInstalled.addListener(report);

// heartbeat so the app knows the report is still current
chrome.alarms.create("audio-follow-heartbeat", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(report);

// Tell the Job Assist page that the extension is installed, so it can show the fill button.
// Only pages that carry the Job Assist meta tag are marked: other sites can't detect us.
if (document.querySelector('meta[name="job-assist-portal"]')) {
  document.documentElement.dataset.jobAssistExtension = "1";
  window.postMessage({ type: "JOB_ASSIST_EXTENSION_READY" }, window.location.origin);
}

window.addEventListener("message", (event) => {
  if (event.source !== window || event.origin !== window.location.origin) return;
  const data = event.data;
  if (!data || data.type !== "JOB_ASSIST_PREFILL" || !data.payload) return;
  chrome.runtime.sendMessage({ type: "JOB_ASSIST_PAYLOAD", payload: data.payload });
});

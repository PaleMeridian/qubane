// An app from a container, in a browser tab of its own. It stays in a frame, so it can't send the tab to your home network.
const APP = "allow-scripts allow-same-origin allow-forms allow-modals allow-downloads allow-pointer-lock";

const url = decodeURIComponent(location.hash.slice(1));
if (/^http:\/\/[0-9a-f]{24}\.localhost:\d{4,5}\/$/.test(url)) {
  const frame = document.createElement("iframe");
  frame.sandbox = APP;
  frame.title = "App";
  frame.src = url;
  document.body.append(frame);
} else document.body.textContent = "This app isn't open any more.";

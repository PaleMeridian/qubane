// Draws diagrams for Qubane's page. It runs in a sandbox: it gets a text and gives back an SVG, and can reach nothing else.
const load = (src) => new Promise((done, fail) => { const s = document.createElement("script"); s.src = src; s.onload = done; s.onerror = () => fail(new Error("The drawing program could not be loaded.")); document.head.append(s); });
let mermaidReady = null, viz = null, last = Promise.resolve(), n = 0;
async function draw({ kind, text, dark }) {
  if (kind === "dot") {
    viz ??= load("viz-global.js").then(() => window.Viz.instance());
    const ink = dark ? "#d5dde0" : "#1c2a30";
    return (await viz).renderString(text, { format: "svg", graphAttributes: { bgcolor: "transparent", color: ink, fontcolor: ink, fontname: "sans-serif" }, nodeAttributes: { color: ink, fontcolor: ink, fontname: "sans-serif" }, edgeAttributes: { color: ink, fontcolor: ink, fontname: "sans-serif" } });
  }
  mermaidReady ??= load("mermaid.min.js");
  await mermaidReady;
  window.mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: dark ? "dark" : "neutral", htmlLabels: false, flowchart: { htmlLabels: false }, fontFamily: "system-ui, sans-serif", suppressErrorRendering: true });
  return (await window.mermaid.render("d" + ++n, text)).svg;
}
addEventListener("message", (e) => {
  if (e.source !== parent) return;
  const job = e.data;
  last = last.then(() => draw(job)).then((svg) => parent.postMessage({ id: job.id, svg }, "*"), (x) => parent.postMessage({ id: job.id, error: String(x?.message || x).slice(0, 500) }, "*"));
});
parent.postMessage({ ready: true }, "*");

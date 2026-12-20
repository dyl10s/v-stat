// V-Stat custom HA panel: hosts the rich web dashboard in an iframe.

class VStatPanelBase extends HTMLElement {
  get view() {
    return "cellar";
  }

  connectedCallback() {
    const root = this.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = `
      :host {
        display: block;
        width: 100%;
        height: calc(100vh - var(--header-height, 56px));
        min-height: 480px;
        background: #12030a;
        overflow: hidden;
      }
      iframe {
        display: block;
        width: 100%;
        height: 100%;
        border: 0;
        background: #12030a;
      }
    `;
    const iframe = document.createElement("iframe");
    iframe.title = "V-Stat";
    iframe.src = `/api/vstat/web?view=${encodeURIComponent(this.view)}`;
    iframe.setAttribute("allow", "fullscreen");
    iframe.setAttribute("loading", "eager");
    root.appendChild(style);
    root.appendChild(iframe);
  }
}

class VStatCellarPanel extends VStatPanelBase {
  get view() {
    return "cellar";
  }
}

class VStatConfigPanel extends VStatPanelBase {
  get view() {
    return "config";
  }
}

if (!customElements.get("vstat-cellar-panel")) {
  customElements.define("vstat-cellar-panel", VStatCellarPanel);
}
if (!customElements.get("vstat-config-panel")) {
  customElements.define("vstat-config-panel", VStatConfigPanel);
}

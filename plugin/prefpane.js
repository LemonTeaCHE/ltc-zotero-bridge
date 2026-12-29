/* Mounts the Zotero Bridge settings pane via the plugin's observer (same pattern as Zotero plugins). */

document.addEventListener(
  "load",
  function mount(e) {
    if (e.target.id !== "zotero-bridge-prefs") return;
    document.removeEventListener("load", mount, true);
    Services.obs.notifyObservers(
      { wrappedJSObject: { root: e.target, win: window } },
      "zotero-bridge:prefpane"
    );
  },
  true
);

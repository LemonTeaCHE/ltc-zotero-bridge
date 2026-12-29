/* Zotero Bridge bootstrap entry point (Zotero 7+, manifest_version 2). */

var ZoteroBridgePlugin;
var zoteroBridgeStarting = false;

async function startup({ id, version, rootURI, resourceURI }) {
  try {
    if (!rootURI && resourceURI) rootURI = resourceURI.spec;
    await Zotero.initializationPromise;
    await Zotero.uiReadyPromise;

    zoteroBridgeStarting = true;
    try {
      const scope = {
        Zotero,
        Services,
        ChromeUtils,
        IOUtils,
        PathUtils,
        Components,
        Cc: Components.classes,
        Ci: Components.interfaces,
      };
      Services.scriptloader.loadSubScript(rootURI + "bridge.js", scope);
      const bridge = scope.ZoteroBridge.createBridge({ id, version, rootURI });
      ZoteroBridgePlugin = bridge;
      await bridge.startup();
    } finally {
      zoteroBridgeStarting = false;
    }
  } catch (e) {
    Zotero.logError(e);
  } finally {
    zoteroBridgeStarting = false;
  }
}

function onMainWindowLoad({ window }) {
  try {
    if (!ZoteroBridgePlugin || zoteroBridgeStarting || ZoteroBridgePlugin.shuttingDown) return;
    ZoteroBridgePlugin.onMainWindowLoad(window);
  } catch (e) {
    Zotero.logError(e);
  }
}

function onMainWindowUnload({ window }) {
  try {
    ZoteroBridgePlugin?.onMainWindowUnload(window);
  } catch (e) {
    Zotero.logError(e);
  }
}

async function shutdown() {
  try {
    if (ZoteroBridgePlugin) {
      const bridge = ZoteroBridgePlugin;
      ZoteroBridgePlugin = undefined;
      await bridge.shutdown();
    }
  } catch (e) {
    Zotero.logError(e);
  }
}

function install() {}
function uninstall() {}
